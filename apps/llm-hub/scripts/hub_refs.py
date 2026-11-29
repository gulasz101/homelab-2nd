#!/usr/bin/env python3
"""Where a hub route is still referenced, as `path:line` evidence (GUL-2358).

The weekly sync refuses to remove a route that a consumer still names. Until
this module it could not say which consumer: the run printed
`Blocked removals (referenced): <route>` and the commit body carried the
placeholder `{"referenced by consumer config"}`. So the operator was told a
route was in use, with no file to open - the same dead end as `- none` in a
block that claims to list evidence.

`scan_hub_refs(root)` walks the `*-helm-release.yaml` files under `apps/` and
returns `{route: ["<repo-relative path>:<line>", ...]}`, deduplicated and
ordered by path then line. Two shapes are read:

  * `fallbacks:` / `content_policy_fallbacks:` entries - the key and every
    target, because LiteLLM needs both to exist. An entry may wrap onto a
    second line (`- {"a": ["b",` / `         "c"]}`), so the reader takes text
    line by line and reports each quoted token on ITS OWN line, never on the
    line the entry started. A token named only in a comment is not a reference.
  * environment keys ending in `_LLM_MODEL` - both the flat-map form
    (`HINDSIGHT_API_REFLECT_LLM_MODEL: x`) and the list form
    (`- name: ..._LLM_MODEL` / `value: x`). That is how the hindsight release
    pins its reflect and mental-model-refresh lanes, and a refresh pin on a
    dead route is a hard failure, not a fallback.

Stdlib only, no YAML parser, no cluster, no network: it runs inside the sync,
on CI, and inside the factory's check.
"""

from __future__ import annotations

import os
import re
import sys

HELM_RELEASE_GLOB = "helm-release.yaml"
FALLBACK_HEADER = re.compile(r"^(\s*)(fallbacks|content_policy_fallbacks)\s*:\s*(#.*)?$")
QUOTED = re.compile(r"\"([^\"\\]*)\"|'([^'\\]*)'")
ENV_FLAT = re.compile(r"^(\s*)([A-Za-z0-9_]+_LLM_MODEL)\s*:\s*(\S.*?)\s*$")
ENV_LIST_NAME = re.compile(r"^(\s*)-\s*name\s*:\s*[\"']?([A-Za-z0-9_]+_LLM_MODEL)[\"']?\s*$")
ENV_LIST_VALUE = re.compile(r"^(\s*)value\s*:\s*(\S.*?)\s*$")


def _strip_comment(line: str) -> str:
    """Cut a trailing `# ...` that is not inside a quoted string.

    A whole-line comment comes back empty, which is what the callers want:
    a route named only in a comment must never be reported as a consumer.
    """
    quote = None
    for idx, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in ("\"", "'"):
            quote = ch
        elif ch == "#" and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx]
    return line


def _unquote(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("\"", "'"):
        return value[1:-1]
    return value


def _helm_release_files(root: str) -> list[str]:
    found = []
    for dirpath, dirnames, filenames in os.walk(os.path.join(root, "apps")):
        dirnames[:] = sorted(d for d in dirnames if d not in (".git", "node_modules", "__pycache__"))
        for name in sorted(filenames):
            if name.endswith(HELM_RELEASE_GLOB):
                found.append(os.path.join(dirpath, name))
    return found


def _add(refs: dict, route: str, location: str) -> None:
    route = route.strip()
    if not route:
        return
    bucket = refs.setdefault(route, [])
    if location not in bucket:
        bucket.append(location)


def _scan_fallbacks(lines: list[str], line_numbers: list[int], refs: dict, rel: str) -> None:
    """Every quoted token in a `fallbacks:` list is a route the hub must serve."""
    region_indent = None
    for raw, number in zip(lines, line_numbers):
        text = _strip_comment(raw)
        if not text.strip():
            continue
        indent = len(text) - len(text.lstrip())
        if region_indent is not None:
            # YAML puts the sequence either under the key (deeper indent) or at the
            # key's own indent (`fallbacks:` then `- {...}` on the next line at the
            # same column). Only a sibling KEY ends the region; a same-indent `-`
            # is still an entry.
            if indent < region_indent or (indent == region_indent and not text.lstrip().startswith("-")):
                region_indent = None
        header = FALLBACK_HEADER.match(text)
        if header:
            region_indent = len(header.group(1))
            continue
        if region_indent is None:
            continue
        for match in QUOTED.finditer(text):
            token = match.group(1) if match.group(1) is not None else match.group(2)
            _add(refs, token, "%s:%d" % (rel, number))


def _scan_env_pins(lines: list[str], line_numbers: list[int], refs: dict, rel: str) -> None:
    """`*_LLM_MODEL` pins, flat-map form and `- name:` + `value:` form."""
    pending = None  # (indent, key) while a list entry waits for its `value:`
    for raw, number in zip(lines, line_numbers):
        text = _strip_comment(raw)
        if not text.strip():
            continue
        indent = len(text) - len(text.lstrip())

        if pending is not None:
            if indent <= pending[0]:
                pending = None  # entry ended (or a sibling `- name:` starts next)
            else:
                value = ENV_LIST_VALUE.match(text)
                if value:
                    _add(refs, _unquote(value.group(2)), "%s:%d" % (rel, number))
                    pending = None
                    continue

        listed = ENV_LIST_NAME.match(text)
        if listed:
            pending = (len(listed.group(1)), listed.group(2))
            continue

        flat = ENV_FLAT.match(text)
        if flat:
            _add(refs, _unquote(flat.group(3)), "%s:%d" % (rel, number))


def scan_hub_refs(root: str) -> dict:
    """`{route: ["<repo-relative path>:<line>", ...]}` for every in-repo consumer.

    `root` is the repository root; locations are relative to it so the caller
    can paste them into a commit body and have them click in the repo.
    """
    refs: dict = {}
    root = os.path.abspath(root)
    for path in _helm_release_files(root):
        rel = os.path.relpath(path, root).replace(os.sep, "/")
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw_lines = handle.read().splitlines()
        except OSError as exc:
            print("hub_refs: cannot read %s: %s" % (rel, exc), file=sys.stderr)
            continue
        line_numbers = list(range(1, len(raw_lines) + 1))
        _scan_fallbacks(raw_lines, line_numbers, refs, rel)
        _scan_env_pins(raw_lines, line_numbers, refs, rel)
    return {route: _sorted_locations(hits) for route, hits in sorted(refs.items())}


def _sorted_locations(hits: list[str]) -> list[str]:
    def key(location: str):
        path, _, line = location.rpartition(":")
        try:
            return (path, int(line), location)
        except ValueError:
            return (path, 0, location)

    return sorted(hits, key=key)


def render_blocked_removals(blocked: dict) -> list[str]:
    """The one block the sync prints and commits: `<route> <- <where>, ...`.

    `- none` only when nothing is blocked. A blocked route with no location
    says so, rather than pretending to have evidence it does not have.
    """
    if not blocked:
        return ["- none"]
    out = []
    for route in sorted(blocked):
        evidence = []
        for hit in blocked[route] or []:
            if hit not in evidence:
                evidence.append(hit)
        out.append("%s <- %s" % (route, ", ".join(evidence) or "referenced (no location reported)"))
    return out


def main(argv: list[str]) -> int:
    root = argv[1] if len(argv) > 1 else os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    refs = scan_hub_refs(root)
    print("hub_refs: %d route(s) referenced from helm releases under %s" % (len(refs), root))
    for line in render_blocked_removals({k: v for k, v in refs.items()}):
        print("  " + line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
