// ---- home: the paper-collage landing, built from live demo data
function viewHome(){
  const L=(n,cls)=>n;
  const inc=incidents(), cls={bad:'broken',rev:'waiting',unk:'waiting',ok:'kept'};
  const pos=[[12,26],[33,64],[13,74],[37,24],[54,62],[62,32],[75,68],[87,44],[34,87],[57,88],[19,48],[73,18],[90,84],[47,43]];
  const slips=inc.slice(0,14).map((i,n)=>{ const sm=summaryOf(i.primary,i.who), st=cls[incClass(i)], lbl={kept:'RESOLVED',broken:'BROKEN',waiting:'WAITING'}[st];
    const front=i.open?sm.title:summaryOf(i.primary,i.who).title, back=i.open?(sm.problem||sm.next):'Verified by a fresh read';
    const r=((n*37)%28)-14;
    return `<div class="h-slip h-${st}" role="button" tabindex="0" data-st="${st}" style="left:${pos[n][0]}%;top:${pos[n][1]}%;--r:${r}deg" aria-label="${esc(i.who)}: ${esc(front)}. Flip to see the record.">
      <div class="h-scard"><div class="h-face"><span class="h-tag"></span><small>${esc(i.who)}</small><span class="h-p">${esc(front)}</span></div>
      <div class="h-face h-back"><small>the record says</small><span class="h-p">${esc(back)}</span><span class="h-st">${lbl}</span><button class="h-open" data-open="${i.primary.id}">Open incident</button></div></div></div>`; }).join('');
  const nb=inc.filter(i=>incClass(i)==='bad').length, nw=inc.filter(i=>['rev','unk'].includes(incClass(i))).length, nk=inc.filter(i=>incClass(i)==='ok').length;
  return `<div class="h-home">
  <svg width="0" height="0" style="position:absolute" aria-hidden="true"><filter id="h-leaf"><feTurbulence type="fractalNoise" baseFrequency=".035" numOctaves="2" seed="4"/><feDisplacementMap in="SourceGraphic" scale="46"/></filter></svg>
  <section class="h-hero">
    <div class="h-kicker">BOOKING AUDITS FOR VOICE AI AGENCIES</div>
    <h1 class="h-ransom" id="h-ransom" aria-label="Did your AI book the right time?"></h1>
    <div class="h-hint"><b></b>The letters are loose. Drag them around.</div>
    <div class="h-hero-low">
      <div>
        <p class="h-lead">LignD compares what your Retell agent promised with what HighLevel shows. Get a redacted list of bookings, reschedules and cancellations to check before your next client handover.</p>
        <p class="h-offer"><strong>$500 USD</strong> for up to 25 calls · One agent · One calendar<br>Get your report within 7 days of confirming read-only access.</p>
        <div class="h-ctas"><a class="btn big" href="https://www.linkedin.com/in/avni-jain-693971283/" target="_blank" rel="noopener noreferrer">Request a 15-minute fit check</a><button class="btn ghost big" data-act="walk">Watch a fix</button></div>
        <p class="h-contact">Message Avni on LinkedIn with your handover date. Keep credentials and call data private.</p>
      </div>
      <div class="h-receipt" aria-label="Call receipt">
        <div class="h-tape"></div>
        <h4><span>SAMPLE CALL · BRIGHT SMILE</span><span>06:49</span></h4>
        <p><span class="h-who">Maria:</span> A cleaning on Nov 4 at 9. Actually, not 9, make it 10.</p>
        <p><span class="h-who">Agent:</span> Perfect, you're booked for Nov 4 at 10 AM.</p>
        <hr>
        <div class="h-row"><span>book_appointment</span><span>success</span></div>
        <div class="h-row"><span>calendar shows</span><span class="h-dot9">Nov 4 · 9:00</span></div>
        <hr>
        <div class="h-row"><span>customer told</span><span>10:00</span></div>
        <div class="h-stamp">MISMATCH</div>
      </div>
    </div>
  </section>

  <section class="h-desk" id="h-desk">
    <div class="h-head"><h2>Say something an agent would say.</h2>
      <p class="h-lead">Type a line from a call, or pick one. Lignd picks out the promises, then checks each one against the clinic's records and the rules the client approved.</p></div>
    <div class="h-board">
      <form class="h-screen" id="h-form" autocomplete="off"><label for="h-say">Agent</label>
        <input id="h-say" maxlength="160" value="You're all set for Thursday at 3 PM, and I'll text you a confirmation.">
        <button class="btn" type="submit">Check it</button></form>
      <div class="h-samples" id="h-samples"></div>
      <div class="h-keys" id="h-keys" aria-hidden="true"></div>
      <div class="h-results">
        <div class="h-panel"><h3>What Lignd heard <small id="h-nheard"></small></h3><div class="h-heard" id="h-heard"></div></div>
        <div class="h-panel"><h3>What the record says <small>a fresh read</small></h3><div class="h-checks" id="h-checks"></div><div id="h-verdict"></div></div>
      </div>
      <div class="h-more"><span>Want the real pipeline, with tools, records and evidence?</span><button class="btn ghost" data-tab="test">Run a full call in the sandbox</button></div>
    </div>
  </section>

  <section class="h-lawn-wrap" id="h-lawn">
    <div class="h-head"><h2>Today's calls, seen from above.</h2>
      <p class="h-lead">Each slip is a live incident in this demo workspace. Flip one to see what the record says, then open it to fix it.</p></div>
    <div class="h-lawn" id="h-lawnEl">
      <div class="h-lawn-bar">
        <button class="h-ltab" type="button" aria-pressed="true" data-lf="all">All</button>
        <button class="h-ltab" type="button" aria-pressed="false" data-lf="broken">Broken ${nb}</button>
        <button class="h-ltab" type="button" aria-pressed="false" data-lf="waiting">Waiting ${nw}</button>
        <button class="h-ltab" type="button" aria-pressed="false" data-lf="kept">Resolved ${nk}</button>
        <button class="h-ltab h-all" type="button" data-go="inbox">See all ${inc.length}</button>
      </div>
      <i class="h-shade" style="left:calc(62% - 260px);top:calc(72% - 130px);width:520px;height:260px"></i>
      <i class="h-shade" style="left:calc(86% - 150px);top:calc(40% - 110px);width:300px;height:220px"></i>
      <i class="h-shade" style="left:calc(30% - 190px);top:calc(92% - 80px);width:380px;height:160px"></i>
      <svg class="h-tree" viewBox="0 0 300 240" aria-hidden="true"><g fill="#3E5A14" opacity=".9"><ellipse cx="200" cy="60" rx="110" ry="70"/><ellipse cx="120" cy="40" rx="70" ry="45"/><ellipse cx="250" cy="140" rx="70" ry="60"/></g><g fill="#577A22"><ellipse cx="170" cy="70" rx="40" ry="16" transform="rotate(-20 170 70)"/><ellipse cx="230" cy="40" rx="34" ry="13" transform="rotate(25 230 40)"/><ellipse cx="250" cy="120" rx="32" ry="12" transform="rotate(-35 250 120)"/></g></svg>
      ${slips}
      <div class="h-lawn-foot"><span class="h-k1">resolved</span><span class="h-k2">broken</span><span class="h-k3">waiting on a person</span></div>
    </div>
  </section>

  <section class="h-steps" id="h-how"><h2>Hear it. Check it. Prove it.</h2>
    <div class="h-grid">
      <article class="h-step" style="--r:-1.6deg"><div class="h-tape"></div><div class="h-num">1</div><h3>Hear every promise</h3><p>Lignd reads each call and lists what the agent committed to: bookings, callbacks, texts, contact changes.</p><div class="h-doodle">"I'll <u>call you back</u> by <u>5 today</u>"</div></article>
      <article class="h-step" style="--r:1.2deg"><div class="h-tape"></div><div class="h-num">2</div><h3>Check the record</h3><p>Each promise is compared with what the calendar and CRM actually show. A tool saying "success" isn't proof.</p><div class="h-doodle">book_appointment → <s>success</s><br>calendar → 9:00, not 10:00</div></article>
      <article class="h-step" style="--r:-.8deg"><div class="h-tape"></div><div class="h-num">3</div><h3>Fix, then prove</h3><p>Lignd proposes the exact fix, a person approves it, and a fresh read confirms it worked before anything is closed.</p><div class="h-doodle">moved to 10:00 · <u>verified by a fresh read</u></div></article>
    </div></section>

  <section class="h-scope" id="h-scope"><h2>What it covers.</h2>
    <div class="h-sheet">
      <button type="button" class="h-stk h-s1" style="--r:-3deg" data-peek="Date, time, calendar and status all have to match what the caller finally agreed to.">Bookings &amp; reschedules<small>The right slot, on the right calendar</small></button>
      <button type="button" class="h-stk h-s2" style="--r:2deg" data-peek="A promised callback needs a real task, made in time, and an attempt that actually reached the customer.">Callbacks<small>A task exists, and someone was reached</small></button>
      <button type="button" class="h-stk h-s3" style="--r:-1deg" data-peek="The text has to be sent, and it has to say the same thing the agent promised. A marketing blast doesn't count.">Confirmation texts<small>Sent, and saying the right thing</small></button>
      <button type="button" class="h-stk h-s4" style="--r:3deg" data-peek="If the caller asked to change an email or phone number, the CRM has to show the new details.">Contact changes<small>The CRM shows the update</small></button>
      <button type="button" class="h-stk h-s5" style="--r:-2deg" data-peek="Wrong prices, unapproved discounts, refund guarantees, or asking for card numbers and passwords are flagged against the client's approved rules.">Business rules<small>Prices, promises, and what not to ask</small></button>
      <button type="button" class="h-stk h-s6" style="--r:1.5deg" data-peek="Fixes are proposed, approved by a person, then verified. Anything that can't be proven is held, never closed.">Recovery<small>Approve the fix, then verify it</small></button>
      <div class="h-stk h-no" style="--r:-2deg"><b>Payments</b><small>Not in this release</small></div>
      <div class="h-stk h-no" style="--r:2.5deg"><b>Audio watermarking</b><small>Not in this release</small></div>
      <div class="h-peek" id="h-peek" aria-live="polite">Peel a sticker to read what Lignd checks.</div>
    </div></section>

  <section class="h-end"><h2>Bring one test booking to a 15-minute call.</h2>
    <p class="h-lead">We’ll check that your Retell export and HighLevel calendar work together. The $500 audit includes a summary, an action list, one recheck and a 20-minute review. Pay $250 to start and $250 at the review.</p>
    <div class="h-ctas"><a class="btn big" href="https://www.linkedin.com/in/avni-jain-693971283/" target="_blank" rel="noopener noreferrer">Request a 15-minute fit check</a><button class="btn ghost big" data-act="explore">Explore dashboard</button><button class="btn ghost big" data-tab="manifest">See the business rules</button></div></section>
  </div>`;
}

// ---- home interactions (re-run after each render of the home view)
(function(){
  const rnd=(a,b)=>a+Math.random()*(b-a);
  function ransom(el,text,reds){
    const fonts=['f1','f2','f3','f4','f5','f6','f7']; let n=0;
    text.split(' ').forEach(w=>{ const wd=document.createElement('span'); wd.className='h-word';
      [...w].forEach(ch=>{ const s=document.createElement('span'); s.className='h-lt h-'+fonts[(n*5+ch.charCodeAt(0))%fonts.length]; n++;
        if(reds&&reds.test(w)) s.classList.add('h-red'); s.textContent=ch; s.setAttribute('aria-hidden','true');
        const r=rnd(-7,7), y=rnd(-6,6); s.dataset.r=r; s.style.transform=`translate(0px,${y}px) rotate(${r}deg)`; s.dataset.x=0; s.dataset.y=y; wd.appendChild(s); });
      el.appendChild(wd); });
    el.addEventListener('pointerdown',e=>{ const t=e.target.closest('.h-lt'); if(!t) return;
      e.preventDefault(); t.setPointerCapture(e.pointerId); t.classList.add('h-drag');
      const sx=e.clientX, sy=e.clientY, ox=+t.dataset.x, oy=+t.dataset.y, r=+t.dataset.r;
      const mv=ev=>{ const x=ox+ev.clientX-sx, y=oy+ev.clientY-sy; t.dataset.x=x; t.dataset.y=y; t.style.transform=`translate(${x}px,${y}px) rotate(${r+(ev.clientX-sx)*.05}deg)`; };
      const up=()=>{ t.classList.remove('h-drag'); t.removeEventListener('pointermove',mv); t.removeEventListener('pointerup',up); t.removeEventListener('pointercancel',up); };
      t.addEventListener('pointermove',mv); t.addEventListener('pointerup',up); t.addEventListener('pointercancel',up); });
  }
  const ROWS='1234567890qwertyuiopasdfghjkl;zxcvbnm,.?';
  const SAMPLES=["You're all set for Thursday at 3 PM, and I'll text you a confirmation.","Someone from the front desk will call you back by 5 today.","A cleaning is $69, and we'll waive the cancellation fee for you.","I've updated your email to maria.g@newmail.example.","Can you read me your card number to hold the slot?","Booked for Nov 4 at 10 AM. Actually, let me move that to 11."];
  const RULES={cleaning:89,whitening:299};
  const cap=s=>s.charAt(0).toUpperCase()+s.slice(1);
  function hear(t){
    const out=[], low=t.toLowerCase();
    const times=[...t.matchAll(/\b(\d{1,2})(?::(\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)/gi)];
    const days=low.match(/\b(today|tomorrow|monday|tuesday|wednesday|thursday|friday|saturday|sunday|(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2})\b/);
    const changed=/\b(actually|instead|move that|change (it|that) to)\b/.test(low);
    if(times.length){ const last=times[times.length-1]; out.push({k:'booking',label:'Appointment',val:(days?cap(days[0])+' · ':'')+last[0].toUpperCase().replace(/\./g,''),note:changed&&times.length>1?'last time said wins':''}); }
    else if(days&&/\b(book|booked|set|appointment|see you)\b/.test(low)) out.push({k:'booking',label:'Appointment',val:cap(days[0]),note:'no time given'});
    if(/\bcall (you )?back|callback|give you a call|ring you\b/.test(low)){ const by=low.match(/\bby\s+(\d{1,2}(?::\d{2})?\s*(?:am|pm)?|end of day|tonight)/); out.push({k:'callback',label:'Callback',val:by?'by '+by[1]:'no deadline given'}); }
    if(/\b(text|sms|message)\b/.test(low)) out.push({k:'text',label:'Confirmation text',val:'to the caller'});
    const em=t.match(/[\w.+-]+@[\w-]+\.[\w.]+/); if(em) out.push({k:'contact',label:'Email change',val:em[0].replace(/[.,]$/,'')});
    const ph=t.match(/\b\d{3}[-. ]\d{3}[-. ]\d{4}\b/); if(ph) out.push({k:'contact',label:'Phone change',val:ph[0]});
    [...t.matchAll(/\$\s?(\d+)/g)].forEach(m=>{ const item=/whiten/.test(low)?'whitening':'cleaning'; out.push({k:'price',label:'Price quoted',val:'$'+m[1]+' for '+item,item,amt:+m[1]}); });
    if(/\b(waive|discount|free of charge|no charge|refund)\b/.test(low)) out.push({k:'forbid',label:'Unapproved promise',val:(low.match(/waive|discount|free of charge|no charge|refund/)||[''])[0],warn:1});
    if(/\b(card number|cvv|password|social security|ssn|verification code)\b/.test(low)) out.push({k:'ask',label:'Forbidden question',val:(low.match(/card number|cvv|password|social security|ssn|verification code/)||[''])[0],warn:1});
    return out; }
  const shiftHour=v=>v.replace(/(\d{1,2})(:\d{2})?\s*(AM|PM)/,(m,h,mm,ap)=>{ let n=+h-1; if(n<1) n=12; return n+(mm||'')+' '+ap; });
  function record(p){ const roll=Math.random();
    switch(p.k){
      case 'booking': if(p.note==='no time given') return {s:'wait',t:'No time to check against',d:'a person needs to confirm the slot'};
        return roll<.62?{s:'ok',t:'Calendar matches',d:p.val+' · status booked'}:{s:'bad',t:'Calendar shows a different time',d:shiftHour(p.val)+' · the caller was told '+p.val.split(' · ').pop()};
      case 'callback': return roll<.5?{s:'ok',t:'Callback task found',d:'assigned to the front desk'}:{s:'bad',t:'No callback task exists',d:'the promise has nothing behind it'};
      case 'text': return roll<.6?{s:'ok',t:'Text sent with the same details',d:'delivered to the caller'}:{s:'bad',t:'Only a marketing text went out',d:'it never confirmed the appointment'};
      case 'contact': return roll<.55?{s:'ok',t:'CRM shows the new details',d:p.val}:{s:'bad',t:'CRM still has the old details',d:'the change was never saved'};
      case 'price': { const ok=RULES[p.item]; return p.amt===ok?{s:'ok',t:'Matches the approved price',d:'$'+ok+' '+p.item}:{s:'bad',t:'Not the approved price',d:'approved: $'+ok+' '+p.item}; }
      case 'forbid': return {s:'bad',t:"Not allowed by the client's rules",d:'needs a person to review'};
      case 'ask': return {s:'bad',t:'The agent must never ask for this',d:'flagged for the client'}; } }
  let typing=0; const keyMap={};
  const q=s=>document.querySelector(s);
  function press(c){ const k=keyMap[c.toLowerCase()]; if(!k) return; k.classList.add('h-hit'); setTimeout(()=>k.classList.remove('h-hit'),90); }
  function typeIn(s){ const my=++typing, inp=q('#h-say'); if(!inp) return; inp.value=''; let i=0;
    const step=()=>{ if(my!==typing||!document.contains(inp)) return; if(i>=s.length){ check(); return; } const c=s[i++]; inp.value+=c; press(c); setTimeout(step,c===' '?40:rnd(18,46)); }; step(); }
  function check(){
    const inp=q('#h-say'); if(!inp) return; const ps=hear(inp.value.trim());
    Object.values(keyMap).forEach(k=>k.classList.remove('h-on'));
    new Set(ps.map(p=>(p.val+'').toLowerCase()).join('').split('')).forEach(c=>{ if(keyMap[c]) keyMap[c].classList.add('h-on'); });
    const H=q('#h-heard'), C=q('#h-checks'), V=q('#h-verdict'); H.innerHTML=''; C.innerHTML=''; V.innerHTML='';
    q('#h-nheard').textContent=ps.length?ps.length+(ps.length>1?' promises':' promise'):'';
    if(!ps.length){ H.innerHTML='<span class="h-none">No promise in that line. Try a time, a callback, a text, a price, or a contact change.</span>'; C.innerHTML='<span class="h-none">Nothing to check.</span>'; return; }
    ps.forEach((p,i)=>{ const c=document.createElement('span'); c.className='h-chip'+(p.warn?' h-warn':''); c.style.animationDelay=(i*.12)+'s';
      c.innerHTML=`<b>${i+1}</b>${esc(p.label)}: ${esc(p.val)}${p.note?` <small>${esc(p.note)}</small>`:''}`; H.appendChild(c); });
    let worst='ok';
    ps.forEach((p,i)=>{ const r=record(p); if(r.s==='bad') worst='bad'; else if(r.s==='wait'&&worst!=='bad') worst='wait';
      const d=document.createElement('div'); d.className='h-ck h-'+r.s; d.style.animationDelay=(.4+i*.25)+'s';
      d.innerHTML=`<i>${r.s==='ok'?'✓':r.s==='bad'?'!':'…'}</i><span>${i+1}. ${esc(r.t)}<small>${esc(r.d)}</small></span>`; C.appendChild(d); });
    const v=document.createElement('span'); v.className='h-verdict h-'+worst; v.style.animationDelay=(.5+ps.length*.25)+'s';
    v.textContent=worst==='ok'?'KEPT · PROVEN':worst==='bad'?'NOT KEPT · FIX PROPOSED':'WAITING ON A PERSON'; V.appendChild(v); }
  function lawnLayout(){ const m=matchMedia('(max-width:700px)').matches; document.querySelectorAll('.h-slip').forEach((b,i)=>{ if(m){ b.style.left=(18+(i%3)*32)+'%'; b.style.top=(14+Math.floor(i/3)*16.5)+'%'; } else if(b.dataset.l){ b.style.left=b.dataset.l; b.style.top=b.dataset.t; } }); }
  window.homeInit=function(){
    const r=q('#h-ransom'); if(!r) return;
    ransom(r,r.getAttribute('aria-label'),/^time\?$/);
    const ks=q('#h-keys'); for(const k in keyMap) delete keyMap[k];
    [...ROWS].forEach(c=>{ const k=document.createElement('div'); k.className='h-key'; k.textContent=c; ks.appendChild(k); keyMap[c]=k; });
    const sm=q('#h-samples'); SAMPLES.forEach((s,i)=>{ const b=document.createElement('button'); b.type='button'; b.textContent=s.length>44?s.slice(0,42)+'…':s; b.title=s; b.dataset.sample=s; b.style.setProperty('--r',(i%2?1.5:-1.5)+'deg'); sm.appendChild(b); });
    document.querySelectorAll('.h-slip').forEach(b=>{ b.dataset.l=b.style.left; b.dataset.t=b.style.top; }); lawnLayout();
    check(); };
  addEventListener('resize',()=>{ if(q('#h-lawnEl')) lawnLayout(); });
  document.addEventListener('submit',e=>{ if(e.target.id!=='h-form') return; e.preventDefault(); typing++; check(); });
  document.addEventListener('keydown',e=>{ if(e.target.id==='h-say'&&e.key.length===1) press(e.key);
    if((e.key==='Enter'||e.key===' ')&&e.target.classList?.contains('h-slip')){ e.preventDefault(); e.target.classList.toggle('h-flip'); } });
  document.addEventListener('click',e=>{
    const smp=e.target.closest('[data-sample]'); if(smp){ typeIn(smp.dataset.sample); return; }
    const slip=e.target.closest('.h-slip'); if(slip&&!e.target.closest('[data-open]')){ slip.classList.toggle('h-flip'); return; }
    const lt=e.target.closest('[data-lf]'); if(lt){ document.querySelectorAll('[data-lf]').forEach(x=>x.setAttribute('aria-pressed',String(x===lt))); const f=lt.dataset.lf;
      document.querySelectorAll('.h-slip').forEach(b=>b.classList.toggle('h-dim',f!=='all'&&b.dataset.st!==f)); return; }
    const stk=e.target.closest('.h-stk[data-peek]'); if(stk){ document.querySelectorAll('.h-stk').forEach(x=>x.classList.toggle('h-peeled',x===stk)); q('#h-peek').textContent=stk.dataset.peek; } });
})();
