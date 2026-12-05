"""Two dashboards on the same data.

    agency_dashboard(db, agency_id)  what an agency owner checks every morning: money at risk, the kept-promise rate
                                     and its trend, the cases queue, how each voice platform is delivering, how much
                                     of each client the gate actually protects, and how the agency compares with
                                     the Lignd network.
    staff_console(db)                what Lignd staff watch across every agency: delivery and worker health, which
                                     agencies are growing or going quiet, precision per check from agency reviews,
                                     and the network figures behind the benchmarks.

Benchmarks are the network's figures, never another agency's: a benchmark is shown only when at least
BENCHMARK_MIN_AGENCIES different agencies contribute, and only medians and quartiles are shown.
"""
from __future__ import annotations

from datetime import timedelta
from statistics import median

from . import config
from .db import Database, iso, now, parse_iso

RECORD = ('booking', 'message_promised', 'callback_promised', 'contact_update')
OPEN_CASE = ('open', 'fixed_awaiting_contact', 'retesting')
VERTICALS = {'dental': 'Dental', 'medical': 'Medical and med spa', 'home_services': 'Home services',
             'legal': 'Legal', 'auto': 'Automotive', 'real_estate': 'Real estate', 'other': 'Other'}
MIN_CLIENT_CHECKS = 10          # a client's kept-rate counts toward a benchmark only with this many record checks


def min_agencies() -> int:
    try:
        return max(2, int(config.env('LIGND_BENCHMARK_MIN_AGENCIES', '5')))
    except ValueError:
        return 5


def _since(days: int) -> str:
    return iso(now() - timedelta(days=days))


def _pct(num: int, den: int):
    return round(100 * num / den, 1) if den else None


def _quartiles(xs: list[float]) -> dict | None:
    if not xs:
        return None
    s = sorted(xs)
    q = lambda p: s[min(len(s) - 1, int(p * (len(s) - 1) + 0.5))]   # noqa: E731
    return {'p25': round(q(0.25), 1), 'median': round(median(s), 1), 'p75': round(q(0.75), 1), 'n': len(s)}


# ------------------------------------------------------------------ shared pieces
def daily_series(db: Database, days: int, *, agency_id: int | None = None) -> list[dict]:
    """Per day: calls checked, record promises kept, broken. Day = the call's own date (UTC)."""
    since = _since(days)
    where, args = ("c.agency_id=? AND ", [agency_id]) if agency_id else ('', [])
    calls = {r['d']: r['n'] for r in db.all(
        f"SELECT SUBSTR(COALESCE(c.started_at, c.received_at), 1, 10) AS d, COUNT(*) AS n FROM calls c "
        f"WHERE {where}c.source<>'trial' AND COALESCE(c.started_at, c.received_at)>=? GROUP BY d", *args, since)}
    outc = {}
    for r in db.all(f"""SELECT SUBSTR(COALESCE(c.started_at, c.received_at), 1, 10) AS d, f.state, COUNT(*) AS n
                        FROM findings f JOIN calls c ON c.id=f.call_id
                        WHERE {where}c.source<>'trial' AND f.type IN ('booking','message_promised','callback_promised','contact_update')
                        AND COALESCE(c.started_at, c.received_at)>=? GROUP BY d, f.state""", *args, since):
        o = outc.setdefault(r['d'], {'kept': 0, 'broken': 0})
        if r['state'] == 'verified':
            o['kept'] += r['n']
        elif r['state'] == 'contradicted':
            o['broken'] += r['n']
    out = []
    for i in range(days - 1, -1, -1):
        d = (now() - timedelta(days=i)).strftime('%Y-%m-%d')
        o = outc.get(d, {'kept': 0, 'broken': 0})
        out.append({'date': d, 'calls': calls.get(d, 0), 'kept': o['kept'], 'broken': o['broken']})
    return out


def platform_health(db: Database, agency_id: int | None, days: int = 7) -> list[dict]:
    """How each voice platform is delivering: calls ingested, rejected deliveries and the last good delivery."""
    since = _since(days)
    where, args = ('agency_id=? AND ', [agency_id]) if agency_id else ('', [])
    rows = {}
    for r in db.all(f"SELECT provider, COUNT(*) AS n, MAX(received_at) AS last FROM calls WHERE {where}source<>'trial' "
                    f"AND received_at>=? GROUP BY provider", *args, since):
        rows[r['provider']] = {'provider': r['provider'], 'calls': r['n'], 'last': r['last'], 'rejected': 0, 'reasons': {}}
    for r in db.all(f"SELECT outcome, COUNT(*) AS n FROM webhook_events WHERE {where}received_at>=? "
                    f"AND (signature_ok=0 OR outcome IN ('unknown_agent','missing_ids')) GROUP BY outcome", *args, since):
        prov = (r['outcome'].split(':', 1)[1] if ':' in (r['outcome'] or '') else 'retell/vapi')
        x = rows.setdefault(prov, {'provider': prov, 'calls': 0, 'last': None, 'rejected': 0, 'reasons': {}})
        x['rejected'] += r['n']
        x['reasons'][r['outcome'].split(':', 1)[0]] = x['reasons'].get(r['outcome'].split(':', 1)[0], 0) + r['n']
    from .providers import LABELS
    for x in rows.values():
        x['label'] = LABELS.get(x['provider'], x['provider'].replace('_', ' ').title())
        x['status'] = 'failing' if x['rejected'] and not x['calls'] else ('degraded' if x['rejected'] else 'ok')
    return sorted(rows.values(), key=lambda x: ({'failing': 0, 'degraded': 1, 'ok': 2}[x['status']], -x['calls']))


def case_stats(db: Database, agency_id: int | None, days: int) -> dict:
    since = _since(days)
    where, args = ('agency_id=? AND ', [agency_id]) if agency_id else ('', [])
    open_n = db.val(f"SELECT COUNT(*) FROM cases WHERE {where}status IN ('open','fixed_awaiting_contact','retesting')", *args)
    overdue = db.val(f"SELECT COUNT(*) FROM cases WHERE {where}status='open' AND due_at<?", *args, iso(now()))
    fixed = db.all(f"SELECT created_at, fixed_at FROM cases WHERE {where}fixed_at IS NOT NULL AND fixed_at>=?", *args, since)
    hours = [(parse_iso(r['fixed_at']) - parse_iso(r['created_at'])).total_seconds() / 3600 for r in fixed
             if r['fixed_at'] and r['created_at']]
    return {'open': open_n or 0, 'overdue': overdue or 0, 'fixed': len(fixed),
            'median_hours_to_fix': round(median(hours), 1) if hours else None}


def review_precision(db: Database, agency_id: int | None, days: int) -> list[dict]:
    """Per finding type: of the flags a person reviewed, how many they confirmed. The honest precision figure."""
    since = _since(days)
    where, args = ('agency_id=? AND ', [agency_id]) if agency_id else ('', [])
    out = []
    for r in db.all(f"""SELECT type,
                               SUM(CASE WHEN reviewed_at IS NOT NULL AND state<>'dismissed' AND COALESCE(review_status,'')<>'rejected'
                                        THEN 1 ELSE 0 END) AS yes,
                               SUM(CASE WHEN state='dismissed' OR review_status='rejected' THEN 1 ELSE 0 END) AS no,
                               COUNT(*) AS total
                        FROM findings WHERE {where}created_at>=? GROUP BY type ORDER BY total DESC""", *args, since):
        reviewed = (r['yes'] or 0) + (r['no'] or 0)
        out.append({'type': r['type'], 'total': r['total'], 'reviewed': reviewed, 'confirmed': r['yes'] or 0,
                    'precision': _pct(r['yes'] or 0, reviewed)})
    return out


def coverage_summary(db: Database, agency_id: int | None) -> dict:
    from . import gate, routes
    where, args = ('WHERE agency_id=?', [agency_id]) if agency_id else ('', [])
    modes, cov = {'off': 0, 'shadow': 0, 'enforce': 0}, {}
    for c in db.all(f'SELECT * FROM clients {where}', *args):
        modes[gate.config_for(c)['mode']] = modes.get(gate.config_for(c)['mode'], 0) + 1
        try:
            st = routes.coverage(db, c)['state']
        except Exception:
            st = 'unverified'
        cov[st] = cov.get(st, 0) + 1
    return {'gate_modes': modes, 'coverage': cov}


# ------------------------------------------------------------------ benchmarks (the network)
def client_kept_rates(db: Database, days: int) -> list[dict]:
    """Every client with enough record checks in the window: its kept-promise rate, vertical and agency."""
    since = _since(days)
    out = []
    for r in db.all("""SELECT k.id AS client_id, k.agency_id, COALESCE(k.vertical, 'other') AS vertical, a.is_sandbox,
                              SUM(CASE WHEN f.state='verified' THEN 1 ELSE 0 END) AS kept,
                              SUM(CASE WHEN f.state='contradicted' THEN 1 ELSE 0 END) AS broken
                       FROM findings f JOIN calls c ON c.id=f.call_id JOIN clients k ON k.id=f.client_id
                       JOIN agencies a ON a.id=k.agency_id
                       WHERE c.source<>'trial' AND f.type IN ('booking','message_promised','callback_promised','contact_update')
                       AND COALESCE(c.started_at, c.received_at)>=?
                       GROUP BY k.id, k.agency_id, k.vertical, a.is_sandbox""", since):
        den = (r['kept'] or 0) + (r['broken'] or 0)
        if den >= MIN_CLIENT_CHECKS:
            out.append({'client_id': r['client_id'], 'agency_id': r['agency_id'], 'vertical': r['vertical'],
                        'sandbox': bool(r['is_sandbox']), 'checks': den, 'rate': 100 * (r['kept'] or 0) / den})
    return out



def _kept_broken(db: Database, agency_id: int, since: str) -> tuple[int, int]:
    """Record promises kept and broken, the same definition the agency dashboard uses:
    non-trial calls, windowed on the call's own time."""
    r = db.one("""SELECT SUM(CASE WHEN f.state='verified' THEN 1 ELSE 0 END) AS kept,
                         SUM(CASE WHEN f.state='contradicted' THEN 1 ELSE 0 END) AS broken
                  FROM findings f JOIN calls c ON c.id=f.call_id
                  WHERE f.agency_id=? AND c.source<>'trial'
                  AND f.type IN ('booking','message_promised','callback_promised','contact_update')
                  AND COALESCE(c.started_at, c.received_at)>=?""", agency_id, since)
    return (r['kept'] or 0) if r else 0, (r['broken'] or 0) if r else 0

def benchmarks(db: Database, days: int = 30, *, include_sandbox: bool = False) -> dict:
    """Network medians per vertical, published only where enough agencies contribute (k-anonymity by agency)."""
    rates = [r for r in client_kept_rates(db, days) if include_sandbox or not r['sandbox']]
    k = min_agencies()
    by_v: dict[str, list[dict]] = {}
    for r in rates:
        by_v.setdefault(r['vertical'], []).append(r)
    allq = _quartiles([r['rate'] for r in rates])
    out = {'min_agencies': k, 'contributing_agencies': len({r['agency_id'] for r in rates}),
           'all': allq if len({r['agency_id'] for r in rates}) >= k else None, 'verticals': {}}
    for v, rs in by_v.items():
        agencies = len({r['agency_id'] for r in rs})
        out['verticals'][v] = {'label': VERTICALS.get(v, v), 'agencies': agencies, 'clients': len(rs),
                               'published': agencies >= k,
                               'quartiles': _quartiles([r['rate'] for r in rs]) if agencies >= k else None}
    return out


# ------------------------------------------------------------------ the agency dashboard
def agency_dashboard(db: Database, agency_id: int, days: int = 30) -> dict:
    from . import reports
    roll = reports.agency_rollup(db, agency_id, days)
    series = daily_series(db, days, agency_id=agency_id)
    half = days // 2
    a = sum(d['kept'] for d in series[:half]), sum(d['kept'] + d['broken'] for d in series[:half])
    b = sum(d['kept'] for d in series[half:]), sum(d['kept'] + d['broken'] for d in series[half:])
    agency = db.one('SELECT is_sandbox FROM agencies WHERE id=?', agency_id)
    bench = benchmarks(db, days, include_sandbox=bool(agency and agency['is_sandbox']))
    mine = [r for r in client_kept_rates(db, days) if r['agency_id'] == agency_id]
    compare = []
    for loc in roll['locations']:
        c = loc['client']
        v = c.get('vertical') or 'other'
        bv = bench['verticals'].get(v) or {}
        own = next((r for r in mine if r['client_id'] == c['id']), None)
        compare.append({'client': c, 'vertical': VERTICALS.get(v, v), 'rate': round(own['rate'], 1) if own else None,
                        'checks': own['checks'] if own else loc['promises_kept']['den'],
                        'median': (bv.get('quartiles') or {}).get('median'), 'published': bool(bv.get('published'))})
    from .providers import connections as pconn
    return {'days': days, 'rollup': roll, 'series': series,
            'trend': {'before': _pct(*a), 'after': _pct(*b)},
            'cases': case_stats(db, agency_id, days), 'platforms': platform_health(db, agency_id),
            'connections': pconn.listing(db, agency_id), 'coverage': coverage_summary(db, agency_id),
            'precision': review_precision(db, agency_id, days), 'benchmarks': bench, 'compare': compare}


# ------------------------------------------------------------------ the Lignd staff console
def staff_console(db: Database, days: int = 30) -> dict:
    since, week, prev_week = _since(days), _since(7), _since(14)
    agencies = []
    for a in db.all('SELECT * FROM agencies ORDER BY name'):
        calls_7 = db.val("SELECT COUNT(*) FROM calls WHERE agency_id=? AND source<>'trial' AND received_at>=?", a['id'], week) or 0
        calls_prev = db.val("SELECT COUNT(*) FROM calls WHERE agency_id=? AND source<>'trial' AND received_at>=? AND received_at<?",
                            a['id'], prev_week, week) or 0
        calls_n = db.val("SELECT COUNT(*) FROM calls WHERE agency_id=? AND source<>'trial' AND COALESCE(started_at, received_at)>=?", a['id'], since) or 0
        kept, broken = _kept_broken(db, a['id'], since)
        last = db.val("SELECT MAX(received_at) FROM calls WHERE agency_id=? AND source<>'trial'", a['id'])
        reviewed = db.val("SELECT COUNT(*) FROM findings WHERE agency_id=? AND (reviewed_at IS NOT NULL OR state='dismissed') "
                          "AND created_at>=?", a['id'], since) or 0
        clients = db.val("SELECT COUNT(*) FROM clients WHERE agency_id=? AND COALESCE(provider,'')<>'phone_test'", a['id']) or 0
        plats = sorted({r['provider'] for r in db.all("SELECT DISTINCT provider FROM calls WHERE agency_id=? AND received_at>=?", a['id'], since)}
                       | {r['provider'] for r in db.all('SELECT provider FROM provider_connections WHERE agency_id=? AND enabled=1', a['id'])})
        cases = case_stats(db, a['id'], days)
        risk = []
        if clients and not calls_7:
            risk.append('no calls this week')
        elif calls_prev and calls_7 < 0.5 * calls_prev:
            risk.append(f'calls down {round(100 - 100 * calls_7 / calls_prev)}% week on week')
        if cases['overdue'] >= 5:
            risk.append(f"{cases['overdue']} overdue cases")
        if calls_n >= 20 and not reviewed:
            risk.append('never reviews findings')
        agencies.append({'agency': a, 'clients': clients, 'calls_7': calls_7, 'calls_prev': calls_prev, 'calls': calls_n,
                         'kept_rate': _pct(kept, kept + broken), 'checks': kept + broken, 'open_cases': cases['open'],
                         'overdue': cases['overdue'], 'platforms': plats, 'last_call': last, 'reviewed': reviewed,
                         'risk': risk})
    agencies.sort(key=lambda r: (not r['risk'], -r['calls']))
    jobs = {'due': db.val('SELECT COUNT(*) FROM jobs WHERE done=0 AND run_at<=?', iso(now())) or 0,
            'retired': db.val('SELECT COUNT(*) FROM jobs WHERE done=1 AND attempts>=5 AND last_error IS NOT NULL') or 0}
    hb = db.one("SELECT * FROM heartbeats WHERE name='worker'")
    worker_age = (now() - parse_iso(hb['at'])).total_seconds() if hb and hb['at'] else None
    quiet = db.all("""SELECT p.*, a.name AS agency_name FROM provider_connections p JOIN agencies a ON a.id=p.agency_id
                      WHERE p.enabled=1 AND (p.last_event_at IS NULL OR p.last_event_at<?) ORDER BY p.last_event_at""",
                   _since(2))
    kept = db.val("SELECT COUNT(*) FROM findings WHERE type IN ('booking','message_promised','callback_promised','contact_update') "
                  "AND state='verified' AND created_at>=?", since) or 0
    broken = db.val("SELECT COUNT(*) FROM findings WHERE type IN ('booking','message_promised','callback_promised','contact_update') "
                    "AND state='contradicted' AND created_at>=?", since) or 0
    return {'days': days, 'agencies': agencies, 'series': daily_series(db, days),
            'network': {'agencies': len(agencies), 'active_agencies': sum(1 for a in agencies if a['calls_7']),
                        'clients': db.val('SELECT COUNT(*) FROM clients') or 0,
                        'calls': sum(a['calls'] for a in agencies), 'kept_rate': _pct(kept, kept + broken),
                        'checks': kept + broken, 'at_risk_agencies': sum(1 for a in agencies if a['risk'])},
            'platforms': platform_health(db, None), 'precision': review_precision(db, None, days),
            'jobs': jobs, 'worker_age_s': worker_age, 'quiet_connections': quiet,
            'cases': case_stats(db, None, days), 'coverage': coverage_summary(db, None),
            'benchmarks': benchmarks(db, days, include_sandbox=True)}


def is_staff(u: dict | None) -> bool:
    return bool(u and u.get('staff_enabled') and not u.get('is_sandbox'))


def chart_svg(series: list[dict], *, width: int = 720, height: int = 180) -> str:
    """Calls per day as bars, with the kept-promise share of record checks as a line on its own 0-100% axis."""
    n = len(series) or 1
    pad_l, pad_r, pad_t, pad_b = 36, 40, 12, 26
    w, h = width - pad_l - pad_r, height - pad_t - pad_b
    top = max([d['calls'] for d in series] + [1])
    step = w / n
    bars, pts, labels = [], [], []
    for i, d in enumerate(series):
        x = pad_l + i * step
        bh = h * d['calls'] / top
        bars.append(f'<rect x="{x + step * 0.15:.1f}" y="{pad_t + h - bh:.1f}" width="{step * 0.7:.1f}" height="{bh:.1f}" '
                    f'rx="2" fill="var(--carbon)" opacity="0.28"><title>{d["date"]}: {d["calls"]} calls</title></rect>')
        den = d['kept'] + d['broken']
        if den:
            y = pad_t + h - h * d['kept'] / den
            pts.append((x + step / 2, y, d, den))
        if i % max(1, n // 6) == 0:
            labels.append(f'<text x="{x + step / 2:.1f}" y="{height - 8}" text-anchor="middle" font-size="11" fill="var(--faint)">{d["date"][5:]}</text>')
    line = ''
    if len(pts) > 1:
        line = '<polyline fill="none" stroke="var(--kept)" stroke-width="2" points="' + ' '.join(f'{x:.1f},{y:.1f}' for x, y, _, _ in pts) + '"/>'
    dots = ''.join(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="2.6" fill="var(--kept)"><title>{d["date"]}: {d["kept"]} of {den} kept</title></circle>'
                   for x, y, d, den in pts)
    axis = (f'<text x="{pad_l - 6}" y="{pad_t + 4}" text-anchor="end" font-size="11" fill="var(--faint)">{top}</text>'
            f'<text x="{pad_l - 6}" y="{pad_t + h}" text-anchor="end" font-size="11" fill="var(--faint)">0</text>'
            f'<text x="{width - pad_r + 6}" y="{pad_t + 4}" font-size="11" fill="var(--kept)">100%</text>'
            f'<text x="{width - pad_r + 6}" y="{pad_t + h}" font-size="11" fill="var(--kept)">0%</text>'
            f'<line x1="{pad_l}" x2="{width - pad_r}" y1="{pad_t + h}" y2="{pad_t + h}" stroke="var(--rule)"/>')
    return (f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Calls per day and share of promises kept" '
            f'style="width:100%;height:auto;font-family:var(--sans)">{axis}{"".join(bars)}{line}{dots}{"".join(labels)}</svg>')


# ------------------------------------------------------------------ v3: the business side of the staff console
def staff_business(db: Database, days: int = 30) -> dict:
    """Sign-up funnel, trials and revenue, phone tests and outgoing email, for Lignd staff."""
    from . import billing, mailer, onboarding, phonetest
    since = _since(days)
    accounts, funnel = [], {'signed_up': 0, 'platform': 0, 'client': 0, 'first_call': 0, 'records': 0, 'approved': 0, 'paying': 0}
    for a in db.all('SELECT * FROM agencies WHERE COALESCE(is_sandbox,0)=0 ORDER BY id DESC'):
        prog = onboarding.progress(db, a)
        st = billing.status(db, a)
        done = {s['key']: s['done'] for s in prog['steps']}
        if a['created_at'] >= since:
            funnel['signed_up'] += 1
            for k in ('platform', 'client', 'first_call', 'records', 'approved'):
                funnel[k] += 1 if done.get(k) else 0
            funnel['paying'] += 1 if st['state'] in ('active', 'past_due') else 0
        accounts.append({'agency': a, 'status': st, 'locations': billing.locations(db, a['id']), 'setup': prog,
                         'platform': onboarding.PLATFORMS.get(a.get('platform') or '', {}).get('label') or '—',
                         'owner': db.val("SELECT email FROM users WHERE agency_id=? AND role='owner' ORDER BY id LIMIT 1", a['id'])})
    return {'revenue': billing.revenue(db), 'funnel': funnel, 'accounts': accounts,
            'phone_tests': phonetest.listing(db, None, 15), 'phone_live': phonetest.live_ready(),
            'outbox': db.all('SELECT * FROM outbox ORDER BY id DESC LIMIT 20'), 'mail_ready': mailer.configured(),
            'stripe_ready': billing.stripe_ready()}
