# 架构与核心设计 · Search A/B Sentinel (`search_ab_sentinel`)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `exp_layer_catalog` | 正交实验层配置版本管理、同槽位生效窗重叠冲突拦截与 SQLite WAL 乐观锁 | `src/search_ab_sentinel/exp_layer_catalog/contracts.py` `src/search_ab_sentinel/exp_layer_catalog/layer_registry.py` `src/search_ab_sentinel/exp_layer_catalog/service.py` | `tests/test_exp_layer_catalog.py` |
| `salt_hash_assigner` | 多层正交盐值 SHA-256 确定性分桶与配置/熔断双指纹缓存失效 | `src/search_ab_sentinel/salt_hash_assigner/contracts.py` `src/search_ab_sentinel/salt_hash_assigner/hash_router.py` `src/search_ab_sentinel/salt_hash_assigner/service.py` | `tests/test_salt_hash_assigner.py` |
| `crowd_rule_matcher` | 搜索人群圈选规则与半开流量放量窗 `[start, end)` 归属判定 | `src/search_ab_sentinel/crowd_rule_matcher/contracts.py` `src/search_ab_sentinel/crowd_rule_matcher/rule_evaluator.py` `src/search_ab_sentinel/crowd_rule_matcher/service.py` | `tests/test_crowd_rule_matcher.py` |
| `exposure_attribution` | 搜索曝光与转化因果归因、防未来事件穿越隔离与空正样本桶安全指标 | `src/search_ab_sentinel/exposure_attribution/contracts.py` `src/search_ab_sentinel/exposure_attribution/attribution_engine.py` `src/search_ab_sentinel/exposure_attribution/service.py` | `tests/test_exposure_attribution.py` |
| `srm_chi2_watchdog` | 样本比例失配卡方检验、Welford 稳定方差与 LogSumExp 极端对数几率检验 | `src/search_ab_sentinel/srm_chi2_watchdog/contracts.py` `src/search_ab_sentinel/srm_chi2_watchdog/chi2_detector.py` `src/search_ab_sentinel/srm_chi2_watchdog/service.py` | `tests/test_srm_chi2_watchdog.py` |
| `auto_circuit_breaker` | SRM 超阈值自动触发实验层熔断状态机（CLOSED/TRIPPED/HALF_OPEN）与对照组回切 | `src/search_ab_sentinel/auto_circuit_breaker/contracts.py` `src/search_ab_sentinel/auto_circuit_breaker/breaker_fsm.py` `src/search_ab_sentinel/auto_circuit_breaker/service.py` | `tests/test_auto_circuit_breaker.py` |
| `search_exp_ledger` | 跨模块分桶决策与 SRM 审计台账落盘、守恒对账与原子 JSON 导出 | `src/search_ab_sentinel/search_exp_ledger/contracts.py` `src/search_ab_sentinel/search_exp_ledger/ledger_reconciler.py` `src/search_ab_sentinel/search_exp_ledger/service.py` | `tests/test_search_exp_ledger.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | 时间区间边界：流量放量窗严格采用半开区间 `[start_ts, end_ts)`，包含起点排除终点，拒绝倒置或重叠分段并消除切换时刻双重命中 | `src/search_ab_sentinel/crowd_rule_matcher/rule_evaluator.py:20` | `tests/test_crowd_rule_matcher.py::TestCrowdRuleMatcher::test_half_open_window_exact_boundaries` |
| INV-02 | 资源槽位冲突：同槽位有效实验窗采用半开相交判定 `start_a < end_b and start_b < end_a`，拦截重叠发布并放行精确接续 `end_a == start_b` | `src/search_ab_sentinel/exp_layer_catalog/layer_registry.py:31` | `tests/test_exp_layer_catalog.py::TestExpLayerCatalog::test_overlapping_slot_window_rejected` |
| INV-03 | 并发版本覆盖：实验层更新通过 SQLite 事务内 `WHERE layer_id = ? AND version = ?` 乐观锁保护，陈旧版本写入直接抛出冲突且保留最新配置 | `src/search_ab_sentinel/exp_layer_catalog/layer_registry.py:248` | `tests/test_exp_layer_catalog.py::TestExpLayerCatalog::test_optimistic_lock_rejects_stale_version_commit` |
| INV-04 | 数值方差抵消：对大偏移小波动指标（如 `1e5 + eps`）采用 Welford 单遍递推计算均值与方差，避免常规公式灾难性相消与负方差 | `src/search_ab_sentinel/srm_chi2_watchdog/chi2_detector.py:183` | `tests/test_srm_chi2_watchdog.py::TestSrmChi2Watchdog::test_welford_large_offset_constant_variance_no_cancellation` |
| INV-05 | 对数几率溢出：对极端对数几率（`±400`）采用最大值平移 LogSumExp 与分段稳定 sigmoid/log-sigmoid，消除指数溢出与 NaN | `src/search_ab_sentinel/srm_chi2_watchdog/chi2_detector.py:257` | `tests/test_srm_chi2_watchdog.py::TestSrmChi2Watchdog::test_logsumexp_and_sigmoid_stable_at_extreme_log_odds_400` |
| INV-06 | 时序穿越泄漏：曝光转化归因严格校验 `exposure_ts <= event_ts < exposure_ts + window`，隔离早于曝光的未来转化穿越事件并按时点末次触达归因 | `src/search_ab_sentinel/exposure_attribution/attribution_engine.py:182` | `tests/test_exposure_attribution.py::TestExposureAttribution::test_rejects_future_conversion_leakage_by_request_id` |
| INV-07 | 空正样本除零：0 转化或 0 曝光桶采用 Wilson 置信区间、Jeffreys 平滑转化率与零基线相对提升守卫，返回有限值且不抛除零异常 | `src/search_ab_sentinel/exposure_attribution/attribution_engine.py:47` | `tests/test_exposure_attribution.py::TestExposureAttribution::test_zero_positive_treatment_bucket_safe_metrics` |
| INV-08 | 分流缓存脏读：路由缓存绑定 `catalog_digest:breaker_digest` 复合指纹，当实验盐值/权重更新或熔断跳闸时立即清空陈旧缓存并回切对照组 | `src/search_ab_sentinel/salt_hash_assigner/hash_router.py:88` | `tests/test_salt_hash_assigner.py::TestSaltHashAssigner::test_cache_invalidates_on_circuit_breaker_trip_and_forces_control` |
