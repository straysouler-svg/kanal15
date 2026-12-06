#!/usr/bin/env python3
"""Утренний чек «Канал 15»: рация, git, свежие заметки и промты. Read-only, только stdlib."""

import argparse
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent

def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=5, **kw)

def block_radio():
    try:
        r = run([sys.executable, str(REPO / "cb-radio/tools/radio_ctl.py"), "status"])
        if r.returncode != 0:
            return f"RADIO: error (rc={r.returncode})"
        d = json.loads(r.stdout)
        return (f"RADIO: state={d.get('state')} port={d.get('port')} "
                f"pids={d.get('listener_pids')} dirty={len(d.get('dirty_source_files') or [])}")
    except Exception as exc:
        return f"RADIO: error ({type(exc).__name__}: {exc})"

def block_git():
    try:
        r = run(["git", "status", "--short"], cwd=REPO)
        if r.returncode != 0:
            return [f"GIT: error (rc={r.returncode})"]
        lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
        if not lines:
            return ["GIT: clean"]
        out = [f"GIT: {len(lines)} changed"] + lines[:25]
        if len(lines) > 25:
            out.append(f"... +{len(lines) - 25} more")
        return out
    except Exception as exc:
        return [f"GIT: error ({type(exc).__name__}: {exc})"]

def parse_notes(path):
    """Возвращает (список (datetime, строка), последняя дата 'YYYY-MM-DD'|'none'|'missing')."""
    if not path.exists():
        return [], "missing"
    rows, last = [], "none"
    for ln in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            dt = datetime.strptime(ln[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        rows.append((dt, ln.strip()))
        last = dt.strftime("%Y-%m-%d %H:%M")
    return rows, last

def status_updated_dt():
    """Возвращает datetime из строки 'Обновлено:' в STATUS.md или None."""
    st_path = REPO / "STATUS.md"
    if not st_path.exists():
        return None
    for ln in st_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if ln.startswith("Обновлено:"):
            m = re.search(r"(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2}))?", ln)
            if not m:
                return None
            ymd = m.group(1)
            hm = m.group(2) or "00:00"
            return datetime.strptime(f"{ymd} {hm}", "%Y-%m-%d %H:%M")
    return None

def block_notes(hours, all_notes=False, limit=10):
    cutoff = datetime.now() - timedelta(hours=hours)
    st_dt = None if all_notes else status_updated_dt()
    strict_after = st_dt is not None and st_dt > cutoff
    if strict_after:
        cutoff = st_dt
        scope = f"since STATUS ({st_dt:%Y-%m-%d %H:%M})"
    else:
        scope = f"last {hours}h"
    fresh, lasts = [], {}
    for label, rel in (("cb-radio", "cb-radio/notes.log"),
                       ("personal", "build/app_personal/notes.log")):
        rows, lasts[label] = parse_notes(REPO / rel)
        fresh += [f"[{label}] {ln[:120]}" for dt, ln in rows
                  if (dt > cutoff if strict_after else dt >= cutoff)]
    if not fresh:
        return [f"NOTES: none ({scope}; last: cb-radio={lasts['cb-radio']}, personal={lasts['personal']})"]
    out = [f"NOTES ({scope}, {len(fresh)}):"] + fresh[:limit]
    if len(fresh) > limit:
        out.append(f"... +{len(fresh) - limit} more")
    return out

def block_prompts(days):
    folder = REPO / "cb-radio/prompts"
    files = sorted(folder.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True) if folder.is_dir() else []
    cutoff = datetime.now() - timedelta(days=days)
    fresh = [(p, mt) for p in files
             if (mt := datetime.fromtimestamp(p.stat().st_mtime)) >= cutoff]
    if not files:
        return ["PROMPTS: none"]
    if not fresh:
        mt = datetime.fromtimestamp(files[0].stat().st_mtime)
        return [f"PROMPTS: none (newest: {files[0].name} {mt:%Y-%m-%d})"]
    return [f"PROMPTS (last {days}d):"] + [f"{p.name} ({mt:%Y-%m-%d %H:%M})" for p, mt in fresh]

def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Утренний чек: рация, git, заметки, промты (read-only)")
    ap.add_argument("--hours", type=int, default=48, help="глубина свежих заметок в часах")
    ap.add_argument("--all-notes", action="store_true", help="показать все заметки за --hours, не обрезать по дате STATUS.md")
    ap.add_argument("--limit", type=int, default=10, help="максимум заметок в выводе")
    ap.add_argument("--prompt-days", type=int, default=7, help="глубина свежих промтов в днях")
    args = ap.parse_args()
    print("\n".join([block_radio(), *block_git(),
                     *block_notes(args.hours, all_notes=args.all_notes, limit=args.limit),
                     *block_prompts(args.prompt_days)]))
    return 0

if __name__ == "__main__":
    sys.exit(main())
