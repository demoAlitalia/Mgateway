# YanMen / MGateway 双版本比对与 v4.0 演进建议

> 比对对象
> - **A = 2.4.0**(本机 `/Users/michael_lu/WorkSpace/Code/MGateway`,即当前线上运行版本)
> - **B = 3.1.0**(`yanmen-mgateway-v3.1.0-20261130.tar.gz`,来源 `/home/zcha-2026/MGateway` @ cube-f018)
>
> 方法:两版源码逐模块 diff + 对 B 的 9 轮演进文档交叉验证 + 在隔离 venv 中实际运行 B 的测试
> (B:**115 passed / 50.6s**;A:gateway **94 passed** + laya **94 passed**)。所有结论均带 `文件:行号` 证据。

---

## 0. 结论摘要(TL;DR)

1. **两者同源分叉,不是版本迭代**。共同祖先都是 v2.x;B 沿"运行时 / 规模化 / 运维"演进了 9 轮(53 项),A 沿"安全 / 数据 / 交付"硬化了两批。
2. **B 的运行时长板**:上下文预算(context_budget)、Redis 共享状态、批量日志、tiktoken、emb/guard 缓存、local/cloud 类别、熔断+瞬态探针、Prometheus/Grafana 整套资产、按 Key 对账与 CSV 导出。
3. **A 的安全长板**:凭据 AES-256-GCM 加密、API Key 全量 HMAC+pepper、CSRF/审计/安全头、预算**原子预留**、cache token 分档计价、流式断连/空流/in-band error 的正确语义、4xx 停止回退、状态码遮蔽、CI/Docker/wheel。
4. **最关键的发现**:B 在计费与流式错误语义上**相对 A 是倒退**(预算非原子、无 cache 分档、断连记 success、上游错误事件被吞、401 原样透传);A 在运行时能力上**相对 B 缺失**(无共享状态、无上下文预算、无批量日志、无精确分词)。
5. **v4.0 建议**:以 A 为安全与交付基线,**移植 B 的 8 项运行时能力**,并把 Laya 从"规则引擎"升级为"真实模型 + 规则快路径"双引擎。不要整包合并任一版本。

---

## 1. 血统与定位

| 维度 | A(2.4.0) | B(3.1.0) |
|---|---|---|
| 构建信息 | 本机 macOS,launchd | `SOURCE_INFO.txt`:`cube-f018` / `192.168.123.89` / user `zcha-2026`,systemd |
| 版本叙事 | 2.3.0 修复 P0 → 2.4.0 安全+可观测 | v2.4→v3.1 共 **9 轮、53 项**优化(README 有完整清单) |
| 测试 | 94(gateway)+ 94(laya) | 115(单套) |
| 运行时依赖 | fastapi/uvicorn/httpx/pydantic/pyyaml/cryptography | 再加 **redis / psycopg / tiktoken / opentelemetry×3 / markdown** |
| 部署形态 | launchd(网关 + Laya)、Dockerfile、wheel、CI | systemd(`mgateway.service`)、`install.sh`、`bootstrap.py`、`smoke.sh`、监控 docker-compose |
| 数据后端 | SQLite(WAL) | SQLite **或 PostgreSQL**(`GATEWAY_DB_URL`)+ 迁移脚本 |
| 横向扩展 | **不支持**(限流/冷却进程内,文档明确单 worker) | Redis 共享限流/并发/熔断 + 后台任务选主 |
| 控制台 | `/admin` | `/ymconsole`(精确路径,`/admin` 页面 404;API 仍 `/admin/*`) |
| 决策引擎 | 自研 heuristic sidecar(规则,0.1–0.5ms) | **真实 `convaiinnovations/laya` 322M(GPU,10–19ms,647MB 权重)** |
| 安全模型 | AES-GCM 凭据加密 + HMAC Key + CSRF + 审计 + SSRF | Key `sha256[:16]`、凭据**明文落库**、无 CSRF/审计/SSRF |
| 演进重心 | 不丢钱、不泄露、可交付 | 不被打挂、能扩容、可观测 |

一句话:**A 是"能安全交付的单机网关",B 是"能被运维的多实例网关"。**

---

## 2. 能力矩阵

| 能力 | A 2.4.0 | B 3.1.0 | 结论 |
|---|---|---|---|
| 双协议转换 | 有(与 B 共享同一 convert.py,仅 11 行差异) | 有 | 平;**两边都无能力协商** |
| 流式增量 | ✅ 边读边发 + peek 首事件 | ✅ 同模式 | 平 |
| 流式断连 | ✅ `CancelledError`→`error: client disconnected` + shield 记账 | ❌ 断开仍记 success,可能跳过记账 | **A 胜** |
| 空流 / 200 无事件 | ✅ 视为上游失败并回退 | ❌ 当成功返回空回答 | **A 胜** |
| 上游 in-band error | ✅ 解析 `error` 事件→502 并补 `[DONE]`/`message_stop` | ❌ 解析器无 error 分支,静默丢弃 | **A 胜** |
| SSE 分帧 | ✅ CRLF 归一化 + 多行 data 合并 + 1MB 上限 | ❌ 逐行解析,多行 data 丢弃 | **A 胜** |
| Anthropic 流式 input_tokens | ✅ 用估算预置 | ❌ 恒为 0 | **A 胜** |
| 错误分类回退 | ✅ 4xx 直接 break;408/429/5xx 回退 | ⚠️ 不退第二把钥匙,但**仍继续下一个模型** | **A 胜** |
| 上游状态码遮蔽 | ✅ 401/403→502 | ❌ 原样透传 401 | **A 胜** |
| 尝试次数上限 | ✅ 常量 6 | ✅ 可配 `GATEWAY_MAX_ATTEMPTS` + `AUTO_FALLBACK_MAX` | B 更灵活 |
| auto_fallback | ✅ 默认关 + 白名单 + hop 上限 | ⚠️ 默认**开**,按类别排序追加 | A 更安全,B 更可用 |
| 凭据熔断 | ❌ 仅凭据冷却 | ✅ provider 级(5 次/30s)+ 瞬态探针 `_probe` | **B 胜**(但状态机有缺陷) |
| 退避抖动 | ❌ | ✅ 120ms→1s ±25% | **B 胜** |
| 限流 | 进程内滑窗 + TPM | 进程内 / **Redis Lua 原子** | **B 胜** |
| 按 Key 并发 | ❌(字段存在无执行) | ✅ 并发槽(流式占用到最后一字节) | **B 胜** |
| 共享状态降级 | — | ⚠️ Redis 故障→本地窗口**清零**(等于短时无限额) | 有坑,需重做 |
| 批量日志 | ❌ 每请求同步 2 写 | ✅ 有界队列 + 批量事务 + 读前 flush | **B 胜** |
| 精确分词 | ❌ 字符估算 | ✅ tiktoken(cl100k)+ 降级 | **B 胜** |
| 上下文预算 | ❌ | ✅ 三级裁剪 + 摘要缓存 + `X-Context-*` | **B 独有** |
| 结果缓存 | ❌ | ✅ embeddings TTL/LRU、guard TTL/LRU(只缓存答案) | **B 胜** |
| 类别(local/cloud) | ❌ | ✅ 自动推断 + 过滤 + 兜底偏好 + 分类统计 | **B 独有** |
| 成本口径 | ✅ cache 三档 + reasoning + 1e-8 舍入 | ❌ 仅 prompt/completion,float 直加 | **A 胜** |
| 预算控制 | ✅ **原子预留** `reserved` | ❌ 先查后扣,可并发穿透 | **A 胜** |
| 凭据静态加密 | ✅ AES-256-GCM + 主密钥文件 0600 | ❌ 明文 `api_key`/`cookie` | **A 胜** |
| API Key 存储 | ✅ HMAC-SHA256(pepper) 64 位 + preview | ❌ `sha256[:16]` + 明文列 | **A 胜** |
| 管理面防护 | ✅ CSRF 双提交 + Origin + 审计表 + 安全头 + 密钥不回显 | ❌ 无 CSRF/审计;`laya_api_key` 明文回显 | **A 胜** |
| SSRF 防护 | ✅ 元数据恒拒 + 私网可配 + 禁重定向 | ❌ 任意 `api_base` 可探测内网 | **A 胜** |
| 幂等 / 健康 | ✅ `/healthz`+`/readyz`+quick_check+checkpoint | ✅ `/health` 带 DB 拨测 + uptime | 平(各有所长) |
| 指标 | 请求/上游/流式中断/在途/任务失败 | 请求/路径/**histogram**/队列/熔断/Redis/DB gauge | 各有取舍,见 §5.5 |
| 追踪 | ❌ | ⚠️ 有 span,**未接 traceparent/未 set_tracer_provider** | B 领先但未落地 |
| 监控资产 | ❌ 无 yml/看板 | ✅ Prometheus + Grafana 17 面板 + 9 告警(无 Alertmanager) | **B 胜** |
| 对账 | 按 Key 用量 | ✅ 逐条 records + CSV 导出 + `model_id:path` 修复 | **B 胜** |
| 上下文/协议文档 | `/docs` 默认关 | `/apidoc` + `/apidoc.md` + `/docs` 全开 | B 更友好,A 更安全 |
| 交付 | wheel(含 static)+Docker+CI+Makefile+CHANGELOG | install.sh + systemd + smoke.sh | **A 胜**(可移植性) |
| 决策引擎 | 规则引擎(离线、快、无 GPU) | **真实 322M 模型**(GPU) | **B 胜**(能力),A 胜(可运维性) |

---

## 3. B(3.1.0)真正值得拿的 8 项

### 3.1 上下文预算 `context_budget.py`(最值得学)

**做什么**:从上游 `/v1/models` 读真实窗口,按 `limit - reserve` 做预算;三级阶梯裁剪:
① 旧 tool 结果占位(`_trim_tool_results:115-128`)→ ② 可选摘要(按段落 SHA-256 缓存 1800s,`:288-309`)→ ③ 丢弃最旧"消息单元"(assistant tool_calls + 其 tool 结果作为整体,`:131-151`)。

**为什么强**:长会话必然超窗,粗暴截断会破坏 tool 配对;这套阶梯把"信息损失"与"成本"分开,并用 `X-Context-Limit/Used/Trimmed/Summarized` 把决策暴露给调用方(`:233-243`)。

**必须先修的 3 个缺陷**(否则不要上生产):

| 缺陷 | 证据 | 后果 | 修法 |
|---|---|---|---|
| 窗口发现用同步 `urllib.urlopen(timeout=3)` 跑在 async 路径 | `context_budget.py:77`,`api.py:240` | 单次可阻塞事件循环 3s | 改 async httpx / `to_thread` + 后台刷新 |
| `max_tokens<8` 一律放大到 `min(16384, room)` | `:260-272` | `max_tokens=4` 变成 16384,费用放大数千倍 | 仅在"确实装不下"时改写,并回 `X-Context-Min-Output` |
| 丢单元会留下**孤儿 tool 消息** | `:141-145` | 上游 400 → 触发整链重放 | 丢弃时保证 `tool_call_id` 与 `tool_use` 同生共死 |

### 3.2 Redis 共享状态 `shared_state.py`

三态门面(`bool | None`)+ Lua 原子脚本:RPM 用 ZSET 滑窗、TPM 用令牌桶、按 Key 并发槽、provider 熔断、后台任务租约(`:38-116`, `:196-222`)。Redis 不可用时逐调用降级并计 `gateway_state_backend_errors_total`。

**注意**:它的"降级"实际是"清零"(Redis 正常时本地不记账),一次抖动会让全局限额失效一个完整窗口。移植时必须**本地镜像 + Redis 判定**,或降级时保守拒绝。

### 3.3 批量日志 `log_writer.py`

有界队列(5000)+ 50 条/100ms 批提交 + `to_thread` 落库 + **读接口先 flush**(读己之写)+ 队列满丢弃并计数。这是把"日志不阻塞流量"做对的标准骨架;需补 shutdown flush 与失败重试队列。

### 3.4 精确分词 `tokenizer.py`

tiktoken(cl100k_base)+ 失败一次即降级 + 可开关;`count_request` 把 **tools schema** 计入(`:84-107`)。比 A 的纯字符估算准确得多。需补:按模型选 encoding、失败可重试、`estimated=true` 标志。

### 3.5 结果缓存 `emb_cache.py` / `guard_cache.py`

- embeddings:键含 model/inputs/dimensions/format,TTL 300s/LRU 256,命中返回 `X-Cache: HIT` 且 cost=0。
- guard:**只缓存"答案"不缓存"结论"**,阈值每次从 DB 读并重新比较(`api.py:187-190`)——改阈值立即生效,这是全项目最漂亮的一个设计决定。

### 3.6 类别体系 `categories.py`

`local`/`cloud` 两档,按 `api_base` 自动推断、模型可覆盖;贯通 `/v1/models?category=`、概览、统计、**自动兜底排序**(`local_first`/`cloud_first`)、路由规则条件 `model_category`。直接回答"本地优先、云端兜底"和"哪些模型不出网"。

### 3.7 熔断 + 瞬态探针 + 退避抖动

`breaker.py`(provider 级 5 次/30s)+ `providers._probe`(仅瞬态冷却可探,401/429 严格不探,`providers.py:272-312`)+ 指数退避 ±25% 抖动(`upstream.py:82-94`)。

**但状态机要重写**:无 half-open、成功即闭合导致抖动、429/401 计入 provider 熔断会误伤健康 Key、维度应为 (provider, model)。

### 3.8 监控资产 + 对账能力

- `deploy/observability/`:Prometheus(15s/15d)+ Grafana 17 面板 + 9 条告警,**可一键起**;缺 Alertmanager(规则只变红不通知)、`HighLatencyP95>5s` 口径会常态误报。
- `/admin/keys/{id}/records` + `export.csv`(UTF-8 BOM)+ `PATCH/DELETE /admin/models/{model_id:path}`(修复含 `/` 的模型 id)。

---

## 4. A(2.4.0)必须保住并反向输出的 7 项

1. **凭据加密与 Key 哈希**(`crypto.py`、`security.py:24-45`):AES-256-GCM + 主密钥 0600、HMAC-SHA256+pepper 64 位、迁移时自动重算。B 全缺,是**最高危差距**。
2. **预算原子预留**(`security.py:142-157`、`observability.py:109-117`):条件 UPDATE 预留,并发不再穿透。B 是先查后扣,且无 `reserved` 列。
3. **cache token 分档计价**(`normalize.py:45-63`、`providers.py:408-438`):cache_read / cache_creation / reasoning + 1e-8 舍入。B 完全没有,Anthropic 缓存命中会数倍少计。
4. **流式边界语义**(`api.py:591-655`):断连记 `error: client disconnected` 且 shield 记账、空流当失败、in-band error 转 502 并补终止符、SSE 多行/CRLF 合规。
5. **状态码遮蔽 + 4xx 停止回退**(`api.py:76-88`):上游 401/403→502,4xx 不重放全链。
6. **管理面安全**(`server.py` 中间件、`admin_audit`):CSRF 双提交 + Origin + 审计 + 安全头 + `/docs` 默认关 + 密钥只回显 `_set`。
7. **交付与工程化**:hatchling wheel(static 入包)、Dockerfile/compose、CI、Makefile、CHANGELOG、任务 supervisor + 每日 `VACUUM INTO` 备份 + 日志轮转。

---

## 5. 同题不同解:五个关键分歧

### 5.1 流式"提交点"一致,但边界处理分高低

两版都用"先取首事件 → 成功才返回 StreamingResponse"解决"可回退 vs 不缓冲"。差异全在**异常路径**:

| 场景 | A | B |
|---|---|---|
| 客户端断开 | 记 error + 屏蔽取消记账 | 记 success,可能跳过记账 |
| 200 无事件 | 视为失败回退 | 返回空回答 |
| 流内 `error` 事件 | 转协议错误 + `[DONE]`/`message_stop` | 静默丢弃,像正常结束 |
| 多行 `data:` | 按规范合并 | 丢弃 |

**结论**:A 的异常语义是"会计口径正确"的基础,不能丢。

### 5.2 状态放哪里

- A:限流/冷却全进程内,文档明确单 worker —— **简单但不可扩**。
- B:Redis 可选共享,三态降级 —— **方向正确,降级语义错误**(清零即无限额)。

**v4 结论**:抽 `state` 门面,保留三态返回;**降级必须本地镜像记账**,并让预算也参与 Redis 原子(pre-check + reserve 同一脚本)。

### 5.3 熔断 vs 凭据冷却

B 的 provider 熔断与凭据冷却**互相否定**:熔断检查在选凭据之前,熔断一开,`_probe` 恢复路径走不到;429/401 又会被计入 provider 级失败而误伤健康 Key。

**v4 结论**:熔断维度降到 (provider, model),429/401 不计入;half-open 单探针;成功需连续 K 次才闭合;熔断与 `_probe` 的优先级要显式定义。

### 5.4 成本口径

A:`(prompt - cache_read) * in + cache_read * cr + cache_creation * cw + completion * out`,四舍五入 1e-8。
B:`prompt * in + completion * out`,float 直加。

**v4 结论**:以 A 为准,再把 B 的 tiktoken 用于"A 的估算回退",并在 `request_logs` 增加 `estimated` 与 `usage_source`(upstream/tokenizer/estimate)字段。

### 5.5 指标:两套都不完整

- A 有:上游耗时、流式中断、在途、任务失败、四维标签;缺 histogram 桶与路径分组。
- B 有:histogram(可算 P95)、路径白名单防基数、队列/熔断/Redis/DB gauge;丢了上游耗时、流式中断、在途、任务失败。

**v4 结论**:并集 + 修 B 的 `/metrics` 在 DB 挂掉时 500 的问题(降级只出进程内指标)+ Alertmanager + 把 `HighLatencyP95` 拆成 upstream 与首字节两个口径。

### 5.6 Laya:规则 vs 模型

- A:heuristic 规则(22 条签名),离线、0.1–0.5ms、可解释,但**易被改写/多语言绕过**,`noul` 非校准概率。
- B:真实 322M 多语言模型(GPU,10–19ms),能力明显更强,但绑定 GPU 与权重分发。

**v4 结论**:不要二选一,做**双引擎 + 分级判定**:
1. 快路径 heuristic 给出"明显安全/明显攻击"两端的确定性判定(占多数流量,0 成本);
2. 中间不确定带(如 0.2–0.8)交给真实模型;
3. 两者结果统一为 `{score, engine, confidence_band}`,并记录引擎来源以支持校准;
4. 提供离线标注回流(`/admin/laya/samples`)做阈值校准。

---

## 6. 两边共同短板(合并后仍需补)

| 短板 | 证据 | 影响 |
|---|---|---|
| **协议保真** | 两版 `convert.py` 仅差 11 行;都不支持 `response_format`、`thinking/cache_control` 透传、同协议直通 | JSON 模式/扩展思考静默失效 |
| **无能力协商** | 无 capability 矩阵、无降级声明 | 客户端无法知道"哪些参数被丢了" |
| **SSE 心跳** | 两版都没有 `: ping` | 长思考模型经代理易断 |
| **管理面仍 Basic** | A 加了 CSRF,但凭据仍是 Basic;B 连 CSRF 都没有 | 口令爆破/会话窃取面 |
| **无多租户** | 两边都是"单管理员 + Key 列表" | 无法做团队/项目隔离与配额 |
| **无 schema 迁移框架** | A 用 `schema_meta`+ALTER;B 用 ALTER + PG DDL | 升级不可回滚、无版本审计 |
| **无压测/混沌** | 两边测试都是功能级 | 容量与故障恢复无数据 |
| **控制台单体** | A 1601 行 / B 更大,均无构建与类型检查 | 维护成本持续上升 |
| **无客户端 SDK** | 只有 HTTP 文档 | 接入摩擦 |

---

## 7. v4.0 建议(下一版)

### 7.1 基线决策(ADR)

| ADR | 决策 | 理由 |
|---|---|---|
| ADR-1 | **以 A 2.4.0 为骨架**,B 的模块按"能力"移植,不做整包合并 | A 的安全/计费/交付不可退;B 的流式与计费语义要修 |
| ADR-2 | 状态层抽 `state/` 门面,三态返回;**本地镜像 + Redis 判定**,预算进同一 Lua | 避免 B 的"降级清零";预算与限额同源 |
| ADR-3 | 数据层 SQLite 默认 + PG 可选,但用**显式 SQL 构造器**,不用正则改 SQL;金额列 `NUMERIC(18,6)` | 修 B 的 `?`→`%s` 破坏字面量、float 聚合漂移 |
| ADR-4 | 熔断重写:closed→open→half-open(单探针),维度 (provider, model),401/429 不计入 | 修 B 的误伤与抖动 |
| ADR-5 | 采纳 context_budget,但先修 3 缺陷;窗口按 provider 发现而非固定本机地址 | 否则会放大费用/产生孤儿 tool |
| ADR-6 | Laya 双引擎 + 分级判定 + 校准回流 | 兼顾延迟、成本、准确率 |
| ADR-7 | 协议层引入 capability 矩阵 + `X-Gateway-Downgrades`;同协议直通 | 让"丢了什么"可见 |
| ADR-8 | 可观测合并:OTel 真贯通(`set_tracer_provider` + `traceparent` + `ParentBased`)+ 并集指标 + Alertmanager | B 的 span 目前是"单机打印" |

### 7.2 能力合并清单(按优先级)

| P | 能力 | 来源 | 预估 | 验收 |
|---|---|---|---|---|
| P0 | 移植 batch log_writer(含 shutdown flush、失败重试) | B | 2.5d | 压测下日志 0 丢失;退出不丢批 |
| P0 | tiktoken 分词 + `estimated/usage_source` 标志 | B | 1.5d | 无 usage 时估算误差 <10% |
| P0 | guard 缓存(只缓存答案)+ emb 缓存 | B | 1.5d | 阈值变更即时生效;命中率可算 |
| P0 | 契约测试:两版行为对齐(流式边界/计费/状态码) | A+B | 2d | 20 个回归用例覆盖 5.1 表 |
| P1 | state 门面(Redis)+ 本地镜像降级 + 预算原子 | B 思路 + A 预算 | 4d | 拔 Redis 30s,限额仍生效;多实例限额一致 |
| P1 | 熔断重写(half-open/维度/不计 401·429) | B 基础 | 3d | 部分故障下不抖动;健康 Key 不被误伤 |
| P1 | context_budget(修 3 缺陷 + 按 provider 发现) | B | 4d | 超窗请求 0 个 400;tool 配对不破坏 |
| P1 | 类别体系 local/cloud + 兜底偏好 + 分类统计 | B | 2d | `/v1/models?category=` 与统计正确 |
| P1 | 对账 records/CSV + `model_id:path` | B | 2d | 含 `/` 的模型可改删;CSV 可对账 |
| P2 | OTel 真贯通 + trace_id 入 request_logs | B + 修 | 3d | 一次请求可在 Jaeger 串起网关与上游 |
| P2 | PG 后端(显式构造器)+ 迁移脚本(备份/校验/回退) | B 修 | 5d | 双后端测试全绿;迁移可回滚 |
| P2 | 监控资产 + Alertmanager + 告警口径修正 | B 修 | 2d | 告警能送达;P95 不误报 |
| P2 | 控制台拆模块 + 类型检查 + 虚拟滚动 | B 部分 | 6d | 首屏 <1s;无 innerHTML 直插 |

### 7.3 性能与容量目标(建议写进 SLO)

| 指标 | 目标 | 测量方式 |
|---|---|---|
| 网关自身开销(非流式) | p95 < 5ms | `gateway_request_duration - upstream_duration` |
| 流式首字节 | p95 < 800ms(不含上游) | 网关侧首字节直方图 |
| 单实例吞吐 | 300 rps 非流式 / 200 并发 SSE | k6,SQLite + 批量日志 |
| 故障恢复 | Redis 挂 30s 限额不失效;DB 挂 `/readyz` 503 且 `/metrics` 仍可抓 | 混沌脚本 |
| 日志可靠性 | 进程内队列 0 丢弃(正常负载);SIGTERM 不丢批 | 注入测试 |
| 计费准确性 | 与上游 usage 对账误差 <0.5%(有 usage 时 0) | 日对账任务 |

### 7.4 12 周路线图

| 阶段 | 内容 | 验收 |
|---|---|---|
| 第 1-2 周 | 契约测试先行(锁定 A 的流式/计费/状态码语义);批量日志 + tiktoken + 缓存 | B 的能力接入后,A 的 20 条语义测试仍全绿 |
| 第 3-5 周 | state 门面(Redis)+ 预算原子 + 熔断重写 + 限流统一 | 双实例压测限额一致;拔 Redis 无放大 |
| 第 6-8 周 | context_budget + 类别体系 + 对账/CSV + Laya 双引擎 | 超窗 0 报错;本地优先兜底生效;Laya 分流比例可配 |
| 第 9-10 周 | OTel 贯通 + 指标并集 + 监控告警资产 | trace 跨网关与上游;告警送达 |
| 第 11-12 周 | PG 后端 + 迁移演练 + 压测/混沌 + 发布流程 | 迁移可回滚;SLO 达标;灰度可回退 |

### 7.5 不建议做的事

- **不要**把 B 的计费/流式语义直接搬过来(会重新引入已修好的问题)。
- **不要**同时长期维护 SQLite 与 PG 两套 DDL 手写脚本(用构造器 + 单一 schema 源)。
- **不要**为"多实例"牺牲单机可用性:Redis 必须可选,且降级不能放宽限额。
- **不要**让 Laya 双引擎长期两套响应格式(统一契约 + `engine` 字段)。
- **不要**为了指标基数把 `model`/`provider` 标签全删(应按 `group_path` 白名单 + 关键维度保留)。

---

## 8. 附:证据与复现

```bash
# 解包
tar -xzf yanmen-mgateway-v3.1.0-20261130.tar.gz -C mgateway-v3.1.0

# B 的测试(隔离 venv,已跑通)
python3 -m venv /tmp/v31venv
/tmp/v31venv/bin/pip install -r mgateway-v3.1.0/MGateway/requirements.txt \
  pytest pytest-asyncio 'fakeredis[lua]'
cd mgateway-v3.1.0/MGateway && TIKTOKEN_CACHE_DIR=/tmp/tk_cache \
  /tmp/v31venv/bin/python -m pytest tests -q     # 115 passed in 50.64s

# A 的测试
cd MGateway && .venv/bin/python -m pytest tests -q       # 94 passed
               .venv/bin/python -m pytest laya/tests -q  # 94 passed

# 关键能力存在性
grep -ri "csrf|admin_audit|AESGCM|hmac" mgateway-v3.1.0/MGateway/gateway/   # 无命中
grep -n "reserved|key_preview" mgateway-v3.1.0/MGateway/gateway/*.py          # 无命中
```

模块规模对比(含 protocols):**A gateway 6,271 行 / B gateway 7,701 行**;B 多出
`context_budget(342) / shared_state(292) / log_writer(150) / tracing(145) / tokenizer(107) / apidocs(93) / breaker(76) / emb_cache(74) / categories(68) / guard_cache(68)`,
A 多出 `crypto(102) / tasks(103) / logging_setup(65) / egress(72) / __main__(22)`。

Laya 的两种实现形态差异极大:

| | A(2.4.0) | B(3.1.0) |
|---|---|---|
| 形态 | 自研规则引擎 `engine.py`(1,512 行)+ HTTP 层 404 行 | 真实模型薄封装 `server.py` 295 行 + `install.py` 170 行 |
| 能力来源 | 22 条中英文签名规则 + noisy-OR | `convaiinnovations/laya` 322M multilingual,GPU 单次前向 |
| 依赖 | 无(GPU/权重都不需要) | GPU + 647MB 权重(ModelScope),`checkpoint/` 为软链 |
| 延迟 | guard 0.1–0.5ms,judge ~6ms | judge 10–19ms,guard ~14ms,冷启动 2.9s |
| 可解释性 | 高(命中哪条规则可知) | 低(模型打分) |
| 可运维性 | 高(纯 Python,无 GPU) | 中(需权重分发与 `laya.service`) |
| 准确率 | 低(改写/多语言可绕) | 高(但未做阈值校准) |
