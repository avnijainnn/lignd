// In-page invariants: run after every action. Returns a list of problems (empty = fine).
window.__inv = () => {
  const P = [];
  const app = document.getElementById('app'); const txt = app ? app.innerText : '';
  for (const bad of ['undefined', 'NaN', '[object', 'null ·', ' null ', 'Not run']) if (txt.includes(bad)) P.push(`text contains "${bad}": …${txt.slice(Math.max(0, txt.indexOf(bad) - 50), txt.indexOf(bad) + 30).replace(/\s+/g, ' ')}…`);
  const tt = document.getElementById('tour'); if (tt && !tt.hidden) for (const bad of ['undefined', 'NaN']) if (tt.innerText.includes(bad)) P.push('tour text has ' + bad);
  // status labels come from one set
  const OK = new Set(['Needs review', 'Mismatch confirmed', 'Awaiting approval', 'Checking', 'Notification pending', 'Resolved', 'Verification failed', 'Verified', 'Active', 'Replaced', 'Scheduled', 'Not approved through Lignd', 'Cancel this duplicate', 'Keep this appointment', 'Draft · not active']);
  for (const p of document.querySelectorAll('#app .inc .pill, #app .recrow .pill, #app .sum .pill, #app .fix-h .pill, #app .hv .pill')) if (!OK.has(p.textContent.trim()) && !/^Active · version \d+$/.test(p.textContent.trim())) P.push('unexpected status label: ' + p.textContent.trim());
  try {
    // nav badges agree with the data
    const inc = incidents(), open = inc.filter(i => i.open).length, g = recGroups();
    const nb = document.querySelector('[data-tab="inbox"] .count'), rb = document.querySelector('[data-tab="recovery"] .count');
    if (S.view !== 'home') { if ((nb ? +nb.textContent : 0) !== open) P.push(`Incidents badge ${nb?.textContent} ≠ ${open} open`); if ((rb ? +rb.textContent : 0) !== g.ready.length) P.push(`Recovery badge ${rb?.textContent} ≠ ${g.ready.length} ready`); }
    // a recovery item is in exactly one group, and its label matches its state
    const all = [...g.ready, ...g.retries, ...g.blocked, ...g.attention, ...g.manual, ...g.done, ...g.rejected];
    const ids = all.map(r => r.id); if (new Set(ids).size !== ids.length) P.push('recovery item in two groups');
    for (const r of S.recovery) { if (r.state === 'closed') continue; if (!ids.includes(r.id) && r.state !== 'approved') P.push(`recovery ${r.id} (${r.state}) in no group`);
      const f = S.findings.find(x => x.id === r.fid);
      if (r.state === 'verified' && r.kind !== 'callback_task' && r.kind !== 'retry_read' && f.state !== 'verified') P.push(`${r.id} marked verified but finding is ${f.state}`);
      if (g.done.includes(r) && !['verified', 'skipped'].includes(r.state)) P.push(`${r.id} in Resolved but ${r.state}`); }
    if (S.view === 'recovery') { const secs = [...document.querySelectorAll('.recsec')].map(s => [s.querySelector('h2').firstChild.textContent.trim(), s.querySelectorAll('.recrow').length, +s.querySelector('h2 .faint').textContent]);
      for (const [n, rows, c] of secs) if (rows !== c) P.push(`section ${n}: ${rows} rows but says ${c}`);
      const meta = document.querySelector('.meta')?.textContent || ''; const m = meta.match(/(\d+) awaiting approval/); if ((m ? +m[1] : 0) !== g.ready.length) P.push(`meta says ${m?.[1] || 0} awaiting, groups have ${g.ready.length}`); }
    // incidents: resolved only when nothing is open; rows agree with the list
    for (const i of inc) { if (!i.open && i.act.length) P.push('closed incident with open checks'); }
    if (S.view === 'inbox' && !S.detail) { const rows = document.querySelectorAll('#app .inc').length, tab = S.inboxTab || 'open'; const want = (tab === 'open' ? inc.filter(i => i.open) : inc.filter(i => i.done)).filter(i => !S.problem || i.fs.some(f => PROBLEM[f.type] === S.problem)).length; if (rows !== want) P.push(`inbox shows ${rows} rows, expected ${want}`); }
    // detail page: status pill agrees with findingStatus; resolution steps never green "outstanding"
    if (S.view === 'inbox' && S.detail) { const f = S.findings.find(x => x.id === S.detail); const sp = document.querySelector('.sum .pill')?.textContent; if (sp && sp !== ST_LABEL[findingStatus(f)]) P.push(`detail status ${sp} ≠ ${ST_LABEL[findingStatus(f)]}`);
      for (const li of document.querySelectorAll('.res li.done')) if (/outstanding/i.test(li.textContent)) P.push('green "outstanding" step');
      if (document.querySelector('.sum dt')?.textContent === 'Verification result' && incidentOf(f).open && !['verified','resolved','dismissed','waived'].includes(f.state) && f.case?.status !== 'closed') P.push('Verification result shown on an open problem'); }
    // versions: exactly one active
    if (S.view === 'manifest' && (S.rulesMode || 'current') === 'current') { const act = [...document.querySelectorAll('.hv .pill')].filter(p => p.textContent === 'Active').length; if (act !== 1) P.push(`${act} versions marked Active`); }
  } catch (e) { P.push('invariant check threw: ' + e.message); }
  // nothing wider than the screen
  if (document.documentElement.scrollWidth > innerWidth + 1) P.push('page scrolls sideways');
  return P;
};
