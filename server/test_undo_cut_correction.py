"""
Undoing a manager's cut correction (core/audit/undo.py: CUT CORRECTIONS, RECLAIMING), against
the TEST database.

What has to hold:
  - undoing a correction leaves EXACTLY the state before it: stock, pooled rows, available
    pieces and the order's cut records;
  - when a later order was given material the correction had put back, the undo moves that
    order onto other material, and the end state is what it would have been had the
    correction never been made - checked against a second world where it never was;
  - what can't be moved is refused with the reason, and nothing moves;
  - nothing around it changes: edit/cancel undo as before, a correction can't be re-run with
    cut answers, the undo's internal fate can't be sent in a request, and the consistency
    check (core/audit/integrity.py) is clean after every step.

Run against emiratesco_edit_test only (it truncates tables):

    python test_undo_cut_correction.py
"""
import copy
import json
from datetime import datetime

from fastapi import HTTPException
from sqlmodel import select

import test_order_edit_matrix as M
from test_source_correction import NOT_CUT, World, new_bar_line
from core.audit import undo as undo_engine
from core.audit.opContext import operation
from core.ordering import operationsService
from entities.offcutLedger import OffcutPiece
from entities.offcuts import Offcut
from entities.opJournal import StockOperation
from entities.orderItems import OrderItem
from entities.products import Product
from entities.variants import Variant

check = M.check
failures = M.failures


# ── helpers ─────────────────────────────────────────────────────────────────────

def sale(w, lines, cut_done=False):
    """A checkout, journaled as a sale operation the way the till records one."""
    order = M.new_order(w.db, w.user)
    with operation(w.db, "sale", actor=w.fu, order_id=order.orderId):
        item = M.add_item(w.db, order, w.prod, w.var, lines)
        if cut_done:
            item.cutting_completed = True
            item.cutting_completed_at = datetime.utcnow()
            w.db.add(item)
    w.db.commit()
    return order, item


def state(w, *orders):
    """Everything an undo must restore: stock (variant and product), the pool, the available
    pieces, and the orders' cut records."""
    db = w.db
    db.expire_all()
    pool = w.pool()
    pieces = sorted(((round(p.length or 0, 3), p.width, p.height, bool(p.is_scrap)) for p in db.exec(
        select(OffcutPiece).where(OffcutPiece.product_id == w.prod.productId,
                                  OffcutPiece.state == "available")).all()), key=str)
    # which order item each pooled row records as its producer (an undo must restore the link too)
    links = sorted(((r.offcutId, r.quantity, r.source_item_id) for r in db.exec(
        select(Offcut).where(Offcut.product_id == w.prod.productId, Offcut.quantity > 0)).all()), key=str)
    items = {}
    for o in orders:
        for it in db.exec(select(OrderItem).where(OrderItem.order_id == o.orderId)).all():
            items[(o.orderId, it.item_id)] = json.dumps(it.details, sort_keys=True, default=str)
    return {"stock": (db.get(Variant, w.var.variantId).stock_quantity,
                      db.get(Product, w.prod.productId).stock_quantity),
            "pool": pool, "pieces": pieces, "links": links, "items": items}


def material(s):
    return {k: s[k] for k in ("stock", "pool", "pieces")}


def last_op(w, order, kind=None):
    q = select(StockOperation).where(StockOperation.order_id == order.orderId)
    if kind:
        q = q.where(StockOperation.kind == kind)
    w.db.expire_all()
    return w.db.exec(q.order_by(StockOperation.created_at.desc())).first()


def undo(w, op):
    row = undo_engine.undo_operation(w.db, op.op_id, actor=w.fu, reason="test")
    w.db.commit()
    return row


def undo_refused(w, op):
    try:
        undo_engine.undo_operation(w.db, op.op_id, actor=w.fu, reason="test")
    except undo_engine.UndoRefused as e:
        w.db.rollback()
        return e.reasons
    w.db.rollback()
    return None


def line_of(w, order, li=0):
    return w.item(order).details["lineItems"][li]


def piece(w, piece_id):
    w.db.expire_all()
    return w.db.get(OffcutPiece, piece_id)


def exact_undo(label, kind, setup, correct):
    """setup(w) -> order; correct(w, order). The correction must change something, and undoing
    it must give back exactly what was there before."""
    w = World(kind)
    o = setup(w)
    before = state(w, o)
    correct(w, o)
    check(f"{label}: the correction changed something", state(w, o) != before, True)
    w.ok(f"{label}: after the correction")
    op = last_op(w, o, "cut_correction")
    undo(w, op)
    after = state(w, o)
    for part in ("stock", "pool", "pieces", "links", "items"):
        check(f"{label}: undo restores {part}", after[part], before[part])
    check(f"{label}: the correction is marked undone", last_op(w, o, "cut_correction").status, "undone")
    w.ok(f"{label}: after the undo")
    w.close()


# ── 1. Bars: every kind of correction is undone exactly ─────────────────────────

def u1_bars():
    print("\n--- U1. Bars: every correction kind is undone exactly ---")

    def bar_sale(cut, offcut=None, after=None):
        def setup(w):
            if offcut:
                w.offcut(offcut)
            o, _ = sale(w, [M.line_cut_1d(cut)])
            if after:
                w.offcut(after)
            return o
        return setup

    exact_undo("U1a leftover re-measured", "bar", bar_sale(4.0),
               lambda w, o: w.correct_1d(o, w.item(o), new_remainder_length=1.5))
    exact_undo("U1b new bar never used (back to stock)", "bar", bar_sale(4.0, after=5.0),
               lambda w, o: w.correct_1d(o, w.item(o), source_unused=True))
    for fate, extra in (("available", {}), ("avoid", {}), ("scrap", {}), ("missing", {}),
                        ("remeasure", {"remeasure": {"length": 4.5}})):
        exact_undo(f"U1c offcut never used ({fate})", "bar", bar_sale(4.0, offcut=5.0),
                   lambda w, o, fate=fate, extra=extra: w.correct_1d(o, w.item(o), source_unused=True,
                                                                    source_fate=fate, **extra))
    exact_undo("U1d re-measured into two parts, cut from part 2", "bar", bar_sale(2.0, offcut=5.0),
               lambda w, o: w.correct_1d(o, w.item(o), source_unused=True, source_fate="remeasure",
                                         remeasure=[{"length": 2.0}, {"length": 2.5}], use_original=True,
                                         original_part=1))
    exact_undo("U1e source replaced by a new bar", "bar", bar_sale(2.0, offcut=5.0),
               lambda w, o: w.correct_1d(o, w.item(o), new_remainder_length=3.0, replace_source=True,
                                         force_new_source=True))
    exact_undo("U1f source replaced by an offcut", "bar", bar_sale(2.0, offcut=5.0, after=2.5),
               lambda w, o: w.correct_1d(o, w.item(o), new_remainder_length=3.0, replace_source=True))
    exact_undo("U1g offcut never used, put back onto a pooled row of its size", "bar", bar_sale(4.0, offcut=5.0, after=5.0),
               lambda w, o: w.correct_1d(o, w.item(o), source_unused=True, source_fate="available"))

    def replacement_leftover_on_a_row(w):
        w.offcut(5.0)
        o, _ = sale(w, [M.line_cut_1d(4.0)])
        w.offcut(4.5)                                 # the replacement: leaves 0.5 ...
        w.offcut(0.5)                                 # ... which lands on this row
        return o

    exact_undo("U1i replacement's leftover lands on a pooled row of its size (producer link)", "bar",
               replacement_leftover_on_a_row,
               lambda w, o: w.correct_1d(o, w.item(o), source_unused=True, source_fate="available"))

    def glass_twin(w):
        w.offcut(w=1000.0, h=1000.0)
        o, _ = sale(w, [M.line_cut_2d(600, 600)])
        w.offcut(w=1000.0, h=1000.0)
        return o

    exact_undo("U1h glass offcut never used, put back onto a pooled row of its size", "glass", glass_twin,
               lambda w, o: w.correct_2d(o, w.item(o), source_unused=True, source_fate="available"))


# ── 2. Glass: every kind of correction is undone exactly ────────────────────────

def u2_glass():
    print("\n--- U2. Glass: every correction kind is undone exactly ---")

    def remainders(w, o):
        ev = line_of(w, o)["offcut_sources"][0]
        return [{"width": r["width"], "height": r["height"]} for r in ev["remainders_created"]]

    def leftover_smaller(w, o):
        rems = remainders(w, o)
        rems[0] = {"width": rems[0]["width"] - 40, "height": rems[0]["height"]}
        w.correct_2d(o, w.item(o), new_remainders=rems)

    exact_undo("U2a leftover re-measured", "glass",
               lambda w: sale(w, [M.line_cut_2d(600, 600)])[0], leftover_smaller)

    def two_cuts_then_decoy(w):
        o, _ = sale(w, [M.line_cut_2d(600, 600, 2)])
        w.offcut(w=1000.0, h=1000.0)                  # fits, but "new sheet" is asked for
        return o

    def missed_cut(w, o):
        w.correct_2d(o, w.item(o), new_remainders=remainders(w, o), failed_cuts=[(0, 1)], force_new_source=True)

    exact_undo("U2b missed cut re-supplied from a new sheet", "glass", two_cuts_then_decoy, missed_cut)

    def shared_sheet(w):
        o, i = sale(w, [M.line_cut_2d(600, 600), M.line_cut_2d(400, 400)])
        w.offcut(w=1000.0, h=1000.0)
        return o

    def shared_never_used(w, o):
        i = w.item(o)
        owner = next(n for n, l in enumerate(i.details["lineItems"]) if l["offcut_sources"][0].get("owns_consumption"))
        w.correct_2d(o, i, owner, 0, source_unused=True)

    exact_undo("U2c shared sheet never used", "glass", shared_sheet, shared_never_used)

    def damaged(w):
        w.offcut(w=1000.0, h=1000.0)
        return sale(w, [M.line_cut_2d(400, 900)])[0]

    exact_undo("U2d damaged offcut, cut from re-measured part 2", "glass", damaged,
               lambda w, o: w.correct_2d(o, w.item(o), source_unused=True, source_fate="remeasure",
                                         remeasure=[{"width": 500, "height": 1000}, {"width": 450, "height": 1000}],
                                         assignments=[{"line_idx": 0, "cut_idx": 0, "source": "original:1"}]))

    def two_offcuts(w):
        o, _ = sale(w, [M.line_cut_2d(600, 600, 2)])
        w.offcut(w=650.0, h=650.0)
        w.offcut(w=700.0, h=700.0)
        return o

    def per_piece(w, o):
        rows = {(round(r.width), round(r.height)): r.offcutId for r in w.db.exec(
            select(Offcut).where(Offcut.product_id == w.prod.productId, Offcut.quantity > 0)).all()}
        w.correct_2d(o, w.item(o), new_remainders=remainders(w, o), failed_cuts=[(0, 0), (0, 1)], assignments=[
            {"line_idx": 0, "cut_idx": 0, "source": str(rows[(700, 700)])},
            {"line_idx": 0, "cut_idx": 1, "source": str(rows[(650, 650)])}])

    exact_undo("U2e missed cuts, one offcut picked per piece", "glass", two_offcuts, per_piece)


# ── 3. Reclaiming: a later order was given what the correction put back ─────────

def u3_reclaim_returned_source():
    print("\n--- U3. Bars: order B was given the offcut the correction put back ---")
    # with the correction (then undone)
    w = World("bar")
    w.offcut(5.0)
    a, _ = sale(w, [M.line_cut_1d(4.0)])                # A cuts 4.0 from the 5.0, leaving 1.0
    a_before = state(w, a)["items"]
    src_piece = line_of(w, a)["offcut_sources"][0]["source_piece_id"]
    w.correct_1d(a, w.item(a), source_unused=True)    # "the 5.0 was never used": back in the pool
    corr = last_op(w, a, "cut_correction")
    b, bi = sale(w, [M.line_cut_1d(4.5)])              # B is given the 5.0
    check("B was given the offcut the correction put back", piece(w, src_piece).consumed_by_item_id, bi.item_id)
    before_preview = state(w, a, b)
    prev = operationsService.preview_undo(corr.op_id, w.db, w.fu)
    check("preview: it can be undone", (prev["undoable"], prev["reasons"]), (True, []))
    check("preview: B's move is listed", [("moves to a new bar" in m["text"], m["order_id"]) for m in prev["moves"]],
          [(True, b.orderId)])
    check("preview saved nothing", state(w, a, b), before_preview)
    row = undo(w, corr)
    end = state(w, a, b)
    check("A's cut records are exactly as before the correction",
          {k: v for k, v in end["items"].items() if k[0] == a.orderId}, a_before)
    check("the 5.0 is A's again", piece(w, src_piece).consumed_by_item_id, w.item(a).item_id)
    bl = line_of(w, b)
    check("B's cut from the 5.0 is recorded as reclaimed",
          [(v["source_piece_id"], v["voided"]["reason"]) for v in bl.get("voided_sources") or []],
          [(src_piece, "source_reclaimed")])
    check("B's cut now comes from a new bar", [e["source"] for e in bl["offcut_sources"]], ["full_bar"])
    move_op = last_op(w, b, "cut_correction")
    check("B's move is its own operation, made by the undo",
          (move_op.summary.get("made_by_undo"), (row.summary or {}).get("moves", [{}])[0].get("op_id")),
          (row.op_id, move_op.op_id))
    w.ok("U3 after the undo")
    with_corr = material(end)
    w.close()

    # the same sales, with no correction at all
    w = World("bar")
    w.offcut(5.0)
    sale(w, [M.line_cut_1d(4.0)])
    sale(w, [M.line_cut_1d(4.5)])
    check("U3: stock, pool and pieces == never corrected", with_corr, material(state(w)))
    w.close()


def u4_reclaim_prefers_restored_piece():
    print("\n--- U4. Bars: B is moved onto the piece the undo restored, not just the best fit ---")
    w = World("bar")
    w.offcut(5.0)
    a, _ = sale(w, [M.line_cut_1d(1.0)])                # A: 1.0 from the 5.0, leaving 4.0
    w.offcut(1.2)
    w.correct_1d(a, w.item(a), source_unused=True)    # A re-supplied from the 1.2; the 5.0 back
    corr = last_op(w, a, "cut_correction")
    b, bi = sale(w, [M.line_cut_1d(3.0)])              # B takes the 5.0
    w.offcut(3.5)                                     # a closer fit for B than the restored 4.0
    undo(w, corr)
    rep = line_of(w, b)["offcut_sources"][-1]
    check("B is cut from the restored 4.0 (A's real leftover), not the 3.5",
          (rep["source"], rep["offcut_length"]), ("offcut", 4.0))
    check("pool: the 1.2 back, the 3.5 untouched, B's 1.0 leftover", sorted(p[0] for p in w.pool()), [1.0, 1.2, 3.5])
    check("no bar drawn", state(w)["stock"], (40, 40))
    w.ok("U4")
    w.close()


def u5_reclaim_replacement_leftover():
    print("\n--- U5. Bars: B was given the leftover of the correction's replacement bar ---")
    w = World("bar")
    w.offcut(3.5)
    a, _ = sale(w, [M.line_cut_1d(3.0)])
    w.correct_1d(a, w.item(a), source_unused=True, force_new_source=True)   # new bar, 3.0 left
    corr = last_op(w, a, "cut_correction")
    b, bi = sale(w, [M.line_cut_1d(2.8)])              # B takes that 3.0
    check("B took the replacement's leftover", line_of(w, b)["offcut_sources"][0]["offcut_length"], 3.0)
    undo(w, corr)
    w.ok("U5")
    with_corr = material(state(w))
    w.close()
    w = World("bar")
    w.offcut(3.5)
    sale(w, [M.line_cut_1d(3.0)])
    sale(w, [M.line_cut_1d(2.8)])
    check("U5: stock, pool and pieces == never corrected", with_corr, material(state(w)))
    w.close()


def u6_reclaim_glass_source():
    print("\n--- U6. Glass: B was given the offcut the correction put back ---")
    w = World("glass")
    w.offcut(w=1000.0, h=1000.0)
    a, _ = sale(w, [M.line_cut_2d(600, 600)])
    a_before = state(w, a)["items"]
    w.offcut(w=700.0, h=700.0)
    w.correct_2d(a, w.item(a), source_unused=True)
    corr = last_op(w, a, "cut_correction")
    b, _ = sale(w, [M.line_cut_2d(900, 900)])
    check("B was given the 1000x1000", line_of(w, b)["offcut_sources"][0].get("offcut_width"), 1000.0)
    undo(w, corr)
    check("A exactly as before the correction",
          {k: v for k, v in state(w, a)["items"].items()}, a_before)
    w.ok("U6")
    with_corr = material(state(w))
    w.close()
    w = World("glass")
    w.offcut(w=1000.0, h=1000.0)
    sale(w, [M.line_cut_2d(600, 600)])
    w.offcut(w=700.0, h=700.0)
    sale(w, [M.line_cut_2d(900, 900)])
    check("U6: stock, pool and pieces == never corrected", with_corr, material(state(w)))
    w.close()


def u7_reclaim_glass_corrected_leftover():
    print("\n--- U7. Glass: B was given a leftover the correction re-measured ---")

    def world(corrected):
        w = World("glass")
        a, _ = sale(w, [M.line_cut_2d(600, 600)])
        ev = line_of(w, a)["offcut_sources"][0]
        big = max(ev["remainders_created"], key=lambda r: r["width"] * r["height"])
        corr = None
        if corrected:
            rems = [{"width": r["width"] - (20 if r is big else 0), "height": r["height"]} for r in ev["remainders_created"]]
            w.correct_2d(a, w.item(a), new_remainders=rems)
            corr = last_op(w, a, "cut_correction")
        b, _ = sale(w, [M.line_cut_2d(big["width"] - 200, big["height"] - 200)])
        return w, a, b, big, corr

    w, a, b, big, corr = world(True)
    check("B was given the re-measured leftover",
          line_of(w, b)["offcut_sources"][0].get("offcut_width"), big["width"] - 20)
    undo(w, corr)
    rep = line_of(w, b)["offcut_sources"][-1]
    check("B now cut from the leftover as first recorded",
          (rep.get("offcut_width"), rep.get("offcut_height")), (big["width"], big["height"]))
    w.ok("U7")
    with_corr = material(state(w))
    w.close()
    w, *_ = world(False)
    check("U7: stock, pool and pieces == never corrected", with_corr, material(state(w)))
    w.close()


# ── 4. What can't be moved is refused, and nothing moves ──────────────────────

def returned_world(b_cut=4.5, b_cut_done=False):
    w = World("bar")
    w.offcut(5.0)
    a, _ = sale(w, [M.line_cut_1d(4.0)])
    w.correct_1d(a, w.item(a), source_unused=True)
    corr = last_op(w, a, "cut_correction")
    b, bi = sale(w, [M.line_cut_1d(b_cut)], cut_done=b_cut_done)
    return w, a, b, corr


def u8_refusals():
    print("\n--- U8. Refused: B's own leftover was cut by C; an open sale holds it ---")
    w, a, b, corr = returned_world()
    c, _ = sale(w, [M.line_cut_1d(0.45)])               # C cuts B's 0.5 leftover
    before = state(w, a, b, c)
    reasons = undo_refused(w, corr)
    label_b, label_c = f"order #{b.order_no or b.orderId}", f"order #{c.order_no or c.orderId}"
    check("refused, naming B and C", bool(reasons) and any(label_b in r and label_c in r for r in reasons), True)
    check("nothing moved", state(w, a, b, c), before)
    check("the correction is still in effect", last_op(w, a, "cut_correction").status, "applied")
    w.ok("U8 C")
    w.close()

    w, a, b, corr = returned_world()
    o = w.db.get(type(b), b.orderId)
    o.status = "held"                                 # B is an open sale window at the till
    w.db.add(o)
    w.db.commit()
    before = state(w, a)
    reasons = undo_refused(w, corr)
    check("refused while an open sale holds it", bool(reasons) and any("open sale" in r for r in reasons), True)
    check("nothing moved", state(w, a), before)
    w.close()


def u9_given_back_or_deleted():
    print("\n--- U9. The piece came back (B cancelled) or was deleted by hand ---")
    w, a, b, corr = returned_world()
    w.cancel(b, w.item(b), NOT_CUT)                   # the 5.0 back in the pool
    undo(w, corr)
    w.ok("U9 given back")
    given_back = material(state(w))
    w.close()

    w, a, b, corr = None, None, None, None
    w = World("bar")
    w.offcut(5.0)
    a, _ = sale(w, [M.line_cut_1d(4.0)])
    w.correct_1d(a, w.item(a), source_unused=True)
    corr = last_op(w, a, "cut_correction")
    from core.inventory.products import service as product_service
    ceo = M.FakeUser(str(w.user.userId))
    ceo.role = "ceo"
    row = next(r for r in w.db.exec(select(Offcut).where(Offcut.product_id == w.prod.productId,
                                                          Offcut.quantity > 0)).all() if abs(r.length - 5.0) < 1e-6)
    product_service.bulk_delete_offcuts([row.offcutId], w.db, ceo)
    w.db.commit()
    undo(w, corr)
    w.ok("U9 deleted by hand")
    deleted = material(state(w))
    w.close()

    w = World("bar")
    w.offcut(5.0)
    sale(w, [M.line_cut_1d(4.0)])
    never = material(state(w))
    w.close()
    check("U9: B cancelled, then undo == never corrected", given_back, never)
    check("U9: deleted by hand, then undo == never corrected (no phantom 5.0)", deleted, never)


def u10_row_emptied_later():
    print("\n--- U10. The pooled row the correction took from was emptied by a later sale ---")

    def world(corrected):
        w = World("bar")
        w.offcut(3.0)
        w.offcut(3.0)                                 # one row, two pieces
        a, _ = sale(w, [new_bar_line(2.0)])
        corr = None
        if corrected:
            row = next(r for r in w.db.exec(select(Offcut).where(Offcut.product_id == w.prod.productId,
                                                                  Offcut.quantity > 1)).all())
            w.correct_1d(a, w.item(a), new_remainder_length=4.0, replace_source=True, forced_offcut_id=row.offcutId)
            corr = last_op(w, a, "cut_correction")
        sale(w, [M.line_cut_1d(2.5)])                 # takes the last 3.0: the row is deleted
        return w, corr

    w, corr = world(True)
    undo(w, corr)
    w.ok("U10")
    with_corr = material(state(w))
    w.close()
    w, _ = world(False)
    check("U10: stock, pool and pieces == never corrected", with_corr, material(state(w)))
    w.close()


# ── 5. Order of undoing, and the edit/cancel paths around it ─────────────────────

def u11_lifo():
    print("\n--- U11. Two corrections, and an edit before a correction: last in, first out ---")
    w = World("bar")
    w.offcut(5.0)
    a, _ = sale(w, [M.line_cut_1d(4.0)])
    start = state(w, a)
    w.correct_1d(a, w.item(a), new_remainder_length=0.8)
    first = last_op(w, a, "cut_correction")
    w.correct_1d(a, w.item(a), source_unused=True, source_fate="avoid")
    second = last_op(w, a, "cut_correction")
    reasons = undo_refused(w, first)
    check("the earlier correction waits for the later", bool(reasons) and any("undo that first" in r for r in reasons), True)
    undo(w, second)
    undo(w, first)
    end = state(w, a)
    for part in ("stock", "pool", "pieces", "links", "items"):
        check(f"both undone == start: {part}", end[part], start[part])
    w.ok("U11 corrections")
    w.close()

    w = World("bar")
    a, i = sale(w, [M.line_cut_1d(4.0)])
    start = state(w, a)
    w.edit(a, i, [M.line_cut_1d(3.0)], NOT_CUT)
    edit_op = last_op(w, a, "edit")
    w.correct_1d(a, w.item(a), new_remainder_length=2.5)
    corr = last_op(w, a, "cut_correction")
    reasons = undo_refused(w, edit_op)
    check("the edit waits for the correction made after it",
          bool(reasons) and any("undo that first" in r for r in reasons), True)
    undo(w, corr)
    undo(w, edit_op)
    end = state(w, a)
    for part in ("stock", "pool", "pieces", "links", "items"):
        check(f"correction then edit undone == start: {part}", end[part], start[part])
    w.ok("U11 edit + correction")
    w.close()


def u12_scope():
    print("\n--- U12. The move can't be undone alone; corrections can't be re-run; internal fate refused ---")
    w, a, b, corr = returned_world(b_cut_done=True)
    prev = operationsService.preview_undo(corr.op_id, w.db, w.fu)
    check("B is marked cut: the move says to check", any("already cut" in m["text"] for m in prev["moves"]), True)
    undo(w, corr)
    move = last_op(w, b, "cut_correction")
    reasons = undo_refused(w, move)
    check("the move can't be undone on its own", bool(reasons) and any("made by undoing" in r for r in reasons), True)
    listed = {o["op_id"]: o for o in operationsService.list_order_operations(b.orderId, w.db, w.fu)}
    check("B's history: the move is listed, described, without Undo",
          (listed[move.op_id]["can_undo"], "moved off" in (listed[move.op_id]["description"] or "")), (False, True))
    listed_a = {o["op_id"]: o for o in operationsService.list_order_operations(a.orderId, w.db, w.fu)}
    check("A's history: the correction is undone and described",
          (listed_a[corr.op_id]["status"], "source never used" in (listed_a[corr.op_id]["description"] or "")),
          ("undone", True))
    w.close()

    w = World("bar")
    w.offcut(5.0)
    a, _ = sale(w, [M.line_cut_1d(4.0)])
    w.correct_1d(a, w.item(a), new_remainder_length=0.5)
    corr = last_op(w, a, "cut_correction")
    from entities.editHistory import EditHistory
    entry = w.db.exec(select(EditHistory).where(EditHistory.entity_type == "profile_offcut_correction",
                                                EditHistory.entity_id == a.orderId)).first()
    check("the Activity Log entry carries the operation (its Undo button needs it)",
          (entry.after_snapshot or {}).get("op_id"), corr.op_id)
    listed = {o["op_id"]: o for o in operationsService.list_order_operations(a.orderId, w.db, w.fu)}
    check("a correction lists with Undo", (listed[corr.op_id]["can_undo"], listed[corr.op_id]["description"]),
          (True, f"{w.prod.name} {w.var.name or ''}".strip() + ": leftover 1 → 0.5"))
    before = state(w, a)
    try:
        operationsService.correction_plan(corr.op_id, w.db, w.fu)
        check("no cut answers to correct on a correction", False, True)
    except HTTPException as e:
        w.db.rollback()
        check("no cut answers to correct on a correction", e.status_code, 400)
    res = operationsService.preview_correction(corr.op_id, {}, w.db, w.fu)
    check("re-run preview refused", res["undoable"], False)
    try:
        undo_engine.correct_operation(w.db, corr.op_id, actor=w.fu, reason="t", cut_confirmations={})
        check("re-run refused", False, True)
    except undo_engine.UndoRefused:
        w.db.rollback()
        check("re-run refused", True, True)
    check("nothing moved", state(w, a), before)
    try:
        w.correct_1d(a, w.item(a), source_unused=True, source_fate="reclaimed")
        check("the undo's own fate is refused from a request", False, True)
    except HTTPException as e:
        w.db.rollback()
        check("the undo's own fate is refused from a request", e.status_code, 422)
    check("nothing moved", state(w, a), before)
    w.ok("U12")
    w.close()


def u13_http():
    print("\n--- U13. Over HTTP: list, preview, undo with the PIN ---")
    from fastapi.testclient import TestClient
    import main
    from core.settings.service import set_cancel_pin
    from core.userManagement.authService import get_current_user
    from db.database import get_session

    w, a, b, corr = returned_world()
    set_cancel_pin(w.db, "4321", w.fu)
    main.app.dependency_overrides[get_session] = lambda: w.db
    main.app.dependency_overrides[get_current_user] = lambda: w.fu
    client = TestClient(main.app)
    try:
        r = client.get(f"/orders/{a.orderId}/operations")
        ops = {o["op_id"]: o for o in r.json()}
        check("list: 200, the correction can be undone", (r.status_code, ops[corr.op_id]["can_undo"]), (200, True))
        r = client.post(f"/orders/operations/{corr.op_id}/undo-preview")
        check("preview: 200, undoable, B's move listed",
              (r.status_code, r.json()["undoable"], [m["order_id"] for m in r.json()["moves"]]), (200, True, [b.orderId]))
        r = client.post(f"/orders/operations/{corr.op_id}/undo", json={"pin": "0000", "reason": "x"})
        check("wrong PIN refused", r.status_code, 403)
        r = client.post(f"/orders/operations/{corr.op_id}/undo", json={"pin": "4321", "reason": "entered on the wrong line"})
        check("undo: 200 and the move returned", (r.status_code, len(r.json().get("moves") or [])), (200, 1))
        r = client.get(f"/orders/{b.orderId}/operations")
        moves = [o for o in r.json() if o["kind"] == "cut_correction"]
        check("B's history shows the move, without Undo", [o["can_undo"] for o in moves], [False])
        w.ok("U13")
    finally:
        main.app.dependency_overrides.clear()
        w.close()


def u14_two_holders():
    print("\n--- U14. The correction re-measured the offcut into two parts; B and C each took one ---")
    w = World("bar")
    w.offcut(5.0)
    a, _ = sale(w, [M.line_cut_1d(4.0)])
    a_before = state(w, a)["items"]
    w.correct_1d(a, w.item(a), source_unused=True, source_fate="remeasure",
                 remeasure=[{"length": 2.0}, {"length": 2.5}])
    corr = last_op(w, a, "cut_correction")
    b, _ = sale(w, [M.line_cut_1d(1.8)])
    c, _ = sale(w, [M.line_cut_1d(2.3)])
    prev = operationsService.preview_undo(corr.op_id, w.db, w.fu)
    check("preview: both orders move", sorted(m["order_id"] for m in prev["moves"]), sorted([b.orderId, c.orderId]))
    undo(w, corr)
    check("A exactly as before the correction",
          {k: v for k, v in state(w, a)["items"].items()}, a_before)
    for o in (b, c):
        check(f"order {o.orderId} moved onto other material",
              [v["voided"]["reason"] for v in line_of(w, o).get("voided_sources") or []], ["source_reclaimed"])
    w.ok("U14")
    with_corr = material(state(w))
    w.close()
    w = World("bar")
    w.offcut(5.0)
    sale(w, [M.line_cut_1d(4.0)])
    sale(w, [M.line_cut_1d(1.8)])
    sale(w, [M.line_cut_1d(2.3)])
    check("U14: stock, pool and pieces == never corrected", with_corr, material(state(w)))
    w.close()


def main():
    for fn in (u1_bars, u2_glass, u3_reclaim_returned_source, u4_reclaim_prefers_restored_piece,
               u5_reclaim_replacement_leftover, u6_reclaim_glass_source, u7_reclaim_glass_corrected_leftover,
               u8_refusals, u9_given_back_or_deleted, u10_row_emptied_later, u11_lifo, u12_scope, u13_http, u14_two_holders):
        fn()
    print("\n" + "=" * 68)
    if failures:
        print(f"{len(failures)} FAILURE(S):")
        for f in failures:
            print(f"   - {f}")
        raise SystemExit(1)
    print("All cut-correction undo checks passed.")


if __name__ == "__main__":
    main()
