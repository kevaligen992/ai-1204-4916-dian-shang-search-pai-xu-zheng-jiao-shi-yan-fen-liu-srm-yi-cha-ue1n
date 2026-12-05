# 系统设计文档 · 电商搜索排序正交实验分流与SRM异常熔断（`search_ab_sentinel`）

## 1. 系统定位与架构概览

- 项目名称：`search_ab_sentinel`（电商搜索排序正交实验分流与 SRM 异常熔断）
- 领域：AI/ML - 搜索与推荐
- 形态：纯后端（CLI + `ThreadingHTTPServer` HTTP API + SQLite WAL + `unittest`）
- 依赖策略：Python 3.11 纯标准库（零第三方运行时依赖）
- **业务对象与输出**：对象：搜索流量请求与多层正交实验版本配置；结果：确定性无污染分桶决策单与 SRM 失配自动回切记录
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| `exp_layer_catalog` | 正交实验层配置版本管理、同槽位生效窗重叠冲突拦截与 SQLite WAL 乐观锁 | 模块门面 `service.py` | `src/search_ab_sentinel/exp_layer_catalog/contracts.py`, `src/search_ab_sentinel/exp_layer_catalog/layer_registry.py`, `src/search_ab_sentinel/exp_layer_catalog/service.py` | `tests/test_exp_layer_catalog.py` |
| `salt_hash_assigner` | 多层正交盐值 SHA-256 确定性分桶与配置/熔断双指纹缓存失效 | 模块门面 `service.py` | `src/search_ab_sentinel/salt_hash_assigner/contracts.py`, `src/search_ab_sentinel/salt_hash_assigner/hash_router.py`, `src/search_ab_sentinel/salt_hash_assigner/service.py` | `tests/test_salt_hash_assigner.py` |
| `crowd_rule_matcher` | 搜索人群圈选规则与半开流量放量窗 `[start, end)` 归属判定 | 模块门面 `service.py` | `src/search_ab_sentinel/crowd_rule_matcher/contracts.py`, `src/search_ab_sentinel/crowd_rule_matcher/rule_evaluator.py`, `src/search_ab_sentinel/crowd_rule_matcher/service.py` | `tests/test_crowd_rule_matcher.py` |
| `exposure_attribution` | 搜索曝光与转化因果归因、防未来事件穿越隔离与空正样本桶安全指标 | 模块门面 `service.py` | `src/search_ab_sentinel/exposure_attribution/contracts.py`, `src/search_ab_sentinel/exposure_attribution/attribution_engine.py`, `src/search_ab_sentinel/exposure_attribution/service.py` | `tests/test_exposure_attribution.py` |
| `srm_chi2_watchdog` | 样本比例失配卡方检验、Welford 稳定方差与 LogSumExp 极端对数几率检验 | 模块门面 `service.py` | `src/search_ab_sentinel/srm_chi2_watchdog/contracts.py`, `src/search_ab_sentinel/srm_chi2_watchdog/chi2_detector.py`, `src/search_ab_sentinel/srm_chi2_watchdog/service.py` | `tests/test_srm_chi2_watchdog.py` |
| `auto_circuit_breaker` | SRM 超阈值自动触发实验层熔断状态机（CLOSED/TRIPPED/HALF_OPEN）与对照组回切 | 模块门面 `service.py` | `src/search_ab_sentinel/auto_circuit_breaker/contracts.py`, `src/search_ab_sentinel/auto_circuit_breaker/breaker_fsm.py`, `src/search_ab_sentinel/auto_circuit_breaker/service.py` | `tests/test_auto_circuit_breaker.py` |
| `search_exp_ledger` | 跨模块分桶决策与 SRM 审计台账落盘、守恒对账与原子 JSON 导出 | 模块门面 `service.py` | `src/search_ab_sentinel/search_exp_ledger/contracts.py`, `src/search_ab_sentinel/search_exp_ledger/ledger_reconciler.py`, `src/search_ab_sentinel/search_exp_ledger/service.py` | `tests/test_search_exp_ledger.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 半开时间与数值区间边界 | 时间区间边界 | 流量放量窗严格采用半开区间 `[start_ts, end_ts)`，包含起点排除终点，拒绝倒置或重叠分段并消除切换时刻双重命中 | `src/search_ab_sentinel/crowd_rule_matcher/rule_evaluator.py:20` | `tests/test_crowd_rule_matcher.py::TestCrowdRuleMatcher::test_half_open_window_exact_boundaries` |
| 版本生效时间窗重叠控制 | 资源槽位冲突 | 同槽位有效实验窗采用半开相交判定 `start_a < end_b and start_b < end_a`，拦截重叠发布并放行精确接续 `end_a == start_b` | `src/search_ab_sentinel/exp_layer_catalog/layer_registry.py:31` | `tests/test_exp_layer_catalog.py::TestExpLayerCatalog::test_overlapping_slot_window_rejected` |
| 并发更新乐观锁冲突拦截 | 并发版本覆盖 | 实验层更新通过 SQLite 事务内 `WHERE layer_id = ? AND version = ?` 乐观锁保护，陈旧版本写入直接抛出冲突且保留最新配置 | `src/search_ab_sentinel/exp_layer_catalog/layer_registry.py:248` | `tests/test_exp_layer_catalog.py::TestExpLayerCatalog::test_optimistic_lock_rejects_stale_version_commit` |
| 极端得分数值溢出稳定性 | 数值方差抵消 | 对大偏移小波动指标（如 `1e5 + eps`）采用 Welford 单遍递推计算均值与方差，避免朴素公式灾难性相消与负方差 | `src/search_ab_sentinel/srm_chi2_watchdog/chi2_detector.py:183` | `tests/test_srm_chi2_watchdog.py::TestSrmChi2Watchdog::test_welford_large_offset_constant_variance_no_cancellation` |
| 单趟方差归约与零方差保护 | 对数几率溢出 | 对极端对数几率（`±400`）采用最大值平移 LogSumExp 与分段稳定 sigmoid/log-sigmoid，消除指数溢出与 NaN | `src/search_ab_sentinel/srm_chi2_watchdog/chi2_detector.py:257` | `tests/test_srm_chi2_watchdog.py::TestSrmChi2Watchdog::test_logsumexp_and_sigmoid_stable_at_extreme_log_odds_400` |
| 时序防穿越与折外隔离 | 时序穿越泄漏 | 曝光转化归因严格校验 `exposure_ts <= event_ts < exposure_ts + window`，隔离早于曝光的未来转化穿越事件并按时点末次触达归因 | `src/search_ab_sentinel/exposure_attribution/attribution_engine.py:182` | `tests/test_exposure_attribution.py::TestExposureAttribution::test_rejects_future_conversion_leakage_by_request_id` |
| 空集与零正样本安全评测 | 空正样本除零 | 0 转化或 0 曝光桶采用 Wilson 置信区间、Jeffreys 平滑转化率与零基线相对提升守卫，返回有限值且不抛除零异常 | `src/search_ab_sentinel/exposure_attribution/attribution_engine.py:47` | `tests/test_exposure_attribution.py::TestExposureAttribution::test_zero_positive_treatment_bucket_safe_metrics` |
| 版本与参数变更缓存自动失效 | 分流缓存脏读 | 路由缓存绑定 `catalog_digest:breaker_digest` 复合指纹，当实验盐值/权重更新或熔断跳闸时立即清空陈旧缓存并回切对照组 | `src/search_ab_sentinel/salt_hash_assigner/hash_router.py:88` | `tests/test_salt_hash_assigner.py::TestSaltHashAssigner::test_cache_invalidates_on_circuit_breaker_trip_and_forces_control` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
