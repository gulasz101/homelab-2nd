#!/usr/bin/env python3
"""gemini-guard-escalation-check.py — GUL-2577 / GUL-2604: escalate once, then re-nag daily.

Runs `host/m1max/gemini-web2api/guard.py` as a subprocess against a stub proxy, a stub
docker CLI and a fake Firefox profile, so no Max, container, network or real cookie is
needed. The stub counts the pool calls it receives, which is how "stop harvesting a jar
already known dead" is proven: a second tick over the same signed-out jar must not cost
a single POST /check. It counts chat requests too, which is how "a degraded tick files to
the board without spending a canary" is proven.

Scenarios
  A  signed-out jar (/check answers "被重定向到登录页")  -> names the browser login, one
                                                          ESCALATE marker, then silence
  B  same jar 25 h later                                -> one re-nag carrying the age
  C  same jar 8 days later                              -> re-nag + marker again
  D  live jar + Firefox running                          -> "quit it after the import"
  E  paid tier degraded, hourly probe already spent     -> GUL-2604: the speculation
                                                          stops being a chat-only line and
                                                          becomes exactly one
                                                          `ESCALATE paid-tier | action | msg`
  F  same degradation 25 h later                        -> daily re-nag with the age, no marker
  G  same degradation 8 days later                      -> one re-escalate, then silence
  H  a paid canary after 2 h of health                  -> fault cleared; a FRESH degradation
                                                          speaks and escalates again

One `AC-n: PASS|FAIL <reason>` line per criterion; exit 1 if any FAILs. `--ac AC-n`
(repeatable) runs the scenarios and prints only the criteria asked for.
"""
import http.server
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
HOSTDIR = os.path.dirname(HERE)
GUARD = os.path.join(HOSTDIR, "gemini-web2api", "guard.py")

COOKIES = ["SID", "HSID", "SSID", "APISID", "SAPISID",
           "__Secure-1PSID", "__Secure-1PSIDTS", "__Secure-1PAPISID", "__Secure-1PSIDCC"]

# verbatim from the live proxy (2026-12-02, dead Firefox jar on m1max)
SIGNED_OUT = {"ok": False, "detail": "cookie 无效：被重定向到登录页", "proxy_name": "直连",
              "took_ms": 178}

DOCKER_STUB = """#!/bin/sh
if [ "$1" = "info" ]; then echo "27.0.0"; exit 0; fi
if [ "$1" = "inspect" ]; then
  case "$3" in
    *State.Status*) echo running ;;
    *) echo 'ghcr.io/zexadev/gemini-web2api-go@sha256:0000000000000000000000000000000000000000000000000000000000000000|unless-stopped' ;;
  esac
  exit 0
fi
if [ "$1" = "run" ]; then date +%s; exit 0; fi
exit 0
"""


class Stub(object):
    """Stub proxy that remembers its pool and counts what the guard did to it."""

    def __init__(self):
        self.pool = []                 # [{"id": n, ...}]
        self.check_reply = {"ok": False, "detail": "nope"}
        self.checks = 0
        self.adds = 0
        self.deletes = 0
        self.chats = 0                 # POST /v1/chat/completions served (canary + image)
        self.rows = []                 # request log, oldest first
        self.serve_log = False         # off: /admin/api/requests answers an empty log
        self.upstream = "3.5 Flash-Lite"   # what the stub's own chat row carries
        self._row_id = 200
        self._next = 100
        self._srv = None

    def reset_log(self, serve=False, upstream="3.5 Flash-Lite"):
        self.rows = []
        self.serve_log = serve
        self.chats = 0
        self.upstream = upstream

    def add_row(self, model, upstream, status=200):
        self._row_id += 1
        self.rows.append({"id": self._row_id, "model": model or "unknown-model",
                          "status": status, "upstream_model": upstream,
                          "total_ms": 900, "error": "", "ts": int(time.time())})

    def _log(self, raw):
        """`/admin/api/requests`, newest first and filtered by the model query, like the real one.

        Empty until a scenario calls reset_log(serve=True), so the older scenarios keep the
        "the log says nothing about this sample" behaviour they were written against.
        """
        if not self.serve_log:
            return []
        q = urllib.parse.parse_qs(raw.partition("?")[2])
        model = (q.get("model") or [""])[0]
        try:
            limit = int((q.get("limit") or ["10"])[0])
        except ValueError:
            limit = 10
        rows = [r for r in self.rows if not model or r["model"] == model]
        return list(reversed(rows))[:max(0, limit)]

    def start(self):
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _send(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                path = self.path.partition("?")[0]
                if path == "/":
                    return self._send(200, {"status": "ok", "version": "stub"})
                if path == "/admin/api/cookies":
                    return self._send(200, {"items": stub.pool,
                                            "enabled": 1 if stub.pool else 0})
                if path == "/admin/api/requests":
                    return self._send(200, {"items": stub._log(self.path)})
                return self._send(404, {"error": "no GET route %s" % path})

            def do_POST(self):
                path = self.path.partition("?")[0]
                n = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(n) if n else b""
                if path == "/v1/chat/completions":
                    try:
                        model = str(json.loads(body.decode() or "{}").get("model") or "")
                    except Exception:
                        model = ""
                    stub.chats += 1
                    if stub.serve_log:
                        stub.add_row(model, stub.upstream)
                    return self._send(200, {"choices": [{"message": {"content": "pong"}}]})
                if path == "/admin/api/cookies":
                    stub.adds += 1
                    stub._next += 1
                    stub.pool.append({"id": stub._next, "health": "unknown", "fail_count": 0})
                    return self._send(200, {"id": stub._next})
                if re.match(r"^/admin/api/cookies/[^/]+/check$", path):
                    stub.checks += 1
                    return self._send(200, stub.check_reply)
                return self._send(404, {"error": "no POST route %s" % path})

            def do_DELETE(self):
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                stub.deletes += 1
                stub.pool = []
                return self._send(200, {"ok": True})

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    @property
    def port(self):
        return self._srv.server_address[1]

    def stop(self):
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()


def new_workspace(root, name):
    d = os.path.join(root, name)
    prof = os.path.join(d, "home", "Library", "Application Support", "Firefox", "Profiles",
                        "abc123.default-release")
    os.makedirs(prof)
    con = sqlite3.connect(os.path.join(prof, "cookies.sqlite"))
    con.execute("CREATE TABLE moz_cookies (name TEXT, value TEXT, host TEXT)")
    for c in COOKIES:
        con.execute("INSERT INTO moz_cookies VALUES (?,?,?)",
                    (c, "stub-value-not-a-real-cookie-" + c, ".google.com"))
    con.commit()
    con.close()

    envf = os.path.join(d, "gemini2api.env")
    with open(envf, "w") as f:
        f.write("ADMIN_TOKEN=stub-admin-token\nGEMINI_WEB_API_KEY=stub-web-key\n")
    os.chmod(envf, 0o600)

    docker = os.path.join(d, "docker")
    with open(docker, "w") as f:
        f.write(DOCKER_STUB)
    os.chmod(docker, 0o755)

    return {"dir": d, "home": os.path.join(d, "home"), "docker": docker,
            "state": os.path.join(d, "cookie_guard_state.json")}


def read_state(ws):
    with open(ws["state"]) as f:
        return json.load(f)


def write_state(ws, st):
    with open(ws["state"], "w") as f:
        json.dump(st, f)


def run_guard(ws, stub, firefox="0"):
    before = {"checks": stub.checks, "adds": stub.adds, "chats": stub.chats}
    env = dict(os.environ)
    env.pop("GUARD_SKIP_COOKIES", None)
    env.update({
        "HOME": ws["home"],
        "GUARD_DIR": ws["dir"],
        "GUARD_STATE": ws["state"],
        "GUARD_DOCKER": ws["docker"],
        "GUARD_PROXY": "http://127.0.0.1:%d" % stub.port,
        "GUARD_FIREFOX": firefox,
    })
    proc = subprocess.run([sys.executable, GUARD], capture_output=True, text=True,
                          timeout=180, env=env)
    lines = [l.strip() for l in (proc.stdout or "").splitlines() if l.strip()]
    return {"rc": proc.returncode, "lines": lines,
            "checks": stub.checks - before["checks"],
            "adds": stub.adds - before["adds"],
            "chats": stub.chats - before["chats"],
            "stderr": (proc.stderr or "").strip()}


MARKER = re.compile(r"^ESCALATE (\S+) \| ")


def markers(lines):
    return [MARKER.match(l).group(1) for l in lines if MARKER.match(l)]


def spoken(lines):
    return [l for l in lines if not MARKER.match(l)]


# ------------------------------------------------- GUL-2604: the paid tier on the board

# The container/engine checks speak for the fake Zeroclaw in this stub (the guard cannot reach
# 127.0.0.1:42617 here). They are not part of any acceptance criterion below.
INFRA = re.compile(r"zeroclaw|Docker engine|OrbStack|WATCHDOG|docker CLI|fetch_firefox", re.I)

# "1 d 0 h" / "1 d 1 h": hms() prints a day-granularity age, which is what a re-nag must carry.
AGE_1D = re.compile(r"\b1 d [01] h\b")


def escalate_fields(line):
    """(class, action, message) for a well-formed 3-field ESCALATE line, else None.

    The Air wrapper splits on ` | ` and files one Paperclip issue per class, so the shape is
    load-bearing: `ESCALATE <class> | <owner action> | <message>`.
    """
    parts = line.split(" | ")
    if len(parts) != 3 or not parts[0].startswith("ESCALATE "):
        return None
    cls, action, message = parts[0][len("ESCALATE "):].strip(), parts[1].strip(), parts[2].strip()
    if not cls or not action or not message:
        return None
    return cls, action, message


def quiet(lines):
    """The guard's own words, minus the container noise this stub is not answering about."""
    return [l for l in spoken(lines) if not INFRA.search(l)]


def firefox_db_identity(home):
    """The `{"mtime", "size"}` pair the guard records as `import_db` for a frozen jar."""
    db = os.path.join(home, "Library", "Application Support", "Firefox", "Profiles",
                      "abc123.default-release", "cookies.sqlite")
    s = os.stat(db)
    return {"mtime": s.st_mtime, "size": s.st_size}


def seed_degraded(ws, accum=7 * 3600, canary_age=60, faults=None, healthy_since=None):
    """A tick that finds the paid tier degraded with the hourly canary already spent.

    `import_db` matches the jar on disk, so the import block stays frozen and silent: this is a
    pure "degraded back-off" tick, the one that has to carry the escalation.
    """
    now = int(time.time())
    st = {"entitlement": "degraded",
          "import_db": firefox_db_identity(ws["home"]),
          "degraded_accum_s": accum,
          "degraded_since": now - accum,
          "last_canary": now - canary_age,
          "last_sample_at": now - 1800,
          "checked_at": now - 1800}
    if healthy_since is not None:
        st["healthy_since"] = healthy_since
    if faults:
        st["faults"] = faults
    write_state(ws, st)
    return st


# Fault timestamps are the pre-existing raise_fault() record: time travel through them, exactly
# as AC-3/AC-4 already do for the dead-jar class.
def age_fault(st, cls, since_s, spoken_s, escalated_s):
    rec = (st.get("faults") or {}).get(cls)
    if not isinstance(rec, dict):
        return False
    now = int(time.time())
    rec["since"] = now - since_s
    rec["spoken_at"] = now - spoken_s
    rec["escalated_at"] = now - escalated_s
    return True


def paid_tier_scenarios(root, stub, record):
    """GUL-2604 AC-7..AC-12: the degraded paid tier is a board fault, not a chat line."""

    # ---------------- E: the first degraded tick files exactly ONE board escalation
    stub.reset_log()
    stub.pool = [{"id": 555, "health": "ok", "fail_count": 0}]
    stub.check_reply = {"ok": True, "proxy_name": "直连", "took_ms": 200}
    ws = new_workspace(root, "e")
    seed_degraded(ws)
    e1 = run_guard(ws, stub)

    why = []
    marks = markers(e1["lines"])
    if marks != ["paid-tier"]:
        why.append("the first degraded tick escalated %r, want exactly ['paid-tier'] — a degraded "
                   "paid tier has to reach the board, not only the chat" % (marks,))
    fields = [f for f in (escalate_fields(l) for l in e1["lines"]) if f]
    if len(fields) != 1:
        why.append("%d well-formed 'ESCALATE <class> | <action> | <message>' lines, want 1: %r"
                   % (len(fields), [l for l in e1["lines"] if "ESCALATE" in l][:2]))
    elif fields[0][0] != "paid-tier":
        why.append("the marker names class %r, want 'paid-tier'" % (fields[0][0],))
    said = quiet(e1["lines"])
    if not said:
        why.append("the tick filed the escalation but said nothing a human can read: %r"
                   % (e1["lines"],))
    elif not any("paid" in l.lower() or "tier" in l.lower() for l in said):
        why.append("no spoken line names the paid tier: %r" % (said[:2],))
    record("AC-7", not why, "; ".join(why)
           or "first degraded tick: one ESCALATE paid-tier line, three fields")

    # ---------------- the second tick must stay quiet
    e2 = run_guard(ws, stub)
    why = []
    if markers(e1["lines"]) != ["paid-tier"]:
        why.append("the first tick did not escalate, so 'the second tick is silent' proves nothing: "
                   "%r" % (markers(e1["lines"]),))
    if markers(e2["lines"]):
        why.append("the second tick escalated again: %r" % (markers(e2["lines"]),))
    if quiet(e2["lines"]):
        why.append("the second tick said %r, want silence" % (quiet(e2["lines"])[:2],))
    record("AC-8", not why, "; ".join(why) or "second degraded tick: silent")

    # ---------------- the escalation itself must not cost a premium request
    why = []
    if markers(e1["lines"]) != ["paid-tier"]:
        why.append("the first tick did not escalate: %r" % (markers(e1["lines"]),))
    if e1["chats"] != 0:
        why.append("the degraded tick spent %d canary request(s) — the escalation belongs on the "
                   "back-off path, it must not cost a premium probe" % (e1["chats"],))
    record("AC-9", not why, "; ".join(why) or "degraded tick: 0 canary requests")

    # ---------------- F: the daily re-nag carries the age and does not re-escalate
    st = read_state(ws)
    why = []
    if not age_fault(st, "paid-tier", 25 * 3600, 25 * 3600, 25 * 3600):
        why.append("no 'paid-tier' record in the state after the first escalation (faults=%r), so "
                   "there is nothing to re-nag" % (list((st.get("faults") or {})),))
    else:
        st["entitlement"] = "degraded"
        st["degraded_accum_s"] = 7 * 3600
        st["last_canary"] = int(time.time())
        st.pop("degraded_long_at", None)
        write_state(ws, st)
        f1 = run_guard(ws, stub)
        said = quiet(f1["lines"])
        if len(said) != 1:
            why.append("the 25 h re-nag said %d line(s), want 1: %r" % (len(said), said[:2]))
        if not any(AGE_1D.search(l) for l in said):
            why.append("the re-nag does not carry the age ('1 d 1 h'): %r"
                       % (" ".join(said)[:220],))
        if markers(f1["lines"]):
            why.append("the daily re-nag re-escalated: %r" % (markers(f1["lines"]),))
    record("AC-10", not why, "; ".join(why)
           or "25 h old fault: one line with the age, no marker")

    # ---------------- G: a week-old fault re-escalates exactly once
    st = read_state(ws)
    why = []
    if not age_fault(st, "paid-tier", 8 * 86400, 25 * 3600, 8 * 86400):
        why.append("no 'paid-tier' record in the state, so nothing can re-escalate (faults=%r)"
                   % (list((st.get("faults") or {})),))
    else:
        st["entitlement"] = "degraded"
        st["degraded_accum_s"] = 8 * 86400
        st["last_canary"] = int(time.time())
        write_state(ws, st)
        g1 = run_guard(ws, stub)
        marks = markers(g1["lines"])
        if marks != ["paid-tier"]:
            why.append("a week-old paid-tier fault escalated %r, want exactly ['paid-tier']"
                       % (marks,))
        if len(quiet(g1["lines"])) != 1:
            why.append("the weekly re-escalate said %d chat line(s), want 1 (the age): %r"
                       % (len(quiet(g1["lines"])), quiet(g1["lines"])[:2]))
        g2 = run_guard(ws, stub)
        if markers(g2["lines"]):
            why.append("the tick right after the re-escalate escalated again: %r"
                       % (markers(g2["lines"]),))
    record("AC-11", not why, "; ".join(why)
           or "week-old fault: one re-escalate, then silence")

    # ---------------- H: recovery clears the fault, a fresh degradation speaks again
    stub.reset_log(serve=True, upstream="4 Argon")
    stub.pool = [{"id": 556, "health": "ok", "fail_count": 0}]
    now = int(time.time())
    ws2 = new_workspace(root, "h")
    seed_degraded(ws2, accum=7 * 3600, canary_age=3700,
                  faults={"paid-tier": {"since": now - 8 * 3600,
                                         "spoken_at": now - 3600,
                                         "escalated_at": now - 8 * 3600}},
                  healthy_since=now - 3 * 3600)
    h1 = run_guard(ws2, stub)
    st = read_state(ws2)
    why = []
    faults = list((st.get("faults") or {}))
    if st.get("entitlement") != "ok":
        why.append("the canary served '4 Argon' but entitlement is %r (tick said %r)"
                   % (st.get("entitlement"), quiet(h1["lines"])[:2]))
    if "paid-tier" in faults:
        why.append("recovery (a paid canary after 2 h of health) left the paid-tier fault open: "
                   "faults=%r" % (faults,))
    else:
        stub.upstream = "3.5 Flash-Lite"
        st["last_canary"] = int(time.time()) - 3700
        write_state(ws2, st)
        h2 = run_guard(ws2, stub)          # the fresh downgrade: an hourly canary sees it
        st = read_state(ws2)
        st["degraded_accum_s"] = 7 * 3600
        st["last_canary"] = int(time.time())
        write_state(ws2, st)
        h3 = run_guard(ws2, stub)
        if markers(h3["lines"]) != ["paid-tier"]:
            why.append("a fresh degradation escalated %r, want exactly ['paid-tier'] "
                       "(entitlement %r after the downgraded canary said %r)"
                       % (markers(h3["lines"]), st.get("entitlement"),
                          quiet(h2["lines"])[:2]))
    record("AC-12", not why, "; ".join(why)
           or "recovery cleared the fault; a fresh degradation escalated again")


def parse_selection(args):
    """`--ac AC-7` (repeatable) selects criteria; no argument runs every criterion."""
    want = []
    it = iter(args)
    for a in it:
        if a != "--ac":
            raise ValueError("unknown argument %r (this check only takes --ac AC-n)" % (a,))
        try:
            val = next(it).strip().upper()
        except StopIteration:
            raise ValueError("--ac needs a criterion, e.g. --ac AC-7")
        if not re.match(r"^AC-\d+$", val):
            raise ValueError("--ac wants AC-n, got %r" % (val,))
        want.append(val)
    return want


def main():
    results = {}

    def record(ac, ok, reason):
        results[ac] = (bool(ok), reason)

    known = ["AC-%d" % n for n in range(1, 13)]
    try:
        want = parse_selection(sys.argv[1:])
    except ValueError as e:
        sys.stderr.write("setup error: %s\n" % e)
        return 2
    unknown = [a for a in want if a not in known]
    if unknown:
        sys.stderr.write("setup error: %s is not a criterion of this check (%s)\n"
                         % (", ".join(unknown), " ".join(known)))
        return 2
    names = want or known

    if not os.path.isfile(GUARD):
        sys.stderr.write("setup error: %s is missing\n" % GUARD)
        return 2

    root = tempfile.mkdtemp(prefix="gemini-guard-escalation-")
    stub = Stub()
    stub.start()
    try:
        # ---------------------------------------------------------------- A: signed out
        ws = new_workspace(root, "a")
        # the Firefox DB was already adopted as the baseline in a previous life, so this tick
        # sees a CHANGED jar and actually imports it (a first-ever run only adopts the baseline)
        write_state(ws, {"import_db": {"mtime": 1.0, "size": 1}})
        stub.check_reply = SIGNED_OUT
        a1 = run_guard(ws, stub, firefox="0")
        st = read_state(ws)

        why = []
        said = " ".join(spoken(a1["lines"]))
        if not said.strip():
            why.append("first tick said nothing: %r" % (a1["lines"],))
        if "sign in to gemini.google.com" not in said:
            why.append("the message does not name the browser-login path: %r" % (said[:200],))
        if "SIGNED OUT" not in said:
            why.append("the message does not say the jar is signed out: %r" % (said[:200],))
        if "no valid cookie" in said:
            why.append("it still blames the pool: %r" % (said[:200],))
        if markers(a1["lines"]) != ["dead-jar"]:
            why.append("markers are %r, want exactly ['dead-jar']" % (markers(a1["lines"]),))
        if st.get("dead_jar_hash") in (None, ""):
            why.append("no dead_jar_hash recorded, so the next tick will re-harvest")
        record("AC-1", not why, "; ".join(why) or "signed-out jar named the browser login once")

        # ---------------------------------------------------------------- B: quiet, no /check
        a2 = run_guard(ws, stub, firefox="0")
        why = []
        if spoken(a2["lines"]):
            why.append("repeat tick said %r, want silence" % (spoken(a2["lines"])[:2],))
        if a2["checks"] != 0:
            why.append("repeat tick spent %d POST /check on a jar already proved dead"
                       % (a2["checks"],))
        if a2["adds"] != 0:
            why.append("repeat tick re-added %d candidate(s) for the same dead jar"
                       % (a2["adds"],))
        record("AC-2", not why, "; ".join(why) or "repeat tick: silent, 0 /check, 0 add")

        # ---------------------------------------------------------------- C: daily re-nag
        st = read_state(ws)
        rec = st["faults"]["dead-jar"]
        rec["since"] = int(time.time()) - 25 * 3600
        rec["spoken_at"] = int(time.time()) - 25 * 3600
        write_state(ws, st)
        a3 = run_guard(ws, stub, firefox="0")
        said = " ".join(spoken(a3["lines"]))
        why = []
        if len(spoken(a3["lines"])) != 1:
            why.append("re-nag tick said %d lines, want 1: %r"
                       % (len(spoken(a3["lines"])), spoken(a3["lines"])[:2]))
        if "1 d 1 h" not in said and "1 d 0 h" not in said:
            why.append("the re-nag does not carry the age: %r" % (said[:200],))
        if markers(a3["lines"]):
            why.append("the daily re-nag re-escalated: %r" % (markers(a3["lines"]),))
        record("AC-3", not why, "; ".join(why) or "one re-nag with the age, no new marker")

        # ---------------------------------------------------------- C2: weekly re-escalate
        st = read_state(ws)
        rec = st["faults"]["dead-jar"]
        rec["since"] = int(time.time()) - 8 * 86400
        rec["spoken_at"] = int(time.time()) - 25 * 3600
        rec["escalated_at"] = int(time.time()) - 8 * 86400
        write_state(ws, st)
        a4 = run_guard(ws, stub, firefox="0")
        why = []
        if len(spoken(a4["lines"])) != 1:
            why.append("a week-old fault said %r" % (spoken(a4["lines"])[:2],))
        if markers(a4["lines"]) != ["dead-jar"]:
            why.append("a week-old fault did not re-escalate: %r" % (markers(a4["lines"]),))
        record("AC-4", not why, "; ".join(why) or "week-old fault: re-nag + one marker")

        # ------------------------------------------------- D: live jar + Firefox running
        ws2 = new_workspace(root, "d")
        write_state(ws2, {"import_db": {"mtime": 1.0, "size": 1}})
        stub.pool = []
        stub.check_reply = {"ok": True, "proxy_name": "直连", "took_ms": 200}
        d1 = run_guard(ws2, stub, firefox="1")
        said = " ".join(spoken(d1["lines"]))
        why = []
        if "imported and validated" not in said:
            why.append("the live jar did not import: %r" % (d1["lines"],))
        if "Firefox running with a live Gemini tab on m1max" not in said:
            why.append("no Firefox session-killer warning: %r" % (said[:300],))
        if "quit it after the import" not in said:
            why.append("the warning does not name the action: %r" % (said[:300],))
        if markers(d1["lines"]) != ["firefox-live-jar"]:
            why.append("markers are %r, want ['firefox-live-jar']" % (markers(d1["lines"]),))
        record("AC-5", not why, "; ".join(why) or "live jar + browser open warned, and named it")

        # ------------------------------------------- D2: healthy jar, browser closed = quiet
        stub.pool = [{"id": 555, "health": "ok", "fail_count": 0}]
        d2 = run_guard(ws2, stub, firefox="0")
        st = read_state(ws2)
        why = []
        noise = ("no verdict", "UNKNOWN", "blind check")   # the stub's request log is empty
        ours = [l for l in spoken(d2["lines"]) if "gemini-web2api" in l and not any(n in l for n in noise)]
        if ours:
            why.append("a healthy pool with no browser still spoke: %r" % (ours[:2],))
        if markers(d2["lines"]):
            why.append("a healthy pool escalated: %r" % (markers(d2["lines"]),))
        if st.get("faults"):
            why.append("fault records kept after recovery: %r" % (list(st["faults"]),))
        record("AC-6", not why, "; ".join(why) or "healthy pool: silent, faults cleared")

        # ------------------------------------------ GUL-2604: the degraded paid tier
        paid_tier_scenarios(root, stub, record)
    finally:
        stub.stop()

    failed = 0
    for ac in names:
        ok, reason = results.get(ac, (False, "not evaluated"))
        if ok:
            print("%s: PASS %s" % (ac, reason))
        else:
            failed += 1
            print("%s: FAIL %s" % (ac, reason))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
