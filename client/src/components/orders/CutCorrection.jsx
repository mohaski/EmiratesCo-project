import api from '../../services/api';
import CorrectOffcutModal from './CorrectOffcutModal';
import CorrectProfileOffcutModal from './CorrectProfileOffcutModal';

/** The correction screen for one cut. `target` comes from ItemCuts; `order` is { orderId, items }
 * as this screen shows it. `onSaved` runs once the correction is stored. */
export default function CutCorrection({ target, order, onClose, onSaved }) {
    const glass = target.kind === 'glass';
    const Modal = glass ? CorrectOffcutModal : CorrectProfileOffcutModal;

    // The modals build the full request; the same payload drives their live preview.
    const save = async (payload) => {
        // Events are addressed by position and a correction shifts positions, so the server
        // refuses (409) if the event there now isn't the one shown here.
        const item = (order.items || []).find(i => i.itemId === payload.item_id);
        const event = item?.details?.lineItems?.[payload.line_idx]?.offcut_sources?.[payload.event_idx];
        const request = event ? { ...payload, expected_event: event } : payload;
        await (glass ? api.orderService.correctOffcutEvent(order.orderId, request)
            : api.orderService.correctProfileOffcutEvent(order.orderId, request));
        await onSaved();
    };

    return (
        <Modal event={target.event} orderId={order.orderId} target={target}
            productId={target.productId} variantId={target.variantId} onClose={onClose} onConfirm={save} />
    );
}
