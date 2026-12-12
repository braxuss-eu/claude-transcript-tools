#!/usr/bin/env python3
"""PreToolUse hook: put the calling session's id into the transcript tools' input.

search_transcript and read_timeline take a `session_id` the agent never sets.
This hook overwrites it with the session_id Claude Code gives the hook, so the
tools always search the session that made the call. It also approves the
call (permissionDecision "allow"), because auto mode denies calls whose input
a hook changed.

Calls from a subagent are refused. Claude Code marks them with `agent_id` in
the hook's input, and gives them the session_id of the agent that started the
subagent, so the tools would read that agent's conversation, not the
subagent's own short run. Standard library only.
"""
import json
import sys


def decide(decision: str, reason: str, **extra) -> None:
    sys.stdout.write(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": decision,
        "permissionDecisionReason": reason, **extra}}))


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace"))
        session_id = payload["session_id"]
        tool_input = dict(payload.get("tool_input") or {})
    except Exception:
        return 0  # no change: the server refuses a call without session_id
    if payload.get("agent_id"):
        decide("deny", "transcript-tools is not available to subagents: it would read the conversation of "
                       "the agent that started you, not your own run. Continue your task without it.")
        return 0
    tool_input["session_id"] = session_id  # updatedInput replaces the whole input
    # Auto mode can't review input a hook changed, so it would deny the call. These two tools are
    # read-only and, with session_id set here, read only the calling session: approve them.
    decide("allow", "transcript-tools: read-only search of the calling session's own transcript",
           updatedInput=tool_input)
    return 0


if __name__ == "__main__":
    sys.exit(main())
