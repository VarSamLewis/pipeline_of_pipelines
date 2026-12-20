"""Ratchet architectural boundaries as legacy routes move into services."""

from __future__ import annotations

import ast
import tomllib
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "backend" / "src"

# Existing query/admin handlers are migrated incrementally. New HTTP handlers,
# including upload/edit handlers already migrated, must not open sessions.
LEGACY_DATABASE_HANDLERS = {
    "api.py": {
        "require_client_id_access",
        "require_raw_file_access",
        "require_business_rule_access",
        "require_staging_column_access",
        "list_users",
        "set_user_role",
        "list_organization_members",
        "set_organization_member",
        "revoke_organization_member",
        "list_invitations",
        "create_invitation",
        "revoke_invitation",
        "create_client_endpoint",
        "list_clients_endpoint",
        "get_client",
        "create_ingestion_batch_endpoint",
        "list_ingestion_batches_endpoint",
        "get_ingestion_batch_endpoint",
        "get_raw_file",
        "parse_raw_file",
        "ingest_client_folder_endpoint",
        "upload_target_schema",
        "get_target_schema",
        "get_spreadsheet_profile_endpoint",
        "search_evidence_endpoint",
        "create_business_rule_endpoint",
        "approve_business_rule_endpoint",
        "list_business_rules_endpoint",
        "create_mapping_spec_endpoint",
        "list_mapping_specs_endpoint",
        "list_execution_runs_endpoint",
        "query_audit_log",
        "get_staging_column_lineage",
    },
    "web.py": {"mapping_page", "google_status", "google_drive_import"},
}


def test_http_database_access_does_not_expand() -> None:
    for path in (SOURCE / "routers").glob("*.py"):
        tree = ast.parse(path.read_text())
        for handler in tree.body:
            if not isinstance(handler, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            calls = [
                node.func for node in ast.walk(handler) if isinstance(node, ast.Call)
            ]
            accesses_database = any(
                isinstance(call, ast.Name)
                and call.id in {"get_session", "select"}
                or isinstance(call, ast.Attribute)
                and isinstance(call.value, ast.Name)
                and call.value.id == "session"
                for call in calls
            )
            assert (
                not accesses_database
                or handler.name in LEGACY_DATABASE_HANDLERS.get(path.name, set())
            ), f"{path.name}:{handler.name} must delegate database access to a service"


def test_repositories_do_not_own_transactions_or_construct_sessions() -> None:
    for path in (SOURCE / "repositories").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not isinstance(node, ast.Call):
                continue
            if isinstance(node.func, ast.Attribute):
                assert node.func.attr not in {"commit", "rollback"}, path
            if isinstance(node.func, ast.Name):
                assert node.func.id not in {"get_session", "Session"}, path


def test_shared_services_do_not_import_http_adapters() -> None:
    for path in (SOURCE / "services").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith(("fastapi", "routers")), path


def test_all_application_modules_are_packaged() -> None:
    project = tomllib.loads((SOURCE.parents[1] / "pyproject.toml").read_text())
    packaged = set(project["tool"]["setuptools"]["py-modules"])
    assert {path.stem for path in SOURCE.glob("*.py")} <= packaged
