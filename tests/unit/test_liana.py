import os

import pytest

from bornal import daemon
from bornal.client import ClientError
from bornal.daemon import CompilerError, Daemon
from bornal.node import IntegrationTest, make_backend
from bornal.plugins import liana
from bornal.plugins.liana import LianaClient, LianaCompiler, LianaDaemon

SOCKET = "/tmp/l/regtest/lianad_rpc"
DESCRIPTOR = "wsh(mock)"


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


def test_require_bitcoind(spy_popen, tmp_path):
    lianad = LianaDaemon("/bin", str(tmp_path), main_descriptor=DESCRIPTOR)
    with pytest.raises(RuntimeError, match="needs a bitcoind"):
        lianad.start()
    assert spy_popen.processes == []


def test_require_descriptor(spy_popen, tmp_path, backend_daemon):
    lianad = LianaDaemon("/bin", str(tmp_path), bitcoind=backend_daemon)
    with pytest.raises(RuntimeError, match="needs a main_descriptor"):
        lianad.start()
    assert spy_popen.processes == []


def test_require_wallet_support(spy_popen, spy_rpc, liana_daemon):
    spy_rpc.errors["listwallets"] = {"code": -32601, "message": "Method not found"}
    with pytest.raises(
        RuntimeError, match=r"wallet support \(build it with --wallet\)"
    ):
        liana_daemon.start()
    assert spy_rpc.calls == ["listwallets"]
    assert spy_popen.processes == []
    assert not os.path.exists(liana_daemon.conf_file)


def test_wallet_check_keeps_other_errors(spy_popen, spy_rpc, liana_daemon):
    spy_rpc.errors["listwallets"] = {"code": -28, "message": "Loading block index..."}
    with pytest.raises(ClientError, match="-28"):
        liana_daemon.start()
    assert spy_popen.processes == []


def test_start_writes_conf(spy_popen, spy_rpc, backend_daemon, liana_daemon):
    liana_daemon.start()
    assert spy_rpc.calls == ["listwallets"]
    assert spy_popen.processes[0].argv == [
        "/bin/lianad",
        "--conf",
        liana_daemon.conf_file,
    ]
    with open(liana_daemon.conf_file) as handle:
        conf = handle.read().splitlines()
    assert conf == [
        'data_dir = "%s"' % liana_daemon.datadir,
        'log_level = "info"',
        'main_descriptor = "wsh(mock)"',
        "",
        "[bitcoin_config]",
        'network = "regtest"',
        "poll_interval_secs = 1",
        "",
        "[bitcoind_config]",
        'addr = "127.0.0.1:18443"',
        'auth = "bitcoin-core:bitcoin-core"',
    ]


def test_rpc_socket(liana_daemon):
    socket_path = os.path.join(liana_daemon.datadir, "regtest", "lianad_rpc")
    assert liana_daemon.rpc_socket == socket_path
    client = liana_daemon.make_client()
    assert isinstance(client, LianaClient)
    assert client.socket_path == socket_path
    assert client.url == "unix://%s" % socket_path


def test_stop_over_rpc(spy_popen, spy_rpc, spy_liana_rpc, liana_daemon):
    liana_daemon.start()
    proc = spy_popen.processes[0]

    def exits(timeout=0):
        proc.returncode = 0
        return 0

    proc.wait.side_effect = exits
    liana_daemon.stop()
    assert spy_liana_rpc.calls == ["stop"]
    assert not proc.terminated
    assert not liana_daemon.is_running


def test_stop_rpc_down(spy_popen, spy_rpc, spy_liana_rpc, liana_daemon):
    spy_liana_rpc.down = True
    liana_daemon.start()
    liana_daemon.stop()
    assert spy_liana_rpc.calls == []
    assert spy_popen.processes[0].terminated
    assert not liana_daemon.is_running


def test_stop_rpc_stuck(spy_popen, spy_rpc, spy_liana_rpc, liana_daemon):
    spy_popen.stuck = True
    liana_daemon.start()
    liana_daemon.stop(timeout=0)
    assert spy_liana_rpc.calls == ["stop"]
    assert spy_popen.processes[0].killed
    assert not liana_daemon.is_running


def test_stop_not_running(spy_liana_rpc, liana_daemon):
    liana_daemon.stop()
    assert spy_liana_rpc.calls == []


def test_make_backend(spy_popen, spy_rpc, spy_liana_rpc, tmp_path, backend_daemon):
    node = make_backend(
        "liana",
        "/bin",
        str(tmp_path / "l"),
        bitcoind=backend_daemon,
        main_descriptor=DESCRIPTOR,
    )
    assert isinstance(node.daemon, LianaDaemon)
    assert isinstance(node.client, LianaClient)
    node.start()
    try:
        assert spy_popen.processes[0].argv[0] == "/bin/lianad"
        assert node.client.get_info()["block_height"] == 0
    finally:
        node.stop()
    assert spy_liana_rpc.calls[-1] == "stop"


def test_integration_liana(spy_popen, spy_rpc, spy_liana_rpc, tmp_path, monkeypatch):

    class CoreLiana(IntegrationTest):
        def set_test_params(self):
            self.add_backend("bitcoin-core")
            self.add_backend("liana", main_descriptor=DESCRIPTOR)

        def run_test(self):
            pass

    stopped = []
    stop = Daemon.stop

    def spy_stop(self, *args, **kwargs):
        stopped.append(self.binary_name)
        return stop(self, *args, **kwargs)

    monkeypatch.setattr(Daemon, "stop", spy_stop)
    test = CoreLiana("/bin", str(tmp_path))
    test._on_set_test_params()
    core, lianad = test.backends
    assert lianad.daemon.bitcoind is core.daemon
    assert lianad.daemon.main_descriptor == DESCRIPTOR

    # bitcoind is up before lianad
    test._on_run_test()
    assert [p.argv[0] for p in spy_popen.processes] == ["/bin/bitcoind", "/bin/lianad"]
    with open(lianad.daemon.conf_file) as handle:
        assert 'addr = "127.0.0.1:%d"' % core.daemon.port in handle.read()

    # and goes down after it
    test._on_stop_test()
    assert stopped == ["lianad", "bitcoind"]
    assert spy_liana_rpc.calls[-1] == "stop"
    assert "stop" not in spy_rpc.calls


def test_integration_liana_with_core(spy_popen, tmp_path):
    class MockedCoreLiana(IntegrationTest):
        def set_test_params(self):
            self.add_backend("bitcoin-core")
            self.add_backend("bitcoin-core")
            self.add_backend("liana", backend=0, main_descriptor=DESCRIPTOR)

        def run_test(self):
            pass

    test = MockedCoreLiana("/bin", str(tmp_path))
    test._on_set_test_params()
    assert test.backends[2].daemon.bitcoind is test.backends[0].daemon


def test_integration_liana_needs_some_backend(tmp_path):
    class MockedLianaAlone(IntegrationTest):
        def set_test_params(self):
            self.add_backend("liana", main_descriptor=DESCRIPTOR)

        def run_test(self):
            pass

    with pytest.raises(ValueError, match="cannot be None"):
        MockedLianaAlone("/bin", str(tmp_path))._on_set_test_params()
