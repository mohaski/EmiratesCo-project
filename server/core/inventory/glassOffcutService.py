"""
2D (glass) offcut decision engine.

Glass is sold as full sheet, half sheet, or a custom L×W cut. When a cut is sold,
it must come from either an existing offcut or a fresh sheet, and the leftover
material forms up to two new rectangular offcuts (a "guillotine" cut). Instead of
a single-factor "smallest offcut that fits" rule, the choice is scored by several
small, independent, deterministic "decision agents" and the highest-scoring
candidate wins. Deterministic and synchronous by design — this runs inline in the
POS checkout path (deduct_stock_for_order_item), so no LLM/network call belongs here.

The agents from the design brief map to:
  1. WasteAgent            -> _score_waste            (minimize scrap area)
  2. SellabilityAgent      -> _score_sellability       (reward remainders that land
                                                         in/above a CEO-configured
                                                         popular_size_range -- see
                                                         _meets_popular_threshold)
  3. AgingAgent            -> _score_aging             (use up genuinely stale
                                                         offcuts first -- only kicks
                                                         in past AGING_THRESHOLD_DAYS)
  4. FreshSheetPenaltyAgent -> _score_fresh_penalty    (prefer offcuts over a new sheet)
  5. MinUsableSizeAgent    -> _is_scrap                (classifier, not a weighted score:
                                                         decides what counts as "scrap" for
                                                         agents 1 and 2 below the minimum
                                                         usable size)
  6. SizeMatchAgent        -> _score_size_fit          (reward a source whose dimensions
                                                         closely match the pieces placed in
                                                         it -- a snug small offcut over a
                                                         needlessly large one when both fit
                                                         the same pieces; weighted low so it
                                                         only breaks near-ties, never
                                                         overrides waste)

There is deliberately no "ProtectPopularStockAgent" anymore: what counts as
worth protecting is entirely driven by the CEO's own popular_size_ranges input
(via SellabilityAgent above and the source tiering below), not by what past
sales happened to be -- sales history no longer influences source selection.

Source tiering (see _fulfill_pool's docstring for the full two-tier
small-offcut-first / popular-or-larger breakdown): the engine only splits a
pool of cuts across two offcuts when doing so protects something worth
protecting, and never fragments an offcut across sources just for the sake
of it.

Mirrors the 1D bar/profile system in inventoryService.py (_fulfill_one_cut_via_best_fit /
apply_manual_cut_selection / restore_specific_offcut_sources) but generalizes a single
length comparison into a weighted multi-factor score, and a single remainder into up to
two rectangular remainders.

All glass-cut lines belonging to one OrderItem are packed jointly, not one line at a
time (see resolve_glass_cut_lines/_pack_rect_multi): when a source gets opened, every
other line's still-unmet pieces are also considered for its leftover space, so two
different cut sizes can end up sharing one sheet if they happen to nest together — not
just multiple identical copies of the same size (_grid_arrangements). A candidate's
score always maximizes total pieces placed per source first, since splitting pieces
off one at a time (or opening a needless second sheet when the first still has usable
room) fragments material into more, smaller, worse-shaped remainders than packing them
together would, even though the total wasted area can be identical either way.

Canonical unit: millimeters, always. `Product.unit` is a display/pricing label (and is
not reliable as a physical-dimension unit — e.g. a product can be labeled unit="ft" while
its variant dimensions are plainly mm-scale numbers). What IS reliable, confirmed against
real data: every has_dimensions=True product stores its sheet size in Variant.length x
Variant.width (NOT Variant.width x Variant.height — `height` is unused/dead on every
existing product), always in millimeters. So sheet/offcut geometry always happens in mm;
only the cashier's cut input (in ft/inch/mm, from GlassCalculator's per-cut unit dropdown)
needs converting, into mm, before comparison.
"""

import functools
import math
import uuid
from contextvars import ContextVar
from datetime import datetime
from typing import Optional

from sqlalchemy.orm import object_session
from sqlmodel import Session, select

from entities.offcuts import Offcut
from entities.products import Product
from entities.variants import Variant
from entities.orderItems import OrderItem
from config import nairobi_now
from entities.orders import Order
from core.inventory.poolKey import compute_pool_key, pool_sibling_variants, safe_delete_offcut
from core.inventory import offcutLedger as ledger
from core.inventory import holdScope as hold
from loggiing import logger


# ── Unit normalization ────────────────────────────────────────────────────────

MM_PER_FOOT = 304.79999025
MM_PER_INCH = 25.4


def _cut_dims_to_mm(l: float, w: float, unit: str) -> tuple:
    """Converts a cashier-entered cut (in ft/inch/mm) into millimeters — the
    canonical unit sheet/offcut dimensions are always stored in.

    Converted values are floored to whole millimeters: 1ft becomes 304mm, not
    304.79999025mm. Sub-millimeter precision is meaningless on a glass cutting
    table, and carrying it made every derived offcut inherit a fractional tail
    that showed up all over the UI. Flooring (rather than rounding) keeps the
    piece no larger than what was asked for, so a cut that fits its source on
    paper still fits it in practice. Must stay identical to GlassCalculator.jsx's
    toMm(), or the cashier's live fit check and this resolver would disagree.

    This is unrelated to the half-foot rounding in GlassCalculator.jsx's
    getArea(), which is a square-foot PRICING convention only."""
    if unit == "ft":
        return float(math.floor(l * MM_PER_FOOT)), float(math.floor(w * MM_PER_FOOT))
    if unit == "inch":
        return float(math.floor(l * MM_PER_INCH)), float(math.floor(w * MM_PER_INCH))
    return float(l), float(w)  # 'mm' (default/native)


# ── Geometry ───────────────────────────────────────────────────────────────────

def _grid_arrangements(src_w: float, src_h: float, piece_w: float, piece_h: float, needed: int, max_shapes: int = 4) -> list:
    """
    Every worthwhile way to lay out k copies of (piece_w x piece_h) inside
    (src_w x src_h) as ONE axis-aligned grid sharing a single guillotine split,
    where k = as many as fit, up to `needed`. Returns a list of arrangements
    (possibly empty if not even one piece fits), each
    {"k", "cols", "rows", "grid_w", "grid_h", "positions"}.

    k is always maximized — packing more identical pieces into one source in one
    operation directly produces fewer, larger remainders than resolving them one
    at a time would — but the SHAPE of that block is not. The same k pieces can
    be arranged as a wide row, a tall column, or anything between (k=2 -> 2x1 or
    1x2; k=4 -> 4x1, 2x2, 1x4), and those footprints leave completely different
    leftovers: a 2x1 row of 678x1070 panes on a 1650x2140 sheet occupies
    1356x1070 and strands two awkward offcuts, while the 1x2 column occupies
    678x2140 — using the sheet's full height exactly — and leaves ONE clean
    972x2140 strip that another order line's panes still fit in. This used to
    emit only the widest arrangement (shelf-pack left-to-right, fill each row
    before starting a new one), so that column layout was never even offered as
    a candidate and joint packing lost sheets it didn't need to. Choosing
    between the shapes is _pack_rect_multi's job, which evaluates what each one
    actually leads to rather than guessing locally.

    Capped at `max_shapes` (evenly sampled across the wide -> tall ordering, so
    the extremes are always kept) to bound the search's branching factor.
    """
    if piece_w <= 1e-6 or piece_h <= 1e-6:
        return []
    tol = 1e-6  # absorbs unit-conversion float noise (e.g. 3ft -> 914.39997075mm)
    max_cols = int((src_w + tol) // piece_w)
    max_rows = int((src_h + tol) // piece_h)
    capacity = max_cols * max_rows
    if capacity < 1:
        return []

    k = min(capacity, needed)
    shapes, seen = [], set()
    for rows in range(1, min(max_rows, k) + 1):
        cols = -(-k // rows)  # narrowest grid that still holds k in `rows` rows
        if cols > max_cols:
            continue
        rows_eff = -(-k // cols)  # ...and drop any trailing row that ends up empty
        if (cols, rows_eff) in seen:
            continue
        seen.add((cols, rows_eff))
        shapes.append((cols, rows_eff))

    if len(shapes) > max_shapes >= 2:
        step = (len(shapes) - 1) / (max_shapes - 1)
        shapes = [shapes[round(i * step)] for i in range(max_shapes)]

    arrangements = []
    for cols, rows in shapes:
        positions, remaining = [], k
        for r in range(rows):
            row_count = min(cols, remaining)
            for c in range(row_count):
                positions.append((c * piece_w, r * piece_h))
            remaining -= row_count
        # A last row with fewer pieces than columns (3 pieces as 2x2) leaves an empty cell
        # inside the block. It is real glass - cut off with the last row - so it is handed back
        # as a rectangle of its own: other pieces can go in it and the rest is a leftover. It
        # used to belong to nothing, and dropped out of the books (orders 108 and 211).
        last = k - (rows - 1) * cols
        hole = ({"x": last * piece_w, "y": (rows - 1) * piece_h, "width": (cols - last) * piece_w, "height": piece_h}
                if last < cols else None)
        arrangements.append({
            "k": k, "cols": cols, "rows": rows,
            "grid_w": cols * piece_w, "grid_h": rows * piece_h, "positions": positions, "hole": hole,
        })
    return arrangements


def _orientations(w: float, h: float, allow_rotation: bool):
    """Yields (cut_w, cut_h, rotated) — both orientations if rotation is allowed
    and the piece isn't square (rotating a square changes nothing)."""
    orientations = [(w, h, False)]
    if allow_rotation and abs(w - h) > 1e-6:
        orientations.append((h, w, True))
    return orientations


def _get_full_dims(variant: Optional[Variant]) -> tuple:
    """The sheet's full size, in mm. Every has_dimensions=True product stores this
    as Variant.length x Variant.width (Variant.height is unused/dead — see module
    docstring), regardless of what Product.unit is labeled."""
    if variant and variant.length and variant.width:
        return float(variant.length), float(variant.width)
    return 0.0, 0.0


def half_sheet_piece_dims_mm(variant: Optional[Variant], half_side: str) -> tuple:
    """The physical size (in mm) of ONE half-sheet piece, splitting the sheet
    down the middle of `half_side` ('length' or 'width' — which of the sheet's
    own two dimensions gets halved; the other stays full). Feeding a piece of
    exactly this size into the normal glass-cut pool (_fulfill_pool) is enough
    to get correct behavior for free: cut from a fresh sheet, the guillotine
    split leaves exactly one clean remainder of this same size (the unsold
    other half) since one split rectangle is always zero-area; cut from an
    existing offcut of this same size (e.g. the leftover half of an earlier
    half-sheet sale), it's consumed with no remainder at all. This is what
    turns "half sheet" into a real, poolable 2D offcut instead of the old
    1D-shaped remainder that no 2D query could ever see again (see
    inventoryService._process_line_items). Returns (0.0, 0.0) if the variant
    has no usable sheet dimensions."""
    full_w, full_h = _get_full_dims(variant)
    if full_w <= 0 or full_h <= 0:
        return 0.0, 0.0
    if half_side == "width":
        return full_w, full_h / 2.0
    return full_w / 2.0, full_h


# ── Packing strategies ───────────────────────────────────────────────────────
# Multiple tie-break heuristics are tried per resolution (see resolve_glass_cut_lines)
# and the best FULL result is kept — dedicated nesting tools get better results
# mainly through this kind of breadth-of-search (many strategies, keep the best),
# not one fundamentally cleverer algorithm. Each strategy biases two decision
# points inside _pack_rect_multi: which pending need to try first at a level, and
# which guillotine split direction to take.
#
# These are now only the ORDER in which candidate layouts get explored, not the
# decision itself: _pack_rect_multi searches the top few and keeps whichever one
# is best once its whole subtree is packed. That was the missing half — the
# earlier purely-greedy version couldn't see layouts where the first line's panes
# have to be stacked in a tall column (rather than the locally-obvious wide row)
# so a DIFFERENT line's panes still fit beside them, because "does the rest of
# the pool still fit afterwards?" is information that only exists one level
# deeper. Two greedy variants were tried against that case and both lost a sheet
# on it before the search was added; see _pack_rect_multi/_grid_arrangements.

def _need_key_area(need: dict) -> tuple:
    w, h = need["piece_w"], need["piece_h"]
    # A (primary, secondary) tuple, both canonical (max/min, not raw
    # piece_w/piece_h — see _need_key_longest_side) so two needs that happen to
    # tie on the primary criterion (e.g. equal area but different shapes) are
    # still broken deterministically by their own geometry, never by falling
    # through to Python's stable sort preserving whichever line was listed
    # first in the input array — that would make the batch's packing order
    # (and thus which need claims a limited source) depend on array position.
    return (-(w * h), -max(w, h), -min(w, h))


def _need_key_longest_side(need: dict) -> tuple:
    # max()/min() here — NOT raw piece_w/piece_h — is deliberate: piece_w/piece_h
    # are literally whichever of L/W the cashier typed first for that line, so
    # ranking lines against each other by the raw (non-canonical) value would
    # make the multi-line packing order depend on which axis was typed first,
    # even though the physical piece (and every valid orientation of it — see
    # _orientations) is identical either way. Same class of bug already fixed
    # once for single-need tie-breaks (_candidate_sort_key/_pack_rect_multi's own
    # orientation choice) — this is the same fix applied to cross-line ranking.
    w, h = need["piece_w"], need["piece_h"]
    return (-max(w, h), -min(w, h))


def _need_key_shortest_side(need: dict) -> tuple:
    w, h = need["piece_w"], need["piece_h"]
    return (-min(w, h), -max(w, h))


def _need_key_perimeter(need: dict) -> tuple:
    w, h = need["piece_w"], need["piece_h"]
    return (-(w + h), -max(w, h), -min(w, h))  # perimeter is already symmetric in w/h; the tuple's 2nd/3rd elements are just the tiebreak


def _prefer_larger_remainder(rect_a_h: dict, rect_b_h: dict, rect_a_v: dict, rect_b_v: dict) -> bool:
    """True picks the horizontal split — whichever direction leaves the larger
    single remainder, keeping leftover material consolidated."""
    max_h = max(rect_a_h["width"] * rect_a_h["height"], rect_b_h["width"] * rect_b_h["height"])
    max_v = max(rect_a_v["width"] * rect_a_v["height"], rect_b_v["width"] * rect_b_v["height"])
    return max_h >= max_v


def _prefer_smaller_remainder(rect_a_h: dict, rect_b_h: dict, rect_a_v: dict, rect_b_v: dict) -> bool:
    max_h = max(rect_a_h["width"] * rect_a_h["height"], rect_b_h["width"] * rect_b_h["height"])
    max_v = max(rect_a_v["width"] * rect_a_v["height"], rect_b_v["width"] * rect_b_v["height"])
    return max_h < max_v


DEFAULT_STRATEGY = {"name": "area_desc_larger_remainder", "need_key": _need_key_area, "prefer_horizontal": _prefer_larger_remainder}

STRATEGIES = [
    DEFAULT_STRATEGY,
    {"name": "area_desc_smaller_remainder", "need_key": _need_key_area, "prefer_horizontal": _prefer_smaller_remainder},
    {"name": "longest_side_desc", "need_key": _need_key_longest_side, "prefer_horizontal": _prefer_larger_remainder},
    {"name": "shortest_side_desc", "need_key": _need_key_shortest_side, "prefer_horizontal": _prefer_larger_remainder},
    {"name": "perimeter_desc", "need_key": _need_key_perimeter, "prefer_horizontal": _prefer_larger_remainder},
]


# ── Recursive packing ────────────────────────────────────────────────────────

BRANCH_WIDTH = 3  # how many candidate layouts get fully explored per level
PACK_NODE_BUDGET = 600  # total branch expansions allowed per source packed (see _pack_rect_multi)
PACK_MAX_DEPTH = 6  # nested guillotine levels


def _pack_result_key(result: dict, min_usable: float) -> tuple:
    """Ranks two FINISHED layouts of the same source (lower is better) — this is
    what the search maximizes, as opposed to the local heuristics that only
    decide what order to try things in. In priority order:

      1. most pieces placed — a source that swallows one more pane is worth more
         than any leftover shape, since the alternative is opening another sheet;
      2. most placed area (a piece from a bigger line beats a token small one);
      3. the biggest usable leftover, less the true scrap thrown away (leftovers
         with a side under this variant's min_usable) — a thin sliver is worth
         throwing away when it keeps one bigger leftover instead of a smaller one
         plus a strip. Order 351: a 414x263 out of a 440x820 kept 440x406 + a
         177mm strip (no scrap) where turning it keeps 440x557 + a 26mm sliver.
         "No scrap at all" used to come first and always won that trade;
      4. least true scrap;
      5. fewest usable leftovers, then the rest of the size profile — one big
         sellable offcut beats the same area shattered into slivers.
    Areas are compared to the whole mm2, so float noise can't decide between two
    physically identical layouts (L/W typed either way round).
    """
    placed = result["placed"]
    placed_area = sum(c["width"] * c["height"] for c in placed)
    usable, scrap_area = [], 0.0
    for r in result["remainders"]:
        area = r["width"] * r["height"]
        if min(r["width"], r["height"]) >= min_usable:
            usable.append(area)
        else:
            scrap_area += area
    usable.sort(reverse=True)
    biggest = usable[0] if usable else 0.0
    return (
        -len(placed), -placed_area, -round(biggest - scrap_area), round(scrap_area),
        len(usable), tuple(-round(a) for a in usable),
    )


def _pack_rect_multi(w: float, h: float, needs: list, allow_rotation: bool, strategy: dict = DEFAULT_STRATEGY,
                     min_usable: float = 0.0, depth: int = 0, max_depth: int = PACK_MAX_DEPTH,
                     _budget: Optional[dict] = None, _memo: Optional[dict] = None) -> dict:
    """
    Packs pieces from a POOL of possibly-different pending needs (each
    {"line_idx", "piece_w", "piece_h", "remaining"}) into (w x h) — not just one
    shape — with a bounded LOOKAHEAD search rather than a single greedy pass.

    At each level it enumerates real candidate layouts: every pending need (in
    the order `strategy["need_key"]` ranks them) x both orientations x every
    grid shape that holds the same number of pieces (_grid_arrangements) x both
    guillotine split directions. The top BRANCH_WIDTH of those (ordered by the
    local heuristics — most pieces, the strategy's preferred need and split,
    fewest leftover fragments) are each recursed into fully, with the SAME
    shared pool, and whichever one turns out best once its whole subtree is
    packed wins (_pack_result_key). So a layout is judged by what it LEADS TO,
    not by how it looks at the moment it is chosen.

    That lookahead is the fix for the class of miss this engine used to have:
    two different order lines whose panes only both fit if the FIRST line's
    panes are stacked as a tall column instead of the locally-obvious wide row.
    No local tie-break can see that — the previous greedy version was tried with
    the tie-break flipped both ways and still lost a sheet on it, because the
    information needed ("does the other line still fit afterwards?") only exists
    one level deeper. Cost is kept bounded, since this runs inline in the POS
    checkout path, by three things: BRANCH_WIDTH caps the fan-out, a shared
    PACK_NODE_BUDGET caps total expansions per source (past it the search
    degrades gracefully to the old greedy first-branch behavior instead of
    failing), and identical (rect, remaining-pool, depth) states are memoized —
    which they very often are, since sibling leftovers repeat.

    Returns {"placed": [{"line_idx","x","y","width","height","rotated"}, ...],
    "remainders": [{width,height,x,y}, ...]} — coordinates local to (w, h).
    Does not mutate the input `needs` list. `min_usable` (this variant's minimum
    sellable dimension) lets the search tell dead slivers from real leftovers;
    0.0 keeps every remainder "usable", which is the pre-existing behavior.
    """
    eps = 1e-6
    if _budget is None:
        _budget = {"nodes": PACK_NODE_BUDGET}
    if _memo is None:
        _memo = {}

    active = [n for n in needs if n["remaining"] > 0]
    if not active or w <= eps or h <= eps or depth >= max_depth:
        remainders = [{"width": w, "height": h, "x": 0.0, "y": 0.0}] if w > eps and h > eps else []
        return {"placed": [], "remainders": remainders}

    memo_key = (
        round(w, 4), round(h, 4), depth,
        tuple(sorted((n["line_idx"], n["remaining"]) for n in active)),
    )
    if memo_key in _memo:
        return _memo[memo_key]

    # ── Enumerate candidate layouts for this rectangle ───────────────────────
    active.sort(key=strategy["need_key"])
    prefer_horizontal = strategy["prefer_horizontal"]
    fit_w, fit_h = w + eps, h + eps
    branches = []
    for rank, need in enumerate(active):
        for ow, oh, rotated in _orientations(need["piece_w"], need["piece_h"], allow_rotation):
            if ow > fit_w or oh > fit_h:
                continue  # cheap reject before building any arrangement at all
            for arr in _grid_arrangements(w, h, ow, oh, need["remaining"]):
                grid_w, grid_h = arr["grid_w"], arr["grid_h"]
                rect_a_h, rect_b_h = _layout_remainder_rects(w, h, grid_w, grid_h, "horizontal")
                rect_a_v, rect_b_v = _layout_remainder_rects(w, h, grid_w, grid_h, "vertical")
                prefers_h = prefer_horizontal(rect_a_h, rect_b_h, rect_a_v, rect_b_v)
                # When the block matches one of the source's own sides exactly, one
                # split rect is zero-area and BOTH directions describe the same
                # physical cut — don't pay for it twice. Comparing the heights/widths
                # the two layouts differ by is enough to spot that.
                degenerate = w - grid_w <= eps or h - grid_h <= eps
                splits = (("horizontal", (rect_a_h, rect_b_h)),) if degenerate else (
                    ("horizontal", (rect_a_h, rect_b_h)), ("vertical", (rect_a_v, rect_b_v)),
                )
                for split, pair in splits:
                    rects = [r for r in pair if r["width"] > eps and r["height"] > eps]
                    if arr["hole"] is not None:
                        rects.append(arr["hole"])
                    order_key = (
                        -arr["k"],                                          # most pieces first
                        rank,                                               # then this strategy's preferred need
                        len(rects),                                         # then the least fragmented footprint
                        -(grid_w * grid_h),
                        0 if (split == "horizontal") == prefers_h else 1,   # then its preferred split direction
                        -ow, -arr["cols"],                                  # deterministic, never input-order dependent
                    )
                    branches.append((order_key, need, arr, ow, oh, rotated, rects))

    if not branches:
        return {"placed": [], "remainders": [{"width": w, "height": h, "x": 0.0, "y": 0.0}]}
    if len(branches) > 1:
        branches.sort(key=lambda b: b[0])

    # ── Explore the best few, keep whichever subtree actually turns out best ──
    explore = branches[:BRANCH_WIDTH]
    if depth == 0:
        # The FIRST cut decides the shape of everything left, and the ranking above puts the
        # move that places the most pieces first - so one big piece (a half sheet) was never cut
        # first when two smaller ones could be: order 386's 1830x1220 half sheet went beside
        # two 500x1040s and kept 830x1040 + 1830x180 instead of 830x1220 + 1000x180. Every piece
        # size also gets tried as the first cut, either way round; _pack_result_key decides.
        tried = {(b[1]["line_idx"], b[5]) for b in explore}
        for b in branches[BRANCH_WIDTH:]:
            if (b[1]["line_idx"], b[5]) not in tried:
                tried.add((b[1]["line_idx"], b[5]))
                explore.append(b)
    best, best_key = None, None
    for i, (order_key, need, arr, ow, oh, rotated, rects) in enumerate(explore):
        if best is not None and _budget["nodes"] <= 0 and i < BRANCH_WIDTH:
            continue  # out of search budget — degrade to the first (greedy) branch; the extra
            # first cuts above still run, greedily below this level once the budget is spent
        _budget["nodes"] -= 1

        all_placed = [
            {"line_idx": need["line_idx"], "x": px, "y": py, "width": ow, "height": oh, "rotated": rotated}
            for (px, py) in arr["positions"]
        ]
        next_needs = [
            {**n, "remaining": n["remaining"] - arr["k"]} if n["line_idx"] == need["line_idx"] else {**n}
            for n in needs
        ]

        all_remainders = []
        for rect in sorted(rects, key=lambda r: -(r["width"] * r["height"])):
            sub = _pack_rect_multi(rect["width"], rect["height"], next_needs, allow_rotation, strategy,
                                   min_usable, depth + 1, max_depth, _budget, _memo)
            for c in sub["placed"]:
                all_placed.append({**c, "x": c["x"] + rect["x"], "y": c["y"] + rect["y"]})
            for r in sub["remainders"]:
                all_remainders.append({**r, "x": r["x"] + rect["x"], "y": r["y"] + rect["y"]})
            if sub["placed"]:
                consumed_by_line = {}
                for c in sub["placed"]:
                    consumed_by_line[c["line_idx"]] = consumed_by_line.get(c["line_idx"], 0) + 1
                next_needs = [
                    {**n, "remaining": n["remaining"] - consumed_by_line.get(n["line_idx"], 0)}
                    for n in next_needs
                ]

        result = {"placed": all_placed, "remainders": all_remainders}
        result_key = _pack_result_key(result, min_usable)
        if best_key is None or result_key < best_key:
            best, best_key = result, result_key

    _memo[memo_key] = best
    return best


# ── Candidate generation ────────────────────────────────────────────────────────

def _generate_candidates(db: Session, product: Product, variant: Optional[Variant], needs: list, full_w: float, full_h: float, strategy: dict = DEFAULT_STRATEGY, pool_key: Optional[str] = None) -> list:
    """
    One candidate = one source (an existing offcut or the fresh sheet), each
    already recursively packed (see _pack_rect_multi) with as many pieces from the
    whole `needs` pool as that source can hold — possibly mixing pieces from
    different order lines when they nest together. Orientation, splits, which
    need gets placed where, and any nested recursion into leftover space are all
    decided internally by _pack_rect_multi, using the given `strategy`.

    Offcuts are looked up by `pool_key` (every variant sharing the same
    non-size attributes as `variant` — see core/inventory/poolKey.py), not by
    this exact variant, so a leftover cut from a differently-dimensioned sheet
    of the same thickness/type is still eligible here.
    """
    candidates = []
    allow_rotation = variant.allow_rotation if variant else True
    min_usable = (variant.min_usable if variant else None) or 0.0  # lets the packer score dead slivers apart from real leftovers
    if pool_key is None:
        pool_key = compute_pool_key(db, variant)

    stmt = select(Offcut).where(
        Offcut.product_id == product.productId,
        Offcut.status == "available",
        Offcut.quantity > 0,
        Offcut.width.isnot(None),
        Offcut.height.isnot(None),
        Offcut.pool_key == pool_key,
        hold.visible_to_scope(),  # never another open window's private remainder
    )
    offcuts = db.exec(stmt).all()

    # A line marked "new sheet only" (source_pref) is never packed into an existing offcut -
    # except a piece this same edit handed back as the line's own already-cut glass, which
    # must not be cut a second time from a fresh sheet.
    offcut_needs = [n for n in needs if not n.get("new_only")]
    own_rows = _own_returned_rows(db) if len(offcut_needs) < len(needs) else {}

    for oc in offcuts:
        use_needs = needs if oc.offcutId in own_rows else offcut_needs
        if not use_needs:
            continue
        pack = _pack_rect_multi(oc.width, oc.height, use_needs, allow_rotation, strategy, min_usable)
        if not pack["placed"]:
            continue
        candidates.append({
            "source_kind": "offcut", "source_id": oc.offcutId,
            "source_w": oc.width, "source_h": oc.height,
            "source_created_at": oc.created_at,
            "placed": pack["placed"], "remainders": pack["remainders"],
        })

    if full_w > 0 and full_h > 0:
        pack = _pack_rect_multi(full_w, full_h, needs, allow_rotation, strategy, min_usable)
        if pack["placed"]:
            candidates.append({
                "source_kind": "sheet", "source_id": None,
                "source_w": full_w, "source_h": full_h,
                "source_created_at": None,
                "placed": pack["placed"], "remainders": pack["remainders"],
            })

    return candidates


def _own_returned_rows(db: Session, item_id: Optional[int] = None, any_item: bool = True) -> dict:
    """{pool row: piece} for the already-cut glass the running edit handed back (see
    OpContext.own_pieces_for): any line's by default, or only what `item_id` may call its own."""
    from core.audit.opContext import current as _current_op

    op = _current_op()
    rows = {}
    for pid in sorted(op.own_pieces_for(item_id, any_item)) if op is not None and op.returned else ():
        piece = ledger.get_piece(db, pid)
        if piece is not None and piece.state == ledger.STATE_AVAILABLE and piece.offcut_row_id:
            rows.setdefault(piece.offcut_row_id, piece.piece_id)
    return rows


def wants_new_source(line: dict) -> bool:
    """The cashier (or a manager correction) asked for this line to come from a fresh
    bar/sheet rather than an existing offcut."""
    return isinstance(line, dict) and line.get("source_pref") == "new"


# ── Decision agents ─────────────────────────────────────────────────────────────

AGENT_WEIGHTS = {
    "waste": 10.0,
    "sellability": 6.0,
    "aging": 2.0,
    "fresh_penalty": 4.0,
    "size_fit": 1.5,
}
AGING_THRESHOLD_DAYS = 60.0  # an offcut younger than this gets NO aging bonus at
# all -- aging only kicks in for stock that's genuinely stale, not "a few days
# older than the alternative" (previously scored continuously from day 0).
AGING_CAP_DAYS = 60.0  # bonus saturates this many days past the threshold (i.e.
# total age 120+ days = max bonus)
FRESH_SHEET_PENALTY = 1.0
USABLE_REMAINDER_BONUS = 0.5
POPULAR_RANGE_BONUS = 3.0  # extra SellabilityAgent credit when a remainder lands
# in/above a CEO-configured popular_size_range (_meets_popular_threshold) --
# "genuinely reusable" is judged by what the CEO said sells, not sales history.
MM2_PER_M2 = 1_000_000.0  # area normalizer so weights stay meaningful at mm scale
REMAINDER_SIMILAR_TO_CUT_TOLERANCE_MM = 100.0  # a remainder within this of the cut
# piece's own size isn't a meaningfully distinct leftover worth protecting — cutting
# that offcut basically consumes it whole, so there's nothing to redirect elsewhere
# to preserve (see _remainder_basically_same_as_cut / _fulfill_pool).
SNUB_WASTE_WIDTH_MM = 99.0
SNUB_WASTE_HEIGHT_MM = 600.0
# A source left with more than SNUB_WASTE_WIDTH_MM of unused width OR more
# than SNUB_WASTE_HEIGHT_MM of unused height beyond what the cut actually
# needed (source dims minus the placed piece(s)' own footprint — not the
# shape of the resulting remainder rectangles, which get sliced apart by the
# guillotine split and don't correspond 1:1 to "how oversized was this
# source") is treated as wasteful to pick, even though the leftover is
# technically usable stock, not scrap — snubbed in favor of a closer-fitting
# offcut when one is available (_creates_big_waste), but only if one
# actually is: with no alternative, the oversized source is still used.


def _is_scrap(dims: Optional[tuple], variant: Optional[Variant]) -> bool:
    """MinUsableSizeAgent — classifies a remainder as unsellable scrap if either
    side falls below this variant's configured minimum usable dimension (e.g. a
    4mm sheet and a 12mm sheet of the same product can each have their own
    threshold). This is a classifier feeding the other agents, not itself a
    weighted score."""
    if dims is None:
        return False
    w, h = dims
    m = (variant.min_usable if variant else None) or 0.0
    return w < m or h < m


# The CEO's popular sizes belong to an offcut POOL (one glass type and thickness, every sheet
# size of it - see poolKey.py), not to one sheet size: an offcut is shared by every size, so it
# must be "small" or "popular" the same way whichever size a sale is for. They are entered once
# per pool (products/service.share_popular_ranges writes them to every variant of the pool) and
# read here as the union over the pool, so a sheet size added later, or saved before ranges were
# shared, still has them. Looked up once per engine call (_pool_ranges_cached).
_POOL_RANGES: ContextVar[Optional[dict]] = ContextVar("glass_pool_ranges", default=None)


def popular_ranges(variant) -> list:
    """The popular size ranges of `variant`'s offcut pool."""
    if variant is None:
        return []
    own = list(getattr(variant, "popular_size_ranges", None) or [])
    db = object_session(variant) if isinstance(variant, Variant) else None
    if db is None or variant.variantId is None:
        return own
    cache = _POOL_RANGES.get()
    if cache is not None and variant.variantId in cache:
        return cache[variant.variantId]
    ranges = own
    for sibling in pool_sibling_variants(db, variant):
        ranges += [r for r in (sibling.popular_size_ranges or []) if r not in ranges]
    if cache is not None:
        cache[variant.variantId] = ranges
    return ranges


def _pool_ranges_cached(fn):
    """Look each pool's popular sizes up once for the whole engine call, not per remainder."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        if _POOL_RANGES.get() is not None:
            return fn(*args, **kwargs)
        token = _POOL_RANGES.set({})
        try:
            return fn(*args, **kwargs)
        finally:
            _POOL_RANGES.reset(token)
    return wrapper


def _meets_popular_threshold(dims: Optional[tuple], variant: Optional[Variant]) -> bool:
    """Whether `dims` is at least as big, in BOTH dimensions, as the lower
    bound (min_w/min_h) of some CEO-configured entry in this variant's own
    popular_size_ranges — i.e. "popular-sized or larger", not just "exactly
    inside a range". This is the hard tier boundary _fulfill_pool uses to split
    offcuts into the small/unpopular pool (used up first) vs the protected pool
    (only touched once the small pool can't help anymore); it deliberately only
    checks the lower bound, so an offcut bigger than every configured range
    still counts as protected — the CEO ranges mark where "small" stops, not a
    ceiling. No ranges configured for this variant -> nothing meets the
    threshold, so every offcut lands in the small pool and _fulfill_pool falls
    back to treating them as one undifferentiated pool (see its docstring).

    The ranges are the whole pool's (popular_ranges). With rotation allowed neither the piece nor
    the range has a "width" side, so both are compared long side to long side: comparing the
    piece's long side with min_w used to need min_w entered as the LONG side, and the shop's
    520-650 x 1050-1190 never matched a 600x1100 pane - only pieces 1050mm wide or more."""
    ranges = popular_ranges(variant)
    if dims is None or not ranges:
        return False
    w, h = dims
    rotate = variant is None or getattr(variant, "allow_rotation", True)
    for r in ranges:
        rw, rh = r.get("min_w", 0) or 0, r.get("min_h", 0) or 0
        if rotate:
            if max(w, h) >= max(rw, rh) and min(w, h) >= min(rw, rh):
                return True
        elif w >= rw and h >= rh:
            return True
    return False


def _score_waste(candidate: dict, variant: Optional[Variant]) -> float:
    """WasteAgent — penalize area that ends up as unsellable scrap (in m², so the
    weight stays meaningful regardless of the mm-scale magnitudes involved)."""
    scrap_area_mm2 = 0.0
    for r in candidate["remainders"]:
        dims = (r["width"], r["height"])
        if _is_scrap(dims, variant):
            scrap_area_mm2 += r["width"] * r["height"]
    return -(scrap_area_mm2 / MM2_PER_M2)


def _score_sellability(candidate: dict, variant: Optional[Variant]) -> float:
    """SellabilityAgent — a flat bonus for any non-scrap remainder (so new
    products aren't scored as if every remainder is waste), plus a stronger
    bonus if it lands in/above a CEO-configured popular_size_range
    (_meets_popular_threshold). "Genuinely reusable" is judged by the sizes
    the CEO said sell well, not by what past sales happened to be — no
    ranges configured means every remainder only gets the flat bonus."""
    score = 0.0
    for r in candidate["remainders"]:
        dims = (r["width"], r["height"])
        if not _is_scrap(dims, variant):
            score += USABLE_REMAINDER_BONUS
            if _meets_popular_threshold(dims, variant):
                score += POPULAR_RANGE_BONUS
    return score


def _score_aging(candidate: dict, now: datetime) -> float:
    """AgingAgent — reward consuming genuinely old offcuts first (reduce dead
    stock). An offcut younger than AGING_THRESHOLD_DAYS gets no bonus at all —
    this only matters for stock that's actually stale, not "a few days older
    than the alternative"."""
    if candidate["source_kind"] != "offcut" or not candidate.get("source_created_at"):
        return 0.0
    age_days = max(0.0, (now - candidate["source_created_at"]).total_seconds() / 86400.0)
    if age_days < AGING_THRESHOLD_DAYS:
        return 0.0
    return min(age_days - AGING_THRESHOLD_DAYS, AGING_CAP_DAYS)


def _score_fresh_penalty(candidate: dict) -> float:
    """FreshSheetPenaltyAgent — prefer an existing offcut over opening a new sheet, all else equal."""
    return -FRESH_SHEET_PENALTY if candidate["source_kind"] == "sheet" else 0.0


def _score_size_fit(candidate: dict) -> float:
    """SizeMatchAgent — rewards how snugly the placed pieces fill this source
    (placed area / source area, 0..1). A source whose dimensions are close to
    the pieces cut from it scores near 1; a needlessly large source holding the
    same pieces scores lower. Weighted low (see AGENT_WEIGHTS) — this only
    nudges near-ties, it never outweighs waste/sellability on its own; the
    actual "use small offcuts before large ones" behavior lives in the source
    tiering done by _fulfill_pool, not in this score."""
    source_area = candidate["source_w"] * candidate["source_h"]
    if source_area <= 0:
        return 0.0
    placed_area = sum(p["width"] * p["height"] for p in candidate["placed"])
    return placed_area / source_area


def _remainder_common_sellable(candidate: dict, variant: Optional[Variant]) -> bool:
    """Whether cutting this candidate would leave ONLY non-scrap remainder(s) —
    used as a "common, easy-to-sell size" signal per SellabilityAgent when no
    CEO popular_size_ranges are configured for this variant yet, so "not
    scrap" (an ordinary, usable offcut size) stands in for "commonly sellable"."""
    if not candidate["remainders"]:
        return False
    return all(not _is_scrap((r["width"], r["height"]), variant) for r in candidate["remainders"])


def _remainder_meets_popular_threshold(candidate: dict, variant: Optional[Variant]) -> bool:
    """Whether cutting this candidate would leave at least one remainder that's
    STILL popular-sized-or-larger per CEO ranges (_meets_popular_threshold) —
    the "still remains a large/popular size" signal used, once already choosing
    among the protected (popular-or-larger) tier, to decide whether that
    tier's consolidated pick is worth protecting from being touched further.
    Only ANY (not all) remainder needs to qualify: a popular/large offcut that
    throws off one great leftover plus one small unrelated sliver still counts
    as protecting something real."""
    return any(_meets_popular_threshold((r["width"], r["height"]), variant) for r in candidate["remainders"])


def _remainder_basically_same_as_cut(candidate: dict) -> bool:
    """Whether this candidate's remainder(s) are within
    REMAINDER_SIMILAR_TO_CUT_TOLERANCE_MM of the piece actually cut — i.e.
    there's no leftover meaningfully bigger than the cut itself, so cutting
    this offcut basically consumes it whole and there's nothing distinct left
    worth protecting from a smaller offcut."""
    if not candidate["placed"]:
        return False
    cut_w, cut_h = candidate["placed"][0]["width"], candidate["placed"][0]["height"]
    tol = REMAINDER_SIMILAR_TO_CUT_TOLERANCE_MM
    for r in candidate["remainders"]:
        if (abs(r["width"] - cut_w) <= tol and abs(r["height"] - cut_h) <= tol) or \
           (abs(r["width"] - cut_h) <= tol and abs(r["height"] - cut_w) <= tol):
            return True
    return False


def _creates_big_waste(candidate: dict) -> bool:
    """Whether this source is oversized for the cut(s) actually placed in it
    by more than a comfortable margin in EITHER direction: more than
    SNUB_WASTE_WIDTH_MM of unused width, OR more than SNUB_WASTE_HEIGHT_MM of
    unused height, measuring from the source's own dimensions down to the
    bounding box of everything placed — not the shape of the resulting
    remainder rectangles (a guillotine split can slice one big unused corner
    into two oddly-shaped rectangles, neither of which reflects how oversized
    the source was for this cut). Feeds _fulfill_pool's redirect-to-a-closer-
    offcut decision alongside (not instead of) the existing sellability/
    popular-range worth-protecting checks; _pick_with_redirect only acts on
    it when a closer alternative actually exists.

    Measured against BOTH ways the placed block could sit in the source (as
    placed, and transposed), and only counts as wasteful if neither fits
    comfortably. "Was this source needlessly big for this cut?" is a property of
    the two rectangles, not of which way the packer happened to turn the piece —
    a 300x400 block in a 450x850 offcut is the same physical snugness as a
    400x300 one, so it must not flip the source-selection decision. (Same
    L/W-order-independence rule the need ranking and orientation tie-breaks
    already follow — see _need_key_longest_side.)"""
    if not candidate["placed"]:
        return False
    tol = 1e-6
    used_w = max(pc["x"] + pc["width"] for pc in candidate["placed"])
    used_h = max(pc["y"] + pc["height"] for pc in candidate["placed"])
    fits = [
        (candidate["source_w"] - bw, candidate["source_h"] - bh)
        for bw, bh in ((used_w, used_h), (used_h, used_w))
        if bw <= candidate["source_w"] + tol and bh <= candidate["source_h"] + tol
    ]
    if not fits:  # defensive: shouldn't happen for a block the packer actually placed
        fits = [(candidate["source_w"] - used_w, candidate["source_h"] - used_h)]
    return all(
        excess_w > SNUB_WASTE_WIDTH_MM or excess_h > SNUB_WASTE_HEIGHT_MM
        for excess_w, excess_h in fits
    )


def _score_candidate(candidate: dict, variant: Optional[Variant], now: datetime) -> float:
    return (
        AGENT_WEIGHTS["waste"] * _score_waste(candidate, variant)
        + AGENT_WEIGHTS["sellability"] * _score_sellability(candidate, variant)
        + AGENT_WEIGHTS["aging"] * _score_aging(candidate, now)
        + AGENT_WEIGHTS["fresh_penalty"] * _score_fresh_penalty(candidate)
        + AGENT_WEIGHTS["size_fit"] * _score_size_fit(candidate)
    )


def _candidate_sort_key(candidate: dict, variant: Optional[Variant], now: datetime):
    """
    Fully deterministic ordering: every field used here is a property of the
    candidate's own computed geometry/score — never its position in the list
    _generate_candidates happened to build it in. That matters because a cashier
    typing "L=1200, W=550" vs "L=550, W=1200" for the identical physical piece
    makes _orientations() explore the same two (w,h)/(h,w) candidates either way,
    just in the opposite order — without this, an exact tie between two distinct,
    equally-good candidates (e.g. a horizontal split of orientation A vs a vertical
    split of orientation B, scoring identically) would resolve to whichever one
    happened to be generated first, silently flipping the chosen layout depending
    on which dimension the cashier typed first.

    Order: prefer an existing offcut over opening a fresh sheet FIRST — an offcut
    is already-sunk, otherwise-idle material, so using even part of it is better
    than leaving it idle and opening a new sheet, regardless of whether the sheet
    could place more total pieces at once (a sheet trivially "wins" on raw piece
    count just by being bigger; that shouldn't make the engine ignore usable
    material sitting in the offcut pool). Then maximize total pieces placed per
    event (across every order line, not just one shape) — satisfying more of the
    whole pool in one guillotine operation directly avoids the fragmentation this
    engine exists to prevent. Then the weighted agent score, then source area
    ascending (a small offcut beats an equally-scored large one — see
    SizeMatchAgent/_fulfill_pool for the primary "small offcuts first" behavior,
    this is only the residual tiebreak for candidates the tiering left tied).
    Remaining ties are broken by criteria intrinsic to the candidate (largest
    single remainder, then fewest total remainder pieces — less fragmentation)
    rather than insertion order.
    """
    score = _score_candidate(candidate, variant, now)
    prefer_offcut = 0 if candidate["source_kind"] == "offcut" else 1  # offcut always beats sheet
    tiebreak_id = candidate["source_id"] or 0
    source_area = candidate["source_w"] * candidate["source_h"]
    largest_remainder_area = max(
        (r["width"] * r["height"] for r in candidate["remainders"]), default=0.0
    )
    return (
        prefer_offcut, -len(candidate["placed"]), -score, source_area, tiebreak_id,
        -largest_remainder_area, len(candidate["remainders"]),
    )


OFFCUT_MATCH_TOLERANCE_MM = 1.0  # sizes within 1mm are "the same offcut" (absorbs unit-conversion float noise)


# ── Stock/offcut mutation primitives ────────────────────────────────────────────

def _lock_variant(db: Session, variant: Variant) -> Variant:
    return db.exec(select(Variant).where(Variant.variantId == variant.variantId).with_for_update()).first()


def _lock_product(db: Session, product: Product) -> Product:
    return db.exec(select(Product).where(Product.productId == product.productId).with_for_update()).first()


def _deduct_sheet_stock(db: Session, product: Product, variant: Optional[Variant], qty: int) -> None:
    if variant:
        variant = _lock_variant(db, variant)
        if variant.stock_quantity < qty:
            raise ValueError(
                f"Insufficient sheet stock for '{variant.name or product.name}'. "
                f"Available: {variant.stock_quantity}, requested: {qty}"
            )
        variant.stock_quantity -= qty
        db.add(variant)
        product = _lock_product(db, product)
        product.stock_quantity = max(0, (product.stock_quantity or 0) - qty)
        db.add(product)
    else:
        product = _lock_product(db, product)
        if product.stock_quantity < qty:
            raise ValueError(f"Insufficient sheet stock for '{product.name}'. Available: {product.stock_quantity}, requested: {qty}")
        product.stock_quantity -= qty
        db.add(product)


def _restore_sheet_stock(db: Session, product: Product, variant: Optional[Variant], qty: int) -> None:
    if variant:
        variant.stock_quantity += qty
        db.add(variant)
        product.stock_quantity = (product.stock_quantity or 0) + qty
        db.add(product)
    else:
        product.stock_quantity = (product.stock_quantity or 0) + qty
        db.add(product)


def _upsert_glass_offcut(db: Session, product: Product, variant: Optional[Variant], width: float, height: float,
                         status: str = "available", source_item_id: Optional[int] = None, pool_key: Optional[str] = None,
                         parent_piece=None, origin: str = ledger.ORIGIN_CUT_REMAINDER,
                         ledger_notes: Optional[str] = None, ledger_out: Optional[dict] = None,
                         ledger_item_id: Optional[int] = None) -> int:
    """Creates or increments a matching offcut row and returns its id — callers
    attach this to the remainder's audit record so later code (e.g. the cut
    preview's consolidation of same-session offcut chains) can tell whether a
    later event consumed a genuinely pre-existing offcut or one just created.

    Matches (and, when creating, tags) by `pool_key` rather than this exact
    variant — see core/inventory/poolKey.py — so a remainder from a 2440x1830mm
    sheet merges with one from a 2140x3660mm sheet of the same thickness/type.

    `source_item_id` tags which OrderItem's cutting job produced this remainder.
    On a merge into an existing row, it's overwritten to the newest contributor —
    biased toward surfacing a pending-source notice later rather than missing one
    (this is an advisory feature, not a strict guarantee; see _apply_candidate)."""
    if pool_key is None:
        pool_key = compute_pool_key(db, variant)

    stmt = select(Offcut).where(
        Offcut.product_id == product.productId,
        Offcut.status == status,
        Offcut.width.isnot(None),
        Offcut.height.isnot(None),
        Offcut.width >= width - OFFCUT_MATCH_TOLERANCE_MM, Offcut.width <= width + OFFCUT_MATCH_TOLERANCE_MM,
        Offcut.height >= height - OFFCUT_MATCH_TOLERANCE_MM, Offcut.height <= height + OFFCUT_MATCH_TOLERANCE_MM,
        Offcut.pool_key == pool_key,
        # An open window's remainder gets a row of its own, private until the window closes
        # (core/inventory/holdScope.py) — never merged into a public row.
        hold.same_scope(),
    ).with_for_update()
    existing = db.exec(stmt).first()
    if existing:
        existing.quantity += 1
        if source_item_id is not None:
            existing.source_item_id = source_item_id
        db.add(existing)
        row_id = existing.offcutId
    else:
        new_offcut = Offcut(
            product_id=product.productId,
            variant_id=variant.variantId if variant else None,
            pool_key=pool_key,
            width=width, height=height, length=0.0,
            quantity=1, status=status, source_item_id=source_item_id,
            held_by_order_id=hold.current_hold(),
        )
        db.add(new_offcut)
        db.flush()  # assign a real id immediately, not just on the next autoflush
        row_id = new_offcut.offcutId

    # Ledger: record this remainder as its own physical piece, parented to the
    # sheet/offcut it was guillotined out of (see _apply_candidate, which threads
    # `parent_piece` in). The pooled row above merges same-size pieces together;
    # the ledger keeps them distinguishable so a reversal can tell whose is whose.
    minted = ledger.mint_piece(
        db,
        product_id=product.productId,
        variant_id=variant.variantId if variant else None,
        pool_key=pool_key,
        geom=ledger.geom_2d(width, height),
        origin=origin,
        parent=parent_piece,
        # See inventoryService._upsert_offcut: a reversed item goes into the ledger only.
        produced_by_item_id=source_item_id if source_item_id is not None else ledger_item_id,
        offcut_row_id=row_id,
        is_scrap=(status == "scrap"),
        notes=ledger_notes,
    )
    if ledger_out is not None:
        ledger_out["piece_id"] = minted.piece_id if minted else None
    return row_id


def _find_glass_offcut(db: Session, product: Product, variant: Optional[Variant], width: float, height: float, status: str = "available", pool_key: Optional[str] = None) -> Optional[Offcut]:
    """Read side of _remove_glass_offcut, split out so a caller that needs to
    check several remainders before deciding whether to touch ANY of them
    (see _restore_one_source) can look them all up — locking each row against
    concurrent use — without mutating until it knows the full picture."""
    if pool_key is None:
        pool_key = compute_pool_key(db, variant)
    stmt = select(Offcut).where(
        Offcut.product_id == product.productId,
        Offcut.status == status,
        Offcut.width >= width - OFFCUT_MATCH_TOLERANCE_MM, Offcut.width <= width + OFFCUT_MATCH_TOLERANCE_MM,
        Offcut.height >= height - OFFCUT_MATCH_TOLERANCE_MM, Offcut.height <= height + OFFCUT_MATCH_TOLERANCE_MM,
        Offcut.pool_key == pool_key,
        hold.visible_to_scope(),
    ).order_by(hold.own_rows_first()).with_for_update()
    return db.exec(stmt).first()


def _remove_glass_offcut(db: Session, product: Product, variant: Optional[Variant], width: float, height: float,
                         status: str = "available", pool_key: Optional[str] = None,
                         remainder_piece_id: Optional[int] = None) -> bool:
    """Returns whether a matching remainder was actually found and removed —
    see _restore_one_source, which uses this to tell a fully-intact remainder
    (safe to restore the whole sheet it came from) apart from one a later cut
    already subdivided (nothing here to remove; the whole sheet can't come back)."""
    rem_piece = ledger.get_piece(db, remainder_piece_id)
    if rem_piece is not None and rem_piece.state != ledger.STATE_AVAILABLE:
        # The recorded piece isn't in the pool. A same-size row found by size would be some
        # OTHER piece: removing it would orphan that piece and retire one a later order holds.
        return False
    existing = None
    if rem_piece is not None and rem_piece.offcut_row_id:
        existing = db.exec(select(Offcut).where(Offcut.offcutId == rem_piece.offcut_row_id).with_for_update()).first()
    if existing is None:
        existing = _find_glass_offcut(db, product, variant, width, height, status, pool_key)
    if not existing:
        return False

    # Ledger: the remainder is being un-created because the sheet it came from is
    # being reassembled by an edit/cancel, so this piece stops existing entirely --
    # retired, not released back into the pool. Prefer the exact piece the original
    # cut recorded producing; fall back to the pooled row's oldest same-size sibling
    # only for legacy events that carry no piece id (see the 1D _remove_offcut).
    if rem_piece is None:
        rem_piece = ledger.claim_available_piece(db, existing, mint_if_missing=False)
    ledger.retire_piece(db, rem_piece, reason="remainder reversed by an order edit/cancel")

    if existing.quantity <= 1:
        safe_delete_offcut(db, existing)
    else:
        existing.quantity -= 1
        db.add(existing)
    return True


def _layout_remainder_rects(src_w: float, src_h: float, grid_w: float, grid_h: float, split: str) -> tuple:
    """The two ways to guillotine-cut a grid_w x grid_h occupied block (positioned
    at (0, 0)) out of a src_w x src_h rectangle, each leaving up to two positioned
    remainders (may be zero-area on one side — callers filter those out). The
    occupied block may hold 1+ pieces (see _grid_arrangements/_pack_rect_multi)."""
    if split == "horizontal":
        rect_a = {"x": 0.0, "y": grid_h, "width": src_w, "height": src_h - grid_h}
        rect_b = {"x": grid_w, "y": 0.0, "width": src_w - grid_w, "height": grid_h}
    else:  # vertical
        rect_a = {"x": grid_w, "y": 0.0, "width": src_w - grid_w, "height": src_h}
        rect_b = {"x": 0.0, "y": grid_h, "width": grid_w, "height": src_h - grid_h}
    return rect_a, rect_b


def _apply_candidate(db: Session, product: Product, variant: Optional[Variant], candidate: dict, item_id: Optional[int] = None, pool_key: Optional[str] = None) -> dict:
    """
    Consumes ONE source unit (an offcut row or one sheet) and returns
    {line_idx: event, ...} — one event per order line that got a piece from this
    source. candidate['placed'] may mix pieces from several different lines when
    they nest together (see _pack_rect_multi); exactly one line "owns" the actual
    stock/offcut consumption and the recorded final remainders
    (owns_consumption=True) — the others get owns_consumption=False events
    carrying only their own cuts, since the material they used is already fully
    accounted for by the owning event. Restoring a non-owning event is a no-op
    (see _restore_one_source) — safe because resolve/restore always operate on
    every line of one OrderItem together, so owner and non-owner events for the
    same physical source are always reversed in the same pass.

    `item_id` identifies the OrderItem this resolution is for (None for the
    manager-correction call sites, which operate on already-committed orders).
    Any new/merged remainder is tagged with it (Offcut.source_item_id) so a LATER
    consumer can tell whose still-unfinished cutting job it came from. Conversely,
    if THIS candidate consumes an existing offcut whose own source_item_id points
    to an item that hasn't been marked cut yet, every event produced here gets a
    `pending_source_notice` — advisory only, never blocks the resolution.
    """
    if pool_key is None:
        pool_key = compute_pool_key(db, variant)

    pending_source_notice = None
    # The physical piece being consumed, whichever kind of source this is. Every
    # remainder below is parented to it, which is the link a reversal walks to
    # decide whether this sheet can still be handed back whole.
    src_piece = None
    if candidate["source_kind"] == "offcut":
        locked = db.exec(select(Offcut).where(Offcut.offcutId == candidate["source_id"]).with_for_update()).first()
        if not locked or locked.quantity < 1:
            raise ValueError(f"Offcut #{candidate['source_id']} is no longer available")
        hold.assert_usable(locked)
        if locked.source_item_id:
            producing_item = db.get(OrderItem, locked.source_item_id)
            if producing_item and not producing_item.cutting_completed:
                order = db.get(Order, producing_item.order_id)
                customer_name = order.customer_name if order is not None else None
                pending_source_notice = {
                    "order_id": producing_item.order_id, "item_id": producing_item.item_id,
                    "order_no": order.order_no if order is not None else None,
                    "customer_name": customer_name,
                }
        # Ledger: pick which piece of this pooled row goes under the cutter, before
        # the row is decremented away and its geometry stops being readable.
        own = ledger.get_piece(db, candidate.get("own_piece_id"))
        if own is not None and own.state == ledger.STATE_AVAILABLE and own.offcut_row_id == locked.offcutId:
            src_piece = own  # the exact piece, not a same-size twin of it
        else:
            src_piece = ledger.claim_available_piece(db, locked)
        ledger.consume_piece(db, src_piece, item_id=item_id, cut_geom={
            "pieces": [{"width": p["width"], "height": p["height"]} for p in candidate["placed"]],
        })
        locked.quantity -= 1
        if locked.quantity == 0:
            safe_delete_offcut(db, locked)
        else:
            db.add(locked)
    else:
        _deduct_sheet_stock(db, product, variant, 1)
        # Ledger: a fresh sheet leaving stock is the ROOT of a new chain, so every
        # remainder cut from it -- at any depth, across any number of later orders --
        # hangs off one identifiable physical sheet.
        src_piece = ledger.mint_piece(
            db,
            product_id=product.productId,
            variant_id=variant.variantId if variant else None,
            pool_key=pool_key,
            geom=ledger.geom_2d(candidate["source_w"], candidate["source_h"]),
            origin=ledger.ORIGIN_STOCK_UNIT,
            produced_by_item_id=item_id,
            notes="whole sheet drawn from stock for a cut",
        )
        ledger.consume_piece(db, src_piece, item_id=item_id, cut_geom={
            "pieces": [{"width": p["width"], "height": p["height"]} for p in candidate["placed"]],
        })

    # An item re-cut by an edit whose glass is exactly its own already-cut piece, handed back by
    # the reversal just before, needs no cutting (see inventoryService.deduct_stock_for_order_item).
    from core.audit.opContext import current as _current_op, note_cut
    _op = _current_op()
    exact_own = (candidate["source_kind"] == "offcut" and not candidate["remainders"]
                 and len(candidate["placed"]) == 1 and _op is not None and src_piece is not None
                 and src_piece.piece_id in _op.returned_own_piece_ids())
    note_cut(item_id, exact_own)

    remainders_created = []
    for r in candidate["remainders"]:
        dims = (r["width"], r["height"])
        status = "scrap" if _is_scrap(dims, variant) else "available"
        rem_ledger: dict = {}
        offcut_id = _upsert_glass_offcut(db, product, variant, r["width"], r["height"], status, source_item_id=item_id,
                                        pool_key=pool_key, parent_piece=src_piece, ledger_out=rem_ledger)
        if _op is not None and src_piece is not None:
            _op.note_own_rest(src_piece.piece_id, rem_ledger.get("piece_id"))
        remainders_created.append({
            "width": r["width"], "height": r["height"], "status": status, "x": r["x"], "y": r["y"], "offcut_id": offcut_id,
            # Identity of this exact remainder, so a reversal retires it rather than
            # whichever same-size sibling the pooled row hands back first.
            "piece_id": rem_ledger.get("piece_id"),
            # CEO-configured popular_size_ranges (per-variant), not sales history —
            # see _meets_popular_threshold and the module docstring on why
            # ProtectPopularStockAgent (sales-history-driven) was removed.
            "is_popular": status == "available" and _meets_popular_threshold(dims, variant),
        })

    owner_line_idx = candidate["placed"][0]["line_idx"]
    cuts_by_line: dict = {}
    for piece in candidate["placed"]:
        cuts_by_line.setdefault(piece["line_idx"], []).append({
            "x": piece["x"], "y": piece["y"], "width": piece["width"], "height": piece["height"], "rotated": piece["rotated"],
        })

    group_id = uuid.uuid4().hex  # links owner + shared events from this one physical consumption
    events = {}
    for line_idx, cuts in cuts_by_line.items():
        is_owner = line_idx == owner_line_idx
        event = {
            "source": candidate["source_kind"],
            "offcut_id": candidate["source_id"],
            "offcut_width": candidate["source_w"],
            "offcut_height": candidate["source_h"],
            "cuts": cuts,
            "remainders_created": remainders_created if is_owner else [],
            "owns_consumption": is_owner,
            "group_id": group_id,
            # Exact identity of the sheet/offcut consumed -- the replacement for the
            # dimension matching _restore_one_source currently has to guess with.
            # Additive to offcut_sources; ignored by every existing reader.
            "source_piece_id": src_piece.piece_id if src_piece else None,
        }
        if pending_source_notice is not None:
            event["pending_source_notice"] = pending_source_notice
        events[line_idx] = event
    return events


def _pick_with_redirect(pool: list, variant: Optional[Variant], now: datetime, remainder_worth_protecting) -> dict:
    """Picks the best-scoring candidate from `pool` (_candidate_sort_key), then
    redirects to whichever OTHER candidate in the pool is the closest/snuggest
    fit for this cut (_score_size_fit, highest first) instead, if EITHER:
      a. the picked candidate is oversized for this cut by more than a
         comfortable margin (_creates_big_waste) — this is purely about how
         much of the source goes unused relative to the cut, so it applies
         regardless of what the resulting remainder happens to look like:
         even if that remainder coincidentally resembles the cut's own size
         (_remainder_basically_same_as_cut), the source itself was still far
         bigger than it needed to be; OR
      b. the picked candidate's remainder is worth protecting —
         `remainder_worth_protecting(candidate)` says so (sellability/CEO
         popular-range signal, varies by caller) — AND that remainder is
         meaningfully bigger than the cut itself, not just barely more
         (_remainder_basically_same_as_cut) — nothing distinct enough to
         protect otherwise.
    ...AND some other candidate actually exists in the pool to redirect to.
    Shared by every tier in _fulfill_pool so "prefer the closest offcut
    unless the picked one is fine as-is" is one rule, not three.
    """
    consolidated = min(pool, key=lambda c: _candidate_sort_key(c, variant, now))
    alternatives = [c for c in pool if c is not consolidated]
    worth_protecting = _creates_big_waste(consolidated) or (
        remainder_worth_protecting(consolidated)
        and not _remainder_basically_same_as_cut(consolidated)
    )
    if worth_protecting and alternatives:
        return min(alternatives, key=lambda c: (-_score_size_fit(c), _candidate_sort_key(c, variant, now)))
    return consolidated


def _fulfill_pool(db: Session, product: Product, variant: Optional[Variant], needs: list, full_w: float, full_h: float, strategy: dict = DEFAULT_STRATEGY, item_id: Optional[int] = None, pool_key: Optional[str] = None) -> dict:
    """Fulfils as much of the whole `needs` pool as possible from a single
    source, packing pieces from potentially several different order lines into
    it at once when they nest together (see _pack_rect_multi / _generate_candidates).
    Returns {line_idx: event, ...}; the caller loops with the updated pool if
    anything is still unmet afterward.

    Source selection is a hard two-tier split when this variant has CEO-configured
    popular_size_ranges, and falls back to the original sales-history-only
    behavior when it doesn't (see below):

      TIER 1 — small offcuts (too small to yield any of the pool's popular
      sizes, see _meets_popular_threshold): used up first, best fit - the
      biggest piece any of them can take goes to the smallest one that can
      take it (_clear_small_offcut). Only once NONE of the remaining small
      offcuts can help anymore (either consumed by earlier calls in this same
      resolution, or none of them fit what's left) does tier 2 get considered
      at all.

      TIER 2 — popular-or-larger offcuts: only reached once tier 1 is
      exhausted.

      Tier 2 (and the single pool when no ranges are set) picks its candidate with _pick_with_redirect:
      find the "consolidated" choice (whichever the normal weighted score/
      pieces-placed ranking would pick with no size preference at all), then
      reach past it for whichever OTHER candidate in the same tier is the
      closest/snuggest fit for this cut (_score_size_fit) instead, if BOTH:
        a. cutting the consolidated candidate would leave something worth
           protecting — either its remainder is still a good size to keep
           (tier 2: popular-or-larger via _remainder_meets_popular_threshold;
           tier 1 / no ranges configured: just non-scrap via
           _remainder_common_sellable) OR it would leave a large, mostly-
           unused chunk behind regardless of whether that chunk itself
           qualifies as "good" (_creates_big_waste — a source left with more
           than SNUB_WASTE_WIDTH_MM of unused width OR SNUB_WASTE_HEIGHT_MM
           of unused height beyond the cut is treated as wasteful to pick
           even though the leftover is technically usable stock, not scrap);
           AND
        b. that remainder is meaningfully bigger than the cut itself, not
           just barely more than the piece being cut
           (_remainder_basically_same_as_cut) — if it isn't, the offcut is
           basically being consumed whole anyway; AND
        c. some other offcut in the tier is actually available to take the
           cut instead.
      This is what makes two same-size cuts against a small offcut and a large
      offcut each claim one: the small, already-marginal offcut absorbs a cut
      it can only just fit, and the large offcut is only asked for what's left
      afterward, surviving as one large (easier to sell, less backlog)
      remainder instead of being grid-packed down into several. It's also why
      an oversized offcut loses to a closer-fitting one even when the
      oversized one's leftover would otherwise be perfectly "good" stock —
      leaving 90%+ of a source untouched for a comparatively tiny cut is
      itself the thing being avoided, not just scrap.

      No popular_size_ranges configured for this variant: tier 1 is always
      empty (nothing meets an unconfigured threshold), so every offcut is one
      pool using the tier-1 rule (_remainder_common_sellable + big-waste)
      above — there's no CEO signal yet for what counts as popular-or-larger.

      Only once no offcut fits at all (tier 1 and tier 2 both empty) is the
      fresh sheet used.
    Ties within a comparison still go through the full weighted score
    (_candidate_sort_key) — waste, sellability, aging, fresh-sheet avoidance,
    and size-fit all still apply.
    """
    if pool_key is None:
        pool_key = compute_pool_key(db, variant)

    candidates = _generate_candidates(db, product, variant, needs, full_w, full_h, strategy, pool_key)
    if not candidates:
        largest = max((n for n in needs if n["remaining"] > 0), key=lambda n: n["piece_w"] * n["piece_h"])
        raise ValueError(
            f"Cut {largest['piece_w']:.1f}x{largest['piece_h']:.1f}mm doesn't fit any offcut or the full sheet "
            f"({full_w:.1f}x{full_h:.1f}mm) for product '{product.name}'"
        )

    # An edit re-cutting glass that was already cut: this item's own pieces first, whatever the
    # rack holds. They are the glass in the cutter's hand; cutting another offcut instead puts
    # them back on the rack in the records only (order 984, which was a bar).
    own_rows = _own_returned_rows(db, item_id, any_item=False)
    own = [c for c in candidates if c["source_kind"] == "offcut" and c["source_id"] in own_rows]
    best = choose_candidate(own or candidates, variant, nairobi_now())
    if own:
        best = {**best, "own_piece_id": own_rows[best["source_id"]]}
    return _apply_candidate(db, product, variant, best, item_id, pool_key)


def choose_candidate(candidates: list, variant: Optional[Variant], now: datetime) -> dict:
    """Which source to cut next (see _fulfill_pool's docstring). Pure - no database writes."""
    offcut_candidates = [c for c in candidates if c["source_kind"] == "offcut"]
    if not offcut_candidates:
        return min(candidates, key=lambda c: _candidate_sort_key(c, variant, now))
    if not popular_ranges(variant):
        # No popular sizes set for this pool: every offcut is one pool, with only the
        # scrap-avoidance consolidation logic.
        return _pick_with_redirect(offcut_candidates, variant, now, lambda c: _remainder_common_sellable(c, variant))
    small = [c for c in offcut_candidates if not _meets_popular_threshold((c["source_w"], c["source_h"]), variant)]
    if small:
        return _clear_small_offcut(small, variant, now)
    # Only popular-or-larger offcuts can help: protect the ones whose leftover stays popular.
    return _pick_with_redirect(offcut_candidates, variant, now,
                               lambda c: _remainder_meets_popular_threshold(c, variant))


def _clear_small_offcut(small: list, variant: Optional[Variant], now: datetime) -> dict:
    """A small offcut - one that can't yield any of the pool's popular sizes - is what the shop
    finds hardest to sell, so while one can take a piece of this order it is used before any
    popular-size offcut or a sheet. In order:
      1. serve the BIGGEST piece any of them can take (a small offcut able to serve a big piece
         isn't spent on a tiny one);
      2. an offcut that gets USED UP (nothing usable left over) first - most pieces first, so
         two pieces that use one offcut up aren't split over two;
      3. otherwise the SMALLEST offcut that takes it (best fit), then the least glass left over.

    It used to pick by the general ranking - most pieces in one source, then a score that pays
    for every leftover 150mm or wider - which chose a long 351x1613 strip for two 350x524 panes
    (keeping 351x565) over a 560x700 offcut the two panes use up."""
    def biggest(c):
        return max(p["width"] * p["height"] for p in c["placed"])

    def unused(c):
        return c["source_w"] * c["source_h"] - sum(p["width"] * p["height"] for p in c["placed"])

    def used_up(c):
        return all(_is_scrap((r["width"], r["height"]), variant) for r in c["remainders"])

    return min(small, key=lambda c: (-round(biggest(c)), not used_up(c), -len(c["placed"]) if used_up(c) else 0,
                                     round(c["source_w"] * c["source_h"]), round(unused(c)),
                                     _candidate_sort_key(c, variant, now)))


# ── Public entry points ─────────────────────────────────────────────────────────

def _line_piece_dims_mm(line: dict) -> Optional[tuple]:
    meta = line.get("meta", {}) or {}
    l_val, w_val = meta.get("l"), meta.get("w")
    qty = int(line.get("qty", 0))
    if l_val is None or w_val is None or qty <= 0:
        return None
    cut_w, cut_h = _cut_dims_to_mm(float(l_val), float(w_val), meta.get("u", "mm"))
    if cut_w <= 0 or cut_h <= 0:
        return None
    return cut_w, cut_h, qty


def _resolve_with_strategy(db: Session, product: Product, variant: Optional[Variant], glass_cut_lines: list, strategy: dict, item_id: Optional[int] = None, pool_key: Optional[str] = None) -> dict:
    """
    Runs one full resolution pass of `glass_cut_lines` using a single fixed
    tie-break strategy — the actual packing engine. resolve_glass_cut_lines
    (below) calls this once per candidate strategy and keeps whichever result is
    best. All lines' remaining needs are pooled and resolved jointly (see
    _fulfill_pool/_pack_rect_multi): when a source gets opened for one line's
    pieces, other lines' pending pieces are also packed into it if they nest
    together — e.g. one line's 2 identical panes plus a different line's smaller
    panes sharing one sheet — rather than each line only ever getting to reuse
    whatever a fully-independent earlier line happened to leave over.

    Mutates each line dict in place, adding 'offcut_sources' — a list of
    consumption *events* (each covering 1+ physical pieces from one source,
    possibly shared with other lines — see _apply_candidate's owns_consumption),
    for restore-on-cancel. Returns comparison metrics: {"sheets_consumed",
    "total_scrap_area", "total_sellability_score", "total_remainder_pieces"}.
    total_sellability_score rewards strategies whose remainders land within a
    CEO-configured popular_size_range (see _meets_popular_threshold) — given a
    fixed number of sheets is needed to fit the pieces, this is what steers
    which SPECIFIC leftover shapes get produced, so the resulting offcuts are
    ones the CEO has said sell well, not just "small in total area."
    """
    full_w, full_h = _get_full_dims(variant)
    if pool_key is None:
        pool_key = compute_pool_key(db, variant)

    needs = []  # [{"line_idx", "piece_w", "piece_h", "remaining"}, ...]
    for idx, line in enumerate(glass_cut_lines):
        dims = _line_piece_dims_mm(line)
        if not dims:
            logger.warning(f"glass-cut line missing l/w or qty; skipping deduction: {line}")
            continue
        cut_w, cut_h, qty = dims
        needs.append({"line_idx": idx, "piece_w": cut_w, "piece_h": cut_h, "remaining": qty,
                      "new_only": wants_new_source(line)})

    sources_by_line = {idx: [] for idx in range(len(glass_cut_lines))}
    while any(n["remaining"] > 0 for n in needs):
        events_by_line = _fulfill_pool(db, product, variant, needs, full_w, full_h, strategy, item_id, pool_key)
        for line_idx, event in events_by_line.items():
            sources_by_line[line_idx].append(event)
        for n in needs:
            event = events_by_line.get(n["line_idx"])
            if event:
                n["remaining"] -= len(event["cuts"])

    for idx, line in enumerate(glass_cut_lines):
        line["offcut_sources"] = sources_by_line[idx]

    sheets_consumed = 0
    offcuts_consumed = 0
    small_offcuts_used = 0
    total_scrap_area = 0.0
    total_remainder_pieces = 0
    total_sellability_score = 0.0
    leftover_value = 0.0  # per source: its biggest leftover less its scrap (see _pack_result_key)
    has_ranges = bool(popular_ranges(variant))
    for events in sources_by_line.values():
        for e in events:
            if not e.get("owns_consumption", True):
                continue  # shared events don't independently consume/create anything
            if e["source"] == "sheet":
                sheets_consumed += 1
            else:
                offcuts_consumed += 1
                if has_ranges and not _meets_popular_threshold((e["offcut_width"], e["offcut_height"]), variant):
                    small_offcuts_used += 1
            biggest = 0.0
            for r in e.get("remainders_created", []):
                total_remainder_pieces += 1
                if r.get("status") == "scrap":
                    total_scrap_area += r["width"] * r["height"]
                    leftover_value -= r["width"] * r["height"]
                else:
                    biggest = max(biggest, r["width"] * r["height"])
                    if r.get("is_popular"):  # already computed via _meets_popular_threshold, see _apply_candidate
                        total_sellability_score += POPULAR_RANGE_BONUS
            leftover_value += biggest

    return {
        "sheets_consumed": sheets_consumed,
        "offcuts_consumed": offcuts_consumed,
        "small_offcuts_used": small_offcuts_used,
        "leftover_value": leftover_value,
        "total_scrap_area": total_scrap_area,
        "total_sellability_score": total_sellability_score,
        "total_remainder_pieces": total_remainder_pieces,
    }


@_pool_ranges_cached
def resolve_glass_cut_lines(db: Session, product: Product, variant: Optional[Variant], glass_cut_lines: list, item_id: Optional[int] = None) -> dict:
    """
    Batches all glass-cut lineItems belonging to one OrderItem together and
    resolves them jointly. Tries each heuristic in STRATEGIES (see "Packing
    strategies" above) inside a Postgres SAVEPOINT — so a losing trial's
    stock/offcut mutations are fully undone (ROLLBACK TO SAVEPOINT also releases
    any row locks it took, so it can't block the next trial or the final real
    run) — compares the full outcomes, and re-runs whichever strategy produced
    the best one (fewest sheets, then least scrap, then least fragmentation) for
    real. This is the same technique dedicated nesting tools rely on for better
    results: breadth of search over several heuristics, not one cleverer
    algorithm — see module docstring.

    `item_id` identifies the OrderItem these lines belong to — every remainder
    created gets tagged with it (Offcut.source_item_id), and any existing offcut
    consumed along the way gets checked for a still-pending producer, surfacing a
    `pending_source_notice` on the resulting event (see _apply_candidate). Pass
    None for call sites operating on already-committed orders (manager corrections).

    Returns an "optimization" summary — {"winning_strategy", "strategies_tried",
    "trials": [{"name", "sheets_consumed", "total_scrap_area", "total_remainder_pieces", "won"}, ...]}
    — so callers (currently the cut preview endpoint) can show that this search
    actually happened and what it found, not just apply it silently. Existing
    callers that ignore the return value (e.g. inventoryService.py, which only
    needs the offcut_sources mutated onto glass_cut_lines) are unaffected.
    """
    pool_key = compute_pool_key(db, variant)

    # Offcuts are always offered first, even when a new sheet has to be opened for the rest.
    # Leaving them whole and cutting everything from the sheet was tried (2026-09-30) and only
    # grew the offcut backlog: order 201 left its two returned offcuts unused and added two
    # more leftovers from the new sheet.
    #
    # A trial's database work is rolled back, but what it noted in the running operation (which
    # cuts reused their own already-cut piece - opContext.note_cut) lives in memory: put that
    # back too, or a losing trial decides whether the item goes back to the cutting queue.
    from core.audit.opContext import current as _current_op
    _op = _current_op()
    _precut = dict(_op.precut_items) if _op is not None else None

    trials = []
    for strategy in STRATEGIES:
        trial_lines = [{**line} for line in glass_cut_lines]
        savepoint = db.begin_nested()
        try:
            metrics = _resolve_with_strategy(db, product, variant, trial_lines, strategy, item_id, pool_key)
            trials.append((metrics, strategy))
        except ValueError:
            pass  # this strategy couldn't fulfil the pool at all — skip it
        finally:
            savepoint.rollback()
            if _op is not None:
                _op.precut_items = dict(_precut)

    if not trials:
        # No strategy could resolve the pool — re-run the baseline for real so it
        # raises its own informative ValueError instead of failing silently here.
        _resolve_with_strategy(db, product, variant, glass_cut_lines, DEFAULT_STRATEGY, item_id, pool_key)
        return {"winning_strategy": DEFAULT_STRATEGY["name"], "strategies_tried": 0, "trials": []}

    # Priority: fewest sheets (the dominant raw-material cost) > most small offcuts cleared
    # (with popular sizes set, using them up is the point) > the biggest leftover of each
    # source less its scrap - the same trade _pack_result_key makes within one source, or this
    # pick would undo it by preferring a strategy that avoided a sliver > least true scrap >
    # most popular-size leftovers > fewest remainder pieces (least fragmentation).
    best_metrics, best_strategy = min(
        trials, key=lambda t: (
            t[0]["sheets_consumed"], -t[0]["small_offcuts_used"], -round(t[0]["leftover_value"]),
            round(t[0]["total_scrap_area"]), -t[0]["total_sellability_score"], t[0]["total_remainder_pieces"],
        )
    )
    _resolve_with_strategy(db, product, variant, glass_cut_lines, best_strategy, item_id, pool_key)

    return {
        "winning_strategy": best_strategy["name"],
        "strategies_tried": len(trials),
        "trials": [
            {
                "name": strategy["name"],
                "sheets_consumed": metrics["sheets_consumed"],
                "offcuts_consumed": metrics["offcuts_consumed"],
                "small_offcuts_used": metrics["small_offcuts_used"],
                "total_scrap_area": metrics["total_scrap_area"],
                "total_sellability_score": metrics["total_sellability_score"],
                "total_remainder_pieces": metrics["total_remainder_pieces"],
                "won": strategy["name"] == best_strategy["name"],
            }
            for metrics, strategy in trials
        ],
    }


def restore_glass_cut_lines(db: Session, product: Product, variant: Optional[Variant], glass_cut_lines: list,
                            item_id: Optional[int] = None, decisions: Optional[list] = None,
                            line_refs: Optional[list] = None) -> None:
    """Reverses resolve_glass_cut_lines — restores stock/offcuts for an edited or cancelled order.

    `item_id` is the OrderItem being reversed, threaded down so the chain resolver
    never counts that item's own consumptions as blocking itself.

    `decisions` is POSITIONAL — one (physical_state, resolution) tuple per line in
    `glass_cut_lines`, in the same order. `glass_cut_lines` is a filtered subset of the
    item's lineItems (see inventoryService._restore_line_items), so its indices cannot be
    used to look a per-line confirmation up by line_idx."""
    from core.inventory import reversalPlan as rp

    pool_key = compute_pool_key(db, variant)

    def decision(idx):
        return decisions[idx] if decisions and idx < len(decisions) else (None, None)

    def ref(idx):
        return line_refs[idx] if line_refs and idx < len(line_refs) else None

    # WHETHER A SHEET HAS BEEN CUT IS A FACT ABOUT THE SHEET, NOT ABOUT A LINE.
    # _apply_candidate packs several lines' pieces onto one sheet: one line's event OWNS the
    # consumption (and its remainders), the rest are SHARED events carrying only their own
    # pieces, all tied by group_id. The operator answers per line, so they can say one line
    # is cut and another sharing the same sheet is not. That used to go wrong both ways:
    #   - owner "not cut", sharer "already cut": the sharer was skipped (shared events were a
    #     no-op) and the owner recombined the WHOLE sheet — stock gained a sheet that had in
    #     fact been cut (order 201, 5mm O/w Blue)
    #   - every line "already cut": only the owner's pieces were credited, so each sharing
    #     line's pieces vanished from the books
    # So: if ANY line on a sheet is already cut, the sheet is cut. It is never recombined;
    # every line's pieces go back to the pool (a line not yet cut is still uncut material of
    # at least that size, so it returns to the pool too) and the remainders stay where they are.
    cut_groups = set()
    for idx, line in enumerate(glass_cut_lines):
        if decision(idx)[0] == rp.PHYS_ALREADY_CUT:
            for src in line.get("offcut_sources") or []:
                if src.get("group_id"):
                    cut_groups.add(src["group_id"])

    # Undone LAST-IN-FIRST-OUT. A later cut is often cut out of an earlier cut's remainder
    # (qty 2 of 1.8 off a 6.0 bar: the second 1.8 comes out of the first one's 4.2). Undone in
    # the order they were made, the first cut finds its remainder still held by the second, so
    # an UNCUT bar comes back as two offcuts instead of one bar to stock. Undoing the second
    # cut first releases that remainder, and the first then recombines the whole bar.
    for idx, line in reversed(list(enumerate(glass_cut_lines))):
        phys_state, phys_resolution = decision(idx)
        for src in reversed(line.get("offcut_sources") or []):
            if src.get("group_id") in cut_groups:
                # Keep this line's own resolution if it was the one answered "already cut";
                # a line on a cut sheet that was not itself cut yet goes back to the pool.
                res = phys_resolution if phys_state == rp.PHYS_ALREADY_CUT else rp.RES_RETURN_TO_POOL
                if not src.get("owns_consumption", True):
                    _credit_shared_pieces(db, product, variant, src, res, pool_key, item_id,
                                          line_ref=ref(idx))
                    continue
                _restore_one_source(db, product, variant, src, pool_key, item_id=item_id,
                                    physical_state=rp.PHYS_ALREADY_CUT, resolution=res,
                                    line_ref=ref(idx))
                continue
            _restore_one_source(db, product, variant, src, pool_key, item_id=item_id,
                                physical_state=phys_state, resolution=phys_resolution,
                                line_ref=ref(idx), group_lines=_group_lines(glass_cut_lines, src))


def _group_lines(lines: list, src: dict) -> list:
    """Every event (from any line of this item) on the same physical sheet as `src`."""
    gid = src.get("group_id")
    if not gid:
        return [src]
    return [s for line in lines for s in (line.get("offcut_sources") or []) if s.get("group_id") == gid]


def _returned(line_ref, piece, kind, label):
    from core.audit.opContext import current as current_op
    op = current_op()
    if op is not None:
        op.add_returned(line_ref, piece, kind, label)


def _credit_shared_pieces(db: Session, product: Product, variant: Optional[Variant], src: dict,
                          resolution: Optional[str], pool_key: str,
                          item_id: Optional[int] = None, line_ref: Optional[str] = None) -> None:
    """Return a SHARED event's own pieces to the pool, for a sheet that has been cut.

    A shared event owns no consumption — the sheet and its remainders belong to the owning
    event, which retires the sheet on its own pass. What only this event knows about is its
    own line's pieces, so those are credited here; otherwise they drop out of the books.
    """
    from core.inventory import reversalPlan as rp

    if resolution == rp.RES_CUSTOMER_RETAINED:
        return
    parent = ledger.get_piece(db, src.get("source_piece_id"))
    for piece in src.get("cuts", []):
        w, h = piece.get("width"), piece.get("height")
        if not w or not h:
            continue
        status = "scrap" if (resolution == rp.RES_SCRAP or _is_scrap((w, h), variant)) else "available"
        out: dict = {}
        _upsert_glass_offcut(db, product, variant, w, h, status, pool_key=pool_key,
                             parent_piece=parent, origin=ledger.ORIGIN_RESTORE_CREDIT,
                             ledger_notes="already cut (shared sheet) — this line's own piece",
                             ledger_out=out, ledger_item_id=item_id)
        _returned(line_ref, ledger.get_piece(db, out.get("piece_id")), "own", f"{w:.0f}x{h:.0f}mm - the cut piece")


def _restore_one_source(db: Session, product: Product, variant: Optional[Variant], src: dict,
                        pool_key: Optional[str] = None, item_id: Optional[int] = None,
                        physical_state: Optional[str] = None,
                        resolution: Optional[str] = None,
                        line_ref: Optional[str] = None,
                        group_lines: Optional[list] = None) -> None:
    if not src.get("owns_consumption", True):
        # A "shared" event — this line's pieces came from a sheet/offcut another
        # line in this same OrderItem owns the consumption for. That owning event
        # is always restored in the same pass (resolve/restore always operate on
        # every glass-cut line of one OrderItem together — see module docstring),
        # so undoing it already reverses this line's share of the material. Nothing
        # to do here; defaults to True for older event shapes that predate this field.
        return

    if pool_key is None:
        pool_key = compute_pool_key(db, variant)

    # Phase 2: for events recorded since the ledger existed, whether the sheet can
    # actually come back whole is decided by walking the piece chain rather than
    # looking for same-size offcuts in the pool. Pre-ledger events fall through to the
    # size-matching path below, unchanged.
    from core.inventory import offcutResolver as resolver
    from core.inventory.inventoryService import (
        _drop_pooled_unit_for_piece,
        _return_pooled_unit_for_piece,
    )

    from core.inventory import reversalPlan as rp

    rev = resolver.resolve_source(db, src, item_id=item_id, is_2d=True,
                                  physical_state=physical_state, resolution=resolution)
    if not rev.is_legacy:
        if rev.reversible:
            for p in rev.remainder_pieces:
                if p.state != ledger.STATE_AVAILABLE:
                    continue  # a leftover already deleted by hand - nothing in the pool
                _drop_pooled_unit_for_piece(db, product, variant, p, pool_key)
                ledger.retire_piece(db, p, item_id=item_id,
                                    reason="remainder reversed by an order edit/cancel")
            if rev.kind == resolver.KIND_FULL_UNIT:
                _restore_sheet_stock(db, product, variant, 1)
                # Back in stock as a whole sheet, so it was never really drawn — retire
                # the root piece rather than releasing it into the offcut pool, which
                # would double-count it against stock_quantity.
                ledger.retire_piece(db, rev.source_piece, item_id=item_id,
                                    reason="whole sheet returned to stock by an edit/cancel")
            else:
                _return_pooled_unit_for_piece(db, product, variant, rev.source_piece, pool_key)
                ledger.release_piece(db, rev.source_piece, item_id=item_id,
                                     reason="order edit/cancel restored this cut")
                _returned(line_ref, rev.source_piece, "source",
                          f"{rev.source_piece.width:.0f}x{rev.source_piece.height:.0f}mm offcut this cut came from")
        elif (physical_state == rp.PHYS_NOT_CUT and not rev.retire_source
              and rejoin_uncut_2d(db, product, variant, src, group_lines or [src], rev, pool_key,
                                  item_id, line_ref)):
            # Never cut, but a later order has cut into this sheet's leftovers: the uncut glass
            # is put back together with the untouched leftovers along the cuts never made.
            pass
        else:
            # Either part of this sheet is committed to a later live order, or the operator
            # confirmed the glass has already been cut. Only the piece(s) THIS line cut can
            # come back, hanging off the same sheet.
            #
            # NOTE this also applies to source == "offcut". The old code restored a consumed
            # offcut unconditionally; when a later order has already cut into the remainder
            # that double-counts, because the parent offcut comes back whole AND the later
            # order keeps its own piece of it.
            if rev.retire_source:
                # The cutter has run, so the source piece physically no longer exists. Its
                # remainders are left alone — those are real pieces on the floor.
                ledger.retire_piece(db, rev.source_piece, item_id=item_id,
                                    reason=f"{ledger.ALREADY_CUT_REASON} — {rev.detail}")
            if rev.kind != resolver.KIND_NO_CREDIT:
                for piece in src.get("cuts", []):
                    w, h = piece.get("width"), piece.get("height")
                    if not w or not h:
                        continue
                    status = ("scrap" if (rev.credit_as_scrap or _is_scrap((w, h), variant))
                              else "available")
                    out: dict = {}
                    _upsert_glass_offcut(db, product, variant, w, h, status, pool_key=pool_key,
                                        parent_piece=rev.source_piece,
                                        origin=ledger.ORIGIN_RESTORE_CREDIT,
                                        ledger_notes=f"partial credit — {rev.detail}",
                                        ledger_out=out, ledger_item_id=item_id)
                    is_cut = physical_state == rp.PHYS_ALREADY_CUT
                    _returned(line_ref, ledger.get_piece(db, out.get("piece_id")),
                              "own" if is_cut else "uncut",
                              f"{w:.0f}x{h:.0f}mm - {'the cut piece' if is_cut else 'this cut'}")
        return

    if src.get("source") == "offcut":
        # Restore the consumed offcut piece — correct regardless of what
        # happened to the remainder(s) it produced afterwards, same as the
        # 1D case (see restore_specific_offcut_sources in inventoryService.py).
        oc_id = src.get("offcut_id")
        existing = db.get(Offcut, oc_id) if oc_id else None
        if existing:
            existing.quantity += 1
            db.add(existing)
        else:
            db.add(Offcut(
                product_id=product.productId,
                variant_id=variant.variantId if variant else None,
                pool_key=pool_key,
                width=src.get("offcut_width"), height=src.get("offcut_height"),
                length=0.0, quantity=1, status="available",
            ))
        # No ledger bookkeeping in this branch: it is only reached for an event with no
        # recorded piece identity, so there is nothing to release. _remove_glass_offcut
        # below still retires whatever piece the pooled row can offer, best-effort.
        for r in src.get("remainders_created", []):
            _remove_glass_offcut(db, product, variant, r["width"], r["height"], r.get("status", "available"), pool_key,
                                 remainder_piece_id=r.get("piece_id"))
    else:
        # "sheet": this line consumed a whole fresh sheet, producing its own
        # cut piece(s) plus these remainders (up to 2, from the guillotine
        # split). Restoring the whole sheet is only valid if EVERY remainder
        # it produced is still fully intact — if a later (still-live) order
        # has already cut into one, part of the sheet is legitimately
        # committed elsewhere and there's no whole sheet left to give back.
        # Look all of them up first (without mutating) so a miss on the
        # second one can't leave the first already removed for a restore
        # we then decide not to do.
        remainders = src.get("remainders_created", [])
        found_rows = []
        all_intact = True
        for r in remainders:
            row = _find_glass_offcut(db, product, variant, r["width"], r["height"], r.get("status", "available"), pool_key)
            if row is None:
                all_intact = False
                break
            found_rows.append(row)

        if all_intact:
            _restore_sheet_stock(db, product, variant, 1)
            recorded_ids = [r.get("piece_id") for r in remainders]
            for row, rec_id in zip(found_rows, recorded_ids):
                # Ledger: this remainder stops existing -- the sheet it came out of is
                # going back to stock whole. found_rows is built in `remainders` order
                # (see the loop above), so each row pairs with the piece id recorded
                # for it; legacy events have none and fall back to the pooled row.
                rem_piece = ledger.get_piece(db, rec_id)
                if rem_piece is None:
                    rem_piece = ledger.claim_available_piece(db, row, mint_if_missing=False)
                ledger.retire_piece(db, rem_piece, reason="remainder reversed by an order edit/cancel")
                if row.quantity <= 1:
                    safe_delete_offcut(db, row)
                else:
                    row.quantity -= 1
                    db.add(row)
        else:
            # Leave whatever remainders are still there untouched (they're
            # still legitimately available, independent of this cancel/edit)
            # and give back only the piece(s) THIS line itself cut.
            for piece in src.get("cuts", []):
                w, h = piece.get("width"), piece.get("height")
                if not w or not h:
                    continue
                status = "scrap" if _is_scrap((w, h), variant) else "available"
                _upsert_glass_offcut(db, product, variant, w, h, status, pool_key=pool_key,
                                    origin=ledger.ORIGIN_RESTORE_CREDIT,
                                    ledger_notes="partial credit (legacy event): the sheet was already subdivided")


@_pool_ranges_cached
def apply_manual_glass_selection(db: Session, product: Product, variant: Optional[Variant], cut_l: float, cut_w: float, unit: str, forced_offcut_id: Optional[int] = None) -> dict:
    """
    Backend hook for a future cashier-override UI (the 2D analogue of
    OffcutSelectorModal.jsx). Resolves ONE cut, forced to a specific existing
    offcut if forced_offcut_id is given (raises if it doesn't fit); otherwise
    falls back to the automatic agent-scored pick. Unlike the 1D system, a 2D
    piece can't be spliced together from multiple offcuts, so there's no
    multi-source blending here — one cut comes from exactly one source. Goes
    through the same pool-based path as resolve_glass_cut_lines, just with a
    pool of exactly one need, so it behaves identically to a single-piece line.
    """
    cut_w_mm, cut_h_mm = _cut_dims_to_mm(cut_l, cut_w, unit)
    full_w, full_h = _get_full_dims(variant)
    pool_key = compute_pool_key(db, variant)
    needs = [{"line_idx": 0, "piece_w": cut_w_mm, "piece_h": cut_h_mm, "remaining": 1}]
    candidates = _generate_candidates(db, product, variant, needs, full_w, full_h, pool_key=pool_key)

    if forced_offcut_id is not None:
        candidates = [c for c in candidates if c["source_kind"] == "offcut" and c["source_id"] == forced_offcut_id]
        if not candidates:
            raise ValueError(f"{ledger.row_name(db, forced_offcut_id)} doesn't fit a {cut_w_mm:.1f}x{cut_h_mm:.1f}mm cut")

    if not candidates:
        raise ValueError(
            f"Cut {cut_w_mm:.1f}x{cut_h_mm:.1f}mm doesn't fit any offcut or the full sheet "
            f"({full_w:.1f}x{full_h:.1f}mm) for product '{product.name}'"
        )

    now = nairobi_now()
    best = min(candidates, key=lambda c: _candidate_sort_key(c, variant, now))
    return _apply_candidate(db, product, variant, best, pool_key=pool_key)[0]


@_pool_ranges_cached
def resolve_replacement_pieces(db: Session, product: Product, variant: Optional[Variant], pieces: list,
                               forced_offcut_id: Optional[int] = None, sheets_only: bool = False,
                               item_id: Optional[int] = None) -> list:
    """
    Manager-facing correction for a "the cutter missed" scenario: one or more
    delivered pieces never actually came out of their recorded source, so a
    replacement source has to supply them instead. `pieces` is a flat list of
    (width_mm, height_mm) tuples — already mm, taken straight from a cutting
    event's own `cuts` entries, no unit conversion needed.

    Groups identical dims into one pool and runs the exact same multi-source
    loop resolve_glass_cut_lines/_resolve_with_strategy uses (repeatedly
    calling _fulfill_pool until every piece is placed) — so if one replacement
    can't hold everything, a second is opened automatically, and whatever THAT
    leaves behind is handled by the same remainder-upsert path every other cut
    already goes through. No bespoke recursion needed.

    If forced_offcut_id is given, the first pass is restricted to that offcut
    (raises if none of the pieces fit it); any pieces still unplaced after that
    fall through to normal auto-resolution — same forced-then-fallback shape as
    the 1D apply_manual_cut_selection. Uses DEFAULT_STRATEGY only (no 5-way
    strategy search), consistent with apply_manual_glass_selection.

    `sheets_only` (the manager chose "New sheet") takes every piece from fresh sheets,
    whatever offcuts would fit.

    `item_id` is the order item the pieces are for: the ledger records it as holding the
    material taken, and new leftovers are tagged with it (see _apply_candidate).

    Performs real DB mutations (offcut decrement/sheet deduction, new remainder
    upserts) via _apply_candidate — the caller controls whether this rides the
    outer transaction (confirm) or gets rolled back (preview).
    """
    full_w, full_h = _get_full_dims(variant)
    pool_key = compute_pool_key(db, variant)

    groups: dict = {}
    for width, height in pieces:
        key = (round(float(width), 3), round(float(height), 3))
        groups[key] = groups.get(key, 0) + 1
    needs = [
        {"line_idx": idx, "piece_w": w, "piece_h": h, "remaining": qty}
        for idx, ((w, h), qty) in enumerate(groups.items())
    ]

    events = []
    forced_pending = forced_offcut_id is not None
    while any(n["remaining"] > 0 for n in needs):
        if forced_pending:
            candidates = _generate_candidates(db, product, variant, needs, full_w, full_h, pool_key=pool_key)
            candidates = [c for c in candidates if c["source_kind"] == "offcut" and c["source_id"] == forced_offcut_id]
            if not candidates:
                raise ValueError(f"{ledger.row_name(db, forced_offcut_id)} doesn't fit any of the corrected pieces")
            now = nairobi_now()
            best = min(candidates, key=lambda c: _candidate_sort_key(c, variant, now))
            events_by_line = _apply_candidate(db, product, variant, best, item_id, pool_key=pool_key)
            forced_pending = False
        elif sheets_only:
            candidates = [c for c in _generate_candidates(db, product, variant, needs, full_w, full_h, pool_key=pool_key)
                          if c["source_kind"] == "sheet"]
            if not candidates:
                raise ValueError(f"The missed piece(s) don't fit a full sheet ({full_w:.0f}x{full_h:.0f}mm)")
            now = nairobi_now()
            best = min(candidates, key=lambda c: _candidate_sort_key(c, variant, now))
            events_by_line = _apply_candidate(db, product, variant, best, item_id, pool_key=pool_key)
        else:
            events_by_line = _fulfill_pool(db, product, variant, needs, full_w, full_h, item_id=item_id, pool_key=pool_key)

        for event in events_by_line.values():
            events.append(event)
        for n in needs:
            event = events_by_line.get(n["line_idx"])
            if event:
                n["remaining"] -= len(event["cuts"])

    return events


@_pool_ranges_cached
def correct_glass_offcut_event(
    db: Session, product: Product, variant: Optional[Variant], event: dict, new_remainders: list,
    failed_cut_indices: Optional[list] = None, forced_offcut_id: Optional[int] = None,
    sibling_events: Optional[dict] = None, owner_line_idx: Optional[int] = None,
    force_new_sheet: bool = False, assignments=None, item_id: Optional[int] = None,
) -> dict:
    """
    Manager-facing correction for a single owning offcut_sources event: physical
    cutting sometimes produces a different remainder than the system predicted
    (a crack, a chip, a measurement error) — handled by reversing exactly the
    remainders this event recorded (same call _restore_one_source makes) and
    re-applying the manager-supplied replacement list.

    Separately, one or more delivered cuts may have been missed entirely (the
    piece never actually came out of its source) — normally that's one of
    THIS event's own `cuts`, addressed by a plain int index into it (the
    original, single-line shape). But when the physical sheet was joint-packed
    across several of this OrderItem's cut-lines (see _apply_candidate's
    owns_consumption/group_id), the other lines' pieces live in their own
    non-owning "stub" events — invisible to this event's own `cuts` — so a
    missed cut there can't be addressed that way. Pass `sibling_events`
    ({line_idx: event}, one entry per OTHER line sharing this event's
    group_id) and `owner_line_idx` (this event's own line) to make those
    reachable too: a failed_cut_indices entry may then also be a
    {"line_idx", "cut_idx"} dict addressing any line in the group (owner
    included), not just a bare int against this event.

    For each flagged cut, it's removed from wherever it actually lives (this
    event or a sibling's) and resolve_replacement_pieces finds (or is told,
    via forced_offcut_id) a replacement source for it. This event's own
    `source`/`offcut_id` (what THIS source actually consumed/left behind) is
    otherwise untouched.

    Returns {"before", "after", "replacement_events", "replacement_events_by_line"}
    — before/after describe the remainder correction (as before),
    replacement_events is the flat (possibly empty) list of new
    offcut_sources-shaped entries a caller ignoring joint-packing can just
    append to this event's own lineItem, and replacement_events_by_line groups
    the same entries by which line's missed piece(s) they actually replace
    (falling back to owner_line_idx, or the sentinel "__owner__" if that
    wasn't given, when a replacement can't be traced to one specific line —
    e.g. two different lines both flagged an identically-sized missed cut).
    """
    from core.inventory.cutCorrection import assignment_map, resolve_assigned

    if "cuts" not in event or "remainders_created" not in event:
        raise ValueError("This cutting event isn't a correctable 2D glass-cut event")
    if not event.get("owns_consumption", True):
        raise ValueError("This event doesn't own the consumption for its source — correct the owning event instead")

    pool_key = compute_pool_key(db, variant)
    before = list(event["remainders_created"])

    for size in new_remainders:
        width = float(size.get("width", 0))
        height = float(size.get("height", 0))
        if width <= 0 or height <= 0:
            raise ValueError(f"Corrected remainder dimensions must be positive (got {width}x{height})")

    # A leftover a later sale has already cut is no longer this event's to change: it stays as
    # recorded and must come back unchanged in new_remainders (the correction screen pre-fills
    # it). Removing it by size and adding it back used to put glass another order had already
    # cut back into the pool - or, with a same-size offcut in the pool, retire the later
    # order's piece and orphan that offcut.
    new_remainders, kept = _keep_used_leftovers(db, before, new_remainders)

    # The exact recorded pieces are retired, not whichever same-size sibling the pooled row
    # hands back first; the corrected pieces hang off the same source and carry their ids, so
    # a later edit/cancel (or "never used") of this event can still follow the chain.
    for r in before:
        if any(k is r for k in kept):
            continue
        _remove_glass_offcut(db, product, variant, r["width"], r["height"], r.get("status", "available"), pool_key,
                             remainder_piece_id=r.get("piece_id"))
    source_piece = ledger.get_piece(db, event.get("source_piece_id"))

    after = [dict(k) for k in kept]
    for size in new_remainders:
        width = float(size["width"])
        height = float(size["height"])
        status = size.get("status") or ("scrap" if _is_scrap((width, height), variant) else "available")
        rem_ledger: dict = {}
        offcut_id = _upsert_glass_offcut(db, product, variant, width, height, status, pool_key=pool_key,
                                        parent_piece=source_piece, origin=ledger.ORIGIN_CORRECTION,
                                        ledger_notes="remainder corrected by a manager", ledger_out=rem_ledger)
        after.append({"width": width, "height": height, "status": status, "offcut_id": offcut_id,
                      "piece_id": rem_ledger.get("piece_id")})

    event["remainders_created"] = after

    replacement_events = []
    replacement_events_by_line = {}
    if failed_cut_indices:
        owner_key = owner_line_idx if owner_line_idx is not None else "__owner__"
        events_by_line = dict(sibling_events or {})
        events_by_line[owner_key] = event

        # Normalize every entry to (line_key, cut_idx) — a bare int keeps its
        # original meaning ("one of THIS event's own cuts"); a {line_idx,
        # cut_idx} dict addresses a specific line's own participating event.
        refs = []
        for fc in failed_cut_indices:
            if isinstance(fc, dict):
                li = fc["line_idx"]
                if li not in events_by_line:
                    raise ValueError(f"Line {li} isn't part of this cutting event's group")
                refs.append((li, fc["cut_idx"]))
            else:
                refs.append((owner_key, fc))

        by_line_idxs: dict = {}
        for li, ci in refs:
            cuts = events_by_line[li].get("cuts", [])
            if not (0 <= ci < len(cuts)):
                raise ValueError(f"Invalid cut index/indices for this event: {ci}")
            by_line_idxs.setdefault(li, set()).add(ci)

        failed_pieces = []
        assigned_pieces = []  # per-piece choices (see cutCorrection.resolve_assigned)
        chosen = assignment_map(assignments)
        default = "new" if force_new_sheet else (str(int(forced_offcut_id)) if forced_offcut_id is not None else "auto")
        origin_by_dims_queue: dict = {}
        for li, idxs in by_line_idxs.items():
            cuts = events_by_line[li]["cuts"]
            for ci in sorted(idxs):
                w, h = cuts[ci]["width"], cuts[ci]["height"]
                failed_pieces.append((w, h))
                line_no = owner_line_idx if li == "__owner__" else li
                assigned_pieces.append({"line": li, "width": w, "height": h,
                                        "source": chosen.get((line_no, ci), default)})
                # Sorted (not raw w/h) — a replacement source may place the
                # same physical piece in the OTHER orientation than it was
                # originally cut in (see _pack_rect_multi's own orientation
                # choice), which would otherwise silently break this lookup.
                key = tuple(sorted((round(float(w), 3), round(float(h), 3))))
                origin_by_dims_queue.setdefault(key, []).append(li)
            events_by_line[li]["cuts"] = [c for i, c in enumerate(cuts) if i not in idxs]

        if chosen:
            replacement_events, replacement_events_by_line = resolve_assigned(db, product, variant, assigned_pieces,
                                                                              item_id=item_id)
        else:
            replacement_events = resolve_replacement_pieces(db, product, variant, failed_pieces, forced_offcut_id,
                                                            sheets_only=force_new_sheet, item_id=item_id)
            replacement_events_by_line = attribute_replacements(replacement_events, origin_by_dims_queue, owner_key)

    return {
        "before": before, "after": after,
        "replacement_events": replacement_events,
        "replacement_events_by_line": replacement_events_by_line,
    }


def _keep_used_leftovers(db: Session, before: list, new_remainders: list) -> tuple:
    """Split off the recorded leftovers that are no longer in the pool. Returns (the rest of
    new_remainders, the records kept as they are).

      - cut by a later order: it must appear unchanged (either orientation) in the manager's
        list, and is kept as recorded - otherwise the correction is refused;
      - deleted by hand in Offcut Management: kept as recorded if still listed unchanged (never
        brought back into the pool), dropped from the record if not.
    Available leftovers, and pre-ledger ones with no piece id, are left to the caller."""
    rest, kept = list(new_remainders), []
    for r in before:
        piece = ledger.get_piece(db, r.get("piece_id"))
        if piece is None or piece.state == ledger.STATE_AVAILABLE:
            continue
        dims = sorted((float(r["width"]), float(r["height"])))
        match = next((s for s in rest if all(abs(a - b) <= OFFCUT_MATCH_TOLERANCE_MM for a, b in
                                             zip(dims, sorted((float(s["width"]), float(s["height"])))))), None)
        if match is not None:
            rest.remove(match)
            kept.append(r)
        elif piece.state == ledger.STATE_CONSUMED:
            from core.ordering.visibility import order_label
            who = order_label(db, piece.consumed_by_order_id) if piece.consumed_by_order_id else "a later sale"
            raise ValueError(f"The {r['width']:.0f}x{r['height']:.0f}mm leftover was already cut by {who}, so it "
                             "can't be changed here. Leave it as it is, or correct that order's cut first.")
    return rest, kept


def attribute_replacements(replacement_events: list, origin_by_dims_queue: dict, fallback) -> dict:
    """Which line's missed piece(s) each replacement event supplies. `origin_by_dims_queue`
    maps a sorted (w, h) key to the queue of line keys that missed a piece of that size."""
    replacement_events_by_line: dict = {}
    for rep_event in replacement_events:
        rep_cuts = rep_event.get("cuts") or []
        if not rep_cuts:
            continue
        # Every cut within one replacement event shares one dims key (see
        # resolve_replacement_pieces) — attribute the whole event to
        # whichever origin line queued the FIRST of those pieces, and
        # consume that many entries off the queue so a later event of the
        # same dims (e.g. a second replacement source opened for
        # overflow) doesn't get attributed to the same origin again.
        key = tuple(sorted((round(float(rep_cuts[0]["width"]), 3), round(float(rep_cuts[0]["height"]), 3))))
        queue = origin_by_dims_queue.get(key, [])
        origin_line = queue[0] if queue else fallback
        del queue[:len(rep_cuts)]
        replacement_events_by_line.setdefault(origin_line, []).append(rep_event)
    return replacement_events_by_line



# ── Glass that was never cut: put it back together along the cuts never made ──────────
#
# When a glass line is confirmed NOT cut but a later order has already cut into one of the
# sheet's leftovers, the sheet can't come back whole - but the uncut glass is still attached
# to whatever parts of the sheet nobody has touched. Which parts is a matter of geometry:
# the cut layout is a guillotine layout (every cut runs edge to edge of the piece it splits),
# so it forms a tree of straight cuts. A cut can be "unmade" exactly when nothing on either
# side of it has been taken away; anything a later order took had to be cut out, so every
# cut above it in the tree was really made. Merging bottom-up along that tree gives the
# pieces that physically exist - never more glass than is there, never an L-shape.
#
# Order 182's 4mm sheet (1830x2440): its half (1830x1220) and 457x830 were never cut, order
# 201 took the 1373x1220 block, the 457x390 strip was untouched -> 1830x1220 + 457x1220.

_EPS = 1.0  # mm


class _Leaf:
    __slots__ = ("x", "y", "w", "h", "free", "piece", "uncut")

    def __init__(self, x, y, w, h, free, piece=None, uncut=False):
        self.x, self.y, self.w, self.h = float(x), float(y), float(w), float(h)
        self.free, self.piece, self.uncut = free, piece, uncut


def _split(rect, leaves):
    """Find an edge-to-edge cut of `rect` that no leaf crosses. Returns (a, b) leaf groups."""
    x0, y0, w, h = rect
    for axis in ("x", "y"):
        cuts = set()
        for lf in leaves:
            for v in ((lf.x, lf.x + lf.w) if axis == "x" else (lf.y, lf.y + lf.h)):
                lo, hi = (x0, x0 + w) if axis == "x" else (y0, y0 + h)
                if lo + _EPS < v < hi - _EPS:
                    cuts.add(round(v, 1))
        for c in sorted(cuts):
            a, b, ok = [], [], True
            for lf in leaves:
                start, size = (lf.x, lf.w) if axis == "x" else (lf.y, lf.h)
                if start + size <= c + _EPS:
                    a.append(lf)
                elif start >= c - _EPS:
                    b.append(lf)
                else:
                    ok = False
                    break
            if ok and a and b:
                if axis == "x":
                    return (x0, y0, c - x0, h), a, (c, y0, x0 + w - c, h), b
                return (x0, y0, w, c - y0), a, (x0, c, w, y0 + h - c), b
    return None


def _free_regions(rect, leaves, out):
    """Maximal regions of the guillotine tree whose leaves are all free. False if the leaves
    do not form a guillotine tiling of `rect` (then nothing is merged - see caller)."""
    if all(lf.free for lf in leaves):
        out.append((rect, leaves))
        return True
    if len(leaves) == 1:
        return True
    parts = _split(rect, leaves)
    if parts is None:
        return False
    ra, la, rb, lb = parts
    return _free_regions(ra, la, out) and _free_regions(rb, lb, out)


def _sheet_layout(db: Session, src: dict, group_srcs: list, item_id: Optional[int]):
    """Leaves of one consumed sheet/offcut: this item's cuts (uncut, free) and the source's
    leftovers (free if still in the pool, otherwise taken). None if positions are missing or
    the leaves don't tile the source."""
    from core.inventory import offcutResolver as resolver

    sw, sh = src.get("offcut_width"), src.get("offcut_height")
    if not sw or not sh:
        return None
    leaves = []
    for ev in group_srcs:
        for c in ev.get("cuts") or []:
            if c.get("x") is None or c.get("y") is None:
                return None
            leaves.append(_Leaf(c["x"], c["y"], c["width"], c["height"], True, uncut=True))
    for r in src.get("remainders_created") or []:
        if r.get("x") is None or r.get("y") is None:
            return None
        piece = ledger.get_piece(db, r.get("piece_id"))
        # A leftover only deleted by hand is still glass on this sheet if nothing was cut
        # (see offcutResolver.vanished_leftover); one another order took is not.
        free = piece is not None and (piece.state == ledger.STATE_AVAILABLE
                                      or resolver.vanished_leftover(db, piece))
        leaves.append(_Leaf(r["x"], r["y"], r["width"], r["height"], free, piece=piece))
    area = sum(lf.w * lf.h for lf in leaves)
    if abs(area - float(sw) * float(sh)) > max(1.0, 0.001 * float(sw) * float(sh)):
        return None
    return (0.0, 0.0, float(sw), float(sh)), leaves


def _rejoin_plan(db: Session, src: dict, group_srcs: list, item_id: Optional[int]):
    layout = _sheet_layout(db, src, group_srcs, item_id)
    if layout is None:
        return None
    rect, leaves = layout
    regions: list = []
    if not _free_regions(rect, leaves, regions):
        return None
    # Only regions that contain this item's uncut glass change anything.
    return [(r, lvs) for r, lvs in regions if any(lf.uncut for lf in lvs)]


def rejoin_uncut_2d(db, product, variant, src, group_srcs, rev, pool_key, item_id, line_ref) -> bool:
    """A sheet confirmed NOT cut, part of which a later order has taken (see above).
    Returns False when the layout can't be reconstructed (no stored positions on an old cut,
    or they don't tile the sheet) - the caller then credits the uncut pieces one by one."""
    from core.inventory.inventoryService import _drop_pooled_unit_for_piece

    plan = _rejoin_plan(db, src, group_srcs, item_id)
    if plan is None:
        return False
    if any(hold.held_elsewhere(db, lf.piece) for _, leaves in plan for lf in leaves):
        # Part of the untouched sheet is an open sale window's private remainder: never merge
        # into it (that window gives it back when it closes). Credit the pieces one by one.
        return False
    outputs = []
    for (x, y, w, h), leaves in plan:
        parts = [lf.piece for lf in leaves if lf.piece is not None]
        merged = len(leaves) > 1
        status = "scrap" if _is_scrap((w, h), variant) else "available"
        for part in parts:
            if part.state == ledger.STATE_AVAILABLE:   # a hand-deleted leftover has no unit left
                _drop_pooled_unit_for_piece(db, product, variant, part, pool_key)
        out: dict = {}
        _upsert_glass_offcut(
            db, product, variant, w, h, status, pool_key=pool_key, parent_piece=rev.source_piece,
            origin=ledger.ORIGIN_REJOIN if merged else ledger.ORIGIN_RESTORE_CREDIT,
            ledger_out=out, ledger_item_id=item_id,
            ledger_notes=("rejoined along cuts never made: " +
                          " + ".join(f"{lf.w:.0f}x{lf.h:.0f}" for lf in leaves)) if merged
                         else "never cut - returned as it is",
        )
        new_piece = ledger.get_piece(db, out.get("piece_id"))
        if parts:
            ledger.join_into(db, parts, new_piece, item_id=item_id,
                             reason="glass confirmed not cut - rejoined with the untouched part of the sheet")
        label = (f"{w:.0f}x{h:.0f}mm = " + " + ".join(f"{lf.w:.0f}x{lf.h:.0f}" for lf in leaves)) if merged \
            else f"{w:.0f}x{h:.0f}mm - never cut"
        _returned(line_ref, new_piece, "joined" if merged else "uncut", label)
        outputs.append(f"{w:.0f}x{h:.0f}")
    # The source sheet no longer exists as one piece; its material now lives in the outputs
    # and in whatever later orders took.
    ledger.retire_piece(db, rev.source_piece, item_id=item_id,
                        reason=ledger.NOT_CUT_REASON + "uncut glass rejoined as " + ", ".join(outputs))
    return True


def preview_rejoin_2d(db, src, item_id) -> list:
    """Labels of the pieces a 'not cut' answer would give back for this sheet - the same
    computation rejoin_uncut_2d applies, without writing anything. [] = can't reconstruct."""
    from entities.orderItems import OrderItem as _OI

    item = db.get(_OI, item_id) if item_id else None
    group = [src]
    if item is not None and src.get("group_id"):
        group = [e for line in (item.details or {}).get("lineItems") or []
                 for e in (line.get("offcut_sources") or []) if e.get("group_id") == src["group_id"]]
    plan = _rejoin_plan(db, src, group, item_id)
    if plan is None:
        return []
    return [(f"{w:.0f}x{h:.0f}mm (" + " + ".join(f"{lf.w:.0f}x{lf.h:.0f}" for lf in lvs) + ")")
            if len(lvs) > 1 else f"{w:.0f}x{h:.0f}mm" for (x, y, w, h), lvs in plan]
