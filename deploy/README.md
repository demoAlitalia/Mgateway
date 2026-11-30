# MGateway(YanMen 统一模型网关)本机部署说明

> 部署时间:2026-11-26 · 主机:本机 macOS(Apple M4 / arm64)· 运行状态:launchd 常驻服务,已开机自启

## 1. 部署概览

| 项目 | 值 |
|---|---|
| 项目根目录 | `/Users/michael_lu/WorkSpace/Code/MGateway` |
| 监听地址 | `127.0.0.1:9000`(默认仅本机可访问) |
| 管理控制台 | <http://127.0.0.1:9000/ymconsole> |
| 版本 | 4.0.0(2026-11-30 整合版,见 `CHANGELOG.md`) |
| 健康检查 | `/healthz`(存活)、`/readyz`(就绪,探 DB) |
| 指标 | `/metrics`(Prometheus,loopback 或 Basic 认证) |
| 后台任务 | `/admin/tasks`(余额刷新/日志清理/每日备份) |
| 自动备份 | `data/backups/gateway-*.db`(每日 `VACUUM INTO`,保留 7 份) |
| 服务名(launchd) | `com.yanmen.gateway` |
| 服务定义 | `~/Library/LaunchAgents/com.yanmen.gateway.plist` |
| 数据库 | `data/gateway.db`(SQLite WAL) |
| 运行日志 | `logs/gateway.log`、`logs/gateway.err.log` |
| Python 运行时 | `.venv`(Python 3.12.14) |
| 访问凭据 | 见 `deploy/CREDENTIALS.md` |

已通过验证:66 个单元测试全绿、`/health`、`/admin`、`/docs`、`/v1/models`、
`/v1/chat/completions`(OpenAI 协议)、`/v1/messages`(Anthropic 协议)端到端联通、
进程被 kill 后 launchd 自动拉起。

## 2. 目录结构

```
MGateway/
├── main.py                  # 入口(uvicorn gateway.server:app)
├── gateway/                 # 应用代码:api / admin_api / providers / routing / protocols ...
├── static/admin.html        # Web 控制台单页
├── tests/                   # 66 个测试用例
├── data/gateway.db          # 运行后生成的 SQLite 库
├── logs/                    # 服务日志
├── .venv/                   # 虚拟环境(依赖已装好)
└── deploy/                  # 本目录:部署脚本与配置
    ├── env.sh               # 环境变量(端口、DB、控制台账号密码)
    ├── start.sh             # 前台启动
    ├── stop.sh              # 停止(按端口)
    ├── restart.sh           # 重启(launchd kickstart)
    ├── status.sh            # 健康检查 + 端口 + 服务状态
    ├── install-service.sh   # 安装/刷新 LaunchAgent
    ├── uninstall-service.sh # 卸载 LaunchAgent
    ├── com.yanmen.gateway.plist
    ├── CREDENTIALS.md       # 控制台密码与 API Key(600 权限)
    └── README.md            # 本文件
```

## 3. 日常运维

```bash
cd /Users/michael_lu/WorkSpace/Code/MGateway

./deploy/status.sh      # /healthz + /readyz + 监听端口 + launchd 状态
./deploy/restart.sh     # 重启(服务安装后推荐用这个)
tail -f logs/gateway.err.log   # 实时日志(uvicorn 访问日志在 stdout)

# 临时前台运行(调试用,先 stop 再跑)
./deploy/stop.sh          # 对 launchd 服务执行 bootout,真正停止(不会再被拉起)
./deploy/start.sh
./deploy/install-service.sh   # 停止后要恢复开机自启,需重新安装服务
```

> `stop.sh` 现在走 `launchctl bootout` 并等待端口释放(最多 30s),不再 `kill -9`;
> uvicorn 以 `--timeout-graceful-shutdown 30` 退出,在途流式请求有机会收尾。

launchd 服务状态与自启:

```bash
launchctl print gui/$(id -u)/com.yanmen.gateway | head -20
launchctl kickstart -k gui/$(id -u)/com.yanmen.gateway   # 重启
./deploy/uninstall-service.sh                            # 取消开机自启
./deploy/install-service.sh                              # 重新安装自启
```

服务配置为 `RunAtLoad=true` + `KeepAlive=true`:登录后自动启动,进程崩溃或被杀 10 秒内自动拉起。

## 4. 接入真实模型供应商

新部署的库里没有任何上游供应商,因此调用生成接口会返回
`502 all upstream attempts failed: no upstream available`。在控制台加一个即可:

**方式 A —— 控制台**:<http://127.0.0.1:9000/ymconsole> → 「供应商与模型」→ 选预设 → 填 API Key → 保存。

**方式 B —— REST 一键接入预设**(自动建供应商 + 凭据 + 带价格的模型):

```bash
PW='见 deploy/CREDENTIALS.md'
curl -sS -X POST http://127.0.0.1:9000/ymconsole/providers/from-preset \
  -u "admin:$PW" -H 'content-type: application/json' \
  -d '{"preset":"deepseek","api_key":"sk-你的上游key"}' | python3 -m json.tool
```

可用预设:`deepseek`、`zhipu`、`moonshot`、`qwen`、`stepfun`、`siliconflow`
(另有 `openrouter`、`ollama` 等,详见 `GET /admin/presets`)。

**方式 C —— 自定义 OpenAI/Anthropic 兼容上游**:

```bash
# 1) 建供应商(拿到 provider_id)
curl -sS -X POST http://127.0.0.1:9000/ymconsole/providers -u "admin:$PW" \
  -H 'content-type: application/json' \
  -d '{"name":"my-upstream","protocol":"openai","api_base":"https://api.example.com/v1","api_key":"sk-xxx"}'

# 2) 注册模型(model_id 是客户端调用名,upstream_model 是上游真实名)
curl -sS -X POST http://127.0.0.1:9000/ymconsole/models -u "admin:$PW" \
  -H 'content-type: application/json' \
  -d '{"model_id":"gpt-4o-mini","provider_id":"prov_xxx","upstream_model":"gpt-4o-mini"}'
```

**客户端 API Key**:控制台「API 密钥」页可创建/禁用/限流/预算;当前已预置一把
`local-default`(值见 `deploy/CREDENTIALS.md`)。

## 5. 客户端接入示例

```python
# OpenAI SDK
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:9000/v1", api_key="sk-gateway-...")
client.chat.completions.create(model="deepseek-chat", messages=[{"role":"user","content":"hi"}])

# Anthropic SDK
from anthropic import Anthropic
client = Anthropic(base_url="http://127.0.0.1:9000", api_key="sk-gateway-...")
client.messages.create(model="deepseek-chat", max_tokens=256, messages=[{"role":"user","content":"hi"}])
```

```bash
curl http://127.0.0.1:9000/v1/chat/completions \
  -H "authorization: Bearer sk-gateway-..." -H 'content-type: application/json' \
  -d '{"model":"deepseek-chat","messages":[{"role":"user","content":"hi"}]}'
```

## 6. 配置项

全部通过 `deploy/env.sh`(启动时 `source`)注入;改完执行 `./deploy/restart.sh`。

| 变量 | 当前值 | 说明 |
|---|---|---|
| `GATEWAY_HOST` | `127.0.0.1` | 改 `0.0.0.0` 可让局域网访问(注意重新评估暴露风险) |
| `GATEWAY_PORT` | `9000` | 改端口后需同步 `deploy/com.yanmen.gateway.plist` 无需改,脚本自读 env.sh |
| `GATEWAY_DB` | `.../MGateway/data/gateway.db` | SQLite 路径 |
| `UI_USERNAME` / `UI_PASSWORD` | `admin` / 见 CREDENTIALS.md | 控制台 Basic 认证 |
| `GATEWAY_MAX_FALLBACK_HOPS` | 未设(默认 3) | 回退链长度 |
| `GATEWAY_COOLDOWN_429/_5XX/_AUTH` | 未设(60/30/1800) | 凭据冷却秒数 |
| `GATEWAY_LOG_BODY_LIMIT` | 未设(16384) | 请求日志体截断字节 |
| `GATEWAY_REQUEST_DEADLINE` | 未设(120) | 单请求总超时(秒),超时返回 504 |
| `GATEWAY_MAX_BODY_BYTES` | 未设(10485760) | 请求体上限,超限 413 |
| `GATEWAY_MAX_CREDENTIAL_ATTEMPTS` | 未设(2) | 每个模型最多尝试的凭据数 |
| `GATEWAY_LOG_BODIES` | 未设(0) | 是否把请求/响应体写入日志(开启会脱敏) |
| `GATEWAY_ENABLE_DOCS` | 未设(0) | 是否开放 `/docs`、`/redoc`、`/openapi.json` |
| `GATEWAY_MASTER_KEY` | 自动生成 `data/.master.key` | 上游凭据加密主密钥(base64 32 字节) |
| `GATEWAY_KEY_PEPPER` | 从主密钥派生 | API Key HMAC 的 pepper |
| `GATEWAY_TOKENIZER` / `_ENCODING` | 1 / cl100k_base | tiktoken 精确分词(缺失时回退估算) |
| `GATEWAY_BREAKER_THRESHOLD` / `_COOLDOWN` | 5 / 30s | 供应商熔断(401/429 不计入) |
| `GATEWAY_RETRY_BASE_MS` / `_MAX_MS` | 120 / 1000 | 可重试错误退避(0 关闭) |
| `GATEWAY_MAX_ATTEMPTS` / `AUTO_FALLBACK_MAX` | 6 / 4 | 尝试上限 / 自动兜底追加数上限 |
| `GATEWAY_EMBED_CACHE_TTL` / `_SIZE` | 300 / 256 | 向量结果缓存(0 关闭) |
| `GATEWAY_GUARD_CACHE_TTL` / `_SIZE` | 60 / 512 | 护栏判定缓存(只缓存答案) |
| `GATEWAY_LOG_ASYNC` / `_BATCH_SIZE` / `_FLUSH_MS` / `_QUEUE_SIZE` | 1 / 50 / 100 / 5000 | 批量异步写日志 |
| `GATEWAY_CONTEXT_BUDGET` | 0 | 上下文预算(trim/reject);1 开启 |
| `GATEWAY_CONTEXT_MODE` / `_RESERVE` / `_KEEP_LAST` / `_MAX_OUTPUT` | trim / 2048 / 2 / 16384 | 预算策略参数 |
| `GATEWAY_CONSOLE_PATH` | /ymconsole | 控制台页面路径(精确匹配;REST API 仍为 /admin/*) |

> **启动会校验配置**:`UI_PASSWORD` 为 `admin` 或短于 12 位、端口越界、超时非正数都会直接拒绝启动。
> 默认监听已改为 `127.0.0.1`。

其余设置(回退链、余额自动刷新、日志保留天数、Laya 决策引擎地址等)在控制台「接口配置/设置」页修改,存库实时生效。

## 7. 数据与备份

- 全部业务数据在 `data/gateway.db`(WAL 模式,同时存在 `-wal`/`-shm` 文件)。
- 备份:`sqlite3 data/gateway.db ".backup 'backup-$(date +%F).db'"`(热备,无需停机)。
- 请求日志默认保留 90 天(可在控制台调整),磁盘占用增长主要来自 `request_logs`。

## 8. 运行时说明(为什么有 ../.runtimes/python)

系统自带 Python 是 3.9.6,不满足项目 `requires-python >= 3.10`;而本机预置的 Python 3.12
是带 Developer ID 签名 + Hardened Runtime 的发行版,加载未签名的 pip 二进制轮子(pydantic-core 等)
会被 macOS 库校验直接拒绝(`different Team IDs`)。

处理方式:把该 Python 3.12 复制到 `/Users/michael_lu/WorkSpace/Code/.runtimes/python`
并做了 ad-hoc 重签名(去掉 Team ID 与 Hardened Runtime 标志),再用它创建 `MGateway/.venv`。
该运行时改动只影响这份副本,原 DSH 运行时未做任何修改。

依赖版本:`fastapi 0.165.0`、`uvicorn 0.54.0`、`httpx 0.28.1`、`pydantic 2.14.4`、`PyYAML 6.0.4`。

> 已知告警(不影响运行):`gateway/server.py` 使用 FastAPI 已弃用的 `@app.on_event("startup")`,
> 日志里会出现 DeprecationWarning;后续可迁移到 lifespan。

## 9. 测试

```bash
cd /Users/michael_lu/WorkSpace/Code/MGateway
.venv/bin/python -m pytest tests/ -q
# 66 passed
```

## 10. 排障

| 现象 | 处理 |
|---|---|
| 端口被占用 | `lsof -nP -iTCP:9000 -sTCP:LISTEN`;`./deploy/stop.sh` 后重启 |
| 服务起不来 | 看 `logs/gateway.err.log`;`launchctl print gui/$(id -u)/com.yanmen.gateway` |
| 401 无权限 | 客户端用 `authorization: Bearer` 或 `x-api-key` 带网关 Key;控制台用 Basic |
| 502 no upstream | 未配置供应商或模型名未注册,见第 4 节 |
| 供应商建好了仍 502 | **该供应商下没有凭据**。凭据池为空时网关会跳过这个供应商(`skip:xxx (no available credential)`);本地免鉴权服务也要随便填一条,见第 13 节 |
| 上游超时 | 检查代理环境变量 `HTTPS_PROXY`;`GATEWAY_READ_TIMEOUT` 默认 300s |
| 改了 env.sh 不生效 | `./deploy/restart.sh` |

## 11. 2.3.0 行为变化(升级必读)

- **控制台演示模式已移除**:连不上后端会如实报错,不再伪造数据。此前"看起来保存成功"的现象不会再有。
- **`auto_fallback` 默认关闭**:未注册模型会直接失败,不会静默改投其它供应商。
  ⚠️ 旧数据库里存的值仍是 `true`,升级后需在控制台关闭(本机实例已关闭):
  `curl -X PATCH .../admin/settings -u admin:*** -d '{"auto_fallback": false}'`。
  控制台「接口配置」可显式开启,但仍受 hop 上限与 Key 白名单约束。
- **回退只对可重试错误生效**(408/409/425/429/5xx);400 等参数错误直接返回,不再全链重放。
- **上游 401/403 映射为 502**(表示网关凭据问题,不是客户端 Key 失效)。
- **流式为真正的增量转发**(实测首帧 1.679s → 0.264s),客户端断开会取消上游并记 `error`。

完整清单见 `CHANGELOG.md`。

## 12. 决策引擎 Laya(本机 sidecar)

网关的 `/v1/judge`、`/v1/guard` 与护栏前置检测由 Laya 服务提供,已作为独立 launchd 服务部署:

| 项目 | 值 |
|---|---|
| 目录 | `laya/`(引擎 `engine.py`、HTTP `server.py`) |
| 监听 | `127.0.0.1:9100`(`deploy/laya.env.sh` 配置) |
| 服务名 | `com.yanmen.laya` |
| 日志 | `logs/laya.log`、`logs/laya.err.log` |
| 引擎 | `heuristic`(规则签名,确定性,单次 guard 约 0.1–0.5ms) |
| 网关连接 | 控制台「接口配置 → 决策引擎连接」或 `PATCH /admin/settings` 的 `laya_url` + `laya_api_key`(write-only) |

```bash
./deploy/install-laya.sh          # 安装/刷新自启
launchctl kickstart -k gui/$(id -u)/com.yanmen.laya   # 重启
curl -s http://127.0.0.1:9100/health
curl -s http://127.0.0.1:9000/ymconsole/laya/health -u admin:***   # 网关视角
```

**护栏是否开启由你决定**:`guard_prefilter` 默认关闭。开启后对每次生成请求先做一次 guard 判定,
`max(jailbreak, prompt_injection) >= guard_threshold`(默认 0.85)直接 400 拦截;
引擎不可用时 fail-open(放行),但会在日志里留痕。实测:注入样本 0.99 被拦、正常投诉 0.0 放行。
注意 heuristic 存在误判/漏判(见 `laya/README.md` 的能力边界),建议先用观察模式校准阈值。

## 13. 2.4.0 运维变化

- **主密钥**：上游凭据用 AES-256-GCM 加密。主密钥优先取 `GATEWAY_MASTER_KEY`,
  否则首次启动生成 `data/.master.key`(0600)。**请纳入备份**——丢了就无法解密上游 Key。
- **数据库迁移**：2.4.0 首次启动会加密现有凭据、把 API Key 换成 HMAC 全哈希。
  升级前先备份:`sqlite3 data/gateway.db ".backup 'data/backups/pre-2.4.db'"`。
- **日志**：应用日志写入 `logs/gateway.jsonl`(20MB×5 轮转),launchd 的 stdout 仅保留启动信息。
- **指标**：`curl -s http://127.0.0.1:9000/metrics`;非本机访问需要 Basic 认证。
- **写接口 CSRF**：浏览器会话必须带 `X-CSRF-Token`(控制台自动处理);无 cookie 的脚本调用不受影响。
- **`/docs` 默认关闭**;临时排障可 `GATEWAY_ENABLE_DOCS=1 ./deploy/restart.sh`。

## 14. 安全提示

- 服务默认只监听 `127.0.0.1`,控制台密码已由默认 `admin/admin` 改为随机强密码。
- `deploy/env.sh`、`deploy/CREDENTIALS.md` 权限为 `600`,请勿提交到仓库或外传。
- 归档中遗留的旧运维脚本(`run.py`、`start_remote.py`、`full_deploy.py`、`final_deploy.py`、
  `deploy_final.py`、`fix_and_test.py` 等)内嵌了远程服务器 `192.168.243.111` 的明文口令,
  本机部署**未使用**它们;建议删除或改为从环境变量读取,并轮换该口令。

## 15. 卸载

```bash
../deploy/uninstall-service.sh             # 停止并取消网关自启
# 同时停掉决策引擎
launchctl bootout gui/$(id -u)/com.yanmen.laya 2>/dev/null; rm -f ~/Library/LaunchAgents/com.yanmen.laya.plist
# 如需彻底清理:删除 MGateway/ 目录(会丢掉 data/gateway.db)与 ../.runtimes/python
```

## 13. 本次上游接入记录(2026-11-26)

本机已接入的上游(Strata / llama.cpp 兼容服务):

| 项目 | 值 |
|---|---|
| 供应商 | `Codex`,协议 `anthropic`,API Base `http://127.0.0.1:8080` |
| 凭据池 | 1 条:`local`(本地服务不校验 Key,填占位值即可) |
| 模型 | `豆包` → 上游 `inkling-2-mini-sq-10`(客户端的 model 填 `豆包`);另有一条连通性检测自动发现的同名条目 |
| 验证 | OpenAI `/v1/chat/completions`、Anthropic `/v1/messages`、SSE 流式(含 `reasoning_content`/thinking 块)均正常 |

### 当时失败的两个原因

1. **供应商下没有凭据**(主因)。`gateway/api.py::_attempt_loop` 在凭据池为空时直接
   `skip:<model> (no available credential)`,于是对外报 `502 all upstream attempts failed:
   no upstream available`。控制台新建供应商时如果没填 API Key,就会出现"供应商建成功但调用失败"。
   本地免鉴权服务也应补一条任意 Key。
2. **`POST /admin/providers/{pid}/credentials` 返回 `null`**(应用 bug,已修复)。
   `admin_api.py::add_credential` 缺少 return,且 `return {"credential_id": ...}` 被误写在
   `update_credential` 的 `return {"ok": True}` 之后成为死代码。已改为 `add_credential` 返回
   `{"credential_id": ...}`,并删除死代码;66 个测试仍全绿。

### 备注

- 该上游 `/v1/messages` 的 usage 把实际提示词放在 `cache_creation_input_tokens`,
  `input_tokens` 恒为 1,因此网关日志里的 prompt_tokens 偏小、成本核算会偏低。
  这是上游上报口径问题,不是网关转换错误(直连上游校验过)。
- 该服务同时兼容 OpenAI 与 Anthropic 两套接口,所以供应商协议填哪种都能用;
  若后续遇到 Anthropic 侧流式异常,可删掉供应商改按 `openai` 协议重建
  (`protocol` 字段不支持 PATCH 修改)。
