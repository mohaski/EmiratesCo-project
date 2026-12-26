"""
Undo an order edit/cancel exactly, or re-run it with corrected cut answers.

Built on the operation journal (entities/opJournal.py): every row the operation changed was
journaled with its before- and after-image, so the undo is the exact inverse, not a
re-derivation. Everything happens in the caller's transaction; nothing here commits.

WHAT IS RESTORED
  offcut pieces     each back to its state before the operation (an `undone` event is added;
                    pieces the operation created are retired - rows are never deleted)
  offcut rows       quantities put back; rows the operation emptied and deleted are recreated
                    under their original id
  stock counters    the operation's net change reversed
  order items       items it deleted come back under their original ids (so every ledger
                    reference to them stays valid); items it created are removed; items it
                    changed get their previous values back
  the order         totals/status back as they were

WHAT IS NOT: money that actually changed hands. A refund paid or an extra payment collected by
the edit really happened, so its Payment row stays and the order's paid amount keeps counting
it - the balance is recomputed against the restored total, and the preview says so.

REFUSED (all-or-nothing, with the reason) when an exact inverse is not possible:
  - a later change to the same order that is still in effect (undo that first)
  - a piece this operation touched has since been touched by something else - e.g. the
    offcut the edit returned was cut for another order
  - an order item it created was changed by something other than a cutting report
  - a stock counter or offcut row would go below zero
  - the operation predates the journal (nothing recorded to invert)

CUT CORRECTIONS
A manager's cut correction (core/inventory/cutCorrection.py, the glass/bar correction screens)
is undone the same way: the order's cut records, the pieces and the pool go back to how they
were before it. Two things differ from an edit:

  - a moved advisory row pointer (offcut_pieces.offcut_row_id, cleared when someone empties a
    pooled row) is not a use of the piece; and a pooled row the correction took a unit from
    that has since been emptied and deleted comes back under its own id.

  - RECLAIMING. Material the correction put back in the pool (the source it said was never
    used, a corrected leftover, a replacement's leftover) is often handed to the next order
    before anyone notices the mistake. Undoing the correction says that material never was
    free, so the later order's cut has to come from somewhere else: the undo takes the piece
    back and moves that order onto other material, as that order's own cut correction
    (fate "reclaimed", recorded with the undo's id). It tries the material of the same piece
    the undo restores first - the corrected leftover's original record, the replacement
    sheet's whole offcut - because that is what is physically on the rack, then the best fit.
    The later order's own record shows the move; nothing else about it changes.

    Still refused, with the reason: the later order's own leftover from that piece has since
    been cut by a third order (correct that one first), the piece is held by an open sale at
    the till, or it was merged into another piece.

  A move made this way can't be undone on its own: it would hand the piece back to the later
  order while the restored record says the first order cut it.
"""
import datetime as _dt
import uuid
from collections import OrderedDict
from typing import Dict, List, Optional

from sqlalchemy import inspect as sa_inspect
from sqlmodel import Session, select, text, update

from entities.editHistory import EditHistory
from entities.offcutLedger import OffcutPiece
from entities.offcuts import Offcut
from entities.openContainers import OpenContainer
from entities.opJournal import (
    CORRECTABLE_KINDS,
    OP_CANCEL,
    OP_CUT_CORRECTION,
    OP_CUTTING_REPORT,
    OP_EDIT,
    OP_UNDO,
    STATUS_APPLIED,
    STATUS_UNDONE,
    UNDOABLE_KINDS,
    JournalEntry,
    StockOperation,
)
from entities.orderItems import OrderItem
from entities.orders import Order
from entities.products import Product
from entities.variants import Variant

from core.audit.opContext import operation, record_summary
from core.inventory import offcutLedger as ledger

# Order-level operation kinds that change what an order IS. A later one still in effect
# blocks undoing an earlier one (last in, first out).
ORDER_CHANGING_KINDS = (OP_EDIT, OP_CANCEL, "sale", "cut_correction", "status_change", OP_UNDO)

CUT_FLAG_COLUMNS = {"cutting_completed", "cutting_completed_at"}
MONEY_COLUMNS = {"amountPayed", "balance", "payment_status"}


class UndoRefused(Exception):
    def __init__(self, reasons: List[str]):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


# ── reading the journal ─────────────────────────────────────────────────────────

def _entries(db: Session, op_id: str) -> List[JournalEntry]:
    return list(db.exec(select(JournalEntry).where(JournalEntry.op_id == op_id)
                        .order_by(JournalEntry.id.asc())).all())


def _net_by_row(entries: List[JournalEntry]) -> "OrderedDict[tuple, dict]":
    """Per changed row: its image before the operation's first change and after its last."""
    out: "OrderedDict[tuple, dict]" = OrderedDict()
    for e in entries:
        key = (e.table_name, e.row_pk)
        rec = out.get(key)
        if rec is None:
            rec = out[key] = {"first": e, "last": e, "actions": [], "changed": set(), "entries": [],
                              "before": dict(e.before or {}) if e.action != "insert" else None}
        rec["last"] = e
        rec["actions"].append(e.action)
        rec["entries"].append(e)
        if e.action == "delete":
            # The full row as it stood when deleted - the only complete image of a row the
            # operation updated first (an update entry carries just the changed columns).
            rec["full"] = dict(e.before or {})
        if e.action == "update":
            for col in (e.after or {}):
                rec["changed"].add(col)
                if rec["before"] is not None and col not in rec["before"]:
                    rec["before"][col] = (e.before or {}).get(col)
    for rec in out.values():
        rec["inserted"] = rec["actions"][0] == "insert"
        rec["deleted"] = rec["actions"][-1] == "delete"
    return out


def _later_entries(db: Session, key: tuple, after_id: int, exclude_ops: set) -> List[JournalEntry]:
    rows = db.exec(select(JournalEntry).where(
        JournalEntry.table_name == key[0], JournalEntry.row_pk == key[1], JournalEntry.id > after_id,
    ).order_by(JournalEntry.id.asc())).all()
    if not rows:
        return []
    op_ids = {r.op_id for r in rows if r.op_id}
    undone = set()
    if op_ids:
        undone = {o.op_id for o in db.exec(select(StockOperation).where(
            StockOperation.op_id.in_(op_ids), StockOperation.status == STATUS_UNDONE)).all()}
    return [r for r in rows if r.op_id not in exclude_ops and r.op_id not in undone]


def _qty(image: Optional[dict], col: str = "quantity") -> float:
    if not image:
        return 0.0
    return float(image.get(col) or 0)


def _coerce(cls, image: dict) -> dict:
    """Turn a journaled (JSON-safe) row image back into constructor values."""
    out = {}
    columns = {c.key: c for c in sa_inspect(cls).column_attrs}
    for key, value in image.items():
        attr = columns.get(key)
        if attr is None:
            continue
        col_type = attr.columns[0].type
        python_type = None
        try:
            python_type = col_type.python_type
        except NotImplementedError:
            pass
        if value is not None and python_type is _dt.datetime and isinstance(value, str):
            value = _dt.datetime.fromisoformat(value)
        elif value is not None and python_type is uuid.UUID and isinstance(value, str):
            value = uuid.UUID(value)
        out[key] = value
    return out


# ── analysis ────────────────────────────────────────────────────────────────────

def _describe_piece(p: Optional[OffcutPiece]) -> str:
    if p is None:
        return "a piece"
    if p.geom_kind == ledger.GEOM_2D:
        return f"the {p.width:.0f}x{p.height:.0f}mm piece"
    return f"the {p.length:.2f} piece"


def _order_number(db: Session, order_id: int):
    """The number people know an order by (orders.order_no); its internal id only if it has none."""
    order = db.get(Order, order_id)
    return order.order_no if order is not None and order.order_no is not None else order_id


def _op_label(db: Session, op_id: Optional[str]) -> str:
    if not op_id:
        return "a change made outside any recorded operation"
    op = db.get(StockOperation, op_id)
    if op is None:
        return "another operation"
    what = {"sale": "a sale", OP_EDIT: "an edit", OP_CANCEL: "a cancellation",
            "cut_correction": "a cutting correction", OP_CUTTING_REPORT: "a cutting report",
            "offcut_admin": "Offcut Management", "stock_session": "Stock Control",
            OP_UNDO: "an undo", "window_cart": "a sale being built in a sale window",
            "window_release": "a sale window being closed", "window_expire": "a sale window expiring",
            }.get(op.kind, op.kind)
    order = f" on order #{_order_number(db, op.order_id)}" if op.order_id and not op.kind.startswith("window_") else ""
    who = f" by {op.actor_name}" if op.actor_name else ""
    return f"{what}{order}{who}"


def _is_neutral_undo(db: Session, later: StockOperation, target: StockOperation) -> bool:
    """An undo of something made AFTER `target`: that pair cancels out, so neither it nor its
    journal rows stand in the way of undoing `target`."""
    if later.kind != OP_UNDO or not later.undoes_op_id:
        return False
    undone = db.get(StockOperation, later.undoes_op_id)
    return undone is not None and undone.created_at > target.created_at


# ── cut corrections: what became of the pieces it touched ──────────────────────

# An advisory pointer (see entities/offcutLedger.py): safe_delete_offcut clears it on every
# piece of a pooled row it deletes, consumed ones included. Moving it is not using the piece.
POINTER_COLUMNS = {"offcut_row_id"}


def _journal_after(db: Session, key: tuple, after_id: int) -> List[JournalEntry]:
    """Every journal entry on this row after `after_id`, whatever wrote it."""
    return list(db.exec(select(JournalEntry).where(
        JournalEntry.table_name == key[0], JournalEntry.row_pk == key[1], JournalEntry.id > after_id,
    ).order_by(JournalEntry.id.asc())).all())


def _end_value(db: Session, key: tuple, rec: dict, col: str, last_id: int, current):
    """A column's value as the operation left it."""
    value, known = None, False
    for e in rec["entries"]:
        if e.action == "insert":
            value, known = (e.after or {}).get(col), True
        elif e.action == "update" and col in (e.after or {}):
            value, known = (e.after or {})[col], True
    if known:
        return value
    # Not changed by the operation: what it was then is what the first later change found.
    for e in _journal_after(db, key, last_id):
        if e.action == "update" and col in (e.before or {}):
            return (e.before or {})[col]
    return getattr(current, col, None)


def _start_value(rec: dict, col: str, end):
    if rec["inserted"]:
        return None
    return (rec["before"] or {}).get(col) if col in rec["changed"] else end


def _material_changes(later: List[JournalEntry]) -> List[JournalEntry]:
    return [e for e in later if e.action != "update" or set((e.after or {}).keys()) - POINTER_COLUMNS]


def _event_of(item: OrderItem, piece_id: int):
    """(line_idx, event_idx, is_2d) of the cut on this item that consumed the piece."""
    for li, line in enumerate((item.details or {}).get("lineItems") or []):
        if not isinstance(line, dict):
            continue
        for ei, ev in enumerate(line.get("offcut_sources") or []):
            if (isinstance(ev, dict) and ev.get("source_piece_id") == piece_id
                    and ev.get("owns_consumption", True)):
                return li, ei, "cuts" in ev
    return None


def _holder(db: Session, piece: OffcutPiece, target: StockOperation, what: str, by: str,
            reasons: List[str]) -> Optional[dict]:
    """The other order now holding a piece the correction put back, and the cut that took it -
    or None with the reason it can't be moved off it."""
    from core.ordering.visibility import is_hidden, order_label

    item = db.get(OrderItem, piece.consumed_by_item_id) if piece.consumed_by_item_id else None
    order = db.get(Order, item.order_id) if item is not None else None
    if item is None or order is None:
        reasons.append(f"{what.capitalize()} this change put back has since been used ({by}), and the "
                       "order item holding it isn't recorded.")
        return None
    if is_hidden(order):
        reasons.append(f"{what.capitalize()} this change put back is held by an open sale at the till "
                       "(a sale window). Finish or close that sale, then undo.")
        return None
    if order.orderId == target.order_id:
        reasons.append(f"{what.capitalize()} this change put back has since been used again on this order "
                       f"({by}) - undo that first.")
        return None
    loc = _event_of(item, piece.piece_id)
    if loc is None:
        reasons.append(f"{what.capitalize()} this change put back is held by {order_label(db, order.orderId)}, "
                       "but its cutting record doesn't show which cut took it.")
        return None
    return {"item_id": item.item_id, "order_id": order.orderId, "order_no": order.order_no,
            "line_idx": loc[0], "event_idx": loc[1], "is_2d": loc[2],
            "already_cut": item.cutting_completed_at is not None}


def _material_groups(touched: Dict[int, OffcutPiece]) -> Dict[int, int]:
    """piece id -> group id: the pieces of one physical piece of material among those the
    correction touched - a source and what it was cut into, leftovers of one source, a piece and
    the parts it was corrected into."""
    parent = {pid: pid for pid in touched}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    siblings: Dict[int, List[int]] = {}
    for pid, p in touched.items():
        if p.parent_piece_id in touched:
            union(pid, p.parent_piece_id)
        if p.superseded_by_piece_id in touched:
            union(pid, p.superseded_by_piece_id)
        if p.parent_piece_id is not None:
            siblings.setdefault(p.parent_piece_id, []).append(pid)
    for group in siblings.values():
        for other in group[1:]:
            union(group[0], other)
    return {pid: find(pid) for pid in touched}


def _taken_out_by_hand(db: Session, piece: OffcutPiece) -> bool:
    """Retired straight out of the pool, not by an order: the CEO deleting its row, or Stock
    Control finding it missing. (offcutResolver.vanished_leftover asks something stricter - a
    piece NEVER consumed - which a piece an order used before the correction put it back fails.)"""
    from entities.offcutLedger import OffcutPieceEvent

    if piece.state != ledger.STATE_RETIRED or piece.superseded_by_piece_id is not None:
        return False
    last = db.exec(select(OffcutPieceEvent).where(OffcutPieceEvent.piece_id == piece.piece_id)
                   .order_by(OffcutPieceEvent.seq.desc())).first()
    return (last is not None and last.event == ledger.EVENT_RETIRED and last.item_id is None
            and last.from_state == ledger.STATE_AVAILABLE)


def _plan_correction_pieces(db: Session, op: StockOperation, rows, last_id: int, exclude: set,
                            reasons: List[str]) -> dict:
    """What became of every piece a cut correction touched, since. A piece it put back that is
    still in the pool is undone as usual; one that was used since is:
      relocated  back in the pool after all (the order that took it gave it back), maybe in
                 another pooled row - taken out of the row it is in now
      reclaim    held by another order - taken back, and that order's cut moved (see RECLAIMING)
      gone       deleted by hand - nothing in the pool to take out
    Anything else that changed a piece since refuses, with the reason."""

    plan = {"reclaim": [], "relocated": [], "gone": [], "out": [], "groups": {}}
    touched: Dict[int, OffcutPiece] = {}
    for key, rec in rows.items():
        if key[0] != "offcut_pieces":
            continue
        piece = db.get(OffcutPiece, int(key[1]))
        if piece is None:
            continue
        touched[piece.piece_id] = piece
        end_state = _end_value(db, key, rec, "state", last_id, piece)
        start_avail = _start_value(rec, "state", end_state) == ledger.STATE_AVAILABLE
        end_avail = end_state == ledger.STATE_AVAILABLE
        if start_avail and not end_avail:
            plan["out"].append(piece.piece_id)  # the undo puts it back
        later = _material_changes(_later_entries(db, key, last_id, exclude))
        if not later:
            continue
        by = _op_label(db, later[0].op_id)
        what = _describe_piece(piece)
        if start_avail or not end_avail:
            reasons.append(f"{what.capitalize()} this change touched has since been used ({by}).")
            continue
        end_row = _end_value(db, key, rec, "offcut_row_id", last_id, piece)
        if end_row is None:
            reasons.append(f"{what.capitalize()} this change put back has since been used ({by}), and the "
                           "pool row it was put in isn't recorded.")
            continue
        entry = {"piece_id": piece.piece_id, "end_row": int(end_row), "by": by, "what": what}
        if piece.state == ledger.STATE_AVAILABLE:
            plan["relocated"].append(entry)
        elif piece.state == ledger.STATE_CONSUMED and ledger._consumption_is_live(db, piece):
            holder = _holder(db, piece, op, what, by, reasons)
            if holder is not None:
                plan["reclaim"].append({**entry, **holder})
        elif piece.state == ledger.STATE_RETIRED and _taken_out_by_hand(db, piece):
            plan["gone"].append(entry)
        else:
            how = "merged into another piece" if piece.superseded_by_piece_id else "used"
            reasons.append(f"{what.capitalize()} this change put back has since been {how} ({by}).")
    plan["groups"] = _material_groups(touched)
    return plan


def analyse(db: Session, op_id: str) -> dict:
    """What undoing `op_id` would involve, and every reason it can't be done exactly."""
    op = db.get(StockOperation, op_id)
    if op is None:
        raise UndoRefused(["That change was made before changes were recorded, so it can't be undone automatically."])
    reasons: List[str] = []
    if op.kind not in UNDOABLE_KINDS:
        reasons.append("Only order edits, cancellations and cutting corrections can be undone here.")
    if (op.summary or {}).get("made_by_undo"):
        reasons.append("This move was made by undoing another order's cutting correction (that correction had "
                       "put back the piece this order was given), so it can't be undone on its own.")
    if op.status != STATUS_APPLIED:
        reasons.append("This change has already been undone.")
    if op.order_id is not None:
        from core.ordering.visibility import is_hidden
        if is_hidden(db.get(Order, op.order_id)):
            reasons.append("This change belongs to a sale that was never completed (a sale window).")

    entries = _entries(db, op_id)
    if not entries and op.kind in UNDOABLE_KINDS:
        reasons.append("Nothing was recorded for this change.")
    rows = _net_by_row(entries)
    last_id = entries[-1].id if entries else 0

    # Later changes to the same order that are still in effect: last in, first out.
    neutral: set = set()
    if op.order_id is not None:
        later_ops = db.exec(select(StockOperation).where(
            StockOperation.order_id == op.order_id,
            StockOperation.created_at > op.created_at,
            StockOperation.status == STATUS_APPLIED,
            StockOperation.kind.in_(ORDER_CHANGING_KINDS),
            StockOperation.op_id != op.op_id,
        )).all()
        for later in later_ops:
            if _is_neutral_undo(db, later, op):
                neutral.add(later.op_id)
                continue
            reasons.append(f"Order #{_order_number(db, op.order_id)} was changed again afterwards ({_op_label(db, later.op_id)}) - undo that first.")

    exclude = {op_id} | neutral
    pieces_plan = None
    if op.kind == OP_CUT_CORRECTION:
        pieces_plan = _plan_correction_pieces(db, op, rows, last_id, exclude, reasons)
    for key, rec in rows.items():
        table = key[0]
        if table == "offcut_pieces" and pieces_plan is not None:
            continue  # decided piece by piece above
        later = _later_entries(db, key, last_id, exclude)
        if not later:
            continue
        if table == "offcut_pieces":
            piece = db.get(OffcutPiece, int(key[1]))
            by = _op_label(db, later[0].op_id)
            reasons.append(f"{_describe_piece(piece).capitalize()} this change touched has since been used ({by}).")
        elif table == "orderitems":
            cols = set()
            for e in later:
                cols |= set((e.after or {}).keys()) if e.action == "update" else {"*"}
            if cols - CUT_FLAG_COLUMNS:
                reasons.append(f"An order item this change touched was changed again ({_op_label(db, later[0].op_id)}).")
        elif table == "orders":
            cols = set()
            for e in later:
                cols |= set((e.after or {}).keys()) if e.action == "update" else {"*"}
            if "status" in cols or "*" in cols:
                reasons.append(f"Order #{_order_number(db, int(key[1]))}'s status changed afterwards ({_op_label(db, later[0].op_id)}).")
        elif table == "open_containers":
            cols = set()
            for e in later:
                cols |= set((e.after or {}).keys()) if e.action == "update" else {"*"}
            if cols - {"units_sold"}:
                reasons.append("An open container this change used was closed or changed afterwards.")
        # variants / products / offcuts / payments: counters and money - see apply.

    return {"op": op, "rows": rows, "reasons": reasons, "last_id": last_id, "pieces_plan": pieces_plan}


# ── applying ────────────────────────────────────────────────────────────────────

def money_moved(db: Session, op_id: str) -> float:
    """Money the operation recorded as changing hands (+ collected, - refunded)."""
    rows = _net_by_row(_entries(db, op_id))
    return round(sum(_qty(rec["last"].after, "amount") for key, rec in rows.items()
                     if key[0] == "payments" and rec["inserted"]), 2)


def undo_operation(db: Session, op_id: str, *, actor, reason: str,
                   money_handled: Optional[bool] = None) -> StockOperation:
    """Reverse `op_id` exactly (see module docstring). Returns the undo operation row.
    Raises UndoRefused with every reason if it can't be done exactly. Does not commit."""
    from core.financials.PaymentService import _sync_credit_for_order

    info = analyse(db, op_id)
    if info["reasons"]:
        raise UndoRefused(info["reasons"])
    target: StockOperation = info["op"]
    rows = info["rows"]
    problems: List[str] = []
    is_correction = target.kind == OP_CUT_CORRECTION
    pieces_plan = info.get("pieces_plan") or {}
    # Pieces the correction put in a pooled row that have left that row since (used, given
    # back elsewhere, deleted): the row's counter must not lose their unit a second time.
    special: Dict[int, str] = {}
    left_row: Dict[int, int] = {}
    for how in ("reclaim", "relocated", "gone"):
        for p in pieces_plan.get(how) or []:
            special[p["piece_id"]] = how
            left_row[p["end_row"]] = left_row.get(p["end_row"], 0) + 1

    with operation(db, OP_UNDO, actor=actor, order_id=target.order_id, new=True,
                   request={"undoes": op_id, "reason": reason},
                   notes=f"undo of {target.kind} {op_id}: {reason}") as undo_op:

        def rows_of(table):
            return [(key, rec) for key, rec in rows.items() if key[0] == table]

        # 1. order items the operation deleted come back first (offcut rows may point at them)
        doomed_items = []
        for key, rec in rows_of("orderitems"):
            if rec["inserted"] and not rec["deleted"]:
                doomed_items.append(int(key[1]))
            elif rec["deleted"] and not rec["inserted"]:
                if db.get(OrderItem, int(key[1])) is None:
                    image = dict(rec.get("full") or {})
                    image.update(rec["before"] or {})
                    db.add(OrderItem(**_coerce(OrderItem, image)))
        db.flush()
        if doomed_items:
            db.exec(update(Offcut).where(Offcut.source_item_id.in_(doomed_items)).values(source_item_id=None))
        restored_items = {int(key[1]) for key, rec in rows_of("orderitems") if rec["deleted"] and not rec["inserted"]}

        # 2. pooled offcut rows: counters, recreating rows the operation emptied
        for key, rec in rows_of("offcuts"):
            before_img = rec["before"] if not rec["inserted"] else None
            after_img = rec["last"].after if not rec["deleted"] else None
            net = _qty(after_img) - _qty(before_img) - left_row.get(int(key[1]), 0)
            if net == 0:
                continue
            row = db.get(Offcut, int(key[1]))
            if row is None:
                if net > 0:
                    problems.append("an offcut this change added is no longer in the pool")
                    continue
                image = dict(rec.get("full") or {})
                if not image and is_correction:
                    # Emptied and deleted by a later sale, not by this change: its last image is
                    # in that deletion's journal entry.
                    image = _last_deleted_image(db, key)
                    if not image:
                        problems.append(f"offcut row {key[1]} it took from is gone and can't be rebuilt")
                        continue
                image.update(rec["before"] or {})
                image["quantity"] = -net
                if image.get("source_item_id") in doomed_items:
                    image["source_item_id"] = None
                db.add(Offcut(**_coerce(Offcut, image)))
                continue
            new_q = (row.quantity or 0) - net
            if new_q < 0:
                problems.append(f"offcut row {row.offcutId} would go below zero")
                continue
            if new_q == 0:
                from core.inventory.poolKey import safe_delete_offcut
                safe_delete_offcut(db, row)
            else:
                row.quantity = new_q
                db.add(row)
        db.flush()

        # 2b. the producer links the operation cleared (only a bulk UPDATE touched them, so
        # they are in its summary, not the journal)
        for offcut_id, item_id in (target.summary or {}).get("provenance") or []:
            row = db.get(Offcut, offcut_id)
            if row is not None and row.source_item_id is None and item_id in restored_items:
                row.source_item_id = item_id
                db.add(row)
        # 2c. rows the operation re-pointed at one of its own items (a piece returned onto an
        # existing row): back to the item they came from. Only when the link is now empty or
        # still points at an item this undo removes - a later re-link is left alone.
        for key, rec in rows_of("offcuts"):
            if rec["inserted"] or "source_item_id" not in rec["changed"]:
                continue
            was = (rec["before"] or {}).get("source_item_id")
            row = db.get(Offcut, int(key[1]))
            if row is None or row.source_item_id == was:
                continue
            # A correction's item stays, so its link is undone while it is still what the
            # correction set.
            left_by_op = (_end_value(db, key, rec, "source_item_id", info["last_id"], row)
                          if is_correction else None)
            if not (row.source_item_id is None or row.source_item_id in doomed_items
                    or (left_by_op is not None and row.source_item_id == left_by_op)):
                continue
            if was is None or db.get(OrderItem, int(was)) is not None:
                row.source_item_id = was
                db.add(row)
        db.flush()

        # 3. ledger pieces, each back to its prior state (append-only: an `undone` event)
        for key, rec in rows_of("offcut_pieces"):
            piece = db.get(OffcutPiece, int(key[1]))
            if piece is None:
                continue
            how = special.get(piece.piece_id)
            if how == "relocated" and piece.state == ledger.STATE_AVAILABLE:
                # Given back since, maybe into another row: out of the row it is in now.
                from core.inventory.inventoryService import _drop_pooled_unit_for_piece
                _drop_pooled_unit_for_piece(db, db.get(Product, piece.product_id),
                                            db.get(Variant, piece.variant_id) if piece.variant_id else None,
                                            piece, piece.pool_key)
            if rec["inserted"]:
                target_img = {"state": ledger.STATE_RETIRED, "offcut_row_id": None}
                if how == "reclaim":
                    # Its claim moves to other material below; a piece that never existed holds nothing.
                    target_img.update(consumed_by_item_id=None, consumed_by_order_id=None)
            else:
                target_img = {k: v for k, v in (rec["before"] or {}).items() if k in ledger.PIECE_UNDO_FIELDS}
                if is_correction and how is None and "offcut_row_id" not in target_img:
                    # The row it came out of may have been emptied and deleted by a later sale,
                    # which clears the pointer; step 2 rebuilt that row under its old id.
                    was_row = _end_value(db, key, rec, "offcut_row_id", info["last_id"], piece)
                    if was_row and piece.offcut_row_id != was_row and db.get(Offcut, int(was_row)) is not None:
                        target_img["offcut_row_id"] = int(was_row)
            ledger.undo_piece(db, piece, target_img, undoes_op_id=op_id, reason=reason)
            if is_correction and piece.state != ledger.STATE_AVAILABLE and piece.offcut_row_id \
                    and db.get(Offcut, piece.offcut_row_id) is None:
                piece.offcut_row_id = None  # a pointer at a row that is gone means nothing
                db.add(piece)
        db.flush()

        # 4. stock counters
        for table, cls in (("variants", Variant), ("products", Product)):
            for key, rec in rows_of(table):
                if rec["inserted"] or rec["deleted"]:
                    continue
                net = _qty(rec["last"].after, "stock_quantity") - _qty(rec["before"], "stock_quantity")
                if net == 0:
                    continue
                obj = db.get(cls, int(key[1]))
                new_q = (obj.stock_quantity or 0) - net
                if new_q < 0:
                    problems.append(f"stock of {getattr(obj, 'name', '') or table[:-1]} #{key[1]} would go below zero")
                    continue
                obj.stock_quantity = new_q
                db.add(obj)

        # 5. open containers: the dispensed tally
        for key, rec in rows_of("open_containers"):
            if rec["inserted"] or rec["deleted"]:
                continue
            net = _qty(rec["last"].after, "units_sold") - _qty(rec["before"], "units_sold")
            if net:
                c = db.get(OpenContainer, int(key[1]))
                c.units_sold = max(0.0, (c.units_sold or 0) - net)
                db.add(c)

        # 6. order items: remove the ones it created, give changed ones their old values
        for item_id in doomed_items:
            item = db.get(OrderItem, item_id)
            if item is not None:
                db.delete(item)
        for key, rec in rows_of("orderitems"):
            if rec["inserted"] or rec["deleted"]:
                continue
            item = db.get(OrderItem, int(key[1]))
            if item is None:
                continue
            restored = _coerce(OrderItem, {c: rec["before"].get(c) for c in rec["changed"]})
            for col, value in restored.items():
                setattr(item, col, value)
            db.add(item)
        db.flush()

        # 7. the order: everything back, except money that really moved
        money_note = None
        order = db.get(Order, target.order_id) if target.order_id else None
        if order is not None:
            order_rec = rows.get(("orders", str(order.orderId)))
            if order_rec and not order_rec["inserted"]:
                before = order_rec["before"] or {}
                restored = _coerce(Order, {c: before.get(c) for c in order_rec["changed"]
                                           if c not in MONEY_COLUMNS})
                for col, value in restored.items():
                    setattr(order, col, value)
                paid_delta = _qty(order_rec["last"].after, "amountPayed") - _qty(before, "amountPayed")
                moved = sum(_qty(rec["last"].after, "amount") for key, rec in rows_of("payments")
                            if rec["inserted"])
                if moved and money_handled is False:
                    # The refund was never handed back / the extra never collected: record the
                    # opposite amount, so the day's cash totals and the order are both right.
                    from entities.payments import Payment
                    from core.financials.splitDetails import signed_split_parts
                    inserted = [rec for key, rec in rows_of("payments") if rec["inserted"]]
                    first_after = inserted[0]["last"].after or {}
                    method = first_after.get("payment_method") or "cash"
                    # A split keeps its breakdown, reversed — without it the whole amount
                    # would land in the cash bucket. Only exact for a single payment row.
                    details = None
                    if method == "split" and len(inserted) == 1:
                        parts = signed_split_parts(first_after.get("payment_details"), _qty(first_after, "amount"))
                        details = {k: -v + 0.0 for k, v in parts.items()} or None
                    db.add(Payment(
                        orderId=order.orderId, amount=-moved,
                        payment_method=method,
                        reason="order" if -moved > 0 else "refund",
                        payment_details=details,
                        recorded_by=undo_op.actor_id,
                    ))
                    moved = 0.0
                new_paid = max(0.0, float(order.amountPayed or 0) - paid_delta + moved)
                order.amountPayed = new_paid
                total = float(order.total or 0)
                order.balance = max(0.0, round(total - new_paid, 2))
                order.payment_status = ("Paid" if order.balance <= 0.10
                                        else ("Partial" if new_paid > 0 else "Unpaid"))
                if new_paid > total + 0.10:
                    money_note = f"The customer has paid KSH {new_paid - total:.2f} more than the restored total - settle it through Payments."
                elif abs(moved) > 0.01:
                    money_note = (f"KSH {abs(moved):.2f} was {'refunded' if moved < 0 else 'collected'} by the undone change "
                                  "and stays recorded; the balance is worked out against the restored total.")
                db.add(order)
                _sync_credit_for_order(db, order)

        if problems:
            raise UndoRefused(problems)

        # RECLAIMING: every later order holding material this correction had put back moves
        # onto other material, now that the pool is as it was before the correction.
        moves = [_reclaim(db, rc, pieces_plan, actor, undo_op, target)
                 for rc in pieces_plan.get("reclaim") or []]

        target.status = STATUS_UNDONE
        target.undone_by_op_id = undo_op.op_id
        db.add(target)
        undo_op.row.undoes_op_id = op_id

        audit = EditHistory(
            entity_type="order_undo",
            entity_id=target.order_id or 0,
            edited_by=undo_op.actor_id,
            action=f"undo_{target.kind}",
            before_snapshot={"op_id": op_id, "kind": target.kind,
                             "summary": target.summary or {}},
            after_snapshot={"op_id": undo_op.op_id, "money_note": money_note, "moves": moves},
            notes=reason,
        )
        db.add(audit)
        db.flush()
        undo_op.row.edit_history_id = audit.id
        record_summary(undo_op, undoes=op_id, money_note=money_note, moves=moves)
        return undo_op.row


def _last_deleted_image(db: Session, key: tuple) -> dict:
    """The full image of a row as it was last deleted, from the journal (any operation)."""
    entry = db.exec(select(JournalEntry).where(
        JournalEntry.table_name == key[0], JournalEntry.row_pk == key[1], JournalEntry.action == "delete",
    ).order_by(JournalEntry.id.desc())).first()
    return dict(entry.before or {}) if entry is not None else {}


def _fits(piece: OffcutPiece, rc: dict, db: Session) -> bool:
    """Whether a restored piece can at least hold the cut a reclaimed order needs (glass is
    checked properly by the packer; this only skips the hopeless ones)."""
    item = db.get(OrderItem, rc["item_id"])
    line = ((item.details or {}).get("lineItems") or [])[rc["line_idx"]]
    event = (line.get("offcut_sources") or [])[rc["event_idx"]]
    if piece.geom_kind == ledger.GEOM_2D:
        need = max((max(float(c.get("width") or 0), float(c.get("height") or 0)) for c in event.get("cuts") or []), default=0)
        return max(float(piece.width or 0), float(piece.height or 0)) + 1e-6 >= need
    return float(piece.length or 0) + 1e-6 >= float(event.get("length_used") or 0)


def _supplied_from(result: dict, is_2d: bool) -> str:
    events = (result.get("replacement_events") or []) if is_2d else [result.get("replacement_event")]
    parts = []
    for ev in events:
        if not ev:
            continue
        if ev.get("source") == "sheet":
            parts.append("a new sheet")
        elif ev.get("source") == "full_bar":
            parts.append("a new bar")
        elif is_2d:
            parts.append(f"the {float(ev.get('offcut_width') or 0):.0f}x{float(ev.get('offcut_height') or 0):.0f}mm offcut")
        else:
            parts.append(f"the {float(ev.get('offcut_length') or 0):.2f} offcut")
    return ", ".join(dict.fromkeys(parts)) or "other material"


def _reclaim(db: Session, rc: dict, plan: dict, actor, undo_op, target: StockOperation) -> dict:
    """Move a later order off a piece the undone correction had put back (see RECLAIMING): its
    own cut correction, fate "reclaimed" - the piece stays where the undo just put it. The
    material of the same piece the undo restored is tried first, then the best fit."""
    from fastapi import HTTPException

    from core.inventory import cutCorrection as cc
    from core.ordering import orderService as osvc
    from core.ordering.visibility import order_label

    piece = db.get(OffcutPiece, rc["piece_id"])
    what = _describe_piece(piece)
    label = order_label(db, rc["order_id"])
    first = order_label(db, target.order_id) if target.order_id else "the order"
    group = plan["groups"].get(rc["piece_id"])
    restored = [db.get(OffcutPiece, pid) for pid in plan.get("out") or [] if plan["groups"].get(pid) == group]
    restored = [p for p in restored
                if p is not None and p.state == ledger.STATE_AVAILABLE and p.offcut_row_id and _fits(p, rc, db)]
    restored.sort(key=lambda p: (float(p.width or 0) * float(p.height or 0)) if p.geom_kind == ledger.GEOM_2D
                  else float(p.length or 0))
    attempts = list(dict.fromkeys(p.offcut_row_id for p in restored)) + [None]
    opts = {"source_unused": True, "source_fate": cc.FATE_RECLAIMED}

    with operation(db, OP_CUT_CORRECTION, actor=actor, order_id=rc["order_id"], new=True,
                   request={"reclaimed_piece_id": piece.piece_id, "undo_op_id": undo_op.op_id,
                            "item_id": rc["item_id"], "line_idx": rc["line_idx"], "event_idx": rc["event_idx"]},
                   notes=f"moved off {what}: {first}'s correction that put it back was undone") as rop:
        result = product = variant = None
        for row_id in attempts:
            savepoint = db.begin_nested()
            try:
                item, details, line_items, product, variant = osvc._correction_target(
                    rc["order_id"], rc["item_id"], rc["line_idx"], rc["event_idx"], db, actor)
                if rc["is_2d"]:
                    result = osvc._apply_glass_correction(db, item, details, line_items, rc["line_idx"],
                                                          rc["event_idx"], product, variant, [], [], row_id, opts)
                else:
                    result = osvc._apply_profile_correction(db, item, details, line_items, rc["line_idx"],
                                                            rc["event_idx"], product, variant, 0.0, False,
                                                            row_id, opts)
                db.flush()
                savepoint.commit()
                break
            except (ValueError, HTTPException) as e:
                savepoint.rollback()
                if row_id is not None:
                    continue  # that piece can't take it - try the next, then the best fit
                why = e.detail if isinstance(e, HTTPException) else str(e)
                raise UndoRefused([f"{label} was given {what} after this correction, and its cut can't be "
                                   f"moved to other material: {why}"])

        to = _supplied_from(result, rc["is_2d"])
        text = f"{label}: its cut from {what} (which this correction had put back) moves to {to}."
        if rc["already_cut"]:
            text += " It is marked as already cut - check what it was really cut from."
        name = " ".join(x for x in (getattr(product, "name", None), getattr(variant, "name", None)) if x) or "Item"
        snap = {"item_id": rc["item_id"], "line_idx": rc["line_idx"], "event_idx": rc["event_idx"]}
        replacement = ({"replacement_events": result.get("replacement_events")} if rc["is_2d"]
                       else {"replacement_event": result.get("replacement_event")})
        audit = EditHistory(
            entity_type="offcut_correction" if rc["is_2d"] else "profile_offcut_correction",
            entity_id=rc["order_id"],
            edited_by=rop.actor_id,
            action="correct",
            before_snapshot={**snap, "reclaimed_piece_id": piece.piece_id},
            after_snapshot={**snap, **replacement, "source_unused": True, "source_fate": cc.FATE_RECLAIMED,
                            "op_id": rop.op_id, "made_by_undo": undo_op.op_id},
            notes=f"Moved off {what}: {first}'s cutting correction that had put it back was undone.",
        )
        db.add(audit)
        db.flush()
        rop.row.edit_history_id = audit.id
        record_summary(rop, made_by_undo=undo_op.op_id, item_id=rc["item_id"],
                       description=f"{name}: moved off {what} ({first}'s correction undone), cut re-supplied from {to}")
    return {"order_id": rc["order_id"], "order_no": rc["order_no"], "op_id": rop.op_id,
            "already_cut": rc["already_cut"], "text": text}


def correct_operation(db: Session, op_id: str, *, actor, reason: str, cut_confirmations: dict) -> dict:
    """Undo `op_id`, then run the same edit/cancel again with corrected cut answers - one
    transaction. The re-run is its own operation, so it can itself be undone later."""
    from core.ordering import model
    from core.ordering.orderService import apply_cancel, apply_order_edit

    target = db.get(StockOperation, op_id)
    if target is None:
        raise UndoRefused(["That change was made before changes were recorded, so it can't be corrected automatically."])
    if target.kind not in CORRECTABLE_KINDS:
        # Not re-runnable - plus whatever else stands in the way (e.g. a sale window's own op).
        reasons = ["Only order edits and cancellations can be corrected."]
        reasons += [r for r in analyse(db, op_id)["reasons"] if not r.startswith("Only order edits")]
        raise UndoRefused(reasons)
    request = dict(target.request or {})
    undo_row = undo_operation(db, op_id, actor=actor, reason=reason)

    if target.kind == OP_EDIT:
        # A hand-picked piece that the ORIGINAL answers handed back (the joined bar, the cut
        # piece...) may not exist under the corrected ones - those picks fall back to the
        # automatic choice. Picks of ordinary offcuts are kept.
        dropped = 0
        for item in request.get("items") or []:
            for line in ((item.get("details") or {}).get("lineItems") or []):
                sel = line.get("offcut_selection") if isinstance(line, dict) else None
                if sel:
                    kept = [e for e in sel if not (isinstance(e, dict) and e.get("returned_ref"))]
                    dropped += len(sel) - len(kept)
                    if kept:
                        line["offcut_selection"] = kept
                    else:
                        line.pop("offcut_selection", None)
        req = model.OrderEditRequest(**request)
        # The money was already handled by the original edit and survives the undo; the
        # re-run only has to rebuild the goods.
        req.amountPaid = 0.0
        req.planToken = None
        req.orderVersion = None
        req.cutConfirmations = cut_confirmations
        with operation(db, OP_EDIT, actor=actor, order_id=target.order_id, new=True,
                       request=req.model_dump(mode="json"),
                       notes=f"re-run of {op_id} with corrected cut answers") as rerun:
            apply_order_edit(target.order_id, req, db, actor, money_check=False)
            if dropped:
                record_summary(rerun, money_note=None, picks_note=(
                    f"{dropped} hand-picked returned piece(s) replaced by the automatic choice"))
    elif target.kind == OP_CANCEL:
        with operation(db, OP_CANCEL, actor=actor, order_id=target.order_id, new=True,
                       request={**request, "cut_confirmations": cut_confirmations},
                       notes=f"re-run of {op_id} with corrected cut answers") as rerun:
            apply_cancel(target.order_id, db, actor, request.get("refund_method"),
                         request.get("refund_details"), cut_confirmations, None,
                         enforce_window=False)
    else:
        raise UndoRefused(["Only order edits and cancellations can be corrected."])
    return {"undo_op_id": undo_row.op_id, "rerun_op_id": rerun.op_id}


# ── previews ────────────────────────────────────────────────────────────────────

def describe_ops(db: Session, op_ids: List[str]) -> dict:
    """Net, human-readable effect of one or more operations (read from their journal)."""
    entries = [e for oid in op_ids for e in _entries(db, oid)]
    stock: Dict[str, float] = {}
    offcuts: Dict[str, float] = {}
    items_added, items_removed = [], []
    for key, rec in _net_by_row(entries).items():
        table = key[0]
        if table == "variants":
            net = _qty(rec["last"].after, "stock_quantity") - _qty(rec["before"], "stock_quantity")
            if net and not rec["inserted"]:
                v = db.get(Variant, int(key[1]))
                p = db.get(Product, v.product_id) if v else None
                label = f"{p.name if p else 'Product'} {v.name if v and v.name else ''}".strip()
                stock[label] = stock.get(label, 0) + net
        elif table == "offcuts":
            before_img = rec["before"] if not rec["inserted"] else None
            after_img = rec["last"].after if not rec["deleted"] else None
            net = _qty(after_img) - _qty(before_img)
            if net:
                img = after_img or before_img or {}
                p = db.get(Product, img.get("product_id")) if img.get("product_id") else None
                size = (f"{img['width']:.0f}x{img['height']:.0f}mm" if img.get("width")
                        else f"{float(img.get('length') or 0):.2f}")
                label = f"{p.name if p else 'offcut'} {size}"
                offcuts[label] = offcuts.get(label, 0) + net
        elif table == "orderitems":
            # An inserted row's full image is its insert entry; later entries carry only the
            # columns they changed.
            img = rec["first"].after if rec["inserted"] else (rec.get("full") or rec["before"])
            p = db.get(Product, img["product_id"]) if (img or {}).get("product_id") else None
            name = p.name if p else "item"
            if rec["inserted"] and not rec["deleted"]:
                items_added.append(name)
            elif rec["deleted"] and not rec["inserted"]:
                items_removed.append(name)
    lines = []
    for label, n in stock.items():
        if abs(n) > 1e-9:
            lines.append(f"Stock {label}: {n:+g}")
    for label, n in offcuts.items():
        if abs(n) > 1e-9:
            lines.append(f"Offcut {label}: {n:+g}")
    return {"lines": lines, "stock": stock, "offcuts": offcuts,
            "items_added": items_added, "items_removed": items_removed}


def preview(db: Session, fn) -> dict:
    """Run `fn` (an undo or correction) inside a SAVEPOINT, describe what it did, roll back."""
    savepoint = db.begin_nested()
    try:
        result = fn()
        db.flush()
        op_ids = []
        if isinstance(result, StockOperation):
            op_ids = [result.op_id]
        elif isinstance(result, dict):
            op_ids = [v for k, v in result.items() if k.endswith("op_id") and v]
        effects = describe_ops(db, op_ids)
        money = None
        effects["moves"] = []
        if len(op_ids) == 1:
            row = db.get(StockOperation, op_ids[0])
            money = (row.summary or {}).get("money_note") if row is not None else None
            # Later orders moved off material the undone correction had put back (RECLAIMING).
            effects["moves"] = list((row.summary or {}).get("moves") or []) if row is not None else []
        else:
            # A correction: only the end state matters - the re-run rebuilds the same cart, so
            # money normally doesn't move at all.
            row = db.get(StockOperation, op_ids[-1])
            order = db.get(Order, row.order_id) if row is not None and row.order_id else None
            if order is not None and float(order.amountPayed or 0) > float(order.total or 0) + 0.10:
                money = (f"The customer has paid KSH {float(order.amountPayed) - float(order.total):.2f} "
                         "more than the corrected total - settle it through Payments.")
            notes = [(db.get(StockOperation, oid).summary or {}).get("picks_note") for oid in op_ids]
            picks = next((n for n in notes if n), None)
            if picks:
                effects["lines"].append(picks)
        effects["money_note"] = money
        # The money the UNDONE change moved (the undo op itself records none unless told to).
        target_id = result.undoes_op_id if isinstance(result, StockOperation) else None
        effects["money_moved"] = money_moved(db, target_id) if target_id else 0.0
        return effects
    finally:
        savepoint.rollback()
