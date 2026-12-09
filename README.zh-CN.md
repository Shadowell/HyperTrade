# HyperTrade & ARC (Autonomous Research Core)

<p align="center">
  <strong>自托管、受治理的多市场策略研究 Agent Runtime · 自主研究与自主进化闭环</strong>
</p>

<p align="center">
  <a href="https://github.com/Shadowell/HyperTrade/releases"><img src="https://img.shields.io/github/v/release/Shadowell/HyperTrade?color=blue" alt="最新版本" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green.svg" alt="License" /></a>
  <a href="https://github.com/Shadowell/HyperTrade/actions/workflows/ci.yml"><img src="https://github.com/Shadowell/HyperTrade/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <a href="https://github.com/Shadowell/HyperTrade/discussions"><img src="https://img.shields.io/badge/discussions-active-blueviolet" alt="Discussions" /></a>
  <a href="#"><img src="https://img.shields.io/badge/python-3.12+-blue.svg" alt="Python" /></a>
  <a href="#"><img src="https://img.shields.io/badge/FastAPI-0.122+-009688.svg" alt="FastAPI" /></a>
  <a href="#"><img src="https://img.shields.io/badge/React-19-61DAFB.svg" alt="React" /></a>
  <a href="#"><img src="https://img.shields.io/badge/TypeScript-5.9-3178C6.svg" alt="TypeScript" /></a>
  <a href="#"><img src="https://img.shields.io/badge/PostgreSQL-14%2B_pgvector-4169E1.svg" alt="PostgreSQL" /></a>
  <a href="#"><img src="https://img.shields.io/badge/tests-3098%20passed-success.svg" alt="Tests" /></a>
  <a href="docs/architecture/63-evolution-effectiveness-alerts-and-benchmark.md"><img src="https://img.shields.io/badge/%E8%87%AA%E4%B8%BB%E8%BF%9B%E5%8C%96-%E9%BB%98%E8%AE%A4%E5%BC%80%E5%90%AF-brightgreen.svg" alt="Evolution" /></a>
  <a href="docs/architecture/66-quantlab-adapter-a-share-microstructure-and-relay-handover.md"><img src="https://img.shields.io/badge/markets-BitPro_%7C_QuantLab-orange.svg" alt="Markets" /></a>
</p>

<p align="center">
  <a href="README.md">🌐 English</a> ·
  🇨🇳 <strong>中文主文档</strong> ·
  <a href="docs/architecture/00-overview.md">架构总览</a> ·
  <a href="docs/architecture/33-system-architecture.md">系统架构</a> ·
  <a href="docs/architecture/62-pluggable-market-targets.md">可插拔市场目标</a> ·
  <a href="docs/architecture/65-rd-agent-evolution-and-finmem-layered-memory.md">RD-Agent演进</a> ·
  <a href="docs/architecture/66-quantlab-adapter-a-share-microstructure-and-relay-handover.md">QuantLab与A股微观</a> ·
  <a href="docs/architecture/67-production-observability-probes-and-token-rotation.md">生产探活与令牌</a> ·
  <a href="docs/architecture/68-external-ground-truth-stream-and-headline-arena.md">外部GroundTruth</a> ·
  <a href="docs/spec.md">产品规格</a>
</p>

---

## 🌟 概要

**HyperTrade** 是一个自托管、受治理的量化策略研究与自主进化 Agent Runtime。它把自然语言研究目标转成受权限、预算、证据与人工复核约束的 **Mission**，由 ARC 自主研究循环（集成 RD-Agent 假设演进树与 Co-STEER 结构化代码生成）产出候选策略——经隔离沙箱回测、同窗基线对比与对抗审查后，进入目标市场（BitPro 加密货币合约 / QuantLab A 股多资产）模拟盘孵化；并在生产上持续运行**默认开启的自主进化引擎**：小时级扫描模拟盘策略的表现退化，按基准相对口径判定，在预算与证据门禁内自动发起再研究；并在赛马淘汰换仓阶段通过**持仓净额对冲平滑接力**节约换手摩擦超 80%。

四个关键事实：

- **受治理，不越权。** 模型只能提出受 schema 限制的计划或输入；权限、审批、预算和风险门禁在调用前后独立验证。主网实盘执行被治理禁用（`live_allowed=false`），外部写路径严格受限于已授权的模拟盘。
- **多市场可插拔与制度硬约束内嵌。** 自进化核心与底层交易平台完全解耦（`market_target.v1` 档案与 `market-evolution.v1` MCP 契约）。系统原生支持 **BitPro（加密货币合约）** 与 **QuantLab（A 股多资产）** 双目标。针对 A 股现货市场，在 Prompt 与 ASTGatekeeper 双端内嵌 T+1 状态机、现货单向多头（禁止做空）、涨跌停截断、一手 100 股及精准印花税/佣金模型。
- **科学演进与摩擦最小化。** 引入 RD-Agent 假设演进树（HET），实现假设系谱追踪与显式剪枝；在赛马晋升阶段采用两腿持仓交集对冲（$\Delta = C - P$），原地保留共有份额 $\min(P_i, C_i)$，消除重复换手摩擦。
- **外生选择压力与外部 Ground Truth 流。** 支持接入 Headline Arena（AI Agent 预测竞技场）等第三方客观前向裁决流，基于真实价格机械结算与 Brier 评分，为 ARC 模拟盘孵化与因果反思层提供不受本地数据污染的客观外生评测信号。
- **结论可追溯，企业级安全与探活。** 容器级分级探活矩阵（`/livez`, `/readyz`, `/healthz`）支持云原生编排；`TokenRotationService` 实现基于 SHA-256 单向散列的零信任令牌管理与 24 小时宽限期无缝热轮换。

它不是"自动赚钱机器"，不承诺盈利，也不构成投资建议。

---

## 🏗️ 系统全景

```mermaid
flowchart LR
  BitProUI["BitPro 唯一操作台 (/ai-lab · /evolution)"] --> API["FastAPI 控制面 (mem_limit: 2g)<br/>Mission · TokenManager · Probes (/livez, /readyz, /healthz)"]
  Op["HyperTrade Web (HyperMonitor 四视图控制面) · ht CLI · TUI"] --> API
  API --> DB[("PostgreSQL + pgvector<br/>53 项迁移 · Mission 投影 · 演进树 · 记忆库")]
  Worker["无头 Worker 集群 (mem_limit: 3g)<br/>ARC 研究 · 进化 · 自动评审 · 观察 · 赛马裁判 · 启动错峰 2s..15s"] --> DB
  Worker --> Research["ARC 自主研究循环 (AVO + RD-Agent)<br/>HET 假设树 → Co-STEER 合成 → AST 门禁 → 沙箱自测 → 基线对比"]
  Worker --> Evolution["自主进化引擎（默认开启）<br/>退化 / 上线扫描 → 预算准入 → 再研究或参数微调 → 入场检查 → 赛马对决 → 效果账本"]
  Research --> Sandbox["隔离策略沙箱<br/>UDS · 非 root · 无网络 · digest 绑定"]
  Research --> Targets["多市场目标适配层<br/>market_target.v1 · market-evolution.v1"]
  Evolution --> Relay["持仓净额平滑换仓 (Relay Netting)<br/>交集保留 min(P,C) · 换手节约 >80% · K 期切片"]
  Relay --> Targets
  Targets --> BitPro["BitPro 目标<br/>加密货币合约 · 行情 · 回测 · 模拟盘"]
  Targets --> QuantLab["QuantLab 目标<br/>A 股多资产 · 向量化矩阵回测 · T+1/单向多头"]
```

外部数据与交易平台仍是各自领域的事实源；HyperTrade 只保存受界限的引用、摘要、哈希、指标与审计投影，不复制 BitPro 或 QuantLab 的内部业务逻辑，也不直接读取其内部数据库。

---

## 🔁 核心能力

### 1. 受治理的 Agent 运行时与动态安全令牌轮换
研究任务的目标真相源是 **Mission**（Plan / Step / Event / 预算 / 审批 / 完成证明），交互真相源是服务端 **Thread / Turn / Item** + 可续传 SSE。外部写操作需要一次性绑定参数的审批、write-ahead DispatchIntent 与对账。系统集成 **`TokenRotationService`**：凭据仅存储 SHA-256 哈希，支持按最小权限细粒度配置 Scope（如 `arc:read`, `arc:start`），支持无停机 24 小时宽限期热轮换与 7 天临期主动审计预警。

设计文档：[30 路线图](docs/architecture/30-professional-agent-runtime-v2-roadmap.md) · [31 技术设计](docs/architecture/31-professional-agent-runtime-v2-technical-design.md) · [67 生产探活与令牌轮换](docs/architecture/67-production-observability-probes-and-token-rotation.md)

### 2. ARC 自主研究中枢与 RD-Agent 假设演进 (HET + Co-STEER)
集成微软 RD-Agent 核心思想，构建假设演进树（Hypothesis Evolution Tree, HET）：
- **假设血缘与剪枝**：记录从根假设到变异分支的完整演化系谱，对跑输基准或过拟合的假说进行显式剪枝；
- **Co-STEER 结构化代码合成**：基于领域脚手架引导大模型合成特征计算、信号生成与仓位管理三段式逻辑；
- **AST 语法与时序穿越门禁**：`ASTGatekeeper` 在编译期静态扫描并拦截未来函数穿越与未授权外部调用；
- **隔离沙箱自测与同窗对比**：UDS 隔离、非 root、无网络；候选与基线在完全相同的时间窗上比对，无效对比显式计数。

设计文档：[65 RD-Agent 演进与分层认知记忆](docs/architecture/65-rd-agent-evolution-and-finmem-layered-memory.md) · [37 ARC 架构](docs/architecture/37-arc-autonomous-research-core-architecture.md) · [61 研究闭环梳理](docs/architecture/61-research-loop-architecture-rationalization.md)

### 3. 多市场目标适配与 A 股微观结构硬规则
自进化核心与交易平台解耦：通过 `market_target.v1` 档案与 `market-evolution.v1` MCP 契约支持即插即用：
- **BitPro 目标**：支持全天候加密货币永续合约，双向多空；
- **QuantLab 目标**：支持 A 股现货多资产，通过 `QuantLabStrategyTranspiler` 自动将三段式策略转译为 QuantLab 原生向量化 `MatrixStrategy` 并注入独立脚手架 `_BASE_EVO_SCAFFOLD`；
- **A 股微观规则注入**：Prompt 与 ASTGatekeeper 双端强制内嵌 T+1 交收时序状态机、现货单向多头（静态拦截 `-1` 做空信号）、涨跌停板流动性截断、一手 100 股向下取整以及精准印花税（0.05%）、过户费与佣金摩擦模型。

设计文档：[62 可插拔市场目标](docs/architecture/62-pluggable-market-targets.md) · [66 QuantLab 适配器与 A 股微观结构](docs/architecture/66-quantlab-adapter-a-share-microstructure-and-relay-handover.md)

### 4. 自主进化引擎与赛马接力净额平滑换仓
生产 worker 小时级扫描全部孵化中的模拟盘策略，回答**“有没有用、有没有卡住、判断得对不对”**：
- **基准相对退化判定**：前后各 7 天策略表现扣除标的同期买入持有变化，大盘普跌不冒充策略退化；
- **持仓净额对冲平滑接力 (Position Netting Relay)**：赛马优胜换仓时，`PositionNettingRelayService` 计算母子策略持仓交集并原地保留共有份额 $\min(P_i, C_i)$，仅对净额差量 $\Delta = C - P$ 切分为 $K$ 期平滑切片执行，重合资产换手节约率超 80%，极大减少摩擦滑点；
- **效果账本与告警**：汇总周期、任务、证据与胜出率；数据缺口停摆与严重报错自动触发告警，直连飞书 Webhook 交互卡片。
- **每个母体都有变体（可选开启）**：模拟盘母体运行满 7 天，即使退化证据不全也能生成变体；探索任务可交给确定性的一步参数微调研究员；严格终验未过、但同窗不明显差于母体的候选也能进入赛马。接班仍须在前向赛马中胜出。
- **生产变体流水线与 `production_3slot` 预设**：`ARC_AVO_RESEARCH_ENABLED=true` 默认启用 `avo_research_loop`（不再强绑定 `MISSION_RUNTIME_WORKER_ENABLED`），支持通过 `ARC_EVOLUTION_BOOTSTRAP_PRESET` 与 `POST /api/v1/arc/evolution/preset` 应用 `EVOLUTION_PRESETS["production_3slot"]`；`evaluate_auto_review` 对 `is_source_variant` 候选按绑定 `research_capital`（`<= 10000`）校验放行 1000U+ 变体，并结合 `effective_validation_criteria` 缩放 `policy_passed`。

设计文档：[63 进化加固](docs/architecture/63-evolution-effectiveness-alerts-and-benchmark.md) · [66 赛马平滑换仓](docs/architecture/66-quantlab-adapter-a-share-microstructure-and-relay-handover.md)

### 5. 无头研究引擎模式、分级探活矩阵与 BitPro 唯一工作台收口
- **无头研究引擎与低内存基线（`HYPERTRADE_HEADLESS_MODE`）**：生产部署（`docker-compose.yml` 默认开启 `HYPERTRADE_HEADLESS_MODE: ${HYPERTRADE_HEADLESS_MODE:-true}`，共享 `hypertrade-api:latest` 镜像并设定 `api mem_limit: 2g`、`worker mem_limit: 3g`、`MALLOC_ARENA_MAX: ${MALLOC_ARENA_MAX:-2}`）下，操作交互统一收口至 BitPro 工作台（`/ai-lab` 与 `/evolution`），HyperTrade Web 顶部展示无头引导横幅并附直达链接。运行时对 `pandas`、`numpy`、`pyarrow`、`backtrader`、`yfinance` 实施按需懒加载（`api` + `worker` 冷启动基线 RSS 合计降低约 `259 MB`），Worker 心跳后台线程每 60s 执行 Linux `malloc_trim(0)` 归还空闲堆页，且 RAG 混合检索、三层认知记忆与跨任务 `avo.development` 召回均采用窄列 SQL/JSON 投影替代整行 ORM 物化。Worker 停用冗余的 `market_ingestion`、`market_rest_supplement`、`paper_trading` 与 `autonomous_market_pulse` 循环（亦可通过 `MARKET_INGESTION_ENABLED` 独立控制），并对非关键扫描循环在首次启动时按 2s/5s/8s/12s/15s 错峰调度以消除冷启动并发峰值。`bitpro/mcp.py` 兼容 `strategy_search(status=running)` 多口径收益/回撤字段，并在 `paper_dashboard` 可用时避免误报 `monitor_data_gap`。契约详见 [headless-bitpro-fusion](docs/contracts/headless-bitpro-fusion.md)。
- **探活矩阵**：`/livez`（进程存活）、`/readyz`（`SELECT 1` 数据库就绪）、`/healthz`（包含 DB 延迟、QuantLab/BitPro 适配器心跳、worker 存活心跳、Paper 会话与令牌审计全景诊断）、`/version`（运行中的提交 SHA，发布流程每次部署后据此校验），原生适配 K8s 探针；
- **HyperMonitor 控制面工作台 (`/harness`)**：React 19 + TypeScript 5.9 + Tailwind CSS 三层外壳（`ConsoleShell`），提供暗黑曜石（`#070708`/`#141416` + 紫粉渐变）与浅紫白卡双主题切换，将原 9 个页签收敛为 4 个按需懒加载控制面路由（`/harness` 多轮 Co-Pilot 与 Flight Recorder、`/harness/missions` ARC 3-Slot 进化与 Mission 工作区、`/harness/knowledge` 三层认知记忆与治理、`/harness/system` Worker Stall 取证与统一告警/错误台账）；`/harness` 首屏严格只请求 `GET /api/harness/overview`（含 `headless_mode` 与 `missions_summary`）与 `GET /api/healthz`。

设计文档：[09 前端 Harness](docs/architecture/09-frontend-harness.md) · [67 生产级探活与令牌轮换](docs/architecture/67-production-observability-probes-and-token-rotation.md)

---

## 🛡️ 有界恢复与质量门禁

自进化质量门禁：来源参数提议也必须绑定可核验引用、明确反证及净收益提高/回撤降低目标；仅减少交易次数不算改进。已知执行失败单独结算为失败研究，不当作交易成绩继续突变。来源回测比较要求同执行环境、成本、封存行情及经济输入；Paper审核须与最终通过回执及源码一致。人工暂停不能被旧回执覆盖。部署健康检查断连仅对已有行动回执有界重试，五次失败或24小时上限停止；审计恢复脚本可复核原绑定后恢复部署断连等待，不补预算、不重置Paper。

同版本中断继续原job；旧执行环境/后端包已变化时，严格保留原冻结校验，通过明确前序关系创建同经济输入的新版本重验。旧job和快照不覆盖，整条恢复链仍受2次上限约束；已知等待显示为验证中而非要求人工处理。

研究回测在外部副作用前后持久保存行动检查点：请求、attempt、源码、job与冻结输入绑定；断连后读取原job，interrupted最多恢复2次，失败/取消不重试。最多连续5次读取失败或等待24小时后明确要求对账，操作者停止不能被恢复器覆盖。部署顺序为BitPro持久幂等接口先行。

```mermaid
flowchart LR
    A[研究行动] --> J[(持久行动检查点)]
    J --> B[冻结回测job]
    B --> S{真实状态}
    S -->|运行中| J
    S -->|中断| R[有界恢复原job]
    R --> B
    R -->|版本失效| V[关联版本重验]
    V --> B
    S -->|完成| Q[结果与母体比较]
    S -->|失败或取消| F[失败证据]
```

部署从实际 Docker network 获取 BitPro 主机网关，并验证 API/worker 的 DNS 与认证健康请求。未知开发副作用只能凭精确外部对账回执收敛失败，不能盲目重试或宣称成功。

---

## 💻 快速开始

### 后端与数据库

```bash
uv sync
docker compose up -d postgres
uv run alembic upgrade head
uv run uvicorn hypertrade.main:app --app-dir backend/src --reload --host 0.0.0.0 --port 3334
```

独立启动 worker 进程（生产 Compose 默认 `HYPERTRADE_HEADLESS_MODE=true`，仅保留 ARC 研究、进化、自动评审、观察、对账、赛马裁判、监控、心跳、RAG 与 Mission 循环）：

```bash
uv run python -m hypertrade.worker
```

### 前端开发

```bash
cd frontend && pnpm install && pnpm dev
```

### 探活与健康检查

```bash
curl http://localhost:3334/livez
curl http://localhost:3334/readyz
curl http://localhost:3334/healthz
```

### 目标与研究触发

查询当前已注册的市场目标（BitPro / QuantLab）：
```bash
curl http://localhost:3334/api/portfolio/targets
```

触发一次加密货币趋势策略自主研究：
```bash
curl -X POST http://localhost:3334/api/v1/arc/missions \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-crypto-1" \
  -d '{
    "objective": "研究一个适应 BTC 高波动的趋势策略，过检后进入模拟盘孵化",
    "symbol": "BTC-USDT-SWAP",
    "timeframe": "1H",
    "max_candidates": 5
  }'
```

查看 HET 假设演进树与净额换仓计划：
```bash
curl http://localhost:3334/api/research/hypothesis-tree
curl http://localhost:3334/api/portfolio/relay/handovers
```

---

## 🧪 质量与门禁验证

```bash
./scripts/check.sh
```

一条命令跑完全部门禁：前端（lint / vitest 72 项 / 生产构建）+ 后端（Ruff 代码检查与格式化 + Mypy 严格类型检查 + Pytest 全量测试，当前 3089 项通过、3 项跳过）。

---

## 🛠️ 技术栈

| 图层 | 技术选择 |
|-------|-------------|
| **控制面** | FastAPI 0.122+ / Uvicorn，作用域安全令牌，`/livez`, `/readyz`, `/healthz` 容器探活矩阵，游标可续传 SSE |
| **凭据安全** | `TokenRotationService`（SHA-256 单向散列，零明文存储，24h 宽限期热轮换，7天临期审计） |
| **运行时与领域** | Python 3.12+、Pydantic v2 严格合同，模块化单体 + ports-and-adapters |
| **存储** | SQLAlchemy 2.0 + Alembic（53 个迁移），PostgreSQL 14+ 带 `pgvector` |
| **Worker 集群** | asyncio + PostgreSQL SQL lease 租约（受监督多并发后台循环；无头模式停用本地行情/模拟盘/脉冲，默认开启 `avo_research`） |
| **研究与演进中枢** | ARC + RD-Agent 假设演进树 (HET) + Co-STEER 代码合成器 + `ASTGatekeeper` 语法守卫 |
| **多市场目标适配** | `market_target.v1` 与 `market-evolution.v1` MCP 契约；BitPro (Crypto) + QuantLab (A股) |
| **A 股微观规则** | `AShareMarketRules` / `AShareRuleValidator`（T+1 状态机、现货单向多头、一手100股、万2.5/5bps） |
| **平滑换仓接力** | `PositionNettingRelayService`（持仓交集保留 $\min(P,C)$，净额差量 $\Delta = C-P$ 分批平滑切片，换手节约 >80%） |
| **策略沙箱** | UDS 隔离进程、非 root、无网络、只读根、资源限制、digest 绑定 |
| **前端与终端** | React 19 + TypeScript 5.9 + Vite 8 + Tailwind CSS（HyperMonitor 四视图控制面）；Tauri 桌面端；Textual TUI；`ht` CLI |
| **部署** | Docker Compose + Nginx + GitHub Actions（`main` 分支自动部署） |

---

## 📚 文档地图

| 入口 | 内容 |
|---------|-----------------------------|
| [架构总览](docs/architecture/00-overview.md) | 架构阅读引导与**架构变更同步强准则** |
| [33 系统架构](docs/architecture/33-system-architecture.md) | 生产实现全景快照：多市场目标、运行时分层、安全与探活矩阵 |
| [66 QuantLab 与 A 股微观结构](docs/architecture/66-quantlab-adapter-a-share-microstructure-and-relay-handover.md) | QuantLab 适配器、向量化策略转译器、A 股微观规则与持仓净额平滑换仓 |
| [09 前端 Harness](docs/architecture/09-frontend-harness.md) | HyperMonitor 四视图控制面工作台、双主题外壳与严格按需取数架构 |
| [67 生产级探活与令牌轮换](docs/architecture/67-production-observability-probes-and-token-rotation.md) | `/livez`, `/readyz`, `/healthz` 探活矩阵、`TokenRotationService` 与 Stall 取证 |
| [65 RD-Agent 演进与分层记忆](docs/architecture/65-rd-agent-evolution-and-finmem-layered-memory.md) | 假设演进树（HET）、Co-STEER 代码合成与 FinMem 三层认知记忆 |
| [64 全自主交易 Agent 架构](docs/architecture/64-autonomous-trading-agent-system-architecture.md) | 统一感知总线、三速协同决策与受控自主边界 |
| [62 可插拔市场目标](docs/architecture/62-pluggable-market-targets.md) | `market_target.v1` / `market-evolution.v1` 契约与接入方式 |
| [63 进化加固](docs/architecture/63-evolution-effectiveness-alerts-and-benchmark.md) | 效果账本、数据缺口告警、基准相对退化判定 |
| [产品规格](docs/spec.md) | 产品范围、用户旅程、验收与非目标 |
| [进度日志](docs/progress.md) | 当前已验证状态与生产证据 |
| [交付合同](docs/contracts/) | 逐 Sprint 的交付范围与技术规格 |
| [运行手册](docs/runbooks/) | 部署、监控、故障排查 |
| [开发者指南](docs/developer-guide.md) | 本地开发与扩展入口 |

---

## 🖥️ 终端流式研究与交互

`ht research start "研究目标"` 默认跟进整个研究过程：交互终端显示工作流、活动和详细日志，管道输出为逐行事件流。`--detach` 仅提交，`--plain` 强制逐行输出。已有任务使用 `ht research watch <任务ID>` 重新连接。

---

## 🤝 社区与贡献指南

我们非常欢迎来自开源社区与量化研究者的反馈、议题讨论与代码贡献！

- **社区讨论区**：欢迎在 [GitHub Discussions](https://github.com/Shadowell/HyperTrade/discussions) 中交流前沿策略假说、Agent 架构设计与本地部署问答。
- **贡献规范**：参与开发请查阅 [CONTRIBUTING.md](CONTRIBUTING.md) 与社区行为准则 [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)。
- **安全漏洞披露**：遵循负责任的安全披露准则，漏洞请参阅 [SECURITY.md](SECURITY.md) 私下联络。
- **项目路线图**：关注与参与进行中的里程碑与新手友好任务 [Roadmap v0.2.0](https://github.com/Shadowell/HyperTrade/issues/59)。

---

## 📄 开源许可与免责声明

基于 MIT 许可证开源。详见 `LICENSE` 文件。

> **免责声明**：本仓库中的任何内容均不构成投资建议。主网实盘交易执行由风控硬性禁用（`live_allowed=false`）。

## 自愈证据边界（2026-10-11）

旧自愈参数建议不代表已验证候选。缺少不可变候选回测回执时验证失败，不借用母策略结果，不发送成功通知或启动 Paper；正常 ARC 来源变体、同窗验证与审核流程仍负责自动研发。7 维归因复用执行证据合同，汇总回测指标不能推出交易路径或因果结论；数据缺口扫描保持 unavailable，不生成伪候选。

2026-10-15：ARC 新增 `GET /api/v1/arc/variant-status?source_strategy_id=…&candidate_strategy_id=…` 只读摘要。限定 BitPro 目标并精确绑定母体/候选，只选取持久投影子字段与当前受阻任务最近一条阻塞事件，不重建控制器、不加载完整事件/模型对话；权限继续为 `arc:read`。最多检索母体最近100条任务，无匹配返回 `not_found`，不代表审核通过。

2026-11-18：完成生产 Agent 全链路四项升级：① **自主变体流水线疏通与 `production_3slot` 预设**（`ARC_AVO_RESEARCH_ENABLED=true`、`ARC_EVOLUTION_BOOTSTRAP_PRESET`、`POST /api/v1/arc/evolution/preset`、来源变体绑定资金校验放行 `<= 10000` 及 `effective_validation_criteria` 周期缩放）；② **BitPro MCP 加固与 `MissionRuntime` 融合**（线程安全 LRU `httpx.Client` 连接池、Docker/401/403 诊断提示、15s `probe_connectivity` 与前端 `BitProCard` 实时探活徽章、对齐 `bitpro-mcp-v1` 协同事件总线/复盘/监控/FactorLab Studio 端点、`bitpro_paper_stop` 强制 `clear_metrics=False` 连续性守卫，以及 `MissionRuntime` 新增 `bitpro.paper_snapshot`/`bitpro.variant_status`/`arc.evolution_status` 与 `#123` 数值策略上下文解析）；③ **认知与操作记忆统一闭环**（同源 `lineage_key` 跨 Mission 召回、`paper_observation_ended` 赛马终裁情景、零模型 `deterministic_causal_summarizer` 蒸馏并同步至 `MemoryItem`、统一 `memory.search`/`memory.write`/`ThreadTurnService._consolidate_memory` 及 `/api/harness/overview` 与 `/api/memory` 认知遥测）；④ **死代码清理**（移除遗留 `hypertrade.ui`、`agent/formatters.py`、`risk/canary.py`、5 个原型脚本及废弃 `self_healing_evolution_loop`，并由 `tests/test_dead_code_hygiene.py` 持续守卫）。

2026-11-18（HyperMonitor 工作台重构与控制面 API 完善）：移除 `QuantumPortfolioDashboard.tsx` 与内联 `PortfolioLifecyclePanel`，将 9 个视图收敛为 4 个懒加载 HyperMonitor 控制面路由（`/harness`、`/harness/missions`、`/harness/knowledge`、`/harness/system`），采用暗黑曜石（`#070708`/`#141416` + 紫粉渐变）与浅紫白卡双主题三层 `ConsoleShell`、严格首屏按需取数、统一 `apiGet`/`apiPost`/`apiPut`/`apiDelete` 客户端及多轮 Co-Pilot（快捷诊断芯片、非破坏性会话切换、Turn 中断）；后端在 `GET /api/harness/overview` 补齐 `headless_mode` 与 `missions_summary`（无头跳过休眠查库并由 `bitpro_capabilities()` 派生 `bitpro.tools`），新增 `GET /api/v1/arc/runtime-errors`、`GET /api/agent/v1/threads`，并支持将 `mis_*` `AgentMission` 投影为 `agent-observability-v1` 飞行记录。

研究方法支持两轮配对回测，从首轮反例生成下一代方向排序；独立 Paper 证据决定默认规则晋级。[研究规则配对实验](docs/architecture/63-evolution-effectiveness-alerts-and-benchmark.md)。
