from types import SimpleNamespace

import pytest

from app.services.steering import canonical_directions, direction_counts


@pytest.mark.parametrize(
    "text,elements,expected",
    [
        ("Script chota karo", ["script"], {"script": ["shorter"]}),
        ("Add examples and simplify", ["script"], {"script": ["more_examples", "simpler"]}),
        ("Do not shorten", ["script"], {}),
        ("Chota nahi karna", ["script"], {}),
        ("Make it shorter", ["hook", "script"], {}),
        ("Make it simpler", ["hook"], {}),
        ("Make it professional", ["caption"], {}),
    ],
)
def test_text_directions_abstain_without_supported_unambiguous_scope(text, elements, expected):
    assert canonical_directions(text, elements) == expected


def test_chip_and_text_direction_count_once_per_iteration():
    event = SimpleNamespace(
        data={
            "elements": ["script"],
            "chips": ["shorter"],
            "text_directions": {"script": ["shorter", "simpler"]},
        }
    )
    assert direction_counts([event]) == {("script", "shorter"): 1, ("script", "simpler"): 1}
