# GitHub Copilot usage report

Copilot skill (`copilot-session-report/`) that measures Copilot CLI and VS Code sessions: active human time, cost in AI credits, outcomes. It produces HTML reports for senior management: one per month, or one per significant work session.

## Language
- Everything in the repo is in English: code, identifiers, CLI options, JSON keys, skill, tests, comments.
- Reports are always in English. No language option, no translation layer.
- Secret masking also detects French phrasings ("mot de passe … est"), because prompts may be written in French.

## Decisions approved by the user
- Goal: justify the Copilot budget. Scope: the user's own sessions only.
- The Python script computes every figure; Copilot only writes the text.
- Human time = interval between the end of a response and the next prompt, capped at 10 min, plus answers to the agent's requests. No double counting across parallel sessions. Agent time is separate.
- Cost = AI credits only (1 credit = $0.01). Unknown cost: "not available", never 0.
- Evidence: commits, PRs and declared status (done, partial, abandoned). Estimated saving = the user's own estimate, presented as an assumption.
- Single-session report: covers the whole session, even across months. Its context (need, stakes) and impact (value, who benefits) come from the user's answers, never inferred; Copilot asks only what the extract does not show.
- Content read by Copilot: filtered version (prompts, files, commands), secrets masked, no tool outputs.
- Target workstation: Windows, Python 3.9+, no dependencies.

## Status
- Calculations and rendering verified on simulated logs. NEVER tested on real logs.
- Sources read: `~/.copilot/session-state/*/events.jsonl` and `<VS Code User>/workspaceStorage/*/chatSessions/*.jsonl`. Internal formats, subject to change.
- VS Code and VS Code Insiders only: VSCodium is not supported.

## Next step
Run `list` on real logs, note "not available" costs and missing sessions, adapt the parsing, then compare a month's total with GitHub's usage report. The logs contain work prompts: inspect field names, not contents, and never modify them.

## Commits
- Follow Conventional Commits: `type(scope): description`, in English, imperative mood (`feat`, `fix`, `refactor`, `test`, `docs`, `chore`…).
- Mark breaking changes (CLI options, JSON keys, config keys) with `!` and a `BREAKING CHANGE:` footer.

## Commands (`py` or `python` on Windows, `python3` on Mac)
- Tests: `python3 tests/make_fixtures.py` then `python3 tests/check.py`
- Sessions: `python3 copilot-session-report/scripts/copilot_report.py list --month 2026-11`
- Largest sessions: `python3 copilot-session-report/scripts/copilot_report.py list --all --sort human`
