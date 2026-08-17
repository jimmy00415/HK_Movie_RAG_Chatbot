from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "scripts" / "gcp" / "deploy-demo.ps1"

_V2_SERVICE_NAME = "projects/motionexpaiweb/locations/us-central1/services/hk-movie-rag-demo"
_V2_SERVICE_PATH = f"/v2/{_V2_SERVICE_NAME}"
_V2_OPERATION_PREFIX = "/v2/projects/motionexpaiweb/locations/us-central1/operations/"
_OLD_REVISION = "hk-movie-rag-demo-00004-old"
_NEW_REVISION = "hk-movie-rag-demo-00006-new"
_SERVICE_URL = "https://hk-movie-rag-demo-abc-uc.a.run.app"
_CANDIDATE_URL = "https://graph-atlas-candidate---hk-movie-rag-demo-abc-uc.a.run.app"
_TEST_BEARER = "offline-cloud-run-v2-test-token"
_ACCESS_CANARY = "ACCESS-CANARY"
_DATABASE_CANARY = "DATABASE-CANARY"
_CHILD_SECRET_VARIABLES = (
    "RAG_DEMO_ACCESS_KEY",
    "DB_PASSWORD",
    "DATABASE_URL",
    "DB_URL",
    "RAG_DATABASE_URL",
    "HK_MOVIE_RAG_DATABASE_URL",
    "HK_MOVIE_RAG_TEST_DATABASE_URL",
    "PGPASSWORD",
    "GOOGLE_API_KEY",
    "RAG_EXPECTED_PRIVATE_BUCKET",
)


class _FakeCloudRunV2:
    """Real loopback HTTP boundary for the PowerShell Cloud Run v2 client."""

    def __init__(self, scenario: str, event_log: Path) -> None:
        self.scenario = scenario
        self.event_log = event_log
        self.state = "prior"
        self.pending_target: str | None = None
        self.pending_transition: str | None = None
        self.service_get_count = 0
        self.operation_get_counts: dict[str, int] = {}
        self.concurrent_etag = False
        controller = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                controller._handle_get(self)

            def do_PATCH(self) -> None:
                controller._handle_patch(self)

            def log_message(self, _format: str, *args: object) -> None:
                del args

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def origin(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> None:
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def _record(self, **values: object) -> None:
        event = {"tool": "cloud_run_v2", **values}
        with self.event_log.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, separators=(",", ":")) + "\n")

    @staticmethod
    def _send(
        handler: http.server.BaseHTTPRequestHandler,
        status: int,
        value: object,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(value, separators=(",", ":")).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(body)))
        for name, header_value in (headers or {}).items():
            handler.send_header(name, header_value)
        handler.end_headers()
        handler.wfile.write(body)

    def _authorized(self, handler: http.server.BaseHTTPRequestHandler) -> bool:
        return handler.headers.get("Authorization") == f"Bearer {_TEST_BEARER}"

    def _current_etag(self) -> str:
        if self.concurrent_etag:
            return "fixture-etag-concurrent"
        if self.state == "prior":
            return "fixture-etag-candidate" if self._candidate_present() else "fixture-etag-prior"
        if self.state == "candidate":
            return "fixture-etag-promoted"
        if self.state == "cleanup":
            return "fixture-etag-cleanup"
        if self.state == "rollback":
            return "fixture-etag-rollback"
        return "fixture-etag-rollback-cleanup"

    def _candidate_deployed(self) -> bool:
        if not self.event_log.exists():
            return False
        return any(
            event.get("tool") == "gcloud"
            and event.get("args", [])[:3] == ["run", "deploy", "hk-movie-rag-demo"]
            for event in (
                json.loads(line) for line in self.event_log.read_text(encoding="utf-8").splitlines()
            )
        )

    def _candidate_present(self) -> bool:
        return self._candidate_deployed() or self.scenario in {
            "preexisting-no-traffic-candidate",
            "preexisting-no-traffic-candidate-spec-drift",
            "preexisting-no-traffic-candidate-etag-race",
            "preexisting-no-traffic-candidate-v1-traffic-race",
            "preexisting-no-traffic-candidate-v2-traffic-race",
            "preexisting-candidate-is-ready",
        }

    def _stable_smoke_attempted(self) -> bool:
        if not self.event_log.exists():
            return False
        stable_calls = 0
        for line in self.event_log.read_text(encoding="utf-8").splitlines():
            event = json.loads(line)
            if (
                event.get("tool") == "uv"
                and event.get("args", [])[:2] == ["run", "python"]
                and _SERVICE_URL in event.get("args", [])
            ):
                stable_calls += 1
        return stable_calls >= 2

    def _service(self) -> dict[str, object]:
        revision = (
            _OLD_REVISION
            if self.state in {"prior", "rollback", "rollback_cleanup"}
            else _NEW_REVISION
        )
        candidate_deployed = self._candidate_present()
        generation = {
            "prior": "9" if candidate_deployed else "8",
            "candidate": "10",
            "cleanup": "11",
            "rollback": "12",
            "rollback_cleanup": "13",
        }[self.state]
        latest_ready_revision = _OLD_REVISION if self.state == "prior" else _NEW_REVISION
        if (
            self.scenario
            in {
                "candidate-ready-is-candidate",
                "v2-pre-ready-changed-after-v1",
            }
            and self.state == "prior"
            and candidate_deployed
            and self.service_get_count >= 2
        ) or (self.scenario == "preexisting-candidate-is-ready" and self.state == "prior"):
            latest_ready_revision = _NEW_REVISION
        if self.scenario == "post-state-mismatch-rollback-ready-prior" and self.state == "rollback":
            latest_ready_revision = _OLD_REVISION
        elif (
            self.scenario == "post-state-mismatch-rollback-ready-third" and self.state == "rollback"
        ):
            latest_ready_revision = "hk-movie-rag-demo-00005-stale"
        target: dict[str, object] = {
            "type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION",
            "revision": revision,
            "percent": 100,
        }
        traffic = [dict(target)]
        traffic_statuses = [dict(target, uri=_SERVICE_URL)]
        if candidate_deployed and self.state in {"prior", "candidate", "rollback"}:
            candidate_target: dict[str, object] = {
                "type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION",
                "revision": _NEW_REVISION,
                "percent": 0,
                "tag": "graph-atlas-candidate",
            }
            traffic.append(candidate_target)
            traffic_statuses.append(dict(candidate_target, uri=_CANDIDATE_URL))
        value: dict[str, object] = {
            "name": _V2_SERVICE_NAME,
            "generation": generation,
            "observedGeneration": generation,
            "terminalCondition": {"state": "CONDITION_SUCCEEDED"},
            "latestCreatedRevision": (
                f"{_V2_SERVICE_NAME}/revisions/"
                f"{_NEW_REVISION if candidate_deployed else _OLD_REVISION}"
            ),
            "latestReadyRevision": (f"{_V2_SERVICE_NAME}/revisions/{latest_ready_revision}"),
            "traffic": traffic,
            "trafficStatuses": traffic_statuses,
            "uri": _SERVICE_URL,
            "etag": self._current_etag(),
        }
        if (
            self.scenario == "preexisting-no-traffic-candidate-etag-race"
            and self.state == "prior"
            and self.service_get_count >= 2
        ):
            value["etag"] = "fixture-etag-concurrent"
        elif (
            self.scenario == "preexisting-no-traffic-candidate-v2-traffic-race"
            and self.state == "prior"
            and self.service_get_count >= 2
        ):
            value["traffic"] = [dict(target, revision=_NEW_REVISION)]
            value["trafficStatuses"] = [dict(target, revision=_NEW_REVISION)]
        if self.service_get_count == 1 and self.state == "prior":
            if self.scenario == "v2-pre-etag-missing":
                value.pop("etag")
            elif self.scenario == "v2-pre-etag-bool":
                value["etag"] = True
            elif self.scenario == "v2-pre-generation-mismatch":
                value["observedGeneration"] = "7"
            elif self.scenario == "v2-pre-reconciling":
                value["reconciling"] = True
            elif self.scenario == "v2-pre-reconciling-string":
                value["reconciling"] = "false"
            elif self.scenario == "v2-pre-terminal-failed":
                value["terminalCondition"] = {"state": "CONDITION_FAILED"}
            elif self.scenario == "v2-pre-traffic-object":
                value["traffic"] = dict(target)
            elif self.scenario == "v2-pre-status-object":
                value["trafficStatuses"] = dict(target)
            elif self.scenario == "v2-pre-string-percent":
                value["traffic"] = [dict(target, percent="100")]
            elif self.scenario == "v2-pre-floating":
                value["traffic"] = [
                    {
                        "type": "TRAFFIC_TARGET_ALLOCATION_TYPE_LATEST",
                        "revision": _OLD_REVISION,
                        "percent": 100,
                    }
                ]
            elif self.scenario == "v2-pre-tagged":
                value["traffic"] = [dict(target, tag="stable")]
            elif self.scenario == "v2-pre-status-mismatch":
                value["trafficStatuses"] = [dict(target, revision=_NEW_REVISION)]
            elif self.scenario in {
                "v2-pre-latest-mismatch",
                "v2-pre-latest-ready-mismatch",
            }:
                value["latestReadyRevision"] = (
                    f"{_V2_SERVICE_NAME}/revisions/hk-movie-rag-demo-00005-stale"
                )
            elif self.scenario == "v2-pre-latest-created-mismatch":
                value["latestCreatedRevision"] = (
                    f"{_V2_SERVICE_NAME}/revisions/hk-movie-rag-demo-00005-stale"
                )
            elif self.scenario == "v2-pre-status-tagged":
                value["trafficStatuses"] = [dict(target, tag="stable")]
            elif self.scenario == "v2-pre-status-uri-mismatch":
                value["trafficStatuses"] = [dict(target, uri="https://changed-abc-uc.a.run.app")]
            elif self.scenario == "v2-observed-uri-present":
                value["trafficStatuses"] = [dict(target, uri=_SERVICE_URL)]
            elif self.scenario == "v2-pre-url-mismatch":
                value["uri"] = "https://changed-abc-uc.a.run.app"
        if self.scenario == "v2-post-readback-etag-missing" and self.state == "candidate":
            value.pop("etag")
        if self.scenario == "rollback-verification-mismatch" and self.state == "rollback":
            value["traffic"] = [dict(target, revision=_NEW_REVISION)]
        return value

    def _handle_get(self, handler: http.server.BaseHTTPRequestHandler) -> None:
        if not self._authorized(handler):
            self._record(method="GET", path=handler.path, auth_valid=False)
            self._send(handler, 401, {"error": "unauthorized"})
            return
        parsed = urllib.parse.urlsplit(handler.path)
        if parsed.path == _V2_SERVICE_PATH and not parsed.query:
            self.service_get_count += 1
            if (
                self.scenario == "v2-concurrent-before-rollback"
                and self.state == "candidate"
                and self._stable_smoke_attempted()
            ):
                self.concurrent_etag = True
            if (
                self.scenario == "v2-promotion-same-state-etag-race"
                and self.state == "candidate"
                and self.service_get_count >= 2
            ):
                self.concurrent_etag = True
            if (
                self.scenario == "v2-post-validation-same-state-etag-race"
                and self.state == "candidate"
                and self.service_get_count >= 3
            ):
                self.concurrent_etag = True
            if (
                self.scenario == "v2-rollback-post-validation-same-state-etag-race"
                and self.state == "rollback"
            ):
                self.concurrent_etag = True
            service = self._service()
            self._record(
                method="GET",
                resource="service",
                state=self.state,
                auth_valid=True,
                latest_ready_revision=str(service["latestReadyRevision"]).rsplit("/", 1)[-1],
            )
            self._send(handler, 200, service)
            return
        if parsed.path.startswith(_V2_OPERATION_PREFIX) and not parsed.query:
            operation_id = parsed.path.removeprefix(_V2_OPERATION_PREFIX)
            expected_id = f"op-{self.pending_transition}"
            count = self.operation_get_counts.get(operation_id, 0) + 1
            self.operation_get_counts[operation_id] = count
            self._record(
                method="GET",
                resource="operation",
                operation=operation_id,
                auth_valid=True,
            )
            if (
                operation_id != expected_id
                or self.pending_target is None
                or self.pending_transition is None
            ):
                self._send(handler, 404, {"error": "unknown operation"})
                return
            if self.scenario == "v2-promotion-operation-timeout" and operation_id == "op-promote":
                self._send(handler, 200, {"name": parsed.path.removeprefix("/v2/")})
                return
            if count == 1:
                self._send(handler, 200, {"name": parsed.path.removeprefix("/v2/")})
                return
            if self.scenario == "v2-promotion-operation-failure" and operation_id == "op-promote":
                self._send(
                    handler,
                    200,
                    {
                        "name": parsed.path.removeprefix("/v2/"),
                        "done": True,
                        "error": {
                            "code": 13,
                            "message": "LEAK-ME-operation fixture-etag-prior",
                        },
                    },
                )
                return
            if (
                self.scenario == "v2-promotion-operation-done-string"
                and operation_id == "op-promote"
            ):
                self._send(
                    handler,
                    200,
                    {"name": parsed.path.removeprefix("/v2/"), "done": "true"},
                )
                return
            self.state = {
                "promote": "candidate",
                "cleanup": "cleanup",
                "rollback": "rollback",
                "rollback_cleanup": "rollback_cleanup",
            }[self.pending_transition]
            self.pending_target = None
            self.pending_transition = None
            self._send(
                handler,
                200,
                {
                    "name": parsed.path.removeprefix("/v2/"),
                    "done": True,
                    "response": self._service(),
                },
            )
            return
        self._record(method="GET", path=handler.path, auth_valid=True)
        self._send(handler, 404, {"error": "unexpected path"})

    def _handle_patch(self, handler: http.server.BaseHTTPRequestHandler) -> None:
        if not self._authorized(handler):
            self._record(method="PATCH", auth_valid=False, accepted=False)
            self._send(handler, 401, {"error": "unauthorized"})
            return
        parsed = urllib.parse.urlsplit(handler.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        try:
            length = int(handler.headers.get("Content-Length", "0"))
            if length < 1 or length > 16_384:
                raise ValueError("invalid content length")
            body = json.loads(handler.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
            self._record(method="PATCH", auth_valid=True, accepted=False, request_valid=False)
            self._send(handler, 400, {"error": "invalid JSON"})
            return
        body_keys = sorted(body) if isinstance(body, dict) else []
        traffic = body.get("traffic") if isinstance(body, dict) else None
        stable_entries = []
        candidate_entries = []
        if isinstance(traffic, list):
            for traffic_entry in traffic:
                if not isinstance(traffic_entry, dict):
                    continue
                if traffic_entry.get("tag") is None:
                    stable_entries.append(traffic_entry)
                else:
                    candidate_entries.append(traffic_entry)
        stable_entry = stable_entries[0] if len(stable_entries) == 1 else None
        candidate_entry = candidate_entries[0] if len(candidate_entries) == 1 else None
        target_revision = stable_entry.get("revision") if isinstance(stable_entry, dict) else None
        transition = None
        if isinstance(stable_entry, dict):
            if candidate_entry is not None and target_revision == _NEW_REVISION:
                transition = "promote"
            elif candidate_entry is not None and target_revision == _OLD_REVISION:
                transition = "rollback"
            elif candidate_entry is None and target_revision == _NEW_REVISION:
                transition = "cleanup"
            elif candidate_entry is None and target_revision == _OLD_REVISION:
                transition = "rollback_cleanup"
        stable_valid = (
            isinstance(stable_entry, dict)
            and set(stable_entry) == {"type", "revision", "percent"}
            and stable_entry.get("type") == "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION"
            and target_revision in {_NEW_REVISION, _OLD_REVISION}
            and type(stable_entry.get("percent")) is int
            and stable_entry.get("percent") == 100
        )
        candidate_valid = candidate_entry is None or (
            set(candidate_entry) == {"type", "revision", "percent", "tag"}
            and candidate_entry.get("type") == "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION"
            and candidate_entry.get("revision") == _NEW_REVISION
            and type(candidate_entry.get("percent")) is int
            and candidate_entry.get("percent") == 0
            and candidate_entry.get("tag") == "graph-atlas-candidate"
        )
        transition_owned = (
            (transition == "promote" and self.state == "prior")
            or (transition == "cleanup" and self.state == "candidate")
            or (transition == "rollback" and self.state == "candidate")
            or (transition == "rollback_cleanup" and self.state == "rollback")
        )
        if self.scenario == "v2-rollback-same-state-etag-race" and transition == "rollback":
            self.concurrent_etag = True
        request_valid = (
            parsed.path == _V2_SERVICE_PATH
            and query
            == {
                "allowMissing": ["false"],
                "forceNewRevision": ["false"],
                "updateMask": ["traffic"],
            }
            and isinstance(body, dict)
            and set(body) == {"name", "etag", "traffic"}
            and body.get("name") == _V2_SERVICE_NAME
            and body.get("etag") == self._current_etag()
            and isinstance(traffic, list)
            and len(traffic) in {1, 2}
            and stable_valid
            and candidate_valid
            and transition_owned
        )
        summary = {
            "method": "PATCH",
            "auth_valid": True,
            "body_keys": body_keys,
            "traffic_keys": [
                sorted(item) if isinstance(item, dict) else [] for item in (traffic or [])
            ],
            "target_revision": target_revision,
            "percent": (stable_entry.get("percent") if isinstance(stable_entry, dict) else None),
            "allocation_type": (
                stable_entry.get("type") if isinstance(stable_entry, dict) else None
            ),
            "transition": transition,
            "etag_matched": body.get("etag") == self._current_etag()
            if isinstance(body, dict)
            else False,
            "request_valid": request_valid,
        }
        if not request_valid:
            self._record(**summary, accepted=False)
            self._send(handler, 400, {"error": "invalid conditional traffic request"})
            return
        if self.scenario == "v2-promotion-redirect" and target_revision == _NEW_REVISION:
            self._record(**summary, accepted=False, redirected=True)
            self._send(
                handler,
                302,
                {"error": "redirect forbidden"},
                headers={"Location": "http://example.invalid/token-steal"},
            )
            return
        if (
            (
                self.scenario in {"promotion-failure", "v2-promotion-conflict"}
                and transition == "promote"
            )
            or (
                self.scenario in {"rollback-failure", "v2-concurrent-rollback-race"}
                and transition == "rollback"
            )
            or (self.scenario == "cleanup-failure" and transition == "cleanup")
        ):
            self._record(**summary, accepted=False, conflict=True)
            self._send(
                handler,
                409,
                {
                    "error": (
                        "LEAK-ME-http-body offline-cloud-run-v2-test-token fixture-etag-candidate"
                    )
                },
            )
            return
        self.pending_target = str(target_revision)
        self.pending_transition = str(transition)
        operation_id = f"op-{transition}"
        operation_name = "projects/motionexpaiweb/locations/us-central1/operations/" + operation_id
        self._record(**summary, accepted=True)
        self._send(handler, 200, {"name": operation_name})


def _powershell() -> str:
    executable = shutil.which("pwsh")
    if executable is None:
        pytest.skip("PowerShell 7 is unavailable")
    return executable


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, timeout=30)


def _write_release_fixture(source: Path) -> tuple[Path, list[str]]:
    bundle_dir = source / "artifacts" / "rag-demo" / "deploy"
    bundle_dir.mkdir(parents=True)
    derived = source / "assets" / "posters" / "derived"
    derived.mkdir(parents=True)
    poster_records: list[dict[str, object]] = []
    movie_ids: list[str] = []
    for index in range(4_545):
        movie_id = f"T{index:05d}"
        body = b"RIFF" + index.to_bytes(4, "little") + b"WEBPfixture"
        path = derived / f"{movie_id}.webp"
        path.write_bytes(body)
        movie_ids.append(movie_id)
        poster_records.append(
            {
                "record_kind": "poster",
                "movie_id": movie_id,
                "is_primary": True,
                "quality_status": "machine_passed",
                "derived_object_uri": f"assets/posters/derived/{movie_id}.webp",
                "derived_mime_type": "image/webp",
                "derived_content_sha256": hashlib.sha256(body).hexdigest(),
                "derived_byte_length": len(body),
            }
        )
    for index in range(113):
        poster_records.append(
            {
                "record_kind": "poster",
                "movie_id": f"U{index:05d}",
                "is_primary": True,
                "quality_status": "unavailable",
            }
        )
    bundle = bundle_dir / "rag_bundle.jsonl"
    bundle.write_text(
        "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in poster_records),
        encoding="utf-8",
    )
    manifest = bundle_dir / "rag_release_manifest.json"
    manifest.write_text('{"fixture":"immutable"}\n', encoding="utf-8")
    return bundle_dir, movie_ids


def _write_graph_projection_fixture(repo: Path) -> Path:
    authority_dir = repo / "src" / "hk_movie_rag" / "authorities"
    authority_dir.mkdir(parents=True)
    projection = repo / "artifacts" / "kg" / "v1.2-kg1-a"
    projection.mkdir(parents=True)
    artifact_rows = {
        "kg_entities.jsonl": b'{"entity":"fixture"}\n',
        "kg_aliases.jsonl": b'{"alias":"fixture"}\n',
        "kg_edges.jsonl": b'{"edge":"fixture"}\n',
    }
    artifact_counts = {
        "kg_entities.jsonl": 10_730,
        "kg_aliases.jsonl": 14_602,
        "kg_edges.jsonl": 32_083,
    }
    for name, body in artifact_rows.items():
        (projection / name).write_bytes(body)
    authority = {
        "artifacts": [
            {
                "path": name,
                "row_count": artifact_counts[name],
                "sha256": hashlib.sha256(body).hexdigest(),
                "size_bytes": len(body),
            }
            for name, body in sorted(artifact_rows.items())
        ],
        "expected_counts": {
            "aliases": {"genre": 33, "movie": 8526, "person": 6043, "total": 14602},
            "edges": {
                "ACTED_IN": 13740,
                "DIRECTED_BY": 5185,
                "HAS_GENRE": 6189,
                "WRITTEN_BY": 6969,
                "total": 32083,
            },
            "entities": {"genre": 33, "movie": 4658, "person": 6039, "total": 10730},
        },
        "movies_artifact_sha256": "1" * 64,
        "normalization_policy_sha256": "2" * 64,
        "projection_digest": ("39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b"),
        "projection_id": "v1.2-kg1",
        "rag_config_sha256": "4" * 64,
        "rag_movie_set_sha256": "5" * 64,
        "rag_release_id": "v1.2-demo",
        "recommendation_policy_sha256": "6" * 64,
        "release_manifest_file_sha256": "7" * 64,
        "schema_version": "1.0",
        "upstream_source_manifest_sha256": "8" * 64,
    }
    authority_bytes = (
        json.dumps(authority, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    (authority_dir / "kg_projection_v1_2_kg1.json").write_bytes(authority_bytes)
    (projection / "kg_projection_manifest.json").write_bytes(authority_bytes)
    return projection


def _write_fake_tools(bin_dir: Path) -> None:
    fake_uv = bin_dir / "fake_uv.py"
    fake_uv.write_text(
        r"""
import json
import os
import pathlib
import subprocess
import sys

args = sys.argv[1:]
with open(os.environ["FAKE_EVENT_LOG"], "a", encoding="utf-8") as stream:
    stream.write(json.dumps({
        "tool": "uv",
        "args": args,
        "child_secret_presence": {
            name: bool(os.environ.get(name))
            for name in (
                "RAG_DEMO_ACCESS_KEY", "DB_PASSWORD", "DATABASE_URL", "DB_URL",
                "RAG_DATABASE_URL", "HK_MOVIE_RAG_DATABASE_URL",
                "HK_MOVIE_RAG_TEST_DATABASE_URL", "PGPASSWORD", "GOOGLE_API_KEY",
                "RAG_EXPECTED_PRIVATE_BUCKET",
            )
        },
        "local_credential_present": bool(
            os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        ),
    }) + "\n")
if (
    os.environ["FAKE_DEPLOY_SCENARIO"] == "head-advance"
    and args[:3] == ["run", "hk-movie-rag", "build-rag-bundle"]
):
    marker = pathlib.Path.cwd() / "head-drift.txt"
    marker.write_text(marker.read_text(encoding="utf-8") + "x" if marker.exists() else "x")
    subprocess.run(["git", "add", "head-drift.txt"], check=True)
    subprocess.run(["git", "commit", "-m", "advance fixture head"], check=True)
if args[:3] == ["run", "hk-movie-rag", "verify-kg-projection"]:
    print(json.dumps({
        "alias_count": 14602,
        "edge_count": 32083,
        "entity_count": 10730,
        "projection_digest": "39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b",
        "projection_id": "v1.2-kg1",
        "rag_release_id": "v1.2-demo",
        "valid": True,
    }))
elif args[:3] == ["run", "hk-movie-rag", "verify-rag-bundle"]:
    print(json.dumps({
        "valid": True,
        "movie_count": 4658,
        "poster_row_count": 4658,
        "primary_poster_row_count": 4658,
        "approved_poster_object_count": 4545,
        "unavailable_poster_row_count": 113,
        "document_count": 2,
        "pdf_passage_count": 6,
        "embedding_dimension": 768,
        "embedding_model": "gemini-embedding-2",
    }))
elif args[:2] == ["run", "python"]:
    if os.environ["FAKE_DEPLOY_SCENARIO"] in {
        "stable-smoke-failure",
        "rollback-failure",
        "rollback-verification-mismatch",
        "rollback-url-mismatch",
        "rollback-service-not-ready",
        "v2-concurrent-before-rollback",
        "v2-concurrent-rollback-race",
        "v2-rollback-same-state-etag-race",
        "v2-rollback-post-validation-same-state-etag-race",
    }:
        prior_events = [
            json.loads(line)
            for line in pathlib.Path(os.environ["FAKE_EVENT_LOG"])
            .read_text(encoding="utf-8")
            .splitlines()
        ]
        stable_url_calls = [
            event
            for event in prior_events
            if event.get("tool") == "uv"
            and event.get("args", [])[:2] == ["run", "python"]
            and "https://hk-movie-rag-demo-abc-uc.a.run.app"
            in event.get("args", [])
        ]
        if len(stable_url_calls) == 2:
            raise SystemExit(8)
    checks = {
        name: (20 if name.startswith("general_relevance_") else True)
        for name in [
            "authenticated_config", "comedy_exact_three", "deep_aces_go_places",
            "deep_drunken_master", "followup_inherits_comedy_and_excludes_prior",
            "general_relevance_movie_cases", "general_relevance_ood_cases",
            "incorrect_access_code_rejected", "known_unavailable_poster",
            "known_unavailable_poster_card", "login", "logout", "metadata_answer",
            "out_of_domain_rejected", "person_and_genre_exact_three",
            "person_followup_excludes_prior", "person_simplified_default_five",
            "person_simplified_exact_three", "person_traditional_default_five",
            "person_traditional_exact_three", "post_logout_chat_rejected",
            "post_logout_config_rejected", "poster_aces_go_places",
            "poster_drunken_master", "public_health", "returned_posters",
            "s_tier_only_excludes_b_tier", "tampered_session_cookie_rejected",
            "unauthenticated_chat_rejected", "unauthenticated_poster_rejected",
        ]
    }
    if args[args.index("--expected-graph-mode") + 1] == "enabled":
        checks.update({name: True for name in [
            "graph_auth_first", "graph_available_poster", "graph_exact_movie",
            "graph_explanation_ordered", "graph_paths", "graph_person_name_only",
            "graph_recommendations_deterministic", "graph_simplified_collision",
            "graph_three_hop_and_fourth_rejected", "graph_unavailable_poster",
        ]})
    print(json.dumps({
        "schema_version": "rag-demo-live-smoke/v1",
        "passed": True,
        "access_code": "[REDACTED]",
        "base_url": args[args.index("--base-url") + 1],
        "checks": checks,
    }))
elif args[:3] not in (
    ["run", "hk-movie-rag", "verify-release"],
    ["run", "hk-movie-rag", "build-rag-bundle"],
):
    raise SystemExit(8)
""".strip()
        + "\n",
        encoding="utf-8",
    )
    fake_gcloud = bin_dir / "fake_gcloud.py"
    fake_gcloud.write_text(
        r"""
import base64
import hashlib
import json
import os
import pathlib
import sys

args = sys.argv[1:]
key = tuple(item for item in args if not item.startswith("--"))
scenario = os.environ["FAKE_DEPLOY_SCENARIO"]
event_log = pathlib.Path(os.environ["FAKE_EVENT_LOG"])
prior = []
if event_log.exists():
    prior = [json.loads(line) for line in event_log.read_text(encoding="utf-8").splitlines()]
with event_log.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({
        "tool": "gcloud",
        "args": args,
        "ambient_google": {
            name: os.environ.get(name)
            for name in ("GOOGLE_API_KEY", "GOOGLE_CLOUD_LOCATION", "GOOGLE_CLOUD_PROJECT")
        },
        "test_mode": os.environ.get("RAG_DEMO_TEST_MODE"),
        "child_secret_presence": {
            name: bool(os.environ.get(name))
            for name in (
                "RAG_DEMO_ACCESS_KEY", "DB_PASSWORD", "DATABASE_URL", "DB_URL",
                "RAG_DATABASE_URL", "HK_MOVIE_RAG_DATABASE_URL",
                "HK_MOVIE_RAG_TEST_DATABASE_URL", "PGPASSWORD", "GOOGLE_API_KEY",
                "RAG_EXPECTED_PRIVATE_BUCKET",
            )
        },
        "local_credential_present": bool(
            os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        ),
    }) + "\n")

project = "motionexpaiweb"
bucket = "motionexpaiweb-880586285913-hk-movie-rag-release"
bundle_dir = pathlib.Path(os.environ["FAKE_BUNDLE_DIR"])
graph_dir = pathlib.Path(os.environ["FAKE_GRAPH_DIR"])
manifest_uri = f"gs://{bucket}/rag/v1.2-demo-mvp1/rag_release_manifest.json"
bundle_uri = f"gs://{bucket}/rag/v1.2-demo-mvp1/rag_bundle.jsonl"
new_revision = "hk-movie-rag-demo-00006-new"
old_revision = "hk-movie-rag-demo-00004-old"
immutable_image = (
    "us-central1-docker.pkg.dev/motionexpaiweb/hk-movie-rag/demo@sha256:" + "a" * 64
)
instance_connection = "motionexpaiweb:us-central1:hk-movie-rag-pg"
service_account = "hk-rag-runtime@motionexpaiweb.iam.gserviceaccount.com"
relevance_digest = "5242afc5e5c91b74dd012b558ed5eb929f4acf78e98defe6d14bf4f7cce1a8c2"
authority_digest = "ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4"

def object_value(uri):
    if f"gs://{bucket}/graph/v1.2-kg1/" in uri:
        object_name = uri.split(f"gs://{bucket}/", 1)[1]
        local = graph_dir / pathlib.PurePosixPath(object_name).name
        body = local.read_bytes()
        value = {
            "name": object_name,
            "bucket": bucket,
            "generation": str(10 + list(sorted(path.name for path in graph_dir.iterdir())).index(local.name)),
            "size": len(body),
            "content_type": (
                "application/json"
                if local.name == "kg_projection_manifest.json"
                else "application/x-ndjson"
            ),
            "cache_control": "private,no-store",
            "custom_fields": {"sha256": hashlib.sha256(body).hexdigest()},
            "md5_hash": base64.b64encode(hashlib.md5(body).digest()).decode(),
        }
        if scenario == "graph-provider-md5-drift" and local.name == "kg_entities.jsonl":
            value["md5_hash"] = base64.b64encode(b"wrong-md5-value!").decode()
        return value
    local = bundle_dir / ("rag_release_manifest.json" if uri == manifest_uri else "rag_bundle.jsonl")
    digest = hashlib.sha256(local.read_bytes()).hexdigest()
    if scenario in {"drift", "metadata-wrong-hash"} and uri == manifest_uri:
        digest = "0" * 64
    value = {
        "custom_fields": {"sha256": digest},
        "size": str(local.stat().st_size),
        "content_type": "application/json" if uri == manifest_uri else "application/x-ndjson",
        "cache_control": "no-store",
    }
    if scenario == "legacy-metadata":
        value["metadata"] = value.pop("custom_fields")
    elif scenario == "metadata-both":
        value["metadata"] = {"sha256": digest}
    elif scenario == "metadata-missing":
        value.pop("custom_fields")
    elif scenario == "metadata-null":
        value["custom_fields"] = None
    elif scenario == "metadata-scalar":
        value["custom_fields"] = digest
    elif scenario == "metadata-array":
        value["custom_fields"] = [{"sha256": digest}]
    elif scenario == "metadata-extra-key":
        value["custom_fields"]["undeclared"] = "not-allowed"
    elif scenario == "metadata-wrong-size":
        value["size"] = str(local.stat().st_size + 1)
    elif scenario == "metadata-wrong-content-type":
        value["content_type"] = "application/octet-stream"
    elif scenario == "metadata-wrong-cache-control":
        value["cache_control"] = "public,max-age=3600"
    return value

def require_separate_argv(flag):
    if any(item.startswith(flag + "=") for item in args):
        print(f"{flag} was passed in equals form", file=sys.stderr)
        raise SystemExit(9)
    if flag not in args or args.index(flag) + 1 >= len(args):
        print(f"{flag} value was not passed as separate argv", file=sys.stderr)
        raise SystemExit(9)
    return args[args.index(flag) + 1]

def deployed_option(deploy, flag):
    values = []
    for index, item in enumerate(deploy):
        if item == flag and index + 1 < len(deploy):
            values.append(deploy[index + 1])
        elif item.startswith(flag + "="):
            values.append(item.split("=", 1)[1])
    return values[-1] if values else None

def deployed_csv(deploy, flag):
    value = deployed_option(deploy, flag)
    return None if value is None else value.split(",") if value else []

def deployed_integer(deploy, flag):
    value = deployed_option(deploy, flag)
    return int(value) if value is not None and value.isdigit() else value

def deployed_timeout_seconds(deploy):
    value = deployed_option(deploy, "--task-timeout")
    if value is not None and value.endswith("s") and value[:-1].isdigit():
        return int(value[:-1])
    return value

def deployed_environment(deploy):
    environment = []
    plain_values = deployed_csv(deploy, "--set-env-vars")
    if plain_values is not None:
        for assignment in plain_values:
            name, separator, value = assignment.partition("=")
            environment.append(
                {"name": name, "value": value}
                if separator
                else {"name": name}
            )
    secret_values = deployed_csv(deploy, "--set-secrets")
    if secret_values is not None:
        for assignment in secret_values:
            name, separator, reference = assignment.partition("=")
            secret, version_separator, version = reference.rpartition(":")
            secret_ref = {"name": secret if version_separator else reference}
            if version_separator:
                secret_ref["key"] = version
            environment.append(
                {"name": name, "valueFrom": {"secretKeyRef": secret_ref}}
                if separator
                else {"name": name}
            )
    return environment, plain_values is not None or secret_values is not None

def deployed_job_description(job_name):
    deploys = [
        event["args"]
        for event in prior
        if event["tool"] == "gcloud"
        and event["args"][:4] == ["run", "jobs", "deploy", job_name]
    ]
    if not deploys:
        return None
    deploy = deploys[-1]
    phase = (
        "poster"
        if job_name == "hk-movie-rag-poster-verify"
        else "graph" if len(deploys) == 2 else "ingest"
    )
    environment, environment_present = deployed_environment(deploy)
    generation = len(deploys) + 1
    container = {}
    for flag, name in (("--image", "image"),):
        value = deployed_option(deploy, flag)
        if value is not None:
            container[name] = value
    for flag, name in (("--command", "command"), ("--args", "args")):
        value = deployed_csv(deploy, flag)
        if value is not None:
            container[name] = value
    if environment_present:
        container["env"] = environment
    limits = {}
    for flag, name in (("--cpu", "cpu"), ("--memory", "memory")):
        value = deployed_option(deploy, flag)
        if value is not None:
            limits[name] = value
    if limits:
        container["resources"] = {"limits": limits}
    task_spec = {"containers": [container]}
    for flag, name in (
        ("--max-retries", "maxRetries"),
        ("--service-account", "serviceAccountName"),
    ):
        value = (
            deployed_integer(deploy, flag)
            if flag == "--max-retries"
            else deployed_option(deploy, flag)
        )
        if value is not None:
            task_spec[name] = value
    timeout = deployed_timeout_seconds(deploy)
    if timeout is not None:
        task_spec["timeoutSeconds"] = timeout
    execution_spec = {"template": {"spec": task_spec}}
    for flag, name in (("--parallelism", "parallelism"), ("--tasks", "taskCount")):
        value = deployed_integer(deploy, flag)
        if value is not None:
            execution_spec[name] = value
    job_template = {
        "metadata": {
            "annotations": {
                "run.googleapis.com/client-name": "gcloud",
                "run.googleapis.com/client-version": "553.0.0",
            },
            "labels": {"client.knative.dev/nonce": "fake-deploy-nonce"},
        },
        "spec": execution_spec,
    }
    deployed_connection = deployed_option(deploy, "--set-cloudsql-instances")
    if deployed_connection is not None:
        job_template["metadata"]["annotations"][
            "run.googleapis.com/cloudsql-instances"
        ] = deployed_connection
    deployed_project = deployed_option(deploy, "--project")
    deployed_region = deployed_option(deploy, "--region")
    value = {
        "apiVersion": "run.googleapis.com/v1",
        "kind": "Job",
        "metadata": {
            "generation": generation,
            "name": job_name,
            "namespace": "880586285913" if deployed_project == project else deployed_project,
            "labels": {
                "cloud.googleapis.com/location": deployed_region,
                "run.googleapis.com/lastUpdatedTime": "2026-08-17T00:00:00Z",
            },
            "annotations": {
                "run.googleapis.com/client-name": "gcloud",
                "run.googleapis.com/client-version": "553.0.0",
                "run.googleapis.com/creatorEmail": "creator@example.com",
                "run.googleapis.com/lastModifierEmail": "modifier@example.com",
                "run.googleapis.com/operation-id": "operation-123",
                "serving.knative.dev/creator": "creator@example.com",
                "serving.knative.dev/lastModifier": "modifier@example.com",
            },
        },
        "spec": {"template": job_template},
        "status": {
            "observedGeneration": generation,
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    }
    drift_phase = scenario.split("-", 3)[2] if scenario.startswith("job-spec-") else None
    drift = scenario.split("-", 3)[3] if scenario.startswith("job-spec-") else None
    if drift_phase == phase:
        if drift == "runtime-root-extra":
            value["unexpectedRuntime"] = True
        elif drift == "runtime-job-metadata-extra":
            value["metadata"]["unexpectedRuntime"] = True
        elif drift == "name":
            value["metadata"]["name"] = "other-job"
        elif drift == "project":
            value["metadata"]["namespace"] = "other-project"
        elif drift == "location":
            value["metadata"]["labels"]["cloud.googleapis.com/location"] = "europe-west1"
        elif drift == "image":
            container["image"] = immutable_image.replace("a" * 64, "b" * 64)
        elif drift == "service-account":
            task_spec["serviceAccountName"] = "other@motionexpaiweb.iam.gserviceaccount.com"
        elif drift == "cloudsql":
            value["spec"]["template"]["metadata"]["annotations"][
                "run.googleapis.com/cloudsql-instances"
            ] = "motionexpaiweb:us-central1:other"
        elif drift == "command":
            container["command"] = ["python"]
        elif drift == "args-order":
            container["args"] = list(reversed(container["args"]))
        elif drift == "task-count":
            execution_spec["taskCount"] = 2
        elif drift == "parallelism":
            execution_spec["parallelism"] = 2
        elif drift == "retry":
            task_spec["maxRetries"] = 1
        elif drift == "timeout":
            task_spec["timeoutSeconds"] = "86399"
        elif drift == "resources":
            container["resources"]["limits"] = {"cpu": "1", "memory": "1Gi"}
        elif drift == "containers":
            task_spec["containers"].append(dict(container))
        elif drift == "env-missing":
            container["env"] = environment[1:]
        elif drift == "env-extra":
            container["env"].append({"name": "EXTRA", "value": "forbidden"})
        elif drift == "env-duplicate":
            container["env"].append(dict(environment[0]))
        elif drift == "secret-latest":
            environment[-1]["valueFrom"]["secretKeyRef"]["key"] = "latest"
        elif drift == "extra-secret":
            container["env"].append({
                "name": "EXTRA_SECRET",
                "valueFrom": {"secretKeyRef": {"name": "other", "key": "1"}},
            })
        elif drift == "env-from":
            container["envFrom"] = [{"secretRef": {"name": "forbidden"}}]
        elif drift == "volume":
            task_spec["volumes"] = [{"name": "forbidden"}]
        elif drift == "mount":
            container["volumeMounts"] = [{"name": "forbidden", "mountPath": "/x"}]
        elif drift == "runtime-job-spec-extra":
            value["spec"]["runExecutionToken"] = "forbidden-token"
        elif drift == "runtime-job-template-extra":
            job_template["unexpectedRuntime"] = True
        elif drift == "runtime-job-template-metadata-extra":
            job_template["metadata"]["labels"]["forbidden"] = "true"
        elif drift == "runtime-job-template-nonce-type":
            job_template["metadata"]["labels"]["client.knative.dev/nonce"] = True
        elif drift == "runtime-job-annotation-binary-auth":
            value["metadata"]["annotations"][
                "run.googleapis.com/binary-authorization"
            ] = "default"
        elif drift == "runtime-job-annotation-breakglass":
            value["metadata"]["annotations"][
                "run.googleapis.com/binary-authorization-breakglass"
            ] = "true"
        elif drift == "runtime-job-annotation-unknown":
            value["metadata"]["annotations"]["example.com/forbidden"] = "true"
        elif drift == "runtime-template-client-name-missing":
            job_template["metadata"]["annotations"].pop(
                "run.googleapis.com/client-name"
            )
        elif drift == "runtime-template-client-name-wrong":
            job_template["metadata"]["annotations"][
                "run.googleapis.com/client-name"
            ] = "other-client"
        elif drift == "runtime-template-client-name-type":
            job_template["metadata"]["annotations"][
                "run.googleapis.com/client-name"
            ] = True
        elif drift == "runtime-template-client-version-missing":
            job_template["metadata"]["annotations"].pop(
                "run.googleapis.com/client-version"
            )
        elif drift == "runtime-template-client-version-wrong":
            job_template["metadata"]["annotations"][
                "run.googleapis.com/client-version"
            ] = "999.0.0"
        elif drift == "runtime-template-client-version-type":
            job_template["metadata"]["annotations"][
                "run.googleapis.com/client-version"
            ] = True
        elif drift == "runtime-annotation-vpc":
            job_template["metadata"]["annotations"].update({
                "run.googleapis.com/vpc-access-connector": "projects/p/locations/r/connectors/c",
                "run.googleapis.com/vpc-access-egress": "all-traffic",
            })
        elif drift == "runtime-annotation-network":
            job_template["metadata"]["annotations"][
                "run.googleapis.com/network-interfaces"
            ] = '[{"network":"default"}]'
        elif drift == "runtime-annotation-encryption":
            job_template["metadata"]["annotations"][
                "run.googleapis.com/encryption-key"
            ] = "projects/p/locations/r/keyRings/k/cryptoKeys/c"
        elif drift == "runtime-annotation-unknown":
            job_template["metadata"]["annotations"]["example.com/forbidden"] = "true"
        elif drift == "runtime-execution-delay":
            execution_spec["delayExecution"] = True
        elif drift == "runtime-execution-priority":
            execution_spec["priorityTier"] = "FLEX"
        elif drift == "runtime-execution-extra":
            execution_spec["unexpectedRuntime"] = True
        elif drift == "runtime-task-template-extra":
            execution_spec["template"]["metadata"] = {
                "annotations": {
                    "run.googleapis.com/cloudsql-instances": deployed_connection,
                },
            }
        elif drift == "runtime-task-node-selector":
            task_spec["nodeSelector"] = {"run.googleapis.com/accelerator": "nvidia-l4"}
        elif drift == "runtime-task-extra":
            task_spec["unexpectedRuntime"] = True
        elif drift == "runtime-container-working-dir":
            container["workingDir"] = "/tmp"
        elif drift == "runtime-container-startup-probe":
            container["startupProbe"] = {"tcpSocket": {"port": 8080}}
        elif drift == "runtime-container-liveness-probe":
            container["livenessProbe"] = {"tcpSocket": {"port": 8080}}
        elif drift == "runtime-container-image-pull-policy":
            container["imagePullPolicy"] = "Always"
        elif drift == "runtime-container-extra":
            container["unexpectedRuntime"] = True
        elif drift == "generation":
            value["status"]["observedGeneration"] = generation - 1
        elif drift == "ready":
            value["status"]["conditions"][0]["status"] = "False"
    return value

if key[:4] == ("artifacts", "docker", "images", "describe") and any(
    item.startswith("--location") for item in args
):
    print("unsupported --location", file=sys.stderr)
    raise SystemExit(9)
if key[:3] == ("storage", "objects", "update") or "delete" in key:
    print("forbidden mutation", file=sys.stderr)
    raise SystemExit(9)
if "--public-access-prevention=unspecified" in args:
    print("forbidden public access", file=sys.stderr)
    raise SystemExit(9)

if key[:3] == ("storage", "buckets", "describe"):
    value = {
        "name": bucket,
        "location": "US-CENTRAL1",
        "uniform_bucket_level_access": True,
        "public_access_prevention": "enforced",
    }
elif key[:3] == ("storage", "objects", "describe"):
    uri = key[3]
    already_uploaded = any(
        event["tool"] == "gcloud"
        and event["args"][:2] == ["storage", "cp"]
        and uri in event["args"]
        for event in prior
    )
    if (
        not already_uploaded
        and (scenario == "fresh" or f"gs://{bucket}/graph/v1.2-kg1/" in uri)
    ):
        print("ERROR: HTTP 404 not found", file=sys.stderr)
        raise SystemExit(1)
    object_description = object_value(uri)
    if scenario == "description-array-singleton":
        value = [object_description]
    elif scenario == "description-array-multiple":
        value = [object_description, object_description]
    else:
        value = object_description
elif key[:2] == ("storage", "cp"):
    value = {}
elif key[:2] == ("storage", "rsync"):
    value = {}
elif key[:2] == ("storage", "ls"):
    for index in range(4545):
        print(f"gs://{bucket}/assets/posters/derived/T{index:05d}.webp")
    if scenario == "prefix-extra":
        print(f"gs://{bucket}/assets/posters/derived/rogue.txt")
    raise SystemExit(0)
elif key[:2] == ("builds", "submit"):
    if scenario == "windows-colon-argv":
        require_separate_argv("--tag")
    context = pathlib.Path(key[2]).resolve()
    repo = pathlib.Path(os.environ["FAKE_REPO_ROOT"]).resolve()
    forbidden = [
        context / "src" / ".env",
        context / "src" / "nested" / "private.pem",
        context / "src" / "key.json",
        context / "credentials" / "service-account.json",
        context / ".git",
    ]
    if context == repo or not (context / "src" / "app.py").is_file() or any(
        path.exists() for path in forbidden
    ):
        print("build context is not the clean committed archive", file=sys.stderr)
        raise SystemExit(9)
    value = {}
elif key[:4] == ("artifacts", "docker", "images", "describe"):
    value = {"image_summary": {"digest": "sha256:" + "a" * 64}}
elif key[:3] == ("secrets", "versions", "list"):
    secret_name = key[3]
    if secret_name not in {"hk-rag-db-password", "hk-rag-demo-key"}:
        print("unexpected secret inventory", file=sys.stderr)
        raise SystemExit(9)
    list_count = sum(
        event["tool"] == "gcloud"
        and event["args"][:4] == ["secrets", "versions", "list", secret_name]
        for event in prior
    )
    version_number = "5" if secret_name == "hk-rag-db-password" else "3"
    if list_count > 0 and (
        scenario == "db-secret-version-changed-before-promotion"
        and secret_name == "hk-rag-db-password"
        or scenario == "demo-secret-version-changed-before-promotion"
        and secret_name == "hk-rag-demo-key"
    ):
        version_number = "6" if secret_name == "hk-rag-db-password" else "4"
    version = {
        "name": f"projects/880586285913/secrets/{secret_name}/versions/{version_number}",
        "state": "ENABLED",
    }
    scenario_applies = (
        scenario.startswith("db-secret-version-") and secret_name == "hk-rag-db-password"
    ) or (
        scenario.startswith("secret-version-") and secret_name == "hk-rag-demo-key"
    )
    if scenario_applies and scenario.endswith("ambiguous"):
        value = [
            version,
            {
                "name": f"projects/880586285913/secrets/{secret_name}/versions/9",
                "state": "ENABLED",
            },
        ]
    elif scenario_applies and scenario.endswith("disabled"):
        version["state"] = "DISABLED"
        value = [version]
    elif scenario_applies and scenario.endswith("malformed"):
        version["name"] = f"projects/880586285913/secrets/{secret_name}/versions/latest"
        value = [version]
    elif scenario_applies and scenario.endswith("object"):
        value = version
    elif scenario_applies and scenario.endswith("scalar"):
        value = "not-an-array"
    elif scenario_applies and scenario.endswith("null"):
        value = None
    else:
        value = [version]
elif key[:3] == ("sql", "instances", "describe"):
    value = {"connectionName": f"{project}:us-central1:hk-movie-rag-pg"}
elif key[:3] == ("run", "jobs", "describe"):
    job_name = key[3]
    if job_name not in {"hk-movie-rag-ingest", "hk-movie-rag-poster-verify"}:
        raise SystemExit(9)
    value = deployed_job_description(job_name) or {
        "apiVersion": "run.googleapis.com/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name,
            "namespace": "880586285913",
            "labels": {"cloud.googleapis.com/location": "us-central1"},
        },
    }
elif key[:4] == ("run", "jobs", "executions", "list"):
    job_name = next(item.split("=", 1)[1] for item in args if item.startswith("--job="))
    if scenario == "job-active":
        value = [{
            "metadata": {"name": f"{job_name}-live1"},
            "completionStatus": "EXECUTION_RUNNING",
        }]
    else:
        value = []
elif key[:3] == ("run", "jobs", "deploy"):
    if scenario == "windows-colon-argv":
        for flag in (
            "--image",
            "--set-cloudsql-instances",
            "--set-env-vars",
            "--set-secrets",
            "--args",
        ):
            require_separate_argv(flag)
    value = {}
elif key[:3] == ("run", "jobs", "execute"):
    job_name = key[3]
    prior_executes = sum(
        event["tool"] == "gcloud"
        and event["args"][:4] == ["run", "jobs", "execute", job_name]
        for event in prior
    )
    if job_name == "hk-movie-rag-ingest":
        execution_id = f"{job_name}-{'abcde' if prior_executes == 0 else 'fghij'}"
    else:
        execution_id = f"{job_name}-pqrst"
    full_name = "projects/motionexpaiweb/locations/us-central1/jobs/" \
                f"{job_name}/executions/{execution_id}"
    if scenario == "existing":
        value = {"name": full_name}
    elif scenario == "job-wrong-name":
        value = {"metadata": {"name": "other-job-abcde"}}
    elif scenario == "job-ambiguous-name":
        value = {
            "name": full_name,
            "metadata": {"name": f"{job_name}-fghij"},
        }
    else:
        value = {"metadata": {"name": execution_id}}
elif key[:4] == ("run", "jobs", "executions", "describe"):
    execution_id = key[4]
    job_name = execution_id.rsplit("-", 1)[0]
    prior_describes = sum(
        event["tool"] == "gcloud"
        and event["args"][:4] == ["run", "jobs", "executions", "describe"]
        and event["args"][4] == execution_id
        for event in prior
    )
    if (
        scenario.startswith("job-spec-ingest-runtime-")
        and job_name == "hk-movie-rag-ingest"
    ):
        status = "False"
    elif scenario == "job-failure" and job_name == "hk-movie-rag-ingest":
        status = "False"
    elif scenario == "poster-job-failure" and job_name == "hk-movie-rag-poster-verify":
        status = "False"
    elif scenario == "job-timeout" or prior_describes == 0:
        status = "Unknown"
    else:
        status = "True"
    if scenario == "existing":
        state = "CONDITION_SUCCEEDED" if status == "True" else "CONDITION_RECONCILING"
        value = {
            "name": "projects/motionexpaiweb/locations/us-central1/jobs/"
                    f"{job_name}/executions/{key[4]}",
            "conditions": [{"type": "Completed", "state": state}],
        }
    else:
        value = {
            "metadata": {"name": key[4]},
            "status": {"conditions": [{"type": "Completed", "status": status}]},
        }
elif key[:2] == ("logging", "read"):
    execution_id = "hk-movie-rag-ingest-fghij"
    expected_filter = (
        'resource.type="cloud_run_job"'
        ' AND resource.labels.job_name="hk-movie-rag-ingest"'
        ' AND resource.labels.location="us-central1"'
        ' AND resource.labels.project_id="motionexpaiweb"'
        ' AND labels."run.googleapis.com/execution_name"="'
        + execution_id
        + '" AND logName="projects/motionexpaiweb/logs/run.googleapis.com%2Fstdout"'
        ' AND (jsonPayload.projection_id="v1.2-kg1"'
        r' OR textPayload=~"\\\"projection_id\\\":\\\"v1\\.2-kg1\\\"")'
    )
    if args != [
        "logging", "read", expected_filter, "--limit=2", "--order=asc",
        "--freshness=1d", "--project=motionexpaiweb", "--format=json",
    ]:
        raise SystemExit(9)
    entry = {
        "resource": {
            "type": "cloud_run_job",
            "labels": {
                "job_name": "hk-movie-rag-ingest",
                "location": "us-central1",
                "project_id": "motionexpaiweb",
            },
        },
        "labels": {"run.googleapis.com/execution_name": execution_id},
        "logName": "projects/motionexpaiweb/logs/run.googleapis.com%2Fstdout",
        "jsonPayload": {
            "active": True,
            "alias_count": 14602,
            "edge_count": 32083,
            "entity_count": 10730,
            "predicate_counts": {
                "ACTED_IN": 13740,
                "DIRECTED_BY": 5185,
                "HAS_GENRE": 6189,
                "WRITTEN_BY": 6969,
            },
            "projection_digest": "39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b",
            "projection_id": "v1.2-kg1",
            "rag_release_id": "v1.2-demo",
            "run_id": "a" * 32,
        },
    }
    if scenario == "graph-runtime-scope-drift":
        entry["resource"]["labels"]["job_name"] = "other-job"
    value = [entry, entry] if scenario == "graph-runtime-summary-duplicate" else [entry]
elif key[:2] == ("run", "deploy"):
    if scenario == "windows-colon-argv":
        for flag in (
            "--image",
            "--set-cloudsql-instances",
            "--set-env-vars",
            "--set-secrets",
        ):
            require_separate_argv(flag)
    deploy_candidate = new_revision
    if scenario == "deploy-candidate-equals-prior":
        deploy_candidate = old_revision
    elif scenario == "deploy-candidate-outside-service":
        deploy_candidate = "other-service-00006-new"
    elif scenario == "deploy-candidate-readback-mismatch":
        deploy_candidate = "hk-movie-rag-demo-00007-output"
    deploy_generation = 8
    deploy_observed_generation = 8
    deploy_ready = "True"
    deploy_invoker_disabled = "true"
    deploy_conditions: object = [{"type": "Ready", "status": deploy_ready}]
    if scenario == "deploy-result-stale-generation":
        deploy_observed_generation = 7
    elif scenario == "deploy-result-not-ready":
        deploy_conditions = [{"type": "Ready", "status": "False"}]
    elif scenario == "deploy-result-ready-bool":
        deploy_conditions = [{"type": "Ready", "status": True}]
    elif scenario == "deploy-result-conditions-object":
        deploy_conditions = {"type": "Ready", "status": "True"}
    elif scenario == "deploy-result-annotation-bool":
        deploy_invoker_disabled = True
    value = {
        "metadata": {
            "name": "hk-movie-rag-demo",
            "generation": deploy_generation,
            "annotations": {
                "run.googleapis.com/invoker-iam-disabled": deploy_invoker_disabled,
            },
        },
        "status": {
            "url": "https://hk-movie-rag-demo-abc-uc.a.run.app",
            "observedGeneration": deploy_observed_generation,
            "conditions": deploy_conditions,
            "latestCreatedRevisionName": deploy_candidate,
            "latestReadyRevisionName": deploy_candidate,
            "traffic": [
                {"revisionName": old_revision, "percent": 100},
                {
                    "revisionName": deploy_candidate,
                    "percent": 0,
                    "tag": "graph-atlas-candidate",
                    "url": "https://graph-atlas-candidate---hk-movie-rag-demo-abc-uc.a.run.app",
                },
            ],
        },
    }
    if scenario == "deploy-result-array-singleton":
        value = [value]
    elif scenario == "deploy-result-scalar":
        value = "invalid-deploy-result"
    elif scenario == "deploy-result-null":
        value = None
elif key[:3] == ("run", "services", "update-traffic"):
    target = next((item for item in args if item.startswith("--to-revisions=")), "")
    if scenario == "promotion-failure" and target == f"--to-revisions={new_revision}=100":
        print("simulated promotion failure", file=sys.stderr)
        raise SystemExit(8)
    if scenario == "rollback-failure" and target == f"--to-revisions={old_revision}=100":
        print("simulated rollback failure", file=sys.stderr)
        raise SystemExit(8)
    value = {}
elif key[:3] == ("run", "services", "describe"):
    describe_count = sum(
        event["tool"] == "gcloud"
        and event["args"][:4] == ["run", "services", "describe", "hk-movie-rag-demo"]
        for event in prior
    )
    deployed = any(
        event["tool"] == "gcloud"
        and event["args"][:3] == ["run", "deploy", "hk-movie-rag-demo"]
        for event in prior
    )
    candidate_present = deployed or scenario in {
        "preexisting-no-traffic-candidate",
        "preexisting-no-traffic-candidate-spec-drift",
        "preexisting-no-traffic-candidate-etag-race",
        "preexisting-no-traffic-candidate-v1-traffic-race",
        "preexisting-no-traffic-candidate-v2-traffic-race",
        "preexisting-candidate-is-ready",
    }
    promoted = any(
        (
            event["tool"] == "gcloud"
            and event["args"][:4]
            == ["run", "services", "update-traffic", "hk-movie-rag-demo"]
            and f"--to-revisions={new_revision}=100" in event["args"]
        )
        or (
            event["tool"] == "cloud_run_v2"
            and event.get("method") == "PATCH"
            and event.get("target_revision") == new_revision
            and event.get("accepted") is True
        )
        for event in prior
    )
    rolled_back = any(
        (
            event["tool"] == "gcloud"
            and event["args"][:4]
            == ["run", "services", "update-traffic", "hk-movie-rag-demo"]
            and f"--to-revisions={old_revision}=100" in event["args"]
        )
        or (
            event["tool"] == "cloud_run_v2"
            and event.get("method") == "PATCH"
            and event.get("target_revision") == old_revision
            and event.get("accepted") is True
        )
        for event in prior
    )
    cleaned = any(
        event["tool"] == "cloud_run_v2"
        and event.get("method") == "PATCH"
        and event.get("transition") == "cleanup"
        and event.get("accepted") is True
        for event in prior
    )
    rollback_cleaned = any(
        event["tool"] == "cloud_run_v2"
        and event.get("method") == "PATCH"
        and event.get("transition") == "rollback_cleanup"
        and event.get("accepted") is True
        for event in prior
    )
    annotations = {"run.googleapis.com/invoker-iam-disabled": "true"}
    if describe_count == 0 and scenario == "pre-service-annotation-false":
        annotations["run.googleapis.com/invoker-iam-disabled"] = "false"
    elif describe_count == 0 and scenario == "pre-service-annotation-missing":
        annotations = {}
    if deployed and not promoted and scenario == "service-annotation-false":
        annotations["run.googleapis.com/invoker-iam-disabled"] = "false"
    elif deployed and not promoted and scenario == "service-annotation-missing":
        annotations = {}
    url = "https://hk-movie-rag-demo-abc-uc.a.run.app"
    if describe_count == 0 and scenario == "pre-service-url-path-spoof":
        url = "https://evil.example/path.run.app"
    if deployed and not promoted and scenario == "service-url-invalid":
        url = "http://invalid.example"

    if promoted and not rolled_back and scenario == "post-url-mismatch":
        url = "https://changed-abc-uc.a.run.app"
    if rolled_back and scenario == "rollback-url-mismatch":
        url = "https://changed-abc-uc.a.run.app"

    generation = 7 if describe_count == 0 else 8
    observed_generation = generation
    service_ready = "True"
    if describe_count == 0 and scenario == "pre-service-stale-generation":
        observed_generation = 6
    elif describe_count == 0 and scenario == "pre-service-not-ready":
        service_ready = "False"
    elif deployed and not promoted and scenario == "candidate-service-stale-generation":
        observed_generation = 7
    elif deployed and not promoted and scenario == "candidate-service-not-ready":
        service_ready = "False"
    elif promoted and not rolled_back and scenario == "post-service-stale-generation":
        observed_generation = 7
    elif promoted and not rolled_back and scenario == "post-service-not-ready":
        service_ready = "False"
    elif rolled_back and scenario == "rollback-service-not-ready":
        service_ready = "False"
    if describe_count == 0 and scenario == "pre-service-ready-bool":
        service_ready = True
    if describe_count == 0 and scenario == "pre-service-annotation-bool":
        annotations["run.googleapis.com/invoker-iam-disabled"] = True

    if describe_count == 0:
        latest_created = old_revision
        latest_ready = old_revision
        traffic = [{
            "revisionName": old_revision,
            "percent": 100,
            "tag": None,
            "latestRevision": None,
        }]
        if scenario == "prior-traffic-missing":
            traffic = []
        elif scenario == "prior-traffic-split":
            traffic = [
                {"revisionName": old_revision, "percent": 90},
                {"revisionName": "hk-movie-rag-demo-00003-older", "percent": 10},
            ]
        elif scenario == "prior-traffic-tagged":
            traffic = [{"revisionName": old_revision, "percent": 100, "tag": "stable"}]
        elif scenario == "prior-traffic-non-100":
            traffic = [{"revisionName": old_revision, "percent": 99}]
        elif scenario == "prior-traffic-floating":
            traffic = [{"revisionName": old_revision, "latestRevision": True, "percent": 100}]
        elif scenario == "prior-traffic-latest-string":
            traffic = [{"revisionName": old_revision, "latestRevision": "false", "percent": 100}]
        elif scenario == "prior-traffic-string-percent":
            traffic = [{"revisionName": old_revision, "percent": "100"}]
        elif scenario == "prior-traffic-object":
            traffic = {"revisionName": old_revision, "percent": 100}
        elif scenario == "prior-latest-created-outside-service":
            latest_created = "other-service-00004-old"
        elif scenario in {
            "preexisting-no-traffic-candidate",
            "preexisting-no-traffic-candidate-spec-drift",
            "preexisting-no-traffic-candidate-etag-race",
            "preexisting-no-traffic-candidate-v1-traffic-race",
            "preexisting-no-traffic-candidate-v2-traffic-race",
        }:
            latest_created = new_revision
            traffic.append({
                "revisionName": new_revision,
                "percent": 0,
                "tag": "graph-atlas-candidate",
                "url": "https://graph-atlas-candidate---hk-movie-rag-demo-abc-uc.a.run.app",
            })
        elif scenario == "preexisting-candidate-is-ready":
            latest_created = new_revision
            latest_ready = new_revision
            traffic.append({
                "revisionName": new_revision,
                "percent": 0,
                "tag": "graph-atlas-candidate",
                "url": "https://graph-atlas-candidate---hk-movie-rag-demo-abc-uc.a.run.app",
            })
        elif scenario == "prior-latest-ready-third":
            latest_created = new_revision
            latest_ready = "hk-movie-rag-demo-00005-stale"
    elif candidate_present and not promoted:
        latest_created = new_revision
        latest_ready = old_revision
        traffic = [
            {"revisionName": old_revision, "percent": 100},
            {
                "revisionName": new_revision,
                "percent": 0,
                "tag": "graph-atlas-candidate",
                "url": "https://graph-atlas-candidate---hk-movie-rag-demo-abc-uc.a.run.app",
            },
        ]
        if scenario in {
            "candidate-ready-is-candidate",
            "v2-pre-ready-changed-after-v1",
        }:
            latest_ready = new_revision
        elif scenario == "candidate-latest-mismatch":
            latest_ready = "hk-movie-rag-demo-00005-stale"
        elif scenario == "candidate-prior-traffic-changed":
            traffic = [{"revisionName": new_revision, "percent": 100}]
        elif scenario == "preexisting-no-traffic-candidate-v1-traffic-race":
            traffic = [{"revisionName": new_revision, "percent": 100}]
        elif scenario == "candidate-prior-traffic-floating":
            traffic[0]["latestRevision"] = True
    elif rolled_back:
        latest_created = new_revision
        latest_ready = new_revision
        traffic = [{"revisionName": old_revision, "percent": 100}]
        if not rollback_cleaned:
            traffic.append(
                {
                    "revisionName": new_revision,
                    "percent": 0,
                    "tag": "graph-atlas-candidate",
                    "url": "https://graph-atlas-candidate---hk-movie-rag-demo-abc-uc.a.run.app",
                }
            )
        if scenario == "post-state-mismatch-rollback-ready-prior":
            latest_ready = old_revision
        elif scenario == "post-state-mismatch-rollback-ready-third":
            latest_ready = "hk-movie-rag-demo-00005-stale"
        if scenario == "rollback-verification-mismatch":
            traffic = [{"revisionName": new_revision, "percent": 100}]
    else:
        latest_created = new_revision
        latest_ready = new_revision
        traffic = [{"revisionName": new_revision, "percent": 100}]
        if not cleaned:
            traffic.append(
                {
                    "revisionName": new_revision,
                    "percent": 0,
                    "tag": "graph-atlas-candidate",
                    "url": "https://graph-atlas-candidate---hk-movie-rag-demo-abc-uc.a.run.app",
                }
            )
        if scenario in {
            "post-state-mismatch",
            "post-state-mismatch-rollback-ready-prior",
            "post-state-mismatch-rollback-ready-third",
        }:
            traffic = [{"revisionName": old_revision, "percent": 100}]
        elif scenario == "post-traffic-floating":
            traffic[0]["latestRevision"] = True
    service_name = "hk-movie-rag-demo"
    if describe_count == 0 and scenario == "pre-service-name-mismatch":
        service_name = "other-service"
    elif deployed and not promoted and scenario == "candidate-service-name-mismatch":
        service_name = "other-service"
    value = {
        "metadata": {"name": service_name, "generation": generation, "annotations": annotations},
        "status": {
            "url": url,
            "observedGeneration": observed_generation,
            "conditions": [{"type": "Ready", "status": service_ready}],
            "latestCreatedRevisionName": latest_created,
            "latestReadyRevisionName": latest_ready,
            "traffic": traffic,
        },
    }
    if describe_count == 0 and scenario == "pre-service-conditions-object":
        value["status"]["conditions"] = {"type": "Ready", "status": "True"}
    if describe_count == 0 and scenario == "pre-service-array-singleton":
        value = [value]
    elif describe_count == 0 and scenario == "pre-service-scalar":
        value = "invalid-service"
    elif deployed and not promoted and scenario == "candidate-service-array-singleton":
        value = [value]
    elif promoted and not rolled_back and scenario == "post-service-array-singleton":
        value = [value]
elif key[:3] == ("run", "revisions", "describe"):
    requested_revision = key[3]
    revision_name = requested_revision
    ready_status = "True"
    image = immutable_image
    revision_service_account = service_account
    cloudsql = instance_connection
    concurrency = 20
    timeout = 300
    ports = [{"containerPort": 8080, "name": "http1"}]
    resources = {"limits": {"cpu": "1", "memory": "1Gi"}}
    revision_annotations = {
        "run.googleapis.com/cloudsql-instances": cloudsql,
        "autoscaling.knative.dev/maxScale": "3",
    }
    command = None
    container_args = None
    volume_mounts = None
    volumes = None
    plain_env = {
        "GOOGLE_CLOUD_PROJECT": project,
        "VERTEX_LOCATION": "global",
        "RAG_RELEASE_ID": "v1.2-demo",
        "RAG_EMBEDDING_MODEL": "gemini-embedding-2",
        "RAG_EMBEDDING_DIMENSION": "768",
        "RAG_GENERATION_MODEL": "gemini-3.5-flash-lite",
        "RAG_RELEASE_BUCKET": bucket,
        "RAG_RELEVANCE_POLICY_SHA256": relevance_digest,
        "RAG_POSTER_AUTHORITY_SHA256": authority_digest,
        "RAG_IMAGE_DIGEST": immutable_image.split("@", 1)[1],
        "DB_NAME": "hk_movie_rag",
        "DB_USER": "hk_rag_app",
        "INSTANCE_CONNECTION_NAME": instance_connection,
        "RAG_GRAPH_ENABLED": os.environ["FAKE_GRAPH_ENABLED"],
    }
    secret_env = {
        "DB_PASSWORD": {"name": "hk-rag-db-password", "key": "5"},
        "RAG_DEMO_ACCESS_KEY": {"name": "hk-rag-demo-key", "key": "3"},
    }
    if os.environ["FAKE_GRAPH_ENABLED"] == "true":
        plain_env["RAG_GRAPH_PROJECTION_SHA256"] = (
            "39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b"
        )
    candidate_scenario = scenario if requested_revision == new_revision else ""
    if candidate_scenario == "revision-name-mismatch":
        revision_name = old_revision
    elif candidate_scenario == "revision-not-ready":
        ready_status = "False"
    elif candidate_scenario in {
        "revision-image-mismatch",
        "preexisting-no-traffic-candidate-spec-drift",
    }:
        image = image.replace("a" * 64, "b" * 64)
    elif candidate_scenario == "revision-service-account-mismatch":
        revision_service_account = "wrong@motionexpaiweb.iam.gserviceaccount.com"
    elif candidate_scenario == "revision-cloudsql-mismatch":
        cloudsql = "motionexpaiweb:us-central1:wrong-instance"
        revision_annotations["run.googleapis.com/cloudsql-instances"] = cloudsql
    elif candidate_scenario == "revision-env-mismatch":
        plain_env["RAG_RELEVANCE_POLICY_SHA256"] = "0" * 64
    elif candidate_scenario == "revision-image-digest-env-mismatch":
        plain_env["RAG_IMAGE_DIGEST"] = "sha256:" + "b" * 64
    elif candidate_scenario == "revision-secret-mismatch":
        secret_env["DB_PASSWORD"]["key"] = "latest"
    elif candidate_scenario == "revision-concurrency-mismatch":
        concurrency = 19
    elif candidate_scenario == "revision-timeout-mismatch":
        timeout = 299
    elif candidate_scenario == "revision-port-mismatch":
        ports = [{"containerPort": 8081, "name": "http1"}]
    elif candidate_scenario == "revision-port-name-mismatch":
        ports = [{"containerPort": 8080, "name": "wrong"}]
    elif candidate_scenario == "revision-cpu-mismatch":
        resources["limits"]["cpu"] = "1000m"
    elif candidate_scenario == "revision-memory-mismatch":
        resources["limits"]["memory"] = "2Gi"
    elif candidate_scenario == "revision-max-scale-mismatch":
        revision_annotations["autoscaling.knative.dev/maxScale"] = "4"
    elif candidate_scenario == "revision-min-scale-present":
        revision_annotations["autoscaling.knative.dev/minScale"] = "0"
    elif candidate_scenario == "revision-secret-alias-present":
        revision_annotations["run.googleapis.com/secrets"] = (
            "alias:projects/880586285913/secrets/hk-rag-db-password"
        )
    elif candidate_scenario == "revision-secret-alias-null":
        revision_annotations["run.googleapis.com/secrets"] = None
    elif candidate_scenario == "revision-ready-bool":
        ready_status = True
    elif candidate_scenario == "revision-image-bool":
        image = True
    elif candidate_scenario == "revision-service-account-bool":
        revision_service_account = True
    elif candidate_scenario == "revision-cloudsql-bool":
        revision_annotations["run.googleapis.com/cloudsql-instances"] = True
    elif candidate_scenario == "revision-max-scale-bool":
        revision_annotations["autoscaling.knative.dev/maxScale"] = True
    elif candidate_scenario == "revision-cpu-bool":
        resources["limits"]["cpu"] = True
    elif candidate_scenario == "revision-memory-bool":
        resources["limits"]["memory"] = True
    elif candidate_scenario == "revision-port-name-bool":
        ports = [{"containerPort": 8080, "name": True}]
    elif candidate_scenario == "revision-plain-env-bool":
        plain_env["GOOGLE_CLOUD_PROJECT"] = True
    elif candidate_scenario == "revision-secret-name-bool":
        secret_env["DB_PASSWORD"]["name"] = True
    elif candidate_scenario == "revision-secret-key-number":
        secret_env["DB_PASSWORD"]["key"] = 5
    elif candidate_scenario == "revision-command-present":
        command = ["python"]
    elif candidate_scenario == "revision-args-present":
        container_args = ["-m", "other"]
    elif candidate_scenario == "revision-volume-present":
        volumes = [{"name": "unexpected"}]
    elif candidate_scenario == "revision-volume-mount-present":
        volume_mounts = [{"name": "unexpected", "mountPath": "/unexpected"}]
    candidate_revision_describe_count = sum(
        event["tool"] == "gcloud"
        and event["args"][:4]
        == ["run", "revisions", "describe", new_revision]
        for event in prior
    )
    generation = 8
    observed_generation = 8
    if candidate_scenario == "revision-stale-generation":
        observed_generation = 7
    if (
        scenario == "post-revision-config-mismatch"
        and requested_revision == new_revision
        and candidate_revision_describe_count == 1
    ):
        resources["limits"]["memory"] = "2Gi"
    env = [{"name": name, "value": value} for name, value in plain_env.items()]
    env.extend(
        {
            "name": name,
            "valueFrom": {"secretKeyRef": value},
        }
        for name, value in secret_env.items()
    )
    if candidate_scenario == "revision-plain-env-extra-property":
        env[0]["unexpected"] = True
    elif candidate_scenario == "revision-secret-entry-extra-property":
        env[-1]["unexpected"] = True
    elif candidate_scenario == "revision-valuefrom-extra-property":
        env[-1]["valueFrom"]["unexpected"] = True
    elif candidate_scenario == "revision-secretref-extra-property":
        env[-1]["valueFrom"]["secretKeyRef"]["unexpected"] = True
    elif candidate_scenario == "revision-resources-extra-property":
        resources["unexpected"] = True
    elif candidate_scenario == "revision-port-extra-property":
        ports[0]["unexpected"] = True
    value = {
        "metadata": {
            "name": revision_name,
            "generation": generation,
            "annotations": revision_annotations,
        },
        "spec": {
            "serviceAccountName": revision_service_account,
            "containerConcurrency": concurrency,
            "timeoutSeconds": timeout,
            "containers": [{
                "image": image,
                "ports": ports,
                "env": env,
                "resources": resources,
                **({"command": command} if command is not None else {}),
                **({"args": container_args} if container_args is not None else {}),
                **({"volumeMounts": volume_mounts} if volume_mounts is not None else {}),
            }],
            **({"volumes": volumes} if volumes is not None else {}),
        },
        "status": {
            "observedGeneration": observed_generation,
            "conditions": [
                {"type": "Ready", "status": ready_status, "reason": "Retired"}
            ],
        },
    }
    if candidate_scenario == "revision-conditions-object":
        value["status"]["conditions"] = {"type": "Ready", "status": "True"}
    elif candidate_scenario == "revision-containers-object":
        value["spec"]["containers"] = value["spec"]["containers"][0]
    elif candidate_scenario == "revision-ports-object":
        value["spec"]["containers"][0]["ports"] = ports[0]
    if candidate_scenario == "revision-array-singleton":
        value = [value]
    elif candidate_scenario == "revision-scalar":
        value = "invalid-revision"
else:
    print(json.dumps({"unexpected": args}), file=sys.stderr)
    raise SystemExit(9)
print(json.dumps(value))
""".strip()
        + "\n",
        encoding="utf-8",
    )
    (bin_dir / "uv.ps1").write_text(
        f'& "{sys.executable}" "{fake_uv}" @args\nexit $LASTEXITCODE\n',
        encoding="utf-8",
    )
    (bin_dir / "gcloud.ps1").write_text(
        f'& "{sys.executable}" "{fake_gcloud}" @args\nexit $LASTEXITCODE\n',
        encoding="utf-8",
    )


@pytest.fixture(scope="module")
def deploy_fixture(tmp_path_factory: pytest.TempPathFactory) -> dict[str, object]:
    temp = tmp_path_factory.mktemp("full-deploy")
    repo = temp / "repo"
    script_dir = repo / "scripts" / "gcp"
    script_dir.mkdir(parents=True)
    shutil.copy2(DEPLOY, script_dir / DEPLOY.name)
    (repo / "config").mkdir()
    (repo / "config" / "rag_demo.yaml").write_text("fixture: true\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("SAFE = True\n", encoding="utf-8")
    graph_projection = _write_graph_projection_fixture(repo)
    (repo / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (repo / "pyproject.toml").write_text("[project]\nname='fixture'\n", encoding="utf-8")
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text(
        ".env\n*.pem\nkey.json\n*_key.json\ncredentials/\n", encoding="utf-8"
    )
    _git(repo, "init")
    _git(repo, "config", "user.email", "tests@example.invalid")
    _git(repo, "config", "user.name", "tests")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fixture")
    (repo / "src" / ".env").write_text("SECRET=ignored\n", encoding="utf-8")
    (repo / "src" / "nested").mkdir()
    (repo / "src" / "nested" / "private.pem").write_text("ignored pem\n", encoding="utf-8")
    (repo / "src" / "key.json").write_text('{"ignored":"key"}\n', encoding="utf-8")
    (repo / "credentials").mkdir()
    (repo / "credentials" / "service-account.json").write_text(
        '{"ignored":"credential"}\n', encoding="utf-8"
    )
    source = temp / "source"
    bundle_dir, movie_ids = _write_release_fixture(source)
    bin_dir = temp / "bin"
    bin_dir.mkdir()
    _write_fake_tools(bin_dir)
    return {
        "script": script_dir / DEPLOY.name,
        "source": source,
        "bundle_dir": bundle_dir,
        "movie_ids": movie_ids,
        "graph_projection": graph_projection,
        "bin": bin_dir,
        "temp": temp,
    }


def _run_apply(
    fixture: dict[str, object],
    scenario: str,
    *,
    exact_v2_test_sentinel: bool = True,
    graph_enabled: bool = False,
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, object]]]:
    temp = fixture["temp"]
    assert isinstance(temp, Path)
    log = temp / f"events-{scenario}.jsonl"
    log.unlink(missing_ok=True)
    cloud_run_v2 = _FakeCloudRunV2(scenario, log)
    cloud_run_v2.start()
    env = os.environ.copy()
    env["PATH"] = f"{fixture['bin']}{os.pathsep}{env['PATH']}"
    env["FAKE_DEPLOY_SCENARIO"] = scenario
    env["FAKE_EVENT_LOG"] = str(log)
    env["FAKE_BUNDLE_DIR"] = str(fixture["bundle_dir"])
    env["FAKE_GRAPH_DIR"] = str(fixture["graph_projection"])
    env["FAKE_GRAPH_ENABLED"] = "true" if graph_enabled else "false"
    env["FAKE_REPO_ROOT"] = str(Path(fixture["script"]).parents[2])
    if exact_v2_test_sentinel:
        env["RAG_DEMO_TEST_MODE"] = "offline-fake-gcloud"
    else:
        env.pop("RAG_DEMO_TEST_MODE", None)
    for name in _CHILD_SECRET_VARIABLES:
        env[name] = _DATABASE_CANARY
    env["RAG_DEMO_ACCESS_KEY"] = _ACCESS_CANARY
    env["GOOGLE_APPLICATION_CREDENTIALS"] = "LOCAL-CREDENTIAL-CANARY"
    env["GOOGLE_CLOUD_LOCATION"] = "wrong-location"
    env["GOOGLE_CLOUD_PROJECT"] = "wrong-project"
    try:
        command = [
            _powershell(),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(fixture["script"]),
            "-ProjectId",
            "motionexpaiweb",
            "-Region",
            "us-central1",
            "-SourceRoot",
            str(fixture["source"]),
            "-BundleDirectory",
            str(fixture["bundle_dir"]),
            "-TestCloudRunV2Origin",
            cloud_run_v2.origin,
            "-Apply",
        ]
        if graph_enabled:
            command[command.index("-Apply") : command.index("-Apply")] = [
                "-EnableGraphAtlas",
                "-GraphProjectionDirectory",
                str(fixture["graph_projection"]),
            ]
        if exact_v2_test_sentinel:
            apply_index = command.index("-Apply")
            command[apply_index:apply_index] = [
                "-TestJobPollMilliseconds",
                "10",
                "-TestJobDeadlineSeconds",
                "1",
            ]
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=120,
        )
    finally:
        cloud_run_v2.close()
    events = (
        [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        if log.exists()
        else []
    )
    return result, events


def _gcloud_calls(events: list[dict[str, object]]) -> list[list[str]]:
    return [event["args"] for event in events if event["tool"] == "gcloud"]  # type: ignore[misc]


def _expected_job_deploy_call(
    *,
    job_name: str,
    image_digest: str,
    environment: tuple[str, ...],
    arguments: tuple[str, ...],
    secret_version: str,
) -> list[str]:
    return [
        "run",
        "jobs",
        "deploy",
        job_name,
        "--image",
        ("us-central1-docker.pkg.dev/motionexpaiweb/hk-movie-rag/demo@sha256:" + image_digest),
        "--region=us-central1",
        "--service-account=hk-rag-runtime@motionexpaiweb.iam.gserviceaccount.com",
        "--set-cloudsql-instances",
        "motionexpaiweb:us-central1:hk-movie-rag-pg",
        "--set-env-vars",
        ",".join(environment),
        "--set-secrets",
        f"DB_PASSWORD=hk-rag-db-password:{secret_version}",
        "--command=hk-movie-rag",
        "--args",
        ",".join(arguments),
        "--tasks=1",
        "--parallelism=1",
        "--max-retries=0",
        "--task-timeout=86400s",
        "--cpu=2",
        "--memory=2Gi",
        "--project=motionexpaiweb",
        "--quiet",
    ]


def _traffic_calls(calls: list[list[str]]) -> list[list[str]]:
    return [
        call
        for call in calls
        if call[:4] == ["run", "services", "update-traffic", "hk-movie-rag-demo"]
    ]


def _v2_events(events: list[dict[str, object]]) -> list[dict[str, object]]:
    return [event for event in events if event["tool"] == "cloud_run_v2"]


def _v2_patches(events: list[dict[str, object]]) -> list[dict[str, object]]:
    return [event for event in _v2_events(events) if event.get("method") == "PATCH"]


def _mutating_calls(calls: list[list[str]]) -> list[list[str]]:
    return [
        call
        for call in calls
        if call[:2] in (["storage", "cp"], ["storage", "rsync"], ["builds", "submit"])
        or call[:3] in (["run", "jobs", "deploy"], ["run", "jobs", "execute"])
        or call[:2] == ["run", "deploy"]
        or call[:3] == ["run", "services", "update-traffic"]
    ]


def test_cloud_run_v2_origin_override_requires_the_exact_offline_fixture_sentinel(
    deploy_fixture: dict[str, object],
) -> None:
    """Breaks if a production credential can be redirected by an endpoint argument."""
    result, events = _run_apply(
        deploy_fixture,
        "fresh",
        exact_v2_test_sentinel=False,
    )
    assert result.returncode != 0
    assert json.loads(result.stdout) == {
        "schema_version": "rag-demo-deployment-result/v2",
        "status": "failed",
        "stage": "apply_initialization",
        "error_code": "deployment_apply_initialization_failed",
        "release_id": "v1.2-demo",
        "graph_atlas_enabled": False,
        "prior_revision": None,
        "candidate_revision": None,
        "graph_execution": None,
        "prior_smoke_passed": False,
        "candidate_smoke_passed": False,
        "promotion_completed": False,
        "stable_smoke_passed": False,
        "tag_cleanup_completed": False,
        "rollback_status": "not_used",
    }
    assert not events
    assert result.stderr == ""
    assert _TEST_BEARER not in result.stdout
    assert "fixture-etag" not in result.stdout
    assert _TEST_BEARER not in result.stderr
    assert "fixture-etag" not in result.stderr


def test_deploy_processes_have_bounded_redacted_deadlines() -> None:
    source = DEPLOY.read_text(encoding="utf-8")
    assert ".WaitForExit()" not in source
    assert source.count("WaitForExit($TimeoutSeconds * 1000)") >= 2
    assert "failed without exposing command output" in source


def test_current_sdk_accepts_immutable_storage_preconditions() -> None:
    gcloud = shutil.which("gcloud")
    if gcloud is None:
        pytest.skip("gcloud is unavailable")
    for command in ([gcloud, "storage", "cp", "--help"], [gcloud, "storage", "rsync", "--help"]):
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        assert "--if-generation-match" in result.stdout


def test_current_sdk_supports_nonblocking_job_start_list_and_describe() -> None:
    gcloud = shutil.which("gcloud")
    if gcloud is None:
        pytest.skip("gcloud is unavailable")
    expectations = [
        ([gcloud, "run", "jobs", "execute", "--help"], ["--async", "--wait"]),
        ([gcloud, "run", "jobs", "executions", "list", "--help"], ["--job"]),
        ([gcloud, "run", "jobs", "executions", "describe", "--help"], ["EXECUTION"]),
    ]
    for command, expected in expectations:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        synopsis = result.stdout.split("DESCRIPTION", 1)[0]
        assert all(flag in synopsis for flag in expected)

    source = DEPLOY.read_text(encoding="utf-8")
    execute_block = source.split("'run', 'jobs', 'execute'", 1)[1].split(")", 1)[0]
    assert "--wait" not in execute_block and "--async" not in execute_block
    assert "'run', 'jobs', 'executions', 'list'" in source
    assert "'run', 'jobs', 'executions', 'describe'" in source


def test_current_sdk_supports_disabling_the_invoker_iam_check() -> None:
    gcloud = shutil.which("gcloud")
    if gcloud is None:
        pytest.skip("gcloud is unavailable")
    result = subprocess.run(
        [gcloud, "run", "deploy", "--help"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "--[no-]invoker-iam-check" in result.stdout


def test_service_deploy_disables_invoker_check_without_public_iam_grant() -> None:
    source = DEPLOY.read_text(encoding="utf-8")
    service_block = source.split("'run', 'deploy', $service", 1)[1].split(")", 1)[0]
    assert "--no-invoker-iam-check" in service_block
    assert "--allow-unauthenticated" not in service_block
    assert "allUsers" not in source


def test_image_tag_and_archive_share_one_full_immutable_commit() -> None:
    source = DEPLOY.read_text(encoding="utf-8")
    assert "'rev-parse', '--verify', 'HEAD^{commit}'" in source
    assert "'^(?:[0-9a-f]{40}|[0-9a-f]{64})$'" in source
    assert "$gitSha = $gitCommit.Substring(0, 12)" in source
    archive_block = source.split("'archive', '--format=zip'", 1)[1].split(")", 1)[0]
    assert "$gitCommit" in archive_block
    assert "'HEAD'" not in archive_block


def test_deploy_rejects_tracked_and_staged_dirt_before_archive(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    script_dir = repo / "scripts" / "gcp"
    script_dir.mkdir(parents=True)
    shutil.copy2(DEPLOY, script_dir / DEPLOY.name)
    (repo / "config").mkdir()
    config = repo / "config" / "rag_demo.yaml"
    config.write_text("fixture: clean\n", encoding="utf-8")
    _git(repo, "init")
    _git(repo, "config", "user.email", "tests@example.invalid")
    _git(repo, "config", "user.name", "tests")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "fixture")
    source = tmp_path / "source"
    source.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "gcloud-called"
    (fake_bin / "gcloud.ps1").write_text(
        f'Set-Content -LiteralPath "{marker}" -Value called\nexit 97\n', encoding="utf-8"
    )
    env = os.environ.copy()
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                _powershell(),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(script_dir / DEPLOY.name),
                "-ProjectId",
                "motionexpaiweb",
                "-Region",
                "us-central1",
                "-SourceRoot",
                str(source),
                "-Apply",
            ],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=30,
        )

    expected_failure = {
        "schema_version": "rag-demo-deployment-result/v2",
        "status": "failed",
        "stage": "local_preflight",
        "error_code": "deployment_local_preflight_failed",
        "release_id": "v1.2-demo",
        "graph_atlas_enabled": False,
        "prior_revision": None,
        "candidate_revision": None,
        "graph_execution": None,
        "prior_smoke_passed": False,
        "candidate_smoke_passed": False,
        "promotion_completed": False,
        "stable_smoke_passed": False,
        "tag_cleanup_completed": False,
        "rollback_status": "not_used",
    }

    config.write_text("fixture: tracked-dirty\n", encoding="utf-8")
    tracked = run()
    assert tracked.returncode != 0
    assert json.loads(tracked.stdout) == expected_failure
    assert tracked.stderr == ""
    assert not marker.exists()

    _git(repo, "add", str(config.relative_to(repo)))
    staged = run()
    assert staged.returncode != 0
    assert json.loads(staged.stdout) == expected_failure
    assert staged.stderr == ""
    assert not marker.exists()


def test_deploy_fails_before_gcp_when_head_advances_after_capture(
    deploy_fixture: dict[str, object],
) -> None:
    result, events = _run_apply(deploy_fixture, "head-advance")
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "rag_bundle_verify"
    assert not any(event["tool"] == "gcloud" for event in events)


@pytest.mark.parametrize("scenario", ["fresh", "existing", "legacy-metadata"])
def test_full_fake_deploy_apply_is_immutable_ordered_and_redacted(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["poster_object_count"] == 4_545
    assert report["job_execution"] == "hk-movie-rag-ingest-abcde"
    assert report["poster_verify_execution"] == "hk-movie-rag-poster-verify-pqrst"
    assert report["graph_atlas"] == {
        "enabled": False,
        "local_verification": None,
        "manifest_file_sha256": None,
        "objects": [],
        "activation": None,
    }
    assert report["prior_smoke"]["passed"] is True
    assert report["candidate_smoke"]["passed"] is True
    assert report["promotion"] == {"completed": True, "revision": _NEW_REVISION}
    assert report["stable_smoke"]["passed"] is True
    assert report["tag_cleanup"] == {
        "completed": True,
        "tag": "graph-atlas-candidate",
    }
    assert _ACCESS_CANARY not in result.stdout + result.stderr
    assert _DATABASE_CANARY not in result.stdout + result.stderr
    assert "secret" not in result.stderr.lower()

    gcloud_calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    gcloud_events = [event for event in events if event["tool"] == "gcloud"]
    assert all(set(event["ambient_google"].values()) == {None} for event in gcloud_events)
    assert all(event["test_mode"] == "offline-fake-gcloud" for event in gcloud_events)
    assert all(not any(event["child_secret_presence"].values()) for event in gcloud_events)
    assert all(event["local_credential_present"] is True for event in gcloud_events)
    cp_calls = [call for call in gcloud_calls if call[:2] == ["storage", "cp"]]
    assert len(cp_calls) == (2 if scenario == "fresh" else 0)
    assert all("--if-generation-match=0" in call for call in cp_calls)
    assert all("/rag/v1.2-demo-mvp1/" in call[3] for call in cp_calls)
    assert not any("/rag/v1.2-demo/" in argument for call in cp_calls for argument in call)
    rsync = next(call for call in gcloud_calls if call[:2] == ["storage", "rsync"])
    assert "--checksums-only" in rsync
    assert "--if-generation-match=0" in rsync
    assert not any(call[:3] == ["storage", "objects", "update"] for call in gcloud_calls)
    assert not any("delete" in call for call in gcloud_calls)
    service_deploy = next(
        call for call in gcloud_calls if call[:3] == ["run", "deploy", "hk-movie-rag-demo"]
    )
    assert "--no-invoker-iam-check" in service_deploy
    assert "--no-traffic" in service_deploy
    assert service_deploy[service_deploy.index("--tag") + 1] == "graph-atlas-candidate"
    assert "--allow-unauthenticated" not in service_deploy
    assert all("allUsers" not in argument for call in gcloud_calls for argument in call)
    build_call = next(call for call in gcloud_calls if call[:2] == ["builds", "submit"])
    build_context = Path(build_call[2])
    repo = Path(deploy_fixture["script"]).parents[2]
    head = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD^{commit}"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.strip()
    assert build_call[build_call.index("--tag") + 1].endswith(f":{head[:12]}")
    assert build_context != Path(deploy_fixture["script"]).parents[2]
    assert not build_context.exists()
    execute_calls = [call for call in gcloud_calls if call[:3] == ["run", "jobs", "execute"]]
    assert [call[3] for call in execute_calls] == [
        "hk-movie-rag-ingest",
        "hk-movie-rag-poster-verify",
    ]
    job_deploy_calls = [call for call in gcloud_calls if call[:3] == ["run", "jobs", "deploy"]]
    assert job_deploy_calls == [
        _expected_job_deploy_call(
            job_name="hk-movie-rag-ingest",
            image_digest="a" * 64,
            environment=(
                "DB_NAME=hk_movie_rag",
                "DB_USER=hk_rag_app",
                "INSTANCE_CONNECTION_NAME=motionexpaiweb:us-central1:hk-movie-rag-pg",
                "RAG_GCP_PROJECT_ID=motionexpaiweb",
                "RAG_VERTEX_LOCATION=global",
            ),
            arguments=(
                "ingest-rag-bundle",
                (
                    "gs://motionexpaiweb-880586285913-hk-movie-rag-release/"
                    "rag/v1.2-demo-mvp1/rag_release_manifest.json"
                ),
                "--require-existing-active",
                "--require-embedded",
                "0",
                "--require-skipped",
                "4664",
            ),
            secret_version="5",
        ),
        _expected_job_deploy_call(
            job_name="hk-movie-rag-poster-verify",
            image_digest="a" * 64,
            environment=(
                "DB_NAME=hk_movie_rag",
                "DB_USER=hk_rag_app",
                "INSTANCE_CONNECTION_NAME=motionexpaiweb:us-central1:hk-movie-rag-pg",
                "GOOGLE_CLOUD_PROJECT=motionexpaiweb",
            ),
            arguments=(
                "verify-poster-fleet",
                "--release-id",
                "v1.2-demo",
                "--bucket",
                "motionexpaiweb-880586285913-hk-movie-rag-release",
                "--workers",
                "16",
            ),
            secret_version="5",
        ),
    ]
    deploy_indexes = [
        index for index, call in enumerate(gcloud_calls) if call[:3] == ["run", "jobs", "deploy"]
    ]
    assert len(deploy_indexes) == 2
    for deploy_index in deploy_indexes:
        deploy_call = gcloud_calls[deploy_index]
        job_name = deploy_call[3]
        describe_index = next(
            index
            for index in range(deploy_index + 1, len(gcloud_calls))
            if gcloud_calls[index][:4] == ["run", "jobs", "describe", job_name]
        )
        active_check_index = next(
            index
            for index in range(describe_index + 1, len(gcloud_calls))
            if gcloud_calls[index][:4] == ["run", "jobs", "executions", "list"]
            and f"--job={job_name}" in gcloud_calls[index]
        )
        execute_index = next(
            index
            for index in range(active_check_index + 1, len(gcloud_calls))
            if gcloud_calls[index][:4] == ["run", "jobs", "execute", job_name]
        )
        assert deploy_index < describe_index < active_check_index < execute_index
        assert "--parallelism=1" in deploy_call
    for execute_call in execute_calls:
        job_name = execute_call[3]
        execution_list_index = next(
            index
            for index, call in enumerate(gcloud_calls)
            if call[:4] == ["run", "jobs", "executions", "list"] and f"--job={job_name}" in call
        )
        execution_start_index = gcloud_calls.index(execute_call)
        assert execution_list_index < execution_start_index
        assert "--wait" not in execute_call and "--async" not in execute_call
    describe_calls = [
        call for call in gcloud_calls if call[:4] == ["run", "jobs", "executions", "describe"]
    ]
    assert len(describe_calls) == 4
    assert {call[4] for call in describe_calls} == {
        "hk-movie-rag-ingest-abcde",
        "hk-movie-rag-poster-verify-pqrst",
    }

    first_gcloud = next(index for index, event in enumerate(events) if event["tool"] == "gcloud")
    assert [event["args"][2] for event in events[:first_gcloud]] == [
        "verify-release",
        "build-rag-bundle",
        "verify-rag-bundle",
    ]
    prefixes = [tuple(call[:3]) for call in gcloud_calls]
    assert prefixes.index(("storage", "buckets", "describe")) < prefixes.index(
        ("storage", "rsync", str(deploy_fixture["source"]) + "\\assets\\posters\\derived")
    )
    assert prefixes.index(("builds", "submit", str(build_context))) < prefixes.index(
        ("run", "jobs", "deploy")
    )
    verifier_execute_index = next(
        index
        for index, call in enumerate(gcloud_calls)
        if call[:4] == ["run", "jobs", "execute", "hk-movie-rag-poster-verify"]
    )
    assert verifier_execute_index < prefixes.index(("run", "deploy", "hk-movie-rag-demo"))
    service_describes = [
        index
        for index, call in enumerate(gcloud_calls)
        if call[:4] == ["run", "services", "describe", "hk-movie-rag-demo"]
    ]
    assert len(service_describes) == 4
    assert service_describes[0] < prefixes.index(
        ("storage", "rsync", str(deploy_fixture["source"]) + "\\assets\\posters\\derived")
    )
    assert prefixes.index(("run", "deploy", "hk-movie-rag-demo")) < service_describes[1]
    service_env = service_deploy[service_deploy.index("--set-env-vars") + 1].split(",")
    assert "RAG_GRAPH_ENABLED=false" in service_env
    assert not any(item.startswith("RAG_GRAPH_PROJECTION_SHA256=") for item in service_env)
    uv_events = [event for event in events if event["tool"] == "uv"]
    smoke_events = [event for event in uv_events if event["args"][:2] == ["run", "python"]]
    ordinary_events = [event for event in uv_events if event not in smoke_events]
    assert len(smoke_events) == 3
    for event in smoke_events:
        presence = event["child_secret_presence"]
        assert presence["RAG_DEMO_ACCESS_KEY"] is True
        assert presence["RAG_EXPECTED_PRIVATE_BUCKET"] is True
        assert all(
            present is False
            for name, present in presence.items()
            if name not in {"RAG_DEMO_ACCESS_KEY", "RAG_EXPECTED_PRIVATE_BUCKET"}
        )
        assert event["local_credential_present"] is False
    assert all(not any(event["child_secret_presence"].values()) for event in ordinary_events)
    assert all(event["local_credential_present"] is False for event in ordinary_events)


def test_job_readback_reflects_omitted_deploy_service_account_before_execution(
    deploy_fixture: dict[str, object], tmp_path: Path
) -> None:
    """Breaks if the fake describes a canonical Job instead of the deploy argv."""
    source_repo = Path(deploy_fixture["script"]).parents[2]
    mutated_repo = tmp_path / "repo"
    shutil.copytree(source_repo, mutated_repo)
    script = mutated_repo / "scripts" / "gcp" / DEPLOY.name
    source = script.read_text(encoding="utf-8")
    flag = '    "--service-account=$serviceAccount",\n'
    assert flag in source
    script.write_text(source.replace(flag, "", 1), encoding="utf-8")
    _git(mutated_repo, "add", ".")
    _git(mutated_repo, "commit", "-m", "omit ingest job service account")
    fixture = {
        **deploy_fixture,
        "script": script,
        "temp": tmp_path,
    }

    result, events = _run_apply(fixture, "fresh")

    assert result.returncode == 1
    assert result.stdout, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "rag_ingest_job"
    calls = _gcloud_calls(events)
    deploy_index = next(
        index
        for index, call in enumerate(calls)
        if call[:4] == ["run", "jobs", "deploy", "hk-movie-rag-ingest"]
    )
    assert calls[deploy_index + 1][:4] == [
        "run",
        "jobs",
        "describe",
        "hk-movie-rag-ingest",
    ]
    assert not any(
        call[:4] == ["run", "jobs", "execute", "hk-movie-rag-ingest"]
        for call in calls[deploy_index + 1 :]
    )


@pytest.mark.parametrize(
    ("scenario", "expected_stage", "prior_execute_count"),
    [
        ("job-spec-ingest-name", "rag_ingest_job", 0),
        ("job-spec-ingest-project", "rag_ingest_job", 0),
        ("job-spec-ingest-location", "rag_ingest_job", 0),
        ("job-spec-ingest-image", "rag_ingest_job", 0),
        ("job-spec-ingest-service-account", "rag_ingest_job", 0),
        ("job-spec-ingest-cloudsql", "rag_ingest_job", 0),
        ("job-spec-ingest-command", "rag_ingest_job", 0),
        ("job-spec-ingest-args-order", "rag_ingest_job", 0),
        ("job-spec-ingest-task-count", "rag_ingest_job", 0),
        ("job-spec-ingest-parallelism", "rag_ingest_job", 0),
        ("job-spec-ingest-retry", "rag_ingest_job", 0),
        ("job-spec-ingest-timeout", "rag_ingest_job", 0),
        ("job-spec-ingest-resources", "rag_ingest_job", 0),
        ("job-spec-ingest-containers", "rag_ingest_job", 0),
        ("job-spec-ingest-env-missing", "rag_ingest_job", 0),
        ("job-spec-ingest-env-extra", "rag_ingest_job", 0),
        ("job-spec-ingest-env-duplicate", "rag_ingest_job", 0),
        ("job-spec-ingest-secret-latest", "rag_ingest_job", 0),
        ("job-spec-ingest-extra-secret", "rag_ingest_job", 0),
        ("job-spec-ingest-env-from", "rag_ingest_job", 0),
        ("job-spec-ingest-volume", "rag_ingest_job", 0),
        ("job-spec-ingest-mount", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-root-extra", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-job-metadata-extra", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-job-spec-extra", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-job-template-extra", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-job-template-metadata-extra", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-job-template-nonce-type", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-job-annotation-binary-auth", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-job-annotation-breakglass", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-job-annotation-unknown", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-template-client-name-missing", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-template-client-name-wrong", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-template-client-name-type", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-template-client-version-missing", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-template-client-version-wrong", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-template-client-version-type", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-annotation-vpc", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-annotation-network", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-annotation-encryption", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-annotation-unknown", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-execution-delay", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-execution-priority", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-execution-extra", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-task-template-extra", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-task-node-selector", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-task-extra", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-container-working-dir", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-container-startup-probe", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-container-liveness-probe", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-container-image-pull-policy", "rag_ingest_job", 0),
        ("job-spec-ingest-runtime-container-extra", "rag_ingest_job", 0),
        ("job-spec-ingest-generation", "rag_ingest_job", 0),
        ("job-spec-ingest-ready", "rag_ingest_job", 0),
        ("job-spec-graph-env-missing", "graph_activation_job", 1),
        ("job-spec-poster-args-order", "poster_verify_job", 2),
    ],
)
def test_post_deploy_job_observation_rejects_every_runtime_drift_before_execution(
    deploy_fixture: dict[str, object],
    scenario: str,
    expected_stage: str,
    prior_execute_count: int,
) -> None:
    """Breaks if a deployed Job can execute before its observed v1 spec is proven exact."""
    result, events = _run_apply(deploy_fixture, scenario, graph_enabled=True)

    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt == {
        "schema_version": "rag-demo-deployment-result/v2",
        "status": "failed",
        "stage": expected_stage,
        "error_code": f"deployment_{expected_stage}_failed",
        "release_id": "v1.2-demo",
        "graph_atlas_enabled": True,
        "prior_revision": _OLD_REVISION,
        "candidate_revision": None,
        "graph_execution": (
            "hk-movie-rag-ingest-fghij" if expected_stage == "poster_verify_job" else None
        ),
        "prior_smoke_passed": True,
        "candidate_smoke_passed": False,
        "promotion_completed": False,
        "stable_smoke_passed": False,
        "tag_cleanup_completed": False,
        "rollback_status": "not_used",
    }
    assert result.stderr == ""
    serialized = result.stdout + result.stderr
    assert _ACCESS_CANARY not in serialized
    assert _DATABASE_CANARY not in serialized
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    executes = [call for call in calls if call[:3] == ["run", "jobs", "execute"]]
    assert len(executes) == prior_execute_count
    mismatched_job = (
        "hk-movie-rag-poster-verify"
        if expected_stage == "poster_verify_job"
        else "hk-movie-rag-ingest"
    )
    deploy_index = max(
        index
        for index, call in enumerate(calls)
        if call[:4] == ["run", "jobs", "deploy", mismatched_job]
    )
    assert calls[deploy_index + 1][:4] == ["run", "jobs", "describe", mismatched_job]
    assert not any(
        call[:4] == ["run", "jobs", "execute", mismatched_job] for call in calls[deploy_index + 1 :]
    )


def test_full_fake_deploy_apply_graph_enabled_uses_exact_projection_and_activation(
    deploy_fixture: dict[str, object],
) -> None:
    result, events = _run_apply(deploy_fixture, "fresh", graph_enabled=True)

    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    graph = report["graph_atlas"]
    assert graph["enabled"] is True
    assert graph["local_verification"] == {
        "projection_id": "v1.2-kg1",
        "projection_digest": ("39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b"),
        "entity_count": 10730,
        "alias_count": 14602,
        "edge_count": 32083,
    }
    assert [item["object_name"] for item in graph["objects"]] == [
        "graph/v1.2-kg1/kg_entities.jsonl",
        "graph/v1.2-kg1/kg_aliases.jsonl",
        "graph/v1.2-kg1/kg_edges.jsonl",
        "graph/v1.2-kg1/kg_projection_manifest.json",
    ]
    assert graph["activation"]["execution"] == "hk-movie-rag-ingest-fghij"
    assert report["job_execution"] == "hk-movie-rag-ingest-abcde"
    assert report["poster_verify_execution"] == "hk-movie-rag-poster-verify-pqrst"

    calls = _gcloud_calls(events)
    graph_creates = [
        call for call in calls if call[:2] == ["storage", "cp"] and "/graph/v1.2-kg1/" in call[3]
    ]
    assert [Path(call[2]).name for call in graph_creates] == [
        "kg_entities.jsonl",
        "kg_aliases.jsonl",
        "kg_edges.jsonl",
        "kg_projection_manifest.json",
    ]
    projection = Path(deploy_fixture["graph_projection"])
    for call in graph_creates:
        local = projection / Path(call[2]).name
        body = local.read_bytes()
        assert f"--content-md5={base64.b64encode(hashlib.md5(body).digest()).decode()}" in call
        assert f"--custom-metadata=sha256={hashlib.sha256(body).hexdigest()}" in call
        assert "--cache-control=private,no-store" in call
        assert "--if-generation-match=0" in call

    execute_calls = [call for call in calls if call[:3] == ["run", "jobs", "execute"]]
    assert [call[3] for call in execute_calls] == [
        "hk-movie-rag-ingest",
        "hk-movie-rag-ingest",
        "hk-movie-rag-poster-verify",
    ]
    job_deploy_calls = [call for call in calls if call[:3] == ["run", "jobs", "deploy"]]
    assert job_deploy_calls == [
        _expected_job_deploy_call(
            job_name="hk-movie-rag-ingest",
            image_digest="a" * 64,
            environment=(
                "DB_NAME=hk_movie_rag",
                "DB_USER=hk_rag_app",
                "INSTANCE_CONNECTION_NAME=motionexpaiweb:us-central1:hk-movie-rag-pg",
                "RAG_GCP_PROJECT_ID=motionexpaiweb",
                "RAG_VERTEX_LOCATION=global",
            ),
            arguments=(
                "ingest-rag-bundle",
                (
                    "gs://motionexpaiweb-880586285913-hk-movie-rag-release/"
                    "rag/v1.2-demo-mvp1/rag_release_manifest.json"
                ),
                "--require-existing-active",
                "--require-embedded",
                "0",
                "--require-skipped",
                "4664",
            ),
            secret_version="5",
        ),
        _expected_job_deploy_call(
            job_name="hk-movie-rag-ingest",
            image_digest="a" * 64,
            environment=(
                "DB_NAME=hk_movie_rag",
                "DB_USER=hk_rag_app",
                "INSTANCE_CONNECTION_NAME=motionexpaiweb:us-central1:hk-movie-rag-pg",
                "RAG_GCP_PROJECT_ID=motionexpaiweb",
                "RAG_RELEASE_BUCKET=motionexpaiweb-880586285913-hk-movie-rag-release",
            ),
            arguments=(
                "ingest-kg-projection",
                (
                    "gs://motionexpaiweb-880586285913-hk-movie-rag-release/"
                    "graph/v1.2-kg1/kg_projection_manifest.json"
                ),
                "--require-projection-id",
                "v1.2-kg1",
                "--require-projection-sha256",
                "39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b",
            ),
            secret_version="5",
        ),
        _expected_job_deploy_call(
            job_name="hk-movie-rag-poster-verify",
            image_digest="a" * 64,
            environment=(
                "DB_NAME=hk_movie_rag",
                "DB_USER=hk_rag_app",
                "INSTANCE_CONNECTION_NAME=motionexpaiweb:us-central1:hk-movie-rag-pg",
                "GOOGLE_CLOUD_PROJECT=motionexpaiweb",
            ),
            arguments=(
                "verify-poster-fleet",
                "--release-id",
                "v1.2-demo",
                "--bucket",
                "motionexpaiweb-880586285913-hk-movie-rag-release",
                "--workers",
                "16",
            ),
            secret_version="5",
        ),
    ]
    activation_execute = execute_calls[1]
    logging_read = next(call for call in calls if call[:2] == ["logging", "read"])
    assert calls.index(activation_execute) < calls.index(logging_read)
    assert logging_read == [
        "logging",
        "read",
        (
            'resource.type="cloud_run_job"'
            ' AND resource.labels.job_name="hk-movie-rag-ingest"'
            ' AND resource.labels.location="us-central1"'
            ' AND resource.labels.project_id="motionexpaiweb"'
            ' AND labels."run.googleapis.com/execution_name"='
            '"hk-movie-rag-ingest-fghij"'
            ' AND logName="projects/motionexpaiweb/logs/run.googleapis.com%2Fstdout"'
            ' AND (jsonPayload.projection_id="v1.2-kg1"'
            r' OR textPayload=~"\\\"projection_id\\\":\\\"v1\\.2-kg1\\\"")'
        ),
        "--limit=2",
        "--order=asc",
        "--freshness=1d",
        "--project=motionexpaiweb",
        "--format=json",
    ]
    service_deploy = next(
        call for call in calls if call[:3] == ["run", "deploy", "hk-movie-rag-demo"]
    )
    service_env = service_deploy[service_deploy.index("--set-env-vars") + 1].split(",")
    assert "RAG_GRAPH_ENABLED=true" in service_env
    assert (
        "RAG_GRAPH_PROJECTION_SHA256="
        "39b14a981d063b85f87154f50d5dc5dba89e9c2d7623c30ca19a8aa91613190b"
    ) in service_env
    assert _ACCESS_CANARY not in result.stdout + result.stderr + json.dumps(events)
    assert _DATABASE_CANARY not in result.stdout + result.stderr + json.dumps(events)
    graph_gcloud_events = [event for event in events if event["tool"] == "gcloud"]
    assert all(not any(event["child_secret_presence"].values()) for event in graph_gcloud_events)
    assert all(event["local_credential_present"] is True for event in graph_gcloud_events)
    graph_uv_events = [event for event in events if event["tool"] == "uv"]
    for event in graph_uv_events:
        presence = event["child_secret_presence"]
        if event["args"][:2] == ["run", "python"]:
            assert presence["RAG_DEMO_ACCESS_KEY"] is True
            assert presence["RAG_EXPECTED_PRIVATE_BUCKET"] is True
            assert all(
                present is False
                for name, present in presence.items()
                if name not in {"RAG_DEMO_ACCESS_KEY", "RAG_EXPECTED_PRIVATE_BUCKET"}
            )
        else:
            assert not any(presence.values())
        assert event["local_credential_present"] is False


@pytest.mark.parametrize(
    ("scenario", "expected_stage"),
    [
        ("graph-provider-md5-drift", "immutable_graph_upload"),
        ("graph-runtime-summary-duplicate", "graph_activation_job"),
        ("graph-runtime-scope-drift", "graph_activation_job"),
    ],
)
def test_full_fake_graph_apply_fails_closed_on_graph_specific_evidence_drift(
    deploy_fixture: dict[str, object], scenario: str, expected_stage: str
) -> None:
    result, events = _run_apply(deploy_fixture, scenario, graph_enabled=True)

    assert result.returncode == 1
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == expected_stage
    calls = _gcloud_calls(events)
    assert not any(call[:2] == ["run", "deploy"] for call in calls)
    assert not _v2_patches(events)
    for event in events:
        if event["tool"] == "uv":
            presence = event["child_secret_presence"]
            if event["args"][:2] == ["run", "python"]:
                assert presence["RAG_DEMO_ACCESS_KEY"] is True
                assert presence["RAG_EXPECTED_PRIVATE_BUCKET"] is True
                assert all(
                    present is False
                    for name, present in presence.items()
                    if name not in {"RAG_DEMO_ACCESS_KEY", "RAG_EXPECTED_PRIVATE_BUCKET"}
                )
            else:
                assert not any(presence.values())
            assert event["local_credential_present"] is False
        elif event["tool"] == "gcloud":
            assert not any(event["child_secret_presence"].values())
            assert event["local_credential_present"] is True
    assert _ACCESS_CANARY not in result.stdout + result.stderr + json.dumps(events)
    assert _DATABASE_CANARY not in result.stdout + result.stderr + json.dumps(events)


def test_deploy_validates_candidate_before_exact_revision_promotion(
    deploy_fixture: dict[str, object],
) -> None:
    """Breaks if any floating/latest or pre-validation promotion path returns."""
    result, events = _run_apply(deploy_fixture, "fresh")
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    assert report["revision"] == "hk-movie-rag-demo-00006-new"

    calls = _gcloud_calls(events)
    deploy_index = next(
        index
        for index, call in enumerate(calls)
        if call[:3] == ["run", "deploy", "hk-movie-rag-demo"]
    )
    deploy_call = calls[deploy_index]
    assert "--no-traffic" in deploy_call
    assert "--to-latest" not in deploy_call

    assert not _traffic_calls(calls)
    assert not any("--to-latest" in call for call in calls)
    patches = _v2_patches(events)
    assert patches == [
        {
            "tool": "cloud_run_v2",
            "method": "PATCH",
            "auth_valid": True,
            "body_keys": ["etag", "name", "traffic"],
            "traffic_keys": [
                ["percent", "revision", "type"],
                ["percent", "revision", "tag", "type"],
            ],
            "target_revision": _NEW_REVISION,
            "percent": 100,
            "allocation_type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION",
            "transition": "promote",
            "etag_matched": True,
            "request_valid": True,
            "accepted": True,
        },
        {
            "tool": "cloud_run_v2",
            "method": "PATCH",
            "auth_valid": True,
            "body_keys": ["etag", "name", "traffic"],
            "traffic_keys": [["percent", "revision", "type"]],
            "target_revision": _NEW_REVISION,
            "percent": 100,
            "allocation_type": "TRAFFIC_TARGET_ALLOCATION_TYPE_REVISION",
            "transition": "cleanup",
            "etag_matched": True,
            "request_valid": True,
            "accepted": True,
        },
    ]
    v2 = _v2_events(events)
    assert [event.get("resource") for event in v2 if event.get("method") == "GET"] == [
        "service",
        "service",
        "service",
        "operation",
        "operation",
        "service",
        "service",
        "operation",
        "operation",
        "service",
    ]
    serialized_events = json.dumps(events)
    assert _TEST_BEARER not in serialized_events
    assert "fixture-etag" not in serialized_events
    assert _TEST_BEARER not in result.stdout + result.stderr
    assert "fixture-etag" not in result.stdout + result.stderr
    assert not any(call[:3] == ["auth", "print-access-token"] for call in calls)

    service_describes = [
        index
        for index, call in enumerate(calls)
        if call[:4] == ["run", "services", "describe", "hk-movie-rag-demo"]
    ]
    assert len(service_describes) == 4
    first_mutation = calls.index(_mutating_calls(calls)[0])
    revision_index = next(
        index
        for index, call in enumerate(calls)
        if call[:4] == ["run", "revisions", "describe", "hk-movie-rag-demo-00006-new"]
    )
    assert service_describes[0] < first_mutation
    assert deploy_index < service_describes[1] < revision_index < service_describes[2]

    version_lists = [call for call in calls if call[:3] == ["secrets", "versions", "list"]]
    assert [call[3] for call in version_lists] == [
        "hk-rag-db-password",
        "hk-rag-demo-key",
        "hk-rag-db-password",
        "hk-rag-demo-key",
    ]

    job_deploys = [call for call in calls if call[:3] == ["run", "jobs", "deploy"]]
    service_deploy = next(
        call for call in calls if call[:3] == ["run", "deploy", "hk-movie-rag-demo"]
    )
    secret_bindings = [
        call[call.index("--set-secrets") + 1] for call in [*job_deploys, service_deploy]
    ]
    assert secret_bindings == [
        "DB_PASSWORD=hk-rag-db-password:5",
        "DB_PASSWORD=hk-rag-db-password:5",
        "DB_PASSWORD=hk-rag-db-password:5,RAG_DEMO_ACCESS_KEY=hk-rag-demo-key:3",
    ]
    assert not any("latest" in binding.lower() for binding in secret_bindings)
    service_env = service_deploy[service_deploy.index("--set-env-vars") + 1]
    assert (
        "RAG_RELEVANCE_POLICY_SHA256="
        "5242afc5e5c91b74dd012b558ed5eb929f4acf78e98defe6d14bf4f7cce1a8c2"
    ) in service_env.split(",")
    assert (
        "RAG_POSTER_AUTHORITY_SHA256="
        "ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4"
    ) in service_env.split(",")
    assert ("RAG_IMAGE_DIGEST=sha256:" + "a" * 64) in service_env.split(",")
    assert "RAG_GRAPH_ENABLED=false" in service_env.split(",")


@pytest.mark.parametrize(
    "scenario",
    [
        "candidate-ready-is-candidate",
        "preexisting-no-traffic-candidate",
        "preexisting-candidate-is-ready",
        "v2-observed-uri-present",
        "v2-pre-ready-changed-after-v1",
    ],
)
def test_deploy_accepts_both_no_traffic_ready_shapes_and_safe_candidate_reuse(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["revision"] == _NEW_REVISION
    calls = _gcloud_calls(events)
    deploy_calls = [call for call in calls if call[:3] == ["run", "deploy", "hk-movie-rag-demo"]]
    if scenario.startswith("preexisting-"):
        assert not deploy_calls
    else:
        assert len(deploy_calls) == 1
        assert "--no-traffic" in deploy_calls[0]
        assert "--revision-suffix" not in deploy_calls[0]
    assert any(call[:4] == ["run", "revisions", "describe", _NEW_REVISION] for call in calls)
    assert [patch["target_revision"] for patch in _v2_patches(events)] == [
        _NEW_REVISION,
        _NEW_REVISION,
    ]
    prior_reads = [
        event
        for event in _v2_events(events)
        if event.get("method") == "GET"
        and event.get("resource") == "service"
        and event.get("state") == "prior"
    ]
    if scenario in {
        "candidate-ready-is-candidate",
        "v2-pre-ready-changed-after-v1",
    }:
        assert prior_reads[0]["latest_ready_revision"] == _OLD_REVISION
        assert any(event["latest_ready_revision"] == _NEW_REVISION for event in prior_reads[1:])


@pytest.mark.parametrize(
    "scenario",
    [
        "prior-traffic-missing",
        "prior-traffic-split",
        "prior-traffic-tagged",
        "prior-traffic-non-100",
        "prior-traffic-floating",
        "prior-traffic-latest-string",
        "prior-traffic-string-percent",
        "prior-traffic-object",
        "prior-latest-created-outside-service",
        "prior-latest-ready-third",
        "pre-service-annotation-false",
        "pre-service-annotation-missing",
        "pre-service-annotation-bool",
        "pre-service-stale-generation",
        "pre-service-not-ready",
        "pre-service-ready-bool",
        "pre-service-conditions-object",
        "pre-service-array-singleton",
        "pre-service-scalar",
        "pre-service-name-mismatch",
        "pre-service-url-path-spoof",
    ],
)
def test_deploy_rejects_malformed_prior_traffic_before_every_mutation(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    """Breaks if prior traffic is read late or accepts a non-exact pinned revision."""
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "prior_state_capture"
    calls = _gcloud_calls(events)
    assert not _mutating_calls(calls)
    assert (
        len(
            [
                call
                for call in calls
                if call[:4] == ["run", "services", "describe", "hk-movie-rag-demo"]
            ]
        )
        == 1
    )


@pytest.mark.parametrize(
    "scenario",
    [
        "candidate-latest-mismatch",
        "candidate-prior-traffic-changed",
        "candidate-prior-traffic-floating",
        "candidate-service-stale-generation",
        "candidate-service-not-ready",
        "candidate-service-array-singleton",
        "candidate-service-name-mismatch",
        "deploy-candidate-equals-prior",
        "deploy-candidate-outside-service",
        "deploy-candidate-readback-mismatch",
        "deploy-result-array-singleton",
        "deploy-result-scalar",
        "deploy-result-null",
        "deploy-result-stale-generation",
        "deploy-result-not-ready",
        "deploy-result-ready-bool",
        "deploy-result-conditions-object",
        "deploy-result-annotation-bool",
        "service-annotation-false",
        "service-annotation-missing",
        "service-url-invalid",
        "revision-name-mismatch",
        "revision-not-ready",
        "revision-image-mismatch",
        "revision-service-account-mismatch",
        "revision-cloudsql-mismatch",
        "revision-env-mismatch",
        "revision-image-digest-env-mismatch",
        "revision-secret-mismatch",
        "revision-concurrency-mismatch",
        "revision-timeout-mismatch",
        "revision-port-mismatch",
        "revision-port-name-mismatch",
        "revision-cpu-mismatch",
        "revision-memory-mismatch",
        "revision-max-scale-mismatch",
        "revision-min-scale-present",
        "revision-secret-alias-present",
        "revision-secret-alias-null",
        "revision-ready-bool",
        "revision-image-bool",
        "revision-service-account-bool",
        "revision-cloudsql-bool",
        "revision-max-scale-bool",
        "revision-cpu-bool",
        "revision-memory-bool",
        "revision-port-name-bool",
        "revision-plain-env-bool",
        "revision-secret-name-bool",
        "revision-secret-key-number",
        "revision-plain-env-extra-property",
        "revision-secret-entry-extra-property",
        "revision-valuefrom-extra-property",
        "revision-secretref-extra-property",
        "revision-resources-extra-property",
        "revision-port-extra-property",
        "revision-conditions-object",
        "revision-containers-object",
        "revision-ports-object",
        "revision-command-present",
        "revision-args-present",
        "revision-volume-present",
        "revision-volume-mount-present",
        "revision-stale-generation",
        "revision-array-singleton",
        "revision-scalar",
    ],
)
def test_deploy_rejects_every_candidate_config_drift_before_promotion(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    """Breaks if candidate validation is incomplete or occurs after a traffic command."""
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "candidate_deploy"
    calls = _gcloud_calls(events)
    service_deploy = next(
        call for call in calls if call[:3] == ["run", "deploy", "hk-movie-rag-demo"]
    )
    assert "--no-traffic" in service_deploy
    assert not _traffic_calls(calls)


def test_deploy_rejects_drifted_preexisting_candidate_before_promotion(
    deploy_fixture: dict[str, object],
) -> None:
    """Safe reuse still validates the exact captured candidate before promotion."""
    result, events = _run_apply(deploy_fixture, "preexisting-no-traffic-candidate-spec-drift")
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "candidate_deploy"
    calls = _gcloud_calls(events)
    assert any(
        call[:4] == ["run", "revisions", "describe", "hk-movie-rag-demo-00006-new"]
        for call in calls
    )
    assert not _traffic_calls(calls)
    assert not _v2_patches(events)


def test_deploy_rechecks_candidate_config_after_smoke_before_promotion(
    deploy_fixture: dict[str, object],
) -> None:
    result, events = _run_apply(deploy_fixture, "post-revision-config-mismatch")
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "candidate_smoke"
    assert receipt["candidate_smoke_passed"] is True
    calls = _gcloud_calls(events)
    candidate_describes = [
        call for call in calls if call[:4] == ["run", "revisions", "describe", _NEW_REVISION]
    ]
    assert len(candidate_describes) == 2
    assert not _v2_patches(events)


@pytest.mark.parametrize(
    "scenario,expected_v2_reads",
    [
        ("preexisting-no-traffic-candidate-v1-traffic-race", 1),
        ("preexisting-no-traffic-candidate-v2-traffic-race", 2),
        ("preexisting-no-traffic-candidate-etag-race", 2),
    ],
)
def test_deploy_reuse_rejects_v1_v2_traffic_or_etag_races(
    deploy_fixture: dict[str, object], scenario: str, expected_v2_reads: int
) -> None:
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "candidate_deploy"
    assert not _traffic_calls(_gcloud_calls(events))
    assert not _v2_patches(events)
    service_reads = [
        event
        for event in _v2_events(events)
        if event.get("method") == "GET" and event.get("resource") == "service"
    ]
    assert len(service_reads) == expected_v2_reads


@pytest.mark.parametrize(
    "scenario",
    [
        "v2-pre-etag-missing",
        "v2-pre-etag-bool",
        "v2-pre-generation-mismatch",
        "v2-pre-reconciling",
        "v2-pre-reconciling-string",
        "v2-pre-terminal-failed",
        "v2-pre-traffic-object",
        "v2-pre-status-object",
        "v2-pre-string-percent",
        "v2-pre-floating",
        "v2-pre-tagged",
        "v2-pre-status-mismatch",
        "v2-pre-latest-mismatch",
        "v2-pre-latest-ready-mismatch",
        "v2-pre-latest-created-mismatch",
        "v2-pre-status-tagged",
        "v2-pre-status-uri-mismatch",
        "v2-pre-url-mismatch",
    ],
)
def test_deploy_rejects_malformed_v2_cas_snapshot_without_any_traffic_patch(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    """Breaks if an ambiguous desired/observed snapshot can authorize promotion."""
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "prior_state_capture"
    assert not _traffic_calls(_gcloud_calls(events))
    assert not _v2_patches(events)
    service_reads = [
        event
        for event in _v2_events(events)
        if event.get("method") == "GET" and event.get("resource") == "service"
    ]
    assert len(service_reads) == 1


@pytest.mark.parametrize(
    "scenario",
    [
        "promotion-failure",
        "v2-promotion-conflict",
        "v2-promotion-redirect",
        "v2-promotion-operation-failure",
        "v2-promotion-operation-done-string",
        "v2-post-readback-etag-missing",
        "v2-promotion-same-state-etag-race",
        "v2-post-validation-same-state-etag-race",
    ],
)
def test_deploy_never_rolls_back_an_unowned_or_uncertain_promotion(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    """Breaks if conflict, redirect, failed LRO, or bad readback triggers a blind rollback."""
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "candidate_promotion"
    assert receipt["promotion_completed"] is False
    assert receipt["rollback_status"] == "not_used"
    assert not _traffic_calls(_gcloud_calls(events))
    patches = _v2_patches(events)
    assert len(patches) == 1
    assert patches[0]["target_revision"] == _NEW_REVISION
    combined = result.stdout + result.stderr
    for forbidden in (
        _TEST_BEARER,
        "fixture-etag-prior",
        "fixture-etag-candidate",
        "LEAK-ME-http-body",
        "LEAK-ME-operation",
    ):
        assert forbidden not in combined


def test_deploy_times_out_an_unowned_promotion_without_blind_rollback(
    deploy_fixture: dict[str, object],
) -> None:
    """Breaks if an indeterminate long-running operation is treated as owned."""
    result, events = _run_apply(deploy_fixture, "v2-promotion-operation-timeout")
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "candidate_promotion"
    assert receipt["rollback_status"] == "not_used"
    patches = _v2_patches(events)
    assert len(patches) == 1
    assert patches[0]["target_revision"] == _NEW_REVISION
    assert _TEST_BEARER not in result.stderr
    assert "fixture-etag" not in result.stderr


@pytest.mark.parametrize(
    "scenario",
    [
        "post-state-mismatch",
        "post-state-mismatch-rollback-ready-prior",
        "post-state-mismatch-rollback-ready-third",
        "post-url-mismatch",
        "post-traffic-floating",
        "post-service-stale-generation",
        "post-service-not-ready",
        "post-service-array-singleton",
    ],
)
def test_deploy_rejects_post_promotion_readback_drift_without_claiming_ownership(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    """A failed promotion readback is not enough evidence to claim rollback ownership."""
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "candidate_promotion"
    assert receipt["promotion_completed"] is False
    assert receipt["rollback_status"] == "not_used"
    calls = _gcloud_calls(events)
    assert not _traffic_calls(calls)
    patches = _v2_patches(events)
    assert [patch["target_revision"] for patch in patches] == [_NEW_REVISION]
    assert "hk-rag-db-password" not in result.stderr
    assert "hk-rag-demo-key" not in result.stderr
    assert _TEST_BEARER not in result.stderr
    assert "fixture-etag" not in result.stderr
    assert "LEAK-ME" not in result.stderr


def test_stable_smoke_failure_rolls_back_once_and_removes_candidate_tag(
    deploy_fixture: dict[str, object],
) -> None:
    result, events = _run_apply(deploy_fixture, "stable-smoke-failure")
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "stable_smoke_failed_rolled_back"
    assert receipt["promotion_completed"] is True
    assert receipt["stable_smoke_passed"] is False
    assert receipt["tag_cleanup_completed"] is True
    assert receipt["rollback_status"] == "verified_and_tag_removed"
    patches = _v2_patches(events)
    assert [patch["transition"] for patch in patches] == [
        "promote",
        "rollback",
        "rollback_cleanup",
    ]
    assert [patch["target_revision"] for patch in patches] == [
        _NEW_REVISION,
        _OLD_REVISION,
        _OLD_REVISION,
    ]
    smoke_events = [
        event
        for event in events
        if event["tool"] == "uv" and event["args"][:2] == ["run", "python"]
    ]
    assert len(smoke_events) == 4


@pytest.mark.parametrize(
    ("scenario", "expected_stage", "expected_rollback", "expected_transitions"),
    [
        ("rollback-failure", "owned_rollback", "attempted", ["promote", "rollback"]),
        (
            "rollback-verification-mismatch",
            "owned_rollback",
            "attempted",
            ["promote", "rollback"],
        ),
        (
            "rollback-url-mismatch",
            "rollback_tag_cleanup",
            "verified",
            ["promote", "rollback", "rollback_cleanup"],
        ),
        (
            "rollback-service-not-ready",
            "rollback_tag_cleanup",
            "verified",
            ["promote", "rollback", "rollback_cleanup"],
        ),
        (
            "v2-concurrent-before-rollback",
            "owned_rollback",
            "skipped_ownership_drift",
            ["promote"],
        ),
        (
            "v2-concurrent-rollback-race",
            "owned_rollback",
            "attempted",
            ["promote", "rollback"],
        ),
        (
            "v2-rollback-same-state-etag-race",
            "owned_rollback",
            "attempted",
            ["promote", "rollback"],
        ),
        (
            "v2-rollback-post-validation-same-state-etag-race",
            "rollback_tag_cleanup",
            "verified",
            ["promote", "rollback"],
        ),
    ],
)
def test_owned_rollback_failures_and_races_reach_their_exact_branch(
    deploy_fixture: dict[str, object],
    scenario: str,
    expected_stage: str,
    expected_rollback: str,
    expected_transitions: list[str],
) -> None:
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == expected_stage
    assert receipt["promotion_completed"] is True
    assert receipt["stable_smoke_passed"] is False
    assert receipt["rollback_status"] == expected_rollback
    patches = _v2_patches(events)
    assert [patch["transition"] for patch in patches] == expected_transitions
    assert patches[0]["accepted"] is True
    if expected_rollback == "attempted":
        assert patches[-1]["transition"] == "rollback"
        if scenario in {
            "rollback-verification-mismatch",
        }:
            assert patches[-1]["accepted"] is True
        else:
            assert patches[-1]["accepted"] is False


def test_candidate_tag_cleanup_failure_does_not_roll_back_healthy_revision(
    deploy_fixture: dict[str, object],
) -> None:
    result, events = _run_apply(deploy_fixture, "cleanup-failure")
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "candidate_tag_cleanup"
    assert receipt["promotion_completed"] is True
    assert receipt["stable_smoke_passed"] is True
    assert receipt["tag_cleanup_completed"] is False
    assert receipt["rollback_status"] == "not_used"
    patches = _v2_patches(events)
    assert [patch["transition"] for patch in patches] == ["promote", "cleanup"]
    assert all(patch["target_revision"] == _NEW_REVISION for patch in patches)


def test_colon_bearing_cloud_build_and_cloud_run_values_use_separate_windows_argv(
    deploy_fixture: dict[str, object],
) -> None:
    result, events = _run_apply(deploy_fixture, "windows-colon-argv")
    assert result.returncode == 0, result.stdout + result.stderr

    repo = Path(deploy_fixture["script"]).parents[2]
    commit = subprocess.run(
        ["git", "rev-parse", "--verify", "HEAD^{commit}"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    ).stdout.strip()
    expected_image = "us-central1-docker.pkg.dev/motionexpaiweb/hk-movie-rag/demo:" + commit[:12]
    immutable_image = (
        "us-central1-docker.pkg.dev/motionexpaiweb/hk-movie-rag/demo@sha256:" + "a" * 64
    )
    gcloud_calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    build_call = next(call for call in gcloud_calls if call[:2] == ["builds", "submit"])
    job_call = next(
        call
        for call in gcloud_calls
        if call[:4] == ["run", "jobs", "deploy", "hk-movie-rag-ingest"]
    )
    verifier_job_call = next(
        call
        for call in gcloud_calls
        if call[:4] == ["run", "jobs", "deploy", "hk-movie-rag-poster-verify"]
    )
    service_call = next(
        call for call in gcloud_calls if call[:3] == ["run", "deploy", "hk-movie-rag-demo"]
    )
    connection = "motionexpaiweb:us-central1:hk-movie-rag-pg"
    expected_job_values = {
        "--image": immutable_image,
        "--set-cloudsql-instances": connection,
        "--set-env-vars": (
            "DB_NAME=hk_movie_rag,DB_USER=hk_rag_app,"
            f"INSTANCE_CONNECTION_NAME={connection},"
            "RAG_GCP_PROJECT_ID=motionexpaiweb,RAG_VERTEX_LOCATION=global"
        ),
        "--set-secrets": "DB_PASSWORD=hk-rag-db-password:5",
        "--args": (
            "ingest-rag-bundle,gs://motionexpaiweb-880586285913-hk-movie-rag-release/"
            "rag/v1.2-demo-mvp1/rag_release_manifest.json,"
            "--require-existing-active,--require-embedded,0,--require-skipped,4664"
        ),
    }
    expected_verifier_job_values = {
        "--image": immutable_image,
        "--set-cloudsql-instances": connection,
        "--set-env-vars": (
            "DB_NAME=hk_movie_rag,DB_USER=hk_rag_app,"
            f"INSTANCE_CONNECTION_NAME={connection},"
            "GOOGLE_CLOUD_PROJECT=motionexpaiweb"
        ),
        "--set-secrets": "DB_PASSWORD=hk-rag-db-password:5",
        "--args": (
            "verify-poster-fleet,--release-id,v1.2-demo,--bucket,"
            "motionexpaiweb-880586285913-hk-movie-rag-release,--workers,16"
        ),
    }
    expected_service_values = {
        "--image": immutable_image,
        "--set-cloudsql-instances": connection,
        "--set-env-vars": (
            "GOOGLE_CLOUD_PROJECT=motionexpaiweb,VERTEX_LOCATION=global,"
            "RAG_RELEASE_ID=v1.2-demo,RAG_EMBEDDING_MODEL=gemini-embedding-2,"
            "RAG_EMBEDDING_DIMENSION=768,RAG_GENERATION_MODEL=gemini-3.5-flash-lite,"
            "RAG_RELEASE_BUCKET=motionexpaiweb-880586285913-hk-movie-rag-release,"
            "RAG_RELEVANCE_POLICY_SHA256="
            "5242afc5e5c91b74dd012b558ed5eb929f4acf78e98defe6d14bf4f7cce1a8c2,"
            "RAG_POSTER_AUTHORITY_SHA256="
            "ca99a5c04d8e61029f58e90cb3017730dc2b3511361834d7a0cf4860b54005e4,"
            "RAG_IMAGE_DIGEST=sha256:" + "a" * 64 + ","
            "DB_NAME=hk_movie_rag,DB_USER=hk_rag_app,"
            f"INSTANCE_CONNECTION_NAME={connection},RAG_GRAPH_ENABLED=false"
        ),
        "--set-secrets": ("DB_PASSWORD=hk-rag-db-password:5,RAG_DEMO_ACCESS_KEY=hk-rag-demo-key:3"),
    }

    def assert_separate_values(call: list[str], expected: dict[str, str]) -> None:
        for flag, value in expected.items():
            index = call.index(flag)
            assert call[index + 1] == value
            assert not any(argument.startswith(flag + "=") for argument in call)

    assert_separate_values(build_call, {"--tag": expected_image})
    assert_separate_values(job_call, expected_job_values)
    assert_separate_values(verifier_job_call, expected_verifier_job_values)
    assert_separate_values(service_call, expected_service_values)
    assert "--project=motionexpaiweb" in build_call
    assert "--project=motionexpaiweb" in job_call
    assert "--project=motionexpaiweb" in verifier_job_call
    assert "--project=motionexpaiweb" in service_call


def test_deploy_resolves_one_enabled_numeric_version_for_both_secrets_without_payload_access(
    deploy_fixture: dict[str, object],
) -> None:
    """Breaks if deployment binds latest, reads the code, or skips enabled-version ambiguity."""
    result, events = _run_apply(deploy_fixture, "fresh")
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    version_lists = [call for call in calls if call[:3] == ["secrets", "versions", "list"]]
    assert [call[3] for call in version_lists] == [
        "hk-rag-db-password",
        "hk-rag-demo-key",
        "hk-rag-db-password",
        "hk-rag-demo-key",
    ]
    assert all("--filter=state=ENABLED" in call for call in version_lists)
    assert not any(call[:3] == ["secrets", "versions", "access"] for call in calls)
    jobs = [call for call in calls if call[:3] == ["run", "jobs", "deploy"]]
    service = next(call for call in calls if call[:3] == ["run", "deploy", "hk-movie-rag-demo"])
    assert all(
        job[job.index("--set-secrets") + 1] == "DB_PASSWORD=hk-rag-db-password:5" for job in jobs
    )
    bindings = service[service.index("--set-secrets") + 1]
    assert "DB_PASSWORD=hk-rag-db-password:5" in bindings.split(",")
    assert "RAG_DEMO_ACCESS_KEY=hk-rag-demo-key:3" in bindings.split(",")
    assert "latest" not in bindings.lower()


@pytest.mark.parametrize(
    "scenario",
    [
        "db-secret-version-ambiguous",
        "db-secret-version-disabled",
        "db-secret-version-malformed",
        "db-secret-version-object",
        "db-secret-version-scalar",
        "db-secret-version-null",
        "secret-version-ambiguous",
        "secret-version-disabled",
        "secret-version-malformed",
        "secret-version-object",
        "secret-version-scalar",
        "secret-version-null",
    ],
)
def test_deploy_fails_closed_before_mutation_on_ambiguous_disabled_or_malformed_secret_version(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    """Breaks if a non-unique enabled numeric code version can receive service traffic."""
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    calls = _gcloud_calls(events)
    assert not _mutating_calls(calls)
    assert not any(call[:3] == ["secrets", "versions", "access"] for call in calls)


@pytest.mark.parametrize(
    "scenario",
    [
        "db-secret-version-changed-before-promotion",
        "demo-secret-version-changed-before-promotion",
    ],
)
def test_deploy_rechecks_numeric_secret_versions_immediately_before_promotion(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    """Breaks if a disabled/replaced secret version can receive candidate traffic."""
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "candidate_smoke"
    assert receipt["candidate_smoke_passed"] is True
    assert receipt["promotion_completed"] is False
    calls = _gcloud_calls(events)
    assert [call[3] for call in calls if call[:3] == ["secrets", "versions", "list"]] == [
        "hk-rag-db-password",
        "hk-rag-demo-key",
        "hk-rag-db-password",
        "hk-rag-demo-key",
    ]
    assert not _traffic_calls(calls)


@pytest.mark.parametrize("scenario", ["drift", "prefix-extra"])
def test_deploy_fails_closed_on_immutable_or_reserved_prefix_drift(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    if scenario == "drift":
        assert not any(call[:2] in (["storage", "cp"], ["storage", "rsync"]) for call in calls)
    assert not any(call[:2] == ["builds", "submit"] for call in calls)


@pytest.mark.parametrize(
    "scenario",
    [
        "metadata-both",
        "metadata-missing",
        "metadata-null",
        "metadata-scalar",
        "metadata-array",
        "metadata-extra-key",
        "metadata-wrong-hash",
        "metadata-wrong-size",
        "metadata-wrong-content-type",
        "metadata-wrong-cache-control",
    ],
)
def test_deploy_rejects_ambiguous_malformed_or_drifted_object_metadata(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    """Breaks if immutable object verification accepts a non-exact GCS description."""
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    assert not any(call[:2] in (["storage", "cp"], ["storage", "rsync"]) for call in calls)
    assert not any(call[:2] == ["builds", "submit"] for call in calls)


@pytest.mark.parametrize("scenario", ["description-array-singleton", "description-array-multiple"])
def test_deploy_rejects_top_level_array_object_descriptions(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    """Breaks if PowerShell pipeline enumeration disguises a JSON array as one object."""
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    assert not any(call[:2] in (["storage", "cp"], ["storage", "rsync"]) for call in calls)
    assert not any(call[:2] == ["builds", "submit"] for call in calls)


@pytest.mark.parametrize(
    "scenario",
    [
        "job-failure",
        "job-timeout",
        "job-active",
        "job-wrong-name",
        "job-ambiguous-name",
    ],
)
def test_deploy_prevents_overlapping_job_and_fails_on_terminal_or_deadline(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "rag_ingest_job"
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    execution_starts = [call for call in calls if call[:3] == ["run", "jobs", "execute"]]
    if scenario == "job-active":
        assert not execution_starts
    else:
        assert len(execution_starts) == 1
        if scenario in {"job-failure", "job-timeout"}:
            assert any(
                call[:5]
                == [
                    "run",
                    "jobs",
                    "executions",
                    "describe",
                    "hk-movie-rag-ingest-abcde",
                ]
                for call in calls
            )
    assert not any(call[:2] == ["run", "deploy"] for call in calls)


def test_deploy_propagates_poster_verifier_failure_before_service_promotion(
    deploy_fixture: dict[str, object],
) -> None:
    """Breaks if a failed exhaustive fleet job can still promote service traffic."""
    result, events = _run_apply(deploy_fixture, "poster-job-failure")
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "poster_verify_job"
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    assert any(
        call[:5]
        == [
            "run",
            "jobs",
            "executions",
            "describe",
            "hk-movie-rag-poster-verify-pqrst",
        ]
        for call in calls
    )
    assert not any(call[:2] == ["run", "deploy"] for call in calls)


def test_deploy_initial_ingest_failure_has_no_retry_path_to_wash_acceptance(
    deploy_fixture: dict[str, object],
) -> None:
    """Breaks if a failed precondition/count run can retry after mutating the release active."""
    result, events = _run_apply(deploy_fixture, "job-failure")
    assert result.returncode != 0
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    ingest_job = next(
        call for call in calls if call[:4] == ["run", "jobs", "deploy", "hk-movie-rag-ingest"]
    )
    assert "--max-retries=0" in ingest_job
    args_value = ingest_job[ingest_job.index("--args") + 1]
    assert "--require-existing-active" in args_value.split(",")
    assert (
        len(
            [
                call
                for call in calls
                if call[:4] == ["run", "jobs", "execute", "hk-movie-rag-ingest"]
            ]
        )
        == 1
    )
    assert not any(call[:2] == ["run", "deploy"] for call in calls)


@pytest.mark.parametrize("scenario", ["service-annotation-false", "service-annotation-missing"])
def test_deploy_fails_closed_when_invoker_check_annotation_is_not_true(
    deploy_fixture: dict[str, object], scenario: str
) -> None:
    result, events = _run_apply(deploy_fixture, scenario)
    assert result.returncode != 0
    receipt = json.loads(result.stdout)
    assert receipt["status"] == "failed"
    assert receipt["stage"] == "candidate_deploy"
    calls = [event["args"] for event in events if event["tool"] == "gcloud"]
    service_deploys = [call for call in calls if call[:3] == ["run", "deploy", "hk-movie-rag-demo"]]
    assert len(service_deploys) == 1
    assert "--no-invoker-iam-check" in service_deploys[0]
    assert not any("allUsers" in argument for call in calls for argument in call)
