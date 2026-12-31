import VariantPicker from './VariantPicker';
import { variantLabel } from '../../utils/variantOrder';

const AddStockModal = ({
    isOpen, onClose, product, selectedVariant, onVariantSelect, stockToAdd, onStockChange, onConfirm,
    canAddPcs, restockUnit = 'box', onUnitChange, packagedFactor = 1,
}) => {
    if (!isOpen || !product) return null;
    const canConfirm = !!selectedVariant && !!stockToAdd && parseInt(stockToAdd) > 0;

    const darkInput = {
        background: 'rgba(255,255,255,0.06)', border: '1px solid rgba(255,255,255,0.1)',
        borderRadius: '0.75rem', color: '#f1f5f9', outline: 'none', transition: 'border-color 0.2s',
        fontFamily: 'var(--font-mono)',
    };

    const chipBtn = (active) => ({
        padding: '0.375rem 1rem', borderRadius: '100px', fontSize: '0.75rem', fontWeight: 700,
        cursor: 'pointer', border: '1px solid', transition: 'all 0.15s',
        background: active ? 'rgba(59,130,246,0.15)' : 'transparent',
        borderColor: active ? 'rgba(59,130,246,0.4)' : 'rgba(255,255,255,0.1)',
        color: active ? '#60a5fa' : '#64748b',
    });

    return (
        <div style={{
            position: 'fixed', inset: 0, zIndex: 50, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '1rem',
            background: 'rgba(9,14,26,0.85)', backdropFilter: 'blur(10px)',
        }}>
            <div style={{
                width: '100%', maxWidth: '480px', maxHeight: 'min(680px, calc(100dvh - 2rem))',
                background: 'linear-gradient(145deg, rgba(13,20,38,0.99), rgba(9,14,26,0.99))',
                border: '1px solid rgba(255,255,255,0.1)',
                borderRadius: '1.5rem', overflow: 'hidden',
                boxShadow: '0 32px 80px rgba(0,0,0,0.6), 0 0 0 1px rgba(59,130,246,0.1)',
                animation: 'fadeInScale 0.2s ease',
                display: 'flex', flexDirection: 'column',
            }}>
                {/* Header */}
                <div className="modal-header-pad" style={{
                    padding: '1.5rem 2rem', textAlign: 'center', flexShrink: 0,
                    borderBottom: '1px solid rgba(255,255,255,0.07)',
                    background: 'linear-gradient(135deg, rgba(59,130,246,0.08), rgba(6,182,212,0.04))',
                }}>
                    <div style={{
                        width: '56px', height: '56px', borderRadius: '14px', margin: '0 auto 0.875rem',
                        background: 'linear-gradient(135deg, rgba(59,130,246,0.2), rgba(6,182,212,0.15))',
                        border: '1px solid rgba(59,130,246,0.3)',
                        display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: '1.5rem',
                    }}>📦</div>
                    <h3 style={{ fontSize: '1.1rem', fontWeight: 800, color: '#f1f5f9', margin: '0 0 4px' }}>Restock Product</h3>
                    <p style={{ fontSize: '0.78rem', color: '#64748b', margin: 0 }}>{product.name}</p>
                </div>

                <div className="modal-body-pad" style={{ padding: '1.5rem 2rem', flex: 1, overflowY: 'auto', minHeight: 0 }}>
                    {/* Variant selector - nothing is chosen for you (a single variant excepted) */}
                    <div style={{ marginBottom: '1.5rem' }}>
                        <label style={{ fontSize: '0.65rem', fontWeight: 700, color: selectedVariant ? '#475569' : '#fb923c', letterSpacing: '0.08em', textTransform: 'uppercase', display: 'block', marginBottom: '0.625rem' }}>
                            Select Variant{selectedVariant ? '' : ' *'}
                        </label>
                        <VariantPicker
                            product={product}
                            isSelected={v => variantLabel(v) === selectedVariant}
                            onSelect={v => onVariantSelect(variantLabel(v))}
                            detail={v => product.stockVariants[variantLabel(v)] ?? 0}
                        />
                    </div>

                    {/* Qty input */}
                    <div style={{ marginBottom: '1.5rem' }}>
                        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: '0.625rem' }}>
                            <label style={{ fontSize: '0.65rem', fontWeight: 700, color: '#475569', letterSpacing: '0.08em', textTransform: 'uppercase' }}>
                                {restockUnit === 'pcs' ? 'Pieces to Add' : 'Quantity to Add'}
                            </label>
                            {canAddPcs && (
                                <div style={{ display: 'flex', gap: '0.375rem' }}>
                                    <button onClick={() => onUnitChange('box')} style={chipBtn(restockUnit === 'box')}>Box</button>
                                    <button onClick={() => onUnitChange('pcs')} style={chipBtn(restockUnit === 'pcs')}>Pcs</button>
                                </div>
                            )}
                        </div>
                        <div style={{ position: 'relative' }}>
                            <button onClick={() => onStockChange(Math.max(0, (parseInt(stockToAdd) || 0) - 1).toString())} style={{
                                position: 'absolute', left: '0.5rem', top: '50%', transform: 'translateY(-50%)',
                                width: '36px', height: '36px', borderRadius: '8px', border: 'none', cursor: 'pointer',
                                background: 'rgba(255,255,255,0.07)', color: '#94a3b8', fontSize: '1.25rem', transition: 'all 0.15s',
                                display: 'flex', alignItems: 'center', justifyContent: 'center',
                            }}>−</button>
                            <input type="number" autoFocus placeholder="0" value={stockToAdd} onChange={e => onStockChange(e.target.value)} onKeyDown={e => e.key === 'Enter' && onConfirm()}
                                className="qty-input-lg"
                                style={{ ...darkInput, width: '100%', textAlign: 'center', fontSize: '2.5rem', fontWeight: 900, padding: '1rem 3.25rem', boxSizing: 'border-box' }}
                                onFocus={e => { e.target.style.borderColor = 'rgba(59,130,246,0.5)'; }}
                                onBlur={e => { e.target.style.borderColor = 'rgba(255,255,255,0.1)'; }}
                            />
                            <button onClick={() => onStockChange(((parseInt(stockToAdd) || 0) + 1).toString())} style={{
                                position: 'absolute', right: '0.5rem', top: '50%', transform: 'translateY(-50%)',
                                width: '36px', height: '36px', borderRadius: '8px', border: 'none', cursor: 'pointer',
                                background: 'rgba(59,130,246,0.15)', color: '#60a5fa', fontSize: '1.25rem', transition: 'all 0.15s',
                                display: 'flex', alignItems: 'center', justifyContent: 'center',
                            }}>+</button>
                        </div>
                        {selectedVariant ? (
                            <p style={{ textAlign: 'center', fontSize: '0.72rem', color: '#475569', marginTop: '0.5rem', fontFamily: 'var(--font-mono)' }}>
                                <span style={{ color: '#cbd5e1', fontWeight: 700 }}>{selectedVariant}</span> · New total: <span style={{ color: '#60a5fa', fontWeight: 700 }}>
                                    {restockUnit === 'pcs'
                                        // Current stock is displayed in the variant's own pack unit (boxes) —
                                        // convert to pieces to add the entered piece-count on the same footing.
                                        ? Math.round((product.stockVariants[selectedVariant] || 0) * packagedFactor) + (parseInt(stockToAdd) || 0)
                                        : (product.stockVariants[selectedVariant] || 0) + (parseInt(stockToAdd) || 0)}
                                </span> {restockUnit === 'pcs' ? 'pcs' : ''}
                            </p>
                        ) : (
                            <p role="alert" style={{ textAlign: 'center', fontSize: '0.75rem', color: '#fb923c', marginTop: '0.5rem', fontWeight: 600 }}>
                                Pick the variant you are restocking above.
                            </p>
                        )}
                    </div>
                </div>

                {/* Footer */}
                <div className="modal-footer-pad" style={{ padding: '0 2rem 1.5rem', display: 'flex', gap: '0.75rem', flexShrink: 0, flexWrap: 'wrap' }}>
                    <button onClick={onClose} style={{
                        flex: '1 1 130px', padding: '0.875rem', borderRadius: '0.875rem', border: '1px solid rgba(255,255,255,0.08)',
                        background: 'transparent', color: '#64748b', fontWeight: 700, cursor: 'pointer', transition: 'all 0.15s', fontSize: '0.875rem',
                    }}
                    onMouseEnter={e => { e.currentTarget.style.background = 'rgba(255,255,255,0.05)'; }}
                    onMouseLeave={e => { e.currentTarget.style.background = 'transparent'; }}
                    >Cancel</button>
                    <button onClick={onConfirm} disabled={!canConfirm} style={{
                        flex: '1 1 160px', padding: '0.875rem', borderRadius: '0.875rem', border: 'none',
                        cursor: canConfirm ? 'pointer' : 'not-allowed',
                        background: canConfirm ? 'linear-gradient(135deg, #3b82f6, #06b6d4)' : 'rgba(255,255,255,0.06)',
                        color: canConfirm ? '#fff' : '#334155',
                        fontWeight: 800, fontSize: '0.875rem',
                        boxShadow: canConfirm ? '0 4px 16px rgba(59,130,246,0.3)' : 'none',
                        transition: 'all 0.2s',
                    }}>Confirm Restock ✓</button>
                </div>
            </div>
        </div>
    );
};

export default AddStockModal;
