"""Local, versioned single-agent deployment. Registry writes are operator operations."""

import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from .engine import Engine, canonical
from .host import GuardHost
from .policy_authoring import compile_document
from .policy_review import authenticate_review, verify_bundle, verify_for_activation


class Deployment:
    def __init__(self, directory):
        self.directory = Path(directory).resolve()
        self.registry = self.directory / "registry.sqlite"
        if not self.registry.is_file():
            raise ValueError("Deployment registry is missing")

    @classmethod
    def create(cls, directory, catalog, project):
        directory = Path(directory).resolve()
        if directory.exists():
            raise ValueError("Deployment directory must be new")
        directory.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=directory.parent) as staging:
            root = Path(staging) / "deployment"
            root.mkdir(mode=0o700)
            # The immutable engine is a ceiling on everything any reviewed version may allow.
            ceiling = {
                **catalog,
                "format": "leanguard.policy",
                "version": 1,
                "rules": [
                    {
                        "id": "deployment.catalog",
                        "actions": [t["name"] for t in catalog["tools"]],
                        "source": "Deployed tool inventory",
                        "effect": "permit",
                        "condition": {"kind": "always"},
                    }
                ],
            }
            built = compile_document(ceiling, root / "build", project)
            os.rename(built["binary"], root / "ceiling")
            # Preserve the audited build inputs in the permanent directory for inspection.
            (root / "versions").mkdir()
            (root / "journals").mkdir()
            (root / "traffic.lock").touch(mode=0o600)
            with closing(sqlite3.connect(root / "registry.sqlite")) as db, db:
                db.executescript("""
                    CREATE TABLE target(id TEXT, catalog TEXT, ceiling_hash TEXT);
                    CREATE TABLE versions(id INTEGER PRIMARY KEY, digest TEXT UNIQUE, review TEXT);
                    CREATE TABLE transitions(seq INTEGER PRIMARY KEY, at INTEGER, operation TEXT,
                        active INTEGER, shadow INTEGER, previous INTEGER, generation INTEGER);
                """)
                db.execute(
                    "INSERT INTO target VALUES(?,?,?)",
                    (uuid.uuid4().hex, canonical(catalog), built["inspection"]["engine_sha256"]),
                )
                db.execute(
                    "INSERT INTO transitions VALUES(1,?,'initialize',NULL,NULL,NULL,0)",
                    (int(time.time()),),
                )
            os.rename(root, directory)
        return cls(directory)

    @contextmanager
    def lock(self, *, write=False):
        with (self.directory / "traffic.lock").open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            yield

    def connect(self):
        db = sqlite3.connect(self.registry.as_uri() + "?mode=rw", uri=True)
        db.row_factory = sqlite3.Row
        return db

    def target(self):
        with closing(self.connect()) as db:
            row = dict(db.execute("SELECT * FROM target").fetchone())
        row["catalog"] = json.loads(row["catalog"])
        return row

    def state(self):
        with closing(self.connect()) as db:
            return dict(
                db.execute("SELECT * FROM transitions ORDER BY seq DESC LIMIT 1").fetchone()
            )

    def register(self, directory, review, key):
        """Copy an operator-accepted artifact; reverify the actual copy before publication."""
        with self.lock(write=True), closing(self.connect()) as db, db:
            # The operator selects the review authority with the first registration.
            # Subsequent registrations must authenticate that same accepted review.
            first = db.execute("SELECT review FROM versions ORDER BY id LIMIT 1").fetchone()
            if first:
                authenticate_review(json.loads(first["review"]), key)
            artifact = verify_for_activation(directory, review, key)
            fingerprint = review["bundle_sha256"]
            found = db.execute("SELECT id FROM versions WHERE digest=?", (fingerprint,)).fetchone()
            if found:
                self.artifact(found["id"])
                return found["id"]
            with tempfile.TemporaryDirectory(dir=self.directory / "versions") as tmp:
                copy = Path(tmp) / "bundle"
                shutil.copytree(directory, copy, symlinks=True)
                verify_for_activation(copy, review, key)
                policy = json.loads((copy / "policy.json").read_text())
                if {k: policy[k] for k in ("name", "tools", "units")} != self.target()["catalog"]:
                    raise ValueError("Version and deployed tool catalog differ")
                if artifact["domain"] != policy["name"]:
                    raise ValueError("Domain differs from the reviewed artifact")
                with Engine(artifact["domain"], copy / "policy-engine") as engine:
                    if engine.manifest.get("audit_stream_version") != 1:
                        raise ValueError(
                            "Rebuild the reviewed policy with incremental audit support"
                        )
                path = self.directory / "versions" / fingerprint
                # A crash may leave the verified copy ahead of its DB transaction.
                if path.exists():
                    verify_for_activation(path, review, key)
                else:
                    os.rename(copy, path)
                return db.execute(
                    "INSERT INTO versions(digest,review) VALUES(?,?)",
                    (fingerprint, canonical(review)),
                ).lastrowid

    def artifact(self, version):
        with closing(self.connect()) as db:
            row = db.execute("SELECT digest FROM versions WHERE id=?", (version,)).fetchone()
        if not row:
            raise ValueError("Unknown deployment version")
        path = self.directory / "versions" / row["digest"]
        verified = verify_bundle(path)
        if verified["bundle_sha256"] != row["digest"]:
            raise ValueError("Registered bundle changed")
        return path / "policy-engine"

    def transition(self, operation, version, *, expected):
        """Compare-and-swap against the state revision shown to the operator."""
        with self.lock(write=True), closing(self.connect()) as db, db:
            state = self.state()
            if state["seq"] != expected:
                raise ValueError("Deployment changed; inspect the current revision")
            self.artifact(version)
            active, shadow, previous = (state[k] for k in ("active", "shadow", "previous"))
            if operation == "activate" and active is None:
                active = version
            elif operation == "shadow" and active is not None and version != active:
                shadow = version
            elif operation == "promote" and version == shadow:
                active, previous, shadow = shadow, active, None
            elif operation == "rollback" and version == previous:
                active, previous, shadow = previous, None, None
            else:
                raise ValueError("Invalid transition for the selected version and current state")
            db.execute(
                "INSERT INTO transitions(at,operation,active,shadow,previous,generation) VALUES(?,?,?,?,?,?)",
                (
                    int(time.time()),
                    operation,
                    active,
                    shadow,
                    previous,
                    state["generation"] + int(active != state["active"]),
                ),
            )
            updated = dict(
                db.execute("SELECT * FROM transitions ORDER BY seq DESC LIMIT 1").fetchone()
            )
        return updated

    def report(self):
        with self.lock(), closing(self.connect()) as db:
            versions = [dict(r) for r in db.execute("SELECT id,digest FROM versions ORDER BY id")]
            history = [dict(r) for r in db.execute("SELECT * FROM transitions ORDER BY seq")]
            calls = []
            for path in sorted((self.directory / "journals").glob("*.sqlite")):
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as journal:
                    for raw, response in journal.execute(
                        "SELECT command,response FROM journal ORDER BY seq"
                    ):
                        command = json.loads(raw)
                        if command["op"] == "admit_reviewed":
                            calls.append(
                                {
                                    "request_id": command["event"]["id"],
                                    "action": command["event"]["action"],
                                    "time": command["event"]["time"],
                                    **command["reviewed"],
                                    "enforced_allow": json.loads(response)["decision"]["allow"],
                                }
                            )
        return {"versions": versions, "transitions": history, "calls": calls}


class RollingHost(GuardHost):
    """A stable host journal with live reviewed admission and a read-only shadow evaluator."""

    def __init__(self, deployment, adapter, *, principal, session, clock=None):
        self.deployment = deployment
        self._engines = {}
        self._positions = {}
        target = deployment.target()
        self._target_id = target["id"]
        path = deployment.directory / "journals" / "admissions.sqlite"
        with deployment.lock(write=True):
            if deployment.state()["active"] is None:
                raise ValueError("Activate an accepted version before serving")
            if (
                hashlib.sha256((deployment.directory / "ceiling").read_bytes()).hexdigest()
                != target["ceiling_hash"]
            ):
                raise ValueError("Deployed catalog engine changed")
            super().__init__(
                target["catalog"]["name"],
                path,
                adapter,
                principal=principal,
                session=session,
                binary=deployment.directory / "ceiling",
                clock=clock,
            )
            if self.engine.fingerprint != target["ceiling_hash"]:
                self.close()
                raise ValueError("Deployed catalog engine changed")

    def _journal_identity(self):
        return {"deployment": self._target_id}

    def _approval_version(self):
        state = self.deployment.state()
        return f"{self._target_id}/{state['active']}/{state['generation']}"

    def prepare(self, *args, **kwargs):
        with self.deployment.lock():
            return super().prepare(*args, **kwargs)

    def confirm(self, *args, **kwargs):
        with self.deployment.lock():
            return super().confirm(*args, **kwargs)

    def execute(self, *args, **kwargs):
        with self.deployment.lock():
            return super().execute(*args, **kwargs)

    def _decision(self, version, request):
        if version not in self._engines:
            self._engines[version] = Engine(self.domain, self.deployment.artifact(version))
            self._positions[version] = 0
        engine = self._engines[version]
        try:
            for seq, raw, response in self.db.execute(
                "SELECT seq,command,response FROM journal WHERE seq>? ORDER BY seq",
                (self._positions[version],),
            ):
                entry = json.loads(raw)
                event = dict(entry["event"])
                message = {"op": "audit_append", "version": engine.version, "event": event}
                if entry["op"] == "admit_reviewed":
                    event.update(input=entry["arguments"], facts=entry["facts"])
                    message["dispatched"] = json.loads(response)["decision"]["allow"]
                elif entry["op"] == "observe":
                    if "outcome" in entry:
                        event["output"] = entry["outcome"]
                else:
                    raise ValueError("Unexpected operation in single-agent deployment journal")
                engine.request(message)
                self._positions[version] = seq
            decision = engine.request(
                {
                    "op": "audit_current",
                    "version": engine.version,
                    "event": request,
                    "arguments": request["input"],
                    "facts": request["facts"],
                }
            )
        except Exception:
            self._engines.pop(version).close()
            raise
        assessment = "allowed" if decision["allow"] else "denied"
        return {
            "version": version,
            "assessment": "insufficient_evidence" if decision["errors"] else assessment,
            "reasons": decision["reasons"],
            "errors": decision["errors"],
        }

    def _record(self, command):
        if command["op"] == "admit":
            state = self.deployment.state()
            for old in self._engines.keys() - {state["active"], state["shadow"]}:
                self._engines.pop(old).close()
            request = {**command["event"], "facts": command["facts"], "input": command["arguments"]}
            active = self._decision(state["active"], request)
            shadow = None
            if state["shadow"] is not None:
                try:
                    shadow = self._decision(state["shadow"], request)
                except (OSError, RuntimeError, ValueError) as error:
                    shadow = {
                        "version": state["shadow"],
                        "assessment": "unavailable",
                        "error": type(error).__name__,
                    }
            command = {
                **command,
                "op": "admit_reviewed",
                "reviewed": {
                    "allow": active["assessment"] == "allowed",
                    "active": active,
                    "shadow": shadow,
                    "revision": state["seq"],
                },
            }
        return super()._record(command)

    def close(self):
        with self._lock:
            for engine in self._engines.values():
                engine.close()
            self._engines.clear()
            super().close()
