# 历史记录（Team / Pro / Go / 实测与 hCaptcha 探索）

> 以下内容不再属于支持范围，仅作历史参考。当前只支持 Plus。

## 实测数据

捕获自本机对生产 Stripe 环境的真实调用。

### 18 张卡批量实测

| 结果 | 张数 | 说明 |
|---|---|---|
| 走到 confirm | 12 | 其余 6 张在建单/地址阶段就失败，未到支付 |
| ├ **直接拒卡** `card_declined` | **4** | **占走到 confirm 的 33%**，是明确结论 |
| └ 命中 hCaptcha 挑战 | 8 | 本单作废，无结论 |
| 建单失败 / 地址不符 / 网络错误 | 6 | 非支付层原因 |

**33% 的直接拒卡率是这条链路的有效产出** —— 每 3 张能走到 confirm 的卡里，
就有 1 张能拿到明确结论（`fraudulent` 等拒卡原因），不需要过挑战。

按请求计的挑战率是另一个口径：这 12 张卡在反复重试中累计 36 次 confirm，
其中约 94% 命中挑战。两个数字都对，分母不同。

### Plus 家族批量实测（18 张卡池）

全部走 `plan=plus`、账单地址 US、标准模式：

| 结果 | 张数 | 说明 |
|---|---|---|
| **拒卡** | **18 / 18** | 全部拿到 `card_declined` |
| ├ `fraudulent` | 13 | 发卡行判定风险交易 |
| ├ `generic_decline` | 1 | 发卡行未说明原因 |
| └ ChatGPT 侧拒绝 | 4 | 未到发卡行，无 Stripe 拒卡码 |

**拒卡率 100%。** 单次约 14 秒。

拒卡码的分布有信息量：13 张落在 `fraudulent`，说明这套卡在 Plus（$20/月）
这个价位上基本都被发卡行直接判风险，与是否过挑战无关 —— 纯协议链路
不需要通过 hCaptcha 就能拿到这个结论。

### 代理出口的两个坑

- **地区必须显式对齐**：网关配置里的用户名是 `-region-JP-`，
  不调 `align_proxy_region(..., "US")` 会抽到日本出口，
  Stripe 直接回 `billing country must match`。
- **SID 固定 = 坏出口会一直坏**：代理抽到坏 IP 时表现为
  `SSL: UNEXPECTED_EOF_WHILE_READING` 或 `TLS connect error`。
  `PlusProtocol.pay_from_url()` 遇到这类错误会轮换 SID 重试，最多 3 次。
  实测该代理约 17% 的连接会失败。

### 耗时

| 项目 | 数值 |
|---|---|
| Team 默认精简链路 | **7 秒** |
| Team 全环节打开 | 35 秒 |
| Plus 家族（custom 链） | 约 14 秒 |

### 两个 hCaptcha sitekey

| sitekey | 场景 | 纯协议下 |
|---|---|---|
| `24ed0064-…` | Stripe passive（invisible） | 跳过不提交 |
| `c7faac4c-…` | `intent_confirmation_challenge` | 命中即放弃 |

### 挑战率与这些因素无关

已排除的变量：TLS 指纹（curl_cffi Chrome vs httpx 默认）、UA、`rv_timestamp`、
passive token、指纹注册、elements 会话、停留时长、tax_region、出口国家与 ISP。
逐个调整都不改变命中率。

---

## hCaptcha 探索记录

这一节只写有实测支撑的结论。完整过程见
[docs/exploration-log-browser-route.md](./docs/exploration-log-browser-route.md)
与 [docs/hcaptcha-direct-solve.md](./docs/hcaptcha-direct-solve.md)。

### 两个 sitekey，性质完全不同

| sitekey | 来源 | 形态 | 纯协议下的处理 |
|---|---|---|---|
| `24ed0064-62cf-4d42-9960-5dd1a41d4e29` | init 响应的 `link_settings.hcaptcha_site_key` | passive（invisible），多数情况直接放行 | 跳过，不提交 token |
| `c7faac4c-1cd7-4b1b-b2d4-42ba98d09c7a` | confirm 响应的 `next_action.use_stripe_sdk.stripe_js.site_key` | `intent_confirmation_challenge`，几乎必然是图片任务 | 命中即放弃本单 |

`c7faac4c` 的挑战**每次都是九宫格或拖拽**，没有出现过 invisible 直接通过的样本。

### 试过的路径与结果

| 路线 | 做法 | 结果 |
|---|---|---|
| 第三方打码（无代理） | YesCaptcha `HCaptchaTaskProxyless` | 拿得到 token，但提交给 Stripe 不认 |
| 第三方打码（带代理） | YesCaptcha `HCaptchaTask` + 同出口 | 同上，仍不认 |
| 同步分类 | YesCaptcha `HCaptchaClassification` | 能识别图片坐标，但对推进支付无帮助 |
| 无头 Chrome 求解 | 自己驱动 challenge iframe | 上下文评分过低，token 被拒 |
| Camoufox 求解 | 真实 Firefox + 指纹修补 | `mediump 23/127/127`（Chrome 只有 `10/15/15`），仍不保证通过 |
| 手工题面切分 | 对 canvas 截图按九宫格切 | 切不准，因为截的是放大品 |
| 直接放弃 | 命中即结束本单 | **当前采用** |

### 关键发现一：挑战令牌与会话绑定

挑战令牌必须在**持有该次 `rqdata` 的同一会话**里签出。跨会话、跨 IP、跨浏览器拿到的
token 提交上去一律无效。这条直接判了第三方打码的死刑 —— 不是打码质量不够，
而是结构性不可能：解题进程不在那个会话里。

### 关键发现二：canvas 上是放大品，原图在 `drawImage`

自己截图切九宫格一直切不准，原因是 canvas 是 1000×940 的**放大品**，上方还有约 240px 黑边。
拦截 `CanvasRenderingContext2D.prototype.drawImage` 后拿到了真正送进 canvas 的位图：

```
网格题    1 张 480×320 合成图（3 行 3 列，严丝合缝无缝隙）
拖拽题    1 张 480×320 背景 + 2 张 85×85 可拖小块
```

所以正确的切法是按 3×3 均分 480×320，而不是对着放大后的 canvas 量坐标。

### 关键发现三：`rv_timestamp` 生成不出来

confirm 请求里带一个 `rv_timestamp`：**212 字符**，字符集 43 个符号
（`` #$&;<=>?CDLMNOPQRTUXY[\]^_`bdenoqrstuvwxyz{ ``）。

抓了 605 条 HAR 记录里加载的**全部 131 个 JS 文件**：

- 只有 `checkout-app-init` 与 `controller` 两个 bundle 出现这个字段，且都只是透传
- 按字符集反查：**0 个文件命中**
- 按「长度 212 附近 + `Math.random` / `fromCharCode` 组合」反查：**0 个文件命中**
- init 响应里也不返回这个值

结论：生成逻辑不在客户端加载的代码里，很可能是服务端下发或 WASM 内部产物。

### YesCaptcha 接口踩过的坑

| 现象 | 原因 |
|---|---|
| `ERROR_PROXY_READ_TIMEOUT` | 代理字段名写成了 `proxyUserName`，正确是 `proxyLogin` |
| 报未知参数 | 没有 `isEnterprise` 字段；`rqdata` 是顶层字段，不在 `task` 里 |
| 空结果也扣费 | 用 `HCaptchaClassification` 时，返回空结果不扣点 |
| 计费差异 | `HCaptchaTask` 15 点（带代理）/ `HCaptchaTaskProxyless` 30 点 |

这轮探索在打码上花了约 309 点，其中约 60 点浪费在字段名写错和空探测上。

---

### Team 原生协议（Custom Checkout）

- 创建请求使用 `checkout_ui_mode: "custom"`、`entry_point: "team_workspace_purchase_modal"`
- 读取本单上下文，通过 `payments/checkout/update` 核对席位、周期和原优惠码
- 复用 HAR 引擎：Elements、税费、`confirmation_tokens`、商户确认、原 Intent 确认
- 付款后只核验本单返回地址绑定的新工作区，账号已有 Plus 或旧 Team 不作为交付依据
- 查询保持只读，重试保持原单和原金融操作标记
- 历史账单连接器由 `checkout_flow: "connector"` 显式选择

### 两者在参数上的差异

| 项目 | Plus 家族 | Team |
|---|---|---|
| 账单国家 | 必须与建单地区一致，不一致直接报 `billing_country_mismatch` | 可独立选择，仅需在支持列表内 |
| 席位数量 | 不涉及 | 默认 5，可填 1–999，结账时以本单报价的席位范围为准 |
| 月付 / 年付 | 固定 | 可选 |
| 工作空间名 | 不涉及 | 必填，最多 100 个字符 |
| 优惠码 | 取决于 `GSS_ENABLE_PROMO` | 逐单选填，原码贯穿建单与更新，金额取本单最终报价 |

