"""多曝气池配货批次的请求契约。

批次中的每个池都携带一份与 ``POST /api/cross-fit`` 同形的询料请求，
配货编排逐池调用现有询料路径，只把该池校验通过的料号交给全局规划器。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..schema import ContractError, instant, key, number, text


BATCH_FIELDS = {'actor', 'at', 'scope', 'stock_caps', 'fairness', 'partial_mode', 'pools'}
POOL_FIELDS = {'pool', 'label', 'sets', 'request'}
FAIRNESS_FIELDS = {'policy', 'max_regret', 'max_relative_regret'}
POLICIES = ('balanced', 'total', 'fair')
PARTIAL_MODES = ('max_coverage', 'all_or_nothing')

MAX_POOLS = 24
MAX_CAP_ENTRIES = 128
MAX_SETS = 5000
DEFAULT_FAIR_RELATIVE = 0.2


@dataclass(frozen=True, slots=True)
class FairnessConfig:
    policy: str = 'balanced'
    max_regret: float | None = None
    max_relative_regret: float | None = DEFAULT_FAIR_RELATIVE

    def guard(self):
        return self.max_regret, self.max_relative_regret


@dataclass(frozen=True, slots=True)
class PoolEntry:
    pool: str
    label: str
    sets: int
    request: dict


@dataclass(frozen=True, slots=True)
class PoolBatch:
    actor: str
    at: int | None
    scope: str
    stock_caps: dict[str, int]
    fairness: FairnessConfig
    partial_mode: str
    pools: tuple[PoolEntry, ...] = field(default_factory=tuple)


def _sets(value, name):
    if type(value) is bool:
        raise ContractError('invalid_sets', name)
    if type(value) is int:
        amount = value
    elif type(value) is float:
        amount = value
    else:
        raise ContractError('invalid_sets', name)
    if not 1 <= amount <= MAX_SETS or float(amount) != int(amount):
        raise ContractError('invalid_sets', f'{name} must be a positive integer up to {MAX_SETS}')
    return int(amount)


def parse_fairness(raw):
    if raw is None:
        return FairnessConfig()
    if not isinstance(raw, dict):
        raise ContractError('invalid_fairness', 'fairness must be an object')
    unexpected = set(raw) - FAIRNESS_FIELDS
    if unexpected:
        raise ContractError('unknown_fairness_field', min(unexpected))
    policy = raw.get('policy', 'balanced')
    if policy not in POLICIES:
        raise ContractError('invalid_fairness_policy', policy)
    max_regret = raw.get('max_regret')
    if max_regret is not None:
        max_regret = number(max_regret, 'max_regret', 0, 1000)
    max_relative = raw.get('max_relative_regret', DEFAULT_FAIR_RELATIVE)
    if max_relative is not None:
        max_relative = number(max_relative, 'max_relative_regret', 0, 1)
    return FairnessConfig(policy=policy, max_regret=max_regret, max_relative_regret=max_relative)


def parse_stock_caps(raw):
    if raw is None:
        return {}
    if not isinstance(raw, dict) or len(raw) > MAX_CAP_ENTRIES:
        raise ContractError('invalid_stock_caps', f'stock_caps must be an object with at most {MAX_CAP_ENTRIES} keys')
    caps = {}
    for code, cap in raw.items():
        reference = key(code, 'stock_cap_ref')
        if type(cap) is bool or type(cap) is not int or not 0 <= cap <= 100_000:
            raise ContractError('invalid_stock_cap', reference)
        caps[reference] = cap
    return caps


def parse_batch(raw):
    if not isinstance(raw, dict):
        raise ContractError('invalid_pool_batch', 'batch document must be a JSON object')
    unexpected = set(raw) - BATCH_FIELDS
    if unexpected:
        raise ContractError('unknown_batch_field', min(unexpected))
    pools_raw = raw.get('pools')
    if not isinstance(pools_raw, list) or not 1 <= len(pools_raw) <= MAX_POOLS:
        raise ContractError('invalid_pool_list', f'pools must contain 1..{MAX_POOLS} entries')

    actor = key(raw.get('actor', 'operator'), 'actor')
    at = instant(raw['at'], 'at') if raw.get('at') is not None else None
    scope = key(raw.get('scope', 'desk'), 'scope')
    stock_caps = parse_stock_caps(raw.get('stock_caps'))
    fairness = parse_fairness(raw.get('fairness'))
    partial_mode = raw.get('partial_mode', 'max_coverage')
    if partial_mode not in PARTIAL_MODES:
        raise ContractError('invalid_partial_mode', partial_mode)

    entries = []
    seen = set()
    for position, item in enumerate(pools_raw, 1):
        if not isinstance(item, dict):
            raise ContractError('invalid_pool_entry', str(position))
        unknown = set(item) - POOL_FIELDS
        if unknown:
            raise ContractError('unknown_pool_field', min(unknown))
        pool_id = key(item.get('pool'), f'pools[{position}].pool')
        if pool_id in seen:
            raise ContractError('duplicate_pool', pool_id)
        seen.add(pool_id)
        label = text(item['label'], f'pools[{position}].label', 160) if item.get('label') is not None else pool_id
        request = item.get('request')
        if not isinstance(request, dict):
            raise ContractError('invalid_pool_request', pool_id)
        facts = request.get('facts')
        inferred = None
        if isinstance(facts, dict) and facts.get('necessary_units') is not None:
            inferred = facts['necessary_units']
        sets = _sets(item.get('sets', inferred), f'{pool_id}.sets')
        entries.append(PoolEntry(pool=pool_id, label=label, sets=sets, request=request))
    return PoolBatch(actor=actor, at=at, scope=scope, stock_caps=stock_caps,
                     fairness=fairness, partial_mode=partial_mode, pools=tuple(entries))
