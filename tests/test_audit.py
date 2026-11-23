import json

from core.audit import GENESIS, AuditLog, _hash


def _lines(path):
    return path.read_text(encoding="utf-8").splitlines()


def _write_lines(path, lines):
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _populate(path, n=3):
    log = AuditLog(path)
    recs = [
        log.record("run-1", "triage", "tool_call", tool="search", input={"q": i}, output=i)
        for i in range(n)
    ]
    return log, recs


def test_hashes_chain_correctly(tmp_path):
    _, recs = _populate(tmp_path / "audit.jsonl")
    assert [r["seq"] for r in recs] == [1, 2, 3]
    assert recs[0]["prev_hash"] == GENESIS
    for prev, cur in zip(recs, recs[1:]):
        assert cur["prev_hash"] == prev["hash"]
    for r in recs:
        assert r["hash"] == _hash(r)
        assert len(r["hash"]) == 64


def test_written_records_match_returned_records(tmp_path):
    path = tmp_path / "audit.jsonl"
    _, recs = _populate(path)
    assert [json.loads(line) for line in _lines(path)] == recs


def test_verify_passes_on_clean_log(tmp_path):
    log, _ = _populate(tmp_path / "audit.jsonl")
    assert log.verify() == (True, None)


def test_verify_passes_on_missing_file(tmp_path):
    assert AuditLog(tmp_path / "none.jsonl").verify() == (True, None)


def test_chain_resumes_across_instances(tmp_path):
    path = tmp_path / "audit.jsonl"
    _, recs = _populate(path, n=2)
    rec = AuditLog(path).record("run-1", "triage", "done")
    assert rec["seq"] == 3
    assert rec["prev_hash"] == recs[-1]["hash"]
    assert AuditLog(path).verify() == (True, None)


def test_editing_record_2_fails_at_seq_2(tmp_path):
    path = tmp_path / "audit.jsonl"
    log, _ = _populate(path)
    lines = _lines(path)
    rec = json.loads(lines[1])
    rec["output"] = "tampered"
    lines[1] = json.dumps(rec, sort_keys=True, separators=(",", ":"))
    _write_lines(path, lines)
    assert log.verify() == (False, 2)


def test_deleting_a_line_fails(tmp_path):
    path = tmp_path / "audit.jsonl"
    log, _ = _populate(path)
    lines = _lines(path)
    del lines[1]
    _write_lines(path, lines)
    assert log.verify() == (False, 2)


def test_replay_returns_only_that_run_in_order(tmp_path):
    log = AuditLog(tmp_path / "audit.jsonl")
    log.record("run-A", "triage", "start")
    log.record("run-B", "billing", "start")
    log.record("run-A", "triage", "tool_call", tool="search")
    log.record("run-B", "billing", "end")
    log.record("run-A", "triage", "end", decision="approve", actor="human")

    replay = log.replay("run-A")
    assert [r["event"] for r in replay] == ["start", "tool_call", "end"]
    assert [r["seq"] for r in replay] == [1, 3, 5]
    assert all(r["run_id"] == "run-A" for r in replay)
    assert log.replay("run-missing") == []
