# Team 协议付款：最小序列与改造规格（2026-12-19）

依据 2026-12-18 成功抓包 `支付20261218_201630_chrome9222_chatgpt.com`：1 席、promo
`GE8Q…F3G`、EG/EGP、US 免税地址，最终 **920.00 EGP**，Intent `succeeded`，工作区已开通。

## 输入与出口

- 输入：完整 session bundle，或 账号/密码/2FA（`POST /api/session-logins`），`promo_code`，
  `seat_quantity=1`，`workspace_name`，`billing_country=EG`
- 出口：登录用 JP（或任意国家）→ 建单前切 EG 出口并 `refresh_session()` → EG 建单（EGP）
- 付款账单：美国免税州地址（`address_for("US")` 五州随机，或前端传入）

## 最小序列（11 步）

| # | 请求 | 抓包 seq | 关键结果 |
|---|---|---|---|
| 1 | `POST /backend-api/payments/checkout`（5 席 + promo，EG/EGP） | 4918 | `oaics_…`，524400 |
| 2 | `GET …/checkout/{processor}/{id}?supports_business_seat_offer=true` | 4972 | `business_minimum_seats=1`，`workspace_id` |
| 3 | `POST …/checkout/update`（1 席 + 同 promo） | 5371 | 104880 |
| 4 | `POST …/checkout/taxes`（US 免税地址） | 7431 | 92000 |
| 5 | `POST …/checkout/update_tax_id` | 7520 | 92000 |
| 6 | `GET …/checkout/{processor}/{id}`（实现守卫：刷新 `cuss_secret`、核报价） | — | 92000 |
| 7 | `GET api.stripe.com/v1/elements/sessions`（amount=92000） | 7487 | customer、`passive_captcha`、`session_id`、`config_id` |
| 8 | `POST api.stripe.com/v1/confirmation_tokens` | 7604 | `ctoken_…`、`pm_…` |
| 9 | `POST …/checkout/confirm`（`checkout_attempt_id` + `confirm_token`） | 7712 | `success` + `pi_…` |
| 10 | `POST api.stripe.com/v1/payment_intents/{pi}/confirm` | 7857 | `succeeded`，92000 egp |
| 11 | settle：`payments/success-team.data?_routes=business-checkout-success.route` → `business_workspace_provisioning` → `api/auth/session?exchange_workspace_token=true` → `wham/accounts/check` → `subscriptions` | 7983 → 8119 → 8208 → 8747 → 10174 | workspace active，`plan_type=team` |

## 2 席目标（先走通）

同一份 11 步序列，`seat_quantity=2`、`update` 步改成 2 席：

| 环节 | 金额 / 行为 |
|---|---|
| 建单（EG，2 席，月付） | 小计 2300.00 + 14% VAT 322.00 = **2622.00 EGP**（12-02 实测 2622） |
| taxes（US OR 免税地址） | 税 0 → **2300.00 EGP** |
| 带 20% promo | 折扣上限 `max_discounted_seats=1`，只减 1 席 230.00 → 2070.00；EG 报税 2359.80，US 后 **2070.00 EGP** |
| 席位边界 | 账号 read 返回 `business_minimum_seats=1`、`business_maximum_seats=200`，update 到 2 允许 |

门槛与开关：

- `orders.py:375`（建单）与 `orders.py:798`（`/pay-protocol` 兼容入口）两处 `TEAM_SINGLE_SEAT_ONLY`
  由环境变量 `GSS_TEAM_ALLOW_MULTI_SEAT=1` 放行。已在服务器加
  `/etc/systemd/system/gss-api.service.d/60-team-multiseat.conf` 并重启，
  当前 env：`GSS_TEAM_FLOW=flow`、`GSS_TEAM_ALLOW_MULTI_SEAT=1`。
- 建单席位数：`GSS_TEAM_FLOW=flow` 路径 `team_flow.build_handlers(initial_seats=5, target_seats=2)`
  → create 5 席 → read → update 2 席；legacy `create_checkout` 路径 `provisional_seats=2` → 直接 create 2 席。
  两条路径的 `update` 传 `seat_quantity=2`，`seat_quantities=[{default:2},{prolite:0}]`。
- 登录国家：当前 `resolve_session(id, billing_country)` 要求登录国家 == 订单国家（EG）。走“JP 登录 →
  EG `refresh_session()` 建单”需要 P3 改动；2 席首测要么先按 EG 登录，要么把 P3 一起做掉。

## 砍掉（抓包里有，协议不要）

| 步骤 | seq | 理由 |
|---|---|---|
| `update_email` | 5051 | 只写 `checkout_state.email`；taxes 请求仍发 `checkout_email:""`，金额、身份、CToken 都不引用 |
| `update` 51 席 | 5142 | 用户拖滑块的中间态 |
| Elements 524400 / 104880 | 5200 / 5508 | 非最终金额；CToken 用的是最后一次（92000）的 session_id/config_id |
| `consumers/sessions/lookup` | 无 | 抓包里没有 |
| `card-metadata` | 5759 | 卡 BIN 展示用 |
| 付款期第二次 taxes + `pending` 轮 | — | 建单就用 US 免税地址报税，一次 92000 |
| 付款期重复 read | — | 现实现读 7 次，留 2 次（付款开头、settle） |
| m.stripe.com 信标 | 1+2 个 | CToken 的 guid/muid/sid 发 `NA`，不发真值（Pro 抓包才发真值） |

## 身份

- session：`deviceId` 0218 三份抓包都是 `e4ba…fa3c`，fingerprint 为
  `en-US / Asia/Tokyo / Chrome 159 / macOS`；建单与付款全程沿用 session 指纹，不按国家覆盖
- `checkout_attempt_id`：`checkout/confirm` 每次新 uuid4（已实现，`TeamHarProtocol` 继承 `_confirm_body`）
- CToken：`guid/muid/sid=NA`，`time_on_page=113710`（抓包值）

## 实现（2026-12-20，`GSS_TEAM_PROTOCOL=independent`）

独立模块 `packages/core/src/gss_core/team_payment_protocol.py`（不继承 `PlusHarProtocol`）。
开关 `GSS_TEAM_PROTOCOL=independent`（服务器 `/etc/systemd/system/gss-api.service.d/70-team-protocol.conf`）；
不设或 `legacy` 时回退旧 `TeamHarProtocol`。

### 建单（7 步 → 订单直接是最终价）

```
create(5 席) → read → update(目标席) → elements → taxes(US 免税) → elements → update_tax_id
```

- adapter 对 Team 传 `billing=address_for("US")`：1 席 1150.00、带 promo 920.00 EGP，一次到位，不再有
  建单 EG 价 → 付款 pending 的一轮。
- **update 后的 `elements` 不能省**：缺它 `taxes` 会 409 `Checkout session cannot be updated`。
- 建单把 Elements 证据（`customer_id` / `elements_session_id` / `elements_config_id` / `passive_captcha`）
  写进 `team_context`，付款阶段直接复用。

### 付款（对齐 12-18 抓包 7604 起）

```
read → CToken(guid/muid/sid=NA，无 email) → sentinel checkout_session_approval → sentinel chatgpt_checkout
→ confirm(带 checkout_attempt_id) → sentinel checkout_session_approval → intent confirm
  (7 字段，return_url=verify_return) → settle
```

settle：`success-team.data`（authenticate + business-checkout-success.route）→
`business_workspace_provisioning` → `exchange_workspace_token` → `success-team?refresh_account=true` →
`wham/accounts/check`。

- 只 read 一次结账；没有 45s dwell、Telemetry 真指纹、二次 taxes + pending 轮、consumers、card-metadata。
- 付款 billing：`bind-and-pay-protocol` 的 `billing` 已改为可选；`GSS_TEAM_PROTOCOL=independent` 下 Team 直接沿用建单
  时 `address_for("US")` 的随机免税州地址（`view.billing`，随机 name 也照用），忽略请求里的 billing。

### 实测（2026-12-20）

- 旧协议（`TeamHarProtocol`）：`bs***@europe.com` EG 1 席 1311.00 → 付款 pending → 1150.00 →
  用同一张测试卡 → 402 `generic_decline`（Radar 前置，未到发卡行）。
- 新独立协议：`3g***@post.com` EG 1 席，建单 7 步一次到 **1150.00 EGP**
  （order `af2bbf23…`，checkout `oaics_f330…`），
  同卡付 1150.00 → 402 `card_declined` / **`card_velocity_exceeded`**
  （"balance, credit limit, or transaction amount limit was exceeded"）→ **到达发卡行**。
- 无 promo 也能建单/付款（Elements 正常）；先前“无 promo → session expired”是复用了同账号旧的未关闭
  checkout（`oaics_6469…`，cuss 已过期），不是 promo 依赖。

### 过程中确认的抓包细节

- `/checkout/confirm` 响应的 `confirm_return_url` 是 success-team 地址；intent confirm 的 `return_url`
  要用 `verify_return(checkout_id, processor, workspace_id)` → `/checkout/verify?...`。
- 同账号 `POST /payments/checkout` 会复用未关闭的旧 Team checkout（拿回旧 `oaics_…`，cuss 过期时
  Elements 报 `The session has expired`）；测试用没建过 Team 单的账号。
- 账号默认 billing 国家可以是 US（订单国家 EG，create 响应 `billing_details.country=US`）；
  校验同时接受 `{terms.billing_country, billing_country}`。

### 单测 / 开关

- `tests/unit/test_team_payment_protocol.py`：7 条（建单顺序、付款顺序、结算、quote pending、
  decline 终态不重试、read-only 不写、缺 Elements 证据才补调）。
- 服务器 env：`GSS_TEAM_PROTOCOL=independent`、`GSS_TEAM_FLOW=flow`、`GSS_TEAM_ALLOW_MULTI_SEAT=1`。
- 还没做：P3（登录国家与订单国家解耦 + EG `refresh_session` 建单）——当前 EG 单仍需 EG 登录的
  `session_login_id`。
