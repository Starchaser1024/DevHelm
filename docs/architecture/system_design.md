# 系统设计概览（System Design）

DevHelm 将 **异步事件摄入与任务调度**、**可证伪验证器**、**排障知识召回**、**离线策略自进化（RSI）** 与 **多 Agent 对话工作台** 拆分为边界清晰的模块，避免在 HTTP 请求线程中执行耗时分析或让模型直接执行外部写操作。

## 分层职责

1. **前端交互层（`frontend/`）**
   - `app/`：Next.js 15 App Router 页面（工作台、仓库接入、PR 审查、RAG 工作室、安全草稿审批、评测台）。
   - `features/workbench/`：工作台状态控制 Hook、流式对话面板、领域视图与无副作用纯函数工具。
   - `components/arc/`：设计系统基础组件。

2. **HTTP / SSE 接入与异步调度层（`backend/app/api/routes/` & `backend/app/services/`）**
   - `webhooks.py` / `webhook_ingest.py`：HMAC-SHA256 验签、`delivery_id` 唯一键去重、大日志对象化冷存储（MinIO / 本地内容寻址目录）、`background_jobs` 入队后立即返回 `202 Accepted`。
   - `fencing.py`：按 `(repo_id, pr_number)` 维护单调 `fencing_token` 与 `latest_head_sha`，区分权威头指针事件与延迟/取消 CI 回调，阻断过期结果覆盖。
   - `job_queue.py` / `worker_runtime.py` / `singleflight.py` / `rate_limiter.py` / `sse_stream.py`：PostgreSQL `FOR UPDATE SKIP LOCKED`（SQLite WAL CAS 降级）任务抢占、每仓并发限流、租约心跳与僵尸回收、同窗口错误指纹 Singleflight 合并、令牌桶与 429/5xx 退避熔断，以及基于 `stream_events` 的 `Last-Event-ID` 断点续传 SSE。

3. **排障混合检索与确定性验证层（`services/rag/` & `services/verifiers/`）**
   - `troubleshooting_retrieval.py` / `rerank.py`：仅索引非源码排障知识；融合错误指纹精确/逐行匹配、BM25、向量 RRF 与 `stale` 过期文档过滤；数据库检索默认排除当前 `WorkflowRun` 并按同源文档限流。
   - `verifiers/sandbox.py` / `verifiers/http_behavioral.py`：统一 `Verifier` 协议与 `VerificationReceipt` 契约；隔离沙盒禁止 `shell=True`、剥离敏感环境变量、按进程组超时终止并在 Linux 下启用 `unshare` 断网；HTTP 行为验证适配器消费 `change-verifier` `report_version: 1` 报告。

4. **Agent 运行时与安全写门禁（`services/agents/` & `chat_runtime/`）**
   - `PRReviewAgent` / `CIDebugAgent`：消费验证收据与排障上下文，严格区分 `blocking_findings`、`advisory_findings` 与 `evidence_gaps`，在在线 LLM 合并阶段按 `finding_id` 锁定确定性阻断项。
   - `ChatAgent` / `WorkflowOrchestrator`：单轮 LangGraph 工具循环与 `Planner -> Specialist -> Observer -> Replan -> Synthesis` 多 Agent 任务图；显式激活 `SKILL.md` 时执行工具白名单校验。
   - `SafetyAgent` / `ActionDraft`：所有外部写操作必须生成待确认草稿并携带 Fencing Token 与 `AuditLog`，经人工确认后方可执行。

5. **上下文压缩与双轨记忆（`chat_memory.py` / `memory_stores.py` / `context_compaction.py` / `session_sealing.py`）**
   - 分离持久完整转录（`chat_messages`）与活跃模型上下文投影；压缩后原文通过只读 stdio MCP Server（`backend/app/mcp/memory_server.py`）按偏移量回查。

6. **离线 RSI 策略演进层（`services/rsi/` & `api/routes/policies.py`）**
   - 统一归档人工反馈（`useful` / `false_positive` / `missed_issue` / `ChatFeedback`）与验证/召回轨迹。
   - `PolicyReflector` 严格隔离于 `dev` / `db_feedback` 折；候选策略经 `evaluate_pareto_gate` 在留出折与内置回归集上校验后，通过不可变 `PolicyVersion` 完成灰度分桶（`1%–99%`）、全量激活与一键回滚。
