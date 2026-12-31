"""Stock coming IN: a delivery entered in Stock Control, the CEO correcting it, and offcuts.

Every number is worked out by hand here, and both stored figures (the variant's stock and the
product total) are checked - the integrity check alone can't notice a wrong quantity.

  D1 boxes are counted in pieces; loose pieces one by one
  D2 a delivery lands whole or not at all
  D3 what is refused, and who may receive
  D4 correcting a line moves stock by the difference only - also after some was sold
  D5 bar offcuts: rack and ledger, corrected and deleted
  D6 glass offcuts
  D7 an offcut already used can't be corrected or deleted
  D8 the manual stock change in Product Management

    python test_deliveries.py       (emiratesco_edit_test only: it resets the QA seed)
"""
from _http_testkit import (ME, Session, books, call, check, engine, find, finish, offcuts, pieces, start_books, stock)
from entities.products import Product
from entities.variants import Variant

with Session(engine) as db:
    widget = db.get(Product, find("QA Widget")[0])
    # Sold loose, delivered in boxes: 12 screws a box and 30 screws a box.
    screws = Product(name="QA Screws", category_id=widget.category_id, stock_quantity=90, has_variants=True, unit="pcs",
                     sub_category="general", applicable_attributes=["Pack"])
    db.add(screws)
    db.flush()
    box12 = Variant(product_id=screws.productId, name="12pcs", attributes={"Pack": "12pcs"}, stock_quantity=60, price=5.0, unit_quantity=12)
    box30 = Variant(product_id=screws.productId, name="30pcs", attributes={"Pack": "30pcs"}, stock_quantity=30, price=4.0, unit_quantity=30)
    glass = Product(name="QA Rack Glass", category_id=widget.category_id, stock_quantity=10, has_variants=True, unit="sqft",
                    sub_category="general", track_offcuts=True, has_dimensions=True, applicable_attributes=["Thickness"])
    db.add_all([box12, box30, glass])
    db.flush()
    pane = Variant(product_id=glass.productId, name="5mm", attributes={"Thickness": "5mm"}, stock_quantity=10, price=4000.0,
                   price_unit=100.0, length=2440.0, width=1830.0)
    db.add(pane)
    bar = db.get(Product, find("QA Tracked Bar")[0])
    bar.stock_quantity = 40   # the seed leaves the total at 0
    db.add(bar)
    db.commit()
    SCREWS, V12, V30, GLASS, PANE = screws.productId, box12.variantId, box30.variantId, glass.productId, pane.variantId
BAR, BARV = find("QA Tracked Bar")
WIDGET, WV = find("QA Widget")
start_books()


def line(vid, qty, factor=1, unit=None, pid=None):
    return {"product_id": pid or SCREWS, "variant_id": vid, "entered_quantity": qty, "entered_unit": unit, "conversion_factor": factor}


def receive(*stock_lines, offcut_lines=(), role="manager"):
    return call(role, "POST", "/stock-sessions/", {"stock_lines": list(stock_lines), "offcut_lines": list(offcut_lines)})


def correct(session, item, role="ceo", **change):
    return call(role, "PATCH", f"/stock-sessions/{session['id']}/items/{item['id']}", change)


print("\nD1. Boxes are counted in pieces")
status, s = receive(line(V12, 2, factor=12, unit="12pcs"))
check("2 boxes of 12 are received", status, 200)
check("  the screws go from 60 to 84, the product from 90 to 114", stock(SCREWS, V12), (84, 114))
check("  the other pack size is untouched", stock(SCREWS, V30)[0], 30)
it = s["items"][0]
check("  the record says 2 entered, 24 added, 60 -> 84",
      (it["entered_quantity"], it["quantity_change"], it["stock_before"], it["stock_after"]), (2, 24, 60, 84))
receive(line(V12, 5, unit="pcs"))
check("5 loose pieces add 5", stock(SCREWS, V12), (89, 119))
status, s = receive(line(V12, 1, factor=12), line(V30, 2, factor=30), line(V12, 1, unit="pcs"))
check("three lines in one delivery", (status, stock(SCREWS, V12), stock(SCREWS, V30)), (200, (102, 192), (90, 192)))
check("the saved delivery reads back with its three lines",
      [i["quantity_change"] for i in call("ceo", "GET", f"/stock-sessions/{s['id']}")[1]["items"]], [12, 60, 1])
books("D1")

print("\nD2. All of a delivery lands, or none of it")
before = (stock(SCREWS, V12), stock(SCREWS, V30), len(call("ceo", "GET", "/stock-sessions/")[1]))
status, _ = receive(line(V12, 1, factor=12), line(999999, 1))
check("a line for an item that doesn't exist refuses the whole delivery", status, 404)
check("  the good line was not added, and no delivery was saved",
      (stock(SCREWS, V12), stock(SCREWS, V30), len(call("ceo", "GET", "/stock-sessions/")[1])), before)

print("\nD3. What is refused, and who may receive")
for label, args, want in (
        ("zero units", dict(qty=0), 400),
        ("a negative quantity", dict(qty=-3), 400),
        ("a zero pack size", dict(qty=1, factor=0), 400)):
    check(f"{label} is refused", receive(line(V12, **args))[0], want)
check("a variant of another product is refused", receive(line(WV, 1))[0], 404)
check("an item with pack sizes needs one named", receive(line(None, 1))[0], 400)
check("an empty delivery is refused", receive()[0], 400)
check("nothing moved", (stock(SCREWS, V12), stock(SCREWS, V30)), before[:2])
off = {"product_id": BAR, "variant_id": BARV, "length": 4, "quantity": 1}
check("a cashier may receive stock", receive(line(V12, 1, unit="pcs"), role="cashier")[0], 200)
check("  and it counts", stock(SCREWS, V12), (103, 193))
check("a cashier may not add offcuts", receive(line(V12, 1), offcut_lines=[off], role="cashier")[0], 403)
check("  and the rest of that delivery is not added either", (stock(SCREWS, V12), offcuts(BAR)), ((103, 193), []))
check("offcuts of an item that keeps none are refused", receive(offcut_lines=[{**off, "product_id": WIDGET, "variant_id": WV}])[0], 400)

print("\nD4. Correcting a delivery moves the difference only")
status, s = receive(line(V12, 2, factor=12))
it = s["items"][0]
check("received 2 boxes", stock(SCREWS, V12), (127, 217))
check("a manager can't correct it", (correct(s, it, role="manager", entered_quantity=1)[0], stock(SCREWS, V12)), (403, (127, 217)))
status, fixed = correct(s, it, entered_quantity=1)
check("it was 1 box: 12 come off", (status, stock(SCREWS, V12)), (200, (115, 205)))
check("  the record now says 1 entered, 12 added, 103 -> 115, by the CEO",
      (fixed["entered_quantity"], fixed["quantity_change"], fixed["stock_before"], fixed["stock_after"], fixed["edited_by"]),
      (1, 12, 103, 115, "qa_ceo"))
correct(s, it, entered_quantity=3)
check("no, it was 3: 24 go on", stock(SCREWS, V12), (139, 229))
correct(s, it, entered_quantity=3)
check("saving the same number again changes nothing", stock(SCREWS, V12), (139, 229))
status, _ = call("cashier", "POST", "/orders/", {
    "customerName": "Walk-in", "servedBy": ME["cashier"], "amountPaid": 650,
    "items": [{"productId": SCREWS, "variantId": V12, "quantity": 130, "unitType": "pcs", "unitPrice": 5, "details": {"quantity": 130}}]})
check("130 of them are sold", (status, stock(SCREWS, V12)), (200, (9, 99)))
check("the delivery can't be corrected below what was sold", correct(s, it, entered_quantity=0)[0], 400)
check("  nothing changed", stock(SCREWS, V12), (9, 99))
check("a negative correction is refused", (correct(s, it, entered_quantity=-1)[0], stock(SCREWS, V12)), (400, (9, 99)))
status, s = receive(line(V30, 1, factor=30))
correct(s, s["items"][0], entered_quantity=0)
check("a line that never arrived is corrected to 0", stock(SCREWS, V30), (90, 99))
books("D4")

print("\nD5. Bar offcuts")
bars = stock(BAR, BARV)
status, s = receive(offcut_lines=[{"product_id": BAR, "variant_id": BARV, "length": 4, "quantity": 3}])
it = s["items"][0]
check("3 pieces of 4 ft are on the rack", (status, offcuts(BAR), pieces(BAR)), (200, [(4.0, 3)], [4.0, 4.0, 4.0]))
check("  full bars are untouched", stock(BAR, BARV), bars)
status, _ = correct(s, it, length=5, quantity=1)
check("it was one piece of 5 ft: the rack says so", (status, offcuts(BAR)), (200, [(5.0, 1)]))
check("  and so does the ledger", pieces(BAR), [5.0])
books("D5 corrected down")
correct(s, it, quantity=2)
check("no, two of them", (offcuts(BAR), pieces(BAR)), ([(5.0, 2)], [5.0, 5.0]))
check("a length of 0 is refused", (correct(s, it, length=0)[0], offcuts(BAR), pieces(BAR)), (400, [(5.0, 2)], [5.0, 5.0]))
books("D5 corrected up")
other = receive(offcut_lines=[{"product_id": BAR, "variant_id": BARV, "length": 5, "quantity": 1}])[1]
check("a manager can't delete one", call("manager", "DELETE", f"/stock-sessions/{s['id']}/items/{it['id']}")[0], 403)
check("the CEO deletes the line", call("ceo", "DELETE", f"/stock-sessions/{s['id']}/items/{it['id']}")[0], 200)
check("  the same-size piece from another delivery stays", (offcuts(BAR), pieces(BAR)), ([(5.0, 1)], [5.0]))
check("  deleting it twice is refused", call("ceo", "DELETE", f"/stock-sessions/{s['id']}/items/{it['id']}")[0], 400)
books("D5 deleted")

print("\nD6. Glass offcuts")
status, s = receive(offcut_lines=[{"product_id": GLASS, "variant_id": PANE, "width": 600, "height": 900, "quantity": 2}])
check("2 pieces of 600x900", (status, offcuts(GLASS), pieces(GLASS)), (200, [((600, 900), 2)], [(600, 900)] * 2))
status, _ = correct(s, s["items"][0], width=650, height=900, quantity=1)
check("it was one of 650x900", (status, offcuts(GLASS), pieces(GLASS)), (200, [((650, 900), 1)], [(650, 900)]))
check("full sheets are untouched", stock(GLASS, PANE), (10, 10))
check("glass without a height is refused", receive(offcut_lines=[{"product_id": GLASS, "variant_id": PANE, "width": 600, "quantity": 1}])[0], 400)
books("D6")

print("\nD7. An offcut already used")
status, _ = call("cashier", "POST", "/orders/", {
    "customerName": "Walk-in", "servedBy": ME["cashier"], "amountPaid": 300,
    "items": [{"productId": BAR, "variantId": BARV, "quantity": 1, "unitType": "ft", "unitPrice": 300,
               "details": {"quantity": 1, "lineItems": [{"type": "profile-cut", "label": "Custom Cut (3ft)", "qty": 1, "rate": 100, "total": 300,
                                                         "meta": {"length": 3, "unit": "ft"}}]}}]})
check("3 ft are cut from the 5 ft piece", (status, offcuts(BAR), stock(BAR, BARV)), (200, [(2.0, 1)], bars))
used = other["items"][0]
check("the delivery's line can no longer be corrected", correct(other, used, length=6)[0], 400)
check("  or deleted", call("ceo", "DELETE", f"/stock-sessions/{other['id']}/items/{used['id']}")[0], 400)
check("  the leftover is untouched", (offcuts(BAR), pieces(BAR)), ([(2.0, 1)], [2.0]))
books("D7")

print("\nD8. A manual stock change")


def change(by, role="ceo"):
    return call(role, "PUT", f"/products/variants/{V30}", {"stock_change": by})[0]


check("+7", (change(7), stock(SCREWS, V30)), (200, (97, 106)))
check("-2", (change(-2), stock(SCREWS, V30)), (200, (95, 104)))
check("more than there is, is refused", (change(-96), stock(SCREWS, V30)), (400, (95, 104)))
books("D8")

finish()
