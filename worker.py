import asyncio
import logging
import os
import signal

from db import get_pool
from managed_store import claim_test, finish_test, renew_lease
from sandbox import run_test, sandbox_configured


async def _stop(task):
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def _process(job):
    run_id, epoch = job["run_id"], job["epoch"]
    process = asyncio.create_task(run_test(job["checkpoint"]))
    try:
        while not process.done():
            try:
                done, _ = await asyncio.wait((process,), timeout=15)
                if done:
                    break
                if not await renew_lease(run_id, epoch):
                    await _stop(process)
                    return
            except Exception:
                await _stop(process)
                raise
        try:
            code, output = process.result()
        except Exception:
            code, output = None, "Sandbox infrastructure failure"
        await finish_test(run_id, epoch, code, output[:65536])
    except asyncio.CancelledError:
        await _stop(process)
        raise


async def main():
    if os.getenv("KITSUNE_MANAGED_WORKER", "").lower() not in ("1", "true", "yes") or not sandbox_configured():
        raise RuntimeError("managed worker is not explicitly enabled or sandbox is not configured")
    loop = asyncio.get_running_loop()
    stopping = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stopping.set)
    while not stopping.is_set():
        try:
            job = await claim_test()
            if job:
                task = asyncio.create_task(_process(job))
                stop_task = asyncio.create_task(stopping.wait())
                done, _ = await asyncio.wait((task, stop_task), return_when=asyncio.FIRST_COMPLETED)
                if stop_task in done:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    break
                stop_task.cancel()
                await task
            else:
                try:
                    await asyncio.wait_for(stopping.wait(), timeout=2)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("managed worker database or job error")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
