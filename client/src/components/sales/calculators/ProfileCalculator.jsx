import { useState, useEffect, useMemo, useRef, useCallback, memo } from 'react';
import { heldByEditedItem } from '../../../utils/editHoldings';
import OffcutSelectorModal from './OffcutSelectorModal';
import api from '../../../services/api';
import { useCart } from '../../../context/CartContext';
import { useEditCutAnswers } from '../../../hooks/useEditCutAnswers';
import EditCutPanel from '../../orders/EditCutPanel';
import { PROFILE_COLORS, getProfileColorHex } from '../../../utils/colors';
import { applyPick, fillPresets, isSet, missingPicks, onlyChoices, pickedVariant, presetPicks, savedVariantPicks, settlePicks } from '../../../utils/attributePicks';

const inputStyle = {
    background: 'rgba(255,255,255,0.06)', border: '1px solid rgba(255,255,255,0.1)',
    borderRadius: '0.625rem', padding: '0.625rem 0.875rem', color: '#f1f5f9',
    fontSize: '0.875rem', outline: 'none', width: '100%', boxSizing: 'border-box',
    fontFamily: 'var(--font-mono)', transition: 'border-color 0.2s',
};
const sectionStyle = { background: 'rgba(255,255,255,0.04)', border: '1px solid rgba(255,255,255,0.08)', borderRadius: '0.875rem', padding: '1rem', marginBottom: '0.75rem' };
const labelStyle = { fontSize: '0.62rem', fontWeight: 700, color: '#475569', letterSpacing: '0.08em', textTransform: 'uppercase' };
const missingSectionStyle = { background: 'rgba(251,146,60,0.06)', border: '1px solid rgba(251,146,60,0.4)' };

// Each attribute's values among the variants of one colour (all colours while none is set),
// Length longest first.
const buildExtraOptions = (variants, keys, color) => {
    const extras = {};
    (variants || []).forEach(v => {
        if (color && v.attributes?.Color && v.attributes.Color !== color) return;
        keys.forEach(key => {
            const val = v.attributes?.[key];
            if (val) { if (!extras[key]) extras[key] = new Set(); extras[key].add(val); }
        });
    });
    return Object.entries(extras).reduce((acc, [key, set]) => {
        acc[key] = Array.from(set).sort((a, b) => {
            const nA = parseFloat(String(a).replace(/[^\d.]/g, '')), nB = parseFloat(String(b).replace(/[^\d.]/g, ''));
            if (!isNaN(nA) && !isNaN(nB)) return key === 'Length' ? nB - nA : nA - nB;
            return String(a).localeCompare(String(b));
        });
        if (key === 'Length' && acc[key][0] < acc[key][acc[key].length - 1]) acc[key].reverse();
        return acc;
    }, {});
};

// Every attribute is picked by hand here (utils/attributePicks), except:
//  - Color starts on the sales page's colour (most of a sale is usually one colour) and is
//    changed here for the odd item, without touching the page's colour.
//  - any other one - Length included - the CEO switched to "Pre-select in Sales" in Manage
//    Variants starts on the value the CEO chose.
// A pre-set one can't be left blank by clicking it again. A reopened item keeps what it was
// sold as.

const ProfileCalculator = memo(({ product, color: pageColor, initialDetails, onUpdate, cart = [], cartIndex = null, source = 'sales' }) => {
    // Set while editing a saved order: the stock check then gives that order's own material
    // back first, as the edit will, instead of calling a cut impossible because this very
    // order used its hand-picked offcut up (see CartContext.editingOrderId).
    // An edit of a saved order checks with that order's material given back first; a sale
    // window's line is checked by a dry run of the window's whole cart (checkWindowLine) -
    // its own material counted once, its other lines still held.
    const { editingOrderId, windowMode, checkWindowLine } = useCart();
    // Offcut selection is a POS/cutting-floor concern — invoices/quotations are
    // generated before any physical cutting happens, so there's nothing to pick from yet.
    const allowOffcutSelection = source !== 'invoice';
    const hasVariants = product.variants?.length > 0;

    // Colours this product comes in, in the sales page's order.
    const productColors = useMemo(() => {
        const set = new Set((product.variants || []).map(v => v.attributes?.Color).filter(isSet));
        const known = PROFILE_COLORS.map(c => c.name).filter(n => set.has(n));
        return [...known, ...Array.from(set).filter(n => !known.includes(n)).sort()];
    }, [product.variants]);
    const colorApplies = productColors.length > 0;
    const [color, setColor] = useState(() => {
        if (initialDetails) return initialDetails.color
            ?? savedVariantPicks(product.variants, initialDetails.variantId)?.Color ?? null;
        if (isSet(pageColor) && productColors.includes(pageColor)) return pageColor;
        return onlyChoices(product.variants, ['Color']).Color ?? null;
    });

    const extraKeys = useMemo(() => {
        const attrKeys = Array.isArray(product.attributes) ? product.attributes : Object.keys(product.attributes || {});
        return attrKeys.filter(key => key !== 'Color' && key !== 'Category');
    }, [product.attributes]);

    const extraAttributes = useMemo(
        () => buildExtraOptions(product.variants, extraKeys, color),
        [product.variants, extraKeys, color]);

    // Everything picked, colour first; pickKeys lists what must be chosen.
    const pickKeys = useMemo(() => (colorApplies ? ['Color', ...extraKeys] : extraKeys), [colorApplies, extraKeys]);
    // Attributes the CEO switched to pre-select, with their values (never Color: see above).
    const presets = useMemo(() => presetPicks(product.defaultAttributes, extraKeys), [product.defaultAttributes, extraKeys]);
    // Fills the blank switched-on attributes of `sel` (extras only) whose preset some variant of
    // colour `c` has together with the rest.
    const fillExtras = useCallback((sel, c) => {
        const withColor = colorApplies && isSet(c) ? { ...sel, Color: c } : sel;
        const filled = fillPresets(product.variants, pickKeys, withColor, presets);
        if (filled === withColor) return sel;
        const { Color: _color, ...rest } = filled;
        return rest;
    }, [colorApplies, product.variants, pickKeys, presets]);

    const [fullQty, setFullQty] = useState(initialDetails?.full || 0);
    const [halfQty, setHalfQty] = useState(initialDetails?.half || 0);
    const [feet, setFeet] = useState(initialDetails?.feet || 0);
    const [extraSelections, setExtraSelections] = useState(() => {
        const only = onlyChoices(product.variants, extraKeys);
        const sold = savedVariantPicks(product.variants, initialDetails?.variantId);
        const base = initialDetails?.extras ? { ...only, ...initialDetails.extras }
            : sold ? { ...only, ...Object.fromEntries(extraKeys.filter(k => isSet(sold[k])).map(k => [k, sold[k]])) }
                : only;
        return fillExtras(base, color);
    });
    const [fullLengtherror, setfullLengtherror] = useState(null);
    const [cuterror, setcuterror] = useState(null);
    const [offcutSelection, setOffcutSelection] = useState(initialDetails?.offcutSelection || null);
    // 'new': the cut comes from a new bar even when an offcut would fit (line source_pref).
    // halfSourcePref has no control here - a manager correction can set it; it is only carried.
    const [sourcePref, setSourcePref] = useState(initialDetails?.sourcePref || null);
    const halfSourcePref = initialDetails?.halfSourcePref || null;
    const [showOffcutModal, setShowOffcutModal] = useState(false);
    const [feasibility, setFeasibility] = useState({ checking: false, ok: true, message: null });

    // The variant sold is the one the picks name - never the first partial match.
    const picks = useMemo(
        () => (colorApplies && isSet(color) ? { ...extraSelections, Color: color } : extraSelections),
        [colorApplies, color, extraSelections]);
    const missingAttributes = useMemo(
        () => (hasVariants ? missingPicks(product.variants, pickKeys, picks) : []),
        [hasVariants, product.variants, pickKeys, picks]);
    const variant = useMemo(
        () => (hasVariants ? pickedVariant(product.variants, pickKeys, picks) : null),
        [hasVariants, product.variants, pickKeys, picks]);
    // All picked, yet no variant has them together (only after the variants changed under them).
    const attributeError = hasVariants && missingAttributes.length === 0 && !variant
        ? 'No item matches these choices — change one.' : null;

    // The variants changed under the picks (a stock refresh, a variant removed): drop what no
    // longer exists, so it is chosen again rather than replaced. A switched-on attribute left
    // blank takes its preset once that is possible again.
    useEffect(() => {
        if (!hasVariants) return;
        if (colorApplies && isSet(color) && !productColors.includes(color)) { setColor(null); return; }
        setExtraSelections(prev => {
            const withColor = colorApplies && isSet(color) ? { ...prev, Color: color } : prev;
            const settled = settlePicks(product.variants, pickKeys, withColor);
            let next = prev;
            if (settled !== withColor) {
                const { Color: _color, ...rest } = settled;
                next = rest;
            }
            return fillExtras(next, color);
        });
    }, [hasVariants, product.variants, colorApplies, productColors, color, pickKeys, fillExtras]);

    const isPreset = key => key === 'Color' || isSet(presets[key]);
    const handlePick = (key, val) => {
        if (isPreset(key) && picks[key] === val) return; // a pre-set one isn't cleared by a stray click
        const { Color: nextColor, ...rest } = applyPick(product.variants, picks, key, val);
        const newColor = colorApplies && isSet(nextColor) ? nextColor : null;
        if (colorApplies) setColor(newColor);
        // A colour change that rules out a preset leaves it blank; one that makes it possible
        // again puts it back.
        setExtraSelections(fillExtras(rest, newColor));
    };

    // The bar length a custom cut can't exceed. Taken further down from the matching
    // variant's stored length (what the server cuts against); the Length label is only a
    // fallback. Parsing the label alone dropped the decimal point ("19.5ft" -> 195).
    const labelLengthNum = useMemo(() => {
        if (!extraSelections['Length']) return 0;
        return parseFloat(String(extraSelections['Length']).replace(/[^\d.]/g, '')) || 0;
    }, [extraSelections]);

    const pricing = useMemo(() => {
        if (variant) return {
            priceFull: variant.price || variant.priceFull || product.priceFull || 0,
            priceHalf: variant.priceHalf || product.priceHalf || 0,
            priceFoot: variant.priceUnit || product.priceFoot || 0,
            availableStock: variant.stock ?? product.stock ?? 0,
            variantId: variant.variantId,
            fullLength: Number(variant.length) || 0,
        };
        // Not everything chosen yet: nothing to price or check stock against. Zero prices keep
        // the total at 0, so Add stays off.
        if (hasVariants) return { priceFull: 0, priceHalf: 0, priceFoot: 0, availableStock: undefined, variantId: undefined, fullLength: 0 };
        return { priceFull: product.priceFull || 0, priceHalf: product.priceHalf || 0, priceFoot: product.priceFoot || 0, availableStock: product.stock || 0 };
    }, [product, variant, hasVariants]);

    const selectedLengthNum = pricing.fullLength || labelLengthNum;

    // Clear a stale offcut selection if the required length or variant it was picked for changes.
    // A "rest from a new bar" that went with picks goes too - left alone it would silently turn
    // into "the whole cut from a new bar". A plain new-bar choice (no picks) is kept, as before.
    const prevCutKey = useRef(`${feet}|${pricing.variantId}`);
    const hadPicksRef = useRef(false);
    useEffect(() => { hadPicksRef.current = !!(offcutSelection && offcutSelection.length > 0); }, [offcutSelection]);
    useEffect(() => {
        const key = `${feet}|${pricing.variantId}`;
        if (prevCutKey.current !== key) {
            prevCutKey.current = key;
            if (hadPicksRef.current) setSourcePref(null);
            setOffcutSelection(null);
        }
    }, [feet, pricing.variantId]);

    const lineItems = useMemo(() => {
        const items = [];
        if (fullQty > 0) items.push({ type: 'profile-full', label: 'Full Length', qty: fullQty, rate: pricing.priceFull, total: fullQty * pricing.priceFull, meta: { length: extraSelections['Length'] } });
        if (halfQty > 0) items.push({ type: 'profile-half', label: 'Half Length', qty: halfQty, rate: pricing.priceHalf, total: halfQty * pricing.priceHalf, meta: { length: extraSelections['Length'] }, ...(halfSourcePref ? { source_pref: halfSourcePref } : {}) });
        if (feet > 0) {
            const cutLine = { type: 'profile-cut', label: `Custom Cut (${feet}ft)`, qty: 1, rate: pricing.priceFoot, total: feet * pricing.priceFoot, meta: { length: feet, unit: 'ft' } };
            // Both may be set: the picked offcuts are cut first, and whatever they leave is cut
            // from a new bar rather than another offcut (inventoryService.apply_manual_cut_selection).
            if (sourcePref === 'new') cutLine.source_pref = 'new';
            if (offcutSelection && offcutSelection.length > 0) cutLine.offcut_selection = offcutSelection;
            items.push(cutLine);
        }
        return items;
    }, [fullQty, halfQty, feet, pricing, extraSelections, offcutSelection, sourcePref, halfSourcePref]);

    // Editing a saved order: was the original cut made? Asked before material is chosen.
    const editCuts = useEditCutAnswers({ initialDetails, variantId: pricing.variantId, lineItems });
    const apiAnswersKey = JSON.stringify(editCuts.apiAnswers);
    // A pick of a returned piece only exists under the answers it was made with: when the
    // answers change, drop it (adjusting state during render, not in an effect). The first
    // real answers - the plan finishing loading - are not a change.
    const [answersSeen, setAnswersSeen] = useState(apiAnswersKey);
    if (answersSeen !== apiAnswersKey) {
        setAnswersSeen(apiAnswersKey);
        if (answersSeen !== 'null' && offcutSelection?.some(e => e.returned_ref)) setOffcutSelection(null);
    }

    useEffect(() => {
        let syncValid = missingAttributes.length === 0 && !attributeError;
        // Editing: the item's own full lengths come back before the new quantity is taken.
        const fullAvailable = pricing.availableStock !== undefined
            ? pricing.availableStock + heldByEditedItem(initialDetails, pricing.variantId, ['profile-full']) : undefined;
        if (fullAvailable !== undefined && fullQty > fullAvailable) { setfullLengtherror(`Only ${fullAvailable} full lengths available`); syncValid = false; }
        // No known bar length (0) means no limit to check, not "nothing can be cut".
        else if (selectedLengthNum > 0 && feet > selectedLengthNum) { setcuterror(`Feet cannot exceed ${selectedLengthNum}`); syncValid = false; }
        else { setfullLengtherror(null); setcuterror(null); }

        const isValid = syncValid && !feasibility.checking && feasibility.ok && editCuts.complete;

        // The same lines the server prices (non-positive quantities are left out of them), so
        // the total shown is the total charged.
        const total = lineItems.reduce((sum, l) => sum + (l.total || 0), 0);
        const attributes = [];
        if (color) attributes.push({ label: 'Color', value: color });
        if (extraSelections['Length']) attributes.push({ label: 'Length', value: extraSelections['Length'] });
        Object.entries(extraSelections).forEach(([key, val]) => { if (key !== 'Length' && key !== 'Color') attributes.push({ label: key, value: val }); });
        onUpdate(total, {
            lineItems, attributes, full: fullQty, half: halfQty, feet, color: color || null, extras: extraSelections,
            variantId: pricing.variantId, offcutSelection, isValid, checkingStock: feasibility.checking,
            ...(missingAttributes.length > 0 ? { missingAttributes } : {}), ...(attributeError ? { attributeError } : {}),
            ...(sourcePref ? { sourcePref } : {}), ...(halfSourcePref ? { halfSourcePref } : {}),
            stockError: feasibility.message || (!editCuts.complete ? 'Answer whether the original cut was made.' : null),
            // Edit mode: which saved item this is, and the cut answers given for it here.
            _sourceItemId: initialDetails?._sourceItemId,
            cutAnswers: editCuts.cartAnswers,
        });
    }, [fullQty, halfQty, feet, pricing, color, extraSelections, offcutSelection, sourcePref, halfSourcePref, onUpdate, lineItems, feasibility, editCuts.complete, editCuts.cartAnswers, initialDetails, selectedLengthNum, missingAttributes, attributeError]);

    // Debounced dry-run check: can these line items actually be fulfilled from
    // current stock/offcuts? Reuses the real checkout deduction logic on the
    // backend (see checkCutFeasibility) rather than guessing client-side,
    // since that's the only way to know about offcuts/stock without risking
    // the same staleness a locally-cached number could have.
    const feasibilitySeqRef = useRef(0);
    useEffect(() => {
        // Nothing to check, or nothing to check it against (not everything chosen yet).
        if ((fullQty <= 0 && halfQty <= 0 && feet <= 0) || (hasVariants && !pricing.variantId)) {
            setFeasibility({ checking: false, ok: true, message: null });
            return;
        }
        // The cheap synchronous checks already flagged a problem — no need to
        // hit the network for something the user already sees an error for.
        // ...nor while the edit's cut questions are unanswered: until they are, it isn't known
        // what material comes back.
        if (fullLengtherror || cuterror || (editCuts.active && !editCuts.complete)) {
            setFeasibility({ checking: false, ok: true, message: null });
            return;
        }

        const mySeq = ++feasibilitySeqRef.current;
        // Flip to "checking" immediately so the Add-to-Order button disables
        // the instant a relevant input changes, not after the debounce delay.
        setFeasibility({ checking: true, ok: false, message: null });

        const timer = setTimeout(() => {
            (windowMode
                ? checkWindowLine(cartIndex, { productId: product.id, variantId: pricing.variantId ?? null, lineItems })
                : Promise.resolve(null))
                .then(windowRes => windowRes ?? api.productService
                    .checkCutFeasibility(product.id, pricing.variantId ?? null, lineItems, editingOrderId,
                        editCuts.sourceItemId, apiAnswersKey ? JSON.parse(apiAnswersKey) : null))
                .then(res => {
                    if (feasibilitySeqRef.current !== mySeq) return; // superseded by a newer check
                    setFeasibility({ checking: false, ok: !!res.ok, message: res.ok ? null : (res.message || 'Insufficient stock for this configuration.') });
                })
                .catch(err => {
                    if (feasibilitySeqRef.current !== mySeq) return;
                    // Fail-open: a transient network/server error shouldn't block a sale.
                    console.warn('Stock feasibility check failed; failing open (not blocking sale).', err);
                    setFeasibility({ checking: false, ok: true, message: null });
                });
        }, 400);

        return () => clearTimeout(timer);
    }, [fullQty, halfQty, feet, pricing.variantId, hasVariants, offcutSelection, product.id, fullLengtherror, cuterror, lineItems, editingOrderId, apiAnswersKey, editCuts.active, editCuts.complete, editCuts.sourceItemId, windowMode, checkWindowLine, cartIndex]);

    const chipBtn = (active) => ({
        padding: '0.3rem 0.875rem', borderRadius: '100px', fontSize: '0.72rem', fontWeight: 700,
        cursor: 'pointer', border: '1px solid', transition: 'all 0.15s',
        background: active ? 'rgba(59,130,246,0.15)' : 'transparent',
        borderColor: active ? 'rgba(59,130,246,0.4)' : 'rgba(255,255,255,0.1)',
        color: active ? '#60a5fa' : '#64748b',
    });

    return (
        <div>
            <EditCutPanel editCuts={editCuts} />

            {/* Attribute selectors - colour first; see the note above the component for what starts pre-set */}
            {(colorApplies || Object.entries(extraAttributes).length > 0) && (
                <div style={missingAttributes.length > 0 ? { ...sectionStyle, ...missingSectionStyle } : sectionStyle}>
                    {[...(colorApplies ? [['Color', productColors]] : []), ...Object.entries(extraAttributes)].map(([key, options]) => {
                        const isMissing = missingAttributes.includes(key);
                        return (
                        <div key={key} style={{ marginBottom: '0.625rem' }}>
                            <span style={{ ...labelStyle, display: 'block', marginBottom: '0.375rem', ...(isMissing ? { color: '#fb923c' } : {}) }}>
                                {key}{isPreset(key) ? '' : ' *'}{isMissing ? ' — required' : ''}
                            </span>
                            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.375rem' }}>
                                {options.map(opt => (
                                    <button key={opt} onClick={() => handlePick(key, opt)} style={{ ...chipBtn(picks[key] === opt), ...(key === 'Color' ? { display: 'flex', alignItems: 'center', gap: '5px' } : {}) }}>
                                        {key === 'Color' && <span style={{ width: '10px', height: '10px', borderRadius: '50%', background: getProfileColorHex(opt) || '#64748b', border: '1px solid rgba(255,255,255,0.2)', display: 'inline-block' }} />}
                                        {opt}
                                    </button>
                                ))}
                            </div>
                        </div>
                        );
                    })}
                    {missingAttributes.length > 0 && (
                        <p style={{ fontSize: '0.68rem', color: '#fb923c', fontWeight: 700, margin: '0.25rem 0 0' }}>
                            Select {missingAttributes.join(' and ')} before adding.
                        </p>
                    )}
                    {attributeError && (
                        <p style={{ fontSize: '0.68rem', color: '#f87171', fontWeight: 700, margin: '0.25rem 0 0' }}>{attributeError}</p>
                    )}
                </div>
            )}

            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: '0.75rem' }}>
                {/* Standard Lengths */}
                <div style={sectionStyle}>
                    <p style={{ ...labelStyle, marginBottom: '0.875rem', display: 'block' }}>📏 Standard Lengths</p>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.625rem' }}>
                        <div>
                            <p style={{ fontSize: '0.82rem', color: '#94a3b8', margin: '0 0 2px', fontWeight: 600 }}>Full Length</p>
                            <p style={{ fontSize: '0.68rem', color: '#60a5fa', fontFamily: 'var(--font-mono)', margin: 0 }}>KSH{pricing.priceFull}/pc</p>
                        </div>
                        <div style={{ display: 'flex', alignItems: 'center', gap: '4px' }}>
                            <button onClick={() => setFullQty(Math.max(0, fullQty - 1))} style={{ width: '30px', height: '30px', borderRadius: '7px', border: 'none', cursor: 'pointer', background: 'rgba(255,255,255,0.07)', color: '#94a3b8' }}>-</button>
                            <input type="number" value={fullQty === 0 ? '' : fullQty} onChange={e => setFullQty(e.target.value === '' ? 0 : Math.max(0, Math.floor(Number(e.target.value) || 0)))} min="0" step="1" placeholder="0"
                                style={{ ...inputStyle, width: '48px', textAlign: 'center', padding: '0.375rem' }} />
                            <button onClick={() => setFullQty(fullQty + 1)} style={{ width: '30px', height: '30px', borderRadius: '7px', border: 'none', cursor: 'pointer', background: 'rgba(59,130,246,0.15)', color: '#60a5fa' }}>+</button>
                        </div>
                    </div>
                    {fullLengtherror && <p style={{ fontSize: '0.65rem', color: '#f87171', fontWeight: 700, margin: '0 0 0.5rem', animation: 'pulse 1.5s ease-in-out infinite' }}>{fullLengtherror}</p>}

                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', paddingTop: '0.625rem', borderTop: '1px solid rgba(255,255,255,0.06)' }}>
                        <div>
                            <p style={{ fontSize: '0.82rem', color: '#94a3b8', margin: '0 0 2px', fontWeight: 600 }}>Half Length</p>
                            <p style={{ fontSize: '0.68rem', color: '#60a5fa', fontFamily: 'var(--font-mono)', margin: 0 }}>KSH{pricing.priceHalf}/pc</p>
                        </div>
                        <button onClick={() => setHalfQty(halfQty > 0 ? 0 : 1)} style={{
                            width: '44px', height: '24px', borderRadius: '100px', border: 'none', cursor: 'pointer', position: 'relative',
                            background: halfQty > 0 ? 'linear-gradient(135deg, #3b82f6, #06b6d4)' : 'rgba(255,255,255,0.1)', transition: 'background 0.2s',
                        }}>
                            <span style={{ position: 'absolute', top: '3px', left: halfQty > 0 ? '22px' : '3px', width: '18px', height: '18px', borderRadius: '50%', background: '#fff', transition: 'left 0.2s', display: 'block' }} />
                        </button>
                    </div>
                </div>

                {/* Custom Cut */}
                <div style={sectionStyle}>
                    <p style={{ ...labelStyle, marginBottom: '0.875rem', display: 'block' }}>✂️ Custom Cut</p>
                    <p style={{ fontSize: '0.78rem', color: '#64748b', margin: '0 0 0.5rem', fontWeight: 500 }}>Total feet needed</p>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
                        <input type="number" placeholder="0" value={feet === 0 ? '' : feet} onChange={e => setFeet(e.target.value === '' ? 0 : Math.max(0, Number(e.target.value) || 0))} min="0"
                            style={{ ...inputStyle, fontSize: '1.25rem', fontWeight: 700 }}
                            onFocus={e => { e.target.style.borderColor = 'rgba(59,130,246,0.5)'; }}
                            onBlur={e => { e.target.style.borderColor = 'rgba(255,255,255,0.1)'; }}
                        />
                        <span style={{ color: '#64748b', fontWeight: 700, flexShrink: 0 }}>ft</span>
                    </div>
                    <p style={{ fontSize: '0.68rem', color: '#60a5fa', fontFamily: 'var(--font-mono)', margin: '0.375rem 0 0', textAlign: 'right' }}>KSH{pricing.priceFoot}/ft</p>
                    {cuterror && <p style={{ fontSize: '0.65rem', color: '#f87171', fontWeight: 700, margin: '4px 0 0', animation: 'pulse 1.5s ease-in-out infinite' }}>{cuterror}</p>}

                    {allowOffcutSelection && product.trackOffcuts && feet > 0 && (!hasVariants || pricing.variantId) && (
                        <div style={{ marginTop: '0.625rem', paddingTop: '0.625rem', borderTop: '1px solid rgba(255,255,255,0.06)' }}>
                            {sourcePref === 'new' && !(offcutSelection && offcutSelection.length > 0) ? (
                                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '0.5rem' }}>
                                    <span style={{ fontSize: '0.68rem', color: '#fbbf24', fontWeight: 700 }}>From a new bar (offcuts not used)</span>
                                    <div style={{ display: 'flex', gap: '0.5rem', flexShrink: 0 }}>
                                        <button onClick={() => setShowOffcutModal(true)} style={{ background: 'none', border: 'none', color: '#60a5fa', fontSize: '0.68rem', cursor: 'pointer', textDecoration: 'underline', padding: 0 }}>Edit</button>
                                        <button onClick={() => setSourcePref(null)} style={{ background: 'none', border: 'none', color: '#64748b', fontSize: '0.68rem', cursor: 'pointer', textDecoration: 'underline', padding: 0 }}>Clear</button>
                                    </div>
                                </div>
                            ) : offcutSelection && offcutSelection.length > 0 ? (
                                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '0.5rem' }}>
                                    <span style={{ fontSize: '0.68rem', color: '#4ade80', fontFamily: 'var(--font-mono)' }}>
                                        {offcutSelection.map(s => `${parseFloat(s.length_used).toFixed(1)}ft${s.returned_ref ? ' (returned)' : ''}`).join(' + ')}
                                        {offcutSelection.reduce((s, o) => s + (parseFloat(o.length_used) || 0), 0) < feet - 0.01
                                            ? (sourcePref === 'new' ? ' + rest from a new bar' : ' + auto-fill rest')
                                            : ' ✓'}
                                    </span>
                                    <div style={{ display: 'flex', gap: '0.5rem', flexShrink: 0 }}>
                                        <button onClick={() => setShowOffcutModal(true)} style={{ background: 'none', border: 'none', color: '#60a5fa', fontSize: '0.68rem', cursor: 'pointer', textDecoration: 'underline', padding: 0 }}>Edit</button>
                                        <button onClick={() => { setOffcutSelection(null); setSourcePref(null); }} style={{ background: 'none', border: 'none', color: '#64748b', fontSize: '0.68rem', cursor: 'pointer', textDecoration: 'underline', padding: 0 }}>Clear</button>
                                    </div>
                                </div>
                            ) : (
                                <button
                                    onClick={() => setShowOffcutModal(true)}
                                    disabled={editCuts.active && !editCuts.complete}
                                    title={editCuts.active && !editCuts.complete ? 'Answer the cut questions above first' : undefined}
                                    style={{ background: 'none', border: 'none', color: editCuts.active && !editCuts.complete ? '#475569' : '#60a5fa', fontSize: '0.7rem', fontWeight: 600, cursor: editCuts.active && !editCuts.complete ? 'not-allowed' : 'pointer', padding: 0 }}>
                                    🔍 Choose offcuts or a new bar for this cut
                                </button>
                            )}
                        </div>
                    )}
                </div>
            </div>

            {feasibility.checking && (
                <p style={{ fontSize: '0.68rem', color: '#64748b', margin: '0.625rem 0 0', fontStyle: 'italic' }}>
                    Checking stock…
                </p>
            )}
            {!feasibility.checking && feasibility.message && (
                <p style={{ fontSize: '0.68rem', color: '#f87171', fontWeight: 700, margin: '0.625rem 0 0', animation: 'pulse 1.5s ease-in-out infinite' }}>
                    {feasibility.message}
                </p>
            )}

            {allowOffcutSelection && showOffcutModal && (
                <OffcutSelectorModal
                    productId={product.id}
                    variantId={pricing.variantId ?? null}
                    requiredLength={feet}
                    initialSelection={offcutSelection}
                    initialNewBar={sourcePref === 'new'}
                    cart={cart}
                    cartIndex={cartIndex}
                    projection={editCuts.active && editCuts.complete ? {
                        orderId: editingOrderId, itemId: editCuts.sourceItemId,
                        answers: apiAnswersKey ? JSON.parse(apiAnswersKey) : null,
                    } : null}
                    onConfirm={(selection, { newBar } = {}) => {
                        setSourcePref(newBar ? 'new' : null);
                        setOffcutSelection(selection && selection.length > 0 ? selection : null);
                    }}
                    onClose={() => setShowOffcutModal(false)}
                />
            )}
        </div>
    );
});

export default ProfileCalculator;
