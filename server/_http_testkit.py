"""Shared by the suites that go through the real HTTP routes (test_deliveries, test_order_rules).

Importing it refuses any database but the throwaway one, resets it to the QA seed and signs
the four qa_* users in, so each suite starts from the same shop and needs no runner support.
"""
import json
import logging
import os
import runpy
import sys

sys.path.insert(0, os.getcwd())
logging.disable(logging.CRITICAL)

from fastapi.testclient import TestClient
from sqlmodel import Session, select, text

from _testdb_guard import require_test_db
from db.database import engine

require_test_db(engine)  # before the seed: it truncates
runpy.run_path(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests", "seed_ui_test_db.py"))

import main  # noqa: E402
from core.audit import integrity  # noqa: E402
from entities.offcutLedger import OffcutPiece  # noqa: E402
from entities.offcuts import Offcut  # noqa: E402
from entities.products import Product  # noqa: E402
from entities.variants import Variant  # noqa: E402
from test_order_edit_matrix import rebaseline  # noqa: E402

PIN = "2468"
failures = []


def check(label, got, want):
    ok = got == want
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}" + (f": {got!r}" if ok else f": got {got!r}, want {want!r}"))
    if not ok:
        failures.append(label)


def finish():
    print(f"\n{'ALL PASSED' if not failures else f'{len(failures)} FAILED: {failures}'}")
    sys.exit(1 if failures else 0)


client = TestClient(main.app)


def _sign_in(role):
    r = client.post("/users/token", data={"username": f"qa_{role}", "password": "Test1234!"})
    assert r.status_code == 200, f"qa_{role} can't sign in: {r.text}"
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


HEADERS = {role: _sign_in(role) for role in ("cashier", "manager", "ceo", "admin")}


def call(role, method, path, body=None, **params):
    """(status code, answer) of one request made as that role."""
    r = client.request(method, path, headers=HEADERS[role], json=body, params=params or None)
    try:
        return r.status_code, r.json()
    except json.JSONDecodeError:
        return r.status_code, r.text


ME = {role: call(role, "GET", "/users/me")[1]["userId"] for role in HEADERS}
assert call("ceo", "PUT", "/settings/cancel-pin", {"pin": PIN, "currentPassword": "Test1234!"})[0] == 200


def find(name):
    """(product id, first variant id or None) of a seeded product."""
    with Session(engine) as db:
        p = db.exec(select(Product).where(Product.name == name)).one()
        v = db.exec(select(Variant).where(Variant.product_id == p.productId).order_by(Variant.variantId)).first()
        return p.productId, v.variantId if v else None


def stock(pid, vid=None):
    """(variant stock, product total) as stored - the two numbers every stock write keeps."""
    with Session(engine) as db:
        return (db.get(Variant, vid).stock_quantity if vid else None), db.get(Product, pid).stock_quantity


def offcuts(pid):
    """[(length or (width, height), units)] on the rack, smallest first."""
    with Session(engine) as db:
        rows = db.exec(select(Offcut).where(Offcut.product_id == pid, Offcut.quantity > 0)).all()
        return sorted((((r.width, r.height) if r.width else r.length), r.quantity) for r in rows)


def pieces(pid):
    """The size of every single piece the ledger says is available, smallest first."""
    with Session(engine) as db:
        rows = db.exec(select(OffcutPiece).where(OffcutPiece.product_id == pid,
                                                 OffcutPiece.state == "available")).all()
        return sorted((p.width, p.height) if p.width else p.length for p in rows)


def start_books():
    with Session(engine) as db:
        rebaseline(db)
        db.commit()


def books(label):
    with Session(engine) as db:
        check(f"{label}: rack, ledger and journal agree", integrity.check(db)["errors"], [])
