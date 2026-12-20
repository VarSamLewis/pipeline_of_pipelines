"""The API, browser, and local adapters share validation and quota policy."""

from __future__ import annotations

import io
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient


def test_mapping_edits_use_the_same_catalog_validation(
    client: TestClient,
    registered_client,
    client_with_schema,
    ingested_batch,
    mock_openai,
) -> None:
    response = client.post(
        f"/clients/{registered_client['id']}/mapping-specs",
        json={
            "source_raw_file_ids": ingested_batch["raw_file_ids"],
            "target_schema": client_with_schema["schema"],
        },
    )
    spec_id = response.json()["id"]
    proposed = client.post(
        f"/mapping-specs/{spec_id}/propose",
        headers={
            "X-OpenAI-Api-Key": "test-key",
            "X-OpenAI-Base-Url": "https://api.openai.com/v1",
        },
    )
    assert proposed.status_code == 200, proposed.text
    original = proposed.json()["columns"][0]
    column_id = original["id"]
    invalid_reference = {
        **original["source_columns"][0],
        "source_table_id": "unknown-table",
    }
    response = client.patch(
        f"/mapping-specs/{spec_id}/columns/{column_id}",
        json={
            "source_columns": [invalid_reference],
            "transformation_logic": "must not save",
        },
    )
    assert response.status_code == 422
    response = client.post(
        f"/mapping/{spec_id}/columns/{column_id}",
        data={
            "source_ref": "unknown-table|unknown-column",
            "transformation_logic": "must not save",
        },
    )
    assert response.status_code == 422
    after = client.get(f"/mapping-specs/{spec_id}").json()["columns"][0]
    assert after == original
    assert (
        client.patch(
            f"/mapping-specs/{spec_id}/columns/{column_id}",
            json={
                "unexpected_field": "not allowed",
            },
        ).status_code
        == 422
    )
    assert (
        client.patch(
            f"/mapping-specs/{spec_id}/columns/{column_id}",
            json={
                "transformation_logic": "Reviewed change",
            },
        ).status_code
        == 200
    )


@pytest.mark.parametrize("adapter", ["api", "browser", "folder"])
def test_upload_adapters_enforce_the_shared_individual_limit(
    client: TestClient, registered_client, monkeypatch, tmp_path, adapter: str
) -> None:
    from database import get_session
    from dependencies import get_object_store
    from repositories.clients import create_ingestion_batch, get_client_by_id
    from services import ingestion
    from workflow import _store_raw_file

    settings = replace(ingestion.get_settings(), max_upload_size_bytes=5)
    monkeypatch.setattr(ingestion, "get_settings", lambda: settings)
    client_id = uuid.UUID(registered_client["id"])
    if adapter == "api":
        batch = client.post(f"/clients/{client_id}/batches", json={}).json()
        response = client.post(
            f"/clients/{client_id}/batches/{batch['id']}/files",
            files={"file": ("big.csv", b"123456", "text/csv")},
        )
        assert response.status_code == 413
    else:
        with get_session() as session, pytest.raises(ingestion.UploadTooLargeError):
            if adapter == "browser":
                from fastapi import UploadFile

                batch = create_ingestion_batch(session, client_id, "Browser")
                session.commit()
                upload = UploadFile(filename="big.csv", file=io.BytesIO(b"123456"))
                _store_raw_file(
                    session,
                    get_client_by_id(session, client_id),
                    batch.id,
                    upload,
                    get_object_store(),
                )
            else:
                (tmp_path / "big.csv").write_bytes(b"123456")
                ingestion.ingest_client_folder(
                    session, client_id, str(tmp_path), get_object_store()
                )


def test_concurrent_uploads_cannot_overfill_a_batch(
    client: TestClient, registered_client, monkeypatch
) -> None:
    from auth_service import _synthetic_local_user
    from database import get_session
    from repositories.ingestion import list_batch_files
    from services import ingestion

    settings = replace(ingestion.get_settings(), max_source_files=1)
    monkeypatch.setattr(ingestion, "get_settings", lambda: settings)
    client_id = uuid.UUID(registered_client["id"])
    batch_id = uuid.UUID(
        client.post(f"/clients/{client_id}/batches", json={}).json()["id"]
    )

    def upload(index: int) -> str:
        try:
            ingestion.upload_file(
                client_id,
                batch_id,
                io.BytesIO(b"id\n1\n"),
                filename=f"file-{index}.csv",
                content_type="text/csv",
                metadata={},
                user=_synthetic_local_user(),
            )
            return "stored"
        except ValueError as exc:
            assert "maximum source file count" in str(exc)
            return "quota"

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(upload, range(2))) == ["quota", "stored"]
    with get_session() as session:
        assert len(list_batch_files(session, batch_id)) == 1


@pytest.mark.parametrize("metadata", ["not-json", "[]", '"string"'])
def test_invalid_upload_metadata_is_rejected_before_storage(
    client: TestClient, registered_client, metadata: str
) -> None:
    client_id = registered_client["id"]
    batch = client.post(f"/clients/{client_id}/batches", json={}).json()
    response = client.post(
        f"/clients/{client_id}/batches/{batch['id']}/files",
        files={"file": ("data.csv", b"id\n1\n", "text/csv")},
        data={"metadata": metadata},
    )
    assert response.status_code == 422
    assert (
        client.get(f"/clients/{client_id}/batches/{batch['id']}").json()["files"] == []
    )
