import asyncio
import logging
import os
import signal

from sandbox import run_task_check, run_task_phase, task_sandbox_preflight, task_vm
from task import (
    WorkerCheckExecution,
    WorkerCompletion,
    automatic_phases,
    claim_task,
    load_policy,
    policy_digest,
    phase_prompt,
    resolve_check,
    save_checkpoint,
    transition_task,
    worker_finish,
    worker_record_check,
    worker_retry,
    renew_task,
)


class LeaseLost(Exception):
    pass


async def _stop(task):
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def _heartbeat(task_id, epoch, renew):
    while True:
        await asyncio.sleep(15)
        if not await renew(task_id, epoch):
            raise LeaseLost("task lease lost")


async def _leased(task_id, epoch, operation):
    work = asyncio.create_task(operation)
    heartbeat = asyncio.create_task(_heartbeat(task_id, epoch, renew_task))
    try:
        done, _ = await asyncio.wait((work, heartbeat), return_when=asyncio.FIRST_COMPLETED)
        if heartbeat in done:
            error = heartbeat.exception()
            if error:
                await _stop(work)
                raise error
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
        return await work
    except BaseException:
        await _stop(work)
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
        raise


async def _drive_task(claim):
    policy = load_policy(claim["policy_snapshot"])
    phase_names = automatic_phases(claim["policy_snapshot"])
    if claim["phase"] not in policy.workflow.phases:
        raise ValueError("stored task phase is not in its pinned workflow")
    phase = claim["phase"]
    if policy.workflow.phases[phase].type == "final":
        return await worker_finish(WorkerCompletion(claim["task_id"], claim["epoch"], claim["workspace_digest"], True))
    async with task_vm() as path:
        checkpoint = claim["checkpoint"]
        current_digest = claim["workspace_digest"]
        for _ in range(len(phase_names) + 1):
            definition = policy.workflow.phases[phase]
            if definition.type == "final":
                return await worker_finish(WorkerCompletion(claim["task_id"], claim["epoch"], current_digest, True))
            prompt = phase_prompt(claim["policy_snapshot"], phase, claim["prompt"])
            updated = await run_task_phase(path, task_id=claim["task_id"], epoch=claim["epoch"], checkpoint=checkpoint, prompt=prompt, tools=definition.tools)
            current_digest = await save_checkpoint(claim["task_id"], claim["epoch"], updated)
            checkpoint = updated
            trigger, destination = next(iter(definition.on.items()))
            required = policy.transition_checks.get(f"{phase}:{trigger}", ())
            for name in required:
                argv = resolve_check(claim["policy_snapshot"], phase, name)
                if argv is None:
                    raise ValueError(f"check {name} is not authorized in phase {phase}")
                code = await run_task_check(path, task_id=claim["task_id"], epoch=claim["epoch"], checkpoint=checkpoint, argv=list(argv))
                if not isinstance(code, int):
                    raise RuntimeError("task check runner returned an invalid exit status")
                if code == 0:
                    await worker_record_check(WorkerCheckExecution(claim["task_id"], claim["epoch"], phase, name, policy_digest(claim["policy_snapshot"]), current_digest, code))
                else:
                    await worker_finish(WorkerCompletion(claim["task_id"], claim["epoch"], current_digest, False, f"check {name} exited {code}"))
                    return False
            await transition_task(claim["task_id"], claim["owner_id"], claim["epoch"], phase, trigger)
            phase = destination
        raise ValueError("task workflow exceeded automatic phase step cap")


async def _process_task(claim):
    try:
        phases = automatic_phases(claim["policy_snapshot"])
        policy = load_policy(claim["policy_snapshot"])
        if claim["phase"] not in policy.workflow.phases:
            raise ValueError("stored task phase is not in its pinned workflow")
        if policy.workflow.phases[claim["phase"]].type != "final":
            for phase in phases:
                if policy.workflow.phases[phase].type != "final":
                    phase_prompt(claim["policy_snapshot"], phase, claim["prompt"])
    except ValueError as exc:
        await worker_finish(WorkerCompletion(claim["task_id"], claim["epoch"], claim["workspace_digest"], False, str(exc)))
        return
    try:
        await _leased(claim["task_id"], claim["epoch"], _drive_task(claim))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logging.exception("task execution failed; preserving latest checkpoint")
        await worker_retry(claim["task_id"], claim["epoch"], str(exc))


async def _run_loop(stopping):
    while not stopping.is_set():
        try:
            job = await claim_task()
            process = _process_task(job) if job else None
            if process:
                task = asyncio.create_task(process)
                stop = asyncio.create_task(stopping.wait())
                done, _ = await asyncio.wait((task, stop), return_when=asyncio.FIRST_COMPLETED)
                if stop in done:
                    await _stop(task)
                    break
                stop.cancel()
                await asyncio.gather(stop, return_exceptions=True)
                await task
            else:
                try:
                    await asyncio.wait_for(stopping.wait(), timeout=2)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("worker database or task error")
            await asyncio.sleep(5)


async def main():
    if os.getenv("KITSUNE_MANAGED_WORKER", "").lower() not in ("1", "true", "yes"):
        raise RuntimeError("worker is not explicitly enabled")
    task_sandbox_preflight()
    loop = asyncio.get_running_loop()
    stopping = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopping.set)
    await _run_loop(stopping)


if __name__ == "__main__":
    asyncio.run(main())
