"""配货编排：逐池复用现有询料接口，再交给全局规划器。

不新写任何校验逻辑——每个池的候选料号完全来自 ``DiffuserDesk.lookup``
（即 ``POST /api/cross-fit`` 的同一条业务路径：词条改写、倒排召回、
螺纹/风量/转接/审批/交付门槛全部生效）。容量上限优先取批次
``stock_caps`` 覆盖值，否则取该版本目录行的 ``stocked_units``。
"""

from __future__ import annotations

from .contracts import PoolBatch, PoolEntry, parse_batch
from .planner import Offer, PoolSpec, plan_batch


def catalog_caps(desk, revision=None):
    """从台账当前（或指定）发布版本的目录剖面读取现货容量。"""
    with desk.journal.transaction() as db:
        if revision is None:
            revision = desk.journal.head(db)
        source = desk.journal.read_profiles(db, revision)
    profile = source.get('diffuser_catalog')
    caps = {}
    if not profile:
        return caps, revision
    for row in profile[2]:
        stock = row.get('stocked_units') if isinstance(row, dict) else None
        if isinstance(stock, (int, float)) and not isinstance(stock, bool) \
                and float(stock).is_integer() and stock >= 0:
            caps[row['ref']] = int(stock)
    return caps, revision


def _pool_inquiry(batch: PoolBatch, entry: PoolEntry, actor: str | None):
    request = dict(entry.request)
    if batch.at is not None and 'at' not in request:
        request['at'] = batch.at
    # 配货套数与该池询料的 necessary_units 必须同源：单池现货下限校验
    # 与跨池容量合计都按同一套数计算。
    facts = dict(request.get('facts') or {})
    facts['necessary_units'] = float(entry.sets)
    request['facts'] = facts
    return request


def run_allocation(desk, raw, actor=None):
    batch = parse_batch(raw)
    effective_actor = actor or batch.actor

    base_caps, head_revision = catalog_caps(desk)
    caps = dict(base_caps)
    caps.update(batch.stock_caps)

    pools = []
    inquiry_trace = []
    pool_revisions = []
    for entry in batch.pools:
        inquiry = _pool_inquiry(batch, entry, effective_actor)
        looked = desk.lookup(inquiry, effective_actor)
        pool_revisions.append(looked['revision'])
        offers = []
        seen_codes = set()
        for record in looked.get('result', []):
            code = record.get('parts_code')
            if not code or code in seen_codes:
                continue
            seen_codes.add(code)
            offers.append(Offer(code=code, score=float(record['score']),
                                label=record.get('label'), group=record.get('group')))
        pools.append(PoolSpec(pool=entry.pool, sets=entry.sets,
                              offers=tuple(offers), label=entry.label))
        inquiry_trace.append({
            'pool': entry.pool,
            'label': entry.label,
            'sets': entry.sets,
            'revision': looked['revision'],
            'decision': looked.get('context', {}).get('decision'),
            'candidate_codes': [offer.code for offer in offers],
            'rejected_reasons': dict(sorted(looked.get('reasons', {}).items())),
        })

    missing_cap = sorted({offer.code for pool in pools for offer in pool.offers
                          if offer.code not in caps})
    plan = plan_batch(pools, caps, fairness=batch.fairness, partial_mode=batch.partial_mode)

    revisions = sorted(set(pool_revisions))
    response = {
        'revision': head_revision if len(revisions) > 1 else pool_revisions[0],
        'batch': {'actor': batch.actor, 'at': batch.at, 'scope': batch.scope,
                  'pools': len(batch.pools), 'partial_mode': batch.partial_mode,
                  'cap_source': 'request_overrides+catalog_stocked_units',
                  'request_cap_overrides': dict(sorted(batch.stock_caps.items()))},
        'status': plan['status'],
        'decision': plan['decision'],
        'summary': _summary(plan),
        'recommendation': {'lines': plan['lines'], 'capacity': plan['capacity'],
                            'totals': plan['totals']},
        'deferred': plan['deferred'],
        'inquiry': inquiry_trace,
        'diagnostics': plan['diagnostics'],
    }
    if len(revisions) > 1:
        response['batch']['pool_revisions'] = pool_revisions
    if missing_cap:
        response['batch']['uncapped_codes'] = missing_cap
    return response


def _summary(plan):
    totals = plan['totals']
    if plan['status'] == 'complete':
        worst = plan['diagnostics']['selection'].get('worst_relative_gap', 0.0)
        return (f"整单配齐：{totals['pools']} 个曝气池共 {totals['sets']} 套，"
                f"按全局容量约束给出 {len(plan['lines'])} 行料号建议；"
                f"单池相对自身首选的最大让步 {worst:.1%}。")
    deferred = plan['deferred']
    names = '、'.join(item['pool'] for item in deferred) or '无'
    gaps = []
    for item in deferred:
        gaps.append(f"{item['pool']} 缺 {item['gap']['shortfall_sets']} 套")
    return (f"整单无法配齐：覆盖 {totals['covered_pools']}/{totals['pools']} 个池，"
            f"暂缓缺料池 {names}（{'；'.join(gaps)}），缺口已逐料号标明。")
