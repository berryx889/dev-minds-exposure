"""Pure decision logic for the Stage 1 Exposure service.

The HTTP and persistence layers can keep their own dictionaries and pass them to
the functions here.  No function mutates an input mapping or list.  Versions are
compared as integer triples, while records retain their canonical version text
for API responses.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from collections.abc import Iterable, Mapping, Sequence
import re
from typing import Any, NamedTuple


Version = tuple[int, int, int]
ExposureKey = tuple[str, str]

_VERSION_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$")


def parse_version(value: str) -> Version:
    """Parse a Stage 1 version or raise ``ValueError``.

    The regular expression deliberately rejects signs, whitespace, leading
    zeroes and components with more than nine digits.
    """

    if not isinstance(value, str):
        raise ValueError("version must be text")
    match = _VERSION_RE.fullmatch(value)
    if match is None:
        raise ValueError("invalid version")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def version_text(value: Version | str) -> str:
    """Return canonical version text after validating a version."""

    if isinstance(value, str):
        parse_version(value)
        return value
    if not isinstance(value, tuple) or len(value) != 3:
        raise ValueError("invalid version")
    if any(type(part) is not int or part < 0 or part > 999_999_999 for part in value):
        raise ValueError("invalid version")
    return ".".join(str(part) for part in value)


@dataclass(frozen=True, order=True)
class VersionRange:
    introduced: Version | None
    fixed: Version | None

    def contains(self, version: Version | str) -> bool:
        parsed = parse_version(version) if isinstance(version, str) else version
        if self.introduced is not None and parsed < self.introduced:
            return False
        return self.fixed is None or parsed < self.fixed


def parse_range(value: Mapping[str, Any] | VersionRange) -> VersionRange:
    """Validate and parse an advisory range."""

    if isinstance(value, VersionRange):
        return value
    if not isinstance(value, Mapping) or set(value) != {"introduced", "fixed"}:
        raise ValueError("invalid range")
    introduced = value["introduced"]
    fixed = value["fixed"]
    if introduced is not None:
        introduced = parse_version(introduced)
    if fixed is not None:
        fixed = parse_version(fixed)
    if introduced is not None and fixed is not None and introduced >= fixed:
        raise ValueError("range is not ordered")
    return VersionRange(introduced, fixed)


def range_contains(value: Mapping[str, Any] | VersionRange, version: Version | str) -> bool:
    return parse_range(value).contains(version)


def in_any_range(version: Version | str, ranges: Iterable[Mapping[str, Any] | VersionRange]) -> bool:
    return any(range_contains(item, version) for item in ranges)


def fix_by_for(severity: int, opened_day: int) -> int:
    """Calculate the immutable deadline assigned when an exposure opens."""

    if type(severity) is not int or not 0 <= severity <= 100:
        raise ValueError("invalid severity")
    if type(opened_day) is not int or opened_day < 0:
        raise ValueError("invalid day")
    if severity >= 90:
        delay = 7
    elif severity >= 70:
        delay = 30
    elif severity >= 40:
        delay = 90
    else:
        delay = 180
    return opened_day + delay


def window_includes(windows: Iterable[int], day: int) -> bool:
    """Whether a deployment is in a maintenance window on ``day``."""

    if type(day) is not int or day < 0:
        raise ValueError("invalid day")
    return day % 7 in windows


def _field(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def _package_records(deployment: Any) -> dict[str, Any]:
    records = _field(deployment, "packages", ()) or ()
    result: dict[str, Any] = {}
    for item in records:
        package = _field(item, "package")
        if package is not None:
            result[str(package)] = item
    return result


def _package_version(item: Any) -> str:
    value = _field(item, "version")
    if not isinstance(value, str):
        raise ValueError("package version is missing")
    parse_version(value)
    return value


def _advisory_ranges(advisory: Any) -> tuple[VersionRange, ...]:
    return tuple(parse_range(item) for item in (_field(advisory, "ranges", ()) or ()))


def _change_records(deployment: Any) -> list[Mapping[str, Any]]:
    changes = _field(deployment, "changes", ()) or ()
    if isinstance(changes, Mapping):
        values = []
        for day, change in changes.items():
            if not isinstance(change, Mapping):
                continue
            values.append({"day": int(day), **change})
        return sorted(values, key=lambda item: item["day"])
    return sorted((item for item in changes if isinstance(item, Mapping)), key=lambda item: item.get("day", -1))


def deployment_settings_on_day(deployment: Any, day: int) -> tuple[int, tuple[int, ...]]:
    """Return ``(criticality, windows)`` effective on a day.

    Integrators may retain changes as ``changes`` and optionally preserve the
    initial values as ``initial_criticality``/``initial_windows``.  A deployment
    without history uses its current record, which is also correct for ordinary
    current-day planning.
    """

    if type(day) is not int or day < 0:
        raise ValueError("invalid day")
    initial_criticality = _field(deployment, "initial_criticality", _field(deployment, "criticality"))
    initial_windows = _field(deployment, "initial_windows", _field(deployment, "windows", ()))
    criticality = initial_criticality
    windows = tuple(initial_windows)
    for change in _change_records(deployment):
        change_day = change.get("day")
        if type(change_day) is int and change_day <= day:
            if "criticality" in change:
                criticality = change["criticality"]
            if "windows" in change:
                windows = tuple(change["windows"])
    if type(criticality) is not int:
        raise ValueError("invalid criticality")
    return criticality, windows


def apply_deployment_change(
    deployment: Mapping[str, Any],
    day: int,
    *,
    criticality: int | None = None,
    windows: Iterable[int] | None = None,
) -> dict[str, Any]:
    """Return a deployment copy with an effective change recorded at ``day``.

    The initial values are retained on the first change so historical weight
    queries remain possible after the current deployment record is updated.
    """

    if type(day) is not int or day < 0:
        raise ValueError("invalid day")
    if criticality is None and windows is None:
        raise ValueError("a change needs criticality or windows")
    if criticality is not None and (type(criticality) is not int or not 1 <= criticality <= 5):
        raise ValueError("invalid criticality")
    normalized_windows: tuple[int, ...] | None = None
    if windows is not None:
        normalized_windows = tuple(windows)
        if (
            not normalized_windows
            or len(set(normalized_windows)) != len(normalized_windows)
            or any(type(item) is not int or not 0 <= item <= 6 for item in normalized_windows)
        ):
            raise ValueError("invalid windows")
    result = dict(deployment)
    if "initial_criticality" not in result:
        result["initial_criticality"] = result.get("criticality")
    if "initial_windows" not in result:
        result["initial_windows"] = tuple(result.get("windows", ()))
    history = list(result.get("changes", ()) or ())
    change: dict[str, Any] = {"day": day}
    if criticality is not None:
        change["criticality"] = criticality
        result["criticality"] = criticality
    if normalized_windows is not None:
        change["windows"] = list(normalized_windows)
        result["windows"] = list(normalized_windows)
    history.append(change)
    result["changes"] = history
    return result


@dataclass(frozen=True)
class Exposure:
    """An open exposure; ``closed_day`` is populated only in transition output."""

    deployment_id: str
    advisory_id: str
    package: str
    version: str
    opened_day: int
    fix_by: int
    closed_day: int | None = None

    @property
    def key(self) -> ExposureKey:
        return self.deployment_id, self.advisory_id

    def as_dict(self, *, day: int, advisory: Any) -> dict[str, Any]:
        exploited_day = _field(advisory, "exploited_day")
        return {
            "deployment_id": self.deployment_id,
            "advisory_id": self.advisory_id,
            "package": self.package,
            "version": self.version,
            "opened_day": self.opened_day,
            "fix_by": self.fix_by,
            "exploited": exploited_day is not None,
            "overdue": day > self.fix_by,
        }


class ExposureTransition(NamedTuple):
    open_exposures: dict[ExposureKey, Exposure]
    closed_exposures: tuple[Exposure, ...]


def _exposure_from(value: Exposure | Mapping[str, Any]) -> Exposure:
    if isinstance(value, Exposure):
        return value
    required = ("deployment_id", "advisory_id", "package", "version", "opened_day", "fix_by")
    if any(name not in value for name in required):
        raise ValueError("invalid exposure")
    return Exposure(*(value[name] for name in required))


def transition_exposures(
    current: Mapping[ExposureKey, Exposure | Mapping[str, Any]] | Iterable[Exposure | Mapping[str, Any]],
    deployments: Mapping[str, Any] | Iterable[Any],
    advisories: Mapping[str, Any] | Iterable[Any],
    day: int,
) -> ExposureTransition:
    """Advance open exposures to a scan/publication state at ``day``.

    The function closes exposures whose package no longer lies in any advisory
    range, updates the version of an exposure that remains open, and opens a new
    exposure for every newly matching deployment/advisory pair.  Existing
    ``opened_day`` and ``fix_by`` values are never changed, including when the
    running version changes while the exposure remains open.
    """

    if type(day) is not int or day < 0:
        raise ValueError("invalid day")
    deployment_map = (
        dict(deployments)
        if isinstance(deployments, Mapping)
        else {str(_field(item, "deployment_id")): item for item in deployments}
    )
    advisory_map = (
        dict(advisories)
        if isinstance(advisories, Mapping)
        else {str(_field(item, "advisory_id")): item for item in advisories}
    )
    if isinstance(current, Mapping):
        previous_values = current.values()
    else:
        previous_values = current
    previous: dict[ExposureKey, Exposure] = {}
    for value in previous_values:
        parsed = _exposure_from(value)
        previous[parsed.key] = parsed

    open_exposures: dict[ExposureKey, Exposure] = {}
    closed: list[Exposure] = []
    for key, exposure in previous.items():
        deployment = deployment_map.get(exposure.deployment_id)
        advisory = advisory_map.get(exposure.advisory_id)
        package_item = _package_records(deployment).get(exposure.package) if deployment is not None else None
        still_exposed = (
            package_item is not None
            and advisory is not None
            and in_any_range(_package_version(package_item), _advisory_ranges(advisory))
        )
        if not still_exposed:
            closed.append(replace(exposure, closed_day=day))
            continue
        open_exposures[key] = replace(exposure, version=_package_version(package_item))

    for deployment_id, deployment in deployment_map.items():
        packages = _package_records(deployment)
        for advisory_id, advisory in advisory_map.items():
            package = _field(advisory, "package")
            package_item = packages.get(package)
            key = (str(deployment_id), str(advisory_id))
            if key in open_exposures or package_item is None:
                continue
            version = _package_version(package_item)
            if in_any_range(version, _advisory_ranges(advisory)):
                severity = _field(advisory, "severity")
                open_exposures[key] = Exposure(
                    deployment_id=str(deployment_id),
                    advisory_id=str(advisory_id),
                    package=str(package),
                    version=version,
                    opened_day=day,
                    fix_by=fix_by_for(severity, day),
                )
    return ExposureTransition(open_exposures, tuple(sorted(closed, key=lambda item: item.key)))


def exposure_weight(exposure: Exposure | Mapping[str, Any], deployment: Any, advisory: Any, day: int) -> int:
    """Compute exact integer weight for an open exposure on ``day``."""

    item = _exposure_from(exposure)
    severity = _field(advisory, "severity")
    criticality, _ = deployment_settings_on_day(deployment, day)
    exploited_day = _field(advisory, "exploited_day")
    exploited_factor = 10 if exploited_day is not None and exploited_day <= day else 1
    overdue_factor = 5 if day > item.fix_by else 1
    return criticality * severity * exploited_factor * overdue_factor


def exposure_record(
    exposure: Exposure | Mapping[str, Any],
    advisory: Any,
    day: int,
) -> dict[str, Any]:
    """Render the public exposure fields for a current accepted day."""

    return _exposure_from(exposure).as_dict(day=day, advisory=advisory)


def summarize_exposures(
    exposures: Mapping[Any, Any] | Iterable[Any],
    deployments: Mapping[str, Any],
    advisories: Mapping[str, Any],
    day: int,
) -> dict[str, int]:
    """Return the exact Stage 1 fleet summary for open exposures."""

    open_exposures = _exposure_items(exposures)
    overdue = 0
    exploited = 0
    risk = 0
    for exposure in open_exposures:
        advisory = advisories.get(exposure.advisory_id)
        deployment = deployments.get(exposure.deployment_id)
        if advisory is None or deployment is None:
            continue
        if day > exposure.fix_by:
            overdue += 1
        exploited_day = _field(advisory, "exploited_day")
        if exploited_day is not None:
            exploited += 1
        risk += exposure_weight(exposure, deployment, advisory, day)
    return {
        "day": day,
        "open_exposures": len(open_exposures),
        "overdue": overdue,
        "exploited_open": exploited,
        "risk": risk,
    }


@dataclass(frozen=True)
class PlanUpgrade:
    deployment_id: str
    package: str
    version: str
    advisory_id: str | None = None

    def as_dict(self) -> dict[str, str]:
        return {
            "deployment_id": self.deployment_id,
            "package": self.package,
            "version": self.version,
        }


def _release_versions(releases: Mapping[str, Any] | Iterable[Any], package: str) -> list[str]:
    return [text for _, text in _release_table(releases).get(package, ())]


def _release_table(
    releases: Mapping[str, Any] | Iterable[Any],
) -> dict[str, tuple[tuple[Version, str], ...]]:
    """Parse and sort releases once for a planning request."""

    grouped: dict[str, set[str]] = {}
    if isinstance(releases, Mapping):
        source_items = []
        for package, values in releases.items():
            if isinstance(values, str):
                source_items.append((str(package), values))
            else:
                source_items.extend((str(package), item) for item in (values or ()))
    else:
        source_items = [(str(_field(item, "package")), item) for item in releases]
    for package, item in source_items:
        version = item if isinstance(item, str) else _field(item, "version")
        if version is None:
            continue
        # A package-keyed release mapping may contain bare version strings;
        # record mappings can also be supplied as one flat iterable.
        record_package = _field(item, "package") if not isinstance(item, str) else None
        if record_package is not None and str(record_package) != package:
            continue
        parse_version(version)
        grouped.setdefault(package, set()).add(version)
    return {
        package: tuple(sorted(((parse_version(version), version) for version in versions), key=lambda pair: pair[0]))
        for package, versions in grouped.items()
    }


def _exposure_items(exposures: Mapping[Any, Any] | Iterable[Any]) -> list[Exposure]:
    values = exposures.values() if isinstance(exposures, Mapping) else exposures
    return [_exposure_from(item) for item in values]


def _candidate_for_exposure(
    exposure: Exposure,
    deployment: Any,
    advisory: Any,
    releases: Mapping[str, Any] | Iterable[Any],
) -> str | None:
    package_item = _package_records(deployment).get(exposure.package)
    if package_item is None:
        return None
    return select_release_candidate(
        exposure.package,
        _package_version(package_item),
        advisory,
        releases,
    )


def select_release_candidate(
    package: str,
    current_version: str,
    advisory: Any,
    releases: Mapping[str, Any] | Iterable[Any],
) -> str | None:
    """Select the oldest released version newer than current that fixes an advisory."""

    current = parse_version(current_version)
    ranges = _advisory_ranges(advisory)
    for parsed, version in _release_table(releases).get(package, ()):
        if parsed > current and not any(item.contains(parsed) for item in ranges):
            return version
    return None


def rank_plan_candidates(
    exposures: Mapping[Any, Any] | Iterable[Any],
    deployments: Mapping[str, Any],
    advisories: Mapping[str, Any],
    releases: Mapping[str, Any] | Iterable[Any],
    day: int,
) -> tuple[PlanUpgrade, ...]:
    """Rank closable exposure upgrades by weight and deterministic tie-breaks."""

    release_table = _release_table(releases)
    package_maps = {deployment_id: _package_records(deployment) for deployment_id, deployment in deployments.items()}
    settings = {
        deployment_id: deployment_settings_on_day(deployment, day)
        for deployment_id, deployment in deployments.items()
    }
    parsed_advisory_ranges = {
        advisory_id: _advisory_ranges(advisory)
        for advisory_id, advisory in advisories.items()
    }
    day_mod = day % 7
    ranked: list[tuple[int, str, str, PlanUpgrade]] = []
    for exposure in _exposure_items(exposures):
        deployment = deployments.get(exposure.deployment_id)
        advisory = advisories.get(exposure.advisory_id)
        if deployment is None or advisory is None:
            continue
        criticality, windows = settings[exposure.deployment_id]
        if day_mod not in windows:
            continue
        package_item = package_maps[exposure.deployment_id].get(exposure.package)
        if package_item is None:
            continue
        current = parse_version(_package_version(package_item))
        ranges = parsed_advisory_ranges[exposure.advisory_id]
        version = None
        for parsed, release_text in release_table.get(exposure.package, ()):
            if parsed > current and not any(item.contains(parsed) for item in ranges):
                version = release_text
                break
        if version is None:
            continue
        severity = _field(advisory, "severity")
        exploited_day = _field(advisory, "exploited_day")
        weight = criticality * severity
        if exploited_day is not None and exploited_day <= day:
            weight *= 10
        if day > exposure.fix_by:
            weight *= 5
        ranked.append(
            (
                -weight,
                exposure.deployment_id,
                exposure.advisory_id,
                PlanUpgrade(exposure.deployment_id, exposure.package, version, exposure.advisory_id),
            )
        )
    ranked.sort(key=lambda item: (item[0], item[1], item[2]))
    return tuple(item[3] for item in ranked)


def build_plan(
    slots: int,
    exposures: Mapping[Any, Any] | Iterable[Any],
    deployments: Mapping[str, Any],
    advisories: Mapping[str, Any],
    releases: Mapping[str, Any] | Iterable[Any],
    day: int,
) -> tuple[PlanUpgrade, ...]:
    """Build a plan satisfying all Stage 1 slot/deployment/package rules.

    Candidate generation only includes upgrades that close an open exposure;
    therefore returning fewer than ``slots`` is intentional when no remaining
    allowed upgrade can close one.  The selected set enforces at most one
    upgrade for each deployment/package pair.
    """

    if type(slots) is not int or not 0 <= slots <= 1000:
        raise ValueError("slots must be between 0 and 1000")
    candidates = rank_plan_candidates(exposures, deployments, advisories, releases, day)
    selected: list[PlanUpgrade] = []
    used: set[tuple[str, str]] = set()
    for candidate in candidates:
        if len(selected) >= slots:
            break
        key = candidate.deployment_id, candidate.package
        if key in used:
            continue
        used.add(key)
        selected.append(candidate)
    return tuple(selected)


__all__ = [
    "Exposure",
    "ExposureKey",
    "ExposureTransition",
    "PlanUpgrade",
    "Version",
    "VersionRange",
    "build_plan",
    "apply_deployment_change",
    "deployment_settings_on_day",
    "exposure_record",
    "summarize_exposures",
    "exposure_weight",
    "fix_by_for",
    "in_any_range",
    "parse_range",
    "parse_version",
    "range_contains",
    "rank_plan_candidates",
    "select_release_candidate",
    "transition_exposures",
    "version_text",
    "window_includes",
]
