# Optional structured task profile

Use `matrixlink.tasks.Delegator` only with a trusted host. The ordinary `A2AClient`, its text API and the ranking helper are unchanged. A ranking or an agent card grants no rights.

## Host contract

Supply a service client for one authenticated tenant, a private shared SQLite file, a local clock and two trusted functions. Keep the token scoped to the approved endpoint. This profile requires the standard tenant header.

- `resolve(task)` loads the approved task and its parent chain from operator state. It checks caller, workspace, target, stop state, policy and the reserved budget. Return a `Permit` with that exact task and approved endpoint, skill, artifact, capabilities and parent quota. Missing or withdrawn approval returns None. Never construct a permit from a caller's data part or a remote card. This profile accepts one reserved unit and a maximum chain of three distinct tasks and agents.
- `lookup(task)` reads acceptance and the terminal receipt from the authenticated specialist's durable ledger. Return None if unknown and an empty terminal slot while pending. A real receiver must validate the caller and persist acceptance before work. The sample receiver and policy and budget resolvers are local fixtures.

Call `send` with a typed task and an independently discovered card. The profile requires protocol 0.3.0, streaming and the advertised matrix.task.v1 data extension. It reserves a local hold before calling the existing message client. Replays return the original acceptance. A different payload, attempt or budget reuse conflicts. A timeout or crash leaves a hold, including a possible unsent request. Reconcile such a hold with the specialist and operator. Never switch to a text prompt or automatically resend it.

Stream frames are observations. Call `reconcile` for the bound pair of receipts. The first matching terminal result proposes verification once. Only Matrix OS can authorize a run transition. There is no distributed transaction with the OS queue. After a crash between the stored result and the OS write, reconcile the pending OS effect against the stored receipt by effect key. Expired and withdrawn grants require operator reconciliation. Disable new calls and retain the ledger until pending receipts are drained.

## Replay

Run `python -m pytest -q libs/matrixlink/tests`. The specialist binds to an ephemeral loopback port. The data fixture matches the LM-026 snapshot at `4d6f4a1d3117a0596f43fc50afe073e3df80e979`, with only the in-memory card endpoint changed for the local server. To exercise the independent transcript check and the OS transition guard, add that validator checkout and Matrix OS at `02880eb2e4d20caffa37be8c1275608104854a6e` to PYTHONPATH with jsonschema and PyYAML available, set `MATRIX_VALIDATE_TASKS=1` and repeat the tests. No production service or provider is involved.
