"""Parallel-safe isolation for tests that share one Redis server.

Every E2E test gets a unique ``THEBEES_KEY_PREFIX`` for the duration of the test. Room listings, idle sweeps and
archives are then scoped to that prefix, so tests that touch global Redis state can run next to each other
on one DB without deleting or counting each other's keys.
"""
import os
import uuid
from unittest import mock


def isolate_redis_keys(testcase):
    """Give ``testcase`` a private Redis key prefix, inherited by subprocesses through the environment."""
    prefix = "tbt-" + uuid.uuid4().hex[:10]
    patcher = mock.patch.dict(os.environ, {"THEBEES_KEY_PREFIX": prefix})
    patcher.start()
    testcase.addCleanup(patcher.stop)
    return prefix