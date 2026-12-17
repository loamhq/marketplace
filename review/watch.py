#!/usr/bin/env python3
"""Scan every listed plugin's GitHub repository for a newer release tag.

    python3 review/watch.py [--max 5]

Reads ``listings/*.json``, ``notes/*.json`` and ``status/<owner>/<repo>.json``,
queries each repository's release tags via ``git ls-remote``, and emits a JSON
array of ``{"repo": "owner/name", "tag": "vX.Y.Z"}`` targets that have a newer
unreviewed release tag. Writes ``has_updates`` and ``updates`` to
``GITHUB_OUTPUT`` when running in GitHub Actions.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import prepare  # noqa: E402

ERROR_COOLDOWN_SECONDS = 3600
DEFAULT_MAX = 5


def _parse_iso(value: str | None) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def pending_updates(root: Path = ROOT, *, refs_of=None, max_items: int = DEFAULT_MAX,
                    now: float | None = None) -> list[dict]:
    """Return up to ``max_items`` listed repos with a newer unreviewed release tag."""
    refs_of = refs_of or prepare._refs
    now_ts = now if now is not None else dt.datetime.now(dt.timezone.utc).timestamp()
    updates: list[dict] = []
    seen_repos: set[str] = set()

    for path in sorted((root / "listings").glob("*.json")):
        if len(updates) >= max_items:
            break
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
            src = prepare.parse_link(entry["link"])
        except (OSError, ValueError, KeyError, prepare.Refuse):
            continue
        owner, repo = src["owner"], src["repo"]
        full = f"{owner}/{repo}"
        if full.lower() in seen_repos:
            continue
        seen_repos.add(full.lower())

        pid = entry.get("id")
        note_path = root / "notes" / f"{pid}.json"
        note = None
        if note_path.is_file():
            try:
                note = json.loads(note_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                note = None

        current_commit = (note or {}).get("commit")
        current_ver = (prepare.parse_semver_tag(entry.get("version") or "")
                       or prepare.parse_semver_tag(src["ref"]) or (0, 0, 0))

        try:
            refs = refs_of(full)
            latest_tag, latest_commit, latest_ver = prepare.latest_semver_tag(refs.get("tags") or {})
        except (prepare.Refuse, OSError, RuntimeError) as exc:
            print(f"skip {full}: {exc}", file=sys.stderr)
            continue

        if latest_commit == current_commit:
            continue
        if latest_ver < current_ver:
            continue

        status_path = root / prepare.status_relpath(owner, repo)
        if status_path.is_file():
            try:
                st = json.loads(status_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                st = None
            if isinstance(st, dict) and st.get("commit") == latest_commit:
                state = st.get("state")
                if state in ("listed", "refused"):
                    continue
                if state == "error":
                    at = _parse_iso(st.get("reviewed_at"))
                    if at is not None and (now_ts - at) < ERROR_COOLDOWN_SECONDS:
                        continue

        updates.append({"repo": full, "tag": latest_tag})
    return updates


def main(argv: list[str]) -> int:
    max_items = DEFAULT_MAX
    if "--max" in argv:
        max_items = max(1, min(20, int(argv[argv.index("--max") + 1])))
    updates = pending_updates(ROOT, max_items=max_items)
    payload = json.dumps(updates, separators=(",", ":"))
    print(payload)
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as fh:
            fh.write(f"has_updates={'true' if updates else 'false'}\n")
            fh.write(f"updates={payload}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
