# 直卡支付协议

ChatGPT **Plus** 协议付款：服务端复放网页结账流程，把授权请求送到发卡行。

> 只支持 Plus。Pro / Pro Lite / Pro Max / Go / Team 不在支持范围，代码里的相关实现仅作参考，需要自行改造并自测。

---

## 部署

### Docker（推荐）

```bash
# 1. 准备配置：登录口令 + 网关（可选）
mkdir -p /srv/gss/config /srv/gss/data
echo '{"password": "<登录口令>"}' > /srv/gss/config/container-auth.json

# 2. 启动
cd deploy/docker
GSS_CONFIG_DIR=/srv/gss/config GSS_DATA_DIR=/srv/gss/data docker compose up -d

# 3. 验证
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18120/api/health   # 期望 401
```

容器只监听 `127.0.0.1:18120`，对外请自行加反向代理和 HTTPS。

### 本地开发

```bash
python3.12 -m venv .venv && .venv/bin/pip install -e packages/core -e packages/contracts -e services/api
GSS_AUTH_FILE=./config/container-auth.json .venv/bin/python -m gss_api
```

前端：`cd apps/web && pnpm install && pnpm build`，产物由 API 通过 `GSS_WEB_DIR` 提供。

---

### 求解服务（solver）

Plus 付款时的 hCaptcha 由独立的求解服务处理，需与 API 一起启动。

```bash
# 默认端口 8197；需要浏览器参与时用 GSS_CHROME_PATHS 指向 Chrome 可执行文件
GSS_LLM_SOLVER_PORT=8197 \
GSS_CHROME_PATHS=/opt/chrome-linux64/chrome \
python3.12 tools/llm-solver/server.py
```

- 只依赖 Python 标准库（`ThreadingHTTPServer`）；启用浏览器路径时需另装 Playwright 与 Chrome。
- API 侧用 `GSS_LLM_SOLVER_URL` 指向它，默认 `http://127.0.0.1:8197`。
- 用 systemd 常驻：

```ini
[Unit]
Description=GSS LLM solver
After=network.target

[Service]
Environment=GSS_LLM_SOLVER_PORT=8197
Environment=GSS_CHROME_PATHS=/opt/chrome-linux64/chrome
ExecStart=/usr/bin/python3.12 /opt/gss/tools/llm-solver/server.py
Restart=always

[Install]
WantedBy=multi-user.target
```

服务不可用时，付款会在 CToken 阶段失败并给出求解错误。

---

## 配置

| 变量 | 说明 |
|---|---|
| `GSS_AUTH_FILE` | 登录口令文件，JSON：`{"password": "..."}` |
| `GSS_CONFIG_DIR` | 配置目录（代理网关、会话等） |
| `GSS_DATA_DIR` | 数据目录 |
| `GSS_BIND_HOST` / `GSS_BIND_PORT` | 监听地址，默认 `127.0.0.1:18120` |
| `GSS_WEB_DIR` | 前端构建产物目录 |
| `GSS_LLM_SOLVER_URL` | hCaptcha 求解服务地址（默认 `http://127.0.0.1:8197`） |
| `GSS_PROXY_CONFIG` | 代理网关配置路径；不配则走服务器直连出口 |
| `GSS_US_BILLING_STATE` | 可选，固定美国免税州的州码（`OR`/`DE`/`MT`/`NH`/`AK`）；不设则每单随机 |

账单地址默认从五个免税州生成，一单一个地址并全程复用。

---

## 支付流程

```
导入 session → 建 Plus 结账（oaics_ custom）→ 换美国免税地址重算税费
→ hCaptcha → CToken → 商户 confirm → Stripe Intent confirm → 核验订阅生效 → 交付
```

金额与地址在付款前会再核一次；报价变化时返回 `pending`，确认后按新金额提交。

---

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/login` | 口令换 cookie，需带 `Origin` |
| `POST` | `/api/orders` | 建单：`plan=plus`、`billing_country`、`session` |
| `POST` | `/api/orders/{id}/pay-protocol` | 付款：`card`、`billing`、`expected_amount`、`expected_currency` |
| `GET` | `/api/orders/{id}` | 查订单状态 |

---

## 已知限制

- 订单与 session 金库是**进程内存态**，重启即丢；
- 每单只提交一次，拒付不自动重试；
- 需要真实可用的卡与出口代理，拒付码由发卡行决定（`card_velocity_exceeded` 表示已到银行但限额/余额不足）；
- 卡号只在单次请求内存中使用，不写日志、不入库。

---

## 安全

- 真实卡号、session、代理凭证、服务器地址都不入库；
- `.git/hooks/pre-push` 会在推送前扫描受跟踪文件（卡号 Luhn 校验、私钥、密钥、JWT、代理凭证、生产标识）。

## 历史文档

Team / Pro / Go 的实现、批量实测与 hCaptcha 探索记录：[docs/archive/readme-legacy.md](docs/archive/readme-legacy.md)。
