"""Journaux simulés, avec résultats attendus calculés à la main."""
import json, os, shutil, subprocess, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

R = Path(__file__).resolve().parent/"data"; shutil.rmtree(R, ignore_errors=True)
C = R/"copilot"; V = R/"vscode"; G = R/"facturation"
z = lambda j, h, m, s=0: datetime(2026, 11, j, h, m, s, tzinfo=timezone.utc)
iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%S.123Z").replace(".123", ".000")
ms = lambda d: int(d.timestamp()*1000)

G.mkdir(parents=True)
def git(*a, d=None):
    env = {**os.environ}
    if d: env.update(GIT_COMMITTER_DATE=d.isoformat(), GIT_AUTHOR_DATE=d.isoformat())
    subprocess.run(["git", *a], cwd=G, check=True, env=env, capture_output=True)
git("init", "-b", "main"); git("config", "user.email", "moi@ex.be"); git("config", "user.name", "Moi"); git("config","commit.gpgsign","false")
git("checkout", "-b", "feature/export")
git("commit", "--allow-empty", "-m", "Ajout export CSV", d=z(10, 9, 40))
git("commit", "--allow-empty", "-m", "Hors session", d=z(12, 9, 0))

def cli(sid, evs, brut=""):
    d = C/"session-state"/sid; d.mkdir(parents=True)
    (d/"events.jsonl").write_text("".join(json.dumps({"type": t, "timestamp": iso(q), "id": f"{sid}{i}", "data": x})+"\n" for i, (q, t, x) in enumerate(evs))+brut, encoding="utf-8")

ctx = {"context": {"cwd": str(G), "gitRoot": str(G), "repository": "acme/facturation", "branch": "feature/export"}}
rec = lambda n, c: {"sequence": n, "usage": {"model": "claude-sonnet-5", "copilotUsage": {"totalNanoAiu": int(c*1e9)}}}
# A : humain = 2 (départ→prompt) + 3 (autorisation) + 10 (pause 60 plafonnée) + 5 = 20 ; agent = 10-3 + 5 + 5 = 17 ; crédits 50+30+20=100
cli("aaaa-cli", [
 (z(10,9,0), "session.start", ctx),
 (z(10,9,2), "user.message", {"content": "Ajoute un export CSV. password=hunter2 contact bob@acme.com"}),
 (z(10,9,3), "user.message", {"content": "contenu injecté", "source": "skill-pdf"}),
 (z(10,9,4), "permission.requested", {"requestId": "p1"}),
 (z(10,9,7), "permission.completed", {"requestId": "p1", "result": {"kind": "approved"}}),
 (z(10,9,8), "tool.execution_start", {"toolCallId": "t1", "toolName": "edit", "arguments": {"path": "C:\\src\\Export.cs"}}),
 (z(10,9,12), "assistant.message", {"content": "ok", "model": "claude-sonnet-5"}),
 (z(10,9,12), "session.usage_record", rec(1, 50)),
 (z(10,10,12), "user.message", {"content": "Ajoute les tests"}),
 (z(10,10,17), "assistant.message", {"content": "ok"}),
 (z(10,10,17), "session.usage_record", rec(2, 30)),
 (z(10,10,17), "session.usage_record", rec(2, 30)),
 (z(10,10,17), "session.usage_checkpoint", {"totalNanoAiu": int(80e9)}),
 (z(10,10,22), "user.message", {"content": "Corrige"}),
 (z(10,10,27), "assistant.message", {"content": "ok"}),
 (z(10,10,27), "session.usage_record", rec(3, 20)),
 (z(10,10,28), "session.shutdown", {"totalNanoAiu": int(100e9), "modelMetrics": {}}),
], brut='{"type":"user.mess')
# B : ancien format, cumul aux arrêts seulement, chevauche A de 10:12→10:22 ; crédits 40 puis cumul 70 = 70. humain = 10 (10:10→10:20) ; agent 2
cli("bbbb-cli", [
 (z(10,10,5), "session.start", {"context": {"cwd": "C:\\projets\\Portail"}}),
 (z(10,10,5), "user.message", {"content": "Analyse"}),
 (z(10,10,6), "assistant.message", {"content": "ok"}),
 (z(10,10,7), "session.shutdown", {"modelMetrics": {"x": {"totalNanoAiu": int(40e9)}}}),
 (z(10,10,20), "user.message", {"content": "Continue"}),
 (z(10,10,21), "assistant.message", {"content": "ok"}),
 (z(10,10,21), "session.shutdown", {"modelMetrics": {"x": {"totalNanoAiu": int(70e9)}}}),
])
cli("vide-cli", [(z(11,8,0), "session.start", ctx)])
# D : sans aucun coût
cli("dddd-cli", [(z(15,8,0), "session.start", {"context": {"cwd": "C:\\projets\\Portail"}}), (z(15,8,1), "user.message", {"content": "x"}), (z(15,8,3), "assistant.message", {"content": "y"})])
# E : à cheval novembre/décembre : 10 crédits en novembre, 5 en décembre
cli("eeee-cli", [(z(28,8,0), "session.start", ctx), (z(28,8,0), "user.message", {"content": "x"}), (z(28,8,4), "assistant.message", {}), (z(28,8,4), "session.usage_record", rec(1,10)),
 (z(28,8,0)+timedelta(days=5), "user.message", {"content": "suite"}), (z(28,8,4)+timedelta(days=5), "assistant.message", {}), (z(28,8,4)+timedelta(days=5), "session.usage_record", rec(2,5))])

# VS Code : création 14:00, prompt 14:04, réponse 6 min dont 2 d'attente, prompt 14:15 ; humain = 4+2+5 = 11 ; agent = 4+1 ; crédits 12,5+2,5=15
ws = V/"workspaceStorage"/"h1"; (ws/"chatSessions").mkdir(parents=True)
(ws/"workspace.json").write_text(json.dumps({"folder": "file:///c%3A/projets/Portail%20client"}))
ops = [{"kind": 0, "v": {"sessionId": "cccc-vs", "creationDate": ms(z(17,14,0)), "requests": []}},
 {"kind": 2, "k": ["requests"], "v": [{"timestamp": ms(z(17,14,4)), "modelId": "copilot/gpt-5", "message": {"text": "Corrige la page"}, "response": [{"kind": "a"}]}]},
 {"kind": 2, "k": ["requests", 0, "response"], "i": 0, "v": [{"kind": "textEditGroup", "uri": {"path": "/c:/projets/page.tsx"}}]},
 {"kind": 1, "k": ["requests", 0, "modelState"], "v": {"value": 1, "completedAt": ms(z(17,14,10))}},
 {"kind": 1, "k": ["requests", 0, "timeSpentWaiting"], "v": 120000},
 {"kind": 1, "k": ["requests", 0, "result"], "v": {"copilotCredits": 12.5}},
 {"kind": 2, "k": ["requests"], "v": [{"timestamp": ms(z(17,14,15)), "modelId": "copilot/gpt-5", "message": {"text": "Merci"}, "response": [], "result": {"timings": {"totalElapsed": 60000}, "copilotCredits": 2.5}}]}]
(ws/"chatSessions"/"cccc-vs.jsonl").write_text("\n".join(map(json.dumps, ops)))
