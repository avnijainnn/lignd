"""Callback verdicts as a pure function: no database, no CRM client. verify.check_callback reads the CRM and stores the result;
the browser test page runs this same function.

A promised callback has four stages, each needing its own evidence: task created -> call attempted -> customer reached
(the call's structured outcome) -> request resolved (reached, and the task closed after that call). A call is tied to the
request only when the CRM links it to the task; a call found by time alone is a candidate that a person must confirm.
"""
from __future__ import annotations

from datetime import timedelta

from . import evidence
from .db import parse_iso


def assess(tasks: list[dict], logged: list[dict], *, promised: dict, start, at, stage: str, linked: list | bool = True,
           tool_ids: set | None = None, claimed: set | frozenset = frozenset()) -> dict:
    """tasks / logged calls as the CRM returns them; promised = the finding's promise (due_at, sla_hours, recovery_ids,
    accepted_call_ids, rejected_call_ids); start = call start; at = time of this read; stage = 2m | 15m | 60m | final | manual."""
    p = promised
    due = parse_iso(p['due_at']) if p.get('due_at') else None
    tasks = [t for t in tasks if not t.get('created_at') or parse_iso(t['created_at']) >= start - timedelta(minutes=1)]
    ids = set(tool_ids or set()) | set(p.get('recovery_ids') or [])
    window = (start - timedelta(minutes=1), (due + timedelta(hours=24)) if due else None)
    task, link, ignored = evidence.match_callback(tasks, ids, claimed, window)
    # Which logged calls belong to THIS callback request:
    #   1. calls the record links to the task explicitly (task_id / ref), if the CRM provides that; otherwise
    #   2. calls to this contact made while the task was open: after it was created and, once it is completed, no later
    #      than its completion time. A completed task with no completion time can't bracket any call, so no call is tied
    #      to it: "closed after the customer was reached" is then unprovable.
    claimed_calls = claimed
    done = bool(task and task.get('completed'))
    created = parse_iso(task['created_at']) if task and task.get('created_at') else start
    closed_at = parse_iso(task['completed_at']) if done and task.get('completed_at') else None
    rejected_calls = set(p.get('rejected_call_ids') or [])          # calls a reviewer said were not this callback
    logged = [m for m in logged if str(m.get('id')) not in rejected_calls]
    explicit = [m for m in logged if task and str(m.get('task_id') or m.get('ref') or '') == str(task['id'])]
    if not task:
        attempts, tie = [], ''
    elif explicit:
        attempts, tie = explicit, 'linked to the task by the CRM'
    elif done and not closed_at:
        attempts, tie = [], 'the task has no completion time, so no call can be tied to it'
    else:
        hi = (closed_at + timedelta(minutes=1)) if closed_at else ((due + timedelta(hours=24)) if due else None)
        attempts = [m for m in logged if parse_iso(m['sent_at']) >= created - timedelta(minutes=1)
                    and (hi is None or parse_iso(m['sent_at']) <= hi) and str(m.get('id')) not in claimed_calls]
        tie = 'made while the task was open' if attempts else ''
    untied = [m for m in logged if task and m not in attempts and parse_iso(m['sent_at']) >= start]
    outcomes = [evidence.call_outcome(m) for m in attempts]
    reached = [m for m, o in zip(attempts, outcomes) if o == 'reached']
    not_reached = [m for m, o in zip(attempts, outcomes) if o == 'not_reached']
    resolved = bool(done and closed_at and reached and any(parse_iso(m['sent_at']) <= closed_at + timedelta(minutes=1) for m in reached))
    late_stage = stage in ('60m', 'final', 'manual')
    overdue = bool(due and at > due)
    miss = 'missing' if (overdue or late_stage) else 'waiting'
    via = 'linked by the ID the workflow returned' if link == 'id' else 'matched by its title; the workflow gave no task ID'
    reach_state = ('done' if reached else 'missing' if not_reached and (overdue or late_stage) and len(not_reached) == len(attempts)
                   else 'unknown' if attempts or (done and untied) else ('unproven' if done else 'waiting'))
    reach_note = (f'{len(reached)} call(s) reached the customer ({tie})' if reached else
                  f"{len(not_reached)} attempt(s), outcome: {', '.join(sorted({str(m.get('outcome')) for m in not_reached}))}" if not_reached else
                  'the call record has no structured outcome' if attempts else
                  (f'{len(untied)} call(s) on this contact, but {tie or "none is tied to this callback"}' if untied else tie))
    stages = [evidence.stage('Task created', 'done' if task else ('ambiguous' if link == 'ambiguous' else miss),
                             f"{task['id']}, “{task.get('title') or ''}” ({via})" if task else
                             ('several callback tasks could be this request; none is linked by ID' if link == 'ambiguous' else '')),
              evidence.stage('Call attempted', 'done' if attempts else ('unproven' if done else (miss if task else 'waiting')),
                             f'{len(attempts)} outbound call record(s) {tie}' if attempts else
                             (f'task ticked done, but {tie or "no call is logged"}' if done else '')),
              evidence.stage('Customer reached', reach_state, reach_note),
              evidence.stage('Request resolved', 'done' if resolved else ('unproven' if done else (miss if task else 'waiting')),
                             'task closed after the customer was reached' if resolved else
                             ('the task has no completion time' if done and not closed_at else
                              'task ticked done without a tied call that reached the customer' if done else ''))]
    note = f" ({len(ignored)} other task(s) on this contact, e.g. “{ignored[0]['label']}”: {ignored[0]['why']})" if ignored else ''
    if not linked:
        state, reason, verdict = 'unknown', 'Could not identify the caller in the CRM, so the callback cannot be checked', 'identity'
    elif link == 'ambiguous':
        n = sum(1 for i in ignored if i['why'].startswith('one of several'))
        state, reason, verdict = ('unknown' if late_stage else 'pending'), \
            f'{n} callback tasks could answer this request and none is linked to the call by ID; insufficient evidence', 'ambiguous'
    elif resolved:
        state, reason, verdict = 'verified', (f"Callback task {task['id']} ({'linked by ID' if link == 'id' else 'matched by title'}): "
                                              f"the customer was reached and the task closed after"), 'match'
    elif not_reached and len(not_reached) == len(attempts) and (overdue or late_stage):
        state, reason, verdict = 'contradicted', (f"Callback attempted {len(attempts)} time(s), but the customer was never reached "
                                                  f"({', '.join(sorted({str(m.get('outcome')) for m in not_reached}))})"), 'not_reached'
    elif done and not attempts:
        state, reason, verdict = 'unknown', (f"Task {task['id']} is ticked done, but {tie or 'no call to the customer is logged'}. "
                                             "A checkbox isn’t proof of a callback."), 'unproven'
    elif reached and not resolved:
        state, reason, verdict = ('unknown' if (overdue or late_stage) else 'pending'), \
            'The customer was reached, but the task was not closed after that call, so resolution isn’t recorded', 'unresolved'
    elif attempts:
        state, reason, verdict = ('unknown' if (overdue or late_stage) else 'pending'), \
            'A call attempt is logged, but its outcome is not recorded; an attempt isn’t proof the customer was reached', 'no_outcome'
    elif task:
        if overdue:
            state, reason, verdict = 'contradicted', f"Callback task {task['id']} is still open past its {p.get('sla_hours', 4)}h deadline", 'overdue'
        else:
            state, reason, verdict = 'pending', 'Callback task exists; waiting for the call', 'open_task'
    else:
        state, reason, verdict = ('contradicted', 'The agent promised a callback but no task exists for it' + note, 'missing') if late_stage \
            else ('pending', 'No callback task yet; checking again later', 'missing')
    state, reason = evidence.require_evidence(state, reason, stages, ['Task created', 'Call attempted', 'Customer reached', 'Request resolved'], link)
    # A call found only by the time window is a CANDIDATE: it shows a call happened while the task was open, not that it
    # was this callback (a survey call or another request looks the same). Without a CRM link from the call to the task,
    # the result is held for a person to confirm the call's purpose and outcome, unless they already confirmed this call.
    candidate_ids = [str(m.get('id')) for m in reached]
    needs_review = state == 'verified' and not explicit and not set(candidate_ids) & set(p.get('accepted_call_ids') or [])
    if needs_review:
        reason = (f"A call reached the customer while task {task['id']} was open and the task was closed after, but nothing links that "
                  f"call to this callback request. Confirm the call was this callback (its purpose and outcome) before it counts")
        for s_ in stages:
            if s_['name'] in ('Customer reached', 'Request resolved'):
                s_['note'] = (s_['note'] + '; ' if s_['note'] else '') + 'candidate call found by time only: needs review'
    return {'state': state, 'reason': reason, 'verdict': verdict, 'stages': stages, 'task': task, 'link': link, 'ignored': ignored,
            'attempts': attempts, 'reached': reached, 'explicit': explicit, 'needs_review': needs_review}
