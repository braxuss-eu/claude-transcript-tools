# claude-transcript-tools

A local Claude Code plugin marketplace with one plugin, **transcript-tools**. The plugin lets Claude search the current session's conversation as Claude Code saved it, including everything before any compaction, as one timeline that shows the original messages rather than compaction summaries. It also keeps a small per-session catalog of transcript files.

> **Warning:** the plugin's hook approves its two current-session tools without asking, in every permission mode, not only auto mode, and sets which session they read. If that hook is disabled, an agent could read other conversations on this machine. See the plugin README.

## Install

Requires Claude Code and `python3` on the PATH.

```
claude plugin marketplace add <path of this folder>
claude plugin install transcript-tools@transcript-tools-local
```

Then start a new session, or run `/reload-plugins`.

Full documentation: [plugins/transcript-tools/README.md](plugins/transcript-tools/README.md).

## License

Apache License 2.0. See [LICENSE](LICENSE).
