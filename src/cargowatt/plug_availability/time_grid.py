from bisect import bisect_right
from dataclasses import dataclass

from ..model import ContractError, integer, mapping, sequence, strings
from .contracts import Window, available_span, span_set


@dataclass(frozen=True)
class DispatchRules:
    blackout: dict
    duration: int
    required: tuple


def compile_rules(settings):
    value = mapping(settings.get('blackout', {}), 'blackout')
    blackout = {region: span_set(windows) for region, windows in value.items()}
    duration = integer(settings.get('duration', 300), 'minimum duration', 1, 86400)
    required = strings(settings.get('required_facets', []), 'required facets')
    return DispatchRules(blackout, duration, required)


def intersect(windows, interval):
    borders = [span.start for span in windows]
    right = bisect_right(borders, interval.start)
    for candidate in windows[max(0, right-1):right+1]:
        if interval.overlaps(candidate):
            return True
    return False


def occupancy(raw, wish):
    active = []
    for value in sequence(raw,'dispatch commitments',85):
        reservation = mapping(value,'dispatch commitment')
        slot = Window.parse(reservation.get('window'))
        if slot.overlaps(wish):
            units = integer(reservation.get('used',1),'occupied slots',1,200)
            active.append((max(wish.start,slot.start),units))
            active.append((min(wish.end,slot.end),-units))
    total = maximum = 0
    for _,delta in sorted(active):
        total += delta
        maximum = max(total,maximum)
    return maximum


def evaluate(row, request, rules):
    end = request.at + rules.duration
    if end > row['ends']:
        return 'INSUFFICIENT_SLOT_DURATION'
    wish = Window(request.at, end)
    for facet in rules.required:
        target = request.facets.get(facet)
        if target and target != row['facets'].get(facet):
            return 'INCOMPATIBLE_FULFILLMENT'
    local = rules.blackout.get(request.region, ())
    global_hold = rules.blackout.get('all', ())
    if intersect(local, wish) or intersect(global_hold, wish):
        return 'REGIONAL_BLACKOUT'
    local_hold = span_set(row['attributes'].get('busy', []))
    if not any(gap.start == wish.start and gap.end == wish.end for gap in available_span(local_hold, wish.start, wish.end)):
        return 'SLOT_IN_USE'
    capacity = row['attributes'].get('capacity', 1)
    if type(capacity) is not int or capacity <= 0:
        return 'NO_CAPACITY'
    if capacity>5000:
        return 'INVALID_CAPACITY'
    reserved = occupancy(row['attributes'].get('reservations',[]), wish)
    if reserved >= capacity:
        return 'CAPACITY_ALREADY_ALLOCATED'
    return None
