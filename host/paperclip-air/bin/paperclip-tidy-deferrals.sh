#!/bin/bash
# ---------------------------------------------------------------------------
# paperclip-tidy-deferrals.sh — settle Paperclip delivery receipts that can
# never settle, so the engine stops retrying them forever.
#
# THE BUG THIS WORKS AROUND (2026-12-10):
#   A wakeup row parked as `deferred_issue_execution` is replayed by
#   `services/scoped-deadline-work.js` on a ~5 min cycle. When the issue it
#   belongs to has since reached `done`/`cancelled`, or was reassigned, the
#   continuation builder throws StaleExecutionContinuationError
#   (`continuation_task_ownership_changed`) and that receipt can never settle:
#   nothing in the bundled server moves such a row out of
#   `deferred_issue_execution`. The result is a permanent 5-minute loop of
#       WARN  failed to resume interrupted comment queue
#       ERROR Delivery reconciliation failed {"queue":"deferred-execution-receipts"}
#   plus an AggregateError("deferred-execution-receipts could not settle").
#   Left alone it grows: 64 dead rows by 2026-12-10, dating from 21 Oct, and
#   every cycle walks all of them.
#
# WHAT THIS DOES: marks those provably-dead rows `skipped` with the engine's own
#   wording ("Cancelled because issue reached terminal status (...) before the
#   queued run could start") and archives the original row as JSONB first.
#
# WHAT IT DELIBERATELY DOES NOT DO:
#   * no row is touched while its issue is still open and still owned by the
#     same agent — those deferrals are real and fire on their own;
#   * no row younger than 1 h is touched, so a transition in flight (issue just
#     went done, engine about to settle it) is never raced;
#   * no DELETE, no PVC, no restart. The archive table is append-only evidence.
#
# WHEN THE VENDOR FIXES IT: this job becomes a no-op (settled=0) and can be
# deleted with its plist in one commit. Until then it is the only thing keeping
# the log honest.
#
# Run by hand to see what it did — it is safe at any time, it only ever touches
# rows the engine itself would refuse to run:
#   /usr/local/libexec/homelab/paperclip-tidy-deferrals.sh
# Prove the schedule (a hand-run is not a substitute):
#   sudo launchctl print system/com.gulasz101.paperclip-tidy-deferrals | head -20
# ---------------------------------------------------------------------------
set -uo pipefail

KUBECTL=${KUBECTL:-/usr/local/bin/kubectl}
NS=${PAPERCLIP_NS:-paperclip}
CLUSTER_LABEL=${CLUSTER_LABEL:-cnpg.io/cluster=paperclip-db,role=primary}

log() { printf '%s %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*"; }

# Follow the primary instead of pinning a pod name: a failover must not turn
# this job into a silent no-op (it exits 1 and says so, so the next heartbeat
# reader has something to look at).
POD=$("$KUBECTL" --context default get pod -n "$NS" -l "$CLUSTER_LABEL" \
        -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)
if [ -z "${POD:-}" ]; then
  log "FATAL no primary pod for $CLUSTER_LABEL in $NS — nothing settled this run"
  exit 1
fi

SQL=$(mktemp "${TMPDIR:-/tmp}/tidy-deferrals.XXXXXX") || exit 1
trap 'rm -f "$SQL"' EXIT

cat >"$SQL" <<'EOSQL'
begin;

create table if not exists agent_wakeup_requests_stale_archive (
  id          uuid primary key,
  archived_at timestamptz not null default now(),
  row         jsonb not null
);

create temp table dead_ids on commit drop as
select w.id,
       case when i.id is null then 'issue no longer exists'
            when i.status = 'done' then 'issue reached terminal status (done)'
            when i.status = 'cancelled' then 'issue reached terminal status (cancelled)'
            else 'issue assignee changed' end as why
from agent_wakeup_requests w
left join issues i on i.id = (w.payload->>'issueId')::uuid
where w.status = 'deferred_issue_execution'
  and w.updated_at < now() - interval '1 hour'
  and (
        i.id is null
     or i.status in ('done','cancelled')
     or i.assignee_agent_id is distinct from w.agent_id
  );

-- archive the row exactly as the engine left it, before the update
insert into agent_wakeup_requests_stale_archive (id, row)
select w.id, to_jsonb(w)
from agent_wakeup_requests w join dead_ids d on d.id = w.id
on conflict (id) do nothing;

update agent_wakeup_requests w
set status = 'skipped',
    finished_at = now(),
    updated_at = now(),
    error = 'Cancelled because ' || d.why || ' before the queued run could start'
from dead_ids d
where w.id = d.id;

select 'RESULT settled=' || (select count(*) from dead_ids)
    || ' deferred_left=' || (select count(*) from agent_wakeup_requests
                              where status = 'deferred_issue_execution');

commit;
EOSQL

OUT=$("$KUBECTL" --context default exec -i -n "$NS" "$POD" -c postgres -- \
        psql -U postgres -d paperclip -A -t -q -v ON_ERROR_STOP=1 <"$SQL" 2>&1)
RC=$?

if [ "$RC" -ne 0 ]; then
  log "FAIL psql exited $RC: $(printf '%s' "$OUT" | tr '\n' ' ' | cut -c1-400)"
  exit 1
fi

RESULT=$(printf '%s\n' "$OUT" | grep -o 'RESULT settled=[0-9]* deferred_left=[0-9]*' | tail -1)
if [ -z "$RESULT" ]; then
  log "FAIL no result line from psql: $(printf '%s' "$OUT" | tr '\n' ' ' | cut -c1-400)"
  exit 1
fi
log "ok $RESULT"
