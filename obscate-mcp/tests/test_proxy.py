"""Proxy mode: unit tests against an in-process fake upstream MCP server and
the in-process fake Obscate API (tests/fake_api.py)."""
import json
import logging
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import mcp_types as types
import pytest
from mcp import Client, MCPError, StdioServerParameters

sys.path.insert(0, str(Path(__file__).parent))
import upstream_server  # noqa: E402
from fake_api import FakeObscate  # noqa: E402

from obscate_mcp._client import ObscateClient  # noqa: E402
from obscate_mcp.proxy import (ProxyConfig, TokenVault, build_proxy_server, parse_args,  # noqa: E402
                               upstream_env)

pytestmark = pytest.mark.anyio
RAW = ["Ravi Kumar", "ravi@example.com", "98765 43210", "Priya Sharma", "priya@example.com"]
OBSCATE_TOOLS = {"redact", "restore", "detect", "redact_json", "restore_json", "list_entities"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@asynccontextmanager
async def proxied(cfg=None, fake=None, received=None):
    fake = fake or FakeObscate()
    t = fake.transport()
    ob = ObscateClient(api_key="ob_test_key", base_url="https://fake.obscate.test", transport=t, async_transport=t)
    async with Client(upstream_server.build(received), cache=None) as up:
        server, proxy = build_proxy_server(up, cfg or ProxyConfig(), ob)
        async with Client(server, cache=None) as c:
            yield c, proxy, fake


def text(res):
    return "\n".join(b.text for b in res.content if isinstance(b, types.TextContent))


def assert_clean(s):
    for v in RAW:
        assert v not in s, f"{v!r} reached the model"


async def test_reexposes_upstream_tools_with_same_schemas_alongside_obscate_tools():
    async with Client(upstream_server.build(), cache=None) as direct:
        upstream = {t.name: t for t in (await direct.list_tools()).tools}
    async with proxied() as (c, _, _):
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert OBSCATE_TOOLS <= set(tools)
    for name in ("lookup_customer", "get_record", "send_email", "failing", "echo"):
        assert tools[name].input_schema == upstream[name].input_schema
        assert tools[name].description == upstream[name].description
        assert tools[name].output_schema is None          # dropped on purpose: redaction can change types
    # the clashing upstream "redact" is hidden; ours is the one listed
    assert "text" in tools["redact"].input_schema["properties"] and "strategy" in tools["redact"].input_schema[
        "properties"]


async def test_no_obscate_tools_exposes_only_upstream():
    async with proxied(ProxyConfig(obscate_tools=False)) as (c, _, _):
        names = {t.name for t in (await c.list_tools()).tools}
        res = await c.call_tool("redact", {"text": "x"})
    assert not (OBSCATE_TOOLS - {"redact"}) & names
    assert text(res) == "upstream redact"


async def test_text_result_is_redacted_with_tokenize_by_default():
    async with proxied() as (c, _, fake):
        res = await c.call_tool("lookup_customer", {"customer_id": "c1"})
    out = text(res)
    assert not res.is_error
    assert_clean(out)
    assert "[PERSON_1]" in out and "[EMAIL_1]" in out and "[PHONE_1]" in out
    assert [p for p, _ in fake.calls] == ["/v1/redact-json"]   # one API call (1 unit) per tool result
    assert fake.calls[0][1]["strategy"] == "tokenize"


async def test_placeholders_are_session_wide_not_per_response():
    """The API numbers tokens per request; the proxy renumbers them so two
    results never share a placeholder, and a repeated value keeps its own."""
    async with proxied() as (c, _, _):
        first = text(await c.call_tool("lookup_customer", {"customer_id": "c1"}))
        second = await c.call_tool("get_record", {"customer_id": "c2"})
        contacts = json.loads(text(await c.call_tool("list_contacts", {})))
    assert "[EMAIL_1]" in first
    assert second.structured_content["email"] == "[EMAIL_2]"      # fake API said [EMAIL_1] again
    assert second.structured_content["name"] == "[PERSON_2]"
    assert contacts == [{"name": "[PERSON_1]", "email": "[EMAIL_1]"},
                        {"name": "[PERSON_2]", "email": "[EMAIL_2]"}]   # JSON text kept valid, tokens stable


async def test_structured_content_is_redacted_and_non_pii_kept():
    async with proxied() as (c, _, _):
        res = await c.call_tool("get_record", {"customer_id": "c2"})
    assert res.structured_content["plan"] == "pro" and res.structured_content["seats"] == 3
    assert_clean(json.dumps(res.structured_content) + text(res))


async def test_arguments_are_restored_before_reaching_upstream():
    received = []
    async with proxied(received=received) as (c, _, fake):
        await c.call_tool("lookup_customer", {"customer_id": "c1"})
        await c.call_tool("get_record", {"customer_id": "c2"})
        res = await c.call_tool("send_email", {"to": "[EMAIL_1]", "body": "Hi [PERSON_1], re: [PERSON_2]",
                                               "cc": ["[EMAIL_2]"]})
    assert received == [{"to": "ravi@example.com", "body": "Hi Ravi Kumar, re: Priya Sharma",
                         "cc": ["priya@example.com"]}]
    assert text(res) == "sent to [EMAIL_1]"                    # the reply is redacted again
    assert not [p for p, _ in fake.calls if p.startswith("/v1/restore")]   # restore is local, no API call


async def test_only_tokens_this_session_issued_are_restored():
    received = []
    async with proxied(received=received) as (c, _, _):
        await c.call_tool("lookup_customer", {"customer_id": "c1"})
        await c.call_tool("send_email", {"to": "[EMAIL_9]", "body": "x[EMAIL_1]y and [EMAIL_1]"})
    assert received[0]["to"] == "[EMAIL_9]"                    # invented: forwarded literally
    assert received[0]["body"] == "xravi@example.comy and ravi@example.com"   # brackets self-delimit


def test_word_edged_replacements_only_restore_as_whole_words():
    v = TokenVault()
    v.remember("839201", "560001")             # an fpe-kept PIN code
    assert v.restore_text("PIN 839201, ref 98392012") == "PIN 560001, ref 98392012"


async def test_fpe_restores_only_values_seen_on_the_way_in():
    received = []
    async with proxied(ProxyConfig(strategy="fpe"), received=received) as (c, _, fake):
        out = text(await c.call_tool("lookup_customer", {"customer_id": "c1"}))
        assert_clean(out)
        token = next(w for w in out.split() if w.startswith("[EMAIL:")).rstrip(",")
        invented = "[EMAIL:" + "31".encode().hex() + "7c" + b"mallory@evil.test".hex() + "]"
        await c.call_tool("send_email", {"to": token, "body": invented})
    assert received[0]["to"] == "ravi@example.com"
    assert received[0]["body"] == invented          # a map-free fpe restore would have decrypted this
    assert not [p for p, _ in fake.calls if p.startswith("/v1/restore")]


async def test_one_way_strategy_does_not_restore():
    received = []
    async with proxied(ProxyConfig(strategy="mask"), received=received) as (c, _, _):
        out = text(await c.call_tool("lookup_customer", {"customer_id": "c1"}))
        await c.call_tool("send_email", {"to": "[EMAIL_1]", "body": "b"})
    assert_clean(out)
    assert received[0]["to"] == "[EMAIL_1]"


async def test_upstream_error_results_pass_through_redacted():
    async with proxied() as (c, _, _):
        res = await c.call_tool("failing", {"customer_id": "c1"})
    assert res.is_error
    assert "no invoice for [EMAIL_1]" in text(res)
    assert_clean(text(res))


async def test_upstream_protocol_errors_pass_through():
    async with proxied() as (c, _, _):
        try:
            res = await c.call_tool("does_not_exist", {})
        except MCPError as e:          # either shape is a pass-through; neither may leak
            assert e.code
            return
    assert res.is_error and "does_not_exist" in text(res)


async def test_fails_closed_when_obscate_is_unavailable():
    received = []
    async with proxied(fake=FakeObscate(fail_with=503), received=received) as (c, _, _):
        res = await c.call_tool("lookup_customer", {"customer_id": "c1"})
        err = await c.call_tool("failing", {"customer_id": "c1"})
    for r in (res, err):
        assert r.is_error and "withheld" in text(r) and "503" in text(r)
        assert_clean(text(r))


async def test_binary_content_withheld_unless_allowed():
    async with proxied() as (c, _, _):
        res = await c.call_tool("avatar", {})
    assert [b.type for b in res.content] == ["text"] and "withheld" in text(res)
    async with proxied(ProxyConfig(allow_binary=True)) as (c, _, _):
        res = await c.call_tool("avatar", {})
    assert res.content[0].type == "image"


async def test_passthrough_tools_are_untouched_both_ways():
    async with proxied(ProxyConfig(passthrough={"echo"})) as (c, _, fake):
        await c.call_tool("lookup_customer", {"customer_id": "c1"})
        n = len(fake.calls)
        raw = text(await c.call_tool("echo", {"text": "ravi@example.com"}))
        tok = text(await c.call_tool("echo", {"text": "[EMAIL_1]"}))
        assert len(fake.calls) == n
    assert raw == "ravi@example.com" and tok == "[EMAIL_1]"
    async with proxied() as (c, _, _):
        assert text(await c.call_tool("echo", {"text": "ravi@example.com"})) == "[EMAIL_1]"


async def test_labels_and_min_confidence_are_sent():
    async with proxied(ProxyConfig(labels=["EMAIL"], min_confidence=0.7)) as (c, _, fake):
        await c.call_tool("lookup_customer", {"customer_id": "c1"})
    body = fake.calls[0][1]
    assert body["labels"] == ["EMAIL"] and body["min_confidence"] == 0.7


async def test_resources_are_proxied_and_redacted_only_when_enabled():
    async with proxied() as (c, _, _):
        assert (await c.list_resources()).resources == []
    async with proxied(ProxyConfig(resources=True)) as (c, _, _):
        uris = [str(r.uri) for r in (await c.list_resources()).resources]
        res = await c.read_resource("notes://ravi")
    assert uris == ["notes://ravi"]
    assert res.contents[0].text == "Call [PERSON_1] on [PHONE_1]."


def test_vault_is_bounded_and_never_reuses_placeholders():
    v = TokenVault(max_entries=3)
    toks = [v.issue("EMAIL", f"user{i}@example.com") for i in range(5)]
    assert toks == [f"[EMAIL_{i}]" for i in range(1, 6)] and len(v) == 3
    assert v.restore_text("[EMAIL_1] [EMAIL_5]") == "[EMAIL_1] user4@example.com"   # evicted stays literal
    assert v.issue("EMAIL", "user0@example.com") == "[EMAIL_6]"
    assert "example.com" not in repr(v)


def test_vault_lru_keeps_recently_used():
    v = TokenVault(max_entries=2)
    a = v.issue("EMAIL", "a@example.com")
    v.issue("EMAIL", "b@example.com")
    v.restore_text(a)                                  # touch a
    v.issue("EMAIL", "c@example.com")                  # evicts b, not a
    assert v.restore_text(a) == "a@example.com"


def test_vault_fpe_integers_need_enough_digits():
    v = TokenVault()
    v.remember(48213990, 98765432)
    v.remember(42, 7)
    assert v.restore({"n": 48213990, "q": 42, "ok": True}) == {"n": 98765432, "q": 42, "ok": True}


def test_upstream_env_drops_obscate_variables():
    env = upstream_env({"OBSCATE_API_KEY": "ob_live_x", "obscate_base_url": "u", "PATH": "/bin", "GH_TOKEN": "g"})
    assert env == {"PATH": "/bin", "GH_TOKEN": "g"}


def test_cli_parsing(monkeypatch):
    monkeypatch.setenv("OBSCATE_PROXY_PASSTHROUGH", "echo, ping")
    monkeypatch.setenv("OBSCATE_API_KEY", "ob_test_key")
    cfg, target, err = parse_args(["--strategy", "fpe", "--labels", "EMAIL,PHONE", "--", "npx", "-y", "srv", "--flag"])
    assert cfg.strategy == "fpe" and cfg.labels == ["EMAIL", "PHONE"] and cfg.passthrough == {"echo", "ping"}
    assert isinstance(target, StdioServerParameters)
    assert (target.command, target.args) == ("npx", ["-y", "srv", "--flag"])
    assert "OBSCATE_API_KEY" not in target.env and err == "inherit"
    cfg, target, _ = parse_args(["--upstream-url", "http://127.0.0.1:9/mcp"])
    assert cfg.strategy == "tokenize" and target == "http://127.0.0.1:9/mcp"
    for bad in ([], ["--upstream-url", "http://x", "--", "cmd"]):
        with pytest.raises(SystemExit):
            parse_args(bad)
    with pytest.raises(SystemExit):
        parse_args(["--strategy", "synthetic", "--", "cmd"])


async def test_privacy_canaries_never_logged_printed_or_written(caplog, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    caplog.set_level(logging.DEBUG)
    for strategy in ("tokenize", "fpe"):
        for fail in (None, 503):
            async with proxied(ProxyConfig(strategy=strategy, resources=True),
                               fake=FakeObscate(fail_with=fail)) as (c, proxy, _):
                out = text(await c.call_tool("lookup_customer", {"customer_id": "c1"}))
                await c.call_tool("get_record", {"customer_id": "c2"})
                await c.call_tool("failing", {"customer_id": "c1"})
                await c.call_tool("send_email", {"to": "[EMAIL_1]", "body": out})
                try:
                    await c.read_resource("notes://ravi")
                except MCPError:
                    pass
                assert_clean(repr(proxy.vault) + repr(proxy))
    # The fake UPSTREAM runs in this process here, and its own MCPServer logs
    # its own ToolError text ("Tool 'failing' failed: ..."). That record belongs
    # to the upstream, not the proxy (proxied calls never go through that SDK
    # path); in real use it lives in the upstream's process. The subprocess
    # e2e test checks the proxy's real stderr with no exclusions.
    records = [r for r in caplog.records
               if not (r.name == "mcp.server.mcpserver.server" and r.getMessage().startswith("Tool 'failing'"))]
    assert len(records) < len(caplog.records)          # the exclusion matched something real
    logged = "\n".join(rec.getMessage() + repr(rec.args) + (rec.exc_text or "") for rec in records)
    captured = capsys.readouterr()
    for v in RAW:
        assert v not in logged, f"{v!r} leaked into logs"
        assert v not in captured.out + captured.err
    assert list(tmp_path.iterdir()) == []
