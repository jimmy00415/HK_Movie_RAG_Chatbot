"""Fail-closed, read-only GCP authentication and project preflight."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from .config import Settings


class GcloudCommandError(RuntimeError):
    """A safe gcloud failure category with all command output discarded."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class CommandRunner(Protocol):
    """Narrow injectable command boundary used by the preflight."""

    def run(self, argv: Sequence[str], *, expect_json: bool = True) -> Any:
        """Run one bounded gcloud argv array and return parsed JSON."""


class GcloudJsonRunner:
    """Run bounded gcloud commands without a shell or retained diagnostics."""

    def __init__(self, *, executable: str | None = None, timeout_seconds: int = 60) -> None:
        if not 1 <= timeout_seconds <= 60:
            raise ValueError("gcloud timeout must be between 1 and 60 seconds")
        self._executable = (
            executable or shutil.which("gcloud") or shutil.which("gcloud.cmd") or "gcloud"
        )
        self._timeout_seconds = timeout_seconds

    def run(self, argv: Sequence[str], *, expect_json: bool = True) -> Any:
        command = list(argv)
        if (
            not command
            or command[0] != "gcloud"
            or len(command) > 64
            or any(not isinstance(part, str) or not part or "\0" in part for part in command)
        ):
            raise ValueError("invalid bounded gcloud argv")
        command[0] = self._executable
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                check=False,
                shell=False,
                text=True,
                timeout=self._timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            raise GcloudCommandError("timeout") from None
        except OSError:
            raise GcloudCommandError("gcloud_unavailable") from None
        if completed.returncode != 0:
            diagnostic = f"{completed.stdout}\n{completed.stderr}".casefold()
            if any(
                marker in diagnostic
                for marker in (
                    "invalid_grant",
                    "refresh token",
                    "reauthentication",
                    "credentials have been revoked",
                )
            ):
                raise GcloudCommandError("oauth_refresh_failed")
            raise GcloudCommandError("command_failed")
        if not expect_json:
            return None
        try:
            return json.loads(completed.stdout)
        except (json.JSONDecodeError, TypeError):
            raise GcloudCommandError("malformed_json") from None


@dataclass(frozen=True)
class GcpPreflightReport:
    active_account: str | None
    active_project: str | None
    project_number: str | None
    project_lifecycle: str | None
    billing_enabled: bool | None
    caller_iam_visible: bool
    required_services: dict[str, str]
    existing_buckets: list[str]
    cloud_sql_instances: list[str]
    ready_for_archive: bool
    blockers: list[str]


def run_preflight(settings: Settings, runner: CommandRunner) -> GcpPreflightReport:
    """Collect normalized read-only GCP state and fail closed on every missing gate."""

    active_account: str | None = None
    active_project: str | None = None
    project_number: str | None = None
    project_lifecycle: str | None = None
    billing_enabled: bool | None = None
    caller_iam_visible = False
    required_services = {name: "UNKNOWN" for name in settings.gcp.required_services}
    existing_buckets: list[str] = []
    cloud_sql_instances: list[str] = []
    blockers: list[str] = []

    try:
        runner.run(
            ["gcloud", "auth", "print-access-token", "--format=none"],
            expect_json=False,
        )
    except GcloudCommandError as exc:
        if exc.reason == "oauth_refresh_failed":
            blockers.append("oauth_refresh_failed")
        else:
            blockers.append(_failure_blocker("oauth_probe", exc.reason))
        return _report(
            active_account,
            active_project,
            project_number,
            project_lifecycle,
            billing_enabled,
            caller_iam_visible,
            required_services,
            existing_buckets,
            cloud_sql_instances,
            blockers,
        )

    try:
        accounts = runner.run(
            [
                "gcloud",
                "auth",
                "list",
                "--filter=status:ACTIVE",
                "--format=json",
            ]
        )
        active_account = _active_account(accounts)
        if active_account is None:
            blockers.append("active_account_missing")
        elif active_account != settings.gcp.required_account:
            blockers.append("active_account_mismatch")
    except GcloudCommandError as exc:
        blockers.append(_failure_blocker("account_lookup", exc.reason))
    except TypeError:
        blockers.append("account_lookup_invalid")

    try:
        configured_project = runner.run(
            ["gcloud", "config", "get", "project", "--format=json"]
        )
        active_project = _scalar_string(configured_project)
        if active_project is None:
            blockers.append("active_project_missing")
        elif active_project != settings.gcp.project_id:
            blockers.append("active_project_mismatch")
    except GcloudCommandError as exc:
        blockers.append(_failure_blocker("project_config_lookup", exc.reason))

    try:
        project = runner.run(
            [
                "gcloud",
                "projects",
                "describe",
                settings.gcp.project_id,
                "--format=json",
            ]
        )
        if not isinstance(project, dict):
            raise TypeError
        project_number = _optional_string(project.get("projectNumber"))
        project_lifecycle = _optional_string(project.get("lifecycleState"))
        if project_lifecycle != "ACTIVE":
            blockers.append("project_not_active")
        if project_number is None:
            blockers.append("project_number_missing")
    except GcloudCommandError as exc:
        blockers.append(_failure_blocker("project_lookup", exc.reason))
    except TypeError:
        blockers.append("project_lookup_invalid")

    try:
        billing = runner.run(
            [
                "gcloud",
                "billing",
                "projects",
                "describe",
                settings.gcp.project_id,
                "--format=json",
            ]
        )
        if not isinstance(billing, dict) or not isinstance(billing.get("billingEnabled"), bool):
            raise TypeError
        billing_enabled = billing["billingEnabled"]
        if not billing_enabled:
            blockers.append("billing_disabled")
    except GcloudCommandError as exc:
        blockers.append(_failure_blocker("billing_lookup", exc.reason))
    except TypeError:
        blockers.append("billing_lookup_invalid")

    try:
        policy = runner.run(
            [
                "gcloud",
                "projects",
                "get-iam-policy",
                settings.gcp.project_id,
                f"--project={settings.gcp.project_id}",
                "--format=json",
            ]
        )
        if not isinstance(policy, dict) or not isinstance(policy.get("bindings"), list):
            raise TypeError
        caller_iam_visible = True
    except GcloudCommandError:
        blockers.append("iam_visibility_failed")
    except TypeError:
        blockers.append("iam_visibility_invalid")

    try:
        services = runner.run(
            [
                "gcloud",
                "services",
                "list",
                "--enabled",
                f"--project={settings.gcp.project_id}",
                "--format=json",
            ]
        )
        enabled_services = _enabled_service_names(services)
        required_services = {
            name: "ENABLED" if name in enabled_services else "DISABLED"
            for name in settings.gcp.required_services
        }
        if any(state != "ENABLED" for state in required_services.values()):
            blockers.append("required_services_disabled")
    except GcloudCommandError as exc:
        blockers.append(_failure_blocker("services_lookup", exc.reason))
    except TypeError:
        blockers.append("services_lookup_invalid")

    try:
        buckets = runner.run(
            [
                "gcloud",
                "storage",
                "buckets",
                "list",
                f"--project={settings.gcp.project_id}",
                "--format=json",
            ]
        )
        existing_buckets = _inventory_names(buckets)
    except (GcloudCommandError, TypeError):
        blockers.append("bucket_inventory_unavailable")

    try:
        instances = runner.run(
            [
                "gcloud",
                "sql",
                "instances",
                "list",
                f"--project={settings.gcp.project_id}",
                "--format=json",
            ]
        )
        cloud_sql_instances = _inventory_names(instances)
    except (GcloudCommandError, TypeError):
        blockers.append("sql_inventory_unavailable")

    return _report(
        active_account,
        active_project,
        project_number,
        project_lifecycle,
        billing_enabled,
        caller_iam_visible,
        required_services,
        existing_buckets,
        cloud_sql_instances,
        blockers,
    )


def report_to_json(report: GcpPreflightReport) -> str:
    """Serialize only the normalized report fields in deterministic form."""

    return json.dumps(asdict(report), ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def write_preflight_report(
    report: GcpPreflightReport,
    output: Path,
    *,
    repo_root: Path,
) -> None:
    """Atomically publish a deterministic report below a no-follow workspace path."""

    root = repo_root.resolve(strict=True)
    candidate = output if output.is_absolute() else root / output
    lexical = Path(os.path.abspath(candidate))
    if lexical == root or not lexical.is_relative_to(root):
        raise ValueError("output path is outside workspace")
    _ensure_safe_parent(root, lexical.parent)
    if lexical.exists() or lexical.is_symlink():
        try:
            output_stat = lexical.lstat()
        except OSError:
            raise OSError("preflight report output is unsafe") from None
        if _is_reparse(output_stat) or stat.S_ISDIR(output_stat.st_mode):
            raise ValueError("preflight report output is unsafe")
    content = (report_to_json(report) + "\n").encode("utf-8")
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=lexical.parent,
            prefix=f".{lexical.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(content)
            temp_file.flush()
            os.fsync(temp_file.fileno())
        os.replace(temp_path, lexical)
    except OSError:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise OSError("preflight report could not be published") from None


def _report(
    active_account: str | None,
    active_project: str | None,
    project_number: str | None,
    project_lifecycle: str | None,
    billing_enabled: bool | None,
    caller_iam_visible: bool,
    required_services: dict[str, str],
    existing_buckets: list[str],
    cloud_sql_instances: list[str],
    blockers: list[str],
) -> GcpPreflightReport:
    return GcpPreflightReport(
        active_account=active_account,
        active_project=active_project,
        project_number=project_number,
        project_lifecycle=project_lifecycle,
        billing_enabled=billing_enabled,
        caller_iam_visible=caller_iam_visible,
        required_services=dict(sorted(required_services.items())),
        existing_buckets=sorted(existing_buckets),
        cloud_sql_instances=sorted(cloud_sql_instances),
        ready_for_archive=not blockers,
        blockers=blockers.copy(),
    )


def _active_account(value: Any) -> str | None:
    if not isinstance(value, list):
        raise TypeError
    accounts = [
        entry.get("account")
        for entry in value
        if isinstance(entry, dict)
        and str(entry.get("status", "")).casefold() == "active"
        and isinstance(entry.get("account"), str)
    ]
    return min(accounts) if accounts else None


def _scalar_string(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        for key in ("project", "core.project"):
            candidate = _optional_string(value.get(key))
            if candidate is not None:
                return candidate
    return None


def _optional_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _enabled_service_names(value: Any) -> set[str]:
    if not isinstance(value, list):
        raise TypeError
    result: set[str] = set()
    for entry in value:
        if not isinstance(entry, dict):
            raise TypeError
        config = entry.get("config")
        name = config.get("name") if isinstance(config, dict) else entry.get("name")
        state = entry.get("state", "ENABLED")
        if not isinstance(name, str) or not isinstance(state, str):
            raise TypeError
        if state.upper() == "ENABLED":
            result.add(name)
    return result


def _inventory_names(value: Any) -> list[str]:
    if not isinstance(value, list):
        raise TypeError
    names: list[str] = []
    for entry in value:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise TypeError
        names.append(entry["name"])
    return sorted(set(names))


def _failure_blocker(operation: str, reason: str) -> str:
    if reason in {"timeout", "malformed_json", "gcloud_unavailable"}:
        return f"{operation}_{reason}"
    return f"{operation}_failed"


def _ensure_safe_parent(root: Path, parent: Path) -> None:
    if not parent.is_relative_to(root):
        raise ValueError("output path is outside workspace")
    current = root
    for part in parent.relative_to(root).parts:
        current = current / part
        try:
            current_stat = current.lstat()
        except FileNotFoundError:
            try:
                current.mkdir()
                current_stat = current.lstat()
            except OSError:
                raise OSError("preflight report parent could not be created") from None
        except OSError:
            raise OSError("preflight report parent is unreadable") from None
        if _is_reparse(current_stat) or not stat.S_ISDIR(current_stat.st_mode):
            raise ValueError("preflight report parent is unsafe")


def _is_reparse(path_stat: os.stat_result) -> bool:
    attributes = getattr(path_stat, "st_file_attributes", 0)
    return stat.S_ISLNK(path_stat.st_mode) or bool(
        attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )
