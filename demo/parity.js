// Runs the parity cases through the demo page's JavaScript. Usage: node demo/parity.js demo/lignd-demo.html cases.json out.json
const { chromium } = require('playwright');
const fs = require('fs'), path = require('path');
(async () => {
  const [page, casesF, outF] = process.argv.slice(2);
  const cases = JSON.parse(fs.readFileSync(casesF, 'utf8'));
  const b = await chromium.launch(); const p = await b.newPage();
  await p.route(/fonts\.(googleapis|gstatic)/, r => r.abort());
  await p.goto('file://' + path.resolve(page)); await p.waitForFunction(() => typeof classifyMsg === 'function' && S.versions.length > 0);
  const out = await p.evaluate((C) => {
    const iso = s => Date.parse(s);
    const msg = C.messages.map(c => { const tok = apptTok(iso(c.appt)); return classifyMsg({ body: c.body, at: iso(c.sent) }, tok, c.action)[0]; });
    const fact = C.facts.map(c => factStated(c.key, c.value, c.text));
    const cb = C.callbacks.map(c => { const st = iso(c.start), M = 6e4;
      const tasks = c.tasks.map(t => ({ id: t.id, title: t.title, created: st + t.created * M, done: t.done, doneAt: t.doneAt == null ? null : st + t.doneAt * M }));
      const logged = c.calls.map(x => ({ id: x.id, at: st + x.at * M, outcome: x.outcome, taskId: x.taskId || null }));
      const r = assessCallback(tasks, logged, { p: { due: st + c.due * M, sla: 2, recoveryIds: c.byId || [], acceptedCalls: c.accepted || [] }, start: st, at: st + c.read * M, stage: c.stage, linked: true });
      return [r.needsReview ? 'needs_review' : r.state, r.list.map(x => x.s)]; });
    const book = C.bookings.map(c => { const turns = c.turns.map((t, i) => ({ i, role: t[0], text: t[1] }));
      const tools = c.tool ? [{ name: 'book_appointment', arguments: {}, result: { id: 'a1' }, successful: true }] : [];
      const r = extract(turns, tools, iso(c.ref)); return [r.status, r.start ? new Date(r.start).toISOString().slice(0, 16) : null]; });
    const phone = C.phones.map(c => normalizePhone(c));
    return { msg, fact, cb, book, phone };
  }, cases);
  fs.writeFileSync(outF, JSON.stringify(out));
  await b.close();
})();
