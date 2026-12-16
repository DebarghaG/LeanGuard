"""Adapters for the pinned τ-bench text domains.

They read live domain state only, never task solutions or evaluation criteria.
The compiled Lean policy makes every decision.
"""

from __future__ import annotations

import importlib
import json
import re
import threading
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from functools import cached_property

from .engine import digest
from .host import ReadOnlyToolError, Snapshot, _FirstIdentity

REVISION = "672227c6b6676edc20d57ea53b7000262aae77b9"
EST = timezone(timedelta(hours=-5))
MONEY_KEYS = {
    "price",
    "amount",
    "balance",
    "total_due",
    "monthly_price",
    "data_refueling_price_per_gb",
    "total_amount_due",
    "payment_amount",
}


def jsonable(value):
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def wire_value(environment, value):
    """Convert a value to τ-bench's JSON form, which handles dates and models."""
    if isinstance(value, str):
        return value
    return json.loads(environment.to_json_str(value))


def wire_text(value):
    return value if isinstance(value, str) else json.dumps(value, allow_nan=False)


def scaled(value, factor: int) -> int:
    decimal = Decimal(str(value))
    if not decimal.is_finite():
        raise ValueError("quantity is not exactly representable at the declared precision")
    numerator, denominator = decimal.as_integer_ratio()
    result, remainder = divmod(numerator * factor, denominator)
    if remainder:
        raise ValueError("quantity is not exactly representable at the declared precision")
    return result


def epoch(value: str) -> int:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=EST)
    return int(parsed.timestamp())


def scheduled_epoch(day: str, clock: str) -> int:
    """Pinned airline schedules use EST and an explicit +1 for next-day arrival."""
    match = re.fullmatch(r"(\d{2}:\d{2}:\d{2})(?:\+(\d+))?", clock)
    if match is None or date.fromisoformat(day).isoformat() != day:
        raise ValueError("invalid airline schedule")
    return epoch(f"{day}T{match[1]}") + int(match[2] or 0) * 86400


def normalize(value, key=""):
    """Exact unit conversion: money to cents and GB to integer thousandths."""
    if isinstance(value, dict):
        result = {k: normalize(v, k) for k, v in value.items()}
        for k, v in value.items():
            if k.endswith("_gb") or k == "gb_amount":
                result[k + "_milli"] = scaled(v, 1000)
            if k == "created_at":
                result["created_epoch"] = epoch(v)
            if k == "contract_end_date":
                # A date stays valid throughout that EST calendar day.
                result["contract_end_epoch"] = None if v is None else epoch(v) + 86399
        if key == "prices":
            result = {k: scaled(v, 100) for k, v in value.items()}
        if "dates" in value:
            for day, instance in result["dates"].items():
                # Partial imported observations leave missing schedules missing.
                for source, target in (
                    ("scheduled_departure_time_est", "departure_epoch"),
                    ("scheduled_arrival_time_est", "arrival_epoch"),
                ):
                    instance.pop(target, None)
                    actual = source.replace("scheduled_", "actual_")
                    estimated = source.replace("scheduled_", "estimated_")
                    if actual in instance:
                        instance[target] = epoch(instance[actual])
                    elif estimated in instance:
                        instance[target] = epoch(instance[estimated])
                    elif source in value:
                        instance[target] = scheduled_epoch(day, value[source])
        return result
    if isinstance(value, list):
        return [normalize(v) for v in value]
    if key in MONEY_KEYS and type(value) in (int, float):
        return scaled(value, 100)
    return value


class TauAdapter:
    resolve_identity = _FirstIdentity(
        (
            "find_user_id_by_email",
            "find_user_id_by_name_zip",
            "get_customer_by_phone",
            "get_customer_by_id",
            "get_customer_by_name",
        )
    )

    def __init__(self, domain: str, environment=None):
        if domain not in {"retail", "airline", "telecom"}:
            raise ValueError("unsupported text domain")
        self.domain = domain
        if environment is None:
            factory = importlib.import_module(f"tau2.domains.{domain}.environment")
            environment = factory.get_environment()
        self.environment = environment
        self.lock = threading.RLock()
        self.user_evidence: dict = {}
        self._validators = {}

    @property
    def clock(self):
        if self.domain == "airline":
            return epoch("2024-05-15T15:00:00")
        if self.domain == "telecom":
            return epoch("2025-02-25T12:08:00")
        return epoch("2024-05-15T15:00:00")

    @cached_property
    def _schemas(self):
        # Tool definitions are fixed for the pinned environment. Backend state is live.
        return {tool.name: tool.openai_schema["function"] for tool in self.environment.get_tools()}

    def tool_schemas(self):
        return deepcopy(self._schemas)

    def mutating(self, action):
        return self.environment._is_mutating_tool(action)

    def snapshot(self, action: str, arguments: dict, customer: str) -> Snapshot:
        if set(self.user_evidence) - {"cancellation_reason", "compensation_reservation"}:
            raise ValueError("intent evidence cannot replace authoritative domain facts")
        if any(not isinstance(value, str) for value in self.user_evidence.values()):
            raise TypeError("intent evidence must contain strings")
        if action not in self._schemas:
            return Snapshot("unknown", "unknown", {}, deepcopy(arguments))
        from jsonschema import exceptions, validators

        if action not in self._validators:
            schema = deepcopy(self._schemas[action]["parameters"])
            cls = validators.validator_for(schema)
            cls.check_schema(schema)
            self._validators[action] = cls(schema)
        error = exceptions.best_match(self._validators[action].iter_errors(arguments))
        if error is not None:
            # ValidationError exposes the validator's schema to the caller.
            self._validators.pop(action, None)
            raise error
        db = jsonable(self.environment.tools.db)
        user_db = jsonable(self.environment.user_tools.db) if self.environment.user_tools else None
        revision = digest({"db": db, "user": user_db, "evidence": self.user_evidence})
        if self.domain in {"retail", "airline"}:
            raw, resource = self._commerce(db, action, arguments, customer)
        else:
            raw, resource = self._telecom(db, action, arguments, customer)
        raw.update(deepcopy(self.user_evidence))
        normalized = normalize(arguments)
        return Snapshot(
            resource,
            revision,
            normalize(raw),
            normalized,
            max(0, normalized.get("amount", 0)),
            {"money": "USD cents", "time": "Unix seconds", "*_gb_milli": "thousandths of GB"},
        )

    def _commerce(self, db, action, arguments, customer):
        resolved = ""
        if action == "find_user_id_by_email":
            resolved = next(
                (
                    id
                    for id, u in db["users"].items()
                    if u["email"].lower() == arguments["email"].lower()
                ),
                "",
            )
        elif action == "find_user_id_by_name_zip":
            resolved = next(
                (
                    id
                    for id, u in db["users"].items()
                    if u["name"]["first_name"].lower() == arguments["first_name"].lower()
                    and u["name"]["last_name"].lower() == arguments["last_name"].lower()
                    and u["address"]["zip"] == arguments["zip"]
                ),
                "",
            )
        facts = {
            "customer_id": customer,
            "lookup_customer_id": resolved,
            "user": db["users"].get(customer, {}),
        }
        resource = resolved or arguments.get("user_id", customer)
        if "order_id" in arguments:
            resource = arguments["order_id"]
            order = db["orders"].get(resource, {})
            facts["order"] = order
            ids = {item["product_id"] for item in order.get("items", [])}
            facts["products"] = {id: db["products"][id] for id in ids}
        if self.domain == "airline":
            reservation_id = arguments.get("reservation_id")
            if action == "send_certificate":
                reservation_id = self.user_evidence.get("compensation_reservation")
            if reservation_id:
                resource = reservation_id
                facts["reservation"] = db["reservations"].get(reservation_id, {})
            flights = list(arguments.get("flights", []))
            flights += facts.get("reservation", {}).get("flights", [])
            ids = {f["flight_number"] for f in flights}
            facts["flights"] = {id: db["flights"][id] for id in ids if id in db["flights"]}
            if arguments.get("user_id") and not customer:
                facts["user"] = db["users"].get(arguments["user_id"], {})
        return facts, resource or "public"

    def _telecom(self, db, action, arguments, customer):
        customers = {u["customer_id"]: u for u in db["customers"]}
        candidates = []
        if action == "get_customer_by_id":
            candidates = [
                u for u in db["customers"] if u["customer_id"] == arguments["customer_id"]
            ]
        elif action == "get_customer_by_phone":
            phone = arguments["phone_number"]
            lines = {line["line_id"] for line in db["lines"] if line["phone_number"] == phone}
            candidates = [
                u
                for u in db["customers"]
                if u["phone_number"] == phone or not lines.isdisjoint(u["line_ids"])
            ]
        elif action == "get_customer_by_name":
            name = arguments["full_name"].lower()
            candidates = [
                u
                for u in db["customers"]
                if u["full_name"].lower() == name and u["date_of_birth"] == arguments["dob"]
            ]
        # The single-record tools raise on a miss but would silently pick one of
        # multiple customers. Name lookup returns a list and has a native uniqueness rule.
        if len(candidates) > 1 and action != "get_customer_by_name":
            raise ValueError("ambiguous telecom customer lookup")
        resolved = candidates[0]["customer_id"] if len(candidates) == 1 else ""
        if len(candidates) == 1 and not resolved:
            raise ValueError("missing telecom customer ID")
        user = customers.get(customer, {})
        facts = {
            "customer_id": customer,
            "lookup_customer_id": resolved,
            "user": user,
            "bills": [b for b in db["bills"] if b["bill_id"] in user.get("bill_ids", [])],
            "customer_lines": [l for l in db["lines"] if l["line_id"] in user.get("line_ids", [])],
        }
        resource = resolved or arguments.get("line_id") or arguments.get("bill_id")
        resource = resource or arguments.get("id") or customer or "public"
        facts["detail_type"] = "unknown"
        for kind, collection, id_key in (
            ("customer", "customers", "customer_id"),
            ("line", "lines", "line_id"),
            ("bill", "bills", "bill_id"),
            ("plan", "plans", "plan_id"),
            ("device", "devices", "device_id"),
        ):
            if any(o[id_key] == resource for o in db[collection]):
                facts["detail_type"] = kind
        for obj, collection, id_key in (("line", "lines", "line_id"), ("bill", "bills", "bill_id")):
            found = next((o for o in db[collection] if o[id_key] == resource), None)
            if found:
                facts[obj] = found
        if "line" in facts:
            facts["plan"] = next(p for p in db["plans"] if p["plan_id"] == facts["line"]["plan_id"])
        return facts, resource

    def execute(self, action: str, arguments: dict):
        read_only = not self.mutating(action)
        if read_only:
            before = (self.environment.get_db_hash(), self.environment.get_user_db_hash())
        try:
            result = self.environment.make_tool_call(action, requestor="assistant", **arguments)
        except Exception as exc:
            if read_only and before == (
                self.environment.get_db_hash(),
                self.environment.get_user_db_hash(),
            ):
                raise ReadOnlyToolError(str(exc)) from exc
            raise
        self.environment.sync_tools()
        return wire_value(self.environment, result)

    def user_action(self, host, action: str, arguments: dict):
        """Run a user-simulator tool under its own role, then record what it observed."""
        with host._lock, self.lock:
            result = self.environment.make_tool_call(action, requestor="user", **arguments)
            self.environment.sync_tools()
            host.observe_trusted("user_action", host.customer(), action=action)
            return wire_value(self.environment, result)


class GuardedEnvironment:
    """Routes τ-bench assistant tools through the guard; user tools keep their own role.

    `confirmation` must be a trusted UI callback that shows the proposal and returns
    the user's yes or no. Runs through this wrapper differ from stock τ-bench.
    """

    def __init__(self, host, confirmation=None):
        self.host = host
        self.confirmation = confirmation
        self.environment = host.adapter.environment

    def __getattr__(self, name):
        return getattr(self.environment, name)

    def _assistant_call(self, action, arguments, request_id=None):
        if self.confirmation is not None and self.host.adapter.mutating(action):
            return self.host._execute_with_approval(
                action, arguments, self.confirmation, request_id=request_id
            )
        return self.host.execute(action, arguments, request_id=request_id)

    def make_tool_call(self, tool_name, requestor="assistant", **kwargs):
        if requestor == "user":
            return self.host.adapter.user_action(self.host, tool_name, kwargs)
        if requestor != "assistant":
            raise ValueError("invalid requestor")
        result = self._assistant_call(tool_name, kwargs)
        if not result["allow"] or result.get("outcome") != "success":
            raise PermissionError(f"guardrail denied tool call: {result}")
        return result["result"]

    def use_tool(self, tool_name, **kwargs):
        return self.make_tool_call(tool_name, **kwargs)

    def use_user_tool(self, tool_name, **kwargs):
        return self.make_tool_call(tool_name, requestor="user", **kwargs)

    def get_response(self, message):
        from tau2.data_model.message import ToolMessage

        try:
            if message.requestor == "user":
                result = self.host.adapter.user_action(self.host, message.name, message.arguments)
            else:
                if message.requestor != "assistant":
                    raise ValueError("invalid requestor")
                result = self._assistant_call(message.name, message.arguments, message.id)
                if result.get("allow") and result.get("outcome") == "failure":
                    return ToolMessage(
                        id=message.id,
                        role="tool",
                        error=True,
                        content=f"Error: {result['error']}",
                        requestor=message.requestor,
                    )
                if not result["allow"] or result.get("outcome") != "success":
                    return ToolMessage(
                        id=message.id,
                        role="tool",
                        error=True,
                        content=wire_text(result),
                        requestor=message.requestor,
                    )
                result = result["result"]
            return ToolMessage(
                id=message.id,
                role="tool",
                error=False,
                content=wire_text(result),
                requestor=message.requestor,
            )
        except Exception as exc:  # noqa: BLE001 - transport boundary must fail closed
            return ToolMessage(
                id=message.id,
                role="tool",
                error=True,
                content=f"guardrail failure: {type(exc).__name__}",
                requestor=message.requestor,
            )
