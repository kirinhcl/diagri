"""A model trace is read back whole when its texts hold unicode line separators."""

from datetime import datetime

import pytest

from growbridge.agents.trace import RunTrace, TraceFormatError, read_trace

LINE_BREAKING = ["\u2028", "\u2029", "\u0085"]
LOCAL = datetime(2026, 11, 22, 9, 5, 7)


@pytest.mark.parametrize("char", LINE_BREAKING, ids=ascii)
def test_a_trace_holding_a_unicode_line_separator_is_read_back_whole(tmp_path, clock, char):
    text = f"before{char}after"
    trace = RunTrace.open(tmp_path, "task-1", clock, LOCAL)
    trace.begin({"prompt": text})
    trace.end({"code": "run_finished", "detail": text})
    assert char in trace.path.read_text(encoding="utf-8")

    read = read_trace(trace.path)

    assert read.run["prompt"] == text
    assert read.end["detail"] == text


def test_a_torn_last_line_is_reported_by_its_own_number(tmp_path, clock):
    trace = RunTrace.open(tmp_path, "task-1", clock, LOCAL)
    trace.begin({"prompt": "a\u2028b"})
    trace.end({"code": "run_finished"})
    with trace.path.open("a", encoding="utf-8") as handle:
        handle.write('{"kind": "mod')

    with pytest.raises(TraceFormatError, match="^line 3 is not valid JSON") as caught:
        read_trace(trace.path)

    assert caught.value.partial.end["code"] == "run_finished"
