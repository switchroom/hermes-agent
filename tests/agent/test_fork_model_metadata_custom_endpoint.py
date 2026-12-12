"""Fork-only assertions moved out of the upstream test module (FS-3c-4D)."""

from unittest.mock import patch

from agent.model_metadata import DEFAULT_FALLBACK_CONTEXT, get_model_context_length


class TestGetModelContextLengthFork:
    @patch("agent.model_metadata.fetch_model_metadata")
    def test_custom_endpoint_falls_back_to_hardcoded_catalog(self, mock_fetch):
        """Custom/proxied endpoint that fails all probes should still resolve
        via DEFAULT_CONTEXT_LENGTHS instead of returning 256K.

        Regression test for #38865: a corporate Anthropic proxy (custom
        base_url) caused the custom-endpoint branch to short-circuit before
        the catalog lookup, capping context at 256K even for models like
        claude-opus-4-8 that are in the hardcoded catalog with 1M.
        """
        mock_fetch.return_value = {}

        # Patch all the probe functions that the custom-endpoint branch calls
        # so they all fail (return None/empty), simulating a proxy that
        # doesn't expose Ollama or local-server endpoints.
        with (
            patch(
                "agent.model_metadata._resolve_endpoint_context_length",
                return_value=None,
            ),
            patch(
                "agent.model_metadata._query_ollama_api_show",
                return_value=None,
            ),
            patch(
                "agent.model_metadata._query_local_context_length",
                return_value=None,
            ),
            patch(
                "agent.model_metadata.is_local_endpoint",
                return_value=False,
            ),
        ):
            # A known model behind a custom proxy should resolve to its
            # catalog value (1M), NOT the 256K fallback.
            ctx = get_model_context_length(
                "claude-opus-4-8",
                base_url="https://my-gateway.example.com/v1/claude",
            )
            assert ctx == 1000000, f"Expected 1000000, got {ctx}"

            # Another known model
            ctx2 = get_model_context_length(
                "claude-sonnet-4-6",
                base_url="https://my-gateway.example.com/v1/claude",
            )
            assert ctx2 == 1000000, f"Expected 1000000, got {ctx2}"

            # An unknown model on a custom endpoint should still fall back
            # to 256K (no catalog match).
            ctx3 = get_model_context_length(
                "totally-unknown-model",
                base_url="https://my-gateway.example.com/v1/claude",
            )
            assert ctx3 == DEFAULT_FALLBACK_CONTEXT, (
                f"Expected {DEFAULT_FALLBACK_CONTEXT}, got {ctx3}"
            )
