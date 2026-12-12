#!/usr/bin/env python3
"""PreToolUse hook: put the calling session's id into the transcript tools' input.

search_transcript and read_timeline take a `session_id` the agent never sets.
This hook overwrites it with the session_id Claude Code gives the hook, so the
tools always search the session that made the call. It also approves the
call (permissionDecision "allow"), because auto mode denies calls whose input
a hook changed. Standard library only.
"""
import json
import sys


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8", errors="replace"))
        session_id = payload["session_id"]
        tool_input = dict(payload.get("tool_input") or {})
    except Exception:
        return 0  # no change: the server refuses a call without session_id
    tool_input["session_id"] = session_id  # updatedInput replaces the whole input
    # Auto mode can't review input a hook changed, so it would deny the call. These two tools are
    # read-only and, with session_id set here, read only the calling session: approve them.
    out = {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "allow",
        "permissionDecisionReason": "transcript-tools: read-only search of the calling session's own transcript",
        "updatedInput": tool_input}}
    sys.stdout.write(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
