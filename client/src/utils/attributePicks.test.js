// Run with `npm test`. The attribute rules every sales calculator uses (attributePicks.js):
// nothing pre-selected, a variant only once every attribute is chosen, never a partial match.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { applyPick, fillPresets, missingPicks, onlyChoices, pickedVariant, presetPicks, savedVariantPicks, settlePicks } from './attributePicks.js';

const v = (variantId, attributes) => ({ variantId, attributes });

// Shaped like the shop's Spray paint: three colours come without a Type.
const spray = [
    v(492, { Color: 'White' }),
    v(493, { Color: 'Brown', Type: 'Dull' }),
    v(500, { Color: 'Gold', Type: 'Shiny' }),
    v(496, { Color: 'Gold', Type: 'Dull' }),
];
const sprayKeys = ['Color', 'Type'];

// Shaped like a profile: Length has one value, so it needs no click.
const profile = [
    v(450, { Color: 'White', Length: '21ft', Type: 'Mchina' }),
    v(451, { Color: 'White', Length: '21ft', Type: 'ndogo' }),
    v(460, { Color: 'Grey', Length: '21ft', Type: 'Mchina' }),
];
const profileKeys = ['Color', 'Length', 'Type'];

test('nothing chosen: everything is missing and no variant is named', () => {
    assert.deepEqual(missingPicks(spray, sprayKeys, {}), ['Color', 'Type']);
    assert.equal(pickedVariant(spray, sprayKeys, {}), null);
});

test('a partial choice never resolves to the first match', () => {
    assert.deepEqual(missingPicks(spray, sprayKeys, { Color: 'Gold' }), ['Type']);
    assert.equal(pickedVariant(spray, sprayKeys, { Color: 'Gold' }), null);
    assert.equal(pickedVariant(profile, profileKeys, { Color: 'White', Length: '21ft' }), null);
});

test('an attribute no remaining variant has is not asked for', () => {
    assert.deepEqual(missingPicks(spray, sprayKeys, { Color: 'White' }), []);
    assert.equal(pickedVariant(spray, sprayKeys, { Color: 'White' }).variantId, 492);
});

test('every variant is reachable by choosing its own attributes', () => {
    for (const [vs, keys] of [[spray, sprayKeys], [profile, profileKeys]]) {
        for (const x of vs) assert.equal(pickedVariant(vs, keys, { ...x.attributes }).variantId, x.variantId);
    }
});

test('only a single-valued attribute is filled in', () => {
    assert.deepEqual(onlyChoices(profile, profileKeys), { Length: '21ft' });
    assert.deepEqual(onlyChoices(spray, sprayKeys), {});
    assert.deepEqual(onlyChoices([], ['Color']), {});
});

test('choosing drops a conflicting earlier choice; choosing again un-chooses', () => {
    assert.deepEqual(applyPick(spray, { Type: 'Dull', Color: 'Brown' }, 'Color', 'White'), { Color: 'White' });
    assert.deepEqual(applyPick(spray, { Type: 'Shiny' }, 'Color', 'Gold'), { Color: 'Gold', Type: 'Shiny' });
    assert.deepEqual(applyPick(spray, { Color: 'Gold', Type: 'Shiny' }, 'Type', 'Shiny'), { Color: 'Gold' });
    assert.deepEqual(applyPick(spray, { Color: 'Gold', Type: 'Shiny' }, 'Type', 'Dull'), { Type: 'Dull', Color: 'Gold' });
});

test('settling drops a value whose variant is gone, keeps the rest, and is a no-op otherwise', () => {
    const noGrey = profile.filter(x => x.attributes.Color !== 'Grey');
    assert.deepEqual(settlePicks(noGrey, profileKeys, { Color: 'Grey', Length: '21ft' }), { Length: '21ft' });
    const picks = { Color: 'White', Length: '21ft' };
    assert.equal(settlePicks(profile, profileKeys, picks), picks);
});

test('a reopened item comes back as the variant it was sold as', () => {
    assert.deepEqual(savedVariantPicks(spray, '493'), { Color: 'Brown', Type: 'Dull' });
    assert.equal(savedVariantPicks(spray, null), null);
    assert.equal(savedVariantPicks(spray, 999), null);
});

test('presets: only switched-on attributes, never excluded ones, nothing from a malformed value', () => {
    assert.deepEqual(presetPicks({ Length: '19ft', Color: 'White' }, ['Length', 'Type']), { Length: '19ft' });
    assert.deepEqual(presetPicks({ Thickness: '4mm', Dimensions: 'A' }, ['Thickness', 'Dimensions'], k => /thick/i.test(k)), { Dimensions: 'A' });
    assert.deepEqual(presetPicks([null], ['Length']), {});
    assert.deepEqual(presetPicks(null, ['Length']), {});
    assert.deepEqual(presetPicks({ Length: '' }, ['Length']), {});
});

test('a preset fills a blank attribute only when possible, and never anything else', () => {
    // Gold + Shiny exists: Type preset Shiny fills in once Gold is chosen.
    assert.deepEqual(fillPresets(spray, sprayKeys, { Color: 'Gold' }, { Type: 'Shiny' }), { Color: 'Gold', Type: 'Shiny' });
    // Brown has only Dull: the Shiny preset is ruled out, so Type stays blank (still to pick).
    const brown = { Color: 'Brown' };
    assert.equal(fillPresets(spray, sprayKeys, brown, { Type: 'Shiny' }), brown);
    assert.deepEqual(missingPicks(spray, sprayKeys, brown), ['Type']);
    // An attribute already chosen is left alone.
    const chosen = { Color: 'Gold', Type: 'Dull' };
    assert.equal(fillPresets(spray, sprayKeys, chosen, { Type: 'Shiny' }), chosen);
});

test('a ruled-out preset is dropped by the conflicting choice and returns when possible again', () => {
    const presets = { Type: 'Shiny' };
    const gold = fillPresets(spray, sprayKeys, { Color: 'Gold' }, presets);
    const brown = fillPresets(spray, sprayKeys, applyPick(spray, gold, 'Color', 'Brown'), presets);
    assert.deepEqual(brown, { Color: 'Brown' });
    assert.deepEqual(fillPresets(spray, sprayKeys, applyPick(spray, brown, 'Color', 'Gold'), presets), { Color: 'Gold', Type: 'Shiny' });
});
