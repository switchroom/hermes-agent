"""A prepared summary is judged against the original messages it replaces, not their pruned stubs.

Compaction plans its window on a copy whose old tool results are already one-line stubs. In a chat made of
large tool results that copy can be smaller than a good summary, while the commit check measures the
originals. The splice must use the same measure, or the user waits for a second summary of the same window.
"""
from __future__ import annotations

import threading
from unittest.mock import patch

import pytest

from agent.compaction.context_compressor import COMPRESSED_SUMMARY_METADATA_KEY
from agent.compaction.modes import prepared as pc
from tests.agent.test_prepared_compaction import _grow
from tests.agent.test_prepared_compaction_would_grow import _agent
from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle


def _tool_chat(rounds: int, size: int) -> list[dict]:
    msgs: list[dict] = [{"role": "user", "content": "start"}]
    for i in range(rounds):
        call = {"id": f"c{i}", "type": "function", "function": {"name": "terminal", "arguments": '{"command": "ls"}'}}
        msgs.append({"role": "assistant", "content": "", "tool_calls": [call]})
        msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": f"out{i} " + "z" * size})
    return msgs


@pytest.mark.parametrize(("summary_chars", "spliced"), [(12_000, True), (400_000, False)])
def test_prepared_summary_is_measured_against_the_original_tool_results(tmp_path, summary_chars, spliced):
    db = storage_handle(tmp_path)
    seed_session(db, "S-ORIG", "test")
    agent = _agent(db, "S-ORIG")
    cc = agent.context_compressor
    def summarise(turns, focus_topic=None, **_):
        if threading.current_thread().name == "compaction-prepare":
            return cc._with_summary_prefix("PREPARED " + "w" * summary_chars)
        return cc._with_summary_prefix("INLINE summary.")

    cc._generate_summary = summarise
    events = []
    msgs = _tool_chat(20, 4_000)
    with patch.object(pc, "_record", side_effect=lambda event, **dims: events.append((event, dims.get("reason")))):
        thread = pc.maybe_prepare(agent, msgs, origin="tool-batch")
        assert thread is not None
        thread.join(5.0)
        entry = cc.prepared_compaction._entry
        assert entry is not None
        grown = _grow(msgs, 4)
        plan, pruned, start, _end = cc._plan_compaction_window(grown)
        assert pruned, "the scenario needs old tool results cut to stubs"
        if spliced:  # the summary is larger than the stubs and smaller than the originals
            assert pc._no_shrink(entry, plan, start) is not None
            assert pc._no_shrink(entry, grown, start) is None
        compressed, _ = agent._compress_context(grown, "sys", approx_tokens=21_000, task_id="S-ORIG")

    summaries = [m["content"] for m in compressed if m.get(COMPRESSED_SUMMARY_METADATA_KEY)]
    assert len(summaries) == 1
    assert ("PREPARED" in summaries[0]) is spliced
    assert (("discarded", "would_grow") in events) is not spliced
    assert cc._ineffective_compression_count == 0
