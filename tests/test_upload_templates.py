"""Tests for the stored-file selector on the create-mapping page."""

from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape


@pytest.mark.parametrize("file_count", [0, 1, 10, 15])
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

    assert html.count('name="stored_raw_file_ids"') == min(file_count, 10)
    for index in range(file_count):
        assert (f'value="file-{index}"' in html) == (index < 10)
    assert f"<span>{file_count}</span>" in html
    assert 'href="/clients/selected-client/files"' in html
    assert ("Showing the 10 most recent files" in html) == (file_count > 10)
    assert ("No source files have been uploaded" in html) == (file_count == 0)
