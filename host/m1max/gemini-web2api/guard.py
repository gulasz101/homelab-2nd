#!/usr/bin/env python3
"""ZeroClaw / gemini-web2api cookie guard — watchdog pattern.

Silent when healthy (empty stdout = no delivery). Speaks on change:
  - imports a fresh Firefox cookie (validated BEFORE the old one is dropped)
  - reports a failed re-import
  - files a paid-tier downgrade to the board (the silent 4 Argon -> 3.5 Flash-Lite trap), which
    re-nags daily and clears itself when the paid tier answers again
  - reports a WEDGED DOCKER ENGINE ("cannot ask" is a fault, not "nothing to do")
  - reports gemini-web2api not answering GET / (container may be up, proxy hung)
  - re-speaks an unresolved fault every REMIND_AFTER seconds, so a long outage cannot
    go quiet after one message (the 34 h wedge).

Never prints cookie values or tokens.

Test hooks (never needed in normal operation, used to prove the alert path without
stopping a live engine):
  GUARD_DOCKER=/path/to/docker     docker CLI to use (default /usr/local/bin/docker)
  GUARD_PROXY=http://host:port     proxy base URL (default http://127.0.0.1:8083)
  GUARD_STATE=/path/state.json     state file (default the normal scratch path)
  GUARD_SKIP_COOKIES=1             only run the availability checks, skip cookie/canary work
"""
import glob, hashlib, json, os, re, shutil, sqlite3, subprocess, sys, time, urllib.error, urllib.request

DOCKER = os.environ.get("GUARD_DOCKER", "/usr/local/bin/docker")
PROXY = os.environ.get("GUARD_PROXY", "http://127.0.0.1:8083")
# ADR-128: ~/.hermes is a read-only tombstone FILE on the Max, so the guard and its state cannot
# live there any more. GUARD_DIR is the host directory (guard.py, state, gemini2api.env).
SCRATCH = os.environ.get("GUARD_DIR", os.path.expanduser("~/homelab/gemini-web2api-guard"))
STATE = os.environ.get("GUARD_STATE", SCRATCH + "/cookie_guard_state.json")
ENVF = SCRATCH + "/gemini2api.env"
SKIP_COOKIES = os.environ.get("GUARD_SKIP_COOKIES") == "1"

WANT = ["SID", "HSID", "SSID", "APISID", "SAPISID",
        "__Secure-1PSID", "__Secure-1PSIDTS", "__Secure-1PAPISID", "__Secure-1PSIDCC"]
# Which of those identify a SESSION. This is the fingerprint's allowed list and it must stay
# rotating-cookie-free (GUL-1280): Firefox refreshes __Secure-1PSIDTS and __Secure-1PSIDCC every
# time it touches google.com, so hashing the whole harvested string meant every tick that used the
# browser looked like a brand-new login — one wasted Google /check round-trip and one pool churn
# per tick, on an account that has already been served /sorry twice (GUL-1243/1244).
STABLE = ["SID", "HSID", "SSID", "APISID", "SAPISID", "__Secure-1PSID", "__Secure-1PAPISID"]
CANARY_MODEL = "gemini-4-argon"
PAID = ("4 Argon", "3.1 Pro", "3.8 Flash")

# A wedged daemon answers nothing at all, so every docker call needs a ceiling.
DOCKER_INFO_TIMEOUT = 15
DOCKER_CALL_TIMEOUT = 30
PROXY_PROBE_TIMEOUT = 10
RESTART_TIMEOUT = 120
REMIND_AFTER = 6 * 3600          # repeat an unresolved fault every 6 h
# Cumulative degraded time that counts as "this is not a cooldown any more". Cumulative, not a
# contiguous streak: this account recovers for minutes and falls back within minutes, and a 30-min
# sampler only ever sees the degraded side of that, so a contiguous clock never reaches the bar.
DEGRADED_ALERT_S = 6 * 3600
HEALTHY_CLEAR_S = 2 * 3600       # 2 quiet hours ends the streak (matches proxy_cooldown_min=120)

# GUL-2167: the canary has to outlive a real reply. A real `gemini-4-argon` answer was measured at
# 251 s, so the old 120 s ceiling killed every slow-but-working sample before the proxy could log
# an answer and `entitlement` sat at `unknown` for ever. The wrapper that kills the whole run must
# clear the canary's own budget plus the image check plus the rest of the checks, or it re-creates
# the same bug one level up.
CANARY_TIMEOUT_DEFAULT_S = 300
CANARY_IMAGE_BUDGET_S = 180      # one image render holds its per_ip_concurrent slot for 20-43 s
CANARY_WRAPPER_MARGIN_S = 120    # the rest of the checks plus the SSH round-trip
SLOT_LEAK_WINDOW_S = 7200        # a local refusal this soon after a timeout is the leaked slot
SLOT_LEAK_BACKOFF_S = 3600       # stop probing for an hour: the proxy frees the slot itself


def canary_timeout_s():
    """How long the canary's own `POST /v1/chat/completions` may take: 300 s by default.

    `GUARD_CANARY_TIMEOUT_S` overrides it (the Max can be told to wait longer without a code
    change). An empty, non-numeric or non-positive value falls back to the default: a zero
    timeout would kill every sample instantly, which is the blind-guard failure this exists to
    end.
    """
    value = int_or_none(str(os.environ.get("GUARD_CANARY_TIMEOUT_S", "")).strip())
    return value if value and value > 0 else CANARY_TIMEOUT_DEFAULT_S


def wrapper_min_budget_s():
    """The outer ceiling the cron/SSH wrapper must allow, so it never kills a live canary.

    canary timeout + one image render + the rest of the checks. 600 s by default, 750 s when
    `GUARD_CANARY_TIMEOUT_S=450`. The README paragraph that documents this is what the Air cron
    and the SSH wrapper are set from.
    """
    return canary_timeout_s() + CANARY_IMAGE_BUDGET_S + CANARY_WRAPPER_MARGIN_S


def int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def import_decision(h, st, n_valid):
    """Should this tick import the harvested cookie? Returns (do_import, why).

    Two triggers, because a session can die without the browser changing its login:
      - `h` (session-cookie fingerprint) differs from the last import → a real re-login;
      - the pool has no ENABLED entry → the account was auto-disabled after failing its health
        checks, or its entry was deleted. The browser login is untouched by any of that.
    GUL-1313 is the second trigger: the fingerprint had been stable since 10:44, the pool went
    empty at 13:42, and the guard sat on `entitlement: no-cookie` for eight hours, running on
    schedule and doing nothing, because it only ever looked at Firefox. Before GUL-1280 the
    fingerprint churned on every `__Secure-1PSIDTS` refresh and re-imported by accident, which is
    what hid this. Removing the churn also removed the accidental self-heal.

    A degraded tier still pauses a re-import (each one costs a Google /check round-trip against a
    throttled account), but never when the pool is empty: there is nothing left to protect, and
    the import is the only path back.
    """
    changed = h != st.get("cookie_hash")
    empty = not n_valid
    if not changed and not empty:
        return False, None
    if changed and not empty and st.get("entitlement") == "degraded":
        return False, "degraded"
    return True, ("pool-empty" if empty else "relogin")


def env():
    return dict(l.split("=", 1) for l in open(ENVF).read().splitlines() if "=" in l)


def api(path, tok, method="GET", body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(PROXY + path, data=data, method=method,
                                headers={"Authorization": "Bearer " + tok,
                                         "Content-Type": "application/json"})
    try:
        r = urllib.request.urlopen(req, timeout=timeout)
        return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
    except Exception as e:
        return 0, repr(e)


def dk(*args, timeout=DOCKER_CALL_TIMEOUT):
    return subprocess.run([DOCKER, *args], capture_output=True, text=True, timeout=timeout)


def speak(msgs, st, key, state, text, remind_after=REMIND_AFTER):
    """State-deduped message. A *bad* state that stays bad is repeated every `remind_after`
    seconds — one-shot dedup is exactly how a 34 h outage can produce zero messages."""
    now = int(time.time())
    healthy = str(state).endswith(("ok", "healthy"))
    if key not in st and healthy:
        # first ever run: record the good state without announcing it (no deploy-day noise)
        st[key] = state
        st[key + "_at"] = now
        return
    if st.get(key) == state:
        if not healthy and (now - int(st.get(key + "_at", 0) or 0)) >= remind_after:
            msgs.append(text)
            st[key + "_at"] = now
        return
    msgs.append(text)
    st[key] = state
    st[key + "_at"] = now


# ------------------------------------------------- GUL-2577: escalate once, do not nag every tick

NAG_EVERY = 24 * 3600           # a fault that STAYS broken re-nags once a day, with its age
ESCALATE_EVERY = 7 * 24 * 3600  # ... and goes back to the board only after a week
ESCALATE = "ESCALATE "          # machine marker: the Air wrapper strips it and files one issue


def hms(seconds):
    """'13 d 4 h' / '4 h 21 min' — an outage age a human can read at a glance."""
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days:
        return "%d d %d h" % (days, hours)
    if hours:
        return "%d h %d min" % (hours, mins)
    return "%d min" % mins


def raise_fault(msgs, st, cls, first_text, repeat_text, action):
    """The only way to report a fault that can stay broken for days.

    GUL-2577: this guard once posted the same sentence into Mattermost every 30 min for 13 days
    and nobody moved — an alert whose wording never changes is furniture. So: say it once,
    escalate once (a marker the Air wrapper turns into ONE Paperclip issue naming the owner
    action), then stay quiet and re-nag at most daily with the age and what it blocks.
    `st["faults"][cls]` is the cross-run record; clear_fault() ends it.
    """
    now = int(time.time())
    faults = st.setdefault("faults", {})
    rec = faults.get(cls)
    if not rec:
        faults[cls] = {"since": now, "spoken_at": now, "escalated_at": now}
        msgs.append(first_text)
        msgs.append("%s%s | %s | %s" % (ESCALATE, cls, action, first_text))
        return "first"
    rec["last_seen"] = now
    if now - int(rec.get("spoken_at") or now) < NAG_EVERY:
        return None
    rec["spoken_at"] = now
    msgs.append(repeat_text % {"age": hms(now - int(rec.get("since") or now))})
    if now - int(rec.get("escalated_at") or 0) >= ESCALATE_EVERY:
        rec["escalated_at"] = now
        msgs.append("%s%s | %s | %s" % (ESCALATE, cls, action, first_text))
    return "repeat"


def clear_fault(st, *classes):
    """Healthy again: forget the fault so the next occurrence speaks and escalates as new."""
    faults = st.get("faults") or {}
    for cls in classes:
        faults.pop(cls, None)


def firefox_up():
    """Is Firefox running here? A Firefox left open on the same login is the rotator that killed
    the last session: two rotators on one __Secure-1PSIDTS revoke it. (The tab set itself lives in
    a mozLz4 blob and there is no lz4 module on this host, so the browser+jar pair is the test:
    if the jar has a __Secure-1PSID, it IS one of Firefox's sessions.)"""
    override = os.environ.get("GUARD_FIREFOX")          # test seam: CI has no Firefox of its own
    if override is not None:
        return override not in ("", "0", "no", "false")
    try:
        return subprocess.run(["/usr/bin/pgrep", "-f", "MacOS/firefox"],
                              capture_output=True, text=True, timeout=10).returncode == 0
    except Exception:
        return False


def check_verdict(body):
    """Classify a failed /check. The proxy answers {"ok":false,"detail":"cookie 无效：被重定向到
    登录页"} when Google redirects to the login page: that cookie is SIGNED OUT, not untrusted.
    The difference decides the message — "log in again" vs "the pool is broken"."""
    try:
        detail = str(json.loads(body).get("detail") or "")
    except Exception:
        detail = str(body or "")
    low = detail.lower()
    if "登录页" in detail or "redirected to" in low or "login page" in low or "sign in" in low:
        return "signed_out"
    return "rejected"


def dead_jar_fault(msgs, st, firefox):
    """The harvested jar has a login for Google, but Google answers /check with a login redirect."""
    action = ("on m1max: open Firefox, sign in to gemini.google.com, wait for the Gemini page to "
              "load, then QUIT Firefox")
    first = ("🛑 gemini-web2api: the Firefox cookie on m1max is SIGNED OUT, not untrusted — Google "
             "answers /check with a redirect to the login page, so there is nothing to re-import "
             "and the pool is empty. Paid models (4 Argon, 3.1 Pro, 3.8 Flash) are unavailable; "
             "clients silently get anonymous 3.5 Flash-Lite. Owner action: %s." % action)
    if firefox:
        first = ("🛑 gemini-web2api: Firefox running with a live Gemini tab on m1max — quit it "
                 "after the import or Google will revoke the session. Right now that cookie is "
                 "SIGNED OUT (Google answers /check with a login redirect), so the pool is empty "
                 "and no paid model (4 Argon, 3.1 Pro, 3.8 Flash) can be served. Owner action: "
                 "%s." % action)
    repeat = ("🛑 gemini-web2api: the Gemini login on m1max has been signed out for %(age)s. "
              "Nothing self-heals this: the guard no longer spends a /check on a jar it already "
              "proved dead, and no paid model (4 Argon, 3.1 Pro, 3.8 Flash) can be served until "
              "someone signs in again. Owner action: " + action + ".")
    return raise_fault(msgs, st, "dead-jar", first, repeat, action)


def note_entitlement(st, paid_now, now, was_degraded):
    """Track how long the paid tier has been degraded, CUMULATIVELY.

    Measured on this account (2026-11-04): it comes back for a few minutes and falls back within
    minutes. A 30-min sampler therefore sees "degraded" at every sample, and the old contiguous clock
    was reset by each observed recovery — a 13-hour flapping outage never escalated once. Credit the
    gap since the previous sample (capped, because a long silence is not evidence), and only clear the
    counter after HEALTHY_CLEAR_S of continuous health, which is this account's normal refill.

    `was_degraded` must be the state BEFORE this sample: st["entitlement"] is already updated by the
    caller, so reading it here would credit the wrong side of the transition.
    """
    prev = st.get("last_sample_at")
    gap = min(now - int(prev), 2 * 3600) if prev and now > int(prev) else 0
    if was_degraded:
        st["degraded_accum_s"] = int(st.get("degraded_accum_s") or 0) + gap
    st["last_sample_at"] = now
    if not paid_now:
        st.pop("healthy_since", None)
        st.setdefault("degraded_since", now)
        return int(st.get("degraded_accum_s") or 0)
    healthy_since = int(st.setdefault("healthy_since", now))
    if now - healthy_since >= HEALTHY_CLEAR_S:
        st["degraded_accum_s"] = 0
        st.pop("degraded_since", None)
        st.pop("degraded_long", None)
    return int(st.get("degraded_accum_s") or 0)


def note_import(st, cookie_hash, now):
    """Record that a newly imported cookie took over, and restart its health clock.

    The health window belongs to the cookie, not to the state file. `note_entitlement()` used
    `setdefault("healthy_since", now)`, so a replaced cookie inherited the previous pair's window
    and the guard reported "healthy for 3 h 13 min" about a cookie imported three minutes earlier
    (measured 2026-11-11 21:31Z). Assign, never default, and drop the degraded window with it: the
    old cookie's degraded time and its one-shot alert flag are not evidence about the new one.
    """
    st["cookie_hash"] = cookie_hash
    st["healthy_since"] = now
    st["degraded_accum_s"] = 0
    st.pop("degraded_since", None)
    st.pop("degraded_long", None)
    return st


def degraded_escalation(msgs, st):
    """A degraded paid tier is a BOARD fault, not a chat line (GUL-2604).

    Called on every run (not only on canary runs) so crossing DEGRADED_ALERT_S is reported within
    one cadence. GUL-2577 replaced the old per-tick Mattermost repeat with raise_fault() for every
    class that can stay broken for days, but this one was left on speak(): the account quietly
    serves 3.5 Flash-Lite to every client, costs the same money, and nobody owns closing it. So it
    is filed once (one `ESCALATE paid-tier` marker for the wrapper), re-nagged daily with its age,
    and put back on the board after a week — and clear_fault() ends it the moment the tier answers
    paid again, so a later degradation speaks and escalates as new.

    This runs on the degraded back-off path on purpose: the escalation must not cost an extra
    premium request against an account that is already rate-limited.
    """
    if st.get("entitlement") != "degraded":
        return
    accum = int(st.get("degraded_accum_s") or 0)
    if accum < DEGRADED_ALERT_S:
        return
    action = ("on m1max: pace the heavy paid-model users (per_ip_concurrent=2), or give image work "
              "its own account")
    first = ("🛑 gemini-web2api: the paid tier has been degraded for %dh in total today, in short "
             "windows rather than one clean outage. This is capacity, not a broken plan — the "
             "account still renders in windows, so do not start at the billing page. Measured "
             "causes, in order: (1) the proxy refuses anything past 2 in-flight requests per IP "
             "(per_ip_concurrent=2) while one image render holds a slot for 20-43 s, and that is "
             "the largest single failure class; (2) when Google rate-limits the direct IP this "
             "proxy benches it for 120 min (proxy_cooldown_min), which is the '~2 h refill' "
             "everyone quotes — it is a bench, not a bucket; (3) long gemini-4-argon runs spend "
             "the same allowance as image jobs. Every client on this proxy is silently on 3.5 "
             "Flash-Lite until it comes back. The decision is Wojtek's. Owner action: %s."
             % (accum // 3600, action))
    repeat = ("🛑 gemini-web2api: the paid tier has been degraded for %(age)s in total. Every "
              "client on this proxy is silently on 3.5 Flash-Lite, so this is still not closed; "
              "it is capacity, not billing. Owner action: " + action + ".")
    raise_fault(msgs, st, "paid-tier", first, repeat, action)


ARTIFACT_ROWS = None    # test hook: feed rows instead of reading the live request log
LOG_TS_SKEW = 9000      # the proxy's request log stamps rows 2.5 h behind real UTC (measured 2026-11-05)

# GUL-1339: a canary sample that reaches no verdict is a fault, never a green. These two patterns
# are what the request log can already say about the cause BEFORE another chat request is spent.
DEAD_COOKIE = re.compile(r"SNlM0e", re.I)
SLOW_MODEL = re.compile(r"Client\.Timeout|context deadline exceeded", re.I)
INCONCLUSIVE_REASON_MAX = 120


def artifact_check(msgs, st, tok):
    """GUL-950: three 'artifact retrieval failed' image jobs in a row raise ONE alert, so nobody
    has to read jobs.db to know images are down. Runs on every pass (the request log is free to
    read) so a streak is caught within one 30-min cadence even while the tier is degraded.

    A streak is broken only by a successful render (HTTP 200). Local refusals (per-IP slot full,
    timeouts) say nothing about artifact retrieval, so they neither extend nor end it.
    """
    if ARTIFACT_ROWS is not None:
        rows = ARTIFACT_ROWS
    else:
        code, body = api("/admin/api/requests?limit=25&model=gemini-image", tok)
        if code != 200:
            return
        try:
            rows = json.loads(body).get("items") or []
        except Exception:
            return
    streak, ups, newest = 0, set(), None
    for r in rows:
        if "artifact retrieval failed" in str(r.get("error") or ""):
            streak += 1
            ups.add(str(r.get("upstream_model") or "?"))
            if newest is None:      # rows arrive newest first: keep the first, not the last
                newest = r
            continue
        if int(r.get("status") or 0) == 200:
            break
    if streak < 3:
        speak(msgs, st, "artifact_streak", "ok",
              "✅ gemini-web2api: images render again — the newest image job did not end in "
              "'artifact retrieval failed'.", remind_after=24 * 3600)
        return
    free = all("Flash-Lite" in u or u == "?" for u in ups)
    if int(time.time()) - (int((newest or {}).get("ts") or 0) + LOG_TS_SKEW) > 6 * 3600:
        return      # stale streak: no image job has tried for 6 h, so this is not a live outage
    when = time.strftime("%d %b %H:%M UTC", time.gmtime(int((newest or {}).get("ts") or 0) + LOG_TS_SKEW))
    cause = ("every one of them came back on 3.5 Flash-Lite, the free path, which has no image "
             "tool — the account is out of paid allowance, so a cookie re-export will not help"
             if free else
             "upstream was %s, which CAN draw, so this is the CDN-link parser instead"
             % ", ".join(sorted(ups)))
    speak(msgs, st, "artifact_streak", "down-%d" % (3 if streak < 6 else 6 if streak < 12 else 12),
          "🖼🛑 gemini-web2api: %d image jobs in a row failed with 'artifact retrieval failed' "
          "(newest %s). %s. Do not restart anything for this; repeats at most every 6 h."
          % (streak, when, cause))


def read_state():
    try:
        return json.load(open(STATE))
    except Exception:
        return {}


def newest_canary_row(tok):
    """Newest request-log row for the canary model, or None. Ordered on the monotonic id: the
    `ts` field drifts behind the host clock (see LOG_TS_SKEW), so it cannot order rows."""
    code, body = api("/admin/api/requests?limit=10&model=%s" % CANARY_MODEL, tok)
    if code != 200:
        return None
    try:
        rows = json.loads(body).get("items") or []
    except Exception:
        return None
    if not rows:
        return None
    try:
        return max(rows, key=lambda r: int(r.get("id") or 0))
    except Exception:
        return None


def log_first_cause(tok, st):
    """Read the request log BEFORE spending a chat request on the canary.

    The log is the only honest source and reading it is free. When its newest canary row already
    names the cause and is newer than our previous sample, report that cause instead of asking
    Google again: a dead cookie needs a browser login and a slow model needs patience, so neither
    is helped by another request. Returns (cause, deciding log text) or (None, "").
    """
    row = newest_canary_row(tok)
    if not row:
        return None, ""
    try:
        ts = int(row.get("ts") or 0)
    except Exception:
        ts = 0
    if ts:
        # The log's `ts` is stamped by the proxy container, 2.5 h behind the host clock
        # (LOG_TS_SKEW), while last_sample_at/checked_at are written here with time.time().
        # Compare on one clock or every real row looks older than our last sample and the
        # log-first path never fires (GUL-1339 F-1).
        ts += LOG_TS_SKEW
    prev = int(st.get("last_sample_at") or st.get("checked_at") or 0)
    if ts and prev and ts < prev:
        return None, ""          # older than the last sample we took: not this run's answer
    err = str(row.get("error") or "")
    if DEAD_COOKIE.search(err):
        return "dead-cookie", err
    if SLOW_MODEL.search(err):
        return "slow-model", err
    return None, ""


SLOT_REFUSED = re.compile(r"slot full|per_ip_concurrent|concurrent limit", re.I)
TIMED_OUT = re.compile(r"timed out|timeout|deadline exceeded", re.I)


def canary_error_status_text(e):
    """(status, text) for a canary request that raised.

    The proxy answers its own refusals with a code and a JSON body (429/502 and "direct IP slot
    full: concurrent limit reached"), so the body is the evidence and the status is only a hint.
    A client-side kill has neither: status 0 plus the exception.
    """
    if isinstance(e, urllib.error.HTTPError):
        try:
            body = e.read().decode()
        except Exception:
            body = ""
        return int(getattr(e, "code", 0) or 0), body or str(e)
    return 0, repr(e)


def classify_canary_error(status, text, st, now):
    """What a FAILED canary request means. Three verdicts, and only one of them is Google's.

      - `timeout` — the sample was killed before it answered. Recorded as `canary_timeout_at`,
        because a killed request's `per_ip_concurrent` slot is not given back: the next run can be
        refused locally because of it.
      - `slot_leak` — the proxy refused us locally with "direct IP slot full" within
        SLOT_LEAK_WINDOW_S of that timeout. The limit is 2, so this refusal is our own dead
        request, NOT a slow model and not Google.
      - `other` — everything else stays inconclusive, exactly as before (GUL-1339).
    """
    blob = text if isinstance(text, str) else ("" if text is None else repr(text))
    code = int_or_none(status) or 0
    if isinstance(text, TimeoutError) or TIMED_OUT.search(blob):
        st["canary_timeout_at"] = int(now)
        return "timeout"
    if code in (0, 429, 502) and SLOT_REFUSED.search(blob):
        last = int_or_none(st.get("canary_timeout_at"))
        if last is not None and 0 <= int(now) - last <= SLOT_LEAK_WINDOW_S:
            return "slot_leak"
    return "other"


def clear_inconclusive(st):
    """A real verdict ends the no-verdict streak; the next inconclusive sample must speak again.

    GUL-2167: it also ends the slot-leak bookkeeping. A sample that reached a verdict proves no
    leaked slot is still holding the lane, so `slot_leak_until` and `canary_timeout_at` go with
    the streak — otherwise a recovered account stays backed off for an hour and a later local
    refusal is judged against a stale window.
    """
    for k in ("inconclusive_samples", "inconclusive_since",
              "canary_inconclusive", "canary_inconclusive_at",
              "canary_inconclusive_escalation", "canary_inconclusive_escalation_at",
              "slot_leak", "slot_leak_at", "slot_leak_until", "canary_timeout_at"):
        st.pop(k, None)


def note_inconclusive(msgs, st, now, reason, fault):
    """Record a canary sample that reached NO verdict — a fault, never a green.

    Timestamps are refreshed because a sample WAS taken, entitlement goes unknown because the
    paid tier cannot be claimed, and healthy_since is dropped because the health clock is broken.
    degraded_accum_s is deliberately left alone: an inconclusive sample is evidence of neither
    degradation nor recovery, and note_entitlement() would credit (or clear) time it has no right
    to. The second consecutive sample is the one that escalates.
    """
    n = int(st.get("inconclusive_samples") or 0) + 1
    st["inconclusive_samples"] = n
    st.setdefault("inconclusive_since", now)
    st["entitlement"] = "unknown"
    st["checked_at"] = now
    st["last_sample_at"] = now
    st["last_canary_reason"] = str(reason)[:INCONCLUSIVE_REASON_MAX]
    st.pop("healthy_since", None)
    st.pop("canary", None)

    speak(msgs, st, "canary_inconclusive", "inconclusive",
          "⚠️ gemini-web2api canary: inconclusive — %s The paid tier stays UNKNOWN until a "
          "real sample answers." % fault)
    if n >= 2:
        speak(msgs, st, "canary_inconclusive_escalation", "escalated",
              "🛑 gemini-web2api: %d consecutive canary samples reached no verdict. The paid "
              "tier is UNKNOWN and the last real verdict is stale — this is not a quiet "
              "account, it is a blind check. Last cause: %s"
              % (n, st["last_canary_reason"]))


def write_state(d):
    try:
        json.dump(d, open(STATE, "w"))
    except Exception:
        pass


# ---------------------------------------------------------------- availability checks

def engine_check(msgs, st):
    """Can we even ask the engine? A wedged Docker daemon makes every other check meaningless:
    docker inspect/restart raise, and the old code swallowed that and returned — so a wedged
    engine looked exactly like a healthy one with nothing to do."""
    try:
        r = dk("info", "--format", "{{.ServerVersion}}", timeout=DOCKER_INFO_TIMEOUT)
        ver = (r.stdout or "").strip()
        ok = r.returncode == 0 and bool(ver)
        why = (r.stderr or "").strip().splitlines()[:1]
        why = why[0][:200] if why else "docker info gave no answer"
    except subprocess.TimeoutExpired:
        ok, ver, why = False, "", "docker info did not answer within %ds" % DOCKER_INFO_TIMEOUT
    except FileNotFoundError:
        ok, ver, why = False, "", "no docker CLI at %s" % DOCKER
    except Exception as e:
        ok, ver, why = False, "", repr(e)[:200]

    if ok:
        speak(msgs, st, "engine", "ok",
              "✅ Docker engine answering again (server %s)." % ver)
    else:
        speak(msgs, st, "engine", "cannot-ask",
              "🛑 WATCHDOG BLIND: cannot ask the Docker engine on the Max (%s). "
              "This is NOT 'nothing to do' — the containers may be wedged and nothing can be "
              "inspected or restarted from here. Restart the OrbStack engine on the M1 Max, "
              "then check http://127.0.0.1:8083/ and the gemini4 alias." % why)
    return ok


def proxy_probe():
    """One plain GET / with a 10 s budget. The engine can be perfectly healthy while the proxy
    inside it is hung — that is the failure that went unnoticed for 34 hours."""
    try:
        with urllib.request.urlopen(PROXY + "/", timeout=PROXY_PROBE_TIMEOUT) as r:
            d = json.loads(r.read().decode())
        if d.get("status") == "ok":
            return True, str(d.get("version", "?")), ""
        return False, "", "GET / returned status=%r" % d.get("status")
    except Exception as e:
        return False, "", repr(e)[:200]


def proxy_check(msgs, st, can_ask_engine):
    ok, ver, why = proxy_probe()
    if ok:
        speak(msgs, st, "proxy", "ok",
              "✅ gemini-web2api answering again (version %s)." % ver)
        return True

    # Not answering. Say so; then, if we can still talk to the engine, try to fix it and
    # report what the restart actually achieved (no optimistic claims).
    restarted = ""
    if can_ask_engine:
        try:
            status = dk("inspect", "-f", "{{.State.Status}}", "gemini-web2api").stdout.strip()
        except Exception as e:
            status = ""
            restarted = " (could not inspect: %s)" % repr(e)[:80]
        if status == "running":
            try:
                dk("restart", "gemini-web2api", timeout=RESTART_TIMEOUT)
                restarted = " Restarted the container."
            except Exception as e:
                restarted = " Restart attempt failed: %s" % repr(e)[:80]
        elif status:
            try:
                dk("start", "gemini-web2api", timeout=RESTART_TIMEOUT)
                restarted = " Container was '%s' — started it." % status
            except Exception as e:
                restarted = " Start attempt failed: %s" % repr(e)[:80]
        if restarted:
            time.sleep(5)
            again, ver2, _ = proxy_probe()
            restarted += (" Still not answering after that." if not again
                          else " It answers again now (version %s)." % ver2)

    speak(msgs, st, "proxy", "down",
          "🛑 gemini-web2api is NOT ANSWERING on %s (GET / failed: %s).%s "
          "Every agent using the gemini4 alias is broken until this is back."
          % (PROXY, why, restarted))
    return False


def image_after_recovery(msgs, st, tok, key):
    """The one test we could not run while the account was on the free tier: once the paid tier is
    back, does an IMAGE request actually come back with pixels? Fires exactly one small job at
    recovery and reports what the request log says — so "the tier is back" and "images work" are not
    assumed to be the same thing."""
    base_id = 0
    _, sbody = api("/admin/api/requests?limit=1&model=gemini-image", tok)
    try:
        base_id = int(json.loads(sbody)["items"][0]["id"])
    except Exception:
        pass
    body = json.dumps({"model": "gemini-image", "stream": False,
                       "messages": [{"role": "user",
                                     "content": "a plain grey server rack on a concrete floor, "
                                                "flat illustration, no text"}]}).encode()
    req = urllib.request.Request(PROXY + "/v1/chat/completions", data=body,
                                headers={"Authorization": "Bearer " + key,
                                         "Content-Type": "application/json"})
    t0 = time.time()
    http, text = 0, ""
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            http, text = r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        http, text = e.code, e.read().decode()
    except Exception as e:
        text = repr(e)

    ok = http == 200 and ('"error"' not in text[:200])
    up, ms = "", ""
    for _ in range(8):
        _, sbody = api("/admin/api/requests?limit=5&model=gemini-image", tok)
        try:
            rows = [i for i in json.loads(sbody)["items"] if int(i["id"]) > base_id]
        except Exception:
            rows = []
        if rows:
            top = max(rows, key=lambda i: int(i["id"]))
            up, ms = str(top.get("upstream_model")), str(top.get("total_ms"))
            break
        time.sleep(1)

    if ok:
        msgs.append("✅📷 gemini-web2api: paid tier is back AND image generation works "
                    "(upstream %s, %s ms, %.0fs wall). Nano banana is usable again."
                    % (up or "?", ms or "?", time.time() - t0))
    else:
        msgs.append("⚠️📷 gemini-web2api: the paid tier is back (text models answer as paid) but an "
                    "IMAGE request still fails — upstream %s: %s. That rules the account out and "
                    "points at the artifact/parser path, so this needs a real fix, not patience."
                    % (up or "?", (text or "")[:180].replace("\n", " ")))
    st["image_check_at"] = int(time.time())
    st["image_check_ok"] = ok


def clock_check(msgs, st, can_ask_engine):
    """The OrbStack VM's clock drifts (measured 1 h 43 m behind the host, growing). That corrupts
    every log correlation, and a clock that far behind can also confuse cookie-expiry and TLS
    checks inside the containers. Cheap to measure: ask a throwaway container for epoch seconds."""
    if not can_ask_engine:
        return
    try:
        out = dk("run", "--rm", "--entrypoint", "/bin/sh", "zeroclaw:mattermost",
                 "-c", "date +%s", timeout=60).stdout.strip()
        vm = int(out.splitlines()[-1])
    except Exception:
        return                      # image missing or engine busy — not worth an alert of its own
    drift = int(time.time()) - vm
    if abs(drift) > 120:
        speak(msgs, st, "clock", "drift",
              "⚠️ the OrbStack VM's clock is %d min %s the host. Every log timestamp out of that "
              "container is offset by the same amount, which makes cross-agent timeline comparisons "
              "wrong (it has already produced three false 'your probe never arrived' readings). An "
              "engine restart resyncs it."
              % (abs(drift) // 60, "behind" if drift > 0 else "ahead of"))
    else:
        speak(msgs, st, "clock", "ok", "✅ OrbStack VM clock back in sync (±%ds)." % abs(drift))


def pin_check(msgs, st, can_ask_engine):
    """This fix is only as good as the next `docker run`. Warn if the live container drifts back
    to a moving tag or loses its restart policy."""
    if not can_ask_engine:
        return
    try:
        out = dk("inspect", "-f", "{{.Config.Image}}|{{.HostConfig.RestartPolicy.Name}}",
                 "gemini-web2api").stdout.strip()
    except Exception:
        return
    img, _, restart = out.partition("|")
    if not img:
        return
    problems = []
    if "@sha256:" not in img:
        problems.append("image is not pinned (%s)" % img)
    if restart not in ("unless-stopped", "always"):
        problems.append("restart policy is '%s'" % restart)
    if problems:
        speak(msgs, st, "pin", "drift",
              "⚠️ gemini-web2api runtime drift: %s. Re-apply ~/gemini2api/docker-compose.yml "
              "(pinned digest + restart unless-stopped), then `docker compose up -d`."
              % "; ".join(problems))
    else:
        speak(msgs, st, "pin", "ok", "✅ gemini-web2api pinned and restart-policied again.")


def container_check(msgs, st):
    """Keep the ZeroClaw container alive: restart if the container or its gateway is down."""
    try:
        status = dk("inspect", "-f", "{{.State.Status}}", "zeroclaw").stdout.strip()
    except Exception as e:
        # The engine check has already reported the 'cannot ask' fault; do not double-report,
        # but do not pretend this is fine either.
        speak(msgs, st, "container", "unknown",
              "⚠️ zeroclaw state unknown — docker inspect did not answer (%s)." % repr(e)[:120],
              remind_after=REMIND_AFTER)
        return
    if not status:
        # Empty output is not a state. Saying "the container was ''" and firing a restart
        # against a daemon that cannot answer is noise dressed up as a diagnosis.
        speak(msgs, st, "container", "unknown",
              "⚠️ zeroclaw state unknown — docker inspect returned nothing.",
              remind_after=REMIND_AFTER)
        return
    if status != "running":
        try:
            dk("restart", "zeroclaw", timeout=RESTART_TIMEOUT)
        except Exception:
            pass
        speak(msgs, st, "container", "was-%s" % status,
              "🔧 zeroclaw container was '%s' — restarted it." % status)
        return
    try:
        h = urllib.request.urlopen("http://127.0.0.1:42617/health", timeout=15).read().decode()
        healthy = '"status":"ok"' in h
    except Exception:
        healthy = False
    if not healthy:
        try:
            dk("restart", "zeroclaw", timeout=RESTART_TIMEOUT)
        except Exception:
            pass
        speak(msgs, st, "container", "unhealthy-restarted",
              "🔧 zeroclaw gateway was unhealthy — restarted the container.")
    else:
        speak(msgs, st, "container", "healthy", "✅ zeroclaw healthy again.")


def cookie_db():
    """Path of the Firefox cookie DB (`cookies.sqlite`) the guard reads, or None.

    Pick the profile that actually HAS a cookies.sqlite, newest first, and prefer a
    `.default-release` profile over a stale `.default` one. The old rule (newest profile
    DIRECTORY by mtime) silently chose a `.default` profile with no cookie DB at all, which
    reads as "no usable cookie" even while the live login sits in default-release.

    GUL-1387: this file's identity is also what decides an import — see db_identity().
    """
    profs = glob.glob(os.path.expanduser("~/Library/Application Support/Firefox/Profiles/*default*"))
    profs = [p for p in profs if os.path.exists(os.path.join(p, "cookies.sqlite"))]
    if not profs:
        return None
    release = [p for p in profs if p.endswith(".default-release")]
    src = os.path.join(max(release or profs, key=os.path.getmtime), "cookies.sqlite")
    return src if os.path.exists(src) else None


def db_identity(src):
    """The cookie DB file's identity: `{"mtime": ..., "size": ...}`, or None if unreadable.

    GUL-1387 (measured 2026-11-11 21:51Z): with Firefox quit, `cookies.sqlite` is frozen while the
    proxy keeps rotating its own copy of the pair, so the harvested fingerprint diverges from
    `cookie_hash` permanently — in the wrong direction. A hash-first guard therefore re-imported
    the frozen DB on every tick, the candidate failed `/check`, and the failure path retired the
    entry that was the only owner of the LIVE cookie. The file cannot lie that way: it changes
    only when the browser writes it. `mtime` alone is not enough — a rewrite can land in the same
    clock tick — hence `size` too.
    """
    try:
        s = os.stat(src)
    except (OSError, TypeError):
        return None
    return {"mtime": s.st_mtime, "size": s.st_size}


def same_db(recorded, current):
    """Does a recorded `import_db` describe the DB on disk right now? Absent or junk = no."""
    if not isinstance(recorded, dict) or not current:
        return False
    try:
        return (abs(float(recorded.get("mtime")) - float(current["mtime"])) < 0.000001
                and int(recorded.get("size")) == int(current["size"]))
    except (TypeError, ValueError):
        return False


def db_decision(st, current, n_valid=0):
    """Should this tick touch the pool? The cookie DB FILE decides, not the cookie hash.

    Returns (import_needed, why, skipped_reason):
      - no `import_db` in the state file (every pre-change state) -> baseline only, no import;
      - DB identical to the recorded `import_db` -> skip the whole import block, silently,
        UNLESS the pool is empty: a dead pool is its own reason to import (GUL-1313), and
        waiting for Firefox to write the DB again leaves the proxy without a login for hours;
      - DB changed -> True, the caller imports exactly as before and records the new identity.
    An active DB with no `import_db` still gets a reason recorded, so the next tick is provably
    an unchanged one and cannot mistake a missing baseline for a fresh login.

    `n_valid` is the number of enabled pool entries. Without it a frozen DB gated the whole
    import block, `import_decision()` and all, so the GUL-1313 pool-empty import was
    unreachable and the proxy stayed dead until Firefox happened to write the DB again.
    """
    recorded = st.get("import_db")
    if current is None:
        return True, None, None          # no DB at all: the harvest alarm is the honest one
    if recorded is None:
        st["import_db"] = current
        return False, "baseline", (
            "firefox DB adopted as the import baseline (cookies.sqlite mtime %d, size %d): "
            "baseline recorded, no import" % (int(current["mtime"]), int(current["size"])))
    if same_db(recorded, current):
        if not n_valid:
            # GUL-1313: the DB has not moved but the pool has nothing left — re-importing the
            # same session is the only path back, and the file is not the blocker here.
            return True, "pool-empty", None
        return False, "frozen", (
            "firefox DB unchanged since the last import (cookies.sqlite mtime %d, size %d): "
            "import skipped, no pool write" % (int(recorded["mtime"]), int(recorded["size"])))
    return True, "db-changed", None


def _host_rank(host):
    """How specific a cookie host is. Lower wins when the same name appears twice.

    `.google.com` is the broadest host in the jar, so it loses to every exact host:
    a browser signs the same `OSID` on `.google.com`, `accounts.google.com` and
    `gemini.google.com`, and the gemini-scoped one is what the app actually checks.
    """
    h = (host or "").lower()
    for i, exact in enumerate(("gemini.google.com", "accounts.google.com", "ogs.google.com")):
        if h == exact:
            return i
    if h.endswith(".google.com") and h != ".google.com":
        return 10          # some other google subdomain: more specific than the bare domain
    if h == ".google.com":
        return 20          # broadest
    return 30


def harvest_firefox():
    """Return a 'k=v; ...' cookie string from the Firefox profile, or None.

    Every live `%google.com` cookie goes in, not just `WANT`. GUL-2577 measured this on a
    fresh owner login: the old harvest emitted 9 cookies (only the `.google.com` names) and
    `/check` answered "redirected to the login page", while the same DB — same minute, with
    the host-scoped cookies kept — emitted 28 and validated. So `WANT` is only the gate
    ("is this a login at all"), never the payload; dropping `LSID`, `__Host-GAPS`,
    gemini's `OSID`/`COMPASS` makes a good login look signed out and got it deleted.

    Where one name exists on several hosts the most specific host wins (see `_host_rank`),
    because a cookie header cannot carry the same name twice and mean both.
    """
    src = cookie_db()
    if not src:
        return None
    tmp = SCRATCH + "/_guard_ck.sqlite"
    try:
        shutil.copy(src, tmp)
        try:
            shutil.copy(src + "-wal", tmp + "-wal")
        except Exception:
            pass
        con = sqlite3.connect(tmp)
        rows = con.execute(
            "SELECT name, value, host FROM moz_cookies WHERE host LIKE '%google.com'"
        ).fetchall()
        con.close()
    except Exception:
        return None
    finally:
        for f in (tmp, tmp + "-wal"):
            if os.path.exists(f):
                os.remove(f)
    best = {}
    for name, value, host in rows:
        if not name or not value:
            continue
        rank = _host_rank(host)
        if name not in best or rank < best[name][0]:
            best[name] = (rank, value)
    if len([w for w in WANT if w in best]) < 6:
        return None
    return "; ".join("%s=%s" % (n, best[n][1]) for n in sorted(best))


def fingerprint(ck):
    """What makes two harvests the SAME login: the STABLE cookies only, in WANT order.

    Deliberately not the whole string. __Secure-1PSIDTS/__Secure-1PSIDCC rotate on their own, so
    hashing them turns "Firefox touched google.com" into "the user logged in again". A real
    re-login changes SID/HSID/SSID/APISID/SAPISID/__Secure-1PSID, so it is still caught.

    The full `ck` string is what gets uploaded — this is only the identity used for the decision.
    """
    got = {}
    for part in ck.split("; "):
        k, _, v = part.partition("=")
        if k:
            got[k] = v
    return "; ".join("%s=%s" % (w, got[w]) for w in STABLE if w in got)


def main():
    # Credentials are NOT allowed to be a precondition for the availability checks: a broken
    # env file used to abort the whole run (210 consecutive failures once), which is the same
    # blind watchdog by another route.
    try:
        E = env()
    except Exception:
        E = {}
    tok, key = E.get("ADMIN_TOKEN", ""), E.get("GEMINI_WEB_API_KEY", "")
    st = read_state()
    msgs = []

    # 1) availability first — a wedged engine or a hung proxy invalidates everything below
    can_ask_engine = engine_check(msgs, st)
    container_check(msgs, st)
    pin_check(msgs, st, can_ask_engine)
    clock_check(msgs, st, can_ask_engine)
    proxy_ok = proxy_check(msgs, st, can_ask_engine)

    if SKIP_COOKIES:
        write_state(st)
        print("\n".join(m for m in msgs if m))
        return

    if not tok or not key:
        speak(msgs, st, "creds", "missing",
              "⚠️ gemini-web2api guard: credentials unreadable at %s — cookie pool and paid-tier "
              "checks are SKIPPED (proxy availability above is still checked)." % ENVF)
        write_state(st)
        print("\n".join(m for m in msgs if m))
        return

    if not proxy_ok:
        # Cannot reach the admin API either; do not claim "no valid cookie" — that is a
        # different diagnosis and it is exactly the misread that hid the wedge.
        write_state(st)
        print("\n".join(m for m in msgs if m))
        return

    artifact_check(msgs, st, tok)

    # Pool state BEFORE the import decision: an empty pool is itself a reason to import (GUL-1313).
    # Cheap, and the alternative is a guard that runs every 30 min for eight hours and does nothing.
    s_code, sbody = api("/admin/api/cookies", tok)
    if s_code == 0:
        speak(msgs, st, "admin", "unreachable",
              "⚠️ gemini-web2api answers GET / but its admin API does not (%s). "
              "Cookie pool and entitlement cannot be checked." % sbody[:120])
        write_state(st)
        print("\n".join(m for m in msgs if m))
        return
    st.pop("admin", None)
    try:
        n_valid = json.loads(sbody).get("enabled", 0)
    except Exception:
        n_valid = 0

    # GUL-1387: the cookie DB FILE decides an import, not the cookie hash. A frozen
    # cookies.sqlite means "the browser has not written a new login", and that is the only
    # question the import is allowed to answer — importing the same frozen pair again costs a
    # Google /check round-trip and, when it fails, retires the live cookie. The hash is still
    # what note_import() records; it just no longer decides.
    db = cookie_db()
    db_now = db_identity(db) if db else None
    need_import, why, skipped = db_decision(st, db_now, n_valid)
    if skipped:
        st["import_skipped_reason"] = skipped
    do_import = False
    # GUL-2577: the session-killer fault ends the moment the browser is gone. No path below will
    # tell us, so settle it here — otherwise a stale firefox-live-jar record keeps re-nagging.
    if not firefox_up():
        clear_fault(st, "firefox-live-jar")
    if need_import:
        ck = harvest_firefox()
        if not ck:
            speak(msgs, st, "last_pool", "empty-harvest",
                  "⚠️ gemini-web2api: no usable cookie found in the Firefox profile "
                  "(no google.com cookies / no profile). Paid models are unavailable; "
                  "requests fall back to anonymous 3.5 Flash-Lite.")
            write_state(st)
            print("\n".join(m for m in msgs if m))
            return

        h = hashlib.sha256(fingerprint(ck).encode()).hexdigest()[:16]
        do_import, why = import_decision(h, st, n_valid)
        if not do_import and why is None:
            # The DB file moved, so the browser wrote a login — the file wins even when the
            # fingerprint already matches (a rewrite that only touched the login, or a state
            # file that was seeded from the wrong DB). `import_decision` only ever answers
            # "nothing to do" when the hash is unchanged, which is not the question any more.
            if n_valid and st.get("entitlement") == "degraded":
                why = "degraded"        # same pause as a hash-first re-login on a throttled tier
            else:
                do_import, why = True, "db-changed"

    # "baseline" and "frozen" fall through silently on purpose: neither is a fault, and a stale
    # DB must never speak the "browser session expired" line.
    if not do_import and why == "degraded":
        speak(msgs, st, "import_hold", "paused",
              "⏸ gemini-web2api: paid tier degraded — cookie re-import paused on purpose. "
              "Importing now just re-validates against a throttled account (429) and deletes the "
              "candidate again. It resumes by itself when the tier comes back.")
    elif do_import:
        st.pop("import_hold", None)
        if why == "pool-empty":
            # GUL-2577: this used to be an unconditional append, so a dead jar posted the same
            # sentence into chat every 30 min for 13 days. It is now a note, not an escalation:
            # the escalation belongs to the verdict below ("dead-jar"), which names the owner
            # action and does not fire twice for the same root cause.
            speak(msgs, st, "pool_empty", "empty",
                  "🔁 gemini-web2api: the cookie pool is empty (no enabled account) but the "
                  "Firefox login has not changed — re-checking the same session.")
        if st.get("dead_jar_hash") == h:
            # GUL-2577 item 3: /check already proved THIS jar signed out. Re-posting it costs a
            # Google round-trip and can only return the same verdict, so stop harvesting a jar
            # known dead — the browser login is the only thing that can change the answer.
            dead_jar_fault(msgs, st, firefox_up())
            write_state(st)
            print("\n".join(m for m in msgs if m))
            return
        # 1) add the candidate FIRST — never drop a working cookie before the new one proves itself
        st_code, body = api("/admin/api/cookies", tok, "POST",
                            {"label": "wojtek-ai-pro", "cookie": ck,
                             "note": "auto re-import by cookie guard"})
        new_id = None
        try:
            new_id = json.loads(body).get("id")
        except Exception:
            pass
        if not new_id:
            msgs.append("⚠️ gemini-web2api guard: could not add the harvested cookie (HTTP %s). "
                        "Existing pool left untouched." % st_code)
            write_state(st)
            print("\n".join(m for m in msgs if m))
            return

        c_code, cbody = api("/admin/api/cookies/%s/check" % new_id, tok, "POST")
        ok = False
        try:
            ok = bool(json.loads(cbody).get("ok"))
        except Exception:
            pass

        if not ok:
            # 2a) candidate is dead — remove it, keep whatever was already working
            api("/admin/api/cookies/%s" % new_id, tok, "DELETE")
            if check_verdict(cbody) == "signed_out":
                # GUL-2577: a login redirect is a SIGNED-OUT session, not a broken pool. Record the
                # jar so the next ticks skip the /check entirely, and name the browser login.
                st["dead_jar_hash"] = h
                st["dead_jar_at"] = int(time.time())
                dead_jar_fault(msgs, st, firefox_up())
                write_state(st)
                print("\n".join(m for m in msgs if m))
                return
            speak(msgs, st, "rejected_hash", h,
                  "⚠️ gemini-web2api guard: the Firefox cookie is present but NOT a valid login "
                  "(browser session expired). Paid models unavailable — open Firefox, visit "
                  "gemini.google.com to refresh the session. Previous pool entry kept.")
            write_state(st)
        else:
            # 2b) candidate verified — now retire the older entries
            s_code, sbody = api("/admin/api/cookies", tok)
            try:
                old = [i["id"] for i in json.loads(sbody)["items"] if i["id"] != new_id]
            except Exception:
                old = []
            for oid in old:
                api("/admin/api/cookies/%s" % oid, tok, "DELETE")
            note_import(st, h, int(time.time()))
            # GUL-1387: record the file identity ONLY after the candidate validated. A failed
            # /check must keep the previous baseline, so the next tick tries the same DB again
            # instead of silently skipping a login the browser already wrote.
            fresh_db = db_identity(db) if db else None
            if fresh_db:
                st["import_db"] = fresh_db
            st.pop("import_skipped_reason", None)
            msgs.append("✅ gemini-web2api: fresh cookie imported and validated"
                        + (" (retired %d stale entry/ies)." % len(old) if old else "."))
            # healthy again: end the faults this import just fixed, so a repeat escalates as new
            clear_fault(st, "dead-jar", "pool-empty", "rejected")
            st.pop("dead_jar_hash", None)
            st.pop("dead_jar_at", None)
            if firefox_up():
                # GUL-2577 item 2: the import worked, but a Firefox left open on the same login
                # rotates __Secure-1PSIDTS alongside the proxy and revokes what we just imported.
                raise_fault(msgs, st, "firefox-live-jar",
                      "⚠️ gemini-web2api: Firefox running with a live Gemini tab on m1max — quit "
                      "it after the import or Google will revoke the session. The cookie was just "
                      "validated, but the browser is rotating the same __Secure-1PSIDTS the proxy "
                      "now uses, and that is what killed the last session.",
                      "⚠️ gemini-web2api: Firefox has been left running with a live Gemini tab on "
                      "m1max for %(age)s since the import. The session survives only until Google "
                      "sees the two rotators disagree — every paid model (4 Argon, 3.1 Pro, 3.8 "
                      "Flash) dies with it. Owner action: quit Firefox on m1max and leave it shut; "
                      "the proxy is the only rotator.",
                      "quit Firefox on m1max and leave it shut")

    # canary: what did the server ACTUALLY serve? (the only trustworthy identity signal)
    # Skip it when the pool has no valid cookie — with no login the proxy correctly refuses
    # paid models, and firing anyway produces a misleading "canary failed" error.
    s_code, sbody = api("/admin/api/cookies", tok)
    if s_code == 0:
        # proxy answered GET / a moment ago but the admin API does not — say that plainly
        speak(msgs, st, "admin", "unreachable",
              "⚠️ gemini-web2api answers GET / but its admin API does not (%s). "
              "Cookie pool and entitlement cannot be checked." % sbody[:120])
        write_state(st)
        print("\n".join(m for m in msgs if m))
        return
    st.pop("admin", None)
    try:
        n_valid = json.loads(sbody).get("enabled", 0)
    except Exception:
        n_valid = 0
    if not n_valid:
        speak(msgs, st, "entitlement", "no-cookie",
              "⚠️ gemini-web2api: no valid cookie in the pool — paid models (4 Argon, 3.1 Pro, "
              "3.8 Flash) are unavailable; anything using the proxy is on anonymous "
              "3.5 Flash-Lite.")
        st["checked_at"] = int(time.time())
        write_state(st)
        print("\n".join(m for m in msgs if m))
        return

    # While the paid tier is degraded the account is usually RATE LIMITED, and every canary is
    # another premium-model request that works against the cooldown. Back off to hourly probes
    # and stay silent until it recovers. Exception: a pool that was empty at the top of this run
    # and has just been refilled — a fresh account has its own quota and we need to know NOW
    # whether the import actually restored the paid tier (GUL-1313).
    now = int(time.time())
    # GUL-2167: a canary killed mid-flight leaves its per_ip_concurrent slot behind (the proxy's
    # limit is 2), so the next run is refused locally and that self-inflicted 429 used to be read
    # as a slow model. After a leak, send nothing until the proxy frees the slot by itself: a probe
    # before that only re-reads the same refusal and spends the request budget.
    leak_until = int_or_none(st.get("slot_leak_until"))
    if leak_until is not None and now < leak_until:
        write_state(st)
        print("\n".join(m for m in msgs if m))
        return
    if st.get("entitlement") == "degraded":
        st.setdefault("degraded_since", now)
    just_refilled = do_import and why == "pool-empty"
    if just_refilled:
        st["last_canary"] = 0
    if st.get("entitlement") == "degraded" and (now - st.get("last_canary", 0)) < 3600:
        degraded_escalation(msgs, st)
        write_state(st)
        print("\n".join(m for m in msgs if m))
        return
    st["last_canary"] = now

    # GUL-1339: the log can name the cause for free. Read it first; a chat request spent on a
    # known-dead cookie or a known-slow model changes nothing but the request budget.
    cause, evidence = log_first_cause(tok, st)
    if cause:
        fault = ("the request log says the cookie is dead — SNlM0e is missing (the browser "
                 "session expired or is not signed in), so no canary was sent."
                 if cause == "dead-cookie" else
                 "the request log says the model is slow — Client.Timeout / context deadline "
                 "exceeded, so no canary was sent.")
        note_inconclusive(msgs, st, int(time.time()), evidence, fault)
        write_state(st)
        print("\n".join(m for m in msgs if m))
        return

    # Attribute the canary to ITS OWN log row, not to "whatever is newest". Two traps here:
    #  - image/video jobs land in the same log, so a blind limit=1 once reported an image job
    #    ('Nano Banana') as a paid-tier downgrade;
    #  - the row id is monotonic, the `ts` field is NOT reliable (observed drifting ~200 s
    #    behind the host clock), so we key on id > baseline and filter by model.
    base_id = 0
    s_code, sbody = api("/admin/api/requests?limit=1", tok)
    try:
        base_id = int(json.loads(sbody)["items"][0]["id"])
    except Exception:
        pass

    body = json.dumps({"model": CANARY_MODEL,
                       "messages": [{"role": "user", "content": "ping"}]}).encode()
    req = urllib.request.Request(PROXY + "/v1/chat/completions", data=body,
                                headers={"Authorization": "Bearer " + key,
                                         "Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=canary_timeout_s()).read()
    except Exception as e:
        status, detail = canary_error_status_text(e)
        if classify_canary_error(status, detail, st, now) == "slot_leak":
            # The refusal is local and self-inflicted: the killed canary's slot is still held and
            # the account's paid tier has said nothing about itself. The last real verdict stands,
            # no inconclusive sample is recorded — but do not spend another request on the same
            # refusal for an hour.
            st["slot_leak_until"] = now + SLOT_LEAK_BACKOFF_S
            st["checked_at"] = now
            speak(msgs, st, "slot_leak", "leaked",
                  "⚠️ gemini-web2api canary: SLOT LEAK — the previous canary was killed before it "
                  "answered and its per_ip_concurrent slot was never released, so this sample was "
                  "refused locally: %s. That is not Google and not a slow model, so the paid-tier "
                  "verdict is left alone and no canary runs for the next %d min."
                  % (str(detail)[:160], SLOT_LEAK_BACKOFF_S // 60))
            write_state(st)
            print("\n".join(m for m in msgs if m))
            return
        note_inconclusive(msgs, st, int(time.time()),
                          "canary request failed: %s" % detail,
                          "the canary request failed (%s)." % (str(detail)[:200],))
        write_state(st)
        print("\n".join(m for m in msgs if m))
        return

    up = ""
    for _ in range(10):
        s_code, sbody = api("/admin/api/requests?limit=10&model=%s" % CANARY_MODEL, tok)
        try:
            rows = [i for i in json.loads(sbody)["items"] if int(i["id"]) > base_id]
        except Exception:
            rows = []
        if rows:
            up = max(rows, key=lambda i: int(i["id"])).get("upstream_model") or ""
            break
        time.sleep(1)

    if not up:
        note_inconclusive(msgs, st, int(time.time()),
                          "canary went out but no log row matched it within 8 s",
                          "the canary went out but no log row matched it within 8 s, so the "
                          "served model cannot be verified.")
        write_state(st)
        print("\n".join(m for m in msgs if m))
        return
    st.pop("canary", None)

    paid_now = any(p in up for p in PAID)
    clear_inconclusive(st)
    was_degraded = st.get("entitlement") == "degraded"

    # Flapping is its own fault. Brief recoveries followed by fresh downgrades mean the account's
    # paid allowance is being burned by fleet load — a capacity problem, not an outage, and waiting
    # for a cooldown will never fix it.
    prev = st.get("entitlement")
    if prev is not None and (prev == "degraded") != (not paid_now):
        ts_log = [t for t in (st.get("transitions") or []) if now - t < 6 * 3600]
        ts_log.append(now)
        st["transitions"] = ts_log
    else:
        st["transitions"] = [t for t in (st.get("transitions") or []) if now - t < 6 * 3600]
    if len(st.get("transitions") or []) >= 4:
        speak(msgs, st, "flap", "flapping",
              "🛑 gemini-web2api: the paid tier has flipped %d times in 6 h. That is not an outage to "
              "wait out — the account's allowance is being spent by fleet traffic (long paid-chat runs "
              "count, not just images), so every quiet window gets re-burned within minutes. This needs "
              "a capacity decision: pace the heavy paid-model users, or add a second account/API key."
              % len(st["transitions"]))

    if up and not paid_now and st.get("entitlement") != "degraded":
        # Deliberately does NOT say "re-export the cookie". A paid model coming back cheap is
        # almost always a Google RATE LIMIT, and a fresh login does not restore the tier (tested).
        # Point the reader at the one place that can tell them apart: the browser.
        msgs.append("🛑 gemini-web2api: PAID TIER DOWNGRADED — asked for %s, server served '%s'. "
                    "Clients using this proxy are silently on a cheaper model. Likely a Google "
                    "rate limit, NOT a stale cookie — open gemini.google.com in the browser and "
                    "look for a usage notice with a reset time. Only re-import the cookie if the "
                    "browser also shows no login."
                    % (CANARY_MODEL, up))
    elif paid_now and st.get("entitlement") != "ok":
        msgs.append("✅ gemini-web2api: paid tier confirmed — %s served as '%s'." % (CANARY_MODEL, up))
    st["entitlement"] = "ok" if paid_now else "degraded"
    note_entitlement(st, paid_now, now, was_degraded)
    if paid_now:
        # GUL-2604: the paid tier answered again, so the board fault it raised is resolved. The
        # next degradation is a NEW fault and has to speak and escalate again on its own.
        clear_fault(st, "paid-tier")
    degraded_escalation(msgs, st)
    st["last_upstream"] = up
    st["checked_at"] = int(time.time())

    # recovery is the only moment the image path can be tested honestly — see image_after_recovery
    if paid_now and was_degraded:
        image_after_recovery(msgs, st, tok, key)

    write_state(st)
    print("\n".join(m for m in msgs if m))


if __name__ == "__main__":
    main()
