"""Boucle d'un agent autonome.

Chaque pod = un agent. Il prend une tâche sur le board, discute avec un LLM
compatible OpenAI (vLLM, Ollama, llama.cpp server, LM Studio…) en mode tool-calling,
exécute les outils sans demander de validation (mode auto) et rend la tâche.
"""
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from openai import OpenAI

from board import Board
from schedule import Schedule

NAME = os.environ.get("POD_NAME") or os.environ.get("HOSTNAME", "agent-local")
POD_UID = os.environ.get("POD_UID")
ROLE = os.environ.get("AGENT_ROLE", "worker")
MODEL = os.environ.get("LLM_MODEL", "qwen2.5-coder:14b")
MAX_STEPS = int(os.environ.get("MAX_STEPS", "25"))
POLL = float(os.environ.get("POLL_SECONDS", "5"))
TEMPERATURE = float(os.environ.get("LLM_TEMPERATURE", "0.2"))
WORKDIR = Path(os.environ.get("WORKSPACE", "/workspace"))
SHELL_TIMEOUT = int(os.environ.get("SHELL_TIMEOUT", "120"))
SCHEDULE_CM = os.environ.get("SCHEDULE_CONFIGMAP", "work-schedule")

# Le SDK lit lui-même OPENAI_BASE_URL et OPENAI_API_KEY dans l'environnement.
# Une valeur factice si la clé est absente : beaucoup d'endpoints locaux n'en demandent pas.
llm = OpenAI(api_key=os.environ.get("OPENAI_API_KEY") or "none",
             timeout=float(os.environ.get("LLM_TIMEOUT", "600")))
board = Board()

ROLE_PROMPTS = {
    "planner": (
        "Tu es PLANIFICATEUR. Tu ne réalises pas le travail toi-même : tu découpes la tâche en "
        "2 à 6 sous-tâches concrètes, indépendantes et vérifiables, avec create_task (role=worker, "
        "description précise incluant le livrable attendu). Consulte list_tasks pour éviter les doublons. "
        "Termine avec finish(status='done', result=<le plan>)."
    ),
    "worker": (
        "Tu es OUVRIER. Tu réalises la tâche avec les outils (shell, fichiers) dans ton répertoire de travail. "
        "Si la tâche est trop grosse, crée des sous-tâches (role=worker) plutôt que de tout faire. "
        "Quand c'est terminé, appelle finish(status='review', result=...) : le result doit contenir le "
        "livrable ou son contenu essentiel (code, texte, chemins), car le relecteur ne voit pas forcément tes fichiers. "
        "Si tu es bloqué, finish(status='blocked') en expliquant pourquoi."
    ),
    "reviewer": (
        "Tu es RELECTEUR. Tu vérifies que le résultat répond à la description. Tu peux utiliser le shell "
        "pour tester. Si c'est bon : finish(status='done', result=<verdict>). Sinon : "
        "finish(status='todo', result=<le résultat d'origine>) et explique précisément les corrections "
        "dans comment ; la tâche repartira chez un ouvrier."
    ),
}

TOOLS = [
    {"type": "function", "function": {
        "name": "run_shell", "description": "Exécute une commande bash dans le répertoire de travail de la tâche.",
        "parameters": {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"]}}},
    {"type": "function", "function": {
        "name": "write_file", "description": "Écrit un fichier (chemin relatif au répertoire de travail).",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                       "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "read_file", "description": "Lit un fichier (chemin relatif au répertoire de travail).",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "list_tasks", "description": "Liste les tâches du kanban (id, titre, statut, rôle).",
        "parameters": {"type": "object", "properties": {"status": {"type": "string"}}}}},
    {"type": "function", "function": {
        "name": "create_task", "description": "Crée une tâche sur le kanban, pour un autre agent.",
        "parameters": {"type": "object", "properties": {
            "title": {"type": "string"}, "description": {"type": "string"},
            "role": {"type": "string", "enum": ["planner", "worker", "reviewer"]}},
            "required": ["title", "description"]}}},
    {"type": "function", "function": {
        "name": "comment", "description": "Ajoute un commentaire visible dans l'historique de la tâche.",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}}},
    {"type": "function", "function": {
        "name": "finish", "description": "Termine ton travail sur la tâche et la déplace dans une colonne.",
        "parameters": {"type": "object", "properties": {
            "status": {"type": "string", "enum": ["done", "review", "blocked", "todo"]},
            "result": {"type": "string"}}, "required": ["status", "result"]}}},
]


# ------------------------------------------------------------------ présence
class Presence:
    """Garde le Lease de l'agent à jour (heartbeat en tâche de fond)."""

    def __init__(self):
        self.state = dict(state="idle", task="", say="", tool="")
        self.lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True).start()

    def set(self, **kw):
        with self.lock:
            self.state.update(kw)
        self._push()

    def _push(self):
        with self.lock:
            s = dict(self.state)
        try:
            board.heartbeat(NAME, ROLE, pod_uid=POD_UID, **s)
        except Exception as e:  # le heartbeat ne doit jamais tuer l'agent
            print("heartbeat:", e, file=sys.stderr)

    def _loop(self):
        while True:
            time.sleep(10)
            self._push()


presence = Presence()
current = {"task": None}


def log(*a):
    print(f"[{NAME}]", *a, flush=True)


# ------------------------------------------------------------------ outils
def safe_path(base, p):
    full = (base / p).resolve()
    if not str(full).startswith(str(base.resolve())):
        raise ValueError("chemin hors du répertoire de travail")
    return full


def run_tool(task, wd, name, args):
    if name == "run_shell":
        r = subprocess.run(["bash", "-lc", args["command"]], cwd=wd, capture_output=True,
                           text=True, timeout=SHELL_TIMEOUT)
        out = (r.stdout + r.stderr)[-6000:]
        return f"exit={r.returncode}\n{out}"
    if name == "write_file":
        f = safe_path(wd, args["path"])
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(args["content"])
        return f"ok, {len(args['content'])} caractères écrits dans {args['path']}"
    if name == "read_file":
        return safe_path(wd, args["path"]).read_text()[:12000]
    if name == "list_tasks":
        ts = board.list_tasks()
        if args.get("status"):
            ts = [t for t in ts if t["status"] == args["status"]]
        return json.dumps([{k: t[k] for k in ("id", "title", "status", "role", "assignee")} for t in ts],
                          ensure_ascii=False)
    if name == "create_task":
        t = board.create_task(args["title"], args.get("description", ""), args.get("role", "worker"),
                              created_by=NAME, parent=task["id"])
        return f"tâche créée : {t['id']}"
    if name == "comment":
        board.update_task(task["id"], who=NAME, note=args["text"])
        return "ok"
    return f"outil inconnu : {name}"


# ------------------------------------------------------------------ travail
def describe(task):
    hist = "\n".join(f"- [{e['who']}] {e['msg']}" for e in task["log"][-15:])
    s = (f"Tâche {task['id']} : {task['title']}\n\nDescription :\n{task['description'] or '(aucune)'}\n\n"
         f"Historique :\n{hist}\n")
    if task["result"]:
        s += f"\nRésultat actuel :\n{task['result'][:8000]}\n"
    if task["parent"]:
        s += f"\nTâche parente : {task['parent']}\n"
    return s


def work(task):
    current["task"] = task["id"]
    wd = WORKDIR / task.get("parent", "") / task["id"] if task.get("parent") else WORKDIR / task["id"]
    wd.mkdir(parents=True, exist_ok=True)
    messages = [
        {"role": "system", "content": f"Tu es {NAME}, un agent autonome dans une équipe d'agents qui partagent "
                                      f"un kanban. {ROLE_PROMPTS.get(ROLE, ROLE_PROMPTS['worker'])} "
                                      f"Tu agis sans demander de validation humaine. Réponds en français. "
                                      f"Répertoire de travail : {wd}"},
        {"role": "user", "content": describe(task)},
    ]
    nudges = 0
    for step in range(MAX_STEPS):
        presence.set(state="thinking", task=task["id"], tool="")
        try:
            resp = llm.chat.completions.create(model=MODEL, messages=messages, tools=TOOLS,
                                               tool_choice="auto", temperature=TEMPERATURE)
        except Exception as e:
            log("LLM error:", e)
            presence.set(state="error", say=f"LLM injoignable : {e}"[:280])
            time.sleep(15)
            continue
        msg = resp.choices[0].message
        if msg.content:
            presence.set(say=msg.content.strip()[:280])
        calls = msg.tool_calls or []
        messages.append({"role": "assistant", "content": msg.content or "",
                         **({"tool_calls": [{"id": c.id, "type": "function",
                                             "function": {"name": c.function.name,
                                                          "arguments": c.function.arguments}}
                                            for c in calls]} if calls else {})})
        if not calls:
            nudges += 1
            if nudges > 3:
                break
            messages.append({"role": "user", "content": "Continue en utilisant les outils. "
                                                        "Appelle finish quand tu as terminé."})
            continue
        for c in calls:
            try:
                args = json.loads(c.function.arguments or "{}")
            except ValueError:
                args = {}
            name = c.function.name
            log(f"step {step} → {name}", str(args)[:200])
            if name == "finish":
                status = args.get("status", "review")
                if ROLE == "reviewer" and status == "review":
                    status = "done"
                board.update_task(task["id"], who=NAME, status=status, result=args.get("result", ""),
                                  note=f"terminé → {status}")
                presence.set(state="idle", task="", tool="", say=f"Fini : {task['title'][:80]}")
                current["task"] = None
                return
            presence.set(state="working", tool=name)
            try:
                out = run_tool(task, wd, name, args)
            except Exception as e:
                out = f"erreur : {e}"
            messages.append({"role": "tool", "tool_call_id": c.id, "content": str(out)[:8000]})
    board.update_task(task["id"], who=NAME, status="blocked",
                      note=f"abandon après {MAX_STEPS} étapes sans finish")
    presence.set(state="idle", task="", tool="", say="Je n'y arrive pas, tâche bloquée.")
    current["task"] = None


_sched = {"at": 0.0, "obj": Schedule(), "spec": None}


def schedule():
    """Plages du rôle, relues dans la ConfigMap toutes les 30 s (modifiable à chaud).

    Ordre : clé <rôle> de la ConfigMap, puis clé « default », puis env WORK_HOURS ; sinon toujours ouvert.
    Une config invalide est signalée dans les logs et la précédente reste en vigueur.
    """
    if time.time() - _sched["at"] < 30:
        return _sched["obj"]
    _sched["at"] = time.time()
    try:
        data = board.get_config(SCHEDULE_CM) or {}
    except Exception as e:
        log("schedule:", e)
        return _sched["obj"]
    spec = data.get(ROLE, data.get("default", os.environ.get("WORK_HOURS", "")))
    tz = data.get("timezone", os.environ.get("WORK_TZ", "Europe/Paris"))
    if (spec, tz) != _sched["spec"]:
        try:
            _sched["obj"] = Schedule(spec, tz)
            _sched["spec"] = (spec, tz)
            log(f"plages horaires : {spec or 'toujours'} ({tz})")
        except Exception as e:
            log(f"plages horaires invalides ({e}), je garde les précédentes")
    return _sched["obj"]


def shutdown(*_):
    log("arrêt demandé")
    if current["task"]:
        try:
            st = None if ROLE == "reviewer" else "todo"
            board.update_task(current["task"], who=NAME, status=st, release=True, note="agent arrêté, tâche remise")
        except Exception as e:
            log("release:", e)
    board.drop_agent(NAME)
    sys.exit(0)


def main():
    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    from_status = "review" if ROLE == "reviewer" else "todo"
    role_filter = None if ROLE == "reviewer" else ROLE
    log(f"démarrage rôle={ROLE} modèle={MODEL}")
    idle_since = time.time()
    last_reap = 0
    while True:
        if time.time() - last_reap > 30:
            last_reap = time.time()
            try:
                if n := board.requeue_orphans():
                    log(f"{n} tâche(s) orpheline(s) remise(s) en file")
            except Exception as e:
                log("reap:", e)
        sched = schedule()
        if not sched.is_open():
            # Hors plage : on ne prend rien de nouveau (une tâche en cours est toujours terminée).
            presence.set(state="offduty", task="", tool="", say=f"Hors horaires, {sched.describe_next()}")
            idle_since = time.time()
            time.sleep(max(POLL, 30))
            continue
        task = None
        try:
            task = board.claim(NAME, from_status, role_filter)
        except Exception as e:
            log("claim:", e)
        if task:
            log("tâche", task["id"], task["title"])
            presence.set(state="thinking", task=task["id"], say=f"Je prends : {task['title'][:100]}")
            try:
                work(task)
            except Exception as e:
                log("work:", e)
                board.update_task(task["id"], who=NAME, status="blocked", note=f"plantage agent : {e}")
            idle_since = time.time()
            continue
        presence.set(state="sleeping" if time.time() - idle_since > 60 else "idle", task="", tool="")
        time.sleep(POLL)


if __name__ == "__main__":
    main()
