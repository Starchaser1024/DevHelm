# 安全与数据边界设计（Security）

1. **凭据加密、Webhook 验签与最小暴露**
   - LLM API Key、Webhook Secret、API Auth Token 仅通过环境变量注入，严禁硬编码或写入响应体与日志。
   - 仓库级 GitHub Access Token 经 `backend/app/core/security.py` 以 SHA-256 派生 Fernet 密钥加密后存入 `repositories.github_token_encrypted`。
   - `POST /api/webhooks/github` 使用 `hmac.compare_digest` 强制校验 `X-Hub-Signature-256`。

2. **RBAC 权限隔离与审计追踪**
   - `backend/app/services/permissions.py` 基于请求身份解析 `owner` / `maintainer` / `developer` / `viewer` 角色。
   - 策略版本创建、灰度切流、激活、回滚与触发演进（`/api/policies/*` 写接口）强制要求 `settings:manage` 权限；所有越权拒绝（`403`）与成功写操作均写入 `audit_logs`。

3. **工作区只读沙箱与隔离命令验证器**
   - `workspace.*` 工具校验所有路径位于当前仓库 Checkout 根目录内（`Path.resolve().relative_to(...)`），阻断路径穿越并拒绝读取 `.env*`、`*.pem`、`*.key`、`credentials*` 等敏感文件。
   - `SandboxCommandVerifier` 禁用 `shell=True`，为基线/候选阶段分别准备只读输入目录（`0o444`/`0o555`）与独立 `TMPDIR`/`HOME`，按环境变量白名单剥离密钥，超时按进程组 `SIGKILL`，Linux 下使用 `unshare --user --map-current-user --net` 断网隔离。
   - CI 日志在进入对象存储与索引前经 `scrub_log_text` 剥离凭据、私钥与隐私令牌。

4. **上下文隔离、MCP 作用域覆盖与状态机护栏**
   - `/api/chat` 剥离客户端伪造的 `repo_id`、`conversation_id`、`tools` 等服务端权威字段；`devhelm_*` MCP 工具强制覆盖为当前会话的 `repo_id` / `conversation_id`。
   - 显式激活 `SKILL.md` 时强制校验工具白名单；所有外部写操作经 `SafetyAgent` 拦截为带 Fencing Token 的 `ActionDraft`，未经人工确认不向 GitHub 发起写请求。
   - `PolicyVersion` 状态机禁止 `rejected` 或 `rolled_back` 版本被直接激活或灰度，禁止跨作用域回滚。

5. **公开仓库卫生门禁**
   - `scripts/check_repo_hygiene.py` 在 GitHub Actions CI 中对仓库文件执行静态扫描，阻断硬编码本机路径、RFC 1918 私网 IP、凭据特征串、内部调度痕迹及营销套话入库。
