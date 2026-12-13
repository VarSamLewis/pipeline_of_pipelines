"""Unit tests for mapping proposal normalization."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from mapping import call_mapping_llm, resolve_composite_keys
from models import ProposedMapping, SourceColumnRef


@pytest.mark.parametrize(
    "model, reasoning",
    [
        ("gpt-6.2-sol", True),
        ("gpt-6.3-astra", True),
        ("gpt-5.6-sol", True),
        ("openai/gpt-6.2-sol", True),
        ("gpt-4o-mini", False),
        ("gpt-4.1", False),
    ],
)
def test_model_request_parameters_match_reasoning_support(
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    reasoning: bool,
) -> None:
    import openai

    captured = {}

    def create(**kwargs):
        captured["request"] = kwargs
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content='{"mappings": []}',
                    )
                )
            ]
        )

    def client(**kwargs):
        captured["client"] = kwargs
        return SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

    monkeypatch.setattr(openai, "OpenAI", client)
    result = call_mapping_llm(
        [{"role": "user", "content": "Return JSON"}],
        model=model,
        api_key="test-key",
        base_url="https://provider.test/v1",
        timeout_seconds=90,
    )
    assert result == {"mappings": []}
    request = captured["request"]
    assert request["model"] == model
    assert request["response_format"] == {"type": "json_object"}
    if reasoning:
        assert request["reasoning_effort"] == "medium"
        assert "temperature" not in request
    else:
        assert request["temperature"] == 0.2
        assert "reasoning_effort" not in request
    assert captured["client"]["timeout"] == 90
    assert captured["client"]["max_retries"] == 0


def test_unavailable_lookup_becomes_unmapped_field() -> None:
    """A hallucinated lookup must not reject the complete mapping proposal."""
    mapping = ProposedMapping(
        target_table="output",
        target_column="region",
        source_columns=[
            SourceColumnRef(
                source_table="Packaging Data.xlsx::Sheet1",
                source_column="site_ref",
            )
        ],
        transformation_type="lookup",
        lookup_source_table="site_locations.csv",
        lookup_key="site_ref",
        lookup_value="region",
        polars_expression="col('site_ref')",
        confidence=0.95,
    )
    source_catalogs = [
        {
            "tables": [
                {
                    "original_filename": "Packaging Data.xlsx",
                    "display_name": "Sheet1",
                    "source_table_id": "packaging-sheet",
                    "columns": [
                        {
                            "source_column_id": "site-ref",
                            "normalized_name": "site_ref",
                        }
                    ],
                }
            ]
        }
    ]

    assert resolve_composite_keys([mapping], source_catalogs) == []
    assert mapping.source_columns == []
    assert mapping.lookup_source_table is None
    assert mapping.polars_expression is None
    assert mapping.confidence == 0.0
    assert mapping.transformation_logic.startswith("Unmapped:")
