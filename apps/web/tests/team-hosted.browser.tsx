import { MantineProvider } from "@mantine/core";
import { act, StrictMode } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { BindAndPayProtocolResult, Order } from "../src/api/client";
import { OrderNew } from "../src/pages/OrderNew";

// An isolated browser fixture: every request is handled locally, including telemetry.
type Call = { route: string; key: string | null; body?: BodyInit | null };
const routes = new Map<string, (call: Call) => Response | Promise<Response>>();
const orders = new Map<string, Order>();
const calls: Call[] = [];
window.fetch = async (url, init) => {
  const route = `${init?.method ?? "GET"} ${url}`;
  const call = { route, key: new Headers(init?.headers).get("Idempotency-Key"), body: init?.body };
  calls.push(call);
  const handler = routes.get(route);
  if (handler) return handler(call);
  if (/^POST \/api\/orders\/[^/]+\/checkout-telemetry$/.test(route)) return new Response(null, { status: 204 });
  const status = route.match(/^GET \/api\/orders\/([^/]+)\/bind-and-pay-protocol$/);
  if (status && orders.has(status[1])) return protocol(orders.get(status[1])!, "not_started", "checkout");
  throw new Error(`Unexpected route: ${route}`);
};
Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
const container = document.getElementById("app")!;
const records: Order[] = [];
const onRecord = (order: Order) => { records.push(order); };
let root: Root | undefined;
const storageKey = "gss.team.order-id";
const sessionA = '{"accessToken":"fixture-session-A"}';
const sessionB = '{"accessToken":"fixture-session-B"}';
const base = { plan: "team", workspace_name: "Studio", seat_quantity: 5, price_interval: "month", billing_country: "GB" } as const;

function check(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(`${message} | ${container.innerText} | ${calls.slice(-4).map((call) => call.route).join(", ")}`);
}
function text(value: string) { return container.textContent!.includes(value); }
async function waitForText(value: string) {
  for (let i = 0; i < 100 && !text(value); i++) await act(async () => { await new Promise((done) => setTimeout(done, 10)); });
  check(text(value), `Timed out waiting for ${value}`);
}
function button(label: string) {
  const found = [...container.querySelectorAll("button")].find((item) => item.textContent === label);
  check(found, `Missing button ${label}`);
  return found;
}
function field(label: string) {
  const found = [...container.querySelectorAll("label")].find((item) => item.textContent?.startsWith(label));
  const target = found?.htmlFor ? document.getElementById(found.htmlFor) : null;
  check(target instanceof HTMLInputElement || target instanceof HTMLTextAreaElement, `Missing field ${label}`);
  return target;
}
function fill(el: HTMLInputElement | HTMLTextAreaElement, value: string) {
  const prototype = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  Object.getOwnPropertyDescriptor(prototype, "value")!.set!.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
}
function input(name: string, value: string) {
  const el = container.querySelector<HTMLInputElement>(`input[name="${name}"]`);
  check(el, `Missing input ${name}`);
  fill(el, value);
}
async function session(value = sessionA) { await act(async () => fill(field("ChatGPT session"), value)); }
async function mount() {
  await act(async () => root?.unmount());
  root = createRoot(container);
  await act(async () => root!.render(<StrictMode><MantineProvider><OrderNew onRecord={onRecord} /></MantineProvider></StrictMode>));
}
async function selectPlan(plan: string) {
  await act(async () => container.querySelector<HTMLInputElement>(`input[type=radio][value="${plan}"]`)!.click());
}
async function terms(name = "Studio", credential = sessionA) {
  await waitForText("直接建单");
  await act(async () => container.querySelector<HTMLInputElement>('input[placeholder="请选择"]')!.click());
  const region = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find((item) => item.textContent?.includes("(GB)"));
  check(region, "Missing billing country option");
  await act(async () => region.click());
  await act(async () => input("workspace_name", name));
  if (credential) await session(credential);
}
const submit = () => container.querySelector("form")!.requestSubmit();
const posts = () => calls.filter(({ route }) => route === "POST /api/orders");
const payPosts = () => calls.filter(({ route }) => route.endsWith("/bind-and-pay-protocol") && route.startsWith("POST"));
const unavailable = () => Response.json({ detail: "connection interrupted" }, { status: 503 });
function nativeOrder(id: string, status = "awaiting_payment", extra: Partial<Order> = {}): Order {
  const order = { ...base, id, status, checkout_flow: "protocol" as const, checkout_kind: "custom", team_promo_requested: false,
    amount: "75.00", currency: "gbp", session_email: "owner@example.invalid", checkout_url: "https://checkout.example.invalid/fixture", ...extra };
  orders.set(id, order);
  return order;
}
const fixture = (id: string, status = "awaiting_payment", extra: Partial<Order> = {}) => Response.json(nativeOrder(id, status, extra));
function protocol(order: Order, state: string, stage: BindAndPayProtocolResult["stage"] = "payment", extra: Partial<BindAndPayProtocolResult> = {}) {
  return Response.json({ state, stage, order, ...extra });
}
function paymentButton() {
  const found = [...container.querySelectorAll("button")].find((item) => item.textContent?.startsWith("协议支付 "));
  check(found, "Missing protocol payment button");
  return found;
}
async function cardAndBilling() {
  for (const [label, value] of [["卡号", "4242424242424242"], ["到期月份", "12"], ["到期年份", "2030"], ["CVC", "123"],
    ["持卡人姓名", "Fixture Buyer"], ["街道地址", "1 Fixture Street"], ["城市", "London"], ["州 / 省", "London"], ["邮编", "SW1A 1AA"]]) {
    await act(async () => fill(field(label), value));
  }
}
function noCredentials(raw: string | null) {
  check(raw && !raw.includes("session") && !raw.includes("accessToken") && !raw.includes("password"), "Stored Team reference contains a credential");
}

async function run() {
  await mount();
  check(calls.length === 0 && text("ChatGPT session"), "Plus must begin without Team requests");
  await selectPlan("team");
  check(text("ChatGPT session") && text("2FA") && !text("优惠资格") && calls.length === 0, "Native Team must not query connector capability");
  await terms("  Studio  ", "");
  await act(async () => submit());
  check(posts().length === 0 && text("请登录或重新粘贴"), "Native create requires session or login");
  await session();
  await act(async () => input("seat_quantity", "2e1"));
  await act(async () => submit());
  check(posts().length === 0 && text("席位数须为"), "Seat validation precedes creation");
  await act(async () => input("seat_quantity", "5"));

  let finishCreate!: (reply: Response) => void;
  routes.set("POST /api/orders", () => new Promise<Response>((resolve) => { finishCreate = resolve; }));
  await act(async () => { submit(); submit(); });
  check(posts().length === 1, "Double submit shares a synchronous lock");
  noCredentials(sessionStorage.getItem(storageKey));
  await act(async () => finishCreate(unavailable()));
  routes.set("POST /api/orders", unavailable);
  await session(`  ${sessionA}  `);
  await act(async () => input("workspace_name", "Studio "));
  await act(async () => submit());
  check(posts().length === 2 && posts()[0].key === posts()[1].key, "Trim-only changes reuse the original key");
  await session(sessionB);
  check(!sessionStorage.getItem(storageKey), "Changing session immediately forgets the prior attempt");
  routes.set("POST /api/orders", () => fixture("one"));
  await act(async () => submit());
  await waitForText("Team 协议支付");
  const created = posts()[2];
  check(created.key !== posts()[0].key, "A different account needs a fresh creation key");
  check(JSON.stringify(JSON.parse(String(created.body))) === JSON.stringify({ plan: "team", checkout_flow: "protocol", session: sessionB,
    workspace_name: "Studio", seat_quantity: 5, price_interval: "month", billing_country: "GB" }), "Native Team request has only the intended fields");
  check(field("账单邮箱").value === "owner@example.invalid" && field("账单国家（两位代码）").value === "GB" && text("£75.00"), "Payment uses the returned email, country and quote");
  check(!container.querySelector("a") && !text("Plus 协议支付"), "Native Team never exposes external checkout links");
  check(sessionStorage.getItem(storageKey) === JSON.stringify({ id: "one", key: created.key, flow: "protocol" }), "Only ID, key and flow remain after creation");
  check(!calls.some(({ route }) => route.includes("team-billing")), "Native order never depends on a connector");

  await cardAndBilling();
  let finishPay!: (reply: Response) => void;
  routes.set("POST /api/orders/one/bind-and-pay-protocol", () => new Promise<Response>((resolve) => { finishPay = resolve; }));
  await act(async () => { paymentButton().click(); paymentButton().click(); });
  check(payPosts().length === 1 && button("重新开始").disabled, "Payment locks reset and duplicate clicks");
  await act(async () => { button("重新开始").click(); submit(); });
  check(posts().length === 3 && text("Team 协议支付"), "An in-flight payment prevents reset and order creation");
  const firstPayment = JSON.parse(String(payPosts()[0].body));
  check(firstPayment.expected_amount === "75.00" && firstPayment.expected_currency === "gbp" && firstPayment.billing.email === "owner@example.invalid", "The payment POST carries the confirmed quote and real billing");
  await act(async () => finishPay(protocol(nativeOrder("one", "awaiting_payment", { amount: "82.50" }), "pending", "checkout")));
  await waitForText("£82.50");
  check(text("£82.50") && text("我已确认应付金额") && paymentButton().disabled && payPosts().length === 1, "A changed quote requires explicit confirmation and no automatic POST");
  await act(async () => container.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
  check(!paymentButton().disabled, "Confirmed new amount permits an explicit continuation");
  routes.set("POST /api/orders/one/bind-and-pay-protocol", () => protocol(nativeOrder("one", "verifying"), "pending", "payment", { intent_status: "succeeded" }));
  await act(async () => paymentButton().click());
  check(payPosts().length === 2 && JSON.parse(String(payPosts()[1].body)).expected_amount === "82.50", "Continuation uses the newly confirmed amount");
  check(text("正在确认订阅") && !text("Team 工作区已开通") && records.length === 0 && paymentButton().disabled, "HTTP 200 and succeeded PI are not Team activation");

  for (const [state, status] of [["unknown", "unknown"], ["requires_action", "requires_action"], ["card_declined", "failed"]]) {
    routes.set("GET /api/orders/one/bind-and-pay-protocol", () => protocol(nativeOrder("one", status), state, "payment", {
      next_action: { type: "use_stripe_sdk" }, message: `fixture ${state}`,
    }));
    await act(async () => button("查询协议状态").click());
    check(text(`fixture ${state}`) && paymentButton().disabled && !container.querySelector("a") && records.length === 0,
      `${state} must remain an actual read-only protocol result`);
    check(payPosts().length === 2, "GET status must not issue another payment");
  }
  routes.set("GET /api/orders/one/bind-and-pay-protocol", () => protocol(nativeOrder("one", "delivered", { subscription: { active: true } }), "paid"));
  await act(async () => button("查询协议状态").click());
  check(text("Team 工作区已开通") && records.length === 1 && records[0].id === "one" && !text("查询协议状态") && !container.querySelector("a"), "Only the matching activated order finishes Team");
}

async function recoverBeforeId() {
  const create = "POST /api/orders";
  const lookup = "GET /api/orders/attempt";
  const draft = { ...base, price_interval: "year" };
  const pending = (key: string, value = draft) => JSON.stringify({ key, draft: value, flow: "protocol" });
  const merchant = "fixture.native-creation-key";
  const committedKey = localStorage.getItem(merchant);
  if (!committedKey) {
    routes.set(create, ({ key, body }) => {
      check(key && sessionStorage.getItem(storageKey) === pending(key), "Persist terms and key before the create request, never session");
      check(JSON.parse(String(body)).session === sessionA && JSON.parse(String(body)).checkout_flow === "protocol", "Create uses the in-memory session");
      localStorage.setItem(merchant, key);
      return new Promise<Response>(() => {});
    });
    await mount();
    await selectPlan("team");
    await terms();
    await act(async () => {
      const interval = container.querySelector<HTMLSelectElement>('select[name="price_interval"]')!;
      interval.value = "year";
      interval.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => submit());
    check(posts().length === 1, "One create precedes actual browser reload");
    location.reload();
    return new Promise<void>(() => {});
  }
  routes.set(lookup, ({ key, body }) => {
    check(key === committedKey && body == null, "Recovery uses only the original key");
    return fixture("committed", "verifying", { seat_quantity: 1, price_interval: "month" });
  });
  routes.set("GET /api/orders/committed/bind-and-pay-protocol", () => protocol(nativeOrder("committed", "verifying", { seat_quantity: 1 }), "pending"));
  await mount();
  await waitForText("正在确认订阅");
  check(posts().length === 0 && payPosts().length === 0 && paymentButton().disabled, "Reload recovers through GET without create or payment POST");
  check(text("席位数1") && text("计费周期月付"), "Restored summary uses actual server terms");
  noCredentials(sessionStorage.getItem(storageKey));

  const retryKey = "unseen-key";
  sessionStorage.setItem(storageKey, pending(retryKey));
  routes.set(lookup, () => new Response(null, { status: 404 }));
  await mount();
  await waitForText("重试创建订单");
  check(field("ChatGPT session").value === "" && text("重新登录或填写 session"), "404 requires session re-entry");
  await act(async () => button("重试创建订单").click());
  check(posts().length === 0 && sessionStorage.getItem(storageKey) === pending(retryKey), "Missing session cannot discard or replay the restored key");
  await session();
  routes.set(create, () => fixture("retried"));
  await act(async () => button("重试创建订单").click());
  check(posts().length === 1 && posts()[0].key === retryKey && JSON.parse(String(posts()[0].body)).price_interval === "year", "Explicit retry after re-entry uses the same key and terms");

  sessionStorage.setItem(storageKey, pending("edited"));
  await mount();
  await waitForText("重试创建订单");
  await session();
  await session(sessionB);
  check(!sessionStorage.getItem(storageKey), "Changing the re-entered account releases the pending key");
  await act(async () => input("workspace_name", "Changed studio"));
  await act(async () => submit());
  check(posts().at(-1)?.key !== "edited" && JSON.parse(String(posts().at(-1)?.body)).workspace_name === "Changed studio", "Edited terms get a fresh key");

  sessionStorage.setItem(storageKey, pending("interrupted"));
  routes.set(lookup, unavailable);
  await mount();
  await waitForText("重新读取订单");
  check(!text("直接建单") && !text("ChatGPT session"), "Lookup errors retain the unresolved attempt instead of recreating");
  routes.set(lookup, () => { throw new TypeError("offline"); });
  await act(async () => button("重新读取订单").click());
  check(text("offline") && sessionStorage.getItem(storageKey) === pending("interrupted"), "Network failures preserve pending reference");
  let finish!: (response: Response) => void;
  routes.set(lookup, () => new Promise<Response>((resolve) => { finish = resolve; }));
  await act(async () => button("重新读取订单").click());
  await act(async () => button("重新开始").click());
  await act(async () => finish(fixture("late-lookup")));
  check(!sessionStorage.getItem(storageKey) && !text("Team 协议支付"), "A lookup completing after reset is ignored");
}

async function checkoutWithoutStorage() {
  const disk = window.sessionStorage;
  const stale = JSON.stringify({ id: "stale-order", key: "stale-key" });
  disk.setItem(storageKey, stale);
  let readable = false;
  let writable = false;
  Object.defineProperty(window, "sessionStorage", { configurable: true, value: {
    getItem(key: string) { if (!readable) throw new DOMException("Storage blocked", "SecurityError"); return disk.getItem(key); },
    setItem(key: string, value: string) { if (!writable) throw new DOMException("Read-only", "QuotaExceededError"); disk.setItem(key, value); },
    removeItem(key: string) { if (!writable) throw new DOMException("Read-only", "SecurityError"); disk.removeItem(key); },
  } });
  await mount();
  await selectPlan("team");
  await terms("Memory studio");
  routes.set("POST /api/orders", unavailable);
  await act(async () => submit());
  check(posts().length === 1 && text("刷新恢复需要可用的标签页存储"), "Blocked storage still supports native creation");
  const first = posts()[0];
  readable = true;
  routes.set("GET /api/orders/attempt", () => new Response(null, { status: 404 }));
  await mount();
  await waitForText("重试创建订单");
  check(calls.filter(({ route }) => route === "GET /api/orders/attempt").every(({ key }) => key === first.key), "Memory reference takes precedence over a stale read-only record");
  await session();
  routes.set("POST /api/orders", () => fixture("memory"));
  await act(async () => { submit(); submit(); });
  check(posts().length === 2 && posts()[1].key === first.key && posts()[1].body === first.body, "Memory-only retry keeps the same normalized body and key");
  check(text("Team 协议支付") && !container.querySelector("a"), "Protocol payment is available without browser storage");
  routes.set("GET /api/orders/memory", () => fixture("memory"));
  await mount();
  await waitForText("Team 协议支付");
  check(disk.getItem(storageKey) === stale, "Read-only disk remains untouched");
  await act(async () => button("重新开始").click());
  const before = calls.length;
  await mount();
  check(text("Plus 优惠资格") && calls.length === before, "In-memory removal overrides stale disk on remount");
  await selectPlan("team");
  await terms("Memory studio");
  writable = true;
  routes.set("POST /api/orders", () => fixture("new-memory"));
  await act(async () => submit());
  check(posts().at(-1)?.key !== first.key && JSON.parse(disk.getItem(storageKey)!).id === "new-memory", "New attempts restore persistence once storage works");
}

async function choosePromotion() {
  await mount();
  await selectPlan("team");
  await terms();
  await act(async () => input("promo_code", "  FIXTURE-OFFER  "));
  routes.set("POST /api/orders", () => fixture("promo"));
  await act(async () => button("使用优惠码建单").click());
  check(text("优惠码建单方式与本次选择不一致") && !text("Team 协议支付"), "Mismatched promotion receipt must not offer payment");
  const first = posts()[0];
  check(JSON.parse(String(first.body)).promo_code === "FIXTURE-OFFER", "Promotion is trimmed");
  await act(async () => input("promo_code", "FIXTURE-OFFER "));
  routes.set("POST /api/orders", () => fixture("promo", "awaiting_payment", { team_promo_requested: true, team_quote: null }));
  await act(async () => button("使用优惠码建单").click());
  check(posts()[1].key === first.key && text("Team 协议支付"), "Unchanged promotion retry retains its key and accepts a nullable quote");
  check(!sessionStorage.getItem(storageKey)?.includes("FIXTURE-OFFER"), "Confirmed order releases the draft promotion");
  await act(async () => button("重新开始").click());
  await terms();
  routes.set("POST /api/orders", () => fixture("direct"));
  await act(async () => button("直接建单").click());
  const direct = posts().at(-1)!;
  check(direct.key !== first.key && !("promo_code" in JSON.parse(String(direct.body))), "Promotion is isolated to the chosen order");
}

async function legacyConnector() {
  const old = (status: string) => fixture("legacy", status, { checkout_flow: "connector", checkout_kind: "hosted" });
  sessionStorage.setItem(storageKey, "legacy");
  routes.set("GET /api/orders/legacy", () => old("awaiting_payment"));
  routes.set("GET /api/team-billing", () => Response.json({ available: false }));
  await mount();
  await waitForText("当前环境尚未配置");
  check(!container.querySelector("a") && !text("卡号"), "Legacy connector retains capability gating and hosted presentation");
  routes.set("GET /api/team-billing", unavailable);
  await act(async () => button("重新检查连接").click());
  check(text("未能读取 Team 账单服务状态"), "Legacy capability errors remain distinct");
  routes.set("GET /api/team-billing", () => Response.json({ available: true }));
  await act(async () => button("重新检查连接").click());
  check(container.querySelector('a[href="https://checkout.example.invalid/fixture"]'), "Legacy orders still offer official checkout");
  routes.set("POST /api/orders/legacy/verify", () => old("delivered"));
  await act(async () => button("查询订单状态").click());
  check(text("已开通") && records[0]?.id === "legacy", "Legacy verification still works");
  check(!calls.some(({ route }) => route.endsWith("bind-and-pay-protocol")), "Legacy orders stay off native payment endpoints");
  sessionStorage.setItem(storageKey, JSON.stringify({ key: "legacy-key", draft: base }));
  routes.set("GET /api/team-billing/order", ({ key, body }) => {
    check(key === "legacy-key" && !body, "Old pending references use connector GET and original key");
    return old("paying");
  });
  await mount();
  await waitForText("支付中");
  check(posts().length === 0 && !text("Team 协议支付"), "Old pending recovery does not create a new native order");
}

async function loginSession() {
  await mount();
  await selectPlan("team");
  await terms("Studio", "");
  await act(async () => button("使用账号密码＋2FA 获取 session").click());
  const job = { id: "login-job", country: "GB", state: "completed", entries: [{ id: "entry", email: "login@example.invalid", state: "succeeded", message: "ready", session_ready: true }] };
  routes.set("POST /api/session-logins", () => Response.json(job));
  routes.set("GET /api/session-logins/login-job", () => Response.json(job));
  routes.set("GET /api/session-logins/login-job/sessions/entry", () => Response.json({ session: sessionA, session_login_id: "login-one", country: "GB" }));
  await act(async () => fill(field("账号列表"), "login@example.invalid----fixture-password----FIXTURE2FA"));
  await act(async () => button("重登并获取 session").click());
  await act(async () => button("使用此 session").click());
  check(field("ChatGPT session").value === sessionA, "Login session is imported into Team");
  routes.set("POST /api/orders", unavailable);
  await act(async () => submit());
  const first = posts()[0];
  const body = JSON.parse(String(first.body));
  check(body.session_login_id === "login-one" && !("session" in body), "Login reference takes precedence over raw session");
  noCredentials(sessionStorage.getItem(storageKey));
  await session(` ${sessionA} `);
  await act(async () => submit());
  check(posts()[1].key === first.key && JSON.parse(String(posts()[1].body)).session_login_id === "login-one", "Whitespace preserves login identity and key");
  routes.set("GET /api/session-logins/login-job/sessions/entry", () => Response.json({ session: sessionA, session_login_id: "login-two", country: "GB" }));
  await act(async () => button("使用此 session").click());
  check(!sessionStorage.getItem(storageKey), "Changing login credential clears the attempt even when session text matches");
  await act(async () => submit());
  check(posts()[2].key !== first.key && JSON.parse(String(posts()[2].body)).session_login_id === "login-two", "Changed login gets a fresh key");
  await session(sessionB);
  await act(async () => submit());
  const edited = JSON.parse(String(posts()[3].body));
  check(edited.session === sessionB && !("session_login_id" in edited), "Editing imported session clears the old login reference");
  const lookupKey = posts()[3].key;
  routes.set("GET /api/orders/attempt", ({ key }) => { check(key === lookupKey, "Manual recovery retains key"); return fixture("login-recovered"); });
  await act(async () => button("查询上次建单").click());
  check(posts().length === 4 && text("Team 协议支付"), "A lost create response can be recovered by key without another POST");
}

async function lateResponses() {
  await mount();
  await selectPlan("team");
  await terms();
  let finishCreate!: (reply: Response) => void;
  routes.set("POST /api/orders", () => new Promise<Response>((resolve) => { finishCreate = resolve; }));
  await act(async () => submit());
  await act(async () => button("重新开始").click());
  await act(async () => finishCreate(fixture("abandoned", "delivered", { subscription: { active: true } })));
  check(records.length === 0 && !text("Team 工作区已开通") && !sessionStorage.getItem(storageKey), "Late successful create cannot revive a reset order");
  await terms();
  routes.set("POST /api/orders", () => fixture("wrong-flow", "awaiting_payment", { checkout_flow: "connector" }));
  await act(async () => submit());
  check(text("结账方式不符") && !container.querySelector("a") && !text("Team 协议支付"), "Wrong-flow create receipt is rejected");
  routes.set("POST /api/orders", () => fixture("old"));
  await act(async () => submit());
  let finishQuery!: (reply: Response) => void;
  routes.set("GET /api/orders/old/bind-and-pay-protocol", () => new Promise<Response>((resolve) => { finishQuery = resolve; }));
  await act(async () => button("查询协议状态").click());
  check(button("重新开始").disabled, "Protocol lookup shares the reset lock");
  sessionStorage.setItem(storageKey, JSON.stringify({ id: "new", key: "new-key", flow: "protocol" }));
  routes.set("GET /api/orders/new", () => fixture("new"));
  await mount();
  await waitForText("Team 协议支付");
  await act(async () => finishQuery(protocol(nativeOrder("old", "delivered", { subscription: { active: true } }), "paid")));
  check(records.length === 0 && JSON.parse(sessionStorage.getItem(storageKey)!).id === "new" && !text("Team 工作区已开通"), "Late protocol callbacks after unmount cannot replace the new order");
  routes.set("GET /api/orders/new/bind-and-pay-protocol", () => Response.json({ state: "paid", stage: "payment", intent_status: "succeeded" }));
  await act(async () => button("查询协议状态").click());
  check(text("协议状态缺少订单回执") && records.length === 0 && paymentButton().disabled && !text("Team 工作区已开通"), "Paid text without an order receipt must be rejected before displaying a result");
  for (const status of ["unknown", "verifying"]) {
    routes.set("GET /api/orders/new/bind-and-pay-protocol", () => protocol(nativeOrder("new", status, { subscription: { active: true } }), "pending", "payment", { intent_status: "succeeded" }));
    await act(async () => button("查询协议状态").click());
    check(records.length === 0 && !text("Team 工作区已开通") && paymentButton().disabled, `${status} cannot complete from subscription.active or a succeeded PI`);
  }
  routes.set("GET /api/orders/new/bind-and-pay-protocol", () => protocol(nativeOrder("new", "awaiting_payment"), "unknown", "payment"));
  await mount();
  await waitForText("Team 协议支付");
  check(text("unknown") && paymentButton().disabled && payPosts().length === 0, "Restored protocol state prevents replay even when the order still says awaiting_payment");
  routes.set("GET /api/orders/new/bind-and-pay-protocol", unavailable);
  await act(async () => button("查询协议状态").click());
  check(text("connection interrupted") && paymentButton().disabled && payPosts().length === 0, "A failed status GET stays read-only");
  for (const extra of [{ id: "other" }, { plan: "plus" }, { checkout_flow: "connector" as const }]) {
    routes.set("GET /api/orders/new/bind-and-pay-protocol", () => protocol(nativeOrder("new", "delivered", { subscription: { active: true }, ...extra }), "paid"));
    await act(async () => button("查询协议状态").click());
    check(text("与当前 Team 订单不符") && records.length === 0 && paymentButton().disabled && !text("Team 工作区已开通"), "Wrong ID, plan or flow cannot complete the current order");
  }
  routes.set("GET /api/orders/new/bind-and-pay-protocol", () => Response.json({ state: "paid", stage: "payment" }));
  await mount();
  await waitForText("协议状态缺少订单回执");
  check(paymentButton().disabled && records.length === 0, "An invalid initial status receipt keeps the restored payment read-only");
}

async function resumeOriginalOrder() {
  for (const status of ["paying", "unknown", "verifying"]) {
    const id = `resume-${status}`;
    const route = `/api/orders/${id}/bind-and-pay-protocol`;
    const before = payPosts().length;
    const intent_status = status === "verifying" ? "succeeded" : "requires_confirmation";
    const resume = () => protocol(nativeOrder(id, status), "pending", "payment", { resume_allowed: true, intent_status });
    sessionStorage.setItem(storageKey, JSON.stringify({ id, key: `${id}-key`, flow: "protocol" }));
    routes.set(`GET /api/orders/${id}`, () => fixture(id, status));
    routes.set(`GET ${route}`, resume);
    await mount();
    await waitForText("Team 协议支付");
    check(!paymentButton().disabled && payPosts().length === before && records.length === 0,
      `${status} with an explicit payment continuation must enable the button without automatically submitting or finishing`);
    await cardAndBilling();
    routes.set(`GET ${route}`, () => protocol(nativeOrder(id, status), "pending", "payment", { intent_status }));
    await act(async () => button("查询协议状态").click());
    check(paymentButton().disabled && payPosts().length === before, "A pending payment without resume_allowed remains read-only");
    for (const state of ["unknown", "requires_action", "card_declined"]) {
      routes.set(`GET ${route}`, () => protocol(nativeOrder(id, status), state, "payment", { resume_allowed: true, intent_status }));
      await act(async () => button("查询协议状态").click());
      check(paymentButton().disabled && payPosts().length === before, `${state} must still pass protocolPostReady before any continuation`);
    }
    for (const terminal of ["failed", "rejected", "refunded"]) {
      routes.set(`GET ${route}`, () => protocol(nativeOrder(id, terminal), "pending", "payment", { resume_allowed: true, intent_status }));
      await act(async () => button("查询协议状态").click());
      check(paymentButton().disabled && payPosts().length === before, `${terminal} cannot resume even when the protocol flag is true`);
    }
    routes.set(`GET ${route}`, resume);
    await act(async () => button("查询协议状态").click());
    check(!paymentButton().disabled && payPosts().length === before && posts().length === 0, "Read-only status can enable explicit continuation of the same order without creating a replacement");
    let finish!: (reply: Response) => void;
    routes.set(`POST ${route}`, () => new Promise<Response>((resolve) => { finish = resolve; }));
    await act(async () => { paymentButton().click(); paymentButton().click(); });
    check(payPosts().length === before + 1 && payPosts().at(-1)?.route === `POST ${route}`, "Only an explicit click resumes the original order, once");
    const payload = JSON.parse(String(payPosts().at(-1)?.body));
    check(payload.expected_amount === "75.00" && payload.expected_currency === "gbp", "Continuation retains the current confirmed quote");
    if (status === "verifying") {
      await act(async () => finish(protocol(nativeOrder(id, "delivered", { subscription: { active: true } }), "paid")));
      await waitForText("Team 工作区已开通");
      check(records.length === 1 && records[0].id === id, "A succeeded PI with an unstarted loader finishes only after explicit continuation returns delivery");
    } else {
      await act(async () => finish(protocol(nativeOrder(id, "verifying"), "pending", "payment", { intent_status: "succeeded" })));
      await waitForText("正在确认订阅");
      check(paymentButton().disabled && records.length === 0, "Continuation awaiting activation stays read-only until a new server-approved step");
    }
  }
  check(posts().length === 0 && payPosts().length === 3, "All continuations preserve their existing order IDs without creating new orders or replaying from GET");
}

const scenarios: Record<string, () => Promise<void>> = {
  "#before-id": recoverBeforeId,
  "#blocked-storage": checkoutWithoutStorage,
  "#promotion": choosePromotion,
  "#connector": legacyConnector,
  "#login": loginSession,
  "#late": lateResponses,
  "#resume": resumeOriginalOrder,
};
void (scenarios[location.hash] ?? run)().then(() => { document.title = "team-hosted-pass"; }).catch((error) => {
  document.title = `team-hosted-fail: ${error instanceof Error ? error.message : String(error)}`;
});
