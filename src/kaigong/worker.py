import asyncio
from functools import partial
import logging
import os

from kaigong.failures import describe_failure
from kaigong.runtime import Runtime
from kaigong.settings import RuntimeSettings, load_profiles, required_env
from kaigong.store import Store

log = logging.getLogger(__name__)


async def work(store: Store, runtime: Runtime, timeout: int) -> None:
    while True:
        await store.expire()
        run = await store.claim(timeout + 30)
        if run is None:
            await asyncio.sleep(0.5)
            continue

        run_id = run["id"]
        try:
            async with asyncio.timeout(timeout):
                output, findings, usage = await runtime.run(
                    run["agent"], run["input"], partial(store.record, run_id), run["agent_profile"],
                )
        except TimeoutError:
            await store.finish(run_id, error="Run exceeded its time limit.")
        except asyncio.CancelledError:
            await store.finish(run_id, error="Worker shut down before finishing.")
            raise
        except Exception as error:
            reason = describe_failure(error)
            log.error("Run %s failed (%s): %s", run_id, type(error).__name__, reason)
            await store.finish(run_id, error=reason)
        else:
            await store.finish(run_id, result=output, findings=findings, usage=usage)


async def serve() -> None:
    settings = RuntimeSettings.load()
    profiles = load_profiles(os.getenv("KAIGONG_AGENT_CONFIG", ""))
    store = Store(required_env("KAIGONG_DATABASE_URL"))
    runtime = Runtime(settings, profiles)
    try:
        await store.pool.open(wait=True)
        await work(store, runtime, settings.timeout)
    finally:
        await store.pool.close()
        await runtime.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass
