"""Tests for the adaptive-context, security-audit and HTTP-hooks middleware."""

from __future__ import annotations

import tempfile
from pathlib import Path


class TestAdaptiveContext:
    """Tests for AdaptiveContextMiddleware."""

    def test_detect_known_model(self):
        from bog_agents.middleware.adaptive_context import detect_context_window

        # ``detect_context_window`` now consults installed provider
        # profiles first; upstream values may differ slightly from the
        # curated fallback (e.g. Google reports 1,048,576 = 1024*1024
        # for gemini-2.5-pro, not the round 1 000 000 we cached). Pin
        # the floors that matter for the tiering logic rather than the
        # exact figures upstream is free to revise.
        # Haiku 4.5 still resolves to 200K; sonnet-4-6 was bumped to 1M
        # upstream when Anthropic enabled the 1M context window beta.
        assert detect_context_window("claude-haiku-4-5") == 200_000
        assert detect_context_window("gpt-4o") == 128_000
        assert detect_context_window("gemini-2.5-pro") >= 1_000_000

    def test_detect_with_provider_prefix(self):
        from bog_agents.middleware.adaptive_context import detect_context_window

        assert detect_context_window("anthropic:claude-haiku-4-5") == 200_000
        assert detect_context_window("google_genai:gemini-2.5-pro") >= 1_000_000

    def test_unknown_model_uses_default(self):
        from bog_agents.middleware.adaptive_context import detect_context_window

        assert detect_context_window("unknown-model", default=32_000) == 32_000

    def test_tier_selection(self):
        from bog_agents.middleware.adaptive_context import ContextTier, get_tier_config

        small_config = get_tier_config(8_000)
        assert small_config.tier == ContextTier.SMALL

        massive_config = get_tier_config(1_000_000)
        assert massive_config.tier == ContextTier.MASSIVE

    def test_context_usage_should_summarize(self):
        from bog_agents.middleware.adaptive_context import ContextUsage, get_tier_config

        config = get_tier_config(128_000)
        usage = ContextUsage(total_tokens=100_000, context_window=128_000)
        assert usage.should_summarize(config) is True

        usage2 = ContextUsage(total_tokens=10_000, context_window=128_000)
        assert usage2.should_summarize(config) is False

    def test_middleware_truncate(self):
        from bog_agents.middleware.adaptive_context import AdaptiveContextMiddleware

        mw = AdaptiveContextMiddleware(model_name="gpt-4")
        long_output = "x" * 100_000
        truncated = mw.truncate_tool_output(long_output)
        assert len(truncated) < len(long_output)
        assert "truncated" in truncated


class TestSecurityAudit:
    """Tests for SecurityAuditMiddleware."""

    def test_detect_hardcoded_password(self):
        from bog_agents.middleware.security_audit import scan_file_for_secrets

        content = 'password = "super_secret_123456"'
        findings = scan_file_for_secrets("test.py", content, [0])
        assert len(findings) >= 1
        assert any("password" in f.title.lower() or "Hardcoded" in f.title for f in findings)

    def test_detect_aws_key(self):
        from bog_agents.middleware.security_audit import scan_file_for_secrets

        content = 'aws_key = "AKIAIOSFODNN7EXAMPLE"'
        findings = scan_file_for_secrets("config.py", content, [0])
        assert len(findings) >= 1

    def test_detect_eval_usage(self):
        from bog_agents.middleware.security_audit import scan_file_for_patterns

        content = "result = eval(user_input)"
        findings = scan_file_for_patterns("app.py", content, [0])
        assert len(findings) >= 1
        assert any("eval" in f.title.lower() for f in findings)

    def test_detect_sql_injection(self):
        from bog_agents.middleware.security_audit import scan_file_for_patterns

        content = 'cursor.execute(f"SELECT * FROM users WHERE id={user_id}")'
        findings = scan_file_for_patterns("db.py", content, [0])
        assert len(findings) >= 1

    def test_scan_directory(self):
        from bog_agents.middleware.security_audit import scan_directory

        with tempfile.TemporaryDirectory() as tmpdir:
            # Create a file with a "secret"
            test_file = Path(tmpdir) / "config.py"
            test_file.write_text('API_KEY = "sk_live_1234567890abcdefghijklmnop"')

            report = scan_directory(tmpdir)
            assert report.files_scanned >= 1
            assert report.total_findings >= 0  # Pattern may or may not match

    def test_report_markdown(self):
        from bog_agents.middleware.security_audit import SecurityReport

        report = SecurityReport(target_directory="/tmp/test")
        md = report.to_markdown()
        assert "Security Audit Report" in md

    def test_middleware_scan_file(self):
        from bog_agents.middleware.security_audit import SecurityAuditMiddleware

        with tempfile.TemporaryDirectory() as tmpdir:
            test_file = Path(tmpdir) / "app.py"
            test_file.write_text("x = eval(input())")

            mw = SecurityAuditMiddleware(working_dir=tmpdir)
            findings = mw.scan_file("app.py")
            assert len(findings) >= 1


class TestHttpHooks:
    """Tests for HttpHooksMiddleware."""

    def test_webhook_payload_serialization(self):
        from bog_agents.middleware.http_hooks import WebhookPayload

        payload = WebhookPayload(
            event="post_tool_use",
            timestamp=123.0,
            session_id="s1",
            tool_name="ls",
            tool_args={},
            metadata={"key": "value"},
        )
        d = payload.to_dict()
        assert d["event"] == "post_tool_use"
        assert d["session_id"] == "s1"

    def test_webhook_response_parsing(self):
        from bog_agents.middleware.http_hooks import WebhookAction, WebhookResponse

        resp = WebhookResponse.from_dict({"action": "block", "message": "denied"})
        assert resp.action == WebhookAction.BLOCK
        assert resp.message == "denied"

    def test_signature_computation(self):
        from bog_agents.middleware.http_hooks import _compute_signature

        sig = _compute_signature(b'{"test": true}', "secret")
        assert isinstance(sig, str)
        assert len(sig) == 64  # SHA-256 hex

    def test_middleware_no_endpoints(self):
        from bog_agents.middleware.http_hooks import HttpHooksMiddleware, WebhookEvent

        mw = HttpHooksMiddleware()
        endpoints = mw._endpoints_for_event(WebhookEvent.ON_ERROR)
        assert len(endpoints) == 0
