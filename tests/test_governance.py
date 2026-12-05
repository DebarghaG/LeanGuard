import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from leanguard.deployment import Deployment, RollingHost
from leanguard.governance_project import Project
from leanguard.governance_report import dashboard, inspect_stack
from leanguard.host import GuardHost
from leanguard.policy_assessment import parse_procedure, propose
from leanguard.policy_review import create_review_key, record_review
from leanguard.refund_mcp import RESULT_SCHEMA, RefundLedger

ROOT = Path(__file__).resolve().parents[1]
TEXT = "Require a successful lookup returning found true for the same order_id within 300 seconds before refund."
SCHEMA = {
    "type": "object",
    "properties": {"order_id": {"type": "string"}},
    "required": ["order_id"],
}
CATALOG = {
    "name": "refunds",
    "units": "Integer USD cents",
    "tools": [
        {"name": "lookup", "schema": SCHEMA, "result_schema": RESULT_SCHEMA},
        {
            "name": "refund",
            "schema": {
                "type": "object",
                "properties": {**SCHEMA["properties"], "amount_cents": {"type": "integer"}},
                "required": ["amount_cents", "order_id"],
            },
            "result_schema": RESULT_SCHEMA,
        },
    ],
}


def command(*args):
    return subprocess.run(
        [sys.executable, "-m", "leanguard.governance_cli", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_source_revisions_and_atomic_decisions(tmp_path):
    project = Project.create(tmp_path / "project", CATALOG)
    for name in ("finance", "support"):
        source = tmp_path / name / "policy.md"
        source.parent.mkdir()
        source.write_text("An operator may read. <script>unsafe()</script>")
        assert command("import", project.root, source).returncode == 0
    old = project.packet()
    assert len(old["passages"]) == 2
    assert old["passages"][0]["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="Unresolved"):
        project.check(tmp_path / "unresolved", ROOT)
    change = {
        "passage": "s1.l1",
        "status": "accepted",
        "rationale": "Authoritative",
        "clauses": ["Permit lookup."],
    }
    with pytest.raises(ValueError, match="unique"):
        project.decide_batch({"revision": old["revision"], "decisions": [change, change]})
    assert project.packet() == old
    project.draft(
        {
            "revision": old["revision"],
            "drafts": [
                {
                    "passage": p["id"],
                    "clauses": ["Permit lookup."],
                    "questions": ["Who owns this approval?"],
                }
                for p in old["passages"]
            ],
        }
    )
    assert all(not p["decision"] for p in project.state()["passages"])
    with pytest.raises(ValueError, match="refresh"):
        project.decide_batch({"revision": old["revision"], "decisions": [change]})
    record = {
        "revision": project.state()["revision"],
        "decisions": [
            change,
            {
                "passage": "s2.l1",
                "status": "unenforceable",
                "rationale": "External identity",
                "clauses": [],
            },
        ],
    }
    data = tmp_path / "decisions.json"
    data.write_text(json.dumps(record))
    assert command("decisions", project.root, data).returncode == 0
    assert command("decisions", project.root, data).returncode != 0
    # Reimport is idempotent, a genuine source edit has a new citation.
    rev = project.state()["revision"]
    assert command("import", project.root, source).returncode == 0
    assert project.state()["revision"] == rev
    source.write_text("Revised scope")
    assert command("import", project.root, source).returncode == 0
    passages = project.state()["passages"]
    assert [(p["current"], (p["decision"] or {}).get("status")) for p in passages] == [
        (True, "accepted"),
        (False, "unenforceable"),
        (True, None),
    ]
    page = dashboard(project)
    assert "Who owns this approval?" in page and "&lt;script&gt;unsafe()" in page
    assert "<script>unsafe()" not in page
    assert 'data-passage="s2.l1"' not in page and 'data-passage="s3.l1"' in page


@pytest.mark.parametrize("option", ["--candidate", "--recordings"])
def test_cli_refuses_explicit_null(tmp_path, option):
    project = Project.create(tmp_path / "project", CATALOG)
    project.import_source("p", "Permit lookup.")
    project.decide(project.state()["revision"], "s1.l1", "accepted", "In scope", ["Permit lookup."])
    data = tmp_path / "null.json"
    data.write_text("null")
    response = command("check", project.root, tmp_path / "out", "--checkout", ROOT, option, data)
    assert response.returncode == 2 and "Expected a JSON object" in response.stderr
    assert not (tmp_path / "out").exists()


def test_model_endpoint_cannot_approve_and_pins_revision(tmp_path, monkeypatch):
    project = Project.create(tmp_path / "project", CATALOG)
    project.import_source("p", "May read an order.")
    drafts = [{"passage": "s1.l1", "clauses": ["Permit lookup."], "questions": []}]
    seen = []

    class Chat(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            seen.append(
                (
                    self.path,
                    self.headers["Authorization"],
                    json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                )
            )
            body = json.dumps(
                {"choices": [{"message": {"content": json.dumps({"drafts": drafts})}}]}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Chat) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            monkeypatch.setenv("TEST_GOVERN_TOKEN", "local-dummy")
            url = f"http://127.0.0.1:{server.server_port}/v1/chat/completions"
            project.translate_api(url, "local", "TEST_GOVERN_TOKEN", no_thinking=True)
            drafts[0]["status"] = "accepted"
            with pytest.raises(ValueError, match="Draft needs"):
                project.translate_api(url, "local")
        finally:
            server.shutdown()
            worker.join()
    import re

    payload = seen[0][2]
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    schema = payload["response_format"]["json_schema"]["schema"]["properties"]["drafts"]["items"][
        "properties"
    ]
    pattern = schema["clauses"]["items"]["pattern"]
    assert schema["passage"]["enum"] == ["s1.l1"] and re.fullmatch(pattern, TEXT)
    assert not re.fullmatch(pattern, "The staff may refund.") and not re.fullmatch(
        pattern, "Permit missing."
    )
    assert "chat_template_kwargs" not in seen[1][2]
    assert seen[0][0:2] == ("/v1/chat/completions", "Bearer local-dummy")
    assert [m["role"] for m in seen[0][2]["messages"]] == ["system", "user"]
    assert project.state()["passages"][0]["decision"] is None
    with pytest.raises(ValueError, match="HTTPS"):
        project.translate_api("http://remote.invalid", "local", "TEST_GOVERN_TOKEN")


@pytest.mark.parametrize("bad", ["found_typo", "input", "missing", "type"])
def test_correlation_requires_normalized_result_and_input_contracts(bad):
    catalog = deepcopy(CATALOG)
    sentence = TEXT
    if bad == "found_typo":
        sentence = TEXT.replace("found", bad)
    elif bad == "input":
        catalog["tools"][1]["schema"]["properties"]["order_id"] = {"type": "integer"}
    elif bad == "type":
        catalog["tools"][0]["result_schema"]["properties"]["found"] = {"type": "string"}
    else:
        del catalog["tools"][0]["result_schema"]
    with pytest.raises(ValueError, match="required"):
        propose(catalog, parse_procedure(sentence))


@pytest.fixture(scope="module")
def live_target(tmp_path_factory):
    pytest.importorskip("mcp")
    from examples.governance.walkthrough import walkthrough

    root = tmp_path_factory.mktemp("govern") / "rollout"
    summary = asyncio.run(walkthrough(root, ROOT))
    return root, summary


def test_real_mcp_review_shadow_promote_restart_and_rollback(live_target):
    root, result = live_target
    assert result["tools"] == ["lookup", "refund"]
    assert (
        result["shadow"]["enforced_allow"] and result["shadow"]["shadow"]["assessment"] == "denied"
    )
    assert result["sampled_impact"]["compared"] == 2
    assert result["sampled_impact"]["changes"] == [
        {"id": "request-2", "before": "allowed", "after": "denied"}
    ]
    assert not result["promoted_denial"]["allow"]
    assert result["approved_after_restart"]["allow"] and not result["reuse"]["allow"]
    assert result["rollback"]["allow"]
    target = Deployment(root / "target")
    report = target.report()
    assert [r["operation"] for r in report["transitions"]] == [
        "initialize",
        "activate",
        "shadow",
        "promote",
        "rollback",
    ]
    with closing(sqlite3.connect(root / "target/refunds.sqlite")) as db:
        assert db.execute("SELECT sum(cents) FROM payments").fetchone()[0] == 50001 * 4
    assert "order-1234" not in json.dumps(report)
    page = (root / "dashboard.html").read_text()
    assert "earlier project revision" in page and "current project revision" in page
    assert target.target()["id"] in page
    audit = json.loads((root / "v2/bundle/assessment.json").read_text())
    assert (
        audit["source_review"]["candidate_sources"] == audit["source_review"]["obligation_sources"]
    )
    for sample in audit["examples"]:
        if sample["case"]["id"].endswith("missing-flag"):
            continue
        for event in sample["case"]["history"]:
            if event["kind"] == "success":
                assert set(RESULT_SCHEMA["required"]) <= event["output"].keys()
    assert audit["checks"][-1]["proof"]["checked"]
    assert "HasCorrelatedSuccess" in audit["checks"][-1]["proof"]["source"]
    assert {
        e["case"]["id"]: e["assessment"]
        for e in audit["examples"]
        if e["case"]["id"].startswith("line.4.")
    } == {
        "line.4.alone": "denied",
        "line.4.prior": "allowed",
        "line.4.observed": "allowed",
        "line.4.wrong-id": "denied",
        "line.4.false-flag": "denied",
        "line.4.missing-flag": "denied",
        "line.4.expires-at": "allowed",
        "line.4.expired": "denied",
    }


def test_counterexample_after_dropping_correlated_rule(live_target, tmp_path):
    root, _ = live_target
    project = Project(root / "project")
    candidate = json.loads((root / "v2/bundle/policy.json").read_text())
    candidate["rules"].append(
        {
            **candidate["rules"][-1],
            "id": "edited.observation",
            "condition": {"kind": "observation", "actions": ["lookup"]},
        }
    )
    report = project.check(tmp_path / "edited", ROOT, candidate=candidate, drop=["line.4"])
    assert report["status"] == "failed"
    assert report["checks"][-1]["counterexample"]["id"] == "line.4.wrong-id"
    sources = report["source_review"]
    assert (
        "line.4" not in sources["candidate_sources"]
        and sources["candidate_sources"]["edited.observation"] is None
    )
    assert sources["obligation_sources"]["line.4"] == "s1.l3"


def test_registry_trust_and_concurrent_transition(live_target, tmp_path):
    root, _ = live_target
    # A separate empty registry on the same catalog, sharing only immutable input bundles.
    dep = Deployment.create(tmp_path / "target", CATALOG, ROOT)
    key = root / "review.key"
    bundle = root / "v1/bundle"
    review = record_review(bundle, "accept", key)
    stranger = tmp_path / "stranger"
    create_review_key(stranger)
    with pytest.raises(ValueError):
        dep.register(bundle, review, stranger)
    v1 = dep.register(bundle, review, key)
    assert dep.register(bundle, review, key) == v1
    with pytest.raises(ValueError, match="Unauthenticated"):
        dep.register(bundle, record_review(bundle, "accept", stranger), stranger)
    second = root / "v2/bundle"
    v2 = dep.register(second, record_review(second, "accept", key), key)
    rev = dep.state()["seq"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(dep.transition, "activate", v1, expected=rev) for _ in range(2)]
        assert sum(f.exception() is None for f in futures) == 1
    ledger = RefundLedger(dep.directory)
    ledger.enroll_manager(root / "manager.key")
    order = {"order_id": "order-1234"}
    args = {**order, "amount_cents": 50001}
    with RollingHost(dep, ledger, principal="p", session="s") as host:
        host.execute("lookup", order)
        proposal = host.prepare("refund", args)
        host.confirm(proposal.id, True)
        dep.transition("shadow", v2, expected=dep.state()["seq"])
        blocked = threading.Event()
        release = threading.Event()
        execute = ledger.execute

        def slow_lookup(action, arguments):
            blocked.set()
            assert release.wait(10)
            return execute(action, arguments)

        ledger.execute = slow_lookup
        with ThreadPoolExecutor(max_workers=2) as pool:
            call = pool.submit(host.execute, "lookup", order)
            assert blocked.wait(5)
            transition = pool.submit(dep.transition, "promote", v2, expected=dep.state()["seq"])
            assert not transition.done()
            release.set()
            assert call.result()["allow"] and transition.result()["active"] == v2
        ledger.execute = execute
        assert not host.execute("refund", args, proposal_id=proposal.id)["allow"]
        pending = ledger.refund(host, args)
        binding = next(
            row["binding"] for row in ledger.pending() if row["id"] == pending["proposal"]
        )
        with pytest.raises(ValueError, match="capability"):
            ledger.answer(pending["proposal"], binding, "accept", stranger)
        with pytest.raises(ValueError, match="binding"):
            ledger.answer(pending["proposal"], "wrong", "accept", root / "manager.key")
        ledger.answer(pending["proposal"], binding, "reject", root / "manager.key")
        dep.transition("rollback", v1, expected=dep.state()["seq"])
        assert not host.execute("refund", args, proposal_id=proposal.id)["allow"]
    with pytest.raises(RuntimeError, match="identity"):
        RollingHost(dep, ledger, principal="another", session="s")
    with pytest.raises(RuntimeError, match="identity"):
        GuardHost(
            "refunds",
            dep.directory / "journals/admissions.sqlite",
            ledger,
            principal="p",
            session="s",
            binary=dep.directory / "ceiling",
        )
    stack = inspect_stack(dep, os.getpid(), root / "manager.key")
    assert stack["files"]["backend"]["mode_allows_write"] and stack["network"]["interfaces"]
    dep.transition("shadow", v2, expected=dep.state()["seq"])
    registered = dep.artifact(v2).parent / "assessment.json"
    registered.write_text("{}")
    with RollingHost(dep, ledger, principal="p", session="s") as host:
        assert host.execute("lookup", order)["allow"]
        assert dep.report()["calls"][-1]["shadow"]["assessment"] == "unavailable"
    with pytest.raises(ValueError):
        dep.transition("promote", v2, expected=dep.state()["seq"])


def test_pdf_and_recorded_pattern_sources(tmp_path, live_target):
    import shutil

    if shutil.which("pdftotext") is None:
        pytest.skip("PDF import uses Poppler")
    project = Project.create(tmp_path / "project", CATALOG)
    # A literal PDF text object with a conventional cross-reference table.
    pdf = bytearray(b"%PDF-1.4\n")
    content = b"BT /F1 12 Tf 32 700 Td (Finance authorizes lookup.) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    offsets = []
    for idx, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += f"{idx} 0 obj\n".encode() + obj + b"\nendobj\n"
    crossref = len(pdf)
    pdf += b"xref\n0 6\n0000000000 65535 f \n"
    for offset in offsets:
        pdf += f"{offset:010d} 00000 n \n".encode()
    pdf += f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{crossref}\n%%EOF\n".encode()
    path = tmp_path / "policy.pdf"
    path.write_bytes(pdf)
    assert project.import_file(path) == hashlib.sha256(pdf).hexdigest()
    assert project.packet()["passages"][0]["text"].strip() == "Finance authorizes lookup."
    root, _ = live_target
    events = [json.loads(line) for line in (root / "events.jsonl").read_text().splitlines()]
    second = [
        {**r, "session": "second", "time": r["time"] + 10, "id": "second-" + r["id"]}
        for r in events
    ]
    export = tmp_path / "logs.jsonl"
    export.write_text("".join(json.dumps(e) + "\n" for e in events + second))
    report = project.import_patterns(export)
    assert report["suggestions"] == [
        {"clause": "Require a successful lookup before refund.", "requests": 2, "sessions": 2}
    ]
    assert report["file_sha256"] == hashlib.sha256(export.read_bytes()).hexdigest()
    passage = project.state()["passages"][-1]
    assert passage["decision"] is None and report["file_sha256"] in passage["text"]
    assert "order-1234" not in passage["text"]


def test_native_observation_scope_and_typed_flags(live_target):
    from leanguard import Engine
    from leanguard.replay import audit

    root, _ = live_target
    bundle = root / "v2/bundle"
    examples = json.loads((bundle / "assessment.json").read_text())["examples"]
    sample = next(e["case"] for e in examples if e["case"]["id"] == "line.4.observed")
    with Engine("refunds", bundle / "policy-engine") as engine:
        for key in ("session", "principal", "resource", "workflow"):
            history = [{**e, key: "other"} for e in sample["history"]]
            assert audit(engine, sample["request"], history)["assessment"] == "denied"
        for flag in (False, 1, "true", None):
            history = deepcopy(sample["history"])
            history[-1]["output"]["found"] = flag
            assert audit(engine, sample["request"], history)["assessment"] == "denied"


def test_incremental_shadow_replay_over_frame_limit_and_unknown_outcome(live_target, tmp_path):
    from leanguard.engine import EngineError

    root, _ = live_target
    dep = Deployment.create(tmp_path / "target", CATALOG, ROOT)
    key = root / "review.key"
    versions = []
    for name in ("v1", "v2"):
        bundle = root / name / "bundle"
        versions.append(dep.register(bundle, record_review(bundle, "accept", key), key))
    dep.transition("activate", versions[0], expected=dep.state()["seq"])
    ledger = RefundLedger(dep.directory)
    order = {"order_id": "order-1234"}
    execute = ledger.execute

    def large(action, arguments):
        return {**execute(action, arguments), "padding": "x" * (1024 * 1024)}

    ledger.execute = large
    with RollingHost(dep, ledger, principal="p", session="s") as host:
        for _ in range(9):
            assert host.execute("lookup", order)["allow"]

        def uncertain(action, arguments):
            execute(action, arguments)
            raise RuntimeError("backend lost acknowledgement")

        ledger.execute = uncertain
        refund = {**order, "amount_cents": 1}
        assert host.execute("refund", refund, request_id="unknown-effect")["outcome"] == "unknown"
        with pytest.raises(EngineError, match="duplicate"):
            host.execute("refund", refund, request_id="unknown-effect")
    ledger.execute = execute
    dep.transition("shadow", versions[1], expected=dep.state()["seq"])
    with RollingHost(dep, ledger, principal="p", session="s") as host:
        result = host.execute("refund", {**order, "amount_cents": 50001})
        assert result["allow"] and result["result"]["refunded_cents"] == 50002
        assert [e["kind"] for e in host.events() if e["id"] == "unknown-effect"] == [
            "request",
            "dispatch",
            "unknown",
        ]
    assert dep.report()["calls"][-1]["shadow"]["assessment"] == "denied"


def test_baseline_units_and_runtime_inventory_mismatch(live_target, tmp_path):
    from leanguard.policy_assessment import assess

    root, _ = live_target
    with pytest.raises(ValueError, match="units"):
        assess(
            {**CATALOG, "units": "USD dollars"},
            "Permit lookup.",
            tmp_path / "out",
            ROOT,
            baseline=root / "v1/bundle",
        )
    assert not (tmp_path / "out").exists()
    different = deepcopy(CATALOG)
    different["tools"][1]["schema"]["properties"]["cents"] = {"type": "integer"}
    dep = Deployment.create(tmp_path / "different", different, ROOT)
    result = command("serve-refunds", dep.directory, "--principal", "p", "--session", "s")
    assert result.returncode == 2 and "adapter and deployment catalog differ" in result.stderr
    assert not (dep.directory / "refunds.sqlite").exists()


@pytest.mark.live
def test_local_qwen_drafts_a_permission_without_approving(tmp_path):
    project = Project.create(tmp_path / "project", CATALOG)
    project.import_source("support.txt", "Support staff may look up an order.")
    project.translate_api(
        "http://127.0.0.1:18000/v1/chat/completions", "Qwen/Qwen3.5-4B", no_thinking=True
    )
    passage = project.state()["passages"][0]
    assert passage["decision"] is None
    assert passage["history"][-1]["detail"]["clauses"] == ["Permit lookup."]


def test_dollar_thresholds_surface_unit_errors_without_rounding(tmp_path):
    project = Project.create(tmp_path / "project", CATALOG)
    project.import_source(
        "finance", "Compare $500 and $1,000.00. Check $500.001. Exclude $1 million."
    )
    packet = project.packet()
    assert packet["passages"][0]["usd_literals"] == [
        {"literal": "$500", "cents": 50000},
        {"literal": "$1,000.00", "cents": 100000},
        {"literal": "$500.001", "cents": None},
    ]
    wrong = "Require approval for refund when amount_cents exceeds 500."
    project.draft(
        {
            "revision": packet["revision"],
            "drafts": [{"passage": "s1.l1", "clauses": [wrong], "questions": []}],
        }
    )
    detail = project.state()["passages"][0]["history"][-1]["detail"]
    assert detail["clauses"] == [wrong]
    assert "$500 = 50000 cents" in detail["unit_checks"][0]
    assert "$500.001 needs a rounding decision" in dashboard(project)
    assert project.state()["passages"][0]["decision"] is None
