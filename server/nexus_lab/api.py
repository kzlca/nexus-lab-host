from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import unicodedata
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from pydantic import BaseModel, ConfigDict, Field

LOG = logging.getLogger("nexus-lab")
if os.name == "posix":
    # The coordinator database contains source chunks and credential hashes.
    # Keep database, WAL, and token-file creation private by default.
    os.umask(0o077)
DATA_DIR = Path(os.getenv("NEXUS_DATA_DIR") or os.getenv("PANIVERSE_DATA_DIR", "./nexus-data")).expanduser().resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
if os.name == "posix":
    DATA_DIR.chmod(0o700)
DB_PATH = DATA_DIR / "nexus.sqlite3"
LEASE_SECONDS = max(60, int(os.getenv("NEXUS_LEASE_SECONDS", "180")))
SCREEN_SHARE_MAX_B64 = 700_000
SCREEN_SHARE_MAX_BYTES = 512 * 1024
SCREEN_FRAME_MAGIC = b"PVF1"
SCREEN_FRAME_HEADER_MAX = 2048
STATION_SESSION_GRACE_SECONDS = 90
LAN_GUEST_JOIN_LIMIT = 12
LAN_GUEST_JOIN_WINDOW_SECONDS = 60.0
_LAN_GUEST_JOIN_ATTEMPTS: dict[str, list[float]] = {}
ADMIN_TOKEN_FILE = DATA_DIR / "admin-token.txt"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _valid_screen_frame_payload(message: dict[str, Any]) -> bool:
    """Validate the bounded JPEG/base64 envelope before relaying a preview."""
    encoded = str(message.get("jpeg_b64") or "")
    if not encoded or len(encoded) > SCREEN_SHARE_MAX_B64 or message.get("mime") != "image/jpeg":
        return False
    return not any(
        ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/="
        for ch in encoded
    )


def _decode_screen_frame_packet(packet: bytes) -> tuple[str, bytes] | None:
    """Decode the compact binary screen-frame envelope used by current clients.

    Layout: PVF1 | 2-byte big-endian JSON-header length | JSON header | JPEG.
    The server validates the envelope and JPEG markers before any fan-out.
    """
    if not isinstance(packet, bytes) or len(packet) < 8 or not packet.startswith(SCREEN_FRAME_MAGIC):
        return None
    header_size = int.from_bytes(packet[4:6], "big")
    if header_size <= 0 or header_size > SCREEN_FRAME_HEADER_MAX:
        return None
    jpeg_offset = 6 + header_size
    if jpeg_offset >= len(packet):
        return None
    jpeg = packet[jpeg_offset:]
    if len(jpeg) > SCREEN_SHARE_MAX_BYTES or len(jpeg) < 4:
        return None
    if not jpeg.startswith(b"\xff\xd8") or not jpeg.endswith(b"\xff\xd9"):
        return None
    try:
        header = json.loads(packet[6:jpeg_offset].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(header, dict) or header.get("mime") != "image/jpeg":
        return None
    station_id = str(header.get("station_id") or "").strip()[:100]
    if not station_id:
        return None
    return station_id, jpeg


def _encode_screen_frame_packet(station_id: str, owner_id: str, jpeg: bytes) -> bytes:
    header = json_dump({
        "station_id": station_id,
        "owner_id": owner_id,
        "mime": "image/jpeg",
    }).encode("utf-8")
    if len(header) > SCREEN_FRAME_HEADER_MAX:
        raise ValueError("Screen-frame metadata is too large")
    return SCREEN_FRAME_MAGIC + len(header).to_bytes(2, "big") + header + jpeg


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def json_dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def json_load(value: str | None, default: Any) -> Any:
    try:
        return json.loads(value) if value else default
    except (TypeError, json.JSONDecodeError):
        return default


def fingerprint(text: str) -> str:
    """Match Shadi's Persian-aware exact-source fingerprint strategy."""
    digits = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
    arabic = str.maketrans({"ي": "ی", "ى": "ی", "ك": "ک", "ۀ": "هٔ", "ة": "ه", "ـ": ""})
    normalized = unicodedata.normalize("NFKC", str(text or "")).translate(arabic).translate(digits)
    normalized = normalized.replace("\u200c", " ").replace("\u200f", " ").replace("\u200e", " ").casefold()
    compact = re.sub(r"[^\w\u0600-\u06ff]+", "", normalized)
    return hashlib.sha256(compact.encode("utf-8")).hexdigest() if compact else ""


@contextmanager
def db_conn():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with db_conn() as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY, display_name TEXT NOT NULL, role TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL, last_seen TEXT
            );
            CREATE TABLE IF NOT EXISTS workspaces (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, owner_id TEXT NOT NULL,
                settings_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL,
                FOREIGN KEY(owner_id) REFERENCES users(id)
            );
            CREATE TABLE IF NOT EXISTS workspace_members (
                workspace_id TEXT NOT NULL, user_id TEXT NOT NULL, member_role TEXT NOT NULL DEFAULT 'member',
                joined_at TEXT NOT NULL, PRIMARY KEY(workspace_id,user_id),
                FOREIGN KEY(workspace_id) REFERENCES workspaces(id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS rooms (
                id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'workspace', position_json TEXT NOT NULL DEFAULT '{}',
                tools_json TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL,
                FOREIGN KEY(workspace_id) REFERENCES workspaces(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, title TEXT NOT NULL,
                description TEXT NOT NULL, source_label TEXT NOT NULL, source_sample_json TEXT NOT NULL,
                schema_json TEXT NOT NULL, prompt TEXT NOT NULL, requirements_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'draft', created_by TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                FOREIGN KEY(workspace_id) REFERENCES workspaces(id),
                FOREIGN KEY(created_by) REFERENCES users(id)
            );
            CREATE TABLE IF NOT EXISTS task_assignments (
                task_id TEXT NOT NULL, user_id TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'assigned',
                accepted_at TEXT, created_at TEXT NOT NULL,
                PRIMARY KEY(task_id,user_id),
                FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id)
            );
            CREATE TABLE IF NOT EXISTS task_chunks (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL, chunk_index INTEGER NOT NULL,
                payload_json TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued', owner_id TEXT,
                lease_hash TEXT, lease_expires_at TEXT, attempts INTEGER NOT NULL DEFAULT 0,
                result_count INTEGER NOT NULL DEFAULT 0, error TEXT, created_at TEXT NOT NULL,
                completed_at TEXT, UNIQUE(task_id,chunk_index),
                FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE,
                FOREIGN KEY(owner_id) REFERENCES users(id)
            );
            CREATE INDEX IF NOT EXISTS idx_chunks_queue ON task_chunks(task_id,state,chunk_index);
            CREATE TABLE IF NOT EXISTS task_results (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL, chunk_id TEXT NOT NULL,
                worker_id TEXT NOT NULL, source_text TEXT NOT NULL, source_ref TEXT NOT NULL DEFAULT '',
                posted_at TEXT NOT NULL DEFAULT '', fingerprint TEXT NOT NULL,
                data_json TEXT NOT NULL, provenance_json TEXT NOT NULL DEFAULT '{}',
                warnings_json TEXT NOT NULL DEFAULT '[]', errors_json TEXT NOT NULL DEFAULT '[]',
                confidence REAL NOT NULL DEFAULT 0, decision TEXT NOT NULL DEFAULT 'needs_review',
                review_note TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
                UNIQUE(task_id,fingerprint),
                FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE,
                FOREIGN KEY(chunk_id) REFERENCES task_chunks(id),
                FOREIGN KEY(worker_id) REFERENCES users(id)
            );
            CREATE TABLE IF NOT EXISTS worker_state (
                user_id TEXT PRIMARY KEY, state TEXT NOT NULL DEFAULT 'idle',
                capabilities_json TEXT NOT NULL DEFAULT '{}', runtime_json TEXT NOT NULL DEFAULT '{}',
                last_heartbeat TEXT,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS station_sessions (
                workspace_id TEXT NOT NULL, station_id TEXT NOT NULL, user_id TEXT NOT NULL,
                claimed_at TEXT NOT NULL, expires_at TEXT NOT NULL,
                PRIMARY KEY(workspace_id, station_id),
                FOREIGN KEY(workspace_id) REFERENCES workspaces(id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_station_sessions_user ON station_sessions(user_id);
            """
        )
        # Small forward-compatible migrations for coordinator databases created
        # by an earlier NEXUS LAB scaffold version.
        result_columns = {row["name"] for row in db.execute("PRAGMA table_info(task_results)").fetchall()}
        if "source_ref" not in result_columns:
            db.execute("ALTER TABLE task_results ADD COLUMN source_ref TEXT NOT NULL DEFAULT ''")
        if "posted_at" not in result_columns:
            db.execute("ALTER TABLE task_results ADD COLUMN posted_at TEXT NOT NULL DEFAULT ''")

        admin = db.execute("SELECT id FROM users WHERE role='admin' LIMIT 1").fetchone()
        if not admin:
            configured = os.getenv("NEXUS_ADMIN_TOKEN", "").strip()
            admin_token = configured or secrets.token_urlsafe(36)
            admin_id = "usr_admin"
            db.execute(
                "INSERT INTO users(id,display_name,role,token_hash,created_at) VALUES(?,?,?,?,?)",
                (admin_id, os.getenv("NEXUS_ADMIN_NAME", "Admin"), "admin", token_hash(admin_token), utc_now()),
            )
            if not configured:
                ADMIN_TOKEN_FILE.write_text(admin_token + "\n", encoding="utf-8")
                try:
                    ADMIN_TOKEN_FILE.chmod(0o600)
                except OSError:
                    pass
                LOG.warning("Generated first-run admin token at %s; protect this file.", ADMIN_TOKEN_FILE)
        else:
            admin_id = str(admin["id"])
            configured = os.getenv("NEXUS_ADMIN_TOKEN", "").strip()
            if configured:
                db.execute("UPDATE users SET token_hash=? WHERE id=?", (token_hash(configured), admin_id))

        if DB_PATH.exists() and os.name == "posix":
            DB_PATH.chmod(0o600)
        if not db.execute("SELECT 1 FROM workspaces LIMIT 1").fetchone():
            db.execute(
                "INSERT INTO workspaces(id,name,owner_id,settings_json,created_at) VALUES(?,?,?,?,?)",
                ("main", "NEXUS LAB", admin_id, json_dump({"theme": "neutral"}), utc_now()),
            )
            db.execute(
                "INSERT INTO rooms(id,workspace_id,name,kind,position_json,tools_json,created_at) VALUES(?,?,?,?,?,?,?)",
                ("room_studio", "main", "Collaboration Studio", "studio", json_dump({"x": 0, "y": 0, "z": 0}), json_dump(["tasks", "presence"]), utc_now()),
            )


class UserCreate(BaseModel):
    display_name: str = Field(min_length=1, max_length=80)
    role: str = "worker"


class LanGuestJoin(BaseModel):
    display_name: str = Field(default="", max_length=80)


class WorkspaceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    settings: dict[str, Any] = Field(default_factory=dict)


class WorkspaceMemberCreate(BaseModel):
    user_id: str = Field(min_length=1, max_length=80)


class RoomCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    kind: str = Field(default="workspace", min_length=1, max_length=40)
    position: dict[str, float] = Field(default_factory=dict)
    tools: list[str] = Field(default_factory=list, max_length=30)


class TaskCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    workspace_id: str = "main"
    title: str = Field(min_length=1, max_length=120)
    description: str = Field(min_length=1, max_length=4000)
    source_label: str = Field(min_length=1, max_length=160)
    source_chunks: list[list[dict[str, Any] | str]] = Field(min_length=1, max_length=10000)
    schema_fields: list[dict[str, Any]] = Field(alias="schema", min_length=1, max_length=100)
    prompt: str = Field(min_length=20, max_length=30000)
    requirements: dict[str, Any] = Field(default_factory=dict)
    assignees: list[str] = Field(min_length=1, max_length=100)


class StationUpdate(BaseModel):
    station_id: str = Field(default="", max_length=100)


class WorkerHeartbeat(BaseModel):
    state: str = Field(default="idle", max_length=30)
    capabilities: dict[str, Any] = Field(default_factory=dict)
    runtime: dict[str, Any] = Field(default_factory=dict)


class ChunkComplete(BaseModel):
    lease_token: str = Field(min_length=20, max_length=200)
    records: list[dict[str, Any]] = Field(default_factory=list, max_length=20000)
    error: str = Field(default="", max_length=2000)


class ChunkRelease(BaseModel):
    lease_token: str = Field(min_length=20, max_length=200)
    reason: str = Field(default="Released by local worker", max_length=500)


class ResultDecision(BaseModel):
    decision: str
    note: str = Field(default="", max_length=1000)


@asynccontextmanager
async def app_lifespan(_app: FastAPI):
    init_db()
    yield


def _load_web_allowed_origins() -> tuple[str, ...]:
    """Read exact trusted NEXUS website origins configured by the Host Companion."""
    values: list[str] = []
    for raw in os.environ.get("NEXUS_WEB_ALLOWED_ORIGINS", "").split(","):
        origin = raw.strip()
        if not origin:
            continue
        parsed = urlsplit(origin)
        if (
            origin in {"*", "null"}
            or "*" in origin
            or parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            raise RuntimeError(
                "NEXUS_WEB_ALLOWED_ORIGINS must contain exact HTTP(S) origins without paths or wildcards"
            )
        canonical_host = parsed.hostname.lower()
        try:
            port = parsed.port
        except ValueError as exc:
            raise RuntimeError("NEXUS_WEB_ALLOWED_ORIGINS contains an invalid port") from exc
        if ":" in canonical_host:
            canonical_host = f"[{canonical_host}]"
        default_port = (parsed.scheme == "http" and port == 80) or (parsed.scheme == "https" and port == 443)
        authority = canonical_host if port is None or default_port else f"{canonical_host}:{port}"
        canonical = f"{parsed.scheme.lower()}://{authority}"
        if origin.rstrip("/") != canonical:
            raise RuntimeError("NEXUS_WEB_ALLOWED_ORIGINS origins must use canonical scheme/host spelling")
        values.append(canonical)
    return tuple(dict.fromkeys(values))


WEB_ALLOWED_ORIGINS = _load_web_allowed_origins()


def _browser_websocket_origin_allowed(origin: str | None) -> bool:
    # Native Godot clients commonly omit Origin; browser clients must match the
    # exact website origin supplied by the Host Companion.
    if origin is None or origin == "":
        return True
    return origin in WEB_ALLOWED_ORIGINS


class _PrivateNetworkAccessMiddleware:
    """Grant private-network access only to explicitly configured browser origins."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        request_headers = {
            key.lower(): value for key, value in scope.get("headers", [])
        }
        requested = (
            request_headers.get(
                b"access-control-request-private-network", b""
            ).lower() == b"true"
        )
        origin = request_headers.get(b"origin", b"").decode("latin-1")
        grant_private_network = requested and origin in WEB_ALLOWED_ORIGINS

        async def send_with_private_network_header(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                header_name = b"access-control-allow-private-network"
                headers = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() != header_name
                ]
                if grant_private_network:
                    headers.append((header_name, b"true"))
                message["headers"] = headers

            await send(message)

        await self.app(scope, receive, send_with_private_network_header)

app = FastAPI(title="NEXUS LAB Coordinator", version="0.1.0", docs_url="/docs", lifespan=app_lifespan)
# The browser client uses only exact Pages/development origins configured by the
# owner. Empty means browser access is disabled; native Godot clients are intact.
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(WEB_ALLOWED_ORIGINS),
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
    allow_credentials=False,
    allow_private_network=True,
)
app.add_middleware(_PrivateNetworkAccessMiddleware)


def current_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "A NEXUS LAB access token is required")
    candidate = token_hash(authorization[7:].strip())
    with db_conn() as db:
        rows = db.execute("SELECT * FROM users WHERE enabled=1").fetchall()
        user = next((row for row in rows if hmac.compare_digest(row["token_hash"], candidate)), None)
        if not user:
            raise HTTPException(401, "Invalid or disabled access token")
        db.execute("UPDATE users SET last_seen=? WHERE id=?", (utc_now(), user["id"]))
        return dict(user)


def admin_user(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if user["role"] != "admin":
        raise HTTPException(403, "Only the workspace admin can perform this action")
    return user


def workspace_access(workspace_id: str, user: dict[str, Any]) -> None:
    with db_conn() as db:
        exists = db.execute("SELECT 1 FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
        if not exists:
            raise HTTPException(404, "Workspace not found")
        if user["role"] != "admin":
            member = db.execute("SELECT 1 FROM workspace_members WHERE workspace_id=? AND user_id=?", (workspace_id, user["id"])).fetchone()
            if not member:
                raise HTTPException(403, "You are not a member of this workspace")


def workspace_owner_or_admin(workspace_id: str, user: dict[str, Any]) -> None:
    with db_conn() as db:
        row = db.execute("SELECT owner_id FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Workspace not found")
        if user["role"] != "admin" and row["owner_id"] != user["id"]:
            raise HTTPException(403, "Only the workspace owner or system admin can manage members and rooms")


class LiveConnections:
    def __init__(self) -> None:
        self.connections: dict[str, dict[str, WebSocket]] = {}
        self.players: dict[str, dict[str, dict[str, Any]]] = {}
        self.screen_connections: dict[str, dict[str, dict[str, Any]]] = {}
        self.latest_screen_frames: dict[str, dict[str, dict[str, Any]]] = {}
        self.lock = asyncio.Lock()

    async def join(self, workspace_id: str, user: dict[str, Any], ws: WebSocket) -> list[dict[str, Any]]:
        async with self.lock:
            group = self.connections.setdefault(workspace_id, {})
            player_group = self.players.setdefault(workspace_id, {})
            snapshot = [dict(v) for k, v in player_group.items() if k != user["id"]]
            group[user["id"]] = ws
            player_group[user["id"]] = {
                "user_id": user["id"], "display_name": user["display_name"],
                "role": user["role"], "position": {"x": 0.0, "y": 0.0, "z": 0.0}, "yaw": 0.0,
                "station_id": "", "work_mode": "walking",
            }
        await self.broadcast(workspace_id, {"type": "presence_join", "player": player_group[user["id"]]}, exclude=user["id"])
        return snapshot

    async def leave(self, workspace_id: str, user_id: str, ws: WebSocket | None = None) -> None:
        async with self.lock:
            current = self.connections.get(workspace_id, {}).get(user_id)
            # A reconnect can replace a socket before the previous handler's
            # finally block runs. Never let that old handler remove the new one.
            if ws is not None and current is not ws:
                return
            self.connections.get(workspace_id, {}).pop(user_id, None)
            self.players.get(workspace_id, {}).pop(user_id, None)
        await self.remove_screen(workspace_id, user_id)
        await self.broadcast(workspace_id, {"type": "presence_leave", "user_id": user_id})

    async def broadcast(self, workspace_id: str, payload: dict[str, Any], exclude: str | None = None) -> None:
        async with self.lock:
            targets = [(uid, ws) for uid, ws in self.connections.get(workspace_id, {}).items() if uid != exclude]

        async def deliver(uid: str, ws: WebSocket) -> tuple[str, WebSocket] | None:
            try:
                # A slow peer must not serialize updates to every other peer.
                await asyncio.wait_for(ws.send_json(payload), timeout=2.0)
                return None
            except Exception:
                return uid, ws

        failures = await asyncio.gather(*(deliver(uid, ws) for uid, ws in targets))
        for failure in failures:
            if failure is not None:
                await self.leave(workspace_id, failure[0], failure[1])

    async def update_pose(
        self, workspace_id: str, user_id: str, position: dict[str, float], yaw: float,
        station_id: str = "", work_mode: str = "walking",
    ) -> None:
        async with self.lock:
            player = self.players.get(workspace_id, {}).get(user_id)
            if player is None:
                return
            player["position"] = position
            player["yaw"] = yaw
            player["station_id"] = str(station_id or "")[:100]
            player["work_mode"] = work_mode if work_mode in {"walking", "working", "observing", "sharing"} else "walking"
            payload = {"type": "player_pose", "player": dict(player)}
        await self.broadcast(workspace_id, payload, exclude=user_id)

    async def snapshot(self, workspace_id: str) -> list[dict[str, Any]]:
        async with self.lock:
            return [dict(value) for value in self.players.get(workspace_id, {}).values()]

    @staticmethod
    def _queue_screen_message(record: dict[str, Any], payload: bytes | dict[str, Any]) -> None:
        queue: asyncio.Queue = record["queue"]
        pending: list[bytes | dict[str, Any]] = []
        incoming_station = ""
        if isinstance(payload, bytes):
            decoded = _decode_screen_frame_packet(payload)
            incoming_station = decoded[0] if decoded else ""

        # Keep at most the newest queued frame for a given workstation. This
        # prevents a slow viewer from watching old frames long after the host
        # has moved on, while allowing frames from different stations to coexist.
        while not queue.empty():
            try:
                old = queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if incoming_station and isinstance(old, bytes):
                decoded_old = _decode_screen_frame_packet(old)
                if decoded_old and decoded_old[0] == incoming_station:
                    continue
            pending.append(old)

        # A stop notification is control state, not disposable video. When
        # the bounded queue is full, discard a queued frame before an event.
        if len(pending) >= queue.maxsize:
            frame_index = next((i for i, item in enumerate(pending) if isinstance(item, bytes)), None)
            if frame_index is not None:
                pending.pop(frame_index)
            elif isinstance(payload, bytes):
                # If the queue contains only control messages, drop the new
                # frame instead of evicting a stop/presence notification.
                for item in pending:
                    queue.put_nowait(item)
                return
            else:
                pending.pop(0)

        pending.append(payload)
        for item in pending[-queue.maxsize:]:
            queue.put_nowait(item)

    async def register_screen(
        self, workspace_id: str, user: dict[str, Any], ws: WebSocket,
    ) -> tuple[dict[str, Any], list[dict[str, str]]]:
        record: dict[str, Any] = {
            "websocket": ws,
            "queue": asyncio.Queue(maxsize=4),
            "sender": None,
        }
        async with self.lock:
            group = self.screen_connections.setdefault(workspace_id, {})
            previous = group.get(user["id"])
            group[user["id"]] = record
            frames = list(self.latest_screen_frames.get(workspace_id, {}).values())
            active = [
                {"station_id": str(item["station_id"]), "owner_id": str(item["owner_id"])}
                for item in frames
            ]
            for item in frames:
                self._queue_screen_message(record, bytes(item["packet"]))
        if previous is not None:
            old_sender = previous.get("sender")
            if old_sender is not None:
                old_sender.cancel()
            try:
                await previous["websocket"].close(code=1001, reason="Screen channel reconnected")
            except Exception:
                pass
        return record, active

    def start_screen_sender(self, workspace_id: str, user_id: str, record: dict[str, Any]) -> None:
        record["sender"] = asyncio.create_task(
            self._screen_sender(workspace_id, user_id, record),
            name=f"paniverse-screen-{workspace_id}-{user_id}",
        )

    async def _screen_sender(self, workspace_id: str, user_id: str, record: dict[str, Any]) -> None:
        ws: WebSocket = record["websocket"]
        try:
            while True:
                payload = await record["queue"].get()
                if isinstance(payload, bytes):
                    await asyncio.wait_for(ws.send_bytes(payload), timeout=8.0)
                else:
                    await asyncio.wait_for(ws.send_json(payload), timeout=8.0)
        except asyncio.CancelledError:
            raise
        except Exception:
            try:
                await ws.close(code=1011, reason="Screen receiver is not responding")
            except Exception:
                pass
            await self.remove_screen(workspace_id, user_id, record)

    async def publish_screen_packet(
        self, workspace_id: str, station_id: str, owner_id: str, packet: bytes,
    ) -> None:
        async with self.lock:
            frames = self.latest_screen_frames.setdefault(workspace_id, {})
            frames[station_id] = {
                "station_id": station_id,
                "owner_id": owner_id,
                "packet": packet,
            }
            targets = [
                record for uid, record in self.screen_connections.get(workspace_id, {}).items()
                if uid != owner_id
            ]
            for record in targets:
                self._queue_screen_message(record, packet)

    async def stop_screen(self, workspace_id: str, station_id: str, owner_id: str) -> None:
        async with self.lock:
            frames = self.latest_screen_frames.get(workspace_id, {})
            current = frames.get(station_id)
            if current is not None and current.get("owner_id") == owner_id:
                frames.pop(station_id, None)
            targets = [
                record for uid, record in self.screen_connections.get(workspace_id, {}).items()
                if uid != owner_id
            ]
            message = {
                "type": "screen_share_stopped",
                "station_id": station_id,
                "owner_id": owner_id,
            }
            for record in targets:
                self._queue_screen_message(record, message)

    async def remove_screen(
        self, workspace_id: str, user_id: str, expected_record: dict[str, Any] | None = None,
    ) -> None:
        async with self.lock:
            group = self.screen_connections.get(workspace_id, {})
            record = group.get(user_id)
            if expected_record is not None and record is not expected_record:
                return
            if record is not None:
                group.pop(user_id, None)
            owned_stations = [
                station_id for station_id, item in self.latest_screen_frames.get(workspace_id, {}).items()
                if item.get("owner_id") == user_id
            ]
            for station_id in owned_stations:
                self.latest_screen_frames[workspace_id].pop(station_id, None)
            targets = list(self.screen_connections.get(workspace_id, {}).values())
            for station_id in owned_stations:
                message = {
                    "type": "screen_share_stopped",
                    "station_id": station_id,
                    "owner_id": user_id,
                }
                for target in targets:
                    self._queue_screen_message(target, message)
        if record is not None:
            sender = record.get("sender")
            if sender is not None and sender is not asyncio.current_task():
                sender.cancel()
            try:
                await record["websocket"].close(code=1001, reason="Screen channel closed")
            except Exception:
                pass


live = LiveConnections()


@app.get("/health")
def health() -> dict[str, Any]:
    return {"ok": True, "service": "nexus-lab-coordinator", "version": "0.1.0"}


@app.get("/api/local/bootstrap")
def local_bootstrap(
    request: Request,
    x_nexus_bootstrap_secret: str | None = Header(default=None),
) -> dict[str, Any]:
    """Return first-run credentials only to a trusted local NEXUS LAB client.

    When NEXUS LAB is hosted behind a reverse proxy/tunnel, the proxy may make
    remote requests appear to originate from loopback. In host mode a private
    bootstrap secret is therefore mandatory in addition to the loopback test.
    """
    expected_secret = os.getenv("NEXUS_BOOTSTRAP_SECRET", "").strip()
    if expected_secret and not hmac.compare_digest(
        x_nexus_bootstrap_secret or "", expected_secret
    ):
        raise HTTPException(403, "Local bootstrap requires the host-only secret")

    import ipaddress

    client_host = request.client.host if request.client else ""
    try:
        is_loopback = bool(client_host) and ipaddress.ip_address(client_host).is_loopback
    except ValueError:
        is_loopback = False
    if not is_loopback:
        raise HTTPException(403, "Local setup is available only on this computer")

    admin_token = os.getenv("NEXUS_ADMIN_TOKEN", "").strip()
    if not admin_token and ADMIN_TOKEN_FILE.is_file():
        admin_token = ADMIN_TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not admin_token:
        raise HTTPException(503, "Local setup token is not available; start NEXUS LAB using run_nexus.sh")

    with db_conn() as db:
        workspace = db.execute("SELECT id,name FROM workspaces ORDER BY created_at LIMIT 1").fetchone()
    if not workspace:
        raise HTTPException(503, "No NEXUS LAB workspace has been initialized")
    return {
        "ok": True,
        "workspace_id": workspace["id"],
        "workspace_name": workspace["name"],
        "access_token": admin_token,
        "display_name": os.getenv("NEXUS_ADMIN_NAME", "Admin"),
        "local_mode": True,
    }


def _is_private_lan_client(client_host: str) -> bool:
    try:
        address = ipaddress.ip_address(client_host)
    except ValueError:
        return False
    if getattr(address, "ipv4_mapped", None) is not None:
        address = address.ipv4_mapped
    return bool(address.is_loopback or address.is_private or address.is_link_local) and not address.is_global


def _check_lan_guest_join_rate(client_host: str) -> None:
    now = time.monotonic()
    attempts = [
        stamp for stamp in _LAN_GUEST_JOIN_ATTEMPTS.get(client_host, [])
        if now - stamp < LAN_GUEST_JOIN_WINDOW_SECONDS
    ]
    if len(attempts) >= LAN_GUEST_JOIN_LIMIT:
        _LAN_GUEST_JOIN_ATTEMPTS[client_host] = attempts
        raise HTTPException(429, "Too many quick-join attempts from this computer. Try again in a minute.")
    attempts.append(now)
    _LAN_GUEST_JOIN_ATTEMPTS[client_host] = attempts
    if len(_LAN_GUEST_JOIN_ATTEMPTS) > 2048:
        for host in list(_LAN_GUEST_JOIN_ATTEMPTS):
            recent = [stamp for stamp in _LAN_GUEST_JOIN_ATTEMPTS[host] if now - stamp < LAN_GUEST_JOIN_WINDOW_SECONDS]
            if recent:
                _LAN_GUEST_JOIN_ATTEMPTS[host] = recent
            else:
                _LAN_GUEST_JOIN_ATTEMPTS.pop(host, None)


@app.post("/api/lan/join")
def join_lan_workspace(payload: LanGuestJoin, request: Request) -> dict[str, Any]:
    """Mint a limited guest account for a visitor on the host's trusted LAN.

    This route deliberately does not return or expose the host/admin credential.
    It is disabled unless the LAN host supervisor explicitly enables it.
    """
    if os.getenv("NEXUS_ALLOW_LAN_GUESTS", "0").strip() != "1":
        raise HTTPException(404, "Quick LAN joining is disabled on this host")
    client_host = request.client.host if request.client else ""
    if not _is_private_lan_client(client_host):
        raise HTTPException(403, "Quick joining is available only from the host's private local network")
    origin = request.headers.get("origin", "")
    if origin and not _browser_websocket_origin_allowed(origin):
        raise HTTPException(403, "The NEXUS LAB website origin is not allowed by this host")
    _check_lan_guest_join_rate(client_host)

    with db_conn() as db:
        workspace = db.execute("SELECT id,name FROM workspaces ORDER BY created_at LIMIT 1").fetchone()
        if not workspace:
            raise HTTPException(503, "The host workspace is not ready yet")
        guest_id = "guest_" + uuid.uuid4().hex[:12]
        suffix = uuid.uuid4().hex[:4].upper()
        requested_name = payload.display_name.strip()[:80]
        guest_name = requested_name or ("Guest-" + suffix)
        guest_token = secrets.token_urlsafe(32)
        created_at = utc_now()
        db.execute(
            "INSERT INTO users(id,display_name,role,token_hash,created_at) VALUES(?,?,?,?,?)",
            (guest_id, guest_name, "guest", token_hash(guest_token), created_at),
        )
        db.execute(
            "INSERT INTO workspace_members(workspace_id,user_id,member_role,joined_at) VALUES(?,?,?,?)",
            (workspace["id"], guest_id, "guest", created_at),
        )
    return {
        "ok": True,
        "workspace_id": workspace["id"],
        "workspace_name": workspace["name"],
        "user_id": guest_id,
        "display_name": guest_name,
        "role": "guest",
        "access_token": guest_token,
        "permissions": ["presence", "move", "reserve_workstation", "view_shared_screens", "share_own_screen"],
    }


@app.get("/api/me")
def me(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return {"id": user["id"], "display_name": user["display_name"], "role": user["role"]}


@app.post("/api/users")
def create_user(payload: UserCreate, admin: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    if payload.role not in {"worker"}:
        raise HTTPException(400, "New users can only be created as workers; there is exactly one admin")
    uid = "usr_" + uuid.uuid4().hex[:12]
    plain_token = secrets.token_urlsafe(32)
    with db_conn() as db:
        db.execute(
            "INSERT INTO users(id,display_name,role,token_hash,created_at) VALUES(?,?,?,?,?)",
            (uid, payload.display_name.strip(), "worker", token_hash(plain_token), utc_now()),
        )
    return {"id": uid, "display_name": payload.display_name.strip(), "role": "worker", "token": plain_token,
            "warning": "Copy this token now. It is not stored in recoverable form."}


@app.get("/api/users")
def list_users(admin: dict[str, Any] = Depends(admin_user)) -> list[dict[str, Any]]:
    with db_conn() as db:
        rows = db.execute("SELECT id,display_name,role,enabled,created_at,last_seen FROM users WHERE role!='guest' ORDER BY created_at").fetchall()
    return [dict(row) for row in rows]


@app.post("/api/workspaces")
def create_workspace(payload: WorkspaceCreate, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if user["role"] == "guest":
        raise HTTPException(403, "LAN guests cannot create workspaces")
    wid = "ws_" + uuid.uuid4().hex[:10]
    with db_conn() as db:
        db.execute("INSERT INTO workspaces VALUES(?,?,?,?,?)", (wid, payload.name.strip(), user["id"], json_dump(payload.settings), utc_now()))
        db.execute("INSERT INTO workspace_members(workspace_id,user_id,member_role,joined_at) VALUES(?,?,?,?)", (wid, user["id"], "owner", utc_now()))
        db.execute("INSERT INTO rooms VALUES(?,?,?,?,?,?,?)", ("room_" + uuid.uuid4().hex[:8], wid, "Open Studio", "studio", json_dump({"x": 0, "y": 0, "z": 0}), json_dump(["tasks", "presence"]), utc_now()))
    return get_workspace_payload(wid)


def get_workspace_payload(workspace_id: str) -> dict[str, Any]:
    with db_conn() as db:
        ws = db.execute("SELECT * FROM workspaces WHERE id=?", (workspace_id,)).fetchone()
        if not ws:
            raise HTTPException(404, "Workspace not found")
        rooms = db.execute("SELECT * FROM rooms WHERE workspace_id=? ORDER BY created_at", (workspace_id,)).fetchall()
    with db_conn() as db:
        members = db.execute("SELECT m.user_id,m.member_role,u.display_name FROM workspace_members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=? ORDER BY m.joined_at", (workspace_id,)).fetchall()
    return {"id": ws["id"], "name": ws["name"], "settings": json_load(ws["settings_json"], {}),
            "rooms": [{"id": r["id"], "name": r["name"], "kind": r["kind"],
                       "position": json_load(r["position_json"], {}), "tools": json_load(r["tools_json"], [])} for r in rooms],
            "members": [dict(m) for m in members]}


@app.get("/api/workspaces")
def list_workspaces(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    with db_conn() as db:
        if user["role"] == "admin":
            rows = db.execute("SELECT id,name FROM workspaces ORDER BY name").fetchall()
        else:
            rows = db.execute("SELECT w.id,w.name FROM workspaces w JOIN workspace_members m ON m.workspace_id=w.id WHERE m.user_id=? ORDER BY w.name", (user["id"],)).fetchall()
    return [dict(row) for row in rows]


@app.get("/api/workspaces/{workspace_id}")
def get_workspace(workspace_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    workspace_access(workspace_id, user)
    return get_workspace_payload(workspace_id)


@app.post("/api/workspaces/{workspace_id}/stations/{station_id}/claim")
def claim_station(workspace_id: str, station_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Atomically reserve a desk so visitors observe rather than taking its chair."""
    workspace_access(workspace_id, user)
    clean_station = station_id.strip()[:100]
    if not clean_station:
        raise HTTPException(400, "A workstation ID is required")
    now_dt = datetime.now(timezone.utc)
    claimed_at = now_dt.isoformat(timespec="seconds")
    expires_at = (now_dt + timedelta(seconds=STATION_SESSION_GRACE_SECONDS)).isoformat(timespec="seconds")
    with db_conn() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute(
            "SELECT s.user_id,u.display_name,s.expires_at FROM station_sessions s "
            "JOIN users u ON u.id=s.user_id WHERE s.workspace_id=? AND s.station_id=?",
            (workspace_id, clean_station),
        ).fetchone()
        if existing and existing["expires_at"] > claimed_at and existing["user_id"] != user["id"]:
            raise HTTPException(409, detail={
                "message": "This workstation is occupied. Open its live monitor instead.",
                "user_id": existing["user_id"], "display_name": existing["display_name"],
            })
        db.execute(
            "INSERT INTO station_sessions(workspace_id,station_id,user_id,claimed_at,expires_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(workspace_id,station_id) DO UPDATE SET user_id=excluded.user_id,claimed_at=excluded.claimed_at,expires_at=excluded.expires_at",
            (workspace_id, clean_station, user["id"], claimed_at, expires_at),
        )
    return {"ok": True, "station_id": clean_station, "owner_id": user["id"], "expires_at": expires_at}


@app.post("/api/workspaces/{workspace_id}/stations/{station_id}/heartbeat")
def heartbeat_station(workspace_id: str, station_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    workspace_access(workspace_id, user)
    now_dt = datetime.now(timezone.utc)
    expires_at = (now_dt + timedelta(seconds=STATION_SESSION_GRACE_SECONDS)).isoformat(timespec="seconds")
    with db_conn() as db:
        cur = db.execute(
            "UPDATE station_sessions SET expires_at=? WHERE workspace_id=? AND station_id=? AND user_id=? AND expires_at>=?",
            (expires_at, workspace_id, station_id[:100], user["id"], utc_now()),
        )
        if cur.rowcount != 1:
            raise HTTPException(409, "Your workstation reservation has expired. Re-enter the workstation.")
    return {"ok": True, "expires_at": expires_at}


@app.post("/api/workspaces/{workspace_id}/stations/{station_id}/release")
def release_station(workspace_id: str, station_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    workspace_access(workspace_id, user)
    with db_conn() as db:
        db.execute("DELETE FROM station_sessions WHERE workspace_id=? AND station_id=? AND user_id=?",
                   (workspace_id, station_id[:100], user["id"]))
    return {"ok": True, "released": station_id[:100]}


@app.get("/api/workspaces/{workspace_id}/live")
async def workspace_live_state(workspace_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Safe, workspace-scoped live workstation state for in-world monitor mirrors."""
    workspace_access(workspace_id, user)
    online_players = await live.snapshot(workspace_id)
    player_by_id = {str(item.get("user_id") or ""): item for item in online_players}
    with db_conn() as db:
        db.execute("DELETE FROM station_sessions WHERE expires_at<?", (utc_now(),))
        rows = db.execute(
            "SELECT u.id,u.display_name,u.role,w.state,w.capabilities_json,w.runtime_json,w.last_heartbeat "
            "FROM users u LEFT JOIN worker_state w ON w.user_id=u.id "
            "WHERE EXISTS (SELECT 1 FROM workspace_members m WHERE m.workspace_id=? AND m.user_id=u.id) "
            "OR EXISTS (SELECT 1 FROM workspaces ws WHERE ws.id=? AND ws.owner_id=u.id) "
            "ORDER BY u.created_at",
            (workspace_id, workspace_id),
        ).fetchall()
    workers: list[dict[str, Any]] = []
    guest_view = user.get("role") == "guest"
    for row in rows:
        player = player_by_id.get(row["id"], {})
        runtime = json_load(row["runtime_json"], {})
        if guest_view and not player:
            # Quick-join guests receive live room presence, not the host's
            # offline user inventory or processing-machine diagnostics.
            continue
        workers.append({
            "user_id": row["id"], "display_name": row["display_name"], "role": row["role"],
            "state": ("online" if guest_view else (row["state"] or "offline")), "online": bool(player),
            "capabilities": {} if guest_view else json_load(row["capabilities_json"], {}),
            "position": player.get("position", {"x": 0, "y": 0, "z": 0}),
            "yaw": player.get("yaw", 0),
            "station_id": str(player.get("station_id") or ("" if guest_view else runtime.get("station_id") or "")),
            "work_mode": str(player.get("work_mode") or ("walking" if guest_view else ("working" if runtime.get("current_task_id") else "walking"))),
            "runtime": {} if guest_view else runtime,
            "last_heartbeat": None if guest_view else row["last_heartbeat"],
        })
    with db_conn() as db:
        reservations = db.execute(
            "SELECT s.station_id,s.user_id,u.display_name,s.expires_at FROM station_sessions s "
            "JOIN users u ON u.id=s.user_id WHERE s.workspace_id=? AND s.expires_at>=?",
            (workspace_id, utc_now()),
        ).fetchall()
    return {"workspace_id": workspace_id, "workers": workers, "online_count": len(online_players),
            "stations": [dict(item) for item in reservations]}


@app.post("/api/workspaces/{workspace_id}/rooms")
def add_room(workspace_id: str, payload: RoomCreate, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    workspace_access(workspace_id, user)
    workspace_owner_or_admin(workspace_id, user)
    rid = "room_" + uuid.uuid4().hex[:10]
    with db_conn() as db:
        db.execute("INSERT INTO rooms VALUES(?,?,?,?,?,?,?)", (rid, workspace_id, payload.name.strip(), payload.kind,
                   json_dump(payload.position), json_dump(payload.tools), utc_now()))
    awaitable = {"id": rid, "workspace_id": workspace_id, "name": payload.name.strip(), "kind": payload.kind,
                 "position": payload.position, "tools": payload.tools}
    return awaitable


@app.delete("/api/workspaces/{workspace_id}/rooms/{room_id}")
def delete_room(workspace_id: str, room_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    workspace_access(workspace_id, user)
    workspace_owner_or_admin(workspace_id, user)
    with db_conn() as db:
        cur = db.execute("DELETE FROM rooms WHERE id=? AND workspace_id=?", (room_id, workspace_id))
        if not cur.rowcount:
            raise HTTPException(404, "Room not found")
    return {"ok": True, "deleted": room_id}


@app.post("/api/workspaces/{workspace_id}/members")
def add_workspace_member(workspace_id: str, payload: WorkspaceMemberCreate, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    workspace_access(workspace_id, user)
    workspace_owner_or_admin(workspace_id, user)
    with db_conn() as db:
        candidate = db.execute("SELECT id,display_name FROM users WHERE id=? AND enabled=1", (payload.user_id,)).fetchone()
        if not candidate:
            raise HTTPException(404, "User not found or disabled")
        db.execute("INSERT OR IGNORE INTO workspace_members(workspace_id,user_id,member_role,joined_at) VALUES(?,?,?,?)",
                   (workspace_id, candidate["id"], "member", utc_now()))
    return {"ok": True, "user_id": candidate["id"], "display_name": candidate["display_name"]}


@app.get("/api/workspaces/{workspace_id}/members")
def list_workspace_members(workspace_id: str, user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    workspace_access(workspace_id, user)
    with db_conn() as db:
        rows = db.execute("SELECT m.user_id,m.member_role,u.display_name,u.role FROM workspace_members m JOIN users u ON u.id=m.user_id WHERE m.workspace_id=? ORDER BY m.joined_at", (workspace_id,)).fetchall()
    return [dict(row) for row in rows]


def _validate_schema(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    allowed_types = {"string", "integer", "number", "boolean", "date", "array", "object"}
    if not fields or len(fields) > 100:
        raise HTTPException(400, "The task schema must contain between 1 and 100 fields")
    output, seen = [], set()
    for i, field in enumerate(fields, start=1):
        name = str(field.get("name") or "").strip()
        if not name or not name.replace("_", "a").isalnum() or not (name[0].isalpha() or name[0] == "_"):
            raise HTTPException(400, f"Schema field {i} needs an English snake_case name")
        if name in seen:
            raise HTTPException(400, f"Duplicate schema field: {name}")
        kind = str(field.get("type") or "string").lower()
        if kind not in allowed_types:
            raise HTTPException(400, f"Unsupported field type: {kind}")
        seen.add(name)
        output.append({"name": name, "label": str(field.get("label") or name)[:120], "type": kind,
                       "required": bool(field.get("required", False)), "description": str(field.get("description") or "")[:600]})
    return output


def _normalise_chunks(chunks: list[list[dict[str, Any] | str]]) -> list[list[dict[str, Any]]]:
    normalized: list[list[dict[str, Any]]] = []
    for chunk_index, chunk in enumerate(chunks):
        rows: list[dict[str, Any]] = []
        for item in chunk:
            row = {"text": item} if isinstance(item, str) else dict(item)
            text_value = str(row.get("text") or "").strip()
            if not text_value:
                continue
            rows.append({"text": text_value[:14000], "posted_at": str(row.get("posted_at") or "")[:100],
                         "source_ref": str(row.get("source_ref") or f"chunk-{chunk_index}-item-{len(rows)}")[:300]})
        if rows:
            normalized.append(rows)
    if not normalized:
        raise HTTPException(400, "The task contains no non-empty source records")
    return normalized


def get_task_detail(task_id: str, user: dict[str, Any]) -> dict[str, Any]:
    with db_conn() as db:
        task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not task:
            raise HTTPException(404, "Task not found")
        assignment = db.execute("SELECT * FROM task_assignments WHERE task_id=? AND user_id=?", (task_id, user["id"])).fetchone()
        if user["role"] != "admin" and not assignment:
            raise HTTPException(403, "This task has not been assigned to you")
        assignments = db.execute("SELECT a.user_id,a.state,a.accepted_at,u.display_name FROM task_assignments a JOIN users u ON u.id=a.user_id WHERE a.task_id=?", (task_id,)).fetchall()
        counts = db.execute("SELECT state,COUNT(*) AS n FROM task_chunks WHERE task_id=? GROUP BY state", (task_id,)).fetchall()
        chunk_count = db.execute("SELECT COUNT(*) FROM task_chunks WHERE task_id=?", (task_id,)).fetchone()[0]
        sample_rows = db.execute("SELECT payload_json FROM task_chunks WHERE task_id=? ORDER BY chunk_index LIMIT 1", (task_id,)).fetchone()
    sample = json_load(sample_rows[0], [])[:3] if sample_rows else []
    return {
        "id": task["id"], "workspace_id": task["workspace_id"], "title": task["title"],
        "description": task["description"], "source_label": task["source_label"],
        "source_sample": sample, "schema": json_load(task["schema_json"], []), "prompt": task["prompt"],
        "requirements": json_load(task["requirements_json"], {}), "status": task["status"],
        "chunk_count": chunk_count, "chunks": {row["state"]: row["n"] for row in counts},
        "assignments": [dict(row) for row in assignments],
        "my_assignment": dict(assignment) if assignment else None,
        "created_at": task["created_at"], "created_by": task["created_by"],
        "acceptance_notice": "Accepting authorizes this workstation to process assigned source chunks using its own configured Agent Shadi instance and local model. Local resource policy remains under the worker's control.",
    }


@app.post("/api/tasks")
def create_task(payload: TaskCreate, admin: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    workspace_access(payload.workspace_id, admin)
    schema = _validate_schema(payload.schema_fields)
    chunks = _normalise_chunks(payload.source_chunks)
    requirements = {
        "min_ram_mb": max(0, int(payload.requirements.get("min_ram_mb", 0))),
        "min_vram_mb": max(0, int(payload.requirements.get("min_vram_mb", 0))),
        "model_family": str(payload.requirements.get("model_family") or "any")[:80],
        "model_name": str(payload.requirements.get("model_name") or "")[:160],
        "notes": str(payload.requirements.get("notes") or "")[:1000],
        "data_handling": str(payload.requirements.get("data_handling") or "The assigned worker processes this chunk on its own workstation.")[:1000],
    }
    with db_conn() as db:
        for user_id in payload.assignees:
            if not db.execute("SELECT 1 FROM users WHERE id=? AND enabled=1", (user_id,)).fetchone():
                raise HTTPException(400, f"Unknown or disabled assignee: {user_id}")
        task_id = "task_" + uuid.uuid4().hex[:12]
        now = utc_now()
        db.execute(
            "INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, payload.workspace_id, payload.title.strip(), payload.description.strip(), payload.source_label.strip(),
             json_dump(chunks[0][:3]), json_dump(schema), payload.prompt.strip(), json_dump(requirements),
             "draft", admin["id"], now, now),
        )
        for user_id in sorted(set(payload.assignees)):
            db.execute("INSERT INTO task_assignments VALUES(?,?, 'assigned',NULL,?)", (task_id, user_id, now))
            db.execute("INSERT OR IGNORE INTO workspace_members(workspace_id,user_id,member_role,joined_at) VALUES(?,?,?,?)",
                       (payload.workspace_id, user_id, "member", now))
        for index, chunk in enumerate(chunks):
            db.execute("INSERT INTO task_chunks(id,task_id,chunk_index,payload_json,state,created_at) VALUES(?,?,?,?,?,?)",
                       ("chk_" + uuid.uuid4().hex[:12], task_id, index, json_dump(chunk), "queued", now))
    return get_task_detail(task_id, admin)


@app.post("/api/tasks/{task_id}/publish")
async def publish_task(task_id: str, admin: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    with db_conn() as db:
        task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not task:
            raise HTTPException(404, "Task not found")
        if task["status"] != "draft":
            raise HTTPException(409, f"Only draft tasks can be published (current state: {task['status']})")
        db.execute("UPDATE tasks SET status='published',updated_at=? WHERE id=?", (utc_now(), task_id))
        workspace_id = task["workspace_id"]
    await live.broadcast(workspace_id, {"type": "task_update", "task_id": task_id, "status": "published"})
    return get_task_detail(task_id, admin)


@app.post("/api/demo/task")
async def create_demo_task(admin: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    """Create a small synthetic task assigned to all active workspace members."""
    with db_conn() as db:
        member_rows = db.execute(
            "SELECT u.id FROM users u WHERE u.enabled=1 AND "
            "(u.role='admin' OR EXISTS (SELECT 1 FROM workspace_members m "
            "WHERE m.workspace_id='main' AND m.user_id=u.id)) ORDER BY u.created_at"
        ).fetchall()
    assignees = [str(row["id"]) for row in member_rows] or [str(admin["id"])]
    payload = TaskCreate(
        workspace_id="main",
        title="Persian property listings — local demo",
        description=(
            "A small synthetic test task. Extract only facts explicitly present in each "
            "Persian source message. Keep original Persian text and source references. "
            "Results remain pending until the admin reviews them."
        ),
        source_label="Synthetic Persian messages",
        source_chunks=[
            [
                {"text": "آپارتمان ۸۰ متری، دو خواب، طبقه سوم، قیمت ۵ میلیارد تومان، محدوده صادقیه.", "posted_at": "1405/08/20", "source_ref": "demo-001"},
                {"text": "واحد ۱۱۰ متری سه خواب، پارکینگ و آسانسور، قیمت ۸ میلیارد و ۲۰۰ میلیون تومان.", "posted_at": "1405/08/21", "source_ref": "demo-002"},
            ],
            [
                {"text": "فروش آپارتمان ۷۵ متری، یک خواب، بدون پارکینگ، قیمت توافقی در جنت‌آباد.", "posted_at": "1405/08/22", "source_ref": "demo-003"},
                {"text": "خانه ۱۳۰ متری، سه خواب، حیاط‌دار، قیمت ۱۲ میلیارد تومان.", "posted_at": "1405/08/23", "source_ref": "demo-004"},
            ],
        ],
        schema_fields=[
            {"name": "property_type", "label": "نوع ملک", "type": "string", "required": False, "description": "نوع ملک در صورت ذکر صریح"},
            {"name": "area_m2", "label": "متراژ", "type": "integer", "required": False, "description": "مساحت بر حسب متر مربع"},
            {"name": "bedrooms", "label": "تعداد خواب", "type": "integer", "required": False, "description": "تعداد اتاق خواب"},
            {"name": "price_toman", "label": "قیمت تومان", "type": "integer", "required": False, "description": "قیمت کل به تومان؛ فقط در صورت وضوح واحد و مقدار"},
            {"name": "location", "label": "محدوده", "type": "string", "required": False, "description": "محله یا محدوده ذکرشده"},
            {"name": "amenities", "label": "امکانات", "type": "array", "required": False, "description": "امکاناتی مانند پارکینگ و آسانسور"},
        ],
        prompt=(
            "Extract Persian real-estate listing details. Do not invent missing facts. "
            "Keep location and descriptions in Persian. Normalize Persian/Arabic characters "
            "and digits where possible. Return null for unsupported values. Convert clearly "
            "stated prices into integer Toman only when unambiguous. Return exactly the schema."
        ),
        requirements={"min_ram_mb": 2048, "min_vram_mb": 1024, "model_family": "local-instruct",
                      "notes": "Small local instruct model; one worker at a time.",
                      "data_handling": "Synthetic demo content only."},
        assignees=assignees,
    )
    created = create_task(payload, admin)
    published = await publish_task(created["id"], admin)
    return {"ok": True, "task": published, "message": "Demo task created and assigned to all active workspace members. Each worker must accept before its local node can lease chunks."}


@app.get("/api/tasks")
def list_tasks(user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    with db_conn() as db:
        if user["role"] == "admin":
            rows = db.execute("SELECT * FROM tasks ORDER BY created_at DESC").fetchall()
        else:
            rows = db.execute("SELECT t.* FROM tasks t JOIN task_assignments a ON a.task_id=t.id WHERE a.user_id=? AND t.status!='draft' ORDER BY t.created_at DESC", (user["id"],)).fetchall()
        result = []
        for row in rows:
            assignment = db.execute("SELECT state FROM task_assignments WHERE task_id=? AND user_id=?", (row["id"], user["id"])).fetchone()
            counts = db.execute("SELECT state,COUNT(*) n FROM task_chunks WHERE task_id=? GROUP BY state", (row["id"],)).fetchall()
            total = db.execute("SELECT COUNT(*) FROM task_chunks WHERE task_id=?", (row["id"],)).fetchone()[0]
            result.append({"id": row["id"], "title": row["title"], "description": row["description"],
                           "status": row["status"], "source_label": row["source_label"], "chunk_count": total,
                           "chunks": {x["state"]: x["n"] for x in counts},
                           "assignment_state": assignment["state"] if assignment else None})
    return result


@app.get("/api/tasks/{task_id}")
def task_detail(task_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return get_task_detail(task_id, user)


@app.post("/api/tasks/{task_id}/accept")
async def accept_task(task_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db_conn() as db:
        task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not task:
            raise HTTPException(404, "Task not found")
        assignment = db.execute("SELECT state FROM task_assignments WHERE task_id=? AND user_id=?", (task_id, user["id"])).fetchone()
        if not assignment:
            raise HTTPException(403, "You are not assigned to this task")
        if task["status"] not in {"published", "in_progress"}:
            raise HTTPException(409, "This task is not available for acceptance")
        if assignment["state"] == "declined":
            raise HTTPException(409, "You previously declined this task; ask the admin to reassign it")
        db.execute("UPDATE task_assignments SET state='accepted',accepted_at=? WHERE task_id=? AND user_id=?", (utc_now(), task_id, user["id"]))
        db.execute("UPDATE tasks SET status='in_progress',updated_at=? WHERE id=? AND status='published'", (utc_now(), task_id))
        workspace_id = task["workspace_id"]
    await live.broadcast(workspace_id, {"type": "task_update", "task_id": task_id, "status": "in_progress"})
    return get_task_detail(task_id, user)


@app.post("/api/tasks/{task_id}/decline")
async def decline_task(task_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db_conn() as db:
        cur = db.execute("UPDATE task_assignments SET state='declined' WHERE task_id=? AND user_id=? AND state='assigned'", (task_id, user["id"]))
        if not cur.rowcount:
            raise HTTPException(409, "Task cannot be declined in its current state")
        row = db.execute("SELECT workspace_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        workspace_id = row["workspace_id"]
    await live.broadcast(workspace_id, {"type": "assignment_update", "task_id": task_id, "user_id": user["id"], "state": "declined"})
    return {"ok": True, "state": "declined"}


def _parse_ts(value: str | None) -> datetime:
    try:
        return datetime.fromisoformat(value or "").astimezone(timezone.utc)
    except ValueError:
        return datetime.fromtimestamp(0, timezone.utc)


@app.post("/api/tasks/{task_id}/lease")
def lease_chunk(task_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db_conn() as db:
        db.execute("BEGIN IMMEDIATE")
        task = db.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not task or task["status"] not in {"in_progress", "published"}:
            raise HTTPException(409, "Task is not accepting new chunk leases")
        assignment = db.execute("SELECT state FROM task_assignments WHERE task_id=? AND user_id=?", (task_id, user["id"])).fetchone()
        if not assignment or assignment["state"] != "accepted":
            raise HTTPException(403, "Accept the complete task details before requesting a chunk")
        # Expired leases are safe to reclaim; the previous worker must heartbeat while processing.
        expired = db.execute("SELECT id FROM task_chunks WHERE task_id=? AND state='leased' AND lease_expires_at<?", (task_id, utc_now())).fetchall()
        for item in expired:
            db.execute("UPDATE task_chunks SET state='queued',owner_id=NULL,lease_hash=NULL,lease_expires_at=NULL WHERE id=?", (item["id"],))
        chunk = db.execute("SELECT * FROM task_chunks WHERE task_id=? AND state='queued' ORDER BY chunk_index LIMIT 1", (task_id,)).fetchone()
        if not chunk:
            return {"available": False, "message": "No unclaimed chunks remain"}
        lease_token = secrets.token_urlsafe(32)
        expires = (datetime.now(timezone.utc) + timedelta(seconds=LEASE_SECONDS)).isoformat(timespec="seconds")
        db.execute("UPDATE task_chunks SET state='leased',owner_id=?,lease_hash=?,lease_expires_at=?,attempts=attempts+1 WHERE id=?",
                   (user["id"], token_hash(lease_token), expires, chunk["id"]))
        payload = json_load(chunk["payload_json"], [])
        db.execute("UPDATE worker_state SET state='processing',last_heartbeat=? WHERE user_id=?", (utc_now(), user["id"]))
    with db_conn() as db:
        db.execute("UPDATE tasks SET status='in_progress',updated_at=? WHERE id=? AND status='published'", (utc_now(), task_id))
    return {"available": True, "task_id": task_id, "chunk_id": chunk["id"], "chunk_index": chunk["chunk_index"],
            "lease_token": lease_token, "lease_expires_at": expires, "records": payload}


def _verify_lease(db: sqlite3.Connection, chunk_id: str, user_id: str, lease_token: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM task_chunks WHERE id=?", (chunk_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Chunk not found")
    if row["state"] != "leased" or row["owner_id"] != user_id or not hmac.compare_digest(row["lease_hash"] or "", token_hash(lease_token)):
        raise HTTPException(409, "Chunk lease is no longer owned by this workstation")
    if _parse_ts(row["lease_expires_at"]) < datetime.now(timezone.utc):
        raise HTTPException(409, "Chunk lease expired; request a new chunk")
    return row


@app.post("/api/chunks/{chunk_id}/heartbeat")
def chunk_heartbeat(chunk_id: str, payload: ChunkRelease, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db_conn() as db:
        row = _verify_lease(db, chunk_id, user["id"], payload.lease_token)
        expires = (datetime.now(timezone.utc) + timedelta(seconds=LEASE_SECONDS)).isoformat(timespec="seconds")
        db.execute("UPDATE task_chunks SET lease_expires_at=? WHERE id=?", (expires, chunk_id))
    return {"ok": True, "lease_expires_at": expires}


@app.post("/api/chunks/{chunk_id}/complete")
async def complete_chunk(chunk_id: str, payload: ChunkComplete, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db_conn() as db:
        chunk = _verify_lease(db, chunk_id, user["id"], payload.lease_token)
        task_id = chunk["task_id"]
        inserted = 0
        for record in payload.records:
            source_text = str(record.get("source_text") or record.get("raw_text") or "").strip()
            fp = str(record.get("fingerprint") or fingerprint(source_text))
            if not fp:
                continue
            cur = db.execute(
                "INSERT OR IGNORE INTO task_results(id,task_id,chunk_id,worker_id,source_text,source_ref,posted_at,fingerprint,data_json,provenance_json,warnings_json,errors_json,confidence,decision,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("res_" + uuid.uuid4().hex[:14], task_id, chunk_id, user["id"], source_text,
                 str(record.get("source_ref") or "")[:300], str(record.get("posted_at") or "")[:100], fp,
                 json_dump(record.get("data") or {}), json_dump(record.get("provenance") or {}),
                 json_dump(record.get("warnings") or []), json_dump(record.get("errors") or []),
                 float(record.get("confidence") or 0), "needs_review", utc_now()),
            )
            inserted += cur.rowcount
        db.execute("UPDATE task_chunks SET state='completed',lease_hash=NULL,lease_expires_at=NULL,result_count=?,error=?,completed_at=? WHERE id=?",
                   (inserted, payload.error, utc_now(), chunk_id))
        task = db.execute("SELECT workspace_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        remaining = db.execute("SELECT COUNT(*) FROM task_chunks WHERE task_id=? AND state!='completed'", (task_id,)).fetchone()[0]
        if remaining == 0:
            db.execute("UPDATE tasks SET status='review',updated_at=? WHERE id=?", (utc_now(), task_id))
        workspace_id = task["workspace_id"]
    await live.broadcast(workspace_id, {"type": "task_progress", "task_id": task_id, "chunk_id": chunk_id, "state": "completed", "remaining": remaining})
    return {"ok": True, "inserted_records": inserted, "remaining_chunks": remaining, "task_status": "review" if remaining == 0 else "in_progress"}


@app.post("/api/chunks/{chunk_id}/release")
def release_chunk(chunk_id: str, payload: ChunkRelease, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    with db_conn() as db:
        row = _verify_lease(db, chunk_id, user["id"], payload.lease_token)
        db.execute("UPDATE task_chunks SET state='queued',owner_id=NULL,lease_hash=NULL,lease_expires_at=NULL,error=? WHERE id=?",
                   (payload.reason, chunk_id))
        db.execute("UPDATE worker_state SET state='paused',last_heartbeat=? WHERE user_id=?", (utc_now(), user["id"]))
    return {"ok": True, "state": "queued"}


@app.get("/api/tasks/{task_id}/results")
def task_results(task_id: str, user: dict[str, Any] = Depends(current_user)) -> list[dict[str, Any]]:
    detail = get_task_detail(task_id, user)
    if user["role"] != "admin":
        raise HTTPException(403, "Only the admin can inspect the shared result set")
    with db_conn() as db:
        rows = db.execute("SELECT * FROM task_results WHERE task_id=? ORDER BY created_at", (task_id,)).fetchall()
    return [{"id": r["id"], "source_text": r["source_text"], "source_ref": r["source_ref"],
             "posted_at": r["posted_at"], "data": json_load(r["data_json"], {}),
             "provenance": json_load(r["provenance_json"], {}), "warnings": json_load(r["warnings_json"], []),
             "errors": json_load(r["errors_json"], []), "confidence": r["confidence"], "decision": r["decision"],
             "worker_id": r["worker_id"], "chunk_id": r["chunk_id"], "review_note": r["review_note"]} for r in rows]


@app.post("/api/results/{result_id}/decision")
def decide_result(result_id: str, payload: ResultDecision, admin: dict[str, Any] = Depends(admin_user)) -> dict[str, Any]:
    if payload.decision not in {"approved", "rejected", "needs_review"}:
        raise HTTPException(400, "Decision must be approved, rejected or needs_review")
    with db_conn() as db:
        cur = db.execute("UPDATE task_results SET decision=?,review_note=? WHERE id=?", (payload.decision, payload.note, result_id))
        if not cur.rowcount:
            raise HTTPException(404, "Result not found")
        row = db.execute("SELECT task_id FROM task_results WHERE id=?", (result_id,)).fetchone()
        pending = db.execute("SELECT COUNT(*) FROM task_results WHERE task_id=? AND decision='needs_review'", (row["task_id"],)).fetchone()[0]
        chunks_left = db.execute("SELECT COUNT(*) FROM task_chunks WHERE task_id=? AND state!='completed'", (row["task_id"],)).fetchone()[0]
        if pending == 0 and chunks_left == 0:
            db.execute("UPDATE tasks SET status='completed',updated_at=? WHERE id=?", (utc_now(), row["task_id"]))
    return {"ok": True, "decision": payload.decision}


@app.get("/api/tasks/{task_id}/export")
def export_task(task_id: str, format: str = "xlsx", user: dict[str, Any] = Depends(current_user)) -> StreamingResponse:
    if user["role"] != "admin":
        raise HTTPException(403, "Only the admin can export a shared dataset")
    if format not in {"csv", "xlsx"}:
        raise HTTPException(400, "Format must be csv or xlsx")
    with db_conn() as db:
        task = db.execute("SELECT title,source_label,schema_json FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not task:
            raise HTTPException(404, "Task not found")
        rows = db.execute("SELECT * FROM task_results WHERE task_id=? AND decision='approved' ORDER BY created_at", (task_id,)).fetchall()
    schema = json_load(task["schema_json"], [])
    columns = [f["name"] for f in schema]
    columns.extend(["source_label", "source_ref", "posted_at", "source_text", "worker_id", "chunk_id",
                    "confidence", "field_provenance", "warnings", "errors"])
    export_rows = []
    for row in rows:
        values = json_load(row["data_json"], {})
        values.update({
            "source_label": task["source_label"], "source_ref": row["source_ref"],
            "posted_at": row["posted_at"], "source_text": row["source_text"],
            "worker_id": row["worker_id"], "chunk_id": row["chunk_id"],
            "confidence": row["confidence"],
            "field_provenance": json_dump(json_load(row["provenance_json"], {})),
            "warnings": json_dump(json_load(row["warnings_json"], [])),
            "errors": json_dump(json_load(row["errors_json"], [])),
        })
        export_rows.append(values)
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in task["title"]).strip("_") or "dataset"
    if format == "csv":
        buffer = io.StringIO(newline="")
        writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(export_rows)
        content = buffer.getvalue().encode("utf-8-sig")
        return StreamingResponse(io.BytesIO(content), media_type="text/csv; charset=utf-8",
                                 headers={"Content-Disposition": f'attachment; filename="{safe}.csv"'})

    workbook = Workbook(write_only=True)
    sheet = workbook.create_sheet(title="Approved Data")
    sheet.append(columns)
    for row in export_rows:
        sheet.append([row.get(column) if row.get(column) is not None else None for column in columns])
    buffer = io.BytesIO()
    workbook.save(buffer)
    buffer.seek(0)
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{safe}.xlsx"'},
    )


@app.post("/api/workers/me/heartbeat")
def worker_heartbeat(payload: WorkerHeartbeat, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if user["role"] == "guest":
        raise HTTPException(403, "LAN guests cannot register processing workers")
    allowed = {"idle", "accepted", "processing", "paused", "offline", "error"}
    state = payload.state if payload.state in allowed else "idle"
    with db_conn() as db:
        db.execute(
            "INSERT INTO worker_state(user_id,state,capabilities_json,runtime_json,last_heartbeat) VALUES(?,?,?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET state=excluded.state,capabilities_json=excluded.capabilities_json,runtime_json=excluded.runtime_json,last_heartbeat=excluded.last_heartbeat",
            (user["id"], state, json_dump(payload.capabilities), json_dump(payload.runtime), utc_now()),
        )
    return {"ok": True, "state": state, "local_limits_are_not_shared": True}


@app.get("/api/workers")
def list_workers(admin: dict[str, Any] = Depends(admin_user)) -> list[dict[str, Any]]:
    with db_conn() as db:
        rows = db.execute("SELECT u.id,u.display_name,u.role,w.state,w.capabilities_json,w.runtime_json,w.last_heartbeat FROM users u LEFT JOIN worker_state w ON w.user_id=u.id WHERE u.role!='guest' ORDER BY u.created_at").fetchall()
    return [{"id": r["id"], "display_name": r["display_name"], "role": r["role"], "state": r["state"] or "offline",
             "capabilities": json_load(r["capabilities_json"], {}), "runtime": json_load(r["runtime_json"], {}),
             "last_heartbeat": r["last_heartbeat"]} for r in rows]


@app.websocket("/ws/{workspace_id}/screen")
async def workspace_screen_socket(websocket: WebSocket, workspace_id: str) -> None:
    """Isolated, latest-frame-only channel for read-only workstation previews.

    It deliberately uses a different WebSocket from world presence and pose
    updates. JPEG frames are binary (not base64 JSON) and each receiver has a
    bounded queue so a slow viewer cannot block world synchronization or other
    viewers.
    """
    origin = websocket.headers.get("origin")
    if not _browser_websocket_origin_allowed(origin):
        await websocket.close(code=4403, reason="Browser origin is not allowed")
        return
    await websocket.accept()
    user: dict[str, Any] | None = None
    record: dict[str, Any] | None = None
    try:
        first = await asyncio.wait_for(websocket.receive_json(), timeout=10)
        if first.get("type") != "auth":
            await websocket.close(code=4401, reason="Send an auth message first")
            return
        candidate = token_hash(str(first.get("token") or ""))
        with db_conn() as db:
            rows = db.execute("SELECT * FROM users WHERE enabled=1").fetchall()
            user_row = next((row for row in rows if hmac.compare_digest(row["token_hash"], candidate)), None)
        if not user_row:
            await websocket.close(code=4401, reason="Invalid token")
            return
        user = dict(user_row)
        try:
            workspace_access(workspace_id, user)
        except HTTPException as exc:
            await websocket.close(code=4403, reason=str(exc.detail)[:120])
            return

        record, active_shares = await live.register_screen(workspace_id, user, websocket)
        await websocket.send_json({
            "type": "screen_welcome",
            "workspace_id": workspace_id,
            "active_shares": active_shares,
            "transport": "binary-jpeg-v1",
            "max_frame_bytes": SCREEN_SHARE_MAX_BYTES,
        })
        live.start_screen_sender(workspace_id, user["id"], record)
        last_screen_frame_at = 0.0

        while True:
            event = await websocket.receive()
            if event.get("type") == "websocket.disconnect":
                break
            binary_packet = event.get("bytes")
            if binary_packet is not None:
                decoded = _decode_screen_frame_packet(binary_packet)
                if decoded is None:
                    continue
                station_id, jpeg = decoded
                now_mono = time.monotonic()
                if now_mono - last_screen_frame_at < 0.40:
                    continue
                with db_conn() as db:
                    owned = db.execute(
                        "SELECT 1 FROM station_sessions WHERE workspace_id=? AND station_id=? AND user_id=? AND expires_at>=?",
                        (workspace_id, station_id, user["id"], utc_now()),
                    ).fetchone()
                if not owned:
                    continue
                packet = _encode_screen_frame_packet(station_id, user["id"], jpeg)
                last_screen_frame_at = now_mono
                await live.publish_screen_packet(workspace_id, station_id, user["id"], packet)
                continue

            text_message = event.get("text")
            if not text_message:
                continue
            try:
                message = json.loads(text_message)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict):
                continue
            if message.get("type") == "screen_share_stop":
                station_id = str(message.get("station_id") or "").strip()[:100]
                if not station_id:
                    continue
                with db_conn() as db:
                    owned = db.execute(
                        "SELECT 1 FROM station_sessions WHERE workspace_id=? AND station_id=? AND user_id=? AND expires_at>=?",
                        (workspace_id, station_id, user["id"], utc_now()),
                    ).fetchone()
                if owned:
                    await live.stop_screen(workspace_id, station_id, user["id"])
            elif message.get("type") == "ping":
                await websocket.send_json({"type": "pong", "time": utc_now()})
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    finally:
        if user is not None and record is not None:
            await live.remove_screen(workspace_id, user["id"], record)


@app.websocket("/ws/{workspace_id}")
async def workspace_socket(websocket: WebSocket, workspace_id: str) -> None:
    """Low-bandwidth, reliable control/presence channel for the shared world."""
    origin = websocket.headers.get("origin")
    if not _browser_websocket_origin_allowed(origin):
        await websocket.close(code=4403, reason="Browser origin is not allowed")
        return
    await websocket.accept()
    user: dict[str, Any] | None = None
    try:
        first = await asyncio.wait_for(websocket.receive_json(), timeout=10)
        if first.get("type") != "auth":
            await websocket.close(code=4401, reason="Send an auth message first")
            return
        token = str(first.get("token") or "")
        candidate = token_hash(token)
        with db_conn() as db:
            rows = db.execute("SELECT * FROM users WHERE enabled=1").fetchall()
            user_row = next((r for r in rows if hmac.compare_digest(r["token_hash"], candidate)), None)
        if not user_row:
            await websocket.close(code=4401, reason="Invalid token")
            return
        user = dict(user_row)
        try:
            workspace_access(workspace_id, user)
        except HTTPException as exc:
            await websocket.close(code=4403, reason=str(exc.detail)[:120])
            return
        players = await live.join(workspace_id, user, websocket)
        last_station_renewal = 0.0
        active_station_lease = ""
        last_screen_frame_at = 0.0
        await websocket.send_json({
            "type": "welcome",
            "workspace_id": workspace_id,
            "user": {"id": user["id"], "display_name": user["display_name"], "role": user["role"]},
            "players": players,
        })
        while True:
            message = await websocket.receive_json()
            if message.get("type") == "pose":
                pos = message.get("position") or {}
                try:
                    position = {k: max(-10000.0, min(10000.0, float(pos.get(k, 0)))) for k in ("x", "y", "z")}
                    yaw = max(-100000.0, min(100000.0, float(message.get("yaw", 0))))
                except (TypeError, ValueError):
                    continue
                station_id = str(message.get("station_id") or "")[:100]
                work_mode = str(message.get("work_mode") or "walking")
                if station_id:
                    if station_id != active_station_lease:
                        active_station_lease = station_id
                        last_station_renewal = 0.0
                    # Station leases are renewed independently of the high-rate pose updates.
                    if time.monotonic() - last_station_renewal >= 5.0:
                        expiry = (datetime.now(timezone.utc) + timedelta(seconds=STATION_SESSION_GRACE_SECONDS)).isoformat(timespec="seconds")
                        with db_conn() as db:
                            cur = db.execute(
                                "UPDATE station_sessions SET expires_at=? WHERE workspace_id=? AND station_id=? AND user_id=?",
                                (expiry, workspace_id, station_id, user["id"]),
                            )
                        last_station_renewal = time.monotonic()
                        if cur.rowcount != 1:
                            station_id = ""
                            work_mode = "walking"
                            active_station_lease = ""
                else:
                    active_station_lease = ""
                    last_station_renewal = 0.0
                await live.update_pose(workspace_id, user["id"], position, yaw, station_id, work_mode)
            elif message.get("type") in {"screen_frame", "screen_share_stop"}:
                # Backward compatibility for older clients. New clients use the
                # isolated binary /screen channel and never put media on this socket.
                station_id = str(message.get("station_id") or "")[:100]
                if not station_id or station_id != active_station_lease:
                    continue
                now_mono = time.monotonic()
                with db_conn() as db:
                    owned = db.execute(
                        "SELECT 1 FROM station_sessions WHERE workspace_id=? AND station_id=? AND user_id=? AND expires_at>=?",
                        (workspace_id, station_id, user["id"], utc_now()),
                    ).fetchone()
                if not owned:
                    continue
                if message.get("type") == "screen_share_stop":
                    await live.broadcast(workspace_id, {
                        "type": "screen_share_stopped", "station_id": station_id,
                        "owner_id": user["id"],
                    }, exclude=user["id"])
                    continue
                if now_mono - last_screen_frame_at < 0.40 or not _valid_screen_frame_payload(message):
                    continue
                last_screen_frame_at = now_mono
                await live.broadcast(workspace_id, {
                    "type": "screen_frame", "station_id": station_id,
                    "owner_id": user["id"], "mime": "image/jpeg", "jpeg_b64": str(message["jpeg_b64"]),
                }, exclude=user["id"])
            elif message.get("type") == "ping":
                await websocket.send_json({"type": "pong", "time": utc_now()})
    except (WebSocketDisconnect, asyncio.TimeoutError):
        pass
    finally:
        if user is not None:
            # Do not delete the workstation lease on a transient socket failure.
            # Its short expiry (30 s) acts as a reconnect grace period; an
            # explicit desk release still deletes it immediately.
            await live.leave(workspace_id, user["id"], websocket)
