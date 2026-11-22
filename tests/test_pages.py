"""分集输入：数字、区间和混用写法。"""

from __future__ import annotations

import pytest

from transnote.util.pages import EpisodeSpecError, parse_episode_spec


def test_parse_episode_spec_supports_numbers_and_ranges() -> None:
    assert parse_episode_spec("1,2,5") == [1, 2, 5]
    assert parse_episode_spec("1-9") == list(range(1, 10))
    assert parse_episode_spec("1-3, 5，7～9") == [1, 2, 3, 5, 7, 8, 9]
    assert parse_episode_spec("1 - 3 5") == [1, 2, 3, 5]
    assert parse_episode_spec("9-1") == list(range(1, 10))
    assert parse_episode_spec("2,2,1") == [1, 2]


def test_parse_episode_spec_empty_and_none() -> None:
    assert parse_episode_spec(None) is None
    assert parse_episode_spec("") == []
    assert parse_episode_spec("  ") == []


@pytest.mark.parametrize("spec", ["1-3,a", "0-3", "1-", "-3", "1--3", "1-3000"])
def test_parse_episode_spec_rejects_bad_input(spec: str) -> None:
    with pytest.raises(EpisodeSpecError):
        parse_episode_spec(spec)
