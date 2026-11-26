export type Plan = "plus" | "go" | "pro_lite" | "pro" | "pro_max" | "team";

export interface TeamQuote {
  subtotal: string;
  discount: string;
  tax_exclusive: string;
  applied_balance: string;
  percent_off?: string | null;
  duration_months?: number | null;
  max_discounted_seats?: number | null;
}

export type CheckoutFlow = "protocol" | "connector";

export interface Order {
  id: string;
  status: string;
  plan: string;
  billing_country: string;
  checkout_url?: string | null;
  publishable_key?: string | null;
  customer_session_client_secret?: string | null;
  amount?: string | null;
  currency?: string | null;
  billing?: {
    name?: string;
    line1?: string;
    city?: string;
    state?: string;
    postal_code?: string;
    country?: string;
  } | null;
  last_error?: string | null;
  quote_error?: string | null;
  next_action?: { type?: string; url?: string | null; client_secret?: string | null; challenge_type?: string; checkout_url?: string } | null;
  subscription?: { active: boolean; expires_at?: string | null; channel?: string | null } | null;
  checkout_kind?: string | null;
  checkout_flow?: CheckoutFlow | null;
  team_quote?: TeamQuote | null;
  team_promo_requested?: boolean | null;
  seat_quantity?: number | null;
  workspace_name?: string | null;
  promo_code?: string | null;
  promo_campaign_id?: string | null;
  price_interval?: string | null;
  confirm_return_url?: string | null;
  /** 从 accessToken 解析出的账户邮箱 */
  session_email?: string | null;
}

export type SavedCardState =
  | "not_started"
  | "requires_payment_method"
  | "requires_confirmation"
  | "requires_action"
  | "processing"
  | "canceled"
  | "sync_pending"
  | "saved"
  | "checkout_ready"
  | "prepare_unknown";

export interface SavedCardSummary {
  brand: string;
  last4: string;
}

export interface SavedCardStatus {
  state: SavedCardState;
  setup_status?: string | null;
  payment_method_id?: string | null;
  card?: SavedCardSummary | null;
  message?: string | null;
}

export interface SavedCardPreparation {
  state: string;
  setup_intent_id: string;
  client_secret: string;
  publishable_key: string;
}

export interface SavedCardCheckout {
  order: Order;
  payment_method_id: string;
  card?: SavedCardSummary | null;
}

const jsonHeaders = { "Content-Type": "application/json" };

async function readError(res: Response): Promise<string> {
  const detail = await res.json().catch(() => ({}));
  return detail?.detail?.message ?? detail?.detail ?? `请求失败（${res.status}）`;
}

// Only these non-credential fields may enter a recoverable Team draft.
export interface TeamOrderTerms {
  plan: "team";
  workspace_name: string;
  seat_quantity: number;
  price_interval: "month" | "year";
  billing_country: string;
  promo_code?: string;
}

export interface TeamOrderInput extends TeamOrderTerms {
  checkout_flow?: CheckoutFlow;
  session?: string;
  session_login_id?: string;
}

interface SessionOrderInput {
  plan: Exclude<Plan, "team">;
  billing_country: string;
  session: string;
  session_login_id?: string;
  promo_code?: string;
  promo_campaign_id?: string;
  workspace_name?: string;
  seat_quantity?: number;
  price_interval?: "month" | "year";
}

export function createOrder(input: SessionOrderInput): Promise<Order>;
export function createOrder(input: TeamOrderInput, idempotencyKey: string): Promise<Order>;
export async function createOrder(input: SessionOrderInput | TeamOrderInput, idempotencyKey?: string): Promise<Order> {
  if (input.plan === "team" && !idempotencyKey?.trim()) throw new Error("Team 订单缺少请求标识。");
  const flow = input.plan === "team" ? input.checkout_flow ?? "protocol" : undefined;
  if (input.plan === "team" && flow === "protocol" && !input.session?.trim() && !input.session_login_id?.trim()) {
    throw new Error("请登录或粘贴 ChatGPT session。");
  }
  const body = input.plan === "team" ? {
    plan: input.plan,
    checkout_flow: flow,
    ...(flow === "protocol" ? input.session_login_id?.trim()
      ? { session_login_id: input.session_login_id.trim() }
      : { session: input.session?.trim() } : {}),
    workspace_name: input.workspace_name,
    seat_quantity: input.seat_quantity,
    price_interval: input.price_interval,
    billing_country: input.billing_country,
    promo_code: input.promo_code?.trim() || undefined,
  } : {
    plan: input.plan,
    billing_country: input.billing_country,
    session: input.session,
    session_login_id: input.session_login_id || undefined,
    promo_code: input.promo_code || "",
    promo_campaign_id: input.promo_campaign_id || "",
    workspace_name: input.workspace_name || "",
    seat_quantity: input.seat_quantity,
    price_interval: input.price_interval || "month",
    mode: {
      account_source: "customer_session",
      card_source: "customer",
      billing_mode: input.promo_campaign_id ? "promo" : "standard",
      risk_acknowledged: Boolean(input.promo_campaign_id),
    },
  };
  const res = await fetch("/api/orders", {
    method: "POST",
    headers: { ...jsonHeaders, "Idempotency-Key": idempotencyKey ?? crypto.randomUUID() },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as Order;
}

export async function getTeamBilling(signal?: AbortSignal): Promise<{ available: boolean }> {
  const res = await fetch("/api/team-billing", { cache: "no-store", signal });
  if (!res.ok) throw new Error(await readError(res));
  const data = await res.json();
  if (typeof data?.available !== "boolean") throw new Error("Team 账单服务状态响应无效。");
  return { available: data.available };
}

export interface SessionLoginEntry {
  id: string;
  job_id?: string;
  email: string;
  state: "queued" | "running" | "succeeded" | "failed";
  message: string;
  session_ready: boolean;
  fingerprint?: { ua?: string; locale?: string; timezone?: string; screen_w?: number; screen_h?: number } | null;
}

export interface SessionLoginJob {
  id: string;
  country: string;
  state: "running" | "completed";
  entries: SessionLoginEntry[];
}

export async function startSessionLogin(lines: string, country: string): Promise<SessionLoginJob> {
  const res = await fetch("/api/session-logins", { method: "POST", headers: jsonHeaders,
    body: JSON.stringify({ lines, country }) });
  if (!res.ok) throw new Error(await readError(res));
  return res.json();
}

export async function getSessionLogin(jobId: string): Promise<SessionLoginJob> {
  const res = await fetch(`/api/session-logins/${encodeURIComponent(jobId)}`, { cache: "no-store" });
  if (!res.ok) throw new Error(await readError(res));
  return res.json();
}

export async function useLoginSession(jobId: string, entryId: string): Promise<{ session: string; session_login_id: string; country: string }> {
  const res = await fetch(`/api/session-logins/${encodeURIComponent(jobId)}/sessions/${encodeURIComponent(entryId)}`, { cache: "no-store" });
  if (!res.ok) throw new Error(await readError(res));
  return res.json();
}

export interface PromoCampaign {
  key: string;
  campaign_id: string;
  discount_percentage?: number | null;
  duration_num_periods?: number | null;
  duration_period?: string | null;
  title?: string | null;
  summary?: string | null;
  promotion_type?: string | null;
}

export interface AppliedPromo {
  promo_campaign_id: string;
  discount_type?: string | null;
  discount_percentage?: number | null;
  duration_num_periods?: number | null;
  discount_expires_at?: string | null;
}

export interface PromoEligibility {
  account_id?: string | null;
  current_plan_type?: string | null;
  subscription_plan?: string | null;
  is_free: boolean;
  plus_eligible: boolean;
  campaigns: PromoCampaign[];
  default_offer_id?: string | null;
  offer_ids?: string[];
  applied_promo?: AppliedPromo | null;
}

export async function checkPromoEligibility(session: string): Promise<PromoEligibility> {
  const res = await fetch("/api/promo/eligibility", {
    method: "POST",
    headers: jsonHeaders,
    body: JSON.stringify({ session }),
  });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as PromoEligibility;
}

export interface BillingInput {
  email?: string;
  name: string;
  line1: string;
  city: string;
  state: string;
  postal_code: string;
  country: string;
}

export interface CardPayload {
  number: string;
  cvc: string;
  exp_month: string;
  exp_year: string;
}

async function fetchWithDeadline(url: string, init: RequestInit, ms: number, timeoutMessage: string): Promise<Response> {
  const controller = new AbortController();
  let timedOut = false;
  const timer = setTimeout(() => { timedOut = true; controller.abort(); }, ms);
  try {
    return await fetch(url, { ...init, signal: controller.signal });
  } catch (err) {
    // AbortError alone is ambiguous (network cancel vs deadline); report the deadline explicitly.
    if (timedOut) throw new Error(timeoutMessage);
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

export async function payOrder(
  orderId: string,
  paymentMethodToken: string,
  billing?: BillingInput,
): Promise<Order> {
  const res = await fetch(`/api/orders/${orderId}/pay`, {
    method: "POST",
    headers: jsonHeaders,
    body: JSON.stringify({ payment_method_token: paymentMethodToken, billing }),
  });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as Order;
}

interface TeamLookup { idempotencyKey?: string; signal?: AbortSignal }

function teamLookupInit(lookup: TeamLookup): RequestInit {
  return { cache: "no-store", signal: lookup.signal,
    headers: lookup.idempotencyKey ? { "Idempotency-Key": lookup.idempotencyKey } : undefined };
}

export async function getTeamOrderByKey(idempotencyKey: string, signal?: AbortSignal, flow: CheckoutFlow = "connector"): Promise<Order | undefined> {
  if (!idempotencyKey.trim()) throw new Error("Team 订单缺少请求标识。");
  const url = flow === "protocol" ? "/api/orders/attempt" : "/api/team-billing/order";
  const res = await fetch(url, { ...teamLookupInit({ idempotencyKey, signal }), method: "GET" });
  if (res.status === 404) return undefined;
  if (!res.ok) throw new Error(await readError(res));
  const order = await res.json();
  if (typeof order?.id !== "string" || !order.id || order.plan !== "team") throw new Error("服务商返回的 Team 订单无效。");
  if ((order.checkout_flow ?? "connector") !== flow) throw new Error("返回的 Team 订单结账方式不符。");
  return order as Order;
}

export async function verifyOrder(orderId: string, paidOrLookup: boolean | TeamLookup = false): Promise<Order> {
  const query = paidOrLookup === true ? "?paid=true" : "";
  const init = typeof paidOrLookup === "object" ? teamLookupInit(paidOrLookup) : undefined;
  const res = await fetch(`/api/orders/${encodeURIComponent(orderId)}/verify${query}`, { ...init, method: "POST" });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as Order;
}

export interface ProtocolPayResult {
  state: string;
  code?: string | null;
  decline_code?: string | null;
  message?: string | null;
  intent_status?: string | null;
  resume_allowed?: boolean;
  telemetry?: { attempt_id: string };
  charge_id?: string | null;
  payment_method_id?: string | null;
  stage?: "setup" | "sync" | "checkout" | "payment";
  order?: Order;
  next_action?: { type?: string } | null;
}

export interface BindAndPayProtocolInput {
  card: CardPayload;
  billing: BillingInput;
  expected_amount: string;
  expected_currency: string;
  attempt_id?: string;
  document_id?: string;
}

export interface BindAndPayProtocolResult extends ProtocolPayResult {
  stage: "setup" | "sync" | "checkout" | "payment";
  upstream_message?: string;
  upstream_status?: number;
  upstream_code?: string;
  remediation?: string;
  documentation_url?: string;
}

export interface ProtocolPayInput {
  /** 服务端直接提交卡号（全协议）。与 payment_method_id 二选一。 */
  card?: { number: string; cvc: string; exp_month: string; exp_year: string };
  /** 浏览器 Stripe 输入框已换好的 pm_（混合模式）。与 card 二选一。 */
  payment_method_id?: string;
  billing: BillingInput;
  proxy?: string;
  /** 协议链路的可选环节，全部默认关闭 = 批量脚本模式 */
  steps?: {
    fingerprint?: boolean;
    dwell?: boolean;
    elements?: boolean;
    tax_region?: boolean;
  };
}

/**
 * 全协议模式：服务端直接和 Stripe 对话，不加载任何 Stripe.js、不开浏览器。
 * 卡号只在这一次请求里使用，服务端不落库、不打日志。
 * 链路较长（指纹注册 → init → elements → tax → hCaptcha → pm → confirm → poll），
 * 单次可能要 60–180 秒，所以这里给 5 分钟上限。
 */
export async function payProtocol(orderId: string, input: ProtocolPayInput): Promise<ProtocolPayResult> {
  const res = await fetchWithDeadline(`/api/orders/${orderId}/pay-protocol`, {
    method: "POST",
    headers: jsonHeaders,
    body: JSON.stringify(input),
  }, 300000, "协议支付超时（服务端仍在跑，请稍后查询订单状态）");
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as ProtocolPayResult;
}

const ZERO_DECIMAL = new Set(["BIF", "CLP", "DJF", "GNF", "JPY", "KMF", "KRW", "MGA", "PYG", "RWF", "UGX", "VND", "VUV", "XAF", "XOF", "XPF"]);

export async function bindAndPayProtocol(orderId: string, input: BindAndPayProtocolInput): Promise<BindAndPayProtocolResult> {
  const res = await fetchWithDeadline(`/api/orders/${encodeURIComponent(orderId)}/bind-and-pay-protocol`, {
    method: "POST",
    headers: jsonHeaders,
    body: JSON.stringify(input),
  }, 300000, "协议支付结果待核实，请使用查询协议状态，暂勿重复提交");
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as BindAndPayProtocolResult;
}

export async function getBindAndPayProtocol(orderId: string, signal?: AbortSignal): Promise<BindAndPayProtocolResult> {
  const res = await fetch(`/api/orders/${encodeURIComponent(orderId)}/bind-and-pay-protocol`, signal ? { signal, cache: "no-store" } : undefined);
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as BindAndPayProtocolResult;
}

export function formatAmount(amount?: string | null, currency?: string | null): string | null {
  if (amount == null || amount === "") return null;
  const value = Number(amount);
  const code = (currency || "").trim().toUpperCase();
  if (!Number.isFinite(value)) return [amount, code].filter(Boolean).join(" ");
  if (code) {
    try {
      return new Intl.NumberFormat("en", {
        style: "currency",
        currency: code,
        minimumFractionDigits: ZERO_DECIMAL.has(code) ? 0 : 2,
        maximumFractionDigits: ZERO_DECIMAL.has(code) ? 0 : 2,
      }).format(value);
    } catch {
      /* unknown currency code */
    }
  }
  return code ? `${amount} ${code}` : amount;
}

export async function preparePlusSavedCard(orderId: string): Promise<SavedCardPreparation> {
  const res = await fetch(`/api/orders/${encodeURIComponent(orderId)}/saved-card/prepare`, { method: "POST" });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as SavedCardPreparation;
}

export async function getPlusSavedCard(orderId: string, signal?: AbortSignal): Promise<SavedCardStatus> {
  const res = await fetch(`/api/orders/${encodeURIComponent(orderId)}/saved-card`, { signal });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as SavedCardStatus;
}

export async function refreshPlusSavedCardCheckout(orderId: string): Promise<SavedCardCheckout> {
  const res = await fetch(`/api/orders/${encodeURIComponent(orderId)}/saved-card/refresh-checkout`, { method: "POST" });
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as SavedCardCheckout;
}

export async function getOrder(orderId: string, lookup?: TeamLookup): Promise<Order> {
  const res = await fetch(`/api/orders/${encodeURIComponent(orderId)}`, lookup ? teamLookupInit(lookup) : undefined);
  if (!res.ok) throw new Error(await readError(res));
  return (await res.json()) as Order;
}

export function isHostedOrder(order: Pick<Order, "plan" | "checkout_kind">): boolean {
  return order.checkout_kind === "hosted";
}

export interface ProxyInfo {
  host: string;
  port: number;
  scheme: string;
  region: string;
  sid: string;
  enabled: boolean;
  has_username: boolean;
  has_password: boolean;
  has_region_param?: boolean;
  has_sid_param?: boolean;
}

export async function getProxies(): Promise<{ checkout: ProxyInfo; approve: ProxyInfo }> {
  const res = await fetch("/api/settings/proxies");
  if (!res.ok) throw new Error(await readError(res));
  return await res.json();
}

export async function parseProxy(raw: string): Promise<ProxyInfo> {
  const res = await fetch("/api/settings/proxies/parse", {
    method: "POST",
    headers: jsonHeaders,
    body: JSON.stringify({ raw }),
  });
  if (!res.ok) throw new Error(await readError(res));
  return await res.json();
}

export async function saveProxy(raw: string, enabled: boolean): Promise<ProxyInfo> {
  const res = await fetch("/api/settings/proxies", {
    method: "PUT",
    headers: jsonHeaders,
    body: JSON.stringify({ raw, enabled }),
  });
  if (!res.ok) throw new Error(await readError(res));
  return await res.json();
}

export async function testProxy(): Promise<{ ip: string; elapsed_ms: number; region: string; sid: string }> {
  const res = await fetch("/api/settings/proxies/checkout/test", { method: "POST" });
  if (!res.ok) throw new Error(await readError(res));
  return await res.json();
}
