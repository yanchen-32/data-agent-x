"""开发集审查的正反对照不增加业务样本分母。"""

import csv
from io import StringIO

import pytest

from reference.t05_audit import REVIEW, historical, relation, review

ORIGINAL = ({"a": (4, 2), "b": (2, 0)}, {"a": (2, 1), "c": (4, 3)})


@pytest.mark.parametrize("candidate,expected", [
    (({"y": (2, 0), "x": (4, 2)}, {"z": (4, 3), "x": (2, 1)}), "同向同计数"),
    (({"x": (8, 4), "y": (4, 0)}, {"x": (4, 2), "z": (8, 6)}), "同向整体等比"),
    (({"x": (8, 4), "y": (4, 0)}, {"x": (6, 3), "z": (12, 9)}), "同向逐窗等比"),
    (({"x": (6, 3), "z": (12, 9)}, {"x": (8, 4), "y": (4, 0)}), "反转逐窗等比"),
    (ORIGINAL[::-1], "反转同计数"),
    # 两窗分别包含同样的计数，但共享组变了。
    ((ORIGINAL[0], {"b": (2, 1), "c": (4, 3)}), None),
    ((ORIGINAL[0], {"a": (2, 1), "c": (4, 2)}), None),
])
def test_derived_shapes(candidate, expected):
    assert relation(ORIGINAL, candidate) == expected


def test_review_matches_sources_and_does_not_promote_cases():
    content = review()
    assert REVIEW.read_text(encoding="utf-8") == content
    rows = list(csv.DictReader(StringIO(content)))
    assert [r["case_id"] for r in rows] == [f"T05-{i:02}" for i in range(1, 31)]
    assert len(historical()) == 9
    assert {r["正式资格"] for r in rows} == {"仅开发，正式不计"}
    assert {r["数值派生筛查"] for r in rows} == {"未命中"}
