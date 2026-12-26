import { memo, useState, useMemo, useEffect, useRef } from 'react';
import { heldByEditedItem } from '../../../utils/editHoldings';
import { mmToSquareFeet, inchesToSquareFeet, roundToHalfWithRule } from '../../../utils/calculations';
import CutPreviewModal from './CutPreviewModal';
import api from '../../../services/api';
import { useCart } from '../../../context/CartContext';
import { useEditCutAnswers } from '../../../hooks/useEditCutAnswers';
import EditCutPanel from '../../orders/EditCutPanel';
import { applyPick, fillPresets, isSet, missingPicks, onlyChoices, presetPicks, savedVariantPicks } from '../../../utils/attributePicks';

// Thickness is always picked by hand - never pre-selected, even when switched on in Manage
// Variants: glass cut from the wrong sheet can't be un-cut, and the loss is the whole sheet.
const isAlwaysPicked = key => /thick/i.test(key);

// Piece sizes in mm, rounded the way the backend's glass resolver rounds them — the fit
// checks here must agree with it or they accept cuts it then rejects (or vice versa).
const MM_PER_FOOT = 304.79999025;
const MM_PER_INCH = 25.4;
const toMm = (val, u) => u === 'ft' ? Math.floor(val * MM_PER_FOOT) : u === 'inch' ? Math.floor(val * MM_PER_INCH) : val;
// Does an l×w piece fit a sheet (rotation allowed)? Unknown sheet size (0) = can't tell, so yes.
const fitsSheet = (lMm, wMm, sheetL, sheetW) => !(sheetL > 0 && sheetW > 0)
    || (Math.max(lMm, wMm) <= Math.max(sheetL, sheetW) && Math.min(lMm, wMm) <= Math.min(sheetL, sheetW));

const inputStyle = {
    background: 'rgba(255,255,255,0.06)', border: '1px solid rgba(255,255,255,0.1)',
    borderRadius: '0.5rem', padding: '0.5rem 0.625rem', color: '#f1f5f9',
    fontSize: '0.82rem', outline: 'none', width: '100%', boxSizing: 'border-box',
    fontFamily: 'var(--font-mono)', transition: 'border-color 0.2s',
};

const GlassCalculator = memo(({ product, initialDetails, onUpdate, cartIndex = null }) => {
    // Set while editing a saved order: the stock check then gives that order's own material
    // back first, as the edit will, instead of calling a cut impossible because this very
    // order used its hand-picked offcut up (see CartContext.editingOrderId).
    // An edit of a saved order checks with that order's material given back first; a sale
    // window's line is checked by a dry run of the window's whole cart (checkWindowLine) -
    // its own material counted once, its other lines still held.
    const { editingOrderId, windowMode, checkWindowLine } = useCart();

    const extraAttributes = useMemo(() => {
        const extras = {};
        if (Array.isArray(product.variants) && product.variants.length > 0) {
            product.variants.forEach(v => {
                const attrs = v.attributes;
                if (attrs) {
                    Object.entries(typeof attrs === 'object' ? attrs : {}).forEach(([key, val]) => {
                        if (['Category', 'id', 'itemCode', 'sku'].includes(key) || val === null || val === undefined || val === '') return;
                        if (!extras[key]) extras[key] = new Set();
                        extras[key].add(val);
                    });
                }
            });
        }
        if (product.attributes && typeof product.attributes === 'object' && !Array.isArray(product.attributes)) {
            Object.entries(product.attributes).forEach(([key, vals]) => {
                if (key !== 'Category' && Array.isArray(vals) && vals.length > 0) {
                    if (!extras[key]) extras[key] = new Set();
                    vals.forEach(v => extras[key].add(v));
                }
            });
        }
        return Object.entries(extras).reduce((acc, [key, set]) => {
            if (set.size > 0) {
                acc[key] = Array.from(set).sort((a, b) => {
                    const nA = parseFloat(String(a).replace(/[^\d.]/g, '')), nB = parseFloat(String(b).replace(/[^\d.]/g, ''));
                    return (!isNaN(nA) && !isNaN(nB)) ? nA - nB : String(a).localeCompare(String(b));
                });
            }
            return acc;
        }, {});
    }, [product]);

    const [fullQty, setFullQty] = useState(initialDetails?.fullSheet || 0);
    const [halfQty, setHalfQty] = useState(initialDetails?.halfSheet || 0);
    const [halfSide, setHalfSide] = useState(initialDetails?.halfSide || 'width');
    const [cutPieces, setCutPieces] = useState(initialDetails?.cutPieces || []);
    // "New sheet only" (line source_pref) - set by a manager correction on a cut piece
    // (cutPieces[k].sourcePref) or the half sheet. No control here yet; carried so reopening
    // the item doesn't read as a change.
    const halfSourcePref = initialDetails?.halfSourcePref || null;
    // Every attribute is picked by hand (utils/attributePicks) unless the CEO switched it to
    // pre-select - never Thickness. A reopened item comes back as it was sold.
    const presets = useMemo(
        () => presetPicks(product.defaultAttributes, Object.keys(extraAttributes), isAlwaysPicked),
        [product.defaultAttributes, extraAttributes]);
    const [extraSelections, setExtraSelections] = useState(() => {
        const keys = Object.keys(extraAttributes);
        const sold = savedVariantPicks(product.variants, initialDetails?.variantId);
        const base = initialDetails?.extras ? initialDetails.extras
            : sold ? Object.fromEntries(keys.filter(k => sold[k] !== undefined).map(k => [k, sold[k]]))
                : onlyChoices(product.variants, keys);
        return fillPresets(product.variants, keys, base, presets);
    });
    const [cutL, setCutL] = useState('');
    const [cutW, setCutW] = useState('');
    const [cutQty, setCutQty] = useState('');
    const [unit, setUnit] = useState('mm');
    const [error, setError] = useState(null);
    const [cutSizeError, setCutSizeError] = useState(null);
    const [showCutPreview, setShowCutPreview] = useState(false);
    const [feasibility, setFeasibility] = useState({ checking: false, ok: true, message: null });

    // Cascading options: each attribute's shown chips are narrowed to values that
    // actually co-occur, on some real variant, with whatever's currently selected
    // for every OTHER attribute — e.g. picking Thickness=4mm hides a Dimensions
    // value that only exists on a 6mm variant. Without this, a combination with no
    // matching variant could be selected, resolving to no variant at all (not just
    // "no offcut of that size" — the whole product/variant lookup fails, which is
    // a different, more confusing failure than a genuine stock-fit problem).
    const optionsForKey = useMemo(() => {
        const result = {};
        Object.keys(extraAttributes).forEach(key => {
            const otherEntries = Object.entries(extraSelections).filter(([k]) => k !== key && extraAttributes[k]);
            const matching = (product.variants || []).filter(v =>
                otherEntries.every(([k, val]) => v.attributes?.[k] === val)
            );
            const opts = new Set();
            matching.forEach(v => {
                const val = v.attributes?.[key];
                if (val !== undefined && val !== null && val !== '') opts.add(val);
            });
            // Nothing matches yet (e.g. other keys still unset on first render) —
            // fall back to the full list rather than showing empty chips.
            result[key] = opts.size > 0 ? extraAttributes[key].filter(o => opts.has(o)) : extraAttributes[key];
        });
        return result;
    }, [extraAttributes, extraSelections, product.variants]);

    useEffect(() => {
        setExtraSelections(prev => {
            const next = { ...prev };
            let changed = false;
            Object.keys(extraAttributes).forEach(key => {
                const validOptions = optionsForKey[key] || [];
                if (next[key] && validOptions.includes(next[key])) return;
                // Don't substitute a replacement when another selection invalidates
                // this one — clear it so the gate re-arms and it gets re-chosen
                // rather than swapped underneath the cashier.
                if (next[key] !== undefined) { delete next[key]; changed = true; }
            });
            // A switched-on attribute left blank takes its preset once that is possible again.
            return fillPresets(product.variants, Object.keys(extraAttributes), changed ? next : prev, presets);
        });
    }, [optionsForKey, extraAttributes, product.variants, presets]);

    const pickChip = (key, opt) => setExtraSelections(prev => {
        // Clicking the chosen value again un-picks it; a switched-on attribute then goes back to
        // its preset where that fits (so clicking the preset itself changes nothing).
        return fillPresets(product.variants, Object.keys(extraAttributes), applyPick(product.variants, prev, key, opt), presets);
    });

    const missingRequired = useMemo(
        () => missingPicks(product.variants, Object.keys(extraAttributes), extraSelections),
        [product.variants, extraAttributes, extraSelections]
    );

    const pricing = useMemo(() => {
        // Until every required attribute is chosen there is no single variant to
        // price against, and falling back to the first match would quote — and
        // then cut — a thickness nobody picked. Zeroed prices also keep the
        // running total at 0, so the footer's Add button stays dead.
        if (missingRequired.length > 0) return {
            priceFull: 0, priceHalf: 0, priceSqFt: 0,
            availableStock: undefined, variantId: undefined,
            sheetLengthMm: 0, sheetWidthMm: 0,
        };
        let match = product.variants?.find(v => Object.entries(extraSelections).every(([key, val]) => v.attributes?.[key] === val));
        if (match) return {
            priceFull: match.price ?? match.priceFull ?? 0,
            priceHalf: match.priceHalf ?? 0,
            priceSqFt: match.priceUnit ?? match.priceSqFt ?? match.priceFoot ?? 0,
            availableStock: match.stock ?? product.stock ?? 0,
            variantId: match.variantId,
            // Sheet's own physical size, always in mm (see server-side glassOffcutService
            // docstring) — used to reject a cut piece that can't possibly fit this sheet.
            sheetLengthMm: match.length ?? 0,
            sheetWidthMm: match.width ?? 0,
        };
        return {
            priceFull: product.priceFull ?? product.priceFullSheet ?? 0,
            priceHalf: product.priceHalf ?? product.priceHalfSheet ?? 0,
            priceSqFt: product.priceFoot ?? product.priceSqFt ?? 0,
            availableStock: product.stock ?? 0,
            sheetLengthMm: 0,
            sheetWidthMm: 0,
        };
    }, [product, extraSelections, missingRequired]);

    // Splitting a sheet down the middle of one side always leaves a leftover
    // identical to the piece sold — see server-side half_sheet_piece_dims_mm —
    // so the same computed size doubles as both the "what you get" and "what's
    // left" preview shown in the card below.
    const halfPreview = useMemo(() => {
        const { sheetLengthMm, sheetWidthMm } = pricing;
        if (!(sheetLengthMm > 0 && sheetWidthMm > 0)) return null;
        return halfSide === 'width'
            ? { l: sheetLengthMm, w: sheetWidthMm / 2 }
            : { l: sheetLengthMm / 2, w: sheetWidthMm };
    }, [pricing, halfSide]);

    const lineItems = useMemo(() => {
        const items = [];
        if (fullQty > 0) items.push({ type: 'sheet-full', label: 'Full Sheet', qty: fullQty, rate: pricing.priceFull, total: fullQty * pricing.priceFull, meta: {} });
        if (halfQty > 0) items.push({ type: 'sheet-half', label: 'Half Sheet', qty: halfQty, rate: pricing.priceHalf, total: halfQty * pricing.priceHalf, meta: { halfSide }, ...(halfSourcePref ? { source_pref: halfSourcePref } : {}) });
        cutPieces.forEach(cut => items.push({ type: 'glass-cut', label: cut.label, qty: cut.q, rate: cut.area * pricing.priceSqFt, total: cut.area * cut.q * pricing.priceSqFt, meta: { l: cut.l, w: cut.w, u: cut.u, area: cut.area, rateSqFt: pricing.priceSqFt }, ...(cut.sourcePref ? { source_pref: cut.sourcePref } : {}) }));
        return items;
    }, [fullQty, halfQty, halfSide, cutPieces, pricing, halfSourcePref]);

    // A line with no price in the database is refused by the server (orderService._glass_line_rate)
    // - flagged here first, so it can't ride along free next to a priced line.
    const priceError = useMemo(() => {
        const line = missingRequired.length > 0 ? null : lineItems.find(li => !(li.rate > 0));
        if (!line) return null;
        if (line.type === 'glass-cut') {
            return pricing.priceSqFt > 0 ? `${line.label} is too small to price.`
                : 'No price per sq ft is set for this glass. A manager must set it in Inventory.';
        }
        return `No ${line.type === 'sheet-full' ? 'full-sheet' : 'half-sheet'} price is set for this glass. A manager must set it in Inventory.`;
    }, [lineItems, pricing.priceSqFt, missingRequired]);

    // Editing a saved order: was the original glass cut? Asked before the new cuts are
    // resolved - glass that was never cut is rejoined with the untouched part of its sheet.
    const editCuts = useEditCutAnswers({ initialDetails, variantId: pricing.variantId, lineItems });
    const apiAnswersKey = JSON.stringify(editCuts.apiAnswers);

    // Pieces already in the list are re-checked against the CURRENT sheet: they may have been
    // added before a thickness/sheet was chosen (size unknown, nothing to check) or before a
    // switch to a smaller sheet. Flagged, not deleted — the cashier decides.
    const badPieces = useMemo(() => cutPieces.map(c => {
        if (!(c.l > 0 && c.w > 0 && c.q > 0)) return 'size and quantity must be above 0';
        return fitsSheet(toMm(c.l, c.u), toMm(c.w, c.u), pricing.sheetLengthMm, pricing.sheetWidthMm)
            ? null : `doesn't fit the ${pricing.sheetLengthMm}×${pricing.sheetWidthMm}mm sheet`;
    }), [cutPieces, pricing.sheetLengthMm, pricing.sheetWidthMm]);
    const anyBadPiece = badPieces.some(Boolean);

    useEffect(() => {
        let syncValid = missingRequired.length === 0 && !anyBadPiece;
        // Editing: the item's own full sheets come back before the new quantity is taken.
        const fullAvailable = pricing.availableStock !== undefined
            ? pricing.availableStock + heldByEditedItem(initialDetails, pricing.variantId, ['sheet-full']) : undefined;
        if (fullAvailable !== undefined && fullQty > fullAvailable) { setError(`Only ${fullAvailable} Full Sheets available`); syncValid = false; }
        else setError(null);

        const isValid = syncValid && !feasibility.checking && feasibility.ok && editCuts.complete;

        const fullTotal = fullQty * pricing.priceFull;
        const halfTotal = halfQty * pricing.priceHalf;
        const cutsCost = cutPieces.reduce((sum, cut) => sum + (cut.area * cut.q * pricing.priceSqFt), 0);
        const attributes = [];
        if (extraSelections['Thickness']) attributes.push({ label: 'Thickness', value: extraSelections['Thickness'] });
        Object.entries(extraSelections).forEach(([key, val]) => { if (key !== 'Thickness') attributes.push({ label: key, value: val }); });
        onUpdate(fullTotal + halfTotal + cutsCost, { lineItems, attributes, fullSheet: fullQty, halfSheet: halfQty, halfSide, ...(halfSourcePref ? { halfSourcePref } : {}), cutPieces: cutPieces.map(c => ({ ...c, rate: pricing.priceSqFt, totalPrice: c.area * c.q * pricing.priceSqFt })), extras: extraSelections, variantId: pricing.variantId, isValid, missingAttributes: missingRequired, priceError, checkingStock: feasibility.checking,
            stockError: (anyBadPiece ? 'A cut piece is invalid for this sheet — fix or remove it.' : null) || feasibility.message || (!editCuts.complete ? 'Answer whether the original glass was cut.' : null),
            _sourceItemId: initialDetails?._sourceItemId, cutAnswers: editCuts.cartAnswers });
    }, [fullQty, halfQty, halfSide, halfSourcePref, cutPieces, pricing, extraSelections, onUpdate, lineItems, feasibility, missingRequired, priceError, editCuts.complete, editCuts.cartAnswers, initialDetails, anyBadPiece]);

    // Debounced dry-run check: can these line items actually be fulfilled from
    // current sheet stock/offcuts? Reuses the exact real checkout deduction
    // logic on the backend (see checkCutFeasibility) — the same mechanism
    // ProfileCalculator uses for bar cuts — rather than guessing client-side,
    // since only the live DB knows what offcuts/stock actually exist.
    const feasibilitySeqRef = useRef(0);
    useEffect(() => {
        // Nothing to check, or nothing to check it against: with a required
        // attribute still unpicked there's no variant to resolve stock from.
        if ((fullQty <= 0 && halfQty <= 0 && cutPieces.length === 0) || missingRequired.length > 0) {
            setFeasibility({ checking: false, ok: true, message: null });
            return;
        }
        // The cheap synchronous check already flagged a problem — no need to
        // hit the network for something the user already sees an error for.
        // Same while the edit's cut questions are unanswered: what comes back isn't known yet.
        if (error || (editCuts.active && !editCuts.complete)) {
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
    }, [fullQty, halfQty, cutPieces, pricing.variantId, product.id, error, lineItems, missingRequired, editingOrderId, apiAnswersKey, editCuts.active, editCuts.complete, editCuts.sourceItemId, windowMode, checkWindowLine, cartIndex]);

    const getArea = (l, w, u) => {
        if (u === 'ft') { const rl = roundToHalfWithRule(l), rw = roundToHalfWithRule(w); return rl * rw; }
        if (u === 'mm') return mmToSquareFeet(l, w);
        if (u === 'inch') return inchesToSquareFeet(l, w);
        return 0;
    };

    // Same conversion factors the backend uses (glassOffcutService.py's
    // MM_PER_FOOT/MM_PER_INCH) — mm is the canonical unit sheet/offcut sizes
    // are always stored in, regardless of what unit a cut was entered in.
    // Converted values are floored to whole mm (1ft -> 304mm), matching
    // _cut_dims_to_mm() exactly; sub-mm precision is meaningless on a cutting
    // table, and the two must agree or this fit check would accept cuts the
    // resolver then rejects (or vice versa).

    // Live validation as the cashier types — doesn't wait for "Add" to be clicked.
    useEffect(() => {
        const { sheetLengthMm, sheetWidthMm } = pricing;
        // Checks that need no sheet size: a zero/negative side, or a quantity that isn't a
        // whole number of pieces, is never a valid cut.
        if ((cutL !== '' && !(parseFloat(cutL) > 0)) || (cutW !== '' && !(parseFloat(cutW) > 0))) {
            setCutSizeError('Length and width must be greater than 0'); return;
        }
        if (cutQty !== '' && !(Number.isInteger(Number(cutQty)) && Number(cutQty) >= 1)) {
            setCutSizeError('Quantity must be a whole number of pieces (1 or more)'); return;
        }
        if (!(sheetLengthMm > 0 && sheetWidthMm > 0)) { setCutSizeError(null); return; }
        const maxSide = Math.max(sheetLengthMm, sheetWidthMm);
        const minSide = Math.min(sheetLengthMm, sheetWidthMm);

        const lMm = cutL !== '' ? toMm(parseFloat(cutL), unit) : null;
        const wMm = cutW !== '' ? toMm(parseFloat(cutW), unit) : null;

        // A single dimension bigger than the sheet's LONGER side can never fit,
        // in any orientation, no matter what the other dimension turns out to
        // be — flag this the moment it's typed, without waiting for both fields.
        if ((lMm !== null && lMm > maxSide) || (wMm !== null && wMm > maxSide)) {
            const badVal = (lMm !== null && lMm > maxSide) ? cutL : cutW;
            setCutSizeError(`${badVal}${unit} exceeds the sheet size (${sheetLengthMm}×${sheetWidthMm}mm)`);
            return;
        }

        // Once both are filled, check the actual pair — piece may be rotated 90°
        // (matches the backend's default allow_rotation behavior), so compare
        // canonically rather than axis-by-axis, otherwise a physically-fitting
        // cut could be rejected just because L/W were typed in the "wrong" order
        // relative to the sheet's own L/W.
        if (lMm !== null && wMm !== null) {
            const fits = Math.max(lMm, wMm) <= maxSide && Math.min(lMm, wMm) <= minSide;
            if (!fits) {
                setCutSizeError(`${cutL}×${cutW}${unit} exceeds the sheet size (${sheetLengthMm}×${sheetWidthMm}mm)`);
                return;
            }
        }

        setCutSizeError(null);
    }, [cutL, cutW, cutQty, unit, pricing]);

    const addCut = () => {
        if (!cutL || !cutW || !cutQty || cutSizeError) return;
        const l = parseFloat(cutL), w = parseFloat(cutW), q = Number(cutQty);
        if (!(l > 0 && w > 0 && Number.isInteger(q) && q >= 1)) return;
        const area = getArea(l, w, unit);
        setCutPieces(prev => [...prev, { l, w, q, u: unit, area, label: `Cut: ${l}×${w}${unit}` }]);
        setCutL(''); setCutW(''); setCutQty('');
    };
    const removeCut = i => setCutPieces(prev => prev.filter((_, idx) => idx !== i));

    const sectionStyle = { background: 'rgba(255,255,255,0.04)', border: '1px solid rgba(255,255,255,0.08)', borderRadius: '0.875rem', padding: '1rem', marginBottom: '0.75rem' };
    const labelStyle = { fontSize: '0.62rem', fontWeight: 700, color: '#475569', letterSpacing: '0.08em', textTransform: 'uppercase', display: 'block', marginBottom: '0.5rem' };
    const chipBtn = (active, color = '#3b82f6') => ({
        padding: '0.3rem 0.75rem', borderRadius: '100px', fontSize: '0.72rem', fontWeight: 700, cursor: 'pointer', border: '1px solid', transition: 'all 0.15s',
        background: active ? `${color}20` : 'transparent',
        borderColor: active ? `${color}50` : 'rgba(255,255,255,0.1)',
        color: active ? color : '#64748b',
    });

    return (
        <div>
            <EditCutPanel editCuts={editCuts} />

            {/* Attribute selectors */}
            {Object.entries(extraAttributes).length > 0 && (
                <div style={missingRequired.length > 0
                    ? { ...sectionStyle, background: 'rgba(251,146,60,0.06)', border: '1px solid rgba(251,146,60,0.4)' }
                    : sectionStyle}>
                    {Object.entries(extraAttributes).map(([key]) => {
                        const isMissing = missingRequired.includes(key);
                        return (
                        <div key={key} style={{ marginBottom: '0.625rem' }}>
                            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.375rem' }}>
                                <span style={isMissing ? { ...labelStyle, color: '#fb923c' } : labelStyle}>
                                    {key}{isSet(presets[key]) ? '' : ' *'}
                                </span>
                                {isMissing
                                    ? <span style={{ fontSize: '0.62rem', fontWeight: 800, color: '#fb923c', letterSpacing: '0.08em' }}>REQUIRED</span>
                                    : key === 'Thickness' && <span style={{ fontSize: '0.65rem', color: '#475569', fontFamily: 'var(--font-mono)' }}>KSH{pricing.priceSqFt}/sqft</span>}
                            </div>
                            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.375rem' }}>
                                {(optionsForKey[key] || []).map(opt => (
                                    <button key={opt} onClick={() => pickChip(key, opt)} style={chipBtn(extraSelections[key] === opt, isMissing ? '#fb923c' : '#06b6d4')}>{opt}</button>
                                ))}
                            </div>
                        </div>
                        );
                    })}
                    {missingRequired.length > 0 && (
                        <p style={{ fontSize: '0.68rem', color: '#fb923c', fontWeight: 700, margin: '0.25rem 0 0' }}>
                            Select {missingRequired.join(' and ')} before adding — glass cut from the wrong sheet can't be undone.
                        </p>
                    )}
                </div>
            )}

            {/* Full / Half sheets */}
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(200px, 1fr))', gap: '0.75rem', marginBottom: '0.75rem' }}>
                <div style={sectionStyle}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.625rem' }}>
                        <span style={{ fontSize: '0.82rem', fontWeight: 700, color: '#e2e8f0' }}>Full Sheet</span>
                        <span style={{ fontSize: '0.68rem', fontWeight: 700, color: '#06b6d4', fontFamily: 'var(--font-mono)' }}>KSH{pricing.priceFull}</span>
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '4px' }}>
                        <button onClick={() => setFullQty(Math.max(0, fullQty - 1))} style={{ width: '32px', height: '32px', borderRadius: '8px', border: 'none', cursor: 'pointer', background: 'rgba(255,255,255,0.07)', color: '#94a3b8', fontSize: '1rem', flexShrink: 0 }}>-</button>
                        <input type="number" value={fullQty === 0 ? '' : fullQty} onChange={e => setFullQty(e.target.value === '' ? 0 : Math.max(0, parseInt(e.target.value) || 0))} placeholder="0" style={{ ...inputStyle, textAlign: 'center', flex: 1 }} />
                        <button onClick={() => setFullQty(fullQty + 1)} style={{ width: '32px', height: '32px', borderRadius: '8px', border: 'none', cursor: 'pointer', background: 'rgba(6,182,212,0.15)', color: '#22d3ee', fontSize: '1rem', flexShrink: 0 }}>+</button>
                    </div>
                    {error && <p style={{ fontSize: '0.65rem', color: '#f87171', fontWeight: 700, marginTop: '4px', animation: 'pulse 1.5s ease-in-out infinite' }}>{error}</p>}
                </div>

                <div style={sectionStyle}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '0.625rem' }}>
                        <span style={{ fontSize: '0.82rem', fontWeight: 700, color: '#e2e8f0' }}>Half Sheet</span>
                        <span style={{ fontSize: '0.68rem', fontWeight: 700, color: '#06b6d4', fontFamily: 'var(--font-mono)' }}>KSH{pricing.priceHalf}</span>
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                        <span style={{ fontSize: '0.78rem', color: '#64748b' }}>{halfQty > 0 ? 'Added' : 'Not added'}</span>
                        <button onClick={() => setHalfQty(halfQty > 0 ? 0 : 1)} style={{
                            width: '44px', height: '24px', borderRadius: '100px', border: 'none', cursor: 'pointer', position: 'relative',
                            background: halfQty > 0 ? 'linear-gradient(135deg, #3b82f6, #06b6d4)' : 'rgba(255,255,255,0.1)',
                            transition: 'background 0.2s',
                        }}>
                            <span style={{ position: 'absolute', top: '3px', left: halfQty > 0 ? '22px' : '3px', width: '18px', height: '18px', borderRadius: '50%', background: '#fff', transition: 'left 0.2s', display: 'block' }} />
                        </button>
                    </div>

                    {halfQty > 0 && halfPreview && (
                        <div style={{ marginTop: '0.75rem', paddingTop: '0.75rem', borderTop: '1px solid rgba(255,255,255,0.06)' }}>
                            <span style={labelStyle}>Split Along</span>
                            <div style={{ display: 'flex', gap: '0.375rem', marginBottom: '0.5rem' }}>
                                {[{ v: 'length', l: 'Length' }, { v: 'width', l: 'Width' }].map(opt => (
                                    <button key={opt.v} onClick={() => setHalfSide(opt.v)} style={{ ...chipBtn(halfSide === opt.v, '#06b6d4'), flex: 1, textAlign: 'center' }}>
                                        {opt.l}
                                    </button>
                                ))}
                            </div>
                            <p style={{ fontSize: '0.68rem', color: '#64748b', margin: 0, fontFamily: 'var(--font-mono)' }}>
                                {halfPreview.l.toFixed(0)}×{halfPreview.w.toFixed(0)}mm each — matching offcut saved automatically
                            </p>
                        </div>
                    )}
                </div>
            </div>

            {/* Cut pieces */}
            <div style={sectionStyle}>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '0.75rem' }}>
                    <span style={{ fontSize: '0.875rem', fontWeight: 700, color: '#e2e8f0' }}>📐 Cut Pieces</span>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem' }}>
                        {product.trackOffcuts && cutPieces.length > 0 && (
                            <button onClick={() => setShowCutPreview(true)} style={{
                                padding: '3px 10px', borderRadius: '6px', border: '1px solid rgba(34,211,238,0.3)',
                                background: 'rgba(6,182,212,0.1)', color: '#22d3ee', fontSize: '0.68rem', fontWeight: 700, cursor: 'pointer',
                            }}>
                                Preview Cuts
                            </button>
                        )}
                        <div style={{ display: 'flex', gap: '2px', background: 'rgba(255,255,255,0.06)', borderRadius: '6px', padding: '2px' }}>
                            {['mm', 'ft', 'inch'].map(u => (
                                <button key={u} onClick={() => setUnit(u)} style={{ ...chipBtn(unit === u), borderRadius: '4px', padding: '2px 8px', fontSize: '0.65rem' }}>{u}</button>
                            ))}
                        </div>
                    </div>
                </div>

                <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.375rem', marginBottom: '0.625rem' }}>
                    <input type="number" placeholder={`L (${unit})`} value={cutL} onChange={e => setCutL(e.target.value)} style={{ ...inputStyle, flex: '1 1 90px', minWidth: 0 }} onFocus={e => { e.target.style.borderColor = 'rgba(6,182,212,0.5)'; }} onBlur={e => { e.target.style.borderColor = 'rgba(255,255,255,0.1)'; }} />
                    <input type="number" placeholder={`W (${unit})`} value={cutW} onChange={e => setCutW(e.target.value)} style={{ ...inputStyle, flex: '1 1 90px', minWidth: 0 }} onFocus={e => { e.target.style.borderColor = 'rgba(6,182,212,0.5)'; }} onBlur={e => { e.target.style.borderColor = 'rgba(255,255,255,0.1)'; }} />
                    <input type="number" placeholder="Qty" value={cutQty} onChange={e => setCutQty(e.target.value)} style={{ ...inputStyle, textAlign: 'center', flex: '0 1 70px', minWidth: 0 }} onFocus={e => { e.target.style.borderColor = 'rgba(6,182,212,0.5)'; }} onBlur={e => { e.target.style.borderColor = 'rgba(255,255,255,0.1)'; }} />
                    <button onClick={addCut} disabled={!!cutSizeError} style={{
                        padding: '0.5rem 0.875rem', borderRadius: '0.5rem', border: 'none',
                        cursor: cutSizeError ? 'not-allowed' : 'pointer',
                        background: cutSizeError ? 'rgba(255,255,255,0.06)' : 'linear-gradient(135deg, #3b82f6, #06b6d4)',
                        color: cutSizeError ? '#334155' : '#fff', fontWeight: 800, fontSize: '0.82rem',
                        flex: '0 0 auto',
                    }}>Add</button>
                </div>
                {cutSizeError && <p style={{ fontSize: '0.65rem', color: '#f87171', fontWeight: 700, margin: '0 0 0.5rem', animation: 'pulse 1.5s ease-in-out infinite' }}>{cutSizeError}</p>}

                {feasibility.checking && (
                    <p style={{ fontSize: '0.68rem', color: '#64748b', margin: '0.5rem 0 0', fontStyle: 'italic' }}>
                        Checking stock…
                    </p>
                )}
                {!feasibility.checking && feasibility.message && (
                    <p style={{ fontSize: '0.68rem', color: '#f87171', fontWeight: 700, margin: '0.5rem 0 0', animation: 'pulse 1.5s ease-in-out infinite' }}>
                        {feasibility.message}
                    </p>
                )}
            </div>

            {/* Summary */}
            {(fullQty > 0 || halfQty > 0 || cutPieces.length > 0) && (
                <div style={{ background: 'rgba(6,182,212,0.05)', border: '1px solid rgba(6,182,212,0.15)', borderRadius: '0.875rem', overflow: 'hidden' }}>
                    <div style={{ padding: '0.625rem 1rem', borderBottom: '1px solid rgba(255,255,255,0.06)', background: 'rgba(0,0,0,0.2)' }}>
                        <span style={labelStyle}>Order Summary</span>
                    </div>
                    <div style={{ maxHeight: '180px', overflowY: 'auto' }} className="custom-scrollbar">
                        {fullQty > 0 && (
                            <div style={{ display: 'flex', justifyContent: 'space-between', padding: '0.625rem 1rem', borderBottom: '1px solid rgba(255,255,255,0.04)', fontSize: '0.78rem' }}>
                                <span style={{ color: '#94a3b8' }}>Full Sheet ×{fullQty}</span>
                                <span style={{ color: '#22d3ee', fontWeight: 700, fontFamily: 'var(--font-mono)' }}>KSH{(fullQty * pricing.priceFull).toLocaleString()}</span>
                            </div>
                        )}
                        {halfQty > 0 && (
                            <div style={{ display: 'flex', justifyContent: 'space-between', padding: '0.625rem 1rem', borderBottom: '1px solid rgba(255,255,255,0.04)', fontSize: '0.78rem' }}>
                                <div>
                                    <span style={{ color: '#94a3b8' }}>Half Sheet ×{halfQty}</span>
                                    <span style={{ color: '#475569', fontSize: '0.65rem', marginLeft: '0.5rem', fontFamily: 'var(--font-mono)' }}>split by {halfSide}</span>
                                </div>
                                <span style={{ color: '#22d3ee', fontWeight: 700, fontFamily: 'var(--font-mono)' }}>KSH{(halfQty * pricing.priceHalf).toLocaleString()}</span>
                            </div>
                        )}
                        {cutPieces.map((cut, i) => (
                            <div key={i} style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', padding: '0.625rem 1rem', borderBottom: '1px solid rgba(255,255,255,0.04)', fontSize: '0.78rem' }}>
                                <div>
                                    <span style={{ color: badPieces[i] ? '#f87171' : '#94a3b8' }}>{cut.label} ×{cut.q}</span>
                                    {badPieces[i] && <span style={{ color: '#f87171', fontSize: '0.65rem', marginLeft: '0.5rem', fontWeight: 700 }}>⚠ {badPieces[i]}</span>}
                                    <span style={{ color: '#475569', fontSize: '0.65rem', marginLeft: '0.5rem', fontFamily: 'var(--font-mono)' }}>{(cut.area * cut.q).toFixed(2)}sqft</span>
                                </div>
                                <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem' }}>
                                    <span style={{ color: '#22d3ee', fontWeight: 700, fontFamily: 'var(--font-mono)' }}>KSH{(cut.area * cut.q * pricing.priceSqFt).toFixed(0)}</span>
                                    <button onClick={() => removeCut(i)} style={{ background: 'none', border: 'none', color: '#475569', cursor: 'pointer', fontSize: '0.875rem', padding: 0, transition: 'color 0.15s' }}
                                    onMouseEnter={e => { e.currentTarget.style.color = '#f87171'; }} onMouseLeave={e => { e.currentTarget.style.color = '#475569'; }}>×</button>
                                </div>
                            </div>
                        ))}
                    </div>
                </div>
            )}

            {showCutPreview && (
                <CutPreviewModal
                    productId={product.id}
                    variantId={pricing.variantId}
                    cutPieces={cutPieces}
                    edit={editingOrderId ? {
                        orderId: editingOrderId, itemId: editCuts.sourceItemId,
                        answers: apiAnswersKey ? JSON.parse(apiAnswersKey) : null,
                    } : null}
                    onClose={() => setShowCutPreview(false)}
                />
            )}
        </div>
    );
});

export default GlassCalculator;
