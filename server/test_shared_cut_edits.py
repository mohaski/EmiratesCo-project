"""
Editing an order whose leftover another order has used (Dec 2026).

Order A cuts a bar or sheet, order B cuts from what A left, then A is edited or cancelled.

  A  the worksheets that follow name pieces that are really there, for bars and glass;
  B  the "depends on order" warning goes once the cut it waits for is settled;
  C  "not cut" for a cut another order reported: only with the report confirmed wrong, and that
     order goes back on the cutting queue; undoing the edit puts the report back;
  D  the cutting queue counts a re-cut order from its edit, not from the day it was placed;
  E  a random shop floor: every worksheet is carried out as printed, and what lies on the rack in
     the end must be exactly the pieces in the books, by number and size.

Runs against emiratesco_edit_test only (it truncates tables):

    python test_shared_cut_edits.py [seeds]
"""
import random
import sys
from collections import Counter
from datetime import timedelta

from sqlmodel import select, text

import test_order_edit_matrix as M
from config import nairobi_now
from core.audit import undo as undo_engine
from core.inventory import offcutLedger as ledger
from core.inventory import sourceNotice as notices
from core.ordering import orderService
from entities.editHistory import EditHistory
from entities.offcutLedger import OffcutPiece
from entities.opJournal import StockOperation
from entities.orderItems import OrderItem
from entities.orders import Order
from test_source_correction import CUT, NOT_CUT, World, new_bar_line, refused

check = M.check
failures = M.failures


def shown(w, order):
    """The order's cuts as its worksheet says them now."""
    w.db.expire_all()
    r = orderService._order_to_response(w.db.get(Order, order.orderId))
    return [s for i in r.items for l in i.details["lineItems"] for s in l.get("offcut_sources") or []]


def says(src, bar=6.0):
    """One bar cut in short: (source, its length, cut, keep, after order)."""
    ph = src.get("physical")
    if ph:
        return ph["kind"], ph["length"], src["length_used"], ph["keep"], ph["after_order_no"]
    kind = "new_bar" if src["source"] == "full_bar" else "piece"
    return kind, src["offcut_length"] if kind == "piece" else bar, src["length_used"], src["remainder_created"], None


def number(w, order):
    o = w.db.get(Order, order.orderId)
    return o.order_no or o.orderId


def waits_for(src):
    n = src.get("pending_source_notice")
    return (n.get("order_no") or n.get("order_id")) if n else None


def answer(w, order, items_req, own, later=None, wrong=()):
    """The confirmation payload: `own` for every line of this order, `later` for every later cut."""
    plan = orderService.get_reversal_plan(order.orderId, w.db, w.fu, incoming_items=items_req)
    out = {}
    for l in plan["lines"]:
        if l.get("will_reverse") is False:
            continue
        out[l["line_ref"]] = {**own, "laterCuts": {str(c["item_id"]): (later(c["item_id"]) if callable(later) else later)
                                                   for c in l["later_cuts"]}, "reportsWrong": list(wrong)}
    return out


def change(w, order, lines, own, later=None, wrong=()):
    """Edit the order's one item to `lines`, or cancel it (lines=None)."""
    from core.audit.opContext import operation
    if lines is None:
        conf = answer(w, order, None, own, later, wrong)
        with operation(w.db, "cancel", actor=w.fu, order_id=order.orderId, request={}):
            orderService.apply_cancel(order.orderId, w.db, w.fu, cut_confirmations=conf, enforce_window=False)
    else:
        req = [M.req_from_item(w.item(order), lines=lines)]
        M.edit(w.db, order, w.user, req, confirmations=answer(w, order, req, own, later, wrong))
    w.db.commit()


def setting(w, value):
    w.db.exec(text("INSERT INTO system_settings (key, value) VALUES ('provisional_offcuts_enabled', :v) "
                   "ON CONFLICT (key) DO UPDATE SET value = :v").bindparams(v=value))
    w.db.commit()


# ── A. The worksheets ────────────────────────────────────────────────────────────
def a_bars():
    print("\n--- A1. 6.0 bar: A cut 2, B 3 from the 4 left; A edited to 2.5, nothing cut ---")
    w = World("bar")
    a, _ = w.sale([M.line_cut_1d(2.0)])
    b, _ = w.sale([M.line_cut_1d(3.0)])
    check("before: B is cut from A's leftover, and waits for it",
          (says(shown(w, b)[0]), waits_for(shown(w, b)[0])), (("piece", 4.0, 3.0, 1.0, None), number(w, a)))
    change(w, a, [M.line_cut_1d(2.5)], NOT_CUT, "not_cut")
    [sb], [sa] = shown(w, b), shown(w, a)
    check("B's worksheet: a new bar, keep 3", says(sb), ("new_bar", 6.0, 3.0, 3.0, None))
    check("...because A was changed", (sb["physical"]["because_order_no"], waits_for(sb)), (number(w, a), None))
    check("A's: the 3.0 B keeps, by the same number", (says(sa), sa["source_piece_id"]),
          (("piece", 3.0, 2.5, 0.5, None), sb["physical"]["keep_piece_id"]))
    check("...once B is cut", waits_for(sa), number(w, b))
    orderService.mark_cutting_complete_for_order(b.orderId, w.db, w.fu)
    check("B reported: A no longer waits", waits_for(shown(w, a)[0]), None)
    w.ok("A1")
    w.close()

    print("\n--- A2. The same, A cancelled; B had used the leftover up ---")
    w = World("bar")
    a, _ = w.sale([M.line_cut_1d(2.0)])
    b, _ = w.sale([M.line_cut_1d(4.0)])
    change(w, a, None, NOT_CUT, "not_cut")
    [sb] = shown(w, b)
    check("a new bar, and 2.0 to keep that the record didn't have", says(sb), ("new_bar", 6.0, 4.0, 2.0, None))
    c, _ = w.sale([M.line_cut_1d(1.0)])
    [sc] = shown(w, c)
    check("the next sale is cut from that very piece", (sc["source_piece_id"], waits_for(sc)),
          (shown(w, b)[0]["physical"]["keep_piece_id"], number(w, b)))
    w.close()

    print("\n--- A3. A's cut was made: nothing changes for B ---")
    for flag in ("false", "true"):
        w = World("bar")
        setting(w, flag)
        a, _ = w.sale([M.line_cut_1d(2.0)])
        b, _ = w.sale([M.line_cut_1d(3.0)])
        change(w, a, [new_bar_line(2.5)], CUT, "not_cut")
        [sb] = shown(w, b)
        check(f"provisional offcuts {flag}: still A's 4.0 leftover, no warning", (says(sb), waits_for(sb)),
              (("piece", 4.0, 3.0, 1.0, None), None))
        setting(w, "false")
        w.close()

    print("\n--- A4. The bar was itself an offcut: named by its own number ---")
    w = World("bar")
    w.var.stock_quantity = 0
    w.db.add(w.var)
    w.db.commit()
    w.offcut(5.0)
    a, ai = w.sale([M.line_cut_1d(2.0)])
    whole = shown(w, a)[0]["source_piece_id"]
    b, _ = w.sale([M.line_cut_1d(1.0)])
    change(w, a, None, NOT_CUT, "not_cut")
    [sb] = shown(w, b)
    check("cut from the 5.0 offcut", (says(sb), sb["physical"]["piece_id"]), (("piece", 5.0, 1.0, 4.0, None), whole))
    w.close()

    print("\n--- A5. Undoing A's edit brings B's worksheet back ---")
    w = World("bar")
    a, _ = w.sale([M.line_cut_1d(2.0)])
    b, _ = w.sale([M.line_cut_1d(3.0)])
    before = shown(w, b)
    change(w, a, [M.line_cut_1d(2.5)], NOT_CUT, "not_cut")
    op = w.db.exec(select(StockOperation).where(StockOperation.kind == "edit")).one()
    undo_engine.undo_operation(w.db, op.op_id, actor=w.fu, reason="test")
    w.db.commit()
    check("exactly as printed the first time", shown(w, b), before)
    w.close()


def a_glass():
    print("\n--- A6. Glass: B's piece is still part of the sheet ---")
    w = World("glass")
    a, ai = w.sale([M.line_cut_2d(600, 1200)])
    sheet = ai.details["lineItems"][0]["offcut_sources"][0]
    b, _ = w.sale([M.line_cut_2d(1000, 1000)])
    [sb0] = shown(w, b)
    check("B is cut from A's leftover", sb0["source"], "offcut")
    change(w, a, [M.line_cut_2d(500, 1200)], NOT_CUT, "not_cut")
    [sb], [sa] = shown(w, b), shown(w, a)
    ph = sb.get("physical") or {}
    check("B's worksheet: fetch a new sheet", (ph.get("kind"), ph.get("width"), ph.get("height")),
          ("new_sheet", sheet["offcut_width"], sheet["offcut_height"]))
    check("...because A was changed", (ph.get("because_order_no"), waits_for(sb)), (number(w, a), None))
    area = sum(k["width"] * k["height"] for k in ph.get("keep") or []) + sb["offcut_width"] * sb["offcut_height"]
    check("its part and what to keep make up the sheet", area, sheet["offcut_width"] * sheet["offcut_height"])
    kept = [k["piece_id"] for k in ph.get("keep") or []]
    check("A is cut from one of the pieces B keeps, and waits for B",
          (sa["source_piece_id"] in kept, waits_for(sa)), (True, number(w, b)))
    orderService.mark_cutting_complete_for_order(b.orderId, w.db, w.fu)
    [sb], [sa] = shown(w, b), shown(w, a)
    check("B reported: nothing left to say on either", ("physical" in sb, waits_for(sb), "physical" in sa, waits_for(sa)),
          (False, None, False, None))
    w.ok("A6")
    w.close()

    print("\n--- A7. Glass, B already cut (order 370/371): no change, no warning ---")
    w = World("glass")
    a, _ = w.sale([M.line_cut_2d(600, 1200)])
    b, _ = w.sale([M.line_cut_2d(1000, 1000)])
    check("before: B waits for A", waits_for(shown(w, b)[0]), number(w, a))
    change(w, a, [M.line_cut_2d(500, 1200)], NOT_CUT, "already_cut")
    [sb], [sa] = shown(w, b), shown(w, a)
    check("after: neither worksheet carries a warning", ("physical" in sb, waits_for(sb), waits_for(sa)), (False, None, None))
    w.close()


# ── B. When a worksheet went out of date ─────────────────────────────────────────
def b_changed():
    print("\n--- B1. 'Worksheet changed' on both orders, until they are cut ---")
    w = World("bar")
    a, _ = w.sale([M.line_cut_1d(2.0)])
    b, _ = w.sale([M.line_cut_1d(3.0)])

    def changed(order):
        w.db.expire_all()
        r = orderService._order_to_response(w.db.get(Order, order.orderId))
        return bool(r.worksheetChangedAt), shown(w, order)[0].get("physical", {}).get("because_order_no")
    check("a fresh sale: no", (changed(a), changed(b)), ((False, None), (False, None)))
    change(w, a, [M.line_cut_1d(2.5)], NOT_CUT, "not_cut")
    check("A by its own edit, B by A's", (changed(a), changed(b)), ((True, None), (False, number(w, a))))
    rows = {r["orderId"]: r for r in orderService.get_pending_cutting_orders(w.db, w.fu)}
    check("the queue says the same", (bool(rows[a.orderId]["worksheetChangedAt"]), rows[b.orderId]["worksheetChangedAt"],
          rows[b.orderId]["items"][0]["details"]["lineItems"][0]["offcut_sources"][0]["physical"]["because_order_no"]),
          (True, None, number(w, a)))
    for o in (b, a):
        orderService.mark_cutting_complete_for_order(o.orderId, w.db, w.fu)
    check("cut: no longer", (changed(a), changed(b)), ((False, None), (False, None)))
    w.close()


# ── C. Contradicting a cutting report ────────────────────────────────────────────
def c_reports():
    print("\n--- C1. B reported cut, then 'not cut' for it while A is edited ---")
    w = World("bar")
    a, _ = w.sale([M.line_cut_1d(2.0)])
    b, bi = w.sale([M.line_cut_1d(3.0)])
    orderService.mark_cutting_complete_for_order(b.orderId, w.db, w.fu)
    plan = orderService.get_reversal_plan(a.orderId, w.db, w.fu)
    [lc] = plan["lines"][0]["later_cuts"]
    check("the question carries the report", (bool(lc["reported_at"]), lc["order_no"] or lc["order_id"]), (True, number(w, b)))
    before = (w.stock(), w.pool())
    today = nairobi_now()
    msg = refused(lambda: change(w, a, [M.line_cut_1d(2.5)], NOT_CUT, "not_cut"),
                  f"order #{number(w, b)} was reported cut on {today.day} {today:%B}")
    check("refused, naming the order and the day", msg[0] or msg, True)
    check("nothing moved, still reported", ((w.stock(), w.pool()), w.item(b).cutting_completed), (before, True))
    change(w, a, [M.line_cut_1d(2.5)], NOT_CUT, "not_cut", wrong=[bi.item_id])
    it = w.item(b)
    check("confirmed wrong: saved, and B is on the queue again",
          (it.cutting_completed, it.cutting_completed_at, b.orderId in [q["orderId"] for q in orderService.get_pending_cutting_orders(w.db, w.fu)]),
          (False, None, True))
    h = w.db.exec(select(EditHistory).where(EditHistory.entity_id == b.orderId, EditHistory.entity_type == "cutting_report")
                  .order_by(EditHistory.id.desc())).first()
    check("B's history says why", (h.action, "confirmed not cut while" in h.notes), ("marked_not_cut", True))
    check("and B's worksheet is right again", says(shown(w, b)[0]), ("new_bar", 6.0, 3.0, 3.0, None))
    op = w.db.exec(select(StockOperation).where(StockOperation.kind == "edit")).one()
    undo_engine.undo_operation(w.db, op.op_id, actor=w.fu, reason="test")
    w.db.commit()
    check("undoing the edit puts the report back", (w.item(b).cutting_completed, w.item(b).cutting_completed_at is not None), (True, True))
    w.ok("C1")
    w.close()

    print("\n--- C2. Cancelling asks the same; 'already cut' needs nothing more ---")
    w = World("bar")
    a, _ = w.sale([M.line_cut_1d(2.0)])
    b, _ = w.sale([M.line_cut_1d(3.0)])
    orderService.mark_cutting_complete_for_order(b.orderId, w.db, w.fu)
    check("cancel refused too", refused(lambda: change(w, a, None, NOT_CUT, "not_cut"), "was reported cut on")[0], True)
    w.db.rollback()
    change(w, a, None, NOT_CUT, "already_cut")
    check("cancelled", w.db.get(Order, a.orderId).status, "cancelled")
    w.close()

    print("\n--- C3. A cut a correction measured can't be called 'not cut' from another order either ---")
    w = World("bar")
    a, _ = w.sale([M.line_cut_1d(2.0)])
    b, bi = w.sale([M.line_cut_1d(3.0)])
    w.correct_1d(b, bi, new_remainder_length=0.8)
    msg = refused(lambda: change(w, a, [M.line_cut_1d(2.5)], NOT_CUT, "not_cut", wrong=[bi.item_id]), "undo the correction first")
    check("refused even with the report called wrong", msg[0] or msg, True)
    w.close()

    print("\n--- C4. A cleared order (nobody knows) answered 'not cut' goes back on the queue ---")
    w = World("bar")
    a, _ = w.sale([M.line_cut_1d(2.0)])
    b, bi = w.sale([M.line_cut_1d(3.0)])
    b.created_at = nairobi_now() - timedelta(days=20)
    w.db.add(b)
    w.db.commit()
    orderService.clear_old_cutting_items([bi.item_id], w.db, w.fu)
    change(w, a, [M.line_cut_1d(2.5)], NOT_CUT, "not_cut")
    rows = {q["orderId"]: q["old"] for q in orderService.get_pending_cutting_orders(w.db, w.fu)}
    check("listed, as today's work though the order is old", rows.get(b.orderId), False)
    w.close()


# ── D. The queue ─────────────────────────────────────────────────────────────────
def d_queue():
    print("\n--- D1. An old order edited today (order 370) ---")
    w = World("bar")
    old, _ = w.sale([M.line_cut_1d(2.0)])
    never, ni = w.sale([new_bar_line(3.0)])
    fresh, _ = w.sale([new_bar_line(5.0)])
    for o, days in ((old, 78), (never, 60), (fresh, 2)):
        o.created_at = nairobi_now() - timedelta(days=days)
        w.db.add(o)
    w.db.commit()
    orderService.mark_cutting_complete_for_order(old.orderId, w.db, w.fu)
    check("reported: not on the queue", old.orderId in [q["orderId"] for q in orderService.get_pending_cutting_orders(w.db, w.fu)], False)
    change(w, old, [M.line_cut_1d(1.5)], NOT_CUT, wrong=[w.item(old).item_id])
    rows = orderService.get_pending_cutting_orders(w.db, w.fu)
    check("re-cut today: on top, and not old", [(r["orderId"], r["old"]) for r in rows],
          [(old.orderId, False), (fresh.orderId, False), (never.orderId, True)])
    check("it says since when", rows[0]["waitingSince"] > rows[1]["waitingSince"] > rows[0]["createdAt"], True)
    check("the counts agree", orderService.count_pending_cutting_orders(w.db, w.fu), {"recent": 2, "old": 1})
    check("the limit still drops the oldest", [r["orderId"] for r in orderService.get_pending_cutting_orders(w.db, w.fu, limit=1)], [old.orderId])
    cleared = orderService.clear_old_cutting_items([w.item(old).item_id, ni.item_id], w.db, w.fu)["updated"]
    check("clearing old orders leaves it alone", cleared, [ni.item_id])
    w.close()


# ── E. A random floor ────────────────────────────────────────────────────────────
class Floor:
    """What really lies in the shop: pieces by the number a worksheet gave them. Worksheets are
    carried out exactly as printed; one naming a piece that isn't there is a failure."""

    def __init__(self, w, bars):
        self.w, self.bars = w, bars
        self.rack, self.made, self.cut, self.wrong = {}, {}, set(), []

    def take(self, piece_id, size, order):
        have = self.rack.pop(piece_id, None)
        if have is None or any(abs(x - y) > 0.02 for x, y in zip(sorted(have), sorted(size))):
            self.wrong.append(f"order {order.orderId}: wants piece #{piece_id} {size}, the rack has {have}")

    def put(self, piece_id, size):
        self.rack[piece_id] = tuple(float(x) for x in size)

    def do(self, order, seen=()):
        """Cut the order from its worksheet, and report it."""
        if order.orderId in self.cut:
            return
        if order.orderId in seen:
            self.wrong.append(f"orders waiting for each other: {seen}")
            return
        for src in self.to_cut(order):
            other = waits_for(src)
            if other and other != number(self.w, order):
                first = self.w.db.exec(select(Order).where((Order.order_no == other) | (Order.orderId == other))).first()
                self.do(first, (*seen, order.orderId))
        for src in self.to_cut(order):
            (self._bar if self.bars else self._glass)(order, src)
        self.cut.add(order.orderId)
        orderService.mark_cutting_complete_for_order(order.orderId, self.w.db, self.w.fu)

    def _bar(self, order, src):
        kind, length, used, keep, _ = says(src, 21.0)
        ph = src.get("physical") or {}
        if kind == "piece":
            self.take(ph.get("piece_id") or src["source_piece_id"], (length,), order)
        if abs(length - used - keep) > 0.02:
            self.wrong.append(f"order {order.orderId}: {length} - {used} is not {keep}")
        if keep > 0.01:
            self.put(ph["keep_piece_id"] if ph else src["remainder_piece_id"], (keep,))
        self.made.setdefault(order.orderId, []).append((used,))

    def _glass(self, order, src):
        ph, part = src.get("physical"), (src["offcut_width"], src["offcut_height"])
        if ph:
            if ph["kind"] == "piece":
                self.take(ph["piece_id"], (ph["width"], ph["height"]), order)
            for k in ph["keep"]:
                self.put(k["piece_id"], (k["width"], k["height"]))
        elif src["source"] == "offcut" and src.get("owns_consumption") is not False:
            self.take(src["source_piece_id"], part, order)
        for r in src.get("remainders_created") or []:
            self.put(r["piece_id"], (r["width"], r["height"]))
        self.made.setdefault(order.orderId, []).extend((c["width"], c["height"]) for c in src["cuts"])

    def handed_back(self, order, pieces_before):
        """An edit or cancel of an order already cut: its cut pieces go on the rack, under the
        numbers the books give them. A line the edit left as it was stays cut."""
        mine = self.made.pop(order.orderId, [])
        for p in self.w.db.exec(select(OffcutPiece).where(OffcutPiece.piece_id > pieces_before,
                                                          OffcutPiece.origin == ledger.ORIGIN_RESTORE_CREDIT)).all():
            size = (p.length,) if self.bars else (p.width, p.height)
            hit = next((m for m in mine if all(abs(x - y) < 0.02 for x, y in zip(sorted(m), sorted(size)))), None)
            if hit is None:
                self.wrong.append(f"order {order.orderId}: the books got back {size}, never cut for it")
                continue
            mine.remove(hit)
            self.put(p.piece_id, size)
        self.made[order.orderId] = mine
        self.w.db.expire_all()
        for i in self.items(order):  # a line that wants exactly a piece just handed back keeps it
            for s in [s for l in i.details["lineItems"] for s in l["offcut_sources"]] if i.cutting_completed_at else ():
                if s.get("source_piece_id") in self.rack and s["source_piece_id"] > pieces_before:
                    mine.append(self.rack.pop(s["source_piece_id"]))
        if any(not i.cutting_completed_at for i in self.items(order)):
            self.cut.discard(order.orderId)

    def items(self, order):
        return self.w.db.exec(select(OrderItem).where(OrderItem.order_id == order.orderId).order_by(OrderItem.item_id)).all()

    def to_cut(self, order):
        """The cuts of the order's worksheet that aren't made yet."""
        return [s for i in self.items(order) if not i.cutting_completed_at
                for l in notices.live_details(self.w.db, i.details, order, i.item_id)["lineItems"] for s in l["offcut_sources"]]


def run_floor(kind, seed):
    rng = random.Random(f"{kind}-{seed}")
    w = World(kind)
    bars = kind == "bar"
    if bars:
        w.var.length = 21.0
        w.db.add(w.var)
        w.db.commit()
    floor, live, said = Floor(w, bars), [], 0

    def lines():
        return ([M.line_cut_1d(rng.choice([1, 2, 3, 4, 5, 7, 9])) for _ in range(rng.choice([1, 1, 2]))] if bars else
                [M.line_cut_2d(*rng.choice([(600, 1200), (500, 700), (1000, 1000), (300, 1600), (800, 900)]), rng.choice([1, 1, 2]))])
    for _ in range(14):
        act = rng.random()
        if act < 0.5 or not live:
            live.append(w.sale(lines())[0])
        elif act < 0.65:
            floor.do(rng.choice(live))
        else:
            order = rng.choice(live)
            if floor.made.get(order.orderId):
                floor.do(order)  # an order half cut (an edit replaced one of its lines) is finished first
            done = order.orderId in floor.cut
            last = w.db.exec(select(OffcutPiece.piece_id).order_by(OffcutPiece.piece_id.desc())).first() or 0
            in_cut = {i.item_id for i in w.db.exec(select(OrderItem)).all() if i.order_id in floor.cut}
            new = None if rng.random() < 0.35 else lines()
            change(w, order, new, CUT if done else NOT_CUT, lambda item_id: "already_cut" if item_id in in_cut else "not_cut")
            if done:
                # Its cut pieces are back before anything is cut from them; a re-cut from one is
                # then the edited order's own worksheet to carry out.
                floor.handed_back(order, last)
            if new is None:
                live = [o for o in live if o.orderId != order.orderId]
        said += sum("physical" in s for o in live for s in shown(w, o))
    for order in list(live):
        floor.do(order)
    w.db.expire_all()
    if not bars:  # glass nobody cut after all: the books hold it as its parts, the rack whole
        for piece_id in list(floor.rack):
            whole = w.db.get(OffcutPiece, piece_id)
            parts = ledger.children(w.db, piece_id) if notices._never_cut(w.db, whole) else []
            free = [p for p in parts if p.state == "available"]
            if free and all(p.state != "consumed" for p in parts) and abs(
                    sum(p.width * p.height for p in free) - whole.width * whole.height) < 1:
                del floor.rack[piece_id]
                floor.rack.update({p.piece_id: (p.width, p.height) for p in free})
    books = {p.piece_id: ((p.length,) if bars else (p.width, p.height)) for p in w.db.exec(
        select(OffcutPiece).where(OffcutPiece.state == "available", OffcutPiece.offcut_row_id.is_not(None))).all()}
    # By size: the books can have renumbered a piece since the cutter wrote its number on it.
    sizes = [Counter(tuple(sorted(round(x, 2) for x in v)) for v in d.values()) for d in (floor.rack, books)]
    if not floor.wrong and sizes[0] != sizes[1]:
        floor.wrong.append(f"rack and books differ: only on the rack {dict(sizes[0] - sizes[1])}, only in the books {dict(sizes[1] - sizes[0])}")
    w.close()
    return floor.wrong, said


def e_floor(seeds):
    for kind in ("bar", "glass"):
        print(f"\n--- E. {seeds} random shops, {kind} ---")
        bad, said = [], 0
        for seed in range(seeds):
            wrong, n = run_floor(kind, seed)
            said += n
            bad += [f"seed {seed}: {x}" for x in wrong[:1]]
        check(f"every worksheet could be carried out, and rack = books ({len(bad)} of {seeds} not)", bad[:6], [])
        check("the case came up", said > 0, True)


def main():
    a_bars()
    a_glass()
    b_changed()
    c_reports()
    d_queue()
    e_floor(int(sys.argv[1]) if len(sys.argv) > 1 else 40)
    print("\n" + "=" * 68)
    if failures:
        print(f"{len(failures)} FAILED:")
        for f in failures:
            print(f"  - {f}")
        raise SystemExit(1)
    print("All shared-cut checks passed.")


if __name__ == "__main__":
    main()
