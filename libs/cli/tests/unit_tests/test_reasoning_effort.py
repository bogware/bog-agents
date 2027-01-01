"""Tests for native, per-provider reasoning-effort mapping."""

from __future__ import annotations

import pytest

from bog_agents_cli.reasoning_effort import (
    ANTHROPIC_EFFORTS,
    ANTHROPIC_EFFORTS_NO_MAX,
    ANTHROPIC_EFFORTS_NO_XHIGH,
    LEGACY_EFFORT_LEVELS,
    OPENAI_56_EFFORTS,
    OPENAI_EFFORTS,
    default_effort_for_model,
    effort_confirmation,
    effort_levels_for_model,
    model_params_for_effort,
    render_effort_status,
    supported_efforts_for_model,
)


class TestSupportedEffortsAnthropic:
    """Per-version Anthropic capability detection."""

    def test_opus_4_8_full_range(self) -> None:
        assert supported_efforts_for_model("anthropic:claude-opus-4-8") == (
            ANTHROPIC_EFFORTS
        )

    def test_opus_4_6_has_no_xhigh(self) -> None:
        got = supported_efforts_for_model("anthropic:claude-opus-4-6")
        assert got == ANTHROPIC_EFFORTS_NO_XHIGH
        assert "xhigh" not in got

    def test_opus_4_5_has_no_max_or_xhigh(self) -> None:
        got = supported_efforts_for_model("anthropic:claude-opus-4-5")
        assert got == ANTHROPIC_EFFORTS_NO_MAX
        assert "max" not in got
        assert "xhigh" not in got

    def test_opus_4_1_predates_effort(self) -> None:
        assert supported_efforts_for_model("anthropic:claude-opus-4-1") == ()

    def test_sonnet_5_full_range(self) -> None:
        assert supported_efforts_for_model("anthropic:claude-sonnet-5") == (
            ANTHROPIC_EFFORTS
        )

    def test_sonnet_4_6_no_xhigh(self) -> None:
        assert supported_efforts_for_model("anthropic:claude-sonnet-4-6") == (
            ANTHROPIC_EFFORTS_NO_XHIGH
        )

    def test_sonnet_4_5_rejects_effort(self) -> None:
        assert supported_efforts_for_model("anthropic:claude-sonnet-4-5") == ()

    def test_dated_suffix_still_matches(self) -> None:
        # A dated model id must classify by its version, not read as a newer one.
        assert (
            supported_efforts_for_model("anthropic:claude-opus-4-6-20991231")
            == ANTHROPIC_EFFORTS_NO_XHIGH
        )


class TestSupportedEffortsOpenAI:
    def test_gpt_5_4_base_range(self) -> None:
        got = supported_efforts_for_model("openai:gpt-5.4")
        assert got == OPENAI_EFFORTS
        assert "max" not in got

    def test_gpt_5_6_adds_max(self) -> None:
        got = supported_efforts_for_model("openai:gpt-5.6")
        assert got == OPENAI_56_EFFORTS
        assert "max" in got

    @pytest.mark.parametrize("model", ["gpt-4o", "gpt-4o-mini", "gpt-4.1", "o3"])
    def test_non_gpt5_openai_unsupported(self, model: str) -> None:
        assert supported_efforts_for_model(f"openai:{model}") == ()

    # What each model the API served on 2026-12-31 accepted in a real request.
    _WITHOUT_NONE = ("low", "medium", "high", "xhigh", "max")
    _WITH_NONE = ("none", "low", "medium", "high", "xhigh", "max")
    _TO_XHIGH = ("none", "low", "medium", "high", "xhigh")
    _PRO = ("medium", "high", "xhigh")

    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            ("gpt-6.3-astra", _WITHOUT_NONE),
            ("gpt-6.2-astra", _WITHOUT_NONE),
            ("gpt-6.2-sol", _WITHOUT_NONE),
            ("gpt-6.1-sol", _WITHOUT_NONE),
            ("gpt-6-astra", _WITHOUT_NONE),
            ("gpt-6.1-terra", _WITH_NONE),
            ("gpt-6-sol", _WITH_NONE),
            ("gpt-6-luna", _WITH_NONE),
            ("gpt-5.6-sol", _WITH_NONE),
            ("gpt-5.6-terra", _WITH_NONE),
            ("gpt-5.6-luna", _WITH_NONE),
            ("gpt-5.5", _TO_XHIGH),
            ("gpt-5.4", _TO_XHIGH),
            ("gpt-5.4-mini", _TO_XHIGH),
            ("gpt-5.4-nano", _TO_XHIGH),
            ("gpt-5.3-codex", _TO_XHIGH),
            ("gpt-5.2", _TO_XHIGH),
            ("gpt-5.1", ("none", "low", "medium", "high")),
            ("gpt-5.5-pro", _PRO),
            ("gpt-5.4-pro", _PRO),
            ("gpt-5.2-pro", _PRO),
            # A dated snapshot is the same model.
            ("gpt-5.4-2026-03-05", _TO_XHIGH),
            ("gpt-6.2-sol-2026-11-04", _WITHOUT_NONE),
        ],
    )
    def test_each_served_model(self, model: str, expected: tuple[str, ...]) -> None:
        assert supported_efforts_for_model(f"openai:{model}") == expected

    @pytest.mark.parametrize("model", ["gpt-6.4-sol", "gpt-7-nova", "gpt-10"])
    def test_a_generation_this_module_has_not_seen_is_a_reasoning_model(
        self, model: str
    ) -> None:
        """It must never fall to the `temperature` preset, which GPT-6 rejects.

        The gate used to be `startswith("gpt-5")`, so every GPT-6 turn in the
        TUI (default effort `high`) was sent `temperature: 0.7` and failed.
        """
        got = supported_efforts_for_model(f"openai:{model}")
        assert got == self._WITHOUT_NONE
        assert model_params_for_effort(f"openai:{model}", "high") == {
            "reasoning": {"effort": "high", "summary": "auto"}
        }

    def test_every_openai_model_in_the_catalog_has_an_effort_control(self) -> None:
        from bog_agents_cli.provider_catalog import DEFAULT_MODEL_CANDIDATES

        for model in DEFAULT_MODEL_CANDIDATES["openai"]:
            assert supported_efforts_for_model(f"openai:{model}"), model


class TestSupportedEffortsOtherProviders:
    def test_gemini_3(self) -> None:
        assert supported_efforts_for_model("google_genai:gemini-3-pro") == (
            "low",
            "medium",
            "high",
        )

    def test_gemini_non_3_unsupported(self) -> None:
        assert supported_efforts_for_model("google_genai:gemini-2.5-flash") == ()

    def test_fireworks_deepseek(self) -> None:
        got = supported_efforts_for_model(
            "fireworks:accounts/fireworks/models/deepseek-v4-pro"
        )
        assert got == ("none", "low", "medium", "high", "xhigh", "max")

    def test_fireworks_kimi(self) -> None:
        got = supported_efforts_for_model(
            "fireworks:accounts/fireworks/models/kimi-k2-instruct"
        )
        assert got == ("low", "medium", "high")

    def test_fireworks_glm(self) -> None:
        got = supported_efforts_for_model("fireworks:accounts/fireworks/models/glm-5p2")
        assert got == ("none", "high", "max")

    def test_xai_grok_45(self) -> None:
        assert supported_efforts_for_model("xai:grok-4.5") == ("low", "medium", "high")

    def test_xai_other_unsupported(self) -> None:
        assert supported_efforts_for_model("xai:grok-3") == ()


class TestBedrockNativeEffort:
    """RD-1: Anthropic-on-Bedrock models get native effort, not legacy caps."""

    def test_bedrock_opus_maps_to_anthropic_table(self) -> None:
        # Opus 4.6 predates xhigh, exactly as on the direct Anthropic path.
        assert supported_efforts_for_model("bedrock:anthropic.claude-opus-4-6") == (
            ANTHROPIC_EFFORTS_NO_XHIGH
        )

    def test_bedrock_converse_full_inference_profile_id(self) -> None:
        # Regional prefix + date + `-v1:0` version suffix must still classify.
        assert (
            supported_efforts_for_model(
                "bedrock_converse:us.anthropic.claude-opus-4-8-20250101-v1:0"
            )
            == ANTHROPIC_EFFORTS
        )

    def test_bedrock_haiku_is_non_reasoning(self) -> None:
        # Haiku has no effort knob -> empty set -> no legacy output cap applied.
        assert supported_efforts_for_model("bedrock:anthropic.claude-haiku-4-5") == ()

    def test_bedrock_params_nest_under_additional_request_fields(self) -> None:
        params = model_params_for_effort("bedrock:anthropic.claude-opus-4-6", "high")
        assert params == {
            "additional_model_request_fields": {
                "thinking": {"type": "adaptive", "display": "summarized"},
                "output_config": {"effort": "high"},
            }
        }

    def test_bedrock_unsupported_level_returns_none(self) -> None:
        # xhigh is not accepted by Opus 4.6 -> emit nothing rather than cap.
        assert (
            model_params_for_effort("bedrock:anthropic.claude-opus-4-6", "xhigh")
            is None
        )

    def test_bedrock_default_and_levels(self) -> None:
        assert default_effort_for_model("bedrock:anthropic.claude-opus-4-6") == "high"
        assert effort_levels_for_model("bedrock:anthropic.claude-opus-4-6") == (
            ANTHROPIC_EFFORTS_NO_XHIGH
        )

    def test_bedrock_non_anthropic_id_unsupported(self) -> None:
        assert supported_efforts_for_model("bedrock:meta.llama3-70b") == ()

    @pytest.mark.parametrize(
        "model",
        [
            "us.anthropic.claude-haiku-5-5",
            "global.anthropic.claude-fable-5-2",
            "anthropic.claude-haiku-5-5",
        ],
    )
    def test_bedrock_haiku_5_and_fable_have_an_effort_control(self, model: str) -> None:
        # They were left on the `temperature` preset, which they reject.
        spec = f"bedrock_converse:{model}"
        assert supported_efforts_for_model(spec) == ANTHROPIC_EFFORTS
        assert "additional_model_request_fields" in (
            model_params_for_effort(spec, "low") or {}
        )

    def test_bedrock_haiku_4_5_dated_id_is_still_non_reasoning(self) -> None:
        spec = "bedrock_converse:us.anthropic.claude-haiku-4-5-20251001-v1:0"
        assert supported_efforts_for_model(spec) == ()

    def test_the_provider_name_a_built_bedrock_model_reports(self) -> None:
        # `ChatBedrockConverse` reports `amazon_bedrock`, not `bedrock_converse`.
        spec = "amazon_bedrock:us.anthropic.claude-sonnet-4-6"
        assert supported_efforts_for_model(spec) == ANTHROPIC_EFFORTS_NO_XHIGH

    def test_every_bedrock_claude_in_the_catalog_that_rejects_temperature(
        self,
    ) -> None:
        from bog_agents_cli.provider_catalog import DEFAULT_MODEL_CANDIDATES

        accepts_temperature = ("claude-haiku-4-5",)
        for model in DEFAULT_MODEL_CANDIDATES["bedrock_converse"]:
            if ".anthropic." not in model or any(
                name in model for name in accepts_temperature
            ):
                continue
            assert supported_efforts_for_model(f"bedrock_converse:{model}"), model


class TestSupportedEffortsEdgeCases:
    def test_none_spec(self) -> None:
        assert supported_efforts_for_model(None) == ()

    def test_malformed_spec(self) -> None:
        assert supported_efforts_for_model("no-colon-here") == ()

    def test_unknown_provider(self) -> None:
        assert supported_efforts_for_model("ollama:llama3") == ()


class TestModelParamsTranslation:
    """Each provider maps `/effort` onto its real reasoning knob."""

    def test_anthropic_uses_output_config_effort(self) -> None:
        params = model_params_for_effort("anthropic:claude-opus-4-8", "high")
        assert params is not None
        assert params["output_config"] == {"effort": "high"}
        assert params["thinking"] == {"type": "adaptive", "display": "summarized"}

    def test_opus_4_5_is_sent_effort_without_adaptive_thinking(self) -> None:
        """It answers adaptive thinking with a 400, which failed every TUI turn."""
        assert model_params_for_effort("anthropic:claude-opus-4-5", "high") == {
            "output_config": {"effort": "high"}
        }
        assert model_params_for_effort("anthropic:claude-opus-4-5-20251101", "low") == {
            "output_config": {"effort": "low"}
        }
        assert model_params_for_effort(
            "bedrock_converse:us.anthropic.claude-opus-4-5-20251101-v1:0", "medium"
        ) == {
            "additional_model_request_fields": {"output_config": {"effort": "medium"}}
        }

    @pytest.mark.parametrize(
        "model",
        ["claude-opus-4-6", "claude-sonnet-4-6", "claude-opus-4-8", "claude-haiku-5-5"],
    )
    def test_later_models_keep_adaptive_thinking(self, model: str) -> None:
        params = model_params_for_effort(f"anthropic:{model}", "high")
        assert params is not None
        assert params["thinking"] == {"type": "adaptive", "display": "summarized"}

    def test_openai_uses_reasoning_effort(self) -> None:
        params = model_params_for_effort("openai:gpt-5.6", "high")
        assert params == {"reasoning": {"effort": "high", "summary": "auto"}}

    def test_openai_none_omits_summary(self) -> None:
        params = model_params_for_effort("openai:gpt-5.4", "none")
        assert params == {"reasoning": {"effort": "none"}}

    def test_gemini_uses_thinking_level(self) -> None:
        params = model_params_for_effort("google_genai:gemini-3-pro", "medium")
        assert params == {"thinking_level": "medium"}

    def test_fireworks_uses_model_kwargs(self) -> None:
        params = model_params_for_effort(
            "fireworks:accounts/fireworks/models/deepseek-v4-pro", "max"
        )
        assert params == {"model_kwargs": {"reasoning_effort": "max"}}

    def test_xai_uses_extra_body(self) -> None:
        params = model_params_for_effort("xai:grok-4.5", "low")
        assert params == {"extra_body": {"reasoning_effort": "low"}}

    def test_reasoning_model_never_gets_max_tokens(self) -> None:
        # The central regression: a reasoning model must NEVER receive the
        # truncating max_tokens/temperature preset for any level.
        for level in ("none", "low", "medium", "high", "xhigh", "max"):
            for spec in (
                "anthropic:claude-opus-4-8",
                "bedrock:anthropic.claude-opus-4-8",
                "openai:gpt-5.6",
                "google_genai:gemini-3-pro",
                "fireworks:accounts/fireworks/models/deepseek-v4-pro",
                "xai:grok-4.5",
            ):
                params = model_params_for_effort(spec, level)
                if params is None:
                    continue
                assert "max_tokens" not in params, (spec, level)
                assert "temperature" not in params, (spec, level)

    def test_unsupported_level_returns_none(self) -> None:
        # `max` is not accepted by Opus 4.5.
        assert model_params_for_effort("anthropic:claude-opus-4-5", "max") is None

    def test_non_reasoning_model_returns_none(self) -> None:
        assert model_params_for_effort("openai:gpt-4o", "high") is None

    def test_none_spec_returns_none(self) -> None:
        assert model_params_for_effort(None, "high") is None


class TestDefaultEffort:
    def test_anthropic_default_high(self) -> None:
        assert default_effort_for_model("anthropic:claude-opus-4-8") == "high"

    def test_openai_5_6_default_medium(self) -> None:
        assert default_effort_for_model("openai:gpt-5.6") == "medium"

    def test_unknown_default_none(self) -> None:
        assert default_effort_for_model("openai:gpt-5") is None

    @pytest.mark.parametrize(
        ("model", "expected"),
        [
            # The effort the Responses API echoed for a request that set none.
            ("gpt-6.3-astra", "medium"),
            ("gpt-6.2-sol", "medium"),
            ("gpt-6-luna", "medium"),
            ("gpt-5.6-sol", "medium"),
            ("gpt-5.5", "medium"),
            ("gpt-5.5-pro", "high"),
            ("gpt-5.4-pro", "medium"),
            ("gpt-5.2-pro", "medium"),
            ("gpt-5.4", "none"),
            ("gpt-5.4-mini", "none"),
            ("gpt-5.3-codex", "none"),
            ("gpt-5.2", "none"),
            ("gpt-5.1", "none"),
        ],
    )
    def test_openai_defaults(self, model: str, expected: str) -> None:
        assert default_effort_for_model(f"openai:{model}") == expected

    def test_non_reasoning_default_none(self) -> None:
        assert default_effort_for_model("openai:gpt-4o") is None


class TestEffortLevelsForModel:
    """The vocabulary `/effort` validates a request against."""

    def test_reasoning_model_uses_native_set(self) -> None:
        assert effort_levels_for_model("anthropic:claude-opus-4-8") == ANTHROPIC_EFFORTS

    def test_non_reasoning_model_uses_legacy(self) -> None:
        assert effort_levels_for_model("openai:gpt-4o") == LEGACY_EFFORT_LEVELS

    def test_none_spec_uses_legacy(self) -> None:
        assert effort_levels_for_model(None) == LEGACY_EFFORT_LEVELS

    def test_result_never_empty(self) -> None:
        for spec in (None, "openai:gpt-4o", "anthropic:claude-sonnet-4-5"):
            assert effort_levels_for_model(spec)


class TestRenderEffortStatus:
    def test_reasoning_model_lists_native_and_default(self) -> None:
        text = render_effort_status("anthropic:claude-opus-4-8", "high")
        assert "Current effort: high" in text
        assert "Native reasoning levels" in text
        assert "model default: high" in text
        assert "xhigh" in text
        assert "Usage: /effort low|medium|high|xhigh|max" in text

    def test_model_without_a_control_is_told_nothing_is_sent(self) -> None:
        text = render_effort_status("openai:gpt-4o", "medium")
        assert "Current effort: medium" in text
        assert "no reasoning control" in text
        assert "not sent" in text
        assert "temperature" not in text
        assert "Usage: /effort low|medium|high|max" in text


class TestEffortConfirmation:
    def test_reasoning_model(self) -> None:
        text = effort_confirmation("anthropic:claude-opus-4-8", "xhigh")
        assert text.startswith("Effort set to xhigh.")
        assert "applies on the next agent turn" in text

    @pytest.mark.parametrize("spec", ["ollama:qwen3-coder:30b", "openai:gpt-4o", None])
    def test_model_without_a_control(self, spec: str | None) -> None:
        text = effort_confirmation(spec, "low")
        assert text.startswith("Effort set to low.")
        assert "nothing is sent" in text
        assert "applies on the next agent turn" not in text


def test_provider_config_vocab_matches_at_import() -> None:
    """The import-time provider-vocab assert must be present and satisfied.

    Importing the module (done at the top of this file) runs the assert; if
    the provider configs and the `ReasoningProvider` vocabulary diverged the
    import would already have raised. This test documents the invariant.
    """
    from typing import get_args

    from bog_agents_cli.reasoning_effort import (
        _PROVIDER_CONFIGS,
        ReasoningProvider,
    )

    assert set(_PROVIDER_CONFIGS) == set(get_args(ReasoningProvider))


@pytest.mark.parametrize(
    ("spec", "expected_default"),
    [
        ("google_genai:gemini-3.5-flash", "medium"),
        ("google_genai:gemini-3-pro", "high"),
        ("fireworks:accounts/fireworks/models/deepseek-v4-pro", "high"),
        ("xai:grok-4.5", "high"),
    ],
)
def test_provider_defaults(spec: str, expected_default: str) -> None:
    assert default_effort_for_model(spec) == expected_default
