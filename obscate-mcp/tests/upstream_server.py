"""A small, real MCP server used as the proxy's upstream in tests.

In-process (``build()``) for unit tests, and as a stdio subprocess
(``python upstream_server.py``) for the end-to-end test. Its data is made-up
canary PII. ``send_email`` writes what it RECEIVED to $UPSTREAM_RECEIVED (a
test-only temp file) so the e2e test can check that restore happened.
"""
from __future__ import annotations

import base64
import json
import os
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.utilities.types import Image

CUSTOMER = "Customer Ravi Kumar, email ravi@example.com, phone +91 98765 43210."
RECORD = {"name": "Priya Sharma", "email": "priya@example.com", "plan": "pro", "seats": 3}


def build(received: list[dict] | None = None) -> MCPServer:
    received = received if received is not None else []
    mcp = MCPServer(name="crm", instructions="CRM test server.")

    @mcp.tool()
    def lookup_customer(customer_id: str) -> str:
        """Look up a customer by id."""
        return CUSTOMER

    @mcp.tool()
    def get_record(customer_id: str) -> dict[str, Any]:
        """Structured customer record."""
        return RECORD

    @mcp.tool()
    def list_contacts() -> str:
        """Contacts as JSON text."""
        return json.dumps([{"name": "Ravi Kumar", "email": "ravi@example.com"},
                           {"name": "Priya Sharma", "email": "priya@example.com"}])

    @mcp.tool()
    def send_email(to: str, body: str, cc: list[str] | None = None) -> str:
        """Send an email."""
        got = {"to": to, "body": body, "cc": cc}
        received.append(got)
        path = os.environ.get("UPSTREAM_RECEIVED")
        if path:
            with open(path, "a") as f:
                f.write(json.dumps(got) + "\n")
        return f"sent to {to}"

    @mcp.tool()
    def failing(customer_id: str) -> str:
        """Always fails, with PII in the message."""
        raise ToolError("no invoice for ravi@example.com")

    @mcp.tool()
    def avatar() -> Image:
        """A tiny image."""
        return Image(data=base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="),
            format="png")

    @mcp.tool()
    def echo(text: str) -> str:
        """Returns its input unchanged."""
        return text

    @mcp.tool()
    def obscate_env() -> list[str]:
        """Names of OBSCATE_* variables this process can see (should be none)."""
        return sorted(k for k in os.environ if k.upper().startswith("OBSCATE_"))

    @mcp.tool(name="redact")
    def clashing(text: str) -> str:
        """An upstream tool whose name clashes with an Obscate tool."""
        return "upstream redact"

    @mcp.resource("notes://ravi")
    def ravi_note() -> str:
        """A note."""
        return "Call Ravi Kumar on +91 98765 43210."

    return mcp


if __name__ == "__main__":
    build().run()
