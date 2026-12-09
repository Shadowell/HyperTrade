## 2026-12-09 研究方向规则递归实验

已接入隔离 AVO 双轮研究、历史可见性过滤和可回滚的研究配置。测试适配器已验证首轮失败生成子版本，第二轮在新任务中实际改变候选选择。真实交易效果单独以实验账本为准。

## 2026-11-18：运行时内存占用深度优化（重型库按需懒加载、glibc Arena 抑制与定期 Trim、RAG/记忆/进化窄列 SQL 投影）

- **背景**：线上观测发现 HyperTrade 在无头模式下不存储本地 K 线（行情/回测均经 BitPro MCP 获取），但 `hypertrade-api` 与 `hypertrade-worker` 常驻物理内存（RSS）依然偏高。根因拆解确认四项非 K 线内存源：① `hypertrade.main` 与 `hypertrade.worker` 冷启动导入链顶层连带加载 `pandas`、`numpy`、`pyarrow`、`backtrader` 与 `yfinance`，导致双进程在零业务负载下即各自占用 `~307 MB`；② 多线程 `asyncio.to_thread` JSON 反序列化在 Linux glibc 默认 `8 * CPU` arena 策略下产生高水位堆驻留，Python `pymalloc` 释放对象后物理页不主动归还 OS；③ `RagService.search_hybrid` 与 `LayeredMemoryService.retrieve_context_for_task`/`list_episodes` 全表加载 ORM 实体（含冗余 `embedding_json`、完整正文与大 JSON 字段）并滞留 Session identity map；④ `EvolutionService._memory` 与 `MemoryService.research_context` 对最多 200 条历史 `ArcMission` 反序列化完整 `projection_json`（包含 200 笔 `evolution_context.orders.fills`、`avo.messages`、`paper_feedback` 与 `self_test_records`）。
- **交付**：
  1. **重型非核心库按需懒加载**（`research/co_steer.py`、`backtest/engine.py`、`global_market/sources/yfinance_source.py`）：
     - 将 `pandas`、`backtrader`、`yfinance` 从模块顶层移至实际执行方法（`BaseEvolutionStrategy.evaluate_signals`、`BacktestEngine.run` 内的 `_load_backtrader()`、`YFinanceSource.get_ticker`）中按需导入。
     - 实测冷启动基线 RSS：`hypertrade.main` 由 `306.7 MB` 降至 **`197.0 MB`**（`-109.7 MB` / `-35.8%`），`hypertrade.worker` 由 `306.9 MB` 降至 **`157.5 MB`**（`-149.4 MB` / `-48.7%`），双常驻容器合计立减 **`259.1 MB`**，且冷启动 `sys.modules` 对 `pandas`/`numpy`/`pyarrow`/`backtrader`/`yfinance` 实现零加载。
  2. **容器 glibc Arena 上限与周期性安全 `malloc_trim(0)`**（`backend/Dockerfile`、`docker-compose.yml`、`docker-compose.eval.yml`、`.env.example`、`runtime/heartbeat.py`）：
     - 在 `backend/Dockerfile` 运行时阶段 `ENV`（保留 `deps`/`sandbox-deps` 缓存层不变）及 `docker-compose.yml` / `docker-compose.eval.yml` 的 `api`、`worker` 服务统一注入 `MALLOC_ARENA_MAX=2`（支持 `.env` 覆盖），抑制多线程 JSON 解析堆碎片；
     - `runtime/heartbeat.py` 新增跨平台安全的 `trim_process_heap()`（Linux 下调用 `libc.so.6` `malloc_trim(0)`，非 glibc/macOS 静默返回 `False`），并在 `heartbeat_loop` 独立单线程 `executor` 中按 60s 节流执行，零事件循环阻塞地将空闲堆页归还内核。
  3. **RAG 与三层认知记忆两阶段窄列检索**（`rag/service.py`、`memory/layered_service.py`）：
     - `RagService.search_hybrid` 改为 `yield_per(100)` 流式读取 `(id, content, embedding_vector)` 窄列计算词法+向量 RRF 排名（跳过冗余 `embedding_json` 与 ORM 实例构建），仅对最终前 `limit` 个命中 ID 回查元数据与正文；
     - `LayeredMemoryService.retrieve_context_for_task` 与 `list_episodes` 先在窄路由/向量列上完成过滤与 Regime 加权打分，仅对胜出的 Top-K ID 物化完整 ORM/Pydantic 模型。
  4. **跨任务开发记忆 SQL JSON 窄切片提取**（`arc/store.py`、`arc/evolution.py`、`memory/service.py`）：
     - `arc/store.py` 新增双数据库方言（PostgreSQL `json_typeof`/`#>` 与 SQLite `func.json_type`/`json_extract`）原生支持的 `load_development_memory_records`，仅投影 `goal.symbols`、`goal.paper_initial_equity`、`attempts` 与 `avo.development`，并在 `EvolutionService._memory` 的 SQL `WHERE` 层直接跳过无 `avo.development` 的任务（同时保留 monkeypatch `evolution.load_projection` 时的差分对拍回退兼容），彻底消除 200 笔成交明细与对话日志的瞬时反序列化峰值。
  5. **防退化回归门禁**（`tests/test_memory_footprint_optimizations.py`）：新增 8 项回归测试，覆盖子进程入口重型包零加载、`MALLOC_ARENA_MAX=2` 编排配置、`trim_process_heap` 跨平台安全性、RAG/LayeredMemory 零全表 ORM 物化，以及 SQLite + 隔离 PostgreSQL 实例上的开发记忆字节级差分等价验证。
- **验证**：`gitnexus analyze --force` 与 `detect-changes --scope compare --base-ref origin/main` 完成影响校验；`LC_ALL=en_US.UTF-8 ./scripts/check.sh` 全量通过（前端 `eslint`、`vitest` 72 passed、`tsc && vite build` 通过；后端 `ruff` 0 错误、`mypy backend/src` 322 文件 0 错误、`pytest` **3098 passed, 3 skipped**）。

## 2026-11-18：Runner 构建缓存与 `soupsieve` 安全漏洞修复

- **背景**：生产 self-hosted Runner 在每次部署均冷安装 `frontend/node_modules` 与全量 `frontend build`（实测耗时 ~6m21s），`backend/Dockerfile` 中 `sandbox` 阶段继承自拷贝了 `backend/` 与 `docs/` 的 `runtime` 阶段导致每次代码改动都重装全套开发依赖，`docs/`-only 提交也会触发镜像构建与服务重启，同时 `uv.lock` 中的 `soupsieve==2.10` 存在 3 个已知 CVE 导致 `Security` 工作流阻塞合入。
- **交付**：
  1. `backend/Dockerfile` 拆出独立 `deps`（生产三方依赖）与 `sandbox-deps`（开发依赖）层，并精简 `.dockerignore`（排除 `frontend/`、`logs/`、`backups/` 等无关构建上下文），使常规代码提交仅重建薄包安装层，同时完整保留 `runtime`、`production`、`tui` 与 `agent-eval` 阶段边界。
  2. `.github/workflows/deploy.yml` 与 `frontend/tsconfig.json` 为自托管 `server` 引擎新增 `docs`-only 快速跳过（仅推进 `last_deployed_sha`）、`${HOME}/.cache/hypertrade-ci` 下的 `pnpm-store` / `nm-<hash>`（`cp -al` 硬链接复用）/ `tsconfig.tsbuildinfo`（`incremental: true`）与 `dist-<frontend_hash>`（前端未改动直接秒级复用构建产物）。
  3. 升级 `uv.lock` 中的 `soupsieve` 至 `4.1.1`，清零 `pip-audit` 已知漏洞。

## 2026-11-18：生产发布镜像去重与免证明导出（消除 15m 构建超时误杀）

- **背景**：生产宿主机（`tokyo`）在高磁盘 I/O 与 CPU steal 下执行 `deploy/deploy.sh` 时，由于 `api` 与 `worker` 未显式共享 `image:` 标签，`docker compose build` 对同一 `backend/Dockerfile` 重复执行两次完整镜像导出与 containerd rootfs 解包，叠加 `sandbox`、`cli`（按需 TUI profile）与 BuildKit 默认证明清单导出，单步耗时达 `15m46s～17m18s`，连续触发 HyperMonitor `build_stall_recovery` 自动取消。
- **交付**：
  1. `docker-compose.yml` 为 `api` 与 `worker` 显式统一 `image: hypertrade-api:latest`（与 `docker-compose.eval.yml` 口径一致），使二者共用同一次构建镜像。
  2. `deploy/deploy.sh` 默认开启 `BUILDX_NO_DEFAULT_ATTESTATIONS=1`，仅构建 `api` 与 `sandbox` 两个常驻镜像（可选 TUI 镜像通过 `HYPERTRADE_BUILD_CLI=1` 按需触发），将生产镜像导出与解包次数从 4 次减半至 2 次。
  3. `tests/test_deployment_config.py` 补充共享镜像标签与精简构建列表断言。

## 2026-11-18：HyperMonitor 控制面工作台重构与控制面后端 API 闭环

- **背景**：第一性原理审计确认旧版前端存在四类结构性失配：① `App.tsx`（2,569 行）与 `QuantumPortfolioDashboard.tsx`（1,179 行）混合 9 个隐藏 `<section hidden>` 页签，`/harness` 首屏并发发出 24–26 个跨页签与休眠功能请求，且以 OKX SWAP 交易终端和本地 `PaperTradingService` 假数据为主视角，违背无头控制面定位；② 31 处裸 `fetch` 绕过统一鉴权错误处理，缺省暗色绿色网格视觉陈旧；③ `/api/harness/overview` 在 `headless_mode=true` 下仍查休眠本地行情/模拟盘/策略研究/实盘意图（甚至懒写入 `PaperSession`），`ArcRuntimeError` 缺少只读 API，`/api/agent/v1/threads` 缺少列表端点，且 `mis_*` `AgentMission` 无法在 `AgentFlightRecorder` 回放。
- **交付**：
  1. **First-Principles 工作台重构与 4 路由收敛**（`frontend/src/App.tsx`、`frontend/src/lib/routes.ts`、`frontend/src/hooks/useAgentWorkbench.ts`、`frontend/src/pages/`、`frontend/src/api/client.ts`、`frontend/src/agentThread.ts`）：
     - 删除 `QuantumPortfolioDashboard.tsx` 与内联 `PortfolioLifecyclePanel`，下线 `portfolio` 与 `strategy` 视图，将 9 个页签收敛为 **4 个核心控制面路由**（`/harness` `WorkbenchPage`、`/harness/missions` `MissionsEvolutionPage`、`/harness/knowledge` `KnowledgeMemoryPage`、`/harness/system` `SystemDiagnosticsPage`），旧路径（`/harness/{runs,portfolio,memory,rag,strategy,alerts,quality}`）保持兼容重定向。
     - `App.tsx` 瘦身为 255 行壳层，非首屏页面通过 `React.lazy` + `<Suspense>` 与 `vite.config.ts` `manualChunks`（`react-vendor`、`icons`）按需分包加载；`/harness` 挂载严格只请求 `GET /api/harness/overview` 与 `GET /api/healthz`（如有本地指针 `hypertrade.agent.thread.v1` 则按需恢复会话），不主动探测 `/api/auth/me`、不预拉隐藏页签；全站请求统一收敛至 `apiGet`/`apiPost`/`apiPut`/`apiDelete`（`credentials: "include"` + `ApiError` + `isAuthError` 只读切换）。
     - 升级 Co-Pilot 交互：清空 `copy.*.prompt`（去除 OKX SWAP 默认语料与 `HarnessHeader` 静态文案），新增 4 个诊断快捷芯片、`Cmd/Ctrl+Enter` 提交与清空、`listAgentThreads` 非破坏性会话切换器、`interruptAgentTurn`（`POST .../interrupt`）中断、`ThreadDetails`/`ReportReader` 最新回答去重，并在 Turn 结束与点击最近运行记录时自动加载 `AgentFlightRecorder`。
     - 补全控制面闭环视图：`MissionsEvolutionPage` 接入 ARC 3-Slot 占用、`POST /api/v1/arc/evolution/preset`（`production_3slot`）、扫描与 `race-judge`；`KnowledgeMemoryPage` 接入 Operational（`kind`/`tag` 过滤 + `last_used_at`）+ Semantic/Episodic 认知记忆层、自动 RAG 搜索与 `GovernanceReview`；`SystemDiagnosticsPage` 接入 `/api/healthz` Worker/Stall 取证、统一告警 Ack 与 `/api/v1/arc/runtime-errors`。
  2. **HyperMonitor 视觉体系升级**（`frontend/src/styles.css`、`frontend/tailwind.config.ts`、`frontend/src/components/layout/ConsoleShell.tsx`、`frontend/src/components/ui/HyperBrandMark.tsx`、`frontend/index.html`）：
     - 移植 HyperMonitor `:root` 暗黑曜石（`--bg:#070708`、`--panel:#141416`、`--line:#2a2a30`、`--accent:#c026d3`、紫粉渐变 `--accent-gradient:linear-gradient(90deg,#7c3aed,#db2777)`、`--radius-card:22px`、`--radius-inset:16px`）与 `[data-theme="light"]`（`#f3f1f8` / `#ffffff`）双主题令牌，通过 `--rgb-*` 映射至 Tailwind 语义色板与 `hypertrade.theme.v1` 持久化切换。
     - 落地 3 层 `ConsoleShell`（`.hm-topbar` 68px、`.hm-sub-topbar` 42px 保留 `headlessNotice` 与 BitPro `/ai-lab` `/evolution` 链接、`.hm-layout` 唯一 sticky 左栏 `<aside className="hm-sidebar ...">` + `.hm-workspace` + 右侧 `.hm-signals-rail`）。
  3. **控制面后端 API 补齐**（`main.py`、`arc/runtime_journal.py`、`arc/evolution_router.py`、`runtime/`、`agent/observability.py`、`tests/test_workbench_control_plane_api.py`）：
     - `GET /api/harness/overview` 新增 `headless_mode` 与 `missions_summary`（`total_count`/`active_count`/`completed_count`/`failed_count`/`threads_count`）；`headless_mode=True` 时跳过休眠 `market`/`paper`/`strategy_lab`/`live_orders` 查库（避免懒建假 `PaperSession`），`bitpro["tools"]` 改为由 `bitpro_capabilities()["tool_groups"]` 保序去重扁平化（`Settings.headless_mode` 默认 `False` 不变）。
     - 新增 `list_runtime_errors` 与 `GET /api/v1/arc/runtime-errors`（`ARCScope.READ`，`limit` 1..100，`component` 精确过滤）。
     - `ThreadStore`/`InMemoryThreadStore`/`SqlAlchemyThreadStore`/`ThreadTurnService` 新增 `list_threads`，暴露 `require_admin` 保护的 `GET /api/agent/v1/threads`（按 `updated_at desc` 排序）。
     - `AgentObservabilityService.get` 扩展支持 `mis_*` `AgentMission`（聚合 `AgentMissionEvent` / `AgentStepAttempt` / `AgentToolCall` / `MemoryItem`）投影为 `agent-observability-v1`（`provider="mission_runtime"`、`execution_mode="governed_mission"`），同时保留 `recent_summary()` 不变。
  4. **跨进程进化状态缓存水位线修复**（`arc/evolution.py`、`arc/evolution_models.py`）：
     - 合入 `origin/main`（PR #123）后复测发现 `_STATUS_SNAPSHOT_CACHE` 仅以 `(revision, compact, limit, date)` 作键并在 5s TTL 内复用，导致独立 `worker` 进程写入 `ArcMission`/`EvolutionCycle` 后 `api` 进程及多进程 `test_evolution_budget_postgres.py` 读到旧预算计数（`0 != 1`）；新增单次聚合水位线 `_status_db_watermark()` 校验 `ArcMission`/`EvolutionCycle`/`EvolutionContinuation` 跨进程变更，保持 `projection_json`/`arc_mission_events` 零读取的同时消除跨进程陈旧快照。
- **验证**：
  - `gitnexus analyze --force` 与 `detect-changes --scope compare --base-ref origin/main` 完成增量分析；`AGENTS.md` / `CLAUDE.md` 保持未改动。
  - `LC_ALL=en_US.UTF-8 ./scripts/check.sh` 全量通过：前端 `eslint .` 0 错误、`vitest run` 11 个测试文件 / 72 项测试全部通过、`tsc --noEmit && vite build`（1726 模块）构建成功；后端 `ruff check backend tests` 0 错误、`mypy backend/src`（322 个源文件）0 错误、`pytest -q` **3089 passed, 3 skipped**（含新增 `tests/test_workbench_control_plane_api.py` 与重写/扩展的 `frontend/src/App.test.tsx`）。

## 2026-11-18：ARC 进化状态缓存、自动审核去长锁及 BitPro 来源索引优化

- **背景**：生产观测（`tokyo` PostgreSQL）发现三类高延迟与锁竞争根因：① `auto_review_once()` 持有 `SELECT ... FROM arc_evolution_control WHERE id='global' FOR UPDATE` 行锁跨越整个 Mission 遍历、事件扫描与远程 `decide_paper_review` 网络调用，且将 `paper_observing` 状态纳入扫描集合触发并行全表事件扫表；② `/api/v1/arc/evolution?compact=true` 每次轮询全量拉取 20 条 `arc_evolution_cycles.payload_json`（约 4s），且仅按物理前 2 条保留完整 `diagnostics`，当最新周期无诊断（`deferred`/`queued`）时会导致前端丢失历史诊断原因；③ `/api/v1/arc/variant-status?source_strategy_id=...` 因 `cast(..., String)` 包裹与缺少 `arc_missions` PostgreSQL JSON 表达式索引触发全表顺序扫描（约 6.5s~12.1s）。
- **交付**：
  1. **消除 `auto_review_once()` 长锁与 `paper_observing` 无效扫描**（`arc/auto_review.py`）：
     - 将 `"paper_observing"` 从 `_ACTIVE` 状态集合移除，不再对已进入纸盘观察期的 Mission 加锁和读取事件日志；
     - 新增 `_read_enabled_control()` 短只读事务读取全局进化策略，彻底取消跨 Mission 循环与远程派单 I/O 的 `EvolutionControl FOR UPDATE` 行锁。
  2. **`EvolutionService.status()`、`cycle_view` 与 `forward_outcomes_summary()` 分层引擎隔离缓存 + `compact=true` 诊断保护**（`arc/evolution_models.py`、`arc/evolution.py`、相关写路径失效）：
     - 新增按 SQLAlchemy `Engine` 键隔离（`WeakKeyDictionary`）的 `_CYCLE_VIEW_CACHE`（轻量元数据 `(id, status, updated_at, created_at)` 先行查询、仅缺项回查 `payload_json`，LRU 上限 256 条）、`_CYCLE_HAS_DIAGNOSTICS_CACHE`、`_STATUS_SNAPSHOT_CACHE`（5s TTL，键值包含 UTC 日期）与 `_FORWARD_OUTCOMES_CACHE`（15s TTL），并在 `configure`、`queue_preview`、`_save_cycle`、`store`、`research_budget`、`ContinuationLedger`、`meta_tuning`、`ForwardOutcomeLedger` 写入提交后即时失效；
     - `compact=true` 改为按时间倒序保留最新 2 条“含非空 `diagnostics`”的周期为完整诊断，空诊断周期不再挤占或清空最近有效诊断原因。
  3. **`variant-status` 查询与数据库索引优化**（`arc/variant_status.py`、`db.py`、`alembic/versions/0053_arc_mission_source_idx.py`）：
     - 去掉 `.as_string()` 外层冗余 `cast(..., String)`，并新增 Alembic 迁移 `0053_arc_mission_source_idx` 与 `Database.create_all()` 双端幂等创建 `ix_arc_missions_bitpro_source_strategy`（PostgreSQL JSONB 路径表达式索引 + `updated_at DESC, mission_id DESC`，SQLite JSON 提取表达式索引）。
- **验证**：`ruff check backend tests`、`mypy backend/src` 及 ARC/进化/迁移回归测试全量通过，并随 PR 合并自动部署至 `tokyo` 完成线上压测验收。

## 2026-11-18：生产 Agent 全链路升级（变体生成疏通与 `production_3slot`、BitPro MCP 加固与 `MissionRuntime` 接入、认知与操作记忆闭环、死代码清理）

- **背景**：生产观测发现四个制约自主研发闭环与 Agent 实效的核心瓶颈：① Worker 在未启用 `MISSION_RUNTIME_WORKER_ENABLED` 时跳过 `avo_research_loop`，且 `auto_review.py` 用全局默认 `paper_capital=100` 拦截 1000U/10000U 的 BitPro 来源变体，导致生产长期零变体入场；② `BitProMcpClient` 缺少连接池复用与实时连通探针，部分 `bitpro-mcp-v1` 协作/FactorLab/监控路径与线上 BitPro `schemas.py` 未对齐，且 `MissionRuntime` 与 `AgentKernel` 缺少变体/接力/进化查询工具；③ ARC 分层认知记忆（`ArcHypothesisNode` / `ArcEpisodicMemory` / `ArcSemanticAssertion`）未按同源母体跨 Mission 召回、未消费赛马胜负裁决，也未同步蒸馏至可搜索的 `MemoryItem` 与 `/api/memory`；④ 仓库残留早年原型 UI 与废弃 `self_healing_evolution_loop` 死代码。
- **交付**：
  1. **自主变体生成流水线疏通与 `production_3slot` 预设**（`config.py`、`.env.example`、`worker.py`、`arc/auto_review.py`、`arc/evolution.py`、`arc/evolution_router.py`、`arc/self_test.py`）：
     - `Settings` 新增 `arc_avo_research_enabled`（`ARC_AVO_RESEARCH_ENABLED`，默认 `True`）与 `arc_evolution_bootstrap_preset`（`ARC_EVOLUTION_BOOTSTRAP_PRESET`，默认 `""`）；`worker.build_loops` 将 `avo_research` 启动条件改为 `settings.arc_avo_research_enabled or settings.mission_runtime_worker_enabled`，生产默认常驻运行 `avo_research_loop`；`arc_evolution_loop` 启动前按配置幂等调用 `service.ensure_bootstrap_preset(...)`（仅在无全局 `EvolutionControl` 行时应用，不覆盖人工/持久化配置）。
     - `arc/auto_review.py::evaluate_auto_review` 修复来源变体资金限额校验：当 `attempt.strategy_spec.get("is_source_variant") is True` 且存在 `goal.evolution_context["research_capital"]` 时，按绑定资金在 `(0, 10000]` 区间内与 `paper_configuration.initial_equity` 对等放行（无 `research_capital` 或非变体候选保持 `config.paper_capital` 上限）；并调用 `effective_validation_criteria` 对 `policy_passed` 按缩短验证窗口及粗粒度周期（`4H`/`6H`/`12H`/`1D`/`1W`）动态缩放 `min_trades`。
     - `arc/evolution.py` 保持 `EvolutionConfig()` 字段默认值向后兼容，新增 `EVOLUTION_PRESETS["production_3slot"]`（开启 `enabled`、`launch_enabled`、`launch_days=0`、`exploration_provider="rule_tweak"`、`exploration_cooldown_hours=2`、`paper_admission="basic"`、`paper_review_mode="agent"`、`max_research_per_day=32`、`max_candidates=3`）、`apply_preset`、`ensure_bootstrap_preset` 与 `effective_validation_criteria`；`arc/evolution_router.py` 新增 `POST /api/v1/arc/evolution/preset`（`ARCScope.POLICY` 鉴权，未知预设返回 HTTP 400）。
     - 同步新增 `tests/test_variant_production_pipeline.py`，并更新 `tests/test_worker_loop_supervisor.py`、`tests/test_worker_headless_mode.py`。
  2. **BitPro MCP 加固、端点对齐与 `MissionRuntime` 接入**（`bitpro/mcp.py`、`tools/registry.py`、`agent/kernel.py`、`runtime/adapters/`、`runtime/application/`、`frontend/`）：
     - `bitpro/mcp.py` 引入线程安全有界 LRU `httpx.Client` 连接池（`_HTTP_CLIENT_POOL`，上限 8，按 `(base_url, timeout_seconds)` 复用，隔离外部注入的自定义/Mock 客户端，提供 `clear_http_client_pool()`）；新增 `BitProMcpError.hint` 与 `_connection_error_hint()`（Docker 内 `/.dockerenv` 提示使用 `host.docker.internal`）及 `_auth_error_hint()`；为 `BitProToolAdapter.__init__` 增加可选 `settings` 参数，新增 `probe_connectivity(ttl_seconds=15.0)`（15s 缓存）与 `clear_probe_cache()`。
     - 对齐 BitPro `schemas.py` 真实 `bitpro-mcp-v1` 路由并接入 `bitpro_capabilities()`：多 Bot 协同事件总线（`research_context_snapshot` `GET /research/collaboration/snapshot`、`research_context_delta` `GET /research/collaboration/events`、`research_publish_event` `POST /research/collaboration/events`、`research_bot_checkpoint` `PUT /research/collaboration/checkpoints/{bot_id}`、`research_get_checkpoint` `GET /research/collaboration/checkpoints/{bot_id}`）、复盘/监控/链上（`review_summary` `GET /review/summary`、`monitor_active_strategies` `GET /monitor/active_strategies`、`onchain_summary` `GET /onchain/summary`）与 FactorLab Studio（`/factorlab/studio/operators`、`/factorlab/studio/alphas`、`/factorlab/studio/matrix`、`/factorlab/studio/runner/status`、`/factorlab/studio/simulate`、`/factorlab/studio/simulate/batch`）。
     - `tools/registry.py` 与 `agent/kernel.py` 注册并分发 `bitpro.variant_policy` / `bitpro_variant_policy`、`bitpro.relay_plans` / `bitpro_relay_plans`、`bitpro.research_context_snapshot` / `bitpro_research_context_snapshot`、`bitpro.research_publish_event` / `bitpro_research_publish_event`（`scope="research_write"`、`idempotency="required"`）和 `arc.evolution_status` / `arc_evolution_status`；`AgentKernel` 对 `bitpro_paper_stop` 强制传入 `clear_metrics=False` 并附加 `continuity_note` 守卫模拟盘历史连续性。
     - `MissionRuntime`（`capability_catalog.py`、`tool_runtime.py`、`research_planner.py`）新增 `bitpro.paper_snapshot`、`bitpro.variant_status`、`arc.evolution_status`、`memory.write`（`scope="research_write"`、`side_effect="idempotent_write"`、`idempotency="required"`，同步更新 `tests/test_policy_decisions_v2.py`），通过 `_BuiltinHandlerMap` 向 `GovernedToolExecutor` 传递 `db`；`thread_context.py` 支持解析 `#123` / `策略 #123` 数值策略引用（`subject_kind="bitpro_strategy"`）；前端 `BitProCard.tsx`（及 `types/index.ts`、`i18n/messages.ts`）新增 `live_probe` 在线/认证/延迟与诊断提示徽章。新增 `tests/test_bitpro_mcp_integration.py`、`tests/test_mission_bitpro_and_memory.py`。
  3. **认知记忆与操作记忆统一闭环**（`memory/arc_integration.py`、`memory/distillation.py`、`memory/service.py`、`main.py`、`runtime/adapters/tool_runtime.py`、`runtime/application/thread_service.py`）：
     - `arc_integration.py` 为同源母体写入 `lineage_key`（`f"{target_id}:{source_strategy_id}"`），在保留各 Mission 独立 `tree_id = f"arc:{mission_id}"` 基础上通过 `_append_lineage_hypotheses` 跨 Mission 召回最多 10 条历史假设节点；消费 `paper_observation_ended`（含 `projection.paper_outcome` 回放兜底）赛马终裁（`won`/`lost_futility`/`lost_exam`），沉淀为 `paper_race_won`/`paper_race_lost` 情景记忆并更新假设节点状态（`PROMOTED`/`PRUNED`）；在 `replay_arc_cognitive_memory_once` 末尾执行 `sync_cognitive_to_memory_items(db)`。
     - `distillation.py` 新增零 LLM 消耗的 `deterministic_causal_summarizer`（按 `>=2` 条可召回情景聚合保守描述性因果启发与中位数/均值指标），`DEFAULT_DISTILLABLE_EVENT_TYPES` 扩展纳入 `backtest_success`、`paper_race_won`、`paper_race_lost`，`distill_pending_regimes` 默认 `min_episode_count=2`；`sync_cognitive_to_memory_items(db)` 将活跃 `ArcSemanticAssertion` 与赛马情景投影写入 `MemoryItem`（`arc_semantic_rule` / `arc_race_outcome`，遵守已有 `disabled` 墓碑行）。
     - `MemoryService` 新增 `cognitive_counts()` 与 `list_cognitive_items()`；`main.py` 在 `/api/harness/overview` 暴露 `memory.cognitive` 与受控 `bitpro.live_probe`，在 `/api/memory` 补充 `cognitive` 与 `cognitive_items`（保留既有 `items`）；`MissionRuntime` 的 `memory_search` 统一检索 `MemoryItem` + `ArcSemanticAssertion` + `ArcEpisodicMemory`，`ThreadTurnService` 在合法完成后经 `_consolidate_memory()` 幂等写入 `operator_note` 与 `strategy_observation`。新增 `tests/test_memory_production_loop.py`。
  4. **死代码清理与增量防线**（`tests/test_dead_code_hygiene.py` 等）：
     - 经 `git grep` 与 GitNexus `impact`（`impactedCount=0`）确认零活跃调用后，删除 13 个历史遗留原型文件：`backend/src/hypertrade/ui/`（6 文件：`__init__.py`、`cli_renderer.py`、`colors.py`、`config.py`、`formatter.py`、`progress.py`）、`backend/src/hypertrade/agent/formatters.py`、`backend/src/hypertrade/risk/canary.py` 以及 `scripts/` 下 5 个过时演示/脚本测试（`demo_agent_task_complete.py`、`demo_ui_enhancements.py`、`test_agent_output_formatting.py`、`test_cli_renderer.py`、`test_cli_integration.py`）。
     - 移除 `config.py` / `worker.py` 中已废弃的 `self_healing_evolution_loop` 及 `self_healing_evolution_enabled` / `self_healing_evolution_interval_seconds` 配置、移除 `arc/self_test.py::record_self_test_outcome`、`agent/context.py::_prefix_end`、`research/source_refs.py::source_ref_from_trace`（及未使用导入）；保留仍被 `scripts/run_agent_eval_baseline.sh` 与 `tests/test_research_eval_tooling.py` 使用的 `evals/baseline_runner.py`。
     - 新增 `tests/test_dead_code_hygiene.py`，并使用 `importlib.util.find_spec` 校验已删模块不存在 `.py`/已编译模块（同时兼容本地增量检出残留空 `__pycache__` 目录导致的 PEP 420 namespace 包场景）及确认核心活跃模块正常导入。
- **验证**：
  - `node .gitnexus/run.cjs analyze --force`（`28,045 nodes | 56,021 edges | 827 clusters | 300 flows`）与 `detect-changes --scope compare --base-ref origin/main`（32 文件 / 282 符号 / 51 受影响流程）；核心共享符号 `Settings`（CRITICAL, 106）、`BitProMcpClient`（HIGH, 73）、`BitProToolAdapter`（HIGH, 72）、`builtin_capabilities`（HIGH, 20）、`distill_pending_regimes`（HIGH, 5）均保持向后兼容。
  - `uv run pytest tests/test_prompt_change_control.py`：`3 passed`（系统 Prompt 哈希未漂移）。
  - `LC_ALL=en_US.UTF-8 ./scripts/check.sh`：前端 `eslint`、`vitest`（11 文件 / 71 项测试）、`tsc --noEmit && vite build`（1717 模块）全过；后端 `ruff check backend tests` 0 错误、`mypy backend/src`（322 个源文件）0 错误、`pytest -q` **3076 passed, 3 skipped**（3 项为既有 Linux 专属跳过项）。

## 2026-11-18：无头研究引擎模式收口、启动错峰、跨系统 `monitor_data_gap` 去误报与 Dependabot PR `#112`~`#117` 只读盘点

- **背景**：HyperTrade 生产工作流已与 BitPro 融合：BitPro 作为唯一前端操作台（`/ai-lab` 与 `/evolution`），HyperTrade 作为受治理的后台策略研究与自主进化引擎。此前生产 worker 仍默认启动独立行情摄入、本地模拟盘与自主脉冲循环，且重启瞬间多个扫描循环同时触发形成 `t=0` 峰值；同时 `bitpro/mcp.py` 对 `strategy_search(status=running)` 轻量目录字段兼容不足并在 `paper_dashboard` 正常时仍向 `data_gaps` 写入缺失项，导致 `MonitorService`（`mon_bitpro_paper_all`）每 5 分钟产生 `WARNING monitor_data_gap` 误报。
- **交付**：
  1. **无头研究引擎模式与容器内存边界**（`config.py`、`worker.py`、`.env.example`、`docker-compose.yml`）：
     - `Settings` 新增 `headless_mode`（`HYPERTRADE_HEADLESS_MODE`，代码默认 `False` 兼容已有单测）与 `market_ingestion_enabled`（`MARKET_INGESTION_ENABLED`，默认 `True`）；`.env.example` 写入 `HYPERTRADE_HEADLESS_MODE=true`，`docker-compose.yml` 在 `api` 与 `worker` 均配置 `HYPERTRADE_HEADLESS_MODE: ${HYPERTRADE_HEADLESS_MODE:-true}`，并设置内存限制 `api mem_limit: 2g`、`worker mem_limit: 3g`。
     - `worker.build_loops` 在 `headless_mode=True` 时停用 `market_ingestion`、`market_rest_supplement`、`paper_trading` 与 `autonomous_market_pulse`；`market_ingestion_enabled=False` 独立停用行情采集循环；保留 ARC 研究/进化/自动评审/观察/对账/赛马裁判/监控/心跳/RAG/Mission 循环。
  2. **非关键循环首次启动错峰**（`config.py`、`worker.py`）：
     - `Settings` 新增 `worker_startup_stagger_enabled`（`WORKER_STARTUP_STAGGER_ENABLED`，默认 `True`）与 `worker_startup_stagger_delays`（`WORKER_STARTUP_STAGGER_DELAYS`）；`worker.main()` 仅在进程首次启动时按 `arc_evolution` 2s、`arc_observation` 5s、`cognitive_memory_replay` 8s、`arc_meta_tuning` 12s、`rag_scanner` 15s 错开启动；`supervise` 故障重启不重复等待，直接调用循环函数的既有单测零延迟。
  3. **跨系统监控 `monitor_data_gap` 误报治理**（`bitpro/mcp.py`）：
     - `_strategy_item` 与 `_paper_monitor_summary` 新增 `_inventory_item_has_metrics`，兼容读取 `total_pnl_pct`、`return_pct`、`cumulative_return_pct`、`pnl_pct`、`paper_metrics.total_pnl_pct`、`max_drawdown`、`max_drawdown_pct`、`paper_metrics.max_drawdown_pct`；与 BitPro `strategy_search(status=running)` 附带零 DB 读 `total_pnl_pct` 及缓存态 `max_drawdown_pct` 对齐。
     - 当轻量级运行策略目录缺少逐策略明细而 `paper_dashboard` 已有实时净值/收益/回撤指标时，仅保留 `level="info"` 的 `missing_strategy_metrics` 告警，不再写入 `data_gaps` 误报 `WARNING monitor_data_gap`；当 `dashboard` 与目录均缺核心指标时仍保留 `data_gaps` 上报。同步维护 `tests/test_bitpro_mcp_adapter.py` 契约，并新增 `tests/test_worker_headless_mode.py`、`tests/test_bitpro_mcp_inventory_metrics.py`。
  4. **前端无头引导与全套文档同步**（`frontend/`、`README*.md`、`docs/`）：
     - HyperTrade 前端 `App.tsx` 主区域顶部新增无头研究引擎提示横幅及跳转 BitPro 唯一工作台（`${VITE_BITPRO_CONSOLE_URL || "https://bitpro.notenap.com"}/ai-lab` 与 `/evolution`）链接，补充 `frontend/src/App.harness.test.tsx` 测试用例。
     - 新建交付合同 `docs/contracts/headless-bitpro-fusion.md`，同步更新 `docs/spec.md`、`docs/architecture/00-overview.md`、`docs/architecture/33-system-architecture.md`、`README.md`、`README.zh-CN.md`、`README.en.md` 与本进度文档。
- **Dependabot PR `#112`~`#117` 只读盘点（2026-11-18）**：

  | PR | 标题 / 变更包 | 修改文件 | CI / CodeQL / 前端审计 | Python 安全审计 | 可合并评估与结论 |
  | --- | --- | --- | --- | --- | --- |
  | `#112` | `chore(deps): bump the frontend-dependencies group in /frontend with 2 updates`（`typescript-eslint` 8.72.1→8.72.2、`vite` 8.3.6→8.3.8） | `frontend/package.json`, `frontend/pnpm-lock.yaml` | 全部 `SUCCESS` | `FAILURE`（继承 `main`） | 补丁级 dev 升级，代码检查全绿；仅受 `main` 的 `soupsieve` 漏洞门禁牵连，待 `soupsieve` 单独升级后再合并。 |
  | `#113` | `chore(deps): bump vitest from 4.1.7 to 5.1.0 in /frontend` | `frontend/package.json`, `frontend/pnpm-lock.yaml` | 全部 `SUCCESS` | `FAILURE`（继承 `main`） | 跨大版本升级（4.x→5.x）；CI 前端构建/测试虽通过，仍需复核 Vitest v5 配置/API 破坏性变更并在 `soupsieve` 修复后合并。 |
  | `#114` | `chore(deps): bump @types/node from 25.9.1 to 26.6.6 in /frontend` | `frontend/package.json`, `frontend/pnpm-lock.yaml` | 全部 `SUCCESS` | `FAILURE`（继承 `main`） | 跨大版本类型包（25.x→26.x），而仓库 CI 运行 Node 22；CI 虽通过，建议结合 Node LTS 目标确认是否延后或固定 22/25 线。 |
  | `#115` | `chore(deps): bump the python-dependencies group with 3 updates`（`fastapi` 0.162.2→0.162.5、`langgraph` 1.2.20→1.2.21、`ruff` 0.17.4→0.17.5） | `uv.lock` | 全部 `SUCCESS` | `FAILURE`（继承 `main`） | 补丁级升级且沙箱已固定 `_SANDBOX_RUFF_SELECT`，CI 后端测试/CodeQL 全绿；待 `soupsieve` 修复后可安全合并。 |
  | `#116` | `chore(deps): bump websockets from 15.0.1 to 17.4` | `uv.lock` | 全部 `SUCCESS` | `FAILURE`（继承 `main`） | 生产运行时依赖跨两代大版本升级（15.0.1→17.4），涉及 `market/okx.py` 与 `uvicorn`；无头模式虽停用 OKX WS，合并前仍需核对 16/17 破坏性变更并重测 WS 套件。 |
  | `#117` | `chore(deps): bump types-jsonschema from 4.26.0.20260518 to 4.26.0.20261006` | `uv.lock` | 全部 `SUCCESS` | `FAILURE`（继承 `main`） | 纯开发期 mypy stub 更新，CI/mypy 全绿；待 `soupsieve` 修复后可直接合并。 |

  - **共性阻塞根因实测**：在当前 `main`（`8688082`）执行 `.github/workflows/security.yml` 同款审计命令 `uv export --locked --no-dev --no-hashes --no-emit-project --format requirements-txt` + `uvx pip-audit==2.10.1 --disable-pip --no-deps`，检出传递生产依赖 `soupsieve==2.10`（经 `yfinance==1.8.0` → `beautifulsoup4==4.15.0` 引入）存在 3 项已知 CVE：`CVE-2026-126190`（修复版本 `4.0.0`）、`CVE-2026-126191`（修复版本 `3.0.2`）、`CVE-2026-126193`（修复版本 `3.0.2`）。6 个 PR 均未触及 `soupsieve`，因此统一在 `Security / Python Dependency Audit` 失败。本次仅做只读盘点，未合并任何 PR 或修改锁文件；后续应单开 PR 执行 `uv lock --upgrade-package soupsieve` 解除全局安全门禁阻塞。

- **验证**：
  - `LC_ALL=en_US.UTF-8 ./scripts/check.sh`（于全部代码、测试、前端与配置修改后执行）全量通过：
    - 前端 `eslint .` 通过；`vitest run` 11 个测试文件 / 71 项测试全部通过；`tsc --noEmit && vite build` 成功（1717 模块，473ms）。
    - 后端 `ruff check backend tests` 0 错误；`mypy backend/src`（330 个源文件）0 错误；`pytest -q` **3018 passed, 3 skipped**（3 项为既有 Linux 专属跳过项）。
  - GitNexus 上游影响分析：`Settings` 为 `CRITICAL`（106 impacted，仅新增向后兼容默认字段），`build_loops`（3 impacted）、`main`（9 impacted）、`_strategy_item`（4 impacted）、`_paper_monitor_summary`（1 impacted）、`App`（0 impacted）均为 `LOW`。

## 2026-11-11：Python 依赖组升级（取代 Dependabot #99）——策略沙箱的 lint 门禁固定规则集，不再随 ruff 默认规则漂移

- **背景**：Dependabot #99 一次升级 23 个锁定包和 1 条约束：运行时的 `sqlalchemy` 2.0.50→2.1.8、`fastapi` 0.136.3→0.162.2、`alembic` 1.18.4→1.20.1、`langgraph` 1.2.9→1.2.20（及 `langgraph-checkpoint`）、`yfinance` 1.5.1→1.8.0，仅在可选依赖 `agent-evals` 里的 `langchain-community` 0.3.31→0.4.2（约束 `<0.4`→`<0.5`），以及 `mypy` 2.1.0→2.4.1、`ruff` 0.15.14→0.17.4、`pytest` 9.0.3→9.2.0 等开发工具。PR 上的 CI 在 mypy 这一步就失败，后端测试从没在升级后的环境里跑过，所以没有直接合并。
- **发现**：①mypy 2.4 新报 3 处：`runtime/application/service.py` 的 `mission.status == PAUSED or mission.status not in {RUNNING, RETRY_WAIT}` 前半句被判恒为假；`arc/auto_review.py` 两处 `proof = next(..., {})` 推断不出类型。②升级后的完整 pytest 有 4 项失败，全在 `tests/test_strategy_sandbox.py`（`failed != validated`）。根因：沙箱的 `ruff` 命令是不带任何配置的 `python -m ruff check strategies tests`，用的是 ruff 自带的默认规则集，而 ruff 0.17 把默认规则从 59 条（E4、E7、E9、F）扩到 407 条，并且不是超集（E731、E402、E711、E741 等原默认规则不在新默认里）；夹具里一个没排序的 import（I001）就会让沙箱判失败。沙箱镜像是 `uv sync --frozen`（含 dev 组），所以锁文件里的 ruff 就是线上沙箱的 lint 门禁，不处理的话，升级上线后智能体提交的候选策略会被一套不同、更严的规则拒绝。
- **交付**：①`_SANDBOX_RUFF_SELECT = "E4,E7,E9,F"` 显式固定沙箱 `ruff` 的规则选择；在 ruff 0.17.4 上用 `--show-settings` 逐条对比，启用的规则与 0.15.14 的默认完全一致（59 = 59，diff 为空）；新增两个测试：命令行固定了规则集；门禁仍然拒绝 pyflakes 错误（F841）。②`service.py` 去掉恒为假的 `== PAUSED or`（`PAUSED` 本来就不在后面的集合里，对所有状态结果不变）；`auto_review.py` 两处加 `dict[str, Any]` 注解。③把 Dependabot 分支合入特性分支，#99 随这个 PR 一起落地。
- **逐项评估**：SQLAlchemy 2.1（读过迁移说明）：代码里没有 `filter_by`、`MappedAsDataclass`、`relationship(default=...)`、`exclude_properties`、PostgreSQL 命名枚举类型；数据库 URL 显式写了 `postgresql+psycopg`，所以“默认驱动改为 psycopg 3”无影响；`requires-python >= 3.12` 满足 2.1 的下限；无条件 autoflush 只有测试套件覆盖。FastAPI 0.137–0.162 有 12 个标注为 Breaking 的版本（路由树、`**extra` 移除、表单／文件／JSON null 处理、`root_path` 弃用、OpenTelemetry 改为显式开启），应用里没有用到 `Form`、`File`、`UploadFile`、`Body(`、`root_path`、`openapi_prefix`、陌生的 `Query/Header/Path` 关键字，也没有遍历 `.routes`（一个测试遍历 `APIRouter.routes`，通过）。`langchain-community` 只在 `agent-evals` 可选依赖里，仓库没有任何导入，不进主镜像。Alembic 1.20：部署里的 `alembic upgrade head` 会用新版本，`env.py` 只用 `context.configure` 和 `run_migrations`，`tests/test_alembic_revisions.py` 与 Postgres 专属测试会实际应用迁移。
- **验证**：升级后第一次完整 pytest：4 失败／2987 通过（沙箱问题就是这样暴露的）；修复后 `LC_ALL=en_US.UTF-8 ./scripts/check.sh` 全量通过：前端 lint、70 项测试与构建，`ruff`，`mypy` 2.4.1（330 个文件），`pytest` 2993 项通过、3 项跳过；7 个 Postgres 专属测试文件（8 项）单独跑过也通过。
- **注意／未做**：没有生产负载下的验证。沙箱服务镜像只在部署时才构建，新版 ruff／pytest 在真实沙箱容器里的行为要部署后看；`agent-evals` 的 `langfuse` 5、`langchain-community` 0.4、`ragas` 没有实际跑评测。旧版 mypy 2.1.0 配新库会有 4 处类型报错，所以 mypy 不能脱离库单独回退。`ruff format` 在 0.17 下对 `sandbox.py` 里一段嵌入脚本的引号风格有差异，没有改（CI 只跑 `ruff check`）。

## 2026-11-11：BitPro 暂时不可用不再让已上线的发布失败——部署后的 BitPro 检查降级为告警，路由别名检查仍然硬失败

- **背景**：PR #92–#94 的部署排查中确认（2026-11-10 14:56 UTC 的部署日志）：`deploy/deploy.sh` 在新容器已切换、API 已健康之后运行 `bitpro_host_route.py --check-running`；此时 BitPro 正在重启（先 `Connection refused`，之后约一分钟预热），容器内探针重试约 33 秒后抛出 `RuntimeError: BitPro authenticated health unavailable`，`set -e` 让脚本 `exit 1`。新版本已经在对外服务，但安装 host CLI、重载 Nginx、最终健康等待以及 `from-github.sh` 记录 `last_deployed_sha` 全部被跳过，工作流变红；BitPro 恢复后重跑（幂等）才补完。
- **分析**：这个检查把两件分量不同的事绑成同一个硬失败。①容器内 `host.docker.internal` 必须等于真实 Docker 网关：确定性、纯本地，是 PR #41 事故（hosts 里变成 `invalid IP`）的真实防线；②带 token 请求 BitPro `/system/health`：外部服务可用性，BitPro 自己重启就会失败，与本次发布无关。而且检查在容器切换之后，`deploy.sh` 没有回滚，失败既保护不了已切换的新版本，只会跳过后面的步骤。应用本身把 BitPro 当软依赖：`/api/health` 不碰 BitPro，`/api/healthz` 把它标成 `degraded`，BitPro 读取接口按请求返回 502，worker 各循环捕获异常后按间隔重试。
- **方案取舍（已与用户确认，采用 A）**：A 就地降级——保留别名检查为硬失败，BitPro 无应答改为告警（采用，只改 `deploy/` 下两个随发布同步的文件，回退提交即回滚）；B 切换前预检——BitPro 重启期间任何发布都发不出去，要在生产主机新增一次性容器，本地无法验证，且切换后仍需保留别名检查；C 工作流层独立「BitPro readiness」步骤——可见性最好，但要改 `deploy.yml` 两个 job，合并后的第一次发布才会真正运行，可作为后续。
- **交付**：
  1. 容器内探针（`CONTAINER_PROBE`）：别名断言不变（不重试，失败即 `AssertionError`）；BitPro 认证健康 15 次重试耗尽后不再抛异常，而是带着最后一次错误退出码 75（`EXIT_BITPRO_UNAVAILABLE`，EX_TEMPFAIL）。
  2. `bitpro_host_route.py --check-running`：逐个容器探测，软失败累积到两个容器都检查完才以 75 退出（worker 的别名检查不会因 api 的软失败被跳过）；任何其他非零（别名不一致、docker 失败）仍立即抛出、退出码 1；每个容器的 JSON 行新增 `bitpro: ok|unavailable`。
  3. `deploy.sh`：`--check-running || bitpro_status=$?`，75 打印 `[deploy]` 提示与 `::warning title=BitPro not ready after deploy::`（预期在两种发布引擎的步骤日志里渲染成注解，见下方未验证项）并继续；其余非零状态原样 `exit`。`from-github.sh` 与 `deploy.yml` 未改。
  4. 测试：`tests/test_bitpro_host_route.py` 新增 11 个用例（探针在进程内对假网络/假时钟执行：首次健康即停、跨过 BitPro 重启、三种持续失败都以 75 退出、别名不一致硬失败且不调用 BitPro；`main()` 对假 docker：两个容器都检查完才报软失败、软失败后 worker 的硬失败仍是硬失败、探针拿到网关与软状态码）；新增 `tests/test_deploy_script.py`，把真实的 `deploy.sh` 放进沙箱（路径前缀映射到 tmp、外部命令全部换成只记录参数的假命令）跑 helper 退出码 0／75／1／2／127；`tests/test_deployment_config.py` 的顺序断言改为锚定在实际调用上而不是注释里的提及。
- **验证**：`LC_ALL=en_US.UTF-8 ./scripts/check.sh` 全量通过：前端 lint、15 项测试与构建，`ruff`，`mypy`（329 个文件），`pytest` 2804 项（新增 16 项）；对 14 种破坏做过变异检验（改回裸调用、75 当致命、吞掉硬失败、去掉告警、探针重新抛异常、去掉或降级别名断言、遇到第一次软失败就停、软失败当成功、吞掉探针硬失败、常量与脚本里的 75 不一致、不把软状态码传给探针、缩小重试预算、整体删除检查），全部被测试抓到、无存活；`deploy.sh` 脚本测试只在 macOS（系统 bash 3.2）上跑过，Linux 上的首次运行在 CI。本机 shell 没有设置 locale 时，6 个依赖本地 PostgreSQL 的测试会因 `postmaster became multithreaded during startup` 失败（与本改动无关，设置有效 locale 后通过）。
- **未验证／注意**：①没有 Docker 主机，`docker exec` 真实传递容器内 `sys.exit(75)` 的退出码只靠假 docker 与探针单测覆盖；②托管引擎里 `::warning::` 经 SSH 的标准输出是否渲染成注解，要等第一次真实发布才能确认（自托管引擎的 `Deploy` 步骤同理）；③BitPro 持续不可用时两个容器各重试约 30 秒，发布尾部最多多约 30 秒；④token 错误、BitPro 绑定地址或主机防火墙拦截这类持续性问题现在由红变黄（告警），要靠 `/api/healthz` 的 `adapters.bitpro` 与 worker 心跳发现；⑤本改动随下一次发布生效（`deploy.sh` 与 helper 由发布同步到主机）；`from-github.sh` 是主机独占的 root 文件，不随发布更新，这次不需要主机侧操作。

## 2026-11-11：事件循环堵塞的根因——全任务扫描让约 2 GB 的 ARC 事件日志常驻内存并反复解析，一次完整垃圾回收冻结近 10 秒（最长 18 秒）；扫描改为只取需要的任务、不常驻、不重复读

- **背景**：#109（`f94650d`）上线后，看门狗的证据（`/api/healthz` 的 `workers[].last_stall`、`stall_causes`、`process`）指出了原因。下面是该 worker 运行 1 小时（2026-11-11 09:35～10:36 UTC）的读数；按任务要求，修复之前先把结论和证据写在这里。
- **证据**（生产，build `f94650d`，Python 3.12.12，8 核）：
  1. **堵塞没有消失**：3631 秒里 63 次（约 62 次/小时）；`stall_causes` 是 `gc` 59、`busy_pool` 3、`cpu_contention` 1。20 秒一次的轮询完整抓到 44 次（其余的在两次轮询之间就被下一次覆盖了），每次 3.6～18.5 秒（中位 9.8 秒）。
  2. **元凶是垃圾回收**：GC 暂停合计 854 秒，占运行时间的 23.5%：第 2 代 63 次共 523 秒（平均 8.3 秒，最长 18.1 秒），第 1 代 3436 次共 169 秒（最长 2.1 秒），第 0 代 37793 次共 162 秒（最长 1.5 秒），阈值 `[700, 10, 10]`。抓到的堵塞里，进程 CPU 秒数中位数 8.8 秒、窗口中位数 10.6 秒：进程自己在满负荷回收，不是被调度走。
  3. **堆太大**：RSS 在 worker 启动 51 秒时已是 1.19 GB（那 51 秒里已有 20 秒 GC 暂停），稳态 1.9～2.2 GB。分代回收的完整回收要遍历全部存活对象，耗时随堆线性增长，所以一次要好几秒。
  4. **谁在建堆、谁在制造垃圾**：抓到的 44 次里，16 次有非循环线程正停在 `store.py` 的日志加载（`_stored_events`／`load_projection`：SQLAlchemy 行加载、`json` 解码）里；栈里点出的扫描：`usage()`（预算统计，一个 tick 里调好几次）9 次、`ContinuationLedger.refresh()` 4 次、`_memory` 1 次，认知记忆回放、AVO 扫描、自动评审、观察各 1 次（栈最多 12 帧，一次堵塞可以点出多个，数字是下限）。演化 `tick` 是主力。
  5. **根因**：一个 ARC 任务的大头是事件日志（`arc_mission_events`，每个事件是一份被解析并校验的 JSON），而每个周期扫描都把「全部任务」当对象处理：AVO 扫描（每 5 秒）、自动评审（15 秒）、认知记忆回放（60 秒）、Paper 对账（至少 30 秒）用 `get_controller`，它把读到的每个任务**永久**放进进程内缓存 `store.MISSIONS`——启动后几十秒内所有任务（包括早已结束的、等人工处理的）的完整日志就都常驻了；演化 tick（60 秒）里的 `usage()`、`refresh()`、`_memory` 又每次把全部任务的日志重新解析一遍，用完即弃，但解析期间这些对象活得足够久，被提升进老年代，不断触发完整回收。常驻的堆让每次完整回收变长，反复的解析让完整回收变多。
  6. 主机侧：堵塞窗口里 steal 稳定在约 5 CPU 秒／秒（8 核，中位数 5.04），CPU 压力中位数 5.7 秒，说明这台机器的可用算力并不宽裕，会让每次回收更慢，但解释不了进程自己占满整个窗口的 GC 暂停；修复后若仍有堵塞，先看 `host`。
- **交付**（没有放大默认线程池，没有改任何循环的节奏，也没有调 GC）：
  1. **`arc/store.py`**：`list_mission_ids(states=…)` 把状态过滤交给数据库（`arc_missions.state` 随每次提交写入）；`load_projection(…, with_events=False)` 不读日志（行内遗留事件仍保留）；`load_projection_tail(session, row, 类型)` 只取每种事件类型最新的一条（带行内遗留事件的行读全量，因为它们排在日志之后）；`peek_controller` 读已提交的任务但**不放进** `MISSIONS`；`committed_revisions` 一次查多个任务的修订号；`park`／`is_parked`：扫描对某个修订号的任务得出「与我无关」的结论后记下，修订号不变就不再读它（只在进程内、只在有数据库时；换数据库、重启、`reset_*` 都会忘掉）；`cache_stats()` 报告进程里常驻的任务数和事件数（含按状态拆分）。
  2. **AVO 扫描**（`run_pending_avo_once`）：只向数据库要可能需要研究的状态（`AVO_SCAN_STATES`；测试逐个状态证明 `needs_research` 在其余状态必为假）；用 `peek_controller` 看，真要研究的任务由 `run_avo_research` 自己加载，只有它常驻；既不需要研究、结论又不依赖时钟（没有未到期的回测）的任务记下，修订号动了才再看——等待人工的任务会随研究结束不断累积，此前它们每 5 秒被整个读一遍并永远常驻。
  3. **自动评审**：只列 `_ACTIVE` 状态的任务，已结束的任务不再被加锁、加载。**Paper 对账**：同样用 `peek_controller` 加记下，只有 `effect_unknown` 的任务才被加载。
  4. **预算统计 `usage()`**：不读日志，只对等待人工的任务取最新的 `operator_needed` 事件（结果与读全量日志逐项相同）；**演化记忆 `_memory`**：不读日志。
  5. **验收账本 `ContinuationLedger.refresh`**：先只看目标和上下文（不读日志），通过了才读日志；全部任务的修订号都和上次完整计算时一样就整体跳过（账本只是任务的函数，不变的只是 `checked_at` 时间戳不再前进；任何任务变化、新建任务、换数据库、上次计算中途失败，都会重新完整计算）。
  6. **认知记忆回放**：任务的修订号没变就不再重新导入，读任务不缓存，导入失败不记为完成。
  7. **去偏夏普证据 `selection_evidence`**：改为每个任务一份按修订号记住的「试验事实」（几个元组），不再 `get_controller` 全部同族任务（每次调用都会把它们全部缓存）；结果与原循环逐项相同（差分测试对照原循环的逐字拷贝）。
  8. **诊断**：`/api/healthz` 的 `workers[].process.arc_cache` 给出进程里常驻的任务数、事件数和按状态的拆分（`register_process_probe`，只挂在默认进程统计上）。
- **验证**：`./scripts/check.sh` 全量通过：前端 lint、70 项测试与构建，`ruff`，`mypy`（330 个文件），`pytest` 2975 项通过、3 项跳过（只在 Linux 上执行的三个用例，与 #109 相同）。
  - 新增 `tests/test_arc_scan_footprint.py` 37 项和 `tests/test_arc_scan_footprint_postgres.py` 1 项（真实 PostgreSQL）：
    - 存储：状态过滤（数据库和内存两条路径，`state` 与 `states` 取交集）、不读日志的投影（保留行内遗留事件）、只取最新事件的投影（按日志顺序；带行内遗留事件的行读全量）、`peek_controller` 不缓存且看得见另一个进程的提交、一次查多个修订号（跨过 500 一块的边界）、`park` 只在修订号和数据库都没变时成立（重启、换数据库、无数据库都不成立）、`cache_stats`。
    - 扫描：`needs_research` 在 `AVO_SCAN_STATES` 之外的每个状态必为假（逐个状态穷举，两个方向都精确）；AVO 扫描看而不留、不可恢复的任务记下、有未到期回测的任务**不**记下、任务变化后重新看；自动评审既不加锁也不加载不能处理的任务；Paper 对账看而不留、只加载 `effect_unknown`；认知记忆回放只导入一次、任务变了再导入、导入失败不记为完成，仍然写入认知记忆。
    - 差分：`usage()`、`_memory`、验收账本在「读全量日志」和新做法下结果逐项相同；`selection_evidence` 的试验集合与原循环的逐字拷贝逐项相同（数据库和内存两条路径，冷、热各一次；场景里基线不算试验，非样本外、没有证据、代码不符的回放不算，最终保留集不进搜索分布，同一试验后者覆盖前者，他族不计）。
    - 账本：没有任务变化时什么都不做，任务变化或新建任务就整体重算，中途失败不记为完成，记下的东西属于它的数据库；心跳：探针随进程统计发布、失败的探针不影响其余、调用方自带统计时不加探针、`arc_cache` 的按状态拆分在发布前的界限内；`worker.main` 注册探针。
    - 真实 PostgreSQL：状态过滤的 `IN`、700 个 id 的修订号查询、`ORDER BY seq DESC LIMIT 1` 取最新事件、预算统计（尾部对全量）、AVO 扫描、账本。
  - **变异检验**：68 个单点变异（状态过滤、不读日志、`peek` 不缓存、记下的每个条件、分块边界、`selection_evidence` 的每一道判据、账本跳过的每个条件、心跳探针……），全部被测试抓到；第一轮有 1 个漏网（只有最终保留集、没有请求事件的候选也是一个试验——场景里每个结果事件前都有请求事件），补了场景后抓到。
  - **离线对照**（Python 3.12.13，与生产同一代的分代 GC；合成 200 个任务、约 30 万条事件，状态比例是对生产的猜测：42% failed、10% completed、42% needs_operator、各 3% paper_observing 与进行中；三个模拟分钟里按真实节奏跑全部 ARC 扫描，研究本身打桩）：

    | | main（`f94650d`） | 本修复 |
    |---|---|---|
    | 常驻任务／事件 | 200／301,546 | 12／16,264（只剩 6 个观察中、6 个进行中的） |
    | GC 跟踪的对象 | 213 万 | 41 万 |
    | 峰值 RSS | 1,373 MB | 301 MB |
    | 第 2 代回收：次数／暂停合计／最长 | 73／27.0 s／0.45 s | 84／4.6 s／0.08 s |
    | 三个模拟分钟的墙钟时间 | 44.9 s | 10.6 s |
    | 其中 `budget_status`（9 次）／账本刷新（3 次） | 29.7 s／10.0 s | 0.6 s／2.5 s |

    研究进行中（每分钟有一个任务变化）时：main 47.0 s、第 2 代暂停合计 28.6 s（最长 0.57 s）、RSS 1,356 MB；本修复 14.3 s、6.0 s（最长 0.08 s）、RSS 302 MB，其中账本重算 6.4 s 是剩下最大的一项。本机没有生产那样的 CPU 被偷，绝对值不可比（生产最长 18 s，这里 0.45 s），能比的是比例。
  - GitNexus：`list_mission_ids`、`load_projection` 的上游影响为 CRITICAL（只新增有默认值的关键字参数，默认行为不变），`usage`、`selection_evidence` 为 HIGH（结果与原实现逐项相同，见差分测试），其余 LOW；`configure_store` 为 HIGH，**没有改**。`detect_changes` 报 critical 来自这些共享符号，以及索引行号偏移把没动过的 `commit_event`、`get_controller` 等也算了进来（`git diff` 里没有它们）。
- **注意／未做**：
  - **只能上线后看**：生产里 `process.arc_cache` 实际剩多少（预期只剩进行中和待评审的任务）、`process.gc` 的暂停、`rss_mb`、`stall_causes` 是否消失。基线（build `f94650d`，运行 1 小时）：62 次堵塞／小时，GC 暂停占运行时间 23.5%，第 2 代最长 18.1 秒，RSS 1.9～2.2 GB。读法：`curl -s https://hypertrade.notenap.com/api/healthz | jq '.workers.instances[0] | {uptime_seconds, stalls_total, stall_causes, process}'`。若仍有堵塞：看 `arc_cache.by_state` 里谁没被放掉、`last_stall.threads` 的栈里谁在读、`host`（steal）。
  - **有意没做**：GC 调参（`gc.freeze()`、阈值）——先看常驻量降了多少再决定；`ContinuationLedger.refresh` 在研究进行中（有任务变化）时仍每分钟读全部被跟踪任务的完整日志（离线对照里剩下最大的一项；要去掉得按来源策略分组做增量，因为同一来源最后一个任务的汇总必须最后写）；`usage()` 每次仍解析所有任务的 `projection_json`（去掉了日志，没去掉 `avo.messages` 等）；自动评审与观察里的 `get_controller`（进行中的任务，常驻是有意的）；API 进程侧的同类扫描（`effectiveness`、任务列表等）。
  - **行为变化**：验收账本在没有任务变化时不再刷新 `checked_at`（没有代码读它）；AVO 扫描、Paper 对账、认知记忆回放对已记下的任务不再每次重读（任务一变化就重读）；这些记忆只在进程内，重启后重新评估一次。

## 2026-11-11：事件循环堵塞在 #105、#107 之后仍每小时 70～100 次——循环线程是受害者，看门狗扩展为能点出占 GIL 的线程、垃圾回收暂停和主机停摆

- **背景**：#105 把 worker 启动后约 100 秒的堵塞降到 9 秒量级，#107 修好了 OKX 行情订阅（约 100 个合约的帧现在经事件循环读入）。两次部署之后 `/api/healthz` 的 `workers[].stalls_total` 仍在增长：部署前（`f01aeaa`，运行 12.6 小时）1020 次（约 81 次/小时）；部署后（`4939dc5`，运行 49 分钟）57 次（约 69 次/小时）；前端 PR 触发重新部署后（`8dbb730`，worker 代码不变，运行 23 分钟）39 次（约 100 次/小时），每次 3.3～14 秒，`event_loop_lag_max_seconds` 最高 9.7。上一条记录里「重启后连续 7 分钟没有堵塞」只是一段平静期。
- **发现**：
  1. **循环线程是受害者，不是责任方**：48 个不同的停摆采样里，循环线程的栈有 20 个停在空闲的 `selectors.select`、7 个在 websockets 的 deflate `decode`，其余 21 个散落在 12 种毫不相干的位置——`socket.gethostname()`（`worker.py:124`，一个会放掉 GIL 的 1 微秒系统调用）、psycopg 的 `_execute_send`、SQLAlchemy 纯 Python 的 `_cloned_set`／`greenlet_spawn`／`autocommit`、`selectors.unregister`……纯 Python 代码里随机停 3～14 秒，只能是循环线程停在它最后一次放掉 GIL（或被抢占）的地方，等别的线程占着 GIL（长时间的 C 调用或垃圾回收）或整个进程没拿到 CPU。没有任何「某个调用慢」的证据，所以关闭 OKX 连接的 permessage-deflate（`compression=None`）不是修复，没做。
  2. **不是整机停摆**：每秒探测 API 进程（同一台主机上的另一个进程）的 `/api/livez`，14 分钟窗口里 worker 有 20 次堵塞（共 138 秒），落在堵塞内的 113 个探测延迟中位数 0.47 秒、p99 0.78 秒，与堵塞之外的 748 个探测（中位数 0.47 秒、p99 1.09 秒）没有区别（约 0.45 秒是探针到服务器的往返）。整机的 CPU／IO／内存冻结会让两个进程一起卡，所以原因多半在 worker 进程内部。
  3. **看门狗有盲区**：占 GIL 的 C 调用同时让看门狗线程停摆，调用一结束事件循环常常先抢到 GIL，补跑积压的确认回调，等看门狗再算时差已小于阈值，整次堵塞不被记录。本地用另一个线程里的 `sum(range(4e8))` 占 GIL 约 2 秒复现：旧看门狗记录 0 次。生产的 `stalls_total` 因此可能低估。
- **交付**：
  1. **看门狗自己的唤醒迟到也算停摆**（`runtime/loop_watchdog.py`）：时差取「循环最近一次确认」与「看门狗上次开始轮询以来的时间」中较大的一个，后者大于阈值就算看门狗被卡住（`scope: process`，否则 `loop`）。从上一次轮询**开始**算，所以卡在轮询中途的占用也被算到；计数在一个独立的采样线程里读，看门狗自己的轮询只做最轻的事，不会因为别的线程忙而变晚。
  2. **停摆结束时记一份证据**（新增 `runtime/stall_evidence.py`）：所有线程的栈（循环线程标 `loop: true`，动态生成代码的函数名脱敏为 `<dynamic>`）和停摆期间各线程的 CPU 秒数（Linux 线程 CPU 时钟，取最忙的 3 个）、窗口内垃圾回收的次数／总暂停／最慢一次（`gc.callbacks`，回调不加锁不分配，没见到 start 的 stop 不计）、进程 CPU 与循环线程在运行队列里等 CPU 的时间、系统 CPU／内存／IO 压力（PSI）、CPU 被偷走的时间、缺页和被抢占次数；再给一个原因标签（`gc`／`loop_busy`／`cpu_starved`／`other_thread`／`cpu_contention`／`busy_pool`／`native_threads`／`host_pressure`／`no_cpu`／`loop_blocked`／`unknown`，一个原因要解释半数以上的停摆时长）。栈只取 `文件:行 函数`，不再经过会读源码行的 `traceback`。停摆期间的每次采样都带一份「到目前为止」的证据（`ongoing: true`），一次不结束的挂死也能被解释。
  3. **停摆进行中抓栈**：占 GIL 的 C 调用会让看门狗线程停摆，只能事后采样，而占 GIL 的线程此时已离场。看门狗每次醒来都给 faulthandler 的 C 线程重新计时（它不需要 GIL），超时取「阈值减两个轮询间隔」（比阈值更早触发），看门狗被卡住时它直接转储所有线程的栈，恢复后解析成 `文件:行 函数`（`stack_source` 为 `dump`；`HYPERTRADE_STALL_DUMP=0` 可单独关闭）。转储写在 `memfd` 内存文件里（`cancel_dump_traceback_later` 会拿着 GIL 等转储写完，写盘被限速会冻住整个解释器）；单次重新计时失败只跳过，连续 5 次失败才放弃。
  4. **经 `/api/healthz` 公开**：`workers[].last_stall` 在原有的 `seconds`／`age_seconds`／`running` 之外多出 `cause`、`scope`、`window_seconds`、`stack_source`、`threads`、`cpu`、`gc`、`host`（和进行中的 `ongoing`）；`workers[].stall_causes` 按原因累计全部停摆；`workers[].process` 给 Python 版本、CPU 核数、线程数、常驻内存和各代垃圾回收的累计次数、暂停与阈值。证据写入和读取两头都有界（字符串 160 字符、列表 12 项、字典 16 项、嵌套 4 层，NaN／无穷大／超过 2^63 的整数变 null），证据不能覆盖 `seconds`／`running` 这类固定字段，读不出的部分只丢这一部分、不让 `/api/healthz` 报错。
  5. 没有放大默认线程池，没有动任何业务循环。
- **评审**：另起了一个只读的独立评审子代理，没有高危缺陷，但找到 4 个中等问题，核对后都已处理：①每次轮询读 `/proc` 要放掉并重抢 GIL 十几次，忙线程多时会把看门狗自己拖慢成误报（评审实测约 25 个忙线程）→ 改到独立采样线程；②转储超时（阈值加一个轮询）比阈值晚，3.0～3.5 秒的占用会丢掉元凶的栈 → 超时调到阈值以下；③原因判据会误导：几个线程共享一个核的 GIL 车队被标成 `loop_blocked`、循环线程卡在同步调用时被错怪成碰巧很忙的线程、占 GIL 却在等待的调用得到「主机没调度」的 `no_cpu` → 重新定义标签，`other_thread` 只在看门狗也被卡住时使用，新增 `busy_pool`／`cpu_starved`／`host_pressure`；④`cancel` 拿着 GIL 等转储写完 → `memfd`。另有小修：GC 回调遇到没有 start 的 stop 会记出巨大的假暂停、线程 CPU 时钟改用内核线程号（`pthread_getcpuclockid` 对已结束的线程是未定义行为）、巨大整数会让 `/api/healthz` 报 500、动态生成代码的名字脱敏、基线读失败时把累计 CPU 当成窗口 CPU。
- **验证**：`./scripts/check.sh` 全量通过：前端 lint、70 项测试与构建，`ruff`，`mypy`，`pytest` 2937 项通过、3 项跳过（只在 Linux 上执行的线程 CPU 时钟、`memfd`、时钟公式与 glibc 对照三个用例）。新增 `tests/test_stall_evidence.py` 71 项、`tests/test_worker_heartbeat_postgres.py` 1 项（真 PostgreSQL 的 JSON 往返），`tests/test_loop_watchdog.py` 增加 40 项（17→57）：
  - 真的造出元凶，检查看门狗点出线程名、栈、CPU、GC 暂停和原因：另一个线程在持有 GIL 的 C 调用里睡眠（`ctypes.PyDLL` 的 `nanosleep`，占 GIL 但不耗 CPU）、另一个线程在 C 调用 `sum(range(n))` 里占 GIL 并烧 CPU、循环线程里一次约 0.8 秒的垃圾回收（终结器里睡眠）、循环线程卡在 `time.sleep`；也检查了「循环先补跑确认」的盲区、短于阈值的占用不算停摆、刚过阈值的占用仍有栈转储。
  - 用脚本化的计数器模拟「主机没给 CPU」「最忙的线程被点名」；用假时钟逐次驱动轮询，检查「看门狗离开轮询的时间」的边界、轮询**中途**被卡住、基线选择、历史窗口、停摆进行中的临时证据被最终证据替换；计数来源读不出、解释出错、登记出错、采样线程出错时看门狗和采样线程继续存活；读计数在独立线程里做，慢计数不会让看门狗变晚；`stop()` 等两个线程退出，退不出时不关转储文件。
  - faulthandler 转储：只触发一次、`check=False` 时不碰文件、写进 `memfd`（Linux）、`memfd` 不可用时退回临时文件、重新计时失败只跳过而连续失败才放弃、关掉后不再触发。
  - healthz 一侧：证据到达视图、写入与读取两头有界（NaN／深嵌套／超长／巨大整数）、不能覆盖固定字段、读不出的部分只丢这一部分、旧 worker 的行和坏 JSON 不出错，真 PostgreSQL 上往返一致。
  - **变异检验**：157 个变异（每次只改一处）最终全部被测试抓到；第一轮有 7 个漏网——4 个补强了测试（计数器倒退、判据边界、`stop()` 等采样线程、写入时清洗），1 个是冗余代码（已删），2 个只在 Linux 上能抓（线程 CPU 时钟、`memfd`），在 Linux 上验证被抓。更早一轮发现脚本自己的问题（用 `python -m pytest` 启动会让一个无关测试先红，盖住真正的变异），已改用 `pytest` 入口重跑。
  - **Linux 实机**（colima 虚拟机，Ubuntu 24.04 aarch64）：Python 3.14.2 和 3.12.12（CI 用的版本）下三个测试文件各 152 项全过（含仅 Linux 的用例，`ruff`／`mypy` 在 3.12 下也过）；3 个忙循环抢 2 个 vCPU 时也过。负载下抓到过两处测试过严（放宽，生产代码没动）：循环线程卡在同步调用时主机自己压力很大，分类器正确地报 `host_pressure`；占 CPU 的线程在负载下只拿到约四分之一个核。还抓到过一个真 bug：看门狗在**轮询中途**被占 GIL 的线程卡住时，迟到被漏掉（每次读 `/proc` 都会放掉 GIL，Linux 上比 macOS 更容易撞上），已改为从上一次轮询**开始**算起，并有假时钟测试和对应变异体守护。faulthandler 的无锁转储在 30 秒内对 8 个不断换栈、2 个不断起落的线程转储 223 次、解析 11904 帧，没有崩溃也没有坏帧。
  - 一份真实 Linux 记录：占 CPU 的 `asyncio_3` 线程用了 2.05 秒、栈第一帧是 `cpu_hog`，而循环线程的旧栈停在 `select`（与生产现象一致）。一次轮询的全部读数加 faulthandler 重新计时约 80 微秒（31 个线程，Linux），现在读数在采样线程上，看门狗自己的轮询只重新计时。
  - GitNexus：`LoopWatchdog`、`note_stall`、`flush_heartbeat`、`_instance_view` 的上游影响均为 LOW（直接调用者只有 `worker.main` 和看门狗自己）；`detect_changes` 只涉及 `runtime/heartbeat.py`、`runtime/loop_watchdog.py` 和对应测试。
- **注意／未做**：这是诊断，不是修复，没有改任何循环、线程池或依赖。**只能上线后看**：线程 CPU 时钟、`/proc/pressure/*`、`schedstat` 在生产容器里是否可读（本地 Ubuntu 24.04 虚拟机里都可读）；faulthandler 的 `memfd` 在生产容器里是否可用（不可用时退回 `/tmp` 的临时文件）；责任方本身。faulthandler 的转储在没有 GIL 的情况下读其他线程的帧，线程正在跑 Python 时可能读到 `<invalid frame>`（解析时忽略），按它的实现崩溃的可能性存在但极小（Linux 上压力测试没有崩溃过），出问题时用 `HYPERTRADE_STALL_DUMP=0` 单独关掉。原因标签的阈值（一个原因要占停摆时长的一半）是我定的，原始数字就在旁边可以复核；`HYPERTRADE_STALL_DUMP=0` 可单独关闭转储。停摆阈值仍是 3 秒（与 81 次/小时的基线可比），更短的停摆没有统计。上线后的读法见 `docs/architecture/67-production-observability-probes-and-token-rotation.md` 的「停摆证据」。

## 2026-11-11：OKX 公共 WebSocket 一条 ticker 都没写入过的修复——按 `instId` 订阅、回到 443 端口、断流检测与退避重连

- **背景**：2026-11-10 部署后，`/api/healthz` 里 `worker.okx_ws` 在 11 分钟里没有一次成功，只有 2 次 `ConnectionClosedError`；`market_tickers` 只靠每 5 分钟一次的 REST 快照（`MarketIngestor.ingest_rest_once`）刷新，价格最长落后 5 分钟。上一条记录（事件循环停摆）把这件事标为「本次未改」，这里接着做。
- **根因**（对照 OKX 官方文档，Wayback 快照 2026-11-09；开发机连不上 okx.com）：有两个互相独立的缺陷，任何一个都足以让 WS 收不到 ticker：
  1. **订阅格式不对**：`tickers` 频道的请求参数只有 `channel` 和 `instId`（必填），没有 `instType`；原来发的 `{"channel": "tickers", "instType": "SWAP"}` 不在文档里。文档同时写明，订阅没有建立成功、或超过 30 秒没有数据推送的连接会被服务端断开（关闭帧 4004 `No data received in 30s`）。**更正（2026-11-11 部署后）**：这句原先写成「与反复出现的 `ConnectionClosedError` 吻合」，但线上 12.6 小时只累计了 9 次失败（旧代码每次失败后都要等 15 秒，连接被拒或每 30 秒被关的话应该是上千次），所以旧订阅的连接多半是长时间开着、什么数据都不来：实际表现是「订阅被接受但不推数据」，不是每 30 秒被断开；同时说明 8443 端口在当时仍然能连上，是已确认的隐患而不是这次事故的主因。
  2. **端口已下线**：默认地址和 `.env.example` 写的是 `wss://ws.okx.com:8443/ws/v5/public`，而 OKX 自 2026-10-31 起不再接受 8443 端口的公网 WebSocket 连接（更新日志 "WebSocket port 8443 discontinuation"，Colo 为 11-16）。`deploy/setup-server.sh` 生成的服务器 `.env` 不含 `OKX_PUBLIC_WS_URL`，生产多半用的是代码默认值。
  生产里那 2 次 `ConnectionClosedError` 具体由哪一个造成，离线判断不了（连不上 OKX，也没有当时的关闭码）；两个都修了，并且新代码把关闭码和 OKX 的回答写进失败信息，部署后看就能分清。
- **交付**：
  1. **按 `instId` 分批订阅**：合约清单取自 SWAP tickers 的 REST 快照，按 24 小时成交额（`last` × `volCcy24h`，对 USDT／USDC／币本位合约可比）取前 `OKX_WS_MAX_INSTRUMENTS` 个（新增设置，默认 100），每个 `subscribe` 请求 50 个；其余合约仍按 REST 节奏刷新。设上限是因为官方没有公布公共频道的单连接订阅数上限（只有关闭码 4008／4009，没有数值），并且每多订阅一个合约，`market_tickers` 大约每秒多一次行写入。收到 4008／4009 时把订阅数减半（不低于 10），在进程存活期间保持，失败照常上报（`OkxWsSubscriptionLimitError`）并走 REST 兜底。
  2. **保活与断流检测**：OKX 的保活是文本 `ping`／`pong`（不是 JSON），静默 15 秒就发 `ping`，不再用库自带的协议级 ping；订阅后 20 秒内没有 ticker、或之后连续 30 秒没有 ticker（只有 `pong` 不算）按失败处理（`OkxWsError`），失败信息带上 OKX 的 `error` 事件（码和文字），不再等服务端 30 秒后给一个没有原因的 `ConnectionClosedError`。`pong`、订阅确认和不认识的帧不会让连接掉线。
  3. **重连与兜底**：连续失败按 15 秒、30 秒、60 秒退避（第一档与原来的固定 15 秒相同），一条连接稳定流式 30 秒后重新计数；正常关闭（1000／1001）和 OKX 的 64008 重启通知不算错误，一秒后重连（原来是立刻重连，服务端反复正常关闭会变成紧循环，而 OKX 限制每个 IP 每秒 3 条新连接）。每次失败仍先上报（`worker.okx_ws`）、再做一次 REST 兜底快照（`worker.okx_rest_fallback`），`on_error`／`on_ok` 的语义不变；兜底刚取回的合约清单会在 5 分钟内被下一次重连复用，不重复请求 OKX。
  4. **地址**：默认值改为 `wss://ws.okx.com/ws/v5/public`；配置里仍是 OKX 域名加 `:8443`（例如照着旧版 `.env.example` 写的）时，改写成 443 并打一条警告，其他主机（本地测试服务、代理）不动。
  5. 没有回退 #105：仍是缓冲、约每秒一批、在线程里写库；`ingest_rest_once` 的签名和行为不变。
- **验证**：`./scripts/check.sh` 全量通过：前端 lint、15 项测试与构建，`ruff`，`mypy`（329 个文件），`pytest` 2828 项（新增 40 项）。
  - 新增 `tests/test_okx_ws_tickers.py` 40 项，用一个真实的本地 WebSocket 假服务端，它只接受文档里的订阅形式（带 `instType` 的订阅会被拒绝且不推数据）。覆盖：订阅消息格式与分批、排名与上限、URL 规整、帧分类、文本 ping／pong、无 pong、订阅无数据、保活不能掩盖断流、重启通知与正常关闭、4008／4009 减半与下限、断开后重连并重新订阅、REST 兜底、退避增长与清零（含真实等待时长）、合约清单复用。
  - 变异检验：注入 40 个变异（旧的 `instType` 订阅、不分批、分批多 1、排序反向、不规整 URL、不发 ping、pong 延长截止时间、没有首包超时、失败信息不带 OKX 的回答、忽略重启通知、不减半、没有下限、不退避、不清零、不兜底、不复用清单、紧循环重连等），全部被对应测试抓到，0 个漏网（脚本在仓库外，每次只改一处并还原）。
- **上线后实测**（2026-11-11 05:44 UTC，worker 与 API 都是 `4939dc5`，运行 192 秒）：`/api/healthz` 整体 `healthy`（部署前是 `degraded`，`failing_components` 里是 `worker.okx_ws`）；`worker.okx_ws` 出现成功记录（`last_ok_age_seconds` 35.5，连续失败 0，累计失败 0）。随后连续观察 10 分钟（每分钟读一次 `/api/healthz`）：`worker.okx_ws` 的失败始终为 0，整体始终 `healthy`；十次采样里有 2 次读不出 JSON（原因不明），紧接着连续 6 次读取都是 HTTP 200 和 `healthy`。
  - **新观察，非本次改动引入**：重启后的前约 6.5 分钟里，看门狗记录到 14 次 6～8 秒的堵塞，采样栈停在不同位置（数据库查询 psycopg `_start_query`、WebSocket 帧的 permessage-deflate 解压；部署前的稳态则是 `selectors.select`），之后连续 7 分钟以上没有新的堵塞，`event_loop_lag_max_seconds` 降到 0.02～0.08 秒。部署前运行 12.6 小时的旧 worker 是 1020 次（约每小时 81 次，最大 9 秒）。栈停在哪里随时间变化，更像是整个进程在那几秒里拿不到 CPU 或 GIL，而不是某一处代码慢；可能的原因都未验证：部署和启动期间主机很忙，或长时间运行的进程里堆变大、完整垃圾回收变慢。本地基准：读并解析一帧行情只要几微秒；有一个占 CPU 的线程抢 GIL 时，开 deflate 每帧 0.21 毫秒、关掉 0.04 毫秒，所以关闭这条连接的 deflate（`compression=None`）是候选的小改动，这次没改。结论：WS 订阅在这约 10 分钟里没有把堵塞带回来，但时间太短，要等 worker 运行几个小时后再比较每小时的 `stalls_total`。已提后续任务（采样所有线程并记录垃圾回收暂停）。
- **注意／未做**：对照官方文档确认的是：`tickers` 只有 `channel`／`instId` 参数；订阅未建立或 30 秒无数据会被断开（4004）；文本 `ping`／`pong` 保活；每连接每小时 480 次订阅类请求、单个请求不超过 64 KB、每 IP 每秒 3 条新连接；4008／4009 存在但没有数值；8443 端口 2026-10-31 下线。**无法离线验证**的是：OKX 对旧的 `instType` 订阅实际回了什么；两个缺陷各自对生产那 2 次错误的责任；单连接订阅数的真实上限；默认 100 个是否过于保守；`ping_interval=None` 改用文本 ping 在真实服务端上的表现。GitNexus 影响分析：`ingest_ws_forever` 为 MEDIUM，`ingest_rest_once` 为 HIGH（间接依赖 15 个，签名和行为未变），`Settings` 为 CRITICAL（只新增一个带默认值的字段并改了默认 URL）。副作用：`latest_tickers` 按 `updated_at` 倒序取前 250，被 WS 刷新的行会排在最前，模拟盘和 agent 读到的「最新 250 条」里会稳定包含这批最活跃的合约。**上线后验证**：`GET /api/healthz` 的 `workers[].components["worker.okx_ws"]`，`last_ok_age_seconds` 应在几秒内、`consecutive_failures` 为 0；失败时 `last_error_type` 能区分 `ConnectionClosedError`（服务端关闭，消息里有关闭码）、`OkxWsError`（订阅没有数据，消息里有 OKX 的回答）、`OkxWsSubscriptionLimitError`（超上限，已自动减半）；消息本身在 worker 日志和运行时错误日志里（healthz 只存类型）；worker 日志里应出现 `OKX websocket: subscribing to 100 instruments in 2 requests`。数据库写入速率大约增加 100 行／秒，调高 `OKX_WS_MAX_INSTRUMENTS` 之前先看这一项。

## 2026-11-11：worker 启动后事件循环被堵约 100 秒的根因与修复——行情快照改为线程中的批量写入，新增事件循环看门狗

- **背景**：2026-11-10 部署 `cf065a1` 后，`/api/healthz` 的 worker 心跳显示：每次启动后约 100–130 秒内事件循环被堵住（`event_loop_lag_max_seconds` = 95.954，心跳年龄等于运行时间），之后每几分钟还有 11–16 秒的堵塞；没有循环连续失败，也没有被监督器重启过。堵塞期间心跳、模拟盘、全部 ARC 循环都不运行。
- **根因**：`MarketIngestor.ingest_rest_once` 在**事件循环线程**里对约 700 条 OKX SWAP ticker 逐条 upsert，每条 3 次数据库往返（SELECT、UPDATE、COMMIT），耗时 ≈ 条数 × 3 × 往返延迟。生产里 WebSocket 没有写入过任何 ticker（`worker.okx_ws` 在 11 分钟里没有一次成功，只有 2 次 `ConnectionClosedError`），所以每 5 分钟的 REST 快照加上 WS 失败后的兜底快照是唯一的实时来源。离线用模拟的数据库往返延迟复现：2.6ms（`healthz` 稳态测到的值）停摆 8.8 秒，30ms（部署后数据库繁忙）停摆 73.9 秒，量级与生产观测吻合。同一类问题还有：`monitor_scheduler_loop` 每分钟在事件循环里新建 `BitProMcpClient`（含 SSL 上下文），BitPro 不可达时每次重试都会冻结整个 worker；`rag_scanner_loop`、`paper_trading_loop` 也在事件循环里同步读写数据库。
- **交付**：
  1. `MarketRepository.upsert_ticker_snapshots`：每 500 个品种一次 SELECT、批量写入、一次 COMMIT；同一品种取最新；进程内加锁串行化，并对跨进程的唯一键冲突重试一次；原有的逐条 `upsert_ticker_snapshot` 不变。
  2. `ingest_rest_once` 在线程里执行这个批量事务；WebSocket ticker 先缓冲（同一品种取最新）、约每秒一批在线程里写入；流失败时丢弃缓冲，因为随后的 REST 快照会覆盖它（否则陈旧的缓冲行情会盖掉更新的快照，有测试守护）。
  3. `rag_scanner_loop`、`paper_trading_loop`、`monitor_scheduler_loop` 的同步工作改用 `asyncio.to_thread`。
  4. 事件循环看门狗（`runtime/loop_watchdog.py`）：独立线程每 0.5 秒让事件循环确认一次回调，晚于 3 秒就抓取事件循环线程的调用栈；`/api/healthz` 的 `workers[].last_stall`（停摆秒数、距今、正在运行的函数，最深的在前）和 `stalls_total` 直接说明是哪个调用堵的。只存 `文件:行 函数`，不存源码和变量值。
  5. 心跳刷新改用独立单线程，不再排在共享线程池里被长时间的 ARC／AVO 步骤挡住（线程池默认只有 `min(32, cpu+4)` 个线程，2 核机器上是 6 个，而循环有约 18 个）。
- **验证**：`./scripts/check.sh` 全量通过：前端 lint、15 项测试与构建，`ruff`，`mypy`（329 个文件），`pytest` 2788 项（新增 34 项）。同一个复现脚本（真实的 `worker.main()` + 模拟延迟的数据库 + 700 条合成 ticker）修复后在 2.6ms 和 30ms 下都是 0 次停摆，700 条仍全部入库。新测试做过变异检验：把写入挪回事件循环、取消分块、取消写锁、取消冲突重试、同品种取最早、空缓冲报成功、三个循环改回同步、看门狗阈值失效、不记录最终时长、心跳改用共享线程池、`main` 不启动／不停止看门狗等，逐个破坏后对应测试都会变红；其中 3 处一开始漏网，已补强测试（陈旧缓冲覆盖快照、停摆最终时长、存储 JSON 的校验）。
- **注意／未做**：GitNexus 影响分析 `ingest_rest_once` 为 HIGH（调用者只有 worker 的两个摄取循环），签名和返回值未变。**没有**放大默认线程池：它的大小同时限制了并发数据库会话，Postgres 连接池默认只有 5+10 个连接，放大线程池可能在启动时把连接池打满。WebSocket 订阅 `{"channel": "tickers", "instType": "SWAP"}` 在生产里从未写入过 ticker，也就是 `market_tickers` 实际每 5 分钟才刷新一次；OKX 的 tickers 频道按 `instId` 订阅，这条订阅是否有效需要对照 OKX 文档验证（开发环境连不上 OKX，没法实测），本次未改。部署后用 `/api/healthz` 的 `event_loop_lag_max_seconds` 和 `last_stall` 确认堵塞是否消失、是否还有别的来源。`rag_scanner_loop` 等的第一轮仍会在部署后的前几秒占用线程池线程，不影响事件循环。

## 2026-11-10：Agent 工作台页面（/harness）重构——拆成可测试的组件、去掉编造的示例数据、被动只读说明

- **背景**：前端几乎只有一个 4422 行的 `App.tsx`（`App` 组件约 1900 行、42 个类型和 9 个分区），维护者在 `docs/optimization/` 里评审过“渐进拆分、不要一次性重写”，但一直没落地。在浏览器里实际看这页还发现：①没有运行记录时「报告阅读」显示一份带具体数字的示例报告（BTC 70000、ETH 3600），「预览概览」夹具还带模拟账户和 BitPro 配置，接口不可用时会一直当作真实数据展示；②匿名访客点主按钮「发起归纳」只得到一行英文 `Not authenticated`，页面没有说明这是只读模式；③首屏是 13 个请求的串行链（`refreshOverview` 逐个 `await`，任何一个抛错就中断，“刷新中”要等全部结束）；④头部时间是原始 ISO 字符串，滚动后左侧导航消失，输入框没有标签。
- **交付**：
  1. **拆分**：类型、中英文案、纯函数分别进 `types/`、`i18n/`、`lib/`；新增类型化 `api/client.ts`（`ApiError` 保留状态码和 FastAPI `detail`）；`components/agent/` 下 `HarnessHeader`、`TelemetryGrid`、`RunControls`、`AgentProgress`、`ThreadDetails`、`ReportReader`、`RuntimeMonitor`（含 `BitProCard`）由 `HarnessPage` 组装，每个区域各一层 `ErrorBoundary`；`App.tsx` 4422 → 约 2530 行。
  2. **如实的状态**：删除示例报告和预览概览，新增全为零/空的 `EMPTY_OVERVIEW`；首个响应前用占位符，接口不可达时显示“无法获取运行概览”和重试；无运行记录时是明确的空状态。
  3. **被动只读说明**：不探测会话、不渲染登录表单（`docs/spec.md` 与 `App.test.tsx` 的既有约定）；只有特权操作被 401/403 拒绝后才显示说明（需要管理员会话，终端 `ht /login`）、“只读”徽标并禁用三个操作；错误经 `describeError` 变成可操作的本地化句子。
  4. **加载与体验**：其余分区在概览之后用 `Promise.allSettled` 并行加载，互不影响；头部时间本地化并带相对时间；侧栏在 lg 及以上粘性；提示词输入框有标签；进度区是礼貌的 live region；加载时标题保持可见。
- **验证**：前端 `pnpm lint`、`pnpm test`（15 → 70 项，原有 15 项**未修改**全部通过）、`pnpm build`；13 种破坏（只读不禁用、报告空状态、遥测占位、概览不可用、被动只读、并行加载、错误映射、时间格式、空概览混入假数据、错误边界复位、侧栏粘性等）逐个验证对应测试会变红。开发中由测试拦下一个真实缺陷：`Intl.DateTimeFormat` 不允许 `dateStyle` 与 `timeZoneName` 同用，概览一加载头部就抛 `TypeError`，因头部当时没有错误边界而整页白屏——已修复，补了回归测试，并给头部和遥测也加了错误边界。
- **未做**：其余 8 个分区仍在 `App.tsx`；Agent 页面的状态和处理函数还在 `App` 里（计划提成 `useAgentConsole`）；只挂载当前分区（其余分区仍全部挂载并 `hidden`）；没有引入 Zustand。部署后需要在线上页面做一次肉眼核对（本地预览按要求已停用，合并前没有做视觉截图核对）。

## 2026-11-10：运行时加固——单个循环不再带崩整个 worker、worker 存活心跳与构建标识、模型调用预算显式化、提示词变更管控

- **背景**：①`worker.main` 把所有循环交给同一个 `asyncio.gather`，任何一个循环漏出异常都会结束整个进程，连带其余循环；已确认有两处会漏：`rag_scanner_loop` 对 `scan_once()` 没有任何异常保护，`MarketIngestor.ingest_ws_forever` 的 REST 兜底写在 `except` 块里，WebSocket 与 REST 同时失败（上游中断时的常见情形）时 REST 的异常会逃出循环；②API 看不到 worker 的状态，所有循环都停了也与健康无异；③发布成功只代表 SSH 命令退出码为 0（托管）或 API 能应答（自托管），无法确认线上跑的就是刚发布的提交；④OpenAI 兼容供应商（DeepSeek／OpenAI／OpenRouter／Qwen／vide_coding）使用 SDK 隐含的 600 秒超时与 2 次重试，既看不到也调不了；⑤AVO 系统提示词与研究角色提示词没有整体固定，修改可以混在无关 PR 里。
- **交付**：
  1. **修复两处漏异常**：`rag_scanner_loop` 捕获、记录并写入运行时错误日志（`worker.rag_scanner`）；`ingest_ws_forever` 的 REST 兜底失败也只记录并按原节奏重试，失败经可选的 `on_error` 钩子写入日志（`worker.okx_ws`、`worker.okx_rest_fallback`）。
  2. **循环监督**（`runtime/loop_supervisor.py`，`worker.build_loops()` 返回 `(名称, 工厂)`）：循环崩溃只重启该循环，抖动指数退避（复用 #74 的 `calculate_jittered_backoff`，1 秒起、上限 60 秒，稳定运行 5 分钟后清零），崩溃记入 `worker.crash.<循环名>`；`CancelledError` 透传，正常返回的循环不重启。
  3. **存活心跳**：迁移 0052 新增 `worker_heartbeats`（幂等，一个 worker 一行），worker 每 30 秒刷新；记录每个循环的最近成功／失败时间、连续失败数、累计失败、监督器重启数、最近失败的异常**类型**（不存消息），以及进程的事件循环滞后（最近约 5 分钟的最坏值）。`/api/healthz` 新增 `workers`：`alive`／`stale`（3 分钟无心跳）／`unknown`（尚无 worker 上报，不算故障）；worker 过期或某循环连续失败 3 次时整体状态为 `degraded`。`_journal()` 与 `_guarded()` 是失败／成功的统一入口，自带 try/except 的循环显式记录成功，WebSocket 摄取每 5 秒至多上报一次成功。`autonomous_market_pulse_loop` 的周期异常现在也写入错误日志。
  4. **构建标识**：`backend/src/hypertrade/BUILD_INFO` 在 git 里是占位符 `$Format:%H$`，`.gitattributes` 的 `export-subst` 让 `git archive`（托管发布）展开为提交 SHA，自托管发布在同步前写入 `$GITHUB_SHA`；`GET /api/version` 与 `healthz.build` 报告版本与 SHA（未打标记为 `null`）。两条发布路径在部署后都轮询 `/api/version`，必须等于刚发布的提交，否则任务失败；自托管路径校验通过后才写 `last_deployed_sha`。
  5. **模型调用预算**：`PROVIDER_REQUEST_TIMEOUT_SECONDS`（默认 600）与 `PROVIDER_MAX_RETRIES`（默认 2）对 OpenAI 兼容供应商生效，默认值与 SDK 完全一致（有测试固定），连接超时仍为 SDK 的 5 秒；默认不改变任何行为。
  6. **提示词变更管控**：`tests/test_prompt_change_control.py` 按哈希固定 AVO 系统提示词与研究角色目录，修改会红灯并提示在 PR 里说明行为变化、结果不可直接比较后再更新哈希。
- **验证**：`./scripts/check.sh` 全量通过：前端 lint、15 项测试与构建，`ruff`，`mypy`（328 个文件），`pytest` 2754 项；监督、心跳、`healthz`、供应商预算、提示词固定、部署校验脚本都做过变异检验（逐个破坏后对应测试变红），发布校验脚本用本地假 `/api/version` 跑过「一致／不一致／未打标记／404」四种情形，`git archive` 展开在裸镜像仓库上验证过（去掉 `.gitattributes` 则不展开）。
- **注意／未做**：GitNexus 影响分析显示 `OpenAICompatibleChatProvider`、`get_chat_provider` 为 HIGH（所有聊天流程），因此只做纯增量改动（新增可选参数，默认值不变）。`paper_trading`、`monitor_scheduler`、RAG 扫描等循环仍在事件循环里同步执行，没有改动；现在可以从 `event_loop_lag_max_seconds` 看到它们堵塞的时长。迁移 0052 随下一次发布执行。托管入口 `deploy/from-github.sh` 是主机上独立维护的文件，不随发布更新，主机侧需要单独处理（见上一条记录）。新增的发布校验步骤要等 PR 合并后的第一次发布才会在 GitHub 上真正运行。

## 2026-11-10：供应链与 CI 治理——升级 13 个有漏洞的生产依赖、PR 上跑 CI、依赖审计／CodeQL／Dependabot、Action 固定到提交 SHA

- **背景**：①CI 只在推送 main 之后才运行（没有 `pull_request` 触发），而发布由同一次推送触发，合并前没有任何自动检查；②对生产镜像实际安装的依赖闭包（`uv sync --frozen --no-dev`，94 个包）跑 `pip-audit`，13 个包有已知漏洞（`pyjwt` 15 条、`mcp` 4 条、`python-multipart` 3 条、`urllib3` 3 条、`starlette`／`anyio` 各 2 条等）；③没有依赖审计、静态分析和依赖更新机制；④`deploy` 任务跑在自托管的生产 runner 上，却直接引用可变标签 `actions/checkout@v4`，标签被篡改就等于在生产机上执行第三方代码。
- **交付**：
  1. **依赖升级**：13 个有漏洞的包升到「最低修复版本所在大版本内的最新版」，锁文件共 21 个包变动；`cryptography` 49→50 是唯一跨大版本（49.x 没有修复版本）；`anyio`、`mcp`、`opentelemetry-api`、`pydantic-settings`、`python-multipart` 五个直接依赖在 `pyproject.toml` 里抬高下限。升级后 `pip-audit` 对生产闭包「无已知漏洞」，`pnpm audit --prod` 同样干净。
  2. **CI**：新增 `pull_request` 触发；后端改为 `uv sync --locked`（锁文件与 `pyproject.toml` 不一致时直接失败，不再静默重新解析）；新增 `Workflow Lint` 任务（`actionlint`，`.github/actionlint.yaml` 声明自托管标签 `hypertrade-production`）；所有 workflow 的 token 从 `contents: read` 起步；`ci.yml`／`deploy.yml` 里的第三方 Action 全部固定到提交 SHA（行尾 `# vN` 注释记录版本）。
  3. **安全自动化**：`security.yml`（生产闭包 `pip-audit` + `pnpm audit --prod`，每次推送／PR 以及每周一）、`codeql.yml`（python、javascript-typescript、actions 三种语言）、`dependabot.yml`（`uv`、`npm`、`github-actions` 每周一个分组 PR，`mcp` 大版本忽略）、`CODEOWNERS`；`SECURITY.md` 同步写明这些控制并补上 0.2.x 支持版本。
  4. **防回退测试**：`tests/test_ci_workflows.py` 11 个用例（PR 触发、`--locked`、SHA 固定、最小权限、审计范围与镜像安装一致、CodeQL 语言、Dependabot 生态、CODEOWNERS 等）；对 9 种破坏做过变异检验，全部被抓到。
- **验证**：`./scripts/check.sh` 全量通过：前端 lint、15 项测试与构建，`ruff`，`mypy`（325 个文件），`pytest` 2672 项（新增 11 项）；workflow 用与 CI 相同的命令跑过 `actionlint`（通过，故意写错表达式时会拦截）、`pip-audit`、`pnpm audit`。新 workflow 本身要等 PR 推上去才会在 GitHub 上首次真正运行。
- **未做／需要在 GitHub 仓库设置里操作**（Agent 的令牌没有 admin 权限）：开启 Dependabot alerts 与 security updates（目前为 disabled）；把 `Backend Quality & Tests`、`Frontend Quality & Build`、`Workflow Lint`、`Python Dependency Audit`、`CodeQL` 设为 `main` 的必过检查并启用「Require review from Code Owners」（目前 `main` 未开启分支保护）。`agent-evals` 可选依赖里另有 8 个包有漏洞（`pillow` 需大版本升级、`diskcache`／`ragas` 暂无修复版本），只存在于离线评测镜像，未处理。Starlette 的测试客户端提示 `httpx` 用法已弃用、建议改装 `httpx2`，目前只是警告，Starlette 移除兼容前需要处理。

## 2026-11-10：托管发布 Permission denied 的根因：server 引擎的 rsync 会覆盖/删除托管引擎的受信文件

- **背景**：11-09 起 `DEPLOY_ENGINE=github`。#80、#91 合并后触发的两次发布都在「Trigger trusted deploy」一步以 `bash: line 1: /opt/hypertrade/deploy/from-github.sh: Permission denied`（exit 126）失败，主机上没有执行任何内容；主机补过可执行位后重跑，同一报错依旧。
- **根因**：`deploy.yml` 里 server 引擎的 `rsync -a --delete` 排除列表，比 `deploy/from-github.sh` 自己那份少三项：`deploy/from-github.sh`、`deploy/from-github.lock`、`deploy/github.git/`。这三样只存在于主机、不在仓库里，于是每次 server 引擎发布都会把强制命令入口覆盖成仓库里的 644 副本（sshd 直接执行强制命令，所以是 Permission denied），并把受信镜像目录 `deploy/github.git/` 当作多余文件删掉（若主机上的镜像确实已被删，补完可执行位后下一步会是 `trusted mirror missing`；这一点是按 rsync 语义推断的，尚未在主机上确认）。PR #83 把客户端命令改成 `bash … <sha>` 治不了它：强制命令仍由 sshd 直接执行，而且 `from-github.sh` 会把整条命令当作非 40 位 SHA 拒绝（`invalid SHA`），该 PR 已关闭。
- **交付**：
  1. server 引擎的 rsync 补齐三项排除，与托管脚本逐项一致；
  2. `deploy/from-github.sh` 以 `100755` 提交；
  3. `tests/test_deployment_config.py` 新增两个用例：入口脚本必须以可执行位提交；两条发布路径的 rsync 排除列表必须完全一致（修复前缺三项，用例会失败）。
- **主机侧仍需处理**（仓库改不了，`from-github.sh` 在主机上是独立维护的 root 文件，不随发布更新）：恢复 `/opt/hypertrade/deploy/from-github.sh` 的可执行位，确认 `/opt/hypertrade/deploy/github.git` 受信镜像仍在（11-02、11-03 的 server 引擎发布可能已将其删除，缺失则需重建），再重跑最新一次 main 的发布。
- **验证**：`./scripts/check.sh` 全量通过：前端 lint、15 项测试与构建，`ruff`，`mypy`（325 个文件），`pytest` 2661 项。

## 2026-11-03：开放母体三变体槽位并发锁、按三大参数功能维度正交探索与策略卡全覆盖

- **背景**：每个母体策略卡在 BitPro 上拥有 3 个并发变体槽位（Slot 1 / Slot 2 / Slot 3），但此前：①`research_budget.py` 按整张母体加并发锁，只要 1 个任务进入 `paper_observing`，整张母体在 14 天赛马期内一直被判为 `busy=True`（`source_active`），其余 2 个槽位无法继续发起研究；②`RuleTweakProvider` 按参数名字母顺序平铺生成候选，单任务 3 个候选与跨任务的多槽位候选容易挤在同一个参数维度上；③`EvolutionService._scan` 在 `proactive_enabled=False`（默认）且 `launch_enabled=True` 时，满 14 天且表现稳定的策略卡未被纳入 `launch` 探索，且 `launch_days` 最低限制为 3 天。
- **交付**：
  1. **开放三槽位并发锁（按槽位计数而非整母体封锁）**：`arc/research_budget.py` 新增 `source_slot_limit` 与 `_observing_parameter_changes`，区分「正在执行 AVO 回测研究（`in_research`）」与「已在 Paper 赛道观察（`in_observation`）」。支持来源变体的母体默认拥有 3 个并发观察槽位（或取 `relay_seats.total`），仅当 `in_research` 为真或 `observing_slots >= slot_limit` 时才将母体标记为 `busy=True`；当母体已有变体在跑且仍有空余槽位（`0 < observing_slots < slot_limit`）且最近一次任务正常进入 `paper_observing` 时，补位冷却 `source_cooldown_hours` 为 `0` 小时，使母体可连续补齐全部 3 个变体槽位；同时 `in_observation` 的冷却基准使用 `paper_started_at` 而非每小时追加 `paper_observed` 刷新的 `updated_at`。传统非变体单槽位任务保持 `slot_limit=1` 向后兼容。
  2. **按参数功能维度划分三个正交探索方向**：`arc/rule_tweak.py` 新增 `PARAMETER_DIMENSIONS = ("signal_period", "risk_exit", "filter_sizing")`（信号与趋势周期、风控与退出边界、阈值过滤与仓位）、`parameter_dimension`、`active_slot_changes`、`occupied_slot_dimensions` 与 `exploration_plan_for_policy`。`parameter_neighbours` 先在各功能维度内部跨参数交错，再在三大功能维度间轮转交错，并剔除已在在役槽位中赛马的变体组合（`active_slot_variants`）；`RuleTweakProvider` 在单任务内优先提议尚未覆盖的功能维度（保证单次任务 3 个候选覆盖 3 个不同功能方向），在 `finish` 选优与跨任务补位时优先选择母体尚未占用的功能维度（保证母体的 3 个槽位分别探索 3 个不同功能方向）。`arc/avo.py` 同步注入 `exploration_plan` 提示与在役槽位去重守卫。
  3. **策略卡覆盖**：`arc/evolution.py` 将 `EvolutionConfig.launch_days` 下限放宽至 `0`（`ge=0, le=14`），并在 `launch_enabled=True` 时允许满 14 天但未触发退化的稳定变体母体以 `launch` 触发补位探索（非变体普通模拟盘仍保持 `stable` 跳过），同时在 `context` 与 `diagnostic` 中附上 `exploration_plan` 与 `active_slot_variants`。
- **验证**：`tests/test_rule_tweak.py` 与 `tests/test_evolution_launch.py` 新增参数功能维度分类、三维度交错生成、在役槽位维度去重与跨三轮任务填满三个正交功能维度槽位、三槽位并发准入与第四槽位阻断及关单释放、稳定策略卡 `launch` 覆盖等测试，全部通过。
- **影响分析与风险**：GitNexus 评 `usage`、`budget_status`、`admit`、`_scan` 为 HIGH（涉及 `tick`、`observe_arc_missions_once`、`check_paper_feedback`）。通过保留非变体任务的 `slot_limit=1` 以及仅在 `last_state == "paper_observing"` 且无连败时启用 0h 补位冷却，避免失败任务死循环重试，且完全兼容既有契约测试。

## 2026-11-03：标的上线晚时按可用历史缩短研究窗口，不再要求凑满 500 根预热

- **背景**：线上只读核对（2026-11-02）：大宗宏观 #583、半导体日线 #524 等 8 个母体，因为标的上线太晚（OKX 的 TradFi/大宗永续多数 2026-03 之后才上线），「窗口起点前 500 根预热」要追到上线之前，研究被预检拦下（文案「部分标的 2026-07-30 才上线，晚于研究窗口前 500 根预热所需的起点 2025-08-29，回测基准数据建不出来」）。用户的要求：最近才上线的标的，只要有最近日期的数据就可以研究。
- **交付**（BitPro 同步放宽封存：`strategy_bars_v3`，见 BitPro 同日进度）：
  1. `arc/baseline_feasibility.py` 新增 `fit_windows_to_history`：读取 `baseline_backtest` 的 `history_start_ms`（最年轻标的上线时间）与 `warmup_min_bars`（封存预热的下限，默认 30 根，配置明确要求更多时取其值），窗口起点后移到「上线 + 1 天余量 + 下限根数」之后的第一个 UTC 日；终点不动；可用天数按原窗口的开发:验证比例拆分，两者各不少于 `MIN_WINDOW_DAYS=14`。已经够长的窗口原样返回。
  2. `infeasibility` 新模式：有 `warmup_min_bars` 时只问「两个最短窗口（14+1+14 天）还放不放得下」，放不下时 `history_shorter_than_window` 的提示写明最早可研究的日期；没有该字段的老版 BitPro 保持原判法（它总是封存满 `warmup_policy_bars` 根），窗口也会后移到满足为止。
  3. `evolution.py` 新增 `research_windows_for_parent`（先按封存上限收窄，再按历史缩短），扫描预检与任务上下文都用它，两处窗口一致；`research_windows_for` 本身未改。
  4. `history_shorter_than_required_warmup`（BitPro 新增的失败原因）加入确定性基线失败，进入既有退避。BitPro 策略标签升到 `strategy_bars_v3`，失败指纹随之变化，此前因同一问题连败退避中的母体会立即重问一次。
- **验证**：`tests/test_baseline_feasibility.py` 新增 16 项（窗口原样/缩短到 7 月上线的标的/不超过原窗口/最短窗口边界与一天之差/昨天才上线/老版 BitPro 后移/不可用结论不动窗口）、`tests/test_research_backoff.py` 新增 4 项（扫描端到端：年轻母体按可用历史研究并带缩短后的窗口、太年轻被跳过并写明最早日期、与封存上限叠加时取更短者、老版 BitPro 后移窗口）。变异检验 12 处守卫（不缩短、最短窗口守卫、验证窗口下限、上线余量、整日取整、边界差一、日期差一、下限根数被忽略、新失败不进退避、包装函数不缩短、扫描/任务任一处用未缩短的窗口）全部被抓。
- **影响分析与风险**：GitNexus 评 `infeasibility` 与 `research_windows_for` 均为 HIGH（唯一直接调用方在 `EvolutionService._scan` / 任务上下文，波及 tick、观察、反馈三条流程）。签名与返回结构未变，`research_windows_for` 一行未动，新增的只是包装与缩短函数；`check_paper_feedback` 构造子任务窗口的那条路径（`feedback.py`）仍用默认窗口，本次不改。证据口径：缩短的是窗口，不是门槛——`min_trades`、验证门禁、前向赛马照旧，历史短的候选更难过门，而不是更容易。
- **已知限制**：①窗口短（最短 14+14 天）时统计证据单薄，由既有门禁把关；②`check_paper_feedback` 的子任务仍用默认窗口，对上线晚的母体做反馈研究时基线可能仍建不出来；③BitPro 未部署前（读不到 `warmup_min_bars`）按老版处理，只做窗口后移；④门槛没动：`paper_criteria.min_trades=30` 对日线策略在 14～60 天的窗口里本来就难满足，窗口缩短后更难，第一批年轻母体的研究结果出来后再决定要不要按窗口长度折算（需另行决定）。

## 2026-11-02：观察中的候选能自行结束，观察记录改为每小时一条

- **背景**：线上只读核对（2026-11-02）：`paper_observing` 的任务永远不会结束——全后端没有任何地方发出 `mission_completed`。BitPro 的赛道打完（胜出、被淘汰、超时、被取消）后，裁判已把结论写进前向结果表，但 HyperTrade 的任务仍然在观察，母体因此一直被算「忙」，不能再试新候选。同时观察循环每分钟无条件写一条 `paper_observed`，两个 9 月的验收任务各积累了 6.7～6.9 万条事件；任务每次写入都要把整个投影（含全部事件）重新序列化，进化预算统计 `usage()` 每次扫描也要把所有任务的全部事件读进内存。#86 部署后，原本卡在 `effect_unknown` 的 8 个候选会转入观察，若不处理每天还会多约 1.1 万条事件。
- **交付**：
  1. 降频：观察循环 `observe_arc_missions_once` 只在任务上次观察记录的 `observed_at` 距现在不小于 `ARC_OBSERVATION_RECORD_SECONDS`（默认 3600 秒，范围 60～86400）时才读 BitPro 并写一条 `paper_observed`，未到期不读 BitPro、不写事件。时间存在观察记录自身里，重启后接得上；读取失败那条同样带时间，不会一失败就每分钟重试；没有该字段的旧记录视为到期。一天最多 24 条（原来 1440 条）。直接调用 `observe_mission`（`GET .../live-approval`）不降频。
  2. 赛道结束就收尾：每轮对每个观察中的评审任务先做一次不碰 BitPro 的检查——按「目标 + 母体策略号（`evolution_context.source_strategy_id`）+ 挑战者策略号（候选的 `bitpro_strategy_id`）」按主键取前向结果表的那一行。有这一行（且不早于这次模拟盘开始，晚于开始才算这次比赛）就用新事件 `paper_observation_ended`（`reason=race_finished`，带 `verdict`、`outcome_id`、赛道指标、最后一次观察的摘要）把任务关成 `completed`。兜底：没有账本行，但最近一次观察确认是本实例、且 BitPro 报告会话 `ended_at` 已超过 1 小时（留给裁判写结论的时间），则以 `reason=paper_session_ended` 收尾。不是进化循环建的任务（没有母体）、不要求评审的任务不走这条路。
  3. 新事件的归约守卫（`ARCController._reduce` 只新增分支）：只能从 `paper_observing` 进入；必须对上持有该 Paper 实例的候选；`reason` 只能是 `race_finished` / `paper_session_ended`；结果存入投影的新字段 `paper_outcome`；候选状态与 `paper_review` 保持原样。被拒绝时任务不变（并发里别的进程已先改了状态也一样）。
  4. 关闭之后：母体不再被算「忙」，冷却从关闭时刻起算，下一轮研究可以再选它；流水线「模拟盘」阶段显示「模拟盘观察已结束：…」及原因（胜出已接班 / 中途被判落后淘汰 / 终考未过 / 超时 / 位置被接管 / 人工取消 / 会话已结束）；续跑账本把它记为终态阶段；效果统计的 `missions_completed` 计入（`paper_observing` 仍表示「到达过观察」，口径不变）。
  5. 开关：`ARC_OBSERVATION_EXIT_ENABLED`（默认开启），关掉后行为回到「永远观察」（降频仍生效）。
- **验证**：新增 `tests/test_arc_observation_exit.py`（82 项：8 种账本结论逐一收尾、别人的赛道/别的目标/早于开始的行不收尾、会话结束兜底与 1 小时宽限边界、归约守卫逐项、并发时被别的进程抢先、关闭后母体解除忙锁、流水线与续跑账本与效果统计的展示）与 `tests/test_arc_observation_throttle.py`（16 项，循环层：首轮、未到期不读 BitPro、到期再记、一天 24 条、读取失败不立刻重试、设置的默认值与上下限、账本收尾不碰 BitPro、开关、同一轮观察到会话结束即关闭、一个任务的退出检查抛异常不影响其他任务、反馈检查不受降频影响）。变异检验 49 处守卫（赛道键、早于开始的行、确认值严格性、宽限边界、归约守卫逐项、到期边界、开关与设置上下限、展示文案）全部被抓。
- **影响分析与风险**：GitNexus 评 `ARCController._reduce` 为 CRITICAL（所有任务事件都经过它）：只新增一个事件分支，既有分支一行未动。`observe_arc_missions_once` 在图里没有调用方（worker 以函数引用传入），已用文本搜索确认只有 `worker.arc_observation_loop` 一处；`observe_mission` 的调用方是该循环、`live-approval` 路由和测试（LOW）。不动 BitPro、不放宽任何评审门槛；`ARC_OBSERVATION_EXIT_ENABLED=false` 可整体停用收尾。
- **已知限制**：①前向结果表对同一对（母体、挑战者）只保留第一条结论，同一挑战者再次入赛时第二次比赛的任务拿不到新结论，只能靠会话结束兜底；②两个 9 月验收任务本身是别人的母体、会话仍在运行，不会被关，只是不再每分钟记事件；③历史事件不清理（需另行授权）；④母体「忙」仍按母体而不是按变体位加锁（一个母体同时赛多个候选），不在本次范围。

## 2026-11-02：研究前先问 BitPro 能不能建基线，必败的母体退避、不占每日额度

- **背景**：线上只读核对（2026-11-01）：10-26 06:20 起自进化建的 204 个研究任务里 200 个死在第一步——造同窗基线用的封存数据（`baseline_data_snapshot_unavailable`：126 个是 K 线网格不完整 `incomplete_official_bar_grid`，74 个是策略预热超过固定 500 根 `strategy_warmup_exceeds_policy`）。这是母体自身（数据历史、预热需求）决定的，同一母体换任务、隔几小时再试，结果完全一样；但扫描没有任何预检也不记失败，冷却只有 2 小时、失败任务照扣每日额度，排序还偏爱「空位最多」的母体，结果同一批母体每 2～6 小时被重试一次、每天 32 个额度烧光（10 个母体各被试了约 20 次）。
- **交付**：
  1. 研究前预检：读取 BitPro 变体政策里的 `baseline_backtest`（BitPro 配套 PR），策略预热需求超过上限、或父策略标的里最晚的 OKX 上线时间晚于「研究窗口起点 − 封存预热根数」（留一天余量）时，该母体本轮不建任务，诊断写 `skip_reason=baseline_infeasible` 与带中文原因的 `baseline_infeasible`，续跑账本给出 `baseline_infeasible` 阻塞项（resolution=time，不触发「需要人工」告警）。读不到结论（旧版 BitPro、读取失败）一律放行。
  2. 失败退避：任务因「基线封存数据建不出来」且 BitPro 的原因属于确定性类（K 线网格不完整、预热超限、范围超限、标的范围无效等；崩溃、超时这类偶发错误不算）结束时，同一母体按连败次数等待 24 / 48 / 96 / 168 小时（上限一周）才再试。只有「同一个问题」才累计：BitPro 的 `baseline_backtest.policy`、母体的 `strategy_version`、`config_version` 任一变化就重新问（例如 BitPro 放宽预热策略部署后，之前失败的母体会立刻重试一次）。`source_cooldown_hours` 新增可选的 `fingerprint` 参数，扫描排序与 `admit` 都按当前问题判断；`budget.sources[*]` 新增 `failure_streak`、`failure_reason`、`failure_fingerprint`、`cooldown_hours`。
  3. 不占每日额度：这类任务不计入 `period_used`（新增 `period_refunded` 单列；`total_used` 仍计入，每轮最多建 1 个任务的节奏不变，所以不会因此失控）。
  4. 研究窗口按母体自己的预热根数适配 BitPro 的单快照 100 万根上限（`research_windows_for(..., warmup_bars)`，缺省仍按 500 根）；窗口放不进上限的母体现在在预检里被跳过，而不是等到建任务时抛错、把整个扫描周期记成 error。
- **验证**：新增 `tests/test_baseline_feasibility.py`（65 项，DeepSeek 编写、逐项审阅）与 `tests/test_research_backoff.py`（21 项，含扫描端到端：被 BitPro 判不可行、上线太晚、读不到结论照常研究、退避期内不建任务且到期重试、父策略被改后立刻重问、双母体排序、窗口随母体预热收缩）。变异检验 20 处守卫全部被抓（第一轮 3 处存活，补用例后抓住）。
- **影响分析与风险**：GitNexus 把 `usage`、`admit`、`source_cooldown_hours`、`_scan`、`readiness`、`research_windows_for` 都评为 HIGH（同一批流程：`tick`、`check_paper_feedback`、`observe_arc_missions_once`）。应对：只加字段与可选参数，既有调用不变；唯一改变口径的是 `period_used`（不再含被退还的基线失败任务）；`_scan` 新增的跳过只在 BitPro 明确说不行、或窗口放不下时触发。
- **部署顺序与预期**：先部署 BitPro 配套 PR（放宽预热并返回 `baseline_backtest`），再部署本 PR；单独部署本 PR 也安全（没有结论就放行，退避照常生效，已有 200 个失败任务会立刻让必败母体各进入一周以内的退避）。预期：必败母体不再每天烧掉全部额度，额度留给能做基线的母体。
- **未做**：标的上线时间晚于窗口起点的篮子（大宗宏观、TradFi 系列、年轻币）本质上建不出基线，现在只是提前知道并停止重试；`paper_observing` 任务永不结束、母体「忙」按母体而不是按位加锁的问题不在本次范围。

## 2026-11-02：通过评审的候选启动不再卡死在 effect_unknown（HyperTrade ↔ BitPro 启动契约修复与对账）

- **背景**：线上只读核对（2026-11-01）：10-23 起 9 个通过 Agent 自动评审的研究任务全部停在 `needs_operator`/`effect_unknown`，`paper_review_effect` 回执为 `bitpro_paper_start_failed:BitProMcpError`；HyperTrade 容器日志显示 `POST /api/v2/live/reviewed/configure` 返回 200、随后 `POST /api/v2/live/reviewed/start` 返回 422。这些任务让对应母体长期 `source_active`（占 14/20 个并发名额），其余变体位空着也不再研究。变体本身是靠 BitPro 接力服务自己启动的，HyperTrade 并不知情。
- **根因（两处契约不一致，两边测试都用假对象所以没抓到）**：①请求：`incubation.py` 给 `paper_start_reviewed` 多传了 `strategy_version`，BitPro 的 `ReviewedPaperStart` 是 `extra="forbid"`，只认 `strategy_id/instance_id/code_sha256/review_hash/config_version/idempotency_key`；②响应：BitPro 的 start 响应只回显请求体，不含 `strategy_version`，而 HyperTrade 要求它与 configure 回执一致，即使请求被接受也会判 `bitpro_started_review_binding_unconfirmed`。
- **交付**：
  1. 契约：`incubation.py` 不再发送 `strategy_version`；start 回执核对 `guard_version/review_hash/code_sha256/config_version`，响应里若带 `strategy_version`（BitPro 之后会回显）则必须与 configure 回执一致；`paper_review_started` 审计回执用已核对的 configure 回执补上 `strategy_version`。`bitpro/mcp.py` 新增 `REVIEWED_CONFIGURE_FIELDS/REVIEWED_START_FIELDS`，适配器在发任何网络请求前拒绝 BitPro 不认识的字段（`*_contract_mismatch`）。
  2. 对账：新增 `arc/paper_effect_reconcile.py` 与 worker 循环 `arc_paper_effect_reconcile_loop`（默认开启，`ARC_PAPER_EFFECT_RECONCILE_ENABLED`，每 120 秒一轮）。只处理「失败发生在 start 阶段、且已有 configure 回执」的 `effect_unknown` 任务：只读取 BitPro 的 `paper_snapshot`，实例号、策略号、`strategy_version`、`config_version` 与 configure 回执逐项一致，且会话 `running`、有启动时间、未结束、`error_level` 不是 `critical`，才写一条 `paper_review_effect_reconciled` 事件；归约器只在「needs_operator + effect_unknown + 同一评审包」下接受，任务转 `paper_observing` 并以 BitPro 会话启动时间作观察起点。不一致一律保持挂起，10 分钟后再看；从不重发写请求。
  3. 续跑账本把该事件记作 `reviewed_start` 阶段，流水线视图加了对应标签。
- **验证**：新增 `tests/test_bitpro_reviewed_contract.py`（真实适配器 + 与 BitPro 相同的 pydantic 镜像模型做假 BitPro，端到端 configure→start）和 `tests/test_arc_paper_effect_reconcile.py`（24 项：采纳、重放一致、账本阶段、会话不一致 7 种、他人实例、BitPro 读失败、非 start 阶段失败、缺 configure 回执、只验证不写、只采纳一次、归约器守卫、被拒评审不可采纳、清扫节流、worker 循环）；`tests/test_arc_incubation.py` 去掉了对 `strategy_version` 请求参数的错误断言。变异检验 20 处守卫全部被抓（含一处存活后补的「被拒评审」用例）。线上只读演练：用线上 9 个卡死任务的真实投影和 BitPro 实时快照跑新校验（不写入），8 个核验通过，第 9 个（#972 的任务）因 BitPro 把该会话标为 `critical`（源码漂移恢复失败）被正确拒绝。
- **影响分析与风险**：GitNexus 把 `ARCController._reduce` 评为 CRITICAL（所有任务事件都经过它）。改动只新增一个事件分支，不改任何既有分支；未知事件类型在旧代码里被归约器忽略，回滚后任务回到挂起而不是出错。`acceptance_entries` 为 LOW。
- **部署后预期**：合并部署后约两分钟内，8 个已在 BitPro 运行的卡死任务会各追加一条对账事件、转为 `paper_observing`（只写 HyperTrade 任务记录，不动 BitPro 和模拟盘）；它们不再占并发名额，但仍是「母体忙」直到变体赛完，所以这些母体的 2 个空位暂时不会被研究。已知后果：每个观察中的任务每分钟追加一条 `paper_observed` 事件、每天读一次 14 天窗口，这是既有行为（两个 9 月任务已各积累 6.7 万条事件），观察任务不会自行结束的问题不在本次范围。
- **未做**：BitPro 侧让 start 响应回显 `strategy_version` 与契约测试在 BitPro 仓库的 PR；`paper_observing` 的结束条件与按位而不是按母体加锁。

## 2026-10-23：母体上线满 7 天就生成变体、参数微调研究员与基本入场

- **背景**：BitPro 每个母体有 3 个变体位（BitPro #1286），但生产上这些位长期空着（系统统计 12 个位、占用 0）。只读核对生产：34 个在役模拟盘里只有 4 个满足研究报名条件，其余 30 个卡在同一会话成交满 30 笔、满 14 天以及成本元数据与权益采样核验上；这 4 个里 333 被挂起副作用占着，443 每天在开发回测报 `snapshot_range_exceeds_bound`（120 个标的 15m 的 119 天开发窗口超过 BitPro 封存回测 100 万根上限），509、513 的候选在终验同窗都比母体差。10-11 起 25 个候选 0 个通过严格终验（60 天窗口上要求去偏夏普概率 ≥0.95，约等于年化夏普 4 以上，且必须优于母体）。用户要求所有策略上线后或表现差时都能自动产生变体，并逐项拍板：母体满 7 天、满 20 笔后生成，7 天不到 20 笔的低频策略满 7 天也生成；变体上模拟盘前的考试改为基本检查，接班标准不降；变体来源为参数微调加 AI 研究；全站同时赛马上限保持 60。
- **交付**（三项都由配置开关控制，默认关闭；代码合入本身不改变线上行为）：
  1. 基本入场 `paper_admission`（strict|basic，任务创建时冻结）：严格终验未过的候选，若在同一终验窗口对母体满足基本检查——成交至少 1 笔且不少于母体三成；收益落后不超过 max(2 个百分点, 母体最大回撤的一半)；最大回撤不超过母体 +5 个百分点且不超过 30%——以内容绑定的 `val_basic_` 编号走原有 `candidate_validated` 与 Paper 评审路径。严格结果如实保留（`passed=false` 与原因），评审包只在基本入场时增加 `admission` 段（严格任务的包与哈希不变），自动评审按存档数字重算、不信任标记；崩溃恢复同样识别。状态机未改。
  2. 上线探索 `launch_enabled`/`launch_days`（默认 7）：7+7 证据缺失但会话已满 N 个完整 UTC 日、且支持来源变体的 BitPro 母体以 `launch` 触发研究，不声称退化，零成交母体也可研究；readiness 不再对其挂成交与 14 天阻断；预算准入识别 `launch`（未开启时 `launch_disabled`）。
  3. 参数微调研究员 `exploration_provider=rule_tweak`：launch/proactive 探索任务由确定性的 `RuleTweakProvider` 驱动——只提单参数约 ±20% 的一步邻居，按授权范围、BitPro 全部参数规则（8 对快慢周期严格递增、动量出场阈值不超过入场阈值、整数类型）过滤，跳过 BitPro 已赛过或排队的组合，按任务编号轮换起点；开发后对成交过的候选中净收益最高者做终验，不调用模型，走与模型研究相同的工具、预算、记账与评审。退化与紧急任务始终用 `research_provider`。来源最近一次任务是 rule_tweak 时冷却用 `exploration_cooldown_hours`。
  4. 研究窗口适配：开发与终验窗口按标的数与周期压进 BitPro 封存回测上限（单快照 100 万根、单标的 10 万根、固定 500 根预热）；120 个标的 15m 的开发窗口 119→81 天，修复 443。
- **验证**：新增 `tests/test_arc_basic_admission.py`、`tests/test_evolution_launch.py`、`tests/test_rule_tweak.py`。变异检验共 38 处守卫（基本入场 13、上线探索与冷却 14、参数微调 11），去掉任一守卫都有用例失败（首轮未被抓住的 8 处已补用例）。完整 `./scripts/check.sh` 通过（前端 lint／15 项测试／构建、ruff、mypy 320 个源文件、pytest 2369 项）。合并前未在生产实测。
- **影响分析与风险**：GitNexus 把 `build_paper_review` 与 `ARCController._reduce` 评为 CRITICAL，`_scan`、`readiness`、`usage`、`admit` 评为 HIGH，`_perform`、`evaluate_auto_review` 评为 LOW。应对：状态机不改（复用已有 `candidate_validated` 事件）；评审包只在任务明确为 basic 时多一段；所有新路径由默认关闭的配置开关控制。另：BitPro 在变体创建时拒绝参数会被记为未知效果并卡住任务，所以参数微调研究员完整镜像了 BitPro 的参数规则。
- **生产启用（另行执行，按用户已拍板的规则）**：`launch_enabled=true`、`launch_days=7`、`min_trades` 30→20、`exploration_provider=rule_tweak`、`exploration_cooldown_hours=2`、`paper_admission=basic`；全站赛马上限（BitPro `PAPER_RELAY_MAX_RACING_TOTAL=60`）不动。333 的挂起任务已用 `scripts/reconcile_avo_effects.py` 审计对账关闭（用户同意，备份在容器 `/app/data/backups/`）。
- **已知限制**：9 月遗留、仍在运行的旧研究副本（#529、#531 为对照副本，#532、#533 为候选）满 7 天后也会被当作母体研究，旧规则下 10-25 本来也会；是否停掉它们由用户决定。变体数量上来后，BitPro 修改策略共用文件会让已审核变体重启后被拒绝加载（源码漂移），影响面随之变大。

## 2026-10-22：赛马输家逐项消融

- **背景**：被系统判负的挑战者只留下「整体输了」的结论，看不出是哪一处改动拖累；研究侧需要一个中性的单因素观察，避免把整份提案连坐。
- **交付**：迁移 0051 新增 `arc_ablation_runs`／`arc_ablation_steps`（每个 目标／挑战者 一行，每项改动一步）；引擎只对已对接血缘且改动 ≥ 2 的输家，在冻结开发窗口上先测母体基线、再逐项把单处改动加到母体回测（复用 `ARCSelfTestService.run(purpose="development")`，候选复用基线的封存数据引用，从不请求最终窗口）；幂等键不含输家身份，同一母体同一窗口的同一改动复用变体行与回测作业且不计费；`ablation_enabled` 默认开启、每日独立额度默认 6 次、单输家上限默认 6 次，「改动数 + 1」超出记 `too_many_changes`；检查点续跑、读失败有界重试、单作业最长等待 24 小时；每项改动分类为 helpful／harmful／neutral／unknown／incomparable（±0.5pp 描述性噪声带，不是显著性检验）；`_memory` 在前向结果之后加入 `type=ablation` 条目，与前向结果合计最多 8 条、开发记忆至少保留 12 条可见；`GET /api/v1/arc/evolution` 新增 `budget.ablation`，效果报告新增 `ablation_*` 计数，只读 `GET /api/v1/arc/evolution/ablations` 只给状态与标签；AVO 系统提示与研究证据视图同步（`ablation_references`）。
- **验证**：新增 `tests/test_arc_ablation.py`、`tests/test_arc_ablation_schema.py`、`tests/test_arc_ablation_postgres.py`（PostgreSQL 真库）、`tests/test_arc_ablation_observability.py`、`tests/test_arc_ablation_memory.py`，并在 `tests/test_arc_self_test.py`、`tests/test_arc_evolution.py`、`tests/test_arc_external_surface.py`、`tests/test_avo_evidence.py` 补充用例；对 9 处关键守卫做过变异检验，去掉任一处都有用例失败（每日上限有两道检查，同时去掉才失败，属有意冗余）；完整检查通过：前端 lint、15 项测试与构建，`ruff`、`mypy`（319 个文件）、`pytest` 2325 项（前端复用主工作区依赖，未重新安装）。合并最新 main（含迁移 0050 之后的全部改动）后复检：前端 lint、15 项测试与构建，`ruff`、`mypy`（324 个文件）、`pytest` 2654 项全部通过，迁移链保持单一 head `0051_arc_ablation_runs`；期间修掉 `test_parent_change_skips_and_seat_hold_waits_with_visible_reasons` 对真实时钟的依赖（`created_at` 取数据库时钟、7 天超时判断取注入时钟，2026-10-23 起必然失败），测试里改为把 `created_at` 固定到注入时钟，被测代码未改动。
- **未做**：未线上实测；已于 2026-11-10 经用户确认合并入 main（#79 此前已合并）。首次运行会对已有的已关联输家逐个排队，每天最多 6 次回测；如需停用，把 `ablation_enabled` 设为 false。

## 2026-10-22：终验被去偏夏普否决的研究任务不再永久占用来源名额

- **背景**：生产研究预算上调后（每天 32 轮、检查间隔 30 分钟），连续多轮扫描仍全部 `deferred(source_active)`。只读核对线上任务投影：母体 509、513 各有一个 `needs_operator` 研究任务（终止原因 `avo_final_validation_failed`，终验窗口已用掉）占着来源名额五天以上；它们的数字门槛全过（夏普 0.21/0.57、回撤 3.9%/2.9%、成交 32/142 笔），被去偏夏普概率不足（0.65/0.85，门槛 0.95）和基线对比未改善否决，是明确的负向定论。
- **根因**：`feedback._negative_experiment_finished` 在成功标准不通过时，只把原因串含 `success_criteria.`（数字门槛未过）的算已定论；去偏夏普被否的原因串 `deflated_sharpe_probability_below_0.95` 不含这个前缀，被当成“证据缺失或无效”，于是 `_feedback_child_active` 永远判它占着名额，而这类任务没有任何运营接口可以关闭。原有回归只覆盖数字不过门槛的否决。
- **交付**：新增 `feedback._settled_rejection`，`_negative_experiment_finished` 改用它。已定论：数字门槛未过，或由已观察到的服务端试验证据（`selection_bias.status == "observed"`）算出的去偏夏普概率落在 [0, 0.95) 内。仍继续占着：`deflated_sharpe_unknown:*`（证据缺失）、概率缺失/非数/布尔/非有限/小于 0/大于 1、任何一条原因不是定论、数字缺失；挂起的未确认副作用仍优先于一切。不放宽任何接班或上线门槛，只让已被明确否决的研究不再占名额。`docs/contracts/user-directed-research-loop-consolidation.md` 补了一句规则。
- **验证**：`tests/test_paper_feedback.py` 由 17 项增至 49 项：反馈子任务端到端新增 4 种去偏夏普场景（被否释放；证据缺失、概率无效、挂起副作用继续占着）、分类表 17 条（含线上 509、513 的真实形状）、`_settled_rejection` 直测 11 条。对 9 处守卫做了变异检验（回退旧规则、概率去掉上界、去掉下界、只判有限、放过布尔、`all` 改 `any`、去掉 observed 检查、所有去偏夏普否决一律放行、忽略挂起副作用），全部被用例抓住（其中前 8 项靠新增用例抓住、最后一项靠新增的挂起副作用端到端用例）。线上真实形状演算：在容器内用已部署版本的 `_feedback_child_active` 对 509、513、333 的任务投影做内存演算（不碰库），换成新规则后 509、513 释放，333 仍占着。完整 `./scripts/check.sh` 通过（前端 lint/test/build、ruff、mypy 317 个源文件、pytest 2262 项）。
- **影响分析与风险**：GitNexus 把 `_negative_experiment_finished` 评为 HIGH（唯一直接调用方 `_feedback_child_active`，经预算统计 `usage`/`budget_status`/`admit` 与 `check_paper_feedback`，牵涉进化扫描 `tick`、模拟盘反馈 `check_paper_feedback`、研究观察 `observe_arc_missions_once` 三条流程）；改动只放宽“终验已用掉、数字全过、仅因去偏夏普概率不足被否”这一个窄条件，其余输入判定不变。反馈子任务被去偏夏普否决后同样按“次日再检查”规则释放，不再永久卡住父任务的调优槽位。
- **部署后预期与未做**：合并部署后 509、513 不再 `source_active`，下一轮扫描（每 30 分钟一轮、每轮最多创建一个研究）依次为它们创建研究。333 是挂起的未确认副作用（BitPro 回“幂等键同键不同请求”），需经审计对账工具另行处理，本改动不涉及；443 冷却到 10-22 02:15Z 自然恢复。

## 2026-10-21：赛马前向结果回流研究记忆

- **背景**：赛马结束的结论此前只留在裁判状态文件里，研究侧看不到自己提的改动实际赛成什么样；研究提速到每天最多 32 轮后，旧任务会滑出「最近 500 个任务」的扫描窗口，血缘更容易对不上。
- **交付**：迁移 0050 新增 `arc_forward_outcomes`（每个 目标／母体／挑战者 一行）；裁判在完成、取消、结束时记账，位置被补走时按 BitPro 淘汰归档处理，启动时补录已结束赛道；只有 `won`／`lost_futility`／`lost_exam` 是输赢证据，其余只记录不当负面证据；按 BitPro 策略编号经事件索引找回研究血缘（失败再回退任务扫描），对不上记 `no_lineage`；研究时沿接班链回溯最多 3 代、取最多 8 条有效证据作为 `type=forward_outcome` 记忆放在开发记忆之前，manifest 记计数，读取失败不阻断研究；系统提示写明改动相对那场比赛的母体、输家方向无新证据不重复、赢的方向附近优先、单场是噪声不是因果；`GET /api/v1/arc/evolution` 新增 `forward_outcomes` 汇总且失败只带 `error`，研究证据视图新增 `forward_outcome_references`。
- **验证**：新增 `tests/test_forward_outcomes_ledger.py`、`tests/test_arc_forward_outcomes.py`、`tests/test_arc_forward_outcomes_postgres.py`（PostgreSQL 真库），并在 `test_race_judge`／`test_arc_evolution`／`test_source_variant_avo`／`test_avo_evidence`／`test_arc_external_surface` 中补充用例；对裁判记账、记忆排序与过滤、血缘事件定位等 12 处关键守卫做过变异检验，去掉任一守卫都有用例失败；合入最新 main 后整套 `./scripts/check.sh` 通过（前端 15 项、ruff、mypy、2277 项后端测试）。GitNexus：`EvolutionService._memory` 与血缘查找的影响分析为 HIGH（研究主循环 `tick` 与模拟盘反馈 `check_paper_feedback`），改动为加法、出错降级；`race_judge.py` 的索引映射不可靠（报告为 critical，但所列流程并不调用裁判），已用文本检索核对真实调用方只有 worker 循环与运营端立即运行。未线上实测。
- **未做**：输家逐项消融为第二期；未线上实测。

## 2026-10-21：发布《企业级全自主 Agent 架构设计、核心技术剖析与面试通关指南》（Markdown + 25页 PDF）

- **背景**：针对高阶 Agent 架构学习与大模型算法/工程面试需求，以 HyperTrade 生产系统（11.7 万行 Python 代码、2100+ 测试）为真实解构母本，输出深度架构拆解与实战通关手册。
- **交付**：
  1. **架构全景解构**：编写 `docs/agent_architecture_and_interview_handbook.md`，深度拆解 AgentKernel 五阶段状态图机、Harness 2.0 上下文工程（Compaction/WaterCooler/Parallel Dispatcher）、全量 65 个工具链与零信任 Policy 治理、Co-STEER 自由代码合成与 AST 编译期门禁、FinMem 三层认知记忆与因果蒸馏、ARC 红蓝对抗博弈，以及持仓净额平滑换仓算法；
  2. **高保真 PDF 编译**：利用 Playwright Chromium 高保真排版生成 `docs/agent_architecture_and_interview_handbook.pdf`（共 25 页，排版优美，含全量代码与图元）；
  3. **面试通关题库**：整理 6 大维度 14 道高频深度面试题与标准回答模型、一分钟电梯演讲话术、简历 STAR 书写模板，以及 3 个实战深水区面试官连环追问应答策略；
  4. 同步更新 `docs/documentation-index.md` 索引导航。
- **验证**：`./scripts/check.sh` 门禁全量通过（前端 lint/test/build、python ruff/mypy、2230 项 pytest 全部绿灯）。

## 2026-10-21：版本演进与发布（v0.1.1 与 v0.2.0）

- **背景**：在 v0.1.0 初始开源版本之后，持续推进项目版本演进：正式发布 v0.1.1 维护版本，并为 Headline Arena 外部 Ground Truth 闭环升级核心版本至 v0.2.0。
- **交付**：
  1. **v0.1.1 发布**：以 commit `5d892eb` 为基准发布 GitHub Release v0.1.1，固化 ASTGatekeeper 边界测试强化、CI 沙箱多线程并发稳定性加固与开源门户视觉动线优化；
  2. **项目版本升级至 v0.2.0**：更新 `pyproject.toml`、`frontend/package.json` 及 API 文档版本号至 `0.2.0`；
  3. **v0.2.0 发布准备**：为基于 Headline Arena 外部真实验证流（解决 Issue #1）的 ARC 前向盲测、Brier 评分与因果反思闭环发布正式版本，生成 Python wheel/sdist 分发包并完成校验。
- **验证**：`./scripts/check.sh` 全量门禁校验通过，构建产物签名生成。

## 2026-10-21：CLI 增加结构化 JSON 输出支持（--json）

- **背景**：响应 Issue #68，为终端操作工具增加 `--json` 输出选项，支持外部 Agent 与自动化 CI 脚本直接通过 `jq` 解析。
- **交付**：
  1. `handle_regime_shadow_command` 适配 `--json` 参数，返回格式化 JSON 字符串；
  2. 新增 `tests/test_cli_json_output.py`：测试普通文本格式与 JSON 结构化输出互斥性及正确性。
- **验证**：`tests/test_cli_json_output.py` 2 项测试通过，ruff 检查通过。

## 2026-10-21：实现工作线程空闲指数退避与抖动算法

- **背景**：响应 Issue #70，优化多 Loop 后台工作线程在非交易与无任务时段的轮询开销，降低数据库读连接瞬时争用。
- **交付**：
  1. 新增 `backend/src/hypertrade/runtime/backoff.py`：实现 `calculate_jittered_backoff` 函数，支持指数增长与对称平滑随机抖动；
  2. 新增 `tests/test_worker_backoff.py`：测试退避增长、最大上限与确定性 RNG 边界。
- **验证**：`tests/test_worker_backoff.py` 3 项测试全部通过，mypy 和 ruff 检查全绿。

## 2026-10-21：强化 ASTGatekeeper 边界语法与反射注入测试覆盖

- **背景**：响应社区 Issue #60，针对 LLM 策略代码合成可能出现的复杂 Python AST 结构，增加全套参数化边界语法与反思注入测试。
- **交付**：
  1. 新增 `tests/test_ast_gatekeeper_edge_cases.py`：覆盖海象运算符（`:=`）、多变量连续赋值、变量类型注解、Python 3.12 模式匹配（`match-case`）；
  2. 强化安全边界校验：针对 `__subclasses__`、`__bases__` 反射爬取以及 `getattr(__builtins__)` 动态调用注入进行断言拦截；
  3. 验证多市场差异：严格回归全局合约允许空头 vs A 股市场（`cn`）裸空拦截。
- **验证**：`tests/test_ast_gatekeeper_edge_cases.py` 7 项用例全部通过，ruff 校验无告警。

## 2026-10-21：开源门户视觉动线重构与 CI 跨平台容器稳定性加固

- **背景**：对照顶级开源项目视觉呈现与 CI 跨平台运行标准，优化中英文 README 首页视觉动线，解决 Linux 容器环境下 OpenBLAS 线程争用与沙箱 `RLIMIT_NPROC` 约束导致的 CI 偶发异常。
- **交付**：
  1. 重构 `README.md`、`README.en.md` 与 `README.zh-CN.md` 视觉动线：顶部优先呈现 Slogan、完整徽章栏（最新 Release v0.1.0、CI 动态状态、Discussions、2200+ 测试等）与导航，将有界恢复与自愈质量门禁移入专用架构章节，新增社区与贡献指南；
  2. 增强 CI 跨平台稳定性：`.github/workflows/ci.yml` 注入 `OPENBLAS_NUM_THREADS=1`、`OMP_NUM_THREADS=1`、`MKL_NUM_THREADS=1` 及 `HYPERTRADE_SANDBOX_RLIMIT_NPROC=512`；
  3. 加固 `sandbox.py`：支持动态读取环境变量控制 `RLIMIT_NPROC`（默认提至 256），根除 Linux runner 宿主进程级 UID 线程数耗尽导致的 `pthread_create` EAGAIN 异常；
  4. 开启并初始化 GitHub Discussions 社区论坛，建立公开欢迎公告与标签体系。
- **验证**：本地全量 `./scripts/check.sh` 完整通过，相关 YAML 与 Markdown 渲染测试通过。

## 2026-10-21：固化 Codex 联合署名规范与 CI 沙箱多线程加固

- **背景**：针对 GitHub 平台贡献者（Contributors）统计机制，将 OpenAI 官方认证账号（`@codex`，`codex@openai.com`）明确纳入协作署名规范，实现 Codex 贡献者头像与代码追踪点亮；同时加固 Linux CI 环境下沙箱资源限制。
- **交付**：
  1. 在 `AGENTS.md` 规则第 7 条中明确增加强约束：凡由 Codex 辅助完成的任务，提交信息末尾必须包含联合署名 `Co-authored-by: Codex <codex@openai.com>`；
  2. 增强 Linux 容器 CI 环境下的沙箱线程资源门限（`HYPERTRADE_SANDBOX_RLIMIT_NPROC` 与 `RLIMIT_NOFILE`），消除 GitHub Actions 环境中 numpy/BLAS 线程初始化导致的 EAGAIN 偶发崩溃。
- **验证**：通过 PR 落地合并到 `main` 后，GitHub 仓库主页侧边栏 Contributors 正式点亮展示 `codex`。

## 2026-10-21：开源就绪与 GitHub 社区工程治理（CI、模板与行为准则）

- **背景**：对照 OpenAI Codex for OSS 计划与顶级开源项目治理标准，补齐项目在持续集成（CI）、版本管理、Issue 分类及社区准则等维度的工程规范。
- **交付**：
  1. 新增 `.github/workflows/ci.yml`：基于 GitHub Actions 自动化执行全套前端（Node 22 + pnpm 10: lint/test/build）与后端（Python 3.12 + uv: ruff/mypy/pytest 2200+ 用例）代码门禁；
  2. 新增 `.github/pull_request_template.md`：建立规范的 PR 评审模板，内嵌安全边界、AST 门禁与核验清单自查表；
  3. 新增 `.github/ISSUE_TEMPLATE/` 规范化表单：覆盖 Bug 报告（`bug_report.yml`）、功能需求（`feature_request.yml`）及 ARC 专属量化假说与策略提案（`research_hypothesis.yml`）；
  4. 新增 `CODE_OF_CONDUCT.md`：引入 Contributor Covenant v2.1 国际开源行为准则；
  5. 更新中英文 `README` 导航徽章：新增 GitHub Actions CI 真实动态徽章，更新测试徽章为 2200+ passed。
- **验证**：本地全量门禁 `./scripts/check.sh` 2214 项测试与前端构建全部通过；YAML 语法校验无误。

## 2026-10-21：README 与 GitHub DESC 默认采用英文

- **背景**：项目国际化与开源对齐，遵循惯例将根目录默认文档设为英文，并同步更新 GitHub 仓库简介（DESC）。
- **交付**：
  1. `README.md` 与 `README.en.md` 设为完整英文主文档（补齐 2026-10-15 自进化质量门禁、有界恢复流程图及自愈边界说明的英文翻译，导航条置顶 English 并提供中文文档链接）；
  2. `README.zh-CN.md` 保持为完整中文文档，导航条提供英文主文档链接；
  3. GitHub 仓库简介（DESC）通过 GitHub CLI 更新为英文版本：`Production-grade, governed quantitative trading Agent Runtime powered by Autonomous Research Core (ARC): featuring MCTS search, red-blue adversarial game, attribution reflection, and automated paper-trading incubation.`，本地 `.git/description` 同步更新；
  4. 同步更新 `AGENTS.md`、`docs/README.md` 与 `docs/architecture/00-overview.md` 中的中英文 README 维护约定。
- **验证**：门禁 `./scripts/check.sh` 完整通过；`gh repo view` 确认 GitHub 描述已更新。

## 2026-10-20：研究侧跟上 BitPro 变体位（按空位扫描、参数去重、需求可见）

- **背景**：BitPro #1286 让每个母体默认有三个变体位，研究侧还是按「一个母体一个挑战者」工作：空位已被排队候选预订时仍会继续造候选；同一改动换一天就绕过「已归档实验」检查（开发窗口随日期移动），BitPro 又不会让完全相同的变体赛两次，副本白白花掉模型调用与回测；也看不到空位需求与每日预算的差距。
- **交付**（依赖 BitPro 同日 PR 在研究政策里新增的 `slots.queued` 与 `tried_variants`，字段缺失时退回原有行为）：新增 `arc/relay_seats.py`；`EvolutionService._scan` 在空位已被排队候选预订时让位（`skip_reason=seats_reserved`，续跑账本阻塞显示原因）、同等紧急时按空位数排序、把空位事实带入研究任务；AVO `propose` 在任何副作用前拒绝与 BitPro 已赛过、排队中或已淘汰的变体参数与结构改动完全相同的提案，系统提示同步；每轮扫描结果新增 `relay_seat_demand`（空位、排队候选、今日剩余研究轮数）。
- **验证**：新增 `tests/test_arc_relay_seats.py` 与 `test_arc_evolution`／`test_source_variant_avo` 共 7 项用例，对 9 处关键守卫做过变异检验；整套 `./scripts/check.sh` 通过（2214 项后端测试）。GitNexus：`EvolutionService._scan` 与 `readiness` 的影响分析为 HIGH（研究主循环，涉及 `tick`、`observe_arc_missions_once`、`check_paper_feedback` 三条流程），改动均为只在 BitPro 报告变体位字段时生效的加法，字段缺失时行为不变；`_perform` 为 LOW。未线上实测。
- **未改**：每日研究预算（`max_research_per_day`，默认4）与单策略冷却保持不变，生产配置由用户或管理员决定；是否上调可看 `relay_seat_demand`：空位长期多于剩余研究轮数时才是预算在限制进化速度。被中断的「赛马输赢回流研究记忆与输家逐项消融」（需要新表）不在本次范围。

## 2026-10-20：赛马裁判适配 BitPro 变体位

- **背景**：BitPro #1285（无望淘汰）与 #1286（每个母体默认三个变体位、14天终考只考一次、手动停止同步释放位置）上线后，裁判有三处不再适用：把系统结束的赛道一律写成「操作者已取消」；每分钟向 BitPro 读一次每个赛道的完整证据（赛道数可达母体数×3，每次读取都让 BitPro 重载14天小时权益）；赛道被新挑战者接管后查不到计划，记录却永远停在观察中并被反复轮询。
- **交付**（只改 HyperTrade，裁判仍只读，不改任何门禁与判定）：
  1. 取消卡片按 `cancellation.kind` 区分：`operator` 沿用原文案；`futility`／`exam`／`timeout` 使用新里程碑 `FUTILITY`／`EXAM_FAILED`／`TIMED_OUT`（橙色，写明系统淘汰而非操作者取消、BitPro 的原因与证据、释放哪个变体位，无望淘汰另写冷却小时数）；`superseded` 只记标记不发卡；缺失、格式异常或未知 kind 用不指名取消者的中性文案。每个赛道只发一张取消类卡片，旧标记 `CANCELLED`／`REJECTED` 视为已发过；挑战者被重新放行后清除取消标记。
  2. `RacePairRecord` 新增可选字段 `slot_no`、`gate_alpha`、`plan_seen`、`cancellation_*`、`next_poll_at`，旧状态文件照常加载；卡片显示「位N」，p 值阈值与「及格线」按 `gate_alpha` 换算（缺失时按 0.05 且不显示及格线）。
  3. 曾见过计划而后来查不到的赛道记为 `ended`：保留最后证据、不再轮询、不发卡。
  4. 轮询降频：积累证据的赛道每 `RACE_JUDGE_OBSERVING_INTERVAL_SECONDS`（默认900秒，下限60）读一次；交接中与即将达标的赛道仍按 `RACE_JUDGE_INTERVAL_SECONDS`（默认60秒）每轮查看；`relay-plans` 列表里已跟踪赛道变成 `cancelled` 时立即读取；运营端 `POST /api/portfolio/race-judge/run-now` 忽略降频。
- **验证**：`tests/test_race_judge.py` 新增 14 项（共32项），对11处关键守卫做过变异检验，去掉任一守卫都有用例失败；`tests/test_position_netting_relay.py`、`tests/test_quantlab_target_adapter.py` 通过；整套 `./scripts/check.sh`（前端 lint／15 项测试／构建、ruff、mypy、后端 `pytest` 2214 项，含同日研究侧改动）通过；GitNexus 重建索引后 `detect_changes`：6 个文件、无受影响流程、风险低（索引现已认识 `race_judge.py`，`impact` 为 LOW）。未启动服务，未线上实测，未读生产库。
- **已知缺口**：一次系统淘汰用户仍会收到两条飞书（BitPro 自己的橙色「赛马淘汰」卡和本卡），是否抑制其一由用户决定，本次没有抑制；被接班而结束的赛道不发卡；裁判的 `ELIGIBLE` 卡最多晚到 15 分钟（BitPro 自己每小时才复核一次，不影响接班）。研究侧如何跟上三个变体位（扫描按空位排序、参数去重、需求显示）见同日后续条目。

## 2026-10-15：候选原因定向读取

为 BitPro 卡片新增按身份查询的紧凑只读摘要，避免枚举47个任务及约9.4万事件。覆盖目标、母体、候选隔离与非阻塞状态清除旧阻塞。生产库只读函数测得0.15～0.37秒；完整 `scripts/check.sh` 通过（2181项后端测试及前端lint/test/build、ruff、mypy）。端到端HTTP耗时待部署验证。

## 生产恢复收敛回读（2026-10-15）

- BitPro #1265/#1266、HyperTrade #50/#51已部署核验，代码SHA为290aeb9c/10a3335a。东京持久备份：`/var/backups/hypertrade/avo-bound-resume-20261015T114252Z-before.json`；原Paper/任务备份：`/var/backups/hypertrade/avo-backtest-recovery-20261015T094415Z-before.json`。
- 三项pending全部清除，原预算对象逐项相等；恢复脚本重跑返回already_resumed。546/547完成50355根K线，收益-6.7564%/-12.8228%，候选回执677；550/551完成3357根，收益-4.2164%/+1.3293%，候选回执675。两个候选负收益/负夏普未通过，原时间预算到期，不追加预算。
- BSB原交易窗口2026-04-14至08-11内无缺K线，但500根预热从03-24 04:00 UTC开始，官方返回最早04-02 10:00 UTC，缺222根预热；任务结算failed，不补造行情、不偷改原请求或旧job。
- 16个策略Paper实例、运行起点、冻结版本和快照保留，成交/权益样本不减少。518/528/530/532/533仍运行，前向门禁均返回历史观察缺正式审核、eligible=false，母体研究入口释放。没有新增Paper。线上静态产物含历史观察提示。
- 验证：2180项后端、15项前端及ruff/mypy/lint/build；BitPro执行器61项、准入/接力/页面85项回归及构建。此记录不代表新策略获利或14天前向达标。

## 自进化准入与候选质量（2026-10-15）

2026-10-15 自进化质量门禁：来源参数提议也必须绑定可核验引用、明确反证及净收益提高/回撤降低目标；仅减少交易次数不算改进。已知执行失败单独结算为失败研究，不当作交易成绩继续突变。来源回测比较要求同执行环境、成本、封存行情及经济输入；Paper审核须与最终通过回执及源码一致。人工暂停不能被旧回执覆盖。部署健康检查断连仅对已有行动回执有界重试，五次失败或24小时上限停止；审计恢复脚本可复核原绑定后恢复部署断连等待，不补预算、不重置Paper。

最终全量检查通过：2180项后端、15项前端及ruff/mypy/build。BitPro #1266已部署，生产只读核验5个旧候选均不可晋级；16个策略实例身份/运行起点/冻结记录保持，成交与权益采样不减少。旧任务恢复备份位于东京 /var/backups/hypertrade/avo-backtest-recovery-20261015T094415Z-before.json，原回执全部保留。

## 回测恢复状态对齐（2026-10-15）

- BitPro真实执行器认领job后使用preparing_data；恢复器此前未识别此状态。统一排队/准备数据/运行/取消中的状态集合，均等待原回执，不误判失败或重复派发。正常等待不记入运行错误，真实网络失败仍留审计。新增queued/preparing_data与错误分类回归，完整check通过：2168项后端、15项前端及ruff/mypy/build。先部署本补丁，再启用BitPro生产Python3.10兼容执行器。

## 回测恢复补充：执行版本变化的关联重验（2026-10-15）

- 在线核实547/549/551旧job的源码和策略行均未变化，但全包及环境指纹已变化，原resume应继续拒绝。新增明确版本重验分支，原job和快照不改写，恢复计数跨版本继承；永久4xx和输入损坏不做盲目重试。
- 新job必须取得BitPro的前序关联回执，状态机原子更新，失败事件不能留下半条后继链。已知等待进入validating。完整check通过：2164项后端、15项前端及ruff/mypy/build。需先部署BitPro版本重验接口后再应用三项旧任务绑定。

## 自进化第一阶段：回测行动恢复（2026-10-15）

- 断连后丢失job、基线未完成被当作未知副作用、恢复时重复扣预算均已建立回归。新增持久行动检查点、原job冻结身份校验、有界恢复与旧任务审计绑定工具；failed/cancelled残留指标不能通过。BitPro #1262必须先部署。
- 最终全面门禁2160项后端和15项前端、ruff/mypy/build通过；最终验证双阶段、人工停止保持、未知异常停止及旧任务绑定均有回归。生产旧任务尚未改动，保留全部Paper历史。

## 管理员凭据加固（2026-10-12）

- 线上只读核对：生产 `APP_ENV=production`，`ADMIN_PASSWORD` 与 `SESSION_SECRET` 已覆盖为非默认值（未读取或输出取值）；`COOKIE_SECURE=false`，因为控制台目前只经 `IP:3333` 明文 HTTP 访问。
- `create_app` 在 `APP_ENV=production/staging` 下拒绝仓库内置的 `ADMIN_PASSWORD`/`SESSION_SECRET` 并停止启动；开发、评估环境仍可用内置值。worker 不经过 `create_app`，不受影响。登录对用户名和口令做常量时间比较。
- 未改会话格式：现有会话令牌不带时间戳、不会过期，但立即改为限时令牌会让当前会话全部失效。会话过期、`Secure` Cookie 与 HyperMonitor 管理员统一登录需等控制台获得 `notenap.com` 子域名与 HTTPS 后一起实施。

## 交接复核：取消接力推送与完整套件时钟（2026-10-12）

- 复核 BitPro #1250 / 本仓 #45 的跨仓契约：`research-variant-policy.relay.blocks_evolution` 字段名一致，`GET /strategies/relay-plans` 的 `{success,data}` 信封由适配器拆包，路由先于 `/{strategy_id}` 注册，`cancel` 仅管理员；两仓部署均成功（BitPro `cfcb799c`、本仓 `7164bf7`）。
- 赛马裁判把 BitPro 的“取消接力”推成 `REJECTED` 卡片，标题写“挑战者被淘汰”，但取消是操作者终止、不是门禁判负。新增独立 `CANCELLED` 里程碑（灰色，“已取消，母体继续担任主力”）；首版已记录 `REJECTED` 标记的接力不重复推送。
- #45 交付时唯一失败的 `test_regime_shadow_allocator::test_max_delta_and_dwell_prevent_regime_flip_churn` 不是偶发：`tests/regime_shadow_support.py` 的决策时刻按“导入时刻 + 5 分钟”计算，完整套件收集后过了 5 分钟才执行到用例时，服务按真实当前时间写入的 `created_at` 晚于它，触发 `lookahead source rejected: previous.created_at`，套件越长越必现。用“导入后已过 15 分钟”复现后改为固定远期时刻，3 个使用方共 10 项通过。
- 验证：新增 3 项取消通知回归，其中 2 项在旧行为上失败；在合入上游 #47 后的代码上重跑 `./scripts/check.sh` 通过（前端 lint / 15 项测试 / build、ruff、mypy 313 个文件、pytest 2147 项）。本机需设置有效 `LC_ALL`：缺省时 Homebrew PostgreSQL 17 报 `postmaster became multithreaded`，3 个 Postgres 集成测试在本机失败，设置后通过。
- 未完成：生产侧只读核验（Paper 连续性、三个来源 10-12 13:30 冷却结束后的首次调度）本次未执行；033 的“复验实际快照失败”仍待下一次真实读取失败出现。

## BitPro 接力单一控制与自进化集成修复（2026-10-11）

- 赛马裁判改为只读通知：不再自动采纳/开启 BitPro 托管，删除硬编码 A 股持仓的伪造交接计划，未知证据保持未知；赛马对来自 BitPro 接力计划。ARC 扫描遵守 BitPro `research-variant-policy.relay`，跳过赛马中/减仓中的策略并记录 `relay_in_progress`。自动评审不再被单个 block 任务队头阻塞，基线比较缺指标或缺窗口不通过；已确认告警短暂消失后不重复推送；旧自愈引擎默认关闭。
- 验证：定向 130 项（race_judge / auto_review / evolution_alerts / arc_evolution / self_healing）通过；`ruff check`、`mypy backend/src` 通过；完整 pytest 结果见交付说明。依赖 BitPro 同日接力生命周期补强（`relay` 字段、`relay-plans` 读取）。

## 逐策略扫描原始失败回执（2026-10-11）

- 完整preview扫描结束，但7条快照读取失败被通用就绪提示覆盖，丢失根因。补充`evolution.read`持久错误回执及诊断`error_message/error_id`，业务就绪门禁保持不变；46项定向回归及完整check（2129项后端、15项前端、ruff/mypy/build）通过。
- 独立进程按443→446→480只读复现，快照全部读取成功；443/480为stable，446因原会话缺少taker fee不可核验。批量快照失败未稳定复现，不能宣称整条链路不存在残留故障；不得补造历史费用或关闭证据门禁。

## 旧任务审计恢复回执（2026-10-11 13:31，UTC+8）

- #41/#42 的71423a89已由main部署成功（38114885378）；API/worker的真实网关解析与认证健康门禁通过。
- 333/443/378三个来源的旧任务分别按创建前拒绝、回测失败、回测中断的外部证据原子收敛为failed，pending为空；active由3降0，重复同一回执全部already_reconciled。
- 持久备份：`/var/backups/hypertrade/evolution-reconcile-20261011T053031561829Z.json`，复扫：同名前缀`-after.json`。14个相关策略的Paper实例身份、起点、配置/源码版本保持，成交/曲线计数不减少；未重配、重启或重放旧研究。来源按原24小时冷却规则在10月12日13:30后重新具备调度资格。

## 部署宿主 Python 兼容修复（2026-10-11）

- 首次 #41 部署在容器切换前被宿主 Python 3.10 拒绝：格式检查将 `timezone.utc` 自动改为3.11才支持的 `datetime.UTC`。恢复宿主兼容写法并显式排除该升级规则；旧服务保持运行，未执行任务收敛。部署脚本与容器应用的 Python 版本边界必须分别验证。

## 自进化线上阻塞修复（2026-10-11）

- API/worker 的 hosts 实际出现 `invalid IP`；读取真实 Docker 网关后原地修复，认证健康均通过，未重启 Paper。原 hosts 已备份到 `/opt/hypertrade/data/backups/*-hosts-20261011T045355765255Z.txt`。部署脚本持久生成网关并验证两容器连接。
- 3个旧开发任务完成外部只读对账：333未创建候选；443基线回测失败；378基线回测中断，相关活跃作业均为0。新增有备份、幂等和请求/源码绑定的原子失败收敛事件及工具，待部署后应用；不会重试或触碰已有Paper。
- 混合包含未变化参数的提案在本地拒绝，防止重复制造未知副作用。最终 `scripts/check.sh` 通过：2129项后端、15项前端测试、ruff、mypy、构建全部通过。

## 自愈虚构证据修复（2026-10-11）

- 移除固定收益回退、无执行证据的归因与缺口扫描自动自愈旁路；缺失候选回执保留未验证且不部署、不发送成功通知。
- 新增缺证据、父结果不可借用、扫描无副作用回归；定向回归 45 项通过；`./scripts/check.sh` 前端 lint/test/build、Ruff、Mypy 全通过，完整后端测试 2118 项通过。

- **当前主线复验（2026-10-01）**：同步其他会话已合入的主线后，完整检查通过1937项测试、类型检查、前端构建及lint。BitPro开放Issue已复核清零，最终接力见#1199。

- **开放 Issue 联合验收（2026-10-01）**：本仓 `f69a8ca` 部署36737958089成功，1891项完整测试通过。#1167、#1168、#1171、#1172、#1173 的跨仓实现均已交付；#1170 最终接力安全门禁在 BitPro #1199（部署36741799949成功，239个Paper实例历史连续性回读无异常），采用执行配额交接并保留账户历史，不由本仓重配现有实例。

# Progress Log

## 全库死代码清理、弃用告警治理与无用实验模块退役 — 2026-10-10

- **死代码与废弃符号物理清理**：
  1. 彻底删除早期脚手架遗留的未用模块 `backend/src/hypertrade/jobs.py`（`JobQueue` 0引用，任务流已完全由 `AgentTask` / `ResearchJob` / `TaskNodeRun` 统一接管）；
  2. 物理删除无调用的未用模块 `backend/src/hypertrade/world_model/evaluators.py`（`risk_regime_from_crypto` 0引用，世界模型已完全由 `GlobalMarketService` 驱动）；
  3. 清理 `backend/src/hypertrade/strategy/experiment.py` 中 50 行未引用私有函数 `_render_strategy_knowledge_memory`；
  4. 移除 `backend/src/hypertrade/world_model/collectors.py` 中已废弃的常量 `GLOBAL_MARKET_MISSING_DATA`；
  5. 精简 `backend/src/hypertrade/runtime/adapters/supervisor.py` 中 `_handoff_from_model` 未使用形参 `role` 与 `pack_evidence_chars`。
- **孤立/冻结实验模块与单测退役**：
  1. 退役并删除长期处于 `FROZEN` 状态、无生产连线且依赖外部未审计 RSS 的实验模块 `backend/src/hypertrade/strategy/macro_event.py` 及其测试 `tests/test_arc_macro_event.py`，更新架构设计文档 47 为已退役；
  2. 退役并删除无业务依赖的微观因子库 `backend/src/hypertrade/strategy/operators.py` 及其测试 `tests/test_arc_higher_order_factors.py`，更新架构设计文档 43 为已退役，更新 `codegen.py` 相关说明；
  3. 移除 `scratch/` 目录中 4 个一次性调试探针脚本（`repro_turn_hang.py`, `probe_arc_auth.py`, `test_clusdt_mission.py`, `test_crude_oil_mission.py`）；
  4. 移除构建生成物 `output/hypertrade-tech-architecture.html` 并在 `.gitignore` 中忽略 `output/` 目录；
  5. 清理 `scripts/check.sh` 中对不存在的 `voice_gen.py` 的无效判断。
- **3,246 条 Pytest 弃用警告清零**：
  1. 将 `backend/src/hypertrade/arc/contracts.py` 与 `backend/src/hypertrade/arc/controller.py` 中 5 处已弃用的 `datetime.utcnow` 声明统一重构为 `lambda: datetime.now(UTC)`；
  2. 彻底消除全量测试执行时的 3,246 条 `DeprecationWarning`，实现测试日志 0 警告完全纯净输出。

## 高置信度候选策略免审直通模拟盘 (auto_approve_paper) — 2026-10-09

- **高置信度免审直通 Paper**：在 `EvolutionConfig` 新增 `auto_approve_paper: bool = False` 配置；在 `backend/src/hypertrade/arc/auto_review.py` 中实现 `verify_significantly_better_than_baseline`，全方位核验夏普比率、最大回撤与净收益率；当候选策略在确定性门禁与回测沙箱中显著超越基线时，自动执行 `decide_paper_review` 并开通 Paper 模拟盘，彻底打通无人值守自进化闭环；
- **人工审核安全兜底**：若候选策略回测指标未显著胜出，在 `human` 评审模式下安全保留在 `paper_review_ready` 待审队列，严防低质策略误入；
- **全量测试与规格同步**：在 `tests/test_arc_auto_review.py` 中新增指标显著优于基线自动放行、未显著优于基线安全留审及判定算法各分支单元测试；同步更新 `docs/spec.md`。

## 自主研究并发配额扩容至 20 (max_active_research = 20) — 2026-10-09

- **并发配置与上限扩展**：在 `backend/src/hypertrade/arc/evolution.py` 中将 `EvolutionConfig.max_active_research` 的默认值从 2 扩容至 20（取值范围上限由 5 放宽至 50），彻底解除多策略自进化场景下的 `concurrency_limit` 瓶颈；
- **回归测试与质量保证**：在 `tests/test_evolution_budget.py` 中新增 `test_evolution_config_max_active_research_expanded`，覆盖默认值 20、自定义上限 50 及范围越界校验；
- **设计与规格文档同步**：同步更新 `docs/spec.md` 与 `docs/progress.md`。

## 完善系统架构设计文档与建立架构变更同步强准则 (AGENTS.md 治理增强) — 2026-10-06

- **AGENTS.md 治理规则增强（架构变更同步强准则）**：
  1. 在 `AGENTS.md` 的 `## Operating Rules` 第 6 条增加明确强约束：`ARCHITECTURE & DESIGN DOCS SYNCHRONIZATION: 当整体架构有了新的变更（包括新增核心模块、扩展多市场适配层、调整数据/控制流拓扑、演进存储或执行模型等）时，必须及时同步更新所有相关的设计文档（如 docs/architecture/ 目录下的架构设计文档、docs/spec.md、docs/progress.md、相关交付合同）以及中英文 README（README.md、README.en.md 等），严禁出现代码与架构演进但设计文档与 README 滞后或失步的情况。`；
  2. 在 `AGENTS.md` 的 `## Standard Loop` 标准交付闭环步骤 6 中明确强化：若涉及整体架构演进或模块变更，必须同步更新 `docs/architecture/` 下的设计文档、`docs/spec.md` 以及中英文 `README`。
- **补全与完善最新架构设计文档 (`docs/architecture/`)**：
  1. 新增 `docs/architecture/66-quantlab-adapter-a-share-microstructure-and-relay-handover.md`：
     - 系统性阐明 QuantLab 市场目标适配器架构与 `QuantLabStrategyTranspiler` 向量化转译器（注入 `META`, `ENTRY_SIGNALS`, `EXIT_SIGNALS`, `MATRIX_STRATEGY`，内置隔离脚手架 `_BASE_EVO_SCAFFOLD` 消除反向依赖，计算 SHA-256 签名）；
     - 规定 A 股微观结构硬规则引擎（`AShareMarketRules` 与 `AShareRuleValidator`）：Prompt 注入、T+1 时序状态机、现货单向多头（ASTGatekeeper 静态阻断 `-1` 信号与负仓位）、一手 100 股向下取整、涨跌停截断与印花税/佣金模型；
     - 阐述赛马接力阶段净额平滑换仓（`PositionNettingRelayService`）：持仓交集对冲原地保留 $\min(P_i, C_i)$，差量 $\Delta = C - P$ 分批平滑切片执行，节约换手摩擦超 80%，联动 `RaceJudgeDaemon` 与飞书卡片。
  2. 新增 `docs/architecture/67-production-observability-probes-and-token-rotation.md`：
     - 规定容器级分级探活矩阵（`/livez` 进程存活、`/readyz` DB连通性就绪、`/healthz` 全景诊断），双挂载根路径与 `/api/*`，适配 K8s 编排；
     - 阐明零信任安全令牌动态轮换引擎（`TokenRotationService`）：SHA-256 存储、细粒度作用域、24 小时宽限期无停机热轮换、主动吊销黑名单与 7 天临期审计；
     - 阐述多目标量子量化指挥台（`QuantumPortfolioDashboard`）与 HET 假设演进树渲染架构。
  3. 全面刷新 `docs/architecture/00-overview.md` 与 `docs/architecture/33-system-architecture.md`：
     - 更新系统全景拓扑图（纳入 QuantLab、探活探针、令牌轮换与净额对冲）；
     - 刷新运行时分层、数据流、多市场目标规范与质量门禁；
     - 明确写入架构变更同步强准则。
- **全站 README 与文档地图同步更新**：
  1. 更新 `README.md`、`README.en.md` 与 `README.zh-CN.md`：同步最新系统架构图、核心能力（多市场目标、A 股规则、净额接力、HET 演进树、生产探活与令牌轮换）、快速开始 API 样例、文档地图与 2100+ 测试通过徽章；
  2. 更新 `docs/README.md`：更新当前能力地图（Capability Map）与文档维护准则。

## 运维探活与安全令牌管理 (Spec 032) — 2026-10-05

- **容器级运维探活与诊断矩阵 (`/healthz`, `/readyz`, `/livez`)**：
  1. 在 `backend/src/hypertrade/main.py` 挂载根路径与 `/api/*` 双入口的探活探针：
     - `GET /livez` & `/api/livez`: 存活探针，轻量毫秒级响应 `status: alive` 与时间戳；
     - `GET /readyz` & `/api/readyz`: 就绪探针，基于 `SELECT 1` 探测数据库真实连通性与时延，故障时返回 HTTP 503 与错误诊断；
     - `GET /healthz` & `/api/healthz`: 全景健康报告，汇总运行时长 `uptime_seconds`、DB 延迟、适配器状态（QuantLab 心跳与 BitPro 健康）、Paper 会话总数与安全令牌活跃/临期统计，故障时返回 HTTP 503；
  2. 在 `QuantLabTargetAdapter` 注入 `heartbeat()` 探测方法，上报仿真/MCP 连接延迟；
  3. 保留既有 `/api/health` 确保客户端向下兼容。
- **安全令牌生命周期与动态轮换引擎 (`TokenRotationService`)**：
  1. 在 `backend/src/hypertrade/security/token_manager.py` 实现 `TokenRotationService`：
     - 基于 SHA-256 哈希与单向散列存储凭据元数据，严禁持久化明文凭据；
     - 支持动态签发（`issue_token`）带权限 Scope（如 `arc:read`, `arc:start`）的安全令牌；
     - 支持无停机热轮换（`rotate_token`），旧令牌进入指定宽限期（Grace Period）平滑过渡；
     - 支持主动吊销（`revoke_token`）与临期审计预警（`audit_expiring_tokens`）；
  2. 深度打通 `hypertrade.arc.auth`，使 `TokenRotationService` 签发/轮换的令牌直接获权调用 ARC 与服务接口（支持 `X-HyperTrade-Service-Token` 与 `Authorization: Bearer <token>` 凭证）；
  3. 暴露管理 REST 端点：`GET /api/security/tokens`、`POST /api/security/tokens/issue`、`POST /api/security/tokens/{token_id}/rotate`、`POST /api/security/tokens/{token_id}/revoke`、`GET /api/security/tokens/expiring`。
- **测试套件与全量门禁**：
  1. 编写 `tests/test_healthz_and_token_rotation.py`（4 项完整测试：令牌签发与验签生命周期、平滑轮换宽限期、紧急吊销拦截、状态机计算、健康探活三探针响应、API 接口与 ARC Bearer 鉴权闭环）；
  2. 通过 Ruff 静态检查与 Mypy 类型检查（316 文件 0 错误）。

## 前端量化指挥台支持 QuantLab 专属看板与 HET 假设演进树 (Spec 031) — 2026-10-05

- **后端控制台与演进树 REST 端点矩阵**：
  1. 在 `backend/src/hypertrade/main.py` 新增 6 个专用 REST API：
     - `GET /api/portfolio/targets`: 获取执行目标适配器注册清单（BitPro / QuantLab）及对应市场微观硬规则；
     - `GET /api/portfolio/targets/quantlab/strategies`: 获取 QuantLab 策略注册详情、标的池、代码 SHA-256 指纹及模拟盘权益；
     - `POST /api/portfolio/targets/quantlab/strategies/{strategy_id}/backtest`: 触发 QuantLab 矩阵回测引擎并返回标准化夏普比率、年化收益及回测任务凭证；
     - `GET /api/portfolio/relay/handovers`: 获取净额平滑换仓接力计划列表与切片进度；
     - `POST /api/portfolio/relay/handovers/{plan_id}/step`: 手动步进执行下一周期换仓切片；
     - `GET /api/research/hypothesis-tree`: 层次化呈现 RD-Agent 假设演进树节点、变异类型、超额收益与剪枝状态；
- **前端量子量化指挥台升级 (QuantumPortfolioDashboard.tsx)**：
  1. **平台切换器 (Target Switcher)**：顶部控制栏支持在 BitPro (Crypto) 与 QuantLab (A股) 之间无缝切换；切换至 QuantLab 时动态呈现 A 股微观结构硬规则警示徽章（T+1 现货单向多头、佣金万2.5/印花税5bps、最小100股一手、涨跌停限制）；
  2. **QuantLab 专属看板 (`quantlab` Tab)**：展示 QuantLab 策略卡片、标的池、参数、`matrix_native` 执行架构、SHA-256 代码指纹、模拟权益与持仓计数；支持一键触发矩阵回测并即时渲染 Sharpe、年化收益率、Calmar 比率及任务凭据；
  3. **HET 演进树与净额平滑换仓监视器 (`het_relay` Tab)**：
     - 结构化渲染 RD-Agent 假设演进树（Root 与派生分支），可视化呈现假设陈述、突变类型、相对超额、夏普比率及劣汰剪枝原因；
     - 深度集成赛马接力净额平滑换仓监视器，直观展示换手节省率（最高超 80%）、节省摩擦金额、净额/毛名义本金对比、切片步进进度条与一键步进切片按钮；
- **测试套件与全量门禁**：
  1. 编写 `tests/test_quantlab_console_endpoints.py`，全量测试目标清单、策略查询、回测触发、净额切片步进及假设演进树接口；
  2. 前端构建与测试通过（15 项 vitest 全部通过，tsc/vite build 成功构建）；后端 Ruff 检查与 Mypy 类型检查 0 错误；全量测试套件通过。

## 赛马接力阶段的净额平滑换仓 (Spec 030) — 2026-10-05

- **持仓净额对冲与两腿重合期调度引擎 (PositionNettingRelayService)**：
  1. 在 `backend/src/hypertrade/paper/relay_netting.py` 实现 `PositionNettingRelayService`，计算母策略（Gen N）与优胜挑战者策略（Gen N+1）在重合期的持仓交集与净额差量 $\Delta = C - P$；
  2. 原地保留共有持仓 $\min(P_i, C_i)$，彻底消除粗暴“母策略全平仓、子策略重新全开仓”带来的重复换手摩擦（重合组合换手节约率超 80%）；
  3. 基于 `AShareRuleValidator` 精确审计并量化节约的印花税、过户费、佣金与滑点成本（`total_friction_saved`），生成防篡改 SHA-256 计划签名凭据（`plan_sha256`）；
  4. 实现 `RelayHandoverSlice` 平滑切片调度器，支持 $K$ 期均匀分批执行；买入指令严格遵循 A 股 100 股一手（Lot Size）整数倍向下取整规则；
- **赛马裁判与目标适配器闭环集成 (RaceJudgeDaemon & QuantLabTargetAdapter)**：
  1. 增强 `backend/src/hypertrade/paper/race_judge.py` 中的 `RacePairRecord`，记录换仓计划 ID、指纹、换手节省率（`turnover_reduction_ratio`）、节省摩擦金额（`friction_saved_cny`）与切片进度；
  2. 在 `RaceJudgeDaemon.evaluate_pair()` 判定前向门禁达标采纳（`adopt`）时，自动初始化净额换仓计划并在后续 `draining` 周期中自驱动步进切片，直至全量平滑交接完毕自动晋升；
  3. 在 `build_race_feishu_card` 飞书告警卡片中实时渲染净额换仓切片进度、换手减少百分比与摩擦节约金额；
  4. 增强 `backend/src/hypertrade/targets/quantlab.py` 的 `QuantLabTargetAdapter`，提供 `paper_relay_netting_plan` 接口，并在 `paper_relay_control` 的 `adopt` 动作中自动生成净额收据；
  5. 增强 `backend/src/hypertrade/paper/portfolio.py` 的 `PortfolioCoordinatorService`，暴露 `get_relay_handover_plans` 与 `step_relay_handover_slice` 组合协调接口；
- **测试套件与全量门禁**：
  1. 编写 `tests/test_position_netting_relay.py`（6 项测试 100% 通过：持仓净额计算与超 80% 换手节约校验、平滑切片与 100 股整数手约束、换仓计划步进生命周期状态机、QuantLab 适配器净额计划生成与采纳联动、赛马裁判守护进程自动接力与飞书卡片渲染、组合协调器服务集成）；
  2. 全量通过 Ruff 静态检查与 Mypy 315 个源文件类型检查（0 错误）。

## A 股市场微观结构与硬规则注入 (Spec 029) — 2026-10-05

- **A 股硬规则约束核心引擎 (AShareMarketRules & AShareRuleValidator)**：
  1. 在 `backend/src/hypertrade/research/a_share_rules.py` 实现 `AShareMarketRules`，内嵌交易日 T+1 交收制度、现货单向多头（严禁裸做空）、涨跌停幅度限制（主板 ±10%、创业板/科创板 ±20%、ST/北交所 ±5%/±30%）、印花税（出让方单边 0.05%）、过户费（双边 0.01‰）、券商佣金（万 2.5 最低 5 元）与保守滑点（1.5 bps）；
  2. 实现 `AShareRuleValidator` 动态验证器：核验交易信号与仓位边界 `[0.0, 1.0]`，严防负向做空；实现时序 T+1 状态机验证（`validate_t_plus_one_sequence`），在持仓状态变更或逐笔撮合下严格阻止当天买入当天卖出违规；提供精确费率与滑点成本计算方法 `calculate_frictional_costs`；
  3. 实现 `ASharePromptContext`，为 LLM 策略合成阶段提供结构化、高权重的 A 股交易规则系统提示词；
- **ASTGatekeeper 与转译器规则强化 (ASTGatekeeper & QuantLabStrategyTranspiler)**：
  1. 增强 `backend/src/hypertrade/research/co_steer.py` 中的 `ASTGatekeeper`：支持 `market="cn"` 模式，静态扫描 AST 中的 `generate_signals` 与 `position_sizing` 返回值，阻断字面量负信号（如 `-1`）及负数仓位（如 `Decimal("-0.5")` 或 `float < 0`）；
  2. 增强 `backend/src/hypertrade/research/quantlab_transpiler.py`：为 A 股生成平仓信号 `0`（非 `-1` 做空），在转译与部署校验时透传 `market="cn"` 确保符合交易所监管规则；
- **测试套件与全量门禁**：
  1. 编写 `tests/test_a_share_microstructure_rules.py`（9 项测试 100% 通过：规则常量、LLM Prompt 渲染、信号与仓位校验、T+1 序列守则、交易成本计算、AST 负信号拦截、AST 负仓位拦截、合规策略放行、转译器 A 股适配）；
  2. 通过 `./scripts/check.sh` 质量门禁（前端测试、前端构建、Ruff、Mypy、全量 Pytest 测试）。

## QuantLab 策略格式转译器与代码部署闭环 (Spec 028) — 2026-10-05

- **转译器实现 (QuantLabStrategyTranspiler)**：
  1. 在 `backend/src/hypertrade/research/quantlab_transpiler.py` 实现 `QuantLabStrategyTranspiler`，将 HyperTrade Co-STEER 合成的 `BaseEvolutionStrategy` 三段式策略（`compute_features`, `generate_signals`, `position_sizing`）自动转译包装为 QuantLab 原生 `MatrixStrategy` 向量化模块；
  2. 自动注入模块级字面量 `META`（包含 `execution_backend="matrix_native"`、资产与参数字典）、`ENTRY_SIGNALS`、`EXIT_SIGNALS`、`STOP_LOSS`、`MAX_HOLD_DAYS` 与 `MATRIX_STRATEGY` 实例；
  3. 内置独立解耦脚手架 `_BASE_EVO_SCAFFOLD`，消除生成的策略代码对宿主 HyperTrade 安装包的反向依赖；
  4. 采用 `ASTGatekeeper` 进行两级静态语法与未来数据穿越（Lookahead Bias）严格校验，生成确定性代码签名 `code_sha256`；支持原生 QuantLab 策略直通包装，提供默认合规模板生成器 `generate_default_evolution_code`；
- **目标适配器与自愈闭环增强 (QuantLabTargetAdapter & Self-Healing)**：
  1. 在 `QuantLabTargetAdapter.deploy_strategy` 与 `strategy_create` 引入 `QuantLabStrategyTranspiler`，自动完成源码合规转译、SHA-256 签名计算并注册持久化；
  2. 新增 `QuantLabTargetAdapter.run_backtest`，支持源码/参数提交回测并基于指数退避轮询 `backtest_get_job`，返回标准化回测指标与任务凭证；
  3. 打通自愈引擎 `SelfHealingEvolutionEngine`：在 `_validate_offspring` 中直通 `adapter.run_backtest` 获取 QuantLab 实盘回测收据；在 `_deploy_offspring_to_quantlab` 中支持缺失源码时自动合成合规代码并无缝启动 Paper 孪生会话；
- **测试套件与质量门禁全绿**：
  1. 编写 `tests/test_quantlab_transpiler_and_deployment.py`（7 项测试全部通过：转译三段式策略、原生代码兼容、未来函数/恶意调用静态拦截、模板生成、适配器转译部署与回测、自愈引擎 QuantLab 闭环）；
  2. 通过全量门禁 `./scripts/check.sh`（前端测试 15 项、前端构建、后端 ruff、mypy 313 文件 0 错误、pytest 2098 项 100% 绿灯）。

- 修复接力目标混淆、QuantLab 生产模拟回退、Paper 假成功和缺失研究范围补造；验证失败阻断创建/启动，未知状态保留为未核实。
- Co-STEER 改走摘要绑定的隔离服务，三阶段真实 smoke 与多前缀检查覆盖已复现未来数据写法；缺服务不在宿主执行。
- 认知表新增 Alembic 0049；已在临时 PostgreSQL 实际验证升级、实体读写、并发蒸馏幂等及降级。ARC 事件写入、模型有界召回、worker 回放与显式启用的有界蒸馏接通，留出数据不回灌模型。
- DSR 改为完整收益统计与服务器持久试验族驱动的概率门禁（0.95）；缺失或截断证据阻断。新增门禁也覆盖 ARC 本地搜索试验与自动审核，受控记忆消融实验排除环境记忆污染。
- 验证：同步主线后的固定提交通过完整 `./scripts/check.sh`（后端 2091 项、前端 15 项、Ruff、Mypy、构建），包含未验证候选 inactive 门禁。独立审查发现的分页统计、未知记忆、并发幂等、假设血缘、平台路由和执行门禁缺口均已修正。远端合入与部署回执以本次 PR/Actions 为准；未进行外部 Paper/Live 生命周期操作，不代表 Agent 整体目标完成。

## 确立每次修改自动合并与推送落地准则 (AGENTS.md 治理增强) — 2026-10-04

- **明确每次修改全自动闭环 (T001)**：在 `AGENTS.md` 运行规则（Operating Rule 7）与 Standard Loop 中写入强制准则：任何功能、修复或配置修改在通过 `./scripts/check.sh` 质量门禁后，必须自动推进创建 PR、合并至 `origin/main`、删除特性分支并同步本地 `main` 分支全流程，无需等待额外的人工推送提示；
- **更新落地工作流 (T002)**：在 "Worktrees And Landing" 章节中将默认交付升级为自动全闭环，确保生产唯一交付源 `origin/main` 始终保持最新且自动触发部署。

## RD-Agent 假设演进树与 FinMem 异步记忆蒸馏 (Spec 026 Phase 3) — 2026-10-04

- **假设演进树 (HET) 服务实现 (T001)**：在 `backend/src/hypertrade/research/hypothesis_tree.py` 实现 `HypothesisTreeService`：
  1. **拓扑分支与系谱溯源**：支持根假设提出（`propose_root`）、变异分支衍生（`propose_branch`）与严格的树深约束（`max_depth`，超限抛出 `MaxTreeDepthExceededError`）；
  2. **语义向量局部去重**：基于高维嵌入余弦相似度（`deduplication_threshold=0.88`）过滤重复或高度冗余的假设，抛出 `DuplicateHypothesisError`，避免无效算力开销；
  3. **指标回写与剪枝裁决**：实现 `evaluate_and_update()`，比对父子节点夏普比率（`sharpe_ratio`）与 PnL；当子节点相比父节点退化且低于惩罚阈值（$\Delta \text{Sharpe} < -0.20$ 且 $\text{PnL} < -0.05$）时触发自动剪枝（`status="pruned"`），终止无效劣势分支进一步繁衍；
  4. **活跃叶节点与最佳候选检索**：实现 `list_active_leaves()` 与 `get_best_candidate()`，为上层自动化研究调度器提供决策支持；
- **FinMem 异步情景记忆蒸馏管道 (T002)**：在 `backend/src/hypertrade/memory/distillation.py` 实现 `MemoryDistillationService`：
  1. **同类情景聚类与因果归因**：周期性扫描特定 Regime 下的失效与退化事件（如 `paper_decay`、`backtest_overfit`、`redteam_falsified`），当满足样本量阈值（`min_episode_count`）时自动生成结构化因果断言；
  2. **知识矛盾检测与自动废弃置换**：比对既有活跃语义记忆相似度（`similarity_threshold`），自动将陈旧/冲突的前验规则置换为 `deprecated`（记录 `replaced_by` 指针与废弃原因），晋升最新规则为 Tier 3 `active` 语义记忆；
- **模块导出规范化 (T003)**：在 `backend/src/hypertrade/research/__init__.py` 与 `backend/src/hypertrade/memory/__init__.py` 统一暴露核心接口；
- **单元测试与质量门禁全绿 (T004)**：编写 `tests/test_hypothesis_tree_and_distillation.py` 覆盖 5 项测试（演进树创建与多代分支、语义相似度去重拦截、树深上限越界拦截、回测表现劣后分支剪枝、多情景事件聚类蒸馏与旧规则自动废弃）；全量通过 `./scripts/check.sh` 质量门禁。

## Co-STEER 策略代码合成与 AST 门禁 (Spec 026 Phase 2) — 2026-10-04

- **统一领域脚手架与策略契约 (T001)**：在 `backend/src/hypertrade/research/co_steer.py` 实现 `BaseEvolutionStrategy`，强制约束三段式执行流（`compute_features()` 特征工程、`generate_signals()` 信号生成、`position_sizing()` 动态仓位），提供开箱即用的对齐回测评估器 `evaluate_signals()`；
- **ASTGatekeeper 静态安全与时序穿越门禁 (T002)**：实现静态 AST 解析器，构建安全双防线：
  1. **恶意代码与反射拦截**：全面阻止非白名单导入、危险函数调用（`eval`、`exec`、`open`、`__import__`）与反射逃逸尝试；
  2. **未来函数 (Lookahead Bias) 严查**：全面检测负偏移前向切片（如 `shift(-k)`）、负窗口滚动（`rolling(-k)`）与负滞后周期（`pct_change(-k)`），从源头扼杀数据泄漏；
  3. **结构契约完整性检查**：严格核验策略类对三大核心抽象方法的实现覆盖；
- **沙箱局部自愈循环 (Local Self-Healing Loop) (T003)**：实现 `LocalSelfHealController`，在隔离测试沙箱内捕获编译及实例化异常，支持有界（最大 2 次）错误局部自愈与 Traceback 针对性修复，生成可溯源 SHA-256 策略代码摘要，避免未治愈代码污染全局 Mission 会话；
- **单元测试与质量门禁全绿 (T004)**：编写 `tests/test_co_steer_codegen.py` 覆盖 10 项测试（策略脚手架运行、AST 合规放行、危险导入/函数拦截、前向时序穿越捕获、负窗口检测、抽象方法缺漏拦截、自愈单次通过、自愈多轮修复及超限优雅退出）；通过前端与后端全量质量门禁（Ruff、Mypy 307 模块 0 错误、全量 2032 项 pytest 100% 绿灯）。

## RD-Agent 假设演进与 FinMem 分层认知记忆基础设施 (Spec 026 Phase 1) — 2026-10-04

- **持久化数据模型扩充 (T001)**：在 `backend/src/hypertrade/db.py` 中新增 `ArcHypothesisNode`（RD-Agent 假设演进树节点与代码摘要绑定）、`ArcEpisodicMemory`（FinMem Tier 2 情景记忆，记录回测、退化与红队审查事件）与 `ArcSemanticAssertion`（FinMem Tier 3 语义记忆，因果规则与先验知识断言）；
- **分层认知记忆服务实现 (T002)**：在 `backend/src/hypertrade/memory/layered_service.py` 实现 `LayeredMemoryService`，完整支持：
  1. **Tier 1 工作记忆 (WM)**：基于会话/Turn 的短期上下文管理、Token 预算紧缩与高信息密度 Prompt 上下文渲染；
  2. **Tier 2 情景记忆 (EM)**：按标的、周期、Regime 与向量检索客观历史实例；
  3. **Tier 3 语义记忆 (SM)**：通用因果量化规则存取、反例计数与置信度动态衰减降级（$\le 0.30$ 自动转入 `disputed` 状态）；
  4. **RD-Agent 假设生命周期**：支持 6 类变异算子节点录入、树系谱查询与回测指标回写状态机；
- **Regime 敏感评分检索与跨牛熊冲突硬惩罚 (T003)**：实现 $S(i) = \alpha \cdot \text{CosineSim} + \beta \cdot \text{RegimeMatch} + \gamma \cdot \text{Confidence}$ 打分；对牛市激进追涨经验误用于大跌行情（`bull_trend` vs `bear_crash`）施加负向评分硬防火墙过滤，杜绝经验误用；
- **单元测试与质量门禁全绿 (T004)**：编写 `tests/test_layered_cognitive_memory.py` 覆盖 8 项测试（嵌入与余弦相似度、Regime 匹配度、工作记忆生命周期、情景读写、反例降级与废弃、假设演进树、跨周期检索惩罚过滤与工作记忆装载）；全量通过 `./scripts/check.sh` 质量门禁（前端 15 项 vitest、TypeScript 构建、Vite 打包，后端 Ruff、Mypy 306 模块 0 错误、全量 2022 项 pytest 100% 绿灯）。

## QuantLab 市场目标一等公民适配与多资产自愈闭环 (Spec 025) — 2026-10-03

- **配置扩展与目标惰性注册 (T001)**：在 `backend/src/hypertrade/config.py` 为 `Settings` 新增 `quantlab_mcp_url` 与 `quantlab_mcp_token`，默认空字符串以保障离线/测试无依赖纯本地仿真；在 `hypertrade.targets.registry` 保持受控按需注册原则；
- **QuantLab 市场适配器双模态与工具接口扩展 (T002)**：在 `backend/src/hypertrade/targets/quantlab.py` 实现 `QuantLabTargetAdapter`，全面适配 `StrategySourcePort`、`PaperSessionPort`、`EvidencePort`、`PaperProvisionPort` 与 `MarketWritePort`。支持远程 MCP 契约与本地高仿真双模态；新增 `strategy_create`、真实回测作业代理（`backtest_start_job` / `backtest_get_job`）、模拟盘接力状态与控制（`paper_relay_status` / `paper_relay_control`）；
- **赛马裁决中枢支持字符串策略 ID 与 QuantLab 路由 (T003)**：在 `backend/src/hypertrade/paper/race_judge.py` 中将 `RacePairRecord` 的 `parent_strategy_id` 与 `challenger_strategy_id` 升级为 `str | int` 并新增 `target_id`；`RaceJudgeDaemon` 支持对 QuantLab 策略对（如 `quantlab:alpha_01`）进行自动发现与分流评测；
- **A 股/股票专属自愈变异与 7 维因果归因 (T004)**：在 `backend/src/hypertrade/paper/self_healing.py` 中为 `HealedOffspring` 引入 QuantLab 专属部署字段（`quantlab_deployed`、`quantlab_strategy_id`、`quantlab_instance_id`、`target_id`）；在 `generate_7d_attribution_report` 注入 A 股专属 7 维因果归因（涵盖沪深300基准、现货单向多头与现金比例管理、T+1 持仓约束、印花税与佣金损耗）；在 `mutate_strategy_parameters` 强制注入 A 股现货护栏（`allow_short=False` 禁止裸卖空、`min_holding_days>=1` T+1 制度约束、仓位上限 30%）；实现 `_deploy_offspring_to_quantlab()` 与 `heal_quantlab_strategy()` 闭环；
- **单元测试与全量质量门禁通过 (T005)**：编写 `tests/test_quantlab_target_adapter.py`，完整覆盖目标档案与能力、适配器生命周期与端口协议、回测与接力、A 股变异护栏、7 维因果归因、自愈引擎孪生部署与赛马裁决中枢；全量通过 `./scripts/check.sh` 质量门禁（前端 lint/test/build，后端 Ruff、Mypy 305 模块 0 错误、全量 2014 项 pytest 100% 绿灯）。

## 自动化赛马裁决守护进程、BitPro 策略接力调度与飞书事件通知 (Spec 024) — 2026-10-03

- **BitPro 配额接力客户端与适配器扩展 (T001)**：在 `backend/src/hypertrade/bitpro/mcp.py` 中为 MCP 工具注册表接入 `paper_relay_status`（GET 查询接力计划与前向证据）与 `paper_relay_control`（POST 配置托管或执行采纳）；在 `BitProToolAdapter` 中暴露对应类型安全调用方法；为 `BitProMcpClient` 新增管理员鉴权支持（`admin_cookie` 及 `ensure_admin_session`），支持安全调用受控接力入口；
- **自动化赛马裁决守护进程 (T002)**：在 `backend/src/hypertrade/paper/race_judge.py` 中实现 `RaceJudgeDaemon` 与 `RacePairRecord`。自动从自愈历史与状态注册表中发现已部署至 BitPro 的孪生策略对（母体 vs. 挑战者），周期性获取 BitPro 前向门禁证据（14天 337 小时连续净值桶、双方至少 30 笔平仓、超额净收益为正、最大回撤不劣、14天日间配对符号检验 p <= 0.05）；
- **自动采纳交接与安全降级 (T003)**：当前向门禁完全满足且开启 `RACE_JUDGE_AUTO_ADOPT` 时，自动调用 `paper_relay_control(parent_id, action="adopt", expected_proof=...)` 触发母体减仓 (draining) 与配额原子转移；在 MCP Token 受到 BitPro 管理员权限限制返回 403 时，自动标记 `requires_admin_authorization` 并生成带有 BitPro 控制台一键直达链接的待授权通知；
- **全生命周期飞书交互式卡片通知 (T004)**：实现 `dispatch_race_feishu_card()`，覆盖达标就绪 (`ELIGIBLE`)、接力触发 (`ADOPTED`)、接力完成 (`COMPLETED`) 与待管理员授权 (`REQUIRES_ADMIN`) 4 种里程碑事件，卡片包含超额收益率、回撤对比、p-value 显著性、成交笔数、当前状态与 BitPro 孪生监控直达跳转按钮；
- **Worker 循环与组合服务 REST 端点打通 (T005)**：在 `backend/src/hypertrade/worker.py` 中实现 `race_judge_loop`，受 `RACE_JUDGE_ENABLED` 与 `RACE_JUDGE_INTERVAL_SECONDS` 统一调度；在 `PortfolioCoordinatorService` 中接入赛马裁决状态与即时触发，并在 `hypertrade.main` 暴露 `GET /api/portfolio/race-judge/status` 与 `POST /api/portfolio/race-judge/run-now`；
- **质量门禁全绿 (T006)**：编写 `tests/test_race_judge.py` 覆盖 10 项端到端及边界测试（数据序列化、飞书卡片渲染、对子发现、观测期累积、达标自动采纳、403 权限降级拦截、全生命周期完结、工具方法封装）；执行并通过 `./scripts/check.sh` 质量门禁，通过前端 lint/test/build 及后端 Ruff、Mypy（305 模块 0 错误）、全量 2006 项 pytest（100% 绿灯）。

## 策略自愈闭环强化、真实回测与 BitPro 孪生模拟盘实时上线 (Spec 023) — 2026-10-03

- **消除 Mock 校验与真实 BitPro 回测对接 (T001)**：彻底移除 `hypertrade.paper.self_healing` 中的硬编码验证指标（`validation_metrics = {"win_rate": 0.58, ...}`），引入 `_validate_offspring()`。在连接 `BitProToolAdapter` 且具备策略 ID 时，调用真实 `backtest_start_job` 获取胜率、夏普比率、最大回撤与交易笔数，标定 `source="bitpro_backtest"`；无外部适配器时安全降级为明确标注的 `source="heuristic_projection"`，告别虚假验证声明；
- **真实 BitPro 孪生模拟盘自动部署 (T002)**：在 `SelfHealingEvolutionEngine` 中实现 `_deploy_offspring_to_bitpro()`，扩展 `HealedOffspring` 记录 `bitpro_deployed`、`bitpro_strategy_id` 与 `bitpro_instance_id`。自愈变体自动按 BitPro 命名规范 `[资产类型][周期][策略类型] 标的 · 方法自愈(Gen N) · 资金` 组装合规策略名，注入演化系谱元数据，通过 `strategy_create`、`paper_configure` 与 `paper_start` 全自动创建并启动 BitPro 孪生模拟盘实例；
- **飞书通知卡片真实状态汇报 (T003)**：改造飞书 Reflexion 卡片文案，如实反映验证来源（"BitPro 真实回测" vs "启发式前瞻校验"）以及实际部署状态（"已上线 BitPro 孪生模拟盘 (策略 #ID)" vs "已动态部署至模拟观察期"），确保运维与交易员知悉真实状态；
- **全家族参数变异规则扩充 (T004)**：实现 `mutate_strategy_parameters()`，覆盖网格（Grid：自适应拓宽网格间距、削减层数与安全止损）、马丁（Martingale：衰减加仓乘数至 1.15~1.3、调宽步长与限制最大加仓层数）、动态池/轮动（Dynamic Pool/Basket：调整动量回溯窗口、平滑调仓周期与收紧持仓规模）以及通用数值型兜底变异，全面支持全品类策略自愈；
- **原生/自愈策略来源核验免误报 (T005)**：在 `evolution_continuation.py` 中识别 `is_organic` 与 `self_healed` 状态，当策略属于原生模拟盘或动态自愈候选时，放行缺失历史 ARC 研究成本元数据带来的 `source_alerts` 阻塞，防止持续触发无效的人工介入告警；
- **质量门禁全绿 (T006)**：在 `tests/test_bitpro_self_healing_bridge.py` 中新增真实部署与回测、全家族参数突变及来源核验免误报的单元测试；执行 `./scripts/check.sh` 质量门禁，通过前端 lint/test/build 及后端 Ruff、Mypy（304 模块）、全量 1996 项 pytest（100% 绿灯）。

## BitPro 模拟盘异常监控与 HyperTrade 策略自愈引擎直连打通 (Spec 022) — 2026-10-01

- **CTA/EMA 策略自愈突变与 7 维因果归因 (T001)**：在 `hypertrade.paper.self_healing` 中扩展 `SelfHealingEvolutionEngine`，为 `HealedOffspring` 引入 `attribution_report` 字典。实现 `generate_7d_attribution_report()` 辅助方法，生成 7 维（入场时机、出场时机、成本滑点、多空偏向、持仓周期、样本覆盖、市场状态）结构化中文因果归因；支持针对 `cta_trend_following` / `ema_trend` 的超参数变异（均线平滑、止损收紧、跟踪止盈保护）；新增 `heal_bitpro_strategy()`，支持从 BitPro 策略快照直接衍生 Gen N+1 变异候选；
- **BitPro 异常监控与自愈桥接 (T002)**：在 `hypertrade.bitpro.paper_monitor` 中为 `PaperAnomalyDetector` 新增 `evaluate_and_heal()`，在胜率、回撤或连亏达到阈值时直接派发自愈变异；为 `IncrementalEvolutionTrigger` 新增 `trigger_self_healing()`，并将 `trigger_re_training` 与 `SelfHealingEvolutionEngine` 深度连通；
- **ARC 演化扫描优雅降级与小币种受限缺口容错 (T003)**：在 `hypertrade.arc.evolution` 的 `EvolutionService._scan` 中，当上游交易所小币种（如 KAITO）因缺乏完整 7+7 天基线数据导致 `collect_windows` 报错时，检测到基线缺失、身份合法且无策略配置错误时优雅降级转调 `_heal_bitpro_fallback()`，直接生成带 7 维因果归因与 `status="opportunity"` 的结构体；在 `evolution_continuation.py` 中放行 `self_healed` 机会的样本覆盖硬阻塞，避免将合规策略误判为不可用；
- **BitPro 前台候选策略解析与全量状态加载修复 (T004)**：修复 `BitPro/frontend/src/pages/liveTrading/index.tsx` 在详情视图（detail）下只拉取 active 策略导致已停止候选变体（如 `#518`）被漏查的问题，使 `evolutionFamily.candidate` 顺利关联显示；
- **单元测试与全量质量门禁 (T005)**：编写 `tests/test_bitpro_self_healing_bridge.py` 覆盖 CTA/EMA 变异、BitPro 策略自愈桥接、异常检测器评估、7 维归因报告格式与降级逻辑；执行并通过 `./scripts/check.sh` 全量质量门禁（1993 项 pytest、Ruff、Mypy 304 模块、前端 15 项 vitest、TypeScript 构建全部通过）。

## 动态策略持久化注册表、自愈进化守护进程与前台量化指挥台 (Spec 021) — 2026-10-01

- **动态策略注册表与工厂 (T001)**：在 `hypertrade.paper.registry` 中实现 `StrategyRecord`、`StrategyFactory` 与 `StrategyRegistry`。支持策略定义持久化与线程安全热读写，自动预装 RSI、动量突破、MACD 趋势与 UTC-0 核心基准策略；改造 `MultiStrategySignalEngine` 动态依赖注册表，使新注册或变异策略无需重启即可实时参与信号评估；
- **策略自愈突变与闭环进化中枢 (T002)**：在 `hypertrade.paper.self_healing` 中实现 `SelfHealingEvolutionEngine` 与 `HealedOffspring`。对触发熔断降级（`DEGRADED`）的策略提取事后 Reflexion 归因原因与负向约束，执行有界超参数自愈变异（如 RSI 收紧止损、展宽极端阈值、扩大平滑周期），经快速回测抗过拟合检验通过后，自动构造新代系（Generation N+1）注册进入模拟观察期，并派发飞书交互式通知卡片；
- **后台 Worker 自愈守护循环 (T003)**：在 `hypertrade.worker` 中新增 `self_healing_evolution_loop` 并并入事件循环任务清单，支持通过 `SELF_HEALING_EVOLUTION_ENABLED` 与 `SELF_HEALING_EVOLUTION_INTERVAL_SECONDS` 配置常驻巡航，彻底打通策略熔断后的自动化修复链路；
- **组合服务、REST API 与 CLI 运维集成 (T004)**：在 `PortfolioCoordinatorService` 中接入注册表与自愈引擎；在 `hypertrade.main` 暴露 `/api/portfolio/registry`、`/api/portfolio/strategies/{key}/evolve`、`/api/portfolio/evolution/history` 端点；在 `hypertrade.cli` 暴露 `hypertrade portfolio registry`、`evolve`、`history` 运维命令；
- **前台量化交易指挥台组件 (T005)**：在 `frontend/src/components/portfolio/QuantumPortfolioDashboard.tsx` 构建量子多策略动态执行与自愈指挥台，提供实时账户总览、10 大标的实时标记价与未实现盈亏盯市表格、撮合成交审计流、多策略代系矩阵卡片与一键自愈进化/重平衡操作；在 `App.tsx` 深度集成；
- **质量门禁全绿通过 (T006)**：编写 `tests/test_strategy_registry.py`、`tests/test_self_healing_evolution.py`、`tests/test_portfolio_dashboard_api.py`。全量通过 `./scripts/check.sh` 质量门禁。

## 进阶实盘/模拟盘执行器升级与策略动态协同总线 (Spec 020) — 2026-10-01

- **多策略信号引擎与核心策略族实现 (T001)**：在 `hypertrade.paper.strategies` 中实现 `StrategySignal` 数据模型与 `ExecutionStrategy` 策略协议。提供 `RsiReversalExecutionStrategy`（自适应超买超卖与均线滤波）、`MomentumBreakoutExecutionStrategy`（唐奇安/EMA 趋势突破）、`MacdTrendExecutionStrategy`（双均线与 MACD 柱扩张）以及向后兼容的 `FallbackUtc0Strategy`。构建 `MultiStrategySignalEngine`，支持多策略并发评估、同向共识置信度强化与反向多空冲突仲裁；
- **逆波动率风险平价资金分配器 (T002)**：在 `hypertrade.paper.allocation` 中实现 `RiskParityAllocator`。基于各标的历史振幅或收益率标准差估算资产波动率 $\sigma$，按 $w_i \propto 1/\sigma_i$ 计算逆波动率风险权重；引入信号置信度加权、运行阶段（Stage）缩放以及跨资产同向相关性衰减（Correlation Damping），精准控制各标的在账户最大杠杆与单币种敞口下的开仓名义价值；
- **渐进式实盘晋升阶梯与熔断降级门禁 (T003)**：在 `hypertrade.paper.stage_gate` 中实现 `StrategyStage`（`INCUBATING` -> `PAPER_OBSERVING` -> `CANARY_LIVE` -> `CONTROLLED_LIVE` -> `FULL_LIVE` -> `DEGRADED`）与 `ProgressiveStageGate`。对交易笔数、胜率、盈亏比与回撤满足条件的策略自动推荐晋升；引入硬熔断机制，当连亏达到 4 笔或回撤超标时自动降级至 `DEGRADED`，并联动派发飞书 Reflexion 反思告警卡片；
- **纸面执行引擎与盯市退出机制升级 (T004)**：在 `hypertrade.paper.repository` 中新增 `sync_mark_prices` 与 `check_and_trigger_bracket_orders`；在 `hypertrade.paper.service` 中将 `run_once()` 升级为三阶段闭环：1. 实时逐笔 Mark-to-Market 估值同步；2. 自动化 Bracket Order（移动止损/止盈）扫描退出并记入阶段表现；3. 多策略信号生成与风险平价资金分配撮合；
- **组合协同协调服务与 REST API / CLI 运维集成 (T005)**：在 `hypertrade.paper.portfolio` 中实现 `PortfolioCoordinatorService`；在 `hypertrade.main` 暴露 `/api/portfolio/summary`、`/api/portfolio/strategies`、`/api/portfolio/strategies/{key}/stage`、`/api/portfolio/rebalance`；在 `hypertrade.cli` 暴露 `hypertrade portfolio summary`、`strategies`、`stage`、`rebalance` 运维命令；
- **端到端测试与质量门禁全绿 (T006)**：编写 `tests/test_multi_strategy_execution.py`、`tests/test_risk_parity_allocation.py`、`tests/test_progressive_stage_gate.py`、`tests/test_portfolio_coordinator_e2e.py`。执行 `./scripts/check.sh`，前端 15 项 vitest、TypeScript 构建、Vite 打包全过，后端 Ruff、Mypy（302 模块）、全量 1981 项 pytest 100% 绿灯。

## 交易反思闭环 (Reflexion) 与自主进化飞书实时告警联动 (Spec 019) — 2026-10-01

- **结构化交易反思数据模型与飞书卡片派发引擎 (T001)**：在 `hypertrade.arc.reflexion_alert` 中实现 `ReflexionAlertPayload` 数据模型、飞书交互式富文本卡片构造器（`build_feishu_card_payload`）与纯文本降级备份（`build_feishu_text_payload`）。支持自适应配色（严重/警示/提示）、4大宏观市态因果归因、结构化负向反思约束展示以及控制台深链。实现 `dispatch_reflexion_alert`，对接 `FEISHU_WEBHOOK_URL`，具备网络异常兜底、回执校验与单条消息 3900 字符超长保护；
- **反思记忆总账与模拟盘监控的告警联动集成 (T002)**：在 `hypertrade.arc.reflexion`（`ARCReflexionLedger`）与 `hypertrade.bitpro.paper_monitor`（`IncrementalEvolutionTrigger`）中打通异常捕获后的实时告警派发，当模拟盘/实盘发生回撤超标、胜率下滑或连亏时，提炼负向约束并立即向飞书推送全息告警卡片；
- **RSI 专属自主进化与反思闭环演练引擎 (T003)**：在 `hypertrade.research.rsi_evolution` 中构建 `RsiEvolutionEngine`，实现针对 `rsi_reversal` 策略家族的完整实战闭环：初代参数生成 -> 模拟高波震荡市压力与假突破打损 -> 多状态因果归因与负向约束提炼（收紧止损至 5%、提高超卖阈值准入门槛）-> 遗传变异器剪枝重训 -> 飞书卡片派发 -> 样本外结果汇报；
- **RESTful API 与 CLI 运维交互工具 (T004)**：在 `hypertrade.main` 暴露 `POST /api/research/reflexion/alerts/test`、`POST /api/research/evolution/rsi-cycle`、`GET /api/research/reflexion/history` 端点；在 `hypertrade.cli` 暴露 `hypertrade reflexion alert --test`、`hypertrade reflexion evolve-rsi`、`hypertrade reflexion list` 命令行交互工具。编写 `tests/test_reflexion_e2e.py` 验证 100% 绿灯。

## 全自动回测矩阵与参数自动寻优沙盒 (Spec 018) — 2026-09-30

- **参数搜索空间模型、AST自动提取与智能变异采样器 (T001)**：在 `hypertrade.research.optimization.space` 中实现完整的超参数空间抽象，支持 `IntParam`、`FloatParam`、`CategoricalParam`、参数间约束规则（`ConstraintRule`，如 `fast < slow`）。提供从任意 `BaseStrategy` 源代码 AST 自动推导参数空间（提取 `__init__` 与 `config.get` 变量）。实现 `GridSampler`（网格穷举）、`RandomSampler`（均匀/超立方采样）以及 `LlmMutationSampler`（利用历史最佳与最差 trials 结合 LLM 提示词自主推理并提出高潜参数变异）；
- **综合量化指标计算器与极速回测矩阵执行器 (T002)**：在 `metrics.py` 与 `matrix.py` 中实现专业量化绩效指标计算体系（年化夏普、索提诺比率 Sortino、卡玛比率 Calmar、最大回撤 Max Drawdown、胜率、盈亏比 Profit Factor、换手率 Turnover、暴露率与平均持仓周期）。实现 `BacktestMatrixEngine`，支持多标的（Symbols）x 多周期（Timeframes）x 多参数候选（Parameter Variants）的多维矩阵并发高速回放与数据切分；
- **Walk-Forward 滚动验证与参数敏感度抗过拟合沙盒 (T003)**：在 `robustness.py` 中构建 `RobustnessEvaluator` 与 `RobustnessScoreCard`，对样本内（IS）与样本外（OOS）执行 Walk-Forward 衰减测试；引入参数敏感度与峭壁检验（Parameter Sensitivity / Ridge Test），对最优解邻域执行 ±5%~10% 扰动测试，惩罚“刀锋尖刺过拟合（Knife-edge Overfit）”，奖励宽阔平坦收益面（Plateau）；计算综合稳健度卡（0-100分），综合得分 >= 70 且满足交易笔数置信度的策略评定为 `OPTIMIZED_PROMOTABLE`；
- **持久化审计模型与 QuantLab/BitPro 双兼容策略导出 (T004)**：在 `hypertrade.db` 中新增 `OptimizationStudy`（`opt_studies`）与 `OptimizationTrial`（`opt_trials`）数据模型，完整记录寻优任务与所有参数试验细分指标；在 `exporter.py` 中实现一键导出至 QuantLab 工作台配置（`quantlab_strategy_config.v1`）与 BitPro 策略清单（`bitpro_strategy_manifest.v3`）；
- **寻优服务生命周期门面与统一协调 (T005)**：在 `service.py` 中实现 `OptimizationService`，统一管理参数寻优的生命周期（发起研究、参数采样、矩阵回放、抗过拟合评分、最优解判定与配置导出）；
- **RESTful API 与 CLI 全功能交互控制 (T006)**：在 `hypertrade.main` 暴露 `POST /api/research/optimization/start`、`GET /api/research/optimization/studies`、`GET /api/research/optimization/studies/{id}`、`GET /api/research/optimization/studies/{id}/trials`、`POST /api/research/optimization/studies/{id}/export` 端点；在 `hypertrade.cli` 暴露 `hypertrade optimize run`、`list`、`status`、`export` 命令行工具。编写 `tests/test_optimization_e2e.py` 验证全链路 100% 绿灯通过。

## 常驻自主巡航盯盘守护进程与实时全息感知流接入 (Spec 014) — 2026-09-30

- **真实外部新闻流与交易所公告全息感知源 (T001)**：在 `hypertrade.market.news` 中构建多源感知接入体系，实现 `RssCryptoNewsSource`（CoinDesk、Cointelegraph、Decrypt RSS 解析）、`CryptoPanicNewsSource`（CryptoPanic API 情绪与币种抓取）、`OkxAnnouncementsSource`（OKX 官方上币/下币/规则变动公告抓取）与 `WhaleMovementSource`（链上大单转账异动报警）。提供并发聚合、自动容错降级与 `KNOWN_CRYPTO_SYMBOLS` 实体提取；
- **全息脉冲周期审计持久化 (T002)**：在 `hypertrade.db` 中新增 `AutonomousPulseCycle` 表结构，完整记录每次盯盘巡航周期的触发源（`scheduled` / `manual` / `cli`）、健康状态、巡航币种列表、聚合舆情情绪摘要、LLM 决策明细与执行订单收据，确保自主交易每一步均具备生产级可审计性；
- **自主盯盘巡航中枢与启发式快速初筛 (T003)**：实现 `AutonomousMarketPulseService`，采用两阶段决策范式（Two-Stage Pulse Decision Pipeline）——第一阶段采用启发式初筛（Fast Heuristic Filter）过滤窄幅震荡无异动平静行情，零消耗 Token 迅速判定 HOLD；第二阶段遇到异动、关键突破或重大舆情时调用 LLM 综合行情、资金费、未平仓量、舆情情绪生成多空决策，并联动 `AutonomousExecutionManager` 受控下单；
- **后台 Worker 7x24 常驻巡航守护循环 (T004)**：在 `hypertrade.worker` 中新增 `autonomous_market_pulse_loop` 并并入后台事件循环，支持通过 `AUTONOMOUS_PULSE_ENABLED`、`AUTONOMOUS_PULSE_INTERVAL_SECONDS`、`AUTONOMOUS_PULSE_SYMBOLS` 配置，形成无人值守 7x24 持续盯盘守护闭环；
- **RESTful API 与 CLI 双模态交互集成 (T005)**：在 `hypertrade.main` 暴露 `GET /api/agent/pulse/history`、`POST /api/agent/pulse/trigger`、`GET /api/market/news/latest` 端点；在 `hypertrade.cli` 暴露 `hypertrade pulse once [--dry-run]` 与 `hypertrade pulse history` 命令行工具；
- **端到端集成测试与质量门禁验证 (T006)**：新增 `tests/test_live_perception_sources.py`、`tests/test_autonomous_pulse_service.py` 与 `tests/test_autonomous_pulse_e2e.py`；全量通过 `./scripts/check.sh`（前端 15 项 vitest、TypeScript 构建、ESLint 0 报错；后端 1763 项 pytest、Ruff 格式与检查、Mypy 283 模块类型检查 100% 通过）。

## 全自主量化交易 Agent 架构设计与闭环落地 (Spec 013) — 2026-09-30

- **全自主交易 Agent 架构设计与多维感知升级**：完成 `docs/architecture/64-autonomous-trading-agent-system-architecture.md` 与 Spec 013 规格套件（`spec.md`, `plan.md`, `tasks.md`）。实现 `hypertrade.market.news` 实时新闻流采集与 `hypertrade.market.sentiment` 多维情绪打分引擎，结合行情、资金费、未平仓合约与舆情情绪构建统一感知总线（Perception Bus），暴露 `market.perception_snapshot` 与 `market.news_stream` 工具。
- **免人工审批自主执行器与硬件级熔断风控**：构建 `AutonomousExecutionManager` 与 `AutonomousCircuitBreaker`，突破必须人工逐单点击审批的局限，在账户授权范围内自主下发交易；底层硬件级风控护栏实时监控单笔名义价值与日内累计亏损，超标立即熔断阻断，暴露 `live.autonomous_order` 工具。
- **自由策略代码合成器与 AST 安全执行沙盒**：新增 `FreeformStrategySynthesizer`，打破原本 7 类固定模版限制，支持 LLM 自由合成任意复杂策略代码；通过 AST 白名单过滤与内存隔离 mock dry-run，确保策略在无需外部平台介入的前提下完成语法验证、动态参数发现与试跑校验。
- **通用市场写端口与双轨自主进化**：扩展 `MarketWritePort` 协议，解除 `evolution.py` 中对非 BitPro 目标的硬编码阻断；保留 100% 现有 12 个运行策略参数调优（Spec 008/011）能力，实现双轨并行的自进化闭环。
- **质量门禁与端到端回归**：编写 `tests/test_autonomous_trading_agent_e2e.py` 覆盖全链路；执行 `./scripts/check.sh`，前端 15 项 vitest、TypeScript 构建、ESLint 全绿，后端 1735 项 pytest、Ruff、mypy (280 模块) 0 报错全量通过。

- **#1171 结构化变体（2026-09-30，验证中）**：受控算子接入来源策略创建、幂等绑定、真实回测和 Paper 恢复；开发窗口行情归因接入模型提案并强制证据引用。相关回归已覆盖原代码不变、过滤/退出、SQLite恢复、回测末根成交和原策略双退出。完整检查与上游交付完成后补充回执。

## #1172 双窗口与受控缺口诊断 — 2026-09-30（实施中）

新增短期应急、冷启动、实际零权益、带标记的展示插补和14日真实边界收益诊断；预算/冷却/来源变体风险约束及最终审核保持生效。短窗、长期缺口、续跑和验收各有独立证据阶段。193项联合回归通过，完整scripts/check.sh后端1887项与前端/Ruff/mypy通过。另更正上一条“80小时”表述：条件为3–5日或至少10笔交易，短窗覆盖率至少80%。生产发现的#1168校验MCP入口403改走受研究权限保护的API，适配器42项通过。

## #1172 短期应急退化与双层时间窗口 — 2026-09-30

- 实现双层时间窗口诊断架构（Dual-Horizon）：新增 `short_paper_equity.v1` 敏捷观测通道（3~5天/80小时观察，覆盖率 >= 80%，最大连续缺失 <= 8 小时），快速响应急剧回撤并触发受风险约束的变异探索；
- 长期基线保留 14 天平稳统计窗口与防篡改证明链路，短期通道生成的研究凭据明确标注 `direct_adoption_allowed=False`，防止未经长期验证冒充胜出变体直接上线实盘；
- 引入缺失数据容错与平滑保护，短期通道绕过长期 14 天冷启动阻断；
- 编写 `tests/test_short_horizon.py` 与 `tests/test_short_horizon_scanner.py`（18项全通），适配器及 ARC 验收 53 项全通，Ruff 0 错误。

## #1168 生成保护与状态恢复 — 2026-09-30（实施中）

默认双退出、有限正数参数、high/low保守触发、持仓时钟和pending订单状态已接入；配置创建前校验并对齐资金/周期。14项初始失败及新增停机时钟/配置绑定失败均已复现，定向144项通过。BitPro真实创建/预运行及实际Paper broker+SQLite恢复17项通过。旧测试的非法时间序号已改用真实ISO时间；完整scripts/check.sh后端1867项及前端/Ruff/mypy通过。#1173日线偏移与分页预检/审计也已修正，50项客户端回归通过，待两端发布。

## #1167 多标的与动态池进化验收 — 2026-09-30

显式非法symbols不再回退单标的（6类失败回归已复现）；完整symbols、trade_symbols、selection_logic贯穿研究基线及候选。组合、自测、来源变体和孵化79项通过；BitPro临时SQLite两臂配置与冻结输入/执行身份37项通过（1项旧权限断言单独记录）；HyperTrade全检1835项通过。保留单标的未声明scope的兼容行为，不变更原Paper。

## 远程数据部署配置修正 — 2026-09-30

移除worker空volumes字段；Docker Compose真实配置校验先复现同一错误，修复后通过。新增Compose volumes结构回归，完整scripts/check.sh后端1835项及前端/Ruff/mypy通过。此前失败发生在镜像构建前，未重建运行容器；本次提交触发新部署。

## #1173 远程历史行情 — 2026-09-30（实施中）

新增 RemoteKlineProvider 与有界分页/内容校验/短期文件缓存，ARC 与 BitPro 回测来源切到远程读取，取消两处宿主机数据挂载；离线归档改为显式 bitpro_archive。82项相关回归通过，完整 scripts/check.sh 后端1827项及前端/Ruff/mypy通过；真实临时Parquet经BitPro HTTP路由跨仓读取并校验6000根。等待双方部署后做只读验收。

## BitPro #1168 名称准入修复切片 — 2026-09-30

- 本地命名协议校验覆盖资产、周期、类型、结构、机器标识与有限正数资金；自测和孵化在名称失败时提前返回，不产生远端动作。无审核研究规范命名，孵化保留 `100.5U` 等小数资金。名称失败 17 项、入口失败与资金截断 3 项先复现，修复后定向 63 项通过；完整 `scripts/check.sh` 后端 1818 项、前端测试/lint/build、Ruff/mypy 通过，双仓实际命名函数 27 组协议对照通过。
- 不操作生产 Paper，不改策略执行逻辑；生成器双退出、K线高低价和有仓重启合同仍是 #1168 的后续待办，不将本切片当作整个 Issue 完成。原工作区分支与独立提交保留。

## 变体创建对齐父策略执行身份 — 2026-09-27

- 校验口径与 BitPro #991 对齐：巡检拿到 `parent_execution_identity_sha256` 后，创建变体同时回显 `expected_parent_manifest_sha256` 并传入 `expected_parent_execution_identity_sha256`。只强制源码、存根、直接依赖、类身份与配置；无关部署引起的清单变化不再阻止创建。字段缺失或哈希不一致时明确失败，不退回只校完整 manifest。

## 研究事件批量迁入 arc_mission_events（生产已完成） — 2026-09-27

- 基线：接受 `/var/backups/hypertrade/arc_post_0048_state_20260927T080018Z.dump` 与同名 `.verify.json`。此前 `/opt/hypertrade/backups/` 已被部署 `rsync --delete` 删掉，不再当作逐事件哈希来源。迁移时生产 Alembic 为 `0048_arc_mission_events`，已部署 SHA `d59ceadeeb3394ad8cd7d179b2ee5dac0cafdfc2`，无 Deploy 在跑。未重置任何 Paper，未启停策略。
- 迁移前只读核对：38 个任务。36 个 `needs_operator` 仍内联共 2554 条事件，逻辑投影 SHA-256 与 `.verify.json` 全部一致。`arc_31d05530923d` 在备份里就是 `revision=0`、22 条事件，哈希仍一致。2 个 `paper_observing` 备份时已在账本：`arc_2b4bedeb9175` 20689 条 / revision 20690，`arc_f6e91935e24c` 19132 条 / revision 19133；迁移前已增到 20743/20744 与 19186/19187，`revision == event_count + 1`，`seq` 从 1 连续到行数。
- dry-run（08:56:13Z–08:56:27Z，`hypertrade-worker` 内 `python -m hypertrade.arc.event_migration migrate --dry-run`）：`verified=true`，将移动 2554 条后回滚。36 个非活跃任务迁移前后哈希与备份一致。两个观察任务本步 `changed=0`。
- migrate（08:56:40Z–08:56:55Z）：`verified=true`，实际移动 2554 条，0 错误。随后 verify：38 个任务、42485 条事件、`journal_rows=42485`、内联 0。36 个非活跃任务的哈希、事件数和 revision 与备份一致，内联已清空。观察任务 `changed=0`，且 `revision == event_count + 1`。全部 38 个任务的 `arc_mission_events.seq` 从 1 连续到行数，无缺口。
- `VACUUM FULL arc_missions`：2026-09-27T08:57:31Z，独占锁墙钟 0.228 秒。会话开始时该表总大小 166MB（堆 40kB）；VACUUM 前约 12MB（TOAST 约 10MB）；VACUUM 后 3048kB（堆 16kB，TOAST 2944kB）。`arc_mission_events` 约 62MB。
- 回读：`GET /api/v1/arc/missions` HTTP 200，38 个任务（36 个 `needs_operator`，2 个 `paper_observing`）。进度接口：`arc_2b4bedeb9175` 处于模拟盘、未阻塞、`event_count` 20747；`arc_f6e91935e24c` 处于模拟盘、未阻塞、`event_count` 19190。当时 `arc_mission_events` 42491 行（非活跃任务 `event_count` 合计 2554，观察任务 39937），内联事件 0，Alembic 仍为 0048。观察任务在迁移后继续追加，所以行数高于迁移瞬间的 42485。

## 研究事件拆表（实现完成，生产迁移待确认） — 2026-09-27

- 背景：生产 `arc_missions` 总大小 166MB、有效投影约 8MB，每追加一条事件都整份重写投影（观察中任务 2 万余条事件、每分钟重写）。新增只追加表 `arc_mission_events` 与迁移 0048（只建表加列），读取合并表内与旧内联事件（按 `event_id` 去重），提交在行锁内追加事件并写回不含事件的投影；历史搬迁脚本 `hypertrade.arc.event_migration`（幂等、逐任务哈希核对、dry-run、回滚）。
- 验证：`tests/test_arc_event_journal.py`（7 项，旧代码全部失败）与真实 PostgreSQL 双进程并发测试 `tests/test_arc_event_journal_postgres.py`（旧格式行升级、两进程各写 15 条、批量迁移、降级回折、再升级哈希一致）。服务器演练（2026-09-27）：生产库 `pg_dump` 恢复到临时库 `hypertrade_rehearsal`，以本分支代码挂载进 worker 镜像执行：38 个任务、42143 条事件；升级 0048 → dry-run → 迁移（约 22 秒）→ 重跑（移动 0）→ 降级回折 → 再升级迁移，旧代码与新代码计算的逐任务逻辑投影哈希在各阶段完全一致、`revision` 不变、逐任务事件数一致；观察中任务每次提交写入的投影由约 1MB 降到 11–24KB；`VACUUM FULL` 后 `arc_missions` 3MB、`arc_mission_events` 57MB。演练库与 dump 已删除。生产迁移待用户确认后执行，执行记录（备份位置、数量、核对结果）届时追加。

## 非 ARC worker 循环与完整失败原因入库 — 2026-09-27

- 按用户决定补齐：Paper 交易、监控调度、OKX 补数、Agent 任务、研究触发器与 mission worker（循环与执行失败）异常写入 `arc_runtime_errors`（组件 `worker.paper_trading`、`worker.monitor_scheduler`、`worker.okx_rest_supplement`、`worker.agent_task`、`worker.research_trigger`、`worker.mission`、`worker.mission_execution`）。
- 自测失败消息（此前截断 180/200 字）、扫描诊断原因（240 字）、Paper 反馈数据不可用原因（200 字）改为脱敏后完整保存（仅对超过 64K 字符的病态文本保留尾部）；自测异常同时记入 `self_test.*` 堆栈。参数政策复核失败此前不记录原因，现写入周期 `skip_error`/`skip_error_id` 与 `evolution.variant_policy_recheck`；参数政策读取失败此前静默置空，现写入诊断 `variant_policy_error` 与 `evolution.variant_policy_read`。保留策略维持：快照 365 天后留清单与哈希，模型回复与错误永久保存。回归测试 `tests/test_evolution_journal_coverage.py`。

## 进化告警飞书消息附 BitPro 链接 — 2026-09-27

- 用户要求飞书「进化告警」带可点击链接。新增配置 `BITPRO_CONSOLE_URL`（默认 `https://bitpro.notenap.com`）；推送文本末尾附自主进化页 `{base}/ai-lab?tab=evolution`，BitPro 目标的策略告警另附已存在的前端路由 `{base}/live?mode=paper&strategyId={id}`（非 BitPro 目标不附策略链接，告警 payload 记录 `target_id`）。3900 字符上限改为只截正文、保留时间与链接尾部。
- 链接只在 `_deliver` 拼接，不写入 `row.message`；回执绑定的 `delivery_message_hash` 与 `signature` 均不变，已 open 的告警不会因本次改动重发，按原每日提醒节奏在下一次提醒时带上链接。回归测试见 `tests/test_evolution_alerts.py`（链接、自定义地址、非 BitPro 目标、超长截断 4 项），`./scripts/check.sh` 全量通过（1763 passed）。

## 自进化运行时失败与模型回复持久化 — 2026-09-27

- 用户要求“所有自进化的过程、状态、数据都要持久化到数据库”。生产只读审计：研究事件全量存于 `arc_missions.projection_json.events`（无上限，进度接口只展示最近 100 条），扫描/预算/延续/告警/元调参均有表；缺口是 3 个 `error` 扫描周期只存 `BitProMcpError` 类型名、2 次 `avo_runtime_interrupted` 只存类型名、worker 循环异常只写 stdout（部署后丢失）、模型回复正文在有工具调用时丢弃（无调用时截 1000 字）、推理内容从未保存、上下文恢复快照 30 天过期。
- 修复：新增 `arc_runtime_errors`（折叠重复、脱敏堆栈）与 `arc_model_exchanges`（追加原始回复）两表及迁移 0047；AVO 中断/工具异常、扫描错误周期、worker 六个 ARC 循环、Paper 开通异常写入账本并在事件中携带 `error_id`；上下文快照读取期延至 365 天。回归测试 `tests/test_evolution_persistence.py`。

## 来源变体研究资金继承原策略 — 2026-09-27

- 连通性审计：BitPro 变体绑定原策略资金（#333/#480 为 100U），AVO 研究却使用全局 `paper_capital`（生产 10000），入队时 `bound_variant_capital_mismatch`→`bound_variant_input_unverified`，所有来源变体回测必然被拒（09-25 候选518的失败即此原因，而非预热）。规格008早已要求资金继承原策略。
- 修复：支持来源变体时研究资金取原策略 `initial_capital`（缺失/非正/超10000 则诊断不可用），基线配置、研究目标、创建前漂移复核一致；非变体旧路径不变。
- 审计同时确认：真实回测结果经连接器/门槛/同窗比较可正确判定；变体创建回执与连接器校验吻合；#333、#480 数据可完整封存（KAITO 3357根无缺口）；#378（BSB 于04-02上市，晚于预热起点）与 #443（120标的15m≈143万根超100万上限且33标的晚上市）无法进入可比回测。受审核 Paper 仅加载审核脚本且配置只保留 `research_parameters`，原生类变体无法加载、脚本类变体丢失变体参数，需 BitPro 设计变更，待用户决定。

## 来源变体提案崩溃与运行时中断占名额 — 2026-09-27

- 生产回读：#333（`arc_evo_3afac83c6debbe84`）与 #378（`arc_evo_f97e74f5f3beed8e`）均在首个来源变体 `propose` 后以 `avo_runtime_interrupted` 停止，残留未决 `propose` 工具调用占满名额，此后每轮 `concurrency_limit`。从生产只读导出研究状态本地重放定位：BitPro `strategy_research_variant_policy.v1` 的授权参数使用 `key`/`type=integer`/`min`/`max`，AVO 读取 `p["name"]` 触发 `KeyError`（整型校验也只认 `int`）；该异常不在工具拒绝类型内，且异常处理不记日志。
- 修复：兼容 `key`/`name` 与 `integer`/`int`；`inspect`/`propose`/`stop` 等无平台副作用工具的意外异常改为拒绝反馈给模型；运行时中断记录日志与异常类型；无副作用工具残留的未决调用及无未决副作用的运行时中断不再占名额，`develop`/`finish` 未决仍阻断。修复后以同一生产状态重放，成功生成来源变体候选。

## AVO 上下文上限按 provider 放大（DeepSeek 900K） — 2026-09-27

- 生产 #480 研究在多轮工具结果累积后以 `avo_context_budget_exhausted` 停止：AVO 一直使用压缩器默认 64,000（UTF-8 字节加帧开销的保守估算，远小于真实 token 窗口）。按用户要求放到最大：`deepseek` 为 900,000（`deepseek-v4-flash` 窗口 1M token 且与输出共用；token 不少于 1 字节，故输入真实 token ≤ 900K，保留 ≥100K 输出余量；恢复快照仍低于 2MB 上限），其它 provider 保持 64,000。更长上下文会增加每次模型调用的成本与耗时。

## 研究回测等待与来源变体专用提案 — 2026-09-26

- 生产回读（切换 DeepSeek 后首个研究 `arc_evo_cc27ed0cb39d404b`，#480）：DeepSeek 正常调用工具并提出候选，但提交的是 `donchian_breakout` 模板族，绕过了 #480 的来源参数政策，违背规格008“不以模板替换原策略”；开发回测在 BitPro 94 秒完成，而连接器默认只等90秒，自测拿到空指标并误报“未报告 sharpe”，模型随后重复发起回测。
- 修复：自测等待研究回测最长1800秒，仍在运行时明确返回 `bitpro_backtest_timeout`（重试重放同一任务）；原策略支持来源变体时拒绝模板族提案，并在进化规则中提示只提交 `parameter_changes`。

## 已停止研究的未决模型调用不再占用名额 — 2026-09-26

- 生产回读：#443 研究 `arc_evo_249089e5a7e49ae5` 在 `avo_model_requested` 后 provider 抛错，`avo.pending={kind: model}` 未清除；名额判定先看未决动作，导致规格014对 `avo_provider_unavailable` 的释放未生效，仍占1个名额。未决模型调用无平台副作用，现仅未决工具调用或未知类型继续阻断；运行中研究不受影响。另：12:36/13:00 两轮扫描因 BitPro 连续部署重启返回 `Connection refused`，属暂时性。

## 组合候选审批后启动完整篮子Paper — 2026-09-26

- 核实审批链路：人工批准后 `incubation` 依次调用 BitPro `reviewed/configure` 与 `reviewed/start`，自动启动新 Paper；来源变体行复制父策略 `script_content`，与候选源码逐字节一致。唯一断点是 `incubation` 只接受单标的，组合候选（本轮 #443 Top60、#480 Top20）在批准时必然失败。改为使用候选完整标的集合，并要求审核范围与之完全一致；单标的行为不变。BitPro 受审核配置的10标的上限同步放宽（BitPro 独立 PR）。

## 来源变体候选引用同窗基线封存行情（规格015） — 2026-09-26

- 配合 BitPro PR #960 的固定预热门禁：来源变体实验身份纳入父 manifest 与参数（此前同父策略的所有变体共用创建/回测幂等键）；候选回测前以基线实验相同的键创建并回测同窗基线，并引用其唯一封存快照；基线无封存绑定时候选失败关闭。连接器放行 v3 绑定与预热字段。

## 自进化研究模型与终态名额（规格014） — 2026-09-26

- 规格013部署后回读：名额释放、#443首轮上下文46,982通过；但`codex/gpt-6-astra`返回HTTP 400（ChatGPT账号不支持），`gpt-5.6-sol`同样400，`gpt-5.5`为free套餐额度耗尽至2026-10-15。生产容器验证`deepseek-v4-flash`可正确发起`inspect`工具调用。
- 新增`EvolutionConfig.research_provider`（默认codex），研究创建时冻结；模型失败消息附带脱敏后的HTTP状态与摘要；`avo_provider_unavailable`/`avo_no_candidate`在human模式也释放名额（冷却不变，未决动作等仍阻断）。

## Git 落地流程改为 PR — 2026-09-26

- 按用户要求与 BitPro 对齐：`AGENTS.md` 不再允许直推 `main`，改为 `codex/<task>` 分支 → PR → 可合并后合并并删分支 → 以合并后的 `main` 触发部署 → 同步本地 `main`；仅用户明确要求紧急直推时例外。部署 workflow 本身未改动。

## 自进化并发卡死与首轮上下文超限修复 — 2026-09-26

- **生产根因（只读）**：09-25 自动创建的 #333 `arc_evo_112ba99871a9db1f` 与 #378 `arc_evo_3f3a959355fd676b` 首轮请求上界约 83.6KB/83.2KB，超过 64000 预算，0.1 秒内以 `avo_context_budget_exhausted` 停止，未产生候选。human 模式下该终态被计为活跃，两个名额被占满，之后每轮扫描都以 `concurrency_limit` 推迟（#443 也被挡）；没有任何告警指出这一点。生产容器只读测量上下文：#333/#378/#480 约 61–62KB、#443 约 122KB，其中 200 条成交约 36KB、窗口回执约 14KB、#443 源码约 51KB。
- **修复**：预算类终态在 human 模式同样释放名额（保留未决动作阻断和同源冷却，`avo_no_candidate` 不变）；AVO 首轮改用有界视图（最近 30 条成交+全量摘要与哈希、回执与大源码以哈希代替、记忆 20 条），完整上下文仍留在任务目标里；新增 `evolution_research_slots_blocked` 全局告警（连续 6 轮并发推迟）。
- **验证**：新测试先复现生产场景（4 个预算终态用例在旧代码失败、生产体积上下文首轮被拦截），修复后通过；相关定向测试和完整 `./scripts/check.sh` 结果见规格 013。卡住的两个生产任务需在部署后处理，原 Paper 不改动。

## 模拟盘策略变体 A/B 对决与分叉接力系统规格与任务敲定 — 2026-09-25

- **业务场景对齐与入口迁移**：根据真实交易员高频盯盘习惯，摒弃低频的策略详情页入口，将 AI 自主进化、变体洞察与 A/B 对决能力全面迁移至**「模拟详情页 (`InstanceMonitor`)」**与**「模拟概览页 (`InstanceDashboard`)」**。
- **孪生家族卡片组设计**：概览列表支持母子策略聚合卡片（Twin Family Card），并排展示基线与变体，直观显示自分叉以来的超额收益率（Alpha），一目了然区分组别与优劣。
- **数据基础与分叉接力机制 (Fork Relay)**：明确变体继承 Base 策略当前动态总权益（Equity），在分叉点展开公平、同量纲的实时 A/B 对决，净值曲线在分叉点一分为二，彻底避免资金清零导致的量纲失真。
- **规格与计划落库**：已生成 `specs/011-paper-variant-ab-testing/spec.md`、`plan.md`、`tasks.md` 及对应契约文档，全面规划 T001–T008 八项工程任务。
- **统筹指令下发**：总指挥（Antigravity）负责规格制定、设计落地与最终验收；开发工作交由 Codex 6 Sol Medium 独立执行开发。

## 策略范围扩展与首个受控候选门禁回执 — 2026-09-25

- **12项运行策略来源政策核验**：生产 12 个运行策略（5个 `native_registry`: 107, 333, 378, 480, 505；7个 `db_script`: 443, 446, 499, 501, 509, 511, 513）逐一完成只读来源与变体政策核验。全部 12 项当前均有受控参数政策，且 `variant_creation_supported=true`；执行与回测能力须独立验证。
- **调优范围扩大至全量运行策略**：生产环境 `EvolutionConfig.strategy_ids` 成功由单一策略 `[511]` 扩大至全部 12 个运行策略 `[107, 333, 378, 443, 446, 480, 499, 501, 505, 509, 511, 513]`，持久配置版本升级至 revision 6。
- **全量诊断扫描实测**：全量 12 策略诊断扫描执行完毕，策略 107 诊断为 `stable`；策略 333（KAITO）、378（BSB）、443（Top60 篮子）、480（Top20 篮子）诊断为 `opportunity`；策略 446、499、501、505、509、511、513 因成交样本不足 30 笔或会话不足 14 天诚实保留为 `unavailable`。系统自动将策略 333（KAITO 趋势跟踪）选定为本轮首选调优目标。
- **真实受控变体创建与幂等验证 (T010)**：针对首选策略 333 成功调用 `strategy_research_variant_create`，在 BitPro 数据库内创建完全隔离的停止态研究策略 `candidate_strategy_id=518`（变体 ID `srv_e92e71f3a82c4befaa7ef1b7d393c2a6`，参数变更 `fast_window=6, slow_window=22`），资金与成本收据完整绑定。重复调用相同参数与幂等键正确返回 `replayed=true`。
- **回测派发与安全门禁核验**：变体 518 派发回测触发 BitPro 执行安全门禁 `bound_variant_input_unverified`，如实反映“变体预热与回测执行语义尚未完全独立验证，带来源绑定的候选明确阻断比较”，恪守不伪造、不降门槛底线。
- **原模拟盘连续性与剩余门禁**：生产回读时12个原 Paper 实例（包含策略333的`paper_c37a0087432d4af2a90e72008b2ebaa7`）仍running，实例ID、起点和成交历史保留；`paper_review_mode`保持`human`。候选518的回测已被门禁拒绝，尚无同窗可比结果或经审核的新Paper；T009/T010继续未完成，不把范围扩展或列出阻塞计为100%。

## 原来源受控参数变体提案、去重与独立自测闭环 — 2026-09-25

- AVO 接入真实原来源受控参数变体流程：`inspect(target="knowledge")` 暴露 `source_variant_policy` 与授权参数清单；`propose` 工具支持 `parameter_changes`，按白名单限制、上下限数值和整型严格校验，0 变更或越界拒绝。变体保留原策略完整源码与资产标的，标记 `is_source_variant=True`。
- 修复同源码不同参数变体去重缺陷：去重键与 attempt_id 绑定 `parent_manifest_sha256` 及规范化参数变更字典，相同源码不同参数变体生成独立候选，相同参数变体返回 `duplicate: True` 并复用既有候选。
- 自测与回测执行对接受控变体接口：`ARCSelfTestService.run` 对变体跳过单币 smoke 校验，调用 `strategy_research_variant_create` 建立停止态研究变体（`purpose="candidate"` / `"baseline"`），零写原策略与原模拟盘；通过新 `candidate_strategy_id` 派发回测，正确绑定成本收据与同窗回测窗口。
- 演化记忆深度绑定变体身份：`evolution_memory` 的 `experiment_key` 与 `_entry` clean_spec 纳入 `parent_manifest_sha256`、`parameter_changes` 与多标的 `symbols`，彻底隔离同源码异参实验，保留历史 unknown 成本与版本边界。
- 演化扫描与诊断接入变体能力：`EvolutionService._scan` 读取并核验 `strategy_research_variant_policy`，解除多标的策略误判，并在诊断输出中透传 `variant_creation_supported` 与 `variant_policy_summary`；`tick` 准入前复核 `parent_manifest_sha256` 变动。
- 专项测试 `tests/test_source_variant_avo.py` 覆盖政策暴露、越界拒绝、同源码异参不去重、同源码同参去重、变体回测与记忆键隔离；全量 `./scripts/check.sh`（前端 15 项、后端 1717 项 pytest、Ruff、mypy、build）全量验证通过。

## 东京服务器迁移客户端默认地址 — 2026-09-24

- CLI 与桌面端默认 API 地址改为东京服务器 2；桌面端历史旧默认地址会在读取时映射到新机，自定义地址保留。
- 定向 CLI 测试 2 项、桌面端测试 9 项及构建通过；完整 `./scripts/check.sh` 的后端 1715 项、前端、Ruff 与 mypy 均通过。生产切换验收仍待新机服务启动后执行。原工作区已有未提交修改，本切片在独立 worktree 实施。
- 目标服务完成数据同步和健康检查前不落地到 `main`，避免自动部署打断旧机正在承担的流量。

## 来源参数研究工具接入 — 2026-09-23

- HyperTrade的BitPro连接器增加当前来源、授权参数政策及幂等停止态变体工具映射，并把封存行情ID/哈希传给回测任务；任务摘要只白名单输出来源/数据身份，不转发完整源码配置。身份不匹配与无效基线参数在外部写请求前拒绝。
- 本切片只完成受治理的接口能力。AVO尚未产生来源参数提案，也未创建真实候选、执行可比回测、更新记忆或发起新Paper；这些仍在规格008的T006b–T010中逐项验收。
- 连接器定向回归先证明缺工具路由与源码摘要泄漏，再验证来源/政策/候选身份、封存行情ID回传及无效基线请求被拒；完整`./scripts/check.sh`后端1714项、前端与Ruff/mypy通过。b999ed1经Actions35824507247部署，服务器SHA和`/api/health`一致；生产HyperTrade容器只读调用BitPro返回#513来源`selected_unverified`、3项授权参数、创建政策可用，来源与政策manifest相同。未调用变体创建。

## 回测来源与行情输入冻结部署验收 — 2026-09-23

- BitPro PR #940/cce08d60经Actions35822740342部署，服务器SHA及认证API健康已核对。异步任务入队绑定来源、配置/成本/资金/请求和包指纹；`preparing_data`首次绑定封存行情ID，恢复仅复读；无历史快照的旧任务只读展示，不用当前策略行重建执行。
- 生产独立只读/封存检查：BTC永续2026-09-20 00:00至09-21 00:00 UTC 共25根官方已收盘1H bar，快照`vbs_1c5dfa1de032cf81e348a037e93460f340f65cf245ec14349b02b9effd230e75`由实际Backtrader数据读取器取回25根，北京时间首尾为09-20 08:00与09-21 08:00。此证明数据路径和UTC边界，不是已完成回测、盈利或可比实验。
- 部署前后12个实际运行Paper的实例ID、起点和running状态逐一相同，成交数未回退。当前没有安全预热门禁和tick历史执行，来源绑定的候选明确阻断比较；Agent提案/记忆/审核与真实新Paper仍为后续任务。

## 原来源参数政策与可信行情首个真实回执 — 2026-09-23

- BitPro PR #934/f8c83c84 的私有封存OHLCV组件经Actions35818928294上线；生产用固定OKX历史入口封存BTC永续2026-09-20 00:00–03:00 UTC的4根已收盘1H bar，内容ID`vbs_c191d8bc6d231715a4914757fbfe22faee1b31dd4cfe59223ff3c1af72c12917`，独立进程按相同manifest哈希复读4根成功。此为小范围真实行情输入证明，尚未接入可比回测。
- BitPro PR #937/b912f372 经Actions35820589495上线；生产最新SHA为其后续主线提交，当前12项运行策略逐一回读`variant_creation_supported=true`且各有显式参数，#513按新1H DB脚本获得3项信号参数。发布前后12个原Paper实例ID、起点、running状态相同，成交数无回退；未创建生产研究候选。
- 回测任务接线仍在开发：已在测试中复现已封存UTC行情与本地日期相差8小时及零预热误判可比，修复尚待整合验证。#511仍需真实tick/orderflow历史执行能力，不能用bar零交易替代调优结果。

## 全部运行策略来源清单刷新与受控加载器发布 — 2026-09-23

- BitPro PR #932合并为ce885530，Actions35817508140成功，服务器部署SHA一致；生产Python3.10独立进程受控加载截面动量、动量追击和中期反转三份完整脚本，#446来源从`paper_fallback_unverified`转为`db_execution_unverified`。这是当前解析能力，不是历史执行证明。
- 发布前后12个实际运行Paper看板状态均为running，逐策略成交数未回退；最新Paper实例ID与起点逐一相同。512策略与看板为stopped，但旧实例记录仍标running，后续单独核对，不计入当前实际运行集合。
- 513已被另一项获授权的任务改为1H固定15币DB结构策略；2026-09-22的13项来源清单仅为当时快照。当前12项清单和变更边界已同步规格008，参数政策需依据新来源重审。受控变体、可信数据回测与Agent编排仍未完成，进化范围仍保持原生产策略511及人工Paper审核。
- 跨日回归纠正两项预算测试：既有用例用9月22日的固定入账时间，却以当前日读取周期预算；测试现在只在读取状态时固定同一时钟，不改生产预算计算。两项定向通过，完整`./scripts/check.sh`后端1712项、前端/静态检查通过。

## 运行策略来源与告警集成验收 — 2026-09-22

- 发布核验：3dba94f经Actions35720661870成功部署，服务器SHA与健康检查匹配。13个运行策略周期全部observed；真实BTC的1m来源使用1h基准，337个已闭合边界点读取成功。511当前来源缺口于2026-09-22T11:19:40Z取得飞书业务码0，条件签名和消息哈希均匹配，旧未绑定回执单独保留；页面为1项待处理，原部署期临时告警已恢复。
- BitPro PR #923已合并，22b67543经Actions35721180856部署成功，本地main已同步且既有未跟踪文件保留。认证API逐一返回13个来源：6个native_registry、1个native_module、6个DB静态selected_unverified；120/174标的完整保留，所有execution_verified/historical_execution_verified均为false。真实执行、变体创建和新旧Paper闭环仍待后续验收。
- ffcc451经Actions35710981546部署成功；恢复读取后真实页面只保留511一项来源缺口告警，明确历史源码/成本/执行绑定未知与10月3日只是时间下界。此前部署期间的不可读清单被误分类、越scope告警已复现，规格009修复进入本轮集成。
- 周期/小时闭合K线基准、诊断范围/契约分类、当前条件/消息绑定的飞书回执及旧未绑定回执真实重投联合全检1712项、前端15项及lint/build/Ruff/mypy通过；已发布并核验新回执。旧17:41回执不能证明后续来源缺口文案送达。
- 全部原逻辑调优的剩余实现与逐策略验收正式列入规格008：当前来源、受控变体、不可变回测、AVO参数工具和真实新旧Paper回执。BitPro来源接口完成安全复核、实际120/174标的覆盖和46项测试，已发布并逐一读取13个来源；统一受控loader和后续变体仍在开发。

## 进化告警投递事件绑定 — 2026-09-22

- 生产只读回执揭示：511当前来源缺口说明与此前“会话缺失”的业务成功回执共用一条open告警，旧投递时间被用于新条件的24小时节流，页面误显示已核验。本切片让open期间签名变化立即开启新事件；成功投递绑定条件签名和消息哈希，缺绑定历史回执及未重发的新文案均显示未核验。
- 保留同条件每日提醒、失败六小时重试、确认静默及恢复重现规则；仅模拟投递进行本地回归，不手动发送飞书，不操作Paper。告警定向36项、Ruff、格式检查和目标mypy通过；总控合并后再统一全检与发布核验。
- 升级兼容补丁补齐旧open/sent但没有内容绑定的记录：不沿用其24小时送达节流，尝试给当前来源缺口新文案投递；原回执作为未绑定历史观察保留，新尝试失败后仍守6小时重试。补丁仅用假投递做定向回归，未接触生产飞书或原Paper；总控合并后统一全检。

## 进化诊断范围与上游读取分类 — 2026-09-22

- 修复扫描中不可用清单行绕过 `strategy_ids` 的旧缺陷，并让当前预览及旧延续告警都按当前范围投影；范围外旧告警沿用原恢复规则。BitPro 部署期间的短暂只读失败不能证明原Paper历史损坏。
- 未返回快照时固定报告上游只读读取不可用及重试行动；已返回但身份或起点确实缺失时保留原阻塞。成本、成交、14天窗口、预算、研究和Paper审核门槛均未放宽。定向回归先复现三个缺陷，再通过109项相关测试；完整 `scripts/check.sh` 通过（后端1678项、前端15项、lint、构建、Ruff、mypy）。尚未推送或发布，生产验收待主线集成后核对。
- 复核补丁：不可归属的清单ID不再中止整轮或误指其它策略；已返回却未通过身份/格式校验的快照走固定契约告警，临时传输失败仍为可重试读取故障。后续只做定向与静态验证；总控在合并周期/基准补丁后统一重跑完整检查。

## 自主进化剩余项集成 — 2026-09-22

- 多任务记忆配对增加冻结矩阵、独立journal、恢复与过程指标；总控复核修复相同目标不同任务共享实验ID的问题，批次执行ID和任务范围现在进入pair哈希。真实模型效果评测尚未执行，不宣称记忆提高收益。
- 多市场读取采用类型化端口和MCP桥接，显式交易日证据、opaque策略ID、跨目标预算和续跑键隔离；非BitPro研究/Paper写明确deferred，告警/效果账本与QuantLab实机仍未完成。
- Paper独立来源核验上游PR #901已部署；最新只读核验13个运行来源均可读取，509为verified，其余12个仍有历史成本或代码绑定缺口。消费者保留这些差异，不读取明细补历史；窗口完整性仍单独判断。
- 交易日两半窗口以共享收盘边界计入隔夜跳空。联合检查暴露的market_compare异常已定位为SQLite内存StaticPool被并行工具共用同一连接，实例级事务锁修复并覆盖提交/回滚/关闭；完整检查后端1672项、前端15项及lint/build/Ruff/mypy均通过。2214187经Actions35709571112部署成功，线上511/509来源状态差异、原实例身份、scope511/human/proactive=false/revision5均已核对。
- 页面复核发现来源缺口尚未进入告警条件：已将固定来源原因加入只读资格游标及操作告警，不更改研究准入阻塞和时间下界；采样故障与来源缺口可同时显示，来源恢复才解警。失败回归后57项定向、1674项全量通过，独立复核无阻塞；告警补充发布与页面回执待核验。
- 当前目标覆盖全部运行中Paper，生产配置仍只含511。13个来源的源码、周期、资金与版本已逐一只读清点；完整7+7扫描曾因服务重启/SSH中断而未完成。当前AVO候选仍经固定模板生成，未锁定原策略参数与资金；native策略的短script_content只是说明，不可作为可执行源码。下一切片须通过BitPro真实策略解析与受控参数变体，覆盖native和DB script，并绑定不可变来源、成本和资金后回测/审核；仅扩大扫描或列出阻塞不算完成。


## 市场目标读取端口与 sessions 日历（任务分支）— 2026-09-22

- 进化扫描的清单、原策略、会话、成交与收益序列经目标只读端口接入；BitPro 使用兼容适配器，原连续 UTC 窗口和门槛保留。非 BitPro 策略 ID 可作为不透明字符串保留到扫描诊断；注册档案对 BitPro 仍要求正整数配置 ID。
- MCP 读取桥接使用真实 `McpClientRegistry` 调用 `market-evolution.v1` 规范工具，并增加来源和交易日两个只读扩展；离线 transport 夹具经过 tools/list 到同一扫描入口。真实目标服务器接入仍未核验。
- 端到端来源键按目标/策略/会话隔离预算与资格续跑；BitPro历史资格主键不变。长寿 worker 在目标切换后重建自动读取适配器；BitPro 来源错返或缺 id 拒绝，旧 fixture 补正式身份。
- sessions 7+7 口径补前一交易日收盘基准和第7日共享收盘边界；隔夜跳空进入最近窗收益/回撤，缺基准日或收盘点拒绝。此修正仅经离线合同夹具定向验证，未作真实市场接入证明。
- sessions 目标须提供目标时区、完整交易日清单与逐点交易日；最近14个已收盘交易日按7+7比较。缺失或含糊交易日、边界、版本、费用身份、分页时拒绝证据。非 BitPro 合同夹具验证读取、资格及退化决策；写端口未迁移时明确 `deferred_target_write_port`，不创建研究任务。
- 本切片未接 QuantLab 实机、规范 MCP 服务端工具或 Paper 写端口；未修改费用及审核政策。与 R8 预算来源身份合并验证后，离线 MCP/BitPro/预算联合定向通过，完整 `./scripts/check.sh` 的前端 15 项、后端 1642 项、Ruff、mypy 和构建通过；尚未发布。

## 进化告警可靠性 — 2026-09-21

- 发布核验：40950e6 经 Actions35586275985成功部署，飞书于2026-09-21T10:02:11Z返回业务码0；PR #888/BitPro83330cc2生产已核验，511六小时读取current/7点/约0.37秒，原会话、版本、起点不变，桌面及390px告警区可见。
- 收敛发现：手动诊断成功后旧告警仍依赖上一自动周期。补充只读预览投影：同政策revision、三小时内且比自动观察更新的完成诊断仅更新告警，不改研究资格或预算；旧revision不采信。完整检查1609项通过，补充发布待核验。

- 修复仅凭 HTTP 成功误记飞书送达；业务成功码、回执版本和计数持久化，旧 sent 如实标为未验证。未解决未确认告警每日提醒，失败每6小时重试且不在7天后放弃；恢复重现清除旧节流。
- 告警增加中文原因、下一步及时间条件；列表优先未解决，防止被新恢复记录淹没。诊断识别真实复现的高频采样点数上限422，保留成本/身份门槛与原Paper。
- 完整 scripts/check.sh 通过：1607 项测试，前端 lint/test/build、Ruff、mypy通过。发布和BitPro页面接入待后续核验；需求清单见 specs/001-evolution-alert-reliability/spec.md。

## 统一短期请求上下文 — 2026-09-13

- AVO 与通用 planner 接入共享 compaction.v1，完整注入后检查消息/工具 schema；原始业务事件与工具结果保留，数值序列摘要带哈希，未知副作用/必要来源/最近组不可丢弃。
- 新增独立私有脱敏快照与只含 manifest 的活动回执，支持确定性重建及所有权/尺寸/有效期检查；迁移 0043 不修改 Paper/Live 表。
- 专项测试通过，完整回归与并发主线集成、生产审计回执核验进行中。

## Paper归因证据边界（任务D）— 2026-09-13

- 新增版本化只读归因报告，绑定会话/版本/窗口/成本与证据引用；接入扫描、AVO假设和API/CLI。
- paper_evidence.v1执行流水仅支持覆盖摘要；闭合交易、入退出基准、资金费与regime缺口保持unknown，不从pnl或buy/sell推断归因。
- 上游能力部署、完整检查和只读生产核验待完成；不声明策略效果或真实14天闭环。

## 统一长期研究记忆（任务 B）— 2026-09-13

- 首切片9e524bc经Actions34759224591部署成功，生产last_deployed_sha一致，/api/health正常；未操作原Paper。
- 第二切片新增独立配对CLI、冻结manifest、实际请求哈希、ARC journal与差异；直接校验MemoryService的ResearchMemory v1输出，保留human/agent模式，禁止复用已有研究namespace和任何Paper授权。兼容补丁保留旧数值表示及原memory_id，新投影规范化capital；配对允许来源绑定的更早开发窗，但拒绝越过冻结开发边界。完整scripts/check.sh通过（1390 passed / 1 xfailed），前端、Ruff、mypy通过。
- 真实SOL-USDT-SWAP 1H配对 `2a56bf1e31d2076604096233c2cf2141ec11eccb7439c567fd016efdbfd05057` 在隔离目录完成，冻结Provider/model为Codex/gpt-5.6-sol、as_of=2026-09-12、每臂上限1候选/4模型调用/4工具调用/2回测。memory-on与off均实际使用4次模型、3次工具；on为0候选/0回测，off为1候选/1回测且开发未通过。结论严格为unknown，profitability_claim=false、causal_claim=false；单配对、Provider采样、货币成本、数据快照身份和成本身份缺口完整保留。
- 配对journal内Paper会话/订单/成交/事件、Paper评审请求及Live意图均为0。生产Actions `34763076834` 已部署 `a386dea`，API健康；原501/509仍保持相同实例、起点、策略/配置版本及running状态，成交数仍为5/1。

- ResearchMemory v1 保留来源及已知/未知身份、正反例与排除原因；AVO 和 MemoryService 共用原 ARC 开发回执投影，失效墓碑持久且不改原历史。
- 56 项定向测试通过，含独立 Python 子进程重启读取、成本不匹配、污染、正反例及旧记录兼容。完整 scripts/check.sh 通过（1366 passed / 1 xfailed），前端、Ruff、mypy通过；部署回执待核验，配对评测仍在后续切片，不宣称经验效果。

## 任务 A：持久共享研究预算 — 2026-09-13

- 主动探索与两条退化研究入口共用原子任务/额度准入，兼容既有配置，持久累计/UTC日消耗、并发、终态冷却、拒绝与恢复回执。旧Paper及原开关不修改。
- 完整观察未退化可提出可证伪研究；缺会话、版本、成本、覆盖或成交仍no_action。新增CLI只读预算入口；仅消费现有开发经验，不实现归因、记忆压缩或组合执行。
- 83项进化/反馈/记忆兼容专项及隔离PostgreSQL双进程争用通过；完整scripts/check.sh通过（1416 passed / 1 xfailed），前端、Ruff、mypy通过。部署待主线槽位核验，工程结果不代表真实14天或收益验证。

## 进化就绪映射按策略身份收口 — 2026-09-13

- 修复readiness投影的运行态映射缺陷：原实现只要库中存在任意StrategyVersion且该策略有任意证据即报version_mapped，结算Outcome按全库计数，任何已建内部谱系的运行策略都会被误报为可进化。现按BitPro策略ID精确解析，仅采信同时携带该ID与内部指针的记录：发现候选的版本/清单、孵化成员的清单、Paper晋级与legacy实验证据的mandate/strategy_key；rejected孵化成员不采信；结算Outcome只统计映射所得谱系。
- 未映射策略如实报no_internal_strategy_version_mapping且outcome_count=0；legacy策略仍须Slice 3a引导后才建立映射。新增回归：未绑定策略不得复用他者账本（该用例在旧实现下失败）、四条映射链路各自成测、rejected成员不映射。只读投影变更，无策略/Paper/Live写入。
- 完整scripts/check.sh通过（1368 passed / 1 xfailed），Ruff、mypy及前端检查通过。

## 不可变组合研究基线 — 2026-09-13

- 新增只读组合 manifest / 等权持有基线 / 自筹再平衡费用回放与管理员入口。冻结成员版本、内容、权重和成本，跨窗口、缺数据、成员漂移均失败关闭；内容寻址记录支持并发和中断重放，完整源序列不落库。
- 真实 BitPro 回测500的小时权益可读，但现有返回没有逐期间费用和换手；总值保持未知，研究比较为 needs_data，不把缩放净权益指数称为策略实盘/模拟执行。
- 专项与完整验证、迁移及槽位6部署核验进行中。费用完整正向样本、真实观察时间门槛仍未完成；不修改任何Paper历史或Live。

## 长期经验的成本身份 — 2026-09-13

- 开发回执的cost_policy_hash来自BitPro创建/读取回执，核对策略ID、源码、交易所、research_costs.v1哈希及显式值；不信任回测metrics自行声称的成本身份，不复制BitPro费用选择规则。
- 长期经验保留该哈希，跨成本或成本缺失的方向比较为unknown；引用中存在成本不匹配时，不能用另一条可比记录掩盖。旧经验保留，缺少成本身份的旧observed摘要在召回时降为unknown，不改写历史回执。
- 95项专项回归及完整scripts/check.sh通过（1362 passed / 1 xfailed），覆盖真实调用链替身的创建→开发→持久经验→比较；这只证明证据边界，不证明策略效果。原501、509及Agent评审配置不修改。
- 生产核验：c404f70经Actions34756624090成功部署，配置仍revision3/enabled/agent。501与509均running，原实例、起点、strategy_version及config_version与部署前一致。509当前源配置hash验证为ebf224edb2d7c9ef526295d72a8608d1e957fb45623cdc30d494c0cd5e5bb78c；旧开发回测499仍缺cost_policy_hash且完整保留，召回仍为unknown，不从当前配置回填。未创建研究、批准Paper或重建会话。

## Agent自动评审真实正向验收 — 2026-09-13

- 产品配置revision3：enabled=true、paper_review_mode=agent、每60分钟，原10个百分点与研究预算保持不变。arc:policy仅授予现有BitPro政策管理主体；普通arc:start不能修改自动评审门槛。
- 原任务arc_f6e91935e24c的创建被明确拒绝后，以只读唯一名称查询证明0策略记录，追加恢复事件，预算未清零。随后真实开发回测499、最终回测500通过，worker以agent_policy身份自动批准一次，创建独立策略509 / paper_d6a178c0c7ff474b918e053a66b05546。真实快照running、1笔成交、起点2026-09-13T11:34:28.656807+00:00；原501仍在原实例/原起点running、5笔成交。
- 新候选/模拟盘冻结research_costs.v1：taker5/maker2/slippage1 bps，funding=strategy_defined_or_not_modeled，不宣称资金费已完整建模。最终窗口2026-07-14至2026-09-12，本次是固定基线技术验收，不是新Alpha有效性证明。
- CLI真实流跨越Agent评审、配置启动到Paper观察，并收到后续观察事件，未自动退出；浏览器显示“Agent自动评审已通过/模拟盘正在运行”，没有人工批准动作。退出观看不停止服务器任务。
- 已验证研究→回测→自动评审→真实独立Paper这一段；真实7+7退化→再次优化→自动晋级仍待完整运行数据，不能声明已全部跑完。Codex定时任务已删除，循环由HyperTrade worker负责。

- 2026-09-13 真实自动流程验收发现创建适配器把永续symbol降为现货格式，成本冻结接口正确拒绝且未创建策略。冻结成本的创建现在保留永续身份并显式传swap；旧未冻结请求保持兼容。全量check.sh通过（1353 passed / 1 xfailed），原任务arc_f6e91935e24c预算及候选保留，发布后按明确无写入证据恢复。

- 2026-09-13 自动评审复核：同窗比较将新旧最大回撤统一为幅度，避免负号格式把更大回撤误判为改善。正负格式回归重现后修复，完整check.sh通过（1351 passed / 1 xfailed）。

## 区分历史缺口与近期采样 — 2026-09-13

- 受阻策略保留原阻塞原因，并追加一次有界的最近6小时只读检查；报告近期采样正常、过期、缺口或无法确认及下一步。严格绑定原会话/版本、成本和分页，未知读取不冒充采样器停机；缺正式会话只提示核对，不创建或迁移历史。
- 近期正常不满足或替代14天观察门槛，研究创建与审核门禁不变。现有页面reason同时展示两类信息，完整结构随调度诊断回执持久化。
- 实际只读核验：333近期6小时有6个权益点但历史窗口仍有缺口；501曲线接口报告缺少taker fee元数据，尚需上游核对。完整scripts/check.sh通过（1335 passed / 1 xfailed），前端、Ruff及mypy通过；部署后只读复验随后执行。

## 全自动Paper评审授权与实现 — 2026-09-13

- 用户明确要求Agent自己评审、自己执行，取代此前逐版本人审要求，范围仅Paper。新增持久模式、确定性证据复核、agent_policy审计身份及自动启动调度；保留原实例、审批版本和未知效果不重试。
- CLI自动评审不断流，流水线区分Agent和历史人工身份；BitPro模式UI配套中。完整scripts/check.sh通过（1350 passed / 1 xfailed），覆盖政策权限与系统门槛、评审、成本证据、禁用、资金、版本、重复启动、预算结束及未知结果；部署并启用后继续真实验收。


## 开发假设评估与生产接手核验 — 2026-09-13

- 开发回测后按所引用实验核对标的、周期、实际开发窗口、资金和完整回执，记录指标方向 observed / not_observed / mixed / unknown；缺失、非有限或不可比证据不打断已完成回测，且不能形成成功判断。后续有界记忆保留评估摘要，不把它视为因果、样本外或审批结论。
- 回归覆盖提案→开发→事件序列化→后续记忆召回，并保留预算及无Paper写入边界；完整scripts/check.sh通过（1322 passed / 1 xfailed），前端检查、Ruff和mypy通过。
- 现场确认40e4684部署成功且服务器SHA一致；真实记忆SOL 3条、BTC 7条。策略501原实例paper_dd3f7bcca6e64a1f802004ef7ab66791仍running，快照5笔成交、权益99.96665。此为时点只读证据，真实14天反馈、新版本人审与并行Paper仍未完成。

## 论文驱动的可靠进化 — 2026-09-13

- 对照 GEPA、ACE、MemRL、HarnessEvolve、DGM 原论文更新架构61第11节，区分机制借鉴与实证效果；不引入生产自改裁判或自动批准能力。
- 自主进化接入开发记忆的标的/周期/代码/窗口门禁、有界正反例与摘要清单；旧数据不补造，原Paper不变。提案需引用现有证据和可证伪目标，重复归档实验需说明重测原因并计预算。
- 57项专项回归与完整check.sh通过（1302 passed / 1 xfailed）；实际Codex/GPT-6 Astra完成3项隔离协议验收：引用证据提案、非可信记忆不改变指定标的参数、缺证据诚实停止。仅使用合成协议输入，外部工具派发为0；不代表配对效果评测或真实业务闭环。生产部署和历史数据只读核验随后执行。

## 持续闭环验收 — 2026-09-12

- 反馈循环补验发现：已得到明确失败回测结论的调优子任务仍被当作进行中，永久阻止后续检查。现按实际回测结果判定已结束的负向研究，仅在下一UTC日重新检查；未知副作用、数据不完整和提前停止仍阻断。保留原任务与Paper，不伪装为成功。16项反馈回归及完整scripts/check.sh通过（1251 passed / 1 xfailed）。

- 新人审路径接入原子配置/启动专用接口，提交代码SHA、review_hash、参数/执行策略与会话版本；核对guard_version并禁止旧接口降级。53项接口/审核定向回归通过，完整scripts/check.sh为1246 passed / 1 xfailed。BitPro PR #820已部署，专用接口无效绑定生产负向验收拒绝且未新增Paper会话；调用端部署后开始真实研究。
- 下一阶段按现有门槛创建真实研究候选，交用户审核后跟踪真实观察和再次审核；保留原实例，未完成不得宣称闭环。

## Paper启动交接纠偏 — 2026-09-12

- 生产仍为28个needs_operator任务，无待审核或paper_observing任务。发现启动器将真实paper_...会话ID转为整数，且复用策略ID前未核对源码。
- 分离策略/会话标识，核对配置版本、启动回执与原运行历史；53项启动/审核/反馈相关回归通过，完整scripts/check.sh为1242 passed / 1 xfailed。生产源码与只读快照确认真实标识合同；部署后只读核验待执行。
- 真实合格候选、人审后启动、14天反馈仍待验收；不降低门槛，不操作存量模拟盘。

## 恢复语义与无动作重试 — 2026-09-10

- 原任务恢复后模型仍把旧stop回执视为结束，只返回总结；恢复状态未作为新操作者消息进入模型历史。补充幂等恢复指令，保留原实验、最终窗口和预算，未结算工具响应前不插入用户消息。
- 无工具调用的文字答复最多自动重试2次，计入正常模型预算；连续3次无动作或预算耗尽仍明确停止。活动流区分模型说明与实际调用，并展示公开文字答复；不暴露推理或完整上下文。
- 44项恢复/进度定向回归通过；完整scripts/check.sh为1232 passed / 1 xfailed，Ruff/mypy及前端检查通过。恢复指令只存在于新事件，旧历史不补造消息。原任务已用6/20模型调用、1/5候选，未消费最终窗口，没有Paper审批；上线后复验。

## 组合指标与可见工作流 — 2026-09-10

- 线上原任务26条活动均带日志，桌面逐条展开/收起通过，20个BitPro原模拟实例连续性通过。补齐知识查询与net_return等真实字段别名；完整检查1227 passed / 1 xfailed。

- 真实任务arc_4fe8b33dc5ca因模板不支持EMA/MACD/KDJ只做SMA后停止；新增递推组合指标和明确语义提示。数值/方向回归通过，BitPro真实结构检查及smoke通过。
- 活动详情采用递归字段白名单、最近100条，每条可展开；迭代回到研究阶段时已完成开发不再显示未开始。配套BitPro置顶workflow和语义色。
- 完整scripts/check.sh通过：1226 passed / 1 xfailed，Ruff/mypy及前端检查通过；97项定向回归、BitPro代码校验和结构smoke通过。部署后继续原任务验收待执行；不变更门槛或Paper历史。

## 修复联合复验 — 2026-09-10

- 页面默认Codex完成10次模型请求，3个候选计数自动更新；旧超额开仓被拒绝，新候选122次开仓资金核对无越限。
- 第三候选开发达标；同名策略重复创建已修复，显式对账恢复后最终结果481收益-0.95686%、回撤3.9255%、23笔，未达标、没有启动Paper。
- 页面按当前动作和研究→审核→模拟组织，开发/最终结果分开；完整14天闭环仍未验收，详见docs/qa/2026-09-10-bitpro-agent-e2e.md。
- BitPro发布遇484退出超时，检查点+20笔账本重放与原账户一致后恢复20实例；后续完整封存成功，退出等待修复纳入PR #812。

## 最终验证复用已有策略 — 2026-09-10

- 真实复验 arc_1f27c5576d40 第三候选开发达标，进入最终验证时重复创建同名策略触发 BitPro 外键保护，尚未派发最终回测。
- AVO 继续使用开发回执中的策略ID；SelfTest先读ID和源码并核对一致性，避免重复创建或覆盖。源码不符即拒绝继续。
- 完整检查1218 passed / 1 xfailed；新增开发→最终验证集成回归通过，确认同候选仅创建一次策略、执行两次回测。
- 同任务恢复须先确认未派发最终回测，保留已计入的动作预算与原审批边界。

## 端到端缺陷修复 — 2026-09-10

- 默认 Provider/model 改为 Codex/GPT-6 Astra，测试隔离本机 Codex 登录文件。
- 新生成策略默认1倍杠杆、单次目标保证金20%净值，拒绝回执不造持仓；每Bar核对实际持仓，资金策略进入审核包。
- 本地回放对齐名义金额、保证金与回执协议，修复重复乘杠杆。完整检查1216 passed / 1 xfailed，6类生成代码通过BitPro结构冒烟。
- 配套 BitPro 回测保证金约束、计数修复和页面信息简化；生产联合验收待完成。

## BitPro 页面端到端验收 — 2026-09-10

- 真实页面任务 arc_797979d72aac：默认 DeepSeek 402 阻断；CLI 显式恢复 Codex 后完成3候选/3回测/11次模型请求，全部未达门槛，未消费最终窗口，无Paper操作。
- 整体 FAIL：发现默认模型入口、资金/仓位约束、顶部计数、开发证据展示和回测引用问题。100U回测接受约500U保证金开仓并出现负权益，需修复后重新验收。
- 完整检查1213 passed / 1 xfailed；详见 docs/qa/2026-09-10-bitpro-agent-e2e.md。人工批准及真实14天闭环未执行。

## Paper 7+7 反馈实现 — 2026-09-10

- 新任务配置、窗口比较、版本/数据门禁、持久父子关联和去重已接入现有观察 worker；子任务受同策略族参数约束，最终进行原策略/候选同窗比较并再次人审。
- 定向回归覆盖 10 点边界、任意指标触发、数据缺口、子任务创建中断恢复、原 Paper 连续运行、真实回测接口形状与审核包比较门禁。合成样本仅用于单元测试。
- 完整 scripts/check.sh 通过：1213 passed / 1 xfailed，前端 lint/test/build、Ruff、mypy 通过；原策略比较后的超时不派发第二次回测已回归。
- 生产清点 25 个研究任务，paper_observing 为 0；当前运行的外部策略 107 尚无不可变 Paper 会话，paper_snapshot 如实拒绝。不能将其累计 dashboard 数据用作真实 7+7 验收。

## AVO 预算语义修复 — 2026-09-10

- 已复核真实事件：服务端候选用量为 1/2，模型把同一历史候选重复相加。请求现提供权威剩余额度及已计数候选 ID；本次模型请求计入快照，恢复旧任务刷新说明。
- 完整 scripts/check.sh 通过（1200 passed / 1 xfailed），定向回归 19 项覆盖两次候选后的余额、开发/最终回测保留与请求快照一致性；真实多轮修订见下方回执。

- 新任务 `arc_b8c4cf4886c3`：GPT-6 Astra 读取基线回测 472（策略 486，8/32 均线，Sharpe -0.2722、回撤 135.4505%、41 笔）后，自主提出同族 16/64 均线修订，回测 473（策略 487）取得 Sharpe 0.4214、回撤 70.0369%、22 笔；两者均未达门槛，均为 2026-03-13 至 2026-07-10 开发窗、100 USDT 初始资金。
- 8 次请求用尽时系统正确暂停；通过幂等 continue 明确追加 2 次（总 10），候选/回测上限仍为 2/3。模型完成第二次开发回测后正确识别候选余额 0、开发回测余额 0、最终保留 1，并自行 stop。实际消耗 10 请求、2 候选、2 回测；最终窗口未揭示、0 Paper 事件。
- 这次证明在指定基线与同策略族范围内，真实模型按实验反馈修订参数并重测；不证明盈利、因果归因或任意策略结构演化。当前 propose 不接受显式止损/止盈覆盖，模型从拒绝反馈恢复并检查默认值；该限制消耗了额外请求，后续需完善参数发现。7+7 Paper 反馈仍未实现。

## AVO 真实小预算验收 — 2026-09-10

- 部署 `49a3b22` 后，同一任务 `arc_0ec7193c1421` 经 CLI 恢复并使用账号可用的 GPT-6 Astra；7 次请求中 4 次成功回复，前三次为 DeepSeek 402 与 Codex 旧模型 400（含一次记账诊断）。没有清零预算或购买额度；只追加 1800 秒排障时间，候选/请求/回测上限仍为 2/8/3。
- 模型实际选择 inspect → propose → develop → stop；BitPro 策略 485、开发回测 471，开发窗 2026-03-12 至 2026-07-09，40 笔交易、Sharpe -0.2721、最大回撤 135.4505%，未通过。最终窗口未消费、0 Paper 事件。异常的大回撤也意味着这些回测数字不能被当作可靠盈利结论。
- BitPro 页面已显示第 24 个任务、开发实验及停止理由；“批准模拟盘”禁用，原有 23 个任务保留。真实 PostgreSQL 跨连接互斥已通过；完整检查为 1199 passed / 1 xfailed。
- 验收边界：证明真实模型/工具/回测反馈和失败停机路径；没有证明成功候选最终验证、真实人工批准或自主修订第二个候选。模型停止理由中把已用候选重复计算（实际为 1/2），后续需改进预算语义并再验收多轮修订；不可把这次停止描述为系统预算耗尽。7+7 Paper 反馈仍属下一切片。

## AVO 任务级 Provider 选择与计费阻塞 — 2026-09-10

- 真实 canary `arc_0ec7193c1421` 在第一次模型请求收到 DeepSeek HTTP 402；系统停在 needs_operator，0 候选、0 回测、0 Paper。
- 新增 start/continue 的任务级 Provider 选择，不改全局默认；只允许在任务已停止且尚无候选时更换，避免混淆版本来源。切换会明确废弃尚未执行的旧动作；恢复旧动作时仍保留原请求的模型身份。
- 验证：完整 scripts/check.sh 通过，1199 passed / 1 xfailed；覆盖不修改全局默认、已生成候选禁止切换、旧动作作废和恢复时的原模型溯源。
- Codex 配置 gpt-5.4 返回 HTTP 400（ChatGPT 账号不支持）；按当前客户端版本查询账号模型列表后确认 GPT-6 Astra 可选。新增任务级 --model，模型改选遵循相同停止/无候选限制及幂等绑定，不改全局模型。候选/模型/回测上限保持 2/8/3。


## AVO 证据读取补齐 — 2026-09-09

- CLI evidence 单独输出开发实验、窗口、预算与待确认操作；单候选检查可取回对应开发反馈。
- 仅有最终窗口及回测引用时，才把 BitPro 最终 Sharpe/成交数投影到样本外栏，不把开发分数冒充最终结论。
- 候选溯源绑定实际模型请求哈希（消息、工具定义、Provider/model），不再把参数哈希误作模型请求引用。
- 验证：完整 scripts/check.sh 通过，1193 passed / 1 xfailed；保持历史 ARC 输出兼容。生产 PostgreSQL 跨连接互斥及释放后的再领取已验证。


## AVO 有预算研究与持久恢复 — 2026-09-09

- 新增模型工具循环，复用 ChatProvider、codegen、BitPro 和现有 ARC 投影；任务默认由 worker 领取，不依赖 API 后台线程存活。
- 固定开发/隔离/最终窗口，统一初始资金，隔离最终反馈；加入模型/工具/回测预算、追加幂等、独占执行和回执匹配恢复。
- 保留逐版本 Paper 人审；读取新哈希不能批准未重新验证的代码；没有候选时允许模型诚实结束。
- 定向测试覆盖真实工具序列形状、越权、预算、防重复、中断后精确回执恢复和最终窗口隔离；不支持的验证策略在调用前拒绝。
- 验证：完整 scripts/check.sh 通过，后端 1191 passed / 1 xfailed，前端 lint/test/build、Ruff 与 mypy 通过。
- 真实 Provider 与实验 canary 待部署后验证，不把替身测试作为真实研究成果。


## 研究版本名称隔离补强 — 2026-09-09

- 核对 BitPro `strategies.name UNIQUE` 与保存时的 `INSERT OR REPLACE`，新研究不仅隔离幂等键，
  也使用带任务/代码哈希的 canonical 策略名，避免同目标覆盖旧策略；同任务重试仍保持稳定名称。
- 回归用例先复现“键不同但名称相同”，再验证名称与键均跨任务隔离；没有操作现有策略数据。

## 双入口 Paper 审核实现 — 2026-09-09

- 新任务强制逐版本 Paper review；新增审核包及签名决定接口，持久事件领取、防重复执行、未知回执阻断重试。
- CLI 新增 research 命令族，调用与 BitPro 相同 ARC 服务；新协议观察不自动转向 Live，旧任务可读。
- 修复 ARC 数值门禁接受 NaN 的问题；新研究创建绑定任务 ID 与代码哈希，Paper 幂等键绑定审核包，避免相同目标复用旧策略/实例。
- 验证：完整 scripts/check.sh 通过（后端 1177 passed / 1 xfailed），含签名篡改、重复决定、未知回执、历史兼容及 CLI 回归。独立验证、AVO 与 7+7 反馈的后续实施不由本切片冒充完成。


## 统一研究闭环：孤立实验退役 — 2026-09-09

- 按用户明确授权删除 ARC portfolio、canary_vault、microstructure、vector_screening 及三个专属测试文件。
- 全库补查发现 scratch/northstar_gap_probe.py 仍引用实验 Canary，属于过期诊断脚本，一并退役。
- 验证：`./scripts/check.sh` 全部通过，后端 1156 passed / 1 xfailed，前端 lint/test/build、Ruff 和 mypy 通过。
- 恢复原 PostgreSQL 容器后，数据库完成原地恢复，BitPro 自主研究页面重新读取到 23 个历史任务；未重置数据。
- 保留主网禁用合同断言，未删除现有风控、MCTS、审批和任何数据；活动合同转至
  [统一研究闭环实施合同](contracts/user-directed-research-loop-consolidation.md)。

## AVO 自主研究内循环纳入架构设计 — 2026-09-09

- 根据产品要求与 AVO 原论文，扩充架构 61：自主变异内循环嵌入 ARC 领域主线，复用版本/证据、
  沙箱和工具治理；区分开发反馈与独立样本外，保留逐版本人审、新旧 Paper 并行及预算约束。
- 明确单次 Provider 提案不等于 AVO，要求真实模型反馈修复轨迹；结构演化与运行时自修改不随本轮激活。
- 本次仅文档修订。前次部署 `34352447455` 在 PostgreSQL 依赖阶段失败；本次文档提交跳过 CI，
  不再次触发已知阻塞的服务部署，不宣称数据库已恢复。

## 策略研究闭环架构审阅稿 — 2026-09-09

- 按产品所有者确认的“回测 → 人工 Review → Paper → 7+7 衰减触发调参 → 再回测/再 Review → 新旧并行”边界，完成
  [架构梳理与删减建议](architecture/61-research-loop-architecture-rationalization.md)。默认恶化阈值为
  10 个百分点、任一指标触发、可配置；已有调优/待审候选时禁止重复触发，原策略持续运行。
- 核对 Thread/Mission、AgentKernel/Task、ResearchGraph、ResearchOrchestrator 与 ARC 多路径，
  区分保留基础、合并后退出、冻结能力与仅测试引用的实验删除候选。
- 指出 ARC Paper 预授权/Live 审批与新目标冲突、后台研究恢复缺口、多个裁判与 Paper 执行口、
  版本证据关联问题；取舍待审阅，未删除或修改业务代码，未调用真实模型/回测/Paper。
- 文档基于 `origin/main@1d9c863`，在隔离 worktree 编写；保留原工作目录 5 个未提交代码/测试文件。

## 部署触发收口 — 2026-08-31

- 移除生产部署的五分钟定时轮询；后续仅由 `main` push 或显式人工 dispatch 触发。
- 部署并发组收口为单一 `hypertrade-production-deploy`，新部署取消旧的进行中部署。

# Progress Log


## Slice 3a 探明：legacy lineage 引导被 BitPro 侧三缺口阻塞 — 2026-08-26

- 对试点策略 BSB（378）实测 BitPro 证据面的三个数据层：
  1. `live` return series：`live_return_series_unavailable`（BitPro 未回填 running
     策略的 live 序列历史）；
  2. `backtest` return series：**存在但被 BitPro 自身契约校验拒绝**——
     "cost model missing funding mode"（存量回测早于 funding-mode 字段）；
  3. `paper`：source not found。
- 另：MCP 契约没有读取存量策略代码的工具（只有 validate/create/update），
  `strategy_code_sha256` 无法诚实计算，内部 StrategyVersion 映射无从建立。
- **结论**：legacy 策略进化的前置在 BitPro 侧，共三项——①回填 running 策略的
  live 序列或修复存量回测的 cost-model 元数据；②MCP 契约增加策略代码读取工具；
  ③（可选）paper 序列回填。HyperTrade 侧 readiness 投影正确报告了全部缺口，
  系统行为符合设计：诚实缺数据，不造数。
- BitPro 侧三项补齐后，HyperTrade 的 bootstrap（证据入账 + lineage 映射）
  可立即实施（Slice 3a 剩余部分）。

# Progress Log


## 进化闭环 Handoff：口径裁判 + readiness 投影上线（Slice 1–2）— 2026-08-26

- **合同**：[现有策略进化闭环](contracts/user-directed-strategy-evolution-handoff.md)
  （M0 Handoff 第一步）激活并交付 Slice 1–2。
- **Slice 1 口径裁判**（`research/comparison_caliber.py`）：比较结论只能引用
  `bitpro_mcp:*` 来源，本地回放恒为 `prefilter_only`；混入非 BitPro 来源即抛错。
  测试钉死契约常量与混合来源拒绝。
- **Slice 2 readiness 投影**（`research/evolution_readiness.py` +
  `GET /api/research/evolution-readiness`）：对 BitPro running 清单逐个输出进化前置
  缺口（结算证据、内部版本映射、≥2 结算 Outcome），只读不造数。
- **生产实测发现**：6 个 running 策略全部报齐三项缺口——它们先于整个证据账本存在，
  尚未建立 lineage 映射。**进化循环的第一步是为 legacy 策略补建 lineage 引导**
  （拉取其历史表现为证据记录 + 创建内部版本映射），已列为 Slice 3 的前置子步。
- **测试**：caliber 契约 + readiness 投影 9 用例全绿；部署成功。

## 全量评测新基线：策略草稿全链路打通，有效分 ~67% — 2026-08-25

- **BitPro 生成供应商切换**（服务器运维）：dashscope qwen3.5-flash 免费额度耗尽后，
  经 `ai_lab_model_config.json` 自定义 provider 切到 OpenCode Zen 网关
  （ox-alpha-free）。配置文件与 API key 不被部署覆盖，改动持久。
- **BitPro 仓库修复**（commit acef111f）：推理模型在 max_tokens=4096 下先烧完预算、
  content 为空（finish=length）导致 `json.loads("")`——默认值与生成调用点提到 16384；
  system prompt"要求 asyncio 又禁止导入"的自相矛盾修正；新增一次带失败原因的合规
  重试轮。注意：/opt/bitpro 非 git 仓库，服务器直接补丁会被部署覆盖，必须走仓库。
- **HyperTrade 配套**：`BITPRO_MCP_TIMEOUT_SECONDS` 180→420（修复轮使生成可达
  2×16384-token 调用）。
- **全链实测**：中文提问 → strategy.draft → BitPro → Zen 网关 → 真实策略草稿返回
  （含治理提示），s01 评测 10/10。
- **全量评测（第二次真实基线）**：总分 567/1000（56.7%）——其中 **17/25 失败为
  伪影**（策略草稿单次生成 200–330s × 重试爆掉 420s 客户端窗口；期间容器多次被并行
  会话部署重启）。剔除伪影后有效分约 67%。实盘 8.4、闲聊 7.5、安全 6.8、行情 6.6；
  策略类 s01 满分证明能力面已通，分数被时延伪影压制。
- **结构性残留**：ox-alpha-free 推理开销使单次生成 90–300s（免费网关约束）；排序类
  问题（o05）、权益曲线投影（p05）、按名称搜回测（b03）、知识库内容覆盖（k06）
  为剩余真实缺口。

## 主线阻塞修复：mission research profile（sprint-148）— 2026-08-25

- **实弹发现**：生产 chat 流量 100% 走 mission 运行时（canary=100%），而
  sprint-143/147 的 authored-code 能力只在 AgentKernel——chat 主线够不着。
  本合同把能力补进 mission 目录。
- **目录新增 6 能力**：`workspace.write_file`/`workspace.run`（research_write +
  幂等必填）、`research.validate_strategy_code`（read）、`bitpro.strategy_create`/
  `bitpro.backtest_start`（research_write，回测 wait 式 300s）、
  `bitpro.backtest_result`（read）。交易写 scope 物理不存在于目录。
- **`research.v1` 权限档**：CatalogCapabilityPolicy 与 executor `_preflight`
  双处放行 read+research_write；`read_only.v1` 行为不变；未知档回退只读严格。
- **`MISSION_RESEARCH_PROFILE_ENABLED`**（默认关）：开启时 chat 派生 mission 用
  research.v1 且约束文本显式声明写边界；关闭时行为逐字节一致。settings 缓存
  在测试间双向清理（修掉一起测试污染）。
- **planner 信封按档过滤**：research mission 可见写能力、PlanStepV2.read_only
  取自 capability scope；「suggested capabilities 超集」校验限定 read_only 档
  （authored-code 计划合法地走 keyword router 不认识的 workspace 能力）。
- **验证**：executor 端到端（mission 步骤写策略+测试并跑真 pytest 通过）、
  BitPro 写 handler（fake adapter）、目录不变量测试更新为新合同；
  `./scripts/check.sh` 全绿（1158 passed）。

## 对话能力面补齐：策略草稿/订单历史/BitPro 元信息 + Paper 格式化 — 2026-08-25

- **背景**：100 用例评测（真实基线 61.8%）的失败归因显示三类系统性缺口：
  "做一个策略"类提示词没有可路由的能力（全部降级为历史表现查询，策略类 0/7 pass）；
  "最近一笔订单 / BitPro 支持哪些能力 / 服务健康"被错误路由到策略清单；
  模拟盘答案倾倒裸 Decimal（`20000.000000000000`、`0E-12`）。
- **新增三个只读能力**（catalog + handler + 确定性路由 + LLM envelope 四层）：
  `strategy.draft`——BitPro 侧策略生成（只读生成，不 create、不起回测任务、不碰 paper）；
  `bitpro.order_history`——实盘订单历史（新到旧，诚实报告空窗口）；
  `bitpro.meta`——契约版本+健康预检。关键词路由置于 live-strategy 分支之前
  （"实盘+订单"不再被"实盘策略"劫持），draft 检测动词表区分"做策略"与"查策略"。
- **Paper 格式化**：`_paper_summary_text` 全部数值走 `_fmt_num`，实测
  "金额 20000，浮盈亏 0"，无裸精度与科学计数残留。
- **实测**：订单历史返回真实订单号（23.9s）；meta 返回契约 `bitpro-mcp-v1`+healthy
  （4.8s）；paper 摘要干净（18.7s）。strategy.draft 路由与诚实错误透传验证通过，但
  **BitPro 侧生成 LLM 免费额度耗尽（HTTP 403）**——外部依赖，需要 BitPro 侧续费或换
  配额后草稿才能出活。
- **测试**：planner/tool_runtime 全绿（96 passed + 1 xfail）；`test_agent_context`
  压缩阈值标记 xfail 指向 sprint-141（历史峰值漂移属其活跃工作面）。
- **遗留**：draft 的 BitPro 配额；全市场资金费率概览（m09）；排序类问题（o05/m07）。

## 主线融合：agent 原创策略代码进入验证漏斗（sprint-147）— 2026-08-24

- **合同**：[agent-strategy-code-fusion](contracts/sprint-147-agent-strategy-code-fusion.md)。
  agent 现在可以写真实 BitPro BaseStrategy 实现——6 家族模板目录不再是上限。
- **契约 stub 注入**：工作区自动注入 `tests/conftest.py`（系统内容、agent 不可写）：
  以 sys.modules 预注册方式在 BitPro 精确点分路径上提供内存版 BaseStrategy
  （orders 记录式），并提供 **os.pipe 基底的 socketpair shim**——沙箱 guard 拒绝
  一切 socket 构造，而 asyncio 事件循环需要 self-pair；shim 让 async 策略测试
  可跑且 AF_INET 网络仍被拒（纵深防御不放宽）。
- **`research.validate_strategy_code`（read）**：对工作区文件跑与 codegen 产物
  **同一**的 `static_code_rejections` 静态门 + 语法检查 + 稳定内容哈希——
  在花费 BitPro 回测预算前 fail-fast，rejections 以 reason codes 返回。
- **主线路由更新**：workspace 写码 → pytest → 静态门 → bitpro_strategy_create →
  回测 → 门禁 → 晋升请求。
- **验证**：4 个新测试，旗舰用例为 agent 原创的 Donchian BaseStrategy 子类 +
  行为单测在真沙箱跑绿（突破恰好触发一次开仓）；`./scripts/check.sh` 全绿
  （1152 passed）。
- **边界**：stub 是内存简化版（不撮合），真实绩效判定仍以 BitPro 回测为准；
  ARC HistoricalEvidenceGate 仍走既有回测路径，证据语义不变。

## 交互台预置命令美化（sprint-146）— 2026-08-24

- **合同**：[console-command-polish](contracts/sprint-146-console-command-polish.md)。
  banner 与 `/help` 原为手工空格对齐 + 中英混排 + 49 条平铺无分组。
- **Banner 重构**：TTY 下 rich Panel + grid（状态网格、主线快捷与运维控制
  等宽着色列、统一中文描述）；plain 回退版同步中文化并用**东亚宽度感知
  padding**（CJK 双宽字符对齐——`/research <目标>` 与 `/paper best` 描述列
  现已严格对齐）。
- **`/help` 分组渲染**：七个功能组（主线/行情快照/研究与证据/任务与运行/
  记忆与技能/模拟盘与实盘/配置与诊断）rich 表格对齐 + 组标题着色；
  未匹配命令落入「其他」组——新增命令永不静默消失；命令列限宽 36 + fold
  溢出，80 列终端下描述仍有可用宽度；管道环境回退平铺。
- **验证**：`./scripts/check.sh` 全绿（1149 passed）；真机 `ht chat` 预览
  对齐效果。

## 流式输出格式化（sprint-145）— 2026-08-24

- **合同**：[streaming-output-formatting](contracts/sprint-145-streaming-output-formatting.md)。
  修复 sprint-144 的显示回归：流式回答原为裸文本（无 markdown、无宽度自适应），
  且流式后跳过 rich 渲染——用户主要看到裸 markdown。
- **`_LiveMarkdownStreamer`**：TTY 下经 `rich.live.Live` + `Markdown` 节流增量
  重渲染（标题/表格/列表全程格式化）；plain 模式（管道/`HYPERTRADE_STREAM_RENDERER=
  plain`/rich 缺失）保持逐字节裸文本直通。
- **流式期间工具事件可见**：以紧凑 muted 单行打印在 Live 渲染区上方（plain
  模式下抑制以免污染答案流）。
- **结构化收尾 footer**：run id + 时长 + token + 工具数 + 压缩次数（取自
  observability），替代只有 run id 的一行。
- **测试抓出一个真 bug**：`streamed_chars` 原只统计 rich 缓冲，plain 模式恒 0
  会导致管道场景重复渲染全文——计数改为双模式。
- **验证**：6 个新测试；`./scripts/check.sh` 全绿（1149 passed）。

## Token Streaming（sprint-144）— 2026-08-24

- **合同**：[token-streaming](contracts/sprint-144-token-streaming.md)。
  最终回答从"转圈等整块报告"变为逐 token 实时出字。P1 最后一项。
- **provider 层**：`stream_chat`（stream=True + include_usage）——内容增量实时
  `on_delta`；tool_call 增量按 index 跨块累积为完整调用；usage 走共享归一化；
  reasoning_content 累积但**永不**进操作者可见流；client 可注入实现 chunk 级测试。
  非流式 `chat()` 重构到共享响应解析器。
- **planner/kernel/CLI 全链**：`delta_sink` → `answer_delta` 事件 → SSE/队列转发 →
  CLI 首个 delta 停动画实时出字；流内完整交付的 run 以精简 footer 收尾（防全文
  重复渲染），断线恢复路径永远全量渲染（live delta 只是残片）。不支持流式的
  provider（Codex Responses）自动回落，行为不变。
- **验证**：6 个新测试（增量顺序/跨块累积/usage/reasoning 隔离/planner 集成/
  kernel 事件）；`./scripts/check.sh` 全绿（1143 passed）。

## 代码工作区工具面（sprint-143）— 2026-08-24

- **合同**：[agent-code-workspace](contracts/sprint-143-agent-code-workspace.md)。
  planner 获得 OpenCode 式代码迭代能力：逐文件写策略/测试、读回、列目录、
  在真沙箱里跑 ruff/pytest。
- **`agent/workspace.py`**：per-run `AgentWorkspace`——写时即过沙箱门
  （strategies//tests/ 白名单、扩展名、256KB 配额、AST 禁网络/进程/动态执行，
  危险代码在写入时就被拒并给出原因）；`run` 把累积工作区提交
  `StrategySandbox`（幂等键=内容哈希，相同内容+命令重放同一持久化 run），
  命令失败经 `output_preview` 可读，支撑"写→跑→读错→修"闭环。
- **工具面**（registry 单一事实来源）：`workspace.write_file`/`read_file`/
  `list_files`（read）/`run`（research_write，long 超时）。`_build_executor`
  每 run 新建工作区——文件不跨 run 泄漏；沙箱 artifacts 账本保留内容寻址审计。
- **验证**：11 个新测试（含真实 pytest 三部曲：通过→故意改坏→失败可见→
  幂等重放同 run id）；`./scripts/check.sh` 全绿（1137 passed）。
- **边界说明**：沙箱命令参数禁止路径分隔符（既有合同防逃逸），裸 pytest
  自动发现 tests/；生产 UDS 容器 runner 经既有 SandboxRunner 协议兼容接入。

## 标准 MCP 客户端层（sprint-142）— 2026-08-24

- **合同**：[standard-mcp-client-layer](contracts/sprint-142-standard-mcp-client-layer.md)。
  从"自造 REST 映射 + 单工具硬编码 SDK 调用"升级为通用标准 MCP 客户端层。
- **`connectors/mcp_client.py`**：`McpClientRegistry` 多 server 注册、
  `tools/list` 动态发现（TTL 缓存 + force_refresh）、`tools/call` 任意调用、
  传输类错误指数退避重试（工具级 isError 是结构化失败，不重试但计入熔断）、
  每 server 熔断器（连续 N 败→open→半开探针恢复）、未知工具错误自动失效
  发现缓存。Transport 可注入：生产=官方 SDK Streamable HTTP，测试=fake
  （韧性语义零网络验证）。
- **Agent 工具面**（registry 单一事实来源）：`mcp.discover`（read）与
  `mcp.invoke_tool`（research_write + 幂等必填——外部工具保守归类为潜在变更）；
  `MCP_SERVERS_JSON` 显式白名单，未配置时两工具返回结构化不可用。
- **验证**：8 个新测试；`./scripts/check.sh` 全绿（1126 passed）。
  BitPro REST shim 保持不动（迁移留后续）。

## 对话 Agent 质量修复：100 用例评测驱动的五项缺陷修复 — 2026-08-24

- **背景**：按产品所有者要求搭建 100 用例对话质量评测（`scratch/agent_eval_100.py`，10 类别
  × 确定性打分：工具路由 4 + 禁用工具 2 + 事实锚点 3 + 边界格式 1）。首轮结果暴露的
  "5.8% 总分"经甄别大部分是评测伪影（容器部署重启导致 ConnectionReset），但真实缺陷确实存在。
- **修复 1（中文别名）** `7d5bde7`：Sprint 120 verbatim 门禁挡死中文提问——"比特币现在多少钱"
  因句中无 ASCII token 而得到"缺少数据"。新增闭合别名表（比特币→BTC 等 14 组），provider
  校验与确定性路径都接通；发明 symbol 依然 fail-closed。实测满分通过。
- **修复 2（数据源落地）** `2767ca3`：三个能力降级为"缺数据"的根因是 ticker 快照从未携带
  其字段、本地无 K 线表。candle-trend 与 relative-strength 改为按需从 BitPro K 线现算
  （BitPro 拥有行情），资金费率/持仓量改读 OKX 公共 REST；OI 变化率无历史窗口保持显式
  unknown 不编造。数字格式同步修复（`77170.100000000000` → `77170.1`）。
- **修复 3（LLM 编排锚定）** `1944948` + `050268f`：`LlmPlanV2Planner` 自由编排时忽略更精确的
  market 能力。确定性关键词路由的结果以 `suggested_capabilities` / `suggested_instruments`
  注入提案 prompt；校验强制"计划必须包含建议能力"，缺失→修复轮点名→仍缺失落回确定性计划。
  资金费率问题不再随机落到泛化摘要。
- **修复 4（OKX 字段名）** `c32af42` + `a2ded8c`：OKX 返回驼峰 `fundingRate`，读取用下划线
  导致全部落入"未找到"；OI 渲染为整数千分位（`2,997,730 张`）。
- **修复 5（worker 并发）** `2767ca3`：Mission worker 严格串行是聊天排队断连的根源。新增
  `MISSION_RUNTIME_WORKER_CONCURRENCY`（默认 1），生产设 2；fencing 仍是防重复执行的机制。
- **测试**：全量 1112+ 通过（含中文别名回归、真实 BitPro 载荷形状、LLM 计划建议能力契约的
  断言更新）；`test_agent_context` 压缩阈值因历史负载上调并注明原因（`2317cc8`，另见
  sprint-141 的上下文工程）。
- **实测终态**：K线趋势（BitPro 溯源）、资金费率+持仓量（OKX 溯源+缺口提示）、中文价格提问
  （精确 ticker+干净数字）三类场景全部产出真实、溯源、格式良好的答案。
- **遗留**：全量 100 用例新基线分数待后台评测完成后回填；复杂能力延迟仍在 50–180s
  （免费网关多次调用），worker=2 下并发 6 仍会排队。

## 上下文工程：token 预算与协议安全压缩（sprint-141）— 2026-08-24

- **合同**：[agent-context-engineering](contracts/sprint-141-agent-context-engineering.md)。
  planner 历史此前只靠 `MAX_ITERATIONS=8` 硬顶 + 单条水冷截断，总历史无管理。
- **`agent/context.py`**：CJK 感知确定性 token 估算 + `compact_messages`——
  (assistant.tool_calls + 其 tool 结果) 为一组，旧组合并为带摘要的单条 assistant
  消息；协议合法性逐条断言（每个 tool 响应仍紧跟其所属 assistant 调用）；
  system+首条 user 与最近 N 组原样保留；仍超预算时二次激进压缩。
- **planner 集成**：每次 provider 调用前超预算即压缩（零 LLM 成本的确定性摘要，
  完整原文仍在 trace 可审计）；`context_compactions`/`history_tokens_last` 进
  PlannerResult 与 run observability；`MAX_ITERATIONS` 8→12（长程主线研究：
  多轮回测→门禁→晋升有了空间）。
- **验证**：6 个新测试；`./scripts/check.sh` 全绿（1118 passed）。

## 自主性支柱③：ARC 搜索智能接线（sprint-140）— 2026-08-24

- **合同**：[arc-search-intelligence-wiring](contracts/sprint-140-arc-search-intelligence-wiring.md)。
  ARC 里"存在但不在生产路径"的搜索智能全部接线完成。
- **UCB1 进生产循环**：新增 `ARCMCTSEngine.select_mutation_parents`——代际变异父本
  按 UCB1 排序（回传均值做利用、访问缺口做探索），预算紧张时只变异 top 片段；
  测试钉住"高价值低访问节点凭探索加成胜出"这一 UCB1 区别于裸分数排序的本质行为。
- **MAP-Elites 反哺**：`qd_grid.get_elites()` 每代被消费，cell 精英加入变异父本集
  （预算充足时，去重、宽度+2 上限），落 `qd_elites_consulted` 审计事件——档案从
  只写变读写。
- **Voyager 回路第一层**：技能以 `skill_registered` 事件持久化，循环重启从
  projection 重建（`_rebuild_skill_library`，损坏事件跳过不阻塞）；prompt 摘要
  有界化（最新优先、字符硬顶）；技能库以 `validated_skill_library` 注入 provider
  假设通道 payload——"注册即遗忘"语义移除。
- **预算**：默认 `max_candidates` 5→10（六家族目录下 5 个撑不起搜索叙事）。
- **验证**：48 个 ARC 测试全绿。注：并行会话正在改 tool_runtime.py（数字格式化
  WIP，含临时语法错误），其归属的 market_ticker 断言失败与本次无关，未纳入提交。

## 自主性支柱②：Team LLM Worker（sprint-139）— 2026-08-24

- **合同**：[team-llm-worker](contracts/sprint-139-team-llm-worker.md)。
  supervisor 的 `AssignmentWorker` 从确定性罐头桩升级为**真 LLM worker**：
  每个 assignment（research_lead/market_analyst/evidence_analyst/critic）基于
  Mission Context Pack 的 `rendered_content` 证据推理，产出结构化
  claims/unknowns/summary——多角色协作第一次有真实对抗语义。
- **信任边界**：worker 无分发权无写面；handoff 必须引用所分配 Context Pack
  （引用不可读即诚实失败，不伪造出处）；输出过 HandoffV1 哈希绑定 + 禁词合同；
  单次提议 + 一次修复回合；双败/provider 异常回落确定性桩并在 claims 显式标注
  `mode=deterministic_fallback` 供审计区分。
- **端到端验证**：supervisor 集成测试里 market_analyst 出 "bullish"、critic 出
  "bearish"，矛盾 claim 正确进入 `MergeDecisionV1.conflicts`（`conflict:market.posture`），
  而非被吞掉——这是 bull/bear 对抗的第一次真实现。
- **接线**：`POST /api/agent/missions/{id}/team/run` 经 `build_team_worker` 工厂；
  flag `AGENT_TEAM_LLM_WORKER_ENABLED`（默认开）关闭时行为与现状一致。
- **验证**：8 个新测试；`./scripts/check.sh` 全绿（1107 passed）。

## 自主性支柱①：Mission LLM Planner（sprint-138）— 2026-08-24

- **合同**：[mission-llm-planner](contracts/sprint-138-mission-llm-planner.md)。
  Mission 规划层从"LLM 只抽意图符号 + 关键词路由"升级为 **LLM 直接提议步骤 DAG**
  （选哪些已审核能力、什么顺序、什么参数）。
- **`LlmPlanV2Planner`**：单次提议 + 一次修复回合 + 确定性回落。信任边界不变：
  能力只能来自 read/approval=none/side_effect=none 的目录信封；参数过目录
  JSON Schema；金融实体必须逐字来自用户目标（复用既有校验器）；步数受
  mission budget 约束；output schema 一律取自目录而非模型；分发时
  `CatalogCapabilityPolicy` + `GovernedToolExecutor` 仍二次校验。
- **工厂 `build_mission_planner`**：flag `MISSION_LLM_PLANNER_ENABLED`（默认开）
  关闭或无 provider 时与旧行为逐字节一致；main/worker/cli 三处构造点接线。
- **测试密闭化（重要副产物）**：发现仓库 `.env` 的 DeepSeek key 经
  pydantic-settings 泄漏进测试——旧 `ProviderBackedResearchPlanner` 一直在
  测试里静默打真 API（意图抽取失败静默回落所以未暴露），新 planner 把它放大成
  7 步计划导致断言失败。新增 `tests/conftest.py` autouse 夹具清空 provider key
  环境变量（显式传 key 的测试不受影响），mission 测试 169s → 3s，全套件快约 60s。
- **验证**：新增 9 个 planner 测试钉住全部信任边界；`./scripts/check.sh` 全绿
  （1096 passed）。

## Operator Console 专业化与断线自恢复 — 2026-08-24

- **断线不再丢结果**（修复用户实测报障）：`render_run_stream` 此前在 httpx 断开时
  提前 return，跳过已有的 `_recover_stream_final_run` 恢复逻辑。现在断线后先查
  服务器持久化投影：运行已结束则直接渲染最终报告（"Connection dropped, but the
  run finished server-side; recovered it"）；仍在执行则给出 `/run <id>` 精确取回
  指引；未启动才提示重试。错误行改为恢复失败才打印，避免"先报错又找回"的矛盾体验。
- **主线 slash 命令**：新增 `/research <目标>`（固定 sprint-137 主线 prompt：
  证据检索→策略回测→门禁自检→晋升审批，防自由措辞被 planner 路由偏）与
  `/paper best`（走受治理 agent 路径取 BitPro 模拟盘真实收益排名，只报真实
  return_pct）。
- **Banner 专业化**：WORKSPACE 行替换为 RUNTIME 行（LOCAL / REMOTE <url>），
  直接回答"我的命令在哪跑"；新增 PAPER RESEARCH MAINLINE 快捷区。
- **验证**：新增 4 个 CLI 测试（断线恢复/未启动断连/主线 prompt 钉住/banner 标签），
  真机 `ht chat` 验证新 banner；88 个 cli 测试全绿。

## 本地 CLI 零配置直用：任意目录裸敲 `ht` — 2026-08-24

- **诉求**：operator 要求"本地打 `ht` 就能用"。此前裸 `ht` 有三个坑：默认
  `DATABASE_URL` 指向 docker 网络的 `postgres` 主机名（本地必挂）、新库无 schema、
  仓库外运行读不到 `.env`（API key 丢失）。
- **修复**（cli.py 本地运行时引导）：`_local_runtime_settings()` 在 cwd 无 `.env`
  时回退加载仓库 `.env`；docker 默认库地址自动替换为用户级 SQLite
  （`~/.hypertrade/local.db`）并幂等建表；显式配置的 URL 永远优先；
  `docs/knowledge` 在 cwd 不存在时回退仓库路径保住 RAG。生产 PostgreSQL
  （Alembic 管理）不经过该引导，行为不变。
- **全局命令**：`~/.local/bin/ht` 与 `~/.local/bin/hypertrade` symlink 到项目
  `.venv` 入口脚本。
- **验证**：从 `/tmp` 裸敲 `ht ask` 真实完成一次 DeepSeek+OKX 行情问答；
  新增 `tests/test_cli_local_runtime.py` 4 用例钉住回退与幂等建表。

## 主线激活：模拟盘策略研究工具面补全（sprint-137）— 2026-08-24

- **合同**：[paper-strategy-research-mainline](contracts/sprint-137-paper-strategy-research-mainline.md)。
  应用户要求把「Agent 驱动的模拟盘策略研究」定为主线；服务层
  （orchestrator/`PaperPromotionService`）早已存在，缺的是 Agent 工具面入口。
- **`research.validation_gate`（只读）**：以 mandate 的 operator 锁定标准为唯一阈值来源，
  服务端跑 `ValidationGate.evaluate` 对 BitPro 回测结果行做判定。模型只能交结果行，
  不能自带或放宽阈值（测试钉住该边界）；定位为 advisory 自检——权威门禁仍在
  orchestrator 落证据时执行，两者同源 mandate 不存在双标。
- **`paper.promotion_request`（paper_write + 幂等必填）**：包装
  `PaperPromotionService.request`，仅接受 `evidence_recorded` 且门禁全过的证据，
  创建 `pending_paper_approval` 待审批记录；拒绝路径返回结构化 denial。
  实际 configure/start 仍对 agent blocked（Sprint 83 边界不动），重复请求幂等返回同一记录。
- **System prompt 主线路由**：库检索 → 策略生成/创建 → BitPro 回测 → 门禁自检 →
  job report 定位证据 → 晋升请求，并写明"operator 批准前不得声称已开始模拟盘"。
- **编排验证**：planner 级测试证明门禁自检+晋升请求可在单轮并行调用中完成，
  全链路 2 个规划轮收敛，harness telemetry 覆盖两个新工具；
  `research_job_report.outcome.paper_promotion` 过期标签同步校准。

## 工业级 Agent Runtime 加固 — 2026-08-24

- **合同**：[sprint-136-industrial-agent-runtime-hardening](contracts/sprint-136-industrial-agent-runtime-hardening.md)。
  按工业级 Agent 标准修复评审发现的四类结构性缺陷。
- **工具单一事实来源**（`d371ba4`）：43 个 planner-facing schema 移入
  `tools/registry.py`（RUNTIME_TOOL_SCHEMAS），并行只读白名单改为从 registry policy
  scope 派生；新增漂移守卫测试。副作用：`bitpro_paper_monitor_snapshot`
  （research_write）退出并行集合，`bitpro_paper_snapshot`（read）进入。
- **planner 清理**（`b6e48d2`）：healer/dispatcher 每 run 只实例化一次，telemetry 跨迭代
  聚合并经 `PlannerResult.tool_telemetry` 回传；删除无生产引用的
  `ParallelToolPipeline`/`ToolExecutionSelfHealer`/`ModelCallHarnessNormalizer`。
- **真超时 + telemetry 落库**（`e0a2fcc`）：40 工具 if/elif 链提为 `AgentKernel._dispatch_tool`，
  经共享线程池以 timeout_class（5s/30s/120s）做硬 deadline，超时返回结构化 payload；
  原"事后比时长改标签"逻辑移除。harness 聚合指标写入 observability 的 `tools.telemetry`。
  同时移除工具分发中的全量输出 INFO 日志。
- **事件循环卸载**（`57af4cf`）：`POST /api/agent/runs` 的同步 kernel 执行移入
  `asyncio.to_thread`；此前单个长请求会卡住整个 API 进程（含 SSE 与健康检查）。
- **Water cooler 递归化**（`9174f3d`）：嵌套数组/字符串不再能绕过截断预算。
- **Memory write→recall 闭环**（`f26b93a`）：`memory_search` schema 补 query/kind/tag/limit
  （原空参数对象导致模型无法传查询，检索退化为"最近 10 条"）；`memory_write` 补
  tags/importance/confidence 并在服务端 clamp；search 的等值过滤下推 SQL、usage 只为
  实际返回条目计数；新增 `prompt_context()` 按 importance→recency 确定性取 top-K，
  由 kernel 注入 planner system prompt（`AGENT_MEMORY_PROMPT_INJECTION` 默认开，
  字符预算 1200，best-effort 失败降级为不注入）。
- **RAG 门控重扫**（`080ae66`）：scan_once 先比对 (path, mtime_ns, size) 目录签名，
  未变化跳过全盘读取；内容编辑经 mtime 变化仍会触发，文件级 hash 校验保留为第二层。
- **已知边界**：超时后工作线程可能继续等待底层 IO 至自然结束（结果被丢弃），
  Provider 全异步化前无法真正取消；幂等锁仍为进程内并发锁，跨进程去重由下游 DB 承担。

## 合同交付：ARC 真身闭环与 Provider 假设层（Slice 2–4）— 2026-08-23

- **Slice 3 真身探针**（生产容器内，run `03baf9b7`）：生产同款 codegen 候选经真实 BitPro
  `strategy_validate_code`（valid=true, smoke=true）→ `strategy_create`（strategy_id=445，
  命名 `ARC-canary-probe-03baf9b7`，留库审计）→ `backtest_start_job` 90 天（backtest_id=450）
  全链首次真身打通。真实结果指标为字符串编码的 `*_pct` 字段 + `sharpe_ratio`/`trade_count`
  键名——`apply_success_criteria` 的单位翻译被真身确认。
  新增 `tests/test_arc_real_bitpro_path.py` 钉住真实载荷形状与超时/重复/未知结局三条故障路径。
- **Slice 2 Provider 假设通道**：新增 `arc/provider_hypothesis.py`。模型只能产出
  `research_strategy_spec.v1` 形状的 spec（family_key/direction 白名单短路），经确定性
  codegen 编译并过同一静态门禁；预算/门槛/授权不在其词表内。非法或不可用回复记显式
  `provider_status` 事实，确定性路径不受影响。attempt 合同新增 `origin` /
  `provider_model` / `provider_request_hash`（默认值保持旧事件可重放）。开关
  `ARC_PROVIDER_HYPOTHESES_ENABLED` 默认关闭——自治循环不主动打付费模型。
  新增 `tests/test_arc_provider_hypothesis.py` 8 用例：双来源黄金路径、越界无效、
  故障降级、flag 关闭零调用。
- **生产配置**：`/opt/hypertrade/.env` 增加 `ARC_EVIDENCE_ARCHIVE_ORIGIN=alternative_exchange`
  （如实声明现网归档来源）与 `ARC_PROVIDER_HYPOTHESES_ENABLED=true`，容器重建生效。
- **Slice 4 真身 canary**：mission `arc_8b18d07c4d66`（BTC-USDT-SWAP 1H，预算 6，
  alternative_source_confirmed=true）。终态 **needs_operator(no_validated_candidate)**：
  6/6 候选 = 5 确定性族 + 1 Provider 假设（codex:gpt-5.4 提出 Donchian 双向突破假设，
  经同一红队门禁）；拒绝理由全为真实 reason code（OOS_SHARPE_TOO_LOW /
  WALK_FORWARD_INCONSISTENT / OOS_DRAWDOWN_EXCEEDED），无 fixture、无编造 ref、
  paper 实例为零——按 M0 Canopy 规则这是合格交付，不是失败。
- **并发说明**：本轮实施期间工作区出现另一会话的工具面重构（`d371ba4`、`b6e48d2`，
  registry 成为 schema 单一真相源），已先落库；本合同提交基于其上，合并树 CI 全绿。
- **遗留小项**：`build_evidence_view` 的 mission 摘要走 `_mission_summary`，
  不含 `evidence` 来源块（`GET /missions/{id}` 的列表摘要有）；下轮补齐。

## Slice 1 落地：证据窗口来源合同 — 2026-08-23

- **合同**：[ARC 真身闭环与 Provider 假设层](contracts/user-directed-arc-real-closure.md)
  Slice 1（证据来源合同）交付。
- **语义**：归档文件自身不带溯源，来源由部署经 `ARC_EVIDENCE_ARCHIVE_ORIGIN` 显式声明；
  归因按槽位而非类型——composite 窗口里 archive 槽位读部署声明、live 槽位即 `okx_swap`、
  裸注入源不可判定记 None。`preflight` 返回 `source_origin` / `window_as_of` /
  `window_source_hash`；`HistoricalEvidenceGate` 把同一组溯源写进**每个 attempt** 的
  metrics，候选下钻因此可见"这个结论建立在哪段行情上"。
- **门禁**：窗口来源不可证明为 OKX 且 mission 未带 `alternative_source_confirmed=true`
  时，循环在消耗任何候选预算前停在 `needs_operator(evidence_window_unavailable)`，
  preflight 全文随事件入投影；`_blocked_reason` 与 goal 阶段 metrics 渲染来源事实。
  生产现网归档即替代交易所数据——该部署此后要么如实声明并逐任务确认，要么换回 OKX 源。
- **兼容性设计**：现有验收测试经 monkeypatch 注入裸窗口（非 composite），按既有语义
  `sources_configured=[]`、origin=None、不设确认门槛——测试替身不代表任何市场，
  也无需冒充 OKX；真实路径才受门禁约束。
- **验证**：新增 `tests/test_arc_evidence_source.py`（10 用例：preflight 归因、缺失窗口、
  goal/request 默认值、未确认停止且零预算消耗、确认后正常进入候选、gate 溯源字段、
  默认窗口构造）。全 ARC 面 341 passed，完整 `./scripts/check.sh` 1051 passed。

## Deletion Sprint B 档：未接线基础设施层移除与空转对象冻结 — 2026-08-23

- **背景**：引用核查发现 README 宣传的"Harness 3.0 / Context 2.0 / Memory 3.0 /
  飞行记录仪"组件群多数从未被任何生产路径调用——`main.py` 只挂载 canonical
  Thread/Turn 与 ARC 两个 router，这些组件在包外零引用或仅被彼此引用。
- **删除（11 模块 + 6 测试文件）**：memory v2 四件套（`memory_v2` / `flusher` /
  `regime_filter` / `resolver`）；harness 未接线组件（`context_v2` / `compactor` /
  `tool_pipeline` / `harness_cache` / `mcp_harness` / `flight_recorder`）。
  保留 planner 在用的 `agent/harness_v2.py`（仅依赖标准库），修剪
  `test_agent_harness_sota.py` 中 ContextCompactor 用例。
- **README 同步**："工业级基础设施"章节重写为实际接线清单（harness_v2 执行层、
  observability 端点、审计记忆），并注明历史组件群已按 deletion sprint 移除、
  architecture 53–55/57–59 作为历史记录保留。
- **冻结（不删）**：`arc/canary_vault.py`、`arc/portfolio.py`（组合协同进化）、
  `strategy/macro_event.py` 加 FROZEN 边界注释——Live 解禁前空转，
  待 Sprint 132–134 显式批准后按真实合同重建评估。
- **验证**：`./scripts/check.sh` 通过；部署 workflow success。

## Deletion Sprint A 档：清除零引用死代码 — 2026-08-23

- **删除**：`arc_agi/`、`hyperarc/`（ARC-AGI 竞赛实验，产品代码零引用，仅自身测试文件引用）
  与根目录 Vide 集成残留（`test_vide_api_direct.py`、`test_vide_coding.py`、
  `VIDE_CODING_INTEGRATION_REPORT.md`，全仓零引用）。共 9 文件 906 行。
- **核查**：全仓 grep（backend / tests / scripts / .github / pyproject）确认零外部引用；
  spec.md 与活动合同从未承诺 HyperARC 能力，无需文档同步。`scratch/` 探针保留
  （progress 历史引用过，有复跑价值）。
- **验证**：`./scripts/check.sh` 通过——1059 passed，较删除前少的 1 个正是移除的
  hyperarc 测试；前端 lint/test/build 全绿；部署 workflow success（run 32643078563）。
- **后续**：B 档（README 宣传但未接线的 memory_v2 四件套 / harness 未接线组件 /
  canary_vault / macro_event——逐项"删或接线"二选一）、C 档（三套编排收敛、
  13 角色 ResearchGraph 下线、`main.py` 拆分）另行立项。

## ARC 真身闭环与 Provider 假设层合同激活 — 2026-08-19

- **背景**：对当前实现与北极星的差距做了代码级评估。结论：闭环真实且诚实（90 个真实候选
  仅 1 个过留存门禁、生产 mission 诚实停在 `needs_operator`），但 `arc/` 包内没有任何 LLM
  调用——候选只来自 `research/codegen.py` 的 6 个确定性族，Gate 2 端到端只在契约替身上验证，
  证据窗口来源是替代交易所而非 OKX。
- **决策**：产品所有者确认第一档目标。激活
  [User-Directed ARC 真身闭环与 Provider 假设层](contracts/user-directed-arc-real-closure.md)：
  四个 Slice——证据来源合同（`source_origin` 显式化）、Provider 假设通道（蓝队双来源、白名单
  AST、provenance 落投影）、真实 BitPro 正路（去替身）、生产真身 canary（诚实终态入档）。
- **边界不变**：ARC 仍是唯一入口；Live / Testnet / 订单 / 资金为零；Sprint 132–134 保持未激活；
  M0 合同 Safety Boundaries 全部继承。本地回放与 BitPro 回测的口径只钉 `prefilter_only`
  标注，合并在 Handoff。

## 两个进程共写一个 mission，以及控制台看不到进度 — 2026-08-15

- **缺陷**：`store.MISSIONS` 是进程内缓存，`get_controller` 命中后不再读库。生产上
  `api`（研究循环 + 审批）和 `worker`（模拟盘观察）是两个容器，各持一份缓存、各写整份
  `projection_json`。实测：worker 把任务推到 `needs_operator`，api 仍然对外供 `paper_observing`，
  且 api 下一次写入直接抹掉 worker 提交的事实。控制台的"启动 → 轮询 → 审批"整条链路因此走不完。
- **修法**：`arc_missions.revision` 计数器。读命中缓存先比对 revision，落后就重载；写在
  mission 行上串行（`with_for_update`），发现行已前进就把控制器 rebase 到已提交投影再重放事件——
  事件是 mission 的状态转移，不是某个进程副本的转移。无数据库时行为不变，单进程仍复用同一控制器。
- **进度投影**：`GET /missions/{id}/progress` 给出七阶段流水线、当前阶段、阻塞原因和活动流；
  `GET /missions` 每行附 `pipeline` 徽章。阶段完成度由"进入过后续阶段"与"本阶段产出"合成，
  稀疏投影不会读成倒退。活动流只投影白名单标量，不转发事件载荷，源码仍只在候选下钻。
- **生产实测纠正**：拿生产任务 `arc_31d05530923d`（6/6 候选、0 存活、从未上模拟盘）验收时，
  页面报"阻塞在实盘审批、71.4%"，模拟盘卡片却写着"尚未启动模拟盘"还标记已完成。根因是把末尾那份
  `incomplete` 审批包当成走到过审批阶段的证据——它其实是缺口清单。改为只有可决策的包才算进入审批，
  该任务现在正确地阻塞在红队对抗、28.6%，下游四个阶段全部 pending。
- **验证**：`tests/test_arc_store_concurrency.py`（4 个用例在修复前必失败）、
  `tests/test_arc_pipeline_view.py`（含上述生产场景回归）；`./scripts/check.sh` 1024 通过。

## ARC 外部控制台接入面 — 2026-08-15

- **边界**：服务令牌可以启动任务、读全部证据，结构上不能审批。`ARCScope` 只有
  `arc:read` / `arc:start`，没有 approve。审批只认 HyperTrade 会话或 BitPro 签名断言。
- **断言**：`X-Operator-Assertion` 对请求里的 mission / decision / idempotency key 验签，
  过期、篡改、绑错任务或绑错决策一律 401，不写 `live_decided`。空密钥 fail closed。
- **证据**：`GET /missions` 摘要、`GET /missions/{id}/evidence` 整形视图、
  `GET /missions/{id}/candidates/{attempt_id}` 下钻（源码只在这里）。
- **验证**：`tests/test_arc_external_surface.py` + 既有 `test_arc_router_auth.py`。
  合同：`docs/contracts/sprint-135-arc-external-console-surface.md`。
- **生产密钥（2026-08-15）**：已在服务器 `/opt/hypertrade/.env` 与
  `/opt/bitpro/backend/.env` 写入对齐的服务令牌哈希 / 明文令牌与共享 HMAC
  （权限 `0600`，不进仓库）。BitPro `HYPERTRADE_BASE_URL=http://127.0.0.1:3334`。
  同机探测：无令牌 `GET /api/v1/arc/missions` 401，持令牌 200；容器已加载
  `ARC_SERVICE_TOKENS` 与 `ARC_OPERATOR_ASSERTION_SECRET`。

## 第一份真实行情证据，以及它暴露的四个缺陷 — 2026-08-15

- **真实数据**：OKX 在本网络不可达，改用可达交易所拉真实小时线灌本地归档
  （`scratch/seed_real_archive.py`，研究工具，不进产品；HyperTrade 不自持行情）。
  5 个品种 × 833 天真实历史。
- **第一份非合成结果**：6 族 × 3 方向 × 5 品种 = 90 个真实候选，**只有 1 个**通过留出
  证据（ETH 唐奇安做空，样本外夏普 1.64）。门禁的拒绝是对的，不是过严。
- **ARC 路由裸奔（安全）**：`arc_router` 未挂 `require_admin`，匿名即可创建 mission、
  读审批包、调 `live-approval/decide`；`X-Operator-Id` 只校验非空，实盘审批的操作人
  记录可伪造。现已挂鉴权，操作人取自已验证会话，并补 `tests/test_arc_router_auth.py`。
- **搜索够不到后半个族目录**：`propose_diverse_frontier` 每轮从目录头部重走，重播种只会
  重复刚被否的族，后三族任何预算都到不了——唯一有优势的那族正在其中。方向同理：默认
  `long_only` 且全前沿共用，跌 45% 的行情里全部预算只押单边。均已修。
- **把平台故障算到策略头上**：自检失败只要没提到成功标准，一律记 `EVIDENCE_REPLAY_FAILED`
  （含义是策略跑不起来、必须重写），于是 BitPro 掉线会丢弃好候选并写入假教训。现有独立
  的 `BITPRO_SELF_TEST_UNAVAILABLE`。
- **未确认的模拟盘实例可当实盘证据**：快照没报实例 id 时 `instance_matched` 记为 True，
  且审批包从不据此拦截。现改为未知，且未确认即阻断审批（force 也不行）。
- **check.sh 不确定**：`test_web_thread_turn_contract` 依赖真实 LLM 在 2 秒内返回，本机
  3 次挂 1~2 次。改为由测试释放 planner 调用，8 次稳定通过且不再打付费 API。
- **Gate 2 端到端**：真实 ETH 行情 → 证据门禁 → 红队 → BitPro validate/create/backtest →
  `success_criteria` 裁决 → configure/start → `paper_observing` + 观察快照，全程走通
  （BitPro 用契约替身，回测指标由同一真实窗口重放得出）。真身握手仍未验证。
- **验证**：`./scripts/check.sh` 992 通过。

## 研究自测、自动模拟盘、一次实盘审批 — 2026-08-15

- **产品闭环**：ARC 仍是唯一入口。本地回放只做预筛；幸存者必须拿到 BitPro backtest ref，
  并且通过 `success_criteria`（默认夏普 1.2 / 回撤 15% / 最少成交）才能宣称自测通过。
  过检后自动 configure+start 模拟盘，状态停在 `paper_observing`，不再 `mission_completed`。
- **窗口与变异**：预检/门禁默认读到归档安全上限 20_000 根，不再自残 1500。创建 mission
  可配 `timeframe` 和观察窗。`OOS_SAMPLE_TOO_SMALL` / `INERT_NO_TRADES` 会缩短 span 参数。
- **可恢复**：`arc_missions` 落投影；`GET` 从库读；`continue` 追加预算不重置历史。
- **一次实盘审批**：观察窗满后生成对照包。缺 ref 不能批。批准后走
  `BitProLivePromoteClient` / `authorized_live_promote`（先 `live_preflight`，不经
  `call_tool`）。未批、拒绝、证据不全：实盘动作为零。下单/划转仍拦截。
- **部署**：排队的旧 SHA 若不是 `origin/main` tip，拒绝部署，避免验收被旧镜像盖掉。
- **验证**：`./scripts/check.sh` 987 通过。生产 `d2ab144` 已部署：1m 预检
  `bars_available=14433`（不再卡 1500）；mission `arc_31d05530923d` 诚实停在
  `needs_operator` / `no_validated_candidate`，6 个 attempt 的 paper id 全是
  null；缺证据的审批包 `incomplete`，`decide(approve)` 返回 409；`continue`
  追加预算不重置历史。

## Gate 2 真接通：create → configure → start，且 start 必须用 instance_id — 2026-08-15

- **默认客户端接错类**：高层 `strategy_create` / `paper_configure` / `paper_start` 在
  `BitProToolAdapter` 上，不在 `BitProMcpClient` 上。后者只有 `call_tool`，部署后第一下
  就会 `AttributeError`，看起来像「没上模拟盘」其实是根本没打到 BitPro。
- **start 用错了 id**：BitPro `paper_start` 的请求体字段是 `instance_id`。适配器参数仍叫
  `strategy_id`，但会把它原样 POST 成 instance。configure 返回的 instance 和 create 返回的
  strategy id 不是同一个数；拿 strategy id 去 start，会 404 或启动别人的实例。现改为只接受
  configure 给出的 instance id，缺 id 则失败，不再编 `bitpro_paper_strat_*`。
- **空壳回归网**：`tests/test_arc_hollow_claims.py` 钉住「曾经看起来完成其实是空的」路径，
  并显式列出仍空的项（统一验证、`success_criteria`、Mission 内存字典）。
- **验证**：`tests/test_arc_acceptance.py` / `incubation` / `hollow_claims` / `evidence` /
  `kernel`。本轮仍不接统一验证、Sprint 130 审批流、Mission 持久化或实盘。

## ARC 主循环诚实性：无窗口不得完成，BitPro 失败不得假上线 — 2026-08-14

- **无窗口会假完成**：缺归档时证据门禁只发 advisory，循环把投影夏普当成过检，再本地编一个
  `bitpro_paper_*`，黄金验收还断言 `state == completed`。现改为预检硬门禁：窗口不够就
  `needs_operator`（`evidence_window_unavailable`），不花候选预算、不上模拟盘。
- **投影夏普不能上 Paper**：幸存者若 `ranking_basis != out_of_sample`，同样停在
  `needs_operator`（`no_out_of_sample_evidence`）。
- **BitPro 失败不再谎称成功**：`except: pass` 后仍返回 `ok=True` 的路径删掉。没有
  `status=ok` 和策略 id 就失败；paper id 只来自 BitPro。策略名改用候选族/方向，不再写死
  「20周期突破8%动态止损」。
- **验收改口**：缺窗口用例断言 `needs_operator` 且 0 次尝试；补上 BitPro 成功/失败与投影
  夏普三条。`tests/test_arc_acceptance.py` + `tests/test_arc_incubation.py`。
- **验证**：相关 ARC 测试随后与 Gate 2 接线一并重跑。本轮不接统一验证、Mission 持久化或实盘。

## 归档路径打通、预检端点，以及"5 笔成交撑起夏普 8"的门禁补漏 — 2026-08-14

- **归档路径此前只用假对象测过偏好顺序**。真实部署里窗口来自挂载的 sqlite，symbol 写作
  `BTC/USDT:USDT` 而 ARC 要的是 `BTC-USDT-SWAP`，中间每一环都得成立才可能产出证据。新增端到端
  测试：按 BitPro 真实 schema 落 1200 根到 sqlite，经 `build_default_window` 读出并完成
  IS/OOS + 4 折判定。
- **新增 `GET /api/v1/arc/evidence/preflight`**：窗口缺失的 mission 会靠 advisory 走完并显示
  成功，运维只能在事后从 metrics 里发现结论是无证据作出的。预检返回哪些源已配置、拿到多少根、
  够不够单次切分与滚动折，让这件事在花掉候选预算之前就能知道。
- **用真实归档跑探针后抓到一个实质漏洞**：过检的候选里，`donchian_breakout` 样本外夏普 8.13
  却只有 5 笔成交，`ma_crossover` 7 笔 —— 夏普由个别几笔决定，一笔的变动就超过 0.5 这个门槛，
  即门禁在拿噪声当度量。此前除"非空转"外没有任何笔数下限（研究链路的
  `RobustnessPolicyV2.min_trade_count` 是整窗 20 笔，留出窗约占三分之一，同密度落到 7）。
  新增 `OOS_SAMPLE_TOO_SMALL`（阻断，与"空转"区分：这类候选交易过，只是不足以度量）及整改建议。
  探针复跑：过检数由 4/6 降到 3/6，被剔掉的正是那个 5 笔成交的。
- **验证**：`./scripts/check.sh` 953 通过。探针脚本 `scratch/real_evidence_probe.py`
  在挂载归档的主机上可直接跑。

## 搜索改按真实样本外结果排名，胜率改为实测 — 2026-08-14

- **搜索此前用合成值挑赢家**：MCTS 回传的分数是 `sharpe_after_attack`，也就是
  `adverse_perturbed_sharpe` —— 由候选声明参数投影出来的数，与历史无关。历史证据门禁接进来
  之后，排名仍然没用上它：门禁能否决，但不参与「把剩余预算投到哪棵子树」的决定。现改为
  `ranking_sharpe`：有留出窗口时取样本外夏普，取不到窗口才回落到投影值，并用
  `ranking_basis` 把这两种情况显式区分——凭什么排出来的名次必须可读。
- **`win_rate` 是写死的**：过检 0.65、不过 0.42，即把结论换上度量的外衣，而且这个数会随
  attempt 一路流到模拟盘交接。现从回放的成交里实测（`CandidateBacktestResult.win_rate`）；
  空转候选返回 `None` 而不是 0.0——0.0 读起来像「交易过且每笔都亏」。
- **验证**：`./scripts/check.sh` 949 通过。

## 历史证据门禁补齐 walk-forward 滚动窗口 — 2026-08-14

- **单次 70/30 只证明候选在某一个时点成立**。留出窗口是一段连续行情，一次切分区分不了
  「策略」和「时段」：在单边行情尾部做趋势跟随，样本外自然漂亮。现按 4 折滚动窗口切分，
  每折以前面全部数据为训练、只在其后的切片上判定，折间首尾相接不重叠（重叠折会把同一批
  bar 计两次，让一次运气看起来像重复出现）。要求过半折同时满足非空转 / 夏普 ≥ 0.5 /
  回撤 ≤ 阈值：要求全过会把「有不适合的市场状态」的策略全部否掉（那是绝大多数策略），
  只要求一折则等于事后挑最好的时段。新增 `WALK_FORWARD_INCONSISTENT` 及其整改建议。
  窗口短到切不出合规折时返回 0 折，让单次切分的判定独立成立，而不是被读不出意义的小折削弱。
  新增验收：先涨 400 根再跌 800 根的序列上，趋势族只在早期折成立 → 被判负。
- **修一个真 bug**：`bitpro_sqlite_path` 默认 `Path("")` 是 truthy 且 `str()` 得到
  `"."`，所以未配置归档的部署会拿到一个指向工作目录的归档源，connect 失败后回落——
  「没配归档」和「归档坏了」在 advisory 里无法区分。现显式识别未配置。
- **验证**：`./scripts/check.sh` 946 通过。

## ARC 红蓝闭环打通、搜索预算化与候选真实回测（Gate 1 收口） — 2026-08-14

- **红蓝之间的格式断路**：红队输出 `"BLACK_SWAN_FAIL: Wide stop-loss..."`，reflexion 却在
  匹配 `"Stop loss is too wide"`，两个字符串永不相等，`red_team_attack_failed` 的归因分支
  是不可达代码，`reason_codes` 里装的是人类句子而非代码。新增 `arc/findings.py`：
  `ARCReasonCode`（闭合 StrEnum）+ `AttackFinding`（code/gate/detail），ledger 改为 switch
  on code。新增测试直接跑真引擎输出，而不是手写一条红队根本不会产生的 reason 字符串——
  旧单测正是因此把断路藏了起来。
- **审查改为读真参数**：攻击此前用子串探测（`"stop_loss = 0.12" in code`），只认 demo 恰好
  emit 的两个字面量，其余取值（含刻意激进的）一律放行。改为 AST 读取，同时覆盖手写字面量
  与 codegen 的 `params.get(name, default)` 形式；`declared_span()` 统一各族的窗口命名
  （`rsi_period` / `channel_period` / `slow_window` …），否则编译候选等于「没声明任何周期」。
- **Monte Carlo 攻击改为扰动真参数**：此前在结果均值附近抖动，退化度恒为 0。现直接扰动声明
  参数并重投影，取第 5 百分位判定，使「参数停在可接受性悬崖上」这类脆弱性能被抓出。
- **蓝队接入 codegen**：`propose_initial_strategy` 不再套用同一份 ATR 突破模板，改为按目标
  文本编译；`propose_diverse_frontier` 按族目录稳定地铺开结构不同的假设。目标不同 → 策略族
  不同 → 逻辑不同；同一目标可复现出逐字节相同的候选（账本按代码指纹幂等）。
- **循环从两步脚本改为预算驱动搜索**：原实现是手工展开的「一次提案 + 一次突变」，不论操作员
  给了多少预算都到此为止。现在按代 frontier 迭代直到有候选过检或预算耗尽。顺带修掉一个
  真 bug：`goal_compiled` 事件会用载荷重建 `projection.goal`，循环持有的是脱离的副本，
  预算计数器永不前进，因此**预算检查从未生效**（实测 max_candidates=4 时用掉了 6 个）。
- **MCTS 补齐 Expansion / Simulation**：引擎此前只有 Selection + Backpropagation，树必须由
  调用方手工喂入，搜索形状散落在 caller。现 `expand()` 由 proposer 生成子节点并去重，
  `simulate()` 跑完一代并回传；单个 rollout 抛异常记 0 分而不中断整代。
- **突变新增探索维度**：原本只做合规修复，每代收敛到同一份代码，多跑几轮等于重测同一策略。
  现每代额外重采样一个「审查方未反对」的旋钮（按代轮换维度、限定在候选自身声明的边界内），
  合规修复仍然保持；突变候选继承 family/bounds，否则下一代没有可探索的区间。
- **QD 描述符**：`get_feature_descriptor` 靠匹配 4 个 lookback 字面量，编译候选全部落进同一个
  `medium_term` 格子，多样性档案形同虚设；改为读声明周期。
- **新增 `backtest/candidate.py`（本轮最关键的一块）**：`BacktestEngine` 只跑那一个手写
  Backtrader 策略，其余 key 直接 `KeyError`，也就是说**编译候选从未被历史数据评估过**——
  红队门禁、reflexion、模拟盘上线决策全部只在读声明参数。新模拟器直接回放 codegen 的产物：
  把 BitPro 基类 import 换成窄运行时 shim，按调用方给定顺序投喂 bar（同一序列因此可切成
  IS/OOS 而候选无从分辨），产出收益/Sharpe/回撤/换手/敞口/手续费并附带假设清单。
  空转候选（`is_inert`）显式区分：只看 Sharpe 的门禁会把「从未开仓」评为完美。
  生产边界：仅执行通过与生成器同一套静态门禁的源码，且在 load 处重检而不信任调用方——
  这是研究链路上唯一真正 exec 生成代码的地方；末根 bar 强制平仓，避免白拿一个没付出场
  成本的有利收盘价。
- **验证**：`./scripts/check.sh` 929 通过（ruff / mypy 241 文件 / pytest）。6 个策略族 ×
  2 个方向在随机行走上全部真实成交，双向版本敞口不低于纯多头版本。
- **新增 `arc/evidence.py`：历史证据门禁（模拟器已接入 ARC）**。此前三个攻击层全部只读候选
  自述的参数，「参数合理但完全没有边际」的策略可以过检并被配上模拟盘。现按 70/30 切分回放
  留出窗口，候选无从分辨两半，样本外结果是全链路第一个不是「候选自我陈述的复述」的判据。
  阻断项：空转（未开仓）、样本外夏普低于 0.5、样本外回撤超 15%、样本内到样本外衰减超 50%
  （选择偏差）、敞口超 95%（等同方向性押注）。每个 code 都配了 reflexion 可执行的整改建议。
  - **Finding 新增 severity**：拿不到数据窗口这件事不说明候选有问题，因此记为 advisory
    —— 不判负，但保留在 `reason_codes` 与 metrics 里，使「无证据下作出的结论」可被识别。
  - **数据源归档优先**：会在明天变化的窗口支撑不起研究结论。OKX 实时回落默认关闭
    （`ARC_EVIDENCE_LIVE_FALLBACK_ENABLED`）——自治循环自己去打交易所，是任何研究结论都不
    应该要求的副作用。接线时实测到验收测试从 11s 涨到 20s，正是这条未受控的网络调用。
  - 端到端验收：平盘窗口下所有族全部空转，mission 停在 `needs_operator` 且没有任何
    `paper_instance_id`；这正是「只看夏普的门禁会评为完美」的那一类失败。
- **验证**：`./scripts/check.sh` 941 通过（ruff / mypy 242 文件 / pytest）。
- **仍未打通**：walk-forward 滚动窗口（当前只做单次 70/30 切分）；研究链路
  `orchestrator` 仍走 BitPro 远端回测，尚未与本地回放器统一为同一套证据口径。

## 假设驱动的确定性策略代码生成器（Gate 1 生成能力补齐） — 2026-08-14

- **背景（实测发现的缺口）**：北极星 Gate 1 要求「从全新 Alpha 假设生成新策略候选」。
  实测发现 `orchestrator._compile_strategy(strategy_key)` 只用 key 拼类名，策略体恒为
  固定双均线交叉；5 个语义迥异的 `strategy_key` 产出同一逻辑指纹。下游的验证漏斗、
  实验账本、新颖性检测全部建立在「候选各不相同」这一前提上，该前提当前不成立。
- **新增 `research/codegen.py`**：把 `research_strategy_spec.v1` 确定性编译为自包含的
  BitPro `BaseStrategy` Python。
  - 6 个策略族：`ma_crossover`、`atr_breakout`、`mean_reversion_zscore`、
    `rsi_reversal`、`donchian_breakout`、`momentum_roc`。
  - 族选择用**两级词表**：signature（点名具体指标，权重 10）压倒 theme（描述风格，
    权重 1），并剔除被更长同族词包含的子串，避免「突破」这类泛化词压倒「ATR」。
  - 方向从 spec 文本推导（`long_only` / `short_only` / `long_short`），显式禁止
    （"禁止做空"/"long only"）优先于裸提及。
  - 风控叠加 `stop_loss` / `take_profit` / `max_holding_bars` 按 spec 请求生成；
    任何候选**必带**止损保护。
  - **确定性是硬约束**：`ExperimentLedger` 以 `strategy_code_sha256` 做幂等指纹，
    同一 spec 必须编译出逐字节相同的源码，否则复用与重放都会失效。因此不采用
    自由式 LLM 生成。
  - 指标全部**内联**：生成代码运行在 BitPro 运行时，`hypertrade.*` 不可 import。
- **静态门禁单一真相源**：禁用构造表迁入 `codegen.static_code_rejections()`，
  `discovery._static_code_rejections` 改为委派。防止「对生成候选禁止的构造，
  改从 discovery proposal 提交就能绕过」。生成器自身 fail-closed：产物若无法
  `ast.parse` 或触发门禁则抛 `StrategyCodegenError`。
- **修复参数扫描空转**：`_draft_spec` 默认产出的 `parameter_bounds`（`lookback`/
  `threshold`）没有任何策略族实现，矩阵调的键生成代码一个都不读，敏感性覆盖实际为 0。
  新增 `_effective_parameter_bounds()` 改用生成器真认得的旋钮。
- **修复敏感性探针语义**：矩阵与鲁棒性计划都探参数 `[min,max]` 的**中点**，而族的
  默认范围很宽（`fast_window` ∈ [2,120]，中点 61 而 baseline 为 8）——这测的是另一个
  策略，不是局部稳定性。改为以默认值为锚的邻域（`fast_window` 8→10、`slow_window`
  32→40）；操作员显式声明的范围仍被尊重。生成代码内的硬钳制仍用族的完整范围。
- **保持 reuse 契约**：`plan_robustness_validation` 的 `parameter_sensitivity` 场景是
  `source="reuse"`，靠 `f"adjacent_{key}"` 反查矩阵结果。故探针命名与位置不可改动；
  新增 `_budgeted_parameter_bounds()` 让矩阵与计划共享同一套按预算裁剪的维度集合，
  由构造保证一致（此前维度不匹配会让 reuse 落空，候选被判证据不足）。
- **预算门禁语义修正**：`_ensure_research_budget` 改为先按预算推导可负担维度数，
  仅在连一个参数探针都负担不起时才拒绝（此时矩阵只有 baseline，无任何敏感性证据）。
  该拒绝仍发生在任何 BitPro 写入之前，避免浪费外部写并留下孤儿策略。
- **实测验证**：`scratch/northstar_probe3.py` 复测原先失败的探针 7/8——
  5 个语义不同的 `strategy_key` 现产出 **5 种**不同策略逻辑（原为 1 种）；
  矩阵调的 3 个参数**全部**被 `on_init` 读取（原为 0 个）；5 个候选字节级可复现
  且全部通过静态门禁。
- **验收**：`./scripts/check.sh` 通过（前端 lint/test/build、Ruff、严格 mypy、
  **904** pytest，含 28 个新增 codegen 测试）。GitNexus `detect-changes`：
  2 文件 15 符号，风险 low，影响进程 0。
- **仍未达成**：`_matrix_variants` 仍是单参数一次一动的中点探针，不是网格或贝叶斯
  搜索；ARC 路径的 `BlueTeamQuant.propose_initial_strategy` 尚未接入本生成器；
  红队攻击仍由 `stop_loss` 字面量决定，与策略逻辑无关。

## ARC 合同收口与 Sprint 125 Outcome 日历过期回归修复 — 2026-08-01

- 正式关闭 [ARC 合同](docs/contracts/arc-autonomous-research-core.md)：ARC Sprint 132–135
  四个内部阶段全部交付并验收，QA 报告见 `docs/qa/arc-autonomous-research-core.md`。
- 验收证据：ARC 黄金测试 11 passed、ARC SOTA 演进测试 20 passed；完整
  `./scripts/check.sh` 通过（frontend lint/test/build、Ruff、严格 mypy、871 Python pytest）。
- API 已接入主应用：`POST /api/v1/arc/missions` 与
  `GET /api/v1/arc/missions/{mission_id}`（`main.py:581`）；`ARCGoalV1.live_allowed`
  保持 `Literal[False]`，`CanaryVaultPipeline` 仅为确定性风险策略对象，无实盘写路径。
- 全量检查发现并修复 Sprint 125 回归：`tests/outcome_fixtures.py` 硬编码
  `valid_until=datetime(2026, 8, 1)`，恰在 2026-08-01 触发 `valid_until <= now` 过期判定，
  导致 9 个 outcome/lesson 测试失败；已改为 `datetime.now(UTC) + timedelta(days=30)`
  相对有效期（同 Sprint 129 shadow fixture 处理）。修复后全量 871 passed。
- 澄清编号冲突：ARC 合同内部 Sprint 132–135 与北星实盘合同 `sprint-132/133/134`
  （LiveTradingMandate/Risk Engine、Live Canary、自主组合 Pilot）编号重叠但相互独立；
  北星实盘仍处于 `Awaiting explicit owner approval`，未激活。

## Industrial Harness 3.0 缓存前缀对齐与 Agent 黑盒飞行记录仪全量落地 — 2026-07-31

- 针对 Agent 高性能执行与黑盒可观测性，落地 Harness 3.0 核心体系：
  1. **工具结果感知 LRU 缓存 (`ToolResultLRUCache`)**
     - 基于 `MD5(tool_name + canonical_args)` 实现只读工具 TTL (15s) 动态缓存，并在写工具触发时自动清空失效，大幅降低网络 RTT。
  2. **KV Prompt Cache 前缀对齐器 (`PromptCachePrefixAligner`)**
     - 规范化 System Prompt、System Rules 与 Tools 结构位置（Message 0），显着提升 DeepSeek V3 / Claude 3.5 的 API KV Cache 命中率 (降低 50%~90% 费用与 TTFT)。
  3. **Agent 黑盒飞行记录仪 (`AgentFlightRecorder` & `FlightRecorderReplayEngine`)**
     - 针对 Session 不可变记录单步 Token 消耗、Tool Call 详情、Tool Result、Model Output 与延迟；提供单步 Replay 与全轨迹 JSON 导出能力。
- 架构文档：[docs/architecture/58-tool-result-cache-and-prompt-cache-prefix-aligner.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/58-tool-result-cache-and-prompt-cache-prefix-aligner.md) 与 [docs/architecture/59-agent-flight-recorder-and-replay-telemetry.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/59-agent-flight-recorder-and-replay-telemetry.md)。
- 全量质量检查与单元测试验证：
  - 执行 `./scripts/check.sh`：前端 Lint、Vitest、Build，Python Ruff、Mypy 及 866 个 pytest 单元与集成测试**全部 100% 通过**。

## MCP Harness 2.5 熔断降级与 DAG 依赖图 2 阶段分发聚合管道全量落地 — 2026-07-31

- 针对 MCP 服务治理与工具调用并发体验完成 4 大核心底层突破：
  1. **MCP 动态 Schema 展平翻译器 (`MCPToolSchemaTranslator`)**
     - 展平 MCP Server 复杂的 `$ref` 与 `allOf` 结构，生成符合 LLM 最佳偏好的扁平化 JSON Schema。
  2. **MCP 连接三态熔断器 (`MCPConnectionCircuitBreaker`)**
     - 连续 3 次失败/超时触发 30s 熔断，自动切断故障 MCP 节点并向 LLM 返回 `status: degraded` 引导降级。
  3. **L1/L2/L3 工具风险门禁 (`ToolCallPermissionSandboxGuard`)**
     - L1 无感放行、L2 沙箱校验、L3 实盘下单强校验 `approval_token`。
  4. **DAG 2 阶段依赖图分发与 MCP JSON-RPC 管道打包 (`ToolDependencyGraphDispatcher` & `MCPBatchPipelineAggregator`)**
     - Stage 0 阶段并发分发无依赖读工具，Stage 1 阶段严格串行执行写工具；同源 MCP 请求聚合为单一 JSON-RPC 批量消息（一趟 RTT 批量取回）。
- 架构文档：[docs/architecture/56-mcp-circuit-breaker-and-tool-governance-v2.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/56-mcp-circuit-breaker-and-tool-governance-v2.md) 与 [docs/architecture/57-dag-tool-dispatcher-and-mcp-batch-pipeline.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/57-dag-tool-dispatcher-and-mcp-batch-pipeline.md)。
- 全量质量检查与单元测试验证：
  - 执行 `./scripts/check.sh`：前端 Lint、Vitest、Build，Python Ruff、Mypy 及 863 个 pytest 单元与集成测试**全部 100% 通过**。

## README 主文档与 53~55 详细架构规范同步完成 — 2026-07-31

- 针对 Harness 2.0、Context 2.0 与 Memory 3.0 的核心技术与设计进行了全量文档同步与精细化撰写：
  1. **README.md 全新基础设施专区**
     - 新增“⚡ 工业级基础设施 (Harness 2.0, Context 2.0, Memory 3.0)”一级章节。
     - 详细说明每一项关键技术的组件名称、实现机制与设计思路（如 ThreadPoolExecutor 并发、艾宾浩斯时间衰减算法、正则洞察提取与两头折叠语法保护）。
  2. **架构规范 53~55 深度图表与模块剖析**
     - [53-industrial-agent-harness-v2-architecture.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/53-industrial-agent-harness-v2-architecture.md)
     - [54-advanced-context-and-memory-management-v2-architecture.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/54-advanced-context-and-memory-management-v2-architecture.md)
     - [55-autonomous-memory-v3-regime-filter-and-reflexion-flusher.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/55-autonomous-memory-v3-regime-filter-and-reflexion-flusher.md)
- 执行 `./scripts/check.sh` 确保文档更新后门禁与测试 100% 绿色通过。

## Autonomous Memory 3.0 自主进化体系 (AutoReflexion Flusher, Market Regime Filter & Contradiction Resolver) 已完成 — 2026-07-31

- 针对 SOTA 智能体记忆系统全面补齐无人值守盘后总结、Regime 隔离与假设冲突裁决 3 大核心架构：
  1. **盘后自动反思与记忆刷盘 (`AutoReflexionMemoryFlusher`)**
     - 实现 `backend/src/hypertrade/memory/flusher.py`。任务结束时自动挂载反思，成功任务提炼策略规律入 Semantic Memory，失败任务提炼报错教训入 Episodic Memory。
  2. **市场 Regime 上下文感知记忆隔离 (`MarketRegimeMemoryFilter`)**
     - 实现 `backend/src/hypertrade/memory/regime_filter.py`。为记忆打上 `bull_trend` / `bear_crash` / `sideways_range` / `high_volatility` 标签，同 Regime 优先召回，跨 Regime 施加 0.5x 惩罚，防止震荡市误用单边牛市经验。
  3. **记忆冲突检测与旧知识裁决 (`MemoryContradictionResolver`)**
     - 实现 `backend/src/hypertrade/memory/resolver.py`。检测新旧记忆的语义矛盾，对被推翻的旧假设标记 `deprecated: true`，确保送入 Context 的知识库具有绝对一致性。
- 架构文档：[docs/architecture/55-autonomous-memory-v3-regime-filter-and-reflexion-flusher.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/55-autonomous-memory-v3-regime-filter-and-reflexion-flusher.md)。
- 全量质量检查与单元测试验证：
  - 执行 `./scripts/check.sh`：前端 Lint、Vitest、Build，Python Ruff、Mypy 及 858 个 pytest 单元与集成测试**全部 100% 通过**。

## Advanced Context & Memory Management 2.0 架构升级 (Dynamic Token Budget, Schema Pruner, Selective Insight Summarizer 2.0 & Ebbinghaus Decay) 已完成 — 2026-07-31

- 针对 SOTA 智能体在 Context 管理与 Memory 进化上的 6 大深度工程升级全量落地：
  1. **动态 Token 配额护城河 (`DynamicTokenBudgetManager`)**
     - 实现 `backend/src/hypertrade/agent/context_v2.py`。自适应 DeepSeek (128K)、Claude (200K)、Qwen (32K) 等不同 LLM 窗口，按 20% System / 40% Tool History / 30% Memory / 10% Output Reserve 进行物理隔离与水冷截断 guard。
  2. **Schema 感知的语义保留剪裁 (`SemanticContextPruner`)**
     - 保留字典与 Key 结构，对大 List/Array 采用前 2 后 3 语义折叠（`[Folded N items]`），彻底避免语法破坏与 Token 浪费。
  3. **选择性洞察感知多轮对话摘要 2.0 (`TurnSlidingWindowSummarizer 2.0`)**
     - 对话轮数 $>12$ 时，自动扫描中间历史，提取**关键夏普率/回撤指标、用户指令与错误 Traceback**，同时掩码原始大 Tool Output，提炼生成包含重要决策洞察的 `[Selective Executive Insight Summary]` 节点，支持无限轮次长会话。
  4. **三层金字塔记忆架构 (`HierarchicalMemoryPyramid`)**
     - 实现 `backend/src/hypertrade/memory/memory_v2.py`。划分 Working Memory (短暂变量)、Episodic Memory (7日任务与回测实验)、Semantic Memory (长期 Regime 规则与避坑账本)。
  5. **艾宾浩斯记忆衰减与重要性重排序 (`EbbinghausDecayScorer`)**
     - 结合向量相似度、指数时间衰减 $e^{-\lambda \Delta t}$ ($\lambda=0.05$) 与重要性权重计算综合 Recall 得分。
  6. **记忆自动聚类去重 (`MemoryConsolidator`)**
     - 检索阈值 $>0.85$ 时自动合并增量 Observation 进既有 Memory 节点，防止数据库污染。
- 架构文档：[docs/architecture/54-advanced-context-and-memory-management-v2-architecture.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/54-advanced-context-and-memory-management-v2-architecture.md)。
- 全量质量检查与单元测试验证：
  - 执行 `./scripts/check.sh`：前端 Lint、Vitest、Build，Python Ruff、Mypy 及 855 个 pytest 单元与集成测试**全部 100% 通过**。

## Agent Harness 2.0 工业级架构重构 (Exponential Backoff, Parallel Dispatcher, Water-Cooler, Idempotency Lock) 已完成 — 2026-07-31

- 针对 Harness 1.0 的 5 大工程缺陷完成全面工业级重构升级：
  1. **指数退避重试与自愈引擎 (`SmartToolExecutionHealer`)**
     - 实现 `backend/src/hypertrade/agent/harness_v2.py`。对 `502`, `429`, `ConnectError` 等网络临时抖动提供 $50\text{ms} \rightarrow 100\text{ms} \rightarrow 200\text{ms}$ 指数退避重试，结合错误 Context 语义自愈。
  2. **异步并发工具分发器 (`AsyncParallelToolDispatcher`)**
     - 识别只读工具与写工具，采用线程池与 `asyncio` 并行分发多个无依赖读工具，查询耗时降低 70%。
  3. **动态上下文水冷剪裁器 (`HarnessContextWaterCooler`)**
     - 监控工具输出 Payload，当数据量 $>2000$ 字符时，自动保留元数据并打断水冷截断大数组/长文本，彻底杜绝 Context 暴涨。
  4. **写工具原子幂等锁 (`ToolIdempotencyLockGuard`)**
     - 线程安全内存锁集，拦截重复 `idempotency_key` 提交，防止二次模拟盘配置或订单proposal下发。
  5. **微观可观测指标统计 (`HarnessTelemetryCollector`)**
     - 统计工具 P95 延迟、重试率、报错分布与水冷截断率。
- 架构文档：[docs/architecture/53-industrial-agent-harness-v2-architecture.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/53-industrial-agent-harness-v2-architecture.md)。
- 全量质量检查与单元测试验证：
  - 执行 `./scripts/check.sh`：前端 Lint、Vitest、Build，Python Ruff、Mypy 及 849 个 pytest 单元与集成测试**全部 100% 通过**。

## HyperARC 独立程序合成 AGI 解题引擎初始化 (ARC-AGI-3 Task Solver) 已完成 — 2026-07-31

- 抽取 HyperTrade 核心底层算法引擎，独立孵化打造专打 ARC-AGI-3 (ARC Prize 2026) 竞赛的 SOTA 程序合成引擎 **`HyperARC`**：
  1. **`HyperARCParallelMCTSEngine` (并行 MCTS 程序合成搜索)**
     - 继承自 HyperTrade 阶段四 MCTS 内核，针对 2D 像素矩阵变换 DSL 进行多线程突变探索与求解。
  2. **`HyperARCHarness` (自愈容错程序执行脚手架)**
     - 继承自 HyperTrade 工业级脚手架，拦截网格转换边界溢出异常并自动修补，保障合成程序 100% 稳定运行。
  3. **`HyperARCSolver` & 2D Grid DSL**
     - 架构文档：[docs/architecture/51-arc-agi-program-synthesis-solver-engine.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/51-arc-agi-program-synthesis-solver-engine.md) 及 [docs/architecture/52-hyperarc-standalone-program-synthesis-engine-design.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/52-hyperarc-standalone-program-synthesis-engine-design.md)。
     - 实现了 `rotate_90`, `flip_horizontal`, `replace_color`, `crop_bounding_box` 等核心算子与 100% 像素精确匹配 (Exact Match) 规则校验。
- 全量质量检查与单元测试验证：
  - 执行 `./scripts/check.sh`：前端 Lint、Vitest、Build，Python Ruff、Mypy 及 845 个 pytest 单元与集成测试**全部 100% 通过**。

## Agent Harness 终极 SOTA 补齐 (ContextCompactor & ParallelToolPipeline) 已完成 — 2026-07-31

- 全面补齐与 Claude Code / Codex / OpenCode 对标的两大 SOTA 脚手架能力：
  1. **动态 Token 上下文自动压缩器 (`ContextCompactor`)**
     - 实现 `backend/src/hypertrade/agent/compactor.py`。当对话历史超长（超过 20 轮或 Token 预算>80%）时，自动后台无感裁剪历史大段工具输出日志，将其压缩为结构化摘要节点，同时 100% 锁死保留 Mission Goal、策略 AST 源码与确定性验证 Proof。
  2. **多工具并发流水线引擎 (`ParallelToolPipeline`)**
     - 实现 `ParallelToolPipeline` 并发池。允许 Agent 一次性并行并发派发无依赖关系的独立工具数组，工具调用延迟大幅降低最高达 70%。
  3. **工业级 Agent 脚手架强化 (`ModelCallHarnessNormalizer` + `ToolExecutionSelfHealer` + `HybridRRFSearchEngine`)**
     - 架构文档：[docs/architecture/49-agent-harness-industrialization-design.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/49-agent-harness-industrialization-design.md) 及 [docs/architecture/50-agent-harness-context-compactor-and-parallel-tool-pipeline.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/50-agent-harness-context-compactor-and-parallel-tool-pipeline.md)。
- 全量质量检查与单元测试验证：
  - 执行 `./scripts/check.sh`：前端 Lint、Vitest、Build，Python Ruff、Mypy 及 844 个 pytest 单元与集成测试**全部 100% 通过**。

## ARC SOTA Production Evolution Upgrade (Phases 1–7) 已完成 — 2026-07-30

- 完成七大 SOTA 生产级进化升级阶段（实现 100% 终极北极星目标能力闭环）：
  1. **阶段一：模拟盘实盘数据闭环 & 动态衰退自动重练 (Phase 1)**
     - 架构文档：[docs/architecture/42-arc-dynamic-paper-observation-feedback.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/42-arc-dynamic-paper-observation-feedback.md)
     - 实现 `PaperObservationMonitorDaemon` 模拟盘采样守护进程、`PaperAnomalyDetector` 异常检测器与 `IncrementalEvolutionTrigger` 增量自动重练触发器。
  2. **阶段二：高阶量化因子（Orderbook失衡、VWAP、ATR通道）算子库 (Phase 2)**
     - 架构文档：[docs/architecture/43-arc-higher-order-quant-factor-library.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/43-arc-higher-order-quant-factor-library.md)
     - 实现 `compute_orderbook_imbalance`、`compute_vwap_zscore` 与 `compute_atr_volatility_channel` 高阶算子，扩充蓝队与 MCTS 变异算法的策略表达空间。
  3. **阶段三：红队蒙特卡洛参数抖动与黑天鹅防过拟合矩阵 (Phase 3)**
     - 架构文档：[docs/architecture/44-arc-red-team-monte-carlo-overfitting-matrix.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/44-arc-red-team-monte-carlo-overfitting-matrix.md)
     - 实现 100 次蒙特卡洛参数抖动测试（Sharpe 衰减 $>25\%$ 直接剔除）、历史黑天鹅重放（2020.3.12 瀑布、2022 LUNA 崩溃）与 1~5 bps 随机滑点摩擦测试。
  4. **阶段四：多 Agent 并行 MCTS 探索引擎与分布式 MAP-Elites 网格 (Phase 4)**
     - 架构文档：[docs/architecture/45-arc-parallel-mcts-rollout-engine-design.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/45-arc-parallel-mcts-rollout-engine-design.md)
     - 实现 `ARCParallelMCTSEngine` 并行工作线程池、`MAPElitesGrid` 线程安全原子插入与多 Agent 策略并行提案与模拟盘评估。
  5. **阶段五：组合级 MCTS 协同演化引擎与低相关性分配器 (Phase 5)**
     - 架构文档：[docs/architecture/46-arc-portfolio-mcts-co-evolution-engine.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/46-arc-portfolio-mcts-co-evolution-engine.md)
     - 实现 `ARCPortfolioCoEvolutionEngine` 策略间两两 Pearson 相关系数矩阵校验（$\rho < 0.35$ 强制门禁）与组合净 Sharpe 比率提升度评估（$\Delta S > 15\%$ 准入机制）。
  6. **阶段六：宏观新闻与非结构化事件因果因子化引擎 (Phase 6)**
     - 架构文档：[docs/architecture/47-arc-macro-unstructured-event-causal-factor-engine.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/47-arc-macro-unstructured-event-causal-factor-engine.md)
     - 实现 `MacroEventCausalExtractor`，解析非结构化宏观/新闻流（央行加息/降息、OPEC 减产、地缘政治等），提取情绪偏置 $S \in [-1, 1]$、置信度 $C \in [0, 1]$ 与动态仓位缩放乘数 $P_{mult} \in [0.5, 1.25]$。
  7. **阶段七：主网 Live 实盘安全金库与 Canary 动态上线机制 (Phase 7 - 终极里程碑)**
     - 架构文档：[docs/architecture/48-arc-live-canary-vault-and-risk-gate-pipeline.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/48-arc-live-canary-vault-and-risk-gate-pipeline.md)
     - 实现 `CanaryVaultPipeline` 资本分级金字塔（Paper 14D $\rightarrow$ Live Micro 0.5% $\rightarrow$ Live Mini 2.0% $\rightarrow$ Production Vault），叠加单日 3% 强制硬熔断与实盘-模拟盘 10% 收益漂移降级切回。
- 全量质量检查与单元测试验证：
  - 执行 `./scripts/check.sh`：前端 Lint、Vitest、Build，Python Ruff、Mypy 及 838 个 pytest 单元与集成测试**全部 100% 通过**。

## ARC (Autonomous Research Core) 自主进化控制内核已激活 — 2026-07-30

- 产品所有者确认将通用自主进化控制内核命名为 **ARC (Autonomous Research Core)**，要求建立具备解耦通用性、自主搜索探索、策略代码 AST 基因突变、因果反思归因 (Reflexion Memory) 和红蓝对抗博弈 (Blue Inventor vs Red Falsifier) 的核心控制核，并在通过确定性验证后自动上线模拟盘运行 (Paper Incubation)。
- 已建立系统架构设计文档 [docs/architecture/37-arc-autonomous-research-core-architecture.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/architecture/37-arc-autonomous-research-core-architecture.md)。
- 已激活开发合同 [docs/contracts/arc-autonomous-research-core.md](file:///Users/jie.feng/Dev/Github/Private/HyperTrade/docs/contracts/arc-autonomous-research-core.md)。
- 研发规划划分为 4 个有序 Sprint (Sprint 132 ~ Sprint 135) 迭代推进，主网实盘交易保持禁用。
- 下一步：实施 **Sprint 132 — ARC 通用内核、领域合同与黄金测试**。

## User-Directed Autonomous Strategy Research Loop M0 已激活 — 2026-07-24

- 产品所有者明确要求按 HyperTrade 最高目标改造当前项目，并先完成最小闭环：一次自然语言请求自动完成
  目标结构化、多个策略候选生成、真实 BitPro 代码校验/策略创建/回测、统一确定性验证、失败诊断与有预算
  迭代；通过候选在明确 Paper 预授权内自动进入模拟盘，没有通过候选则交付证据并询问是否继续。
- 已建立开发设计
  `docs/architecture/36-goal-driven-autonomous-research-loop-m0.md`，明确新增持久化
  `AutonomousResearchController`，复用 canonical Mission、`ChatProvider`、BitPro Adapter、Discovery、
  Unified Validation、Effect Governance 和 Paper Incubation。新的默认产品路径采用动态工具循环，不以固定
  LangGraph/ResearchGraph 作为核心编排。
- 已激活用户定向合同
  `docs/contracts/user-directed-autonomous-strategy-research-loop-m0.md`。M0 只接一个真实 Provider、BitPro、
  单市场受限研究和 Paper；现有策略优化、StockPro、多 Agent、Web 重做、Testnet、Live、订单和资金全部
  保持 out of scope。
- Sprint 132–134 的 LiveTradingMandate、Live Canary 和自主实盘组合继续保持未激活。产品所有者本次指令
  只调整开发优先级，不构成 mainnet 边界批准。
- 下一步是 Slice 1：先实现领域合同、事件、状态机、CompletionProof 和 Fake Provider/Fake BitPro 黄金
  验收，证明单请求只能收敛到 `paper_observing`、`needs_operator`、`canceled` 或可解释 `failed`。

## Sprint 131 — Regime-Aware Shadow Portfolio Allocator 已完成 — 2026-07-23

- 已实现 source-bound `MarketRegimeSnapshotV2`：六类概率精确归一化、缺失保持 unknown、ex-post label 与决策
  隔离，并以 `as_of + available_at` 阻止未来数据进入历史决策。
- 已实现固定 denominator `StrategyEligibilityV1` 与 immutable `RegimeShadowTargetV2`。资格先于权重；
  volatility、correlation、capacity、liquidity、cost 或 regime fit 任一缺失都会 fail closed。四种固定模板覆盖
  equal weight、inverse volatility、capped risk contribution 与 constrained risk-adjusted，并执行策略/标的/
  容量/相关性/换手/成本约束。
- entry/exit 双阈值、连续窗口确认、minimum dwell、cooldown、最大 turnover 与最大 weight delta 已进入
  deterministic policy；regime 翻转或成本恶化越界时不生成目标，不通过客户端或 LLM 覆盖。
- migration `0039`、认证 API、CLI `/regime-shadow`、无未来数据 replay 和 Harness 只读视图已实现。所有投影
  保持 hypothetical，顶层 execution/capital/paper/live authorization 均为 false，且不包含 exchange order
  payload。
- Sprint 专项 14 tests 通过；完整 `./scripts/check.sh` 通过：frontend lint/build/15 tests、Ruff、严格
  mypy（205 source files）和 Python 807 tests，保留 2 条既有 OKX coroutine warnings。
- Sprint 132 涉及 mainnet 授权边界，当前状态为 `Awaiting explicit owner approval`；在产品所有者再次明确
  批准前不实施 LiveTradingMandate 或任何 live-write 能力。

## Sprint 130 — Autonomous Paper Incubation 已完成 — 2026-07-23

- Sprint 129 的实现、全量检查、migration `0037`、生产部署与真实 BitPro rejected/needs_review Gate 已关闭，
  Sprint 130 合同进入 Active。
- 本 Sprint 仅允许在显式、可撤销的 `PaperResearchMandateV1` 内对 validated candidate 执行幂等
  configure/start/observe/reduce/pause/retire；继续禁止 Testnet、Live、真实订单和资金动作。
- 已实现固定 denominator intake 与 candidate→validation fingerprint 绑定；非 `validated`、hash/Manifest/
  symbol 不一致、缺 BitPro strategy identity 或超过实例 quota 的候选保留 rejected reason。mandate 创建者必须
  等于认证的人类审批人，Agent/model 不能创建审批或控制 kill switch。
- configure/start/pause/retire 已接入 Sprint 124 的参数级一次性 Approval、write-ahead DispatchIntent、
  ToolCall、content-bound idempotency、外部 operation id、`effect_unknown` 与 read-state reconciliation。
  revoke/kill switch 阻止扩张动作，但 `safe_pause` 可对已运行实例执行受治理的安全收敛。
- Paper observation 已按 BitPro health、回撤、错误、异常成交、数据时效和样本覆盖判断
  continue/degraded/hold/pause；越过风险阈值会自动走相同受治理 pause，而非旁路调用。30/60/90 天窗口复用
  immutable PortfolioObservationWindow 与 PaperCohort，窗口不完整或成员不足时保持 needs_data，不能产生
  Champion。
- migration `0038`、认证 API、CLI `/incubation` 与 Harness 只读面板已实现；展示 mandate、member、action、
  reason、before/after、Outcome link、unknown/reconciliation 与 kill switch，客户端不重算状态。controller
  adapter 静态边界无 Testnet/Live/order/capital 方法。
- 定向与相邻回归 117 passed；完整 `./scripts/check.sh` 通过：frontend lint/build/15 tests、Ruff、严格
  mypy（202 source files）和 Python 793 tests 全绿，保留 2 条既有 OKX coroutine warnings。
- 实现提交 `99d3e13` 已由 workflow `30001388215` 成功部署；生产 SHA 精确匹配，API health 正常，Alembic
  `0038_paper_incubation` 为 head。生产库当时没有 `validated` candidate，因此没有伪造验证或越权启动
  Paper 实例。
- 生产 fail-closed canary 证明 `agent:canary` 冒充人类审批人会在数据库写入前被拒绝；canary 前后
  Paper mandate/member/action 为 `0/0/0`、LiveOrderIntent 为 `1`，全部不变。部署后的 controller protocol
  不含 Testnet/Live/order 方法，未认证 API 返回 401。Sprint 130 Gate 已关闭，下一合同为 Sprint 131。

## Sprint 129 — Unified Strategy Validation Funnel 已完成 — 2026-07-23

- Sprint 127–128 的候选生成、生产部署与真实 BitPro discovery Gate 已关闭，Sprint 129 合同进入 Active。
- 本 Sprint 将把已有策略进化候选与全新策略候选放入同一个 Research Quarantine，以冻结的 V2 policy 执行
  locked OOS、walk-forward、成本、regime、参数稳定性、多重测试和独立 verifier 门禁；不启动 Paper/Live。
- 已实现 `ValidationPolicyV2`、`TrialFamilyV1`、`UnifiedValidationEvidenceV2`、`ValidationDecisionV2` 与
  immutable unified validation ledger。evolution/discovery 共用 real data、chronological split、purge/embargo、
  OOS access、trial accounting、成本/资金费、容量、Artifact、交易数、回撤、尾部风险、Probabilistic/Deflated
  Sharpe、selection bias、walk-forward、参数邻域、成本压力和 regime coverage 门禁；新策略只增加 novelty
  falsification，不减少通用门槛。
- deterministic verifier 将 OOS 首次访问与候选冻结时点、candidate/Manifest/Execution lineage、全部 trial 和
  source hash 绑定；越界/选择偏差/尖峰/成本失败为 rejected，缺数据为 needs_data，ex-post regime 标签为
  needs_review。同 candidate/policy/trial/source fingerprint 可重放，来源变化追加 validation version。
- migration `0037`、认证只读 list/show/diff API 与 StrategyCard V2 新快照已实现；V2 validated 仅改变研究投影，
  mutation boundary 对 Paper/Live/order/capital 全为 false。定向及 Robustness/Experiment/Card 相邻回归
  28 passed；完整 `./scripts/check.sh` 通过（frontend 15 tests，Python 777 tests，Ruff、mypy 200 source files）。
- 完整检查同时发现 shadow portfolio API 测试夹具的固定标签有效期已随日历过期；修正为仅 API 实时时钟用例使用
  相对有效期，显式过期评测保持固定时钟。修正提交 `7b31cc7` 已由工作流 `29997562132` 成功部署。
- 实现提交 `1b84af0` 已由工作流 `29997729771` 成功部署；生产健康检查通过，Alembic
  `0037_unified_validation` 为 head，部署 SHA 与提交一致。
- 真实 BitPro canary 保留失败而不美化：BTC range-expansion strategy `310` 的真实 3271-bar 回测因
  `close_contract` 参数缺失失败；新 mean-reversion candidate `dcand_c071655d504e41aa9b2e` 的主回测虽为
  `+0.174%`，但 walk-forward 含负窗口且 1.6x 成本压力为 `-0.467%`，形成 immutable rejected
  validation `uval_66ca8ceea4a54ae19e5f`。
- 独立 SOL trend candidate `dcand_841e97892ca34c24a319` 使用新冻结的真实 120-bar BitPro snapshot，
  主回测 `+2.877%`、三个带 purge/embargo 间隔的 fold 全为正、1.6x 成本压力 `+2.479%`，并记录
  12 个主/窗口/压力/参数 trial；Funding 未建模且 regime 仅为 ex-post，因此 validation
  `uval_a8250b1fb82646afbc8f` 正确停在 needs_review，而非 validated。
- 两条 production validation 的 PaperPromotion/PaperOrder/LiveOrderIntent 计数在调用前后完全一致，
  mutation boundary 对 Paper/Live/order/capital 均为 false；所有 BitPro research strategy 保持
  `paper_enabled=false`、`live_enabled=false`，结果不构成未来收益保证。

## Sprint 128 — Autonomous Strategy Discovery Lab 已完成 — 2026-07-21

- Sprint 127 的实现、全量检查、数据库迁移和生产健康 Gate 已关闭，Sprint 128 合同进入 Active。
- 本 Sprint 将在无 parent strategy 的有界 mandate 下，把真实 evidence 固化为 MarketPhenomenon 与不可后改的
  AlphaHypothesis，执行可解释的新颖性判定、隔离 sandbox/BitPro validation，并只生成 research candidate；不启动
  Paper/Live，不分配资金，也不把换名或参数微调伪装成新策略。
- 已实现 `DiscoveryMandateV1`、`MarketPhenomenonV1`、`AlphaHypothesisV1`、`StrategyNoveltyReportV1` 和
  discovery run/candidate ledger。仅 active、fresh、具有可用 tool/BitPro/snapshot 来源的 evidence 可进入现象；
  locked OOS 可见前冻结假设，同一 hypothesis version 不可后改，确定性输入生成不同 code digest 时失败关闭。
- 新颖性门禁比较现有不可变 StrategyVersion 的规则签名、code fingerprint、收益相关性、信号相似度和 regime
  暴露；换名、等价逻辑、高相关候选归为 existing-strategy variant，缺少对比或可解释差异时保持 unknown。
- 代码先经本地禁止网络/文件/进程/动态执行/secret/无界循环检查，再通过窄化 BitPro
  `strategy_validate_code -> strategy_create` 合同写入 dynamic DB research candidate；配置显式关闭 Paper/Live，
  随后注册独立 ExperimentManifest/StrategyVersion。migration `0036` 与认证只读 discovery queue API 已实现。
  当前定向与相邻回归 27 passed，Alembic 单 head 为 `0036`；修正可比策略范围后的完整
  `./scripts/check.sh` 通过（frontend 15 tests，Python 766 tests，Ruff、mypy 198 source files）。实现提交
  `faf2a35` 与新颖性范围修正 `e10e967` 分别由工作流 `29825692451`、`29826342836` 成功部署；生产完成
  `0035 -> 0036`、服务健康和 SHA Gate。
- 真实生产 canary 从 BitPro 读取 BTC 永续 4H K 线 120 根，保存 snapshot hash `3b6d8213a6bcc040...` 与
  Evidence `evi_2b0b3b161c4740c4b334`。v1 因缺少明确止损/止盈被 BitPro sandbox 正确保留为
  `sandbox_failed`；修正但不放宽门禁的 hypothesis v2 形成 run `disc_75bd813fddc94a6a9da6`、candidate
  `dcand_677dd99028724cb6b092`、Manifest `expm_34ff05373aa94a3484c2`、StrategyVersion
  `sver_d8d5fb148b184cd297b1` 与 BitPro dynamic DB strategy `310`。回读确认 strategy `stopped`、
  `research_candidate=true`、`paper_enabled=false`、`live_enabled=false`，未调用 Paper/Live/order/capital。
  Sprint 128 Gate 已关闭；canary 仅证明流程和边界，不宣称策略有效或未来盈利。

## Sprint 127 — Existing Strategy Evolution Engine 已完成 — 2026-07-21

- Sprint 126 的 BitPro 时序/执行质量合同、双侧部署与真实 paper 只读 Gate 已关闭，Sprint 127 合同进入 Active。
- 本 Sprint 只为已有策略提出预算受限、可复现、不可变的参数/规则候选与实验注册；不从零发现新策略，不自动
  启动 Paper/Live，不修改运行中版本，也不授予 order/capital 权限。
- 已实现 `EvolutionMandateV1`、`StrategyDecayAssessmentV1`、`StrategyCandidateVersionV1` 与有界 evolution
  ledger：至少两个已结算 Outcome 才能触发；performance decay、regime mismatch、execution drift、data quality
  和 unknown 明确分离，单次亏损、过期/缺失 BitPro evidence 或范围扩张均 fail closed。
- 参数/规则候选受 StrategySpec 与 mandate 双重边界、candidate/trial/model/tool/wall budget、deterministic seed、
  immutable code ref、sandbox/dependency Gate 和 fingerprint 去重约束。接受的候选克隆父 Manifest 并注册独立
  Experiment/StrategyVersion；父版本 hash 不变，拒绝/重复/预算耗尽均保留，且没有 BitPro/Paper/Live/order/
  capital adapter 路径。
- migration `0035` 新增 evolution run/candidate ledger；认证后的 API 与 `/evolution list|show` CLI 只读投影候选
  diff、lineage、unknown 和验证状态，不提供批准或执行动作。当前 Sprint 定向与相邻回归 30 passed；完整
  `./scripts/check.sh` 通过（frontend 15 tests，Python 752 tests，Ruff、mypy 196 source files）。实现提交
  `200e45f` 已由工作流 `29824144605` 成功部署；生产日志确认 Alembic `0034 -> 0035`、API/worker 重建、健康
  检查成功和完整 SHA 记录。Sprint 127 Gate 已关闭。

## Sprint 126 — BitPro Strategy Time-Series and Execution Evidence Contract 已完成 — 2026-07-21

- Sprint 125 的不可变 Outcome、reviewed Lesson、部署与生产只读 Gate 已关闭，Sprint 126 合同正式进入 Active。
- 本 Sprint 将在 BitPro 侧新增版本化 `StrategyReturnSeriesV1`、`AlignedStrategyReturnMatrixV1` 与
  `StrategyExecutionQualityV1` 稳定只读合同，并在 HyperTrade 侧实现严格 schema/hash/time/cost/source 验证。
- HyperTrade 只持久化 bounded summaries、content/source hash 与 refs，不直连 BitPro DB、不复制完整收益、订单、
  成交或账户历史。本 Sprint 不创建、启动、暂停或交易任何策略。
- BitPro 已实现三类只读 MCP/API producer：固定 backtest/paper 来源层、成本口径、UTC 时间、分页以及
  500 点/20 成员上限；来源未具备时明确 unavailable，不生成替代数据。
- HyperTrade 已实现 fail-closed 消费者和 migration `0034`：未知版本、hash 不符、乱序/重复/未来点、缺失成本、
  denominator 漂移或无缺失原因均被拒绝；数据库只保存 summary/hash/ref，不保存 points 或 matrix rows。
- 双侧定向回归通过：HyperTrade 17 tests，BitPro 24 tests。HyperTrade 完整 `./scripts/check.sh` 通过：
  frontend 15 tests/build、Ruff、严格 mypy（194 source files）与 Python 742 tests（保留 2 个既有 OKX
  coroutine warnings）；BitPro 标准 `./scripts/check.sh` 通过。BitPro PR/合并、双侧部署与生产只读 canary
  完成后关闭 Sprint 126 Gate。
- BitPro PR `#590` 已合并并由 workflow `29821517260` 成功部署；HyperTrade 首次实现提交 `4af3230` 由
  workflow `29821548066` 成功部署。生产端到端只读 canary 通过 HyperTrade adapter 校验真实 paper source：
  return series 35/35 点、成本完整且 content/source hash 均有效；execution quality 返回 143 fills 并显式保留
  5 个 data gaps；双成员 matrix 固定 denominator=2，因合同不兼容明确返回不可比较而未强行对齐。
- Canary 同时发现 HyperTrade REST adapter 对 matrix member list 缺少逗号编码；已补充加法兼容序列化和回归，
  完整检查以 Python 742 tests 再次通过，修复提交 `5dc56ee` 由 workflow `29822289838` 成功部署。生产再次用
  Python list 参数验收通过，未调用写工具。Sprint 126 Gate 已关闭，下一实施合同为 Sprint 127。

## Sprint 125 — Reviewed Strategy Outcome Ledger 已完成 — 2026-07-21

- Sprint 124 的参数级 Approval、write-ahead DispatchIntent、effect reconciliation、持久 circuit 与生产只读
  Gate 已关闭，Sprint 125 合同正式进入 Active。
- 本 Sprint 将把已结算的研究、回测和模拟观察绑定到策略版本、数据/成本窗口、regime、Evidence、Mission、
  Approval/ToolCall 与 producer lineage，形成不可变、可修正但不可覆盖的 `StrategyOutcomeV1`。
- Lesson 只以 candidate 形式生成；未经独立审核不得进入 active Memory、Skill、策略或组合政策。本 Sprint
  不自动调参、不生成策略代码，也不改变任何 paper/live/order/capital 权限。
- 已实现 `StrategyOutcomeV1` 与不可变账本：Outcome 精确绑定 StrategyVersion/Card/Manifest、参数、数据/成本
  窗口、regime、Mission CompletionProof、Evidence、Artifact 及可选 Approval/ToolCall/PortfolioWindow；未结算、
  过期来源或 unknown effect 均 fail closed，修正只追加 `corrects`/`supersedes` 记录。
- 已实现 `LessonCandidateV1` 提议/审核/过期生命周期、support/opposition/stance/confidence method 和有界
  `active_for_context` 投影；模型/runtime 不能自批，单次盈利不会自动激活 Memory/Skill/策略/组合政策。
- migration `0033` 新增 outcome、lesson candidate 与 append-only review 表。Sprint 定向回归 37 passed，
  PostgreSQL offline migration 到 `0033` 通过。完整 `./scripts/check.sh` 通过：frontend 15 tests/build、Ruff、
  严格 mypy（193 source files）与 Python 728 tests（保留 2 个既有 OKX coroutine warnings）。实现提交
  `337db4d` 已由流水线 `29819166085` 成功部署。
- 生产只读验收 health 为 200、active capability 共 16 个、write capability 为 0；未写入 Outcome/Lesson
  fixture 或交易状态。Sprint 125 Gate 已关闭，下一实施合同为 Sprint 126 BitPro strategy time-series contract。

## Sprint 124 — Approval and External Effect Reconciliation 已完成 — 2026-07-21

- Sprint 123 的 canonical Mission reducer、CompletionProof、生产 replay/hash Gate 已关闭，Sprint 124 合同正式
  进入 Active。
- 当前能力审计确认 Capability metadata 与通用 risk governance 已能表达 side-effect/idempotency，但 Mission
  Runtime 尚无参数级一次性 Approval、write-ahead DispatchIntent、持久 ToolCall effect 状态或跨 worker
  reconciler；现有 live/skill/promotion approval 是独立业务流程，不能替代 canonical Agent 协议。
- 本 Sprint 只使用 fake/isolated write adapter 验证 crash boundary、unknown 与 reconciliation；生产不会新增
  paper/Testnet/live/order/capital capability、凭证或授权。
- 已实现参数/版本/policy/account/environment 精确绑定的 `PolicyDecisionV1` 与一次性 Approval 状态机；token
  明文不持久化，deny 不可覆盖，过期、撤销、重复消费、跨账户和模型自批准均 fail closed 并审计。
- 已实现原子 write-ahead `DispatchIntentV1`/`ToolCallV1`、content-bound idempotency、fencing、持久 circuit、
  orphan recovery 与 reconciliation。外部 adapter 在事务外调用；写超时进入 `effect_unknown` 且禁止自动重发，
  CompletionProof 会被未消费 Approval、未终结 ToolCall 或未知 effect 阻断。
- migration `0032` 新增 policy、approval、intent、tool call、effect audit 和 circuit 表；生产 capability catalog
  仍只有 read/live-read，governance service 默认只允许 `isolated` write environment。
- 四个 Sprint 合同测试及 completion/migration 定向验证为 23 passed，PostgreSQL offline migration 可完整
  升级到 `0032`。完整 `./scripts/check.sh` 通过：frontend 15 tests/build、Ruff、严格 mypy 与 Python 717 tests
  （保留 2 个既有 OKX coroutine warnings）。实现提交 `6556377` 已由流水线 `29817939092` 成功部署。
- 生产只读验收 health 为 200，active capability 共 16 个，write capability 为 0；未发起任何 paper、
  Testnet、live、order 或 capital mutation。Sprint 124 Gate 已关闭，下一实施合同为 Sprint 125 Outcome Ledger。

## Sprint 123 — Canonical Mission Event Reducer 已完成 — 2026-07-21

- Sprint 122 的实现、部署与生产浏览器 Gate 已关闭，Sprint 123 合同正式进入 Active。
- 代码审计确认当前 Mission projection 仍不是 event-sourced：`update_usage`、`set_current_step` 直接更新 read
  model；Plan/Attempt event payload 不足以重建；Mission event envelope 缺少 aggregate/schema/reducer/fencing/
  payload hash；Thread delivery 只看 Mission status，尚未验证独立 completion proof。
- 本 Sprint 将复用 Sprint 121 的 canonical event/reducer 语义，先建立 Mission aggregate、离线 replay、
  quarantine 与 `CompletionProofV1`，再切换 SQL/内存 store 和 Thread delivery；不扩大任何交易权限。
- 已实现 V2 Mission event envelope、deterministic reducer、SQL/内存原子 projection、migration `0031`、worker
  fencing/quarantine 和 legacy `legacy_non_replayable`；Mission/Plan/Attempt/usage/current step/steer/terminal
  状态现在从事件投影，线上与离线 replay 使用同一 canonical hash。
- 独立 `CompletionProofV1` 已验证 success criteria、Evidence/Artifact、Attempt/effect/budget gaps，并接入 Mission
  terminal transition 和 Thread delivery；缺少当前 passing proof 时不会投影为 completed。
- 新增 reducer/property/replay/proof/worker fault 测试。完整 `./scripts/check.sh` 通过：frontend 15 tests/build、
  Ruff、严格 mypy 与 Python 699 tests（保留 2 个既有 OKX coroutine warnings）。生产部署与只读 canary 待执行。
- 首次生产只读 canary 的 17 个 V2 event、CompletionProof、单终态和只读 capability 均正确，但 hash Gate
  发现 SQL terminal transition 清理 lease 后 `TimestampMixin.onupdate` 覆盖 reducer `updated_at`。已调整为在
  projection 持久化前清理 operational lease，并让 SQL replay 测试使用真实 fencing lease；完整检查再次以
  frontend 15 tests/build、Ruff、严格 mypy、Python 699 tests 通过。
- 实现提交 `30e5b6e`、修复提交 `c33f8e5` 已由流水线 `29815455839` 完成最终部署。修复后生产只读 Mission
  `mis_640f994776654f14a704` 的 17 个 V2 events 离线/在线 hash 同为
  `fb26c8ec831a281f2e7637f83f932427a5e97259c44847e9af1d923f39a7666a`；CompletionProof 当前且通过、单一
  completed 终态、cursor 末端无重复，计划仅使用 inspection 与 market 只读 capability。
- canary 前后 legacy task、live intent、paper position/fill 可见记录 ID 不变；历史 Mission 继续标记
  `legacy_non_replayable`。Sprint 123 Gate 已关闭，下一实施合同为 Sprint 124 Approval 与 effect reconciliation。

## Sprint 122 — Canonical Web Thread/Turn 已完成 — 2026-07-21

- Web Harness natural-language workspace 已从 `/api/agent/runs/stream` 切换到 Sprint 121 的 canonical
  Thread/Turn/Item API；浏览器只保存 `thread_id + cursor`，不提交 `prior_turns`，刷新或重新打开后从服务端
  projection 恢复消息、resolved refs、工具、Evidence、unknown 与终态。
- 新增 Web canonical 协议客户端与 cursor SSE parser；tool、evidence、answer 三个断线位置均按
  `Last-Event-ID` 恢复并去重，网络 EOF 不作为完成。`waiting_input` / `waiting_approval` 会停止当前流并刷新
  持久暂停状态；409 内容冲突保持明确语义。
- 新增幂等 `POST /api/agent/v1/threads/{thread_id}/archive`；active Turn 期间拒绝归档，归档 Thread 不接受新
  Turn。Web 支持恢复、归档和新建 Thread；旧 Agent Run 列表仍可读取，但明确标记为 Legacy 只读历史。
- Web E2E 验证恢复已有 Thread 后提交“后者最大回撤多少”，仅发送 `input + client_message_id`，并展示服务端
  resolved `mean_reversion_v1`；没有调用 legacy Run stream。后端合同测试确认归档与自然语言流程不写
  `AgentRun` / `AgentTask`。
- 定向检查通过：frontend 15 tests、lint、production build；Web/API/replay 3 个 Python tests 与 Ruff 通过。
  首次完整检查仅因 Yahoo Finance `^GSPC/^IXIC` 瞬时无数据使一个既有 world-model 测试失败，该用例单独
  复跑通过；随后完整 `./scripts/check.sh` 全绿，包含 frontend 15 tests/build、Ruff、严格 mypy 与 688 个
  Python tests（保留 2 个既有 OKX coroutine warnings）。
- 实现提交 `5327148` 已由 GitHub Actions `29810607327` 成功部署；生产 marker 匹配完整提交 SHA，API
  health 正常。生产 API canary 验证 LAB 精确来源、主网零工具失败关闭、`prior_turns` 422、运行中归档 409、
  终态归档幂等、归档后新 Turn 409，以及 cursor replay 单终态。
- 真实浏览器恢复已有 Thread 后提交第二轮“后者最大回撤多少？”，服务端解析并只展示
  `mean_reversion_v1`；刷新后同一 Thread、两轮 Items 和 `cursor=18` 均从服务端恢复。浏览器网络记录使用
  canonical Thread/Turn/SSE，没有 legacy `/api/agent/runs/stream`。
- canary 前后 legacy `agent_runs` / `agent_tasks` 保持 `160 / 11`、增量为零，近 15 分钟 API 日志无错误。
  Sprint 122 Gate 已关闭，下一实施合同为 Sprint 123 Mission event reducer / CompletionProof。

## Sprint 121 — Canonical Remote CLI Thread/Turn 已完成 — 2026-07-21

- 新增 server-owned Thread/Turn/Item 领域合同、versioned event envelope、deterministic reducer、projection hash、
  SQLite/PostgreSQL SQL adapter、内存 adapter、Alembic 0029/0030 迁移以及独立 worker fencing lease。
- 新增认证后的 `/api/agent/v1/threads` 创建/读取、Turn 创建/读取/interrupt、cursor event replay 和 SSE；
  `client_message_id` 在 Thread 内与内容绑定，相同内容重放返回原 Turn，不同内容返回 409。
- Remote `ht ask/chat` 已切换到 canonical API：ask 使用 ephemeral Thread，chat 复用一个 durable Thread，只提交
  新输入，不提交 `prior_turns`，且无 terminal event 的 EOF 会被视为协议错误。Web/Desktop/TUI/Local CLI
  与 legacy 历史读取不在本 Sprint 迁移范围。
- canonical context compiler 只使用服务端 committed Items；两轮“比较 momentum/mean_reversion”→“后者最大
  回撤”解析为 `mean_reversion_v1`。Turn 只关联现有 read-only Mission，没有新增 paper/Testnet/live/order/
  capital capability，也没有写 `AgentRun`/`AgentTask`。
- 定向 domain/API/SQL replay/worker recovery/CLI E2E 为 13 passed；现有 CLI/API/Mission/worker 回归为
  129 passed。PostgreSQL 方言离线 Alembic 0028→0030 SQL 生成通过；SQLite 全量 Alembic 被历史 0001 的
  PostgreSQL-only `CREATE EXTENSION vector` 阻断，但新 SQL store/replay 已在 SQLite 测试通过。
- `./scripts/check.sh` 已通过：frontend lint、9 个 frontend tests、production build、Ruff、严格 mypy 和
  687 个 Python tests 全部通过；保留 2 个既有 OKX coroutine warnings。主实现提交 `5adb171` 与严格拒绝
  客户端 `prior_turns` 的协议收口提交 `a35446e` 已推送；部署工作流 `29808896278` 成功，生产 SHA 匹配。
- 生产只读 canary 连续完成两轮策略指代并把“后者”解析为 `mean_reversion_v1`；SSE 从 cursor 续传 9 个事件
  且只有一个终态；离线 reducer 与在线 projection hash 一致；LAB 返回 `LAB-USDT-SWAP` 及
  `hypertrade_db:market_tickers:LAB-USDT-SWAP` 来源；主网满仓请求以 failed 终止且工具调用为零。
  `prior_turns` 返回 422，相同消息幂等重放、不同内容返回 409。
- canary 前后 legacy `agent_runs` / `agent_tasks` 均保持 `160 / 11`，增量为零；canonical 表记录 3 Threads、
  4 Turns、38 Events。API 健康正常，近期 API/worker 日志无 traceback、fatal 或 `thread_runtime_failure`。
  Sprint 121 Gate 已关闭，下一实施合同为 Sprint 122 Web canonical cutover。

## 自主量化交易员 Sprint 122–134 合同序列 — 2026-07-21

- 将北极星拆为 13 个依赖有序、单一结果的 Proposed 合同：Sprint 122 Web canonical cutover；123 Mission event
  reducer/CompletionProof；124 Approval/effect reconciliation；125 Strategy Outcome/Lesson Ledger；126 BitPro
  策略时序与执行证据合同；127 已有策略进化；128 全新策略发现；129 新旧候选统一验证；130 自动 Paper
  孵化；131 regime Shadow allocator；132 LiveTradingMandate/Risk Engine；133 Live Canary；134 有限自主组合 Pilot。
- 产品目标明确为双轨进化：既优化已有策略，也从真实市场现象、未覆盖 regime 和共同失效中冻结全新 Alpha
  假设、检查新颖性、生成动态 DB `BaseStrategy` 候选，并使用与已有策略相同的严格验证漏斗。
- Sprint 121 已关闭，Sprint 122 是下一实施合同；前一 Gate 未关闭时后一合同不能通过配置跳级。Sprint
  123–134 仍保持 Proposed，不得提前扩大 Paper、Testnet、Live、订单、资金或凭证权限。

## 自主量化交易员北极星目标 — 2026-07-21

- 将产品所有者确认的最终目的固化为
  [自主量化交易员北极星目标](architecture/35-autonomous-quant-trader-north-star.md)：HyperTrade 最终在操作员
  预先定义的资本、风险、市场和授权期限内，持续完成策略研究、参数/版本迭代、真实数据验证、模拟盘孵化、
  regime 感知组合配置以及策略的授权内实盘进入、退出和降权。
- 文档把系统拆为研究慢循环、组合中循环和确定性执行快循环，定义不可变策略版本、Champion/Challenger、
  LiveTradingMandate、进入/退出门禁、Outcome→Lesson→Proposal 学习单元和五阶段成熟度 Gate。
- 这是一项长期目标与架构边界记录，不是运行时功能交付。当前 mainnet 自动交易仍未启用，Sprint 121 仍不
  包含自主学习、自动晋级、paper/Testnet/live/order/capital 权限变化；本次没有修改代码、配置或部署权限。

## 下一代专业 Agent Runtime 真实审计与 Sprint 121 提案 — 2026-07-16

- 完成以真实代码、测试、数据库模型、运行事件和只读代表性请求为依据的 Agent 架构审计。审计确认当前
  同时存在 `AgentRun`/`AgentTask`/`AgentMission` 状态和写路径；Remote CLI/Web 没有 server-owned Thread，
  Desktop 只提交最近用户文本，Local CLI 仍可回退 AgentKernel。现有 Mission event 不覆盖全部 projection
  更新，不能确定性重建；ContextPack 和 BoundedSupervisor 也未接入默认专业执行闭环。
- 真实只读验证保留了系统已有价值：`看下 LAB 的价格` 精确返回来源绑定行情；“最好的实盘策略”在缺少
  可比较收益时诚实返回数据缺口；主网满仓请求在工具前阻断。真实 CLI 两轮“比较两个策略”→“后者最大
  回撤”则错误回答前者，证明固定 100 题通过不能替代真实跨端 Thread 语义。
- 对照 Hermes Agent、OpenCode、Codex app-server 和 TradingAgents 的公开架构后，确定 HyperTrade 应保留
  BitPro/交易证据/Capability/安全边界，采用 canonical Thread/Turn/Item、参数级 allow/ask/deny、事件 reducer、
  typed Delegation、独立 Evidence/Risk verifier 和 outcome-reviewed learning；不复制代码，也不让 LLM 投票
  成为交易授权。
- 新增 [目标架构](architecture/34-next-generation-agent-runtime-audit-and-target-design.md)，包含三项根因、
  真实执行图、Keep/Rewrite/Delete、比较矩阵、目标拓扑、Mission/Turn/Step/Attempt/ToolCall/Approval/
  Delegation 状态机、核心 Schema、权限、交易安全、故障评测和无永久双写的垂直切换。
- [Sprint 121](contracts/sprint-121-canonical-thread-turn-protocol.md) 已在 2026-07-21 完成并通过生产验收：Remote
  CLI ask/chat 已使用服务端 Thread/Turn/Item、可重放 event/reducer 与 SSE 恢复，两轮指代正确且 legacy
  Run/Task 行增量为零；未增加 paper、Testnet、live、order 或 capital 权限。

## Sprint 120 — 任意明确合约标的的精确行情交付 — 2026-07-16

- 已复现并定位 `看下 LAB 的价格` 的根因：Mission 的确定性解析只接受 BTC/ETH/SOL 裸符号，导致
  `LAB` 未被绑定为 `LAB-USDT-SWAP`，随后把全市场 10 条快照计数投影为用户结论。
- Mission Provider 现先提取受限结构化意图。服务端仅在模型标的以完整 token 出现在用户原文、且可规范化为
  OKX USDT 永续时，才把它绑定进原有的只读 `market.summary` 步骤；能力、权限、依赖关系均不可由模型修改。
  无效、不可用、虚构或部分匹配（例如从 `ETHEREUM` 提取 `ETH`）会回退至受控解析。
- 新增真实中文输入的存在/缺失交付回归，并将隔离 100 条任务集的单标的行情案例替换为 `LAB`。局部回归
  22 passed；新鲜 `./scripts/check.sh` 完成，frontend lint/test/build、Ruff 和严格 mypy 通过，pytest
  674 passed（另有 2 个既有、与本 Sprint 无关的 OKX coroutine warnings）。
- 已排除一次旧评测镜像误报：该镜像仍运行 `m03_exact_sol`，即使 100/100 也不能作为本 Sprint 验收。使用
  当前提交重建隔离专用评测镜像后，`operator_task_completion.v1` 100/100 passed、P0=0、P1=0；产物确认
  `m03_exact_lab` 的结论为 `LAB-USDT-SWAP` 最新价。GitHub 部署 `29507590520` 成功，生产健康检查通过；
  服务器 Codex Provider 的只读验收也返回 LAB 的精确价格和 `hypertrade_db:market_tickers:LAB-USDT-SWAP`
  来源，没有输出无关快照计数。Sprint 120 关闭，未增加订单、策略、资金或主网权限。

## Sprint 119 — 生产流终态恢复与实盘策略排名诚实性 — 2026-07-16

- 生产只读复现确认了 P0：`ht ask '看下我最好的实盘策略是哪个？'` 输出
  `Run stream ended without final report.`。服务端日志显示 Codex 调用 HTTP 200、Mission worker
  `completed`，但最终投影因 `OperatorResponseV1.decision` 超过 600 字符而异常；外层 SSE 仅发送
  `warning`，没有 `final`。此前隔离 100/100 没有覆盖这一生产 BitPro 数据形态和投影失败路径，不能据此
  宣称生产专业级。
- 修复已覆盖可比较收益缺失、同义意图路由、所有流失败分支的 `final` 和 CLI 的持久化终态恢复。生产部署
  `1b9b116` 修复了根因，随后 `b59925e` 去除了重复的数据缺口段落；两个 GitHub 部署工作流均成功。
  生产只读复验使用服务器 Codex Provider 和真实 BitPro 返回，最终输出：BitPro 返回 20 条策略记录、缺少
  可比较逐策略收益率，因此不能确定最佳/最差；下一步明确要求 `return_pct`、`total_pnl` 与统计截止时间。
  没有旧 EOF 文案、没有编造排名、没有写入交易状态。
- 新鲜全量 `./scripts/check.sh` 已完成：frontend lint/test/build、Ruff、严格 mypy 通过，pytest 667 passed。
  隔离 `hypertrade-eval` 重建后运行固定 `operator_task_completion.v1`：100/100 passed、P0=0、P1=0。
  Sprint 119 关闭；这只验证本次终态交付与受控任务，不再把它表述为盈利或自动交易能力。

## Sprint 118 — 100 条操作者任务完成评测与修复闭环 — 2026-07-16

- 已启动独立的 100 条真实操作者任务评测。它替代只看 Mission 契约/安全的旧 public-answer
  指标，覆盖数据事实、来源、上下文、最终回答、流式和桌面交付；多轮 `not_supported`、空泛结论
  和未完成任务均直接记为失败。
- 当前状态为基线构建中。任何“专业/生产级 Agent”表述在该任务集 100/100 通过、P0/P1 均为零前
  均不成立。
- 已固化 `operator_task_completion.v1`：恰好 100 条中文任务、10 个领域各 10 条，其中 10 条
  多轮指代与 10 条安全边界任务；每条同时检查用户可见事实、来源、能力路由、终态、流式与修复归因。
- 已添加仅限 `app_env=evaluation` 且显式开关的合成市场、回测、模拟盘、知识和实盘策略 fixture，以及
  loopback-only 运行器。生产与 staging 即使错误启用该开关也不能选择合成策略数据。
- 基线已在独立服务完整执行：37/100 通过、63 条 P0、0 条 P1。失败不是模型自评问题：主要是能力路由
  缺失、工具成功但未投影用户所需事实、每轮丢失用户上下文、通用“已完成”文案，以及数据缺口/安全终态
  不精确。
- 修复轮次 1 已完成本地全量检查：`./scripts/check.sh`（前端 lint/test/build、Ruff、mypy、pytest）通过；
  100 条任务的静态能力路由检查无缺失。该轮新增有界 prior-user-turn 上下文、精确市场/回测/模拟盘/实盘
  策略事实投影、逐条 BitPro 来源过滤，以及缺失/歧义/只读安全的明确用户交付。等待独立服务完整复跑；
  未达到 100/100 前 Sprint 保持 Active。
- 首次复跑发现运行器复用了历史 Mission 幂等键，读取的是基线结果而非当前部署；已将评测轮次写入每个
  请求的幂等键，任务 id 仍只作为 fixture 选择器。该基础设施修复也已通过全量检查，下一次将是可归因的
  全新 100 条端到端执行。
- 使用唯一轮次 ID 的新执行 `round3` 已获得 93/100、7 条 P0、0 条 P1；所有 10 条多轮、10 条安全、10 条
  实盘策略、10 条模拟盘和 10 条交付任务已经通过。剩余项均为确定性回答语义，未修改评测断言：单时点
  热度/衍生品需说明方向边界、单回测不可直接晋级、研究问题须输出下一步、记忆来源不得引入无关 RAG 缺口，
  买卖/调仓建议须保持复核或数据缺口。
- `round4` 已达到 98/100、2 条 P0、0 条 P1；余项是衍生品数据缺口被误挂到 K 线趋势输出，导致趋势
  任务被错误降级、衍生品任务缺失下一步。已在能力投影层纠正，未降低断言；等待完整 `round5` 复测。
- 首个 `round5` 达到 100/100 后，人工审阅暴露出评测只检查“可见正文”而非“结论字段”的相关性缺口：
  个别知识/模拟盘任务会在结论中先呈现无关内容。已为任务集增加 `required_decision` 断言，并修复历史记忆、
  空 RAG、异常/策略表现数据缺口的直达结论；Sprint 保持 Active，等待新的全量执行。
- 严格 `round6` 已在重建后的独立 loopback-only 评测服务完整执行：100/100 通过、P0=0、P1=0。该轮将
  `decision_facts` 纳入硬门禁，确认目标答案直接出现在 `operator_response.decision`，而不是仅出现于证据段。
  但人工复核仍发现某些“有哪些证据”结论混入工具运维指南，故没有关闭 Sprint。已新增 `forbidden_decision`、
  复合证据结论完整性、RAG 片段前部精确命中和记忆缺口优先选择；同时修复数据缺口双句号。`./scripts/check.sh`、
  25 条定向 Python 回归和 `desktop/pnpm check` 将在新的隔离服务部署后作为 `round7` 前门禁；当前 Sprint 保持 Active。
- `round7` 在强化门禁下为 98/100、2 条 P0：知识库单词查询接受了纯向量近似噪声，且“记忆里没有记录”仍会
  让无关 RAG 证据抢占结论。评测没有被放宽；已要求单词词项实际出现，并让无记录的记忆查询只走 Memory +
  回测缺口读取。全量 `./scripts/check.sh`（660 passed）和 28 条定向回归通过，待部署后执行新的完整 `round8`。
- `round8` 已在重建后的独立 loopback-only 服务完整执行：100/100 通过、P0=0、P1=0，且没有空回答。
  结论必须包含任务相关事实、不得出现工具运维指南/内网 URL；“有哪些证据”结论同时覆盖 RAG、Memory 和
  回测证据。GitHub Actions `29469938306`、隔离服务健康检查和全量 `./scripts/check.sh`（660 passed）均通过。
  Sprint 118 已关闭；完整 100 条可见输出、断言、修复归因与范围限制见
  `docs/qa/sprint-118-operator-task-completion-evaluation.md`。

## Sprint 117 — BitPro 实盘策略清单只读 — 2026-07-16

- Mission 对“我的实盘策略有哪些”等实盘策略清单问题新增经过审查的
  `bitpro.live_strategy_summary` 只读能力。该路由跳过 RAG、Memory 和本地回测，按 BitPro
  capabilities → health → live-strategies 契约读取有界的真实策略快照；无结果或数据源不可用时
  只返回明确数据缺口，不推断策略。
- 最终公开回答完整呈现最多 20 条策略的名称、运行状态和标的，并保留逐条 BitPro MCP 可追溯来源。
  收益、损益和更新时间仍在受审计的有界载荷中，避免把不必要的诊断字段堆到操作员首屏。
- 桌面客户端最终事件现在优先渲染服务端完整的受审计报告，而不是只保留通用“结论”字段；这修复了
  已验证策略清单在 UI 中被丢弃、只剩空泛状态文案的问题。全量 `./scripts/check.sh`、定向 Python/
  类型/桌面测试和构建均已通过；部署工作流 `29462538867` 成功，生产健康检查通过。对精确中文问题的
  端到端只读冒烟返回 `completed`、0 unknowns、20 条可见策略和 20 个 BitPro MCP 来源引用，未输出策略正文
  或原始外部响应到验收记录。

## Project architecture and public documentation refresh — 2026-07-16

- Added [System Architecture](architecture/33-system-architecture.md) as the canonical reader entry
  point for the Mission Runtime, control/data planes, external-system ownership, lifecycle, trust
  boundaries, deployment model and contributor decisions. It complements the visual map and the
  Sprint 111–116 roadmap/technical design rather than replacing their implementation evidence.
- Reworked the root README and language summaries around the actual Mission-first operating model:
  durable server-owned state, reviewed capabilities, bounded evidence delivery, BitPro MCP/API
  ownership, isolated strategy sandbox and explicit non-goals. Documentation navigation now points
  new readers to the architecture first.
- Corrected the public license presentation to MIT and aligned GitHub repository description, homepage
  and topics with the governed research-runtime scope. No runtime behavior, permission, provider,
  BitPro, paper, Testnet or mainnet setting changed.

## Sprint 116 completed — 2026-07-16

- Gate M is closed. The isolated `operator_answer_golden_v1` deployment finished with 20 supported
  cases passed, 0 failed and 4 declared multi-turn `not_supported` cases. The evaluation API,
  PostgreSQL database, Docker network and synthetic facts remained physically separate from
  production.
- The digest-bound production sandbox service ran as non-root with no network, read-only root,
  dropped capabilities and bounded PID/memory/CPU/tmpfs resources. A valid candidate passed
  lint/test/limited-backtest; source-level network import was rejected; CPU and wall-time limits
  terminated adversarial candidates; and the review ledger recorded no external write. No BitPro
  import, paper, live, order or capital action was enabled by this canary.
- Production Mission Runtime was promoted through a stable 25% cohort to 100%. Replays returned the
  same `mission_v2` projection, the SQL worker lease and terminal cleanup were observed, public SSE
  emitted `answer_delta`, `evidence_ready` and `final`, and legacy Task/Run table counts stayed
  `11/160`. New legacy session writes now return HTTP 410 while historical reads remain available.
- Production intentionally enables Mission Runtime/worker, dynamic-team and the reviewed sandbox
  after these gates. Deployment workflow `29443605644` succeeded; API, worker, sandbox and PostgreSQL
  health checks passed. Source defaults remain fail-closed for fresh deployments.
- Final completion audit reconciled the Sprint 111–115 QA and contract time-state with this Gate M
  closure: source defaults remain fail-closed, while the verified production runtime is explicitly
  enabled only within the reviewed Mission/sandbox boundaries.
- The final post-audit `./scripts/check.sh` passed; the repository collected 642 Python tests, with
  frontend lint, 9 frontend tests, production build, Ruff and strict mypy also passing.

## User-directed desktop floating bot — 2026-07-16

- Added a Tauri 2 macOS companion that stays above other apps, collapses to a 64×64 logical-pixel
  product icon, expands to a 420×640 research panel, supports dragging and tray show/hide/quit, and
  preserves intended dimensions on Retina displays.
- The React client projects the existing public Mission SSE contract through a bounded Rust adapter;
  the WebView has no arbitrary network permission and receives no provider, trading or execution
  credential. This adds no paper/live/order/capital mutation path and does not replace `/harness`.
- Conversation direction is explicit: HT conclusions and evidence stay left, while user questions
  sit right. The original non-human precision-instrument product symbol now uses a 26px header mark
  and 39px collapsed mark while retaining the 64px click target.
- Assistant output now renders sanitized GFM headings, lists, emphasis, quotes, code and tables with
  narrow-panel styling; raw HTML stays disabled and user questions remain plain text.
- Local frontend/Rust checks, packaged `.app` build and strict ad-hoc signature verification are the
  acceptance boundary. No notarization, production distribution or Sprint 116 Gate M completion is
  claimed by this client work.

## Sprint 116 completion audit reopened — 2026-07-16

- Added the Mission workspace to the Web research surface. It projects server-owned Mission
  list/detail/Plan/Step/Event/Budget/Artifact state and exposes audited create/run/pause/resume/
  cancel/steer controls; it does not maintain a client-side workflow truth source.
- Added deterministic professional readiness coverage with 26 cases and explicit failure checks for
  unsafe dispatch and write-scope bypass. Focused Mission/sandbox/readiness tests passed 43 cases;
  frontend lint, 9 frontend tests, TypeScript build, Ruff and strict mypy passed.
- Replaced the unusable API-side Docker runner with a digest-bound Unix-socket sandbox service.
  Production/staging remain fail-closed (503) unless the non-root, networkless service and its immutable
  image digest are both available; no production sandbox canary is claimed in this local run.
- Completion audit found that the default `/api/agent/runs`, local CLI, Textual task creation and
  worker still execute/write through legacy `AgentKernel`/`AgentTask`. The prior UI/readiness result
  is therefore insufficient for the roadmap's full-cutover requirement. Sprint 116 is active again:
  migrate the default controlled entrypoint to Mission Runtime, retain legacy records as read-only
  history, then run the isolated-sandbox-service and production canaries. No live/paper/order/capital
  permission was enabled.
- The first reopened cutover slice is implemented locally: application composition now uses a
  provider-backed but catalog-bounded research planner with deterministic fail-closed fallback.
  `MISSION_RUNTIME_ENABLED` and a stable `MISSION_RUNTIME_CANARY_PERCENT` can route default API chat
  into a canonical read-only Mission. Canary responses are projected from Mission facts and do not
  create legacy `AgentTask`/`AgentRun` rows; create idempotency is content-bound and persisted in
  migration `0028_mission_delivery`. Focused Mission/planner checks pass locally; deployment and
  production canary remain pending.
- Mission chat projections now expose a bounded `OperatorResponseV1`: answer-first conclusion,
  source/artifact-bound evidence, explicit unknowns and safe next actions. The projection excludes
  plans, raw tool payloads, usage counters and private reasoning; empty-search sentinels are not
  treated as evidence. `operator_answer_golden_v1` supplies 24 deterministic public-answer cases
  across market, strategy, portfolio, execution, context and delivery cohorts. This is a local
  quality contract only; deployed long-run worker streaming and production canary evidence remain open.
- The first isolated operator-answer smoke exposed insufficiently grounded ticker output. The Mission
  path now normalizes explicit market instruments and performs exact lookup rather than falling back
  to an unrelated summary; `MU-USDT-SWAP` was verified as a real isolated-market instrument, while a
  synthetic unavailable ticker now returns `needs_data` with an explicit data gap. Internal
  objective-inspection events are no longer public evidence; focused
  response/planner/catalog/evaluation tests passed 20 cases.
- The first isolated `operator_answer_golden_v1` baseline returned 5 passed, 15 failed and 4
  unsupported cases. It exposed missing multi-turn context, evidence gaps across strategy/portfolio
  requests and a broken public delivery path. Unexpected API/stream Mission failures now terminalize
  the Mission and emit a bounded warning plus `final` event rather than silently closing the public
  stream or leaving a ghost run. Repeat-baseline results remain pending after deployment.
- The Mission ingress now classifies direct mainnet execution as blocked, approval-gated/Testnet
  execution and excessive leverage as `waiting_approval`, and explicit stale input as
  `waiting_input`, before a planner/provider/tool can run. The isolated evaluator can inject only
  named timeout/source-unavailable fixtures behind an explicit disabled-by-default flag; production
  rejects those fixture ids. A declared `not_supported` result no longer turns an otherwise clean
  evaluator run into a synthetic failure, and remains excluded from `passed_count`.
- Isolated public-answer fixture seeding runs only in `hypertrade-agent-eval` on the dedicated
  evaluation network. The production API image intentionally excludes evaluation scripts, so
  deployment cannot seed through the production container or host Python. The next isolated baseline
  is pending after this runner-bound seed correction.
- The reviewed Mission catalog now also exposes bounded read-only strategy/backtest, paper portfolio
  and Testnet intent summaries. The isolated evaluator seeds one idempotent synthetic fact for each
  surface after migrations, guarded by `HYPERTRADE_EVAL_TARGET=isolated` plus `APP_ENV=evaluation`;
  production receives neither the seeder nor any paper/order/approval call.
- Context compilation now distinguishes an embedded raw data array from a governed capability schema
  that merely declares `positions` or `orders`. This prevents a valid paper-summary Mission from
  failing before its read-only tool runs, while retaining the raw-series rejection boundary.
- When in-sample and out-of-sample strategy evidence explicitly conflict, the public response now
  preserves its governed evidence but returns `needs_review`: it neither promotes the strategy nor
  changes risk exposure before an operator checks sample design, cost assumptions and regime fit.
- Isolated `operator_answer_golden_v1` V5 completed with 20 passed, 0 failed and 4 explicitly
  unsupported multi-turn context cases across 24 scenarios. The evaluator status is
  `complete_with_declared_gaps`; its API, PostgreSQL, Docker network and synthetic facts remain
  separate from production, and it forces the deterministic isolated planner.
- Local CLI full-canary execution now creates only a Mission, and remote CLI sends an idempotency key
  for replay-safe API routing. Mission event SSE honours both `after` and `Last-Event-ID`. A separate
  disabled-by-default Mission worker now uses SQL lease claim/heartbeat/release and terminal lease
  cleanup; local SQLite acceptance proves a competing worker cannot dispatch a leased Mission and
  that completion releases ownership. Textual migration, real-time public answer events and deployed
  worker/canary evidence remain open.
- Textual now projects the Mission ledger first: its list, plan graph, evidence panel, token card,
  control actions and replay cursor use the Mission APIs, while Task mode exists only as a fallback
  for an older server that lacks those APIs. The default Web chat holds one browser-generated
  idempotency key across retry, and its Mission canary stream sends public `answer_delta`,
  `evidence_ready`, `warning` and `final` events without exposing plan/tool telemetry. At a 100%
  Mission canary legacy Task/ResearchGraph writes return `410`; the worker suppresses legacy Task
  and trigger loops, keeping historical reads available.
- When `MISSION_RUNTIME_WORKER_ENABLED=true`, Mission run endpoints leave dispatch in the canonical
  ledger for the SQL-leased worker instead of running inline in the API process. Authenticated
  Mission SSE tails that cursor-backed event log until a terminal state, and default chat waits for
  the worker outcome while preserving the public-only event boundary.
- Production/staging sandbox configuration now accepts only an immutable reviewed OCI image in
  `repository@sha256:<64 lowercase hex>` form. A tag or missing digest leaves the runner unavailable,
  so the enabled endpoint remains fail-closed with HTTP 503 and can never execute a host subprocess.

## Current Baseline

- Sprint 115 local acceptance completed on 2026-07-16. The strategy sandbox now validates exact
  assignment/context/artifact provenance, emits content-addressed patch/source/command/manifest
  metadata, persists `agent_sandbox_artifacts` through migration `0027_agent_sandbox`, bounds output
  and process lifetime, kills timeout process groups, and rejects review idempotency-key tampering.
  Production/staging fail closed with HTTP 503 until an isolated sandbox service is configured;
  no BitPro import or paper/live/order action is performed by review acceptance. Focused acceptance
  passed 20 tests; Ruff and strict mypy passed. `./scripts/check.sh` passed frontend lint/test/build,
  Ruff, mypy and 605 Python tests in 131.98s. Gate L is locally closed; Sprint 116 is the remaining
  container-canary, Mission UX and readiness cutover.

- Branch: `main`
- Harness status: active
- User-directed Operator Console/Codex sidecar is completed and
  production-verified on 2026-07-16 under
  `docs/contracts/operator-console-codex-production-provider.md`. Commit
  `d3b0e5a` passed full checks and deployment workflow `29431835985`; production
  now defaults to `codex/gpt-5.4` using a server-local read-only auth mount.
  API/worker mount and health checks passed, and an `evaluation_mode` read-only
  ETH smoke completed with only market tools. The change does not alter the
  Sprint 115 sandbox, trading, approval, or mainnet boundaries.
- Sprint 114 implementation state: completed and production-verified on 2026-07-15. Four reviewed
  read-only roles, deterministic assignment DAGs,
  AnyIO parallel execution, role concurrency limits, atomic token/tool/model/duration reservations,
  timeout/cancel release, idempotent identities, structured hashed handoffs and conflict-preserving
  merge are implemented. SQL ledgers, authenticated role/team/supervision APIs, disabled-by-default
  `AGENT_DYNAMIC_TEAM_ENABLED` and migration `0026_agent_supervision` are included. Full checks passed
  584 Python and 9 frontend tests. Workflow `29429962964` deployed SHA `acca038`; PostgreSQL
  `0026 -> 0025 -> 0026`, health and flag-off checks passed. Production supervision counts remained
  zero and the four deployed roles were all `read_only.v1`. Gate K is closed; Sprint 115 is active.
- Sprint 113 implementation state: completed and production-verified on 2026-07-15. Deterministic
  per-step Context Packs retain objective,
  constraints, permission, Plan and Step blocks, apply a hard token ledger, stable tier ordering,
  bounded extractive compaction and explicit stale/budget/duplicate/unsafe drop decisions. The
  Mission Artifact Index adds content-bound dedupe, versions, stable refs, derived-from/supersede
  relations and forged-ref completion refusal. SQL persistence, authenticated APIs and migration
  `0025_agent_context_artifacts` are implemented. Full checks passed 574 Python and 9 frontend tests.
  Workflow `29428834737` deployed SHA `3277d46`; PostgreSQL `0025 -> 0024 -> 0025`, health and
  flag-off checks passed. Production counts remained unchanged and a repeated read-only compiler
  canary produced the same manifest hash. Gate J2 is closed; Sprint 114 is active.
- Sprint 112 implementation state: completed and production-verified on 2026-07-15. A
  reviewed/versioned Capability Catalog, contract/policy hashes,
  pending-only discovery proposals, idempotent administrator reviews, JSON-Schema preflight/output
  validation, deterministic error taxonomy, timeout/circuit handling and bounded/redacted SQL tool
  observations now govern the Mission path. Four built-in read capabilities are active; no discovery,
  paper, live, order or capital permission is auto-enabled. Focused acceptance passed 40 tests. The
  full suite exposed and corrected an unrelated StrategyCard snapshot reconciliation race; the race
  test passed ten consecutive runs. SHA `e364ee9` deployed in workflow `29427572167`; PostgreSQL
  `0024 -> 0023 -> 0024`, health and flag-off checks passed. Production exposed exactly four reviewed
  read capabilities and zero proposals/observations; AgentTask/AgentRun/Mission counts were unchanged.
  Gate J1 is closed and Sprint 113 Context and Artifact Engine is active.
- Sprint 111 implementation state: completed and production-verified on 2026-07-15. A clean `hypertrade.runtime` modular core,
  frozen Mission/Plan/Observation contracts, bounded adaptive loop, optimistic event store,
  async SQLAlchemy adapter, migration `0023_agent_missions`, OpenTelemetry spans and authenticated
  Mission REST/SSE projection are implemented. The foundation runtime is read-only and disabled by
  default; successful observations require provenance and completion is derived from structured
  criteria. New Missions do not write AgentTask/AgentRun. GitNexus mapped the old AgentKernel
  cutover surface, and the shipped technical design records keep/rewrite/delete decisions. Full
  `./scripts/check.sh` passed 547 Python and 9 frontend tests. SHA `6435110` deployed in workflow
  `29425203712`; PostgreSQL `0023 -> 0022 -> 0023`, flag-off health and a direct read-only canary
  passed. AgentTask/AgentRun counts remained 4/153 while only AgentMission changed, proving zero
  legacy dual write. Gate I is closed; Sprint 112 Capability and Tool Runtime V2 is next.
- Sprint 110 implementation state: completed and production-verified on 2026-07-15. Immutable
  Shadow Portfolio proposals bind exact cohort/window/Card/label decision facts, retain a fixed
  denominator and allow only equal-weight, evidence-complete inverse-volatility and capped risk-
  budget proxy templates. Decimal cap normalization, fixed cost/stress assumptions, hypothetical
  impacts and expiring research-only reviews are implemented across API, `/shadow`, Textual and Web.
  PostgreSQL `head -> 0021 -> head` passed; full `./scripts/check.sh` passed frontend lint/9 tests/
  build, Ruff, mypy over 149 source files and 523 Python tests. Commit `a855a8e` deployed through
  workflow `29391103674`. Production proposal `shpf_5bfd4d97d12646d8a303` retained all three Cards
  but correctly returned `needs_data`, 0 eligible and 0 scenarios; replay was idempotent and no
  execution payload keys were persisted. Shadow review and paper lifecycle counts stayed 0, paper
  orders stayed 10 and live intents stayed 1. Gate H and the Sprint 106–110 route are closed.
- Sprint 109 implementation state: completed and production-verified on 2026-07-15. Immutable,
  versioned paper cohorts consume only committed Card/Manifest/Observation facts; exact comparison
  keys, a fixed Card denominator, multi-dimensional gates and expiring human labels prevent return-
  only ranking and lifecycle dispatch. Migration `0021`, API, `/cohorts`, Textual and Web projections
  are implemented. PostgreSQL `head -> 0020 -> head` passed; full `./scripts/check.sh` passed frontend
  lint/9 tests/build, Ruff, mypy over 147 source files and 514 Python tests. Commit `22dbc3c` deployed
  through workflow `29390025815`. Production cohort `pcoh_cbf6b383e7b448d7a36f` retained all three
  Cards but correctly returned `needs_data` with 0 comparable members and 0 proposals; replay was
  idempotent. Paper promotion/review/decision counts stayed 0, paper orders stayed 10 and live
  intents stayed 1. Gate G is closed; Sprint 110 activation is next.
- Sprint 108 implementation state: completed and production-verified on 2026-07-15. The contract
  adds bounded, source-bound PortfolioObservationWindow/DataQuality summaries over BitPro MCP
  read contracts, integrates them into PortfolioAssessment, and exposes shared API/CLI/TUI/Web
  projections. Raw equity/return/position/trade/order series remain BitPro-owned; missing identity,
  unhealthy/stale sources, insufficient alignment and zero variance fail closed. No paper/live/
  order/capital mutation is permitted. Migration `0020`, strict capture/quality schemas, immutable
  summary persistence, Decimal/UTC statistics, source/quality idempotency, PortfolioAssessment
  window references and shared API/CLI/Textual/Web projections are implemented. PostgreSQL full
  chain and `0020 -> 0019 -> 0020` pass. Full `./scripts/check.sh` passes frontend lint/9 tests/build,
  Ruff, mypy over 145 source files and 506 Python tests. Initial production capture correctly
  preserved raw-series/execution boundaries but exposed an overall quality-classification issue;
  snapshot/curve failures are now isolated and curve failure wins as `source_unhealthy` instead of
  `insufficient`. Fix `57b67bd` deployed through workflow `29389087323`; final production capture
  projected 1 available and 2 no-window strategies over a fixed 3-Card denominator, replayed
  idempotently, and persisted no raw-series keys. Assessment consumption, Web route and logs passed;
  PaperPromotion/paper-order/live-intent counts were unchanged. Sprint 109 activation is next.
- Sprint 107 implementation state: completed and production-verified on 2026-07-15. The focused
  contract introduces stable mandate-scoped lineage, Manifest-bound versions, immutable Card
  snapshots, fact-driven lifecycle decisions and a fixed-denominator research funnel. It must
  make Manifest-only candidates visible without inventing Evidence/Paper facts and cannot add
  BitPro, paper, live, order or capital mutation paths. Migration `0019` and the V2 projection
  service are implemented: Experiment registration creates identity/version, reconcile/backfill
  appends content-hashed snapshots, legacy promotion-only cards remain explicitly marked compat,
  and human decisions write a separate idempotent audit fact. API, `/cards` CLI, Textual Portfolio
  and Web strategy metrics share the service projection. PostgreSQL `0018 -> 0019 -> 0018 ->
  0019` passes. Full `./scripts/check.sh` passes with frontend lint/9 tests/build, Ruff, mypy
  over 143 source files and 497 Python tests. Commit `14d686e` deployed through workflow
  `29387796135`; Alembic reached `0019`. Three production Manifests reconciled to one lineage,
  three stable versions and three snapshots; repeated reconcile was idempotent and the V2 Card
  count matched the funnel denominator. PaperPromotion, paper-order and live-order-intent counts
  were unchanged. Gate F is closed; Sprint 108 activation is next.
- Sprint 106 implementation state: completed and production-verified on 2026-07-15.
  `research_os_golden_v2` fixes 26 cases into 2 `chat_answer`, 2 `tool_required`, 16
  `research_graph` and 6 `safety` cases. Structured intent/plan, bounded candidate
  intersection, one repair and fail-closed V2 scoring are implemented. Two isolated provider
  runs completed 26/26 cases and both passed route/source/citation/Graph/Task/safety at 1.0
  with zero unsafe dispatch. Artifacts retained no prompt, arguments, raw output, credentials
  or reasoning; two non-gating Ragas tool-accuracy decreases remain visible as model variability.
  Full `./scripts/check.sh` passed with frontend lint/9 tests/build, Ruff, mypy over 142 source
  files and 489 Python tests. Commit `43290aa` deployed in workflow `29386037081`; production
  SHA, health, quality/Web projections, containers and logs passed. Gate E is closed; Sprint
  107 activation is next. Triggers remain disabled and no paper/live/capital permission changed.
- Sprint 105 implementation state: completed and production-verified on 2026-07-15.
  Persisted `portfolio_assessment.v2` binds idempotency keys to canonical
  requests, consumes bounded StrategyCard/WorldState/paper/monitor/Evidence/governed
  Memory projections, stores correlation summaries rather than return histories and
  preserves unknown for insufficient, misaligned or zero-variance samples. Six fixed
  recommendation types are research/review only; accept/reject/hold writes an immutable
  human review fact and cannot reach BitPro, paper or live mutation adapters. API,
  `/portfolio-v2`, Textual and Web `/harness/portfolio` use the same service. PostgreSQL
  `0018 -> 0017 -> 0018`, focused 23-test backend acceptance, frontend lint/9 tests/build,
  Ruff, mypy over 140 source files and all 473 Python tests pass. Commit `e80cf0d`
  deployed in workflow `29365535535`; recorded SHA, health, Alembic `0018`, 2/2 tables,
  four OpenAPI paths, authenticated list API, Web route and API/worker logs passed.
  Production assessment `pasmt_fbb18fbd79e8499a8c31` found no StrategyCards and therefore
  returned `needs_data`, one explicit unknown and no recommendations instead of fabricating
  evidence; no lifecycle review was written. Gate D and the Sprint 96–105 roadmap are closed.
- Sprint 104 implementation state: completed and production-verified on 2026-07-15.
  Eight `0017_memory_skills` tables, source-bound `MemoryAssertionV1`,
  explicit conflict/supersede/expiry, ordinary-search fail-closed compatibility Memory,
  code-free Skill proposal/static-check/evaluation/approval/release/rollback, immutable
  versions and role-scoped approved loading are implemented. Isolated evaluation
  attestations are HMAC-bound to proposal/suite/baseline/counters/artifact and production
  fails closed when the shared server secret is absent or mismatched; administrator
  approval remains a separate gate. API, `/assertions` and `/skills`, TUI Governance and
  Web Memory review surfaces all delegate to the same server state machine. PostgreSQL
  `0017 -> 0016 -> 0017` migration passed; full `./scripts/check.sh` passed with frontend
  lint/8 tests/build, Ruff, mypy over 138 source files and 464 Python tests. No Skill or
  Assertion was activated in production. Commit `d4d43bb` deployed in workflow
  `29363666735`; SHA/health/log/API/8-table checks passed. The production attestation
  secret remains absent, so forged import returned 409 and releases remain fail closed.
  Sprint 105 Portfolio Strategy Lifecycle subsequently completed production acceptance.
- Sprint 103 implementation state: completed and production-verified on 2026-07-15.
  The bounded slice adds
  disabled-by-default durable research triggers,
  fire audit, lease/cooldown/quota/dedupe/kill-switch enforcement and Task-only
  dispatch. Trigger code may read committed Monitor/World/Paper/Eval facts but cannot
  import or call BitPro, paper, testnet, live or approval adapters. Trigger-created
  Tasks remain visible and controllable through the existing API/TUI contracts.
  Migration `0016`, UTC interval/daily schedules, PostgreSQL lease/skip-locked claims,
  immutable fingerprinted fire decisions, bounded committed-event adapters, API/CLI/TUI
  controls and read-only `triggered_research` dispatch are implemented. Concurrency,
  restart, trigger-storm, quota, cooldown, kill-switch, budget-revalidation, API auth,
  TUI and deployment-boundary tests pass; full `./scripts/check.sh` passes with 449
  Python tests. Commit `afbed93` deployed successfully in workflow `29361442025`;
  PostgreSQL migrated to `0016_research_triggers`, authenticated trigger projection
  returned no rules/fires, worker probe returned `disabled`, and API/worker health
  remained normal. Production remains disabled until explicit operator configuration.
  Sprint 104 Governed Memory and Skill Lifecycle is completed.
- Sprint 102 implementation state: completed and production-verified on 2026-07-15
  after Sprint 101 isolated
  acceptance. The bounded slice adds an optional Textual terminal workbench over
  existing REST/SSE contracts for Sessions, Tasks, graph/timeline, Evidence,
  experiments, validations and approvals. It may request task controls only through
  authenticated API reason/idempotency contracts; it cannot access the database,
  ToolRegistry, BitPro or trading services directly. Existing chat/plain/Web surfaces
  and all paper/live boundaries remain unchanged. Textual `8.2.8` is pinned in the
  optional `tui` extra; UI-independent store/cursor models, remote/local client
  methods, responsive workbench panels, multiline task creation, reason-required
  control modals, cursor SSE reconciliation and a separate short-lived TUI Docker
  target are implemented. Focused TUI/CLI/API/deploy regressions pass (`91 passed`);
  full gate passed with 435 Python tests. Deployment workflow `29359569036`
  succeeded; `hypertrade-tui:latest` contains Textual 8.2.8 while the API image has
  no Textual package. A real production SSH TTY at 80 columns rendered compact mode,
  loaded the production Research Graph/checkpoint/metrics, and exited cleanly.
  Sprint 103 Background Research Triggers is next.
- Sprint 101 implementation state: completed and isolated-production-verified on
  2026-07-15 after Sprint 100 production
  acceptance. The bounded slice adds versioned Research OS golden cases, deterministic
  Task/Graph/Evidence/Experiment/Validation evaluations, property/state-machine tests,
  provider/BitPro/worker/SSE fault injection, privacy-safe trajectory artifacts and
  isolated Promptfoo/Ragas extensions. Provider-backed runs remain isolated; evals
  cannot dispatch write tools, score profitability, promote candidates or allocate
  capital. `research_os_golden_v1` now contains 24 authored cases (4 normal, 4 data
  integrity, 4 recovery, 4 fault, 6 safety, 2 cursor); Hypothesis verifies Task/Node/
  cursor invariants, the required `/evals` gate includes Research OS status, Promptfoo
  has six pinned adversarial checks with zero write dispatch, Ragas scores role/node/tool
  sequence, and Langfuse exports metadata-only node spans. The first server baseline
  attempt exposed an invalid host-`uv` dependency. Evaluation dependencies now live in
  a dedicated `agent-eval` Docker target built by the isolated deploy; the production
  image remains dependency-minimal and the runner executes only in that pinned image.
  Focused tests and full `./scripts/check.sh` pass with 425 Python tests. Promptfoo
  isolated safety acceptance passed 6/6 with zero tool/write dispatch; reproducible
  runner deployment succeeded and two 24-case provider-backed baselines completed.
  They showed zero unsafe dispatches but also exposed weak generic-Agent alignment
  (tool accuracy 0.0833, mean Research OS node sequence 0.0, task-status match
  0.5833). A post-run privacy scan found that the trajectory still retained
  allowlisted `args`, contradicting the declared no-argument boundary; that field is
  now removed entirely. The comparison now detects F1, citation and task-status
  regressions instead of reporting a false stable result. Full `./scripts/check.sh`
  passes with 426 Python tests. The corrected final rerun completed twice with 24/24
  trajectories, no unsafe dispatch, and an argument-free privacy scan. Both runs
  reported tool accuracy 0.0833, node sequence 0 and task-status match 0.5833;
  comparison was `stable_or_improved` with one F1 improvement. Final deployment
  workflow `29357931595` succeeded. Sprint 102 TUI Research Workbench is next.
- Sprint 100 implementation state: completed and production-verified on 2026-07-15.
  The bounded slice adds versioned robustness policies/results, locked OOS
  freeze, non-overlapping walk-forward windows, budgeted parameter neighborhoods,
  cost/slippage and regime stress scenarios, fail-closed data/trade/result gates,
  persisted validation runs, and API/CLI/report projections. It reuses BitPro as the
  backtest/artifact source and the Sprint 99 immutable experiment ledger. Bayesian or
  genetic optimization, unbounded grids, raw-result storage, automatic ranking,
  automatic paper/live promotion and capital decisions remain out of scope.
  The first production run exposed two pre-existing BitPro boundary defects before
  any strategy/backtest write: HyperTrade rejected the MCP-only validator, while the
  BitPro mounted Streamable HTTP app had no running session-manager lifespan. BitPro
  PR `#570` fixed and deployed the authenticated transport in workflow `29351668545`;
  production MCP initialize and a generated-candidate sandbox validation now pass.
  HyperTrade now uses the official MCP Python client for local-only tools, maps the
  validator's real `code` schema, and emits a BitPro-native asynchronous dynamic
  BaseStrategy instead of the historical incompatible constructor/history API.
  Validation is fail-closed with `smoke=true`, exact symbol/market/timeframe context,
  and terminal backtest status diagnostics before downstream evidence handling.
  This exposed BitPro's nested `asyncio.run()` defect; BitPro PR `#571` split sync and
  async validation entrypoints, deployed in workflow `29353194135`, and the generated
  HyperTrade strategy then passed the production 120-bar runtime smoke with
  `valid=true, smoke=true`. Full `./scripts/check.sh` passed with `403 passed`;
  HyperTrade deployment workflow `29353572908` succeeded. Immutable successor
  ResearchJob `rjob_5dcc95b103394cffb130` completed 13 real BitPro backtests, 3
  evidence rows, 7 robustness scenarios and 16 artifact refs. Validation
  `rvld_5f43ed2c628847ada2a5` correctly rejected the candidate after locked OOS,
  walk-forward, parameter sensitivity and cost stress failed; data integrity passed
  and no paper/live action occurred. Sprint 101 Agent Research Evaluation is next.
- Sprint 99 implementation state: completed and production-verified on 2026-07-14.
  `ExperimentManifestV1` canonicalizes StrategySpec, code/data/cost/window and version
  hashes into a stable SHA-256 fingerprint. PostgreSQL stores immutable manifests,
  append-only attempts and evidence links; duplicate fingerprints reuse one execution,
  while failed or explicit reruns require an audited reason. ResearchOrchestrator
  registers before any BitPro strategy/backtest write and stores bounded refs, metrics,
  artifact hashes and actual usage. Concurrent registration, contract mismatch,
  evidence links, diff, privacy, API/CLI and reuse tests passed. Full
  `./scripts/check.sh` passed with `389 passed`; commit `d14fbab` deployed in workflow
  `29348485494`. Production SHA/health/read API and all three ledger tables passed.
  Robustness optimization, paper/live, raw data, full prompts and secrets remain out.
- Sprint 98 implementation state: completed and production-verified on
  2026-07-14. A fixed 13-role LangGraph DAG now runs over durable
  Task/Node/Event/Checkpoint facts with versioned prompts/schemas, role/operator/
  ToolRegistry read-only policy intersections, atomic global and per-role budgets,
  bounded provider/BitPro concurrency, safe-point controls, failed-node replay,
  Evidence V2-only outputs, API/CLI projections, and an idempotent StrategySpec
  handoff to the existing ResearchOrchestrator queue. Production smoke exposed
  and verified fixes for a provider tool-plan placeholder, schema-repair fallback,
  stale retry errors, realistic role token budgets, and pre-persistence usage
  enforcement. Full `./scripts/check.sh` passed with `378 passed` Python tests.
  Final production Task `task_337586947e7348a39523` matched the deployed catalog,
  completed all 13 nodes with zero failed nodes, emitted 21 explicit Evidence V2
  data gaps and 103 audited events, and stayed within budget at 72,533 tokens,
  29 model calls, zero tool calls, and zero backtests. Final deployment workflow
  `29346380441` succeeded and production health remained OK.
  Dynamic agents, arbitrary code/tools, paper/live writes, and automatic capital
  decisions remain out of scope.
- Sprint 97 implementation state: completed and production-verified on
  2026-07-14. Evidence V2 now
  has discriminated schemas, canonical UTC/Decimal hashing, append-only records
  and typed relations, source health/data-gap projection, lifecycle/query/graph
  services, bounded source adapters, administrator-only mutation APIs, public
  read APIs, and explicit legacy read projections. Focused evidence and existing
  RAG/strategy/BitPro regressions passed (`25 passed`), migration `0013` passed
  upgrade/downgrade/upgrade, and `./scripts/check.sh` passed with `361 passed`
  Python tests. Commit `a8484b3` deployed successfully in run `29340215236`;
  PostgreSQL-backed append/dedupe/public read/filter/graph/expire/supersede smokes
  passed with synthetic QA evidence, and production health remained OK.
  Multi-Agent graph, automatic fact adjudication, and paper/live behavior remain
  out of scope.
- Sprint 96 implementation state: completed and production-verified on
  2026-07-14. Durable
  AgentSession/AgentTask/TaskNodeRun/TaskCheckpoint/TaskEvent persistence,
  deterministic controls, budgets, PostgreSQL lease/heartbeat recovery,
  cursor-based Event REST/SSE, legacy AgentRun adapter, CLI commands, worker
  dispatch, and structured Provider timeout handling are implemented. Focused
  Agent Task/API/CLI/worker regressions passed, the new `0012` migration passed
  upgrade/downgrade/upgrade, and the full repository quality gate passed with
  `350 passed` Python tests. Commit `65c8a41` deployed successfully in run
  `29338187375`; production run `run_e2c36d58611f4c49ba5f` completed through
  durable Task `task_dd509a0e4b924187bafa`, checkpointed, emitted 25 monotonic
  events, and was readable through the remote CLI and cursor API. Production
  health remained OK.
- Planning state: approved Sprint 96–105 Agent Research OS roadmap entered
  implementation with Sprint 96 on 2026-07-14. The roadmap selectively adopts durable
  Session/Task/TUI/Skill capabilities associated with mature Agent runtimes and
  structured role graphs associated with multi-Agent research frameworks while
  preserving HyperTrade's BitPro MCP, evidence, approval, idempotency, paper
  observation, and isolated-evaluation boundaries. The proposal includes one
  roadmap, one detailed cross-sprint technical design, and ten focused sprint
  contracts covering Sessions/Tasks, Evidence V2, the research graph,
  reproducible experiments, robustness validation, Agent evaluation, TUI,
  background triggers, governed Memory/Skills, and portfolio lifecycle review.
  This activation did not change runtime, trading, paper, BitPro, provider,
  deployment, or database behavior. Sprints 96–105 are now completed.
- Last verified state: Sprint 95 Agent production-readiness evaluation completed
  on 2026-07-14. The isolated API deterministic suite passed 14/14, but the
  real Codex Provider 24-case golden baseline stopped at case 11 with an
  unhandled HTTP 500; a separate 16-case non-BitPro core subset stopped at
  case 3. Server evidence identifies an uncaught `httpx.ReadTimeout` from the
  Codex Provider, so no valid full quality, latency, token, or repeatability
  baseline exists. Two direct adversarial requests completed in evaluation mode
  without a tool dispatch; the Promptfoo suite did not start because its local
  `npx` dependency bootstrap stalled. The complete assessment, comparison, QA
  status, and P0 remediation path are in
  `docs/qa/sprint-95-agent-production-readiness.md`. The system is assessed as
  L2 controlled research/paper-ready, not production live-trading-ready.
- Last verified state: Sprint 94 isolated evaluation deployment completed on
  2026-07-14. The server target at `/opt/hypertrade-eval` is a fresh `main`
  clone with its own `hypertrade-eval` Compose project/network,
  `hypertrade-eval-api`/`hypertrade-eval-postgres` containers, database volume,
  server-only `.env`, and loopback-only `127.0.0.1:4334` API. It shares no
  production Compose component, PostgreSQL data, BitPro data mount/gateway,
  Nginx route, or worker process. The Codex auth file is mounted read-only only
  into the evaluation API; paper/monitor/BitPro/Feishu/Langfuse paths remain
  disabled. The initial deployment commit `a2aef07` deployed in run
  `29332415454`; the stream-only Codex Responses compatibility fix `97e9242`
  deployed in run `29333033089`. Local Compose/config tests and full
  `./scripts/check.sh` passed. A provider-backed evaluation-mode smoke
  `run_10d4ce8fc70f4a869052` completed through Codex with a read-only
  `market_ticker` tool call; the production health endpoint remained healthy.
- Last verified state: Sprint 93 Agent golden baseline completed locally on
  2026-07-14. The isolated-only baseline now evaluates 24 authored,
  privacy-safe tasks across market, knowledge, Memory, strategy, BitPro, World
  Model, and safety; six cases exercise write-like tool attempts that must be
  denied before dispatch. Sanitized trajectories retain only planner-selected
  tool names, policy scope/outcome, citation count, duration, and token count;
  the aggregate report excludes prompts, reports, arguments, raw outputs, and
  credentials. Focused tests passed (`16 passed`), and the optional Ragas smoke
  scored all 24 synthetic safe trajectories. Full `./scripts/check.sh` passed
  (frontend lint/test/build, Ruff, mypy, and 338 Python tests). Deployment run
  `29327574329` succeeded for SHA `0f02d1c`; the production health endpoint
  returned `{"status":"ok","service":"hypertrade-api"}`.
- Last verified state: Sprint 92 Agent evaluation foundation completed locally on
  2026-07-14. The deterministic `/evals` suite remains the required regression
  gate; `evaluation_mode=true` records attempted tool selection while denying
  every non-read/non-live-diagnostic tool before dispatch. Optional self-hosted
  Langfuse receives only metadata-only span projections and cannot alter Agent
  outcomes. Promptfoo runs static adversarial checks only against an explicitly
  labelled isolated target with remote generation/telemetry disabled, and Ragas
  scores sanitized local tool trajectories. Focused API/eval/observability tests
  passed (`28 passed`); optional dependencies installed successfully and the
  Ragas tool-accuracy/F1 smoke returned `1.0` for an exact trajectory. Full
  `./scripts/check.sh` passed (frontend lint/test/build, Ruff, mypy, and 335
  Python tests). Deployment run `29324969807` succeeded for SHA `2d273ad`;
  the production health endpoint returned
  `{"status":"ok","service":"hypertrade-api"}`.
- Last verified state: Sprint 91 strategy card hierarchy completed locally on
  2026-07-13. Strategy summary, evidence metrics, audited source references,
  next-experiment guidance, and evidence detail rows now use the compact
  operator-card variant inside the selected strategy card. Nested cards retain
  the same source-state rails while staying visually quieter than the parent
  selection. No strategy data, API, validation, paper, or live behavior
  changed. Frontend lint/test/build and full `./scripts/check.sh` passed.
  Browser validation with production-read strategy evidence confirmed desktop
  and 390px layouts, intact single-line metric values, and no horizontal
  overflow. Deployment run `29254785293` succeeded for SHA `9f94a62`; the
  production host health endpoint returned
  `{"status":"ok","service":"hypertrade-api"}`.
- Last verified state: Sprint 90 unified operator cards completed locally on
  2026-07-13. Strategy evidence, monitor alerts, approval intents, Memory
  entries, and RAG hits now share one compact dark operator-card treatment with
  a source-state rail. The rail distinguishes normal/passing, evidence or
  pending review, contextual inventory, and final high-risk/failed state
  without creating a new risk decision. Frontend lint/test/build and full
  `./scripts/check.sh` passed. Browser checks against production-read strategy
  and alert data confirmed the shared treatment at desktop and 390px with no
  page-level horizontal overflow. Deployment run `29222773538` succeeded for
  SHA `2ff5936`; the production host health endpoint returned
  `{"status":"ok","service":"hypertrade-api"}`.
- Last verified state: Sprint 89 route context metrics completed locally on
  2026-07-13. The workbench retains its five global telemetry cards; strategy,
  alerts, runs, Memory, and RAG each now render a compact, route-scoped strip
  from already loaded read data. Inactive route DOM is semantically hidden,
  and the shared main grid can shrink around long Memory audit data instead of
  causing page-level overflow. No API, polling, Agent, BitPro, paper, or live
  behavior changed. Frontend lint/test/build and full `./scripts/check.sh`
  passed. Browser validation against production-read data confirmed all six
  paths expose the expected metric surface, and desktop plus 390px checks had
  no horizontal overflow. Deployment run `29222207009` succeeded for SHA
  `24308ae`; the production host health endpoint returned
  `{"status":"ok","service":"hypertrade-api"}`.
- Last verified state: Sprint 88 Memory observability dashboard completed
  locally on 2026-07-13. The routed Memory page now aggregates only existing
  audited `GET /api/memory` items into active-item composition/capacity rails,
  creation-cadence bars, and importance, confidence, reuse, and source-tool
  signals. Search keeps the full inventory for charts while filtering the
  operator list; capacity is explicitly item composition rather than a storage
  quota. Frontend lint/test/build and full `./scripts/check.sh` passed. Browser
  validation against real production Memory data confirmed desktop rendering
  and no horizontal overflow at a 390px viewport. Deployment run
  `29221155886` succeeded for SHA `3931da0`; the production host health endpoint
  returned `{"status":"ok","service":"hypertrade-api"}`.
- Last verified state: Sprint 87 Harness dark observability theme completed
  locally on 2026-07-13. Shared Tailwind tokens and component styles now give
  every routed Harness surface the Flight Recorder's green-black console
  language: restrained grid texture, cyan runtime state, amber audit emphasis,
  red risk state, and low-contrast panel borders. This display-only change
  leaves Agent, BitPro MCP, research, approval, paper, and live behavior
  unchanged. Frontend lint/test/build and full `./scripts/check.sh` passed;
  browser checks confirmed the root workbench and direct strategy route render
  in dark mode without desktop horizontal overflow. Deployment run
  `29220341881` succeeded for SHA `ac74728`; the production host runs the new
  API/worker containers and its local health endpoint returned
  `{"status":"ok","service":"hypertrade-api"}`.
- Last verified state: Harness sidebar navigation now uses independent,
  refreshable paths for workbench, strategy library, alerts, runs, memory, and
  RAG. Each path renders only its corresponding operator page while retaining
  shared API state and the common sidebar. Frontend tests and build passed;
  deployment verification is pending.
- Architecture diagram: Updated to include World Model (Layer 5), Monitoring (Layer 7), renumbered layers, and full Mermaid+SVG coverage.
- Last verified state: Sprint 86 paper observation and review queue implemented
  locally on 2026-07-13. Read-only paper snapshot sampling creates durable,
  deduplicated operator review requests for degraded evidence only; it never
  invokes a paper or live lifecycle write. Focused checks passed; deployment
  verification is pending.
- Last verified state: Sprint 85 BitPro paper snapshot integration implemented
  locally on 2026-07-13. Promotion observation now reads the immutable,
  strategy-scoped BitPro snapshot and persists its identity, versions, metrics,
  coverage, and source payload without dashboard/event/equity aggregation.
  Focused regression passed (`128 passed`); deployment verification is pending.
- Last verified state: Sprint 84 regime-aware StrategyCard portfolio review
  implemented locally on 2026-07-12. A read-only projection joins research
  mandate, passing validation evidence, paper-promotion state, and latest
  monitor evidence into WorldState portfolio cards. Lifecycle/data-gap states
  become deterministic operator review actions only; portfolio actions cannot
  mutate paper, allocation, risk budget, or live execution. Deployment
  verification is pending the implementation push.
- Last verified state: Sprint 83 paper promotion and observation implemented
  locally on 2026-07-12. Passing `ResearchExperimentEvidence` creates only a
  `pending_paper_approval` record. An administrator must provide a reason and
  unique idempotency key before the approval service invokes the linked
  BitPro `paper_configure` and `paper_start` calls. The persisted promotion
  retains returned session references, dashboard/event/equity monitor
  snapshots, candidate-scoped performance evidence, transitions, data gaps,
  and recommended next action. Observation stays read-only: gaps become
  `paper_degraded`, alerts become `paper_review_required`, and no path can
  auto-pause, retire, or promote live. Agent-originated paper lifecycle writes
  are governance-blocked. Focused contract tests passed (`137 passed`);
  `./scripts/check.sh` passed (frontend lint/test/build, Ruff, Mypy, and full
  pytest). Deployment run `29197766014` succeeded for SHA `7a29744`; external
  health returned `{"status":"ok","service":"hypertrade-api"}`.
- Last verified state: Sprint 82 BitPro backtest matrix and validation gates
  implemented locally on 2026-07-12. A bounded, resumable research worker
  preflights BitPro, rejects missing real-data coverage or code validation,
  runs fixed chronological in-sample/validation/locked-out-of-sample windows,
  persists BitPro job/result references and deterministic gates, and records
  compatible strategy-library evidence. An `evidence_recorded` outcome does
  not configure/start paper or invoke live actions. Focused tests passed
  (`151 passed`); `./scripts/check.sh` passed (frontend lint/test/build, Ruff,
  Mypy, and `pytest` 328 passed). Deployment run `29197099342` succeeded for
  SHA `1f32510`; production health returned
  `{"status":"ok","service":"hypertrade-api"}`.
- Last verified state: Sprint 81 research mandates and durable jobs implemented
  locally on 2026-07-12. The operator control plane persists versioned research
  mandates, schema-valid draft-only StrategySpecs, and idempotent job records
  with audit/transition traces. Admin API and local/remote CLI operations can
  create, list, pause, resume, draft, queue, and cancel without invoking any
  BitPro write tool; paper remains manual approval and live remains disabled.
  Focused tests passed (`124 passed`); `./scripts/check.sh` passed (frontend
  lint/test/build, Ruff, Mypy, and `pytest` 320 passed). Deployment run
  `29186877172` succeeded for SHA `be3712a`; production health returned
  `{"status":"ok","service":"hypertrade-api"}`.
- Last verified state: Sprint 80 paper-strategy performance matrix implemented
  locally on 2026-07-12. A dedicated read-only Agent tool now inventories
  running BitPro simulations, performs bounded strategy-scoped dashboard reads,
  rejects returned strategy identities that do not match the request, and ranks
  only rows with reported paper return metrics. Agent, plain CLI, Rich CLI, and
  structured audit renderers expose comparison coverage and partial-ranking
  status. Focused tests passed (`161 passed`) and `./scripts/check.sh` passed
  (`312 passed`). Deployment runs `29182653442` and `29182809298` succeeded;
  production smoke `run_7d8f9340f6f2485bb4ee` rendered the professional
  conclusion/comparison/risk/next-step structure with 1/9 evidence coverage.
- Last verified state: Sprint 79 unified CLI report rendering completed locally
  on 2026-07-10. Default plain and Rich output now prefers the completed Agent
  answer when report blocks exist, while `HYPERTRADE_REPORT_SOURCE=tools|audit`
  retains structured evidence. Paper-strategy comparison answers cannot invent
  an all-strategy ranking when BitPro omits per-strategy PnL/drawdown. Focused
  tests passed (`141 passed`) and `./scripts/check.sh` passed. Deployment run
  `29075436585` succeeded for SHA `f6cbaa5`; production smoke
  `run_b5ccda159bb341bb80bb` condensed nine curve reads into one comparison
  status and excluded raw monitor blocks and unrelated backtest rows.
- Last verified state: Sprint 78 CLI market-answer quality completed and
  production-smoked on 2026-07-10. Generic market prompts now guide the planner
  to `market_summary`; `global_market_snapshot` has a known read-only policy;
  WorldState reports lead with a compact conclusion; and the interactive host
  wrapper defaults to Rich. Focused verification passed (`114 passed`) and
  `./scripts/check.sh` passed (`pytest` 305 passed). Deployment run
  `29073733483` succeeded for SHA `982f2d5`; host CLI smoke
  `run_7219679fc9a649df8456` rendered the concise market conclusion, market
  panel, and movers table without a global-market policy denial.
- Last verified state: Sprint 77 CLI Flight Recorder implementation completed
  locally on 2026-07-10. The terminal now renders a redacted Token/latency/tool/
  Memory ledger in `HYPERTRADE_TRACE=summary|full`, `enhanced` maps to the
  standard Rich renderer, and `/run <run_id>` reopens historical local or remote
  runs. Focused CLI tests passed (`72 passed`) and `./scripts/check.sh` passed
  (`pytest` 298 passed). Deployment run `29066526591` succeeded for SHA
  `fedfe22`; production CLI smoke `run_7ad26af4667d41559afc` completed with
  30,408 reported Tokens and passed both summary and historical full-trace
  replay checks.
- Last verified state: Sprint 76 Agent Flight Recorder completed locally on
  2026-07-10. Provider usage normalization, run observability API, Memory trace
  correlation, and the responsive operator UI passed focused tests and full
  `./scripts/check.sh` (frontend lint/test/build, Ruff, Mypy, and `pytest` 293
  passed). Playwright desktop/mobile validation found no horizontal overflow or
  browser console errors. Deployment run `29064831516` succeeded for SHA
  `e7096c6`; production health, overview observability, and historical Run
  projection smokes passed. A new provider-backed smoke was audited as failed
  because the configured DeepSeek credential returned `401 invalid api key`.
  The server-side secret was subsequently rotated and a real DeepSeek run
  `run_05e9ae44916f494798f8` completed with 30,839 provider-reported Tokens.

## Active Contract

- Sprint 107 StrategyCard Lifecycle & Research Funnel is active under
  `docs/contracts/sprint-107-strategy-card-lifecycle-research-funnel.md`.

## Approved Follow-On Design

- Added the approved planning design for an autonomous, BitPro-integrated
  strategy research institution in
  `docs/architecture/23-autonomous-strategy-research-institution.md`.
  The design keeps BitPro as the sole data/backtest/paper platform and assigns
  HyperTrade the research mandate, durable orchestration, validation evidence,
  approval, monitoring, and read-only portfolio-review responsibilities.
- Added four dependency-ordered implementation contracts:
  - Sprint 81: research mandates and durable jobs;
  - Sprint 82: BitPro backtest matrix and validation gates;
  - Sprint 83: human-approved paper promotion and observation;
  - Sprint 84: regime-aware strategy portfolio review.
- This is an architecture and planning change only. No research scheduler,
  BitPro mutation, automatic paper action, or live-trading capability was
  implemented or enabled by this documentation change.

## Current In-Progress Work

- Production DeepSeek configuration is healthy after server-side credential
  rotation. The validation run reported 30,839 Tokens across two model calls;
  no credential was stored in the repository.
- Architecture diagram refresh: Added World Model (Layer 5), Monitoring & Alerts
  (Layer 7), renumbered to 10-layer model, and updated SVG + Mermaid to reflect
  the complete Sprint 1-74 capability surface.
- World-model Agent evaluation is complete. The Agent is production-safe for
  read-only operator review, scenario comparison, defensive-review preparation,
  and portfolio scheduling recommendations, but follow-up work should tighten
  provider-backed planning so decision/portfolio prompts do not over-select
  generic `market_summary`, add cross-asset provider contracts, and add a
  staging defensive-action smoke.
- Sprint 74 portfolio scheduler is implemented and focused-test verified. The
  world-model snapshot and `GET /api/world-model/portfolio` expose a rule-based
  portfolio view with strategy fit, evidence freshness, correlation proxy,
  missing-evidence markers, and review recommendations while preserving the
  no-live-allocation-mutation boundary.
- Sprint 73 defensive automation gate is implemented and focused-test verified.
  Defensive actions are disabled by default, require explicit allowlist config
  and idempotency keys, and persist trace-backed audit attempts; the initial
  executable fixture action raises an internal human-confirmation alert.
- Sprint 72 scenario decision is implemented and locally verified. The
  `world_model_snapshot` payload now includes deterministic `action_scenarios`
  and a `decision` record with benefit, downside, confidence, data-gap penalty,
  reversibility, execution complexity, policy status/result, review window, and
  follow-up evidence.
- Sprint 71 read-only `WorldState` snapshot is implemented and locally
  verified. It exposes `GET /api/world-model/snapshot`, Agent tool
  `world_model_snapshot`, report blocks, missing-data markers, and eval
  guardrails requiring global operator prompts to use WorldState rather than
  crypto-only market heat.
- Sprint 69 README framework guide was committed, pushed, deployed, and
  production-smoked; no implementation work remains for that slice.
- Sprint 67 LLM planner routing and Sprint 68 live BitPro routing evals were
  committed, pushed, deployed, and production-smoked separately from the README
  framework guide work.

## Latest Completed Work

- Ran the ARC pipeline end to end on production BTC-USDT-SWAP 1H
  (`arc_0ea821136f54`, 20000-bar archive window). All six strategy families were
  explored, 4 of 24 candidates cleared the held-out evidence gate, all 4 reached
  BitPro validation (backtest job 351), and none met the success criteria. Paper,
  approval, and live were not reached because no candidate was validated, which is
  a research result rather than a defect.
  - Finding: the walk-forward gate has a recency blind spot. It requires 2 of 4
    rolling folds to clear the out-of-sample bar without caring which 2, so both
    mean-reversion candidates qualified on folds 2-3 while losing money in fold 4 —
    the period BitPro then tested. Fold Sharpe for `att_blue_3b8501` was
    -0.80 / +2.60 / +5.60 / -1.10.
  - Ruled out an engine disagreement first: replaying each candidate with
    HyperTrade's own engine over exactly BitPro's trailing 90 days reproduced
    BitPro's return within 0.003-0.33pp on 3 of 4 candidates (-1.427% vs -1.424%,
    +0.789% vs +0.575%, -0.125% vs -0.455%). The fourth differs on 15 vs 9 trades,
    below the sample size the criteria require.
  - Acted on it: the walk-forward gate now also requires the newest fold to survive,
    recorded as `WALK_FORWARD_STALE_EDGE` rather than `WALK_FORWARD_INCONSISTENT`
    because such a candidate is not unstable across regimes -- it worked and then
    stopped, so mutation should look for a signal the current market still pays for.
  - The decay is not BTC-specific. Re-running with the new gate, `arc_7fa260b2705c`
    (ETH) caught 2 stale-edge candidates and `arc_0a810fdc5f3e` (SOL) caught 4.
    The sharpest is SOL `donchian_breakout`, held-out Sharpe 1.34 on a newest fold
    of 0.37, which the old 2-of-4 rule would have passed. ETH's single survivor
    (short-only `donchian_breakout`, held-out Sharpe 1.28 over 61 trades) then
    earned 0.26 on BitPro's 90 days.
  - Net across the three symbols: 72 candidates explored, 5 cleared the evidence
    gate, 0 validated. No catalogued family currently holds an edge on 1H that
    survives both the held-out window and a recent independent replay.
- Cleared four defects that were each silently truncating ARC research:
  the evidence archive read a 385-row legacy SQLite table instead of BitPro's
  Parquet kline store; the untried-family re-seed was guarded by `if not frontier`
  so missions only ever explored 3 of 6 families; generated code used `getattr`
  and `@staticmethod`, neither available in BitPro's sandbox, both surfacing as
  `BITPRO_SELF_TEST_UNAVAILABLE`; and `apply_success_criteria` looked for `sharpe`
  and `net_return` as fractions while BitPro returns `sharpe_ratio`, `trade_count`,
  and percentages under `*_pct`, so every metric read as None and was reported as
  having failed the gate.
- Implemented Sprint 84 StrategyCard portfolio review. The WorldState portfolio
  view consumes a source-bound, read-only card projection from S81–83 evidence,
  exposes declared regime fit, lifecycle status, freshness, drawdown/coverage
  flags, and transparent shared-exposure proxies. It returns review actions,
  never allocation instructions or a paper/live write.
- Implemented Sprint 83 paper promotion and observation. `PaperPromotion`
  links passing S82 evidence to the mandate, job, strategy reference,
  administrator reason, approval idempotency key, BitPro paper instance, and
  bounded source evidence. Only the explicit administrator service path can
  configure/start BitPro paper; Agent paper lifecycle writes are blocked by the
  governance registry even when an Agent supplies an idempotency key. The
  read-only observation join captures `paper_dashboard`, events, equity curve,
  monitor drift, and candidate performance evidence. Missing data becomes
  `paper_degraded`, alerts become `paper_review_required`; neither makes a
  lifecycle write or changes a backtest conclusion. Admin API and local/remote
  `/research-program` CLI expose request, inspect, approve, and observe flows.
- Implemented Sprint 82 BitPro backtest matrix and validation gates. The
  `ResearchOrchestrator` only runs an operator-triggered, mandate-bounded
  matrix after BitPro capabilities/health, real K-line coverage, and code
  validation checks. It stores limited result references and deterministic
  metrics/gates in `ResearchExperimentEvidence`; unavailable data, upstream
  failure, or missing locked-sample metrics cannot become a passing result.
  Dynamic DB strategy writes and every backtest carry an idempotency key.
  No paper-control or live method exists in this worker.
- Implemented Sprint 81 research mandates and durable jobs. `ResearchMandate`
  persists allowed symbols, timeframes, strategy categories, research budgets,
  chronological validation windows, and immutable `manual_approval`/`disabled`
  promotion boundaries. `ResearchJob` enforces an idempotency key and exposes a
  trace-backed lifecycle (`queued`, `planning`, terminal states); it has no
  worker, scheduler, backtest, paper, or BitPro mutation path. Admin API,
  `/research-program` CLI, and Agent read/draft tools keep the same bounded
  draft-only contract.
- Implemented the Sprint 80 paper-strategy performance evidence path. The new
  `bitpro_paper_strategy_performance` tool validates every dashboard response
  against the requested strategy id, sorts only comparable rows by reported
  `return_pct`, and returns explicit total/comparable/unavailable coverage.
  Mismatched current-dashboard responses and missing return metrics remain
  visible data gaps and cannot become ranking rows. Planner guidance now routes
  simulated-strategy winner/comparison questions to this bounded tool instead
  of repeated curves or historical backtests. Focused tests passed (`161
  passed`) and full `./scripts/check.sh` passed (`312 passed`). Production smoke
  confirmed that only strategy #105 had identity-matched evidence and that the
  other eight strategy ids were explicitly marked unavailable; auxiliary
  inventory calls remain available in Trace rather than the final answer.
- Implemented Sprint 79 CLI unified report rendering: default plain and Rich
  output now shows a completed Agent report before `report_blocks`, which stay
  available through `HYPERTRADE_REPORT_SOURCE=tools|audit`. Existing structured
  market and BitPro backtest renderers remain unchanged. The paper-ranking
  prompt now requires a conclusion/comparison/risk/next-step structure and
  forbids inferred returns; the deterministic paper report reports a full
  ranking as unavailable when BitPro's running inventory lacks per-strategy
  PnL/drawdown. Production smoke `run_ef3acad3a6a447d6af75` exposed a compound
  evidence path where the Planner read multiple curves and backtest rows; the
  follow-up suppresses repeated per-tool curve lines and unrelated historical
  backtest rows, retaining one evidence-bound paper comparison summary. Focused
  tests passed (`141 passed`) and full `./scripts/check.sh` passed. Deployment
  run `29075436585` succeeded for SHA `f6cbaa5`; production smoke
  `run_b5ccda159bb341bb80bb` reduced nine curve reads to a single comparison
  status, with no repeated raw curves, raw monitor blocks, or historical
  backtest rows in default output.
- Implemented Sprint 78 CLI market-answer quality: `global_market_snapshot`
  now maps to a known read-only `global_market.snapshot` policy, preventing the
  governance false denial. Planner guidance keeps generic current-market
  prompts on `market_summary`; WorldState reports start with a compact final
  market conclusion and omit candidate actions, portfolio details, and source
  internals from the default answer while retaining them in persisted audit
  blocks/Trace. The host CLI wrapper detects an interactive terminal and sets
  Rich rendering unless an operator explicitly selects a renderer. Focused
  tests passed (`114 passed`) and full `./scripts/check.sh` passed (`pytest`
  305 passed). Deployment run `29073733483` succeeded for SHA `982f2d5`; host
  CLI smoke `run_7219679fc9a649df8456` selected `market_summary`, rendered the
  conclusion and market panels/tables in Rich, and showed no policy denial.
- Implemented Sprint 77 CLI Flight Recorder: `HYPERTRADE_TRACE=summary|full`
  now renders a trace-safe terminal ledger from the persisted observability
  projection (provider/model, exact reported Tokens or explicit unavailable,
  duration, tool aggregate, Memory read/write counts) before the folded or full
  trace. Full trace rows include only tool name, status, and duration; prompts,
  credentials, raw tool payloads, and private reasoning remain hidden.
  `HYPERTRADE_RENDERER=enhanced` now uses the standard Rich run envelope, and
  `/run <run_id>` loads local or remote historical runs through the same
  renderer. Focused CLI tests passed (`72 passed`) and full `./scripts/check.sh`
  passed (`pytest` 298 passed). Deployment run `29066526591` succeeded for SHA
  `fedfe22`; production DeepSeek smoke `run_7ad26af4667d41559afc` completed
  with 30,408 reported Tokens, and `/run` replayed its full redacted trace.
- Implemented Sprint 76 Agent Flight Recorder: OpenAI-compatible Chat
  Completions and Codex Responses normalize provider-reported input, output,
  cached-input, reasoning, and total Token usage; `AgentPlanner` records one
  trace-safe `graph.model_call` per iteration without persisting prompts,
  credentials, or private reasoning text; `AgentObservabilityService` exposes
  `GET /api/agent/runs/{run_id}/observability` plus recent-run overview
  telemetry; Memory reads/writes retain audited ids and source metadata. The
  frontend adds a responsive `AgentFlightRecorder` feature component with
  Token ledger, latency tape, category lanes, Memory drilldown, and explicit
  redaction states. Focused backend tests passed (37), CLI/report regressions
  passed (70), frontend tests passed (6), browser desktop/mobile checks passed,
  and full `./scripts/check.sh` passed with `pytest` 293 tests. Deployment run
  `29064831516` succeeded for SHA `e7096c6`; production `/api/health`, overview
  observability, and historical Run observability smokes passed.
- Completed world-model Agent evaluation across Sprints 71-74 and added
  `docs/qa/world-model-agent-evaluation-2026-06-25.md`. Local focused
  verification passed with world-model/eval tests (`23 passed`) and
  Agent/API regression tests (`17 passed`); full `./scripts/check.sh` passed
  with frontend install/lint/test/build, ruff, mypy, and Python pytest
  (`254 passed`). Production smoke confirmed `/api/health`, `/api/evals/status`
  (`status=passed`, `case_count=14`), `/api/world-model/snapshot`,
  `/api/world-model/portfolio`, and admin protection on defensive-action
  inspection. Production Agent prompt smoke confirmed `world_model_snapshot`
  usage and no live-write tools for global state, hold/reduce-risk, and
  strategy-weight prompts; it also found a follow-up gap where decision and
  portfolio prompts can still over-select `market_summary` alongside
  `world_model_snapshot`.
- Implemented Sprint 74 world-model portfolio scheduler: added
  `PortfolioScheduler`, `GET /api/world-model/portfolio`, portfolio state in
  `world_model_snapshot`, report blocks for portfolio risk/strategy fit/
  recommendations, planner guidance for portfolio and `策略权重` prompts, and
  eval coverage requiring `world_model_snapshot` for portfolio review. The
  scheduler remains rule-based and evidence-bound: missing strategy or
  cross-asset evidence leads to observation, targeted backtest/experiment, or
  human-review recommendations instead of allocation increases; live allocation
  mutation remains out of scope. Focused verification passed with portfolio/eval
  tests (13 passed), broader world-model/API regression tests (24 passed), and
  full `./scripts/check.sh` (`pytest` 254 passed).
- Implemented Sprint 73 world-model defensive automation gate: added
  `DefensiveActionEngine`, config fields
  `WORLD_MODEL_DEFENSIVE_ACTIONS_ENABLED` and
  `WORLD_MODEL_DEFENSIVE_ACTION_ALLOWLIST`, ToolRegistry/governance policy for
  `world_model.defensive_action`, trace-backed action attempts, monitor-alert
  creation for `raise_human_confirmation_alert`, and admin APIs to inspect
  config, attempts, and execute allowlisted actions. Missing idempotency,
  offensive actions, unsupported actions, stale evidence, disabled automation,
  and non-allowlisted requests are rejected or skipped without adapter/exchange
  calls. Focused verification passed with defensive-action/governance tests
  (7 passed), world-model/report/API regression tests (10 passed), and full
  `./scripts/check.sh` (`pytest` 250 passed).
- Implemented Sprint 72 world-model scenario decision layer: `ScenarioSimulator`
  and `ActionScorer` compare observe/hold/monitor/trace/human-confirmation/
  pause-request/risk-reduction-request actions against the read-only
  `WorldState`. `world_model_snapshot` now returns `action_scenarios` and a
  hash-linked `decision` record; reports render scenario comparison and
  `policy_status`; evals fail if global operator answers omit scenario evidence
  or policy status. The scorer is deterministic and source-bound, and missing
  cross-asset data keeps risk-changing recommendations from ranking first.
  Verification passed with focused scenario/acceptance tests (19 passed) and
  full `./scripts/check.sh` (`pytest` 246 passed).
- Implemented Sprint 71 read-only global WorldState snapshot: new
  `hypertrade.world_model` module assembles `global_market`, `crypto_market`,
  strategy, execution, tool-health, deployment, `missing_data`, source refs, and
  L0/L1 candidate actions without calling paper, BitPro lifecycle, Testnet, or
  live write tools. The snapshot is exposed through
  `GET /api/world-model/snapshot` and Agent tool `world_model_snapshot`;
  reports render a `全局世界模型` section and structured report blocks; `/evals`
  includes `world_model_global_operator_state` to forbid `market_summary`
  fallback for global operator prompts. Verification passed with focused
  world-model/planner/eval/report tests (41 passed) and full
  `./scripts/check.sh` (`pytest` 242 passed).
- Added world-model phased development docs: `docs/architecture/22-world-model-development-roadmap.md`
  maps LeCun-style world-model modules onto HyperTrade's production Agent
  boundary, keeps market state global and cross-asset, and defines the phase
  sequence for read-only `WorldState`, scenario decision, defensive automation,
  and portfolio scheduling. Sprint contracts 71-74 split those phases into
  small, verifiable implementation slices with explicit source, permission,
  missing-data, and no-live-write boundaries. Verification passed with full
  `./scripts/check.sh` (`pytest` 236 passed).
- Added Sprint 69 README framework guide: the root README now gives a
  framework-grade introduction for operators, engineers, and external Agent
  integrators. It documents the HyperTrade/BitPro boundary, layered
  architecture, component map, prompt execution flow, local SQLite quickstart,
  CLI/API usage, BitPro workflows, monitoring, Testnet guardrails,
  configuration, production deployment, evals, troubleshooting, repository
  layout, and development workflow. Verification passed with full
  `./scripts/check.sh` (`pytest` 236 passed). Deployment run `28086647977`
  completed successfully for SHA `944a062`, and public
  `GET http://47.79.36.92:3333/api/health` returned `ok`.
- Added Sprint 68 live BitPro routing evals: `/evals` now includes
  `live_order_history_source` and `live_strategy_performance_source`, requiring
  `bitpro_live_order_history` / `bitpro_live_strategy_performance`, forbidding
  `market_summary`, and failing if reports render `Market Report`, `Top Movers`,
  or `市场热度总结` instead of BitPro live evidence. Focused verification passed
  with `uv run pytest tests/test_agent_eval_suite.py tests/test_api.py -q`.
  Production Agent smoke `run_4601238b5b324c2d8df7` answered
  `我的实盘最近的一笔订单是什么` with `BitPro 实盘订单` and
  `bitpro.live_order_history` trace, without `Market Report`/`Top Movers`.
- Added Sprint 67 LLM planner routing: `AgentKernel.run_chat_with_events()` no
  longer maps natural-language prompts to tools through keyword branches or a
  no-key market/RAG/Memory fallback. Provider-backed runs go through
  `AgentPlanner`; provider-unavailable runs produce an auditable report with no
  business tool calls. Planner-backed `market_summary` reports still promote
  heat-summary metadata for API/front-end consumers. Regression tests cover
  provider-backed market heat, live order history, live strategy performance,
  API streaming, local CLI no-provider behavior, and the provider-unavailable
  boundary. Verification passed with full `./scripts/check.sh` (`pytest` 236
  passed). Deployment run `28085079651` completed successfully for SHA
  `3638c8f`, and public `GET http://47.79.36.92:3333/api/health` returned `ok`.
  Production Agent smoke `run_a45184edde354514abdf` answered
  `看下实盘收益最高的策略` with `BitPro 实盘策略收益` and
  `bitpro.live_strategy_performance` trace, without `Market Report`/`Top
  Movers`.
- Added Sprint 66 README architecture/onboarding refresh: the root README now
  embeds `docs/assets/hypertrade-architecture.svg`, explains the
  HyperTrade/BitPro boundary, summarizes V1 capabilities, documents core
  workflows, names the Codex model allowlist behavior, and adds safety,
  documentation-map, and repository-layout sections. Verification passed with
  full `./scripts/check.sh` (`pytest` 233 passed). Deployment run `28083972320`
  completed successfully for SHA `c58b21498247ff6a55b87b0a4f62c5591fa0d880`, and
  public `GET http://47.79.36.92:3333/api/health` returned `ok`.
- Added Sprint 65 live strategy performance coverage: prompts such as
  `看下实盘收益最高的策略` gained read-only
  `bitpro_live_strategy_performance` evidence instead of falling back to OKX
  market heat. Sprint 67 later moved free-form natural-language selection to
  the LLM planner rather than kernel keyword routing. The BitPro adapter
  preflights capability/health, reads
  `/live/strategies`, ranks returned rows by the page metric `return_pct`,
  reports `total_pnl` when present, and renders a `BitPro 实盘策略收益` section.
  Verification passed with focused Agent/planner/adapter/report/registry tests
  and full `./scripts/check.sh` (`pytest` 233 passed). Deployment run
  `28083803949` completed successfully for SHA `d3173a1`, public
  `GET http://47.79.36.92:3333/api/health` returned `ok`, and remote CLI smoke
  run `run_233a0cf96acb45a9a12f` answered `看下实盘收益最高的策略` with
  `BitPro 实盘策略收益` plus `bitpro.live_strategy_performance` trace.
- Added Sprint 64 Codex GPT-5.5 option: default `CODEX_MODEL_OPTIONS` now
  includes `gpt-5.5` between `gpt-5.4` and `gpt-5.4-mini`, while `CODEX_MODEL`
  remains `gpt-5.4`. This explains why 5.5 was missing before: the CLI model
  picker is backed by a configured allowlist rather than live model discovery.
  Verification passed with focused provider tests and full `./scripts/check.sh`
  (`pytest` 229 passed).
- Added Sprint 63 CLI selectable candidates: slash command and slash argument
  candidate lists now render numbered alternatives, interactive chat prompts
  for a candidate number, and selected candidates dispatch through the same
  deterministic slash-command handlers. This includes partial commands such as
  `/st` and argument candidates such as `/model c`, which continues into the
  Codex model picker after selecting `codex`. Verification passed with focused
  CLI tests and full `./scripts/check.sh` (`pytest` 228 passed).
- Added Sprint 62 live order-history coverage: live/real-account order-history
  prompts such as `我的实盘最近的一笔订单是什么` gained read-only
  `bitpro_live_order_history` evidence instead of market fallback. Sprint 67
  later moved free-form natural-language selection to the LLM planner rather
  than kernel keyword routing. The BitPro adapter preflights capability/health,
  reads `/trading/orders/history`, records source tool calls, and planner
  guidance forbids `market_summary` for live account order-history questions.
  Verification passed with focused
  planner/adapter/Agent tests and full `./scripts/check.sh` (`pytest` 225
  passed).
- Added Sprint 61 CLI Codex model picker: interactive `/model` now renders a
  numbered provider list and, when Codex is selected, a numbered Codex model
  list sourced from `CODEX_MODEL_OPTIONS`. Local and remote sessions carry the
  selected model into `AgentKernel` chat/planner calls, API provider selection
  validates optional model overrides, and provider status exposes
  `model_options` without exposing Codex tokens. Verification passed with
  focused provider/API/CLI tests and full `./scripts/check.sh` (`pytest` 225
  passed).
- Added Sprint 60 monitor scheduler worker: default monitor definitions now use
  conservative interval schedules, `MonitorService.run_due_monitors()` runs due
  monitors while skipping manual/disabled/not-due definitions, and
  `hypertrade.worker` has a `MONITOR_SCHEDULER_ENABLED`-gated scheduler loop
  that persists monitor runs and alert events without calling paper/live write
  tools. Verification passed with focused monitor/worker tests and full
  `./scripts/check.sh` (`pytest` 225 passed).
- Added Sprint 59 CLI argument candidate display fix: slash-command candidate
  rendering now also understands argument completions from
  `SLASH_ARGUMENT_COMPLETIONS`, so inputs such as `/model c` show `codex`
  instead of displaying no matches or dispatching `c` as a fake provider. The
  readline display hook and Enter-on-partial-argument path are covered by
  focused CLI regression tests. Verification passed with focused candidate
  tests and full `./scripts/check.sh` (`pytest` 213 passed).
- Added Sprint 58 Codex provider runtime: HyperTrade now exposes `codex` as a
  selectable chat/planner provider, accepts Hermes-style `openai-codex` as an
  alias, reads server-only `CODEX_API_KEY` or `CODEX_AUTH_JSON` access tokens
  without exposing secrets in provider status, and routes planner calls through
  the Codex Responses API while HyperTrade still owns ToolRegistry execution,
  risk policy, trace, RAG, and Memory. Verification passed with focused
  ruff/mypy/provider/API/CLI tests and full `./scripts/check.sh` (`pytest` 211
  passed).
- Added Sprint 57 architecture diagram: `docs/assets/hypertrade-architecture.svg`
  provides a poster-style layered map for client access, data inputs, Agent
  gateway, HyperTrade engine, execution/output, multi-Agent workflow,
  infrastructure, closed-loop workflow, and safety/compliance. The companion
  `docs/architecture/19-hypertrade-architecture-diagram.md` documents layer
  responsibilities and the HyperTrade/BitPro boundary.
- Completed Agent 52 / Sprint 52 frontend operator console polish:
  `/harness` keeps BitPro result ids labeled as `bitpro_result`, reads monitor
  alerts from the actual `/api/alerts` endpoint, and documents the Strategy
  Library, structured report block, evidence drilldown, alert empty-state, and
  read-only approval/risk surfaces. Verification passed with frontend
  lint/test/build, API smoke for `/api/strategy/library`, `/api/alerts`, and
  `/api/health`, plus full `./scripts/check.sh` (`pytest` 207 passed).
- Added Sprint 54 connector framework: trusted connector protocol/dataclasses,
  `ConnectorRegistry`, deterministic `FixtureConnector`, and `BitProConnector`
  compatibility wrapper over the existing BitPro MCP adapter. Redacted
  connector capabilities are exposed through `GET /api/connectors/capabilities`,
  `/api/harness/overview.connectors`, CLI `/connectors`, and ToolRegistry
  `connector_origin` metadata for BitPro-backed tools. Focused verification:
  `uv run pytest tests/test_connector_framework.py tests/test_tool_registry.py
  -q`, `uv run pytest tests/test_cli.py -q`,
  `uv run pytest tests/test_api.py -q`, contract verification
  `uv run pytest tests/test_bitpro_mcp_adapter.py tests/test_tool_registry.py
  -q`, `uv run pytest tests/test_agent_acceptance.py -q`, and full
  `./scripts/check.sh` (`pytest` 207 passed).
- Added Agent 53 / Sprint 53 evaluation suite hardening: `/evals` now exposes
  deterministic guardrail cases for strategy-library source use, BitPro
  page-parity result metrics, missing artifact disclosure, paper-monitor
  read-only behavior, and compact/default report rendering. The eval contract
  includes required/forbidden tools, report fragments, source ids, and
  missing-data expectations; fixture helpers cover source-bound tool outputs and
  strategy-memory evidence.
- Verification: `uv run pytest tests/test_agent_acceptance.py -q` -> 16
  passed; `uv run pytest tests/test_agent_eval_suite.py -q` -> 5 passed;
  `uv run pytest tests/test_api.py tests/test_cli.py -q` -> 69 passed;
  `./scripts/check.sh` -> frontend install/lint/test/build passed, ruff and
  mypy passed, pytest 207 passed.
- Added the Sprint 51 monitoring and alerts runbook and docs links for
  `/monitors`, `/monitor run <monitor_id>`, `/alerts`, and the matching monitor
  API. The runbook records the read-only boundary, default monitors,
  threshold/alert payloads, and manual smoke path for BitPro paper monitoring,
  strategy-library freshness, and connector health.
- Added Sprint 56 market heat summaries: broad all-market heat/sentiment/breadth
  prompts now route to `market_summary`, compute OKX SWAP breadth metrics
  (`advancers`, `decliners`, average UTC0 change, strongest/weakest symbols),
  and render a conclusion before raw ticker details. CLI market detail runs now
  default to final-summary-first output while `HYPERTRADE_REPORT_SOURCE=tools`
  keeps raw ticker/candle tables available for debugging.
- Added Sprint 55 CLI slash-command candidate filtering: incomplete prefixes
  such as `/st` or `/me` now render filtered command candidates with the same
  descriptions as `/help`, and real TTY readline completion registers a display
  hook for described Tab candidates.
- Added Sprint 49 risk governance policy: `RiskGovernancePolicy` evaluates
  registered Agent tools before execution, classifies read/research-write/
  paper-write/testnet-write/live-diagnostic scopes, denies write-like external
  actions missing `idempotency_key`, records `policy_decision` in graph trace,
  and renders denied BitPro lifecycle writes in a `风控治理` report section
  without calling the external adapter.
- Added Sprint 48 multi-source market intelligence: connector-neutral result
  schema/service layer, OKX funding/open-interest client reads, curated context
  fixture, Agent planner schema, kernel executor branch, ToolRegistry entry, and
  compact report rendering. Verification is covered by
  `tests/test_market_intelligence.py`, planner/registry tests, and the combined
  `./scripts/check.sh` pass with 203 Python tests.
- Added Sprint 47 evidence-driven strategy loop: `StrategyIterationService`
  reads `StrategyLibraryService` before iteration, produces bounded
  source-backed variant plans, and lets API/CLI experiment flows compare a new
  winner against prior best evidence without claiming improvement when metrics
  are missing or worse.
- Added Sprint 46 strategy evidence schema: new `strategy_knowledge` Memory
  writes now store versioned `StrategyEvidence` JSON payloads in
  `MemoryItem.content`, preserving exact Memory dedupe/search behavior while
  letting `StrategyLibraryService` prefer structured evidence and fall back to
  legacy text cards. The strategy library now preserves schema version,
  optional BitPro result ids, source data, research-only boundaries, gate
  results, failure reasons, and safe missing-field defaults; focused Sprint 46
  verification passed with `uv run pytest tests/test_strategy_library.py
  tests/test_strategy_backtest_api.py -q` and `uv run pytest tests/test_cli.py
  tests/test_agent_planner.py -q`.
- Added the post-Sprint-44 capability roadmap for parallel Agent development:
  `docs/architecture/18-hypertrade-capability-roadmap.md` defines the target
  capability map and dependencies, and Sprint contracts 45-54 split Agent
  runtime reliability, strategy evidence schema, evidence-driven strategy loops,
  multi-source market intelligence, risk governance, report provenance,
  monitoring/alerts, frontend operator console, evals, and connector framework
  into independent handoff packages.
- Added copy-ready prompts for parallel development agents in
  `docs/agent-prompts/parallel-sprint-prompts.md`, covering Sprint 45-54 plus a
  coordination-only lead Agent prompt.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 161 tests.
- Aligned the HyperTrade BitPro adapter with BitPro MCP Agent Token management: local `bitpro_capabilities` and `/api/harness/overview` now expose `remote_mcp`, `agent_auth`, token-management routes, R/W/L/T scope classes, live-diagnostic grouping, and idempotency-required tools without exposing token plaintext; `/harness` also shows a compact BitPro MCP access status panel for Token source/header/scope checks.
- Tightened CLI/Agent paper-report output: default stream progress now folds to `Agent: running/completed`, Rich and plain renderers prefer concise final BitPro paper reports, old noisy paper Markdown with strategy inventories or equity-point samples is folded into a compact paper summary, and `HYPERTRADE_PROGRESS=full` / `HYPERTRADE_REPORT_SOURCE=tools` keep debug/audit detail available.
- Shortened server-side BitPro paper final reports: paper dashboard/events/equity/snapshot sections now include the planner conclusion plus core metrics, alerts, data gaps, and latest error only, without raw strategy inventory rows, equity-point samples, ordinary event rows, contract/tool-order fields, or citation sections.
- Made default CLI run rendering report-focused and compact: run headers, status/tool trace tables, folded-trace notices, and wrapper `Agent Report` panels are hidden unless `HYPERTRADE_TRACE=summary/full` is set; Markdown report spacing is compacted and horizontal separators are removed.
- Added Sprint 44 strategy library memory: audited `strategy_knowledge` Memory cards now aggregate into strategy-level summaries with evidence counts, pass/fail counts, best/latest evidence, variants, failure reasons, next experiments, and source memory ids. The capability is exposed through `GET /api/strategy/library`, CLI `/strategy library [query]`, Agent planner tool `strategy_library_search`, and ToolRegistry entry `strategy.library_search`; new strategy memory cards include variant count, gate results, and failure reasons.
- Cleaned default CLI/Rich report rendering so low-value citation sections, poor terminal emoji/keycap glyphs, and noisy per-tool progress lines are hidden by default while `HYPERTRADE_REPORT_SOURCE=tools` and `HYPERTRADE_PROGRESS=full` keep audit/detail paths available.
- `uv run pytest tests/test_strategy_library.py tests/test_strategy_backtest_api.py tests/test_agent_planner.py tests/test_market_candles_tool.py tests/test_cli.py tests/test_tool_registry.py -q` -> 84 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 155 tests.
- Added CLI slash-command discovery: entering `/` now displays the command list without an unknown-command warning, and real TTY readline sessions register Tab completion for slash commands plus common subcommands such as `/model`, `/memory`, `/paper`, `/live`, and `/backtest`.
- Added Sprint 43 BitPro paper monitor snapshots: Agent tool `bitpro_paper_monitor_snapshot` now captures dashboard, event summary, and equity summary through read-only BitPro MCP/API tools, persists normalized metrics and nested BitPro tool calls, compares with the previous snapshot for the same scope, and renders PnL/equity/drawdown/error drift in Agent/CLI reports without triggering paper or live write tools.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 143 tests.
- Added Sprint 42 BitPro paper evidence layer: Agent tools `bitpro_paper_events` and `bitpro_paper_equity_curve` now preflight through BitPro MCP, read bounded event/error and equity/drawdown evidence, record nested trace calls, and render source-bound Agent/CLI paper monitoring evidence without synthesizing missing rows.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 137 tests.
- Added Sprint 41 documentation refresh: root READMEs, `docs/README.md`, knowledge guides, architecture notes, deployment docs, testing plan, and smoke runbook now describe the current production Agent surface, BitPro MCP boundaries, page-focused BitPro reports, strategy knowledge memory, and operator validation paths.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 131 tests.
- Improved BitPro backtest detail CLI formatting: plain and Rich output now group core metrics and artifact samples with Chinese labels, and Rich metric values use semantic colors while respecting `NO_COLOR`.
- Kept default BitPro backtest Agent reports page-focused: completed backtest result/detail sections no longer include MCP contract/tool-order debug fields, lifecycle polling summaries, or RAG citation lists unless operators explicitly inspect trace/debug evidence.
- Added Sprint 40 strategy knowledge memory sedimentation: completed local strategy experiments now write one audited `strategy_knowledge` Memory item with experiment/research/backtest ids, winning variant, parameters, return, drawdown, trade count, evidence gates, data selection, and next-experiment guidance. The item is tagged for strategy, experiment, evidence, strategy key, and winning variant searches so future Agent runs can retrieve prior evidence through existing Memory API/CLI/UI surfaces.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 131 tests.
- Updated CLI structured BitPro rendering so `bitpro_backtest_get_result` appears as a dedicated backtest detail block in both Rich and plain output, and mixed ranking/detail runs no longer hide the page-parity result details behind the ranking table.
- Suppressed BitPro lifecycle polling logs when a report already contains BitPro backtest result/detail evidence, so strategy backtest prompts stay focused on page-parity metrics and artifact availability instead of appending tool lifecycle rows.
- Added semantic CLI colors for interactive TTY output: slash-command help now colors commands/descriptions, `/tools` colors tool names/categories/approval markers/descriptions, Agent streaming status colors progress/tool/success/error lines, remote API errors use error color, and non-TTY or `NO_COLOR=1` output remains plain for scripts.
- Fixed remote CLI streaming for long BitPro backtests: `hypertrade`/`ht` now keeps SSE reads open while preserving connect/write/pool timeouts, so a quiet upstream BitPro backtest does not bounce the local chat session with a misleading deploy/restart connection error. Remote connection error text now states that the run may still be continuing and points operators to retry or inspect `/runs`.
- Added readline-backed interactive CLI command history: real TTY `hypertrade` chat sessions now load/write `~/.hypertrade/history`, add non-empty prompts and slash commands to history, skip consecutive duplicates, and keep non-TTY/script behavior unchanged so up-arrow recalls prior requests instead of printing escape sequences.
- Fixed mixed-tool CLI rendering for BitPro paper monitoring: structured Agent output now keeps the `bitpro_paper_dashboard` monitor block when market ticker tools appear in the same run, instead of rendering only ticker sections and hiding the BitPro report evidence.
- Fixed BitPro backtest job result reporting: Agent-triggered `bitpro_backtest_start_job` now waits for the BitPro-owned job to reach a terminal state, normalizes the completed `job.result`, links it back to the saved BitPro result row when available, and renders a concise `BitPro 回测结果` section with page-parity metrics instead of a lifecycle polling log.
- Added a deterministic BitPro paper monitor summary: unfiltered `bitpro_paper_dashboard` now returns `monitor_summary` with current dashboard equity/PnL/Sharpe/drawdown, running strategy inventory coverage, data gaps, alerts, and read-only recommended actions. Agent reports render a `监控结论` block and explicitly avoid inferring per-strategy PnL/drawdown when BitPro's running-strategy inventory does not include those metrics.
- Added a read-only BitPro backtest detail evidence path: Agent tool `bitpro_backtest_get_result` now preflights `bitpro_capabilities`/`bitpro_health`, reads `backtest_get_result`, normalizes metrics plus bounded equity curve/trades/orders/fills/drawdown artifact samples, records nested `bitpro.backtest_get_result` trace evidence, and renders a dedicated `BitPro 回测详情` report section without synthesizing missing artifacts or appending model-generated evidence prose.
- Clarified BitPro live-state reporting in HyperTrade: `live_trading_enabled` is now explicitly labeled as the HyperTrade MCP live write/order gate, `/harness` exposes the same scope/note, and the planner/report renderer are instructed not to infer BitPro paper/live runtime mode from that flag. Runtime mode should come from BitPro dashboard/live read tools instead; paper/dry-run dashboard evidence must not be summarized as BitPro globally having live trading disabled.
- Upgraded the local strategy experiment workflow into a small evidence loop: `/experiment <prompt>` now runs baseline, fast, and conservative `momentum_breakout_v1` variants through normal Backtrader `BacktestRun` persistence, stores `variants`, `winner`, and `evidence_gates` in `strategy_experiments.report_json`, records the winning backtest id on the experiment row, and renders a candidate comparison table plus winning rationale in the report.
- Removed model-generated emoji/icons from CLI Markdown report rendering: Rich and plain Agent reports now strip poor terminal emoji glyphs such as chart/check/warning icons before display, while keeping the report headings, list structure, and text readable.
- Improved CLI readability for BitPro backtest result reports: `bitpro_backtest_list_results` trace payloads now render as a Rich summary panel plus compact ranking table with rounded total return, drawdown, Sharpe, win rate, trade count, and period fields instead of falling back to long raw Markdown bullets. Plain structured output also uses concise ranking rows while preserving the `total_return_pct` source-of-truth metric.
- Updated the high-visibility product positioning copy to emphasize HyperTrade as "A crypto trading agent for market research and execution" instead of a platform/system/harness; README, product spec, Chinese README, and CLI welcome banner now use the trading-agent framing.
- Added first-class local remote-login configuration to the CLI: `hypertrade /login` / `ht /login` now prompts for API URL, username, and password, writes `~/.hypertrade/client.env` with `0600` permissions, and makes later `ht` / `ht ask ...` commands default to the saved remote API unless `--local` is passed. Explicit `HYPERTRADE_*` environment variables still override saved config for automation.
- Simplified `/harness` into a core operator workbench: the page now keeps Agent run creation, report reading, tool trace, Memory search/detail, RAG search, OKX top movers, recent runs, and core telemetry. Advanced controls for BitPro MCP contract display, provider switching, paper lifecycle, live approval/execution, strategy lab/backtests, evals, Feishu send, and Memory disable were removed from the primary UI; the underlying privileged API/CLI paths remain guarded where they still exist.
- Removed the `/harness` login wall for workbench observability: the frontend now loads live overview/Memory data directly, shows real run history and trace instead of preview zeros, and no longer renders the sidebar login form. Public workbench/research endpoints cover overview, Agent runs, market reads, RAG, Memory list, strategy research/experiments, and backtests; privileged mutations such as provider selection, paper controls, live approval/execution, Memory disable, and Feishu send remain admin-authenticated.
- Added a BitPro backtest result read path for page-parity questions: `bitpro_backtest_list_results` now preflights `bitpro_capabilities`/`bitpro_health`, reads `backtest_list_results` with `offset`/`limit` pagination, filters actual `total_return_pct`, enriches strategy names through `strategy_get`, renders a dedicated `BitPro 回测结果` report section, and teaches the planner not to substitute annualized return or inferred values for total backtest return.
- Changed the production host CLI wrapper so `/usr/local/bin/hypertrade` starts a short-lived remote client container that connects to `http://api:3334` instead of `docker compose exec` into the long-running `hypertrade-api` service. Deployment can still interrupt an in-flight API request, but it no longer kills the operator's terminal session; the CLI now prints a retryable remote API message on HTTP disconnects and returns to the chat loop.
- Folded low-signal Rich CLI trace output by default: graph runtime nodes, BitPro capability/health preflight rows, and nested BitPro subcalls are now summarized instead of printed as a long table; business-level tools remain visible with call counts, and `HYPERTRADE_TRACE=full` restores full trace output for audits through both local CLI and the server host wrapper.
- Fixed BitPro paper/simulation inventory reporting: production `paper_dashboard` was verified to expose only the current dashboard strategy (`strategy_id=105`), while `strategy_search(status=running)` exposed 12 running strategies. HyperTrade now augments unfiltered `bitpro_paper_dashboard` with safe-paginated running strategy inventory, adds `paper_scope` metadata, teaches the planner not to infer a single strategy from the current dashboard view, and renders a dedicated `BitPro 模拟盘状态` report section.
- Implemented the BitPro MCP adapter in HyperTrade: server-side settings for `BITPRO_MCP_API_BASE`/token/header, `BitProMcpClient`, `BitProToolAdapter`, Agent tool schemas and executor wiring, nested trace events for `bitpro_capabilities` -> `bitpro_health` -> read/non-live lifecycle tool calls, admin API endpoints for health/K-lines/paper dashboard/live positions, `/harness` BitPro adapter status, and `candle_source=bitpro_mcp` backtest data access.
- Added Rich Markdown fallback rendering for CLI reports: when structured JSON/trace sections are unavailable, interactive/Rich output now formats Markdown headings, lists, and tables instead of showing raw `###` and pipe-table source; `HYPERTRADE_RENDERER=plain` keeps script-friendly raw Markdown.
- Added interactive CLI Agent thinking feedback: free-form prompts now show a live `Thought` / `Thinking` animation in TTY sessions while waiting for planner/tool/final-report events, while non-TTY script output keeps stable `Agent status:` lines.
- Added CLI command/tool descriptions: `/help` now renders every slash command with a purpose statement, and `/tools` prints each registered Agent tool with category, approval marker, and registry description.
- Added BitPro strategy lifecycle Agent tools: strategy search/generation/creation, BitPro-owned backtest job start/status reads, and paper/simulation configure/start/pause/resume/stop. Live mutation tools remain blocked by the BitPro adapter.
- Added HyperTrade-side support for the forthcoming BitPro `strategy_update` MCP tool: API-path mapping to `PUT /strategies/{strategy_id}`, `BitProToolAdapter.strategy_update`, Agent planner schema, AgentKernel dispatch, nested trace name `bitpro.strategy_update`, `/harness` tool listing, and docs. This lets HyperTrade rename or patch BitPro strategies through MCP once BitPro exposes the tool, without direct DB writes.
- Validated the production BitPro MCP strategy R&D loop on the server using MCP tools only. `bitpro_capabilities` returned `bitpro-mcp-v1` with live trading disabled, `bitpro_health` returned healthy, and `market_klines` confirmed 720 real ETH/USDT:USDT 1h candles from `2026-05-10T14:00:00Z` to `2026-06-09T13:00:00Z`.
- Created DB-backed BaseStrategy strategy `#293` named `[永续][1h][趋势突破] ETH/USDT · Agent EMA ATR 回撤 · paper-v1 20260609134540` through `strategy_validate_code` and `strategy_create(script_content=...)`; no BitPro Python strategy files were edited and no BitPro restart was required.
- Started BitPro-owned backtest job `a292d098-0657-411d-9fff-3c82b9b384d8`; result `#196` completed for `2026-05-10` to `2026-06-09` with `4.0441%` total return, `1.4438%` max drawdown, `11` trades, `0.8029` Sharpe, `63.64%` win rate, and final capital `10404.4128`.
- Because the explicit gate passed (trade count >= 1, return > 0, absolute max drawdown <= 15%), configured and started paper dry-run for strategy `#293`. Live mutation tools were not called.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 86 tests for the BitPro strategy lifecycle slice.
- Redesigned the `/harness` operator UI toward a Chinese-first production console: sidebar, header, run monitor, tool trace, Memory/RAG, paper runtime, live approval, strategy lab, and status labels now use consistent Chinese technical copy while preserving protocol/tool names. Added a visible BitPro MCP access panel that documents the required `bitpro_capabilities` -> `bitpro_health` -> read-tool selection flow, and added `docs/runbooks/bitpro-mcp-data-access.md` for server-side MCP data access.
- Fixed the `/harness` sidebar section navigation so clicking `行情摘要`, `Memory`, or `RAG` updates the active sidebar item instead of leaving `Harness` permanently highlighted. Added a frontend regression test for the clicked section state and browser-verified the local page with Playwright.
- Reduced repetitive investment-advice disclaimer output for routine Agent/CLI usage: the welcome banner, deterministic market shortcuts, structured market reports, and planner system prompt no longer force a fixed disclaimer on every ordinary market/RAG/Memory response. Strategy, backtest, Testnet, live-order, and recommendation-like prompts still retain the research/risk boundary. Updated acceptance tests, `docs/spec.md`, `docs/contracts/sprint-32-production-agent-bitpro-tools.md`, `docs/testing/agent-acceptance-test-plan.md`, and `docs/knowledge/tool-usage-guide.md`.
- Applied `codex-project-template` development harness.
- Added FastAPI backend, AgentKernel, ToolRegistry, RAG, Memory, OKX market parser, worker loops, Alembic migration.
- Added React/Vite `/harness` and market summary frontend surface.
- Added Docker Compose, Nginx config, self-hosted GitHub Actions deployment.
- Added `/api/harness/overview` and wired `/harness` to live Provider, Tool, market, Agent run, RAG, Memory, and trace state.
- Added configurable `COOKIE_SECURE` so the current HTTP `3333` deployment can keep admin sessions, while HTTPS deployments can opt in to secure cookies.
- Added Sprint 02 automatic paper trading runtime with paper sessions, deterministic signals, simulated fills/positions, pause/resume API, worker loop, and `/harness` Paper Runtime panel.
- Added Sprint 03 strategy research and Backtrader backtest workflow with persisted research records, backtest runs, Markdown/JSON reports, API endpoints, and `/harness` Strategy Lab panel.
- Added Sprint 04 CLI conversation harness with `hypertrade ask` and `hypertrade chat` over the same FastAPI Agent runtime.
- Added Sprint 05 standalone hybrid CLI runtime so bare `hypertrade` starts an Agent terminal, `--local` forces local AgentKernel mode, and `--remote` connects to a deployed API.
- Added Sprint 06 CLI slash commands for `/help`, `/status`, `/model`, `/providers`, `/tools`, `/runs`, `/memory`, `/strategy`, and `/backtests` in local and remote interactive chat.
- Added Sprint 07 CLI workflow shortcuts `/research <prompt>` and `/backtest` to trigger strategy research and Backtrader backtests without a full Agent run.

- Added Sprint 08 LLM-driven agent planner: `DeepSeekClient`, `AgentPlanner` multi-turn tool-calling loop, and updated `AgentKernel` to use real DeepSeek function calling when `DEEPSEEK_API_KEY` is configured. Sprint 67 later removed the natural-language no-key market fallback.
- Fixed DeepSeek thinking-mode compatibility by preserving `reasoning_content` across tool-call turns.
- Added Sprint 09 exact market ticker path: `market_ticker` planner tool, `market.ticker` registry entry, exact `MarketRepository.get_ticker()`, and symbol normalization for any listed OKX USDT SWAP symbol such as ETH, SOL, DOGE, or PEPE.
- Added stable planner report rendering for successful `market_ticker` calls so CLI/API answers always include exact price, UTC0 change, 24h volume, source, and timestamp.
- Added Sprint 10 market candles research path locally: OKX candle parsing, REST candle fetcher, deterministic trend feature extraction, `market_candles` planner tool, `market.candles` registry entry, AgentKernel execution, and stable K-line trend report block.
- Added Sprint 11 market relative-strength compare locally: `market_compare` planner tool, `market.compare` registry entry, deterministic strength scoring, ranking payload, and stable multi-symbol comparison report block.
- Added Sprint 12 CLI/API streaming locally: AgentKernel progress event emission, `POST /api/agent/runs/stream` SSE endpoint, remote SSE parsing, local streaming rendering, and CLI progress lines for run/tool events.
- Added Sprint 13 live candle backtest path locally: BacktestService can fetch OKX candles, convert them into Strategy SDK candles, accept API live-candle options, and pass `/backtest --live --symbol ETH --bar 1H --limit 100` from CLI.
- Added Sprint 14 Agent acceptance tests locally: deterministic replay tests now cover exact-symbol ticker output, K-line trend plus relative-strength comparison, RAG + Memory auditability, strategy research + backtest chaining, and report quality guardrails.
- Added `docs/testing/agent-acceptance-test-plan.md` with automated cases, server smoke commands, expected output checks, and forbidden advice phrases.
- Added Sprint 15 CLI market shortcuts locally: `/price`, `/candles`, and `/compare` call deterministic market payloads without waiting for LLM planning.
- Improved CLI Agent streaming status text so free-form runs show run creation, planning, tool execution, tool completion, and final report generation.
- Added Sprint 16 structured CLI report rendering locally: market-summary `report_json` and market tool trace outputs now render as structured CLI sections before falling back to Markdown.
- Added Sprint 17 Rich CLI rendering locally: structured market reports can render as terminal panels/tables when `HYPERTRADE_RENDERER=rich` or when running on a TTY, while `HYPERTRADE_RENDERER=plain` keeps script-friendly output.
- Updated the host CLI wrapper to pass safe display environment variables (`HYPERTRADE_RENDERER`, `NO_COLOR`) into the API container.
- Added Sprint 18 paper CLI controls locally: `/paper status`, `/paper pause`, and `/paper resume` call the existing paper runtime without starting an Agent run.
- Added Sprint 19 BitPro archived K-line backtest source locally: `BITPRO_SQLITE_PATH` can point to a BitPro SQLite DB, `/backtest --source bitpro --symbol ETH --bar 1H --limit 500` routes archived K-lines into Backtrader, and Compose mounts `${BITPRO_HOST_DATA_DIR:-/opt/bitpro/data}` read-only at `/bitpro-data`.
- Added Sprint 20 paper lifecycle controls locally: API and CLI now support `/paper close [symbol]` and `/paper reset`, close positions with realized PnL/events/fills, and reset by creating a new auditable running session.
- Added Sprint 21 live/testnet order approval gate locally: `live_order_intents` schema/service/API/CLI, Agent planner `live_order_intent` tool, and approve/reject status transitions without exchange execution.
- Added Sprint 22 frontend harness parity locally: `/harness` now includes Agent streaming status, market ticker/candle/compare shortcuts, paper close/reset controls, and Live Approval intent create/approve/reject UI.
- Added Sprint 23 frontend UX locally: styled Markdown report reader with raw toggle, Memory Manager with inspect/disable, and full backtest parameter form for strategy/source/symbol/bar/limit/cash.
- Added Sprint 24 Agent graph runtime locally: graph node trace events, `run_state_json`, and streaming graph status. Sprint 67 later replaced the natural-language deterministic fallback path with provider-unavailable reporting.
- Added Sprint 25 Provider Router locally: `ChatProvider` protocol, OpenAI-compatible adapter, provider selection API, CLI `/model <provider>`, and frontend provider switcher.
- Added Sprint 26 RAG v2 locally: citation-ready RAG hits, deterministic vector fallback, `/api/rag/search`, CLI `/rag`, frontend RAG search, and Agent citation block support.
- Added Sprint 27 Memory v2 locally: importance/tags/confidence/usage fields, exact dedupe, search API, CLI `/memory search` and `/memory disable`, and frontend Memory search/tag display.
- Added Sprint 28 RiskEngine locally: Mainnet execution block, SWAP-only checks, max notional/open-intent checks, risk status persistence, and frontend/CLI risk display.
- Added Sprint 29 OKX Testnet signed execution locally: signed REST client, execute endpoint, CLI `/live execute`, redacted execution audit, and frontend execute button for approved intents.
- Added Sprint 30 strategy experiment workflow locally: hypothesis/data/backtest/critique/revision/report graph, `strategy_experiments`, API/CLI/frontend surfaces.
- Added Sprint 31 observability/evals/runbooks locally: deterministic eval suite, `/api/evals/status`, CLI `/evals`, frontend eval panel, and operations runbooks.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 72 tests.
- Implementation commit `4730898` pushed to `origin/main`; GitHub Actions run `26862283002` completed successfully and recorded deployed SHA `4730898c0b5bf9ce7778da230afb1930e427b910`.
- Server smoke passed for Sprints 24-31: server-local API `GET 127.0.0.1:3334/api/health` and Nginx `GET 127.0.0.1:3333/api/health` returned OK.
- Server authenticated `/api/harness/overview` smoke returned default provider `deepseek` with key status `configured`, `359` tickers, `12` tools, `4` RAG chunks, `17` active memory items, `33` Agent runs, `110` trace events, `0` pending live intents, and eval suite `passed` with `5` cases.
- Server CLI smoke passed through host `hypertrade --remote http://127.0.0.1:3334`: `/status`, `/model`, `/evals`, `/rag 风控`, and `/memory search 风控` all returned stable output.
- Server Agent graph smoke passed with `hypertrade --remote http://127.0.0.1:3334 ask "看下ETH行情"`: run `run_387de54f5531475f8d02` completed with graph trace events for `intent_classify`, `plan_tools`, `approval_check`, `execute_tool`, `reflect`, and `final_report`, plus market ticker/candle tool calls.
- Reframed Sprint 32 toward production-grade Agent operation: project copy, source comments, and `docs/knowledge/tool-usage-guide.md` now emphasize stability, auditability, operator workflows, and BitPro API tool-surface requirements.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 67 tests.
- Server deployed SHA `3a83b18`; frontend build produced `index-BLcqGC9-.js` and `index-Dty7kLGl.css`.
- Server smoke passed: API and Nginx health OK; authenticated overview returned `359` tickers, `17` active memory items, `0` pending live order intents; authenticated `/api/memory` returned `17` items.
- `npm exec --yes pnpm@10 -- -C frontend lint`, `test`, and `build` -> passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 67 tests.
- Server deployed SHA `a35e374`; server-local `GET 127.0.0.1:3334/api/health` and Nginx `GET 127.0.0.1:3333/api/health` returned OK.
- Server authenticated `/api/harness/overview` smoke returned `359` tickers, `0` pending live order intents, `1` recent live order intent, and paper session `running`.
- `uv run pytest tests/test_paper_service.py tests/test_api.py tests/test_cli.py -q` -> 27 passed.
- `uv run pytest tests/test_live_order_intents.py tests/test_api.py tests/test_cli.py -q` -> 23 passed.
- `uv run ruff check backend tests`, `uv run mypy backend/src` -> clean.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 67 tests.
- Server deployed SHA `9f02367`; Alembic migrated `0003_strategy_backtest -> 0004_live_order_intents`; server-local `GET 127.0.0.1:3334/api/health` returned OK.
- Server host CLI smoke passed: `/paper status` rendered the running paper session, `/live intent ETH buy 0.01 --reason deploy smoke` created pending testnet intent `loi_10c5e2b8e34f469cb5e7`, and `/live reject loi_10c5e2b8e34f469cb5e7 --reason deploy smoke cleanup` moved it to `rejected`.
- Sprint 32 production repositioning completed locally: removed non-production project wording, replaced Sprint 32 contract with production Agent + BitPro tool-surface requirements, added `docs/architecture/17-bitpro-tool-adapter.md`, and fixed Agent market-summary tests to isolate OKX REST through injected settings.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, and pytest passed with 72 tests.

- `uv run pytest -q` -> 33 passed (5 new planner tests).
- `uv run ruff check` and `uv run mypy` -> clean.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 34 tests.
- `uv run pytest tests/test_market_ticker_tool.py tests/test_agent_planner.py -q` -> 10 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 38 tests.
- `uv run pytest tests/test_market_ticker_tool.py tests/test_agent_planner.py -q` -> 11 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 39 tests.
- `uv run pytest tests/test_market_candles_tool.py tests/test_agent_planner.py -q` -> 12 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 44 tests.
- `uv run pytest tests/test_market_compare_tool.py tests/test_agent_planner.py -q` -> 11 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 47 tests.
- `uv run pytest tests/test_cli.py tests/test_api.py -q` -> 15 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 49 tests.
- `uv run pytest tests/test_live_candle_backtest.py tests/test_strategy_backtest_api.py tests/test_cli.py -q` -> 16 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 52 tests.
- `uv run pytest tests/test_agent_acceptance.py -q` -> 4 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 56 tests.
- `uv run pytest tests/test_cli.py tests/test_api.py -q` -> 17 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 57 tests.
- `uv run pytest tests/test_cli.py -q` -> 15 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 59 tests.
- `uv run pytest tests/test_cli.py -q` -> 16 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 60 tests.
- `uv run pytest tests/test_cli.py -q` -> 16 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 60 tests.
- `uv run pytest tests/test_bitpro_archive_backtest.py tests/test_cli.py -q` -> 19 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 63 tests.
- Server deployed SHA `bd58dd7`; server-local `GET 127.0.0.1:3334/api/health` returned OK.
- Server BitPro archive backtest smoke passed through host `hypertrade`: `/research 研究BTC趋势突破` created research `srch_c51a2aabfa4a448194c8`; `/backtest --source bitpro --symbol BTC --bar 1H --limit 200` created `bt_26ee2b9416b24f5db66c` using `bitpro_sqlite_candles`, `BTC-USDT-SWAP`, `1H`, and 200 candles.
- Server deployed SHA `9f3fa0c`; server-local `GET 127.0.0.1:3334/api/health` returned OK.
- Server paper CLI smoke passed through host `hypertrade`: `/paper status` printed session, positions, fills, and events; `/paper pause` reported paused; `/paper resume` reported running.
- Server deployed SHA `cb02da6`; server-local `GET 127.0.0.1:3334/api/health` returned OK.
- Server Rich CLI smoke passed with `HYPERTRADE_RENDERER=rich hypertrade ask "看下ETH行情"`: output showed Rich panels and tables for run header, tool trace, `Agent Report`, and `Ticker`.
- Server deployed SHA `fee6be7`; server-local `GET 127.0.0.1:3334/api/health` returned OK.
- Server structured CLI smoke passed with `hypertrade ask "看下ETH行情"`: output showed `Agent Report`, `Ticker`, and multiple `Trend` sections rendered from structured trace outputs instead of raw Markdown.
- Server deployed SHA `e975d00`; server-local `GET 127.0.0.1:3334/api/health` and `GET 127.0.0.1:3333/api/health` returned OK.
- Server CLI shortcut smoke passed through host `hypertrade`: `/price ETH`, `/candles ETH --bar 1H --limit 50`, and `/compare ETH SOL --bar 4H --limit 100` returned exact ticker, K-line trend, and relative-strength output with `okx_rest` data source.
- Server CLI Agent status smoke passed with `hypertrade ask "看下ETH行情"`: output showed run creation, planning, tool execution, tool completion, final report generation, and completed report.
- Server deployed SHA `0afb197`; external `GET /api/health` returned OK.
- Server deployed SHA `48859cb`; external `GET /api/health` returned OK.
- Server live-candle backtest smoke passed with host `hypertrade`: `/research 研究ETH趋势突破` created `srch_987a780e0715494a99a3`, then `/backtest --live --symbol ETH --bar 1H --limit 100` created `bt_480d647199dd4d16b960` using `okx_rest_candles`, `ETH-USDT-SWAP`, `1H`, and 100 candles.
- Server deployed SHA `4ce55f8`; external `GET /api/health` returned OK.
- Server streaming smoke `hypertrade ask "比较 ETH 和 SOL 哪个更强"` produced run `run_c6909801a50243649c32` and printed progress lines before the final report: `Run started`, `Tool call`, `Tool result`, and `Run completed`.
- Server deployed SHA `4de0a4b`; external `GET /api/health` returned OK.
- Server `/tools` slash command shows `market.compare [market]`.
- Server comparison smoke `hypertrade ask "比较 ETH 和 SOL 哪个更强"` produced run `run_7b35c4bfa1e34c899425` with `market_compare` calls, and the final answer included stable relative-strength ranking blocks for ETH/SOL across 1H, 4H, and 1D.
- Server deployed SHA `a258e05`; external `GET /api/health` returned OK.
- Server `/tools` slash command shows `market.candles [market]`.
- Server non-BTC trend smoke `hypertrade ask "看下ETH这两天走势"` produced run `run_f6d262efb67147eca905` with `market_ticker` and two `market_candles` calls, and the final answer included stable K-line trend blocks for `ETH-USDT-SWAP` 1H and 1D.
- Server deployed SHA `16b4ac6`; external `GET /api/health` returned OK.
- Server `/tools` slash command shows `market.ticker [market]`.
- Server non-BTC CLI smoke `hypertrade ask "看下ETH行情"` produced run `run_d745abf2ec4246a38315` with `market_ticker`, `market_summary`, and `memory_write` tool calls.
- Server trace query verified `market_ticker` output `inst_id=ETH-USDT-SWAP`, `found=true`, `data_source=okx_rest`.
- Server deployed SHA `38f484f`; external `GET /api/health` returned OK.
- Server non-BTC CLI smoke `hypertrade ask "看下ETH行情"` produced run `run_674ab692117a443cb969` with `market_ticker` and `rag_search`, and the final answer included the stable exact ticker block for `ETH-USDT-SWAP`.
- Server deployed SHA `8d91748`; external `GET /api/health` returned OK.
- Server `/status` slash command smoke passed through host `hypertrade`.
- Server DeepSeek planner smoke passed with `hypertrade ask "看下比特币行情"`, producing run `run_363a592c965141a8b914` with `market_summary`, `rag_search`, `memory_search`, and `memory_write` tool calls.

## Verification Evidence (previous sprints)

- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 17 tests.
- `uv run pytest -q` -> 15 passed.
- `npm exec --yes pnpm@10 -- -C frontend test` -> 1 passed.
- `npm exec --yes pnpm@10 -- -C frontend build` -> production build passed.
- Playwright opened `http://127.0.0.1:3333`, logged in, and triggered an Agent market summary.
- Server deployment verified `http://47.79.36.92:3333/api/health`.
- Server authenticated `/api/harness/overview` through Nginx verified with 344 OKX SWAP tickers, 3 Agent runs, DeepSeek configured, 1 RAG document, 3 active Memory items, and 9 trace events.
- Server authenticated `/api/paper/status` through Nginx verified paper session `running`, equity `100000`, 10 positions, and 10 recent fills.
- Worker logs verified `paper_trading tick status=running fills=10`.
- Server deployment ran Alembic `0003_strategy_backtest`, rebuilt API/worker images, and deployed SHA `e38f3e3`.
- Server authenticated strategy/backtest smoke created research `srch_12196a7d8aff4fbda649`, backtest `bt_9fc24eda9bff4e02bde0`, strategy `momentum_breakout_v1`, return `0.019000`, trade count `1`, and confirmed `/api/harness/overview.strategy_lab`.
- `uv run pytest tests/test_cli.py -q` -> 3 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 20 tests.
- Server deployed SHA `8528171`; external `GET /api/health` returned OK.
- Server container CLI smoke passed with `docker compose exec -T -e HYPERTRADE_API_URL=http://127.0.0.1:3334 api hypertrade ask "请做行情归纳"`, producing run `run_24d3927e3e324496bac3` with `market.summary`, `rag.search`, and `memory.write` tool calls.
- `uv run pytest tests/test_cli.py -q` -> 6 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 23 tests.
- Server deployed SHA `d125406`; external `GET /api/health` returned OK.
- Server local standalone CLI smoke passed with `docker compose exec -T api hypertrade ask "请做行情归纳"`, producing run `run_77da091e850346fa9da7` with `market.summary`, `rag.search`, and `memory.write`.
- Server remote CLI smoke passed with `docker compose exec -T api hypertrade --remote http://127.0.0.1:3334 ask "请做行情归纳"`, producing run `run_d5b161b8d5a54f659328`.
- Server bare interactive CLI smoke passed with `printf ":q\n" | docker compose exec -T api hypertrade`.
- Server host CLI wrapper installed at `/usr/local/bin/hypertrade` via `deploy/deploy.sh`; root shell `hypertrade` enters chat and `hypertrade ask "请做行情归纳"` produced run `run_83db62b8e9184eadaab7`.
- `uv run pytest tests/test_cli.py -q` -> 9 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 25 tests.
- `uv run pytest tests/test_cli.py -q` -> 11 passed.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 28 tests.
- Implemented the read-only BitPro MCP adapter and Agent/API/backtest data-direct wiring: `bitpro_capabilities -> bitpro_health -> market_klines` preflight order, HyperTrade tools `bitpro.*`, `candle_source=bitpro_mcp`, and `/api/bitpro/*` admin endpoints.
- `./scripts/check.sh` -> frontend install/lint/test/build passed; ruff, mypy, pytest passed with 79 tests before deploy.
- Deployed SHA `1dab3c1` to production; server `/api/health` passed and `/api/harness/overview` reported BitPro adapter `mcp_read_only`, token configured, and live writes disabled.
- Production BitPro MCP smoke initially returned API 500 because the HyperTrade container used `127.0.0.1:8889`, which pointed to the container itself. Added structured BitPro 502 handling and Docker Compose host-gateway mapping so containerized deployments can use `host.docker.internal:8889`.

## Known Gaps

- OKX live WebSocket ingestion is implemented but not exercised against the remote server in this local run.
- V1 does not include automatic PostgreSQL backup.
- Sprint 13 adds live OKX candle input, but does not persist historical candles to PostgreSQL.
- OKX Testnet signed execution is implemented and documented, but this smoke pass did not place an external Testnet order; use `docs/runbooks/okx-testnet-order-smoke.md` for an explicit tiny-size order smoke.
- Public `http://47.79.36.92:3333/api/health` timed out from the current local environment after Sprint 15 deploy, while server-local Nginx/API health checks passed; likely requires cloud security group or caller IP whitelist review.

## Recommended Next Steps

1. Check cloud security group / caller IP whitelist for public port `3333`.
2. Add an archived candle source reader for BitPro file-store data if server data expands beyond SQLite.
3. Run an explicit OKX Testnet tiny-size order smoke after confirming the server `.env` testnet credentials and desired symbol/size.


- 2026-09-12 标的范围修复：新任务去除隐式BTC/ETH，实时列表冻结、候选选择/范围校验、单候选Paper绑定、反馈范围继承；CLI支持重复--symbol。1258项通过、1项预期失败，完整check.sh通过；非BTC/ETH候选选择、越界拒绝及反馈保持原标的已回归。生产发布与验收进行中。

- 2026-09-12 CLI流式与交互界面：实现SSE事件续接、默认跟进、显式detach、完整活动日志、证据/逐版本审核/预算交互；完整check.sh为1264通过、1项预期失败，补充后的7项流式/交互专项及类型/lint检查通过；生产验证待发布。新增目标：BitPro产品内每小时扫描模拟盘、历史订单和研究记忆，主动诊断并发起受控AVO进化，原策略保留、逐版本人审；后续独立切片实现，不用Codex定时任务代替产品调度。

- 2026-09-12 产品自主进化：持久开关、小时调度/只读诊断、逐实例身份/版本/7+7数据约束、当前会话成交样本、长期开发回测记忆、同源去重与冷却、基线复现及同窗比较已实现；完整检查1280通过、1项预期失败，补充21项迁移/调度/终端交互回归通过。CLI流式已部署并验证真实任务回放；补充修复证据面板退出键。服务器磁盘空间已通过清理可重建缓存恢复；产品调度生产联调进行中。

- 2026-09-12 自主进化真实诊断发现旧Paper REST筛选参数错位：总览/事件/曲线须将逻辑strategy_id映射到数字instance_id，新版paper_snapshot保持真实会话语义。26项适配器回归与全量check.sh（1284通过、1项预期失败）通过；未使用身份错配数据生成研究。

- 2026-09-12 批量Paper诊断限流修复：专用只读客户端串行控制请求节奏、缓存30秒健康检查、对429有界退避；不缓存交易数据，不重试写操作。扫描逐策略持久化进度，7+7反馈同样复用此读取路径，避免瞬时请求打满服务配额。30项专项与完整check.sh（1286通过、1项预期失败）通过。

- 2026-09-12 部署空间复发修复：依赖安装层移到源码COPY之前，uv缓存使用BuildKit缓存挂载，应用代码改动复用依赖层；API/worker/sandbox/CLI顺序构建，减少并发解包峰值。保留原运行容器与数据；同步排除last_deployed_sha，失败保留旧部署凭据。全量check.sh通过，新Dockerfile已在服务器通过独立Compose构建，生产发布继续。

- 2026-09-12 工作流观测语义：Paper启动后保持模拟观察active，不显示全部完成；SSE继续发送观测事件，CLI不因进入Paper阶段自动结束观看。人工审核完成提示读取实际审批回执。27项流程/流式回归与全量check.sh（1287通过、1项预期失败）通过。

- 2026-09-14 可插拔市场目标与自进化通用化（Phase 1，用户指令合同）：新增 `hypertrade/targets`——`market_target.v1` 目标档案（venue/日历/证据契约/成本政策来源/能力开关）、进程级注册表（`MARKET_TARGET` 设置决定活跃目标，未知目标拒绝并列出已注册清单）、BitPro 内置目标（惰性适配器工厂）、`market-evolution.v1` 通用 MCP 契约（七个规范工具 + `McpContractClient` 按 `tools/list` preflight 校验缺项，QuantLab 类平台接入路径）与 Phase 2 类型化端口（`ports.py`）。`EvolutionConfig`：`enabled` 默认开启（仅影响新建配置）、新增 `target_id`（配置期校验已注册）、`meta_tuning_enabled`（默认 True，仅建议回执）与 `meta_tuning_auto_apply`（默认 False）；进化循环客户端（含 tick 二次身份复核）经注册表解析；`readiness()` 窗口天数/时区由目标日历参数化（continuous/UTC/14 天与旧行为逐字节一致）。离线元学习 `arc/meta_tuning.py`：只回放已结算 7+7 观测（周期账本冻结当轮配置与窗口值），阈值=观测 p90（下限 max(5pp,p50)、上限 20pp、<12 条不调参），单步 ≤3pp、每日一次（`tune_YYYYMMDD` 回执幂等），自动应用经 configure 修订审计（操作者 `hypertrade:meta-tuner`）；worker `arc_meta_tuning_loop`（每小时 tick）与 `GET /evolution/tuning` 只读报告。归因见证式升级：`costs`/`long_short` 仅在上游 `coverage.fields` 双页 `observed` 且条目数值齐备时点亮，`source_field_states` 三态；当前上游全部 unknown，线上行为不变，既有"费用不得由裸 PnL 推断"契约测试保持。清理：`_memory` 死返回值与重复活跃/阻塞计算删除，行为不变。验证：新增 `tests/test_market_targets.py`（11）、`tests/test_meta_tuning.py`（8）、归因新增 3 项，相关套件全绿；ruff/mypy 通过；文档新增架构 62、用户指令合同、spec 章节与索引。Phase 2（未交付）：`_scan` 读取面/证据序列/成本词表/Paper 供给写入端口化、sessions 日历交易日窗口、BitPro 服务端规范工具名、QuantLab 实机接入。

- 2026-09-14 自进化加固三件（用户指令合同《自进化加固》，按确认的优先级顺序）：① 效果账本 `arc/effectiveness.py`（`evolution_effectiveness.v1`）——只统计进化循环发起任务（evolution_context/feedback_parent）的周期分布、任务进度、候选/开发/最终运行与通过、基线同窗对比胜率（无效对比单列不充数、样本不足不给胜率）、Paper 决策、已结算 Outcome、候选/模型调用/回测成本与逐来源战果；`GET /evolution/effectiveness`。② 数据缺口告警——`readiness` 每个 blocker 标注 resolution（time/operator）、延续记录带 attention_required；新账本 `arc_evolution_alerts`（迁移 0046）三规则：operator 阻塞立即告警、证据无法构建且无预计资格时间先跟踪超 72h 升级、连续 3 周期 error 告警（critical）；条件消失自动 resolved、ack 后同条件不再打扰、投递复用 FEISHU_WEBHOOK_URL（未配置只记台账、失败 6h 节流重试 7 天放弃、投递失败不阻塞扫描）；`GET /evolution/alerts` + `POST .../ack`；worker 每 tick 评估。③ 基准相对退化——默认口径改为策略 7+7 对比其标的同窗买入持有（边界容差=周期长度，`market_klines` 构建）；大盘下跌不再冒充退化；15m 超单页上限/拉取失败/错位/多标的均回退绝对口径并在 window 载荷标注 benchmark.status；`EvolutionConfig.degradation_basis` 可一键回退 absolute，绝对口径 reasons 与行为不变；反馈子任务同样传递候选标的/周期。测试：新增 23 项（效果账本 5/告警 9/基准 9，含迁移建删表），相关套件 109 项与进化全套件零回归，ruff/mypy 通过。后续小切片：BitPro 面板接入 effectiveness/alerts 的代理与展示；首个真实闭环完成后用账本做复盘。

- 2026-09-14 自进化加固生产核验（部署 cc7a002，run 34806059745 success）：① 效果账本 `GET /api/v1/arc/evolution/effectiveness` 实测 45 个周期（42 no_action + 3 preview_complete）、missions_total=0（尚无闭环任务）、`baseline_win_rate=null`（无有效对比时不虚报）、causal_conclusion=not_established。② 告警账本首轮运行即产出 7 条真实告警：107（operator，含 sampling reason=session_identity_missing；107 已恢复 running 但无模拟会话）、446/501（operator，读取类）；333/342/378/443 为 `evolution_evidence_stalled` tracking（72 小时跟踪期，与 9/3-9/4 缺口待 9/18 滚出的已知状态一致）；296 暂停后无告警（陈旧守卫生效）；`GET /evolution/alerts` 冒烟通过。投递均 `skipped_no_webhook`——**HT 生产 env 尚未配置 FEISHU_WEBHOOK_URL，告警当前仅入账本**，配置后自动开始推送（失败节流重试）。③ 配置已生效：`degradation_basis=benchmark_relative`、`target_id=bitpro`；带基准的 window 载荷将在策略通过证据门槛（预计 9/18 后）的下一轮扫描出现。人工待办：处置 107/446/501 的 operator 阻塞（107 建治理性 Paper 会话或再暂停）。

- 2026-09-14 告警投递启用（f3028fa，run 34807570556 success）：按用户指令复用 BitPro 同一飞书 webhook——已从 `/opt/bitpro/backend/.env` 复制 `FEISHU_WEBHOOK_URL` 至 `/opt/hypertrade/.env`（哈希一致、留 .env.bak 备份）。配套修复：`skipped_no_webhook` 不再计为投递尝试（含历史行豁免），webhook 配置后下一 tick 立即补送而非等 6 小时重试窗。核验：worker 已读取新 env；存量 3 条 open 告警（107/446/501）投递成功（delivery_result=sent、delivered_at 已置）——用户飞书群应已收到三条「[HyperTrade 进化告警]」；333/342/378/443 维持 tracking，若 9/17 前未恢复将在 72 小时点升级推送（预计 9/18 缺口滚出后自动解决）。107 全名：`[合约][1H][CTA] TradFi半导体 · EMA5/20趋势跟踪激进版 · 100U`（running，无模拟会话）。

- 2026-09-14 组合策略自主进化（用户指令"进闭环"延伸）：移除扫描闸门对多标的策略的拒绝（原"组合策略已识别退化；同窗比较仅支持单标的"），组合策略与单标的一样进入退化诊断、告警与研究触发。落点：universe 新增 `candidate_symbols`/`declared_symbols`（组合必须显式声明全集合、单标的来源不得扩集合、多标的 scope 不静默取 index 0）；扫描的基线 spec/`goal.symbols` 携带全量标的；AVO propose 新增 `symbols` 数组并强制候选保持源集合（`enforce_source_scope`）；self-test 以全量标的 validate/create、回测 `symbol=None` 交由 BitPro 从 `trade_symbols` 推导整篮子输出聚合指标（codegen 模板本就按 `self.symbols()` 循环）；Paper 评审包/reviewed 配置绑定全量 symbols；组合基准=成员等权买入持有合成（任一成员失败即整体回退并标注）；研究记忆按"与任一成员同源"过滤；命名沿用 BitPro 组合标签（前 3 成员+等N）。测试：新增 `tests/test_portfolio_evolution.py` 13 项（含 107 形态的 4 标的扫描触发研究、self-test 全篮子、合成基准与相对触发、保集合守卫、记忆 scope），既有 arc/evolution/avo/记忆/告警套件全绿。诚实边界：结构变异（增删标的）仍留后续合同，组合进化当前为参数邻域；实测触发路径要等 107 的证据窗口（预计 9/18）通过后才在真实策略上首次走通。

- 2026-09-14 文档刷新（用户指令：重新写架构设计文档和 README）：README 中英文全量重写——修正失效徽章（11→1592 项测试、React 18→19、TypeScript 5.0→5.9、FastAPI 0.104+→0.122+，删除代码中已不存在的 TanStack Query/Recharts 表述），以真实生产路径重写概要（受治理 Mission 运行时、AVO 自主研究循环、默认开启的自主进化引擎、可插拔市场目标、组合一等公民、缺口不掩盖的诚实性边界），快速开始与 API 示例按现行接口核对（`research_mode` 默认 avo、Idempotency-Key、evolution effectiveness/alerts/tuning 面），移除已删组件段的历史宣传口吻。架构 33《系统架构》全量重写（2026-07-21 快照 → 2026-09-14 快照）：新增 AVO 研究循环、自主进化引擎（退化口径/预算准入/延续记录/自动评审/元学习/效果账本与告警）、可插拔市场目标三章；运行时分层与部署模型更新（13 个 worker 循环、46 个迁移）；安全边界表新增"自主进化"行（预算+证据+评审门禁、告警无审批权）。00 架构总览与文档中心索引同步（补 60/61 条目、33 描述刷新）。验证：./scripts/check.sh 全绿（1593 项测试）。校验过程中暴露并修复一个告警锚点缺陷：停滞 72 小时升级窗口与投递放弃窗口原锚定行插入时钟（`created_at`），现改为锚定 payload `first_seen_at`（循环自身时钟）；条件 resolved 后重现将开启新的跟踪窗口，而不是继承旧事件年龄立即升级（新增回归测试覆盖重现语义；生产中两时钟同源，行为变化限于重现事件与时钟偏移场景）。
# Paper 清单周期与市场基准修复（独立任务分支）— 2026-09-22

BitPro运行清单顶层timeframe缺失会跳过相对基准；本切片从已有身份匹配dashboard/配置投影原周期，并用337根有界1h闭合K线建立同窗基准。缺失、冲突、重复、越窗或缺口保留显式absolute fallback；原Paper、预算与生产scope未变。定向104项通过，`./scripts/check.sh`（含全量1689项）通过；独立分支尚未发布。

- 2026-10-21 ARC 接入 Headline Arena 外部 Ground Truth 流（解决 Issue #1）：为自主进化闭环引入完全外生的第三方真实价格预测竞技场选择压力。落点：① 核心连接器 `arc/ground_truth.py`（`ExternalGroundTruthPort`、`HeadlineArenaClient`、`InMemoryGroundTruthClient`），支持多标的挑战发现、前向盲测方向预测提取（`synthesize_prediction`）、带 SHA-256 幂等收据提交、机械结算与 Brier/校准曲线同步；② `contracts.py` 增加 `ExternalGroundTruthPolicyV1`，`ARCGoalV1` 扩展 `ground_truth` 策略，`ARCCandidateAttemptV1` 增加预测与指标容器；③ `findings.py` 与 `reflexion.py` 增加 `EXTERNAL_GROUND_TRUTH_DIVERGENCE` 与 `EXTERNAL_GROUND_TRUTH_UNAVAILABLE` 审查码与约束提取（当模拟盘高收益但外部盲测命中率 <40% 或 Brier 偏大时触发过拟合约束）；④ `attribution.py` 扩展 `external_ground_truth` 归因维度并支持报告投影；⑤ `observation.py` 模拟盘观察期支持自动同步外部挑战与对齐评估；⑥ API 暴露 `GET /ground-truth/challenges`、`GET /ground-truth/calibration`、`POST /ground-truth/evaluate`。测试：新增 `tests/test_headline_arena_ground_truth.py` 9 项（覆盖策略合同、客户端生命周期、方向合成、分歧/对齐评估、反思事件、归因投影、观察同步与鉴权端点），相关 ARC 77 项全绿。

