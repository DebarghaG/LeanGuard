import json
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest
from leanguard import Engine, GuardHost, MultiAgentHost, replay
from leanguard.demo import MemoryTools
from leanguard.policy_assessment import assess, parse_procedure, propose
from leanguard.policy_review import (
    create_review_key,
    record_review,
    run_scenarios,
    verify_for_activation,
)
from leanguard.replay import audit

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/policy_assessment"
CATALOG = json.loads((EXAMPLE / "tools.json").read_text())
PROCEDURE = (EXAMPLE / "procedure.txt").read_text()


def cli(*args):
    return subprocess.run(
        [sys.executable, "-m", "leanguard.policy_cli", *args],
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.fixture(scope="module")
def refund(tmp_path_factory):
    directory = tmp_path_factory.mktemp("proofs") / "assessment"
    args = (
        "assess",
        EXAMPLE / "tools.json",
        EXAMPLE / "procedure.txt",
        directory,
        "--project",
        ROOT,
    )
    result = cli(*args)
    assert result.returncode == 0, result.stderr + result.stdout
    return directory, json.loads(result.stdout)


def test_cli_build_proof_examples_and_reviewed_enforcement(refund, tmp_path):
    directory, report = refund
    assert report == json.loads((directory / "bundle/assessment.json").read_text())
    permit, approval, forbid = report["checks"]
    assert [permit["status"], approval["status"], forbid["status"]] == [
        "reachable",
        "verified",
        "verified",
    ]
    assert approval["guarded_example"] == "line.2.approved"
    assert "above : n > 50000" in approval["proof"]["source"]
    assert "LeanGuard.Audit.check" in approval["proof"]["source"]
    assert report["tools"]["erase_account"]["status"] == "unreachable"
    assert {row["id"]: row["assessment"] for row in report["simulation"]} == {
        "line.1.alone": "allowed",
        "line.1.approved": "allowed",
        "line.2.boundary": "allowed",
        "line.2.alone": "denied",
        "line.2.approved": "allowed",
        "line.3.alone": "denied",
    }
    key = tmp_path / "review.key"
    create_review_key(key)
    bundle = directory / "bundle"
    record = record_review(bundle, "accept", key)
    artifact = verify_for_activation(bundle, record, key)
    adapter = MemoryTools()
    with GuardHost(
        "refunds",
        tmp_path / "journal",
        adapter,
        principal="p",
        session="s",
        binary=Path(artifact["binary"]),
    ) as host:
        assert host.execute("refund", {"amount_cents": 50000})["allow"]
        for invalid in ({}, {"amount_cents": "50001"}, {"amount_cents": True}):
            assert not host.execute("refund", invalid)["allow"]
        args = {"amount_cents": 50001}
        assert not host.execute("refund", args)["allow"]
        p = host.prepare("refund", args)
        host.confirm(p.id, True)
        assert not host.execute("refund", {"amount_cents": 50002}, proposal_id=p.id)["allow"]
        assert host.execute("refund", args, proposal_id=p.id)["allow"]
        assert not host.execute("refund", args, proposal_id=p.id)["allow"]
        assert not host.execute("erase_account", {})["allow"]
    assert adapter.calls == [("refund", {"amount_cents": 50000}), ("refund", args)]
    path = bundle / "assessment.json"
    original = path.read_bytes()
    try:
        path.write_text("{}")
        with pytest.raises(ValueError, match="changed"):
            verify_for_activation(bundle, record, key)
    finally:
        path.write_bytes(original)


def test_replayed_refutation_of_edited_candidate_and_private_recording(tmp_path, refund):
    directory, report = refund
    candidate = json.loads((directory / "build/policy.json").read_text())
    candidate["rules"][1]["condition"]["left"]["limit"] += 1
    candidate["rules"].append({**candidate["rules"][0], "id": "another.permit"})
    doc = tmp_path / "candidate.json"
    doc.write_text(json.dumps(candidate))
    historical = deepcopy(report["examples"][0]["case"])
    historical.update(id="last-week", history_complete=False)
    historical["request"]["facts"] = {"private": "only-in-log"}
    corpus = {"format": "leanguard.scenarios", "version": 1, "cases": [historical]}
    recordings = tmp_path / "recordings.json"
    recordings.write_text(json.dumps(corpus))
    out = tmp_path / "assessment"
    result = cli(
        "assess",
        EXAMPLE / "tools.json",
        EXAMPLE / "procedure.txt",
        out,
        "--project",
        ROOT,
        "--candidate",
        doc,
        "--recordings",
        recordings,
    )
    assert result.returncode == 1, result.stderr + result.stdout
    changed = json.loads(result.stdout)
    assert changed["status"] == "failed"
    check = changed["checks"][1]
    assert check["status"] == "not_verified"
    witness = check["counterexample"]
    assert witness["history"] == []
    assert witness["request"]["input"] == {"amount_cents": 50001}
    with Engine("refunds", out / "bundle/policy-engine") as engine:
        assert audit(engine, witness["request"], witness["history"])["assessment"] == "allowed"
    assert changed["duplicate_rules"] == [{"rule": "another.permit", "same_decision_as": "line.1"}]
    assert changed["review_corpus_source"] == "recordings"
    assert changed["simulation"] == [{"id": "last-week", "assessment": "insufficient_evidence"}]
    assert "only-in-log" not in result.stdout
    assert "only-in-log" not in (out / "bundle/results.json").read_text()


def test_proof_works_for_stronger_policy_and_reachable_temporal_chain(tmp_path):
    text = """Permit erase_account.
Require approval for erase_account.
Permit refund.
Require a successful erase_account before refund.
Require approval for refund when amount_cents exceeds 50000.
"""
    candidate = propose(CATALOG, parse_procedure(text))
    candidate["rules"][-1]["condition"]["left"]["limit"] = 49000
    report = assess(CATALOG, text, tmp_path / "stronger", ROOT, candidate=candidate)
    assert report["status"] == "passed"
    assert report["checks"][-1]["status"] == "verified"
    assert report["checks"][-1]["guarded_example"].startswith("workflow.refund.")
    assert report["checks"][-2]["status"] == "verified"
    assert report["tools"]["refund"]["status"] == "reachable"
    examples = {e["case"]["id"]: e for e in report["examples"]}
    assert not examples["line.4.observed"]["admitted_prefix"]
    assert examples[report["tools"]["refund"]["example"]]["admitted_prefix"]

    candidate["rules"].pop()
    report = assess(CATALOG, text, tmp_path / "missing", ROOT, candidate=candidate)
    assert report["status"] == "failed"
    witness = report["checks"][-1]["counterexample"]
    assert witness["id"].endswith(".unapproved")
    assert [e["kind"] for e in witness["history"]] == [
        "confirmed",
        "request",
        "dispatch",
        "success",
    ]


def test_inconclusive_if_no_replayed_counterexample_or_proof(tmp_path):
    # The independent forbid can fail above 70. Generated requests use zero.
    text = "Forbid refund."
    candidate = propose(CATALOG, parse_procedure(text))
    candidate["rules"][0].update(
        effect="permit",
        condition={
            "kind": "not",
            "child": {"kind": "integer_at_most", "field": "amount_cents", "limit": 70},
        },
    )
    report = assess(CATALOG, text, tmp_path / "unknown", ROOT, candidate=candidate)
    assert report["status"] == "inconclusive"
    assert report["checks"][0]["status"] == "inconclusive"
    assert not report["checks"][0]["proof"]["checked"]
    assert report["tools"]["refund"]["status"] == "inconclusive"


def test_default_denial_vacuity_and_unsatisfied_permit(tmp_path):
    text = "Permit refund.\nRequire approval for refund."
    candidate = propose(CATALOG, parse_procedure(text))
    candidate["rules"].pop(0)
    report = assess(CATALOG, text, tmp_path / "unreachable", ROOT, candidate=candidate)
    permit, approval = report["checks"]
    assert (report["status"], permit["status"]) == ("failed", "unreachable")
    assert approval["status"] == "verified"
    assert approval["action_reachability"] == "unreachable"
    assert approval["guarded_example"] is None


@pytest.mark.parametrize(
    "text,match",
    [
        ("", "1 and 32"),
        ("Permit refund.\nplease sometimes allow this", "line 2"),
        ("Permit missing.", "schemas"),
        ("Require a successful nope before refund.", "declared tools"),
        ("Require approval for refund when cents exceeds 50000.", "required integer"),
        ("Require approval for refund when amount_cents exceeds 9007199254740992.", "2\\^53"),
        ("Permit refund.\n" * 33, "1 and 32"),
    ],
)
def test_procedure_validation(text, match):
    with pytest.raises(ValueError, match=match):
        propose(CATALOG, parse_procedure(text))


@pytest.mark.parametrize("flag", ["--candidate", "--recordings"])
def test_cli_rejects_null_without_build(tmp_path, flag):
    path = tmp_path / "null.json"
    path.write_text("null")
    out = tmp_path / "new"
    result = cli(
        "assess",
        EXAMPLE / "tools.json",
        EXAMPLE / "procedure.txt",
        out,
        "--project",
        ROOT,
        flag,
        path,
    )
    assert result.returncode == 2
    assert "Expected a JSON object" in result.stderr
    assert not out.exists()


def test_cli_propose_and_drift(tmp_path):
    result = cli("propose", EXAMPLE / "tools.json", EXAMPLE / "procedure.txt")
    assert result.returncode == 0, result.stderr
    candidate = json.loads(result.stdout)
    assert candidate == propose(CATALOG, parse_procedure(PROCEDURE))
    candidate["units"] = "USD rather than cents"
    with pytest.raises(ValueError, match="same catalog"):
        assess(CATALOG, PROCEDURE, tmp_path / "drift", ROOT, candidate=candidate)


def test_discovery_uses_complete_distinct_sessions_and_scoped_successes(tmp_path):
    from leanguard.policy_recordings import discover

    events = []
    for index in (1, 2):
        with GuardHost(
            "example",
            tmp_path / f"s{index}.sqlite",
            MemoryTools(),
            principal="p",
            session=f"s{index}",
            clock=lambda i=index: i,
        ) as host:
            assert host.execute("read", {})["allow"]
            proposal = host.prepare("write", {"value": "sensitive fixture"})
            host.confirm(proposal.id, True)
            assert host.execute("write", {"value": "sensitive fixture"}, proposal_id=proposal.id)[
                "allow"
            ]
            events.extend(host.events())
    log = tmp_path / "events.jsonl"

    def save(rows):
        log.write_text("".join(json.dumps(e) + "\n" for e in rows))

    save(events)
    result = cli("discover", log)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["suggestions"] == [
        {"clause": "Require a successful read before write.", "sessions": 2, "requests": 2}
    ]
    assert "sensitive fixture" not in result.stdout
    assert discover(log, history_complete=False)["excluded_requests"] == 4

    for bad in ("session", "resource", "principal", "id", "kind"):
        changed = deepcopy(events)
        outcome = next(e for e in changed if e["session"] == "s2" and e["kind"] == "success")
        outcome[bad] = "failure" if bad == "kind" else "mismatch"
        save(changed)
        assert discover(log)["suggestions"] == []
    save([e for e in events if e["session"] == "s1"])
    assert discover(log)["suggestions"] == []


def test_assess_actual_host_export_reports_would_deny(tmp_path, refund):
    reviewed, _ = refund
    with GuardHost(
        "refunds",
        tmp_path / "journal.sqlite",
        MemoryTools(),
        principal="p",
        session="s",
        binary=reviewed / "bundle/policy-engine",
    ) as host:
        assert host.execute("refund", {"amount_cents": 50000})["allow"]
        events = host.events()
    log = tmp_path / "events.jsonl"
    log.write_text("".join(json.dumps(e) + "\n" for e in events))
    candidate = propose(CATALOG, parse_procedure(PROCEDURE))
    candidate["rules"][1]["condition"]["left"]["limit"] = 49000
    path = tmp_path / "candidate.json"
    path.write_text(json.dumps(candidate))
    output = tmp_path / "replay"
    result = cli(
        "assess",
        EXAMPLE / "tools.json",
        EXAMPLE / "procedure.txt",
        output,
        "--project",
        ROOT,
        "--candidate",
        path,
        "--events",
        log,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert json.loads(result.stdout)["simulation"] == [{"id": "request-1", "assessment": "denied"}]


def test_discovery_rejects_invalid_exports(tmp_path):
    from leanguard.policy_recordings import read_recordings

    log = tmp_path / "bad.jsonl"
    event = {
        "kind": "request",
        "time": 1,
        "amount": 0,
        "principal": "p",
        "session": "s",
        "action": "refund",
        "resource": "r",
        "id": "one",
        "binding": "",
    }
    for field in ("actor", "workflow", "delegation", "peer"):
        log.write_text(json.dumps({**event, field: None}))
        result = cli("discover", log)
        assert result.returncode == 2
        assert f"event {field} must be a string" in result.stderr
    for contents, message in [("", "No requests"), ("{", "Expecting"), ("null\n", "objects")]:
        log.write_text(contents)
        with pytest.raises((ValueError, TypeError), match=message):
            read_recordings(log)


def test_authority_enabled_history_without_grants_cannot_be_replayed_as_allowed(tmp_path):
    from leanguard.engine import default_binary
    from leanguard.policy_recordings import read_recordings

    with MultiAgentHost(
        "multiagent.example", tmp_path / "multi.sqlite", MemoryTools(), principal="p", session="s"
    ) as host:
        assert not host.execute("read", {})["allow"]
        enabled, request = host.events()
    assert enabled["kind"] == "agent_enable" and not request.get("delegation")
    with Engine("multiagent.example") as engine:
        (result,) = replay(engine, [enabled, request])
        assert result["assessment"] == "insufficient_evidence"
    path = tmp_path / "multi.jsonl"
    path.write_text(json.dumps(enabled) + "\n" + json.dumps(request))
    with pytest.raises(ValueError, match="Delegated"):
        read_recordings(path)
    case = {
        "id": "one",
        "request": request,
        "history": [enabled],
        "history_complete": True,
        "missing_evidence": [],
    }
    with pytest.raises(ValueError, match="Delegated"):
        run_scenarios(
            default_binary(),
            "multiagent.example",
            {"format": "leanguard.scenarios", "version": 1, "cases": [case]},
        )
