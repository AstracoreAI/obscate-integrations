"""A toy "CRM" MCP server with made-up customer data, to try proxy mode.

Run it behind the proxy:  obscate-mcp proxy -- python examples/crm_server.py
"""
import sys

from mcp.server.mcpserver import MCPServer

mcp = MCPServer(name="toy-crm")
CUSTOMERS = {"c1": "Ravi Kumar, ravi.kumar@example.com, +91 98765 43210, card 4242 4242 4242 4242"}


@mcp.tool()
def lookup_customer(customer_id: str) -> str:
    """Look up a customer record by id (try "c1")."""
    return CUSTOMERS.get(customer_id, "no such customer")


@mcp.tool()
def send_email(to: str, subject: str, body: str) -> str:
    """Pretend to send an email. Echoes what this server actually received."""
    # Demo only (made-up data): show on stderr what the upstream really got.
    print(f"[toy-crm] received to={to!r} body={body!r}", file=sys.stderr, flush=True)
    return f"sent. this server received to={to!r} subject={subject!r} body={body!r}"


if __name__ == "__main__":
    mcp.run()
