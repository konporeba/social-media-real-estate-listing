"""structlog configuration and optional Langfuse client initialisation."""

import logging
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from langfuse import Langfuse

_langfuse: "Langfuse | None" = None


def get_langfuse() -> "Langfuse | None":
    """Return the active Langfuse client, or None if not configured."""
    return _langfuse


def configure_logging(level: str = "INFO") -> None:
    log_level = getattr(logging, level.upper(), logging.INFO)
    logging.basicConfig(format="%(message)s", level=log_level)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
    )


def init_langfuse() -> "Langfuse | None":
    """Initialise Langfuse client if env vars are set; store in module global."""
    global _langfuse
    from config import get_settings

    settings = get_settings()
    if not settings.langfuse_enabled:
        return None
    try:
        from langfuse import Langfuse

        client = Langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key,
            base_url=settings.langfuse_host or None,
            environment=settings.publish_mode,  # keeps shadow runs apart from live ones
        )
        _langfuse = client
        return client
    except Exception as exc:
        structlog.get_logger().warning("langfuse_init_failed", error=str(exc))
        return None


def check_langfuse() -> None:
    """Log whether Langfuse accepts the keys. Blocking — run it in a thread.

    Tracing stays on after a failure: the network may simply not be up yet.
    """
    log = structlog.get_logger()
    if _langfuse is None:
        return
    try:
        if not _langfuse.auth_check():
            raise RuntimeError("Langfuse did not accept the keys")
        log.info("langfuse_connected")
    except Exception as exc:
        log.warning("langfuse_check_failed", error=str(exc)[:300])
