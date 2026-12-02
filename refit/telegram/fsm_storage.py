"""
Хранилище состояний aiogram в базе данных.

С MemoryStorage анкета и правка профиля терялись при каждом перезапуске бота:
пользователь отвечал на вопрос «Обхват бёдер?», а бот уже не помнил, что идёт анкета.
Теперь состояние и собранные ответы лежат в таблице fsm_state общей базы.
"""

import json
from typing import Any

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, StateType, StorageKey

from refit.storage import database as db


def _key(key: StorageKey) -> str:
    return ":".join(
        str(part) if part is not None else ""
        for part in (
            key.bot_id,
            key.chat_id,
            key.user_id,
            key.thread_id,
            key.business_connection_id,
            key.destiny,
        )
    )


def _write(query, parameters):
    db.ensure_db()
    with db.get_connection() as conn:
        conn.execute(query, parameters)


def _get_row(key: str):
    db.ensure_db()
    with db.get_connection() as conn:
        return conn.execute("SELECT state, data FROM fsm_state WHERE key = ?", (key,)).fetchone()


def _update_data(key: str, changes: dict[str, Any]) -> dict[str, Any]:
    db.ensure_db()
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO fsm_state (key, data) VALUES (?, '{}') ON CONFLICT DO NOTHING", (key,)
        )
        lock = " FOR UPDATE" if db.DB_PATH is None else ""
        row = conn.execute("SELECT data FROM fsm_state WHERE key = ?" + lock, (key,)).fetchone()
        data = json.loads(row["data"]) if row["data"] else {}
        data.update(changes)
        conn.execute(
            "UPDATE fsm_state SET data = ? WHERE key = ?",
            (json.dumps(data, ensure_ascii=False), key),
        )
        return data


class DatabaseStorage(BaseStorage):
    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        value = state.state if isinstance(state, State) else state
        await db.run(
            _write,
            "INSERT INTO fsm_state (key, state, data) VALUES (?, ?, '{}') "
            "ON CONFLICT(key) DO UPDATE SET state = excluded.state",
            (_key(key), value),
        )

    async def get_state(self, key: StorageKey) -> str | None:
        row = await db.run(_get_row, _key(key))
        return row["state"] if row else None

    async def set_data(self, key: StorageKey, data: dict[str, Any]) -> None:
        await db.run(
            _write,
            "INSERT INTO fsm_state (key, state, data) VALUES (?, NULL, ?) "
            "ON CONFLICT(key) DO UPDATE SET data = excluded.data",
            (_key(key), json.dumps(data, ensure_ascii=False)),
        )

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        row = await db.run(_get_row, _key(key))
        return json.loads(row["data"]) if row and row["data"] else {}

    async def update_data(self, key: StorageKey, data: dict[str, Any]) -> dict[str, Any]:
        return await db.run(_update_data, _key(key), data)

    async def close(self) -> None:
        pass
