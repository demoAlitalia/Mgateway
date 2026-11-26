# YanMen 统一模型网关 · 优化建议与演进路线

> 审查时间:2026-11-26 · 版本:2.2.0(本机部署实例)
> 审查方式:三个并行审查代理逐行阅读 + 主代理独立复核 + 关键结论实测复现
> 说明:标注「实测」的条目已在本机部署实例上跑出数据;标注「代码」的为静态阅读确认;标注「推断」的需进一步验证

---

## 0. 结论摘要

**这个项目的功能完成度远高于代码规模给人的预期**(1 个进程、约 5 千行、66 个测试,已具备双协议互转、凭据池、路由改写、回退、成本核算、控制台)。但它的**质量分布极不均匀**:

- **协议转换层很扎实**:工具调用、图片、thinking、SSE 三类组合都有测试,这是最难写的部分,完成度最高。
- **请求管线层有硬伤**:流式是"假流式"、流式客户端不释放、系统提示注入会破坏工具链——这三条都在**每个请求的必经路径**上。
- **运维/安全层还停留在"能跑"**:默认 `admin/admin`、密钥明文落库、无指标、无优雅停机、无请求截止时间。
- **产品体验层偏"演示品"**:控制台连不上后端会**自动切到内置演示数据**,用户以为配置成功了,其实写进了浏览器内存——这正是本次"加了供应商却失败"的体验根源之一。

**如果只做三件事**(约 7 小时),收益最大:

| 顺序 | 动作 | 位置 | 收益 |
|---|---|---|---|
| 1 | 流式改为边读边发 | `gateway/api.py:418-420` | TTFT 从"整段生成完"降到"首帧到达"(实测 1.68s → 0.4s 级) |
| 2 | 流式路径关闭 AsyncClient + 改共享连接池 | `gateway/api.py:473-482`、`upstream.py:23-27` | 消除 FD/连接泄漏,去掉每请求 TLS 握手 |
| 3 | `_inject_prompts` 改为原地改 `NMessage` | `gateway/api.py:70-78` | 修复"启用系统提示后工具调用/图片请求全挂" |

---

## 0.1 已落地(2026-11-26,2.3.0)

第一批"止血 + 演进起步"已完成并通过 83 个测试,详见 `CHANGELOG.md`:

| 项 | 状态 | 实测/说明 |
|---|---|---|
| P0-1 流式整体缓冲 | ✅ | 首帧 1.679s → 0.264s;真实上游每 ~50ms 一帧 |
| P0-2 流式 client 泄漏 | ✅ | 改进程级共享连接池(200/50),流式 `finally` 带 shield 收尾 |
| P0-3 提示注入破坏工具链 | ✅ | 原地合并 `NMessage`,新增 3 个单测 |
| P0-4 流式错误被当成功 | ✅ | 解析 `error` 事件,日志记 `status=error`,补 `[DONE]`/`message_stop` |
| P0-5 默认 admin/admin | ✅ | 启动校验拒绝默认/弱口令;默认监听回环 |
| P0-6 明文密钥落库 | ⏳ | 未做(需迁移,下一步) |
| P1-1 auto_fallback 越权 | ✅ | 默认关闭 + hop 上限 + 白名单过滤 |
| P1-2 回退不分错误类型 | ✅ | 仅 408/409/425/429/5xx 回退,全链上限 6 次 |
| P1-3 无请求总超时 | ✅ | `GATEWAY_REQUEST_DEADLINE` 默认 120s |
| P1-4 凭据重复尝试 | ✅ | 确定性顺序 + 排除集,每凭据每请求一次 |
| P1-5 SSE 分帧 | ✅ | CRLF 归一化 + 多行 data + 1MB 上限 |
| P1-6 状态码映射 | ✅ | 上游 401/403 → 502,429 带 `Retry-After` |
| P1-8 Anthropic usage | ✅ | `message_start` 用估算播种 |
| P1-10 请求体无上限 | ✅ | 默认 10MB,超限 413 |
| P1-17/P1-19 停机与健康 | ✅ | 优雅退出 30s + `stop.sh` bootout + `/healthz`、`/readyz` |
| 安全头 | ✅ | CSP / XFO / nosniff / Referrer-Policy |
| 控制台演示模式 | ✅ | 已彻底移除(本次显式要求) |

下一批(按风险排序):明文密钥迁移(P0-6)、管理面 CSRF/会话、Prometheus 指标与 JSON 日志、
预算原子预留与 cache token 计价、SSE 心跳、控制台拆模块。

---

## 0.2 第二批落地(2026-11-27,2.4.0)

| 项 | 状态 | 说明 |
|---|---|---|
| P0-6 明文密钥 | ✅ | HMAC 全哈希 + AES-256-GCM 凭据加密 + 700/600 权限 + 自动迁移 |
| P1-11 SSRF/出站 | ✅ | 只允许 http(s)、元数据地址恒拒、私网可配(`GATEWAY_ALLOW_PRIVATE_UPSTREAMS`)、禁重定向 |
| P1-12 日志隐私 | ✅ | 默认不存 body,开启后递归脱敏;清理覆盖全部表并修正时间比较 |
| P1-13 预算原子预留 | ✅ | 预留/结算,并发不再超额 |
| P1-14 cache 计价 | ✅ | 三档单价 + 四舍五入到 1e-8 |
| P1-15 管理面加固 | ✅ | CSRF 双提交 + Origin 校验 + 审计表 + 安全头 + 密钥不回显 |
| P1-20 指标/日志/request id | ✅ | `/metrics` + JSON 日志 + 上下文传递 + 上游透传 |
| P1-21 日志轮转 | ✅ | RotatingFileHandler 20MB×5 + 每日备份 |
| P1-22 任务 supervisor | ✅ | `/admin/tasks`,失败计数与退避 |
| P1-23 打包 | ✅ | hatchling wheel(含 static)、Dockerfile、CI、Makefile、锁定依赖 |
| P2 仓库卫生 | ✅ | git init、.gitignore、删除 15 个含口令旧脚本 |
| P2 会话 IDOR | ✅ | 会话归属校验 |
| 决策引擎 Laya | ✅ | `laya/` sidecar 已部署(:9100,launchd),网关已接入并实测 judge/guard/护栏拦截 |

剩余：出站地址策略细化、按 Key 并发上限、SSE 心跳、控制台拆模块与类型检查、
真实 Laya(或官方二进制)接入后的能力校准。

---

## 1. 现状评估

| 维度 | 评分 | 依据 |
|---|---|---|
| 协议转换(OpenAI ⇄ Anthropic) | ★★★★☆ | 消息/工具/图片/thinking/SSE 双向都实现了;缺口在参数保真(见 P1-7) |
| 路由与回退 | ★★★☆☆ | 有序规则 + 回退链 + 凭据池设计正确;但回退策略不分错误类型、auto_fallback 无边界 |
| 鉴权与治理 | ★★☆☆☆ | 有 Key/限流/预算/白名单骨架;但预算非原子、限流进程内、密钥明文 |
| 可观测性 | ★★☆☆☆ | 请求级日志很完整(含 body/路由轨迹);但无指标、无 request id 贯穿、无告警 |
| 数据层 | ★★☆☆☆ | SQLite + WAL 单机可用;但同步调用阻塞事件循环、每请求 4 个写事务、无迁移框架 |
| 运维成熟度 | ★☆☆☆☆ | 无优雅停机、无日志轮转、无健康/就绪分离、无备份校验 |
| 交付形态 | ★☆☆☆☆ | 只有 zip 分发;entry point 损坏、static 不入包、依赖无锁 |
| 测试 | ★★★☆☆ | 66 个用例覆盖 happy path 与协议矩阵;并发/取消/超时/安全路径全缺 |
| 前端控制台 | ★★★☆☆ | 功能完整、视觉成熟;147KB 单文件、无构建、Basic 凭据进 sessionStorage |

---

## 2. 已复现的关键证据

审查不只读代码,以下结论在本机实例上跑出过数据:

### 证据 1:流式是"假流式"(P0-1)

mock 上游每 **0.4s** 推一帧、共 4 帧(理想首帧 ≈0.4s),经网关后用 httpx 逐行打时间戳:

```
响应头到达: 0.058s
   1.678s  ''
   1.679s  'tok0 '
   1.679s  'tok1 '
   1.679s  'tok2 '
   1.679s  'tok3 '
   1.679s  '[DONE]'
```

**所有帧在 1.679s 同时到达** = 上游全部生成完毕才转发。原因:`gateway/api.py:417-420` 先把整个上游流抽干进 `events` 列表,再逐个 `yield`:

```python
events = [first]
if first is not None:
    events.extend([e async for e in agen])   # ← 抽干
for ev in events:                            # ← 才开始发
```

后果:TTFT = 总生成时间;长回答全量堆积内存;客户端断开**无法取消上游**(钱照付);前置代理易 504。

### 证据 2:明文密钥落库 + 文件权限过宽(P0-5)

```
$ ls -ld data && ls -l data/gateway.db
drwxr-xr-x  data          ← 755
-rw-r--r--  data/gateway.db  ← 644

$ sqlite3 ...
('key_901dc278a0e346febbe8', 'sk-gateway-f89445968', 43, 16)
('key_3037fdbacd3c4f87ae59', 'sk-gateway-cc03219a1', 43, 16)
```

`api_keys` 同时存 `api_key_hash`(16 位)和**明文 `api_key`(43 位)**;`credentials.api_key`、`cookie` 同样明文。同机任意用户可直读。

### 证据 3:purge 的时间比较口径不一致(P2-3)

`now_iso()` 产生 `2026-11-26T01:00:00+00:00`,而 purge 用 SQLite `datetime('now','-N day')` 产生 `2026-11-26 08:00:00`。字符串比较时 `'T'(0x54) > ' '(0x20)`,实测:

```
同日更早的 ISO 记录被判定为过期(应为 1): 0
```

即**同日记录永远不会被判过期**,保留期实际比配置多出最多约 24 小时(偏保守,不会误删,但统计窗口同样偏移)。

### 证据 4:系统提示注入会丢弃工具链与图片(P0-3)

`_inject_prompts`(`api.py:70-78`)把消息降级成 `{"role","content"}` 字典往返,长度变化后用 `NMessage(role=..., content=...)` **整体重建**;同时 `sysprompts.py:24-27` 在已有 system 消息时"改内容但不改长度",而 `api.py:75` 只在 `len` 变化时才写回。两个 bug 叠加:

- 请求**带** system 消息 → 注入的治理提示被静默丢弃;
- 请求**不带** system 消息 → 注入生效,但 `tool_calls`/`tool_call_id`/`images`/`name` 全部丢失 → 工具调用在上游直接 400。

---

## 3. P0:上线阻断(建议本周内完成,约 20h)

| # | 问题 | 证据 | 影响 | 修复 | 工时 |
|---|---|---|---|---|---|
| P0-1 | 流式整体缓冲(实测) | `api.py:417-420` | TTFT=总时长;内存堆积;无法取消上游 | 改为 `async for ev in agen: yield`,首帧只做"提交前探测" | 2h |
| P0-2 | 流式成功路径不关闭 `AsyncClient`;每请求新建连接池 | `api.py:239,473-482`;`upstream.py:23-27` | FD/socket 泄漏;每请求一次 TLS 握手;无全局并发上限 | 进程级共享 client(lifespan 管理)+ `Limits(max_connections=200, max_keepalive_connections=50)`;流式 `finally` 用 `CancelScope(shield=True)` 收尾 | 3h |
| P0-3 | 注入系统提示破坏 tool_calls/images/tool_call_id;有 system 时注入被丢弃 | `api.py:70-78`;`sysprompts.py:24-27` | 启用治理功能后工具/多模态请求全挂 | 原地修改 `NMessage`:有 system 则前置拼接,无则 `insert(0, ...)`;补两条单测 | 2h |
| P0-4 | 上游流式中途报错被当成功:无 `error` 事件解析、`finally` 无条件记 `success` | `api.py:430-463`;`protocols/streaming.py:43-71` | 客户端拿到截断回答且认为成功(不重试);监控/计费失真 | parser 增加 `error` 事件 → `UpstreamError`;记账按真实结果写 `status/error`;错误分支补 `[DONE]`/`message_stop` | 4h |
| P0-5 | 默认 `admin/admin` + 默认监听 `0.0.0.0` + Basic 无失败锁定 | `config.py:27,33-34`;`security.py:95-110` | 管理面可被直接接管(可读全部 prompt、可改 api_base 外带上游 Key) | 未显式配置管理员凭据则拒绝启动;默认 `127.0.0.1`;登录失败限速/锁定;生产关闭 `/docs` | 4h |
| P0-6 | 明文密钥落库 + `data/` 755 + DB 644(实测) | `db.py:31-32,105,109` | 同机用户/备份/快照可直接盗用全部密钥 | `api_keys` 去明文列改 HMAC+全 64 位哈希;上游 Key 信封加密;`chmod 700/600`;立即轮换现有凭据 | 5h |

---

## 4. P1:生产可用性(两周内,约 60h)

### 4.1 请求管线

| # | 问题 | 证据 | 修复 |
|---|---|---|---|
| P1-1 | `auto_fallback` 把所有启用模型追加进链,**绕过 `max_fallback_hops` 与 `allowed_models`** | `api.py:221-228` | 追加前裁剪到 `1+max_hops` 且按 Key 白名单过滤;默认关闭 |
| P1-2 | 回退不区分错误:客户端 400/参数错误也全链重放(最坏 N×2 次上游调用 × 300s) | `api.py:300-304,398-402` | 只对 `{408,429,5xx}` 回退;4xx 直接返回;加 per-provider 熔断 |
| P1-3 | 无请求级总截止时间 | `config.py:41`;`api.py:239` | `asyncio.timeout(120)` 覆盖整条链;流式用"首字节 + 空闲"双超时 |
| P1-4 | 每模型只试 2 个凭据,且可能重复取同一条(400 不进冷却) | `api.py:267`;`providers.py:248-264` | 传入 `exclude` 集合按池快照顺序尝试;成功时不要无条件清冷却 |
| P1-5 | SSE 分帧:只按 `\n\n` 切 → CRLF 上游退化为全量缓冲;多行 `data:` 被丢弃;buffer 无上限 | `upstream.py:113-126`;`streaming.py:76-79` | 入口归一化 CRLF;合并多行 data;buffer 上限 1MB |
| P1-6 | 上游 401/403 原样透传给客户端,客户端误以为自己的网关 Key 失效;400 被改写成 502 | `api.py:366,499` | 增加状态码映射表:`{401,403}→502 api_error`、4xx 保持原义、429 带 `Retry-After` |
| P1-7 | 协议参数丢失/错位:temperature>1 不裁剪、stop 尾随空白、`response_format`/`n`/`developer` role/`thinking`/`top_k`/`cache_control`/beta 头 | `convert.py:239-318,325-405`;`upstream.py:30-37` | 引入 `proto_extras` 按源协议保存 + 目标协议白名单映射;不支持的显式记入 `trail`,不要静默丢弃 |
| P1-8 | Anthropic 流式 `message_start.input_tokens` 恒为 0 | `streaming.py:280-295` | 用本地估算播种 `renderer.prompt_tokens` |
| P1-9 | 每请求 13 条 SQL、4 个写事务,全部同步跑在事件循环线程 | `api.py:320-339`;`db.py:225-254` | 合并为单事务;写路径走单写队列/`to_thread`;读路径加短 TTL 缓存;`PRAGMA synchronous=NORMAL` |
| P1-10 | 请求体无大小限制;日志先全量 `json.dumps` 再截断 | `api.py:517`;`observability.py:48` | 中间件校验 `Content-Length`(默认 10MB,超限按协议返 413);只序列化截断后片段 |

### 4.2 安全与数据

| # | 问题 | 证据 | 修复 |
|---|---|---|---|
| P1-11 | 管理面 SSRF:可把 `api_base` 指向任意地址,`/check` 会带**真实上游 Key** 请求该地址;`probe_config.path` 可打内网路径 | `providers.py:389,445-446`;`usage_probe.py:163-181` | 出站 allowlist + 私网/链路本地/元数据网段阻断 + 响应大小上限;`check/usage` 走独立 egress |
| P1-12 | prompt/response 全文(最长 16KB/条)入库、不脱敏、默认 90 天 | `observability.py:38-51`;`config.py:38` | 默认只存元数据;body 记录改为显式开关 + 字段脱敏(剔除 key/cookie/图片 base64) |
| P1-13 | 预算检查与扣费非原子,并发可超额;`budget_duration` 字段存在但未实现 | `security.py:85-88`;`observability.py:71-75` | 原子预留 `UPDATE ... WHERE total_spend + reserved + ? <= max_budget`;实现周期重置 |
| P1-14 | 成本核算忽略 cache token(Anthropic 缓存命中长 prompt 会少计数倍);金额浮点累积漂移 | `providers.py:347-350` | `NUsage` 增加 cache 字段与分档单价;金额用整数微美元 |
| P1-15 | 管理面 CSRF/点击劫持面;Basic 凭据存 sessionStorage;`laya_api_key` 明文回填;无 CSP/XFO | `admin.html:749,801,1266`;`server.py:82-88` | 改 HttpOnly+SameSite 会话;加 CSRF+Origin 校验;CSP/`frame-ancestors 'none'`;密钥 write-only + last4 |
| P1-16 | 控制台连不上后端/未登录时**自动进入演示模式**,写操作只进内存 | `admin.html:837` | 改为显式按钮,失败只报错;演示模式加醒目横幅且禁用写操作 |

### 4.3 运维与交付

| # | 问题 | 证据 | 修复 |
|---|---|---|---|
| P1-17 | 无优雅停机:`stop.sh` kill 后 2s `-9`,launchd `KeepAlive` 又拉起;无 `--timeout-graceful-shutdown` | `deploy/stop.sh:12-15`;`com.yanmen.gateway.plist:16-17` | `launchctl bootout` + 轮询端口;uvicorn 30s 优雅退出;plist 加 `ExitTimeOut=45` |
| P1-18 | 无 WAL checkpoint/完整性校验;备份只拷主库会丢 WAL(实测主库 4KB vs WAL 745KB) | `db.py:212` | 启动 `quick_check` + 退出 `wal_checkpoint(TRUNCATE)`;每日 `VACUUM INTO` 校验备份 |
| P1-19 | `/health` 是静态 JSON;无 `/readyz`;`status.sh` 不校验状态码 | `server.py:78-80`;`deploy/status.sh:6` | 拆分 liveness/readiness(readiness 检查 DB+磁盘);脚本用 `curl -fsS` |
| P1-20 | 无 `/metrics`、无结构化日志、request id 不贯穿 | 全仓无 prometheus/logging | Prometheus 指标(RED/USE + 上游延迟/错误率/冷却)+ JSON 日志 + `contextvars` 贯穿;观测写失败降级不拖垮请求 |
| P1-21 | 日志文件无限增长;`request_logs` 无容量上限;删除不 VACUUM | `plist:20-23`;`observability.py:100-112` | newsyslog/轮转(7 天或 50MB);保留期"时间+容量"双上限;按月 `VACUUM INTO` |
| P1-22 | 后台任务裸 `except` 静默、`create_task` 未保存引用、多 worker 会重复执行 | `server.py:22-56,75-76` | supervisor 统一托管:`add_done_callback` + 失败指标 + 单实例租约 + `/admin/tasks` |
| P1-23 | 打包不可用:entry point 指向 FastAPI 实例、static 不在包内、依赖无锁 | `pyproject.toml:21-22` | hatchling + `force-include static`;`mgateway = "gateway.__main__:main"`;`uv.lock` + hash;Docker 镜像 |

---

## 5. P2:质量与长期健康(一个月内,约 40h)

- **仓库卫生**:无 git/`.gitignore`/CI/LICENSE;zip 里混入 24 个 `.pyc`、`.pytest_cache`、15 个含明文口令的旧运维脚本。建议 `git init` + gitleaks + 删除旧脚本(见第 7 节)。
- **测试盲区**(最关键):无并发、流式取消、请求超时、鉴权矩阵(禁用/过期/预算耗尽)、限流边界、成本精确性、优雅停机用例。`tests/conftest.py:225` 的 `TestClient` 没用 `with`,lifespan 从未被执行。
- **数据一致性**:`create_model` 用 `INSERT OR REPLACE` 会静默覆盖;`import_litellm` 用 Python `hash()` 生成 provider_id(重启后不稳定);多个多步写操作无事务。
- **多租户完整性**:`get_or_create_conversation` 不校验 `key_id`(`conversation.py:15-21`),任何 Key 可向他人会话追加消息。
- **前端可维护性**:147KB 单文件、45 处 `innerHTML`(目前 `esc()` 覆盖较好,未发现可直接利用的 XSS)、无构建/类型检查;`uiConfirm({html})` 是 raw sink,未来容易引入存储型 XSS。
- **文档漂移**:根 README 仍写"28 个用例"(实际 66)、仍描述旧服务器 systemd 部署、仍推荐默认 `admin/admin`。

---

## 6. 演进方向

### 6.1 三层架构演进

```
现在(单进程玩具级)          中期(单实例生产级)              长期(多实例平台级)
┌──────────────────┐      ┌──────────────────────┐      ┌────────────────────────┐
│ uvicorn 单进程    │      │ uvicorn + 共享 client │      │ 无状态网关 ×N           │
│ SQLite(WAL)      │ ───► │ SQLite + 单写队列      │ ───► │ Postgres + Redis        │
│ 内存限流/冷却     │      │ Prometheus + JSON log │      │ OTel + 集中限流/配额    │
│ 无指标/无停机     │      │ 优雅停机 + 就绪探针    │      │ K8s + 灰度 + 熔断       │
└──────────────────┘      └──────────────────────┘      └────────────────────────┘
```

**关键判断:现在不要急着加 `--workers`。** 限流窗口、凭据冷却、规则缓存、后台探测全在进程内(`ratelimit.py:1-4` 自己写明了 single-process by design),多 worker 会让限额变成 N 倍、后台任务重复执行。要多实例必须先外置状态,顺序是:**先修管线 → 再加可观测 → 再外置状态 → 最后才扩进程**。

### 6.2 五条演进主线

**主线 A:协议保真层(差异化护城河)**

当前转换是"尽力而为",参数丢失静默发生。演进方向不是"支持更多参数",而是**能力协商 + 显式降级**:

1. 建立 `Capability` 矩阵(模型 × 参数 × 支持度),每次转换产出 `downgrades: [...]` 写进 `trail` 和响应头 `X-Gateway-Downgrades`;
2. 补齐高价值能力:OpenAI `response_format`(结构化输出)、`n`、`developer` role;Anthropic `thinking`/`cache_control`/`top_k`/beta 头透传;
3. 同协议**直通**(parse → render 会丢信息,同协议应该只做校验与观测,不重建 payload);
4. 跟进新协议:OpenAI Responses API、Anthropic MCP/computer use;对无法映射的能力明确返回 400 而不是静默丢弃。

**主线 B:请求管线工程化**

一次请求现在的成本:13 条 SQL、4 个写事务、1 个新 TCP/TLS、无总超时、失败可放大到 N×2×300s。目标形态:

- 共享连接池 + 请求级 deadline + 错误分类(可重试/不可重试)+ per-provider 熔断;
- 写路径单写队列(批量提交),读路径 TTL 缓存;
- 流式端到端透传(含心跳、`[DONE]`/`message_stop` 收尾、断连即取消上游并记 `cancelled`)。

**主线 C:可观测性与成本治理**

网关的核心价值之一是"算得清"。当前成本口径有两个硬伤(忽略 cache token、浮点金额)。演进:

1. 指标:`gateway_requests_total{model,provider,status}`、`upstream_duration`、`credential_cooldown`、`inflight`、`cost_total`;
2. 成本:分档计价(normal/cache_read/cache_write/output)、整数微美元、按天/Key/模型/供应商对账报表;
3. SLO:可用性、p95 首 token、上游错误率、凭据可用率,以及对应的告警规则。

**主线 D:治理与多租户**

从"一个 admin 管所有 Key"演进到"组织/项目/成员"三层:

- 密钥不落明文(KMS/信封加密)、管理操作审计表、purge 需二次确认;
- 预算从"永久累计"改为"周期 + 原子预留 + 预警";
- 数据面与水印:请求日志默认只存元数据,敏感字段脱敏,租户隔离查询;
- 合规:数据驻留(哪个供应商能碰哪类数据)、内容护栏(Laya 已有雏形,但当前"有 system 消息就失效")。

**主线 E:交付与生态**

- 交付:优先 Docker 镜像(多阶段 + `uv sync --frozen` + 非 root + `/readyz` HEALTHCHECK),其次 wheel(`mgateway` CLI),zip 只作开发快照;
- 配置:`pydantic-settings` 校验 + fail-fast,管理台展示"值/来源/是否需重启";
- 生态:OpenAI/Anthropic SDK 兼容性测试矩阵、LiteLLM 配置导入、常见客户端(Claude Code、Cursor、Dify)接入清单。

### 6.3 明确不建议做的事

| 不建议 | 原因 |
|---|---|
| 直接 `uvicorn --workers 4` | 限流/冷却/规则缓存/后台任务全是进程内状态,会静默失效 |
| 立刻把 SQLite 换 Postgres | 单实例下 SQLite + WAL 足够;真瓶颈是"同步调用阻塞事件循环"和"每请求 4 个事务",换库不解决 |
| 重写协议转换层 | 这层是全项目质量最高的部分,应增量补能力矩阵,而不是推倒重来 |
| 给控制台引入完整前端框架 | 当前痛点是单文件可维护性与安全头,不是渲染性能;先拆模块 + 加 CSP 更划算 |
| 为"未来多租户"现在就上微服务 | 当前 5 千行单体能覆盖;过早拆分会把"网关"变成"分布式系统排障" |

---

## 7. 12 周路线图

| 阶段 | 目标 | 关键交付 | 验收标准 |
|---|---|---|---|
| **第 1-2 周** | 止血 | P0-1~P0-6;轮换全部明文凭据并删除 15 个旧脚本;`git init` + gitleaks;日志轮转 | 流式首帧 <1s(实测基线 1.68s);`kill -TERM` 30s 内自然退出;默认口令无法启动;仓库 0 明文凭据 |
| **第 3-5 周** | 管线与可观测 | P1-1~P1-10;`/metrics` + JSON 日志 + request id;liveness/readiness;后台任务 supervisor;配置校验 fail-fast | 单请求 SQL ≤4、事务 ≤1;p99 延迟可归因;仪表盘能看到上游错误率与凭据冷却 |
| **第 6-8 周** | 安全与数据治理 | P1-11~P1-16;密钥加密;CSRF/CSP;日志脱敏;预算原子预留 | 上线安全检查清单 18 项全绿;渗透用例(SSRF/CSRF/越权)全部拦截 |
| **第 9-12 周** | 交付与规模化准备 | Docker + wheel + CI(测试/扫描/构建);并发与混沌测试;k6 压测;SLO 告警 | 干净机器 5 分钟部署;500 并发无错误;kill -9 后自动恢复且数据一致;发布可 5 分钟回滚 |

**如果只做 1 周**:按第 0 节的"三件事"修管线(7h),再加 P0-5(默认口令)与 P0-6(明文密钥)。这五项覆盖了当前风险的大头,约 20 小时。

---

## 8. 附录:审查覆盖与方法

- **代码**:`gateway/` 全部 18 个模块、`static/admin.html`(1867 行)、`tests/`(1156 行)、`deploy/`(8 个文件)、`pyproject.toml`
- **动态**:本机实例(127.0.0.1:9000)在线探针;mock 慢速 SSE 上游做流式时序实测;SQLite 直查验证密钥与时间比较;`pytest tests/ -q`(66 passed)
- **依赖**:`importlib.metadata` 读取实际版本,OSV API 查询已知漏洞(当前精确版本无记录;真正的风险是无锁文件 + 无 CI 扫描)
- **未覆盖**:多实例/集群行为、真实供应商限流行为、长期运行(>7 天)的内存与磁盘趋势、浏览器端交互测试

> 本报告只做只读审查,未修改任何业务代码(唯一改动是此前修复 `admin_api.py` 新增凭据接口返回 `null` 的 bug)。
