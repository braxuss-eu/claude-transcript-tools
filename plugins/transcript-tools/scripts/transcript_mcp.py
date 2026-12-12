#!/usr/bin/env python3
"""MCP server (stdio, JSON-RPC 2.0) to search Claude Code transcripts.

search_transcript and read_timeline only see one session: the one in their
`session_id` argument, which the plugin's PreToolUse hook (fill_session.py)
sets to the session making the call. The agent never sets it. Without it the
tools refuse. Standard library only.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
import traceback
from pathlib import Path

sys.dont_write_bytecode = True  # keep the plugin folder clean
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transcript_search as ts  # noqa: E402

SERVER_INFO = {"name": "transcript-tools", "version": "0.2.2"}
DEFAULT_PROTOCOL = "2025-06-18"
MAX_CHARS = 60000

INSTRUCTIONS = (
    "These tools read the raw transcript of the current Claude Code session, including everything "
    "before any compaction, as one timeline without summaries. Use search_transcript or read_timeline "
    "when you need something from earlier in this session that is no longer in your context (an exact "
    "earlier message, decision, error, command or tool output), instead of saying you can't remember.\n"
    "search_transcript and read_timeline cover only the current session. Do not call "
    "search_other_sessions unless the user has explicitly asked, in this conversation, to look at "
    "other sessions or other conversations."
)

KINDS = ["user_prompt", "assistant_text", "thinking", "tool_use", "tool_result", "command",
         "compact_summary", "system", "attachment", "meta"]

COMMON_SEARCH_PROPS = {
    "pattern": {"type": "string", "description": "Regular expression (Python syntax) to search for."},
    "fixed_string": {"type": "boolean", "default": False, "description": "Treat pattern as a literal string."},
    "ignore_case": {"type": "boolean", "default": True},
    "context": {"type": "integer", "default": 2, "description": "Messages of context before and after each match."},
    "kinds": {"type": "array", "items": {"type": "string", "enum": KINDS},
              "description": "Only match messages of these kinds."},
    "compaction_period": {"type": "integer",
                          "description": "Only match in this period: 0 = before the first compaction, "
                                         "N = after compaction N."},
    "since": {"type": "string", "description": "ISO timestamp prefix (UTC), e.g. YYYY-MM-DD or YYYY-MM-DDTHH:MM."},
    "until": {"type": "string", "description": "ISO timestamp prefix (UTC)."},
    "include_subagents": {"type": "boolean", "default": True},
    "include_tool_outputs": {"type": "boolean", "default": True,
                             "description": "Also search large tool outputs stored outside the transcript."},
    "hide_summaries": {"type": "boolean", "default": True,
                       "description": "Ignore compaction summaries, so only original messages match."},
    "max_matches": {"type": "integer", "default": 20},
    "width": {"type": "integer", "default": 300, "description": "Max characters per message (0 = full)."},
}

SESSION_PROP = {"session_id": {
    "type": "string",
    "description": "Filled in automatically by the transcript-tools plugin with the current session. "
                   "Never set it yourself; leave it out of your call."}}

TOOLS = [
    {
        "name": "search_transcript",
        "description": "Search the current session's full transcript (all compaction periods, subagents and "
                       "stored tool outputs). Each match is shown in its place in the timeline with context, "
                       "its sequence number (seq) and compaction period. Use read_timeline to read around a match.",
        "inputSchema": {"type": "object", "properties": {**COMMON_SEARCH_PROPS, **SESSION_PROP},
                        "required": ["pattern"]},
        "annotations": {"title": "Search this session", "readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "read_timeline",
        "description": "Read part of the current session as one timeline (no dead branches), by sequence "
                       "number (seq) as shown by search_transcript. At most 150 messages per call.",
        "inputSchema": {"type": "object", "properties": {
            "from_seq": {"type": "integer", "default": 1},
            "to_seq": {"type": "integer", "description": "Default: from_seq + 49."},
            "with_subagents": {"type": "boolean", "default": False},
            "hide_summaries": {"type": "boolean", "default": True},
            "width": {"type": "integer", "default": 600, "description": "Max characters per message (0 = full)."},
            **SESSION_PROP,
        }},
        "annotations": {"title": "Read this session", "readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "search_other_sessions",
        "description": "ONLY when the user has explicitly asked to look at other sessions or other "
                       "conversations: search the transcripts of other Claude Code sessions on this machine. "
                       "Never use it on your own initiative.",
        "inputSchema": {"type": "object", "properties": {
            **COMMON_SEARCH_PROPS,
            "session": {"type": "string", "description": "Session id or prefix (optional)."},
            "project": {"type": "string", "description": "Substring of the project folder or working directory."},
        }, "required": ["pattern"]},
        "annotations": {"title": "Search other sessions", "readOnlyHint": True, "openWorldHint": False},
    },
]


class ToolError(Exception):
    pass


def calling_session(a: dict) -> str:
    sid = a.get("session_id")
    if not sid:
        raise ToolError("No session_id: the transcript-tools PreToolUse hook didn't fill it in, so this call "
                        "can't be tied to a session. Check that the transcript-tools plugin and its hooks are "
                        "enabled.")
    return sid


def run_cli(fn, **kw) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn(argparse.Namespace(**kw))
    out = buf.getvalue().strip() or "(no output)"
    if len(out) > MAX_CHARS:
        out = out[:MAX_CHARS] + f"\n[output cut at {MAX_CHARS} characters: narrow the search or the seq range]"
    return out


def search_args(a: dict, sessions, project) -> dict:
    return {"pattern": a["pattern"], "fixed": bool(a.get("fixed_string")), "ignore_case": a.get("ignore_case", True),
            "context": int(a.get("context", 2)), "before": None, "after": None, "session": sessions,
            "project": project, "kind": set(a["kinds"]) if a.get("kinds") else None,
            "epoch": a.get("compaction_period"), "since": a.get("since"), "until": a.get("until"),
            "main_only": not a.get("include_subagents", True), "no_spills": not a.get("include_tool_outputs", True),
            "spill_lines": 3, "max": int(a.get("max_matches", 20)), "no_summaries": a.get("hide_summaries", True),
            "all": False, "width": int(a.get("width", 300))}


def call_tool(name: str, a: dict) -> str:
    if name == "search_transcript":
        sid = calling_session(a)
        return run_cli(ts.cmd_search, **search_args(a, [sid], None))
    if name == "read_timeline":
        sid = calling_session(a)
        start = int(a.get("from_seq", 1))
        end = int(a.get("to_seq") or start + 49)
        end = min(end, start + 149)
        return run_cli(ts.cmd_timeline, session=sid, from_seq=start, to_seq=end,
                       with_subagents=bool(a.get("with_subagents")), format="text",
                       no_summaries=a.get("hide_summaries", True), all=False, width=int(a.get("width", 600)))
    if name == "search_other_sessions":
        prefix = [a["session"]] if a.get("session") else None
        return run_cli(ts.cmd_search, **search_args(a, prefix, a.get("project")))
    raise ToolError(f"unknown tool {name!r}")


def handle(method: str, params: dict):
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion") or DEFAULT_PROTOCOL,
                "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO, "instructions": INSTRUCTIONS}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        try:
            text = call_tool(params.get("name"), params.get("arguments") or {})
            return {"content": [{"type": "text", "text": text}], "isError": False}
        except ToolError as e:
            return {"content": [{"type": "text", "text": str(e)}], "isError": True}
        except Exception:
            return {"content": [{"type": "text", "text": "transcript-tools failed:\n" + traceback.format_exc()}],
                    "isError": True}
    raise LookupError(method)


def send(msg: dict) -> None:
    sys.stdout.buffer.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def main() -> int:
    for raw in sys.stdin.buffer:
        if not raw.strip():
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        if not isinstance(msg, dict) or "id" not in msg:
            continue  # notifications (e.g. notifications/initialized) need no answer
        try:
            send({"jsonrpc": "2.0", "id": msg["id"], "result": handle(msg.get("method"), msg.get("params") or {})})
        except LookupError:
            send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "method not found"}})
        except Exception as e:
            send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": str(e)}})
    return 0


if __name__ == "__main__":
    sys.exit(main())
