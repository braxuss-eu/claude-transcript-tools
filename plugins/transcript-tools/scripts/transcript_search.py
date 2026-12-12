#!/usr/bin/env python3
"""Search Claude Code transcripts and print a session's timeline, built on demand.

Nothing is stored: each run reads the raw transcripts, rebuilds the single
conversation in memory (across compactions, without dead branches), prints
what you asked for and forgets it.

  transcript_search.py search PATTERN [options]   grep-like search with context
  transcript_search.py timeline SESSION [options] print one session as a single timeline
  transcript_search.py sessions                   list sessions

See README.md. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

HOME = Path.home()
PROJECTS_DIR = Path(os.environ.get("CLAUDE_PROJECTS_DIR") or HOME / ".claude" / "projects")
OUT_DIR = Path(os.environ.get("TRANSCRIPT_INDEX_DIR") or HOME / ".claude" / "transcript-index")
SESSIONS_DIR = OUT_DIR / "sessions"

NODE_TYPES = {"user", "assistant", "attachment", "system"}
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
SPILL_RE = re.compile(r"tool-results[\\/]+([^\\/\s\"'<>|`]+)")
COMMAND_RE = re.compile(r"<(command-name|local-command-stdout|local-command-stderr|local-command-caveat)>")
HIDDEN_KINDS = {"attachment", "meta"}


# ------------------------------------------------------------------ reading

def iter_json(path):
    try:
        with open(path, "rb") as f:
            for line_no, raw in enumerate(f, 1):
                if not raw.endswith(b"\n"):
                    break  # still being written
                try:
                    o = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(o, dict):
                    yield line_no, o
    except FileNotFoundError:
        return


def tool_result_text(content) -> str:
    if isinstance(content, str):
        return content
    parts = []
    for b in content or []:
        if isinstance(b, dict):
            parts.append(str(b.get("text") or "") if b.get("type") == "text" else f"[{b.get('type')}]")
    return "\n".join(parts)


def make_entry(o: dict, path: str, line_no: int) -> dict:
    t = o.get("type")
    kind, tool, tool_use_id, texts, refs = None, None, None, [], []
    is_meta = bool(o.get("isMeta"))
    if t == "system":
        kind = "compact_boundary" if o.get("subtype") == "compact_boundary" else "system"
        if o.get("content"):
            texts.append(str(o["content"]))
    elif t == "attachment":
        a = o.get("attachment") or {}
        kind = "attachment"
        if a.get("type") == "queued_command" and a.get("prompt"):
            texts.append(str(a["prompt"]))
        else:
            texts.append(f"[{a.get('type')}]")
    elif t == "user":
        content = (o.get("message") or {}).get("content")
        if isinstance(content, str):
            texts.append(content)
            if COMMAND_RE.search(content):
                kind = "command"
        else:
            for b in content or []:
                if not isinstance(b, dict):
                    continue
                if b.get("type") == "text":
                    texts.append(str(b.get("text") or ""))
                elif b.get("type") == "tool_result":
                    kind = "tool_result"
                    tool_use_id = b.get("tool_use_id")
                    txt = tool_result_text(b.get("content"))
                    texts.append(txt)
                    refs += [m.group(1).rstrip(".,;:)]}") for m in SPILL_RE.finditer(txt)]
                else:
                    texts.append(f"[{b.get('type')}]")
        if o.get("isCompactSummary"):
            kind = "compact_summary"
        elif kind is None:
            kind = "meta" if is_meta else "user_prompt"
    elif t == "assistant":
        content = (o.get("message") or {}).get("content")
        found = set()
        if isinstance(content, str):
            found.add("assistant_text")
            texts.append(content)
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if bt == "text":
                found.add("assistant_text")
                texts.append(str(b.get("text") or ""))
            elif bt in ("thinking", "redacted_thinking"):
                found.add("thinking")
                if b.get("thinking"):
                    texts.append(str(b["thinking"]))
            elif bt in ("tool_use", "server_tool_use"):
                found.add("tool_use")
                tool, tool_use_id = b.get("name"), b.get("id")
                texts.append(f"{tool} {json.dumps(b.get('input'), ensure_ascii=False)}")
            else:
                found.add("assistant_other")
                texts.append(f"[{bt}]")
        kind = next((k for k in ("tool_use", "assistant_text", "thinking", "assistant_other") if k in found),
                    "assistant_other")
    return {"uuid": o["uuid"], "parent": o.get("parentUuid"), "logical_parent": o.get("logicalParentUuid"),
            "type": t, "kind": kind or "other", "tool": tool, "tool_use_id": tool_use_id,
            "text": "\n".join(x for x in texts if x), "refs": refs, "ts": o.get("timestamp") or "",
            "file": path, "line": line_no, "agent_id": o.get("agentId"),
            "compact": o.get("compactMetadata") if t == "system" else None,
            "seq": None, "epoch": None, "branch": None, "spills": []}


# ----------------------------------------------------------------- sessions

def discover_sessions() -> dict:
    """sid -> {"mains": [existing main transcript paths], "project"}.

    Uses the per-session catalog (which also knows files a session switched to),
    then adds any <uuid>.jsonl on disk that the catalog doesn't know yet.
    """
    sessions: dict[str, dict] = {}
    known = set()
    for sp in sorted(SESSIONS_DIR.glob("*.json")) if SESSIONS_DIR.is_dir() else []:
        try:
            st = json.loads(sp.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        mains = [f["path"] for f in st.get("files", []) if f.get("role") == "main" and os.path.exists(f["path"])]
        if mains:
            sessions[st.get("session_id") or sp.stem] = {"mains": mains, "project": st.get("project_dir"),
                                                         "name": st.get("name"), "cwd": st.get("cwd")}
            known.update(os.path.normcase(os.path.abspath(p)) for p in mains)
    for p in sorted(PROJECTS_DIR.glob("*/*.jsonl")):
        if UUID_RE.match(p.stem) and os.path.normcase(os.path.abspath(p)) not in known:
            sessions.setdefault(p.stem, {"mains": [], "project": p.parent.name})["mains"].append(str(p))
    return sessions


def session_summary(mains: list[str]) -> dict:
    first = last = title = None
    for m in mains:
        for _, o in iter_json(m):
            if o.get("type") == "ai-title" and o.get("aiTitle"):
                title = str(o["aiTitle"])
            ts = o.get("timestamp")
            if isinstance(ts, str):
                first = ts if first is None or ts < first else first
                last = ts if last is None or ts > last else last
    return {"first_ts": first, "last_ts": last, "title": title}


def pick_sessions(sessions: dict, prefixes, project) -> list[str]:
    out = []
    for sid, s in sessions.items():
        if prefixes and not any(sid.startswith(p) for p in prefixes):
            continue
        if project and project.lower() not in (s.get("project") or "").lower():
            continue
        out.append(sid)
    return out


def session_files(mains: list[str]) -> tuple[list[Path], list[Path]]:
    subagents, spills = [], []
    for m in mains:
        d = Path(m).parent / Path(m).stem
        subagents += sorted((d / "subagents").glob("agent-*.jsonl"))
        if (d / "tool-results").is_dir():
            spills += sorted(p for p in (d / "tool-results").iterdir() if p.is_file())
    return subagents, spills


# ----------------------------------------------------------------- timeline

class Timeline:
    def __init__(self, sid: str, info: dict):
        self.sid = sid
        self.title = info.get("title")
        self.project = info.get("project")
        self.main: list[dict] = []
        self.agents: dict[str, dict] = {}   # agent_id -> {"meta", "entries", "parent"}
        self.by_tool_use: dict[str, dict] = {}
        self.compactions = 0
        self._build(info["mains"])

    def _build(self, mains: list[str]) -> None:
        files = []
        custom = None
        for m in mains:
            entries = []
            for line_no, o in iter_json(m):
                if o.get("type") == "ai-title" and o.get("aiTitle"):
                    self.title = str(o["aiTitle"])
                elif o.get("type") == "custom-title" and o.get("customTitle"):
                    custom = str(o["customTitle"])
                if o.get("type") in NODE_TYPES and o.get("uuid"):
                    entries.append(make_entry(o, m, line_no))
            if entries:
                files.append(entries)
        self.title = custom or self.title
        files.sort(key=lambda es: min(e["ts"] for e in es))
        seen, nodes = set(), []
        for es in files:
            for e in es:
                if e["uuid"] not in seen:
                    seen.add(e["uuid"])
                    nodes.append(e)
        byid = {e["uuid"]: e for e in nodes}

        def up(e):
            nxt = e["parent"] or (e["logical_parent"] if e["kind"] == "compact_boundary" else None)
            return byid.get(nxt) if nxt else None

        # the current conversation: walk back from the newest message, across compactions
        path = set()
        cur = next((e for e in reversed(nodes) if e["type"] in ("user", "assistant", "system")), None)
        while cur is not None and cur["uuid"] not in path:
            path.add(cur["uuid"])
            cur = up(cur)

        memo: dict[str, str] = {}

        def branch_of(e) -> str:
            if e["uuid"] in path:
                return "main"
            chain, x = [], e
            while x is not None and x["uuid"] not in path and x["uuid"] not in memo:
                chain.append(x)
                x = up(x)
            if x is None:
                res = "detached"
            elif x["uuid"] in memo:
                res = memo[x["uuid"]]
            else:  # hangs off the conversation: a rewind starts with a new prompt, parallel tool calls don't
                res = "dead" if chain[-1]["kind"] == "user_prompt" else "side"
            for c in chain:
                memo[c["uuid"]] = res
            return res

        seq = epoch = 0
        for e in nodes:
            e["branch"] = branch_of(e)
            if e["branch"] == "dead":
                continue
            if e["kind"] == "compact_boundary":
                epoch += 1
            seq += 1
            e["seq"], e["epoch"] = seq, epoch
            self.main.append(e)
            if e["tool_use_id"] and e["kind"] == "tool_use":
                self.by_tool_use[e["tool_use_id"]] = e
        self.compactions = epoch

        subagents, spills = session_files(mains)
        for p in subagents:
            meta = {}
            try:
                meta = json.loads(p.with_name(p.stem + ".meta.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                pass
            agent_id = p.stem[len("agent-"):]
            parent = self.by_tool_use.get(meta.get("toolUseId"))
            entries = []
            for i, (line_no, o) in enumerate(
                    ((n, o) for n, o in iter_json(str(p)) if o.get("type") in NODE_TYPES and o.get("uuid")), 1):
                e = make_entry(o, str(p), line_no)
                e.update(seq=i, epoch=parent["epoch"] if parent else None, branch="subagent", agent_id=agent_id)
                entries.append(e)
            self.agents[agent_id] = {"meta": meta, "entries": entries, "parent": parent}

        by_name = {p.name: p for p in spills}
        for e in self.main:
            for r in e["refs"]:
                if r in by_name and by_name[r] not in e["spills"]:
                    e["spills"].append(by_name[r])

    def epoch_label(self, epoch) -> str:
        if epoch is None:
            return "epoch ?"
        if epoch == 0:
            return "before compaction 1" if self.compactions else "no compaction"
        return f"after compaction {epoch}"


# ------------------------------------------------------------------ display

def visible(e: dict, args) -> bool:
    if e["kind"] in HIDDEN_KINDS and not args.all:
        return False
    if e["kind"] == "thinking" and not e["text"] and not args.all:
        return False
    if e["kind"] == "compact_summary" and args.no_summaries:
        return False
    return True


def flat(text: str) -> str:
    return " ".join((text or "").split())


def clip(text: str, width: int, rx=None) -> str:
    t = flat(text)
    if width <= 0 or len(t) <= width:
        return mark(t, rx)
    if rx is not None:
        m = rx.search(t)
        if m and m.end() > width:
            start = max(0, m.start() - width // 3)
            return "…" + mark(t[start:start + width - 2], rx) + "…"
    return mark(t[:width - 1], rx) + "…"


def mark(t: str, rx) -> str:
    return rx.sub(lambda m: f"«{m.group(0)}»", t) if rx is not None else t


def row(e: dict, args, prefix: str = "   ", rx=None) -> str:
    if e["kind"] == "compact_boundary":
        c = e["compact"] or {}
        return (f"{prefix}{e['seq']:>5}  ===== compaction {e['epoch']} ({c.get('trigger')}, "
                f"{c.get('preTokens')} -> {c.get('postTokens')} tokens) {e['ts'][:19]} =====")
    label = e["kind"] + (f":{e['tool']}" if e["tool"] else "")
    tag = f" [{e['branch']}]" if e["branch"] == "detached" else ""
    return f"{prefix}{e['seq']:>5} e{e['epoch']} {e['ts'][11:19]} {label:<24}{tag} {clip(e['text'], args.width, rx)}"


# ------------------------------------------------------------------- search

def raw_prefilter_ok(args) -> bool:
    """Only skip files by a raw byte search when the pattern can't be hidden by JSON escaping."""
    p = args.pattern
    if any(ch in p for ch in '"\\\n\t'):
        return False
    return args.fixed or not re.search(r"[\[\](){}.*+?^$|]", p)


def any_raw_match(files, rx) -> bool:
    for p in files:
        try:
            if rx.search(Path(p).read_bytes().decode("utf-8", errors="ignore")):
                return True
        except OSError:
            continue
    return False


def blocks(n: int, hits: list[int], before: int, after: int):
    wins = []
    for h in sorted(set(hits)):
        lo, hi = max(0, h - before), min(n - 1, h + after)
        if wins and lo <= wins[-1][1] + 1:
            wins[-1][1] = max(wins[-1][1], hi)
        else:
            wins.append([lo, hi])
    return wins


def cmd_search(args) -> int:
    flags = re.IGNORECASE if args.ignore_case else 0
    rx = re.compile(re.escape(args.pattern) if args.fixed else args.pattern, flags)
    before = args.before if args.before is not None else args.context
    after = args.after if args.after is not None else args.context
    sessions = discover_sessions()
    sids = pick_sessions(sessions, args.session, args.project)
    use_prefilter = raw_prefilter_ok(args)
    total = 0
    for sid in sids:
        info = sessions[sid]
        if use_prefilter:
            subs, spills = session_files(info["mains"])
            files = info["mains"] + ([] if args.main_only else [str(p) for p in subs]) + \
                ([] if args.no_spills else [str(p) for p in spills])
            if not any_raw_match(files, rx):
                continue
        tl = Timeline(sid, info)
        streams = [("main", None, tl.main)]
        if not args.main_only:
            streams += [("agent", aid, a["entries"]) for aid, a in tl.agents.items()]
        printed_header = False
        for kind, aid, entries in streams:
            vis = [e for e in entries if visible(e, args)]
            hit_idx, spill_hits = [], {}
            for i, e in enumerate(vis):
                if not keep(e, args):
                    continue
                if e["kind"] != "compact_boundary" and rx.search(e["text"]):
                    hit_idx.append(i)
                if not args.no_spills:
                    for p in e["spills"]:
                        found = spill_matches(p, rx, args.width)
                        if found:
                            spill_hits[e["uuid"]] = (p, found)
                            hit_idx.append(i)
            if not hit_idx:
                continue
            if not printed_header:
                print(f"\n━━ session {sid}  {tl.title or ''}  [{tl.project}]")
                printed_header = True
            for lo, hi in blocks(len(vis), hit_idx, before, after):
                first = vis[lo]
                if kind == "main":
                    print(f"── main · seq {vis[lo]['seq']}–{vis[hi]['seq']} · {tl.epoch_label(first['epoch'])}")
                else:
                    a = tl.agents[aid]
                    par = a["parent"]
                    print(f"── subagent {aid} ({a['meta'].get('agentType')}: {a['meta'].get('description')}) · "
                          f"started at main seq {par['seq'] if par else '?'} · {tl.epoch_label(first['epoch'])}")
                hits_here = set(hit_idx)
                for i in range(lo, hi + 1):
                    e = vis[i]
                    is_hit = i in hits_here
                    print(row(e, args, " ▶ " if is_hit else "   ", rx if is_hit else None))
                    if e["uuid"] in spill_hits:
                        p, found = spill_hits[e["uuid"]]
                        for ln, snippet in found[:args.spill_lines]:
                            print(f"         ↳ {p.name}:{ln}: {snippet}")
                        if len(found) > args.spill_lines:
                            print(f"         ↳ … {len(found) - args.spill_lines} more match(es) in {p}")
                    elif is_hit and kind == "main" and e["kind"] == "tool_use" and e["tool_use_id"]:
                        for aid2, a in tl.agents.items():
                            if a["parent"] is e:
                                print(f"         ↳ started subagent {aid2}")
                total += sum(1 for i in range(lo, hi + 1) if i in hits_here)
                if args.max and total >= args.max:
                    print(f"\n(stopped at --max {args.max})")
                    return 0
    if total == 0:
        print("no matches")
        return 1
    print(f"\n{total} matching message(s)")
    return 0


def keep(e: dict, args) -> bool:
    if args.kind and e["kind"] not in args.kind:
        return False
    if args.epoch is not None and e["epoch"] != args.epoch:
        return False
    if args.since and e["ts"] < args.since:
        return False
    if args.until and e["ts"][:len(args.until)] > args.until:
        return False
    return True


_spill_cache: dict = {}


def spill_matches(p: Path, rx, width: int) -> list:
    key = (str(p), rx.pattern, rx.flags)
    if key not in _spill_cache:
        out = []
        try:
            text = p.read_bytes().decode("utf-8", errors="replace")
        except OSError:
            text = ""
        for ln, line in enumerate(text.splitlines(), 1):
            if rx.search(line):
                out.append((ln, clip(line, width, rx)))
        _spill_cache[key] = out
    return _spill_cache[key]


# ----------------------------------------------------------------- timeline

def cmd_timeline(args) -> int:
    sessions = discover_sessions()
    sids = pick_sessions(sessions, [args.session], None)
    if len(sids) != 1:
        print(f"session {args.session!r} matches {len(sids)} sessions", file=sys.stderr)
        return 1
    tl = Timeline(sids[0], sessions[sids[0]])
    agents_by_parent = {id(a["parent"]): (aid, a) for aid, a in tl.agents.items() if a["parent"]}
    if args.format == "text":
        print(f"# session {tl.sid}  {tl.title or ''}  [{tl.project}]  {tl.compactions} compaction(s)")
    for e in tl.main:
        if not (args.from_seq <= e["seq"] <= args.to_seq) or not visible(e, args):
            continue
        emit(e, args, "   ")
        if args.with_subagents and id(e) in agents_by_parent:
            aid, a = agents_by_parent[id(e)]
            if args.format == "text":
                print(f"          ┌ subagent {aid} ({a['meta'].get('agentType')}: {a['meta'].get('description')})")
            for se in a["entries"]:
                if visible(se, args):
                    emit(se, args, "          │ ")
            if args.format == "text":
                print("          └ end of subagent")
    return 0


def emit(e: dict, args, prefix: str) -> None:
    if args.format == "jsonl":
        print(json.dumps({"seq": e["seq"], "epoch": e["epoch"], "timestamp": e["ts"], "kind": e["kind"],
                          "tool": e["tool"], "tool_use_id": e["tool_use_id"], "agent_id": e["agent_id"],
                          "branch": e["branch"], "uuid": e["uuid"], "file": e["file"], "line": e["line"],
                          "spills": [str(p) for p in e["spills"]], "text": e["text"]}, ensure_ascii=False))
    else:
        print(row(e, args, prefix))
        for p in e["spills"]:
            print(f"{prefix}        + full output: {p}")


# ----------------------------------------------------------------- sessions

def cmd_sessions(args) -> int:
    sessions = discover_sessions()
    rows = []
    for sid, s in sessions.items():
        where = f"{s.get('cwd') or ''} {s.get('project') or ''}".lower()
        if args.project and args.project.lower() not in where:
            continue
        rows.append((sid, s, session_summary(s["mains"])))
    for sid, s, info in sorted(rows, key=lambda r: r[2]["last_ts"] or ""):
        span = f"{(info['first_ts'] or '')[:16]} .. {(info['last_ts'] or '')[:16]}"
        print(f"{sid}  {span}  {len(s['mains'])} file(s)  {s.get('cwd') or s.get('project') or ''}  "
              f"{s.get('name') or info['title'] or ''}")
    return 0


# --------------------------------------------------------------------- main

def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except AttributeError:
        pass
    ap = argparse.ArgumentParser(description="Search Claude Code transcripts as one timeline per session.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--no-summaries", action="store_true", help="hide compaction summaries")
        p.add_argument("--all", action="store_true", help="also show attachments, meta and empty thinking")
        p.add_argument("--width", type=int, default=160, help="max chars per message (0 = full)")

    s = sub.add_parser("search", help="grep-like search with timeline context")
    s.add_argument("pattern")
    s.add_argument("-F", "--fixed", action="store_true", help="pattern is a literal string")
    s.add_argument("-i", "--ignore-case", action="store_true")
    s.add_argument("-C", "--context", type=int, default=2, help="messages of context (default 2)")
    s.add_argument("-B", "--before", type=int)
    s.add_argument("-A", "--after", type=int)
    s.add_argument("--session", action="append", help="session id or prefix (repeatable)")
    s.add_argument("--project", help="substring of the project folder name")
    s.add_argument("--kind", type=lambda v: set(v.split(",")),
                   help="only match these kinds, e.g. user_prompt,assistant_text")
    s.add_argument("--epoch", type=int, help="only match in this compaction period (0 = before the first)")
    s.add_argument("--since", help="ISO timestamp prefix, e.g. YYYY-MM-DD")
    s.add_argument("--until", help="ISO timestamp prefix")
    s.add_argument("--main-only", action="store_true", help="don't search subagent transcripts")
    s.add_argument("--no-spills", action="store_true", help="don't search large tool outputs stored apart")
    s.add_argument("--spill-lines", type=int, default=3, help="matching lines to show per tool-output file")
    s.add_argument("--max", type=int, help="stop after N matching messages")
    common(s)

    t = sub.add_parser("timeline", help="print one session as a single timeline")
    t.add_argument("session", help="session id or prefix")
    t.add_argument("--from", dest="from_seq", type=int, default=1)
    t.add_argument("--to", dest="to_seq", type=int, default=10 ** 9)
    t.add_argument("--with-subagents", action="store_true")
    t.add_argument("--format", choices=("text", "jsonl"), default="text",
                   help="jsonl = one clean JSON object per message (full text)")
    common(t)

    ls = sub.add_parser("sessions", help="list sessions")
    ls.add_argument("--project")

    args = ap.parse_args()
    if args.cmd == "timeline" and args.format == "jsonl":
        args.width = 0
    return {"search": cmd_search, "timeline": cmd_timeline, "sessions": cmd_sessions}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
