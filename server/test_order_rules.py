"""Order rules that no other suite watched, through the real HTTP routes.

  R1 a cancelled order stays cancelled - its stock has already gone back
  R2 VAT on an edited order
  R3 an edit charges what was agreed for untouched lines, today's price for changed ones
  R4 who may edit and cancel, and no payment on a cancelled order

    python test_order_rules.py       (emiratesco_edit_test only: it resets the QA seed)
"""
import threading
import time

from _http_testkit import (ME, PIN, Session, books, call, check, engine, find, finish, start_books, stock, text)

WIDGET, WV = find("QA Widget")   # KSH 100, 500 in stock
HINGE, HV = find("QA Hinge")     # KSH 50, 100 in stock
with Session(engine) as db:
    db.exec(text('UPDATE products SET stock_quantity = 100 WHERE "productId" = :p').bindparams(p=HINGE))  # the seed leaves the total at 0
    db.commit()
CUSTOMER = next(c for c in call("manager", "GET", "/users/customers")[1] if c["name"] == "QA Customer")
CUST = CUSTOMER.get("customerId") or CUSTOMER["id"]
start_books()


def item(pid, vid, qty, price):
    return {"productId": pid, "variantId": vid, "quantity": qty, "unitPrice": price, "unitType": "pcs",
            "details": {"quantity": qty}, "totalPrice": qty * price}


def widgets(qty):
    return item(WIDGET, WV, qty, 100)


def hinges(qty):
    return item(HINGE, HV, qty, 50)


def sell(*items, paid=0, vat=False, discount=0, role="cashier"):
    status, r = call(role, "POST", "/orders/", {
        "customerId": CUST, "servedBy": ME[role], "amountPaid": paid, "VAT_status": vat, "discount": discount,
        "status": "confirmed", "paymentMethod": "cash", "items": list(items)})
    assert status == 200, r
    return r["orderId"]


def edit(oid, *items, paid=0, vat=False, discount=0, role="manager"):
    return call(role, "PUT", f"/orders/{oid}/edit", {
        "customerId": CUST, "servedBy": ME[role], "amountPaid": paid, "VAT_status": vat, "discount": discount,
        "paymentMethod": "cash", "items": list(items)})


def order(oid):
    return call("manager", "GET", f"/orders/{oid}")[1]


def money(oid):
    """(goods less discount, VAT, total, paid, still owed) as stored. The VAT itself isn't
    kept: it is whatever the total has on top of the goods."""
    with Session(engine) as db:
        r = db.exec(text('SELECT subtotal, total - subtotal, total, "amountPayed", balance '
                         'FROM orders WHERE "orderId" = :o').bindparams(o=oid)).one()
    return tuple(float(x or 0) for x in r)


def lines(oid):
    with Session(engine) as db:
        return [float(r[0]) for r in db.exec(text(
            'SELECT total_price FROM orderitems WHERE order_id = :o ORDER BY position, item_id').bindparams(o=oid)).all()]


def paid_in(oid):
    """Every payment row of the order (a refund is negative)."""
    return [p["amount"] for p in call("manager", "GET", f"/financials/payments/order/{oid}")[1]]


def cancel(oid, role="manager", pin=PIN):
    return call(role, "PUT", f"/orders/{oid}/cancel", {"pin": pin, "refundMethod": "cash"})[0]


def set_status(oid, new, role="cashier"):
    return call(role, "PUT", f"/orders/{oid}/workflow-status", new_status=new)[0]


def set_price(vid, price):
    status, r = call("ceo", "PUT", f"/products/variants/{vid}", {"price": price})
    assert status == 200, r


print("\nR1. A cancelled order stays cancelled")
oid = sell(widgets(5))
check("5 are sold", stock(WIDGET, WV), (495, 495))
check("a live order still moves on: ready", (set_status(oid, "ready"), order(oid)["status"]), (200, "ready"))
check("  and back to confirmed", (set_status(oid, "confirmed"), order(oid)["status"]), (200, "confirmed"))
check("it is cancelled and the 5 come back", (cancel(oid), stock(WIDGET, WV)), (200, (500, 500)))
for role in ("cashier", "manager", "ceo", "admin"):
    for new in ("confirmed", "completed"):
        check(f"a {role} can't set it to {new}", (set_status(oid, new, role), order(oid)["status"]), (400, "cancelled"))
check("cancelling it again gives nothing back twice", (cancel(oid), stock(WIDGET, WV)), (200, (500, 500)))
check("an unknown order is still a 404", set_status(999999, "ready"), 404)
oid = sell(widgets(5))
answer = []
late = threading.Thread(target=lambda: answer.append(set_status(oid, "ready")))
with Session(engine) as db:   # a cancel that has not finished saving yet
    db.exec(text("UPDATE orders SET status = 'cancelled' WHERE \"orderId\" = :o").bindparams(o=oid))
    late.start()
    time.sleep(0.5)
    db.commit()
late.join()
check("a status change made while the cancel is still saving waits, then is refused", (answer, order(oid)["status"]), ([400], "cancelled"))
with Session(engine) as db:
    db.exec(text("UPDATE orders SET status = 'confirmed' WHERE \"orderId\" = :o").bindparams(o=oid))
    db.commit()
check("  (put back and really cancelled: all the stock is there)", (cancel(oid), stock(WIDGET, WV)), (200, (500, 500)))
books("R1")

print("\nR2. VAT on an edited order")
oid = sell(widgets(5), vat=True, discount=50)
check("sold: 500 - 50 discount + 72 VAT = 522", money(oid)[:3], (450, 72, 522))
check("two more: 700 - 50 + 104 VAT = 754", (edit(oid, widgets(7), vat=True, discount=50)[0], money(oid)[:3]), (200, (650, 104, 754)))
check("  all of it is owed", money(oid)[3:], (0, 754))
check("  the 2 extra left stock", stock(WIDGET, WV), (493, 493))
check("only the discount changes: 700 + 112 VAT = 812", (edit(oid, widgets(7), vat=True)[0], money(oid)[:3]), (200, (700, 112, 812)))
check("VAT taken off: 700", (edit(oid, widgets(7))[0], money(oid)[:3]), (200, (700, 0, 700)))
check("VAT put back on: 812", (edit(oid, widgets(7), vat=True)[0], money(oid)[:3]), (200, (700, 112, 812)))
oid = sell(widgets(5), vat=True, paid=580)
check("paid in full with VAT: 580", (money(oid), order(oid)["paymentStatus"]), ((500, 80, 580, 580, 0), "Paid"))
status, r = edit(oid, widgets(6), vat=True, paid=116)
check("one more, paid with its VAT: 116 on top", (status, money(oid), paid_in(oid)), (200, (600, 96, 696, 696, 0), [580, 116]))
check("one more without collecting it: 116 owed", (edit(oid, widgets(7), vat=True)[0], money(oid)), (200, (700, 112, 812, 696, 116)))
check("back to 5: 116 refunded, 580 kept", (edit(oid, widgets(5), vat=True, paid=-116)[0], money(oid)), (200, (500, 80, 580, 580, 0)))
odd = sell(widgets(1), vat=True)
check("a price that doesn't divide evenly: 150 + 24 VAT", (edit(odd, widgets(1), hinges(1), vat=True)[0], money(odd)[:3]), (200, (150, 24, 174)))
books("R2")

print("\nR3. An edit after the price list changed")
oid = sell(widgets(2), hinges(4))
check("sold at 100 and 50: 200 + 200", (lines(oid), money(oid)[2]), ([200, 200], 400))
set_price(WV, 130)
set_price(HV, 70)
check("one more hinge: widgets stay at 200, hinges are 5 x 70 today",
      (edit(oid, widgets(2), hinges(5))[0], lines(oid), money(oid)[2]), (200, [200, 350], 550))
check("saved again with nothing changed: the same 550", (edit(oid, widgets(2), hinges(5))[0], lines(oid), money(oid)[2]), (200, [200, 350], 550))
check("one more widget: 3 x 130 today, hinges stay", (edit(oid, widgets(3), hinges(5))[0], lines(oid), money(oid)[2]), (200, [390, 350], 740))
check("with VAT: 740 + 119", (edit(oid, widgets(3), hinges(5), vat=True)[0], money(oid)[:3]), (200, (740, 119, 859)))
check("the hinges are dropped: 390 + 63 VAT", (edit(oid, widgets(3), vat=True)[0], lines(oid), money(oid)[2]), (200, [390], 453))
check("  and they are back in stock (one is on the order above)", stock(HINGE, HV), (99, 99))
set_price(WV, 100)
set_price(HV, 50)
books("R3")

print("\nR4. Who may edit and cancel; no payment on a cancelled order")
oid = sell(widgets(3))
before = (money(oid), lines(oid), stock(WIDGET, WV))
check("a cashier can't edit an order", edit(oid, widgets(1), role="cashier")[0], 403)
check("a cashier can't cancel one", cancel(oid, role="cashier"), 403)
check("  nothing changed", (money(oid), lines(oid), stock(WIDGET, WV)), before)
for role in ("manager", "ceo", "admin"):
    check(f"a {role} can edit it", edit(oid, widgets(3), role=role)[0], 200)


def pay(oid, amount, role="cashier"):
    return call(role, "POST", "/financials/payments", {"orderId": oid, "amount": amount, "paymentMethod": "cash"})[0]


check("a cashier collects 100 of the 300", (pay(oid, 100), money(oid)[3:]), (200, (100, 200)))
check("it is cancelled: the 100 goes back, nothing is owed", (cancel(oid), money(oid)[3:], paid_in(oid)), (200, (0, 0), [100, -100]))
for role in ("cashier", "manager", "ceo"):
    check(f"a {role} can't take a payment on it", pay(oid, 50, role), 400)
check("  no money was recorded", (money(oid)[3:], paid_in(oid)), ((0, 0), [100, -100]))
check("it can't be edited back to life either", (edit(oid, widgets(3))[0], order(oid)["status"]), (400, "cancelled"))
for days, want in ((6, 200), (8, 400)):
    old = sell(widgets(1))
    with Session(engine) as db:
        db.exec(text('UPDATE orders SET created_at = created_at - make_interval(days => :d) WHERE "orderId" = :o').bindparams(d=days, o=old))
        db.commit()
    had = stock(WIDGET, WV)[0]
    check(f"an order {days} days old {'can' if want == 200 else 'can no longer'} be cancelled",
          (cancel(old), stock(WIDGET, WV)[0] - had), (want, 1 if want == 200 else 0))
books("R4")

finish()
