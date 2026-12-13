"""Environment-driven settings, and the one place logging is configured."""

import logging
import os

import structlog

ENVIRONMENT = os.getenv("PYHOOK_ENVIRONMENT", "dev")
LOG_LEVEL = os.getenv("PYHOOK_LOG_LEVEL", "INFO")
DATABASE_URL = os.getenv(
    "PYHOOK_DATABASE_URL",
    "postgresql+asyncpg://pyhook:pyhook@localhost:5432/pyhook",
)
REDIS_URL = os.getenv("PYHOOK_REDIS_URL", "redis://localhost:6379/0")
# the one plain-http address the SSRF check lets through, and only when ENVIRONMENT is dev
MOCK_RECEIVER_URL = os.getenv("PYHOOK_MOCK_RECEIVER_URL", "http://localhost:9000")

structlog.configure(
    processors=[
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.format_exc_info,
        structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(
        getattr(logging, LOG_LEVEL.upper(), logging.INFO)
    ),
)

logs = structlog.get_logger()
