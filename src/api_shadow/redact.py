"""Redaction applied at record time, so secrets and PII never reach the session file.

* Header values are replaced with ``[REDACTED]``. For ``set-cookie`` only the cookie *value*
  is replaced: the name and attributes stay, so cookie diffs keep working.
* JSON body fields are matched by path (``$.password``, ``$.users[*].email``) in requests and
  responses. Redacted response paths are added to the noise mask, so replay never reports
  them as differences.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .diff import WILDCARD, parse_path

REDACTED = "[REDACTED]"

DEFAULT_SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-auth-token",
        "x-csrf-token",
        "x-xsrf-token",
    }
)


@dataclass(frozen=True)
class Redaction:
    headers: frozenset[str] = frozenset()
    fields: tuple[str, ...] = ()
    _parsed: tuple[tuple[Any, ...], ...] = field(default=(), repr=False, compare=False)

    @classmethod
    def build(cls, *, defaults: bool, headers: Iterable[str] = (), fields: Iterable[str] = ()) -> Redaction:
        names = {h.strip().lower() for h in headers if h.strip()}
        if defaults:
            names |= DEFAULT_SENSITIVE_HEADERS
        fields = tuple(dict.fromkeys(f.strip() for f in fields if f.strip()))
        parsed = tuple(tuple(parse_path(f)) for f in fields)  # validates early
        return cls(frozenset(names), fields, parsed)

    @property
    def active(self) -> bool:
        return bool(self.headers or self.fields)

    def apply(self, exchange_part: dict[str, Any]) -> dict[str, Any]:
        """Redact a stored request or response dict in place and return it."""
        headers = exchange_part.get("headers")
        if headers and self.headers:
            exchange_part["headers"] = redact_headers(headers, self.headers)
        body = exchange_part.get("body")
        if body and body.get("encoding") == "json" and self._parsed:
            body["data"] = redact_json(body.get("data"), self._parsed)
        return exchange_part

    def describe(self) -> dict[str, Any]:
        return {"headers": sorted(self.headers), "fields": list(self.fields)}


_DEFAULT_REDACTION = Redaction.build(defaults=True)


def redact_exchange(
    exchange: Mapping[str, Any], redaction: Redaction | None = None
) -> dict[str, Any]:
    """Return a redacted copy of an exchange without mutating the original."""
    out = copy.deepcopy(dict(exchange))
    rule = redaction if redaction is not None else _DEFAULT_REDACTION
    if not rule.active:
        return out
    for part in ("request", "response"):
        section = out.get(part)
        if isinstance(section, Mapping):
            if not isinstance(section, dict):
                section = dict(section)
                out[part] = section
            rule.apply(section)
    return out


def _redact_cookie(value: str) -> str:
    name, sep, rest = value.partition("=")
    if not sep:
        return REDACTED
    _, semi, attrs = rest.partition(";")
    return f"{name}={REDACTED}" + (f";{attrs}" if semi else "")


def _redact_header_value(name: str, value: str) -> str:
    if name == "set-cookie":
        return _redact_cookie(value)
    if name == "cookie":
        return "; ".join(
            f"{part.split('=', 1)[0].strip()}={REDACTED}" if "=" in part else REDACTED
            for part in value.split(";")
            if part.strip()
        )
    return REDACTED


def redact_headers(headers: Mapping[str, Any], names: Iterable[str]) -> dict[str, Any]:
    wanted = {n.lower() for n in names}
    out: dict[str, Any] = {}
    for name, value in headers.items():
        if name.lower() not in wanted:
            out[name] = value
        elif isinstance(value, list):
            out[name] = [_redact_header_value(name.lower(), str(v)) for v in value]
        else:
            out[name] = _redact_header_value(name.lower(), str(value))
    return out


def redact_json(data: Any, patterns: Sequence[Sequence[Any]]) -> Any:
    for pattern in patterns:
        data = _redact_at(data, list(pattern))
    return data


def _redact_at(node: Any, pattern: list[Any]) -> Any:
    if not pattern:
        return REDACTED
    head, rest = pattern[0], pattern[1:]
    if isinstance(node, dict):
        keys = list(node) if head is WILDCARD else ([head] if head in node else [])
        for key in keys:
            node[key] = _redact_at(node[key], rest)
    elif isinstance(node, list):
        if head is WILDCARD:
            indices = range(len(node))
        elif isinstance(head, int) and 0 <= head < len(node):
            indices = [head]
        else:
            indices = []
        for i in indices:
            node[i] = _redact_at(node[i], rest)
    return node


def redacted_headers_in(exchanges: Iterable[Mapping[str, Any]]) -> set[str]:
    """Request headers that were redacted at record time (replay will need --header)."""
    found: set[str] = set()
    for ex in exchanges:
        for name, value in (ex.get("request", {}).get("headers") or {}).items():
            values = value if isinstance(value, list) else [value]
            if any(REDACTED in str(v) for v in values):
                found.add(name)
    return found
