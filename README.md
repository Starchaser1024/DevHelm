# DevHelm

[![CI](https://github.com/Starchaser1024/DevHelm/actions/workflows/ci.yml/badge.svg)](https://github.com/Starchaser1024/DevHelm/actions/workflows/ci.yml)

DevHelm 是一个面向 GitHub 研发团队的后端排障与 PR 合入审查服务，围绕 **异步高并发事件摄入**、**可证伪的确定性验证门禁**、**错误指纹混合排障召回** 与 **离线分折策略自进化（RSI）** 解决高频 PR/CI 场景下的工程堵点。

## 要解决的实际问题

当团队大量引入 AI 辅助编码后，代码产出速度显著快于人工 Review 与 CI 排障速度，线上常见四类工程瓶颈：

1. **Webhook 突发风暴与重复成本**：同一底层镜像/依赖故障会同时打挂几十到上百个 PR 的 CI；若在 HTTP 入口同步拉日志并调 LLM，请求迅速超时，且为同一根因重复支付上百倍 Token 成本。
2. **乱序事件覆写与竞态**：开发者连续 `git push` 时，旧 commit 的延迟 CI 回调可能晚于新 commit 到达，把过期审查结果或旧评论草稿写回 PR。
3. **静态启发式误阻断**：仅凭 Diff 正则或“存在失败 CI”直接给出 P1 阻断，会把基线既有故障（`pre_existing`）、环境超时（`unverifiable`）或截断 Patch 误判为本 PR 回归，迅速消耗团队对自动化审查的信任。
4. **文档陈旧与策略腐化**：运维手册过时或误报规则长期没人清理，人工标注的 `false_positive` 反馈停留在工单里，无法在不引入回归的前提下演进系统策略。

## 架构边界与刻意不做的取舍

- **RAG 只是排障知识召回子模块，不是主角**：只有跨任务复用的非结构化历史知识（历史失败 CI 摘要、Issue、PR 讨论、架构/运维文档、已确认长期记忆）进入混合检索引擎；**实时源码绝不进向量库**，统一通过只读 `workspace.*` 词法/文件工具直接读本地 Git Checkout；Issue/PR/CI 状态字段直接查关系库。
- **确定性证据优先于 LLM 文本断言**：PR 阻断项（P1）优先受控于真实沙盒验证收据（`SandboxCommandVerifier`）与 HTTP 行为对比收据（`HTTPBehavioralVerifier` / `change-verifier` `report_version: 1`）；基线既有失败、不可验证检查或过期文档降级为 `evidence_gaps`，绝不为了“看起来有输出”强行阻断。
- **所有外部写操作强门禁**：创建 Issue、发布 PR 审查评论、外发周报一律拦截为带风险分级、Fencing Token 与审计日志的 `ActionDraft`，必须经人工确认后方可执行；LLM 无权直接写回 GitHub。
- **默认零外部 Broker 依赖**：`REDIS_URL` 在配置中预留，当前持久化任务抢占（PostgreSQL `FOR UPDATE SKIP LOCKED` / SQLite WAL 原子 CAS）、Singleflight 合并与可续传 SSE（`stream_events` + `Last-Event-ID`）直接基于关系库实现，确保本地开发与 CI 无需额外维护消息中间件即可跑通完整链路。
- **离线确定性评测与在线 LLM 评测边界分离**：离线基准与策略进化默认使用 128 维确定性哈希向量、`NoopLLM` 与真实进程隔离沙盒（Linux `unshare` 断网），用于零成本复现排障管线与防回归；真实语义质量与稠密向量召回需接入外部 LLM / Embedding 模型另行评测。

## 系统架构

```mermaid
flowchart TD
    GH["GitHub Webhook / REST"] -->|HMAC-SHA256 + 202 Accepted| ING["Webhook 异步摄入<br/>webhook_deliveries (幂等) + PRHeadState (Fencing)"]
    ING -->|冷热分离 >= 4KB| OBJ[("MinIO / 本地对象存储<br/>SHA-256 寻址 CI 日志")]
    ING -->|Enqueue| Q[("background_jobs<br/>PG SKIP LOCKED / SQLite CAS")]

    Q --> W["无状态 Worker 池 (app/worker.py)<br/>租约心跳 + 僵尸回收 + 每仓并发上限 + DLQ"]
    W --> SF["Log Scrubber + Singleflight<br/>同窗口同错误指纹 200->1 合并"]
    W --> DEP["DependencyGuard<br/>令牌桶限流 + 429/5xx 退避 + 熔断"]
    W --> SSE["stream_events<br/>单调序号 + Last-Event-ID 断线续传"]

    W --> RET["排障混合检索 (troubleshooting_retrieval)<br/>指纹精确匹配 + BM25 + 向量 RRF + Stale 过滤"]
    W --> VER["统一 Verifier 协议<br/>SandboxCommandVerifier + HTTPBehavioralVerifier"]
    W --> AG["Agent 运行时<br/>PRReviewAgent / CIDebugAgent / ChatAgent / WorkflowOrchestrator"]

    AG --> DRAFT["SafetyAgent + ActionDraft<br/>Fencing 校验 + 人工确认门禁 + AuditLog"]
    DRAFT -.->|人工反馈 useful/false_positive/missed_issue| RSI["离线 RSI 自进化闭环<br/>Reflector (仅 dev 折) -> Pareto 门禁 (held-out) -> PolicyVersion 灰度/回滚"]
    RSI -->|active / canary 哈希分桶路由| RET
    RSI -->|active / canary 哈希分桶路由| AG
```

## 核心子系统

### 1. 异步摄入、状态围栏与 Singleflight 抗风暴
- **非阻塞 Webhook 入口**（`POST /api/webhooks/github`）：校验 `X-Hub-Signature-256`，以 `delivery_id` 唯一键保证幂等，大日志按 SHA-256 内容寻址落盘至 MinIO 或本地对象目录，入队 `background_jobs` 后立即返回 `202 Accepted`。
- **Per-PR Head SHA Fencing**（`backend/app/services/fencing.py`）：区分权威头指针事件（`pull_request` `opened`/`synchronize`/`reopened`、`push`）与派生 CI 回调（`workflow_run`/`check_run` 及 `cancelled`），维护单调递增 `fencing_token`；旧 SHA 的在途任务自动 `superseded`，落库与 `ActionDraft` 确认阶段再次校验围栏令牌与活跃 Worker 租约。
- **确定性日志清洗与 Singleflight**（`log_fingerprint.py`、`singleflight.py`）：零 LLM 剥离 ANSI、时间戳、PID、UUID、内存地址、临时路径与端口，生成稳定 `error_fingerprint`；同一时间窗口内同指纹故障只由一个 Leader 执行排障分析，Follower 共享根因并按各自 SHA 生成独立草稿；若 Leader 被新 push 作废，Follower 自动释放并重选，不发生死等。
- **无状态 Worker 与可续传 SSE**（`worker_runtime.py`、`job_queue.py`、`sse_stream.py`）：支持租约续期心跳、Worker `SIGKILL` 后租约到期自动回收、按仓库并发上限防饿死、`DependencyGuard` 限流/退避/熔断，以及基于 `stream_events` 自增 ID 的 `Last-Event-ID` 断点续传。

### 2. 排障混合召回与可证伪确定性验证器
- **四模式可消融召回**（`troubleshooting_retrieval.py`、`rerank.py`）：支持 `raw_bm25`、`scrubbed_bm25`、`hybrid_rrf`、`hybrid_rerank` 四种模式切换；支持多行 Traceback 逐行错误指纹匹配、RRF 融合（`k=60`）、`stale` 过期文档降权/严格过滤（`stale_policy="filter"`），并在数据库查询中强制排除当前待诊断 `WorkflowRun` 自身及同源多切片刷屏（`max_chunks_per_source=1`）。
- **统一 `Verifier` 协议**（`backend/app/services/verifiers/`）：
  - `SandboxCommandVerifier`：禁用 `shell=True`，为 `baseline` 与 `candidate` 分别创建独立只读输入目录（`0o444`/`0o555`）与 `TMPDIR`/`HOME`，按环境变量白名单剥离密钥，双线程有界读取 stdout/stderr 防管道死锁，超时按进程组 `SIGKILL`，Linux 下默认通过 `unshare --user --map-current-user --net` 隔离网络，输出带 SHA-256 的 `VerificationReceipt`（`red_to_green`、`regression`、`pre_existing`、`unverifiable` 等）。
  - `HTTPBehavioralVerifier`：对接 `change-verifier` `report_version: 1` 行为对比报告，`regression`/`not_met` 升级为带 `check:<id>` 锚点的 P1 阻塞，`draft`/`unverifiable` 记为非阻塞 `evidence_gaps`。
- **在线 LLM 合并锁定**：`PRReviewAgent._merge_with_fallback` 按确定性收据 `finding_id` 强制锁定 P1 阻断结论，防止模型在润色阶段通过回显同一 `finding_id` 并改写 `blocking=False` 绕过验证门禁。

### 3. 离线 RSI 策略自进化与灰度回滚闭环
- **不可变策略版本与演进追踪**（`policy_versions`、`evolution_runs`）：每个策略版本固化 `retrieval`（排障召回模式/过期过滤/RRF 权重）、`review_gate`（PR 审查与回归评测门禁）与 `tool_budget`（`ChatAgent` 工具重试/退避/重复调用熔断及 `WorkflowOrchestrator` 重规划上限；进程级 `DependencyGuard` 限流器保持启动配置）三类有界参数及规范化 `policy_sha256`、`diff_from_parent_json`；策略内容创建后不可原地修改，仅状态机按受控接口迁移（`candidate` / `canary` / `active` / `archived` / `rolled_back` / `rejected`）。
- **防泄漏分折归因器（`PolicyReflector`）**：强制只接受 `dev` 或 `db_feedback` 轨迹（传入任何 `held_out` 轨迹直接抛 `ValueError`），对误阻断、召回未命中、过期文档入侵与工具重试耗尽做确定性根因归类，产出通用工程策略 diff，禁止针对单条 PR ID 或特定文件路径写硬编码特判。
- **Pareto 前沿晋级门禁（`evaluate_pareto_gate`）**：候选策略必须在留出折（`held_out`）与内置 PR 回归集上满足：① 至少一项核心质量指标严格改善；② 其余质量指标、内置回归集通过率、P95 延迟与平均有效 Token 成本均不超出退化容差；否则标记 `rejected` 并禁止直接灰度或激活（`409 Conflict`）。
- **灰度路由与一键回滚**：支持按 `routing_key` 哈希分桶做 `1%–99%` 确定性灰度（`POST /api/policies/{id}/canary`）、全量激活与一键安全回滚（`POST /api/policies/rollback`），全部写操作受 `settings:manage` RBAC 保护并写入 `audit_logs`。

### 4. 对话引擎、Skill 运行时与双轨记忆
- `ChatAgent`（LangGraph 状态机）与 `WorkflowOrchestrator`（`Planner -> Specialist -> Observer -> Replan -> Synthesis`）负责多步研发问答与跨模块审查；`SKILL.md` 按需加载并对显式激活技能强制执行工具白名单。
- `MessageStore` 分离持久完整转录与模型活跃上下文投影，支持 Microcompact、渐进摘要边界插入及通过 stdio MCP Server（`backend/app/mcp/memory_server.py`）按偏移量精确回查压缩前原文。

## 实测基准与评测结果

以下数据均在本地 Linux x86_64（24 vCPU，Python 3.12.16）实跑测得，不含编造或估算项；每项均附完整复现命令与局限说明。

### 1. Stage 1：异步摄入、Singleflight 抗风暴与混沌注入（`scripts/load_test_webhook.py`）

测试说明：使用内置零费用本地 OpenAI 兼容 Mock LLM（可配置固定延迟与 HTTP 429 注入），真实运行 FastAPI 多进程、无状态 Worker 进程、HMAC-SHA256 验签与真实数据库/对象存储（基线提交 `07ec16c`）。

| 压测项 | 运行条件 | 实测结果 |
| --- | --- | --- |
| Webhook 突发与幂等（500 唯一 + 100 重复，16.4 KB 日志） | PostgreSQL 16 + MinIO，4 API workers，并发 c=8 | `140.0 QPS`，P50 `36.42ms`，P95 `106.24ms`，P99 `147.71ms`，`600/600` HTTP 202，`0` 丢消息，`100%` 幂等，`500/500` 冷落盘 MinIO |
| Webhook 突发与幂等（零 Docker 模式） | SQLite WAL + 本地对象目录，1 API worker，并发 c=32 | `120.7 QPS`，P50 `53.84ms`，`600/600` HTTP 202，`0` 丢消息，`100%` 幂等（单写锁限制高并发 P95/P99） |
| 200 PR 同源 CI 故障风暴（500ms Mock LLM，2 Workers） | PostgreSQL 16 + MinIO，Singleflight OFF vs ON | Mock LLM 调用：`200` -> **`1`**（**-99.5%**，省 `199` 次）；总排空耗时：`12.100s` -> **`5.726s`**（**2.11x**）；`200/200` 完成 |
| 混沌故障注入（`singleflight=True`，Lease TTL=2s，600ms Mock LLM + 6× HTTP 429） | 强杀活跃 Worker（`SIGKILL`）+ 实时 429 + 同 PR `v1->v2->v3` + 乱序迟到 `v1` + Leader 作废 | 租约恢复 `8/8`（**100%**），`0` DLQ，`0` 重复分析；`6/6` 429 恢复；PR #500 `latest_head_sha=sha-pr500-v3`（`fencing_token=3`），`0` 旧 SHA 覆写/旧草稿；PR #602 Follower 按自身 SHA 完成 |

一键复现：

```bash
# 零 Docker（SQLite WAL + 本地对象目录）
python3 scripts/load_test_webhook.py \
  --burst-unique 500 --burst-duplicates 100 --burst-concurrency 32 \
  --storm-prs 200 --storm-llm-ms 100

# PostgreSQL 16 + MinIO
python3 scripts/load_test_webhook.py \
  --database-url "postgresql+psycopg://devhelm:devhelm@127.0.0.1:5432/devhelm_bench" \
  --object-storage-backend minio --api-workers 4 \
  --burst-unique 500 --burst-duplicates 100 --burst-concurrency 8 \
  --storm-prs 200 --storm-llm-ms 500
```

### 2. Stage 2：库外 96 条真实开源案卷评测与召回消融（`scripts/run_devhelm_bench.py`）

测试说明：数据集位于仓库外（`$DEVHELM_BENCH_DIR`，严禁提交进本仓库），包含来自 30 个公开开源仓库（`sglang`、`FBGEMM`、`DeepSpeed`、`exllamav2`、`deer-flow`、`agentscope`、`hermes-agent`、`haystack`、`langroid`、`dspy`、`PiDeck`、`vllm`、`fastapi`、`pydantic`、`httpx`、`redis-py`、`pytest`、`transformers`、`aiohttp`、`vite`、`ruff`、`llama_index`、`pydantic-ai`、`starlette`、`flask`、`celery`、`langchain`、`scikit-learn`、`openai-python`、`requests`）的 96 条脱敏案卷（`dataset_sha256=4f9deebbd62a4ec9`，覆盖 17 类故障类型，脱敏校验 `0` 违规），知识库包含 88 篇零 oracle 元数据文档（含 22 篇 `stale=True` 过期手册、30 篇 CI 干扰文档与 6 篇排除在 RAG 外的 `workspace_file`）。离线主评测模式为 `deterministic_offline`（128 维确定性哈希向量、`NoopLLM`、真实 `linux_unshare_net` 隔离沙盒 88 条 + `HTTPBehavioralVerifier` 8 条）。

| 指标 | 实测值 |
| --- | --- |
| 根因命中率 Hit@1 / Hit@3（17 类故障，盲态无标签输入 + `CIDebugAgent`） | `0.6146` / `0.8750`（`59/96` / `84/96`） |
| 误阻断率（基线静态规则 -> 接入 Verifier 收据门禁） | `1.0000` -> `0.1549`（`-0.8451`） |
| 阻塞精确率（基线静态规则 -> 接入 Verifier 收据门禁） | `0.2604` -> `0.6944`（`+0.4340`） |
| 沙盒 `RED -> GREEN` Pass@1 | `1.0000`（`52/52` 沙盒修复案卷；另 3 条 HTTP 行为修复案卷全匹配） |
| 沙盒状态迁移准确率 | `1.0000`（`88/88` 沙盒案卷） |
| 平均日志 Token（原始 -> 清洗后） | `1074.9` -> `138.8`（`-87.1%`） |
| 端到端单案卷耗时 P50 / P95 / Mean | `100.62 ms` / `767.53 ms` / `192.48 ms` |
| 外部 API 费用（离线模式） | `$0.0000` |

四模式召回消融（96 条，`top_k=5`，`excluded_non_rag_sources=6` 验证实时源码不进 RAG）：

| 模式（向量通道） | Recall@1 | Recall@3 | Recall@5 | MRR | Stale@5 | Raw Tok | Eff Tok | Token 压缩 | P95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `raw_bm25`（词法基线） | `0.4688` | `0.6875` | `0.7917` | `0.5946` | `0.1354` | `1095.4` | `1095.4` | `0.0%` | `43.33` |
| `scrubbed_bm25`（清洗后词法） | `0.5833` | `0.8125` | `0.8333` | `0.6974` | `0.3104` | `1095.4` | `201.2` | `81.6%` | `12.24` |
| `hybrid_rrf`（128d 哈希） | `0.4688` | `0.6771` | `0.7604` | `0.5795` | `0.2104` | `1095.4` | `201.2` | `81.6%` | `15.02` |
| `hybrid_rerank`（128d 哈希） | `0.6250` | `0.7917` | `0.8438` | `0.7099` | `0.0000` | `1095.4` | `201.2` | `81.6%` | `18.65` |
| `hybrid_rrf`（`Qwen3-Embedding-0.6B` 1024d） | `0.5625` | `0.8542` | `0.9167` | `0.7115` | `0.2917` | `1095.4` | `201.2` | `81.6%` | `29.89`* |
| `hybrid_rerank`（`Qwen3-Embedding-0.6B` 1024d） | `0.7500` | `0.9167` | `0.9479` | `0.8227` | `0.0000` | `1095.4` | `201.2` | `81.6%` | `34.22`* |

纯向量通道对照（Cosine Only，96 条，验证稠密语义向量与 Stale 过滤的独立增益；`Qwen/Qwen3-Embedding-0.6B` fp16 在本地 NVIDIA GeForce RTX 3060 12GB 实跑，单条查询 GPU 编码 P50 `79.13 ms` / P95 `88.28 ms`，上表 `*` 为检索阶段耗时不含编码）：

| 纯向量通道 | Recall@1 | Recall@3 | Recall@5 | MRR | Stale@5 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `deterministic_128d`（未过滤） | `0.1458` | `0.4167` | `0.4792` | `0.2727` | `0.2104` |
| `deterministic_128d`（`stale_policy=filter`） | `0.2292` | `0.4479` | `0.5104` | `0.3387` | `0.0000` |
| `Qwen/Qwen3-Embedding-0.6B` 1024d（未过滤） | `0.5104` | `0.8333` | `0.8854` | `0.6724` | `0.3417` |
| `Qwen/Qwen3-Embedding-0.6B` 1024d（`stale_policy=filter`） | `0.7917` | `0.8646` | `0.8958` | `0.8290` | `0.0000` |

一键复现（离线确定性模式）：

```bash
python3 scripts/run_devhelm_bench.py \
  --dataset "$DEVHELM_BENCH_DIR" \
  --fail-on-redaction \
  --format text
```

### 3. Stage 3：严格分折离线策略进化与 Pareto 门禁（`scripts/run_policy_evolution.py`）

测试说明：在同一库外 96 条数据集（`dataset_sha256=4f9deebbd62a4ec9`）上采用确定性分层哈希切分 `stratified_hash_v1(dev_ratio=0.5)`（`dev=48`、`held_out=48`），并同时在 `seed=0` 与 `seed=42` 上复核跨折稳健性。`PolicyReflector` **只能看到 `dev` 折（及可选的外部人类反馈）**，绝不接触 `held_out`；所有候选策略均在 `held_out=48` 与内置 10 条 PR 回归集上按严格 Pareto 门禁裁决，持平、未改善或被拒绝的指标原样报告。

| 实验场景 | Dev 归因与候选策略 | Held-Out Before -> After（关键指标，`n=48`） | 门禁拦截与持平指标 | 门禁裁决 |
| --- | --- | --- | --- | --- |
| 1. `stage1_legacy`（`seed=0`，纯分折） | 检出 35 次过期文档入侵 + 31 次 Top-1 未命中 + 2 次截断 hunk 误报；生成 3 个候选 | 胜出 `cand-review-truncated-hunk-guard`：<br/>`blocking_precision`: `0.6500 -> 0.8667`（`+0.2167`）<br/>`false_blocking_rate`: `0.2000 -> 0.0571`（`-0.1429`） | `cand-retrieval-stale-guard` 与 `cand-combined-pareto` 虽提升 `recall@1`（`+0.1459`）与 `stale@5`（`-0.2000`），但因 `root_cause_top1_rate` 出现 1 例退化（`0.6875 -> 0.6667`）被严格 Pareto 门禁拦截 | **`PROMOTED`**（`cand-review-truncated-hunk-guard`） |
| 2. `stage2_current`（`seed=0`，纯分折） | 检出 23 次 Top-1 未命中 + 2 次截断 hunk 误报；生成 3 个候选 | 胜出 `cand-review-truncated-hunk-guard`：<br/>`blocking_precision`: `0.6500 -> 0.8667`（`+0.2167`）<br/>`false_blocking_rate`: `0.2000 -> 0.0571`（`-0.1429`）<br/>内置 10 条 PR 回归集：`1.0000 -> 1.0000` | 仅调指纹权重的 `cand-retrieval-stale-guard` 在留出折无严格增益被 **`REJECTED`（防抖动）**；`root_cause_top1_rate` 持平 `0.6667`；残余 2 条误报来自真实 `.github/workflows/*.yml` 缺单测规则 | **`PROMOTED`**（最小变更 1 参数） |
| 3. `stage2_current` + 1 条无关仓库人类 `false_positive` 反馈（`seed=0`） | 归因 `truncated_hunk_static_removal_fp`（`n=3`）；收敛至最小变更候选 `cand-review-truncated-hunk-guard` | `blocking_precision`: `0.6500 -> 0.8667`（`+0.2167`）<br/>`false_blocking_rate`: `0.2000 -> 0.0571`（`-0.1429`）<br/>内置 10 条 PR 回归集：`1.0000 -> 1.0000` | `recall@1`: `0.7292 -> 0.7292`<br/>`mrr`: `0.7663 -> 0.7663`<br/>`eff_tok`: `194.5 -> 194.5`<br/>`p95_ms`: `1064.91 -> 1062.74` | **`PROMOTED`** |
| 4. `stage1_legacy`（`seed=42`，跨种子复核） | 检出 36 次过期文档入侵 + 26 次 Top-1 未命中 + 3 次截断 hunk 误报；两项单轴候选因被 Pareto 支配自动 `REJECTED` | 胜出 `cand-combined-pareto`：<br/>`blocking_precision`: `0.7222 -> 0.9286`（`+0.2064`）<br/>`false_blocking_rate`: `0.1429 -> 0.0286`（`-0.1143`）<br/>`recall@1`: `0.4792 -> 0.6250`（`+0.1458`）<br/>`recall@5`: `0.7292 -> 0.8125`（`+0.0833`）<br/>`mrr`: `0.5684 -> 0.7021`（`+0.1337`）<br/>`stale@5`: `0.1917 -> 0.0000`（`-0.1917`）<br/>`root_cause_top1`: `0.5833 -> 0.6250`（`+0.0417`） | 内置 10 条 PR 回归集：`1.0000 -> 1.0000`<br/>`eff_tok`: `207.0 -> 207.0`<br/>`p95_ms`: `762.06 -> 765.38` | **`PROMOTED`**（`cand-combined-pareto`） |
| 5. 已晋级策略继续演化（`seed=0`，零抖动校验） | 仅产出检索指纹权重微调候选 `cand-retrieval-stale-guard` | 基线保留，未发生任何策略改动 | 全部指标持平，留出折无严格改善 | **`REJECTED`**（防无效策略抖动） |

局限声明：
- 上述 Stage 2 离线主表与 Stage 3 策略进化均基于 128 维确定性哈希向量与 `NoopLLM` 测得；本轮未接入外部在线 LLM API 或本地生成式推理服务，不含在线 LLM 生成质量评测，稠密向量召回质量以单列的 `Qwen/Qwen3-Embedding-0.6B` 对照表为准。
- 沙盒复现聚焦代码级不变量与单元测试，不等同于上游完整多卡 GPU/CUDA CI 集群。
- 残余静态误报（如修改 `.github/workflows/*.yml` 且未附单测文件）在无确定性行为收据时仍由人工复核裁决，不在离线基准中通过针对性规则硬编码豁免。

一键复现：

```bash
python3 scripts/run_policy_evolution.py \
  --dataset "$DEVHELM_BENCH_DIR" \
  --baseline-profile stage1_legacy \
  --dev-ratio 0.5 --seed 0 --fail-on-redaction

python3 scripts/run_policy_evolution.py \
  --dataset "$DEVHELM_BENCH_DIR" \
  --baseline-profile stage2_current \
  --dev-ratio 0.5 --seed 0 --fail-on-redaction

python3 scripts/run_policy_evolution.py \
  --dataset "$DEVHELM_BENCH_DIR" \
  --baseline-profile stage2_current \
  --dev-ratio 0.5 --seed 0 --with-synthetic-feedback-demo --fail-on-redaction
```

## 快速开始

### 1. 标准模式（PostgreSQL 16 + MinIO + Milvus）

```bash
cp .env.example .env
docker compose up -d postgres etcd minio milvus

cd backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
alembic upgrade head
uvicorn app.main:app --reload
```

独立启动无状态 Worker（处理异步 Webhook / CI 排障队列）：

```bash
cd backend
python -m app.worker --worker-id worker-1 --concurrency 4
```

启动前端（Next.js 15）：

```bash
cd frontend
npm ci
npm run dev
```

默认端口：前端 `http://localhost:3000`，后端 `http://localhost:8000`，OpenAPI `http://localhost:8000/docs`。

### 2. 零 Docker 本地快速验证

无需 Docker / Milvus / `LLM_API_KEY`，使用本地 SQLite 与确定性向量快速拉起服务或执行进程内自检：

```bash
python3 scripts/dev_quickstart.py
python3 scripts/dev_quickstart.py --verify-only
```

## 数据库迁移（Alembic）

ORM 模型定义于 `backend/app/db/models.py`（共 39 张表），生产表结构演进严格由单一 Alembic 迁移链管理：`fc8204da5558`（基线）-> `a91d3e7c4b21`（异步队列/围栏/Singleflight/SSE）-> `c4e9b2f10a73`（RSI 策略版本与演进记录）。

```bash
cd backend
alembic heads
alembic upgrade head
alembic check
```

## 核心接口概览

| 领域 | 关键端点 |
| --- | --- |
| Webhook 与异步作业 | `POST /api/webhooks/github`、`GET /api/webhooks/deliveries/{delivery_id}`、`GET /api/jobs`、`GET /api/jobs/{job_id}/events`（SSE + `Last-Event-ID`）、`POST /api/jobs/{job_id}/requeue`、`GET /api/jobs/metrics/queue`、`GET /api/jobs/metrics/singleflight` |
| PR 审查、验收与反馈 | `POST /api/pull-requests/{pr_id}/analyze`、`POST /api/pull-requests/{pr_id}/acceptance-report`、`POST /api/pull-requests/{pr_id}/comment-draft`、`POST /api/pull-requests/{pr_id}/feedback` |
| 排障检索与知识库 | `POST /api/rag/{repo_id}/search`、`POST /api/rag/{repo_id}/ask`、`POST /api/rag/{repo_id}/reindex`、`POST /api/workflow-runs/{run_id}/analyze` |
| RSI 策略演进与灰度 | `GET /api/policies`、`GET /api/policies/active`、`POST /api/policies`、`POST /api/policies/{id}/canary`、`POST /api/policies/{id}/activate`、`POST /api/policies/rollback`、`POST /api/policies/evolution-runs`、`GET /api/policies/evolution-runs` |
| 安全草稿与评测 | `POST /api/action-drafts`、`POST /api/action-drafts/{id}/confirm`、`POST /api/evals/pr-readiness/run`、`POST /api/evals/rag/run` |

## 仓库目录结构

```text
DevHelm/
├── backend/
│   ├── app/
│   │   ├── api/routes/         # REST & SSE 路由（webhooks、jobs、pull_requests、ci、policies、rag、evals 等）
│   │   ├── db/                 # SQLAlchemy 2.0 模型（39 张表）、Session 与启动兼容检查
│   │   ├── schemas/            # Pydantic v2 请求/响应、Verifier 收据、DevHelm-Bench 与 RSI 策略契约
│   │   ├── services/
│   │   │   ├── agents/         # ChatAgent、WorkflowOrchestrator、PRReviewAgent、CIDebugAgent、SafetyAgent
│   │   │   ├── rag/            # 排障指纹混合检索、Rerank、Stale 过滤与 Milvus/PG 索引
│   │   │   ├── verifiers/      # 统一 Verifier 协议、SandboxCommandVerifier、HTTPBehavioralVerifier
│   │   │   ├── rsi/            # 轨迹归档、PolicyReflector、Pareto 门禁、策略版本存储与分折演进引擎
│   │   │   └── evals/          # DevHelm-Bench 运行器、四模式召回消融、PR 就绪度与 RAGAS 0.4 评测
│   │   ├── mcp/                # stdio JSON-RPC 只读记忆 MCP Server
│   │   ├── skills/             # 内置 SKILL.md 技能包
│   │   └── tests/              # 44 个后端测试模块（内存 SQLite 隔离运行）
│   └── migrations/             # Alembic 单头迁移链
├── frontend/                   # Next.js 15 + React 19 + TypeScript 工作台
├── docs/                       # 系统架构、数据库模型、安全边界、术语表与 OpenAPI 索引
└── scripts/                    # 仓库卫生门禁、压测/混沌脚本、DevHelm-Bench 与策略演进 CLI
```

## 质量校验与测试

```bash
# 仓库隐私脱敏与反套话门禁
python3 scripts/check_repo_hygiene.py

# 静态检查
uvx ruff check backend scripts

# 后端单元测试与集成测试
cd backend && pytest -q

# 前端类型检查、Lint 与构建
cd frontend && npx tsc --noEmit && npm run lint && npm run build
```

## 更多文档

- 架构与数据库设计：[docs/architecture/system_design.md](docs/architecture/system_design.md)、[docs/architecture/database_schema.md](docs/architecture/database_schema.md)
- Agent 运行时与安全边界：[docs/architecture/agent_workflow.md](docs/architecture/agent_workflow.md)、[docs/architecture/security.md](docs/architecture/security.md)
- 接口与界面术语：[docs/api/openapi.md](docs/api/openapi.md)、[docs/terminology.md](docs/terminology.md)、[docs/examples/incident_and_release_runbook.md](docs/examples/incident_and_release_runbook.md)
