# 系统契约与架构规范（SPEC）

## 1. 模块依赖拓扑（无环 DAG）

所有跨模块调用仅经公开门面（`__init__.py`、`contracts.py`、`service.py`）进行，禁止跨模块访问私有引擎文件。

- `core/ab_state_db.py`：提供 SQLite WAL 事务封装与策略配置加载，不依赖任何领域模块。
- `M1 exp_layer_catalog` → `core`
- `M3 crowd_rule_matcher` → `core`
- `M4 exposure_attribution` → `core`, `M1.contracts`
- `M5 srm_chi2_watchdog` → `core`, `M4.contracts`
- `M6 auto_circuit_breaker` → `core`, `M1.contracts`, `M5.contracts`
- `M2 salt_hash_assigner` → `core`, `M1.contracts`, `M3.contracts`, `M3.service`, `M6.contracts`
- `M7 search_exp_ledger` → `core`, `M1.contracts`, `M2.contracts`, `M4.contracts`, `M5.contracts`, `M6.contracts`

拓扑序：`core -> (M1, M3) -> M4 -> M5 -> M6 -> M2 -> M7`，严格无环。

## 2. 跨模块状态与版本传播链路

1. **目录版本落盘（M1）**：`exp_layer_catalog` 将激活正交层配置写入 SQLite WAL 表 `exp_layers` 与 `exp_layer_revisions`，生成 `catalog_digest`。
2. **规则校验与分流（M3 + M2）**：`salt_hash_assigner` 读取 `CatalogSnapshot` 与 `BreakerSnapshot`，对搜索请求执行人群与半开放量窗校验后，以 `SHA-256(layer_id|layer_salt|user_id) % 10000` 分配变体并按复合指纹缓存。
3. **曝光归因与指标汇总（M4）**：`exposure_attribution` 过滤早于曝光或超过归因窗的转化事件，输出分桶曝光计数与安全转化指标。
4. **SRM 卡方检测（M5）**：`srm_chi2_watchdog` 对实际曝光分布与预期权重执行 Pearson 卡方检验，计算上尾精确 p-value 与最大相对漂移。
5. **自动熔断回切（M6）**：SRM 违约时，`auto_circuit_breaker` 在 `layer_circuit_states` 将该层状态由 `CLOSED` 切换为 `TRIPPED`，递增 `breaker_epoch` 并写入 `breaker_transitions`，导致 `breaker_digest` 变化。
6. **缓存即时失效与对照回切（M2）**：后续请求进入 `salt_hash_assigner` 时检测到 `breaker_digest` 变化，自动失效旧缓存并将熔断层 100% 流量回切至 `control_variant_id`，同时保持其余未熔断正交层继续正常分流。
7. **守恒对账与原子导出（M7）**：`search_exp_ledger` 汇总决策表、SRM 审计表与熔断转换表，校验每层分桶计数守恒及强制回切变体一致性，并通过“临时文件 + `fsync` + `os.replace`”原子导出 JSON 报告。

## 3. SQLite WAL 表结构

| 表名 | 所属模块 | 关键字段与约束 |
| --- | --- | --- |
| `exp_layers` | M1 | `layer_id PRIMARY KEY`, `slot_id`, `layer_salt`, `control_variant_id`, `effective_start_ts`, `effective_end_ts`, `version`, `config_digest` |
| `exp_layer_revisions` | M1 | `revision_id AUTOINCREMENT`, `layer_id`, `version`, `config_digest`, `change_reason`, `committed_ts` |
| `layer_circuit_states` | M6 | `layer_id PRIMARY KEY`, `state`, `breaker_epoch`, `fallback_variant_id`, `consecutive_breaches`, `clean_probe_checks`, `tripped_ts` |
| `breaker_transitions` | M6 | `transition_id AUTOINCREMENT`, `layer_id`, `from_state`, `to_state`, `breaker_epoch`, `chi2_stat`, `p_value` |
| `assignment_ledger` | M7 | `decision_id PRIMARY KEY`, `request_id`, `user_id`, `layer_id`, `variant_id`, `forced_control_fallback`, `crowd_matched`, `cache_hit` |
| `srm_audit_log` | M7 | `check_id PRIMARY KEY`, `layer_id`, `total_exposures`, `chi2_stat`, `p_value`, `is_srm_breach` |
| `reconciliation_runs` | M7 | `run_id PRIMARY KEY`, `total_requests`, `total_decisions`, `conserved`, `report_json` |
| `experiment_closure_receipts` | M7 | `closure_id PRIMARY KEY`, `layer_id`, `decision`（原始裁决）, `current_decision`（熔断改判后生效裁决）, `cutoff_ts`, `attribution_window_sec`, `breaker_epoch_at_decision`, `reason_codes_json`, `evidence_digest`, `maturity_json`, `bucket_metrics_json`, `receipt_json` |
| `experiment_closure_revisions` | M7 | `revision_id AUTOINCREMENT`, `closure_id`, `from_decision`, `to_decision`, `breaker_epoch`, `breaker_state`, `reason`, `revised_ts`（仅追加，不改写原回执证据） |

## 4. HTTP API 契约

- `GET /healthz`：服务健康检查、SQLite WAL 模式确认与台账行数摘要。
- `GET /routes`：返回全部已注册路由列表。
- `GET /api/v1/layers`：获取当前活跃正交实验层快照与 `catalog_digest`。
- `POST /api/v1/layers`：注册正交实验层；同槽位时间窗重叠返回 HTTP 409。
- `POST /api/v1/layers/update`：乐观锁更新实验层；陈旧 `expected_version` 或槽位重叠返回 HTTP 409。
- `POST /api/v1/assign`：执行多层正交分流并写入决策台账。
- `POST /api/v1/attribution`：执行因果曝光转化归因与空正样本安全统计。
- `POST /api/v1/watchdog/srm`：执行 SRM 卡方检验并推进熔断状态机。
- `GET /api/v1/breakers`：查看全量熔断器状态快照与转换历史。
- `POST /api/v1/breakers/reset`：人工触发熔断或复位至 `CLOSED`。
- `GET /api/v1/ledger/reconcile`：执行跨层流量守恒对账。
- `POST /api/v1/closure/decide`：在归因窗未全部走完时按已成熟窗口裁定 `RELEASE`/`PENDING`，按结案号幂等落盘可复核结案回执。
- `GET /api/v1/closure/receipts`：按 `closure_id` 或 `layer_id` 查询结案回执及其改判修订链。
- `POST /api/v1/closure/rollback`：结案后实验层熔断时，保留原回执证据并将生效裁决改判为 `ROLLBACK`，追加一条修订记录。
- `POST /api/v1/demo/run`：在隔离内存库运行端到端演示链路。

## 5. 流量守恒与数值不变式

- 每层变体权重和必须精确等于 `10000` bps，且 `control_variant_id` 必须存在于变体集合中。
- 对任意已记录实验层：`sum(variant_counts.values()) == total_decisions == crowd_matched + crowd_unmatched`。
- 任意标记 `forced_control_fallback == True` 的决策记录，其 `variant_id` 必须严格等于该层 `control_variant_id`。
- 统计计算在 `1e5 + eps` 偏移指标与 `±400` 极端 log-odds 输入下均必须产生有限浮点数（`math.isfinite == True`）。

## 6. 结案裁决（上线/待定）与成熟窗不变式

结案入口在不等待全部归因窗走完的前提下给出上线裁决，并对“晚到订单推翻结论”保持免疫：

1. **成熟度切分（未成熟曝光不计零转化）**：以裁定时刻 `cutoff_ts` 为界，仅当 `exposure_ts + attribution_window_sec <= cutoff_ts` 的曝光视为窗口成熟，进入转化分母；未成熟曝光在 `maturity.excluded_immature_variants` 与各桶 `immature_exposures` 中单独列示，**绝不按零转化计入**，避免向下偏置 CVR/lift。
2. **晚到转化按成熟窗重算**：每次裁定都对完整转化流重跑 M4 因果归因，但曝光集合只取成熟子集；落在成熟曝光归因窗内的晚到订单被重新纳入（`late_conversion_recomputed` 记录归因数），窗外/穿越事件仍按 M4 规则拒绝。
3. **窗口走完前的裁决**：成熟样本量、相对 lift、Wilson 下界均达到配置门槛时判 `RELEASE`，否则判 `PENDING` 并给出 `reason_codes`（样本不足、零正样本护栏、lift/Wilson 不达标等），从而既不放任未成熟数据放行，也不被全窗口等待拖住上线。
4. **可复核结案回执**：每次首裁以 `closure_id`（结案号）为幂等键落盘 `experiment_closure_receipts`，附 `evidence_digest`、成熟度摘要、分桶指标与熔断快照；同一结案号重试直接返回原回执（`created=false`），**不新增回执、不新增修订**。
5. **熔断改判回滚**：结案后该排序实验层熔断（`layer_circuit_states.state == TRIPPED`）时，原回执的原始 `decision` 与证据摘要保持不变，仅将 `current_decision` 改判为 `ROLLBACK`（`effective_decision` 随之变更），并向 `experiment_closure_revisions` 追加一条只增不改的修订记录；熔断器未跳闸时拒绝改判（HTTP 409），已回滚后重试为 no-op。
