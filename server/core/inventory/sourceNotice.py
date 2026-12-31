"""What the cutter is told about a cut's source - worked out when an order is SHOWN, never stored.

Three things are brought up to date for every order shown (the worksheet, the order screens, the
cutting queue), on a copy of its details:

1. The PHYSICAL source of a bar cut (1D) - `src["physical"]`.
   A cut's record says which piece it came from, in the order the cuts were RECORDED. On the
   floor, bars are cut in the order sales are CONFIRMED (the cutting queue). With provisional
   offcuts the two can differ: a checkout cuts 5ft from an open window's 7ft leftover, but that
   window hasn't paid, so the 7ft doesn't exist - the bar is still whole. Whoever is confirmed
   first opens the bar.

   A bar's records are one chain (each cut of a piece leaves at most one leftover; a rejoin
   hangs off the end), so physically the bar just gets shorter, one real cut at a time:

       physical length = bar length - the cuts on that bar that come FIRST
                         (sales confirmed before this one, cuts already reported done, and
                          this order's own earlier cuts on the bar)

   An open window, a released one and a sale reversed "not cut" never come first. When the cuts
   recorded ABOVE this one on the chain are exactly the ones that come first - every ordinary
   sale, manager corrections included - the record is right and nothing is added. Otherwise the
   worksheet shows the real source, "New bar" or "the 16ft piece left after Order #356's cut",
   and what is really left.
   Example: a window cuts 14ft from a 21ft bar (7ft left, provisional); order 356 cuts 5ft of
   that 7ft and is confirmed first. Order 356: New bar, CUT 5, KEEP 16. The window, confirmed
   later: the 16ft piece left after Order #356's cut, CUT 14, KEEP 2. One bar, both sheets agree.

2. The `pending_source_notice` (the piece is what another sale's cut will leave, and that cut
   isn't reported yet): worked out from the piece's history (_whose_leftover), with that sale's
   receipt number. Gone once that cut is reported, once this one is, and whenever (1) has
   replaced the source; (3) gives its own.

(1) runs only while provisional offcuts are switched on. With them off a leftover can't be sold
before its bar is paid for, so the record already names the piece the cutter should pick up.
Confirmation order still differed from it now and then (a sale held open for a while), and the
sheet then named a bar or a length that wasn't on the rack: 17 of 1,650 bar cuts.

3. A cut that was NEVER MADE (_uncut_1d, _uncut_2d) - whatever the setting.
   Order A cuts 14ft from a 21ft bar, order B 5ft from the 7ft left, then A is edited or
   cancelled and its cut answered "not cut". B's record still says "the 7ft offcut", which does
   not exist: the bar is whole. So B's worksheet gets the real source, a new bar, CUT 5, KEEP 16.
   The 16ft piece keeps the number the edit gave it, so whatever is cut from it next names the
   same piece, and is told it depends on order B. The same for glass: B's leftover is still part
   of the sheet, so the sheet is fetched and that part cut off it first.
   `because_order_no` names order A: that is what made an already printed worksheet wrong.
"""
import copy
from typing import Optional

from sqlalchemy.orm import selectinload
from sqlmodel import Session, select

_LIVE = ("confirmed", "completed")  # sales whose cuts are going to happen


def _ended_as(db: Session, piece, reason_prefix: str) -> bool:
    """Was this piece retired with a reason starting like this?"""
    from entities.offcutLedger import EVENT_RETIRED, OffcutPieceEvent

    last = db.exec(select(OffcutPieceEvent).where(
        OffcutPieceEvent.piece_id == piece.piece_id, OffcutPieceEvent.event == EVENT_RETIRED)
        .order_by(OffcutPieceEvent.seq.desc())).first()
    return bool(last) and str((last.payload or {}).get("reason") or "").startswith(reason_prefix)


def _ended_at(db: Session, piece):
    """When this piece was retired, or None."""
    from entities.offcutLedger import EVENT_RETIRED, OffcutPieceEvent

    return db.exec(select(OffcutPieceEvent.at).where(
        OffcutPieceEvent.piece_id == piece.piece_id, OffcutPieceEvent.event == EVENT_RETIRED)
        .order_by(OffcutPieceEvent.seq.desc())).first()


def _never_cut(db: Session, piece) -> bool:
    """A cut was recorded on this piece, and its order's edit or cancel then said it was never
    made, while later orders kept what they had taken from the leftover."""
    from core.inventory import offcutLedger as ledger
    from entities.offcutLedger import GEOM_1D, ORIGIN_REJOIN, STATE_RETIRED

    if piece is None or piece.state != STATE_RETIRED or piece.consumed_by_order_id is None:
        return False
    if piece.geom_kind == GEOM_1D:
        joined = ledger.get_piece(db, piece.superseded_by_piece_id)
        return joined is not None and joined.origin == ORIGIN_REJOIN
    return _ended_as(db, piece, ledger.NOT_CUT_REASON)


def _already_cut(db: Session, piece) -> bool:
    """Its order was edited or cancelled, and the cut answered "already cut": it was made."""
    from core.inventory import offcutLedger as ledger
    from entities.offcutLedger import STATE_RETIRED

    return (piece.state == STATE_RETIRED and piece.consumed_by_order_id is not None
            and _ended_as(db, piece, ledger.ALREADY_CUT_REASON))


def _order_ref(db: Session, order_id: Optional[int], fallback=None) -> Optional[dict]:
    from entities.orders import Order

    order = db.get(Order, order_id) if order_id else None
    if order is None:
        return fallback
    return {"order_id": order.orderId, "order_no": order.order_no or order.orderId, "customer_name": order.customer_name}


def _to_be_cut_by(db: Session, piece, order) -> Optional[dict]:
    """The other sale that is to cut `piece` and hasn't reported it, or None."""
    from entities.offcutLedger import STATE_CONSUMED
    from entities.orderItems import OrderItem
    from entities.orders import Order

    if piece is None or piece.state != STATE_CONSUMED or not piece.consumed_by_item_id:
        return None
    item = db.get(OrderItem, piece.consumed_by_item_id)
    if item is None or item.cutting_completed or item.order_id == order.orderId:
        return None
    other = db.get(Order, item.order_id)
    return _order_ref(db, item.order_id) if other is not None and other.status in _LIVE else None


def _uncut_1d(db: Session, order, src: dict) -> tuple:
    """(physical, notice) of a bar cut whose bar has a cut on it that was never made, else
    (None, None). Goes by the order the cuts were RECORDED (see 3 in the module docstring)."""
    from core.inventory import offcutLedger as ledger
    from entities.offcutLedger import GEOM_1D, ORIGIN_CUT_REMAINDER, ORIGIN_STOCK_UNIT, STATE_AVAILABLE, STATE_CONSUMED
    from entities.orderItems import OrderItem
    from entities.variants import Variant

    piece = ledger.get_piece(db, src.get("source_piece_id"))
    if piece is None or piece.geom_kind != GEOM_1D or not piece.parent_piece_id or not piece.consumed_at:
        return None, None
    bar = ledger.stick(db, piece)
    top = bar[0]
    unmade = [p for p in bar if p is not piece and _never_cut(db, p)]
    if not any((p.consumed_at, p.piece_id) < (piece.consumed_at, piece.piece_id) for p in unmade):
        return None, None

    before, after = [], []  # (consumed_at, piece, length, item): the real cuts on this bar
    for p in bar:
        if p is piece or p in unmade or p.consumed_by_order_id is None or not p.consumed_at:
            continue
        item = db.get(OrderItem, p.consumed_by_item_id) if p.consumed_by_item_id else None
        if p.state == STATE_CONSUMED and item is not None:
            entry = _cut_entry(item, p.piece_id)
            if entry is None:
                return None, None  # can't read that cut back
            length = entry[2]
        elif _already_cut(db, p):
            length = ledger.cut_length(db, p)
            if not length:
                return None, None
        else:
            continue  # a claim that was given back
        (before if (p.consumed_at, p.piece_id) < (piece.consumed_at, piece.piece_id) else after).append(
            (p.consumed_at, p.piece_id, p, length, item))
    before.sort(key=lambda c: c[:2])
    after.sort(key=lambda c: c[:2])

    length = round(float(top.length) - sum(c[3] for c in before), 4)
    used = float(src.get("length_used") or 0)
    recorded = float(src.get("offcut_length") or 0)
    if length < max(used, recorded) - 0.01:
        return None, None  # the records don't add up: show what is recorded
    previous = before[-1] if before else None
    # The cut before this one may still have to be made: that order's worksheet comes first.
    notice = _to_be_cut_by(db, previous[2], order) if previous else None

    def number(cut) -> Optional[int]:
        """The piece number of what a cut leaves on the bar: KEEP on its worksheet, Source on the
        next one's, and what the cutter wrote on the piece. Length that was never cut may have
        been joined onto it since, as a piece with a new number: that one counts when the cut was
        still to be made then."""
        _, _, p, _, item = cut
        left = next((c for c in bar if c.parent_piece_id == p.piece_id and c.origin == ORIGIN_CUT_REMAINDER
                     and c.produced_by_item_id == p.consumed_by_item_id), None)
        made = item.cutting_completed_at if item is not None else _ended_at(db, p)
        cuts = before + [here] + after
        size = float(top.length) - sum(c[3] for c in cuts if c[:2] <= cut[:2])
        following = next((c for c in cuts if c[:2] > cut[:2]), None)
        while left is not None and left.superseded_by_piece_id and abs(float(left.length) - size) > 0.01:
            joined = ledger.get_piece(db, left.superseded_by_piece_id)
            if (made and joined.produced_at > made) or (following and joined.produced_at > following[0]):
                break  # the cutter had written a number by then / it is what a later cut left
            left = joined
        if left is None:  # recorded as used up, but the bar goes on: a cut before it was never made
            left = following[2] if following else next(
                (c for c in bar if c.state == STATE_AVAILABLE and c.offcut_row_id is not None), None)
        return left.piece_id if left is not None else None

    here = (piece.consumed_at, piece.piece_id, piece, used, db.get(OrderItem, piece.consumed_by_item_id))
    source = number(previous) if previous else None if top.origin == ORIGIN_STOCK_UNIT else top.piece_id
    if abs(length - recorded) < 0.01 and source == piece.piece_id:
        return None, notice  # the piece the record names, once the cut before it is made
    keep = round(length - used, 4)
    variant = db.get(Variant, top.variant_id) if top.variant_id else None
    left_by = _order_ref(db, previous[2].consumed_by_order_id, {}) if previous else {}
    because = _order_ref(db, max(unmade, key=lambda p: p.piece_id).consumed_by_order_id, {})
    return {
        "kind": "piece" if source else "new_bar",
        "length": length,
        "piece_id": source,
        "after_order_no": left_by.get("order_no"),
        "keep": keep if keep > 0.01 else 0,
        "keep_status": None if keep <= 0.01 else (
            "scrap" if keep < ((variant.min_usable if variant else None) or 0.0) else "available"),
        "keep_piece_id": number(here) if keep > 0.01 else None,
        "because_order_no": because.get("order_no"),
    }, notice


def _uncut_2d(db: Session, order, src: dict) -> tuple:
    """(physical, notice) of a glass cut whose source is still part of a sheet (or offcut) that
    was never cut, else (None, None). Whoever took a part of it first fetches the sheet and cuts
    their part off; the parts of the others exist from then on."""
    from core.inventory import offcutLedger as ledger
    from entities.offcutLedger import GEOM_2D, ORIGIN_STOCK_UNIT, STATE_AVAILABLE, STATE_CONSUMED, STATE_RETIRED
    from entities.orderItems import OrderItem

    piece = ledger.get_piece(db, src.get("source_piece_id"))
    if piece is None or piece.geom_kind != GEOM_2D:
        return None, None
    sheet, parent = None, ledger.get_piece(db, piece.parent_piece_id)
    while _never_cut(db, parent):
        sheet, parent = parent, ledger.get_piece(db, parent.parent_piece_id)
    if sheet is None:
        return None, None

    parts, stack = [], [sheet]
    while stack:
        for p in ledger.children(db, stack.pop().piece_id):
            if _never_cut(db, p):
                stack.append(p)
            elif p.state == STATE_RETIRED:
                if _already_cut(db, p):
                    return None, None  # the sheet has been cut up: the parts exist
            else:
                parts.append(p)
    takers = []
    for p in parts:
        item = db.get(OrderItem, p.consumed_by_item_id) if p.state == STATE_CONSUMED and p.consumed_by_item_id else None
        if item is None:
            continue
        if item.cutting_completed_at is not None:
            return None, None      # the same: somebody has cut their part off
        takers.append(p)
    if piece not in takers:
        return None, None
    first = min(takers, key=lambda p: (p.consumed_at, p.piece_id))
    if first is not piece:
        return None, _to_be_cut_by(db, first, order)
    because = _order_ref(db, sheet.consumed_by_order_id, {})
    new_sheet = sheet.origin == ORIGIN_STOCK_UNIT
    return {
        "kind": "new_sheet" if new_sheet else "piece",
        "width": sheet.width, "height": sheet.height,
        "piece_id": None if new_sheet else sheet.piece_id,
        # What stays behind once this cut's own part is off the sheet.
        "keep": [{"width": p.width, "height": p.height, "piece_id": p.piece_id,
                  "status": "scrap" if p.is_scrap else "available"}
                 for p in sorted(parts, key=lambda p: -(p.width or 0) * (p.height or 0)) if p is not piece],
        "because_order_no": because.get("order_no"),
    }, _to_be_cut_by(db, parent, order)  # the sheet can itself be what another order is to leave


def _cut_entry(item, piece_id: int) -> Optional[tuple]:
    """(line_idx, src_idx, length_used) of the entry in `item` that consumed `piece_id`."""
    for li, line in enumerate((item.details or {}).get("lineItems") or []):
        if not isinstance(line, dict):
            continue
        for si, s in enumerate(line.get("offcut_sources") or []):
            if isinstance(s, dict) and s.get("source_piece_id") == piece_id and "cuts" not in s:
                return li, si, float(s.get("length_used") or 0)
    return None


def _physical_1d(db: Session, order, item_id: Optional[int], pos: tuple, src: dict) -> Optional[dict]:
    """The real source of one bar cut, or None when the record already says it (or it can't be
    worked out safely - then the record is shown, as always). `pos` = (line_idx, src_idx) of
    `src` in its item, to order this order's own cuts on the same bar."""
    from core.inventory import offcutLedger as ledger
    from entities.offcutLedger import GEOM_1D, ORIGIN_STOCK_UNIT, STATE_CONSUMED
    from entities.orderItems import OrderItem
    from entities.orders import Order
    from entities.variants import Variant

    if order is None or src.get("superseded") or "cuts" in src:
        return None
    piece = ledger.get_piece(db, src.get("source_piece_id"))
    if piece is None or piece.geom_kind != GEOM_1D or not piece.root_piece_id:
        return None
    # The whole bar's chain in one query.
    chain = {p.piece_id: p for p in ledger.stick(db, piece)}
    root = chain.get(piece.root_piece_id)
    if root is None or root.origin != ORIGIN_STOCK_UNIT or not root.length:
        return None  # not a bar from stock, or a piece that has left its bar
    this_item = db.get(OrderItem, item_id) if item_id else None
    this_cut = bool(this_item and this_item.cutting_completed_at)
    me = (item_id or 0,) + tuple(pos)

    first, first_len, named = set(), 0.0, None
    for p in chain.values():
        if p.piece_id != piece.piece_id and _already_cut(db, p):
            made = ledger.cut_length(db, p)  # its order was changed since; the cut is still a cut
            if not made:
                return None
            first.add(p.piece_id)
            first_len += made
            continue
        if p.piece_id == piece.piece_id or p.state != STATE_CONSUMED or not p.consumed_by_item_id:
            continue
        item = db.get(OrderItem, p.consumed_by_item_id)
        if item is None:
            continue  # a dead claim (the item was replaced): that cut never happens
        o = db.get(Order, item.order_id)
        entry = _cut_entry(item, p.piece_id)
        if o is None or entry is None:
            return None  # can't read that cut back: show the record
        if o.orderId == order.orderId:
            comes_first = (item.item_id, entry[0], entry[1]) < me
        elif o.status not in _LIVE:
            comes_first = False  # an open window, or a sale closed before cutting
        else:
            comes_first = ((item.cutting_completed_at is not None and not this_cut)
                           or (o.created_at, o.orderId) < (order.created_at, order.orderId))
            if comes_first and (named is None or (o.created_at, o.orderId) > (named.created_at, named.orderId)):
                named = o
        if comes_first:
            first.add(p.piece_id)
            first_len += entry[2]

    # The cuts the record says came before this one: everything above it on the chain that was
    # cut from (a joined-back piece keeps the order that had claimed it; a released one doesn't).
    above, cur = set(), piece
    while cur.parent_piece_id in chain:
        cur = chain[cur.parent_piece_id]
        if cur.consumed_by_order_id is not None:
            above.add(cur.piece_id)
    if above == first:
        return None

    length = round(float(root.length) - first_len, 4)
    used = float(src.get("length_used") or 0)
    if length < used - 0.01 or length > float(root.length) + 0.01:
        return None
    keep = round(length - used, 4)
    variant = db.get(Variant, root.variant_id) if root.variant_id else None
    min_usable = (variant.min_usable if variant else None) or 0.0
    whole = abs(length - float(root.length)) < 0.01
    return {
        "kind": "new_bar" if whole else "piece",
        "length": length,
        "after_order_no": None if whole or named is None else (named.order_no or named.orderId),
        "keep": keep if keep > 0.01 else 0,
        "keep_status": None if keep <= 0.01 else ("scrap" if keep < min_usable else "available"),
        "because_order_no": next((r["order_no"] for r in (
            _order_ref(db, p.consumed_by_order_id) for p in chain.values()
            if p.piece_id in above and p.consumed_by_order_id != order.orderId and _never_cut(db, p)) if r), None),
    }


def _whose_leftover(db: Session, order, src: dict) -> Optional[dict]:
    """The pending-source warning: the piece this cut comes from is what another sale's cut will
    leave, and that cut isn't reported yet. Read from the piece itself. (The notice stored at the
    sale came from the stock row, which forgets its producer when an order is edited.)"""
    from core.inventory import offcutLedger as ledger
    from entities.offcutLedger import ORIGIN_CUT_REMAINDER

    piece = ledger.get_piece(db, src.get("source_piece_id"))
    if piece is None or piece.origin != ORIGIN_CUT_REMAINDER:
        return None
    return _to_be_cut_by(db, ledger.get_piece(db, piece.parent_piece_id), order)


def _refresh_notice(db: Session, notice: dict) -> Optional[dict]:
    """The stored warning, for a cut from before pieces were numbered."""
    from entities.orderItems import OrderItem
    from entities.orders import Order

    item = db.get(OrderItem, notice.get("item_id")) if notice.get("item_id") else None
    if item is None:
        return notice  # nothing newer to say: as written
    if item.cutting_completed:
        return None    # cut and reported: the piece is real
    order = db.get(Order, item.order_id)
    if order is None or order.status not in _LIVE:
        return None    # an open window / a sale closed before cutting: the physical source covers it
    return {**notice, "order_id": order.orderId, "order_no": order.order_no,
            "customer_name": order.customer_name or notice.get("customer_name")}


def preload_pieces(db: Session, details_list) -> list:
    """Load the pieces these items were cut from, what those were cut from, and who cut them, in
    three queries. Keep the returned list for as long as live_details runs over the items: it is
    what holds the rows in the session, so that a list of hundreds of orders costs no query per
    cut."""
    from entities.offcutLedger import OffcutPiece
    from entities.orderItems import OrderItem

    ids = {s.get("source_piece_id") for d in details_list for l in ((d or {}).get("lineItems") or []) if isinstance(l, dict)
           for s in (l.get("offcut_sources") or []) if isinstance(s, dict)} - {None}
    held = list(db.exec(select(OffcutPiece).where(OffcutPiece.piece_id.in_(ids))).all()) if ids else []
    parents = {p.parent_piece_id for p in held} - {None} - {p.piece_id for p in held}
    held += db.exec(select(OffcutPiece).where(OffcutPiece.piece_id.in_(parents))).all() if parents else []
    items = {p.consumed_by_item_id for p in held} - {None}
    return held + (list(db.exec(select(OrderItem).where(OrderItem.item_id.in_(items))
                                .options(selectinload(OrderItem.order))).all()) if items else [])


def live_details(db: Optional[Session], details, order=None, item_id: Optional[int] = None):
    """A copy of an order item's details with each cut's physical source and source notice
    brought up to date (the stored record is never changed)."""
    if db is None or not isinstance(details, dict):
        return details
    lines = details.get("lineItems")
    if not isinstance(lines, list) or not any(
            isinstance(s, dict) and (s.get("source_piece_id") or s.get("pending_source_notice") or "physical" in s)
            for l in lines if isinstance(l, dict) for s in (l.get("offcut_sources") or [])):
        return details
    from core.inventory.holdScope import provisional_enabled
    from entities.orderItems import OrderItem

    provisional = provisional_enabled(db)
    this_item = db.get(OrderItem, item_id) if item_id else None
    made = this_item is not None and this_item.cutting_completed_at is not None
    out = copy.deepcopy(details)
    for li, line in enumerate(out["lineItems"]):
        if not isinstance(line, dict):
            continue
        for si, src in enumerate(line.get("offcut_sources") or []):
            if not isinstance(src, dict):
                continue
            src.pop("physical", None)  # only ever worked out here; never trust a stored one
            stored = src.pop("pending_source_notice", None)
            physical = _physical_1d(db, order, item_id, (li, si), src) if provisional else None
            notice = None
            if physical is not None or made or order is None:
                pass  # said already, or this cut has been made: nothing left to wait for
            elif not src.get("source_piece_id"):
                notice = _refresh_notice(db, stored) if stored else None
            elif not src.get("superseded") and src.get("owns_consumption") is not False:
                physical, notice = (_uncut_2d if "cuts" in src else _uncut_1d)(db, order, src)
                if physical is None and notice is None:
                    notice = _whose_leftover(db, order, src)
            if physical is not None:
                src["physical"] = physical
            if notice:
                src["pending_source_notice"] = notice
    return out
