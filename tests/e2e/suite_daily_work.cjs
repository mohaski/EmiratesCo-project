// The figures the shop reads every day, checked against sales whose amounts are known here:
// the CEO dashboard, the dues list, the till's bar prices, and a delivery entered, finalized
// and corrected in Stock Control. Waits for what it expects to see, never for a fixed time.
const { chromium } = require(require('path').join(__dirname, '../../client/node_modules/playwright'));
const BASE = 'http://localhost:5180', API = 'http://localhost:8010', PW = 'Test1234!';
const results = [];
const check = (l, ok, x = '') => { results.push(!!ok); console.log(`  [${ok ? 'PASS' : 'FAIL'}] ${l}${x !== '' ? ' — ' + x : ''}`); };
const tok = async u => (await (await fetch(`${API}/users/token`, { method: 'POST', headers: { 'Content-Type': 'application/x-www-form-urlencoded' }, body: `username=${u}&password=${encodeURIComponent(PW)}` })).json()).access_token;
const api = async (t, p, o = {}) => { const r = await fetch(API + p, { ...o, headers: { Authorization: 'Bearer ' + t, 'Content-Type': 'application/json' } }); const b = await r.text(); try { return { status: r.status, data: JSON.parse(b) }; } catch { return { status: r.status, data: b }; } };
const must = async (...a) => { const r = await api(...a); if (r.status !== 200) throw new Error(`${a[1]} -> ${r.status} ${JSON.stringify(r.data)}`); return r.data; };
const post = (t, p, b) => must(t, p, { method: 'POST', body: JSON.stringify(b) });

// Polls until fn() gives `want` (or, with no `want`, anything truthy); returns the last answer.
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

(async () => {
  const M = await tok('qa_manager'), CEO = await tok('qa_ceo'), me = (await must(M, '/users/me')).userId;
  const products = await must(M, '/products/'), product = n => products.find(p => p.name === n);
  const customer = (await must(M, '/users/customers')).find(c => c.name === 'QA Customer');
  const widget = product('QA Widget');
  await must(CEO, '/settings/cancel-pin', { method: 'PUT', body: JSON.stringify({ pin: '4321', currentPassword: PW }) });
  // Widgets are KSH 100 each.
  const sale = (qty, paid, paymentMethod, paymentDetails) => post(M, '/orders/', {
    customerId: customer.customerId ?? customer.id, servedBy: me, amountPaid: paid, paymentMethod, paymentDetails, status: 'confirmed',
    items: [{ productId: widget.productId, variantId: widget.variants[0].variantId, quantity: qty, unitPrice: 100, unitType: 'pcs', details: { quantity: qty } }] });
  const browser = await chromium.launch();

  console.log('1. CEO dashboard');
  await sale(3, 300, 'cash');                                   // cash 300
  await sale(5, 500, 'mpesa');                                  // M-Pesa 500
  await sale(2, 200, 'split', { cash: 50, mpesa: 150 });        // cash 50, M-Pesa 150
  const owing = await sale(9, 100, 'cash');                     // cash 100, owes 800
  const gone = await sale(4, 400, 'cash');                      // cash 400, handed back below
  await must(M, `/orders/${gone.orderId}/cancel`, { method: 'PUT', body: JSON.stringify({ pin: '4321', refundMethod: 'cash' }) });
  await post(M, '/financials/payments', { orderId: owing.orderId, amount: 250, paymentMethod: 'mpesa' });   // M-Pesa 250, owes 550
  {
    // Cash 300 + 50 + 100 + 400 - 400 = 450. M-Pesa 500 + 150 + 250 = 900. Together 1,350.
    const p = await signIn(browser, 'qa_ceo'); await p.goto(BASE + '/');
    const card = label => () => text(p.locator('.metric-card', { hasText: label }));
    await equals('money received today', card('Total Revenue'), '💰 TOTAL REVENUE KSH 1,350 Today');
    await equals('still owed, by one account', card('Pending Credits'), '⚡ PENDING CREDITS KSH 550 1 account');
    // A bar shows its own amount when clicked.
    const bar = async label => { await p.locator('.ceo-charts-grid span', { hasText: new RegExp(`^${label}$`) }).first().locator('xpath=preceding-sibling::div[1]').click(); };
    const detail = label => () => text(p.locator('.ceo-charts-grid div', { hasText: new RegExp(`^${label} · .*% of total`, 's') }).last());
    const heights = async () => { const h = async l => (await p.locator('.ceo-charts-grid span', { hasText: new RegExp(`^${l}$`) }).first().locator('xpath=preceding-sibling::div[1]').evaluate(e => parseFloat(e.style.height))); return [await h('Cash'), await h('M-Pesa')].map(Math.round); };
    await equals('the bars: cash is half of M-Pesa', heights, [65, 130]);
    await bar('Cash');
    await equals('cash', async () => (await detail('Cash')()).match(/KSH ([\d,]+)/)[1], '450');
    await bar('M-Pesa');
    await equals('M-Pesa', async () => (await detail('M-Pesa')()).match(/KSH ([\d,]+)/)[1], '900');
    check('  its share: 67% in 3 payments', /67% of total 3 transactions/.test(await detail('M-Pesa')()), await detail('M-Pesa')());
    await sale(1, 100, 'cash');
    await equals('a new sale is added without reloading', card('Total Revenue'), '💰 TOTAL REVENUE KSH 1,450 Today');
    await done(p);
  }

  console.log('2. Dues list');
  {
    const p = await signIn(browser, 'qa_manager'); await p.goto(BASE + '/debt-management');
    await p.getByRole('button', { name: /Dues Follow-Up/ }).click();
    const rows = async () => (await p.locator('tbody tr').allInnerTexts()).map(t => t.replace(/\s+/g, ' ').match(/#\d+ KSH [\d,.]+/)?.[0]);
    await equals('one line, KSH 550, on the right order', rows, [`#${owing.orderNo} KSH 550`]);
    const newer = await sale(12, 0);
    await equals('a new debt of 1,200 joins it, on top', rows, [`#${newer.orderNo} KSH 1,200`, `#${owing.orderNo} KSH 550`]);
    await p.getByRole('columnheader', { name: /Days Outstanding/ }).click();
    await equals('clicking Days Outstanding turns it oldest first', rows, [`#${owing.orderNo} KSH 550`, `#${newer.orderNo} KSH 1,200`]);
    await p.getByRole('button', { name: /Collect Debt/ }).first().click();
    const top = async o => (await p.getByText(String(o.orderNo), { exact: true }).first().boundingBox()).y;
    await equals('Collect Debt lists the newest debt first too', async () => (await top(newer)) < (await top(owing)), true);
    await done(p);
  }

  console.log('3. The till: a bar sold whole, by the half and by the foot');
  {
    // White 19.5ft: 1,950 whole, 1,000 a half, 100 a foot.
    const p = await signIn(browser, 'qa_cashier'); await p.goto(BASE + '/sales');
    await p.getByPlaceholder('Search by name or phone...').fill('QA Cus'); await p.getByText('QA Customer').first().click();
    await p.getByRole('button', { name: /QA Profile/ }).click();
    const open = () => p.locator('.product-card', { hasText: 'QA Profile Bar' }).first().click();
    const box = label => p.getByText(label, { exact: true });
    const half = () => box('Half Length').locator('xpath=ancestor::div[2]').getByRole('button').click();
    const full = n => box('Full Length').locator('xpath=ancestor::div[2]').locator('input').fill(String(n));
    const feet = n => box('Total feet needed').locator('xpath=ancestor::div[1]').locator('input').first().fill(String(n));
    const add = p.getByRole('button', { name: '+ Add to Order' });
    const shown = async () => (await p.locator('p', { hasText: /^Total$/ }).locator('xpath=following-sibling::p[1]').innerText()).replace(/[^\d.]/g, '');
    await open(); await add.waitFor();
    await half(); await equals('one half: 1,000', shown, '1000');
    await full(2); await equals('and two whole bars: 4,900', shown, '4900');
    await feet(5); await equals('and a 5 ft cut: 5,400', shown, '5400');
    await add.click();
    const checkout = p.getByRole('button', { name: /^Checkout KSH/ });
    await equals('the checkout button asks for the same', () => text(checkout), 'Checkout KSH5400');
    const before = (await must(M, '/orders/')).length;
    await checkout.click(); await p.waitForURL('**/checkout');
    await p.getByRole('button', { name: /cash/i }).first().click();
    await p.getByRole('button', { name: /^Confirm/ }).click();
    await equals('one order is saved', async () => (await must(M, '/orders/')).length - before, 1);
    const saved = (await must(M, '/orders/'))[0];
    check('the customer is charged the 5,400 shown', saved.total === 5400, saved.total);
    await done(p);
  }

  console.log('4. A delivery: entered, finalized, corrected');
  {
    const made = await post(CEO, '/products/', { name: 'QA Boxed Screws', category_id: product('QA Hinge').category_id, unit: 'pcs', applicable_attributes: ['Pack'],
      variants: [{ attributes: { Pack: '12pcs' }, stock_quantity: 24, price: 5, unit_quantity: 12 }] });
    const bar = product('QA Tracked Bar');
    const stock = async () => { const x = (await must(M, '/products/')).find(y => y.productId === made.id); return x.variants[0].stock_quantity; };
    const rack = async () => (await must(CEO, `/products/${bar.productId}/offcuts?variant_id=${bar.variants[0].variantId}`)).map(o => [o.length, o.quantity]);
    const p = await signIn(browser, 'qa_manager'); await p.goto(BASE + '/inventory');
    const find = async (category, name) => { await p.getByRole('button', { name: category }).click(); await p.getByPlaceholder('Search by name or item code...').fill(name); };
    await find('QA Fittings', 'QA Boxed');
    await p.getByText('+ Restock').first().click();
    await p.locator('.qty-input-lg').fill('3'); await p.getByRole('button', { name: /Confirm Restock/ }).click();
    await find('QA Profile', 'QA Tracked');
    await p.getByRole('button', { name: /Add Offcuts/ }).first().click();
    await p.getByPlaceholder(/^length/).fill('4'); await p.getByPlaceholder('1', { exact: true }).fill('3');
    await p.locator('.modal-footer-pad button').last().click();
    const finalize = p.getByRole('button', { name: /^Finalize Session/ });
    await equals('two lines waiting', () => text(finalize), 'Finalize Session (2)');
    check('  nothing has moved yet', await stock() === 24 && (await rack()).length === 0);
    await finalize.click();
    await equals('finalized: 3 boxes are 36 pieces', stock, 60);
    await equals('  and 3 offcuts of 4 ft', rack, [[4, 3]]);
    await equals('  the list is empty again', () => text(finalize), 'Finalize Session');
    await done(p);

    const c = await signIn(browser, 'qa_ceo'); await c.goto(BASE + '/inventory');
    await c.getByRole('button', { name: 'Stock Sessions' }).click();
    await c.getByRole('button', { name: /^Session #/ }).first().click();
    const line = name => c.getByText(name).first().locator('xpath=ancestor::div[2]');
    check('the CEO sees 24 → 60', /24 → 60/.test(await text(line(/QA Boxed Screws/))), await text(line(/QA Boxed Screws/)));
    await line(/QA Boxed Screws/).getByTitle('Correct this line').click();
    await line(/QA Boxed Screws/).locator('input').fill('2'); await line(/QA Boxed Screws/).getByRole('button', { name: '✓' }).click();
    await equals('corrected to 2 boxes: 12 pieces come off', stock, 48);
    await equals('  the line says so', async () => /24 → 48/.test(await text(line(/QA Boxed Screws/))), true);
    await line(/QA Tracked Bar/).getByTitle('Correct this line').click();
    await line(/QA Tracked Bar/).getByPlaceholder('length').fill('5'); await line(/QA Tracked Bar/).getByPlaceholder('qty').fill('1');
    await line(/QA Tracked Bar/).getByRole('button', { name: '✓' }).click();
    await equals('the offcuts were really one of 5 ft', rack, [[5, 1]]);
    await done(c);
  }

  await browser.close();
  const passed = results.filter(Boolean).length;
  console.log(`\n${passed}/${results.length} passed`);
  process.exit(passed === results.length ? 0 : 1);
})().catch(e => { console.error('Error:', e); process.exit(1); });
