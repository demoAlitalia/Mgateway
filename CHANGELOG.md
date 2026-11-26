# Changelog

## [2.3.0] - 2026-11-26

本版本是一次"止血 + 演进起步"的加固:修掉请求管线上的硬伤,移除误导性的演示模式,
并把回退/限流/错误语义收敛到可解释的行为。

### 破坏性变更(行为变化)

- **控制台移除演示模式**。之前当后端不可达或未登录时,页面会自动切到内置演示数据,
  所有写操作只落在浏览器内存——看起来配置成功,实际未生效。现在连接失败会如实报错。
  登录框的"使用演示模式"按钮改为"取消"。
- **`auto_fallback` 默认关闭**。之前默认开启,会把**所有**其它已启用模型追加到回退链,
  既绕过 `max_fallback_hops`,也绕过 Key 的 `allowed_models`。现在默认关闭;显式开启后
  仍受 hop 上限与白名单约束。
- **回退只对可重试错误生效**。以前上游 400(参数错误)也会在所有供应商之间重放;
  现在 `400/401/403/404/413/422` 直接返回,只有 `408/409/425/429/5xx` 才换模型/凭据。
  全链路最多 6 次上游调用(`MAX_ATTEMPTS_TOTAL`),每个凭据每请求只试一次。
- **上游 401/403 不再透传给客户端**。那意味着"网关的凭据坏了",而不是"客户端的 Key 失效";
  现在统一映射为 `502 api_error`,避免 SDK 误判并停止重试。
- **启动时会拒绝不安全的配置**:默认 `admin/admin`、密码短于 12 位、端口越界、超时非正数
  都会直接拒绝启动(`Settings.validate()`),不再静默使用默认口令。
- **默认监听改为 `127.0.0.1`**(原 `0.0.0.0`)。
- **`/v1/models` 之外的错误体状态码映射调整**:上游 400 不再被改写成 502;429 附带 `Retry-After: 30`。

### 修复

- **流式响应不再是"假流式"**。`_stream_pipeline` 之前先把上游整条 SSE 流抽干到
  `events` 列表再转发,首字节时间等于整段生成时间(实测 1.679s 才收到第一帧)。
  现在边读边发:同一场景首帧 0.264s,帧间隔与上游一致;真实上游实测每 ~50ms 出一帧。
- **流式请求不再泄漏 `httpx.AsyncClient`**。进程内改为共享连接池
  (`max_connections=200`,keep-alive 50),流式成功路径此前从不关闭 client。
- **系统提示注入不再破坏工具链**。`_inject_prompts` 之前把消息降级成 `{role, content}` 往返,
  长度变化时重建 `NMessage`,导致 `tool_calls`/`tool_call_id`/`images`/`name` 全部丢失;
  且当请求自带 system 消息时注入被静默丢弃。现在原地合并,字段完整保留。
- **上游流式错误不再被当成成功**。解析器新增 `error` 事件(OpenAI `data:{"error":...}`、
  Anthropic `event: error`),中途报错会向客户端发协议错误并补 `[DONE]`/`message_stop`,
  `request_logs` 记 `status=error`(此前一律 `success`、`error=NULL`)。
- **SSE 分帧健壮性**:CRLF 上游不再退化为全量缓冲;多行 `data:` 按规范用 `\n` 合并后解析;
  buffer 超过 1MB 视为异常上游并报错。
- **Anthropic 客户端流式 `input_tokens` 不再恒为 0**:`message_start` 现在用本地估算播种。
- **请求级硬截止**:整条链受 `GATEWAY_REQUEST_DEADLINE`(默认 120s)约束,超时返回 504 并落日志。
  之前最坏情况是一次请求串行尝试 N 个模型 × 2 个凭据 × 300s 读超时。
- **请求体大小限制**:`GATEWAY_MAX_BODY_BYTES`(默认 10MB),超限直接 413,不再先读入内存再截断。
- **优雅停机**:uvicorn `--timeout-graceful-shutdown 30`;`stop.sh` 改用 `launchctl bootout`
  (之前 kill 后 2s `-9`,且 `KeepAlive` 会把"停止"变成"重启");plist 增加 `ExitTimeOut=45`。
- **数据库收尾**:启动 `PRAGMA quick_check`(失败拒绝启动),退出 `wal_checkpoint(TRUNCATE)`
  并关闭连接;后台任务改为 lifespan 托管,退出时 cancel + 等待。
- **健康检查拆分**:`/healthz`(存活,不碰 DB)与 `/readyz`(就绪,探 DB);`/health` 保留兼容。
- **控制台安全头**:`Content-Security-Policy`、`X-Frame-Options: DENY`、`nosniff`、`Referrer-Policy`。
- **`model_allowed` 对畸形 `allowed_models` 改为 fail-closed**(之前解析失败按 `["*"]` 放行)。

### 新增配置

| 变量 | 默认 | 说明 |
|---|---|---|
| `GATEWAY_REQUEST_DEADLINE` | 120 | 单请求总超时(秒) |
| `GATEWAY_MAX_BODY_BYTES` | 10485760 | 请求体上限 |
| `GATEWAY_MAX_CREDENTIAL_ATTEMPTS` | 2 | 每个模型最多尝试的凭据数 |

### 测试

- 新增 `tests/test_hardening.py`(16 个用例):SSE 多行/CRLF/错误事件、重试与状态码映射、
  提示注入保字段、白名单 fail-closed、配置校验、存活/就绪探针。
- 全量:**83 passed**。
- 更新 `test_builtin_auto_fallback_off_by_default` 等 2 个用例以匹配新语义。

### 升级注意

`auto_fallback` 的默认值只在**新建数据库**时生效。已有 `gateway.db` 里存的是旧的 `true`,
升级后请在控制台「接口配置」关闭,或执行:

```bash
curl -X PATCH http://127.0.0.1:9000/admin/settings -u "admin:$PW" \
  -H 'content-type: application/json' -d '{"auto_fallback": false}'
```

### 未完成(下一批)

- 明文密钥落库 → HMAC/加密迁移(P0-6)
- 管理面 CSRF token / 会话 Cookie(当前已加安全头,Basic 仍在 sessionStorage)
- Prometheus 指标、JSON 日志、request id 贯穿
- 预算原子预留、cache token 分档计价
- 控制台拆模块 + 类型检查
