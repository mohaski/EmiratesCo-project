// The rules every sales calculator follows for a product's attributes (Color, Length,
// Thickness...): the cashier picks each one by hand. Nothing is pre-selected by chance - a
// "first in the list" value nobody looked at was the source of many wrong sales. Two
// exceptions: an attribute with a single possible value (nothing to choose), and one the CEO
// switched to "Pre-select in Sales" for that product (Manage Variants), which opens on the
// value the CEO chose - and goes blank, never another value, when other choices rule it out.
//
// `picks` maps attribute -> chosen value; an unset value (undefined/null/'') means "not
// chosen yet". `keys` are the attributes the calculator shows, in its display order.

export const isSet = v => v !== undefined && v !== null && v !== '';

// Variants that agree with every value chosen so far (unchosen attributes don't narrow).
export const consistentVariants = (variants, picks) =>
    (variants || []).filter(v =>
        Object.entries(picks || {}).every(([k, val]) => !isSet(val) || v.attributes?.[k] === val));

// Attributes still to be chosen: unchosen ones that some still-possible variant has a value
// for. One no remaining variant has is not asked for - e.g. Spray paint's Type once White
// (sold without a Type) is chosen.
export const missingPicks = (variants, keys, picks) => {
    const possible = consistentVariants(variants, picks);
    return keys.filter(k => !isSet(picks?.[k]) && possible.some(v => isSet(v.attributes?.[k])));
};

// The variant the picks name, or null while anything is unchosen or nothing matches. Never
// the first partial match: that quoted (and cut) a variant nobody picked.
export const pickedVariant = (variants, keys, picks) => {
    if (missingPicks(variants, keys, picks).length > 0) return null;
    return consistentVariants(variants, picks)
        .find(v => keys.every(k => isSet(picks?.[k]) || !isSet(v.attributes?.[k]))) || null;
};

// Attributes every variant has with the same one value: nothing to choose, so filled in.
export const onlyChoices = (variants, keys) => {
    const out = {};
    if (!variants?.length) return out;
    keys.forEach(k => {
        const values = new Set(variants.map(v => v.attributes?.[k]));
        if (values.size === 1) {
            const [only] = values;
            if (isSet(only)) out[k] = only;
        }
    });
    return out;
};

// The values the CEO switched on for pre-selection (product.defaultAttributes: attribute ->
// value; an attribute absent there must be picked), limited to `keys` minus `excluded`. Some
// products hold a malformed value there (a list): treated as nothing switched on.
export const presetPicks = (defaults, keys, excluded = () => false) => {
    const out = {};
    if (!defaults || typeof defaults !== 'object' || Array.isArray(defaults)) return out;
    keys.forEach(k => {
        if (!excluded(k) && typeof defaults[k] === 'string' && isSet(defaults[k])) out[k] = defaults[k];
    });
    return out;
};

// Fills each still-blank attribute that has a preset with that preset, when some variant has
// it together with what is already chosen. Never anything but the preset itself. Returns the
// same object when nothing was filled.
export const fillPresets = (variants, keys, picks, presets) => {
    let next = picks;
    keys.forEach(k => {
        const val = presets?.[k];
        if (!isSet(val) || isSet(next?.[k])) return;
        if (consistentVariants(variants, { ...next, [k]: val }).length > 0) next = { ...next, [k]: val };
    });
    return next;
};

// Clicking a chip. Clicking the chosen one again un-chooses it. Choosing a value drops any
// earlier pick that no variant has together with it, so that attribute gets chosen again
// instead of being swapped for another value behind the cashier's back.
export const applyPick = (variants, picks, key, value) => {
    if (picks?.[key] === value) {
        const next = { ...picks };
        delete next[key];
        return next;
    }
    const next = { [key]: value };
    Object.entries(picks || {}).forEach(([k, val]) => {
        if (k === key || !isSet(val)) return;
        if (consistentVariants(variants, { ...next, [k]: val }).length > 0) next[k] = val;
    });
    return next;
};

// Picks after the product's variants changed under them (a stock refresh, a variant
// removed): each pick is kept only while some variant still has it together with the
// picks kept before it. Returns the same object when nothing had to go.
export const settlePicks = (variants, keys, picks) => {
    const kept = {};
    let dropped = false;
    keys.forEach(k => {
        const val = picks?.[k];
        if (!isSet(val)) return;
        if (consistentVariants(variants, { ...kept, [k]: val }).length > 0) kept[k] = val;
        else dropped = true;
    });
    if (!dropped) return picks;
    // Keep anything outside `keys` as it was - it isn't this check's to judge.
    const next = { ...picks };
    keys.forEach(k => { if (isSet(picks?.[k]) && !(k in kept)) delete next[k]; });
    return next;
};

// What a reopened item was sold as, when its picks weren't stored: its variant's attributes.
export const savedVariantPicks = (variants, variantId) => {
    if (variantId == null) return null;
    const v = (variants || []).find(x => String(x.variantId ?? x.id) === String(variantId));
    return v?.attributes ? { ...v.attributes } : null;
};
