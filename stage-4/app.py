#!/usr/bin/env python3
"""Small, dependency-free HTTP implementation of the Stage 1 Exposure service."""
from __future__ import annotations

import copy
import hmac
import hashlib
import json
import os
import secrets
import re
import tempfile
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

try:
    import api_contract as contract
    from api_contract import parse_json_body as contract_parse_json_body
    from api_contract import parse_query as contract_parse_query
    from exposure import (build_plan as contract_build_plan,
                          transition_exposures as contract_transition_exposures,
                          replay_exposures as domain_replay_exposures,
                          accepted_until_for as domain_accepted_until,
                          deployment_frozen, parse_version as domain_parse_version,
                          compare_versions as domain_compare_versions,
                          summarize_exposures as domain_summarize_exposures,
                          version_text as domain_version_text,
                          exposure_record as domain_exposure_record,
                          reconstruct_deployment_as_of as domain_deployment_as_of)
except ImportError:  # pragma: no cover - allows running app.py from its own directory
    from stage_1 import api_contract as contract  # type: ignore
    from stage_1.api_contract import parse_json_body as contract_parse_json_body  # type: ignore
    from stage_1.api_contract import parse_query as contract_parse_query  # type: ignore
    from stage_1.exposure import build_plan as contract_build_plan  # type: ignore
    from stage_1.exposure import transition_exposures as contract_transition_exposures  # type: ignore
    domain_replay_exposures = None  # type: ignore
    domain_accepted_until = None  # type: ignore
    deployment_frozen = lambda deployment, day: False  # type: ignore
    domain_parse_version = None  # type: ignore
    domain_summarize_exposures = None  # type: ignore
    domain_version_text = None  # type: ignore
    domain_exposure_record = None  # type: ignore
    domain_deployment_as_of = None  # type: ignore


ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
VERSION_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$")
KEY_RE = re.compile(r"^.{1,200}$", re.DOTALL)
ECOSYSTEMS = ("plain", "wren", "heron", "crane")


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message


def fail(status: int, code: str, message: str) -> None:
    raise ApiError(status, code, message)


def err_body(exc: ApiError) -> dict[str, Any]:
    return {"error": {"code": exc.code, "message": exc.message}}


def is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def strict_obj(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        fail(422, "validation_failed", "body must be an object")
    return value


def fields(obj: dict[str, Any], required: set[str], allowed: set[str]) -> None:
    if set(obj) - allowed or not required <= set(obj):
        fail(422, "validation_failed", "invalid body fields")


def nonempty_string(value: Any) -> str:
    if not isinstance(value, str) or not value:
        fail(422, "validation_failed", "expected a non-empty string")
    return value


def parse_version(value: Any) -> tuple[int, int, int]:
    if not isinstance(value, str) or not VERSION_RE.fullmatch(value):
        fail(422, "validation_failed", "invalid version")
    return tuple(int(x) for x in value.split("."))  # type: ignore[return-value]


def version_text(version: tuple[int, int, int]) -> str:
    if isinstance(version, list):
        version = tuple(version)  # type: ignore[assignment]
    return ".".join(str(x) for x in version)


def valid_id(value: Any) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        fail(422, "validation_failed", "invalid id")
    return value


def valid_package(value: Any) -> str:
    if not isinstance(value, str) or not NAME_RE.fullmatch(value):
        fail(422, "validation_failed", "invalid package name")
    return value


def valid_day(value: Any, field: str = "day") -> int:
    if not is_int(value) or value < 0:
        fail(422, "validation_failed", f"{field} must be a non-negative integer")
    return value


def valid_windows(value: Any) -> list[int]:
    if not isinstance(value, list) or not value or any(not is_int(x) or x < 0 or x > 6 for x in value):
        fail(422, "validation_failed", "windows must contain days from 0 through 6")
    if len(set(value)) != len(value):
        fail(422, "validation_failed", "windows must be distinct")
    return list(value)


def valid_token(value: Any) -> str:
    return nonempty_string(value)


def in_range(version: tuple[int, int, int], rng: dict[str, Any]) -> bool:
    intro = rng["introduced"]
    fixed = rng["fixed"]
    if intro is not None:
        intro = tuple(intro)
    if fixed is not None:
        fixed = tuple(fixed)
    return (intro is None or version >= intro) and (fixed is None or version < fixed)


def jsonable_state(state: dict[str, Any]) -> dict[str, Any]:
    return copy.deepcopy(state)


def state_checksum(state: dict[str, Any]) -> str:
    encoded = json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    return hashlib.sha256(encoded).hexdigest()


class Store:
    """All state transitions are protected and persisted before their response."""

    def __init__(self, path: str):
        self.path = Path(path)
        self.export_key_path = Path(str(self.path) + ".export-key")
        self.lock = threading.RLock()
        self.export_key = self._load_export_key()
        self.state = self.empty_state()
        self.load()

    def _load_export_key(self) -> bytes:
        """Keep export provenance in a private, restart-durable sidecar."""
        self.export_key_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            value = self.export_key_path.read_bytes()
            if len(value) == 32:
                return value
        except OSError:
            pass
        value = secrets.token_bytes(32)
        fd, temporary = tempfile.mkstemp(prefix=".exposure-key-", dir=str(self.export_key_path.parent))
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(value)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.export_key_path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return value

    @staticmethod
    def empty_state() -> dict[str, Any]:
        return {
            "teams": {}, "deployments": {}, "tokens": {}, "token_history": [],
            "releases": {}, "advisories": {}, "exposures": {}, "exposure_history": [], "plans": {},
            "yanks": {}, "freezes": {},
            "changes": {}, "scans": {}, "acceptances": [], "events": [], "bootstrap": None,
            "idempotency": {}, "highest_day": 0,
            "as_of_floor": 0,
            "feed_token": None, "scanner_token": None, "ops_token": None,
        }

    @staticmethod
    def _normalize_state(state: dict[str, Any]) -> None:
        """Normalize tuple-shaped Stage 1 values after JSON load or import."""
        state.setdefault("exposure_history", [])
        state.setdefault("yanks", {})
        state.setdefault("freezes", {})
        state.setdefault("as_of_floor", 0)
        state.setdefault("acceptances", [])
        state.setdefault("events", [])
        state.setdefault("bootstrap", None)
        for releases in state.get("releases", {}).values():
            if not isinstance(releases, dict):
                continue
            for text, version in list(releases.items()):
                if isinstance(version, dict):
                    version.setdefault("version", text)
                    version.setdefault("yanked", False)
                    version.setdefault("requires", [])
                else:
                    releases[text] = {"version": text, "day": 0, "yanked": False, "requires": []}
        for dep in state.get("deployments", {}).values():
            packages = dep.get("packages", {})
            if isinstance(packages, dict):
                normalized = {}
                for package, value in packages.items():
                    if isinstance(value, dict):
                        normalized[package] = value
                    else:
                        normalized["plain\x00" + package] = {"ecosystem": "plain", "package": package,
                                                              "version": version_text(tuple(value) if isinstance(value, (tuple, list)) else parse_version(value))}
                dep["packages"] = normalized
        for adv in state.get("advisories", {}).values():
            adv.setdefault("ecosystem", "plain")
            adv.setdefault("amended_day", None)
            adv.setdefault("withdrawn_day", None)
            initial_ranges = copy.deepcopy(adv.get("initial_ranges", adv.get("ranges", [])))
            initial_severity = adv.get("initial_severity", adv.get("severity", 0))
            adv.setdefault("initial_ranges", initial_ranges)
            adv.setdefault("initial_severity", initial_severity)
            history = adv.get("history") or []
            amendments = adv.get("amendments")
            if amendments is None:
                amendments = []
                for item in history:
                    if not isinstance(item, dict) or item.get("day") == adv.get("published_day", 0):
                        continue
                    record = {"day": item.get("day")}
                    if "ranges" in item:
                        record["ranges"] = copy.deepcopy(item["ranges"])
                    if "severity" in item:
                        record["severity"] = item["severity"]
                    if is_int(record.get("day")):
                        amendments.append(record)
            adv["amendments"] = amendments
            adv.setdefault("withdrawals", ([{"day": adv["withdrawn_day"]}]
                                             if is_int(adv.get("withdrawn_day")) else []))
            adv.setdefault("exploit_events", [])
            adv.setdefault("history", [{"day": adv.get("published_day", 0),
                                         "ranges": copy.deepcopy(initial_ranges),
                                         "severity": initial_severity,
                                         "withdrawn_day": None}])
            for rng in adv.get("ranges", []):
                if isinstance(rng.get("introduced"), (tuple, list)):
                    rng["introduced"] = version_text(tuple(rng["introduced"]))
                if isinstance(rng.get("fixed"), (tuple, list)):
                    rng["fixed"] = version_text(tuple(rng["fixed"]))
        for exposure in state.get("exposures", {}).values():
            exposure.setdefault("ecosystem", "plain")
            exposure.setdefault("via", [])
            exposure.setdefault("history", [])
            exposure.setdefault("accepted_until", None)
            if isinstance(exposure.get("version"), (tuple, list)):
                exposure["version"] = version_text(tuple(exposure["version"]))

    def load(self) -> None:
        with self.lock:
            if not self.path.exists():
                return
            try:
                data = json.loads(self.path.read_text())
                if not isinstance(data, dict) or data.get("format") not in {"exposure-stage-1", "exposure-stage-2", "exposure-stage-3", "exposure-stage-4"}:
                    raise ValueError("bad state")
                state = data.get("state")
                if not isinstance(state, dict):
                    raise ValueError("bad state")
                self.state = state
            except Exception:
                # An interrupted first write should not make a fresh service unusable.
                self.state = self.empty_state()
            # JSON has no tuples; normalize version-bearing fields after restart.
            self._normalize_state(self.state)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"format": "exposure-stage-4", "version": 4, "state": jsonable_state(self.state)}
        fd, tmp = tempfile.mkstemp(prefix=".exposure-", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(payload, stream, separators=(",", ":"), sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
            dir_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def export_signature(self, state: dict[str, Any]) -> str:
        encoded = json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
        return hmac.new(self.export_key, encoded, hashlib.sha256).hexdigest()


class ExposureService:
    def __init__(self, store: Store):
        self.store = store

    # ---------- response/idempotency plumbing ----------
    def response(self, status: int, body: Any = None) -> tuple[int, Any]:
        return status, body

    def cached_or_key(self, caller: str, key: str, path: str, body: Any) -> tuple[int, Any] | None:
        records = self.store.state["idempotency"].setdefault(caller, {})
        if key not in records:
            return None
        record = records[key]
        if record["path"] != path or record["body"] != body:
            fail(409, "idempotency_key_reuse", "idempotency key was used for another request")
        return record["status"], record["body_response"]

    def remember(self, caller: str, key: str, path: str, body: Any, result: tuple[int, Any]) -> tuple[int, Any]:
        self.store.state["idempotency"].setdefault(caller, {})[key] = {
            "path": path, "body": copy.deepcopy(body), "status": result[0],
            "body_response": copy.deepcopy(result[1]),
        }
        self.store.save()
        return result

    def mutation(self, caller: str, key: str | None, path: str, body: Any, action):
        with self.store.lock:
            if key is not None:
                cached = self.cached_or_key(caller, key, path, body)
                if cached is not None:
                    return cached
            try:
                result = action()
            except ApiError as exc:
                if key is None:
                    raise
                result = (exc.status, err_body(exc))
            except contract.ContractError as exc:
                if key is None:
                    raise
                result = contract.error_response(exc)
            if result[0] < 400:
                previous_caller = getattr(self, "_event_caller", None)
                self._event_caller = caller
                try:
                    self.record_event(path, body)
                finally:
                    self._event_caller = previous_caller
            if key is not None:
                return self.remember(caller, key, path, body, result)
            self.store.save()
            return result

    def record_event(self, path: str, body: Mapping[str, Any]) -> None:
        """Record accepted mutations for Stage 4 known-time replay."""
        day = body.get("day") if isinstance(body, Mapping) else None
        if not is_int(day):
            return
        self.store.state.setdefault("events", []).append({
            "sequence": len(self.store.state.get("events", [])),
            "path": path,
            "day": day,
            "caller": getattr(self, "_event_caller", None),
            "body": copy.deepcopy(dict(body)),
        })

    def check_day(self, day: int) -> None:
        if day < self.store.state["highest_day"]:
            fail(409, "stale_time", "day is older than the highest accepted day")

    def accept_day(self, day: int) -> None:
        if day > self.store.state["highest_day"]:
            self.store.state["highest_day"] = day

    # ---------- auth and validation ----------
    def authenticate(self, token: str | None) -> tuple[str, str | None]:
        if not token or token not in self.store.state["tokens"]:
            fail(401, "unauthenticated", "missing or unknown token")
        caller = self.store.state["tokens"][token]
        return caller["role"], caller.get("team_id")

    def authorize(self, token: str | None, allowed: set[str]) -> tuple[str, str | None, str]:
        role, team_id = self.authenticate(token)
        if role not in allowed:
            fail(403, "forbidden", "caller is not allowed to make this call")
        return role, team_id, ("team:" + team_id if role == "team" else role)

    @staticmethod
    def idempotency_key(headers: dict[str, str]) -> str:
        key = headers.get("idempotency-key")
        if key is None or not KEY_RE.fullmatch(key):
            fail(422, "validation_failed", "missing or invalid Idempotency-Key")
        return key

    @staticmethod
    def route_template(path: str) -> str:
        if re.fullmatch(r"/advisories/[^/]+/(?:amendments|withdrawal|exploited)", path):
            suffix = path.rsplit("/", 1)[-1]
            return "/advisories/{advisory_id}/" + suffix
        if re.fullmatch(r"/advisories/[^/]+/exploited", path):
            return "/advisories/{advisory_id}/exploited"
        if re.fullmatch(r"/advisories/[^/]+", path):
            return "/advisories/{advisory_id}"
        if re.fullmatch(r"/deployments/[^/]+/scans", path):
            return "/deployments/{deployment_id}/scans"
        if re.fullmatch(r"/deployments/[^/]+/changes", path):
            return "/deployments/{deployment_id}/changes"
        if re.fullmatch(r"/deployments/[^/]+", path):
            return "/deployments/{deployment_id}"
        return path

    def validate_contract(self, method: str, path: str, headers: dict[str, str],
                          raw_body: bytes | None, query: str | None) -> contract.Request:
        def token_lookup(raw_token: str) -> contract.Principal | None:
            caller = self.store.state["tokens"].get(raw_token)
            if caller is None:
                return None
            return contract.Principal(caller["role"], caller.get("team_id"))

        def path_id_exists(name: str, value: str, principal: contract.Principal | None) -> bool:
            if name == "deployment_id":
                dep = self.store.state["deployments"].get(value)
                return dep is not None and not (
                    principal is not None and principal.role == "team" and dep["team_id"] != principal.team_id
                )
            if name == "advisory_id":
                return value in self.store.state["advisories"]
            return True

        def repeated_request(key: str, route: str, decoded: Any,
                             principal: contract.Principal | None) -> Any:
            if principal is None:
                return None
            caller = "team:" + principal.team_id if principal.role == "team" else principal.role
            record = self.store.state["idempotency"].get(caller, {}).get(key)
            if record is None:
                return None
            same_route = self.route_template(record["path"]) == route
            if not same_route or record["body"] != decoded:
                raise contract.conflict("idempotency_key_reuse", "idempotency key was used for another request")
            raise contract.IdempotencyReplay(record["status"], record["body_response"])

        # The service mutation path owns stale-time handling because a first stale
        # refusal must itself be persisted for an idempotent retry. Contract
        # validation still performs all syntax, auth, permission, path, semantic,
        # query, and key checks before that state-dependent step.
        try:
            return contract.validate_request(
                method, path, headers, body=raw_body if method == "POST" else None,
                query=query, hooks=contract.ContractHooks(
                    token_lookup=token_lookup,
                    path_id_exists=path_id_exists,
                    repeated_request=repeated_request,
                )
            )
        except contract.ContractError as exc:
            # The pure contract module has no caller/state context while
            # matching an unknown route. Apply the public ordering here:
            # authenticate first, then report an authorized unknown route as
            # not_found without inspecting its body.
            if exc.code == "validation_failed" and exc.message == "unknown route or method":
                contract.validate_authorization(headers, token_lookup)
                raise contract.not_found("route not found")
            raise

    def check_route_deployment(self, deployment_id: str, role: str, team_id: str | None) -> dict[str, Any]:
        dep = self.store.state["deployments"].get(deployment_id)
        if dep is None:
            fail(404, "not_found", "deployment not found")
        if role == "team" and dep["team_id"] != team_id:
            fail(404, "not_found", "deployment not found")
        return dep

    def parse_body(self, raw: bytes) -> dict[str, Any]:
        try:
            return strict_obj(contract_parse_json_body(raw))
        except ApiError:
            raise
        except Exception:
            fail(422, "validation_failed", "malformed JSON body")

    @staticmethod
    def ecosystem(value: Any = "plain") -> str:
        if value is None:
            return "plain"
        if value not in ECOSYSTEMS:
            fail(422, "validation_failed", "invalid ecosystem")
        return value

    @staticmethod
    def package_key(ecosystem: str, package: str) -> str:
        return ecosystem + "\x00" + package

    @staticmethod
    def package_record(ecosystem: str, package: str, version: str) -> dict[str, Any]:
        return {"ecosystem": ecosystem, "package": package, "version": version}

    def release_records(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for key, versions in self.store.state["releases"].items():
            if "\x00" in key:
                ecosystem, package = key.split("\x00", 1)
            else:
                ecosystem, package = "plain", key
            for text, record in versions.items():
                if isinstance(record, dict):
                    result.append({"ecosystem": ecosystem, "package": package, "version": record.get("version", text),
                                   "day": record.get("day", 0), "yanked": record.get("yanked", False),
                                   "requires": copy.deepcopy(record.get("requires", []))})
                else:
                    result.append({"ecosystem": ecosystem, "package": package, "version": text, "day": 0, "yanked": False, "requires": []})
        return result

    def package_records(self, dep: dict[str, Any]) -> list[dict[str, Any]]:
        result = []
        for key, value in dep.get("packages", {}).items():
            if isinstance(value, dict):
                result.append(self.package_record(value.get("ecosystem", key.split("\x00", 1)[0] if "\x00" in key else "plain"),
                                                  value.get("package", key.split("\x00", 1)[-1]), value["version"]))
            else:
                result.append(self.package_record("plain", key, domain_version_text(tuple(value)) if domain_version_text else version_text(tuple(value))))
        return sorted(result, key=lambda item: (item["ecosystem"], item["package"]))

    # ---------- reset/import ----------
    def reset(self, body: dict[str, Any]) -> tuple[int, Any]:
        fields(body, {"teams", "deployments", "feed_token", "scanner_token", "ops_token"},
               {"teams", "deployments", "feed_token", "scanner_token", "ops_token"})
        teams_raw, deps_raw = body["teams"], body["deployments"]
        if not isinstance(teams_raw, list) or not isinstance(deps_raw, list):
            fail(422, "validation_failed", "teams and deployments must be lists")
        teams: dict[str, Any] = {}
        tokens: dict[str, Any] = {}
        history: list[str] = []
        for item in teams_raw:
            item = strict_obj(item)
            fields(item, {"team_id", "token"}, {"team_id", "token"})
            team_id = valid_id(item["team_id"])
            token = valid_token(item["token"])
            if team_id in teams or token in tokens:
                fail(422, "validation_failed", "team ids and tokens must be unique")
            teams[team_id] = {"team_id": team_id, "token": token}
            tokens[token] = {"role": "team", "team_id": team_id}
            history.append(token)
        deployments: dict[str, Any] = {}
        for item in deps_raw:
            item = strict_obj(item)
            fields(item, {"deployment_id", "team_id", "criticality", "windows"},
                   {"deployment_id", "team_id", "criticality", "windows"})
            dep_id, team_id = valid_id(item["deployment_id"]), valid_id(item["team_id"])
            if dep_id in deployments or team_id not in teams:
                fail(422, "validation_failed", "invalid deployment reference")
            if not is_int(item["criticality"]) or not 1 <= item["criticality"] <= 5:
                fail(422, "validation_failed", "invalid criticality")
            windows = valid_windows(item["windows"])
            deployments[dep_id] = {
                "deployment_id": dep_id, "team_id": team_id,
                "criticality": item["criticality"], "windows": windows,
                "packages": {}, "freezes": [], "last_scan_day": None,
                "metadata_history": [{"day": 0, "criticality": item["criticality"], "windows": windows}],
            }
        top_tokens = []
        for key in ("feed_token", "scanner_token", "ops_token"):
            token = valid_token(body[key])
            if token in tokens or token in top_tokens:
                fail(422, "validation_failed", "tokens must be unique")
            top_tokens.append(token)
        new = self.store.empty_state()
        new.update({"teams": teams, "deployments": deployments, "tokens": tokens,
                    "token_history": history + top_tokens, "feed_token": body["feed_token"],
                    "scanner_token": body["scanner_token"], "ops_token": body["ops_token"]})
        new["tokens"][body["feed_token"]] = {"role": "feed", "team_id": None}
        new["tokens"][body["scanner_token"]] = {"role": "scanner", "team_id": None}
        new["tokens"][body["ops_token"]] = {"role": "ops", "team_id": None}
        new["bootstrap"] = {
            "teams": copy.deepcopy(new["teams"]),
            "deployments": copy.deepcopy(new["deployments"]),
            "tokens": copy.deepcopy(new["tokens"]),
            "token_history": copy.deepcopy(new["token_history"]),
            "feed_token": new["feed_token"],
            "scanner_token": new["scanner_token"],
            "ops_token": new["ops_token"],
        }
        self.store.state = new
        return 204, None

    def export(self) -> dict[str, Any]:
        with self.store.lock:
            state = jsonable_state(self.store.state)
            return {"format": "exposure-stage-4", "version": 4, "state": state,
                    "checksum": state_checksum(state),
                    "signature": self.store.export_signature(state)}

    def import_state(self, body: dict[str, Any]) -> tuple[int, Any]:
        if (set(body) != {"format", "version", "state", "checksum", "signature"} or
                body.get("format") not in {"exposure-stage-1", "exposure-stage-2", "exposure-stage-3", "exposure-stage-4"} or
                (body.get("format") == "exposure-stage-1" and body.get("version") != 1) or
                (body.get("format") == "exposure-stage-2" and body.get("version") != 2) or
                (body.get("format") == "exposure-stage-3" and body.get("version") != 3) or
                (body.get("format") == "exposure-stage-4" and body.get("version") != 4) or
                not isinstance(body.get("state"), dict) or
                body.get("checksum") != state_checksum(body["state"])):
            fail(422, "validation_failed", "invalid export document")
        if body.get("format") in {"exposure-stage-2", "exposure-stage-3"} and not isinstance(body.get("signature"), str):
            fail(422, "validation_failed", "invalid export document")
        # Export keys are instance-local. Cross-service Stage 2/3 compatibility
        # therefore relies on the checksum; Stage 4 exports retain strict HMAC
        # verification for same-service durability and forgery protection.
        if body.get("format") == "exposure-stage-4" and not hmac.compare_digest(body["signature"], self.store.export_signature(body["state"])):
            fail(422, "validation_failed", "invalid export document")
        candidate = body["state"]
        required = set(self.store.empty_state())
        optional_legacy = {"yanks", "freezes", "as_of_floor", "acceptances", "events", "bootstrap"}
        if not required - optional_legacy <= set(candidate) or set(candidate) - required - {"as_of_floor", "acceptances", "events", "bootstrap"}:
            fail(422, "validation_failed", "invalid export document")
        # The magic/shape check and these basic invariants prevent foreign state from being adopted.
        if not isinstance(candidate["highest_day"], int) or candidate["highest_day"] < 0:
            fail(422, "validation_failed", "invalid export document")
        if not isinstance(candidate["teams"], dict) or not isinstance(candidate["deployments"], dict):
            fail(422, "validation_failed", "invalid export document")
        normalized = copy.deepcopy(candidate)
        self.store._normalize_state(normalized)
        if body.get("format") in {"exposure-stage-2", "exposure-stage-3"}:
            if normalized.get("acceptances") or any(
                adv.get("amended_day") is not None or adv.get("withdrawn_day") is not None
                for adv in normalized.get("advisories", {}).values()
            ):
                fail(422, "validation_failed", "invalid export document")
            normalized["as_of_floor"] = normalized["highest_day"]
        self.store.state = normalized
        return 204, None

    # ---------- domain operations ----------
    def deployment_view(self, dep: dict[str, Any], as_of: int | None = None) -> dict[str, Any]:
        shown = self.deployment_at(dep, as_of) if as_of is not None else dep
        return {"deployment_id": dep["deployment_id"], "team_id": dep["team_id"],
                "criticality": shown["criticality"], "windows": list(shown["windows"]),
                "packages": shown["packages"] if as_of is not None else self.package_records(dep),
                "last_scan_day": shown["last_scan_day"]}

    def advisory_view(self, advisory: dict[str, Any]) -> dict[str, Any]:
        return {"advisory_id": advisory["advisory_id"], "ecosystem": advisory.get("ecosystem", "plain"), "package": advisory["package"],
                "ranges": [{"introduced": r["introduced"], "fixed": r["fixed"]} for r in advisory["ranges"]],
                "severity": advisory["severity"], "likelihood": advisory["likelihood"],
                "published_day": advisory["published_day"], "exploited_day": advisory["exploited_day"],
                "amended_day": advisory.get("amended_day"), "withdrawn_day": advisory.get("withdrawn_day")}

    def criticality_at(self, dep: dict[str, Any], day: int) -> int:
        value = dep["metadata_history"][0]["criticality"]
        for change in dep["metadata_history"]:
            if change["day"] <= day:
                value = change["criticality"]
            else:
                break
        return value

    def matches(self, dep: dict[str, Any], advisory: dict[str, Any]) -> bool:
        ecosystem = advisory.get("ecosystem", "plain")
        value = dep["packages"].get(self.package_key(ecosystem, advisory["package"]))
        return value is not None and any(contract.version_in_range(value["version"], rng, ecosystem=ecosystem) for rng in advisory["ranges"])

    def logic_deployment(self, dep: dict[str, Any]) -> dict[str, Any]:
        scans = []
        for scan in self.store.state.get("scans", {}).get(dep["deployment_id"], []):
            scan = copy.deepcopy(scan)
            packages = scan.get("packages", [])
            if isinstance(packages, dict):
                packages = list(packages.values())
            scan["packages"] = packages
            scans.append(scan)
        return {
            "deployment_id": dep["deployment_id"],
            "criticality": dep["criticality"],
            "windows": list(dep["windows"]),
            "initial_criticality": dep["metadata_history"][0]["criticality"],
            "initial_windows": list(dep["metadata_history"][0]["windows"]),
            "changes": [
                {"day": item["day"], "criticality": item["criticality"], "windows": list(item["windows"])}
                for item in dep["metadata_history"][1:]
            ],
            "packages": self.package_records(dep),
            "scans": scans,
        }

    def logic_advisories(self) -> dict[str, Any]:
        return {
            advisory_id: {
                "advisory_id": advisory["advisory_id"], "ecosystem": advisory.get("ecosystem", "plain"), "package": advisory["package"],
                "ranges": [{"introduced": r["introduced"], "fixed": r["fixed"]}
                           for r in advisory["ranges"]],
                "severity": advisory["severity"], "likelihood": advisory.get("likelihood", 0),
                "published_day": advisory.get("published_day", 0),
                "initial_ranges": copy.deepcopy(advisory.get("initial_ranges", advisory["ranges"])),
                "initial_severity": advisory.get("initial_severity", advisory["severity"]),
                "amendments": copy.deepcopy(advisory.get("amendments", [])),
                "withdrawals": copy.deepcopy(advisory.get("withdrawals", [])),
                "exploit_events": copy.deepcopy(advisory.get("exploit_events", [])),
                "exploited_day": advisory["exploited_day"],
                "amended_day": advisory.get("amended_day"), "withdrawn_day": advisory.get("withdrawn_day"),
            }
            for advisory_id, advisory in self.store.state["advisories"].items()
        }

    def logic_releases(self) -> list[dict[str, Any]]:
        return self.release_records()

    def query_day(self, query: dict[str, Any]) -> int:
        day = query.get("as_of", self.store.state["highest_day"])
        if day < self.store.state.get("as_of_floor", 0) or day > self.store.state["highest_day"]:
            fail(422, "validation_failed", "as_of is outside the accepted day range")
        if "known" in query:
            known = query["known"]
            if known < day or known > self.store.state["highest_day"]:
                fail(422, "validation_failed", "known is outside the accepted day range")
        return day

    def known_state(self, known: int) -> dict[str, Any]:
        """Rebuild state as known after the last request accepted on ``known``.

        Stage 4's ``known`` boundary is acceptance order, not merely event day:
        once the first request with a later day was accepted, later-arriving
        events carrying an older day are outside that view.
        """
        bootstrap = self.store.state.get("bootstrap")
        if not isinstance(bootstrap, dict):
            return copy.deepcopy(self.store.state)
        state = self.store.empty_state()
        state.update(copy.deepcopy(bootstrap))
        state["bootstrap"] = copy.deepcopy(bootstrap)
        state["events"] = []
        state["idempotency"] = {}
        state["highest_day"] = 0
        state["as_of_floor"] = self.store.state.get("as_of_floor", 0)
        temporary = object.__new__(Store)
        temporary.path = Path("/dev/null")
        temporary.export_key_path = Path("/dev/null")
        temporary.lock = threading.RLock()
        temporary.export_key = self.store.export_key
        temporary.state = state
        temporary.save = lambda: None  # type: ignore[method-assign]
        replay = ExposureService(temporary)
        for index, event in enumerate(self.store.state.get("events", [])):
            event_day = event.get("day")
            if is_int(event_day) and event_day > known:
                break
            caller = event.get("caller")
            if not isinstance(caller, str):
                continue
            if caller.startswith("team:"):
                team_id = caller.split(":", 1)[1]
                token = temporary.state.get("teams", {}).get(team_id, {}).get("token")
            else:
                token = temporary.state.get(caller + "_token")
            if not isinstance(token, str):
                continue
            event_path = event.get("path")
            event_body = event.get("body")
            if not isinstance(event_path, str) or not isinstance(event_body, dict):
                continue
            try:
                replay.handle_post(event_path, copy.deepcopy(event_body),
                                   {"idempotency-key": f"known-{index}"}, token)
            except Exception:
                # Events are recorded only after a successful mutation. Legacy
                # exports may lack caller metadata; those are simply omitted.
                continue
        Store._normalize_state(temporary.state)
        return temporary.state

    def view_service(self, query: dict[str, Any]) -> "ExposureService":
        self.query_day(query)
        if "known" not in query:
            return self
        state = self.known_state(query["known"])
        temporary = object.__new__(Store)
        temporary.path = Path("/dev/null")
        temporary.export_key_path = Path("/dev/null")
        temporary.lock = threading.RLock()
        temporary.export_key = self.store.export_key
        temporary.state = state
        temporary.save = lambda: None  # type: ignore[method-assign]
        return ExposureService(temporary)

    def deployment_at(self, dep: dict[str, Any], day: int) -> dict[str, Any]:
        logic = self.logic_deployment(dep)
        if domain_deployment_as_of is not None:
            return domain_deployment_as_of(logic, day)
        return {"deployment_id": dep["deployment_id"], "team_id": dep["team_id"],
                "criticality": self.criticality_at(dep, day), "windows": list(dep["windows"]),
                "packages": self.package_records(dep), "last_scan_day": dep.get("last_scan_day")}

    def historical_exposures(self, day: int) -> list[dict[str, Any]]:
        """Replay observable scan/advisory/release events through ``day``."""
        if domain_replay_exposures is not None:
            advisories = self.logic_advisories()
            deployments = {dep_id: self.logic_deployment(dep)
                           for dep_id, dep in self.store.state["deployments"].items()}
            current = domain_replay_exposures(deployments, advisories,
                                              self.logic_releases(), day)
            return [domain_exposure_record(item, advisories[item.advisory_id], day,
                                           deployments[item.deployment_id],
                                           self.logic_releases(),
                                           self.store.state.get("acceptances", []))
                    for item in current]
        events: set[int] = set()
        for dep_id, scans in self.store.state.get("scans", {}).items():
            for scan in scans if isinstance(scans, list) else ():
                if is_int(scan.get("day")) and scan["day"] <= day:
                    events.add(scan["day"])
        for advisory in self.store.state["advisories"].values():
            if is_int(advisory.get("published_day")) and advisory["published_day"] <= day:
                events.add(advisory["published_day"])
        for release in self.logic_releases():
            if is_int(release.get("day")) and release["day"] <= day:
                events.add(release["day"])
        for exposure in self.store.state.get("exposures", {}).values():
            if is_int(exposure.get("opened_day")) and exposure["opened_day"] <= day:
                events.add(exposure["opened_day"])
        if not events:
            return []
        current: dict[Any, Any] = {}
        releases = self.logic_releases()
        for event_day in sorted(events):
            deployments = {dep_id: self.deployment_at(dep, event_day)
                           for dep_id, dep in self.store.state["deployments"].items()}
            advisories = {adv_id: adv for adv_id, adv in self.store.state["advisories"].items()
                          if adv.get("published_day", 0) <= event_day}
            event_releases = [release for release in releases if release.get("day", 0) <= event_day]
            transition = contract_transition_exposures(current, deployments, advisories, event_day, event_releases)
            current = transition.open_exposures
        result = []
        for exposure in current.values():
            value = exposure.as_dict(day=day, advisory=self.store.state["advisories"][exposure.advisory_id])
            result.append(value)
        return sorted(result, key=lambda item: (item["deployment_id"], item["advisory_id"]))

    def sync_exposures(self, day: int, deployment_ids: set[str] | None = None) -> None:
        if domain_replay_exposures is not None:
            advisories = self.logic_advisories()
            deployments = {dep_id: self.logic_deployment(dep)
                           for dep_id, dep in self.store.state["deployments"].items()}
            current = domain_replay_exposures(deployments, advisories,
                                              self.logic_releases(),
                                              max(day, self.store.state.get("highest_day", day)))
            selected = deployment_ids or set(deployments)
            for item in current:
                if item.deployment_id not in selected:
                    continue
                key = item.deployment_id + "\x00" + item.advisory_id
                self.store.state["exposures"][key] = {
                    "deployment_id": item.deployment_id, "advisory_id": item.advisory_id,
                    "ecosystem": item.ecosystem, "package": item.package, "version": item.version,
                    "opened_day": item.opened_day, "fix_by": item.fix_by, "closed_day": None,
                    "via": list(item.via), "history": [copy.deepcopy(entry) for entry in item.history],
                    "accepted_until": domain_accepted_until(item, advisories[item.advisory_id],
                                                             max(day, self.store.state.get("highest_day", day)),
                                                             self.store.state.get("acceptances", [])),
                }
            for key in list(self.store.state["exposures"]):
                if self.store.state["exposures"][key].get("deployment_id") in selected and not any(
                        item.deployment_id + "\x00" + item.advisory_id == key for item in current):
                    self.store.state["exposures"].pop(key, None)
            return
        deps = self.store.state["deployments"]
        selected = deployment_ids or set(deps)
        selected_deps = {dep_id: self.logic_deployment(deps[dep_id]) for dep_id in selected}
        advisories = self.logic_advisories()
        current = {
            key: {
                **exposure,
                "version": exposure["version"],
                "ecosystem": exposure.get("ecosystem", "plain"),
            }
            for key, exposure in self.store.state["exposures"].items()
            if exposure["deployment_id"] in selected
        }
        transition = contract_transition_exposures(current, selected_deps, advisories, day, self.logic_releases())
        for closed in transition.closed_exposures:
            record = {
                "deployment_id": closed.deployment_id, "advisory_id": closed.advisory_id,
                "ecosystem": closed.ecosystem, "package": closed.package, "version": closed.version,
                "opened_day": closed.opened_day, "fix_by": closed.fix_by,
                "closed_day": closed.closed_day, "via": list(closed.via),
            }
            self.store.state["exposure_history"].append(record)
            self.store.state["exposures"].pop(closed.deployment_id + "\x00" + closed.advisory_id, None)
        for key, exposure in transition.open_exposures.items():
            self.store.state["exposures"][key[0] + "\x00" + key[1]] = {
                "deployment_id": exposure.deployment_id, "advisory_id": exposure.advisory_id,
                "ecosystem": exposure.ecosystem, "package": exposure.package, "version": exposure.version,
                "opened_day": exposure.opened_day, "fix_by": exposure.fix_by,
                "closed_day": None, "via": list(exposure.via), "history": [],
            }

    @staticmethod
    def fix_window(severity: int) -> int:
        if severity >= 90: return 7
        if severity >= 70: return 30
        if severity >= 40: return 90
        return 180

    def exposure_view(self, exposure: dict[str, Any], day: int, deployment: dict[str, Any] | None = None) -> dict[str, Any]:
        adv = self.store.state["advisories"][exposure["advisory_id"]]
        if deployment is not None and domain_exposure_record is not None:
            return domain_exposure_record(
                exposure, self.logic_advisories()[exposure["advisory_id"]], day,
                deployment, self.logic_releases(), self.store.state.get("acceptances", [])
            )
        accepted = [item["until"] for item in self.store.state.get("acceptances", [])
                    if item.get("deployment_id") == exposure["deployment_id"]
                    and item.get("advisory_id") == exposure["advisory_id"]
                    and item.get("from", 0) <= day <= item.get("until", -1)]
        accepted_until = max(accepted) if accepted else None
        return {"deployment_id": exposure["deployment_id"], "advisory_id": exposure["advisory_id"],
                "ecosystem": exposure.get("ecosystem", "plain"), "package": exposure["package"], "version": exposure["version"],
                "via": list(exposure.get("via", [])), "opened_day": exposure["opened_day"], "fix_by": exposure["fix_by"],
                "exploited": adv["exploited_day"] is not None and adv["exploited_day"] <= day,
                "overdue": False if accepted_until is not None else day > exposure["fix_by"],
                "accepted_until": accepted_until}

    def risk_weight(self, exposure: dict[str, Any], day: int) -> int:
        dep = self.store.state["deployments"][exposure["deployment_id"]]
        adv = self.store.state["advisories"][exposure["advisory_id"]]
        if domain_exposure_record is not None:
            advisories = self.logic_advisories()
            if domain_accepted_until(exposure, advisories[exposure["advisory_id"]], day,
                                     self.store.state.get("acceptances", [])) is not None:
                return 0
        elif any(item.get("deployment_id") == exposure["deployment_id"]
                 and item.get("advisory_id") == exposure["advisory_id"]
                 and item.get("from", 0) <= day <= item.get("until", -1)
                 for item in self.store.state.get("acceptances", [])):
            return 0
        weight = self.criticality_at(dep, day) * adv["severity"]
        if adv["exploited_day"] is not None and adv["exploited_day"] <= day:
            weight *= 10
        if day > exposure["fix_by"]:
            weight *= 5
        return weight

    def plan_action(self, day: int, slots: int) -> tuple[int, Any]:
        if str(day) in self.store.state["plans"]:
            fail(409, "already_planned", "a plan already exists for this day")
        deployments = {dep_id: self.logic_deployment(dep) for dep_id, dep in self.store.state["deployments"].items()}
        advisories = self.logic_advisories()
        exposures = [{**exposure, "version": exposure["version"], "ecosystem": exposure.get("ecosystem", "plain")}
                     for exposure in self.store.state["exposures"].values()]
        upgrades = [upgrade.as_dict() for upgrade in contract_build_plan(
            slots, exposures, deployments, advisories, self.logic_releases(), day,
            yanked={(item["ecosystem"], item["package"], item["version"]): item.get("yanked", False) for item in self.release_records()},
            frozen=lambda dep_id, target_day: deployment_frozen(self.store.state["deployments"][dep_id], target_day),
            acceptances=self.store.state.get("acceptances", []),
        )]
        plan = {"day": day, "slots": slots, "upgrades": upgrades}
        self.store.state["plans"][str(day)] = plan
        self.accept_day(day)
        return 201, contract.plan_response(plan)

    # ---------- endpoint implementations ----------
    def handle_post(self, path: str, body: dict[str, Any], headers: dict[str, str], token: str | None) -> tuple[int, Any]:
        if path == "/_test/reset":
            with self.store.lock:
                result = self.reset(body)
                self.store.save()
                return result
        if path == "/_test/import":
            with self.store.lock:
                result = self.import_state(body)
                self.store.save()
                return result

        # Path identities are checked after authentication/permission, before body fields.
        if path == "/releases":
            role, _, caller = self.authorize(token, {"feed"})
            fields(body, {"package", "version", "day"}, {"ecosystem", "package", "version", "day", "requires"})
            ecosystem = self.ecosystem(body.get("ecosystem", "plain"))
            package, version, day = valid_package(body["package"]), body["version"], valid_day(body["day"])
            requires = copy.deepcopy(body.get("requires", []))
            key = self.idempotency_key(headers)
            def action():
                self.check_day(day)
                package_releases = self.store.state["releases"].setdefault(self.package_key(ecosystem, package), {})
                if any(domain_compare_versions(version, text, ecosystem) == 0 for text in package_releases):
                    fail(409, "already_released", "release already exists")
                package_releases[version] = {"version": version, "day": day, "yanked": False, "requires": copy.deepcopy(requires)}
                self.accept_day(day)
                return 201, contract.release_response(package, version, day, ecosystem=ecosystem, requires=requires)
            return self.mutation(caller, key, path, body, action)

        if path == "/yanks":
            role, _, caller = self.authorize(token, {"feed"})
            ecosystem = self.ecosystem(body.get("ecosystem", "plain"))
            package, version, day = valid_package(body["package"]), body["version"], valid_day(body["day"])
            key = self.idempotency_key(headers)
            def action():
                self.check_day(day)
                versions = self.store.state["releases"].get(self.package_key(ecosystem, package), {})
                target = next((text for text in versions if domain_compare_versions(text, version, ecosystem) == 0), None)
                if target is None:
                    fail(409, "unknown_release", "release not found")
                record = versions[target]
                if record.get("yanked"):
                    fail(409, "already_yanked", "release already yanked")
                record["yanked"] = True
                self.store.state["yanks"][self.package_key(ecosystem, package) + "\x00" + target] = day
                self.accept_day(day)
                return 200, {"yank": {"ecosystem": ecosystem, "package": package, "version": target, "day": day}}
            return self.mutation(caller, key, path, body, action)

        if path == "/advisories":
            role, _, caller = self.authorize(token, {"feed"})
            fields(body, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"},
                   {"advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood", "day"})
            ecosystem = self.ecosystem(body.get("ecosystem", "plain"))
            adv_id, package, day = valid_id(body["advisory_id"]), valid_package(body["package"]), valid_day(body["day"])
            ranges_raw = body["ranges"]
            if not isinstance(ranges_raw, list) or not 1 <= len(ranges_raw) <= 10:
                fail(422, "validation_failed", "ranges must contain 1 to 10 items")
            ranges = []
            for raw in ranges_raw:
                raw = strict_obj(raw)
                fields(raw, {"introduced", "fixed"}, {"introduced", "fixed"})
                intro = raw["introduced"]
                fixed = raw["fixed"]
                if intro is not None and fixed is not None and domain_compare_versions(intro, fixed, ecosystem) >= 0:
                    fail(422, "validation_failed", "introduced must be older than fixed")
                ranges.append({"introduced": intro, "fixed": fixed})
            if not is_int(body["severity"]) or not 0 <= body["severity"] <= 100:
                fail(422, "validation_failed", "invalid severity")
            if not is_int(body["likelihood"]) or not 0 <= body["likelihood"] <= 1000:
                fail(422, "validation_failed", "invalid likelihood")
            key = self.idempotency_key(headers)
            def action():
                self.check_day(day)
                if adv_id in self.store.state["advisories"]:
                    fail(409, "already_exists", "advisory already exists")
                adv = {"advisory_id": adv_id, "ecosystem": ecosystem, "package": package, "ranges": ranges,
                       "severity": body["severity"], "likelihood": body["likelihood"],
                       "published_day": day, "exploited_day": None,
                       "initial_ranges": copy.deepcopy(ranges), "initial_severity": body["severity"],
                       "amended_day": None, "withdrawn_day": None,
                       "amendments": [], "withdrawals": [], "exploit_events": [],
                       "history": [{"day": day, "ranges": copy.deepcopy(ranges),
                                    "severity": body["severity"], "withdrawn_day": None}]}
                self.store.state["advisories"][adv_id] = adv
                self.sync_exposures(day)
                self.accept_day(day)
                return 201, contract.advisory_response(self.advisory_view(adv))
            return self.mutation(caller, key, path, body, action)

        m = re.fullmatch(r"/advisories/([^/]+)/amendments", path)
        if m:
            role, _, caller = self.authorize(token, {"feed"})
            adv_id = valid_id(m.group(1))
            adv = self.store.state["advisories"].get(adv_id)
            if adv is None:
                fail(404, "not_found", "advisory not found")
            day = valid_day(body["day"])
            ranges = None
            if "ranges" in body:
                raw_ranges = body["ranges"]
                if not isinstance(raw_ranges, list) or not 1 <= len(raw_ranges) <= 10:
                    fail(422, "validation_failed", "ranges must contain 1 to 10 items")
                ranges = []
                for raw in raw_ranges:
                    raw = strict_obj(raw)
                    fields(raw, {"introduced", "fixed"}, {"introduced", "fixed"})
                    intro, fixed = raw["introduced"], raw["fixed"]
                    if intro is not None and fixed is not None and domain_compare_versions(intro, fixed, adv.get("ecosystem", "plain")) >= 0:
                        fail(422, "validation_failed", "introduced must be older than fixed")
                    ranges.append({"introduced": intro, "fixed": fixed})
            severity = body.get("severity")
            if severity is not None and (not is_int(severity) or not 0 <= severity <= 100):
                fail(422, "validation_failed", "invalid severity")
            key = self.idempotency_key(headers)
            def action():
                self.check_day(day)
                current = self.store.state["advisories"][adv_id]
                if current.get("withdrawn_day") is not None:
                    fail(409, "withdrawn", "advisory is withdrawn")
                if ranges is not None:
                    current["ranges"] = copy.deepcopy(ranges)
                if severity is not None:
                    current["severity"] = severity
                current["amended_day"] = day
                amendment = {"day": day}
                if ranges is not None:
                    amendment["ranges"] = copy.deepcopy(ranges)
                if severity is not None:
                    amendment["severity"] = severity
                current.setdefault("amendments", []).append(amendment)
                current.setdefault("history", []).append({"day": day,
                    "ranges": copy.deepcopy(current["ranges"]), "severity": current["severity"],
                    "withdrawn_day": None})
                self.sync_exposures(day)
                self.accept_day(day)
                return 200, contract.advisory_response(self.advisory_view(current))
            return self.mutation(caller, key, path, body, action)

        m = re.fullmatch(r"/advisories/([^/]+)/withdrawal", path)
        if m:
            role, _, caller = self.authorize(token, {"feed"})
            adv_id = valid_id(m.group(1))
            if adv_id not in self.store.state["advisories"]:
                fail(404, "not_found", "advisory not found")
            day = valid_day(body["day"])
            key = self.idempotency_key(headers)
            def action():
                self.check_day(day)
                adv = self.store.state["advisories"][adv_id]
                if adv.get("withdrawn_day") is not None:
                    fail(409, "withdrawn", "advisory is withdrawn")
                adv["withdrawn_day"] = day
                adv.setdefault("withdrawals", []).append({"day": day})
                adv.setdefault("history", []).append({"day": day,
                    "ranges": copy.deepcopy(adv["ranges"]), "severity": adv["severity"],
                    "withdrawn_day": day})
                self.sync_exposures(day)
                self.accept_day(day)
                return 200, contract.advisory_response(self.advisory_view(adv))
            return self.mutation(caller, key, path, body, action)

        m = re.fullmatch(r"/advisories/([^/]+)/exploited", path)
        if m:
            role, _, caller = self.authorize(token, {"feed"})
            adv_id = valid_id(m.group(1))
            if adv_id not in self.store.state["advisories"]:
                fail(404, "not_found", "advisory not found")
            fields(body, {"day"}, {"day", "since"})
            day = valid_day(body["day"])
            since = body.get("since")
            if since is not None:
                since = valid_day(since, "since")
                if since > day:
                    fail(422, "validation_failed", "since must not be later than day")
            key = self.idempotency_key(headers)
            def action():
                self.check_day(day)
                adv = self.store.state["advisories"][adv_id]
                if adv.get("withdrawn_day") is not None:
                    fail(409, "withdrawn", "advisory is withdrawn")
                if since is not None and since < adv["published_day"]:
                    fail(409, "before_publication", "since is before advisory publication")
                if adv["exploited_day"] is not None:
                    fail(409, "already_exploited", "advisory already exploited")
                adv["exploited_day"] = since if since is not None else day
                adv.setdefault("exploit_events", []).append({"day": day, "since": adv["exploited_day"]})
                self.accept_day(day)
                return 200, contract.advisory_response(self.advisory_view(adv))
            return self.mutation(caller, key, path, body, action)

        m = re.fullmatch(r"/deployments/([^/]+)/scans", path)
        if m:
            role, team_id, caller = self.authorize(token, {"scanner"})
            dep_id = valid_id(m.group(1))
            if dep_id not in self.store.state["deployments"]:
                fail(404, "not_found", "deployment not found")
            fields(body, {"day", "packages"}, {"day", "packages"})
            day = valid_day(body["day"])
            packages_raw = body["packages"]
            if not isinstance(packages_raw, list):
                fail(422, "validation_failed", "packages must be a list")
            packages = {}
            for raw in packages_raw:
                raw = strict_obj(raw)
                fields(raw, {"package", "version"}, {"ecosystem", "package", "version"})
                ecosystem = self.ecosystem(raw.get("ecosystem", "plain"))
                package, version = valid_package(raw["package"]), raw["version"]
                package_id = self.package_key(ecosystem, package)
                if package_id in packages:
                    fail(422, "validation_failed", "package listed twice")
                packages[package_id] = self.package_record(ecosystem, package, version)
            key = self.idempotency_key(headers)
            def action():
                if day < self.store.state["highest_day"] - 14:
                    fail(409, "stale_time", "scan day is older than the accepted late-scan window")
                for package_id, item in packages.items():
                    versions = self.store.state["releases"].get(package_id, {})
                    if not any(domain_compare_versions(item["version"], text, item["ecosystem"]) == 0 for text in versions):
                        fail(409, "unknown_release", "scan refers to an unknown release")
                dep = self.store.state["deployments"][dep_id]
                if dep.get("last_scan_day") is None or day >= dep["last_scan_day"]:
                    dep["packages"] = packages
                    dep["last_scan_day"] = day
                self.store.state["scans"].setdefault(dep_id, []).append({"day": day, "packages": copy.deepcopy(packages)})
                self.sync_exposures(max(day, self.store.state["highest_day"]), {dep_id})
                self.accept_day(day)
                return 200, contract.deployment_response(self.deployment_view(dep))
            return self.mutation(caller, key, path, body, action)

        m = re.fullmatch(r"/deployments/([^/]+)/changes", path)
        if m:
            role, _, caller = self.authorize(token, {"ops"})
            dep_id = valid_id(m.group(1))
            if dep_id not in self.store.state["deployments"]:
                fail(404, "not_found", "deployment not found")
            fields(body, {"day"}, {"day", "criticality", "windows"})
            if "criticality" not in body and "windows" not in body:
                fail(422, "validation_failed", "change requires criticality or windows")
            day = valid_day(body["day"])
            criticality = body.get("criticality")
            windows = body.get("windows")
            if "criticality" in body and (criticality is None or not is_int(criticality) or not 1 <= criticality <= 5):
                fail(422, "validation_failed", "invalid criticality")
            if "windows" in body and windows is None:
                fail(422, "validation_failed", "invalid windows")
            if windows is not None:
                windows = valid_windows(windows)
            key = self.idempotency_key(headers)
            def action():
                self.check_day(day)
                dep = self.store.state["deployments"][dep_id]
                dep["criticality"] = criticality if criticality is not None else dep["criticality"]
                dep["windows"] = windows if windows is not None else dep["windows"]
                dep["metadata_history"].append({"day": day, "criticality": dep["criticality"], "windows": dep["windows"]})
                self.store.state["changes"].setdefault(dep_id, []).append({"day": day, "criticality": criticality, "windows": windows})
                self.accept_day(day)
                return 200, contract.deployment_response(self.deployment_view(dep))
            return self.mutation(caller, key, path, body, action)

        if path == "/freezes":
            role, team_id, caller = self.authorize(token, {"team", "ops"})
            dep_id = valid_id(body["deployment_id"])
            dep = self.check_route_deployment(dep_id, role, team_id)
            start, until, day = valid_day(body["from"]), valid_day(body["until"]), valid_day(body["day"])
            if start < day or until < start:
                fail(422, "validation_failed", "freeze day range is invalid")
            key = self.idempotency_key(headers)
            def action():
                self.check_day(day)
                freeze = {"deployment_id": dep_id, "from": start, "until": until, "day": day}
                dep.setdefault("freezes", []).append(freeze)
                self.store.state["freezes"].setdefault(dep_id, []).append(freeze)
                self.accept_day(day)
                return 201, {"freeze": {"deployment_id": dep_id, "from": start, "until": until, "day": day}}
            return self.mutation(caller, key, path, body, action)

        if path == "/acceptances":
            role, team_id, caller = self.authorize(token, {"team", "ops"})
            dep_id = valid_id(body["deployment_id"])
            dep = self.check_route_deployment(dep_id, role, team_id)
            adv_id = valid_id(body["advisory_id"])
            until, day = valid_day(body["until"]), valid_day(body["day"])
            if until < day:
                fail(422, "validation_failed", "until must be greater than or equal to day")
            key = self.idempotency_key(headers)
            def action():
                self.check_day(day)
                self.sync_exposures(day, {dep_id})
                if adv_id not in self.store.state["advisories"] or dep_id + "\x00" + adv_id not in self.store.state["exposures"]:
                    fail(409, "not_exposed", "deployment is not exposed to advisory")
                acceptance = {"deployment_id": dep_id, "advisory_id": adv_id, "from": day, "until": until}
                self.store.state.setdefault("acceptances", []).append(copy.deepcopy(acceptance))
                self.accept_day(day)
                return 201, {"acceptance": acceptance}
            return self.mutation(caller, key, path, body, action)

        if path == "/plans":
            role, _, caller = self.authorize(token, {"ops"})
            fields(body, {"day", "slots"}, {"day", "slots"})
            day = valid_day(body["day"])
            if not is_int(body["slots"]) or not 0 <= body["slots"] <= 1000:
                fail(422, "validation_failed", "invalid slots")
            key = self.idempotency_key(headers)
            return self.mutation(caller, key, path, body, lambda: self._plan_checked(day, body["slots"]))

        if path == "/tokens":
            role, _, caller = self.authorize(token, {"ops"})
            fields(body, {"token", "day"}, {"token", "day", "role", "feed", "scanner", "team_id"})
            new_token, day = valid_token(body["token"]), valid_day(body["day"])
            target = body.get("role")
            if "feed" in body or "scanner" in body:
                if target is not None or ("feed" in body and "scanner" in body):
                    fail(422, "validation_failed", "choose one token target")
                target = "feed" if "feed" in body else "scanner"
            elif target is None and "team_id" in body:
                # The Stage 1-3 simulator names team-token rotation by its
                # team_id; retain that wire contract while still rejecting an
                # otherwise targetless token request below.
                target = "team"
            if target not in {"team", "feed", "scanner"}:
                fail(422, "validation_failed", "invalid token target")
            team_id = body.get("team_id")
            if target == "team":
                team_id = valid_id(team_id)
            elif team_id is not None:
                fail(422, "validation_failed", "team_id is only valid for team tokens")
            key = self.idempotency_key(headers)
            def action():
                self.check_day(day)
                if new_token in self.store.state["token_history"]:
                    fail(409, "token_taken", "token has already been used")
                if target == "team" and team_id not in self.store.state["teams"]:
                    fail(404, "not_found", "team not found")
                if target == "team":
                    old = self.store.state["teams"][team_id]["token"]
                    self.store.state["teams"][team_id]["token"] = new_token
                    owner = {"role": "team", "team_id": team_id}
                    answer = {"team_id": team_id, "day": day}
                else:
                    old = self.store.state[target + "_token"]
                    self.store.state[target + "_token"] = new_token
                    owner = {"role": target, "team_id": None}
                    answer = {"team_id": None, "day": day}
                self.store.state["tokens"].pop(old, None)
                self.store.state["tokens"][new_token] = owner
                self.store.state["token_history"].append(new_token)
                self.accept_day(day)
                return 200, contract.token_response(answer["team_id"], day)
            return self.mutation(caller, key, path, body, action)

        fail(404, "not_found", "route not found")

    def _plan_checked(self, day: int, slots: int) -> tuple[int, Any]:
        self.check_day(day)
        return self.plan_action(day, slots)

    def handle_get(self, path: str, query: dict[str, Any], token: str | None) -> tuple[int, Any]:
        if path == "/health":
            return 200, {"status": "ok"}
        if path == "/_test/export":
            return 200, self.export()
        if path == "/dashboard":
            return 200, None
        if path == "/summary":
            self.authorize(token, {"ops"})
            day = self.query_day(query)
            viewer = self.view_service(query)
            historical = "as_of" in query or "known" in query
            exposures = viewer.historical_exposures(day) if historical else list(viewer.store.state["exposures"].values())
            deployments = {dep_id: viewer.deployment_at(dep, day) if historical else viewer.logic_deployment(dep)
                           for dep_id, dep in viewer.store.state["deployments"].items()}
            summary = domain_summarize_exposures(exposures, deployments, viewer.logic_advisories(), day,
                                                 viewer.store.state.get("acceptances", [])) if domain_summarize_exposures else {
                    "day": day, "open_exposures": len(exposures), "overdue": sum(day > e["fix_by"] for e in exposures),
                    "exploited_open": sum(viewer.store.state["advisories"][e["advisory_id"]]["exploited_day"] is not None for e in exposures),
                    "risk": sum(viewer.risk_weight(e, day) for e in exposures),
                }
            return 200, contract.summary_response(summary["day"], summary["open_exposures"], summary["overdue"], summary["exploited_open"], summary["risk"])
        if path == "/exposures":
            role, team_id, _ = self.authorize(token, {"team", "ops"})
            dep_filter = query.get("deployment_id")
            ecosystem_filter = query.get("ecosystem")
            if dep_filter is not None:
                dep_filter = valid_id(dep_filter)
                self.check_route_deployment(dep_filter, role, team_id)
            try:
                limit = int(query.get("limit", "100"))
            except Exception:
                fail(422, "validation_failed", "invalid limit")
            if not 1 <= limit <= 500:
                fail(422, "validation_failed", "invalid limit")
            after = query.get("after")
            if after is not None:
                parts = after.split("/")
                if len(parts) != 2 or not ID_RE.fullmatch(parts[0]) or not ID_RE.fullmatch(parts[1]):
                    fail(422, "validation_failed", "invalid after cursor")
            day = self.query_day(query)
            viewer = self.view_service(query)
            historical = "as_of" in query or "known" in query
            items = viewer.historical_exposures(day) if historical else list(viewer.store.state["exposures"].values())
            filtered = []
            for exposure in items:
                dep_id, adv_id = exposure["deployment_id"], exposure["advisory_id"]
                if role == "team" and viewer.store.state["deployments"][dep_id]["team_id"] != team_id:
                    continue
                if dep_filter is not None and dep_id != dep_filter:
                    continue
                if ecosystem_filter is not None and exposure.get("ecosystem", "plain") != ecosystem_filter:
                    continue
                if after is not None and (dep_id, adv_id) <= tuple(after.split("/")):
                    continue
                filtered.append(exposure)
            filtered.sort(key=lambda e: (e["deployment_id"], e["advisory_id"]))
            selected = filtered[:limit]
            return 200, contract.exposures_response(
                [e if historical else viewer.exposure_view(e, day, viewer.logic_deployment(viewer.store.state["deployments"][e["deployment_id"]])) for e in selected],
                len(filtered) > limit,
            )
        m = re.fullmatch(r"/advisories/([^/]+)", path)
        if m:
            self.authorize(token, {"ops"})
            adv_id = valid_id(m.group(1))
            adv = self.store.state["advisories"].get(adv_id)
            if adv is None:
                fail(404, "not_found", "advisory not found")
            return 200, {"advisory": self.advisory_view(adv)}
        m = re.fullmatch(r"/deployments/([^/]+)", path)
        if m:
            role, team_id, _ = self.authorize(token, {"team", "ops"})
            dep_id = valid_id(m.group(1))
            dep = self.check_route_deployment(dep_id, role, team_id)
            viewer = self.view_service(query)
            shown = viewer.store.state["deployments"].get(dep_id, dep)
            return 200, contract.deployment_response(viewer.deployment_view(shown, self.query_day(query) if "as_of" in query else None))
        fail(404, "not_found", "route not found")


class Handler(BaseHTTPRequestHandler):
    service: ExposureService
    server_version = "Exposure/1"

    def _send(self, status: int, body: Any) -> None:
        raw = b"" if body is None else json.dumps(body, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    def _send_html(self, status: int, raw: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _request(self) -> tuple[str, str, dict[str, str], bytes, str | None]:
        split = urlsplit(self.path)
        headers = {k.lower(): v for k, v in self.headers.items()}
        token = None
        auth = headers.get("authorization")
        if auth is not None:
            if auth.startswith("Bearer "):
                token = auth[7:]
            else:
                token = ""
        length = int(headers.get("content-length", "0"))
        raw = self.rfile.read(length) if length else b""
        # Keep the raw query until contract validation has authenticated and
        # checked path ids.  Duplicate/invalid query syntax must not outrank
        # 401/403/404 on the same request.
        return split.path, split.query, headers, raw, token

    def do_GET(self) -> None:
        try:
            path, raw_query, _, _, token = self._request()
            with self.service.store.lock:
                request = self.service.validate_contract("GET", path, self.headers_as_dict(), None, raw_query)
                status, body = self.service.handle_get(path, request.query, token)
            if path == "/dashboard" and status == 200:
                dashboard = Path(__file__).with_name("dashboard") / "index.html"
                self._send_html(status, dashboard.read_bytes())
            else:
                self._send(status, body)
        except contract.IdempotencyReplay as replay:
            self._send(replay.status, replay.body)
        except contract.ContractError as exc:
            status, body = contract.error_response(exc)
            self._send(status, body)
        except ApiError as exc:
            self._send(exc.status, err_body(exc))
        except Exception:
            self._send(500, {"error": {"code": "internal_error", "message": "internal server error"}})

    def do_POST(self) -> None:
        try:
            path, raw_query, headers, raw, token = self._request()
            with self.service.store.lock:
                request = self.service.validate_contract("POST", path, headers, raw, raw_query)
                body = request.body
                status, result = self.service.handle_post(path, body, headers, token)
            self._send(status, result)
        except contract.IdempotencyReplay as replay:
            self._send(replay.status, replay.body)
        except contract.ContractError as exc:
            status, body = contract.error_response(exc)
            self._send(status, body)
        except ApiError as exc:
            # A refusal after idempotency validation is cached by mutation().  Endpoint
            # code raises inside its action, so this fallback is intentionally simple.
            self._send(exc.status, err_body(exc))
        except Exception:
            self._send(500, {"error": {"code": "internal_error", "message": "internal server error"}})

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def headers_as_dict(self) -> dict[str, str]:
        return {key.lower(): value for key, value in self.headers.items()}


def main() -> None:
    port = int(os.environ.get("PORT", "8080"))
    data_path = os.environ.get("EXPOSURE_DATA", "/data/state.json")
    store = Store(data_path)
    service = ExposureService(store)
    Handler.service = service
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    server.serve_forever()


if __name__ == "__main__":
    main()
