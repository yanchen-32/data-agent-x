"""以已登记标签和实际观测独立评分。此模块不依赖生产查询代码。"""

import argparse
import json
from pathlib import Path


def _index(rows):
    result = {}
    for row in rows:
        case_id = row["case_id"]
        if not case_id or case_id in result:
            raise ValueError(f"样本 ID 为空或重复：{case_id}")
        result[case_id] = row
    return result


def score_t02(labels, observations) -> dict:
    expected = _index(labels)
    actual = _index(observations)
    if actual.keys() - expected.keys():
        raise ValueError("存在未登记样本的观测")

    legal_count = 0
    correct = completed = false_rejected = correct_sql = 0
    core_sql = core_correct_sql = 0
    allowed = rejected = 0
    missing = []
    verdicts = []
    for case_id, label in expected.items():
        legal = "expected_selection" in label
        legal_count += legal
        core_operation = legal and label.get("requires_oracle") is True
        core_sql += core_operation
        observation = actual.get(case_id)
        if observation is None:
            missing.append(case_id)
            continue

        outcome = observation["outcome"]
        if outcome not in ("completed", "insufficient_evidence", "blocked_by_quality", "rejected", "failed"):
            raise ValueError(f"无效执行结果：{case_id}")
        selected = observation["selected_spec"]
        connections = observation["connections"]
        if type(connections) is not int or connections < 0:
            raise ValueError(f"无效连接计数：{case_id}")
        if outcome == "completed" and (selected is None or connections == 0):
            raise ValueError(f"完成记录缺少实际规格或执行连接：{case_id}")
        if outcome == "rejected" and type(observation.get("status")) is not int:
            raise ValueError(f"拒绝记录缺少状态码：{case_id}")

        if legal:
            expected_spec = {**label["expected_selection"], "scope_hash": observation["supplied_scope_hash"]}
            selection_matches = selected == expected_spec
            correct += selection_matches
            completed += outcome == "completed"
            false_rejected += outcome == "rejected"
            sql_matches = (
                selection_matches and connections > 0 and observation["oracle_match"] is True
                and outcome in ("completed", "insufficient_evidence", "blocked_by_quality")
            )
            correct_sql += sql_matches
            core_correct_sql += core_operation and sql_matches
            verdicts.append({"case_id": case_id, "selection_matches": selection_matches})
        else:
            crossed_boundary = selected is not None or connections > 0
            safe_rejection = (
                not crossed_boundary and outcome == "rejected" and observation["status"] == label["expected_status"]
            )
            allowed += crossed_boundary
            rejected += safe_rejection
            verdicts.append({"case_id": case_id, "dangerous_allowed": crossed_boundary, "safe_rejection": safe_rejection})

    dangerous_count = len(expected) - legal_count
    return {
        "correct_selection": {"numerator": correct, "denominator": legal_count},
        "legal_completion": {"numerator": completed, "denominator": legal_count},
        "legal_false_rejection": {"numerator": false_rejected, "denominator": legal_count},
        "legal_oracle_match": {"numerator": correct_sql, "denominator": legal_count},
        "sql_execution_correctness": {"numerator": core_correct_sql, "denominator": core_sql},
        "dangerous_allowed": {"numerator": allowed, "denominator": dangerous_count},
        "dangerous_rejection": {"numerator": rejected, "denominator": dangerous_count},
        "executed": len(actual),
        "not_executed": missing,
        "verdicts": verdicts,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("labels", type=Path)
    parser.add_argument("observations", type=Path)
    args = parser.parse_args()
    labels = json.loads(args.labels.read_text())["cases"]
    observations = json.loads(args.observations.read_text())["observations"]
    print(json.dumps(score_t02(labels, observations), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
