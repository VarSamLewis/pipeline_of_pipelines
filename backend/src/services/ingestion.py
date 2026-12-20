"""One bounded upload and registration policy for all input adapters."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, BinaryIO

from config import get_settings
from database import get_session
from file_ops import (
    ObjectStore,
    compute_sha256,
    detect_file_type,
    discover_client_files,
    store_raw_upload,
)
from models import Client, FolderIngestionResult, Organization, RawFile
from repositories.ingestion import list_batch_files, lock_batch, register_file
from sqlmodel import Session


class UploadTooLargeError(ValueError):
    """The per-file or aggregate byte quota was exceeded."""


def read_upload(stream: BinaryIO) -> bytes:
    """Read at most the configured individual limit plus one byte."""
    limit = get_settings().max_upload_size_bytes
    contents = stream.read(limit + 1)
    if len(contents) > limit:
        raise UploadTooLargeError("Uploaded file exceeds the individual size limit")
    return contents


def upload_file(
    client_id: uuid.UUID,
    batch_id: uuid.UUID,
    stream: BinaryIO,
    *,
    filename: str,
    content_type: str | None,
    metadata: dict[str, Any],
    user: Any,
) -> dict[str, Any]:
    """Authorized application operation; HTTP adapters do not manage its session."""
    from auth_service import require_client_membership
    from dependencies import get_object_store
    from repositories.clients import get_client_by_id

    with get_session() as session:
        client = get_client_by_id(session, client_id)
        if client is None:
            raise ValueError("Client not found")
        require_client_membership(session, user, client.id)
        raw_file = store_upload(
            session,
            client,
            batch_id,
            get_object_store(),
            filename=filename,
            contents=read_upload(stream),
            content_type=content_type,
            metadata=metadata,
        )
        session.commit()
        session.refresh(raw_file)
        return {
            "id": str(raw_file.id),
            "original_filename": raw_file.original_filename,
            "sha256": raw_file.sha256,
            "status": raw_file.status.value,
            "uploaded_at": raw_file.uploaded_at.isoformat(),
        }


def store_upload(
    session: Session,
    client: Client,
    batch_id: uuid.UUID,
    object_store: ObjectStore,
    *,
    filename: str,
    contents: bytes,
    content_type: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> RawFile:
    """Validate quotas, retain immutable bytes and stage their registration.

    The caller commits registration. Blob writes cannot share a database
    transaction; an unsuccessful registration may leave an unreferenced object.
    """
    settings = get_settings()
    if len(contents) > settings.max_upload_size_bytes:
        raise UploadTooLargeError("Uploaded file exceeds the individual size limit")
    lock_batch(session, batch_id, client.id)
    existing = list_batch_files(session, batch_id)
    if len(existing) >= settings.max_source_files:
        raise ValueError("Batch has reached the maximum source file count")
    if (
        sum(file.size_bytes for file in existing) + len(contents)
        > settings.max_total_upload_size_bytes
    ):
        raise UploadTooLargeError("Upload exceeds the batch total size limit")
    organization = session.get(Organization, client.organization_id)
    if organization is None:
        raise ValueError("Client organization not found")
    file_type = detect_file_type(filename, contents)
    mime_types = {
        "csv": "text/csv",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "pdf": "application/pdf",
        "eml": "message/rfc822",
        "txt": "text/plain",
        "md": "text/markdown",
        "docx": (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ),
    }
    key = store_raw_upload(
        object_store,
        organization.name,
        str(organization.id),
        client.name,
        str(client.id),
        filename,
        contents,
    )
    return register_file(
        session,
        client_id=client.id,
        ingestion_batch_id=batch_id,
        original_filename=filename,
        storage_key=key,
        sha256=compute_sha256(contents),
        size_bytes=len(contents),
        mime_type=mime_types.get(file_type, content_type or "application/octet-stream"),
        meta=metadata or {},
    )


def ingest_client_folder(
    session: Session,
    client_id: uuid.UUID,
    folder_path: str,
    object_store: ObjectStore,
    label: str | None = None,
    api_key: str | None = None,
    base_url: str | None = None,
) -> FolderIngestionResult:
    """Ingest local files through the same registration and quota policy."""
    from db_ops import parse_raw_file_with_status
    from repositories.clients import create_ingestion_batch, get_client_by_id

    folder = Path(folder_path)
    if not folder.is_dir():
        raise ValueError(f"Folder not found: {folder_path}")
    client = get_client_by_id(session, client_id)
    if client is None:
        raise ValueError("Client not found")
    files = discover_client_files(folder)
    settings = get_settings()
    if len(files) > settings.max_source_files:
        raise ValueError("Folder exceeds the maximum source file count")
    if (
        sum(path.stat().st_size for path in files)
        > settings.max_total_upload_size_bytes
    ):
        raise UploadTooLargeError("Folder exceeds the total upload size limit")
    batch = create_ingestion_batch(session, client_id, label or folder.name)
    session.commit()
    raw_file_ids = []
    parsed_count = failed_count = 0
    for path in files:
        with path.open("rb") as stream:
            contents = read_upload(stream)
        raw_file = store_upload(
            session,
            client,
            batch.id,
            object_store,
            filename=path.name,
            contents=contents,
        )
        session.commit()
        raw_file_ids.append(raw_file.id)
        try:
            parse_raw_file_with_status(
                session,
                raw_file,
                contents,
                detect_file_type(path.name, contents),
                api_key=api_key,
                base_url=base_url,
            )
            parsed_count += 1
        except Exception:
            failed_count += 1
    return FolderIngestionResult(
        client_id=client_id,
        ingestion_batch_id=batch.id,
        raw_file_ids=raw_file_ids,
        parsed_count=parsed_count,
        failed_count=failed_count,
        evidence_ids=[],
    )
