# Session 驱动的浏览器身份

当前实现把导入 Session 中的浏览器字段作为身份来源；缺失字段在首次请求前补齐一次，后续刷新、建单、付款、Sentinel 与浏览器验证服务沿用同一份快照。

## 身份与传输

- `ChatGPTClient.browser_identity` 返回完整快照副本；`export_session()` 把该快照连同更新后的凭证交给后续阶段。
- 建单入口先应用缺失的地区默认值，再做浏览器能力预检，再刷新 Session；恢复入口在账号查询前恢复原订单快照。
- TLS 预设由 UA 与 Client Hints 的浏览器家族、主版本推导；明确的版本冲突直接返回 `browser_identity` 错误。
- 传输库通过一个未连接的原生 curl handle 校验预设是否存在；缺少对应版本时返回明确错误，保留原凭证。
- 原订单的 `guid`、`muid`、`sid`、CToken、Intent 和写入标记保持原绑定；缓存中的旧 TLS 预设由 Session 派生值覆盖。
- 各 curl 连接显式固定 `PROXY` 与 `NOPROXY`，隔离环境代理对订单出口的影响。

UA、Client Hints、语言及顺序、原始 Accept-Language、时区、屏幕、可用屏幕、视口、DPR、核心数、内存、触点和色深构成当前配置字段集合。

## Team 协议入口

Team 在选择出口前冻结完整 Session 身份快照，代理候选探测与后续刷新、建单读取该快照。

Stripe 代理探测先通过浏览器能力预检，再使用该 Session 的 Stripe 客户端发送只读 GET；UA、Client Hints、语言及 TLS 均来源于同一身份，ChatGPT 的 Authorization 与 Cookie 保留在其自身域名。

候选出口仅在建单前选择，成功后保存实际代理/SID。席位、月付或年付、税费更新继续沿用原 checkout；付款和恢复保留 Workspace、Intent、CToken、报价与写入标记。

只读查询不调用 Sentinel、验证码求解、付款确认或工作区交付；显式 connector 模式保持原有独立接口。

## Sentinel

Python 将完整快照、Client Hints 对应的 UA metadata、明确的 TLS 预设一起传给 Node。

Node VM 使用该快照设置浏览器字段与时区；直连、HTTP、HTTPS、SOCKS 与常驻助手路径均使用传入的 Python curl 预设。

SDK 的请求头不会覆盖本次绑定的 UA、Client Hints、语言和 Cookie；常驻助手先进行不带 URL 的能力握手，旧助手回到当前子进程执行同一预设。

## 浏览器验证服务

服务保留 `/health`，增加两个预检接口：

| 接口 | 行为 |
| --- | --- |
| `GET /capabilities` | 返回已配置浏览器版本、身份字段和代理能力 |
| `POST /preflight` | 接收同一份身份及代理配置，仅检查本地二进制版本和输入 |
| `POST /solve` | 重复预检，启动匹配主版本的真实浏览器，再检查启动后的版本 |

浏览器注册表通过环境变量配置：

```ini
GSS_CHROME_PATHS={"150":"/opt/gss/tools/browsers/chrome-150.0.7871.189/chrome-linux64/chrome"}
```

指定主版本的注册表条目优先；只有缺少条目时才检查默认浏览器，实际主版本仍须一致。

浏览器通过 context 设置、初始化脚本和 CDP 应用 Session 字段，页面开始网络请求前等待身份绑定完成。

## 代理绑定

浏览器服务使用订单传来的原代理；历史 `GSS_SOLVER_PROXY` 全局覆盖值不再替换订单出口。

带认证的 SOCKS5/SOCKS5h 使用单次验证生命周期内的本机 HTTP CONNECT 转接，保留原代理地址、用户名、密码和 SID，通过 SOCKS5 域名请求进行远程 DNS，并透传浏览器 TLS 字节。

非 CONNECT 或畸形客户端请求只结束该连接；认证、上游连接及隧道故障保持明确错误，连接结束后清理监听与活动任务。

## 验证范围

- 原生 curl 预设存在性、各传输选择一致性与版本冲突拦截。
- Session 快照冻结、恢复、导出和地区默认值顺序。
- Sentinel VM 的身份字段、时区、跨会话隔离和各代理分支。
- 浏览器版本选择、跨页面身份设置、代理认证、远程 DNS、透传及清理。
- 真实 Chrome 的父页面与跨源 iframe，通过本机 TLS 页面核对 HTTP 请求头和 JavaScript 字段。

当前验证按浏览器家族与主版本绑定传输；Session 导出中的 UA 和字段不包含原浏览器的完整 ClientHello、JA3、JA4 或 HTTP/2 原始协商记录。

Canvas、Audio、GPU、字体的摘要保留其记录语义，渲染环境未通过摘要复原；这些项不标记为原浏览器的逐字节副本。

Session 刷新成功表示刷新接口返回了可同步的凭证，后续端点的认证结果仍按各次响应处理。
