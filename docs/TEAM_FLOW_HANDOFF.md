# Team 独立系统：状态与交接（2026-12-06）

## 目标

让 Team 付款走一套与 Plus 解耦、按抓包时序推进的独立实现，不再复用 Plus 的同步建单流程。

## 组成

| 模块 | 作用 |
|---|---|
| `packages/core/src/gss_core/team_flow.py` | 阶段定义（`PHASES`）、可续跑状态机 `TeamFlow`、驱动接口 `TeamDriver`、编排 `build_handlers` |
| `packages/core/src/gss_core/team_driver.py` | 真实驱动 `ChatGPTTeamDriver`（8 个阶段映射到客户端调用）、入口 `create_team_checkout_via_flow` |
| `chatgpt.py` Team 分支 | `GSS_TEAM_FLOW=flow` 时调用入口，默认走旧路径 |
| `tests/unit/test_team_flow.py` | 顺序、续跑、回退、驱动映射、开关默认值（7 项） |

阶段顺序（与抓包一致）：

```
create(5 席) → read → update_email → elements(5 席)
→ update_seats(1) → elements(1 席) → consumers → taxes → update_tax_id
```

## 已验证可用（服务器实测）

| 环节 | 证据 |
|---|---|
| 状态机与驱动单测 | 7 passed |
| 状态机建单 | 多次 201，金额 1150.00 EGP |
| `business_minimum_seats` | 1（Codex 画像生效） |
| `workspace_id` 解析 | `c28acd06-…`（需真实 `existing_account_ids`） |
| 税费 / 税号 | `taxes=115000`、`update_tax_id ok` |
| Elements 请求参数 | 16 键，与抓包 14 键完全对应 |

## 未解决：付款侧 Elements 无 customer

现象：

- 建单链路（驱动 `elements()`）在**探测进程**里能拿到 `customer=cus_…`；
- 同一请求在 **API 进程**里返回 200，但响应无 `customer` 节点；
- 付款因此报 `Stripe Elements 付款 Customer 缺失或与原结账不匹配`。

已排除：参数集、`stripe_js_id`（有值）、`customer_session_client_secret`（`secret=True`）、`apply_region_defaults`、请求头身份。

## 下一步（按顺序）

1. 在 API 进程内打印 `client.stripe_http` 的 cookie 集合与 `impersonate` 目标，与探测进程对比；
2. 若 cookie 不同，检查建单流程是否为该会话注入了订单级 cookie；
3. 修好后开启开关（见下）跑一次完整建单 + 付款。

## 开关与回退

```bash
# 开启
printf "[Service]\nEnvironment=GSS_TEAM_FLOW=flow\n" > /etc/systemd/system/gss-api.service.d/30-team-flow.conf
systemctl daemon-reload && systemctl restart gss-api

# 关闭（当前状态）
rm -f /etc/systemd/system/gss-api.service.d/30-team-flow.conf
systemctl daemon-reload && systemctl restart gss-api
```

默认关闭；关闭时 Team 与 Plus 均走既有可用路径。

## 注意

- `_fetch_elements_session` 是 Plus 与 Team 共用的，任何改动必须保持 Plus 行为不变（第 30 轮曾因此回滚一次）；
- 付款侧 customer 复用逻辑在 `plus_har_protocol.py:834` 附近，`team_customer_pinned` 标记由 `TeamHarProtocol._elements_session` 置位；
- `team_context` 的传递链：`adapter.py:189` → `orders.py:495` → `protocol_cards.py:157`。

## 2026-12-06 追加：Elements customer 问题的实测记录

### 现象

付款阶段报 `Stripe Elements 付款 Customer 缺失或与原结账不匹配`。打开日志后拿到 Stripe 的真实原因：

```
pay_elements_req status=200 customer=False
customer_error = {'error_message': 'The session has expired. Please go back and try again.'}
```

### 已排除的解释

| 假设 | 实验 | 结论 |
|---|---|---|
| TTL / 耗时过长 | 机器直跑全流程仅 **21 秒**（create 0s → taxes 21s） | 不是时间问题 |
| API 建单后延迟 | API 在建单后 **8.2 秒** 即报 expired | 不是延迟问题 |
| secret 过期 | 付款前重新读结账刷新 `cuss_secret` | 无变化 |
| 建单账单国家不一致 | 探测用 US 地址建单，第一次 Elements 同样无 customer | 不是账单国家 |
| 代理未生效 | 强制重建两个会话，`stripe_proxies=True` | 代理已生效，无变化 |
| 参数集 | 17 个键与抓包 14 键对应，逐项一致 | 不是参数 |

### 当前掌握的关键差异

| 调用 | 探测进程 | API 进程 |
|---|---|---|
| 第一次 Elements（update 前） | 无 customer | 无 customer + expired |
| 第二次 Elements（update 后） | **有 customer（cus_…）** | 无 customer + expired |

### 下一步唯一实验

在探测进程里分别打印两次 Elements 的 `status / customer / customer_error`，与 API 已有日志逐字段对照。若确认"探测第二次成功、API 第二次 expired"，则重点检查：

1. 两次调用是否使用了**同一份 checkout**（API 的订单 session 与探测的 raw session 是否同一账号）；
2. `checkout_session_id` 在两次调用间是否被替换；
3. 是否存在并发（订单流程内两次建单）导致 checkout 被覆盖。

## 2026-12-06 突破：促销码是 Elements 的必要条件

### 结论

`session has expired` 并非真的过期。**建单请求缺少 `promo_code` 时，Stripe 会拒绝为该结账建立有效的 customer session**，并用 expired 表述。透传促销码后：

```
create_elements  status=200  customer=True   （此前恒为 False + expired）
```

已排查并排除的：session 身份（token 指纹一致）、耗时（3.4s/7.8s/10.8s 均失败）、顺序（恢复抓包顺序仍失败）、代理、参数集、locale/时区、金额。

### 修复

`ChatGPTTeamDriver` 新增 `promo_code` 参数，`_checkout_body` 透传；`create_team_checkout_via_flow` 与 `chatgpt.py` 的 Team 分支同步传递 `terms["promo_code"]`。

### 当前链路状态

| 阶段 | 状态 |
|---|---|
| 建单（5 席 → update 1 席） | ✅ |
| Elements 会话 | ✅ customer=True（需促销码） |
| CToken | ✅ 200 |
| 商户确认 | ✅ success |
| Stripe Intent | ✅ 已到达，返回 `generic_decline` |
| 发卡行 | ❌ 银行无记录（`generic_decline` 为授权前判定） |

### 与 Plus 的对照

| 产品 | 协议终点 | 银行 |
|---|---|---|
| Plus（同卡 7337） | `card_velocity_exceeded` | ✅ 有 877.18 EGP 记账 |
| Team（同卡，带促销） | `generic_decline` | ❌ 无记录 |

Team 的协议链路已与抓包一致，剩余差异不在请求内容，而在 Stripe Radar 对 Team 订阅的风险判定。
