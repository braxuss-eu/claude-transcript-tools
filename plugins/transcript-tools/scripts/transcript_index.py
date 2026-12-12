#!/usr/bin/env python3
"""Per-session catalog of Claude Code transcript files, kept up to date by hooks.

For each session it records which files belong to it (main transcript,
subagent transcripts, stored tool outputs) and logs what is observed about
them, because the storage behaviour is not documented by Anthropic:
files appearing, the transcript path switching, files shrinking, being
replaced or disappearing, and the whole session disappearing.

It never reads message content: it looks at file sizes, a fingerprint of each
file's first 4 KB, and, in newly added bytes only, the lines that carry the
session's name (title entries) or working directory. It also maintains
sessions.md, a readable list of sessions by project and name.
transcript_search.py builds timelines from the raw files.

  (no args)        hook mode: hook JSON on stdin
  --scan           check every known session and add sessions found on disk
  --prune DAYS     delete records of sessions gone for more than DAYS days

See README.md. Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path.home()
PROJECTS_DIR = Path(os.environ.get("CLAUDE_PROJECTS_DIR") or HOME / ".claude" / "projects")
OUT_DIR = Path(os.environ.get("TRANSCRIPT_INDEX_DIR") or HOME / ".claude" / "transcript-index")
SESSIONS_DIR = OUT_DIR / "sessions"
ERRORS_PATH = OUT_DIR / "errors.log"
LOCK_PATH = OUT_DIR / "lock"
KEEP_DAYS = int(os.environ.get("TRANSCRIPT_INDEX_KEEP_DAYS") or 30)

SCHEMA_VERSION = "3"
HEAD_BYTES = 4096
LOCK_STALE_S = 30
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def norm(p) -> str:
    return os.path.normcase(os.path.abspath(str(p)))


def log_error(msg: str) -> None:
    try:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        with open(ERRORS_PATH, "a", encoding="utf-8") as f:
            f.write(f"{now_iso()} {msg.rstrip()}\n")
    except OSError:
        pass


def head_hash(path: str, n: int):
    with open(path, "rb") as f:
        data = f.read(n)
    return len(data), hashlib.sha1(data).hexdigest()


def acquire_lock(wait: bool) -> bool:
    deadline = time.time() + (20 if wait else 0)
    while True:
        try:
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {now_iso()}".encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                if time.time() - os.stat(LOCK_PATH).st_mtime > LOCK_STALE_S:
                    os.remove(LOCK_PATH)
                    continue
            except FileNotFoundError:
                continue
            if time.time() >= deadline:
                return False
            time.sleep(0.2)


def release_lock() -> None:
    try:
        os.remove(LOCK_PATH)
    except FileNotFoundError:
        pass


def detect_session_id(path: str) -> str:
    try:
        with open(path, "rb") as f:
            for i, raw in enumerate(f):
                if i >= 200:
                    break
                try:
                    o = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(o, dict) and isinstance(o.get("sessionId"), str):
                    return o["sessionId"]
    except OSError:
        pass
    return Path(path).stem


class Session:
    """One session: <sid>.json (current state) + <sid>.events.jsonl (observations)."""

    def __init__(self, sid: str):
        self.sid = sid
        self.state_path = SESSIONS_DIR / f"{sid}.json"
        self.events_path = SESSIONS_DIR / f"{sid}.events.jsonl"
        self.events: list[dict] = []
        self.original = None
        self.state = {"schema_version": SCHEMA_VERSION, "session_id": sid, "name": None, "custom_title": None,
                      "ai_title": None, "project_dir": None, "cwd": None, "last_activity": None,
                      "current_path": None, "gone_since": None, "files": []}
        if self.state_path.exists():
            self.original = self.state_path.read_text(encoding="utf-8")
            self.state = {**self.state, **json.loads(self.original)}
        self.is_new = self.original is None

    def event(self, name: str, **kw) -> None:
        self.events.append({"ts": now_iso(), "event": name, **kw})

    def find(self, path):
        pk = norm(path)
        return next((f for f in self.state["files"] if norm(f["path"]) == pk), None)

    def add_file(self, path, role: str) -> dict:
        f = self.find(path)
        if f is None:
            f = {"path": str(path), "role": role, "status": "ok", "size": None, "head_len": 0, "head_sha1": None}
            self.state["files"].append(f)
            if role == "main" and self.state["project_dir"] is None:
                self.state["project_dir"] = Path(path).parent.name
            # files that existed before this session was tracked were "found", not seen being created
            self.event("file_found" if self.is_new else "file_created", role=role, path=str(path))
        return f

    def discover(self) -> None:
        for m in [f for f in self.state["files"] if f["role"] == "main"]:
            d = Path(m["path"]).parent / Path(m["path"]).stem
            for p in sorted((d / "subagents").glob("agent-*.jsonl")):
                self.add_file(p, "subagent")
            if (d / "tool-results").is_dir():
                for p in sorted(x for x in (d / "tool-results").iterdir() if x.is_file()):
                    self.add_file(p, "tool_result")

    def check(self) -> None:
        for f in self.state["files"]:
            self.check_file(f)
            if f["role"] == "main" and f["status"] == "ok":
                self.read_names(f)
        mtimes = []
        for f in self.state["files"]:
            if f["role"] == "main" and f["status"] == "ok":
                try:
                    mtimes.append(os.stat(f["path"]).st_mtime)
                except OSError:
                    pass
        if mtimes:
            self.state["last_activity"] = datetime.fromtimestamp(max(mtimes), timezone.utc) \
                .strftime("%Y-%m-%dT%H:%M:%SZ")
        files = self.state["files"]
        all_gone = bool(files) and all(f["status"] == "missing" for f in files)
        if all_gone and self.state["gone_since"] is None:
            self.state["gone_since"] = now_iso()
            self.event("session_gone", files=len(files))
        elif not all_gone and self.state["gone_since"] is not None:
            self.state["gone_since"] = None
            self.event("session_back")

    def read_names(self, f: dict) -> None:
        """Scan only the bytes added since last time, and only lines that carry a title or the cwd."""
        start = f.get("scanned_to") or 0
        size = f["size"] or 0
        if size <= start:
            return
        with open(f["path"], "rb") as fh:
            fh.seek(start)
            data = fh.read(size - start)
        end = data.rfind(b"\n") + 1  # complete lines only
        for raw in data[:end].split(b"\n"):
            want_title = b'title"' in raw
            want_cwd = self.state["cwd"] is None and b'"cwd"' in raw
            if not (want_title or want_cwd):
                continue
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(o, dict):
                continue
            if want_cwd and isinstance(o.get("cwd"), str):
                self.state["cwd"] = o["cwd"]
            t = str(o.get("type") or "")
            if t.endswith("title"):
                value = next((o[k] for k in ("customTitle", "aiTitle", "title") if isinstance(o.get(k), str)), None)
                if value:
                    self.state["ai_title" if t == "ai-title" else "custom_title"] = value
        f["scanned_to"] = start + end
        name = self.state["custom_title"] or self.state["ai_title"]
        if name != self.state["name"]:
            self.event("name_changed", old=self.state["name"], new=name,
                       source="custom" if self.state["custom_title"] else "ai")
            self.state["name"] = name

    def check_file(self, f: dict) -> None:
        p = f["path"]
        try:
            size = os.stat(p).st_size
        except FileNotFoundError:
            if f["status"] != "missing":
                f["status"] = "missing"
                self.event("file_missing", role=f["role"], path=p, last_size=f["size"])
            return
        if f["status"] == "missing":
            f["status"] = "ok"
            self.event("file_reappeared", role=f["role"], path=p, size=size)
        rebase = f["head_sha1"] is None or f["head_len"] < HEAD_BYTES
        if f["head_sha1"] is not None:
            if size < f["size"]:
                self.event("file_shrunk", role=f["role"], path=p, old_size=f["size"], new_size=size)
                rebase = True
                f["scanned_to"] = 0  # content changed: look for names from the start again
            else:
                hl, hh = head_hash(p, f["head_len"])
                if hl < f["head_len"] or hh != f["head_sha1"]:
                    self.event("file_replaced", role=f["role"], path=p, old_size=f["size"], new_size=size)
                    rebase = True
                    f["scanned_to"] = 0
        if rebase:  # fingerprint the current content, so each change is reported once
            f["head_len"], f["head_sha1"] = head_hash(p, min(HEAD_BYTES, size))
        f["size"] = size

    def save(self) -> bool:
        self.state["files"].sort(key=lambda f: ({"main": 0, "subagent": 1, "tool_result": 2}[f["role"]], f["path"]))
        text = json.dumps(self.state, indent=1, ensure_ascii=False) + "\n"
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        if self.events:
            with open(self.events_path, "a", encoding="utf-8", newline="\n") as fh:
                for e in self.events:
                    fh.write(json.dumps(e, ensure_ascii=False) + "\n")
        if text == self.original:
            return False
        tmp = self.state_path.with_name(self.state_path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, self.state_path)
        self.original = text
        return True


def known_sessions() -> list[str]:
    return sorted(p.name[:-len(".json")] for p in SESSIONS_DIR.glob("*.json")) if SESSIONS_DIR.is_dir() else []


def sweep(skip: str | None = None) -> int:
    """Check every known session. Returns the number of events logged."""
    n = 0
    for sid in known_sessions():
        if sid == skip:
            continue
        s = Session(sid)
        s.check()
        s.save()
        n += len(s.events)
    return n


def prune(days: int) -> list[str]:
    """Delete state and events of sessions gone for more than `days` days."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    removed = []
    for sid in known_sessions():
        s = Session(sid)
        gone = s.state.get("gone_since")
        if gone and datetime.fromisoformat(gone.replace("Z", "+00:00")) < cutoff:
            for p in (s.state_path, s.events_path):
                if p.exists():
                    p.unlink()
            removed.append(sid)
    return removed


def md_cell(text) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def write_sessions_md() -> bool:
    """Regenerate sessions.md: every session by project, newest first. Written only if it changed."""
    projects: dict[str, list[dict]] = {}
    for sid in known_sessions():
        try:
            st = json.loads((SESSIONS_DIR / f"{sid}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        projects.setdefault(st.get("cwd") or st.get("project_dir") or "(unknown project)", []).append(st)
    lines = ["# Claude Code sessions", "",
             "Generated by `transcript_index.py` from `sessions/*.json`; edits are overwritten.",
             "Times are UTC. Search a session with `transcript_search.py search PATTERN --session <id>`.", ""]
    order = sorted(projects.items(), key=lambda kv: max(s.get("last_activity") or "" for s in kv[1]), reverse=True)
    for project, sessions in order:
        lines += [f"## {md_cell(project)}", "", "| Last activity | Name | Session | Status |", "|---|---|---|---|"]
        for s in sorted(sessions, key=lambda s: s.get("last_activity") or "", reverse=True):
            if s.get("gone_since"):
                status = f"gone since {s['gone_since'][:10]}"
            elif any(f.get("status") == "missing" for f in s.get("files", [])):
                status = "some files missing"
            else:
                status = "ok"
            when = (s.get("last_activity") or "")[:16].replace("T", " ")
            lines.append(f"| {when} | {md_cell(s.get('name')) or '(no name yet)'} | `{s['session_id']}` | {status} |")
        lines.append("")
    text = "\n".join(lines)
    path = OUT_DIR / "sessions.md"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)
    return True


def run_hook(payload: dict) -> None:
    tp = payload.get("transcript_path")
    if not tp:
        raise ValueError(f"hook input without transcript_path (event {payload.get('hook_event_name')})")
    hook_sid = payload.get("session_id")
    sid = hook_sid or detect_session_id(tp)
    s = Session(sid)
    s.add_file(tp, "main")
    if s.state["current_path"] is None or norm(s.state["current_path"]) != norm(tp):
        if s.state["current_path"] is not None:
            s.event("file_switched", old_path=s.state["current_path"], new_path=str(tp),
                    hook_event=payload.get("hook_event_name"))
        s.state["current_path"] = str(tp)
    file_sid = detect_session_id(tp) if s.is_new else None
    if file_sid and file_sid != sid:
        s.event("session_id_mismatch", hook_session_id=sid, file_session_id=file_sid, path=str(tp))
    s.discover()
    s.check()
    s.save()
    if payload.get("hook_event_name") == "SessionStart":
        sweep(skip=sid)
        prune(KEEP_DAYS)


def run_scan() -> tuple[int, int]:
    known = set()
    for sid in known_sessions():
        known.update(norm(f["path"]) for f in Session(sid).state["files"])
    created = 0
    for p in sorted(PROJECTS_DIR.glob("*/*.jsonl")):
        if not UUID_RE.match(p.stem) or norm(p) in known:
            continue
        s = Session(detect_session_id(str(p)))
        s.add_file(p, "main")
        if s.state["current_path"] is None:
            s.state["current_path"] = str(p)
        s.discover()
        s.check()
        s.save()
        created += 1
    events = 0
    for sid in known_sessions():
        s = Session(sid)
        s.discover()
        s.check()
        s.save()
        events += len(s.events)
    return created, events


def main() -> int:
    ap = argparse.ArgumentParser(description="Per-session catalog of Claude Code transcript files.")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--scan", action="store_true", help="check all sessions and add any found on disk")
    g.add_argument("--prune", type=int, metavar="DAYS", help="delete records of sessions gone for more than DAYS")
    args = ap.parse_args()
    hook_mode = not (args.scan or args.prune is not None)
    try:
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        payload = None
        if hook_mode:
            payload = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace"))
            if not isinstance(payload, dict):
                raise ValueError("hook input is not a JSON object")
        if not acquire_lock(wait=not hook_mode):
            if hook_mode:
                return 0  # another run is busy; the next hook catches up
            print("catalog is locked by another run", file=sys.stderr)
            return 1
        try:
            if hook_mode:
                run_hook(payload)
            elif args.scan:
                created, events = run_scan()
                print(f"done: {created} new session(s), {events} event(s) on known sessions")
            else:
                removed = prune(args.prune)
                print(f"pruned {len(removed)} session(s)" + "".join(f"\n  {s}" for s in removed))
            write_sessions_md()
        finally:
            release_lock()
        return 0
    except Exception:
        log_error(traceback.format_exc())
        if hook_mode:
            return 0
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
