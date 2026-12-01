"""M8 车队补能配额：代际余额、全局占位与未列名车队上限、改派/降档/拒单联动排位。"""

from .contracts import (
    Caps,
    EnergyNeed,
    Occupancy,
    QuotaPlan,
    QuotaSettings,
    QuotaSlot,
    MODE_ALLOCATED,
    MODE_DOWNGRADED,
    MODE_NEUTRAL,
    MODE_REASSIGNED,
    MODE_REJECTED,
    MODE_UNAVAILABLE,
    STATE_BLOCKED,
    STATE_DOWNGRADE,
    STATE_FIT,
)
from .ledger import Commitment, QuotaJournal
from .rules import (
    annotate_candidates,
    build_plan,
    energy_need,
    fleet_name_of,
    load_settings,
    resolve_caps,
    station_id_of,
    station_holds,
    validate_policy,
)
from .service import (
    FleetQuotaService,
    QuotaOutcome,
    QuotaService,
    QuotaAllocator,
    allocate,
    decorate_result,
    journal_balances,
    plan_for,
    validate,
)

__all__ = [
    'Caps', 'EnergyNeed', 'Occupancy', 'QuotaPlan', 'QuotaSettings', 'QuotaSlot',
    'Commitment', 'QuotaJournal', 'FleetQuotaService', 'QuotaOutcome',
    'QuotaService', 'QuotaAllocator', 'allocate',
    'MODE_ALLOCATED', 'MODE_DOWNGRADED', 'MODE_NEUTRAL', 'MODE_REASSIGNED',
    'MODE_REJECTED', 'MODE_UNAVAILABLE', 'STATE_BLOCKED', 'STATE_DOWNGRADE', 'STATE_FIT',
    'annotate_candidates', 'build_plan', 'energy_need', 'fleet_name_of', 'load_settings',
    'resolve_caps', 'station_id_of', 'station_holds', 'validate_policy',
    'decorate_result', 'journal_balances', 'plan_for', 'validate',
]
