#!/usr/bin/env bash
# GUL-2495: the old Majster board sweep is deleted, not left behind half-dead.
#
#   AC-1  agents/majster-sweep no longer exists and scripts/check.sh lists no
#         check under it
#
# Read-only: the tree is inspected and `scripts/check.sh --list` is run from the
# repo root with its output captured in a temp dir; the temp dir is removed on
# exit. Paths come from the repo root, never from $HOME or a hard-coded
# /Users or /home path, so this gives the same answer on the Air and on
# ubuntu-latest (a fresh checkout at another path). bash 3.2-safe.
#
# Why the listing matters: scripts/check.sh auto-discovers `*/tests/*-check.sh`,
# so deleting the directory removes its checks - unless a hard-coded entry, a
# SKIP line or a stray `-check.sh` is left behind, which the listing still
# shows. Both halves of AC-1 are one answer: the directory and its checks are
# gone together.
#
# Usage: bash agents/factory/tests/majster-sweep-gone-check.sh [--ac AC-1]
#        (no argument runs every case, as scripts/check.sh does)
set -u
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_COMMON_DIR GIT_OBJECT_DIRECTORY \
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_NAMESPACE GIT_PREFIX GIT_CONFIG GIT_CONFIG_GLOBAL
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/majster-sweep-gone-XXXXXX")" \
  || { echo "ENV: mktemp -d failed (TMPDIR=${TMPDIR:-unset})" >&2; exit 2; }
[ -d "$TMP" ] || { echo "ENV: mktemp -d gave no directory (TMPDIR=${TMPDIR:-unset})" >&2; exit 2; }
trap 'rm -rf "$TMP"' EXIT

ONLY=""
case "${1:-}" in
  "") ;;
  --ac) ONLY="${2:-}"; [ -n "$ONLY" ] || { echo "usage: $0 [--ac AC-n]" >&2; exit 2; } ;;
  *) echo "usage: $0 [--ac AC-n]" >&2; exit 2 ;;
esac
want() { [ -z "$ONLY" ] || [ "$ONLY" = "$1" ]; }

FAIL_N=0

# ---------- AC-1 ----------
if want AC-1; then
  why=""
  # 1. the directory is gone from the checkout. A fresh CI checkout is the
  #    committed tree, so "gone here" also proves the deletion was committed
  #    rather than hidden by .gitignore or an untracked-only removal.
  if [ -e "$ROOT/agents/majster-sweep" ]; then
    leftover=$(cd "$ROOT" && find agents/majster-sweep -type f | wc -l | tr -d ' ')
    why="$why agents/majster-sweep still exists ($leftover file(s) left)"
  fi
  # 2. scripts/check.sh lists no check under it.
  if [ ! -f "$ROOT/scripts/check.sh" ]; then
    why="$why scripts/check.sh is missing"
  else
    ( cd "$ROOT" && bash scripts/check.sh --list ) > "$TMP/list.txt" 2> "$TMP/list.err"
    rc=$?
    if [ "$rc" != 0 ]; then
      why="$why scripts/check.sh --list exited $rc (its listing could not be trusted)"
    else
      # $1 is RUN/SKIP, $2 is the check path - the shape the --list branch prints.
      awk '$2 ~ /^agents\/majster-sweep\// { print $2 }' "$TMP/list.txt" > "$TMP/hits.txt"
      hits=$(wc -l < "$TMP/hits.txt" | tr -d ' ')
      if [ "$hits" != 0 ]; then
        names=$(head -3 "$TMP/hits.txt" | tr '\n' ' ')
        why="$why scripts/check.sh --list still lists $hits check(s) under agents/majster-sweep: $names"
      fi
    fi
  fi
  if [ -z "$why" ]; then
    printf 'AC-1: PASS\n'
  else
    FAIL_N=$((FAIL_N + 1)); printf 'AC-1: FAIL%s\n' "$why"
  fi
fi

if [ "$FAIL_N" != 0 ]; then
  exit 1
fi
exit 0
