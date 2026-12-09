import os, sys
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
for k, h, a, cr in (("aaaa",20,17,100),("bbbb",10,2,70),("cccc",11,5,15),("dddd",1,2,None),("eeee",0,4,10)):
    v(k+" human", float(f[k]["human"]), h); v(k+" agent", float(f[k]["agent"]), a); v(k+" credits", f[k]["credits"], cr)
# A counts 10:02→10:12 and 10:17→10:22; B counts 10:10→10:20: union = 20 min instead of 25
v("total human without double counting", r["total"]["human"], 20+10-5+11+1.0)
v("total credits", r["total"]["credits"], 195.0); v("no credits", r["total"]["no_credits"], 1)
v("commits", [x["title"] for x in f["aaaa"]["commits"]], ["Add CSV export"])
v("december", (len(d["cards"]), d["total"]["credits"], d["total"]["human"]), (1, 5.0, 10.0))
v("Windows project", f["cccc"]["s"].project, "Client portal")
v("file", f["cccc"]["s"].turns[0]["files"], ["/c:/projects/page.tsx"])
for raw in ("password=hunter2", 'api_key: "abc def"', "postgres://u:pw@h/db", "Bearer abcdefghijklmnop", "ghp_"+"a"*36,
            "Server=x;Password=Zz9!;", "the password is Sunny12", "le mot de passe est Soleil12"):
    m = c.mask(raw); v("mask "+m, any(x in m for x in ("hunter2","abc def",":pw@","abcdefghij","aaaa","Zz9","Sunny","Soleil")), False)
sys.exit(not ok)
