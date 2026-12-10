"""Input-boundary regression tests."""

import web_ui


def test_names_are_not_html_encoded_before_persistence():
    assert web_ui.sanitize_name("Kid's Light & Audio") == "Kid's Light & Audio"


def test_entity_batch_is_normalized_and_preserves_blank_suffix():
    entities, error = web_ui._validate_entity_rename_batch(
        [{"entity_id": "LIGHT.Old", "suffix": ""}, {"entity_id": "light.other"}]
    )

    assert error is None
    assert entities == [{"entity_id": "light.old", "suffix": ""}, {"entity_id": "light.other"}]


def test_entity_batch_rejects_duplicate_entities():
    entities, error = web_ui._validate_entity_rename_batch([{"entity_id": "light.old"}, {"entity_id": "light.old"}])

    assert entities == []
    assert "appears more than once" in error


def test_entity_batch_rejects_non_text_suffix():
    entities, error = web_ui._validate_entity_rename_batch([{"entity_id": "light.old", "suffix": 3}])

    assert entities == []
    assert "invalid suffix" in error
