"""同代际未闭环已派电量台账。

余额来源完全复用现有补能推荐与回执（``charge_receipts`` 的 SQLite trace）：

- ``kind='decision'`` 的回执体里携带本模块写入的 ``quota.commitment``，
  即一次已派电量占位；
- 同一 ``epoch`` 内、同一 ``run`` 只要出现过 ``kind='outcome'`` 回执，
  该派单即视为闭环，不再占用余额；
- 代际（epoch）前进后旧台账自然失效，符合“同代际”口径。

进程重启后台账从 SQLite 重建，不依赖内存状态。
"""

import json
from dataclasses import dataclass


@dataclass(frozen=True)
class Commitment:
    run: str
    epoch: int
    at: int
    key: str
    station: str
    fleet: str
    connector: str
    wh: int
    mode: str


class QuotaJournal:
    def __init__(self, receipts):
        # receipts 是 charge_receipts.service.Receipts，复用其 trace 存储与连接管理。
        self.receipts = receipts

    def closed_runs(self, epoch):
        with self.receipts.store.open() as conn:
            rows = conn.execute(
                "SELECT DISTINCT name FROM trace WHERE kind='outcome' AND epoch=?", (epoch,)
            ).fetchall()
        return {row[0] for row in rows}

    def open_commitments(self, epoch):
        """返回当前代际所有未闭环的配额承诺（按决策行顺序）。"""
        closed = self.closed_runs(epoch)
        commitments = []
        with self.receipts.store.open() as conn:
            rows = conn.execute(
                "SELECT name, body FROM trace WHERE kind='decision' AND epoch=? ORDER BY occurred, name",
                (epoch,),
            ).fetchall()
        for row in rows:
            try:
                body = json.loads(row['body'])
            except (ValueError, TypeError):
                continue
            quota = body.get('quota')
            if not isinstance(quota, dict):
                continue
            commit = quota.get('commitment')
            if not isinstance(commit, dict):
                continue
            run = commit.get('run') or row['name']
            if run in closed:
                continue
            try:
                wh = int(commit.get('committed_wh', commit.get('wh', 0)))
            except (TypeError, ValueError):
                continue
            if wh <= 0:
                continue
            commitments.append(Commitment(
                run=str(run),
                epoch=epoch,
                at=int(commit.get('at', body.get('at', 0)) or 0),
                key=str(commit.get('key', '')),
                station=str(commit.get('station', '')),
                fleet=str(commit.get('fleet', '') or ''),
                connector=str(commit.get('connector', '') or ''),
                wh=wh,
                mode=str(commit.get('mode', '')),
            ))
        return commitments

    def balances(self, epoch):
        """供运营查询的聚合余额：station -> {fleet: used} 与 station 全局已派。"""
        fleet_used, station_used, runs = {}, {}, set()
        for item in self.open_commitments(epoch):
            runs.add(item.run)
            fleet_used.setdefault((item.station, item.fleet), 0)
            fleet_used[(item.station, item.fleet)] += item.wh
            station_used[item.station] = station_used.get(item.station, 0) + item.wh
        return {'epoch': epoch, 'open_runs': sorted(runs),
                'fleet_used': {f'{station}\u0000{fleet}': wh for (station, fleet), wh in fleet_used.items()},
                'station_used': station_used}
