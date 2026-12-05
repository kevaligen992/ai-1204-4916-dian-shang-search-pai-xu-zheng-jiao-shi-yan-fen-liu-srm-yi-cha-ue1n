> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# Search A/B Sentinel (`search_ab_sentinel`)

电商搜索排序正交实验分流与样本比例失配（SRM）自动熔断服务。基于 Python 3.11 纯标准库实现，提供 CLI 工具、`ThreadingHTTPServer` HTTP API 与 SQLite WAL 持久化台账，无需任何第三方依赖包。

## 核心能力与跨模块状态传播

本系统围绕“搜索流量请求与多层正交实验版本配置 → 确定性无污染分桶决策单与 SRM 失配自动回切记录”构建 7 个物理隔离的领域子模块：

1. **`exp_layer_catalog`（M1）**：正交实验层配置版本管理、同槽位生效时间窗重叠拦截与 SQLite WAL 乐观锁并发更新。
2. **`salt_hash_assigner`（M2）**：多层正交盐值 SHA-256 确定性哈希分桶，绑定目录指纹与熔断指纹的路由缓存自动失效机制。
3. **`crowd_rule_matcher`（M3）**：渠道、人群、类目过滤规则与半开流量放量窗 `[start, end)` 归属校验。
4. **`exposure_attribution`（M4）**：搜索曝光与下单转化因果归因、未来转化事件穿越拦截与空正样本桶安全指标计算。
5. **`srm_chi2_watchdog`（M5）**：Pearson 卡方 SRM 失配检测（纯标准库不完全伽马 p-value）、Welford 大偏移稳定方差与 LogSumExp 极端 log-odds 归一化。
6. **`auto_circuit_breaker`（M6）**：SRM 超阈值自动触发实验层 `CLOSED -> TRIPPED -> HALF_OPEN -> CLOSED` 熔断状态机并将分流实时回切至对照组。
7. **`search_exp_ledger`（M7）**：跨模块分桶决策、SRM 审计与熔断转换台账落盘、流量守恒对账、原子 JSON 导出，以及搜索排序实验结案裁决（成熟窗上线/待定裁定、幂等可复核结案回执、熔断后改判回滚）。

## 目录结构

```text
.
├── configs/search_ab_policy.json    # 分桶、SRM 阈值与熔断策略配置
├── docs/
│   └── SPEC.md                      # 契约规范、DAG 拓扑与存储结构
├── sample_data/                     # 正交配置、正常流量、SRM 失衡与退化边界样例
├── src/search_ab_sentinel/
│   ├── core/ab_state_db.py          # SQLite WAL 连接与表结构管理
│   ├── exp_layer_catalog/           # M1 实验层目录与乐观锁
│   ├── salt_hash_assigner/          # M2 正交盐值哈希与缓存指纹失效
│   ├── crowd_rule_matcher/          # M3 人群规则与半开放量窗
│   ├── exposure_attribution/        # M4 曝光转化因果归因与空样本防护
│   ├── srm_chi2_watchdog/           # M5 卡方 SRM 检测与数值稳定统计
│   ├── auto_circuit_breaker/        # M6 自动熔断状态机
│   ├── search_exp_ledger/           # M7 守恒对账台账、原子导出与实验结案裁决/熔断改判
│   ├── cli.py                       # 命令行入口
│   └── api.py                       # ThreadingHTTPServer HTTP API 与纯 dispatch
└── tests/                           # 7 个模块独立单测 + 端到端集成测试
```

## 快速运行

### 运行单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 运行 CLI 命令

```bash
# 全链路正常分流 -> SRM 触发熔断 -> 缓存失效回切对照 -> 台账守恒对账
PYTHONPATH=src python3 -m search_ab_sentinel.cli demo

# 退化与边界场景（槽位重叠、陈旧版本锁、半开窗边界、未来事件穿越、0转化桶、1e5+eps方差、±400 log-odds）
PYTHONPATH=src python3 -m search_ab_sentinel.cli degraded

# 单请求分流、SRM 巡检与台账对账
PYTHONPATH=src python3 -m search_ab_sentinel.cli assign --user-id u_1001 --query "wireless earbuds"
PYTHONPATH=src python3 -m search_ab_sentinel.cli watchdog --layer-id fine_rank_layer
PYTHONPATH=src python3 -m search_ab_sentinel.cli ledger

# 结案裁决：归因窗未走完按已成熟窗口裁定 RELEASE/PENDING（同一结案号重试幂等）
PYTHONPATH=src python3 -m search_ab_sentinel.cli closeout --closure-id close_0001 \
  --exposures-json exposures.json --conversions-json conversions.json --cutoff-ts 1764904600
# 结案后实验层熔断，保留原回执并改判回滚（重试不新增修订）
PYTHONPATH=src python3 -m search_ab_sentinel.cli closeout --closure-id close_0001 --rollback
```

### 启动 HTTP API 或 Docker Compose

```bash
# 本地启动 HTTP API（默认监听 0.0.0.0:8000）
PYTHONPATH=src SENTINEL_PORT=8000 python3 -m search_ab_sentinel.api

# 容器构建与运行（宿主机映射 18216 -> 容器 8000）
docker compose up --build -d
curl -s http://127.0.0.1:18216/healthz
curl -s http://127.0.0.1:18216/routes
```
