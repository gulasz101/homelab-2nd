# ADR-137: paperclip-db gets a 3Gi memory limit as a stopgap, until the query that grows is found

- **Status**: Accepted
- **Date**: 2026-12-09 (cause found the same evening; the follow-up decision is open)
- **Related**: PR #176 (limit 1Gi → 2Gi, 2026-11-08), ADR-074 (Paperclip on the M1 Air), ADR-093 (host work stays with Ops), PR #381 (this limit change)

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
explains the kill.

## Decision

Raise the `postgres` container memory limit from `2Gi` to `3Gi`. The request stays at `1Gi`, and
`shared_buffers` stays at `256MB`.

This is a stopgap, not the fix. The real fix is stopping the statement below from needing 1.2 GB.

## Cause found the same evening (22:40–22:58 CET)

The statement is autovacuum's `ANALYZE` of `public.heartbeat_runs`. One run on GUL-3018 was watched
with a read-only sampler in the database container; it caught the statement four times in 18 minutes:

| Time (UTC) | Statement | Largest backend | Pod total |
|---|---|---|---|
| 21:40:29 | ANALYZE | 1,230 MB | 2,410 MiB |
| 21:40:31 | ANALYZE | 1,243 MB | 2,535 MiB |
| 21:45:28 | ANALYZE | 1,243 MB | |
| 21:51:28 | VACUUM ANALYZE | 1,244 MB | 2,872 MiB |
| 21:57:27 | ANALYZE | 1,020 MB | |

What makes it that large:

1. Paperclip 2026.1207.0 added an expression statistic on the table. It comes from migration
   `0412_tearful_squadron_supreme.sql` and is not in 2026.1012.0:
   `CREATE STATISTICS heartbeat_runs_native_response_selection_stats ON jsonb_typeof(result_json #> '{presentationDecision,commentId}') FROM heartbeat_runs`.
2. To build that statistic, `ANALYZE` evaluates the expression on each sampled row, which reads the
   whole `result_json` value.
3. `result_json` averages 42,538 bytes. At the default statistics target of 100, `ANALYZE` samples
   300 rows per target unit, so 30,000 rows: 30,000 × 42,538 bytes is 1,217 MB. The measured peak
   was 1,230 to 1,244 MB.

The memory context that holds those values was not inspected; the match is between the arithmetic
and the measured size. Whether the five kills before 22:03 came from the same statement is an
inference: the first kill (17:14) came after the upgrade that afternoon and the kernel recorded the
same backend sizes.

Why it repeats so often: autovacuum runs `ANALYZE` on this table after about 755 changed rows (10% of
7,054 plus 50), and a run in progress updates its `heartbeat_runs` rows faster than that.

## Consequences

Positive:

- The four `ANALYZE` runs above finished instead of killing the pod. The old limit was 2,048 MiB.
- No scheduling change: the request is unchanged, so the pod stays on `mimir` as before.

Negative:

- The highest pod reading was 2,872 MiB against a 3,072 MiB limit: about 200 MiB of margin, measured
  during one run.
- `mimir` is the single control plane (embedded etcd) and had 3.8 GB available with the pod at about
  1 GB. If the database really uses its new limit, the node has about 2 GB left. There is no swap.
- One instance with `primaryUpdateMethod: switchover`: applying the new limit restarted Postgres, which
  was about three and a half minutes of "not ready" for Paperclip.
- Every long run still pays about 40 seconds of `ANALYZE` that reads 1.2 GB.

## Alternatives considered

- **Keep 2Gi and find the statement first.** Correct order, but every run of a Paperclip agent until
  then could end in a database kill. Rejected as the only step.
- **Raise the limit further (4Gi or more).** Takes more headroom from the control-plane node and
  leaves the cause in place.
- **Lower Postgres memory use per backend (`work_mem`, `shared_buffers`).** `work_mem` is already the
  4MB default. The growing backend is an autovacuum worker, not a query using `work_mem`.
- **Move the database to `loki`.** A node move is a replica plus switchover and a separate decision.

## Open decision: how to stop the ANALYZE needing 1.2 GB

Not decided on 2026-12-09. Options:

1. Lower the statistics target of that one statistic with `ALTER STATISTICS ... SET STATISTICS`.
   At a target of 10 it would sample 3,000 rows, about 120 MB. A statement on the live database that
   Flux cannot manage, and a later Paperclip migration may replace the statistic.
2. Drop the statistic. Loses what the Paperclip planner gains from it.
3. Report it upstream: the expression reads a column that averages 42 KB on every sampled row.

## When to revisit

- The statistic is changed or removed, or a newer Paperclip release changes it: then lower the limit
  back to what the database needs.
- The pod is OOMKilled again at 3Gi.
- `mimir` has under 1.5 GB available with the pod running.
