# 实际付款遥测接入

此实现接入本项目 Plus 协议支付与真实前端动作。HAR 用于字段结构比较；付款路径已经停止按目录回放历史 SDK／RUM 事件。生产尚未部署，本地检查结果另存。

## 采集入口

- 支付面板展示：`page_shown`。
- 资料从校验失败变为通过：`billing_completed`、`payment_method_completed`；只记录完成状态和账单国家代码。
- 有效提交：浏览器生成 `attempt_id`、`document_id`，同付款 POST 一起传递；发出 `submit`。
- 查询：沿用原付款尝试，只采本次查询的 HTTP／浏览器耗时。
- 成功展示：真实结果页提交渲染后发出 `result_shown`；API 还会核对订单最终状态与 `protocol_saved_result.state=paid`。服务端收到付款成功本身不会生成展示事件。
- 浏览器 CSP：监听实际 `securitypolicyviolation`；没有违规就没有这类报告。

付款输入仍使用现有协议面板。新采集器的接口不接受卡号、CVC、完整账单、access token 或 client secret。

## HTTP 与浏览器性能

`ObservedSession` 包在实际 web／Stripe Session 外，独立于 `GSS_HAR_CAPTURE`。记录实际返回或原异常，调用内层传输一次，不做重试。遥测发送地址被排除，避免自触发。

协议请求保存单调时钟耗时、wall clock 起止、HTTP 状态、异常类型、响应 request-id、规范化路由、span／attempt／document 标识。支持的 libcurl 信息为 NAMELOOKUP／CONNECT／APPCONNECT／STARTTRANSFER／TOTAL_TIME，单位转为毫秒。APPCONNECT 是 TLS 完成时间，与浏览器 secureConnectionStart 的含义不同。

浏览器请求保存本项目付款 POST／查询 GET 的实际耗时。能取得本上下文的 PerformanceResourceTiming 时，保存其 13 个字段及 performance.timeOrigin；取不到时保留调用耗时。此数据不冒充 Stripe iframe 的资源性能。后端请求保留 runtime=protocol，前端保留 runtime=browser。

## 封包与发送

| 通道 | 内容 |
|---|---|
| `/ces/v1/rgstr` | 实际 UI 事件；Statsig 4.0.0 gzip 封包，真实事件计数、固定 session ID、稳定事件 ID；来源 gss_web |
| `/ces/statsc/flush` | counters／histograms；同名同 tags 汇总，耗时来自测量 |
| `/ces/v1/telemetry/intake`，text/plain | 本次实际开始、结果、错误等协议运行日志，JSONL；来源 gss_protocol |
| 同一路径，application/reports+json | 实际 CSP 浏览器报告；去掉 URL 查询、用户信息与已知动态 ID |

Stripe HTTP 操作额外使用 `stripe_client_operation_started`、`stripe_client_operation`、`stripe_client_operation_duration_ms`，明确标记 runtime=protocol、kind=http。商户付款确认有 `checkout.confirm.started`／`checkout.confirm.outcome`。HTTP 2xx 与最终付款状态分别记录。

源 HAR 的 intake 还包含 refresh 和权限观察日志。这些记录不被当作每笔付款的固定步骤回放。

发送在响应后的 BackgroundTasks 中执行。每条通道一次有界发送，timeout=1.5 秒；指标每批最多 128 条，其余最多 32 条。仅 HTTP 2xx 计为 sent，包括 202。此计数是传输接收状态，不代表已验证服务商内部索引。

失败消息留在有界 outbox，下次触发发送时沿用事件 ID。付款请求与遥测重试互相独立。并发发送以订单级标记互斥，确认只删除对应批次，保留期间新到的数据。

## API

`POST /api/orders/{id}/bind-and-pay-protocol` 新增可选 UUID 字段 `attempt_id`、`document_id`，原调用保持兼容。结果附 `telemetry` 摘要；状态查询沿用该尝试。后续已补[状态恢复与金融写操作防重放](</Users/rhywun/Desktop/直卡支付协议/docs/payment-recovery.md>)：后台仅对核实未发出的原步骤返回 `resume_allowed=true`，前端明确续跑保留原 attempt_id。

`POST /api/orders/{id}/checkout-telemetry` 接收 `events`，每批 1～32 条。每条包含允许的事件名、UUID event_id／document_id，可带 attempt_id、revision、observed_at_ms、billing_country，或受限的 browser sample／CSP report。额外字段与未知事件名被校验拒绝。该端点不会创建付款上下文或执行付款。

浏览器时间戳单独标记来源；偏离服务端接收时间超过一小时则使用服务端接收时钟。事件按 ID 与语义去重，React effect 重复执行不重复记为付款动作。

摘要包含 attempt_id、各通道 pending／sent／failures、dropped、span_count。不会返回用户身份或请求内容。

## 生命周期与开关

- `GSS_HAR_TELEMETRY=off`：关闭采集与发送。
- `GSS_CHECKOUT_TELEMETRY_DELIVERY=off`：保留采集，关闭外发；测试默认采用此设置。
- 每订单每通道最多 256 条，诊断 span 最多 128 条，去重键最多 2048 个。
- API outbox 最多 2048 个订单、30 分钟 TTL；只保存白名单事实与非凭据身份。付款完成后原 vault 清理逻辑继续执行。
- 正常响应后的发送任务使用本次仍在作用域内的 session／代理。后续成功页面事件若原 vault 已清理，使用公开采集传输与保留的非凭据身份；其接受与失败以实际响应统计，不补存 session 或代理凭据。

## 检查边界

回归覆盖失败隔离、实际 libcurl loopback 发包与计时、gzip／JSONL／CSP MIME、202 确认、去重、尝试关联、只读查询、旧 RUM 不进入付款发送路径、敏感字段隔离和成功事件服务端门控。

本次没有重放历史付款，没有创建新付款，也没有重启或改写生产服务。实际服务商摄取状态与真实浏览器执行仍以部署后的运行记录为准。
