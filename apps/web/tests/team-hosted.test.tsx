import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";
import { promisify } from "node:util";
import { build } from "esbuild";
import { MantineProvider } from "@mantine/core";
import { renderToStaticMarkup } from "react-dom/server";

import { createOrder, getTeamBilling, getTeamOrderByKey, verifyOrder, type Order } from "../src/api/client";
import { readTeamOrderReference, storeTeamOrderReference, recordOrder } from "../src/api/history";
import { ProtocolPayPanel } from "../src/components/ProtocolPayPanel";
import { OrderSummary } from "../src/components/OrderSummary";
import { TeamCheckout, TeamOrderNew } from "../src/pages/TeamOrderNew";
import { EMPTY_TEAM_DRAFT, teamOrderInput } from "../src/plans";

const draft = { ...EMPTY_TEAM_DRAFT, billing_country: "GB", workspace_name: "  Studio  " };
const input = { plan: "team", workspace_name: "Studio", seat_quantity: 5, price_interval: "month", billing_country: "GB" } as const;
const order: Order = { ...input, id: "fixture", status: "awaiting_payment", checkout_kind: "hosted",
  checkout_url: "https://checkout.example.invalid/fixture" };

function render(view: React.ReactNode) {
  return renderToStaticMarkup(<MantineProvider>{view}</MantineProvider>);
}

test("workspace is trimmed and limited to 100 characters, seats default to five, month/year use whole seats", () => {
  assert.deepEqual(teamOrderInput(draft), input);
  assert.throws(() => teamOrderInput({ ...draft, workspace_name: " \t " }), /工作区名称/);
  assert.throws(() => teamOrderInput({ ...draft, workspace_name: "组".repeat(101) }), /工作区名称/);
  assert.equal(teamOrderInput({ ...draft, workspace_name: ` ${"组".repeat(100)} ` }).workspace_name.length, 100);
  for (const value of ["", "-1", "0", "1000", "5.0", "2.9", "5e1", "+5", "0x10", " 5", "5 ", "NaN"]) {
    assert.throws(() => teamOrderInput({ ...draft, seat_quantity: value }), /席位数/, value);
  }
  for (const value of ["1", "2", "999"]) assert.equal(teamOrderInput({ ...draft, seat_quantity: value }).seat_quantity, Number(value));
  assert.equal(teamOrderInput({ ...draft, price_interval: "year" }).price_interval, "year");
  assert.throws(() => teamOrderInput({ ...draft, billing_country: "" }), /账单国家/);
});

test("historical connector requests retain their explicit flow, caller key and bodyless verification", async (t) => {
  const calls: { url: string; init?: RequestInit }[] = [];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    calls.push({ url: String(url), init });
    return Response.json(order);
  });
  const connector = { ...input, checkout_flow: "connector" } as const;
  const extra = { ...connector, session: "unused", session_login_id: "unused", promo_code: " ", payment_method_token: "unused" };
  assert.deepEqual(await createOrder(extra, "fixture-retry"), order);
  await createOrder(connector, "fixture-retry");
  await verifyOrder("id/with space");
  assert.equal(calls.length, 3);
  for (const { url, init } of calls.slice(0, 2)) {
    assert.equal(url, "/api/orders");
    assert.equal(init?.method, "POST");
    assert.equal(new Headers(init?.headers).get("Idempotency-Key"), "fixture-retry");
    assert.deepEqual(JSON.parse(String(init?.body)), connector);
  }
  assert.deepEqual(calls[2], { url: "/api/orders/id%2Fwith%20space/verify", init: { method: "POST" } });
});

test("Team submits a trimmed promotion code only for the chosen order", async (t) => {
  const withPromo = teamOrderInput({ ...draft, promo_code: "  FIXTURE-OFFER  " });
  assert.deepEqual(withPromo, { ...input, promo_code: "FIXTURE-OFFER" });
  assert.throws(() => teamOrderInput({ ...draft, promo_code: "A".repeat(201) }), /优惠码/);
  const request = t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, "/api/orders");
    assert.deepEqual(JSON.parse(init.body), { ...withPromo, checkout_flow: "protocol", session: "fixture-session" });
    assert.equal(new Headers(init.headers).get("Idempotency-Key"), "promo-key");
    return Response.json({ ...order, team_promo_requested: true });
  });
  assert.equal((await createOrder({ ...withPromo, session: "fixture-session" }, "promo-key")).team_promo_requested, true);
  assert.equal(request.mock.callCount(), 1);
});

test("Plus still creates a session order with its original payload and generated key", async (t) => {
  t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, "/api/orders");
    assert.ok(new Headers(init.headers).get("Idempotency-Key"));
    assert.deepEqual(JSON.parse(init.body), { plan: "plus", billing_country: "US", session: "fixture", session_login_id: "login-id",
      promo_code: "", promo_campaign_id: "campaign", workspace_name: "", price_interval: "month",
      mode: { account_source: "customer_session", card_source: "customer", billing_mode: "promo", risk_acknowledged: true } });
    return Response.json({ ...order, plan: "plus" });
  });
  assert.equal((await createOrder({ plan: "plus", billing_country: "US", session: "fixture", session_login_id: "login-id", promo_campaign_id: "campaign" })).plan, "plus");
});

test("lookup before an order ID uses a bodyless GET with the creation key and distinguishes 404 from failure", async (t) => {
  const signal = new AbortController().signal;
  const responses = [Response.json(order), new Response(null, { status: 404 }),
    Response.json({ detail: "temporarily unavailable" }, { status: 503 }), Response.json(null)];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, "/api/team-billing/order");
    assert.equal(init.method, "GET");
    assert.equal(init.body, undefined);
    assert.equal(init.cache, "no-store");
    assert.equal(init.signal, signal);
    assert.deepEqual([...new Headers(init.headers)], [["idempotency-key", "creation-key"]]);
    const response = responses.shift();
    if (!response) throw new TypeError("offline");
    return response;
  });
  const lookup = () => getTeamOrderByKey("creation-key", signal);
  assert.deepEqual(await lookup(), order);
  assert.equal(await lookup(), undefined);
  await assert.rejects(lookup(), /temporarily unavailable/);
  await assert.rejects(lookup(), /订单无效/);
  await assert.rejects(lookup(), /offline/);
});

test("Team capability separates a missing connector from network and response errors", async (t) => {
  const responses = [Response.json({ available: false }), Response.json({ available: true }), Response.json({}),
    Response.json({ detail: "fixture unavailable" }, { status: 503 })];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, "/api/team-billing");
    assert.equal(init.method ?? "GET", "GET");
    const response = responses.shift();
    if (!response) throw new Error("offline");
    return response;
  });
  assert.deepEqual(await getTeamBilling(), { available: false });
  assert.deepEqual(await getTeamBilling(), { available: true });
  await assert.rejects(getTeamBilling(), /响应无效/);
  await assert.rejects(getTeamBilling(), /fixture unavailable/);
  await assert.rejects(getTeamBilling(), /offline/);
});

test("Team defaults to session login/import and protocol checkout with per-order promotion", () => {
  const html = render(<TeamOrderNew onRecord={() => {}} onPlan={() => {}} />);
  for (const field of ["工作区名称", "席位数", "计费周期", "账单国家/地区", "优惠码", "选填。由账单方核验。", 'value="5"', "ChatGPT session", "2FA", "协议支付", "直接建单"]) assert.ok(html.includes(field), field);
  for (const field of ["CVC", "卡号", "优惠资格", "protocol-pay-panel", "官方结账", "正在检查 Team 账单服务"]) assert.ok(!html.includes(field), field);
});

test("only an available, awaiting Team order offers its hosted checkout; verification uses the returned state", () => {
  for (const [status, label] of Object.entries({ awaiting_payment: "等待支付", paying: "支付中", processing: "正在处理付款", verifying: "正在确认订阅", delivered: "已开通", failed: "失败" })) {
    const html = render(<TeamCheckout order={{ ...order, status }} available busy={false} onVerify={() => {}} />);
    assert.ok(html.includes(label));
    assert.equal(html.includes(order.checkout_url!), status === "awaiting_payment");
    assert.equal(html.includes("查询订单状态"), !["delivered", "failed"].includes(status));
  }
  const custom = render(<TeamCheckout order={{ ...order, checkout_kind: "custom" }} available busy={false} onVerify={() => {}} />);
  assert.ok(custom.includes(order.checkout_url!));
  assert.ok(custom.includes("打开官方结账页"));
  assert.ok(custom.includes("后台验证"));
  const openInProvider = render(<TeamCheckout order={{ ...order, checkout_kind: "custom", checkout_url: null }} available busy={false} onVerify={() => {}} />);
  assert.ok(openInProvider.includes("原页面继续验证和付款"));
  assert.ok(!openInProvider.includes("打开官方结账页"));
  const hidden = render(<TeamCheckout order={order} available={false} busy={false} onVerify={() => {}} />);
  assert.ok(!hidden.includes(order.checkout_url!));
  const missing = render(<TeamCheckout order={{ ...order, checkout_url: null }} available busy={false} onVerify={() => {}} />);
  assert.ok(missing.includes("尚未返回可用的结账链接"));
  assert.ok(!missing.includes("打开官方结账页"));
});

test("summary reads the provider workspace, seat count, interval, country and amount after creation", () => {
  const unquoted = render(<OrderSummary plan="team" country="GB" teamDraft={draft} order={null} />);
  assert.ok(unquoted.includes("Studio"));
  assert.ok(unquoted.includes("创建订单后显示实时报价"));
  assert.ok(!unquoted.includes("$"));
  const quoted = render(<OrderSummary plan="team" country="GB" teamDraft={draft} order={{ ...order, workspace_name: "Team Research",
    billing_country: "US", seat_quantity: 12, price_interval: "year", amount: "79.50", currency: "usd" }} />);
  for (const field of ["Team Research", ">12<", "年付", "美国 (US)", "$79.50"]) assert.ok(quoted.includes(field), field);
  const zero = render(<OrderSummary plan="team" country="GB" order={{ ...order, seat_quantity: 1, amount: "0", currency: "usd" }} />);
  assert.ok(zero.includes("$0.00"));
  assert.ok(!zero.includes("以官方结账页报价为准"));
});

test("display a one-seat EGP invoice and show only the provider's offer terms", () => {
  const egypt: Order = { ...order, checkout_kind: "custom", seat_quantity: 1, billing_country: "EG", currency: "EGP", amount: "920",
    team_quote: { subtotal: "1150", discount: "230", tax_exclusive: "0", applied_balance: "0", percent_off: "20", duration_months: 48, max_discounted_seats: 1 } };
  const summary = (value: Order) => render(<OrderSummary plan={value.plan === "team" ? "team" : "plus"} country="EG" order={value} />).replace(/\u00a0/g, " ");
  const html = summary(egypt);
  for (const field of ["埃及 (EG)", ">1<", "EGP 1,150.00", "EGP 230.00", "20%", "48 个月", "优惠席位上限", "1 个席位", "EGP 920.00"]) assert.ok(html.includes(field), field);
  assert.equal(html.split("EGP 0.00").length - 1, 2);
  const partial = summary({ ...egypt, team_quote: { ...egypt.team_quote!, percent_off: null, duration_months: null, max_discounted_seats: null } });
  assert.ok(!partial.includes("优惠比例") && !partial.includes("优惠期限") && !partial.includes("优惠席位上限"));
  const otherOffer = summary({ ...egypt, team_quote: { ...egypt.team_quote!, max_discounted_seats: 3 } });
  assert.ok(otherOffer.includes("3 个席位"));
  const plus = summary({ ...egypt, plan: "plus" });
  assert.ok(!plus.includes("优惠金额") && !plus.includes("优惠比例"));
});

test("protocol creation defaults to native flow and selects exactly one in-memory credential", async (t) => {
  const bodies: Record<string, unknown>[] = [];
  t.mock.method(globalThis, "fetch", async (_url, init) => { bodies.push(JSON.parse(init.body)); return Response.json(order); });
  await createOrder({ ...input, session: "  session-A  " }, "native-key");
  await createOrder({ ...input, checkout_flow: "protocol", session: "session-B", session_login_id: " login-A " }, "login-key");
  assert.deepEqual(bodies, [{ ...input, checkout_flow: "protocol", session: "session-A" }, { ...input, checkout_flow: "protocol", session_login_id: "login-A" }]);
  await assert.rejects(createOrder(input, "missing-credential"), /session/);
  await assert.rejects(createOrder({ ...input, session: "session" }, " "), /请求标识/);
  assert.equal(bodies.length, 2);
});

test("protocol recovery uses the native attempt route and rejects connector receipts", async (t) => {
  const native = { ...order, checkout_flow: "protocol" };
  const replies = [Response.json(native), new Response(null, { status: 404 }), Response.json(order), Response.json({ ...native, plan: "plus" })];
  t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, "/api/orders/attempt");
    assert.equal(init.method, "GET");
    assert.equal(init.body, undefined);
    assert.equal(new Headers(init.headers).get("Idempotency-Key"), "native-key");
    return replies.shift()!;
  });
  const lookup = () => getTeamOrderByKey("native-key", undefined, "protocol");
  assert.deepEqual(await lookup(), native);
  assert.equal(await lookup(), undefined);
  await assert.rejects(lookup(), /结账方式不符/);
  await assert.rejects(lookup(), /订单无效/);
});

test("Team persistence whitelists terms, ID and flow without session or login credentials", () => {
  const tab = new Map<string, string>();
  const history = new Map<string, string>();
  const storage = (map: Map<string, string>) => ({ getItem: (key: string) => map.get(key) ?? null,
    setItem: (key: string, value: string) => map.set(key, value), removeItem: (key: string) => map.delete(key) });
  const previousTab = Object.getOwnPropertyDescriptor(globalThis, "sessionStorage");
  const previousHistory = Object.getOwnPropertyDescriptor(globalThis, "localStorage");
  Object.defineProperty(globalThis, "sessionStorage", { configurable: true, value: storage(tab) });
  Object.defineProperty(globalThis, "localStorage", { configurable: true, value: storage(history) });
  try {
    const credentials = { session: "private-session", session_login_id: "private-login", password: "private-password" };
    storeTeamOrderReference({ key: "native-key", flow: "protocol", draft: { ...input, ...credentials }, ...credentials });
    assert.deepEqual(JSON.parse(tab.get("gss.team.order-id")!), { key: "native-key", flow: "protocol", draft: input });
    tab.set("gss.team.order-id", JSON.stringify({ key: "native-key", flow: "protocol", draft: { ...input, ...credentials }, ...credentials }));
    assert.deepEqual(readTeamOrderReference(), { key: "native-key", flow: "protocol", draft: input });
    storeTeamOrderReference({ id: "native", key: "native-key", flow: "protocol", ...credentials });
    recordOrder({ ...order, ...credentials });
    for (const raw of [tab.get("gss.team.order-id")!, history.get("gss.history.v1")!]) {
      for (const value of Object.values(credentials)) assert.ok(!raw.includes(value), value);
    }
    tab.set("gss.team.order-id", "old-order");
    assert.deepEqual(readTeamOrderReference(), { id: "old-order" });
    tab.set("gss.team.order-id", JSON.stringify({ key: "old-key", draft: input }));
    assert.deepEqual(readTeamOrderReference(), { key: "old-key", draft: input });
  } finally {
    storeTeamOrderReference(null);
    if (previousTab) Object.defineProperty(globalThis, "sessionStorage", previousTab); else Reflect.deleteProperty(globalThis, "sessionStorage");
    if (previousHistory) Object.defineProperty(globalThis, "localStorage", previousHistory); else Reflect.deleteProperty(globalThis, "localStorage");
  }
});

test("Team protocol panel renders server status, real quote and email without checkout links", () => {
  const html = render(<ProtocolPayPanel plan="team" orderId="fixture" bindBeforePay country="GB" amount="72.50" currency="gbp"
    sessionEmail="owner@example.invalid" checkoutUrl="https://checkout.example.invalid/fixture"
    initialResult={{ state: "requires_action", stage: "payment", intent_status: "succeeded", next_action: { type: "use_stripe_sdk" } }} />);
  for (const value of ["Team 协议支付", "£72.50", "owner@example.invalid", "requires_action", "payment", "use_stripe_sdk", "查询协议状态"]) assert.ok(html.includes(value), value);
  for (const value of ["Plus 协议支付", "https://checkout.example.invalid/fixture", "开通成功", "confirmation_tokens"]) assert.ok(!html.includes(value), value);
  assert.match(html, /disabled=""[^>]*><span[^>]*>.*协议支付/s);
});

const chrome = [process.env.CHROME_BIN, "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/usr/bin/chromium", "/usr/bin/google-chrome"].find((path) => path && existsSync(path));

const chromeOnly = { skip: chrome ? false : "Set CHROME_BIN to a local Chromium binary" };
test("browser creates native Team orders, confirms changed quotes and queries pending payment without replay", chromeOnly, () => runBrowser(""));
test("browser reloads after a lost response and requires session re-entry on a native 404", chromeOnly, () => runBrowser("#before-id"));
test("browser preserves same-key recovery with blocked and read-only storage", chromeOnly, () => runBrowser("#blocked-storage"));
test("browser validates promotion receipts and isolates each order's promotion", chromeOnly, () => runBrowser("#promotion"));
test("browser retains legacy connector checkout and key lookup", chromeOnly, () => runBrowser("#connector"));
test("browser logs in without persisting credentials and clears keys on account changes", chromeOnly, () => runBrowser("#login"));
test("browser rejects wrong receipts and ignores late callbacks after reset or unmount", chromeOnly, () => runBrowser("#late"));
test("browser explicitly resumes server-approved pending payments on existing nonterminal orders", chromeOnly, () => runBrowser("#resume"));

async function runBrowser(hash: string) {
  const directory = await mkdtemp(join(tmpdir(), "team-hosted-test-"));
  try {
    await build({ absWorkingDir: __dirname, entryPoints: ["tests/team-hosted.browser.tsx"],
      bundle: true, format: "iife", jsx: "automatic", outfile: join(directory, "fixture.js"), define: { "process.env.NODE_ENV": '"development"' } });
    const page = join(directory, "index.html");
    await writeFile(page, '<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src file:; style-src \'unsafe-inline\'; connect-src \'none\'"><title>pending</title><div id="app"></div><script src="fixture.js"></script>');
    const { stdout } = await promisify(execFile)(chrome!, ["--headless", "--disable-gpu", "--no-first-run", "--disable-extensions", "--disable-sync", "--disable-background-networking", "--disable-component-update", `--user-data-dir=${join(directory, "profile")}`, "--virtual-time-budget=10000", "--dump-dom", pathToFileURL(page).href + hash], { timeout: 45000, maxBuffer: 2_000_000 });
    assert.equal(stdout.match(/<title>(.*?)<\/title>/s)?.[1], "team-hosted-pass");
  } finally {
    await rm(directory, { force: true, recursive: true });
  }
}
