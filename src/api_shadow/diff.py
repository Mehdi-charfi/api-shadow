"""The diff engine and noise mask. Pure functions only: no I/O, no clock, no network.

Paths
-----
* ``status``                  the status code
* ``header:<name>``           a response header (lowercase name)
* ``cookie:<name>``           a ``set-cookie`` cookie (names + attributes, never values)
* ``$``, ``$.items[0].price`` the response body, JSONPath-like

Array indices are generalized to ``[*]`` when a path is stored in a noise mask, so a noisy
``$.items[3].id`` masks ``$.items[*].id``. A mask path also masks everything beneath it.
In mask and ``--unordered-arrays`` patterns, ``[*]`` and ``.*`` match any index or key.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from typing import Any
from urllib.parse import urlsplit

from .store import header_values, media_type

ERROR = "error"
WARN = "warn"
# A mask entry's ``"types"`` value that lets a noisy path change type freely.
ANY_TYPE = "any"


class _Missing:
    _instance: _Missing | None = None

    def __new__(cls) -> _Missing:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "<missing>"

    def __bool__(self) -> bool:
        return False


MISSING: Any = _Missing()

# Headers whose differences matter by default (spec §4.2). set-cookie is handled separately.
MEANINGFUL_HEADERS = ("content-type", "location", "cache-control", "www-authenticate", "allow")

# Never compared, even with strict headers: transport details the body diff already covers.
TRANSPORT_HEADERS = frozenset({"content-length", "content-encoding", "transfer-encoding"})
# Always the time of the response: never meaningful, and calibration can miss it when two
# baseline runs finish within the same second.
ALWAYS_VOLATILE_HEADERS = frozenset({"date"})

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


# =========================================================================== findings


@dataclass(frozen=True)
class Finding:
    kind: str
    path: str
    severity: str
    expected: Any = MISSING
    actual: Any = MISSING
    hint: str | None = None

    @property
    def is_error(self) -> bool:
        return self.severity == ERROR

    def to_dict(self, *, compact: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {"path": self.path, "kind": self.kind, "severity": self.severity}
        for label, value in (("expected", self.expected), ("actual", self.actual)):
            out[f"{label}_type"] = json_type(value)
            if value is MISSING:
                continue
            if compact and len(_dumps(value)) > 200:
                out[label] = short_repr(value, 200)
            else:
                out[label] = value
        if self.hint:
            out["hint"] = self.hint
        return out


def has_errors(findings: Iterable[Finding]) -> bool:
    return any(f.is_error for f in findings)


def _dumps(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(value)


def json_type(value: Any) -> str:
    if value is MISSING:
        return "missing"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, float):
        return "float"
    if isinstance(value, str):
        return "str"
    if isinstance(value, (list, tuple)):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def shape_type(value: Any) -> str:
    """The JSON type a noise mask checks: like :func:`json_type`, but int and float are one
    ``number`` type (the diff already treats ``1`` and ``1.0`` as the same value)."""
    t = json_type(value)
    return "number" if t in ("int", "float") else t


_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_UUID_COMPACT_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_DECIMAL_RE = re.compile(r"^[+-]?\d+(?:\.(\d+))?$")
_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.(\d+))?)?"
    r"(Z|z|[+-]\d{2}:\d{2}|[+-]\d{4}|[+-]\d{2})?$"
)


def string_format(value: Any) -> str | None:
    """The format class of a string a noise mask can keep checking, or ``None``.

    Recognised classes: ISO datetimes by offset style only (e.g. ``datetime-offset``,
    ``datetime-z``, ``datetime-naive``), so fractional-second precision changes
    such as a trimmed trailing zero do not raise false alarms, UUIDs and
    their case (``uuid-lower``, ``uuid-upper``, ``uuid-compact-lower``), and numbers
    written as strings by their decimal places (``decimal-2``). Anything else has no
    format class, so calibration never learns one for it.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    match = _DATETIME_RE.match(text)
    if match and _parse_iso(text) is not None:
        _fraction, offset = match.groups()
        if offset is None:
            style = "naive"
        elif offset in ("Z", "z"):
            style = "z"
        elif ":" in offset:
            style = "offset"
        elif len(offset) == 5:
            style = "offset-compact"
        else:
            style = "offset-hour"
        return f"datetime-{style}"
    if _UUID_RE.match(text) or _UUID_COMPACT_RE.match(text):
        letters = [c for c in text if c.isalpha()]
        case = ""
        if letters and all(c.islower() for c in letters):
            case = "-lower"
        elif letters and all(c.isupper() for c in letters):
            case = "-upper"
        elif letters:
            case = "-mixed"
        compact = "-compact" if "-" not in text else ""
        return f"uuid{compact}{case}"
    match = _DECIMAL_RE.match(text)
    if match:
        fraction = match.group(1)
        return f"decimal-{len(fraction) if fraction else 0}"
    return None


def short_repr(value: Any, limit: int = 60) -> str:
    if value is MISSING:
        return "<missing>"
    text = _dumps(value)
    if len(text) > limit:
        text = text[: max(limit - 3, 1)] + "..."
    return text


# =========================================================================== paths

class _Wildcard:
    """Path segment matching any key or index. Distinct from a literal ``"*"`` key."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "*"


WILDCARD: Any = _Wildcard()
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_\-]*$")


def render_path(segments: Sequence[str | int]) -> str:
    out = ["$"]
    for seg in segments:
        if isinstance(seg, int):
            out.append(f"[{seg}]")
        elif seg is WILDCARD:
            out.append("[*]")
        elif _IDENT.match(seg):
            out.append(f".{seg}")
        else:
            out.append("[" + json.dumps(seg, ensure_ascii=False) + "]")
    return "".join(out)


class PathError(ValueError):
    pass


def parse_path(path: str) -> list[str | int]:
    """Parse ``$.a.b[0]["odd key"][*].*`` into segments. ``*`` is the wildcard token."""
    path = path.strip()
    if not path.startswith("$"):
        raise PathError(f"body paths must start with '$': {path!r}")
    segs: list[str | int] = []
    i, n = 1, len(path)
    while i < n:
        ch = path[i]
        if ch == ".":
            j = i + 1
            while j < n and path[j] not in ".[":
                j += 1
            name = path[i + 1 : j]
            if not name:
                raise PathError(f"empty key at position {i} in {path!r}")
            segs.append(WILDCARD if name == "*" else name)
            i = j
        elif ch == "[":
            if path.startswith("[*]", i):
                segs.append(WILDCARD)
                i += 3
            elif i + 1 < n and path[i + 1] in "\"'":
                quote = path[i + 1]
                j = i + 2
                buf = []
                while j < n and path[j] != quote:
                    if path[j] == "\\" and j + 1 < n:
                        buf.append(path[j : j + 2])
                        j += 2
                        continue
                    buf.append(path[j])
                    j += 1
                if j >= n or not path.startswith(quote + "]", j):
                    raise PathError(f"unterminated quoted key in {path!r}")
                raw = "".join(buf)
                if quote == '"':
                    try:
                        key = json.loads('"' + raw + '"')
                    except ValueError as exc:
                        raise PathError(f"bad quoted key in {path!r}") from exc
                else:
                    key = raw.replace("\\'", "'")
                segs.append(key)
                i = j + 2
            else:
                j = path.find("]", i)
                if j < 0:
                    raise PathError(f"unterminated '[' in {path!r}")
                inner = path[i + 1 : j].strip()
                if not inner.isdigit():
                    raise PathError(f"bad index {inner!r} in {path!r}")
                segs.append(int(inner))
                i = j + 1
        else:
            raise PathError(f"unexpected {ch!r} at position {i} in {path!r}")
    return segs


def generalize(path: str) -> str:
    """Replace concrete array indices with ``[*]`` (only for body paths)."""
    if not path.startswith("$"):
        return path
    return render_path([WILDCARD if isinstance(s, int) else s for s in parse_path(path)])


def normalize_mask_path(path: str) -> str:
    """Validate and canonicalize a user-supplied mask path."""
    path = path.strip()
    if path == "status":
        raise PathError("the status code cannot be masked: a status change is never noise")
    for prefix in ("header:", "cookie:"):
        if path.lower().startswith(prefix):
            name = path[len(prefix) :].strip().lower()
            if not name:
                raise PathError(f"missing name after {prefix!r}")
            return prefix + name
    if not path.startswith("$"):
        raise PathError(
            f"unknown path {path!r}: use a body path like '$.items[*].id', "
            "'header:<name>' or 'cookie:<name>'"
        )
    return generalize(path)


def values_at(data: Any, segs: Sequence[str | int]) -> list[Any]:
    """Every value at ``segs`` in a decoded JSON document (``[*]`` fans out); ``MISSING``
    where a key or index is absent."""
    if not segs:
        return [data]
    seg, rest = segs[0], segs[1:]
    if seg is WILDCARD:
        children = list(data.values()) if isinstance(data, dict) else data if isinstance(data, list) else []
        return [v for child in children for v in values_at(child, rest)]
    if isinstance(seg, int):
        if isinstance(data, list) and 0 <= seg < len(data):
            return values_at(data[seg], rest)
        return [MISSING]
    if isinstance(data, dict) and seg in data:
        return values_at(data[seg], rest)
    return [MISSING]


def _segments_match(pattern: Sequence[str | int], segs: Sequence[str | int], prefix: bool) -> bool:
    if len(pattern) > len(segs) or (not prefix and len(pattern) != len(segs)):
        return False
    for p, s in zip(pattern, segs):
        if p is WILDCARD:
            continue
        if p != s:
            return False
    return True


# =========================================================================== mask


@dataclass
class Mask:
    """Compiled noise mask. Entries: ``{"path": ..., "scope": "*" | "GET /route"}``.

    Learned noise (``"source": "calibrate"``) hides a path's *value*, not its *shape*:
    replay still reports a ``type_changed`` when the value becomes a type other than the
    recorded one or one listed in the entry's ``"types"`` (which calibration learns), so a
    noisy UUID that turns into ``null`` or disappears fails the replay. When calibration
    also learned a string ``"format"`` (see :func:`string_format`), a value that keeps
    its type but changes format, e.g. ``+00:00`` becoming ``Z``, is a ``format_changed``.
    Entries you add yourself (``ignore``, ``--redact-field``) accept any change unless
    they list ``"types"``; ``"types": "any"`` lets a calibrated path change type and
    format too. Entries without a ``"format"`` are checked by type only, as before.
    """

    body: list[tuple[str, list[str | int]]] = field(default_factory=list)
    other: list[tuple[str, str]] = field(default_factory=list)
    # Parallel to ``body`` / ``other``: the extra types allowed at that path, or ANY_TYPE.
    # Headers and cookies have two "types": ``str`` (present) and ``missing``.
    body_types: list[frozenset[str] | str] = field(default_factory=list)
    other_types: list[frozenset[str] | str] = field(default_factory=list)
    # Parallel to ``body``: the learned string format class at that path, if any.
    body_formats: list[str | None] = field(default_factory=list)

    @classmethod
    def from_data(cls, data: Mapping[str, Any] | None) -> Mask:
        mask = cls()
        if not data:
            return mask
        for entry in data.get("paths", []):
            if isinstance(entry, str):
                entry = {"path": entry}
            types = entry.get("types")
            if types is None and entry.get("source") == "calibrate":
                types = ()  # learned before types were recorded: only the recorded type
            mask.add(entry["path"], entry.get("scope") or "*", types, entry.get("format"))
        return mask

    @classmethod
    def of(
        cls,
        paths: Iterable[str],
        scope: str = "*",
        types: Iterable[str] | str | None = None,
        format: str | None = None,
    ) -> Mask:
        mask = cls()
        for p in paths:
            mask.add(p, scope, types, format)
        return mask

    def add(
        self,
        path: str,
        scope: str = "*",
        types: Iterable[str] | str | None = None,
        format: str | None = None,
    ) -> None:
        """Mask ``path``. ``types`` None or ``"any"`` ignores every change; a list of types
        (empty included) still checks the value's type against the recorded one, and
        ``format`` (a :func:`string_format` class) still checks a string's format."""
        if types is None or types == ANY_TYPE:
            rule: frozenset[str] | str = ANY_TYPE
        elif isinstance(types, str):
            raise PathError(f"{path}: 'types' must be a list of JSON types or {ANY_TYPE!r}")
        else:
            rule = frozenset(types)
        if format is not None and (not isinstance(format, str) or not format):
            raise PathError(f"{path}: 'format' must be a format class string")
        if path.startswith("$"):
            self.body.append((scope, parse_path(path)))
            self.body_types.append(rule)
            self.body_formats.append(format)
        elif format is not None:
            raise PathError(f"{path}: 'format' is only checked for body paths")
        else:
            path = path.lower()
            self.other.append((scope, path))
            # ``header:*`` hides every header: there is no single shape to keep.
            self.other_types.append(ANY_TYPE if path.endswith(":*") else rule)

    def allowed_types(self, segs: Sequence[str | int], route: str | None) -> frozenset[str] | str | None:
        """Types allowed by the entries masking exactly ``segs`` (besides the recorded one).

        ``None`` when no entry names this path exactly (it is only inside a masked subtree,
        whose root was already checked), ``ANY_TYPE`` when an entry opts out.
        """
        found: set[str] | None = None
        for (scope, pat), types in zip(self.body, self.body_types):
            if (scope == "*" or scope == route) and _segments_match(pat, segs, prefix=False):
                if types == ANY_TYPE:
                    return ANY_TYPE
                found = (found or set()) | set(types)
        return None if found is None else frozenset(found)

    def allowed_other_types(self, path: str, route: str | None) -> frozenset[str] | str | None:
        """Like :meth:`allowed_types`, for a ``header:`` or ``cookie:`` path."""
        path = path.lower()
        kind = path.split(":", 1)[0]
        found: set[str] | None = None
        for (scope, p), types in zip(self.other, self.other_types):
            if (scope == "*" or scope == route) and (p == path or p == f"{kind}:*"):
                if types == ANY_TYPE:
                    return ANY_TYPE
                found = (found or set()) | set(types)
        return None if found is None else frozenset(found)

    def allowed_formats(self, segs: Sequence[str | int], route: str | None) -> frozenset[str] | None:
        """String format classes learned for exactly ``segs``, or ``None`` when no entry
        naming this path learned one (old masks included: type checks only)."""
        found: set[str] = set()
        for (scope, pat), fmt in zip(self.body, self.body_formats):
            if fmt and (scope == "*" or scope == route) and _segments_match(pat, segs, prefix=False):
                found.add(fmt)
        return frozenset(found) if found else None

    def typed_body_rules(
        self, route: str | None
    ) -> list[tuple[list[str | int], frozenset[str], str | None]]:
        """Body entries on ``route`` that still check types (not ``any``), with formats."""
        return [
            (pat, types, fmt)
            for (scope, pat), types, fmt in zip(self.body, self.body_types, self.body_formats)
            if (scope == "*" or scope == route) and types != ANY_TYPE
        ]

    def __len__(self) -> int:
        return len(self.body) + len(self.other)

    def masks_body(self, segs: Sequence[str | int], route: str | None) -> bool:
        return any(
            (scope == "*" or scope == route) and _segments_match(pat, segs, prefix=True)
            for scope, pat in self.body
        )

    def masks_other(self, path: str, route: str | None) -> bool:
        path = path.lower()
        kind = path.split(":", 1)[0]
        return any(
            (scope == "*" or scope == route) and (p == path or p == f"{kind}:*")
            for scope, p in self.other
        )

    def masks(self, path: str, route: str | None = None) -> bool:
        if path.startswith("$"):
            return self.masks_body(parse_path(path), route)
        return self.masks_other(path, route)


EMPTY_MASK = Mask()


# =========================================================================== options


@dataclass(frozen=True)
class DiffOptions:
    mask: Mask = field(default_factory=Mask)
    route: str | None = None
    unordered: tuple[tuple[str | int, ...], ...] = ()
    strict_headers: bool = False
    float_tolerance: float = 0.0

    def __post_init__(self) -> None:
        if not math.isfinite(self.float_tolerance) or self.float_tolerance < 0:
            raise ValueError("float_tolerance must be a finite non-negative number")

    @classmethod
    def build(
        cls,
        mask: Mask | None = None,
        route: str | None = None,
        unordered: Iterable[str] = (),
        strict_headers: bool = False,
        float_tolerance: float = 0.0,
    ) -> DiffOptions:
        return cls(
            mask=mask or Mask(),
            route=route,
            unordered=tuple(tuple(parse_path(p)) for p in unordered),
            strict_headers=strict_headers,
            float_tolerance=float_tolerance,
        )

    def is_unordered(self, segs: Sequence[str | int]) -> bool:
        return any(_segments_match(p, segs, prefix=False) for p in self.unordered)


# =========================================================================== exchange


def diff_responses(
    expected: Mapping[str, Any], actual: Mapping[str, Any], options: DiffOptions | None = None
) -> list[Finding]:
    """Compare two stored-format responses: status, then headers, then body."""
    opts = options or DiffOptions()
    findings: list[Finding] = []
    findings += diff_status(expected.get("status"), actual.get("status"))
    findings += diff_headers(
        expected.get("headers") or {}, actual.get("headers") or {}, opts
    )
    findings += diff_body(expected.get("body"), actual.get("body"), opts)
    return findings


def diff_status(expected: Any, actual: Any) -> list[Finding]:
    if expected == actual:
        return []
    return [Finding("status_changed", "status", ERROR, expected, actual, _status_hint(expected, actual))]


def _status_hint(expected: Any, actual: Any) -> str | None:
    if actual == 422 and isinstance(expected, int) and expected < 400:
        return "request now fails validation (e.g. a field that became required in Pydantic v2)"
    if actual == 500:
        return "candidate crashed; check its logs (serialization/validation errors are common)"
    if actual == 404 and expected != 404:
        return "not found on the candidate (route renamed, or missing data because an earlier request failed?)"
    if actual == 405:
        return "method not allowed: route registered with different methods"
    return None


# =========================================================================== headers


def _first(headers: Mapping[str, Any], name: str) -> str | MISSING:  # type: ignore[valid-type]
    values = header_values(headers, name)
    if not values:
        return MISSING
    return ", ".join(values)


def _ct_params(value: str) -> dict[str, str]:
    params = {}
    for part in value.split(";")[1:]:
        k, _, v = part.partition("=")
        if k.strip():
            params[k.strip().lower()] = v.strip().strip('"').lower()
    return params


def _norm_list(value: str) -> list[str]:
    return sorted(p.strip().lower() for p in value.split(",") if p.strip())


def _norm_location(value: str) -> str:
    parts = urlsplit(value.strip())
    if parts.scheme and parts.hostname and parts.hostname.lower() in LOOPBACK_HOSTS:
        # The recording and the candidate run on different local ports: compare the target only.
        rebuilt = parts.path or "/"
        if parts.query:
            rebuilt += "?" + parts.query
        if parts.fragment:
            rebuilt += "#" + parts.fragment
        return rebuilt
    return value.strip()


def diff_headers(
    expected: Mapping[str, Any], actual: Mapping[str, Any], options: DiffOptions | None = None
) -> list[Finding]:
    opts = options or DiffOptions()
    findings: list[Finding] = []

    def masked(path: str) -> bool:
        if not opts.mask.masks_other(path, opts.route):
            return False
        name = path.split(":", 1)[1]
        _check_masked_presence(path, _first(expected, name), _first(actual, name), "header", opts, findings)
        return True

    # content-type: media type is an error, parameter differences a warning.
    path = "header:content-type"
    e, a = _first(expected, "content-type"), _first(actual, "content-type")
    if not masked(path) and (e is not MISSING or a is not MISSING):
        if e is MISSING or a is MISSING:
            kind = "header_missing" if a is MISSING else "header_extra"
            findings.append(Finding(kind, path, ERROR, e, a))
        elif media_type(e) != media_type(a):
            findings.append(Finding("header_changed", path, ERROR, e, a))
        elif _ct_params(e) != _ct_params(a):
            findings.append(
                Finding("header_params_changed", path, WARN, e, a, "same media type, different parameters")
            )

    normalizers = {
        "location": _norm_location,
        "cache-control": _norm_list,
        "allow": _norm_list,
        "www-authenticate": lambda v: v.strip(),
    }
    for name in ("location", "cache-control", "www-authenticate", "allow"):
        path = f"header:{name}"
        e, a = _first(expected, name), _first(actual, name)
        if e is MISSING and a is MISSING:
            continue
        if masked(path):
            continue
        if e is MISSING or a is MISSING:
            kind = "header_missing" if a is MISSING else "header_extra"
            findings.append(Finding(kind, path, ERROR, e, a))
        elif normalizers[name](e) != normalizers[name](a):
            findings.append(Finding("header_changed", path, ERROR, e, a))

    findings += diff_cookies(header_values(expected, "set-cookie"), header_values(actual, "set-cookie"), opts)

    if opts.strict_headers:
        skip = set(MEANINGFUL_HEADERS) | {"set-cookie"} | TRANSPORT_HEADERS | ALWAYS_VOLATILE_HEADERS
        names = [n for n in expected if n not in skip]
        names += [n for n in actual if n not in skip and n not in expected]
        for name in names:
            path = f"header:{name}"
            if masked(path):
                continue
            e, a = _first(expected, name), _first(actual, name)
            if e == a:
                continue
            if a is MISSING:
                findings.append(Finding("header_missing", path, ERROR, e, a))
            elif e is MISSING:
                findings.append(Finding("header_extra", path, WARN, e, a))
            else:
                findings.append(Finding("header_changed", path, ERROR, e, a))
    return findings


def _check_masked_presence(
    path: str, e: Any, a: Any, what: str, opts: DiffOptions, out: list[Finding]
) -> None:
    """A noisy header or cookie hides its value, not whether it is sent at all."""
    allowed = opts.mask.allowed_other_types(path, opts.route)
    if allowed is None or allowed == ANY_TYPE:
        return
    te, ta = ("missing" if v is MISSING else "str" for v in (e, a))
    if te == ta or ta in allowed:
        return
    note = f"noisy {what} (its value is ignored)"
    if ta == "missing":
        out.append(Finding(f"{what}_missing", path, ERROR, e, MISSING, f"{note}, but it is no longer sent"))
    else:
        out.append(Finding(f"{what}_extra", path, WARN, MISSING, a, f"{note} that the recording did not have"))


# =========================================================================== cookies

_COOKIE_VALUE_ATTRS = {"path", "domain", "samesite"}
_COOKIE_NAME_ONLY_ATTRS = {"expires", "max-age"}


def parse_set_cookie(value: str) -> tuple[str, dict[str, str | bool]]:
    """Return ``(cookie_name, attributes)``; the cookie *value* is deliberately dropped."""
    parts = [p.strip() for p in value.split(";")]
    name = parts[0].split("=", 1)[0].strip() if parts else ""
    attrs: dict[str, str | bool] = {}
    for part in parts[1:]:
        if not part:
            continue
        k, sep, v = part.partition("=")
        k = k.strip().lower()
        if k in _COOKIE_VALUE_ATTRS:
            attrs[k] = v.strip().lower() if k != "path" else v.strip()
        elif k in _COOKIE_NAME_ONLY_ATTRS or sep:
            attrs[k] = True  # present; its value (a date, a duration) is not compared
        else:
            attrs[k] = True  # flags: secure, httponly, partitioned, ...
    return name, attrs


def diff_cookies(
    expected: Sequence[str], actual: Sequence[str], options: DiffOptions | None = None
) -> list[Finding]:
    opts = options or DiffOptions()
    exp = dict(parse_set_cookie(v) for v in expected)
    act = dict(parse_set_cookie(v) for v in actual)
    findings = []
    for name in list(exp) + [n for n in act if n not in exp]:
        path = f"cookie:{name.lower()}"
        if opts.mask.masks_other(path, opts.route):
            _check_masked_presence(
                path, _cookie_desc(exp[name]) if name in exp else MISSING,
                _cookie_desc(act[name]) if name in act else MISSING, "cookie", opts, findings,
            )
            continue
        if name not in act:
            findings.append(Finding("cookie_missing", path, ERROR, _cookie_desc(exp[name]), MISSING))
        elif name not in exp:
            findings.append(Finding("cookie_extra", path, ERROR, MISSING, _cookie_desc(act[name])))
        elif exp[name] != act[name]:
            findings.append(
                Finding(
                    "cookie_changed", path, ERROR, _cookie_desc(exp[name]), _cookie_desc(act[name]),
                    "cookie attributes changed (values are never compared)",
                )
            )
    return findings


def _cookie_desc(attrs: Mapping[str, str | bool]) -> str:
    parts = [k if v is True else f"{k}={v}" for k, v in sorted(attrs.items())]
    return "; ".join(parts) or "(no attributes)"


# =========================================================================== body


def diff_body(
    expected: Mapping[str, Any] | None, actual: Mapping[str, Any] | None, options: DiffOptions | None = None
) -> list[Finding]:
    opts = options or DiffOptions()
    expected = expected or {"encoding": "empty", "data": None}
    actual = actual or {"encoding": "empty", "data": None}
    e_enc, a_enc = expected.get("encoding", "empty"), actual.get("encoding", "empty")

    if e_enc == "json" and a_enc == "json":
        return diff_json(expected.get("data"), actual.get("data"), opts)

    if opts.mask.masks_body([], opts.route):
        return []

    if e_enc != a_enc:
        if e_enc == "json" and a_enc == "text" and _parses_as_json(actual.get("data")):
            return [
                Finding(
                    "body_encoding_changed", "$", ERROR, _body_preview(expected), _body_preview(actual),
                    "candidate JSON contains numbers a float cannot hold exactly (or NaN/Infinity); "
                    "compared as text so no precision is silently lost",
                )
            ]
        return [
            Finding(
                "body_encoding_changed", "$", ERROR,
                _body_preview(expected), _body_preview(actual),
                f"body was {e_enc}, now {a_enc}",
            )
        ]
    if e_enc == "empty":
        return []
    if e_enc == "text":
        e_text, a_text = str(expected.get("data") or ""), str(actual.get("data") or "")
        if e_text == a_text:
            return []
        pos = next((i for i, (x, y) in enumerate(zip(e_text, a_text)) if x != y), min(len(e_text), len(a_text)))
        return [
            Finding(
                "body_changed", "$", ERROR, _snippet(e_text, pos), _snippet(a_text, pos),
                f"text differs from character {pos} ({len(e_text)} -> {len(a_text)} chars)",
            )
        ]
    # base64: compare content hashes
    e_hash, a_hash = _b64_digest(expected.get("data")), _b64_digest(actual.get("data"))
    if e_hash == a_hash:
        return []
    return [Finding("body_changed", "$", ERROR, e_hash, a_hash, "binary body differs (sha256 shown)")]


def _parses_as_json(data: Any) -> bool:
    try:
        json.loads(str(data))
    except ValueError:
        return False
    return True


def _b64_digest(data: Any) -> str:
    import base64

    try:
        raw = base64.b64decode(data or "")
    except (ValueError, TypeError):
        raw = str(data).encode()
    return f"sha256:{sha256(raw).hexdigest()[:16]} ({len(raw)} bytes)"


def _snippet(text: str, pos: int, radius: int = 30) -> str:
    start = max(pos - radius, 0)
    end = pos + radius
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(text) else ""
    return prefix + text[start:end] + suffix


def _body_preview(body: Mapping[str, Any]) -> Any:
    enc = body.get("encoding", "empty")
    data = body.get("data")
    if enc == "empty":
        return MISSING
    if enc == "base64":
        return _b64_digest(data)
    if enc == "text":
        return _snippet(str(data), 0, 60)
    return data


# =========================================================================== json


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def diff_json(expected: Any, actual: Any, options: DiffOptions | None = None) -> list[Finding]:
    """Deep, path-based diff of two decoded JSON documents."""
    opts = options or DiffOptions()
    findings: list[Finding] = []
    _walk(expected, actual, [], opts, findings)
    return findings


def _check_masked_shape(e: Any, a: Any, segs: list[str | int], opts: DiffOptions, out: list[Finding]) -> None:
    """A masked path hides its value, not its shape: flag a type the mask did not allow,
    and a string whose format class is not the one calibration learned."""
    allowed = opts.mask.allowed_types(segs, opts.route)
    if allowed is None or allowed == ANY_TYPE:
        return
    te, ta = shape_type(e), shape_type(a)
    if ta == te or ta in allowed:
        formats = opts.mask.allowed_formats(segs, opts.route)
        if formats and isinstance(a, str) and string_format(a) not in formats:
            learned = " or ".join(sorted(formats))
            out.append(
                Finding(
                    "format_changed", render_path(segs), ERROR, e, a,
                    f"noisy path (its value is ignored), but its format changed: "
                    f"{learned} -> {string_format(a) or 'unrecognised'}",
                )
            )
        return
    path = render_path(segs)
    note = "noisy path (its value is ignored)"
    if e is MISSING:
        out.append(Finding("extra_key", path, WARN, MISSING, a, f"{note} that the recording did not have"))
    elif a is MISSING and e is not None:
        out.append(Finding("missing_key", path, ERROR, e, MISSING, f"{note}, but the key is gone"))
    else:
        out.append(Finding("type_changed", path, ERROR, e, a, f"{note}, but its type changed: {te} -> {ta}"))


def _express_query_hints(e: dict, a: dict, segs: list[str | int], opts: DiffOptions) -> dict[str, str]:
    """Hint when a nested object key disappears and bracket keys appear instead: Express 5
    switched the default query parser from 'extended' (qs) to 'simple', so `?filter[name]=x`
    no longer nests. Only fires when a bracket subkey matches a key of the missing object,
    so unrelated bracket-shaped keys on other APIs stay unhinted."""
    hint = (
        "bracket keys are no longer nested: Express 5 uses the 'simple' query parser; "
        "`app.set('query parser', 'extended')` restores v4 behaviour"
    )
    hints: dict[str, str] = {}
    for key in e:
        if key in a or not isinstance(e[key], dict) or opts.mask.masks_body(segs + [key], opts.route):
            continue
        pattern = re.compile(rf"^{re.escape(key)}\[([^\]]+)\](?:\[[^\]]*\])*$")
        for extra in a:
            if extra in e or opts.mask.masks_body(segs + [extra], opts.route):
                continue
            match = pattern.match(extra)
            if match and match.group(1) in e[key]:
                hints[key] = hint
                hints[extra] = hint
    return hints


def _rename_hints(e: dict, a: dict, segs: list[str | int], opts: DiffOptions) -> dict[str, str]:
    """Hint when a missing and an extra key in the same object hold the same value: the
    field was probably renamed. Only unambiguous pairs are hinted (the value must match
    exactly one missing and one extra key), and null is too common to be a signal."""
    missing = [
        k for k in e
        if k not in a and e[k] is not None and not opts.mask.masks_body(segs + [k], opts.route)
    ]
    extra = [
        k for k in a
        if k not in e and a[k] is not None and not opts.mask.masks_body(segs + [k], opts.route)
    ]

    def same_value(x: Any, y: Any) -> bool:
        return shape_type(x) == shape_type(y) and x == y

    hints: dict[str, str] = {}
    for mkey in missing:
        matches = [k for k in extra if same_value(e[mkey], a[k])]
        if len(matches) != 1:
            continue
        ekey = matches[0]
        if sum(1 for k in missing if same_value(e[k], a[ekey])) != 1:
            continue
        hint = (
            f"probably renamed `{mkey}` -> `{ekey}` "
            "(alias / serialization_alias / a JSON naming convention changed?)"
        )
        hints[mkey] = hint
        hints[ekey] = hint
    return hints


def _walk(e: Any, a: Any, segs: list[str | int], opts: DiffOptions, out: list[Finding]) -> None:
    if opts.mask.masks_body(segs, opts.route):
        _check_masked_shape(e, a, segs, opts, out)
        return
    path = render_path(segs)

    if _is_number(e) and _is_number(a):
        if e == a:
            if type(e) is not type(a):
                out.append(
                    Finding("number_format_changed", path, WARN, e, a, "same number, different JSON format")
                )
        elif (
            opts.float_tolerance
            and (expected_number := _as_decimal(e)) is not None
            and (actual_number := _as_decimal(a)) is not None
            and abs(expected_number - actual_number) <= Decimal(str(opts.float_tolerance))
        ):
            out.append(
                Finding("number_format_changed", path, WARN, e, a,
                        f"numbers differ within absolute tolerance {opts.float_tolerance}")
            )
        elif not (isinstance(e, float) and isinstance(a, float) and math.isnan(e) and math.isnan(a)):
            out.append(Finding("value_changed", path, ERROR, e, a))
        return

    te, ta = json_type(e), json_type(a)
    if te != ta:
        out.append(Finding("type_changed", path, ERROR, e, a, _type_hint(e, a)))
        return

    if te == "object":
        hints = {**_rename_hints(e, a, segs, opts), **_express_query_hints(e, a, segs, opts)}
        for key in e:
            child = segs + [key]
            if key not in a:
                if opts.mask.masks_body(child, opts.route):
                    _check_masked_shape(e[key], MISSING, child, opts, out)
                    continue
                cpath = render_path(child)
                if e[key] is None:
                    out.append(
                        Finding(
                            "type_changed", cpath, ERROR, None, MISSING,
                            "key is now omitted instead of null (exclude_none / exclude_unset, or a default that changed)",
                        )
                    )
                else:
                    out.append(Finding("missing_key", cpath, ERROR, e[key], MISSING, hints.get(key)))
            else:
                _walk(e[key], a[key], child, opts, out)
        for key in a:
            if key in e:
                continue
            child = segs + [key]
            if opts.mask.masks_body(child, opts.route):
                _check_masked_shape(MISSING, a[key], child, opts, out)
                continue
            hint = hints.get(key)
            if hint is None and a[key] is None:
                hint = "new key with null value (a field that v1 excluded when unset/None?)"
            out.append(Finding("extra_key", render_path(child), WARN, MISSING, a[key], hint))
        return

    if te == "array":
        if opts.is_unordered(segs):
            _walk_unordered(e, a, segs, opts, out)
            return
        for i in range(min(len(e), len(a))):
            _walk(e[i], a[i], segs + [i], opts, out)
        if len(e) != len(a):
            out.append(
                Finding(
                    "array_length_changed", path, ERROR, len(e), len(a),
                    f"{len(e)} -> {len(a)} items" + (_extra_items_hint(e, a)),
                )
            )
        return

    if e != a:
        out.append(Finding("value_changed", path, ERROR, e, a, _value_hint(e, a)))


def _extra_items_hint(e: list, a: list) -> str:
    if len(a) > len(e):
        return f"; first extra item: {short_repr(a[len(e)], 50)}"
    return f"; first missing item: {short_repr(e[len(a)], 50)}"


def _strip_masked(value: Any, segs: list[str | int], opts: DiffOptions) -> Any:
    """Remove masked sub-paths so unordered items can be compared by canonical form."""
    if isinstance(value, dict):
        return {
            k: _strip_masked(v, segs + [k], opts)
            for k, v in value.items()
            if not opts.mask.masks_body(segs + [k], opts.route)
        }
    if isinstance(value, list):
        return [_strip_masked(v, segs + [i], opts) for i, v in enumerate(value)]
    return value


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _whole_floats_to_int(value: Any) -> Any:
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {k: _whole_floats_to_int(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_whole_floats_to_int(v) for v in value]
    return value


def _check_unordered_shapes(e: list, a: list, item_segs: list[str | int], opts: DiffOptions, out: list[Finding]) -> None:
    """Noisy fields inside unordered items: items cannot be paired, so compare type sets.

    Every type the candidate shows at a noisy path must be one the recorded items had there
    or one calibration learned, and a learned string format must still hold per item.
    """
    n = len(item_segs)
    for pat, learned, fmt in opts.mask.typed_body_rules(opts.route):
        if len(pat) <= n or not _segments_match(pat[:n], item_segs, prefix=False):
            continue
        rel = pat[n:]
        allowed = {shape_type(v) for item in e for v in values_at(item, rel)} | learned
        seen = {shape_type(v) for item in a for v in values_at(item, rel)}
        path = render_path(item_segs + rel)
        for t in sorted(seen - allowed):
            kind, severity = ("missing_key", ERROR) if t == "missing" else ("type_changed", ERROR)
            out.append(
                Finding(kind, path, severity, sorted(allowed), t,
                        f"noisy path in an unordered array (its value is ignored), but an item now has type {t}")
            )
        if fmt:
            bad = {
                string_format(v) or "unrecognised"
                for item in a
                for v in values_at(item, rel)
                if isinstance(v, str) and string_format(v) != fmt
            }
            for actual_format in sorted(bad):
                out.append(
                    Finding("format_changed", path, ERROR, fmt, actual_format,
                            "noisy path in an unordered array (its value is ignored), "
                            f"but an item now has format {actual_format}")
                )


def _walk_unordered(e: list, a: list, segs: list[str | int], opts: DiffOptions, out: list[Finding]) -> None:
    item_segs = segs + [WILDCARD]
    _check_unordered_shapes(e, a, item_segs, opts, out)
    e_stripped = [_strip_masked(v, item_segs, opts) for v in e]
    a_stripped = [_strip_masked(v, item_segs, opts) for v in a]
    # Numbers compare by value (1 == 1.0) like in ordered mode; a pure format change is a warning.
    e_items = [_canonical(_whole_floats_to_int(v)) for v in e_stripped]
    a_items = [_canonical(_whole_floats_to_int(v)) for v in a_stripped]
    e_count, a_count = Counter(e_items), Counter(a_items)
    path = render_path(item_segs)
    if e_count == a_count:
        if Counter(map(_canonical, e_stripped)) != Counter(map(_canonical, a_stripped)):
            out.append(
                Finding("number_format_changed", path, WARN, MISSING, MISSING,
                        "same items, but some numbers changed JSON format (e.g. 1 -> 1.0)")
            )
        return
    if opts.float_tolerance:
        unmatched_e = [json.loads(item) for item, count in (e_count - a_count).items() for _ in range(count)]
        unmatched_a = [json.loads(item) for item, count in (a_count - e_count).items() for _ in range(count)]
        candidates = []
        for expected in unmatched_e:
            edges = []
            for index, actual in enumerate(unmatched_a):
                findings = []
                _walk(expected, actual, item_segs, opts, findings)
                if not has_errors(findings):
                    edges.append((index, findings))
            candidates.append(edges)
        matched = {}

        def match(expected_index, seen):
            for actual_index, findings in candidates[expected_index]:
                if actual_index in seen:
                    continue
                seen.add(actual_index)
                if actual_index not in matched or match(matched[actual_index][0], seen):
                    matched[actual_index] = (expected_index, findings)
                    return True
            return False

        matched_e = {index for index in range(len(unmatched_e)) if match(index, set())}
        for _, findings in matched.values():
            out.extend(findings)
        for index, item in enumerate(unmatched_e):
            if index not in matched_e:
                out.append(Finding("missing_item", path, ERROR, item, MISSING, "unordered array comparison"))
        for index, item in enumerate(unmatched_a):
            if index not in matched:
                out.append(Finding("extra_item", path, ERROR, MISSING, item, "unordered array comparison"))
        return
    for item, n in (e_count - a_count).items():
        for _ in range(n):
            out.append(Finding("missing_item", path, ERROR, json.loads(item), MISSING, "unordered array comparison"))
    for item, n in (a_count - e_count).items():
        for _ in range(n):
            out.append(Finding("extra_item", path, ERROR, MISSING, json.loads(item), "unordered array comparison"))


# =========================================================================== hints


def _as_decimal(v: Any) -> Decimal | None:
    if isinstance(v, bool):
        return None
    try:
        d = Decimal(str(v).strip())
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _type_hint(e: Any, a: Any) -> str | None:
    te, ta = json_type(e), json_type(a)
    if {te, ta} <= {"int", "float", "str"} and "str" in (te, ta):
        de, da = _as_decimal(e), _as_decimal(a)
        if de is not None and da is not None and de == da:
            if ta == "str":
                return "same value, now serialized as a string (Decimal/int -> str? check serializers)"
            return "same value, now serialized as a number"
    if (
        isinstance(e, str)
        and isinstance(a, list)
        and len(a) >= 2
        and all(isinstance(segment, str) and segment for segment in a)
        and "/".join(a) == e
    ):
        return (
            "a wildcard param is now an array of path segments "
            "(Express 5 / path-to-regexp v8): use `req.params.name.join('/')`"
        )
    if te == "null" and ta != "null":
        return "was null, now has a value (default changed?)"
    if ta == "null":
        return "now null (field no longer populated?)"
    if {te, ta} == {"bool", "str"} or {te, ta} == {"bool", "int"}:
        return "boolean representation changed"
    return None


_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")


def _parse_iso(value: str) -> datetime | None:
    if not _ISO_RE.match(value):
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        # Python < 3.11 cannot parse every ISO variant (e.g. 7-digit fractions); be lenient.
        m = re.match(r"^(.*?\.\d{1,6})\d*(.*)$", text)
        if m:
            try:
                return datetime.fromisoformat(m.group(1) + m.group(2))
            except ValueError:
                return None
        return None


def _value_hint(e: Any, a: Any) -> str | None:
    if isinstance(e, str) and isinstance(a, str):
        de, da = _parse_iso(e), _parse_iso(a)
        if de is not None and da is not None:
            if (de.tzinfo is None) != (da.tzinfo is None):
                return "same timestamp, timezone awareness changed"
            if de == da:
                return "same instant, different datetime format (Z vs +00:00, precision?)"
        if e.lower() == a.lower():
            return "only letter case changed"
        if e.strip() == a.strip():
            return "only surrounding whitespace changed"
        de_num, da_num = _as_decimal(e), _as_decimal(a)
        if de_num is not None and da_num is not None and de_num == da_num:
            return "same number, different string format (e.g. Decimal places)"
    return None
