"""The file an oversized tool result is saved under has a name a model can copy back."""

from __future__ import annotations

import pytest

from bog_agents.backends.utils import OFFLOAD_NAME_MAX_ID, offload_file_name


class TestOffloadFileName:
    @pytest.mark.parametrize("tool_call_id", ["test_123", "tc-1", "toolu_01ABC123XYZ", "x" * OFFLOAD_NAME_MAX_ID])
    def test_short_ids_are_used_as_they_are(self, tool_call_id: str) -> None:
        assert offload_file_name(tool_call_id) == tool_call_id

    @pytest.mark.parametrize(
        ("tool_call_id", "name"),
        [
            ("51559707-61ad-40c1-8ee3-6fe63ac6b6cd", "result-3ac6b6cd"),
            ("toolu_01A09q90qw90lq917835lq9", "result-17835lq9"),
            ("call_9pGrnTJbLZqOv0YBwG3s1xKd", "result-wG3s1xKd"),
        ],
    )
    def test_provider_ids_are_cut_to_their_last_eight_characters(self, tool_call_id: str, name: str) -> None:
        assert offload_file_name(tool_call_id) == name
        assert len(name) <= OFFLOAD_NAME_MAX_ID

    def test_a_hostile_id_cannot_name_a_path(self) -> None:
        name = offload_file_name("../../../../../../../etc/passwd")

        assert "/" not in name
        assert ".." not in name
