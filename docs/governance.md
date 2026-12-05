# Govern a local MCP agent

AWS Greenlight takes an agent from its business procedures and observed calls to a reviewed policy and a running deployment. This branch implements that workflow for an open stdio MCP refund service. The operator owns a local SQLite project and a registry of native Lean policy executables. A coding agent can use the repository skill to navigate the same commands. [AWS tutorial](https://docs.aws.amazon.com/greenlight/latest/userguide/getting-started.html) · [LeanGuard skill](../skills/leanguard-policy/SKILL.md)

## Run the whole example

From this branch, use the pinned Lean toolchain and repository Python environment. Install the optional MCP SDK and run the walkthrough in a new directory.

```sh
lake build
.venv/bin/python -m pip install -e '.[mcp]'
.venv/bin/python examples/governance/walkthrough.py runs/refund-rollout
```

The example starts real MCP subprocesses and operates on one synthetic order. Version 1 admits a refund of 50,001 cents. Version 2 requires manager approval above 50,000 cents and a successful lookup of the same order within 300 seconds. Replay identifies the historical refund that would change. While v2 runs in shadow, the refund still reaches the ledger and the journal records the disagreement. Promotion enforces v2. An out-of-band manager approves one exact refund, the service restarts, the retry succeeds once, and rollback restores v1. The demonstration scripts the human choices and creates two local test keys. [Walkthrough source](../examples/governance/walkthrough.py)

Open `runs/refund-rollout/dashboard.html` for source decisions, policy rules, findings, transitions and calls. `walkthrough.json` contains the observed outcomes. `v2/bundle/assessment.json` contains the formal claims, assumptions, counterexamples when present, source coverage and replay impact. Keep the run directory private. It includes the original passages, local keys, journal and ledger.

## Inventory and sources

A trusted operator chooses the MCP executable, its arguments and its units. Inventory initializes a client and reads all pages of the tool list. The example catalog endpoint implements discovery without ledger access. Inventory also works with other trusted stdio servers in the supported schema subset. The live deployment adapter in this branch serves the refund tools.

```sh
export PATH="$PWD/.venv/bin:$PATH"
work=$(mktemp -d)
leanguard-govern inventory --name refunds --units 'Integer USD cents' \
  -- leanguard-govern catalog-refunds > "$work/catalog.json"
leanguard-govern init "$work/project" "$work/catalog.json"
leanguard-govern import "$work/project" examples/governance/refunds.txt
leanguard-govern packet "$work/project" > "$work/packet.json"
```

Import accepts UTF-8 text, Markdown and PDFs with extractable text. PDF import uses Poppler's `pdftotext`. Citations record the original file digest and the line in extracted text. Image-only PDFs need a text transcription. A source defaults to its absolute path. Reimporting changed content creates a revision and keeps earlier decisions visible. Use `--name` to identify one logical document across paths.

Given a chronological `GuardHost.events()` JSONL file, `leanguard-govern learn PROJECT EVENTS.jsonl` imports the recurring prerequisites supported by at least two sessions. Each proposed observation includes its support counts and export digest. The operator decides whether it represents a business rule. An incomplete export can be marked with `--incomplete-history`. Use `check --events` separately to simulate actual admissions. Both commands accept a selected export of up to 200 requests. [Recording semantics](policy-assessment.md#use-recorded-sessions)

## Translate and settle clarifications

You can resolve source passages directly or ask a model to draft them. The packet includes the catalog, supported grammar, source hashes, stable passage IDs and project revision. The command translator takes this packet on stdin and returns JSON on stdout. A chat completions endpoint with JSON Schema structured output receives the catalog and cited passages. The response schema constrains citations and clause syntax. The host separately validates tool fields and coverage. Remote endpoints require HTTPS. An optional credential comes from the environment variable named by the operator. For a vLLM reasoning model such as Qwen3.5, pass `--no-thinking` to reserve the response budget for the draft.

```sh
leanguard-govern translate-api "$work/project" \
  --endpoint http://127.0.0.1:8000/v1/chat/completions --model local-model
# Alternatively, run an installed translator or import its saved response.
leanguard-govern translate "$work/project" -- /path/to/trusted-translator
leanguard-govern draft "$work/project" response.json
```

A response to `draft` carries the packet revision and one entry per current passage.

```json
{
  "revision": "<packet revision>",
  "drafts": [
    {"passage": "s1.l1", "clauses": ["Permit lookup."], "questions": ["Does the same team issue refunds?"]}
  ]
}
```

The host checks every proposed clause against the catalog. For a catalog labeled USD cents or Integer USD cents, the packet includes exact conversions for unscaled dollar literals. A draft threshold that differs from the cited amounts receives a unit check. Sub-cent values require an operator decision. The dashboard shows these checks alongside the passage, draft clauses and questions. Select a status, write the reason and edit the clauses. Download the decisions and import them together. A revision mismatch or invalid decision rejects the entire batch.

```sh
leanguard-govern dashboard "$work/project" --output "$work/clarifications.html"
# Open the HTML in a browser and choose Download decisions.
leanguard-govern decisions "$work/project" /path/to/decisions.json
leanguard-govern status "$work/project"
```

For terminal review, use `decide PROJECT PASSAGE STATUS --revision HASH --reason TEXT` with one `--clause` per controlled sentence. Accepted and partial decisions require clauses. Omitted, superseded and unenforceable passages retain their rationale. For a rule about an agent-supplied fact, identify the trusted observation or record what the tools cannot establish. The example records a threshold conflict and an unenforceable requirement about sincerity. A source decision does not approve deployment.

## Check and compare

```sh
leanguard-govern check "$work/project" "$work/v1" --checkout "$PWD"
# After reviewing a changed procedure, compare both versions on one historical corpus.
leanguard-govern check "$work/project" "$work/v2" --checkout "$PWD" \
  --events /path/to/events.jsonl --baseline "$work/v1/bundle"
# Try dropping a rule while retaining the original obligation.
leanguard-govern check "$work/project" "$work/what-if" --checkout "$PWD" \
  --drop line.4 --baseline "$work/v2/bundle"
```

Each check uses a new output directory. Pass `--candidate FILE` to evaluate edited rules. The bundle distinguishes the source of a formal obligation from the source of a candidate rule. An edited rule has no automatically attributed passage. Historical reports retain the project revision they assessed. A pass applies to the formalized obligations. The same bundle can contain a partial or unenforceable source passage.

The correlated lookup clause requires a string ID on both tools and a Boolean result field on the observed tool. The refund adapter publishes its normalized success schema in MCP tool metadata under `io.leanguard/normalized-result-schema`. This describes the journaled ledger result inside the MCP envelope. A matching case in generated data is a hypothetical witness. The walkthrough additionally exercises the actual ledger. The universal Lean theorem exhibits a matching event for every admitted refund. Its business interpretation depends on the trusted adapter supplying accurate, normalized data. [Supported checks and findings](policy-assessment.md#read-the-evidence)

## Review and deploy

A trusted operator inspects the assessment and accepts the exact bundle. Registration verifies the review and the copied bundle, the target catalog and the native protocol. The first accepted registration pins the review authority for subsequent versions. For the first version, create the local target and record your approval.

```sh
leanguard-govern init-target "$work/project" "$work/target" --checkout "$PWD"
leanguard-policy review-key "$work/review.key"
leanguard-policy review "$work/v1/bundle" accept --key "$work/review.key" > "$work/v1.review"
leanguard-govern register "$work/target" "$work/v1/bundle" "$work/v1.review" --key "$work/review.key"
leanguard-govern activate "$work/target" 1 --expected 1
```

A trusted launcher fixes the principal, session and target for the MCP service. It runs `leanguard-govern serve-refunds TARGET --principal support --session ticket-42`. The client gets two tool calls, `lookup` and `refund`. The host is single-writer and pins the principal in its durable journal. Another session for that principal can reopen it after the writer closes.

Use a separate private key for the refund manager. `pending` displays the exact proposal details and binding. The next matching MCP retry consumes an acceptance, rechecks state and policy generation, and requires a fresh proposal if either changed.

```sh
leanguard-policy review-key "$work/manager.key"
leanguard-govern manager-enroll "$work/target" --key "$work/manager.key"
leanguard-govern pending "$work/target"
leanguard-govern answer "$work/target" PROPOSAL_ID BINDING accept --key "$work/manager.key"
```

Review and register v2 as above. In a fresh target with the sequence shown here, the following commands stage, promote and restore the two versions. For an existing deployment, read the latest transition from `report`. Each change checks its expected revision and waits for in-flight admitted calls. Both evaluators use actual recorded history. Only the active decision can reach the ledger. An unavailable shadow is recorded as unavailable.

```sh
leanguard-govern shadow "$work/target" 2 --expected 2
leanguard-govern report "$work/target"
leanguard-govern promote "$work/target" 2 --expected 3
leanguard-govern rollback "$work/target" 1 --expected 4
leanguard-govern dashboard "$work/project" --deployment "$work/target" --output "$work/rollout.html"
```

Rollback restores the preceding active version, retains actual calls and backend effects, and invalidates pending approvals from earlier active generations.

## Inspect the running process

Supply the actual agent PID to `leanguard-govern stack TARGET PID --manager-key KEY` or add `--pid PID` when rendering a deployment dashboard. The Linux check reads filesystem credentials, effective capabilities, mode bits on protected files, interfaces and routes in the selected network namespace. Same-user access is visible in the example. A deployment that needs isolation must put the agent and trusted service under appropriate OS or container identities and keep the backend and keys on the trusted side.

The check is a local observation. ACLs, mount mappings, inherited descriptors, effective firewall behavior, remote credentials and cloud IAM need their own evidence. This branch has no AgentCore, Strands Box, S3, CloudWatch or VPC integration. It supports single-agent local rollouts, the documented condition and schema subset, and explicit operator review. [Enforcement assumptions](guarantees.md)
