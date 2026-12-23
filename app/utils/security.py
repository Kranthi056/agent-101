"""Security utilities: path confinement, workbook safety checks, formula injection defense, and RBAC."""

from __future__ import annotations

import functools
import os
import re
import zipfile
from pathlib import Path
from typing import Callable

from flask import jsonify
from flask_login import current_user
from werkzeug.utils import secure_filename

# Leading characters that spreadsheet software can interpret as executable formulas
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


class UnsafeFileError(ValueError):
    """Raised when an uploaded file fails safety or confinement checks."""


def sanitize_display_filename(filename: str) -> str:
    """Clean a user-supplied filename for safe display and logging."""
    cleaned = secure_filename(filename or "")
    cleaned = _SAFE_FILENAME_RE.sub("_", cleaned).strip("._")
    if not cleaned:
        return "workbook.xlsx"
    if not cleaned.lower().endswith(".xlsx"):
        cleaned = f"{cleaned}.xlsx"
    return cleaned[:180]


def resolve_confined_path(base_dir: Path, relative_name: str) -> Path:
    """Resolve a path and guarantee it remains strictly inside base_dir."""
    base_resolved = base_dir.resolve()
    candidate = (base_resolved / relative_name).resolve()
    base_prefix = str(base_resolved) + os.sep
    if not str(candidate).startswith(base_prefix):
        raise UnsafeFileError("Invalid file path outside the permitted storage directory.")
    return candidate


def validate_xlsx_archive_safety(
    file_path: Path,
    max_uncompressed_bytes: int = 50 * 1024 * 1024,
    max_entries: int = 500,
) -> None:
    """Verify an uploaded .xlsx file is a safe OOXML zip without macros or zip bombs."""
    if not file_path.exists() or not file_path.is_file():
        raise UnsafeFileError("Uploaded file could not be read on the server.")

    # Verify ZIP local file header signature (PK\x03\x04)
    with file_path.open("rb") as fh:
        header = fh.read(4)
    if header not in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        raise UnsafeFileError("File content is not a valid .xlsx Excel archive.")

    if not zipfile.is_zipfile(file_path):
        raise UnsafeFileError("File is corrupted or not a valid .xlsx ZIP container.")

    with zipfile.ZipFile(file_path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > max_entries:
            raise UnsafeFileError("Workbook archive contains too many internal entries.")

        names = {info.filename.lower().replace("\\", "/") for info in infos}

        # Must contain required OOXML workbook markers
        if "[content_types].xml" not in names or not any(
            n.startswith("xl/workbook.xml") for n in names
        ):
            raise UnsafeFileError("Archive is missing required Excel workbook XML structure.")

        # Block macro-enabled workbooks or embedded macro binaries / OLE objects
        forbidden_markers = ("vbaproject.bin", "vbadata.xml", "xl/macrosheets/", "xl/embeddings/")
        total_uncompressed = 0
        for info in infos:
            norm_name = info.filename.lower().replace("\\", "/")
            if norm_name.startswith("/") or ".." in norm_name.split("/"):
                raise UnsafeFileError("Workbook archive contains unsafe internal paths.")
            if any(marker in norm_name for marker in forbidden_markers):
                raise UnsafeFileError("Macros and embedded executable objects are not permitted.")
            total_uncompressed += info.file_size
            if total_uncompressed > max_uncompressed_bytes:
                raise UnsafeFileError("Workbook exceeds maximum safe decompressed size.")
            # Guard against extreme compression ratio (zip bomb heuristic)
            if info.compress_size > 0 and (info.file_size / info.compress_size) > 250:
                raise UnsafeFileError("Workbook failed compression safety checks.")

        # Check integrity of archive entries
        bad_member = zf.testzip()
        if bad_member is not None:
            raise UnsafeFileError(f"Workbook archive is corrupted at entry: {bad_member}")


def sanitize_excel_cell(value):
    """Defend against Excel formula injection when exporting untrusted string values."""
    if value is None:
        return ""
    if isinstance(value, str):
        stripped = value
        if stripped.startswith(_FORMULA_PREFIXES):
            return "'" + stripped
        return stripped
    return value


def require_roles(*allowed_roles: str) -> Callable:
    """Enforce server-side authentication and RBAC roles on Flask endpoints."""

    def decorator(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            if not current_user.is_authenticated:
                return jsonify({"error": "Authentication required."}), 401
            if not getattr(current_user, "is_active", False):
                return jsonify({"error": "Account is inactive."}), 403
            if allowed_roles and current_user.role not in allowed_roles:
                return jsonify({"error": "Insufficient permissions for this action."}), 403
            return fn(*args, **kwargs)

        return wrapper

    return decorator
