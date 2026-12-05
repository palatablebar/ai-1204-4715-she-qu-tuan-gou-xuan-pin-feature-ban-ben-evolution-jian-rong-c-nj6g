# 契约与架构规范 (`SPEC.md`)

## 1. 模块依赖拓扑（严格有向无环图 DAG）

所有跨模块调用仅经由各子包公开门面（`__init__.py`、`contracts.py`、`service.py`），禁止穿透内部引擎文件：

```text
core/mesh_vault.py (SQLite WAL 共享持久化层)
  ├── M1 contract_catalog
  ├── M2 window_extractor
  ├── M3 transform_migrator  ---> M1.contracts, M2.contracts
  ├── M4 staleness_guard     ---> M1.contracts, M3.contracts
  ├── M5 repurchase_rank     ---> M3.contracts, M4.contracts
  ├── M6 timeout_cushion     ---> M5.contracts
  └── M7 lineage_voucher     ---> M1.contracts, M4.contracts, M5.contracts, M6.contracts
```

## 2. SQLite WAL 持久化表结构

位于 `src/grocery_feat_mesh/core/mesh_vault.py`，默认启用 `PRAGMA journal_mode=WAL`：

| 表名 | 主键 | 核心用途 |
| --- | --- | --- |
| `feature_contracts` | `(contract_id, schema_version)` | 特征契约定义、半开生效窗、`schema_fingerprint` 与 `lock_version` |
| `order_logs` | `order_id` | 团长历史订单流水，支持按 `(captain_id, event_ts)` 索引执行 PIT 回溯 |
| `feature_cache` | `cache_key` | 特征矩阵快照，记录 `schema_version`、`schema_fingerprint`、`transform_digest`、`ttl_seconds` 与失效标记 |
| `cushion_switches` | `switch_key` | 熔断/强制兜底开关状态、预算阈值、连续失败计数与 `lock_version` |
| `static_fallback_items` | `sku_id` | 按大区/团长等级分层的静态热销兜底商品清单 |
| `lineage_vouchers` | `voucher_id` | 每次推荐签发的血缘凭证、`top_skus_json`、服务路径 `serving_path`、精度耗损 `precision_loss` 与防篡改 `voucher_digest` |

`lineage_vouchers` 的 `serving_path`（`full_window` / `fast_path_7d` / `static_fallback`）与 `precision_loss`（0.0 无损 … 1.0 完全丢失个性化）为后期新增列，存储层启动时通过 `PRAGMA table_info` 守卫式 `ALTER TABLE` 兼容旧库；两列均纳入 SHA-256 `voucher_digest`。

## 3. 状态传播链路

1. **契约升版传播**：`contract_catalog.upgrade_contract()` 在 SQLite 事务内校验 `expected_lock_version` 并发布 `v2` 契约，随后 `staleness_guard.invalidate_stale_entries()` 标记旧版本缓存失效，下一次选品请求在 `staleness_guard` 命中 `STALE_CONTRACT_VERSION` / `INVALIDATED` 并重新执行 `window_extractor` + `transform_migrator` 生成新矩阵，最终 `repurchase_rank` 按 `v2` 权重精排并由 `lineage_voucher` 记录新指纹。
2. **熔断兜底传播**：在线特征拉取超出 `timeout_budget_ms` 或缺失率超过 `max_missing_ratio` 时，`timeout_cushion` 立即返回 `DEGRADED_STATIC_FALLBACK` 并递增 SQLite `consecutive_failures`；达到阈值后自动持久化为 `circuit_open`，后续请求直接走静态热销兜底表，并由 `lineage_voucher` 写入降级原因供审计对账。
3. **预算降级阶梯（TRAP-61）**：推荐入口在执行前以 `plan_serving_ladder` 按「剩余响应预算 vs 全窗/快路估计耗时」选定服务路径，并在抽取、迁移、打分各阶段边界用相位检查点复核实际耗时，中途超支即升级降级，不再等 30 日扫描与全量排序结束才判超时：
   - `full_window`：预算充足（或命中新鲜缓存），走完整 7/14/30 日 PIT 抽取 + 迁移 + 精排，`precision_loss = 0.0`；
   - `fast_path_7d`：全窗估计超预算但快路估计可及，截断为 7 日轻量抽取，随后以 `fast_path_policy` 校准系数（复购衰减、核销延续、GMV 放大）补偿长周期特征，仍按当前生效契约版本迁移与精排（个性化不丢），`precision_loss` 为被补偿字段在当前版本权重中的质量占比；快路结果不写入全窗特征缓存（`BYPASSED_FAST_PATH`）；
   - `static_fallback`：仅当快路估计也超预算（或快路实际执行仍超支、开关强制/熔断、缺失率超限）时，转静态热销兜底，`precision_loss = 1.0`。
   每次推荐由 `lineage_voucher` 记录 `serving_path`、`schema_version` 与 `precision_loss`（纳入凭证摘要），推荐入口在返回前执行凭证验收（摘要完整性、路径一致性、版本一致性、精度耗损区间与路径匹配），结果见于响应 `voucher_acceptance` 字段；跨模块对账额外校验路径合法性与精度耗损一致性（`UNKNOWN_SERVING_PATH` / `PRECISION_LOSS_MISMATCH`）。

## 4. HTTP JSON 接口规范

| Method | Path | 说明 | 状态码 |
| --- | --- | --- | --- |
| `GET` | `/healthz` | 服务健康状态、WAL 模式与当前熔断开关状态 | `200` |
| `GET` | `/routes` | 接口路由元信息 | `200` |
| `GET` | `/api/contracts` | 查询特征契约版本列表 | `200` |
| `POST` | `/api/contracts/migrate` | 乐观锁升版特征契约并失效陈旧缓存 | `200` / `409` / `400` |
| `POST` | `/api/recommend` | 单条团长选品推荐与血缘凭证签发 | `200` / `400` |

`/api/recommend`（及 `/api/recommend/batch` 的每个子请求）除既有字段外支持可选预算参数：`budget_ms`（覆盖本次响应预算，默认取熔断开关持久化预算）、`estimated_fetch_latency_ms`（全窗抽取估计耗时，默认等于 `fetch_latency_ms`）、`fetch_latency_ms`（全窗抽取实际耗时模拟值）。响应新增 `budget`（阶梯决策与相位检查点台账）、`compensation`（快路长周期补偿报告，非快路为 `null`）与 `voucher_acceptance`（推荐入口凭证验收结果）。
| `POST` | `/api/recommend/batch` | 批量拼批推荐（与单条输出严格逐项一致） | `200` / `400` |
| `POST` | `/api/cushion` | 乐观锁更新熔断兜底开关状态 | `200` / `409` / `400` |
| `GET` | `/api/vouchers` | 查询历史血缘回执 | `200` |
| `GET` | `/api/audit` | 跨模块契约窗、缓存、熔断状态与凭证一致性对账 | `200` |
| `POST` | `/api/eval` | 离线排序指标安全评测（NDCG@K、Recall@K、MRR、HitRate） | `200` / `400` |

## 5. CLI 子命令规范

入口：`python3 -m grocery_feat_mesh.cli [--db PATH] <subcommand>`

- `demo`：运行完整基线演进与对账流程（v1 首次计算 -> 缓存命中 -> v2 升版 -> 重算 -> 审计）。
- `degraded`：运行脏数据与降级演练（未来订单阻断、超时降级、高缺失率降级、空候选与零正样本评测）。
- `migrate-contract`：执行 v1 -> v2 契约升版。
- `recommend`：针对指定团长执行预算阶梯（全窗/7 日快路/静态兜底）、缓存检查、精排、熔断判断与凭证签发验收；支持 `--budget-ms` 与 `--estimated-latency-ms` 模拟预算与估计偏差。
- `set-cushion`：通过乐观锁切换持久化兜底开关。
- `audit`：输出窗口重叠、熔断开关与血缘凭证对账报告。
