from typing import Any
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool


VISIBLE_COLUMNS = "id, agent AS agent_id, agent_revision, status, result, usage, error, created_at, started_at, finished_at"


class IdempotencyConflict(Exception):
    pass


class AgentUnavailable(Exception):
    pass


class ProjectUnavailable(Exception):
    pass


class RunLimitExceeded(Exception):
    pass


class Store:
    def __init__(self, dsn: str):
        self.pool = AsyncConnectionPool(
            dsn, min_size=1, max_size=8, open=False, kwargs={"row_factory": dict_row},
        )

    async def create(self, access: dict, agent: str, task: str, key: str | None) -> dict:
        project = access["project_id"]
        async with self.pool.connection() as db:
            cursor = await db.execute(
                """
                SELECT p.daily_run_limit FROM projects p
                WHERE p.id = %s AND p.enabled AND (
                    %s::uuid IS NULL OR EXISTS (
                        SELECT 1 FROM project_keys WHERE id = %s AND project_id = p.id AND revoked_at IS NULL
                        FOR SHARE
                    )
                )
                FOR UPDATE OF p
                """,
                (project, access["id"], access["id"]),
            )
            limit = await cursor.fetchone()
            if limit is None:
                raise ProjectUnavailable

            if key is not None:
                cursor = await db.execute(
                    f"""SELECT {VISIBLE_COLUMNS}, input FROM agent_runs
                        WHERE project_id = %s AND request_key = %s""",
                    (project, key),
                )
                existing = await cursor.fetchone()
                if existing is not None:
                    if existing.pop("input") != task or existing["agent_id"] != agent:
                        raise IdempotencyConflict
                    return existing

            cursor = await db.execute(
                """
                SELECT a.profile, a.revision FROM agent_definitions a
                JOIN project_agents pa ON pa.agent_id = a.id
                WHERE a.id = %s AND pa.project_id = %s AND a.enabled
                """,
                (agent, project),
            )
            definition = await cursor.fetchone()
            if definition is None:
                raise AgentUnavailable

            cursor = await db.execute(
                """SELECT count(*) AS used FROM agent_runs
                   WHERE project_id = %s AND created_at >= now() - interval '24 hours'""",
                (project,),
            )
            if (await cursor.fetchone())["used"] >= limit["daily_run_limit"]:
                raise RunLimitExceeded

            cursor = await db.execute(
                f"""
                INSERT INTO agent_runs (id, project_id, agent, agent_revision, agent_profile, input, request_key)
                VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING {VISIBLE_COLUMNS}
                """,
                (uuid4(), project, agent, definition["revision"], Jsonb(definition["profile"]), task, key),
            )
            row = await cursor.fetchone()
            await self._append(db, row["id"], "status", {"status": "queued"})
            return row

    async def get(self, run_id: UUID, project: str | None = None) -> dict | None:
        async with self.pool.connection() as db:
            if project is None:
                cursor = await db.execute(
                    f"SELECT {VISIBLE_COLUMNS} FROM agent_runs WHERE id = %s", (run_id,),
                )
            else:
                cursor = await db.execute(
                    f"SELECT {VISIBLE_COLUMNS} FROM agent_runs WHERE id = %s AND project_id = %s",
                    (run_id, project),
                )
            return await cursor.fetchone()

    async def poll_events(self, run_id: UUID, after: int, access: dict) -> tuple[str, list[dict]]:
        async with self.pool.connection() as db:
            cursor = await db.execute(
                """
                SELECT r.status FROM agent_runs r JOIN projects p ON r.project_id = p.id
                JOIN project_keys k ON k.project_id = p.id
                WHERE r.id = %s AND p.id = %s AND k.id = %s AND p.enabled AND k.revoked_at IS NULL
                """,
                (run_id, access["project_id"], access["id"]),
            )
            run = await cursor.fetchone()
            if run is None:
                return "missing", []
            cursor = await db.execute(
                """
                SELECT id, kind, payload FROM agent_run_events
                WHERE run_id = %s AND id > %s ORDER BY id LIMIT 100
                """,
                (run_id, after),
            )
            return run["status"], await cursor.fetchall()

    async def claim(self, lease_seconds: int) -> dict | None:
        async with self.pool.connection() as db:
            cursor = await db.execute(
                """
                WITH next_run AS (
                    SELECT id FROM agent_runs WHERE status = 'queued'
                    ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                UPDATE agent_runs AS run
                SET status = 'running', started_at = now(),
                    lease_until = now() + %s * interval '1 second'
                FROM next_run WHERE run.id = next_run.id
                RETURNING run.id, run.agent, run.input, run.agent_profile, run.project_id
                """,
                (lease_seconds,),
            )
            row = await cursor.fetchone()
            if row is not None:
                await self._append(db, row["id"], "status", {"status": "running"})
            return row

    async def record(self, run_id: UUID, kind: str, payload: dict[str, Any]) -> None:
        async with self.pool.connection() as db:
            cursor = await db.execute(
                """
                SELECT id FROM agent_runs
                WHERE id = %s AND status = 'running' AND lease_until > now()
                FOR UPDATE
                """,
                (run_id,),
            )
            if await cursor.fetchone() is None:
                raise RuntimeError("Run has lost its lease")
            await self._append(db, run_id, kind, payload)

    async def finish(
        self, run_id: UUID, *, result: str | None = None, error: str | None = None,
        findings: list[dict] | None = None, usage: dict | None = None,
    ) -> None:
        status = "failed" if error is not None else "completed"
        async with self.pool.connection() as db:
            cursor = await db.execute(
                """
                UPDATE agent_runs
                SET status = %s, result = %s, error = %s, usage = %s, finished_at = now(), lease_until = NULL
                WHERE id = %s AND status = 'running' AND lease_until > now()
                RETURNING project_id
                """,
                (status, result, error, Jsonb(usage) if usage is not None else None, run_id),
            )
            run = await cursor.fetchone()
            if run is None:
                return
            new_count = 0
            if findings:
                for finding in findings:
                    cursor = await db.execute(
                        """
                        INSERT INTO catalog_findings (id, project_id, run_id, product_key, kind, published_on, payload)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (project_id, product_key, kind, published_on) DO NOTHING
                        """,
                        (uuid4(), run["project_id"], run_id, finding["product_key"], finding["kind"],
                         finding["published_on"], Jsonb(finding)),
                    )
                    new_count += cursor.rowcount
            if findings is not None:
                await self._append(db, run_id, "findings", {"created": new_count, "verified": len(findings)})
            await self._append(db, run_id, "status", {"status": status, "error": error})

    async def expire(self) -> None:
        error = "The worker stopped before the run finished."
        async with self.pool.connection() as db:
            await db.execute(
                """
                WITH expired AS (
                    UPDATE agent_runs
                    SET status = 'failed', error = %s, finished_at = now(), lease_until = NULL
                    WHERE status = 'running' AND lease_until <= now()
                    RETURNING id
                )
                INSERT INTO agent_run_events (run_id, kind, payload)
                SELECT id, 'status', jsonb_build_object('status', 'failed', 'error', %s::text)
                FROM expired
                """,
                (error, error),
            )

    async def list_findings(self, project: str, status: str, limit: int, offset: int) -> list[dict]:
        async with self.pool.connection() as db:
            cursor = await db.execute(
                """
                SELECT id, run_id, status, payload, publication, created_at, reviewed_at FROM catalog_findings
                WHERE project_id = %s AND (status = %s OR (%s = 'pending' AND status = 'publishing'))
                ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s
                """,
                (project, status, status, limit, offset),
            )
            return await cursor.fetchall()

    async def finding(self, project: str, finding_id: UUID) -> dict | None:
        async with self.pool.connection() as db:
            cursor = await db.execute(
                """SELECT id, run_id, status, payload, publication, created_at, reviewed_at
                   FROM catalog_findings WHERE project_id = %s AND id = %s""",
                (project, finding_id),
            )
            return await cursor.fetchone()

    async def begin_publication(self, project: str, finding_id: UUID, publication: dict) -> dict | None:
        async with self.pool.connection() as db:
            cursor = await db.execute(
                """
                UPDATE catalog_findings SET status = 'publishing', publication = %s
                WHERE project_id = %s AND id = %s AND status = 'pending'
                RETURNING id, run_id, status, payload, publication, created_at, reviewed_at
                """,
                (Jsonb(publication), project, finding_id),
            )
            row = await cursor.fetchone()
            if row is not None:
                return row
            cursor = await db.execute(
                """SELECT id, run_id, status, payload, publication, created_at, reviewed_at
                   FROM catalog_findings WHERE project_id = %s AND id = %s AND status = 'publishing'""",
                (project, finding_id),
            )
            return await cursor.fetchone()

    async def review_finding(self, project: str, finding_id: UUID, status: str) -> dict | None:
        original = "pending" if status == "ignored" else "publishing"
        async with self.pool.connection() as db:
            cursor = await db.execute(
                """
                UPDATE catalog_findings
                SET status = %s, reviewed_at = CASE WHEN %s = 'pending' THEN NULL ELSE COALESCE(reviewed_at, now()) END,
                    publication = CASE WHEN %s = 'pending' THEN NULL ELSE publication END
                WHERE project_id = %s AND id = %s AND status IN (%s, %s)
                RETURNING id, run_id, status, payload, publication, created_at, reviewed_at
                """,
                (status, status, status, project, finding_id, original, status),
            )
            return await cursor.fetchone()

    @staticmethod
    async def _append(db: AsyncConnection, run_id: UUID, kind: str, payload: dict) -> None:
        await db.execute(
            "INSERT INTO agent_run_events (run_id, kind, payload) VALUES (%s, %s, %s)",
            (run_id, kind, Jsonb(payload)),
        )
