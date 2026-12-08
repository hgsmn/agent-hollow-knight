"""Accès au « board » : tout est stocké dans des objets Kubernetes natifs.

- Tâche  = ConfigMap   (labels kanban/status, kanban/role, kanban/assignee)
- Agent  = Lease        (coordination.k8s.io, renouvelé = heartbeat, annotations = état)
- Rôle   = Deployment   (replicas = nombre d'agents de ce rôle, réglé dans les manifests)

Le verrouillage d'une tâche repose sur la concurrence optimiste de l'API server :
on remplace la ConfigMap avec son resourceVersion ; si un autre agent l'a prise
entre-temps, l'API répond 409 et on passe à la suivante.
"""
import datetime as dt
import json
import os
import uuid

from kubernetes import client, config
from kubernetes.client.rest import ApiException

PART_OF = "app.kubernetes.io/part-of"
APP = "hollow-agents"
STATUSES = ["todo", "doing", "review", "done", "blocked"]
ROLES = ["planner", "worker", "reviewer"]
LEASE_SECONDS = 45


def load_config():
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()


def namespace():
    ns = os.environ.get("NAMESPACE")
    if ns:
        return ns
    try:
        with open("/var/run/secrets/kubernetes.io/serviceaccount/namespace") as f:
            return f.read().strip()
    except OSError:
        return "hollow-agents"


def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(t=None):
    return (t or now()).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def label_safe(v):
    v = "".join(c if c.isalnum() or c in "-_." else "-" for c in v)[:63]
    return v.strip("-_.") or "x"


class Board:
    def __init__(self, ns=None):
        load_config()
        self.ns = ns or namespace()
        self.core = client.CoreV1Api()
        self.coord = client.CoordinationV1Api()

    # ------------------------------------------------------------ tâches
    @staticmethod
    def to_task(cm):
        d, lab = cm.data or {}, cm.metadata.labels or {}
        try:
            log = json.loads(d.get("log", "[]"))
        except ValueError:
            log = []
        return {
            "id": cm.metadata.name,
            "title": d.get("title", ""),
            "description": d.get("description", ""),
            "status": lab.get("kanban/status", "todo"),
            "role": lab.get("kanban/role", "worker"),
            "assignee": lab.get("kanban/assignee", ""),
            "created_by": d.get("created_by", "human"),
            "parent": d.get("parent", ""),
            "result": d.get("result", ""),
            "log": log,
            "created": cm.metadata.creation_timestamp.isoformat() if cm.metadata.creation_timestamp else "",
            "updated": d.get("updated", ""),
        }

    def _list(self, selector=""):
        sel = f"{PART_OF}={APP},kanban/type=task" + (f",{selector}" if selector else "")
        items = self.core.list_namespaced_config_map(self.ns, label_selector=sel).items
        return sorted(items, key=lambda c: c.metadata.creation_timestamp)

    def list_tasks(self):
        return [self.to_task(c) for c in self._list()]

    def get_task(self, task_id):
        return self.to_task(self.core.read_namespaced_config_map(task_id, self.ns))

    def create_task(self, title, description="", role="worker", created_by="human", parent="", status="todo"):
        if role not in ROLES:
            role = "worker"
        if status not in STATUSES:
            status = "todo"
        name = "task-" + uuid.uuid4().hex[:8]
        body = client.V1ConfigMap(
            metadata=client.V1ObjectMeta(
                name=name,
                labels={PART_OF: APP, "kanban/type": "task", "kanban/status": status, "kanban/role": role},
            ),
            data={
                "title": title[:300],
                "description": description,
                "created_by": created_by,
                "parent": parent,
                "result": "",
                "updated": iso(),
                "log": json.dumps([{"t": iso(), "who": created_by, "msg": "tâche créée"}], ensure_ascii=False),
            },
        )
        return self.to_task(self.core.create_namespaced_config_map(self.ns, body))

    @staticmethod
    def _append_log(cm, who, msg, keep=60):
        try:
            log = json.loads(cm.data.get("log", "[]"))
        except ValueError:
            log = []
        log.append({"t": iso(), "who": who, "msg": msg[:2000]})
        cm.data["log"] = json.dumps(log[-keep:], ensure_ascii=False)
        cm.data["updated"] = iso()

    def claim(self, agent, from_status, role=None):
        """Prend atomiquement la plus ancienne tâche libre. Renvoie la tâche ou None."""
        sel = f"kanban/status={from_status},!kanban/assignee"
        if role:
            sel += f",kanban/role={role}"
        for cm in self._list(sel):
            cm.data = cm.data or {}
            cm.metadata.labels["kanban/assignee"] = label_safe(agent)
            if from_status == "todo":
                cm.metadata.labels["kanban/status"] = "doing"
            self._append_log(cm, agent, f"prise en charge ({from_status})")
            try:
                return self.to_task(self.core.replace_namespaced_config_map(cm.metadata.name, self.ns, cm))
            except ApiException as e:
                if e.status in (404, 409):  # un autre agent a été plus rapide
                    continue
                raise
        return None

    def update_task(self, task_id, who="human", status=None, result=None, note=None,
                    release=False, title=None, description=None, role=None):
        for _ in range(8):
            cm = self.core.read_namespaced_config_map(task_id, self.ns)
            cm.data = cm.data or {}
            labels = cm.metadata.labels
            if status:
                labels["kanban/status"] = status
            if role in ROLES:
                labels["kanban/role"] = role
            if release or status in ("todo", "done", "blocked", "review"):
                labels.pop("kanban/assignee", None)
            if result is not None:
                cm.data["result"] = result[:200_000]
            if title:
                cm.data["title"] = title
            if description is not None:
                cm.data["description"] = description
            msg = note or (f"→ {status}" if status else None)
            if msg:
                self._append_log(cm, who, msg)
            try:
                return self.to_task(self.core.replace_namespaced_config_map(task_id, self.ns, cm))
            except ApiException as e:
                if e.status != 409:
                    raise
        raise RuntimeError(f"conflits répétés sur {task_id}")

    def delete_task(self, task_id):
        self.core.delete_namespaced_config_map(task_id, self.ns)

    def requeue_orphans(self):
        """Libère les tâches assignées à un agent dont le Lease a expiré (pod mort)."""
        alive = {label_safe(a["name"]) for a in self.list_agents() if a["alive"]}
        n = 0
        for cm in self._list("kanban/assignee"):
            who = cm.metadata.labels.get("kanban/assignee")
            if who in alive:
                continue
            st = cm.metadata.labels.get("kanban/status")
            try:
                self.update_task(cm.metadata.name, who="système",
                                 status="todo" if st == "doing" else None, release=True,
                                 note=f"agent {who} disparu, tâche remise en file")
                n += 1
            except ApiException:
                pass
        return n

    def get_config(self, name):
        """Data d'une ConfigMap de configuration, ou None si elle n'existe pas."""
        try:
            return self.core.read_namespaced_config_map(name, self.ns).data or {}
        except ApiException as e:
            if e.status == 404:
                return None
            raise

    # ------------------------------------------------------------ agents
    def heartbeat(self, agent, role, state, task="", say="", tool="", pod_uid=None):
        name = "agent-" + label_safe(agent)
        meta = {
            "name": name,
            "labels": {PART_OF: APP, "kanban/type": "agent", "kanban/role": role},
            "annotations": {"kanban/state": state, "kanban/task": task,
                            "kanban/say": say[:280], "kanban/tool": tool},
        }
        if pod_uid:  # le Lease est garbage-collecté avec le pod
            meta["ownerReferences"] = [{"apiVersion": "v1", "kind": "Pod", "name": agent,
                                        "uid": pod_uid, "blockOwnerDeletion": False}]
        body = {"metadata": meta, "spec": {"holderIdentity": agent, "leaseDurationSeconds": LEASE_SECONDS,
                                           "renewTime": iso()}}
        try:
            self.coord.patch_namespaced_lease(name, self.ns, body)
        except ApiException as e:
            if e.status != 404:
                raise
            body["spec"]["acquireTime"] = iso()
            self.coord.create_namespaced_lease(self.ns, body)

    def drop_agent(self, agent):
        try:
            self.coord.delete_namespaced_lease("agent-" + label_safe(agent), self.ns)
        except ApiException:
            pass

    def list_agents(self):
        out = []
        sel = f"{PART_OF}={APP},kanban/type=agent"
        for l in self.coord.list_namespaced_lease(self.ns, label_selector=sel).items:
            a = l.metadata.annotations or {}
            renew = l.spec.renew_time
            dur = l.spec.lease_duration_seconds or LEASE_SECONDS
            alive = bool(renew) and (now() - renew).total_seconds() < dur
            out.append({
                "name": l.spec.holder_identity or l.metadata.name,
                "role": (l.metadata.labels or {}).get("kanban/role", "worker"),
                "state": a.get("kanban/state", "idle") if alive else "gone",
                "task": a.get("kanban/task", ""),
                "say": a.get("kanban/say", ""),
                "tool": a.get("kanban/tool", ""),
                "alive": alive,
                "renew": renew.isoformat() if renew else "",
            })
        return sorted(out, key=lambda x: (x["role"], x["name"]))
