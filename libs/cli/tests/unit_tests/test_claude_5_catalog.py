"""The Anthropic defaults, operator presets and effort levels follow the current Claude models."""

from __future__ import annotations

import pytest

from bog_agents_cli.operator_mode import BUILTIN_PRESETS
from bog_agents_cli.provider_catalog import get_default_model_candidates
from bog_agents_cli.reasoning_effort import (
    default_effort_for_model,
    model_params_for_effort,
    supported_efforts_for_model,
)

ALL_FIVE = ("low", "medium", "high", "xhigh", "max")


class TestEffort:
    @pytest.mark.parametrize(
        "model",
        [
            "anthropic:claude-haiku-5-5",
            "anthropic:claude-haiku-6",
            "anthropic:claude-fable-5-2",
            "anthropic:claude-mythos-5-2",
            "anthropic:claude-sonnet-5-6",
            "anthropic:claude-opus-5-6",
        ],
    )
    def test_current_models_take_every_level(self, model: str) -> None:
        assert supported_efforts_for_model(model) == ALL_FIVE

    @pytest.mark.parametrize(
        "model",
        [
            "anthropic:claude-haiku-4-5",
            "anthropic:claude-haiku-4-5-20251001",
            "anthropic:claude-haiku-3-5",
        ],
    )
    def test_older_haiku_models_still_take_none(self, model: str) -> None:
        assert supported_efforts_for_model(model) == ()
        assert default_effort_for_model(model) is None

    @pytest.mark.parametrize(
        ("model", "default"),
        [
            ("anthropic:claude-haiku-5-5", "medium"),
            ("anthropic:claude-opus-5-5", "medium"),
            ("anthropic:claude-sonnet-5-5", "high"),
            ("anthropic:claude-sonnet-5-6", "high"),
            ("anthropic:claude-fable-5-2", "high"),
        ],
    )
    def test_the_default_shown_is_the_one_the_api_applies(
        self, model: str, default: str
    ) -> None:
        assert default_effort_for_model(model) == default

    def test_haiku_5_5_gets_adaptive_thinking_with_the_effort(self) -> None:
        params = model_params_for_effort("anthropic:claude-haiku-5-5", "low")

        assert params["output_config"] == {"effort": "low"}
        assert params["thinking"]["type"] == "adaptive"


class TestDefaults:
    def test_a_first_run_with_an_anthropic_key_lands_on_the_current_sonnet(
        self,
    ) -> None:
        candidates = get_default_model_candidates("anthropic")

        assert candidates[0] == "claude-sonnet-5-6"
        assert candidates.index("claude-opus-5-6") < candidates.index("claude-opus-4-8")

    def test_no_candidate_is_listed_twice(self) -> None:
        candidates = get_default_model_candidates("anthropic")

        assert len(set(candidates)) == len(candidates)

    def test_the_anthropic_preset_routes_to_current_models(self) -> None:
        preset = BUILTIN_PRESETS["anthropic"]

        assert [preset[tier].model for tier in ("easy", "medium", "hard", "max")] == [
            "anthropic:claude-haiku-5-5",
            "anthropic:claude-sonnet-5-6",
            "anthropic:claude-opus-5-6",
            "anthropic:claude-opus-5-6",
        ]

    def test_every_preset_tier_asks_for_an_effort_its_model_accepts(self) -> None:
        for name in ("anthropic", "hybrid"):
            for tier, spec in BUILTIN_PRESETS[name].items():
                if spec.model.startswith("anthropic:"):
                    assert spec.effort in supported_efforts_for_model(spec.model), (
                        name,
                        tier,
                    )

    def test_every_anthropic_model_a_preset_names_has_a_price(self) -> None:
        from bog_agents.middleware.cost_tracker import _MODEL_PRICES

        for preset in BUILTIN_PRESETS.values():
            for spec in preset.values():
                if spec.model.startswith("anthropic:"):
                    assert spec.model.split(":", 1)[1] in _MODEL_PRICES
