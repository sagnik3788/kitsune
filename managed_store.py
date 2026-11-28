import hashlib
import asyncio
import uuid

from db import get_pool
from engine import managed_transition

MAX_CHECKPOINT = 8 * 1024 * 1024
MAX_ATTEMPTS = 3
LEASE_SECONDS = 60


class StoreError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


async def init_managed_schema(conn):
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS managed_runs (
            run_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL,
            template_version TEXT NOT NULL, phase TEXT NOT NULL,
            checkpoint BYTEA, checkpoint_hash TEXT,
            status TEXT NOT NULL DEFAULT 'created', exit_code INTEGER,
            output TEXT NOT NULL DEFAULT '', epoch BIGINT NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0, lease_until TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp()
        )
    """)
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS managed_events (
            run_id TEXT NOT NULL REFERENCES managed_runs(run_id),
            seq BIGINT GENERATED ALWAYS AS IDENTITY,
            event TEXT NOT NULL, data JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (run_id, seq)
        )
    """)
    await conn.execute("""
            CREATE TABLE IF NOT EXISTS managed_jobs (
            run_id TEXT PRIMARY KEY REFERENCES managed_runs(run_id),
            state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            epoch BIGINT NOT NULL DEFAULT 0, lease_until TIMESTAMPTZ,
            checkpoint_hash TEXT NOT NULL
        )
    """)
    await conn.execute("CREATE INDEX IF NOT EXISTS managed_jobs_claim ON managed_jobs(state, lease_until)")


def _public(row):
    return {key: row[key] for key in ("run_id", "phase", "template_version", "checkpoint_hash", "status", "exit_code", "output")}


async def create_run(owner_id: str) -> dict:
    pool = await get_pool()
    run_id = str(uuid.uuid4())
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("INSERT INTO managed_runs(run_id, owner_id, template_version, phase) VALUES($1,$2,'kitsune-v1/1','implement') RETURNING *", run_id, owner_id)
        await conn.execute("INSERT INTO managed_events(run_id,event) VALUES($1,'created')", run_id)
    return _public(row)


async def get_run(run_id: str, owner_id: str) -> dict | None:
    pool = await get_pool()
    row = await pool.fetchrow("SELECT run_id, phase, template_version, checkpoint_hash, status, exit_code, output FROM managed_runs WHERE run_id=$1 AND owner_id=$2", run_id, owner_id)
    return _public(row) if row else None


async def enqueue_test(run_id, owner_id, checkpoint: bytes) -> dict:
    if not isinstance(checkpoint, bytes) or len(checkpoint) > MAX_CHECKPOINT:
        raise StoreError(413, "checkpoint must be bytes within the size limit")
    digest = hashlib.sha256(checkpoint).hexdigest()
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT * FROM managed_runs WHERE run_id=$1 AND owner_id=$2 FOR UPDATE", run_id, owner_id)
        if not row:
            raise StoreError(404, "run not found")
        if row["phase"] != "test" and not (row["phase"] == "ready_for_review" and row["checkpoint_hash"] == digest):
            raise StoreError(409, "run is not in test phase")
        if row["checkpoint_hash"] is not None and row["checkpoint_hash"] != digest:
            raise StoreError(409, "checkpoint cannot be replaced")
        if row["checkpoint_hash"] is None:
            await conn.execute("UPDATE managed_runs SET checkpoint=$2, checkpoint_hash=$3, status='queued', updated_at=clock_timestamp() WHERE run_id=$1", run_id, checkpoint, digest)
            await conn.execute("INSERT INTO managed_jobs(run_id,state,checkpoint_hash) VALUES($1,'queued',$2)", run_id, digest)
            await conn.execute("INSERT INTO managed_events(run_id,event,data) VALUES($1,'test_enqueued',jsonb_build_object('checkpoint_hash',$2::text))", run_id, digest)
    return await get_run(run_id, owner_id)


async def claim_test() -> dict | None:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        expired = await conn.fetch("""SELECT run_id, epoch, attempts FROM managed_jobs
            WHERE state='running' AND lease_until<=clock_timestamp()
            ORDER BY run_id FOR UPDATE SKIP LOCKED""")
        for item in expired:
            run = await conn.fetchrow("SELECT epoch FROM managed_runs WHERE run_id=$1 FOR UPDATE", item["run_id"])
            terminal = item["attempts"] >= MAX_ATTEMPTS
            state = "lost" if terminal else "queued"
            await conn.execute("UPDATE managed_jobs SET state=$2, lease_until=NULL WHERE run_id=$1", item["run_id"], state)
            await conn.execute("UPDATE managed_runs SET status=$3, lease_until=NULL, updated_at=clock_timestamp() WHERE run_id=$1 AND epoch=$2", item["run_id"], item["epoch"], "failed" if terminal else "queued")
            await conn.execute("INSERT INTO managed_events(run_id,event,data) VALUES($1,'attempt_lost',jsonb_build_object('epoch',$2::bigint,'reason',$3::text,'terminal',$4::boolean))", item["run_id"], item["epoch"], "lease_expired", terminal)
        job = await conn.fetchrow("""SELECT j.run_id FROM managed_jobs j
            WHERE (j.state='queued' OR (j.state='running' AND j.lease_until<=clock_timestamp()))
            AND j.attempts < $1 ORDER BY j.run_id
            FOR UPDATE OF j SKIP LOCKED LIMIT 1""", MAX_ATTEMPTS)
        if not job:
            return None
        run_id = job["run_id"]
        run = await conn.fetchrow("SELECT run_id, checkpoint, checkpoint_hash, epoch FROM managed_runs WHERE run_id=$1 FOR UPDATE", run_id)
        row = await conn.fetchrow("UPDATE managed_jobs SET state='running', attempts=attempts+1, epoch=epoch+1, lease_until=clock_timestamp()+($2::double precision * interval '1 second') WHERE run_id=$1 RETURNING *", run_id, LEASE_SECONDS)
        await conn.execute("UPDATE managed_runs SET status='running', epoch=$2, attempts=$3, lease_until=$4, updated_at=clock_timestamp() WHERE run_id=$1", run_id, row["epoch"], row["attempts"], row["lease_until"])
        await conn.execute("INSERT INTO managed_events(run_id,event,data) VALUES($1,'test_claimed',jsonb_build_object('epoch',$2::bigint,'attempt',$3::integer))", run_id, row["epoch"], row["attempts"])
        return {"run_id": run_id, "epoch": row["epoch"], "checkpoint": bytes(run["checkpoint"]), "checkpoint_hash": run["checkpoint_hash"]}


async def renew_lease(run_id, epoch) -> bool:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT * FROM managed_jobs WHERE run_id=$1 FOR UPDATE", run_id)
        if not row or row["epoch"] != epoch or row["state"] != "running":
            return False
        run = await conn.fetchrow("SELECT epoch FROM managed_runs WHERE run_id=$1 FOR UPDATE", run_id)
        if not run or run["epoch"] != epoch:
            return False
        row = await conn.fetchrow("UPDATE managed_jobs SET lease_until=clock_timestamp()+($3::double precision * interval '1 second') WHERE run_id=$1 AND epoch=$2 AND state='running' AND lease_until>clock_timestamp() RETURNING lease_until", run_id, epoch, LEASE_SECONDS)
        if not row:
            return False
        await conn.execute("UPDATE managed_runs SET lease_until=$3, updated_at=clock_timestamp() WHERE run_id=$1 AND epoch=$2", run_id, epoch, row["lease_until"])
        await conn.execute("INSERT INTO managed_events(run_id,event,data) VALUES($1,'lease_renewed',jsonb_build_object('epoch',$2::bigint))", run_id, epoch)
        return True


async def finish_test(run_id, epoch, exit_code: int | None, output: str) -> bool:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        job = await conn.fetchrow("SELECT * FROM managed_jobs WHERE run_id=$1 FOR UPDATE", run_id)
        if not job:
            return False
        run = await conn.fetchrow("SELECT * FROM managed_runs WHERE run_id=$1 FOR UPDATE", run_id)
        if job["state"] != "running" or job["epoch"] != epoch:
            return False
        if not run or run["epoch"] != epoch:
            return False
        active = await conn.fetchval("SELECT $1::timestamptz > clock_timestamp()", run["lease_until"])
        if not active:
            return False
        if exit_code == 0:
            await conn.execute("UPDATE managed_jobs SET state='passed', lease_until=NULL WHERE run_id=$1", run_id)
            await conn.execute("UPDATE managed_runs SET status='passed', exit_code=0, output=$3, lease_until=NULL, updated_at=clock_timestamp() WHERE run_id=$1 AND epoch=$2", run_id, epoch, output)
            event = 'test_passed'
        elif job["attempts"] >= MAX_ATTEMPTS:
            await conn.execute("UPDATE managed_jobs SET state='lost', lease_until=NULL WHERE run_id=$1", run_id)
            await conn.execute("UPDATE managed_runs SET status='failed', exit_code=$3, output=$4, lease_until=NULL, updated_at=clock_timestamp() WHERE run_id=$1 AND epoch=$2", run_id, epoch, exit_code, output)
            event = 'test_failed'
        else:
            await conn.execute("UPDATE managed_jobs SET state='queued', lease_until=NULL WHERE run_id=$1", run_id)
            await conn.execute("UPDATE managed_runs SET status='queued', exit_code=$3, output=$4, lease_until=NULL, updated_at=clock_timestamp() WHERE run_id=$1 AND epoch=$2", run_id, epoch, exit_code, output)
            event = 'test_retry' if exit_code is not None else 'infra_retry'
        await conn.execute("INSERT INTO managed_events(run_id,event,data) VALUES($1,$2,jsonb_build_object('epoch',$3::bigint,'exit_code',$4::integer))", run_id, event, epoch, exit_code)
        return True


async def advance_run(run_id, owner_id, expected_phase: str) -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT * FROM managed_runs WHERE run_id=$1 AND owner_id=$2 FOR UPDATE", run_id, owner_id)
        if not row:
            raise StoreError(404, "run not found")
        next_phase = managed_transition(row["phase"], expected_phase, row["status"] == "passed" and row["exit_code"] == 0)
        if next_phase is None:
            raise StoreError(409, "transition is not allowed")
        if next_phase == "ready_for_review" and (row["status"] != "passed" or row["checkpoint_hash"] is None):
            raise StoreError(409, "matching checkpoint test has not passed")
        await conn.execute("UPDATE managed_runs SET phase=$2, updated_at=clock_timestamp() WHERE run_id=$1", run_id, next_phase)
        await conn.execute("INSERT INTO managed_events(run_id,event,data) VALUES($1,'phase_advanced',jsonb_build_object('from',$2::text,'to',$3::text))", run_id, row["phase"], next_phase)
        return _public(await conn.fetchrow("SELECT run_id, phase, template_version, checkpoint_hash, status, exit_code, output FROM managed_runs WHERE run_id=$1", run_id))


async def get_events(run_id: str, owner_id: str) -> list[dict] | None:
    pool = await get_pool()
    async with pool.acquire() as conn:
        if not await conn.fetchval("SELECT 1 FROM managed_runs WHERE run_id=$1 AND owner_id=$2", run_id, owner_id):
            return None
        rows = await conn.fetch("SELECT seq, event, data, created_at FROM managed_events WHERE run_id=$1 ORDER BY seq", run_id)
        return [dict(row) for row in rows]


async def _migrate():
    pool = await get_pool()
    try:
        async with pool.acquire() as conn, conn.transaction():
            await init_managed_schema(conn)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(_migrate())
