"""多曝气池配货建议：全局可行性、容量上限、本池校验、暂缓缺口与公平重排。

这些用例把任务描述中的每条业务边界固定为回归：
- TRAP-61 逐池贪心（先定排序第一）可能漏掉可凑齐整单的全局交换组合；
- TRAP-62 同一料号跨池套数合计不得超过现货容量上限；
- TRAP-63 每个池只能选择本池询料校验通过的料号；
- TRAP-64 配不齐时暂缓缺料池并逐料号标明缺口；
- TRAP-65 纯总分最大化可能让某个池摊上明显更差的料号，默认公平重排拦截。
"""

import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from diffuserdesk.desk import DiffuserDesk
from diffuserdesk.gateway import Gateway, RequestHandler
from diffuserdesk.pool_allocation.contracts import FairnessConfig, parse_batch
from diffuserdesk.pool_allocation.planner import Offer, PoolSpec, plan_batch
from diffuserdesk.schema import ContractError

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_LEDGER = ROOT / 'sample_data' / 'aeration_replacements.json'
BATCH_COMPLETE = ROOT / 'sample_data' / 'pool_allocation.json'
BATCH_SHORTAGE = ROOT / 'sample_data' / 'pool_shortage.json'
OPERATOR_TOKEN = 'diffuserdesk-replay-local'


def offer(code, score):
    return Offer(code=code, score=float(score), label=code, group='g')


def pool(pool_id, sets, codes_scores, label=None):
    return PoolSpec(pool=pool_id, sets=sets,
                    offers=tuple(offer(code, score) for code, score in codes_scores),
                    label=label or pool_id)


def assert_within_caps(testcase, outcome, caps):
    usage = {}
    for line in outcome['lines']:
        usage[line['parts_code']] = usage.get(line['parts_code'], 0) + line['sets']
    for code, used in usage.items():
        cap = caps.get(code)
        if cap is not None:
            testcase.assertLessEqual(used, cap, f'{code} 超额: {used} > {cap}')
    for row in outcome['capacity']:
        if row['cap'] is not None:
            testcase.assertLessEqual(row['allocated'], row['cap'])
            testcase.assertEqual(row['remaining'], row['cap'] - row['allocated'])


class TestPlannerGlobalSearch(TestCase):
    # 与 sample_data/pool_allocation.json 的真实分数/容量同构。
    TRAP_POOLS = [
        pool('P1-NORTH', 2, [('replacement-a', 3.848036), ('replacement-b', 3.185938)]),
        pool('P2-SOUTH', 2, [('replacement-a', 3.848036), ('replacement-b', 3.185938)]),
        pool('P3-EAST', 3, [('replacement-a', 3.748036), ('replacement-b', 3.088796)]),
    ]
    TRAP_CAPS = {'replacement-a': 3, 'replacement-b': 4}

    def test_global_search_recovers_bundle_greedy_misses(self):
        # TRAP-61：三个池都最想要 a；a 容量 3。
        # 朴素“逐池定第一”把 2+2+3=7 套全压给 a（超 4 套）；
        # 无回溯的容量贪心在 P3 处失败；全局搜索找到唯一整单组合：
        # 3 套的 P3 独占 a×3，两个 2 套池共享 b×4。
        outcome = plan_batch(self.TRAP_POOLS, self.TRAP_CAPS)
        self.assertEqual(outcome['status'], 'complete')
        self.assertEqual(outcome['decision'], 'issue_full_order')
        chosen = {line['pool']: (line['parts_code'], line['sets']) for line in outcome['lines']}
        self.assertEqual(chosen, {
            'P1-NORTH': ('replacement-b', 2),
            'P2-SOUTH': ('replacement-b', 2),
            'P3-EAST': ('replacement-a', 3),
        })
        self.assertEqual(outcome['diagnostics']['selection']['complete_combinations'], 1)
        violations = outcome['diagnostics']['naive_top']['capacity_violations']
        self.assertEqual(violations, [{'parts_code': 'replacement-a', 'cap': 3,
                                       'demand': 7, 'excess': 4}])
        greedy = outcome['diagnostics']['sequential_greedy']
        self.assertEqual([item['pool'] for item in greedy['unassigned']], ['P3-EAST'])
        self.assertEqual([(line['pool'], line['parts_code']) for line in greedy['lines']],
                         [('P1-NORTH', 'replacement-a'), ('P2-SOUTH', 'replacement-b')])
        assert_within_caps(self, outcome, self.TRAP_CAPS)

    def test_capacity_is_hard_aggregate_limit(self):
        # TRAP-62：任意返回方案的跨池合计都不得超 cap。
        pools = [pool('A', 3, [('x', 9), ('y', 1)]),
                 pool('B', 2, [('x', 8), ('y', 7)]),
                 pool('C', 2, [('y', 6), ('x', 1)])]
        outcome = plan_batch(pools, {'x': 3, 'y': 4})
        self.assertEqual(outcome['status'], 'complete')
        assert_within_caps(self, outcome, {'x': 3, 'y': 4})
        usage = {row['parts_code']: row['allocated'] for row in outcome['capacity']}
        self.assertEqual(usage, {'x': 3, 'y': 4})

    def test_pool_never_uses_unvalidated_code(self):
        # TRAP-63：每个池的可行域就是它自己的候选集合。
        pools = [pool('A', 1, [('only-a', 5)]),
                 pool('B', 1, [('only-b', 5)]),
                 pool('C', 1, [('only-a', 4), ('only-b', 4)])]
        outcome = plan_batch(pools, {'only-a': 10, 'only-b': 10})
        allowed = {p.pool: {o.code for o in p.offers} for p in pools}
        for line in outcome['lines']:
            self.assertIn(line['parts_code'], allowed[line['pool']])
        chosen = {line['pool']: line['parts_code'] for line in outcome['lines']}
        self.assertEqual(chosen['A'], 'only-a')
        self.assertEqual(chosen['B'], 'only-b')

    def test_deterministic_tie_break(self):
        pools = [pool('A', 1, [('x', 5.0), ('y', 5.0)]),
                 pool('B', 1, [('x', 5.0), ('y', 5.0)])]
        first = json.dumps(plan_batch(pools, {'x': 1, 'y': 1}), sort_keys=True)
        second = json.dumps(plan_batch(pools, {'x': 1, 'y': 1}), sort_keys=True)
        self.assertEqual(first, second)

    def test_unknown_capacity_code_is_tracked_as_unlimited(self):
        pools = [pool('A', 5, [('mystery', 1.0)])]
        outcome = plan_batch(pools, {})
        self.assertEqual(outcome['status'], 'complete')
        self.assertEqual(outcome['lines'][0]['parts_code'], 'mystery')
        self.assertIsNone(outcome['capacity'][0]['cap'])


class TestPartialAndGaps(TestCase):
    def test_partial_defers_shortfall_pool_with_gap(self):
        # TRAP-64：P1 唯一校验通过的 x 现货只有 2 套却要 3 套；
        # P2 的 y 可配齐。最大覆盖先保 P2，P1 暂缓并标出 x 缺口 1 套。
        pools = [pool('P1', 3, [('x', 5.0)]), pool('P2', 1, [('y', 1.0)])]
        outcome = plan_batch(pools, {'x': 2, 'y': 1})
        self.assertEqual(outcome['status'], 'partial')
        self.assertEqual(outcome['decision'], 'defer_shortfall')
        self.assertEqual([line['pool'] for line in outcome['lines']], ['P2'])
        self.assertEqual(outcome['lines'][0]['parts_code'], 'y')
        self.assertEqual(len(outcome['deferred']), 1)
        deferred = outcome['deferred'][0]
        self.assertEqual(deferred['pool'], 'P1')
        self.assertEqual(deferred['reason'], 'capacity_shortage')
        gap = deferred['gap']
        self.assertEqual(gap['required_sets'], 3)
        self.assertEqual(gap['best_available'], 2)
        self.assertEqual(gap['shortfall_sets'], 1)
        option = gap['candidate_options'][0]
        self.assertEqual(option['parts_code'], 'x')
        self.assertEqual(option['cap'], 2)
        self.assertEqual(option['available'], 2)
        self.assertEqual(option['shortfall'], 1)
        self.assertEqual(outcome['totals']['covered_pools'], 1)
        self.assertEqual(outcome['totals']['deferred_pools'], 1)
        assert_within_caps(self, outcome, {'x': 2, 'y': 1})

    def test_empty_candidate_pool_is_deferred_with_reason(self):
        pools = [pool('EMPTY', 1, []), pool('OK', 1, [('z', 1.0)])]
        outcome = plan_batch(pools, {'z': 1})
        self.assertEqual(outcome['status'], 'partial')
        self.assertEqual([line['pool'] for line in outcome['lines']], ['OK'])
        deferred = outcome['deferred'][0]
        self.assertEqual(deferred['pool'], 'EMPTY')
        self.assertEqual(deferred['reason'], 'no_validated_parts')
        self.assertEqual(deferred['gap']['shortfall_sets'], 1)

    def test_all_or_nothing_withholds_all_lines(self):
        pools = [pool('P1', 3, [('x', 5.0)]), pool('P2', 1, [('y', 1.0)])]
        outcome = plan_batch(pools, {'x': 2, 'y': 1}, partial_mode='all_or_nothing')
        self.assertEqual(outcome['status'], 'partial')
        self.assertEqual(outcome['lines'], [])
        self.assertEqual([item['pool'] for item in outcome['deferred']], ['P1'])
        effort = outcome['diagnostics']['max_coverage_plan']
        self.assertEqual([(line['pool'], line['parts_code']) for line in effort], [('P2', 'y')])

    def test_max_coverage_prefers_more_pools(self):
        # 四个池总需求 8 套、总容量 7 套，最多覆盖 3 个池。
        pools = [pool('P1', 2, [('a', 3.8), ('b', 3.1)]),
                 pool('P2', 2, [('a', 3.8), ('b', 3.1)]),
                 pool('P3', 3, [('a', 3.7), ('b', 3.0)]),
                 pool('P4', 1, [('b', 3.1)])]
        outcome = plan_batch(pools, {'a': 3, 'b': 4})
        self.assertEqual(outcome['status'], 'partial')
        self.assertEqual(outcome['totals']['covered_pools'], 3)
        self.assertEqual(outcome['totals']['deferred_pools'], 1)
        assert_within_caps(self, outcome, {'a': 3, 'b': 4})


class TestFairnessRerank(TestCase):
    FAIR_POOLS = [
        pool('P1', 1, [('x', 100.0), ('y', 90.0)]),
        pool('P2', 1, [('x', 10.0), ('y', 1.0)]),
        pool('P3', 1, [('y', 50.0), ('x', 0.0)]),
    ]
    FAIR_CAPS = {'x': 1, 'y': 2}

    def test_balanced_guard_rejects_total_max_sacrifice(self):
        # TRAP-65：纯总分最高的组合是 P1->x(100)、P2->y(1)、P3->y(50)=151，
        # 但 P2 相对自身首选失分 90%，属于“明显更差的料号”。
        # 默认 balanced 的 20% 相对让步下限剔除它，改选总分仅少 1 分、
        # 每个池都在可接受区间的组合 P1->y、P2->x、P3->y（150）。
        outcome = plan_batch(self.FAIR_POOLS, self.FAIR_CAPS, FairnessConfig())
        self.assertEqual(outcome['status'], 'complete')
        chosen = {line['pool']: line['parts_code'] for line in outcome['lines']}
        self.assertEqual(chosen, {'P1': 'y', 'P2': 'x', 'P3': 'y'})
        selection = outcome['diagnostics']['selection']
        self.assertTrue(selection['fairness_rerank'])
        self.assertFalse(selection['guard_relaxed'])
        self.assertEqual(selection['total_score'], 150.0)
        self.assertEqual(selection['total_max_score'], 151.0)
        self.assertEqual(selection['total_max_choice'],
                         {'P1': 'x', 'P2': 'y', 'P3': 'y'})
        # P2 拿到的正是其首选 x。
        p2 = next(line for line in outcome['lines'] if line['pool'] == 'P2')
        self.assertEqual(p2['local_rank'], 1)
        self.assertEqual(p2['relative_gap'], 0.0)

    def test_total_policy_reproduces_high_score_unfair_assignment(self):
        policy = FairnessConfig(policy='total', max_relative_regret=None, max_regret=None)
        outcome = plan_batch(self.FAIR_POOLS, self.FAIR_CAPS, policy)
        chosen = {line['pool']: line['parts_code'] for line in outcome['lines']}
        self.assertEqual(chosen, {'P1': 'x', 'P2': 'y', 'P3': 'y'})
        self.assertFalse(outcome['diagnostics']['selection']['fairness_rerank'])

    def test_fair_policy_protects_worst_pool(self):
        policy = FairnessConfig(policy='fair', max_relative_regret=None, max_regret=None)
        outcome = plan_batch(self.FAIR_POOLS, self.FAIR_CAPS, policy)
        chosen = {line['pool']: line['parts_code'] for line in outcome['lines']}
        self.assertEqual(chosen, {'P1': 'y', 'P2': 'x', 'P3': 'y'})


class TestBatchContract(TestCase):
    def test_sample_batches_parse(self):
        for path in (BATCH_COMPLETE, BATCH_SHORTAGE):
            batch = parse_batch(json.loads(path.read_text(encoding='utf-8')))
            self.assertGreaterEqual(len(batch.pools), 1)

    def test_unknown_top_field_rejected(self):
        raw = json.loads(BATCH_COMPLETE.read_text(encoding='utf-8'))
        raw['extra'] = 1
        with self.assertRaises(ContractError) as seen:
            parse_batch(raw)
        self.assertEqual(seen.exception.code, 'unknown_batch_field')

    def test_duplicate_pool_rejected(self):
        raw = json.loads(BATCH_COMPLETE.read_text(encoding='utf-8'))
        raw['pools'][1]['pool'] = raw['pools'][0]['pool']
        with self.assertRaises(ContractError) as seen:
            parse_batch(raw)
        self.assertEqual(seen.exception.code, 'duplicate_pool')

    def test_sets_must_be_positive_integer(self):
        raw = json.loads(BATCH_COMPLETE.read_text(encoding='utf-8'))
        raw['pools'][0]['sets'] = 0
        with self.assertRaises(ContractError) as seen:
            parse_batch(raw)
        self.assertEqual(seen.exception.code, 'invalid_sets')
        raw = json.loads(BATCH_COMPLETE.read_text(encoding='utf-8'))
        raw['pools'][0]['sets'] = 1.5
        with self.assertRaises(ContractError):
            parse_batch(raw)

    def test_stock_caps_and_fairness_validation(self):
        raw = json.loads(BATCH_COMPLETE.read_text(encoding='utf-8'))
        raw['stock_caps'] = {'bad code!': 3}
        with self.assertRaises(ContractError) as seen:
            parse_batch(raw)
        self.assertEqual(seen.exception.code, 'invalid_key')
        raw = json.loads(BATCH_COMPLETE.read_text(encoding='utf-8'))
        raw['stock_caps'] = {'replacement-a': -1}
        with self.assertRaises(ContractError) as seen:
            parse_batch(raw)
        self.assertEqual(seen.exception.code, 'invalid_stock_cap')
        raw = json.loads(BATCH_COMPLETE.read_text(encoding='utf-8'))
        raw['fairness'] = {'policy': 'whatever'}
        with self.assertRaises(ContractError) as seen:
            parse_batch(raw)
        self.assertEqual(seen.exception.code, 'invalid_fairness_policy')

    def test_sets_default_to_necessary_units(self):
        raw = json.loads(BATCH_COMPLETE.read_text(encoding='utf-8'))
        del raw['pools'][0]['sets']
        batch = parse_batch(raw)
        self.assertEqual(batch.pools[0].sets, 2)


class TestAllocationServiceWithLedger(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'desk.sqlite3'
        self.desk = DiffuserDesk(self.db)
        self.sample = json.loads(SAMPLE_LEDGER.read_text(encoding='utf-8'))
        self.desk.publish(self.sample['seed'])

    def _fresh_lookup_codes(self, pool_entry):
        request = dict(pool_entry['request'])
        request['actor'] = 'operator'
        return [row['parts_code'] for row in self.desk.lookup(request)['result']]

    def test_complete_batch_end_to_end(self):
        batch = json.loads(BATCH_COMPLETE.read_text(encoding='utf-8'))
        outcome = self.desk.allocate(batch)
        self.assertEqual(outcome['status'], 'complete')
        self.assertEqual(outcome['decision'], 'issue_full_order')
        chosen = {line['pool']: (line['parts_code'], line['sets'])
                  for line in outcome['recommendation']['lines']}
        self.assertEqual(chosen, {
            'P1-NORTH': ('replacement-b', 2),
            'P2-SOUTH': ('replacement-b', 2),
            'P3-EAST': ('replacement-a', 3),
        })
        capacity = {row['parts_code']: row for row in outcome['recommendation']['capacity']}
        self.assertEqual((capacity['replacement-a']['cap'], capacity['replacement-a']['allocated']), (3, 3))
        self.assertEqual((capacity['replacement-b']['cap'], capacity['replacement-b']['allocated']), (4, 4))
        # TRAP-63：每行料号都必须在该池自己的 cross-fit 结果里。
        entries = {item['pool']: item for item in batch['pools']}
        for trace in outcome['inquiry']:
            fresh = self._fresh_lookup_codes(entries[trace['pool']])
            self.assertEqual(trace['candidate_codes'], fresh)
            line = next(line for line in outcome['recommendation']['lines']
                        if line['pool'] == trace['pool'])
            self.assertIn(line['parts_code'], fresh)
        self.assertEqual(outcome['diagnostics']['naive_top']['capacity_violations'][0]['parts_code'],
                         'replacement-a')
        self.assertEqual(outcome['diagnostics']['sequential_greedy']['unassigned'][0]['pool'], 'P3-EAST')
        # 输出必须是可严格 JSON 序列化的普通数据。
        json.dumps(outcome, ensure_ascii=False, allow_nan=False)

    def test_shortage_batch_defers_and_marks_gap(self):
        batch = json.loads(BATCH_SHORTAGE.read_text(encoding='utf-8'))
        outcome = self.desk.allocate(batch)
        self.assertEqual(outcome['status'], 'partial')
        self.assertEqual(outcome['decision'], 'defer_shortfall')
        chosen = {line['pool']: line['parts_code'] for line in outcome['recommendation']['lines']}
        self.assertEqual(chosen, {'P1-MAIN': 'replacement-a', 'P3-LOW-LOSS-B': 'replacement-b'})
        self.assertEqual([item['pool'] for item in outcome['deferred']], ['P2-LOW-LOSS-A'])
        deferred = outcome['deferred'][0]
        self.assertEqual(deferred['reason'], 'capacity_shortage')
        self.assertEqual(deferred['gap']['shortfall_sets'], 1)
        option = deferred['gap']['candidate_options'][0]
        self.assertEqual(option['parts_code'], 'replacement-b')
        self.assertEqual(option['cap'], 4)
        self.assertEqual(option['allocated_to_plan'], 2)
        self.assertEqual(option['available'], 2)
        self.assertEqual(option['shortfall'], 1)
        # 被暂缓池只有低压损校验通过的 b，a 已被 pressure_loss 规则淘汰。
        trace = next(item for item in outcome['inquiry'] if item['pool'] == 'P2-LOW-LOSS-A')
        self.assertEqual(trace['candidate_codes'], ['replacement-b'])
        self.assertIn('pressure_loss_constraint', trace['rejected_reasons'])
        for row in outcome['recommendation']['capacity']:
            if row['cap'] is not None:
                self.assertLessEqual(row['allocated'], row['cap'])
        entries = {item['pool']: item for item in batch['pools']}
        for line in outcome['recommendation']['lines']:
            fresh = self._fresh_lookup_codes(entries[line['pool']])
            self.assertIn(line['parts_code'], fresh)
        json.dumps(outcome, ensure_ascii=False, allow_nan=False)

    def test_request_cap_override_is_enforced(self):
        batch = json.loads(BATCH_COMPLETE.read_text(encoding='utf-8'))
        batch['stock_caps'] = {'replacement-b': 0}
        outcome = self.desk.allocate(batch)
        self.assertEqual(outcome['batch']['request_cap_overrides']['replacement-b'], 0)
        self.assertTrue(all(line['parts_code'] != 'replacement-b'
                            for line in outcome['recommendation']['lines']))
        for row in outcome['recommendation']['capacity']:
            if row['parts_code'] == 'replacement-b':
                self.assertEqual(row['allocated'], 0)


class TestAllocationCliAndHttp(TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / 'cli.sqlite3'
        self.desk = DiffuserDesk(self.db)
        self.desk.publish(json.loads(SAMPLE_LEDGER.read_text(encoding='utf-8'))['seed'])

    def test_cli_allocate_command(self):
        source = ROOT / 'src'
        env = dict(os.environ, PYTHONPATH=str(source))
        result = subprocess.run(
            [sys.executable, '-m', 'diffuserdesk', '--db', str(self.db),
             'allocate', str(BATCH_COMPLETE)],
            cwd=source, check=True, capture_output=True, text=True, timeout=20, env=env)
        snapshot = json.loads(result.stdout)
        self.assertEqual(snapshot['status'], 'complete')
        self.assertEqual(len(snapshot['recommendation']['lines']), 3)

    def test_http_route_requires_identity_and_serves_plan(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), RequestHandler)
        server.desk = self.desk
        server.gateway = Gateway(str(ROOT / 'configs' / 'demo-access.json'))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        base = f'http://127.0.0.1:{server.server_address[1]}'
        body = BATCH_COMPLETE.read_bytes()

        def post(path, payload, token=None):
            request = urllib.request.Request(base + path, data=payload, method='POST',
                                           headers={'Content-Type': 'application/json'})
            if token:
                request.add_header('Authorization', f'Bearer {token}')
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    return response.status, json.loads(response.read().decode('utf-8'))
            except urllib.error.HTTPError as error:
                return error.code, json.loads(error.read().decode('utf-8'))

        status, denied = post('/api/pool-allocation', body)
        self.assertEqual(status, 401)
        self.assertEqual(denied['error']['code'], 'identity_required')

        status, plan = post('/api/pool-allocation', body, OPERATOR_TOKEN)
        self.assertEqual(status, 200, plan)
        self.assertEqual(plan['status'], 'complete')

        status, alias = post('/api/allocation', body, OPERATOR_TOKEN)
        self.assertEqual(status, 200, alias)
        self.assertEqual(alias['status'], 'complete')

        status, alias2 = post('/api/allocate', body, OPERATOR_TOKEN)
        self.assertEqual(status, 200, alias2)
        self.assertEqual(alias2['status'], 'complete')

        with urllib.request.urlopen(base + '/routes', timeout=10) as response:
            routes = json.loads(response.read().decode('utf-8'))
        self.assertIn({'method': 'POST', 'path': '/api/pool-allocation', 'permission': 'reader'},
                      routes['routes'])
        server.shutdown()
        thread.join(timeout=5)
