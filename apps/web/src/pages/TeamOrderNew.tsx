import { Alert, Button, Group, NativeSelect, Paper, Stack, Stepper, Text, TextInput, Title } from "@mantine/core";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";

import { createOrder, getOrder, getTeamBilling, getTeamOrderByKey, verifyOrder, type Order } from "../api/client";
import { isSettled, isTeamOrderStorageAvailable, readTeamOrderReference, storeTeamOrderReference, type TeamOrderReference } from "../api/history";
import { OrderSummary, STATUS_LABELS } from "../components/OrderSummary";
import { PlanPicker } from "../components/PlanPicker";
import { EMPTY_TEAM_DRAFT, teamDraftFromInput, teamOrderInput, type Family, type TeamDraft } from "../plans";

type Capability = { state: "checking" | "available" | "unavailable" } | { state: "error"; message: string };

interface Props {
  onRecord: (order: Order) => void;
  onPlan: (plan: Family) => void;
}

export function TeamOrderNew({ onRecord, onPlan }: Props) {
  const [restore, setRestore] = useState(readTeamOrderReference);
  const [attempt, setAttempt] = useState<TeamOrderReference | null>(restore);
  const [storageAvailable, setStorageAvailable] = useState(isTeamOrderStorageAvailable);
  const [draft, setDraft] = useState<TeamDraft>(() => restore?.draft ? teamDraftFromInput(restore.draft) : EMPTY_TEAM_DRAFT);
  const [order, setOrder] = useState<Order | null>(null);
  const [restoreNumber, setRestoreNumber] = useState(0);
  const [missing, setMissing] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const request = useRef<symbol | null>(null);
  const [capability, setCapability] = useState<Capability>({ state: "checking" });
  const [checkNumber, setCheckNumber] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    void getTeamBilling(controller.signal).then(({ available }) => {
      if (!controller.signal.aborted) setCapability({ state: available ? "available" : "unavailable" });
    }).catch((err: unknown) => {
      if (!controller.signal.aborted) setCapability({ state: "error", message: err instanceof Error ? err.message : "请求失败" });
    });
    return () => controller.abort();
  }, [checkNumber]);

  useEffect(() => () => { request.current = null; }, []);

  function recheck() {
    setCapability({ state: "checking" });
    setCheckNumber((previous) => previous + 1);
  }

  const rememberAttempt = useCallback((next: TeamOrderReference | null) => {
    setStorageAvailable(storeTeamOrderReference(next));
    setAttempt(next);
    setMissing(false);
  }, []);

  function reset() {
    request.current = null;
    rememberAttempt(null);
    setRestore(null);
    setDraft(EMPTY_TEAM_DRAFT);
    setOrder(null);
    setError("");
    setBusy(false);
    recheck();
  }

  function edit<K extends keyof TeamDraft>(field: K, value: TeamDraft[K]) {
    const normalized = field === "workspace_name" ? value.trim() : value;
    const changedAttempt = attempt?.draft && teamDraftFromInput(attempt.draft)[field] !== normalized;
    if (changedAttempt) rememberAttempt(null);
    setDraft((previous) => ({ ...previous, [field]: value }));
    setError("");
  }

  const updateOrder = useCallback(async (send: () => Promise<Order | undefined>, reference: TeamOrderReference) => {
    // A ref locks synchronously; reset/unmount invalidates even a late successful response.
    if (request.current) return;
    const token = Symbol();
    request.current = token;
    setBusy(true);
    setError("");
    try {
      const next = await send();
      if (request.current !== token) return;
      if (next === undefined && reference.draft) {
        setMissing(true);
        setRestore(null);
        return;
      }
      if (!next?.id || next.plan !== "team" || (reference.id && next.id !== reference.id)) {
        throw new Error("服务商返回的订单与当前 Team 订单不符。");
      }
      rememberAttempt({ id: next.id, key: reference.key });
      setOrder(next);
      setRestore(null);
      if (isSettled(next.status)) onRecord(next);
    } catch (err) {
      if (request.current === token) setError(err instanceof Error ? err.message : "Team 订单请求失败。");
    } finally {
      if (request.current === token) {
        request.current = null;
        setBusy(false);
      }
    }
  }, [onRecord, rememberAttempt]);

  useEffect(() => {
    if (!restore) return;
    const controller = new AbortController();
    const { signal } = controller;
    void updateOrder(() => restore.draft
      ? getTeamOrderByKey(restore.key, signal)
      : getOrder(restore.id, { idempotencyKey: restore.key, signal }), restore);
    const pending = request.current;
    return () => {
      controller.abort();
      if (request.current === pending) request.current = null;
    };
  }, [restore, restoreNumber, updateOrder]);

  function submit(event: FormEvent) {
    event.preventDefault();
    if (order || restore || request.current || capability.state !== "available") return;
    try {
      const input = teamOrderInput(draft);
      const sameTerms = attempt?.draft && JSON.stringify(attempt.draft) === JSON.stringify(input);
      const key = sameTerms ? attempt.key : crypto.randomUUID();
      const pending = { key, draft: input };
      rememberAttempt(pending);
      void updateOrder(() => createOrder(input, key), pending);
    } catch (err) {
      setError(err instanceof Error ? err.message : "创建 Team 订单失败。");
    }
  }

  const settled = order && isSettled(order.status);
  const configuring = !order && !restore;
  const step = settled ? 2 : configuring ? 0 : 1;
  return (
    <form onSubmit={submit} noValidate>
      <div className="order-layout">
        <Paper className="order-main" withBorder p="lg" radius="md">
          <Stepper active={step} size="sm" mb="lg" allowNextStepsSelect={false}>
            <Stepper.Step label="配置订单" description="工作区与席位" />
            <Stepper.Step label="官方结账" description="在服务商页面付款" />
            <Stepper.Step label="结果" description="工作区开通状态" />
          </Stepper>
          <Stack gap="md">
            {configuring && <>
              <PlanPicker plan="team" onPlan={onPlan} country={draft.billing_country}
                onCountry={(value) => edit("billing_country", value)} disabled={busy} />
              <TextInput label="工作区名称" description="最多 100 个字符" required disabled={busy}
                name="workspace_name" value={draft.workspace_name}
                onChange={(event) => edit("workspace_name", event.currentTarget.value)} />
              <TextInput label="席位数" description="可填写 1 至 999，实际可购席位以服务商报价为准。" required inputMode="numeric" disabled={busy}
                name="seat_quantity" value={draft.seat_quantity}
                onChange={(event) => edit("seat_quantity", event.currentTarget.value)} />
              <NativeSelect label="计费周期" name="price_interval" value={draft.price_interval} disabled={busy}
                data={[{ value: "month", label: "月付" }, { value: "year", label: "年付" }]}
                onChange={(event) => {
                  const value = event.currentTarget.value;
                  if (value === "month" || value === "year") edit("price_interval", value);
                }} />
            </>}
            {capability.state === "checking" && <Text size="sm" role="status">正在检查 Team 账单服务…</Text>}
            {(capability.state === "unavailable" || capability.state === "error") && (
              <Alert color={capability.state === "error" ? "red" : "yellow"} role="alert">
                {capability.state === "error"
                  ? `未能读取 Team 账单服务状态：${capability.message}`
                  : "当前环境尚未配置 Team 账单服务连接器。"}
                <Group mt="xs"><Button type="button" size="xs" variant="light" onClick={recheck}>重新检查连接</Button></Group>
              </Alert>
            )}
            {!storageAvailable && <Text size="sm" role="status">可在本页继续结账。刷新恢复需要可用的标签页存储。</Text>}
            {restore && <Text size="sm" role="status">{error ? "尚未恢复订单" : "正在恢复订单"} {restore.id}</Text>}
            {missing && <Text size="sm" role="status">尚未查到上次提交的订单。已恢复填写内容，可以重试。</Text>}
            {order && attempt && <TeamCheckout order={order} available={capability.state === "available"} busy={busy}
              onVerify={() => void updateOrder(() => verifyOrder(order.id, { idempotencyKey: attempt.key }), attempt)} />}
            {error && <Alert color="red" role="alert">{error}</Alert>}
            {restore && error && <Group>
              <Button type="button" variant="light" onClick={() => setRestoreNumber((n) => n + 1)}>重新读取订单</Button>
            </Group>}
            {configuring && capability.state === "available" && (
              <Group justify="flex-end"><Button type="submit" loading={busy}>{missing ? "重试创建订单" : "创建官方结账"}</Button></Group>
            )}
          </Stack>
        </Paper>
        <div className="order-side">
          <OrderSummary plan="team" country={draft.billing_country} teamDraft={restore?.id ? undefined : draft} order={order} />
          {attempt && <Button type="button" mt="xs" variant="subtle" onClick={reset}>{settled ? "再开通一单" : "重新开始"}</Button>}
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
  const link = available && waiting ? checkoutLink(order.checkout_url) : null;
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
