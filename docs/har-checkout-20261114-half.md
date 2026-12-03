# 11 月 14 日 Plus 半价 HAR：支付、遥测和字段对齐

核对日期：2026-11-15。

这份捕获与当前 Plus 主链匹配：PH／PHP、50% 优惠、`oaics_` 结账、非零 PaymentIntent，最终 Plus 生效。本轮已按它更新本地支付字段和 Stripe 事件契约，并修正报价边界。后续已将实际前端付款事件、协议 HTTP 计时、statsc 指标与条件 intake 日志／报告接入本地支付流程，运行路径已退出历史 SDK／RUM 回放。当前已发布生产版本 `20261115T140212Z`，本轮部署未提交真实付款；[部署与回滚记录](</Users/rhywun/Desktop/直卡支付协议/artifacts/production-release/deployment-status.json>)、实现与运行边界见[付款遥测接入说明](</Users/rhywun/Desktop/直卡支付协议/docs/checkout-telemetry-runtime.md>)。

## 1. 证据与实际金额

| 项目 | 捕获内容 |
|---|---|
| 文件 | [用户指定的半价 HAR](</Users/rhywun/Downloads/chatgpt.com_Archive半价 [26-11-14 10-12-14].har>) |
| SHA-256 | `72aa07e9b852c311a85f41114859ef68d69647da748d965f5225978a698f2bf8` |
| 文件大小／记录数 | 84,837,855 字节／573 条 |
| 记录区间 | 2026-11-14 10:03:59.450 至 10:12:11.353，UTC+09:00 |
| 浏览器 | Firefox 160.0，573 条请求的 UA 一致 |
| 建单计划 | `chatgptplusplan`；建单国家 PH，币种 PHP |
| 原始小计 | PHP 982.14 |
| 折扣 | PHP 491.07，即小计的 50% |
| 初始应付 | PHP 550.00 |
| 地址更新后 | `taxes` 返回 PHP 491.07；账单国家 US，州 OR，币种继续为 PHP |
| 最终结果 | PaymentIntent `succeeded`；结账 `complete/paid`；订阅 `plus`、`is_active=true` |

金额来自这份优惠订单的请求/响应。它证明该订单按账单地址重算了税费，不代表先前创建的其他订单已被本轮改价。

原文件超过 REA 的 32 MiB 输入预算，因此完整流式解析 573 条记录，再对 18 条核心记录生成脱敏子集。历史卡片、Cookie、授权凭据和安全令牌未被回放。

- REA Evidence：`ev_b6e9251aef4fcd97228c6fb6ee42755d241cab6ebe0d57adc627eaf748556e83`。
- [REA 完整证据](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261114-half/rea-evidence.json>)。
- [脱敏支付子集](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261114-half/payment-subset.har.json>)：151,131 字节，SHA-256 `f2b1bace63037754e34c786e4a3292b0adb7dc5506011432eedd9ad4f6dd1966`。
- [请求与事件结构](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261114-half/audit.json>)。其中 `current_catalog` 是修改前快照，`catalog_after_update` 是修改后的目录信息。

下列序号均为原 HAR 从 1 开始的记录序号。子集通过 `_sourceOrdinal` 保留映射，REA 子集自身使用从 0 开始的序号。REA 是保留捕获的结构证据，不提供本轮线上执行归属证明。

## 2. 支付主链

| 原序号 | 操作／观察 |
|---|---|
| 21、27 | 建立、读取 Plus 结账，初始 55,000 个 PHP 最小单位 |
| 50 | 第一次 Elements 初始化 |
| 64、81、103 | 三种 consumer lookup surface，包含 Link authentication surface |
| 182 | card metadata |
| 234 | `checkout/taxes`，应付改为 49,107 个最小单位 |
| 239 | 刷新 Elements；`session_id` 等于第一次响应的会话 ID |
| 243 | `checkout/update_tax_id` |
| 259 | `confirmation_tokens` |
| 288 | ChatGPT checkout confirm，包含保存标志的四字段请求 |
| 290 | PaymentIntent confirm，响应 `succeeded` |
| 298、303 | 结账 `complete/paid`，随后 subscription ACK |
| 457 | 订阅 `plus` 且激活 |

这份捕获没有走 Team 的 `payment_pages/approve`，也没有进入 `verify_challenge`。上一轮 ekey 字段修正继续保留，但没有把它解释成本捕获实际执行的步骤。

## 3. 本轮已更新的实现

### 支付字段和会话连续性

[Plus 协议实现](</Users/rhywun/Desktop/直卡支付协议/packages/core/src/gss_core/plus_har_protocol.py>)完成以下调整：

- 税后刷新携带首次 Elements 响应的 `session_id`，避免丢失同一逻辑会话的引用。
- 首次初始化保留顶层币种，并转发本次结账响应中的 custom payment method 配置 ID；刷新时使用 deferred-intent 币种和会话 ID，与本捕获的字段分工一致。
- custom payment method ID 来自当前上游响应，未写死历史 ID。卡片提交方式保持为 `card`。
- 确认令牌请求的 **55 个字段**与本捕获集合一致，可比较的协议常量没有差异。账单资料、卡片、当前对象 ID、令牌、实际耗时等动态值不作为历史常量重放。
- 非零金额保留 `allow_redisplay=always`、4 个 additional elements、`setup_future_usage=off_session`；0 元保留独立的 limited／3 个 additional elements／SetupIntent 分支。

### Stripe 事件目录、版本和字段

[事件目录](</Users/rhywun/Desktop/直卡支付协议/packages/core/src/gss_core/stripe_events.json>)从 10 月 29 日的 88 批／291 条／146 种，更新为本捕获的 **89 批／271 条／137 种**，来源摘要也已切换。

[提取脚本](</Users/rhywun/Desktop/直卡支付协议/scripts/har_extract_stripe_events.py>)和[发送器](</Users/rhywun/Desktop/直卡支付协议/packages/core/src/gss_core/har_telemetry.py>)同时修正：

- 用显式 `omit` 记录事件中缺少的默认字段，避免把第一个事件的字段错误补到其他事件类型。本捕获有 270 条事件需要这种差异表示。
- `options-amount`、`options-currency`、`options-locale`、`options-country` 绑定当前上下文，消除旧 JPY 金额/币种写死的问题。
- SDK 构建标识改从当前目录读取 **`334e88f07c`**，不再从设备 ID 计算。不同设备使用同一 SDK 构建号。
- `browserFamily` 跟随当前会话 UA。参考捕获是 Firefox，并不把 Firefox UA 覆盖到导入的 Chrome 会话。
- 7 条 RUM 的格式版本继续保持字符串 `3`，与 SDK 构建号区分。
- 无法绑定当前事务的历史对象标识被省略；历史 request ID 不写入输出。列表中的省略标记也会被移除。
- 阶段截止序号更新为 63／181／233／238／258／287／297，分别对应 lookup、卡信息、税费、Elements 刷新、ctoken、商户确认、结案读取之前。
- SDK controller、shared、hCaptcha 与 m-outer 资源引用已按本捕获更新。

目录描述捕获中的结构和采样，不代表每次支付必须发送固定 89 批。预算限制仍适用；最后的浏览器 page-hide 批次也没有被当成一次必然发生的协议付款动作。

### 旧指纹信标

本捕获没有 `m.stripe.com/6` 请求，确认令牌中 `guid/muid/sid` 为 `NA`。当前参考配置默认关闭旧注册与付款后心跳；10 月 29 日信标逻辑仅保留为显式内部兼容选项，未恢复任何前端旧入口。

这是对当前选定参考配置的处理，并不说明这些端点在所有浏览器环境中都已停用。

### ChatGPT CES：SDK4 和真实身份来源

本捕获的 10 个 rgstr 请求都使用 **Statsig 4.0.0**；SDK 类型仍为 `javascript-client-react`，public client key 与原配置一致，app identifier 为 `codex-browser`。

本地已更新查询参数、请求头与 gzip 封包中的 SDK 版本，并调整用户元数据：

- 用户 ID 与账户邮箱取自本次有效 session 的可用身份声明；解析结果只用于遥测，鉴权继续由原账号/上游流程执行。
- 不再随机生成 userID、appVersion 或广告分组值。
- 不用卡片账单邮箱替代账户邮箱，不把账单国家填作用户地理国家。
- 当前上下文缺少实际来源的可选字段会省略，也不再将账户状态固定声明为 free／未付费。

## 4. 报价与 0 元边界

这份捕获显示税后金额下降，当前实现继续允许按较低报价提交。检查中还修正了两个边界：

1. `None` 表示没有已确认金额；`0` 表示用户确认的是零金额。确认 0 元后，上游变成非零报价会暂停，且不会继续创建 ctoken 或确认付款。
2. 已核实的 0 元报价会回写订单上下文；报价核实前发生错误时，不会把已有金额覆盖成默认的 0。

确认金额优先取本次提交的明确报价，再取订单报价。税费后的金额高于确认值时返回等待确认状态；金额相等或下降继续。

## 5. CES 接入状态与测量边界

这份捕获记录了 20 个 CES 请求，全部完成结构解码：

| 通道 | 捕获次数 | 本地状态 |
|---|---:|---|
| `/ces/v1/rgstr` | 10 | 已绑定本项目实际付款 UI 动作，SDK4 gzip 封包；支付路径停用合成 viewport |
| `/ces/statsc/flush` | 4 | 已接实际操作计数和测量耗时，明确 protocol／browser 来源 |
| `/ces/v1/telemetry/intake` | 6 | 已接本次协议运行 JSONL 日志和实际 CSP 浏览器报告；刷新与权限记录不作为固定付款步骤回放 |

原捕获包含 `ChatgptCheckoutPageShown`、`ChatgptCheckoutBillingAddressInfoCompleted`、`ChatgptCheckoutPaymentMethodInfoCompleted`、`ChatgptCheckoutSubscribeClickAttempt`、`ChatgptCheckoutPaymentSuccessPage`。这五类付款语义事件现已对应本项目真实面板、校验、提交和结果展示，保留 source=gss_web；成功展示由实际结果页触发，并经服务端付款状态门控。本轮没有重放用户的历史页面操作。

追加封包核查：原序号 262／266／277 的 intake 是 `application/reports+json`，共 6 条 `csp-violation` 报告；319／323 是 `text/plain` JSON 刷新结果日志（`operation=refresh`），504 是两行 JSONL 权限观察日志。后两类运行记录也不代表固定付款步骤。把 6 个 intake 请求全部视为每笔付款应补齐的事件并不准确。

`statsc/flush` 的实际结构为 `counters`、`histograms` 和 `client_type`；捕获中确有付款确认、Stripe 客户端操作和耗时指标。详见[逐通道结构与指标名](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261114-half/ces-rum-channel-detail.json>)。追加 REA Evidence 为 `ev_12e4cf0a409e582ed41c9bc7c63d8fa015813c7d365dc12ce5b70fbe2898ca0a`，覆盖 27 条脱敏记录，仅作为历史结构证据。

7 条原生 RUM 的 start/end 为 epoch 毫秒量级，resourceTiming 各阶段则是相对时钟数值。本地运行路径现已停止发送这些历史值，改采真实协议 HTTP 的单调时钟耗时与 libcurl 阶段，前端另采本项目 API 的 ResourceTiming 和 performance.timeOrigin。纯协议 Stripe 请求保留 protocol 来源，不冒充 Stripe iframe 的浏览器资源。前端实验分组、真实浏览器执行与服务商内部摄取仍以实际运行证据为准。

该参考是非零半价订单，0 元行为由既有实现和本轮回归保护，不作为这份捕获的观察结论。

## 6. 验证与部署

**状态恢复与防重放修复后：后台 441 项、前端 23 项通过，TypeScript 与 Vite 构建通过。** 原查询阶段丢失与重复金融写请求已补保护；原步骤发出前保存边界，延迟结果走查询，明确未发送的步骤经核实后续跑。见[修复说明](</Users/rhywun/Desktop/直卡支付协议/docs/payment-recovery.md>)与[最新验证](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261114-half/payment-recovery-verification.json>)。生产已发布 `20261115T140212Z`，实际生产依赖栈下 441 项通过，公网鉴权健康、静态资源哈希和只读付款路由均已核验；见[部署记录](</Users/rhywun/Desktop/直卡支付协议/artifacts/production-release/deployment-status.json>)。

**付款遥测接入后的后端完整回归：407 项通过，0 失败、0 错误、0 跳过；前端 21 项通过，TypeScript 检查与 Vite 构建通过。** 实际 curl_cffi 对本机 HTTP 接收器的检查覆盖 gzip 事件、指标、JSONL 日志、CSP 报告和 202 确认，详见[增量验证](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261114-half/telemetry-runtime-verification.json>)与[完整回归 XML](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261114-half/telemetry-runtime-tests.xml>)。

首次字段对齐阶段为 391 项通过：

执行 `.venv/bin/python -m pytest -q tests/unit tests/integration`，机器可读结果保存在[测试报告](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261114-half/tests.xml>)。回归覆盖 SDK4 封包、真实身份来源、未知字段省略、当前金额/币种、原会话 UA、Elements 复用、RUM 版本、0 元确认上限和报价回写。

[目录契约核对](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261114-half/catalog-contract.json>)逐条重建并核对了 271 个脱敏事件，检查了 881 个候选敏感字符串。SDK selector 定义与 `email_source=default_value` 按公共配置识别；检查范围内没有历史凭据字面量进入目录。

[早期部署核对](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261114-half/deployment.json>)保留此前只读快照，当时 API PID 为 623024；本次已将完整修复发布到生产，API PID 更新为 637096，104 个发布文件与运行配置保留检查通过，备份与完整验证见[当前部署记录](</Users/rhywun/Desktop/直卡支付协议/artifacts/production-release/deployment-status.json>)。本轮部署未发起真实付款。

首次核对时的本地／生产差异包括支付协议、设备元数据、遥测发送器、事件目录和上一轮 ekey 辅助函数；本次又新增了前后端遥测采集器、事件端点和真实 UI 触发，均未部署。具体摘要与测试范围见[最终验证记录](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261114-half/verification.json>)。
