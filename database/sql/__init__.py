"""Shared SQL utility package for safe identifier validation and helpers."""

from __future__ import annotations

import re

from database.exceptions import DatabaseQueryError

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def validate_identifier(name: str, *, allowlist: frozenset[str] | set[str]) -> str:
    """Validate a dynamic SQL identifier against both regex and an explicit allowlist."""
    if not isinstance(name, str) or not _IDENTIFIER_RE.match(name) or name not in allowlist:
        raise DatabaseQueryError(f"Disallowed or invalid SQL identifier: {name!r}.")
    return name


def quote_identifier(name: str, *, allowlist: frozenset[str] | set[str]) -> str:
    """Return a backtick-quoted SQL identifier only after strict allowlist validation."""
    return f"`{validate_identifier(name, allowlist=allowlist)}`"
