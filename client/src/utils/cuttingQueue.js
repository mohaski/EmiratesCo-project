// Helpers for the Cutting Queue screen.
import { parseServerDate } from './dates.js';

const ZONE = 'Africa/Nairobi';
const dayKey = (date) => date.toLocaleDateString('en-CA', { timeZone: ZONE }); // 2026-12-26

/** Orders under the day they came to the cutter (shop time), in the order given: the day they
 * were placed, or the day an edit gave them something new to cut. [{ key, label, orders }]. */
export function groupByDay(orders, now = new Date()) {
    const today = dayKey(now);
    const yesterday = dayKey(new Date(now.getTime() - 24 * 60 * 60 * 1000));
    const groups = new Map();
    (orders || []).forEach(order => {
        const since = parseServerDate(order.waitingSince ?? order.createdAt);
        const key = Number.isNaN(since.getTime()) ? '' : dayKey(since);
        if (!groups.has(key)) {
            const label = key === today ? 'Today' : key === yesterday ? 'Yesterday'
                : key ? since.toLocaleDateString('en-GB', { timeZone: ZONE, weekday: 'long', day: 'numeric', month: 'long' })
                    : 'No date';
            groups.set(key, { key, label, orders: [] });
        }
        groups.get(key).orders.push(order);
    });
    return [...groups.values()];
}

/** Does an order match what was typed: its number, or part of the customer's name? */
export function matchesQuery(order, query) {
    const q = (query || '').trim().toLowerCase().replace(/^#/, '');
    if (!q) return true;
    return String(order.orderNo ?? order.orderId).includes(q) || (order.customerName || 'Walk-in Customer').toLowerCase().includes(q);
}

export const itemIdsOf = (orders) => (orders || []).flatMap(o => (o.items || []).map(i => i.itemId));

/** 'all' | 'some' | 'none' of these items are ticked. */
export function tickState(itemIds, ticked) {
    const n = itemIds.filter(id => ticked.has(id)).length;
    return n === 0 ? 'none' : n === itemIds.length ? 'all' : 'some';
}

/** The ticked set after pressing a box that covers `itemIds`: unticks them if all were ticked. */
export function toggled(ticked, itemIds) {
    const next = new Set(ticked);
    const untick = tickState(itemIds, ticked) === 'all';
    itemIds.forEach(id => (untick ? next.delete(id) : next.add(id)));
    return next;
}
