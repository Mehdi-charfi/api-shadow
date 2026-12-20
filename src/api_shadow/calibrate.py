"""Learn the noise mask by replaying a session against the *old* server twice (Diffy-style).

A path is noisy when its value differs between the recording, run A and run B. Noise is
scoped to the route (``GET /orders/{id}``) it was observed on, so a volatile ``$.id`` on one
endpoint never hides a real change to ``$.id`` on another.

A noisy path keeps the types it was seen with (``"types"``): replay ignores its value but
still fails when it turns into another type, e.g. a UUID that becomes ``null``, or when a
noisy header or cookie stops being sent (``str`` = present, ``missing`` = absent). A noisy
string also keeps its format class (``"format"``, e.g. ``uuid-lower`` or
``datetime-offset``) when both calibration runs agree on it, so a timestamp that switches
from ``+00:00`` to ``Z`` fails replay while a field whose format genuinely varies learns
no format and stays value-only noise.

The status code is never masked. If the baseline cannot reproduce a recorded status, the
exchange is reported as *unstable* instead: that is a state problem, not noise.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any

from .diff import (
    DiffOptions,
    diff_responses,
    generalize,
    parse_path,
    parse_set_cookie,
    shape_type,
    short_repr,
    string_format,
    values_at,
)
from .replay import ReplayConfig, capture, select
from .store import header_values, route_key, utc_now_iso

PAIRS = ("recorded~run1", "recorded~run2", "run1~run2")

_ISO = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$")
_TOKEN = re.compile(r"^[0-9a-fA-F]{16,}$")


def looks_volatile(value: Any) -> bool:
    """Timestamps, UUIDs and hex tokens are expected to change between runs."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if _ISO.match(text) or _UUID.match(text) or _TOKEN.match(text):
        return True
    try:
        return parsedate_to_datetime(text) is not None  # HTTP-date, e.g. the Date header
    except (TypeError, ValueError, IndexError):
        return False


@dataclass
class NoisyPath:
    path: str
    scope: str
    kinds: set[str] = field(default_factory=set)
    seen_in: set[str] = field(default_factory=set)
    exchanges: set[str] = field(default_factory=set)
    example: tuple[Any, Any] | None = None
    volatile: bool = False
    types: set[str] = field(default_factory=set)  # JSON types seen (headers: str/missing)
    # String format classes seen in the calibration runs (None: a string with no class).
    formats: set[str | None] = field(default_factory=set)
    format_runs: set[int] = field(default_factory=set)  # runs that showed a string here
    decimal_padded: bool = False  # a calibration value had a padded fraction, e.g. 12.50

    @property
    def learned_format(self) -> str | None:
        """The format to store, only when both runs showed a string and agreed."""
        if len(self.format_runs) >= 2 and len(self.formats) == 1:
            fmt = next(iter(self.formats))
            # Decimals: only learn when a value was padded (fraction ends in 0),
            # else trailing-zero trimming makes decimal-N a false alarm.
            if fmt is not None and fmt.startswith("decimal-") and not self.decimal_padded:
                return None
            return fmt
        return None

    @property
    def drift_only(self) -> bool:
        """Differs from the recording but both runs agree: probably state drift, not noise.

        Values that look like timestamps/ids are exempt: two quick runs can share a
        second-resolution ``Date`` header without it being stable data.
        """
        return "run1~run2" not in self.seen_in and not self.volatile

    def to_entry(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "path": self.path,
            "scope": self.scope,
            "source": "calibrate",
            "kinds": sorted(self.kinds),
            "seen_in": sorted(self.seen_in),
            "exchanges": len(self.exchanges),
        }
        if self.types:
            entry["types"] = sorted(self.types)
        if self.learned_format:
            entry["format"] = self.learned_format
        if self.example:
            entry["example"] = [short_repr(self.example[0], 60), short_repr(self.example[1], 60)]
        if self.drift_only:
            entry["note"] = "differs from the recording but stable across runs (state drift?)"
        return entry


@dataclass
class CalibrationResult:
    session: str
    baseline: str
    runs: int
    calibrated: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    unstable: dict[str, str] = field(default_factory=dict)
    noisy: dict[tuple[str, str], NoisyPath] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    routes: set[str] = field(default_factory=set)  # routes that were actually calibrated
    unordered: list[str] = field(default_factory=list)

    def mask_entries(self) -> list[dict[str, Any]]:
        return [n.to_entry() for n in sorted(self.noisy.values(), key=lambda n: (n.scope, n.path))]

    def to_dict(self) -> dict[str, Any]:
        return {
            "session": self.session,
            "baseline": self.baseline,
            "runs": self.runs,
            "calibrated_exchanges": self.calibrated,
            "skipped_by_reason": self.skipped,
            "errors": self.errors,
            "unstable": self.unstable,
            "noisy_paths": self.mask_entries(),
            "warnings": self.warnings,
        }


def calibrate(
    session: str,
    exchanges: Sequence[Mapping[str, Any]],
    baseline_url: str,
    cfg: ReplayConfig | None = None,
    *,
    runs: int = 2,
    on_run: Callable[[int], None] | None = None,
) -> CalibrationResult:
    if runs < 2:
        raise ValueError("calibration needs at least two runs")
    cfg = cfg or ReplayConfig()
    selected = select(exchanges, cfg.only)
    result = CalibrationResult(session=session, baseline=baseline_url, runs=runs, unordered=list(cfg.unordered))

    captured: list[dict[str, dict[str, Any]]] = []
    for run in range(runs):
        if on_run:
            on_run(run + 1)
        responses: dict[str, dict[str, Any]] = {}

        def collect(ex, response, reason, _duration, responses=responses, run=run):
            ex_id = str(ex.get("id"))
            if response is not None:
                responses[ex_id] = response
            elif reason and reason.startswith("request error"):
                result.errors[ex_id] = reason
            elif reason and run == 0:
                result.skipped[reason] = result.skipped.get(reason, 0) + 1
            return None

        capture(selected, baseline_url, cfg, on_response=collect)
        captured.append(responses)

    # Learn header noise too, whatever replay will compare; respect unordered arrays so a
    # stable set returned in a different order is not mistaken for noise.
    raw = DiffOptions.build(unordered=cfg.unordered, strict_headers=True)
    for ex in selected:
        ex_id = str(ex.get("id"))
        observed = [run.get(ex_id) for run in captured]
        if any(o is None for o in observed):
            continue
        req = ex["request"]
        route = route_key(str(req.get("method", "GET")), str(req.get("path", "/")))
        versions = [("recorded", ex["response"])] + [(f"run{i + 1}", o) for i, o in enumerate(observed)]
        pending: list[tuple[str, str, Any, Mapping[str, Any], Mapping[str, Any]]] = []
        unstable = None
        for i in range(len(versions)):
            for j in range(i + 1, len(versions)):
                (name_a, a), (name_b, b) = versions[i], versions[j]
                if a.get("status") != b.get("status"):
                    unstable = (
                        f"{req.get('method')} {req.get('path')}: status {a.get('status')} in "
                        f"{name_a} vs {b.get('status')} in {name_b}"
                    )
                    break
                pending += [(name_a, name_b, f, a, b) for f in diff_responses(a, b, raw)]
            if unstable:
                break
        if unstable:
            # Different status = different code path: none of its differences are noise.
            result.unstable[ex_id] = unstable
            continue
        result.calibrated += 1
        touched: set[tuple[str, str]] = set()
        for name_a, name_b, finding, a, b in pending:
            path = generalize(finding.path)
            key = (route, path)
            touched.add(key)
            noisy = result.noisy.get(key)
            if noisy is None:
                noisy = result.noisy[key] = NoisyPath(path=path, scope=route)
                noisy.example = (finding.expected, finding.actual)
            if looks_volatile(finding.expected) and looks_volatile(finding.actual):
                noisy.volatile = True
            noisy.kinds.add(finding.kind)
            noisy.seen_in.add(f"{name_a}~{name_b}")
            noisy.exchanges.add(ex_id)
            noisy.types |= _types_at(finding.path, a, b)
        for key in touched:
            _learn_format(result.noisy[key], observed)
        result.routes.add(route)

    _prune_covered(result)

    if result.unstable:
        result.warnings.append(
            f"{len(result.unstable)} exchange(s) returned a different status on the baseline than "
            "when recorded. Status is never treated as noise; reset state with --reset-cmd."
        )
    drift = [n for n in result.noisy.values() if n.drift_only]
    if drift:
        result.warnings.append(
            f"{len(drift)} path(s) differ from the recording but are stable across runs: probably "
            "state drift (data changed since recording), not noise. They are masked; consider "
            "re-recording or a --reset-cmd that restores the recording-time state."
        )
    lengths = [n for n in result.noisy.values() if "array_length_changed" in n.kinds or "body_changed" in n.kinds]
    if lengths:
        result.warnings.append(
            f"{len(lengths)} whole array(s)/bodies are masked because their size or content varies "
            "between runs; real changes inside them will not be detected."
        )
    if result.calibrated == 0:
        result.warnings.append("no exchange could be calibrated (all skipped or failed)")
    return result


def _learn_format(noisy: NoisyPath, runs: Sequence[Mapping[str, Any] | None]) -> None:
    """Record the string format classes the calibration runs showed at a noisy path.

    Only the runs count, not the recording: the format is learned when the baseline
    itself is consistent, and :attr:`NoisyPath.learned_format` stays ``None`` when the
    runs disagree or a string has no recognisable class, so a genuinely varying format
    never produces false failures. Non-strings (``null``, a missing key) are the type
    check's business and do not block learning.
    """
    if not noisy.path.startswith("$"):
        return
    segs = parse_path(noisy.path)
    for run_index, response in enumerate(runs):
        if response is None:
            continue
        body = response.get("body") or {}
        if body.get("encoding") != "json":
            continue
        for value in values_at(body.get("data"), segs):
            if isinstance(value, str):
                noisy.formats.add(string_format(value))
                noisy.format_runs.add(run_index)
                fraction = value.strip().partition(".")[2]
                # A lone "0" is no evidence: Python writes every whole float as "12.0".
                if fraction.isdigit() and len(fraction) > 1 and fraction.endswith("0"):
                    noisy.decimal_padded = True


def _types_at(path: str, *responses: Mapping[str, Any]) -> set[str]:
    """Types at ``path`` in each response: JSON types in the body (``missing`` if absent);
    ``str`` or ``missing`` for a header or cookie."""
    kind, _, name = path.partition(":")
    if kind in ("header", "cookie"):
        present = set()
        for response in responses:
            headers = response.get("headers") or {}
            if kind == "header":
                present.add(bool(header_values(headers, name)))
            else:
                names = {parse_set_cookie(v)[0].lower() for v in header_values(headers, "set-cookie")}
                present.add(name in names)
        return {"str" if p else "missing" for p in present}
    if not path.startswith("$"):
        return set()
    segs = parse_path(path)
    types: set[str] = set()
    for response in responses:
        body = response.get("body") or {}
        if body.get("encoding") == "json":
            types |= {shape_type(v) for v in values_at(body.get("data"), segs)}
    return types


def _prune_covered(result: CalibrationResult) -> None:
    """Drop paths already covered by a noisy ancestor on the same route."""
    from .diff import parse_path

    by_scope: dict[str, list[NoisyPath]] = {}
    for n in result.noisy.values():
        by_scope.setdefault(n.scope, []).append(n)
    for scope, items in by_scope.items():
        body = [(parse_path(n.path), n) for n in items if n.path.startswith("$")]
        for segs, n in body:
            for other_segs, other in body:
                if other is n or len(other_segs) >= len(segs):
                    continue
                if all(o == s for o, s in zip(other_segs, segs)):
                    other.exchanges |= n.exchanges
                    other.seen_in |= n.seen_in
                    result.noisy.pop((scope, n.path), None)
                    break


def merged_mask(existing: Mapping[str, Any], result: CalibrationResult) -> dict[str, Any]:
    """Merge a calibration into an existing mask.

    Manual (``ignore``) entries are always kept. Previously calibrated entries are replaced
    only for the routes this calibration covered, so ``calibrate --only`` refines a mask
    instead of wiping what was learned for other routes.
    """
    covered = set(getattr(result, "routes", set()) or set())
    kept = []
    for e in existing.get("paths", []):
        if not isinstance(e, dict):
            continue
        if e.get("source") == "calibrate" and (not covered or e.get("scope") in covered):
            continue
        kept.append(e)
    merged = {
        "version": 1,
        "calibrated_at": utc_now_iso(),
        "baseline": result.baseline,
        "runs": result.runs,
        "calibrated_exchanges": result.calibrated,
        "paths": kept + result.mask_entries(),
    }
    unordered = list(getattr(result, "unordered", []) or [])
    if unordered:
        merged["unordered_arrays"] = unordered
    return merged


__all__ = ["PAIRS", "CalibrationResult", "NoisyPath", "calibrate", "merged_mask", "ReplayConfig"]
