# 货运单车泊位补能的模块与故障回归

- 领域：AI/ML - 搜索与推荐
- 货运单车车队调度员根据带电池接口与停靠时长的补能请求生成附容量信号来源的可停靠充电位建议。

## 功能模块

| 模块 | 操作 | 入口 | 核心文件 | 测试 |
| --- | --- | --- | --- | --- |
| M1 bay_editions | 增量登记、发布、回滚并记录当前激活代际 | `POST /releases` | `src/cargowatt/bay_editions/contracts.py` `src/cargowatt/bay_editions/publisher.py` `src/cargowatt/bay_editions/service.py` | `tests/test_bay_editions.py` |
| M2 dock_facets | 按字典改写查询，分面路径可按祖先筛选，同字段并集跨字段交集 | `POST /find-charge` | `src/cargowatt/dock_facets/contracts.py` `src/cargowatt/dock_facets/field_index.py` `src/cargowatt/dock_facets/service.py` | `tests/test_dock_facets.py` |
| M3 capacity_guide | 兼容百分比与带置信度的新格式，使用过去的核验数据保守兜底 | `POST /find-charge` | `src/cargowatt/capacity_guide/contracts.py` `src/cargowatt/capacity_guide/versioned_codec.py` `src/cargowatt/capacity_guide/service.py` | `tests/test_capacity_guide.py` |
| M4 plug_availability | 半开预约窗口校验时长、当地禁派时段及履约兼容性 | `POST /find-charge` | `src/cargowatt/plug_availability/contracts.py` `src/cargowatt/plug_availability/time_grid.py` `src/cargowatt/plug_availability/service.py` | `tests/test_plug_availability.py` |
| M5 dock_choice | 对候选实体去重并保留弱支持，低置信拒答、低分差转人工 | `POST /find-charge` | `src/cargowatt/dock_choice/contracts.py` `src/cargowatt/dock_choice/confidence_band.py` `src/cargowatt/dock_choice/service.py` | `tests/test_dock_choice.py` |
| M6 charge_receipts | 记录决定与后续结果，按窗口查阅去重后的观测 | `GET /activity` | `src/cargowatt/charge_receipts/contracts.py`  `src/cargowatt/charge_receipts/service.py` | `tests/test_charge_receipts.py` |
| M7 energy_reservations | 按电池接口、功率曲线和进场等待核算补能驻留时长 | `POST /find-charge` | `src/cargowatt/energy_reservations/contracts.py` `src/cargowatt/energy_reservations/energy_reservations_rules.py` | `tests/test_energy_reservations.py` |
| M8 fleet_quota | 同代际未闭环已派电量计入余额，全局占位与未列名车队上限同步生效，超额改派、保底超额拒单/降档并联动排位 | `POST /find-charge` `POST /fleet-quota` `GET /quota-balances` | `src/cargowatt/fleet_quota/contracts.py` `src/cargowatt/fleet_quota/rules.py` `src/cargowatt/fleet_quota/ledger.py` `src/cargowatt/fleet_quota/service.py` | `tests/test_fleet_quota_m8.py` |

## 边界回归

| 编号 | 故障 | 处理位置 | 测试 |
| --- | --- | --- | --- |
| TRAP-23 | 闭区间会重复纳入已经到期的记录 | `src/cargowatt/plug_availability/service.py` | `tests/test_plug_availability.py::TestVisibility::test_explicit_end_is_exclusive` |
| TRAP-26 | 陈旧激活代际覆盖新变动 | `src/cargowatt/bay_editions/service.py` | `tests/test_bay_editions.py::TestCatalog::test_adjacent_versions_compare_epoch` |
| TRAP-41 | 进程重启不能丢失已发布代际 | `src/cargowatt/bay_editions/service.py` | `tests/test_bay_editions.py::TestCatalog::test_commit_and_restart` |
| TRAP-42 | 未来新格式特征降级到最近可信快照 | `src/cargowatt/capacity_guide/service.py` | `tests/test_capacity_guide.py::TestSignal::test_future_forecast_falls_back` |
| TRAP-43 | 空查询无候选也有确定结果 | `src/cargowatt/dock_facets/service.py` | `tests/test_dock_facets.py::TestRetrieval::test_empty_request_distinct_from_dirty_row` |
| TRAP-53 | 加入其他候选不改变已存在候选的信号 | `src/cargowatt/capacity_guide/service.py` | `tests/test_capacity_guide.py::TestSignal::test_candidate_invariance_in_mixed_batch` `tests/test_dock_facets.py::TestRetrieval::test_facet_mask_isolates_scores` |
| TRAP-54 | 修改字典后下游不复用上一份索引 | `src/cargowatt/dock_facets/service.py` | `tests/test_dock_facets.py::TestRetrieval::test_upstream_dictionary_replacement` |
| TRAP-61 | 同代际已派电量不随请求结束释放，须等回执闭环 | `src/cargowatt/fleet_quota/ledger.py` | `tests/test_fleet_quota_m8.py::TestFleetQuotaDispatch::test_unclosed_dispatched_energy_accumulates_and_overflow_triggers_reassign` `tests/test_fleet_quota_m8.py::TestFleetQuotaDispatch::test_outcome_receipt_closes_loop_and_releases_balance` |
| TRAP-62 | 代际前进后旧代际占位不得计入新余额 | `src/cargowatt/fleet_quota/ledger.py` | `tests/test_fleet_quota_m8.py::TestFleetQuotaDispatch::test_epoch_generation_resets_quota_balance` |
| TRAP-63 | 申请量够、保底叠加超额时必须显式降档或拒单，不得静默超卖 | `src/cargowatt/fleet_quota/rules.py` | `tests/test_fleet_quota_m8.py::TestReserveOverflowResolution::test_requested_fits_but_reserve_overflows_downgrades_explicitly` `tests/test_fleet_quota_m8.py::TestReserveOverflowResolution::test_requested_fits_but_reserve_overflows_rejects_explicitly` |
| TRAP-64 | 首选站配额超额时沿推荐排位改派到有全额余量的站点 | `src/cargowatt/fleet_quota/rules.py` | `tests/test_fleet_quota_m8.py::TestFleetQuotaDispatch::test_unclosed_dispatched_energy_accumulates_and_overflow_triggers_reassign` `tests/test_fleet_quota_m8.py::TestReserveOverflowResolution::test_reassignment_to_full_station_takes_precedence_over_downgrade` |
| TRAP-65 | 站点全局占位与未列名车队上限在同一次裁决中同时生效 | `src/cargowatt/fleet_quota/rules.py` | `tests/test_fleet_quota_m8.py::TestGlobalAndUnlistedCaps::test_global_cap_binds_across_fleets_alongside_unlisted_cap` `tests/test_fleet_quota_m8.py::TestGlobalAndUnlistedCaps::test_in_transit_holds_count_toward_both_balances` |
| TRAP-66 | 配额阻断必须联动排位：耗尽站点信号出局，改派条目置顶 | `src/cargowatt/fleet_quota/service.py` | `tests/test_fleet_quota_m8.py::TestGlobalAndUnlistedCaps::test_quota_aware_order_puts_feasible_first` |

发布安装同一个版本的索引、信号、限制与排序策略。服务以一次读取获得内容和实时限制，每张回执记录使用的版本与激活代际。M8 的配额策略随同一发布校验安装（`policy.fleet_quota`，兼容 `policy.quota`），配额余额从 `activity.sqlite3` 中同代际决策回执的 `quota.commitment` 与 `outcome` 回执重建，进程重启不丢；未闭环承诺按 `(epoch, run)` 去重，出现任一回执即闭环。
