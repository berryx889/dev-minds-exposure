"""Pure Stage 2 exposure, version and planning decisions.

This module deliberately has no HTTP or persistence dependencies.  The service
passes its records to these helpers; all returned records are fresh values.
The optional ecosystem arguments keep the Stage 1 plain call signatures valid.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import cmp_to_key
import re
import threading
from typing import Any, NamedTuple


ECOSYSTEMS = ("plain", "wren", "heron", "crane")
Version = tuple[int, int, int]
ExposureKey = tuple[str, str]
PackageKey = tuple[str, str]

_REPLAY_CACHE_LIMIT = 256
_REPLAY_CACHE: OrderedDict[str, tuple[Exposure, ...]] = OrderedDict()
_REPLAY_CACHE_LOCK = threading.RLock()

_NUMBER = r"(?:0|[1-9][0-9]{0,8})"
_VERSION_RE = re.compile(rf"^({_NUMBER})\.({_NUMBER})\.({_NUMBER})$")
_WREN_RE = re.compile(rf"^({_NUMBER})\.({_NUMBER})\.({_NUMBER})(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$")
_HERON_RE = re.compile(rf"^(?:(0|[1-9][0-9]{{0,8}})!)?({_NUMBER}(?:\.{_NUMBER}){{0,4}})(?:(a|b|rc|\.post|\.dev)(0|[1-9][0-9]{{0,8}}))?$")
_CRANE_RE = re.compile(r"^(?:(0|[1-9][0-9]{0,8}):)?([0-9A-Za-z.+~]+?)(?:-([0-9A-Za-z.+~]+))?$")
_CRANE_RUN = re.compile(r"[0-9]+|[^0-9]+")


def normalize_ecosystem(value: Any = "plain") -> str:
    if value is None:
        return "plain"
    if not isinstance(value, str) or value not in ECOSYSTEMS:
        raise ValueError("invalid ecosystem")
    return value


def package_identity(package: str, ecosystem: str | None = None) -> PackageKey:
    if not isinstance(package, str) or not package:
        raise ValueError("invalid package")
    return normalize_ecosystem(ecosystem), package


@dataclass(frozen=True)
class ParsedVersion:
    ecosystem: str
    text: str
    data: Any


@dataclass(frozen=True)
class Requirement:
    ecosystem: str
    package: str
    range: "VersionRange"

    def as_dict(self) -> dict[str, Any]:
        def text(value: Any) -> str | None:
            return None if value is None else version_text(value, self.ecosystem)
        return {"package": self.package,
                "range": {"introduced": text(self.range.introduced),
                           "fixed": text(self.range.fixed)}}


def _check_text(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError("invalid version")
    return value


def _parse_plain(value: str) -> Version:
    match = _VERSION_RE.fullmatch(value)
    if match is None:
        raise ValueError("invalid version")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def _parse_wren(value: str) -> tuple[Version, tuple[Any, ...] | None]:
    match = _WREN_RE.fullmatch(value)
    if match is None:
        raise ValueError("invalid version")
    base = tuple(int(part) for part in match.groups()[:3])
    pre = match.group(4)
    if pre is None:
        return base, None
    ids: list[Any] = []
    for ident in pre.split("."):
        if ident.isdigit():
            if len(ident) > 1 and ident[0] == "0" or len(ident) > 9:
                raise ValueError("invalid prerelease number")
            ids.append((1, int(ident), ident))
        else:
            ids.append((0, ident))
    return base, tuple(ids)


def _parse_heron(value: str) -> tuple[int, tuple[int, ...], tuple[str, int] | None]:
    match = _HERON_RE.fullmatch(value)
    if match is None:
        raise ValueError("invalid version")
    epoch = int(match.group(1) or 0)
    release = tuple(int(part) for part in match.group(2).split("."))
    suffix = None if match.group(3) is None else (match.group(3), int(match.group(4)))
    return epoch, release, suffix


def _parse_crane(value: str) -> tuple[int, str, str | None]:
    match = _CRANE_RE.fullmatch(value)
    if match is None or not match.group(2) or not match.group(2)[0].isdigit():
        raise ValueError("invalid version")
    for part in (match.group(2), match.group(3) or ""):
        for run in _CRANE_RUN.findall(part):
            if run[0].isdigit() and len(run) > 9:
                raise ValueError("numeric run too long")
    return int(match.group(1) or 0), match.group(2), match.group(3)


def parse_version(value: str, ecosystem: str | None = None) -> Version | ParsedVersion:
    """Parse a version.  Plain returns the Stage 1 integer triple."""
    value = _check_text(value)
    eco = normalize_ecosystem(ecosystem)
    if eco == "plain":
        return _parse_plain(value)
    if eco == "wren":
        return ParsedVersion(eco, value, _parse_wren(value))
    if eco == "heron":
        return ParsedVersion(eco, value, _parse_heron(value))
    return ParsedVersion(eco, value, _parse_crane(value))


def version_text(value: Any, ecosystem: str | None = None) -> str:
    if isinstance(value, str):
        parse_version(value, ecosystem)
        return value
    if isinstance(value, ParsedVersion):
        return value.text
    if ecosystem not in (None, "plain"):
        raise ValueError("invalid version")
    if not isinstance(value, tuple) or len(value) != 3 or any(type(x) is not int or not 0 <= x <= 999_999_999 for x in value):
        raise ValueError("invalid version")
    return ".".join(str(x) for x in value)


def _cmp_int(a: int, b: int) -> int:
    return (a > b) - (a < b)


def _cmp_wren(a: ParsedVersion, b: ParsedVersion) -> int:
    abase, apre = a.data
    bbase, bpre = b.data
    if abase != bbase:
        return -1 if abase < bbase else 1
    if apre is None or bpre is None:
        return 0 if apre is None and bpre is None else (1 if apre is None else -1)
    for left, right in zip(apre, bpre):
        if left[0] != right[0]:
            return -1 if left[0] < right[0] else 1
        if left[1] != right[1]:
            return -1 if left[1] < right[1] else 1
    return _cmp_int(len(apre), len(bpre))


def _heron_suffix(value: tuple[str, int] | None) -> tuple[int, int]:
    if value is None:
        return 4, 0
    return {".dev": (0, value[1]), "a": (1, value[1]), "b": (2, value[1]), "rc": (3, value[1]), ".post": (5, value[1])}[value[0]]


def _cmp_heron(a: ParsedVersion, b: ParsedVersion) -> int:
    ae, ar, ass = a.data
    be, br, bss = b.data
    if ae != be:
        return _cmp_int(ae, be)
    for left, right in zip(ar, br):
        if left != right:
            return _cmp_int(left, right)
    if len(ar) != len(br):
        for i in range(min(len(ar), len(br)), max(len(ar), len(br))):
            left = ar[i] if i < len(ar) else 0
            right = br[i] if i < len(br) else 0
            if left != right:
                return _cmp_int(left, right)
    return _cmp_int(_heron_suffix(ass), _heron_suffix(bss))


def _cmp_non_digit(left: str, right: str) -> int:
    """Compare crane non-digit runs; end is between '~' and letters."""
    def rank(ch: str | None) -> tuple[int, str]:
        if ch is None:
            return 1, ""
        if ch == "~":
            return 0, ""
        if ch == ".":
            return 3, ""
        if ch == "+":
            return 4, ""
        return 2, ch
    for a, b in zip(left, right):
        ra, ka = rank(a)
        rb, kb = rank(b)
        if (ra, ka) != (rb, kb):
            return -1 if (ra, ka) < (rb, kb) else 1
    if len(left) == len(right):
        return 0
    # Compare the first remaining character with the end-of-run sentinel.
    if len(left) < len(right):
        ra, ka = rank(right[len(left)])
        return _cmp_int((1, ""), (ra, ka))
    rb, kb = rank(left[len(right)])
    return _cmp_int((rb, kb), (1, ""))


def _next_crane_part(value: str, pos: int) -> tuple[str, int]:
    if pos >= len(value):
        return "", pos
    match = re.match(r"[0-9]+|[^0-9]+", value[pos:])
    assert match is not None
    text = match.group(0)
    return text, pos + len(text)


def _cmp_crane_part(left: str, right: str) -> int:
    lp = rp = 0
    while lp < len(left) or rp < len(right):
        lnon, lp2 = _next_crane_part(left, lp)
        rnon, rp2 = _next_crane_part(right, rp)
        if lnon and lnon[0].isdigit():
            lnon, lp2 = "", lp
        if rnon and rnon[0].isdigit():
            rnon, rp2 = "", rp
        result = _cmp_non_digit(lnon, rnon)
        if result:
            return result
        lp, rp = lp2, rp2
        ldig, lp2 = _next_crane_part(left, lp)
        rdig, rp2 = _next_crane_part(right, rp)
        li = int(ldig) if ldig and ldig[0].isdigit() else 0
        ri = int(rdig) if rdig and rdig[0].isdigit() else 0
        result = _cmp_int(li, ri)
        if result:
            return result
        if ldig and not ldig[0].isdigit():
            lp2 = lp
        if rdig and not rdig[0].isdigit():
            rp2 = rp
        lp, rp = lp2, rp2
    return 0


def compare_versions(left: Any, right: Any, ecosystem: str | None = None) -> int:
    le = normalize_ecosystem(ecosystem or (left.ecosystem if isinstance(left, ParsedVersion) else "plain"))
    re_ = normalize_ecosystem(ecosystem or (right.ecosystem if isinstance(right, ParsedVersion) else le))
    if le != re_:
        raise ValueError("versions have different ecosystems")
    a = left if isinstance(left, (ParsedVersion, tuple)) else parse_version(left, le)
    b = right if isinstance(right, (ParsedVersion, tuple)) else parse_version(right, le)
    if le == "plain":
        return _cmp_int(a, b)
    if le == "wren":
        return _cmp_wren(a, b)
    if le == "heron":
        return _cmp_heron(a, b)
    ae, au, ar = a.data
    be, bu, br = b.data
    result = _cmp_int(ae, be) or _cmp_crane_part(au, bu) or _cmp_crane_part(ar or "0", br or "0")
    return result


def equivalent_versions(left: Any, right: Any, ecosystem: str | None = None) -> bool:
    return compare_versions(left, right, ecosystem) == 0


@dataclass(frozen=True)
class VersionRange:
    introduced: Any
    fixed: Any
    ecosystem: str = "plain"

    def contains(self, version: Any) -> bool:
        parsed = parse_version(version, self.ecosystem) if isinstance(version, str) else version
        if self.introduced is not None and compare_versions(parsed, self.introduced, self.ecosystem) < 0:
            return False
        return self.fixed is None or compare_versions(parsed, self.fixed, self.ecosystem) < 0


def parse_range(value: Mapping[str, Any] | VersionRange, ecosystem: str | None = None) -> VersionRange:
    if isinstance(value, VersionRange):
        if ecosystem is not None and normalize_ecosystem(ecosystem) != value.ecosystem:
            raise ValueError("range ecosystem mismatch")
        return value
    if not isinstance(value, Mapping) or not {"introduced", "fixed"}.issubset(value):
        raise ValueError("invalid range")
    eco = normalize_ecosystem(ecosystem if ecosystem is not None else value.get("ecosystem", "plain"))
    introduced = value["introduced"]
    fixed = value["fixed"]
    if introduced is not None:
        introduced = parse_version(introduced, eco)
    if fixed is not None:
        fixed = parse_version(fixed, eco)
    if introduced is not None and fixed is not None and compare_versions(introduced, fixed, eco) >= 0:
        raise ValueError("range is not ordered")
    return VersionRange(introduced, fixed, eco)


def range_contains(value: Mapping[str, Any] | VersionRange, version: Any, ecosystem: str | None = None) -> bool:
    return parse_range(value, ecosystem).contains(version)


def in_any_range(version: Any, ranges: Iterable[Mapping[str, Any] | VersionRange], ecosystem: str | None = None) -> bool:
    return any(range_contains(item, version, ecosystem) for item in ranges)


def normalize_requires(value: Any, ecosystem: str = "plain") -> tuple[Requirement, ...]:
    """Validate and normalize a release's same-ecosystem requirements."""
    eco = normalize_ecosystem(ecosystem)
    if value is None:
        return ()
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or len(value) > 10:
        raise ValueError("invalid requires")
    result: list[Requirement] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, Mapping) or set(item) != {"package", "range"}:
            raise ValueError("invalid requirement")
        package = item["package"]
        if not isinstance(package, str) or not package or package in seen:
            raise ValueError("duplicate or invalid requirement package")
        seen.add(package)
        result.append(Requirement(eco, package, parse_range(item["range"], eco)))
    return tuple(result)


def release_requires(release: Any, ecosystem: str | None = None) -> tuple[Requirement, ...]:
    eco = normalize_ecosystem(ecosystem if ecosystem is not None else _field(release, "ecosystem", "plain"))
    result = normalize_requires(_field(release, "requires", ()), eco)
    own_package = _field(release, "package")
    if any(item.package == own_package for item in result):
        raise ValueError("release cannot require itself")
    return result


def release_record(release: Any) -> dict[str, Any]:
    """Render a release while making the Stage 3 ``requires: []`` invariant explicit."""
    eco = normalize_ecosystem(_field(release, "ecosystem", "plain"))
    package = _field(release, "package")
    version = _field(release, "version")
    result = {"ecosystem": eco, "package": package, "version": version,
              "day": _field(release, "day"),
              "requires": [item.as_dict() for item in release_requires(release, eco)]}
    if _field(release, "yanked", None) is not None:
        result["yanked"] = bool(_field(release, "yanked"))
    return result


def fix_by_for(severity: int, opened_day: int) -> int:
    if type(severity) is not int or not 0 <= severity <= 100 or type(opened_day) is not int or opened_day < 0:
        raise ValueError("invalid severity or day")
    return opened_day + (7 if severity >= 90 else 30 if severity >= 70 else 90 if severity >= 40 else 180)


def window_includes(windows: Iterable[int], day: int) -> bool:
    if type(day) is not int or day < 0:
        raise ValueError("invalid day")
    return day % 7 in windows


def _field(record: Any, name: str, default: Any = None) -> Any:
    return record.get(name, default) if isinstance(record, Mapping) else getattr(record, name, default)


def _advisory_ecosystem(advisory: Any) -> str:
    return normalize_ecosystem(_field(advisory, "ecosystem", "plain"))


def _record_package_key(record: Any) -> PackageKey:
    return package_identity(str(_field(record, "package")), _field(record, "ecosystem", "plain"))


def _package_records(deployment: Any) -> dict[PackageKey, Any]:
    result: dict[PackageKey, Any] = {}
    for item in (_field(deployment, "packages", ()) or ()):
        package = _field(item, "package")
        if package is not None:
            result[_record_package_key(item)] = item
    return result


def _package_version(item: Any, ecosystem: str | None = None) -> str:
    value = _field(item, "version")
    if not isinstance(value, str):
        raise ValueError("package version is missing")
    parse_version(value, ecosystem or _field(item, "ecosystem", "plain"))
    return value


def _advisory_ranges(advisory: Any, ecosystem: str | None = None) -> tuple[VersionRange, ...]:
    eco = normalize_ecosystem(ecosystem if ecosystem is not None else _advisory_ecosystem(advisory))
    return tuple(parse_range(item, eco) for item in (_field(advisory, "ranges", ()) or ()))


def _revision_records(advisory: Any) -> tuple[Mapping[str, Any], ...]:
    """Return amendment records in stable day/order order.

    Integrations may call the field ``amendments`` or ``advisory_history``;
    accepting both keeps exported state formats independent of this module.
    Lists are already acceptance ordered, so the original index breaks ties.
    """
    source = _field(advisory, "amendments", _field(advisory, "advisory_history", ())) or ()
    if isinstance(source, Mapping):
        source = tuple({"day": day, **value} for day, value in source.items() if isinstance(value, Mapping))
    records = [(index, item) for index, item in enumerate(source) if isinstance(item, Mapping) and type(item.get("day")) is int]
    return tuple(item for _, item in sorted(records, key=lambda pair: (pair[1]["day"], pair[0])))


def advisory_state_on_day(advisory: Any, day: int) -> dict[str, Any]:
    """Resolve publication/amendment fields at the requested day."""
    if type(day) is not int or day < 0:
        raise ValueError("invalid day")
    state = dict(advisory) if isinstance(advisory, Mapping) else {
        name: getattr(advisory, name) for name in ("advisory_id", "ecosystem", "package", "ranges", "severity", "published_day", "likelihood", "exploited_day") if hasattr(advisory, name)
    }
    if "initial_ranges" in state:
        state["ranges"] = state["initial_ranges"]
    if "initial_severity" in state:
        state["severity"] = state["initial_severity"]
    published = _field(state, "published_day", _field(state, "day", 0))
    state["published_day"] = published
    for revision in _revision_records(advisory):
        if revision["day"] > day:
            break
        if "ranges" in revision:
            state["ranges"] = revision["ranges"]
        if "severity" in revision:
            state["severity"] = revision["severity"]
        state["amended_day"] = revision["day"]
    withdrawn = _field(state, "withdrawn_day")
    if withdrawn is None:
        withdrawals = _field(advisory, "withdrawals", ()) or ()
        if isinstance(withdrawals, Mapping):
            withdrawals = tuple(withdrawals.values())
        for event in withdrawals:
            event_day = _field(event, "day", event if type(event) is int else None)
            if type(event_day) is int and event_day <= day:
                withdrawn = event_day
                break
    state["withdrawn_day"] = withdrawn
    return state


def advisory_is_active(advisory: Any, day: int) -> bool:
    state = advisory_state_on_day(advisory, day)
    published = _field(state, "published_day", _field(state, "day", 0))
    withdrawn = _field(state, "withdrawn_day")
    return type(published) is int and published <= day and (withdrawn is None or day < withdrawn)


def exploited_day_on_day(advisory: Any, day: int) -> int | None:
    """Resolve an exploit flag known by the requested day."""
    events = _field(advisory, "exploit_events", _field(advisory, "exploited_history", ())) or ()
    selected: int | None = None
    for event in events:
        event_day = _field(event, "day", None)
        if type(event_day) is int and event_day <= day:
            value = _field(event, "since", event_day)
            if type(value) is int:
                selected = value
    if selected is None:
        value = _field(advisory, "exploited_day")
        if type(value) is int and value <= day:
            selected = value
    return selected


def apply_advisory_amendment(advisory: Mapping[str, Any], day: int, *, ranges: Sequence[Mapping[str, Any]] | None = None, severity: int | None = None) -> dict[str, Any]:
    """Return an advisory with one validated amendment appended."""
    if type(day) is not int or day < 0 or ranges is None and severity is None:
        raise ValueError("amendment needs a day and ranges or severity")
    if _field(advisory, "withdrawn_day") is not None:
        raise ValueError("advisory is withdrawn")
    result = dict(advisory)
    eco = _advisory_ecosystem(advisory)
    result.setdefault("initial_ranges", result.get("ranges", ()))
    result.setdefault("initial_severity", result.get("severity"))
    if ranges is not None:
        if not isinstance(ranges, Sequence) or isinstance(ranges, (str, bytes)) or not 1 <= len(ranges) <= 10:
            raise ValueError("invalid ranges")
        if any(not isinstance(item, Mapping) or set(item) != {"introduced", "fixed"} for item in ranges):
            raise ValueError("invalid range")
        result["ranges"] = [{"introduced": item.get("introduced"), "fixed": item.get("fixed")} for item in ranges]
        _advisory_ranges(result, eco)
    if severity is not None:
        if type(severity) is not int or not 0 <= severity <= 100:
            raise ValueError("invalid severity")
        result["severity"] = severity
    revisions = list(_revision_records(advisory))
    record: dict[str, Any] = {"day": day}
    if ranges is not None:
        record["ranges"] = result["ranges"]
    if severity is not None:
        record["severity"] = severity
    revisions.append(record)
    result["amendments"] = revisions
    result["amended_day"] = day
    return result


def apply_advisory_withdrawal(advisory: Mapping[str, Any], day: int) -> dict[str, Any]:
    if type(day) is not int or day < 0:
        raise ValueError("invalid withdrawal day")
    if _field(advisory, "withdrawn_day") is not None:
        raise ValueError("advisory is withdrawn")
    result = dict(advisory)
    result["withdrawn_day"] = day
    result["withdrawals"] = list(_field(advisory, "withdrawals", ()) or ()) + [{"day": day}]
    return result


def apply_exploit_flag(advisory: Mapping[str, Any], day: int, since: int | None = None) -> dict[str, Any]:
    if type(day) is not int or day < 0 or since is not None and (type(since) is not int or since < 0 or since > day):
        raise ValueError("invalid exploit flag")
    if _field(advisory, "withdrawn_day") is not None:
        raise ValueError("advisory is withdrawn")
    published = _field(advisory, "published_day", _field(advisory, "day", 0))
    chosen = day if since is None else since
    if type(published) is int and chosen < published:
        raise ValueError("exploit predates publication")
    result = dict(advisory)
    result["exploited_day"] = chosen
    result["exploit_events"] = list(_field(advisory, "exploit_events", ()) or ()) + [{"day": day, "since": chosen}]
    return result


def accepted_until_for(advisory: Any, deployment_id: str, advisory_id: str, day: int, acceptances: Any = None) -> int | None:
    """Return the highest acceptance end covering a deployment/advisory/day."""
    source = acceptances if acceptances is not None else _field(advisory, "acceptances", ())
    if isinstance(source, Mapping):
        source = source.values()
    best: int | None = None
    for item in source or ():
        if _field(item, "deployment_id") != deployment_id or _field(item, "advisory_id") != advisory_id:
            continue
        start = _field(item, "from", _field(item, "day"))
        until = _field(item, "until")
        if type(start) is int and type(until) is int and start <= day <= until:
            best = until if best is None else max(best, until)
    return best


def exposure_accepted(exposure: Exposure | Mapping[str, Any], advisory: Any, day: int, acceptances: Any = None) -> bool:
    item = _exposure_from(exposure)
    return accepted_until_for(advisory, item.deployment_id, item.advisory_id, day, acceptances) is not None or item.accepted_until is not None and day <= item.accepted_until


def acceptance_record(deployment_id: str, advisory_id: str, day: int, until: int) -> dict[str, Any]:
    if not isinstance(deployment_id, str) or not deployment_id or not isinstance(advisory_id, str) or not advisory_id:
        raise ValueError("invalid acceptance ids")
    if type(day) is not int or day < 0 or type(until) is not int or until < day:
        raise ValueError("invalid acceptance days")
    return {"deployment_id": deployment_id, "advisory_id": advisory_id, "from": day, "until": until}


def append_acceptance(acceptances: Any, deployment_id: str, advisory_id: str, day: int, until: int) -> tuple[dict[str, Any], ...]:
    record = acceptance_record(deployment_id, advisory_id, day, until)
    source = list(acceptances.values()) if isinstance(acceptances, Mapping) else list(acceptances or ())
    return tuple(source) + (record,)


def _change_records(deployment: Any) -> list[Mapping[str, Any]]:
    changes = _field(deployment, "changes", ()) or ()
    if isinstance(changes, Mapping):
        return sorted(({"day": int(day), **change} for day, change in changes.items() if isinstance(change, Mapping)), key=lambda item: item["day"])
    return sorted((item for item in changes if isinstance(item, Mapping)), key=lambda item: item.get("day", -1))


def deployment_settings_on_day(deployment: Any, day: int) -> tuple[int, tuple[int, ...]]:
    if type(day) is not int or day < 0:
        raise ValueError("invalid day")
    criticality = _field(deployment, "initial_criticality", _field(deployment, "criticality"))
    windows = tuple(_field(deployment, "initial_windows", _field(deployment, "windows", ())))
    for change in _change_records(deployment):
        if type(change.get("day")) is int and change["day"] <= day:
            if "criticality" in change:
                criticality = change["criticality"]
            if "windows" in change:
                windows = tuple(change["windows"])
    if type(criticality) is not int or not 1 <= criticality <= 5:
        raise ValueError("invalid criticality")
    return criticality, windows


def apply_deployment_change(deployment: Mapping[str, Any], day: int, *, criticality: int | None = None, windows: Iterable[int] | None = None) -> dict[str, Any]:
    if type(day) is not int or day < 0 or criticality is None and windows is None:
        raise ValueError("invalid change")
    if criticality is not None and (type(criticality) is not int or not 1 <= criticality <= 5):
        raise ValueError("invalid criticality")
    normalized = None if windows is None else tuple(windows)
    if normalized is not None and (not normalized or len(set(normalized)) != len(normalized) or any(type(x) is not int or not 0 <= x <= 6 for x in normalized)):
        raise ValueError("invalid windows")
    result = dict(deployment)
    result.setdefault("initial_criticality", result.get("criticality"))
    result.setdefault("initial_windows", tuple(result.get("windows", ())))
    history = list(result.get("changes", ()) or ())
    change: dict[str, Any] = {"day": day}
    if criticality is not None:
        change["criticality"] = criticality
        result["criticality"] = criticality
    if normalized is not None:
        change["windows"] = list(normalized)
        result["windows"] = list(normalized)
    history.append(change)
    result["changes"] = history
    return result


def _scan_records(deployment: Any) -> list[Mapping[str, Any]]:
    scans = _field(deployment, "scans", _field(deployment, "scan_history", ())) or ()
    if isinstance(scans, Mapping):
        result = []
        for day, scan in scans.items():
            if isinstance(scan, Mapping):
                result.append({"day": int(day), **scan})
        return sorted(result, key=lambda item: item["day"])
    return sorted((scan for scan in scans if isinstance(scan, Mapping)), key=lambda item: item.get("day", -1))


def deployment_packages_as_of(deployment: Any, as_of: int) -> tuple[tuple[dict[str, Any], ...], int | None]:
    """Return the latest scan packages and day at or before ``as_of``."""
    if type(as_of) is not int or as_of < 0:
        raise ValueError("invalid as_of")
    selected: Mapping[str, Any] | None = None
    for scan in _scan_records(deployment):
        if type(scan.get("day")) is int and scan["day"] <= as_of:
            selected = scan
    if selected is None:
        last = _field(deployment, "last_scan_day")
        if type(last) is int and last <= as_of:
            selected = {"day": last, "packages": _field(deployment, "packages", ())}
    if selected is None:
        return (), None
    packages = tuple(sorted((dict(item) for item in (selected.get("packages", ()) or ()) if isinstance(item, Mapping)), key=lambda item: (_field(item, "ecosystem", "plain"), _field(item, "package", ""))))
    return packages, selected["day"]


def deployment_last_scan_day(deployment: Any) -> int | None:
    """Highest scan day, independent of which scan is selected for a read."""
    days = [scan.get("day") for scan in _scan_records(deployment) if type(scan.get("day")) is int]
    value = _field(deployment, "last_scan_day")
    if type(value) is int:
        days.append(value)
    return max(days) if days else None


def record_scan(deployment: Mapping[str, Any], day: int, packages: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Append a scan and update the current runtime only when it is newest."""
    if type(day) is not int or day < 0:
        raise ValueError("invalid scan day")
    result = dict(deployment)
    scans = [dict(item) for item in _scan_records(deployment)]
    scan = {"day": day, "packages": [dict(item) for item in packages]}
    scans.append(scan)
    scans.sort(key=lambda item: item["day"])
    result["scans"] = scans
    newest = deployment_last_scan_day(deployment)
    if newest is None or day >= newest:
        result["packages"] = scan["packages"]
        result["last_scan_day"] = day
    else:
        result["last_scan_day"] = newest
    return result


def known_event_prefix(events: Sequence[Any], known: int) -> tuple[Any, ...]:
    """Return requests accepted before the first request whose day exceeds known."""
    if type(known) is not int or known < 0:
        raise ValueError("invalid known day")
    result: list[Any] = []
    for event in events:
        day = _field(event, "day")
        if type(day) is int and day > known:
            break
        result.append(event)
    return tuple(result)


def deployment_as_of(deployment: Any, as_of: int) -> dict[str, Any]:
    if type(as_of) is not int or as_of < 0:
        raise ValueError("invalid as_of")
    criticality, windows = deployment_settings_on_day(deployment, as_of)
    packages, scan_day = deployment_packages_as_of(deployment, as_of)
    result = {"deployment_id": _field(deployment, "deployment_id"),
              "team_id": _field(deployment, "team_id"),
              "criticality": criticality, "windows": list(windows),
              "packages": list(packages), "last_scan_day": scan_day}
    return result


def reconstruct_deployment_as_of(deployment: Any, as_of: int) -> dict[str, Any]:
    return deployment_as_of(deployment, as_of)


def _freeze_intervals(deployment: Any) -> Iterable[Any]:
    return _field(deployment, "freezes", _field(deployment, "freeze_intervals", ())) or ()


def is_frozen(freezes: Iterable[Any], day: int) -> bool:
    for interval in freezes:
        start = _field(interval, "from", _field(interval, "from_day", _field(interval, "start")))
        end = _field(interval, "until", _field(interval, "until_day", _field(interval, "end")))
        if type(start) is int and type(end) is int and start <= day <= end:
            return True
    return False


def deployment_frozen(deployment: Any, day: int) -> bool:
    return is_frozen(_freeze_intervals(deployment), day)


@dataclass(frozen=True)
class Exposure:
    deployment_id: str
    advisory_id: str
    package: str
    version: str
    opened_day: int
    fix_by: int
    closed_day: int | None = None
    ecosystem: str = "plain"
    via: tuple[str, ...] = ()
    accepted_until: int | None = None
    history: tuple[Mapping[str, Any], ...] = ()

    @property
    def key(self) -> ExposureKey:
        return self.deployment_id, self.advisory_id

    def as_dict(self, *, day: int, advisory: Any, acceptances: Any = None) -> dict[str, Any]:
        state = advisory_state_on_day(advisory, day)
        exploited_day = exploited_day_on_day(advisory, day)
        fix_by = fix_by_for(_field(state, "severity", 0), self.opened_day)
        accepted_until = accepted_until_for(advisory, self.deployment_id, self.advisory_id, day, acceptances)
        if accepted_until is None and self.accepted_until is not None and day <= self.accepted_until:
            accepted_until = self.accepted_until
        version, via = self.version, self.via
        for entry in self.history:
            if type(entry.get("day")) is int and entry["day"] <= day:
                version = entry.get("version", version)
                via = tuple(entry.get("via", via))
        return {"deployment_id": self.deployment_id, "advisory_id": self.advisory_id,
                "ecosystem": self.ecosystem, "package": self.package,
                "version": version, "via": list(via),
                "opened_day": self.opened_day, "fix_by": fix_by,
                "accepted_until": accepted_until,
                "exploited": exploited_day is not None and exploited_day <= day,
                "overdue": accepted_until is None and day > fix_by}


class ExposureTransition(NamedTuple):
    open_exposures: dict[ExposureKey, Exposure]
    closed_exposures: tuple[Exposure, ...]


def _exposure_from(value: Exposure | Mapping[str, Any]) -> Exposure:
    if isinstance(value, Exposure):
        return value
    required = ("deployment_id", "advisory_id", "package", "version", "opened_day", "fix_by")
    if any(name not in value for name in required):
        raise ValueError("invalid exposure")
    history = tuple(item for item in (value.get("history", ()) or ()) if isinstance(item, Mapping))
    return Exposure(str(value["deployment_id"]), str(value["advisory_id"]), str(value["package"]), value["version"], value["opened_day"], value["fix_by"], value.get("closed_day"), normalize_ecosystem(value.get("ecosystem", "plain")), tuple(value.get("via", ())), value.get("accepted_until"), history)


def transition_exposures(current: Mapping[ExposureKey, Exposure | Mapping[str, Any]] | Iterable[Exposure | Mapping[str, Any]], deployments: Mapping[str, Any] | Iterable[Any], advisories: Mapping[str, Any] | Iterable[Any], day: int, releases: Mapping[Any, Any] | Iterable[Any] | None = None) -> ExposureTransition:
    if type(day) is not int or day < 0:
        raise ValueError("invalid day")
    raw_deployments = dict(deployments) if isinstance(deployments, Mapping) else {str(_field(item, "deployment_id")): item for item in deployments}
    deployment_map = {
        deployment_id: deployment_as_of(item, day) if _scan_records(item) else item
        for deployment_id, item in raw_deployments.items()
    }
    package_cache = {deployment_id: _package_records(item) for deployment_id, item in deployment_map.items()}
    advisory_map = dict(advisories) if isinstance(advisories, Mapping) else {str(_field(item, "advisory_id")): item for item in advisories}
    advisory_cache = {
        advisory_id: (
            advisory,
            advisory_state_on_day(advisory, day),
            _advisory_ecosystem(advisory),
        )
        for advisory_id, advisory in advisory_map.items()
    }
    active_cache = {
        advisory_id: (
            type(state.get("published_day", state.get("day", 0))) is int
            and state.get("published_day", state.get("day", 0)) <= day
            and (state.get("withdrawn_day") is None or day < state["withdrawn_day"])
        )
        for advisory_id, (_, state, _) in advisory_cache.items()
    }
    ranges_cache = {
        advisory_id: _advisory_ranges(state, ecosystem)
        for advisory_id, (_, state, ecosystem) in advisory_cache.items()
    }
    values = current.values() if isinstance(current, Mapping) else current
    previous = {_exposure_from(item).key: _exposure_from(item) for item in values}
    open_exposures: dict[ExposureKey, Exposure] = {}
    closed: list[Exposure] = []
    via_cache: dict[str, dict[PackageKey, tuple[str, ...]]] = {}

    def via_for(deployment_id: str, deployment: Any, target: PackageKey) -> tuple[str, ...]:
        if deployment_id not in via_cache:
            via_cache[deployment_id] = _via_map(deployment, releases) if releases is not None else {}
        return via_cache[deployment_id].get(target, ())

    for key, exposure in previous.items():
        deployment = deployment_map.get(exposure.deployment_id)
        cached_advisory = advisory_cache.get(exposure.advisory_id)
        advisory = cached_advisory[0] if cached_advisory is not None else None
        state = cached_advisory[1] if cached_advisory is not None else None
        package_item = package_cache.get(exposure.deployment_id, {}).get((exposure.ecosystem, exposure.package)) if deployment is not None else None
        exposed = package_item is not None and state is not None and active_cache.get(exposure.advisory_id, False) and cached_advisory[2] == exposure.ecosystem and in_any_range(_package_version(package_item, exposure.ecosystem), ranges_cache[exposure.advisory_id], exposure.ecosystem)
        if exposed:
            via = exposure.via
            if releases is not None:
                via = via_for(exposure.deployment_id, deployment, (exposure.ecosystem, exposure.package))
            version = _package_version(package_item, exposure.ecosystem)
            history = exposure.history
            if version != exposure.version or via != exposure.via:
                history = history + ({"day": day, "version": version, "via": list(via)},)
            open_exposures[key] = replace(exposure, version=version, fix_by=fix_by_for(_field(state, "severity", 0), exposure.opened_day), via=via, accepted_until=accepted_until_for(state, exposure.deployment_id, exposure.advisory_id, day), history=history)
        else:
            closed.append(replace(exposure, closed_day=day))
    for deployment_id, deployment in deployment_map.items():
        packages = package_cache[deployment_id]
        for advisory_id, advisory in advisory_map.items():
            _, state, eco = advisory_cache[advisory_id]
            package = _field(advisory, "package")
            item = packages.get((eco, package))
            key = (str(deployment_id), str(advisory_id))
            if key in open_exposures or item is None:
                continue
            if not active_cache[advisory_id]:
                continue
            version = _package_version(item, eco)
            if in_any_range(version, ranges_cache[advisory_id], eco):
                via = () if releases is None else via_for(str(deployment_id), deployment, (eco, package))
                open_exposures[key] = Exposure(str(deployment_id), str(advisory_id), str(package), version, day, fix_by_for(_field(state, "severity", 0), day), ecosystem=eco, via=via, accepted_until=accepted_until_for(state, str(deployment_id), str(advisory_id), day), history=({"day": day, "version": version, "via": list(via)},))
    return ExposureTransition(open_exposures, tuple(sorted(closed, key=lambda x: x.key)))


def exposure_weight(exposure: Exposure | Mapping[str, Any], deployment: Any, advisory: Any, day: int, acceptances: Any = None) -> int:
    item = _exposure_from(exposure)
    if exposure_accepted(item, advisory, day, acceptances):
        return 0
    criticality, _ = deployment_settings_on_day(deployment, day)
    state = advisory_state_on_day(advisory, day)
    factor = 10 if exploited_day_on_day(advisory, day) is not None else 1
    fix_by = fix_by_for(_field(state, "severity", 0), item.opened_day)
    if day > fix_by:
        factor *= 5
    return criticality * _field(state, "severity") * factor


def exposure_record(exposure: Exposure | Mapping[str, Any], advisory: Any, day: int, deployment: Any | None = None, releases: Mapping[Any, Any] | Iterable[Any] | None = None, acceptances: Any = None) -> dict[str, Any]:
    item = _exposure_from(exposure)
    if deployment is not None and releases is not None:
        item = replace(item, via=tuple(exposure_via(item, deployment, releases)))
    return item.as_dict(day=day, advisory=advisory, acceptances=acceptances)


def exposures_as_of(exposures: Mapping[Any, Any] | Iterable[Any], as_of: int, deployments: Mapping[str, Any] | None = None, releases: Mapping[Any, Any] | Iterable[Any] | None = None, advisories: Mapping[str, Any] | None = None, acceptances: Any = None) -> tuple[Exposure, ...]:
    """Filter exposure history to those open at the end of ``as_of``."""
    if type(as_of) is not int or as_of < 0:
        raise ValueError("invalid as_of")
    raw_values = exposures.values() if isinstance(exposures, Mapping) else exposures
    result: list[Exposure] = []
    for raw in raw_values:
        item = _exposure_from(raw)
        if item.opened_day > as_of or item.closed_day is not None and item.closed_day <= as_of:
            continue
        history = _field(raw, "history", ()) or ()
        chosen = None
        for entry in history:
            if isinstance(entry, Mapping) and type(entry.get("day")) is int and entry["day"] <= as_of:
                chosen = entry
        if chosen is not None:
            item = replace(item, version=chosen.get("version", item.version), via=tuple(chosen.get("via", item.via)))
        if advisories is not None and item.advisory_id in advisories:
            state = advisory_state_on_day(advisories[item.advisory_id], as_of)
            item = replace(item, fix_by=fix_by_for(_field(state, "severity", 0), item.opened_day), accepted_until=accepted_until_for(state, item.deployment_id, item.advisory_id, as_of, acceptances))
        if deployments is not None and releases is not None:
            deployment = deployments.get(item.deployment_id)
            if deployment is not None:
                item = replace(item, via=tuple(exposure_via(item, deployment, releases)))
        result.append(item)
    return tuple(sorted(result, key=lambda value: (value.deployment_id, value.advisory_id)))


def reconstruct_exposures_as_of(exposures: Mapping[Any, Any] | Iterable[Any], as_of: int, deployments: Mapping[str, Any] | None = None, releases: Mapping[Any, Any] | Iterable[Any] | None = None, advisories: Mapping[str, Any] | None = None, acceptances: Any = None) -> tuple[Exposure, ...]:
    return exposures_as_of(exposures, as_of, deployments, releases, advisories, acceptances)


def replay_exposures(deployments: Mapping[str, Any] | Iterable[Any], advisories: Mapping[str, Any] | Iterable[Any], releases: Mapping[Any, Any] | Iterable[Any], as_of: int, *, event_days: Iterable[int] | None = None) -> tuple[Exposure, ...]:
    """Replay scan/advisory/release moments to reconstruct open exposures."""
    if type(as_of) is not int or as_of < 0:
        raise ValueError("invalid as_of")
    deployment_map = dict(deployments) if isinstance(deployments, Mapping) else {str(_field(item, "deployment_id")): item for item in deployments}
    advisory_map = dict(advisories) if isinstance(advisories, Mapping) else {str(_field(item, "advisory_id")): item for item in advisories}
    event_day_values = None if event_days is None else tuple(event_days)
    release_values = tuple(releases.values()) if isinstance(releases, Mapping) else releases
    cacheable = isinstance(releases, Mapping) or isinstance(releases, (tuple, list))
    cache_key = None
    if cacheable:
        cache_key = repr((deployment_map, advisory_map, release_values, as_of, event_day_values))
        with _REPLAY_CACHE_LOCK:
            cached = _REPLAY_CACHE.get(cache_key)
            if cached is not None:
                _REPLAY_CACHE.move_to_end(cache_key)
                return tuple(replace(item, history=tuple(deepcopy(entry) for entry in item.history)) for item in cached)
    days: set[int] = {0}
    if event_day_values is not None:
        days.update(value for value in event_day_values if type(value) is int and 0 <= value <= as_of)
    for deployment in deployment_map.values():
        days.update(scan["day"] for scan in _scan_records(deployment) if type(scan.get("day")) is int and 0 <= scan["day"] <= as_of)
    for advisory in advisory_map.values():
        published = _field(advisory, "published_day", _field(advisory, "day", 0))
        if type(published) is int and 0 <= published <= as_of:
            days.add(published)
        days.update(item["day"] for item in _revision_records(advisory) if 0 <= item["day"] <= as_of)
        for item in _field(advisory, "withdrawals", ()) or ():
            value = _field(item, "day", item if type(item) is int else None)
            if type(value) is int and 0 <= value <= as_of:
                days.add(value)
    for release in release_values or ():
        values = release if isinstance(release, (list, tuple)) else (release,)
        for item in values:
            value = _field(item, "day")
            if type(value) is int and 0 <= value <= as_of:
                days.add(value)
    release_table = _release_table(releases)
    current: dict[ExposureKey, Exposure] = {}
    for day in sorted(days):
        transition = transition_exposures(current, deployment_map, advisory_map, day, release_table)
        current = transition.open_exposures
    result = tuple(sorted(current.values(), key=lambda item: item.key))
    if cache_key is not None:
        with _REPLAY_CACHE_LOCK:
            _REPLAY_CACHE[cache_key] = result
            _REPLAY_CACHE.move_to_end(cache_key)
            while len(_REPLAY_CACHE) > _REPLAY_CACHE_LIMIT:
                _REPLAY_CACHE.popitem(last=False)
    return tuple(replace(item, history=tuple(deepcopy(entry) for entry in item.history)) for item in result)


def _exposure_items(exposures: Mapping[Any, Any] | Iterable[Any]) -> list[Exposure]:
    values = exposures.values() if isinstance(exposures, Mapping) else exposures
    return [_exposure_from(item) for item in values]


def summarize_exposures(exposures: Mapping[Any, Any] | Iterable[Any], deployments: Mapping[str, Any], advisories: Mapping[str, Any], day: int, acceptances: Any = None) -> dict[str, int]:
    items = _exposure_items(exposures)
    overdue = sum(not exposure_accepted(item, advisories.get(item.advisory_id), day, acceptances) and day > fix_by_for(_field(advisory_state_on_day(advisories[item.advisory_id], day), "severity", 0), item.opened_day) for item in items if item.advisory_id in advisories)
    exploited = sum(exploited_day_on_day(advisories[item.advisory_id], day) is not None for item in items if item.advisory_id in advisories)
    risk = sum(exposure_weight(item, deployments[item.deployment_id], advisories[item.advisory_id], day, acceptances) for item in items if item.deployment_id in deployments and item.advisory_id in advisories)
    return {"day": day, "open_exposures": len(items), "overdue": overdue, "exploited_open": exploited, "risk": risk}


@dataclass(frozen=True)
class ReleaseCandidate:
    ecosystem: str
    package: str
    version: str
    parsed: Any
    yanked: bool = False
    requires: tuple[Requirement, ...] = ()


def _yanked_for(yanked: Any, eco: str, package: str, version: str, parsed: Any) -> bool:
    if yanked is None:
        return False
    if callable(yanked):
        return bool(yanked(eco, package, version))
    if isinstance(yanked, Mapping):
        exact = (eco, package, version)
        if exact in yanked:
            return bool(yanked[exact])
        values = yanked.get((eco, package), yanked.get(package, ()))
    else:
        values = yanked
    if isinstance(values, bool):
        return values
    for item in (values or ()):
        if isinstance(item, tuple) and len(item) == 3:
            if item[0] == eco and item[1] == package and (item[2] == version or equivalent_versions(item[2], parsed, eco)):
                return True
        elif item == version or (isinstance(item, str) and equivalent_versions(item, parsed, eco)):
            return True
    return False


def _release_table(releases: Mapping[Any, Any] | Iterable[Any], yanked: Any = None) -> dict[PackageKey, tuple[ReleaseCandidate, ...]]:
    if isinstance(releases, Mapping) and all(
        isinstance(key, tuple) and len(key) == 2 and
        isinstance(values, (tuple, list)) and
        all(isinstance(item, ReleaseCandidate) for item in values)
        for key, values in releases.items()
    ):
        return {key: tuple(values) for key, values in releases.items()}
    source: list[tuple[str, str, Any]] = []
    if isinstance(releases, Mapping):
        for key, values in releases.items():
            key_eco, key_pkg = (key if isinstance(key, tuple) and len(key) == 2 else ("plain", str(key)))
            values = [values] if isinstance(values, str) or isinstance(values, Mapping) else (values or ())
            for item in values:
                source.append((normalize_ecosystem(_field(item, "ecosystem", key_eco)), str(_field(item, "package", key_pkg)), item))
    else:
        for item in releases:
            source.append((normalize_ecosystem(_field(item, "ecosystem", "plain")), str(_field(item, "package")), item))
    grouped: dict[PackageKey, list[ReleaseCandidate]] = {}
    for eco, package, item in source:
        version = item if isinstance(item, str) else _field(item, "version")
        if not isinstance(version, str):
            continue
        parsed = parse_version(version, eco)
        yank = bool(_field(item, "yanked", False)) if not isinstance(item, str) else False
        yank = yank or _yanked_for(yanked, eco, package, version, parsed)
        requires = () if isinstance(item, str) else release_requires(item, eco)
        grouped.setdefault((eco, package), []).append(ReleaseCandidate(eco, package, version, parsed, yank, requires))
    def compare(a: ReleaseCandidate, b: ReleaseCandidate) -> int:
        return compare_versions(a.parsed, b.parsed, a.ecosystem) or _cmp_int((a.version > b.version) - (a.version < b.version), 0)
    return {key: tuple(sorted(values, key=cmp_to_key(compare))) for key, values in grouped.items()}


def _release_for(item: Any, table: Mapping[PackageKey, tuple[ReleaseCandidate, ...]], cache: dict[tuple[PackageKey, str], ReleaseCandidate | None] | None = None) -> ReleaseCandidate | None:
    eco, package = _record_package_key(item)
    version = _field(item, "version")
    cache_key = ((eco, package), str(version))
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    result = None
    for candidate in table.get((eco, package), ()):
        if candidate.version == version or equivalent_versions(candidate.parsed, version, eco):
            result = candidate
            break
    if cache is not None:
        cache[cache_key] = result
    return result


def dependency_graph(deployment: Any, releases: Mapping[Any, Any] | Iterable[Any]) -> dict[PackageKey, tuple[PackageKey, ...]]:
    """Return installed-package edges from requiring package to dependency."""
    table = _release_table(releases)
    result: dict[PackageKey, tuple[PackageKey, ...]] = {}
    installed = _package_records(deployment)
    for key, item in installed.items():
        candidate = _release_for(item, table)
        result[key] = tuple((requirement.ecosystem, requirement.package)
                            for requirement in (candidate.requires if candidate else ())
                            if (requirement.ecosystem, requirement.package) in installed)
    return result


def _resulting_packages(deployment: Any, upgrades: Iterable[PlanUpgrade] = ()) -> dict[PackageKey, dict[str, Any]]:
    result: dict[PackageKey, dict[str, Any]] = {}
    for key, item in _package_records(deployment).items():
        if isinstance(item, Mapping):
            result[key] = dict(item)
        else:
            result[key] = {"ecosystem": key[0], "package": key[1], "version": _field(item, "version")}
    for upgrade in upgrades:
        key = (normalize_ecosystem(upgrade.ecosystem), upgrade.package)
        if key in result:
            result[key]["version"] = upgrade.version
    return result


def requirements_hold(deployment: Any, releases: Mapping[Any, Any] | Iterable[Any], upgrades: Iterable[PlanUpgrade] = ()) -> bool:
    """Whether all installed release requirements hold after simultaneous upgrades."""
    table = _release_table(releases)
    installed = _resulting_packages(deployment, upgrades)
    for item in installed.values():
        candidate = _release_for(item, table)
        if candidate is None:
            continue
        for requirement in candidate.requires:
            dependency = installed.get((requirement.ecosystem, requirement.package))
            if dependency is None or not requirement.range.contains(_field(dependency, "version")):
                return False
    return True


def requirements_hold_for(deployment: Any, releases: Mapping[Any, Any] | Iterable[Any], upgrades: Iterable[PlanUpgrade] = ()) -> bool:
    """Alias with a descriptive name for integrators."""
    return requirements_hold(deployment, releases, upgrades)


def _top_level_package_keys(deployment: Any, releases: Mapping[Any, Any] | Iterable[Any]) -> tuple[PackageKey, ...]:
    installed = _package_records(deployment)
    graph = dependency_graph(deployment, releases)
    required: set[PackageKey] = {dependency for dependencies in graph.values() for dependency in dependencies}
    return tuple(sorted((key for key in installed if key not in required), key=lambda key: (key[0], key[1])))


def _via_map(deployment: Any, releases: Mapping[Any, Any] | Iterable[Any]) -> dict[PackageKey, tuple[str, ...]]:
    """Compute all installed-target via paths from one dependency graph."""
    installed = _package_records(deployment)
    graph = dependency_graph(deployment, releases)
    required = {dependency for dependencies in graph.values() for dependency in dependencies}
    roots = tuple(sorted((key for key in installed if key not in required), key=lambda key: (key[0], key[1])))
    reached: dict[PackageKey, list[str]] = {}
    for root in roots:
        stack = [root]
        seen: set[PackageKey] = set()
        while stack:
            key = stack.pop()
            if key in seen:
                continue
            seen.add(key)
            reached.setdefault(key, []).append(root[1])
            stack.extend(graph.get(key, ()))
    return {key: tuple(dict.fromkeys(names)) for key, names in reached.items()}


def top_level_packages(deployment: Any, releases: Mapping[Any, Any] | Iterable[Any]) -> tuple[str, ...]:
    return tuple(sorted({package for _, package in _top_level_package_keys(deployment, releases)}))


def exposure_via(exposure: Exposure | Mapping[str, Any], deployment: Any, releases: Mapping[Any, Any] | Iterable[Any], upgrades: Iterable[PlanUpgrade] = ()) -> tuple[str, ...]:
    """List top-level package names that reach an exposure's package."""
    item = _exposure_from(exposure)
    if upgrades:
        effective = dict(deployment) if isinstance(deployment, Mapping) else deployment
        if isinstance(effective, Mapping):
            effective = dict(effective)
            effective["packages"] = list(_resulting_packages(deployment, upgrades).values())
    else:
        effective = deployment
    target = (item.ecosystem, item.package)
    return _via_map(effective, releases).get(target, ())


def via_for_exposure(exposure: Exposure | Mapping[str, Any], deployment: Any, releases: Mapping[Any, Any] | Iterable[Any], upgrades: Iterable[PlanUpgrade] = ()) -> tuple[str, ...]:
    return exposure_via(exposure, deployment, releases, upgrades)


def select_release_candidate(package: str, current_version: str, advisory: Any, releases: Mapping[Any, Any] | Iterable[Any], ecosystem: str | None = None, *, yanked: Any = None) -> str | None:
    eco = normalize_ecosystem(ecosystem if ecosystem is not None else _advisory_ecosystem(advisory))
    current = parse_version(current_version, eco)
    ranges = _advisory_ranges(advisory, eco)
    for candidate in _release_table(releases, yanked).get((eco, package), ()):
        if candidate.yanked or compare_versions(candidate.parsed, current, eco) <= 0:
            continue
        if not any(item.contains(candidate.parsed) for item in ranges):
            return candidate.version
    return None


def _frozen_arg(frozen: Any, deployment_id: str, deployment: Any, day: int) -> bool:
    if frozen is None:
        return deployment_frozen(deployment, day)
    if callable(frozen):
        return bool(frozen(deployment_id, day))
    if isinstance(frozen, Mapping):
        value = frozen.get(deployment_id, False)
        if isinstance(value, bool):
            return value
        return is_frozen(value or (), day)
    return deployment_frozen(deployment, day)


def rank_plan_candidates(exposures: Mapping[Any, Any] | Iterable[Any], deployments: Mapping[str, Any], advisories: Mapping[str, Any], releases: Mapping[Any, Any] | Iterable[Any], day: int, *, yanked: Any = None, frozen: Any = None, acceptances: Any = None) -> tuple["PlanUpgrade", ...]:
    table = _release_table(releases, yanked)
    settings = {key: deployment_settings_on_day(value, day) for key, value in deployments.items()}
    advisory_states = {key: advisory_state_on_day(value, day) for key, value in advisories.items()}
    advisory_active = {key: advisory_is_active(value, day) for key, value in advisories.items()}
    advisory_exploited = {key: exploited_day_on_day(value, day) is not None for key, value in advisories.items()}
    acceptance_cache: dict[tuple[str, str], int | None] = {}
    ranked: list[tuple[int, str, str, PlanUpgrade]] = []
    for exposure in _exposure_items(exposures):
        deployment = deployments.get(exposure.deployment_id)
        advisory = advisories.get(exposure.advisory_id)
        if deployment is None or advisory is None or _advisory_ecosystem(advisory) != exposure.ecosystem:
            continue
        if not advisory_active.get(exposure.advisory_id, False):
            continue
        acceptance_key = (exposure.deployment_id, exposure.advisory_id)
        if acceptance_key not in acceptance_cache:
            acceptance_cache[acceptance_key] = accepted_until_for(advisory, *acceptance_key, day, acceptances)
        if acceptance_cache[acceptance_key] is not None or exposure.accepted_until is not None and day <= exposure.accepted_until:
            continue
        criticality, windows = settings[exposure.deployment_id]
        if day % 7 not in windows or _frozen_arg(frozen, exposure.deployment_id, deployment, day):
            continue
        item = _package_records(deployment).get((exposure.ecosystem, exposure.package))
        if item is None:
            continue
        current = parse_version(_package_version(item, exposure.ecosystem), exposure.ecosystem)
        state = advisory_states[exposure.advisory_id]
        ranges = _advisory_ranges(state, exposure.ecosystem)
        candidate = next((r for r in table.get((exposure.ecosystem, exposure.package), ()) if not r.yanked and compare_versions(r.parsed, current, exposure.ecosystem) > 0 and not any(x.contains(r.parsed) for x in ranges)), None)
        if candidate is None:
            continue
        weight = criticality * _field(state, "severity", 0)
        if advisory_exploited.get(exposure.advisory_id, False):
            weight *= 10
        if day > fix_by_for(_field(state, "severity", 0), exposure.opened_day):
            weight *= 5
        ranked.append((-weight, exposure.deployment_id, exposure.advisory_id, PlanUpgrade(exposure.deployment_id, exposure.package, candidate.version, exposure.advisory_id, exposure.ecosystem)))
    ranked.sort(key=lambda x: (x[0], x[1], x[2]))
    return tuple(x[3] for x in ranked)


@dataclass(frozen=True)
class PlanUpgrade:
    deployment_id: str
    package: str
    version: str
    advisory_id: str | None = None
    ecosystem: str = "plain"

    def as_dict(self) -> dict[str, str]:
        return {"deployment_id": self.deployment_id, "ecosystem": self.ecosystem, "package": self.package, "version": self.version}


def _changed_requirements_hold(deployment: Any, upgrades: Iterable[PlanUpgrade], releases: Mapping[Any, Any] | Iterable[Any], release_cache: dict[tuple[PackageKey, str], ReleaseCandidate | None] | None = None) -> bool:
    """Check only requirements touched by a simultaneous upgrade set.

    Stage 3 constrains requirements of upgraded packages and requirements on an
    upgraded package.  A deployment can already contain an unrelated broken
    requirement (for example after a late scan); that must not prevent a safe
    upgrade of another package from being planned.
    """
    upgrades = tuple(upgrades)
    changed = {(normalize_ecosystem(item.ecosystem), item.package) for item in upgrades}
    if not changed:
        return True
    if isinstance(releases, Mapping) and all(
        isinstance(key, tuple) and len(key) == 2 and
        all(hasattr(candidate, "parsed") and hasattr(candidate, "requires") for candidate in (values or ()))
        for key, values in releases.items()
    ):
        table = releases
    else:
        table = _release_table(releases)
    installed = _resulting_packages(deployment, upgrades)
    for key, item in installed.items():
        candidate = _release_for(item, table, release_cache)
        if candidate is None:
            continue
        for requirement in candidate.requires:
            dependency_key = (requirement.ecosystem, requirement.package)
            if key not in changed and dependency_key not in changed:
                continue
            dependency = installed.get(dependency_key)
            if dependency is None or not requirement.range.contains(_field(dependency, "version")):
                return False
    return True


def upgrade_set_allowed(deployment: Any, upgrades: Iterable[PlanUpgrade], releases: Mapping[Any, Any] | Iterable[Any]) -> bool:
    """Validate one simultaneous set under the Stage 3 dependency rule."""
    return _upgrade_set_allowed_with_table(deployment, upgrades, _release_table(releases))


def _upgrade_set_allowed_with_table(deployment: Any, upgrades: Iterable[PlanUpgrade], table: Mapping[PackageKey, tuple[ReleaseCandidate, ...]], release_cache: dict[tuple[PackageKey, str], ReleaseCandidate | None] | None = None) -> bool:
    """Validate a set using an already-normalized release table."""
    upgrades = tuple(upgrades)
    installed = _package_records(deployment)
    seen: set[PackageKey] = set()
    for upgrade in upgrades:
        key = (normalize_ecosystem(upgrade.ecosystem), upgrade.package)
        if key in seen or key not in installed:
            return False
        seen.add(key)
        current = _package_version(installed[key], key[0])
        if compare_versions(upgrade.version, current, key[0]) <= 0:
            return False
    return _changed_requirements_hold(deployment, upgrades, table, release_cache)


def _release_candidates_for(key: PackageKey, current: str, table: Mapping[PackageKey, tuple[ReleaseCandidate, ...]], predicate: Any = None) -> Iterable[ReleaseCandidate]:
    for candidate in table.get(key, ()):
        if candidate.yanked or compare_versions(candidate.parsed, current, key[0]) <= 0:
            continue
        if predicate is None or predicate(candidate):
            yield candidate


def _dependency_closure(deployment: Any, initial: Iterable[PlanUpgrade], table: Mapping[PackageKey, tuple[ReleaseCandidate, ...]], release_cache: dict[tuple[PackageKey, str], ReleaseCandidate | None] | None = None) -> tuple[PlanUpgrade, ...] | None:
    """Greedily add the oldest installed-package upgrades needed by a set."""
    installed = _package_records(deployment)
    result: dict[PackageKey, PlanUpgrade] = {(u.ecosystem, u.package): u for u in initial}
    if any(key not in installed for key in result):
        return None
    for _ in range(len(installed) * 3 + 1):
        changed = False
        effective = _resulting_packages(deployment, result.values())
        candidates: dict[PackageKey, ReleaseCandidate] = {}
        for key, item in effective.items():
            selected = _release_for(item, table, release_cache)
            if selected is not None:
                candidates[key] = selected
        # Requirements of every selected release must hold.
        # Only requirements of packages being upgraded are forced directly;
        # unchanged requiring packages are handled by the reverse-dependency
        # pass below, which may upgrade those packages instead.
        for key in tuple(result):
            release = candidates.get(key)
            if release is None:
                continue
            for requirement in release.requires:
                dependency_key = (requirement.ecosystem, requirement.package)
                dependency = effective.get(dependency_key)
                if dependency is None:
                    return None
                if requirement.range.contains(_field(dependency, "version")):
                    continue
                current = _field(installed[dependency_key], "version")
                options = tuple(_release_candidates_for(
                    dependency_key, current, table,
                    lambda item, req=requirement: req.range.contains(item.version)))
                # Prefer the oldest candidate whose *other* requirements hold
                # against the current deployment.  A merely edge-compatible
                # candidate can be a dead end (for example lib003 1.0.8 also
                # requires an older lib001), while a later release can close
                # the same dependency without another repair.  Keep the first
                # edge-compatible option as a fallback when another dependency
                # is itself expected to be upgraded by the next closure walk.
                replacement = next((item for item in options if all(
                    (effective.get((req.ecosystem, req.package)) is None or
                     req.range.contains(_field(effective[(req.ecosystem, req.package)], "version")))
                    for req in item.requires)), None)
                if replacement is None and options:
                    replacement = options[0]
                if replacement is None:
                    return None
                upgrade = PlanUpgrade(_field(deployment, "deployment_id"), dependency_key[1], replacement.version, ecosystem=dependency_key[0])
                if result.get(dependency_key) != upgrade:
                    result[dependency_key] = upgrade
                    changed = True
        # Requirements on an upgraded package may force a requiring package up.
        effective = _resulting_packages(deployment, result.values())
        for requiring_key, item in tuple(effective.items()):
            release = _release_for(item, table, release_cache)
            if release is None:
                continue
            bad_requirements = [req for req in release.requires if (req.ecosystem, req.package) in result and not req.range.contains(_field(effective[(req.ecosystem, req.package)], "version"))]
            if not bad_requirements:
                continue
            current = _field(installed[requiring_key], "version")
            def compatible(candidate: ReleaseCandidate) -> bool:
                return all(req.range.contains(_field(effective[(req.ecosystem, req.package)], "version")) for req in candidate.requires if (req.ecosystem, req.package) in effective and (req.ecosystem, req.package) in result) and all(any(r.package == req.package and r.range.contains(_field(effective[(req.ecosystem, req.package)], "version")) for r in candidate.requires) for req in bad_requirements)
            options = tuple(_release_candidates_for(requiring_key, current, table, compatible))
            replacement = next((item for item in options if all(
                (effective.get((req.ecosystem, req.package)) is None or
                 req.range.contains(_field(effective[(req.ecosystem, req.package)], "version")))
                for req in item.requires)), None)
            if replacement is None and options:
                replacement = options[0]
            if replacement is None:
                return None
            upgrade = PlanUpgrade(_field(deployment, "deployment_id"), requiring_key[1], replacement.version, ecosystem=requiring_key[0])
            if result.get(requiring_key) != upgrade:
                result[requiring_key] = upgrade
                changed = True
        if not changed:
            break
    output = tuple(sorted(result.values(), key=lambda u: (u.deployment_id, u.ecosystem, u.package, u.version)))
    if not _changed_requirements_hold(deployment, output, table, release_cache):
        return None
    return output


def _allowed_upgrade_sets_for_exposure_table(exposure: Exposure | Mapping[str, Any], deployment: Any, advisory: Any, table: Mapping[PackageKey, tuple[ReleaseCandidate, ...]], existing: Iterable[PlanUpgrade] = (), release_cache: dict[tuple[PackageKey, str], ReleaseCandidate | None] | None = None) -> tuple[tuple[PlanUpgrade, ...], ...]:
    item = _exposure_from(exposure)
    installed = _package_records(deployment)
    key = (item.ecosystem, item.package)
    package = installed.get(key)
    if package is None:
        return ()
    current = _package_version(package, item.ecosystem)
    ranges = _advisory_ranges(advisory, item.ecosystem)
    sets: list[tuple[PlanUpgrade, ...]] = []
    for candidate in table.get(key, ()):
        if candidate.yanked or compare_versions(candidate.parsed, current, item.ecosystem) <= 0 or any(r.contains(candidate.parsed) for r in ranges):
            continue
        target = PlanUpgrade(_field(deployment, "deployment_id"), item.package, candidate.version, item.advisory_id, item.ecosystem)
        closure = _dependency_closure(deployment, tuple(existing) + (target,), table, release_cache)
        # _dependency_closure already validates the complete changed-requirement
        # boundary.  Its result is built from unique, strictly newer candidates,
        # so re-running upgrade_set_allowed here only repeats the full closure
        # scan for every candidate.
        if closure is not None:
            sets.append(closure)
    return tuple(sets)


def allowed_upgrade_sets_for_exposure(exposure: Exposure | Mapping[str, Any], deployment: Any, advisory: Any, releases: Mapping[Any, Any] | Iterable[Any], existing: Iterable[PlanUpgrade] = (), *, yanked: Any = None) -> tuple[tuple[PlanUpgrade, ...], ...]:
    """Return dependency-safe sets, oldest closing targets first."""
    return _allowed_upgrade_sets_for_exposure_table(
        exposure, deployment, advisory, _release_table(releases, yanked), existing
    )


def allowed_upgrade_set_for_exposure(exposure: Exposure | Mapping[str, Any], deployment: Any, advisory: Any, releases: Mapping[Any, Any] | Iterable[Any], existing: Iterable[PlanUpgrade] = (), *, yanked: Any = None) -> tuple[PlanUpgrade, ...] | None:
    sets = allowed_upgrade_sets_for_exposure(exposure, deployment, advisory, releases, existing, yanked=yanked)
    return sets[0] if sets else None


def upgrade_slot_key(upgrade: PlanUpgrade) -> tuple[Any, ...]:
    if upgrade.ecosystem == "plain":
        return ("plain", upgrade.deployment_id, upgrade.package)
    parsed = parse_version(upgrade.version, upgrade.ecosystem)
    if upgrade.ecosystem == "crane":
        epoch, upstream, revision = parsed.data
        def canonical(value: str) -> tuple[Any, ...]:
            return tuple(int(item) if item and item[0].isdigit() else item for item in _CRANE_RUN.findall(value))
        semantic = (epoch, canonical(upstream), canonical(revision or "0"))
    elif upgrade.ecosystem == "wren":
        base, prerelease = parsed.data
        semantic = (base, prerelease)
    else:
        semantic = parsed.data
    return (upgrade.ecosystem, upgrade.package, semantic)


def plan_slot_count(upgrades: Iterable[PlanUpgrade]) -> int:
    return len({upgrade_slot_key(item) for item in upgrades})


def build_plan(slots: int, exposures: Mapping[Any, Any] | Iterable[Any], deployments: Mapping[str, Any], advisories: Mapping[str, Any], releases: Mapping[Any, Any] | Iterable[Any], day: int, *, yanked: Any = None, frozen: Any = None, acceptances: Any = None) -> tuple[PlanUpgrade, ...]:
    if type(slots) is not int or not 0 <= slots <= 1000:
        raise ValueError("slots must be between 0 and 1000")
    selected: list[PlanUpgrade] = []
    used_pairs: set[tuple[str, str, str]] = set()
    used_slots: set[tuple[Any, ...]] = set()
    exposure_map = {(item.deployment_id, item.advisory_id): item for item in _exposure_items(exposures)}
    table = _release_table(releases, yanked)
    set_cache: dict[tuple[Any, ...], tuple[tuple[PlanUpgrade, ...], ...]] = {}
    release_cache: dict[tuple[PackageKey, str], ReleaseCandidate | None] = {}
    ranked = rank_plan_candidates(exposures, deployments, advisories, releases, day, yanked=yanked, frozen=frozen, acceptances=acceptances)

    def allowed_sets(exposure: Exposure, deployment: Any, advisory: Any, existing: Iterable[PlanUpgrade]) -> tuple[tuple[PlanUpgrade, ...], ...]:
        existing_key = tuple(sorted((item.ecosystem, item.package, item.version) for item in existing))
        key = (exposure.deployment_id, exposure.advisory_id, existing_key)
        if key not in set_cache:
            set_cache[key] = _allowed_upgrade_sets_for_exposure_table(exposure, deployment, advisory, table, existing, release_cache)
        return set_cache[key]

    def try_add(candidate: PlanUpgrade, sets: Iterable[tuple[PlanUpgrade, ...]]) -> bool:
        for complete in sets:
            proposed = list(selected)
            changed = False
            valid = True
            for upgrade in complete:
                key = (upgrade.deployment_id, upgrade.ecosystem, upgrade.package)
                previous_index = next((index for index, item in enumerate(proposed)
                                       if (item.deployment_id, item.ecosystem, item.package) == key), None)
                if previous_index is None:
                    proposed.append(upgrade)
                    changed = True
                    continue
                previous = proposed[previous_index]
                if compare_versions(upgrade.version, previous.version, upgrade.ecosystem) < 0:
                    valid = False
                    break
                if upgrade.version != previous.version:
                    proposed[previous_index] = upgrade
                    changed = True
            if not valid or not changed:
                continue
            slot_keys = {upgrade_slot_key(upgrade) for upgrade in proposed}
            if len(slot_keys) > slots:
                continue
            selected[:] = proposed
            used_pairs.clear()
            used_pairs.update((upgrade.deployment_id, upgrade.ecosystem, upgrade.package) for upgrade in selected)
            used_slots.clear()
            used_slots.update(slot_keys)
            return True
        return False

    # Walk again after every addition.  A dependency-safe set can become
    # available only after an earlier deployment's upgrades are selected, and
    # Stage 4 requires the fewer-than-slots fallback to be reconsidered after
    # each such walk rather than only when the initial pass added nothing.
    while True:
        added_this_round = False
        for candidate in ranked:
            exposure = exposure_map.get((candidate.deployment_id, candidate.advisory_id))
            advisory = advisories.get(candidate.advisory_id)
            deployment = deployments.get(candidate.deployment_id)
            if exposure is None or advisory is None or deployment is None:
                continue
            existing = [upgrade for upgrade in selected if upgrade.deployment_id == candidate.deployment_id]
            sets = allowed_sets(exposure, deployment, advisory, existing)
            if try_add(candidate, sets):
                added_this_round = True
                break
        if added_this_round:
            continue

        # If the ranked walk cannot add anything, use the first exposure whose
        # allowed same-deployment set closes it, preferring fewer upgrades.
        fallback: tuple[int, int, PlanUpgrade, tuple[PlanUpgrade, ...]] | None = None
        for candidate in ranked:
            exposure = exposure_map.get((candidate.deployment_id, candidate.advisory_id))
            advisory = advisories.get(candidate.advisory_id)
            deployment = deployments.get(candidate.deployment_id)
            if exposure is None or advisory is None or deployment is None:
                continue
            existing = [upgrade for upgrade in selected if upgrade.deployment_id == candidate.deployment_id]
            for complete in allowed_sets(exposure, deployment, advisory, existing):
                additions = [upgrade for upgrade in complete if (upgrade.deployment_id, upgrade.ecosystem, upgrade.package) not in used_pairs]
                if not additions:
                    continue
                slot_keys = {upgrade_slot_key(upgrade) for upgrade in additions}
                if len(used_slots) + len(slot_keys - used_slots) > slots:
                    continue
                option = (len(additions), len(selected), candidate, complete)
                if fallback is None or option[:2] < fallback[:2]:
                    fallback = option
        if fallback is None or not try_add(fallback[2], (fallback[3],)):
            break
    return tuple(selected)


__all__ = [
    "ECOSYSTEMS", "Exposure", "ExposureKey", "ExposureTransition", "PackageKey", "ParsedVersion", "PlanUpgrade", "ReleaseCandidate", "Requirement", "Version", "VersionRange", "accepted_until_for", "acceptance_record", "advisory_is_active", "advisory_state_on_day", "allowed_upgrade_set_for_exposure", "allowed_upgrade_sets_for_exposure", "append_acceptance", "apply_advisory_amendment", "apply_advisory_withdrawal", "apply_deployment_change", "apply_exploit_flag", "build_plan", "compare_versions", "dependency_graph", "deployment_as_of", "deployment_frozen", "deployment_last_scan_day", "deployment_packages_as_of", "deployment_settings_on_day", "equivalent_versions", "exposure_accepted", "exposure_record", "exposure_via", "exposure_weight", "exposures_as_of", "exploited_day_on_day", "fix_by_for", "in_any_range", "is_frozen", "known_event_prefix", "normalize_ecosystem", "normalize_requires", "package_identity", "parse_range", "parse_version", "plan_slot_count", "range_contains", "rank_plan_candidates", "record_scan", "reconstruct_deployment_as_of", "reconstruct_exposures_as_of", "release_record", "release_requires", "replay_exposures", "requirements_hold", "requirements_hold_for", "select_release_candidate", "summarize_exposures", "top_level_packages", "transition_exposures", "upgrade_set_allowed", "upgrade_slot_key", "via_for_exposure", "version_text", "window_includes"
]
