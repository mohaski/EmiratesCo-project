// Cut answers and the correction screens' request fields.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { answersComplete, answersPayload, disputesOwnReport, disputesReport, lineAnswered, withLaterCut, withLineAnswer, withOwnCut, withReportWrong } from './cutAnswers.js';
import { newBarLeftoverPayload, plannedNewBarLeftover } from './sourceCorrection.js';
import { pieceName, pieceNames, sourceName, wholeSheetText, worksheetChange } from './cuttingInstructionFormat.js';

test('a cut a correction recorded as made can only be answered "already cut"', () => {
    const line = { line_ref: '7:0', not_cut_refused: 'already recorded as made' };
    assert.equal(lineAnswered(line, { physicalState: 'not_cut' }), false);
    assert.equal(lineAnswered(line, { physicalState: 'already_cut' }), true);
    assert.equal(lineAnswered({ ...line, not_cut_refused: null }, { physicalState: 'not_cut' }), true);
    assert.equal(answersComplete([line], { '7:0': { physicalState: 'not_cut' } }), false);
});

test('"not cut" against another order\'s report has to be confirmed as a wrong report', () => {
    const later = { item_id: 5, reported_at: '2026-10-09T13:12:00' };
    const line = { line_ref: '7:0', later_cuts: [later] };
    let a = withLaterCut({ physicalState: 'not_cut' }, 5, 'not_cut');
    assert.equal(disputesReport(later, a), true);
    assert.equal(lineAnswered(line, a), false);
    a = withReportWrong(a, 5);
    assert.equal(disputesReport(later, a), false);
    assert.equal(lineAnswered(line, a), true);
    assert.deepEqual(answersPayload([line], { '7:0': a })['7:0'],
        { physicalState: 'not_cut', resolution: null, laterCuts: { 5: 'not_cut' }, reportsWrong: ['5'] });
    // Changing the answer asks again.
    assert.equal(lineAnswered(line, withLaterCut(withLaterCut(a, 5, 'already_cut'), 5, 'not_cut')), false);
    assert.equal(lineAnswered(line, withLaterCut(a, 5, 'already_cut')), true);
    // Never reported: "not cut" needs no confirmation. Measured by a correction: never "not cut".
    assert.equal(lineAnswered({ ...line, later_cuts: [{ item_id: 5 }] }, withLaterCut({ physicalState: 'not_cut' }, 5, 'not_cut')), true);
    assert.equal(lineAnswered({ ...line, later_cuts: [{ ...later, not_cut_refused: 'measured' }] }, a), false);
});

test('"not cut" against the order\'s own report has to be confirmed too', () => {
    const line = { line_ref: '7:0', item_id: 7, reported_at: '2026-12-31T09:04:28', later_cuts: [{ item_id: 5, reported_at: '2026-12-31T09:10:00' }] };
    let a = withLaterCut(withOwnCut(line, undefined, 'not_cut'), 5, 'already_cut');
    assert.equal(disputesOwnReport(line, a), true);
    assert.equal(lineAnswered(line, a), false);
    a = withReportWrong(a, line.item_id);
    assert.equal(lineAnswered(line, a), true);
    assert.deepEqual(answersPayload([line], { '7:0': a })['7:0'],
        { physicalState: 'not_cut', resolution: null, laterCuts: { 5: 'already_cut' }, reportsWrong: ['7'] });
    // One report confirmed wrong says nothing about the other.
    assert.equal(lineAnswered(line, withLaterCut(a, 5, 'not_cut')), false);
    assert.equal(lineAnswered(line, withReportWrong(withLaterCut(a, 5, 'not_cut'), 5)), true);
    // Changing the answer asks again; "already cut" agrees with the report.
    assert.equal(lineAnswered(line, withOwnCut(line, withOwnCut(line, a, 'already_cut'), 'not_cut')), false);
    assert.equal(lineAnswered(line, withOwnCut(line, a, 'already_cut')), true);
    // Never reported, or already closed by a correction: nothing to confirm.
    assert.equal(disputesOwnReport({ ...line, reported_at: null }, withOwnCut(line, a, 'not_cut')), false);
    assert.equal(disputesOwnReport({ ...line, not_cut_refused: 'measured' }, withOwnCut(line, a, 'not_cut')), false);
});

test('lines on one sheet take one answer, and one confirmation', () => {
    const line = (n, group) => ({ line_ref: `7:${n}`, item_id: 7, sheet_group: group, reported_at: '2026-12-31T09:04:28', later_cuts: [] });
    const [a, b, alone] = [line(0, 's'), line(1, 's'), line(2, null)], lines = [a, b, alone];
    let all = withLineAnswer(lines, {}, '7:0', withOwnCut(a, undefined, 'not_cut'));
    assert.deepEqual([all['7:1'].physicalState, all['7:2']], ['not_cut', undefined]);
    assert.deepEqual(lines.map(l => lineAnswered(l, all[l.line_ref])), [false, false, false]);
    all = withLineAnswer(lines, all, '7:1', withReportWrong(all['7:1'], 7));       // confirmed on the other line
    assert.deepEqual(lines.map(l => lineAnswered(l, all[l.line_ref])), [true, true, false]);
    all = withLineAnswer(lines, all, '7:0', withOwnCut(a, all['7:0'], 'not_cut')); // chosen again: asked again
    assert.deepEqual(lines.map(l => lineAnswered(l, all[l.line_ref])), [false, false, false]);
    all = withLineAnswer(lines, all, '7:2', withOwnCut(alone, undefined, 'already_cut'));
    assert.deepEqual([all['7:2'].resolution, all['7:0'].physicalState], ['return_to_pool', 'not_cut']);
});

test('a worksheet says why it changed since the sale', () => {
    const items = (...because) => [{ details: { lineItems: [{ offcut_sources: because.map(n => ({ physical: { because_order_no: n } })) }] } }];
    assert.equal(worksheetChange({ orderNo: 371, items: items() }), null);
    assert.equal(worksheetChange({ orderNo: 371, items: items(null) }), null); // only the cutting order differs
    assert.equal(worksheetChange({ orderNo: 371, items: items(370, 370) }), 'Worksheet changed: order #370 was changed.');
    assert.equal(worksheetChange({ orderNo: 370, items: items(370), worksheetChangedAt: '2026-12-26T15:40:00' }),
        'Worksheet changed: the order was changed on 26 December.');
    assert.equal(worksheetChange({ orderNo: 370, items: items(368, 369), worksheetChangedAt: '2026-12-26T23:40:00' }),
        'Worksheet changed: the order was changed on 26 December, and orders #368, #369 were changed.');
});

test('glass still in one piece: what to fetch, cut off and keep', () => {
    const sheet = { kind: 'new_sheet', width: 1830, height: 2440, keep: [{ width: 1830, height: 600, piece_id: 91, status: 'available' }, { width: 40, height: 600, piece_id: 92, status: 'scrap' }] };
    assert.equal(wholeSheetText(sheet, 1830, 1800), 'Take a new sheet, 2440×1830. Cut the 1830×1800 below off it first. Keep 1830×600 #91. Waste 600×40.');
    assert.equal(wholeSheetText({ ...sheet, kind: 'piece', piece_id: 17, keep: [] }, 900, 700), 'Take Piece #17, 2440×1830. Cut the 900×700 below off it first.');
});

test('only a new bar that leaves something needs its leftover confirmed', () => {
    assert.equal(plannedNewBarLeftover({ source: 'full_bar', remainder_created: 7 }), 7);
    assert.equal(plannedNewBarLeftover({ source: 'full_bar', remainder_created: 0 }), null);
    assert.equal(plannedNewBarLeftover({ source: 'offcut', remainder_created: 3 }), null);
    assert.equal(plannedNewBarLeftover(undefined), null);
});

test('the leftover answer is only sent once it is complete', () => {
    assert.equal(newBarLeftoverPayload({ planned: 7, state: null, length: '' }), null);
    assert.deepEqual(newBarLeftoverPayload({ planned: 7, state: 'kept', length: '' }), { state: 'kept', planned: 7 });
    assert.deepEqual(newBarLeftoverPayload({ planned: 7, state: 'none', length: '3' }), { state: 'none', planned: 7 });
    assert.deepEqual(newBarLeftoverPayload({ planned: 7, state: 'measured', length: '6.5' }), { state: 'measured', planned: 7, length: 6.5 });
    for (const length of ['', '0', '-1', '8', 'x']) {
        assert.equal(newBarLeftoverPayload({ planned: 7, state: 'measured', length }), null, `length ${length}`);
    }
});

test('a piece goes by its own number; the stock row stands in only for unnumbered cuts', () => {
    assert.equal(sourceName({ source_piece_id: 39987, offcut_id: 47300 }), 'Piece #39987');
    assert.equal(sourceName({ offcut_id: 47300 }), 'Offcut #47300');
    assert.equal(pieceName(12), 'Piece #12');
    assert.equal(pieceNames([4, 9], 1), 'Piece #4, #9');
    assert.equal(pieceNames([4, 9, 11, 12, 13], 1), 'Piece #4, #9, #11 +2');
    assert.equal(pieceNames([], 1), 'Offcut #1');
});
