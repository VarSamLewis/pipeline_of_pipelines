"""Shared pytest fixtures for the pipeline-of-pipelines backend."""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

# Integration tests require a real, dedicated PostgreSQL test database.
os.environ.setdefault(
    "DATABASE_URL",
    (
        "postgresql+psycopg://postgres:postgres@localhost:5432/"
        "pipeline_test?connect_timeout=2"
    ),
)
os.environ.setdefault("AUTH_BYPASS_LOCAL", "true")
# Existing compatibility tests exercise the legacy transport explicitly; the
# OpenCode tests override settings and assert the production path has no verifier.
os.environ.setdefault("PIPELINE_GENERATOR", "legacy")
os.environ.setdefault("BYOK_ENCRYPTION_KEY", Fernet.generate_key().decode())

from db_ops import get_engine, get_session, upgrade_database  # noqa: E402


def _postgres_available() -> bool:
    """Return True if the configured PostgreSQL database is reachable."""
    from sqlalchemy import text

    try:
        engine = get_engine()
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


POSTGRES_AVAILABLE = _postgres_available()


@pytest.fixture
def client() -> Iterator[TestClient]:
    """Run normal application startup, including local review-user provisioning."""
    from app import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def registered_client(client: TestClient) -> dict:
    """Create a client and return its record."""
    from models import Organization

    with get_session() as session:
        organization = Organization(name=f"Test organization {uuid.uuid4()}")
        session.add(organization)
        session.commit()
        session.refresh(organization)
    response = client.post(
        "/clients",
        json={"name": "Test Client", "organization_id": str(organization.id)},
    )
    assert response.status_code == 200, response.text
    return {**response.json(), "organization_id": str(organization.id)}


@pytest.fixture
def client_with_schema(
    client: TestClient, registered_client: dict, simple_schema_file: Path
) -> dict:
    """Register a target schema for the test client."""
    with simple_schema_file.open("rb") as source:
        response = client.post(
            f"/clients/{registered_client['id']}/target-schema",
            files={"schema_file": ("target_schema.json", source, "application/json")},
        )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def ingested_batch(
    client: TestClient,
    registered_client: dict,
    simple_data_folder: Path,
    mock_openai: None,
) -> dict:
    """Ingest the simple data folder."""
    response = client.post(
        f"/clients/{registered_client['id']}/ingest-folder",
        data={"folder_path": str(simple_data_folder)},
        headers={
            "X-OpenAI-Api-Key": "test-byok-key",
            "X-OpenAI-Base-Url": "https://api.openai.com/v1",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture(scope="session", autouse=True)
def setup_test_database() -> None:
    """Fail loudly when integration tests cannot reach their test database."""
    if not (get_engine().url.database or "").endswith("_test"):
        pytest.fail("Integration tests require a database name ending in _test")
    if not POSTGRES_AVAILABLE:
        pytest.fail(
            "PostgreSQL test database unavailable. Start `docker compose up -d "
            "postgres` and create `pipeline_test` (see README)."
        )
    upgrade_database()
    yield


@pytest.fixture
def mock_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub OpenAI embeddings and chat completions for deterministic tests."""
    import db_ops
    import mapping

    def fake_embedding(content: str, **kwargs: object) -> list[float]:
        """Return a deterministic 1536-dimension zero vector."""
        return [0.0] * 1536

    def fake_call_llm(messages: list[dict[str, str]], **kwargs: object) -> dict:
        """Return a deterministic mapping proposal for the simple test schema."""
        prompt = messages[-1]["content"]
        table_ids = re.findall(r'"source_table_id": "([^"]+)"', prompt)
        column_ids = re.findall(r'"source_column_id": "([^"]+)"', prompt)
        raw_file_ids = re.findall(r'"raw_file_id": "([^"]+)"', prompt)
        table_id = table_ids[0] if table_ids else None
        raw_file_id = raw_file_ids[0] if raw_file_ids else None

        def source_ref(index: int, column: str) -> dict[str, str | None]:
            return {
                "source_table_id": table_id,
                "source_column_id": (
                    column_ids[index] if index < len(column_ids) else None
                ),
                "raw_file_id": raw_file_id,
                "source_table": "data.csv",
                "source_column": column,
            }

        return {
            "mappings": [
                {
                    "target_table": "records",
                    "target_column": "record_id",
                    "source_columns": [source_ref(0, "id")],
                    "transformation_logic": "Direct map",
                    "polars_expression": None,
                    "tests": ["not_null"],
                    "evidence_ids": [],
                    "business_rule_ids": [],
                    "confidence": 0.95,
                },
                {
                    "target_table": "records",
                    "target_column": "full_name",
                    "source_columns": [source_ref(1, "name")],
                    "transformation_logic": "Direct map",
                    "polars_expression": None,
                    "tests": [],
                    "evidence_ids": [],
                    "business_rule_ids": [],
                    "confidence": 0.95,
                },
                {
                    "target_table": "records",
                    "target_column": "score",
                    "source_columns": [source_ref(2, "score")],
                    "transformation_logic": "Direct map",
                    "polars_expression": None,
                    "tests": [],
                    "evidence_ids": [],
                    "business_rule_ids": [],
                    "confidence": 0.95,
                },
            ]
        }

    monkeypatch.setattr(db_ops, "get_embedding", fake_embedding)
    monkeypatch.setattr(mapping, "call_mapping_llm", fake_call_llm)


@pytest.fixture
def isolated_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    registered_client: dict,
    mock_openai: None,
) -> str:
    """Mock the model and worker transport, but execute real Python and CSV I/O."""
    import adaptive_pipeline
    from byok import save_organization_api_key
    from config import get_settings
    from routers import api
    from sandbox_worker import CandidateRequest, _execute

    settings = replace(get_settings(), candidate_worker_url="http://127.0.0.1:8001")
    monkeypatch.setattr(adaptive_pipeline, "get_settings", lambda: settings)
    monkeypatch.setattr(api, "get_settings", lambda: settings)
    monkeypatch.setenv("SANDBOX_WORKER", "true")
    with get_session() as session:
        save_organization_api_key(
            session,
            uuid.UUID(registered_client["organization_id"]),
            "test-byok-key",
            "https://api.openai.com/v1",
        )

    script = """\
import argparse
import json
from pathlib import Path
import polars as pl

parser = argparse.ArgumentParser()
parser.add_argument('--source-folder', type=Path)
parser.add_argument('--output-folder', type=Path)
args = parser.parse_args()
mapping = json.loads(Path(__file__).with_name('mapping.json').read_text())
frame = pl.read_csv(next(args.source_folder.glob('*_data.csv'))).rename(
    {'id': 'record_id', 'name': 'full_name'}
)
for table in mapping['target_schema_json']['tables']:
    frame.select([column['name'] for column in table['columns']]).write_csv(
        args.output_folder / (table['name'] + '.csv')
    )
"""
    monkeypatch.setattr(
        adaptive_pipeline,
        "call_mapping_llm",
        lambda *_, **__: {"script": script},
    )
    monkeypatch.setattr(
        adaptive_pipeline,
        "_request_preview",
        lambda script, mapping, sources: _execute(
            CandidateRequest(
                script=script,
                mapping=mapping,
                sources=sources,
            )
        ),
    )
    return script


@pytest.fixture
def simple_schema_file(tmp_path: Path) -> Path:
    """Create a simple target-schema JSON file."""
    import json

    schema = {
        "name": "default",
        "description": "Simple schema for tests",
        "tables": [
            {
                "name": "records",
                "description": "Simple record table",
                "columns": [
                    {
                        "name": "record_id",
                        "dtype": "Int64",
                        "required": True,
                        "unique": True,
                    },
                    {"name": "full_name", "dtype": "String", "required": True},
                    {"name": "score", "dtype": "Float64", "required": False},
                ],
            }
        ],
    }
    path = tmp_path / "target_schema.json"
    path.write_text(json.dumps(schema))
    return path


@pytest.fixture
def simple_data_folder(tmp_path: Path) -> Path:
    """Create a simple CSV data folder."""
    folder = tmp_path / "simple_data"
    folder.mkdir()
    (folder / "data.csv").write_text("id,name,score\n1,Alice,88.5\n2,Bob,92.0\n")
    return folder
