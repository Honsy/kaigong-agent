from hashlib import sha256
import secrets
from uuid import UUID, uuid4

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from kaigong.settings import AgentProfile


def digest(value: str) -> bytes:
    return sha256(value.encode()).digest()


class Platform:
    def __init__(self, pool):
        self.pool = pool

    async def authenticate(self, key: str) -> dict | None:
        if not key.startswith("kg_") or len(key) != 46:
            return None
        async with self.pool.connection() as db:
            cursor = await db.execute(
                """
                SELECT k.id, k.project_id FROM project_keys k JOIN projects p ON p.id = k.project_id
                WHERE k.secret_hash = %s AND k.revoked_at IS NULL AND p.enabled
                """,
                (digest(key),),
            )
            return await cursor.fetchone()

    async def list_agents(self, project_id: str) -> list[dict]:
        async with self.pool.connection() as db:
            cursor = await db.execute(
                """
                SELECT a.id AS agent_id, a.name, a.revision
                FROM agent_definitions a JOIN project_agents pa ON pa.agent_id = a.id
                WHERE pa.project_id = %s AND a.enabled ORDER BY a.id
                """,
                (project_id,),
            )
            return await cursor.fetchall()

    async def open_admin_session(self, owner: str) -> str:
        session = secrets.token_urlsafe(32)
        async with self.pool.connection() as db:
            await db.execute("DELETE FROM admin_sessions WHERE expires_at <= now()")
            await db.execute(
                "INSERT INTO admin_sessions VALUES (%s, %s, now() + interval '8 hours')",
                (digest(session), digest(owner)),
            )
            await self._audit(db, "session.login", "operator")
        return session

    async def check_admin_session(self, session: str, owner: str) -> bool:
        if not session or len(session) != 43:
            return False
        async with self.pool.connection() as db:
            cursor = await db.execute(
                """SELECT 1 FROM admin_sessions
                   WHERE secret_hash = %s AND owner_hash = %s AND expires_at > now()""",
                (digest(session), digest(owner)),
            )
            return await cursor.fetchone() is not None

    async def close_admin_session(self, session: str) -> None:
        async with self.pool.connection() as db:
            await db.execute("DELETE FROM admin_sessions WHERE secret_hash = %s", (digest(session),))

    async def dashboard(self) -> dict:
        async with self.pool.connection() as db:
            return {
                "agents": await (await db.execute("SELECT * FROM agent_definitions ORDER BY id")).fetchall(),
                "projects": await (await db.execute("""
                    SELECT p.*, ARRAY(SELECT pa.agent_id FROM project_agents pa
                                      WHERE pa.project_id = p.id ORDER BY pa.agent_id) AS agents
                    FROM projects p ORDER BY id
                    """)).fetchall(),
                "keys": await (await db.execute("""
                    SELECT id, project_id, name, prefix, revoked_at, created_at FROM project_keys
                    ORDER BY created_at DESC LIMIT 100
                    """)).fetchall(),
                "runs": await (await db.execute("""
                    SELECT id, agent, project_id, status, error, created_at, agent_revision,
                           CASE WHEN agent_profile->>'output' = 'discovery_candidates' THEN left(result, 80) END AS result,
                           agent_profile->>'model' AS model
                    FROM agent_runs ORDER BY created_at DESC LIMIT 50
                    """)).fetchall(),
                "audit": await (await db.execute("""
                    SELECT action, target, created_at FROM admin_audit ORDER BY id DESC LIMIT 20
                    """)).fetchall(),
            }

    async def run_detail(self, run_id: UUID) -> dict | None:
        async with self.pool.connection() as db:
            run = await (await db.execute("""
                SELECT id, project_id, agent AS agent_id, agent_revision, status, created_at,
                       started_at, finished_at, result, usage, error, input, agent_profile->>'model' AS model
                FROM agent_runs WHERE id = %s
            """, (run_id,))).fetchone()
            if run:
                run["events"] = await (await db.execute("""
                    SELECT kind, created_at, payload->>'status' AS status, payload->>'phase' AS phase,
                           payload->>'tool' AS tool, payload->>'reason' AS reason,
                           payload->>'name' AS name, payload->>'index' AS position,
                           payload->>'created' AS created, payload->>'verified' AS verified, payload->>'model' AS model
                    FROM agent_run_events WHERE run_id = %s
                    AND kind IN ('status', 'progress', 'tool_started', 'tool_finished', 'finding_rejected', 'findings')
                    ORDER BY id LIMIT 200
                """, (run_id,))).fetchall()
                run["model"] = next((e["model"] for e in run["events"] if e["model"]), run["model"])
            return run

    async def save_agent(self, agent_id: str, name: str, profile: AgentProfile, enabled: bool) -> None:
        async with self.pool.connection() as db:
            await db.execute(
                """
                INSERT INTO agent_definitions (id, name, profile, enabled) VALUES (%s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE
                SET name = EXCLUDED.name, profile = EXCLUDED.profile, enabled = EXCLUDED.enabled,
                    revision = agent_definitions.revision + 1, updated_at = now()
                """,
                (agent_id, name, Jsonb(profile.model_dump()), enabled),
            )
            await self._audit(db, "agent.save", agent_id)

    async def save_project(self, project_id: str, name: str, limit: int, enabled: bool) -> None:
        async with self.pool.connection() as db:
            await db.execute(
                """
                INSERT INTO projects (id, name, daily_run_limit, enabled) VALUES (%s, %s, %s, %s)
                ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name,
                    daily_run_limit = EXCLUDED.daily_run_limit, enabled = EXCLUDED.enabled
                """,
                (project_id, name, limit, enabled),
            )
            await self._audit(db, "project.save", project_id)

    async def grant(self, project_id: str, agent_id: str, enabled: bool) -> None:
        async with self.pool.connection() as db:
            if enabled:
                await db.execute(
                    "INSERT INTO project_agents VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    (project_id, agent_id),
                )
            else:
                await db.execute(
                    "DELETE FROM project_agents WHERE project_id = %s AND agent_id = %s",
                    (project_id, agent_id),
                )
            await self._audit(db, "agent.grant" if enabled else "agent.revoke", f"{project_id}/{agent_id}")

    async def create_key(self, project_id: str, name: str) -> str:
        secret = "kg_" + secrets.token_urlsafe(32)
        key_id = uuid4()
        async with self.pool.connection() as db:
            await db.execute(
                """
                INSERT INTO project_keys (id, project_id, name, secret_hash, prefix)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (key_id, project_id, name, digest(secret), secret[:12]),
            )
            await self._audit(db, "key.create", f"{project_id}/{key_id}")
        return secret

    async def revoke_key(self, key_id: UUID) -> bool:
        async with self.pool.connection() as db:
            cursor = await db.execute(
                "UPDATE project_keys SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL",
                (key_id,),
            )
            if cursor.rowcount:
                await self._audit(db, "key.revoke", str(key_id))
                return True
            return False

    @staticmethod
    async def _audit(db: AsyncConnection, action: str, target: str) -> None:
        await db.execute("INSERT INTO admin_audit (action, target) VALUES (%s, %s)", (action, target))
