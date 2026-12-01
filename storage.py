"""SQLite persistence for simulated cases, workflow state, and audit history."""

from __future__ import annotations

import json
import os
import sqlite3
import unicodedata
import uuid
import warnings
from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Generator, Sequence

from PIL import Image, UnidentifiedImageError

from dotenv import load_dotenv

from sample_data import POLICIES, SHIPMENTS

load_dotenv()

PROJECT_DIR = Path(__file__).resolve().parent
MAX_EVIDENCE_FILES = 5
MAX_EVIDENCE_FILE_SIZE = 10 * 1024 * 1024
MAX_TOTAL_EVIDENCE_SIZE = 30 * 1024 * 1024
EVIDENCE_TYPES = {
    ".jpg": ("image/jpeg", "jpeg"),
    ".jpeg": ("image/jpeg", "jpeg"),
    ".png": ("image/png", "png"),
    ".webp": ("image/webp", "webp"),
    ".gif": ("image/gif", "gif"),
    ".pdf": ("application/pdf", "pdf"),
    ".mp4": ("video/mp4", "mp4"),
    ".mov": ("video/quicktime", "mov"),
}
USER_EVIDENCE_REQUIREMENTS = {
    "delay": {
        "invoice": "Invoice / billing proof",
        "tracking_evidence": "Tracking timeline screenshot or document",
    },
    "damage": {
        "invoice": "Invoice / billing proof",
        "damage_photo": "Photo of the damaged parcel or product",
    },
    "lost": {
        "invoice": "Invoice / billing proof",
        "tracking_evidence": "Latest tracking scan or tracking screenshot",
    },
    "not_received": {
        "invoice": "Invoice / billing proof",
        "delivery_evidence": "Delivery dispute or recipient evidence",
    },
}
USER_EVIDENCE_TYPES = {
    "invoice",
    "damage_photo",
    "tracking_evidence",
    "delivery_evidence",
    "supporting_evidence",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def get_db_path(db_path: str | Path | None = None) -> Path:
    configured_path = db_path if db_path is not None else os.getenv("ORBIT_DB_PATH", "orbit_data.db")
    path = Path(configured_path).expanduser()
    return path if path.is_absolute() else PROJECT_DIR / path


@contextmanager
def connect(db_path: str | Path | None = None) -> Generator[sqlite3.Connection, None, None]:
    path = get_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_database(db_path: str | Path | None = None) -> None:
    with connect(db_path) as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS shipments (
                shipment_id TEXT PRIMARY KEY,
                record_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS policies (
                claim_type TEXT PRIMARY KEY,
                policy_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                shipment_id TEXT NOT NULL REFERENCES shipments(shipment_id),
                owner_email TEXT,
                complaint_title TEXT NOT NULL DEFAULT '',
                location TEXT,
                complaint TEXT NOT NULL,
                status TEXT NOT NULL,
                decision TEXT,
                recommendation TEXT,
                action_type TEXT,
                action_status TEXT,
                approval_status TEXT,
                requires_approval INTEGER NOT NULL DEFAULT 0,
                processing_ms INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                state_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                completed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS agent_events (
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL REFERENCES runs(run_id),
                agent TEXT NOT NULL,
                status TEXT NOT NULL,
                message TEXT NOT NULL,
                details_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS approvals (
                approval_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL UNIQUE REFERENCES runs(run_id),
                status TEXT NOT NULL,
                reviewer TEXT,
                note TEXT,
                requested_at TEXT NOT NULL,
                decided_at TEXT
            );
            CREATE TABLE IF NOT EXISTS actions (
                action_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL UNIQUE REFERENCES runs(run_id),
                action_type TEXT NOT NULL,
                requires_approval INTEGER NOT NULL,
                status TEXT NOT NULL,
                simulation INTEGER NOT NULL DEFAULT 1,
                result TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS run_attachments (
                attachment_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                filename TEXT NOT NULL,
                evidence_type TEXT NOT NULL DEFAULT 'supporting_evidence',
                media_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
                content BLOB NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit_entries (
                audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL REFERENCES runs(run_id),
                event_type TEXT NOT NULL,
                message TEXT NOT NULL,
                details_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_runs_created_at ON runs(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_run_attachments_run_id
                ON run_attachments(run_id, created_at);
            CREATE INDEX IF NOT EXISTS idx_agent_events_run_id ON agent_events(run_id, event_id);
            CREATE INDEX IF NOT EXISTS idx_audit_entries_run_id ON audit_entries(run_id, audit_id);
            """
        )
        run_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(runs)").fetchall()
        }
        if "owner_email" not in run_columns:
            connection.execute("ALTER TABLE runs ADD COLUMN owner_email TEXT")
        if "complaint_title" not in run_columns:
            connection.execute(
                "ALTER TABLE runs ADD COLUMN complaint_title TEXT NOT NULL DEFAULT ''"
            )
        if "location" not in run_columns:
            connection.execute("ALTER TABLE runs ADD COLUMN location TEXT")
        attachment_columns = {
            row["name"]
            for row in connection.execute(
                "PRAGMA table_info(run_attachments)"
            ).fetchall()
        }
        if "evidence_type" not in attachment_columns:
            connection.execute(
                "ALTER TABLE run_attachments ADD COLUMN evidence_type TEXT "
                "NOT NULL DEFAULT 'supporting_evidence'"
            )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_runs_owner_created_at
            ON runs(owner_email, created_at DESC)
            """
        )
        connection.executemany(
            "INSERT OR IGNORE INTO shipments (shipment_id, record_json) VALUES (?, ?)",
            [
                (shipment["shipment_id"], json.dumps(shipment, sort_keys=True))
                for shipment in SHIPMENTS
            ],
        )
        connection.executemany(
            "INSERT OR IGNORE INTO policies (claim_type, policy_json) VALUES (?, ?)",
            [
                (policy["claim_type"], json.dumps(policy, sort_keys=True))
                for policy in POLICIES
            ],
        )


def list_shipments(db_path: str | Path | None = None) -> list[dict[str, Any]]:
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT record_json FROM shipments ORDER BY shipment_id"
        ).fetchall()
    return [json.loads(row["record_json"]) for row in rows]


def get_shipment(shipment_id: str, db_path: str | Path | None = None) -> dict[str, Any] | None:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT record_json FROM shipments WHERE shipment_id = ?",
            (shipment_id,),
        ).fetchone()
    return json.loads(row["record_json"]) if row else None


def get_policy(claim_type: str, db_path: str | Path | None = None) -> dict[str, Any] | None:
    with connect(db_path) as connection:
        row = connection.execute(
            "SELECT policy_json FROM policies WHERE claim_type = ?",
            (claim_type,),
        ).fetchone()
    return json.loads(row["policy_json"]) if row else None


def list_policies(db_path: str | Path | None = None) -> list[dict[str, Any]]:
    with connect(db_path) as connection:
        rows = connection.execute(
            "SELECT policy_json FROM policies ORDER BY claim_type"
        ).fetchall()
    return [json.loads(row["policy_json"]) for row in rows]


def _has_evidence_signature(content: bytes, kind: str) -> bool:
    if kind == "jpeg":
        return content.startswith(b"\xff\xd8\xff")
    if kind == "png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if kind == "webp":
        return len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    if kind == "gif":
        return content.startswith((b"GIF87a", b"GIF89a"))
    if kind == "pdf":
        return content.startswith(b"%PDF-") and b"%%EOF" in content[-1024:]
    if kind in {"mp4", "mov"}:
        offset = 0
        has_file_type = False
        has_media_data = False
        has_movie_index = False
        while offset + 8 <= len(content):
            box_size = int.from_bytes(content[offset : offset + 4], "big")
            box_type = content[offset + 4 : offset + 8]
            header_size = 8
            if box_size == 1:
                if offset + 16 > len(content):
                    return False
                box_size = int.from_bytes(content[offset + 8 : offset + 16], "big")
                header_size = 16
            elif box_size == 0:
                box_size = len(content) - offset
            if box_size < header_size or offset + box_size > len(content):
                return False
            if box_type == b"ftyp":
                if box_size < header_size + 8:
                    return False
                brand = content[offset + header_size : offset + header_size + 4]
                has_file_type = (
                    brand == b"qt  " if kind == "mov" else brand != b"qt  "
                )
            elif box_type == b"mdat":
                has_media_data = True
            elif box_type in {b"moov", b"moof"}:
                has_movie_index = True
            offset += box_size
        return has_file_type and has_media_data and has_movie_index
    return False


def prepare_evidence_uploads(
    files: Sequence[tuple[str, bytes] | tuple[str, bytes, str]],
) -> list[dict[str, Any]]:
    """Validate uploaded evidence before associating it with a workflow run."""
    if len(files) > MAX_EVIDENCE_FILES:
        raise ValueError(f"Upload no more than {MAX_EVIDENCE_FILES} evidence files.")

    prepared: list[dict[str, Any]] = []
    total_size = 0
    for uploaded_file in files:
        if len(uploaded_file) == 2:
            raw_filename, content = uploaded_file
            evidence_type = "supporting_evidence"
        else:
            raw_filename, content, evidence_type = uploaded_file
        if evidence_type not in USER_EVIDENCE_TYPES:
            raise ValueError("An uploaded file has an invalid evidence category.")
        filename = raw_filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if (
            not filename
            or len(filename) > 180
            or any(unicodedata.category(char).startswith("C") for char in filename)
        ):
            raise ValueError("An uploaded file has an invalid filename.")
        if not isinstance(content, bytes) or not content:
            raise ValueError(f"{filename} is empty or could not be read.")
        if len(content) > MAX_EVIDENCE_FILE_SIZE:
            raise ValueError(f"{filename} exceeds the 10 MB per-file limit.")

        extension = Path(filename).suffix.lower()
        file_type = EVIDENCE_TYPES.get(extension)
        if file_type is None:
            raise ValueError(
                f"{filename} has an unsupported type. Upload JPG, PNG, WebP, GIF, "
                "PDF, MP4, or MOV files."
            )
        media_type, kind = file_type
        if not _has_evidence_signature(content, kind):
            raise ValueError(f"{filename} does not match its file extension.")

        if kind in {"jpeg", "png", "webp", "gif"}:
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("error", Image.DecompressionBombWarning)
                    with Image.open(BytesIO(content)) as image:
                        if image.format.lower() != kind:
                            raise ValueError(
                                f"{filename} does not contain a valid {kind.upper()} image."
                            )
                        if image.width * image.height > 20_000_000:
                            raise ValueError(f"{filename} exceeds the 20-megapixel image limit.")
                        image.verify()
            except (
                Image.DecompressionBombError,
                Image.DecompressionBombWarning,
                UnidentifiedImageError,
                OSError,
            ) as error:
                raise ValueError(f"{filename} is not a safe, valid image.") from error

        total_size += len(content)
        if total_size > MAX_TOTAL_EVIDENCE_SIZE:
            raise ValueError("Evidence files must total no more than 30 MB.")

        prepared.append(
            {
                "attachment_id": str(uuid.uuid4()),
                "filename": filename,
                "evidence_type": evidence_type,
                "media_type": media_type,
                "size_bytes": len(content),
                "content": content,
                "created_at": utc_now(),
            }
        )
    return prepared


def persist_run_attachments(
    connection: sqlite3.Connection,
    run_id: str,
    attachments: Sequence[dict[str, Any]],
) -> None:
    connection.executemany(
        """
        INSERT INTO run_attachments (
            attachment_id, run_id, filename, evidence_type, media_type, size_bytes,
            content, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                attachment["attachment_id"],
                run_id,
                attachment["filename"],
                attachment["evidence_type"],
                attachment["media_type"],
                attachment["size_bytes"],
                sqlite3.Binary(attachment["content"]),
                attachment["created_at"],
            )
            for attachment in attachments
        ],
    )


def get_run_attachment(
    attachment_id: str,
    owner_email: str,
    db_path: str | Path | None = None,
    *,
    is_admin: bool = False,
    auth_db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Return one attachment only to its owner or a verified administrator."""
    normalized_email = owner_email.strip().lower()
    if is_admin:
        from auth import require_admin

        require_admin(normalized_email, auth_db_path)
    with connect(db_path) as connection:
        row = connection.execute(
            """
            SELECT a.attachment_id, a.run_id, r.owner_email, a.filename,
                   a.media_type, a.size_bytes, a.content, a.created_at
            FROM run_attachments AS a
            JOIN runs AS r ON r.run_id = a.run_id
            WHERE a.attachment_id = ?
            """,
            (attachment_id,),
        ).fetchone()
    if row is None:
        return None
    if not is_admin and row["owner_email"] != normalized_email:
        raise PermissionError("This evidence belongs to another account.")
    return dict(row)


def validate_required_complaint_evidence(
    claim_type: str,
    files: Sequence[tuple[str, bytes] | tuple[str, bytes, str]],
) -> list[dict[str, Any]]:
    requirements = USER_EVIDENCE_REQUIREMENTS.get(claim_type)
    if requirements is None:
        raise ValueError(f"No complaint evidence requirements exist for '{claim_type}'.")
    prepared = prepare_evidence_uploads(files)
    supplied_types = {attachment["evidence_type"] for attachment in prepared}
    missing = [
        label
        for evidence_type, label in requirements.items()
        if evidence_type not in supplied_types
    ]
    if missing:
        raise ValueError("Upload the required complaint evidence: " + "; ".join(missing) + ".")
    return prepared


def list_runs(
    db_path: str | Path | None = None,
    limit: int = 50,
    owner_email: str | None = None,
    is_admin: bool = False,
) -> list[dict[str, Any]]:
    query = """
        SELECT runs.run_id, shipment_id, owner_email, complaint_title, location,
               complaint, status, decision, action_type, action_status,
               approval_status, processing_ms, error, created_at,
               (SELECT COUNT(*) FROM run_attachments
                WHERE run_attachments.run_id = runs.run_id) AS attachment_count
        FROM runs
    """
    parameters: tuple[Any, ...]
    if owner_email is not None and not is_admin:
        query += " WHERE owner_email = ?"
        parameters = (owner_email.strip().lower(), limit)
    else:
        parameters = (limit,)
    query += " ORDER BY created_at DESC LIMIT ?"
    with connect(db_path) as connection:
        rows = connection.execute(query, parameters).fetchall()
    return [dict(row) for row in rows]


def get_run_details(
    run_id: str,
    db_path: str | Path | None = None,
    owner_email: str | None = None,
    is_admin: bool = False,
) -> dict[str, Any] | None:
    with connect(db_path) as connection:
        run_row = connection.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if run_row is None or (
            owner_email is not None
            and not is_admin
            and run_row["owner_email"] != owner_email.strip().lower()
        ):
            return None
        events = connection.execute(
            "SELECT * FROM agent_events WHERE run_id = ? ORDER BY event_id",
            (run_id,),
        ).fetchall()
        approval = connection.execute(
            "SELECT * FROM approvals WHERE run_id = ?", (run_id,)
        ).fetchone()
        action = connection.execute(
            "SELECT * FROM actions WHERE run_id = ?", (run_id,)
        ).fetchone()
        audit = connection.execute(
            "SELECT * FROM audit_entries WHERE run_id = ? ORDER BY audit_id",
            (run_id,),
        ).fetchall()
        attachments = connection.execute(
            """
            SELECT attachment_id, filename, evidence_type, media_type, size_bytes, created_at
            FROM run_attachments WHERE run_id = ? ORDER BY created_at, attachment_id
            """,
            (run_id,),
        ).fetchall()

    run = dict(run_row)
    run["state"] = json.loads(run.pop("state_json"))
    run["events"] = [
        {**dict(event), "details": json.loads(event["details_json"])}
        for event in events
    ]
    run["approval"] = dict(approval) if approval else None
    run["action"] = dict(action) if action else None
    run["attachments"] = [dict(attachment) for attachment in attachments]
    run["audit"] = [
        {**dict(entry), "details": json.loads(entry["details_json"])}
        for entry in audit
    ]
    return run
