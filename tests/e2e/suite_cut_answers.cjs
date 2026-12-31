// Fewer wrong cut answers: nothing pre-selected on the correction and edit screens, a new bar's
// leftover confirmed before it is booked, "Not cut" closed after a correction, and pieces named
// by their own number. Test backend :8010 via Vite :5180, test DB, QA seed.
const { chromium } = require(require('path').join(__dirname, '../../client/node_modules/playwright'));
const BASE = 'http://localhost:5180', API = 'http://localhost:8010', PW = 'Test1234!';
const results = [];
const check = (l, ok, x = '') => { results.push(ok); console.log(`  [${ok ? 'PASS' : 'FAIL'}] ${l}${x !== '' ? ' — ' + x : ''}`); };
const tok = async u => (await (await fetch(`${API}/users/token`, { method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body: `username=${u}&password=${PW}` })).json()).access_token;
const api = async (t, p, o = {}) => { const r = await fetch(API + p, { ...o, headers: { Authorization: 'Bearer ' + t, 'Content-Type': 'application/json' } }); const b = await r.text(); try { return { status: r.status, data: JSON.parse(b) }; } catch { return { status: r.status, data: b }; } };
const body = p => p.locator('body').innerText();
const SHOTS = process.env.SHOTS;
const shot = (p, name) => (SHOTS ? p.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true }) : null);

let M, ME, BAR, vid;
const units = async len => (await api(M, `/products/${BAR.productId}/offcuts`)).data.filter(o => Math.abs(o.length - len) < 0.01).reduce((n, o) => n + o.quantity, 0);
const bars = async () => (await api(M, '/products/')).data.find(p => p.name === 'QA Tracked Bar').variants[0].stock_quantity;
const offcut = len => api(M, `/products/${BAR.productId}/offcuts/bulk`, { method: 'POST', body: JSON.stringify([{ variant_id: vid, length: len, quantity: 1 }]) });
const cutItem = feet => ({ productId: BAR.productId, variantId: vid, quantity: 1, unitPrice: 0, unitType: 'ft', details: { feet, color: 'White', variantId: vid, extras: { Length: '21ft' }, lineItems: [{ type: 'profile-cut', label: `Custom Cut (${feet}ft)`, qty: 1, meta: { length: feet, unit: 'ft' }, rate: 100 }] } });
const sale = async (...feet) => { const r = (await api(M, '/orders/', { method: 'POST', body: JSON.stringify({ servedBy: ME.userId, status: 'confirmed', amountPaid: 0, items: feet.map(cutItem) }) })).data; return (await api(M, `/orders/${r.orderId}`)).data; };
const source = async (order, item = 0) => { const o = (await api(M, `/orders/${order.orderId}`)).data; return o.items[item].details.lineItems[0].offcut_sources.slice(-1)[0]; };

async function newPage(browser, user) {
  const ctx = await browser.newContext({ viewport: { width: 1400, height: 950 } });
  const p = await ctx.newPage(); p.errs = [];
  p.on('pageerror', e => p.errs.push(e.message)); p.on('dialog', d => d.accept());
  await p.goto(BASE + '/login'); await p.locator('input').nth(0).fill(user); await p.locator('input').nth(1).fill(PW);
  await p.locator('button[type=submit]').click(); await p.waitForFunction(() => !location.pathname.startsWith('/login')); await p.waitForTimeout(900);
  return p;
}
async function openOrder(p, order) {
  await p.goto(BASE + '/orders'); await p.waitForTimeout(1200);
  await p.getByPlaceholder(/Search/).first().fill(String(order.orderNo)); await p.waitForTimeout(1200);
  await p.getByText(String(order.orderNo), { exact: true }).first().click(); await p.waitForURL('**/orders/review'); await p.waitForTimeout(1200);
}
const save = p => p.getByRole('button', { name: 'Save Correction' });

(async () => {
  M = await tok('qa_manager'); ME = (await api(M, '/users/me')).data;
  BAR = (await api(M, '/products/')).data.find(p => p.name === 'QA Tracked Bar'); vid = BAR.variants[0].variantId;
  const browser = await chromium.launch();

  console.log('1. A missing offcut, replaced from a new bar: two questions, neither answered for the manager');
  {
    await offcut(12);
    const order = await sale(10);
    const src = await source(order);
    const p = await newPage(browser, 'qa_manager');
    await openOrder(p, order);
    let t = await body(p);
    check('the order names the source by its piece number', new RegExp(`Source: Piece #${src.source_piece_id}\\b`, 'i').test(t), (t.match(/Source:[^\n]*/i) || [''])[0]);
    check('...and the leftover to keep by its own', new RegExp(`2ft · Piece #${src.remainder_piece_id}\\b`).test(t), (t.match(/2ft[^\n]*/) || [''])[0]);
    await p.getByRole('button', { name: 'Correct', exact: true }).first().click(); await p.waitForTimeout(500);
    await p.getByText('was never used').click(); await p.waitForTimeout(900);
    check('no fate is pre-selected', await p.locator('input[name=source-fate]:checked').count() === 0);
    check('can\'t save yet, and it says why', await save(p).isDisabled() && /Choose what happened to Piece #/.test(await body(p)));
    check('no replacement is offered before that answer', !/Replacement Source/i.test(await body(p)));
    await shot(p, '1-fate');
    await p.locator('[data-fate=missing]').click(); await p.waitForTimeout(1200);
    await p.locator('select').last().selectOption('new'); await p.waitForTimeout(1500);
    const q = p.getByTestId('new-bar-leftover');
    check('the new bar\'s leftover is asked about', /should leave 11ft/i.test(await q.innerText().catch(() => '')), await q.innerText().catch(() => 'not shown'));
    check('nothing pre-selected there either: still blocked', await p.locator('input[name=new-bar-leftover]:checked').count() === 0 && await save(p).isDisabled());
    await p.locator('[data-leftover=measured]').click();
    await q.locator('input[type=number]').fill('12');
    check('longer than the bar can leave: blocked', await save(p).isDisabled());
    await q.locator('input[type=number]').fill('9.5'); await p.waitForTimeout(300);
    await shot(p, '1-leftover');
    check('measured 9.5ft: can save', await save(p).isEnabled());
    const before = await bars();
    await save(p).click(); await p.waitForTimeout(1500);
    check('one bar drawn; 9.5ft booked, not 11ft', await bars() === before - 1 && await units(9.5) === 1 && await units(11) === 0, `${before}->${await bars()} 9.5:${await units(9.5)} 11:${await units(11)}`);
    check('the missing 12ft and its 2ft leftover are off the books', await units(12) === 0 && await units(2) === 0);

    await openOrder(p, order);
    await p.getByRole('button', { name: /Cancel/ }).first().click(); await p.waitForTimeout(1500);
    const modal = p.getByTestId('resolve-cuts-modal');
    check('cancelling it now: "Not cut" can\'t be chosen, and says why', await modal.getByRole('button', { name: /Not cut/ }).isDisabled().catch(() => null)
      && /already recorded this cut as made/.test(await modal.innerText()));
    await shot(p, '1-not-cut-refused');
    await modal.getByRole('button', { name: /Already cut/ }).last().click(); await p.waitForTimeout(300);
    check('"Already cut" goes on', await p.getByTestId('confirm-cuts').isEnabled());
    check('no page errors', p.errs.length === 0, p.errs.join(' | '));
    await p.context().close();
  }

  console.log('2. A replacement from an offcut asks nothing about a new bar');
  {
    await offcut(15); await offcut(13);
    const order = await sale(12.5);
    const p = await newPage(browser, 'qa_manager');
    await openOrder(p, order);
    await p.getByRole('button', { name: 'Correct', exact: true }).first().click(); await p.waitForTimeout(500);
    await p.getByText('was never used').click(); await p.locator('[data-fate=available]').click(); await p.waitForTimeout(1500);
    const names = await p.locator('select').last().locator('option').allInnerTexts();
    check('replacements are listed by piece number', names.some(n => /^Piece #\d+ — 15ft \(qty 1\)/.test(n.trim())), names.join(' | '));
    check('no leftover question, ready to save', await p.getByTestId('new-bar-leftover').count() === 0 && await save(p).isEnabled());
    await p.getByRole('button', { name: 'Cancel', exact: true }).last().click();
    check('no page errors', p.errs.length === 0, p.errs.join(' | '));
    await p.context().close();
  }

  console.log('3. Editing: the cut question has no answer until one is given, at the calculator and at checkout');
  {
    await offcut(8);                                   // the 984 case: a better fit for the new size
    const order = await sale(17.5, 14.5);
    const edited = (await api(M, `/orders/${order.orderId}`)).data.items.find(i => i.details.feet === 14.5).details.lineItems[0].offcut_sources[0];
    await api(M, `/orders/${order.orderId}/mark-cutting-done`, { method: 'PUT' });
    const p = await newPage(browser, 'qa_manager');
    await openOrder(p, order);
    await p.getByRole('button', { name: /Edit Order/ }).click(); await p.waitForTimeout(1800);
    await p.getByRole('button', { name: 'Edit', exact: true }).first().click(); await p.waitForTimeout(1200);
    await p.locator('text=Total feet needed').locator('xpath=ancestor::div[1]').locator('input').first().fill('6'); await p.waitForTimeout(1200);
    const panel = p.getByTestId('edit-cut-panel');
    check('the calculator asks whether the cut was made', await panel.isVisible().catch(() => false));
    check('...with no answer shown as chosen', /ANSWER/i.test(await panel.innerText()) && !/Comes back:/.test(await panel.innerText()), (await panel.innerText()).replace(/\n/g, ' ').slice(0, 160));
    const update = p.getByRole('button', { name: /Update|Save Changes|Add to Order/ }).last();
    check('...and the item can\'t be saved without one', await update.isDisabled());
    await shot(p, '3-edit-panel');
    await panel.locator('button[data-state=not_cut]').first().click(); await p.waitForTimeout(500);
    check('"Not cut" against the order\'s own report has to be confirmed first', /against the report of \d+ \w+/.test(await panel.getByTestId('own-report-wrong').innerText()) && await update.isDisabled());
    await shot(p, '3-own-report');
    await panel.getByRole('button', { name: /Already cut/ }).last().click(); await p.waitForTimeout(1500);
    check('"Already cut" agrees with it: no question', await panel.getByTestId('own-report-wrong').count() === 0); await shot(p, '3-edit-answered');
    await update.click(); await p.waitForTimeout(1000);
    await shot(p, '3-cart');
    // The second item goes altogether: nobody has been asked about its cut yet.
    await p.getByRole('button', { name: 'Remove', exact: true }).last().click(); await p.waitForTimeout(700);
    await p.getByRole('button', { name: /^Confirm & Pay/ }).first().click(); await p.waitForURL('**/checkout'); await p.waitForTimeout(800);
    const pay = p.getByRole('button', { name: /cash/i }).first(); if (await pay.count()) await pay.click().catch(() => {});
    await p.getByRole('button', { name: /^Confirm|^Save|^Update/ }).last().click(); await p.waitForTimeout(1500);
    const modal = p.getByTestId('resolve-cuts-modal');
    check('checkout asks about the removed item\'s cut', await modal.isVisible().catch(() => false));
    check('...only that one is left to answer, and none is given for it', /1 to answer/i.test(await modal.innerText()) && await p.getByTestId('confirm-cuts').isDisabled(), (await modal.innerText()).match(/\d+ to answer/i)?.[0] ?? 'none');
    await shot(p, '3-checkout');
    await modal.locator('button[data-state=not_cut]:visible').first().click(); await p.waitForTimeout(300);
    check('...where "Not cut" has to be confirmed as well', await modal.getByTestId('own-report-wrong').isVisible() && await p.getByTestId('confirm-cuts').isDisabled());
    await modal.getByTestId('confirm-own-report-wrong').click(); await p.waitForTimeout(300);
    check('...and then says the report is set aside', await modal.getByTestId('own-report-set-aside').isVisible() && await p.getByTestId('confirm-cuts').isEnabled());
    await p.getByTestId('confirm-cuts').click(); await p.waitForURL('**/checkout/receipt', { timeout: 15000 }).catch(() => {}); await p.waitForTimeout(1200);
    const now = (await api(M, `/orders/${order.orderId}`)).data;
    const src = now.items[0]?.details.lineItems[0].offcut_sources[0];
    check('saved: one item left', now.items.length === 1, now.items.length);
    check('the 6ft came out of its own 14.5ft, not the 8ft on the rack', Math.abs(src.offcut_length - 14.5) < 0.01 && src.source_piece_id !== edited.source_piece_id && await units(8) === 1, src.offcut_length);
    const t = await body(p);
    check('the worksheet names the piece and the leftover to keep', new RegExp(`Source: Piece #${src.source_piece_id}`, 'i').test(t) && new RegExp(`8\\.5ft · Piece #${src.remainder_piece_id}`).test(t), (t.match(/Source:[^\n]*/i) || ['no worksheet'])[0]);
    await shot(p, '3-worksheet');
    await openOrder(p, order);
    await p.locator('[data-op-kind=edit]').first().getByTestId('op-correct').click(); await p.waitForTimeout(1500);
    check('"Correct answers" remembers that the report was confirmed wrong', await p.getByTestId('correct-preview').isEnabled());
    check('...and shows it on that line', await p.getByTestId('own-report-set-aside').isVisible());
    await shot(p, '3-correct-answers');
    check('no page errors', p.errs.length === 0, p.errs.join(' | '));
    await p.context().close();
  }

  console.log('4. The number on a piece can be found in Offcut Management');
  {
    const p = await newPage(browser, 'qa_ceo');
    const rows = (await api(await tok('qa_ceo'), '/products/offcuts/all')).data;
    const r = rows.find(x => x.product_id === BAR.productId && Math.abs(x.length - 8.5) < 0.01);
    await p.goto(BASE + '/offcuts'); await p.waitForTimeout(1500);
    await p.getByRole('button', { name: 'QA Profile' }).first().click(); await p.waitForTimeout(400);
    await p.getByRole('button', { name: 'GENERAL' }).click(); await p.waitForTimeout(900);
    check('the 8.5ft is listed as its piece number', r?.piece_ids.length === 1 && (await body(p)).includes(`Piece #${r.piece_ids[0]}`), JSON.stringify(r?.piece_ids));
    await shot(p, '4-offcuts');
    check('no page errors', p.errs.length === 0, p.errs.join(' | '));
    await p.context().close();
  }

  await browser.close();
  const passed = results.filter(Boolean).length;
  console.log(`\n${passed}/${results.length} passed`);
  process.exit(passed === results.length ? 0 : 1);
})().catch(e => { console.error('Error:', e); process.exit(1); });
