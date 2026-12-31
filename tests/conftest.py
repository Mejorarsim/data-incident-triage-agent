"""Shared test setup."""

import psycopg
import pytest

from triage.seed import seed
from triage.settings import ADMIN_URL


@pytest.fixture(scope="session", autouse=True)
def database_roles():
    """Seed once before any test, so the three roles exist on a fresh database.

    The seed creates the roles and sets their passwords. Some fixtures open a
    role connection before they seed their own case, and rely on this.
    """
    try:
        psycopg.connect(ADMIN_URL, connect_timeout=2).close()
    except psycopg.Error:
        return
    seed("healthy_a")
