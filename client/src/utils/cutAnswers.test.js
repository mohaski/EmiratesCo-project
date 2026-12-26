// Cut answers and the correction screens' request fields.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { answersComplete, lineAnswered } from './cutAnswers.js';
import { newBarLeftoverPayload, plannedNewBarLeftover } from './sourceCorrection.js';
import { pieceName, pieceNames, sourceName } from './cuttingInstructionFormat.js';

test('a cut a correction recorded as made can only be answered "already cut"', () => {
    const line = { line_ref: '7:0', not_cut_refused: 'already recorded as made' };
    assert.equal(lineAnswered(line, { physicalState: 'not_cut' }), false);
    assert.equal(lineAnswered(line, { physicalState: 'already_cut' }), true);
    assert.equal(lineAnswered({ ...line, not_cut_refused: null }, { physicalState: 'not_cut' }), true);
    assert.equal(answersComplete([line], { '7:0': { physicalState: 'not_cut' } }), false);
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
