"""跨池配货规划器（纯标准库、确定性）。

业务约束（对应任务描述中的四条硬规则）：

1. 每个池只能选择本池询料校验通过的料号（``Pool.offers`` 即该池
   ``/api/cross-fit`` 结果里的候选）。
2. 同一料号跨池的套数合计不得超过现货容量上限 ``caps[code]``；
   超容量组合在搜索中直接剪枝，永远不会出现在建议里。
3. 先用全局回溯求“所有池都配齐”的完整组合；逐池贪心（先定本池
   排序最靠前的料号）没有回溯，可能把容量占死而漏掉可凑齐整单的
   交换组合，因此同时输出两种贪心基线作对照。
4. 完整组合不唯一时，按公平性策略重排：默认 ``balanced`` 先设每池
   相对自身最高分的让步上限（ fairness floor），在可接受区间内最大化
   整单适配总分；若不存在满足下限的组合，则退回公平优先（最大化
   最弱势池的相对处境）。``total`` 为纯总分（用于复现“总分高但某池
   摊上明显更差料号”的反例），``fair`` 为公平优先。

全部池无法配齐时，求最大覆盖子集，未覆盖的池进入 ``deferred`` 并
给出逐料号的缺口明细。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

from .contracts import FairnessConfig


@dataclass(frozen=True, slots=True)
class Offer:
    code: str
    score: float
    label: str | None = None
    group: str | None = None


@dataclass(frozen=True, slots=True)
class PoolSpec:
    pool: str
    sets: int
    offers: tuple[Offer, ...]
    label: str = ''


def ranked_offers(pool):
    """本池候选按询料排序信号（分数降序，同分按料号升序）。"""
    return tuple(sorted(pool.offers, key=lambda offer: (-offer.score, offer.code)))


def _normalize(pools):
    normalized = []
    for pool in pools:
        best_by_code = {}
        for offer in pool.offers:
            existing = best_by_code.get(offer.code)
            if existing is None or offer.score > existing.score:
                best_by_code[offer.code] = offer
        offers = tuple(best_by_code.values())
        normalized.append(PoolSpec(pool.pool, pool.sets, offers, pool.label or pool.pool))
    return normalized


def _signature(choice):
    return tuple(code or '' for code in choice)


def _pool_metrics(pool, code):
    ranked = ranked_offers(pool)
    offer = next(item for item in ranked if item.code == code)
    rank = next(index for index, item in enumerate(ranked, 1) if item.code == code)
    best = ranked[0].score
    worst = min(item.score for item in ranked)
    gap = best - offer.score
    spread = best - worst
    relative = gap / abs(best) if abs(best) > 1e-12 else 0.0
    concession = gap / spread if spread > 1e-12 else 0.0
    return offer, rank, best, gap, relative, concession


def _choice_metrics(pools, choice):
    total = 0.0
    worst_gap = 0.0
    worst_relative = 0.0
    worst_concession = 0.0
    total_regret = 0.0
    for pool, code in zip(pools, choice):
        if code is None:
            continue
        _, _, _, gap, relative, concession = _pool_metrics(pool, code)
        total += next(o.score for o in pool.offers if o.code == code)
        worst_gap = max(worst_gap, gap)
        worst_relative = max(worst_relative, relative)
        worst_concession = max(worst_concession, concession)
        total_regret += gap
    return {
        'total': total,
        'worst_gap': worst_gap,
        'worst_relative': worst_relative,
        'worst_concession': worst_concession,
        'total_regret': total_regret,
    }


def _guard_passes(metrics, fairness):
    max_regret, max_relative = fairness.guard()
    if max_regret is not None and metrics['worst_gap'] > max_regret + 1e-9:
        return False
    if max_relative is not None and metrics['worst_relative'] > max_relative + 1e-9:
        return False
    return True


# ---------------------------------------------------------------------------
# 贪心基线（任务描述中的反模式，仅用于对照与诊断）
# ---------------------------------------------------------------------------

def naive_top_plan(pools, caps):
    """逐池直接取本池排序第一的料号，不考虑跨池容量。"""
    choices = {}
    usage = Counter()
    for pool in pools:
        if not pool.offers:
            choices[pool.pool] = None
            continue
        top = ranked_offers(pool)[0]
        choices[pool.pool] = top.code
        usage[top.code] += pool.sets
    violations = []
    for code, demand in sorted(usage.items()):
        cap = caps.get(code)
        if cap is not None and demand > cap:
            violations.append({'parts_code': code, 'cap': cap, 'demand': demand, 'excess': demand - cap})
    lines = [{'pool': pool.pool, 'label': pool.label, 'sets': pool.sets,
              'parts_code': choices[pool.pool],
              'score': round(ranked_offers(pool)[0].score, 8) if pool.offers else None}
             for pool in pools]
    return {'strategy': 'top_ranked_per_pool', 'choices': choices, 'lines': lines,
            'usage': dict(sorted(usage.items())), 'capacity_violations': violations}


def sequential_greedy(pools, caps, order=None):
    """带容量检查的逐池贪心：当前池选仍有容量的最高分料号，无回溯。"""
    order = tuple(range(len(pools))) if order is None else tuple(order)
    remaining = dict(caps)
    usage = Counter()
    lines = []
    unassigned = []
    for index in order:
        pool = pools[index]
        picked = None
        options = []
        for offer in ranked_offers(pool):
            cap = caps.get(offer.code)
            available = None if cap is None else remaining.get(offer.code, cap)
            options.append({'parts_code': offer.code, 'score': round(offer.score, 8),
                            'cap': cap, 'available': available,
                            'shortfall': 0 if available is None else max(0, pool.sets - available)})
            if picked is None and (cap is None or available >= pool.sets):
                picked = offer
        if picked is None:
            reason = 'no_validated_offer' if not pool.offers else 'capacity_exhausted'
            unassigned.append({'pool': pool.pool, 'label': pool.label, 'sets': pool.sets,
                               'reason': reason, 'options': options})
            continue
        cap = caps.get(picked.code)
        if cap is not None:
            remaining[picked.code] = remaining.get(picked.code, cap) - pool.sets
        usage[picked.code] += pool.sets
        lines.append({'pool': pool.pool, 'label': pool.label, 'sets': pool.sets,
                      'parts_code': picked.code, 'score': round(picked.score, 8)})
    return {'strategy': 'sequential_best_fit_no_backtrack', 'lines': lines, 'unassigned': unassigned,
            'usage': dict(sorted(usage.items())), 'remaining': {k: v for k, v in sorted(remaining.items())}}


# ---------------------------------------------------------------------------
# 全局精确搜索
# ---------------------------------------------------------------------------

def _search_order(pools):
    """候选少、需求量大的池先搜索，尽早触发容量剪枝；不改变池身份映射。"""
    return tuple(sorted(range(len(pools)),
                        key=lambda i: (len(pools[i].offers), -pools[i].sets, pools[i].pool)))


def solve_complete(pools, caps):
    """枚举所有满足容量的“每池一个料号”完整组合。

    返回 ``(choices, leaves)``，``choices`` 为每个组合的料号元组列表
    （按池原始顺序）；无可行组合时返回 ``(None, leaves)``。
    """
    order = _search_order(pools)
    remaining = dict(caps)
    choice = [None] * len(pools)
    choices = []
    leaves = 0

    def dfs(position):
        nonlocal leaves
        if position == len(order):
            leaves += 1
            choices.append(tuple(choice))
            return
        index = order[position]
        pool = pools[index]
        for offer in ranked_offers(pool):
            cap = caps.get(offer.code)
            if cap is not None and remaining.get(offer.code, cap) < pool.sets:
                continue
            choice[index] = offer.code
            if cap is not None:
                remaining[offer.code] = remaining.get(offer.code, cap) - pool.sets
            dfs(position + 1)
            if cap is not None:
                remaining[offer.code] = remaining.get(offer.code, cap) + pool.sets
            choice[index] = None

    dfs(0)
    return (choices if choices else None), leaves


def _total_key(choice, pools):
    metrics = _choice_metrics(pools, choice)
    return (-metrics['total'], metrics['worst_concession'], metrics['total_regret'], _signature(choice))


def _fair_key(choice, pools):
    # 公平优先：先压下“被安排到明显更差料号”的那个池（相对自身首选的
    # 失分比例最大者），再比较绝对失分与整单总分，最后用料号签名定序。
    metrics = _choice_metrics(pools, choice)
    return (metrics['worst_relative'], metrics['worst_gap'], -metrics['total'],
            metrics['total_regret'], _signature(choice))


def select_complete(pools, choices, fairness):
    """按公平性策略从完整可行组合中选一个，返回 (choice, metrics, info)。"""
    scored = [(choice, _choice_metrics(pools, choice)) for choice in choices]
    total_best = min(scored, key=lambda item: _total_key(item[0], pools))[0]

    if fairness.policy == 'total':
        selected = total_best
        relaxed = False
        guarded_count = len(scored)
    elif fairness.policy == 'fair':
        selected = min(scored, key=lambda item: _fair_key(item[0], pools))[0]
        relaxed = False
        guarded_count = len(scored)
    else:
        guarded = [item for item in scored if _guard_passes(item[1], fairness)]
        if guarded:
            selected = min(guarded, key=lambda item: _total_key(item[0], pools))[0]
            relaxed = False
            guarded_count = len(guarded)
        else:
            selected = min(scored, key=lambda item: _fair_key(item[0], pools))[0]
            relaxed = True
            guarded_count = 0

    metrics = _choice_metrics(pools, selected)
    total_metrics = _choice_metrics(pools, total_best)
    info = {
        'policy': fairness.policy,
        'guard': {'max_regret': fairness.max_regret,
                  'max_relative_regret': fairness.max_relative_regret},
        'guard_relaxed': relaxed,
        'guarded_combinations': guarded_count,
        'complete_combinations': len(choices),
        'total_score': round(metrics['total'], 8),
        'worst_score_gap': round(metrics['worst_gap'], 8),
        'worst_relative_gap': round(metrics['worst_relative'], 8),
        'worst_concession': round(metrics['worst_concession'], 8),
        'fairness_rerank': _signature(selected) != _signature(total_best),
        'total_max_choice': {pool.pool: code for pool, code in zip(pools, total_best)},
        'total_max_score': round(total_metrics['total'], 8),
    }
    return selected, metrics, info


# ---------------------------------------------------------------------------
# 部分覆盖（配不齐时暂缓缺料池 + 缺口）
# ---------------------------------------------------------------------------

def solve_partial(pools, caps):
    """求覆盖池数最多的可行指派；同覆盖数按总分/公平/确定性排序。"""
    order = _search_order(pools)
    remaining = dict(caps)
    usage = Counter()
    choice = [None] * len(pools)
    best = None
    best_key = None
    leaves = 0

    def key_of():
        covered = sum(code is not None for code in choice)
        metrics = _choice_metrics(pools, tuple(choice))
        return (-covered, -metrics['total'], metrics['worst_concession'],
                metrics['total_regret'], _signature(tuple(choice)))

    def dfs(position):
        nonlocal best, best_key, leaves
        if position == len(order):
            leaves += 1
            key = key_of()
            if best_key is None or key < best_key:
                best_key = key
                best = tuple(choice)
            return
        index = order[position]
        pool = pools[index]
        # 分支一：为该池选择一个仍有容量的料号（高分先试，利于剪枝与早得优解）
        for offer in ranked_offers(pool):
            cap = caps.get(offer.code)
            if cap is not None and remaining.get(offer.code, cap) < pool.sets:
                continue
            choice[index] = offer.code
            if cap is not None:
                remaining[offer.code] = remaining.get(offer.code, cap) - pool.sets
            usage[offer.code] += pool.sets
            dfs(position + 1)
            usage[offer.code] -= pool.sets
            if cap is not None:
                remaining[offer.code] = remaining.get(offer.code, cap) + pool.sets
            choice[index] = None
        # 分支二：暂缓该池
        dfs(position + 1)

    dfs(0)
    return best, leaves


def _gap_for_pool(pool, caps, usage):
    options = []
    best_available = None
    for offer in ranked_offers(pool):
        cap = caps.get(offer.code)
        allocated = usage.get(offer.code, 0)
        available = None if cap is None else cap - allocated
        if available is not None:
            best_available = available if best_available is None else max(best_available, available)
        options.append({
            'parts_code': offer.code,
            'score': round(offer.score, 8),
            'cap': cap,
            'allocated_to_plan': allocated,
            'available': available,
            'shortfall': 0 if available is None else max(0, pool.sets - available),
        })
    if not pool.offers:
        reason = 'no_validated_parts'
        shortfall = pool.sets
    else:
        reason = 'capacity_shortage'
        shortfall = max(0, pool.sets - (best_available or 0))
    return {'pool': pool.pool, 'label': pool.label, 'sets': pool.sets, 'reason': reason,
            'gap': {'required_sets': pool.sets, 'best_available': best_available,
                    'shortfall_sets': shortfall, 'candidate_options': options}}


def _capacity_rows(pools, choice, caps):
    usage = Counter()
    pool_codes = {}
    for pool, code in zip(pools, choice):
        if code is not None:
            usage[code] += pool.sets
            pool_codes.setdefault(code, []).append(pool.pool)
    rows = []
    codes = set(usage)
    for pool in pools:
        for offer in pool.offers:
            codes.add(offer.code)
    for code in sorted(codes):
        cap = caps.get(code)
        allocated = usage.get(code, 0)
        rows.append({'parts_code': code, 'cap': cap, 'allocated': allocated,
                     'remaining': None if cap is None else cap - allocated,
                     'pools': sorted(pool_codes.get(code, ()))})
    return rows, usage


def _line_for(pool, code):
    offer, rank, best, gap, relative, concession = _pool_metrics(pool, code)
    return {'pool': pool.pool, 'label': pool.label, 'sets': pool.sets,
            'parts_code': offer.code, 'parts_label': offer.label, 'group': offer.group,
            'score': round(offer.score, 8), 'local_rank': rank,
            'best_score': round(best, 8), 'score_gap': round(gap, 8),
            'relative_gap': round(relative, 6), 'concession': round(concession, 6),
            'candidate_codes': [item.code for item in ranked_offers(pool)]}


def capacity_pressure(pools, caps):
    top_demand = Counter()
    for pool in pools:
        if pool.offers:
            top_demand[ranked_offers(pool)[0].code] += pool.sets
    rows = []
    for code in sorted(set(top_demand) | set(caps)):
        cap = caps.get(code)
        demand = top_demand.get(code, 0)
        rows.append({'parts_code': code, 'cap': cap, 'top_choice_demand': demand,
                     'top_choice_over_cap': cap is not None and demand > cap})
    return rows


def plan_batch(pools, caps, fairness=None, partial_mode='max_coverage'):
    """规划入口。返回可直接序列化的配货建议字典。"""
    fairness = fairness or FairnessConfig()
    pools = _normalize(pools)
    caps = {code: int(cap) for code, cap in caps.items()}
    naive = naive_top_plan(pools, caps)
    greedy = sequential_greedy(pools, caps)
    pressure = capacity_pressure(pools, caps)

    choices, complete_leaves = solve_complete(pools, caps)
    search = {'complete_combinations': complete_leaves,
              'pools': len(pools),
              'candidate_slots': sum(len(pool.offers) for pool in pools)}

    if choices is not None:
        selected, metrics, selection = select_complete(pools, choices, fairness)
        lines = [_line_for(pool, code) for pool, code in zip(pools, selected)]
        capacity, _ = _capacity_rows(pools, selected, caps)
        total_sets = sum(pool.sets for pool in pools)
        return {
            'status': 'complete',
            'decision': 'issue_full_order',
            'lines': lines,
            'deferred': [],
            'capacity': capacity,
            'totals': {'pools': len(pools), 'sets': total_sets,
                      'total_score': round(metrics['total'], 8)},
            'diagnostics': {'search': search, 'selection': selection,
                            'naive_top': naive, 'sequential_greedy': greedy,
                            'capacity_pressure': pressure},
        }

    # 整单无法配齐：最大覆盖 + 缺口标注
    best, partial_leaves = solve_partial(pools, caps)
    search['partial_leaves'] = partial_leaves
    covered_lines = []
    usage = Counter()
    for pool, code in zip(pools, best):
        if code is not None:
            covered_lines.append(_line_for(pool, code))
            usage[code] += pool.sets
    # 缺口按最大覆盖指派的最终容量用量计算，逐池给出各候选料号的差额。
    deferred = [_gap_for_pool(pool, caps, usage) for pool, code in zip(pools, best) if code is None]
    capacity, _ = _capacity_rows(pools, best, caps)

    if partial_mode == 'all_or_nothing':
        # 整单暂缓：不发出任何池的配货行，最大覆盖方案只留在诊断里供核对。
        recommendation_lines = []
        best_effort = covered_lines
    else:
        recommendation_lines = covered_lines
        best_effort = None

    covered_count = sum(code is not None for code in best)
    outcome = {
        'status': 'partial',
        'decision': 'defer_shortfall',
        'lines': recommendation_lines,
        'deferred': deferred,
        'capacity': capacity,
        'totals': {'pools': len(pools), 'covered_pools': covered_count,
                   'deferred_pools': len(pools) - covered_count,
                   'covered_sets': sum(line['sets'] for line in covered_lines),
                   'required_sets': sum(pool.sets for pool in pools)},
        'diagnostics': {'search': search,
                        'selection': {'policy': fairness.policy, 'complete_combinations': 0,
                                      'note': 'no capacity-feasible complete assignment'},
                        'naive_top': naive, 'sequential_greedy': greedy,
                        'capacity_pressure': pressure},
    }
    if best_effort is not None:
        outcome['diagnostics']['max_coverage_plan'] = best_effort
    return outcome
