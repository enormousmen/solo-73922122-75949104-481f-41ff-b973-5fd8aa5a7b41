/* 保存点 UI 验证（jsdom）：设点 -> 改动 -> 回退 -> 等锁回退。
 *
 * 运行：NODE_PATH=<jsdom node_modules> node tests/ui_savepoint_check.js [BASE]
 */

const BASE = process.argv[2] || 'http://127.0.0.1:8000';

async function main() {
  let JSDOM;
  try { ({ JSDOM } = require('jsdom')); } catch (e) {
    console.error('未找到 jsdom。'); process.exit(2);
  }
  const failures = [];
  let checks = 0;
  const check = (c, label) => { checks++; console.log(`  [${c ? 'PASS' : 'FAIL'}] ${label}`); if (!c) failures.push(label); };
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  async function waitFor(pred, timeout = 6000, label) {
    const t0 = Date.now();
    while (Date.now() - t0 < timeout) {
      let v; try { v = await pred(); } catch (_) { v = false; }
      if (v) return true;
      await sleep(120);
    }
    console.log(`  [FAIL] 等待超时：${label}`); failures.push('timeout ' + label); return false;
  }
  const apiState = async () => (await (await fetch(BASE + '/api/state')).json()).state;
  const apiTx = (st, id) => st.transactions.find((t) => t.id === id);
  const apiRow = (st, id) => st.rows.find((r) => r.row_id === id);

  await fetch(BASE + '/api/reset', { method: 'POST' });
  const html = await (await fetch(BASE + '/')).text();
  const dom = new JSDOM(html, { url: BASE + '/', runScripts: 'outside-only' });
  const { window } = dom;
  window.confirm = () => true;
  window.alert = () => {};
  window.CSS = window.CSS || {};
  window.CSS.escape = window.CSS.escape || ((s) => String(s).replace(/[^a-zA-Z0-9_-]/g, '\\$&'));
  window.fetch = (p, opts) => fetch(new URL(p, BASE + '/').toString(), opts);
  window.eval(await (await fetch(BASE + '/static/app.js')).text());
  window.document.dispatchEvent(new window.Event('DOMContentLoaded'));
  const doc = window.document;
  const card = (id) => doc.querySelector(`.tx-card[data-tx-card="${id}"]`);
  const fire = (el, type) => el.dispatchEvent(new window.Event(type, { bubbles: true, cancelable: true }));

  await waitFor(() => doc.querySelectorAll('#inventory-body tr').length === 6, 6000, '库存表渲染');
  doc.querySelector('#btn-open-tx').click();
  await waitFor(() => !!card('T1') && !!card('T1').querySelector('form.modify-form'), 6000, 'T1 卡片');
  doc.querySelector('#btn-open-tx').click();       // T2
  await waitFor(() => !!card('T2'), 6000, 'T2 卡片');

  // T1 改 R1 +10
  let form = card('T1').querySelector('form.modify-form');
  form.elements.row_id.value = 'R1';
  form.elements.delta.value = '10';
  fire(form, 'submit');
  await waitFor(() => card('T1').querySelector('.private-val') &&
    card('T1').querySelector('.private-val').textContent === '110', 6000, 'T1 私有 110');
  check(card('T1').querySelector('.sp-form input[name="sp_name"]') !== null, '进行中事务卡显示设置保存点表单');
  check(card('T1').querySelector('.sp-section').textContent.includes('未设置保存点'), '初始无保存点提示');

  // 设点 A
  let spForm = card('T1').querySelector('form.sp-form');
  spForm.elements.sp_name.value = 'A';
  fire(spForm, 'submit');
  await waitFor(() => card('T1').querySelector('.sp-chip'), 6000, '保存点 A 出现');
  check(card('T1').querySelector('.sp-chip').textContent.includes('A'), '卡片显示保存点 A');
  check(!!card('T1').querySelector('button[data-act="sp-rollback"][data-sp="A"]'), '卡片提供回退到 A 的按钮');
  let st = await apiState();
  check(apiTx(st, 'T1').savepoints.map((s) => s.name).join(',') === 'A', '服务端记录保存点 A');

  // T1 改 R2 +5（设点后）
  form = card('T1').querySelector('form.modify-form');
  form.elements.row_id.value = 'R2';
  form.elements.delta.value = '5';
  fire(form, 'submit');
  await waitFor(async () => {
    const s = await apiState();
    return apiTx(s, 'T1').holds.includes('R2');
  }, 6000, 'T1 获得 R2');
  check(apiRow(await apiState(), 'R2').lock_owner === 'T1', 'R2 由 T1 持有');

  // 回退到 A
  card('T1').querySelector('button[data-act="sp-rollback"][data-sp="A"]').click();
  await waitFor(async () => {
    const s = await apiState();
    const t = apiTx(s, 'T1');
    return t.holds.length === 1 && t.holds[0] === 'R1';
  }, 6000, '回退后仅持有 R1');
  st = await apiState();
  const t1 = apiTx(st, 'T1');
  check(t1.status === 'active', '回退后 T1 仍在进行中');
  check(t1.holds.join(',') === 'R1', '回退后 T1 只保留设点时的 R1 锁');
  check(t1.changes.length === 1 && t1.changes[0].row_id === 'R1' && t1.changes[0].delta === 10,
    '回退后设点后的 R2 改动被撤销');
  check(apiRow(st, 'R2').lock_owner === null, 'R2 锁已释放');
  check(apiRow(st, 'R1').committed === 100, '公共库存 R1 仍为 100');
  await waitFor(() => card('T1') && !card('T1').querySelector('.private-val') !== null, 5000, '渲染稳定');
  check(card('T1').querySelector('.sp-chip').textContent.includes('A'), '目标保存点 A 保留在卡片上');

  // T2 先设点，再改 R1 排队 -> 等锁卡片可回退并撤销排队请求
  let spForm2 = card('T2').querySelector('form.sp-form');
  spForm2.elements.sp_name.value = 't2-ready';
  fire(spForm2, 'submit');
  await waitFor(() => card('T2').querySelector('.sp-chip'), 6000, 'T2 保存点出现');

  form = card('T2').querySelector('form.modify-form');
  form.elements.row_id.value = 'R1';
  form.elements.delta.value = '3';
  fire(form, 'submit');
  await waitFor(() => card('T2') && card('T2').classList.contains('is-waiting'), 6000, 'T2 等锁');
  check(card('T2').querySelector('.sp-form') === null, '等锁卡片不再显示设置保存点表单');
  check(card('T2').textContent.includes('等锁期间不能新设保存点'), '等锁卡片提示不能新设保存点');
  check(!!card('T2').querySelector('button[data-act="sp-rollback"][data-sp="t2-ready"]'),
    '等锁卡片仍提供更早保存点的回退按钮');
  st = await apiState();
  check(apiTx(st, 'T2').status === 'waiting', '服务端 T2 处于等待状态');

  card('T2').querySelector('button[data-act="sp-rollback"][data-sp="t2-ready"]').click();
  await waitFor(async () => {
    const s = await apiState();
    return apiTx(s, 'T2').status === 'active';
  }, 6000, '等锁回退后 T2 恢复进行中');
  st = await apiState();
  check(apiTx(st, 'T2').pending === null, '等锁回退撤销了 T2 的排队请求');
  check(apiRow(st, 'R1').queue.length === 0, 'R1 队列已清空');
  check(apiRow(st, 'R1').lock_owner === 'T1', '持锁者 T1 的锁不受影响');

  console.log(`\njsdom 保存点 UI 验证完成：${checks} 项检查，失败 ${failures.length} 项`);
  if (failures.length) { console.log('失败：' + failures.join('；')); process.exit(1); }
  console.log('RESULT: UI SAVEPOINT CHECKS PASSED ✅');
  process.exit(0);
}
main().catch((e) => { console.error(e); process.exit(1); });
