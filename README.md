> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 污水曝气头询料改写

污水站采购员用它处理曝气头替换询料单，输出新词典生效后的法兰兼容料号。轮换法兰词条并撤回压力等级存疑的现售批次。

## 终端演示

```sh
PYTHONPATH=src python3 -m diffuserdesk demo
python3 -m unittest -v
PYTHONPATH=src python3 -m diffuserdesk seed
PYTHONPATH=src python3 -m diffuserdesk cross-fit sample_data/request.json
PYTHONPATH=src python3 -m diffuserdesk status
```

`demo` 在临时库跑完初始发布、增量、降级、回滚和复查。`seed`、`publish`、`cross-fit` 与 `status` 则共享 `--db` 所指的 SQLite 台账，进程重启可继续使用。首次样本发布的预期版本为 0；同一个导入命令可以重复执行。

## 多曝气池配货建议

`allocate` 复用现有 `cross-fit` 询料路径，对批次里的每个曝气池各查一次，只把**本池校验通过**的料号交给全局规划器，输出按池列料号和套数的配货建议：

```sh
PYTHONPATH=src python3 -m diffuserdesk seed
PYTHONPATH=src python3 -m diffuserdesk allocate sample_data/pool_allocation.json
PYTHONPATH=src python3 -m diffuserdesk allocate sample_data/pool_shortage.json
```

批次文件顶层为 `pools`（每池含 `pool`、`label`、`sets` 和一份与 `request.json` 同形的 `request`），可选 `stock_caps` 覆盖同料号现货容量（缺省取目录行 `stocked_units`）、`fairness` 与 `partial_mode`。规划规则：

- **全局精确编排，不做逐池贪心定案**：枚举满足跨池容量合计的全部“每池一料号”组合。逐池先取排序第一的料号再顺延的贪心没有回溯，会把容量占死而漏掉可凑齐整单的交换组合；响应 `diagnostics.naive_top` 与 `diagnostics.sequential_greedy` 同时给出两种基线对照。
- **容量硬约束**：同一料号跨池套数合计不得超过 `stock_caps`/`stocked_units`，超额组合在搜索中剪枝，不会出现在建议里。
- **整单/暂缓两态**：所有池都能配齐时 `status=complete`、`decision=issue_full_order`，返回整单各行；配不齐时 `status=partial`、`decision=defer_shortfall`，按最大覆盖给出可配池行，未覆盖池进入 `deferred`，并逐候选料号标明 `cap/allocated_to_plan/available/shortfall` 缺口。`partial_mode=all_or_nothing` 时不发出任何配货行，最大覆盖方案只留在诊断里。
- **公平重排**：完整组合不唯一时，默认 `fairness.policy=balanced` 先要求每池所选料号相对本池最高分的失分不超过 `max_relative_regret`（默认 0.2），在可接受区间内最大化整单适配总分；若没有满足下限的组合则退回公平优先。`policy=total` 为纯总分（可复现“总分高但某池摊上明显更差料号”），`policy=fair` 为公平优先。每行附 `local_rank`、`score_gap`、`relative_gap`。

随附两个可重放样本：`pool_allocation.json` 是三池 contention 场景（朴素首选全压 `replacement-a` 超 cap 4 套，全局唯一整单为 3 套的 P3 取 `replacement-a`、两个 2 套池共取 `replacement-b`）；`pool_shortage.json` 是低压损池只有 `replacement-b` 校验通过、b 容量 4 套不足以覆盖 2+3+2 需求的暂缓缺口场景。回归见 `tests/test_pool_allocation.py`（TRAP-61..65）。

## 本机 API

```sh
docker compose up -d --build --wait
docker compose exec -T app python3 -m diffuserdesk seed
curl -s http://127.0.0.1:18360/healthz
curl -s http://127.0.0.1:18360/routes
curl -s http://127.0.0.1:18360/api/cross-fit \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer diffuserdesk-replay-local' \
  --data-binary @sample_data/request.json
curl -s http://127.0.0.1:18360/api/pool-allocation \
  -H 'Content-Type: application/json' \
  -H 'Authorization: Bearer diffuserdesk-replay-local' \
  --data-binary @sample_data/pool_allocation.json
docker compose down
```

如需更换本机监听端口，启动 Compose 时设置 `HTTP_PORT`。CLI 可用 `--db` 指定台账位置。

`sample_data/aeration_replacements.json` 保存可重放的台账变更和查询请求。服务应答包含发布版本、各模块所用配置、结果和降级原因。业务字段见 [接口与数据契约](docs/SPEC.md)，业务规则与单独的回归测试见 [规则和回归索引](docs/DEPTH.md)。`sample_data/pool_allocation.json` 与 `sample_data/pool_shortage.json` 是多池配货批次样本，分别演示整单配齐的全局重排和配不齐时的暂缓缺口。
