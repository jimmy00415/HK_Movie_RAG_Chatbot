"""Command-line entry point for the Hong Kong Movie RAG data foundation."""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NoReturn, cast

from .cleanup import (
    CleanupError,
    build_cleanup_plan,
    execute_cleanup,
    load_cleanup_plan,
    plan_to_json,
    write_cleanup_plan,
)
from .cleanup import (
    report_to_json as cleanup_report_to_json,
)
from .config import ConfigError, Settings
from .gcp_preflight import (
    GcloudJsonRunner,
    report_to_json,
    run_preflight,
    write_preflight_report,
)
from .gcs_archive import (
    ArchiveError,
    assert_archive_authority_current,
    assert_authority_state_current,
    create_storage_client,
    establish_archive_authority,
    upload_archive,
    verify_archive,
    write_verification_report,
)
from .gcs_archive import (
    report_to_json as archive_report_to_json,
)
from .inventory import build_inventory, write_inventory
from .kg_bundle import (
    GraphBundleError,
    bind_graph_projection_authority,
    build_graph_projection,
    verify_graph_projection,
)
from .kg_db import GraphRepository
from .kg_ingest import (
    PACKAGED_GRAPH_AUTHORITY,
    assert_projection_matches_authority,
    ingest_graph_projection,
    load_packaged_graph_authority,
    verified_graph_projection_source,
)
from .knowledge_export import export_knowledge_snapshot
from .poster_fleet import (
    POSTER_FLEET_RELEASE_ID,
    GcsPosterFleetStorage,
    PosterFleetFailure,
    PosterFleetReport,
    verify_poster_fleet,
)
from .posters import build_posters, load_release_ids
from .rag_bundle import RagBundleError, build_rag_bundle, verify_rag_bundle
from .rag_db import DatabaseSettings, RagDatabaseError, RagRepository, connect_db
from .release_data import build_release_data
from .release_lock import ReleaseLockError
from .release_manifest import ManifestError, build_release_manifest, verify_release_manifest
from .staging import StagingError, validate_analysis_submission, validate_poster_submission


class _RedactedArgumentParser(argparse.ArgumentParser):
    """Keep poster-verifier command errors to one controlled JSON object."""

    def error(self, message: str) -> NoReturn:
        if len(sys.argv) > 1 and sys.argv[1] == "ingest-kg-projection":
            del message
            _emit_graph_ingestion_cli_failure(exit_code=2)
        if len(sys.argv) > 1 and sys.argv[1] == "verify-poster-fleet":
            del message
            _emit_poster_fleet_cli_failure("cli_arguments_invalid")
            raise SystemExit(2)
        super().error(message)


def _emit_graph_ingestion_cli_failure(*, exit_code: int = 1) -> NoReturn:
    print(
        json.dumps(
            {"error": "graph_ingestion_failed", "ok": False},
            sort_keys=True,
            separators=(",", ":"),
        ),
        file=sys.stderr,
    )
    raise SystemExit(exit_code)


def _emit_poster_fleet_cli_failure(reason: str) -> None:
    report = PosterFleetReport(
        POSTER_FLEET_RELEASE_ID,
        0,
        0,
        0,
        0,
        (PosterFleetFailure("[fleet]", reason),),
        False,
    )
    print(json.dumps(report.to_dict(), sort_keys=True, separators=(",", ":")))


def main(argv: Sequence[str] | None = None) -> int:
    parser = _RedactedArgumentParser(prog="hk-movie-rag")
    subparsers = parser.add_subparsers(dest="command")
    inventory_parser = subparsers.add_parser("inventory")
    inventory_parser.add_argument("--output", required=True, type=Path)
    subparsers.add_parser("build-release-data")
    subparsers.add_parser("build-posters")
    subparsers.add_parser("build-manifest")
    verify_parser = subparsers.add_parser("verify-release")
    verify_parser.add_argument("path", type=Path)
    rag_build_parser = subparsers.add_parser("build-rag-bundle")
    rag_build_parser.add_argument("--source-root", required=True, type=Path)
    rag_build_parser.add_argument("--config", required=True, type=Path)
    rag_build_parser.add_argument("--output", required=True, type=Path)
    rag_verify_parser = subparsers.add_parser("verify-rag-bundle")
    rag_verify_parser.add_argument("path", type=Path)
    kg_build_parser = subparsers.add_parser("build-kg-projection")
    kg_build_parser.add_argument("--source-root", required=True, type=Path)
    kg_build_parser.add_argument("--rag-config", required=True, type=Path)
    kg_build_parser.add_argument("--normalization-policy", required=True, type=Path)
    kg_build_parser.add_argument("--recommendation-policy", required=True, type=Path)
    kg_build_parser.add_argument("--output", required=True, type=Path)
    kg_verify_parser = subparsers.add_parser("verify-kg-projection")
    kg_verify_parser.add_argument("path", type=Path)
    kg_bind_parser = subparsers.add_parser("bind-kg-projection-authority")
    kg_bind_parser.add_argument("manifest", type=Path)
    kg_bind_parser.add_argument("authority", type=Path)
    kg_bind_parser.add_argument("--check", action="store_true")
    kg_ingest_parser = subparsers.add_parser("ingest-kg-projection")
    kg_ingest_parser.add_argument("manifest")
    kg_ingest_parser.add_argument("--require-projection-id", required=True)
    kg_ingest_parser.add_argument("--require-projection-sha256", required=True)
    rag_ingest_parser = subparsers.add_parser("ingest-rag-bundle")
    rag_ingest_parser.add_argument("manifest")
    rag_ingest_parser.add_argument("--require-existing-active", action="store_true")
    rag_ingest_parser.add_argument("--require-embedded", type=int)
    rag_ingest_parser.add_argument("--require-skipped", type=int)
    rag_stats_parser = subparsers.add_parser("rag-db-stats")
    rag_stats_parser.add_argument("--release-id", default="v1.2-demo")
    poster_fleet_parser = subparsers.add_parser("verify-poster-fleet")
    poster_fleet_parser.add_argument("--release-id", default=POSTER_FLEET_RELEASE_ID)
    poster_fleet_parser.add_argument("--bucket", required=True)
    poster_fleet_parser.add_argument("--workers", type=int, default=16)
    staging_parser = subparsers.add_parser("validate-staging")
    staging_parser.add_argument("--kind", choices=("poster", "analysis"), required=True)
    staging_parser.add_argument("path", type=Path)
    preflight_parser = subparsers.add_parser("gcp-preflight")
    preflight_parser.add_argument("--output", required=True, type=Path)
    archive_upload_parser = subparsers.add_parser("archive-upload")
    archive_upload_parser.add_argument("--inventory", required=True, type=Path)
    archive_upload_parser.add_argument("--bucket", required=True)
    archive_verify_parser = subparsers.add_parser("archive-verify")
    archive_verify_parser.add_argument("--inventory", required=True, type=Path)
    archive_verify_parser.add_argument("--bucket", required=True)
    archive_verify_parser.add_argument("--output", required=True, type=Path)
    cleanup_plan_parser = subparsers.add_parser("cleanup-plan")
    cleanup_plan_parser.add_argument("--inventory", required=True, type=Path)
    cleanup_plan_parser.add_argument("--archive-verification", required=True, type=Path)
    cleanup_plan_parser.add_argument("--quarantine-root", required=True, type=Path)
    cleanup_plan_parser.add_argument("--output", required=True, type=Path)
    cleanup_execute_parser = subparsers.add_parser("cleanup-execute")
    cleanup_execute_parser.add_argument("--plan", required=True, type=Path)
    cleanup_execute_parser.add_argument("--confirm-release", required=True)
    cleanup_execute_parser.add_argument("--output", required=True, type=Path)
    knowledge_export_parser = subparsers.add_parser("export-knowledge-gallery")
    knowledge_export_parser.add_argument("--release-root", required=True, type=Path)
    knowledge_export_parser.add_argument("--poster-root", required=True, type=Path)
    knowledge_export_parser.add_argument("--authority", required=True, type=Path)
    knowledge_export_parser.add_argument("--output", required=True, type=Path)
    knowledge_export_parser.add_argument("--source-commit", required=True)
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    if args.command == "export-knowledge-gallery":
        try:
            snapshot_manifest = export_knowledge_snapshot(
                release_root=args.release_root,
                poster_root=args.poster_root,
                authority_path=args.authority,
                output_root=args.output,
                source_commit=args.source_commit,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            parser.error(str(exc))
        print(
            json.dumps(
                snapshot_manifest,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 0
    if args.command == "verify-release":
        try:
            result = verify_release_manifest(args.path)
        except (ConfigError, ManifestError, ReleaseLockError) as exc:
            parser.error(str(exc))
        print(
            json.dumps(
                {
                    "artifact_count": result.artifact_count,
                    "movie_count": result.movie_count,
                    "release_version": result.release_version,
                    "valid": result.valid,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 0
    if args.command == "build-rag-bundle":
        try:
            rag_build_result = build_rag_bundle(args.source_root, args.config, args.output)
        except (OSError, RagBundleError) as exc:
            parser.error(str(exc))
        print(
            json.dumps(
                {
                    "bundle_sha256": rag_build_result.bundle_sha256,
                    "document_count": rag_build_result.document_count,
                    "facet_count": rag_build_result.facet_count,
                    "manifest": str(rag_build_result.manifest_path),
                    "movie_count": rag_build_result.movie_count,
                    "pilot_count": rag_build_result.pilot_count,
                    "pdf_passage_count": rag_build_result.pdf_passage_count,
                    "poster_row_count": rag_build_result.poster_row_count,
                    "tier_a_count": rag_build_result.tier_a_count,
                    "tier_b_count": rag_build_result.tier_b_count,
                    "tier_s_count": rag_build_result.tier_s_count,
                    "primary_poster_row_count": rag_build_result.primary_poster_row_count,
                    "approved_poster_object_count": (rag_build_result.approved_poster_object_count),
                    "unavailable_poster_row_count": (rag_build_result.unavailable_poster_row_count),
                    "derived_poster_bytes": rag_build_result.derived_poster_bytes,
                    "derived_inventory_sha256": (rag_build_result.derived_inventory_sha256),
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 0
    if args.command == "verify-rag-bundle":
        try:
            rag_verify_result = verify_rag_bundle(args.path)
        except (OSError, RagBundleError) as exc:
            parser.error(str(exc))
        print(
            json.dumps(
                {
                    "document_count": rag_verify_result.document_count,
                    "embedding_dimension": rag_verify_result.embedding_dimension,
                    "embedding_model": rag_verify_result.embedding_model,
                    "facet_count": rag_verify_result.facet_count,
                    "movie_count": rag_verify_result.movie_count,
                    "pilot_count": rag_verify_result.pilot_count,
                    "pdf_passage_count": rag_verify_result.pdf_passage_count,
                    "poster_row_count": rag_verify_result.poster_row_count,
                    "tier_a_count": rag_verify_result.tier_a_count,
                    "tier_b_count": rag_verify_result.tier_b_count,
                    "tier_s_count": rag_verify_result.tier_s_count,
                    "primary_poster_row_count": rag_verify_result.primary_poster_row_count,
                    "approved_poster_object_count": (
                        rag_verify_result.approved_poster_object_count
                    ),
                    "unavailable_poster_row_count": (
                        rag_verify_result.unavailable_poster_row_count
                    ),
                    "derived_poster_bytes": rag_verify_result.derived_poster_bytes,
                    "derived_inventory_sha256": (rag_verify_result.derived_inventory_sha256),
                    "valid": True,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 0
    if args.command == "build-kg-projection":
        try:
            built_projection = build_graph_projection(
                args.source_root,
                args.rag_config,
                args.normalization_policy,
                args.recommendation_policy,
                args.output,
            )
        except (GraphBundleError, OSError, TypeError, ValueError) as exc:
            parser.error(str(exc))
        print(
            json.dumps(
                {
                    "alias_count": built_projection.alias_count,
                    "edge_count": built_projection.edge_count,
                    "entity_count": built_projection.entity_count,
                    "manifest": str(built_projection.manifest_path),
                    "projection_digest": built_projection.projection_digest,
                    "projection_id": built_projection.projection_id,
                    "rag_release_id": built_projection.rag_release_id,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 0
    if args.command == "verify-kg-projection":
        try:
            verified_projection = verify_graph_projection(args.path)
        except (GraphBundleError, OSError, TypeError, ValueError) as exc:
            parser.error(str(exc))
        print(
            json.dumps(
                {
                    "alias_count": verified_projection.alias_count,
                    "edge_count": verified_projection.edge_count,
                    "entity_count": verified_projection.entity_count,
                    "projection_digest": verified_projection.projection_digest,
                    "projection_id": verified_projection.projection_id,
                    "rag_release_id": verified_projection.rag_release_id,
                    "valid": True,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 0
    if args.command == "bind-kg-projection-authority":
        try:
            bind_graph_projection_authority(args.manifest, args.authority, check=args.check)
        except (GraphBundleError, OSError, TypeError, ValueError) as exc:
            parser.error(str(exc))
        print(
            json.dumps(
                {
                    "authority": str(args.authority),
                    "checked": args.check,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 0
    if args.command == "ingest-rag-bundle":
        from . import rag_ingest as rag_ingest_runtime
        from . import vertex_clients as vertex_runtime

        bundle_source = cast(
            Any,
            globals().get("verified_bundle_source", rag_ingest_runtime.verified_bundle_source),
        )
        bundle_ingest = cast(
            Any,
            globals().get("ingest_bundle", rag_ingest_runtime.ingest_bundle),
        )
        vertex_client_factory = cast(
            Any,
            globals().get("VertexEmbeddingClient", vertex_runtime.VertexEmbeddingClient),
        )
        project_id = os.environ.get("RAG_GCP_PROJECT_ID", "motionexpaiweb")
        location = os.environ.get("RAG_VERTEX_LOCATION", "global")
        try:
            with bundle_source(args.manifest, project_id=project_id) as bundle:
                embedding_client = vertex_client_factory(
                    project_id,
                    location,
                    bundle.embedding_model,
                    bundle.embedding_dimension,
                )
                with _repository_from_env() as repository:
                    ingestion = bundle_ingest(
                        bundle,
                        repository,
                        embedding_client,
                        require_existing_active=args.require_existing_active,
                    )
        except (
            rag_ingest_runtime.IngestionError,
            OSError,
            RagBundleError,
            RagDatabaseError,
            ValueError,
            vertex_runtime.VertexEmbeddingError,
        ) as exc:
            parser.error(str(exc))
        required = (args.require_embedded, args.require_skipped)
        if (required[0] is None) != (required[1] is None):
            parser.error("ingestion acceptance counts must be provided together")
        if required[0] is not None and (
            ingestion.embedded != required[0] or ingestion.skipped != required[1]
        ):
            parser.error("ingestion acceptance counts do not match")
        print(
            json.dumps(
                {
                    "active": ingestion.active,
                    "embedded": ingestion.embedded,
                    "release_id": ingestion.release_id,
                    "run_id": ingestion.run_id,
                    "skipped": ingestion.skipped,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 0
    if args.command == "ingest-kg-projection":
        try:
            graph_authority = load_packaged_graph_authority(PACKAGED_GRAPH_AUTHORITY)
            if (
                args.require_projection_id != graph_authority.projection_id
                or args.require_projection_sha256 != graph_authority.projection_digest
            ):
                _emit_graph_ingestion_cli_failure(exit_code=2)
            project_id = os.environ.get("RAG_GCP_PROJECT_ID", "motionexpaiweb")
            with verified_graph_projection_source(
                args.manifest, project_id=project_id
            ) as graph_projection:
                assert_projection_matches_authority(graph_projection, graph_authority)
                with _graph_repository_from_env() as graph_repository:
                    graph_ingestion = ingest_graph_projection(
                        graph_projection,
                        graph_repository,
                        packaged_authority=PACKAGED_GRAPH_AUTHORITY,
                        run_id=uuid.uuid4().hex,
                    )
        except SystemExit:
            raise
        except Exception:  # noqa: BLE001 - this command is a strict redaction boundary
            _emit_graph_ingestion_cli_failure()
        print(json.dumps(graph_ingestion.to_dict(), sort_keys=True, separators=(",", ":")))
        return 0
    if args.command == "verify-poster-fleet":
        if args.release_id != POSTER_FLEET_RELEASE_ID:
            _emit_poster_fleet_cli_failure("cli_arguments_invalid")
            raise SystemExit(2)
        try:
            with _repository_from_env() as repository:
                fleet = verify_poster_fleet(
                    repository,
                    GcsPosterFleetStorage(),
                    args.release_id,
                    args.bucket,
                    workers=args.workers,
                )
        except Exception:  # noqa: BLE001 - the CLI must redact every provider/DB failure
            fleet = PosterFleetReport(
                POSTER_FLEET_RELEASE_ID,
                0,
                0,
                0,
                0,
                (PosterFleetFailure("[fleet]", "verification_unavailable"),),
                False,
            )
        print(json.dumps(fleet.to_dict(), sort_keys=True, separators=(",", ":")))
        if not fleet.passed:
            raise SystemExit(1)
        return 0
    if args.command == "rag-db-stats":
        try:
            with _repository_from_env() as repository:
                stats = repository.release_stats(args.release_id)
                state = repository.release_state(args.release_id)
        except (OSError, RagDatabaseError, ValueError) as exc:
            parser.error(str(exc))
        print(
            json.dumps(
                {
                    "assets": stats.assets,
                    "documents": stats.documents,
                    "embedding_dimension": state.embedding_dimension,
                    "embedding_model": state.embedding_model,
                    "embeddings": stats.embeddings,
                    "metadata_passages": stats.metadata_passages,
                    "movies": stats.movies,
                    "pdf_passages": stats.pdf_passages,
                    "release_id": args.release_id,
                    "status": state.status,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        return 0
    try:
        settings = Settings.load(Path.cwd())
    except ConfigError as exc:
        if args.command in {
            "archive-upload",
            "archive-verify",
            "cleanup-plan",
            "cleanup-execute",
        }:
            if args.command.startswith("cleanup-"):
                _cleanup_error("cleanup configuration is invalid")
            _archive_error("archive configuration is invalid")
        parser.error(str(exc))
    if args.command == "inventory":
        output = _resolve_output(settings.repo_root, args.output, settings.inventory_roots)
        write_inventory(build_inventory(settings), output)
    elif args.command == "gcp-preflight":
        try:
            output = _resolve_preflight_output(
                settings.repo_root, args.output, settings.inventory_roots
            )
            preflight_report = run_preflight(settings, GcloudJsonRunner())
            write_preflight_report(
                preflight_report,
                output,
                repo_root=settings.repo_root,
                protected_roots=settings.inventory_roots,
            )
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
        print(report_to_json(preflight_report))
        if not preflight_report.ready_for_archive:
            raise SystemExit(1)
    elif args.command == "archive-upload":
        try:
            inventory = _resolve_inventory_path(settings.repo_root, args.inventory)
            archive_runner = GcloudJsonRunner()
            authority = establish_archive_authority(
                settings,
                args.bucket,
                preflight_runner=archive_runner,
                token_runner=archive_runner,
                client_factory=lambda token: create_storage_client(
                    token,
                    settings.gcp.project_id,
                    token_refresher=lambda: archive_runner.access_token(
                        settings.gcp.required_account
                    ),
                ),
            )
            assert_archive_authority_current(authority)
            upload_report = upload_archive(
                authority.bucket,
                repo_root=settings.repo_root,
                inventory_path=inventory,
                release_version=settings.release_version,
                prefix=settings.gcp.archive_prefix,
                source_roots=settings.inventory_roots,
                authority_guard=lambda: assert_authority_state_current(authority),
            )
            assert_archive_authority_current(authority)
        except (ArchiveError, OSError, ValueError) as exc:
            _archive_error(str(exc))
        print(archive_report_to_json(upload_report), end="")
    elif args.command == "archive-verify":
        try:
            inventory = _resolve_inventory_path(settings.repo_root, args.inventory)
            archive_runner = GcloudJsonRunner()
            authority = establish_archive_authority(
                settings,
                args.bucket,
                preflight_runner=archive_runner,
                token_runner=archive_runner,
                client_factory=lambda token: create_storage_client(
                    token,
                    settings.gcp.project_id,
                    token_refresher=lambda: archive_runner.access_token(
                        settings.gcp.required_account
                    ),
                ),
            )
            assert_archive_authority_current(authority)
            output = _resolve_preflight_output(
                settings.repo_root, args.output, settings.inventory_roots
            )
            verification_report = verify_archive(
                authority.bucket,
                repo_root=settings.repo_root,
                inventory_path=inventory,
                release_version=settings.release_version,
                prefix=settings.gcp.archive_prefix,
                source_roots=settings.inventory_roots,
                authority_guard=lambda: assert_authority_state_current(authority),
            )
            assert_archive_authority_current(authority)
            write_verification_report(
                verification_report,
                output.relative_to(settings.repo_root),
                repo_root=settings.repo_root,
                protected_roots=settings.inventory_roots,
            )
        except (ArchiveError, OSError, ValueError) as exc:
            _archive_error(str(exc))
        print(archive_report_to_json(verification_report), end="")
    elif args.command == "cleanup-plan":
        try:
            inventory = args.inventory
            duplicate_proof = inventory.parent / "duplicate_proof.json"
            cleanup_plan = build_cleanup_plan(
                workspace_root=settings.repo_root,
                quarantine_root=args.quarantine_root,
                release_version=settings.release_version,
                source_roots=settings.inventory_roots,
                inventory_path=inventory,
                duplicate_proof_path=duplicate_proof,
                archive_verification_path=args.archive_verification,
            )
            write_cleanup_plan(
                cleanup_plan,
                args.output,
                repo_root=settings.repo_root,
                protected_roots=settings.inventory_roots,
            )
        except (CleanupError, OSError, ValueError) as exc:
            _cleanup_error(str(exc))
        print(plan_to_json(cleanup_plan), end="")
    elif args.command == "cleanup-execute":
        try:
            cleanup_plan = load_cleanup_plan(
                args.plan,
                repo_root=settings.repo_root,
                protected_roots=settings.inventory_roots,
            )
            cleanup_report = execute_cleanup(
                cleanup_plan,
                args.confirm_release,
                repo_root=settings.repo_root,
                report_output=args.output,
                protected_roots=settings.inventory_roots,
            )
        except (CleanupError, OSError, ValueError) as exc:
            _cleanup_error(str(exc))
        print(cleanup_report_to_json(cleanup_report), end="")
        if cleanup_report.status != "detached":
            raise SystemExit(1)
    elif args.command == "build-release-data":
        build_release_data(
            settings,
            settings.repo_root / "data" / "release" / settings.release_version,
        )
    elif args.command == "build-posters":
        release_dir = settings.repo_root / "data" / "release" / settings.release_version
        build_posters(
            settings,
            load_release_ids(release_dir / "movies.parquet"),
            settings.repo_root,
        )
    elif args.command == "build-manifest":
        try:
            manifest = build_release_manifest(settings)
        except (ConfigError, ManifestError, ReleaseLockError) as exc:
            parser.error(str(exc))
        print(
            json.dumps(
                {
                    "artifact_count": manifest.artifact_count,
                    "manifest": (
                        Path("data")
                        / "release"
                        / manifest.release_version
                        / "release_manifest.json"
                    ).as_posix(),
                    "release_version": manifest.release_version,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
        )
    elif args.command == "validate-staging":
        release_path = (
            settings.repo_root / "data" / "release" / settings.release_version / "movies.parquet"
        )
        try:
            staging_path = _resolve_staging_path(
                settings.repo_root, args.path, settings.inventory_roots
            )
            release_ids = load_release_ids(release_path)
            if args.kind == "poster":
                submission = validate_poster_submission(staging_path, release_ids)
                staging_report = {
                    "content_sha256": submission.content_sha256,
                    "kind": "poster",
                    "movie_id": submission.movie_id,
                    "publishable": submission.publishable,
                    "submission_id": submission.submission_id,
                }
            else:
                document = validate_analysis_submission(staging_path, release_ids)
                staging_report = {
                    "content_sha256": document.content_sha256,
                    "document_id": document.document_id,
                    "identity": document.identity,
                    "kind": "analysis",
                    "movie_id": document.movie_id,
                    "publishable": document.publishable,
                }
        except (StagingError, ValueError) as exc:
            parser.error(str(exc))
        print(json.dumps(staging_report, sort_keys=True, separators=(",", ":")))
    return 0


def _resolve_output(repo_root: Path, output: Path, inventory_roots: Sequence[Path]) -> Path:
    if output.is_absolute() or ".." in output.parts:
        raise ValueError("output path is outside workspace")
    resolved_repo = repo_root.resolve(strict=True)
    resolved_output = (resolved_repo / output).resolve()
    if not resolved_output.is_relative_to(resolved_repo):
        raise ValueError("output path is outside workspace")
    if any(resolved_output.is_relative_to(root.resolve(strict=True)) for root in inventory_roots):
        raise ValueError("output path is under a protected source root")
    return resolved_output


@contextmanager
def _repository_from_env() -> Iterator[RagRepository]:
    connection = connect_db(DatabaseSettings.from_env())
    try:
        repository = RagRepository(connection)
        repository.ensure_schema()
        yield repository
    finally:
        connection.close()


@contextmanager
def _graph_repository_from_env() -> Iterator[GraphRepository]:
    connection = connect_db(DatabaseSettings.from_env())
    try:
        yield GraphRepository(connection)
    finally:
        connection.close()


def _resolve_preflight_output(
    repo_root: Path, output: Path, inventory_roots: Sequence[Path]
) -> Path:
    if output.is_absolute() or ".." in output.parts:
        raise ValueError("output path is outside workspace")
    resolved_repo = repo_root.resolve(strict=True)
    lexical_output = Path(os.path.abspath(resolved_repo / output))
    if not lexical_output.is_relative_to(resolved_repo):
        raise ValueError("output path is outside workspace")
    for root in inventory_roots:
        try:
            protected_root = root.resolve(strict=True)
        except FileNotFoundError:
            protected_root = Path(os.path.abspath(root))
        if not protected_root.is_relative_to(resolved_repo):
            raise ValueError("protected source root is outside workspace")
        if lexical_output.is_relative_to(protected_root):
            raise ValueError("output path is under a protected source root")
    return lexical_output


def _resolve_staging_path(repo_root: Path, path: Path, protected_roots: Sequence[Path]) -> Path:
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("staging path is outside workspace")
    resolved_repo = repo_root.resolve(strict=True)
    unresolved_path = resolved_repo / path
    try:
        resolved_path = unresolved_path.resolve(strict=True)
    except OSError as exc:
        raise ValueError("staging path is missing") from exc
    if not resolved_path.is_relative_to(resolved_repo):
        raise ValueError("staging path is outside workspace")
    if any(resolved_path.is_relative_to(root.resolve(strict=True)) for root in protected_roots):
        raise ValueError("staging path is under a protected source root")
    return unresolved_path


def _resolve_inventory_path(repo_root: Path, inventory: Path) -> Path:
    if inventory.is_absolute() or ".." in inventory.parts:
        raise ValueError("inventory path is outside workspace")
    resolved_root = repo_root.resolve(strict=True)
    candidate = resolved_root / inventory
    try:
        resolved = candidate.resolve(strict=True)
    except OSError as exc:
        raise ValueError("inventory path is missing") from exc
    if not resolved.is_relative_to(resolved_root):
        raise ValueError("inventory path is outside workspace")
    return candidate


def _archive_error(reason: str) -> None:
    print(
        json.dumps(
            {"ok": False, "error": "archive_operation_failed", "reason": reason}, sort_keys=True
        )
    )
    raise SystemExit(1)


def _cleanup_error(reason: str) -> None:
    print(
        json.dumps(
            {"ok": False, "error": "cleanup_operation_failed", "reason": reason},
            sort_keys=True,
        )
    )
    raise SystemExit(1)
