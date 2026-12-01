# 货运单车泊位补能接口契约

## 请求与状态

`at`、`starts`、`ends` 使用同一时钟的整数秒，区间包含开始、不包含结束。`region` 与 `roles` 由运营入口提供。`actor` 表示业务主体，`request_id` 是一次决定的幂等键，在同一个激活代际内必须绑定相同请求体。

`records[]` 是登记的完整修订，含 `key`、`revision`、`title`、`body`、有效区间、敏感角色、展示分组、标签、分面和业务属性。删除写入 `remove[]`，元素只需业务键和新修订号。发版、回滚和实时冻结均比较 `expected_epoch`。固定 `version` 标识内容版本，`epoch` 则在激活内容版本或实时冻结变化时前进。

## 决策

- 半开预约窗口校验时长、当地禁派时段及履约兼容性。
- 按字典改写查询，分面路径可按祖先筛选，同字段并集跨字段交集。
- 兼容百分比与带置信度的新格式，使用过去的核验数据保守兜底。在线得分是候选相关性与信号权重之积。`signals.origins` 声明各信号来源及退化原因计数。
- 按电池接口、功率曲线和进场等待核算补能驻留时长。通过的条目在 `operator_check` 证据中附带该场景的计算结果。
- 对候选实体去重并保留弱支持，低置信拒答、低分差转人工。候选分数必须有限，`selection_metrics` 来自当前可见集合及最终展示条目。

## 返回状态

- `ready` 返回可执行的条目，`no_match` 返回空列表和解释字段。
- 发布回执中的 `rejected` 标识未进入状态的坏行，歧义变更与陈旧输入分别返回 422 与 409。
- 不可见的条目由后台在召回前排除。实时冻结在回滚时继续生效。已提交的决定可以通过原来相同条件重试，当前登记代际变化后使用新状态重新求值。

## 车队补能配额（M8）

电量意图沿用运营 facets：`connector`、`watt_hours`（申请量 Wh）、`pack_size`、`current_wh`，可选 `reserve_wh` 覆盖保底水位，`fleet` 指定车队（也接受请求顶层 `fleet`）。保底电量默认 `ceil(pack_size * policy.fleet_quota.reserve_ratio)`（缺省取 `operation.reserve`，即 0.15），实际派电量 `total = max(申请量, max(0, 保底水位-当前电量))`，与 M7 驻留核算同公式。

配额上限有两个来源，同一上限都声明时取更紧值：站点登记 `attributes.fleet_quota`（`{车队名: Wh, "unlisted": 未列名上限, "global"/"station"/"total": 站点全局上限}`）与发布策略 `policy.fleet_quota.stations.<station>`（`{global, unlisted, fleets: {车队: 上限}}`），策略顶层 `unlisted_limit`（默认 30000）为未列名车队兜底，`global_limit` 缺省不限。站点身份取 `attributes.station/station_id/site/entity`，最后退回泊位键。

余额口径：同一 `epoch` 内，决策回执 `quota.commitment` 中 `mode` 为 `allocated/reassigned/downgraded` 的 `committed_wh` 为已派占位；该 `run` 一旦存在任意 `kind='outcome'` 回执即闭环释放；代际前进后旧代际不再计入。站点 `attributes.energy_holds` 中的在途占位按半开 `until`、`connector` 过滤并按 `booking` 令牌跨行去重，计入站点全局占用，并按 M7 同口径保守计入请求车队维度。车队剩余 `fleet_cap - 本车队未闭环已派 - 在途占位`，全局剩余 `global_cap - 全站未闭环已派 - 在途占位`，两个约束在同一次裁决中同步判定。

裁决状态机按推荐排位（得分、修订、键）遍历候选：

- 首选站点全额（申请+保底）可容：`quota.mode = allocated`，首选条目带 `quota_decision=ALLOCATED` 与 `quota.commitment`。
- 首选超额但后续站点有全额余量：`mode = reassigned`、`reason = QUOTA_REASSIGNED`，记录 `preferred_key/from_key/chosen_key`，配额选定条目置顶并标 `REASSIGNED`。
- 没有站点能全额覆盖、但某站点仅申请量可容且 `reserve_dominates`（保底补能超过申请量）：策略 `reserve_overflow = downgrade`（默认）时 `mode = downgraded`，只按 `requested_wh` 写承诺，`reserve_shortfall_wh` 显式标注保底缺口，条目带 `quota_decision=DOWNGRADED`；策略为 `reject`（或单次请求 `quota.reserve_overflow`/facet `reserve_overflow` 覆盖为 `reject`）时 `mode = rejected`，HTTP 仍为 200，响应 `status = quota_rejected`、`decision = QUOTA_REJECTED`、`items = []`，且不写承诺。
- 连申请量都无处可容同样 `rejected`，原因码为 `FLEET_ENERGY_QUOTA_EXCEEDED` 或 `GLOBAL_ENERGY_QUOTA_EXCEEDED`；保底专属缺口码为 `RESERVE_QUOTA_EXCEEDED`。

被配额阻断的候选在 `ranking` 中标记 `state=blocked` 并把联动信号置 0，经 M5 floor 过滤出局；仅申请量可容者标记 `state=downgrade`，全额可容者 `state=fit`。`quota.ranking` 给出每个候选的上限、占用与剩余，`quota.balance` 给出站点余额快照。`POST /fleet-quota`（别名 `/allocate`，CLI `quota`/`allocate`）返回同一裁决的投影；`GET /quota-balances` 返回当前激活代际的未闭环台账聚合（Python 入口 `Desk.quota_balances(epoch)` 可指定代际）。配额策略在发布编译期校验，坏策略使发布返回 422 且不前进代际。

## 本地样本

`register.json` 初始化在班记录以及策略，`request.json` 重放带电池接口与停靠时长的补能请求，`late_changes.json` 同时携带修订、撤回和期限上下界颠倒的坏行。`hold.json` 适合交接时临时冻结备用项。
