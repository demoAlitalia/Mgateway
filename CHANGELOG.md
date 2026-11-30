# Changelog

## [4.3.0] - 2026-11-30

- **模型监测并入「概览」页**:移除独立的「模型监测」导航与页面,概览顶部新增
  「本地模型监测」面板(解码速度/预填充速度/上下文占用/上下文窗口四卡片 + 最近请求
  明细表),5s 自动刷新,排版紧凑。
- **监测完全由网关流量计算**:不再探测 Strata 接口(移除 `/v1/models` 轮询与
  strata-probe 后台任务);解码/预填充速度取自响应 `timings`,缺省时用
  `completion_tokens / 耗时` 估算。
- **去除引擎物理资源类指标**:删除 KV 缓存命中、投机解码(draft)等引擎内部状态;
  只保留业务侧可推导的解码/预填充速度与上下文占用。
- **上下文窗口改为可配置**:模型注册表新增 `context_length` 字段(创建/编辑模型可填),
  上下文占用率 = `(prompt+completion) / context_length`,不再依赖上游返回窗口。
- `GET /admin/strata/status` 响应精简为 `{n_ctx, latest, agg, recent}`。

## [4.2.0] - 2026-11-30

- **Strata 模型监测**(控制台新增「模型监测」页):逐请求解析上游 `timings`(解码
  tok/s、预填充 tok/s、KV 缓存命中 cache_n、投机解码),后台每 10s 探测本地模型
  `/v1/models` 拿窗口容量(n_ctx/max_model_len)、加载状态与 I/O 模态;控制台展示
  上游状态/上下文窗口/解码速度/上下文占用卡片 + 最近请求明细表(5s 自动刷新)。
  数据源 `GET /admin/strata/status`(只读、管理员认证、内存滚动窗口)。
  - 仅对 `category=local` 的供应商采样;探测失败 fail-open(标「不可达」)。
  - 上游未返回 timings 时用 `completion_tokens / 耗时` 估算解码速度。

## [4.1.0] - 2026-11-30

- **控制台页面路径改为 `/ymconsole`**(默认,`GATEWAY_CONSOLE_PATH` 可改)。REST 管理 API
  仍为 `/admin/*`;`/admin`、`/ymconsole/` 等猜测路径一律 404,关闭尾斜杠自动跳转
  (`redirect_slashes=False`),避免通过跳转暴露后台位置。控制台登录仍复用 `/admin` API。

## [4.0.0] - 2026-11-30

整合 2.4.0(安全/计费/交付基线)与 3.1.0(运行时/规模化)两个分叉,以 2.4.0 为骨架
移植 3.1.0 的运行时能力并修复其已知缺陷。详细比对见 `docs/COMPARISON-v3.1.0.md`。

### 从 3.1.0 移植(均已修复已知缺陷)

- **批量日志写入** `gateway/log_writer.py`:有界队列 + 批量事务 + 读前 flush + 满队列
  丢弃计数。修复:线程实现(读接口可同步 flush)、关闭时排空、失败批次逐行兜底。
- **精确分词** `gateway/tokenizer.py`:tiktoken(cl100k_base/o200k_base 按模型选择)+
  失败重试(30s 退避)+ CJK 估算兜底;请求计数含 tool schema。`count_tokens` 与
  usage 缺失估算均已接入。
- **embeddings 缓存**:`(model, inputs, dimensions, format)` TTL+LRU,命中返回
  `X-Cache: HIT` 且 cost=0;可 `/admin/caches/clear` 清空。
- **护栏判定缓存**:只缓存答案不缓存结论,阈值每次现读现比,改阈值立即生效。
- **供应商熔断** `gateway/breaker.py`(重写):closed→open→half-open 单探针;401/403/429
  **不计入**;成功只闭合探针,不再被在途请求误关。`/admin/breaker/status` 可查。
- **瞬态冷却探针 + 指数退避抖动**:单凭据供应商 5xx 冷却期间可带探针重试(401/429 严格不探);
  可重试错误之间 120ms→1s ±25% 退避(`GATEWAY_RETRY_BASE_MS/_MAX_MS`)。
- **类别体系** `gateway/categories.py`:local/cloud 自动推断,provider/model 可覆盖,
  `/v1/models?category=`、`/admin/providers|models?category=`、`overview.models_local/cloud`、
  `stats.per_category` 与 `gateway_requests_by_category_total`。
- **按 Key 对账**:`/admin/keys/{id}/records`(分页/筛选/汇总)+ `/admin/keys/{id}/export.csv`
  (UTF-8 BOM)。
- **`model_id` 含 `/` 可改删**:`/admin/models/{model_id:path}` 与 `?model_id=` 两种形式。
- **成本/用量响应头**:非流式生成响应新增 `X-Model`、`X-Usage-Tokens`、`X-Cost-Usd`、
  `X-Budget-Remaining-Usd`。
- **上下文预算** `gateway/context_budget.py`(默认关,`GATEWAY_CONTEXT_BUDGET=1` 启用):
  trim/reject 两种策略 + 工具结果占位 + 丢最旧单元(工具配对)。修复:异步窗口发现、
  **不再把 max_tokens<8 放大到 16k**、丢单元不产生孤儿 tool 消息。

### 保留的 2.4.0 安全/计费基线(3.1.0 缺失,未回退)

凭据 AES-256-GCM 加密、API Key HMAC+pepper 全哈希、预算原子预留、cache token 分档计价、
流式断连/空流/in-band error 语义、SSE 多行/CRLF 合规、上游 401/403→502 遮蔽、4xx 停止回退、
CSRF/审计/安全头、SSRF 出站策略、任务 supervisor、每日备份、wheel/Docker/CI。

### 尚未合并(下一批,详见 COMPARISON 文档)

- Redis 共享状态(多实例限流/并发/熔断 + 任务选主)——需本地镜像修复降级清零
- PostgreSQL 后端(需用显式 SQL 构造器替代正则改写)
- OpenTelemetry(需 set_tracer_provider + traceparent 传播)
- Laya 真实 322M 模型双引擎(本机无 GPU,保留 heuristic sidecar)
- Prometheus/Grafana 资产 + Alertmanager、控制台拆模块/虚拟滚动

### 配置新增

`GATEWAY_RETRY_BASE_MS`/`GATEWAY_RETRY_MAX_MS`/`GATEWAY_BREAKER_THRESHOLD`/
`GATEWAY_BREAKER_COOLDOWN`/`GATEWAY_COOLDOWN_PROBE`/`GATEWAY_MAX_ATTEMPTS`/
`GATEWAY_AUTO_FALLBACK_MAX`/`GATEWAY_EMBED_CACHE_TTL|SIZE`/`GATEWAY_GUARD_CACHE_TTL|SIZE`/
`GATEWAY_TOKENIZER|ENCODING`/`GATEWAY_LOG_ASYNC|BATCH_SIZE|FLUSH_MS|QUEUE_SIZE`/
`GATEWAY_CONTEXT_BUDGET|UPSTREAM|MODE|RESERVE|KEEP_LAST|MAX_OUTPUT|SUMMARY_MAX`

### 测试

gateway **104 passed** + laya **94 passed**;新增 `tests/test_v4.py`(10 个:熔断/缓存/类别/
分词/成本头/对账/model_id 含斜杠/embedding 缓存/上下文预算工具配对与 clamp)。

## [2.4.0] - 2026-11-27

安全与可观测性批量落地(路线图 P0-6 / P1-11~P1-23 / P2 的主要项)。

### 密钥与数据安全

- **API Key 不再明文落库**。改为 `HMAC-SHA256(server pepper, key)` 全 64 位哈希;
  旧库的 `sha256[:16]` 与更早的明文行在首次鉴权时自动升级,存量 Key 无需更换。
  数据库里的 `api_key` 列迁移后置 NULL,只保留 `key_preview`(前 12 + 后 4)。
- **上游凭据加密存储**。`credentials.api_key` / `cookie` 使用 AES-256-GCM
  (`crypto.py`,随机 nonce,`v1:` 前缀)加密到 `api_key_enc` / `cookie_enc`;
  主密钥来自 `GATEWAY_MASTER_KEY`(base64 32B)或自动生成的 `data/.master.key`(0600)。
- **文件权限收紧**。数据库目录 700、`gateway.db*` 600、日志与密钥文件不进入 git。
- **管理面 CSRF 防护**。`/admin` 下发 `gw_csrf` cookie(SameSite=Strict),写请求必须带
  匹配的 `X-CSRF-Token`;跨站 Origin 直接 403。控制台已自动带上该头。
- **管理操作审计**。所有 `POST/PUT/PATCH/DELETE /admin/*` 写入 `admin_audit` 表
  (操作者、方法、路径、状态码、IP、request_id)。
- **`/docs`、`/redoc`、`/openapi.json` 默认关闭**,需要时用 `GATEWAY_ENABLE_DOCS=1` 打开。
- **管理接口不再回显密钥**:`/admin/settings` 只返回 `laya_api_key_set`;
  凭据只返回 `key_preview`/`has_key`/`has_cookie`,不返回密文。

### 计费与预算

- **预算原子预留**。请求开始按 `prompt 估算 + max_tokens × 输出单价` 预留额度
  (`UPDATE ... WHERE spent + reserved + amount <= max_budget`),结束后结算或释放;
  并发请求不再能一起穿过检查再超额消费。
- **cache token 分档计价**。`NUsage` 新增 `cache_read_input_tokens` /
  `cache_creation_input_tokens` / `reasoning_tokens`;OpenAI 的
  `prompt_tokens_details.cached_tokens` 与 Anthropic 的
  `cache_read/creation_input_tokens` 都会解析,模型可配置
  `cache_read_input_cost_per_token` / `cache_write_input_cost_per_token`。
  金额统一四舍五入到 1e-8 USD。
- 模型单价校验:负数或 > 0.01/token 的离谱价格直接 400。

### 可观测性

- **Prometheus `/metrics`**(无第三方依赖):请求 RED 指标、上游延迟/错误、
  in-flight、token/成本计数、流式中断、后台任务失败。非 loopback 需 Basic 认证。
- **request id 贯穿**:入站 `X-Request-Id` 合法则复用,否则生成 UUID4;
  写入日志、响应头,并透传给上游(便于和供应商侧日志对齐)。
- **结构化 JSON 日志** + 轮转(20MB × 5),不再依赖 launchd 的 stdout 文件无限增长。
- **后台任务 supervisor**:余额刷新、日志清理、每日备份统一注册,
  失败会计数并保留 `last_error`,`/admin/tasks` 可查;退出时统一 cancel。
- **每日 `VACUUM INTO` 备份**,保留 7 份。
- 启动 `PRAGMA quick_check`,退出 `wal_checkpoint(TRUNCATE)`;`synchronous=NORMAL`。

### 隐私

- **请求/响应体默认不落库**(`GATEWAY_LOG_BODIES=0`)。开启后会先递归脱敏
  (api_key/authorization/cookie/password/secret/token、data: base64 图片)再截断存储。
- 日志清理覆盖 `request_logs`、`requests`、`messages`、`conversations`、`usage_snapshots`,
  并按 ISO 时间在 Python 侧计算截止点(修正原来 `'T' > ' '` 导致的保留期偏移)。

### 正确性修复

- `conversations` 增加归属校验:任意 Key 不能再向他人会话追加消息(IDOR)。
- `auto_fallback` 默认关闭(旧库需手动关);追加模型受 hop 上限与白名单约束。
- 运行期依赖补 `cryptography`;`pyproject.toml` 补齐 build-system/打包配置,
  `static/admin.html` 随 wheel 安装,入口改为 `mgateway = gateway.__main__:main`。
- 删除 15 个含明文 SSH 口令/上游 Key 的旧运维脚本(归档在
  `/tmp/mgateway-legacy-scripts-20261127.tar.gz`,仓库内不再保留)。

### 决策引擎 Laya

- 新增 `laya/` 兼容服务(独立 launchd 服务 `com.yanmen.laya`,监听 `127.0.0.1:9100`):
  `GET /health`、`POST /v1/judge`、`POST /v1/guard`,支持 `x-api-key` 鉴权。
- `heuristic` 引擎(默认):22 条中英文签名规则 + noisy-OR,确定性、离线、guard 约 0.1–0.5ms;
  judge 支持 `choice`/`score`/`noul` 三种题型。
- 可选 `llm` 引擎(`LAYA_ENGINE=llm`)复用本机 Strata 模型,输出不合契约时降级并标注 `llm-fallback`。
- 网关侧:决策引擎连接改为 **write-only Key**(`laya_api_key_set`),`/admin/laya/health` 探活;
  护栏前置检测默认关闭,开启后注入样本 0.99 被 400 拦截、正常业务文本放行,引擎不可用 fail-open。
- 能力边界如实写入 `laya/README.md`(规则引擎,不是分类模型;存在改写/多语言绕过与误判)。

### 工程化

- `git init` + 首次提交;`.gitignore` 排除数据库/日志/密钥。
- `Dockerfile`、`docker-compose.yml`、`.github/workflows/ci.yml`、`Makefile`、
  `requirements.txt`(26 个精确锁定包)、`requirements-dev.txt`。
- 测试:gateway 94 passed + laya 94 passed(新增 27 个网关用例:加密落库、CSRF、预算预留、
  指标、任务、会话归属、cache 计价、出站策略等)。

### 升级注意

1. 首次启动会自动迁移密钥(会加密凭据、重算 Key 哈希),**建议先备份 `data/gateway.db`**。
2. 迁移后请保管好 `data/.master.key`(或显式设置 `GATEWAY_MASTER_KEY`),丢失将无法解密上游凭据。
3. 旧库的 `auto_fallback` 仍为 true,需在控制台关闭。
4. 控制台写操作现在需要 CSRF cookie:直接用 curl 调 `/admin` 写接口时不会校验(无 cookie),
   但浏览器会话必须带 `X-CSRF-Token`(控制台已自动处理)。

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
