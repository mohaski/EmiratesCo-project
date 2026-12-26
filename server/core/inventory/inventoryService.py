from sqlmodel import Session, select
from sqlalchemy.orm.attributes import flag_modified
from typing import Optional
from entities.products import Product
from entities.variants import Variant
from entities.offcuts import Offcut
from entities.openContainers import OpenContainer
from entities.orderItems import OrderItem
from entities.orders import Order
from core.inventory.glassOffcutService import resolve_glass_cut_lines, restore_glass_cut_lines, half_sheet_piece_dims_mm, wants_new_source
from core.inventory.poolKey import load_attribute_types, pool_key_from_attributes, compute_pool_key, pool_sibling_variants, safe_delete_offcut
from core.inventory import offcutLedger as ledger
from core.audit.opContext import current as current_op, note_cut
from entities.offcutLedger import OffcutPiece
from datetime import datetime
from core.inventory import holdScope as hold
from loggiing import logger
from config import nairobi_now


def _pending_source_notice(db: Session, source_item_id: Optional[int]) -> Optional[dict]:
    """If `source_item_id` points to an OrderItem whose cutting isn't marked done yet,
    returns the advisory notice dict to attach to a consuming event — see the 2D
    equivalent in glassOffcutService._apply_candidate for the full rationale."""
    if not source_item_id:
        return None
    producing_item = db.get(OrderItem, source_item_id)
    if not producing_item or producing_item.cutting_completed:
        return None
    order = db.get(Order, producing_item.order_id)
    customer_name = order.customer_name if order is not None else None
    return {"order_id": producing_item.order_id, "order_no": order.order_no if order is not None else None,
            "item_id": producing_item.item_id, "customer_name": customer_name}


# ── Public entry point ────────────────────────────────────────────────────────

def deduct_stock_for_order_item(db: Session, item: OrderItem) -> None:
    """
    Deduct stock for a single OrderItem.

    Routing:
      - If details.lineItems is present  → process each line (full / half / cut / unit / roll)
      - Otherwise                        → simple quantity deduction from details.quantity

    For cut lines on offcut-tracked products, offcut_sources is recorded in each
    lineItem dict for later restoration if the order is edited or cancelled.
    """
    product = db.get(Product, item.product_id)
    if not product:
        raise ValueError(f"Product {item.product_id} not found")

    variant: Optional[Variant] = None
    if item.variant_id:
        variant = db.get(Variant, item.variant_id)

    if item.item_id is None:
        # Order-creation's call site adds the item but doesn't flush before calling
        # here (order-edit's does) — flush now so item.item_id is always populated
        # before it's threaded through as Offcut.source_item_id below.
        db.flush()

    details = item.details or {}
    line_items = details.get("lineItems")

    if line_items and isinstance(line_items, list):
        cuttable = _process_line_items(db, product, variant, line_items, item.item_id)
        if cuttable:
            op = current_op()
            if op is not None and op.precut_items.get(item.item_id):
                # Every cut was satisfied exactly by this line's own already-cut piece, handed
                # back by the reversal just before: the pieces exist, nothing to cut.
                item.cutting_completed = True
                item.cutting_completed_at = nairobi_now()
            else:
                item.cutting_completed = False
                item.cutting_completed_at = None
        # Persist offcut_sources mutations back to the JSON column.
        # flag_modified is required: the offcut lookups inside _process_line_items
        # trigger a premature autoflush that INSERTs this item before offcut_sources
        # is attached, then mutates the same lineItems list in place — so by the time
        # this reassignment runs, old and new `details` are value-equal and SQLAlchemy
        # skips the UPDATE unless explicitly told the attribute changed.
        item.details = {**details, "lineItems": line_items}
        flag_modified(item, "details")
        db.add(item)
    else:
        qty = float(details.get("quantity", 0))
        if qty > 0:
            _deduct_simple_stock(db, product, variant, qty)


# ── Line-item dispatcher ──────────────────────────────────────────────────────

def _process_line_items(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    line_items: list,
    item_id: Optional[int] = None,
) -> bool:
    """Returns True if any line actually went through a cut-resolution engine
    (i.e. this item needs a cutting job) — see deduct_stock_for_order_item, which
    uses this to decide whether to leave the item's cutting_completed at its
    default True ("nothing to cut") or flip it False ("needs cutting")."""
    track = product.track_offcuts
    full_len = _get_full_length(product, variant)
    cuttable = False
    attribute_types = load_attribute_types(db)
    pool_key = pool_key_from_attributes(variant.attributes if variant else None, attribute_types, product.pool_ignored_attributes)

    # 2D glass cuts are resolved as one batch across all glass-cut lines in this
    # item (see glassOffcutService.resolve_glass_cut_lines) rather than line-by-line,
    # so the largest cut doesn't get starved of the best offcut by smaller cuts.
    # Half-sheet sales on a has_dimensions product are 2D pieces too (half of the
    # sheet along whichever side the cashier chose to split — see
    # GlassCalculator.jsx's "Split Along" picker) so they're folded into the same
    # batch: this lets a half-sheet sale reuse a matching existing offcut instead
    # of always opening a fresh sheet, and makes its own leftover half a real,
    # width/height-populated offcut instead of the physically arbitrary "half of
    # variant.length" 1D remainder the old generic "half" branch below produced
    # (which was invisible to every 2D query and effectively dead stock).
    glass_cut_lines = [l for l in line_items if l.get("type", "") == "glass-cut" and int(l.get("qty", 0)) > 0]
    two_d_lines = list(glass_cut_lines)
    if track and product.has_dimensions:
        for l in line_items:
            if l.get("type", "") != "sheet-half" or int(l.get("qty", 0)) <= 0:
                continue
            half_side = (l.get("meta") or {}).get("halfSide", "width")
            piece_w, piece_h = half_sheet_piece_dims_mm(variant, half_side)
            if piece_w <= 0 or piece_h <= 0:
                continue  # no sheet size set on this variant -- falls back to a plain full-sheet deduction below
            l["meta"] = {**(l.get("meta") or {}), "l": piece_w, "w": piece_h, "u": "mm"}
            l["_resolved_as_2d"] = True
            two_d_lines.append(l)
    if two_d_lines and track:
        resolve_glass_cut_lines(db, product, variant, two_d_lines, item_id)
        cuttable = True

    # Manually-selected profile cut lines must be consumed before any automatic
    # (best-fit) profile line in this same item — otherwise an earlier auto line
    # can grab the very offcut the cashier reserved for a later manual line,
    # deleting it and making the manual line fail with "no longer exists" even
    # though nothing external touched it. Only applies to 1D "cut" lines
    # (profile/bar products); glass-cut lines are already handled above via
    # resolve_glass_cut_lines and skipped in this loop. Python's sort is
    # stable, so this only pulls reserved lines to the front; relative order
    # within each group is unchanged.
    def _is_reserved_cut(line: dict) -> bool:
        l_type = line.get("type", "")
        return l_type != "glass-cut" and "cut" in l_type and bool(line.get("offcut_selection"))

    ordered_lines = sorted(line_items, key=lambda l: 0 if _is_reserved_cut(l) else 1)

    for line in ordered_lines:
        l_type = line.get("type", "")
        qty = int(line.get("qty", 0))
        if qty <= 0:
            continue

        if l_type == "glass-cut":
            if not track:
                _deduct_full_stock(db, product, variant, qty)
            # else: already resolved above via resolve_glass_cut_lines
            continue

        if l_type == "sheet-half" and product.has_dimensions:
            if track and line.get("_resolved_as_2d"):
                pass  # already resolved above via resolve_glass_cut_lines
            else:
                if track:
                    logger.warning(
                        f"Product {product.productId} has no sheet dimensions set; "
                        "deducting 1 whole sheet per half sold."
                    )
                _deduct_full_stock(db, product, variant, qty)
            continue

        if "full" in l_type:
            # ── Full length sale ──────────────────────────────────────────
            _deduct_full_stock(db, product, variant, qty)

        elif "half" in l_type:
            # ── Half-length sale ──────────────────────────────────────────
            if full_len <= 0:
                logger.warning(
                    f"Product {product.productId} has no length set; "
                    "deducting 1 whole unit per half sold."
                )
                _deduct_full_stock(db, product, variant, qty)
            elif track:
                half_len = full_len / 2.0
                _process_cut_with_offcuts(db, product, variant, half_len, qty, full_len, line, item_id, pool_key)
                cuttable = True
            else:
                _deduct_full_stock(db, product, variant, qty)

        elif "cut" in l_type:
            # ── Custom cut ────────────────────────────────────────────────
            meta = line.get("meta", {})
            cut_len = float(meta.get("length", 0))

            if cut_len <= 0:
                logger.warning(
                    f"Cut line item for product {product.productId} has no length; skipping deduction."
                )
                continue

            if track:
                manual_selection = line.get("offcut_selection")
                if manual_selection:
                    line["offcut_sources"] = apply_manual_cut_selection(
                        db, product, variant, manual_selection, cut_len * qty, full_len, item_id, pool_key,
                        allow_offcuts=not wants_new_source(line),
                    )
                else:
                    _process_cut_with_offcuts(db, product, variant, cut_len, qty, full_len, line, item_id, pool_key)
                cuttable = True
            else:
                _deduct_full_stock(db, product, variant, qty)

        elif "roll" in l_type or "meter" in l_type:
            _deduct_simple_stock(db, product, variant, qty)

        elif l_type == "accessory-pcs":
            if is_open_container_mode(product):
                # Sub-pack sale of a product whose pack contents vary (metres
                # off a rubber roll, screws out of a box bought by weight):
                # tally it against the pack a manager has open, deducting
                # nothing — the pack already left stock when it was opened.
                # See the open-container section for why there's no quantity
                # to check here. float() because a metre sale is legitimately
                # fractional even though today's UI only sends whole numbers.
                _dispense_from_open_container(
                    db, product, variant, float(line.get("qty", qty) or 0), pool_key, line
                )
            else:
                # Piece sale: qty is already a piece count. A piece doesn't care
                # which sealed box it came from, so this draws from the whole
                # pool — already-loose pieces first (a shared leftover pool, plus
                # any inherently unpackaged sibling variant), only opening a
                # sealed box (smallest pack size first) if that's not enough. See
                # _deduct_packaged_stock_pooled / core/inventory/poolKey.py.
                _deduct_packaged_stock_pooled(db, product, variant, qty, pool_key, line)

        elif "unit" in l_type:
            # Pack/box sale: the customer receives actual sealed boxes of
            # THIS variant's own pack size, so unlike a piece sale this never
            # substitutes a different pack size or draws from the loose pool
            # — it's a plain deduction, just expressed in whatever unit
            # stock_quantity is kept in for this product's mode (pieces when
            # counted, whole packs when open_container).
            _deduct_simple_stock(db, product, variant, qty * _pieces_per_pack_unit(product, variant))

        else:
            logger.warning(f"Unknown line item type '{l_type}'; performing simple deduction.")
            _deduct_simple_stock(db, product, variant, qty)

    return cuttable


def check_line_items_feasible(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    line_items: list,
    edit_order_id: Optional[int] = None,
    edit_item_id: Optional[int] = None,
    edit_answers: Optional[dict] = None,
) -> dict:
    """
    Dry-runs _process_line_items — the exact dispatcher a real checkout calls
    via deduct_stock_for_order_item — against a shallow copy of line_items, to
    check whether they can be fulfilled from current stock/offcuts without
    committing anything. Mirrors how products/service.py's preview_glass_cuts
    reuses glassOffcutService.resolve_glass_cut_lines: same real logic, always
    rolled back in `finally`, so nothing is ever persisted by a dry run.

    Returns {"ok": True, "message": None} if fulfillable, else
    {"ok": False, "message": <human-readable reason, from the ValueError>}.

    `edit_order_id`: the check is for an item on an order being EDITED. The edit will give
    that order's own material back before re-cutting (update_order), so the dry run does
    the same first — otherwise it judges the cut against a stock that is missing exactly
    the material this order already holds. The visible failure was re-opening a cut whose
    manual offcut pick had been used up by the order itself: the check reported "Offcut #N
    no longer exists" and disabled Add to Order, though saving would have worked (order 202).
    """
    from core.audit.opContext import operation
    from entities.opJournal import OP_EDIT

    trial_lines = [dict(line) for line in line_items]  # don't mutate caller's lineItems
    # An open sale window may also draw on its own held remainders (core/inventory/holdScope.py),
    # so its check runs in that window's scope. Any other order is checked as the public pool.
    from core.ordering.visibility import HELD
    order = db.get(Order, edit_order_id) if edit_order_id else None
    scope = order.orderId if order is not None and order.status == HELD else None
    try:
        # In an open sale window's scope (its held remainders count), and as a throwaway
        # operation: the reversal records which pieces each line hands back, so a cashier's
        # pick of a returned piece resolves here exactly as it will at save time.
        with hold.holding_for(scope), operation(db, OP_EDIT, order_id=edit_order_id, persist=False):
            if edit_order_id:
                _simulate_edit_return(db, product, edit_order_id, trial_lines,
                                      item_id=edit_item_id, answers=edit_answers)
            _process_line_items(db, product, variant, trial_lines)
        return {"ok": True, "message": None}
    except ValueError as e:
        return {"ok": False, "message": str(e)}
    finally:
        db.rollback()  # dry run only — never persist


def _simulate_edit_return(db: Session, product: Product, order_id: int, trial_lines: list,
                          item_id: Optional[int] = None, answers: Optional[dict] = None) -> None:
    """Inside a dry run: give back what the order being edited holds of this product, and
    re-point any manual offcut picks at wherever that material went — the same two steps
    update_order performs before it re-cuts.

    Every item of this product on the order is returned, not just the one being edited: at
    calculator time nobody knows yet which items the edit will change. That makes the check
    optimistic, which is right for an advisory gate — update_order is the authority, and it
    reports its own reason if the final cart can't be cut.
    """
    from core.ordering.orderService import _remap_offcut_selection

    items = db.exec(
        select(OrderItem)
        .where(OrderItem.order_id == order_id, OrderItem.product_id == product.productId)
        .order_by(OrderItem.item_id.desc())  # newest first, as update_order reverses
    ).all()
    if not items:
        return

    old_sources = [
        src
        for item in items
        for line in (item.details or {}).get("lineItems") or []
        if isinstance(line, dict)
        for src in line.get("offcut_sources") or []
    ]
    decisions = None
    if item_id is not None:
        # The item open in the calculator is reversed with the answers given there - the
        # same way the edit will reverse it, so a joined piece is really in the pool.
        from core.inventory import reversalPlan as rp
        order = db.get(Order, order_id)
        plan = rp.build_plan(db, order, reversing_item_ids={i.item_id for i in items})
        decisions = rp.validate_decisions(plan, answers or {}, lenient=True)
    for item in items:
        restore_stock_for_order_item(db, item, decisions=decisions)
    db.flush()

    for line in trial_lines:
        if line.get("offcut_selection"):
            remapped = _remap_offcut_selection(db, line["offcut_selection"], old_sources)
            if remapped:
                line["offcut_selection"] = remapped
            else:
                line.pop("offcut_selection")


# ── Stock deduction primitives ────────────────────────────────────────────────

def _get_full_length(product: Product, variant: Optional[Variant] = None) -> float:
    if variant and variant.length:
        return float(variant.length)
    return 0.0


def lock_stock_rows(db: Session, product_ids, variant_ids) -> None:
    """Lock every variant, then every product, an operation will touch, in ascending id order,
    BEFORE it inserts any order item. Inserting an item takes a foreign-key share lock on its
    product and variant; two sales doing that and then asking for the row lock to change
    stock each wait on the other's share lock - a deadlock (two of four simultaneous checkouts
    of one product failed this way). Taken up front, in one global order, the second sale
    simply queues. Every stock-moving path calls this: checkout, order edit, sale windows,
    cancel and cut corrections.

    Variants sharing an offcut pool with one being touched are locked too: a cut on one can
    consume, or a reversal hand back, offcuts of a bar drawn from the other, so two operations
    on sibling variants meet on the same offcut rows and pieces - and must meet in this order.

    populate_existing: a row already loaded in this session is REFRESHED from the locked row.
    Without it SQLAlchemy keeps the object it already has, so the lock is taken but the code
    then writes `stale stock - qty` and overwrites a sale committed in between (a lost update).
    Safe for pending changes: autoflush writes them before the SELECT runs."""
    from core.inventory.poolKey import pool_sibling_variants

    v_ids = {v for v in variant_ids if v}
    for vid in list(v_ids):
        variant = db.get(Variant, vid)
        if variant is not None:
            v_ids.update(s.variantId for s in pool_sibling_variants(db, variant))
    v_ids = sorted(v_ids)
    p_ids = sorted({p for p in product_ids if p})
    if v_ids:
        db.exec(select(Variant).where(Variant.variantId.in_(v_ids)).order_by(Variant.variantId)
                .with_for_update().execution_options(populate_existing=True)).all()
    if p_ids:
        db.exec(select(Product).where(Product.productId.in_(p_ids)).order_by(Product.productId)
                .with_for_update().execution_options(populate_existing=True)).all()


def _lock_variant(db: Session, variant: Variant) -> Variant:
    """Re-fetch a variant with SELECT ... FOR UPDATE so concurrent deductions
    against the same row block instead of racing (lost-update prevention). populate_existing:
    the object this session already holds is refreshed from the locked row - otherwise the
    lock is taken but the stale value it holds is what gets decremented (lock_stock_rows)."""
    return db.exec(
        select(Variant).where(Variant.variantId == variant.variantId).with_for_update()
        .execution_options(populate_existing=True)
    ).first()


def _lock_product(db: Session, product: Product) -> Product:
    """Re-fetch a product with SELECT ... FOR UPDATE — see _lock_variant."""
    return db.exec(
        select(Product).where(Product.productId == product.productId).with_for_update()
        .execution_options(populate_existing=True)
    ).first()


def _deduct_full_stock(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    qty: int,
) -> None:
    """Deduct whole units. Locks the row first to prevent concurrent oversell,
    validates stock, then syncs parent total when deducting a variant."""
    if variant:
        variant = _lock_variant(db, variant)
        if variant.stock_quantity < qty:
            raise ValueError(
                f"Insufficient stock for '{variant.name or product.name}'. "
                f"Available: {variant.stock_quantity}, requested: {qty}"
            )
        variant.stock_quantity -= qty
        db.add(variant)
        # Keep parent product total in sync
        product = _lock_product(db, product)
        product.stock_quantity = max(0, (product.stock_quantity or 0) - qty)
        db.add(product)
    else:
        product = _lock_product(db, product)
        if product.stock_quantity < qty:
            raise ValueError(
                f"Insufficient stock for '{product.name}'. "
                f"Available: {product.stock_quantity}, requested: {qty}"
            )
        product.stock_quantity -= qty
        db.add(product)


def _deduct_simple_stock(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    qty: float,
) -> None:
    """Deduct fractional or integer units. Locks the row first to prevent
    concurrent oversell, validates stock, then syncs parent total."""
    if variant:
        variant = _lock_variant(db, variant)
        if variant.stock_quantity < qty:
            raise ValueError(
                f"Insufficient stock for '{variant.name or product.name}'. "
                f"Available: {variant.stock_quantity}, requested: {qty}"
            )
        variant.stock_quantity -= qty
        db.add(variant)
        product = _lock_product(db, product)
        product.stock_quantity = max(0, (product.stock_quantity or 0) - qty)
        db.add(product)
    else:
        product = _lock_product(db, product)
        if product.stock_quantity < qty:
            raise ValueError(
                f"Insufficient stock for '{product.name}'. "
                f"Available: {product.stock_quantity}, requested: {qty}"
            )
        product.stock_quantity -= qty
        db.add(product)


# ── Packaged-accessory piece pooling: loose pool + box-opening ───────────────
#
# A packaged accessory variant (e.g. "Wood Screw / 2 inches / Box of 1000pcs")
# stores stock_quantity in pieces, but ALWAYS as a whole number of sealed boxes
# — a box is atomic, sealed or not, never partially consumed in place (unlike
# the old pooled model this replaces, which would freely leave a variant at a
# fictional "0.45 boxes"). "Already loose" pieces — leftover from a
# previously opened box, or a sibling variant that was never packaged in the
# first place (e.g. a plain "Single pcs" variant with no unit_quantity) — live
# in a single shared pool per pool_key (core/inventory/poolKey.py), reusing
# the SAME Offcut table/column every other offcut pool uses, with `length`
# repurposed as a piece count (these products are never has_dimensions=True,
# so there's no clash with 2D width/height usage).
#
# A piece sale (_deduct_packaged_stock_pooled) draws loose pieces first, and
# only opens a sealed box — smallest pack size first, to minimize what's left
# over — once the loose pool (and every unpackaged sibling) is exhausted.
# Whatever's left over from an opened box beyond what this sale needed goes
# straight back into the loose pool for the next sale. A box/pack sale
# (dispatched separately in _process_line_items) does NOT go through this —
# a customer buying "2 boxes" needs actual sealed boxes of that exact pack
# size, not a pile of loose pieces reconstituted from various openings.

def _find_loose_pcs_offcut(db: Session, product: Product, pool_key: str) -> Optional[Offcut]:
    """The single row (if any) holding this pool's already-loose pieces."""
    return db.exec(
        select(Offcut).where(
            Offcut.product_id == product.productId,
            Offcut.pool_key == pool_key,
            Offcut.status == "available",
            Offcut.width.is_(None),
        ).with_for_update()
    ).first()


def _add_loose_pcs(db: Session, product: Product, pool_key: str, pieces: int, variant_id: Optional[int] = None) -> None:
    if pieces <= 0:
        return
    existing = _find_loose_pcs_offcut(db, product, pool_key)
    if existing:
        existing.length += pieces
        if variant_id is not None:
            existing.variant_id = variant_id
        db.add(existing)
    else:
        db.add(Offcut(
            product_id=product.productId, variant_id=variant_id, pool_key=pool_key,
            length=pieces, quantity=1, status="available",
        ))


def _take_loose_pcs(db: Session, product: Product, pool_key: str, pieces: int) -> tuple:
    """Consume up to `pieces` from the loose pool. Returns (taken, offcut_id)."""
    existing = _find_loose_pcs_offcut(db, product, pool_key)
    if not existing or existing.length <= 0:
        return 0, None
    taken = min(int(existing.length), pieces)
    existing.length -= taken
    offcut_id = existing.offcutId
    if existing.length <= 0:
        safe_delete_offcut(db, existing)
    else:
        db.add(existing)
    return taken, offcut_id


def _remove_loose_pcs(db: Session, product: Product, pool_key: str, pieces: int) -> None:
    """Reverses _add_loose_pcs — removes exactly the pieces a since-reversed
    box-opening added, not a flat re-take (the pool may have moved since)."""
    existing = _find_loose_pcs_offcut(db, product, pool_key)
    if not existing:
        return
    existing.length = max(0, existing.length - pieces)
    if existing.length <= 0:
        safe_delete_offcut(db, existing)
    else:
        db.add(existing)


def _deduct_packaged_stock_pooled(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    qty_pieces: float,
    pool_key: Optional[str] = None,
    line_item_dict: Optional[dict] = None,
) -> None:
    """
    Fulfil a piece-count sale for a packaged (count-tracked) accessory:
      1. Draw from whatever's already loose — the shared opened-box pool,
         plus any pool-sibling variant that's inherently unpackaged
         (unit_quantity unset/<=1, so its own stock_quantity already IS
         individual pieces, not sealed boxes).
      2. If that's not enough, open sealed boxes to cover the shortfall,
         smallest pack size first — a box is opened by decrementing its own
         variant's stock_quantity by exactly its own unit_quantity (never
         partially). Whatever's left over from an opened box beyond what
         THIS sale needed goes back into the loose pool for next time.
      3. Raises ValueError if every loose piece and every sealed box across
         the whole pool still isn't enough.
    Records exactly what was drawn from into line_item_dict['stock_sources']
    so a later restore can reverse it precisely — see
    _restore_packaged_stock_pooled.
    """
    if not variant:
        _deduct_simple_stock(db, product, variant, qty_pieces)
        return
    if pool_key is None:
        pool_key = compute_pool_key(db, variant)

    remaining = round(qty_pieces)
    sources = []
    product_locked = _lock_product(db, product)

    self_locked = _lock_variant(db, variant)
    pool_variants = [self_locked] + [_lock_variant(db, sib) for sib in pool_sibling_variants(db, self_locked, pool_key)]

    # ── Tier 1: already loose ────────────────────────────────────────────
    for v in (pv for pv in pool_variants if not ((pv.unit_quantity or 0) > 1)):
        if remaining <= 0:
            break
        take = min(v.stock_quantity, remaining)
        if take <= 0:
            continue
        v.stock_quantity -= take
        db.add(v)
        remaining -= take
        product_locked.stock_quantity = max(0, (product_locked.stock_quantity or 0) - take)
        sources.append({"source": "loose_variant", "variant_id": v.variantId, "stock_used": take})

    if remaining > 0:
        taken, offcut_id = _take_loose_pcs(db, product, pool_key, remaining)
        if taken > 0:
            remaining -= taken
            product_locked.stock_quantity = max(0, (product_locked.stock_quantity or 0) - taken)
            sources.append({"source": "loose_pool", "offcut_id": offcut_id, "stock_used": taken})

    # ── Tier 2: open sealed boxes, smallest pack size first ──────────────
    if remaining > 0:
        boxable = sorted(
            (v for v in pool_variants if (v.unit_quantity or 0) > 1 and v.stock_quantity >= v.unit_quantity),
            key=lambda v: v.unit_quantity,
        )
        for box_variant in boxable:
            while remaining > 0 and box_variant.stock_quantity >= box_variant.unit_quantity:
                box_size = round(box_variant.unit_quantity)
                box_variant.stock_quantity -= box_size
                db.add(box_variant)
                take = min(box_size, remaining)
                remaining -= take
                leftover = box_size - take
                if leftover > 0:
                    _add_loose_pcs(db, product, pool_key, leftover, variant_id=box_variant.variantId)
                product_locked.stock_quantity = max(0, (product_locked.stock_quantity or 0) - take)
                sources.append({
                    "source": "box", "variant_id": box_variant.variantId,
                    "box_size": box_size, "stock_used": take, "remainder_to_pool": leftover,
                })
            if remaining <= 0:
                break

    db.add(product_locked)

    if remaining > 0:
        raise ValueError(
            f"Insufficient stock for '{variant.name or product.name}'. "
            f"Short by {remaining} piece(s) (checked across shared pack sizes, including sealed boxes)."
        )

    if line_item_dict is not None:
        line_item_dict["stock_sources"] = sources


def _restore_packaged_stock_pooled(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    qty_pieces: float,
    line_item_dict: Optional[dict] = None,
    pool_key: Optional[str] = None,
) -> None:
    """Reverses _deduct_packaged_stock_pooled. Replays the exact recorded
    stock_sources: puts loose takes back where they came from, and re-seals
    each opened box (restores its variant's stock_quantity by the box's full
    size, removing exactly the leftover that opening it added to the pool —
    not a flat re-take, since other sales may have drawn the pool down
    further since). Falls back to a flat restore onto `variant` alone for
    legacy data predating this (or predating pooling entirely) and for a
    variantless product."""
    sources = (line_item_dict or {}).get("stock_sources")
    if not sources:
        _restore_simple_stock(db, product, variant, qty_pieces)
        return

    if pool_key is None and variant:
        pool_key = compute_pool_key(db, variant)
    product_locked = _lock_product(db, product)

    for s in sources:
        src_type = s.get("source")
        stock_used = round(s.get("stock_used", 0))

        if src_type == "loose_variant":
            v = db.get(Variant, s.get("variant_id"))
            if v and stock_used:
                v.stock_quantity += stock_used
                db.add(v)
        elif src_type == "loose_pool":
            if stock_used > 0 and pool_key is not None:
                _add_loose_pcs(db, product, pool_key, stock_used)
        elif src_type == "box":
            box_variant = db.get(Variant, s.get("variant_id"))
            box_size = round(s.get("box_size", 0))
            remainder = round(s.get("remainder_to_pool", 0))
            # Re-sealing puts the WHOLE box back, which is only true if the leftover this
            # opening added to the loose pool is still there. If a later sale has drawn it
            # down, part of this box is already sold: re-sealing anyway (and flooring the
            # pool at 0) invented those pieces — e.g. box of 100, this sale took 10, another
            # sale took 50 of the 90 leftover, and the restore reported 300 pieces where 250
            # physically remained. Same rule as a bar whose remainder was cut into
            # (restore_specific_offcut_sources): only this sale's own pieces come back, loose.
            # Open sale windows make this common — abandoning one is a restore.
            loose_row = _find_loose_pcs_offcut(db, product, pool_key) if pool_key is not None else None
            leftover_intact = remainder <= 0 or (loose_row is not None and loose_row.length >= remainder)
            if box_variant and box_size > 0 and leftover_intact:
                locked = _lock_variant(db, box_variant)
                locked.stock_quantity += box_size
                db.add(locked)
                if remainder > 0:
                    _remove_loose_pcs(db, product, pool_key, remainder)
            elif stock_used > 0 and pool_key is not None:
                _add_loose_pcs(db, product, pool_key, stock_used,
                               variant_id=box_variant.variantId if box_variant else None)
        else:
            # Legacy shape predating the box-opening model — {"variant_id", "stock_used"}
            v = db.get(Variant, s.get("variant_id"))
            if v and stock_used:
                v.stock_quantity += stock_used
                db.add(v)

        if stock_used:
            product_locked.stock_quantity = (product_locked.stock_quantity or 0) + stock_used

    db.add(product_locked)


# ── Open-container dispensing (Product.unit_stock_mode == 'open_container') ──
#
# For accessories whose pack contents vary or can't be counted at all — rubber
# rolls that run long or short, a "box" of screws bought by weight — the
# counted model above is built on a number that doesn't exist. Its
# unit_quantity is a nominal figure, so its loose pool drifts from the floor in
# both directions: it blocks real sales ("short by N pieces" while a half-full
# roll is sitting there) and permits phantom ones after the roll is empty.
#
# So this mode tracks only what can honestly be counted — whole SEALED packs,
# in Variant.stock_quantity — and tracks NOTHING below that level. A manager
# physically breaks a pack open (core/inventory/openContainers/service.py),
# which is when it leaves stock; sub-pack sales then merely tally units against
# that open pack. They never decrement a quantity and never create an offcut,
# because there is no honest figure for what remains inside.
#
# Two consequences worth stating outright, since they're the whole point:
#   - a sub-pack sale can never fail for "insufficient stock" — only for
#     "nothing is open". Running out is a physical fact a manager reports by
#     closing the container, not something the system can infer.
#   - OpenContainer.units_sold is telemetry, never a gate. Its worth is
#     historical: the yield of finished containers is the only real evidence of
#     what a pack of this variant actually holds.


def is_open_container_mode(product: Product) -> bool:
    """Whether this product's sub-pack sales dispense from a manager-opened
    pack rather than the counted piece pool. Never true for a track_offcuts
    product — those cut from tracked offcuts and reach neither path."""
    return (
        product is not None
        and not product.track_offcuts
        and getattr(product, "unit_stock_mode", "counted") == "open_container"
    )


def _pieces_per_pack_unit(product: Product, variant: Optional[Variant]) -> float:
    """The multiplier taking a whole-pack sale quantity to the units
    stock_quantity is kept in. In 'counted' mode stock_quantity is pieces, so
    selling 2 boxes of 1000 deducts 2000; in 'open_container' mode it's already
    whole packs, so the pack size (a nominal label there) must NOT be applied."""
    if is_open_container_mode(product):
        return 1.0
    return (variant.unit_quantity if variant else None) or 1.0


def find_open_container(
    db: Session,
    product: Product,
    pool_key: str,
    for_update: bool = False,
) -> Optional[OpenContainer]:
    """The pack currently open for this pool, oldest first — FIFO, so opening a
    second pack early doesn't strand the first half-used one. None if nothing
    is open, which is what blocks a sub-pack sale."""
    stmt = (
        select(OpenContainer)
        .where(
            OpenContainer.product_id == product.productId,
            OpenContainer.pool_key == pool_key,
            OpenContainer.status == "open",
        )
        .order_by(OpenContainer.opened_at, OpenContainer.id)
    )
    if for_update:
        stmt = stmt.with_for_update()
    return db.exec(stmt).first()


def _dispense_from_open_container(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    qty_units: float,
    pool_key: str,
    line_item_dict: Optional[dict] = None,
) -> None:
    """Record a sub-pack sale against the open pack. Deliberately touches no
    stock_quantity and creates no Offcut — see this section's header."""
    container = find_open_container(db, product, pool_key, for_update=True)
    if not container:
        name = (variant.name if variant else None) or product.name
        raise ValueError(
            f"No open pack for '{name}'. A manager must open one "
            f"(Inventory > Open Stock) before selling it in {product.unit or 'units'}."
        )
    container.units_sold = (container.units_sold or 0.0) + float(qty_units)
    db.add(container)

    if line_item_dict is not None:
        line_item_dict["stock_sources"] = [{
            "source": "open_container",
            "container_id": container.id,
            "stock_used": float(qty_units),
        }]


def _restore_open_container_dispense(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    qty_units: float,
    line_item_dict: Optional[dict] = None,
    pool_key: Optional[str] = None,
) -> None:
    """Reverses _dispense_from_open_container by rolling back the tally on the
    exact container the sale drew from, even if it has since been closed — the
    tally is that pack's yield record, and a refunded sale was never part of it.
    A finished container is NOT reopened: whether the pack is physically empty
    is a fact about the floor that a refund says nothing about.

    A line with no open_container source was sold BEFORE this product was
    switched to open-container tracking, so it came out of the counted piece
    pool. Its quantity is in pieces, but stock_quantity now counts whole packs,
    and the mode switch already re-expressed the stock it was deducted from — so
    there is no arithmetic that restores it correctly. Nothing is restored: a
    500-piece line put back into a pack-denominated field would invent 500 packs
    of phantom stock and cause real overselling, whereas understating stock is
    visible, harmless and fixed by an ordinary stock adjustment. Logged loudly
    so the shortfall can be corrected deliberately.
    """
    sources = [
        s for s in ((line_item_dict or {}).get("stock_sources") or [])
        if s.get("source") == "open_container"
    ]
    if not sources:
        logger.warning(
            f"restore_stock: product {product.productId} ('{product.name}') is now open-container "
            f"tracked, but this line ({qty_units} unit(s)) was sold under the counted model. "
            "Stock left untouched — adjust manually if this pack should go back on the shelf."
        )
        return

    for s in sources:
        container = db.get(OpenContainer, s.get("container_id"))
        if not container:
            continue  # manually deleted since; nothing left to correct
        container.units_sold = max(0.0, (container.units_sold or 0.0) - float(s.get("stock_used", 0)))
        db.add(container)


# ── Offcut best-fit algorithm ─────────────────────────────────────────────────

def _is_exact_own(op, piece, leftover: float) -> bool:
    """Was this cut satisfied, with nothing left over, by the line's own already-cut piece?"""
    return (op is not None and piece is not None and abs(float(leftover)) <= 0.01
            and piece.piece_id in op.returned_own_piece_ids())


def _is_scrap_1d(length: float, variant: Optional[Variant]) -> bool:
    """1D (bar/profile) analogue of glassOffcutService._is_scrap — classifies a
    remainder as unsellable scrap if it falls below this variant's configured
    minimum usable length (Variant.min_usable, e.g. 2ft for a typical profile
    bar). Recorded as a scrap-status Offcut (kept for waste reporting only,
    never offered as a pickable offcut — see _upsert_offcut/the Offcut.status
    docstring) rather than silently discarded, mirroring the 2D behavior."""
    m = (variant.min_usable if variant else None) or 0.0
    return length < m


def _fulfill_one_cut_via_best_fit(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    required_length: float,
    full_length: float,
    item_id: Optional[int] = None,
    pool_key: Optional[str] = None,
    allow_offcuts: bool = True,
) -> dict:
    """
    Fulfil a single cut of required_length:
      0. An edit re-cutting a line that was already cut: that line's own piece, when it is
         long enough. It is the piece in the cutter's hand - order 984's 10ft Angle, shortened
         to 5ft, was cut from a separate 9ft offcut instead, and the 4ft that "left" was never
         on the rack.
      1. Find the shortest available offcut that is >= required_length.
      2. If found  → consume it, create a remainder offcut if significant.
      3. If not    → consume 1 whole from stock, create a remainder offcut.

    Returns a single source dict (same shape as an offcut_sources entry).
    Raises ValueError if required_length exceeds full_length and no offcut fits.

    `item_id` identifies the OrderItem this cut belongs to — any remainder gets
    tagged with it (Offcut.source_item_id), and if the offcut actually consumed
    was itself still awaiting cutting confirmation, the returned dict carries a
    `pending_source_notice` (advisory only — see the 2D equivalent in
    glassOffcutService._apply_candidate).

    `pool_key` scopes the offcut search to every variant sharing the same
    non-size attributes (see core/inventory/poolKey.py), not just this exact
    variant — callers in a hot loop should compute it once and pass it down;
    left None (e.g. a direct/test call) it's computed here from `variant`.

    `allow_offcuts=False` (the line asks for a new bar - source_pref) skips the offcut pool,
    except the line's own already-cut piece handed back by the running edit: re-cutting
    from a fresh bar would cut it a second time.
    """
    if pool_key is None:
        pool_key = compute_pool_key(db, variant)

    own_piece, own_row = _own_returned_piece(db, product, item_id, pool_key, required_length)
    if own_piece is None and not allow_offcuts:
        # A new bar was asked for: before one is opened, any already-cut piece of this order.
        own_piece, own_row = _own_returned_piece(db, product, item_id, pool_key, required_length, any_item=True)
    if own_piece is not None or not allow_offcuts:
        return _cut_from(db, product, variant, required_length, full_length, item_id, pool_key,
                         own_row, preferred_piece=own_piece)

    stmt = (
        select(Offcut)
        .where(
            Offcut.product_id == product.productId,
            Offcut.status == "available",
            Offcut.length >= required_length,
            Offcut.quantity > 0,
            Offcut.pool_key == pool_key,
            hold.visible_to_scope(),  # never another open window's private remainder
        )
        # Smallest fit first -> least waste; with provisional offcuts on, ordinary pieces
        # before provisional ones (holdScope.ordinary_first_1d, decision D1).
        .order_by(*hold.ordinary_first_1d(db), Offcut.length.asc())
        .with_for_update()  # prevent two concurrent cuts from claiming the same offcut
    )

    best_offcut = db.exec(stmt).first()
    return _cut_from(db, product, variant, required_length, full_length, item_id, pool_key, best_offcut)


def _own_returned_piece(db, product, item_id: Optional[int], pool_key: str, required_length: float,
                        any_item: bool = False) -> tuple:
    """(piece, pool row) of the shortest already-cut piece the running edit handed back that
    holds this cut, or (None, None). See OpContext.own_pieces_for for whose pieces count."""
    op = current_op()
    if op is None or not op.returned:
        return None, None
    pieces = [ledger.get_piece(db, pid) for pid in op.own_pieces_for(item_id, any_item)]
    fits = [p for p in pieces if p is not None and p.state == ledger.STATE_AVAILABLE and p.offcut_row_id
            and p.geom_kind == ledger.GEOM_1D and p.product_id == product.productId
            and p.pool_key == pool_key and (p.length or 0) >= required_length - 0.001]
    for piece in sorted(fits, key=lambda p: (p.length, p.piece_id)):
        row = db.exec(select(Offcut).where(Offcut.offcutId == piece.offcut_row_id,
                                           Offcut.status == "available", Offcut.quantity > 0,
                                           hold.visible_to_scope())
                      .with_for_update()).first()
        if row is not None:
            return piece, row
    return None, None


def _cut_from(db, product, variant, required_length: float, full_length: float, item_id: Optional[int],
              pool_key: str, best_offcut: Optional[Offcut], preferred_piece=None) -> dict:
    """Cut `required_length` from `best_offcut` (the exact `preferred_piece` of it, if given), or
    from a fresh bar when it is None."""
    # On an equal fit, prefer a piece this operation just returned (an edit re-cutting a
    # line): it is the material the cashier is looking at, and when it is the line's own
    # already-cut piece at exactly the new size, no cutting is needed at all.
    op = current_op()
    if best_offcut is not None and preferred_piece is None and op is not None and op.returned:
        returned_ids = op.returned_piece_ids()
        own_ids = op.returned_own_piece_ids()
        tie_rows = [r for r in db.exec(
            select(Offcut).where(
                Offcut.product_id == product.productId, Offcut.status == "available",
                Offcut.quantity > 0, Offcut.pool_key == pool_key,
                Offcut.length >= best_offcut.length - 0.001, Offcut.length <= best_offcut.length + 0.001,
                hold.visible_to_scope(),  # never another open window's private remainder
            ).with_for_update()).all()]
        best_rank = None
        for row in tie_rows:
            for piece in db.exec(select(OffcutPiece).where(
                    OffcutPiece.offcut_row_id == row.offcutId, OffcutPiece.state == "available")).all():
                if piece.piece_id in returned_ids:
                    rank = 0 if piece.piece_id in own_ids else 1
                    if best_rank is None or rank < best_rank:
                        best_rank, best_offcut, preferred_piece = rank, row, piece

    if best_offcut:
        # ── Use the offcut ────────────────────────────────────────────────
        oc_id = best_offcut.offcutId
        oc_len = best_offcut.length
        notice = _pending_source_notice(db, best_offcut.source_item_id)

        # Ledger: decide WHICH physical piece of this pooled row is going under the
        # saw, before the row is decremented away, so the remainder below can be
        # parented to it. That parent link is what lets a later edit/cancel walk
        # forward and see whether this bar is still reconstructable.
        src_piece = preferred_piece or ledger.claim_available_piece(db, best_offcut)
        ledger.consume_piece(
            db, src_piece, item_id=item_id, cut_geom=ledger.geom_1d(required_length)
        )
        note_cut(item_id, _is_exact_own(op, src_piece, oc_len - required_length))

        best_offcut.quantity -= 1
        remainder = round(oc_len - required_length, 4)
        if best_offcut.quantity == 0:
            safe_delete_offcut(db, best_offcut)
        else:
            db.add(best_offcut)

        remainder_status = "scrap" if remainder > 0.01 and _is_scrap_1d(remainder, variant) else "available"
        rem_ledger: dict = {}
        if remainder > 0.01:
            _upsert_offcut(db, product, variant, remainder, source_item_id=item_id, pool_key=pool_key,
                           status=remainder_status, parent_piece=src_piece, ledger_out=rem_ledger)
            if op is not None and src_piece is not None:
                op.note_own_rest(src_piece.piece_id, rem_ledger.get("piece_id"))

        result = {
            "source": "offcut",
            "offcut_id": oc_id,
            "offcut_length": oc_len,
            "length_used": required_length,
            "remainder_created": remainder if remainder > 0.01 else 0,
            "remainder_status": remainder_status if remainder > 0.01 else None,
            # Piece identity of what was actually consumed — the exact-identity
            # replacement for the dimension matching restore_specific_offcut_sources
            # has to fall back on. Additive to offcut_sources; ignored by every
            # existing reader (frontend worksheets, correct_profile_offcut_event).
            "source_piece_id": src_piece.piece_id if src_piece else None,
            # Identity of the remainder THIS cut produced, so a reversal retires
            # exactly that piece instead of whichever same-length sibling the
            # pooled row happens to hand back first.
            "remainder_piece_id": rem_ledger.get("piece_id"),
        }
        if notice is not None:
            result["pending_source_notice"] = notice
        return result

    # ── No offcut fits — fall back to consuming a whole bar ────────────────
    if full_length <= 0:
        logger.warning(
            f"Product {product.productId} has no full length; "
            "deducting 1 whole without creating a remainder offcut."
        )
        _deduct_full_stock(db, product, variant, 1)
        return {
            "source": "full_bar",
            "offcut_id": None,
            "offcut_length": 0,
            "length_used": required_length,
            "remainder_created": 0,
            "remainder_status": None,
        }

    if required_length > full_length:
        raise ValueError(
            f"Cut length {required_length} exceeds full bar length {full_length} "
            f"for product '{product.name}'"
        )

    _deduct_full_stock(db, product, variant, 1)
    note_cut(item_id, False)

    # Ledger: a fresh bar leaving stock is the ROOT of a new chain. It gets a piece
    # of its own (immediately consumed) so every remainder cut from it, at any
    # depth and across any number of later orders, hangs off one identifiable
    # physical bar — which is what makes "can a whole bar be given back?" an exact
    # question instead of a same-length lookup.
    root_piece = ledger.mint_piece(
        db,
        product_id=product.productId,
        variant_id=variant.variantId if variant else None,
        pool_key=pool_key,
        geom=ledger.geom_1d(full_length),
        origin=ledger.ORIGIN_STOCK_UNIT,
        produced_by_item_id=item_id,
        notes="whole bar drawn from stock for a cut",
    )
    ledger.consume_piece(db, root_piece, item_id=item_id, cut_geom=ledger.geom_1d(required_length))

    remainder = round(full_length - required_length, 4)
    remainder_status = "scrap" if remainder > 0.01 and _is_scrap_1d(remainder, variant) else "available"
    rem_ledger: dict = {}
    if remainder > 0.01:
        _upsert_offcut(db, product, variant, remainder, source_item_id=item_id, pool_key=pool_key,
                       status=remainder_status, parent_piece=root_piece, ledger_out=rem_ledger)

    return {
        "source": "full_bar",
        "offcut_id": None,
        "offcut_length": full_length,
        "length_used": required_length,
        "remainder_created": remainder if remainder > 0.01 else 0,
        "remainder_status": remainder_status if remainder > 0.01 else None,
        "source_piece_id": root_piece.piece_id if root_piece else None,
        "remainder_piece_id": rem_ledger.get("piece_id"),
    }


def _process_cut_with_offcuts(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    required_length: float,
    qty_cuts: int,
    full_length: float,
    line_item_dict: Optional[dict] = None,
    item_id: Optional[int] = None,
    pool_key: Optional[str] = None,
) -> None:
    """
    Best-fit algorithm for cut-piece deduction (only called when track_offcuts=True).
    Fulfils qty_cuts separate cuts of required_length, each via _fulfill_one_cut_via_best_fit.

    If line_item_dict is provided, records offcut_sources list into it for
    later restoration if the order is edited or cancelled.
    """
    if required_length <= 0:
        return

    if pool_key is None:
        pool_key = compute_pool_key(db, variant)

    allow_offcuts = not wants_new_source(line_item_dict)
    sources = [
        _fulfill_one_cut_via_best_fit(db, product, variant, required_length, full_length, item_id, pool_key,
                                      allow_offcuts=allow_offcuts)
        for _ in range(qty_cuts)
    ]

    if line_item_dict is not None:
        line_item_dict["offcut_sources"] = sources


# ── Stock restoration (reverses a previous deduction) ────────────────────────

def restore_stock_for_order_item(db: Session, item: OrderItem, decisions=None) -> None:
    """
    Reverse the stock deduction for a single OrderItem so an order can be re-processed.
    Mirrors deduct_stock_for_order_item but adds stock back instead of removing it.

    `decisions` is the operator's Phase 3 per-cut-line confirmation
    (core/inventory/reversalPlan.ReversalDecisions) — whether each cut has physically
    been made, and what to do with the piece if it has. Left None the chain decides on
    its own, which is the Phase 2 behaviour and what every non-order caller wants.
    """
    product = db.get(Product, item.product_id)
    if not product:
        logger.warning(f"restore_stock: product {item.product_id} not found, skipping")
        return

    variant: Optional[Variant] = None
    if item.variant_id:
        variant = db.get(Variant, item.variant_id)

    details = item.details or {}
    line_items = details.get("lineItems")

    if line_items and isinstance(line_items, list):
        _restore_line_items(db, product, variant, line_items, item_id=item.item_id,
                            decisions=decisions)
    else:
        qty = float(details.get("quantity", 0))
        if qty > 0:
            _restore_simple_stock(db, product, variant, qty)


def _restore_simple_stock(db, product, variant, qty: float) -> None:
    if variant:
        variant.stock_quantity += qty
        db.add(variant)
        product.stock_quantity = (product.stock_quantity or 0) + qty
        db.add(product)
    else:
        product.stock_quantity = (product.stock_quantity or 0) + qty
        db.add(product)


def _restore_line_items(db, product, variant, line_items: list, item_id: Optional[int] = None,
                        decisions=None) -> None:
    """`item_id` is the OrderItem being reversed — threaded through so the chain
    resolver never counts that item's own consumptions as blocking itself. Left None
    by direct/test callers, which only costs the blocker check its self-exclusion.

    `decisions` carries the per-cut-line physical confirmation (Phase 3), looked up by
    (item_id, line_idx); a line with no answer falls through to the chain's own verdict."""
    track = product.track_offcuts
    full_len = _get_full_length(product, variant)
    pool_key = compute_pool_key(db, variant)

    def _decision(idx: int):
        if decisions is None or item_id is None:
            return None, None
        d = decisions.for_line(item_id, idx)
        return (d.get("physical_state"), d.get("resolution")) if d else (None, None)

    glass_pairs = [(i, l) for i, l in enumerate(line_items)
                   if l.get("type", "") == "glass-cut" and int(l.get("qty", 0)) > 0]
    glass_cut_lines = [l for _, l in glass_pairs]
    two_d_pairs = list(glass_pairs)
    two_d_lines = list(glass_cut_lines)
    if track and product.has_dimensions:
        # Only a line that actually went through the 2D engine at deduct time
        # carries offcut_sources — a sheet-half line that fell back to a plain
        # full-sheet deduction (no sheet size set on the variant) never got any,
        # so restore_glass_cut_lines would silently no-op for it; that fallback
        # case is instead restored as simple stock in the loop below.
        half_pairs = [
            (i, l) for i, l in enumerate(line_items)
            if l.get("type", "") == "sheet-half" and int(l.get("qty", 0)) > 0 and l.get("offcut_sources")
        ]
        two_d_pairs += half_pairs
        two_d_lines += [l for _, l in half_pairs]
    if two_d_lines and track:
        # Decisions go across positionally, one per line in two_d_lines: that list is a
        # FILTERED subset of line_items, so its own indices can't look a decision up.
        restore_glass_cut_lines(db, product, variant, two_d_lines, item_id=item_id,
                                decisions=[_decision(i) for i, _ in two_d_pairs],
                                line_refs=[f"{item_id}:{i}" if item_id else None for i, _ in two_d_pairs])

    # Undone LAST-IN-FIRST-OUT. A later cut is often cut out of an earlier cut's remainder
    # (qty 2 of 1.8 off a 6.0 bar: the second 1.8 comes out of the first one's 4.2). Undone in
    # the order they were made, the first cut finds its remainder still held by the second, so
    # an UNCUT bar comes back as two offcuts instead of one bar to stock. Undoing the second
    # cut first releases that remainder, and the first then recombines the whole bar.
    # (Line order matters too: a later line can be cut from an earlier line's remainder.)
    for line_idx, line in reversed(list(enumerate(line_items))):
        l_type = line.get("type", "")
        qty = int(line.get("qty", 0))
        if qty <= 0:
            continue
        phys_state, phys_resolution = _decision(line_idx)

        if l_type == "glass-cut":
            if not track:
                _restore_simple_stock(db, product, variant, qty)
            # else: already restored above via restore_glass_cut_lines
            continue

        if l_type == "sheet-half" and product.has_dimensions:
            if track and line.get("offcut_sources"):
                pass  # already restored above via restore_glass_cut_lines
            else:
                _restore_simple_stock(db, product, variant, qty)
            continue

        if "full" in l_type:
            _restore_simple_stock(db, product, variant, qty)

        elif "half" in l_type:
            if full_len <= 0 or not track:
                _restore_simple_stock(db, product, variant, qty)
            else:
                sources = line.get("offcut_sources")
                if sources:
                    restore_specific_offcut_sources(db, product, variant, sources, pool_key, item_id=item_id,
                                                    physical_state=phys_state, resolution=phys_resolution,
                                                    line_ref=f"{item_id}:{line_idx}" if item_id else None)
                else:
                    half_len = round(full_len / 2.0, 4)
                    for _ in range(qty):
                        if _remove_offcut(db, product, variant, half_len, pool_key):
                            _restore_simple_stock(db, product, variant, 1)
                        else:
                            status = "scrap" if _is_scrap_1d(half_len, variant) else "available"
                            _upsert_offcut(db, product, variant, half_len, pool_key=pool_key, status=status)

        elif "cut" in l_type:
            meta = line.get("meta", {})
            cut_len = float(meta.get("length", 0))
            if cut_len <= 0:
                continue

            if not track or full_len <= 0:
                _restore_simple_stock(db, product, variant, qty)
            else:
                sources = line.get("offcut_sources")
                if sources:
                    # Use the exact recorded sources — mirrors restore_specific_offcut_sources
                    restore_specific_offcut_sources(db, product, variant, sources, pool_key, item_id=item_id,
                                                    physical_state=phys_state, resolution=phys_resolution,
                                                    line_ref=f"{item_id}:{line_idx}" if item_id else None)
                else:
                    # No source record (legacy) — fall back to full-bar assumption,
                    # unless the remainder it would have produced is no longer
                    # intact (already subdivided by a later cut), in which case
                    # only this cut's own length is actually being freed.
                    remainder = round(full_len - cut_len, 4)
                    for _ in range(qty):
                        remainder_intact = remainder <= 0.01 or _remove_offcut(db, product, variant, remainder, pool_key)
                        if remainder_intact:
                            _restore_simple_stock(db, product, variant, 1)
                        else:
                            status = "scrap" if _is_scrap_1d(cut_len, variant) else "available"
                            _upsert_offcut(db, product, variant, cut_len, pool_key=pool_key, status=status)

        elif l_type == "accessory-pcs":
            if is_open_container_mode(product):
                _restore_open_container_dispense(
                    db, product, variant, float(line.get("qty", qty) or 0), line, pool_key
                )
            else:
                _restore_packaged_stock_pooled(db, product, variant, qty, line, pool_key)

        elif "roll" in l_type or "meter" in l_type:
            _restore_simple_stock(db, product, variant, qty)

        elif "unit" in l_type:
            _restore_simple_stock(db, product, variant, qty * _pieces_per_pack_unit(product, variant))

        else:
            _restore_simple_stock(db, product, variant, qty)


def _remove_offcut(db, product, variant, length: float, pool_key: Optional[str] = None,
                   remainder_piece_id: Optional[int] = None) -> bool:
    """Decrement (or delete) an offcut that was previously created as a remainder.
    Returns whether a matching offcut was actually found — callers use this to
    tell "the remainder is still intact, fully undone" apart from "someone else
    already consumed/subdivided it, there's nothing here to remove" (see
    restore_specific_offcut_sources, which falls back to a smaller, honest
    restoration in the latter case rather than assuming it succeeded)."""
    if pool_key is None:
        pool_key = compute_pool_key(db, variant)
    stmt = select(Offcut).where(
        Offcut.product_id == product.productId,
        Offcut.length >= length - 0.01,
        Offcut.length <= length + 0.01,
        Offcut.pool_key == pool_key,
        hold.visible_to_scope(),
        hold.not_foreign_marks(db),  # never another open window's provisional twin (R4)
    ).order_by(hold.own_rows_first(), *hold.own_marks_first(db)).with_for_update()

    existing = db.exec(stmt).first()
    if not existing:
        return False

    # Ledger: a remainder being un-created (the bar it came from is being
    # reassembled by an edit/cancel), so the piece ceases to exist rather than
    # returning to the pool — retired, not released.
    #
    # `remainder_piece_id` is the exact piece the original cut recorded producing.
    # Without it (a legacy deduction, or a caller that only knows a length) the
    # pooled row can only hand back whichever same-length sibling is oldest —
    # physically interchangeable, but it would attribute the retirement to the
    # wrong bar's chain, so prefer the recorded id whenever there is one.
    rem_piece = ledger.get_piece(db, remainder_piece_id)
    if rem_piece is None:
        rem_piece = ledger.claim_available_piece(db, existing, mint_if_missing=False)
    ledger.retire_piece(db, rem_piece, reason="remainder reversed by an order edit/cancel")

    if existing.quantity <= 1:
        safe_delete_offcut(db, existing)
    else:
        existing.quantity -= 1
        db.add(existing)
    return True


# ── Store-manager offcut reassignment helpers ─────────────────────────────────

def _drop_pooled_unit_for_piece(db, product, variant, piece, pool_key: str) -> None:
    """Remove the pooled `offcuts` unit a now-retired piece was contributing.

    The ledger has already decided this remainder is coming out of the pool, so
    unlike _remove_offcut this does not treat "found it" as the decision — it just
    applies it. Prefers the row the piece itself points at; falls back to a geometry
    lookup if that pointer was cleared (safe_delete_offcut nulls it when a row is
    deleted).
    """
    row = db.get(Offcut, piece.offcut_row_id) if piece.offcut_row_id else None
    if row is None:
        if piece.geom_kind == ledger.GEOM_2D:
            from core.inventory.glassOffcutService import _find_glass_offcut
            row = _find_glass_offcut(db, product, variant, piece.width, piece.height,
                                    "scrap" if piece.is_scrap else "available", pool_key)
        else:
            # The row this piece sits in carries exactly the piece's own marks
            # (holdScope.marks_for_piece) - never another window's provisional twin (R4).
            placement = (hold.same_placement_1d(db, None, hold.marks_for_piece(db, piece))
                         if hold.provisional_enabled(db) else hold.visible_to_scope())
            row = db.exec(
                select(Offcut).where(
                    Offcut.product_id == product.productId,
                    Offcut.pool_key == pool_key,
                    Offcut.length >= piece.length - 0.01,
                    Offcut.length <= piece.length + 0.01,
                    placement,
                ).order_by(hold.own_rows_first()).with_for_update()
            ).first()

    if row is None:
        logger.warning(
            f"offcut resolver: piece {piece.piece_id} is available in the ledger but has no "
            "pooled offcut row to decrement — leaving the pool alone"
        )
        return

    if row.quantity <= 1:
        safe_delete_offcut(db, row)
    else:
        row.quantity -= 1
        db.add(row)


def _return_pooled_unit_for_piece(db, product, variant, piece, pool_key: str) -> None:
    """Put a released piece's unit back into the pooled `offcuts` table."""
    row = db.get(Offcut, piece.offcut_row_id) if piece.offcut_row_id else None
    if row is not None:
        row.quantity += 1
        db.add(row)
        return

    # Inside an open window's cart change, only the window's own remainders stay private; a
    # public offcut it had consumed goes back to the public pool (holdScope.hold_for_new_row).
    # With provisional offcuts on, a 1D piece is never held: it goes back marked for the open
    # windows it still depends on, derived from its ancestry - not from whoever is handing it
    # back (a manager cancelling the order that borrowed it must not make it ordinary).
    marks: list = []
    if piece.geom_kind != ledger.GEOM_2D and hold.provisional_enabled(db):
        held_by, marks = None, hold.marks_for_piece(db, piece)
    else:
        held_by = hold.hold_for_new_row(db, piece.produced_by_item_id)
    if piece.geom_kind == ledger.GEOM_2D:
        new_row = Offcut(
            product_id=product.productId,
            variant_id=variant.variantId if variant else None,
            pool_key=pool_key,
            width=piece.width, height=piece.height, length=0.0,
            quantity=1, status="scrap" if piece.is_scrap else "available",
            held_by_order_id=held_by,
        )
    else:
        new_row = Offcut(
            product_id=product.productId,
            variant_id=variant.variantId if variant else None,
            pool_key=pool_key,
            length=piece.length,
            quantity=1, status="scrap" if piece.is_scrap else "available",
            held_by_order_id=held_by,
            provisional_for=marks,
        )
    db.add(new_row)
    db.flush()
    piece.offcut_row_id = new_row.offcutId
    db.add(piece)


def restore_specific_offcut_sources(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    sources: list,
    pool_key: Optional[str] = None,
    item_id: Optional[int] = None,
    physical_state: Optional[str] = None,
    resolution: Optional[str] = None,
    line_ref: Optional[str] = None,
) -> None:
    """
    Undo the exact offcut/stock consumption recorded in a cut line's offcut_sources.
    Called before applying a new manager-chosen set of sources, and by order
    cancel/edit to reverse a whole line's consumption. Restores every entry
    exactly as recorded, including ones a manager correction has marked
    `superseded` — see correct_profile_offcut_event's docstring: a superseded
    event still legitimately owns its own original consumption (only its
    remainder was ever corrected, never its source/offcut_id/length_used), so
    it needs restoring here exactly like any other event. A replacement event
    created alongside it is a fully separate, independent entry that gets
    restored on its own merits in the same pass.

    Phase 2: for any event recorded since the offcut ledger existed, whether the
    material can actually come back is decided by walking the piece chain
    (core/inventory/offcutResolver.py) instead of looking for a same-size offcut in
    the pool. Pre-ledger events have no piece ids and keep the size-matching path
    below unchanged. `item_id` scopes the blocker check so the item being reversed
    never blocks itself.

    Phase 3: `physical_state` / `resolution` are the operator's confirmation for this cut
    line. ALREADY_CUT overrides the chain — the bar is never recombined once the saw has
    run — and the resolution decides whether this cut's own piece comes back as stock, as
    scrap, or not at all.
    """
    from core.audit.opContext import current as current_op
    from core.inventory import offcutResolver as resolver
    from core.inventory import reversalPlan as rp

    if pool_key is None:
        pool_key = compute_pool_key(db, variant)
    op = current_op()

    def returned(piece, kind, label):
        if op is not None:
            op.add_returned(line_ref, piece, kind, label)

    # Undone LAST-IN-FIRST-OUT. A later cut is often cut out of an earlier cut's remainder
    # (qty 2 of 1.8 off a 6.0 bar: the second 1.8 comes out of the first one's 4.2). Undone in
    # the order they were made, the first cut finds its remainder still held by the second, so
    # an UNCUT bar comes back as two offcuts instead of one bar to stock. Undoing the second
    # cut first releases that remainder, and the first then recombines the whole bar.
    for src in reversed(sources):
        remainder = float(src.get("remainder_created", 0))
        length_used = float(src.get("length_used", 0))
        source_kind = src.get("source")
        rev = resolver.resolve_source(db, src, item_id=item_id, is_2d=False,
                                      physical_state=physical_state, resolution=resolution)
        if not rev.is_legacy:
            if rev.reversible:
                # Every remainder this cut produced is still exactly where it was
                # left and nothing below it is claimed, so the material recombines.
                for p in rev.remainder_pieces:
                    if p.state != ledger.STATE_AVAILABLE:
                        continue  # a leftover already deleted by hand - nothing in the pool
                    _drop_pooled_unit_for_piece(db, product, variant, p, pool_key)
                    ledger.retire_piece(db, p, reason="remainder reversed by an order edit/cancel",
                                        item_id=item_id)
                if rev.kind == resolver.KIND_FULL_UNIT:
                    _restore_simple_stock(db, product, variant, 1)
                    # The bar went back to stock whole, so it was never really drawn —
                    # retire its root piece rather than releasing it (it is a stock unit
                    # again, not a piece in the offcut pool).
                    ledger.retire_piece(db, rev.source_piece, item_id=item_id,
                                        reason="whole bar returned to stock by an edit/cancel")
                else:
                    _return_pooled_unit_for_piece(db, product, variant, rev.source_piece, pool_key)
                    ledger.release_piece(db, rev.source_piece, item_id=item_id,
                                         reason="order edit/cancel restored this cut")
                    # Back on its bar: if the bar has another leftover meanwhile (another
                    # sale's cut undone while this one held the piece), they are one piece.
                    others = (_bar_leftovers(db, rev.source_piece, exclude={rev.source_piece.piece_id})
                              if rev.source_piece in _bar_leftovers(db, rev.source_piece) else [])
                    if others and not any(hold.held_elsewhere(db, o) for o in others + [rev.source_piece]):
                        _drop_pooled_unit_for_piece(db, product, variant, rev.source_piece, pool_key)
                        joined = _merge_bar_leftover(db, product, variant, pool_key, others,
                                                     extra=float(rev.source_piece.length), extra_piece=rev.source_piece,
                                                     item_id=item_id, why="order edit/cancel restored this cut")
                        if joined is not None:
                            returned(joined, "joined", f"{joined.length:.2f} - this cut's piece back on the bar")
                    else:
                        returned(rev.source_piece, "source",
                                 f"{rev.source_piece.length:.2f} offcut this cut came from")
            elif (physical_state == rp.PHYS_NOT_CUT and not rev.retire_source
                  and _rejoin_uncut_1d(db, product, variant, src, rev, pool_key, item_id, returned)):
                # Never cut, but a later order has cut into this bar's leftover: the uncut
                # length is still part of the bar, so it goes back onto what is left of it.
                pass
            else:
                # Either part of this bar is committed to a later live order, or the
                # operator confirmed the cut has already been made. Nothing whole can go
                # back; the most this reversal frees is the length THIS cut used.
                #
                # NOTE this also applies to source == "offcut". The old code restored the
                # consumed offcut unconditionally, on the reasoning that putting back what
                # the cut took is always right — but when a later order has already cut
                # into the remainder, that double-counts: the parent offcut comes back
                # whole AND the later order keeps its own piece of it.
                if rev.retire_source:
                    # The saw has run, so the source piece physically no longer exists.
                    # Its remainders are left alone — those are real pieces on the floor.
                    ledger.retire_piece(db, rev.source_piece, item_id=item_id,
                                        reason=f"confirmed already cut — {rev.detail}")
                if rev.kind != resolver.KIND_NO_CREDIT and length_used > 0:
                    status = ("scrap" if (rev.credit_as_scrap or _is_scrap_1d(length_used, variant))
                              else "available")
                    credit: dict = {}
                    _upsert_offcut(db, product, variant, length_used, pool_key=pool_key, status=status,
                                   parent_piece=rev.source_piece, origin=ledger.ORIGIN_RESTORE_CREDIT,
                                   ledger_notes=f"partial credit — {rev.detail}", ledger_out=credit,
                                   ledger_item_id=item_id,
                                   marks_ignore_piece_id=getattr(rev.source_piece, "piece_id", None))
                    # "own" = the line's already-cut piece, which is what the answer says - not
                    # whether a source piece was on record (a pre-ledger cut has none).
                    is_cut = physical_state == rp.PHYS_ALREADY_CUT
                    returned(ledger.get_piece(db, credit.get("piece_id")), "own" if is_cut else "uncut",
                             f"{length_used:.2f} - {'the cut piece' if is_cut else 'this cut'}")
            continue

        if source_kind == "offcut":
            # Restore the consumed offcut piece — this puts back exactly what
            # this cut took, so it's correct regardless of what happened to
            # the remainder it produced afterwards; no fallback needed here.
            oc_id = src.get("offcut_id")
            oc_len = float(src.get("offcut_length", 0))
            if oc_id:
                existing = db.get(Offcut, oc_id)
                if existing:
                    existing.quantity += 1
                    db.add(existing)
                else:
                    # Offcut was fully deleted — recreate it
                    db.add(Offcut(
                        product_id=product.productId,
                        variant_id=variant.variantId if variant else None,
                        pool_key=pool_key,
                        length=oc_len,
                        quantity=1,
                    ))
            # No ledger bookkeeping in this branch: it is only reached when the event
            # carries no piece identity (src_piece is None by definition here), so
            # there is nothing to release. _remove_offcut below still retires whatever
            # piece the pooled row can offer, on a best-effort basis.
            if remainder > 0.01:
                _remove_offcut(db, product, variant, remainder, pool_key,
                               remainder_piece_id=src.get("remainder_piece_id"))
        else:
            # "full_bar": this cut consumed a whole fresh bar, producing this
            # cut's piece plus `remainder`. Restoring it is only valid if
            # that remainder is still fully intact — if it's already been
            # subdivided by another (still-live) order, part of the original
            # bar is legitimately committed elsewhere, and there is no whole
            # bar to give back. In that case the only material actually being
            # freed by this cancel/edit is the length THIS cut itself used —
            # credit that back as a new offcut instead of a phantom whole bar.
            remainder_intact = remainder <= 0.01 or _remove_offcut(
                db, product, variant, remainder, pool_key,
                remainder_piece_id=src.get("remainder_piece_id"),
            )
            if remainder_intact:
                _restore_simple_stock(db, product, variant, 1)
            elif length_used > 0:
                status = "scrap" if _is_scrap_1d(length_used, variant) else "available"
                # Only this cut's own length comes back — the rest of that bar stays
                # committed to whoever cut into it after us. No parent piece to hang it
                # off: this branch is the pre-ledger path, where the source's identity
                # was never recorded.
                _upsert_offcut(db, product, variant, length_used, pool_key=pool_key, status=status,
                               origin=ledger.ORIGIN_RESTORE_CREDIT,
                               ledger_notes="partial credit (legacy event): the bar was already subdivided")


def _rejoin_uncut_1d(db, product, variant, src: dict, rev, pool_key: str,
                     item_id: Optional[int], returned) -> bool:
    """A cut confirmed NOT made, on a bar a later order has since cut into.

    Physically the bar was never split at this cut, so this cut's length is still attached
    to whatever is left of the bar - wherever the later cuts have got to (offcutResolver
    .chain_walk follows them). That leftover and this length become ONE piece again:
    6.00 never cut + 7.00 left after order #B's 8.00 = one 13.00 piece, not a 6.00 and a
    7.00. In one dimension a cut from a bar always leaves one contiguous piece, which is
    what makes this exact rather than an estimate.

    When the later cuts used the leftover up exactly, there is nothing at the end of the chain
    to join - but the bar can still have an uncut leftover from an EARLIER "not cut" that also
    had nothing to join (several sale windows on one bar, released one after another). That is
    the same piece on the rack, so this length joins it. With none either, this length IS what
    is left of the bar: it becomes a rejoin piece of its own, for the next "not cut" to join.
    (Credited as separate pieces instead, three released windows left 1.5 + 3.0 + 3.5 in the
    records where the rack has one 8.0.)

    Returns False (caller credits this cut's own length on its own, as before) only when the
    leftover is an open window's private one (provisional offcuts off).
    """
    from core.inventory import offcutResolver as resolver

    length_used = float(src.get("length_used", 0) or 0)
    if length_used <= 0 or rev.source_piece is None:
        return False
    leaves = []
    if rev.remainder_pieces:
        _, leaf = resolver.chain_walk(db, rev.remainder_pieces[0], exclude_item_ids={item_id} if item_id else ())
        if leaf is not None and leaf.geom_kind == ledger.GEOM_1D:
            leaves.append(leaf)
    # Whatever else is left of this bar is the same piece on the rack (one leftover per bar).
    leaves += _bar_leftovers(db, rev.source_piece, exclude={l.piece_id for l in leaves})
    if any(hold.held_elsewhere(db, l) for l in leaves):
        # What is left of the bar is an open sale window's private remainder: that window
        # gives it back whole when it closes. Credit only this cut's own length.
        return False
    joined = _merge_bar_leftover(db, product, variant, pool_key, leaves, extra=length_used, extra_piece=rev.source_piece,
                                 item_id=item_id, why="cut confirmed not made")
    if joined is not None:
        returned(joined, "joined",
                 f"{joined.length:.2f} = {length_used:.2f} never cut + {joined.length - length_used:.2f} left on the bar"
                 if leaves else f"{length_used:.2f} never cut - all that is left of the bar")
    return True


def _bar_leftovers(db, piece, exclude=()) -> list:
    """The leftovers of the stock bar `piece` belongs to that are still in the pool and never
    left the bar physically: cut remainders and rejoins, not a piece returned after it was
    already cut (restore credit), a re-measured part (correction) or anything under one. A bar
    cut from one end has ONE such piece; records holding more (several sale windows released in
    turn) are merged by _merge_bar_leftover."""
    if piece is None or not piece.root_piece_id:
        return []
    tree = {p.piece_id: p for p in db.exec(select(OffcutPiece).where(
        OffcutPiece.root_piece_id == piece.root_piece_id)).all()}
    root = tree.get(piece.root_piece_id)
    if root is None or root.origin != ledger.ORIGIN_STOCK_UNIT or root.geom_kind != ledger.GEOM_1D:
        return []
    separate = (ledger.ORIGIN_RESTORE_CREDIT, ledger.ORIGIN_CORRECTION, ledger.ORIGIN_MANUAL_ENTRY, ledger.ORIGIN_LEGACY)

    def on_the_bar(p):
        cur = p
        while cur is not None:
            if cur.origin in separate:
                return False
            cur = tree.get(cur.parent_piece_id) if cur.parent_piece_id else None
        return True
    return sorted((p for p in tree.values()
                   if p.piece_id not in exclude and p.state == ledger.STATE_AVAILABLE
                   and p.geom_kind == ledger.GEOM_1D and p.offcut_row_id is not None
                   and p.origin in (ledger.ORIGIN_CUT_REMAINDER, ledger.ORIGIN_REJOIN) and on_the_bar(p)),
                  key=lambda p: p.piece_id)


def _merge_bar_leftover(db, product, variant, pool_key, parts: list, *, extra: float, extra_piece,
                        item_id, why: str):
    """Put `parts` (leftovers of one bar, in the pool) and `extra` (length coming back to the bar
    - a cut never made, or a piece released) together as ONE piece: the bar's leftover. If that
    is the whole bar, it goes back to stock instead (returns None). `extra_piece` is the piece the
    extra length was recorded on; it and the parts are joined into the new piece."""
    length = round(sum(float(p.length) for p in parts) + extra, 4)
    for p in parts:
        _drop_pooled_unit_for_piece(db, product, variant, p, pool_key)
    root = ledger.get_piece(db, (parts[0] if parts else extra_piece).root_piece_id)
    if (root is not None and root.origin == ledger.ORIGIN_STOCK_UNIT and root.geom_kind == ledger.GEOM_1D
            and root.length and length >= float(root.length) - 0.01):
        # Every cut on this bar is undone: it is whole again - back to stock, not an "offcut".
        bar_variant = db.get(Variant, root.variant_id) if root.variant_id else variant
        _restore_simple_stock(db, product, bar_variant, 1)
        for part in parts + [extra_piece]:
            ledger.retire_piece(db, part, item_id=item_id, reason=f"{why} - the whole bar is back in stock")
        return None
    status = "scrap" if _is_scrap_1d(length, variant) else "available"
    out: dict = {}
    parent = parts[0] if parts else extra_piece
    _upsert_offcut(db, product, variant, length, pool_key=pool_key, status=status,
                   parent_piece=parent, origin=ledger.ORIGIN_REJOIN, ledger_out=out,
                   ledger_item_id=item_id, marks_ignore_piece_id=getattr(extra_piece, "piece_id", None),
                   ledger_notes=f"{why}: {extra:.2f} back on the bar" + (
                       f" + {length - extra:.2f} left on it" if parts else " - all that is left of it"))
    joined = ledger.get_piece(db, out.get("piece_id"))
    # The parts now live in the joined piece; superseded_by lets a later reversal on this bar
    # follow the material there.
    ledger.join_into(db, parts + [extra_piece], joined, item_id=item_id,
                     reason=f"{why} - one leftover per bar")
    return joined


def _consume_offcut_sources(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    sources: list,
    item_id: Optional[int] = None,
    pool_key: Optional[str] = None,
) -> list:
    """
    Consume a list of caller-specified offcuts.  Uses SELECT FOR UPDATE to
    prevent concurrent double-use of the same offcut.

    sources: list of {"offcut_id": int, "length_used": float}
    Returns: list of recorded source dicts (same shape as offcut_sources).
    Raises ValueError if any offcut is unavailable or too short.
    """
    if pool_key is None:
        pool_key = compute_pool_key(db, variant)
    result = []
    for s in sources:
        oc_id = int(s["offcut_id"])
        length_used = float(s["length_used"])

        # Lock the row to prevent concurrent use
        locked = db.exec(
            select(Offcut)
            .where(Offcut.offcutId == oc_id)
            .with_for_update()
        ).first()

        if not locked:
            raise ValueError(f"Offcut #{oc_id} no longer exists")
        hold.assert_usable(locked)
        if locked.quantity < 1:
            raise ValueError(f"Offcut #{oc_id} is no longer available (qty=0)")
        if locked.length < length_used - 0.02:
            raise ValueError(
                f"Offcut #{oc_id} ({locked.length:.2f} ft) is too short "
                f"for the requested {length_used:.2f} ft"
            )

        notice = _pending_source_notice(db, locked.source_item_id)
        remainder = round(locked.length - length_used, 4)

        # Ledger: same claim-then-consume as the automatic best-fit path, so a
        # manager's manual pick builds the same chain an engine-chosen cut does. A pick of a
        # piece this edit returned names that exact piece.
        src_piece = None
        prefer = ledger.get_piece(db, s.get("prefer_piece_id"))
        if prefer is not None and prefer.state == "available" and prefer.offcut_row_id == oc_id:
            src_piece = prefer
        if src_piece is None:
            src_piece = ledger.claim_available_piece(db, locked)
        ledger.consume_piece(db, src_piece, item_id=item_id, cut_geom=ledger.geom_1d(length_used))
        note_cut(item_id, _is_exact_own(current_op(), src_piece, locked.length - length_used))

        locked.quantity -= 1
        if locked.quantity == 0:
            safe_delete_offcut(db, locked)
        else:
            db.add(locked)

        remainder_status = "scrap" if remainder > 0.01 and _is_scrap_1d(remainder, variant) else "available"
        rem_ledger: dict = {}
        if remainder > 0.01:
            _upsert_offcut(db, product, variant, remainder, source_item_id=item_id, pool_key=pool_key,
                           status=remainder_status, parent_piece=src_piece, ledger_out=rem_ledger)

        entry = {
            "source": "offcut",
            "offcut_id": oc_id,
            "offcut_length": locked.length,
            "length_used": length_used,
            "remainder_created": remainder if remainder > 0.01 else 0,
            "remainder_status": remainder_status if remainder > 0.01 else None,
            "source_piece_id": src_piece.piece_id if src_piece else None,
            "remainder_piece_id": rem_ledger.get("piece_id"),
        }
        if notice is not None:
            entry["pending_source_notice"] = notice
        result.append(entry)

    return result


def apply_manual_cut_selection(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    selected_sources: list,
    required_total_length: float,
    full_length: float,
    item_id: Optional[int] = None,
    pool_key: Optional[str] = None,
    allow_offcuts: bool = True,
) -> list:
    """
    Consume cashier-specified offcuts for a cut at order-creation time.
    selected_sources may fall short of required_total_length — any shortfall
    is fulfilled the same way as the automatic path (_fulfill_one_cut_via_best_fit):
    an existing offcut that fits the shortfall (exact or larger) is used first;
    only if none fits does it fall back to a fresh full bar.

    selected_sources: list of {"offcut_id": int, "length_used": float}
    Returns: list of recorded source dicts (same shape as offcut_sources).
    Raises ValueError if over-selected, an offcut is unavailable, or the
    shortfall can't be covered by a single fresh bar.
    """
    if pool_key is None:
        pool_key = compute_pool_key(db, variant)

    selected_total = sum(float(s["length_used"]) for s in selected_sources)
    if selected_total > required_total_length + 0.02:
        raise ValueError(
            f"Selected offcut lengths ({selected_total:.2f} ft) exceed "
            f"the required cut ({required_total_length:.2f} ft)"
        )

    result = _consume_offcut_sources(db, product, variant, selected_sources, item_id, pool_key)

    shortfall = round(required_total_length - selected_total, 4)
    if shortfall > 0.01:
        result.append(_fulfill_one_cut_via_best_fit(db, product, variant, shortfall, full_length, item_id, pool_key,
                                                    allow_offcuts=allow_offcuts))

    return result


def _upsert_offcut(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    length: float,
    source_item_id: Optional[int] = None,
    pool_key: Optional[str] = None,
    status: str = "available",
    parent_piece=None,
    origin: str = ledger.ORIGIN_CUT_REMAINDER,
    ledger_notes: Optional[str] = None,
    ledger_out: Optional[dict] = None,
    ledger_item_id: Optional[int] = None,
    marks_ignore_piece_id: Optional[int] = None,
) -> int:
    """
    Create a new offcut record or increment the quantity if one of the
    same length (±1mm tolerance) already exists IN THE SAME POOL (see
    core/inventory/poolKey.py — every variant sharing the same non-size
    attributes as `variant`, not just `variant` itself).

    `source_item_id` tags which OrderItem's cutting job produced this remainder
    (see the 2D equivalent, glassOffcutService._upsert_glass_offcut, for the full
    merge-policy rationale — overwritten on merge only when a real id is given).

    `status` — callers pass "scrap" (via _is_scrap_1d) for a remainder below the
    variant's min_usable threshold so it's tracked for waste reporting but never
    offered as a pickable offcut; a merge onto an existing row never changes its
    status since same length + same variant's threshold always classifies the
    same way.

    `parent_piece` — the OffcutPiece this remainder was physically cut out of (the
    consumed offcut, or the fresh bar minted for a full-bar cut). This is the link
    the reversal resolver walks; pass it wherever the caller knows it. Returns the
    pooled row's id, which the ledger keeps as an advisory projection pointer (and
    which mirrors what the 2D _upsert_glass_offcut has always returned).

    `marks_ignore_piece_id` — a reversal handing material back hangs it off the piece the
    reversing item had consumed; that claim is being given up, so it must not make the
    returned material provisional (holdScope.marks_for_new_piece).
    """
    if pool_key is None:
        pool_key = compute_pool_key(db, variant)

    # Switch off: an open window's remainder is kept in a row of its own, private to that
    # window until it closes. On: it is public but marked provisional for the open windows it
    # depends on (core/inventory/holdScope.py). Either way it never merges into a row of a
    # different hold or marks.
    held_by, marks = hold.placement_1d(
        db, hold.marks_for_new_piece(db, parent_piece, ignore_piece_id=marks_ignore_piece_id))
    stmt = select(Offcut).where(
        Offcut.product_id == product.productId,
        Offcut.length >= length - 0.001,
        Offcut.length <= length + 0.001,
        Offcut.pool_key == pool_key,
        hold.same_placement_1d(db, held_by, marks),
    ).with_for_update()

    existing = db.exec(stmt).first()
    if existing:
        existing.quantity += 1
        if source_item_id is not None:
            existing.source_item_id = source_item_id
        db.add(existing)
        row_id = existing.offcutId
    else:
        new_row = Offcut(
            product_id=product.productId,
            variant_id=variant.variantId if variant else None,
            pool_key=pool_key,
            length=length,
            quantity=1,
            status=status,
            source_item_id=source_item_id,
            held_by_order_id=held_by,
            provisional_for=marks,
        )
        db.add(new_row)
        db.flush()  # assign a real id now, for the ledger's projection pointer
        row_id = new_row.offcutId

    # Ledger: this pooled row just gained one physical piece. Recorded with its
    # own identity and parentage even though the row itself merges it away.
    minted = ledger.mint_piece(
        db,
        product_id=product.productId,
        variant_id=variant.variantId if variant else None,
        pool_key=pool_key,
        geom=ledger.geom_1d(length),
        origin=origin,
        parent=parent_piece,
        # A reversal credits material on behalf of the item it is reversing. That item is
        # about to be deleted, so it goes into the ledger (plain int) and never into
        # offcuts.source_item_id (a foreign key).
        produced_by_item_id=source_item_id if source_item_id is not None else ledger_item_id,
        offcut_row_id=row_id,
        is_scrap=(status == "scrap"),
        notes=ledger_notes,
    )
    if ledger_out is not None:
        ledger_out["piece_id"] = minted.piece_id if minted else None
    return row_id


# ── Manager-facing correction (1D analogue of glassOffcutService.correct_glass_offcut_event) ──

def correct_profile_offcut_event(
    db: Session,
    product: Product,
    variant: Optional[Variant],
    event: dict,
    new_remainder_length: float,
    replace_source: bool,
    forced_offcut_id: Optional[int] = None,
    force_new_bar: bool = False,
    item_id: Optional[int] = None,
) -> dict:
    """
    Manager-facing correction for a single 1D (bar/profile) offcut_sources entry
    — the 1D analogue of glassOffcutService.correct_glass_offcut_event, mirroring
    its shape exactly: two independent corrections, the remainder edit always
    applied, source replacement layered on top only if asked for.

      - remainder correction (always applied): reverses the remainder THIS
        event recorded (_remove_offcut) and records new_remainder_length
        instead (_upsert_offcut) — 0 means nothing usable was left (e.g. the
        source was damaged). The event's own source/offcut_id/length_used
        fields are NEVER touched here, exactly like glass never touches an
        event's own source/offcut_id when correcting remainders_created —
        this is the ONLY way material from the original source re-enters the
        pool. If replace_source below also says length_used didn't really
        come from here, the manager is trusted to type what the source
        actually still is — e.g. its full original offcut_length if none of
        it was really used, or something smaller if it was partly damaged.

      - source replacement (replace_source=True): length_used didn't actually
        come from the recorded source — resolves a fresh, INDEPENDENT
        consumption of that same length from the CURRENT pool
        (forced_offcut_id, or the normal best-fit pick if not given — same
        forced-then-fallback shape as apply_manual_cut_selection) and returns
        it as a separate replacement event, exactly like glass's
        resolve_replacement_pieces for a failed cut. Crucially, this function
        never reverses/restores the original event's own source consumption
        first — unlike a restore-then-refill approach, there's nothing to
        exclude from the search: the original source was never put back in
        the pool to begin with, so the replacement pick can't trivially
        re-select the very thing it's replacing. The original event is
        marked superseded=True purely to block a SECOND replace_source call
        from supplying length_used twice over — it still legitimately owns
        its own original consumption (now with the corrected remainder above)
        and is restored completely normally, like any other event, if the
        order is later cancelled or edited.

    Returns {"before": <snapshot of the event's own fields beforehand>,
    "after": <the event's own fields afterward>, "replacement_event": <new
    offcut_sources-shaped dict, or None>}.
    """
    if "cuts" in event or "remainders_created" in event:
        raise ValueError("This cutting event isn't a correctable 1D profile-cut event")
    if replace_source and event.get("superseded"):
        raise ValueError("This cutting event's cut has already been replaced by an earlier correction")
    if new_remainder_length < 0:
        raise ValueError("Corrected remainder length must be zero or positive")

    before = {
        "source": event.get("source"), "offcut_id": event.get("offcut_id"),
        "offcut_length": event.get("offcut_length"), "length_used": event.get("length_used"),
        "remainder_created": event.get("remainder_created", 0),
        "remainder_status": event.get("remainder_status"),
    }

    # ── Remainder correction — always applied ───────────────────────────────
    # The exact recorded piece is retired, and the corrected one hangs off the same source
    # with its id recorded, so a later edit/cancel (or "never used") can follow the chain.
    old_remainder = float(event.get("remainder_created", 0) or 0)
    new_remainder = round(float(new_remainder_length), 4)
    # A remainder that is no longer in the pool (a later order cut it, or it was deleted by hand)
    # is not this event's to re-record: removing it by length and adding it back put a length
    # another order had already cut back into the pool. Unchanged, it stays exactly as recorded.
    old_piece = ledger.get_piece(db, event.get("remainder_piece_id")) if old_remainder > 0.01 else None
    keep_recorded = False
    if old_piece is not None and old_piece.state != ledger.STATE_AVAILABLE:
        keep_recorded = abs(new_remainder - old_remainder) <= 0.01
        if not keep_recorded and old_piece.state == ledger.STATE_CONSUMED:
            from core.ordering.visibility import order_label
            who = order_label(db, old_piece.consumed_by_order_id) if old_piece.consumed_by_order_id else "a later sale"
            raise ValueError(f"The {old_remainder:g} remainder was already cut by {who}, so it can't be changed "
                             "here. Leave it as it is, or correct that order's cut first.")
        # nothing in the pool to take out (deleted by hand, if not kept)
    elif old_piece is not None:
        # Out of its own row, never a same-length twin found by length - with shared leftovers on,
        # a window's provisional remainder isn't found that way at all, so the corrected length
        # used to be added beside the old one.
        _drop_pooled_unit_for_piece(db, product, variant, old_piece, compute_pool_key(db, variant))
        ledger.retire_piece(db, old_piece, reason="remainder corrected by a manager")
    elif old_remainder > 0.01:  # a pre-ledger cut: only its length is known
        _remove_offcut(db, product, variant, old_remainder, remainder_piece_id=event.get("remainder_piece_id"))
    if not keep_recorded:
        new_remainder_status = "scrap" if new_remainder > 0.01 and _is_scrap_1d(new_remainder, variant) else "available"
        rem_ledger: dict = {}
        if new_remainder > 0.01:
            _upsert_offcut(db, product, variant, new_remainder, status=new_remainder_status,
                           parent_piece=ledger.get_piece(db, event.get("source_piece_id")),
                           origin=ledger.ORIGIN_CORRECTION, ledger_notes="remainder corrected by a manager",
                           ledger_out=rem_ledger)
        event["remainder_created"] = new_remainder if new_remainder > 0.01 else 0
        event["remainder_status"] = new_remainder_status if new_remainder > 0.01 else None
        if "remainder_piece_id" in event or rem_ledger.get("piece_id"):
            event["remainder_piece_id"] = rem_ledger.get("piece_id")

    if not replace_source:
        return {"before": before, "after": dict(event), "replacement_event": None}

    # ── Source replacement — independent of the remainder edit above ────────
    replacement_event = resolve_profile_replacement(db, product, variant, float(event.get("length_used", 0)),
                                                    forced_offcut_id, force_new_bar, item_id=item_id)

    event["superseded"] = True

    return {"before": before, "after": dict(event), "replacement_event": replacement_event}


def resolve_profile_replacement(db: Session, product: Product, variant: Optional[Variant], length_used: float,
                                forced_offcut_id: Optional[int] = None, force_new_bar: bool = False,
                                item_id: Optional[int] = None) -> dict:
    """Supply a corrected cut of `length_used`: the manager's chosen offcut, a fresh bar, or
    the normal best fit. `item_id`: the order item it is for - recorded in the ledger as
    holding the material, and tagged on the leftover."""
    if forced_offcut_id is not None:
        return _consume_offcut_sources(
            db, product, variant, [{"offcut_id": forced_offcut_id, "length_used": length_used}], item_id,
        )[0]
    return _fulfill_one_cut_via_best_fit(db, product, variant, length_used, _get_full_length(product, variant),
                                         item_id, allow_offcuts=not force_new_bar)
