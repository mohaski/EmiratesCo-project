// Two orders on one bar or sheet, and the first one is changed: the other's cutting report is not
// overruled by accident, its worksheet says what to fetch now, and both say "print it again".
// The same for the order's own report, asked once for all the lines cut from one sheet.
// Also: an old order that is re-cut is today's work on the Cutting Queue.
// Test backend :8010 via Vite :5180, test DB, QA seed.
const { execFileSync } = require('child_process');
const path = require('path');
const { chromium } = require(path.join(__dirname, '../../client/node_modules/playwright'));
const BASE = 'http://localhost:5180', API = 'http://localhost:8010', PW = 'Test1234!', PIN = '4321';
const results = [];
const check = (l, ok, x = '') => { results.push(!!ok); console.log(`  [${ok ? 'PASS' : 'FAIL'}] ${l}${x !== '' ? ' — ' + x : ''}`); };
const tok = async u => (await (await fetch(`${API}/users/token`, { method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body: `username=${u}&password=${PW}` })).json()).access_token;
const api = async (t, p, o = {}) => { const r = await fetch(API + p, { ...o, headers: { Authorization: 'Bearer ' + t, 'Content-Type': 'application/json' } }); const b = await r.text(); try { return { status: r.status, data: JSON.parse(b) }; } catch { return { status: r.status, data: b }; } };
const body = p => p.locator('body').innerText();
const SHOTS = process.env.SHOTS;
const shot = (p, name) => (SHOTS ? p.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true }) : null);
const today = new Date().toLocaleDateString('en-GB', { timeZone: 'Africa/Nairobi', day: 'numeric', month: 'long' });

// Orders can't be back-dated, nor the seeded glass tracked, through the API. Only ever the
// throwaway test database.
const sql = (statement, values) => {
  if (!/\/emiratesco_edit_test(\?|$)/.test(process.env.DATABASE_URL || '')) throw new Error('run through tests/run_browser_suites.sh (test database only)');
  execFileSync(path.join(__dirname, '../../server/.venv/bin/python'), ['-c',
    'import json,os,sys\nfrom sqlalchemy import create_engine,text\nwith create_engine(os.environ["DATABASE_URL"]).begin() as c:\n    c.execute(text(sys.argv[1]), json.loads(sys.argv[2]))', statement, JSON.stringify(values)]);
};
const age = (orderId, days) => sql('UPDATE orders SET created_at = created_at - make_interval(days => :d) WHERE "orderId" = :o', { d: days, o: orderId });

let M, ME, BAR, bar, GLASS, glass;
const barItem = feet => ({ productId: BAR.productId, variantId: bar, quantity: 1, unitPrice: 0, unitType: 'ft', details: { feet, color: 'White', variantId: bar, extras: { Length: '21ft' }, attributes: [{ label: 'Color', value: 'White' }], lineItems: [{ type: 'profile-cut', label: `Custom Cut (${feet}ft)`, qty: 1, meta: { length: feet, unit: 'ft' }, rate: 100 }] } });
const glassItem = (...sizes) => ({ productId: GLASS.productId, variantId: glass, quantity: 1, unitPrice: 0, unitType: 'sqft', details: { variantId: glass, attributes: [{ label: 'Thickness', value: '4mm' }], lineItems: sizes.map(([l, w]) => ({ type: 'glass-cut', label: `Cut: ${l}x${w}mm`, qty: 1, meta: { l, w, u: 'mm', area: +(l / 304.8 * w / 304.8).toFixed(3) }, rate: 100 })) } });
const get = async id => (await api(M, `/orders/${id}`)).data;
const sale = async item => { const r = (await api(M, '/orders/', { method: 'POST', body: JSON.stringify({ servedBy: ME.userId, status: 'confirmed', amountPaid: 0, items: [item] }) })).data; return get(r.orderId); };
const cutOf = o => o.items[0].details.lineItems[0].offcut_sources.slice(-1)[0];
const no = o => String(o.orderNo ?? o.orderId);

async function newPage(browser) {
  const ctx = await browser.newContext({ viewport: { width: 1300, height: 950 } });
  const p = await ctx.newPage(); p.errs = [];
  p.on('pageerror', e => p.errs.push(e.message)); p.on('dialog', d => d.accept());
  await p.goto(BASE + '/login'); await p.locator('input').nth(0).fill('qa_manager'); await p.locator('input').nth(1).fill(PW);
  await p.locator('button[type=submit]').click(); await p.waitForFunction(() => !location.pathname.startsWith('/login')); await p.waitForTimeout(900);
  return p;
}
async function openOrder(p, order) {
  await p.goto(BASE + '/orders'); await p.waitForTimeout(1200);
  await p.getByPlaceholder(/Search/).first().fill(no(order)); await p.waitForTimeout(1200);
  await p.getByText(no(order), { exact: true }).first().click(); await p.waitForURL('**/orders/review'); await p.waitForTimeout(1200);
}
async function printSheet(p) {
  await p.getByRole('button', { name: /Print Receipt/ }).click(); await p.waitForURL('**/checkout/receipt'); await p.waitForTimeout(1800);
}

(async () => {
  M = await tok('qa_manager'); ME = (await api(M, '/users/me')).data;
  await api(await tok('qa_ceo'), '/settings/cancel-pin', { method: 'PUT', body: JSON.stringify({ pin: PIN, currentPassword: PW }) });
  sql('UPDATE products SET track_offcuts = true WHERE name = :n', { n: 'QA Clear Glass' });
  const products = (await api(M, '/products/')).data;
  BAR = products.find(p => p.name === 'QA Tracked Bar'); bar = BAR.variants[0].variantId;
  GLASS = products.find(p => p.name === 'QA Clear Glass'); glass = GLASS.variants.find(v => v.name === '4mm').variantId;
  const browser = await chromium.launch();
  const p = await newPage(browser);

  console.log('1. Cancelling an order whose leftover another order reported cut');
  const a = await sale(barItem(5)), b = await sale(barItem(3));
  check('the second order is cut from the first one\'s leftover', cutOf(b).source_piece_id === cutOf(a).remainder_piece_id);
  await api(M, `/orders/${b.orderId}/mark-cutting-done`, { method: 'PUT' });
  await openOrder(p, a);
  check('an unchanged order has no notice', await p.getByTestId('worksheet-changed').count() === 0);
  await p.getByRole('button', { name: /Cancel Order/ }).click(); await p.waitForTimeout(1500);
  const modal = p.getByTestId('resolve-cuts-modal'), later = modal.locator('[data-later-cut]'), go = p.getByTestId('confirm-cuts');
  check('the question names the order and when it was reported', new RegExp(`order #${no(b)}\\b`, 'i').test(await later.innerText()) && (await later.innerText()).includes(`Reported cut on ${today}.`), (await later.innerText()).replace(/\n/g, ' '));
  check('its own cut was never reported: nothing said', await modal.getByTestId('own-reported').count() === 0);
  await modal.locator('button[data-state=not_cut]:visible').first().click();
  await later.locator('button[data-state=not_cut]').click(); await p.waitForTimeout(200);
  check('"Not cut" against that report has to be confirmed first', await modal.getByTestId('report-wrong').isVisible() && await go.isDisabled(), (await modal.getByTestId('report-wrong').innerText()).split('\n')[0]);
  await shot(p, '6-report-wrong');
  await later.locator('button[data-state=already_cut]').click(); await p.waitForTimeout(200);
  check('"Already cut" agrees with it: no question', await modal.getByTestId('report-wrong').count() === 0 && await go.isEnabled());
  await later.locator('button[data-state=not_cut]').click(); await p.waitForTimeout(200);
  await modal.getByTestId('confirm-report-wrong').click(); await p.waitForTimeout(200);
  check('confirmed: says what happens, and goes on', /goes back on the Cutting Queue/.test(await later.innerText()) && await go.isEnabled());
  await go.click(); await p.waitForTimeout(900);
  await p.locator('input[type=password]').fill(PIN);
  await p.locator('form').last().getByRole('button', { name: 'Cancel Order' }).click(); await p.waitForTimeout(2000);
  const b2 = await get(b.orderId), src = cutOf(b2);
  check('cancelled', (await get(a.orderId)).status === 'cancelled');
  check('the other order waits to be cut again', b2.items[0].cuttingCompleted === false);

  console.log('2. The other order\'s worksheet');
  await openOrder(p, b);
  const notice = p.getByTestId('worksheet-changed');
  check('the order page says it changed, and why', (await notice.innerText()).includes(`order #${no(a)} was changed`) && /print it again/.test(await notice.innerText()), await notice.innerText());
  const rack = (await api(M, `/products/${BAR.productId}/offcuts`)).data.find(o => Math.abs(o.length - 18) < 0.01);
  check('a new bar, and the 18ft that is really left', src.physical?.kind === 'new_bar' && rack && /Source: New bar/i.test(await body(p)) && new RegExp(`18ft · Piece #${src.physical.keep_piece_id}`).test(await body(p)), JSON.stringify(src.physical));
  await shot(p, '6-order-changed');
  await printSheet(p);
  const slip = await body(p);
  check('printed again: marked as the new one, with the same source', await p.getByTestId('replaces-earlier').count() === 1 && /Source: New bar/i.test(slip) && new RegExp(`18ft · Piece #${src.physical?.keep_piece_id}`).test(slip));
  await shot(p, '6-slip-bar');

  console.log('3. Glass: a part of a sheet nobody has cut');
  const ga = await sale(glassItem([600, 1200])), gb = await sale(glassItem([800, 900]));
  check('the second is cut from the first one\'s leftover', cutOf(ga).remainders_created.some(r => r.piece_id === cutOf(gb).source_piece_id));
  await openOrder(p, gb); await printSheet(p);
  check('before any change: an ordinary worksheet', await p.getByTestId('whole-sheet').count() === 0 && await p.getByTestId('replaces-earlier').count() === 0);
  const plan = (await api(M, `/orders/${ga.orderId}/reversal-plan`)).data;
  const conf = Object.fromEntries(plan.lines.map(l => [l.line_ref, { physicalState: 'not_cut', laterCuts: Object.fromEntries(l.later_cuts.map(c => [c.item_id, 'not_cut'])) }]));
  const cancel = await api(M, `/orders/${ga.orderId}/cancel`, { method: 'PUT', body: JSON.stringify({ pin: PIN, cutConfirmations: conf, planToken: plan.plan_token }) });
  check('the first order is cancelled, nothing cut', cancel.status === 200, JSON.stringify(cancel.data).slice(0, 120));
  await openOrder(p, gb);
  const wholeText = await p.getByTestId('whole-sheet').innerText().catch(() => '');
  const ph = cutOf(await get(gb.orderId)).physical;
  check('fetch a new sheet, cut the part off, keep the rest by number', /^Take a new sheet, 2440×1830\. Cut the 1840×1830 below off it first\./.test(wholeText) && ph?.keep.length > 0 && ph.keep.filter(k => k.status !== 'scrap').every(k => wholeText.includes(`#${k.piece_id}`)), wholeText);
  await printSheet(p);
  check('the thermal worksheet says the same', (await p.getByTestId('whole-sheet').first().innerText()) === wholeText && /PART OF NEW SHEET/.test(await body(p)));
  const show = p.getByRole('button', { name: 'Show preview' }); if (await show.count()) { await show.click(); await p.waitForTimeout(600); }
  const page = p.locator('.a4-page').first();
  check('so does the A4 sheet, and the pick list names the whole sheet', (await page.innerText()).includes(wholeText) && /Part of new sheet\s+2440 × 1830/.test(await page.innerText()) && /replaces the sheet printed before/.test(await page.innerText()));
  const cut = await page.locator('[data-panel]').evaluateAll(els => els.filter(e => e.scrollHeight > e.clientHeight + 1).length);
  check('nothing on its cards is cut off', cut === 0, cut);
  await shot(p, '6-slip-glass');
  if (SHOTS) await page.screenshot({ path: `${SHOTS}/6-a4-glass.png` });

  console.log('4. An order\'s own cutting report, for two lines cut from one sheet');
  const own = await sale(glassItem([1700, 1100], [1700, 1200]));   // too big for any leftover: both on one new sheet
  await api(M, `/orders/${own.orderId}/mark-cutting-done`, { method: 'PUT' });
  await openOrder(p, own);
  await p.getByRole('button', { name: /Cancel Order/ }).click(); await p.waitForTimeout(1500);
  const small = modal.locator('[data-line-ref$=":0"]'), wrongReport = modal.getByTestId('own-report-wrong');
  check('the two lines are on one sheet', /same sheet as/.test(await small.innerText()));
  check('it says when it was reported, and asks nothing yet', (await modal.getByTestId('own-reported').innerText()).includes(today) && await wrongReport.count() === 0);
  await small.locator('button[data-state=not_cut]').click(); await p.waitForTimeout(200);
  check('"Not cut" against it has to be confirmed first', (await wrongReport.innerText()).includes(`against the report of ${today}`) && /2 to answer/i.test(await modal.innerText()) && await go.isDisabled(), (await wrongReport.innerText()).split('\n')[0]);
  check('the line that shares the sheet says where it comes back', /Comes back: nothing separate\. The whole sheet goes back to stock, listed under the 1 x 1700x1200mm line/.test(await small.innerText()), (await small.innerText()).split('\n').slice(-1)[0]);
  await shot(p, '6-own-report');
  await modal.getByTestId('confirm-own-report-wrong').click(); await p.waitForTimeout(200);
  check('confirmed once for both lines', await modal.getByTestId('own-report-set-aside').isVisible() && await go.isEnabled());
  await shot(p, '6-own-report-confirmed');
  await go.click(); await p.waitForTimeout(900);
  await p.locator('input[type=password]').fill(PIN);
  await p.locator('form').last().getByRole('button', { name: 'Cancel Order' }).click(); await p.waitForTimeout(2000);
  check('cancelled', (await get(own.orderId)).status === 'cancelled');

  console.log('5. The Cutting Queue');
  const old = await sale(barItem(2)); age(old.orderId, 12);
  const editPlan = (await api(M, `/orders/${old.orderId}/reversal-plan`)).data;
  const edit = await api(M, `/orders/${old.orderId}/edit`, { method: 'PUT', body: JSON.stringify({ servedBy: ME.userId, amountPaid: 0, items: [barItem(4)], cutConfirmations: { [editPlan.lines[0].line_ref]: { physicalState: 'not_cut', laterCuts: {} } } }) });
  check('an order of 12 days ago is re-cut today', edit.status === 200, JSON.stringify(edit.data).slice(0, 120));
  await p.goto(BASE + '/orders'); await p.waitForTimeout(1200);
  await p.getByRole('button', { name: /Cutting Queue/ }).click(); await p.waitForTimeout(1200);
  const row = o => p.locator(`[data-order="${no(o)}"]`);
  const top = await p.locator('[data-day]').first().innerText();
  check('it is under Today, first, not among the old ones', /^Today/.test(top) && await p.locator('[data-order]').first().getAttribute('data-order') === no(old) && await p.getByTestId('old-cutting').count() === 0, top.split('\n')[0]);
  check('and says when it was placed', /placed \d+ \w+ · changed/.test(await row(old).innerText()), (await row(old).innerText()).split('\n').find(l => /placed/.test(l)) || 'not shown');
  check('it and the order whose neighbour changed say so', (await row(old).getByTestId('worksheet-changed').innerText()).includes(`the order was changed on ${today}`) && (await row(b).getByTestId('worksheet-changed').innerText()).includes(`order #${no(a)} was changed`));
  await shot(p, '6-queue');
  check('no page errors', p.errs.length === 0, p.errs.join(' | '));
  await p.context().close();

  await browser.close();
  const passed = results.filter(Boolean).length;
  console.log(`\n${passed}/${results.length} passed`);
  process.exit(passed === results.length ? 0 : 1);
})().catch(e => { console.error('Error:', e); process.exit(1); });
