import json, os, sys
from pathlib import Path
HERE = Path(__file__).resolve().parent
from datetime import datetime, timezone
os.environ.update(COPILOT_HOME=str(HERE/"data/copilot"), COPILOT_REPORT_VSCODE=str(HERE/"data/vscode"))
sys.path.insert(0, str(HERE.parent/"copilot-session-report/scripts"))
import copilot_report as c
cfg, notes = c.load_config(), c.load_notes()
_, _, nov = c.month_period("2026-11"); _, _, dec = c.month_period("2026-12")
S = c.load_sessions()
r = c.analyse(S, notes, cfg, nov, c.Repos()); f = {x["s"].id[:4]: x for x in r["cards"]}
d = c.analyse(S, notes, cfg, dec, c.Repos())
ok = True
def v(name, a, b):
    global ok
    good = a == b or (isinstance(a, float) and b is not None and abs(a-b) < 1e-6); ok &= good
    print("OK  " if good else "FAIL", name, a, "" if good else f"expected {b}")
v("sessions", sorted(f), ["aaaa","bbbb","cccc","dddd","eeee"])
v("all sessions", len(S), 6)
for k, h, a, cr in (("aaaa",20,17,100),("bbbb",10,2,70),("cccc",11,5,15),("dddd",1,2,None),("eeee",0,4,10)):
    v(k+" human", float(f[k]["human"]), h); v(k+" agent", float(f[k]["agent"]), a); v(k+" credits", f[k]["credits"], cr)
# A counts 10:02→10:12 and 10:17→10:22; B counts 10:10→10:20: union = 20 min instead of 25
v("total human without double counting", r["total"]["human"], 20+10-5+11+1.0)
v("total credits", r["total"]["credits"], 195.0); v("no credits", r["total"]["no_credits"], 1)
v("commits", [x["title"] for x in f["aaaa"]["commits"]], ["Add CSV export"])
v("december", (len(d["cards"]), d["total"]["credits"], d["total"]["human"]), (1, 5.0, 10.0))
v("Windows project", f["cccc"]["s"].project, "Client portal")
v("file", f["cccc"]["s"].turns[0]["files"], ["/c:/projects/page.tsx"])
# Single-session report: the whole session, across months. E: 0 then 10 min capped pause; 10 + 5 credits
e = next(s for s in S if s.id.startswith("eeee"))
w = c.analyse([e], notes, cfg, c.session_period(e), c.Repos())["cards"][0]
v("whole session human", float(w["human"]), 10.0); v("whole session credits", w["credits"], 15.0)
a = next(s for s in S if s.id.startswith("aaaa"))
w = c.analyse([a], {"sessions": {a.id: {"status": "done", "title": "CSV export", "summary": "Done.", "context": "Needed <now>",
                                        "impact": "Saves a day a month", "time_without_copilot_min": 200}}, "months": {}},
              cfg, c.session_period(a), c.Repos())["cards"][0]
v("whole session gain", w["gain"], 180.0); v("whole session commits", len(w["commits"]), 1)
h = c.render_session(w, cfg, False)
v("session report", all(x in h for x in ("Needed &lt;now&gt;", "Saves a day a month", "Value delivered", "+3 h 00 min", "1 file changed")), True)
# GitLab: merge requests read with glab, as GitHub pull requests are with gh
v("forges", [c.forge_of(u) for u in ("git@gitlab.example.com:a/b.git", "https://github.com/a/b", "ssh://git@code.acme.be:22/a/b")],
  ["gitlab", "github", None])
v("self-hosted GitLab", c.forge_of("https://code.acme.be/a/b.git", ["Code.acme.be"]), "gitlab")
x = c.Session("x", "test"); x.add_turn(datetime(2026, 11, 1, tzinfo=timezone.utc), "")
x.turns[0]["commands"] = ["git checkout -b feature/a && git push -u origin feature/a", "glab mr create -s fix/b --fill", "git branch -a"]
v("branches from commands", sorted(c.command_branches(x)), ["feature/a", "fix/b"])
real_run, calls = c.run, []
head = real_run(["git", "rev-parse", "feature/export~1"], str(HERE/"data/billing")).strip()
mr = lambda iid, branch, created, **k: {"iid": iid, "title": f"MR {iid}", "web_url": f"https://gitlab.example.com/acme/billing/-/merge_requests/{iid}",
                                         "state": "opened", "source_branch": branch, "created_at": created, **k}
def fake_run(cmd, folder):
    if cmd[0] in ("gh", "glab"):
        calls.append(cmd[0])
        return json.dumps([
            {**mr(7, "feature/export", "2026-11-09T09:45:00.000Z"), "title": "CSV export", "state": "merged",
             "merged_at": "2026-11-10T10:00:00.000Z", "description": "token=abc123"},
            mr(8, "hotfix/typo", "2026-11-10T10:20:00.000Z"),                 # opened during the session, other branch
            mr(9, "renamed-later", "2026-11-20T08:00:00.000Z", squash_commit_sha=head),   # contains the session's commit
            mr(10, "old-work", "2026-10-01T08:00:00.000Z")]) if cmd[0] == "glab" else None   # unrelated
    return real_run(cmd, folder)
c.run = fake_run
repos = c.Repos(); commits = repos.commits(a); prs = repos.pull_requests(a, commits)
v("glab only", calls, ["glab"])
v("merge requests linked", [(c.review_ref(p), p["match"]) for p in prs],
  [("MR !7", "same branch"), ("MR !8", "opened during the session"), ("MR !9", "contains a commit of the session")])
prs = prs[:1]
wd = c.work_done(a, commits, prs)
v("commit size", (wd["commits_total"]["files"], wd["commits_total"]["insertions"]), (1, 3))
v("commit body masked", wd["commits"][0]["body"], "Invoices can be exported. password=[SECRET]")
v("MR description masked", wd["pull_requests"][0]["description"], "token=[SECRET]")
v("failed tests", wd["commands"], {"tests": {"runs": 2, "failed": 1}})
v("files relative", wd["files_changed"], [{"path": "src/Export.cs", "edits": 1}])
# find --git: words found only in a commit message ("invoices") or in a merge request title
v("find without git", c.find_sessions(S, ["invoices"]), [])
v("find in commits", [(s.id[:4], m) for s, m in c.find_sessions(S, ["invoices"], None, None, c.Repos())], [("aaaa", ["invoices"])])
c.run = real_run
v("command kinds", [c.command_kind(x) for x in ("cd app && npm test", "dotnet build", "git commit -m x", "glab mr create",
                                                  "pip install x", "ls -la", "python x.py")],
  ["tests", "build", "version control", "pull or merge requests", "dependencies", "exploration", "other"])
h = c.render_session(c.analyse([a], {"sessions": {}, "months": {}}, cfg, c.session_period(a), c.Repos())["cards"][0], cfg, False)
# Estimates in hours, days or weeks: 1 day = 8 h, 1 week = 5 days
v("estimates", [c.parse_estimate(x)[0] for x in ("3 days", "1.5 h", "2 weeks", {"value": 90, "unit": "min"}, "1,5 jours", "2-3 days")],
  [(3, "days"), (1.5, "hours"), (2, "weeks"), (90, "minutes"), None, None])
v("estimate minutes", [c.estimate_minutes({"time_without_copilot": {"value": n, "unit": u}}, cfg) for n, u in
                       ((3, "days"), (1.5, "hours"), (2, "weeks"))] + [c.estimate_minutes({"time_without_copilot_min": 200}, cfg)],
  [1440, 90, 4800, 200])
w = c.analyse([a], {"sessions": {a.id: {"status": "done", "title": "t", "summary": "s", "time_without_copilot": {"value": 1, "unit": "days"}}},
                    "months": {}}, cfg, c.session_period(a), c.Repos())["cards"][0]
v("gain from days", w["gain"], 480 - 20.0)
h = c.render_session(w, cfg, False)
v("days shown", all(x in h for x in ("1 day of work without Copilot", "8 working hours per day", "lines added")), True)
# Finding a session the user remembers. Wednesday 2026-12-09: last week = Monday 30 Nov to Sunday 6 Dec
wed = datetime(2026, 12, 9, 15, 0)
v("periods", [tuple(f"{d:%Y-%m-%d}" for d in c.find_period(x, wed)) for x in
              ("last-week", "this-week", "yesterday", "last-month", "last-7-days", "2026-11-10..2026-11-12")],
  [("2026-11-30", "2026-12-07"), ("2026-12-07", "2026-12-14"), ("2026-12-08", "2026-12-09"),
   ("2026-11-01", "2026-12-01"), ("2026-12-03", "2026-12-10"), ("2026-11-10", "2026-11-13")])
v("find by words", [(s.id[:4], m) for s, m in c.find_sessions(S, ["CSV", "exports", "nothing"])], [("aaaa", ["csv", "exports"]), ("eeee", ["exports"])])
v("find by period", [s.id[:4] for s, _ in c.find_sessions(S, [], c.find_period("2026-11-10"))], ["aaaa", "bbbb"])
v("find across months", [s.id[:4] for s, _ in c.find_sessions(S, [], c.find_period("2026-12-02"))], ["eeee"])
v("find accents", [s.id[:4] for s, _ in c.find_sessions(S, ["CLIENT"], None, "portál")], ["cccc"])
# Doubtful estimates: A has 20 min of human time; ratio 20 and 4 h minimum
chk = lambda est, **k: c.estimate_check({"status": "done", "time_without_copilot": est, **k}, 20.0, cfg)
v("estimate checks", [chk(x) is not None for x in ({"value": 1, "unit": "weeks"}, {"value": 6, "unit": "hours"},
                                                    {"value": 10, "unit": "minutes"}, {"value": 3, "unit": "hours"})],
  [True, False, True, False])
v("confirmed estimate", chk({"value": 1, "unit": "weeks"}, estimate_confirmed=True), None)
v("abandoned not checked", c.estimate_check({"status": "abandoned", "time_without_copilot": {"value": 1, "unit": "weeks"}}, 20.0, cfg), None)
ra = c.analyse([a], {"sessions": {a.id: {"status": "done", "title": "t", "summary": "s",
                                         "time_without_copilot": {"value": 2, "unit": "weeks"}}}, "months": {}},
               cfg, c.session_period(a), c.Repos())
v("report lists estimate to confirm", ra["to_confirm"], ["aaaa-cli"])
# Agent activity and deep dive
a1 = a.turns[0]
v("cli intents", a1["intents"], ["Adding CSV export"])
v("cli replies", a1["replies"][-1], "Added the CSV export. The api_key=XYZ123 was not used.")
v("cli actions", c.action_lines(a1, a.folder), ["intent: Adding CSV export", "read: src/Invoice.cs", "search: TaxRate",
  "says: I will add an export class.", "todo updated (see plans)", "edit src/Export.cs (+3 −1)"])
v("cli test status", [(x["verb"], x["ok"]) for x in a.turns[1]["actions"] if x["verb"] == "run"], [("run", False), ("run", True)])
v("last checks", c.last_status(a), {"tests": "ok"})
cs = next(s for s in S if s.id.startswith("cccc"))
v("vscode reply in pieces", cs.turns[0]["replies"], ["The page is fixed."])
v("vscode described action", c.action_lines(cs.turns[0], cs.folder), ["read: Read page.tsx"])
fs = next(s for s in S if s.id.startswith("ffff"))
v("vscode tool call rounds", c.action_lines(fs.turns[0], fs.folder),
  ["says: Looking for usages.", "search: CartService", "edit src/Cart.cs (+1 −1)", "run [tests] dotnet test"])
v("vscode rounds files and commands", (fs.turns[0]["files"], fs.turns[0]["commands"]), (["c:/projects/Shop/src/Cart.cs"], ["dotnet test"]))
v("phases", c.phases(fs), [[0], [1]])
dd = c.deep_dive(a, c.Repos())
v("deep dive overview", (len(dd["phases"]), dd["final_state"]["last_checks"], dd["agent_activity"]["edit"]), (1, {"tests": "ok"}, 1))
d1 = c.deep_dive(a, c.Repos(), 1)
v("deep dive masked reply", d1["turns"][0]["agent_final_reply"], "Added the CSV export. The api_key=[SECRET] was not used.")
v("deep dive plans", d1["turns"][0]["agent_plans"], ["- [x] Export class\n- [ ] Tests"])
v("deep dive commit functions", d1["commits"][0]["changed"], {"Export.cs": []})
import io, contextlib
out = io.StringIO()
with contextlib.redirect_stdout(out):
    c.cmd_doctor(None, cfg)
doc = out.getvalue()
v("doctor without content", [x for x in ("hunter2", "CSV", "TaxRate", "Invoice", "Rename", "page.tsx", "XYZ123", "CartService") if x in doc], [])
v("doctor coverage", json.loads(doc)["parsing_coverage"]["VS Code"]["prompts_with_agent_actions"], 2)
# Detailed single-session report (2 to 3 pages)
full = {"status": "partial", "title": "Invoice export", "summary": "Done in part.", "context": "Needed.", "impact": "Saves time.",
        "steps": ["Explored", "Built the export"], "deliverables": ["CSV export"], "verification": "Tests run and passing.",
        "challenges": "Two retries.", "outcome": "Awaiting review.", "next_steps": ["Merge the MR"],
        "time_without_copilot": {"value": 2, "unit": "days"}}
w = c.analyse([fs], {"sessions": {fs.id: full}, "months": {}}, cfg, c.session_period(fs), c.Repos())["cards"][0]
h = c.render_session(w, cfg, False)
v("detailed sections", [x for x in ("Main steps", "<ol><li>Explored", "What was delivered", "How it was checked", "Difficulties",
                                     "Where it stands", "Still open", "Timeline") if x not in h], [])
for raw in ("password=hunter2", 'api_key: "abc def"', "postgres://u:pw@h/db", "Bearer abcdefghijklmnop", "ghp_"+"a"*36,
            "Server=x;Password=Zz9!;", "the password is Sunny12", "le mot de passe est Soleil12"):
    m = c.mask(raw); v("mask "+m, any(x in m for x in ("hunter2","abc def",":pw@","abcdefghij","aaaa","Zz9","Sunny","Soleil")), False)
sys.exit(not ok)
