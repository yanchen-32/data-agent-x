"""离线验证知识包字节及受信 CLI 与目录的分工。"""

import json
import os
from hashlib import sha256
from pathlib import Path
from unittest.mock import Mock

import pytest

from dataagentx import knowledge_import as cli

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/knowledge/manifest.json"


def _write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.fixture
def package(tmp_path):
    manifest = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    body = "合成规则\r\n订单退款按规则核对。\n".encode()
    folder = tmp_path / "rules"
    folder.mkdir()
    (folder / "规则.txt").write_bytes(body)
    manifest["documents"][0].update(path="rules/规则.txt", sha256=sha256(body).hexdigest())
    return _write(tmp_path / "manifest.json", manifest), manifest, body


def test_sample_stage_emits_receipt_and_does_not_review(capsys):
    catalog = Mock()
    catalog.stage.side_effect = lambda snapshot: snapshot.snapshot_hash
    assert cli.main(["stage", str(EXAMPLE)], catalog=catalog) == 0
    catalog.stage.assert_called_once()
    catalog.review.assert_not_called()
    (snapshot,) = catalog.stage.call_args.args
    (doc,) = snapshot.documents
    assert doc.status == "staged" and doc.domain_id == "domain_m02_a"
    assert doc.valid_from == "2026-09-01T00:00:00.000000Z" and doc.valid_to is None
    assert doc.text.encode() == (EXAMPLE.parent / "northwest_channel_refund.md").read_bytes()
    result = capsys.readouterr()
    assert not result.err
    assert json.loads(result.out) == {
        "domain_id": "domain_m02_a",
        "snapshot_id": "rules_m02_a_v1",
        "status": "staged",
        "snapshot_hash": snapshot.snapshot_hash,
    }


def test_nested_utf8_text_preserves_crlf_and_raw_hash(package):
    path, manifest, body = package
    (doc,) = cli.read_manifest(path).documents
    assert doc.text.encode() == body
    (path.parent / manifest["documents"][0]["path"]).write_bytes(body.replace(b"\r\n", b"\n"))
    with pytest.raises(ValueError, match="指纹"):
        cli.read_manifest(path)


@pytest.mark.parametrize(
    "bad",
    [
        {"domain_id": "domain_m02_b"},
        {"source": ""},
        {"document_version": " "},
        {"document_id": "x\x00"},
        {"valid_from": "2026-09-01"},
        {"valid_to": "2026-09-01T00:00:00Z"},
        {"status": "approved"},
        {"sha256": "0" * 64},
        {"sha256": "0"},
        {"path": "rules/规则.pdf"},
        {"path": "../规则.txt"},
        {"path": "/tmp/规则.txt"},
        {"path": "C:\\rules\\规则.txt"},
    ],
)
def test_whole_batch_rejected_before_storage(package, bad, capsys):
    path, manifest, _ = package
    item = manifest["documents"][0]
    manifest["documents"].append({**item, "document_id": "next", **bad})
    catalog = Mock()
    assert cli.main(["stage", str(_write(path, manifest))], catalog=catalog) == 2
    assert not catalog.mock_calls
    result = capsys.readouterr()
    assert not result.out and "校验失败" in result.err and "合成规则" not in result.err


@pytest.mark.parametrize("field", ["sha256", "valid_to", "source", "domain_id"])
def test_required_metadata_may_not_be_inferred(package, field):
    path, manifest, _ = package
    del manifest["documents"][0][field]
    with pytest.raises(ValueError):
        cli.read_manifest(_write(path, manifest))


@pytest.mark.parametrize(
    "bad",
    [
        {"documents": []},
        {"documents": None},
        {"snapshot_id": ""},
        {"status": "approved"},
    ],
)
def test_strict_manifest_shape(package, bad):
    path, manifest, _ = package
    with pytest.raises(ValueError):
        cli.read_manifest(_write(path, manifest | bad))


def test_no_repeated_json_fields_or_duplicate_documents(package):
    path, manifest, _ = package
    raw = path.read_text(encoding="utf-8")
    path.write_text(raw.replace('"source":', '"source":"先前值","source":'), encoding="utf-8")
    with pytest.raises(ValueError, match="重复"):
        cli.read_manifest(path)
    manifest["documents"] *= 2
    with pytest.raises(ValueError, match="重复"):
        cli.read_manifest(_write(path, manifest))


@pytest.mark.parametrize("body", [b"\xff\xfe", b"a\x00b", b" \r\n"])
def test_binary_or_blank_body_rejected_even_if_digest_matches(package, body):
    path, manifest, _ = package
    doc = manifest["documents"][0]
    (path.parent / doc["path"]).write_bytes(body)
    doc["sha256"] = sha256(body).hexdigest()
    with pytest.raises(ValueError):
        cli.read_manifest(_write(path, manifest))


def test_symlinks_and_nonregular_files_are_rejected(package):
    path, manifest, _ = package
    folder = path.parent
    (folder / "file.txt").symlink_to("rules/规则.txt")
    (folder / "linked").symlink_to("rules", target_is_directory=True)
    (folder / "via.json").symlink_to(path)
    os.mkfifo(folder / "pipe.txt")
    with pytest.raises(ValueError):
        cli.read_manifest(folder / "via.json")
    for ref in ("file.txt", "linked/规则.txt", "pipe.txt"):
        manifest["documents"][0]["path"] = ref
        with pytest.raises(ValueError):
            cli.read_manifest(_write(path, manifest))


def test_size_limits_include_entire_batch(package, monkeypatch):
    path, manifest, body = package
    item = manifest["documents"][0]
    manifest["documents"].append({**item, "document_id": "second"})
    _write(path, manifest)
    for field, exact in [
        ("MAX_MANIFEST_BYTES", path.stat().st_size),
        ("MAX_DOCUMENTS", 2),
        ("MAX_DOCUMENT_BYTES", len(body)),
        ("MAX_BATCH_BYTES", 2 * len(body)),
    ]:
        monkeypatch.setattr(cli, field, exact - 1)
        with pytest.raises(ValueError):
            cli.read_manifest(path)
        monkeypatch.setattr(cli, field, exact)
        assert len(cli.read_manifest(path).documents) == 2


@pytest.mark.parametrize(("action", "status"), [("approve", "approved"), ("quarantine", "quarantined")])
def test_review_uses_explicit_staged_identity_only(action, status, capsys):
    args = [action, "--domain-id", "a", "--snapshot-id", "s", "--staged-hash"]
    catalog = Mock()
    assert cli.main([*args, "bad"], catalog=catalog) == 2
    assert not catalog.mock_calls
    capsys.readouterr()
    catalog.review.return_value = "b" * 64
    assert cli.main([*args, "a" * 64], catalog=catalog) == 0
    catalog.review.assert_called_once_with(
        domain_id="a", snapshot_id="s", staged_hash="a" * 64, status=status
    )
    catalog.stage.assert_not_called()
    assert json.loads(capsys.readouterr().out) == {
        "domain_id": "a",
        "snapshot_id": "s",
        "status": status,
        "snapshot_hash": "b" * 64,
    }


def test_command_errors_never_echo_driver_or_argument_details(capsys):
    catalog = Mock()
    catalog.stage.side_effect = ConnectionError("私密占位与原始文档")
    assert cli.main(["stage", str(EXAMPLE)], catalog=catalog) == 1
    with pytest.raises(SystemExit) as error:
        cli.main(["approve", "--未注册参数", "私密占位"], catalog=catalog)
    assert error.value.code == 2
    output = capsys.readouterr()
    assert not output.out and output.err and "私密占位" not in output.err
