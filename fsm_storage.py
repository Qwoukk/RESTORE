"""
Хранилище состояний aiogram в SQLite (S1-15).

С MemoryStorage анкета и правка профиля терялись при каждом перезапуске бота:
пользователь отвечал на вопрос «Обхват бёдер?», а бот уже не помнил, что идёт анкета.
Теперь состояние и собранные ответы лежат в таблице fsm_state той же базы refit.db.
"""
import json
from typing import Any, Dict, Optional

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, StateType, StorageKey

import database as db


def _key(key: StorageKey) -> str:
    return ":".join(
        str(part) if part is not None else ""
        for part in (key.bot_id, key.chat_id, key.user_id, key.thread_id,
                     key.business_connection_id, key.destiny)
    )


class SQLiteStorage(BaseStorage):
    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        value = state.state if isinstance(state, State) else state
        db.ensure_db()
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO fsm_state (key, state, data) VALUES (?, ?, '{}') "
                "ON CONFLICT(key) DO UPDATE SET state = excluded.state",
                (_key(key), value),
            )

    async def get_state(self, key: StorageKey) -> Optional[str]:
        db.ensure_db()
        with db.get_connection() as conn:
            row = conn.execute("SELECT state FROM fsm_state WHERE key = ?", (_key(key),)).fetchone()
        return row["state"] if row else None

    async def set_data(self, key: StorageKey, data: Dict[str, Any]) -> None:
        db.ensure_db()
        with db.get_connection() as conn:
            conn.execute(
                "INSERT INTO fsm_state (key, state, data) VALUES (?, NULL, ?) "
                "ON CONFLICT(key) DO UPDATE SET data = excluded.data",
                (_key(key), json.dumps(data, ensure_ascii=False)),
            )

    async def get_data(self, key: StorageKey) -> Dict[str, Any]:
        db.ensure_db()
        with db.get_connection() as conn:
            row = conn.execute("SELECT data FROM fsm_state WHERE key = ?", (_key(key),)).fetchone()
        return json.loads(row["data"]) if row and row["data"] else {}

    async def close(self) -> None:
        pass
