"""A persistent refund ledger behind named MCP tools and an out-of-band manager queue."""

import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Any

from .deployment import Deployment, RollingHost
from .engine import digest
from .host import Snapshot
from .policy_review import _key

# MCP replies wrap the native ledger result in an admission envelope. Publish the schema
# of the normalized success event, which is the object seen by temporal policies.
RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "order_id": {"type": "string"},
        "found": {"type": "boolean"},
        "refunded_cents": {"type": "integer"},
    },
    "required": ["found", "order_id", "refunded_cents"],
}
RESULT_META = "io.leanguard/normalized-result-schema"


class RefundLedger:
    def __init__(self, directory):
        self.path = Path(directory) / "refunds.sqlite"
        self.lock = threading.RLock()
        self._refund_lock = threading.Lock()
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY);
                INSERT OR IGNORE INTO orders VALUES('order-1234');
                CREATE TABLE IF NOT EXISTS payments(id INTEGER PRIMARY KEY, order_id TEXT, cents INTEGER);
                CREATE TABLE IF NOT EXISTS managers(key_digest TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY, details TEXT, status TEXT);
            """)

    def connect(self):
        return sqlite3.connect(self.path)

    def snapshot(self, action, arguments, customer):
        order = arguments["order_id"]
        if action == "refund":
            amount = arguments["amount_cents"]
            if type(amount) is not int or not 0 < amount <= 2**63 - 1:
                raise ValueError("Refund amount is outside the ledger range")
        with closing(self.connect()) as db:
            found = db.execute("SELECT 1 FROM orders WHERE id=?", (order,)).fetchone() is not None
            if action == "refund" and not found:
                raise ValueError("Unknown order")
            count = db.execute(
                "SELECT count(*) FROM payments WHERE order_id=?", (order,)
            ).fetchone()[0]
        # Native Lean checks the exact signed integer. A positive amount is also a backend invariant.
        return Snapshot(
            order,
            str(count),
            {"found": found},
            dict(arguments),
            max(arguments.get("amount_cents", 0), 0),
        )

    def execute(self, action, arguments):
        order = arguments["order_id"]
        with closing(self.connect()) as db, db:
            if action == "refund":
                amount = arguments["amount_cents"]
                db.execute("INSERT INTO payments(order_id,cents) VALUES(?,?)", (order, amount))
            elif action != "lookup":
                raise ValueError("Unknown refund service tool")
            rows = db.execute("SELECT cents FROM payments WHERE order_id=? ORDER BY id", (order,))
            found = db.execute("SELECT 1 FROM orders WHERE id=?", (order,)).fetchone() is not None
            return {
                "order_id": order,
                "found": found,
                "refunded_cents": sum(row[0] for row in rows),
            }

    def enroll_manager(self, key):
        # Trusted deployment setup; the manager's private capability lives outside the target.
        key_digest = hashlib.sha256(_key(key)).hexdigest()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM managers").fetchone():
                raise ValueError("A manager has already been enrolled")
            db.execute("INSERT INTO managers VALUES(?)", (key_digest,))

    def pending(self):
        with closing(self.connect()) as db:
            return [
                {"id": i, "binding": digest(json.loads(details)), "details": json.loads(details)}
                for i, details in db.execute(
                    "SELECT id,details FROM requests WHERE status='pending' ORDER BY rowid"
                )
            ]

    def answer(self, proposal, binding, decision, key):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            enrolled = db.execute("SELECT key_digest FROM managers").fetchone()
            if not enrolled or not hmac.compare_digest(
                enrolled[0], hashlib.sha256(_key(key)).hexdigest()
            ):
                raise ValueError("Manager capability does not match enrollment")
            found = db.execute(
                "SELECT details FROM requests WHERE id=? AND status='pending'", (proposal,)
            ).fetchone()
            if not found or digest(json.loads(found[0])) != binding:
                raise ValueError("Pending proposal or reviewed binding changed")
            if decision not in ("accept", "reject"):
                raise ValueError("Invalid manager decision")
            db.execute("UPDATE requests SET status=? WHERE id=?", (decision, proposal))

    def refund(self, host, arguments):
        # Keep approval selection and retries ordered without acquiring the underlying host lock.
        with self._refund_lock:
            with closing(self.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                approved = None
                for proposal, raw in db.execute(
                    "SELECT id,details FROM requests WHERE status='accept' ORDER BY rowid"
                ):
                    details = json.loads(raw)
                    if (details["principal"], details["session"], details["arguments"]) == (
                        host.principal,
                        host.session,
                        arguments,
                    ):
                        approved = proposal
                        db.execute("UPDATE requests SET status='used' WHERE id=?", (proposal,))
                        break
            if approved:
                try:
                    host.confirm(approved, True)
                except ValueError:
                    approved = (
                        None  # A change of version or backend state requires a fresh request.
                    )
            result = host.execute("refund", arguments, proposal_id=approved)
            if not result["allow"]:
                proposal = host.prepare("refund", arguments)
                with closing(self.connect()) as db, db:
                    db.execute(
                        "INSERT INTO requests VALUES(?,?,'pending')",
                        (proposal.id, proposal.details_json),
                    )
                return {"allow": False, "request_id": result["request_id"], "proposal": proposal.id}
            return public_result(result)


def public_result(result):
    return {k: result[k] for k in ("allow", "request_id", "outcome", "result") if k in result}


def server(host=None):
    from mcp.server.mcpserver import MCPServer
    from pydantic import StrictInt, StrictStr

    app = MCPServer("LeanGuard Refunds")

    @app.tool(structured_output=True, meta={RESULT_META: RESULT_SCHEMA})
    def lookup(order_id: StrictStr) -> dict[str, Any]:
        """Read the cumulative refunds for this order."""
        if host is None:
            raise ValueError("Catalog discovery only")
        return public_result(host.execute("lookup", {"order_id": order_id}))

    @app.tool(structured_output=True, meta={RESULT_META: RESULT_SCHEMA})
    def refund(order_id: StrictStr, amount_cents: StrictInt) -> dict[str, Any]:
        """Refund a positive number of USD cents to this order."""
        if host is None:
            raise ValueError("Catalog discovery only")
        return host.adapter.refund(host, {"order_id": order_id, "amount_cents": amount_cents})

    return app


async def inventory(command, args, name, units):
    from mcp.client.stdio import StdioServerParameters

    return await _catalog(StdioServerParameters(command=command, args=args), name, units)


async def _catalog(transport, name, units):
    from mcp import Client

    from .policy_assessment import parse_procedure, propose

    def schema(node):
        # Remove documentation annotations only. The native authoring validator rejects
        # unknown constraints, references and unsupported JSON Schema constructs.
        node = {
            k: v
            for k, v in node.items()
            if k not in {"description", "title", "default", "examples"}
        }
        if node.get("type") == "object":
            node["properties"] = {k: schema(v) for k, v in node.get("properties", {}).items()}
            node["required"] = sorted(node.get("required", []))
        if node.get("type") == "array" and "items" in node:
            node["items"] = schema(node["items"])
        return node

    tools, seen = [], set()
    async with Client(transport, read_timeout_seconds=15) as client:
        cursor = None
        while True:
            page = await client.list_tools(cursor=cursor)
            for tool in page.tools:
                item = {"name": tool.name, "schema": schema(tool.input_schema)}
                if RESULT_META in (tool.meta or {}):
                    item["result_schema"] = schema(tool.meta[RESULT_META])
                tools.append(item)
            cursor = page.next_cursor
            if cursor is None:
                break
            if cursor in seen:
                raise ValueError("MCP tool list repeated its cursor")
            seen.add(cursor)
    if not tools:
        raise ValueError("MCP target has no tools")
    catalog = {"name": name, "units": units, "tools": sorted(tools, key=lambda t: t["name"])}
    propose(catalog, parse_procedure(f"Permit {tools[0]['name']}."))
    return catalog


def serve(directory, principal, session):
    os.umask(0o077)
    target = Deployment(directory)
    pinned = target.target()["catalog"]
    actual = asyncio.run(_catalog(server(), pinned["name"], pinned["units"]))
    if actual != pinned:
        raise ValueError("Refund adapter and deployment catalog differ")
    ledger = RefundLedger(target.directory)
    with RollingHost(target, ledger, principal=principal, session=session) as host:
        server(host).run()
