import { Badge, Divider, Group, Paper, Stack, Text, Title } from "@mantine/core";

import { formatAmount, type Order, type Plan } from "../api/client";
import { FAILED_STATUSES, SUCCESS_STATUSES } from "../api/history";
import { planLabel, regionLabel, type TeamDraft } from "../plans";

export const STATUS_LABELS: Record<string, string> = {
  created: "已创建",
  pending_checkout: "正在生成结账",
  awaiting_payment: "等待支付",
  paying: "支付中",
  processing: "正在处理付款",
  requires_action: "需要支付验证",
  unknown: "状态待确认",
  verifying: "正在确认订阅",
  active: "订阅已生效",
  delivered: "已开通",
  rejected: "已拒绝",
  failed: "失败",
};

export function statusColor(status: string): string {
  if (SUCCESS_STATUSES.includes(status)) return "green";
  if (FAILED_STATUSES.includes(status)) return "red";
  return "yellow";
}

interface Props {
  plan: Plan;
  country: string;
  order: Order | null;
  teamDraft?: TeamDraft;
}

export function OrderSummary({ plan, country, order, teamDraft }: Props) {
  const due = order ? formatAmount(order.amount, order.currency) : null;
  const selectedCountry = order?.billing_country || country;
  const team = order ?? teamDraft;
  const interval = team?.price_interval;
  const quote = plan === "team" ? order?.team_quote : null;
  return (
    <Paper withBorder p="lg" radius="md">
      <Stack gap="sm">
        <Group justify="space-between" align="center">
          <Title order={5}>订单摘要</Title>
          {order && (
            <Badge color={statusColor(order.status)} variant="light">
              {STATUS_LABELS[order.status] ?? order.status}
            </Badge>
          )}
        </Group>
        <Divider />
        <Row label="套餐" value={planLabel(order?.plan ?? plan)} />
        <Row label={plan === "team" ? "账单国家/地区" : "地区"} value={selectedCountry ? regionLabel(selectedCountry) : "未选择"} muted={!selectedCountry} />
        {plan === "team" && <>
          {order?.session_email && <Row label="账户邮箱" value={order.session_email} />}
          <Row label="工作区名称" value={team?.workspace_name?.trim() || "—"} />
          <Row label="席位数" value={String(team?.seat_quantity || "—")} />
          <Row label="计费周期" value={interval === "month" ? "月付" : interval === "year" ? "年付" : "—"} />
        </>}
        <Divider />
        {quote && <>
          <Row label="小计" value={formatAmount(quote.subtotal, order?.currency) ?? "—"} />
          <Row label="优惠金额" value={formatAmount(quote.discount, order?.currency) ?? "—"} />
          {quote.percent_off != null && <Row label="优惠比例" value={`${quote.percent_off}%`} />}
          {quote.duration_months != null && <Row label="优惠期限" value={`${quote.duration_months} 个月`} />}
          {quote.max_discounted_seats != null && <Row label="优惠席位上限" value={`${quote.max_discounted_seats} 个席位`} />}
          <Row label="额外税费" value={formatAmount(quote.tax_exclusive, order?.currency) ?? "—"} />
          <Row label="余额抵扣" value={formatAmount(quote.applied_balance, order?.currency) ?? "—"} />
        </>}
        <Group justify="space-between" align="baseline">
          <Text size="sm" c="dimmed">
            应付金额
          </Text>
          {due ? (
            <Text fw={700} size="xl">
              {due}
            </Text>
          ) : (
            <Text size="sm" c="dimmed" ta="right">
              {plan === "team"
                 ? order ? order.checkout_flow === "protocol" ? "尚未取得报价" : "以官方结账页报价为准" : "创建订单后显示实时报价"
                 : order ? "未从结账拿到金额" : "创建结账后显示"}
            </Text>
          )}
        </Group>
        {order?.quote_error && (
          <Text size="xs" c="orange">{order.quote_error}</Text>
        )}
        {order && (
          <Text size="xs" c="dimmed" style={{ wordBreak: "break-all" }}>
            订单 {order.id}
          </Text>
        )}
      </Stack>
    </Paper>
  );
}

function Row({ label, value, muted }: { label: string; value: string; muted?: boolean }) {
  return (
    <Group justify="space-between" wrap="nowrap">
      <Text size="sm" c="dimmed" style={{ flexShrink: 0 }}>
        {label}
      </Text>
      <Text size="sm" fw={500} ta="right" style={{ overflowWrap: "anywhere" }} c={muted ? "dimmed" : undefined}>
        {value}
      </Text>
    </Group>
  );
}
