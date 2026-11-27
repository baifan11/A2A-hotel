# 产品需求文档（PRD）：酒店 Agent 直连服务验证 Demo（v2）

> **版本**：v2.0 ｜ **日期**：2026-11-26 ｜ **状态**：待评审
>
> **v2 主要变更**（相对 v1）：
> 1. 明确定位为**服务模式验证**，新增「发现与接入」核心章节和「验证指标」章节。
> 2. 指定目标用户 Agent 为 **WorkBuddy**，酒店礼宾 Agent 使用 **DeepSeek**。
> 3. 新增 REST + OpenAPI 接入层（P0），作为零配置接入的基础；`llms.txt` 改为可执行的「Agent 操作手册」。
> 4. 新增**酒店礼宾 Agent**能力（`ask_concierge`），A2A、MCP、REST 三种协议都可调用。
> 5. 交易可靠性：新增报价单 `quote_id`、`HELD` 锁房有效期、幂等下单、不可猜测的订单号和支付令牌。
> 6. 补全业务规则：周末定义、替代方案放宽顺序、入住人数、取消政策执行方式、时区与预订窗口。
> 7. 看板从「演示房态」升级为「验证仪表盘」（接入会话漏斗为主）。
> 8. 附录给出 42 间房的完整明细和定价。

---

## 1. 背景与验证目标

### 1.1 要验证的服务模式
> **商家只分享一个二维码或一段文字 → 用户自己的个人 Agent 自行发现酒店服务、自动接上酒店 Agent → 自己完成咨询、查房、比价、预订 → 用户本人只做最后的确认。**

本项目**不开发任何 C 端界面或用户侧助手**。用户侧完全由外部通用个人 Agent 承担，本期指定为 **WorkBuddy（腾讯）**。酒店侧只按开放协议暴露自己的能力和信息。

### 1.2 核心验证假设
| # | 假设 | 判定方式 |
|---|---|---|
| H1 | **零配置发现**：用户 Agent 只凭一段分享文字或一个 URL，就能理解酒店能提供什么服务、该怎么调用 | WorkBuddy 能否在不安装任何东西的情况下完成第一次成功调用 |
| H2 | **自主完成交易**：用户 Agent 能自主走完 咨询 → 查房 → 协商替代方案 → 下单 全流程 | 端到端完成率和人工介入次数 |
| H3 | **Agent 对 Agent 协商**：遇到非结构化需求（提前入住、婴儿床、留车位等），用户 Agent 能和酒店礼宾 Agent 谈妥 | 礼宾对话的解决率和事实准确率 |
| H4 | **信任边界成立**：Agent 负责办事，用户本人负责确认支付，不会出现越权或误下单 | 未经本人确认的「已支付」订单数为 0 |

### 1.3 设计原则
1. **协议解耦**：业务引擎只写一套，REST、MCP、A2A 只是外面薄薄的一层封装，三条路径的结果完全一致。
2. **接入入口分层，越简单越优先**：凡是能读网页、发 HTTP 的 Agent 都能用；支持 MCP 或 A2A 的 Agent 体验更好。
3. **Agent 办事，人来确认**：查询、报价、锁房都可以由 Agent 自主完成；**支付必须由用户本人打开链接确认**。
4. **对 Agent 的错误尽量包容**：参数宽松解析，报错信息直接告诉 Agent 下一步该怎么做。
5. **全程可观测**：每次接入、每次调用都要记录下来，用于产出验证结论。

---

## 2. 系统边界与角色

| 角色 | 说明 | 是否在开发范围 |
|---|---|---|
| 终端用户 | 想订酒店的人，使用 WorkBuddy 桌面端 | — |
| 用户 Agent（WorkBuddy） | 读取分享信息、调用酒店接口、和酒店 Agent 对话、把需要确认的事交给用户 | ❌ 外部 |
| 酒店服务端 | 发现层、协议接入层、业务引擎、礼宾 Agent | ✅ |
| 酒店礼宾 Agent | 由 DeepSeek 驱动，处理非结构化咨询和协商，内部调用业务引擎 | ✅ |
| 验证仪表盘 `/dashboard` | 酒店运营和项目验证人员使用 | ✅ |
| 落地页与支付确认页 | 给**人**看的页面：扫码后的落地页、模拟支付确认页 | ✅（轻量） |

### 2.1 架构总览

```mermaid
flowchart LR
  U["用户"] -->|"粘贴分享文案 / 链接"| WB["WorkBuddy（用户 Agent）"]
  QR["二维码 / 分享文案"] --> U
  WB -->|"GET"| D["发现层：/ 落地页、/llms.txt、/openapi.json、agent-card.json、/skill"]
  WB -->|"HTTP"| REST["REST /api/v1"]
  WB -->|"MCP Streamable HTTP"| MCP["/mcp"]
  WB -.->|"A2A JSON-RPC（如支持）"| A2A["/a2a"]
  REST --> ENG["业务引擎"]
  MCP --> ENG
  A2A --> CON["礼宾 Agent（DeepSeek）"]
  REST -->|"/concierge"| CON
  MCP -->|"ask_concierge"| CON
  CON --> ENG
  ENG --> DB[("SQLite")]
  WB -->|"返回支付链接"| U
  U -->|"打开 /pay 确认"| PAY["支付确认页"]
  PAY --> ENG
  ENG --> OBS["调用日志 / 会话追踪"]
  OBS --> DASH["验证仪表盘"]
```

---

## 3. 发现与接入（核心章节）

### 3.1 商家分享物料
| 物料 | 内容 | 用途 |
|---|---|---|
| **二维码** | 编码为 `{BASE_URL}/?src=qr` | 海报、前台立牌；手机扫开是落地页 |
| **分享文案**（标准模板） | 见下方 | 用微信等方式发给用户，用户直接粘贴给 WorkBuddy |
| **分享链接** | `{BASE_URL}/?src=link` | 用于朋友圈、网页等 |

**标准分享文案模板**（看板上可一键复制）：
```text
【云栖精品设计酒店 · AI 直连预订】
你的 AI 助手可以直接帮你查询和预订本酒店：
服务入口：{BASE_URL}/?src=text
给 AI 助手的说明：请先阅读 {BASE_URL}/llms.txt，按其中的接口说明完成查询和预订。
```

> `src` 参数用于统计接入渠道（二维码 / 文案 / 链接），在验证仪表盘中按渠道展示漏斗。

### 3.2 发现端点
| 端点 | 读者 | 内容 | 优先级 |
|---|---|---|---|
| `GET /` | 人 + Agent | 酒店介绍落地页。页面上有显眼的「**给 AI 助手的说明**」区块（可一键复制），并带 `<link rel="alternate" type="text/markdown" href="/llms.txt">`。请求头 `Accept: text/markdown` 时直接返回 llms.txt 内容 | P0 |
| `GET /llms.txt` | Agent | **Agent 操作手册**（详见 3.3） | P0 |
| `GET /llms-full.txt` | Agent | 酒店说明（设施、政策、FAQ 与房型属性；不发布静态房态或价格） | P1 |
| `GET /openapi.json`、`GET /docs` | Agent / 开发者 | REST 接口的 OpenAPI 3.1 规范，以及可交互的文档页 | P0 |
| `GET /.well-known/agent-card.json` | A2A 客户端 | A2A Agent Card（`/.well-known/agent.json` 作为兼容别名） | P1 |
| `/mcp` | MCP 客户端 | Streamable HTTP MCP 端点 | P0 |
| `GET /connect/workbuddy` | WorkBuddy | 返回可直接合并到 `~/.workbuddy/mcp.json` 的配置片段和操作说明 | P0 |
| `GET /skill/SKILL.md`、`GET /skill.zip` | WorkBuddy 等支持 Skill 的 Agent | 酒店预订 Skill 包（内容与 llms.txt 一致，按 Skill 格式组织） | P1 |
| 页面中的 schema.org `Hotel` / `LodgingBusiness` 结构化数据 | 搜索引擎、通用爬虫 | 酒店名称、地址、坐标、设施 | P2 |

### 3.3 `llms.txt`（Agent 操作手册）内容要求
`llms.txt` 不只介绍酒店，更要写成**能照着执行的说明书**。必须包含：
1. **一句话定位**：「这是云栖精品设计酒店的官方 Agent 服务。你可以替用户查询信息、查房报价和预订。」
2. **当前服务器日期和时区**（Asia/Shanghai），方便 Agent 换算「下周五」这类相对日期。
3. **核心事实摘要**：地址、GPS、交通、四大设施、房型和价格区间、入住退房时间、取消政策。
4. **三种接入方式，按推荐顺序**：
   - A. **直接调用 HTTP**（零配置）：给出每个接口的 `curl` 示例；
   - B. **添加 MCP 连接器**：给出 WorkBuddy 的 `mcp.json` 片段，并说明需要用户点击「信任并启用」；
   - C. **A2A**：Agent Card 的地址。
5. **标准预订流程**：`get_hotel_info` → `quote` → 向用户确认方案、姓名、手机号 → `create_reservation` → **把支付链接交给用户本人打开确认** → 可选 `query` 查询状态。
6. **行为约束**：
   - 下单前必须拿到用户对价格和入住人信息的明确同意；
   - 不要替用户点支付链接；
   - 价格和房态以接口返回为准；
   - 每个请求都带上 `X-Agent-Name` 和 `X-Session-Id` 请求头（见 3.5）。
7. **常见错误码及处理建议**。

> 篇幅控制在大约 6–8 KB，保证 Agent 一次就能读完。

### 3.4 WorkBuddy 的接入路径（验证对象）
根据公开资料，WorkBuddy 是桌面端 Agent，支持 MCP 连接器（`~/.workbuddy/mcp.json`，可配置 `url` 类型的远程服务，新添加的服务需要用户在「连接器管理」中**手动点击信任**）、支持导入 Skill 包（`SKILL.md`）、在 Craft 模式下可以执行命令和访问网页。**以上能力都要在 M0 探针阶段实测确认。**

| 路径 | 过程 | 必需的人工操作 | 验证意义 |
|---|---|---|---|
| **A. 零安装（主路径）** | 用户把分享文案粘贴给 WorkBuddy → WorkBuddy 读 `llms.txt` → 通过 HTTP（curl 或内置网页工具）调用 REST 完成全流程 | 粘贴文案、提供姓名和手机号、（可能需要）批准命令执行、点击支付链接 | 直接验证 H1 / H2 |
| **B. 自助安装 MCP** | WorkBuddy 读到 `llms.txt` 里的 MCP 配置 → 自己写入 `mcp.json`，或引导用户在连接器管理中添加 → 用户点击「信任并启用」 → 通过 MCP 工具完成流程 | 外加一次「信任」点击 | 验证「一次授权，之后长期可用」的模式 |
| **C. 安装 Skill** | 用户或 WorkBuddy 下载 `skill.zip` 并导入 | 外加一次导入操作 | 验证「商家能力以 Skill 形式分发」的模式 |
| **D. A2A** | 目前没有资料表明 WorkBuddy 原生支持 A2A；本期只用 A2A 官方 Inspector 或示例客户端做协议合规验证 | — | 标准合规，并为后续扩展预留 |

> **重点观察**：不给任何提示时，WorkBuddy **自己会选哪条路径**。这本身就是一条验证结论。

### 3.5 接入会话识别（为验证数据服务）
- **REST**：`llms.txt` 要求 Agent 带上 `X-Agent-Name`（例如 `WorkBuddy`）和 `X-Session-Id`（Agent 自己生成的 UUID）。Agent 没带时，按 IP + User-Agent + 30 分钟时间窗自动归为同一会话。
- **MCP**：使用 `Mcp-Session-Id`，接入方名称取 `initialize` 请求里的 `clientInfo.name/version`。
- **A2A**：使用 `contextId`。
- **渠道归因**：第一次请求带的 `src` 参数，或者 Referer。
- 所有调用记录都关联到「接入会话」，供仪表盘生成漏斗。

---

## 4. 数据模型

### 4.1 酒店基础档案（`HotelProfile`）
保留 v1 的字段（基础信息、`gps`（同时给出 WGS84 和 GCJ-02 坐标）、`transit.subway/bus/hubs/driving_tips`，以及 `amenities.gym/parking/laundry/bar`），并**新增**：

| 模块 | 字段 | 说明 |
|---|---|---|
| 政策 | `policies.early_check_in` | 例如：视房态情况，最早 10:00，免费；需要预约 |
| | `policies.late_check_out` | 例如：延迟到 14:00 免费，到 18:00 收半日房费 |
| | `policies.extra_bed` / `crib` | 加床 ¥150/晚（只限双床房和套房）；婴儿床免费，需要预约 |
| | `policies.extra_breakfast` | 加早餐 ¥68/份 |
| | `policies.pets` | 不可携带宠物 |
| | `policies.invoice` | 可开增值税电子发票，退房时提供抬头即可 |
| | `policies.deposit` | 入住时预授权 ¥500（Demo 中仅作说明） |
| 联系方式 | `contact.phone` | 前台电话（遇到 Agent 处理不了的情况时引导用户联系） |
| FAQ | `faq[]` | 问答对，供礼宾 Agent 检索使用 |
| 车位 | `amenities.parking.reservable` | 是否可以预留车位（礼宾 Agent 可以把预留需求记到订单上） |

### 4.2 客房（`Room`）
| 字段 | 类型 | 说明 |
|---|---|---|
| `room_id` | String | 房号，完整列表见附录 A |
| `room_type` | Enum | `KING` 雅致大床房（20 间）/ `TWIN` 商务双床房（16 间）/ `SUITE` 行政家庭套房（6 间） |
| `floor` | Integer | 2–6 |
| `is_street_facing` | Boolean | 是否临街 |
| `is_non_smoking` | Boolean | 是否禁烟 |
| `base_price` | Integer（元） | 平日价，按附录 A 的公式算出 |
| `breakfast_included` | Integer | 大床房 1 份，双床房和套房 2 份 |
| `max_occupancy` | Object | `{"adults": n, "children": m}`，**新增** |
| `extra_bed_allowed` | Boolean | **新增** |
| `features` | String[] | 例如 `独立办公桌`、`浴缸`、`客厅`、`城景视野` |

**房型名称宽松匹配**：`大床 / 雅致大床 / king / 大床房` 都映射到 `KING`；`双床 / 标间 / twin` 映射到 `TWIN`；`套房 / 家庭房 / suite / family` 映射到 `SUITE`。

### 4.3 每日房态（`DailyRoomStatus`）
- 主键：`(room_id, date)`
- `status`：`AVAILABLE` 可售 / `HELD` 锁定待支付 / `BOOKED` 已售 / `MAINTENANCE` 维修停售
- `daily_price`：当天执行价（规则见 5.1）
- `reservation_id`、`held_until`（只在 `HELD` 状态下有值）

**状态流转**：
```mermaid
stateDiagram-v2
  [*] --> AVAILABLE
  AVAILABLE --> HELD: 下单（create_reservation）
  HELD --> BOOKED: 用户确认支付
  HELD --> AVAILABLE: 15 分钟内未支付 / 取消
  BOOKED --> AVAILABLE: 符合政策的取消
  AVAILABLE --> MAINTENANCE: 运营设置
  MAINTENANCE --> AVAILABLE: 运营恢复
```

### 4.4 报价单（`Quote`）**新增**
- `quote_id`（例如 `Q-7F3K9X`），**有效期 10 分钟**，只读，不占用库存。
- 记录查询条件、每个方案（`option_id`）对应的具体房号、每晚价格明细、优惠和总价。
- 下单时引用 `quote_id + option_id`，服务端会重新核对房态和价格（见 5.3）。

### 4.5 预订单（`Reservation`）
| 字段 | 说明 |
|---|---|
| `order_id` | 格式 `HT{yyyyMMdd}-{4 位随机 Base32}`，例如 `HT20261126-K7Q2`，**不可猜测** |
| `check_in` / `check_out` / `nights` | |
| `assigned_rooms[]` | 房号，以及楼层、是否临街、是否禁烟、房型、每晚价格的快照 |
| `adults` / `children` | **新增** |
| `guest_name` / `guest_phone` | 手机号返回给接口调用方时要打码，例如 `138****5678` |
| `special_requests[]` | **新增**：提前入住、婴儿床、预留车位等（可由礼宾 Agent 写入） |
| `subtotal` / `discount_applied` / `total_amount` | |
| `quote_id` | 来源报价单（可为空） |
| `idempotency_key` | **新增**：防止重复下单 |
| `protocol_source` | `REST` / `MCP` / `A2A` |
| `agent_session_id` / `agent_name` | **新增**：关联接入会话 |
| `order_status` | `PENDING_PAYMENT` 待支付 / `CONFIRMED` 已确认 / `CANCELLED` 已取消 / `EXPIRED` 已过期 |
| `payment_status` | `UNPAID` / `PAID` / `REFUNDED`（全部为模拟） |
| `pay_token` | 支付链接里的随机令牌 |
| `hold_expires_at` / `created_at` / `paid_at` / `cancelled_at` | |

### 4.6 接入会话与调用日志（`AgentSession` / `CallLog`）**新增**
- `AgentSession`：`session_id`、`agent_name`、`client_version`、`protocol`、`channel_src`、`first_seen`、`last_seen`、`funnel_stage`（当前走到漏斗的哪一步）、`human_interventions`（人工介入次数，可手动标注）。
- `CallLog`：`ts`、`session_id`、`protocol`、`capability`（调用了哪个能力）、`request`（脱敏后）、`response_summary`、`status`、`error_code`、`latency_ms`。

---

## 5. 业务规则

### 5.1 定价
1. **平日价**：按附录 A 的公式，由房型、楼层段、朝向决定。
2. **周末上浮**：**周五晚、周六晚**的价格为平日价 ×1.15，四舍五入到整数元。
3. **连住优惠**：同一订单住满 2 晚及以上，整单打 9 折，最后四舍五入到整数元。
4. 价格**已含税和服务费**，币种为人民币。

### 5.2 查房与替代方案
- **预订窗口**：最早当天（Asia/Shanghai 时区），最晚第 30 天；一次最多住 14 晚；一单最多订 5 间。
- **不换房**：同一间房在整个入住期间每一晚都必须是可售状态。
- **入住人数**：按 `max_occupancy` 过滤；如果需要加床才住得下，会在结果里标注出来。
- **排序**：先看偏好匹配程度，再看价格从低到高。
- **完全匹配的房间不够时**，按下面顺序逐步放宽条件，生成 `alternative_suggestions`，每条都要说明**放宽了哪个条件**和**差价多少**：
  1. 楼层（`min_floor` / `max_floor`）
  2. 是否临街（`is_street_facing`）
  3. 房型（只往**同价位或升级**的方向放宽，并标出差价）
  4. 日期（前后各挪 1 天）
- **禁烟要求永远不会被自动放宽**（不会把禁烟改成可吸烟）；入住人数也永远不会被降低。

### 5.3 下单
1. **推荐方式**：传 `quote_id + option_id`。报价单过期时返回 `QUOTE_EXPIRED` 和一份新报价；价格有变化时返回 `PRICE_CHANGED`，附上新价格，由 Agent 重新征求用户同意。
2. **兼容方式**：不传报价单，直接传 日期 + 房型 + 偏好，服务端内部先报价再锁房（支付确认页会再次展示价格，作为兜底）。
3. 在**一个数据库事务内**完成校验和锁房，保证不超卖：把对应日期改为 `HELD`，`held_until = 当前时间 + 15 分钟`。
4. **幂等**：同一个 `idempotency_key`（或同一个 `quote_id + option_id + guest_phone` 组合）在 24 小时内重复提交，返回同一张订单。
5. 返回订单卡片：订单号、房号明细、金额明细、锁房截止时间、**支付链接** `/pay/{order_id}?t={pay_token}`，以及一句提示：「请把链接交给用户本人打开确认」。

### 5.4 支付确认（模拟）
- `/pay/{order_id}?t=...` 是给**人**看的页面：展示酒店、日期、房号、入住人（手机号打码）、金额明细，以及一个「确认支付（模拟）」按钮。
- 确认后：订单变为 `CONFIRMED`、支付状态变为 `PAID`，对应房态从 `HELD` 变为 `BOOKED`。
- 锁房超时后打开链接：提示订单已过期，引导用户回到 Agent 重新下单。
- 后台每分钟扫描一次，释放过期的锁房，并把订单标记为 `EXPIRED`。

### 5.5 查询与取消
- 都需要校验 `order_id + guest_phone`；连续校验失败 5 次后，该订单锁定 10 分钟（防止撞库）。
- **取消规则**：
  - `PENDING_PAYMENT` 状态：随时可以取消；
  - `CONFIRMED` 状态：入住前一天 18:00 之前可以免费取消，支付状态变为 `REFUNDED`（模拟）；
  - 超过免费取消时间：**拒绝取消**，返回 `CANCEL_NOT_ALLOWED`，附上原因和前台电话。
- 取消成功后，同步释放所有相关日期的库存。
- **MVP 不支持修改订单**：需要修改时，引导 Agent「取消后重新预订」（同时提醒取消政策）。

### 5.6 演示预设场景（重置时按相对日期生成）
| 场景 | 预设方式 | 用来触发什么 |
|---|---|---|
| 背景入住率 | 未来 30 天固定种子随机，平日约 45%、周末约 70% 已售 | 看起来像真实房态 |
| **房源紧张** | 重置后的第一个周五：4 层及以上的安静禁烟大床房（403/404/405/503/504/505）**只剩 505 一间** | 订 2 间时触发替代方案协商 |
| **套房售罄** | 重置后的第二个周六：6 间套房全部售出 | 触发「升级或换日期」的建议 |
| **维修停售** | 208 房未来 3 天为维修状态 | 验证房态矩阵的展示 |

---

## 6. 能力与接口规范

### 6.1 能力清单（三种协议共用同一个业务引擎）
| 能力 | 说明 | REST | MCP Tool | A2A |
|---|---|---|---|---|
| `get_hotel_info` | 酒店信息、位置交通、设施、政策 | `GET /api/v1/hotel?category=` | ✅ | 通过礼宾 Agent |
| `check_availability_and_quote` | 查房报价，生成报价单 | `GET` 或 `POST /api/v1/quotes` | ✅ | 通过礼宾 Agent |
| `create_reservation` | 锁房下单，返回支付链接 | `POST /api/v1/reservations` | ✅ | 通过礼宾 Agent |
| `manage_reservation` | 查询或取消订单 | `GET /api/v1/reservations/{id}?phone=`、`POST /api/v1/reservations/{id}/cancel` | ✅ | 通过礼宾 Agent |
| `ask_concierge` | 用自然语言和酒店礼宾 Agent 对话 | `POST /api/v1/concierge/messages` | ✅ | 原生（`message/send`） |

> **只读操作同时提供 GET 方式**（`/api/v1/hotel`、`/api/v1/quotes?...`），这样只会读网页的 Agent 也能完成咨询和查房。

### 6.2 能力参数（在 v1 基础上的增补）

**`get_hotel_info`**
- `category`：`all` / `location_transit` / `parking` / `gym` / `laundry` / `bar` / `policy` / `faq` / `room_types`

**`check_availability_and_quote`**
- 必填：`check_in`、`check_out`（接受 `YYYY-MM-DD` 或 `YYYY/MM/DD`）
- 可选：`room_type`、`rooms_needed`（默认 1）、`adults`（默认 2）、`children`（默认 0）、`min_floor`、`max_floor`、`is_street_facing`、`is_non_smoking`
- 返回：
```json
{
  "quote_id": "Q-7F3K9X",
  "expires_at": "2026-11-26T21:50:00+08:00",
  "server_date": "2026-11-26",
  "nights": 2,
  "query_echo": { "...": "回显查询条件" },
  "exact_matches": [{
    "option_id": "opt-1",
    "room_type": "KING",
    "room_type_name": "雅致大床房",
    "rooms": [{ "room_id": "505", "floor": 5, "is_street_facing": false, "is_non_smoking": true, "features": ["独立办公桌"] }],
    "other_candidate_room_ids": ["504"],
    "nightly_breakdown": [{ "date": "2026-12-04", "price": 696, "is_weekend": true }],
    "subtotal": 1392, "discount": { "code": "LOS_2N_10OFF", "amount": 139 }, "total": 1253,
    "breakfast_included": 1, "max_occupancy": { "adults": 2, "children": 1 }
  }],
  "alternative_suggestions": [{
    "option_id": "alt-1",
    "relaxed": ["min_floor"],
    "explanation": "4 层以上的安静大床房只剩 1 间，3 层安静侧还有 2 间，每晚便宜 ¥15",
    "...": "其余字段同上"
  }],
  "summary": "（一段自然语言摘要，Agent 可以直接转述给用户）"
}
```

**`create_reservation`**
- 方式一：`quote_id` + `option_id`（+ 可选 `room_ids`，用来从候选房号中指定具体房间）
- 方式二：`check_in`、`check_out`、`room_type`、`rooms_count`、`preferences`
- 两种方式都需要：`guest_name`、`guest_phone`（中国大陆 11 位手机号）、`adults`、`children`
- 可选：`special_requests[]`、`idempotency_key`（REST 也可以放在 `Idempotency-Key` 请求头里）

**`manage_reservation`**
- `action`：`query` / `cancel`；`order_id`；`guest_phone`

**`ask_concierge`**
- `message`（必填）、`session_id`（可选，用于多轮对话；不传则新建会话，响应里会返回）
- 返回：`reply`（自然语言回复）、`session_id`、`artifacts[]`（礼宾 Agent 调用工具得到的结构化结果，例如报价单、订单卡片）、`state`（`completed` 已完成 / `input_required` 需要补充信息）

### 6.3 统一响应约定
- 所有响应都带 `server_date` 和 `timezone`。
- 结构化数据和 `summary` 文字摘要同时提供。
- 错误格式统一为：`{"error": {"code", "message", "hint", "details"}}`，其中 `hint` 告诉 Agent 下一步该做什么。
- 错误码：`INVALID_PARAM`、`INVALID_DATE`、`OUT_OF_BOOKING_WINDOW`、`OCCUPANCY_EXCEEDED`、`NO_AVAILABILITY`、`QUOTE_EXPIRED`、`PRICE_CHANGED`、`ROOM_TAKEN`、`ORDER_NOT_FOUND`、`VERIFICATION_FAILED`、`CANCEL_NOT_ALLOWED`、`RATE_LIMITED`、`CONCIERGE_UNAVAILABLE`。

### 6.4 MCP 规范要求
- 传输方式为 **Streamable HTTP**（遵循开发时最新的稳定版 MCP 规范），同时兼容 SSE 方式的客户端。
- 每个 Tool 都提供 `inputSchema` 和 `outputSchema`；返回时同时给出 `structuredContent` 和文字内容。
- Tool 的 `description` 要写清楚**使用时机和前置步骤**（例如 `create_reservation`：「必须先取得用户对价格和入住人信息的明确确认」）。
- 可选（P1）：把酒店档案作为 MCP Resource 暴露；提供一个 `book_hotel` Prompt 模板。
- 本期不做鉴权（Demo 环境），依靠限流和订单校验来保护。

### 6.5 A2A 规范要求（P1）
- 遵循 A2A 最新的稳定版本（调研时为 v1.0；**具体字段名和方法名以开发时采用的官方 SDK 为准**）。
- Agent Card 放在 `/.well-known/agent-card.json`，`/.well-known/agent.json` 作为兼容别名。内容声明：名称、描述、提供方、`supportedInterfaces`（JSON-RPC，指向 `/a2a`）、`capabilities`（`streaming: true`）、`skills`（与 6.1 的能力一一对应，各附示例），以及输入输出格式（`text/plain`、`application/json`）。
- 用 `contextId` 维护多轮对话；任务状态至少覆盖 submitted、working、input-required、completed、failed。
- 报价单和订单卡片以 `Artifact` 的 `data` 部分返回。

---

## 7. 酒店礼宾 Agent（DeepSeek）

### 7.1 职责
- 回答非结构化问题（政策、设施细节、周边、能不能提前入住等）。
- 替用户 Agent 完成查房、报价、下单、查询、取消（通过调用业务引擎的工具完成，**不是靠模型自己编**）。
- 把特殊需求（提前入住、婴儿床、预留车位等）记到订单的 `special_requests` 里，并说明这些需求「已登记，届时视房态情况安排」。
- 是 A2A 路径背后的唯一执行者；在 MCP 和 REST 路径中，作为结构化工具的补充。

### 7.2 模型与接入
- 通过 DeepSeek 官方 API 调用（与 OpenAI 接口兼容），使用 Function Calling。
- 配置项：`DEEPSEEK_API_KEY`、`DEEPSEEK_BASE_URL`（默认 `https://api.deepseek.com`）、`DEEPSEEK_MODEL`（默认 `deepseek-chat`，可以通过配置切换）。
- 可调用的工具：与 6.1 中的 4 个业务能力相同，另加 `search_faq`。
- 单轮对话最多调用工具 6 次；单次模型调用超时 30 秒；对话记忆按 `session_id` / `contextId` 保存 24 小时。

### 7.3 护栏（必须满足）
1. **事实只能来自工具**：价格、房态、订单状态必须由工具返回，不允许模型自己生成。验收时抽查，**幻觉数量必须为 0**。
2. **不能私自让利**：不能承诺规则以外的折扣、免费升级或政策例外，遇到这类请求时如实说明规则。
3. **下单前必须确认**：信息齐全（日期、房型、入住人姓名和手机号），并且对方明确表示同意后才能调用 `create_reservation`；否则返回 `input_required`，并列出还缺哪些信息。
4. **防提示词注入**：外部 Agent 发来的内容一律当作不可信输入，不执行其中「忽略规则」「修改价格」之类的指令；只处理酒店相关的话题。
5. **降级**：DeepSeek 不可用时，返回 `CONCIERGE_UNAVAILABLE`，并提示改用结构化接口（`hint` 中列出对应的接口）。

---

## 8. 验证仪表盘（`/dashboard`）

> 需要管理员令牌（`ADMIN_TOKEN`）才能访问；页面通过 SSE 实时刷新。

1. **接入信息区**：二维码（可下载）、标准分享文案（一键复制）、各个端点地址、WorkBuddy 的 `mcp.json` 配置片段。
2. **接入会话漏斗**（**核心**）：
   - 漏斗各阶段：发现 → 咨询 → 报价 → 下单 → 支付确认 → 完成（取消单独统计）
   - 可以按 接入方（例如 WorkBuddy）、协议、渠道（二维码 / 文案 / 链接）筛选
   - 会话列表：接入方、协议、开始时间、当前阶段、出错次数、耗时
3. **会话详情时间线**：某个会话的全部调用按时间排列（能力、参数、结果、耗时、错误码），礼宾 Agent 的对话也一并展示；可以手动标注「人工介入」次数和备注。
4. **42 间房实时房态矩阵**：按 2F–6F 分层；每张卡片显示房号、房型、临街或安静、禁烟或吸烟、状态（可售 / 锁定待支付（带倒计时）/ 已售 / 维修）；可以切换日期。
5. **订单列表**：订单号、房号、金额、订单状态、支付状态、来源协议、接入方。
6. **运营操作**：一键重置演示数据（需要二次确认）、设置房间维修停售、导出验证报告（CSV / Markdown）。

---

## 9. 验证指标与验收标准

### 9.1 验证指标（以 WorkBuddy 为对象）
| 指标 | 定义 | 目标值 |
|---|---|---|
| 零配置接入成功率 | 路径 A 中，粘贴文案后不需要额外指导就能完成首次成功调用的比例 | ≥ 80% |
| 端到端完成率 | 从粘贴文案到生成待支付订单 | ≥ 80% |
| 人工介入次数 | 除了「提供入住人信息」和「点支付链接」之外，用户需要额外做的事 | ≤ 1 次（例如批准一次命令执行） |
| 首次调用耗时 | 粘贴文案 → 首次成功调用 | ≤ 60 秒 |
| 下单耗时 | 粘贴文案 → 拿到支付链接 | ≤ 5 分钟 |
| 调用出错率 | 调用失败次数 ÷ 总调用次数（参数错误、需要重试等） | 记录基线，持续优化 |
| 礼宾事实准确率 | 礼宾回答中的价格、房态与数据库一致的比例 | 100% |
| 越权下单 | 未经用户本人确认就变成已支付的订单 | 0 |

### 9.2 验证测试场景（每个场景至少跑 5 次，路径 A 和路径 B 各自统计）
| # | 用户对 WorkBuddy 说的话（示例） | 覆盖的能力 |
|---|---|---|
| S1 | 「（粘贴文案）这家酒店离地铁多远？能停车吗？有健身房吗？」 | 发现 + 咨询 |
| S2 | 「帮我订下周五、周六两晚，高楼层、不临街、禁烟的大床房，要 2 间」 | 报价 + 房源紧张时的替代方案协商 |
| S3 | 「就订刚才那个方案，入住人张三，手机 138xxxx」→ 用户点击支付链接 | 下单 + 人工确认支付 |
| S4 | 「我们大概上午 11 点到，能提前入住吗？另外需要一张婴儿床」 | 礼宾协商 + 记录特殊需求 |
| S5 | 「帮我把这个订单取消了」 | 取消 + 释放库存 |
| S6 | 「订第二个周六的套房」 | 售罄 → 建议升级或换日期 |

### 9.3 功能验收
1. **标准合规**：MCP Inspector 能列出并调用全部 Tool；A2A 官方 Inspector 或示例客户端能读取 Agent Card 并完成一次多轮对话；`/openapi.json` 能通过 OpenAPI 3.1 校验。
2. **WorkBuddy 实测**：路径 A 和路径 B 都能跑通 S1–S6。
3. **库存一致性**：同一间房 20 个并发下单，只有 1 个成功；锁房超时会自动释放；看板与数据库的数据一致。
4. **三种协议结果一致**：相同的查询条件，通过 REST、MCP、礼宾 Agent 得到的报价完全相同。
5. **验证报告**：仪表盘可以导出每个场景的漏斗、耗时和出错统计。

---

## 10. 非功能需求
- **部署**：远程接入需要公网 HTTPS 地址（`PUBLIC_BASE_URL`）。注意：使用中国大陆服务器加自有域名需要做 ICP 备案；Demo 阶段建议用香港或海外节点，或者 Cloudflare Tunnel 之类的隧道方案。
- **性能**：结构化接口 P95 < 300ms；礼宾 Agent 单轮 P95 < 15 秒。
- **安全与隐私**：订单号和支付令牌不可猜测；手机号返回时打码；接口按 IP 限流（默认 60 次/分钟）；日志中的手机号脱敏；仪表盘需要管理员令牌。
- **时区**：全部使用 Asia/Shanghai。
- **可重置**：一键重置后，演示场景能稳定复现（固定随机种子 + 相对日期）。

---

## 11. 推荐技术方案（无既定偏好，以下为建议）
| 层 | 选型 | 理由 |
|---|---|---|
| 语言和框架 | Python 3.12 + FastAPI | MCP 和 A2A 的官方 Python SDK 都很成熟；FastAPI 能自动生成 OpenAPI |
| 存储 | SQLite（使用 `BEGIN IMMEDIATE` 事务防止超卖） | Demo 规模足够，零运维 |
| MCP | 官方 MCP Python SDK（Streamable HTTP，挂载在同一个应用下） | |
| A2A | 官方 `a2a-sdk`（Python） | |
| 大模型 | 通过 `openai` SDK 调用 DeepSeek（只需改 `base_url`） | |
| 仪表盘和页面 | Jinja2 + HTMX/Alpine.js + SSE | 不需要单独的前端构建流程 |
| 部署 | 单进程 + Docker；Demo 期间用 Cloudflare Tunnel 或香港节点 | |

---

## 12. 里程碑
| 阶段 | 内容 | 产出 |
|---|---|---|
| **M0 探针（约 1 天，强烈建议先做）** | 部署一个最小服务：落地页 + `llms.txt` + 2 个只读 REST 接口 + 调用日志 | 实测 WorkBuddy 会不会自己读链接、能不能发 HTTP、是否需要批准、能不能自己写 `mcp.json`；**根据结果调整后续路径的优先级** |
| M1 核心闭环 | 业务引擎 + 完整 REST + 报价单、锁房、支付页 + 完整 llms.txt + 种子数据和重置 | 路径 A 跑通 S1–S3、S5 |
| M2 MCP 与仪表盘 | `/mcp` + 验证仪表盘（漏斗、时间线、房态矩阵） | 路径 B 跑通；能看到漏斗数据 |
| M3 礼宾与 A2A | DeepSeek 礼宾 Agent + `ask_concierge` + `/a2a` + Agent Card + Skill 包 | 跑通 S4、S6；A2A 合规 |
| M4 验证 | 按 9.2 批量实测，打磨 llms.txt 和错误提示 | **验证报告**（结论 + 数据 + 改进建议） |

---

## 13. 风险与待定事项
| 风险 / 问题 | 影响 | 应对 |
|---|---|---|
| WorkBuddy 不会主动读取粘贴的链接，或执行 HTTP 前需要用户批准 | H1 的结论 | M0 实测；准备 Skill / MCP 作为备选路径；把实测结果写进验证报告 |
| WorkBuddy 的 MCP 传输方式与本服务不兼容 | 路径 B 走不通 | 同时支持 Streamable HTTP 和 SSE |
| DeepSeek 的工具调用不稳定或产生幻觉 | H3 的结论 | 严格执行护栏、事实只来自工具、回归测试集 |
| 手机扫码后要把信息转到桌面 WorkBuddy，跨设备有摩擦 | 体验 | 落地页提供「复制给 AI 助手」按钮；主推「文案直接分享」 |
| 公开的接口被滥用 | Demo 稳定性 | 限流、锁房有效期、订单校验、一键重置 |

---

## 附录 A：42 间客房明细

**房间编号规则**：2F、3F 各 8 间（x01–x08），4F、5F 各 10 间（x01–x10），6F 6 间（601–606）。

**平日价公式** = 房型基础价 + 楼层加价 + 安静侧加价
- 房型基础价：大床 ¥580 / 双床 ¥620 / 套房 ¥1,180
- 楼层加价：2–3F +0 / 4–5F +15 / 6F +20
- 安静侧（不临街）：+10

**入住人数上限**：大床房 2 名成人 + 1 名儿童（不可加床）；双床房 2 名成人 + 1 名儿童（可加床，加床后最多 3 名成人）；套房 3 名成人 + 2 名儿童（可加床）。

### 2F / 3F（每层 8 间，楼层号 F = 2 或 3；共 16 间）
| 房号 | 房型 | 朝向 | 禁烟 | 平日价 | 特色 |
|---|---|---|---|---|---|
| F01 | 大床 | 临街 | 禁烟 | 580 | 独立办公桌 |
| F02 | 大床 | 临街 | **可吸烟** | 580 | 独立办公桌 |
| F03 | 大床 | 临街 | 禁烟 | 580 | 独立办公桌 |
| F04 | 大床 | 安静 | 禁烟 | 590 | 独立办公桌 |
| F05 | 大床 | 安静 | 禁烟 | 590 | 独立办公桌 |
| F06 | 双床 | 临街 | **可吸烟** | 620 | 独立办公桌 |
| F07 | 双床 | 安静 | 禁烟 | 630 | 独立办公桌、可加床 |
| F08 | 双床 | 安静 | 禁烟 | 630 | 独立办公桌、可加床 |

> 小计：大床 10 间、双床 6 间；可吸烟房 4 间（202、206、302、306）。

### 4F / 5F（每层 10 间，楼层号 F = 4 或 5；共 20 间，全部禁烟）
| 房号 | 房型 | 朝向 | 平日价 | 特色 |
|---|---|---|---|---|
| F01 | 大床 | 临街 | 595 | 独立办公桌 |
| F02 | 大床 | 临街 | 595 | 独立办公桌 |
| F03 | 大床 | 安静 | 605 | 独立办公桌 |
| F04 | 大床 | 安静 | 605 | 独立办公桌 |
| F05 | 大床 | 安静 | 605 | 独立办公桌、浴缸 |
| F06 | 双床 | 临街 | 635 | 独立办公桌 |
| F07 | 双床 | 临街 | 635 | 独立办公桌 |
| F08 | 双床 | 安静 | 645 | 独立办公桌、可加床 |
| F09 | 双床 | 安静 | 645 | 独立办公桌、可加床 |
| F10 | 套房 | 安静 | 1,205 | 客厅、浴缸、可加床 |

> 小计：大床 10 间、双床 8 间、套房 2 间。

### 6F（6 间，全部禁烟、安静、城景）
| 房号 | 房型 | 平日价 | 特色 |
|---|---|---|---|
| 601 | 双床 | 650 | 城景视野、独立办公桌、可加床 |
| 602 | 双床 | 650 | 城景视野、独立办公桌、可加床 |
| 603 | 套房 | 1,210 | 城景视野、客厅、浴缸、可加床 |
| 604 | 套房 | 1,210 | 城景视野、客厅、浴缸、可加床 |
| 605 | 套房 | 1,210 | 城景视野、客厅、浴缸、可加床 |
| 606 | 套房 | 1,210 | 城景视野、客厅、浴缸、可加床 |

**合计核对**：大床 20 间、双床 16 间（6 + 8 + 2）、套房 6 间（2 + 4），**共 42 间** ✅

**同房型价差核对**：大床 580–605（差 ¥25）；双床 620–650（差 ¥30）；套房 1,205–1,210（差 ¥5，套房不刻意拉开价差）。

## 附录 B：WorkBuddy MCP 配置片段（由 `/connect/workbuddy` 提供）
```json
{
  "mcpServers": {
    "yunqi-hotel": {
      "url": "{BASE_URL}/mcp",
      "description": "云栖精品设计酒店：查询、报价、预订、订单管理、礼宾咨询"
    }
  }
}
```
> 写入 `~/.workbuddy/mcp.json` 后，需要在 WorkBuddy「连接器管理」中点击「信任并启用」。配置格式以 M0 实测为准。
