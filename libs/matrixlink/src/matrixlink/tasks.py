"""Opt-in Matrix task transport. Only the authenticated receipt reader can finalize."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from .a2a import A2AClient
from .config import TENANT_HEADER

VERSION = "matrix.task.v1"


class Unresolved(RuntimeError):
    """A send may have occurred. Reconcile using the original binding."""


def _require(test: object) -> None:
    if not test:
        raise ValueError("invalid or unauthorized task binding")


def _ref(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 512 and value.strip() == value


@dataclass(frozen=True)
class Task:
    type: str
    run_id: str
    trace_id: str
    task_id: str
    parent_task_id: str | None
    attempt_id: str
    tenant_id: str
    plan_id: str
    plan_digest: str
    graph_id: str
    capability: str
    target_ref: str
    policy_ref: str
    budget_ref: str
    proof_ref: str
    deadline: str
    effect_key: str

    def __post_init__(self):
        _require(self.type == VERSION)
        _require(all(_ref(v) for k, v in asdict(self).items() if k != "parent_task_id"))
        _require(re.fullmatch(r"[a-zA-Z0-9._:-]+", self.task_id))
        if self.parent_task_id is not None:
            _require(_ref(self.parent_task_id) and self.parent_task_id != self.task_id)
        _require(self.until.utcoffset() is not None)

    @property
    def until(self):
        value = self.deadline
        return datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)


@dataclass(frozen=True)
class Permit:
    """Host-provided intersection of the authenticated parent and specialist grants."""

    task: Task
    endpoint: str
    agent_id: str
    skill: str
    artifact_ref: str
    parent_capabilities: frozenset[str]
    specialist_capabilities: frozenset[str]
    parent_units: int
    reserved_units: int
    expires: datetime
    ancestors: tuple[tuple[str, str], ...] = ()  # (task, agent), oldest first

    def check(self, task: Task, now: datetime):
        _require(self.task == task and now < task.until <= self.expires)
        _require(task.capability in self.parent_capabilities & self.specialist_capabilities)
        _require(type(self.reserved_units) is int and self.reserved_units == 1)
        _require(type(self.parent_units) is int and self.parent_units >= self.reserved_units)
        _require(all(_ref(v) for v in (self.agent_id, self.skill, self.artifact_ref)))
        url = urlsplit(self.endpoint)
        _require(url.hostname and not url.username and not url.password)
        _require(not (url.query or url.fragment) and url.path in ("", "/"))
        _require(url.scheme == "https" or (url.scheme == "http" and url.hostname == "127.0.0.1"))
        _require(len(self.ancestors) < 3)
        _require(task.parent_task_id == (self.ancestors[-1][0] if self.ancestors else None))
        chain = (*self.ancestors, (task.task_id, self.agent_id))
        for index in (0, 1):
            values = {entry[index] for entry in chain}
            _require(len(values) == len(chain) and all(_ref(value) for value in values))

    def negotiate(self, card: dict):
        _require(card.get("url") == self.endpoint and card.get("protocolVersion") == "0.3.0")
        skills = card.get("skills")
        _require(isinstance(skills, list) and all(isinstance(s, dict) for s in skills))
        _require(self.skill in {s.get("id") for s in skills})
        caps = card.get("capabilities")
        _require(isinstance(caps, dict) and caps.get("streaming") is True)
        exts = caps.get("extensions")
        _require(isinstance(exts, list) and all(isinstance(e, dict) for e in exts))
        matches = [e.get("params") for e in exts if e.get("uri") == "urn:matrix:task"]
        _require(len(matches) == 1 and isinstance(matches[0], dict))
        versions = matches[0].get("versions")
        _require(matches[0].get("transport") == "matrixlink-http-sse")
        _require(isinstance(versions, list) and VERSION in versions and all(map(_ref, versions)))


def _receipt(permit: Permit, receipt: dict, state: str) -> str:
    fields = ("tenant_id", "run_id", "task_id", "attempt_id", "effect_key", "capability")
    expected = {key: getattr(permit.task, key) for key in fields}
    done = state == "completed"
    expected.update(
        state=state, usage={"units": int(done)}, artifact_refs=[permit.artifact_ref] if done else []
    )
    _require(isinstance(receipt, dict) and receipt == expected)
    _require(type(receipt["usage"]["units"]) is int)
    return json.dumps(expected, sort_keys=True)


@dataclass(frozen=True)
class Decision:
    receipt: dict
    schedule_verification: bool


class Delegator:
    """One local ledger shared by all senders for this service identity."""

    def __init__(
        self,
        path: Path,
        client: A2AClient,
        *,
        tenant: str,
        resolve: Callable[[Task], Permit | None],
        lookup: Callable[[Task], tuple[dict, dict | None] | None],
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ):
        _require(_ref(tenant) and _ref(client.token))
        _require(TENANT_HEADER.lower() == "x-tenant-id")
        self.path, self.client, self.tenant = path, client, tenant
        self.resolve, self.lookup, self.clock = resolve, lookup, clock
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS receipts(
                tenant TEXT, task TEXT, effect TEXT, budget TEXT, binding TEXT,
                accepted TEXT, final TEXT, PRIMARY KEY(tenant,task),
                UNIQUE(tenant,effect), UNIQUE(tenant,budget))""")

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    def _permit(self, task):
        _require(task.tenant_id == self.tenant)
        permit = self.resolve(task)
        if not isinstance(permit, Permit):
            raise PermissionError("missing grant or reservation")
        permit.check(task, self.clock())
        return permit

    @staticmethod
    def _binding(p):
        return json.dumps(
            [asdict(p.task), p.endpoint, p.agent_id, p.skill, p.artifact_ref, p.ancestors],
            sort_keys=True,
        )

    def send(self, task: Task, card: dict, *, tenant: str, units: int = 1) -> dict:
        _require(tenant == self.tenant and type(units) is int and units == 1)
        permit = self._permit(task)
        permit.negotiate(card)
        binding = self._binding(permit)
        with self._db() as db:
            row = db.execute(
                """SELECT binding,accepted FROM receipts WHERE tenant=?
                AND (task=? OR effect=? OR budget=?)""",
                (tenant, task.task_id, task.effect_key, task.budget_ref),
            ).fetchone()
            if row:
                _require(row[0] == binding)
                if not row[1]:
                    raise Unresolved("check specialist before retry")
                return json.loads(row[1])
            db.execute(
                "INSERT INTO receipts VALUES(?,?,?,?,?,NULL,NULL)",
                (tenant, task.task_id, task.effect_key, task.budget_ref, binding),
            )
        # A crash or timeout from here leaves a durable hold, never another send.
        _require(self._binding(self._permit(task)) == binding)
        result = self.client.send_message(permit.endpoint, asdict(task), tenant=tenant)
        accepted = _receipt(permit, result, "accepted")
        self._record(permit, accepted, None)
        return json.loads(accepted)

    def _record(self, permit, accepted, final):
        key = (self.tenant, permit.task.task_id, self._binding(permit))
        with self._db() as db:
            row = db.execute(
                """SELECT accepted,final FROM receipts WHERE
                tenant=? AND task=? AND binding=?""",
                key,
            ).fetchone()
            _require(row and row[0] in (None, accepted))
            if row[1]:
                _require(final is None or row[1] == final)
                return False
            db.execute(
                "UPDATE receipts SET accepted=?, final=? WHERE tenant=? AND task=?",
                (accepted, final, *key[:2]),
            )
            return final is not None

    def reconcile(self, task: Task) -> Decision:
        """Read an authoritative receipt pair. SSE alone never advances state."""
        permit = self._permit(task)
        pair = self.lookup(task)
        if not pair:
            raise Unresolved("receipt unavailable")
        accepted, result = pair
        first = _receipt(permit, accepted, "accepted")
        final = _receipt(permit, result, "completed") if result is not None else None
        _require(self._binding(self._permit(task)) == self._binding(permit))
        changed = self._record(permit, first, final)
        if final is None:
            raise Unresolved("terminal receipt pending")
        return Decision(json.loads(final), changed)
