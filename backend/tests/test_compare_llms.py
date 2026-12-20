"""The LLM comparison script's model specs and cost math (no LLM calls)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from compare_llms import cost_of, overlap, parse_model  # noqa: E402


def test_model_specs():
    assert parse_model("claude:claude-haiku-5-5@low") == {
        "provider": "anthropic", "model": "claude-haiku-5-5", "setting": "low", "label": "claude:claude-haiku-5-5@low",
    }
    assert parse_model("gemini:gemini-2.5-flash@0")["setting"] == "0"
    for bad in ("claude-haiku-5-5", "mistral:large", "openai:gpt-4.1-mini@high"):
        with pytest.raises(SystemExit):
            parse_model(bad)


def test_cost_adds_tokens_and_searches():
    usage = [
        {"kind": "json", "input_tokens": 15000, "output_tokens": 3000, "searches": 0},
        {"kind": "research", "input_tokens": 5000, "output_tokens": 1000, "searches": 5},
    ]
    # Haiku 5.5: $0.10 / $0.50 per 1M tokens, $10 per 1,000 searches.
    result = cost_of(parse_model("anthropic:claude-haiku-5-5"), usage)
    assert result["calls"] == 2 and result["searches"] == 5
    assert result["cost"] == pytest.approx(0.002 + 0.002 + 0.05)
    # gpt-4.1-mini also bills 8,000 input tokens per search.
    gpt = cost_of(parse_model("openai:gpt-4.1-mini"), usage)
    assert gpt["cost"] == pytest.approx((20000 + 40000) * 0.40 / 1e6 + 4000 * 1.60 / 1e6 + 0.05)
    unknown = cost_of(parse_model("openai:gpt-unknown"), usage)
    assert unknown["cost"] is None and "no price" in unknown["price_note"]


def test_overlap_is_shared_share_of_all_cards():
    assert overlap(["a", "b", "c"], ["b", "c", "d"]) == 50
