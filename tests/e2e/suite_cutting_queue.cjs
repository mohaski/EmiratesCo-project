// The Cutting Queue: newest day first, part of an order, a cut that went differently, old orders
// cleared without being recorded as cut. Test backend :8010 via Vite :5180, test DB, QA seed.
const { execFileSync } = require('child_process');
const path = require('path');
const { chromium } = require(path.join(__dirname, '../../client/node_modules/playwright'));
const BASE = 'http://localhost:5180', API = 'http://localhost:8010', PW = 'Test1234!';
const results = [];
const check = (l, ok, x = '') => { results.push(ok); console.log(`  [${ok ? 'PASS' : 'FAIL'}] ${l}${x !== '' ? ' — ' + x : ''}`); };
const tok = async u => (await (await fetch(`${API}/users/token`, { method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body: `username=${u}&password=${PW}` })).json()).access_token;
const api = async (t, p, o = {}) => { const r = await fetch(API + p, { ...o, headers: { Authorization: 'Bearer ' + t, 'Content-Type': 'application/json' } }); const b = await r.text(); try { return { status: r.status, data: JSON.parse(b) }; } catch { return { status: r.status, data: b }; } };
const body = p => p.locator('body').innerText();
const SHOTS = process.env.SHOTS;
const shot = (p, name) => (SHOTS ? p.screenshot({ path: `${SHOTS}/${name}.png`, fullPage: true }) : null);

// Orders can't be back-dated through the API. Only ever the throwaway test database.
const age = (orderId, days) => {
  if (!/\/emiratesco_edit_test(\?|$)/.test(process.env.DATABASE_URL || '')) throw new Error('run through tests/run_browser_suites.sh (test database only)');
  execFileSync(path.join(__dirname, '../../server/.venv/bin/python'), ['-c',
    'import os,sys\nfrom sqlalchemy import create_engine,text\nwith create_engine(os.environ["DATABASE_URL"]).begin() as c:\n    c.execute(text(\'UPDATE orders SET created_at = created_at - make_interval(days => :d) WHERE "orderId" = :o\'), {"d": int(sys.argv[2]), "o": int(sys.argv[1])})',
    String(orderId), String(days)]);
};

let M, ME, BAR, vid;
const cutItem = feet => ({ productId: BAR.productId, variantId: vid, quantity: 1, unitPrice: 0, unitType: 'ft', details: { feet, color: 'White', variantId: vid, extras: { Length: '21ft' }, attributes: [{ label: 'Color', value: 'White' }, { label: 'Length', value: '21ft' }], lineItems: [{ type: 'profile-cut', label: `Custom Cut (${feet}ft)`, qty: 1, meta: { length: feet, unit: 'ft' }, rate: 100 }] } });
const get = async id => (await api(M, `/orders/${id}`)).data;
const sale = async (...feet) => { const r = (await api(M, '/orders/', { method: 'POST', body: JSON.stringify({ servedBy: ME.userId, status: 'confirmed', amountPaid: 0, items: feet.map(cutItem) }) })).data; return get(r.orderId); };
const no = o => String(o.orderNo ?? o.orderId);

async function newPage(browser, user) {
  const ctx = await browser.newContext({ viewport: { width: 1200, height: 950 } });
  const p = await ctx.newPage(); p.errs = [];
  p.on('pageerror', e => p.errs.push(e.message)); p.on('dialog', d => d.accept());
  await p.goto(BASE + '/login'); await p.locator('input').nth(0).fill(user); await p.locator('input').nth(1).fill(PW);
  await p.locator('button[type=submit]').click(); await p.waitForFunction(() => !location.pathname.startsWith('/login')); await p.waitForTimeout(900);
  return p;
}
const tab = p => p.getByRole('button', { name: /Cutting Queue/ });
const row = (p, o) => p.locator(`[data-order="${no(o)}"]`);

(async () => {
  M = await tok('qa_manager'); ME = (await api(M, '/users/me')).data;
  BAR = (await api(M, '/products/')).data.find(p => p.name === 'QA Tracked Bar'); vid = BAR.variants[0].variantId;
  const old1 = await sale(1), old2 = await sale(1.5), yesterday = await sale(2);
  age(old1.orderId, 12); age(old2.orderId, 9); age(yesterday.orderId, 1);
  const first = await sale(5), two = await sale(3, 4), other = await sale(6);
  const browser = await chromium.launch();
  const p = await newPage(browser, 'qa_manager');

  console.log('1. Today on top, old orders out of the way');
  await p.goto(BASE + '/orders'); await p.waitForTimeout(1500);
  check('the tab shows how many wait before it is opened, old ones not counted', /Cutting Queue\s*4/.test(await tab(p).innerText()), JSON.stringify(await tab(p).innerText()));
  await tab(p).click(); await p.waitForTimeout(1200);
  check('newest first, by day', JSON.stringify(await p.locator('[data-order]').evaluateAll(els => els.map(e => e.dataset.order))) === JSON.stringify([other, two, first, yesterday].map(no)), (await p.locator('[data-order]').evaluateAll(els => els.map(e => e.dataset.order))).join(','));
  check('day headings', (await p.locator('[data-day] h3').allInnerTexts()).join() === 'Today,Yesterday', (await p.locator('[data-day] h3').allInnerTexts()).join());
  check('the item says its colour and length', /White · 21ft/.test(await row(p, two).innerText()));
  check('nothing ticked, nothing to report yet', await p.locator('input[type=checkbox]:checked').count() === 0 && await p.getByRole('button', { name: /^Report/ }).count() === 0);
  check('no way to tick every order at once', await p.getByRole('button', { name: /Select all/ }).count() === 0);
  await shot(p, '5-queue');

  console.log('2. Half an order, then a whole one');
  await row(p, two).locator('[data-item] input').first().check(); await p.waitForTimeout(200);
  check('one of two items: the order is part ticked', /1 of 2 items/.test(await row(p, two).innerText()) && await row(p, two).locator('input').first().evaluate(e => e.indeterminate));
  await row(p, first).locator('input').first().check();
  await shot(p, '5-ticked');
  await p.getByRole('button', { name: 'Report 2 orders cut' }).click(); await p.waitForTimeout(1500);
  const [t, f] = [await get(two.orderId), await get(first.orderId)];
  check('saved: one item of the first, the whole second', t.items.map(i => i.cuttingCompleted).join() === 'true,false' && f.items[0].cuttingCompleted === true, t.items.map(i => i.cuttingCompleted).join());
  check('the finished order is gone, the half-cut one stays with one item', await row(p, first).count() === 0 && await row(p, two).locator('[data-item]').count() === 1);
  check('the tab count follows', /Cutting Queue\s*3/.test(await tab(p).innerText()), JSON.stringify(await tab(p).innerText()));

  console.log('3. A cut that went differently, corrected from the queue');
  await p.getByPlaceholder('Order number or customer').fill(no(other)); await p.waitForTimeout(300);
  check('typing the worksheet\'s number leaves that order', await p.locator('[data-order]').count() === 1);
  await row(p, other).getByRole('button', { name: 'Cut differently' }).click(); await p.waitForTimeout(500);
  check('pressing it opens the correction, and ticks nothing', /Correct Cutting Outcome/.test(await body(p)) && await p.locator('[data-order] input:checked').count() === 0);
  const src = (await get(other.orderId)).items[0].details.lineItems[0].offcut_sources[0];
  const left = src.remainder_created - 0.5;
  await p.locator('input[type=number]').first().fill(String(left));
  await p.getByRole('button', { name: 'Save Correction' }).click(); await p.waitForTimeout(1800);
  const after = (await get(other.orderId)).items[0];
  check('the measured leftover is booked', Math.abs(after.details.lineItems[0].offcut_sources[0].remainder_created - left) < 0.01, `${src.remainder_created} -> ${after.details.lineItems[0].offcut_sources[0].remainder_created}`);
  check('the order still waits to be ticked, showing the new leftover', !after.cuttingCompleted && (await row(p, other).innerText()).includes(`${left}ft`));
  await shot(p, '5-corrected');
  await row(p, other).locator('input').first().check();
  await p.getByRole('button', { name: 'Report 1 order cut' }).click(); await p.waitForTimeout(1300);
  check('then reported', (await get(other.orderId)).items[0].cuttingCompleted === true);
  check('its own history says who reported it', (await api(M, `/orders/${other.orderId}/operations`)).data.some(o => o.kind === 'cutting_report' && o.actor_name === 'qa_manager'));
  await p.getByPlaceholder('Order number or customer').fill('no such order'); await p.waitForTimeout(300);
  check('a search that finds nothing says so', /No order waiting for a cutting report matches/.test(await body(p)));
  await p.getByPlaceholder('Order number or customer').fill(no(old1)); await p.waitForTimeout(300);
  check('a search finds an old order too', await row(p, old1).count() === 1);
  await p.getByPlaceholder('Order number or customer').fill(''); await p.waitForTimeout(300);

  console.log('4. Old orders: report the known ones, clear the rest without claiming they were cut');
  const box = p.getByTestId('old-cutting');
  check('counted, and folded away', /2 orders more than 7 days old/.test(await box.innerText()) && await box.locator('[data-order]').count() === 0, (await box.innerText()).split('\n')[0]);
  await box.getByRole('button', { name: 'Show' }).click(); await p.waitForTimeout(300);
  await row(p, old2).locator('input').first().check();
  await p.getByRole('button', { name: 'Report 1 order cut' }).click(); await p.waitForTimeout(1300);
  await box.getByRole('button', { name: 'Clear without confirming' }).click(); await p.waitForTimeout(300);
  check('asks first, and says what it means', /not recorded as cut/.test(await body(p)));
  await shot(p, '5-clear');
  await p.getByRole('button', { name: 'Clear without confirming' }).last().click(); await p.waitForTimeout(1500);
  const [o1, o2] = [(await get(old1.orderId)).items[0], (await get(old2.orderId)).items[0]];
  check('the known one is recorded as cut; the other only leaves the queue', o1.cuttingCompleted && !o1.cuttingCompletedAt && o2.cuttingCompleted && !!o2.cuttingCompletedAt, `${o1.cuttingCompletedAt} / ${o2.cuttingCompletedAt}`);
  check('the old section is gone, recent orders untouched', await box.count() === 0 && await p.locator('[data-order]').count() === 2);
  const plan = (await api(M, `/orders/${old1.orderId}/reversal-plan`, { method: 'POST', body: JSON.stringify({ items: [] }) })).data;
  check('a later change to it asks whether it was cut', plan.lines?.[0]?.requires_explicit_answer === true && plan.lines[0].default_physical_state === 'unknown', plan.lines?.[0]?.default_physical_state);

  console.log('5. The order page');
  await p.goto(BASE + '/orders'); await p.waitForTimeout(1200);
  await p.getByPlaceholder(/Search/).first().fill(no(yesterday)); await p.waitForTimeout(1000);
  await p.getByText(no(yesterday), { exact: true }).first().click(); await p.waitForURL('**/orders/review'); await p.waitForTimeout(1200);
  check('its cuts still carry the Correct button', await p.getByRole('button', { name: 'Correct', exact: true }).count() === 1);
  await p.getByRole('button', { name: /Mark Order Cutting Done/ }).click(); await p.waitForTimeout(1300);
  check('a manager can report the cut there', (await get(yesterday.orderId)).items[0].cuttingCompleted === true);
  check('no page errors', p.errs.length === 0, p.errs.join(' | '));
  await p.context().close();

  await browser.close();
  const passed = results.filter(Boolean).length;
  console.log(`\n${passed}/${results.length} passed`);
  process.exit(passed === results.length ? 0 : 1);
})().catch(e => { console.error('Error:', e); process.exit(1); });
