"""开发回放与隔离库对照。绝不在项目运行时替换客户端传来的引用。"""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Event

import pytest
from test_g3_investigation import (  # noqa: F401
    _readback,
    _register,
    _run,
    admin,
    create,
    install_control,
    setup,
)

from dataagentx.agent_dispatch import KNOWLEDGE_POLICY
from dataagentx.evidence_store import canonical, fingerprint
from reference.g3.luna.flows import FLOWS, check_flow, run_flow
from reference.g3.luna.receipts import DimensionRelay, identify_groups
from reference.g3.luna.verify_flows import load

pg = pytest.mark.skipif(
    os.getenv("DAX_G303_TEST") != "1" or os.getenv("PGDATABASE") != "dax_g1_probe_db",
    reason="仅在隔离 PostgreSQL 使用合成调查",
)


def _reply(packet, text):
    return {"call_id": packet["call_id"], "request_hash": packet["request_hash"], "text": text}


class Replay:
    """只对固定的合成调查成对绑定本次新签发的标识，逐轮比对其余请求内容。"""

    def __init__(self, record):
        self.turns = record["turns"]
        self.index = 0
        self.ids = {}

    def _bind(self, old, new):
        if old not in self.ids and new in self.ids.values():
            raise ValueError("重复绑定")
        if self.ids.setdefault(old, new) != new:
            raise ValueError("标识绑定变化")

    def __call__(self, packet, timeout, cancelled):
        row = self.turns[self.index]
        ctx = deepcopy(packet["request"]["context"])
        assert row["cap"] == packet["request"]["output_cap"]
        assert row["policy_hash"] == fingerprint(ctx.pop("policy"))
        original = row["context"]
        # 夹具用新快照 ID 标记每行并重新计算指纹，真实授权仍由本次调查执行。
        for k in (
            "snapshot_id",
            "snapshot_hash",
            "knowledge_snapshot_id",
            "knowledge_snapshot_hash",
            "scope_id",
            "scope_hash",
        ):
            old = original["scope"][k]
            self._bind(old, ctx["scope"][k])
            ctx["scope"][k] = old
        if "knowledge_search" in ctx:
            assert ctx["knowledge_search"]["scope_hash"] == self.ids[original["scope"]["scope_hash"]]
            ctx["knowledge_search"]["scope_hash"] = original["scope"]["scope_hash"]
        for left, right in zip(original["observations"], ctx["observations"], strict=True):
            before, after = left["result"], right["result"]
            self._bind(before["call_id"], after["call_id"])
            for old, new in zip(before["evidence_ids"], after["evidence_ids"], strict=True):
                self._bind(old, new)
            for k in ("call_id", "evidence_ids", "duration_ms"):
                after[k] = before[k]
        assert canonical(original) == canonical(ctx), "业务口径、观察结果或反馈已改变"
        self.index += 1
        text = row["text"]
        if row["source"] != "injected":
            action = json.loads(text)
            if action["action_type"] == "tool":
                args = action["arguments"]
                assert args["scope_hash"] == original["scope"]["scope_hash"]
                args["scope_hash"] = self.ids[args["scope_hash"]]
                if action["tool_name"] == "analysis.run":
                    args["query_evidence_ids"] = [self.ids[k] for k in args["query_evidence_ids"]]
                    action["input_evidence_ids"] = [self.ids[k] for k in action["input_evidence_ids"]]
                text = canonical(action)
        return _reply(packet, text)


@pg
@pytest.mark.parametrize("case", FLOWS)
def test_fresh_database_replay(case, setup, install_control, capsys):  # noqa: F811
    original = load(case)
    replay = Replay(original)
    receipt, objects = run_flow(setup, install_control, case, replay, replay=True)
    capsys.readouterr()  # 复用旧夹具，避免将回放输出计入 G3-03 的固定 32 项。
    assert replay.index == len(replay.turns)
    assert receipt["task_id"] != original["task_id"] and receipt["scope_hash"] != original["scope_hash"]
    assert not set(receipt["refs"]).intersection(original["refs"])
    for k in ("claims", "status", "reason"):
        assert receipt[k] == original[k]
    proof = check_flow(receipt, objects)
    if case != "C03":
        assert proof.pop("knowledge_hash") != original["verification"]["knowledge_hash"]
    assert canonical(proof) == canonical({k: original["verification"][k] for k in proof})
    print("LUNA_REPLAY", canonical(receipt))


def test_replay_rejects_changed_context():
    saved = load("C01")
    row = saved["turns"][0]
    ctx = deepcopy(row["context"])
    ctx["policy"] = KNOWLEDGE_POLICY
    ctx["scope"]["filters"]["region_ids"] = []
    with pytest.raises(AssertionError, match="口径"):
        Replay(saved)({"request": {"context": ctx, "output_cap": 500}}, 1, Event())


def test_group_receipts_do_not_disclose_the_next_step():
    second = load("C01")["turns"][3]["context"]
    raw = deepcopy(second)
    raw["observations"][-1].pop("dimension")
    assert identify_groups(raw) == second
    assert "dimension" not in raw["observations"][-1]
    with pytest.raises(ValueError, match="执行次序"):
        identify_groups(dict(raw, completed_dimensions=["channel"]))
    with pytest.raises(ValueError, match="分组回执"):
        identify_groups(dict(raw, completed_dimensions=raw["scope"]["dimensions"]))


@pg
@pytest.mark.parametrize("fault", ["stale", "reversed", "invalid", "timeout"])
def test_faults_close_without_claims(setup, fault, capsys):  # noqa: F811
    _, runtime, _, _ = setup
    _register(setup)
    saved = load("C01")
    replay = Replay(saved)

    def exchange(packet, timeout, cancelled):
        if fault == "invalid":
            return _reply(packet, "{")
        if fault == "timeout":
            raise TimeoutError
        if fault == "stale":
            return _reply(packet, saved["turns"][0]["text"])
        reply = replay(packet, timeout, cancelled)
        if replay.index == 2:
            action = json.loads(reply["text"])
            action["arguments"]["query_evidence_ids"].reverse()
            action["input_evidence_ids"].reverse()
            reply["text"] = canonical(action)
        return reply

    runtime.provider = DimensionRelay(exchange, version="fault-" + fault)
    _, state, report = _run(setup, dimensions=FLOWS["C01"])
    capsys.readouterr()
    assert state["status"] == "failed" and not report["evidence_refs"] and not report["claims"]
    models = [c for c in state["calls"] if c["kind"] == "model"]
    tools = [c for c in state["calls"] if c["kind"] == "tool"]
    expected = {
        "stale": ("ACTION_DENIED", 1, 2, 0),
        "reversed": ("ACTION_DENIED", 2, 3, 0),
        "invalid": ("MODEL_INVALID_RESPONSE", 3, 2, 2),
        "timeout": ("MODEL_TIMEOUT", 3, 2, 0),
    }
    assert (
        state["reason_code"],
        len(models),
        len(tools),
        report["budget"]["semantic_repairs"],
    ) == expected[fault]
    assert all(c["usage"] == "unknown" for c in models)
    if fault == "timeout":
        assert len({c["logical_operation_id"] for c in models}) == 1
        assert [c["attempt"] for c in models] == [1, 2, 3]
    print("LUNA_STOP", fault, state["reason_code"], canonical(report["budget"]))


@pg
def test_cancel_waiting_for_relay(setup, capsys):  # noqa: F811
    client, runtime, _, payload = setup
    _register(setup)
    entered = Event()

    def exchange(packet, timeout, cancelled):
        entered.set()
        assert cancelled.wait(min(timeout, 5))
        return _reply(packet, '{"action_type":"finish","candidate_claims":[],"limitations":[]}')

    runtime.provider = DimensionRelay(exchange, version="cancel-v1")
    path, task = create(client, payload)
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(runtime.run_once)
        assert entered.wait(5)
        response = client.post(path + "/cancel")
        assert response.status_code == 202 and response.json()["cancel_requested"]
        assert worker.result(timeout=5)
    _, state, report = _readback(setup, path, task)
    capsys.readouterr()
    assert (state["status"], state["reason_code"]) == ("cancelled", "USER_CANCELLED")
    assert [c["name"] for c in state["calls"]] == ["quality.check", "sql.query", "planner"]
    assert not report["claims"] and not report["evidence_refs"]
    assert report["budget"]["usage_reconciliation_status"] == "unknown"
    print("LUNA_STOP", "cancel", state["reason_code"], canonical(report["budget"]))
