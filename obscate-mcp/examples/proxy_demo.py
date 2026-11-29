"""See proxy mode work in one command (about 2 API units).

    export OBSCATE_API_KEY=ob_...          # free key at https://obscate.com
    python examples/proxy_demo.py

Starts `obscate-mcp proxy -- python examples/crm_server.py` exactly as an MCP
client would, then plays the model: looks up a customer, and emails them back
using only the placeholders it was shown.
"""
import asyncio
import os
import sys
from pathlib import Path

from mcp import Client, StdioServerParameters

HERE = Path(__file__).parent


def text(res):
    return "\n".join(b.text for b in res.content if b.type == "text")


async def main():
    if not os.environ.get("OBSCATE_API_KEY"):
        sys.exit("set OBSCATE_API_KEY first (free key at https://obscate.com)")
    proxy = StdioServerParameters(
        command=sys.executable,
        args=["-m", "obscate_mcp", "proxy", "--", sys.executable, str(HERE / "crm_server.py")],
        env=dict(os.environ))
    async with Client(proxy, cache=None) as model:
        record = text(await model.call_tool("lookup_customer", {"customer_id": "c1"}))
        print("1. the model sees:          ", record)
        email = next((w.strip(",") for w in record.split() if w.startswith("[EMAIL")), None)
        name = next((w.strip(",") for w in record.split() if w.startswith("[PERSON")), "there")
        if email is None:
            sys.exit("no [EMAIL_n] placeholder in the result; was the email detected?")
        reply = await model.call_tool("send_email", {"to": email, "subject": "Your refund",
                                                     "body": f"Hi {name}, your refund is on its way."})
        print("2. the model calls:          send_email(to=%r, body='Hi %s, ...')" % (email, name))
        print("3. the model sees back:     ", text(reply))
        print("   (the [toy-crm] line above is what the CRM really received: the real values.")
        print("    Its reply was redacted again on the way out.)")


asyncio.run(main())
