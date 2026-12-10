"""Simulated logs, with expected results computed by hand."""
import json, os, shutil, subprocess, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

R = Path(__file__).resolve().parent/"data"; shutil.rmtree(R, ignore_errors=True)
C = R/"copilot"; V = R/"vscode"; G = R/"billing"
z = lambda d, h, m, s=0: datetime(2026, 11, d, h, m, s, tzinfo=timezone.utc)
iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%S.123Z").replace(".123", ".000")
ms = lambda d: int(d.timestamp()*1000)

G.mkdir(parents=True)
def git(*a, d=None):
    env = {**os.environ}
    if d: env.update(GIT_COMMITTER_DATE=d.isoformat(), GIT_AUTHOR_DATE=d.isoformat())
    subprocess.run(["git", *a], cwd=G, check=True, env=env, capture_output=True)
git("init", "-b", "main"); git("config", "user.email", "me@ex.be"); git("config", "user.name", "Me"); git("config","commit.gpgsign","false")
git("remote", "add", "origin", "git@gitlab.example.com:acme/billing.git")
git("checkout", "-b", "feature/export")
(G/"Export.cs").write_text("class Export\n{\n}\n")
git("add", "Export.cs")
git("commit", "-m", "Add CSV export", "-m", "Invoices can be exported. password=hunter2", d=z(10, 9, 40))
git("commit", "--allow-empty", "-m", "Outside session", d=z(12, 9, 0))

def cli(sid, evs, raw=""):
    d = C/"session-state"/sid; d.mkdir(parents=True)
    (d/"events.jsonl").write_text("".join(json.dumps({"type": t, "timestamp": iso(q), "id": f"{sid}{i}", "data": x})+"\n" for i, (q, t, x) in enumerate(evs))+raw, encoding="utf-8")

ctx = {"context": {"cwd": str(G), "gitRoot": str(G), "repository": "acme/billing", "branch": "feature/export"}}
rec = lambda n, c: {"sequence": n, "usage": {"model": "claude-sonnet-5", "copilotUsage": {"totalNanoAiu": int(c*1e9)}}}
# A: human = 2 (start→prompt) + 3 (permission) + 10 (60 min pause, capped) + 5 = 20; agent = 10-3 + 5 + 5 = 17; credits 50+30+20=100
cli("aaaa-cli", [
 (z(10,9,0), "session.start", ctx),
 (z(10,9,2), "user.message", {"content": "Add a CSV export. password=hunter2 contact bob@acme.com"}),
 (z(10,9,3), "user.message", {"content": "injected content", "source": "skill-pdf"}),
 (z(10,9,4), "permission.requested", {"requestId": "p1"}),
 (z(10,9,7), "permission.completed", {"requestId": "p1", "result": {"kind": "approved"}}),
 (z(10,9,8), "tool.execution_start", {"toolCallId": "i1", "toolName": "report_intent", "arguments": {"intent": "Adding CSV export"}}),
 (z(10,9,8), "tool.execution_start", {"toolCallId": "v1", "toolName": "view", "arguments": {"path": "C:\\src\\Invoice.cs"}}),
 (z(10,9,8), "tool.execution_start", {"toolCallId": "v2", "toolName": "grep", "arguments": {"pattern": "TaxRate"}}),
 (z(10,9,8), "assistant.message", {"content": "I will add an export class."}),
 (z(10,9,8), "tool.execution_start", {"toolCallId": "u1", "toolName": "update_todo", "arguments": {"todos": "- [x] Export class\n- [ ] Tests"}}),
 (z(10,9,8), "tool.execution_start", {"toolCallId": "t1", "toolName": "edit", "arguments": {"path": "C:\\src\\Export.cs", "old_str": "a", "new_str": "a\nb\nc"}}),
 (z(10,9,12), "assistant.message", {"content": "Added the CSV export. The api_key=XYZ123 was not used.", "model": "claude-sonnet-5"}),
 (z(10,9,12), "session.usage_record", rec(1, 50)),
 (z(10,10,12), "user.message", {"content": "Add the tests"}),
 (z(10,10,14), "tool.execution_start", {"toolCallId": "t2", "toolName": "bash", "arguments": {"command": "cd C:\\src && dotnet test"}}),
 (z(10,10,15), "tool.execution_complete", {"toolCallId": "t2", "success": False}),
 (z(10,10,16), "tool.execution_start", {"toolCallId": "t3", "toolName": "bash", "arguments": {"command": "dotnet test"}}),
 (z(10,10,16), "tool.execution_complete", {"toolCallId": "t3", "success": True}),
 (z(10,10,17), "assistant.message", {"content": "ok"}),
 (z(10,10,17), "session.usage_record", rec(2, 30)),
 (z(10,10,17), "session.usage_record", rec(2, 30)),
 (z(10,10,17), "session.usage_checkpoint", {"totalNanoAiu": int(80e9)}),
 (z(10,10,22), "user.message", {"content": "Fix it"}),
 (z(10,10,27), "assistant.message", {"content": "ok"}),
 (z(10,10,27), "session.usage_record", rec(3, 20)),
 (z(10,10,28), "session.shutdown", {"totalNanoAiu": int(100e9), "modelMetrics": {}}),
], raw='{"type":"user.mess')
# B: old format, totals only at shutdowns, overlaps A from 10:12→10:22; credits 40 then total 70 = 70. human = 10 (10:10→10:20); agent 2
cli("bbbb-cli", [
 (z(10,10,5), "session.start", {"context": {"cwd": "C:\\projects\\Portal"}}),
 (z(10,10,5), "user.message", {"content": "Analyse"}),
 (z(10,10,6), "assistant.message", {"content": "ok"}),
 (z(10,10,7), "session.shutdown", {"modelMetrics": {"x": {"totalNanoAiu": int(40e9)}}}),
 (z(10,10,20), "user.message", {"content": "Continue"}),
 (z(10,10,21), "assistant.message", {"content": "ok"}),
 (z(10,10,21), "session.shutdown", {"modelMetrics": {"x": {"totalNanoAiu": int(70e9)}}}),
])
cli("empty-cli", [(z(11,8,0), "session.start", ctx)])
# D: no cost at all
cli("dddd-cli", [(z(15,8,0), "session.start", {"context": {"cwd": "C:\\projects\\Portal"}}), (z(15,8,1), "user.message", {"content": "x"}), (z(15,8,3), "assistant.message", {"content": "y"})])
# E: spans November/December: 10 credits in November, 5 in December
cli("eeee-cli", [(z(28,8,0), "session.start", ctx), (z(28,8,0), "user.message", {"content": "x"}), (z(28,8,4), "assistant.message", {}), (z(28,8,4), "session.usage_record", rec(1,10)),
 (z(28,8,0)+timedelta(days=5), "user.message", {"content": "next"}), (z(28,8,4)+timedelta(days=5), "assistant.message", {}), (z(28,8,4)+timedelta(days=5), "session.usage_record", rec(2,5))])

# VS Code: created 14:00, prompt 14:04, 6 min response incl. 2 min waiting, prompt 14:15; human = 4+2+5 = 11; agent = 4+1; credits 12.5+2.5=15
ws = V/"workspaceStorage"/"h1"; (ws/"chatSessions").mkdir(parents=True)
(ws/"workspace.json").write_text(json.dumps({"folder": "file:///c%3A/projects/Client%20portal"}))
ops = [{"kind": 0, "v": {"sessionId": "cccc-vs", "creationDate": ms(z(17,14,0)), "requests": []}},
 {"kind": 2, "k": ["requests"], "v": [{"timestamp": ms(z(17,14,4)), "modelId": "copilot/gpt-5", "message": {"text": "Fix the page"}, "response": [{"kind": "a"}]}]},
 {"kind": 2, "k": ["requests", 0, "response"], "i": 0, "v": [
   {"kind": "toolInvocationSerialized", "toolId": "copilot_readFile", "pastTenseMessage": {"value": "Read [](file:///c%3A/projects/page.tsx)"}},
   {"value": "The page "}, {"kind": "markdownContent", "content": {"value": "is fixed."}},
   {"kind": "textEditGroup", "uri": {"path": "/c:/projects/page.tsx"}}]},
 {"kind": 1, "k": ["requests", 0, "modelState"], "v": {"value": 1, "completedAt": ms(z(17,14,10))}},
 {"kind": 1, "k": ["requests", 0, "timeSpentWaiting"], "v": 120000},
 {"kind": 1, "k": ["requests", 0, "result"], "v": {"copilotCredits": 12.5}},
 {"kind": 2, "k": ["requests"], "v": [{"timestamp": ms(z(17,14,15)), "modelId": "copilot/gpt-5", "message": {"text": "Thanks"}, "response": [], "result": {"timings": {"totalElapsed": 60000}, "copilotCredits": 2.5}}]}]
(ws/"chatSessions"/"cccc-vs.jsonl").write_text("\n".join(map(json.dumps, ops)))

# F: VS Code agent mode, October: tool calls only in toolCallRounds, no edit group or terminal part
ws = V/"workspaceStorage"/"h2"; (ws/"chatSessions").mkdir(parents=True)
(ws/"workspace.json").write_text(json.dumps({"folder": "file:///c%3A/projects/Shop"}))
o = lambda h, m: ms(datetime(2026, 10, 5, h, m, tzinfo=timezone.utc))
doc = {"sessionId": "ffff-vs", "creationDate": o(9, 0), "requests": [
 {"timestamp": o(9, 1), "message": {"text": "Rename the cart service"}, "modelState": {"completedAt": o(9, 6)},
  "response": [{"value": "Renamed."}],
  "result": {"copilotCredits": 3, "metadata": {"toolCallRounds": [
    {"response": "Looking for usages.", "toolCalls": [{"name": "grep_search", "arguments": json.dumps({"query": "CartService"})}]},
    {"response": "", "toolCalls": [{"name": "replace_string_in_file", "arguments": json.dumps(
        {"filePath": "c:/projects/Shop/src/Cart.cs", "oldString": "CartService", "newString": "BasketService"})},
                                   {"name": "run_in_terminal", "arguments": json.dumps({"command": "dotnet test"})}]}]}}},
 {"timestamp": o(14, 0), "message": {"text": "Update the docs"}, "modelState": {"completedAt": o(14, 2)},
  "response": [{"value": "Docs updated."}], "result": {"copilotCredits": 1}}]}
(ws/"chatSessions"/"ffff-vs.json").write_text(json.dumps(doc))
