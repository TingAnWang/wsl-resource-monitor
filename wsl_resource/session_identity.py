"""User declarations for grouping jobs. These fields never establish ownership."""

import argparse
import re


SCHEMA = "delta-resource/session-v1"
SOURCE = "user_declared"
_LOCAL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_FIELDS = {
    "session_id": "stable local ID for grouping attempts",
    "agent": "agent name or role",
    "provider_session_id": "provider conversation ID",
    "model": "declared model",
    "effort": "declared reasoning effort",
    "assignment_id": "assignment reference",
    "parent_session_id": "related local session ID",
    "orca_session_id": "declared Orca session ID",
    "terminal_handle": "declared Orca terminal handle",
}


class IdentityError(ValueError):
    """Invalid registration. Error messages never echo identity values."""


class _StoreOnce(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest, None) is not None:
            raise argparse.ArgumentError(self, "supply this declaration only once")
        setattr(namespace, self.dest, values)


def add_arguments(parser):
    group = parser.add_argument_group(
        "Declared session", "Use --session-id with any of these optional metadata fields.")
    for field, description in _FIELDS.items():
        group.add_argument("--" + field.replace("_", "-"), action=_StoreOnce, help=description)


def validate(declaration):
    """Validate one session-v1 object independently of a CLI or an evidence store."""
    if (not isinstance(declaration, dict) or declaration.get("schema") != SCHEMA
            or declaration.get("identity_source") != SOURCE):
        raise IdentityError("invalid session schema or identity source")
    if declaration.keys() - _FIELDS.keys() - {"schema", "identity_source"}:
        raise IdentityError("unexpected session declaration field")
    if "session_id" not in declaration:
        raise IdentityError("session metadata requires --session-id")
    for field in _FIELDS:
        if field not in declaration:
            continue
        value = declaration[field]
        flag = "--" + field.replace("_", "-")
        if (not isinstance(value, str) or not 1 <= len(value) <= 128
                or not value.isprintable() or value.strip() != value):
            raise IdentityError(f"{flag} requires 1–128 printable characters without outer whitespace")
        if field in ("session_id", "parent_session_id") and not _LOCAL_ID.fullmatch(value):
            raise IdentityError(f"{flag} must start with an ASCII letter or digit and use letters, digits, . _ -")
        if field.endswith("_id") or field == "terminal_handle":
            if value in (".", "..") or "/" in value or "\\" in value:
                raise IdentityError(f"{flag} cannot be a path")
    if declaration.get("parent_session_id") == declaration["session_id"]:
        raise IdentityError("--parent-session-id must differ from --session-id")
    return declaration.copy()


def from_args(args):
    """Older job constructors may provide none of the registration attributes."""
    fields = {field: value for field in _FIELDS if (value := getattr(args, field, None)) is not None}
    if not fields:
        return None
    return validate({"schema": SCHEMA, "identity_source": SOURCE, **fields})
