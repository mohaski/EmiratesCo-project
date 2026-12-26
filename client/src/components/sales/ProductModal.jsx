import { useState, useCallback } from 'react';
import ProfileCalculator from './calculators/ProfileCalculator';
import GlassCalculator from './calculators/GlassCalculator';
import AccessoryCalculator from './calculators/AccessoryCalculator';
import DynamicCalculator from './calculators/DynamicCalculator';
import StandardCalculator from './calculators/StandardCalculator';
import { getProfileColorHex, tileGradient, isProfileCategory, isGlassCategory, isAccessoryCategory } from '../../utils/colors';

export default function ProductModal({ product, isOpen, onClose, onAddToOrder, color, initialDetails, source = 'sales', cart = [], cartIndex = null }) {
    const [total, setTotal] = useState(0);
    const [details, setDetails] = useState(null);

    // Editing a saved order: whatever the calculator reports, the line stays linked to the
    // saved item it came from (see SalesDashboard's edit-mode mapping).
    const sourceItemId = initialDetails?._sourceItemId;
    const sourceSnapshot = initialDetails?._source;
    const handleUpdate = useCallback((newTotal, newDetails) => {
        setTotal(newTotal);
        setDetails(sourceItemId && newDetails
            ? { ...newDetails, _sourceItemId: sourceItemId, _source: sourceSnapshot }
            : newDetails);
    }, [sourceItemId, sourceSnapshot]);

    // Attributes the cashier hasn't picked yet (utils/attributePicks; a profile's Color and
    // Length start pre-set, see ProfileCalculator).
    const missingAttributes = details?.missingAttributes || [];
    // Everything picked, but no item has those choices together.
    const attributeError = details?.attributeError || null;
    // A line with no price set (glass): never sold or quoted for nothing.
    const priceError = details?.priceError || null;
    const [saving, setSaving] = useState(false);

    const handleAdd = () => {
        const isStockValid = details?.isValid !== false;
        if (source === 'sales' && !isStockValid) return;
        // Unlike the stock check, an unpicked attribute blocks invoices too: the
        // wrong thickness or colour on a quote becomes the wrong goods later.
        if (missingAttributes.length > 0 || attributeError || priceError) return;
        if (total <= 0 || saving) return;
        const result = onAddToOrder({ id: product.id, name: product.name, category: product.category, totalPrice: total, details });
        // In a sale window the add is a save on the server, and can be refused (the stock went
        // to another till since the check, the window expired). Stay open with everything the
        // cashier entered; the reason is already on screen.
        if (result && typeof result.then === 'function') {
            setSaving(true);
            result.then(() => { setSaving(false); onClose(); }, () => setSaving(false));
            return;
        }
        onClose();
    };

    if (!isOpen || !product) return null;

    const isProfile = isProfileCategory(product.category);
    const isGlass = isGlassCategory(product.category);
    const isAccessory = isAccessoryCategory(product.category);
    const isDynamic = !!product.variants;
    const canProceed = !saving && total > 0 && missingAttributes.length === 0 && !attributeError && !priceError && (source !== 'sales' || details?.isValid !== false);

    const categoryColor = isProfile ? '#a855f7' : isGlass ? '#06b6d4' : isAccessory ? '#22c55e' : '#3b82f6';
    // A profile's colour starts on the sales page's colour (`color`) and can be changed for
    // this item in its calculator - show the item's own colour.
    const shownColor = isProfile ? (details ? details.color : color) : null;
    const matchedColorHex = isProfile ? getProfileColorHex(shownColor) : null;

    return (
        <div style={{ position: 'absolute', inset: 0, zIndex: 50, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '1rem' }}>
            <div style={{ position: 'absolute', inset: 0, background: 'rgba(9,14,26,0.8)', backdropFilter: 'blur(8px)' }} onClick={onClose} />

            <div style={{
                position: 'relative', width: '100%', maxWidth: '780px',
                background: 'linear-gradient(145deg, rgba(13,20,38,0.99), rgba(9,14,26,0.99))',
                border: '1px solid rgba(255,255,255,0.1)',
                borderRadius: '1.5rem', overflow: 'hidden',
                boxShadow: `0 32px 80px rgba(0,0,0,0.7), 0 0 0 1px ${categoryColor}20`,
                maxHeight: '90vh', display: 'flex', flexDirection: 'column',
                animation: 'fadeInScale 0.2s ease',
            }}>
                {/* Header tile — reflects the selected color in profile sections, category tint elsewhere */}
                <div className="product-tile" style={{
                    position: 'relative', height: '140px', flexShrink: 0, overflow: 'hidden',
                    background: matchedColorHex ? tileGradient(matchedColorHex) : `linear-gradient(135deg, ${categoryColor}30 0%, rgba(9,14,26,0.85) 60%, rgba(9,14,26,0.98) 100%)`,
                }}>
                    <div style={{ position: 'absolute', inset: 0, background: 'linear-gradient(to top, rgba(9,14,26,0.92) 0%, transparent 55%)' }} />

                    {/* Close button */}
                    <button onClick={onClose} style={{
                        position: 'absolute', top: '1rem', right: '1rem',
                        width: '32px', height: '32px', borderRadius: '50%',
                        background: 'rgba(0,0,0,0.4)', border: '1px solid rgba(255,255,255,0.15)',
                        color: '#94a3b8', cursor: 'pointer', display: 'flex', alignItems: 'center', justifyContent: 'center',
                        fontSize: '0.875rem', transition: 'all 0.2s',
                    }}
                    onMouseEnter={e => { e.currentTarget.style.background = 'rgba(239,68,68,0.3)'; e.currentTarget.style.color = '#fff'; }}
                    onMouseLeave={e => { e.currentTarget.style.background = 'rgba(0,0,0,0.4)'; e.currentTarget.style.color = '#94a3b8'; }}
                    >✕</button>

                    {/* Product name overlay */}
                    <div style={{ position: 'absolute', bottom: '1rem', left: '1.5rem' }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', marginBottom: '0.25rem' }}>
                            <span style={{
                                fontSize: '0.62rem', fontWeight: 700, letterSpacing: '0.1em', textTransform: 'uppercase',
                                background: `${categoryColor}25`, border: `1px solid ${categoryColor}40`,
                                color: categoryColor, borderRadius: '4px', padding: '2px 8px',
                            }}>
                                {product.category.toUpperCase().replace('-', ' ')}
                            </span>
                            {isProfile && shownColor && (
                                <span style={{ fontSize: '0.62rem', fontWeight: 700, background: 'rgba(255,255,255,0.12)', border: '1px solid rgba(255,255,255,0.2)', borderRadius: '4px', padding: '2px 8px', color: '#e2e8f0', display: 'flex', alignItems: 'center', gap: '4px' }}>
                                    <span style={{ width: '8px', height: '8px', borderRadius: '50%', background: matchedColorHex || '#FFD700', display: 'inline-block' }} />
                                    {shownColor}
                                </span>
                            )}
                        </div>
                        <h2 style={{ fontSize: '1.5rem', fontWeight: 900, color: '#f1f5f9', margin: 0, textShadow: '0 2px 8px rgba(0,0,0,0.5)' }}>{product.name}</h2>
                    </div>
                </div>

                {/* Calculator content */}
                <div style={{ flex: 1, overflowY: 'auto', padding: '1.25rem 1.5rem' }} className="custom-scrollbar">
                    {isProfile ? <ProfileCalculator key={product.id} product={product} color={color} initialDetails={initialDetails} onUpdate={handleUpdate} cart={cart} cartIndex={cartIndex} source={source} />
                        : isGlass ? <GlassCalculator key={product.id} product={product} initialDetails={initialDetails} onUpdate={handleUpdate} cartIndex={cartIndex} />
                            : isAccessory ? <AccessoryCalculator key={product.id} product={product} initialDetails={initialDetails} onUpdate={handleUpdate} />
                                : isDynamic ? <DynamicCalculator key={product.id} product={product} initialDetails={initialDetails} onUpdate={handleUpdate} />
                                    : <StandardCalculator key={product.id} product={product} initialDetails={initialDetails} onUpdate={handleUpdate} />}
                </div>

                {/* Footer */}
                <div style={{
                    padding: '1rem 1.5rem',
                    borderTop: '1px solid rgba(255,255,255,0.08)',
                    background: 'rgba(0,0,0,0.3)',
                    display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: '0.75rem',
                    flexShrink: 0,
                }}>
                    <div>
                        <p style={{ fontSize: '0.65rem', fontWeight: 700, color: '#475569', letterSpacing: '0.08em', textTransform: 'uppercase', margin: '0 0 2px' }}>Total</p>
                        <p style={{ fontSize: '1.75rem', fontWeight: 900, color: '#f1f5f9', margin: 0, fontFamily: 'var(--font-mono)', letterSpacing: '-0.02em' }}>
                            KSH<span style={{ color: '#60a5fa' }}>{total.toLocaleString()}</span>
                        </p>
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem' }}>
                    {missingAttributes.length > 0 ? (
                        <span style={{ fontSize: '0.7rem', fontWeight: 700, color: '#fb923c' }}>
                            Select {missingAttributes.join(' & ')} first
                        </span>
                    ) : (attributeError || priceError) && (
                        <span style={{ fontSize: '0.7rem', fontWeight: 700, color: '#f87171', maxWidth: '320px' }}>
                            {attributeError || priceError}
                        </span>
                    )}
                    <button onClick={handleAdd} disabled={!canProceed} style={{
                        padding: '0.875rem 2rem', borderRadius: '0.875rem', border: 'none', cursor: canProceed ? 'pointer' : 'not-allowed',
                        background: canProceed ? `linear-gradient(135deg, ${categoryColor}, ${isProfile ? '#06b6d4' : isGlass ? '#3b82f6' : isAccessory ? '#16a34a' : '#06b6d4'})` : 'rgba(255,255,255,0.06)',
                        color: canProceed ? '#fff' : '#334155', fontWeight: 800, fontSize: '0.9rem',
                        boxShadow: canProceed ? `0 4px 20px ${categoryColor}40` : 'none',
                        transition: 'all 0.2s', transform: 'translateY(0)',
                    }}
                    onMouseEnter={e => { if (canProceed) e.currentTarget.style.transform = 'translateY(-1px)'; }}
                    onMouseLeave={e => { e.currentTarget.style.transform = 'translateY(0)'; }}
                    >
                        {saving ? 'Saving…' : source === 'invoice' ? '+ Add to Invoice' : '+ Add to Order'}
                    </button>
                    </div>
                </div>
            </div>
        </div>
    );
}
