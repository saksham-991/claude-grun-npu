# Lossless state handoff

The local model has a 16K context. Instead of failing at the wall, the shim
compacts old context into a single Markdown file:

`~/claude-grun/handoff/state-handoff.md`

## Rules

- Every completed compaction **overwrites** the same file; there is never a
  second handoff file.
- The summary keeps, in terse `key: value` form: every number verbatim
  (versions, ports, PIDs, sizes, tokens, rates, dates, counts, hashes,
  thresholds), every conclusion with status (`DONE` / `FAILED` / `OPEN`),
  exact paths, commands, flags, error strings, and the next action.
- A verbatim guard re-appends any number, path, URL or hash from the dropped
  transcript that the summarizer lost, so nothing numeric disappears.
- If summarization fails, the file is written as a truncated fallback instead
  of losing the session.
- When a new session starts in the same working directory, the shim injects
  the handoff once, so Claude Code continues from the last state.

## Reset

```bash
rm ~/claude-grun/handoff/state-handoff.md
```

or start a session in a different directory (the handoff is scoped by
working directory).
