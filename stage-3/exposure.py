"""Pure Stage 2 exposure, version and planning decisions.

This module deliberately has no HTTP or persistence dependencies.  The service
passes its records to these helpers; all returned records are fresh values.
The optional ecosystem arguments keep the Stage 1 plain call signatures valid.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cmp_to_key
import re
from typing import Any, NamedTuple


ECOSYSTEMS = ("plain", "wren", "heron", "crane")
Version = tuple[int, int, int]
ExposureKey = tuple[str, str]
PackageKey = tuple[str, str]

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

    @property
    def key(self) -> ExposureKey:
        return self.deployment_id, self.advisory_id

    def as_dict(self, *, day: int, advisory: Any) -> dict[str, Any]:
        exploited_day = _field(advisory, "exploited_day")
        return {"deployment_id": self.deployment_id, "advisory_id": self.advisory_id, "ecosystem": self.ecosystem, "package": self.package, "version": self.version, "opened_day": self.opened_day, "fix_by": self.fix_by, "exploited": exploited_day is not None, "overdue": day > self.fix_by}


class ExposureTransition(NamedTuple):
    open_exposures: dict[ExposureKey, Exposure]
    closed_exposures: tuple[Exposure, ...]


def _exposure_from(value: Exposure | Mapping[str, Any]) -> Exposure:
    if isinstance(value, Exposure):
        return value
    required = ("deployment_id", "advisory_id", "package", "version", "opened_day", "fix_by")
    if any(name not in value for name in required):
        raise ValueError("invalid exposure")
    return Exposure(str(value["deployment_id"]), str(value["advisory_id"]), str(value["package"]), value["version"], value["opened_day"], value["fix_by"], value.get("closed_day"), normalize_ecosystem(value.get("ecosystem", "plain")))


def transition_exposures(current: Mapping[ExposureKey, Exposure | Mapping[str, Any]] | Iterable[Exposure | Mapping[str, Any]], deployments: Mapping[str, Any] | Iterable[Any], advisories: Mapping[str, Any] | Iterable[Any], day: int) -> ExposureTransition:
    if type(day) is not int or day < 0:
        raise ValueError("invalid day")
    deployment_map = dict(deployments) if isinstance(deployments, Mapping) else {str(_field(item, "deployment_id")): item for item in deployments}
    advisory_map = dict(advisories) if isinstance(advisories, Mapping) else {str(_field(item, "advisory_id")): item for item in advisories}
    values = current.values() if isinstance(current, Mapping) else current
    previous = {_exposure_from(item).key: _exposure_from(item) for item in values}
    open_exposures: dict[ExposureKey, Exposure] = {}
    closed: list[Exposure] = []
    for key, exposure in previous.items():
        deployment = deployment_map.get(exposure.deployment_id)
        advisory = advisory_map.get(exposure.advisory_id)
        package_item = _package_records(deployment).get((exposure.ecosystem, exposure.package)) if deployment is not None else None
        exposed = package_item is not None and advisory is not None and _advisory_ecosystem(advisory) == exposure.ecosystem and in_any_range(_package_version(package_item, exposure.ecosystem), _advisory_ranges(advisory), exposure.ecosystem)
        if exposed:
            open_exposures[key] = replace(exposure, version=_package_version(package_item, exposure.ecosystem))
        else:
            closed.append(replace(exposure, closed_day=day))
    for deployment_id, deployment in deployment_map.items():
        packages = _package_records(deployment)
        for advisory_id, advisory in advisory_map.items():
            eco = _advisory_ecosystem(advisory)
            package = _field(advisory, "package")
            item = packages.get((eco, package))
            key = (str(deployment_id), str(advisory_id))
            if key in open_exposures or item is None:
                continue
            version = _package_version(item, eco)
            if in_any_range(version, _advisory_ranges(advisory), eco):
                open_exposures[key] = Exposure(str(deployment_id), str(advisory_id), str(package), version, day, fix_by_for(_field(advisory, "severity"), day), ecosystem=eco)
    return ExposureTransition(open_exposures, tuple(sorted(closed, key=lambda x: x.key)))


def exposure_weight(exposure: Exposure | Mapping[str, Any], deployment: Any, advisory: Any, day: int) -> int:
    item = _exposure_from(exposure)
    criticality, _ = deployment_settings_on_day(deployment, day)
    factor = 10 if _field(advisory, "exploited_day") is not None and _field(advisory, "exploited_day") <= day else 1
    if day > item.fix_by:
        factor *= 5
    return criticality * _field(advisory, "severity") * factor


def exposure_record(exposure: Exposure | Mapping[str, Any], advisory: Any, day: int) -> dict[str, Any]:
    return _exposure_from(exposure).as_dict(day=day, advisory=advisory)


def _exposure_items(exposures: Mapping[Any, Any] | Iterable[Any]) -> list[Exposure]:
    values = exposures.values() if isinstance(exposures, Mapping) else exposures
    return [_exposure_from(item) for item in values]


def summarize_exposures(exposures: Mapping[Any, Any] | Iterable[Any], deployments: Mapping[str, Any], advisories: Mapping[str, Any], day: int) -> dict[str, int]:
    items = _exposure_items(exposures)
    overdue = sum(day > item.fix_by for item in items)
    exploited = sum(_field(advisories.get(item.advisory_id), "exploited_day") is not None for item in items if item.advisory_id in advisories)
    risk = sum(exposure_weight(item, deployments[item.deployment_id], advisories[item.advisory_id], day) for item in items if item.deployment_id in deployments and item.advisory_id in advisories)
    return {"day": day, "open_exposures": len(items), "overdue": overdue, "exploited_open": exploited, "risk": risk}


@dataclass(frozen=True)
class ReleaseCandidate:
    ecosystem: str
    package: str
    version: str
    parsed: Any
    yanked: bool = False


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
        grouped.setdefault((eco, package), []).append(ReleaseCandidate(eco, package, version, parsed, yank))
    def compare(a: ReleaseCandidate, b: ReleaseCandidate) -> int:
        return compare_versions(a.parsed, b.parsed, a.ecosystem) or _cmp_int((a.version > b.version) - (a.version < b.version), 0)
    return {key: tuple(sorted(values, key=cmp_to_key(compare))) for key, values in grouped.items()}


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


def rank_plan_candidates(exposures: Mapping[Any, Any] | Iterable[Any], deployments: Mapping[str, Any], advisories: Mapping[str, Any], releases: Mapping[Any, Any] | Iterable[Any], day: int, *, yanked: Any = None, frozen: Any = None) -> tuple["PlanUpgrade", ...]:
    table = _release_table(releases, yanked)
    settings = {key: deployment_settings_on_day(value, day) for key, value in deployments.items()}
    ranked: list[tuple[int, str, str, PlanUpgrade]] = []
    for exposure in _exposure_items(exposures):
        deployment = deployments.get(exposure.deployment_id)
        advisory = advisories.get(exposure.advisory_id)
        if deployment is None or advisory is None or _advisory_ecosystem(advisory) != exposure.ecosystem:
            continue
        criticality, windows = settings[exposure.deployment_id]
        if day % 7 not in windows or _frozen_arg(frozen, exposure.deployment_id, deployment, day):
            continue
        item = _package_records(deployment).get((exposure.ecosystem, exposure.package))
        if item is None:
            continue
        current = parse_version(_package_version(item, exposure.ecosystem), exposure.ecosystem)
        ranges = _advisory_ranges(advisory, exposure.ecosystem)
        candidate = next((r for r in table.get((exposure.ecosystem, exposure.package), ()) if not r.yanked and compare_versions(r.parsed, current, exposure.ecosystem) > 0 and not any(x.contains(r.parsed) for x in ranges)), None)
        if candidate is None:
            continue
        weight = criticality * _field(advisory, "severity")
        if _field(advisory, "exploited_day") is not None and _field(advisory, "exploited_day") <= day:
            weight *= 10
        if day > exposure.fix_by:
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


def build_plan(slots: int, exposures: Mapping[Any, Any] | Iterable[Any], deployments: Mapping[str, Any], advisories: Mapping[str, Any], releases: Mapping[Any, Any] | Iterable[Any], day: int, *, yanked: Any = None, frozen: Any = None) -> tuple[PlanUpgrade, ...]:
    if type(slots) is not int or not 0 <= slots <= 1000:
        raise ValueError("slots must be between 0 and 1000")
    selected: list[PlanUpgrade] = []
    used_pairs: set[tuple[str, str, str]] = set()
    used_slots: set[tuple[Any, ...]] = set()
    for candidate in rank_plan_candidates(exposures, deployments, advisories, releases, day, yanked=yanked, frozen=frozen):
        pair = (candidate.deployment_id, candidate.ecosystem, candidate.package)
        if pair in used_pairs:
            continue
        key = upgrade_slot_key(candidate)
        additional = key not in used_slots
        if len(used_slots) + int(additional) > slots:
            continue
        used_pairs.add(pair)
        used_slots.add(key)
        selected.append(candidate)
    return tuple(selected)


__all__ = [
    "ECOSYSTEMS", "Exposure", "ExposureKey", "ExposureTransition", "PackageKey", "ParsedVersion", "PlanUpgrade", "ReleaseCandidate", "Version", "VersionRange", "apply_deployment_change", "build_plan", "compare_versions", "deployment_frozen", "deployment_settings_on_day", "equivalent_versions", "exposure_record", "exposure_weight", "fix_by_for", "in_any_range", "is_frozen", "normalize_ecosystem", "package_identity", "parse_range", "parse_version", "plan_slot_count", "range_contains", "rank_plan_candidates", "select_release_candidate", "summarize_exposures", "transition_exposures", "upgrade_slot_key", "version_text", "window_includes"
]
