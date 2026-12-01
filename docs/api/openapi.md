# DevHelm API

启动后端后访问 `http://localhost:8000/docs` 查看完整交互式 OpenAPI 文档。

## 仓库与同步
- `POST /api/repos/connect`
- `GET /api/repos`
- `DELETE /api/repos/{repo_id}`
- `POST /api/repos/{repo_id}/sync`
- `GET /api/repos/{repo_id}/sync-status`

## Webhook、异步队列与可续传 SSE
- `POST /api/webhooks/github`
- `GET /api/webhooks/deliveries/{delivery_id}`
- `GET /api/jobs`
- `GET /api/jobs/{job_id}`
- `GET /api/jobs/{job_id}/events`（SSE，支持 `Last-Event-ID`）
- `POST /api/jobs/{job_id}/requeue`
- `GET /api/jobs/metrics/queue`
- `GET /api/jobs/metrics/singleflight`

## Issue / PR / CI 分析与人工反馈
- `GET /api/repos/{repo_id}/issues` / `POST /api/issues/{issue_id}/analyze`
- `GET /api/repos/{repo_id}/pull-requests` / `POST /api/pull-requests/{pr_id}/analyze`
- `POST /api/pull-requests/{pr_id}/acceptance-report` / `GET /api/pull-requests/{pr_id}/acceptance-report`
- `POST /api/pull-requests/{pr_id}/comment-draft`
- `POST /api/pull-requests/{pr_id}/feedback` / `GET /api/pull-requests/{pr_id}/feedback`
- `GET /api/repos/{repo_id}/workflow-runs` / `POST /api/workflow-runs/{run_id}/analyze` / `POST /api/workflow-runs/{run_id}/analyze/stream`

## 混合排障检索与知识库
- `POST /api/rag/knowledge-bases` / `GET /api/rag/knowledge-bases/{repo_id}`
- `POST /api/rag/knowledge-bases/{repo_id}/documents`
- `POST /api/rag/{repo_id}/search` / `POST /api/rag/{repo_id}/ask` / `POST /api/rag/{repo_id}/reindex`

## RSI 策略版本、灰度与演进
- `GET /api/policies` / `GET /api/policies/active` / `GET /api/policies/{policy_id}`
- `POST /api/policies`（`settings:manage`）
- `POST /api/policies/{policy_id}/canary`（`settings:manage`）
- `POST /api/policies/{policy_id}/activate`（`settings:manage`）
- `POST /api/policies/rollback`（`settings:manage`）
- `POST /api/policies/evolution-runs`（`settings:manage`）
- `GET /api/policies/evolution-runs` / `GET /api/policies/evolution-runs/{run_id}`

## 对话、安全草稿与评测
- `POST /api/chat` / `POST /api/chat/stream`
- `POST /api/action-drafts` / `POST /api/action-drafts/{draft_id}/confirm`
- `POST /api/evals/run` / `POST /api/evals/pr-readiness/run` / `POST /api/evals/rag/run`
- `POST /api/reports/weekly`
