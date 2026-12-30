"""Connection settings, read from the environment.

The defaults match docker-compose.yml and are for local use only.
"""

import os

DB_HOST = os.getenv("TRIAGE_DB_HOST", "localhost")
DB_PORT = os.getenv("TRIAGE_DB_PORT", "5432")
DB_NAME = os.getenv("TRIAGE_DB_NAME", "triage")

ADMIN_URL = os.getenv(
    "TRIAGE_ADMIN_URL",
    f"postgresql://postgres:postgres@{DB_HOST}:{DB_PORT}/{DB_NAME}",
)

ROLE_PASSWORDS = {
    "triage_agent": os.getenv("TRIAGE_AGENT_PASSWORD", "agent_local"),
    "triage_executor": os.getenv("TRIAGE_EXECUTOR_PASSWORD", "executor_local"),
    "triage_recorder": os.getenv("TRIAGE_RECORDER_PASSWORD", "recorder_local"),
}


def role_url(role: str) -> str:
    return f"postgresql://{role}:{ROLE_PASSWORDS[role]}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
