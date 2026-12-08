import os
import subprocess

import pytest

from bornal import daemon
from bornal.daemon import CompilerError, Daemon
from bornal.node import IntegrationTest, make_backend
from bornal.plugins import frigate
from bornal.plugins.frigate import FrigateClient, FrigateCompiler, FrigateDaemon


def test_register():
    registred = daemon.registry()
    assert "frigate" in registred
    assert isinstance(registred["frigate"], FrigateCompiler)
    assert daemon.build_flag_for("frigate") == "--build-frigate"


def test_gradle_builds_image(paths, spy_build, frigate_compiler):
    paths.ensure()
    out = frigate_compiler.ensure(paths, revision="1.6.2")
    assert out == os.path.join(paths.binaries_dir, "frigate")
    assert os.path.isfile(os.path.join(out, "bin", "frigate"))
    assert frigate_compiler.launcher(paths) == os.path.join(out, "bin", "frigate")
    clone = next(c for c in spy_build if c[:2] == ["git", "clone"])
    assert "1.6.2" in clone
    assert "v1.6.2" not in clone
    assert "--recurse-submodules" in clone
    gradle = spy_build.calls[-1]
    assert os.path.basename(gradle[0]) == "gradlew"
    assert gradle[1:] == ["--no-daemon", "jpackageImage"]
    assert frigate_compiler.read_build_meta(paths) == {"revision": "1.6.2"}


def test_is_latest(paths, spy_build, frigate_compiler):
    paths.ensure()
    frigate_compiler.ensure(paths)
    clone = next(c for c in spy_build if c[:2] == ["git", "clone"])
    assert "1.6.2" in clone


def test_skip_rebuild(paths, spy_build, frigate_compiler):
    paths.ensure()
    frigate_compiler.ensure(paths, revision="1.6.2")
    built = len(spy_build.calls)
    frigate_compiler.ensure(paths, revision="1.6.2")
    assert len(spy_build.calls) == built


def test_rebuild_replaces_image(paths, spy_build, frigate_compiler):
    paths.ensure()
    out = frigate_compiler.ensure(paths, revision="1.6.1")
    stale = os.path.join(out, "stale")
    open(stale, "w").close()
    frigate_compiler.ensure(paths, revision="1.6.2")
    assert not os.path.exists(stale)
    assert frigate_compiler.read_build_meta(paths) == {"revision": "1.6.2"}


def test_from_path(paths, frigate_compiler, monkeypatch, tmp_path):
    image = tmp_path / "opt" / "frigate"
    (image / "bin").mkdir(parents=True)
    (image / "lib" / "app").mkdir(parents=True)
    (image / "bin" / "frigate").write_text("#!/bin/sh\n")
    monkeypatch.setattr("shutil.which", lambda name: str(image / "bin" / "frigate"))
    out = frigate_compiler.ensure(paths)
    assert os.path.isfile(os.path.join(out, "bin", "frigate"))
    assert os.path.isdir(os.path.join(out, "lib", "app"))
    assert frigate_compiler.read_build_meta(paths) == {"revision": "path"}


def test_path_not_an_image(frigate_compiler, monkeypatch, tmp_path):
    stray = tmp_path / "usr" / "bin" / "frigate"
    stray.parent.mkdir(parents=True)
    stray.write_text("#!/bin/sh\n")
    monkeypatch.setattr("shutil.which", lambda name: str(stray))
    assert frigate_compiler.on_path() is None
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert frigate_compiler.on_path() is None


def test_export_frigate_path(paths):
    env = daemon.get("frigate").env(paths)
    assert env["FRIGATE_PATH"] == paths.binaries_dir
    assert env["FRIGATE"] == os.path.join(
        paths.binaries_dir, "frigate", "bin", "frigate"
    )


@pytest.mark.parametrize(
    "output, version",
    [("javac 25.0.5\n", 25), ("javac 17.0.13\n", 17), ("not a jdk\n", None)],
)
def test_jdk_version(monkeypatch, tmp_path, output, version):
    seen = []

    def spy_run(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=output, stderr="")

    monkeypatch.setattr(frigate.subprocess, "run", spy_run)
    monkeypatch.setenv("JAVA_HOME", str(tmp_path))
    assert frigate.jdk_version() == version
    assert seen[-1] == [str(tmp_path / "bin" / "javac"), "-version"]


def test_jdk_version_missing(monkeypatch):
    monkeypatch.delenv("JAVA_HOME", raising=False)
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert frigate.jdk_version() is None

    def not_executable(argv, **kwargs):
        raise OSError("mocked")

    monkeypatch.setattr("shutil.which", lambda name: "/bin/javac")
    monkeypatch.setattr(frigate.subprocess, "run", not_executable)
    assert frigate.jdk_version() is None


def test_check_jdk(frigate_compiler, monkeypatch):
    monkeypatch.setattr(frigate, "jdk_version", lambda: 25)
    frigate_compiler.check_jdk()
    monkeypatch.setattr(frigate, "jdk_version", lambda: 17)
    with pytest.raises(CompilerError, match=r"frigate needs JDK >= 25"):
        frigate_compiler.check_jdk()
    monkeypatch.setattr(frigate, "jdk_version", lambda: None)
    with pytest.raises(CompilerError, match=r"frigate needs a JDK"):
        frigate_compiler.check_jdk()


def test_old_jdk_aborts_before_clone(paths, frigate_compiler, monkeypatch):
    monkeypatch.setattr(FrigateCompiler, "on_path", lambda self: None)
    monkeypatch.setattr(FrigateCompiler, "get_latest_revision", lambda self: "1.6.2")
    monkeypatch.setattr(frigate, "check_installed", lambda *a: None)
    monkeypatch.setattr(frigate, "jdk_version", lambda: 17)
    cloned = []
    monkeypatch.setattr(frigate.Git, "clone", staticmethod(cloned.append))
    paths.ensure()
    with pytest.raises(SystemExit):
        frigate_compiler.ensure(paths)
    assert cloned == []


def test_require_bitcoind(tmp_path):
    frigated = FrigateDaemon("/bin", str(tmp_path), port=50001)
    with pytest.raises(RuntimeError, match="needs a bitcoind"):
        frigated.start()


def test_start_writes_conf(spy_popen, backend_daemon, frigate_daemon):
    frigate_daemon.start()
    assert spy_popen.processes[0].argv == [
        "/bin/frigate/bin/frigate",
        "-d",
        frigate_daemon.datadir,
        "-n",
        "regtest",
    ]
    assert frigate_daemon.conf_file == os.path.join(
        frigate_daemon.datadir, "regtest", "config.toml"
    )
    assert frigate_daemon.log_file == os.path.join(
        frigate_daemon.datadir, "frigate.log"
    )
    with open(frigate_daemon.conf_file) as handle:
        conf = handle.read()
    assert 'server = "http://127.0.0.1:18443"' in conf
    assert 'authType = "USERPASS"' in conf
    assert 'auth = "bitcoin-core:bitcoin-core"' in conf
    assert 'computeBackend = "CPU"' in conf
    assert 'tcp = "tcp://127.0.0.1:50001"' in conf


def test_client(frigate_daemon, spy_frigate_electrum):
    client = frigate_daemon.make_client()
    assert isinstance(client, FrigateClient)
    assert client.url == "tcp://127.0.0.1:50001"
    assert client.is_up()
    assert spy_frigate_electrum.calls == ["server.version", "server.ping"]


def test_client_helpers(frigate_daemon, spy_frigate_electrum):
    client = frigate_daemon.make_client()
    assert client.server_version() == ["Frigate 1.6.2", "1.4"]
    assert spy_frigate_electrum.payloads[-1]["params"] == ["bornal", "1.4"]
    assert client.features() == {"server_version": "Frigate 1.6.2"}
    assert client.relay_fee() == 0.00001
    assert client.get_tip() == {"height": 0, "hex": "00" * 80}


class CoreFrigate(IntegrationTest):
    """``frigate`` riding on the ``bitcoin-core`` declared right before it"""

    def set_test_params(self):
        self.add_backend("bitcoin-core", extra_args=["-txindex=1"])
        self.add_backend("frigate")

    def run_test(self):
        pass


def test_integration_frigate_order(
    spy_popen, spy_rpc, spy_frigate_electrum, tmp_path, monkeypatch
):
    stopped = []
    stop = Daemon.stop

    def spy_stop(self, *args, **kwargs):
        stopped.append(self.binary_name)
        return stop(self, *args, **kwargs)

    monkeypatch.setattr(Daemon, "stop", spy_stop)
    test = CoreFrigate("/bin", str(tmp_path))
    test._on_set_test_params()
    core, frigated = test.backends
    assert frigated.daemon.bitcoind is core.daemon
    assert "-txindex=1" in core.daemon._extra_args

    test._on_run_test()
    assert [p.argv[0] for p in spy_popen.processes] == [
        "/bin/bitcoind",
        "/bin/frigate/bin/frigate",
    ]

    test._on_stop_test()
    assert stopped == ["frigate", "bitcoind"]
    assert all(p.terminated for p in spy_popen.processes)


def test_integration_frigate_needs_bitcoind(tmp_path):
    class FrigateOnElectrs(CoreFrigate):
        def set_test_params(self):
            self.add_backend("bitcoin-core")
            self.add_backend("electrs")
            self.add_backend("frigate")  # would ride on the electrs

    with pytest.raises(ValueError, match=r"frigate\+electrs"):
        FrigateOnElectrs("/bin", str(tmp_path))._on_set_test_params()


def test_make_backend(spy_popen, spy_frigate_electrum, tmp_path, backend_daemon):
    node = make_backend("frigate", "/bin", str(tmp_path / "f"), bitcoind=backend_daemon)
    assert isinstance(node.daemon, FrigateDaemon)
    node.start()
    try:
        assert node.client.get_tip()["height"] == 0
    finally:
        node.stop()
    assert spy_popen.processes[0].terminated
