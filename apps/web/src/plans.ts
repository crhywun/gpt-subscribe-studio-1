import type { Plan, TeamOrderTerms } from "./api/client";

export type Family = "plus" | "team";

export const FAMILIES: { id: Family; label: string; hint: string }[] = [
  { id: "plus", label: "Plus", hint: "官方 Plus" },
  { id: "team", label: "Team", hint: "团队工作区" },
];

export const PRO_TIERS: { id: Plan; label: string; hint: string }[] = [
  { id: "pro_lite", label: "Standard", hint: "$100" },
  { id: "pro", label: "More", hint: "$200" },
  { id: "pro_max", label: "Max", hint: "$500" },
];

export const REGIONS: { code: string; label: string }[] = [
  { code: "US", label: "美国" },
  { code: "PH", label: "菲律宾" },
  { code: "CL", label: "智利" },
  { code: "EG", label: "埃及" },
  { code: "JP", label: "日本" },
  { code: "GB", label: "英国" },
  { code: "TR", label: "土耳其" },
  { code: "BR", label: "巴西" },
  { code: "MX", label: "墨西哥" },
  { code: "IN", label: "印度" },
  { code: "ID", label: "印尼" },
  { code: "VN", label: "越南" },
  { code: "TH", label: "泰国" },
  { code: "MY", label: "马来西亚" },
  { code: "SG", label: "新加坡" },
  { code: "KR", label: "韩国" },
  { code: "AU", label: "澳大利亚" },
  { code: "CA", label: "加拿大" },
  { code: "DE", label: "德国" },
  { code: "NL", label: "荷兰" },
  { code: "PL", label: "波兰" },
  { code: "AR", label: "阿根廷" },
  { code: "SA", label: "沙特" },
  { code: "AE", label: "阿联酋" },
  { code: "ZA", label: "南非" },
];

export type TeamDraft = Omit<TeamOrderTerms, "plan" | "seat_quantity" | "promo_code"> & {
  seat_quantity: string;
  promo_code: string;
};

export const EMPTY_TEAM_DRAFT: TeamDraft = {
  workspace_name: "", seat_quantity: "5", price_interval: "month", billing_country: "", promo_code: "",
};

export function teamDraftFromInput(input: TeamOrderTerms): TeamDraft {
  return {
    workspace_name: input.workspace_name,
    seat_quantity: String(input.seat_quantity),
    price_interval: input.price_interval,
    billing_country: input.billing_country,
    promo_code: input.promo_code ?? "",
  };
}

export function teamOrderInput(draft: TeamDraft): TeamOrderTerms {
  const name = draft.workspace_name.trim();
  if (!name || Array.from(name).length > 100) throw new Error("请输入 1 至 100 个字符的工作区名称。");
  const seats = Number(draft.seat_quantity);
  if (!Number.isInteger(seats) || String(seats) !== draft.seat_quantity || seats < 1 || seats > 999) {
    throw new Error("席位数须为 1 至 999 的整数。");
  }
  if (draft.price_interval !== "month" && draft.price_interval !== "year") throw new Error("请选择月付或年付。");
  if (!REGIONS.some(({ code }) => code === draft.billing_country)) throw new Error("请选择账单国家/地区。");
  const promoCode = draft.promo_code.trim();
  if (Array.from(promoCode).length > 200) throw new Error("优惠码最多 200 个字符。");
  return {
    plan: "team", workspace_name: name, seat_quantity: seats,
    price_interval: draft.price_interval, billing_country: draft.billing_country,
    ...(promoCode ? { promo_code: promoCode } : {}),
  };
}

export function isProFamily(value: Plan): boolean {
  return value === "pro_lite" || value === "pro" || value === "pro_max";
}

export function familyOf(value: Plan): Family {
  return value === "team" ? "team" : "plus";
}

export function planLabel(value: string): string {
  const tier = PRO_TIERS.find((item) => item.id === value);
  if (tier) return `Pro ${tier.label}`;
  const family = FAMILIES.find((item) => item.id === value);
  return family ? family.label : value;
}

export function regionLabel(code: string): string {
  const region = REGIONS.find((item) => item.code === code);
  return region ? `${region.label} (${region.code})` : code;
}
