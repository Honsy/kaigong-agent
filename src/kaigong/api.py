import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
import json
import os
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from kaigong.admin import router as admin_router
from kaigong.discovery import Candidate
from kaigong.platform import Platform
from kaigong.settings import required_env
from kaigong.store import AgentUnavailable, IdempotencyConflict, ProjectUnavailable, RunLimitExceeded, Store

bearer = HTTPBearer(auto_error=False)
AgentID = Annotated[str, Path(pattern=r"^[a-z][a-z0-9-]{0,62}$")]


@asynccontextmanager
async def lifespan(app: FastAPI):
    admin_token = required_env("KAIGONG_ADMIN_TOKEN")
    if len(admin_token) < 32:
        raise ValueError("KAIGONG_ADMIN_TOKEN must have at least 32 characters")
    app.state.admin_token = admin_token
    app.state.secure_cookie = os.getenv("KAIGONG_INSECURE_LOCAL_COOKIE") != "1"
    app.state.store = Store(required_env("KAIGONG_DATABASE_URL"))
    app.state.platform = Platform(app.state.store.pool)
    try:
        await app.state.store.pool.open(wait=True)
        yield
    finally:
        await app.state.store.pool.close()


app = FastAPI(title="Kaigong Agent", version="1.0.0", lifespan=lifespan, root_path=os.getenv("KAIGONG_PUBLIC_PREFIX", ""))
app.include_router(admin_router)


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input: str = Field(min_length=1, max_length=32000)


class AgentView(BaseModel):
    agent_id: str
    name: str
    revision: int


class RunView(BaseModel):
    id: UUID
    agent_id: str
    agent_revision: int
    status: str
    result: str | None
    usage: dict[str, int] | None
    error: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class AcceptedRun(RunView):
    status_url: str
    events_url: str


async def authenticate(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
):
    access = await request.app.state.platform.authenticate(credentials.credentials) if credentials else None
    if access is None:
        raise HTTPException(401, "Invalid project key", headers={"WWW-Authenticate": "Bearer"})
    return access


Access = Annotated[dict, Depends(authenticate)]


@app.get("/", include_in_schema=False)
async def index(request: Request):
    return RedirectResponse(request.scope.get("root_path", "") + "/admin/")


@app.get("/health")
async def health(request: Request):
    async with request.app.state.store.pool.connection() as db:
        await db.execute("SELECT 1 FROM project_keys LIMIT 1")
    return {"status": "ok"}


@app.get("/api/v1/agents", response_model=list[AgentView], tags=["agents"])
async def list_agents(request: Request, access: Access):
    return await request.app.state.platform.list_agents(access["project_id"])


@app.post("/api/v1/agents/{agent_id}/runs", status_code=202, response_model=AcceptedRun, tags=["runs"])
async def create_run(
    agent_id: AgentID,
    data: RunRequest,
    request: Request,
    access: Access,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=128)] = None,
):
    if not data.input.strip():
        raise HTTPException(422, "Task input must contain text")
    try:
        row = await request.app.state.store.create(access, agent_id, data.input, key)
    except AgentUnavailable:
        raise HTTPException(404, "Agent not available to this project") from None
    except ProjectUnavailable:
        raise HTTPException(401, "Invalid project key") from None
    except IdempotencyConflict:
        raise HTTPException(409, "Idempotency key already used for another task") from None
    except RunLimitExceeded:
        raise HTTPException(429, "Project run limit reached") from None
    base = request.scope.get("root_path", "") + f"/api/v1/runs/{row['id']}"
    return {**row, "status_url": base, "events_url": base + "/events"}


@app.get("/api/v1/runs/{run_id}", response_model=RunView, tags=["runs"])
async def get_run(run_id: UUID, request: Request, access: Access):
    row = await request.app.state.store.get(run_id, access["project_id"])
    if row is None:
        raise HTTPException(404, "Run not found")
    return row


@app.get(
    "/api/v1/runs/{run_id}/events", tags=["runs"], response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}}},
)
async def events(
    run_id: UUID,
    request: Request,
    access: Access,
    last_id: Annotated[int, Header(alias="Last-Event-ID", ge=0, le=2**63 - 1)] = 0,
):
    store = request.app.state.store
    if await store.get(run_id, access["project_id"]) is None:
        raise HTTPException(404, "Run not found")

    async def stream():
        after = last_id
        idle = 0
        yield ": connected\n\n"
        while not await request.is_disconnected():
            state, rows = await store.poll_events(run_id, after, access)
            for row in rows:
                after = row["id"]
                payload = json.dumps(row["payload"], ensure_ascii=False)
                yield f'id: {after}\nevent: {row["kind"]}\ndata: {payload}\n\n'
            if len(rows) == 100:
                continue
            if state in {"completed", "failed", "missing"}:
                return
            idle = 0 if rows else idle + 1
            if idle >= 20:
                yield ": heartbeat\n\n"
                idle = 0
            await asyncio.sleep(0.5)

    return StreamingResponse(
        stream(), media_type="text/event-stream",
        headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"},
    )


class FindingReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["pending", "published", "ignored"]


class Publication(BaseModel):
    model_config = ConfigDict(extra="forbid")
    summary: str = Field(min_length=12, max_length=220)
    body: str = Field(min_length=80, max_length=3000)
    previousDesc: str = Field(default="", max_length=256)
    previousBody: str = Field(default="", max_length=65000)


class FindingPayload(Candidate):
    product_key: str


class FindingView(BaseModel):
    id: UUID
    run_id: UUID
    status: Literal["pending", "publishing", "published", "ignored"]
    payload: FindingPayload
    publication: Publication | None
    created_at: datetime
    reviewed_at: datetime | None


@app.get("/api/v1/findings", response_model=list[FindingView], tags=["catalog findings"])
async def findings(
    request: Request, access: Access,
    status: Literal["pending", "published", "ignored"] = "pending",
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0, le=100000)] = 0,
):
    return await request.app.state.store.list_findings(access["project_id"], status, limit, offset)


@app.get("/api/v1/findings/{finding_id}", response_model=FindingView, tags=["catalog findings"])
async def finding(finding_id: UUID, request: Request, access: Access):
    row = await request.app.state.store.finding(access["project_id"], finding_id)
    if row is None:
        raise HTTPException(404, "Finding not found")
    return row


@app.put("/api/v1/findings/{finding_id}/review", response_model=FindingView, tags=["catalog findings"])
async def review_finding(finding_id: UUID, data: FindingReview, request: Request, access: Access):
    row = await request.app.state.store.review_finding(access["project_id"], finding_id, data.status)
    if row is None:
        existing = await request.app.state.store.finding(access["project_id"], finding_id)
        if existing is None:
            raise HTTPException(404, "Finding not found")
        raise HTTPException(409, "Finding was already reviewed")
    return row


@app.post("/api/v1/findings/{finding_id}/publication", response_model=FindingView, tags=["catalog findings"])
async def begin_publication(finding_id: UUID, data: Publication, request: Request, access: Access):
    if len(data.summary.strip()) < 12 or len(data.body.strip()) < 80:
        raise HTTPException(422, "Publication requires a summary and description")
    row = await request.app.state.store.begin_publication(
        access["project_id"], finding_id, data.model_dump(),
    )
    if row is None:
        existing = await request.app.state.store.finding(access["project_id"], finding_id)
        if existing is None:
            raise HTTPException(404, "Finding not found")
        raise HTTPException(409, "Finding was already reviewed")
    return row
