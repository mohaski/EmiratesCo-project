// Request fields for the offcut corrections (see SourceCorrectionFields and the server's
// CorrectOffcutRequest / CorrectProfileOffcutRequest).

/** The single-choice request fields a source token maps to:
 * 'auto' | 'new' | 'original:<k>' (part k of the never-used source) | an offcut id. */
export const choiceFields = (choice) => {
    const token = String(choice);
    return {
        forced_offcut_id: /^\d+$/.test(token) ? parseInt(token, 10) : null,
        force_new_source: token === 'new',
        use_original: token.startsWith('original:'),
        original_part: token.startsWith('original:') ? parseInt(token.split(':')[1], 10) || 0 : 0,
    };
};

const partOk = (p, is2d) => is2d ? parseFloat(p.width) > 0 && parseFloat(p.height) > 0 : parseFloat(p.length) > 0;

/** `parts`: the usable parts of a damaged source, [{width, height}] or [{length}]. */
export const remeasureValid = (fate, parts, is2d) => fate !== 'remeasure' || (parts.length > 0 && parts.every(p => partOk(p, is2d)));

export const remeasurePayload = (fate, parts, is2d) => fate !== 'remeasure' ? null : parts.map(p => (is2d
    ? { width: parseFloat(p.width), height: parseFloat(p.height) }
    : { length: parseFloat(p.length) }));

/** Per-piece choices for the request: only the pieces given something other than the best fit. */
export const assignmentsPayload = (assign) => Object.entries(assign)
    .filter(([, token]) => token && token !== 'auto')
    .map(([key, source]) => {
        const [line_idx, cut_idx] = key.split(':').map(Number);
        return { line_idx, cut_idx, source };
    });

/** The length a replacement cut from a NEW bar should leave, or null when there is nothing to
 * confirm (it comes from an offcut, or uses the bar up). `event`: the preview's replacement. */
export const plannedNewBarLeftover = (event) =>
    (event?.source === 'full_bar' && event.remainder_created > 0.01 ? event.remainder_created : null);

/** The manager's answer about that leftover for the request, or null while it isn't complete.
 * `planned` goes along so the server refuses an answer about another replacement. */
export const newBarLeftoverPayload = ({ planned, state, length }) => {
    if (!planned || !state) return null;
    if (state !== 'measured') return { state, planned };
    const measured = parseFloat(length);
    return measured > 0 && measured <= planned + 0.01 ? { state, planned, length: measured } : null;
};
