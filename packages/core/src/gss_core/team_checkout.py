"""Team custom checkout invariants from the 2026-11-21/22 captures.

New capture SHA256 7396c87ed47e4bae7b239e7fa30eaf1e0d056dc368c22434a397871ad10b754d:
182 create, 333 update (one standard seat, same promo), 465 app confirm.
Old capture SHA256 0602092da4f67f82ba11fc071943e2412e89977c1c7401b7ab1299d8e9b51282:
958 token, 974 app confirm, 977 PI confirm, 986 success loader.
Both captures use oaics_ custom sessions. No cs_ conversion endpoint is inferred.
Only schemas/invariants are retained here, with no captured credentials.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from gss_contracts.errors import DomainError, ErrorCode


TEAM_PLAN = "chatgptteamplan"


def invalid(message: str) -> DomainError:
    return DomainError(ErrorCode.CHECKOUT_UPSTREAM_ERROR, message)


def team_seats(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError("Team 席位必须是整数")
    if isinstance(value, str) and not re.fullmatch(r"[0-9]+", value):
        raise ValueError("Team 席位必须是整数")
    seats = int(value)
    if seats < 1 or seats > 999:
        raise ValueError("Team 席位须为 1 至 999，且满足当前结账的席位限制")
    return seats


def team_terms(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise invalid("缺少 Team 订单条款")
    result = {key: value.get(key) for key in (
        "workspace_name", "seat_quantity", "price_interval", "billing_country")}
    if not isinstance(result["workspace_name"], str) or not result["workspace_name"].strip():
        raise invalid("Team 工作区名称为空")
    try:
        result["seat_quantity"] = team_seats(result["seat_quantity"])
    except ValueError as exc:
        raise invalid(str(exc)) from exc
    if result["price_interval"] not in {"month", "year"}:
        raise invalid("Team 账单周期须为 month 或 year")
    country = result["billing_country"]
    if not isinstance(country, str) or not re.fullmatch(r"[A-Za-z]{2}", country):
        raise invalid("Team 账单国家格式错误")
    result["billing_country"] = country.upper()
    code = value.get("promo_code")
    if code is not None:
        if not isinstance(code, str):
            raise invalid("Team 优惠码须为文本")
        if code:
            result["promo_code"] = code
    return result


def account_ids(payload: Any) -> list[str]:
    accounts = payload.get("accounts") if isinstance(payload, dict) else None
    if not isinstance(accounts, dict):
        raise invalid("Team 建单前账号集合未核实")
    found = set()
    for key, item in accounts.items():
        if not isinstance(item, dict) or not isinstance(item.get("account"), dict):
            raise invalid("Team 账号集合格式未核实")
        account = str(item["account"].get("account_id") or "")
        if not account or (key != "default" and key != account):
            raise invalid("Team 账号集合 ID 不一致")
        found.add(account)
    if not found:
        raise invalid("Team 建单前账号集合为空")
    return sorted(found)


def workspace_from_return(value: str, *, checkout_id: str, processor: str,
                          account_id: str, existing_account_ids: list[str]) -> str:
    parts = urlsplit(str(value or ""))
    if (parts.scheme != "https" or parts.netloc != "chatgpt.com"
            or parts.path != "/payments/success-team" or parts.fragment):
        raise invalid("Team 返回地址尚未绑定当前商户工作区")
    query = parse_qs(parts.query, keep_blank_values=True)
    if (query.get("stripe_session_id") != [checkout_id]
            or query.get("processor_entity") != [processor]
            or len(query.get("account_id", [])) != 1):
        raise invalid("Team 返回地址与本单结账不匹配")
    workspace = query["account_id"][0]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", workspace):
        raise invalid("Team 返回地址缺少工作区 ID")
    if not account_id or account_id not in existing_account_ids:
        raise invalid("Team 建单前购买账号未核实")
    if workspace == account_id or workspace in existing_account_ids:
        raise invalid("Team 返回地址指向已有工作区")
    return workspace


def verify_return(checkout_id: str, processor: str, workspace: str) -> str:
    return "https://chatgpt.com/checkout/verify?" + urlencode({
        "stripe_session_id": checkout_id, "processor_entity": processor,
        "source": "chatgpt_web_merged", "account_id": workspace,
    })


def validate_checkout(payload: Any, *, checkout_id: str, publishable_key: str,
                      processor: str, account_id: str, currency: str,
                      terms: dict, binding: dict, check_terms: bool = True,
                      billing_country: str = "") -> dict:
    """Validate the complete producer object, never a recursively found ID/total."""
    if not isinstance(payload, dict) or payload.get("checkout_session_id") != checkout_id:
        raise invalid("Team 结账 ID 与本单不匹配")
    if payload.get("plan_name") != TEAM_PLAN or payload.get("checkout_ui_mode") != "custom":
        raise invalid("Team 结账计划或模式不匹配")
    if payload.get("publishable_key") != publishable_key or payload.get("processor_entity") != processor:
        raise invalid("Team 结账商户不匹配")
    if payload.get("account_id") and payload["account_id"] != account_id:
        raise invalid("Team 购买账号不匹配")
    if binding.get("checkout_id") != checkout_id or binding.get("account_id") != account_id:
        raise invalid("Team 建单证据与本单不匹配")
    if binding.get("terms") != terms:
        raise invalid("Team 条款与建单证据不匹配")
    before = binding.get("existing_account_ids")
    if not isinstance(before, list) or not all(isinstance(v, str) and v for v in before):
        raise invalid("Team 建单前账号集合缺失")
    workspace = workspace_from_return(str(payload.get("confirm_return_url") or ""),
        checkout_id=checkout_id, processor=processor, account_id=account_id,
        existing_account_ids=before)
    if binding.get("workspace_id") and binding["workspace_id"] != workspace:
        raise invalid("Team 本单工作区发生变化")
    business = payload.get("business_checkout_context")
    if (not isinstance(business, dict) or business.get("workspace_name") != terms["workspace_name"]
            or business.get("existing_workspace_id")):
        raise invalid("Team 新工作区名称或创建类型不匹配")
    state = payload.get("checkout_state")
    details = payload.get("billing_details")
    if not isinstance(state, dict) or state.get("id") != checkout_id or not isinstance(details, dict):
        raise invalid("Team 报价缺少匹配的结账状态")
    currencies = [state.get("currency"), details.get("currency")]
    if payload.get("currency") is not None:
        currencies.append(payload["currency"])
    if any(not isinstance(v, str) or v.upper() != currency.upper() for v in currencies):
        raise invalid("Team 报价币种与本单不一致")
    # The capture changes EG to the explicitly supplied US card billing address
    # during taxes while retaining EGP pricing. Accept only those bound countries.
    if str(details.get("country") or "").upper() not in {terms["billing_country"], billing_country.upper()}:
        raise invalid("Team 结账国家与条款或本次账单地址不一致")
    total = state.get("total")
    total = total.get("total") if isinstance(total, dict) else None
    if isinstance(total, dict) and total.get("currency") is not None and str(total["currency"]).upper() != currency.upper():
        raise invalid("Team 最终应付金额币种不一致")
    minor = total.get("minorUnitsAmount") if isinstance(total, dict) else None
    if isinstance(minor, bool) or not isinstance(minor, int) or minor < 0:
        raise invalid("Team 最终应付金额未核实")
    items = state.get("lineItems")
    if not isinstance(items, list) or not items:
        raise invalid("Team 报价缺少席位条目")
    seats = 0
    for item in items:
        if not isinstance(item, dict):
            raise invalid("Team 席位条目格式错误")
        quantity = item.get("quantity")
        recurring = item.get("recurring")
        if (isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0
                or not isinstance(recurring, dict) or recurring.get("interval") not in {"month", "year"}
                or (check_terms and recurring.get("interval") != terms["price_interval"])
                or item.get("lineRole") != "recurring"
                or (item.get("seatType") != "default" and quantity != 0)):
            raise invalid("Team 席位类型或周期与条款不一致")
        if item.get("seatType") == "default":
            seats += quantity
    if check_terms and seats != terms["seat_quantity"]:
        raise invalid("Team 席位数量与条款不一致")
    for key, bound in (("business_minimum_seats", "min"), ("business_maximum_seats", "max")):
        limit = payload.get(key)
        if check_terms and limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int):
                raise invalid("Team 席位限制格式错误")
            if (bound == "min" and terms["seat_quantity"] < limit) or (bound == "max" and terms["seat_quantity"] > limit):
                raise invalid("Team 请求席位超出本单上游限制")
    allowed = payload.get("allowed_billing_intervals")
    if allowed is not None and (not isinstance(allowed, list) or terms["price_interval"] not in allowed):
        raise invalid("Team 当前结账未开放请求周期")
    if payload.get("promo_code") is not None and payload["promo_code"] != terms.get("promo_code", ""):
        raise invalid("Team 优惠码与条款不一致")
    return {"amount_minor": minor, "currency": currency.upper(),
            "seat_quantity": seats, "price_interval": terms["price_interval"], "workspace_id": workspace}


def active_workspace(payload: Any, *, workspace_id: str, terms: dict) -> bool:
    """Only the exact newly allocated workspace can satisfy a Team delivery."""
    accounts = payload.get("accounts") if isinstance(payload, dict) else None
    item = accounts.get(workspace_id) if isinstance(accounts, dict) else None
    if not isinstance(item, dict):
        return False
    account = item.get("account")
    entitlement = item.get("entitlement")
    if not isinstance(account, dict) or not isinstance(entitlement, dict):
        return False
    if any(source.get("is_active") is False or source.get("has_active_subscription") is False
           or source.get("is_delinquent") is True or source.get("is_deactivated") is True
           for source in (item, account, entitlement)):
        return False
    return (account.get("account_id") == workspace_id
        and account.get("name") == terms["workspace_name"]
        and account.get("plan_type") in {"team", "business", TEAM_PLAN}
        and account.get("is_deactivated") is not True
        and entitlement.get("subscription_plan") in {"team", "business", TEAM_PLAN}
        and entitlement.get("has_active_subscription") is True
        and entitlement.get("is_delinquent") is not True
        and account.get("is_delinquent") is not True)
