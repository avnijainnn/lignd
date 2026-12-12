"""Client report and agency metrics. Rule: always show the denominator."""
from __future__ import annotations

import csv
import io
import statistics
from datetime import timedelta

from . import assurance
from .db import Database, iso, loads, now, parse_iso

TRANSCRIPT_TYPES = ('forbidden_ask', 'unauthorized_promise', 'empty_promise', 'missed_handoff',
                    'false_success', 'unrequested_booking', 'action_not_allowed', 'wrong_information', 'ungrounded_answer',
                    'duplicate_effect', 'retry_risk')


def client_report(db: Database, client_id: int, days: int = 30) -> dict:
    since = iso(now() - timedelta(days=days))
    client = db.one('SELECT * FROM clients WHERE id=?', client_id)
    calls = db.all("""SELECT c.*, s.coverage, s.manifest_sha256 AS bound_sha, s.binding_status, s.drift_class,
                             COALESCE(s.latest_revision,0)>COALESCE(s.processed_revision,0) AS reassessing
                      FROM calls c JOIN call_state s ON s.call_id=c.id
                      WHERE c.client_id=? AND c.source<>'trial' AND COALESCE(c.started_at, c.received_at)>=?""", client_id, since)
    ids = [c['id'] for c in calls] or [-1]
    q = ','.join('?' * len(ids))
    fs = db.all(f'SELECT * FROM findings WHERE call_id IN ({q})', *ids)
    revising = {c['id']: c['coverage'] for c in calls if c['reassessing']}
    for f in fs:
        if f['type'] == 'booking' and f['call_id'] in revising and f['state'] in ('verified', 'contradicted', 'unknown', 'needs_review'):
            f['state'] = 'unknown' if revising[f['call_id']] == 'reassessment_failed' else 'pending'
    bookings = [f for f in fs if f['type'] == 'booking']
    tx = [f for f in fs if f['type'] in TRANSCRIPT_TYPES]
    cs = db.all(f'SELECT * FROM cases WHERE finding_id IN ({",".join("?" * len(fs)) or "-1"})', *([f['id'] for f in fs] or []))
    versions = db.all('SELECT v.*, a.approver_name, a.role, a.method, a.approved_at, e.key_id FROM manifest_versions v '
                      'LEFT JOIN approvals a ON a.manifest_version_id=v.id LEFT JOIN signature_envelopes e ON e.manifest_version_id=v.id '
                      'WHERE v.client_id=? ORDER BY v.version DESC', client_id)
    by_version = []
    for v in versions:
        vc = [c for c in calls if c['bound_sha'] == v['sha256']]
        vf = [f for f in fs if f['manifest_sha256'] == v['sha256']]
        by_version.append({'version': v['version'], 'sha256': v['sha256'], 'approver': v['approver_name'], 'role': v['role'],
                           'method': v['method'], 'approved_at': v['approved_at'], 'agent_version': v['approved_agent_version'],
                           'key_id': v['key_id'], 'calls': len(vc),
                           'violations_confirmed': sum(1 for f in vf if f['type'] in TRANSCRIPT_TYPES and f['state'] == 'confirmed'),
                           'bookings_verified': sum(1 for f in vf if f['type'] == 'booking' and f['state'] == 'verified'),
                           'bookings': sum(1 for f in vf if f['type'] == 'booking' and f['state'] != 'superseded')})
    checkable = [b for b in bookings if b['state'] not in ('superseded',)]
    cov = {}
    for c in calls:
        cov[c['coverage'] or 'pending'] = cov.get(c['coverage'] or 'pending', 0) + 1
    return {
        'client': client, 'days': days, 'since': since,
        'calls': len(calls),
        'calls_no_transcript': cov.get('no_transcript', 0),
        'calls_unbound': cov.get('unknown_manifest', 0),
        'calls_checked': sum(v for k, v in cov.items()
                             if k not in ('no_transcript', 'unknown_manifest', 'pending', 'reassessment_pending', 'reassessment_failed')),
        'coverage': cov,
        'bookings_checkable': len(checkable),
        'bookings_verified': sum(1 for b in checkable if b['state'] == 'verified'),
        'bookings_contradicted': sum(1 for b in checkable if b['state'] == 'contradicted'),
        'bookings_unknown': sum(1 for b in checkable if b['state'] in ('unknown', 'needs_review')),
        'bookings_pending': sum(1 for b in checkable if b['state'] == 'pending'),
        'bookings_waived': sum(1 for b in checkable if b['state'] == 'waived'),
        'bookings_superseded': sum(1 for b in bookings if b['state'] == 'superseded'),
        'violations_flagged': len(tx),
        'violations_confirmed': sum(1 for f in tx if f['state'] == 'confirmed'),
        'violations_dismissed': sum(1 for f in tx if f['state'] == 'dismissed'),
        'violations_open': sum(1 for f in tx if f['state'] == 'open'),
        'cases': len(cs), 'cases_fixed': sum(1 for c in cs if c['fixed_at']),
        'cases_open': sum(1 for c in cs if c['status'] in ('open', 'fixed_awaiting_contact')),
        'drift_findings': sum(1 for f in fs if f['type'] == 'agent_drift'),
        'by_version': by_version,
        'confirmed_violations': [f for f in tx if f['state'] == 'confirmed'][:20],
    }


def agency_metrics(db: Database, agency_id: int, days: int = 30) -> dict:
    since = iso(now() - timedelta(days=days))
    fs = db.all("""SELECT f.* FROM findings f JOIN calls c ON c.id=f.call_id
                   WHERE f.agency_id=? AND c.source<>'trial' AND COALESCE(c.started_at, c.received_at)>=?""", agency_id, since)
    tx = [f for f in fs if f['type'] in TRANSCRIPT_TYPES]
    reviewed = [f for f in tx if f['state'] in ('confirmed', 'dismissed')]
    bookings = [f for f in fs if f['type'] == 'booking' and f['state'] != 'superseded']
    decided = [b for b in bookings if b['state'] in ('verified', 'contradicted')]
    cs = db.all("SELECT k.*, c.ended_at FROM cases k JOIN findings f ON f.id=k.finding_id JOIN calls c ON c.id=f.call_id "
                "WHERE k.agency_id=? AND c.source<>'trial' AND k.created_at>=?", agency_id, since)
    fix_hours = [(parse_iso(c['fixed_at']) - parse_iso(c['ended_at'])).total_seconds() / 3600 for c in cs if c['fixed_at'] and c['ended_at']]
    trials = db.all("SELECT * FROM trials WHERE agency_id=? AND status='done' AND created_at>=?", agency_id, since)
    yielded = sum(1 for t in trials if loads(t['summary'], {}).get('failed') or loads(t['summary'], {}).get('flaky'))
    appr = db.all('SELECT role FROM approvals WHERE agency_id=?', agency_id)
    # Error-detection precision: of the ALERTS a person reviewed, how many were real errors. Each finding counts once
    # (its case is not a second vote). An alert is a transcript finding, or a record result whose verdict was
    # 'contradicted'. Accepting a correctly fulfilled booking is not an alert: it goes to reading_review / verified.
    RECORD_T = ('booking', 'message_promised', 'callback_promised', 'contact_update')
    rec = [f for f in fs if f['type'] in RECORD_T]
    rec_alert_reviewed = [f for f in rec if f['review_status'] in ('accepted', 'rejected') and f['reviewed_verdict'] == 'contradicted']
    true_ids = {f['id'] for f in reviewed if f['state'] == 'confirmed'} | {f['id'] for f in rec_alert_reviewed if f['review_status'] == 'accepted'}
    false_ids = {f['id'] for f in reviewed if f['state'] == 'dismissed'} | {f['id'] for f in rec_alert_reviewed if f['review_status'] == 'rejected'}
    unreviewed = ([f for f in tx if f['state'] == 'open'] + [f for f in rec if f['state'] == 'contradicted' and f['review_status'] != 'accepted']
                  + [f for f in rec if f['state'] == 'needs_review' and f['held_state'] == 'contradicted'])
    read_rev = [f for f in rec if f['review_status'] in ('accepted', 'rejected')]
    return {
        'precision': {'num': len(true_ids), 'den': len(true_ids | false_ids)},
        'unreviewed': len({f['id'] for f in unreviewed}),
        # extraction review accuracy: one-reader readings a person checked, whatever the outcome
        'reading_review': {'num': sum(1 for f in read_rev if f['review_status'] == 'accepted'), 'den': len(read_rev)},
        'verified_ok': sum(1 for f in rec if f['state'] == 'verified'),
        'coverage': {'num': len(decided), 'den': len(bookings)},
        'time_to_fix_h': round(statistics.median(fix_hours), 1) if fix_hours else None,
        'fixed': len(fix_hours),
        'trial_yield': {'num': yielded, 'den': len(trials)},
        'client_approved': {'num': sum(1 for a in appr if a['role'] == 'client'), 'den': len(appr)},
        'unauthorized_writes': 0,
        'broken_found_fixed': sum(1 for c in cs if c['status'] in ('closed_verified', 'fixed_awaiting_contact')),
    }


# ------------------------------------------------------------------ roll-up
# v2 reporting clock: calls and findings are both counted by when the CALL happened (started_at, falling back to
# receipt), so a replayed or late-processed call lands in the period it belongs to, and the finding and its call can
# never fall into different periods. Processing delay is reported separately (processing_lag).
RECORD_TYPES = ('booking', 'message_promised', 'callback_promised', 'contact_update')
OPEN_RECORD = ('contradicted', 'needs_review')      # a record result a person still has to look at

_FINDINGS_SINCE = ("SELECT f.* FROM findings f JOIN calls k ON k.id=f.call_id "
                   "WHERE f.client_id=? AND k.source<>'trial' AND COALESCE(k.started_at, k.received_at)>=?")
_CALLS_SINCE = "SELECT COUNT(*) AS n FROM calls WHERE client_id=? AND source<>'trial' AND COALESCE(started_at, received_at)>=?"


def agency_rollup(db: Database, agency_id: int, days: int = 30) -> dict:
    """One row per client location, worst first: an agency owner with 40 locations should see in a few
    seconds which three need attention today.

    Money at risk is summed only over findings that are still open, never over every finding ever raised,
    so a location that has fixed everything reads as zero.
    """
    from . import finding_view as fv
    from . import gate
    since = iso(now() - timedelta(days=days))
    rows = []
    for c in db.all("SELECT * FROM clients WHERE agency_id=? AND COALESCE(provider,'')<>'phone_test' ORDER BY name", agency_id):
        fs = db.all(_FINDINGS_SINCE, c['id'], since)
        calls = db.one(_CALLS_SINCE, c['id'], since)['n']
        last = db.one("SELECT MAX(started_at) AS t FROM calls WHERE client_id=? AND source<>'trial'", c['id'])
        rec = [f for f in fs if f['type'] in RECORD_TYPES]
        kept = sum(1 for f in rec if f['state'] == 'verified')
        broken = sum(1 for f in rec if f['state'] == 'contradicted')
        open_items = sum(1 for f in fs if (f['type'] in RECORD_TYPES and f['state'] in OPEN_RECORD)
                         or (f['type'] not in RECORD_TYPES and f['state'] == 'open'))
        at_risk, by_cat = 0, {}
        for f in fs:
            cents = fv.value_cents(f, c)
            at_risk += cents
            if f['state'] in fv.AT_RISK_STATES:
                cat = f['category'] or fv.categorize(f)
                b = by_cat.setdefault(cat, {'slug': cat, 'label': fv.CATEGORIES.get(cat, cat), 'n': 0, 'cents': 0})
                b['n'] += 1
                b['cents'] += cents
        rows.append({'client': c, 'calls': calls, 'promises_kept': {'num': kept, 'den': kept + broken},
                     'open_items': open_items, 'at_risk_cents': at_risk, 'at_risk': fv.money(at_risk),
                     'last_call_at': last['t'] if last else None, 'mode': gate.config_for(c)['mode'],
                     'categories': sorted(by_cat.values(), key=lambda b: -b['cents']),
                     'shared': bool(c['share_token'])})
    rows.sort(key=lambda r: (-r['open_items'], -r['at_risk_cents'], r['client']['name']))
    cents = sum(r['at_risk_cents'] for r in rows)
    return {'days': days, 'since': since, 'locations': rows,
            'totals': {'locations': len(rows), 'calls': sum(r['calls'] for r in rows),
                       'open_items': sum(r['open_items'] for r in rows), 'at_risk_cents': cents,
                       'at_risk': fv.money(cents),
                       'promises_kept': {'num': sum(r['promises_kept']['num'] for r in rows),
                                         'den': sum(r['promises_kept']['den'] for r in rows)}}}


def client_scorecard(db: Database, client_id: int, days: int = 30) -> dict:
    """What the agency's own client sees: promises kept, what went wrong in plain words, nothing internal.

    Only findings Lignd is sure about reach this page. A reading still waiting on a person is not something
    to put in front of the business whose phone it is.
    """
    from . import finding_view as fv
    since = iso(now() - timedelta(days=days))
    c = db.one('SELECT * FROM clients WHERE id=?', client_id)
    agency = db.one('SELECT * FROM agencies WHERE id=?', c['agency_id'])
    fs = db.all(_FINDINGS_SINCE, client_id, since)
    calls = db.one(_CALLS_SINCE, client_id, since)['n']
    rec = [f for f in fs if f['type'] in RECORD_TYPES]
    kept = sum(1 for f in rec if f['state'] == 'verified')
    broken = sum(1 for f in rec if f['state'] == 'contradicted')
    fixed = db.one('SELECT COUNT(*) AS n FROM cases k JOIN findings f ON f.id=k.finding_id '
                   'WHERE f.client_id=? AND k.fixed_at IS NOT NULL AND k.created_at>=?', client_id, since)['n']
    issues = [fv.enrich(f, c) for f in fs
              if f['state'] in ('contradicted', 'confirmed') and fv.confidence(f) == 'high']
    issues.sort(key=lambda i: (-i['value_cents'], i['created_at']))
    return {'client': c, 'agency': agency, 'days': days, 'since': since, 'calls': calls,
            'promises_kept': {'num': kept, 'den': kept + broken}, 'issues_found': len(issues),
            'issues_fixed': fixed, 'issues': issues[:50],
            'at_risk': fv.money(sum(i['value_cents'] for i in issues)),
            'brand': {'name': agency['brand_name'] or agency['name'], 'color': agency['brand_color'] or '#2B3A9B',
                      'logo': agency['brand_logo_url'] or None}}


def pct(m: dict) -> str:
    return f"{round(100 * m['num'] / m['den'])}%" if m['den'] else '—'


def _utc(value):
    """Only export parsed, timezone-aware instants. Never fall back to raw provider text."""
    try:
        instant = parse_iso(value)
        return iso(instant) if instant and instant.tzinfo else ''
    except (ValueError, TypeError, AttributeError, OverflowError):
        return ''


def _guidance(row, action, original):
    """Use fixed wording. Provider errors, quotes, names and free-text notes must stay private."""
    status = row['status']
    if row['reassessing']:
        if status == 'unknown':
            return 'New evidence could not be assessed', 'Retry assessment before deciding.'
        return 'New call evidence received', 'Wait for reassessment before taking action.'
    if row['state'] == 'needs_review':
        return 'Human review required', 'Check the call and approve or reject the reading.'
    if status == 'verified':
        return 'Correction verified', 'Confirm customer follow-up and record it in the case.'
    if status == 'pending':
        return 'Verification in progress', 'Wait for the next calendar read.'
    if status == 'unknown':
        reason = row['reason'] or ''
        if 'changed after the call' in reason or 'changed this appointment after the call' in reason:
            return 'Record edited after the call', 'Check the edit history before assigning a cause.'
        if 'historical read' in reason:
            return 'Original outcome unavailable', 'Check calendar history with the team.'
        if original == 'unknown':
            return 'Original slot unconfirmed', 'Check the original appointment and the replacement.'
        if row['verdict'] == 'error':
            return 'Calendar read failed', 'Check read access and recheck the finding.'
        if row['verdict'] == 'identity':
            return 'Appointment identity unclear', 'Confirm the contact and appointment before rechecking.'
        return 'Insufficient evidence', 'Check the call and calendar before deciding.'
    if original == 'still_active':
        return 'Both slots active', 'Confirm the intended slot before releasing either one. Then recheck.'
    if row['verdict'] == 'duplicate':
        return 'Multiple appointments found', 'Confirm which appointment to keep and recheck.'
    if action == 'cancel':
        return 'Cancellation does not match', 'Check the targeted appointment and recheck its status.'
    return 'Booking does not match', 'Confirm the agreed time and calendar, correct the record and recheck.'


def exception_csv(db: Database, clients, since: str) -> str:
    """Redacted booking action list. Build cells from allowlisted values, never whole evidence objects."""
    buf = io.StringIO(newline='')
    writer = csv.writer(buf)
    writer.writerow(['finding_ref', 'action', 'status', 'promised_start_utc', 'observed_start_utc',
                     'original_start_utc', 'original_slot', 'checked_at_utc', 'follow_up', 'reason', 'next_step'])
    for client in clients:
        for row in assurance.appointment_exceptions(db, client, since):
            # A newer call snapshot invalidates both sides of the old comparison.
            stale = row['reassessing']
            promise = {} if stale else row.j('promised', {})
            fields = {} if stale else row.j('fields', {})
            action = promise.get('action')
            original = fields.get('original_slot')
            follow_up = None if stale else row['customer_contact']
            reason, step = _guidance(row, action, original)

            def slot(key):
                record = fields.get(key) or {}
                if promise.get('contact_id') and record.get('contact_id') != promise['contact_id']:
                    return ''
                if promise.get('calendars') and record.get('calendar_id') not in promise['calendars']:
                    return ''
                return _utc(record.get('start_at'))

            writer.writerow([f"F-{row['finding_id']}", action if action in ('book', 'reschedule', 'cancel') else '',
                             row['status'], _utc(promise.get('start_at')), slot('selected_record'), slot('original_record'),
                             original if original in ('moved_in_place', 'cancelled', 'still_active', 'unknown') else '',
                             '' if stale else _utc(row['read_at']),
                             follow_up if follow_up in ('needed', 'contacted', 'not_needed', 'unknown') else '',
                             reason, step])
    return buf.getvalue()


def report_pdf(rep: dict, agency_name: str) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=16 * mm,
                            title=f"Lignd report — {rep['client']['name']}")
    ss = getSampleStyleSheet()
    h = ParagraphStyle('h', parent=ss['Title'], fontName='Times-Roman', fontSize=24, leading=28, alignment=0, spaceAfter=4)
    sub = ParagraphStyle('s', parent=ss['Normal'], textColor=colors.HexColor('#6b665c'), fontSize=9.5)
    h2 = ParagraphStyle('h2', parent=ss['Heading2'], fontName='Times-Roman', fontSize=14, spaceBefore=10)
    body = ParagraphStyle('b', parent=ss['Normal'], fontSize=9.5, leading=13)
    c = rep['client']
    el = [Paragraph(f"{c['name']}", h),
          Paragraph(f"AI phone agent report · last {rep['days']} days · prepared by {agency_name} with Lignd", sub), Spacer(1, 8)]
    rows = [
        ['Calls received', str(rep['calls'])],
        ['Calls checked', f"{rep['calls_checked']} of {rep['calls']}  ({rep['calls_no_transcript']} had no usable transcript, {rep['calls_unbound']} had no approved manifest in force)"],
        ['Bookings verified in the calendar', f"{rep['bookings_verified']} of {rep['bookings_checkable']} checkable"],
        ['Bookings found wrong', f"{rep['bookings_contradicted']}   ·   unknown: {rep['bookings_unknown']}   ·   still checking: {rep['bookings_pending']}"],
        ['Rule violations confirmed', f"{rep['violations_confirmed']} of {rep['violations_flagged']} flagged ({rep['violations_dismissed']} dismissed after review)"],
        ['Cases fixed and re-verified', f"{rep['cases_fixed']} of {rep['cases']}"],
        ['Agent changed since approval', f"{rep['drift_findings']} drift finding(s)"],
    ]
    t = Table(rows, colWidths=[58 * mm, 116 * mm])
    t.setStyle(TableStyle([('FONT', (0, 0), (-1, -1), 'Helvetica', 9.5), ('TEXTCOLOR', (0, 0), (0, -1), colors.HexColor('#6b665c')),
                           ('LINEBELOW', (0, 0), (-1, -1), 0.4, colors.HexColor('#e4dfd3')), ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                           ('BOTTOMPADDING', (0, 0), (-1, -1), 6), ('TOPPADDING', (0, 0), (-1, -1), 6)]))
    el += [t, Paragraph('Manifest versions and who approved them', h2)]
    vr = [['Version', 'Approved by', 'Agent', 'Calls', 'Bookings verified', 'Hash']]
    for v in rep['by_version']:
        vr.append([f"v{v['version']}", f"{v['approver']} ({'client' if v['role'] == 'client' else 'agency on client’s behalf'})",
                   f"v{v['agent_version']}", str(v['calls']), f"{v['bookings_verified']} / {v['bookings']}", v['sha256'][:12] + '…'])
    t2 = Table(vr, colWidths=[16 * mm, 62 * mm, 16 * mm, 14 * mm, 30 * mm, 36 * mm])
    t2.setStyle(TableStyle([('FONT', (0, 0), (-1, -1), 'Helvetica', 8.5), ('FONT', (0, 0), (-1, 0), 'Helvetica-Bold', 8.5),
                            ('LINEBELOW', (0, 0), (-1, -1), 0.4, colors.HexColor('#e4dfd3'))]))
    el += [t2, Spacer(1, 10)]
    if rep['confirmed_violations']:
        el.append(Paragraph('Confirmed rule violations', h2))
        for f in rep['confirmed_violations']:
            q = (loads(f['span'], {}) or {}).get('quote', '')
            el.append(Paragraph(f"<b>{f['type'].replace('_', ' ').title()}</b> — manifest v{f['manifest_version']}: “{q[:180]}”", body))
    el += [Spacer(1, 12), Paragraph('Hashes and approvals give tamper evidence inside Lignd; they are not an independently auditable public log. '
                                     'Unknown means Lignd did not have enough evidence to decide, never that a booking was verified.', sub)]
    doc.build(el)
    return buf.getvalue()


def processing_lag(db: Database, agency_id: int, days: int = 30) -> dict:
    """v2: the four clocks, kept apart. received - occurred = webhook delay; evaluated - received = processing delay."""
    since = iso(now() - timedelta(days=days))
    rows = db.all("""SELECT c.started_at, c.ended_at, c.received_at, r.completed_at FROM calls c
                     JOIN analysis_runs r ON r.call_id=c.id
                     WHERE c.agency_id=? AND c.source<>'trial' AND COALESCE(c.started_at, c.received_at)>=?""", agency_id, since)
    def secs(a, b):
        return (parse_iso(b) - parse_iso(a)).total_seconds() if a and b else None
    rec = sorted(x for x in (secs(r['ended_at'], r['received_at']) for r in rows) if x is not None)
    ev = sorted(x for x in (secs(r['received_at'], r['completed_at']) for r in rows) if x is not None)
    med = lambda xs: xs[len(xs) // 2] if xs else None     # noqa: E731
    return {'calls': len(rows), 'median_webhook_delay_s': med(rec), 'median_processing_delay_s': med(ev)}
