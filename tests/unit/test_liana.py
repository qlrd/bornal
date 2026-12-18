import os

import pytest

from bornal import daemon
from bornal.daemon import CompilerError
from bornal.plugins import liana
from bornal.plugins.liana import LianaClient, LianaCompiler

SOCKET = "/tmp/l/regtest/lianad_rpc"


def test_register():
    registred = daemon.registry()
    assert "liana" in registred
    assert isinstance(registred["liana"], LianaCompiler)
    assert daemon.build_flag_for("liana") == "--build-liana"


def test_cargo_build_locked_release_bin(paths, spy_build, liana_compiler):
    paths.ensure()
    out = liana_compiler.ensure(paths, revision="16.0")
    assert out == os.path.join(paths.binaries_dir, "lianad")
    assert os.path.exists(out)
    clone = next(c for c in spy_build if c[:2] == ["git", "clone"])
    assert "v16.0" in clone
    assert "https://github.com/wizardsardine/liana" in clone
    assert [
        "cargo",
        "build",
        "--locked",
        "--release",
        "--bin",
        "lianad",
    ] in spy_build.calls


def test_is_latest(paths, spy_build, liana_compiler):
    paths.ensure()
    liana_compiler.ensure(paths)
    clone = next(c for c in spy_build if c[:2] == ["git", "clone"])
    assert "v16.0" in clone
    assert liana_compiler.read_build_meta(paths) == {"revision": "latest"}


def test_skip_rebuild(paths, spy_build, liana_compiler):
    paths.ensure()
    liana_compiler.ensure(paths, revision="16.0")
    built = len(spy_build.calls)
    liana_compiler.ensure(paths, revision="16.0")
    assert len(spy_build.calls) == built


def test_rebuild_other_revision(paths, spy_build, liana_compiler):
    paths.ensure()
    liana_compiler.ensure(paths, revision="16.0")
    built = len(spy_build.calls)
    liana_compiler.ensure(paths, revision="15.0")
    assert len(spy_build.calls) > built
    assert liana_compiler.read_build_meta(paths) == {"revision": "15.0"}


def test_cache_prefered(paths, spy_build, liana_compiler, monkeypatch):
    paths.ensure()
    liana_compiler.ensure(paths)

    def never_called(self):
        raise AssertionError("PATH lookup must not shadow the cache")

    monkeypatch.setattr(LianaCompiler, "on_path", never_called)
    liana_compiler.ensure(paths)


def test_from_path(paths, liana_compiler, monkeypatch, tmp_path):
    fake = tmp_path / "lianad"
    fake.write_text("#!/bin/sh\n")
    monkeypatch.setattr(LianaCompiler, "on_path", lambda self: str(fake))
    out = liana_compiler.ensure(paths)
    assert os.path.exists(out)
    assert liana_compiler.read_build_meta(paths) == {"revision": "path"}


def test_parse_revision():
    assert liana.parse_revision("16.0") == (16, 0)
    assert liana.parse_revision("v5.0") == (5, 0)
    assert liana.parse_revision("master") is None
    assert liana.parse_revision("v16.0rc1") is None


def test_refuse_older_than_v5(paths, spy_build, liana_compiler):
    paths.ensure()
    with pytest.raises(SystemExit):
        liana_compiler.ensure(paths, revision="4.0")
    assert not any(c[:2] == ["git", "clone"] for c in spy_build)
    assert not os.path.exists(liana_compiler.dest(paths))


def test_check_revision(liana_compiler):
    liana_compiler.check_revision("5.0")
    liana_compiler.check_revision("master")  # not a release: unchecked
    with pytest.raises(CompilerError, match=r"liana >= 5.0 is required"):
        liana_compiler.check_revision("4.0")


def test_export_liana_path(paths):
    env = daemon.get("liana").env(paths)
    assert env["LIANA_PATH"] == paths.binaries_dir
    assert env["LIANAD"] == os.path.join(paths.binaries_dir, "lianad")


def test_client(spy_liana_rpc):
    client = LianaClient(SOCKET)
    assert client.name == "liana"
    assert client.url == "unix://%s" % SOCKET
    assert client.is_up()
    assert spy_liana_rpc.calls == ["getinfo"]
    assert spy_liana_rpc.paths == [SOCKET]
    spy_liana_rpc.down = True
    assert not client.is_up()


def test_client_helpers(spy_liana_rpc):
    client = LianaClient(SOCKET)
    outpoint = "%s:0" % ("11" * 32)
    assert client.get_info()["network"] == "regtest"
    assert client.get_new_address()["address"] == "bcrt1qliana"
    assert client.list_addresses() == {"addresses": []}
    assert client.list_coins() == {"coins": []}
    assert client.create_spend({"bcrt1qdest": 10_000}, [outpoint], 2) == {
        "psbt": "cHNidP8=",
        "warnings": [],
    }
    assert client.update_spend("cHNidP8=") == {}
    assert client.list_spend_txs() == {"spend_txs": []}
    assert client.del_spend_tx("11" * 32) == {}
    assert client.broadcast_spend("11" * 32) == {}
    assert client.rbf_psbt("11" * 32, False)["psbt"] == "cHNidP8="
    assert client.start_rescan(1_700_000_000) == {}
    assert client.list_confirmed(0, 1_700_000_000, 10) == {"transactions": []}
    assert client.list_transactions(["11" * 32]) == {"transactions": []}
    assert client.create_recovery("bcrt1qdest", 2)["psbt"] == "cHNidP8="
    assert client.stop() == {}
    assert [p["params"] for p in spy_liana_rpc.payloads] == [
        [],
        [],
        [0],
        [],
        [{"bcrt1qdest": 10_000}, [outpoint], 2],
        ["cHNidP8="],
        [],
        ["11" * 32],
        ["11" * 32],
        ["11" * 32, False],
        [1_700_000_000],
        [0, 1_700_000_000, 10],
        [["11" * 32]],
        ["bcrt1qdest", 2],
        [],
    ]


def test_client_sends_given_params(spy_liana_rpc):
    client = LianaClient(SOCKET)
    outpoint = "%s:0" % ("11" * 32)
    client.list_addresses(5, 10)
    client.list_coins(["confirmed"])
    client.list_coins(None, [outpoint])
    client.create_spend({"bcrt1qdest": 10_000}, [], 2, "bcrt1qchange")
    client.list_spend_txs(["11" * 32])
    client.rbf_psbt("11" * 32, True, 5)
    client.create_recovery("bcrt1qdest", 2, 65535)
    assert [p["params"] for p in spy_liana_rpc.payloads] == [
        [5, 10],
        [["confirmed"]],
        [None, [outpoint]],
        [{"bcrt1qdest": 10_000}, [], 2, "bcrt1qchange"],
        [["11" * 32]],
        ["11" * 32, True, 5],
        ["bcrt1qdest", 2, 65535],
    ]
