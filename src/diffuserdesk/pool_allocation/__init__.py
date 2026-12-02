"""多曝气池替换件配货建议：复用 cross-fit 询料结果做全局容量编排。"""

from .contracts import FairnessConfig, PoolBatch, PoolEntry, parse_batch
from .planner import Offer, PoolSpec, plan_batch, solve_complete, solve_partial
from .service import run_allocation

__all__ = ('FairnessConfig', 'PoolBatch', 'PoolEntry', 'parse_batch', 'Offer',
           'PoolSpec', 'plan_batch', 'solve_complete', 'solve_partial', 'run_allocation')
