import asyncio
import logging
import re
import signal
import sys

from logger import TELEGRAM_BOT_TOKEN, get_logger, init_logging

from knowledger.bot import build_application
from knowledger.config import Config, load_config
from knowledger.pending_transcripts import run_pending_transcript_retrier

# By shape, not by value: /update-token replaces the token while the bot runs.
_CLAUDE_SESSION_TOKEN = re.compile(r"sk-ant-[A-Za-z0-9_-]+")


def _log_uncaught(exc_type, exc, traceback) -> None:
    get_logger(__name__).critical("Uncaught exception", exc_info=(exc_type, exc, traceback))


def _setup_logging(config: Config) -> None:
    redact = [TELEGRAM_BOT_TOKEN, _CLAUDE_SESSION_TOKEN]
    # An empty pattern would match everywhere, and init_logging rejects it.
    if config.token_server.secret:
        redact.append(re.compile(re.escape(config.token_server.secret)))
    init_logging(
        log_file=config.logger.file,
        level=config.logger.level,
        console_time=True,
        redact=redact,
    )
    # The bot polls with getUpdates, so drop those request lines.
    logging.getLogger("httpx").addFilter(
        lambda r: r.levelno != logging.INFO or "getUpdates" not in r.getMessage(),
    )
    # Python prints an uncaught exception itself, unredacted, and PTB puts the token in
    # the message of the InvalidToken it raises for a rejected one.
    sys.excepthook = _log_uncaught


async def _run_polling(app) -> None:
    async with app:
        await app.updater.start_polling()
        await app.start()
        try:
            await asyncio.Event().wait()
        finally:
            await app.updater.stop()
            await app.stop()


async def main_async(config: Config) -> None:
    logger = get_logger(__name__)
    logger.info("Starting knowledger bot")
    # config.token_server's secret-requires-port invariant is validated at construction
    # time (TokenServerSettings.__post_init__), not here.

    app = build_application(config)

    try:
        async with asyncio.TaskGroup() as tg:
            tasks = [
                tg.create_task(_run_polling(app)),
                tg.create_task(run_pending_transcript_retrier(app, config)),
            ]

            if config.poller.auto_transcript_project is not None:
                from knowledger.poller import run_poller

                tasks.append(tg.create_task(run_poller(app, config)))

            if config.token_server.port is not None:
                from knowledger.http_server import build_aiohttp_app, run_http_server

                aiohttp_app = build_aiohttp_app(
                    client=app.bot_data["claude_client"],
                    processor=app.bot_data["queue_processor"],
                    telegram_app=app,
                    config=config,
                )
                tasks.append(tg.create_task(run_http_server(aiohttp_app, config.token_server)))

            if config.weekly_recap.enabled:
                from knowledger.weekly_recap import run_weekly_recap

                tasks.append(tg.create_task(run_weekly_recap(app, config)))

            loop = asyncio.get_running_loop()

            def _shutdown() -> None:
                # Cancelling every sibling task here raises CancelledError inside each —
                # TaskGroup does not treat that as a failure (it's excluded from the
                # ExceptionGroup below), so a signal-triggered shutdown exits main_async
                # cleanly. A genuine subsystem failure, by contrast, is a real exception
                # that TaskGroup itself turns into cross-cancellation of the siblings and
                # an ExceptionGroup — no manual handling needed for that case.
                logger.info("Shutdown signal received, stopping...")
                for t in tasks:
                    t.cancel()

            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, _shutdown)
    except* Exception as eg:
        logger.error("Essential subsystem failed — shutting down", exc_info=eg)
        raise


def main() -> None:
    config = load_config()
    _setup_logging(config)
    asyncio.run(main_async(config))


if __name__ == "__main__":
    main()
