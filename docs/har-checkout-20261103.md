# 2026-11-03 HAR 核对：支付链路、遥测与字段

> 历史核对快照：本文件保留前一轮 11 月 3 日 Team 捕获的结论。用户随后指定了 11 月 14 日 Plus 半价捕获，本地已据此继续更新，当前状态见[最新报告](</Users/rhywun/Desktop/直卡支付协议/docs/har-checkout-20261114-half.md>)。

核对日期：2026-11-15。

结论：当前实现尚未按用户指定的这份 HAR 完整重新对齐。本轮确认了抓包分支、遥测目录来源、支付请求与事件字段，修正了两处具有直接抓包证据的字段错误。完整事件目录仍保留原 Plus 基线；生产未部署本轮修改。

## 1. 证据范围

| 项目 | 实际值 |
|---|---|
| 用户指定文件 | [11 月 3 日 HAR](</Users/rhywun/Downloads/chatgpt.com_Archive [26-11-03 23-40-40].har>) |
| SHA-256 | `04a0d37b6a35e45bd18ebbe6a29a353c33dcd7aef1b89cefd8d04a07d647bb96` |
| 大小 | 354,570,962 字节 |
| 网络记录 | 807 条 |
| 记录时间 | `2026-11-03 23:32:26.502` 至 `23:40:32.998`，UTC+09:00 |
| 实际请求 UA | 807 条均为 Firefox 159.0 |
| 支付计划 | `chatgptteamplan`；最终订阅 `plan_type=team` |
| 结账类型 | `cs_`，Stripe Custom Checkout，`approval_method=manual` |
| 金额变化 | 初始 USD 125.00；席位更新后 USD 25.00 |

以上是历史捕获中的观察，未回放其中的 URL、卡片或安全令牌。

原文件超过 REA 的 32 MiB 输入预算，因此先使用流式解析读取完整 807 条记录，再将 27 条核心支付记录脱敏后交给 REA CLI 6.3.0：

- REA Evidence：`ev_7f2825ae727e8e58c7e7681fa22762db811873675f110e70c967b82683a77489`。
- [脱敏支付子集](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261103/payment-subset.har.json>)，292,888 字节，SHA-256 `b82561d8231a7939d902d572aac484d8ff9d03c9edf8774312e24fa2dff8eb68`。
- [完整 REA 证据](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261103/rea-evidence.json>)。
- [全量结构核对数据](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261103/audit.json>)，包含核心请求字段、查询参数、事件名称与字段集合、CES 事件类型。

本报告中的 HAR 序号均从 1 开始。子集通过 `_sourceOrdinal` 保留原序号；REA 子集内的 ordinal 从 0 开始，两者通过核对数据中的映射关联。

## 2. 先区分支付分支

这份捕获实际是 Team 成功支付，证据来自请求和响应内容：

| 原 HAR 序号 | 观察 |
|---|---|
| 48 | 建单 `plan_name=chatgptteamplan`，`entry_point=team_workspace_purchase_modal` |
| 69 | Stripe `payment_pages` 初始化，`approval_method=manual`，初始应付 12,500 美分 |
| 167、171 | 更新席位后应付变为 2,500 美分 |
| 306 | `POST /v1/payment_pages/{id}/confirm` |
| 338 | `POST /backend-api/payments/checkout/approve`，返回 `result=approved` |
| 370 | `POST /v1/payment_intents/{id}/verify_challenge`，响应 `status=succeeded` |
| 377 | Payment Page 轮询 `state=succeeded`，`payment_object_status=succeeded` |
| 380、550 | 跳转 Team 成功页 |
| 653、798 | 订阅 `plan_type=team`、`is_active=true` |

当前 Plus 主入口使用 `oaics_` 分支：税费重算、`confirmation_tokens`、ChatGPT checkout confirm、PaymentIntent 或 SetupIntent confirm。该分支与这份 `cs_` 捕获不是同一套支付契约。

[当前分流实现](</Users/rhywun/Desktop/直卡支付协议/packages/core/src/gss_core/checkout_protocol.py#L294>)对 `oaics_` 默认进入 HAR 引擎；`cs_` 进入保留的旧分支检查。核心库虽然保留 [Stripe Custom Checkout 辅助函数](</Users/rhywun/Desktop/直卡支付协议/packages/core/src/gss_core/chatgpt.py#L1586>)，这不代表当前 Plus 页面已逐步执行本捕获中的全部请求。

本轮没有恢复已经下线的 Team 产品入口，也没有把 Team 的批准流程覆盖到 Plus。

## 3. 遥测与埋点核对

| 项目 | 11 月 3 日捕获 | 当前实现及结论 |
|---|---|---|
| 事件目录来源 | 本报告的 `04a0d37b...` 捕获 | [当前目录](</Users/rhywun/Desktop/直卡支付协议/packages/core/src/gss_core/stripe_events.json>)仍标记 `230330059d...`，即 10 月 29 日 Plus 捕获；未整体重提取 |
| Stripe 事件批次 | 128 个 `r.stripe.com/b` 请求 | 原目录 88 批、291 条；新捕获记录 453 条、155 种事件名 |
| 事件名称 | 110 种与旧目录共有；另有 45 种新出现，36 种旧名称未出现 | 说明捕获内容与分支有变化；数量差异本身不是缺发请求的证明 |
| 共同事件字段 | 110 种共同事件的字段集合都有差异 | 常见新增字段为 `checkout_session_id`、`checkout_config_id`、`ui_mode`；部分差异属于 Custom Checkout 分支或浏览器能力 |
| 分阶段发送 | 新捕获核心提交在 306、批准在 338、挑战验证在 370 | [阶段常量](</Users/rhywun/Desktop/直卡支付协议/packages/core/src/gss_core/har_telemetry.py#L44>)仍按 10 月 29 日目录的 98/160/215/266/293/329/343 分组；未重映射为本捕获的业务阶段 |
| 指纹端点 | 本捕获没有 `m.stripe.com/6` 请求，但有 `m.stripe.network/inner.html` | 当前注册流程主动发 4 次指纹/鼠标信号，完成后还有 2 次心跳；与本捕获不一致。这个负结果只限本捕获，不能推断该端点已在所有浏览器停用 |
| CES SDK | `javascript-client-react`，`3.35.1` | 当前 SDK 类型与版本一致 |
| CES 注册 | 18 个 `/ces/v1/rgstr`，全部成功解析请求结构，含压缩请求 | 当前只显式构造一个 viewport resize 事件；缺少本捕获中多种付款语义事件 |
| 其他 ChatGPT 上报 | `/ces/statsc/flush` 5 次；`/ces/v1/telemetry/intake` 6 次 | 当前支付模块没有显式接入这两条通道；本轮未抓生产运行时流量 |

128 个 Stripe 批次中，126 个记录到 HTTP 200，2 个状态为 0。453 是捕获请求体内的事件条数，不是已证明被服务端接收的数量。

按传输记录位置划分：提交前 111 批，提交到挑战验证前 11 批，结算阶段 3 批，结算后 3 批。事件可以延后批量发送，POST 顺序不等于每个用户动作的发生时间。真实业务里还包括席位调整、地址编辑、挑战与成功页跳转，因此不应把 128 批或 453 条当成每次 Plus 支付必须照发的固定数量。

### ChatGPT 付款事件

解码了全部 29 个 CES 请求，其中 18 个为 rgstr。关键付款事件出现在：

| 原 HAR 批次序号 | 已观察到的事件类型 |
|---|---|
| 55 | `ChatgptCheckoutNavigateToCheckout`、`ChatgptPaymentUpgradeClicked` |
| 189 | `ChatgptCheckoutPageShown`、`ChatgptCheckoutExpressPaymentMethodsRendered`、`CheckoutExpressWalletAvailability` |
| 364 | `ChatgptCheckoutBillingAddressInfoCompleted`、`ChatgptCheckoutPaymentMethodInfoCompleted`、`ChatgptCheckoutSubscribeClickAttempt` |
| 479、648 | `ChatgptCheckoutPaymentSuccessPage` |

当前 [CES 构造函数](</Users/rhywun/Desktop/直卡支付协议/packages/core/src/gss_core/har_telemetry.py#L387>)主要发送 `CodexAppWindowViewportResized`；本捕获也包含这个事件，但它不能代替地址完成、付款资料完成、提交和成功页这些事件。

该函数还随机生成 `userID`、`appVersion` 和 ads segment 值。这些字段的数据来源尚未完整继承真实会话/前端上下文；会话 UA 与设备 ID 的导入修复，并没有同步解决这些遥测身份字段。

## 4. 请求头与支付字段

### 已经一致的共享项

- `checkout_source=chatgpt_web_merged`。
- `originator=Codex Browser`。
- `x-openai-web-frontend=codex_webview`。
- `x-openai-codex-window-type=browser`。
- `x-openai-checkout-source=chatgpt_web_merged`。
- 税费请求中的账单地址结构和小写币种做法。
- Statsig SDK 类型和版本。

这些来自静态代码与 HAR 的逐字段对照，不是本轮线上付款实测。

### 仍存在的差异

| 字段/步骤 | 本捕获 | 当前 Plus 实现 |
|---|---|---|
| Stripe.js 构建标识 | 主要 SDK 事件及付款 user agent 使用 `53a4eba35f` | [版本方法](</Users/rhywun/Desktop/直卡支付协议/packages/core/src/gss_core/har_device.py#L478>)对设备标识做哈希，结果不是实际 SDK 构建号；待修正其真实数据来源 |
| 浏览器类型 | Firefox 159.0 | [事件填充](</Users/rhywun/Desktop/直卡支付协议/packages/core/src/gss_core/har_telemetry.py#L294>)固定 `browserFamily=Chrome`；应跟随本次会话，而非直接把 HAR 的 Firefox 强加给 Chrome 会话 |
| 挑战验证 UA | 捕获使用本次 Firefox UA | [验证辅助函数](</Users/rhywun/Desktop/直卡支付协议/packages/core/src/gss_core/captcha.py>)仍显式使用 `DEFAULT_UA`；本轮只修正 ekey 字段，未重构其会话头传递接口 |
| Payment Page 版本 | Basil 加 `checkout_server_update_beta` 与 `checkout_manual_approval_preview` | Plus 使用自己的 Basil/确认令牌分支；核心库另有带这些 beta 的 Custom Checkout 常量，不能跨分支直接替换 |
| 归因字段 | Payment Page confirm 顶层 `merchant_integration_source=checkout`、version `custom`；卡片侧 source `elements`、version `2021`；selection flow `automatic` | Plus ctoken 分支为 Elements/`2021`、`merchant_specified`，属于不同契约 |
| 支付对象 | Payment Page confirm 内联卡片数据 | Plus 先创建确认令牌 |
| 税费更新 | 有 Stripe `tax_region` 更新与 ChatGPT `taxes` | Plus 有 ChatGPT `taxes` 和 `update_tax_id`；本捕获没有后一个请求 |
| 金额结构 | `total_summary.due`、`invoice.amount_due` | Plus 主链取 `checkout_state.total.total.minorUnitsAmount` |
| 原始支付 ID/密钥 | 当前事务响应返回 | 核对材料仅保留字段与类型，历史值不进入实现 |

主要 SDK 版本标签在 434 条事件中为 `53a4eba35f`。另外 16 条 `rum.stripejs` 的 `version` 为字符串 `3`，3 条事件没有该字段。RUM 的版本与 SDK 构建号是不同语义。

## 5. 本轮已修正的两处错误

### RUM 格式版本被当成 SDK 构建号

新捕获的 16 个 `rum.stripejs` 都使用 `version="3"`。进一步回查原 Plus 捕获，7 个 RUM 事件同样使用 `3`，原序号为 147、185、190、204、274、315、334。

旧[提取脚本](</Users/rhywun/Desktop/直卡支付协议/scripts/har_extract_stripe_events.py>)对所有 `version` 一律替换成 SDK 占位符，运行时又被设备哈希替换。

修正内容：

- 数字格式版本在提取时保留原值。
- 原 Plus 目录的 7 个 RUM 事件显式保留 `version="3"`。
- 291 条事件、88 个批次、全部请求序号与 Plus 来源摘要保持原样。
- 已验证目录的语义差异仅为这 7 处版本覆盖；未把 Team 事件目录覆盖进去。

### 挑战验证 ekey 使用了 iframe 字段名

本捕获序号 370 的真实 HTTP 请求字段为 `challenge_response_ekey`。

旧[验证辅助函数](</Users/rhywun/Desktop/直卡支付协议/packages/core/src/gss_core/captcha.py>)在可选开关下发的是 `captcha_response_key`。这是 iframe 消息层的名称，与实际 HTTP 参数不同。

修正内容：已有 ekey 时按 HTTP 字段名传入 `challenge_response_ekey`；没有 ekey 时省略该字段。旧开关不再触发错误参数。这里仅修正现有输入的序列化，没有增加验证码求解方式，也没有复用抓包中的 token。

原先排除的测试断言也使用了旧名称；本轮按 HAR 修正断言，并加入防止发送旧字段名的检查。

## 6. 验证与生产状态

初次现有实现回归：51 项通过，覆盖旧目录、Plus 主流程、设备与会话指纹。该结果本身不证明新 Team HAR 已对齐。

**完整后端回归：376 项全部通过，0 项排除。** 执行 `.venv/bin/python -m pytest -q tests/unit tests/integration`，退出码 0。此前排除的 ekey 测试已经按本捕获字段名修正并纳入完整运行。

新增回归覆盖 RUM 的实际输出版本与提取过程，挑战验证覆盖 ekey 的正确字段名、空值省略和旧开关场景。

[生产文件核对](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261103/deployment.json>)记录了生产磁盘文件与本地文件的校验和。核查前六个支付/遥测模块一致，证实旧事件目录也存在于生产目录。本轮的局部修正尚未部署；未重启生产 API，未创建新支付或回放历史付款。

[验证记录](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261103/verification.json>)包含原始文件摘要、子集摘要检查、输出中凭据形态检查和测试范围。

## 7. 结论边界

已观察：指定捕获是一次 Team／USD／`cs_` 成功支付；遥测事件、公共字段和两个可修正的字段错误都有原始记录支持。

已修正：本地 RUM 格式版本、挑战验证 ekey 的 HTTP 字段名及对应回归；文档标注改为明确的历史基线。

仍待对齐：真实 SDK 构建号的数据来源、按会话识别的事件浏览器类型、真实 CES 身份元数据、付款语义埋点、其他上报通道与按业务分支组织的事件目录。

未验证：当前 Plus 在一份同分支最新捕获中的完整付款行为、生产运行时是否发出所有预期遥测、这些局部改动的线上支付结果。这份 Team 捕获没有提供 Plus 零金额 SetupIntent 的验证证据。
