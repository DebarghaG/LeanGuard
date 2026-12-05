"""Offline procedure assessment using Lean proofs and replay on the compiled candidate."""

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .engine import canonical, digest
from .policy_authoring import compile_document, validate_document
from .policy_review import create_bundle, run_scenarios, verify_bundle

NAME = r"([A-Za-z][A-Za-z0-9_.-]{0,127})"
GRAMMAR = {
    "correlated": rf"Require a successful {NAME} returning {NAME} true for the same {NAME} within ([0-9]{{1,16}}) seconds before {NAME}\.",
    "permit": rf"Permit {NAME}\.",
    "forbid": rf"Forbid {NAME}\.",
    "approval": rf"Require approval for {NAME}\.",
    "threshold": rf"Require approval for {NAME} when {NAME} exceeds ([0-9]{{1,16}})\.",
    "observation": rf"Require a successful {NAME} before {NAME}\.",
}


@dataclass(frozen=True)
class Clause:
    id: str
    text: str
    kind: str
    action: str
    field: str = ""
    limit: int = 0
    prior: str = ""
    flag: str = ""

    def rule(self):
        condition = {"kind": "always"}
        if self.kind in {"approval", "threshold"}:
            condition = {"kind": "approval", "seconds": None}
            if self.kind == "threshold":
                bound = {"kind": "integer_at_most", "field": self.field, "limit": self.limit}
                condition = {"kind": "any", "left": bound, "right": condition}
        elif self.kind == "correlated":
            condition = {
                "kind": "correlated_success",
                "action": self.prior,
                "field": self.field,
                "flag": self.flag,
                "seconds": self.limit,
            }
        elif self.kind == "observation":
            condition = {"kind": "observation", "actions": [self.prior]}
        return {
            "id": self.id,
            "effect": self.kind if self.kind in {"permit", "forbid"} else "require",
            "actions": [self.action],
            "condition": condition,
            "source": self.text,
        }


def parse_procedure(text):
    clauses = []
    for line, source in enumerate(text.splitlines(), 1):
        source = source.strip()
        if not source:
            continue
        for kind, pattern in GRAMMAR.items():
            if match := re.fullmatch(pattern, source):
                if kind == "correlated":
                    clauses.append(
                        Clause(
                            f"line.{line}",
                            source,
                            kind,
                            match[5],
                            field=match[3],
                            limit=int(match[4]),
                            prior=match[1],
                            flag=match[2],
                        )
                    )
                    break
                action = match[2] if kind == "observation" else match[1]
                clauses.append(
                    Clause(
                        f"line.{line}",
                        source,
                        kind,
                        action,
                        field=match[2] if kind == "threshold" else "",
                        limit=int(match[3]) if kind == "threshold" else 0,
                        prior=match[1] if kind == "observation" else "",
                    )
                )
                break
        else:
            raise ValueError(f"Unsupported procedure at line {line}: {source}")
    if not 1 <= len(clauses) <= 32:
        raise ValueError("Supply between 1 and 32 procedure clauses")
    return clauses


def propose(catalog, clauses):
    if not isinstance(catalog, dict) or set(catalog) != {"name", "units", "tools"}:
        raise ValueError("A catalog needs name, units and tools")
    return validate_document(
        {
            **catalog,
            "format": "leanguard.policy",
            "version": 1,
            "rules": [c.rule() for c in clauses],
        }
    )


def _sample(schema):
    if "enum" in schema:
        return schema["enum"][0]
    if schema["type"] == "object":
        return {key: _sample(schema["properties"][key]) for key in schema["required"]}
    return {
        "array": [],
        "string": "example",
        "integer": 0,
        "number": 0,
        "null": None,
        "boolean": False,
    }[schema["type"]]


def _event(action, arguments, time):
    return {
        "kind": "request",
        "action": action,
        "input": arguments,
        "facts": {},
        "amount": 0,
        "time": time,
        "principal": "fixture-user",
        "session": "fixture-session",
        "resource": "fixture-resource",
        "id": f"call-{time}",
        "binding": f"binding-{time}",
    }


def _prerequisite_order(action, clauses):
    order = []
    visiting = set()

    def visit(name):
        if name in visiting:
            return False
        if name in order:
            return True
        visiting.add(name)
        for c in clauses:
            if c.action == name and c.kind in {"observation", "correlated"} and not visit(c.prior):
                return False
        visiting.remove(name)
        order.append(name)
        return True

    return order if visit(action) else []


def _examples(clauses, tools):
    inputs = {tool["name"]: _sample(tool["schema"]) for tool in tools}
    outputs = {
        tool["name"]: _sample(tool["result_schema"]) if "result_schema" in tool else {}
        for tool in tools
    }
    cases, needs = [], {}

    def add(label, request, history=(), *, prerequisite=None):
        cases.append(
            {
                "id": label,
                "request": request,
                "history": list(history),
                "history_complete": True,
                "missing_evidence": [],
            }
        )
        if prerequisite is not None:
            needs[label] = prerequisite

    for clause in clauses:
        request = _event(clause.action, inputs[clause.action], 4)
        if clause.kind == "threshold":
            add(
                clause.id + ".boundary",
                {**request, "input": {**request["input"], clause.field: clause.limit}},
            )
            request = {**request, "input": {**request["input"], clause.field: clause.limit + 1}}
        alone = clause.id + ".alone"
        add(alone, request)
        if clause.kind in {"approval", "threshold", "permit"}:
            add(
                clause.id + ".approved",
                request,
                [{**request, "kind": "confirmed", "time": 3, "id": "operator-confirmation"}],
            )
        if clause.kind in {"observation", "correlated"}:
            prior = _event(clause.prior, inputs[clause.prior], 1)
            prefix = clause.id + ".prior"
            add(prefix, prior)
            add(
                clause.id + ".observed",
                request,
                [
                    prior,
                    {**prior, "kind": "dispatch", "time": 2},
                    {
                        **prior,
                        "kind": "success",
                        "time": 3,
                        "output": {
                            **outputs[clause.prior],
                            **({clause.flag: True} if clause.flag else {}),
                        },
                    },
                ],
                prerequisite=prefix,
            )
    # Also inspect declared tools that the procedure never mentions.
    represented = {case["request"]["action"] for case in cases}
    for name in sorted(inputs.keys() - represented):
        add("tool." + name, _event(name, inputs[name], 1))
    # Exercise interacting rules along one complete session. Each intermediate request
    # must itself be admitted before its synthetic success may support a witness.
    for action in sorted({c.action for c in clauses if c.kind in {"observation", "correlated"}}):
        order = _prerequisite_order(action, clauses)
        if not order or len(cases) + len(order) + 1 > 200:
            continue
        history, previous = [], None
        for index, name in enumerate(order):
            label = f"workflow.{action}.{index}"
            args = dict(inputs[name])
            for c in clauses:
                if c.action == name and c.kind == "threshold":
                    args[c.field] = max(args[c.field], c.limit + 1)
            time = len(history) + 2
            request = _event(name, args, time)
            if name == action:
                add(label + ".unapproved", request, history, prerequisite=previous)
            history.append(
                {**request, "kind": "confirmed", "time": time - 1, "id": f"approval-{index}"}
            )
            add(label, request, history, prerequisite=previous)
            history.extend(
                [
                    request,
                    {**request, "kind": "dispatch", "time": time + 1},
                    {
                        **request,
                        "kind": "success",
                        "time": time + 2,
                        "output": {
                            **outputs[name],
                            **{
                                c.flag: True
                                for c in clauses
                                if c.kind == "correlated" and c.prior == name
                            },
                        },
                    },
                ]
            )
            previous = label
    # Mutate one condition at a time with the same admitted prerequisite. Keep space
    # for examples of every tool and the multi-step workflow before adding variants.
    for clause in (c for c in clauses if c.kind == "correlated"):
        prior = _event(clause.prior, inputs[clause.prior], 1)
        request = _event(clause.action, inputs[clause.action], 4)
        success = {**prior, "kind": "success", "time": 3}
        truth = {**outputs[clause.prior], clause.flag: True}
        for label, arguments, output, time in (
            ("wrong-id", {**request["input"], clause.field: "different"}, truth, 3),
            ("false-flag", request["input"], {**truth, clause.flag: False}, 3),
            (
                "missing-flag",
                request["input"],
                {k: v for k, v in truth.items() if k != clause.flag},
                3,
            ),
            ("expires-at", request["input"], truth, 3 + clause.limit),
            ("expired", request["input"], truth, 4 + clause.limit),
        ):
            if len(cases) >= 200:
                break
            add(
                f"{clause.id}.{label}",
                {**request, "input": arguments, "time": time},
                [prior, {**prior, "kind": "dispatch", "time": 2}, {**success, "output": output}],
                prerequisite=clause.id + ".prior",
            )
    return {"format": "leanguard.scenarios", "version": 1, "cases": cases}, needs


def _violates(clause, case):
    """Sufficient counterexamples in the complete, generated single-resource fixtures."""
    request, history = case["request"], case["history"]
    if request["action"] != clause.action:
        return False
    if clause.kind == "forbid":
        return True
    if clause.kind == "correlated":
        return not any(
            e["kind"] == "success"
            and e["action"] == clause.prior
            and e["input"][clause.field] == request["input"][clause.field]
            and e.get("output", {}).get(clause.flag) is True
            and 0 <= request["time"] - e["time"] <= clause.limit
            for e in history
        )
    if clause.kind == "observation":
        return not any(e["kind"] == "success" and e["action"] == clause.prior for e in history)
    if clause.kind == "threshold" and request["input"][clause.field] <= clause.limit:
        return False
    return not any(e["kind"] == "confirmed" and e["binding"] == request["binding"] for e in history)


def _theorem(action, clause):
    # Identifiers are validated by the grammar/catalog. JSON quoting is also Lean string quoting.
    target = "False"
    binders, simplify, introduction = "", "", ""
    if clause and clause.kind in {"threshold", "approval"}:
        target = "evaluate (atomValue ctx) confirmed ctx.history = true"
        if clause.kind == "threshold":
            field = json.dumps(clause.field)
            binders = (
                f"    (n : Int) (read : (Data.field ctx.arguments {field} >>= Lean.Json.getInt?) = .ok n)\n"
                f"    (above : n > {clause.limit})\n"
            )
            simplify = f", evaluate_integerAtMost ctx {field} _ n read"
    elif clause and clause.kind == "correlated":
        args = " ".join(map(json.dumps, (clause.prior, clause.field, clause.flag, clause.limit)))
        target = f"HasCorrelatedSuccess ctx {args}"
        introduction = f"  apply observedResult_sound ctx {args}\n"
    elif clause and clause.kind == "observation":
        target = (
            f"evaluate (atomValue ctx) (observed [{json.dumps(clause.prior)}]) ctx.history = true"
        )
    return f"""import Policy
import LeanGuard.Audit
open LeanGuard WorkbenchPolicy

set_option linter.unusedSimpArgs false
theorem assessmentClaim (ctx : Context) (scope : ctx.request.action = {json.dumps(action)})
{binders}    (allowed : (decidePolicy pack ctx).allow = true) :
    {target} := by
{introduction}  have admission := decision_sound pack ctx allowed
  rw [scope] at admission
  simp +decide [pack, withSchemas, authorize, permitted, requirementsMet, forbidden,
    permit, require, forbid, Rule.applies, evaluate.eq_2, evaluate.eq_3, evaluate.eq_4,
    evaluate.eq_5, evaluate.eq_6{simplify}] at admission <;> grind

run_cmd LeanGuard.Audit.check #[``assessmentClaim] #[]
"""


def _prove(build, name, action, clause=None):
    source = _theorem(action, clause)
    path = build / f"Check_{name}.lean"
    path.write_text(source)
    try:
        result = subprocess.run(
            ["lake", "env", "lean", path.name],
            cwd=build,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"checked": False, "reason": "Proof search timed out", "source": source}
    if result.returncode:
        return {
            "checked": False,
            "reason": "Lean did not establish the claim",
            "diagnostic": (result.stdout + result.stderr)[-2000:],
            "source": source,
        }
    return {"checked": True, "source": source}


def _duplicates(rules):
    seen, duplicates = {}, []
    for rule in rules:
        key = canonical([rule["effect"], sorted(rule["actions"]), rule["condition"]])
        if key in seen:
            duplicates.append({"rule": rule["id"], "same_decision_as": seen[key]})
        else:
            seen[key] = rule["id"]
    return duplicates


def assess(
    catalog,
    procedure,
    directory,
    project,
    *,
    candidate=None,
    recordings=None,
    source_review=None,
    baseline=None,
):
    clauses = parse_procedure(procedure)
    proposal = propose(catalog, clauses)
    candidate = proposal if candidate is None else validate_document(candidate)
    if any(candidate[key] != proposal[key] for key in catalog):
        raise ValueError("Candidate must use the same catalog, domain and adapter units")
    if baseline is not None:
        baseline = Path(baseline).resolve()
        old = verify_bundle(baseline)
        previous = json.loads((baseline / "policy.json").read_text())
        if any(previous[k] != candidate[k] for k in ("name", "units", "tools")):
            raise ValueError("Comparison requires the same domain, units and tool schemas")
    generated, prerequisites = _examples(clauses, candidate["tools"])
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=False)
    build = directory / "build"
    artifact = compile_document(candidate, build, project)
    domain, binary = candidate["name"], artifact["binary"]
    native = run_scenarios(binary, domain, generated)
    verdicts = {case["id"]: case["assessment"] for case in native["cases"]}
    admitted = {}
    witnesses = {}
    for case in generated["cases"]:
        key = case["id"]
        if verdicts[key] == "allowed" and (
            key not in prerequisites or prerequisites[key] in admitted
        ):
            admitted[key] = case
            witnesses.setdefault(case["request"]["action"], key)

    tools = {}
    for index, tool in enumerate(candidate["tools"]):
        action = tool["name"]
        if action in witnesses:
            tools[action] = {
                "status": "reachable",
                "example": witnesses[action],
                "evidence": "synthetic native replay",
            }
        else:
            proof = _prove(build, f"tool_{index}", action)
            tools[action] = {
                "status": "unreachable" if proof["checked"] else "inconclusive",
                "proof": proof,
            }
        applicable = [r for r in candidate["rules"] if action in r["actions"]]
        # Sufficient structural check for unconditional access on schema-valid inputs.
        if applicable and all(
            r["effect"] == "permit" and r["condition"] == {"kind": "always"} for r in applicable
        ):
            tools[action]["unconditional_for_valid_inputs"] = True

    checks = []
    for index, clause in enumerate(clauses):
        check = {"id": clause.id, "source": clause.text, "action": clause.action}
        if clause.kind == "permit":
            check.update(tools[clause.action])
        elif witness := next((case for case in admitted.values() if _violates(clause, case)), None):
            check.update(status="not_verified", counterexample=witness)
        else:
            proof = _prove(build, f"clause_{index}", clause.action, clause)
            check.update(status="verified" if proof["checked"] else "inconclusive", proof=proof)
        if clause.kind in {"approval", "observation", "threshold", "correlated"}:
            check["action_reachability"] = tools[clause.action]["status"]
            check["guarded_example"] = next(
                (
                    key
                    for key, case in admitted.items()
                    if case["request"]["action"] == clause.action
                    and (
                        clause.kind != "threshold"
                        or case["request"]["input"][clause.field] > clause.limit
                    )
                    and not _violates(clause, case)
                ),
                None,
            )
        checks.append(check)

    statuses = {check["status"] for check in checks}
    status = (
        "failed"
        if statuses & {"not_verified", "unreachable"}
        else "inconclusive"
        if "inconclusive" in statuses
        else "passed"
    )
    report = {
        "format": "leanguard.assessment",
        "version": 1,
        "status": status,
        "procedure": procedure,
        "engine_sha256": native["engine_sha256"],
        "candidate_sha256": digest(candidate),
        "checks": checks,
        "tools": tools,
        "duplicate_rules": _duplicates(candidate["rules"]),
        "examples": [
            {
                "case": case,
                "assessment": verdicts[case["id"]],
                "admitted_prefix": case["id"] not in prerequisites
                or prerequisites[case["id"]] in admitted,
            }
            for case in generated["cases"]
        ],
        "assumptions": artifact["inspection"]["deployment_assumptions"]
        + [
            "Approval is supplied by the trusted operator for this binding; manager roles are external.",
            "Reachability examples assume the stated approvals and successful tool outcomes are possible.",
            "Proofs concern normalized contexts and the pinned Lean compiler, dependencies and local build.",
        ],
    }
    if source_review is not None:
        report["source_review"] = source_review
        obligations = source_review.get("obligation_sources", {})
        report["source_coverage"] = [
            {
                "passage": p["id"],
                "decision": (p["decision"] or {}).get("status"),
                "current": p["current"],
                "findings": [
                    {"clause": c["id"], "status": c["status"]}
                    for c in checks
                    if obligations.get(c["id"]) == p["id"]
                ],
            }
            for p in source_review["passages"]
        ]
    corpus = generated if recordings is None else recordings
    if baseline is not None:
        before = run_scenarios(baseline / "policy-engine", domain, corpus)
        if before["engine_sha256"] != old["manifest"]["engine_sha256"]:
            raise ValueError("Baseline executable changed during comparison")
        after = native if recordings is None else run_scenarios(binary, domain, corpus)
        report["impact"] = {
            "baseline_bundle": old["bundle_sha256"],
            "corpus": digest(corpus),
            "compared": len(before["cases"]),
            "changes": [
                {"id": a["id"], "before": a["assessment"], "after": b["assessment"]}
                for a, b in zip(before["cases"], after["cases"], strict=True)
                if a["assessment"] != b["assessment"]
            ],
        }
    report["review_corpus_sha256"] = digest(corpus)
    report["review_corpus_source"] = "generated" if recordings is None else "recordings"
    create_bundle(build, directory / "bundle", corpus, assessment=report)
    return json.loads((directory / "bundle/assessment.json").read_text())
