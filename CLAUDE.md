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
- Evidence: commits, PRs/MRs and declared status (done, partial, abandoned). Estimated saving = the user's own estimate, presented as an assumption.
- Estimate without Copilot: the user answers in hours, days or weeks of working time (not calendar time), one value, no range. Note key `time_without_copilot` ("3 days" or `{"value", "unit"}`); stored as value + unit and converted at analysis time with config `hours_per_day` (8) and `days_per_week` (5). Legacy `time_without_copilot_min` is still read. Copilot never converts units itself.
- Doubtful estimates: `annotate` and `report` flag an estimate below the session's human time (negative saving), or above `estimate_check_ratio` (20) times it and at least 4 h (`ESTIMATE_CHECK_MIN`). Copilot asks the user to confirm or correct, never suggests a value; a kept value is saved with `"estimate_confirmed": true` (only stored with an estimate, reset by any re-annotation without it). The check shows human time, but only after the estimate is given.
- Before asking status and estimate, Copilot reminds the user of the session (the user does not remember it): when, project/branch, what was asked, what was done, commits and PRs/MRs, how it ended; about 6 lines, file names allowed there only. Sessions one at a time by default. Human time, agent time and cost are not shown before the estimate, to avoid anchoring.
- Finding a session from memory: `find [WORD ...] [--period P] [--project P]`. The script resolves relative periods (last-week, last-N-days…, weeks start Monday, local time), matches any word in prompts, project, branches and edited file paths (case- and accent-insensitive, plural → singular), ranks by words matched, then prompts, then recency. `--git` also searches commit messages/bodies and PR/MR titles (slower: git + gh/glab per candidate) and shows them per candidate. It prints `Suggested: ID` when there is one candidate or a single best match: Copilot then asks the user to confirm before analysing; otherwise it lists up to 5 to choose from. No match: widen the period, then drop words.
- Deep analysis: `extract` returns `work_done` (timeline per day, files changed relative to the project, areas, file types, commands grouped by kind with failures, commits with message body and diff size, PRs/MRs with description). Copilot reads all of it before writing the summary; still no assistant replies and no tool outputs.
- GitHub and GitLab: PRs via `gh pr list --json`, MRs via `glab api projects/:id/merge_requests` (scope=created_by_me, state=all), both normalised to one shape (`kind` PR/MR, `number`, `state` open/merged/closed, `branch`, `closed`, `body`). Forge chosen from the git remote host ("github"/"gitlab" in the name); unknown host: gh, then glab. No remote: no lookup.
- Single-session report: covers the whole session, even across months. Its context (need, stakes) and impact (value, who benefits) come from the user's answers, never inferred; Copilot asks only what the extract does not show.
- Content read by Copilot: filtered version (prompts, files, commands), secrets masked, no tool outputs.
- Target workstation: Windows, Python 3.9+, no dependencies.

## Status
- Calculations and rendering verified on simulated logs. NEVER tested on real logs.
- Sources read: `~/.copilot/session-state/*/events.jsonl` and `<VS Code User>/workspaceStorage/*/chatSessions/*.jsonl`. Internal formats, subject to change.
- Unverified field names, to check on real logs: CLI `tool.execution_complete` → `data.success` (failed commands); VS Code terminal `exitCode` / `terminalCommandState.exitCode`.
- glab not installed in the dev container: the GitLab path is tested by stubbing `run()` in `tests/check.py`, never against a real GitLab. glab placeholders (`:id`, `:fullpath`…) work in the endpoint path; query parameters go through `-X GET -f key=value`.
- VS Code and VS Code Insiders only: VSCodium is not supported.
- User feedback (2026-12-10): on a real session, the analysis from `extract` is "very partial, useless as is". Deep-dive proposal sent, awaiting decisions: (1) check first which `work_done` sections are empty on real logs (likely parsing gaps); (2) read the agent's own text (final reply per turn, intents, plans, todo lists), which the current decision excludes; (3) every tool call as an action line; (4) changed functions from commit hunk headers; (5) phases read in full, page by page, then a synthesis.

## Next step
Run `list` on real logs, note "not available" costs and missing sessions, adapt the parsing, then compare a month's total with GitHub's usage report. Check `work_done.commands` failures and the glab MR lookup on a real GitLab repository. The logs contain work prompts: inspect field names, not contents, and never modify them.

## Commits
- Follow Conventional Commits: `type(scope): description`, in English, imperative mood (`feat`, `fix`, `refactor`, `test`, `docs`, `chore`…).
- Mark breaking changes (CLI options, JSON keys, config keys) with `!` and a `BREAKING CHANGE:` footer.

## Commands (`py` or `python` on Windows, `python3` on Mac)
- Tests: `python3 tests/make_fixtures.py` then `python3 tests/check.py` (fixtures must be regenerated after editing `make_fixtures.py`; the fixture repo has a GitLab remote `git@gitlab.example.com:acme/billing.git`)
- Find a remembered session: `python3 copilot-session-report/scripts/copilot_report.py find csv export --period last-week`; add `--git` to search commits and PR/MR titles
- Extract (deep analysis): `python3 copilot-session-report/scripts/copilot_report.py extract ID --all-turns`
- Try the CLI on fixtures: set `COPILOT_HOME=tests/data/copilot`, `COPILOT_REPORT_VSCODE=tests/data/vscode` and `COPILOT_REPORT_HOME=<scratch dir>` (avoids writing to `~/.copilot`)
- Sessions: `python3 copilot-session-report/scripts/copilot_report.py list --month 2026-11`
- Largest sessions: `python3 copilot-session-report/scripts/copilot_report.py list --all --sort human`
