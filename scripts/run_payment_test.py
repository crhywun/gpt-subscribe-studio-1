#!/usr/bin/env python3
"""支付测试：本地 Session × 3 张历史卡，收集每个环节的错误类型。

流程：把本地 Session 上传到服务器 API（只在内存中传递，不落盘），
用 3 张卡各建一单、走 pay-protocol 全链，记录 state/decline_code/error code。
卡池固定取 runtime/cards/parsed.json 中最近使用过的 3 张（bulk 前三条）。
"""
from __future__ import annotations
import json
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tax_free_billing import random_tax_free_billing  # noqa: E402

API = "http://127.0.0.1:18120"
ORIGIN = "https://plus.jsontrade.com"
CARDHOLDER = "FIXTURE HOLDER"
SESSION_DIR = Path("/opt/gss/test-sessions")   # 本地上传的 5 个 session.json
CARD_SOURCE = Path("/opt/gss/test-cards/parsed.json")
RESULTS_PATH = Path("/opt/gss/test-cards/payment-test-results.json")


def mask(n: str) -> str:
    return n[:6] + "****" + n[-4:] if len(n) >= 10 else n


def load_sessions() -> list[dict]:
    out = []
    for path in sorted(SESSION_DIR.glob("*.session.json")):
        raw = json.loads(path.read_text())
        if isinstance(raw, dict):
            out.append({"tag": path.stem, "session": json.dumps(raw, ensure_ascii=False)})
    return out


def load_cards() -> list[dict]:
    data = json.loads(CARD_SOURCE.read_text())
    cards = data.get("all") or []
    return cards[:3]


def main() -> None:
    auth = json.loads(Path("/opt/gss/config/container-auth.json").read_text())
    sessions = load_sessions()
    cards = load_cards()
    print(f"sessions={len(sessions)} cards={len(cards)}")
    results = []
    with httpx.Client(base_url=API, timeout=400, follow_redirects=False) as c:
        r = c.post("/login", data={"password": auth["password"]}, headers={"Origin": ORIGIN})
        ck = {"Origin": ORIGIN,
              "Cookie": "__Host-gss_session=" + (r.cookies.get("__Host-gss_session") or "")}
        assert r.status_code == 303, r.status_code
        for idx, card in enumerate(cards):
            session = sessions[idx % len(sessions)]
            tag = f"[card{idx+1} {mask(card['number'])} × {session['tag']}]"
            body_card = {"number": card["number"], "exp_month": str(card.get("exp_month", "")),
                         "exp_year": str(card.get("exp_year", "")), "cvc": str(card.get("cvc", ""))}
            entry = {"card": mask(card["number"]), "session": session["tag"], "steps": []}
            try:
                r = c.post("/api/orders", headers=ck, json={
                    "plan": "plus", "billing_country": "US", "session": session["session"],
                    "mode": {"account_source": "customer_session", "card_source": "customer",
                             "billing_mode": "standard", "risk_acknowledged": False}})
                entry["steps"].append({"step": "create_order", "status": r.status_code,
                                       "error": r.json().get("detail") if r.status_code != 201 else None})
                if r.status_code != 201:
                    results.append(entry); print(tag, "建单失败", r.status_code, r.text[:120]); continue
                oid = r.json()["id"]
                entry["order_id"] = oid
                d = c.get("/api/orders/" + oid, headers=ck).json()
                billing = random_tax_free_billing(email=d.get("session_email") or "billing@example.com",
                                                  name=CARDHOLDER)
                pay = None
                for attempt in range(2):
                    body = {"card": body_card, "billing": billing}
                    if d.get("amount") is not None and d.get("currency"):
                        # 报价确认保护：第一次必须带建单时读到的金额/币种
                        body["expected_amount"] = str(d["amount"])
                        body["expected_currency"] = d["currency"]
                    r = c.post(f"/api/orders/{oid}/pay-protocol", headers=ck, json=body)
                    if r.status_code == 200:
                        break
                    entry["steps"].append({"step": f"pay_attempt{attempt+1}", "status": r.status_code,
                                           "error": r.text[:200]})
                    time.sleep(4)
                    r2 = c.post("/api/orders", headers=ck, json={
                        "plan": "plus", "billing_country": "US", "session": session["session"],
                        "mode": {"account_source": "customer_session", "card_source": "customer",
                                 "billing_mode": "standard", "risk_acknowledged": False}})
                    if r2.status_code == 201:
                        oid = r2.json()["id"]; entry["order_id"] = oid
                        d = c.get("/api/orders/" + oid, headers=ck).json()
                entry["steps"].append({"step": "pay_protocol", "status": r.status_code,
                                       "error": r.text[:200] if r.status_code != 200 else None})
                if r.status_code != 200:
                    results.append(entry); print(tag, "支付请求失败", r.status_code); continue
                out = r.json()
                entry["state"] = out.get("state")
                entry["stage"] = out.get("stage")
                entry["decline_code"] = out.get("decline_code")
                entry["code"] = out.get("code")
                entry["message"] = (out.get("message") or "")[:120]
                print(tag, "→", out.get("state"), out.get("decline_code") or out.get("code") or "", entry["message"])
            except Exception as exc:
                entry["exception"] = type(exc).__name__ + ": " + str(exc)[:150]
                print(tag, "异常", entry["exception"])
            results.append(entry)
            time.sleep(3)
    RESULTS_PATH.write_text(json.dumps(results, ensure_ascii=False, indent=2))
    print()
    print("=" * 60)
    for entry in results:
        print(f"  {entry.get('card','?'):<20} {entry.get('state') or entry.get('exception','?'):<22} "
              f"{entry.get('decline_code') or entry.get('code') or ''}")


if __name__ == "__main__":
    main()
