# ADR-137: paperclip-db gets a 3Gi memory limit as a stopgap, until the query that grows is found

- **Status**: Accepted
- **Date**: 2026-12-09
- **Related**: PR #176 (limit 1Gi → 2Gi, 2026-11-08), ADR-074 (Paperclip on the M1 Air), ADR-093 (host work stays with Ops)

## Context

On 2026-12-09 the CloudNativePG pod `paperclip-db-2` (namespace `paperclip`, on `mimir`) was
OOMKilled five times between 17:14 and 22:03 CET, six container restarts in total. Each kill dropped
every connection, and the Paperclip server on the Air crashed on its next write to a dead socket
(`Cannot read properties of null (reading 'write')`).

Measured on the pod:

| Value | Reading |
|---|---|
| Container limit | 2Gi |
| Idle baseline, a few minutes after a restart | 972 Mi |
| Idle backends | eight, 330–425 MB each |
| One backend at the 21:52:29 kill | 1,065 MB anonymous memory |
| The same kind of backend at the 22:03:38 kill | 1,264 MB anonymous memory |
| Database size | 1.36 GB |

The largest single field in the database is 4.1 MB (`heartbeat_runs.result_json`), so no one row
explains the kill. The query that grows that large was not identified: `log_min_duration_statement` is
off and the database log is a named pipe inside the pod.

## Decision

Raise the `postgres` container memory limit from `2Gi` to `3Gi`. The request stays at `1Gi`, and
`shared_buffers` stays at `256MB`.

This is a stopgap, not the fix. The real fix is finding the query that needs 1.1–1.3 GB and stopping
it from doing so.

## Consequences

Positive:

- A backend has about 1 GB more room above the idle baseline before the pod is killed.
- No scheduling change: the request is unchanged, so the pod stays on `mimir` as before.

Negative:

- The kill still happens if a query needs more than the new limit. The limit was chosen from two
  measurements, not from the peak the query would reach.
- `mimir` is the single control plane (embedded etcd) and had 3.8 GB available with the pod at
  about 1 GB. If the database really uses its new limit, the node has about 2 GB left. There is no
  swap.
- One instance with `primaryUpdateMethod: switchover`: applying the new limit restarts Postgres, which
  is about a minute of downtime for Paperclip.

## Alternatives considered

- **Keep 2Gi and find the query first.** Correct order, but every run of a Paperclip agent until then
  can end in a database kill. Rejected as the only step; it is still the next step.
- **Raise the limit further (4Gi or more).** Takes more headroom from the control-plane node without a
  measurement to justify it.
- **Lower Postgres memory use per backend (`work_mem`, `shared_buffers`).** `work_mem` is already the
  4MB default. Nothing says the growing backend is using work_mem.
- **Move the database to `loki`.** A node move is a replica plus switchover and a separate decision.

## When to revisit

- The query that grows is identified and fixed or bounded: then lower the limit back to what the
  database needs.
- The pod is OOMKilled again at 3Gi.
- `mimir` has under 1.5 GB available with the pod running.
