import { test } from 'node:test';
import assert from 'node:assert/strict';
import { groupByDay, itemIdsOf, matchesQuery, tickState, toggled } from './cuttingQueue.js';

const order = (orderId, createdAt, items = [orderId * 10], extra = {}) => ({ orderId, createdAt, items: items.map(itemId => ({ itemId })), ...extra });

test('orders are grouped by the shop\'s day, keeping their order', () => {
    // 00:30 in Nairobi on the 26th is still the 25th in UTC.
    const now = new Date('2026-12-26T00:30:00+03:00');
    const groups = groupByDay([
        order(4, '2026-12-26T00:10:00'), order(3, '2026-12-25T23:50:00'), order(2, '2026-12-25T08:00:00'), order(1, '2026-12-22T09:00:00'),
    ], now);
    assert.deepEqual(groups.map(g => [g.label, g.orders.map(o => o.orderId)]),
        [['Today', [4]], ['Yesterday', [3, 2]], ['Tuesday 22 December', [1]]]);
    // Placed in October, re-cut today: today's work.
    const recut = groupByDay([order(9, '2026-10-09T12:00:00', [90], { waitingSince: '2026-12-26T00:05:00' })], now);
    assert.equal(recut[0].label, 'Today');
    assert.deepEqual(groupByDay(undefined), []);
    assert.equal(groupByDay([order(1, null)], now)[0].label, 'No date');
});

test('an order is found by the number on its worksheet or the customer', () => {
    const o = order(977, null, [1], { orderNo: 1522, customerName: 'Juma Glass' });
    for (const q of ['1522', '#1522', ' 152', 'juma', '']) assert.equal(matchesQuery(o, q), true, q);
    for (const q of ['977', 'ali']) assert.equal(matchesQuery(o, q), false, q); // the internal id isn't on the worksheet
    assert.equal(matchesQuery(order(5, null), 'walk'), true);
});

test('ticking an order ticks its items; ticking again takes them off', () => {
    const ids = itemIdsOf([order(1, null, [11, 12]), order(2, null, [21])]);
    assert.deepEqual(ids, [11, 12, 21]);
    let ticked = toggled(new Set(), [11]);
    assert.equal(tickState([11, 12], ticked), 'some');
    ticked = toggled(ticked, [11, 12]);
    assert.equal(tickState([11, 12], ticked), 'all');
    assert.equal(tickState([21], ticked), 'none');
    assert.deepEqual([...toggled(ticked, [11, 12])], []);
});
