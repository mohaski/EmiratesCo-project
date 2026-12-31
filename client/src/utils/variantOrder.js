// One fixed order for a product's variants wherever they are laid out as cards to pick from
// (Stock Control's Restock and Add Offcuts). The server sends variants in no particular
// order - a restock rewrites the row and could move it - and the words in a variant's name
// follow however its attributes were stored ("21ft - White" on one product, "White - 21ft"
// on the next), so the same card sat in a different place from one product, or one visit,
// to the next.
//
// The order matches the Sales calculators: Color first, in the sales page's colour order;
// Length longest first; other numbers smallest first; words A-Z.
import { PROFILE_COLORS } from './colors.js';

// How a variant is named in Stock Control. A product with no distinguishing attributes has
// one variant with an empty name - that is called "Standard" (an empty label read as
// "nothing selected").
export const variantLabel = (v) => v.name || Object.values(v.attributes || {}).join(' - ') || 'Standard';

const isSet = (x) => x !== undefined && x !== null && x !== '';
export const isColorKey = (key) => /^colou?r$/i.test(key);
const COLOR_RANK = PROFILE_COLORS.map(c => c.name.toLowerCase());
const firstNumber = (s) => {
    const m = String(s).match(/\d+(?:\.\d+)?/);
    return m ? parseFloat(m[0]) : NaN;
};

export function compareValues(key, a, b) {
    const A = String(a), B = String(b);
    if (isColorKey(key)) {
        const rA = COLOR_RANK.indexOf(A.toLowerCase()), rB = COLOR_RANK.indexOf(B.toLowerCase());
        if (rA !== rB) return (rA === -1 ? Infinity : rA) - (rB === -1 ? Infinity : rB);
    } else {
        const nA = firstNumber(A), nB = firstNumber(B);
        if (!isNaN(nA) && !isNaN(nB) && nA !== nB) return /^length$/i.test(key) ? nB - nA : nA - nB;
    }
    return A.localeCompare(B, undefined, { numeric: true, sensitivity: 'base' });
}

// The attributes these variants actually use, in the order they are laid out: Color first,
// Dimensions last, the rest in the product's own attribute order (then A-Z).
export function attributeOrder(variants = [], applicable = []) {
    const present = new Set();
    variants.forEach(v => Object.entries(v.attributes || {}).forEach(([k, x]) => { if (isSet(x)) present.add(k); }));
    const band = (k) => (isColorKey(k) ? 0 : /^dimensions$/i.test(k) ? 2 : 1);
    const pos = (k) => { const i = (applicable || []).indexOf(k); return i === -1 ? Infinity : i; };
    return [...present].sort((a, b) => band(a) - band(b) || (pos(a) - pos(b)) || a.localeCompare(b));
}

// Sorted by each attribute in turn; a variant without a value for an attribute comes after
// those with one. Ties keep the variant id order, so nothing moves between visits.
export function sortVariants(variants = [], keys = attributeOrder(variants)) {
    return [...variants].sort((x, y) => {
        for (const k of keys) {
            const a = x.attributes?.[k], b = y.attributes?.[k];
            if (!isSet(a) || !isSet(b)) {
                if (isSet(a) !== isSet(b)) return isSet(a) ? -1 : 1;
                continue;
            }
            const c = compareValues(k, a, b);
            if (c) return c;
        }
        return (x.id ?? x.variantId ?? 0) - (y.id ?? y.variantId ?? 0);
    });
}

export const orderedVariants = (product) =>
    sortVariants(product?.variants || [], attributeOrder(product?.variants || [], product?.applicableAttributes));

// Attributes worth a card or a heading: the ones that tell these variants apart. One every
// variant shares (a profile that only comes in 21ft) would only repeat itself on every card.
const distinguishing = (variants, keys) =>
    keys.filter(k => new Set(variants.map(v => (isSet(v.attributes?.[k]) ? String(v.attributes[k]) : null))).size > 1);

// What every variant has in common, shown once above the cards ("Length 21ft").
// [{ key, value }] - empty for a single variant, whose card already carries its full name.
export function sharedAttributes(product) {
    const variants = product?.variants || [];
    if (variants.length < 2) return [];
    const keys = attributeOrder(variants, product?.applicableAttributes);
    const shown = new Set(distinguishing(variants, keys));
    return keys.filter(k => !shown.has(k) && isSet(variants[0].attributes?.[k]))
        .map(k => ({ key: k, value: String(variants[0].attributes[k]) }));
}

// The cards to draw, grouped under the first attribute that tells variants apart when two or
// more do (profiles under their colour, glass under its thickness), each card named by the
// rest. [{ key, value, items: [{ variant, label }] }] - one group with key null when ungrouped.
export function variantGroups(product) {
    const variants = product?.variants || [];
    const keys = attributeOrder(variants, product?.applicableAttributes);
    const sorted = sortVariants(variants, keys);
    const shown = distinguishing(variants, keys);
    const valueOf = (v, k) => (isSet(v.attributes?.[k]) ? String(v.attributes[k]) : null);
    if (shown.length < 2) {
        const only = shown[0];
        return [{
            key: null, value: null,
            items: sorted.map(v => ({ variant: v, label: only ? (valueOf(v, only) ?? `No ${only}`) : variantLabel(v) })),
        }];
    }
    const [head, ...rest] = shown;
    const groups = new Map();
    sorted.forEach(v => {
        const value = valueOf(v, head);
        if (!groups.has(value)) groups.set(value, { key: head, value, items: [] });
        const parts = rest.map(k => valueOf(v, k)).filter(isSet);
        const missing = rest.filter(k => !isSet(valueOf(v, k)));
        groups.get(value).items.push({ variant: v, label: parts.length ? parts.join(' · ') : `No ${missing.join(' / ')}` });
    });
    return [...groups.values()];
}
