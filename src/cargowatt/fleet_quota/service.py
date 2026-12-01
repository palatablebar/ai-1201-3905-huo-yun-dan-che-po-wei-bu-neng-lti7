"""M8 车队补能配额服务。

把发布策略、当前代际的推荐/回执台账与候选排位连接起来，产出：

1. 每个候选站点的配额余额视图（车队上限 + 站点全局占位 + 在途占位）；
2. 全额分配 / 超额改派 / 保底降档 / 明确拒单 的裁决计划；
3. 联动排位后的候选信号与回执展示字段。

``Desk.find`` 在 M7 驻留校验之后、M5 排序出条之前调用 :func:`plan_for`，
裁决计划随决策一起写入 ``trace``，下一次同代际请求即可把未闭环已派电量
计入余额。
"""

from collections import Counter

from ..model import ContractError, mapping
from .contracts import QuotaPlan, MODE_UNAVAILABLE
from .ledger import QuotaJournal
from .rules import (
    annotate_candidates,
    build_plan,
    load_settings,
    request_overrides,
    energy_need,
    fleet_name_of,
    validate_policy,
)


def validate(policy):
    """发布管线调用：校验配额策略并返回设置对象。"""
    return validate_policy(policy)


class FleetQuotaService:
    def __init__(self, receipts):
        self.receipts = receipts
        self.journal = QuotaJournal(receipts)

    def settings(self, snapshot, request=None):
        overrides = request_overrides(request) if request is not None else None
        return load_settings(snapshot.policy, overrides)

    def evaluate(self, snapshot, request, candidates, run=''):
        settings = self.settings(snapshot, request)
        need = None
        energy_error = ''
        if settings.enabled:
            try:
                need = energy_need(request, settings)
            except ContractError as error:
                # 电量字段本身不合法或超出电池容量时，M7 已按候选记入
                # INVALID_OPERATION_FIELDS / PACK_CAPACITY_EXCEEDED；
                # 配额层不再抛断整条推荐，返回不可裁决视图即可。
                energy_error = str(error)
        commitments = self.journal.open_commitments(snapshot.epoch) if settings.count_dispatched else []
        if need is None and energy_error:
            plan = QuotaPlan(
                mode=MODE_UNAVAILABLE, reason='INVALID_ENERGY_REQUEST',
                run=run or (request.request_id or ''), epoch=snapshot.epoch, at=request.at,
                fleet=fleet_name_of(request) or 'unlisted',
                connector=request.facets.get('connector', '') or '',
                settings=settings, need=None, slots=(), denials={},
                message=f'电量申请无法核算：{energy_error}')
            return QuotaOutcome(plan=plan, plan_dict=plan.as_dict(), candidates=candidates,
                                denials=Counter())
        plan = build_plan(
            run=run or (request.request_id or ''),
            epoch=snapshot.epoch,
            at=request.at,
            request=request,
            settings=settings,
            need=need,
            candidates=tuple(candidates),
            commitments=commitments,
            rows=list(snapshot.rows.values()),
        )
        annotated = annotate_candidates(candidates, plan)
        return QuotaOutcome(plan=plan, plan_dict=plan.as_dict(), candidates=annotated,
                            denials=Counter(plan.denials))

    # 语义别名，便于不同调用习惯。
    allocate = evaluate
    assess = evaluate


# 常见命名别名，方便按模块习惯导入。
QuotaService = FleetQuotaService
QuotaAllocator = FleetQuotaService


class QuotaOutcome:
    def __init__(self, plan, plan_dict, candidates, denials):
        self.plan: QuotaPlan = plan
        self.plan_dict = plan_dict
        self.candidates = list(candidates)
        self.denials = denials

    @property
    def mode(self):
        return self.plan.mode


def plan_for(snapshot, request, candidates, receipts, run=''):
    """Desk 管线使用的函数入口。"""
    return FleetQuotaService(receipts).evaluate(snapshot, request, candidates, run)


def allocate(snapshot, request, candidates, receipts, run=''):
    """:func:`plan_for` 的语义别名。"""
    return plan_for(snapshot, request, candidates, receipts, run)


def journal_balances(receipts, epoch):
    return QuotaJournal(receipts).balances(epoch)


def decorate_result(result, outcome):
    """把配额裁决贴到 dock_choice 的最终展示条目上，并落实改派/降档的显式标记。

    只做展示层对齐：不改变 selection_metrics 的集合与均值（指标在排序阶段
    已按配额联动后的候选集合算定）。
    """
    plan = outcome.plan
    view_by_key = {slot['key']: slot for slot in outcome.plan_dict['ranking']}
    items = result.get('items', [])

    for item in items:
        view = view_by_key.get(item['key'])
        if view is not None:
            item['quota'] = {
                'station': view['station'],
                'fleet': view['fleet'],
                'state': view['state'],
                'reason': view['reason'],
                'full_fits': view['full_fits'],
                'requested_fits': view['requested_fits'],
                'fleet_remaining_wh': view['fleet_remaining'],
                'global_remaining_wh': view['global_remaining'],
                'caps': view['caps'],
                'occupancy': view['occupancy'],
            }
        if plan.mode == 'reassigned' and item['key'] == plan.chosen_key:
            item['quota_decision'] = 'REASSIGNED'
            item['reassigned_from'] = plan.preferred_key
        elif plan.mode == 'downgraded' and item['key'] == plan.chosen_key:
            item['quota_decision'] = 'DOWNGRADED'
            item['reserve_shortfall_wh'] = plan.reserve_shortfall_wh
            item['downgrade_tier'] = 'REQUESTED_ONLY'
        elif plan.mode == 'allocated' and item['key'] == plan.chosen_key:
            item['quota_decision'] = 'ALLOCATED'

    if plan.mode in ('reassigned', 'downgraded') and plan.chosen_key:
        # 联动排位：把配额选定的可执行条目提到首位并重排 position。
        chosen = next((item for item in items if item['key'] == plan.chosen_key), None)
        if chosen is not None and items[0]['key'] != plan.chosen_key:
            items.remove(chosen)
            items.insert(0, chosen)
        for index, item in enumerate(items, start=1):
            item['position'] = index

    if plan.mode == 'rejected':
        result['items'] = []
        result['status'] = 'quota_rejected'
        result['decision'] = 'QUOTA_REJECTED'
        result['quota_reason'] = plan.reason
        result['quota_message'] = plan.message
    elif plan.mode == 'downgraded':
        result['quota_decision'] = 'DOWNGRADED'
        result['quota_message'] = plan.message
    elif plan.mode == 'reassigned':
        result['quota_decision'] = 'REASSIGNED'
        result['quota_message'] = plan.message
    elif plan.mode == 'allocated':
        result['quota_decision'] = 'ALLOCATED'

    # 只有最终确实展示、可执行的选定条目才写入已派占位；若排序/置信度
    # 阶段把选定站点过滤掉，则撤回承诺，避免占了配额却无单可执行。
    if outcome.plan_dict.get('commitment') is not None and plan.chosen_key not in {
            item.get('key') for item in result.get('items', [])}:
        outcome.plan_dict['commitment'] = None
        outcome.plan_dict['committed_wh'] = 0
        outcome.plan_dict['commitment_withheld'] = True
    return result


def parse_quota_payload(raw):
    """HTTP/CLI 的 /fleet-quota 投影复用 Request 解析；此函数保留给直接调用方。"""
    return mapping(raw, 'quota request')
