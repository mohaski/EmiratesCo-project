import CuttingInstructions from './CuttingInstructions';
import { REVIEW_THEME, groupJointGlassSources } from '../../utils/cuttingInstructionFormat';

const CorrectButton = ({ onClick, children }) => (
    <button
        type="button"
        onClick={onClick}
        style={{
            flexShrink: 0, background: 'rgba(245,158,11,0.1)', border: '1px solid rgba(245,158,11,0.25)',
            color: '#fbbf24', fontSize: '0.68rem', fontWeight: 700, padding: '2px 9px',
            borderRadius: '100px', cursor: 'pointer', whiteSpace: 'nowrap',
        }}
    >{children}</button>
);

/** An order item's cuts as its worksheet prints them. `onCorrect(target)`, when given, puts a
 * button on every cut that can be corrected; `target` is what CutCorrection takes.
 *
 * Bars go line by line. Glass is merged per physical sheet (groupJointGlassSources), so a sheet
 * packed across several lines shows once, with every cut and the real leftovers together,
 * instead of per-line fragments of which only one could be corrected. */
export default function ItemCuts({ item, onCorrect = null, actionLabel = 'Correct' }) {
    const lineItems = item.details?.lineItems || [];
    const target = { itemId: item.itemId, productId: item.productId, variantId: item.variantId };
    const button = (t) => <CorrectButton onClick={() => onCorrect(t)}>{actionLabel}</CorrectButton>;
    return (
        <>
            {lineItems.map((li, lineIdx) => {
                const sources = (li.offcut_sources || []).filter(s => !('cuts' in s));
                return sources.length > 0 && (
                    <div key={lineIdx} style={{ marginTop: '0.375rem' }}>
                        <CuttingInstructions sources={sources} theme={REVIEW_THEME}
                            renderActions={onCorrect && (src => (src.superseded ? null : button({
                                ...target, kind: 'profile', lineIdx, eventIdx: li.offcut_sources.indexOf(src), event: src,
                            })))} />
                    </div>
                );
            })}
            {groupJointGlassSources(lineItems).map((group, gi) => (
                <div key={`glass-${gi}`} style={{ marginTop: '0.375rem' }}>
                    <CuttingInstructions sources={[group.mergedSrc]} theme={REVIEW_THEME}
                        // Also when nothing was left over: the cutter may still have used another piece.
                        renderActions={onCorrect && (src => ((src.cuts || []).length + (src.remainders_created || []).length === 0 ? null : button({
                            ...target, kind: 'glass', lineIdx: group.ownerLineIdx, eventIdx: group.ownerEventIdx,
                            cutOrigins: group.cutOrigins, event: src,
                        })))} />
                </div>
            ))}
        </>
    );
}
