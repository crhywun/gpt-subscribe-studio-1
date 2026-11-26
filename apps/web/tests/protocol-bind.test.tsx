import "./checkout-telemetry.test";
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

import {
  bindAndPayProtocol,
  getBindAndPayProtocol,
  type BindAndPayProtocolInput,
  type BindAndPayProtocolResult,
  type Order,
} from "../src/api/client";
import { PROTOCOL_STAGE_LABELS, protocolBillingError, protocolCardError, protocolIsPaid, protocolPostReady, protocolStateLabel } from "../src/card-payment/protocolBind";
import { ProtocolPayPanel } from "../src/components/ProtocolPayPanel";
import { ResultPanel } from "../src/components/ResultPanel";
import { OrderNew } from "../src/pages/OrderNew";

const order: Order = {
  id: "fixture", plan: "plus", billing_country: "DE", status: "awaiting_payment",
  amount: "20", currency: "usd", checkout_url: "https://checkout.example.invalid/fixture",
};
const input: BindAndPayProtocolInput = {
  card: { number: "4242424242424242", cvc: "123", exp_month: "12", exp_year: "2030" }, // release-check: ignore
  billing: { name: "Fixture Holder", email: "fixture@example.invalid", line1: "1 Fixture Street", city: "Berlin", state: "BE", postal_code: "10115", country: "DE" },
  expected_amount: "20", expected_currency: "usd",
};

function renderPanel() {
  return renderToStaticMarkup(<MantineProvider><form><ProtocolPayPanel orderId={order.id}
    bindBeforePay country="DE" sessionEmail="fixture@example.invalid" amount="20" currency="usd"
    checkoutUrl={order.checkout_url} /></form></MantineProvider>);
}

test("Plus bindBeforePay renders server card inputs and never renders Stripe or saved-card components", () => {
  const html = renderPanel();
  assert.ok(html.includes('data-testid="plus-protocol-pay-panel"'));
  assert.ok(html.includes('data-testid="protocol-card-number"'));
  assert.ok(html.includes("协议支付"));
  assert.ok(html.includes("查询协议状态"));
  assert.ok(html.includes("沿用当前订单 checkout"));
  assert.ok(html.includes("confirmation_tokens"));
  assert.ok(html.includes("ChatGPT confirm"));
  assert.ok(html.includes("PaymentIntent confirm"));
  assert.ok(html.includes("GET checkout"));
  assert.ok(html.includes("付款确认后仍需等待订阅生效"));
  for (const marker of ["协议绑卡并支付", "绑卡验证", "先绑卡", "重新提链", "再次提链", "完成绑卡", "保存卡片成功"]) {
    assert.ok(!html.includes(marker), marker);
  }
  assert.ok(html.includes("随机生成地址"));
  assert.ok(html.includes('data-testid="random-billing-address"'));
  for (const marker of ["plus-saved-card-panel", "stripe-setup-element", "stripe-payment-element", "Stripe 输入框", "指定代理", "指纹注册", "solver"]) {
    assert.ok(!html.includes(marker), marker);
  }
  assert.ok(!html.includes(String(order.checkout_url)));
  assert.ok(!html.includes("<iframe"));
  assert.equal((html.match(/<form\b/g) || []).length, 1);
  assert.equal((html.match(/<button\b/g) || []).length, (html.match(/<button\b[^>]*type="button"/g) || []).length);
  assert.ok(!html.includes('type="submit"'));
});

test("Plus starts with empty card and real-address fields while prefiling only account email and country", () => {
  const html = renderPanel();
  assert.ok(html.includes('value="fixture@example.invalid"'));
  assert.ok(html.includes('value="DE"'));
  assert.ok((html.match(/value=""/g) || []).length >= 9);
  assert.ok(!html.includes("Fixture Holder"));
  assert.ok(!html.includes("1 Fixture Street"));
  assert.ok(!html.includes("4242424242424242")); // release-check: ignore
});

test("order configuration exposes protocol payment only", () => {
  const html = renderToStaticMarkup(<MantineProvider><OrderNew onRecord={() => {}} /></MantineProvider>);
  assert.ok(!html.includes("支付方式"));
  assert.ok(!html.includes("Stripe 输入框"));
  assert.ok(html.includes("协议模式：沿用当前 Session 与订单 checkout"));
  assert.ok(html.includes("核对已确认报价"));
  assert.ok(html.includes("SetupIntent confirm"));
  for (const marker of ["随机生成一套设备", "m.stripe.com/6", "r.stripe.com/b"]) assert.ok(!html.includes(marker), marker);
  assert.ok(html.includes("confirmation_tokens"));
  assert.ok(html.includes("ChatGPT confirm"));
  assert.ok(html.includes("PaymentIntent confirm"));
  assert.ok(html.includes("GET checkout"));
  for (const marker of ["协议绑卡并支付", "先绑卡", "重新提链", "再次提链", "服务端绑卡"]) {
    assert.ok(!html.includes(marker), marker);
  }
  assert.ok(!html.includes("plus-saved-card-panel"));
});

test("Plus result pages retain actual action state without offering a browser checkout link", () => {
  const html = renderToStaticMarkup(<MantineProvider><ResultPanel protocolOnly order={{ ...order, status: "requires_action",
    next_action: { url: "https://verify.example.invalid/fixture", type: "use_stripe_sdk" } }} onReset={() => {}} /></MantineProvider>);
  assert.ok(!html.includes("https://verify.example.invalid/fixture"));
  assert.ok(!html.includes("打开支付验证页面"));
  assert.ok(!html.includes("开通成功"));
});

test("bind-and-pay POST sends the original card, real billing and explicitly confirmed quote only", async () => {
  const originalFetch = globalThis.fetch;
  const calls: { url: string; init?: RequestInit }[] = [];
  const expected: BindAndPayProtocolResult = { state: "challenge_required", stage: "setup", order: { ...order, status: "requires_action" }, next_action: { type: "use_stripe_sdk" } };
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init });
    return new Response(JSON.stringify(expected), { status: 200 });
  };
  try {
    const out = await bindAndPayProtocol(order.id, input);
    assert.deepEqual(out, expected);
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, "/api/orders/fixture/bind-and-pay-protocol");
    assert.equal(calls[0].init?.method, "POST");
    assert.deepEqual(JSON.parse(String(calls[0].init?.body)), input);
    assert.deepEqual(Object.keys(JSON.parse(String(calls[0].init?.body))).sort(), ["billing", "card", "expected_amount", "expected_currency"]);
    assert.equal(out.order?.status, "requires_action");
  } finally { globalThis.fetch = originalFetch; }
});

test("protocol status uses a single GET without replaying card or payment submission", async () => {
  const originalFetch = globalThis.fetch;
  const calls: { url: string; init?: RequestInit }[] = [];
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init });
    return new Response(JSON.stringify({ state: "pending", stage: "checkout", order: { ...order, amount: "21" } }), { status: 200 });
  };
  try {
    const out = await getBindAndPayProtocol(order.id);
    assert.equal(out.order?.amount, "21");
    assert.equal(calls.length, 1);
    assert.equal(calls[0].url, "/api/orders/fixture/bind-and-pay-protocol");
    assert.equal(calls[0].init?.method, undefined);
    assert.equal(calls[0].init?.body, undefined);
  } finally { globalThis.fetch = originalFetch; }
});

test("unknown POST transport results do not cause an automatic retry or an automatic GET", async () => {
  const originalFetch = globalThis.fetch;
  const calls: string[] = [];
  globalThis.fetch = async (url) => { calls.push(String(url)); throw new Error("fixture connection lost"); };
  try {
    await assert.rejects(bindAndPayProtocol(order.id, input), /fixture connection lost/);
    assert.deepEqual(calls, ["/api/orders/fixture/bind-and-pay-protocol"]);
  } finally { globalThis.fetch = originalFetch; }
});

test("GET errors stay read-only and expose the server response", async () => {
  const originalFetch = globalThis.fetch;
  let calls = 0;
  globalThis.fetch = async (_url, init) => {
    calls += 1;
    assert.equal(init?.method, undefined);
    assert.equal(init?.body, undefined);
    return new Response(JSON.stringify({ detail: "fixture status temporarily unavailable" }), { status: 503 });
  };
  try {
    await assert.rejects(getBindAndPayProtocol(order.id), /fixture status temporarily unavailable/);
    assert.equal(calls, 1);
  } finally { globalThis.fetch = originalFetch; }
});

test("only an untouched order or an explicit checkout continuation is ready for a POST", () => {
  assert.equal(protocolPostReady(null), true);
  assert.equal(protocolPostReady({ state: "not_started", stage: "setup" }), true);
  assert.equal(protocolPostReady({ state: "pending", stage: "checkout" }), true);
  for (const state of ["unknown", "challenge_required", "requires_action", "processing", "saved", "succeeded", "paid", "card_declined", "integration_error", "request_rejected"]) {
    for (const stage of ["setup", "sync", "checkout", "payment"] as const) assert.equal(protocolPostReady({ state, stage }), false, `${state}/${stage}`);
  }
  assert.equal(protocolPostReady({ state: "pending", stage: "setup" }), false);
  assert.equal(protocolPostReady({ state: "pending", stage: "sync" }), false);
  assert.equal(protocolPostReady({ state: "pending", stage: "payment" }), false);
});

test("only a server-verified unsent recovery step enables another payment POST", () => {
  for (const stage of ["setup", "payment"] as const) {
    const pending: BindAndPayProtocolResult = { state: "pending", stage };
    assert.equal(protocolPostReady(pending), false);
    assert.equal(protocolPostReady({ ...pending, resume_allowed: true }), true);
    for (const state of ["unknown", "challenge_required", "processing", "paid", "card_declined"]) {
      assert.equal(protocolPostReady({ ...pending, state, resume_allowed: true }), false);
    }
  }
});

test("protocol setup keeps its API stage while displaying payment preparation", () => {
  assert.equal(PROTOCOL_STAGE_LABELS.setup, "支付方式准备");
  assert.equal(PROTOCOL_STAGE_LABELS.sync, "付款状态同步");
  assert.equal(PROTOCOL_STAGE_LABELS.checkout, "结账与金额确认");
  assert.equal(PROTOCOL_STAGE_LABELS.payment, "支付确认");
});

test("payment confirmation pending subscription activation is not paid or ready for replay", () => {
  const pending: BindAndPayProtocolResult = {
    state: "pending", stage: "payment", message: "付款已确认，等待订阅生效",
    intent_status: "succeeded",
    order: { ...order, status: "verifying", subscription: { active: false } },
  };
  assert.equal(protocolIsPaid(pending), false);
  assert.equal(protocolPostReady(pending), false);
  assert.equal(protocolStateLabel(pending.state), "pending");
  for (const state of ["unknown", "processing", "saved", "succeeded", "challenge_required"]) {
    assert.equal(protocolIsPaid({ ...pending, state }), false, state);
  }
  assert.equal(protocolIsPaid({ ...pending, state: "paid" }), true);
  const html = renderToStaticMarkup(<MantineProvider><ResultPanel protocolOnly
    order={pending.order!} onReset={() => {}} /></MantineProvider>);
  assert.ok(!html.includes("开通成功"));
  assert.ok(!html.includes("订阅已生效"));
});

test("payment pending status preserves the protocol shape and performs one read-only GET", async () => {
  const originalFetch = globalThis.fetch;
  const calls: { url: string; init?: RequestInit }[] = [];
  const expected: BindAndPayProtocolResult = {
    state: "pending", stage: "payment", message: "付款已确认，等待订阅生效",
    order: { ...order, status: "verifying", subscription: { active: false } }, next_action: null,
  };
  globalThis.fetch = async (url, init) => {
    calls.push({ url: String(url), init });
    return new Response(JSON.stringify(expected), { status: 200 });
  };
  try {
    const out = await getBindAndPayProtocol(order.id);
    assert.deepEqual(out, expected);
    assert.equal(protocolIsPaid(out), false);
    assert.equal(protocolPostReady(out), false);
    assert.deepEqual(calls, [{ url: "/api/orders/fixture/bind-and-pay-protocol", init: undefined }]);
  } finally { globalThis.fetch = originalFetch; }
});

test("US and CA real billing require both state and postal code", () => {
  for (const country of ["US", "CA"]) {
    assert.ok(protocolBillingError({ ...input.billing, country, state: "", postal_code: "" }));
    assert.ok(protocolBillingError({ ...input.billing, country, state: "CA", postal_code: "" }));
    assert.ok(protocolBillingError({ ...input.billing, country, state: "", postal_code: "90210" }));
    assert.equal(protocolBillingError({ ...input.billing, country, state: "CA", postal_code: "90210" }), null);
  }
  assert.equal(protocolBillingError(input.billing), null);
});

test("card validation rejects invalid months and partial years before an API call", () => {
  assert.equal(protocolCardError(input.card), null);
  assert.ok(protocolCardError({ ...input.card, exp_month: "00" }));
  assert.ok(protocolCardError({ ...input.card, exp_month: "13" }));
  assert.ok(protocolCardError({ ...input.card, exp_year: "203" }));
});


test("Team payment panel renders the server card form with no Stripe element or mode switch", () => {
  const html = renderToStaticMarkup(<MantineProvider><form><ProtocolPayPanel orderId={order.id}
    country="DE" sessionEmail="fixture@example.invalid" amount="20" currency="usd"
    checkoutUrl={order.checkout_url} /></form></MantineProvider>);
  assert.ok(html.includes("协议提交"));
  assert.ok(!html.includes("输入框模式"));
  assert.ok(!html.includes("Stripe 输入框"));
  assert.ok(!html.includes("支付方式"));
  assert.ok(!html.includes("<iframe"));
  assert.ok(!html.includes('data-testid="plus-protocol-pay-panel"'));
  assert.ok(html.includes("卡号"));
  assert.ok(html.includes("CVC"));
  assert.ok(html.includes("随机生成地址"));
  assert.ok(html.includes("账单国家独立于订单地区"));
  assert.ok(html.includes("确认支付"));
});

test("Stripe input result retains the normal verification link", () => {
  const html = renderToStaticMarkup(<MantineProvider><ResultPanel order={{ ...order, status: "requires_action",
    next_action: { url: "https://verify.example.invalid/fixture", type: "use_stripe_sdk" } }} onReset={() => {}} /></MantineProvider>);
  assert.ok(html.includes("https://verify.example.invalid/fixture"));
  assert.ok(html.includes("打开支付验证页面"));
  assert.ok(!html.includes("开通成功"));
});


test("explicit integration rejection stays distinct from unknown and blocks payment replay", () => {
  assert.equal(protocolStateLabel("integration_error"), "商户集成接口未启用");
  assert.equal(protocolStateLabel("request_rejected"), "Stripe 已明确拒绝当前请求");
  assert.equal(protocolStateLabel("unknown"), "unknown");
  assert.equal(protocolPostReady({ state: "integration_error", stage: "setup" }), false);
  assert.equal(protocolPostReady({ state: "request_rejected", stage: "setup" }), false);
});

const chrome = [process.env.CHROME_BIN, "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/usr/bin/chromium", "/usr/bin/google-chrome"].find((path) => path && existsSync(path));
test("browser resumes the original Plus payment, reconfirms quotes and rejects mismatched receipts before display", {
  skip: chrome ? false : "Set CHROME_BIN to a local Chromium binary",
}, async () => {
  const directory = await mkdtemp(join(tmpdir(), "protocol-bind-test-"));
  try {
    await build({ absWorkingDir: __dirname, entryPoints: ["tests/protocol-bind.browser.tsx"],
      bundle: true, format: "iife", jsx: "automatic", outfile: join(directory, "fixture.js"), define: { "process.env.NODE_ENV": '"development"' } });
    const page = join(directory, "index.html");
    await writeFile(page, '<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src file:; style-src \'unsafe-inline\'; connect-src \'none\'"><title>pending</title><div id="app"></div><script src="fixture.js"></script>');
    const { stdout } = await promisify(execFile)(chrome!, ["--headless", "--disable-gpu", "--no-first-run", "--disable-extensions", "--disable-sync", "--disable-background-networking", "--disable-component-update", `--user-data-dir=${join(directory, "profile")}`, "--virtual-time-budget=10000", "--dump-dom", pathToFileURL(page).href], { timeout: 45000, maxBuffer: 2_000_000 });
    assert.equal(stdout.match(/<title>(.*?)<\/title>/s)?.[1], "protocol-bind-pass");
  } finally {
    await rm(directory, { force: true, recursive: true });
  }
});
