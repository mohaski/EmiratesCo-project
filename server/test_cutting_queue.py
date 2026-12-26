"""
The cutting queue (Dec 2026): reports that say something about each cut.

  A  what the queue lists: newest first, with what the screen needs;
  B  reporting some or all of an order's cuts, and who reported them, on the order's own history;
  C  taking old orders off without claiming they were cut: a later edit still asks;
  D  the endpoints, and who may use them;
  E  glass that left nothing over can still be corrected (the queue offers it on every cut).

Runs against emiratesco_edit_test only (it truncates tables):

    python test_cutting_queue.py
"""
from datetime import timedelta

from sqlmodel import select

import test_order_edit_matrix as M
from config import nairobi_now
from core.inventory import reversalPlan as rp
from core.ordering import operationsService, orderService
from entities.opJournal import StockOperation
from entities.orderItems import OrderItem
from entities.orders import Order
from test_source_correction import World, refused

check = M.check
failures = M.failures


def aged(w, order, days):
    order.created_at = nairobi_now() - timedelta(days=days)
    w.db.add(order)
    w.db.commit()
    return order


def queue(w, **kw):
    w.db.expire_all()
    return orderService.get_pending_cutting_orders(w.db, w.fu, **kw)


def flags(w, item):
    w.db.expire_all()
    i = w.db.get(OrderItem, item.item_id)
    return i.cutting_completed, i.cutting_completed_at is not None


def state(w, item):
    return rp.default_physical_state(w.db.get(OrderItem, item.item_id))


def two_item_order(w):
    order = M.new_order(w.db, w.user)
    a = M.add_item(w.db, order, w.prod, w.var, [M.line_cut_1d(2.0)])
    b = M.add_item(w.db, order, w.prod, w.var, [M.line_cut_1d(3.0)])
    w.db.commit()
    return order, a, b


def a_list():
    print("\n--- A. What the queue lists ---")
    w = World("bar")
    o1, _ = w.sale([M.line_cut_1d(4.0)])
    o2, _ = w.sale([M.line_cut_1d(1.0)])
    o3, i3 = w.sale([M.line_cut_1d(2.0)])
    full, _ = w.sale([M.line_full()])
    gone, _ = w.sale([M.line_cut_1d(1.0)])
    aged(w, o1, 10)
    aged(w, o2, 6.9)
    gone.status = "cancelled"
    w.db.add(gone)
    w.db.commit()
    rows = queue(w)
    check("newest first; no whole-bar order, no cancelled order", [r["orderId"] for r in rows],
          [o3.orderId, o2.orderId, o1.orderId])
    check("only orders past the cancel window are old", [r["old"] for r in rows], [False, False, True])
    check("the limit drops the oldest, never today's", [r["orderId"] for r in queue(w, limit=1)], [o3.orderId])
    item = rows[0]["items"][0]
    check("an item carries what a correction needs", (item["itemId"], item["productId"], item["variantId"]),
          (i3.item_id, w.prod.productId, w.var.variantId))
    check("the tab's number matches the list", orderService.count_pending_cutting_orders(w.db, w.fu), {"recent": 2, "old": 1})
    order, a, b = two_item_order(w)
    check("an order with two items to cut is one row and counts once",
          ([i["itemId"] for i in queue(w)[0]["items"]], orderService.count_pending_cutting_orders(w.db, w.fu)["recent"]),
          ([a.item_id, b.item_id], 3))
    w.close()


def b_report():
    print("\n--- B. Reporting cuts ---")
    w = World("bar")
    order, a, b = two_item_order(w)
    other, oi = w.sale([M.line_cut_1d(1.0)])
    r = orderService.mark_cutting_complete_for_orders_batch([order.orderId, other.orderId], w.db, w.fu,
                                                            item_ids=[a.item_id, oi.item_id])
    check("only the ticked items are reported", sorted(r["updated_items"]), sorted([a.item_id, oi.item_id]))
    check("the half-cut order stays, with what is left of it",
          [(q["orderId"], [i["itemId"] for i in q["items"]]) for q in queue(w)], [(order.orderId, [b.item_id])])
    check("cut, and asked about as such", (flags(w, a), state(w, a)), ((True, True), "already_cut"))
    check("not reported: still to be cut", (flags(w, b), state(w, b)), ((False, False), "not_cut"))

    for o in (order, other):
        ops = [c for c in operationsService.list_order_operations(o.orderId, w.db, w.fu) if c["kind"] == "cutting_report"]
        check(f"order {o.orderId}'s own history says who reported it", [(c["actor_name"], c["notes"]) for c in ops],
              [(w.fu.username, None)])
    n = len(w.db.exec(select(StockOperation).where(StockOperation.kind == "cutting_report")).all())
    r = orderService.mark_cutting_complete_batch([a.item_id, 999999], w.db, w.fu)
    check("reported again, or an unknown item: nothing recorded",
          (r["updated"], len(w.db.exec(select(StockOperation).where(StockOperation.kind == "cutting_report")).all())), ([], n))
    r = orderService.mark_cutting_complete_batch([b.item_id], w.db, w.fu)
    check("the order page's button reports one item", (r["updated"], queue(w)), ([b.item_id], []))
    w.ok("B")
    w.close()


def c_clear():
    print("\n--- C. Old orders nobody can confirm ---")
    w = World("bar")
    old, oi = w.sale([M.line_cut_1d(4.0)])
    aged(w, old, 20)
    new, ni = w.sale([M.line_cut_1d(1.0)])
    before = (w.stock(), w.pool())
    r = orderService.clear_old_cutting_items([oi.item_id, ni.item_id], w.db, w.fu)
    check("only the old order leaves the queue", (r["updated"], [q["orderId"] for q in queue(w)]),
          ([oi.item_id], [new.orderId]))
    check("it is not recorded as cut", (flags(w, oi), state(w, oi)), ((True, False), "unknown"))
    [op] = [c for c in operationsService.list_order_operations(old.orderId, w.db, w.fu) if c["kind"] == "cutting_report"]
    check("and its history says so", op["notes"], orderService.CLEARED_UNCONFIRMED)
    check("no stock moved", (w.stock(), w.pool()), before)
    plan = orderService.get_reversal_plan(old.orderId, w.db, w.fu)
    check("a later edit or cancel must ask", plan["lines"][0]["requires_explicit_answer"], True)
    msg = refused(lambda: w.edit(old, w.item(old), [M.line_cut_1d(3.0)]))
    check("and is refused without an answer", "Confirm whether the cutting has been done" in str(msg), True)
    w.db.rollback()
    w.ok("C")

    # A leftover of a cleared order no longer warns the next cutter that its cut is pending.
    held, hi = w.sale([M.line_cut_1d(4.0)])
    user, ui = w.sale([M.line_cut_1d(2.0)])
    src = w.item(user).details["lineItems"][0]["offcut_sources"][0]
    check("(a cut from an unreported leftover carries the warning)", bool(src.get("pending_source_notice")), True)
    aged(w, held, 20)
    orderService.clear_old_cutting_items([hi.item_id], w.db, w.fu)
    [row] = [q for q in queue(w) if q["orderId"] == user.orderId]
    check("cleared: the warning goes", row["items"][0]["details"]["lineItems"][0]["offcut_sources"][0].get("pending_source_notice"), None)
    w.close()


def d_http():
    from fastapi.testclient import TestClient

    import main as app_main
    from core.userManagement.authService import get_current_user
    from db.database import get_session

    print("\n--- D. Endpoints ---")
    w = World("bar")
    order, a, b = two_item_order(w)
    old, oi = w.sale([M.line_cut_1d(1.0)])
    aged(w, old, 9)
    who = {"role": "manager"}

    class As:
        def __getattr__(self, name):
            return who["role"] if name == "role" else getattr(w.fu, name)

    app_main.app.dependency_overrides[get_current_user] = lambda: As()
    app_main.app.dependency_overrides[get_session] = lambda: w.db
    try:
        client = TestClient(app_main.app)
        r = client.get("/orders/cutting-queue")
        check("the queue", (r.status_code, [(q["orderId"], q["old"], bool(q["createdAt"])) for q in r.json()]),
              (200, [(order.orderId, False, True), (old.orderId, True, True)]))
        check("its count", client.get("/orders/cutting-queue/count").json(), {"recent": 1, "old": 1})
        r = client.put("/orders/cutting-queue/mark-orders-done", json={"order_ids": [order.orderId], "item_ids": [a.item_id]})
        check("part of an order", (r.status_code, r.json()["updated_items"]), (200, [a.item_id]))
        for role in ("cashier", "ceo"):
            who["role"] = role
            check(f"a {role} can't clear old orders",
                  client.put("/orders/cutting-queue/clear-old", json={"item_ids": [oi.item_id]}).status_code, 403)
        check("a ceo has no queue count either", client.get("/orders/cutting-queue/count").status_code, 403)
        who["role"] = "manager"
        r = client.put("/orders/cutting-queue/clear-old", json={"item_ids": [oi.item_id, b.item_id]})
        check("a manager can, for old orders only", (r.status_code, r.json()["updated"]), (200, [oi.item_id]))
        r = client.put(f"/orders/{order.orderId}/mark-cutting-done")
        check("a manager can report a whole order from its page", (r.status_code, r.json()["updated"]), (200, [b.item_id]))
        check("queue empty", client.get("/orders/cutting-queue/count").json(), {"recent": 0, "old": 0})
    finally:
        app_main.app.dependency_overrides.clear()
    w.close()


def e_glass_no_leftover():
    print("\n--- E. Glass that left nothing over ---")
    w = World("glass")
    w.offcut(w=600, h=500)
    o, i = w.sale([M.line_cut_2d(600, 500)])
    src = w.item(o).details["lineItems"][0]["offcut_sources"][0]
    check("(the cut used the offcut up)", (src["source"], src["remainders_created"], w.pool()), ("offcut", [], []))
    sheets = w.stock()
    w.correct_2d(o, i, source_unused=True, source_fate="available", force_new_source=True)
    w.db.commit()
    new = w.item(o).details["lineItems"][0]["offcut_sources"][-1]
    check("a new sheet was used instead: it is drawn, the offcut is back",
          (new["source"], w.stock(), ((500, 600), "available") in [(tuple(sorted(s)), st) for s, st in w.pool()]),
          ("sheet", sheets - 1, True))
    w.ok("E")
    w.close()


def main():
    a_list()
    b_report()
    c_clear()
    d_http()
    e_glass_no_leftover()
    print("\n" + "=" * 68)
    if failures:
        print(f"{len(failures)} FAILED:")
        for f in failures:
            print(f"  - {f}")
        raise SystemExit(1)
    print("All cutting-queue checks passed.")


if __name__ == "__main__":
    main()
