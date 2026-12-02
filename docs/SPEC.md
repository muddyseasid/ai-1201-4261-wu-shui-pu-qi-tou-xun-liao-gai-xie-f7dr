# 污水曝气头询料改写接口与数据契约

法兰词条版本 → 曝气头索引切片 → 适配转接路径 → 替换料号凭据。同一查询固定读一个 SQLite 版本。配置表不变时，发布复用之前的模块版本；倒排只复制原有效切片并替换受影响的键。

## 业务请求

- `POST /api/cross-fit` 接受 `query`、`scope`、`limit`、`facts` 及可选 `thread`。`query` 最长 480 个字符，结果量上限 20。样本业务字段为 `airflow`, `thread`, `old_connection`, `necessary_units`, `required_thread_pitch`, `maximum_loss`。
- `POST /api/releases` 接受 `command`、`expected`、`reason`、按模块传递的 `operations`、`withdrawals` 或独立 `restore`。每项变更全量替换同键记录，`{"ref":"物料标识","delete":true}` 删除原记录。相同命令重试返回原回执；以同一标识提交不同内容返回 409。
- `POST /api/status` 返回已提交的版本号、当前模块摘要和最近 15 次发布。每条查询也记录版本、请求者和结果数量。有效期及窗口为 `[starts, ends)`，时间字段按 UTC 秒处理，样本用独立重放时钟。
- `POST /api/pool-allocation`（别名 `/api/allocation`，`reader` 权限；CLI 为 `allocate`/`pool-allocation`）接受多池配货批次，逐池调用与 `cross-fit` 相同的询料路径后做全局容量编排。批次顶层字段：`actor`、`at`（可选，作为缺省时钟并受重放身份约束）、`scope`、`stock_caps`（料号→现货套数上限，整数 0..100000，缺省取该版本 `diffuser_catalog.stocked_units`）、`fairness`（`policy` 为 `balanced`/`total`/`fair`；`max_regret` 绝对失分上限；`max_relative_regret` 相对本池最高分失分上限，balanced 默认 0.2，显式 `null` 关闭）、`partial_mode`（`max_coverage` 默认 / `all_or_nothing`）、`pools`（1..24 项）。每个池项为 `{pool, label?, sets?, request}`：`pool` 为唯一业务键；`sets` 为正整数套数，缺省取 `request.facts.necessary_units`；`request` 是完整 cross-fit 请求体，编排时把 `facts.necessary_units` 归一为 `sets`。
- 配货应答顶层为 `revision`、`status`（`complete`/`partial`）、`decision`（`issue_full_order`/`defer_shortfall`）、`summary`、`recommendation.lines`（按池一行：`pool/label/sets/parts_code/parts_label/group/score/local_rank/best_score/score_gap/relative_gap/concession/candidate_codes`）、`recommendation.capacity`（每料号 `cap/allocated/remaining/pools`）、`deferred`（未覆盖池：`reason` 为 `capacity_shortage` 或 `no_validated_parts`，`gap` 含 `required_sets/best_available/shortfall_sets/candidate_options` 逐项 `cap/allocated_to_plan/available/shortfall`）、`inquiry`（每池版本、决策、候选料号与淘汰原因）和 `diagnostics`（全局组合计数、公平选择指标、`naive_top` 与 `sequential_greedy` 两种无回溯基线及容量违规、`capacity_pressure`）。完整组合经穷举回溯确定，容量合计在搜索中剪枝；partial 先求最大覆盖池数，再按总分与公平键定序。
- 结果信用度与候选筛选属于业务规则。主要文本通道以标题、别名和原文的命中权重结合当前可见集合的逆文档频率打分；另一条按业务字段独立召回。秩融合对每路第 r 位累加 `权重 / (常数 + r)`，同分按记录号。窗口、权限、禁用和版本条件仍能淘汰命中项。

## 发布表字段

| 模块表 | 职责 | 字段 |
|---|---|---|
| `flange_lexicon` | 组合词条按业务域和有效期解析，再沿别名展开。 | `form`, `expansions`, `scope`, `priority` |
| `diffuser_catalog` | 维护倒排索引，并把业务域的独立召回与词语召回做秩融合。 | `label`, `group`, `field`, `keywords`, `location_code`, `quality`, `threads`, `max_airflow`, `connection`, `stocked_units`, `flange_pitch`, `lead_hours`, `thread_pitch`, `thread_depth`, `face_runout`, `seal_width`, `rated_flow`, `pressure_loss`, `bubble_span`, `supply_leak`, `connector_offset`, `torque_headroom`, `sealing_grade`, `fitting_legs`, `inspection_gap`, `trace_depth`, `approval_horizon`, `spare_coverage` |
| `thread_standards` | 螺纹制式和外径联合校验 | `offers`, `requires`, `unknown` |
| `airflow_envelope` | 按额定风量和温区留余量 | `low`, `high`, `margin` |
| `adapter_paths` | 查询老接口到现售法兰的转接最短链 | `origin`, `target`, `cost`, `cap` |
| `parts_approval` | 供应商批号进入停供范围时屏蔽 | `target`, `mode`, `why` |
| `retrofit_shortlist` | 按交付门槛生成业务动作，附参考数据和诊断。 | `group_cap`, `min_score` |

## 异常与恢复

单行时间区间倒置、重复业务键、已删除记录重复删或同一作用域内规则重叠时，发布回执登记原因码，保留同批其他有效变更。
通过 `restore` 指向已提交版本，系统提交一个新的发布号。撤回登记及当前的权限或禁用表继续生效，可由发布者单独调整。
查询降级统一由相同业务路径输出。无匹配时 `result` 为空，`context.decision` 返回带 `no_action` 的结论。

配货批次的契约错误（`unknown_batch_field`、`unknown_pool_field`、`duplicate_pool`、`invalid_pool_list`、`invalid_sets`、`invalid_stock_caps`、`invalid_stock_cap`、`invalid_fairness_policy`、`invalid_partial_mode` 等）与查询契约错误走同一 `ContractError` 通道：CLI 退出码 2，HTTP 返回 400 与 `error.code`。批次内某个池的询料本身失败会中止整批并返回该错误，不会把未校验池静默计入建议。
