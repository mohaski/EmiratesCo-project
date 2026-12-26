import { useState, useEffect, useMemo, memo } from 'react';
import { heldByEditedItem } from '../../../utils/editHoldings';
import { applyPick, fillPresets, isSet, missingPicks, onlyChoices, pickedVariant, presetPicks, savedVariantPicks, settlePicks } from '../../../utils/attributePicks';

const DynamicCalculator = memo(({ product, initialDetails, onUpdate }) => {
    const attributeKeys = useMemo(() => Object.keys(product.attributes || {}), [product.attributes]);
    const hasVariants = product.variants?.length > 0;

    // Every attribute is picked by hand (utils/attributePicks) unless the CEO switched it to
    // pre-select; a reopened item comes back as it was sold.
    const presets = useMemo(() => presetPicks(product.defaultAttributes, attributeKeys), [product.defaultAttributes, attributeKeys]);
    const [selections, setSelections] = useState(() => {
        const only = onlyChoices(product.variants, attributeKeys);
        const sold = savedVariantPicks(product.variants, initialDetails?.variantId);
        const base = initialDetails?.selections ? { ...only, ...initialDetails.selections } : sold ? { ...only, ...sold } : only;
        return fillPresets(product.variants, attributeKeys, base, presets);
    });

    const [qty, setQty] = useState(initialDetails?.qty || 1);
    const [error, setError] = useState(null);

    // The variants changed under the picks: drop what no longer exists, to be chosen again -
    // a switched-on attribute left blank takes its preset once that is possible again.
    useEffect(() => {
        if (hasVariants) setSelections(prev => fillPresets(product.variants, attributeKeys, settlePicks(product.variants, attributeKeys, prev), presets));
    }, [hasVariants, product.variants, attributeKeys, presets]);
    const pickChip = (key, opt) => setSelections(prev => {
        // Clicking the chosen value again un-picks it; a switched-on attribute then goes back to
        // its preset where that fits (so clicking the preset itself changes nothing).
        return fillPresets(product.variants, attributeKeys, applyPick(product.variants, prev, key, opt), presets);
    });

    const missingAttributes = useMemo(
        () => (hasVariants ? missingPicks(product.variants, attributeKeys, selections) : []),
        [hasVariants, product.variants, attributeKeys, selections]);
    // The variant the picks name - never the first partial match.
    const activeVariant = useMemo(
        () => (hasVariants ? pickedVariant(product.variants, attributeKeys, selections) : null),
        [hasVariants, product.variants, selections, attributeKeys]);
    const attributeError = hasVariants && missingAttributes.length === 0 && !activeVariant
        ? 'No item matches these choices — change one.' : null;

    // Until the picks name a variant there is no price: falling back to the product's own
    // price sold an unpicked item at whatever that was.
    const currentPrice = activeVariant ? activeVariant.price : hasVariants ? 0 : (product.priceFull || product.price || 0);
    const stockCount = activeVariant?.stock;

    useEffect(() => {
        let isValid = missingAttributes.length === 0 && !attributeError;
        if (activeVariant && stockCount !== undefined) {
            // Editing: the item's own units come back before the new quantity is taken.
            const available = stockCount + heldByEditedItem(initialDetails, activeVariant.variantId || activeVariant.id);
            if (qty > available) { setError(`Only ${available} items available in stock`); isValid = false; }
            else setError(null);
        } else setError(null);

        const total = qty * currentPrice;
        const variantName = attributeKeys.map(k => selections[k]).filter(Boolean).join(' - ');
        onUpdate(total, {
            selections, qty, variantId: activeVariant?.variantId || activeVariant?.id, description: variantName, isDynamic: true, isValid,
            ...(missingAttributes.length > 0 ? { missingAttributes } : {}), ...(attributeError ? { attributeError } : {}),
        });
    }, [qty, currentPrice, selections, activeVariant, onUpdate, attributeKeys, stockCount, initialDetails, missingAttributes, attributeError]);

    const labelStyle = { fontSize: '0.62rem', fontWeight: 700, color: '#475569', letterSpacing: '0.08em', textTransform: 'uppercase' };
    const sectionStyle = { background: 'rgba(255,255,255,0.04)', border: '1px solid rgba(255,255,255,0.08)', borderRadius: '0.875rem', padding: '1rem', marginBottom: '0.75rem' };
    const chipBtn = (active) => ({
        padding: '0.3rem 0.875rem', borderRadius: '100px', fontSize: '0.72rem', fontWeight: 700,
        cursor: 'pointer', border: '1px solid', transition: 'all 0.15s',
        background: active ? 'rgba(59,130,246,0.15)' : 'transparent',
        borderColor: active ? 'rgba(59,130,246,0.4)' : 'rgba(255,255,255,0.1)',
        color: active ? '#60a5fa' : '#64748b',
    });

    return (
        <div>
            {/* Attribute Selectors */}
            {attributeKeys.length > 0 && (
                <div style={missingAttributes.length > 0 ? { ...sectionStyle, background: 'rgba(251,146,60,0.06)', border: '1px solid rgba(251,146,60,0.4)' } : sectionStyle}>
                    {attributeKeys.map(key => {
                        const isMissing = missingAttributes.includes(key);
                        return (
                        <div key={key} style={{ marginBottom: '0.625rem' }}>
                            <span style={{ ...labelStyle, display: 'block', marginBottom: '0.375rem', ...(isMissing ? { color: '#fb923c' } : {}) }}>
                                {key}{isSet(presets[key]) ? '' : ' *'}{isMissing ? ' — required' : ''}
                            </span>
                            <div style={{ display: 'flex', flexWrap: 'wrap', gap: '0.375rem' }}>
                                {product.attributes[key].map(opt => (
                                    <button key={opt} onClick={() => pickChip(key, opt)} style={chipBtn(selections[key] === opt)}>{opt}</button>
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

            {/* Price / Stock Display */}
            <div style={{ ...sectionStyle, textAlign: 'center', padding: '0.875rem' }}>
                {activeVariant ? (
                    <>
                        <p style={{ fontSize: '1.75rem', fontWeight: 900, fontFamily: 'var(--font-mono)', color: '#f1f5f9', margin: 0 }}>
                            KSH{currentPrice.toLocaleString()}
                        </p>
                        {stockCount !== undefined && (
                            <p style={{ fontSize: '0.72rem', fontWeight: 700, color: stockCount > 0 ? '#4ade80' : '#f87171', margin: '4px 0 0' }}>
                                {stockCount > 0 ? `${stockCount} in Stock` : 'Out of Stock'}
                            </p>
                        )}
                    </>
                ) : (
                    <p style={{ fontSize: '0.82rem', color: '#334155', fontStyle: 'italic', margin: 0 }}>Select options above</p>
                )}
            </div>

            {/* Quantity */}
            <div style={{ ...sectionStyle, display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                <div>
                    <p style={{ ...labelStyle, display: 'block', marginBottom: '2px' }}>Quantity</p>
                    <p style={{ fontSize: '0.68rem', color: '#475569', margin: 0, fontFamily: 'var(--font-mono)' }}>
                        Total: KSH{(qty * currentPrice).toLocaleString()}
                    </p>
                </div>
                <div style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
                    <button onClick={() => setQty(Math.max(1, qty - 1))} style={{ width: '32px', height: '32px', borderRadius: '8px', border: 'none', cursor: 'pointer', background: 'rgba(255,255,255,0.07)', color: '#94a3b8', fontSize: '1rem', fontWeight: 700 }}>-</button>
                    <span style={{ fontSize: '1.5rem', fontWeight: 900, fontFamily: 'var(--font-mono)', color: error ? '#f87171' : '#f1f5f9', width: '48px', textAlign: 'center' }}>{qty}</span>
                    <button onClick={() => setQty(qty + 1)} style={{ width: '32px', height: '32px', borderRadius: '8px', border: 'none', cursor: 'pointer', background: 'rgba(59,130,246,0.15)', color: '#60a5fa', fontSize: '1rem', fontWeight: 700 }}>+</button>
                </div>
            </div>

            {error && (
                <p style={{ fontSize: '0.7rem', color: '#f87171', fontWeight: 700, margin: '0', animation: 'pulse 1.5s ease-in-out infinite' }}>{error}</p>
            )}
        </div>
    );
});

export default DynamicCalculator;
