# ADR-137: heartbeat_runs ANALYZE was OOMKilling paperclip-db — 3Gi limit plus statistics target 0

- **Status**: Accepted
- **Date**: 2026-12-09 (cause found and the fix measured the same evening)
- **Related**: PR #176 (limit 1Gi → 2Gi, 2026-11-08), ADR-074 (Paperclip on the M1 Air), ADR-093 (host work stays with Ops), PR #381 (this limit change), GUL-3074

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

## Solution measured 2026-12-09 23:38–23:44 CET: statistics target 0, not 10

Measured on the live database, one statement at a time, with a 0.5 s read-only sampler inside the
container that follows the `ANALYZE` backend's `RssAnon`. Each case: `ALTER STATISTICS
public.heartbeat_runs_native_response_selection_stats SET STATISTICS <n>`, then one manual
`ANALYZE public.heartbeat_runs` (guarded: the `ANALYZE` backend is terminated if pod memory passes
2,900 MiB).

| Statistic target | Peak `ANALYZE` backend | Pod total | Result |
|---|---|---|---|
| default (100) | 1,230–1,244 MB (5 runs) | 2,872 MiB | pod killed at 2Gi |
| 10 | 1,244–1,245 MB (2 runs) | 2,821 MiB | no reduction at all |
| **0** | **23 MiB** | 1,939 MiB | spike gone |

A target of 10 is useless because the sample is already every row: 300 × 10 = 3,000 is above 7,057
in the same way 300 × 100 = 30,000 is. A target of **0** does not shrink the sample, it stops the
statistic being built, so the expression is never evaluated over the table and the 1.2 GB never
happens. The `ANALYZE` itself still runs, still refreshes column statistics, and finished in seconds.

## Decision

Raise the `postgres` container memory limit from `2Gi` to `3Gi` (PR #381). The request stays at `1Gi`,
and `shared_buffers` stays at `256MB`.

Set the expression statistic's target to 0 on the live database:

```sql
ALTER STATISTICS public.heartbeat_runs_native_response_selection_stats SET STATISTICS 0;
```

The 3Gi limit stays as headroom; with the spike gone the pod idles at about 1.9 GiB and the spike
that used to kill it is 23 MiB.

The statement was run by hand on the live database (2026-12-09 23:44 CET). Flux cannot manage this
target: it lives in `pg_statistic_ext.stxstattarget`, CNPG has no migration hook, and the `Cluster`
manifest has no field for it. This ADR plus its index row is PR #383, documentation only.

What is lost: the planner no longer has expression statistics for
`jsonb_typeof(result_json #> '{presentationDecision,commentId}')`, so plans that used it get worse
row estimates. Nothing reads this statistic for correctness. If a query in Paperclip plan-regresses,
the alternative is `ALTER TABLE public.heartbeat_runs SET (autovacuum_analyze_scale_factor = 5)`,
which keeps the statistic and makes `ANALYZE` rare (~35,000 changed rows instead of ~1,410) instead of
cheap.

This is a hand-run statement Flux cannot own: the statistic is created by Paperclip's migration, and a
`Job` replaying it on every reconcile would be worse than the problem. A database rebuilt from
migrations comes back with the default target and needs the statement again — recorded here and in
the tracking note for that reason.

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
3. `result_json` averages 42,527 bytes over 7,057 rows (639 MB total with TOAST), and the statistic
   is what needs the memory. **The arithmetic first written here — 300 × 100 target units = 30,000
   rows × 42,538 bytes = 1,217 MB, "matching" the peak — was a coincidence and is wrong:** the table
   holds 7,057 rows, so no sample of it can reach 30,000. The measured 1.2 GB is about four times the
   detoasted sampled payload, which fits copies plus sort overhead, but the memory context was never
   inspected, so the multiplier is unexplained.

The memory context that holds those values was not inspected. Whether the five kills before 22:03 came
from the same statement is an inference: the first kill (17:14) came after the upgrade that afternoon
and the kernel recorded the same backend sizes.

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
- Every long run still pays about 40 seconds of `ANALYZE` that read 1.2 GB. **With the target at 0 the
  spike is 23 MiB and the wall time is seconds**; the cost that remains is the ordinary `ANALYZE` of a
  639 MB table, which is not visible in the pod memory readings.

## Alternatives considered

- **Keep 2Gi and find the statement first.** Correct order, but every run of a Paperclip agent until
  then could end in a database kill. Rejected as the only step.
- **Raise the limit further (4Gi or more).** Takes more headroom from the control-plane node and
  leaves the cause in place.
- **Lower Postgres memory use per backend (`work_mem`, `shared_buffers`).** `work_mem` is already the
  4MB default. The growing backend is an autovacuum worker, not a query using `work_mem`.
- **Move the database to `loki`.** A node move is a replica plus switchover and a separate decision.
- **Statistics target 10.** Measured: no effect (1,244 MB). The plan in the first draft of this ADR.
- **Drop the statistic.** Would also work and is the same loss as target 0, but it edits a schema
  object Paperclip's migrations own, so a later migration could fail on it. Target 0 keeps the object.

## Decision history: how to stop the ANALYZE needing 1.2 GB

Settled on 2026-12-09 by measurement, not by argument: statistics target 0 (see the measurement
section above). Earlier draft options, kept for the record:

1. Lower the statistics target of that one statistic. Tried at 10: no reduction.
2. Drop the statistic. Loses what the Paperclip planner gains from it, and takes ownership of an
   object the migrations own.
3. Report it upstream: the expression reads a column that averages 42 KB on every sampled row, and
   the statistic is worth little next to what building it costs. This is still the real fix.

## When to revisit

- Paperclip writes the statistic's target back (a migration creating it again) or drops it: re-apply
  the statement and check the first `ANALYZE` with the sampler.
- A Paperclip query plan-regresses around `presentationDecision` and the estimate is the cause: switch
  to `autovacuum_analyze_scale_factor = 5` and restore the target.
- The pod is OOMKilled again at 3Gi.
- `mimir` has under 1.5 GB available with the pod running.
