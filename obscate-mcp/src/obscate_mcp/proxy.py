"""Proxy mode: put Obscate between a model and another MCP server.

    obscate-mcp proxy -- npx -y @modelcontextprotocol/server-filesystem ~/notes
    obscate-mcp proxy --upstream-url http://localhost:9000/mcp

The proxy launches (or connects to) the upstream MCP server with the MCP SDK
client, re-exposes its tools under the same names and input schemas, and:

  * redacts every upstream tool result (text blocks, JSON in text blocks,
    ``structuredContent``, embedded text resources, and error results) through
    the Obscate API before the model sees it;
  * restores tool arguments before forwarding them upstream, replacing only
    values this proxy itself issued during this session;
  * keeps the six Obscate tools (redact, restore, ...) available alongside.

Why ``tokenize`` is the default here (and not ``fpe`` as in the plain tools):
the proxy restores *every* tool call the model makes, automatically, with no
human looking. A ``tokenize`` placeholder such as ``[EMAIL_3]`` is obviously not
a real value, so the model keeps it verbatim, and anything it invents can never
be mistaken for one. An fpe value looks real; a model that writes a fresh
email address would, under a map-free fpe restore, have it decrypted into a
different real-looking address and sent upstream. So in BOTH strategies the
proxy restores from a session map of values it issued on the way in, never by
decrypting whatever the model produced. With ``fpe`` that map is built from
the redact response, so an invented value passes through unchanged.

Privacy: the session map lives in memory only, is bounded (``max_tokens``,
least-recently-used entries are dropped first), is hidden from ``repr()``, and
is never logged, printed or written. Upstream errors are redacted too; if the
Obscate API cannot be reached the result is withheld (fail closed), not passed
through raw. Restoring arguments needs no API call: it is a local substitution
of this session's own tokens.
"""
from __future__ import annotations

import json
import os
import re
import sys
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Iterable

import mcp_types as types
from mcp import Client, MCPError, StdioServerParameters
from mcp.server.mcpserver import MCPServer

from . import __version__
from ._client import ObscateClient, ObscateError, RestoreContext

PROXY_STRATEGIES = ("tokenize", "fpe", "mask", "hash")
RESTORABLE = ("tokenize", "fpe")
DEFAULT_MAX_TOKENS = 10_000
_API_TOKEN = re.compile(r"^\[([A-Za-z][A-Za-z0-9_]*?)_\d+\]$")
_MIN_INT_DIGITS = 6        # fpe-kept integers shorter than this are not auto-restored (too collision-prone)


def _say(msg: str) -> None:
    """Operator diagnostics on stderr. Callers pass tool names / counts only."""
    print(f"obscate-mcp proxy: {msg}", file=sys.stderr, flush=True)


# -- configuration --------------------------------------------------------------
def _csv(v: str | None) -> list[str] | None:
    items = [x.strip() for x in (v or "").split(",") if x.strip()]
    return items or None


def _truthy(v: str | None) -> bool:
    return (v or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class ProxyConfig:
    strategy: str = "tokenize"
    labels: list[str] | None = None
    min_confidence: float = 0.0
    passthrough: frozenset[str] = frozenset()
    resources: bool = False
    allow_binary: bool = False
    max_tokens: int = DEFAULT_MAX_TOKENS
    obscate_tools: bool = True

    def __post_init__(self) -> None:
        if self.strategy not in PROXY_STRATEGIES:
            raise ValueError(f"proxy strategy must be one of {list(PROXY_STRATEGIES)}")
        if not 0.0 <= self.min_confidence <= 1.0:
            raise ValueError("min_confidence must be between 0 and 1")
        if self.max_tokens < 1:
            raise ValueError("max_tokens must be at least 1")
        self.passthrough = frozenset(self.passthrough)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "ProxyConfig":
        env = os.environ if env is None else env
        return cls(strategy=env.get("OBSCATE_PROXY_STRATEGY") or "tokenize",
                   labels=_csv(env.get("OBSCATE_PROXY_LABELS")),
                   min_confidence=float(env.get("OBSCATE_PROXY_MIN_CONFIDENCE") or 0.0),
                   passthrough=frozenset(_csv(env.get("OBSCATE_PROXY_PASSTHROUGH")) or ()),
                   resources=_truthy(env.get("OBSCATE_PROXY_RESOURCES")),
                   allow_binary=_truthy(env.get("OBSCATE_PROXY_ALLOW_BINARY")),
                   max_tokens=int(env.get("OBSCATE_PROXY_MAX_TOKENS") or DEFAULT_MAX_TOKENS),
                   obscate_tools=not _truthy(env.get("OBSCATE_PROXY_NO_OBSCATE_TOOLS")))


# -- the session map --------------------------------------------------------------
class TokenVault:
    """Bounded, in-memory map of placeholder -> original for ONE proxy session.

    Only placeholders this proxy issued are ever restored. Least-recently-used
    entries are evicted past ``max_entries``; an evicted placeholder is then
    forwarded upstream as literal text. Tokenize counters never go backwards,
    so an evicted placeholder is never reissued for a different value.
    """

    def __init__(self, max_entries: int = DEFAULT_MAX_TOKENS):
        self.max_entries = max_entries
        self._orig: OrderedDict[str, str] = OrderedDict()      # placeholder -> original
        self._issued: dict[tuple[str, str], str] = {}          # (label, original) -> placeholder
        self._issued_key: dict[str, tuple[str, str]] = {}      # placeholder -> (label, original)
        self._ints: OrderedDict[int, int] = OrderedDict()      # fpe-kept integers
        self._counters: dict[str, int] = {}
        self._pattern: re.Pattern[str] | None = None

    def __repr__(self) -> str:  # never show the contents
        return f"TokenVault(entries={len(self)}, max_entries={self.max_entries})"

    def __len__(self) -> int:
        return len(self._orig) + len(self._ints)

    def _put(self, placeholder: str, original: str, label: str = "") -> None:
        if placeholder == original:
            return
        self._orig[placeholder] = original
        self._orig.move_to_end(placeholder)
        if label:
            self._issued[(label, original)] = placeholder
            self._issued_key[placeholder] = (label, original)
        self._pattern = None
        self._evict()

    def _evict(self) -> None:
        while len(self) > self.max_entries:
            if self._ints and (not self._orig or len(self._ints) >= len(self._orig)):
                self._ints.popitem(last=False)
                continue
            ph, _ = self._orig.popitem(last=False)
            key = self._issued_key.pop(ph, None)
            if key is not None:
                self._issued.pop(key, None)
            self._pattern = None

    def issue(self, label: str, original: str) -> str:
        """Session-stable tokenize placeholder: same value -> same placeholder."""
        ph = self._issued.get((label, original))
        if ph is not None and ph in self._orig:
            self._orig.move_to_end(ph)
            return ph
        self._counters[label] = self._counters.get(label, 0) + 1
        ph = f"[{label}_{self._counters[label]}]"
        self._put(ph, original, label)
        return ph

    def remember(self, replacement: Any, original: Any) -> None:
        """Record an fpe replacement seen on the way in."""
        if isinstance(replacement, bool) or replacement is None or original is None:
            return
        if isinstance(replacement, int):
            if len(str(abs(replacement))) >= _MIN_INT_DIGITS:
                try:
                    self._ints[replacement] = int(original)
                except (TypeError, ValueError):
                    return
                self._ints.move_to_end(replacement)
                self._evict()
            return
        if isinstance(replacement, str) and replacement:
            self._put(replacement, str(original))

    def _regex(self) -> re.Pattern[str] | None:
        if self._pattern is None and self._orig:
            parts = []
            for ph in sorted(self._orig, key=len, reverse=True):
                pre = r"(?<!\w)" if re.match(r"\w", ph[0]) else ""
                post = r"(?!\w)" if re.match(r"\w", ph[-1]) else ""
                parts.append(pre + re.escape(ph) + post)
            self._pattern = re.compile("|".join(parts))
        return self._pattern

    def restore_text(self, s: str) -> str:
        pat = self._regex()
        if pat is None:
            return s

        def sub(m: re.Match[str]) -> str:
            self._orig.move_to_end(m.group(0))
            return self._orig[m.group(0)]
        return pat.sub(sub, s)

    def restore(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.restore_text(value)
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return self._ints.get(value, value)
        if isinstance(value, list):
            return [self.restore(v) for v in value]
        if isinstance(value, dict):
            return {k: self.restore(v) for k, v in value.items()}
        return value


def _walk_strings(obj: Any, fn) -> Any:
    if isinstance(obj, str):
        return fn(obj)
    if isinstance(obj, list):
        return [_walk_strings(v, fn) for v in obj]
    if isinstance(obj, dict):
        return {k: _walk_strings(v, fn) for k, v in obj.items()}
    return obj


def _maybe_json(text: str) -> Any:
    s = text.strip()
    if s[:1] in ("{", "["):
        try:
            return {"json": json.loads(s)}
        except ValueError:
            pass
    return text


def _unwrap(item: Any) -> str:
    if isinstance(item, dict) and set(item) == {"json"}:
        return json.dumps(item["json"], ensure_ascii=False)
    return item


def _withheld(kind: str) -> types.TextContent:
    return types.TextContent(type="text", text=f"[obscate-mcp proxy: {kind} content withheld; it cannot "
                                               "be redacted. Start the proxy with --allow-binary to pass it]")


# -- the proxy --------------------------------------------------------------------
class ObscateProxy:
    """Redact-on-the-way-out / restore-on-the-way-in around one upstream client."""

    def __init__(self, upstream: Client, config: ProxyConfig, client: ObscateClient):
        self.up = upstream
        self.cfg = config
        self.ob = client
        self.vault = TokenVault(config.max_tokens)
        self._tools: dict[str, types.Tool] = {}

    # upstream listings -----------------------------------------------------------
    async def upstream_tools(self) -> list[types.Tool]:
        tools, cursor = [], None
        for _ in range(100):
            page = await self.up.list_tools(cursor=cursor)
            tools += page.tools
            cursor = page.next_cursor
            if not cursor:
                break
        self._tools = {t.name: t for t in tools}
        # Same name and input schema. outputSchema is dropped: redaction can
        # change a field's type or format (a numeric phone becomes "[PHONE_1]"),
        # and a client validating against the original schema would reject it.
        return [t.model_copy(update={"output_schema": None}) for t in tools]

    def input_schema(self, name: str) -> dict[str, Any] | None:
        t = self._tools.get(name)
        return None if t is None else t.input_schema

    # redaction ---------------------------------------------------------------------
    async def redact_payload(self, payload: Any) -> Any:
        """One /v1/redact-json call for the whole payload (1 unit up to 100 KB)."""
        r, ctx = await self.ob.aredact_json(payload, self.cfg.strategy, self.cfg.labels,
                                            self.cfg.min_confidence, hints=True, keys="report")
        red = r["redacted"]
        if self.cfg.strategy == "tokenize":
            red = self._rewrite_tokens(red, ctx.token_map)
        elif self.cfg.strategy == "fpe":
            for e in r.get("entities", []):
                if "replacement" in e and "text" in e:
                    self.vault.remember(e["replacement"], e["text"])
        return red

    def _rewrite_tokens(self, red: Any, api_map: dict[str, str]) -> Any:
        """The API numbers tokens per request ([EMAIL_1] in every response); give
        them session-wide numbers so two results never share a placeholder."""
        if not api_map:
            return red
        mapping = {}
        for tok, orig in api_map.items():
            m = _API_TOKEN.match(tok)
            mapping[tok] = self.vault.issue(m.group(1).upper() if m else "REDACTED", orig)
        pat = re.compile("|".join(re.escape(t) for t in sorted(mapping, key=len, reverse=True)))
        return _walk_strings(red, lambda s: pat.sub(lambda m: mapping[m.group(0)], s))

    async def redact_result(self, res: types.CallToolResult) -> types.CallToolResult:
        items: list[Any] = []
        slots: list[tuple[int, str]] = []          # (content index, "text" | "resource")
        content: list[Any] = list(res.content)
        for i, block in enumerate(content):
            if isinstance(block, types.TextContent):
                slots.append((i, "text"))
                items.append(_maybe_json(block.text))
            elif isinstance(block, types.EmbeddedResource) and isinstance(block.resource, types.TextResourceContents):
                slots.append((i, "resource"))
                items.append(_maybe_json(block.resource.text))
            elif isinstance(block, types.ResourceLink):
                continue                            # a pointer; reading it goes through the proxy too
            elif not self.cfg.allow_binary:
                content[i] = _withheld(getattr(block, "type", "binary"))
        payload: dict[str, Any] = {}
        if items:
            payload["content"] = items
        if res.structured_content is not None:
            payload["structured"] = res.structured_content
        if not payload:
            return res.model_copy(update={"content": content})
        red = await self.redact_payload(payload)
        for (i, kind), item in zip(slots, red.get("content", [])):
            text = _unwrap(item)
            if kind == "text":
                content[i] = content[i].model_copy(update={"text": text})
            else:
                content[i] = content[i].model_copy(
                    update={"resource": content[i].resource.model_copy(update={"text": text})})
        update: dict[str, Any] = {"content": content}
        if "structured" in payload:
            update["structured_content"] = red.get("structured")
        return res.model_copy(update=update)

    # tool calls ------------------------------------------------------------------
    def restore_args(self, args: dict[str, Any] | None) -> dict[str, Any] | None:
        if args is None or self.cfg.strategy not in RESTORABLE:
            return args
        return self.vault.restore(args)

    async def call_tool(self, name: str, arguments: dict[str, Any] | None) -> types.CallToolResult:
        if name in self.cfg.passthrough:
            return await self.up.call_tool(name, arguments)
        try:
            res = await self.up.call_tool(name, self.restore_args(arguments))
        except MCPError as e:
            raise MCPError(e.code, await self._safe_message(e.message, f"upstream error {e.code}")) from None
        except Exception as e:  # crash, timeout, schema-invalid upstream result: type name only
            return types.CallToolResult(is_error=True, content=[types.TextContent(
                type="text", text=f"obscate-mcp proxy: upstream call to {name!r} failed ({type(e).__name__})")])
        try:
            return await self.redact_result(res)
        except (ObscateError, ValueError) as e:  # fail closed: never hand back unredacted output
            return types.CallToolResult(is_error=True, content=[types.TextContent(
                type="text", text=f"obscate-mcp proxy: the result of {name!r} was withheld because it "
                                  f"could not be redacted: {e}")])

    async def _safe_message(self, msg: str, fallback: str) -> str:
        try:
            red = await self.redact_payload({"message": msg})
            return str(red.get("message", fallback))
        except (ObscateError, ValueError):
            return f"{fallback} (message withheld: it could not be redacted)"

    # resources -------------------------------------------------------------------
    async def list_resources(self) -> list[types.Resource]:
        out, cursor = [], None
        for _ in range(100):
            page = await self.up.list_resources(cursor=cursor)
            out += page.resources
            cursor = page.next_cursor
            if not cursor:
                return out
        return out

    async def list_resource_templates(self) -> list[types.ResourceTemplate]:
        out, cursor = [], None
        for _ in range(100):
            page = await self.up.list_resource_templates(cursor=cursor)
            out += page.resource_templates
            cursor = page.next_cursor
            if not cursor:
                return out
        return out

    async def read_resource(self, uri: str) -> types.ReadResourceResult:
        try:
            res = await self.up.read_resource(uri)
        except MCPError as e:
            raise MCPError(e.code, await self._safe_message(e.message, f"upstream error {e.code}")) from None
        contents = list(res.contents)
        idx = [i for i, c in enumerate(contents) if isinstance(c, types.TextResourceContents)]
        if not self.cfg.allow_binary:
            for i, c in enumerate(contents):
                if isinstance(c, types.BlobResourceContents):
                    contents[i] = types.TextResourceContents(uri=c.uri, mime_type="text/plain",
                                                             text=_withheld("blob").text)
        if idx:
            try:
                red = await self.redact_payload({"content": [_maybe_json(contents[i].text) for i in idx]})
            except (ObscateError, ValueError) as e:
                raise MCPError(-32603, f"obscate-mcp proxy: resource withheld, it could not be redacted: {e}") \
                    from None
            for i, item in zip(idx, red.get("content", [])):
                contents[i] = contents[i].model_copy(update={"text": _unwrap(item)})
        return types.ReadResourceResult(contents=contents)


PROXY_INSTRUCTIONS = """\
Results of the tools from the proxied server are redacted by Obscate before you
see them: personal data is replaced by placeholders such as [EMAIL_1] or
[PERSON_2]. Use the placeholders verbatim in tool arguments (for example to
reply to [EMAIL_1]); the proxy puts the real values back before the upstream
server receives the call. Do not try to guess the real values."""

PROXY_INSTRUCTIONS_ONE_WAY = """\
Results of the tools from the proxied server are redacted by Obscate before you
see them, with a one-way strategy: personal data is masked or hashed and the
real values are NOT put back into tool arguments. Do not try to guess them."""


def build_proxy_server(upstream: Client, config: ProxyConfig | None = None,
                       client: ObscateClient | None = None) -> tuple[MCPServer, ObscateProxy]:
    """Wrap an ENTERED upstream ``mcp.Client``. Returns the server to run and the proxy."""
    from .server import build_server

    cfg = config or ProxyConfig()
    ob = client or ObscateClient(user_agent=f"obscate-mcp/{__version__} (proxy)")
    if cfg.obscate_tools:
        server = build_server(ob)
    else:
        server = MCPServer(name="obscate", title="Obscate PII redaction proxy", version=__version__,
                           website_url="https://obscate.com/docs/mcp")
    proxy = ObscateProxy(upstream, cfg, ob)
    low = server._lowlevel_server  # noqa: SLF001 - compose with MCPServer's own handlers
    instructions = PROXY_INSTRUCTIONS if cfg.strategy in RESTORABLE else PROXY_INSTRUCTIONS_ONE_WAY
    if upstream.instructions:
        instructions += "\n\nInstructions from the proxied server:\n" + upstream.instructions
    low.instructions = (low.instructions + "\n" + instructions) if low.instructions else instructions

    own_list = low.get_request_handler("tools/list").handler
    own_call = low.get_request_handler("tools/call").handler
    own_schema = low.get_tool_input_schema
    warned: set[str] = set()

    async def own_names(ctx, params) -> tuple[types.ListToolsResult, set[str]]:
        mine = await own_list(ctx, params) if cfg.obscate_tools else types.ListToolsResult(tools=[])
        return mine, {t.name for t in mine.tools}

    async def list_tools(ctx, params):
        mine, names = await own_names(ctx, params)
        tools = list(mine.tools)
        for t in await proxy.upstream_tools():
            if t.name in names:
                if t.name not in warned:
                    warned.add(t.name)
                    _say(f"upstream tool {t.name!r} is hidden: it clashes with an Obscate tool "
                         "(use --no-obscate-tools to expose it)")
                continue
            tools.append(t)
        return types.ListToolsResult(tools=tools)

    async def call_tool(ctx, params: types.CallToolRequestParams):
        _, names = await own_names(ctx, None)
        if params.name in names:
            return await own_call(ctx, params)
        return await proxy.call_tool(params.name, params.arguments)

    def input_schema(name: str):
        mine = own_schema(name) if (own_schema and cfg.obscate_tools) else None
        return mine if mine is not None else proxy.input_schema(name)

    low.add_request_handler("tools/list", types.PaginatedRequestParams, list_tools)
    low.add_request_handler("tools/call", types.CallToolRequestParams, call_tool)
    low.get_tool_input_schema = input_schema

    caps = upstream.server_capabilities
    if cfg.resources and caps is not None and caps.resources is not None:
        async def list_resources(ctx, params):
            return types.ListResourcesResult(resources=await proxy.list_resources())

        async def list_templates(ctx, params):
            return types.ListResourceTemplatesResult(resource_templates=await proxy.list_resource_templates())

        async def read_resource(ctx, params: types.ReadResourceRequestParams):
            return await proxy.read_resource(str(params.uri))

        low.add_request_handler("resources/list", types.PaginatedRequestParams, list_resources)
        low.add_request_handler("resources/templates/list", types.PaginatedRequestParams, list_templates)
        low.add_request_handler("resources/read", types.ReadResourceRequestParams, read_resource)
    return server, proxy


# -- CLI ----------------------------------------------------------------------------
def upstream_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """The upstream inherits our environment MINUS every OBSCATE_* variable,
    so a third-party server never receives your Obscate API key."""
    env = dict(os.environ if env is None else env)
    return {k: v for k, v in env.items() if not k.upper().startswith("OBSCATE_")}


def parse_args(argv: list[str]) -> tuple[ProxyConfig, StdioServerParameters | str, str]:
    import argparse

    cmd: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, cmd = argv[:i], argv[i + 1:]
    env_cfg = ProxyConfig.from_env()
    p = argparse.ArgumentParser(
        prog="obscate-mcp proxy",
        description="Run another MCP server behind Obscate: its tool results are redacted before the "
                    "model sees them, and placeholders in tool arguments are restored before they reach it.",
        epilog="example: obscate-mcp proxy -- npx -y @modelcontextprotocol/server-filesystem ~/notes")
    p.add_argument("--upstream-url", help="connect to a streamable-HTTP MCP server instead of launching a command")
    p.add_argument("--strategy", choices=PROXY_STRATEGIES, default=env_cfg.strategy,
                   help="tokenize (default; restorable), fpe (restorable, format-preserving), "
                        "mask/hash (one-way). Env: OBSCATE_PROXY_STRATEGY")
    p.add_argument("--labels", default=",".join(env_cfg.labels or []),
                   help="comma-separated entity labels to redact, e.g. EMAIL,PHONE (default: all). "
                        "Env: OBSCATE_PROXY_LABELS")
    p.add_argument("--min-confidence", type=float, default=env_cfg.min_confidence,
                   help="drop detections below this confidence. Env: OBSCATE_PROXY_MIN_CONFIDENCE")
    p.add_argument("--passthrough", default=",".join(sorted(env_cfg.passthrough)),
                   help="comma-separated upstream tool names to pass through untouched (no redaction, "
                        "no restore). Env: OBSCATE_PROXY_PASSTHROUGH")
    p.add_argument("--resources", action="store_true", default=env_cfg.resources,
                   help="also proxy upstream resources (text redacted). Env: OBSCATE_PROXY_RESOURCES=1")
    p.add_argument("--allow-binary", action="store_true", default=env_cfg.allow_binary,
                   help="pass images/audio/blobs through unredacted (default: withheld). "
                        "Env: OBSCATE_PROXY_ALLOW_BINARY=1")
    p.add_argument("--max-tokens", type=int, default=env_cfg.max_tokens,
                   help=f"cap on placeholders kept for restore (default {DEFAULT_MAX_TOKENS}; oldest dropped). "
                        "Env: OBSCATE_PROXY_MAX_TOKENS")
    p.add_argument("--upstream-stderr", choices=("inherit", "discard"),
                   default=os.environ.get("OBSCATE_PROXY_UPSTREAM_STDERR") or "inherit",
                   help="where a launched upstream's stderr goes. inherit (default) keeps its startup "
                        "errors visible, but whatever the upstream itself logs lands in your MCP client's "
                        "log; discard drops it. Env: OBSCATE_PROXY_UPSTREAM_STDERR")
    p.add_argument("--no-obscate-tools", action="store_true", default=not env_cfg.obscate_tools,
                   help="expose only the upstream tools, not redact/restore/detect/... "
                        "Env: OBSCATE_PROXY_NO_OBSCATE_TOOLS=1")
    a = p.parse_args(argv)
    if bool(a.upstream_url) == bool(cmd):
        p.error("give exactly one upstream: `-- <command> [args...]` or --upstream-url URL")
    cfg = ProxyConfig(strategy=a.strategy, labels=_csv(a.labels), min_confidence=a.min_confidence,
                      passthrough=frozenset(_csv(a.passthrough) or ()), resources=a.resources,
                      allow_binary=a.allow_binary, max_tokens=a.max_tokens,
                      obscate_tools=not a.no_obscate_tools)
    target: StdioServerParameters | str = a.upstream_url or StdioServerParameters(
        command=cmd[0], args=cmd[1:], env=upstream_env())
    return cfg, target, a.upstream_stderr


async def run_proxy(config: ProxyConfig, target: StdioServerParameters | str,
                    upstream_stderr: str = "inherit") -> None:
    from contextlib import ExitStack

    from mcp.client.stdio import stdio_client

    with ExitStack() as stack:
        transport: Any = target
        if isinstance(target, StdioServerParameters):
            err = sys.stderr if upstream_stderr == "inherit" else stack.enter_context(open(os.devnull, "w"))
            transport = stdio_client(target, errlog=err)
        async with Client(transport, cache=None, client_info=types.Implementation(
                name="obscate-mcp-proxy", version=__version__)) as up:
            server, proxy = build_proxy_server(up, config)
            n = len(await proxy.upstream_tools())
            _say(f"connected; proxying {n} upstream tool(s) with strategy={config.strategy}")
            await server.run_stdio_async()


def main(argv: Iterable[str]) -> None:
    import anyio

    cfg, target, upstream_stderr = parse_args(list(argv))
    anyio.run(run_proxy, cfg, target, upstream_stderr)
