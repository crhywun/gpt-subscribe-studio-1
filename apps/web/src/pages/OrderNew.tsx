import { Alert, Button, Group, Paper, Select, Stack, Stepper, Text } from "@mantine/core";
import { IconAlertCircle } from "@tabler/icons-react";
import { useEffect, useRef, useState } from "react";

import {
  createOrder,
  checkPromoEligibility,
  getOrder,
  verifyOrder,
  type Order,
  type PromoEligibility,
  type ProtocolPayResult,
} from "../api/client";
import { SUCCESS_STATUSES, isSettled, readTeamOrderReference } from "../api/history";
import { subscribeOrderUpdates, type OrderUpdateEvent } from "../api/events";
import { loadStripe } from "../card-payment/CardFields";
import { OrderSummary } from "../components/OrderSummary";
import { PlanPicker } from "../components/PlanPicker";
import { ResultPanel } from "../components/ResultPanel";
import { SessionField } from "../components/SessionField";
import { ProtocolPayPanel } from "../components/ProtocolPayPanel";
import type { Family } from "../plans";
import { TeamOrderNew } from "./TeamOrderNew";

interface Props {
  onRecord: (order: Order) => void;
}

export function OrderNew({ onRecord }: Props) {
  const [plan, setPlan] = useState<Family>(() => readTeamOrderReference() ? "team" : "plus");
  return plan === "team"
    ? <TeamOrderNew onRecord={onRecord} onPlan={setPlan} />
    : <PlusOrderNew onRecord={onRecord} onPlan={setPlan} />;
}

function PlusOrderNew({ onRecord, onPlan }: Props & { onPlan: (plan: Family) => void }) {
  const plan = "plus";
  const [country, setCountry] = useState("");
  const [session, setSession] = useState("");
  const [sessionLoginId, setSessionLoginId] = useState("");
  const [order, setOrder] = useState<Order | null>(null);
  const currentOrderId = useRef<string | null>(null);
  currentOrderId.current = order?.id || null;
  const [result, setResult] = useState<Order | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [promo, setPromo] = useState<PromoEligibility | null>(null);
  const [promoCampaignId, setPromoCampaignId] = useState("");
  const [promoBusy, setPromoBusy] = useState(false);
  const [promoError, setPromoError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [protocolBusy, setProtocolBusy] = useState(false);
  const [protocolResult, setProtocolResult] = useState<ProtocolPayResult | null>(null);
  const protocolResumeAllowed = protocolResult?.state === "pending" && protocolResult.resume_allowed === true
    && (protocolResult.stage === "setup" || protocolResult.stage === "payment");
  // 统一走服务端协议支付，不再提供浏览器输入框模式。
  const payMode = "protocol" as const;
  const step = result ? 2 : order ? 1 : 0;

  function finish(next: Order) {
    setResult(next);
    onRecord(next);
  }

  function reset() {
    if (busy || protocolBusy) return;
    setOrder(null);
    setResult(null);
    setSession("");
    setSessionLoginId("");
    setError(null);
    setPromo(null);
    setPromoCampaignId("");
    setPromoError(null);
    setProtocolBusy(false);
    setProtocolResult(null);
    const url = new URL(window.location.href);
    url.searchParams.delete("setup_order");
    window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
  }

  // 用 SSE 实时订阅订单状态，替代轮询
  useEffect(() => {
    if (!result || isSettled(result.status)) return;
    
    const id = result.id;
    console.log(`[订单 ${id}] 开始 SSE 订阅`);
    
    const unsubscribe = subscribeOrderUpdates(id, async (event: OrderUpdateEvent) => {
      console.log(`[订单 ${id}] SSE 更新:`, event);
      
      // 收到状态更新后，重新获取完整订单数据
      try {
        const next = await getOrder(id);
        setResult(next);
        if (isSettled(next.status)) {
          onRecord(next);
          console.log(`[订单 ${id}] 已结算，停止订阅`);
        }
      } catch (err) {
        console.error(`[订单 ${id}] 获取最新状态失败:`, err);
      }
    });
    
    return () => {
      console.log(`[订单 ${id}] 取消 SSE 订阅`);
      unsubscribe();
    };
  }, [result, onRecord]);

  // 3DS2（use_stripe_sdk）没有跳转链接：用 PaymentIntent 的 client_secret 让 Stripe.js 弹出验证窗口，
  // 验证结束后反复查询订阅状态，直到生效或超时。
  const handledSecret = useRef("");
  useEffect(() => {
    const secret = result?.next_action?.client_secret;
    if (!result || result.status !== "requires_action" || !secret || !result.publishable_key) return;
    if (handledSecret.current === secret) return;
    handledSecret.current = secret;
    const id = result.id;
    const key = result.publishable_key;
    void (async () => {
      try {
        await loadStripe("basil");
        if (!window.Stripe) throw new Error("Stripe.js 不可用");
        const stripe = window.Stripe(key);
        if (!stripe.handleNextAction) throw new Error("Stripe.js 未提供验证方法，请打开官方结账页完成验证");
        const outcome = await stripe.handleNextAction({ clientSecret: secret });
        if (outcome?.error) throw new Error(outcome.error.message || "3DS 验证失败");
        // 3DS 验证通过即视为扣款成功：直接按已支付交付，订阅查询只作附带信息。
        const paid = outcome?.paymentIntent?.status === "succeeded";
        let latest = await verifyOrder(id, paid);
        for (let i = 0; i < 10 && !isSettled(latest.status) && !paid && !latest.subscription?.active; i += 1) {
          setResult(latest);
          await new Promise((resolve) => window.setTimeout(resolve, 3000));
          latest = await verifyOrder(id);
        }
        setResult(latest);
        if (isSettled(latest.status)) onRecord(latest);
      } catch (err) {
        handledSecret.current = "";
        const message = err instanceof Error ? err.message : "3DS 验证失败";
        // Keep the same secret marked as handled; retry requires a new action, not a render loop.
        handledSecret.current = secret;
        setResult((prev) => (prev ? { ...prev, last_error: `${message}；可打开官方结账页完成验证后查询。` } : prev));
      }
    })();
  }, [result, onRecord]);

  // 支付已提交但订阅还没确认（verifying）：自动重查，避免页面一直转圈。
  const verifyingId = result && result.checkout_kind !== "hosted" && result.status === "verifying" ? result.id : "";
  useEffect(() => {
    if (!verifyingId) return;
    let stopped = false;
    void (async () => {
      for (let i = 0; i < 15 && !stopped; i += 1) {
        await new Promise((resolve) => window.setTimeout(resolve, 4000));
        if (stopped) return;
        try {
          const latest = await verifyOrder(verifyingId);
          if (stopped) return;
          setResult(latest);
          if (isSettled(latest.status)) {
            onRecord(latest);
            return;
          }
        } catch {
          /* keep retrying */
        }
      }
    })();
    return () => {
      stopped = true;
    };
  }, [verifyingId, onRecord]);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (busy || protocolBusy || order?.plan === "plus") return;
    setError(null);
    setBusy(true);
    try {
      if (!order) {
        if (!session.trim()) {
          setError("请粘贴 ChatGPT session。");
          return;
        }
        if (!country) {
          setError("请先选择创建结账的地区。");
          return;
        }
        const created = await createOrder({
          plan,
          billing_country: country,
          session,
          session_login_id: sessionLoginId || undefined,
          promo_campaign_id: promoCampaignId,
        });
        if (created.plan !== plan) throw new Error("返回的订单套餐与所选套餐不符。");
        setOrder(created);
        setSession("");
        setSessionLoginId("");
        return;
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "开通失败");
    } finally {
      setBusy(false);
    }
  }

  const errorAlert = error && step < 2 ? (
    <Alert mt="md" color="red" variant="light" icon={<IconAlertCircle size={18} />} role="alert">
      {error}
    </Alert>
  ) : null;
  // 全协议模式的出口：账单国决定，后端会自动把网关地区换成该国家
  const protocolExit = (order?.billing?.country || order?.billing_country || country || "").toUpperCase() || undefined;
  // 全协议模式在 step 1 由 ProtocolPayPanel 自带按钮，底部不再重复一个「确认支付」
  // 只有「协议模式 + 已建单」才由面板自带按钮；未建单时仍需要底部「生成结账」按钮
  const protocolStep = payMode === "protocol" && step === 1 && Boolean(order);
  const primaryAction = step < 2 && !protocolStep ? (
    <Group mt="md" justify="flex-end">
      <Button type="submit" size="md" loading={busy}
        disabled={Boolean(order)}>
        {order ? "确认支付" : "创建结账"}
      </Button>
    </Group>
  ) : null;
  return (
    <form onSubmit={submit}>
      <div className={`order-layout${step === 1 && order && payMode === "protocol" ? " order-layout--split" : ""}`}>
        <Paper className="order-main" withBorder p="lg" radius="md">
          <Stepper active={step} size="sm" mb="lg" allowNextStepsSelect={false}>
            <Stepper.Step label="配置订单" description="session、套餐、地区" />
            <Stepper.Step label="协议支付" description="卡号与账单地址" />
            <Stepper.Step label="结果" description="成功或失败" />
          </Stepper>

          {step === 0 && (
            <Stack gap="lg">
              <PlanPicker
                plan={plan} onPlan={onPlan}
                country={country}
                onCountry={setCountry}
                disabled={busy}
              />
              <SessionField value={session} country={country} disabled={busy}
                onChange={(value) => {
                  setSession(value);
                  setSessionLoginId("");
                  setPromo(null);
                  setPromoCampaignId("");
                  setPromoError(null);
                }}
                onLoginSession={(value, id, region) => {
                  setSession(value);
                  setSessionLoginId(id);
                  setCountry(region);
                  setPromo(null);
                  setPromoCampaignId("");
                  setPromoError(null);
                }} />
              {plan === "plus" && (
                <Paper withBorder p="md" radius="md">
                  <Stack gap="sm">
                    <Group justify="space-between" align="center">
                      <Text fw={600}>Plus 优惠资格</Text>
                      <Button
                        type="button"
                        variant="light"
                        size="xs"
                        loading={promoBusy}
                        disabled={busy || !session.trim()}
                        onClick={async () => {
                          setPromoBusy(true);
                          setPromoError(null);
                          try {
                            const result = await checkPromoEligibility(session.trim());
                            setPromo(result);
                            setPromoCampaignId("");
                          } catch (err) {
                            setPromo(null);
                            setPromoCampaignId("");
                            setPromoError(err instanceof Error ? err.message : "优惠资格查询失败");
                          } finally {
                            setPromoBusy(false);
                          }
                        }}
                      >
                        检测资格
                      </Button>
                    </Group>
                    {promoError && <Alert color="red">{promoError}</Alert>}
                    {promo && promo.campaigns.length > 0 && (
                      <Select
                        label="选择优惠"
                        description="按账号资格返回；默认不使用，选中后创建结账时提交对应 campaign id。"
                        value={promoCampaignId || ""}
                        onChange={(value) => setPromoCampaignId(value ?? "")}
                        data={[
                          { value: "", label: "不使用优惠（正价结账）" },
                          ...promo.campaigns.map((item) => ({
                            value: item.campaign_id,
                            label: `${item.discount_percentage ?? 0}% off · ${item.duration_num_periods ?? "?"} ${item.duration_period ?? "month"} · ${item.title ?? item.campaign_id}`,
                          })),
                        ]}
                      />
                    )}
                    {promo?.applied_promo && (
                      <Alert color="blue" variant="light">
                        账号当前已用优惠：{promo.applied_promo.promo_campaign_id}
                        {promo.applied_promo.discount_percentage != null
                          ? ` · ${promo.applied_promo.discount_percentage}% · ${promo.applied_promo.duration_num_periods ?? "?"} 期`
                          : ""}
                      </Alert>
                    )}
                    {promo && promo.campaigns.length === 0 && (
                      <Text size="sm" c="dimmed">
                        当前账号没有可用优惠{typeof promo.default_offer_id === "string" && promo.default_offer_id ? `（默认套餐 ${promo.default_offer_id}）` : ""}，将按正价结账。
                      </Text>
                    )}
                    {!promo && !promoError && (
                      <Text size="xs" c="dimmed">检测会通过服务端配置的代理读取账号活动；不会创建结账。</Text>
                    )}
                  </Stack>
                </Paper>
              )}
              <Text size="xs" c="dimmed">
                协议模式：沿用当前 Session 与订单 checkout，核算税费并核对已确认报价，再创建 confirmation_tokens（CToken）、完成 ChatGPT confirm（商户确认）与 PaymentIntent confirm / SetupIntent confirm，最后通过 GET checkout 核对 complete / paid 或 no_payment_required 并查询订阅。
              </Text>
            </Stack>
          )}

          {step === 2 && result && <ResultPanel order={result} protocolOnly={result.plan === "plus"} onReset={reset} />}

          {errorAlert}
          {primaryAction}
        </Paper>

        {step === 1 && order?.plan === "plus" && payMode === "protocol" && (
          <div className="order-payment">
            <Stack gap="md">
              <ProtocolPayPanel
                key={order.id}
                orderId={order.id}
                bindBeforePay
                submissionDisabled={isSettled(order.status) || order.status === "refunded"
                  || (order.status !== "awaiting_payment" && !protocolResumeAllowed)}
                sessionEmail={order.session_email}
                country={order.billing_country || country}
                amount={order.amount}
                currency={order.currency}
                quotationError={order.quote_error}
                exitLabel={protocolExit}
                checkoutUrl={order.checkout_url}
                disabled={busy}
                onBusyChange={setProtocolBusy}
                onDone={(out) => {
                  const latest = out.order;
                  if (!latest || latest.plan !== "plus" || latest.checkout_flow !== "protocol" || latest.id !== currentOrderId.current) return;
                  setProtocolResult(out);
                  setOrder((current) => current?.id === latest.id ? latest : current);
                  if (latest.subscription?.active || SUCCESS_STATUSES.includes(latest.status)) finish(latest);
                }}
              />
            </Stack>
          </div>
        )}

        <div className="order-side">
          <OrderSummary plan={plan} country={country} order={order} />
          {order && step < 2 && (
            <Stack gap="xs" mt="xs">
              <Text size="xs" c="dimmed">想改套餐或地区？点击「重新开始」。</Text>
              <Button type="button" variant="subtle" disabled={busy || protocolBusy} onClick={reset}>重新开始</Button>
            </Stack>
          )}
        </div>
      </div>
    </form>
  );
}
