import { MantineProvider } from "@mantine/core";
import { act, StrictMode } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { BindAndPayProtocolResult, Order } from "../src/api/client";
import { ProtocolPayPanel } from "../src/components/ProtocolPayPanel";
import { OrderNew } from "../src/pages/OrderNew";

// A file:// fixture with no live transport: API and telemetry responses stay local.
type Call = { route: string; body?: BodyInit | null };
const routes = new Map<string, (call: Call) => Response | Promise<Response>>();
const calls: Call[] = [];
window.fetch = async (url, init) => {
  const call = { route: `${init?.method ?? "GET"} ${url}`, body: init?.body };
  calls.push(call);
  const handler = routes.get(call.route);
  if (handler) return handler(call);
  if (/^POST \/api\/orders\/[^/]+\/checkout-telemetry$/.test(call.route)) return new Response(null, { status: 204 });
  throw new Error(`Unexpected route: ${call.route}`);
};
Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
const container = document.getElementById("app")!;
const records: Order[] = [];
let root: Root | undefined;

function check(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(`${message} | ${container.innerText} | ${calls.slice(-4).map((call) => call.route).join(", ")}`);
}
function text(value: string) { return container.textContent!.includes(value); }
async function waitFor(condition: () => boolean, message: string) {
  for (let i = 0; i < 100 && !condition(); i++) await act(async () => { await new Promise((resolve) => setTimeout(resolve, 10)); });
  check(condition(), message);
}
function queryReady() {
  const target = [...container.querySelectorAll("button")].find((item) => item.textContent === "查询协议状态");
  return !target || !target.disabled;
}
function button(label: string) {
  const found = [...container.querySelectorAll("button")].find((item) => item.textContent === label);
  check(found, `Missing button ${label}`);
  return found;
}
function paymentButton() {
  const found = [...container.querySelectorAll("button")].find((item) => item.textContent?.startsWith("协议支付 "));
  check(found, "Missing protocol payment button");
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
async function mount(view = <OrderNew onRecord={(order) => { records.push(order); }} />) {
  await act(async () => root?.unmount());
  root = createRoot(container);
  await act(async () => root!.render(<StrictMode><MantineProvider>{view}</MantineProvider></StrictMode>));
}
function order(id: string, status = "awaiting_payment", extra: Partial<Order> = {}): Order {
  return { id, plan: "plus", status, billing_country: "US", checkout_flow: "protocol", checkout_kind: "custom",
    amount: "20.00", currency: "usd", session_email: "fixture@example.invalid", ...extra };
}
function protocol(current: Order, state: string, stage: BindAndPayProtocolResult["stage"] = "payment", extra: Partial<BindAndPayProtocolResult> = {}) {
  return Response.json({ state, stage, order: current, ...extra });
}
const payPosts = (id: string) => calls.filter(({ route }) => route === `POST /api/orders/${id}/bind-and-pay-protocol`);
const body = (call: Call) => JSON.parse(String(call.body));
async function create(id: string) {
  routes.set("POST /api/orders", () => Response.json(order(id)));
  await mount();
  await act(async () => field("地区").click());
  const region = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find((item) => item.textContent?.includes("(US)"));
  check(region, "Missing US country option");
  await act(async () => region.click());
  await act(async () => fill(field("ChatGPT session"), '{"accessToken":"fixture-session"}'));
  await act(async () => container.querySelector("form")!.requestSubmit());
  await waitFor(() => text("Plus 协议支付"), "Create enters the real Plus payment page");
  for (const [label, value] of [["卡号", "4242424242424242"], ["到期月份", "12"], ["到期年份", "2040"], ["CVC", "123"],
    ["持卡人姓名", "Fixture Buyer"], ["街道地址", "1 Fixture Street"], ["城市", "Portland"], ["州 / 省", "OR"], ["邮编", "97211"]]) {
    await act(async () => fill(field(label), value));
  }
}
async function query(id: string, response: Response) {
  await waitFor(queryReady, "The previous request must settle before querying");
  routes.set(`GET /api/orders/${id}/bind-and-pay-protocol`, () => response);
  await act(async () => button("查询协议状态").click());
  await waitFor(queryReady, "The status response must settle before checking the rendered receipt");
}

async function resumeOriginalPayment() {
  const id = "plus-resume";
  await create(id);
  let complete!: (response: Response) => void;
  routes.set(`POST /api/orders/${id}/bind-and-pay-protocol`, () => new Promise<Response>((resolve) => { complete = resolve; }));
  await act(async () => { paymentButton().click(); paymentButton().click(); });
  check(payPosts(id).length === 1 && button("重新开始").disabled, "Double click submits once and locks reset");
  await act(async () => complete(protocol(order(id, "unknown"), "unknown", "payment", { message: "original request interrupted" })));
  check(paymentButton().disabled, "Unknown transport outcome stays read-only");

  await query(id, protocol(order(id, "paying"), "pending", "payment", { resume_allowed: true, intent_status: "requires_confirmation" }));
  check(!paymentButton().disabled && payPosts(id).length === 1, "Server-approved pending/payment resumes on a paying order without automatic POST");
  check(field("卡号").disabled, "Continuation retains the first card and billing");
  await act(async () => { paymentButton().click(); paymentButton().click(); });
  check(payPosts(id).length === 2, "Explicit continuation remains protected against duplicate clicks");
  const first = body(payPosts(id)[0]);
  const resumed = body(payPosts(id)[1]);
  check(JSON.stringify(first.card) === JSON.stringify(resumed.card) && JSON.stringify(first.billing) === JSON.stringify(resumed.billing), "Continuation sends original payment details");
  check(first.expected_amount === resumed.expected_amount && first.expected_currency === resumed.expected_currency && first.attempt_id === resumed.attempt_id,
    "Continuation preserves the confirmed quote and attempt identity");
  await act(async () => complete(protocol(order(id, "paying"), "pending", "payment", { intent_status: "succeeded", message: "original pending payment" })));
  check(paymentButton().disabled && !text("开通成功"), "Pending activation stays read-only after the resumed confirmation");

  const badReceipts: unknown[] = [
    { state: "paid", stage: "payment", order: order("foreign", "delivered") },
    { state: "paid", stage: "payment", order: order(id, "delivered", { plan: "team" }) },
    { state: "paid", stage: "payment", order: order(id, "delivered", { checkout_flow: "connector" }) },
    { state: "paid", stage: "payment" },
    { state: "paid", stage: "payment", order: { ...order(id), status: null } },
    { state: "paid", stage: "foreign-stage", order: order(id, "delivered") },
    { state: 1, stage: "payment", order: order(id, "delivered") },
  ];
  for (const invalid of badReceipts) {
    await query(id, Response.json({ ...(invalid as object), message: "foreign receipt text" }));
    check(text("original pending payment") && !text("foreign receipt text") && !text("开通成功") && records.length === 0,
      "Invalid receipts stay hidden and preserve the last matching protocol state");
    check(paymentButton().disabled && !button("查询协议状态").disabled && payPosts(id).length === 2,
      "Invalid receipts permit read-only recovery without replay");
  }
  for (const [state, status] of [["unknown", "unknown"], ["processing", "paying"], ["challenge_required", "requires_action"],
    ["card_declined", "failed"], ["request_rejected", "failed"], ["integration_error", "failed"], ["pending", "failed"], ["pending", "refunded"]]) {
    await query(id, protocol(order(id, status), state, "payment", { resume_allowed: true, code: "card_declined", decline_code: "card_velocity_exceeded" }));
    check(paymentButton().disabled && payPosts(id).length === 2, `${state}/${status} remains blocked despite a continuation flag`);
  }
  check(text("card_declined") && text("card_velocity_exceeded"), "Captured issuer codes remain visible");
  await query(id, protocol(order(id, "unknown"), "pending", "setup", { resume_allowed: true }));
  check(!paymentButton().disabled && payPosts(id).length === 2, "An explicitly resumable prepared token remains usable without a new payment POST");
  await query(id, protocol(order(id, "delivered", { subscription: { active: true } }), "paid"));
  check(text("开通成功") && records.length === 1 && records[0].id === id, "Only a matching paid receipt completes the Plus order");
}

async function confirmChangedQuotes() {
  const id = "plus-quote";
  await create(id);
  routes.set(`POST /api/orders/${id}/bind-and-pay-protocol`, () => protocol(order(id, "awaiting_payment", { amount: "21.00" }), "pending", "checkout"));
  await act(async () => paymentButton().click());
  await waitFor(() => text("$21.00") && queryReady(), "Wait for the increased quote receipt");
  check(text("$21.00") && paymentButton().disabled && payPosts(id).length === 1, "A higher tax quote waits for explicit confirmation");
  await act(async () => container.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
  check(!paymentButton().disabled, "Checking the new quote enables the explicit submission");
  routes.set(`POST /api/orders/${id}/bind-and-pay-protocol`, () => protocol(order(id, "awaiting_payment", { amount: "19.00" }), "pending", "checkout"));
  await act(async () => paymentButton().click());
  await waitFor(() => text("$19.00") && queryReady(), "Wait for the reduced quote receipt");
  check(body(payPosts(id)[1]).expected_amount === "21.00", "Continuation sends the displayed confirmed quote");
  check(text("$19.00") && paymentButton().disabled && !container.querySelector<HTMLInputElement>('input[type="checkbox"]')!.checked,
    "A lower quote also resets consent and blocks automatic continuation");
  await act(async () => container.querySelector<HTMLInputElement>('input[type="checkbox"]')!.click());
  routes.set(`POST /api/orders/${id}/bind-and-pay-protocol`, () => protocol(order(id, "unknown", { amount: "19.00" }), "unknown", "setup"));
  await act(async () => paymentButton().click());
  await waitFor(() => text("状态：unknown") && queryReady(), "Wait for the final quote submission receipt");
  check(payPosts(id).length === 3 && body(payPosts(id)[2]).expected_amount === "19.00" && paymentButton().disabled,
    "Only explicit consent submits the lower quote, and an unknown response still blocks replay");
}

async function preserveTeamReceiptGuard() {
  const id = "team-receipt";
  const received: unknown[] = [];
  await mount(<ProtocolPayPanel plan="team" orderId={id} bindBeforePay country="US" amount="20.00" currency="usd"
    onDone={(out) => { received.push(out); }} />);
  await query(id, protocol(order(id, "delivered"), "paid", "payment", { message: "wrong Plus receipt" }));
  check(text("当前 Team 订单不符") && !text("wrong Plus receipt") && received.length === 0 && paymentButton().disabled,
    "The shared validator preserves Team plan isolation before display");
  await query(id, protocol(order(id, "paying", { plan: "team", checkout_flow: "connector" }), "pending", "payment", { resume_allowed: true }));
  check(received.length === 0 && paymentButton().disabled, "Team connector receipts remain isolated from protocol continuations");
  await query(id, protocol(order(id, "paying", { plan: "team" }), "pending", "payment", { resume_allowed: true }));
  check(received.length === 1 && !paymentButton().disabled, "A matching Team protocol receipt still reaches its parent");
}

void (async () => {
  await resumeOriginalPayment();
  await confirmChangedQuotes();
  await preserveTeamReceiptGuard();
  check(!calls.some(({ route }) => route.includes("/verify") || route.endsWith("/pay-protocol")), "Protocol recovery uses only the bound status and payment routes");
  await act(async () => root?.unmount());
  document.title = "protocol-bind-pass";
})().catch((error) => {
  document.title = `protocol-bind-fail: ${error instanceof Error ? error.message : String(error)}`;
});
