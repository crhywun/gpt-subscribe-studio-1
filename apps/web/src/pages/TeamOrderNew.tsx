import { Alert, Button, Group, NativeSelect, Paper, Stack, Stepper, Text, TextInput, Title } from "@mantine/core";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import { createOrder, getBindAndPayProtocol, getOrder, getTeamBilling, getTeamOrderByKey, verifyOrder,
  type BindAndPayProtocolResult, type Order, type ProtocolPayResult } from "../api/client";
import { SUCCESS_STATUSES, isSettled, isTeamOrderStorageAvailable, readTeamOrderReference, storeTeamOrderReference, type TeamOrderReference } from "../api/history";
import { protocolPostReady } from "../card-payment/protocolBind";
import { OrderSummary, STATUS_LABELS } from "../components/OrderSummary";
import { PlanPicker } from "../components/PlanPicker";
import { ProtocolPayPanel } from "../components/ProtocolPayPanel";
import { SessionField } from "../components/SessionField";
import { EMPTY_TEAM_DRAFT, teamDraftFromInput, teamOrderInput, type Family, type TeamDraft } from "../plans";

type Capability = { state: "checking" | "available" | "unavailable" } | { state: "error"; message: string };

interface Props {
  onRecord: (order: Order) => void;
  onPlan: (plan: Family) => void;
}

function validateOrder(order: Order | undefined, reference: TeamOrderReference): asserts order is Order {
  if (!order?.id || order.plan !== "team" || (reference.id && order.id !== reference.id)) {
    throw new Error("返回的订单与当前 Team 订单不符。");
  }
  if (reference.flow && (order.checkout_flow ?? "connector") !== reference.flow) {
    throw new Error("返回的 Team 订单结账方式不符。");
  }
  if (reference.draft && (order.checkout_flow === "protocol" && typeof order.team_promo_requested !== "boolean"
    || Boolean(reference.draft.promo_code) !== Boolean(order.team_promo_requested))) {
    throw new Error("账单回执的优惠码建单方式与本次选择不一致。");
  }
}

function validateProtocol(result: ProtocolPayResult, reference: TeamOrderReference): asserts result is BindAndPayProtocolResult & { order: Order } {
  if (!result || typeof result.state !== "string" || !result.state || !["setup", "sync", "checkout", "payment"].includes(result.stage || "")) {
    throw new Error("协议状态响应无效，请重新查询协议状态。");
  }
  if (!result.order) throw new Error("协议状态缺少订单回执，请重新查询协议状态。");
  validateOrder(result.order, reference);
}

function teamComplete(order: Order): boolean {
  return SUCCESS_STATUSES.includes(order.status);
}

export function TeamOrderNew({ onRecord, onPlan }: Props) {
  const [restore, setRestore] = useState(readTeamOrderReference);
  const [attempt, setAttempt] = useState<TeamOrderReference | null>(restore);
  const [storageAvailable, setStorageAvailable] = useState(isTeamOrderStorageAvailable);
  const [draft, setDraft] = useState<TeamDraft>(() => restore?.draft ? teamDraftFromInput(restore.draft) : EMPTY_TEAM_DRAFT);
  const [session, setSession] = useState("");
  const [sessionLoginId, setSessionLoginId] = useState("");
  // Credentials are document-local; a restored 404 requires explicit re-entry.
  const attemptCredential = useRef<string | null>(null);
  const [order, setOrder] = useState<Order | null>(null);
  const [protocolResult, setProtocolResult] = useState<BindAndPayProtocolResult | null>(null);
  const [protocolChecked, setProtocolChecked] = useState(false);
  const [protocolBusy, setProtocolBusy] = useState(false);
  const protocolBusyRef = useRef(false);
  const currentOrderId = useRef<string | null>(null);
  const epoch = useRef(0);
  const mounted = useRef(false);
  const [restoreNumber, setRestoreNumber] = useState(0);
  const [missing, setMissing] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const request = useRef<symbol | null>(null);
  const recorded = useRef("");
  const [capability, setCapability] = useState<Capability>({ state: "checking" });
  const [checkNumber, setCheckNumber] = useState(0);
  const connector = Boolean(order && order.checkout_flow !== "protocol");

  useEffect(() => {
    if (!connector) return;
    const controller = new AbortController();
    setCapability({ state: "checking" });
    void getTeamBilling(controller.signal).then(({ available }) => {
      if (!controller.signal.aborted) setCapability({ state: available ? "available" : "unavailable" });
    }).catch((err: unknown) => {
      if (!controller.signal.aborted) setCapability({ state: "error", message: err instanceof Error ? err.message : "请求失败" });
    });
    return () => controller.abort();
  }, [connector, checkNumber]);

  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; request.current = null; currentOrderId.current = null; };
  }, []);

  const rememberAttempt = useCallback((next: TeamOrderReference | null) => {
    setStorageAvailable(storeTeamOrderReference(next));
    setAttempt(next);
    setMissing(false);
    if (!next) attemptCredential.current = null;
  }, []);

  const acceptOrder = useCallback((next: Order) => {
    currentOrderId.current = next.id;
    setOrder(next);
    const finished = next.checkout_flow === "protocol" ? teamComplete(next) : isSettled(next.status);
    if (finished && recorded.current !== `${next.id}:${next.status}`) {
      recorded.current = `${next.id}:${next.status}`;
      onRecord(next);
    }
  }, [onRecord]);

  function reset() {
    if (protocolBusyRef.current) return;
    epoch.current += 1;
    request.current = null;
    currentOrderId.current = null;
    rememberAttempt(null);
    setRestore(null);
    setDraft(EMPTY_TEAM_DRAFT);
    setSession("");
    setSessionLoginId("");
    setOrder(null);
    setProtocolResult(null);
    setProtocolChecked(false);
    setProtocolBusy(false);
    setError("");
    setBusy(false);
  }

  function edit<K extends keyof TeamDraft>(field: K, value: TeamDraft[K]) {
    const normalized = field === "workspace_name" || field === "promo_code" ? value.trim() : value;
    if (attempt?.draft && teamDraftFromInput(attempt.draft)[field] !== normalized) rememberAttempt(null);
    setDraft((previous) => ({ ...previous, [field]: value }));
    setError("");
  }

  function changeSession(value: string, loginId: string) {
    const identity = `${loginId.trim()}\u0000${value.trim()}`;
    if (attemptCredential.current !== null && identity !== attemptCredential.current) rememberAttempt(null);
    else if (attempt?.draft && (value.trim() || loginId.trim())) attemptCredential.current = identity;
    setSession(value);
    setSessionLoginId(loginId);
    setError("");
  }

  const updateOrder = useCallback(async (send: () => Promise<Order | undefined>, reference: TeamOrderReference, signal?: AbortSignal) => {
    // Reset/unmount invalidates the token, including a successful but late response.
    if (request.current) return;
    const token = Symbol();
    request.current = token;
    setBusy(true);
    setError("");
    try {
      let next = await send();
      if (request.current !== token) return;
      if (next === undefined && reference.draft) {
        setMissing(true);
        setRestore(null);
        setSession("");
        setSessionLoginId("");
        attemptCredential.current = null;
        return;
      }
      validateOrder(next, reference);
      const confirmed = { id: next.id, key: reference.key, flow: next.checkout_flow ?? "connector" } as const;
      rememberAttempt(confirmed);
      let status: BindAndPayProtocolResult | null = null;
      if (confirmed.flow === "protocol") {
        try {
          status = await getBindAndPayProtocol(next.id, signal);
          if (request.current !== token) return;
          validateProtocol(status, confirmed);
          if (status.order) next = status.order;
        } catch (err) {
          if (request.current !== token) return;
          status = null;
          setError(err instanceof Error ? err.message : "协议状态读取失败，请查询协议状态。");
        }
      }
      setProtocolResult(status);
      setProtocolChecked(Boolean(status));
      acceptOrder(next);
      setRestore(null);
      setSession("");
      setSessionLoginId("");
      attemptCredential.current = null;
    } catch (err) {
      if (request.current === token) setError(err instanceof Error ? err.message : "Team 订单请求失败。");
    } finally {
      if (request.current === token) {
        request.current = null;
        setBusy(false);
      }
    }
  }, [acceptOrder, rememberAttempt]);

  useEffect(() => {
    if (!restore) return;
    const controller = new AbortController();
    const { signal } = controller;
    void updateOrder(() => restore.draft
      ? getTeamOrderByKey(restore.key, signal, restore.flow ?? "connector")
      : getOrder(restore.id, { idempotencyKey: restore.key, signal }), restore, signal);
    const pending = request.current;
    return () => {
      controller.abort();
      if (request.current === pending) request.current = null;
    };
  }, [restore, restoreNumber, updateOrder]);

  function submit(event: FormEvent) {
    event.preventDefault();
    if (order || restore || request.current) return;
    try {
      const terms = teamOrderInput(draft);
      if (!session.trim() && !sessionLoginId.trim()) throw new Error("请登录或重新粘贴 ChatGPT session。");
      const sameTerms = attempt?.flow === "protocol" && attempt.draft && JSON.stringify(attempt.draft) === JSON.stringify(terms);
      const key = sameTerms ? attempt.key : crypto.randomUUID();
      const pending = { key, draft: terms, flow: "protocol" } as const;
      rememberAttempt(pending);
      attemptCredential.current = `${sessionLoginId.trim()}\u0000${session.trim()}`;
      void updateOrder(() => createOrder({ ...terms, checkout_flow: "protocol", session, session_login_id: sessionLoginId }, key), pending);
    } catch (err) {
      setError(err instanceof Error ? err.message : "创建 Team 订单失败。");
    }
  }

  function protocolDone(result: ProtocolPayResult, id: string, generation: number) {
    if (currentOrderId.current !== id || epoch.current !== generation) return;
    const reference = { id, flow: "protocol" } as const;
    try { validateProtocol(result, reference); }
    catch (err) {
      setProtocolChecked(false);
      setError(err instanceof Error ? err.message : "协议状态响应无效。");
      return;
    }
    setProtocolResult(result);
    setProtocolChecked(true);
    setError("");
    // Only this order's active/delivered receipt completes Team, never PI or subscription wording alone.
    acceptOrder(result.order);
  }

  const settled = Boolean(order && (connector ? isSettled(order.status) : teamComplete(order)));
  const configuring = !order && !restore;
  const step = settled ? 2 : configuring ? 0 : 1;
  const generation = epoch.current;
  return (
    <form onSubmit={submit} noValidate>
      <div className={`order-layout${order && !connector && !settled ? " order-layout--split" : ""}`}>
        <Paper className="order-main" withBorder p="lg" radius="md">
          <Stepper active={step} size="sm" mb="lg" allowNextStepsSelect={false}>
            <Stepper.Step label="配置订单" description="session、工作区与席位" />
            <Stepper.Step label={connector ? "官方结账" : "协议支付"} description={connector ? "在服务商页面付款" : "卡片与真实账单"} />
            <Stepper.Step label="结果" description="工作区开通状态" />
          </Stepper>
          <Stack gap="md">
            {configuring && <>
              <PlanPicker plan="team" onPlan={onPlan} country={draft.billing_country}
                onCountry={(value) => edit("billing_country", value)} disabled={busy} />
              <SessionField key={generation} value={session} country={draft.billing_country} disabled={busy}
                onChange={(value) => changeSession(value, value.trim() === session.trim() ? sessionLoginId : "")}
                onLoginSession={(value, id, country) => {
                  if (!mounted.current || epoch.current !== generation || request.current || currentOrderId.current) return;
                  changeSession(value, id);
                  edit("billing_country", country);
                }} />
              <TextInput label="工作区名称" description="最多 100 个字符" required disabled={busy}
                name="workspace_name" value={draft.workspace_name}
                onChange={(event) => edit("workspace_name", event.currentTarget.value)} />
              <TextInput label="席位数" description="可填写 1 至 999，实际可购席位以报价为准。" required inputMode="numeric" disabled={busy}
                name="seat_quantity" value={draft.seat_quantity}
                onChange={(event) => edit("seat_quantity", event.currentTarget.value)} />
              <NativeSelect label="计费周期" name="price_interval" value={draft.price_interval} disabled={busy}
                data={[{ value: "month", label: "月付" }, { value: "year", label: "年付" }]}
                onChange={(event) => {
                  const value = event.currentTarget.value;
                  if (value === "month" || value === "year") edit("price_interval", value);
                }} />
              <TextInput label="优惠码" description="选填。由账单方核验。" disabled={busy}
                name="promo_code" autoComplete="off" value={draft.promo_code}
                onChange={(event) => edit("promo_code", event.currentTarget.value)} />
            </>}
            {connector && capability.state === "checking" && <Text size="sm" role="status">正在检查 Team 账单服务…</Text>}
            {connector && (capability.state === "unavailable" || capability.state === "error") && (
              <Alert color={capability.state === "error" ? "red" : "yellow"} role="alert">
                {capability.state === "error"
                  ? `未能读取 Team 账单服务状态：${capability.message}`
                  : "当前环境尚未配置 Team 账单服务连接器。"}
                <Group mt="xs"><Button type="button" size="xs" variant="light" onClick={() => setCheckNumber((n) => n + 1)}>重新检查连接</Button></Group>
              </Alert>
            )}
            {!storageAvailable && <Text size="sm" role="status">可在本页继续付款。刷新恢复需要可用的标签页存储。</Text>}
            {restore && <Text size="sm" role="status">{error ? "尚未恢复订单" : "正在恢复订单"} {restore.id}</Text>}
            {missing && <Text size="sm" role="status">尚未查到上次提交的订单。已恢复订单条款，请重新登录或填写 session 后重试。</Text>}
            {order && attempt && (connector
              ? <TeamCheckout order={order} available={capability.state === "available"} busy={busy}
                  onVerify={() => void updateOrder(() => verifyOrder(order.id, { idempotencyKey: attempt.key }), attempt)} />
              : <Stack gap="sm" role="status" aria-live="polite">
                  <Title order={4}>{settled ? "Team 工作区已开通" : STATUS_LABELS[order.status] ?? order.status}</Title>
                  {order.subscription?.active && order.subscription.expires_at && <Text size="sm">到期时间 {order.subscription.expires_at}</Text>}
                  {order.last_error && !settled && <Alert color="red">{order.last_error}</Alert>}
                  {!settled && <Text size="sm">核对报价后提交付款；结果待确认时使用「查询协议状态」。</Text>}
                </Stack>)}
            {error && <Alert color="red" role="alert">{error}</Alert>}
            {restore && error && <Group>
              <Button type="button" variant="light" disabled={busy} onClick={() => setRestoreNumber((n) => n + 1)}>重新读取订单</Button>
            </Group>}
            {configuring && <Group justify="flex-end">
              {attempt?.draft && <Button type="button" variant="light" disabled={busy}
                onClick={() => void updateOrder(() => getTeamOrderByKey(attempt.key, undefined, attempt.flow ?? "connector"), attempt)}>
                查询上次建单
              </Button>}
              <Button type="submit" loading={busy}>
                {missing ? "重试创建订单" : draft.promo_code.trim() ? "使用优惠码建单" : "直接建单"}
              </Button>
            </Group>}
          </Stack>
        </Paper>
        {order && !connector && !settled && <div className="order-payment">
          <ProtocolPayPanel key={order.id} plan="team" orderId={order.id} bindBeforePay
            initialResult={protocolResult} sessionEmail={order.session_email}
            country={order.billing_country} amount={order.amount} currency={order.currency} quotationError={order.quote_error}
            submissionDisabled={!protocolChecked || !protocolPostReady(protocolResult)
              || isSettled(order.status) || order.status === "refunded"
              || (!["awaiting_payment", "pending_checkout"].includes(order.status) && protocolResult?.resume_allowed !== true)}
            disabled={busy}
            onBusyChange={(value) => {
              if (currentOrderId.current !== order.id || epoch.current !== generation) return;
              protocolBusyRef.current = value;
              setProtocolBusy(value);
            }}
            onDone={(out) => protocolDone(out, order.id, generation)} />
        </div>}
        <div className="order-side">
          <OrderSummary plan="team" country={draft.billing_country} teamDraft={restore?.id ? undefined : draft} order={order} />
          {attempt && <Button type="button" mt="xs" variant="subtle" disabled={protocolBusy} onClick={reset}>{settled ? "再开通一单" : "重新开始"}</Button>}
        </div>
      </div>
    </form>
  );
}

function checkoutLink(url?: string | null) {
  if (!url) return null;
  try {
    const target = new URL(url);
    return target.protocol === "https:" && !target.username && !target.password ? url : null;
  } catch {
    return null;
  }
}

export function TeamCheckout({ order, available, busy, onVerify }: {
  order: Order; available: boolean; busy: boolean; onVerify: () => void;
}) {
  const waiting = order.status === "awaiting_payment";
  const link = order.checkout_flow !== "protocol" && available && waiting ? checkoutLink(order.checkout_url) : null;
  return (
    <Stack gap="sm">
      <div role="status" aria-live="polite">
        <Title order={4}>{STATUS_LABELS[order.status] ?? order.status}</Title>
        {link && <Text size="sm">请在官方结账页等待后台验证，并按页面提示付款。完成后回到这里查询订单状态。</Text>}
        {available && waiting && !link && <Text size="sm">
          服务商尚未返回可用的结账链接。{order.checkout_kind === "custom" && "如果官方结账页已经打开，可在原页面继续验证和付款。"}
        </Text>}
        {order.subscription?.active && order.subscription.expires_at && <Text size="sm">到期时间 {order.subscription.expires_at}</Text>}
      </div>
      {order.last_error && <Alert color="red" role="alert">{order.last_error}</Alert>}
      {!isSettled(order.status) && <Group>
        {link && <Button component="a" href={link} target="_blank" rel="noopener noreferrer">打开官方结账页</Button>}
        <Button type="button" variant="light" loading={busy} onClick={onVerify}>查询订单状态</Button>
      </Group>}
    </Stack>
  );
}
