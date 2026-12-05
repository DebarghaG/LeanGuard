# Assess a procedure before enforcing it

AWS Greenlight drafts Dogwood policies from procedures and recorded calls, checks them against a tool schema, simulates decisions, and uses automated reasoning to look for policy gaps. An operator reviews the resulting policy set before applying it to AgentCore or Strands Box. Its findings depend on the tool and session model, and its analyzer can return an inconclusive answer. [AWS overview](https://docs.aws.amazon.com/greenlight/latest/userguide/what-is-greenlight.html) · [Analyzer assumptions](https://docs.aws.amazon.com/greenlight/latest/userguide/limitations.html)

This prototype runs locally with LeanGuard, Lake and Python. A catalog pins tool names, argument schemas and units. A procedure produces both an editable proposal and safety claims against which you can check a different candidate. The compiled Lean pack makes the replay and runtime decisions.

| Greenlight capability | LeanGuard prototype |
| --- | --- |
| Author from a procedure | Parse five sentence templates into source-linked rules. A coding agent or human can draft these from a longer procedure for review. |
| Learn from recorded sessions | Suggest prior-success clauses that recur across multiple sessions, with the number of requests and sessions supporting each suggestion. |
| Validate tool and field references | Validate action scopes and tool schemas. Every threshold must name a required integer field on each affected tool. |
| Simulate historical calls | Replay normalized scenarios on the candidate binary, retaining historical outcomes and reporting incomplete evidence. |
| Analyze the policy set | Look for reachable calls, prove unreachability where possible, and identify exact duplicate rules and simple unconditional permits. |
| Check a safety property | Generate a theorem about admission under the actual compiled pack for every context and history. Lean checks the proof and audits its axioms. |
| Exercise example sessions | Generate boundary, approval and successful-observation cases. Replay each prerequisite before using its success in a reachability witness. |
| Review and use the result | Bind the procedure, proof source, results and executable to one local review bundle. A trusted host can load an accepted artifact. |

## Path to the full operator workflow

The AWS tutorial takes an operator through target selection, source collection, clarifications, decisions, approval and enforcement. The following milestones describe what it would take to provide that experience for an open agent stack. [AWS getting-started walkthrough](https://docs.aws.amazon.com/greenlight/latest/userguide/getting-started.html)

| Milestone | Reuse from LeanGuard | Work to reach the tutorial experience |
| --- | --- | --- |
| Select an agent and sources | Tool catalog, coding-agent skill, local procedures, journal exports | Discover live MCP tool schemas, import source passages and persist a resumable project per agent. |
| Resolve intent | Stable rule IDs, typed conditions and source lines | Have a model propose translations with citations. Record human decisions on conflicting sources, ambiguous units and facts only the agent supplies. Retain omitted and unenforceable requirements in the report. |
| Review decisions | Compiled candidate, Lean obligations, assumption reports, replay and counterexamples | Show the impact of retaining or dropping a rule, keep a decision history and extend analysis to a published set of temporal operators, field correlations and time windows. |
| Approve and roll out | Review bound to an executable digest, native host and durable journal | Build a version registry and one deployment adapter. Run the candidate alongside the active policy, compare decisions, promote atomically and rehearse rollback across restarts. |
| Inspect the deployed stack | Application-side enforcement and recorded decisions | Add dashboards and target-specific checks for credentials and alternate network paths. AWS IAM and VPC results require access to AWS configuration. Kubernetes and other targets need their own sources of authority and reachability data. |

A practical next acceptance test is an MCP refund agent already running an approved version: import its tools and history, resolve who can approve a refund, observe the candidate's decisions under traffic, promote that exact candidate and restore the previous version. Testing each supported target this way is the basis for a deployment-parity claim. Arbitrary prose and incomplete backend evidence can still leave individual requirements unresolved.

## Run the refund example

Use a source checkout with the pinned toolchain and Python environment from the repository setup. Run these commands from the repository root. The final argument before `--project` names a new directory.

```sh
demo=examples/policy_assessment
.venv/bin/python -m leanguard.policy_cli propose "$demo/tools.json" "$demo/procedure.txt"
.venv/bin/python -m leanguard.policy_cli assess "$demo/tools.json" "$demo/procedure.txt" \
  runs/refund-assessment --project . > /tmp/refund-assessment.json
```

The example permits refunds and requires approval when the normalized `amount_cents` exceeds 50,000. The generated cases admit a refund at 50,000, deny 50,001 with an empty history, and admit 50,001 after a matching confirmation. The separate proof quantifies over all integer amounts above 50,000 and every history. The example also proves that `erase_account` cannot be admitted.

To try a regression, change the candidate's limit by one cent while keeping the original procedure as the independent check.

```sh
.venv/bin/python - <<'PY'
import json
from pathlib import Path
policy = json.loads(Path("runs/refund-assessment/build/policy.json").read_text())
policy["rules"][1]["condition"]["left"]["limit"] = 50001
Path("/tmp/refund-candidate.json").write_text(json.dumps(policy))
PY
.venv/bin/python -m leanguard.policy_cli assess "$demo/tools.json" "$demo/procedure.txt" \
  runs/refund-regression --project . --candidate /tmp/refund-candidate.json
```

This command exits with 1. Its counterexample contains the admitted request for 50,001 cents and the empty history needed to reproduce it. Exit 0 means all procedure checks passed. Exit 2 signals an inconclusive assessment or a CLI input error. A completed assessment writes `bundle/assessment.json`, including on a failed or inconclusive check. A build error stops assessment.

## Write a procedure

Use one sentence per line and the tool and field spellings in the catalog. Blank lines are allowed. An unsupported sentence stops proposal generation with its line number.

```text
Permit lookup.
Permit refund.
Forbid erase_account.
Require approval for lookup.
Require approval for refund when amount_cents exceeds 50000.
Require a successful lookup before refund.
```

`Permit` gives the candidate an unconditional permit rule. The corresponding assessment asks whether at least one valid session can reach the tool after applying the whole pack. `Forbid` asks whether any admission is possible. The other templates state necessary conditions on admission. Thresholds use integer arithmetic and a strict upper boundary. The schema and the adapter must agree on the meaning of a cent.

Approval uses LeanGuard's matching, unrevoked, unused confirmation. The application must authenticate whoever is authorized to give it. A procedure requiring a **manager** therefore also needs a manager-only approval provider. An observation requires a successful earlier call on the same resource in the same principal, session and workflow. Its business meaning depends on what a successful backend call establishes.

The parser accepts up to 32 clauses and the authoring format accepts up to 100 tools. The controlled grammar covers single-agent sessions. Free-form interpretation and delegation-specific replay require separate workflows. For other temporal constraints, the existing authoring format also supports quotas, time-limited approval, single-flight and Boolean combinations in the candidate. [Authoring format](policy-authoring.md)

## Use recorded sessions

`discover` reads a chronological JSONL export from `GuardHost.events()`. For each target tool, it looks for an earlier request, dispatch and success of the same prior tool on the same resource, principal and session. A suggestion must occur before every eligible request for that target across at least two distinct sessions. An operator can compare the proposed clause with the written procedure. The number of supporting sessions measures how often the ordering occurred, without establishing a business requirement.

```sh
.venv/bin/python -m leanguard.policy_cli discover events.jsonl
.venv/bin/python -m leanguard.policy_cli assess "$demo/tools.json" "$demo/procedure.txt" \
  runs/refund-history --project . --events events.jsonl
```

For a partial export, add `--incomplete-history`. Discovery excludes requests with incomplete evidence. Replay reports their assessments as `insufficient_evidence`. Exported requests receive sequential case IDs so you can look them up by position. Both commands accept at most 200 requests per export. You can also supply a versioned scenario corpus with per-case completeness via `--recordings`. [Scenario format](policy-review.md#scenarios)

## Read the evidence

- A **verified** safety check includes the Lean source of the theorem and its axiom audit. The claim is conditional on the catalog, normalization, trusted history and the deployed host. If the tool is unreachable, the safety implication holds vacuously. Read `action_reachability` and `guarded_example` beside each requirement.
- **Not verified** includes an admitted native example that violates the formalized clause. **Inconclusive** means the proof tactic and the available examples did not settle it. The search uses a 30-second limit per proof and up to 200 generated scenarios. It can miss feasible sessions.
- A tool marked **reachable** has a native witness with an admitted prefix, assuming the illustrated approvals and successful outcomes are possible. **Unreachable** carries a proof that any admission would imply False. An individual example can replay as allowed under an assumed history whose prerequisite was denied. Its `admitted_prefix` flag identifies this case.
- Duplicate findings cover equal effects, action sets and conditions. Removing one such rule preserves admission and can change diagnostic rule IDs. An `unconditional_for_valid_inputs` finding identifies a tool governed only by unconditional permits and its input schema. More general equivalences can go undetected.
- The historical simulation reports each case ID and assessment. Recorded outcomes stay in the history after a simulated denial. These cases describe the impact on recorded calls. Generated sessions with checked prefixes supply counterexamples and reachability witnesses.
- The report includes generated fixture inputs and the procedure. The historical summary includes case IDs and a corpus digest. Keep private recordings for replay. For chronological JSONL exported from `GuardHost.events()`, the existing `leanguard replay` command also accepts `--binary runs/refund-assessment/bundle/policy-engine`.

## Enforce a reviewed artifact

Assessment stops at a review bundle. A trusted operator can inspect `bundle/assessment.json`, `Policy.lean` and the executable digest, then use `review-key`, `review` and `verify-review`. The local review authenticates the operator's decision for those exact files. Changes invalidate the review. For enforcement, pass the verified binary to `GuardHost` with the trusted adapter, approval provider and a fresh journal. Rollback selects a previously accepted bundle and its matching journal or a fresh lifecycle. [Review and activation](policy-review.md#publication-and-activation)

Cloud deployment, IAM and network analysis, and a log-only gateway mode are outside the prototype. LeanGuard's offline replay supports evaluating impact before any live policy change.
