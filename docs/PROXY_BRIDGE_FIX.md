# 代理隧道错误隔离修复

部署版本：`20261129T233549Z-proxy-isolation-ba7f29`。

**已修复：单条代理连接的故障不再污染整个验证码任务。所有测试均在 `<production-host>` 服务端执行，本机未运行测试。**

## 修复前的问题

[proxy_bridge.py](../tools/llm-solver/proxy_bridge.py) 原来把目标连接拒绝、单条隧道重置、BrokenPipe 和超时统一写入 bridge 级的 `failure`。这个值不会因为后续连接恢复而清除。[server.py](../tools/llm-solver/server.py) 会在任务运行及异常退出时反复检查该值，导致一条旁支连接失败后，其他正常连接也使整次任务被判失败，并能覆盖原有的页面加载或验证码超时错误。

本次在服务器上先对旧代码运行回归，稳定复现两个失败用例：一条隧道发生重置或 BrokenPipe，另一条并发连接仍可正常收发，但旧代码把代理整体标记为失败。

## 新的错误处理

| 故障 | 处理范围 | 行为 |
|---|---|---|
| SOCKS 用户名/密码认证拒绝 | 整个任务 | 保留 `proxy_auth_failed`，立即停止，保留首个致命错误 |
| 明确的 SOCKS 协议格式错误 | 整个任务 | 保留 `proxy_protocol_error`，立即停止 |
| 合法的 SOCKS CONNECT 拒绝码 1–8 | 对应连接 | 返回 HTTP 502，记录目标与原始 SOCKS 回复码，不污染其他连接 |
| TCP 连接失败、握手 EOF 或超时 | 对应连接 | 返回 HTTP 502，记录实际故障阶段 |
| 隧道重置、BrokenPipe、转发超时 | 对应连接 | 关闭该隧道，其他现有和后续连接继续运行 |
| 无效 CONNECT 或浏览器 HTTP 探测 | 对应连接 | 返回 HTTP 400，不向上游发起连接 |
| 正常 EOF、取消和主动清理 | 正常生命周期 | 不作为全局故障；主动清理期间不生成误导性的重置诊断 |

失败的请求仍会失败。如果关键页面或脚本实际没有加载，浏览器/求解器仍会返回原本的错误，不会伪造成功结果。此次修改没有增加直连回退，也没有在转接器中更换代理凭证或 SID。

## 同时修复的诊断和清理问题

- 每条连接有独立编号，日志记录 bridge 编号、目标域名/端口、阶段、方向、异常类型、errno、SOCKS 回复码和耗时。
- 只记录白名单结构化字段，不记录原始异常文本、代理用户名/密码、请求路径/查询参数、Cookie 或令牌。
- 内存最多保留 32 条诊断，保留总数和丢弃计数；首个致命错误即使达到日志上限也会输出。
- 原有 `SolverError` 的 code、HTTP 状态、message 和已有 details 保持原值，附加有限的 `proxy_diagnostics`。
- 非预期浏览器异常仍映射为 `browser_execution_failed`，连接诊断保存在服务端日志中。
- 握手超时能够区分连接网关、协商认证方式、用户名/密码认证和目标 CONNECT 阶段。
- 握手截止时间不再包住清理操作，避免已经收到的认证拒绝在慢速关连接时被降格为普通超时。
- HTTP 200 CONNECT 响应开始发送后，不会因 drain 失败而再拼接一个 HTTP 502。
- 浏览器、身份绑定及 bridge 清理出错时，不覆盖已有的主要失败原因。

诊断事件名：`proxy_bridge_connection_error`、`solver_proxy_context`、`solver_error`、`solver_cleanup_error`。

## 服务端验证

| 验证 | 结果 |
|---|---|
| 旧代码回归复现 | 2 个用例如预期失败 |
| 修复后专项回归 | **147 passed** |
| 修复后全量回归 | **1158 passed**，无收集错误，无被阻止的外网请求 |
| 部署后真实 SOCKS/CONNECT → Stripe | HTTP 401，2.183 秒；请求未携带 Stripe 密钥，因此为预期结果 |
| 部署后真实 SOCKS/CONNECT → 验证码脚本 | HTTP 200，5.430 秒 |
| 两条真实检查连接的全局故障/连接故障 | 均为 0 |
| 本机测试次数 | **0** |
| 修复发布验证阶段的实卡提交/真实验证码求解 | **0 / 0** |

新增回归覆盖并发正常连接与故障连接隔离、后续连接恢复、固定凭证与远程 DNS、合法拒绝码、非法协议回复、EOF 和握手各阶段超时、双向转发错误、半关闭与清理、诊断限额与脱敏、原始任务错误保留、关闭失败与成功结果的正确处理。

服务端复用原发布包的独立 `qa-deps` 运行 pytest，未向生产虚拟环境安装测试依赖。候选代码先在隔离目录验证，通过后才覆盖求解器文件。API 没有重启，`gss-api`、`gss-solver`、`caddy` 均为 active。

当前保留原有的逐方向空闲超时配置；此次修复改变的是其故障作用域，未重写流量空闲计时机制。真实网络故障仍会使对应请求失败，新增诊断用于识别其具体原因。

## 部署后的 Plus 真实流程回归

随后应用户要求，全部在服务器上复测尾号 9459、原 01 账号，沿用 US/USD Plus 月付和既有报价上限。运行标识为 `20261129T235320Z-ba23c2`。

- 总耗时 **117.18 秒**，前两轮为税费报价更新，第三轮返回明确结果。
- 验证码首次成功；CToken 创建 HTTP 200。
- 商户 confirm 返回 HTTP 200 / `success`，生成新的 PaymentIntent。
- Stripe Intent 确认返回 HTTP 402 / `card_declined` / `generic_decline`，金额 **USD 20.00**。
- 同一轮有两条 `proxy_to_client / relay_write / OSError / errno=107` 连接错误，目标为 `accounts.google.com`、`newassets.hcaptcha.com`；均标为连接级错误，之后仍取得验证码令牌并完成付款确认请求。

本轮没有再次卡在原代理/验证码失败点，实际付款被拒；`network_decline_code` 为空，银行是否收到授权请求仍未核实。尾号 6121 未在这轮重跑。

该次真实回归与上面的发布验证分开计数：本次实际执行一次验证码求解和一次 Intent 确认；没有将旧 Intent 或拒卡结果复用为新结果。脱敏证据见 [Plus 流程实测记录](../runtime/plus-flow-after-proxy-fix/verified.json)。

## 部署和证据

只更新服务器的两份求解器文件：

- `/opt/gss/tools/llm-solver/proxy_bridge.py`
- `/opt/gss/tools/llm-solver/server.py`

部署前校验原文件 SHA256，并保存备份；安装后校验候选/上线 SHA256 一致、重启求解器并检查健康状态。备份目录为 `/opt/gss/backups/20261129T233549Z-proxy-isolation-ba7f29`。

证据：

- [服务端 QA 汇总](../runtime/proxy-bridge-isolation-fix/qa-summary.json)
- [部署与备份记录](../runtime/proxy-bridge-isolation-fix/deployment.json)
- [部署后真实连接检查](../runtime/proxy-bridge-isolation-fix/live-connectivity.json)
- [服务端阶段信息](../runtime/proxy-bridge-isolation-fix/server-stage.json)

完整 pytest 原始输出与 JUnit 保留在服务器该 release 下的 `baseline/`、`focused/`、`full/` 子目录。没有执行 Git push。此次代理修复与支付是否到达发卡行是不同的验证结论，后者仍需对应付款的独立证据。
