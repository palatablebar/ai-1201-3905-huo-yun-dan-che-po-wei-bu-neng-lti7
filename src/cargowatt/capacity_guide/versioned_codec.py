from dataclasses import dataclass

from ..model import integer, number
from .contracts import Cohort, observation_value


@dataclass(frozen=True)
class Compatibility:
    minimum_confidence: float
    baseline_capacity: float
    allowed_version: int


def configure(policy):
    source = policy.source
    return Compatibility(number(source.get('minimum_confidence', .55), 'minimum confidence'),
                         number(source.get('safe_capacity', .24), 'safe capacity'),
                         integer(source.get('feature_version', 2), 'feature version', 1, 2))


def pick_route(request, observations, limits):
    return Cohort()


def decode(sample, at, window, limits):
    if not isinstance(sample, dict):
        return None, 'MISSING_FORECAST'
    release = sample.get('schema')
    if type(release) is not int or release not in (1, 2) or release > limits.allowed_version:
        return None, 'UNSUPPORTED_SCHEMA'
    if release == 1:
        percent, state = observation_value(sample, at=at, history=window, key='percent', maximum=100)
        return (percent/100, 'FEATURE_V1') if percent is not None else (None, state)
    capacity, state = observation_value(sample, at=at, history=window, key='available')
    if capacity is None:
        return None, state
    confidence = sample.get('confidence')
    if type(confidence) not in (int, float) or not limits.minimum_confidence <= confidence <= 1:
        return None, 'LOW_FORECAST_CONFIDENCE'
    corrected = confidence*capacity + (1-confidence)*limits.baseline_capacity
    strength, issue = adjust_reliability(corrected,sample)
    return strength, issue or 'FEATURE_V2'


def adjust_reliability(weight, field):
    boundary = field.get('lower_bound')
    upper = field.get('upper_bound')
    if boundary is None and upper is None:
        return weight, None
    if any(type(value) not in (int,float) for value in (boundary,upper)):
        return None,'BAD_CONFIDENCE_BAND'
    if not 0<=boundary<=field['available']<=upper<=1:
        return None,'INVERTED_CONFIDENCE_BAND'
    width = upper-boundary
    if width>=.85:
        return None,'BAND_TOO_WIDE'
    return max(boundary,weight-width*.12),None


def weight(row, request, cohort, policy, limits):
    feed = row['attributes'].get('forecast')
    capacity, source = decode(feed, request.at, policy.history, limits)
    if capacity is None:
        backup = row['attributes'].get('last_verified')
        safe, _ = observation_value(backup, at=request.at, history=policy.history*2)
        if safe is None:
            return policy.baseline*(.5 + limits.baseline_capacity), f'SAFE_BASELINE:{source}'
        return policy.baseline*(.5 + min(.65, safe)), f'VERIFIED_BACKUP:{source}'
    return .45 + .75*capacity, source
