"""
One-off: clear the old per-product attribute defaults (products.default_attributes).

Until Dec 2026 Sales pre-selected an attribute from this column (or else the first value in
its list), which caused wrong sales. Now Sales pre-selects an attribute only when the CEO
switches it on in Manage Variants ("Pre-select in Sales"), and this column holds exactly those
switched-on values. The values left from the old system would otherwise all switch back on at
once, so they are cleared, and the CEO switches on again only what is wanted.

Kept: a profile product's Length, when it is one of that product's own lengths. Those were
set deliberately and keep their bars pre-selected. Everything else is cleared, including
malformed rows (a JSON list such as [null] instead of an object).

Run from the server directory:
    .venv/bin/python migrate_reset_default_attributes.py              # preview only
    .venv/bin/python migrate_reset_default_attributes.py --apply      # back up, then clear
    .venv/bin/python migrate_reset_default_attributes.py --restore backups/default_attributes_<stamp>.json
--apply writes the old values to backups/ first; --restore puts them back exactly.
"""

import json
import sys
from datetime import datetime
from pathlib import Path

from sqlmodel import Session, select, text

from db.database import engine
from entities.products import Category, Product
from entities.variants import Variant

BACKUP_DIR = Path(__file__).resolve().parent / "backups"


def _is_profile(category_name: str | None) -> bool:
    return "profile" in (category_name or "").lower()


def _kept(product: Product, category_name: str | None, lengths: set[str]) -> dict | None:
    """What stays of one product's defaults, or None for nothing."""
    current = product.default_attributes
    if not isinstance(current, dict) or not _is_profile(category_name):
        return None
    length = current.get("Length")
    if isinstance(length, str) and length in lengths:
        return {"Length": length}
    return None


def plan(db: Session) -> list[tuple[Product, object, dict | None]]:
    cats = {c.categoryId: c.name for c in db.exec(select(Category)).all()}
    lengths: dict[int, set[str]] = {}
    for v in db.exec(select(Variant)).all():
        val = (v.attributes or {}).get("Length")
        if isinstance(val, str) and val:
            lengths.setdefault(v.product_id, set()).add(val)
    changes = []
    for p in db.exec(select(Product).order_by(Product.productId)).all():
        if p.default_attributes in (None, {}):
            continue
        after = _kept(p, cats.get(p.category_id), lengths.get(p.productId, set()))
        if after != p.default_attributes:
            changes.append((p, p.default_attributes, after))
    return changes


def main(argv: list[str]) -> int:
    with Session(engine) as db:
        dbname = db.exec(text("SELECT current_database()")).one()[0]
        print(f"Database: {dbname}")

        if "--restore" in argv:
            path = Path(argv[argv.index("--restore") + 1])
            saved = json.loads(path.read_text())
            for pid, value in saved.items():
                p = db.get(Product, int(pid))
                if p is None:
                    print(f"  product {pid} no longer exists - skipped")
                    continue
                p.default_attributes = value
                db.add(p)
            db.commit()
            print(f"Restored default_attributes of {len(saved)} products from {path}.")
            return 0

        changes = plan(db)
        if not changes:
            print("Nothing to clear.")
            return 0
        for p, before, after in changes:
            print(f"  #{p.productId:<5} {p.name:<28} {json.dumps(before)}  ->  {json.dumps(after)}")
        print(f"{len(changes)} products would change.")

        if "--apply" not in argv:
            print("Preview only. Run with --apply to back up and clear.")
            return 0

        BACKUP_DIR.mkdir(exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup = BACKUP_DIR / f"default_attributes_{stamp}.json"
        backup.write_text(json.dumps({str(p.productId): before for p, before, _ in changes}, indent=2))
        print(f"Backed up the old values to {backup}")

        for p, _, after in changes:
            p.default_attributes = after
            db.add(p)
        db.commit()
        print(f"Cleared. To undo: .venv/bin/python {Path(__file__).name} --restore {backup}")
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
