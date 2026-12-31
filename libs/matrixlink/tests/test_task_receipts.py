import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import Mock

import pytest

from matrixlink.a2a import A2AClient
from matrixlink.tasks import Decision, Delegator, Permit, Task, Unresolved

SAMPLE = Path(__file__).parent / "fixtures/matrixlink_v1.json"
NOW = datetime(2030, 1, 1, 0, 0, 5, tzinfo=timezone.utc)
TENANT = "tenant-test"


@pytest.fixture
def doc():
    return json.loads(SAMPLE.read_text())


@pytest.fixture
def task(doc):
    return Task(**doc["task"])


def permit(task, card):
    return Permit(
        task,
        card["url"],
        "specialist",
        "hello",
        "fixture://hello/response",
        frozenset({"mcp.hello.read"}),
        frozenset({"mcp.hello.read"}),
        1,
        1,
        task.until,
    )


@pytest.fixture
def gateway(doc, tmp_path):
    client = Mock(token="synthetic")
    client.send_message.return_value = doc["accepted"]
    return Delegator(
        tmp_path / "tasks.db",
        client,
        tenant=TENANT,
        resolve=lambda t: permit(t, doc["card"]),
        lookup=lambda t: (doc["accepted"], doc["result"]),
        clock=lambda: NOW,
    )


@pytest.mark.parametrize(
    "key",
    [
        "task_id",
        "effect_key",
        "parent_task_id",
        "run_id",
        "policy_ref",
        "budget_ref",
        "tenant_id",
        "deadline",
    ],
)
def test_missing(key, doc):
    del doc["task"][key]
    with pytest.raises(TypeError):
        Task(**doc["task"])


@pytest.mark.parametrize(
    "change",
    [
        {"ancestors": (("s1", "parent"),)},
        {"ancestors": (("s0", "specialist"),)},
        {"ancestors": (("a", "a"), ("b", "b"), ("c", "c"))},
        {"ancestors": (("a", "a"), ("a", "b"))},
        {"reserved_units": 2},
        {"reserved_units": True},
        {"parent_units": 0},
        {"parent_capabilities": frozenset()},
        {"specialist_capabilities": frozenset()},
        {"expires": NOW},
    ],
)
def test_parent_intersection(change, task, doc, gateway):
    ancestors = change.get("ancestors")
    with pytest.raises(ValueError):
        if ancestors:
            task = replace(task, parent_task_id=ancestors[-1][0])
        gateway.resolve = lambda t: replace(permit(t, doc["card"]), **change)
        gateway.send(task, doc["card"], tenant=TENANT)
    gateway.client.send_message.assert_not_called()


def test_negotiate_before_send(doc, task, gateway):
    card = doc["card"]
    for change in ({"units": 2}, {"tenant": "other"}):
        with pytest.raises(ValueError):
            gateway.send(task, card, **{"tenant": TENANT, **change})
    for change in (
        {"url": "https://other.invalid"},
        {"capabilities": {}},
        {"protocolVersion": "9.0.0"},
        {"skills": []},
    ):
        with pytest.raises(ValueError):
            gateway.send(task, {**card, **change}, tenant=TENANT)
    with pytest.raises(ValueError):
        gateway.send(replace(task, tenant_id="other"), card, tenant=TENANT)
    gateway.resolve = lambda _: None
    with pytest.raises(PermissionError):
        gateway.send(task, card, tenant=TENANT)
    gateway.client.send_message.assert_not_called()


def test_binding_and_one_reservation(task, doc, gateway):
    card = doc["card"]
    assert gateway.send(task, card, tenant=TENANT) == doc["accepted"]
    for change in (
        {"plan_digest": "other"},
        {"task_id": "new", "budget_ref": "new"},
        {"effect_key": "new", "task_id": "new"},
        {"attempt_id": "next"},
    ):
        with pytest.raises(ValueError):
            gateway.send(replace(task, **change), card, tenant=TENANT)
    gateway.client.send_message.assert_called_once()
    assert gateway.reconcile(task) == Decision(doc["result"], True)
    with pytest.raises(ValueError):
        doc["result"]["usage"]["units"] = True
        gateway.reconcile(task)


def test_lost_acceptance_is_a_hold(task, doc, gateway):
    gateway.client.send_message.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        gateway.send(task, doc["card"], tenant=TENANT)
    with pytest.raises(Unresolved):
        gateway.send(task, doc["card"], tenant=TENANT)
    gateway.client.send_message.assert_called_once()
    gateway.lookup = lambda _: None
    with pytest.raises(Unresolved):
        gateway.reconcile(task)
    gateway.lookup = lambda _: (doc["accepted"], doc["result"])
    assert gateway.reconcile(task).schedule_verification
    assert not gateway.reconcile(task).schedule_verification


@pytest.mark.parametrize(
    "field,value",
    [
        ("task_id", "other"),
        ("state", "completed"),
        ("artifact_refs", ["wrong"]),
        ("usage", {"units": 1}),
    ],
)
def test_corrupt_acceptance_is_never_retried(field, value, task, doc, gateway):
    gateway.client.send_message.return_value = {**doc["accepted"], field: value}
    with pytest.raises(ValueError):
        gateway.send(task, doc["card"], tenant=TENANT)
    with pytest.raises(Unresolved):
        gateway.send(task, doc["card"], tenant=TENANT)
    gateway.client.send_message.assert_called_once()


def test_local_specialist_disconnect(doc, task, tmp_path):
    sends = []
    reads = []
    saved = []

    class Specialist(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, body, kind="application/json"):
            assert self.headers["X-Tenant-Id"] == TENANT
            assert self.headers["Authorization"] == "Bearer synthetic"
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.end_headers()
            self.wfile.write(body.encode())

        def do_POST(self):
            assert self.path == "/message/send"
            msg = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if msg["parts"][0]["kind"] == "text":
                self.reply(json.dumps(doc["text"]))
                return
            assert msg == {"role": "user", "parts": [{"kind": "data", "data": doc["task"]}]}
            saved.append(doc["accepted"])
            sends.append(task.effect_key)
            self.reply(json.dumps(saved[0]))

        def do_GET(self):
            assert self.path == "/message/stream?taskId=s1"
            events = doc["stream"] if reads else doc["stream"][:1]
            reads.append(self.path)
            if len(reads) == 2:
                saved.append(doc["result"])
            self.reply(
                "".join(
                    f"id: {f['id']}\nevent: {f['event']}\ndata: {json.dumps(f['data'])}\n\n"
                    for f in events
                ),
                "text/event-stream",
            )

    with HTTPServer(("127.0.0.1", 0), Specialist) as server:
        thread = Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            card = {**doc["card"], "url": url}
            client = A2AClient(service_token="synthetic", timeout=2)

            def connect():
                return Delegator(
                    tmp_path / "db",
                    client,
                    tenant=TENANT,
                    resolve=lambda t: permit(t, card),
                    lookup=lambda t: (saved[0], saved[1] if len(saved) == 2 else None),
                    clock=lambda: NOW,
                )

            gateway = connect()
            text = client.send_text(url, "Hello", tenant=TENANT)
            assert text == doc["text"]
            accepted = gateway.send(task, card, tenant=TENANT)
            partial = list(client.stream(url, task.task_id, tenant=TENANT, timeout=2))
            assert partial == doc["stream"][:1]
            with pytest.raises(Unresolved):
                gateway.reconcile(task)
            restarted = connect()
            assert restarted.send(task, card, tenant=TENANT) == accepted
            frames = partial + list(client.stream(url, task.task_id, tenant=TENANT, timeout=2))
            assert frames == partial + doc["stream"]
            results = [restarted.reconcile(task), connect().reconcile(task)]
            assert [r.schedule_verification for r in results] == [True, False]
            assert results[0].receipt["artifact_refs"] == ["fixture://hello/response"]
            assert sends == [task.effect_key] and len(reads) == 2
            if os.environ.get("MATRIX_VALIDATE_TASKS") == "1":
                from app.services.matrixlink_profile import Approval, replay
                from matrix_os.protocol_v2 import assert_transition

                authority = Approval(url, TENANT, "specialist", {"hello": task.capability}, "low")
                report = replay(
                    approval=authority,
                    endpoint=url,
                    discovery="/.well-known/agent-card.json",
                    card=card,
                    now=NOW,
                    text=text,
                    task=doc["task"],
                    accepted=accepted,
                    frames=frames,
                    result=results[0].receipt,
                )
                assert report["delegation"] and report["event_ids"] == ["event-1", "event-2"]
                state = "executing"
                for result in results:
                    if result.schedule_verification:
                        assert_transition(state, "verifying")
                        state = "verifying"
                assert state == "verifying"
        finally:
            server.shutdown()
            thread.join(2)
            assert not thread.is_alive()


def test_simultaneous_delivery_does_not_repeat(task, doc, gateway):
    def send(_):
        try:
            return gateway.send(task, doc["card"], tenant=TENANT)
        except Unresolved:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(send, range(8)))
    assert doc["accepted"] in results
    assert all(r is None or r == doc["accepted"] for r in results)
    gateway.client.send_message.assert_called_once()
    with ThreadPoolExecutor(max_workers=4) as pool:
        decisions = list(pool.map(gateway.reconcile, [task] * 8))
    assert sum(d.schedule_verification for d in decisions) == 1


def test_withdrawn_before_send(task, doc, gateway):
    gateway.resolve = Mock(side_effect=[permit(task, doc["card"]), None])
    with pytest.raises(PermissionError):
        gateway.send(task, doc["card"], tenant=TENANT)
    gateway.client.send_message.assert_not_called()


def test_expired_before_decision(task, doc, gateway):
    gateway.send(task, doc["card"], tenant=TENANT)
    gateway.clock = Mock(side_effect=[NOW, task.until])
    with pytest.raises(ValueError):
        gateway.reconcile(task)
