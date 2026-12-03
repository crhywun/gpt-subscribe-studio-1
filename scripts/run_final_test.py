#!/usr/bin/env python3
"""支付终验：单卡完整闭环，税后金额自动确认重提。

与 run_payment_test.py 的差异：
- 单卡单会话，三轮报价确认（建单价 → 税后价 → 终态）
- 每轮之间读单校验 expected_amount，把税费更新后的金额带回去
- 输出 confirm 阶段的 status（blocked / payment_intent / ...）与 decline_code
"""
from __future__ import annotations
import json
import os
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tax_free_billing import random_tax_free_billing  # noqa: E402

API = "http://127.0.0.1:18120"
ORIGIN = "https://plus.jsontrade.com"
CARDHOLDER = "FIXTURE HOLDER"
SESSION_DIR = Path("/opt/gss/test-sessions")
CARD_SOURCE = Path("/opt/gss/test-cards/parsed.json")
RESULTS_PATH = Path("/opt/gss/test-cards/final-test-results.json")


def mask(n: str) -> str:
    return n[:6] + "****" + n[-4:] if len(n) >= 10 else n


def main() -> None:
    auth = json.loads(Path("/opt/gss/config/container-auth.json").read_text())
    card_index = int(os.environ.get("CARD_INDEX", "0"))
    card = json.loads(CARD_SOURCE.read_text())["all"][card_index]
    session_path = sorted(SESSION_DIR.glob("01.session.json"))[0]
    session = session_path.read_text()
    print(f"card={mask(card['number'])} session={session_path.stem}")
    entry: dict = {"card": mask(card["number"]), "session": session_path.stem, "steps": []}
    with httpx.Client(base_url=API, timeout=420, follow_redirects=False) as c:
        r = c.post("/login", data={"password": auth["password"]}, headers={"Origin": ORIGIN})
        assert r.status_code == 303, r.status_code
        ck = {"Origin": ORIGIN,
              "Cookie": "__Host-gss_session=" + (r.cookies.get("__Host-gss_session") or "")}
        body_card = {"number": card["number"], "exp_month": str(card.get("exp_month", "")),
                     "exp_year": str(card.get("exp_year", "")), "cvc": str(card.get("cvc", ""))}
        oid = None
        d = None
        billing = None
        for round_no in range(1, 4):
            if oid is None or d is None:
                r = c.post("/api/orders", headers=ck, json={
                    "plan": "plus", "billing_country": "US", "session": session,
                    "mode": {"account_source": "customer_session", "card_source": "customer",
                             "billing_mode": "standard", "risk_acknowledged": False}})
                if r.status_code != 201:
                    entry["steps"].append({"step": f"create_order_r{round_no}", "status": r.status_code,
                                           "error": r.text[:200]})
                    print("建单失败", r.status_code, r.text[:120])
                    time.sleep(8)
                    continue
                oid = r.json()["id"]
                entry["order_id"] = oid
            d = c.get("/api/orders/" + oid, headers=ck).json()
            if billing is None:
                billing = random_tax_free_billing(
                    email=d.get("session_email") or "billing@example.com", name=CARDHOLDER)
            body = {"card": body_card, "billing": billing}
            if d.get("amount") is not None and d.get("currency"):
                body["expected_amount"] = str(d["amount"])
                body["expected_currency"] = d["currency"]
            print(f"round{round_no}: expected={d.get('amount')} {d.get('currency')}")
            r = c.post(f"/api/orders/{oid}/pay-protocol", headers=ck, json=body)
            entry["steps"].append({"step": f"pay_r{round_no}", "status": r.status_code,
                                   "body": r.text[:300]})
            if r.status_code == 200:
                out = r.json()
                entry["state"] = out.get("state")
                entry["decline_code"] = out.get("decline_code")
                entry["message"] = (out.get("message") or "")[:150]
                print("→", out.get("state"), out.get("decline_code") or "", entry["message"])
                if out.get("state") == "pending" and "税费已更新" in (out.get("message") or ""):
                    time.sleep(5)
                    continue
                break
            print("pay失败", r.status_code, r.text[:150])
            time.sleep(8)
    RESULTS_PATH.write_text(json.dumps(entry, ensure_ascii=False, indent=2))
    print("\n===== 终态 =====")
    print("state:", entry.get("state"))
    print("decline_code:", entry.get("decline_code"))
    print("message:", entry.get("message"))


if __name__ == "__main__":
    main()
