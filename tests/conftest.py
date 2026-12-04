"""
Shared test setup. Every test runs offline: HTTP goes through httpx.MockTransport
and Telegram through the FakeBot in helpers.py.

Environment variables are set here, before the bot modules are imported,
because the modules read their configuration at import time.
"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

DATA = Path(tempfile.mkdtemp(prefix="delivery-bot-tests-"))
os.environ.update(
    TELEGRAM_TOKEN="123:test",
    SEARCHCH_API_KEY="test-key",
    OTD_API_KEY="test-token",
    GROUP_ID="-100",
    ADMIN_IDS="10",
    DATA_DIR=str(DATA),
    REQUESTS_FILE=str(DATA / "requests.json"),
    DELETE_QUEUE_FILE=str(DATA / "delete_queue.json"),
    TRAFFIC_ALERTS_FILE=str(DATA / "traffic_alerts.json"),
)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def clean_state():
    """Each test starts with empty state files and caches."""
    for f in DATA.glob("*"):
        f.unlink()
    import access, bot, sources, traffic, transit, passes_ap, notices
    access._requests.clear()
    access._level_cache.clear()
    bot.LEVEL.clear()
    bot._to_delete.clear()
    sources._cache.clear()
    traffic._cache.update(when=0.0, data=[])
    transit._cache.update(when=0.0, data=[])
    passes_ap._cache.update(when=0.0, data={})
    notices._robots.clear()
    yield
