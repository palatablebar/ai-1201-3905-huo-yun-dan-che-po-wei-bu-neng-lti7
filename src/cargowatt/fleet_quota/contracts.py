"""车队配额裁决的数据契约。

所有进入 JSON 回执的结构都保持纯 JSON 类型（int/str/bool/None/list/dict），
``QuotaPlan.as_dict`` 是写入决策回执、供同代际余额回放的唯一形状。
"""

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Mapping

from ..model import ContractError


# 裁决状态机使用的稳定原因码，与既有模块的 UPPER_SNAKE 风格保持一致。
REASON_ALLOCATED = 'QUOTA_ALLOCATED'
REASON_REASSIGNED = 'QUOTA_REASSIGNED'
REASON_DOWNGRADED = 'QUOTA_DOWNGRADED'
REASON_REJECTED = 'QUOTA_REJECTED'
REASON_NEUTRAL = 'NO_ENERGY_INTENT'
REASON_NO_CANDIDATE = 'NO_ELIGIBLE_STATION'

FLEET_BLOCKED = 'FLEET_ENERGY_QUOTA_EXCEEDED'
GLOBAL_BLOCKED = 'GLOBAL_ENERGY_QUOTA_EXCEEDED'
RESERVE_BLOCKED = 'RESERVE_QUOTA_EXCEEDED'
INVALID_QUOTA_CONFIG = 'INVALID_QUOTA_CONFIG'

MODE_NEUTRAL = 'neutral'
MODE_UNAVAILABLE = 'unavailable'
MODE_ALLOCATED = 'allocated'
MODE_REASSIGNED = 'reassigned'
MODE_DOWNGRADED = 'downgraded'
MODE_REJECTED = 'rejected'

STATE_FIT = 'fit'
STATE_DOWNGRADE = 'downgrade'
STATE_BLOCKED = 'blocked'

OVERFLOW_REJECT = 'reject'
OVERFLOW_DOWNGRADE = 'downgrade'


@dataclass(frozen=True)
class QuotaSettings:
    """配额策略（发布时随索引/信号/限制/排序一起安装）。"""

    enabled: bool = True
    reserve_ratio: Decimal = Decimal('0.15')
    max_energy: int = 9000
    count_holds: bool = True
    count_dispatched: bool = True
    reserve_overflow: str = OVERFLOW_DOWNGRADE
    reassign: bool = True
    ranking: str = 'quota_aware'
    unlisted_limit: int = 30000
    global_limit: int | None = None
    station_rules: Mapping = field(default_factory=dict)

    def override(self, changes):
        """用单次请求携带的受控覆盖生成新策略（不改变已发布策略）。"""
        if not changes:
            return self
        values = {
            'reserve_overflow': changes.get('reserve_overflow', self.reserve_overflow),
            'reassign': changes.get('reassign', self.reassign),
            'enabled': changes.get('enabled', self.enabled),
        }
        ratio = changes.get('reserve_ratio')
        if ratio is None:
            reserve_ratio = self.reserve_ratio
        else:
            if isinstance(ratio, bool) or not isinstance(ratio, (int, float, str, Decimal)):
                raise ContractError('quota.reserve_ratio', 'INVALID_NUMBER')
            try:
                reserve_ratio = Decimal(str(ratio))
            except Exception:
                raise ContractError('quota.reserve_ratio', 'INVALID_NUMBER') from None
            if not reserve_ratio.is_finite() or not (Decimal(0) <= reserve_ratio <= Decimal(1)):
                raise ContractError('quota.reserve_ratio', 'INVALID_NUMBER')
        return QuotaSettings(
            enabled=values['enabled'] if isinstance(values['enabled'], bool) else self.enabled,
            reserve_ratio=reserve_ratio,
            max_energy=self.max_energy,
            count_holds=self.count_holds,
            count_dispatched=self.count_dispatched,
            reserve_overflow=values['reserve_overflow'],
            reassign=values['reassign'] if isinstance(values['reassign'], bool) else self.reassign,
            ranking=self.ranking,
            unlisted_limit=self.unlisted_limit,
            global_limit=self.global_limit,
            station_rules=self.station_rules,
        )


@dataclass(frozen=True)
class EnergyNeed:
    """一辆低电车本次补能的电量构成（Wh）。

    ``reserve_level_wh`` 是电池保底目标电量（绝对水位），
    ``reserve_topup_wh`` 是从当前电量补到保底还需要的电量；
    实际派电量取申请量与保底补能的较大值，与 M7 驻留核算同一公式。
    """

    requested_wh: int
    pack_wh: int
    current_wh: int
    reserve_level_wh: int
    reserve_topup_wh: int
    total_wh: int
    reserve_dominates: bool = False

    def as_dict(self):
        return {
            'requested_wh': self.requested_wh,
            'pack_wh': self.pack_wh,
            'current_wh': self.current_wh,
            'reserve_level_wh': self.reserve_level_wh,
            'reserve_topup_wh': self.reserve_topup_wh,
            'total_wh': self.total_wh,
            'reserve_dominates': self.reserve_dominates,
        }


@dataclass(frozen=True)
class Caps:
    """单个站点对本次车队生效的三类上限。``None`` 表示不限。"""

    fleet_cap: int | None
    named_fleet: bool
    unlisted_cap: int | None
    global_cap: int | None
    sources: tuple = ()

    def as_dict(self):
        return {
            'fleet_cap': self.fleet_cap,
            'named_fleet': self.named_fleet,
            'unlisted_cap': self.unlisted_cap,
            'global_cap': self.global_cap,
            'sources': list(self.sources),
        }


@dataclass(frozen=True)
class Occupancy:
    dispatched_wh: int = 0
    holds_wh: int = 0

    @property
    def used_wh(self):
        return self.dispatched_wh + self.holds_wh

    def as_dict(self):
        return {'dispatched_wh': self.dispatched_wh, 'holds_wh': self.holds_wh, 'used_wh': self.used_wh}


@dataclass(frozen=True)
class QuotaSlot:
    """一个候选泊位在本次配额裁决中的排位视图。"""

    key: str
    station: str
    fleet: str
    score: float
    revision: int
    caps: Caps
    occupancy: Occupancy
    fleet_remaining: int | None
    global_remaining: int | None
    full_fits: bool
    requested_fits: bool
    state: str
    reason: str
    rank: int = 0
    error: str = ''

    def as_dict(self):
        return {
            'key': self.key,
            'station': self.station,
            'fleet': self.fleet,
            'score': round(self.score, 7),
            'revision': self.revision,
            'rank': self.rank,
            'state': self.state,
            'reason': self.reason,
            'full_fits': self.full_fits,
            'requested_fits': self.requested_fits,
            'caps': self.caps.as_dict(),
            'occupancy': self.occupancy.as_dict(),
            'fleet_remaining': self.fleet_remaining,
            'global_remaining': self.global_remaining,
        }


@dataclass(frozen=True)
class QuotaPlan:
    """一次请求的配额裁决结果；``commitment`` 非空时写入决策回执成为已派占位。"""

    mode: str
    reason: str
    run: str
    epoch: int
    at: int
    fleet: str
    connector: str
    settings: QuotaSettings
    need: EnergyNeed | None
    slots: tuple = ()
    chosen_key: str | None = None
    chosen_station: str | None = None
    preferred_key: str | None = None
    committed_wh: int = 0
    reserve_shortfall_wh: int = 0
    denials: Mapping = field(default_factory=dict)
    message: str = ''

    @property
    def commitment(self):
        if self.mode not in (MODE_ALLOCATED, MODE_REASSIGNED, MODE_DOWNGRADED):
            return None
        return {
            'run': self.run,
            'epoch': self.epoch,
            'at': self.at,
            'key': self.chosen_key,
            'station': self.chosen_station,
            'fleet': self.fleet,
            'connector': self.connector,
            'committed_wh': self.committed_wh,
            'requested_wh': self.need.requested_wh if self.need else self.committed_wh,
            'reserve_level_wh': self.need.reserve_level_wh if self.need else 0,
            'reserve_topup_wh': self.need.reserve_topup_wh if self.need else 0,
            'total_wh': self.need.total_wh if self.need else self.committed_wh,
            'mode': self.mode,
            'reason': self.reason,
        }

    def as_dict(self):
        commitment = self.commitment
        ranking = [slot.as_dict() for slot in self.slots]
        balance = {}
        for slot in self.slots:
            balance.setdefault(slot.station, {
                'station': slot.station,
                'fleet': slot.fleet,
                **slot.caps.as_dict(),
                'occupancy': slot.occupancy.as_dict(),
                'fleet_remaining': slot.fleet_remaining,
                'global_remaining': slot.global_remaining,
            })
        return {
            'enabled': self.settings.enabled,
            'mode': self.mode,
            'reason': self.reason,
            'message': self.message,
            'run': self.run,
            'epoch': self.epoch,
            'at': self.at,
            'fleet': self.fleet,
            'connector': self.connector,
            'chosen_key': self.chosen_key,
            'chosen_station': self.chosen_station,
            'preferred_key': self.preferred_key,
            'from_key': self.preferred_key if self.mode == MODE_REASSIGNED else None,
            'committed_wh': self.committed_wh,
            'reserve_shortfall_wh': self.reserve_shortfall_wh,
            'need': self.need.as_dict() if self.need else None,
            'policy': {
                'reserve_ratio': float(self.settings.reserve_ratio),
                'reserve_overflow': self.settings.reserve_overflow,
                'reassign': self.settings.reassign,
                'ranking': self.settings.ranking,
                'unlisted_limit': self.settings.unlisted_limit,
                'global_limit': self.settings.global_limit,
                'count_holds': self.settings.count_holds,
                'count_dispatched': self.settings.count_dispatched,
            },
            'balance': balance,
            'ranking': ranking,
            'denials': dict(self.denials),
            'commitment': commitment,
        }
