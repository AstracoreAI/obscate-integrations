"""End-to-end: the real `obscate-mcp proxy` CLI as a subprocess, launching a
real upstream MCP server (tests/upstream_server.py) as ITS subprocess over
stdio, with the fake Obscate API served over real HTTP on 127.0.0.1. Plus a
streamable-HTTP upstream. Checks redaction, restore, key isolation, and that
the proxy's stderr carries no canary values."""
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from mcp import Client, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE))
import upstream_server  # noqa: E402
from fake_api import FakeObscate  # noqa: E402

from obscate_mcp._client import ObscateClient  # noqa: E402
from obscate_mcp.proxy import ProxyConfig, build_proxy_server  # noqa: E402

pytestmark = pytest.mark.anyio
RAW = ["Ravi Kumar", "ravi@example.com", "98765 43210", "Priya Sharma", "priya@example.com"]


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _asgi(fake: FakeObscate):
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                msg = await receive()
                await send({"type": msg["type"] + ".complete"})
                if msg["type"] == "lifespan.shutdown":
                    return
        body, more = b"", True
        while more:
            msg = await receive()
            body += msg.get("body", b"")
            more = msg.get("more_body", False)
        req = httpx.Request(scope["method"], "http://fake" + scope["path"],
                            headers=[(k.decode(), v.decode()) for k, v in scope["headers"]], content=body)
        resp = fake.handler(req)
        await send({"type": "http.response.start", "status": resp.status_code,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": resp.content})
    return app


def _serve(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    t = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    t.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.02)
    return server, port


@pytest.fixture
def fake_api_url():
    fake = FakeObscate()
    server, port = _serve(_asgi(fake))
    yield f"http://127.0.0.1:{port}", fake
    server.should_exit = True


def text(res):
    return "\n".join(b.text for b in res.content if b.type == "text")


async def test_cli_proxy_over_stdio_end_to_end(fake_api_url, tmp_path):
    url, fake = fake_api_url
    received = tmp_path / "received.jsonl"
    errlog = tmp_path / "proxy-stderr.txt"
    env = {**os.environ, "OBSCATE_API_KEY": "ob_test_key", "OBSCATE_BASE_URL": url,
           "UPSTREAM_RECEIVED": str(received)}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "obscate_mcp", "proxy", "--upstream-stderr", "discard", "--", sys.executable, str(HERE / "upstream_server.py")],
        env=env)
    with open(errlog, "w") as err:
        async with Client(stdio_client(params, errlog=err), cache=None) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            looked = text(await c.call_tool("lookup_customer", {"customer_id": "c1"}))
            record = await c.call_tool("get_record", {"customer_id": "c2"})
            sent = await c.call_tool("send_email", {"to": "[EMAIL_1]", "body": "Hi [PERSON_1]",
                                                    "cc": ["[EMAIL_2]"]})
            failed = await c.call_tool("failing", {"customer_id": "c1"})
            seen_env = await c.call_tool("obscate_env", {})
            own = await c.call_tool("list_entities", {})
    assert {"lookup_customer", "send_email", "redact", "restore"} <= names
    assert looked == "Customer [PERSON_1], email [EMAIL_1], phone [PHONE_1]."
    assert record.structured_content["email"] == "[EMAIL_2]"
    assert text(sent) == "sent to [EMAIL_1]"
    assert failed.is_error and "[EMAIL_1]" in text(failed)
    for v in RAW:
        assert v not in looked + json.dumps(record.structured_content) + text(sent) + text(failed)
    # the upstream got the REAL values back...
    assert json.loads(received.read_text()) == {"to": "ravi@example.com", "body": "Hi Ravi Kumar",
                                                "cc": ["priya@example.com"]}
    # ...but never the Obscate key or any OBSCATE_* setting
    assert seen_env.structured_content in ({"result": []}, [])
    assert not own.is_error                                     # the six Obscate tools still work
    # the proxy's own stderr: startup line only, no canaries, no key
    err_text = errlog.read_text()
    assert "proxying" in err_text
    for v in RAW + ["ob_test_key"]:
        assert v not in err_text
    assert {p for p, _ in fake.calls} == {"/v1/redact-json"}


async def test_streamable_http_upstream(fake_api_url):
    url, fake = fake_api_url
    up_server, port = _serve(upstream_server.build().streamable_http_app())
    try:
        ob = ObscateClient(api_key="ob_test_key", base_url=url)
        async with Client(f"http://127.0.0.1:{port}/mcp", cache=None) as up:
            server, _ = build_proxy_server(up, ProxyConfig(), ob)
            async with Client(server, cache=None) as c:
                out = text(await c.call_tool("lookup_customer", {"customer_id": "c1"}))
        await ob.aclose()
    finally:
        up_server.should_exit = True
    assert out == "Customer [PERSON_1], email [EMAIL_1], phone [PHONE_1]."
