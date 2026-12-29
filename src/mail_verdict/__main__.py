"""
MailVerdict entry point.

Run with: python -m mail_verdict
"""

if __name__ == "__main__":
    # Before anything that can fail: a wrong configuration is said in the log.
    from mail_verdict.core.logging import log_everything

    log_everything("INFO")

    from mail_verdict_keeper.memory import harden

    harden()

    import logging

    import uvicorn

    from mail_verdict.config import get_config

    config = get_config()
    logging.getLogger().setLevel(config.server.log_level.upper())

    uvicorn.run(
        "mail_verdict.server:create_app",
        host=config.server.host,
        port=config.server.port,
        log_config=None,
        factory=True,
        # An SSE stream stays open for as long as its client is connected, and
        # a graceful shutdown waits for open connections. Without a bound, a
        # process with a browser attached never exits on its own and is killed
        # by whatever is supervising it once its grace period runs out.
        timeout_graceful_shutdown=10,
    )
