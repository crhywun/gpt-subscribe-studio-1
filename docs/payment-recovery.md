# Plus HAR 支付恢复与防重放修复

本次修复针对两个已离线复现的问题：付款后的查询丢失 payment 阶段／Intent 状态，以及 checkout 延迟更新时重复 POST 再次创建 ctoken、再次确认 Intent。已发布到 https://plus.jsontrade.com，生产版本为 `20261115T140212Z`；实际生产依赖栈下 441 项回归通过，服务端鉴权健康与静态资源检查通过，完整记录见[生产部署记录](</Users/rhywun/Desktop/直卡支付协议/artifacts/production-release/deployment-status.json>)。

## 金融写入边界

| 操作 | 发出前保存的标记 |
|---|---|
| 创建 confirmation token | token_started |
| 商户 checkout/confirm | app_confirmation_started |
| Stripe PI／SI confirm | stripe_confirmation_started |

标记、当前已核实金额、设备与已知令牌／Intent 在现有订单内存上下文中保存，使用同一上下文的写边界锁检查和设置。标记在网络调用前设置，响应丢失也保持。返回的 token、Intent 与返回地址立即写回上下文。

后续请求先读取原 checkout／Intent。已发出的步骤保持查询，不重建 ctoken 或重复确认。恢复期间沿用已核实的原付款金额，旧 checkout 页面报价不覆盖该金额。

旧上下文没有写边界记录时保守地查询原状态，不把缺失标记当作未发送的证据。此修复使用现有进程内 vault；未新增金融凭据的磁盘持久化。服务重启后的凭据生命周期仍由现有 vault 规则处理。

## 查询结果与明确续跑

| 原状态 | 返回状态／阶段 | 再次付款 POST |
|---|---|---|
| Intent succeeded，checkout 尚未更新 | pending / payment，保留 succeeded | 查询原结果 |
| Intent processing／requires_capture | pending / payment，保留实际状态 | 查询原结果 |
| Intent requires_action | challenge_required / payment | 保持原验证状态 |
| Intent requires_payment_method／canceled | card_declined / payment | 返回已核实失败 |
| 已发出的步骤响应丢失 | unknown 或可核实的新状态，保留 setup／payment 阶段 | 不重放该步骤 |
| token 已返回、商户确认尚未发出 | pending / setup，resume_allowed=true | 继续原 token，商户确认发出一次 |
| 原 Intent requires_confirmation、Intent confirm 尚未发出 | pending / payment，经检查后 resume_allowed=true | 仅确认原 Intent 一次 |
| checkout 已完成、订阅待生效 | pending / payment | 查询订阅 |

付款继续条件由服务端生成。对 PI 核对同一 Intent ID、金额、币种、原 token、已核实报价和本次确认上限；对 SI 要求同一 Intent 与已核实 0 元。GET 始终不确认付款。之后的明确 POST 再查询一次状态，仍满足条件才发出尚未发送的确认。

前端仅在服务端 resume_allowed=true 且 pending/setup 或 pending/payment 时开放这一继续入口，沿用原 attempt_id。普通 processing、requires_action、unknown 或已发出的确认继续保持查询。

## 确定结果与错误恢复

明确的拒付、商户拒绝保存为当前订单终态，后续查询和 POST 返回原结果。商户明确拒绝在 API 中进入 failed。读取 checkout／Intent 或会话恢复失败时保留原 setup／payment 阶段及最后已知 Intent 状态；网络异常转为可查询的 unknown 结果。

## 验证

新增测试直接覆盖默认 HAR 引擎及实际 FastAPI 付款端点，未借用钉在 legacy 引擎上的 API 回归替代。共享假上游跨多个新协议实例保存状态，覆盖：

- 非零 PI 与 0 元 SI 的延迟结账状态，连续 GET／POST 后三项金融写入各一次。
- token、商户确认、Intent 确认的响应丢失，发送前检查标记已存在。
- 状态、阶段和 attempt_id 保留，拒绝与验证状态不回退到可重新付款的 checkout。
- 中断在尚未发送的步骤时明确续跑原 token／Intent；金额、币种、ID、确认上限不匹配时不发送。
- checkout／Intent 查询失败、旧上下文缺少边界记录、确定拒绝后的恢复。
- 前端只开放后台核实的续跑入口，沿用原尝试，不重复记为新提交。

完整回归：后台 **441** 项通过，前端 **23** 项通过，TypeScript 与 Vite 构建通过。新增后台恢复检查 34 项、前端检查 2 项；无失败、无错误、无跳过。

离线检查阶段未提交真实付款。本次生产部署已完成一次 API 重载，运行配置与凭据保留，旧的进程内订单／重登缓存随重载释放；本轮部署未提交真实付款。机器可读结果与当前源文件摘要见[验证记录](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261114-half/payment-recovery-verification.json>)，完整后端结果见[回归 XML](</Users/rhywun/Desktop/直卡支付协议/artifacts/har-audit-20261114-half/payment-recovery-tests.xml>)。主要实现为[协议状态机](</Users/rhywun/Desktop/直卡支付协议/packages/core/src/gss_core/plus_har_protocol.py>)、[API 状态映射](</Users/rhywun/Desktop/直卡支付协议/services/api/src/gss_api/routers/protocol_cards.py>)和[前端续跑判定](</Users/rhywun/Desktop/直卡支付协议/apps/web/src/card-payment/protocolBind.ts>)。
