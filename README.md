# YanMen · 统一模型网关

统一模型网关:一个进程、一个端口、一套 API Key,对外同时提供 **OpenAI** 与 **Anthropic** 两种协议;对内管理多供应商、凭据池、智能路由、失败回退与全链路观测。

## 架构

```
client (OpenAI SDK / Anthropic SDK / Claude Code / 任意 HTTP)
        │
        ▼
┌─────────────────────────────────────────────────┐
│  Unified Gateway  (:9000)                       │
│  /v1/chat/completions   OpenAI 协议             │
│  /v1/messages           Anthropic 协议          │
│  /v1/messages/count_tokens   Token 计数         │
│  /v1/embeddings         向量(OpenAI 兼容上游)   │
│  /v1/models             模型列表                │
│  /admin                 Web 控制台 + REST API   │
│                                                 │
│  鉴权 → 限流 → 预算 → 解析 → 路由规则改写       │
│   → 回退链 → 凭据池轮换 → 上游(双协议)         │
│   → 按客户端协议渲染 → 请求日志/成本核算        │
└─────────────────────────────────────────────────┘
        │   openai 协议           anthropic 协议
        ▼                          ▼
  Moonshot / Ollama / ...        兼容网关
```

任意客户端协议 × 任意上游协议自由组合(内置双向转换:消息、图片、工具调用、tool_result、thinking、SSE 流式)。

## 内置供应商预设与计费

预设已带公开牌价(CNY 按 ~7.2 折算为 USD/token,均可在控制台修改):

| 预设 | 厂商 | 模型 |
|---|---|---|
| `deepseek` | DeepSeek | deepseek-chat($0.27/M in · $1.10/M out)、deepseek-reasoner |
| `zhipu` | 智谱 GLM | glm-4-flash(免费)、glm-4-plus、glm-4-air、embedding-3、glm-5.2 |
| `moonshot` | Kimi | moonshot-v1-8k/32k/128k、kimi-k2-0905-preview |
| `qwen` | 通义千问 | qwen-turbo / plus / max、text-embedding-v4 |
| `stepfun` | 阶跃星辰 | step-1-8k / 1-32k / 2-16k / 1v-8k(视觉)|
| `siliconflow` | 硅基流动 | **XiaomiMiMo/MiMo-7B-RL**、DeepSeek-V3、Qwen2.5-72B、bge-m3 |

一键接入:`POST /admin/providers/from-preset {"preset":"zhipu","api_key":"..."}`(自动建供应商+凭据+带价格的模型)。`count_tokens` 对 Anthropic 协议上游转发真实计数,其余用 CJK 感知本地估算(ASCII ≈4 字符/token,中文 ≈1 token/字)。

## 双接口形态

| 接口族 | 端点 | 说明 |
|---|---|---|
| **生成式统一接口** | `/v1/chat/completions` · `/v1/messages` · `/v1/embeddings` · `/v1/models` · `/v1/usage` | 全部厂商凭据池/路由/回退/计费;`/v1/usage` 供调用方自助查询本 Key 消耗 |
| **决策接口(Laya)** | `/v1/judge` · `/v1/guard` | System-1 结构化判定,本地推理零 token;结果计入请求日志 |

决策接口鉴权与生成接口共用网关 Key(管理员 Basic 亦可)。控制台「决策引擎」页提供判定演练场;「接口配置」页可维护决策引擎连接(URL/Key,存库实时生效)与**护栏前置检测**(开关+阈值,开启后生成式请求先经 Laya 判定注入/越狱,超阈值直接 400 拦截,引擎不可用时自动放行)。

## 余额/用量查询

供应商卡片的「余额/用量」按钮按凭据实时查询上游余额,快照存入 `usage_snapshots`:

| 厂商 | 余额 API | 状态 |
|---|---|---|
| DeepSeek | `/user/balance`(余额/赠送金)| ✅ 内置 |
| 智谱 GLM(订阅制 token plan)| 无公开用量 API;探测按**套餐类型**处理 | ⚙️ 控制台可配置自定义 probe(字段 used_tokens/quota_tokens),或查看智谱控制台 |
| 硅基流动(MiMo)| `/v1/user/info` | ✅ 内置 |
| OpenRouter | `/api/v1/credits`(已用/总额)| ✅ 内置 |
| 智谱 / 千问 / 阶跃 / Anthropic | 无公开接口 | ❌ 仅控制台可见,可自定义 probe |
| Claude/Codex 等 **coding plan** | OAuth 订阅无查询 API | ❌ 不支持 |

相关接口:`POST /admin/providers/{pid}/usage`(实时探测)、`GET /admin/usage/snapshots`(历史快照)、`PUT|GET|DELETE /admin/providers/{pid}/probe-config`(自定义探测:路径+字段映射)、`GET /admin/keys/{key_id}/usage`(按 Key 的 Token/费用消耗,按天/按模型)。


## 配置(环境变量)

| 变量 | 默认 | 说明 |

## 快速开始

```bash
# 依赖
pip install fastapi "uvicorn[standard]" httpx "pydantic>=2.7" pyyaml

# 启动(默认 0.0.0.0:9000,SQLite 位于 data/gateway.db)
python main.py
```

打开控制台:`http://127.0.0.1:9000/ymconsole`(必须用 `UI_USERNAME`/`UI_PASSWORD` 显式设置账号密码;
默认 `admin/admin` 或短于 12 位的口令会被拒绝启动)。本机部署见 `deploy/README.md`。

## 配置(环境变量)
| 变量 | 默认 | 说明 |
|---|---|---|
| `GATEWAY_HOST` / `GATEWAY_PORT` | 0.0.0.0 / 9000 | 监听地址 |
| `GATEWAY_DB` | ./data/gateway.db | SQLite 路径(WAL) |
| `UI_USERNAME` / `UI_PASSWORD` | 无(必须显式设置) | 控制台 Basic 认证;默认值/弱口令拒绝启动 |
| `GATEWAY_DEFAULT_MAX_TOKENS` | 4096 | Anthropic 协议 max_tokens 兜底 |
| `GATEWAY_LOG_BODY_LIMIT` | 16384 | 日志中请求/响应体截断(字节) |
| `GATEWAY_MAX_FALLBACK_HOPS` | 3 | 回退链最大长度 |
| `GATEWAY_COOLDOWN_429` / `_5XX` / `_AUTH` | 60 / 30 / 1800 | 凭据冷却秒数 |

上游代理:httpx 自动读取标准 `HTTPS_PROXY` / `ALL_PROXY` 环境变量,在 systemd `Environment=` 里设置即可。

## 客户端接入

```python
# OpenAI SDK
from openai import OpenAI
client = OpenAI(base_url="http://gateway:9000/v1", api_key="sk-gateway-...")
client.chat.completions.create(model="deepseek-chat", messages=[...])

# Anthropic SDK
from anthropic import Anthropic
client = Anthropic(base_url="http://gateway:9000", api_key="sk-gateway-...")
client.messages.create(model="deepseek-chat", max_tokens=1024, messages=[...])

# curl (SSE)
curl http://gateway:9000/v1/messages -H "x-api-key: sk-gateway-..." -d '{"model":"deepseek-chat","stream":true,...}'
```

## 管理台功能

- **概览**:24h 请求/Token/成本/错误 + 7 天柱状图 + 模型用量排行
- **API 密钥**:创建(仅显示一次)、限流 RPM/TPM、模型白名单、预算、启停
- **供应商与模型**:预设一键接入(DeepSeek/智谱/OpenRouter/Kimi/Anthropic/Ollama)、**凭据池**(优先级+权重轮换、401/429/5xx 差异化冷却)、连通性检测与模型发现
- **路由规则**:有序条件规则(header/body 13 种操作符)→ 改写模型/参数;规则级与全局**失败回退链**;命中计数
- **请求日志**:请求体/响应体、命中模型、耗时、Token、成本、路由轨迹,可按状态/模型/Key 筛选
- **一键导入**:粘贴旧 `litellm_config.yaml`,`POST /admin/import/litellm` 自动生成供应商/凭据/模型

## 本机 / 服务器部署

代码位于 `/opt/litellm-gateway`,systemd 服务 `unified-gateway`(端口 9000,开机自启,崩溃自动拉起):

```bash
sudo systemctl restart unified-gateway
journalctl -u unified-gateway -f
```

### DNS 故障排查记录(2026-09)

症状:服务器访问任何外网 API 均超时,表现为"完全断网"。
实际根因(两层叠加):
1. 宿主机 VMnet8 适配器(192.168.243.1)的 DNS 转发停止响应 UDP/53,而它排在
   `resolv.conf` 第一位;glibc 每次解析先等它 5s×2 超时才轮到备用 DNS,
   所有解析耗时 10.1s,恰好耗尽 curl/网关的 10s 超时 → 看起来像断网
   (网络本身正常:ICMP/TCP/路由全通,用 30s 超时 curl 能到达 DeepSeek 拿到 401)。
2. 换公共 DNS 后仍剩 5s:glibc 并行发出的 A+AAAA 查询共用源端口,
   VMware NAT 只回传其中一个响应,另一个等满超时(经典 NAT 单端口映射问题)。

修复(服务器侧,已生效:解析 10.1s → 0.03s):
```bash
# /etc/resolv.conf.gw(由 /etc/resolv.conf 软链指向)
nameserver 223.5.5.5
nameserver 119.29.29.29
options single-request-reopen timeout:2 attempts:2
```
宿主机侧可选:检查 Windows 上 VMware NAT Service 的 DNS 转发与 VMnet8 网卡防火墙,
避免其他虚拟机再踩同样的坑。

旧版 `gateway.db` 无损兼容:key 哈希算法(`sha256[:16]`)与旧表结构完全一致,`sk-gateway-default-key-2024` 等存量 key 直接可用。

## 测试

```bash
python -m pytest tests/ -q     # 83 个用例:协议转换、双协议端到端、流式互转、
                               # 路由规则、回退链、凭据冷却、限流、观测、导入,
                               # 以及 SSE 分帧/重试策略/提示注入/配置校验等加固用例
```

## 设计借鉴(对比 CCR / ccrdesk.top)

- 凭据池轮换 + 失败冷却(CCR credential pool)
- 有序条件路由规则 + 全局/规则级回退(CCR 智能路由)
- 供应商预设 + 连通性检测/模型发现(CCR 接入供应商)
- 请求级日志观测(请求体/响应体/路由轨迹,CCR 请求日志)
- 一键从旧配置导入(CCR 一键导入)
- 保留并强化本项目的治理能力:Key 发放/限流/预算/审计(CCR 无此层)
