---
name: hcc-check
description: Run a two-phase hc-commander delta check across live terminals and present actionable decisions first. Use for periodic check-ins or when resuming orchestration.
---

# hcc-check

Run `hcc check` to summarize changes since the last committed cursor without wasting LLM tokens when nothing changed.

## Steps

1. Run `hcc check --json`.
   - If `skipped_llm` is `true`, report the overview concisely and stop.
   - If `items` contains `decision` entries, list them first with terminal key, summary, human-facing `recommendation`, and any verbatim `reply_prompt` for the agent.
2. When the user approves a reply or action, send it with `hcc send <target> --text "<reply>" --if idle --json` (or `hcc decision act <id> --action accept|reply|resolve` for sticky decisions).
3. Use `hcc check --dry-run --no-advance --json` to preview candidates and policy fragments without invoking an LLM.
