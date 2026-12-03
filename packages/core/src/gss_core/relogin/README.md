# 密码＋TOTP 重登

从用户指定的 pay153 项目移植密码验证、TOTP、个人工作区选择、OAuth 回调和 AT/ST 提取。原项目及原服务保持原状。登录结果额外导出实际使用的 UA、Client Hints、设备 ID、语言、时区、屏幕和 DPR，后续建单读取同一份会话。

Python 需要 curl_cffi >= 0.16.3、requests >= 2.32。Node 需要 18 或更高版本，并安装协议运行时的 jsdom：

```bash
npm --prefix packages/core/src/gss_core/relogin/runtime/node_runtime ci --omit=dev --ignore-scripts
```

运行时目录随 gss-core 包一起发布；node_modules 留在部署环境安装。原始模块保留必要内部依赖，公共 API 仅接入密码＋TOTP 登录，不提供注册、改密码、开关 2FA 或手机绑定入口。

`client.run_login` 启动隔离子进程，通过 stdin 传入账号、密码、TOTP 密钥及代理，stdout 仅在父子进程间传递结果。原运行时 stdout/stderr 被捕获；对外任务状态只含邮箱、阶段、HTTP 状态和指纹摘要。密码和 TOTP 密钥在任务结束时释放；完整会话保存在服务内存中 1 小时。调试 payload 落盘开关在子进程中关闭。

`worker` 导出 ChatGPT 域的 cookies，保留有效分段 session cookie；auth.openai.com 的同名 cookie 不会覆盖 ChatGPT cookie。账号标识、cookie、请求头和登录画像在重登期间保持同步。

API：

- `POST /api/session-logins`：`lines` 为三列账号文本，`country` 为结账地区，每批 1 至 20 个，两个账号并行。
- `GET /api/session-logins/{job_id}`：任务状态，含逐账号结果与指纹摘要。
- `GET /api/session-logins/{job_id}/sessions/{entry_id}`：明确选用结果，响应设置 `Cache-Control: no-store`。
- `POST /api/orders`：传入 `session_login_id` 可复用内存会话与登录代理；地区与该重登结果一致。

网页支持 `login_job` 参数恢复结果视图；多个同名参数合并批次，同一邮箱展示最后一个批次的结果。[批次建单验证脚本](</Users/rhywun/Desktop/直卡支付协议/tools/probe_relogin_checkout.py>) 只读取现有重登任务并创建结账，使用固定幂等键，不提交卡片或付款。
