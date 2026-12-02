#!/usr/bin/env python3
"""gemini-guard-escalation-check.py — GUL-2577: escalate once, then re-nag daily.

Runs `host/m1max/gemini-web2api/guard.py` as a subprocess against a stub proxy, a stub
docker CLI and a fake Firefox profile, so no Max, container, network or real cookie is
needed. The stub counts the pool calls it receives, which is how "stop harvesting a jar
already known dead" is proven: a second tick over the same signed-out jar must not cost
a single POST /check.

Scenarios
  A  signed-out jar (/check answers "被重定向到登录页")  -> names the browser login, one
                                                          ESCALATE marker, then silence
  B  same jar 25 h later                                -> one re-nag carrying the age
  C  same jar 8 days later                              -> re-nag + marker again
  D  live jar + Firefox running                          -> "quit it after the import"

One `AC-n: PASS|FAIL <reason>` line per criterion; exit 1 if any FAILs.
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
        self._next = 100
        self._srv = None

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
                    return self._send(200, {"items": []})
                return self._send(404, {"error": "no GET route %s" % path})

            def do_POST(self):
                path = self.path.partition("?")[0]
                n = int(self.headers.get("Content-Length") or 0)
                if n:
                    self.rfile.read(n)
                if path == "/v1/chat/completions":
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
    before = {"checks": stub.checks, "adds": stub.adds}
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
            "stderr": (proc.stderr or "").strip()}


MARKER = re.compile(r"^ESCALATE (\S+) \| ")


def markers(lines):
    return [MARKER.match(l).group(1) for l in lines if MARKER.match(l)]


def spoken(lines):
    return [l for l in lines if not MARKER.match(l)]


def main():
    results = {}

    def record(ac, ok, reason):
        results[ac] = (bool(ok), reason)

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
    finally:
        stub.stop()

    failed = 0
    for n in range(1, 7):
        ac = "AC-%d" % n
        ok, reason = results.get(ac, (False, "not evaluated"))
        if ok:
            print("%s: PASS %s" % (ac, reason))
        else:
            failed += 1
            print("%s: FAIL %s" % (ac, reason))
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
