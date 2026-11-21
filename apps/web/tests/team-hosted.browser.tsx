import { MantineProvider } from "@mantine/core";
import { act, StrictMode } from "react";
import { createRoot, type Root } from "react-dom/client";
import type { Order } from "../src/api/client";
import { OrderNew } from "../src/pages/OrderNew";

// This fixture runs in an isolated browser tab. Its only responses come from this map.
type Call = { route: string; key: string | null; body?: BodyInit | null };
const routes = new Map<string, (call: Call) => Response | Promise<Response>>();
const calls: Call[] = [];
window.fetch = async (url, init) => {
  const route = `${init?.method ?? "GET"} ${url}`;
  const call = { route, key: new Headers(init?.headers).get("Idempotency-Key"), body: init?.body };
  calls.push(call);
  const handler = routes.get(route);
  if (!handler) throw new Error(`Unexpected route: ${route}`);
  return handler(call);
};
Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
const container = document.getElementById("app")!;
const records: Order[] = [];
const onRecord = (order: Order) => { records.push(order); };
let root: Root | undefined;

function check(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(`${message} | ${container.innerText} | ${calls.slice(-3).map((call) => call.route).join(", ")}`);
}
function text(value: string) { return container.textContent!.includes(value); }
async function waitForText(value: string) {
  for (let i = 0; i < 100 && !text(value); i++) {
    await act(async () => { await new Promise((done) => setTimeout(done, 10)); });
  }
  check(text(value), `Timed out waiting for ${value}`);
}
function button(label: string) {
  const found = [...container.querySelectorAll("button")].find((item) => item.textContent === label);
  check(found, `Missing button ${label}`);
  return found;
}
function input(name: string, value: string) {
  const el = container.querySelector<HTMLInputElement>(`input[name="${name}"]`)!;
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(el, value);
  el.dispatchEvent(new Event("input", { bubbles: true }));
}
async function mount() {
  await act(async () => root?.unmount());
  root = createRoot(container);
  await act(async () => root!.render(<StrictMode><MantineProvider><OrderNew onRecord={onRecord} /></MantineProvider></StrictMode>));
}
async function selectPlan(plan: string) {
  await act(async () => container.querySelector<HTMLInputElement>(`input[type=radio][value="${plan}"]`)!.click());
}
async function terms(name: string) {
  await waitForText("创建官方结账");
  await act(async () => container.querySelector<HTMLInputElement>('input[placeholder="请选择"]')!.click());
  const region = [...document.querySelectorAll<HTMLElement>('[role="option"]')].find((item) => item.textContent?.includes("(GB)"));
  check(region, "Missing billing country option");
  await act(async () => region.click());
  await act(async () => input("workspace_name", name));
}
const submit = () => container.querySelector("form")!.requestSubmit();
const posts = () => calls.filter(({ route }) => route === "POST /api/orders");
const fixture = (id: string, status: string) => Response.json({ id, plan: "team", status, checkout_kind: "hosted",
  billing_country: "GB", workspace_name: "Alpha", seat_quantity: 5, price_interval: "month",
  checkout_url: "https://checkout.example.invalid/fixture" });
const unavailable = () => Response.json({ detail: "connection interrupted" }, { status: 503 });

async function run() {
  const cap = "GET /api/team-billing";
  const oldVerify = "POST /api/orders/one/verify";
  const oldRead = "GET /api/orders/one";
  routes.set(cap, () => Response.json({ available: false }));
  await mount();
  check(calls.length === 0 && text("ChatGPT session"), "Plus must begin without a Team request");
  await selectPlan("team");
  await waitForText("当前环境尚未配置");
  check(text("当前环境尚未配置") && !text("创建官方结账"), "Missing connector must hide checkout");
  check(!text("ChatGPT session") && !text("优惠资格"), "Team must omit Plus account fields");
  routes.set(cap, unavailable);
  await act(async () => button("重新检查连接").click());
  await waitForText("未能读取");
  check(text("未能读取") && !text("当前环境尚未配置") && !text("创建官方结账"), "Capability failure must be distinguishable and retryable");
  routes.set(cap, () => Response.json({ available: true }));
  await act(async () => button("重新检查连接").click());
  await terms("  Beta  ");
  await act(async () => input("seat_quantity", "2e1"));
  await act(async () => submit());
  check(posts().length === 0 && text("席位数须为"), "Invalid form must stop before creation");
  await act(async () => input("seat_quantity", "5"));

  let finishCreate!: (reply: Response) => void;
  routes.set("POST /api/orders", () => new Promise<Response>((resolve) => { finishCreate = resolve; }));
  await act(async () => { submit(); submit(); });
  check(posts().length === 1, "Double submit must make one in-flight request");
  await act(async () => finishCreate(unavailable()));
  await waitForText("connection interrupted");
  routes.set("POST /api/orders", unavailable);
  await act(async () => submit());
  await waitForText("connection interrupted");
  check(posts().length === 2 && posts()[0].key && posts()[0].key === posts()[1].key, "Unchanged retry must reuse its key");
  await act(async () => input("workspace_name", "  Alpha  "));
  routes.set("POST /api/orders", () => fixture("one", "awaiting_payment"));
  await act(async () => submit());
  const first = posts()[2];
  check(first.key && first.key !== posts()[0].key, "Edited terms must start a new attempt");
  check(JSON.parse(String(first.body)).workspace_name === "Alpha", "Request must use trimmed workspace name");
  check(container.querySelector('a[href="https://checkout.example.invalid/fixture"][target="_blank"]'), "Awaiting payment needs a hosted link");
  const storageKey = "gss.team.order-id";
  check(sessionStorage.getItem(storageKey) === JSON.stringify({ id: "one", key: first.key }), "Tab must store only the ID and creation key");

  // Recreate the entire order screen, retaining only browser storage as on a refresh.
  routes.set(oldRead, unavailable);
  await mount();
  await waitForText("重新读取订单");
  check(text("重新读取订单") && !text("创建官方结账") && !text("ChatGPT session"), "A failed restore must stay in Team and offer lookup only");
  check(sessionStorage.getItem(storageKey)?.includes(first.key), "Transient lookup failure must preserve the reference");
  check(calls.filter((item) => item.route === oldRead).every((item) => item.key === first.key && !item.body), "Restores must GET with the original key");
  routes.set(oldRead, () => fixture("one", "paying"));
  await act(async () => button("重新读取订单").click());
  check(text("支付中") && !container.querySelector("a"), "A processing order offers only a status check");
  routes.set(oldVerify, () => fixture("one", "verifying"));
  await act(async () => button("查询订单状态").click());
  check(text("正在确认订阅") && !text("已开通") && !container.querySelector("a"), "Verification must await delivery");
  check(calls.at(-1)?.route === oldVerify && calls.at(-1)?.key === first.key && !calls.at(-1)?.body, "Verification must send the original key without a paid assertion");

  let finishVerify!: (reply: Response) => void;
  routes.set(oldVerify, () => new Promise<Response>((resolve) => { finishVerify = resolve; }));
  await act(async () => { const verify = button("查询订单状态"); verify.click(); verify.click(); });
  check(calls.filter((item) => item.route === oldVerify).length === 2, "Double verify must share the in-flight lock");
  await act(async () => button("重新开始").click());
  check(!sessionStorage.getItem(storageKey), "Reset must forget the reference");
  await terms("Alpha");
  routes.set("POST /api/orders", () => fixture("two", "awaiting_payment"));
  await act(async () => submit());
  const second = posts()[3];
  check(second.key && second.key !== first.key, "An intentional new order must get a new key for identical terms");
  await act(async () => finishVerify(fixture("one", "delivered")));
  check(!text("已开通") && records.length === 0 && JSON.parse(sessionStorage.getItem(storageKey)!).id === "two", "Late verification after reset must not overwrite the new order");
  routes.set("POST /api/orders/two/verify", () => fixture("two", "delivered"));
  await act(async () => button("查询订单状态").click());
  check(text("已开通") && records[0]?.id === "two" && !text("查询订单状态") && !container.querySelector("a"), "Server delivery must record the order and remove payment actions");

  sessionStorage.setItem(storageKey, "legacy");
  routes.set("GET /api/orders/legacy", () => fixture("legacy", "verifying"));
  await mount();
  await waitForText("正在确认订阅");
  check(text("正在确认订阅") && calls.filter((item) => item.route === "GET /api/orders/legacy").every((item) => !item.key), "Older ID-only tabs must still restore");
  check(calls.every(({ route }) => routes.has(route)), "Unexpected API request");
}

async function recoverBeforeId() {
  const create = "POST /api/orders";
  const lookup = "GET /api/team-billing/order";
  const storageKey = "gss.team.order-id";
  const draft = { plan: "team", workspace_name: "Studio", seat_quantity: 5, price_interval: "year", billing_country: "GB" };
  const retryDraft = { ...draft, seat_quantity: 7 };
  const response = (id: string) => Response.json({ ...draft, id, status: "paying", seat_quantity: 1, price_interval: "month" });
  const pending = (key: string, input = draft) => JSON.stringify({ key, draft: input });
  const readTab = () => sessionStorage.getItem(storageKey);
  const merchant = "fixture.merchant-creation-key"; // The mock merchant survives an actual browser reload.
  const committedKey = localStorage.getItem(merchant);
  routes.set("GET /api/team-billing", () => Response.json({ available: true }));

  if (!committedKey) {
    routes.set(create, ({ key, body }) => {
      check(key && readTab() === pending(key), "Only the normalized draft and key must be durable before fetch starts");
      check(body === JSON.stringify(draft), "Create must send those exact terms");
      localStorage.setItem(merchant, key);
      return new Promise<Response>(() => {}); // The merchant committed, but its response never arrived.
    });
    await mount();
    await selectPlan("team");
    await terms("  Studio  ");
    await act(async () => {
      const interval = container.querySelector<HTMLSelectElement>('select[name="price_interval"]')!;
      interval.value = "year";
      interval.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => submit());
    check(posts().length === 1 && localStorage.getItem(merchant), "The merchant must receive exactly one create before reload");
    location.reload();
    return new Promise<void>(() => {});
  }

  routes.set(lookup, ({ key, body }) => {
    check(key === committedKey && body == null, "Recovery must use the merchant's original key and an empty body");
    return response("committed-upstream");
  });
  await mount();
  await waitForText("支付中");
  check(posts().length === 0 && readTab() === JSON.stringify({ id: "committed-upstream", key: committedKey }),
    "Reload must recover the committed order by GET and discard the now-unneeded draft");
  check(text("席位数1") && text("计费周期月付"), "The summary must adopt the merchant's effective one-seat, monthly order");

  const retryKey = "unseen-creation-key";
  sessionStorage.setItem(storageKey, pending(retryKey, retryDraft));
  routes.set(lookup, () => new Response(null, { status: 404 }));
  await mount();
  await waitForText("重试创建订单");
  check(posts().length === 0 && readTab() === pending(retryKey, retryDraft), "404 must retain the attempt until an explicit submission");
  check(container.querySelector<HTMLInputElement>('input[name="workspace_name"]')?.value === "Studio"
    && container.querySelector<HTMLInputElement>('input[name="seat_quantity"]')?.value === "7"
    && container.querySelector<HTMLSelectElement>('select[name="price_interval"]')?.value === "year"
    && container.querySelector<HTMLInputElement>('input[placeholder="请选择"]')?.value.includes("(GB)"), "404 must restore every field");
  routes.set(create, () => response("retried"));
  await act(async () => button("重试创建订单").click());
  check(posts().length === 1 && posts()[0].key === retryKey && posts()[0].body === JSON.stringify(retryDraft),
    "An unchanged retry after 404 must reuse the original key and normalized payload");

  sessionStorage.setItem(storageKey, pending("before-edit"));
  await mount();
  await waitForText("重试创建订单");
  await act(async () => input("workspace_name", "New studio"));
  check(!readTab(), "Editing the recovered terms must discard the previous attempt");
  await act(async () => button("创建官方结账").click());
  const edited = posts().at(-1)!;
  check(edited.key && edited.key !== "before-edit" && JSON.parse(String(edited.body)).workspace_name === "New studio",
    "Edited terms must start their own creation attempt");

  const resetKey = "interrupted-lookup";
  const count = posts().length;
  sessionStorage.setItem(storageKey, pending(resetKey));
  routes.set(lookup, unavailable);
  await mount();
  await waitForText("重新读取订单");
  check(text("connection interrupted") && !text("创建官方结账") && !text("重试创建订单") && readTab() === pending(resetKey),
    "503 must keep the pending request available for lookup or reset");
  routes.set(lookup, () => { throw new TypeError("offline"); });
  await act(async () => button("重新读取订单").click());
  await waitForText("offline");
  check(readTab() === pending(resetKey) && posts().length === count, "A network failure must preserve the attempt through lookup retries");
  let finishLookup!: (reply: Response) => void;
  routes.set(lookup, () => new Promise<Response>((resolve) => { finishLookup = resolve; }));
  await act(async () => button("重新读取订单").click());
  await waitForText("正在恢复订单");
  await act(async () => button("重新开始").click());
  await act(async () => finishLookup(response("superseded")));
  check(!readTab() && !text("superseded") && posts().length === count, "A late lookup after reset must leave the tab clear");
  await mount();
  check(text("ChatGPT session"), "Refreshing a cleared tab must return to Plus");
  check(calls.every(({ route }) => routes.has(route)), "Unexpected API request during pending recovery");
}

async function checkoutWithoutStorage() {
  const storageKey = "gss.team.order-id";
  const disk = window.sessionStorage;
  const stale = JSON.stringify({ id: "older-order", key: "older-key" });
  disk.setItem(storageKey, stale);
  let readable = false;
  let writable = false;
  Object.defineProperty(window, "sessionStorage", { configurable: true, value: {
    getItem(key: string) {
      if (!readable) throw new DOMException("Storage blocked", "SecurityError");
      return disk.getItem(key);
    },
    setItem(key: string, value: string) {
      if (!writable) throw new DOMException("Storage read-only", "QuotaExceededError");
      disk.setItem(key, value);
    },
    removeItem(key: string) {
      if (!writable) throw new DOMException("Storage read-only", "SecurityError");
      disk.removeItem(key);
    },
  } });
  const storageNotice = "刷新恢复需要可用的标签页存储";
  const create = "POST /api/orders";
  routes.set("GET /api/team-billing", () => Response.json({ available: true }));
  await mount();
  await selectPlan("team");
  await terms("  Memory studio  ");
  let finishCreate!: (reply: Response) => void;
  routes.set(create, () => new Promise<Response>((resolve) => { finishCreate = resolve; }));
  await act(async () => { submit(); submit(); });
  check(posts().length === 1 && posts()[0].key, "Blocked storage must still permit exactly one in-flight create");
  const { key, body } = posts()[0];
  check(JSON.parse(String(body)).workspace_name === "Memory studio" && text(storageNotice), "Memory-only checkout must show its refresh limitation");
  await act(async () => finishCreate(unavailable()));
  await waitForText("connection interrupted");

  readable = true; // A same-document remount can now read the older record, but writes still fail.
  const lookup = "GET /api/team-billing/order";
  routes.set(lookup, () => new Response(null, { status: 404 }));
  await mount();
  await waitForText("重试创建订单");
  check(calls.filter((call) => call.route === lookup).every((call) => call.key === key && !call.body)
    && posts().length === 1 && text(storageNotice), "Remount must use the pending in-memory key and wait for an explicit retry");
  routes.set(create, () => fixture("memory-order", "awaiting_payment"));
  await act(async () => { submit(); submit(); });
  await waitForText("等待支付");
  check(posts().length === 2 && posts()[1].key === key && posts()[1].body === body,
    "Retry must reuse the original normalized request and key exactly once");
  check(container.querySelector('a[href="https://checkout.example.invalid/fixture"]') && text(storageNotice), "Official checkout must work from memory");

  const orderLookup = "GET /api/orders/memory-order";
  routes.set(orderLookup, () => fixture("memory-order", "paying"));
  await mount();
  await waitForText("支付中");
  check(calls.some((call) => call.route === orderLookup && call.key === key) && disk.getItem(storageKey) === stale,
    "The current order reference must win over the read-only record");
  await act(async () => button("重新开始").click());
  await waitForText("创建官方结账");
  check(container.querySelector<HTMLInputElement>('input[name="workspace_name"]')?.value === "" && disk.getItem(storageKey) === stale,
    "Reset must clear the live order even when deletion fails");
  const before = calls.length;
  await mount();
  check(text("ChatGPT session") && calls.length === before, "Remount after reset must ignore the stale stored order");

  await selectPlan("team");
  await terms("Memory studio");
  writable = true;
  routes.set(create, () => fixture("new-order", "awaiting_payment"));
  await act(async () => submit());
  await waitForText("等待支付");
  check(posts().length === 3 && posts()[2].key !== key && !text(storageNotice)
    && disk.getItem(storageKey) === JSON.stringify({ id: "new-order", key: posts()[2].key }),
    "A new attempt after reset must get a fresh key and resume durable recovery once storage works");
  check(calls.every(({ route }) => routes.has(route)), "Storage failure must not trigger a lookup of the stale order");
}

const scenarios: Record<string, () => Promise<void>> = { "#before-id": recoverBeforeId, "#blocked-storage": checkoutWithoutStorage };
const scenario = scenarios[location.hash] ?? run;
void scenario().then(() => { document.title = "team-hosted-pass"; }).catch((error) => {
  document.title = `team-hosted-fail: ${error instanceof Error ? error.message : String(error)}`;
});
