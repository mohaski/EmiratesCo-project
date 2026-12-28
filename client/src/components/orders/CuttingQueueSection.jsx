import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import api from '../../services/api';
import { useAuth } from '../../context/AuthContext';
import { useToast } from '../../context/ToastContext';
import { wsEvents } from '../../utils/wsEvents';
import { parseServerDate, shopDay } from '../../utils/dates';
import { worksheetChange } from '../../utils/cuttingInstructionFormat';
import { groupByDay, itemIdsOf, matchesQuery, tickState, toggled } from '../../utils/cuttingQueue';
import { extractErrorMessage } from '../../utils/toast';
import ConfirmationModal from '../common/ConfirmationModal';
import CutCorrection from './CutCorrection';
import ItemCuts from './ItemCuts';

const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
const sectionTitle = { fontSize: '0.9rem', fontWeight: 800, color: '#f1f5f9', margin: 0 };
const quietButton = {
    padding: '0.4rem 0.875rem', borderRadius: '0.625rem', border: '1px solid rgba(255,255,255,0.1)',
    background: 'rgba(255,255,255,0.05)', color: '#94a3b8', fontWeight: 600, fontSize: '0.75rem', cursor: 'pointer',
};
const box = (size) => ({ width: size, height: size, flexShrink: 0, accentColor: '#3b82f6', cursor: 'pointer' });

function TickBox({ state, onChange, size = '18px', label }) {
    const ref = useRef(null);
    useEffect(() => { ref.current.indeterminate = state === 'some'; }, [state]);
    return <input ref={ref} type="checkbox" checked={state === 'all'} onChange={onChange} style={box(size)} aria-label={label} />;
}

// What the item is, as its worksheet says it: "White · 21ft".
const describe = (details) => (details?.attributes?.length
    ? details.attributes.map(a => a.value)
    : [details?.color, details?.thickness, ...Object.entries(details?.extras || {}).filter(([k]) => k !== 'Color').map(([, v]) => v)]
).filter(v => typeof v === 'string' || typeof v === 'number').join(' · ');

function OrderRow({ order, ticked, onToggle, onCorrect }) {
    const ids = itemIdsOf([order]);
    const state = tickState(ids, ticked);
    const several = ids.length > 1;
    const changed = worksheetChange(order);
    const since = order.waitingSince ?? order.createdAt; // re-cut after an edit: the day it was changed
    const placed = shopDay(order.createdAt);
    const time = since && parseServerDate(since)
        .toLocaleTimeString('en-GB', { timeZone: 'Africa/Nairobi', hour: '2-digit', minute: '2-digit' });
    return (
        <div data-order={order.orderNo ?? order.orderId} style={{
            borderRadius: '1.25rem', overflow: 'hidden',
            border: `1px solid ${state === 'none' ? 'rgba(255,255,255,0.07)' : 'rgba(59,130,246,0.35)'}`,
            background: state === 'none' ? 'rgba(255,255,255,0.03)' : 'rgba(59,130,246,0.06)',
        }}>
            <label style={{ display: 'flex', alignItems: 'center', gap: '0.75rem', padding: '0.875rem 1.25rem', cursor: 'pointer', flexWrap: 'wrap' }}>
                <TickBox state={state} onChange={() => onToggle(ids)} label={`Order ${order.orderNo ?? order.orderId} is cut`} />
                <span style={{ fontSize: '0.95rem', fontWeight: 800, color: '#e2e8f0' }}>Order {order.orderNo ?? order.orderId}</span>
                <span style={{ fontSize: '0.82rem', fontWeight: 600, color: '#94a3b8' }}>{order.customerName || 'Walk-in Customer'}</span>
                <span style={{ marginLeft: 'auto', fontSize: '0.72rem', color: '#64748b' }}>
                    {several && state === 'some' ? `${ids.filter(id => ticked.has(id)).length} of ${ids.length} items · ` : ''}{placed !== shopDay(since) ? `placed ${placed} · changed ` : ''}{time}
                </span>
            </label>
            <div style={{ padding: '0 1.25rem 0.875rem', display: 'flex', flexDirection: 'column', gap: '0.625rem' }}>
                {changed && (
                    <div data-testid="worksheet-changed" style={{ fontSize: '0.76rem', fontWeight: 600, color: '#fbbf24', lineHeight: 1.5 }}>
                        {changed} Check that the cutter worked from the new one.
                    </div>
                )}
                {order.items.map(item => (
                    <div key={item.itemId} data-item={item.itemId}>
                        <label style={{ display: 'flex', alignItems: 'center', gap: '0.5rem', cursor: several ? 'pointer' : 'default' }}>
                            {several && <TickBox size="15px" state={tickState([item.itemId], ticked)} onChange={() => onToggle([item.itemId])}
                                label={`${item.productName} is cut`} />}
                            <span style={{ fontSize: '0.8rem', fontWeight: 700, color: '#cbd5e1' }}>{item.productName}</span>
                            <span style={{ fontSize: '0.74rem', color: '#64748b' }}>{describe(item.details)}</span>
                        </label>
                        {/* sized for a printed slip; this one is read on screen */}
                        <div style={{ zoom: 1.2 }}>
                            <ItemCuts item={item} actionLabel="Cut differently"
                                onCorrect={onCorrect && (target => onCorrect({ target, order }))} />
                        </div>
                    </div>
                ))}
            </div>
        </div>
    );
}

// Where the shop says what was really cut. The cutter works from paper, so a manager comes here
// with the finished worksheets: find each order, say if a cut went differently, tick the rest.
//
// It used to be one list of everything, oldest first, with a "select all": every report from
// October to December 2026 was one click over up to 235 orders, which says nothing about any
// cut. So: newest day first, ticking everything goes a day at a time, an order can be half
// cut, a cut that went differently is corrected right here, and orders too old to ask about
// leave the queue WITHOUT being recorded as cut (server: orderService.clear_old_cutting_items).
export default function CuttingQueueSection() {
    const showToast = useToast();
    const { user } = useAuth();
    const isManager = ['manager', 'admin'].includes(user?.role); // corrections and clearing
    const [orders, setOrders] = useState([]);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState('');
    const [query, setQuery] = useState('');
    const [ticked, setTicked] = useState(() => new Set()); // item ids
    const [showOld, setShowOld] = useState(false);
    const [clearing, setClearing] = useState(false);       // the confirmation is open
    const [correcting, setCorrecting] = useState(null);    // { target, order }
    const [submitting, setSubmitting] = useState(false);

    const fetchQueue = useCallback(() => api.orderService.getCuttingQueue()
        .then(data => {
            setOrders(data || []);
            setError('');
            // Items that left the queue meanwhile (reported, edited or cancelled elsewhere)
            // must not stay ticked.
            const still = new Set(itemIdsOf(data));
            setTicked(prev => new Set([...prev].filter(id => still.has(id))));
        })
        .catch(() => setError('Could not load the cutting queue. Check the connection and try again.'))
        .finally(() => setLoading(false)), []);

    useEffect(() => { fetchQueue(); }, [fetchQueue]);
    // Cutting reports, and also any order change: an order cancelled or edited elsewhere
    // must not stay on screen to be ticked off with items that are gone or never shown.
    useEffect(() => {
        let timer = null;
        const refresh = () => { clearTimeout(timer); timer = setTimeout(fetchQueue, 400); };
        const offs = [wsEvents.on('cutting_status_updated', refresh), wsEvents.on('orders_updated', refresh)];
        return () => { offs.forEach(off => off()); clearTimeout(timer); };
    }, [fetchQueue]);

    const searching = query.trim() !== '';
    const { days, old } = useMemo(() => {
        const found = orders.filter(o => matchesQuery(o, query));
        // A search looks everywhere; otherwise orders past asking about wait below, folded away.
        return { days: groupByDay(searching ? found : found.filter(o => !o.old)), old: searching ? [] : found.filter(o => o.old) };
    }, [orders, query, searching]);
    const tickedOrders = orders.filter(o => tickState(itemIdsOf([o]), ticked) !== 'none');

    const toggle = (ids) => setTicked(prev => toggled(prev, ids));

    const report = async () => {
        setSubmitting(true);
        try {
            // Only the ticked items: one added to the order since the queue loaded is still to
            // be cut.
            await api.orderService.markOrdersCuttingDone(tickedOrders.map(o => o.orderId), [...ticked]);
            showToast(`${plural(tickedOrders.length, 'order')} reported cut`, 'success');
            setTicked(new Set());
            await fetchQueue();
        } catch (err) {
            showToast(extractErrorMessage(err, 'Could not save the report. Please try again.'), 'error');
        } finally {
            setSubmitting(false);
        }
    };

    const clearOld = async () => {
        setSubmitting(true);
        try {
            const { updated } = await api.orderService.clearOldCutting(itemIdsOf(old));
            showToast(`${plural(updated.length, 'old item')} cleared, not recorded as cut`, 'success');
            setClearing(false);
            await fetchQueue();
        } catch (err) {
            showToast(extractErrorMessage(err, 'Could not clear the old orders. Please try again.'), 'error');
        } finally {
            setSubmitting(false);
        }
    };

    const renderDays = (groups) => groups.map(day => {
        const ids = itemIdsOf(day.orders);
        return (
            <section key={day.key} data-day={day.key} style={{ display: 'flex', flexDirection: 'column', gap: '0.625rem' }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem', marginTop: '0.5rem' }}>
                    <h3 style={sectionTitle}>{day.label}</h3>
                    <span style={{ fontSize: '0.75rem', color: '#64748b' }}>{plural(day.orders.length, 'order')}</span>
                    {day.orders.length > 1 && (
                        <button type="button" onClick={() => toggle(ids)} style={{ ...quietButton, marginLeft: 'auto' }}>
                            {tickState(ids, ticked) === 'all' ? 'Untick' : 'Tick'} these {day.orders.length}
                        </button>
                    )}
                </div>
                {day.orders.map(order => (
                    <OrderRow key={order.orderId} order={order} ticked={ticked} onToggle={toggle}
                        onCorrect={isManager ? setCorrecting : null} />
                ))}
            </section>
        );
    });

    return (
        <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem', paddingBottom: ticked.size > 0 ? '5.5rem' : 0 }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: '1rem', flexWrap: 'wrap' }}>
                <p style={{ fontSize: '0.8rem', color: '#94a3b8', margin: 0, flex: '1 1 320px', lineHeight: 1.5 }}>
                    Tick an order once it has been cut.
                    {isManager && <> If the cutter used another piece, or left a different size, press <strong style={{ color: '#fbbf24' }}>Cut differently</strong> on that cut first.</>}
                </p>
                <input type="text" value={query} onChange={e => setQuery(e.target.value)} placeholder="Order number or customer"
                    style={{
                        flex: '0 1 260px', background: 'rgba(255,255,255,0.05)', border: '1px solid rgba(255,255,255,0.1)', borderRadius: '0.75rem',
                        padding: '0.625rem 1rem', color: '#e2e8f0', fontSize: '0.85rem', outline: 'none', boxSizing: 'border-box',
                    }} />
            </div>

            {error && (
                <div style={{ padding: '0.75rem 1rem', borderRadius: '0.75rem', background: 'rgba(239,68,68,0.1)', border: '1px solid rgba(239,68,68,0.25)', color: '#f87171', fontSize: '0.82rem' }}>
                    {error}
                </div>
            )}
            {loading ? (
                <p style={{ color: '#475569', fontSize: '0.85rem' }}>Loading…</p>
            ) : days.length > 0 ? renderDays(days) : !error && (
                <div style={{ textAlign: 'center', padding: '3rem 0', color: '#64748b' }}>
                    <div style={{ fontSize: '2.5rem', marginBottom: '0.75rem', opacity: 0.4 }}>✂️</div>
                    <p style={{ fontWeight: 500, fontSize: '0.875rem', margin: 0 }}>
                        {searching ? `No order waiting for a cutting report matches "${query.trim()}".` : 'Nothing from the last 7 days is waiting for a cutting report.'}
                    </p>
                </div>
            )}

            {old.length > 0 && (
                <section data-testid="old-cutting" style={{ marginTop: '1rem', padding: '1rem 1.25rem', borderRadius: '1.25rem', border: '1px dashed rgba(255,255,255,0.14)' }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.75rem', flexWrap: 'wrap' }}>
                        <div style={{ flex: '1 1 280px' }}>
                            <h3 style={sectionTitle}>{plural(old.length, 'order')} more than 7 days old</h3>
                            <p style={{ fontSize: '0.75rem', color: '#64748b', margin: '0.25rem 0 0' }}>Never reported. Tick the ones you know were cut, and clear the rest.</p>
                        </div>
                        <button type="button" onClick={() => setShowOld(s => !s)} style={quietButton}>{showOld ? 'Hide' : 'Show'}</button>
                        {isManager && <button type="button" onClick={() => setClearing(true)} style={quietButton}>Clear without confirming</button>}
                    </div>
                    {showOld && <div style={{ display: 'flex', flexDirection: 'column', gap: '0.75rem', marginTop: '0.75rem' }}>{renderDays(groupByDay(old))}</div>}
                </section>
            )}

            {/* Sticky submit bar */}
            {ticked.size > 0 && (
                <div style={{
                    position: 'sticky', bottom: 0, padding: '1rem clamp(1rem, 5vw, 2rem)', margin: '0 calc(-1 * clamp(1rem, 5vw, 2rem))', borderTop: '1px solid rgba(255,255,255,0.07)',
                    background: 'rgba(9,14,26,0.92)', backdropFilter: 'blur(20px)',
                    display: 'flex', justifyContent: 'flex-end', gap: '0.75rem', flexWrap: 'wrap',
                }}>
                    <button type="button" onClick={() => setTicked(new Set())} disabled={submitting} style={{ ...quietButton, padding: '0.75rem 1.25rem' }}>Untick all</button>
                    <button type="button" onClick={report} disabled={submitting} style={{
                        padding: '0.75rem 1.75rem', borderRadius: '0.875rem', border: 'none',
                        background: submitting ? 'rgba(59,130,246,0.3)' : 'linear-gradient(135deg, #3b82f6, #06b6d4)',
                        color: '#fff', fontWeight: 700, fontSize: '0.85rem', cursor: submitting ? 'not-allowed' : 'pointer',
                        boxShadow: submitting ? 'none' : '0 4px 16px rgba(59,130,246,0.3)',
                    }}>
                        {submitting ? 'Saving…' : `Report ${plural(tickedOrders.length, 'order')} cut`}
                    </button>
                </div>
            )}

            {correcting && (
                <CutCorrection target={correcting.target} order={correcting.order} onClose={() => setCorrecting(null)}
                    onSaved={async () => {
                        showToast('Correction saved. Tick the order when all of it is cut.', 'success');
                        await fetchQueue();
                    }} />
            )}
            <ConfirmationModal isOpen={clearing} onClose={() => setClearing(false)} onConfirm={clearOld} confirmStyle="primary" confirmDisabled={submitting}
                title={`Clear ${plural(old.length, 'old order')}?`} confirmText="Clear without confirming"
                message="They leave the queue but are not recorded as cut. No stock changes. If one is edited or cancelled later, you will be asked whether it was cut." />
        </div>
    );
}
