"""Fork-only assertions moved out of the upstream test module (FS-3c-4D)."""

from agent.usage_pricing import CanonicalUsage, estimate_usage_cost


def test_claude_acp_usage_remains_unpriced_without_adapter_billing_metadata():
    """A Claude subscription can bill Team overage; token usage alone proves no price."""
    result = estimate_usage_cost(
        "opus[1m]",
        CanonicalUsage(input_tokens=100, output_tokens=10),
        provider="claude-acp",
        base_url="acp://claude",
    )

    assert result.status == "unknown"
    assert result.amount_usd is None
