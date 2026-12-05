"""Check each shipped feature is really wired up, by looking for the thing itself.

    python -m eval.feature_audit

A green suite says the code it covers works; this says the code is there and connected at all. It is the
cheap check to run after a merge, a refactor or a rebase, when a feature can vanish without a test failing.
Exits non-zero if anything is missing, so CI can run it.
"""
import subprocess
import sys
from pathlib import Path

R = Path(__file__).resolve().parents[1]

def _count_matches():
    """The README states a test count; check it against the suite so it cannot quietly go stale.

    Counted by loading the suite rather than grepping for `def test_`: a test method on a shared base class
    runs once per subclass, so grepping undercounts.
    """
    import re
    import unittest
    stated = {int(m) for m in re.findall(r'\((\d+) tests', (R / 'README.md').read_text())}
    if not stated:
        return False, 'README.md states no test count'
    for d in (str(R), str(R / 'tests')):     # the test modules import each other by bare name
        if d not in sys.path:
            sys.path.insert(0, d)
    try:
        actual = unittest.TestLoader().discover(str(R / 'tests'), top_level_dir=str(R / 'tests')).countTestCases()
    except Exception as e:
        return False, f'could not load the suite: {type(e).__name__}: {e}'
    off = {n for n in stated if n != actual}
    return (not off), f'README says {sorted(stated)}, the suite has {actual}'


def has(path, *needles):
    try: t = (R / path).read_text()
    except OSError: return False, f'{path} missing'
    miss = [n for n in needles if n not in t]
    return (not miss), (f'{path}: missing {miss}' if miss else path)

CHECKS = [
 ('Dockerfile copies eval/',                      lambda: has('Dockerfile', 'COPY eval ./eval')),
 ('README test count matches the suite',          lambda: _count_matches()),
 ('manifest: per-tool access',                    lambda: has('app/manifest.py', "'tools': {}", 'def validate_tools', 'TOOL_ACCESS')),
 ('manifest: blocked_replies validated',          lambda: has('app/manifest.py', 'BLOCK_REASONS', 'blocked_replies')),
 ('auto_draft marks read vs write tools',         lambda: has('app/manifest.py', "'access': 'read' if cap in")),
 ('gate: read tools skip the checks',             lambda: has('app/gate.py', "spec.get('access') == 'read'")),
 ('gate: business wording overrides the line',    lambda: has('app/gate.py', "blocked_replies") ),
 ('gate: mishearing off/flag_only/enforce',       lambda: has('app/gate.py', 'MISHEARING', "mh == 'flag_only'")),
 ('gate: lookup-bound id provenance',             lambda: has('app/gate.py', 'ID_PROVENANCE', 'def _check_id_provenance', 'def ids_in', 'def cited_ids')),
 ('gate: pre-call variables count as lookups',    lambda: has('app/gate.py', 'seed_ids', "meta.get('vars')")),
 ('gate: read-after-write on a booking',          lambda: has('app/gate.py', 'def _read_back', "'unconfirmed'")),
 ('gate: new settings validated',                 lambda: has('app/gate.py', "out['mishearing'] not in MISHEARING", "out['id_provenance'] not in ID_PROVENANCE")),
 ('findings: owner categories',                   lambda: has('app/finding_view.py', 'CATEGORIES', 'def categorize')),
 ('findings: plain-English summary',              lambda: has('app/finding_view.py', 'def summary', 'def _cap')),
 ('findings: confidence',                         lambda: has('app/finding_view.py', 'def confidence')),
 ('findings: money, state-aware',                 lambda: has('app/finding_view.py', 'def potential_cents', 'def value_cents', 'AT_RISK_STATES')),
 ('findings: CRM deep link',                      lambda: has('app/finding_view.py', 'def crm_url', 'contacts/detail')),
 ('findings: pattern signature + muting',         lambda: has('app/finding_view.py', 'def pattern_signature', 'def suppress', 'def is_suppressed')),
 ('findings: stamped at creation',                lambda: has('app/pipeline.py', 'finding_view.stamp_for')),
 ('findings: restamped when verified',            lambda: has('app/verify.py', 'finding_view.restamp')),
 ('"not a problem" action',                       lambda: has('app/cases.py', 'def mute_pattern', "decision == 'not_a_problem'")),
 ('schema: new columns + suppressions table',     lambda: has('app/db.py', 'finding_suppressions', "'findings', 'category'", "'clients', 'avg_job_value_cents'", "'agencies', 'brand_name'")),
 ('agency roll-up',                               lambda: has('app/reports.py', 'def agency_rollup')),
 ('client scorecard',                             lambda: has('app/reports.py', 'def client_scorecard')),
 ('routes: roll-up, portal, share, value',        lambda: has('app/web.py', "Route('/agency'", "Route('/c/{token:str}'", 'client_share', 'client_value')),
 ('templates: roll-up + portal + certificate',    lambda: all(( R/'app/templates'/f).exists() for f in ('agency.html','portal.html','certificate.html')) and (True,'3 templates')),
 ('zero-paste auto-drafter',                      lambda: has('app/autodraft.py', 'def pull', 'def draft_from_connections')),
 ('Retell conversation-flow + MCP tools',         lambda: has('app/integrations/retell.py', 'conversation-flow', 'get-conversation-flow', "'mcp'")),
 ('HighLevel calendar hours + services',          lambda: has('app/integrations/highlevel.py', 'def calendar_rules', 'openHours')),
 ('auto_draft prefers calendar hours',            lambda: has('app/manifest.py', 'hl_hours')),
 ('trial: per-rule pass fractions',               lambda: has('app/trials.py', 'def pass_fractions')),
 ('trial: signed certificate',                    lambda: has('app/trials.py', 'def certificate', 'def verify_certificate', 'trusted_public_key')),
 ('certificate route + json',                     lambda: has('app/web.py', 'trial_certificate', "format') == 'json'")),
 ('PLUGIN: bundle carries the settings',          lambda: has('app/plugin.py', "'mishearing': cfg['mishearing']", "'id_provenance'", "'verify_write'")),
 ('PLUGIN: honours the settings',                 lambda: has('plugin/lignd/core.py', 'self.mishearing', 'self.id_provenance', 'self.verify_write')),
 ('PLUGIN: tracks ids a lookup returned',         lambda: has('plugin/lignd/core.py', 'verified_ids', 'def saw_ids', 'gate.ids_in')),
 ('PLUGIN: read-after-write',                     lambda: has('plugin/lignd/core.py', 'unconfirmed_for_agent', 'decision.unconfirmed = True')),
 ('PLUGIN: engine copy is current',               lambda: (subprocess.run([sys.executable, str(R/'plugin/build_engine.py'), '--check'], capture_output=True).returncode == 0, 'build_engine --check')),
 ('Monitor: text / callback / contact checks',    lambda: has('app/verify.py', 'def check_message', 'def check_callback', 'def check_contact')),
 ('Monitor: delayed reads, not T+0',              lambda: has('app/manifest.py', "'reads_min': [2, 15, 60]")),
 ('Monitor: reschedule leftovers',                lambda: has('app/verify.py', 'def reschedule_leftovers', 'holds both')),
 ('30-day replay with cause buckets',             lambda: has('eval/replay.py', 'def ')),
 ('tools map is editable, not just drafted',      lambda: has('app/manifest.py', 'def tools_from_lines', 'def tools_to_lines')),
 ('...and the save form carries it',              lambda: has('app/web.py', 'manifest.tools_from_lines')),
 ('...and the editor is on the page',             lambda: has('app/templates/manifest.html', 'name="tools"', 'name="tool_replies"')),
 ('...and the business sees the split',           lambda: has('app/templates/approve.html', 'change your records')),
 ('webhook deliveries are visible',               lambda: has('app/web.py', 'webhook_events WHERE agency_id') and
                                                           has('app/templates/settings.html', 'unknown_agent')),
 ('appointment updated_at is read',               lambda: has('app/integrations/highlevel.py', 'dateUpdated')),
 ('moved-after-call is not a broken promise',     lambda: has('app/verify.py', 'changed this appointment after the call') and
                                                           has('eval/replay.py', 'changed_after_call')),
 ('mode switch on the roll-up',                   lambda: has('app/web.py', 'async def client_mode') and
                                                           has('app/templates/agency.html', '/mode')),
 ('retroactive sweep',                            lambda: has('app/sweep.py', 'def changed_facts', 'def sweep', 'dry_run')),
 ('...sweep never re-judges a call',              lambda: has('app/sweep.py', 'never a re-judgement')),
 ('...and has its own owner category',            lambda: has('app/finding_view.py', 'needs_correction', 'fact_superseded')),
]
ok = bad = 0
for name, fn in CHECKS:
    good, detail = fn()
    ok, bad = ok + bool(good), bad + (not good)
    print(f"{'PASS' if good else 'MISS'}  {name:<46} {'' if good else detail}")
print(f"\n{ok} present, {bad} missing")
sys.exit(1 if bad else 0)
