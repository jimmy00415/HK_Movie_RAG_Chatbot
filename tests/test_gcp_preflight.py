from __future__ import annotations

import dataclasses
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from hk_movie_rag import cli
from hk_movie_rag.config import Settings
from hk_movie_rag.gcp_preflight import (
    GcloudCommandError,
    GcloudJsonRunner,
    report_to_json,
    run_preflight,
    write_preflight_report,
)


class FakeRunner:
    def __init__(self, settings: Settings) -> None:
        services = [
            {"config": {"name": name}, "state": "ENABLED"}
            for name in settings.gcp.required_services
        ]
        self.responses: dict[str, Any] = {
            "auth print-access-token": None,
            "auth list": [
                {
                    "account": settings.gcp.required_account,
                    "status": "ACTIVE",
                    "credential_file_override": r"C:\credentials\company.json",
                }
            ],
            "config get project": settings.gcp.project_id,
            "projects describe": {
                "projectId": settings.gcp.project_id,
                "projectNumber": "123456789",
                "lifecycleState": "ACTIVE",
            },
            "billing projects describe": {"billingEnabled": True},
            "projects get-iam-policy": {
                "bindings": [
                    {
                        "members": [f"user:{settings.gcp.required_account}"],
                        "role": "roles/viewer",
                    }
                ],
                "access_token": "raw-policy-secret-token",
            },
            "services list": services,
            "storage buckets list": [
                {"name": "z-archive", "credential_path": r"C:\credentials\company.json"},
                {"name": "a-release"},
            ],
            "sql instances list": [
                {"name": "sql-z", "settings": {"password": "do-not-record"}},
                {"name": "sql-a"},
            ],
        }
        self.errors: dict[str, str] = {}
        self.calls: list[tuple[tuple[str, ...], bool]] = []

    @property
    def project(self) -> str:
        return str(self.responses["config get project"])

    @project.setter
    def project(self, value: str) -> None:
        self.responses["config get project"] = value

    def fail(self, command: str, *, stderr: str = "command failed") -> None:
        reason = "oauth_refresh_failed" if "invalid_grant" in stderr else "command_failed"
        self.errors[command] = reason

    def fail_with(self, command: str, reason: str) -> None:
        self.errors[command] = reason

    def run(self, argv: Sequence[str], *, expect_json: bool = True) -> Any:
        command = _operation(argv)
        self.calls.append((tuple(argv), expect_json))
        if command in self.errors:
            raise GcloudCommandError(self.errors[command])
        return self.responses[command]


@pytest.fixture
def settings(repo_root: Path) -> Settings:
    return Settings.load(repo_root)


@pytest.fixture
def fake_gcloud(settings: Settings) -> FakeRunner:
    return FakeRunner(settings)


def test_preflight_fails_closed_on_expired_oauth(
    settings: Settings, fake_gcloud: FakeRunner
) -> None:
    fake_gcloud.fail("auth print-access-token", stderr="invalid_grant")

    report = run_preflight(settings, fake_gcloud)

    assert report.ready_for_archive is False
    assert report.blockers == ["oauth_refresh_failed"]
    assert [call[0][1:3] for call in fake_gcloud.calls] == [("auth", "print-access-token")]


def test_preflight_rejects_wrong_active_project(
    settings: Settings, fake_gcloud: FakeRunner
) -> None:
    fake_gcloud.project = "another-project"

    report = run_preflight(settings, fake_gcloud)

    assert report.ready_for_archive is False
    assert "active_project_mismatch" in report.blockers


@pytest.mark.parametrize(
    ("command", "response", "expected_blocker"),
    [
        ("projects describe", {"lifecycleState": "DELETE_REQUESTED"}, "project_not_active"),
        ("billing projects describe", {"billingEnabled": False}, "billing_disabled"),
        ("projects get-iam-policy", GcloudCommandError("command_failed"), "iam_visibility_failed"),
        ("services list", [], "required_services_disabled"),
        ("storage buckets list", GcloudCommandError("command_failed"), "bucket_inventory_unavailable"),
        ("sql instances list", GcloudCommandError("command_failed"), "sql_inventory_unavailable"),
    ],
)
def test_preflight_fails_closed_when_a_governance_check_is_not_satisfied(
    settings: Settings,
    fake_gcloud: FakeRunner,
    command: str,
    response: Any,
    expected_blocker: str,
) -> None:
    if isinstance(response, GcloudCommandError):
        fake_gcloud.fail_with(command, response.reason)
    else:
        fake_gcloud.responses[command] = response

    report = run_preflight(settings, fake_gcloud)

    assert report.ready_for_archive is False
    assert expected_blocker in report.blockers


def test_preflight_reports_timeout_and_malformed_json_without_diagnostics(
    settings: Settings, fake_gcloud: FakeRunner
) -> None:
    fake_gcloud.fail_with("projects describe", "timeout")
    timeout_report = run_preflight(settings, fake_gcloud)
    fake_gcloud.errors["projects describe"] = "malformed_json"
    malformed_report = run_preflight(settings, fake_gcloud)

    assert "project_lookup_timeout" in timeout_report.blockers
    assert "project_lookup_malformed_json" in malformed_report.blockers
    assert "stderr" not in report_to_json(timeout_report)
    assert "stderr" not in report_to_json(malformed_report)


def test_preflight_fails_closed_on_malformed_account_payload(
    settings: Settings, fake_gcloud: FakeRunner
) -> None:
    """Breaks if a valid JSON value with the wrong shape escapes as an exception."""
    fake_gcloud.responses["auth list"] = {"unexpected": []}

    report = run_preflight(settings, fake_gcloud)

    assert report.ready_for_archive is False
    assert "account_lookup_invalid" in report.blockers


def test_preflight_normalizes_sorted_inventory_and_redacts_raw_inputs(
    settings: Settings, fake_gcloud: FakeRunner
) -> None:
    report = run_preflight(settings, fake_gcloud)
    serialized = report_to_json(report)

    assert report.ready_for_archive is True
    assert report.active_account == "admin@motionexp.com"
    assert report.active_project == "motionexpaiweb"
    assert report.project_number == "123456789"
    assert report.project_lifecycle == "ACTIVE"
    assert report.billing_enabled is True
    assert report.caller_iam_visible is True
    assert report.required_services == {
        "cloudresourcemanager.googleapis.com": "ENABLED",
        "serviceusage.googleapis.com": "ENABLED",
        "storage.googleapis.com": "ENABLED",
    }
    assert report.existing_buckets == ["a-release", "z-archive"]
    assert report.cloud_sql_instances == ["sql-a", "sql-z"]
    assert report.blockers == []
    for forbidden in (
        "raw-policy-secret-token",
        "company.json",
        "do-not-record",
        "bindings",
        "members",
        "roles/viewer",
    ):
        assert forbidden not in serialized


def test_preflight_uses_argv_json_queries_scoped_to_configured_project(
    settings: Settings, fake_gcloud: FakeRunner
) -> None:
    run_preflight(settings, fake_gcloud)

    calls = [call for call, _expect_json in fake_gcloud.calls]
    assert all(isinstance(call, tuple) for call in calls)
    assert all("--format=json" in call for call in calls[1:])
    assert calls[0][-1] == "--format=none"
    assert any(call[:3] == ("gcloud", "projects", "describe") for call in calls)
    assert all(
        "--project=motionexpaiweb" in call
        for call in calls
        if call[1:3]
        in {
            ("projects", "get-iam-policy"),
            ("services", "list"),
            ("storage", "buckets"),
            ("sql", "instances"),
        }
    )


def test_gcloud_runner_is_bounded_shell_false_and_parses_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, Any] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        observed["argv"] = argv
        observed.update(kwargs)
        return subprocess.CompletedProcess(argv, 0, '{"projectId":"motionexpaiweb"}', "")

    monkeypatch.setattr("hk_movie_rag.gcp_preflight.subprocess.run", fake_run)
    runner = GcloudJsonRunner(executable="gcloud")

    result = runner.run(
        ["gcloud", "projects", "describe", "motionexpaiweb", "--format=json"]
    )

    assert result == {"projectId": "motionexpaiweb"}
    assert observed == {
        "argv": ["gcloud", "projects", "describe", "motionexpaiweb", "--format=json"],
        "capture_output": True,
        "check": False,
        "shell": False,
        "text": True,
        "timeout": 60,
    }


@pytest.mark.parametrize(
    ("effect", "reason"),
    [
        (subprocess.TimeoutExpired(["gcloud"], 60), "timeout"),
        (subprocess.CompletedProcess(["gcloud"], 0, "not-json", ""), "malformed_json"),
        (
            subprocess.CompletedProcess(
                ["gcloud"],
                1,
                "",
                "invalid_grant token=secret credential=C:/secret/company.json",
            ),
            "oauth_refresh_failed",
        ),
    ],
)
def test_gcloud_runner_returns_only_safe_error_categories(
    monkeypatch: pytest.MonkeyPatch,
    effect: BaseException | subprocess.CompletedProcess[str],
    reason: str,
) -> None:
    def fake_run(*_args: Any, **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if isinstance(effect, BaseException):
            raise effect
        return effect

    monkeypatch.setattr("hk_movie_rag.gcp_preflight.subprocess.run", fake_run)
    runner = GcloudJsonRunner(executable="gcloud")

    with pytest.raises(GcloudCommandError) as raised:
        runner.run(["gcloud", "auth", "list", "--format=json"])

    assert raised.value.reason == reason
    assert str(raised.value) == reason
    assert "secret" not in repr(raised.value)
    assert "company.json" not in repr(raised.value)


def test_report_write_is_deterministic_and_atomic(
    tmp_path: Path, settings: Settings, fake_gcloud: FakeRunner
) -> None:
    report = run_preflight(settings, fake_gcloud)
    output = tmp_path / "artifacts" / "gcp" / "preflight.json"

    write_preflight_report(report, output, repo_root=tmp_path)

    assert output.read_bytes() == (report_to_json(report) + "\n").encode("utf-8")
    assert not list(output.parent.glob("*.tmp"))


def test_report_write_preserves_previous_file_if_atomic_replace_fails(
    tmp_path: Path,
    settings: Settings,
    fake_gcloud: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = run_preflight(settings, fake_gcloud)
    output = tmp_path / "preflight.json"
    output.write_text("previous\n", encoding="utf-8")

    def deny_replace(_source: Path, _destination: Path) -> None:
        raise OSError("replace denied at C:/secret/location")

    monkeypatch.setattr("hk_movie_rag.gcp_preflight.os.replace", deny_replace)

    with pytest.raises(OSError, match="preflight report could not be published"):
        write_preflight_report(report, output, repo_root=tmp_path)

    assert output.read_text(encoding="utf-8") == "previous\n"
    assert not list(tmp_path.glob("*.tmp"))


def test_report_write_rejects_path_outside_repo(
    tmp_path: Path, settings: Settings, fake_gcloud: FakeRunner
) -> None:
    report = run_preflight(settings, fake_gcloud)

    with pytest.raises(ValueError, match="outside workspace"):
        write_preflight_report(report, tmp_path.parent / "escape.json", repo_root=tmp_path)


def test_cli_writes_report_and_prints_same_deterministic_json(
    tmp_path: Path,
    settings: Settings,
    fake_gcloud: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli_settings = dataclasses.replace(
        settings,
        repo_root=tmp_path,
        inventory_roots=(),
        canonical_poster_roots=(),
    )
    report = run_preflight(settings, fake_gcloud)
    monkeypatch.setattr(cli.Settings, "load", lambda _root: cli_settings)
    monkeypatch.setattr(cli, "GcloudJsonRunner", lambda: fake_gcloud)
    monkeypatch.setattr(cli, "run_preflight", lambda _settings, _runner: report)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["hk-movie-rag", "gcp-preflight", "--output", "artifacts/gcp/preflight.json"],
    )

    cli.main()

    assert capsys.readouterr().out == report_to_json(report) + "\n"
    assert (tmp_path / "artifacts" / "gcp" / "preflight.json").read_text(
        encoding="utf-8"
    ) == report_to_json(report) + "\n"


def test_cli_exits_nonzero_after_writing_blocked_report(
    tmp_path: Path,
    settings: Settings,
    fake_gcloud: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli_settings = dataclasses.replace(settings, repo_root=tmp_path, inventory_roots=())
    fake_gcloud.fail("auth print-access-token", stderr="invalid_grant")
    report = run_preflight(settings, fake_gcloud)
    monkeypatch.setattr(cli.Settings, "load", lambda _root: cli_settings)
    monkeypatch.setattr(cli, "GcloudJsonRunner", lambda: fake_gcloud)
    monkeypatch.setattr(cli, "run_preflight", lambda _settings, _runner: report)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["hk-movie-rag", "gcp-preflight", "--output", "preflight.json"],
    )

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 1
    assert json.loads(capsys.readouterr().out)["blockers"] == ["oauth_refresh_failed"]
    assert json.loads((tmp_path / "preflight.json").read_text(encoding="utf-8"))[
        "ready_for_archive"
    ] is False


def test_cli_reports_containment_error_without_running_gcloud(
    tmp_path: Path,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli_settings = dataclasses.replace(settings, repo_root=tmp_path, inventory_roots=())
    monkeypatch.setattr(cli.Settings, "load", lambda _root: cli_settings)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        ["hk-movie-rag", "gcp-preflight", "--output", "../outside.json"],
    )

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 2
    assert "output path is outside workspace" in capsys.readouterr().err


def _operation(argv: Sequence[str]) -> str:
    parts = tuple(argv)
    if parts[1:3] == ("auth", "print-access-token"):
        return "auth print-access-token"
    if parts[1:3] == ("auth", "list"):
        return "auth list"
    if parts[1:4] == ("config", "get", "project"):
        return "config get project"
    if parts[1:3] == ("projects", "describe"):
        return "projects describe"
    if parts[1:4] == ("billing", "projects", "describe"):
        return "billing projects describe"
    if parts[1:3] == ("projects", "get-iam-policy"):
        return "projects get-iam-policy"
    if parts[1:3] == ("services", "list"):
        return "services list"
    if parts[1:4] == ("storage", "buckets", "list"):
        return "storage buckets list"
    if parts[1:4] == ("sql", "instances", "list"):
        return "sql instances list"
    raise AssertionError(f"unexpected gcloud argv shape: {parts!r}")
