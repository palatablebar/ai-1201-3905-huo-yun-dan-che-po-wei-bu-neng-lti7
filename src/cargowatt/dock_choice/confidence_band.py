from collections import defaultdict
from dataclasses import dataclass
from math import fsum

from ..model import number, integer
from .contracts import canonical_order, render


@dataclass(frozen=True)
class Acceptance:
    minimum: float
    gap: float
    identity_field: str
    pool_cap: int
    score_tolerance: float
    confirmations: int


def configure(rule):
    source = rule.settings
    field = source.get('identity_field', 'entity')
    if not isinstance(field, str) or not field:
        raise ValueError('INVALID_IDENTITY_FIELD')
    return Acceptance(number(source.get('minimum', .13), 'acceptance minimum', 0, 20),
                      number(source.get('gap', .04), 'acceptance gap', 0, 20), field,
                      integer(source.get('pool_cap', 20), 'confidence pool', 2, 100),
                      number(source.get('secondary_tolerance', .12), 'secondary gap', 0, 5),
                      integer(source.get('manual_confirmation', 0), 'manual confirmation', 0, 6))


def distinct(pool, field, maximum):
    grouped = defaultdict(list)
    for hit in canonical_order(pool)[:maximum]:
        identity = hit.row['attributes'].get(field)
        identity = identity if isinstance(identity, str) and identity else hit.key
        grouped[identity].append(hit)
    leaders = []
    for members in grouped.values():
        prime = members[0]
        agreement = fsum(hit.score for hit in members[1:3])
        # Multiple copies can raise support slightly without letting duplicates dominate.
        score = prime.score + min(.05*prime.score, .025*agreement)
        leaders.append((score, prime, len(members)))
    return sorted(leaders, key=lambda item: (-item[0], item[1].key))


def confirmations(entry):
    signals = [piece for piece in entry.evidence if piece['type']=='operator_check']
    count = 0
    for confirmation in signals:
        if confirmation.get('agreeing_fields'):
            count += len(confirmation['agreeing_fields'])
        if 'point_watts' in confirmation and confirmation.get('dwell_minutes',0)>0:
            count += 1
    return count


def confidence_review(leaders, margin, rule):
    return {
        'tested_entities': len(leaders),
        'gap_spread': round(margin,7) if margin is not None else None,
        'nearby_matches': sum(leaders[0][0]-score <= rule.score_tolerance for score,_,_ in leaders[1:]),
        'required_confirmations': rule.confirmations,
        'observed_confirmations': confirmations(leaders[0][1]),
    }


def operator_decisions(rows, policy):
    display = []
    for score, candidate, copies in rows:
        result = render(candidate)
        checks = confirmations(candidate)
        if score < policy.minimum:
            decision = 'LOW_CONFIDENCE'
        elif checks < policy.confirmations:
            decision = 'MANUAL_VERIFICATION'
        elif copies>1:
            decision = 'MULTIPLE_REPORTS'
        else:
            decision = 'READY_FOR_REVIEW'
        result['acceptance_strength'] = round(score,7)
        result['supporting_entries'] = copies
        result['position'] = len(display)+1
        result['verification_code'] = decision
        display.append(result)
    return display


def decide(snapshot, request, cohort, entries, limit, rule):
    leaders = distinct(entries, rule.identity_field, rule.pool_cap)
    if not leaders:
        return {'items': [], 'decision': 'EMPTY_CANDIDATES'}
    if leaders[0][0] < rule.minimum:
        return {'items': [], 'decision': 'INSUFFICIENT_CONFIDENCE', 'observed': round(leaders[0][0], 7)}
    gap = leaders[0][0] - leaders[1][0] if len(leaders) > 1 else None
    review = confidence_review(leaders,gap,rule)
    manual = gap is not None and gap < rule.gap or review['observed_confirmations'] < rule.confirmations
    decision = 'NEEDS_REVIEW' if manual else 'SUGGESTED'
    items = operator_decisions(leaders[:limit],rule)
    groups = sorted({entry['group'] for entry in items})
    review['available_groups'] = groups
    review['sample_size'] = sum(leaders[i][2] for i in range(min(limit,len(leaders))))
    return {'items':items,'decision':decision,'margin':review['gap_spread'],'verification':review}
