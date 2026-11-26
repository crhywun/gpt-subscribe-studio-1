# Team 结账协议

Team 下单页默认使用本项目的协议付款：登录或导入会话，填写工作区、地区、席位和周期，选填优惠码，建单后确认金额并填写卡片和账单地址。席位默认 5，输入范围 1–999，实际可购范围由本单结账报价核验。付款复用建单时的账号、连接与设备信息，使用同一个结账会话完成确认。导入会话缺少指纹字段时，服务端把建单实际使用的浏览器身份和地区默认值写入私有会话快照，后续付款与求解继续沿用。

## 原生协议接口

| 操作 | HTTP | 行为 |
| --- | --- | --- |
| 创建订单 | `POST /api/orders` | `plan: "team"`、`checkout_flow: "protocol"`，携带会话和 Team 条款 |
| 原键查单 | `GET /api/orders/attempt` | 请求头携带原 `Idempotency-Key`，仅查进程内原订单 |
| 读取订单 | `GET /api/orders/{id}` | 返回上次订单快照 |
| 提交付款 | `POST /api/orders/{id}/bind-and-pay-protocol` | `card`、`billing`、`expected_amount`、`expected_currency` |
| 读取付款结果 | `GET /api/orders/{id}/bind-and-pay-protocol` | 只读核对原结账、Intent 与工作区 |
| 兼容付款入口 | `POST /api/orders/{id}/pay-protocol` | Team 转入同一协议流程，参数和金额确认要求相同 |
| 兼容状态入口 | `GET /api/orders/{id}/pay-protocol`、`POST /api/orders/{id}/verify` | Team 协议订单只读核对，`paid=true` 不代表开通证据 |

建单示例：

```json
{
  "plan": "team",
  "checkout_flow": "protocol",
  "session": "[导入的会话 JSON 字符串]",
  "workspace_name": "设计组",
  "seat_quantity": 1,
  "price_interval": "month",
  "billing_country": "US",
  "promo_code": "[本单优惠码]"
}
```

登录方式使用 `session_login_id` 代替 `session`。直接建单省略 `promo_code`。优惠码在创建和更新结账时保持一致，优惠被拒绝时保留失败结果，不切换成正价订单。应付金额来自本单最终报价；税费、席位、周期和币种在提交前复核。API 返回 `checkout_flow: "protocol"` 与 `team_promo_requested`，不回显优惠码或会话。

原生 Team 不依赖 `GSS_TEAM_BILLING_URL`。passive hCaptcha 复用 Plus 的独立求解服务 `GSS_LLM_SOLVER_URL`，服务请求为 `/solve`，沿用订单的设备信息和代理。`GSS_SOLVER_PROXY` 可指定该出口的 HTTP 桥。`GSS_CHECKOUT_REQUIRE_FRESH_SESSION=true` 对 Team 和 Plus 建单生效。

### 付款与工作区核验

当前捕获的 Team custom 链路使用 `oaics_` 内部结账会话：`checkout` → `checkout/update` → 税费与 Elements → `confirmation_tokens` → `checkout/confirm` → 原 Intent 的 `confirm`。已提交的金融请求保留单次操作标记，超时后读取原状态，查询请求不再次确认付款。需要继续原流程时由用户明确提交，仍绑定原订单。

交付要求本单结账和 Intent 的标识、金额、币种匹配，并且建单返回地址绑定的新 Team 工作区已经激活。账号已有 Plus 或旧 Team 权益不构成本单交付依据。付款成功而工作区尚未生效时保持等待；发卡行要求进一步验证时返回 `challenge_required`；未知响应保持 `unknown`。

### 中断恢复与凭证

Team 的幂等键同时绑定付款流程、原会话和 Team 条款。浏览器仅在当前标签页保存无凭证的业务参数、键或订单号；会话、登录凭证、PAN 和 CVC 不写入浏览器恢复记录。创建响应丢失后先调用 `/api/orders/attempt`；找到订单后先读取协议状态再显示支付操作。已确认付款的订单不重新提交。建单超时会保留本地原尝试，同键不创建第二笔。已收到并验证结账身份、随后更新或税费响应中断时，服务端保留原结账和会话；查询原报价、席位与周期一致后再开放付款。尚未取得结账身份的超时记录保持未知状态。

原生订单和会话金库当前位于单个服务进程的内存；响应丢失恢复适用于该进程仍存活的情形。进程重启后原生订单与付款操作标记不能从账单连接器恢复。多 worker 或跨重启恢复仍需共享订单存储；部署时保持单进程处理这条原生流程。

下文记录显式 `checkout_flow: "connector"` 的历史账单连接器契约。它保留独立的账单方查询与恢复机制，不是新建 Team 页面的默认付款流程。

## 历史连接器应用接口

| 操作 | HTTP | 返回 |
| --- | --- | --- |
| 查看配置状态 | `GET /api/team-billing` | `{"available": true}` 表示服务端已配置连接参数 |
| 创建 Team 订单 | `POST /api/orders` | `201` 和订单对象，账单方提供付款链接时带 `checkout_url` |
| 仅凭建单键找回 | `GET /api/team-billing/order` | 在请求头携带原 `Idempotency-Key`，返回订单或 `404` |
| 查看上次结果 | `GET /api/orders/{id}` | 本地订单快照，携带原幂等键可在服务重启后找回原订单 |
| 向账单方核对 | `POST /api/orders/{id}/verify` | 当前订单的最新状态 |

建单使用 `Idempotency-Key` 请求头。相同业务尝试复用同一键，修改工作区、地区、席位、周期或优惠码后使用新键。直接建单省略 `promo_code`，使用优惠码建单时传入该笔的码。Team 请求体示例

```json
{"plan":"team","checkout_flow":"connector","workspace_name":"设计组","seat_quantity":6,"price_interval":"year","billing_country":"US"}
```

## 服务端与账单方的契约

`GSS_TEAM_BILLING_URL` 指向账单连接器的 HTTPS 订单集合地址。`GSS_TEAM_BILLING_TOKEN` 是账单方签发给本应用的服务端令牌。账单方须实现下列接口，能为目标工作区创建结账、读取结算结果并核验开通状态。OpenAI 的自助购买流程见 [ChatGPT Business 注册说明](https://help.openai.com/en/articles/8980713-sign-up-for-chatgpt-business)。

应用通过 `PUT {GSS_TEAM_BILLING_URL}/{order_id}` 申请结账。请求使用 Bearer 令牌，并以 `order_id` 作为 `Idempotency-Key`。请求体包含 `plan: "team"` 和 `terms`。连接器持久保存商户订单号、原始条款、账单方结账编号和对应的工作区。重复请求返回同一笔结账，同一编号收到不同条款时返回 `409`。查询使用同一 URL 的 `GET`。这组接口由商户连接器实现。

使用优惠码时，`terms.promo_code` 包含去除首尾空格后的原始码，最长 200 字符。连接器核验优惠码，并在建单和查询回执的 `terms` 中保留同一个值。拒绝优惠码时返回 `422`，本应用提示失败。应用的订单响应以 `team_promo_requested` 标明建单方式，实际减免以账单回执的报价为准。

两个请求均返回该商户订单的快照。以下为示例响应，`amount` 以币种主单位表示。

```json
{
  "order_id": "3b74535e-8aab-4814-850b-92872109e3f6",
  "plan": "team",
  "checkout_id": "checkout-example",
  "terms": {"workspace_name":"设计组","seat_quantity":6,"price_interval":"year","billing_country":"US"},
  "payment_status": "open",
  "checkout_url": "https://pay.openai.com/c/pay/example",
  "amount": null,
  "currency": null,
  "workspace_id": null,
  "workspace_active": false
}
```

`checkout_kind` 支持 `custom` 和 `hosted`。托管结账使用账单方签发的 HTTPS 链接，主机支持 `chatgpt.com`、`pay.openai.com`、`checkout.stripe.com`。官方页面内的 `custom` 结账可以只返回账单，此时应用展示金额和查询按钮。结算快照包含金额和三位币种，`workspace_active: true` 须附上本笔订单对应的工作区 ID。

### 原生账单字段

连接器可以将原生字段装入同一商户订单快照。外层保留 `order_id`、`plan` 和原始 `terms`，可附上 `checkout_session`、`payment_intent_id`、`payment_intent` 和 `applied_offer`。

| 账单方提供的字段 | 应用读取的结果 |
| --- | --- |
| `checkout_session.checkout_session_id`、`checkout_ui_mode`、`url` | 结账编号、类型、官方付款链接。后续快照可沿用同一结账的链接 |
| `checkout_session.business_minimum_seats`、`business_maximum_seats`，默认席位项的 `quantity` 与 `recurring.interval` | 核对报价的可购范围，更新实际席位和周期。同一结账在付款前可以从 5 席调整为 1 席 |
| `checkout_state.currency` 和 `checkout_state.total.total.minorUnitsAmount` | 币种和订单级应付总额。EGP 的 `92000` 显示为 `920.00` |
| `checkout_state.total` 下的 `subtotal`、`discount`、`taxExclusive`、`appliedBalance` | 四项齐全时输出 `team_quote`，核对 `小计 − 优惠 + 额外税费 − 余额抵扣 = 应付`。只取得总额时仅展示总额 |
| `checkout_state.discountAmounts` 和可选 `applied_offer` | 展示已入账优惠的比例、期限和上限。单笔资格查询只能说明账号当时有资格，订单的优惠上限由账单方按订单确认 |
| `payment_intent_id` 和 `payment_intent` | 将付款对象与商户登记的编号、金额、币种核对。`succeeded` 进入工作区核验。`processing` 或 `requires_capture` 仍在支付中 |

`checkout_state` 位于 `checkout_session` 内。外层 `terms` 始终保留首次建单参数，用于识别重复提交。结账页实际选定的数量和周期由默认席位行给出，连接器也可在 `checkout_selection` 中提供 `seat_quantity` 和 `price_interval`。结算后金额、币种、数量和周期锁定。

`applied_offer` 的比例单位是百分点，例如 `{"percent_off":"20","duration_months":48,"max_discounted_seats":1}`。商户也可以只返回上面的标准化快照。两种数据同时出现时须一致。

### 官方结账页的后台验证

这笔 Team 结账的建单和付款确认请求都携带了 OpenAI Sentinel 凭据。抓包中四个可解析为 JSON 的 Sentinel 请求都带有非空的小写 `p`，四份 Sentinel 响应明确要求工作量证明（PoW）。请求记录能确认 `p` 在发送时已有值，判断它由哪一轮计算生成还需要运行时记录。

同一笔交易还记录了 hCaptcha 验证通过。Stripe 签发了 `confirmation_token`，本单的付款确认引用了它。应用从 PaymentIntent 或账单方的结算回执核对付款结果。

本项目的 `GSS_TEAM_BILLING_TOKEN` 用于服务端访问账单连接器。显式 connector 模式把结账过程中的验证交给官方页面；用户在那里付款，再回到订单页查询结果。默认 protocol 模式使用上文的服务端确认与独立求解服务。

### 订单流转

| 账单回执 | 订单状态 |
| --- | --- |
| `open` | `awaiting_payment` |
| `processing` | `paying` |
| `paid`，或 `no_payment_required` 且金额为零 | `verifying`，等待工作区开通 |
| 同一笔已结算订单对应的工作区已开通 | `delivered` |
| `expired` 或 `failed` | `failed` |

核对失败时保留上次订单状态。订单号、条款、结账编号或已绑定工作区不一致的回执返回 `502`。连接器暂不可用时返回 `503`。

## 历史连接器中断后找回订单

发送建单请求前，浏览器在当前标签页保存本次业务参数和幂等键。首次响应丢失后刷新页面，浏览器调用 `GET /api/team-billing/order` 查找原订单。查到时恢复订单，`404` 时恢复表单，由用户使用原键重试。网络错误保留原尝试，稍后可以再次查询。拿到订单号后，标签页只保留订单号和原键。

浏览器禁用标签页存储时，页面在内存中保留原键，可以在当前页面重试，刷新会丢失这份内存记录。服务进程重启后，凭原键可通过账单方的 `GET` 重建本地视图。浏览器返回结账成功页后，订单仍须向账单方核对付款与工作区开通状态。

## 单席月付的实际记录

这份 HAR 共 464 条记录。下表的序号从 0 开始，金额单位是埃及镑（EGP）。

| 记录 | 观察结果 |
| --- | --- |
| 87 | 账号返回 Team 月付优惠资格，折扣率 20%，期限 48 个月，优惠上限为 1 个等价席位 |
| 183 | `custom` 结账初始为 5 席，应付 5,244.00 |
| 211 | 同一结账已更新为 1 席，返回席位范围 1–200。小计 1,150.00，减免 230.00，额外税费 128.80，应付 1,048.80 |
| 420 | 同一单席报价更新为额外税费 0.00、应付 920.00 |
| 445、446 | 结账确认和 Stripe 记录指向相同 PaymentIntent。金额 `92000`、币种 `egp`、状态 `succeeded` |
| 460 | 工作区开通请求的 HAR 状态为 `0`，响应体为空。此笔付款的工作区开通结果待核实 |

资格记录本身未返回该笔结账的活动绑定。订单页面从本单实际报价取金额，从账单方确认的适用条款取优惠上限。记录中的价格和期限仅用于对照这一笔账单。

原始文件 SHA-256 为 `cf8d9285b5e07952410230ef4a476ed460cf8e840f1b60ecfe90226462370877`。REA 核对了六条账单记录的脱敏投影，证据 ID 为 `ev_7120d89d4484b91d510d0182bf21ed4e9bfcc5c00dee378f934bbd7ec26d66bb`。后台验证事件另有十一条脱敏投影，证据 ID 为 `ev_27b9aeb6270be2dd6d03ebf4fb3274f2c6577816a36ac23e76bf416e7d8421ac`。PoW 要求和 Stripe 令牌引用在原始 HAR 中作了核对。
