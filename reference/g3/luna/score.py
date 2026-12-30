"""G3-04b 单步观测复核。只重放本批原始中转字节，不调用模型或执行工具。"""

import argparse
import json
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from dataagentx.agent_policy import PlanFailure, authorize_action
from dataagentx.evidence_store import canonical, fingerprint

from .adapter import LunaRelay
from .cases import cases
from .receipts import DimensionRelay

HERE = Path(__file__).resolve().parent
CASES_HASH = "a069f8a3d418df195b5b1c2d97b883f292921790d1a2387c2f6a7a6154710ef2"
RULES = {
    "v1": "a494b865d77c84d8ef92d63dd3fe538d58a1fdbd0ba35e67ecb40cc4e389bf8a",
    "v2": "e7561eca085c413fdfe5fbd17e2548f7d780a3be57ddd0400af19bf9ca9096ba",
}
# 直接从原始请求和答复文件独立计算。每个 ID 依次绑定请求字节、原答字节的 SHA-256。
BATCH_HASH = "57bcaa895dcea948a8abcf0d42e6bd37ef0c6efeed88c93315200de40dc5d1c8"
GROUPS = {
    "首答": [f"L{i:02}" for i in range(1, 13)],
    "反馈": ["L05R"],
    "规则补测": ["L05B", "L10B"],
    "维度回执诊断": ["L05C"],
}


def _decision(sample, key, read):
    policy = sample["policy"]
    context = sample["context"]
    if key == "L05R":
        context = dict(context, turn=context["turn"] + 1, feedback="NO_PROGRESS")
    version = "v2" if key.endswith(("B", "C")) else "v1"

    def exchange(packet, *_):
        # 只有回放会话 ID 由本地生成，不能作为供应商回执。
        return {"call_id": packet["call_id"], "request_hash": packet["request_hash"], "text": text}

    relay = DimensionRelay if key == "L05C" else LunaRelay
    provider = relay(exchange, version=version)
    request = provider.prepare_request(context, 500)
    text = read(key, request)
    handle = provider.begin(request, str(uuid4()))
    reply = provider.normalize_response(provider.await_result(handle, timeout=5))
    if reply.text != text or reply.usage is not None:
        raise ValueError(f"{key} 原文或用量状态被修改")

    # 单独记录模型提议及服务端裁决。提议不合规时仍保留原答，不用预期替换。
    action = json.loads(text)
    proposed = action.get("tool_name", action.get("action_type"))
    try:
        authorized = authorize_action(reply.text, **policy).name
        rejection = None
    except PlanFailure as exc:
        authorized, rejection = None, str(exc)
    return {
        "id": key,
        "title": sample["title"],
        "rules": version,
        "request_sha256": sha256(request.encode()).hexdigest(),
        "relay_request_hash": fingerprint(request),
        "reply_sha256": sha256(text.encode()).hexdigest(),
        "raw_reply": text,
        "usage": "unknown",
        "expected": policy["expected"],
        "proposed": proposed,
        "authorized": authorized,
        "reason": rejection,
        "correct": proposed == authorized == policy["expected"],
    }


def _score(read):
    if sha256((HERE / "cases.py").read_bytes()).hexdigest() != CASES_HASH:
        raise ValueError("场景或预登记判据已变更")
    samples = {r["id"]: r for r in cases()}
    rows, summary = [], {}
    for name, keys in GROUPS.items():
        group = [_decision(samples[k[:3]], k, read) for k in keys]
        summary[name] = {"correct": sum(r["correct"] for r in group), "total": len(keys)}
        rows.extend(group)
    digests = {r["id"]: [r["request_sha256"], r["reply_sha256"]] for r in rows}
    if fingerprint(digests) != BATCH_HASH:
        raise ValueError("本批中转请求或原答指纹不符")
    return {
        "model": "gpt-6-luna",
        "method": "子代理单步原答，内存 HTTP 中转重放，未执行工具",
        "cases_sha256": CASES_HASH,
        "rules_sha256": RULES,
        "batch_sha256": BATCH_HASH,
        "summary": summary,
        "decisions": rows,
    }


def collect(directory):
    """从本批中转文件复采。要求全部请求与原始答复同时存在。"""

    def read(key, request):
        if (directory / f"{key}.json").read_bytes() != request.encode():
            raise ValueError(f"{key} 原始请求与登记输入不一致")
        return (directory / f"{key}.out").read_bytes().decode("utf-8")

    return _score(read)


def verify(archive):
    rows = archive["decisions"]
    if [r["id"] for r in rows] != [k for group in GROUPS.values() for k in group]:
        raise ValueError("中转案例缺失、重复或次序不符")
    replies = {r["id"]: r["raw_reply"] for r in rows}
    report = _score(lambda key, _: replies[key])
    if canonical(report) != canonical(archive):
        raise ValueError("离线复核与归档不符")
    return report["summary"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--capture", type=Path, help="存放原始 <ID>.json 和 <ID>.out 的目录")
    parser.add_argument("--output", type=Path, help="复采后独占创建的新文件")
    args = parser.parse_args()
    if bool(args.capture) != bool(args.output):
        parser.error("复采时须同时指定 --capture 和 --output")
    if args.capture:
        archive = collect(args.capture)
        with args.output.open("x", encoding="utf-8") as dest:
            json.dump(archive, dest, ensure_ascii=False, indent=2)
            dest.write("\n")
    else:
        archive = json.loads((HERE / "decisions.json").read_bytes())
    summary = verify(archive)
    print(
        "归档核对一致。正确决策数",
        "，".join(f"{name} {row['correct']}/{row['total']}" for name, row in summary.items()),
    )


if __name__ == "__main__":
    main()
