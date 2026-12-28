import { shopDay } from './dates.js';

// Shared formatters/themes for rendering offcut_sources — used by both the
// printed worksheet (ReceiptPage, always black-on-white for thermal print)
// and the manager-facing order review screen (OrderSummaryPage, dark theme).

// dim/dimWeight: thermal printers render gray, normal-weight text too faint to
// read — the receipt theme uses solid black + bold so "dim" only means
// "secondary", not "hard to print".
// strong: primary dimension numbers (source size, cut size) — deliberately
// distinct from `dim` (waste/stock annotations) so the two can't be confused
// at a glance.
export const RECEIPT_THEME = { border: '#000', dim: '#000', label: 'inherit', dimWeight: 700, strong: '#000', warn: '#000' };
export const REVIEW_THEME = { border: 'rgba(255,255,255,0.12)', dim: '#94a3b8', label: '#64748b', dimWeight: 400, strong: '#e2e8f0', warn: '#fbbf24' };

export const fmtLen = (n) => {
    const num = parseFloat(n);
    if (isNaN(num)) return '0ft';
    return `${(Math.round(num * 100) / 100).toString()}ft`;
};

export const fmtMm = (n) => {
    const num = parseFloat(n);
    if (isNaN(num)) return '0mm';
    return `${Math.round(num)}mm`;
};

// What a physical piece is called, on worksheets and screens alike: its own number, which it
// keeps for life. The stock row's number (offcut_id) is no name for a piece - every piece of
// one size shares it, and it is used again for other pieces - so it only stands in for cuts
// recorded before pieces were numbered.
export const pieceName = (pieceId, offcutId) => (pieceId ? `Piece #${pieceId}` : `Offcut #${offcutId}`);
export const sourceName = (src) => pieceName(src.source_piece_id, src.offcut_id);

const mm = (w, h) => { const c = canonicalWH(Number(w), Number(h)); return `${Math.round(c.wide)}×${Math.round(c.narrow)}`; };

/** The uncut sheet a glass cut's part is still a part of (`physical` of its source). */
export const wholeSheetName = (ph) => (ph.kind === 'new_sheet' ? 'new sheet' : pieceName(ph.piece_id));

/** What the cutter does with it before the cuts drawn below. */
export const wholeSheetText = (ph, w, h) => {
    const keep = (ph.keep || []).filter(k => k.status !== 'scrap').map(k => `${mm(k.width, k.height)} #${k.piece_id}`);
    const waste = (ph.keep || []).filter(k => k.status === 'scrap').map(k => mm(k.width, k.height));
    return [`Take ${ph.kind === 'new_sheet' ? 'a new sheet' : wholeSheetName(ph)}, ${mm(ph.width, ph.height)}. Cut the ${mm(w, h)} below off it first.`,
        keep.length && `Keep ${keep.join(', ')}.`, waste.length && `Waste ${waste.join(', ')}.`].filter(Boolean).join(' ');
};

const eachSource = (items) => (items || []).flatMap(i => (i.details?.lineItems || []).flatMap(li => li.offcut_sources || []));

/** Why a worksheet printed at the sale is out of date, for the cuts still to be made, in one
 * sentence; null when it isn't. An edit or correction of this order changed its cuts, or another
 * order that shares a bar or sheet with it was changed ("not cut") and the piece to fetch is
 * another one now (server: sourceNotice.py, `physical.because_order_no`). */
export const worksheetChange = (order) => {
    const own = order?.orderNo ?? order?.orderId;
    const others = [...new Set(eachSource(order?.items).map(s => s.physical?.because_order_no))].filter(n => n && n !== own);
    const reasons = [
        order?.worksheetChangedAt && `the order was changed on ${shopDay(order.worksheetChangedAt)}`,
        others.length > 0 && `order${others.length > 1 ? 's' : ''} #${others.join(', #')} ${others.length > 1 ? 'were' : 'was'} changed`,
    ].filter(Boolean);
    return reasons.length ? `Worksheet changed: ${reasons.join(', and ')}.` : null;
};

// The pieces in one stock row, the one used first in front: "Piece #41, #57 +3".
export const pieceNames = (pieceIds, offcutId, max = 3) => {
    const ids = pieceIds || [];
    if (!ids.length) return pieceName(null, offcutId);
    const more = ids.length > max ? ` +${ids.length - max}` : '';
    return `Piece ${ids.slice(0, max).map(id => `#${id}`).join(', ')}${more}`;
};

// Canonicalizes a sheet/offcut's own two dimensions so the longer side is
// always presented as "width" — both in text ("1650 x 1022mm", never
// "1022 x 1650mm" for the identical physical piece) and in a diagram (drawn
// wide, never tall). `transposed` tells a diagram whether it must swap x/y
// (and width/height) on everything it draws, so cuts/remainders stay
// geometrically correct inside the now width-first frame.
export const canonicalWH = (w, h) => {
    const transposed = h > w;
    return { wide: transposed ? h : w, narrow: transposed ? w : h, transposed };
};

// Groups pieces within one event by identical (width, height, rotated) — a
// recursively-packed event can mix orientations (e.g. 3 pieces one way + 1
// rotated into the leftover space), so it's no longer safe to assume every
// cut in an event shares the same size.
export const groupCuts = (cuts) => {
    const groups = [];
    (cuts || []).forEach(c => {
        const existing = groups.find(g => g.width === c.width && g.height === c.height && g.rotated === c.rotated);
        if (existing) existing.count += 1;
        else groups.push({ width: c.width, height: c.height, rotated: c.rotated, count: 1 });
    });
    return groups;
};

// Groups a single OrderItem's glass (2D) cut-lines' offcut_sources by the
// physical sheet-opening event that produced them (server-side group_id —
// see glassOffcutService._apply_candidate's owns_consumption/group_id docs),
// so lines that were joint-packed onto ONE sheet render as ONE combined
// cutting instruction — cuts and remainders pooled together — instead of
// splitting back into per-line fragments where only the "owning" line ever
// carries the real remainders. Mirrors what the pre-confirmation dry-run
// preview already shows for an in-progress cart (server-side
// _consolidate_preview_events), just applied to an already-placed order.
//
// Returns [{ ownerLineIdx, ownerEventIdx, mergedSrc, cutOrigins }, ...] — one
// per distinct physical sheet actually touched. `mergedSrc` is ready to hand
// straight to <CuttingInstructions sources={[mergedSrc]} />. `cutOrigins` is
// parallel to `mergedSrc.cuts`: cutOrigins[i] = {lineIdx, cutIdx} says which
// ORIGINAL cut-line piece `i` belongs to, and that piece's own index within
// that line's un-merged event.cuts — enough for a correction UI to flag a
// missed cut against the right line even when it isn't the line that owns
// the recorded consumption. 1D (profile/bar) sources aren't part of this
// joint-packing feature and are left out entirely — render those per-line,
// as before.
export const groupJointGlassSources = (lineItems) => {
    const groups = new Map();
    (lineItems || []).forEach((li, lineIdx) => {
        (li.offcut_sources || []).forEach((ev, eventIdx) => {
            if (!('cuts' in ev)) return;
            const key = ev.group_id || `single-${lineIdx}-${eventIdx}`;
            if (!groups.has(key)) groups.set(key, []);
            groups.get(key).push({ lineIdx, eventIdx, ev });
        });
    });

    return Array.from(groups.values()).map(members => {
        const owner = members.find(m => m.ev.owns_consumption !== false) || members[0];
        const cuts = [];
        const cutOrigins = [];
        members.forEach(({ lineIdx, ev }) => {
            (ev.cuts || []).forEach((c, cutIdx) => {
                cuts.push(c);
                cutOrigins.push({ lineIdx, cutIdx });
            });
        });
        return {
            ownerLineIdx: owner.lineIdx,
            ownerEventIdx: owner.eventIdx,
            cutOrigins,
            mergedSrc: { ...owner.ev, cuts, remainders_created: owner.ev.remainders_created || [] },
        };
    });
};
