#!/usr/bin/env python3
"""gemini-guard-harvest-check.py — GUL-2577: the harvested jar must be the whole login.

The old `harvest_firefox()` sent only the nine `WANT` `.google.com` names and dropped every
host-scoped cookie. Measured on the owner's fresh login (2026-12-02): 9 cookies -> `/check`
answered "redirected to the login page"; the same DB with the host-scoped cookies kept ->
28 cookies -> valid. A guard that presents an incomplete jar cannot tell "signed out" from
"harvested wrong", and the wrong answer deletes a working login.

No network, no Max, no real cookie: a fake `cookies.sqlite` is built in a temp dir and
`guard.cookie_db()` is pointed at it.

One `AC-n: PASS|FAIL <reason>` line per criterion; exit 1 if any FAILs.
"""
import importlib.util
import os
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
GUARD = os.path.join(os.path.dirname(HERE), "gemini-web2api", "guard.py")

GOOGLE_NINE = ["SID", "HSID", "SSID", "APISID", "SAPISID",
               "__Secure-1PSID", "__Secure-1PSIDTS", "__Secure-1PAPISID", "__Secure-1PSIDCC"]

failures = []


def ac(n, ok, reason):
    print("AC-%d: %s %s" % (n, "PASS" if ok else "FAIL", reason))
    if not ok:
        failures.append(n)


def load_guard():
    spec = importlib.util.spec_from_file_location("guard_under_test", GUARD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_db(rows):
    """rows: [(host, name, value)] -> path of a cookies.sqlite with that jar."""
    d = tempfile.mkdtemp(prefix="gul2577-jar-")
    p = os.path.join(d, "cookies.sqlite")
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE moz_cookies (id INTEGER PRIMARY KEY, host TEXT, name TEXT,"
                " path TEXT, value TEXT)")
    for i, (host, name, value) in enumerate(rows):
        con.execute("INSERT INTO moz_cookies (id, host, name, path, value)"
                    " VALUES (?,?,?,?,?)", (i + 1, host, name, "/", value))
    con.commit()
    con.close()
    return p


def parse(jar):
    return dict(kv.split("=", 1) for kv in jar.split("; "))


def live_login_jar():
    """A browser jar as Firefox really holds it: the same names on several hosts."""
    rows = [(".google.com", n, "broad-" + n) for n in GOOGLE_NINE]
    rows += [
        (".google.com", "LSID", "broad-LSID"),
        ("accounts.google.com", "__Host-GAPS", "gaps-accounts"),
        ("accounts.google.com", "OSID", "osid-accounts"),
        (".google.com", "OSID", "osid-broad"),
        ("gemini.google.com", "OSID", "osid-gemini"),
        ("gemini.google.com", "COMPASS", "compass-gemini"),
        ("gemini.google.com", "__Secure-OSID", "secure-osid-gemini"),
    ]
    return make_db(rows)


def thin_jar():
    """Not a login at all: only five WANT names."""
    return make_db([(".google.com", n, "v-" + n) for n in GOOGLE_NINE[:5]])


def main():
    guard = load_guard()
    guard.SCRATCH = tempfile.mkdtemp(prefix="gul2577-scratch-")

    # 1. every host-scoped cookie survives
    guard.cookie_db = lambda: live_login_jar()
    jar = guard.harvest_firefox() or ""
    ck = parse(jar) if jar else {}
    have = set(ck)
    missing = {"LSID", "__Host-GAPS", "OSID", "COMPASS", "__Secure-OSID"} - have
    ac(1, not missing and len(ck) > 9,
       "full jar: %d cookies, host-scoped kept%s"
       % (len(ck), "" if not missing else " — MISSING " + ",".join(sorted(missing))))

    # 2. WANT is a gate, not the payload: all nine still present
    ac(2, all(n in ck for n in GOOGLE_NINE), "all nine WANT names still in the jar")

    # 3. same name on several hosts -> the most specific host wins
    ac(3, ck.get("OSID") == "osid-gemini" and ck.get("__Host-GAPS") == "gaps-accounts",
       "host priority: OSID=%r (gemini beats .google.com and accounts)" % ck.get("OSID"))

    # 4. no login at all -> None, and it never invents a jar
    guard.cookie_db = lambda: thin_jar()
    ac(4, guard.harvest_firefox() is None, "5 WANT names only: returns None, no jar offered")

    # 5. no cookie DB (Firefox never ran) -> None
    guard.cookie_db = lambda: None
    ac(5, guard.harvest_firefox() is None, "no cookies.sqlite: returns None")

    # 6. the gate counts names, not hosts: a login held entirely on gemini.google.com passes
    guard.cookie_db = lambda: make_db([("gemini.google.com", n, "v-" + n) for n in GOOGLE_NINE])
    jar6 = guard.harvest_firefox() or ""
    ac(6, len(parse(jar6)) == len(GOOGLE_NINE), "login on gemini.google.com only: jar accepted")

    print()
    if failures:
        print("FAILED: %s" % ", ".join("AC-%d" % n for n in failures))
        return 1
    print("all harvest criteria pass")
    return 0


if __name__ == "__main__":
    sys.exit(main())
