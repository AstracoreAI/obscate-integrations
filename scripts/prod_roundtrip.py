"""Authenticated round trip against the live API (or OBSCATE_BASE_URL).

    python scripts/prod_roundtrip.py

Reads OBSCATE_API_KEY (and optionally OBSCATE_API_KEY_2, a key from a
different account) from .env. Uses synthetic test data only. Prints check
names and PASS/FAIL, never keys. About 5 API units per account.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
TEXT = "Refund card 4242 4242 4242 4242 for Priya Sharma, priya.sharma@example.com"
results: list[bool] = []


def check(name: str, ok: bool) -> None:
    results.append(bool(ok))
    print(f"  {'PASS' if ok else 'FAIL'}  {name}")


def load_env() -> None:
    f = ROOT / ".env"
    if f.is_file():
        for line in f.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                if v.strip():
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def main() -> int:
    load_env()
    base = os.environ.get("OBSCATE_BASE_URL", "https://api.obscate.com").rstrip("/")
    k1, k2 = os.environ.get("OBSCATE_API_KEY"), os.environ.get("OBSCATE_API_KEY_2")
    if not k1:
        print("OBSCATE_API_KEY is empty in .env")
        return 2
    print("target:", base)
    c = httpx.Client(base_url=base, timeout=30)

    def post(key, path, body):
        r = c.post(path, json=body, headers={"x-api-key": key})
        if r.status_code >= 400:
            raise RuntimeError(f"{path}: HTTP {r.status_code} {r.json().get('detail')}")
        return r.json()

    # fpe, map-free
    red = post(k1, "/v1/redact", {"text": TEXT, "strategy": "fpe"})
    check("fpe redact hides card and email",
          "4242 4242 4242 4242" not in red["redacted"] and "priya.sharma@example.com" not in red["redacted"])
    check("fpe token_map is empty", red["token_map"] == {})
    kv = red.get("key_version")
    check(f"redact returns key_version ({kv!r})", kv is not None)
    back = post(k1, "/v1/restore-fpe", {"text": red["redacted"], "restore_context": red.get("restore_context"),
                                        **({"key_version": kv} if kv is not None else {})})
    check("fpe restore (with restore_context) round-trips exactly", back["text"] == TEXT)
    ko = post(k1, "/v1/restore-fpe", {"text": red["redacted"], **({"key_version": kv} if kv is not None else {})})
    check("fpe restore WITHOUT restore_context leaves card and email as written (protected default)",
          "4242 4242 4242 4242" not in ko["text"] and "priya.sharma@example.com" not in ko["text"])
    check("...and flags it: restore_context_missing is true", ko.get("restore_context_missing") is True)

    # restore_context: the lender case (a number the model wrote itself must survive)
    lender = "Borrower Ravi Kumar, phone +91 98765 43210, card 4242 4242 4242 4242."
    lr = post(k1, "/v1/redact", {"text": lender, "strategy": "fpe"})
    rc = lr.get("restore_context")
    check("fpe redact returns restore_context", isinstance(rc, str) and rc.startswith("c1."))
    reply = lr["redacted"] + " Call our toll-free line 1800 266 3201."
    base = {"text": reply, **({"key_version": lr["key_version"]} if lr.get("key_version") is not None else {})}
    keyonly = post(k1, "/v1/restore-fpe", base)["text"]
    print(f"        (key-only restore keeps the toll-free number: {'1800 266 3201' in keyonly})")
    withctx = post(k1, "/v1/restore-fpe", {**base, "restore_context": rc})["text"]
    check("with restore_context: model's toll-free number survives, real values restored",
          withctx == lender + " Call our toll-free line 1800 266 3201.")
    r = c.post("/v1/restore-fpe", json={**base, "restore_context": "nope"}, headers={"x-api-key": k1})
    check("malformed restore_context -> 422", r.status_code == 422)

    # tokenize
    tok = post(k1, "/v1/redact", {"text": TEXT, "strategy": "tokenize"})
    back = post(k1, "/v1/restore", {"text": tok["redacted"], "token_map": tok["token_map"]})
    check("tokenize restore round-trips exactly", back["text"] == TEXT)

    # JSON, fpe
    payload = {"customer": {"name": "Priya Sharma", "email": "priya.sharma@example.com"}, "qty": 3}
    rj = post(k1, "/v1/redact-json", {"json": payload, "strategy": "fpe"})
    body = {"json": rj["redacted"], "fpe": True, "type_changes": rj["type_changes"],
            "restore_context": rj.get("restore_context")}
    if rj.get("key_version") is not None:
        body["key_version"] = rj["key_version"]
    check("redact-json / restore-json round-trips", post(k1, "/v1/restore-json", body)["json"] == payload)
    # Protected default on the JSON path too: restore-json WITHOUT restore_context must leave a
    # model-written number alone (this is the check that distinguishes API 9a7b940 from d515f5b).
    jr = post(k1, "/v1/redact-json", {"json": {"phone": "+91 98765 43210"}, "strategy": "fpe"})
    jbody = {"json": {"to": jr["redacted"]["phone"], "helpline": "1800 266 3201"}, "fpe": True}
    if jr.get("key_version") is not None:
        jbody["key_version"] = jr["key_version"]
    jko = post(k1, "/v1/restore-json", jbody)["json"]
    check(f"restore-json WITHOUT restore_context keeps the model's helpline (got {jko['helpline']!r})",
          jko["helpline"] == "1800 266 3201")

    # Tenant isolation: account 2 must not recover account 1's plaintext
    if k2:
        other = post(k2, "/v1/restore-fpe", {"text": red["redacted"], **({"key_version": kv} if kv is not None else {})})
        check("account 2 cannot restore account 1's fpe tokens",
              "4242 4242 4242 4242" not in other["text"] and "priya.sharma@example.com" not in other["text"])
        h1 = post(k1, "/v1/redact", {"text": "priya.sharma@example.com", "strategy": "hash"})["redacted"]
        h2 = post(k2, "/v1/redact", {"text": "priya.sharma@example.com", "strategy": "hash"})["redacted"]
        check("hashes differ between accounts", h1 != h2)
    else:
        print("  SKIP  tenant isolation (OBSCATE_API_KEY_2 not set)")

    print(f"\n{sum(results)}/{len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
