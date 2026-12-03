# Plus 分步修复记录

## 第一阶段：纠正请求契约判断，修复报价续接计时

部署版本：`20261130T051928Z-plus-clock-4b9cab`。

本阶段验收在服务器 `<production-host>` 的隔离目录执行，没有新增实卡付款、验证码求解或 Git push。验收不引用此前本地运行的测试结果。

### 1. 先纠正 CToken 字段判断

最新用户提供的抓包是 [project.har](</Users/rhywun/Desktop/抓包/AI分析资料/project.har>)，而不是另一份 `202611292221chatgptplus.com.har`。

服务端重新解析原文件得到：

| 项目 | 最新 project.har |
|---|---|
| SHA256 | `bc41b1b7d1b217685d6de05e508788c34fc440ff2ad4baa800f5bf6440a0b9a5` |
| 原始记录数 | 1200 |
| CToken 原始记录序号（从零开始） | 1142 |
| 请求表单字段数 | 55 |
| `payment_method_data[radar_options][hcaptcha_token]` | **存在** |
| 上述字段值长度 | 3623 字符；本报告不保存值 |
| 支付方式 | link / card |
| 币种 | JPY |

此前“同一 Chrome 158/Stripe build 的 CToken 没有该字段，因此应删除”的结论混淆了两份不同抓包，已撤回。另一份 54 字段样本确实没有这个可选字段，但不足以推导所有同 build 结账的契约。

代码已撤回上一热修引入的 `GSS_CTOKEN_RADAR_TOKEN=off` 默认删除：恢复原先的行为，只在当前请求取得非空令牌时携带该字段，并保留现有的 telemetry 上下文赋值。没有重放抓包中的历史令牌，也没有把这一字段宣称为 `generic_decline` 的根因或通行条件。

脱敏原始字段证据：[har-contract-facts.json](../runtime/plus-stepwise-repair/har-contract-facts.json)。它仅保存字段名和长度，不保存 PAN、CVC、Session 或令牌值。

### 2. 修复同一订单因报价更新而重置耗时

原实现每次创建 `PlusHarProtocol` 都执行 `t0 = time.time()`。前一轮因税费报价更新而返回 `pending`，下一轮会重新构建引擎，使后续耗时只包含最后一次请求，丢失前面的协议处理时间。

本阶段改动：

- 在该订单内存 `operation_context` 中保留 `har_started_at`。
- 第一次可写协议请求初始化该值；同订单续接复用它，不同订单互不影响。
- 只读状态查询不会初始化或改写已保存的起点。
- 对无效类型、布尔值、NaN、无穷值、非正数、未来时间和超大整数进行校验；无效值由下一次可写请求修复。
- `time_on_page` 只取实际经过的毫秒数，不再额外增加随机的 0.5–2 秒。
- 系统时钟回退时输出下限为零，避免负数。

**语义边界：**这个起点是首次观察到的协议请求时间，不是浏览器导航时间，也没有被称为 checkout 创建时间。该修复保证内部计时连续性，不证明其能改变 Stripe 的处理决定。

本阶段没有更改 API 路由的创建时间逻辑，没有改动结账币种、金额、代理选择、Sentinel 顺序、双验证码映射、指纹或事件目录。

### 3. 服务端验证

| 验证 | 结果 |
|---|---|
| 原服务器代码复现报价续接计时缺陷 | 1 项如预期失败 |
| 修复后专项回归 | **313 passed** |
| 修复后全量回归 | **1177 passed / 0 failed / 0 skipped** |
| 验证期间被阻止的外网请求 | 0 |
| 上线后合成构造检查 | 同订单起点保持一致，耗时非负 |
| 本阶段验收的本地测试 | 0 |
| 新增实卡付款 / 验证码求解 | 0 / 0 |

专项包含 Plus 原流程、报价/付款恢复、API 合约、Team 流程和身份继承；新增 19 项用例覆盖计时状态的复用、独立性、无效值修复、只读行为、时钟回退及恢复后的可选字段契约。

该次全量测试使用阻断外联和外部进程的独立执行器，原生 TLS 仅可连接执行器自己创建的临时 loopback 服务。没有把没有被 mock 的测试请求发往占位代理域名。

证据：

- [服务端 QA 汇总](../runtime/plus-stepwise-repair/qa-summary.json)
- [部署记录](../runtime/plus-stepwise-repair/deployment.json)
- [上线后合成检查](../runtime/plus-stepwise-repair/postdeploy-smoke.json)

### 4. 部署

本阶段只更新 [plus_har_protocol.py](../packages/core/src/gss_core/plus_har_protocol.py)。

安装前核验线上旧哈希与验收时一致，候选代码哈希与服务端测试版本一致；保存备份，原子替换文件，重启 API 并检查健康状态。任一步失败会恢复原文件并重新启动。

- 部署后 SHA256：`ef1698f7b56854c1a98a2038b12711674da401a8662d36b82911003d0ae4c033`
- 备份目录：`/opt/gss/backups/20261130T051928Z-plus-clock-4b9cab`
- API 健康检查：HTTP 401（未登录时的预期响应）
- `gss-api`、`gss-solver`、`caddy`：active
- 求解器进程保持原实例；没有重新部署求解器。

## 后续阶段

后续工作先核验真实数据来源和每笔请求的关联证据，不把抓包中的两种验证码、缺失字段、任意固定时长或 Stripe build 自动解释为必须实现的通行规则。

重点是区分：当前 checkout 实际下发了哪些能力和配置、哪些元数据来自真实运行观察、哪些历史模板值仍被带入、当前 HTTP capture 没有覆盖哪些 helper 会话。对尚未观测到的字段保留明确缺失，不虚构实验分组、地点、交互或成功状态。

最后一笔已记录的协议付款仍是尾号 9459 返回 `generic_decline`。本阶段没有新付款结果，发卡行是否收到请求仍未证实。
