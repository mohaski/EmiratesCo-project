import { useMemo } from 'react';
import { variantGroups, sharedAttributes, isColorKey } from '../../utils/variantOrder';
import { getProfileColorHex } from '../../utils/colors';

// The variant cards of Stock Control's Restock and Add Offcuts, in one fixed order
// (utils/variantOrder): grouped under the first attribute - a profile's colour, a glass
// sheet's thickness - with each card named by the rest; what every variant shares is said
// once above them. Nothing is chosen here on its own;
// the modal decides what starts selected (only a product's single variant does).
export default function VariantPicker({ product, isSelected, onSelect, detail, accent = ['#3b82f6', '#06b6d4'], minCard = 90 }) {
    const groups = useMemo(() => variantGroups(product), [product]);
    const shared = useMemo(() => sharedAttributes(product), [product]);
    const grouped = groups.length > 1 || groups[0]?.key != null;
    const [from, to] = accent;

    return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: grouped ? '0.875rem' : 0 }}>
            {shared.length > 0 && (
                <div style={{ fontSize: '0.7rem', color: '#64748b', marginBottom: grouped ? 0 : '0.5rem' }}>
                    All variants: {shared.map(a => `${a.key} ${a.value}`).join(' · ')}
                </div>
            )}
            {groups.map(g => {
                const hex = g.key && isColorKey(g.key) ? getProfileColorHex(g.value) : null;
                return (
                    <div key={`${g.key}:${g.value}`}>
                        {grouped && (
                            <div style={{ display: 'flex', alignItems: 'center', gap: '0.375rem', marginBottom: '0.375rem', fontSize: '0.7rem', fontWeight: 700, color: '#94a3b8' }}>
                                {hex && <span style={{ width: '10px', height: '10px', borderRadius: '50%', background: hex, border: '1px solid rgba(255,255,255,0.3)' }} />}
                                <span>{g.value == null ? `No ${g.key}` : isColorKey(g.key) ? g.value : `${g.key}: ${g.value}`}</span>
                            </div>
                        )}
                        <div role="group" aria-label={grouped ? (g.value ?? `No ${g.key}`) : 'Variants'}
                            style={{ display: 'grid', gridTemplateColumns: `repeat(auto-fill, minmax(${minCard}px, 1fr))`, gap: '0.5rem' }}>
                            {g.items.map(({ variant, label }) => {
                                const on = isSelected(variant);
                                return (
                                    <button key={variant.id} type="button" onClick={() => onSelect(variant)} aria-pressed={on}
                                        title={variant.name || label}
                                        style={{
                                            padding: '0.625rem', borderRadius: '0.625rem', cursor: 'pointer', transition: 'all 0.15s', textAlign: 'center',
                                            background: on ? `linear-gradient(135deg, ${from}, ${to})` : 'rgba(255,255,255,0.05)',
                                            border: `1px solid ${on ? 'rgba(255,255,255,0.35)' : 'rgba(255,255,255,0.08)'}`,
                                            color: on ? '#fff' : '#94a3b8',
                                            boxShadow: on ? `0 4px 16px ${from}55` : 'none',
                                        }}>
                                        <div style={{ fontSize: '0.78rem', fontWeight: 700 }}>{label}</div>
                                        {detail && (
                                            <div style={{ fontSize: '0.65rem', fontFamily: 'var(--font-mono)', opacity: 0.7, marginTop: '2px' }}>
                                                {detail(variant)}
                                            </div>
                                        )}
                                    </button>
                                );
                            })}
                        </div>
                    </div>
                );
            })}
        </div>
    );
}
