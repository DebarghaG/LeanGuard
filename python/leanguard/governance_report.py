"""Operator dashboard and passive Linux checks for the local stdio deployment."""

import base64
import hashlib
import html
import json
import stat
from pathlib import Path

from .governance_project import STATES
from .policy_review import verify_bundle


def inspect_stack(deployment, pid, manager_key=None):
    if type(pid) is not int or pid <= 0:
        raise ValueError("Supply the live agent process ID")
    proc = Path("/proc") / str(pid)

    def start_time():
        return (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]

    start = start_time()
    status = dict(
        line.split(":", 1) for line in (proc / "status").read_text().splitlines() if ":" in line
    )
    # Linux checks filesystem access with fsuid/fsgid (fourth column).
    uid = int(status["Uid"].split()[3])
    groups = {int(g) for g in status["Groups"].split()} | {int(status["Gid"].split()[3])}
    caps = int(status["CapEff"], 16)
    paths = {
        "deployment": deployment.directory,
        "registry": deployment.registry,
        "backend": deployment.directory / "refunds.sqlite",
        "active_journal": deployment.directory / "journals/admissions.sqlite",
    }
    if manager_key:
        paths["manager_capability"] = Path(manager_key).resolve()

    def bits(path):
        st = path.stat()
        shift = 6 if st.st_uid == uid else 3 if st.st_gid in groups else 0
        return (stat.S_IMODE(st.st_mode) >> shift) & 7

    files = {}
    for label, path in paths.items():
        if not path.exists():
            files[label] = {"status": "absent"}
            continue
        traversable = all(bits(p) & 1 for p in path.parents)
        files[label] = {
            "path": str(path),
            "owner_uid": path.stat().st_uid,
            "mode": oct(stat.S_IMODE(path.stat().st_mode)),
            "mode_allows_read": bool(traversable and bits(path) & 4),
            "mode_allows_write": bool(traversable and bits(path) & 2),
        }
    network = {}
    for name, file in (
        ("interfaces", "net/dev"),
        ("ipv4_routes", "net/route"),
        ("ipv6_routes", "net/ipv6_route"),
    ):
        try:
            lines = (proc / file).read_text().splitlines()
            if name == "interfaces":
                network[name] = [line.split(":", 1)[0].strip() for line in lines if ":" in line]
            elif name == "ipv4_routes":
                network[name] = [line.split()[0] for line in lines[1:]]
            else:
                network[name] = sorted({line.split()[-1] for line in lines if line.strip()})
        except (FileNotFoundError, PermissionError):
            network[name] = None
    if start != start_time():
        raise ValueError("Process identity changed during inspection")
    findings = []
    if uid == 0 or caps & 0b111:
        findings.append(
            "Process has root identity or file permission capabilities; inspect its user namespace."
        )
    if any(f.get("mode_allows_read") or f.get("mode_allows_write") for f in files.values()):
        findings.append(
            "Process credentials overlap protected deployment files under Unix mode bits."
        )
    if network["interfaces"] is None:
        findings.append("Process network interfaces could not be inspected.")
    elif any(n != "lo" for n in network["interfaces"]):
        findings.append("Process namespace has a non-loopback interface; review egress policy.")
    return {
        "pid": pid,
        "start_ticks": start,
        "filesystem_uid": uid,
        "capabilities": status["CapEff"].strip(),
        "no_new_privs": status["NoNewPrivs"].strip(),
        "files": files,
        "network": network,
        "findings": findings,
        "scope": "Observed Linux credentials, mode bits and namespace routes. ACLs, mount mappings, inherited descriptors, firewall rules, cloud IAM and effective endpoint reachability require separate evidence.",
    }


REVIEW_SCRIPT = r"""
const review = document.querySelector("#review");
document.querySelector("#download").addEventListener("click", () => {
  const decisions = [];
  const message = document.querySelector("#message");
  for (const row of review.querySelectorAll("fieldset")) {
    const status = row.querySelector("select").value;
    if (!status) continue;
    const rationale = row.querySelector(".reason").value.trim();
    const clauses = row.querySelector(".clauses").value.split(/\r?\n/).map(c => c.trim()).filter(Boolean);
    if (!rationale || (["accepted", "partial"].includes(status) !== Boolean(clauses.length))) {
      message.textContent = "Check the rationale and clauses for " + row.dataset.passage + ".";
      return;
    }
    decisions.push({passage: row.dataset.passage, status, rationale, clauses});
  }
  if (!decisions.length) {
    message.textContent = "Select a decision for at least one passage.";
    return;
  }
  const content = JSON.stringify({revision: review.dataset.revision, decisions}, null, 2);
  const url = URL.createObjectURL(new Blob([content], {type: "application/json"}));
  const link = document.createElement("a");
  link.href = url;
  link.download = "decisions.json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  message.textContent = "Downloaded " + decisions.length + " decision(s). Import the file to save them.";
});
"""


def decision_editor(state):
    esc = html.escape
    parts = [
        f'<section id="review" data-revision="{esc(state["revision"])}"><h2>Resolve passages</h2>',
        "<p>Select a status for each passage you want to change. Accepted and partial decisions need at least one controlled sentence. Other statuses need an empty clause list.</p>",
    ]
    options = "".join(f"<option>{s}</option>" for s in sorted(STATES))
    for p in state["passages"]:
        if not p["current"]:
            continue
        draft = next((e["detail"] for e in reversed(p["history"]) if e["kind"] == "draft"), {})
        decision = p["decision"] or {}
        clauses = "\n".join((p["history"][-1]["detail"] if p["history"] else {}).get("clauses", []))
        parts.append(
            f'<fieldset data-passage="{esc(p["id"])}"><legend>{esc(p["name"])} · line {p["line"]}</legend>'
            f"<p>{esc(p['text'])}</p>"
        )
        for notice in draft.get("unit_checks", []):
            parts.append(f"<p><strong>Unit check</strong> {esc(notice)}</p>")
        for question in draft.get("questions", []):
            parts.append(f"<p><strong>Clarification</strong> {esc(question)}</p>")
        parts.append(
            '<label>Decision <select><option value="">Leave as recorded</option>'
            + options
            + "</select></label><label>Controlled sentences, one per line"
            + f'<textarea class="clauses" rows="3">{esc(clauses)}</textarea></label>'
            + "<label>Reason for this decision"
            + f'<textarea class="reason" rows="2">{esc(decision.get("rationale", ""))}</textarea></label></fieldset>'
        )
    parts.append(
        '<button id="download" type="button">Download decisions</button> '
        '<span id="message" role="status"></span><p>Save the downloaded decisions with '
        "<code>leanguard-govern decisions PROJECT decisions.json</code>.</p></section>"
    )
    return "".join(parts)


def dashboard(project, deployment=None, stack=None):
    state = project.state()

    script_hash = base64.b64encode(hashlib.sha256(REVIEW_SCRIPT.encode()).digest()).decode()

    def esc(value):
        return html.escape(str(value))

    def table(titles, rows):
        return (
            "<table><thead><tr>"
            + "".join(f"<th>{esc(t)}</th>" for t in titles)
            + "</tr></thead><tbody>"
            + "".join("<tr>" + "".join(f"<td>{esc(v)}</td>" for v in row) + "</tr>" for row in rows)
            + "</tbody></table>"
        )

    parts = [
        "<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>",
        f"<meta http-equiv=Content-Security-Policy content=\"default-src 'none'; style-src 'unsafe-inline'; script-src 'sha256-{script_hash}'; base-uri 'none'; form-action 'none'\">",
        "<title>LeanGuard policy review</title><style>body{font:16px/1.5 system-ui;color:#192b30;background:#f8faf9;max-width:76rem;margin:auto;padding:2rem}h1,h2{color:#124e50}section{overflow:auto}table{width:100%;background:white;border-collapse:collapse}td,th{text-align:left;vertical-align:top;padding:.6rem;border-bottom:1px solid #dae2df}pre{white-space:pre-wrap}summary,button{cursor:pointer}fieldset{border:1px solid #bacdcb;margin:1rem 0}label,textarea{display:block}label{margin:.5rem 0}textarea{box-sizing:border-box;width:100%;font:inherit}button,select{padding:.4rem .8rem}</style>",
        f"<h1>{esc(state['catalog']['name'])} policy review</h1><p>{esc(state['catalog']['units'])}</p><section><h2>Sources and decisions</h2>",
        table(
            ["Citation", "Passage", "Status", "Rationale / questions"],
            [
                (
                    f"{p['name']}:{p['line']} ({p['id']})",
                    p["text"],
                    "superseded source"
                    if not p["current"]
                    else (p["decision"] or {}).get("status", "unresolved"),
                    (p["decision"] or {}).get("rationale", "")
                    or "; ".join(
                        q for e in p["history"][-1:] for q in e["detail"].get("questions", [])
                    ),
                )
                for p in state["passages"]
            ],
        ),
        "</section>",
    ]
    parts.append(decision_editor(state))
    runs = project.runs()
    for run in reversed(runs):
        path = Path(run["bundle"])
        parts.append(f"<section><h2>Assessment {run['id']}</h2>")
        try:
            if verify_bundle(path)["bundle_sha256"] != run["digest"]:
                raise ValueError("Bundle identity changed")
            r = json.loads((path / "assessment.json").read_text())
            rules = json.loads((path / "policy.json").read_text())["rules"]
        except (OSError, ValueError):
            parts.append("<p>Bundle unavailable or changed.</p></section>")
            continue
        revision = (
            "current project revision"
            if run["revision"] == state["revision"]
            else "earlier project revision"
        )
        review = r.get("source_review", {})
        parts.extend(
            [
                f"<p>{revision} · {esc(run['revision'])}</p>",
                table(
                    ["Assessed citation", "Passage", "Decision", "Rationale"],
                    [
                        (p["id"], p["text"], p["decision"]["status"], p["decision"]["rationale"])
                        for p in review.get("passages", [])
                        if p["current"] and p["decision"]
                    ],
                ),
                f"<p>{esc(r['status'])} · {esc(run['digest'])}</p>",
                table(
                    ["Formalized requirement", "Finding", "Guarded example"],
                    [
                        (c["source"], c["status"], c.get("guarded_example") or "")
                        for c in r["checks"]
                    ],
                ),
                "<details><summary>Candidate rules and source citations</summary>",
                table(
                    ["Rule", "Effect", "Tools", "Source passage", "Condition"],
                    [
                        (
                            rule["id"],
                            rule["effect"],
                            ", ".join(rule["actions"]),
                            review.get("candidate_sources", {}).get(rule["id"])
                            or "Edited or external",
                            json.dumps(rule["condition"], sort_keys=True),
                        )
                        for rule in rules
                    ],
                ),
                "</details><details><summary>Proofs, source coverage, assumptions and replay</summary><pre>"
                + esc(
                    json.dumps(
                        {
                            k: r[k]
                            for k in (
                                "checks",
                                "source_coverage",
                                "assumptions",
                                "simulation",
                                "impact",
                            )
                            if k in r
                        },
                        indent=2,
                    )
                )
                + "</pre></details></section>",
            ]
        )
    if deployment:
        target = deployment.target()
        if target["catalog"] != state["catalog"]:
            raise ValueError("Dashboard target catalog differs from project")
        report = deployment.report()
        linked_runs = {r["digest"]: r["id"] for r in runs}
        parts.extend(
            [
                f"<section><h2>Rollout history</h2><p>Target {esc(target['id'])}</p>",
                table(
                    ["Version", "Reviewed bundle", "Project assessment"],
                    [
                        (v["id"], v["digest"], linked_runs.get(v["digest"], "External assessment"))
                        for v in report["versions"]
                    ],
                ),
                table(
                    ["Revision", "Operation", "Active", "Shadow", "Previous"],
                    [
                        (r["seq"], r["operation"], r["active"], r["shadow"], r["previous"])
                        for r in report["transitions"]
                    ],
                ),
                "<h2>Live calls</h2>",
                table(
                    ["Request", "Tool", "Enforced", "Active assessment", "Shadow assessment"],
                    [
                        (
                            c["request_id"],
                            c["action"],
                            "allowed" if c["enforced_allow"] else "denied",
                            f"v{c['active']['version']} {c['active']['assessment']}",
                            f"v{c['shadow']['version']} {c['shadow']['assessment']}"
                            if c["shadow"]
                            else "",
                        )
                        for c in report["calls"]
                    ],
                ),
                "</section>",
            ]
        )
    if stack:
        parts.extend(
            [
                "<section><h2>Process and network inspection</h2><pre>",
                esc(json.dumps(stack, indent=2)),
                "</pre></section>",
            ]
        )
    return "".join(parts) + "<script>" + REVIEW_SCRIPT + "</script></html>\n"
