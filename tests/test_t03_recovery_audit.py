"""离线复核恢复链与原异常归档，用冻结输入重建双方指纹和独立预期。"""

import json

from reference.category_cohort import calculate_category_reference
from test_t02_postgres_round1 import _expected_values
from test_t03_recovery import BASE, PLAN, _digest, _repair, fixture_path


def test_replay_recovery_from_frozen_inputs():
    packet = json.loads(PLAN.with_name("recovery_observations.json").read_bytes())
    original = json.loads(PLAN.with_name("observations.json").read_bytes())
    failures = {r["id"]: r for r in original["observations"]}
    assert [r["base"] for r in packet["observations"]] == ["Q01", "Q02", "Q21", "Q22"]
    for row in packet["observations"]:
        old, new = row["s1"], row["s2"]
        prior = failures[row["base"]]
        assert prior["quality"]["issues"] == old["quality"]["issues"]
        assert prior["reasons"] == old["actual"]["reasons"]
        assert prior["outcome"] == old["actual"]["outcome"]
        for state in (old, new):
            assert state["quality"]["profile_version"] == "dd02-r0-v2"
            assert state["role"] == "dax_runtime_a"
        base = BASE[row["base"]]
        fixture = json.loads(fixture_path(base["fixture"]).read_bytes())
        data = fixture["input"]
        key = dict(domain_id=old["scope"]["domain_id"], snapshot_id=old["scope"]["snapshot_id"])
        data["context"].update(**key, dimensions=["category"])
        if row["id"] == "R04":
            variant, = [v for v in fixture["variants"] if v["variant_id"] == base["control"]]
            data["context"]["as_of"] = variant["input_overrides"]["context.as_of"]
        for name, items in data["dimensions"].items():
            for pos, item in enumerate(items, 1):
                item.setdefault("source_row_id", f"synthetic:{name}:{pos}")
        for items in [data["orders"], data["refunds"], *data["dimensions"].values()]:
            for item in items:
                item.update(key)
        assert _digest(data) == old["scope"]["snapshot_hash"]
        repaired = _repair(row["id"], data, new["scope"]["snapshot_id"])
        assert _digest(repaired) == new["scope"]["snapshot_hash"]
        oracle = calculate_category_reference(repaired)
        assert _expected_values(oracle, "category") == new["actual"]
