// Click every visible control on every screen, each from a fresh page load, and check what happened.
const { chromium } = require('playwright'); const fs = require('fs');
const FILE = 'file:///home/claude/lignd/demo/lignd-demo.html', INV = fs.readFileSync(__dirname + '/inv.inc.js', 'utf8');
const W = +(process.argv[2] || 1360), H = +(process.argv[3] || 900), WORKERS = +(process.argv[4] || 6);
const SEL = '#app button, #app summary, #app input[type=checkbox], #app input[type=radio], #app select, header button, #dopt-menu button, #tour button, .sheet button';
// screens: [name, setup code run in the page]
const screens = [['home', "go('home')"], ['home + menu', "go('home'); $('[data-dopt]').click()"], ['home + about', "go('home'); S.about=true; renderOverlay()"],
  ['incidents', "go('inbox')"], ['incidents completed', "S.inboxTab='done'; go('inbox')"], ['incidents filtered', "S.problem='semantic'; go('inbox')"],
  ['recovery', "go('recovery')"], ['recovery all open', "S.recOpen={}; refreshRecovery(); S.recovery.forEach(r=>S.recOpen[r.id]=true); S.moreOpen={}; S.recovery.forEach(r=>S.moreOpen[r.id]=true); go('recovery')"],
  ['report', "go('report')"], ['rules', "S.rulesMode='current'; go('manifest')"], ['rules edit', "S.rulesMode='edit'; go('manifest')"],
  ['rules review', "const b=currentVersion().body; S.draft={...b,handoff:{...b.handoff},agentVer:b.agent.approved_agent_version,never_promise:[...b.never_promise,'price']}; S.rulesMode='review'; go('manifest')"],
  ['try', "go('test')"], ['try custom', "S.customOpen=true; go('test')"], ['try after run', "runScenario('duplicate')"],
  ['tests', "go('trials')"], ['audit', "go('integrity')"], ['audit run', "verifyIntegrity().then(r=>{S.integ=r; go('integrity')})"], ['exceptions', "go('exceptions')"],
  ['walk 1', "startTour('walk',0)"], ['walk 2', "startTour('walk',1)"], ['walk 3', "startTour('walk',2)"], ['walk 4', "startTour('walk',3)"], ['full tour 1', "startTour('full',0)"]];
async function fresh(page, setup) { await page.goto('about:blank'); await page.goto(FILE + '#home'); await page.waitForFunction(() => typeof S !== 'undefined' && S.findings.length > 40 && document.querySelector('#app .hero, #app h1'));
  await page.evaluate(INV); await page.evaluate(setup); await page.waitForTimeout(250); }
const digest = page => page.evaluate(() => { let h = 0; const s = (document.getElementById('app')?.innerHTML || '') + '|' + location.hash + '|' + (document.getElementById('tour')?.hidden ? '' : document.getElementById('tour')?.innerText) + '|' + (document.getElementById('overlay')?.innerHTML || '') + '|' + (document.getElementById('demo-pop')?.hidden) + '|' + (document.getElementById('dopt-menu')?.hidden) + '|' + JSON.stringify([S.view, S.detail, S.recovery.map(r => r.state + r.choice), S.findings.map(f => f.state + (f.case?.status || '')), S.versions.length, S.trials.length, S.exceptions.map(x => x.state), S.draft ? 1 : 0, S.rulesMode, S.problem, S.inboxTab]);
  for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) | 0; return h; });
(async () => {
  const b = await chromium.launch();
  const ctx = await b.newContext({ viewport: { width: W, height: H } }); await ctx.route(/fonts\.(googleapis|gstatic)/, r => r.abort());
  // screens include every incident, closed and fully expanded
  const p0 = await ctx.newPage(); await fresh(p0, "go('home')");
  const ids = await p0.evaluate(() => S.findings.filter(f => !S.calls.find(c => c.id === f.callId).trial).map(f => f.id));
  for (const id of ids) { screens.push([`incident ${id}`, `go('inbox',${id})`]); screens.push([`incident ${id} expanded`, `const rp=S.recovery.find(r=>r.fid===${id}); S.fixOpen={}; if(rp){ S.fixOpen[rp.id]=true; (S.moreOpen??={})[rp.id]=true; } S.inspected={[${id}]:true}; S.byhand={[${id}]:true}; go('inbox',${id})`]); }
  // enumerate controls
  const tasks = []; const preProblems = [];
  for (const [name, setup] of screens) { await fresh(p0, setup);
    const list = await p0.evaluate(sel => [...document.querySelectorAll(sel)].map((el, i) => ({ i, vis: !!(el.offsetParent || el.getClientRects().length) && !el.disabled && !el.closest('[hidden]') && !(el.closest('details:not([open])') && !el.matches('details > summary')) && !(document.querySelector('.overlay') && !el.closest('.sheet')), label: (el.tagName === 'SELECT' ? 'select#' + el.id : el.tagName === 'INPUT' ? el.type + ':' + (el.dataset.draft || el.dataset.extra || el.dataset.pick || el.dataset.simq || el.name) + '=' + el.value : (el.dataset.act ? '[' + el.dataset.act + '] ' : el.dataset.tourAct ? '[tour:' + el.dataset.tourAct + '] ' : '') + el.textContent.trim().replace(/\s+/g, ' ').slice(0, 40)) })), SEL);
    const pp = await p0.evaluate(() => __inv()); if (pp.length) preProblems.push([name, pp]);
    for (const c of list.filter(c => c.vis)) tasks.push({ name, setup, ...c }); }
  console.log(`${screens.length} screens, ${tasks.length} controls to click`);
  if (preProblems.length) { console.log('PROBLEMS ON LOAD:'); for (const [n, p] of preProblems) console.log('  ', n, '→', p.join(' | ')); }
  const results = []; let next = 0;
  async function worker() { const page = await ctx.newPage(); const errs = []; page.on('pageerror', e => errs.push(String(e).slice(0, 200))); page.on('console', m => { if (m.type() === 'error' && !/ERR_FAILED|fonts/.test(m.text())) errs.push(m.text().slice(0, 200)); });
    page.on('dialog', d => { errs.push('dialog: ' + d.message()); d.dismiss(); });
    while (next < tasks.length) { const t = tasks[next++]; errs.length = 0;
      try { await fresh(page, t.setup); const before = await digest(page);
        const h = await page.evaluateHandle(([sel, i]) => document.querySelectorAll(sel)[i], [SEL, t.i]); const el = h.asElement();
        if (!el) { results.push({ ...t, out: 'GONE' }); continue; }
        const tag = await el.evaluate(e => e.tagName + (e.type ? ':' + e.type : ''));
        if (tag.startsWith('SELECT')) { const n = await el.evaluate(e => e.options.length); const cur = await el.evaluate(e => e.selectedIndex); await el.selectOption({ index: (cur + 1) % n }); }
        else await el.click({ timeout: 4000 });
        const slow = /rec-run|rec-reverify|verifyfix|trial|verify|walk|replay|reset|scen/.test(t.label) || /Run scenario|Run again|Run checks|Run trial/.test(t.label);
        await page.waitForTimeout(slow ? 2800 : 350);
        await page.waitForFunction(() => !S.recovery.some(r => r.state === 'approved'), null, { timeout: 8000 }).catch(() => errs.push('stuck in Checking'));
        if (!(await page.evaluate(() => typeof window.__inv === 'function'))) await page.evaluate(INV);
        const after = await digest(page), inv = await page.evaluate(() => __inv()), toast = await page.evaluate(() => document.getElementById('toast')?.classList.contains('on') ? document.getElementById('toast').textContent : '');
        results.push({ ...t, changed: before !== after, inv, errs: [...errs], toast });
      } catch (e) { results.push({ ...t, out: 'CLICK FAILED: ' + String(e.message).split('\n')[0].slice(0, 160), errs: [...errs] }); } } }
  await Promise.all(Array.from({ length: WORKERS }, worker));
  const bad = results.filter(r => r.out || r.errs?.length || r.inv?.length), still = results.filter(r => !r.out && r.changed === false);
  console.log(`\nclicked ${results.length}: ${results.length - bad.length} clean, ${bad.length} with problems, ${still.length} with no visible effect`);
  const key = r => (r.name.replace(/incident \d+/, 'incident #') + ' :: ' + r.label);
  const group = (arr, f) => { const m = new Map(); for (const r of arr) { const k = f(r); if (!m.has(k)) m.set(k, []); m.get(k).push(r); } return m; };
  if (bad.length) { console.log('\nPROBLEMS'); for (const [k, rs] of group(bad, r => (r.out || '') + (r.errs || []).join(';') + (r.inv || []).join(';'))) console.log(`  ${rs.length}× ${k}\n      e.g. ${rs.slice(0, 3).map(r => r.name + ' :: ' + r.label).join('  |  ')}`); }
  if (still.length) { console.log('\nNO VISIBLE EFFECT'); for (const [k, rs] of group(still, r => r.label.replace(/\d+/g, '#'))) console.log(`  ${rs.length}× ${k}   (${[...new Set(rs.map(r => r.name.replace(/\d+/, '#')))].slice(0, 3).join(', ')})`); }
  fs.writeFileSync(__dirname + `/fuzz-${W}.json`, JSON.stringify(results, null, 1));
  await b.close(); })();
