"""Commands for a trusted operator. Only the refund service exposes agent-facing tools."""

import argparse
import asyncio
import json
import os
import subprocess
import tempfile
from pathlib import Path

from .deployment import Deployment
from .governance_project import STATES, Project
from .governance_report import dashboard, inspect_stack
from .policy_authoring import load_json
from .policy_recordings import read_recordings
from .refund_mcp import RefundLedger, inventory, serve, server


def read(path):
    value = load_json(path.read_text())
    if not isinstance(value, dict):
        raise TypeError(f"Expected a JSON object in {path}")
    return value


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(
        description="Govern an agent from source passages to deployment"
    )
    commands = parser.add_subparsers(dest="op", required=True)
    parsers = {
        name: commands.add_parser(name, help=help_)
        for name, help_ in {
            "inventory": "Read tool schemas from a trusted stdio MCP target",
            "catalog-refunds": "Serve the refund inventory with dispatch disabled",
            "init": "Create a private, resumable agent project",
            "import": "Import or revise a text or PDF source",
            "learn": "Import observed patterns from a journal export for human review",
            "status": "Show all source revisions and decisions",
            "packet": "Export cited passages for a coding agent",
            "translate": "Run an operator-selected model translator over stdin/stdout",
            "translate-api": "Draft translations with an operator-selected chat completions endpoint",
            "draft": "Import cited model suggestions",
            "decide": "Resolve a source passage",
            "decisions": "Apply a revision-bound batch of human decisions",
            "check": "Assess the resolved procedure and bind its source record",
            "init-target": "Create a local deployment for this catalog",
            "register": "Register a reviewed bundle",
            "activate": "Activate the first reviewed version",
            "shadow": "Observe a candidate alongside the active version",
            "promote": "Promote the shadow version",
            "rollback": "Restore the preceding version",
            "report": "Read durable rollout history and decisions",
            "manager-enroll": "Enroll the refund manager capability",
            "pending": "Show exact pending refund proposals",
            "answer": "Record a manager decision on one binding",
            "serve-refunds": "Serve guarded refund and lookup tools over MCP stdio",
            "stack": "Inspect a local agent process",
            "dashboard": "Render a private HTML review and rollout report",
        }.items()
    }
    c = parsers["inventory"]
    c.add_argument("--name", required=True)
    c.add_argument("--units", required=True)
    c.add_argument("command", nargs=argparse.REMAINDER)
    for name in (
        "init",
        "import",
        "learn",
        "status",
        "packet",
        "translate-api",
        "translate",
        "draft",
        "decide",
        "decisions",
        "check",
        "init-target",
        "dashboard",
    ):
        parsers[name].add_argument("project", type=Path)
    parsers["init"].add_argument("catalog", type=Path)
    parsers["import"].add_argument("source", type=Path)
    parsers["import"].add_argument("--name")
    parsers["learn"].add_argument("events", type=Path)
    parsers["learn"].add_argument("--incomplete-history", action="store_true")
    parsers["translate"].add_argument("command", nargs=argparse.REMAINDER)
    c = parsers["translate-api"]
    c.add_argument("--endpoint", required=True)
    c.add_argument("--model", required=True)
    c.add_argument("--token-env")
    c.add_argument(
        "--no-thinking",
        action="store_true",
        help="Disable reasoning in compatible vLLM chat templates",
    )
    parsers["draft"].add_argument("response", type=Path)
    parsers["decisions"].add_argument("response", type=Path)
    c = parsers["decide"]
    c.add_argument("passage")
    c.add_argument("status", choices=sorted(STATES))
    c.add_argument("--revision", required=True)
    c.add_argument("--reason", required=True)
    c.add_argument("--clause", action="append", default=[])
    c = parsers["check"]
    c.add_argument("directory", type=Path)
    c.add_argument("--candidate", type=Path)
    logs = c.add_mutually_exclusive_group()
    logs.add_argument("--events", type=Path)
    logs.add_argument("--recordings", type=Path)
    c.add_argument("--incomplete-history", action="store_true")
    c.add_argument("--drop", action="append", default=[])
    c.add_argument("--baseline", type=Path)
    for name in ("check", "init-target"):
        parsers[name].add_argument("--checkout", type=Path, required=True)
    for name in (
        "init-target",
        "register",
        "activate",
        "shadow",
        "promote",
        "rollback",
        "report",
        "manager-enroll",
        "pending",
        "answer",
        "serve-refunds",
        "stack",
    ):
        parsers[name].add_argument("target", type=Path)
    c = parsers["register"]
    c.add_argument("bundle", type=Path)
    c.add_argument("review", type=Path)
    for name in ("register", "manager-enroll", "answer"):
        parsers[name].add_argument("--key", type=Path, required=True)
    for name in ("activate", "shadow", "promote", "rollback"):
        parsers[name].add_argument("version", type=int)
        parsers[name].add_argument("--expected", type=int, required=True)
    c = parsers["answer"]
    c.add_argument("proposal")
    c.add_argument("binding")
    c.add_argument("decision", choices=("accept", "reject"))
    c = parsers["serve-refunds"]
    c.add_argument("--principal", required=True)
    c.add_argument("--session", required=True)
    c = parsers["stack"]
    c.add_argument("pid", type=int)
    c.add_argument("--manager-key", type=Path)
    c = parsers["dashboard"]
    c.add_argument("--deployment", type=Path)
    c.add_argument("--pid", type=int)
    c.add_argument("--output", type=Path, required=True)
    a = parser.parse_args()
    try:
        result = run(a)
        if result is not None:
            print(json.dumps(result, indent=2))
        if a.op == "check":
            raise SystemExit({"passed": 0, "failed": 1, "inconclusive": 2}[result["status"]])
    except (ValueError, TypeError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))


def run(a):
    op = a.op
    if op in ("inventory", "translate"):
        cmd = a.command[1:] if a.command[:1] == ["--"] else a.command
        if not cmd:
            raise ValueError("A trusted command is required")
        if op == "inventory":
            return asyncio.run(inventory(cmd[0], cmd[1:], a.name, a.units))
        Project(a.project).translate(cmd)
        return Project(a.project).state()
    if op == "catalog-refunds":
        return server().run()
    if op == "init":
        return Project.create(a.project, read(a.catalog)).state()
    if hasattr(a, "project"):
        project = Project(a.project)
        if op == "import":
            project.import_file(a.source, a.name)
        if op == "learn":
            return project.import_patterns(a.events, history_complete=not a.incomplete_history)
        if op == "translate-api":
            project.translate_api(a.endpoint, a.model, a.token_env, no_thinking=a.no_thinking)
        if op == "draft":
            project.draft(read(a.response))
        if op == "decisions":
            project.decide_batch(read(a.response))
        if op == "decide":
            project.decide(a.revision, a.passage, a.status, a.reason, a.clause)
        if op == "packet":
            return project.packet()
        if op == "check":
            if a.incomplete_history and not a.events:
                raise ValueError("--incomplete-history needs a chronological export")
            corpus = (
                read_recordings(a.events, history_complete=not a.incomplete_history)
                if a.events
                else None
            )
            return project.check(
                a.directory,
                a.checkout,
                read(a.candidate) if a.candidate else None,
                read(a.recordings) if a.recordings else corpus,
                a.drop,
                a.baseline,
            )
        if op == "dashboard":
            dep = Deployment(a.deployment) if a.deployment else None
            if a.pid and not dep:
                raise ValueError("Process inspection needs a deployment")
            content = dashboard(project, dep, inspect_stack(dep, a.pid) if a.pid else None)
            with tempfile.NamedTemporaryFile(mode="w", dir=a.output.parent, delete=False) as output:
                try:
                    output.write(content)
                    output.flush()
                    os.replace(output.name, a.output)
                finally:
                    Path(output.name).unlink(missing_ok=True)
            return {"dashboard": str(a.output)}
        if op == "init-target":
            return Deployment.create(a.target, project.state()["catalog"], a.checkout).state()
        return project.state()
    dep = Deployment(a.target)
    if op == "register":
        return {"version": dep.register(a.bundle, read(a.review), a.key)}
    if op in ("activate", "shadow", "promote", "rollback"):
        return dep.transition(op, a.version, expected=a.expected)
    if op == "report":
        return dep.report()
    if op == "stack":
        return inspect_stack(dep, a.pid, a.manager_key)
    if op == "serve-refunds":
        return serve(a.target, a.principal, a.session)
    ledger = RefundLedger(dep.directory)
    if op == "manager-enroll":
        ledger.enroll_manager(a.key)
        return {"enrolled": True}
    if op == "pending":
        return ledger.pending()
    ledger.answer(a.proposal, a.binding, a.decision, a.key)
    return {"decision": a.decision}


if __name__ == "__main__":
    main()
