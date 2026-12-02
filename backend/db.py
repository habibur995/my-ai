"""Thread-safe SQLite database layer for FreeAI Hub."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.config import DB_PATH, DEFAULT_SETTINGS, ensure_data_dir
from backend.crypto import KeyVault
from backend.providers.base import ModelInfo
from backend.providers.catalog import CURATED_MODELS, PROVIDER_MAP, PROVIDER_SPECS

ENV_PROVIDER_KEYS: dict[str, tuple[str, ...]] = {
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "groq": ("GROQ_API_KEY",),
    "openrouter": ("OPENROUTER_API_KEY",),
    "nvidia": ("NVIDIA_API_KEY",),
    "cohere": ("COHERE_API_KEY",),
    "huggingface": ("HF_API_KEY", "HUGGINGFACE_API_KEY"),
}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    """Manages encrypted API keys, conversations, messages, and app settings in SQLite."""

    def __init__(self, db_path: Path = DB_PATH, vault: KeyVault | None = None) -> None:
        self.db_path = Path(db_path)
        ensure_data_dir(self.db_path.parent)
        self.vault = vault or KeyVault(self.db_path.parent / ".vault.key")
        self._lock = threading.RLock()
        self._conn_local = threading.local()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        # Perf: keep dirty pages in a generous in-memory cache and let the OS
        # batch fsyncs (safe with WAL). Big win for write-heavy chat workloads.
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA cache_size = -8000")  # ~8 MB
        conn.execute("PRAGMA temp_store = MEMORY")
        return conn

    @contextmanager
    def _session(self) -> Iterator[sqlite3.Connection]:
        """Reuse one connection per logical request/operation.

        Opening a fresh SQLite connection per query re-ran several PRAGMAs
        (including a journal_mode probe) on every call; e.g. a single provider
        list did ~56 connect/close cycles. A thread-local cached connection
        eliminates that overhead while preserving identical semantics:
        exiting without an exception commits, an exception rolls back.
        """
        conn = getattr(self._conn_local, "conn", None)
        if conn is not None:
            yield conn
            return
        conn = self._connect()
        self._conn_local.conn = conn
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
            self._conn_local.conn = None

    def _init_schema(self) -> None:
        with self._lock, self._session() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS provider_keys (
                    provider_id TEXT PRIMARY KEY,
                    encrypted_key TEXT NOT NULL DEFAULT '',
                    base_url TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    models_json TEXT NOT NULL DEFAULT '[]',
                    last_tested_at TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'untested',
                    status_message TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    attachments_json TEXT NOT NULL DEFAULT '[]',
                    provider_id TEXT NOT NULL DEFAULT '',
                    model_id TEXT NOT NULL DEFAULT '',
                    route_reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_messages_conv
                    ON messages(conversation_id, created_at);

                CREATE INDEX IF NOT EXISTS idx_messages_conv_created
                    ON messages(conversation_id, created_at DESC);

                CREATE INDEX IF NOT EXISTS idx_conversations_list
                    ON conversations(pinned DESC, updated_at DESC);

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    content TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'general',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            for k, v in DEFAULT_SETTINGS.items():
                conn.execute(
                    "INSERT OR IGNORE INTO app_settings(key, value) VALUES(?, ?)",
                    (k, v),
                )
            conn.commit()

    # ------------------------------------------------------------------
    # Settings & PIN
    # ------------------------------------------------------------------

    def get_settings_raw(self) -> dict[str, str]:
        with self._lock, self._session() as conn:
            rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
            out = dict(DEFAULT_SETTINGS)
            for row in rows:
                out[row["key"]] = row["value"]
            return out

    def get_settings_public(self) -> dict[str, Any]:
        raw = self.get_settings_raw()
        pin_hash = raw.pop("access_pin_hash", "")
        return {
            **raw,
            "pin_enabled": bool(pin_hash),
        }

    def update_settings(self, updates: dict[str, Any]) -> dict[str, Any]:
        with self._lock, self._session() as conn:
            for key, value in updates.items():
                if key == "access_pin":
                    pin_str = "" if value is None else str(value).strip()
                    hashed = self.vault.hash_pin(pin_str) if pin_str else ""
                    conn.execute(
                        "INSERT OR REPLACE INTO app_settings(key, value) VALUES(?, ?)",
                        ("access_pin_hash", hashed),
                    )
                elif key in DEFAULT_SETTINGS and key != "access_pin_hash":
                    val_str = (
                        str(value).lower()
                        if isinstance(value, bool)
                        else ("" if value is None else str(value))
                    )
                    conn.execute(
                        "INSERT OR REPLACE INTO app_settings(key, value) VALUES(?, ?)",
                        (key, val_str),
                    )
            conn.commit()
        return self.get_settings_public()

    def is_pin_enabled(self) -> bool:
        return bool(self.get_settings_raw().get("access_pin_hash", ""))

    def verify_pin(self, pin: str) -> bool:
        expected = self.get_settings_raw().get("access_pin_hash", "")
        return self.vault.verify_pin(pin, expected)

    # ------------------------------------------------------------------
    # Providers & Encrypted Keys
    # ------------------------------------------------------------------

    def save_provider(
        self,
        provider_id: str,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        enabled: bool | None = None,
        models: list[ModelInfo] | None = None,
        status: str | None = None,
        status_message: str | None = None,
        tested: bool = False,
    ) -> dict[str, Any]:
        if provider_id not in PROVIDER_MAP:
            raise ValueError(f"Unknown provider: {provider_id}")
        spec = PROVIDER_MAP[provider_id]

        with self._lock, self._session() as conn:
            existing = conn.execute(
                "SELECT * FROM provider_keys WHERE provider_id = ?",
                (provider_id,),
            ).fetchone()

            enc_key = existing["encrypted_key"] if existing else ""
            if api_key is not None:
                clean_key = api_key.strip()
                enc_key = self.vault.encrypt(clean_key) if clean_key else ""

            final_base_url = (
                base_url.strip()
                if base_url is not None
                else (existing["base_url"] if existing else spec.default_base_url)
            )
            if not final_base_url:
                final_base_url = spec.default_base_url

            final_enabled = (
                int(enabled)
                if enabled is not None
                else (existing["enabled"] if existing else 1)
            )
            final_models_json = (
                json.dumps([m.to_dict() for m in models], ensure_ascii=False)
                if models is not None
                else (
                    existing["models_json"]
                    if existing
                    else json.dumps([m.to_dict() for m in CURATED_MODELS.get(provider_id, [])])
                )
            )
            final_status = (
                status
                if status is not None
                else (existing["status"] if existing else "untested")
            )
            final_msg = (
                status_message
                if status_message is not None
                else (existing["status_message"] if existing else "")
            )
            final_tested = _utc_now() if tested else (existing["last_tested_at"] if existing else "")

            conn.execute(
                """
                INSERT INTO provider_keys(
                    provider_id, encrypted_key, base_url, enabled,
                    models_json, last_tested_at, status, status_message
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider_id) DO UPDATE SET
                    encrypted_key = excluded.encrypted_key,
                    base_url = excluded.base_url,
                    enabled = excluded.enabled,
                    models_json = excluded.models_json,
                    last_tested_at = excluded.last_tested_at,
                    status = excluded.status,
                    status_message = excluded.status_message
                """,
                (
                    provider_id,
                    enc_key,
                    final_base_url,
                    final_enabled,
                    final_models_json,
                    final_tested,
                    final_status,
                    final_msg,
                ),
            )
            # Read-back inside the same session (one connect instead of three)
            return self._provider_public_on(conn, provider_id)

    def delete_provider(self, provider_id: str) -> None:
        with self._lock, self._session() as conn:
            conn.execute("DELETE FROM provider_keys WHERE provider_id = ?", (provider_id,))
            conn.commit()

    def get_provider_secret(self, provider_id: str) -> dict[str, Any] | None:
        with self._lock, self._session() as conn:
            return self._provider_secret_on(conn, provider_id)

    def _provider_secret_on(
        self, conn: sqlite3.Connection, provider_id: str
    ) -> dict[str, Any] | None:
        """Provider secret payload; runs on an existing session connection."""
        spec = PROVIDER_MAP.get(provider_id)
        if not spec:
            return None
        row = conn.execute(
            "SELECT * FROM provider_keys WHERE provider_id = ?",
            (provider_id,),
        ).fetchone()
        if not row:
            return None
        api_key = self.vault.decrypt(row["encrypted_key"])
        try:
            raw_models = json.loads(row["models_json"] or "[]")
            models = [ModelInfo.from_dict(m) for m in raw_models]
        except (json.JSONDecodeError, KeyError, TypeError):
            models = []
        return {
            "provider_id": provider_id,
            "api_key": api_key,
            "base_url": row["base_url"] or spec.default_base_url,
            "enabled": bool(row["enabled"]),
            "models": models,
            "status": row["status"],
            "status_message": row["status_message"],
            "last_tested_at": row["last_tested_at"],
        }

    def get_provider_public(self, provider_id: str) -> dict[str, Any]:
        with self._lock, self._session() as conn:
            return self._provider_public_on(conn, provider_id)

    def _provider_public_on(self, conn: sqlite3.Connection, provider_id: str) -> dict[str, Any]:
        """Public provider payload; runs on an existing session connection."""
        spec = PROVIDER_MAP[provider_id]
        secret = self._provider_secret_on(conn, provider_id)
        if not secret:
            default_models = [m.to_dict() for m in CURATED_MODELS.get(provider_id, [])]
            return {
                "id": spec.id,
                "name": spec.name,
                "adapter": spec.adapter,
                "requires_key": spec.requires_key,
                "signup_url": spec.signup_url,
                "color": spec.color,
                "badge": spec.badge,
                "free_note": spec.free_note,
                "free_note_bn": spec.free_note_bn,
                "base_url": spec.default_base_url,
                "has_key": False,
                "masked_key": "",
                "connected": False,
                "enabled": True,
                "status": "untested",
                "status_message": "",
                "last_tested_at": "",
                "models": default_models,
            }
        api_key = secret["api_key"]
        has_key = bool(api_key)
        connected = (
            (has_key and secret["status"] != "error")
            if spec.requires_key
            else (secret["status"] == "ok")
        )
        return {
            "id": spec.id,
            "name": spec.name,
            "adapter": spec.adapter,
            "requires_key": spec.requires_key,
            "signup_url": spec.signup_url,
            "color": spec.color,
            "badge": spec.badge,
            "free_note": spec.free_note,
            "free_note_bn": spec.free_note_bn,
            "base_url": secret["base_url"],
            "has_key": has_key,
            "masked_key": KeyVault.mask_key(api_key),
            "connected": connected,
            "enabled": secret["enabled"],
            "status": secret["status"],
            "status_message": secret["status_message"],
            "last_tested_at": secret["last_tested_at"],
            "models": [m.to_dict() for m in secret["models"]],
        }

    def list_providers_public(self) -> list[dict[str, Any]]:
        # One session/connection for all providers (was N separate connects)
        with self._lock, self._session() as conn:
            return [self._provider_public_on(conn, spec.id) for spec in PROVIDER_SPECS]

    def get_connected_models(self) -> list[tuple[ModelInfo, dict[str, Any]]]:
        """Return all enabled models from connected providers along with provider secrets."""
        results: list[tuple[ModelInfo, dict[str, Any]]] = []
        # One session/connection for the full provider scan (was N connects)
        with self._lock, self._session() as conn:
            for spec in PROVIDER_SPECS:
                secret = self._provider_secret_on(conn, spec.id)
                if not secret or not secret["enabled"]:
                    continue
                if spec.requires_key and not secret["api_key"]:
                    continue
                if not spec.requires_key and secret["status"] != "ok":
                    continue
                if secret["status"] == "auth_error":
                    continue
                models = secret["models"] or CURATED_MODELS.get(spec.id, [])
                for model in models:
                    if not model.free_verified:
                        continue
                    results.append((model, secret))
        return results

    # ------------------------------------------------------------------
    # Conversations & Messages
    # ------------------------------------------------------------------

    def create_conversation(self, title: str = "New Chat", conv_id: str = "") -> dict[str, Any]:
        cid = (conv_id or "").strip()[:32] or uuid.uuid4().hex[:12]
        now = _utc_now()
        with self._lock, self._session() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO conversations(id, title, pinned, created_at, updated_at)
                VALUES (?, ?, 0, ?, ?)
                """,
                (cid, title.strip() or "New Chat", now, now),
            )
            conn.commit()
        return self.get_conversation(cid)  # type: ignore[return-value]

    def ensure_conversation(self, conversation_id: str = "", title: str = "New Chat") -> dict[str, Any]:
        """Return existing conversation or create it preserving conversation_id across restarts."""
        clean_id = (conversation_id or "").strip()[:32]
        if clean_id:
            existing = self.get_conversation(clean_id)
            if existing:
                return existing
            return self.create_conversation(title=title, conv_id=clean_id)
        return self.create_conversation(title=title)

    def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        with self._lock, self._session() as conn:
            row = conn.execute(
                "SELECT * FROM conversations WHERE id = ?",
                (conversation_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "id": row["id"],
            "title": row["title"],
            "pinned": bool(row["pinned"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_conversations(self, search: str = "", limit: int = 80) -> list[dict[str, Any]]:
        with self._lock, self._session() as conn:
            if search.strip():
                pattern = f"%{search.strip()}%"
                rows = conn.execute(
                    """
                    SELECT DISTINCT c.*
                    FROM conversations c
                    LEFT JOIN messages m ON m.conversation_id = c.id
                    WHERE c.title LIKE ? OR m.content LIKE ?
                    ORDER BY c.pinned DESC, c.updated_at DESC
                    LIMIT ?
                    """,
                    (pattern, pattern, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM conversations
                    ORDER BY pinned DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
        return [
            {
                "id": r["id"],
                "title": r["title"],
                "pinned": bool(r["pinned"]),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def update_conversation(
        self,
        conversation_id: str,
        *,
        title: str | None = None,
        pinned: bool | None = None,
    ) -> dict[str, Any] | None:
        with self._lock, self._session() as conn:
            row = conn.execute(
                "SELECT * FROM conversations WHERE id = ?",
                (conversation_id,),
            ).fetchone()
            if not row:
                return None
            new_title = title.strip()[:120] if title is not None else row["title"]
            if not new_title:
                new_title = row["title"]
            new_pinned = int(pinned) if pinned is not None else row["pinned"]
            conn.execute(
                """
                UPDATE conversations
                SET title = ?, pinned = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_title, new_pinned, _utc_now(), conversation_id),
            )
            conn.commit()
        return self.get_conversation(conversation_id)

    def delete_conversation(self, conversation_id: str) -> bool:
        with self._lock, self._session() as conn:
            cur = conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
            conn.commit()
            return cur.rowcount > 0

    def add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        *,
        attachments: list[dict[str, Any]] | None = None,
        provider_id: str = "",
        model_id: str = "",
        route_reason: str = "",
    ) -> dict[str, Any]:
        msg_id = uuid.uuid4().hex[:16]
        now = _utc_now()
        # Store lightweight attachment metadata (avoid bloating SQLite with duplicate huge blobs if unneeded,
        # though keeping small preview thumbnails/names works nicely; strip raw >150KB data from history storage)
        safe_att: list[dict[str, Any]] = []
        for att in attachments or []:
            item = {
                "name": att.get("name", "attachment"),
                "mime_type": att.get("mime_type", "application/octet-stream"),
            }
            data = att.get("data", "")
            if item["mime_type"].startswith("image/") and isinstance(data, str) and len(data) <= 220_000:
                item["data"] = data
            safe_att.append(item)

        with self._lock, self._session() as conn:
            conn.execute(
                """
                INSERT INTO messages(
                    id, conversation_id, role, content, attachments_json,
                    provider_id, model_id, route_reason, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg_id,
                    conversation_id,
                    role,
                    content,
                    json.dumps(safe_att, ensure_ascii=False),
                    provider_id,
                    model_id,
                    route_reason,
                    now,
                ),
            )
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (now, conversation_id),
            )
            conn.commit()
        return {
            "id": msg_id,
            "conversation_id": conversation_id,
            "role": role,
            "content": content,
            "attachments": safe_att,
            "provider_id": provider_id,
            "model_id": model_id,
            "route_reason": route_reason,
            "created_at": now,
        }

    def list_messages(self, conversation_id: str) -> list[dict[str, Any]]:
        with self._lock, self._session() as conn:
            rows = conn.execute(
                """
                SELECT * FROM messages
                WHERE conversation_id = ?
                ORDER BY created_at ASC, rowid ASC
                """,
                (conversation_id,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                atts = json.loads(r["attachments_json"] or "[]")
            except json.JSONDecodeError:
                atts = []
            out.append(
                {
                    "id": r["id"],
                    "conversation_id": r["conversation_id"],
                    "role": r["role"],
                    "content": r["content"],
                    "attachments": atts,
                    "provider_id": r["provider_id"],
                    "model_id": r["model_id"],
                    "route_reason": r["route_reason"],
                    "created_at": r["created_at"],
                }
            )
        return out

    def delete_last_assistant_message(self, conversation_id: str) -> bool:
        with self._lock, self._session() as conn:
            row = conn.execute(
                """
                SELECT id, role FROM messages
                WHERE conversation_id = ?
                ORDER BY created_at DESC, rowid DESC
                LIMIT 1
                """,
                (conversation_id,),
            ).fetchone()
            if not row or row["role"] != "assistant":
                return False
            conn.execute("DELETE FROM messages WHERE id = ?", (row["id"],))
            conn.commit()
            return True

    # ------------------------------------------------------------------
    # Background User Memory & Client Sync/Restore
    # ------------------------------------------------------------------

    def list_memories(self, limit: int = 60) -> list[dict[str, Any]]:
        with self._lock, self._session() as conn:
            rows = conn.execute(
                """
                SELECT * FROM memories
                ORDER BY updated_at DESC, rowid DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "content": r["content"],
                "category": r["category"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def add_memory(self, content: str, category: str = "general") -> dict[str, Any]:
        clean = " ".join((content or "").strip().split())[:260]
        if not clean:
            raise ValueError("Memory content cannot be empty")
        cat = (category or "general").strip()[:32] or "general"
        now = _utc_now()

        with self._lock, self._session() as conn:
            existing = conn.execute(
                "SELECT * FROM memories WHERE LOWER(content) = LOWER(?)",
                (clean,),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE memories SET category = ?, updated_at = ? WHERE id = ?",
                    (cat, now, existing["id"]),
                )
                conn.commit()
                return {
                    "id": existing["id"],
                    "content": existing["content"],
                    "category": cat,
                    "created_at": existing["created_at"],
                    "updated_at": now,
                }

            mem_id = uuid.uuid4().hex[:12]
            conn.execute(
                """
                INSERT INTO memories(id, content, category, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (mem_id, clean, cat, now, now),
            )
            # Keep memory store bounded to 60 most recent items
            conn.execute(
                """
                DELETE FROM memories
                WHERE id NOT IN (
                    SELECT id FROM memories ORDER BY updated_at DESC, rowid DESC LIMIT 60
                )
                """
            )
            conn.commit()
        return {
            "id": mem_id,
            "content": clean,
            "category": cat,
            "created_at": now,
            "updated_at": now,
        }

    def delete_memory(self, memory_id: str) -> bool:
        with self._lock, self._session() as conn:
            cur = conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            conn.commit()
            return cur.rowcount > 0

    def clear_memories(self) -> int:
        with self._lock, self._session() as conn:
            cur = conn.execute("DELETE FROM memories")
            conn.commit()
            return cur.rowcount

    def get_recent_cross_chat_digest(
        self,
        *,
        exclude_conv_id: str = "",
        max_convs: int = 8,
    ) -> list[dict[str, Any]]:
        """Build a compact summary of recent past conversations so the AI remembers prior chats."""
        with self._lock, self._session() as conn:
            convs = conn.execute(
                """
                SELECT id, title, updated_at
                FROM conversations
                WHERE id != ?
                ORDER BY pinned DESC, updated_at DESC
                LIMIT ?
                """,
                (exclude_conv_id or "", max_convs),
            ).fetchall()

            digest: list[dict[str, Any]] = []
            for c in convs:
                msgs = conn.execute(
                    """
                    SELECT role, content
                    FROM messages
                    WHERE conversation_id = ?
                    ORDER BY created_at DESC, rowid DESC
                    LIMIT 4
                    """,
                    (c["id"],),
                ).fetchall()
                if not msgs:
                    continue
                turns = [
                    {
                        "role": m["role"],
                        "snippet": " ".join(str(m["content"] or "").split())[:180],
                    }
                    for m in reversed(msgs)
                    if str(m["content"] or "").strip()
                ]
                if turns:
                    digest.append(
                        {
                            "id": c["id"],
                            "title": c["title"],
                            "updated_at": c["updated_at"],
                            "turns": turns,
                        }
                    )
            return digest

    def restore_backup(
        self,
        *,
        conversations: list[dict[str, Any]] | None = None,
        messages_by_conv: dict[str, list[dict[str, Any]]] | None = None,
        memories: list[dict[str, Any]] | None = None,
    ) -> dict[str, int]:
        """Idempotently restore conversations, messages, and memories from client backup."""
        restored_convs = 0
        restored_msgs = 0
        restored_mems = 0
        now = _utc_now()

        with self._lock, self._session() as conn:
            for c in (conversations or [])[:60]:
                cid = str(c.get("id") or "").strip()[:32]
                if not cid:
                    continue
                title = str(c.get("title") or "Restored Chat").strip()[:120] or "Restored Chat"
                pinned = 1 if c.get("pinned") else 0
                created_at = str(c.get("created_at") or now)
                updated_at = str(c.get("updated_at") or created_at)
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO conversations(id, title, pinned, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (cid, title, pinned, created_at, updated_at),
                )
                if cur.rowcount > 0:
                    restored_convs += 1

            for cid, msgs in (messages_by_conv or {}).items():
                clean_cid = str(cid or "").strip()[:32]
                if not clean_cid or not isinstance(msgs, list):
                    continue
                conv_exists = conn.execute(
                    "SELECT 1 FROM conversations WHERE id = ?",
                    (clean_cid,),
                ).fetchone()
                if not conv_exists:
                    continue
                for idx, m in enumerate(msgs[:200]):
                    mid = str(m.get("id") or f"r_{clean_cid}_{idx}").strip()[:32]
                    role = "assistant" if m.get("role") == "assistant" else "user"
                    content = str(m.get("content") or "")
                    atts = m.get("attachments") if isinstance(m.get("attachments"), list) else []
                    safe_atts = [
                        {
                            "name": str(a.get("name", "file")),
                            "mime_type": str(a.get("mime_type", "application/octet-stream")),
                        }
                        for a in atts
                        if isinstance(a, dict)
                    ]
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO messages(
                            id, conversation_id, role, content, attachments_json,
                            provider_id, model_id, route_reason, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            mid,
                            clean_cid,
                            role,
                            content,
                            json.dumps(safe_atts, ensure_ascii=False),
                            str(m.get("provider_id") or ""),
                            str(m.get("model_id") or ""),
                            str(m.get("route_reason") or ""),
                            str(m.get("created_at") or now),
                        ),
                    )
                    if cur.rowcount > 0:
                        restored_msgs += 1

            for mem in (memories or [])[:60]:
                content = " ".join(str(mem.get("content") or "").strip().split())[:260]
                if not content:
                    continue
                dup = conn.execute(
                    "SELECT 1 FROM memories WHERE LOWER(content) = LOWER(?)",
                    (content,),
                ).fetchone()
                if dup:
                    continue
                mem_id = str(mem.get("id") or uuid.uuid4().hex[:12]).strip()[:32]
                cat = str(mem.get("category") or "general").strip()[:32] or "general"
                created_at = str(mem.get("created_at") or now)
                updated_at = str(mem.get("updated_at") or created_at)
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO memories(id, content, category, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (mem_id, content, cat, created_at, updated_at),
                )
                if cur.rowcount > 0:
                    restored_mems += 1

            conn.commit()

        return {
            "conversations": restored_convs,
            "messages": restored_msgs,
            "memories": restored_mems,
        }

    def seed_from_env(self, environ: Mapping[str, str] | None = None) -> list[str]:
        """Seed missing provider API keys and optional access PIN from environment secrets.

        Useful on ephemeral free hosts (such as Hugging Face Spaces free tier) where
        container disk resets on rebuild/restart, without overwriting keys already saved via UI.
        """
        env = os.environ if environ is None else environ
        seeded: list[str] = []

        for provider_id, env_names in ENV_PROVIDER_KEYS.items():
            existing = self.get_provider_secret(provider_id)
            if existing and existing.get("api_key"):
                continue
            for name in env_names:
                val = (env.get(name) or "").strip()
                if val:
                    self.save_provider(
                        provider_id,
                        api_key=val,
                        enabled=True,
                        status="ok",
                        status_message=f"Configured via {name}",
                        tested=True,
                    )
                    seeded.append(provider_id)
                    break

        pin_env = (env.get("FREEAI_ACCESS_PIN") or "").strip()
        if pin_env and not self.is_pin_enabled():
            self.update_settings({"access_pin": pin_env})
            seeded.append("access_pin")

        return seeded


db = Database()
db.seed_from_env()
