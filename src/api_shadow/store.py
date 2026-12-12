"""Storage: JSONL sessions, body encoding, header normalization and noise-mask files.

Everything here is plain dicts that match the on-disk format documented in the README:

    {"id": "ex_000042", "recorded_at": "...", "request": {...}, "response": {...},
     "duration_ms": 12.4}

Header values are strings. When a header is repeated (typically ``set-cookie``) the
value is a list of strings in the order received.
"""

from __future__ import annotations

import base64
import json
import math
import re
import zlib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

DEFAULT_ROOT = ".api-shadow"

# RFC 7230 hop-by-hop headers plus a few that are meaningless once a body is buffered.
HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")

Headers = dict[str, "str | list[str]"]


class StoreError(Exception):
    """A session or mask file is missing, malformed or misnamed."""


# --------------------------------------------------------------------------- time


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


# --------------------------------------------------------------------------- headers


def normalize_headers(
    items: Iterable[tuple[str, str]] | Mapping[str, str], *, drop: Iterable[str] = ()
) -> Headers:
    """Lowercase names, drop hop-by-hop headers, keep repeated headers as lists.

    ``items`` may be a mapping or an iterable of ``(name, value)`` pairs (use pairs to
    preserve repeated headers such as ``set-cookie``).
    """
    pairs = items.items() if isinstance(items, Mapping) else items
    dropped = HOP_BY_HOP | {d.lower() for d in drop}
    connection_tokens: set[str] = set()
    collected: list[tuple[str, str]] = []
    for name, value in pairs:
        key = name.lower().strip()
        if key == "connection":
            connection_tokens |= {t.strip().lower() for t in value.split(",") if t.strip()}
        collected.append((key, value))

    out: Headers = {}
    for key, value in collected:
        if key in dropped or key in connection_tokens:
            continue
        if key in out:
            existing = out[key]
            if isinstance(existing, list):
                existing.append(value)
            else:
                out[key] = [existing, value]
        else:
            out[key] = value
    return out


def header_values(headers: Mapping[str, Any], name: str) -> list[str]:
    value = headers.get(name.lower())
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    return [str(value)]


def header_first(headers: Mapping[str, Any], name: str) -> str | None:
    values = header_values(headers, name)
    return values[0] if values else None


def iter_header_pairs(headers: Mapping[str, Any]) -> Iterator[tuple[str, str]]:
    for name, value in headers.items():
        if isinstance(value, list):
            for v in value:
                yield name, str(v)
        else:
            yield name, str(value)


# --------------------------------------------------------------------------- bodies


def media_type(content_type: str | None) -> str:
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def charset_of(content_type: str | None) -> str | None:
    if not content_type:
        return None
    for part in content_type.split(";")[1:]:
        key, _, value = part.partition("=")
        if key.strip().lower() == "charset" and value.strip():
            return value.strip().strip('"')
    return None


def is_json_media(mt: str) -> bool:
    return mt == "application/json" or mt.endswith("+json") or mt == "text/json"


_TEXT_MEDIA = {
    "application/xml",
    "application/javascript",
    "application/x-www-form-urlencoded",
    "application/graphql",
    "application/yaml",
    "application/x-yaml",
    "application/x-ndjson",
}


def is_text_media(mt: str) -> bool:
    return mt.startswith("text/") or mt in _TEXT_MEDIA or mt.endswith("+xml")


def encode_body(content: bytes | None, content_type: str | None) -> dict[str, Any]:
    """Turn raw bytes into the stored ``{"encoding", "data"}`` form.

    * ``empty``  – no bytes at all
    * ``json``   – JSON media type and the bytes parse as JSON
    * ``text``   – textual media type (or no media type) and valid in its charset
    * ``base64`` – everything else, losslessly
    """
    if not content:
        return {"encoding": "empty", "data": None}
    mt = media_type(content_type)
    charset = charset_of(content_type) or "utf-8"
    if is_json_media(mt):
        try:
            data = loads_exact(content.decode(charset))
        except (UnicodeDecodeError, LookupError, ValueError):
            pass
        else:
            return {"encoding": "json", "data": data}
    if is_json_media(mt) or is_text_media(mt) or not mt:
        try:
            return {"encoding": "text", "data": content.decode(charset)}
        except (UnicodeDecodeError, LookupError):
            pass
    return {"encoding": "base64", "data": base64.b64encode(content).decode("ascii")}


class _Lossy(ValueError):
    pass


def _exact_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or Decimal(repr(value)) != Decimal(text):
        raise _Lossy(text)
    return value


def _no_constants(name: str) -> float:
    raise _Lossy(name)


def loads_exact(text: str) -> Any:
    """``json.loads`` that refuses to lose information.

    A float literal a Python float cannot represent exactly (``19.999999999999999999``,
    ``1e400``) or a ``NaN``/``Infinity`` constant raises ``ValueError``; the caller then keeps
    the body as text, so replay sends the original bytes and the diff compares them exactly.
    """
    return json.loads(text, parse_float=_exact_float, parse_constant=_no_constants)


def decode_body(body: Mapping[str, Any] | None, content_type: str | None = None) -> bytes:
    """Inverse of :func:`encode_body` (JSON is re-serialized compactly)."""
    if not body:
        return b""
    encoding = body.get("encoding")
    data = body.get("data")
    charset = charset_of(content_type) or "utf-8"
    if encoding == "empty" or data is None and encoding != "json":
        return b""
    if encoding == "json":
        return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(charset)
    if encoding == "text":
        return str(data).encode(charset)
    if encoding == "base64":
        return base64.b64decode(data)
    raise StoreError(f"unknown body encoding {encoding!r}")


def _brotli():
    try:
        import brotli  # type: ignore[import-not-found]
    except ImportError:  # pragma: no cover - brotli is a declared dependency
        try:
            import brotlicffi as brotli  # type: ignore[import-not-found,no-redef]
        except ImportError:
            return None
    return brotli


def _zstd_decompress(data: bytes) -> bytes | None:
    try:
        import zstandard  # type: ignore[import-not-found]
    except ImportError:  # pragma: no cover - zstandard is a declared dependency
        return None
    # Streaming reader: works for frames that do not declare their content size.
    with zstandard.ZstdDecompressor().stream_reader(data) as reader:
        return reader.read()


def decodable_codings() -> frozenset[str]:
    """Content-codings api-shadow can undo for storage (and so may request upstream)."""
    codings = {"identity", "gzip", "x-gzip", "deflate"}
    if _brotli() is not None:
        codings.add("br")
    try:
        import zstandard  # noqa: F401  # type: ignore[import-not-found]
    except ImportError:  # pragma: no cover
        pass
    else:
        codings.add("zstd")
    return frozenset(codings)


def filter_accept_encoding(value: str) -> str | None:
    """Keep only the codings in an Accept-Encoding header that we can decode."""
    allowed = decodable_codings()
    kept = [t.strip() for t in value.split(",") if t.split(";", 1)[0].strip().lower() in allowed]
    return ", ".join(kept) or None


def decompress(content: bytes, content_encoding: str | None) -> bytes | None:
    """Undo gzip / deflate / br / zstd content-coding. ``None`` if a coding is unsupported."""
    if not content_encoding:
        return content
    data = content
    codings = [c.strip().lower() for c in content_encoding.split(",") if c.strip()]
    for coding in reversed(codings):
        if coding in ("identity", ""):
            continue
        try:
            if coding in ("gzip", "x-gzip"):
                data = zlib.decompress(data, 16 + zlib.MAX_WBITS)
            elif coding == "deflate":
                try:
                    data = zlib.decompress(data)
                except zlib.error:
                    data = zlib.decompress(data, -zlib.MAX_WBITS)
            elif coding == "br":
                brotli = _brotli()
                if brotli is None:
                    return None
                data = brotli.decompress(data)
            elif coding == "zstd":
                result = _zstd_decompress(data)
                if result is None:
                    return None
                data = result
            else:
                return None
        except Exception:  # corrupt payloads from any codec: keep the raw bytes instead
            return None
    return data


# --------------------------------------------------------------------------- routes

_NUMERIC = re.compile(r"^\d+$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$")
_HEXISH = re.compile(r"^[0-9a-fA-F]{16,}$")


def route_template(path: str) -> str:
    """``/orders/17/items/9f1c...`` -> ``/orders/{id}/items/{id}`` (for grouping only)."""
    segments = path.split("?", 1)[0].split("/")
    out = []
    for seg in segments:
        if seg and (_NUMERIC.match(seg) or _UUID.match(seg) or _HEXISH.match(seg)):
            out.append("{id}")
        else:
            out.append(seg)
    return "/".join(out) or "/"


def route_key(method: str, path: str) -> str:
    return f"{method.upper()} {route_template(path)}"


# --------------------------------------------------------------------------- sessions


def validate_session_name(name: str) -> str:
    if not SESSION_NAME_RE.match(name or ""):
        raise StoreError(
            f"invalid session name {name!r}: use letters, digits, '.', '_' or '-' (max 100 chars)"
        )
    return name


@dataclass
class Store:
    """Filesystem layout rooted at ``.api-shadow/`` (or ``--root``)."""

    root: Path

    @classmethod
    def at(cls, root: str | Path | None = None) -> Store:
        return cls(Path(root or DEFAULT_ROOT))

    @property
    def sessions_dir(self) -> Path:
        return self.root / "sessions"

    def session_path(self, name: str) -> Path:
        return self.sessions_dir / f"{validate_session_name(name)}.jsonl"

    def noise_path(self, name: str) -> Path:
        return self.sessions_dir / f"{validate_session_name(name)}.noise.json"

    def ensure(self) -> bool:
        """Create the directory tree. Returns True if it did not exist before.

        In the default ``.api-shadow`` directory a ``.gitignore`` containing ``*`` is written,
        so recordings (which may contain secrets) are never committed by accident. A custom
        ``--root`` (e.g. ``tests/shadow`` for a redacted CI session) is a deliberate choice
        and is left committable.
        """
        created = not self.root.exists()
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        gitignore = self.root / ".gitignore"
        if self.root.name == DEFAULT_ROOT and not gitignore.exists():
            gitignore.write_text(
                "# api-shadow recordings may contain secrets (tokens, cookies, PII).\n*\n",
                encoding="utf-8",
            )
        return created

    def exists(self, name: str) -> bool:
        return self.session_path(name).exists()

    def list_sessions(self) -> list[str]:
        if not self.sessions_dir.exists():
            return []
        return sorted(p.name[: -len(".jsonl")] for p in self.sessions_dir.glob("*.jsonl"))

    def load(self, name: str) -> list[dict[str, Any]]:
        path = self.session_path(name)
        if not path.exists():
            known = ", ".join(self.list_sessions()) or "none"
            raise StoreError(f"session {name!r} not found at {path} (known sessions: {known})")
        exchanges = []
        with path.open("r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    ex = json.loads(line)
                except ValueError as exc:
                    raise StoreError(f"{path}:{lineno}: invalid JSON ({exc})") from exc
                if not isinstance(ex, dict) or "request" not in ex or "response" not in ex:
                    raise StoreError(f"{path}:{lineno}: not an exchange record")
                exchanges.append(ex)
        return exchanges

    def get(self, name: str, exchange_id: str) -> dict[str, Any]:
        for ex in self.load(name):
            if ex.get("id") == exchange_id:
                return ex
        raise StoreError(f"exchange {exchange_id!r} not found in session {name!r}")

    def next_index(self, name: str) -> int:
        if not self.exists(name):
            return 1
        highest = 0
        for ex in self.load(name):
            m = re.match(r"^ex_(\d+)$", str(ex.get("id", "")))
            if m:
                highest = max(highest, int(m.group(1)))
        return highest + 1

    def append(self, name: str, exchange: Mapping[str, Any]) -> None:
        self.ensure()
        line = json.dumps(exchange, ensure_ascii=False, separators=(",", ":"))
        with self.session_path(name).open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line + "\n")

    # ---- noise masks -----------------------------------------------------------

    def load_mask(self, name: str) -> dict[str, Any]:
        path = self.noise_path(name)
        if not path.exists():
            return empty_mask()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise StoreError(f"{path}: invalid JSON ({exc})") from exc
        if not isinstance(data, dict) or not isinstance(data.get("paths"), list):
            raise StoreError(f"{path}: not a noise mask file")
        return data

    def save_mask(self, name: str, mask: Mapping[str, Any]) -> Path:
        self.ensure()
        path = self.noise_path(name)
        path.write_text(json.dumps(mask, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        return path

    def is_calibrated(self, name: str) -> bool:
        if not self.noise_path(name).exists():
            return False
        return bool(self.load_mask(name).get("calibrated_at"))


def empty_mask() -> dict[str, Any]:
    return {"version": 1, "calibrated_at": None, "paths": []}


def make_exchange_id(index: int) -> str:
    return f"ex_{index:06d}"
