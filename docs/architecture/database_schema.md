# 数据库模型设计（Database Schema）

ORM 模型统一定义于 `backend/app/db/models.py`，共 **39 张表**；生产结构演进通过 `backend/migrations/`（Alembic 单头迁移链：`fc8204da5558` -> `a91d3e7c4b21` -> `c4e9b2f10a73`）管理，按领域划分为七组：

## 1. 仓库与 GitHub 同步域（8 张）
- `users`：本地操作者与 RBAC 角色（`owner` / `maintainer` / `developer` / `viewer`）。
- `repositories`：已连接仓库元数据、托管类型、本地 Checkout 路径与 Fernet 加密凭据。
- `workspaces`：多仓库工作区分组。
- `issues` / `pull_requests` / `pr_files` / `pr_review_comments` / `workflow_runs`：同步自 GitHub 的协作实体、Diff 补丁、行级评论、失败步骤树与冷存储对象键（`log_object_key`、`error_fingerprint`）。

## 2. 异步摄入、状态围栏与任务调度域（5 张）
- `webhook_deliveries`：`delivery_id` 唯一键幂等记录、Payload SHA-256、冷存储日志键与关联作业 ID。
- `pr_head_states`：按 `(repo_id, pr_number)` 唯一约束记录 `latest_head_sha`、单调 `fencing_token` 与历史 `seen_shas`。
- `singleflight_groups`：按 `(error_fingerprint, window_bucket)` 唯一约束协调跨 Worker Leader 选举与同源根因共享。
- `background_jobs`：持久化异步任务队列表，保存优先级、租约到期时间（`lease_expires_at`）、心跳、重试计数、DLQ 原因、围栏令牌与 Singleflight 角色。
- `stream_events`：带自增整型主键的 SSE 事件日志表，支撑 `Last-Event-ID` 断点续传。

## 3. 对话、双轨记忆与上下文压缩域（8 张）
- `conversations` / `chat_messages` / `chat_sessions`：多会话隔离、完整持久转录（含 `compact_boundary` 压缩边界）与回合封存快照。
- `thread_memories` / `conversation_memories`：结构化增量会话记忆。
- `evidence_items` / `recall_events` / `memory_candidates`：检索证据、召回轨迹与待审核长期记忆候选。

## 4. 混合 RAG 与知识库域（5 张）
- `knowledge_base_configs` / `knowledge_source_documents` / `documents` / `retrieval_test_runs` / `project_index_states`：仓库知识库配置、上传文档状态、切片与错误指纹元数据、召回测试记录及本地文档扫描状态。

## 5. 代码索引与项目知识图谱域（3 张）
- `code_symbols` / `code_relations` / `knowledge_graph_edges`：本地源码符号定义、调用关系及跨实体关联边。

## 6. Agent 运行追踪与安全治理域（7 张）
- `agent_runs` / `analysis_results`：单次对话及专项 Issue / PR / CI 分析与人工反馈（`pr_review_feedback`）持久化产物。
- `agent_workflow_runs` / `agent_task_runs`：多 Agent 工作流规格与子任务执行轨迹。
- `action_drafts` / `audit_logs` / `chat_feedback`：带 Fencing Token 的待审批外部写草稿、权限与策略审计日志及对话负反馈记录。

## 7. 评测与 RSI 策略演进域（3 张）
- `eval_runs`：离线确定性评测、PR 合入就绪度回归与 RAGAS 0.4 评测快照。
- `policy_versions`：按 `(scope_key, version_number)` 唯一约束保存不可变策略版本（`retrieval` / `review_gate` / `tool_budget`）、规范化 `policy_sha256`、`diff_from_parent_json`、状态机与灰度比例（`CHECK 0 <= traffic_percentage <= 100`）。
- `evolution_runs`：记录每次分折离线或 DB 反馈演进的数据集哈希、归因报告、基线/候选双折指标、Pareto 裁决及拒绝原因。
