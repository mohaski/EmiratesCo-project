// Stock Control's Restock and Add Offcuts: the variant is picked by hand (only a product's single
// variant is filled in), and the cards come in one fixed order - grouped under the colour,
// lengths longest first - that does not move after a delivery rewrites the stock.
// Waits for what it expects to see, never for a fixed time.
const { chromium } = require(require('path').join(__dirname, '../../client/node_modules/playwright'));
const BASE = 'http://localhost:5180', API = 'http://localhost:8010', PW = 'Test1234!';
const results = [];
const check = (l, ok, x = '') => { results.push(!!ok); console.log(`  [${ok ? 'PASS' : 'FAIL'}] ${l}${x !== '' ? ' — ' + x : ''}`); };
const tok = async u => (await (await fetch(`${API}/users/token`, { method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body: `username=${u}&password=${encodeURIComponent(PW)}` })).json()).access_token;
const api = async (t, p, o = {}) => { const r = await fetch(API + p, { ...o, headers: { Authorization: 'Bearer ' + t, 'Content-Type': 'application/json' } }); const b = await r.text(); try { return { status: r.status, data: JSON.parse(b) }; } catch { return { status: r.status, data: b }; } };
const must = async (...a) => { const r = await api(...a); if (r.status !== 200) throw new Error(`${a[1]} -> ${r.status} ${JSON.stringify(r.data)}`); return r.data; };
const post = (t, p, b) => must(t, p, { method: 'POST', body: JSON.stringify(b) });

async function settle(fn, want, ms = 10000) {
  const same = v => want === undefined ? !!v : JSON.stringify(v) === JSON.stringify(want);
  let v; for (const end = Date.now() + ms; ;) { v = await fn().catch(() => undefined); if (same(v) || Date.now() > end) return v; await new Promise(r => setTimeout(r, 100)); }
}
const equals = async (label, fn, want) => { const got = await settle(fn, want); check(label, JSON.stringify(got) === JSON.stringify(want), `${JSON.stringify(got)}${JSON.stringify(got) === JSON.stringify(want) ? '' : ', want ' + JSON.stringify(want)}`); };
const text = async loc => (await loc.innerText()).replace(/\s+/g, ' ').trim();

async function signIn(browser, user) {
  const p = await (await browser.newContext({ viewport: { width: 1500, height: 950 } })).newPage();
  p.errs = []; p.on('pageerror', e => p.errs.push(e.message)); p.on('dialog', d => d.accept());
  await p.goto(BASE + '/login'); await p.locator('input').nth(0).fill(user); await p.locator('input').nth(1).fill(PW);
  await p.locator('button[type=submit]').click();
  await p.waitForFunction(() => !location.pathname.startsWith('/login'), null, { timeout: 15000 });
  return p;
}
const done = async p => { check('no page errors', p.errs.length === 0, p.errs.join(' | ')); await p.context().close(); };

// The picker as drawn: [group name, [card names]] in screen order, and which card is chosen.
const layout = p => p.locator('[role=group]').evaluateAll(gs => gs.map(g => [g.getAttribute('aria-label'), [...g.querySelectorAll('button')].map(b => b.firstChild.textContent)]));
const chosen = p => p.locator('[role=group] button[aria-pressed=true]').evaluateAll(bs => bs.map(b => b.closest('[role=group]').getAttribute('aria-label') + ' ' + b.firstChild.textContent));
const card = (p, group, name) => p.getByRole('group', { name: group, exact: true }).getByRole('button', { name: new RegExp(`^${name}\\b`) });
const cart = p => p.evaluate(() => Object.keys(localStorage).filter(k => k.startsWith('emirates_pos_stock_cart_')).flatMap(k => JSON.parse(localStorage.getItem(k))));

(async () => {
  const CEO = await tok('qa_ceo');
  const products = await must(CEO, '/products/'), category = products.find(p => p.name === 'QA Tracked Bar').category_id;
  // Stored the way real data is: attributes in either order, variants in no useful order.
  const v = (attributes, stock) => ({ attributes, stock_quantity: stock, price: 2000, price_half: 1000, price_unit: 100, length: parseFloat(attributes.Length), min_usable: 2 });
  await post(CEO, '/products/', { name: 'QA Picks Bar', category_id: category, sub_category: 'general', unit: 'ft', trackOffcuts: true, applicable_attributes: ['Length', 'Color'],
    variants: [v({ Length: '19ft', Color: 'Grey' }, 4), v({ Color: 'White', Length: '21ft' }, 10), v({ Color: 'Grey', Length: '21ft' }, 8), v({ Length: '19ft', Color: 'White' }, 6)] });
  await post(CEO, '/products/', { name: 'QA Picks Trim', category_id: category, sub_category: 'general', unit: 'ft', applicable_attributes: ['Color', 'Length'],
    variants: [v({ Color: 'Grey', Length: '21ft' }, 1), v({ Color: 'White', Length: '21ft' }, 1), v({ Color: 'Silver', Length: '21ft' }, 1)] });
  const bar = (await must(CEO, '/products/')).find(p => p.name === 'QA Picks Bar');
  const id = (color, length) => bar.variants.find(x => x.attributes.Color === color && x.attributes.Length === length).variantId;
  const name = (color, length) => bar.variants.find(x => x.attributes.Color === color && x.attributes.Length === length).name;
  const browser = await chromium.launch();
  const want = [['White', ['21ft', '19ft']], ['Grey', ['21ft', '19ft']]];

  const p = await signIn(browser, 'qa_manager'); await p.goto(BASE + '/inventory');
  const find = async q => { await p.getByRole('button', { name: 'QA Profile' }).click(); await p.getByPlaceholder('Search by name or item code...').fill(q); };

  console.log('1. Restock: nothing is chosen for you');
  {
    await find('QA Picks Bar');
    await p.getByText('+ Restock').first().click();
    await equals('the cards: under each colour, longest first', () => layout(p), want);
    await equals('  no card is chosen', () => chosen(p), []);
    check('  it asks for one', await p.getByText('Pick the variant you are restocking above.').isVisible());
    await p.locator('.qty-input-lg').fill('5');
    check('  Confirm stays off with a quantity but no variant', await p.getByRole('button', { name: /Confirm Restock/ }).isDisabled());
    await p.locator('.qty-input-lg').press('Enter');
    check('  Enter adds nothing', (await cart(p)).length === 0, JSON.stringify(await cart(p)));
    await card(p, 'White', '19ft').click();
    await equals('  White 19ft chosen', () => chosen(p), ['White 19ft']);
    check('  the line names it', (await text(p.getByText(/New total/))).startsWith(`${name('White', '19ft')} · New total: 11`), await text(p.getByText(/New total/)));
    await p.getByRole('button', { name: /Confirm Restock/ }).click();
    const lines = await settle(() => cart(p).then(c => c.length === 1 && c));
    check('  the line is for White 19ft', lines && lines[0].variantId === id('White', '19ft') && lines[0].enteredQuantity === 5, JSON.stringify(lines));
    await p.getByText('+ Restock').first().click();
    await equals('  opened again: nothing chosen', () => chosen(p), []);
    await card(p, 'White', '21ft').click(); await p.locator('.qty-input-lg').fill('2');
    await p.getByRole('button', { name: /Confirm Restock/ }).click();
    await settle(() => cart(p).then(c => c.length === 2));
  }

  console.log('2. Add Offcuts: nothing is chosen for you');
  {
    await p.getByRole('button', { name: /Add Offcuts/ }).first().click();
    await equals('the same cards in the same order', () => layout(p), want);
    await equals('  no card is chosen', () => chosen(p), []);
    check('  it asks for one', await p.getByText('Pick the variant these pieces are from.').isVisible());
    await p.getByPlaceholder(/^length/).fill('4');
    const add = p.locator('.modal-footer-pad button').last();
    check('  Add stays off with a piece but no variant', await add.isDisabled(), await text(add));
    await card(p, 'Grey', '21ft').click();
    await equals('  it says where they go', () => text(p.getByText(/^Adding to:/)), `Adding to: ${name('Grey', '21ft')}`);
    check('  Add is on', await add.isEnabled());
    await add.click();
    const lines = await settle(() => cart(p).then(c => c.length === 3 && c));
    const off = (lines || []).find(l => l.type === 'offcut');
    check('  the offcut is for Grey 21ft', off && off.variantId === id('Grey', '21ft') && off.length === 4, JSON.stringify(off));
  }

  console.log('3. The order holds after the delivery rewrites the stock');
  {
    const before = (await must(CEO, '/products/')).find(x => x.name === 'QA Picks Bar').variants.map(x => x.variantId);
    await p.getByRole('button', { name: /^Finalize Session/ }).click();
    await equals('finalized', () => text(p.getByRole('button', { name: /^Finalize Session/ })), 'Finalize Session');
    const after = (await must(CEO, '/products/')).find(x => x.name === 'QA Picks Bar');
    check('  stock booked: White 19ft 6 → 11, White 21ft 10 → 12', after.variants.find(x => x.variantId === id('White', '19ft')).stock_quantity === 11
      && after.variants.find(x => x.variantId === id('White', '21ft')).stock_quantity === 12);
    console.log(`  (server order before ${before.join(',')}, after ${after.variants.map(x => x.variantId).join(',')})`);
    await p.reload(); await find('QA Picks Bar');
    await p.getByText('+ Restock').first().click();
    await equals('  Restock cards: same order', () => layout(p), want);
    await p.getByRole('button', { name: 'Cancel' }).click();
    await p.getByRole('button', { name: /Add Offcuts/ }).first().click();
    await equals('  Add Offcuts cards: same order', () => layout(p), want);
    await p.getByRole('button', { name: 'Cancel' }).click();
  }

  console.log('4. One length only: colours side by side, the length said once');
  {
    await find('QA Picks Trim');
    await p.getByText('+ Restock').first().click();
    await equals('White, Silver, Grey in one row', () => layout(p), [['Variants', ['White', 'Silver', 'Grey']]]);
    check('  "All variants: Length 21ft"', await p.getByText('All variants: Length 21ft').isVisible());
    await equals('  no card is chosen', () => chosen(p), []);
    await p.getByRole('button', { name: 'Cancel' }).click();
  }

  console.log('5. A single variant is filled in');
  {
    await find('QA Tracked Bar');
    await p.getByText('+ Restock').first().click();
    await equals('Restock: its one card is chosen', async () => (await chosen(p)).length, 1);
    await p.locator('.qty-input-lg').fill('1');
    check('  Confirm is on', await p.getByRole('button', { name: /Confirm Restock/ }).isEnabled());
    await p.getByRole('button', { name: 'Cancel' }).click();
    await p.getByRole('button', { name: /Add Offcuts/ }).first().click();
    await equals('Add Offcuts: its one card is chosen', async () => (await chosen(p)).length, 1);
    await p.getByRole('button', { name: 'Cancel' }).click();
  }
  await done(p);

  console.log('6. The CEO\'s stock by variant, in the same order');
  {
    const c = await signIn(browser, 'qa_ceo'); await c.goto(BASE + '/inventory');
    await c.getByRole('button', { name: 'QA Profile' }).click(); await c.getByPlaceholder('Search by name or item code...').fill('QA Picks Bar');
    const titles = () => c.locator('div[title]').evaluateAll(ds => ds.map(d => d.getAttribute('title')).filter(t => / - .*: \d/.test(t)).map(t => t.split(':')[0]));
    await equals('White 21ft, White 19ft, Grey 21ft, Grey 19ft', titles, [name('White', '21ft'), name('White', '19ft'), name('Grey', '21ft'), name('Grey', '19ft')]);
    await done(c);
  }

  await browser.close();
  const pass = results.filter(Boolean).length, fail = results.length - pass;
  console.log(`\npass=${pass} fail=${fail}`);
  process.exit(fail ? 1 : 0);
})().catch(e => { console.error(e); process.exit(1); });
