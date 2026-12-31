// Run with `npm test`. The one fixed order Stock Control lists variants in (variantOrder.js).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { attributeOrder, compareValues, orderedVariants, sharedAttributes, sortVariants, variantGroups, variantLabel } from './variantOrder.js';

const v = (id, attributes, name) => ({ id, attributes, name: name ?? Object.values(attributes).join(' - ') });
const names = list => list.map(x => x.name);

test('values: colours in the sales order, lengths longest first, other numbers smallest first', () => {
    const sort = (key, xs) => [...xs].sort((a, b) => compareValues(key, a, b));
    assert.deepEqual(sort('Color', ['Grey', 'Black', 'White', 'Silver', 'Brown', 'Bronze']), ['White', 'Brown', 'Silver', 'Grey', 'Black', 'Bronze']);
    assert.deepEqual(sort('Length', ['15ft', '21ft', '4ft', '19ft']), ['21ft', '19ft', '15ft', '4ft']);
    assert.deepEqual(sort('Thickness', ['10mm', '4.5mm', '4mm', '6mm', '5.5mm']), ['4mm', '4.5mm', '5.5mm', '6mm', '10mm']);
    assert.deepEqual(sort('Dimensions', ['1830×2440mm', '1220×3010mm', '1220×1830mm']), ['1220×1830mm', '1220×3010mm', '1830×2440mm']);
    assert.deepEqual(sort('Brand', ['solex', 'Bosch', 'Inco']), ['Bosch', 'Inco', 'solex']);
});

test('attributes: Color first, Dimensions last, then the product order', () => {
    const vs = [v(1, { Length: '21ft', Color: 'Grey' }), v(2, { Dimensions: 'a', Thickness: '4mm' })];
    assert.deepEqual(attributeOrder(vs), ['Color', 'Length', 'Thickness', 'Dimensions']);
    assert.deepEqual(attributeOrder([v(1, { Type: 'x', Brand: 'y' })], ['Type', 'Brand']), ['Type', 'Brand']);
    assert.deepEqual(attributeOrder([v(1, { Type: 'x', Brand: 'y' })]), ['Brand', 'Type']);
});

test('the same variants come out in the same order whatever order the server sent', () => {
    const a = [v(3, { Length: '19ft', Color: 'Grey' }), v(1, { Color: 'White', Length: '21ft' }),
        v(4, { Color: 'Grey', Length: '21ft' }), v(2, { Length: '19ft', Color: 'White' })];
    const product = vs => ({ variants: vs, applicableAttributes: ['Length', 'Color'] });
    const want = ['White - 21ft', '19ft - White', 'Grey - 21ft', '19ft - Grey'];
    assert.deepEqual(names(orderedVariants(product(a))), want);
    assert.deepEqual(names(orderedVariants(product([...a].reverse()))), want);
});

test('a variant without a value comes last for that attribute; ties keep id order', () => {
    const vs = [v(5, { Color: 'White' }), v(2, { Color: 'White', Type: 'Shiny' }), v(9, { Color: 'Red' }), v(1, { Color: 'Red' })];
    assert.deepEqual(sortVariants(vs).map(x => x.id), [2, 5, 1, 9]);
});

test('cards: grouped under the first attribute, named by the rest', () => {
    const groups = variantGroups({ variants: [
        v(1, { Length: '19ft', Color: 'Grey' }), v(2, { Color: 'White', Length: '19ft' }),
        v(3, { Color: 'White', Length: '21ft' }), v(4, { Color: 'Grey', Length: '21ft' })] });
    assert.deepEqual(groups.map(g => [g.key, g.value, g.items.map(i => i.label)]),
        [['Color', 'White', ['21ft', '19ft']], ['Color', 'Grey', ['21ft', '19ft']]]);

    const glass = variantGroups({ variants: [v(1, { Thickness: '6mm', Dimensions: '1830×2440mm' }), v(2, { Thickness: '4mm', Dimensions: '1220×1830mm' }),
        v(3, { Thickness: '4mm', Dimensions: '1830×2440mm' })] });
    assert.deepEqual(glass.map(g => [g.value, g.items.map(i => i.label)]), [['4mm', ['1220×1830mm', '1830×2440mm']], ['6mm', ['1830×2440mm']]]);

    const spray = variantGroups({ variants: [v(1, { Color: 'White' }), v(2, { Color: 'Black', Type: 'Shiny' })] });
    assert.deepEqual(spray.map(g => [g.value, g.items.map(i => i.label)]), [['White', ['No Type']], ['Black', ['Shiny']]]);
});

test('cards: one attribute or none is a single ungrouped list', () => {
    const one = variantGroups({ variants: [v(1, { Brand: 'Solex' }), v(2, { Brand: 'Bosch' })] });
    assert.equal(one.length, 1);
    assert.equal(one[0].key, null);
    assert.deepEqual(one[0].items.map(i => i.label), ['Bosch', 'Solex']);
    const none = variantGroups({ variants: [{ id: 7, name: '', attributes: {} }] });
    assert.deepEqual(none[0].items.map(i => i.label), ['Standard']);
    assert.equal(variantLabel({ name: '', attributes: {} }), 'Standard');
});

test('an attribute every variant shares is left off the cards and said once', () => {
    const profile = { variants: [v(1, { Color: 'Grey', Length: '21ft' }), v(2, { Color: 'White', Length: '21ft' })] };
    const groups = variantGroups(profile);
    assert.deepEqual(groups.map(g => [g.key, g.items.map(i => i.label)]), [[null, ['White', 'Grey']]]);
    assert.deepEqual(sharedAttributes(profile), [{ key: 'Length', value: '21ft' }]);

    const pvc = { variants: [v(1, { Color: 'Grey', Thickness: '6mm', Dimensions: 'x' }), v(2, { Color: 'White', Thickness: '6mm', Dimensions: 'x' })] };
    assert.deepEqual(variantGroups(pvc)[0].items.map(i => i.label), ['White', 'Grey']);
    assert.deepEqual(sharedAttributes(pvc).map(a => a.key), ['Thickness', 'Dimensions']);

    const single = { variants: [v(1, { Color: 'White', Length: '21ft' })] };
    assert.deepEqual(variantGroups(single)[0].items.map(i => i.label), ['White - 21ft']);
    assert.deepEqual(sharedAttributes(single), []);
});
