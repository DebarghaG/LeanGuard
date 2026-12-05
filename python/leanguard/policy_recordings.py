"""Read local LeanGuard journal exports and propose observation clauses for review."""

import hashlib
import re
from collections import defaultdict

from .policy_authoring import load_json
from .policy_review import single_agent_event
from .replay import recorded_requests


def read_recordings(path, *, history_complete=True, _hasher=None):
    cases = []

    def events_from(stream):
        for line in stream:
            if _hasher is not None:
                _hasher.update(line)
            if line.strip():
                yield single_agent_event(load_json(line.decode("utf-8")))

    with path.open("rb") as stream:
        events = events_from(stream)
        for request, history, missing in recorded_requests(events):
            if len(cases) == 200:
                raise ValueError("Select an export with at most 200 recorded requests")
            cases.append(
                {
                    "id": f"request-{len(cases) + 1}",
                    "request": request,
                    "history": history.copy(),
                    "missing_evidence": missing,
                    "history_complete": history_complete,
                }
            )
    if not cases:
        raise ValueError("No requests in the journal export")
    return {"format": "leanguard.scenarios", "version": 1, "cases": cases}


def discover(path, *, history_complete=True):
    """Find earlier successful actions common to the complete target requests in two or more sessions."""
    hasher = hashlib.sha256()
    corpus = read_recordings(path, history_complete=history_complete, _hasher=hasher)
    common, sessions, counts = {}, defaultdict(set), defaultdict(int)
    excluded = 0
    for case in corpus["cases"]:
        request = case["request"]
        if (
            not case["history_complete"]
            or case["missing_evidence"]
            or any(not isinstance(request.get(key), dict) for key in ("input", "facts"))
        ):
            excluded += 1
            continue
        action = request["action"]
        successes, requests, dispatched = set(), set(), set()
        for event in case["history"]:
            if any(request[k] != event[k] for k in ("principal", "session", "resource")):
                continue
            key = (event["id"], event["action"])
            if event["kind"] == "request":
                requests.add(key)
            elif event["kind"] == "dispatch" and key in requests:
                dispatched.add(key)
            elif event["kind"] == "success" and key in dispatched:
                successes.add(event["action"])
        common[action] = common.get(action, successes) & successes
        sessions[action].add((request["principal"], request["session"]))
        counts[action] += 1

    suggestions = []
    for action in sorted(common):
        if len(sessions[action]) < 2:
            continue
        for prior in sorted(common[action] - {action}):
            if all(
                re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,127}", name) for name in (prior, action)
            ):
                suggestions.append(
                    {
                        "clause": f"Require a successful {prior} before {action}.",
                        "requests": counts[action],
                        "sessions": len(sessions[action]),
                    }
                )
    return {
        "format": "leanguard.discovery",
        "version": 1,
        "suggestions": suggestions,
        "file_sha256": hasher.hexdigest(),
        "excluded_requests": excluded,
        "requests": len(corpus["cases"]),
        "assumption": "Correlations in complete recorded requests need independent procedure review.",
    }
