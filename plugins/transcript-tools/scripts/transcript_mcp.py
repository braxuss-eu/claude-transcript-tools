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
import re
import sys
import traceback
from pathlib import Path

sys.dont_write_bytecode = True  # keep the plugin folder clean
sys.path.insert(0, str(Path(__file__).resolve().parent))
import transcript_search as ts  # noqa: E402

SERVER_INFO = {"name": "transcript-tools", "version": "0.4.1"}
DEFAULT_PROTOCOL = "2025-06-18"
MAX_CHARS = 60000

INSTRUCTIONS = (
    "These tools read the current session's conversation as Claude Code saved it on disk, including "
    "everything before any compaction, as one timeline. Use search_transcript or read_timeline when you "
    "need something from earlier in this session that is no longer in your context (an exact earlier "
    "message, decision, error, command or tool output), instead of saying you can't remember.\n"
    "They also show what your subagents did. A subagent's report is only what it chose to tell you, but "
    "its whole run is saved: every tool call it made, with its input and result, and the text it wrote. "
    "Read it to check a report, to see how a subagent reached a result, or to find out why it failed or "
    "stopped. Each run is a block under the Agent call that started it, numbered a1, a2, ... within the "
    "run: search_transcript includes these blocks by default, and read_timeline shows them with "
    "with_subagents, from the seq of the Agent call. A subagent's thinking is saved shortened, like yours.\n"
    "The saved conversation is not the same as what was in your context:\n"
    "- Saved word for word: the user's messages, the text of your replies, your tool calls and their "
    "results.\n"
    "- A user message can begin with text Claude Code added to it, such as <system-reminder> blocks, "
    "before the user's own words.\n"
    "- Some tools ask the user something, and the user's answer comes back as that tool's result. So some "
    "of what the user said is a tool_result, not a user_prompt.\n"
    "- Your thinking is saved shortened, sometimes empty: it is not what you actually reasoned. Something "
    "you only thought, and never wrote in a reply or a tool call, may not be there at all. If you can't "
    "find something you remember writing, you may only have thought it: look at the nearest thinking "
    "entry, which holds a shortened version.\n"
    "- Your system prompt, tool definitions and other context Claude Code gave you outside the messages "
    "are not in it, or are hidden by these tools.\n"
    "- Compaction summaries are hidden by default, so you read the original messages instead.\n"
    "Both tools cover only the current session; they can't read other sessions.\n"
    "Subagents can't use these tools: calls from a subagent are refused."
)

# Kinds a search can match. attachment and meta are left out: both tools always hide them.
KINDS = ["user_prompt", "assistant_text", "thinking", "tool_use", "tool_result", "command",
         "compact_summary", "system"]

# What a row of output means, for both tools.
ROWS_NOTE = ("Each row: seq, compaction period (e0 = before the first compaction, eN = after compaction N), "
             "time in UTC, kind (with the tool's name), text. ")

# What the saved conversation holds, for both tools: an agent otherwise expects its own full context.
RECORD_NOTE = ("It reads the conversation as saved, not your context: messages, your replies, tool calls and "
               "results are word for word, but thinking is saved shortened and may not match what you "
               "reasoned, a user message can start with text Claude Code added (<system-reminder>), and your "
               "system prompt is not there. ")

SEARCH_PROPS = {
    "pattern": {"type": "string", "description": "Regular expression (Python syntax) to search for."},
    "fixed_string": {"type": "boolean", "default": False, "description": "Treat pattern as a literal string."},
    "ignore_case": {"type": "boolean", "default": True},
    "context": {"type": "integer", "default": 2,
                "description": "Messages of context before and after each match (0 or more)."},
    "kinds": {"type": "array", "items": {"type": "string", "enum": KINDS},
              "description": "Only match messages of these kinds. compact_summary needs hide_summaries false. "
                             "user_prompt is what the user typed; the user's answers to tools that ask them "
                             "something are tool_result, so include both to find what the user said."},
    "compaction_period": {"type": "integer",
                          "description": "Only match in this period: 0 = before the first compaction, "
                                         "N = after compaction N."},
    "since": {"type": "string",
              "description": "Only messages from this time on: ISO timestamp prefix in UTC, e.g. YYYY-MM-DD or "
                             "YYYY-MM-DDTHH:MM."},
    "until": {"type": "string",
              "description": "Only messages up to this time: ISO timestamp prefix in UTC, inclusive of the whole "
                             "prefix (YYYY-MM-DD includes that entire day)."},
    "include_subagents": {"type": "boolean", "default": True, "description": "Also search subagent transcripts."},
    "include_tool_outputs": {"type": "boolean", "default": True,
                             "description": "Also search large tool outputs stored outside the transcript."},
    "hide_summaries": {"type": "boolean", "default": True,
                       "description": "Ignore compaction summaries, so only original messages match."},
    "max_matches": {"type": "integer", "default": 20,
                    "description": "Show only the N most recent matching messages (1 or more). Matches close "
                                   "together share a block, and a block is shown whole, so a few more may appear."},
    "width": {"type": "integer", "default": 300,
              "description": "Max characters per message (0 = full). A long matching message is cut to a window "
                             "around the match, marked with how much was left out before and after it."},
}

SESSION_PROP = {"session_id": {
    "type": "string",
    "description": "Filled in automatically by the transcript-tools plugin with the current session. "
                   "Never set it yourself; leave it out of your call."}}

# The plugin's hook changes these calls' input. Auto mode then can't vouch for the other calls of the same
# response, so they fail and have to be sent again.
ALONE_NOTE = ("Call it in a response of its own, with no other tool calls: a hook fills in this call, and in "
              "auto mode that makes any calls sent alongside it fail.")

TOOLS = [
    {
        "name": "search_transcript",
        "description": "Search the current session's full transcript (all compaction periods, subagents and "
                       "stored tool outputs), newest matches first. " + RECORD_NOTE +
                       "Each match is shown in its place in the "
                       "timeline with context, marked with ▶ and its text with «…». " + ROWS_NOTE +
                       "To read around a match in the main conversation, use read_timeline with its seq: "
                       "from_seq to read it and what followed, or before_seq for what led to it (before_seq "
                       "excludes that seq itself; give seq + 1 to include the match). Matches inside a subagent "
                       "are numbered within it (a1, a2, …), not as main seqs: the block's header gives the "
                       "read_timeline call that shows them. To see what a subagent did, search for something from its "
                       "task or its report: the matches show its own tool calls and results. " + ALONE_NOTE,
        "inputSchema": {"type": "object", "properties": {**SEARCH_PROPS, **SESSION_PROP},
                        "required": ["pattern"]},
        "annotations": {"title": "Search this session", "readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "read_timeline",
        "description": "Read part of the current session as one timeline (no dead branches), in chronological "
                       "order. " + RECORD_NOTE +
                       "By default it reads backward from the newest message: the last "
                       "`count` messages. Give before_seq to look further back (skipping the most recent ones), "
                       "or from_seq to read forward from a point. seq numbers count from the start of the session, "
                       "and a-numbers from the start of their subagent; both have gaps, because hidden entries "
                       "(attachments, meta, empty thinking, compaction summaries) use numbers too. " + ROWS_NOTE +
                       "A footer gives what was hidden, how many messages were cut to "
                       "width, whether the size limit stopped the read, and the before_seq / from_seq to continue "
                       "with. " + ALONE_NOTE,
        "inputSchema": {"type": "object", "properties": {
            "before_seq": {"type": "integer",
                           "description": "Read the `count` messages before this seq, not including it. Default, "
                                          "or 0 or less: the end of the session. Not with from_seq."},
            "from_seq": {"type": "integer",
                         "description": "Read forward from this seq instead, including it. Not with before_seq."},
            "count": {"type": "integer", "default": 50,
                      "description": "Main-conversation messages to return, 1 to 150."},
            "with_subagents": {"type": "boolean", "default": False,
                               "description": "Also show each subagent's messages under the call that started it, "
                                              "numbered within the subagent (a1, a2, …): its tool calls, their "
                                              "results and its text, beyond the report it handed back. Use it "
                                              "with from_seq set to the seq of the Agent call. They don't count "
                                              "toward `count`, but do count toward the size limit."},
            "hide_summaries": {"type": "boolean", "default": True,
                               "description": "Hide compaction summaries. The line marking each compaction still "
                                              "shows."},
            "width": {"type": "integer", "default": 600, "description": "Max characters per message (0 = full)."},
            **SESSION_PROP,
        }},
        "annotations": {"title": "Read this session", "readOnlyHint": True, "openWorldHint": False},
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
    # A full id, matched exactly: a prefix would select every session that starts with it.
    if not isinstance(sid, str) or not ts.UUID_RE.match(sid):
        raise ToolError("session_id is not a full session id.")
    return sid


def int_arg(a: dict, key: str, default=None, minimum=None):
    """An integer argument, or a clear ToolError instead of a traceback when it isn't one.
    An explicit null means the default."""
    v = a.get(key)
    if v is None:
        v = default
    if v is None:
        return None
    if isinstance(v, bool):
        raise ToolError(f"{key} must be an integer.")
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ToolError(f"{key} must be an integer.") from None
    if minimum is not None and n < minimum:
        raise ToolError(f"{key} must be {minimum} or more.")
    return n


def run_cli(fn, **kw) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn(argparse.Namespace(**kw))
    out = buf.getvalue().strip() or "(no output)"
    if len(out) > MAX_CHARS:
        out = out[:MAX_CHARS] + f"\n[output cut at {MAX_CHARS} characters: lower max_matches, context or width]"
    return out


def search_args(a: dict, sid: str) -> dict:
    pattern = a.get("pattern")
    if not isinstance(pattern, str) or not pattern:
        raise ToolError("pattern must be a non-empty string.")
    if not a.get("fixed_string"):
        try:
            re.compile(pattern)
        except re.error as e:
            raise ToolError(f"pattern is not a valid regular expression: {e}. "
                            "Fix it, or set fixed_string to search for it literally.") from None
    return {"pattern": pattern, "fixed": bool(a.get("fixed_string")), "ignore_case": a.get("ignore_case", True),
            "context": int_arg(a, "context", 2, minimum=0), "before": None, "after": None, "session": [sid],
            "project": None, "kind": kinds_arg(a),
            "epoch": int_arg(a, "compaction_period"), "since": a.get("since"), "until": a.get("until"),
            "main_only": not a.get("include_subagents", True), "no_spills": not a.get("include_tool_outputs", True),
            "spill_lines": 3, "max": int_arg(a, "max_matches", 20, minimum=1),
            "no_summaries": a.get("hide_summaries", True), "all": False,
            "width": int_arg(a, "width", 300, minimum=0), "tool_names": True}


def kinds_arg(a: dict):
    """The kinds filter as a set, or a clear ToolError: an unknown kind would otherwise just match nothing."""
    kinds = a.get("kinds")
    if not kinds:
        return None
    if isinstance(kinds, str):
        kinds = [kinds]
    if not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds):
        raise ToolError("kinds must be a list of kind names.")
    unknown = [k for k in kinds if k not in KINDS]
    if unknown:
        raise ToolError(f"unknown kind(s): {', '.join(unknown)}. Valid kinds: {', '.join(KINDS)}.")
    if "compact_summary" in kinds and a.get("hide_summaries", True):
        raise ToolError("compact_summary needs hide_summaries set to false.")
    return set(kinds)


def call_tool(name: str, a: dict) -> str:
    if name == "search_transcript":
        sid = calling_session(a)
        return run_cli(ts.cmd_search, **search_args(a, sid))
    if name == "read_timeline":
        sid = calling_session(a)
        before, start = int_arg(a, "before_seq"), int_arg(a, "from_seq")
        if before is not None and start is not None:
            raise ToolError("Give before_seq or from_seq, not both.")
        count = int_arg(a, "count", 50)
        if not 1 <= count <= 150:
            raise ToolError("count must be from 1 to 150.")
        if start is None and (before is None or before <= 0):
            before = 10 ** 9  # the end of the session, as `--before 0` on the command line
        return run_cli(ts.cmd_timeline, session=sid, before_seq=before, from_seq=start, to_seq=10 ** 9,
                       count=count, max_chars=MAX_CHARS - 2000, tool_names=True,
                       with_subagents=bool(a.get("with_subagents")), format="text",
                       no_summaries=a.get("hide_summaries", True), all=False, width=int_arg(a, "width", 600, minimum=0))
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
