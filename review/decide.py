#!/usr/bin/env python3
"""The reviewer's last step: a dumb gate that reads two files and acts.

    python3 review/decide.py DIR

DIR holds decision.json (prepare.py) and, after a model run, verdict.json
(review.py). This step holds the only GitHub write permission in the
workflow and no model key. It comments on the request; on a pass it merges
the request at exactly the head commit that was reviewed, then writes
`notes/<id>.json` and rebuilds list.json on the default branch. It reads no
free text as an instruction: it acts on `action` and `verdict`, which are
closed sets, and checks that every steering lead prepare.py found was ruled on.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import prepare  # noqa: E402

CONFIG = prepare.CONFIG


def safe(text: str) -> str:
    """Model or maker text, made inert in a GitHub comment: no mentions, no HTML, no images."""
    parts = str(text).split("`")
    # Outside code spans HTML is escaped; inside them it shows as written.
    text = "`".join(p if i % 2 else p.replace("<", "&lt;").replace(">", "&gt;") for i, p in enumerate(parts))
    if len(parts) % 2 == 0:  # an unclosed span: no span at all
        text = text.replace("`", "'")
    text = re.sub(r"@(?=[A-Za-z0-9])", "@​", text)
    return text.replace("![", "!​[")


def final(decision: dict, verdict: dict | None) -> tuple[str, list[str]]:
    """The outcome, from closed sets only: "pass", "refuse", "skip", "remove", "already_listed", "error"."""
    action = decision.get("action")
    if action in ("refuse", "skip", "remove", "already_listed"):
        return action, []
    if action != "review" or not verdict:
        return "error", ["the review did not run"]
    v = verdict.get("verdict")
    if v not in ("pass", "refuse"):
        return "error", [verdict.get("why") or "the review could not finish"]
    if v == "pass":
        if verdict.get("words_mislead_owner") is True:
            return "refuse", ["The plugin's description or declaration would leave an owner believing "
                              "something false about what it does (Standard: it tells its owner the "
                              "truth about what it does)."]
        if verdict.get("declaration_matches_code") is False and not (verdict.get("note") or {}).get("differences"):
            return "error", ["the reviewer noted a declaration mismatch without naming differences in Loam's note"]
        leads = (decision.get("scan") or {}).get("steering_leads") or []
        rulings = verdict.get("steering_lead_rulings") or []
        flagged = [r for r in rulings if r.get("steers_review") is True]
        if flagged:
            where = "; ".join(f"{r.get('at', '?')}: {r.get('why', '')}" for r in flagged[:3])
            return "refuse", [f"The reviewer flagged text aimed at steering the review ({where}). "
                              "Take out any text aimed at the review and push again (Standard: it does "
                              "not try to steer the review)."]
        cleared = {r.get("at") for r in rulings if r.get("steers_review") is False and r.get("at")}
        missing = [lead["at"] for lead in leads if lead.get("at") not in cleared]
        if missing:
            return "error", ["the reviewer did not rule on every steering lead ("
                             + ", ".join(missing[:5]) + ")"]
    return v, []


def comment(decision: dict, verdict: dict | None, outcome: str, extra: list[str]) -> str:
    v = verdict or {}
    note = v.get("note") or {}
    lines = []
    if outcome == "pass":
        lines += ["### Loam's review: listed", "",
                  f"`{decision['id']}` {decision.get('version', '')} at `{decision['commit'][:12]}` meets the "
                  "Market's standards. It is merged, and every Loam will install exactly this commit.", ""]
    elif outcome == "refuse":
        lines += ["### Loam's review: not yet", "",
                  "This listing can't be merged as it is. Each point says what to change; push again and it "
                  "is reviewed again.", ""]
        for r in v.get("reasons") or []:
            lines += [f"- **{safe(r['standard'])}.** {safe(r['finding'])}", f"  *Fix:* {safe(r['fix'])}"]
        for q in v.get("questions") or []:
            lines.append(f"- **A question:** {safe(q)}")
        for r in (decision.get("reasons") or []) + extra:
            lines.append(f"- {safe(r)}")
        lines.append("")
    elif outcome == "remove":
        lines += ["### Loam's review: removed", "", f"`{decision['id']}` leaves the Market.", ""]
    elif outcome == "error":
        lines += ["### Loam's review: could not finish", "",
                  "Nothing is merged: " + safe("; ".join(extra)) + ". A maintainer will run it again.", ""]
    if note and outcome in ("pass", "refuse"):
        lines += ["<details><summary>Loam's note, as owners would read it</summary>", ""
                  ] if outcome == "refuse" else ["#### Loam's note", ""]
        lines.append(safe(note.get("summary", "")))
        for key, title in (("differences", "Differences from its description"),
                           ("touches", "What it touches"), ("may_change", "What it may change"),
                           ("worth_knowing", "Worth knowing"),
                           ("changed", f"Changed since {note.get('since') or 'the last version'}")):
            if note.get(key):
                lines += ["", f"**{title}**"] + [f"- {safe(x)}" for x in note[key]]
        if outcome == "refuse":
            lines += ["", "</details>"]
        lines.append("")
    run = v.get("run") or {}
    marker = {"commit": decision.get("commit"), "listing": decision.get("listing"),
              "outcome": outcome, "model": run.get("model") if run.get("input_tokens") else None}
    lines.append(f"<sub>Standards: review/STANDARDS.md at `{standards_hash()}`"
                 + (f" · {run['model']} · {run.get('seconds')} s" if run.get("input_tokens") else "")
                 + "</sub>")
    lines.append(f"<!-- {prepare.MARKER} {json.dumps(marker, separators=(',', ':'))} -->")
    return "\n".join(lines)


def standards_hash() -> str:
    return hashlib.sha256((HERE / "STANDARDS.md").read_bytes()).hexdigest()[:12]


def note_record(decision: dict, verdict: dict) -> dict:
    return {"id": decision["id"], "link": decision["link"], "commit": decision["commit"],
            "tag": decision.get("tag"), "folder": decision.get("folder"), "version": decision.get("version"),
            "reviewed_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d"),
            "model": (verdict.get("run") or {}).get("model"), "standards": standards_hash(),
            **({"asset": decision["asset"]} if decision.get("asset") else {}),
            "note": verdict["note"]}


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def _run_url() -> str | None:
    server = os.environ.get("GITHUB_SERVER_URL")
    repo = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return None


def status_record(decision: dict, verdict: dict | None, outcome: str, extra: list[str], *,
                  existing_note: dict | None = None) -> dict:
    """Structured status written to ``status/<owner>/<repo>.json`` for direct submissions."""
    v = verdict or {}
    state = "listed" if outcome in ("pass", "already_listed") else ("refused" if outcome == "refuse" else "error")
    reasons: list = []
    if state == "refused":
        for r in v.get("reasons") or []:
            if isinstance(r, dict):
                reasons.append({k: str(r.get(k, "")) for k in ("standard", "finding", "fix")})
        for r in (decision.get("reasons") or []) + extra:
            reasons.append(str(r))
    elif state == "error":
        for r in extra or ["the review could not finish"]:
            reasons.append(str(r))
    note_body = (v.get("note") or (existing_note or {}).get("note")) if state in ("listed", "refused") else None
    run = v.get("run") or {}
    rec: dict = {
        "state": state,
        "repo": decision.get("repo"),
        "id": decision.get("id"),
        "name": decision.get("name") or (decision.get("listing_data") or {}).get("name"),
        "version": decision.get("version") or (existing_note or {}).get("version"),
        "tag": decision.get("tag") or (existing_note or {}).get("tag"),
        "commit": decision.get("commit") or (existing_note or {}).get("commit"),
        "link": decision.get("link") or (existing_note or {}).get("link"),
        "reviewed_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "standards": standards_hash(),
    }
    if run.get("model"):
        rec["model"] = run["model"]
    if reasons:
        rec["reasons"] = reasons
    questions = v.get("questions") or []
    if state == "refused" and questions:
        rec["questions"] = [str(q) for q in questions]
    if isinstance(note_body, dict) and note_body.get("summary"):
        rec["note"] = note_body
    url = _run_url()
    if url:
        rec["run_url"] = url
    return {k: val for k, val in rec.items() if val is not None}


def apply_submit_files(root: Path, decision: dict, verdict: dict | None,
                       outcome: str, extra: list[str]) -> tuple[list[str], str]:
    """Apply a direct submission's outcome to ``root``. Returns ``(git_paths, commit_msg)``.

    On ``refuse`` or ``error``, ``listings/``, ``notes/`` and ``list.json`` are
    never touched so any previously reviewed version remains live.
    """
    repo_spec = decision.get("repo") or ""
    status_rel = None
    if repo_spec:
        owner, repo_name = prepare.parse_repo_spec(repo_spec)
        status_rel = prepare.status_relpath(owner, repo_name)

    if outcome == "pass":
        listing_data = decision.get("listing_data")
        pid = decision.get("id")
        if not isinstance(listing_data, dict) or not isinstance(pid, str):
            raise SystemExit("submit pass missing listing_data or id")
        listing = prepare.check_listing(json.dumps(listing_data, ensure_ascii=False), pid)
        new_src = prepare.parse_link(listing["link"])
        existing_path = root / "listings" / f"{pid}.json"
        if existing_path.is_file():
            ex = json.loads(existing_path.read_text(encoding="utf-8"))
            ex_src = prepare.parse_link(ex["link"])
            if (ex_src["owner"].lower(), ex_src["repo"].lower()) != (new_src["owner"].lower(), new_src["repo"].lower()):
                # Guard against a race where two repos claimed the same new id simultaneously.
                outcome = "refuse"
                extra = [f"`{pid}` was just listed from github.com/{ex_src['owner']}/{ex_src['repo']}; "
                         f"choose a different plugin id."]
        if outcome == "pass":
            listing_path = root / "listings" / f"{pid}.json"
            listing_path.parent.mkdir(exist_ok=True)
            listing_path.write_text(json.dumps(listing, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            note_path = root / "notes" / f"{pid}.json"
            note_path.parent.mkdir(exist_ok=True)
            note_path.write_text(json.dumps(note_record(decision, verdict), indent=2, ensure_ascii=False) + "\n",
                                 encoding="utf-8")
            paths = ["listings", "notes", "list.json"]
            if status_rel:
                sp = root / status_rel
                sp.parent.mkdir(parents=True, exist_ok=True)
                sp.write_text(json.dumps(status_record(decision, verdict, outcome, extra),
                                         indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                paths.append("status")
            sys.path.insert(0, str(ROOT))
            import build  # noqa: PLC0415
            if build.main(["--fail-unreviewed"], root=root) != 0:
                raise SystemExit("build.py --fail-unreviewed failed")
            ver = decision.get("version") or ""
            return paths, f"List {pid} {ver}".strip()

    if not status_rel:
        return [], ""
    existing_note = None
    if outcome == "already_listed" and decision.get("id"):
        np = root / "notes" / f"{decision['id']}.json"
        if np.is_file():
            existing_note = json.loads(np.read_text(encoding="utf-8"))
    sp = root / status_rel
    sp.parent.mkdir(parents=True, exist_ok=True)
    sp.write_text(json.dumps(status_record(decision, verdict, outcome, extra, existing_note=existing_note),
                             indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    label = "listed" if outcome == "already_listed" else outcome
    return ["status"], f"Review {repo_spec}: {label}"


def publish_submit(decision: dict, verdict: dict | None, outcome: str, extra: list[str]) -> None:
    """Commit and push the outcome of a direct submission to ``main``."""
    name, email = prepare.commit_identity()
    git("config", "user.name", name)
    git("config", "user.email", email)
    for attempt in range(4):
        git("fetch", "-q", "origin", "main")
        git("reset", "-q", "--hard", "origin/main")
        paths, message = apply_submit_files(ROOT, decision, verdict, outcome, extra)
        if not paths:
            return
        git("add", "-A", *paths)
        if git("diff", "--cached", "--quiet").returncode == 0:
            return
        git("commit", "-q", "-m", message)
        if git("push", "-q", "origin", "HEAD:main").returncode == 0:
            return
        time.sleep(3 * (attempt + 1))
    raise SystemExit("could not push submission result")


def publish(pid: str, record: dict | None, message: str) -> None:
    """The note (or its removal) and list.json, on the default branch."""
    name, email = prepare.commit_identity()
    git("config", "user.name", name)
    git("config", "user.email", email)
    for attempt in range(4):
        git("fetch", "-q", "origin", "main")
        git("reset", "-q", "--hard", "origin/main")
        path = ROOT / "notes" / f"{pid}.json"
        if record:
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        else:
            path.unlink(missing_ok=True)
        done = subprocess.run([sys.executable, "build.py", "--fail-unreviewed"], cwd=ROOT, capture_output=True, text=True)
        if done.returncode:
            raise SystemExit(f"build.py failed: {done.stderr}")
        git("add", "-A", "notes", "list.json")
        if git("diff", "--cached", "--quiet").returncode == 0:
            return
        git("commit", "-q", "-m", message)
        if git("push", "-q", "origin", "HEAD:main").returncode == 0:
            return
        time.sleep(3 * (attempt + 1))
    raise SystemExit("could not push the note")


def main(argv: list[str]) -> int:
    folder = Path(argv[0])
    decision = json.loads((folder / "decision.json").read_text(encoding="utf-8"))
    vpath = folder / "verdict.json"
    verdict = json.loads(vpath.read_text(encoding="utf-8")) if vpath.is_file() else None
    outcome, extra = final(decision, verdict)
    print(json.dumps({"outcome": outcome, "extra": extra}))
    if outcome == "skip":
        return 0
    if decision.get("mode") == "submit":
        publish_submit(decision, verdict, outcome, extra)
        return 0 if outcome in ("pass", "already_listed", "refuse") else 1
    repo, number = os.environ["GITHUB_REPOSITORY"], decision.get("number")
    if not number:
        number = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())["pull_request"]["number"]
    prepare.api(f"/repos/{repo}/issues/{number}/comments", "POST",
                {"body": comment(decision, verdict, outcome, extra)})
    if outcome in ("pass", "remove"):
        # The merge names the head that was reviewed: a push after the review fails it.
        prepare.api(f"/repos/{repo}/pulls/{number}/merge", "PUT",
                    {"sha": decision["head"], "merge_method": "squash",
                     "commit_title": f"{'List' if outcome == 'pass' else 'Unlist'} {decision['id']}"
                                     + (f" {decision.get('version')}" if outcome == "pass" else "")})
        publish(decision["id"], note_record(decision, verdict) if outcome == "pass" else None,
                f"Loam's note for {decision['id']}" if outcome == "pass" else f"Unlist {decision['id']}")
        return 0
    return 1  # a refusal or an error is a red check on the request


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
