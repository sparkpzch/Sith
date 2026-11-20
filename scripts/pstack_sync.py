#!/usr/bin/env python3
"""Read-only upstream patch tracker and attribution pin helper for PStack.

Tracks Lauren Tan's upstream cursor/plugins/pstack repository against Project Sith's
pinned revision in docs/references/pstack.md without ever downloading, executing,
or auto-syncing upstream prompts, hooks, or scripts.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import difflib
import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REF_DOC = ROOT / "docs" / "references" / "pstack.md"
DEFAULT_README = ROOT / "README.md"

UPSTREAM_REPO = "cursor/plugins"
UPSTREAM_SUBPATH = "pstack"
UPSTREAM_BRANCH = "main"
API_BASE = f"https://api.github.com/repos/{UPSTREAM_REPO}"
RAW_BASE = f"https://raw.githubusercontent.com/{UPSTREAM_REPO}"
USER_AGENT = "sith-pstack-sync/1.0"

SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[+-][0-9A-Za-z._-]+)?$")

# Upstream file patterns that overlap with Sith's local PStack adaptation.
RELEVANT_PATH_PATTERNS = (
    re.compile(r"^pstack/README\.md$"),
    re.compile(r"^pstack/skills/setup-pstack/"),
    re.compile(r"^pstack/skills/poteto-mode/SKILL\.md$"),
    re.compile(r"^pstack/skills/poteto-mode/playbooks/(bug-fix|debugging|feature|refactoring|performance|verification)\b"),
    re.compile(r"^pstack/skills/interrogate/"),
    re.compile(r"^pstack/docs/guide/06-verify-and-ship\.md$"),
)

META_PATH_PATTERNS = (
    re.compile(r"^pstack/\.cursor-plugin/plugin\.json$"),
    re.compile(r"^pstack/package\.json$"),
    re.compile(r"^pstack/LICENSE"),
    re.compile(r"^pstack/CHANGELOG"),
)

# Commit titles that indicate out-of-scope upstream changes when file lists are unavailable
# or mixed with metadata.
OUT_OF_SCOPE_TITLE_RE = re.compile(
    r"\b(panel seat|gemini seat|model routing|opus-first|statechart|tlc|orchestrate|cursor-plugin|windows|claude-code|codex seat|auto-update)\b",
    re.IGNORECASE,
)
RELEVANT_TITLE_RE = re.compile(
    r"\b(poteto-mode|playbook|bug-fix|refactor|performance|interrogate|verify|verification|context-diet|shorter skill)\b",
    re.IGNORECASE,
)


def parse_pinned_state(ref_doc: Path = DEFAULT_REF_DOC) -> dict[str, Any]:
    """Extract the latest pinned SHA, upstream version, and reference URLs from docs/references/pstack.md."""
    text = ref_doc.read_text(encoding="utf-8")
    revisions: list[dict[str, str]] = []
    for line in text.splitlines():
        m = re.match(r"^- `([0-9a-f]{7,40})`\s*\((.+?)\)$", line.strip())
        if not m:
            continue
        sha, detail = m.group(1), m.group(2)
        ver_m = re.search(r"upstream `([^`]+)`", detail)
        revisions.append({
            "sha": sha,
            "version": ver_m.group(1) if ver_m else "",
            "detail": detail,
        })

    blob_refs = re.findall(
        r"https://github\.com/cursor/plugins/blob/([0-9a-f]{7,40})/([^)\s]+)",
        text,
    )
    pinned_shas = sorted({sha for sha, _ in blob_refs})
    latest = revisions[-1] if revisions else {"sha": pinned_shas[0] if pinned_shas else "", "version": "", "detail": ""}
    return {
        "ref_doc": str(ref_doc),
        "pinned_sha": latest["sha"],
        "pinned_version": latest["version"],
        "pinned_detail": latest["detail"],
        "blob_shas": pinned_shas,
        "blob_count": len(blob_refs),
        "revisions": revisions,
    }


def classify_commit(title: str, files: list[str] | None = None) -> tuple[str, str]:
    """Classify an upstream pstack commit against Project Sith's adapted scope.

    Returns (category, reason) where category is one of:
      - 'relevant': touches adapted playbooks/verification/interrogate surface; review manually
      - 'version_or_meta': plugin manifest / license / changelog only
      - 'out_of_scope': upstream model seats, Cursor-only automation, or unadapted skills
    """
    pstack_files = [f for f in (files or []) if f.startswith(f"{UPSTREAM_SUBPATH}/")]
    if pstack_files:
        matched_relevant = [
            f for f in pstack_files
            if any(p.search(f) for p in RELEVANT_PATH_PATTERNS)
        ]
        if matched_relevant:
            sample = ", ".join(matched_relevant[:3])
            return "relevant", f"touches adapted surface ({sample})"
        if all(any(p.search(f) for p in META_PATH_PATTERNS) for f in pstack_files):
            return "version_or_meta", "metadata/manifest change only"
        return "out_of_scope", "changes only unadapted skills, model seats, or Cursor-only files"

    if OUT_OF_SCOPE_TITLE_RE.search(title) and not RELEVANT_TITLE_RE.search(title):
        return "out_of_scope", "title matches out-of-scope area (model seat / unadapted skill / platform fix)"
    if RELEVANT_TITLE_RE.search(title):
        return "relevant", "title mentions adapted workflow or verification surface"
    return "out_of_scope", "no adapted surface matched (inspect full diff if expanding Sith scope)"


def _default_fetch_json(url: str, timeout: int = 15) -> Any:
    if not (url.startswith(f"{API_BASE}/") or url.startswith(f"{RAW_BASE}/")):
        raise ValueError(f"refused outbound request outside upstream allowlist: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code} fetching {url}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"network error fetching {url}: {exc.reason}") from exc


def fetch_upstream_snapshot(
    pinned_sha: str,
    *,
    limit: int = 20,
    fetcher: Callable[[str], Any] = _default_fetch_json,
) -> dict[str, Any]:
    """Fetch read-only upstream pstack commits, plugin version, and compare file list."""
    commits_url = f"{API_BASE}/commits?path={UPSTREAM_SUBPATH}&per_page={max(1, min(limit, 50))}"
    commits_raw = fetcher(commits_url)
    if not isinstance(commits_raw, list):
        raise RuntimeError("unexpected commits payload from GitHub API")

    plugin_url = f"{RAW_BASE}/{UPSTREAM_BRANCH}/{UPSTREAM_SUBPATH}/.cursor-plugin/plugin.json"
    plugin_raw = fetcher(plugin_url)
    upstream_version = str(plugin_raw.get("version", "")) if isinstance(plugin_raw, dict) else ""

    head_sha = commits_raw[0]["sha"] if commits_raw else ""
    compare_files: list[str] = []
    commit_files_map: dict[str, list[str]] = {}
    if pinned_sha and head_sha and not head_sha.startswith(pinned_sha):
        compare_url = f"{API_BASE}/compare/{pinned_sha}...{head_sha}"
        try:
            cmp_raw = fetcher(compare_url)
            if isinstance(cmp_raw, dict):
                compare_files = [
                    str(f.get("filename", ""))
                    for f in cmp_raw.get("files", [])
                    if isinstance(f, dict) and str(f.get("filename", "")).startswith(f"{UPSTREAM_SUBPATH}/")
                ]
        except Exception:
            compare_files = []

    # Collect commits newer than pinned_sha
    ahead_raw = []
    for c in commits_raw:
        sha = str(c.get("sha", ""))
        if pinned_sha and (sha == pinned_sha or sha.startswith(pinned_sha) or pinned_sha.startswith(sha)):
            break
        ahead_raw.append(c)

    # Fetch per-commit files for up to 10 ahead commits for accurate relevance classification
    for c in ahead_raw[:10]:
        sha = str(c.get("sha", ""))
        if not sha:
            continue
        try:
            detail = fetcher(f"{API_BASE}/commits/{sha}")
            if isinstance(detail, dict):
                commit_files_map[sha] = [
                    str(f.get("filename", ""))
                    for f in detail.get("files", [])
                    if isinstance(f, dict) and str(f.get("filename", "")).startswith(f"{UPSTREAM_SUBPATH}/")
                ]
        except Exception:
            pass

    return {
        "upstream_version": upstream_version,
        "head_sha": head_sha,
        "commits": commits_raw,
        "compare_files": compare_files,
        "commit_files": commit_files_map,
    }


def build_report(pinned: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    """Build a structured patch-tracking report comparing pinned Sith state to upstream."""
    pinned_sha = pinned.get("pinned_sha", "")
    head_sha = str(snapshot.get("head_sha", ""))
    upstream_version = str(snapshot.get("upstream_version", ""))
    commits_raw = snapshot.get("commits", []) or []
    commit_files_map = snapshot.get("commit_files", {}) or {}
    compare_files = [
        f for f in (snapshot.get("compare_files", []) or [])
        if isinstance(f, str) and f.startswith(f"{UPSTREAM_SUBPATH}/")
    ]

    ahead: list[dict[str, Any]] = []
    reached_pinned = False
    for entry in commits_raw:
        sha = str(entry.get("sha", ""))
        if pinned_sha and (sha == pinned_sha or sha.startswith(pinned_sha) or pinned_sha.startswith(sha)):
            reached_pinned = True
            break
        commit_obj = entry.get("commit", {}) if isinstance(entry.get("commit"), dict) else {}
        title = str(entry.get("title") or str(commit_obj.get("message", "")).splitlines()[0] if commit_obj.get("message") else entry.get("title", ""))
        committer = commit_obj.get("committer", {}) if isinstance(commit_obj.get("committer"), dict) else {}
        date = str(entry.get("date") or committer.get("date", ""))
        files = entry.get("files") if isinstance(entry.get("files"), list) else commit_files_map.get(sha, [])
        category, reason = classify_commit(title, files)
        ahead.append({
            "sha": sha,
            "short_sha": sha[:10],
            "date": date,
            "title": title,
            "category": category,
            "reason": reason,
            "files": files,
        })

    up_to_date = bool(
        pinned_sha and head_sha and (head_sha == pinned_sha or head_sha.startswith(pinned_sha) or pinned_sha.startswith(head_sha))
    )
    relevant_count = sum(1 for c in ahead if c["category"] == "relevant")
    out_of_scope_count = sum(1 for c in ahead if c["category"] == "out_of_scope")
    meta_count = sum(1 for c in ahead if c["category"] == "version_or_meta")

    if up_to_date:
        recommendation = "up_to_date"
    elif relevant_count > 0 or (ahead and not reached_pinned):
        recommendation = "review_changes"
    else:
        recommendation = "pin_only"

    return {
        "upstream_repo": f"{UPSTREAM_REPO}/{UPSTREAM_SUBPATH}",
        "pinned_sha": pinned_sha,
        "pinned_version": pinned.get("pinned_version", ""),
        "upstream_sha": head_sha[:10] if head_sha else "",
        "upstream_full_sha": head_sha,
        "upstream_version": upstream_version,
        "up_to_date": up_to_date,
        "reached_pinned_in_window": reached_pinned or up_to_date,
        "commits_ahead": len(ahead),
        "relevant_count": relevant_count,
        "out_of_scope_count": out_of_scope_count,
        "meta_count": meta_count,
        "recommendation": recommendation,
        "compare_files": compare_files,
        "commits": ahead,
        "safety_note": "read-only inspection; review upstream diffs before changing skills/pstack/ or pinning",
    }


def format_report(report: dict[str, Any]) -> str:
    lines = [
        f"PStack upstream check ({report['upstream_repo']})",
        f"  pinned:   {report['pinned_sha'] or '(none)'}  version={report['pinned_version'] or 'unknown'}",
        f"  upstream: {report['upstream_sha'] or '(none)'}  version={report['upstream_version'] or 'unknown'}",
    ]
    if report["up_to_date"]:
        lines.append("  status:   UP TO DATE (0 commits ahead)")
        return "\n".join(lines)

    lines.append(
        f"  status:   {report['commits_ahead']} commit(s) ahead "
        f"(relevant={report['relevant_count']}, out_of_scope={report['out_of_scope_count']}, meta={report['meta_count']})"
    )
    lines.append(f"  action:   {report['recommendation']}")
    if not report["reached_pinned_in_window"]:
        lines.append("  warning:  pinned SHA not found within fetched commit window; increase --limit")
    if report["commits"]:
        lines.append("  commits:")
        for c in report["commits"]:
            lines.append(f"    - {c['short_sha']} [{c['category']}] {c['title']} ({c['reason']})")
    if report["recommendation"] == "pin_only":
        lines.append(
            f"  next:     scripts/pstack_sync.py --pin {report['upstream_sha']} --version {report['upstream_version']} --dry-run"
        )
    elif report["recommendation"] == "review_changes":
        lines.append("  next:     review the relevant upstream diffs manually before adapting skills/pstack/ or pinning")
    return "\n".join(lines)


def plan_pin_updates(
    new_sha: str,
    new_version: str,
    *,
    note: str = "",
    date_str: str | None = None,
    ref_doc: Path = DEFAULT_REF_DOC,
    readme_doc: Path = DEFAULT_README,
) -> list[tuple[Path, str, str]]:
    """Compute safe metadata-only updates for docs/references/pstack.md and README.md."""
    if not SHA_RE.match(new_sha):
        raise ValueError(f"invalid git SHA (expected 7-40 lowercase hex chars): {new_sha!r}")
    if not VERSION_RE.match(new_version):
        raise ValueError(f"invalid upstream version string: {new_version!r}")

    short_sha = new_sha[:10]
    today = date_str or _dt.datetime.now().strftime("%Y-%m-%d")
    pinned = parse_pinned_state(ref_doc)
    old_sha = pinned["pinned_sha"]
    if not old_sha:
        raise RuntimeError(f"could not determine current pinned SHA in {ref_doc}")

    ref_old = ref_doc.read_text(encoding="utf-8")
    ref_new = ref_old

    # 1. Append reviewed revision line if not already listed
    if f"- `{short_sha}`" not in ref_new and f"- `{new_sha}`" not in ref_new:
        suffix = f"; {note.strip()}" if note.strip() else ""
        new_rev_line = f"- `{short_sha}` (retrieved {today}, Asia/Bangkok; upstream `{new_version}`{suffix})"
        license_marker = "License: MIT,"
        if license_marker not in ref_new:
            raise RuntimeError(f"expected '{license_marker}' marker in {ref_doc}")
        ref_new = ref_new.replace(license_marker, f"{new_rev_line}\n{license_marker}", 1)

    # 2. Update pinned blob/<old_sha>/ links to blob/<short_sha>/
    ref_new = re.sub(
        r"https://github\.com/cursor/plugins/blob/[0-9a-f]{7,40}/",
        f"https://github.com/cursor/plugins/blob/{short_sha}/",
        ref_new,
    )

    updates: list[tuple[Path, str, str]] = [(ref_doc, ref_old, ref_new)]

    if readme_doc.is_file():
        rd_old = readme_doc.read_text(encoding="utf-8")
        rd_new = re.sub(
            r"upstream PStack \(`[0-9a-f]{7,40}`, เวอร์ชัน `[^`]+`",
            f"upstream PStack (`{short_sha}`, เวอร์ชัน `{new_version}`",
            rd_old,
            count=1,
        )
        updates.append((readme_doc, rd_old, rd_new))

    return updates


def render_pin_diff(updates: list[tuple[Path, str, str]]) -> str:
    chunks: list[str] = []
    for path, old, new in updates:
        if old == new:
            continue
        diff = difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=f"a/{path.name}",
            tofile=f"b/{path.name}",
        )
        chunks.append("".join(diff))
    return "\n".join(chunks)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Read-only upstream patch tracker and attribution pin helper for PStack."
    )
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--status", action="store_true", help="Show local pinned PStack SHA/version (offline)")
    mode.add_argument("--check", action="store_true", help="Check upstream cursor/plugins/pstack commits since pinned SHA")
    mode.add_argument("--pin", metavar="SHA", help="Update pinned attribution metadata in docs/references/pstack.md and README.md")

    ap.add_argument("--version", dest="upstream_version", default="", help="Upstream PStack version (required with --pin)")
    ap.add_argument("--note", default="", help="Short review note for --pin revision line")
    ap.add_argument("--dry-run", action="store_true", help="Preview --pin diff without modifying files")
    ap.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    ap.add_argument("--limit", type=int, default=20, help="Max upstream commits to inspect (default: 20)")
    ap.add_argument("--fixture", type=Path, default=None, help="Offline JSON snapshot file for --check")
    ap.add_argument("--ref-doc", type=Path, default=DEFAULT_REF_DOC, help="Override docs/references/pstack.md path")
    ap.add_argument("--readme", type=Path, default=DEFAULT_README, help="Override README.md path")
    args = ap.parse_args(argv)

    try:
        if args.status:
            state = parse_pinned_state(args.ref_doc)
            if args.json:
                print(json.dumps(state, ensure_ascii=False, indent=2))
            else:
                print(f"PStack pinned SHA: {state['pinned_sha'] or '(none)'}")
                print(f"PStack version:    {state['pinned_version'] or 'unknown'}")
                print(f"Pinned links:      {state['blob_count']} (shas: {', '.join(state['blob_shas']) or 'none'})")
            return 0

        if args.check:
            pinned = parse_pinned_state(args.ref_doc)
            if args.fixture:
                snapshot = json.loads(args.fixture.read_text(encoding="utf-8"))
            else:
                snapshot = fetch_upstream_snapshot(pinned["pinned_sha"], limit=args.limit)
            report = build_report(pinned, snapshot)
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print(format_report(report))
            return 0

        if args.pin:
            if not args.upstream_version:
                ap.error("--pin requires --version (e.g. --version 0.15.46)")
            updates = plan_pin_updates(
                args.pin,
                args.upstream_version,
                note=args.note,
                ref_doc=args.ref_doc,
                readme_doc=args.readme,
            )
            diff_text = render_pin_diff(updates)
            if args.dry_run:
                if args.json:
                    print(json.dumps({"dry_run": True, "changed": bool(diff_text), "diff": diff_text}, ensure_ascii=False, indent=2))
                else:
                    print(diff_text or "No changes needed.")
                return 0
            changed_paths = []
            for path, old, new in updates:
                if old != new:
                    path.write_text(new, encoding="utf-8")
                    changed_paths.append(str(path))
            if args.json:
                print(json.dumps({"dry_run": False, "changed_files": changed_paths, "diff": diff_text}, ensure_ascii=False, indent=2))
            else:
                if changed_paths:
                    print("Updated:", ", ".join(changed_paths))
                    print(diff_text)
                else:
                    print("No changes needed.")
            return 0
    except Exception as exc:
        if args.json:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
