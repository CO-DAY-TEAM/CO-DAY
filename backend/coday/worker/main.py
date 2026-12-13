# 워커 프로세스 진입점
import asyncio
import logging
from contextlib import AsyncExitStack

from agents import set_default_openai_client
from openai import AsyncOpenAI

from coday.core.config import get_settings
from coday.core.github import GitHub
from coday.core.observability import setup_langfuse
from coday.worker.runner import worker_loop


async def main():
    settings = get_settings()
    settings.validate_auth()
    async with AsyncExitStack() as stack:
        setup_langfuse(settings)
        github = GitHub(settings)
        stack.push_async_callback(github.close)
        if settings.review_api_key.get_secret_value():
            client = await stack.enter_async_context(
                AsyncOpenAI(
                    api_key=settings.review_api_key.get_secret_value(),
                    base_url=settings.review_base_url,
                    max_retries=0,
                    timeout=180,
                )
            )
            set_default_openai_client(client)
        async with asyncio.TaskGroup() as workers:
            for _ in range(settings.worker_concurrency):
                workers.create_task(worker_loop(github))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(main())
