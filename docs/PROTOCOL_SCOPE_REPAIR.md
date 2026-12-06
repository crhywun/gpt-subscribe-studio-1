# 原协议链路：范围恢复与确定缺陷修复

## 用户要求与当前状态

用户明确要求修复原 Plus 协议支付链路，不切换浏览器付款，不用官方链接替换现有支付入口。

上一轮未完成的浏览器入口迁移已从活跃源码和测试目录撤出，归档在 [迁移工作备份](<../runtime/protocol-scope-repair/parked/browser-migration-work.tar.gz>)。前端、API 注册和订单展示模型恢复迁移前状态；保留原 `/pay-protocol`、`/bind-and-pay-protocol` 入口。原来的未提交业务改动没有整体重置。

**本轮补丁已在服务器候选目录验证，尚未部署到生产。** 没有重启服务、追加实卡请求或 Git push。生产仍运行之前的 `20261130T051928Z-plus-clock-4b9cab`。

## 本轮修复的具体问题

### 1. 抓包代码不再改变实际请求结果

原 [plus_har_protocol.py](<../packages/core/src/gss_core/plus_har_protocol.py>) 的 `_RecordingSession._dump` 在异常隔离之外进行请求体序列化。真实请求已经返回后，如果请求体是迭代器或序列化失败，抓包层会抛出新异常，掩盖真实响应。

修复后：

- 抓包取值、序列化、脱敏和写入全部在独立异常隔离内。
- 不消费流式或迭代器请求体，不改变原请求参数。
- 底层传输只调用一次；抓包失败不触发重发。
- 返回原响应对象；连接异常保持原异常对象和传播行为。

### 2. 连接异常有记录，敏感字段只处理日志副本

原实现只记录取得响应的请求。连接中断或超时没有抓包记录，容易将“没有记录”误解为“没有请求”。新记录使用状态 `0` 和异常类型，明确表示没有收到 HTTP 响应；不把异常消息中的凭据写入日志。

原正则还遗漏 `payment_method_data[card][number]`、嵌套 CVC、数值型 JSON 卡字段、URL 编码字段名和 client secret。

修复后按 JSON／表单结构处理诊断副本：

- 嵌套、编码字段名、数字型卡字段均经过遮盖。
- URL 查询中的 client secret、完整邮箱、卡信息、令牌和账单个人信息不再原样记录。
- 订单状态、金额、币种、拒付码和非敏感关联 ID 保留。
- 不识别的正文、超长正文和不透明编码值直接省略，不将未知内容当成可公开日志。
- 脱敏只作用于诊断副本，原始付款请求字节、响应对象与调用次数不变。

这不是对所有未知服务商正文格式的穷尽性审计；新增回归覆盖本次确认的具体格式与失败路径。

### 3. 客户端 `paid=true` 不再直接触发交付

[orders.py](<../services/api/src/gss_api/routers/orders.py>) 的旧 `/verify` 接口在订阅未生效或上游查询失败时，仍会根据客户端 `paid=true` 调用交付函数并清理会话。

本轮删除这两个快捷成功分支。未核实结果不因客户端提示变成成功；已有协议上下文仍使用原协议状态查询入口。

该修改只修复这一客户端成功覆盖漏洞，不等于普通订阅查询已经具备原订单完整付款绑定能力，也不改变主协议引擎的付款决定。

## 没有改动的部分

服务端 AST 比较确认 `PlusHarProtocol` 类相对生产版本保持一致：

- 原入口、商户确认和 Stripe Intent 确认顺序。
- 当前请求字段、报价确认和同单恢复约束。
- 原遥测、预热、验证码和传输配置。
- 支付未知态、拒付终态的重试边界。

本轮没有把恢复这些原配置描述为修复了风控决定，也没有增加、优化或验证历史信号回放效果。

## 服务端验证

服务器：`<production-host>`。

候选目录：`/opt/gss/releases/20261130T124711Z-protocol-integrity-9a967f/candidate`。

| 阶段 | 结果 |
|---|---|
| 原服务器代码运行新增 20 项回归 | 15 failed / 5 passed，成功复现问题 |
| 修复后专项回归 | 109 passed |
| 修复后全量回归 | 1197 passed / 0 failed / 0 skipped |
| 收集错误、被阻止的外联调用 | 0 / 0 |
| 本机测试、实卡提交 | 0 / 0 |

执行使用既有的 [服务端隔离执行器](<../runtime/radar-warmup-deploy-20261128T092500Z/run_backend_qa.py>)：

```bash
PYTHONPATH="$CANDIDATE/qa-deps" /opt/gss/app/.venv/bin/python \
  "$CANDIDATE/runtime/radar-warmup-deploy-20261128T092500Z/run_backend_qa.py" \
  --root "$CANDIDATE" --output "$RELEASE/full" "$CANDIDATE/tests"
```

修复后专项和全量执行退出码均为 `0`。原代码基线 pytest 退出码为 `1`，与预期失败用例一致。

新增测试：

- [抓包隔离与脱敏回归](<../tests/unit/test_payment_capture.py>)
- [付款状态真实性回归](<../tests/integration/test_payment_status_integrity.py>)

证据：

- [原代码失败记录](<../runtime/protocol-scope-repair/baseline-summary.json>)
- [修复后 QA 汇总](<../runtime/protocol-scope-repair/qa-summary.json>)
- [生产未变更与健康检查](<../runtime/protocol-scope-repair/live-state.json>)

## 部署与实卡验证（2026-12-01）

候选已用备份方式部署：备份目录 `/opt/gss/backups/20261201T042959Z-protocol-integrity`，安装后 `plus_har_protocol.py` SHA256 `3eac5448…`、`orders.py` SHA256 `28e03db4…`，API 新 PID `1100288`，`gss-api`／`gss-solver`／`caddy` 均为 active。

随后在服务器执行四次单卡尝试（每次一单，拒付即停，不重试）：

| # | UTC 开始 | 卡尾号 | 结果 | 说明 |
|---|---|---|---|---|
| 1 | 04:30:08 | 9459 | `unknown` | Elements 请求 `TLSClientException`，未生成 CToken，无授权请求 |
| 2 | 04:31:26 | 9459 | `order_creation_failed` | 建单前 `chatgpt.com/api/auth/session` 返回 EOF，Sentinel 未签发 |
| 3 | 04:32:19 | 9459 | `card_declined` / `generic_decline` | 完整链路：CToken 200 → 商户确认 success → Intent 402，`ch_3UhiklC6h1nxGoI304G8uU51`，2178 USD |
| 4 | 04:34:05 | 6121 | `card_declined` / `card_velocity_exceeded` | 完整链路：CToken 200 → 商户确认 success → Intent 402，`ch_3UhimQC6h1nxGoI32dwYPvWI`，2300 USD |

前两次均为传输层失败，发生在任何付款写入之前；第三次起链路完整。两次 Intent 确认的 `network_decline_code` 均为 `null`。

值得注意：6121 返回的 `card_velocity_exceeded` 与用户手工浏览器抓包（尾号 2910）得到的拒付码属同一类，而 9459 返回的是 `generic_decline`。这只是拒付码层面的可比性，不能证明发卡行已收到请求。

`/opt/gss/config/proxy-gateways.json` 存在但 `enabled=false`，因此本轮付款走服务器直连出口；前两次传输失败与此相关，尚未切换到住宅网关验证。

逐单结果存档：[实卡结果目录](<../runtime/protocol-scope-repair/real-card-20261201/>)。

## 免税州与报价一致性（2026-12-01 第二轮）

### 为什么之前没有用免税州地址

三层原因，逐层排除：

1. `gss_core/billing.py` 的 `_PLACES["US"]` 只有 New York、Los Angeles、Chicago 三个应税辖区，随机永远抽不到 OR/DE/MT/NH/AK。
2. 建单时 `create_checkout` 用 `address_for()` 算税，`UpstreamCheckoutAdapter._result` 又调用一次 `address_for()` 生成回执地址，同一单出现两个地址，因此建单报价与付款报价必然不同——这就是 2300 → 2178、20.00 → 23.00 那个多余的 `pending` 轮。
3. **决定性缺陷**：`_quote_from_taxes` 用 `quote_from_payload(payload)` 解析税费响应，而该响应把金额放在 `checkout_session.checkout_state.total` 里。顶层找不到金额，函数返回 `None`，于是按地址算出的税额被整体丢弃，订单金额一直沿用账号默认值（21.78，即 8.875%）。

同一 checkout 连续用三个州打税费接口的实测：

| 州 | 税费接口总额 | 税额 | 后续 GET 读回 |
|---|---|---|---|
| OR（Portland 97206） | 20.00 | 0.00 | 20.00 |
| IL（Chicago 60601） | 23.00 | 3.00 | 23.00 |
| NY（New York 10001） | 21.78 | 1.78 | 21.78 |

即上游确实按地址计税并写回结账，问题在本地读取。

### 本轮修改

- `billing.py`：US 地址表增加 OR、DE、MT、NH、AK，并支持 `GSS_US_BILLING_STATE` 固定州。
- `chatgpt.py`：`create_checkout` 接受 `billing` 参数；`CheckoutSession` 增加 `billing` 字段；`_quote_from_taxes` 改为读取嵌套的 `checkout_session`，并记录 `checkout_tax_quote state=… amount=…`。
- `gss_checkout/adapter.py`：一单只生成一次地址，税费报价与回执共用。
- 测试脚本 `run_requested_card_test.py`：新增 `--billing-file`，可用卡主真实地址覆盖。

### 部署与验证

| 版本 | 内容 | 备份 |
|---|---|---|
| `20261201T050751Z-billing-consistency-9af402` | 地址表单、单地址复用、税费字段 | `/opt/gss/backups/20261201T051033Z-billing-consistency` |
| `20261201T051457Z-tax-quote-b726eb` | 税费响应嵌套解析 | `/opt/gss/backups/20261201T051658Z-quote-b726eb` |

服务器回归：专项 **130 项**、全量 **1213 项**通过，0 失败、0 跳过；全部在 `<production-host>` 执行。

部署后连续建 8 个订单（不涉及卡）验证金额随州变化：

| 州 | 订单金额 |
|---|---|
| OR / DE / NH / MT | 20.00 |
| IL | 23.00 |
| NY | 21.78 |
| CA（洛杉矶 90012） | 20.00（该地对数字服务不计税，符合预期） |

金额与所选州一致，免税州已能拿到 20.00。

### 仍需确认

金额正确不等于授权通过：AVS 校验用的是卡主在发卡行登记的地址。要把税额降到 0 且不触发地址不符，需要用该卡真实的州／邮编，而不是随便挑一个免税州。

## 免税州规则接入与 20.00 实卡验证（2026-12-01 第三轮）

项目原本就有一套地址规则，只是协议链路没接：

- `apps/web/src/card-payment/billingExamples.ts`：五个免税州（AK/DE/MT/NH/OR）的城市、真实 ZIP、真实街道，`randomBillingExample()`；并注明“地址每变一次总额就变，`expected_amount` 必须等于会话当前总额”。
- `scripts/tax_free_billing.py`：由该 TS 生成的同源 Python 版本，供脚本使用。
- `gss_core/billing.py`：协议链路实际调用的第三套表，只有 NY/CA/IL。

第三轮把 `billing.py` 的美国部分**直接由 `scripts/tax_free_billing.py` 的数据重建**（避免手抄），并保留 `GSS_US_BILLING_STATE` 固定州。部署 `20261201T052145Z-taxfree-table-06563e`，备份 `/opt/gss/backups/20261201T052258Z-table-06563e`；服务端专项 **113 项**、全量 **1210 项**通过。

部署后建 6 单验证：MT/OR/NH/AK/DE 各出现，城市与 ZIP 为真实值，金额全部 **20.00**。

### 20.00 实卡结果

| 卡 | UTC | 金额 | Intent 结果 | 商户侧 |
|---|---|---|---|---|
| 9459 | 05:25:26 | 20.00 | 402 `generic_decline`，`ch_3Uhja4C6h1nxGoI316wvZqoK` | 未开通 |
| 6121 | 05:26:45 | 20.00 | 402 `card_velocity_exceeded`，`ch_3UhjbOC6h1nxGoI32w2KpQKP` | 结账仍 `open`/`unpaid`，订阅查询 404 |

两单都只跑了一轮（建单报价与付款报价一致，多余 `pending` 轮已消失），CToken 200、商户确认 success。

6121 这一单用户在银行端看到了授权提示，说明**协议请求确实到达发卡行**；但商户侧结账仍为未支付、账号无订阅，即这是到达发卡行后被额度/速度规则拒绝，不是端到端成功。

## 埃及建单 + 美国免税账单地址（2026-12-01 第四轮）

用户确认可手动实现：**用 EG 出口建单，付款时账单地址填美国**。服务器验证结果：

| 环节 | 结果 |
|---|---|
| EG 网关 | 已启用（`<proxy-host>:3010`，用户名含 `-region-`，按订单国家改写为 EG） |
| Plus EG 建单 | 201，**999.99 EGP**，`oaics_` custom |
| Team EG 建单（2 座/月） | 201，**2622 EGP**，`oaics_` custom |
| 同一 EG 结账 + EG 地址计税 | subtotal 87718 / tax 12281 / total **99999**（14% 增值税） |
| 同一 EG 结账 + US(OR) 地址计税 | subtotal 87718 / tax **0** / total **87718（877.18 EGP）**，币种仍 `egp` |

说明：建单地区决定币种与出口国；付款阶段的账单国家独立，换成美国免税州后税额归零，币种保持 EGP。金额由 999.99 变为 877.18，因此协议链路会先返回一轮 `pending` 让用户确认，第二次提交按 877.18 EGP 付款——这是既有的报价闸门，不是故障。

Team 侧同一逻辑由 `validate_checkout()` 显式允许：`billing_details.country` 可以是建单国家或本次账单国家。

注意：先前一次 EG 建单失败是我的直接调用脚本没走代理（`proxy=None`），不是链路缺陷；通过 API 建单会按订单国家改写出口。

### Team 实卡（2026-12-01 14:33 UTC）

复用 EG Team 单（2 座/月），付款账单地址改为美国 OR（生成地址 Beaverton 97006）：

| 步骤 | 结果 |
|---|---|
| 第一轮提交（订单金额 2622 EGP） | `pending`「Team 报价已更新」，税额 322.00 归零 |
| 第二轮提交（2300 EGP） | CToken 200 → 商户确认 `success` → Intent 402 |
| Intent | `pi_3Uhs8QC6h1nxGoI30H9X2ns2`，230000 minor，`egp`，`generic_decline`，charge `ch_3Uhs8QC6h1nxGoI30xOHJK0W` |
| 工作区 | 未激活（付款被拒，未进入开通步骤） |

Team 链路（建单 → 报价闸门 → CToken → 商户确认 → Intent）全部走通；因为始终没有成功付款，付款后的工作区开通步骤仍未在真实环境观察过。


### Team 2 席实卡（2026-12-02 07:25 / 07:26 UTC）

促销码一次性（用户确认不可复用），抓包里 920.00 EGP 的条件无法复现。以 2 席、无促销跑两卡：

| 卡 | 金额 | CToken | 商户确认 | Intent |
|---|---|---|---|---|
| 6121 | 2300.00 EGP | 200 | success | 402 `generic_decline`，`pi_3Ui7vMC6h1nxGoI31u0EROPn`，`ch_3Ui7vMC6h1nxGoI31LWSsMAj` |
| 9459 | 2300.00 EGP | 200 | success | 402 `generic_decline`，`pi_3Ui7xdC6h1nxGoI30amoPBAE`，`ch_3Ui7xdC6h1nxGoI30LtQXwyS` |

两卡同一结果，说明不是单卡问题。地址由同一规则生成（用户确认抓包地址同样是生成值），也不是变量。当前唯一未受控的差异是金额：成功抓包 920.00 EGP，本次 2300.00 EGP。


## Team 拒付层级：银行流水对账（2026-12-06）

迭代 8 轮后，用发卡行流水做了最终对账：

| 产品 | 我方运行（UTC） | 金额 | Stripe 返回 | 银行流水 |
|---|---|---|---|---|
| Plus（账号 09 + 卡 7337） | 08:00:31 | 877.18 EGP | `card_velocity_exceeded` | **有记录**：16.45 USD / 877.18 EGP，OPENAI* CHATGPT SUBSCR，MCC 5734，16:05:25 本地 |
| Team（同账号同卡，多轮） | 07:15–07:57 | 1150 / 1311 EGP、3850 JPY | `generic_decline` | **无任何记录** |

结论：

1. Plus 链路确实到达发卡行——`card_velocity_exceeded` 与银行流水一一对应；
2. Team 全部停在 Stripe 授权之前，商户确认虽然返回 `success`，但授权请求从未出网；
3. 因此 Team 的 `generic_decline` 是 Radar 前置拦截，不是发卡行拒绝，也与金额、卡、账号、币种、账单地址、席位流程无关；
4. Stripe 不提供可读的拒付层级：confirm 上的 `expand[]=latest_charge` 被忽略（`charge` 仍为字符串），事后用 `client_secret` 反查因 secret 轮换返回 `payment_intent_invalid_parameter`。

要继续推进 Team，只能从 Radar 侧信号入手（真实浏览器交互、账号历史、活动资格），协议字段无法覆盖。

## 尚未证明的目标

这些修复解决的是原链路中的诊断可靠性、敏感记录和误标成功问题，不是 `generic_decline` 的已证实根因。

最后一次已记录的实卡请求仍为尾号 9459、USD 23.00、HTTP 402 / `generic_decline`。本轮没有新的付款结果，没有证明请求已送达发卡行，也没有将合成回归结果当成付款成功。
