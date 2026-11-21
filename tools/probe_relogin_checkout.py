"""Verify checkout creation for an existing relogin batch; submit no payment."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import time

import httpx


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--origin", default="https://plus.jsontrade.com")
    parser.add_argument("--api", default="http://127.0.0.1:18120")
    parser.add_argument("--auth-file", type=Path, default=Path("/opt/gss/config/container-auth.json"))
    args = parser.parse_args()
    password = json.loads(args.auth_file.read_text())["password"]
    with httpx.Client(base_url=args.origin, trust_env=False, timeout=20, follow_redirects=False) as auth:
        response = auth.post("/login", data={"password": password}, headers={"Origin": args.origin})
        if response.status_code != 303:
            raise RuntimeError("website login failed")
        cookie = "; ".join(f"{item.name}={item.value}" for item in auth.cookies.jar)
    headers = {"Cookie": cookie, "Origin": args.origin, "Host": httpx.URL(args.origin).host,
               "X-Forwarded-Proto": "https"}
    report = {"job_id": args.job_id, "country": "", "entries": []}
    completed = set()
    if args.output.exists():
        previous = json.loads(args.output.read_text())
        if previous.get("job_id") != args.job_id:
            raise RuntimeError("existing report belongs to a different job")
        report = previous
        completed = {item["entry_id"] for item in report["entries"]}
    with httpx.Client(base_url=args.api, trust_env=False, timeout=240, headers=headers) as client:
        assert client.get("/api/health").status_code == 200
        deadline = time.monotonic() + 1800
        while time.monotonic() < deadline:
            response = client.get(f"/api/session-logins/{args.job_id}")
            response.raise_for_status()
            job = response.json()
            report["country"] = job["country"]
            for entry in job["entries"]:
                if entry["id"] in completed or entry["state"] not in {"succeeded", "failed"}:
                    continue
                result = {"entry_id": entry["id"], "email": entry["email"], "login": entry["state"],
                          "fingerprint": entry.get("fingerprint"), "login_seconds": entry.get("seconds")}
                if entry["state"] == "succeeded":
                    try:
                        checkout = client.post("/api/orders", json={"plan": "plus", "billing_country": job["country"],
                                               "session_login_id": entry["id"]},
                                               headers={"Idempotency-Key": f"relogin-probe-{args.job_id}-{entry['id']}"})
                        body = checkout.json()
                        result["checkout_http"] = checkout.status_code
                        if checkout.status_code == 201:
                            result.update({name: body.get(name) for name in ("id", "status", "amount", "currency", "quote_error")})
                        else:
                            detail = body.get("detail")
                            result["error"] = detail.get("message") if isinstance(detail, dict) else str(detail)
                    except httpx.HTTPError as exc:
                        result.update(checkout_http=0, error_type=type(exc).__name__,
                                      error="请求结果待查询；本次未重发创建请求")
                else:
                    result["error"] = entry.get("message")
                completed.add(entry["id"])
                report["entries"].append(result)
                report["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                args.output.parent.mkdir(parents=True, exist_ok=True)
                args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2))
                os.chmod(args.output, 0o600)
                print(json.dumps(result, ensure_ascii=False), flush=True)
            if job["state"] == "completed" and len(completed) == len(job["entries"]):
                print(json.dumps({"complete": True, "accounts": len(completed),
                                  "checkout_successes": sum(item.get("checkout_http") == 201 for item in report["entries"])}), flush=True)
                return
            time.sleep(3)
        raise RuntimeError("batch probe deadline exceeded")


if __name__ == "__main__":
    main()
