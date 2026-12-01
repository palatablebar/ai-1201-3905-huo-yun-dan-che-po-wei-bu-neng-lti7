"""M8 车队补能配额回归：代际余额、全局/未列名上限、改派、降档、拒单与排位联动。

文件名刻意区别于参考实现可能下发的 ``test_fleet_quota.py``，避免补丁落盘冲突。
"""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from cargowatt.fleet_quota import (
    FleetQuotaService,
    energy_need,
    load_settings,
    plan_for,
    validate as validate_quota_policy,
)
from cargowatt.fleet_quota.rules import quota_aware_order
from cargowatt.model import Candidate, ContractError, Request
from tests.fixture import Base

DATA = Path(__file__).resolve().parents[1] / 'sample_data'


def station_row(key, station, fleet_quota=None, *, holds=None, title=None, watts=3200, revision=1):
    return {
        'key': key,
        'revision': revision,
        'title': title or f'货运快充泊位{key}',
        'body': '货运快充补能泊位，按车队配额调度。',
        'region': 'central',
        'group': 'garage',
        'roles': [],
        'tags': ['货运快充', '补能'],
        'facets': {'route': 'board/near', 'class': '补能'},
        'starts': 10000,
        'ends': 20000,
        'attributes': {
            'entity': station,
            'station': station,
            'capacity': 2,
            'electrical': [{'modes': ['dock-a'], 'watts': watts, 'marshal_wait': 0}],
            'fleet_quota': fleet_quota or {},
            'energy_holds': holds or [],
        },
    }


def quota_policy(**overrides):
    policy = {
        'aliases': {},
        'selection': {},
        'guard': {'duration': 300, 'required_facets': ['class']},
        'signal': {},
        'operation': {},
        'fleet_quota': {
            'reserve_overflow': 'downgrade',
            'reassign': True,
            'unlisted_limit': 400,
            **overrides,
        },
    }
    return policy


def energy_payload(rid, query='货运快充', **facets):
    values = {'class': '补能', 'connector': 'dock-a', 'watt_hours': '800',
              'pack_size': '4000', 'current_wh': '300'}
    values.update(facets)
    return {'query': query, 'at': 12000, 'limit': 5, 'request_id': rid,
            'actor': 'desk', 'facets': values}


class TestEnergyNeed(Base):
    def settings(self, **overrides):
        return load_settings(quota_policy(**overrides))

    def parse(self, **facets):
        return Request.parse(energy_payload('need', **facets))

    def test_requested_amount_covers_reserve_when_soc_healthy(self):
        need = energy_need(self.parse(watt_hours='880', pack_size='1500', current_wh='500'),
                           self.settings())
        self.assertEqual(need.reserve_level_wh, 225)
        self.assertEqual(need.reserve_topup_wh, 0)
        self.assertEqual(need.total_wh, 880)
        self.assertFalse(need.reserve_dominates)

    def test_low_battery_reserve_topup_dominates_application(self):
        need = energy_need(self.parse(watt_hours='100', pack_size='4000', current_wh='100'),
                           self.settings())
        self.assertEqual(need.reserve_level_wh, 600)
        self.assertEqual(need.reserve_topup_wh, 500)
        self.assertEqual(need.total_wh, 500)
        self.assertTrue(need.reserve_dominates)

    def test_explicit_reserve_wh_overrides_ratio(self):
        need = energy_need(self.parse(watt_hours='100', pack_size='4000', current_wh='100',
                                       reserve_wh='900'), self.settings())
        self.assertEqual(need.reserve_level_wh, 900)
        self.assertEqual(need.reserve_topup_wh, 800)
        self.assertEqual(need.total_wh, 800)

    def test_bad_energy_field_is_contract_error(self):
        with self.assertRaises(ContractError):
            energy_need(self.parse(watt_hours='abc'), self.settings())

    def test_pack_overflow_is_contract_error(self):
        with self.assertRaisesRegex(ContractError, 'PACK_CAPACITY_EXCEEDED'):
            energy_need(self.parse(watt_hours='9000', pack_size='1000', current_wh='500'),
                        self.settings())


class TestQuotaPolicy(Base):
    def test_empty_policy_gets_safe_defaults(self):
        settings = validate_quota_policy({})
        self.assertTrue(settings.enabled)
        self.assertEqual(settings.reserve_overflow, 'downgrade')
        self.assertTrue(settings.reassign)
        self.assertEqual(settings.unlisted_limit, 30000)
        self.assertIsNone(settings.global_limit)
        self.assertEqual(settings.max_energy, 9000)

    def test_invalid_overflow_mode_rejected_at_publish(self):
        with self.assertRaises(ContractError):
            validate_quota_policy({'fleet_quota': {'reserve_overflow': 'magic'}})

    def test_unknown_policy_key_rejected(self):
        with self.assertRaises(ContractError):
            validate_quota_policy({'fleet_quota': {'tumbleweed': 1}})

    def test_publish_installs_quota_policy_and_bad_policy_blocks_release(self):
        good = self.desk.catalog.promote({'expected_epoch': 0, 'records': [station_row('a', 's')],
                                          'policy': quota_policy()})
        self.assertEqual(good['epoch'], 1)
        snapshot = self.desk.catalog.read()
        self.assertEqual(load_settings(snapshot.policy).unlisted_limit, 400)
        with self.assertRaises(ContractError):
            self.desk.catalog.promote({'expected_epoch': 1, 'records': [station_row('a', 's')],
                                       'policy': quota_policy(reserve_overflow='nope')})
        # 坏策略没有激活新代际。
        self.assertEqual(self.desk.catalog.read().epoch, 1)


class TestFleetQuotaDispatch(Base):
    def publish_scenario(self, rows=None, policy=None, expected_epoch=0):
        rows = rows or [
            station_row('a1', 'st-a', {'alpha': 1200, 'unlisted': 400, 'global': 1500}),
            station_row('b1', 'st-b', {'alpha': 5000, 'unlisted': 3000, 'global': 8000}),
        ]
        return self.desk.catalog.promote({'expected_epoch': expected_epoch, 'operator': 't',
                                          'records': rows, 'policy': policy or quota_policy()})

    def find(self, rid, **facets):
        return self.desk.find(energy_payload(rid, **facets))

    def test_first_dispatch_allocates_top_ranked_station_and_records_commitment(self):
        self.publish_scenario()
        out = self.find('d1', fleet='alpha')
        quota = out['quota']
        self.assertEqual(quota['mode'], 'allocated')
        self.assertEqual(quota['chosen_key'], 'a1')
        self.assertEqual(quota['committed_wh'], 800)
        self.assertEqual(out['items'][0]['key'], 'a1')
        self.assertEqual(out['items'][0]['quota_decision'], 'ALLOCATED')
        commitment = quota['commitment']
        self.assertEqual((commitment['run'], commitment['epoch'], commitment['station'],
                          commitment['fleet'], commitment['committed_wh']),
                         ('d1', 1, 'st-a', 'alpha', 800))
        balances = self.desk.quota_balances(1)
        self.assertEqual(balances['fleet_used']['st-a\x00alpha'], 800)
        self.assertIn('d1', balances['open_runs'])

    def test_unclosed_dispatched_energy_accumulates_and_overflow_triggers_reassign(self):
        self.publish_scenario()
        first = self.find('d1', fleet='alpha')
        self.assertEqual(first['quota']['mode'], 'allocated')
        second = self.find('d2', fleet='alpha')
        q = second['quota']
        self.assertEqual(q['mode'], 'reassigned')
        self.assertEqual(q['reason'], 'QUOTA_REASSIGNED')
        self.assertEqual(q['preferred_key'], 'a1')
        self.assertEqual(q['chosen_key'], 'b1')
        self.assertEqual(q['from_key'], 'a1')
        self.assertEqual(q['committed_wh'], 800)
        a_slot = next(s for s in q['ranking'] if s['key'] == 'a1')
        self.assertEqual(a_slot['state'], 'blocked')
        self.assertEqual(a_slot['reason'], 'FLEET_ENERGY_QUOTA_EXCEEDED')
        # 被配额阻断的首选已联动出局，改派站点排在展示首位并带显式标记。
        self.assertEqual([item['key'] for item in second['items']][0], 'b1')
        self.assertEqual(second['items'][0]['quota_decision'], 'REASSIGNED')
        self.assertEqual(second['items'][0]['reassigned_from'], 'a1')
        self.assertIn('FLEET_ENERGY_QUOTA_EXCEEDED', second['filtered'])
        used = self.desk.quota_balances(1)['fleet_used']
        self.assertEqual(used['st-a\x00alpha'], 800)
        self.assertEqual(used['st-b\x00alpha'], 800)

    def test_outcome_receipt_closes_loop_and_releases_balance(self):
        self.publish_scenario()
        self.find('d1', fleet='alpha')
        self.find('d2', fleet='alpha')  # d2 改派到 b1
        outcome = self.desk.receipts.record_outcome(
            {'event': 'session-receipt-d1', 'run': 'd1', 'epoch': 1, 'at': 12100, 'failed': False})
        self.assertFalse(outcome['duplicate'])
        balances = self.desk.quota_balances(1)
        self.assertNotIn('d1', balances['open_runs'])
        self.assertEqual(balances['fleet_used'].get('st-a\x00alpha', 0), 0)
        self.assertEqual(balances['fleet_used']['st-b\x00alpha'], 800)
        # d1 闭环释放 a1 额度后，新派单回到排位首选 a1。
        third = self.find('d3', fleet='alpha')
        self.assertEqual(third['quota']['mode'], 'allocated')
        self.assertEqual(third['quota']['chosen_key'], 'a1')

    def test_epoch_generation_resets_quota_balance(self):
        self.publish_scenario()
        self.find('d1', fleet='alpha')
        self.assertEqual(self.desk.quota_balances(1)['fleet_used']['st-a\x00alpha'], 800)
        # 发布一条带新修订的内容以推进代际（同摘要重发只会返回 unchanged）。
        rows = [station_row('a1', 'st-a', {'alpha': 1200, 'unlisted': 400, 'global': 1500},
                            title='货运快充泊位a1-修订', revision=2),
                station_row('b1', 'st-b', {'alpha': 5000, 'unlisted': 3000, 'global': 8000})]
        published = self.desk.catalog.promote({'expected_epoch': 1, 'records': rows,
                                               'policy': quota_policy()})
        self.assertEqual(published['epoch'], 2)
        fresh = self.desk.quota_balances(2)
        self.assertEqual(fresh['fleet_used'], {})
        old = self.desk.quota_balances(1)
        self.assertEqual(old['fleet_used']['st-a\x00alpha'], 800)

    def test_commitments_survive_process_restart(self):
        self.publish_scenario()
        self.find('d1', fleet='alpha')
        restarted = self.restart()
        balances = restarted.quota_balances(1)
        self.assertEqual(balances['fleet_used']['st-a\x00alpha'], 800)
        again = restarted.find(energy_payload('d2', fleet='alpha'))
        self.assertEqual(again['quota']['mode'], 'reassigned')
        self.assertEqual(again['quota']['chosen_key'], 'b1')

    def test_same_request_id_replays_same_quota_decision_once(self):
        self.publish_scenario()
        payload = energy_payload('shift-fixed', fleet='alpha')
        first = self.desk.find(payload)
        second = self.desk.find(dict(payload))
        self.assertEqual(first, second)
        balances = self.desk.quota_balances(1)
        self.assertEqual(len(balances['open_runs']), 1)
        self.assertEqual(balances['fleet_used']['st-a\x00alpha'], 800)

    def test_reused_request_id_with_new_body_conflicts(self):
        self.publish_scenario()
        self.desk.find(energy_payload('same-id', fleet='alpha', watt_hours='800'))
        with self.assertRaisesRegex(Exception, 'REUSED_REQUEST_ID'):
            self.desk.find(energy_payload('same-id', fleet='alpha', watt_hours='700'))

    def test_request_without_energy_intent_is_neutral(self):
        self.publish_scenario()
        payload = {'query': '货运快充', 'at': 12000, 'request_id': 'browse',
                   'facets': {'class': '补能'}}
        out = self.desk.find(payload)
        self.assertEqual(out['quota']['mode'], 'neutral')
        self.assertIsNone(out['quota']['commitment'])
        self.assertTrue(out['items'])
        self.assertEqual(self.desk.quota_balances(1)['open_runs'], [])

    def test_concurrent_dispatches_never_oversell_tight_station(self):
        # 单站 alpha 车队配额 1000Wh、全局 1000Wh；每单实派 800Wh，
        # 因此并发 6 单中至多 1 单全额成交，其余必须明确拒单。
        rows = [station_row('s1', 'st-only', {'alpha': 1000, 'unlisted': 1000, 'global': 1000})]
        self.desk.catalog.promote({'expected_epoch': 0, 'records': rows,
                                   'policy': quota_policy(reserve_overflow='reject', reassign=False)})

        def dispatch(index):
            payload = energy_payload(f'cc-{index}', fleet='alpha', watt_hours='800',
                                      pack_size='4000', current_wh='300')
            return self.desk.find(payload)

        with ThreadPoolExecutor(6) as workers:
            outcomes = list(workers.map(dispatch, range(6)))
        modes = [out['quota']['mode'] for out in outcomes]
        allocated = [out for out in outcomes if out['quota']['mode'] == 'allocated']
        rejected = [out for out in outcomes if out['quota']['mode'] == 'rejected']
        self.assertEqual(len(allocated), 1, modes)
        self.assertEqual(len(rejected), 5, modes)
        committed = sum(out['quota']['committed_wh'] for out in allocated)
        self.assertLessEqual(committed, 1000)
        balances = self.desk.quota_balances(1)
        self.assertLessEqual(balances['station_used']['st-only'], 1000)
        self.assertEqual(len(balances['open_runs']), 1)
        # 每单都留下幂等决定回执，且互不串用 request_id。
        timeline = self.desk.receipts.timeline(1, 0, 50)
        self.assertEqual(len(timeline), 6)


class TestReserveOverflowResolution(Base):
    def tight_station_register(self, overflow='downgrade', **qover):
        # 唯一站点：未列名车队上限 400Wh、全局 1500Wh。
        rows = [station_row('s1', 'st-only', {'unlisted': 400, 'global': 1500})]
        self.desk.catalog.promote({'expected_epoch': 0, 'records': rows,
                                   'policy': quota_policy(reserve_overflow=overflow, **qover)})

    def low_soc_request(self, rid='low'):
        # 申请 100Wh；4000Ah? pack 4000Wh 的 15% 保底=600，当前 100 → 保底补能 500。
        return energy_payload(rid, fleet='beta', watt_hours='100', pack_size='4000', current_wh='100')

    def test_requested_fits_but_reserve_overflows_downgrades_explicitly(self):
        self.tight_station_register('downgrade')
        out = self.desk.find(self.low_soc_request('dg1'))
        q = out['quota']
        self.assertEqual(q['mode'], 'downgraded')
        self.assertEqual(q['reason'], 'QUOTA_DOWNGRADED')
        self.assertEqual(q['chosen_key'], 's1')
        self.assertEqual(q['committed_wh'], 100)
        self.assertEqual(q['reserve_shortfall_wh'], 400)
        self.assertEqual(q['need']['total_wh'], 500)
        self.assertTrue(q['need']['reserve_dominates'])
        item = out['items'][0]
        self.assertEqual(item['key'], 's1')
        self.assertEqual(item['quota_decision'], 'DOWNGRADED')
        self.assertEqual(item['downgrade_tier'], 'REQUESTED_ONLY')
        self.assertEqual(item['reserve_shortfall_wh'], 400)
        # 降档承诺只按申请量占位，保底缺口不产生超卖。
        self.assertEqual(q['commitment']['committed_wh'], 100)
        self.assertEqual(self.desk.quota_balances(1)['fleet_used']['st-only\x00beta'], 100)

    def test_requested_fits_but_reserve_overflows_rejects_explicitly(self):
        self.tight_station_register('reject')
        out = self.desk.find(self.low_soc_request('rj1'))
        self.assertEqual(out['status'], 'quota_rejected')
        self.assertEqual(out['decision'], 'QUOTA_REJECTED')
        self.assertEqual(out['items'], [])
        q = out['quota']
        self.assertEqual(q['mode'], 'rejected')
        self.assertEqual(q['reason'], 'QUOTA_REJECTED')
        self.assertIsNone(q['commitment'])
        self.assertIn('RESERVE_QUOTA_EXCEEDED', q['denials'])
        self.assertEqual(self.desk.quota_balances(1)['open_runs'], [])

    def test_reassignment_to_full_station_takes_precedence_over_downgrade(self):
        rows = [
            station_row('a1', 'st-a', {'unlisted': 400, 'global': 1500}),
            station_row('b1', 'st-b', {'unlisted': 5000, 'global': 8000}),
        ]
        self.desk.catalog.promote({'expected_epoch': 0, 'records': rows,
                                   'policy': quota_policy(reserve_overflow='downgrade')})
        out = self.desk.find(self.low_soc_request('rr1'))
        q = out['quota']
        self.assertEqual(q['mode'], 'reassigned')
        self.assertEqual(q['chosen_key'], 'b1')
        self.assertEqual(q['committed_wh'], 500)  # 全额（含保底）改派成功
        self.assertEqual(out['items'][0]['key'], 'b1')

    def test_request_override_can_switch_overflow_to_reject(self):
        self.tight_station_register('downgrade')
        payload = self.low_soc_request('ov1')
        payload['quota'] = {'reserve_overflow': 'reject'}
        out = self.desk.find(payload)
        self.assertEqual(out['quota']['mode'], 'rejected')
        self.assertEqual(out['status'], 'quota_rejected')

    def test_disable_reassign_keeps_preferred_station_downgrade(self):
        rows = [
            station_row('a1', 'st-a', {'unlisted': 400, 'global': 1500}),
            station_row('b1', 'st-b', {'unlisted': 5000, 'global': 8000}),
        ]
        self.desk.catalog.promote({'expected_epoch': 0, 'records': rows,
                                   'policy': quota_policy(reassign=False)})
        out = self.desk.find(self.low_soc_request('nr1'))
        self.assertEqual(out['quota']['mode'], 'downgraded')
        self.assertEqual(out['quota']['chosen_key'], 'a1')


class TestGlobalAndUnlistedCaps(Base):
    def publish(self, rows, policy=None):
        self.desk.catalog.promote({'expected_epoch': 0, 'records': rows,
                                   'policy': policy or quota_policy()})
        self.snapshot = self.desk.catalog.read()

    def plan(self, rid, candidates, payload=None):
        request = Request.parse(payload or energy_payload(rid, fleet='gamma', watt_hours='700',
                                                         pack_size='4000', current_wh='300'))
        return plan_for(self.snapshot, request, candidates, self.desk.receipts, rid)

    def candidates(self, *keys_scores):
        return [Candidate(key, self.snapshot.rows[key], score) for key, score in keys_scores]

    def test_global_cap_binds_across_fleets_alongside_unlisted_cap(self):
        # 未列名车队上限 1000，站点全局占位上限 1200。
        self.publish([station_row('c1', 'st-c', {'unlisted': 1000, 'global': 1200})])
        svc = FleetQuotaService(self.desk.receipts)
        request = Request.parse(energy_payload('g1', fleet='x', watt_hours='700'))
        outcome = svc.evaluate(self.snapshot, request, self.candidates(('c1', 0.9)), 'g1')
        slot = outcome.plan.slots[0]
        self.assertEqual(slot.state, 'fit')
        self.assertEqual(slot.fleet_remaining, 1000)
        self.assertEqual(slot.global_remaining, 1200)
        # 第一笔 700 落账后，第二支未列名车队再申请 700：车队维度仍有余，
        # 但全局余额只剩 500，必须以 GLOBAL_ENERGY_QUOTA_EXCEEDED 阻断。
        self.desk.find(energy_payload('g1', fleet='x', watt_hours='700'))
        request2 = Request.parse(energy_payload('g2', fleet='y', watt_hours='700'))
        outcome2 = svc.evaluate(self.snapshot, request2, self.candidates(('c1', 0.9)), 'g2')
        slot2 = outcome2.plan.slots[0]
        self.assertEqual(slot2.state, 'blocked')
        self.assertEqual(slot2.reason, 'GLOBAL_ENERGY_QUOTA_EXCEEDED')
        self.assertEqual(slot2.fleet_remaining, 1000)  # y 是新的未列名车队
        self.assertEqual(slot2.global_remaining, 500)
        self.assertEqual(outcome2.plan.mode, 'rejected')

    def test_named_fleet_cap_is_enforced(self):
        self.publish([station_row('c1', 'st-c', {'alpha': 500, 'unlisted': 1000, 'global': 5000})])
        request = Request.parse(energy_payload('n1', fleet='alpha', watt_hours='600'))
        outcome = FleetQuotaService(self.desk.receipts).evaluate(
            self.snapshot, request, self.candidates(('c1', 0.9)), 'n1')
        slot = outcome.plan.slots[0]
        self.assertEqual(slot.state, 'blocked')
        self.assertEqual(slot.reason, 'FLEET_ENERGY_QUOTA_EXCEEDED')
        self.assertEqual(slot.caps.named_fleet, True)
        self.assertEqual(slot.fleet_remaining, 500)

    def test_in_transit_holds_count_toward_both_balances(self):
        holds = [{'booking': 'hold-1', 'connector': 'dock-a', 'until': 13000, 'watt_hours': 400}]
        self.publish([station_row('h1', 'st-h', {'alpha': 1000, 'global': 5000}, holds=holds)])
        request = Request.parse(energy_payload('h', fleet='alpha', watt_hours='800'))
        outcome = FleetQuotaService(self.desk.receipts).evaluate(
            self.snapshot, request, self.candidates(('h1', 0.9)), 'h')
        slot = outcome.plan.slots[0]
        self.assertEqual(slot.occupancy.holds_wh, 400)
        self.assertEqual(slot.fleet_remaining, 600)  # 1000 - 0 dispatched - 400 holds
        self.assertEqual(slot.state, 'blocked')
        # 过期占位与其它接口的占位不计入。
        from cargowatt.fleet_quota.rules import station_holds
        expired = [{'booking': 'hold-old', 'connector': 'dock-a', 'until': 12000, 'watt_hours': 400}]
        expired_row = station_row('e1', 'st-e', {'alpha': 1000}, holds=expired)
        self.assertEqual(station_holds([expired_row], 'st-e', 'dock-a', 12000), 0)
        other_connector = [{'booking': 'hold-q', 'connector': 'dock-q', 'until': 13000,
                            'watt_hours': 400}]
        other_row = station_row('q1', 'st-q', {'alpha': 1000}, holds=other_connector)
        self.assertEqual(station_holds([other_row], 'st-q', 'dock-a', 12000), 0)
        # 跨同站点多行、同 booking 令牌去重取最大。
        dup_rows = [
            station_row('d1', 'st-d', {}, holds=[{'booking': 'same', 'connector': 'dock-a',
                                                 'until': 13000, 'watt_hours': 300}]),
            station_row('d2', 'st-d', {}, holds=[{'booking': 'same', 'connector': 'dock-a',
                                                 'until': 13000, 'watt_hours': 500}]),
        ]
        self.assertEqual(station_holds(dup_rows, 'st-d', 'dock-a', 12000), 500)

    def test_quota_aware_order_puts_feasible_first(self):
        self.publish([
            station_row('a1', 'st-a', {'unlisted': 100, 'global': 100}),
            station_row('b1', 'st-b', {'unlisted': 9000, 'global': 9000}),
        ])
        request = Request.parse(energy_payload('rank', fleet='z', watt_hours='500'))
        outcome = plan_for(self.snapshot, request,
                           self.candidates(('a1', 0.99), ('b1', 0.5)), self.desk.receipts, 'rank')
        ordered = quota_aware_order(outcome.plan.slots)
        self.assertEqual([slot.key for slot in ordered], ['b1', 'a1'])
        # 状态机仍按推荐排位（高分首选 a1）走改派。
        self.assertEqual(outcome.plan.mode, 'reassigned')
        self.assertEqual(outcome.plan.chosen_key, 'b1')

    def test_policy_station_rules_merge_with_row_caps(self):
        policy = quota_policy()
        policy['fleet_quota']['stations'] = {'st-p': {'global': 700, 'unlisted': 200,
                                                     'fleets': {'alpha': 600}}}
        self.publish([station_row('p1', 'st-p', {'alpha': 1200})], policy=policy)
        request = Request.parse(energy_payload('p', fleet='alpha', watt_hours='800'))
        outcome = FleetQuotaService(self.desk.receipts).evaluate(
            self.snapshot, request, self.candidates(('p1', 0.9)), 'p')
        slot = outcome.plan.slots[0]
        # 行内 1200 与策略 600 取更紧；全局取策略 700（行内未声明）。
        self.assertEqual(slot.caps.fleet_cap, 600)
        self.assertEqual(slot.caps.global_cap, 700)
        self.assertEqual(slot.state, 'blocked')


class TestQuotaHttpAndCli(Base):
    def test_http_fleet_quota_and_balances_routes(self):
        import threading
        from urllib.request import Request as Call, urlopen
        from cargowatt.http_api import Server

        rows = [station_row('a1', 'st-a', {'alpha': 1200, 'unlisted': 400, 'global': 1500}),
                station_row('b1', 'st-b', {'alpha': 5000, 'unlisted': 3000, 'global': 8000})]
        register = {'expected_epoch': 0, 'records': rows, 'policy': quota_policy()}
        with Server(('127.0.0.1', 0), self.home) as server:
            runner = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02})
            runner.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'

                def post(path, payload):
                    req = Call(base + path, data=json.dumps(payload).encode(),
                               headers={'Content-Type': 'application/json'})
                    with urlopen(req, timeout=3) as res:
                        return json.load(res)

                def get(path):
                    with urlopen(Call(base + path), timeout=3) as res:
                        return json.load(res)

                self.assertEqual(post('/releases', register)['epoch'], 1)
                routes = get('/routes')['POST']
                self.assertIn('/fleet-quota', routes)
                verdict = post('/fleet-quota', energy_payload('http-1', fleet='alpha'))
                self.assertEqual(verdict['quota']['mode'], 'allocated')
                self.assertEqual(verdict['items'][0]['key'], 'a1')
                balances = get('/quota-balances')
                self.assertEqual(balances['fleet_used']['st-a\x00alpha'], 800)
            finally:
                server.shutdown()
                runner.join(timeout=3)

    def test_cli_quota_subcommand_in_process(self):
        import contextlib
        import io
        from cargowatt.cli import main

        rows = [station_row('a1', 'st-a', {'unlisted': 400, 'global': 1500})]
        register_path = Path(self.home) / 'register.json'
        request_path = Path(self.home) / 'request.json'
        state_dir = Path(self.home) / 'state'
        register_path.write_text(json.dumps({'expected_epoch': 0, 'records': rows,
                                             'policy': quota_policy()}), encoding='utf-8')
        request_path.write_text(json.dumps(energy_payload('cli-1', fleet='beta',
                                                          watt_hours='100', pack_size='4000',
                                                          current_wh='100')), encoding='utf-8')
        # 先发布，再用 quota 子命令裁决（downgrade 场景）。
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main(['--state', str(state_dir), 'publish', str(register_path)])
        self.assertEqual(code, 0)
        published = json.loads(buf.getvalue())
        self.assertEqual(published['epoch'], 1)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main(['--state', str(state_dir), 'quota', str(request_path)])
        self.assertEqual(code, 0)
        verdict = json.loads(buf.getvalue())
        self.assertEqual(verdict['quota']['mode'], 'downgraded')
        self.assertEqual(verdict['quota']['chosen_key'], 'a1')


class TestQuotaSampleFiles(Base):
    """随仓库发布的配额样本必须可直接重放。"""

    def test_quota_sample_register_and_request_replay(self):
        register = json.loads((DATA / 'quota_register.json').read_text(encoding='utf-8'))
        request = json.loads((DATA / 'quota_request.json').read_text(encoding='utf-8'))
        published = self.desk.catalog.promote(register)
        self.assertEqual(published['epoch'], 1)
        decision = self.desk.find(request)
        quota = decision['quota']
        self.assertEqual(quota['mode'], 'allocated')
        self.assertIn(quota['chosen_key'], ('quota-east-fast', 'quota-west-fast'))
        self.assertEqual(quota['commitment']['run'], 'quota-shift-001')
        self.assertTrue(decision['items'])
        # 同请求幂等重试不重复占额。
        self.assertEqual(self.desk.find(dict(request)), decision)
        self.assertEqual(len(self.desk.quota_balances(1)['open_runs']), 1)
