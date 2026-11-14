import asyncio

from spotbot.app import run_bot
from spotbot.config import Settings


async def main() -> None:
    settings = Settings.from_env()
    await run_bot(settings)


if __name__ == "__main__":
    asyncio.run(main())
