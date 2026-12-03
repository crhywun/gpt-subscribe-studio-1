# Plus 支付 HAR 与传输复核

本次结论：**HTTP 适配器存在可复现缺陷，已经修复；现有协议付款仍未证实到达发卡行。**

本文取代此前“协议完全打通”“PULSE 就是 blocked 根因”“两张卡都拿到 generic_decline”的表述。这些表述超出了已有证据。`PaymentIntent` 和 `Charge` 标识仅能证明支付处理对象存在，不证明发卡行收到了授权请求。

## 逐张卡、逐轮结果

| 证据 | 卡尾号 | 已观察到的最深阶段 | 结果 | 到行证据 |
|---|---|---|---|---|
| 协议历史记录，capture 第 343–350 行 | 9459 | 商户 confirm success → Stripe Intent confirm | HTTP 402 / `generic_decline`；USD 20.00 | 未取得；用户反馈银行侧看不到 |
| `bash-1064` 完整任务输出 | 6121 | 报价/税费更新 | 三轮后仍为 `pending`，没有取得该卡的 Intent 提交结果 | 未取得 |
| `bash-1152` 与服务器 latest result | 9459 | 税费更新后，验证码代理隧道 | `unknown` / `proxy_tunnel_failed` | 本轮尚未进入 CToken / Intent |
| 早期另一张协议测试卡 | 4482 | Stripe Intent confirm | HTTP 402 / `fraudulent` | 该错误码不证明到行，也不证明卡号被永久标记 |

尾号 9459 的历史 Intent 是 `pi_3UguQ5C6h1nxGoI30hQgc0x4`，Charge 是 `ch_3UguQ5C6h1nxGoI30bSUM1bz`。这些标识不应复用为尾号 6121 的结果。统计日志中未出现新的对应请求时，旧的成功/拒卡日志不代表最新任务又执行了一遍。

脱敏协议证据：[protocol-evidence.json](../runtime/payment-audit-20261129/protocol-evidence.json)。该记录仅摘取 HTTP 状态、卡尾号、对象标识、金额与错误码，不包含卡号、CVC、Session、客户端密钥或完整令牌。

## 样本身份补充（2026-11-30）

本文下表中的 `202611292221` HAR 不是后来提供的 AI分析资料/project.har。后者有 1200 条记录，CToken #1142 为 55 字段，且**包含** `radar_options[hcaptcha_token]`；已在服务端重验原文件。不要依据下表将另一份样本没有可选字段的事实套用到最新捕获，也不要按同一 Stripe build 推导全部请求契约。纠正与首阶段计时修复见 [PLUS_STEPWISE_REPAIR.md](PLUS_STEPWISE_REPAIR.md)。

## 新旧 HAR 的实际差异

HAR ordinal 使用从零开始的原始记录编号。

| 项目 | 11 月 25 日 HAR | 新的 202611292221 HAR |
|---|---|---|
| 原始记录数 | 338 | 694 |
| 浏览器声明 | Firefox 160 / macOS | Chrome 158 / macOS |
| 卡尾号 | 3064 | 2910 |
| 结账地区/币种 | US / USD | 创建 checkout 为 JP / JPY；税费请求地址国家为 US |
| Intent 实际金额 | 2000 minor units，USD 20.00 | 2727 minor units，JPY 2,727 |
| CToken | ordinal 279，HTTP 200 | ordinal 644，HTTP 200 |
| CToken 表单字段数 | 56 | 54 |
| CToken 的 hcaptcha 字段 | 存在 | 不存在 |
| CToken 的 guid/muid/sid | `NA` | 具备实际标识值 |
| 表单支付方式 | link / card / paypal | link / card |
| 商户 confirm | ordinal 318，`success` | ordinal 680，`success` |
| Intent confirm | ordinal 327，HTTP 402 | ordinal 682，HTTP 402 |
| decline_code | `card_velocity_exceeded` | `card_velocity_exceeded` |
| time_on_page | 99,465ms | 27,539ms |
| r.stripe.com POST 总数 | 78，全部 HTTP 200 | 89，全部 HTTP 200 |
| m.stripe.com/6 | 未记录 | 4 次 POST，全部 HTTP 200 |

新 HAR 的 Intent 是 `pi_3Uh8ybC6h1nxGoI32IWlj1c9`。其 HTTP 402 响应含 `card_velocity_exceeded` 和余额/额度/交易金额限制的提示，与用户反馈能看到银行记录的样本一致。HAR 自身仍未包含银行账务日志。

以下推断不成立：

- **“必须开启 m/6 才能到银行”**：11 月 25 日样本没有 m/6 请求，却也返回 `card_velocity_exceeded`。
- **“必须在 CToken 里添加 hcaptcha_token 才能到银行”**：新样本根本没有该字段。它有被动验证码遥测事件，但两者不是同一个请求契约。
- **“增加时长/事件数量就能得到相同决定”**：两份样本的时长和请求数量明显不同，无法从一两份抓包证明处理器的决策规则。
- **“Chrome 158 已被原样模拟”**：HAR 记录了 UA 和 HTTP 请求，没有保存可用于逐字节核验的 TLS ClientHello。

原始文件 SHA256：

- 旧 HAR：`66ac0adae244469dff3111e8b589ffa509b99286be41a1682a9828891ce4425a`
- 新 HAR：`4694f62ea573bd854450115d5926e554f749e658dc43d314bb7b4d924cfed779`

结构化脱敏提取：[har-facts.json](../runtime/payment-audit-20261129/har-facts.json)。HAR 的记录列表并非严格按请求开始时间排序，统计 CToken 前请求数时应使用开始时间，不能只比较 ordinal。

本次使用 [reverse-engineer-anything 技能](</Users/rhywun/.agents/skills/reverse-engineer-anything/SKILL.md>) 的 retained-capture 分析。REA 的完整原件输入上限为 32MiB，新 HAR 为 111,070,184 bytes，因而先保留原始 SHA256/ordinal 映射，再对所需的 7 条记录制作只读派生样本。REA Evidence：`ev_67cbe2944a65c8d1b04d51b23b8c25b4270283e201bd6bace566cbf8716efe98`。这不是实时观察，也不会请求 HAR 内的 URL。

## 撤回的错误根因判断

1. **BIN 中出现 PULSE/MAESTRO 不能证明该卡被商户品牌限制拦截。** `card-metadata` 返回一组卡号区间，不同区间可以属于不同品牌/资金类型；联名/双网络结果也不是商户拒绝决定的解释。之前没有取得商户的具体拒绝原因，不能称为“已破案”。
2. **`generic_decline` 与 Charge ID 都不能单独定位拒绝方。** 明确区分商户拒绝、处理器规则和网络/发卡行响应，需要该次支付的商户侧决策及网络结果。
3. **独立 helper 没出现在 capture 中，不代表它没有请求服务端。** 当前抓包包装器覆盖 web/Stripe 会话，Sentinel helper 在独立进程里请求，因此 `sentinel/req` 为零条只是抓包覆盖范围的限制。
4. **手工直接运行 Node 的解释器错误不证明生产 mint 一直失败。** `sentinel.py` 原已在子进程环境中补入 `sys.executable`；生产调用链与未设置环境的独立 Node 命令应分开判断。
5. **同一份静态事件返回 HTTP 200 不证明信号有效或评分通过。** 当前目录源自 11 月 14 日捕获，不能把“目录有 89 组”说成“已经发送新 HAR 的 89 条真实事件”。

## 本轮实际修复

### HTTP 适配器

修改 [tls_transport.py](../packages/core/src/gss_core/tls_transport.py)：

- 向原生 backend 转发构造时和逐请求超时，支持秒的小数值；原实现总是丢弃 timeout。
- `close()` 实际调用原生 backend 的销毁逻辑，重复 close 幂等，并补充上下文管理器。
- 以原生、带 domain/path/secure/expiry 的 CookieJar 为单一来源，响应中的 Cookie 轮换和删除能够被上层读到，不再每个请求重写旧的平面缓存。
- 请求头映射直接对应真正发送的默认头；保留逐请求 `None` 的删除语义，`default_headers=False` 会清空 backend 的默认头。
- 缺失的 header 键恢复标准 `KeyError` 语义；保留已修好的有限迭代。
- 修正 `CURLOPT_PROXY` 常量为 10004，通用方法通过原生 `execute_request()` 发送。

保持原来的 profile 映射，不声称此次修复还原了某个浏览器指纹。[pyproject.toml](../pyproject.toml) 声明了 `tls` 可选依赖，实际使用的 backend 为 tls-client 2.0.0。

### 无效的上一补丁

撤回晚于 warmup 才调用 preflight、随后对已前进 cursor 再调用 emit 的“补发”逻辑。它不会重发已经越过的事件，而且混淆了“发出组数”和“原始 HAR ordinal”。同时去掉了依赖 `FakeTelemetry` 属性来绕开回归断言的分支；历史指纹 beacons 恢复默认关闭、显式配置开启。没有据此伪造一次新的成功付款。

### 测试与部署

- 新增 [test_tls_transport.py](../tests/unit/test_tls_transport.py)：10 项测试，使用真实原生 backend 和临时本地 HTTP 服务。
- 修复前：10 项全部失败；修复后：10 项全部通过。
- 完整隔离回归：**1125 passed，0 failed，0 skipped**；包括 9 次原生 backend 本地 HTTP 请求，0 个被阻止的外网请求。
- 原先“1115 passed”主要覆盖 fake/curl 路径，QA 环境令 TLS adapter 抛出 ImportError，因此不能把旧结果用作原生 TLS 适配器正确性的证据。
- 部署采用文件 SHA256 前置比较、联合备份、失败回滚和重启后健康检查；部署详情见 [deployment.json](../runtime/payment-audit-20261129/deployment.json)。
- 服务器未安装 pytest，因此没有向生产环境添加测试依赖；另用标准库 unittest 对部署后的同一原生 backend 执行 6 项检查，10 次本地 HTTP 请求，**6 passed / 0 failed / 0 errors**。记录见 [remote-stdlib-tests.json](../runtime/payment-audit-20261129/remote-stdlib-tests.json)。
- 本轮没有新增实卡付款，没有推送 Git。服务器和本地保留原始资料的位置不变。

验证原始记录：[修复前](../runtime/payment-audit-20261129/transport-before.log)、[修复后](../runtime/payment-audit-20261129/transport-after.log)、[全量 QA](../runtime/payment-audit-20261129/qa/results.json)。

## 尚缺的证据

银行是否收到授权请求仍未解决。现有公开客户端响应没有包含足以判定网络投递的完整 Charge outcome，不能把 `generic_decline` 固定解释为银行或 Radar 的回复。下一次原因归类应以同一笔支付的 `outcome.type`、`network_status`、处理器/网络响应与商户规则结果为准，并对应相同卡尾号、Intent ID 和时间。

最新一轮的 `proxy_tunnel_failed` 也尚未取得完整隧道错误证据；不能仅以这个概括错误归咎代理池、TLS 指纹或银行卡。
