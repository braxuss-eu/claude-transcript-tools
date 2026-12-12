# transcript-tools: a Claude Code plugin

Lets Claude search the current session's conversation as Claude Code saved it, including everything before any compaction, as one timeline that shows the original messages rather than compaction summaries. Also keeps a small per-session catalog of transcript files, with a log of what was observed about them, because Claude Code's transcript storage isn't documented. Python 3 standard library only. Nothing modifies the transcripts or copies their text.

| Part | Runs | Does |
|---|---|---|
| MCP server `transcript_mcp.py` | started by Claude Code | Tools for Claude: `search_transcript` and `read_timeline`, on the current session only. |
| Hooks `transcript_index.py` | on session start, each prompt, stop, compaction, subagent stop, session end | Keeps the per-session catalog and `sessions.md`. No message text. |
| Hook `fill_session.py` | before each `search_transcript` / `read_timeline` call | Puts the calling session's id into the call and approves it. Refuses calls from subagents. |
| `transcript_search.py` | by hand, and used by the MCP server | Rebuilds a session's timeline from the raw transcripts on demand, prints what was asked, keeps nothing. |

> **Warning: permissions and the session hook.** The plugin's PreToolUse hook does two things for `search_transcript` and `read_timeline`: it sets which session they read (the calling one), and it approves the call without asking, in every permission mode (default, plan, accept edits and auto), not only in auto mode. You are not asked before these two tools run. Both tools are read-only and the hook limits them to the calling session's own transcript. If that hook is disabled, nothing sets the session: the tools refuse calls without one, but an agent that passes another session's full id itself would read that session, so it could read other conversations on this machine. The plugin has no tool for other sessions; only the command-line `transcript_search.py`, run by hand, reads them.

## Install

Requires Claude Code and `python3` on the PATH. On Windows, the python.org and Microsoft Store installers both provide `python3`.

The plugin is installed from a marketplace. The repository root, two folders above this README (the folder that contains `.claude-plugin/marketplace.json`), is a local marketplace named `transcript-tools-local`.

1. Add the marketplace, giving the path of the repository root:
   ```
   claude plugin marketplace add C:/path/to/claude-transcript-tools
   ```
2. Install the plugin from it:
   ```
   claude plugin install transcript-tools@transcript-tools-local
   ```
3. Start a new session, or run `/reload-plugins` in an open one.

The same can be done inside a session: `/plugin marketplace add C:/path/to/claude-transcript-tools`, then install `transcript-tools` from the `/plugin` menu. A plugin installed at user scope is available in the terminal, the desktop app and the VS Code extension.

If you previously added `transcript_index.py` hooks to `~/.claude/settings.json` by hand, remove them, or every hook will run twice.

Optional: catalog the sessions already on disk. Otherwise a session is added the first time a hook runs in it.
```
python3 <plugin folder>/scripts/transcript_index.py --scan
```

To remove it: `claude plugin uninstall transcript-tools`. The index in `~/.claude/transcript-index/` is left in place; delete that folder too if you want nothing left behind.

## How a transcript is organized (observed in Claude Code 2.1.339 to 2.1.345, not documented)

- **One file per session, only ever appended to.** Each session writes `~/.claude/projects/<project>/<session>.jsonl`, one JSON object per line.
- **Most lines are noise.** Lines without a `uuid` (API requests, titles, snapshots and so on) aren't part of the conversation.
- **The conversation is a linked list.** Every entry (prompt, response block, tool call, tool result, attachment) has its own `uuid`, and its `parentUuid` is the entry before it. One model response becomes several entries: thinking, text, each tool call.
- **Compaction starts a new list without deleting the old one.** It appends a `system`/`compact_boundary` entry with `parentUuid: null` and `logicalParentUuid` pointing at the last message before the compaction. Then comes the summary, marked `isCompactSummary: true`, and the conversation continues from it.
- **Parallel tool calls branch the list slightly.** Two entries share a parent: the next tool call and a tool result.
- **A rewind or edited prompt leaves a dead branch.** The new prompt points to an earlier message, and what followed the old one is no longer part of the conversation.
- **Subagents have their own transcripts,** at `<session>/subagents/agent-<id>.jsonl`. The `.meta.json` next to each names the `toolUseId` of the Agent call that started it.
- **Large tool outputs are stored separately,** in `<session>/tool-results/`. The tool result in the transcript only names that file.

### The timeline

`transcript_search.py` turns that into one conversation:

1. It walks back from the newest message, jumping across each compaction through `logicalParentUuid`, to find the current conversation.
2. It keeps entries in the order they were written (the real chronological order) and drops dead branches. Parallel tool calls stay in.
3. It numbers each entry with `seq`, and `epoch` says how many compactions came before it: 0 means before the first one.
4. Subagent entries are numbered within the subagent and attached to the Agent call that started them.
5. Large tool outputs are attached to their tool results.

## MCP tools

| Tool | Scope |
|---|---|
| `search_transcript` | Current session: regex search with context, filters by message kind, compaction period and time. Includes subagents and large tool outputs stored outside the transcript. Compaction summaries are ignored by default, so matches are original messages. Newest matches first, so a match limit keeps the most recent ones. |
| `read_timeline` | Current session, looking back from the newest message: by default the last `count` messages (default 50, at most 150), in chronological order. `before_seq` looks further back, skipping the most recent; `from_seq` reads forward from a point instead. `seq` numbers count from the start of the session; hidden entries use them too, so a footer gives how many were hidden and of what kind, how many messages were cut to `width`, whether the size limit stopped the read, and the `before_seq` / `from_seq` to continue with. |

### What the saved conversation holds

The tools read what Claude Code saved, which is not everything that was in Claude's context. The server's instructions and both tool descriptions say so, because an agent otherwise expects to find its whole context, and is misled when it doesn't:

- **Saved word for word:** the user's messages, the text of Claude's replies, tool calls and their results.
- **Added text first:** a user message can begin with text Claude Code added to it, such as `<system-reminder>` blocks, before the user's own words.
- **Answers as tool results:** some tools ask the user something, and the answer comes back as that tool's result, so some of what the user said is a `tool_result`, not a `user_prompt`.
- **Thinking is shortened:** Claude Code saves a shortened version, sometimes empty. Something Claude only thought, and never wrote in a reply or a tool call, may not be there at all.
- **Not there, or hidden:** the system prompt, tool definitions and other context given outside the messages.
- **Compaction summaries** are hidden by default, so the original messages are shown instead.

### Subagents

Subagents can't use these tools. Claude Code gives a subagent's tool calls the `session_id` of the agent that started it, so the tools would read that agent's whole conversation instead of the subagent's own short run, which is already in its context. That reading is rarely what a subagent needs, and it can distract it from its task. The hook recognizes a subagent's call by the `agent_id` Claude Code adds to the hook's input, and refuses it with a reason; the server's instructions also say so, so subagents don't try.

The main agent, on the other hand, can use these tools to see what its subagents did. A subagent's report holds only what it chose to say, but its whole run is saved: every tool call, with its input and result, and the text it wrote. Reading it lets the agent check a report, see how a subagent reached a result, or find out why it failed or stopped. Each run appears as a block under the Agent call that started it, numbered `a1`, `a2`, … within the run. `search_transcript` includes these blocks by default, and `read_timeline` shows them with `with_subagents`, read from the `seq` of the Agent call. A subagent's thinking is saved shortened, like the main agent's.

### How the tools know the current session

`search_transcript` and `read_timeline` take a `session_id` argument that Claude never sets; their schema says so. The plugin's PreToolUse hook (`fill_session.py`) runs before each call to these two tools, reads the `session_id` Claude Code gives every hook (the session making that call), and returns it in `updatedInput`, overwriting anything the agent wrote. The server then reads only that session. If the hook didn't run, the call has no `session_id` and the server refuses it. The server also accepts only a full session id and matches it exactly, never as a prefix. So, while the hook runs, these tools read only the calling session, even when one process or MCP connection serves several.

Auto mode reviews a tool call before hooks run and won't approve a call whose input a hook then changed, so the hook also returns `permissionDecision: "allow"` for these two tools. Without it they would be denied in auto mode unless you had approved them in manual mode first.

Auto mode reviews all the tool calls of one response together, so when the hook changes one of them, the review of the others no longer holds and they fail, to be sent again. The descriptions of `search_transcript` and `read_timeline` therefore ask Claude to call them in a response of their own.

## Searching

```
python3 transcript_search.py search PATTERN [options]
  -F                 literal string instead of a regex
  -i                 ignore case
  -C N / -B N / -A N context, counted in messages (default 2)
  --session ID       session id or prefix (repeatable); default: all sessions
  --project TEXT     only projects whose folder name contains TEXT
  --kind K1,K2       only match these kinds (user_prompt, assistant_text, tool_use, tool_result, ...)
  --epoch N          only match in this compaction period (0 = before the first compaction)
  --since/--until    timestamp prefixes, e.g. YYYY-MM-DD or YYYY-MM-DDTHH
  --main-only        skip subagent transcripts
  --no-spills        skip large tool outputs stored separately
  --no-summaries     hide compaction summaries (match and context use only the original text)
  --all              also show attachments and meta entries
  --width N          max characters per message (0 = full)
  --max N            show only the N most recent matching messages
```

Matches are listed newest first; within each, the context reads in normal order.

Each hit is shown in its place in the timeline:

```
━━ session 0b7c2e4a-…  Add CSV export  [c--src-example-app]
── main · seq 41–45 · before compaction 1
      41 e0 09:12:03 assistant_text           The export endpoint now streams rows instead of building the whole file…
 ▶    43 e0 09:14:27 user_prompt              …keep the same «delimiter» as the import screen…
```

- **Matches:** marked with `▶`, and the matching text with `«…»`. A long message is cut to a window around the match; `[-A/+B chars]` says how much was left out before and after it.
- **The header** says whether the hit is in the main conversation or in a subagent (with the main `seq` of the Agent call that started it, and how to read it with `timeline`), and which compaction period it's in.
- **Rows** give `seq`, compaction period (`e0` = before the first compaction), time in UTC, kind and text. Rows inside a subagent are numbered within it (`a1`, `a2`, …), so they can't be mistaken for main `seq` numbers.
- **Matches inside a large tool output** appear under the tool result that produced it, with the file name and line number.

## The whole timeline

```
python3 transcript_search.py timeline SESSION [--from N [--to M] | --before N] [--count N] [--with-subagents] [--no-summaries] [--all] [--width N]
python3 transcript_search.py timeline SESSION --format jsonl > timeline.jsonl
```

By default it prints the whole session. `--before N` reads backward instead: the `--count` shown messages (default 50) before seq N, or before the end with `--before 0` (or less). In text format, a message longer than `--width` ends with `… [+N chars]`, and a last line sums up what was shown, hidden and cut, and where to continue in either direction.

`--format jsonl` writes the cleaned-up conversation as one JSON object per message, with full text: `seq`, `epoch`, `timestamp`, `kind`, `tool`, `tool_use_id`, `agent_id`, `branch`, `uuid`, `file`, `line`, `spills`, `text`. It has no dead branches and no noise lines. Redirect it to a file if you want to work on it, and delete the file when you're done; nothing else keeps a copy.

`python3 transcript_search.py sessions [--project TEXT]` lists sessions.

## The catalog: `~/.claude/transcript-index/`

The catalog records which files belong to each session, the session's name and project, and what has been observed about its files over time. It never reads message content: it looks at file sizes, a fingerprint of each file's first 4 KB, and, in newly added bytes only, the lines that carry the session's title or working directory.

| File | Contents |
|---|---|
| `sessions.md` | Every session grouped by project (working directory), newest first: last activity, name, session id, status. Regenerated whenever it would change; edits are overwritten. |
| `sessions/<session>.json` | Current state of one session: `session_id`, `name`, `custom_title`, `ai_title`, `project_dir`, `cwd`, `last_activity`, `current_path` (the transcript path the hooks last reported), `gone_since` (set when all its files have disappeared), and `files[]`. |
| `sessions/<session>.events.jsonl` | Append-only log of what was observed for that session, one event per line with a timestamp. |
| `errors.log` | Failures of the indexer itself. |

Each entry in `files[]` has `path`, `role` (`main`, `subagent` or `tool_result`), `status` (`ok` or `missing`), `size`, `head_len` + `head_sha1` (the fingerprint of the first 4 KB, used to detect replacement), and for main transcripts `scanned_to` (how far it has been scanned for title and cwd lines).

### Session names

Claude Code writes `ai-title` entries (`aiTitle`) into the transcript, and the generated title can change during a session. Renaming a session appends a `custom-title` entry (`customTitle`), plus an `agent-name` entry with the same value. A custom title takes priority over the generated one: `name` is the latest custom title if there is one, otherwise the latest generated title. Any other entry type ending in `title` is treated as a custom title. Each change is logged as `name_changed`, with `source` `ai` or `custom`.

`--scan` only treats files named `<uuid>.jsonl` as transcripts, so files with any other name, such as manual copies, are skipped. Files reported by hooks are recorded whatever their name.

### When it runs

| Trigger | Work |
|---|---|
| UserPromptSubmit, Stop, PreCompact, SubagentStop, SessionEnd | Checks the current session only. |
| SessionStart | Checks the current session, then every other known session, then prunes. |
| `--scan` | Adds sessions found on disk that aren't in the catalog, then checks every known session. |
| `--prune DAYS` | Deletes the state and events of sessions gone for more than DAYS days. |

### Safe to run as a hook

`transcript_index.py` is built to run on every hook event without getting in the way:

- **Never blocks Claude:** it always exits with code 0 and never writes to stdout. Errors go to `errors.log`.
- **Never collides with itself:** a lock file serializes runs, treated as stale after 30 s. If the lock is busy, the run exits and the next one catches up.
- **Cheap:** a run checks file sizes, reads the first 4 KB of each file, and scans only the bytes added since the last run, parsing just the lines that carry a title or the working directory.

### Pruning

When all of a session's files have disappeared, which is what Claude Code's own cleanup does after `cleanupPeriodDays`, the session is marked with `gone_since` and a `session_gone` event. Its records are kept for `TRANSCRIPT_INDEX_KEEP_DAYS` days (default 30) and then deleted at the next SessionStart. Run `--prune DAYS` to do the same by hand.

### Events

| Event | Meaning |
|---|---|
| `file_found` | A file that already existed when the session was first catalogued. |
| `file_created` | A new file appeared for a session already in the catalog: a subagent transcript, a stored tool output, or a new main transcript. |
| `file_switched` | A hook reported a different `transcript_path` for the session. Both paths are recorded. |
| `file_shrunk` | A file got smaller. Content may have been lost. |
| `file_replaced` | A file's first 4 KB changed. It was rewritten, not appended to. |
| `file_missing` | A file of the session disappeared. |
| `file_reappeared` | A missing file is back. |
| `session_gone` | All of the session's files have disappeared. |
| `session_back` | A file of a gone session reappeared. |
| `name_changed` | The session's name changed (`old`, `new`, and `source`: `ai` or `custom`). |
| `session_id_mismatch` | A hook's `session_id` differs from the `sessionId` inside its transcript. |

A file growing is normal, so it isn't logged. Each change is logged once: after an event, the new size and fingerprint become the reference.

### Environment variables

| Variable | Default | Used by |
|---|---|---|
| `TRANSCRIPT_INDEX_DIR` | `~/.claude/transcript-index` | both tools |
| `CLAUDE_PROJECTS_DIR` | `~/.claude/projects` | both tools |
| `TRANSCRIPT_INDEX_KEEP_DAYS` | `30` | `transcript_index.py` |

## License

Apache License 2.0. See [LICENSE](../../LICENSE).
