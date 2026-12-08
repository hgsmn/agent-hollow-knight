"""API + front du dashboard. Lit et écrit directement les objets Kubernetes."""
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from kubernetes.client.rest import ApiException
from pydantic import BaseModel

from board import ROLES, STATUSES, Board

app = FastAPI(title="Hollow Agents")
board = Board()
STATIC = Path(__file__).parent / "static"


class NewTask(BaseModel):
    title: str
    description: str = ""
    role: str = "worker"


class TaskPatch(BaseModel):
    status: str | None = None
    role: str | None = None
    note: str | None = None


def api_error(e: ApiException):
    raise HTTPException(status_code=e.status or 500, detail=e.reason)


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/state")
def state():
    try:
        return {"tasks": board.list_tasks(), "agents": board.list_agents(),
                "statuses": STATUSES, "namespace": board.ns}
    except ApiException as e:
        api_error(e)


@app.post("/api/tasks")
def create(t: NewTask):
    if not t.title.strip():
        raise HTTPException(400, "titre vide")
    return board.create_task(t.title.strip(), t.description, t.role if t.role in ROLES else "worker", "human")


@app.patch("/api/tasks/{task_id}")
def patch(task_id: str, p: TaskPatch):
    if p.status and p.status not in STATUSES:
        raise HTTPException(400, "statut inconnu")
    try:
        return board.update_task(task_id, who="human", status=p.status, role=p.role, note=p.note,
                                 release=p.status is not None)
    except ApiException as e:
        api_error(e)


@app.delete("/api/tasks/{task_id}")
def delete(task_id: str):
    try:
        board.delete_task(task_id)
    except ApiException as e:
        api_error(e)
    return {"ok": True}


@app.get("/healthz")
def healthz():
    return {"ok": True}
