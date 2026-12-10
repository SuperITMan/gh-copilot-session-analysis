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
- Deep dive (approved 2026-12-10, replaces "no assistant replies"): Copilot analyses every session with `deep-dive ID` (overview: phases, agent activity, final state, `work_done`) then `deep-dive ID --phase N` for every phase in order, with a private note per phase, a cross-check, then a synthesis. Phases cut at pauses > 1 h (`PHASE_GAP`), day changes and every 20 prompts (`PHASE_TURNS`). Per prompt: full prompt (4000 chars), agent intents, action lines (reads/searches grouped, edits with +/− lines, runs with ok/failed, delegations), last plans/todo lists, final reply (3000 chars), failed commands; per phase the commits with functions changed (hunk headers of `git show -U0`). Final state: last test/build/lint status, edited files still uncommitted now, last prompt and reply. Agent replies are claims: "tests pass" only counts with a recorded ok run after the last edit, a commit or a merged PR.
- `extract` stays as the quick view (`work_done` + prompts, files, commands, agent intents and last reply per prompt, 600 chars).
- `doctor`: field names, types, counts and parsing coverage per source, never values (keys not matching `SAFE_KEY` become `<other key>`). The user can share it to fix the parsing.
- GitHub and GitLab: PRs via `gh pr list --json` (with `headRefOid`, `mergeCommit`), MRs via `glab api "projects/:id/merge_requests?scope=created_by_me&state=all&per_page=100&order_by=created_at"` (query string in the endpoint: `-f` on a GET was not reliable across glab versions), both normalised to one shape (`kind` PR/MR, `number`, `state` open/merged/closed, `branch`, `created`, `closed`, `body`, `shas`). Forge chosen from the git remote host ("github"/"gitlab" in the name, or config `gitlab_hosts` for self-hosted GitLab); unknown host: gh, then glab. No remote: no lookup.
- A session's repositories = its folder's repo plus the repos of every edited file (VS Code workspaces can be a parent folder of several repos). Commits and PRs/MRs are searched in all of them.
- A PR/MR is linked to a session (`match` / `linked_because`) when it contains one of its commits (sha, merge or squash sha), was opened during it (created between start − 5 min and end + 30 min), or uses one of its branches (from commits, the CLI context, or commands: `git checkout -b`, `git switch -c`, `git push -u`, `glab mr create -s`, `gh pr create --head`). Before 2026-12-10 only the branch was used: MRs whose branch was deleted after merge, and all VS Code sessions (no branch), were missed. User reported "glab is never used".
- `check-reviews [ID | --month]` prints per session its repos, remote host, forge, the tool tried and its error (stderr first line, kept in `RUN_ERRORS`).
- Single-session report: up to 2–3 A4 pages. Optional note fields `steps`, `deliverables`, `next_steps` (lists, ≤ 15 items) and `verification`, `challenges`, `outcome` (texts), on top of `context`/`impact`; rendered as sections, plus a phase timeline table (script) and up to 20 commits with why each PR/MR is linked. Monthly cards show `impact` and up to 5 `deliverables`. Checked with Playwright: a full description prints on 2 A4 pages.
- Single-session report: covers the whole session, even across months. Its context (need, stakes) and impact (value, who benefits) come from the user's answers, never inferred; Copilot asks only what the extract does not show.
- Content read by Copilot: prompts, the agent's own text (replies, intents, plans, todo lists, delegated task descriptions), tool calls (name, target, size, success), files, commands, commit messages; all secrets masked. Tool outputs are never read, only their success status.
- Sources used by the user: VS Code and Copilot CLI, both.
- Target workstation: Windows, Python 3.9+, no dependencies.

## Status
- Calculations and rendering verified on simulated logs. NEVER tested on real logs.
- Sources read: `~/.copilot/session-state/*/events.jsonl` and `<VS Code User>/workspaceStorage/*/chatSessions/*.jsonl`. Internal formats, subject to change.
- Unverified field names, to check on real logs with `doctor`: CLI `tool.execution_complete` → `data.success`; CLI `assistant.message` → `data.content`; CLI tool names and arguments (`report_intent`/`intent`, `update_todo`/`todos`, `view`, `grep`/`pattern`, `task`, `exit_plan_mode`); VS Code response parts (markdown `value`/`content`, `toolInvocationSerialized` with `toolId`, `pastTenseMessage`, `invocationMessage`), `result.metadata.toolCallRounds[].response` and `.toolCalls[].name/arguments` (JSON text), terminal `exitCode` / `terminalCommandState.exitCode`. Tool names are mapped to verbs by regex (`TOOL_VERBS`).
- glab not installed in the dev container: the GitLab path is tested by stubbing `run()` in `tests/check.py`, never against a real GitLab. glab placeholders (`:id`, `:fullpath`…) work in the endpoint path; query parameters go through `-X GET -f key=value`.
- VS Code and VS Code Insiders only: VSCodium is not supported.
- User feedback (2026-12-10): on a real session, `extract` was "very partial, useless as is". Answer: `deep-dive` and `doctor` (see decisions). Not yet tried on real logs.

## Next step
Have the user run `doctor` and share its output, fix the parsing gaps it shows (coverage near zero for actions or replies), then run `list` on real logs, note "not available" costs and missing sessions, adapt the parsing, then compare a month's total with GitHub's usage report. Check `work_done.commands` failures and the glab MR lookup on a real GitLab repository. The logs contain work prompts: inspect field names, not contents, and never modify them.

## Commits
- Follow Conventional Commits: `type(scope): description`, in English, imperative mood (`feat`, `fix`, `refactor`, `test`, `docs`, `chore`…).
- Mark breaking changes (CLI options, JSON keys, config keys) with `!` and a `BREAKING CHANGE:` footer.

## Commands (`py` or `python` on Windows, `python3` on Mac)
- Tests: `python3 tests/make_fixtures.py` then `python3 tests/check.py` (fixtures must be regenerated after editing `make_fixtures.py`; the fixture repo has a GitLab remote `git@gitlab.example.com:acme/billing.git`)
- Find a remembered session: `python3 copilot-session-report/scripts/copilot_report.py find csv export --period last-week`; add `--git` to search commits and PR/MR titles
- Deep dive: `python3 copilot-session-report/scripts/copilot_report.py deep-dive ID` then `... deep-dive ID --phase N`
- Why PRs/MRs are (not) found: `python3 copilot-session-report/scripts/copilot_report.py check-reviews ID` (or `--month YYYY-MM`)
- Log structure, no content: `python3 copilot-session-report/scripts/copilot_report.py doctor`
- Extract (quick view): `python3 copilot-session-report/scripts/copilot_report.py extract ID --all-turns`
- Try the CLI on fixtures: set `COPILOT_HOME=tests/data/copilot`, `COPILOT_REPORT_VSCODE=tests/data/vscode` and `COPILOT_REPORT_HOME=<scratch dir>` (avoids writing to `~/.copilot`)
- Sessions: `python3 copilot-session-report/scripts/copilot_report.py list --month 2026-11`
- Largest sessions: `python3 copilot-session-report/scripts/copilot_report.py list --all --sort human`
