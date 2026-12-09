#!/usr/bin/env python3
"""Mesure les sessions GitHub Copilot (CLI et VS Code) et produit une synthèse mensuelle HTML.

Python 3.9+, aucune dépendance. Les journaux de Copilot sont lus, jamais modifiés.

  python copilot_report.py list     [--mois AAAA-MM]
  python copilot_report.py extract  ID
  python copilot_report.py annotate ID --fichier note.json
  python copilot_report.py annotate-mois AAAA-MM --fichier note.json
  python copilot_report.py report   [--mois AAAA-MM] [--sortie fichier.html]
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse

USD_PAR_CREDIT = 0.01          # tarif public GitHub : 1 AI credit = 0,01 USD
NANO = 1_000_000_000           # 1 crédit = 1e9 nano-AIU dans les journaux
MARGE_COMMIT = timedelta(minutes=30)
STATUTS = {"abouti": "Abouti", "partiel": "Partiel", "abandonne": "Abandonné"}
MOIS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
           "septembre", "octobre", "novembre", "décembre"]
CONFIG_DEFAUT = {
    "nom": "",                  # affiché en tête du rapport
    "plafond_pause_min": 10,    # temps maximum compté entre une réponse et le prompt suivant
    "taux_horaire_eur": None,   # facultatif : valorise le gain estimé en euros
    "eur_par_usd": None,        # facultatif : nécessaire avec taux_horaire_eur
}


# --------------------------------------------------------------------------- utilitaires

def dossier_copilot() -> Path:
    return Path(os.environ.get("COPILOT_HOME") or Path.home() / ".copilot")


def dossier_donnees() -> Path:
    return Path(os.environ.get("COPILOT_REPORT_HOME") or dossier_copilot() / "session-report")


def lire_json(chemin: Path, defaut):
    try:
        return json.loads(chemin.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return defaut
    except ValueError as e:
        sys.exit(f"Fichier JSON invalide : {chemin} ({e})")


def ecrire_json(chemin: Path, contenu) -> None:
    chemin.parent.mkdir(parents=True, exist_ok=True)
    tmp = chemin.with_suffix(".tmp")
    tmp.write_text(json.dumps(contenu, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, chemin)


def charger_config() -> dict:
    chemin = dossier_donnees() / "config.json"
    if not chemin.exists():
        ecrire_json(chemin, CONFIG_DEFAUT)
    config = {**CONFIG_DEFAUT, **lire_json(chemin, {})}
    for cle in ("plafond_pause_min", "taux_horaire_eur", "eur_par_usd"):
        v = config[cle]
        if v is None and cle != "plafond_pause_min":
            continue
        if nombre(v) is None or v <= 0:
            sys.exit(f"config.json : « {cle} » doit être un nombre positif.")
    return config


def charger_notes() -> dict:
    notes = lire_json(dossier_donnees() / "annotations.json", {})
    notes.setdefault("sessions", {})
    notes.setdefault("mois", {})
    return notes


def dico(v) -> dict:
    return v if isinstance(v, dict) else {}


def nombre(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None


def date_iso(v):
    if not isinstance(v, str):
        return None
    # Python 3.9/3.10 n'acceptent que 3 ou 6 décimales et pas le suffixe Z
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$", v.strip())
    if not m:
        return None
    zone = m.group(3) or "Z"
    zone = "+00:00" if zone == "Z" else zone if ":" in zone else zone[:3] + ":" + zone[3:]
    frac = ((m.group(2) or "") + "000000")[:6]
    return datetime.fromisoformat(f"{m.group(1)}.{frac}{zone}")


def date_ms(v):
    if nombre(v) is None or v == 0:
        return None
    try:
        return datetime.fromtimestamp(v / 1000, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


SECRETS = [
    (re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(-----END [^-]*PRIVATE KEY-----|\Z)", re.S), "[CLÉ PRIVÉE]"),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_\w{20,}|glpat-[\w-]{15,}|sk-[\w-]{16,}|"
                r"xox[abprs]-[\w-]{10,}|AKIA[0-9A-Z]{16}|AIza[\w-]{30,})"), "[SECRET]"),
    (re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*"), "[JETON]"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{12,}"), r"\1 [SECRET]"),
    (re.compile(r"(\w+://[^\s:/@]+):[^\s@]+@"), r"\1:[SECRET]@"),
    (re.compile(r"""(?i)([\w-]*(?:password|passwd|pwd|secret|token|api[_-]?key|account[_-]?key|mot de passe)[\w-]*"""
                r"""["']?\s*(?:[:=]|\s+est\s+)\s*)("[^"]*"|'[^']*'|[^\s;,"']+)"""), r"\1[SECRET]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[EMAIL]"),
]


def masquer(texte: str) -> str:
    for motif, rempl in SECRETS:
        texte = motif.sub(rempl, texte)
    return texte


def couper(texte: str, n: int) -> str:
    texte = texte.strip()
    return texte if len(texte) <= n else texte[:n].rstrip() + " […]"


# --------------------------------------------------------------------------- modèle

class Session:
    def __init__(self, sid: str, source: str):
        self.id, self.source = sid, source
        self.debut_session = None
        self.dossier = None             # répertoire de travail, s'il est connu
        self.branches: set = set()
        self.tours: list = []           # un tour = un prompt humain et le travail de l'agent
        self.credits: list = []         # [(date, crédits)]
        self.credits_complets = True
        self.modeles: dict = {}
        self.fins_inconnues = 0
        self.depot = None               # dépôt « proprietaire/nom » fourni par la CLI

    def ajouter_tour(self, debut, prompt):
        self.tours.append({"debut": debut, "fin": debut, "prompt": prompt or "",
                           "attentes": [], "fichiers": [], "commandes": []})

    @property
    def debut(self):
        return self.tours[0]["debut"]

    @property
    def fin(self):
        return max(t["fin"] for t in self.tours)

    @property
    def projet(self):
        if self.depot:
            return self.depot.rstrip("/").split("/")[-1]
        if self.dossier:
            return re.split(r"[\\/]", self.dossier.rstrip("\\/"))[-1] or self.dossier
        return "Sans projet"

    def intervalles_humains(self, plafond: timedelta) -> list:
        """Temps humain : lecture + rédaction avant chaque prompt, et réponses aux demandes de l'agent."""
        res, precedent = [], self.debut_session
        for t in self.tours:
            if precedent and t["debut"] > precedent:
                res.append((max(precedent, t["debut"] - plafond), t["debut"]))
            for a, b in t["attentes"]:
                res.append((max(a, b - plafond), b))
            precedent = t["fin"]
        return res

    def intervalles_agent(self) -> list:
        res = []
        for t in self.tours:
            curseur = t["debut"]
            for a, b in fusionner(t["attentes"]):
                if a > curseur:
                    res.append((curseur, a))
                curseur = max(curseur, b)
            if t["fin"] > curseur:
                res.append((curseur, t["fin"]))
        return res


def fusionner(intervalles: list) -> list:
    res: list = []
    for a, b in sorted(intervalles):
        if res and a <= res[-1][1]:
            res[-1] = (res[-1][0], max(res[-1][1], b))
        elif b > a:
            res.append((a, b))
    return res


def minutes(intervalles: list, periode=None) -> float:
    total = 0.0
    for a, b in fusionner(intervalles):
        if periode:
            a, b = max(a, periode[0]), min(b, periode[1])
        if b > a:
            total += (b - a).total_seconds() / 60
    return total


def credits_periode(s: Session, periode=None):
    """Crédits sur la période, ou None si Copilot n'en a enregistré aucun pour la session."""
    if not s.credits:
        return None
    return sum(c for d, c in s.credits if not periode or periode[0] <= d < periode[1])


# --------------------------------------------------------------------------- lecture : Copilot CLI

OUTILS_QUESTION = {"ask_user", "exit_plan_mode"}


def fichiers_commandes(args) -> tuple:
    fichiers, commandes = [], []
    if isinstance(args, str):
        fichiers += re.findall(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", args, re.M)
    elif isinstance(args, dict):
        for cle in ("input", "patch"):
            if isinstance(args.get(cle), str):
                fichiers += re.findall(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", args[cle], re.M)
        if isinstance(args.get("command"), str):
            commandes.append(args["command"])
    return fichiers, commandes


def lire_cli(chemin: Path, ids: set, appels_vus: set):
    s = Session(chemin.parent.name, "Copilot CLI")
    attentes: dict = {}
    total, base, somme_appels = 0.0, 0.0, 0.0
    avec_appels = appels_etrangers = False
    dernier_cumul = derniere_reponse = None

    def compter(valeur, quand):
        nonlocal total
        if valeur > total + 1e-9 or not s.credits:
            s.credits.append((quand, max(0.0, valeur - total)))
            total = max(total, valeur)

    try:
        flux = chemin.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return None
    with flux:
        for ligne in flux:
            try:
                ev = json.loads(ligne)
            except ValueError:
                continue                # ligne tronquée (session en cours, arrêt brutal)
            if not isinstance(ev, dict):
                continue
            genre, data, quand = str(ev.get("type") or ""), dico(ev.get("data")), date_iso(ev.get("timestamp"))
            if quand is None:
                continue
            tour = s.tours[-1] if s.tours else None

            if genre in ("session.start", "session.resume", "session.context_changed"):
                ctx = dico(data.get("context")) or data
                if genre == "session.start":
                    s.debut_session = s.debut_session or quand
                s.dossier = s.dossier or ctx.get("gitRoot") or ctx.get("cwd")
                s.depot = s.depot or (ctx.get("repository") if isinstance(ctx.get("repository"), str) else None)
                if isinstance(ctx.get("branch"), str):
                    s.branches.add(ctx["branch"])

            elif genre == "user.message":
                # « source » signale un message injecté (skill, agent) et non tapé par l'humain
                origine = data.get("source")
                if ev.get("agentId") or (isinstance(origine, str) and origine not in ("", "user")):
                    if tour:
                        tour["fin"] = max(tour["fin"], quand)
                    continue
                s.ajouter_tour(quand, data.get("content") if isinstance(data.get("content"), str) else "")

            elif genre.startswith("permission."):
                rid = data.get("requestId")
                if genre == "permission.requested":
                    attentes[rid] = quand
                elif rid in attentes and tour:
                    tour["attentes"].append((attentes.pop(rid), quand))

            elif genre.startswith(("assistant.", "tool.execution_")):
                if tour:
                    tour["fin"] = max(tour["fin"], quand)
                if genre == "assistant.message":
                    derniere_reponse = quand
                    if isinstance(data.get("model"), str):
                        s.modeles[data["model"]] = s.modeles.get(data["model"], 0) + 1
                if genre == "tool.execution_start" and tour:
                    nom, args = str(data.get("toolName") or ""), data.get("arguments")
                    if nom in OUTILS_QUESTION:
                        attentes[data.get("toolCallId")] = quand
                    f, c = fichiers_commandes(args)
                    if nom in ("edit", "create", "str_replace_editor", "write", "str_replace", "insert"):
                        a = dico(args)
                        lu = a.get("command") == "view"
                        p = a.get("path") or a.get("file_path") or a.get("filePath")
                        f, c = ([p] if isinstance(p, str) and not lu else []), []
                    tour["fichiers"] += f
                    tour["commandes"] += c
                elif genre == "tool.execution_complete" and tour and data.get("toolCallId") in attentes:
                    tour["attentes"].append((attentes.pop(data["toolCallId"]), quand))

            if genre == "session.usage_record":
                u = dico(data.get("usage"))
                if isinstance(u.get("model"), str):
                    s.modeles[u["model"]] = s.modeles.get(u["model"], 0) + 1
                if u.get("isByok") or data.get("isByok"):
                    continue
                origine = data.get("sourceSessionId") or u.get("sourceSessionId") or s.id
                num = data.get("sequence") or u.get("sequence")
                cle = (origine, num) if num else (s.id, u.get("apiCallId") or ev.get("id"))
                if origine != s.id and origine in ids:
                    appels_etrangers = True   # appel recopié d'une autre session : compté là-bas
                    continue
                if cle in appels_vus:
                    continue
                appels_vus.add(cle)
                n = nombre(dico(u.get("copilotUsage")).get("totalNanoAiu"))
                if n is None:
                    s.credits_complets = False
                    continue
                if not avec_appels:
                    avec_appels, base = True, total
                somme_appels += n / NANO
                compter(base + somme_appels, quand)
                dernier_cumul = quand

            elif genre in ("session.usage_checkpoint", "session.shutdown") and not appels_etrangers:
                n = nombre(data.get("totalNanoAiu"))
                if n is None:           # sinon, somme des cumuls par modèle
                    valeurs = [nombre(dico(m).get("totalNanoAiu")) for m in dico(data.get("modelMetrics")).values()]
                    valeurs = [v for v in valeurs if v is not None]
                    n = sum(valeurs) if valeurs else None
                if n is not None:       # valeur cumulée depuis le début de la session
                    compter(n / NANO, quand)
                    dernier_cumul = quand

    if not s.tours:
        return None
    if derniere_reponse and dernier_cumul and derniere_reponse > dernier_cumul + timedelta(minutes=1):
        s.credits_complets = False
    return s


# --------------------------------------------------------------------------- lecture : VS Code

def dossiers_vscode() -> list:
    if os.environ.get("COPILOT_REPORT_VSCODE"):
        return [Path(os.environ["COPILOT_REPORT_VSCODE"])]
    if sys.platform == "win32":
        racine = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")
    elif sys.platform == "darwin":
        racine = Path.home() / "Library/Application Support"
    else:
        racine = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return [racine / v / "User" for v in ("Code", "Code - Insiders")]


def chemin_uri(uri) -> str | None:
    if not isinstance(uri, str) or not uri.startswith("file:"):
        return None                     # espace distant (WSL, SSH, conteneur) : pas de dossier local
    p = unquote(urlparse(uri).path)
    return p[1:] if re.match(r"^/[A-Za-z]:", p) else p


def rejouer(chemin: Path):
    """VS Code enregistre une session comme un état initial suivi de modifications."""
    racine = None
    with chemin.open("r", encoding="utf-8", errors="replace") as flux:
        for ligne in flux:
            try:
                op = json.loads(ligne)
            except ValueError:
                continue
            if not isinstance(op, dict):
                continue
            genre, cles, valeur = op.get("kind"), op.get("k") or [], op.get("v")
            if genre == 0 or (genre is None and "requests" in op):
                racine = valeur if genre == 0 else op
                continue
            if racine is None or not cles:
                continue
            try:
                noeud = racine
                for i, cle in enumerate(cles[:-1]):
                    if isinstance(noeud, dict) and noeud.get(cle) is None:
                        noeud[cle] = [] if isinstance(cles[i + 1], int) else {}
                    noeud = noeud[cle]
                fin = cles[-1]
                if genre == 1:
                    if isinstance(noeud, list) and fin == len(noeud):
                        noeud.append(valeur)
                    else:
                        noeud[fin] = valeur
                elif genre == 2:
                    if isinstance(noeud, dict) and not isinstance(noeud.get(fin), list):
                        noeud[fin] = []
                    liste = noeud[fin]
                    if isinstance(op.get("i"), int):
                        del liste[op["i"]:]
                    if valeur is not None:
                        liste.extend(valeur if isinstance(valeur, list) else [valeur])
                elif genre == 3:
                    del noeud[fin]
            except (KeyError, IndexError, TypeError):
                continue
    return racine if isinstance(racine, dict) else None


def lire_vscode(chemin: Path, dossier):
    try:
        doc = lire_vscode_json(chemin) if chemin.suffix == ".json" else rejouer(chemin)
    except OSError:
        return None
    if not doc:
        return None
    s = Session(str(doc.get("sessionId") or chemin.stem), "VS Code")
    s.dossier = dossier
    s.debut_session = date_ms(doc.get("creationDate"))
    cumul_session = [nombre(doc.get("sessionCopilotCredits"))]
    requetes = [r for r in doc.get("requests") or [] if isinstance(r, dict) and date_ms(r.get("timestamp"))]
    for r in sorted(requetes, key=lambda r: r["timestamp"]):
        debut = date_ms(r["timestamp"])
        resultat = dico(r.get("result"))
        meta = dico(resultat.get("metadata"))
        msg = r.get("message")
        s.ajouter_tour(debut, msg if isinstance(msg, str) else dico(msg).get("text"))
        tour = s.tours[-1]
        fin = date_ms(dico(r.get("modelState")).get("completedAt"))
        if fin is None:
            duree = nombre(dico(resultat.get("timings")).get("totalElapsed")) or nombre(r.get("elapsedMs"))
            fin = debut + timedelta(milliseconds=duree) if duree else None
        if fin is None:
            s.fins_inconnues += 1
        tour["fin"] = max(debut, fin or debut)
        attente = nombre(r.get("timeSpentWaiting"))
        if attente and tour["fin"] > debut:
            tour["attentes"].append((max(debut, tour["fin"] - timedelta(milliseconds=attente)), tour["fin"]))
        modele = meta.get("resolvedModel") or r.get("modelId")
        if isinstance(modele, str):
            nom = modele.split("/", 1)[-1]
            s.modeles[nom] = s.modeles.get(nom, 0) + 1
        credit = next((c for c in (nombre(o.get("copilotCredits")) for o in (resultat, meta, r)) if c is not None), None)
        cumul_session += [nombre(o.get("sessionCopilotCredits")) for o in (resultat, meta, r)]
        if credit is not None:
            s.credits.append((debut, credit))
        elif not (isinstance(r.get("modelId"), str) and "/" in r["modelId"] and not r["modelId"].startswith("copilot/")):
            s.credits_complets = False
        for part in r.get("response") or []:
            if not isinstance(part, dict):
                continue
            if part.get("kind") == "textEditGroup":
                uri = dico(part.get("uri"))
                p = uri.get("fsPath") or uri.get("path")
                if isinstance(p, str):
                    tour["fichiers"].append(p)
            terminal = dico(part.get("toolSpecificData"))
            if terminal.get("kind") == "terminal":
                cmd = terminal.get("command") or dico(terminal.get("commandLine")).get("original")
                if isinstance(cmd, str):
                    tour["commandes"].append(cmd)
    if not s.tours:
        return None
    cumuls = [c for c in cumul_session if c is not None]
    if cumuls:                          # total publié par VS Code pour la session : fait foi s'il est supérieur
        manque = max(cumuls) - sum(c for _, c in s.credits)
        if manque > 1e-9 or not s.credits:
            s.credits.append((s.tours[-1]["debut"], max(0.0, manque)))
        s.credits_complets = True
    return s


def lire_vscode_json(chemin: Path):
    try:
        doc = json.loads(chemin.read_text(encoding="utf-8", errors="replace"))
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def charger_sessions() -> list:
    sessions: dict = {}
    journaux = sorted((dossier_copilot() / "session-state").glob("*/events.jsonl"))
    ids, vus = {p.parent.name for p in journaux}, set()
    for p in journaux:
        s = lire_cli(p, ids, vus)
        if s:
            sessions[s.id] = s
    for base in dossiers_vscode():
        lots = [(base / "globalStorage" / "emptyWindowChatSessions", None)]
        for ws in sorted((base / "workspaceStorage").glob("*")):
            info = {}
            if (ws / "workspace.json").is_file():
                info = dico(lire_vscode_json(ws / "workspace.json"))
            lots.append((ws / "chatSessions", chemin_uri(info.get("folder"))))
        for dossier, projet in lots:
            # .jsonl d'abord : c'est le format actuel, le .json est l'ancien
            for p in sorted(dossier.glob("*.jsonl")) + sorted(dossier.glob("*.json")):
                s = lire_vscode(p, projet)
                if s and s.id not in sessions:
                    sessions[s.id] = s
    return sorted(sessions.values(), key=lambda s: s.debut)


# --------------------------------------------------------------------------- git et pull requests

def executer(cmd: list, dossier: str):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GH_PROMPT_DISABLED": "1", "GIT_OPTIONAL_LOCKS": "0"}
    try:
        r = subprocess.run(cmd, cwd=dossier, capture_output=True, timeout=30, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None


class Depots:
    def __init__(self):
        self.racines, self.prs, self.sans_pr = {}, {}, set()

    def racine(self, dossier):
        if dossier not in self.racines:
            r = executer(["git", "rev-parse", "--show-toplevel"], dossier) if dossier and os.path.isdir(dossier) else None
            self.racines[dossier] = r.strip() if r else None
        return self.racines[dossier]

    def commits(self, s: Session) -> list:
        racine = self.racine(s.dossier)
        if not racine:
            return []
        auteur = (executer(["git", "config", "user.email"], racine) or "").strip()
        if not auteur:
            return []
        brut = executer(["git", "log", "--branches", "--source", "--no-merges", "--fixed-strings", f"--author=<{auteur}>",
                         f"--since={s.debut.isoformat()}", f"--until={(s.fin + MARGE_COMMIT).isoformat()}",
                         "--format=%H%x1f%cI%x1f%S%x1f%s"], racine) or ""
        res = []
        for ligne in brut.splitlines():
            champs = ligne.split("\x1f", 3)
            quand = date_iso(champs[1]) if len(champs) == 4 else None
            if quand and any(t["debut"] <= quand <= t["fin"] + MARGE_COMMIT for t in s.tours):
                res.append({"hash": champs[0], "date": quand, "titre": masquer(champs[3]),
                            "branche": champs[2].replace("refs/heads/", "")})
        return res

    def pull_requests(self, s: Session, commits: list) -> list:
        racine = self.racine(s.dossier)
        if not racine:
            return []
        if racine not in self.prs:
            brut = executer(["gh", "pr", "list", "--author", "@me", "--state", "all", "--limit", "200", "--json",
                             "number,title,url,state,headRefName,createdAt,closedAt"], racine)
            try:
                self.prs[racine] = json.loads(brut) if brut else []
            except ValueError:
                brut = None
                self.prs[racine] = []
            if brut is None:
                self.sans_pr.add(racine)
        branches = ({c["branche"] for c in commits} | s.branches) - {"main", "master", "develop"}
        res = []
        for pr in self.prs[racine]:
            ferme = date_iso(pr.get("closedAt"))
            if pr.get("headRefName") in branches and (ferme is None or ferme >= s.debut):
                res.append({**pr, "title": masquer(str(pr.get("title") or ""))})
        return res


# --------------------------------------------------------------------------- commandes

def periode_mois(texte):
    maintenant = datetime.now()
    if texte:
        m = re.fullmatch(r"(\d{4})-(\d\d)", texte)
        if not m or not 1 <= int(m.group(2)) <= 12:
            sys.exit("Le mois s'écrit AAAA-MM, par exemple 2026-11.")
        a, mo = int(m.group(1)), int(m.group(2))
    else:
        a, mo = maintenant.year, maintenant.month
    debut = datetime(a, mo, 1).astimezone()
    fin = datetime(a + mo // 12, mo % 12 + 1, 1).astimezone()
    return f"{a:04d}-{mo:02d}", f"{MOIS_FR[mo - 1]} {a}", (debut, fin)


def active(s: Session, periode) -> bool:
    return any(periode[0] <= t["debut"] < periode[1] for t in s.tours)


def trouver(sessions: list, prefixe: str) -> Session:
    res = [s for s in sessions if s.id.startswith(prefixe)]
    if len(res) != 1:
        sys.exit("Aucune session ne correspond à cet identifiant." if not res else
                 "Plusieurs sessions commencent ainsi : donnez plus de caractères.")
    return res[0]


def fr(v: float, dec=0) -> str:
    return f"{v:,.{dec}f}".replace(",", "\u202f").replace(".", ",").replace("-", "−")


def duree(mn: float) -> str:
    signe, mn = ("−" if mn < -0.5 else ""), int(round(abs(mn)))
    return f"{signe}{mn} min" if mn < 60 else f"{signe}{fr(mn // 60)} h {mn % 60:02d}"


def usd(credits) -> str:
    if credits is None:
        return "non disponible"
    v = credits * USD_PAR_CREDIT
    return "< 0,01 $" if 0 < v < 0.005 else f"{fr(v, 2)} $"


def cmd_list(args, _config):
    _, libelle, periode = periode_mois(args.mois)
    notes = charger_notes()["sessions"]
    lignes = [s for s in charger_sessions() if active(s, periode)]
    if not lignes:
        print(f"Aucune session Copilot trouvée pour {libelle}.")
        print("Emplacements lus :", dossier_copilot() / "session-state", *dossiers_vscode(), sep="\n  ")
        return
    print(f"Sessions de {libelle} : {len(lignes)}\n")
    for s in lignes:
        n = notes.get(s.id)
        etat = STATUTS[n["statut"]] if n else "À DÉCRIRE"
        print(f"{s.id[:13]:<14} {s.debut.astimezone():%d/%m %H:%M}  {s.source:<12} {etat:<10} "
              f"{len(s.tours):>3} prompt(s)  {usd(credits_periode(s, periode)):>15}  {s.projet}")


def cmd_extract(args, _config):
    s = trouver(charger_sessions(), args.id)
    depots = Depots()
    commits = depots.commits(s)
    tours = s.tours
    omis = max(0, len(tours) - 40)
    if omis:
        tours = tours[:15] + tours[-25:]
    contenu = {
        "id": s.id, "source": s.source, "projet": s.projet, "branches": sorted(s.branches),
        "debut": s.debut.astimezone().strftime("%Y-%m-%d %H:%M"),
        "prompts_omis_au_milieu": omis,
        "tours": [{
            "prompt": couper(masquer(t["prompt"]), 1200),
            "fichiers_modifies": sorted({re.split(r"[\\/]", f)[-1] for f in t["fichiers"]})[:30],
            "commandes": [couper(masquer(c), 200) for c in t["commandes"][:15]],
        } for t in tours],
        "commits": [c["titre"] for c in commits],
        "pull_requests": [f"#{p['number']} {p['title']} ({p['state']})" for p in depots.pull_requests(s, commits)],
        "annotation_existante": charger_notes()["sessions"].get(s.id),
    }
    print(json.dumps(contenu, ensure_ascii=False, indent=2))


def cmd_annotate(args, _config):
    s = trouver(charger_sessions(), args.id)
    note = dico(lire_json(Path(args.fichier), None))
    erreurs = []
    if note.get("statut") not in STATUTS:
        erreurs.append("« statut » doit valoir abouti, partiel ou abandonne")
    for cle in ("titre", "resume"):
        if not isinstance(note.get(cle), str) or not note[cle].strip():
            erreurs.append(f"« {cle} » est obligatoire")
    estime = note.get("temps_sans_copilot_min")
    if estime is not None and nombre(estime) is None:
        erreurs.append("« temps_sans_copilot_min » doit être un nombre de minutes ou null")
    if erreurs:
        sys.exit("Note refusée : " + " ; ".join(erreurs) + ".")
    notes = charger_notes()
    notes["sessions"][s.id] = {
        "statut": note["statut"], "titre": masquer(note["titre"].strip()), "resume": masquer(note["resume"].strip()),
        "temps_sans_copilot_min": estime, "annote_le": datetime.now().astimezone().isoformat(timespec="seconds")}
    ecrire_json(dossier_donnees() / "annotations.json", notes)
    print(f"Session {s.id[:13]} enregistrée.")


def cmd_annotate_mois(args, _config):
    cle, libelle, _ = periode_mois(args.mois)
    texte = dico(lire_json(Path(args.fichier), None)).get("synthese")
    if not isinstance(texte, str) or not texte.strip():
        sys.exit("Note refusée : « synthese » est obligatoire.")
    notes = charger_notes()
    notes["mois"][cle] = masquer(texte.strip())
    ecrire_json(dossier_donnees() / "annotations.json", notes)
    print(f"Synthèse de {libelle} enregistrée.")


def analyser(sessions: list, notes: dict, config: dict, periode, depots: Depots) -> dict:
    """Calcule tous les chiffres du rapport. Le rendu HTML ne fait que les afficher."""
    plafond = timedelta(minutes=config["plafond_pause_min"])
    fiches = []
    for s in sessions:
        if not active(s, periode):
            continue
        commits = [c for c in depots.commits(s) if periode[0] <= c["date"] < periode[1] + MARGE_COMMIT]
        note = notes["sessions"].get(s.id)
        humain = s.intervalles_humains(plafond)
        f = {"s": s, "note": note, "humain_iv": humain, "agent_iv": s.intervalles_agent(),
             "humain": minutes(humain, periode), "agent": minutes(s.intervalles_agent(), periode),
             "credits": credits_periode(s, periode), "commits": commits,
             "prs": depots.pull_requests(s, commits),
             "prompts": sum(periode[0] <= t["debut"] < periode[1] for t in s.tours),
             "debut": min(t["debut"] for t in s.tours if periode[0] <= t["debut"] < periode[1]),
             "gain": None, "gain_autre_mois": False}
        if note:
            # une session abandonnée n'a rien fait gagner : son temps humain est une perte
            estime = 0 if note["statut"] == "abandonne" else note.get("temps_sans_copilot_min")
            if estime is not None:
                if max(t["debut"] for t in s.tours) < periode[1]:
                    f["gain"] = estime - minutes(humain)    # session entière, comptée une seule fois
                else:
                    f["gain_autre_mois"] = True
        fiches.append(f)

    def resumer(lot):
        credits = [f["credits"] for f in lot if f["credits"] is not None]
        gains = [f["gain"] for f in lot if f["gain"] is not None]
        return {"sessions": len(lot),
                "humain": minutes([i for f in lot for i in f["humain_iv"]], periode),
                "agent": minutes([i for f in lot for i in f["agent_iv"]], periode),
                "credits": sum(credits) if credits else None,
                "sans_credits": len(lot) - len(credits),
                "partiels": sum(f["credits"] is not None and not f["s"].credits_complets for f in lot),
                "commits": len({c["hash"] for f in lot for c in f["commits"]}),
                "prs": len({p["url"] for f in lot for p in f["prs"]}),
                "gain": sum(gains) if gains else None, "gain_n": len(gains)}

    projets: dict = {}
    for f in fiches:
        projets.setdefault(f["s"].projet, []).append(f)
    return {"fiches": fiches, "total": resumer(fiches),
            "projets": sorted(((n, resumer(l)) for n, l in projets.items()),
                              key=lambda x: -(x[1]["credits"] or 0)),
            "statuts": {k: sum(bool(f["note"]) and f["note"]["statut"] == k for f in fiches) for k in STATUTS},
            "a_decrire": sum(not f["note"] for f in fiches),
            "fins_inconnues": sum(f["s"].fins_inconnues for f in fiches)}


def cmd_report(args, config):
    cle, libelle, periode = periode_mois(args.mois)
    notes, depots = charger_notes(), Depots()
    r = analyser(charger_sessions(), notes, config, periode, depots)
    if not r["fiches"]:
        sys.exit(f"Aucune session Copilot trouvée pour {libelle} : rapport non créé.")
    sortie = Path(args.sortie) if args.sortie else dossier_donnees() / "rapports" / f"copilot-{cle}.html"
    sortie.parent.mkdir(parents=True, exist_ok=True)
    sortie.write_text(rendre(r, libelle, notes["mois"].get(cle), config, periode, bool(depots.sans_pr)), encoding="utf-8")
    t = r["total"]
    print(f"Rapport créé : {sortie}")
    print(f"{t['sessions']} sessions, temps humain {duree(t['humain'])}, coût {usd(t['credits'])}")
    if r["a_decrire"]:
        print(f"Attention : {r['a_decrire']} session(s) restent à décrire.")
    if t["sans_credits"] or t["partiels"]:
        print(f"Attention : coût absent pour {t['sans_credits']} session(s), incomplet pour {t['partiels']}.")


# --------------------------------------------------------------------------- rendu HTML

CSS = """
:root{--fond:#f9f9f7;--carte:#fff;--encre:#0b0b0b;--encre2:#52514e;--trait:#e1e0d9;--barre:#2a78d6;--alerte:#fdf3dc}
*{box-sizing:border-box}body{margin:0;background:var(--fond);color:var(--encre);font:16px/1.5 system-ui,"Segoe UI",sans-serif}
main{max-width:960px;margin:0 auto;padding:40px 24px}h1{font-size:30px;line-height:1.2;margin:0 0 4px}
h2{font-size:20px;margin:36px 0 12px}h3{font-size:17px;margin:0}p{margin:0 0 10px}.sous{color:var(--encre2)}
.intro{font-size:18px;margin:20px 0;max-width:70ch;white-space:pre-line}
.kpi{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin:24px 0}
.kpi div,.fiche{background:var(--carte);border:1px solid var(--trait);border-radius:8px;padding:16px}
.kpi b{display:block;font-size:26px;line-height:1.25;font-weight:600}.kpi span{display:block}.kpi small,.note{color:var(--encre2);font-size:14px}
.defile{overflow-x:auto}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:8px 10px;border-bottom:1px solid var(--trait);text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left;white-space:normal}th{font-size:14px;font-weight:600;color:var(--encre2)}
.b{display:inline-block;height:10px;background:var(--barre);border-radius:0 4px 4px 0;vertical-align:middle}.piste{display:inline-block;width:90px;margin-right:12px;text-align:left}
.alerte{background:var(--alerte);border-radius:8px;padding:12px 16px;margin:16px 0}
.fiche{margin:0 0 14px;break-inside:avoid}.tete{display:flex;justify-content:space-between;gap:16px;align-items:baseline}
.statut{border:1px solid var(--trait);border-radius:20px;padding:2px 10px;font-size:14px;white-space:nowrap}
.mesures{display:flex;flex-wrap:wrap;gap:4px 24px;margin:10px 0;font-size:15px}ul{margin:6px 0 0;padding-left:20px}li{overflow-wrap:anywhere}
a{color:#1c5cab}.methode li{margin-bottom:6px}
@media print{:root{--fond:#fff}body{font-size:12px}main{padding:0;max-width:none}.annexe{break-before:page}.kpi{grid-template-columns:repeat(4,1fr)}
.kpi b{font-size:20px}.kpi small,.note,th,.statut{font-size:11px}.mesures{font-size:12px}.intro{font-size:14px}h2{margin-top:22px}.b{print-color-adjust:exact;-webkit-print-color-adjust:exact}@page{margin:15mm}}
"""


def rendre(r, libelle, synthese, config, periode, sans_pr) -> str:
    e = lambda x: html.escape(str(x), quote=True)
    pluriel = lambda n, mot: f"{fr(n)} {mot}{'s' if n > 1 else ''}"
    t, st = r["total"], r["statuts"]
    o = []
    nom = f"{e(config['nom'])} · " if config["nom"] else ""
    o.append(f"<h1>Usage de GitHub Copilot, {e(libelle)}</h1>")
    encours = " · mois en cours, chiffres provisoires" if datetime.now().astimezone() < periode[1] else ""
    o.append(f'<p class="sous">{nom}généré le {datetime.now():%d/%m/%Y}{encours}</p>')
    if synthese:
        o.append(f'<p class="intro">{e(synthese)}</p>')

    cout_note = "valeur des AI credits consommés, au tarif public"
    manques = []
    if t["sans_credits"]:
        manques.append(f"absent pour {pluriel(t['sans_credits'], 'session')}")
    if t["partiels"]:
        manques.append(f"incomplet pour {pluriel(t['partiels'], 'session')}")
    if manques:
        cout_note += ". Minimum : coût " + " et ".join(manques)
    if t["gain"] is None:
        gain, gain_note = "non estimé", "aucune estimation déclarée"
    else:
        gain = ("+" if t["gain"] >= 0.5 else "") + duree(t["gain"])
        gain_note = f"hypothèse déclarée sur {fr(t['gain_n'])} session{'s' if t['gain_n'] > 1 else ''} sur {fr(t['sessions'])}"
    detail = [pluriel(n, k) for k, n in (("aboutie", st["abouti"]), ("partielle", st["partiel"]),
                                         ("abandonnée", st["abandonne"])) if n]
    if r["a_decrire"]:
        detail.append(f"{r['a_decrire']} à décrire")
    o.append('<div class="kpi">')
    for titre, valeur, note in (
            ("Sessions", fr(t["sessions"]), ", ".join(detail)),
            ("Temps humain actif", duree(t["humain"]), f"l'agent a travaillé {duree(t['agent'])}"),
            ("Coût Copilot", usd(t["credits"]), cout_note),
            ("Gain de temps estimé", gain, gain_note)):
        o.append(f"<div><span>{titre}</span><b>{e(valeur)}</b><small>{e(note)}</small></div>")
    o.append("</div>")
    if r["a_decrire"]:
        o.append(f'<p class="alerte">{pluriel(r["a_decrire"], "session")} sans description : '
                 "le coût et le temps sont comptés, mais pas le résultat.</p>")

    faits = [f for f in r["fiches"] if f["note"] and f["note"]["statut"] == "abouti"]
    if faits:
        o.append("<h2>Ce qui a été réalisé</h2><ul>")
        o += [f"<li>{e(f['note']['titre'])} <span class=\"note\">({e(f['s'].projet)})</span></li>" for f in faits]
        o.append("</ul>")

    o.append('<h2>Par projet</h2><div class="defile"><table><thead><tr><th scope="col">Projet</th><th scope="col">Sessions</th>'
             '<th scope="col">Temps humain</th><th scope="col">Commits</th><th scope="col">PR</th><th scope="col">Coût</th></tr></thead><tbody>')
    maxi = max((p["credits"] or 0 for _, p in r["projets"]), default=0)
    for nom_p, p in r["projets"]:
        larg = round(90 * (p["credits"] or 0) / maxi) if maxi else 0
        barre = f'<span class="piste"><i class="b" style="width:{larg}px"></i></span>'
        o.append(f"<tr><td>{e(nom_p)}</td><td>{p['sessions']}</td><td>{duree(p['humain'])}</td><td>{p['commits']}</td>"
                 f"<td>{'–' if sans_pr and not p['prs'] else p['prs']}</td><td>{barre}{e(usd(p['credits']))}</td></tr>")
    o.append("</tbody></table></div>")

    if t["gain"] is not None:
        o.append("<h2>Retour estimé</h2>")
        o.append(f"<p>Selon les estimations déclarées, Copilot a représenté <strong>{e(duree(t['gain']))}</strong> de gain net : "
                 "temps qu'aurait pris le travail sans Copilot, moins le temps humain réellement passé. "
                 "Les sessions abandonnées sont déduites.</p>")
        taux, change = config["taux_horaire_eur"], config["eur_par_usd"]
        if taux and change and t["credits"] is not None:
            valeur, cout = t["gain"] / 60 * taux, t["credits"] * USD_PAR_CREDIT * change
            o.append(f"<p>Au taux de {e(fr(taux, 2))} € par heure, ce temps vaut <strong>{e(fr(valeur))} €</strong>, "
                     f"pour {e(fr(cout, 2))} € de crédits sur l'ensemble du mois.</p>")
        o.append('<p class="note">C\'est une hypothèse et non une mesure : elle repose sur l\'appréciation de l\'utilisateur, '
                 "session par session. Le prix de la licence n'est pas inclus.</p>")

    o.append('<h2>Comment lire ces chiffres</h2><ul class="methode note">')
    o.append(f"<li><strong>Temps humain actif</strong> : temps entre la fin d'une réponse et le prompt suivant, plafonné à "
             f"{e(fr(config['plafond_pause_min']))} min, plus le temps de réponse aux demandes de l'agent. Les minutes passées sur "
             "plusieurs sessions en parallèle ne comptent qu'une fois dans les totaux. La relecture après la dernière réponse "
             "n'est pas mesurable et n'est pas comptée.</li>")
    o.append("<li><strong>Coût</strong> : AI credits enregistrés localement par Copilot, à 0,01 $ le crédit. L'abonnement en inclut "
             "déjà une partie : ce montant n'est donc pas forcément une dépense supplémentaire. Le rapport d'usage GitHub fait foi.</li>")
    o.append("<li><strong>Commits</strong> : ceux de l'utilisateur, faits dans le projet pendant une session ou dans les 30 min "
             "suivantes. Ils accompagnent la session, sans prouver que Copilot en est l'auteur.</li>")
    if sans_pr:
        o.append("<li><strong>PR</strong> : certaines n'ont pas pu être lues (« – »), car la commande gh est absente ou non connectée.</li>")
    if r["fins_inconnues"]:
        o.append(f"<li>{pluriel(r['fins_inconnues'], 'réponse')} sans heure de fin dans VS Code : le temps humain peut y être surestimé.</li>")
    o.append("</ul>")

    o.append('<section class="annexe"><h2>Annexe : fiches par session</h2>')
    for f in r["fiches"]:
        s, n = f["s"], f["note"]
        o.append(f'<article class="fiche"><div class="tete"><h3>{e(n["titre"] if n else "Session à décrire")}</h3>'
                 f'<span class="statut">{STATUTS[n["statut"]] if n else "À décrire"}</span></div>')
        modeles = ", ".join(sorted(s.modeles, key=s.modeles.get, reverse=True)[:3])
        o.append(f'<p class="note">{f["debut"].astimezone():%d/%m/%Y à %H:%M} · {e(s.projet)} · {s.source}'
                 f'{" · " + e(modeles) if modeles else ""} · {e(s.id[:13])}</p>')
        if n:
            o.append(f'<p style="white-space:pre-line">{e(n["resume"])}</p>')
        cout = usd(f["credits"]) + (" (incomplet)" if f["credits"] is not None and not s.credits_complets else "")
        o.append(f'<div class="mesures"><span>Temps humain : <b>{duree(f["humain"])}</b></span><span>Agent : <b>{duree(f["agent"])}</b></span>'
                 f'<span>Coût : <b>{e(cout)}</b></span><span>{pluriel(f["prompts"], "prompt")}</span>')
        if f["gain"] is not None:
            o.append(f'<span>Gain estimé : <b>{"+" if f["gain"] >= 0.5 else ""}{duree(f["gain"])}</b></span>')
        o.append("</div>")
        if f["gain_autre_mois"]:
            o.append('<p class="note">Session poursuivie le mois suivant : son gain est compté dans ce mois-là.</p>')
        if f["commits"] or f["prs"]:
            o.append("<ul>")
            for p in f["prs"]:
                url = p["url"] if str(p.get("url", "")).startswith("https://") else "#"
                etat = {"MERGED": "fusionnée", "OPEN": "ouverte", "CLOSED": "fermée"}.get(p["state"], p["state"])
                o.append(f'<li>PR <a href="{e(url)}">#{e(p["number"])}</a> {e(p["title"])} ({e(etat)})</li>')
            for c in f["commits"][:8]:
                o.append(f'<li><code>{e(c["hash"][:7])}</code> {e(c["titre"])}</li>')
            if len(f["commits"]) > 8:
                o.append(f"<li>et {pluriel(len(f['commits']) - 8, 'autre')} commits</li>")
            o.append("</ul>")
        o.append("</article>")
    o.append("</section>")
    return ('<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>Usage de GitHub Copilot, {e(libelle)}</title><style>{CSS}</style></head><body><main>{''.join(o)}</main></body></html>")


def main():
    for flux in (sys.stdout, sys.stderr):
        if hasattr(flux, "reconfigure"):
            flux.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Analyse des sessions GitHub Copilot")
    sp = p.add_subparsers(dest="commande", required=True)
    c = sp.add_parser("list", help="lister les sessions du mois")
    c.add_argument("--mois")
    c.set_defaults(f=cmd_list)
    c = sp.add_parser("extract", help="extrait filtré d'une session, pour rédiger son résumé")
    c.add_argument("id")
    c.set_defaults(f=cmd_extract)
    c = sp.add_parser("annotate", help="enregistrer la description d'une session")
    c.add_argument("id")
    c.add_argument("--fichier", required=True)
    c.set_defaults(f=cmd_annotate)
    c = sp.add_parser("annotate-mois", help="enregistrer la synthèse d'un mois")
    c.add_argument("mois")
    c.add_argument("--fichier", required=True)
    c.set_defaults(f=cmd_annotate_mois)
    c = sp.add_parser("report", help="créer le rapport HTML du mois")
    c.add_argument("--mois")
    c.add_argument("--sortie")
    c.set_defaults(f=cmd_report)
    args = p.parse_args()
    args.f(args, charger_config())


if __name__ == "__main__":
    main()
