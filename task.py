import asyncio
import hashlib
import json
import re
import uuid
from typing import NamedTuple

from db import get_pool
from engine import next_phase
from sandbox import MAX_ARCHIVE_BYTES, MAX_TASK_PROMPT_BYTES, validate_checkpoint
from schema import Workflow
from pydantic import BaseModel, ConfigDict, Field

MAX_ATTEMPTS = 3
LEASE_SECONDS = 60


class StoreError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


TaskStoreError = StoreError


class WorkerCheckExecution(NamedTuple):
    task_id: str
    epoch: int
    phase: str
    check_name: str
    policy_digest: str
    workspace_digest: str
    exit_code: int


class WorkerCompletion(NamedTuple):
    task_id: str
    epoch: int
    workspace_digest: str
    success: bool
    detail: str = ""


class TaskPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    workflow: Workflow
    checks: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    transition_checks: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    check_phases: dict[str, tuple[str, ...]] = Field(default_factory=dict)


def _validate_policy(policy: TaskPolicy) -> None:
    workflow = policy.workflow
    if workflow.initial not in workflow.phases:
        raise ValueError("unknown initial phase")
    for phase, model in workflow.phases.items():
        if model.requires_approval:
            raise ValueError(f"approvals are not implemented for phase: {phase}")
        for destination in model.on.values():
            if destination not in workflow.phases:
                raise ValueError(f"unknown destination phase: {destination}")
    for check_name, argv in policy.checks.items():
        if not re.fullmatch(r"[A-Za-z0-9_-]+", check_name) or not argv or any(not isinstance(arg, str) or not arg for arg in argv):
            raise ValueError("check configs must be named nonempty argv")
    for key, names in policy.transition_checks.items():
        parts = key.split(":")
        if len(parts) != 2:
            raise ValueError(f"ambiguous transition reference: {key}")
        phase, trigger = parts
        if not phase or not trigger or phase not in workflow.phases or trigger not in workflow.phases[phase].on:
            raise ValueError(f"unknown transition reference: {key}")
        if not names or any(name not in policy.checks or phase not in policy.check_phases.get(name, ()) for name in names):
            raise ValueError(f"unknown or empty check requirement: {key}")
    for name, phases in policy.check_phases.items():
        if name not in policy.checks or not phases or any(phase not in workflow.phases for phase in phases):
            raise ValueError(f"invalid check phase authorization: {name}")


def pin_policy(workflow: Workflow, checks: dict[str, tuple[str, ...] | list[str]], transition_checks: dict[str, tuple[str, ...] | list[str]], check_phases: dict[str, tuple[str, ...] | list[str]] | None = None) -> str:
    policy = TaskPolicy(workflow=workflow, checks={k: tuple(v) for k, v in checks.items()}, transition_checks={k: tuple(v) for k, v in transition_checks.items()}, check_phases={k: tuple(v) for k, v in (check_phases or {}).items()})
    _validate_policy(policy)
    return json.dumps(policy.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def load_policy(snapshot: str) -> TaskPolicy:
    policy = TaskPolicy.model_validate_json(snapshot)
    _validate_policy(policy)
    return policy


def policy_digest(snapshot: str) -> str:
    load_policy(snapshot)
    return hashlib.sha256(snapshot.encode()).hexdigest()


def resolve_check(snapshot: str, phase: str, check_name: str) -> tuple[str, ...] | None:
    policy = load_policy(snapshot)
    if phase not in policy.workflow.phases or check_name not in policy.checks:
        raise ValueError("unknown phase or check")
    if phase not in policy.check_phases.get(check_name, ()):
        return None
    return policy.checks[check_name]


def decide_transition(snapshot: str, workspace_digest: str, current_phase: str, expected_phase: str, trigger: str, successful_results: dict[str, dict[str, str]]) -> str | None:
    policy = load_policy(snapshot)
    digest = policy_digest(snapshot)
    if current_phase != expected_phase or current_phase not in policy.workflow.phases:
        return None
    target = next_phase(current_phase, trigger, policy.workflow)
    if target is None:
        return None
    required = policy.transition_checks.get(f"{current_phase}:{trigger}", ())
    if required and not re.fullmatch(r"[0-9a-fA-F]{64}", workspace_digest):
        return None
    if any(successful_results.get(name) != {"check_name": name, "policy_digest": digest, "workspace_digest": workspace_digest} for name in required):
        return None
    return target


def automatic_phases(snapshot: str) -> tuple[str, ...]:
    policy = load_policy(snapshot)
    supported_tools = {"read", "grep", "glob", "edit", "write"}
    phases = policy.workflow.phases
    for name, phase in phases.items():
        if phase.requires_approval or phase.guards or phase.tool_guards or phase.commands or phase.blocked_env or phase.env_overrides:
            raise ValueError(f"unsupported policy constraints in phase {name}")
        if any(tool not in supported_tools for tool in phase.tools) or len(set(phase.tools)) != len(phase.tools):
            raise ValueError(f"unsupported tools in phase {name}")
        if phase.type != "final" and len(phase.on) != 1:
            raise ValueError(f"automatic execution requires exactly one transition from phase {name}")
    return tuple(phases)


def phase_prompt(snapshot: str, phase_name: str, prompt: str) -> str:
    workflow = load_policy(snapshot).workflow
    if phase_name not in workflow.phases:
        raise ValueError("unknown task phase")
    parts = [f"Workflow: {workflow.name or workflow.id}", f"Phase: {phase_name}"]
    if workflow.description:
        parts.append(workflow.description)
    parts.extend(("Task:", prompt))
    result = "\n\n".join(parts)
    if len(result.encode("utf-8")) > MAX_TASK_PROMPT_BYTES:
        raise ValueError("phase prompt exceeds task runner limit")
    return result


async def init_task_schema(conn):
    await conn.execute("""CREATE TABLE IF NOT EXISTS tasks (
        task_id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, prompt TEXT NOT NULL,
        policy_snapshot TEXT NOT NULL, policy_digest TEXT NOT NULL, phase TEXT NOT NULL,
        base_checkpoint BYTEA NOT NULL, checkpoint BYTEA NOT NULL, workspace_digest TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued', epoch BIGINT NOT NULL DEFAULT 0,
        attempts INTEGER NOT NULL DEFAULT 0, lease_until TIMESTAMPTZ,
        results JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(), updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp())""")
    await conn.execute("""CREATE TABLE IF NOT EXISTS task_events (
        task_id TEXT NOT NULL REFERENCES tasks(task_id), seq BIGINT GENERATED ALWAYS AS IDENTITY,
        event TEXT NOT NULL, data JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(task_id,seq))""")
    await conn.execute("CREATE INDEX IF NOT EXISTS tasks_claim ON tasks(status,lease_until,created_at)")


async def init_schema(conn):
    await init_task_schema(conn)


def _task_public(row):
    return {key: row[key] for key in ("task_id", "prompt", "policy_snapshot", "policy_digest", "phase", "workspace_digest", "status", "epoch", "attempts")}


async def create_task(owner_id: str, prompt: str, policy_snapshot: str, base_checkpoint: bytes) -> dict:
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode()) > 65536:
        raise StoreError(422, "prompt must be nonempty and within 64 KiB")
    if not isinstance(base_checkpoint, bytes) or len(base_checkpoint) > MAX_ARCHIVE_BYTES:
        raise StoreError(413, "checkpoint exceeds archive limit")
    try:
        policy = load_policy(policy_snapshot)
        workspace_digest = validate_checkpoint(base_checkpoint)
    except ValueError as exc:
        raise StoreError(422, str(exc)) from exc
    task_id = str(uuid.uuid4())
    pdigest = policy_digest(policy_snapshot)
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("INSERT INTO tasks(task_id,owner_id,prompt,policy_snapshot,policy_digest,phase,base_checkpoint,checkpoint,workspace_digest) VALUES($1,$2,$3,$4,$5,$6,$7,$7,$8) RETURNING *", task_id, owner_id, prompt, policy_snapshot, pdigest, policy.workflow.initial, base_checkpoint, workspace_digest)
        await conn.execute("INSERT INTO task_events(task_id,event,data) VALUES($1,'created','{}'::jsonb)", task_id)
    return _task_public(row)


async def get_task(task_id: str, owner_id: str) -> dict | None:
    pool = await get_pool()
    row = await pool.fetchrow("SELECT task_id,prompt,policy_snapshot,policy_digest,phase,workspace_digest,status,epoch,attempts FROM tasks WHERE task_id=$1 AND owner_id=$2", task_id, owner_id)
    return _task_public(row) if row else None


async def get_task_checkpoint(task_id: str, owner_id: str) -> bytes | None:
    pool = await get_pool()
    return await pool.fetchval("SELECT checkpoint FROM tasks WHERE task_id=$1 AND owner_id=$2", task_id, owner_id)


async def claim_task() -> dict | None:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        expired = await conn.fetch("SELECT task_id,epoch FROM tasks WHERE status='running' AND lease_until<=clock_timestamp() AND attempts >= $1 ORDER BY created_at FOR UPDATE SKIP LOCKED", MAX_ATTEMPTS)
        for item in expired:
            await conn.execute("UPDATE tasks SET status='failed',lease_until=NULL,updated_at=clock_timestamp() WHERE task_id=$1 AND epoch=$2", item["task_id"], item["epoch"])
            await conn.execute("INSERT INTO task_events(task_id,event,data) VALUES($1,'attempt_lost',jsonb_build_object('epoch',$2::bigint,'terminal',true))", item["task_id"], item["epoch"])
        row = await conn.fetchrow("SELECT * FROM tasks WHERE attempts<$1 AND (status='queued' OR (status='running' AND lease_until<=clock_timestamp())) ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1", MAX_ATTEMPTS)
        if not row:
            return None
        if row["status"] == "running":
            await conn.execute("INSERT INTO task_events(task_id,event,data) VALUES($1,'attempt_lost',jsonb_build_object('epoch',$2::bigint,'terminal',false))", row["task_id"], row["epoch"])
        epoch, attempts = row["epoch"] + 1, row["attempts"] + 1
        lease = await conn.fetchrow("UPDATE tasks SET status='running',epoch=$2,attempts=$3,lease_until=clock_timestamp()+($4::double precision*interval '1 second'),updated_at=clock_timestamp() WHERE task_id=$1 RETURNING lease_until", row["task_id"], epoch, attempts, LEASE_SECONDS)
        await conn.execute("INSERT INTO task_events(task_id,event,data) VALUES($1,'claimed',jsonb_build_object('epoch',$2::bigint,'attempt',$3::integer))", row["task_id"], epoch, attempts)
        result = _task_public(row)
        result.update(owner_id=row["owner_id"], epoch=epoch, attempts=attempts, status="running", checkpoint=bytes(row["checkpoint"]), lease_until=lease["lease_until"])
        return result


async def renew_task(task_id: str, epoch: int) -> bool:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT status,epoch,lease_until FROM tasks WHERE task_id=$1 FOR UPDATE", task_id)
        if not row or row["status"] != "running" or row["epoch"] != epoch or row["lease_until"] is None:
            return False
        if not await conn.fetchval("SELECT $1::timestamptz>clock_timestamp()", row["lease_until"]):
            return False
        await conn.execute("UPDATE tasks SET lease_until=clock_timestamp()+($3::double precision*interval '1 second'),updated_at=clock_timestamp() WHERE task_id=$1 AND epoch=$2", task_id, epoch, LEASE_SECONDS)
        return True


async def save_checkpoint(task_id: str, epoch: int, checkpoint: bytes) -> str:
    if not isinstance(checkpoint, bytes) or len(checkpoint) > MAX_ARCHIVE_BYTES:
        raise StoreError(413, "checkpoint exceeds archive limit")
    try:
        digest = validate_checkpoint(checkpoint)
    except ValueError as exc:
        raise StoreError(422, str(exc)) from exc
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT status,epoch,lease_until,workspace_digest FROM tasks WHERE task_id=$1 FOR UPDATE", task_id)
        if not row or row["status"] != "running" or row["epoch"] != epoch:
            raise StoreError(409, "stale task epoch")
        if not await conn.fetchval("SELECT $1::timestamptz>clock_timestamp()", row["lease_until"]):
            raise StoreError(409, "task lease expired")
        if digest != row["workspace_digest"]:
            await conn.execute("UPDATE tasks SET checkpoint=$3,workspace_digest=$4,results='{}'::jsonb,updated_at=clock_timestamp() WHERE task_id=$1 AND epoch=$2", task_id, epoch, checkpoint, digest)
        else:
            await conn.execute("UPDATE tasks SET checkpoint=$3,updated_at=clock_timestamp() WHERE task_id=$1 AND epoch=$2", task_id, epoch, checkpoint)
        await conn.execute("INSERT INTO task_events(task_id,event,data) VALUES($1,'checkpoint_saved',jsonb_build_object('epoch',$2::bigint,'workspace_digest',$3::text))", task_id, epoch, digest)
    return digest


async def _record_check_result(task_id: str, epoch: int, phase: str, check_name: str, passed: bool, policy_hash: str, workspace_hash: str) -> None:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT * FROM tasks WHERE task_id=$1 FOR UPDATE", task_id)
        if not row or row["status"] != "running" or row["epoch"] != epoch or row["phase"] != phase:
            raise StoreError(409, "stale task epoch")
        if not await conn.fetchval("SELECT $1::timestamptz>clock_timestamp()", row["lease_until"]) or not passed or policy_hash != row["policy_digest"] or workspace_hash != row["workspace_digest"]:
            raise StoreError(409, "invalid or stale check result")
        if resolve_check(row["policy_snapshot"], row["phase"], check_name) is None:
            raise StoreError(409, "check is not authorized")
        stored = row["results"]
        results = json.loads(stored) if isinstance(stored, str) else dict(stored)
        results[check_name] = {"epoch": epoch, "phase": phase, "check_name": check_name, "policy_digest": policy_hash, "workspace_digest": workspace_hash}
        await conn.execute("UPDATE tasks SET results=$3::jsonb,updated_at=clock_timestamp() WHERE task_id=$1 AND epoch=$2", task_id, epoch, json.dumps(results))
        await conn.execute("INSERT INTO task_events(task_id,event,data) VALUES($1,'check_passed',jsonb_build_object('epoch',$2::bigint,'check_name',$3::text,'policy_digest',$4::text,'workspace_digest',$5::text))", task_id, epoch, check_name, policy_hash, workspace_hash)


async def transition_task(task_id: str, owner_id: str, epoch: int, expected_phase: str, trigger: str) -> dict:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT * FROM tasks WHERE task_id=$1 AND owner_id=$2 FOR UPDATE", task_id, owner_id)
        if not row:
            raise StoreError(404, "task not found")
        if row["status"] != "running" or row["epoch"] != epoch or not row["lease_until"] or not await conn.fetchval("SELECT $1::timestamptz>clock_timestamp()", row["lease_until"]):
            raise StoreError(409, "stale task epoch or expired lease")
        if row["phase"] != expected_phase:
            raise StoreError(409, "phase changed")
        stored = row["results"]
        results = json.loads(stored) if isinstance(stored, str) else dict(stored)
        evidence = {name: {"check_name": result["check_name"], "policy_digest": result["policy_digest"], "workspace_digest": result["workspace_digest"]} for name, result in results.items() if result.get("epoch") == epoch and result.get("phase") == row["phase"]}
        destination = decide_transition(row["policy_snapshot"], row["workspace_digest"], row["phase"], expected_phase, trigger, evidence)
        if destination is None:
            raise StoreError(409, "transition is not allowed or required checks are missing")
        await conn.execute("UPDATE tasks SET phase=$2,results='{}'::jsonb,updated_at=clock_timestamp() WHERE task_id=$1 AND phase=$3", task_id, destination, expected_phase)
        await conn.execute("INSERT INTO task_events(task_id,event,data) VALUES($1,'phase_changed',jsonb_build_object('from',$2::text,'to',$3::text,'trigger',$4::text))", task_id, row["phase"], destination, trigger)
        return _task_public(await conn.fetchrow("SELECT task_id,prompt,policy_snapshot,policy_digest,phase,workspace_digest,status,epoch,attempts FROM tasks WHERE task_id=$1", task_id))


async def worker_record_check(execution: WorkerCheckExecution) -> None:
    await _record_check_result(execution.task_id, execution.epoch, execution.phase, execution.check_name, execution.exit_code == 0, execution.policy_digest, execution.workspace_digest)


async def worker_finish(completion: WorkerCompletion) -> bool:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT status,epoch,lease_until,workspace_digest,phase,policy_snapshot FROM tasks WHERE task_id=$1 FOR UPDATE", completion.task_id)
        if not row or row["status"] != "running" or row["epoch"] != completion.epoch or not row["lease_until"] or not await conn.fetchval("SELECT $1::timestamptz>clock_timestamp()", row["lease_until"]):
            return False
        if completion.success:
            phase = load_policy(row["policy_snapshot"]).workflow.phases.get(row["phase"])
            if completion.workspace_digest != row["workspace_digest"] or phase is None or phase.type != "final":
                return False
        state = "completed" if completion.success else "failed"
        await conn.execute("UPDATE tasks SET status=$2,lease_until=NULL,updated_at=clock_timestamp() WHERE task_id=$1 AND epoch=$3", completion.task_id, state, completion.epoch)
        await conn.execute("INSERT INTO task_events(task_id,event,data) VALUES($1,$2,jsonb_build_object('epoch',$3::bigint,'detail',$4::text,'workspace_digest',$5::text))", completion.task_id, state, completion.epoch, completion.detail[:4096], completion.workspace_digest)
        return True


async def worker_retry(task_id: str, epoch: int, detail: str) -> bool:
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        row = await conn.fetchrow("SELECT status,epoch,attempts,lease_until FROM tasks WHERE task_id=$1 FOR UPDATE", task_id)
        if not row or row["status"] != "running" or row["epoch"] != epoch or not row["lease_until"] or not await conn.fetchval("SELECT $1::timestamptz>clock_timestamp()", row["lease_until"]):
            return False
        terminal = row["attempts"] >= MAX_ATTEMPTS
        state = "failed" if terminal else "queued"
        await conn.execute("UPDATE tasks SET status=$2,lease_until=NULL,updated_at=clock_timestamp() WHERE task_id=$1 AND epoch=$3", task_id, state, epoch)
        await conn.execute("INSERT INTO task_events(task_id,event,data) VALUES($1,'infrastructure_retry',jsonb_build_object('epoch',$2::bigint,'terminal',$3::boolean,'detail',$4::text))", task_id, epoch, terminal, detail[:4096])
        return True


async def get_task_checkpoint(task_id: str, owner_id: str) -> bytes | None:
    pool = await get_pool()
    return await pool.fetchval("SELECT checkpoint FROM tasks WHERE task_id=$1 AND owner_id=$2", task_id, owner_id)


async def _migrate():
    pool = await get_pool()
    try:
        async with pool.acquire() as conn, conn.transaction():
            await init_schema(conn)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(_migrate())
