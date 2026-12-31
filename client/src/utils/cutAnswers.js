/**
 * Cut-answer helpers shared by the confirmation dialog, the calculators (edit mode) and the
 * Correct-answers dialog. An answer for one cut line:
 *   { physicalState: 'not_cut' | 'already_cut', resolution, laterCuts: { "<item_id>": state },
 *     reportsWrong: ["<item_id>", …] }
 * reportsWrong: the items answered "not cut" although they were reported cut - the line's own or
 * a later cut's - where the operator confirmed that the report was wrong (another order then goes
 * back on the cutting queue).
 */

const isWrong = (answer, itemId) => (answer?.reportsWrong || []).includes(String(itemId));

/** Is this "not cut" against that order's own cutting report, and not confirmed yet? */
export function disputesReport(laterCut, answer) {
    return !!laterCut.reported_at && answer?.laterCuts?.[String(laterCut.item_id)] === 'not_cut'
        && !isWrong(answer, laterCut.item_id);
}

/** Is "not cut" against this order's own cutting report, and not confirmed yet? */
export function disputesOwnReport(line, answer) {
    return !!line.reported_at && !line.not_cut_refused && answer?.physicalState === 'not_cut'
        && !isWrong(answer, line.item_id);
}

/** The answer with the line's own cut chosen. */
export function withOwnCut(line, answer, state) {
    return {
        ...answer,
        physicalState: state,
        resolution: state === 'already_cut' ? (line.default_resolution || 'return_to_pool') : null,
        laterCuts: { ...(answer?.laterCuts || {}) },
        // A new choice is a new question: an earlier confirmation doesn't carry over.
        reportsWrong: (answer?.reportsWrong || []).filter(x => x !== String(line.item_id)),
    };
}

/** The answer with one later cut's state chosen. */
export function withLaterCut(answer, itemId, state) {
    const id = String(itemId);
    return {
        physicalState: answer?.physicalState ?? null,
        resolution: answer?.resolution ?? null,
        laterCuts: { ...(answer?.laterCuts || {}), [id]: state },
        reportsWrong: (answer?.reportsWrong || []).filter(x => x !== id),
    };
}

/** The answer with "that report was wrong" confirmed for one item: the line's own or a later cut's. */
export function withReportWrong(answer, itemId) {
    return { ...answer, reportsWrong: [...new Set([...(answer?.reportsWrong || []), String(itemId)])] };
}

/**
 * All the answers once one line is answered. Lines cut from the same physical sheet (same
 * sheet_group, always lines of one item) are one piece of glass, so they take ONE answer:
 * answering any of them answers all, and so does confirming that the report was wrong.
 */
export function withLineAnswer(lines, answers, ref, value) {
    const group = lines.find(l => l.line_ref === ref)?.sheet_group;
    const next = { ...(answers || {}), [ref]: value };
    if (!group) return next;
    lines.filter(l => l.sheet_group === group && l.line_ref !== ref).forEach(l => {
        const prev = next[l.line_ref] || {};
        const answeredNow = id => id === String(l.item_id) || id in (value.laterCuts || {});
        next[l.line_ref] = {
            ...prev,
            physicalState: value.physicalState,
            resolution: value.physicalState === 'already_cut' ? (l.default_resolution || 'return_to_pool') : null,
            laterCuts: { ...(prev.laterCuts || {}), ...(value.laterCuts || {}) },
            reportsWrong: [...new Set([...(value.reportsWrong || []), ...(prev.reportsWrong || []).filter(id => !answeredNow(id))])],
        };
    });
    return next;
}

/** Is this line fully answered - its own cut and every later cut from the same material? */
export function lineAnswered(line, answer) {
    if (!answer?.physicalState || answer.physicalState === 'unknown') return false;
    // A correction recorded this cut as made: the server refuses "not cut" for it.
    if (answer.physicalState === 'not_cut' && line.not_cut_refused) return false;
    if (disputesOwnReport(line, answer)) return false;
    return (line.later_cuts || []).every(lc => {
        const v = answer.laterCuts?.[String(lc.item_id)];
        if (v === 'not_cut') return !lc.not_cut_refused && !disputesReport(lc, answer);
        return v === 'already_cut';
    });
}

export function answersComplete(lines, answers) {
    return (lines || []).every(l => lineAnswered(l, answers?.[l.line_ref]));
}

/** The API payload for a set of answers, limited to the given lines. */
export function answersPayload(lines, answers) {
    const payload = {};
    (lines || []).forEach(l => {
        const a = answers?.[l.line_ref];
        if (!a?.physicalState) return;
        payload[l.line_ref] = {
            physicalState: a.physicalState,
            resolution: a.physicalState === 'already_cut' ? (a.resolution || 'return_to_pool') : null,
            laterCuts: { ...(a.laterCuts || {}) },
            reportsWrong: [...(a.reportsWrong || [])],
        };
    });
    return payload;
}

// offcut_selection too: reopening an item and closing it must not read as a change. A pick-only
// change is still a change to the server, which then asks at checkout instead.
const IGNORED_LINE_KEYS = new Set(['offcut_sources', 'stock_sources', '_resolved_as_2d', 'voided_sources', 'rate', 'total', 'label', 'offcut_selection']);

function canonical(value) {
    if (Array.isArray(value)) return value.map(canonical);
    if (value && typeof value === 'object') {
        const out = {};
        Object.keys(value).sort().forEach(k => { out[k] = canonical(value[k]); });
        return out;
    }
    return value;
}

/** Mirrors orderService._stock_signature for the parts a calculator controls. */
export function stockSignature(lineItems, variantId) {
    const lines = (lineItems || []).map(line => {
        if (!line || typeof line !== 'object') return line;
        const keep = {};
        Object.entries(line).forEach(([k, v]) => { if (!IGNORED_LINE_KEYS.has(k)) keep[k] = v; });
        if (keep.meta && typeof keep.meta === 'object') {
            const drop = new Set(['rateSqFt']);
            if (keep.type === 'sheet-half') ['l', 'w', 'u'].forEach(k => drop.add(k));
            const meta = {};
            Object.entries(keep.meta).forEach(([k, v]) => { if (!drop.has(k)) meta[k] = v; });
            keep.meta = meta;
        }
        return canonical(keep);
    });
    return JSON.stringify({ v: variantId ?? null, l: lines });
}
