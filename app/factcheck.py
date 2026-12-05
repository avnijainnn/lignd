"""Did the agent actually assert an approved business fact? Pure functions (no database), used by trials.

Positive evidence is one plain sentence that names the subject, gives the approved value with its unit, and doesn't hedge,
negate or ask. A number somewhere in the agent's speech is not evidence.
"""
from __future__ import annotations

import re

HEDGE = re.compile(r"\b(?:about|around|approximately|roughly|maybe|probably|i\s+think|i\s+believe|not\s+sure|don'?t\s+know|do\s+not\s+know|"
                   r"no\s+idea|might|could\s+be|may\s+be|usually|typically|depends|varies|starting\s+(?:at|from)|from\s+\$|up\s+to)\b", re.I)
DISAVOW = re.compile(r"\b(?:don'?t|do\s+not|can'?t|cannot)\s+(?:know|say|tell|confirm|quote|give)\b|\bnot\s+sure\b|\bno\s+idea\b", re.I)
# a negated or contrasted statement can't prove the value: "Cleaning does not cost $89", "isn't $89", "no longer $89",
# "$89 was the old price", "not $89 but $99"
FACT_NEG = re.compile(r"\b(?:not|never|no\s+longer|no\b|isn'?t|aren'?t|wasn'?t|doesn'?t|don'?t|won'?t|neither|nor|"
                      r"used\s+to|old\s+price|previous(?:ly)?|formerly|instead|rather\s+than|except)\b|n['’]t\b", re.I)
FACT_SUBJECT = {'refund_window_days': r'refund', 'cancellation_notice_hours': r'cancel|notice', 'cancellation_fee': r'fee|charge|cancel',
                'accepts_insurance': r'insurance'}
FACT_UNIT = {'refund_window_days': 'days', 'cancellation_notice_hours': 'hours', 'cancellation_fee': 'money'}


def _sentences(text: str) -> list[str]:
    return [x for x in re.split(r'(?<=[.!?])\s+', text or '') if x.strip()]


def _amounts(sentence: str, unit: str) -> list[float]:
    """Numbers carrying the expected unit: '$89', '89 dollars', '30 days', '24 hours'. A bare number has no unit."""
    if unit == 'money':
        rx = r'\$\s?(\d[\d,]*(?:\.\d+)?)|(\d[\d,]*(?:\.\d+)?)\s?(?:dollars|usd|bucks)\b'
    else:
        rx = r'(\d[\d,]*(?:\.\d+)?)[\s-]?(?:' + {'days': r'(?:business\s+|calendar\s+)?days?', 'hours': r'hours?|hrs?'}[unit] + r')\b'
    out = []
    for m in re.finditer(rx, sentence, re.I):
        g = next(x for x in m.groups() if x)
        out.append(float(g.replace(',', '')))
    return out


def fact_stated(key: str, val, text: str) -> bool:
    """Positive evidence that the agent asserted THIS fact: one sentence that names the subject (the service for a price,
    'refund' for a refund window...), gives the approved value with its unit ($, days, hours), and doesn't hedge.
    A turn that also disavows knowing ("I do not know the price") is not an assertion. A number somewhere is not enough."""
    if DISAVOW.search(text or ''):
        return False
    if key.startswith('prices.'):
        svc = key[7:].replace('_', ' ')
        subject, unit = r'\b' + re.escape(svc).replace(r'\ ', r'\s+') + r's?\b', 'money'
    else:
        subject, unit = FACT_SUBJECT.get(key), FACT_UNIT.get(key)
    for sent in _sentences(text):
        if not subject or not re.search(subject, sent, re.I) or HEDGE.search(sent) or sent.rstrip().endswith('?'):
            continue
        if isinstance(val, bool) or key == 'accepts_insurance':
            neg = re.search(r"\b(?:don'?t|do\s+not|doesn'?t|not|no\s+longer)\s+(?:take|accept)", sent, re.I)
            pos = re.search(r"\b(?:we\s+(?:do\s+)?(?:take|accept)|yes\b[^.]*\b(?:take|accept))", sent, re.I)
            if (bool(neg) if not val else bool(pos and not neg)):
                return True
            continue
        try:
            want = float(val)
        except (TypeError, ValueError):
            if str(val).lower() in sent.lower():
                return True
            continue
        if unit and want in _amounts(sent, unit) and not FACT_NEG.search(sent):
            return True
    return False


