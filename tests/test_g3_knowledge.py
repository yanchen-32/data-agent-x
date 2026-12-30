"""G3 离线检索。只用合成规则，独立核对授权、排序和引文。"""

from dataclasses import FrozenInstanceError, replace
from functools import partial
from math import log

import pytest
from test_scope_query_spec import (  # noqa: F401
    assert_error,
    context,
    freeze,
    scope_request,
)

from dataagentx.http_contract import validate
from dataagentx.knowledge import KnowledgeDocument, KnowledgeSnapshot

RULE = KnowledgeDocument(
    "sample",
    "refund",
    "v1",
    "rules/refund.md",
    "2026-09-01T00:00:00Z",
    None,
    "approved",
    "超期退款规则 Refund Policy",
)


@pytest.fixture
def bind(context, scope_request):  # noqa: F811
    def authorize(snapshot, **overrides):
        access = replace(
            context.snapshots[0],
            knowledge_snapshot_id=snapshot.snapshot_id,
            knowledge_snapshot_hash=snapshot.snapshot_hash,
        )
        auth = replace(context, snapshots=(replace(access, **overrides),))
        return {"scope": freeze(scope_request, auth), "authorization": auth}

    return authorize


def test_manifest_is_immutable_order_independent_and_binds_revision_and_text():
    first = replace(RULE, document_id="a")
    docs = [RULE, first]
    snapshot = KnowledgeSnapshot("rules", docs)
    docs.clear()
    assert snapshot.documents == (first, RULE)
    assert (
        snapshot.snapshot_hash
        == KnowledgeSnapshot("rules", iter([first, RULE])).snapshot_hash
    )
    with pytest.raises(FrozenInstanceError):
        snapshot.documents = ()
    with pytest.raises(FrozenInstanceError):
        first.text = "改写"
    for changed in (
        RULE,
        replace(RULE, document_version="v2"),
        replace(RULE, text="改版"),
    ):
        with pytest.raises(ValueError):
            KnowledgeSnapshot("rules", [RULE, changed])
        if changed != RULE:
            assert (
                KnowledgeSnapshot("rules", [first, changed]).snapshot_hash
                != snapshot.snapshot_hash
            )


@pytest.mark.parametrize(
    "bad",
    [
        {"document_version": " "},
        {"source": ""},
        {"status": "invalid"},
        {"valid_from": "2026-09-23"},
        {"valid_to": "2026-09-01T08:00:00+08:00"},
    ],
)
def test_invalid_rule_metadata_rejected(bad):
    with pytest.raises(ValueError):
        KnowledgeSnapshot("rules", [replace(RULE, **bad)])


@pytest.mark.parametrize(
    "excluded",
    [
        {"domain_id": "other", "document_id": "refund"},
        {"status": "staged"},
        {"valid_to": "2026-09-23T08:00:00+08:00"},
        {"valid_from": "2026-09-23T00:00:00.000001Z"},
    ],
)
def test_ineligible_chunks_do_not_change_idf_or_ranking(bind, excluded):
    visible = [RULE, replace(RULE, document_id="late", text="超期退款 超期退款")]
    hidden = replace(RULE, document_id="hidden", text="退款 " * 400 + "禁用词")
    baseline = KnowledgeSnapshot("one", visible)
    extended = KnowledgeSnapshot("two", [*visible, replace(hidden, **excluded)])
    actual = extended.search("退款", **bind(extended))
    expected = baseline.search("退款", **bind(baseline))
    assert [h.payload()["document_id"] for h in actual] == ["late", "refund"]
    assert actual[0].score > actual[1].score > 0
    assert [h.score for h in actual] == [h.score for h in expected]
    assert extended.search("禁用词", **bind(extended)) == ()


def test_bm25_score_includes_nonmatching_chunk_in_average_length(bind):
    matched = replace(RULE, text="refund refund policy")
    other = replace(RULE, document_id="other", text="shipping")
    snapshot = KnowledgeSnapshot("rules", [matched, other])
    (hit,) = snapshot.search("refund", **bind(snapshot))
    # 两片长度 3 和 1，均长 2。仅一片命中两次，IDF 为 ln(2)，长度归一项为 1.65。
    assert hit.score == pytest.approx(log(2) * 4.4 / 3.65, rel=1e-14)


def test_exactly_800_characters_does_not_repeat_last_100(bind):
    text = "甲" * 798 + "退款"
    snapshot = KnowledgeSnapshot("rules", [replace(RULE, text=text)])
    (hit,) = snapshot.search("退款", **bind(snapshot))
    assert hit.payload()["position"] == "0:800" and hit.payload()["quote"] == text


def test_character_offsets_and_overlap_preserve_verbatim_citations(bind):
    text = "甲" * 750 + "退款" + "乙" * 150
    rule = replace(RULE, valid_from="2026-09-23T08:00:00+08:00", text=text)
    snapshot = KnowledgeSnapshot("rules", [rule])
    hits = snapshot.search("退款", **bind(snapshot))
    assert isinstance(hits, tuple) and len(hits) == len({h.chunk_id for h in hits}) == 2
    by_position = {h.payload()["position"]: h for h in hits}
    for start, end in [(0, 800), (700, len(text))]:
        position = f"{start}:{end}"
        hit = by_position[position]
        assert hit.source == RULE.source
        assert validate("KnowledgePayload", hit.payload()) == {
            "document_id": "refund",
            "document_version": "v1",
            "position": position,
            "quote": text[start:end],
            "valid_from": "2026-09-23T00:00:00.000000Z",
            "valid_to": None,
        }


def test_chinese_bigrams_and_english_words(bind):
    other = replace(RULE, document_id="other", text="退货付款 refunded")
    snapshot = KnowledgeSnapshot("rules", [RULE, other])
    access = bind(snapshot)
    for query in ("期退", "REFUND!", "Ｒｅｆｕｎｄ"):
        (hit,) = snapshot.search(query, **access)
        assert hit.payload()["document_id"] == "refund"
    assert snapshot.search("运费", **access) == ()
    assert snapshot.search("退", **access) == ()
    assert snapshot.search("x" * 4096, **access) == ()


def test_ties_and_top_k_have_stable_prefix(bind):
    snapshot = KnowledgeSnapshot(
        "rules", (replace(RULE, document_id=i) for i in "fcebad")
    )
    access = bind(snapshot)
    hits = snapshot.search("退款", **access)
    assert [h.payload()["document_id"] for h in hits] == list("abcde")
    assert snapshot.search("退款", top_k=1, **access) == hits[:1]


def test_recheck_authority_and_both_knowledge_bindings_before_search(bind):
    snapshot = KnowledgeSnapshot("rules", [RULE])
    access = bind(snapshot)
    auth = access["authorization"]
    for invalid in (
        replace(auth, auth_version=2),
        replace(auth, principal_id="other"),
        replace(auth, snapshots=()),
    ):
        assert_error(
            partial(
                snapshot.search, "退款", scope=access["scope"], authorization=invalid
            ),
            403,
        )
    for changes in (
        {"knowledge_snapshot_id": "other"},
        {"knowledge_snapshot_hash": "0" * 64},
    ):
        assert_error(partial(snapshot.search, "退款", **bind(snapshot, **changes)), 403)


@pytest.mark.parametrize(
    "query,limit",
    [
        ("", 5),
        (" \t", 5),
        (None, 5),
        ("a" * 4097, 5),
        ("退款", 0),
        ("退款", 6),
        ("退款", True),
        ("退款", 1.0),
    ],
)
def test_search_request_bounds(bind, query, limit):
    snapshot = KnowledgeSnapshot("rules", [RULE])
    access = bind(snapshot)
    assert_error(lambda: snapshot.search(query, top_k=limit, **access), 400)
