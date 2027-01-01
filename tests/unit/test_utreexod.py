import json
import os

import pytest

from bornal import daemon
from bornal.node import IntegrationTest, make_backend
from bornal.daemon import CompilerError
from bornal.plugins import utreexo
from bornal.plugins.bitcoind import UNSPENDABLE_ADDRESS
from bornal.plugins.utreexo import UtreexodClient, UtreexoCompiler, UtreexodDaemon


def test_register():
    registred = daemon.registry()
    assert "utreexo" in registred
    assert isinstance(registred["utreexo"], UtreexoCompiler)
    assert daemon.build_flag_for("utreexo") == "--build-utreexo"


def test_go_build(paths, spy_build, utreexo_compiler):
    paths.ensure()
    out = utreexo_compiler.ensure(paths, revision="0.6.0")
    assert out == os.path.join(paths.binaries_dir, "utreexod")
    assert os.path.exists(out)
    clone = next(c for c in spy_build if c[:2] == ["git", "clone"])
    assert "v0.6.0" in clone
    assert spy_build.calls[-1] == ["go", "build", "-o", "utreexod", "."]


def test_failed_build_aborts(paths, spy_build, utreexo_compiler, monkeypatch):
    def go_fails(argv, cwd=None, env=None):
        raise CompilerError("Failed to compile", [Exception("go exited 1")])

    monkeypatch.setattr(utreexo, "run", go_fails)
    paths.ensure()
    with pytest.raises(SystemExit):
        utreexo_compiler.ensure(paths, revision="0.6.0")
    assert utreexo_compiler.read_build_meta(paths) is None
    assert not os.path.exists(utreexo_compiler.dest(paths))


def test_is_latest(paths, spy_build, utreexo_compiler):
    paths.ensure()
    utreexo_compiler.ensure(paths)
    clone = next(c for c in spy_build if c[:2] == ["git", "clone"])
    assert "v0.6.0" in clone
    assert utreexo_compiler.read_build_meta(paths) == {"revision": "latest"}


def test_skip_rebuild(paths, spy_build, utreexo_compiler):
    paths.ensure()
    utreexo_compiler.ensure(paths, revision="0.6.0")
    built = len(spy_build.calls)
    utreexo_compiler.ensure(paths, revision="0.6.0")
    assert len(spy_build.calls) == built


def test_rebuild_other_revision(paths, spy_build, utreexo_compiler):
    paths.ensure()
    utreexo_compiler.ensure(paths, revision="0.6.0")
    built = len(spy_build.calls)
    utreexo_compiler.ensure(paths, revision="0.5.2")
    assert len(spy_build.calls) > built
    assert utreexo_compiler.read_build_meta(paths) == {"revision": "0.5.2"}


def test_cache_prefered(paths, spy_build, utreexo_compiler, monkeypatch):
    paths.ensure()
    utreexo_compiler.ensure(paths)

    def never_called(self):
        raise AssertionError("PATH lookup must not shadow the cache")

    monkeypatch.setattr(UtreexoCompiler, "on_path", never_called)
    utreexo_compiler.ensure(paths)


def test_from_path(paths, utreexo_compiler, monkeypatch, tmp_path):
    fake = tmp_path / "utreexod"
    fake.write_text("#!/bin/sh\n")
    monkeypatch.setattr(UtreexoCompiler, "on_path", lambda self: str(fake))
    out = utreexo_compiler.ensure(paths)
    assert os.path.exists(out)
    assert utreexo_compiler.read_build_meta(paths) == {"revision": "path"}


def test_export_utreexo_path(paths):
    env = daemon.get("utreexo").env(paths)
    assert env["UTREEXO_PATH"] == paths.binaries_dir
    assert env["UTREEXOD"] == os.path.join(paths.binaries_dir, "utreexod")


def test_args(utreexo_daemon):
    datadir = utreexo_daemon.datadir
    assert utreexo_daemon.args() == [
        "--regtest",
        "--configfile=%s" % os.path.join(datadir, "utreexod.conf"),
        "--datadir=%s" % os.path.join(datadir, "data"),
        "--logdir=%s" % os.path.join(datadir, "logs"),
        "--rpclisten=127.0.0.1:18334",
        "--rpcuser=utreexo",
        "--rpcpass=utreexo",
        "--notls",
        "--nodnsseed",
        "--nobdkwallet",
        "--nolisten",
        "--flatutreexoproofindex",
        "--prune=0",
    ]
    assert utreexo_daemon.connect is None
    assert utreexo_daemon.p2p_port is None
    assert utreexo_daemon.bridge is True
    assert utreexo_daemon.mining_address is None


def test_args_p2p_and_connect(tmp_path):
    utreexod = UtreexodDaemon(
        "/bin", str(tmp_path), p2p_port=18445, connect="127.0.0.1:18444"
    )
    args = utreexod.args()
    assert "--listen=127.0.0.1:18445" in args
    assert "--nolisten" not in args
    assert "--connect=127.0.0.1:18444" in args


def test_args_compact_state_node(tmp_path):
    utreexod = UtreexodDaemon("/bin", str(tmp_path), bridge=False)
    assert "--flatutreexoproofindex" not in utreexod.args()
    assert "--prune=0" not in utreexod.args()


def test_args_mining_address(tmp_path):
    utreexod = UtreexodDaemon("/bin", str(tmp_path), mining_address=UNSPENDABLE_ADDRESS)
    assert utreexod.mining_address == UNSPENDABLE_ADDRESS
    assert "--miningaddr=%s" % UNSPENDABLE_ADDRESS in utreexod.args()


def test_start_keeps_configfile(spy_popen, utreexo_daemon):
    utreexo_daemon.start()
    assert os.path.getsize(utreexo_daemon.configfile) == 0
    utreexo_daemon.stop()
    with open(utreexo_daemon.configfile, "w") as f:
        f.write("debuglevel=debug")
    utreexo_daemon.start()
    with open(utreexo_daemon.configfile) as f:
        assert f.read() == "debuglevel=debug"


@pytest.mark.parametrize("network", ["main", "signet", "testnet", "testnet4"])
def test_only_regtest(tmp_path, network):
    with pytest.raises(ValueError, match="on regtest, not '%s'" % network):
        UtreexodDaemon("/bin", str(tmp_path), network=network)


def test_client_with_auth(utreexo_daemon, spy_utreexo_rpc):
    client = utreexo_daemon.make_client()
    assert isinstance(client, UtreexodClient)
    assert client.name == "utreexo"
    assert client.is_up()
    req = spy_utreexo_rpc.req
    assert req.full_url == "http://127.0.0.1:18334"
    assert json.loads(req.data)["jsonrpc"] == "1.0"


def test_client_wrong_auth(utreexo_daemon, spy_utreexo_rpc):
    client = UtreexodClient("127.0.0.1", 18334, user="bitcoin-core", password="x")
    assert not client.is_up()


def test_client_helpers(utreexo_daemon, spy_utreexo_rpc, regtest_genesis_hash):
    client = utreexo_daemon.make_client()
    assert client.get_blockchain_info()["chain"] == "regtest"
    assert client.get_block_count() == 0
    assert client.get_best_block_hash() == regtest_genesis_hash
    assert client.get_block_hash(0) == regtest_genesis_hash
    assert client.get_connection_count() == 1
    assert client.get_utreexo_roots(regtest_genesis_hash) == {
        "roots": None,
        "numleaves": 0,
    }
    assert client.generate(1) == ["%064x" % 1]
    assert json.loads(spy_utreexo_rpc.req.data)["params"] == [1]
    assert client.uptime() == 1797704556
    assert client.ping() is None
    client.add_node("127.0.0.1:18444", "add")
    assert json.loads(spy_utreexo_rpc.req.data)["params"] == [
        "127.0.0.1:18444",
        "add",
    ]
    assert client.get_peer_info() == [{"id": 0, "addr": "127.0.0.1:18444"}]
    assert client.stop() == "btcd stopping."


def test_make_backend(spy_popen, spy_utreexo_rpc, tmp_path):
    node = make_backend("utreexo", "/bin", str(tmp_path / "u"))
    assert isinstance(node.daemon, UtreexodDaemon)
    node.start()
    try:
        assert spy_popen.processes[0].argv[0] == "/bin/utreexod"
    finally:
        node.stop()
    assert spy_popen.processes[0].terminated
    assert "stop" not in spy_utreexo_rpc.calls


def test_integration_connect_kwarg(spy_popen, tmp_path):
    class CoreUtreexo(IntegrationTest):
        def set_test_params(self):
            self.add_backend("bitcoin-core", p2p_port=18444)
            self.add_backend("utreexo", connect="127.0.0.1:18444")

        def run_test(self):
            pass

    test = CoreUtreexo("/bin", str(tmp_path))
    test._on_set_test_params()
    _, utreexod = test.backends
    assert utreexod.daemon.connect == "127.0.0.1:18444"
    assert "--connect=127.0.0.1:18444" in utreexod.daemon.args()
