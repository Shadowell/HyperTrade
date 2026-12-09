# 63 进化加固：效果账本、数据缺口告警与基准相对退化

> 状态：已交付（2026-09-14）。三个模块共同回答一个问题的三个面——
> 自进化"有没有用、有没有卡住、判断得对不对"。

## 1. 背景

2026-09 生产观察给出三个缺口：

1. **实效无法回答**：周期账本记录了"做了什么"，但"建议胜率、成本、累计
   战果"没有任何聚合面——9 月 18 日首轮真实闭环跑起来后也无从评估。
2. **静默停摆**：一个 8 小时数据缺口让全部老策略的证据构建返回 unavailable，
   持续两周无人知晓，靠人工逐条排查才发现。
3. **绝对口径误报**：退化判定比较策略自身两周的绝对收益/回撤；大盘普跌时
   每个策略都会被判"退化"，研究预算会被市场行情白白消耗。

## 2. 效果账本（`evolution_effectiveness.v1`）

`hypertrade/arc/effectiveness.py`，只统计进化循环发起的任务
（`goal.evolution_context` 或 `feedback_parent`），全部为已持久化回执的
确定性计数：

| 组 | 内容 |
|---|---|
| 周期 | 按状态分布（queued/scanning/no_action/research_created/deferred/source_changed/error…），预算准入回执单列 |
| 任务 | 总数、完成/失败/待处理/进行中 |
| 证据 | 候选数、开发运行与通过、最终运行与通过、基线同窗对比数与胜出数 |
| 决策 | Paper 通过/否决/观察中/效果未知 |
| 结果 | 已结算 `StrategyOutcome` 及其类型分布 |
| 成本 | 候选/模型调用/回测（任务预算用量），准入任务数 |
| 逐来源 | 每个策略的准入任务、退化/主动触发、胜出、观察中、已结算 Outcome |

诚实性：无效对比（`comparison_evidence_invalid`）单独计数、不静默算负；
`baseline_win_rate` 仅在有有效对比时给出；`causal_conclusion=not_established`，
报告自述"样本量小时不足以支撑结论"。面：`GET /api/v1/arc/evolution/effectiveness`。

## 3. 数据缺口告警（`arc_evolution_alerts`）

### 3.1 阻塞分类

`readiness()` 的每个 blocker 新增 `resolution`：`time`（等待自愈：窗口滚动、
成交累积、预算冷却）或 `operator`（需要人工/上游修复：session_identity、
session_start、running_state，以及读取/成本类采样失败
`recent_read_unavailable`/`cost_metadata_unavailable`/`session_identity_missing`）。
延续记录顶层新增 `attention_required`。旧记录缺字段时由同一分类函数兜底。

### 3.2 告警规则（`hypertrade/arc/evolution_alerts.py`）

| 规则 | 条件 | 级别 |
|---|---|---|
| `evolution_blocked_needs_operator` | 任一 operator 阻塞 | warning，立即 |
| `evolution_evidence_stalled` | evidence_recheck 且 `next_eligible_at` 为空（无法预计何时恢复），先 tracking，持续 >72h 升级为告警 | warning |
| `evolution_cycles_erroring` | 最近 3 个扫描周期全部 error | critical |

同一策略已有 operator 告警时不再叠加 stalled 跟踪（去噪）。**陈旧延续记录
（>3 小时未刷新，说明策略已暂停/移除、扫描不再更新它）不参与告警**——策略被
暂停时其未解决告警会自动 resolved，暂停中的策略不会被误报。确定性 ID 去重；
当前配置的策略范围也适用于不可用清单行和旧延续记录；超出范围的旧告警按原生命周期 resolved。未读取到上游快照只能判为读取不可用，不能据此判定原会话身份或起点缺失。
条件消失自动 `resolved`；`GET /evolution/alerts` 查看、`POST
/evolution/alerts/{id}/ack` 确认（确认后同一条件不再打扰，条件消失自动解决，
再次出现视为新事件重新告警）。投递复用 `FEISHU_WEBHOOK_URL`（未配置只记台账，
且不计为一次投递尝试——webhook 配置后下个评估周期立即送达；未解决未确认
每天提醒、失败 6 小时节流持续重试）；worker 每个 tick 评估，投递失败永不阻塞扫描。

同一行在 open 期间更换条件签名也开启新事件，立即核验新内容的投递；业务成功回执持久绑定当时的签名与消息哈希，列表只为当前内容显示送达核验。旧无绑定回执保持未核验。
升级前的open旧成功回执若缺绑定，立即重新尝试当前内容，旧接受事实单独保留；失败重试仍受6小时节流，已确认记录不重投，完整绑定的同条件文案更新仍按24小时提醒。

## 4. 基准相对退化

### 4.1 口径

策略两周变化 − 其标的买入持有两周变化 = 相对退化（pp）。买入持有序列用
`market_klines` 在相同 [start, end] 窗口构建。1m/5m/15m/30m/1h 策略以完整 1h 已闭合 K 线采样市场基准，原策略周期另行记录；OHLCV 时间戳为开盘时刻，边界价格取恰好在该时刻结束的上一根 K 线 close。请求从 start-1h 到 end-1ms，完整小时网格、三处边界和组合成员均须对齐；触发条件
`max(relative_return_drop_pp, relative_drawdown_increase_pp) ≥ threshold_pp`，
reasons 为 `relative_return_drop`/`relative_drawdown_increase`。

### 4.2 回退与标注（绝不静默）

| 基准状态 | 含义 | 行为 |
|---|---|---|
| observed | 序列可用 | 相对口径触发判定 |
| unavailable | 拉取失败/点数不足 | 回退绝对口径，window 载荷标注 |
| misaligned | 边界超出容差 | 同上 |
| insufficient_coverage | 选定基准采样周期仍超出单页 1000 根 | 同上 |
| unsupported_timeframe | 未知周期粒度 | 同上 |
| unknown_timeframe / incomplete_grid / invalid_candle | 原周期缺失，或基准缺口、重复、越窗、非法K线 | 同上 |
| （多标的组合） | 无单一标的：取成员等权买入持有合成（各自归一基 100 后按共享 K 线网格平均） | 相对口径（任一成员构建失败即整体回退并标注） |

`PaperFeedbackPolicyV1.benchmark_relative`（默认 True）随 goal 冻结；
`EvolutionConfig.degradation_basis`（默认 `benchmark_relative`）由操作员控制；
反馈子任务传递候选的标的与周期。

## 5. 安全与兼容

- 效果账本只读本地账本，无外部调用、无写动作。
- 告警投递仅在显式配置 webhook 后发生；内容为固定模板文本；告警层不持有
  任何审批/交易权限。
- 基准序列为只读行情读取（PacedReadClient 节流）；构建失败回退绝对口径保持
  旧行为，绝不因基准缺失而停摆或放行。
- 既有 reason 码（return_drop 等）在绝对口径下不变；已有测试全部保持。

## 6. 验证

```bash
uv run pytest tests/test_evolution_effectiveness.py tests/test_evolution_alerts.py \
  tests/test_benchmark_relative.py tests/test_paper_feedback.py \
  tests/test_evolution_continuation.py tests/test_arc_evolution.py -q
./scripts/check.sh
```

生产面：`GET /evolution/effectiveness`、`GET /evolution/alerts`；BitPro 面板
接入（代理 + 展示）作为后续小切片。

## 自愈证据边界（2026-10-11）

旧自愈参数建议不代表已验证候选。缺少不可变候选回测回执时验证失败，不借用母策略结果，不发送成功通知或启动 Paper；正常 ARC 来源变体、同窗验证与审核流程仍负责自动研发。7 维归因复用执行证据合同，汇总回测指标不能推出交易路径或因果结论；数据缺口扫描保持 unavailable，不生成伪候选。


## 研究方法的双轮配对实验

在独立 CLI 进程运行下例。两组 ID 指向 HyperTrade 的真实母策略研究任务。每臂使用同一已归档的首次 `goal_compiled`、相同参数随机种子、同一资本和一次候选、三次逻辑回测预算。BitPro 可能为验证数据封存执行先决基线 job。实验只为已授权的独立研究变体请求回测，Paper 接力由原操作台裁决。

```sh
python -m hypertrade.evals.research_policy cycle /data/research-policy/trial-01 \
  --source "$FIRST_MISSION" --fresh-source "$LATER_MISSION" --days 7
python -m hypertrade.evals.research_policy status /data/research-policy/trial-01
```

`--source` 和 `--fresh-source` 均可重复。两批任务在分派前冻结。每个验证窗口从任务已知时间之后开始，第二批任务的截止日必须晚于第一批所有验证窗口末日。两个窗口均闭合才能得到完整的两轮结果。命令返回 pending 时以相同参数重跑，会读取 SQLite 中相同的 AVO 账本和回测操作键。目录含私有研究源码，应放在持久、限权的数据卷。代码版本变化会阻止续跑旧批次。

A 使用已有 rule_tweak 同维交错的邻域顺序。B 保留同一授权集合与占位约束，按冻结时可见的单改动 Paper 胜负排序，平局依次研究退出、过滤、周期，同维初始候选按参数键稳定排序。主指标为该候选在双方执行身份一致的 BitPro 样本外回测中交易数大于零、扣费净收益严格超过母体且最大回撤不增加；原 AVO 严格门禁单独保留。双方同窗母体指标、封存清单、运行时和成本必须一致。完成状态包含跳过与未知，报告逐任务结果及分母。

每个方向不同且一胜一负的配对为成功方向加一票，为失败方向减一票。同一方向内保留成功与失败参数的净票数，只调整已经授权的邻域候选顺序。按净票数对当前方向排序，可生成一个子规则并附上反例任务、双方回测 ID 和父版本。无差异证据时停止。第二轮只允许比较当前版本和这个新版本。至少两个不同母策略的全部登记配对同时满足样本外优势、BitPro 挑战者 Paper 胜出且对照臂明确判负，才有资格切换默认研究方法。超时、取消、缺成本或未参加 Paper 均不能满足门槛。

`freeze` 与 `run` 可分别执行单轮，`run` 可补读迟到的 Paper 结局。在运行账户有相应权限时，`activate` 将已通过的规则绑定到后续 BitPro rule_tweak 研究；`rollback` 恢复前一版本。两者都校验操作者当前的研究规则身份及既有配置 revision。现有 Paper 实例与进行中任务持续使用原有版本。
