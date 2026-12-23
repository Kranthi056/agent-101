"""Registry and checksum loader for manual versioned MySQL 8 SQL migrations."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from database.exceptions import MigrationError

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_MIGRATION_FILE_RE = re.compile(r"^(\d{3,})_([a-z0-9_]+)\.sql$")
_DESTRUCTIVE_SQL_RE = re.compile(
    r"\b(DROP\s+TABLE|DROP\s+DATABASE|DROP\s+COLUMN|TRUNCATE\s+TABLE|DELETE\s+FROM)\b",
    re.IGNORECASE,
)
_DDL_SQL_RE = re.compile(
    r"\b(CREATE\s+TABLE|ALTER\s+TABLE|DROP\s+TABLE|CREATE\s+INDEX|DROP\s+INDEX|RENAME\s+TABLE)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MigrationSpec:
    """Immutable metadata and integrity checksum for a single manual SQL migration."""

    version: str
    filename: str
    path: Path
    checksum_sha256: str
    sql_text: str
    contains_ddl: bool
    is_destructive: bool
    requires_table_rebuild: bool
    statements: tuple[str, ...]


def compute_sha256(content: str) -> str:
    """Return canonical SHA-256 hex digest using normalized LF line endings."""
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def split_sql_statements(sql_text: str) -> tuple[str, ...]:
    """Split a SQL script into individual statements while ignoring comments and string literals."""
    statements: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    in_backtick = False
    in_line_comment = False
    in_block_comment = False
    i = 0
    n = len(sql_text)

    while i < n:
        ch = sql_text[i]
        nxt = sql_text[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
                buf.append(ch)
            i += 1
            continue

        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue

        if not (in_single or in_double or in_backtick):
            if ch == "-" and nxt == "-":
                in_line_comment = True
                i += 2
                continue
            if ch == "#":
                in_line_comment = True
                i += 1
                continue
            if ch == "/" and nxt == "*":
                in_block_comment = True
                i += 2
                continue

        if ch == "'" and not (in_double or in_backtick):
            if in_single and nxt == "'":
                buf.append("''")
                i += 2
                continue
            in_single = not in_single
        elif ch == '"' and not (in_single or in_backtick):
            if in_double and nxt == '"':
                buf.append('""')
                i += 2
                continue
            in_double = not in_double
        elif ch == "`" and not (in_single or in_double):
            in_backtick = not in_backtick
        elif ch == ";" and not (in_single or in_double or in_backtick):
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
            i += 1
            continue

        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return tuple(statements)


def strip_sql_comments(sql_text: str) -> str:
    """Join parsed executable statements (comments removed) for safety classification."""
    return "\n".join(split_sql_statements(sql_text))


def discover_migrations(migrations_dir: Path | None = None) -> list[MigrationSpec]:
    """Discover, validate, and sort versioned `.sql` migration files."""
    target_dir = migrations_dir or DEFAULT_MIGRATIONS_DIR
    if not target_dir.exists() or not target_dir.is_dir():
        raise MigrationError(f"Migrations directory does not exist: {target_dir}")

    specs: list[MigrationSpec] = []
    seen_versions: set[str] = set()

    for path in sorted(target_dir.iterdir()):
        if not path.is_file() or path.suffix.lower() != ".sql":
            continue
        match = _MIGRATION_FILE_RE.match(path.name)
        if not match:
            raise MigrationError(
                f"Invalid migration filename '{path.name}'. Expected '<NNN>_<description>.sql'."
            )
        version = match.group(1)
        if version in seen_versions:
            raise MigrationError(f"Duplicate migration version detected: '{version}'.")
        seen_versions.add(version)

        raw_text = path.read_text(encoding="utf-8")
        statements = split_sql_statements(raw_text)
        if not statements:
            raise MigrationError(f"Migration file '{path.name}' contains no executable SQL.")

        executable = "\n".join(statements)
        contains_ddl = bool(_DDL_SQL_RE.search(executable))
        is_destructive = bool(_DESTRUCTIVE_SQL_RE.search(executable))
        requires_rebuild = bool(
            re.search(r"\bALTER\s+TABLE\b", executable, re.IGNORECASE)
        )
        specs.append(
            MigrationSpec(
                version=version,
                filename=path.name,
                path=path,
                checksum_sha256=compute_sha256(raw_text),
                sql_text=raw_text,
                contains_ddl=contains_ddl,
                is_destructive=is_destructive,
                requires_table_rebuild=requires_rebuild,
                statements=statements,
            )
        )

    return sorted(specs, key=lambda s: s.version)
