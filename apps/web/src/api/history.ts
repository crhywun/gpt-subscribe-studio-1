import type { CheckoutFlow, Order, TeamOrderTerms } from "./client";
import { teamDraftFromInput, teamOrderInput } from "../plans";

export interface HistoryRecord {
  id: string;
  plan: string;
  country: string;
  amount?: string | null;
  currency?: string | null;
  status: string;
  error?: string | null;
  at: number;
}

const KEY = "gss.history.v1";
const MAX = 50;
const TEAM_ORDER_KEY = "gss.team.order-id";

export type TeamOrderReference = (
  | { id: string; key?: string; draft?: never }
  | { id?: never; key: string; draft: TeamOrderTerms }
) & { flow?: CheckoutFlow };

let lastTeamReference: TeamOrderReference | null = null;
let teamStorageState: "available" | "read-error" | "write-error" = "available";

export function isTeamOrderStorageAvailable(): boolean {
  return teamStorageState === "available";
}

function parseTeamOrderReference(raw: string | null): TeamOrderReference | null {
  if (!raw) return null;
  if (!raw.startsWith("{")) return { id: raw }; // Earlier tabs stored just the order ID.
  try {
    const value = JSON.parse(raw);
    const key = typeof value?.key === "string" && value.key.trim() ? value.key : undefined;
    if (value?.flow != null && value.flow !== "protocol" && value.flow !== "connector") return null;
    const flow = value?.flow as CheckoutFlow | undefined;
    if (typeof value?.id === "string" && value.id) return { id: value.id, key, ...(flow ? { flow } : {}) };
    if (!key || value?.draft?.plan !== "team" || typeof value.draft.seat_quantity !== "number") return null;
    return { key, draft: teamOrderInput(teamDraftFromInput(value.draft)), ...(flow ? { flow } : {}) };
  } catch { return null; }
}

export function readTeamOrderReference(): TeamOrderReference | null {
  // A failed write or removal leaves a newer value (including null) in this document.
  if (teamStorageState === "write-error") return lastTeamReference;
  try {
    lastTeamReference = parseTeamOrderReference(sessionStorage.getItem(TEAM_ORDER_KEY));
    teamStorageState = "available";
  } catch {
    teamStorageState = "read-error";
  }
  return lastTeamReference;
}

export function storeTeamOrderReference(ref: TeamOrderReference | null): boolean {
  // Rebuild the whitelist even for runtime objects containing extra credential fields.
  const flow = ref?.flow ? { flow: ref.flow } : {};
  const record = ref?.draft
    ? { key: ref.key, draft: teamOrderInput(teamDraftFromInput(ref.draft)), ...flow }
    : ref && { id: ref.id, key: ref.key, ...flow };
  lastTeamReference = record;
  try {
    if (record === null) sessionStorage.removeItem(TEAM_ORDER_KEY);
    else sessionStorage.setItem(TEAM_ORDER_KEY, JSON.stringify(record));
    teamStorageState = "available";
  } catch {
    teamStorageState = "write-error";
  }
  return isTeamOrderStorageAvailable();
}

export const SUCCESS_STATUSES = ["delivered", "active"];
export const FAILED_STATUSES = ["failed", "rejected"];

export function isSettled(status: string): boolean {
  return SUCCESS_STATUSES.includes(status) || FAILED_STATUSES.includes(status);
}

// 改名前的旧键，只读一次用来保留已有的开通记录。
const LEGACY_KEY = "dcp.history.v1";

export function normalizeHistoryError(error: string | null | undefined): string | null | undefined {
  if (typeof error !== "string") return error;
  const marker = "ChatGPT 未批准这次支付（blocked）。";
  const start = error.indexOf(marker);
  if (start < 0) return error;
  const suffix = error.slice(start + marker.length);
  if (!suffix.startsWith("不是发卡行拒卡。") && !suffix.startsWith("不是发卡行拒卡，是账号/地区风控。")) return error;
  // Replace only the known application-generated legacy explanation, not upstream details.
  const reason = error.slice(0, start).trim().replace(/[。\s]+$/, "");
  return reason
    ? `ChatGPT 未批准本次结账（blocked）。上游信息：${reason}。尚未确认扣款，请先核对账单。`
    : "ChatGPT 未批准本次结账（blocked），上游未提供明确原因。尚未确认扣款，请先核对账单。";
}

export function loadHistory(): HistoryRecord[] {
  try {
    const parsed = JSON.parse(localStorage.getItem(KEY) ?? localStorage.getItem(LEGACY_KEY) ?? "[]");
    if (!Array.isArray(parsed)) return [];
    const normalized = (parsed as HistoryRecord[]).map((item) => ({ ...item, error: normalizeHistoryError(item.error) }));
    if (normalized.some((item, i) => item.error !== parsed[i].error)) {
      try { localStorage.setItem(KEY, JSON.stringify(normalized)); } catch { /* display normalized data even when storage is full */ }
    }
    return normalized;
  } catch {
    return [];
  }
}

export function recordOrder(order: Order): HistoryRecord[] {
  const next: HistoryRecord = {
    id: order.id,
    plan: order.plan,
    country: order.billing_country,
    amount: order.amount,
    currency: order.currency,
    status: order.status,
    error: normalizeHistoryError(order.last_error),
    at: Date.now(),
  };
  const list = [next, ...loadHistory().filter((item) => item.id !== order.id)].slice(0, MAX);
  try {
    localStorage.setItem(KEY, JSON.stringify(list));
  } catch {
    /* storage unavailable: records stay in memory only */
  }
  return list;
}
