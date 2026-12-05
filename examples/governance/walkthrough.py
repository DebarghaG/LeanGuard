"""Run two reviewed versions against a live local MCP refund service using synthetic orders."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from leanguard.deployment import Deployment
from leanguard.governance_project import Project
from leanguard.governance_report import dashboard, inspect_stack
from leanguard.policy_review import create_review_key, record_review
from leanguard.refund_mcp import RefundLedger, inventory
from mcp import Client
from mcp.client.stdio import StdioServerParameters

HERE = Path(__file__).resolve().parent
CLI = ["-m", "leanguard.governance_cli"]


async def walkthrough(root, checkout):
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    catalog = await inventory(
        sys.executable, [*CLI, "catalog-refunds"], "refunds", "Integer USD cents"
    )
    project = Project.create(root / "project", catalog)
    project.import_source("refunds.txt", (HERE / "refunds.txt").read_text())

    # Scripted operator decisions for this fixture. Production operators resolve their own sources.
    def resolve(line, status, reason, *clauses):
        state = project.state()
        project.decide(state["revision"], f"s1.l{line}", status, reason, list(clauses))

    resolve(
        1, "accepted", "The two discovered tools are in scope.", "Permit lookup.", "Permit refund."
    )
    resolve(
        2,
        "partial",
        "The initial rollout follows the older $1,000 procedure. Finance owns the manager key.",
        "Require approval for refund when amount_cents exceeds 100000.",
    )
    resolve(3, "omitted", "The first release has no prior-lookup requirement.")
    resolve(4, "unenforceable", "Tool observations cannot establish sincerity.")
    report1 = project.check(root / "v1", checkout)
    if report1["status"] != "passed":
        raise RuntimeError("Initial assessment failed")
    resolve(
        2,
        "accepted",
        "Finance resolved the conflict in favor of $500. The enrolled manager approves the exact proposal.",
        "Require approval for refund when amount_cents exceeds 50000.",
    )
    resolve(
        3,
        "accepted",
        "Check the ledger lookup result for this order ID, at most 300 seconds old.",
        "Require a successful lookup returning found true for the same order_id within 300 seconds before refund.",
    )
    dep = Deployment.create(root / "target", catalog, checkout)
    reviewer, manager = root / "review.key", root / "manager.key"
    create_review_key(reviewer)
    create_review_key(manager)
    ledger = RefundLedger(dep.directory)
    ledger.enroll_manager(manager)

    def register(name):
        bundle = root / name / "bundle"
        return dep.register(bundle, record_review(bundle, "accept", reviewer), reviewer)

    def change(operation, version):
        return dep.transition(operation, version, expected=dep.state()["seq"])

    first = register("v1")
    change("activate", first)
    endpoint = StdioServerParameters(
        command=sys.executable,
        args=[
            *CLI,
            "serve-refunds",
            str(dep.directory),
            "--principal",
            "support",
            "--session",
            "ticket-42",
        ],
    )
    order = {"order_id": "order-1234"}
    high = {**order, "amount_cents": 50001}

    async def call(client, name, args):
        result = await client.call_tool(name, args)
        if result.is_error:
            raise RuntimeError(result.content)
        return result.structured_content

    async with Client(endpoint) as client:
        tools = sorted(t.name for t in (await client.list_tools()).tools)
        observed = await call(client, "lookup", order)
        # A real sample admission under v1, with the actual normalized context and outcomes.
        await call(client, "refund", high)
    from leanguard.deployment import RollingHost
    from leanguard.policy_recordings import read_recordings

    with RollingHost(dep, ledger, principal="support", session="ticket-42") as host:
        events = host.events()
    export = root / "events.jsonl"
    export.write_text("".join(json.dumps(e) + "\n" for e in events))
    report2 = project.check(
        root / "v2", checkout, recordings=read_recordings(export), baseline=root / "v1/bundle"
    )
    if report2["status"] != "passed":
        raise RuntimeError("Candidate assessment failed")
    second = register("v2")
    async with Client(endpoint) as client:
        change("shadow", second)
        shadowed = await call(client, "refund", high)
        change("promote", second)
        denied = await call(client, "refund", high)
        pending = next(p for p in ledger.pending() if p["id"] == denied["proposal"])
        ledger.answer(pending["id"], pending["binding"], "accept", manager)
    async with Client(endpoint) as restarted:
        approved = await call(restarted, "refund", high)
        reused = await call(restarted, "refund", high)
        change("rollback", first)
        restored = await call(restarted, "refund", high)
    report = dep.report()
    sample = next(c for c in report["calls"] if c["request_id"] == shadowed["request_id"])
    if not (
        observed["result"]["found"]
        and shadowed["allow"]
        and sample["shadow"]["assessment"] == "denied"
        and not denied["allow"]
        and approved["allow"]
        and not reused["allow"]
        and restored["allow"]
    ):
        raise RuntimeError("Refund rollout acceptance failed")
    stack = inspect_stack(dep, os.getpid(), manager)
    (root / "dashboard.html").write_text(dashboard(project, dep, stack))
    summary = {
        "tools": tools,
        "sampled_impact": report2["impact"],
        "shadow": sample,
        "promoted_denial": denied,
        "approved_after_restart": approved,
        "reuse": reused,
        "rollback": restored,
        "stack": stack,
        "dashboard": str(root / "dashboard.html"),
    }
    (root / "walkthrough.json").write_text(json.dumps(summary, indent=2))
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--checkout", type=Path, default=HERE.parents[1])
    args = parser.parse_args()
    print(json.dumps(asyncio.run(walkthrough(args.directory.resolve(), args.checkout)), indent=2))
