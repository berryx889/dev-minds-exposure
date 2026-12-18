"""HTTP contract and validation primitives for Exposure Stage 1.

This module deliberately has no storage, framework, or server dependencies.  The
integration layer can call :func:`validate_request` at the HTTP boundary and use
the returned :class:`Request` to dispatch to its state implementation.  State
dependent checks (unknown ids, idempotency records, stale time, and conflicts)
are represented by explicit hooks so that their ordering remains visible.

All validation failures use the public error envelope and status codes from the
specification.  JSON objects are parsed with duplicate-key detection; accepting
the last value for a repeated key would make retries and strict field checking
ambiguous.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import parse_qsl, unquote, urlsplit


PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ECOSYSTEMS = frozenset({"plain", "wren", "heron", "crane"})
ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
VERSION_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$")
TOKEN_RE = re.compile(r"^Bearer ([^\r\n]+)$")


class ContractError(Exception):
    """An error that can be sent without exposing implementation details."""

    def __init__(self, code: str, message: str, status: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    def envelope(self) -> dict[str, dict[str, str]]:
        return {"error": {"code": self.code, "message": self.message}}


class IdempotencyReplay(Exception):
    """Raised by :func:`validate_request` when a hook found a saved response."""

    def __init__(self, status: int, body: Any) -> None:
        super().__init__("idempotent request replay")
        self.status = status
        self.body = body


def validation(message: str) -> ContractError:
    return ContractError("validation_failed", message, 422)


def not_found(message: str = "resource not found") -> ContractError:
    return ContractError("not_found", message, 404)


def unauthenticated(message: str = "authentication required") -> ContractError:
    return ContractError("unauthenticated", message, 401)


def forbidden(message: str = "caller is not allowed to perform this operation") -> ContractError:
    return ContractError("forbidden", message, 403)


def conflict(code: str, message: str) -> ContractError:
    """Create a state conflict (all public 409 errors share this status)."""
    if not isinstance(code, str) or not code:
        raise ValueError("conflict code must be non-empty")
    return ContractError(code, message, 409)


def _fail(message: str) -> None:
    raise validation(message)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _object(value: Any, *, name: str = "body") -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail(f"{name} must be an object")
    return value


def _exact_fields(value: Mapping[str, Any], allowed: set[str], *, name: str = "object") -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        _fail(f"{name} has unknown field {unknown[0]!r}")


def _required(value: Mapping[str, Any], fields: set[str], *, name: str = "object") -> None:
    missing = sorted(fields - set(value))
    if missing:
        _fail(f"{name} is missing field {missing[0]!r}")


def _string(value: Any, *, name: str, nonempty: bool = False) -> str:
    if not isinstance(value, str) or (nonempty and not value):
        _fail(f"{name} must be a string" + (" and non-empty" if nonempty else ""))
    return value


def validate_id(value: Any, *, field: str = "id") -> str:
    value = _string(value, name=field)
    if not ID_RE.fullmatch(value):
        _fail(f"{field} is invalid")
    return value


def validate_package(value: Any, *, field: str = "package") -> str:
    value = _string(value, name=field)
    if not PACKAGE_RE.fullmatch(value):
        _fail(f"{field} is invalid")
    return value


def validate_ecosystem(value: Any, *, field: str = "ecosystem") -> str:
    if not isinstance(value, str) or value not in ECOSYSTEMS:
        _fail(f"{field} is invalid")
    return value


def validate_token(value: Any, *, field: str = "token") -> str:
    return _string(value, name=field, nonempty=True)


def validate_day(value: Any, *, field: str = "day") -> int:
    if not _is_int(value) or value < 0:
        _fail(f"{field} must be an integer greater than or equal to 0")
    return value


def validate_criticality(value: Any, *, field: str = "criticality") -> int:
    if not _is_int(value) or not 1 <= value <= 5:
        _fail(f"{field} must be an integer from 1 to 5")
    return value


def validate_severity(value: Any, *, field: str = "severity") -> int:
    if not _is_int(value) or not 0 <= value <= 100:
        _fail(f"{field} must be an integer from 0 to 100")
    return value


def validate_likelihood(value: Any, *, field: str = "likelihood") -> int:
    if not _is_int(value) or not 0 <= value <= 1000:
        _fail(f"{field} must be an integer from 0 to 1000")
    return value


def validate_slots(value: Any, *, field: str = "slots") -> int:
    if not _is_int(value) or not 0 <= value <= 1000:
        _fail(f"{field} must be an integer from 0 to 1000")
    return value


def validate_windows(value: Any, *, field: str = "windows") -> list[int]:
    if not isinstance(value, list) or not value:
        _fail(f"{field} must be a non-empty list")
    if any(not _is_int(item) or not 0 <= item <= 6 for item in value):
        _fail(f"{field} must contain integers from 0 to 6")
    if len(set(value)) != len(value):
        _fail(f"{field} must contain distinct values")
    return list(value)


def _number(text: str, *, field: str, leading_zero: bool = False) -> int:
    if not re.fullmatch(r"[0-9]{1,9}", text) or (not leading_zero and len(text) > 1 and text[0] == "0"):
        _fail(f"{field} is invalid")
    return int(text)


def _version_parts(value: str, ecosystem: str, field: str) -> tuple[Any, ...]:
    if len(value) > 64:
        _fail(f"{field} is invalid")
    if ecosystem == "plain":
        match = VERSION_RE.fullmatch(value)
        if not match:
            _fail(f"{field} is invalid")
        return tuple(int(part) for part in match.groups())
    if ecosystem == "wren":
        match = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?", value)
        if not match:
            _fail(f"{field} is invalid")
        major, minor, patch, pre, _build = match.groups()
        base = tuple(_number(part, field=field) for part in (major, minor, patch))
        ids: tuple[tuple[int, Any], ...] = ()
        if pre is not None:
            raw_ids = pre.split(".")
            if any(not item for item in raw_ids):
                _fail(f"{field} is invalid")
            normalized: list[tuple[int, Any]] = []
            for item in raw_ids:
                if item.isdigit():
                    normalized.append((1, _number(item, field=field)))
                else:
                    normalized.append((0, item))
            ids = tuple(normalized)
        return (base, 1 if pre is None else 0, ids)
    if ecosystem == "heron":
        match = re.fullmatch(r"(?:(\d{1,9})!)?([0-9]+(?:\.[0-9]+){0,4})(?:(a|b|rc|\.post|\.dev)([0-9]{1,9}))?", value)
        if not match:
            _fail(f"{field} is invalid")
        epoch, release, kind, number = match.groups()
        release_parts = tuple(_number(part, field=field) for part in release.split("."))
        suffix_rank = {".dev": 0, "a": 1, "b": 2, "rc": 3, None: 4, ".post": 5}[kind]
        return (_number(epoch, field=field) if epoch else 0, release_parts, suffix_rank, _number(number, field=field) if number else 0)
    match = re.fullmatch(r"(?:(\d{1,9}):)?([0-9][0-9A-Za-z.+~]*)(?:-([0-9A-Za-z.+~]+))?", value)
    if not match:
        _fail(f"{field} is invalid")
    epoch, upstream, revision = match.groups()
    for part in (upstream, revision or "0"):
        for digits in re.findall(r"[0-9]+", part):
            if len(digits) > 9:
                _fail(f"{field} is invalid")
    return (_number(epoch, field=field) if epoch else 0, upstream, revision or "0")


def _crane_part_compare(left: str, right: str) -> int:
    def runs(text: str) -> list[tuple[bool, str]]:
        result: list[tuple[bool, str]] = []
        for match in re.finditer(r"[0-9]+|[^0-9]+", text):
            result.append((match.group(0)[0].isdigit(), match.group(0)))
        return result
    a, b = runs(left), runs(right)
    for index in range(max(len(a), len(b))):
        if index >= len(a): return -1
        if index >= len(b): return 1
        an, av = a[index]; bn, bv = b[index]
        if an and bn:
            avn, bvn = int(av), int(bv)
            if avn != bvn: return (avn > bvn) - (avn < bvn)
        elif an != bn:
            # An empty/non-digit run sorts as a string before the following number.
            return -1 if not an else 1
        else:
            for ac, bc in zip(av, bv):
                if ac == bc: continue
                rank = {"~": 0, "": 1, ".": 3, "+": 4}
                ar, br = rank.get(ac, 2), rank.get(bc, 2)
                return (ar > br) - (ar < br) if ar != br else (ac > bc) - (ac < bc)
            if len(av) != len(bv): return (len(av) > len(bv)) - (len(av) < len(bv))
    return 0


def compare_versions(left: str, right: str, *, ecosystem: str = "plain") -> int:
    ecosystem = validate_ecosystem(ecosystem)
    a, b = _version_parts(_string(left, name="version"), ecosystem, "version"), _version_parts(_string(right, name="version"), ecosystem, "version")
    if ecosystem != "crane":
        return (a > b) - (a < b)
    if a[0] != b[0]: return (a[0] > b[0]) - (a[0] < b[0])
    result = _crane_part_compare(a[1], b[1])
    return result or _crane_part_compare(a[2], b[2])


def parse_version(value: Any, *, field: str = "version", ecosystem: str = "plain") -> tuple[Any, ...]:
    value = _string(value, name=field)
    validate_ecosystem(ecosystem)
    return _version_parts(value, ecosystem, field)


def validate_version(value: Any, *, field: str = "version", ecosystem: str = "plain") -> str:
    parse_version(value, field=field, ecosystem=ecosystem)
    return value


def validate_range(value: Any, *, field: str = "range", ecosystem: str = "plain") -> dict[str, str | None]:
    validate_ecosystem(ecosystem)
    value = _object(value, name=field)
    _exact_fields(value, {"introduced", "fixed"}, name=field)
    _required(value, {"introduced", "fixed"}, name=field)
    introduced = value["introduced"]
    fixed = value["fixed"]
    if introduced is not None:
        validate_version(introduced, field=f"{field}.introduced", ecosystem=ecosystem)
    if fixed is not None:
        validate_version(fixed, field=f"{field}.fixed", ecosystem=ecosystem)
    if introduced is not None and fixed is not None and compare_versions(introduced, fixed, ecosystem=ecosystem) >= 0:
        _fail(f"{field}.introduced must be older than fixed")
    return {"introduced": introduced, "fixed": fixed}


def validate_requires(value: Any, *, package: str, ecosystem: str = "plain") -> list[dict[str, Any]]:
    """Validate a release's bounded list of same-ecosystem dependencies."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 10:
        _fail("requires must contain at most 10 items")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        item = _object(item, name=f"requires[{index}]")
        _exact_fields(item, {"package", "range"}, name=f"requires[{index}]")
        _required(item, {"package", "range"}, name=f"requires[{index}]")
        required_package = validate_package(item["package"], field=f"requires[{index}].package")
        if required_package == package:
            _fail("a release cannot require itself")
        if required_package in seen:
            _fail("a release cannot require a package more than once")
        seen.add(required_package)
        result.append({"package": required_package,
                       "range": validate_range(item["range"], field=f"requires[{index}].range", ecosystem=ecosystem)})
    return result


def version_in_range(version: str, version_range: Mapping[str, str | None], *, ecosystem: str = "plain") -> bool:
    """Return whether a version is in a validated half-open range."""
    current = parse_version(version, ecosystem=ecosystem)
    introduced = version_range.get("introduced")
    fixed = version_range.get("fixed")
    return (introduced is None or compare_versions(version, introduced, ecosystem=ecosystem) >= 0) and (
        fixed is None or compare_versions(version, fixed, ecosystem=ecosystem) < 0
    )


def parse_json_body(body: Any) -> Any:
    """Decode a JSON request body and reject malformed JSON and duplicate keys."""
    if isinstance(body, (bytes, bytearray)):
        try:
            body = bytes(body).decode("utf-8")
        except UnicodeDecodeError:
            _fail("body must be valid UTF-8 JSON")
    if not isinstance(body, str) or not body.strip():
        _fail("body must be valid JSON")

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, item in items:
            if key in result:
                _fail(f"duplicate field {key!r}")
            result[key] = item
        return result

    try:
        return json.loads(body, object_pairs_hook=pairs)
    except ContractError:
        raise
    except (json.JSONDecodeError, TypeError, ValueError):
        _fail("body must be valid JSON")


def parse_query(query: str | Mapping[str, Any] | None) -> dict[str, Any]:
    """Parse a query string or mapping, rejecting duplicate/unknown encoding."""
    if query is None:
        return {}
    if isinstance(query, Mapping):
        result = dict(query)
    elif isinstance(query, str):
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=False)
        result = {}
        for key, value in pairs:
            if key in result:
                _fail(f"duplicate query field {key!r}")
            result[key] = value
    else:
        _fail("query must be a string or object")
    return result


def validate_authorization(headers: Mapping[str, str], token_lookup: Callable[[str], Any]) -> "Principal":
    """Authenticate before any path/body/state validation.

    ``token_lookup`` returns a :class:`Principal`, a mapping with ``role`` and
    optional ``team_id``, or ``None`` for an unknown token.
    """
    auth = _header(headers, "authorization")
    if not isinstance(auth, str):
        raise unauthenticated()
    match = TOKEN_RE.fullmatch(auth)
    if not match:
        raise unauthenticated()
    token = match.group(1)
    raw = token_lookup(token)
    if raw is None:
        raise unauthenticated()
    if isinstance(raw, Principal):
        return raw
    if isinstance(raw, Mapping):
        role = raw.get("role")
        team_id = raw.get("team_id")
    else:
        role = getattr(raw, "role", None)
        team_id = getattr(raw, "team_id", None)
    if role not in {"feed", "scanner", "team", "ops"}:
        raise unauthenticated()
    if team_id is not None:
        validate_id(team_id, field="team_id")
    return Principal(role=role, team_id=team_id)


def _header(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name:
            return value
    return None


def validate_idempotency_key(headers: Mapping[str, str]) -> str:
    key = _header(headers, "idempotency-key")
    if not isinstance(key, str) or not 1 <= len(key) <= 200:
        _fail("Idempotency-Key must be 1 to 200 characters")
    if "\r" in key or "\n" in key:
        _fail("Idempotency-Key contains invalid characters")
    return key


@dataclass(frozen=True)
class Principal:
    role: str
    team_id: str | None = None


@dataclass(frozen=True)
class Route:
    method: str
    template: str
    path_params: dict[str, str]
    allowed_roles: frozenset[str]
    body_kind: str
    query_kind: str
    idempotent: bool = False
    public: bool = False


@dataclass(frozen=True)
class Request:
    route: Route
    principal: Principal | None
    body: Any
    query: dict[str, Any]
    idempotency_key: str | None


@dataclass(frozen=True)
class ContractHooks:
    """Optional state checks run after contract checks, in specification order."""

    token_lookup: Callable[[str], Any] | None = None
    path_id_exists: Callable[[str, str, Principal | None], bool] | None = None
    repeated_request: Callable[[str, str, Any, Principal | None], Any] | None = None
    current_day: Callable[[], int] | None = None


_ROUTES: tuple[tuple[str, str, frozenset[str], str, str, bool, bool], ...] = (
    ("GET", "/health", frozenset(), "none", "none", False, True),
    ("POST", "/_test/reset", frozenset(), "reset", "none", False, True),
    ("GET", "/_test/export", frozenset(), "none", "none", False, True),
    ("POST", "/_test/import", frozenset(), "import", "none", False, True),
    ("POST", "/tokens", frozenset({"ops"}), "tokens", "none", True, False),
    ("POST", "/releases", frozenset({"feed"}), "release", "none", True, False),
    ("POST", "/yanks", frozenset({"feed"}), "yank", "none", True, False),
    ("POST", "/advisories", frozenset({"feed"}), "advisory", "none", True, False),
    ("POST", "/advisories/{advisory_id}/amendments", frozenset({"feed"}), "amendment", "none", True, False),
    ("POST", "/advisories/{advisory_id}/withdrawal", frozenset({"feed"}), "withdrawal", "none", True, False),
    ("POST", "/advisories/{advisory_id}/exploited", frozenset({"feed"}), "exploited", "none", True, False),
    ("GET", "/advisories/{advisory_id}", frozenset({"ops"}), "none", "none", False, False),
    ("POST", "/deployments/{deployment_id}/scans", frozenset({"scanner"}), "scan", "none", True, False),
    ("GET", "/deployments/{deployment_id}", frozenset({"team", "ops"}), "none", "history", False, False),
    ("POST", "/deployments/{deployment_id}/changes", frozenset({"ops"}), "change", "none", True, False),
    ("POST", "/freezes", frozenset({"team", "ops"}), "freeze", "none", True, False),
    ("POST", "/acceptances", frozenset({"team", "ops"}), "acceptance", "none", True, False),
    ("GET", "/exposures", frozenset({"team", "ops"}), "none", "exposures", False, False),
    ("POST", "/plans", frozenset({"ops"}), "plan", "none", True, False),
    ("GET", "/summary", frozenset({"ops"}), "none", "history", False, False),
    ("GET", "/dashboard", frozenset(), "none", "none", False, True),
)


def _match_route(method: str, path: str) -> Route:
    if not isinstance(method, str) or not isinstance(path, str):
        _fail("method and path are required")
    method = method.upper()
    parsed = urlsplit(path)
    if parsed.query:
        _fail("path must not include a query string")
    clean = unquote(parsed.path)
    for route_method, template, roles, body_kind, query_kind, idem, public in _ROUTES:
        if route_method != method:
            continue
        names = re.findall(r"\{([^}]+)\}", template)
        pattern = "^" + re.sub(r"\{[^}]+\}", r"([^/]+)", template) + "$"
        match = re.fullmatch(pattern[1:-1], clean) if pattern.startswith("^") else None
        if match:
            params = dict(zip(names, match.groups()))
            return Route(method, template, params, roles, body_kind, query_kind, idem, public)
    _fail("unknown route or method")


def _validate_packages(value: Any, *, name: str = "packages") -> list[dict[str, str]]:
    if not isinstance(value, list):
        _fail(f"{name} must be a list")
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        item = _object(item, name=f"{name}[{index}]")
        _exact_fields(item, {"ecosystem", "package", "version"}, name=f"{name}[{index}]")
        _required(item, {"package", "version"}, name=f"{name}[{index}]")
        ecosystem = validate_ecosystem(item.get("ecosystem", "plain"), field=f"{name}[{index}].ecosystem")
        package = validate_package(item["package"], field=f"{name}[{index}].package")
        version = validate_version(item["version"], field=f"{name}[{index}].version", ecosystem=ecosystem)
        key = ecosystem + "\x00" + package
        if key in seen:
            _fail(f"{name} contains package more than once")
        seen.add(key)
        result.append({"ecosystem": ecosystem, "package": package, "version": version})
    return result


def _validate_body(kind: str, body: Any) -> Any:
    if kind == "none":
        if body not in (None, "", b""):
            _fail("request must not have a body")
        return None
    if kind == "import":
        document = parse_json_body(body)
        if not isinstance(document, dict):
            _fail("import document must be an object")
        return document
    value = parse_json_body(body) if isinstance(body, (str, bytes, bytearray)) else body
    value = _object(value)
    if kind == "reset":
        _exact_fields(value, {"teams", "deployments", "feed_token", "scanner_token", "ops_token"})
        _required(value, {"teams", "deployments", "feed_token", "scanner_token", "ops_token"})
        teams = value["teams"]
        deployments = value["deployments"]
        if not isinstance(teams, list) or not isinstance(deployments, list):
            _fail("teams and deployments must be lists")
        team_ids: set[str] = set()
        all_tokens: set[str] = set()
        for index, team in enumerate(teams):
            team = _object(team, name=f"teams[{index}]")
            _exact_fields(team, {"team_id", "token"}, name=f"teams[{index}]")
            _required(team, {"team_id", "token"}, name=f"teams[{index}]")
            team_id = validate_id(team["team_id"], field="team_id")
            if team_id in team_ids:
                _fail("team_id values must be unique")
            team_ids.add(team_id)
            team_token = validate_token(team["token"])
            if team_token in all_tokens:
                _fail("tokens must be unique")
            all_tokens.add(team_token)
        deployment_ids: set[str] = set()
        for index, deployment in enumerate(deployments):
            deployment = _object(deployment, name=f"deployments[{index}]")
            _exact_fields(deployment, {"deployment_id", "team_id", "criticality", "windows"}, name=f"deployments[{index}]")
            _required(deployment, {"deployment_id", "team_id", "criticality", "windows"}, name=f"deployments[{index}]")
            deployment_id = validate_id(deployment["deployment_id"], field="deployment_id")
            if deployment_id in deployment_ids:
                _fail("deployment_id values must be unique")
            deployment_ids.add(deployment_id)
            team_id = validate_id(deployment["team_id"], field="team_id")
            if team_id not in team_ids:
                _fail("deployment team_id must name a listed team")
            validate_criticality(deployment["criticality"])
            validate_windows(deployment["windows"])
        for field in ("feed_token", "scanner_token", "ops_token"):
            token = validate_token(value[field], field=field)
            if token in all_tokens:
                _fail("tokens must be unique")
            all_tokens.add(token)
        return value
    if kind == "tokens":
        # Feed and scanner are global callers. Only a team token is scoped to
        # team_id. The canonical selector is role=feed|scanner|team; presence
        # aliases are accepted for the integration adapter.
        _exact_fields(value, {"team_id", "token", "role", "feed", "scanner", "day"})
        _required(value, {"token", "day"})
        selectors: list[str] = []
        if "role" in value:
            role = value["role"]
            if not isinstance(role, str) or role not in {"feed", "scanner", "team"}:
                _fail("role must be feed, scanner, or team")
            selectors.append(role)
        elif "team_id" in value:
            # The simulator's established wire form identifies team-token
            # rotation by team_id and omits the redundant role field.
            selectors.append("team")
        if "feed" in value:
            selectors.append("feed")
        if "scanner" in value:
            selectors.append("scanner")
        if len(selectors) != 1:
            _fail("request must name exactly one token target")
        target = selectors[0]
        validate_token(value["token"])
        if target == "team":
            if "team_id" not in value:
                _fail("team token requires team_id")
            validate_id(value["team_id"], field="team_id")
        elif "team_id" in value:
            _fail("team_id is only valid for team tokens")
        validate_day(value["day"])
        return value
    if kind == "release":
        _exact_fields(value, {"ecosystem", "package", "version", "day", "requires"})
        _required(value, {"package", "version", "day"})
        ecosystem = validate_ecosystem(value.get("ecosystem", "plain"))
        package = validate_package(value["package"])
        validate_version(value["version"], ecosystem=ecosystem)
        validate_day(value["day"])
        value["requires"] = validate_requires(value.get("requires"), package=package, ecosystem=ecosystem)
        value["ecosystem"] = ecosystem
        return value
    if kind == "yank":
        _exact_fields(value, {"ecosystem", "package", "version", "day"})
        _required(value, {"package", "version", "day"})
        ecosystem = validate_ecosystem(value.get("ecosystem", "plain"))
        validate_package(value["package"])
        validate_version(value["version"], ecosystem=ecosystem)
        validate_day(value["day"])
        value["ecosystem"] = ecosystem
        return value
    if kind == "advisory":
        _exact_fields(value, {"advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood", "day"})
        _required(value, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"})
        validate_id(value["advisory_id"], field="advisory_id")
        ecosystem = validate_ecosystem(value.get("ecosystem", "plain"))
        validate_package(value["package"])
        if not isinstance(value["ranges"], list) or not 1 <= len(value["ranges"]) <= 10:
            _fail("ranges must contain 1 to 10 ranges")
        ranges = [validate_range(item, field=f"ranges[{i}]", ecosystem=ecosystem) for i, item in enumerate(value["ranges"])]
        validate_severity(value["severity"])
        validate_likelihood(value["likelihood"])
        validate_day(value["day"])
        value["ranges"] = ranges
        value["ecosystem"] = ecosystem
        return value
    if kind == "day":
        _exact_fields(value, {"day"})
        _required(value, {"day"})
        validate_day(value["day"])
        return value
    if kind == "exploited":
        _exact_fields(value, {"day", "since"})
        _required(value, {"day"})
        day = validate_day(value["day"])
        if "since" in value:
            since = validate_day(value["since"], field="since")
            if since > day:
                _fail("since must not be later than day")
        return value
    if kind == "amendment":
        _exact_fields(value, {"day", "ranges", "severity"})
        _required(value, {"day"})
        if "ranges" not in value and "severity" not in value:
            _fail("amendment requires ranges or severity")
        validate_day(value["day"])
        if "ranges" in value:
            if not isinstance(value["ranges"], list) or not 1 <= len(value["ranges"]) <= 10:
                _fail("ranges must contain 1 to 10 ranges")
            normalized_ranges = []
            for index, item in enumerate(value["ranges"]):
                item = _object(item, name=f"ranges[{index}]")
                _exact_fields(item, {"introduced", "fixed"}, name=f"ranges[{index}]")
                _required(item, {"introduced", "fixed"}, name=f"ranges[{index}]")
                normalized_ranges.append({"introduced": item["introduced"], "fixed": item["fixed"]})
            value["ranges"] = normalized_ranges
        if "severity" in value:
            validate_severity(value["severity"])
        return value
    if kind == "withdrawal":
        _exact_fields(value, {"day"})
        _required(value, {"day"})
        validate_day(value["day"])
        return value
    if kind == "acceptance":
        _exact_fields(value, {"deployment_id", "advisory_id", "until", "day"})
        _required(value, {"deployment_id", "advisory_id", "until", "day"})
        validate_id(value["deployment_id"], field="deployment_id")
        validate_id(value["advisory_id"], field="advisory_id")
        day = validate_day(value["day"])
        until = validate_day(value["until"], field="until")
        if until < day:
            _fail("until must be greater than or equal to day")
        return value
    if kind == "scan":
        _exact_fields(value, {"day", "packages"})
        _required(value, {"day", "packages"})
        validate_day(value["day"])
        _validate_packages(value["packages"])
        return value
    if kind == "change":
        _exact_fields(value, {"day", "criticality", "windows"})
        _required(value, {"day"})
        if "criticality" not in value and "windows" not in value:
            _fail("change requires criticality or windows")
        validate_day(value["day"])
        if "criticality" in value:
            validate_criticality(value["criticality"])
        if "windows" in value:
            validate_windows(value["windows"])
        return value
    if kind == "freeze":
        _exact_fields(value, {"deployment_id", "from", "until", "day"})
        _required(value, {"deployment_id", "from", "until", "day"})
        validate_id(value["deployment_id"], field="deployment_id")
        day = validate_day(value["day"])
        start = validate_day(value["from"], field="from")
        until = validate_day(value["until"], field="until")
        if start < day or until < start:
            _fail("freeze day range is invalid")
        return value
    if kind == "plan":
        _exact_fields(value, {"day", "slots"})
        _required(value, {"day", "slots"})
        validate_day(value["day"])
        validate_slots(value["slots"])
        return value
    _fail(f"unsupported contract body kind {kind!r}")


def _validate_query(kind: str, query: Mapping[str, Any]) -> dict[str, Any]:
    query = dict(query)
    if kind == "none":
        if query:
            _fail("query parameters are not allowed")
        return {}
    allowed = {"as_of"}
    if kind == "exposures":
        allowed |= {"deployment_id", "limit", "after", "ecosystem", "known"}
    elif kind != "history":
        _fail(f"unsupported contract query kind {kind!r}")
    else:
        allowed |= {"known"}
    _exact_fields(query, allowed, name="query")
    if "deployment_id" in query:
        validate_id(query["deployment_id"], field="deployment_id")
    if "limit" in query:
        raw = query["limit"]
        if isinstance(raw, str) and re.fullmatch(r"[0-9]+", raw):
            raw = int(raw)
        if not _is_int(raw) or not 1 <= raw <= 500:
            _fail("limit must be an integer from 1 to 500")
        query["limit"] = raw
    if "after" in query:
        after = query["after"]
        if not isinstance(after, str) or after.count("/") != 1:
            _fail("after must contain two ids joined by /")
        left, right = after.split("/")
        validate_id(left, field="after.deployment_id")
        validate_id(right, field="after.advisory_id")
    if "ecosystem" in query:
        query["ecosystem"] = validate_ecosystem(query["ecosystem"], field="query.ecosystem")
    if "as_of" in query:
        raw = query["as_of"]
        if isinstance(raw, str) and re.fullmatch(r"[0-9]+", raw):
            raw = int(raw)
        if not _is_int(raw) or raw < 0:
            _fail("as_of must be a non-negative integer")
        query["as_of"] = raw
    if "known" in query:
        if "as_of" not in query:
            _fail("known requires as_of")
        raw = query["known"]
        if isinstance(raw, str) and re.fullmatch(r"[0-9]+", raw):
            raw = int(raw)
        if not _is_int(raw) or raw < 0:
            _fail("known must be a non-negative integer")
        query["known"] = raw
    return query


def validate_request(
    method: str,
    path: str,
    headers: Mapping[str, str] | None,
    body: Any = None,
    query: str | Mapping[str, Any] | None = None,
    *,
    hooks: ContractHooks | None = None,
) -> Request:
    """Validate one HTTP request in the required observable order.

    The returned body is decoded JSON (or ``None`` for bodyless routes).  The
    integration layer should perform conflict/state work after this function,
    except that ``repeated_request`` and ``current_day`` hooks are available to
    preserve retry-before-stale ordering when desired.
    """
    headers = headers or {}
    hooks = hooks or ContractHooks()
    route = _match_route(method, path)
    principal: Principal | None = None
    if not route.public:
        if hooks.token_lookup is None:
            raise unauthenticated()
        principal = validate_authorization(headers, hooks.token_lookup)
        if principal.role not in route.allowed_roles:
            raise forbidden()
    # Path syntax is checked after auth/role and before body parsing.  Keeping
    # this out of _match_route is important: a malformed or unknown path id must
    # not disclose anything before an absent/unauthorised token is reported.
    for name, value in route.path_params.items():
        validate_id(value, field=name)
    if hooks.path_id_exists is not None:
        for name, value in route.path_params.items():
            if not hooks.path_id_exists(name, value, principal):
                raise not_found()
    decoded = _validate_body(route.body_kind, body)
    parsed_query = _validate_query(route.query_kind, parse_query(query))
    key = validate_idempotency_key(headers) if route.idempotent else None
    # A replay must short-circuit before stale-time and state checks.  The hook
    # may raise ContractError for key reuse, or return (status, body) for a saved
    # response; the latter becomes an explicit exception for the HTTP adapter.
    if key is not None and hooks.repeated_request is not None:
        replay = hooks.repeated_request(key, route.template, decoded, principal)
        if replay is not None:
            try:
                status, response_body = replay
            except (TypeError, ValueError):
                _fail("repeated_request hook must return (status, body) or None")
            raise IdempotencyReplay(status, response_body)
    if route.body_kind in {"tokens", "release", "yank", "advisory", "day", "exploited", "amendment", "withdrawal", "acceptance", "scan", "change", "freeze", "plan"}:
        day = decoded.get("day")
        if hooks.current_day is not None and day < hooks.current_day():
            raise ContractError("stale_time", "request day is older than accepted time", 409)
    return Request(route, principal, decoded, parsed_query, key)


def error_response(error: ContractError) -> tuple[int, dict[str, dict[str, str]]]:
    return error.status, error.envelope()


def release_response(package: str, version: str, day: int, *, ecosystem: str = "plain", requires: Any = None) -> dict[str, Any]:
    ecosystem = validate_ecosystem(ecosystem)
    package = validate_package(package)
    return {"release": {"ecosystem": ecosystem, "package": package, "version": validate_version(version, ecosystem=ecosystem), "day": validate_day(day), "requires": validate_requires(requires, package=package, ecosystem=ecosystem)}}


def token_response(team_id: str | None, day: int) -> dict[str, Any]:
    """Build the intentionally non-secret token rotation response."""
    if team_id is not None:
        validate_id(team_id, field="team_id")
    return {"token": {"team_id": team_id, "day": validate_day(day)}}


def advisory_response(advisory: Mapping[str, Any]) -> dict[str, Any]:
    value = _object(dict(advisory), name="advisory")
    _exact_fields(value, {"advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day", "amended_day", "withdrawn_day"}, name="advisory")
    _required(value, {"advisory_id", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day", "amended_day", "withdrawn_day"}, name="advisory")
    validate_id(value["advisory_id"], field="advisory_id")
    ecosystem = validate_ecosystem(value.get("ecosystem", "plain"))
    validate_package(value["package"])
    if not isinstance(value["ranges"], list):
        _fail("advisory.ranges must be a list")
    value["ranges"] = [validate_range(item, field="advisory.ranges", ecosystem=ecosystem) for item in value["ranges"]]
    value["ecosystem"] = ecosystem
    validate_severity(value["severity"])
    validate_likelihood(value["likelihood"])
    validate_day(value["published_day"])
    if value["exploited_day"] is not None:
        validate_day(value["exploited_day"], field="exploited_day")
    for name in ("amended_day", "withdrawn_day"):
        if value[name] is not None:
            validate_day(value[name], field=name)
    return {"advisory": value}


def deployment_response(deployment: Mapping[str, Any]) -> dict[str, Any]:
    value = _object(dict(deployment), name="deployment")
    _exact_fields(value, {"deployment_id", "team_id", "criticality", "windows", "packages", "last_scan_day"}, name="deployment")
    _required(value, {"deployment_id", "team_id", "criticality", "windows", "packages", "last_scan_day"}, name="deployment")
    validate_id(value["deployment_id"], field="deployment_id")
    validate_id(value["team_id"], field="team_id")
    validate_criticality(value["criticality"])
    validate_windows(value["windows"])
    _validate_packages(value["packages"])
    if value["last_scan_day"] is not None:
        validate_day(value["last_scan_day"], field="last_scan_day")
    return {"deployment": value}


def exposure_response(exposure: Mapping[str, Any]) -> dict[str, Any]:
    value = _object(dict(exposure), name="exposure")
    allowed = {"deployment_id", "advisory_id", "ecosystem", "package", "version", "via", "opened_day", "fix_by", "exploited", "overdue", "accepted_until"}
    _exact_fields(value, allowed, name="exposure")
    _required(value, allowed, name="exposure")
    validate_id(value["deployment_id"], field="deployment_id")
    validate_id(value["advisory_id"], field="advisory_id")
    ecosystem = validate_ecosystem(value.get("ecosystem", "plain"))
    validate_package(value["package"])
    validate_version(value["version"], ecosystem=ecosystem)
    value["ecosystem"] = ecosystem
    if not isinstance(value["via"], list) or any(not isinstance(item, str) for item in value["via"]):
        _fail("exposure.via must be a list of package names")
    validate_day(value["opened_day"], field="opened_day")
    validate_day(value["fix_by"], field="fix_by")
    if not isinstance(value["exploited"], bool) or not isinstance(value["overdue"], bool):
        _fail("exposure flags must be booleans")
    if value["accepted_until"] is not None:
        validate_day(value["accepted_until"], field="accepted_until")
    return value


def plan_response(plan: Mapping[str, Any]) -> dict[str, Any]:
    value = _object(dict(plan), name="plan")
    _exact_fields(value, {"day", "slots", "upgrades"}, name="plan")
    _required(value, {"day", "slots", "upgrades"}, name="plan")
    validate_day(value["day"])
    validate_slots(value["slots"])
    if not isinstance(value["upgrades"], list):
        _fail("plan.upgrades must be a list")
    upgrades = []
    seen: set[tuple[str, str]] = set()
    for index, item in enumerate(value["upgrades"]):
        item = _object(item, name=f"upgrades[{index}]")
        _exact_fields(item, {"deployment_id", "ecosystem", "package", "version"}, name=f"upgrades[{index}]")
        _required(item, {"deployment_id", "package", "version"}, name=f"upgrades[{index}]")
        deployment_id = validate_id(item["deployment_id"], field="deployment_id")
        ecosystem = validate_ecosystem(item.get("ecosystem", "plain"))
        package = validate_package(item["package"])
        version = validate_version(item["version"], ecosystem=ecosystem)
        if (deployment_id, ecosystem, package) in seen:
            _fail("plan has more than one upgrade for a deployment and package")
        seen.add((deployment_id, ecosystem, package))
        upgrades.append({"deployment_id": deployment_id, "ecosystem": ecosystem, "package": package, "version": version})
    value["upgrades"] = upgrades
    return {"plan": value}


def exposures_response(exposures: Sequence[Mapping[str, Any]], has_more: bool) -> dict[str, Any]:
    if not isinstance(has_more, bool):
        _fail("has_more must be a boolean")
    return {"exposures": [exposure_response(item) for item in exposures], "has_more": has_more}


def summary_response(day: int, open_exposures: int, overdue: int, exploited_open: int, risk: int) -> dict[str, int]:
    for name, value in (("day", day), ("open_exposures", open_exposures), ("overdue", overdue), ("exploited_open", exploited_open), ("risk", risk)):
        if not _is_int(value) or value < 0:
            _fail(f"summary.{name} must be a non-negative integer")
    return {"day": day, "open_exposures": open_exposures, "overdue": overdue, "exploited_open": exploited_open, "risk": risk}


__all__ = [
    "ContractError", "ContractHooks", "IdempotencyReplay", "Principal", "Request", "Route",
    "advisory_response", "compare_versions", "conflict", "deployment_response", "error_response",
    "exposure_response", "exposures_response", "parse_json_body", "parse_query",
    "parse_version", "plan_response", "release_response", "summary_response",
    "validate_authorization", "validate_id", "validate_idempotency_key", "validate_package",
    "unauthenticated", "validate_criticality", "validate_day", "validate_likelihood", "validate_range", "validate_request",
    "validate_severity", "validate_slots", "validate_token", "validate_version", "validate_windows",
    "version_in_range", "token_response", "validation", "not_found", "forbidden", "validate_requires",
]
