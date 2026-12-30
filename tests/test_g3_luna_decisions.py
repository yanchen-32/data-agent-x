"""验证单步原答归档和分层计分，不在 pytest 中重新调用子代理。"""

import json
from hashlib import sha256

import pytest

from reference.g3.luna.score import HERE, collect, verify


@pytest.fixture
def archive():
    return json.loads((HERE / "decisions.json").read_bytes())


def test_observed_decision_groups_do_not_overwrite_failed_first_answers(archive):
    assert verify(archive) == {
        "首答": {"correct": 10, "total": 12},
        "反馈": {"correct": 0, "total": 1},
        "规则补测": {"correct": 1, "total": 2},
        "维度回执诊断": {"correct": 1, "total": 1},
    }
    rows = {r["id"]: r for r in archive["decisions"]}
    assert {k: r["reason"] for k, r in rows.items() if not r["correct"]} == {
        "L05": "NO_PROGRESS",
        "L10": "ACTION_DENIED",
        "L05R": "NO_PROGRESS",
        "L05B": "NO_PROGRESS",
    }
    assert all(r["usage"] == "unknown" and r["raw_reply"].endswith("\n") for r in rows.values())
    for first in ("L05", "L10"):
        assert rows[first]["request_sha256"] == rows[first + "B"]["request_sha256"]
        assert rows[first]["authorized"] is None
    assert rows["L05R"]["request_sha256"] != rows["L05"]["request_sha256"]
    assert rows["L05C"]["request_sha256"] != rows["L05B"]["request_sha256"]
    assert rows["L05C"]["authorized"] == "analysis.run"
    assert rows["L10B"]["authorized"] == "finish"


def test_omission_or_duplicate_is_not_a_positive_result(archive):
    rows = archive["decisions"]
    rows.pop()
    with pytest.raises(ValueError, match="缺失"):
        verify(archive)
    rows.append(rows[0])
    with pytest.raises(ValueError, match="重复"):
        verify(archive)


def test_reply_changed_even_if_individual_hash_recomputed(archive):
    row = archive["decisions"][0]
    row["raw_reply"] = row["raw_reply"].rstrip()
    row["reply_sha256"] = sha256(row["raw_reply"].encode()).hexdigest()
    with pytest.raises(ValueError, match="指纹不符"):
        verify(archive)


@pytest.mark.parametrize("changes", [{"correct": True}, {"usage": "known"}, {"rules": "v2"}])
def test_claimed_outcome_must_match_replay(archive, changes):
    archive["decisions"][4].update(changes)
    with pytest.raises(ValueError, match="归档不符"):
        verify(archive)


def test_collection_requires_matching_request_and_full_batch(tmp_path):
    with pytest.raises(FileNotFoundError):
        collect(tmp_path)
    (tmp_path / "L01.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="原始请求"):
        collect(tmp_path)
