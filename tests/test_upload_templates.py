"""Tests for the stored-file selector on the create-mapping page."""

from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape


@pytest.mark.parametrize("file_count", [0, 1, 10, 15, 20, 21])
def test_stored_file_panel_limits_visible_files(file_count: int) -> None:
    """Show at most ten recent files without changing the inventory total."""
    templates = Path(__file__).resolve().parents[1] / "backend" / "templates"
    environment = Environment(
        loader=FileSystemLoader(templates), autoescape=select_autoescape()
    )
    # The file library returns snapshots in descending upload-date order.
    source_files = [
        {"id": f"file-{index}", "name": f"snapshot-{index}.csv"}
        for index in range(file_count)
    ]
    html = environment.get_template("partials/client_files_panel.html").render(
        library={
            "client": {"id": "selected-client", "name": "Selected client"},
            "source_files": source_files,
            "mappings": [],
        }
    )

    assert html.count('name="stored_raw_file_ids"') == file_count
    assert html.count("<li data-stored-file>") == min(file_count, 10)
    assert html.count("<li data-stored-file hidden>") == max(0, file_count - 10)
    for index in range(file_count):
        assert f'value="file-{index}"' in html
    assert f"<span>{file_count}</span>" in html
    assert "View all files" not in html
    if file_count:
        assert f"1–{min(10, file_count)} of {file_count} files" in html
        assert 'onclick="changeStoredFilePage(-1)" disabled' in html
        assert ('onclick="changeStoredFilePage(1)" disabled' in html) == (
            file_count <= 10
        )
    assert ("No source files have been uploaded" in html) == (file_count == 0)
