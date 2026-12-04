import asyncio
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.mark.parametrize("custom_db", [False, True])
def test_entrypoint_honors_bothost_storage_without_vk_token(tmp_path, custom_db):
    db_path = tmp_path / ("sqlite/existing.db" if custom_db else "bot.db")
    env = {
        **os.environ,
        "BOT_TOKEN": "test-placeholder",
        "BOT_OWNER_ID": "",
        "VK_API_TOKEN": "",
        "VK_MONITOR_INTERVAL_MINUTES": "invalid",
        "DATA_DIR": str(tmp_path),
        "DB_PATH": str(db_path) if custom_db else "",
        "DATABASE_PATH": "",
        "EXPECTED_DB_PATH": str(db_path),
    }
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; import asyncio, os, main; "
            "from core.config import Config; "
            "assert not Config.validate(); "
            "assert Config.BOT_OWNER_ID == 0 and Config.VK_MONITOR_INTERVAL == 15; "
            "assert Config.DB_PATH == Path(os.environ['EXPECTED_DB_PATH']); "
            "assert Config.MEDIA_DIR == Path(os.environ['DATA_DIR']) / 'media'; "
            "assert Config.LOG_DIR == Path(os.environ['DATA_DIR']) / 'logs'\n"
            "async def connect():\n"
            "    db = main.Database()\n"
            "    await db.connect()\n"
            "    await db.close()\n"
            "asyncio.run(connect())",
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=env,
        check=True,
        timeout=60,
    )
    assert db_path.is_file()


@pytest.mark.asyncio
async def test_invalid_sqlite_file_does_not_leave_connection_open(tmp_path):
    from core.database import Database

    db_path = tmp_path / "bot.db"
    payload = b"not a SQLite database"
    db_path.write_bytes(payload)
    db = Database(db_path)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            await db.connect()
        assert db.db is None
        assert db_path.read_bytes() == payload
    finally:
        await db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("load_fails", [False, True])
async def test_vk_settings_are_loaded_before_monitor_starts(monkeypatch, load_fails):
    import main

    sequence = Mock()
    sequence.reload = AsyncMock()
    sequence.start = Mock()
    monitor = Mock(reload_vk_settings=sequence.reload, start=sequence.start)
    database = Mock(connect=AsyncMock(), close=AsyncMock())
    bot = Mock(delete_webhook=AsyncMock(), session=Mock(close=AsyncMock()))
    dispatcher = Mock(start_polling=AsyncMock())
    monkeypatch.setattr(main.Config, "TG_BOT_TOKEN", "test-placeholder")
    monkeypatch.setattr(main, "setup_logger", Mock())
    monkeypatch.setattr(main, "setup_deps", Mock())
    monkeypatch.setattr(main, "Database", Mock(return_value=database))
    monkeypatch.setattr(main, "Bot", Mock(return_value=bot))
    monkeypatch.setattr(main, "Dispatcher", Mock(return_value=dispatcher))
    monkeypatch.setattr(main, "StoriesMonitor", Mock(return_value=monitor))
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", lambda _, callback: loop.call_soon(callback))

    if load_fails:
        sequence.reload.side_effect = RuntimeError("Settings unavailable")
        with pytest.raises(RuntimeError, match="Settings unavailable"):
            await asyncio.wait_for(main.main(), timeout=2)
        sequence.start.assert_not_called()
        bot.delete_webhook.assert_not_awaited()
    else:
        await asyncio.wait_for(main.main(), timeout=2)
        assert [call[0] for call in sequence.mock_calls] == ["reload", "start"]
    sequence.reload.assert_awaited_once()
    database.close.assert_awaited_once()
    bot.session.close.assert_awaited_once()
