"""
Fewer wrong cut answers (Dec 2026), and what must hold around them:

  A/B  an edit of a line that was ALREADY cut re-cuts it from its own piece, not from another
       offcut on the rack (order 984) - bars and glass;
  C    a correction that opens a new bar books what the manager says is left of it;
  D    "Not cut" is refused once a correction has recorded the cut as made, and only then;
  E    the edit endpoint needs an answer for every cut the edit disturbs;
  F    the worksheet names the recorded source while provisional offcuts are off;
  G    the piece numbers worksheets print can be looked up;
  H    "Not cut" against the order's own cutting report needs that report confirmed wrong, and a
       line that only shares a sheet says where that sheet comes back.

Runs against emiratesco_edit_test only (it truncates tables):

    python test_cut_answers.py
"""
import copy
from datetime import timedelta

from fastapi import HTTPException
from sqlmodel import select, text

import test_order_edit_matrix as M
from core.audit import undo as undo_engine
from config import nairobi_now
from core.inventory import reversalPlan as rp
from core.inventory.sourceNotice import live_details
from core.ordering import operationsService, orderService
from entities.offcutLedger import OffcutPiece
from entities.opJournal import StockOperation
from entities.orders import Order
from entities.orderItems import OrderItem
from test_source_correction import CUT, NOT_CUT, World, refused

check = M.check
failures = M.failures


def sources(item, line=0):
    return item.details["lineItems"][line]["offcut_sources"]


def own_piece_used(w, src):
    """Was this cut taken from a piece an edit handed back as already cut?"""
    piece = w.db.get(OffcutPiece, src["source_piece_id"])
    return piece.origin == "restore_credit" or own_piece_used_parent(w, piece)


def own_piece_used_parent(w, piece):
    parent = w.db.get(OffcutPiece, piece.parent_piece_id) if piece.parent_piece_id else None
    return parent is not None and piece.origin == "cut_remainder" and parent.origin == "restore_credit"


def edit_many(w, order, reqs, answer):
    """Edit with several items; `answer` for every cut line the edit disturbs."""
    plan = orderService.get_reversal_plan(order.orderId, w.db, w.fu, incoming_items=copy.deepcopy(reqs))
    conf = {l["line_ref"]: answer for l in plan["lines"] if l.get("will_reverse", True)}
    M.edit(w.db, order, w.user, reqs, confirmations=conf)
    w.db.commit()
    w.db.expire_all()
    return w.db.exec(select(OrderItem).where(OrderItem.order_id == order.orderId).order_by(OrderItem.position)).all()


def as_cart(item, lines):
    """An item of a saved order as the cart sends it back: it names the item it came from."""
    req = M.req_from_item(item, lines=copy.deepcopy(lines))
    req.details["_sourceItemId"] = item.item_id
    return req


# ── A. Bars ──────────────────────────────────────────────────────────────────────
def a_bars():
    print("\n--- A1. Order 984: an already-cut 4.0 shortened to 2.0 comes out of the 4.0 ---")
    w = World("bar")
    w.offcut(4.5)
    o, i = w.sale([M.line_cut_1d(4.0)])
    w.offcut(3.0)   # closer to 2.0 than the 4.0 is: the best fit, and the wrong piece
    check("start", w.pool(), [(0.5, "available"), (3.0, "available")])
    [new] = edit_many(w, o, [as_cart(i, [M.line_cut_1d(2.0)])], CUT)
    [src] = sources(new)
    check("cut from its own 4.0", (src["offcut_length"], own_piece_used(w, src)), (4.0, True))
    check("the 3.0 stays on the rack, the 4.0 leaves 2.0", w.pool(),
          [(0.5, "available"), (2.0, "available"), (3.0, "available")])
    check("there is a cut to make", new.cutting_completed, False)
    w.ok("A1")
    op = w.db.exec(select(StockOperation).where(StockOperation.order_id == o.orderId, StockOperation.kind == "edit")).all()[-1]
    undo_engine.undo_operation(w.db, op.op_id, actor=w.fu, reason="test")
    w.db.commit()
    check("undoing the edit restores the rack", w.pool(), [(0.5, "available"), (3.0, "available")])
    w.ok("A1 undo")
    w.close()

    print("\n--- A2. Two cuts out of one own piece; a same-size stranger on the rack is left alone ---")
    w = World("bar")
    w.offcut(4.5)
    o, i = w.sale([M.line_cut_1d(4.0)])
    twin = w.offcut(2.0)
    [new] = edit_many(w, o, [as_cart(i, [M.line_cut_1d(2.0, qty=2)])], CUT)
    srcs = sources(new)
    check("4.0, then the 2.0 it left", [s["offcut_length"] for s in srcs], [4.0, 2.0])
    check("both from the piece in hand", [own_piece_used(w, s) for s in srcs], [True, True])
    [left] = w.db.exec(select(OffcutPiece).where(OffcutPiece.offcut_row_id == twin, OffcutPiece.state == "available")).all()
    check("the stranger is still there", (left.length, left.origin), (2.0, "manual_entry"))
    check("the second is not a finished piece: it still needs the first cut", new.cutting_completed, False)
    w.ok("A2")
    w.close()

    print("\n--- A3. Two edited items keep to their own pieces ---")
    w = World("bar")
    o = M.new_order(w.db, w.user)
    i1 = M.add_item(w.db, o, w.prod, w.var, [M.line_cut_1d(5.0)])
    i2 = M.add_item(w.db, o, w.prod, w.var, [M.line_cut_1d(3.2)])
    w.db.commit()
    n1, n2 = edit_many(w, o, [as_cart(i1, [M.line_cut_1d(3.0)]), as_cart(i2, [M.line_cut_1d(3.1)])], CUT)
    check("5.0 -> 3.0 from the 5.0, not the other item's 3.2", sources(n1)[0]["offcut_length"], 5.0)
    check("3.2 -> 3.1 from the 3.2", sources(n2)[0]["offcut_length"], 3.2)
    w.ok("A3")
    w.close()

    print("\n--- A4. Item removed and added again as a new one: the piece in hand is still used ---")
    w = World("bar")
    w.offcut(4.5)
    o, i = w.sale([M.line_cut_1d(4.0)])
    w.offcut(3.0)
    [new] = edit_many(w, o, [M.req_from_item(i, lines=[M.line_cut_1d(2.5)])], CUT)
    check("cut from the removed item's 4.0", sources(new)[0]["offcut_length"], 4.0)
    w.ok("A4")
    w.close()

    print("\n--- A5. What must not change: 'Not cut', a longer cut, an unchanged cut ---")
    w = World("bar")
    w.offcut(4.5)
    o, i = w.sale([M.line_cut_1d(4.0)])
    w.offcut(3.0)
    [new] = edit_many(w, o, [as_cart(i, [M.line_cut_1d(2.0)])], NOT_CUT)
    check("not cut: nothing in hand, best fit as before", sources(new)[0]["offcut_length"], 3.0)
    check("not cut: its 4.5 is whole again", (4.5, "available") in w.pool(), True)
    o, i = w.sale([M.line_cut_1d(1.0)])
    stock = w.stock()
    [new] = edit_many(w, o, [as_cart(i, [M.line_cut_1d(4.2)])], CUT)
    check("too short for the new size: from the rack", (sources(new)[0]["offcut_length"], w.stock()), (4.5, stock))
    w.ok("A5")
    w.close()
    w = World("bar")
    o, i = w.sale([M.line_cut_1d(4.0), M.line_cut_1d(1.0)], cut_done=True)
    [new] = edit_many(w, o, [as_cart(i, [M.line_cut_1d(4.0), M.line_cut_1d(0.8)])], CUT)
    check("the unchanged 4.0 keeps its own piece, the 1.0 is trimmed",
          [sources(new, n)[0]["offcut_length"] for n in (0, 1)], [4.0, 1.0])
    w.ok("A5 unchanged")
    w.close()


# ── B. Glass ─────────────────────────────────────────────────────────────────────
def b_glass():
    def size(src):
        return tuple(sorted((src["offcut_width"], src["offcut_height"]), reverse=True))

    print("\n--- B1. An already-cut 1000x800 made smaller comes out of itself ---")
    w = World("glass")
    o, i = w.sale([M.line_cut_2d(1000, 800)], cut_done=True)
    w.offcut(w=520.0, h=810.0)   # a snug fit for the new size
    stock = w.stock()
    [new] = edit_many(w, o, [as_cart(i, [M.line_cut_2d(500, 800)])], CUT)
    [src] = sources(new)
    check("cut from its own 1000x800", (size(src), own_piece_used(w, src)), ((1000.0, 800.0), True))
    check("the 520x810 stays on the rack", ((520, 810), "available") in w.pool(), True)
    check("no sheet drawn", w.stock(), stock)
    w.ok("B1")
    w.close()

    print("\n--- B2. One more of the same: the three already cut are kept, one is cut ---")
    w = World("glass")
    o, i = w.sale([M.line_cut_2d(1000, 800, qty=3)], cut_done=True)
    w.offcut(w=1000.0, h=800.0)   # the same size, on the rack
    [new] = edit_many(w, o, [as_cart(i, [M.line_cut_2d(1000, 800, qty=4)])], CUT)
    srcs = sources(new)
    check("three of its own, one from the rack", sorted(own_piece_used(w, s) for s in srcs), [False, True, True, True])
    check("nothing left over but the first sheet's offcuts", ((1000, 800), "available") in w.pool(), False)
    w.ok("B2")
    w.close()

    print("\n--- B3. One of two lines changed: the unchanged one keeps its own glass ---")
    w = World("glass")
    o, i = w.sale([M.line_cut_2d(1000, 800), M.line_cut_2d(500, 400)], cut_done=True)
    stock = w.stock()
    [new] = edit_many(w, o, [as_cart(i, [M.line_cut_2d(1000, 800), M.line_cut_2d(450, 400)])], CUT)
    check("1000x800 from the 1000x800", [size(s) for s in sources(new, 0)], [(1000.0, 800.0)])
    check("450x400 from the 500x400", [size(s) for s in sources(new, 1)], [(500.0, 400.0)])
    check("no sheet drawn", w.stock(), stock)
    w.ok("B3")
    w.close()


# ── C. What a new bar really left ────────────────────────────────────────────────
def c_new_bar():
    def corrected(answer, **opts):
        """A 4.0 from a 5.0 offcut that is missing, re-supplied from a new 6.0 bar (2.0 left)."""
        w = World("bar")
        w.offcut(5.0)
        o, i = w.sale([M.line_cut_1d(4.0)])
        opts = {"source_unused": True, "source_fate": "missing", "force_new_source": True, **opts}
        ok, detail = refused(lambda: w.correct_1d(o, i, new_bar_leftover=answer, **opts))
        if detail != "not refused":
            w.db.rollback()
        return w, o, detail

    for state, extra, pool, made in (("kept", {}, [(2.0, "available")], True),
                                     ("not_cut", {}, [(2.0, "available")], False),
                                     ("measured", {"length": 1.5}, [(1.5, "available")], True),
                                     ("measured", {"length": 0.3}, [(0.3, "scrap")], True),
                                     ("none", {}, [], True)):
        print(f"\n--- C1. New bar's leftover: {state} {extra or ''} ---")
        w, o, detail = corrected({"state": state, "planned": 2.0, **extra})
        [src] = sources(w.item(o))
        check("saved", detail, "not refused")
        check("one bar drawn, and only that leftover on the books", (w.stock(), w.pool()), (39, pool))
        check("the record says what is left", src["remainder_created"], pool[0][0] if pool else 0)
        check("recorded as cut", bool(src.get("cut_confirmed")), made)
        w.ok(f"C1 {state}")
        w.cancel(o, w.item(o), CUT if made else NOT_CUT)
        check("cancelling credits the cut piece, or the whole bar if it wasn't cut", (w.stock(), w.pool()),
              (39, sorted(pool + [(4.0, "available")], key=str)) if made else (40, []))
        w.ok(f"C1 {state} cancelled")
        w.close()

    print("\n--- C2. Refused: more than the bar can leave, no length, a replacement that changed ---")
    for answer, opts, needle in (({"state": "measured", "length": 2.5}, {}, "at most"),
                                 ({"state": "measured"}, {}, "Enter the length"),
                                 ({"state": "kept", "planned": 1.0}, {}, "has changed"),
                                 ({"state": "kept", "planned": 2.0}, {"source_fate": "available", "use_original": True,
                                                                      "force_new_source": False}, "has changed")):
        w, o, detail = corrected(answer, **opts)
        check(f"{answer}: refused", needle in detail, True)
        check("nothing moved", (w.stock(), w.pool()), (40, [(1.0, "available")]))
        w.close()

    print("\n--- C3. No answer sent (an older screen): booked as before ---")
    w, o, detail = corrected(None)
    check("booked from the arithmetic", (detail, w.pool()), ("not refused", [(2.0, "available")]))
    w.close()


# ── D. "Not cut" after a correction ──────────────────────────────────────────────
def d_not_cut():
    def world(correct, kind="bar"):
        w = World(kind)
        if kind == "bar":
            w.offcut(5.0)
            o, i = w.sale([M.line_cut_1d(4.0)])
            w.offcut(4.5)
        else:
            o, i = w.sale([M.line_cut_2d(1000, 800), M.line_cut_2d(500, 400)])
        correct(w, o, i)
        return w, o, w.item(o)

    def edit_allowed(w, o, item):
        new = [M.line_cut_1d(3.0)] if w.prod.unit == "ft" else [M.line_cut_2d(1000, 700), M.line_cut_2d(500, 400)]
        no, _ = refused(lambda: w.edit(o, item, new, NOT_CUT), "undo the correction")
        w.db.rollback()
        return not no

    row = lambda w, length: next(r["offcutId"] for r in rows(w) if r["length"] == length)  # noqa: E731

    def rows(w):
        from core.inventory.cutCorrection import profile_candidates
        return profile_candidates(w.db, w.prod, w.var, 0.1)["offcuts"]

    cases = [
        ("leftover measured again", "bar", lambda w, o, i: w.correct_1d(o, i, new_remainder_length=0.8), False),
        ("never used, the manager named the piece that was", "bar",
         lambda w, o, i: w.correct_1d(o, i, source_unused=True, forced_offcut_id=row(w, 4.5)), False),
        ("never used, the system chose another", "bar", lambda w, o, i: w.correct_1d(o, i, source_unused=True), True),
        ("missing, moved to another offcut", "bar",
         lambda w, o, i: w.correct_1d(o, i, source_unused=True, source_fate="missing", forced_offcut_id=row(w, 4.5)), True),
        ("moved to a new bar, already cut", "bar",
         lambda w, o, i: w.correct_1d(o, i, source_unused=True, source_fate="missing", force_new_source=True,
                                      new_bar_leftover={"state": "kept"}), False),
        ("moved to a new bar, not cut yet", "bar",
         lambda w, o, i: w.correct_1d(o, i, source_unused=True, source_fate="available", force_new_source=True,
                                      new_bar_leftover={"state": "not_cut"}), True),
        ("a piece the cutter missed on a sheet two lines share", "glass",
         lambda w, o, i: w.correct_2d(o, i, new_remainders=[{"width": r["width"], "height": r["height"]}
                                                            for r in sources(i)[0]["remainders_created"]],
                                      failed_cuts=[(0, 0)]), False),
    ]
    for name, kind, correct, allowed in cases:
        print(f"\n--- D1. {name}: 'Not cut' {'allowed' if allowed else 'refused'} ---")
        w, o, item = world(correct, kind)
        plan = orderService.get_reversal_plan(o.orderId, w.db, w.fu)
        check("the plan says so, for every line", {bool(l["not_cut_refused"]) for l in plan["lines"]}, {not allowed})
        w.db.rollback()
        w.close()
        w, o, item = world(correct, kind)
        check("the edit does what the plan says", edit_allowed(w, o, item), allowed)
        w.close()
        w, o, item = world(correct, kind)
        try:
            w.cancel(o, item, NOT_CUT)
            got = True
        except (ValueError, HTTPException):
            w.db.rollback()
            got = False
        check("and so does the cancel", got, allowed)
        w.ok("D1")
        w.close()

    print("\n--- D2. 'Already cut' still works, and undoing the correction allows 'Not cut' again ---")
    w, o, item = world(lambda w, o, i: w.correct_1d(o, i, new_remainder_length=0.8))
    op = w.db.exec(select(StockOperation).where(StockOperation.kind == "cut_correction")).all()[-1]
    undo_engine.undo_operation(w.db, op.op_id, actor=w.fu, reason="test")
    w.db.commit()
    w.edit(o, w.item(o), [M.line_cut_1d(3.0)], NOT_CUT)
    check("accepted after the undo", sources(w.item(o))[0]["length_used"], 3.0)
    w.ok("D2 undone")
    w.close()
    w, o, item = world(lambda w, o, i: w.correct_1d(o, i, new_remainder_length=0.8))
    w.edit(o, item, [M.line_cut_1d(3.0)], CUT)
    check("already cut: re-cut from its own 4.0", sources(w.item(o))[0]["offcut_length"], 4.0)
    w.ok("D2 already cut")
    w.close()


# ── E. The edit endpoint needs an answer ─────────────────────────────────────────
def e_http():
    from fastapi.testclient import TestClient

    import main as app_main
    from core.userManagement.authService import get_current_user
    from db.database import get_session

    print("\n--- E1. PUT /orders/{id}/edit ---")
    w = World("bar")
    o, i = w.sale([M.line_cut_1d(4.0)])
    app_main.app.dependency_overrides[get_current_user] = lambda: w.fu
    app_main.app.dependency_overrides[get_session] = lambda: w.db
    try:
        client = TestClient(app_main.app)

        def put(lines, confirmations=None):
            item = w.item(o)
            body = {"customerName": "Edit Matrix", "amountPaid": 0, "servedBy": str(w.user.userId), "VAT_status": False,
                    "discount": 0, "items": [M.req_from_item(item, lines=copy.deepcopy(lines)).model_dump(mode="json")],
                    "cutConfirmations": confirmations}
            return client.put(f"/orders/{o.orderId}/edit", json=body)

        r = put([M.line_cut_1d(3.0)])
        check("a cut line changed, no answer: 422 saying what to answer",
              (r.status_code, "Confirm whether the cutting has been done" in str(r.json().get("detail"))), (422, True))
        check("nothing moved", (w.stock(), w.pool()), (39, [(2.0, "available")]))
        r = put([M.line_cut_1d(3.0)], {f"{w.item(o).item_id}:0": {"physicalState": "not_cut"}})
        check("answered: saved", (r.status_code, w.pool()), (200, [(3.0, "available")]))
        r = put(w.item(o).details["lineItems"])
        check("no cut disturbed: no answer needed", r.status_code, 200)
        w.ok("E1")
        r = client.post(f"/orders/{o.orderId}/correct-profile-offcut/preview",
                        json={"item_id": w.item(o).item_id, "line_idx": 0, "event_idx": 0, "source_unused": True,
                              "source_fate": "missing", "force_new_source": True})
        left = r.json()["event"]["remainder_created"]
        r = client.put(f"/orders/{o.orderId}/correct-profile-offcut",
                       json={"item_id": w.item(o).item_id, "line_idx": 0, "event_idx": 0, "source_unused": True,
                             "source_fate": "missing", "force_new_source": True,
                             "new_bar_leftover": {"state": "none", "planned": left}})
        check("the leftover answer reaches the correction", (r.status_code, w.pool()), (200, []))
        r = client.post(f"/orders/{o.orderId}/reversal-plan", json={"items": []})
        check("the plan sent to the screen carries the refusal", bool(r.json()["lines"][0].get("not_cut_refused")), True)
    finally:
        app_main.app.dependency_overrides.clear()
        w.close()


# ── F. Worksheet sources, G. piece numbers ───────────────────────────────────────
def f_worksheet():
    print("\n--- F1. Sales confirmed in another order than they were cut ---")
    w = World("bar")
    o1, i1 = w.sale([M.line_cut_1d(2.0)])
    o2, i2 = w.sale([M.line_cut_1d(3.0)])          # from the 4.0 the first one left
    first = w.db.get(Order, o1.orderId)
    first.created_at = w.db.get(Order, o2.orderId).created_at + timedelta(minutes=5)  # paid for later
    w.db.add(first)
    w.db.commit()

    def shown(flag):
        w.db.exec(text("INSERT INTO system_settings (key, value) VALUES ('provisional_offcuts_enabled', :v) "
                       "ON CONFLICT (key) DO UPDATE SET value = :v").bindparams(v=flag))
        w.db.commit()
        w.db.expire_all()
        out = live_details(w.db, w.item(o2).details, w.db.get(Order, o2.orderId), w.item(o2).item_id)
        return out["lineItems"][0]["offcut_sources"][0]
    on, off = shown("true"), shown("false")
    check("switched on: worked out from the order of confirmation", (on.get("physical") or {}).get("kind"), "new_bar")
    check("switched off: the recorded source, untouched", ("physical" in off, off["offcut_length"]), (False, 4.0))
    check("switched off: 'depends on order' still shown", bool(off.get("pending_source_notice")), True)
    w.close()

    print("\n--- G1. The numbers on the worksheet can be looked up ---")
    from core.inventory.products import service as product_service
    w = World("bar")
    o, i = w.sale([M.line_cut_1d(4.0)])
    w.offcut(2.0)                                   # shares the 2.0 row with the leftover above
    pid = sources(i)[0]["remainder_piece_id"]
    w.fu.role = "ceo"
    [r] = [r for r in product_service.list_all_offcuts(w.db, w.fu) if r.length == 2.0]
    check("Offcut Management lists both pieces", (r.quantity, len(r.piece_ids), pid in r.piece_ids), (2, 2, True))
    from core.inventory.cutCorrection import profile_candidates
    [c] = profile_candidates(w.db, w.prod, w.var, 1.0)["offcuts"]
    check("the replacement list too, next to be used first", c["piece_ids"][0], pid)
    o2, i2 = w.sale([M.line_cut_1d(1.5)])
    check("and that is the one a sale takes", sources(i2)[0]["source_piece_id"], pid)
    w.close()


# ── H. The order's own cutting report ────────────────────────────────────────────
def h_own_report():
    today = nairobi_now()
    was_reported = f"was reported cut on {today.day} {today:%B}"

    def wrong(item_id):
        return {**NOT_CUT, "reportsWrong": [item_id]}

    def report(w, o):
        orderService.mark_cutting_complete_for_order(o.orderId, w.db, w.fu)
        return w.item(o)

    def queued(w, o):
        return o.orderId in [q["orderId"] for q in orderService.get_pending_cutting_orders(w.db, w.fu)]

    def last(w, kind):
        w.db.expire_all()   # what follows is a request of its own
        return w.db.exec(select(StockOperation).where(StockOperation.kind == kind).order_by(StockOperation.created_at.desc())).first()

    print("\n--- H1. Reported cut, then edited with 'Not cut' ---")
    w = World("bar")
    o, _ = w.sale([M.line_cut_1d(4.0)])
    i = report(w, o)
    before = (w.stock(), w.pool())
    for name, lines in (("edit", [M.line_cut_1d(3.0)]), ("cancel", None)):
        act = (lambda a: w.edit(o, i, lines, a)) if lines else (lambda a: w.cancel(o, i, a))
        check(f"{name}: refused, naming the day", refused(lambda: act(NOT_CUT), was_reported, "confirm that the report was wrong")[0], True)
        w.db.rollback()
        i = w.item(o)
        check(f"{name}: nothing moved, still reported", ((w.stock(), w.pool()), i.cutting_completed), (before, True))
    was = i.item_id
    w.edit(o, i, [M.line_cut_1d(3.0)], wrong(was))
    new = w.item(o)
    check("confirmed wrong: the bar came back whole and is cut again",
          (w.stock(), w.pool(), sources(new)[0]["source"]), (before[0], [(3.0, "available")], "full_bar"))
    check("...and it waits on the cutting queue", (new.cutting_completed, queued(w, o)), (False, True))
    op = last(w, "edit")
    check("the record says the report was set aside", op.summary["cut_confirmations"][0]["reports_wrong"], [str(was)])
    [line] = operationsService.correction_plan(op.op_id, w.db, w.fu)["lines"]
    check("the correction screen gets the report and that answer",
          (bool(line["reported_at"]), line["previous_answer"]["reportsWrong"]), (True, [str(was)]))
    w.db.rollback()
    undo_engine.undo_operation(w.db, op.op_id, actor=w.fu, reason="test")
    w.db.commit()
    check("undoing the edit puts the report back", (w.item(o).cutting_completed, (w.stock(), w.pool())), (True, before))
    w.ok("H1")
    w.cancel(o, w.item(o), wrong(was))
    check("the cancel takes it too: the whole bar is back", (w.stock(), w.pool()), (before[0] + 1, []))
    w.ok("H1 cancelled")
    w.close()

    print("\n--- H2. Correcting the answers asks the same ---")
    w = World("bar")
    o, _ = w.sale([M.line_cut_1d(4.0)])
    i = report(w, o)
    ref = f"{i.item_id}:0"
    w.edit(o, i, [M.line_cut_1d(3.0)], wrong(i.item_id))
    op = last(w, "edit")
    preview = operationsService.preview_correction(op.op_id, {ref: NOT_CUT}, w.db, w.fu)
    check("'Not cut' again needs the confirmation", (preview["undoable"], was_reported in preview["reasons"][0]), (False, True))
    w.db.rollback()
    undo_engine.correct_operation(w.db, op.op_id, actor=w.fu, reason="test", cut_confirmations={ref: CUT})
    w.db.commit()
    check("'Already cut': the 3.0 comes out of its own 4.0", (sources(w.item(o))[0]["offcut_length"], w.pool()),
          (4.0, [(1.0, "available"), (2.0, "available")]))
    w.ok("H2")
    w.close()

    print("\n--- H3. Only the item that was reported is asked about ---")
    w = World("bar")
    o, i1 = w.sale([M.line_cut_1d(4.0)])
    report(w, o)
    i2 = M.add_item(w.db, w.db.get(Order, o.orderId), w.prod, w.var, [M.line_cut_1d(5.0)])
    w.db.commit()
    reqs = [M.req_from_item(w.db.get(OrderItem, i1.item_id)), M.req_from_item(i2, lines=[M.line_cut_1d(5.5)])]
    check("the one never reported: no confirmation", len(edit_many(w, o, reqs, NOT_CUT)), 2)
    check("the other's report still stands", w.db.get(OrderItem, i1.item_id).cutting_completed, True)
    w.close()


def h_shared_sheet():
    def says(w, o):
        plan = orderService.get_reversal_plan(o.orderId, w.db, w.fu)
        w.db.rollback()
        by_owner = {l["returns"]["not_cut"][0].startswith("nothing separate"): l for l in plan["lines"]}
        return by_owner[True]["returns"]["not_cut"], by_owner[False]["returns"]["not_cut"]

    print("\n--- H4. Order 373: 300x200 packed on the offcut a 500x600 was cut from ---")
    w = World("glass")
    w.offcut(w=837, h=535)
    w.offcut(w=585, h=685)
    o, i = w.sale([M.line_cut_2d(300, 200), M.line_cut_2d(500, 600, 2)])
    sharer, owner = says(w, o)
    check("the 300x200 says where its offcut comes back",
          sharer, ["nothing separate. The 837x535mm offcut comes back whole, listed under the 2 x 500x600mm line"])
    check("and it is listed there", "the 837x535mm offcut it came from, whole" in owner, True)
    pool = w.pool()
    w.cancel(o, i, NOT_CUT)
    check("which is what happens", ([p for p in w.pool() if p not in pool], w.stock()),
          ([((585, 685), "available"), ((837, 535), "available")], 40))
    w.close()

    print("\n--- H5. The same on a new sheet, and once another order used its leftover ---")
    w = World("glass")
    a, i = w.sale([M.line_cut_2d(300, 200), M.line_cut_2d(1000, 800)])
    check("a new sheet", says(w, a)[0],
          ["nothing separate. The whole sheet goes back to stock, listed under the 1 x 1000x800mm line"])
    w.sale([M.line_cut_2d(700, 700)])
    sharer, owner = says(w, a)
    check("part of it used: only part comes back, listed with the other line",
          (sharer, "whole" in owner[0]), (["nothing separate. Its glass is part of what comes back, listed under the 1 x 1000x800mm line"], False))
    w.close()


def main():
    h_own_report()
    h_shared_sheet()
    a_bars()
    b_glass()
    c_new_bar()
    d_not_cut()
    e_http()
    f_worksheet()
    print("\n" + "=" * 68)
    if failures:
        print(f"{len(failures)} FAILED:")
        for f in failures:
            print(f"  - {f}")
        raise SystemExit(1)
    print("All cut-answer checks passed.")


if __name__ == "__main__":
    main()
