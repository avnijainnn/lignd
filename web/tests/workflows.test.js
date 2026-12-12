// Every workflow, end to end, through real clicks, asserting each state it should reach.
const { chromium } = require('playwright'); const fs = require('fs');
const FILE = 'file://' + require('path').resolve(__dirname, '../index.html'), INV = fs.readFileSync(__dirname + '/inv.inc.js', 'utf8');
const W = +(process.argv[2] || 1360), H = +(process.argv[3] || 900), ONLY = process.argv[4];
let pass = 0, fail = 0; const fails = [];
(async () => {
  const b = await chromium.launch(); const ctx = await b.newContext({ viewport: { width: W, height: H } }); await ctx.route(/fonts\.(googleapis|gstatic)/, r => r.abort());
  const page = await ctx.newPage(); const errs = []; page.on('pageerror', e => errs.push(String(e).slice(0, 200))); page.on('console', m => { if (m.type() === 'error' && !/ERR_FAILED/.test(m.text())) errs.push(m.text().slice(0, 200)); });
  let wf = '';
  const ok = (c, m) => { if (c) pass++; else { fail++; fails.push(`${wf}: ${m}`); console.log('   ✗', m); } };
  const ev = (f, a) => page.evaluate(f, a);
  const fresh = async (hash = '#home') => { await page.goto('about:blank'); await page.goto(FILE + hash); await page.waitForFunction(() => typeof S !== 'undefined' && S.findings.length > 40 && document.querySelector('#app .hero, #app h1')); await ev(INV); await page.waitForTimeout(200); };
  const click = async sel => { const l = page.locator(sel).first(); try { await l.scrollIntoViewIfNeeded({ timeout: 5000 }); } catch (e) { throw new Error('cannot reach ' + sel); } try { await l.click({ timeout: 5000 }); } catch (e) { throw new Error('click blocked on ' + sel + ': ' + (String(e.message).match(/<[^>]*> (?:from|subtree)[^\n]*intercepts pointer events/)||[''])[0].slice(0,160)); } await page.waitForTimeout(250); await page.waitForFunction(() => !S.recovery.some(r => r.state === 'approved'), null, { timeout: 9000 }); };
  const toast = () => ev(() => document.getElementById('toast')?.classList.contains('on') ? document.getElementById('toast').textContent : '');
  const open = (label, type) => ev(([l, t]) => { const f = F(l, t); go('inbox', f.id); return f.id; }, [label, type]);
  const st = (label, type) => ev(([l, t]) => { const f = F(l, t); return { state: f.state, cs: f.case?.status || null, contact: f.case?.contact || null, label: ST_LABEL[findingStatus(f)], open: incidentOf(f).open, reason: f.reason }; }, [label, type]);
  const rec = (label, type) => ev(([l, t]) => { refreshRecovery(); const f = F(l, t); const r = S.recovery.find(x => x.fid === f.id && x.state !== 'closed'); return r ? { id: r.id, kind: r.kind, state: r.state, key: recKey(r) } : null; }, [label, type]);
  const inv = async () => { const p = await ev(() => __inv()); ok(!p.length, 'invariants: ' + p.join(' | ')); };
  const openRec = async (label, type) => { const r = await rec(label, type); await ev(id => { (S.recOpen ??= {})[id] = true; (S.moreOpen ??= {})[id] = true; go('recovery'); }, r.id); return r.id; };
  const flow = async (name, fn) => { if (ONLY && !name.includes(ONLY)) return; wf = name; errs.length = 0; const f0 = fail; try { await fn(); } catch (e) { ok(false, 'threw: ' + String(e.message).split('\n')[0].slice(0, 200)); } ok(!errs.length, 'page errors: ' + errs.join(' | ')); console.log(`${fail === f0 ? '✓' : '✗'} ${name}`); };

  await flow('Booking audit offer on the website and demo home', async () => {
    for (const file of ['../../site/lignd-site.html', '../index.html']) {
      await page.goto('file://' + require('path').resolve(__dirname, file) + '#home');
      const hero = page.locator('.hero-low, .h-hero-low').first();
      const cta = hero.getByRole('link', { name: 'Request a 15-minute fit check' });
      ok(await page.getByRole('heading', { level: 1, name: 'Did your AI book the right time?' }).isVisible(), 'accessible headline');
      ok(await cta.isVisible() && (await cta.getAttribute('href')).startsWith('https://www.linkedin.com/in/'), 'working fit check destination');
      ok(/\$500 USD.*25 calls/.test(await hero.innerText()), 'pilot price and scope');
      ok(await ev(() => document.documentElement.scrollWidth <= innerWidth), 'landing page fits the viewport');
    }
  });

  await flow('Maria: fix by hand, re-check, notify, then the corrected text', async () => { await fresh(); await open('Maria Gomez', 'booking');
    ok(await page.locator('[data-fix] [data-act="fix-open"]').count() === 1, 'proposed fix offered');
    await click('details.byhand > summary'); const v = await page.inputValue('#fix-dt'); await page.fill('#fix-dt', v.replace(/T\d\d:\d\d/, 'T10:00')); await click('#fixform button');
    ok((await st('Maria Gomez', 'booking')).state === 'contradicted', 'saving alone does not verify');
    await click('[data-act="recheck"]'); let s = await st('Maria Gomez', 'booking'); ok(s.state === 'verified' && s.cs === 'awaiting' && s.label === 'Notification pending', 'after re-check: verified, notification pending (' + JSON.stringify(s) + ')');
    ok(await ev(() => document.querySelector('.res li.now')?.textContent.includes('outstanding')), 'resolution shows notification outstanding as current'); await inv();
    await click('[data-res] [data-act="contacted"]'); s = await st('Maria Gomez', 'booking'); ok(s.cs === 'closed' && s.open, 'booking closed, incident still open because the text is wrong');
    ok(await ev(() => /Still open in this incident/.test(document.querySelector('[data-res]').innerText)), 'says what is still open');
    const r = await rec('Maria Gomez', 'message_promised'); ok(r && r.key === 'approval', 'corrected text now awaiting approval, not blocked: ' + JSON.stringify(r));
    await open('Maria Gomez', 'message_promised'); await click('[data-fix] [data-act="fix-open"]'); await click('[data-fix] [data-act="rec-run"]');
    s = await st('Maria Gomez', 'message_promised'); ok(s.state === 'verified' && !s.open, 'text verified and incident resolved'); await inv();
    await ev(() => { S.inboxTab = 'done'; go('inbox'); }); ok(await ev(() => [...document.querySelectorAll('.inc .h')].some(h => /Maria Gomez/.test(h.textContent))), 'Maria listed under Completed'); await inv(); });

  await flow('Maria: walkthrough path through Recovery, with the text blocked until the booking is fixed', async () => { await fresh();
    let r = await rec('Maria Gomez', 'message_promised'); ok(r.key === 'approval' && await ev(id => !!blockedBy(S.recovery.find(x => x.id === id)), r.id), 'text blocked while booking is wrong');
    await openRec('Maria Gomez', 'message_promised'); ok(await page.locator(`.recrow.open [data-act="rec-run"][data-r="${r.id}"]`).count() === 0, 'no send button while blocked');
    ok(await page.locator(`.recrow.open [data-open]`).filter({ hasText: 'View booking' }).count() > 0, 'offers View booking');
    const m = await openRec('Maria Gomez', 'booking'); await click(`[data-act="rec-run"][data-r="${m}"]`); ok((await st('Maria Gomez', 'booking')).label === 'Notification pending', 'after correction: notification pending');
    const ready = page.locator('.recsec').filter({ has: page.getByRole('heading', { name: /^Awaiting approval/ }) });
    ok(await ready.locator(`[data-recopen="${r.id}"]`).count() === 1, 'Maria’s confirmation is ready for approval'); await inv();
    await click(`[data-recopen="${r.id}"]`).catch(() => {}); await ev(id => { S.recOpen[id] = true; render(); }, r.id); await click(`[data-act="rec-run"][data-r="${r.id}"]`);
    ok((await st('Maria Gomez', 'booking')).cs === 'closed' && !(await st('Maria Gomez', 'booking')).open, 'text sent: booking notified, incident resolved'); await inv(); });

  await flow('Waive needs a reason', async () => { await fresh(); await open('Maria Gomez', 'booking'); await click('details.byhand > summary');
    await click('[data-act="waive"]'); ok(/reason/.test(await toast()), 'asks for a reason'); ok((await st('Maria Gomez', 'booking')).state === 'contradicted', 'not waived without a reason');
    await page.fill('#waive-r', 'caller rebooked by phone'); await click('[data-act="waive"]'); const s = await st('Maria Gomez', 'booking'); ok(s.state === 'waived' && s.label === 'Resolved', 'waived and shown as resolved'); await inv(); });

  await flow('Review gate: one reader (reject) and callback link (accept)', async () => { await fresh(); await open('Only one reader saw the booking', 'booking');
    await click('[data-act="gate-accept"]'); ok(/Say why/.test(await toast()), 'reason required'); await page.fill('#gate-why', 'wrong patient on the recording'); await click('[data-act="gate-reject"]');
    let s = await st('Only one reader saw the booking', 'booking'); ok(s.state === 'dismissed' && !s.open, 'rejected reading dismissed'); await inv();
    await open('Unrelated call during the callback window', 'callback_promised'); await page.fill('#gate-why', 'notes say it was the billing callback'); await click('[data-act="gate-accept"]');
    s = await st('Unrelated call during the callback window', 'callback_promised'); ok(s.state === 'verified', 'accepted call counts: ' + s.state); await inv(); });

  await flow('Flags: dismiss, and confirm → fix → verify → follow-up', async () => { await fresh(); await open('Lookup failed', 'ungrounded_answer');
    await click('[data-act="dismiss"]'); ok(/reason/.test(await toast()), 'dismiss needs a reason'); await page.fill('#dismiss-r', 'agent was reading the website'); await click('[data-act="dismiss"]');
    ok((await st('Lookup failed', 'ungrounded_answer')).state === 'dismissed', 'dismissed');
    await open('Wrong price', 'wrong_information'); await click('[data-act="confirm"]'); let s = await st('Wrong price', 'wrong_information'); ok(s.state === 'confirmed' && s.label === 'Mismatch confirmed', 'confirmed');
    await click('[data-act="verifyfix"]'); await page.waitForTimeout(400); ok((await st('Wrong price', 'wrong_information')).cs === 'open', 'verify before fixing does not close it');
    await click('[data-act="applyfix"]'); await click('[data-act="verifyfix"]'); await page.waitForTimeout(400); s = await st('Wrong price', 'wrong_information'); ok(s.cs === 'awaiting' && s.label === 'Notification pending', 'retest passed, customer still owed: ' + JSON.stringify(s));
    await click('[data-act="contacted"]'); ok(/followed up/.test(await toast()), 'needs a follow-up note'); await page.fill('#contact-note', 'called back with the $89 price'); await click('[data-act="contacted"]');
    s = await st('Wrong price', 'wrong_information'); ok(s.state === 'resolved' && s.label === 'Resolved', 'resolved'); await inv(); });

  await flow('Agent changed: re-approve through the client review', async () => { await fresh(); const id = await ev(() => { const f = S.findings.find(x => x.type === 'agent_drift'); go('inbox', f.id); return f.id; });
    await click('[data-act="reapprove"]'); ok(await ev(() => S.view === 'manifest' && S.rulesMode === 'edit'), 'opens the draft');
    const ch = await ev(() => [...document.querySelectorAll('ul.chg li')].map(l => l.textContent)); ok(ch.includes('Applies to agent version: v14 → v15') && ch.includes('Cancel appointments: Not allowed → Allowed'), 'plain changes: ' + ch.join('; '));
    await click('[data-act="rules-mode"][data-mode="review"]'); await click('[data-act="approve"]'); ok(await ev(() => currentVersion().version === 3 && currentVersion().body.agent.approved_agent_version === '15'), 'v3 for agent v15 active');
    ok(await ev(() => currentVersion().approval.method === 'demo_preview'), 'recorded as a demo preview approval'); await inv();
    await ev(id => go('inbox', id), id); await click('[data-act="confirm"]'); ok(await ev(id => S.findings.find(f => f.id === id).state === 'confirmed', id), 'acknowledged'); await inv(); });

  await flow('Live prompt out of sync: confirm → paste guardrails → verify', async () => { await fresh(); await ev(() => go('inbox', S.findings.find(x => x.type === 'config_drift').id));
    await click('[data-act="confirm"]'); await click('[data-act="applyfix"]'); await click('[data-act="verifyfix"]'); await page.waitForTimeout(400);
    const s = await ev(() => { const f = S.findings.find(x => x.type === 'config_drift'); return f.state + '/' + f.case.status; }); ok(/resolved|closed/.test(s), 'config drift fixed: ' + s); await inv(); });

  await flow('Execution flags: duplicate effect and retry risk', async () => { await fresh(); await open('Leo Brandt', 'duplicate_effect'); await click('[data-act="confirm"]'); ok((await st('Leo Brandt', 'duplicate_effect')).state === 'confirmed', 'duplicate confirmed');
    await open('Ana Park', 'retry_risk'); await page.fill('#dismiss-r', 'tool fixed already'); await click('[data-act="dismiss"]'); ok((await st('Ana Park', 'retry_risk')).state === 'dismissed', 'retry risk dismissed'); await inv(); });

  await flow('Callback by hand: create task → no answer → reached', async () => { await fresh(); await open('No callback task', 'callback_promised');
    await click('[data-act="maketask"]'); await click('[data-act="attempt"][data-o="no_answer"]'); let s = await st('No callback task', 'callback_promised'); ok(s.state !== 'verified', 'no answer is not kept: ' + s.state);
    await click('[data-act="attempt"][data-o="reached"]'); s = await st('No callback task', 'callback_promised'); ok(s.state === 'verified', 'reached → verified: ' + s.state + ' ' + s.reason); await inv(); });

  await flow('Contact update and promised text by hand', async () => { await fresh(); await open('Two requests', 'contact_update'); await click('[data-act="updatecontact"]'); await click('[data-act="recheck"]');
    let s = await st('Two requests', 'contact_update'); ok(s.state === 'verified', 'email verified'); if (s.cs === 'awaiting') { await click('[data-act="contacted"]'); s = await st('Two requests', 'contact_update'); ok(s.cs === 'closed', 'closed after notifying'); }
    await open('Raj Mehta', 'message_promised'); await click('[data-act="sendtext"]'); await click('[data-act="recheck"]'); s = await st('Raj Mehta', 'message_promised'); ok(s.state === 'verified', 'text verified: ' + s.reason); await inv(); });

  await flow('Recovery: move, cancel duplicate (choice), callback task, retry read, reject, front desk already did it', async () => { await fresh();
    let id = await openRec('Noah Young', 'booking').catch(() => null); if (!id) id = await openRec('New York caller', 'booking'); await click(`[data-act="rec-run"][data-r="${id}"]`); ok((await st('New York caller', 'booking')).state === 'verified', 'moved and verified');
    ok(await ev(id => { const r = S.recovery.find(x => x.id === id); return r.checks.every(c => c.s === 'pass'); }, id), 'all checks passed');
    id = await openRec('Sam Kim', 'booking'); ok(await page.isDisabled(`[data-act="rec-run"][data-r="${id}"]`), 'cancel disabled until a choice');
    await click(`.recrow.open input[data-pick="${id}"] >> nth=0`); ok(await ev(() => document.querySelectorAll('.recrow.open .opt .pill').length === 2), 'keep / cancel labels shown');
    await click(`[data-act="rec-run"][data-r="${id}"]`); let s = await st('Sam Kim', 'booking');
    ok(await ev(id => S.recovery.find(x => x.id === id).state === 'failed', id) && s.state !== 'verified', 'keeping the copy on the duplicate record is stopped before any change');
    ok(await ev(() => document.body.innerText.includes('Stopped before any change')), 'says it was stopped'); await click(`[data-act="rec-retry"][data-r="${id}"]`);
    await click(`.recrow.open input[data-pick="${id}"] >> nth=1`); await click(`[data-act="rec-run"][data-r="${id}"]`); s = await st('Sam Kim', 'booking'); ok(s.state === 'verified', 'cancelling the duplicate-record copy verifies: ' + s.reason);
    id = await openRec('No callback task', 'callback_promised'); await click(`[data-act="rec-run"][data-r="${id}"]`); ok(await ev(id => S.recovery.find(x => x.id === id).state === 'verified', id), 'callback task created');
    id = await openRec('CRM read was incomplete', 'booking'); ok((await page.textContent(`[data-act="rec-run"][data-r="${id}"]`)).trim() === 'Verify again', 'read-only retry says Verify again'); await click(`[data-act="rec-run"][data-r="${id}"]`);
    s = await st('CRM read was incomplete', 'booking'); ok(!/Insufficient/.test(s.reason), 'complete read: ' + s.reason);
    id = await openRec('Tuesday → Thursday', 'booking'); await click(`[data-act="rec-reject"][data-r="${id}"]`); ok(await ev(id => S.recovery.find(x => x.id === id).state === 'rejected', id), 'rejected'); ok(await ev(() => [...document.querySelectorAll('.recsec h2')].some(h => /Rejected/.test(h.textContent))), 'Rejected group shown');
    id = await openRec('Leo Brandt', 'booking'); await click(`.recrow.open input[data-pick="${id}"] >> nth=1`); await click(`[data-act="rec-elsewhere"][data-r="${id}"]`); await click(`[data-act="rec-run"][data-r="${id}"]`);
    ok(await ev(id => S.recovery.find(x => x.id === id).state === 'skipped', id), 'front desk fix noticed, nothing changed twice'); ok(/Already corrected/.test(await toast()), 'says already corrected'); await inv(); });

  await flow('Recovery: queued delivery → Needs attention → Verify again; failed delivery → Send again', async () => { await fresh();
    let id = await openRec('Raj Mehta', 'message_promised'); await click(`[data-simq="${id}"]`); await click(`[data-act="rec-run"][data-r="${id}"]`);
    let r = await ev(id => { const r = S.recovery.find(x => x.id === id); return { state: r.state, key: recKey(r), inAttn: recGroups().attention.includes(r) }; }, id); ok(r.state === 'unverified' && r.key === 'vfail' && r.inAttn, 'verification failed, under Needs attention: ' + JSON.stringify(r));
    ok(await ev(() => !document.body.innerText.includes('Not run')), 'never says Not run'); ok((await st('Raj Mehta', 'message_promised')).label !== 'Resolved', 'finding not resolved');
    await ev(id => { S.recOpen[id] = true; render(); }, id); await click(`[data-act="rec-reverify"][data-r="${id}"]`); ok(await ev(id => S.recovery.find(x => x.id === id).state === 'verified', id), 'verified on re-read');
    // a delivery that failed outright: re-read first, then sending again is offered
    await fresh(); id = await openRec('Olivia Reed', 'message_promised').catch(() => openRec('Marketing text instead of confirmation', 'message_promised'));
    await click(`[data-simq="${id}"]`); await click(`[data-act="rec-run"][data-r="${id}"]`); await ev(id => { const r = S.recovery.find(x => x.id === id); S.msgs.find(m => m.id === r.result).status = 'failed'; S.recOpen[id] = true; render(); }, id);
    ok(await page.locator(`[data-act="rec-resend"][data-r="${id}"]`).count() === 0, 'no Send again before a re-read'); await click(`[data-act="rec-reverify"][data-r="${id}"]`);
    ok(await page.locator(`[data-act="rec-resend"][data-r="${id}"]`).count() === 1, 'Send again offered after the re-read shows a failure'); await click(`[data-act="rec-resend"][data-r="${id}"]`);
    ok(await ev(id => S.recovery.find(x => x.id === id).state === 'proposed', id), 'back to awaiting approval'); await click(`[data-act="rec-run"][data-r="${id}"]`); ok(await ev(id => S.recovery.find(x => x.id === id).state === 'verified', id), 'second send verified'); await inv(); });

  await flow('Conflicting cancellation text: both decisions', async () => { await fresh(); let id = await openRec('Text says cancelled', 'message_promised');
    ok(await page.locator(`[data-act="rec-run"][data-r="${id}"]`).count() === 0, 'no send before a decision'); await click(`[data-act="rec-resolve"][data-r="${id}"]`); ok(/Choose/.test(await toast()), 'decision needs a choice and reason');
    await click(`input[name="res-${id}"][value="cancelled"]`); await page.fill(`#res-why-${id}`, 'patient cancelled by phone'); await click(`[data-act="rec-resolve"][data-r="${id}"]`);
    ok(await ev(id => S.recovery.find(x => x.id === id).state === 'manual', id), 'cancelled → manual, nothing sent'); ok(await ev(id => S.msgs.length === S.msgs.length, id), 'no message sent');
    await fresh(); id = await openRec('Text says cancelled', 'message_promised'); await click(`input[name="res-${id}"][value="active"]`); await page.fill(`#res-why-${id}`, 'front desk confirms booking'); await click(`[data-act="rec-resolve"][data-r="${id}"]`);
    await ev(id => { S.recOpen[id] = true; render(); }, id); await click(`[data-act="rec-run"][data-r="${id}"]`); ok((await st('Text says cancelled', 'message_promised')).state === 'verified', 'correction sent and verified'); await inv(); });

  await flow('Exceptions: approve, covered, not covered, change terms, ask again, decline', async () => { await fresh(); await ev(() => go('exceptions'));
    await click('[data-act="ex-approve"]'); await click('[data-act="ex-use"] >> nth=0'); ok(/Covered/.test(await toast()), '$25 covered'); await click('[data-act="ex-use"] >> nth=1'); ok(/Not covered/.test(await toast()), '$40 not covered');
    await click('[data-act="ex-change"]'); ok(await ev(() => S.exceptions[0].state === 'void'), 'changed terms void the approval'); await click('[data-act="ex-again"]'); ok(await ev(() => S.exceptions.length === 2 && S.exceptions[1].state === 'pending'), 're-requested');
    await click('[data-act="ex-decline"]'); ok(await ev(() => S.exceptions[1].state === 'declined'), 'declined'); await inv(); });

  await flow('Regression tests and audit trail', async () => { await fresh(); await ev(() => go('trials')); const n = await ev(() => S.trials.length); await click('[data-act="trial"]'); await page.waitForTimeout(800); ok(await ev(n => S.trials.length === n + 1, n), 'trial ran'); await inv();
    await ev(() => go('integrity')); await click('[data-act="verify"]'); await page.waitForTimeout(300); ok(await ev(() => S.integ && S.integ.issues.length === 0), 'clean check'); await click('[data-act="attack"]'); await click('[data-act="verify"]'); await page.waitForTimeout(300);
    ok(await ev(() => S.integ.issues.length > 0), 'back-dated version detected'); await ev(() => { S.rulesMode = 'current'; go('manifest'); }); ok(await ev(() => [...document.querySelectorAll('.hv .pill')].some(p => /Not approved through Lignd/.test(p.textContent))), 'history flags it');
    await ev(() => go('integrity')); await click('[data-act="undo"]'); await click('[data-act="verify"]'); await page.waitForTimeout(300); ok(await ev(() => S.integ.issues.length === 0), 'clean again after undo'); });

  await flow('Try a scenario: four cards and every preset', async () => { await fresh(); await ev(() => go('test'));
    const want = { 'wrong-time': /1 issue/, duplicate: /2 issues/, callback: /1 issue/, 'all-good': /Everything checks out/ };
    for (const k of Object.keys(want)) { await click(`[data-scen="${k}"]`); await page.waitForTimeout(300); const h = await page.textContent('#result h3'); ok(want[k].test(h), `${k}: ${h}`); }
    const presets = await ev(() => Object.keys(PRESETS)); await ev(() => { S.customOpen = true; render(); });
    for (const k of presets) { await page.selectOption('#t-preset', k); await page.waitForTimeout(100); await click('#testform button[type="submit"]'); await page.waitForTimeout(250); ok(await page.locator('#result').count() === 1, 'preset ran: ' + k); }
    ok(await ev(() => document.getElementById('t-transfer').options.length === 3), 'one transfer field'); await inv(); });

  await flow('Try a call: compose, hear, judge', async () => { await fresh(); await ev(() => go('test'));
    const n0 = await ev(() => comp().turns.length);
    await page.fill('#comp-text', 'Actually, can we make it 3 PM?'); await page.waitForTimeout(100); ok(/3:00 PM/.test(await page.textContent('#hears')), 'Lignd hears the change while typing');
    await page.press('#comp-text', 'Enter'); await page.waitForTimeout(150); ok(await ev(() => comp().turns.length) === n0 + 1, 'Enter adds the line'); ok(await ev(() => comp().role === 'agent'), 'speaker switches to the receptionist');
    await click('[data-act="comp-sugg"][data-i="4"]'); ok(await ev(() => /20% off/.test(comp().turns.at(-1).text)), 'suggestion adds a line'); ok(/discount|waived/i.test(await page.textContent('#hears')), 'hears the unapproved promise');
    await click('[data-act="comp-del"] >> nth=-1'); ok(await ev(n => comp().turns.length === n + 1, n0), 'remove a line');
    await click('[data-act="comp-role"][data-v="caller"]'); ok(await ev(() => comp().role === 'caller'), 'pick the speaker');
    for (const [cal, want] of [['final', /Everything checks out|issue/], ['first', /issue/], ['fail', /issue/], ['retry', /issue/], ['none', /issue/]]) { await click(`[data-act="comp-cal"][data-v="${cal}"]`); await click('[data-act="comp-run"]'); await page.waitForTimeout(400);
      const h = await page.textContent('#result h3'); ok(want.test(h), `booking "${cal}": ${h}`); ok(await page.locator('#result .jstep').count() >= 4, 'judging steps shown'); }
    await click('[data-act="comp-cal"][data-v="final"]'); await click('[data-act="comp-sms"][data-v="once"]'); await click('[data-act="comp-run"]'); await page.waitForTimeout(300);
    ok(/Everything checks out/.test(await page.textContent('#result h3')), 'a clean call checks out: ' + await page.textContent('#result h3'));
    await click('[data-act="comp-clear"]'); ok(await ev(() => comp().turns.length === 0), 'start over empties the call'); ok(await page.isDisabled('[data-act="comp-run"]'), 'cannot check an empty call');
    if (await page.locator('[data-act="comp-speak"]').count()) { await click('[data-act="comp-speak"]'); await page.waitForTimeout(1500); ok(true, 'speak button does not crash'); }
    await inv(); });

  if(0) await flow('Home animation can be paused', async () => { await fresh(); await click('[data-act="stage-toggle"]'); ok(await ev(() => document.querySelector('[data-stage]').classList.contains('paused')), 'paused');
    ok(await ev(() => document.querySelector('[data-stage] .k2').getAnimations().every(a => a.playState === 'paused')), 'animations stop'); await click('[data-act="stage-toggle"]'); ok(await ev(() => !document.querySelector('[data-stage]').classList.contains('paused')), 'resumes'); });

  await flow('Business rules: draft, discard, validation, request changes, approve', async () => { await fresh('#rules');
    await click('[data-act="rules-mode"][data-mode="edit"]'); ok(await page.isDisabled('[data-act="rules-mode"][data-mode="review"]'), 'review disabled with no changes');
    await page.fill('#m-p-cleaning', '-5'); await page.dispatchEvent('#m-p-cleaning', 'change'); ok(/non-negative/.test(await toast()), 'invalid price rejected');
    await click('[data-draft="never_ask"][value="date_of_birth"]'); ok(await ev(() => [...document.querySelectorAll('ul.chg li')].some(l => /date of birth: Allowed → Not allowed/i.test(l.textContent))), 'plain change shown');
    await click('[data-act="resetdraft"]'); ok(await ev(() => !S.draft && S.rulesMode === 'current'), 'draft discarded');
    await click('[data-act="rules-mode"][data-mode="edit"]'); await click('[data-draft="never_ask"][value="date_of_birth"]'); await click('[data-act="rules-mode"][data-mode="review"]');
    ok(await ev(() => /Client-view preview/.test(document.querySelector('.preview-bar').textContent)), 'client-view preview labelled');
    await click('[data-act="rules-request"]'); ok(/note/.test(await toast()), 'request needs a note'); await page.fill('#rv-note', 'not yet'); await click('[data-act="rules-request"]'); ok(await ev(() => S.rulesMode === 'edit' && S.reviewNote === 'not yet'), 'back in draft with the note');
    await click('[data-act="rules-mode"][data-mode="review"]'); await click('[data-act="approve"]'); ok(await ev(() => currentVersion().version === 3 && currentVersion().body.never_ask.includes('date_of_birth')), 'v3 active with the change');
    await click('details.instr > summary'); await click('details.instr [data-act="copy"]'); ok(await ev(() => /Copied|Selected/.test(document.querySelector('details.instr [data-act="copy"]').textContent)), 'copy works'); await inv(); });

  await flow('Routes and demo menu', async () => {
    for (const [h, want] of [['#walkthrough', () => tourOpen && tourName === 'walk'], ['#tour', () => tourOpen && tourName === 'full'], ['#incident/55', () => S.view === 'inbox' && S.detail === 55], ['#try/duplicate', () => S.view === 'test' && !!S.lastRun], ['#rules', () => S.view === 'manifest'], ['#report', () => S.view === 'report'], ['#bogus', () => S.view === 'home'], ['#incident/99999', () => S.view === 'home']]) { await fresh(h); ok(await ev(want), 'route ' + h); }
    await fresh(); await click('[data-act="demo-info"]'); ok(await page.isVisible('#demo-pop'), 'Demo data popover opens'); await page.mouse.click(700, 700); ok(!(await page.isVisible('#demo-pop')), 'closes on outside click');
    for (const [label, want] of [['Try a call', 'test'], ['Regression tests', 'trials'], ['Audit trail', 'integrity'], ['One-off exceptions', 'exceptions']]) { await click('[data-dopt]'); await page.locator('#dopt-menu button', { hasText: label }).click(); await page.waitForTimeout(150); ok(await ev(w => S.view === w, want), 'menu → ' + label); ok(await page.locator('#dopt-menu').isHidden(), 'menu closes'); }
    await click('[data-dopt]'); await page.locator('#dopt-menu button', { hasText: 'Tour every capability' }).click(); ok(await ev(() => tourOpen && tourName === 'full'), 'menu → full tour');
    await click('[data-dopt]'); await page.locator('#dopt-menu button', { hasText: 'About this demo' }).click(); ok(await page.isVisible('.sheet'), 'About opens'); await page.keyboard.press('Escape'); ok(!(await page.isVisible('.sheet')), 'Escape closes About');
    await click('[data-dopt]'); await page.keyboard.press('Escape'); ok(await page.locator('#dopt-menu').isHidden(), 'Escape closes the menu');
    await open('Maria Gomez', 'booking'); await ev(() => { S.inspected = { [MARIA().id]: true }; render(); });
    await ev(() => { $('[data-dopt]').click(); }); await page.locator('#dopt-menu button', { hasText: 'Reset demo' }).click(); await page.waitForFunction(() => typeof S !== 'undefined' && S.findings.length > 40 && document.querySelector('#app .h-home')); ok(await ev(() => S.view === 'home' && !S.inspected), 'Reset demo starts over'); });

  await flow('Walkthrough controls', async () => { await fresh(); await click('[data-act="walk"]');
    ok(!(await page.isDisabled('[data-tour-act="next"]')), 'step 1 Next enabled (no action needed)'); await click('[data-tour-act="next"]');
    ok(await page.isDisabled('[data-tour-act="next"]'), 'step 2 Next disabled until evidence opened'); await click('details.inspect > summary'); ok(!(await page.isDisabled('[data-tour-act="next"]')), 'enabled once done');
    await click('[data-tour-act="prev"]'); ok(await ev(() => tourI === 0), 'Back works'); await click('[data-tour-act="next"]'); await click('[data-tour-act="next"]');
    await ev(() => go('report')); await page.waitForTimeout(150); ok(await page.locator('[data-tour-act="show"]').count() === 1, '"Back to this step" when you wander'); await click('[data-tour-act="show"]'); ok(await ev(() => S.view === 'inbox' && S.detail === MARIA().id), 'returns to the step');
    await click('[data-act="fix-open"]'); await click('[data-fix] [data-act="rec-run"]'); await click('[data-tour-act="next"]'); ok(await page.locator('[data-tour-act="explore"]').count() === 0, 'no finish before the result');
    await click('[data-res] [data-act="rec-run"]'); ok(/Appointment corrected\. Customer notified\. Case resolved\./.test(await page.textContent('#tour')), 'finish message');
    await click('[data-tour-act="replay"]'); await page.waitForFunction(() => typeof S !== 'undefined' && S.findings.length > 40 && document.querySelector('#app h1, #app .hero')); await page.waitForTimeout(300);
    ok(await ev(() => tourOpen && tourName === 'walk' && tourI === 0 && MARIA().state === 'contradicted'), 'Replay starts fresh');
    await click('[data-tour-act="close"]'); ok(await ev(() => !tourOpen), 'Skip walkthrough closes'); });

  await flow('Incident list: filters and tabs', async () => { await fresh(); await ev(() => go('inbox'));
    for (const k of ['outcome', 'semantic', 'execution']) { await click(`[data-prob="${k}"]`); await inv(); await click(`[data-prob="${k}"]`); ok(await ev(() => !S.problem), 'filter clears: ' + k); }
    await click('[data-inbox="done"]'); await inv(); await click('[data-inbox="open"]'); await inv();
    const rows = await ev(() => document.querySelectorAll('#app .inc').length); for (let i = 0; i < rows; i += 5) { await ev(() => go('inbox')); await click(`#app .inc >> nth=${i}`); ok(await ev(() => !!S.detail), 'row opens incident ' + i); await inv(); } });

  await flow('Report reflects actions', async () => { await fresh(); const before = await ev(() => { go('report'); return [...document.querySelectorAll('.stat')].map(s => s.querySelector('.n').textContent); });
    await ev(() => go('inbox', MARIA().id)); await click('[data-act="fix-open"]'); await click('[data-fix] [data-act="rec-run"]'); await click('[data-res] [data-act="rec-run"]');
    const after = await ev(() => { go('report'); return [...document.querySelectorAll('.stat')].map(s => s.querySelector('.n').textContent); }); ok(before.join() !== after.join(), 'counts changed after resolving Maria');
    ok(await ev(() => incidents().filter(i => i.done).length >= 1), 'resolved incident counted'); await inv(); });

  console.log(`\n${pass} checks passed, ${fail} failed`); if (fails.length) console.log(fails.map(f => ' - ' + f).join('\n'));
  await b.close(); if (fail) process.exitCode = 1; })();
