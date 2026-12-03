# 直卡支付协议项目交接文档

更新日期：2026-11-29（新 HAR 与 HTTP 传输复核）

本文写给下一个接手这个仓库的人，说明项目现状、关键链路、部署方式和待办事项。读完这一篇就可以继续工作，具体细节见文末的证据与文档索引。

## 1. 项目是什么

这是一套 ChatGPT 订阅的自动化支付服务，核心能力：

- **Plus / Team 协议支付**：用用户的 ChatGPT Session，在服务端复现浏览器创建 checkout、Elements、税费、确认支付方式（CToken）、商户确认、Stripe Intent 确认的完整链路，最终由用户实卡完成扣款。
- **Web 控制台**：React/Mantine 前端（`apps/web`），支持订单创建、协议支付面板、订单恢复、Team 套餐选择。
- **FastAPI 服务**（`services/api`）：订单存储、协议支付路由、Session 登录、代理配置、已保存卡片。
- **验证码服务**（`tools/llm-solver`）：Playwright 驱动真实 Chrome 的被动 hCaptcha 求解器。
- **登录模块**（`packages/core/src/gss_core/relogin`）：Session 注册/续期，带独立指纹体系。

生产站点：https://plus.jsontrade.com
服务器：`<production-host>`，SSH 配置在 `artifacts/production-release/ssh_config`（别名 `release-production`）。

## 2. 当前状态（接手前必读）

### 最新：原协议链路范围恢复与候选修复（未部署）

用户要求修复原协议，不切换浏览器或官方链接付款。上一轮未完成的入口迁移已归档并从活跃源码撤出，前端与 API 注册恢复原状态。

候选 `20261130T124711Z-protocol-integrity-9a967f` 仅修抓包异常隔离、嵌套字段脱敏、连接异常记录，以及旧 verify 接口信任客户端 paid=true 的误交付问题。服务端比较确认 `PlusHarProtocol` 类相对线上未变化，原请求字段、预热、遥测与付款顺序未改。

原代码新增用例 15 失败/5 通过；修复后专项 **109 通过**、全量 **1197 通过**，测试全在服务器。**本轮尚未上线、未重启、无新增实卡付款、无 Git push**；生产仍是下节第一阶段版本。`generic_decline` 根因和发卡行送达状态尚未证实。详情：[原协议范围恢复记录](<PROTOCOL_SCOPE_REPAIR.md>)。

### 已部署：2026-11-30 Plus 分步修复（第一阶段）

部署 `20261130T051928Z-plus-clock-4b9cab`：重新核验最新 project.har 的 CToken #1142，确认 55 个字段中**包含** `radar_options[hcaptcha_token]`，因此撤回上一热修基于“字段不存在”的删除逻辑。另一份 54 字段 HAR 是不同样本，不能混为同一契约。

同时修复同一订单因税费报价更新而重新创建引擎时计时归零的问题：首次可写协议请求保存 `har_started_at`，续接复用，去掉随机耗时增量；只读不初始化，非法/未来时间在可写请求修复。该计时是协议请求起点，不是浏览器导航时间，也不证明能改变付款决定。

本阶段验收全在服务器：原问题 1 项失败复现，专项 **313 项通过**、全量 **1177 项通过**，无跳过、无外网测试调用。已备份部署，仅 API 重启，三个服务 active；没有新增实卡付款或 Git push。完整记录：[PLUS_STEPWISE_REPAIR.md](PLUS_STEPWISE_REPAIR.md)。

### 上一轮：代理隧道错误隔离修复

部署版本 `20261129T233549Z-proxy-isolation-ba7f29` 已更新求解器的两份文件，修复单条隧道异常被锁存为整个任务失败的问题。认证拒绝和明确协议错误仍会终止任务，目标拒连、连接重置、BrokenPipe 和超时只影响对应连接；真实任务失败保留原始错误并附加脱敏诊断。

**按用户要求，本轮所有测试均在 <production-host> 服务端执行，本地只编辑和上传。** 旧代码复现 2 个失败；修复后专项 **147 项通过**、全量 **1158 项通过**。上线后真实代理检查 Stripe HTTP 401（预期）、验证码脚本 HTTP 200；三个服务 active，API 没有重启。本轮没有新增实卡付款，没有 Git push。

详情与证据见 [PROXY_BRIDGE_FIX.md](PROXY_BRIDGE_FIX.md)。修复前，9459 在验证码隧道失败，6121 在 Elements 请求传输异常，见 [修复前逐卡记录](../runtime/requested-card-tests/20261129T230551Z-b9cb2e/results.json)。修复后按用户要求仅在服务器复测 9459：117.18 秒完成本轮，验证码首次成功、CToken HTTP 200、商户 confirm success，Stripe Intent 确认返回 HTTP 402 / `generic_decline`，金额 USD 20.00。两条连接级异常未再拖垮验证码；这证明本轮不再卡在原代理故障点，不证明发卡行收到请求。见 [修复后 Plus 实测](../runtime/plus-flow-after-proxy-fix/verified.json)。

### 上一轮：2026-11-29 HTTP / HAR 复核（取代早期的根因判断）

**尚未证实协议付款到达发卡行。** 尾号 9459 的历史请求取得过 `PaymentIntent` 和 HTTP 402 / `generic_decline`，用户反馈银行侧看不到；尾号 6121 的早期测试停在税费确认。代理隔离修复前的双卡测试中，9459 返回 `proxy_tunnel_failed`，6121 读取 Elements 时发生传输异常；该次双卡测试均没有新的 CToken / Intent 提交记录。修复后的单卡回归见上节。

新的 `202611292221chatgptplus.com.har` 为 JP/JPY 结账，实际金额 JPY 2,727，卡尾号 2910；CToken 是 54 字段，没有 `hcaptcha_token` 字段，商户 confirm success 后 Intent 返回 `card_velocity_exceeded`。旧的 11 月 25 日样本为 USD 20、56 字段，并且没有 m.stripe.com/6 请求，同样返回 `card_velocity_exceeded`。两个样本不足以证明某个指纹字段、时长或事件数就是拒绝原因。

撤回早期结论：

- `blocked` 根因没有被证明；BIN 元数据内出现 PULSE/MAESTRO 等区间记录不能直接证明所用卡命中了品牌限制。
- `Charge`/`PaymentIntent` 标识存在不证明发卡行收到了授权请求。
- `generic_decline`、`fraudulent` 不能单独证明是银行拒绝、某条 Radar 规则或卡被永久标记。
- 独立 Sentinel helper 不经过现有 capture 包装器，抓包里 `sentinel/req=0` 不证明请求未发生；手工 Node 的解释器错误也不能直接套用到生产 mint。

本轮已修复并部署的普通 HTTP 兼容性缺陷：

1. 构造和逐请求超时不再被丢弃，支持原生毫秒级超时。
2. `Session.close()` 会销毁原生会话，重复关闭幂等，并支持上下文管理器。
3. CookieJar 成为单一数据源，保留 domain/path/secure/expiry，响应轮换/删除可读回上层。
4. 请求头删除、清空和缺失键遵循映射语义；修正 proxy 常量和通用请求方法。
5. 撤回 warmup 之后才填令牌的无效“补发”及依赖 FakeTelemetry 属性的绕测试分支；历史指纹恢复默认关闭、显式配置开启。

完整离线回归 **1125 passed / 0 failed / 0 skipped**，包括新增 10 项真实原生 backend 的本地 HTTP 合约测试。修复前这 10 项全部失败，修复后全部通过。旧的 1115 项主要覆盖 fake/curl 路径，不能证明原生适配器正确。部署后在服务器使用标准库 unittest 另跑 6 项原生 backend 检查，全部通过（10 次本地 HTTP 请求）。

部署标识：`20261129T150334Z-http-contract`；三份代码 SHA256 均核验，备份在 `/opt/gss/backups/20261129T150334Z-http-contract`；三个服务 active，API 重启健康响应 HTTP 401（未登录的正常结果）。本轮没有新增实卡付款，没有 Git push。

完整事实、证据范围和剩余问题见 [PAYMENT_HAR_REVIEW.md](PAYMENT_HAR_REVIEW.md)。

### Git

- 本地分支 `main`，**领先远端 2 个提交**：`94d43b8`（Plus HAR 对齐）、`7f6937d`（Team 订单检查点）。
- GitHub `gss1/main` 保持 **`adccdfc`**，这是用户明确要求的状态——**没有 push**。
- 工作树有一批已修改和未跟踪文件（Session 身份统一 + Team 代理探测修复），**这些改动已部署到服务器但尚未提交**。接手人如果想提交，需要先向用户确认是否 push。

### 部署状态

线上版本：基线 `20261128T135500Z-radar-warmup14` + 历史热修 + `20261129T150334Z-http-contract` + 求解器 `20261129T233549Z-proxy-isolation-ba7f29` + Plus `20261130T051928Z-plus-clock-4b9cab`。最新 Plus 版本撤回了上一阶段误删 CToken 字段的改动，并修复协议计时续接；更早的 capture-alignment 改动保持原状态。
应用代码基线：`94d43b8` + 未提交的工作树改动；旧 release manifest 不包含后续热修的全部哈希。
最新回归：服务端 1177 项通过，专项 313 项通过；本阶段验收在服务器隔离执行。部署与证据见 [PLUS_STEPWISE_REPAIR.md](PLUS_STEPWISE_REPAIR.md)。
最新备份与部署哈希：[求解器部署记录](../runtime/proxy-bridge-isolation-fix/deployment.json)；上一轮 HTTP 修复见 [HTTP 部署记录](../runtime/payment-audit-20261129/deployment.json)。服务 PID 会随重启变化，应以 `systemctl show` 为准。

三次发布历史（全部成功，未回滚）：

| 版本 | 内容 |
|---|---|
| `20261126T105608Z-plus` | Plus 新 HAR 对齐 + 前端修复，代码即 `94d43b8` |
| `20261127T025302Z-session-identity` | Plus Session 身份统一，安装 Chrome 150，solver 加 proxy_bridge |
| `20261127T101219Z-team-identity` | Team 代理探测接入同一身份快照 |

### 服务组成

| 服务 | 位置 | 说明 |
|---|---|---|
| `gss-api` | `/opt/gss/app`，loopback 18120 | FastAPI + 静态前端 |
| `gss-solver` | `/opt/gss/tools/llm-solver`，loopback 8197 | 验证码求解 + 浏览器注册表 |
| `caddy` | 系统服务 | 公网 HTTPS 入口 |
| Chrome 150 | `/opt/gss/tools/browsers/chrome-150.0.7871.189/` | 官方 Chrome for Testing，与 curl_cffi 0.17 的 chrome150 TLS 预设匹配 |

保留不动的私有文件：`/opt/gss/app/.env`、`cards.env`、`.venv`、`node_modules`、`/opt/gss/config`、`/opt/gss/data`、`GSS_AUTH_FILE` 指向的鉴权文件、`/opt/gss/tools/llm-solver/.env`。

## 3. 统一 Session 身份（本轮核心改动）

**动机**：之前 Plus 付款的 TLS 由设备缓存决定（可能是 chrome136），UA 却声称 Chrome 150；Sentinel 固定 chrome136；验证码浏览器是 Chrome 157。三段身份互相矛盾，容易触发上游风控或 Session 校验失败。

**现状**：导入 Session 中的浏览器字段（UA、Client Hints、语言、时区、屏幕、视口、DPR、核心数、内存、触点、色深）作为唯一身份来源；缺失字段在首次上游请求前补齐一次并冻结，后续所有阶段共用这份快照。

关键模块：`packages/core/src/gss_core/browser_identity.py`（新文件）

| 函数 | 作用 |
|---|---|
| `browser_transport(identity)` | 从 UA + Client Hints 推导 `chromium`/`firefox` 家族和主版本，生成 `chrome150`/`firefox147` 这样的 TLS 预设名 |
| `validate_transport(impersonate)` | 用一个未连接的原生 curl handle 确认运行库支持该预设；不支持就抛 `browser_identity` 错误，**不做就近降级** |
| `browser_metadata(identity)` | 把 Client Hints 映射成 CDP/JS 的 UA metadata（brands、fullVersionList 等），Sentinel 和 solver 共用 |
| `complete_browser_identity(recorded, defaults)` | 补齐缺失字段一次；显式记录值永远优先 |
| `preflight_browser(identity, proxy)` | 建单/付款前调用 solver 的 `/preflight`，确认真实浏览器版本与 Session 匹配 |

调用顺序（建单）：解析 Session → 选代理 → `apply_region_defaults` 补地区默认 → `preflight_browser`（solver `/preflight`）→ `refresh_session` → 建单。
调用顺序（恢复）：恢复原订单 `har_device` → `preflight`（read_only 跳过）→ `restore_account`。

**TLS 覆盖规则**：`DeviceProfile.with_session_fingerprint` 现在会用 Session 派生的预设覆盖旧缓存（比如缓存里的 chrome136 会被 Chrome 150 Session 覆盖成 chrome150），但 `guid/muid/sid/stripe_js_id` 等 Stripe 标识保持原绑定。

**代理绑定**：所有 curl 会话显式设置 `CurlOpt.PROXY` 和 `CurlOpt.NOPROXY`，环境变量（`HTTPS_PROXY` 等）不影响订单出口。验证码走认证 SOCKS5 时，`proxy_bridge.py` 在单次求解生命周期内起一个本机 HTTP CONNECT 转接，保留原代理地址/用户名/密码/SID，SOCKS5 ATYP=3 远程 DNS，透传浏览器 TLS。

**错误语义**：身份/TLS/浏览器版本问题抛 `DomainError(CHECKOUT_UPSTREAM_ERROR)`，detail 带 `stage='browser_identity'`。`refresh_session` 遇到这类错误**直接向上抛**，不会被误标成"Session 过期"；上游 401 的分类见 `ChatGPTClient._authentication_error`。

## 4. Sentinel（`packages/core/src/gss_core/sentinel.py` + `sentinel_assets/`）

- `mint()` 接受 `identity` 和 `impersonate` 参数；显式身份必须带明确 TLS 预设，启动 Node 前完成校验。
- Node VM（`sentinel_bridge.js` + `sentinel_bootstrap.js`）用快照设置浏览器字段和时区，所有代理路径（直连/HTTP/HTTPS/SOCKS/常驻助手）都使用传入的 curl 预设，**去掉了固定 chrome136 和 undici 分支**。
- SDK 请求头不能覆盖绑定的 UA/Client Hints/语言/Cookie；常驻 curl 助手先做不带 URL 的握手，旧助手回退到当前子进程执行同一预设。

## 5. 验证码服务（`tools/llm-solver/server.py` + `proxy_bridge.py`）

接口：

| 接口 | 用途 |
|---|---|
| `GET /health` | 原有健康检查，保持 `{ok:true,mode:'passive'}` |
| `GET /capabilities` | 浏览器注册表、身份字段、代理能力（只读） |
| `POST /preflight` | 与 `/solve` 相同的身份+代理输入，只做本地版本探测，不启动浏览器 |
| `POST /solve` | 重复预检 → 启动匹配主版本的真实 Chrome → 再验证启动后版本 → 被动 hCaptcha |

浏览器注册表通过 systemd drop-in 配置：

```ini
# /etc/systemd/system/gss-solver.service.d/30-session-browser-identity.conf
[Service]
Environment="GSS_CHROME_PATHS={\"150\":\"/opt/gss/tools/browsers/chrome-150.0.7871.189/chrome-linux64/chrome\"}"
```

规则：注册表条目优先；缺条目才看 `GSS_CHROME_PATH`（默认 `/usr/bin/google-chrome`，当前 157），实际主版本仍必须匹配。**curl_cffi 0.17 没有 chrome157 TLS 预设**，所以 157 Session 会在建单前收到明确的身份能力错误。

## 6. Team 特有逻辑

- Team 付款引擎 `TeamHarProtocol` 继承 `PlusHarProtocol`，金融绑定（checkout_id、workspace_id、terms、quote、Intent、CToken、写入标记）在 `bind_team_spec` 冻结。
- **本轮补齐**：Team 建单前的 Stripe 代理探测（`_probe_stripe_proxy`）现在用冻结的 Session 快照——先 `preflight_browser`，再用该 Session 的 `stripe_http` 发只读 GET；探测失败不会触发 SID 轮换（那是身份错误不是代理故障）。
- 候选出口按原 SID → 最多两个新 SID 顺序尝试，成功后保存最终代理；`checkout_submitted` 之后的恢复不再轮换。
- Team 的 connector 模式（`services/api/src/gss_api/team_orders.py`）是另一条独立账单服务路径，本轮未改动。

## 7. 测试

当前要求：**测试统一在 <production-host> 服务端执行，本地只编辑、上传。** 最新服务端全量回归 **1177 项通过**，专项 313 项通过，见 [PLUS_STEPWISE_REPAIR.md](PLUS_STEPWISE_REPAIR.md)；此前代理修复为 1158 项/专项 147 项通过，记录见 [PROXY_BRIDGE_FIX.md](PROXY_BRIDGE_FIX.md)。历史 HTTP 适配器验证为 1125 项，覆盖新增 10 项原生 TLS backend 合约；旧的 1115 项不覆盖该适配器，历史记录见 [PAYMENT_HAR_REVIEW.md](PAYMENT_HAR_REVIEW.md)。

新增测试文件：

| 文件 | 覆盖 |
|---|---|
| `tests/unit/test_browser_identity.py` | 身份推导、TLS 校验、快照冻结、solver 预检 |
| `tests/unit/test_identity_flow_guards.py` | 身份错误在外联前停止、代理绑定、预检缓存 |
| `tests/unit/test_sentinel_identity.py` + `tests/fixtures/sentinel_identity_vm.cjs` | Sentinel VM 字段、时区、各代理分支 |
| `tests/unit/test_llm_solver_browser_identity.py` | 浏览器注册表、版本守卫、preflight |
| `tests/unit/test_llm_solver_proxy_bridge.py` | 认证 SOCKS5 转接、CONNECT 校验 |
| `tests/unit/test_team_session_identity.py` | Team 构造/恢复/付款全程身份一致 |
| `tests/unit/test_team_preflight_identity.py` | Team 代理探测用冻结快照 |

离线执行器：`runtime/team-session-identity-20261127T100839Z/run_backend_qa.py`（从 `runtime/session-identity-unification-20261127T012110Z/` 复制），封外联、只允许测试自建回环端口和 `--version` 探测。

**注意**：改了身份相关代码后，跑全量时如果失败集中在旧 fixture 的 UA（比如 `'Fixture UA'`、`Chrome/130`），先把 fixture 换成明确的合成 Chrome UA 再查产品问题——生产现在要求 UA 可解析出浏览器主版本。

前端（本轮未改动）：`apps/web` 的 59 项测试（协议支付 24、Team 22、已存卡 13）+ TypeScript + Vite 构建保持通过，构建产物在 `apps/web/dist/`，快照在 `runtime/deployment-frontend-qa-2026-11-26T10-13-02-937Z-5pWwuS/dist/`。

## 8. 如何发布

参考脚本：`runtime/team-session-identity-20261127T100839Z/`（最新一轮的完整流程）。

流程概要：

1. **打包**：改 `build_release.py` 里的基线 manifest 路径和最低测试数，然后：
   ```bash
   .venv/bin/python runtime/<本轮目录>/build_release.py \
     --qa-directory runtime/<本轮目录>/qa-local \
     --browser-results runtime/<本轮目录>/browser-smoke-verified.json
   ```
   产出在 `artifacts/production-release/<版本号>/`：manifest、两个 tar.gz、`browser-smoke.json`、SHA256 文件。
2. **上传**：`scp` 到 `/opt/gss/releases/<版本号>/`，远端核对哈希。
3. **stage**：`ssh ... /opt/gss/app/.venv/bin/python /opt/gss/releases/<版本号>/remote_release.py stage`——在隔离目录解包、跑服务器环境全量回归、校验浏览器证据。
4. **apply**：同脚本 `apply`——联合备份（app tar + solver 文件 + drop-in）、停双服务、rsync managed roots（保留 `.venv`/`node_modules`/私有文件）、只覆写两个 solver 文件、写 drop-in、daemon-reload、启动、健康检查。失败自动回滚（文件哈希 + 目录元数据都校验）。
5. **verify**：同脚本 `verify`——公网页面/资源/API 探针、solver capabilities + 合成身份 preflight、PID 稳定性、日志无新堆栈。

**部署锁**：`/opt/gss/releases/.deployment.lock`，防并发。

**测试放行开关**：设置环境变量 `GSS_BROWSER_IDENTITY_MODE=permissive`（或 `test`）后，浏览器版本不匹配不再终止支付流程——TLS 缺预设自动降到最近可用档（如 Chrome 157 Session 降到 chrome150），solver 浏览器版本不符只记录不拦截，Sentinel 身份冲突自动对齐。不设置时保持原有严格校验。**接手人做支付联调时直接打开这个开关，不要被身份版本卡住。**

当前会话的发布约定：仅部署服务器，不执行 `git push`；运行证据存放在 `runtime/`，部署证据存放在 `artifacts/`。本文不额外引入付款联调的审批步骤。

## 9. 已知限制与待办

1. **付款到行仍未验证**：已经有实卡协议请求和拒卡结果，但用户银行侧未见记录；每张卡、每轮提交情况见最新复核报告，不能把旧的 Intent 记录归到新一轮或另一张卡。
2. **浏览器版本映射**：兼容模式和就近预设可以避免本地版本检查终止流程，但不能证明与原浏览器一致或被上游接受。
3. **Canvas/GPU/字体数据有限**：Session 导出不能还原完整渲染环境；目前没有证据能从这些差异单独推导某次拒绝的原因。
4. **HAR 和 Session 不含原始 ClientHello**：UA、JA3/JA4 摘要与逐字节 TLS 行为是不同证据；本轮只修复 HTTP 适配器的普通兼容性缺陷。
5. **未提交的工作树**：见第 2 节，接手人需和用户确认提交时机。
6. **历史遗留**（来自更早的审查，本轮未处理）：旧 `payProtocol` 前端适配器缺确认报价字段；创建 checkout 的客户端重试会换幂等键；协议状态 GET 无请求截止时间。

## 10. 关键文档与证据索引

| 文档 | 内容 |
|---|---|
| `docs/session-browser-identity.md` | 统一身份的技术契约 |
| `runtime/session-identity-unification-20261127T012110Z/report.md` | Plus 身份统一发布全记录 |
| `runtime/team-session-identity-20261127T100839Z/report.md` | Team 修复发布记录 |
| `runtime/plus-har-alignment-20261125/verification.md` | Plus 新 HAR 对齐的对照表和差异说明 |
| `runtime/server-only-deploy-20261126T103437Z/report.md` | 第一次服务器-only 部署记录 |
| `runtime/deployment-frontend-qa-2026-11-26T10-13-02-937Z-5pWwuS/results.json` | 前端 QA 机器报告 |
| `artifacts/production-release/*/release-manifest.json` | 每次发布的文件哈希清单 |
| `artifacts/production-release/*/remote_release.py` | 部署/回滚脚本（最新版在 20261127T101219Z-team-identity） |

每次发布的原始证据都在对应 `runtime/<目录>/remote-evidence/` 下：deployment-result、public-verification、backend-results、stage-verification。
