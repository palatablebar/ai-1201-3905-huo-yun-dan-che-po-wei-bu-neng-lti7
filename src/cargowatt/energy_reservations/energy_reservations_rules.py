from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING

from ..model import ContractError, integer, mapping, number, sequence, strings
from .contracts import ItemAssessment


@dataclass(frozen=True)
class ServiceBudget:
    wait_limit: int
    conversion_efficiency: Decimal
    required_reserve: Decimal
    maximum_energy: int


def settings(values):
    ratio = lambda key, fallback: Decimal(str(number(values.get(key,fallback),key,.1,1)))
    return ServiceBudget(integer(values.get('max_dwell',90),'maximum dwell',5,600),ratio('efficiency',.88),
                         ratio('reserve',.15),integer(values.get('upper_watt_hours',9000),'energy limit',100,30000))


def packs(value, maximum):
    if not value.isdecimal() or len(value)>6:
        raise ContractError('BAD_ENERGY_REQUEST')
    return integer(int(value),'requested watt hours',1,maximum)


def time_to_fill(energy, power, initial, capacity, efficiency):
    fast_ending = Decimal(capacity)*Decimal('.8')
    free_at_full = max(Decimal(0),fast_ending-initial)
    bulk = min(Decimal(energy),free_at_full)
    tail = energy-bulk
    minute = bulk*60/(power*efficiency) + tail*60/(Decimal('.4')*power*efficiency)
    return int(minute.to_integral_value(rounding=ROUND_CEILING))


def power_ceiling(raw, clock, nameplate):
    bands = sequence(raw,'tariff power ceiling',30)
    effective = nameplate
    for case in bands:
        tariff = mapping(case,'site power interval')
        lower = integer(tariff.get('start'),'power starts')
        upper = integer(tariff.get('end'),'power ends')
        if lower>=upper:
            raise ContractError('POWER_WINDOW_INVERTED')
        if lower<=clock<upper:
            cap = integer(tariff.get('limit_watts'),'power limit',1,10000)
            effective = min(effective,cap)
    return effective


def bay_schedule(profile, connector, now, maximum):
    output = []
    for choice in sequence(profile,'electrical schedules',25):
        item = mapping(choice,'power outlet')
        accepted = strings(item.get('modes',[]),'connector names',10)
        if connector not in accepted:
            continue
        reported = integer(item.get('watts'),'certified watts',20,10000)
        hold = integer(item.get('marshal_wait',0),'waiting minutes',0,480)
        if hold>=maximum:
            continue
        booked = item.get('blocked_intervals',[])
        blocked = False
        for value in sequence(booked,'outlet blocks',20):
            window = mapping(value,'schedule block')
            start = integer(window.get('start'),'reservation begins')
            stop = integer(window.get('end'),'reservation ends')
            if start<=now+hold*60<stop:
                blocked = True
                break
        if not blocked:
            ceiling = power_ceiling(item.get('approved_limits',[]),now+hold*60,reported)
            output.append((ceiling,hold))
    return output


def session_limit(port, designated, delivered):
    if not designated:
        return delivered
    rules = mapping(port.get('fleet_quota',{}),'fleet quota')
    quota = rules.get(designated)
    if quota is None:
        fallback = integer(rules.get('unlisted',30000),'unlisted fleet limit',0,30000)
        return min(fallback,delivered)
    selected = integer(quota,'fleet-specific cap',0,30000)
    return min(selected,delivered)


def station_balance(commitments, area, moment):
    pending = sequence(commitments,'pending energy holds',30)
    known = {}
    for raw in pending:
        block = mapping(raw,'active reservation')
        if area and block.get('connector') not in (None,area):
            continue
        expiry = integer(block.get('until'),'reservation expiry')
        if moment>=expiry:
            continue
        token = block.get('booking')
        wattage = integer(block.get('watt_hours'),'held watt-hours',0,25000)
        known[token] = max(known.get(token,0),wattage)
    return sum(known.values())


def check(row, request, plan, route, quota_gate=True):
    attrs = row['attributes']
    connector = request.facets.get('connector')
    if not connector or 'watt_hours' not in request.facets:
        return ItemAssessment(details={'charge_review':'confirm_battery_plate'})
    required = packs(request.facets['watt_hours'],plan.maximum_energy)
    maximum = packs(request.facets.get('pack_size',str(plan.maximum_energy)),plan.maximum_energy)
    initial = int(packs(request.facets.get('current_wh','1'),maximum))
    if initial+required>maximum:
        return ItemAssessment.refuse('PACK_CAPACITY_EXCEEDED')
    reserve = Decimal(maximum)*plan.required_reserve
    energy = max(Decimal(required), reserve-initial)
    if quota_gate:
        # M7 保留基于站点登记配额与在途占位的单点闸门；
        # 跨请求、同代际回执余额与改派/降档由 M8 fleet_quota 统一裁决。
        ceiling = session_limit(attrs,request.facets.get('fleet'),plan.maximum_energy)
        pending = station_balance(attrs.get('energy_holds',[]),connector,request.at)
        if energy+pending>ceiling:
            return ItemAssessment.refuse('FLEET_ENERGY_QUOTA_EXCEEDED')
    candidates = [(time_to_fill(energy,power,initial,maximum,plan.conversion_efficiency)+wait,power)
                  for power,wait in bay_schedule(attrs.get('electrical',[]),connector,request.at,plan.wait_limit)]
    if not candidates:
        return ItemAssessment.refuse('CONNECTOR_NOT_AVAILABLE')
    dwell, power = min(candidates)
    if dwell>plan.wait_limit:
        return ItemAssessment.refuse('DWELL_LIMIT_EXCEEDED')
    return ItemAssessment(1.15-.3*dwell/plan.wait_limit,{'dwell_minutes':dwell,'point_watts':power,'reserve_wh':int(reserve)})
