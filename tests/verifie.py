import os, sys
from pathlib import Path
ICI = Path(__file__).resolve().parent
from datetime import datetime, timezone
os.environ.update(COPILOT_HOME=str(ICI/"data/copilot"), COPILOT_REPORT_VSCODE=str(ICI/"data/vscode"))
sys.path.insert(0, str(ICI.parent/"copilot-session-report/scripts"))
import copilot_report as c
cfg, notes = c.charger_config(), c.charger_notes()
_, _, nov = c.periode_mois("2026-11"); _, _, dec = c.periode_mois("2026-12")
S = c.charger_sessions()
r = c.analyser(S, notes, cfg, nov, c.Depots()); f = {x["s"].id[:4]: x for x in r["fiches"]}
d = c.analyser(S, notes, cfg, dec, c.Depots())
ok = True
def v(nom, a, b):
    global ok
    bon = a == b or (isinstance(a, float) and b is not None and abs(a-b) < 1e-6); ok &= bon
    print("OK " if bon else "KO ", nom, a, "" if bon else f"attendu {b}")
v("sessions", sorted(f), ["aaaa","bbbb","cccc","dddd","eeee"])
for k, h, a, cr in (("aaaa",20,17,100),("bbbb",10,2,70),("cccc",11,5,15),("dddd",1,2,None),("eeee",0,4,10)):
    v(k+" humain", float(f[k]["humain"]), h); v(k+" agent", float(f[k]["agent"]), a); v(k+" crédits", f[k]["credits"], cr)
# A compte 10:02→10:12 et 10:17→10:22 ; B compte 10:10→10:20 : union = 20 min au lieu de 25
v("total humain sans double comptage", r["total"]["humain"], 20+10-5+11+1.0)
v("total crédits", r["total"]["credits"], 195.0); v("sans crédits", r["total"]["sans_credits"], 1)
v("commits", [x["titre"] for x in f["aaaa"]["commits"]], ["Ajout export CSV"])
v("décembre", (len(d["fiches"]), d["total"]["credits"], d["total"]["humain"]), (1, 5.0, 10.0))
v("projet Windows", f["cccc"]["s"].projet, "Portail client")
v("fichier", f["cccc"]["s"].tours[0]["fichiers"], ["/c:/projets/page.tsx"])
for brut in ("password=hunter2", 'api_key: "abc def"', "postgres://u:pw@h/db", "Bearer abcdefghijklmnop", "ghp_"+"a"*36, "Server=x;Password=Zz9!;", "le mot de passe est Soleil12"):
    m = c.masquer(brut); v("masque "+m, any(x in m for x in ("hunter2","abc def",":pw@","abcdefghij","aaaa","Zz9","Soleil")), False)
sys.exit(not ok)
