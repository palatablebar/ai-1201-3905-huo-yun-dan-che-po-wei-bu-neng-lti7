"""车队配额的纯领域规则：电量构成、上限解析、占位汇总与裁决状态机。

本模块不依赖 SQLite，输入都是普通 dict / Candidate，便于单测与直接复用。
"""

from collections import Counter
from dataclasses import replace
from decimal import Decimal, ROUND_CEILING
from typing import Mapping

from ..model import ContractError, integer, mapping, sequence
from ..energy_reservations.service import settings as operation_settings
from .contracts import (
    Caps,
    EnergyNeed,
    Occupancy,
    QuotaPlan,
    QuotaSettings,
    QuotaSlot,
    REASON_ALLOCATED,
    REASON_DOWNGRADED,
    REASON_NO_CANDIDATE,
    REASON_NEUTRAL,
    REASON_REASSIGNED,
    REASON_REJECTED,
    FLEET_BLOCKED,
    GLOBAL_BLOCKED,
    RESERVE_BLOCKED,
    INVALID_QUOTA_CONFIG,
    MODE_ALLOCATED,
    MODE_DOWNGRADED,
    MODE_NEUTRAL,
    MODE_REASSIGNED,
    MODE_REJECTED,
    MODE_UNAVAILABLE,
    STATE_BLOCKED,
    STATE_DOWNGRADE,
    STATE_FIT,
    OVERFLOW_DOWNGRADE,
    OVERFLOW_REJECT,
)

# 行内 fleet_quota 中不属于车队名的保留键。
UNLISTED_KEY = 'unlisted'
GLOBAL_KEYS = frozenset({'global', 'station', 'total', 'global_limit', 'station_limit', 'site_total'})
POLICY_BLOCK_KEYS = frozenset({'enabled', 'reserve_ratio', 'max_dwell', 'efficiency', 'reserve',
                               'upper_watt_hours', 'count_holds', 'count_dispatched',
                               'reserve_overflow', 'reassign', 'ranking', 'unlisted_limit',
                               'global_limit', 'stations', 'fleets'})


def validate_policy(policy):
    """发布期校验配额策略；返回不可变 QuotaSettings。"""
    return load_settings(policy)


def load_settings(policy, overrides=None):
    policy = mapping(policy or {}, 'policy')
    block = policy.get('fleet_quota')
    if block is None:
        block = policy.get('quota', {})
    block = mapping(block, 'fleet_quota policy')
    unknown = set(block) - POLICY_BLOCK_KEYS
    # 站点表内部允许任意站点键；顶层未知键直接拒绝，避免拼错策略被静默忽略。
    if unknown:
        raise ContractError('fleet_quota', f'UNKNOWN_POLICY_KEY:{sorted(unknown)[0]}')

    operation = operation_settings(policy)
    ratio_source = block.get('reserve_ratio', operation.required_reserve)
    if isinstance(ratio_source, Decimal):
        ratio = ratio_source
    elif isinstance(ratio_source, bool):
        raise ContractError('reserve_ratio', 'INVALID_NUMBER')
    elif isinstance(ratio_source, (int, float, str)):
        try:
            ratio = Decimal(str(ratio_source))
        except Exception:
            raise ContractError('reserve_ratio', 'INVALID_NUMBER') from None
    else:
        raise ContractError('reserve_ratio', 'INVALID_NUMBER')
    if not (Decimal(0) <= ratio <= Decimal(1)) or not ratio.is_finite():
        raise ContractError('reserve_ratio', 'INVALID_NUMBER')

    enabled = block.get('enabled', True)
    if type(enabled) is not bool:
        raise ContractError('enabled: BOOLEAN_REQUIRED')
    count_holds = block.get('count_holds', True)
    if type(count_holds) is not bool:
        raise ContractError('count_holds: BOOLEAN_REQUIRED')
    count_dispatched = block.get('count_dispatched', True)
    if type(count_dispatched) is not bool:
        raise ContractError('count_dispatched: BOOLEAN_REQUIRED')
    reassign = block.get('reassign', True)
    if type(reassign) is not bool:
        raise ContractError('reassign: BOOLEAN_REQUIRED')

    overflow = block.get('reserve_overflow', OVERFLOW_DOWNGRADE)
    if overflow not in (OVERFLOW_REJECT, OVERFLOW_DOWNGRADE):
        raise ContractError('reserve_overflow', 'INVALID_MODE')
    ranking = block.get('ranking', 'quota_aware')
    if ranking not in ('quota_aware', 'score_only'):
        raise ContractError('ranking', 'INVALID_MODE')

    unlisted = integer(block.get('unlisted_limit', 30000), 'unlisted fleet limit', 0, 10_000_000)
    global_raw = block.get('global_limit')
    global_limit = None if global_raw is None else integer(global_raw, 'global quota limit', 0, 100_000_000)

    stations = block.get('stations', {})
    if stations is not None:
        stations = mapping(stations, 'quota stations')
        if len(stations) > 500:
            raise ContractError('quota stations', 'TOO_MANY_KEYS')
        for station_id, rule in stations.items():
            if not isinstance(station_id, str) or not station_id:
                raise ContractError('quota station', 'INVALID_IDENTIFIER')
            mapping(rule, f'quota station {station_id}')

    settings = QuotaSettings(
        enabled=enabled,
        reserve_ratio=ratio,
        max_energy=operation.maximum_energy,
        count_holds=count_holds,
        count_dispatched=count_dispatched,
        reserve_overflow=overflow,
        reassign=reassign,
        ranking=ranking,
        unlisted_limit=unlisted,
        global_limit=global_limit,
        station_rules=stations or {},
    )
    if overrides:
        settings = settings.override(overrides)
    return settings


def parse_wh(value, label, minimum, maximum):
    """解析电量：兼容 JSON 字符串（样本契约）与直接构造的 int。"""
    if isinstance(value, bool):
        raise ContractError(label, 'INVALID_INTEGER')
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and value.isdecimal() and len(value) <= 7:
        parsed = int(value)
    else:
        raise ContractError(label, 'BAD_ENERGY_REQUEST')
    return integer(parsed, label, minimum, maximum)


def request_overrides(request):
    """从 Request 的结构化 quota 覆盖与 facets 中提取单次裁决覆盖。"""
    overrides = {}
    raw = getattr(request, 'quota', None) or {}
    if isinstance(raw, Mapping):
        if raw.get('reserve_overflow') in (OVERFLOW_REJECT, OVERFLOW_DOWNGRADE):
            overrides['reserve_overflow'] = raw['reserve_overflow']
        if type(raw.get('reassign')) is bool:
            overrides['reassign'] = raw['reassign']
        if type(raw.get('enabled')) is bool:
            overrides['enabled'] = raw['enabled']
        if raw.get('reserve_ratio') is not None:
            overrides['reserve_ratio'] = raw['reserve_ratio']
    facet_overflow = request.facets.get('reserve_overflow')
    if facet_overflow in (OVERFLOW_REJECT, OVERFLOW_DOWNGRADE):
        overrides['reserve_overflow'] = facet_overflow
    return overrides


def fleet_name_of(request):
    fleet = request.facets.get('fleet') or getattr(request, 'fleet', '') or ''
    return str(fleet).strip()


def energy_need(request, settings):
    """计算申请量 + 电池保底构成；没有电量意图时返回 None。"""
    facets = request.facets
    raw_required = facets.get('watt_hours')
    if raw_required is None or raw_required == '':
        return None
    required = parse_wh(raw_required, 'requested watt hours', 1, settings.max_energy)
    pack = parse_wh(facets.get('pack_size', str(settings.max_energy)), 'pack size', 1, settings.max_energy)
    current = parse_wh(facets.get('current_wh', '1'), 'current_wh', 1, pack)
    if current + required > pack:
        # 与 M7 的 PACK_CAPACITY_EXCEEDED 同一硬约束；M7 仍会先行拦截。
        raise ContractError('watt_hours', 'PACK_CAPACITY_EXCEEDED')

    reserve_raw = facets.get('reserve_wh')
    if reserve_raw is not None and reserve_raw != '':
        reserve_level = parse_wh(reserve_raw, 'reserve_wh', 0, pack)
    else:
        reserve_level = int((Decimal(pack) * settings.reserve_ratio).to_integral_value(rounding=ROUND_CEILING))
    reserve_topup = max(0, reserve_level - current)
    total = max(required, reserve_topup)
    return EnergyNeed(
        requested_wh=required,
        pack_wh=pack,
        current_wh=current,
        reserve_level_wh=reserve_level,
        reserve_topup_wh=reserve_topup,
        total_wh=total,
        reserve_dominates=reserve_topup > required,
    )


def station_id_of(row):
    """站点身份：显式站点字段优先，其次去重实体 entity，最后退回泊位键。"""
    attrs = row.get('attributes', {}) if isinstance(row, Mapping) else {}
    for key in ('station', 'station_id', 'station_code', 'site', 'site_id'):
        value = attrs.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    entity = attrs.get('entity')
    if isinstance(entity, str) and entity.strip():
        return entity.strip()
    return str(row.get('key', 'unknown'))


def _station_policy_rule(settings, station):
    rules = settings.station_rules
    rule = rules.get(station)
    if rule is None:
        # 容忍站点键的大小写/连字符差异时不做模糊匹配，避免错配配额。
        return {}
    return mapping(rule, f'quota station {station}')


def _cap_int(value, label):
    if value is None:
        return None
    return integer(value, label, 0, 100_000_000)


def resolve_caps(row, settings, station, fleet):
    """合并行内 ``attributes.fleet_quota`` 与发布策略中的站点配额。

    行内登记是站点上报的一手配额，策略是运营发布的统一限制；同一上限两者
    都声明时取更紧（min），保证“同步生效”不出现双源放宽。
    """
    attrs = row.get('attributes', {}) if isinstance(row, Mapping) else {}
    raw_rules = attrs.get('fleet_quota', {})
    if raw_rules is None:
        raw_rules = {}
    row_rules = mapping(raw_rules, 'fleet quota')
    policy_rule = _station_policy_rule(settings, station)
    policy_fleets = policy_rule.get('fleets', {})
    if policy_fleets is not None:
        policy_fleets = mapping(policy_fleets, 'station fleet quotas')

    sources = []

    def merge(primary_row, primary_policy, default=None, *, label):
        values = []
        if primary_row is not None:
            values.append((_cap_int(primary_row, label), 'row'))
        if primary_policy is not None:
            values.append((_cap_int(primary_policy, label), 'policy'))
        if not values:
            return default, sources
        cap = min(value for value, _ in values)
        sources.extend(source for _, source in values)
        return cap, sources

    named = bool(fleet)
    # 车队专属上限：行内 fleet_quota[fleet] → 策略 stations[station].fleets[fleet]
    row_fleet = row_rules.get(fleet) if named else None
    policy_fleet = policy_fleets.get(fleet) if named else None
    if row_fleet is None and policy_fleet is None:
        # 未列名车队：行内 unlisted → 策略 unlisted → 策略默认 unlisted_limit
        fleet_cap, _ = merge(row_rules.get(UNLISTED_KEY), policy_rule.get(UNLISTED_KEY),
                             default=settings.unlisted_limit, label='unlisted fleet cap')
        unlisted_cap = fleet_cap
        named = False
    else:
        fleet_cap, _ = merge(row_fleet, policy_fleet, default=None, label='fleet-specific cap')
        unlisted_cap, _ = merge(row_rules.get(UNLISTED_KEY), policy_rule.get(UNLISTED_KEY),
                                default=settings.unlisted_limit, label='unlisted fleet cap')

    row_global = next((row_rules[key] for key in GLOBAL_KEYS if key in row_rules), None)
    policy_global = policy_rule.get('global', policy_rule.get('global_limit'))
    global_cap, _ = merge(row_global, policy_global, default=settings.global_limit, label='global quota cap')

    return Caps(fleet_cap=fleet_cap, named_fleet=named, unlisted_cap=unlisted_cap,
                global_cap=global_cap, sources=tuple(dict.fromkeys(sources)))


def station_holds(rows, station, connector, at):
    """汇总同站点所有行的在途占位 ``energy_holds``。

    与 M7 ``station_balance`` 同口径：半开过期判定、connector 过滤、
    同一 booking 令牌跨块/跨行取最大电量去重。
    """
    tokens = {}
    untokenized = 0
    for row in rows:
        if station_id_of(row) != station:
            continue
        attrs = row.get('attributes', {}) if isinstance(row, Mapping) else {}
        for raw in sequence(attrs.get('energy_holds', []), 'pending energy holds', 60):
            block = mapping(raw, 'active reservation')
            if connector and block.get('connector') not in (None, connector):
                continue
            expiry = integer(block.get('until'), 'reservation expiry')
            if at >= expiry:
                continue
            wattage = integer(block.get('watt_hours'), 'held watt-hours', 0, 25000)
            token = block.get('booking')
            if token is None:
                untokenized += wattage
            else:
                tokens[token] = max(tokens.get(token, 0), wattage)
    return untokenized + sum(tokens.values())


def build_occupancy(commitments, holds_by_station, settings):
    """把未闭环已派电量与在途占位聚合成 (fleet_used, global_used, holds) 映射。"""
    fleet_used = Counter()
    global_used = Counter()
    for item in commitments:
        if not settings.count_dispatched:
            continue
        fleet_used[(item.station, item.fleet or '')] += item.wh
        global_used[item.station] += item.wh
    holds = {station: (wh if settings.count_holds else 0) for station, wh in holds_by_station.items()}
    return fleet_used, global_used, holds


def evaluate_slot(candidate, settings, need, fleet, connector, at, rows_by_station,
                  fleet_used, global_used, holds_by_station, rank):
    row = candidate.row
    station = station_id_of(row)
    try:
        caps = resolve_caps(row, settings, station, fleet)
    except ContractError as error:
        return QuotaSlot(
            key=candidate.key, station=station, fleet=fleet, score=candidate.score,
            revision=row.get('revision', 1), caps=Caps(None, bool(fleet), settings.unlisted_limit,
                                                      settings.global_limit),
            occupancy=Occupancy(), fleet_remaining=None, global_remaining=None,
            full_fits=False, requested_fits=False, state=STATE_BLOCKED,
            reason=INVALID_QUOTA_CONFIG, rank=rank, error=str(error),
        )

    holds_wh = holds_by_station.get(station, 0)
    dispatched_fleet = fleet_used.get((station, fleet or ''), 0)
    dispatched_station = global_used.get(station, 0)
    occupancy = Occupancy(dispatched_wh=dispatched_station, holds_wh=holds_wh)

    # 车队维度把同站在途占位也计入保守占用（与 M7 既有口径一致）；
    # 全局维度汇总所有车队的未闭环派电量再加在途占位。
    fleet_remaining = None if caps.fleet_cap is None else caps.fleet_cap - dispatched_fleet - holds_wh
    global_remaining = None if caps.global_cap is None else caps.global_cap - dispatched_station - holds_wh

    def fits(amount, remaining):
        return remaining is None or amount <= remaining

    full_fits = fits(need.total_wh, fleet_remaining) and fits(need.total_wh, global_remaining)
    requested_fits = (fits(need.requested_wh, fleet_remaining)
                      and fits(need.requested_wh, global_remaining))

    if full_fits:
        state, reason = STATE_FIT, REASON_ALLOCATED
    elif requested_fits and need.reserve_dominates:
        state, reason = STATE_DOWNGRADE, RESERVE_BLOCKED
    else:
        state = STATE_BLOCKED
        fleet_binds = fleet_remaining is not None and need.total_wh > fleet_remaining
        global_binds = global_remaining is not None and need.total_wh > global_remaining
        if fleet_binds:
            reason = FLEET_BLOCKED
        elif global_binds:
            reason = GLOBAL_BLOCKED
        else:
            # 上限为 0 或配置异常时的兜底原因。
            reason = FLEET_BLOCKED if caps.fleet_cap is not None else GLOBAL_BLOCKED
    return QuotaSlot(
        key=candidate.key, station=station, fleet=fleet, score=candidate.score,
        revision=row.get('revision', 1), caps=caps, occupancy=occupancy,
        fleet_remaining=fleet_remaining, global_remaining=global_remaining,
        full_fits=full_fits, requested_fits=requested_fits, state=state, reason=reason, rank=rank,
    )


def quota_aware_order(slots):
    """联动排位：可全额满足者优先，其次可降档满足者，最后被配额阻断者；
    同档内保持推荐得分顺序（得分已在进入本模块前算定）。"""
    order = {STATE_FIT: 0, STATE_DOWNGRADE: 1, STATE_BLOCKED: 2}
    return sorted(slots, key=lambda slot: (order[slot.state], -slot.score, -slot.revision, slot.key))


def _denial_counter(slots):
    counts = Counter()
    for slot in slots:
        if slot.state == STATE_BLOCKED:
            counts[slot.reason] += 1
        elif slot.state == STATE_DOWNGRADE:
            counts[RESERVE_BLOCKED] += 1
    return counts


def build_plan(*, run, epoch, at, request, settings, need, candidates, commitments, rows):
    """按“首选排位 → 超额改派 → 保底降档/明确拒单”的状态机产出裁决。"""
    fleet = fleet_name_of(request) or 'unlisted'
    connector = request.facets.get('connector', '') or ''

    if not settings.enabled:
        return QuotaPlan(mode=MODE_NEUTRAL, reason=REASON_NEUTRAL, run=run, epoch=epoch, at=at,
                         fleet=fleet, connector=connector, settings=settings, need=need,
                         message='配额策略未启用')
    if need is None:
        return QuotaPlan(mode=MODE_NEUTRAL, reason=REASON_NEUTRAL, run=run, epoch=epoch, at=at,
                         fleet=fleet, connector=connector, settings=settings, need=None,
                         message='请求未携带电量申请，配额余额保持不变')

    # 候选顺序沿用推荐排位（得分、修订、键的字典序），与 dock_choice 的 canonical_order 一致。
    ordered = sorted(candidates, key=lambda c: (-c.score, -c.row.get('revision', 1), c.key))
    if not ordered:
        return QuotaPlan(mode=MODE_UNAVAILABLE, reason=REASON_NO_CANDIDATE, run=run, epoch=epoch, at=at,
                         fleet=fleet, connector=connector, settings=settings, need=need,
                         message='没有通过接口/驻留校验的候选泊位，配额裁决不产生占位')

    station_ids = {station_id_of(candidate.row) for candidate in ordered}
    holds_by_station = {
        station: station_holds(rows, station, connector, at)
        for station in station_ids
    }
    fleet_used, global_used, holds_map = build_occupancy(commitments, holds_by_station, settings)

    slots = tuple(
        evaluate_slot(candidate, settings, need, fleet, connector, at, rows,
                      fleet_used, global_used, holds_map, rank=index + 1)
        for index, candidate in enumerate(ordered)
    )
    preferred = slots[0]
    denials = dict(_denial_counter(slots))

    def plan(mode, reason, chosen, *, committed, shortfall=0, message=''):
        return QuotaPlan(
            mode=mode, reason=reason, run=run, epoch=epoch, at=at, fleet=fleet, connector=connector,
            settings=settings, need=need, slots=slots,
            chosen_key=chosen.key if chosen else None,
            chosen_station=chosen.station if chosen else None,
            preferred_key=preferred.key,
            committed_wh=committed, reserve_shortfall_wh=shortfall,
            denials=denials, message=message,
        )

    full_slots = [slot for slot in slots if slot.state == STATE_FIT]
    search_pool = slots if settings.reassign else slots[:1]
    full_choice = next((slot for slot in search_pool if slot.state == STATE_FIT), None)

    if full_choice is not None:
        if full_choice.key == preferred.key:
            return plan(MODE_ALLOCATED, REASON_ALLOCATED, full_choice, committed=need.total_wh,
                        message='首选站点配额可同时覆盖申请量与电池保底')
        return plan(MODE_REASSIGNED, REASON_REASSIGNED, full_choice, committed=need.total_wh,
                    message=f'首选 {preferred.key} 配额不足，按推荐排位改派至 {full_choice.key}')

    # 全额（含保底）无处可放：尝试“只保申请量”的降档。
    downgrade_pool = [slot for slot in search_pool if slot.state == STATE_DOWNGRADE]
    if downgrade_pool and settings.reserve_overflow == OVERFLOW_DOWNGRADE:
        chosen = downgrade_pool[0]
        shortfall = max(0, need.total_wh - need.requested_wh)
        return plan(MODE_DOWNGRADED, REASON_DOWNGRADED, chosen, committed=need.requested_wh,
                    shortfall=shortfall,
                    message=(f'申请量 {need.requested_wh}Wh 可入配额，保底叠加后缺 {shortfall}Wh；'
                             f'降档为仅充申请量并显式标注保底缺口'))

    # 明确拒单：配置要求拒单，或连申请量都没有站点能容纳。
    reason = RESERVE_BLOCKED if any(slot.state == STATE_DOWNGRADE for slot in slots) else preferred.reason
    message = ('配额不足以覆盖申请量或电池保底，已明确拒单（可改派站点同样无余额）'
               if reason == RESERVE_BLOCKED else
               f'所有候选站点配额均不足（首选原因 {preferred.reason}），已明确拒单')
    return plan(MODE_REJECTED, REASON_REJECTED, None, committed=0,
                message=message)


def annotate_candidates(candidates, plan):
    """把配额裁决联动到候选信号与证据：

    - 全额满足/降档候选保持原得分；
    - 被配额阻断的候选信号置 0，使其在 dock_choice 的 floor 过滤中出局，
      实现“配额约束联动排位”；
    - 每个候选附带 ``quota_check`` 证据与余额快照，便于回执追溯。
    """
    verdict_by_key = {slot.key: slot for slot in plan.slots}
    annotated = []
    for candidate in candidates:
        slot = verdict_by_key.get(candidate.key)
        if slot is None or plan.mode in (MODE_NEUTRAL, MODE_UNAVAILABLE):
            annotated.append(candidate)
            continue
        evidence = (*candidate.evidence, {
            'type': 'quota_check',
            'station': slot.station,
            'fleet': slot.fleet,
            'state': slot.state,
            'reason': slot.reason,
            'full_fits': slot.full_fits,
            'requested_fits': slot.requested_fits,
            'fleet_remaining_wh': slot.fleet_remaining,
            'global_remaining_wh': slot.global_remaining,
            'rank': slot.rank,
        })
        factor = 0.0 if slot.state == STATE_BLOCKED and plan.settings.ranking == 'quota_aware' else 1.0
        annotated.append(replace(candidate, signal=candidate.signal * factor, evidence=evidence))
    return annotated
