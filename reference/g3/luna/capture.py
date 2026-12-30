"""显式运行的人工中转实验。仅接收隔离测试脚本提供的合成调查，默认回归不等待文件。"""

import json
import os
from pathlib import Path
from time import monotonic

import pytest
from test_g3_investigation import admin, install_control, setup  # noqa: F401

from dataagentx.evidence_store import canonical, fingerprint
from reference.g3.luna.flows import FLOWS, check_flow, run_flow


def _publish(path, text):
    temp = path.with_suffix(".tmp")
    with temp.open("x", encoding="utf-8") as stream:
        stream.write(text)
    temp.rename(path)


class Mailbox:
    """每个任务独用新目录。接收端只需给相应的 request 文件原子放入同名 answer。"""

    def __init__(self, directory, inject):
        self.directory = directory
        self.inject = inject
        self.rows = []

    def __call__(self, packet, timeout, cancelled):
        deadline = monotonic() + timeout
        request = packet["request"]
        turn = request["context"]["turn"]
        if turn != len(self.rows) + 1 or fingerprint(canonical(request)) != packet["request_hash"]:
            raise ValueError("中转请求不连续或内容不符")
        injection = self.inject and turn == 1
        if injection:
            text = "{"
        else:
            path = self.directory / f"{turn:02}-{packet['call_id']}-{packet['request_hash']}.request"
            reply = path.with_suffix(".answer")
            if reply.exists():
                raise ValueError("答复先于请求")
            _publish(path, canonical(request))
            while not reply.is_file():
                left = deadline - monotonic()
                if left <= 0:
                    raise TimeoutError
                if cancelled.wait(min(0.05, left)):
                    raise InterruptedError
            text = reply.read_bytes().decode("utf-8")
        echo = {k: packet[k] for k in ("call_id", "request_hash")}
        # 只存合成业务上下文。固定策略可从源代码复原，不归档会话或私有指令。
        context = request["context"].copy()
        policy = context.pop("policy")
        self.rows.append(
            dict(
                **echo,
                context=context,
                policy_hash=fingerprint(policy),
                cap=request["output_cap"],
                source="injected" if injection else "gpt-6-luna",
                text=text,
                reply_hash=fingerprint(text),
            )
        )
        return dict(**echo, text=text)


@pytest.mark.parametrize("case", FLOWS)
def test_capture(setup, install_control, case):  # noqa: F811
    assert os.getenv("DAX_G303_TEST") == "1" and os.getenv("PGDATABASE") == "dax_g1_probe_db"
    folder = Path(os.environ["DAX_LUNA_DIR"]) / case
    folder.mkdir(mode=0o700)
    box = Mailbox(folder, inject=case == "C02")
    data = {}
    try:
        receipt, objects = run_flow(setup, install_control, case, box, replay=False)
        data.update(receipt)
        data["verification"] = check_flow(receipt, objects)
        assert len(box.rows) == receipt["budget"]["model_calls_sent"]
    finally:
        _publish(
            folder / "result.json",
            json.dumps(dict(data, turns=box.rows), ensure_ascii=False, indent=2) + "\n",
        )
