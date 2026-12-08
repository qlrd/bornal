import os
import re
import shutil
import subprocess
import tempfile

from ..client import ElectrumClient
from ..daemon import Compiler, CompilerError, Daemon, abort, run
from ..deps import check_installed
from ..git import Git
from ..logger import LOG

__all__ = ["FrigateClient", "FrigateCompiler", "FrigateDaemon"]

_NAME = "frigate"
_REPO = "https://github.com/sparrowwallet/frigate"
_BUILD_META = "frigate.build.json"
_CONF_NAME = "config.toml"
_LOG_NAME = "frigate.log"
_IMAGE = os.path.join("build", "jpackage", _NAME)
_LAUNCHER = os.path.join("bin", _NAME)
MIN_JDK = 25


def jdk_version():
    """Major version of the JDK gradle runs."""
    home = os.environ.get("JAVA_HOME")
    javac = os.path.join(home, "bin", "javac") if home else shutil.which("javac")
    if javac is None:
        return None
    try:
        out = subprocess.run([javac, "-version"], capture_output=True, text=True)
    except OSError:
        return None
    found = re.search(r"javac (\d+)", out.stdout + out.stderr)
    return int(found.group(1)) if found else None


class FrigateCompiler(Compiler):
    """Builds Frigate with its gradle wrapper. The result is a jpackage image"""

    name = _NAME
    repo = _REPO
    binary_name = _NAME
    build_meta = _BUILD_META
    # releases are tagged ``1.6.2``
    tag_prefix = ""

    def launcher(self, paths):
        """The executable inside the cached image"""
        return os.path.join(self.dest(paths), _LAUNCHER)

    def env(self, paths):
        return {**super().env(paths), _NAME.upper(): self.launcher(paths)}

    def on_path(self):
        """Root of the image a ``frigate`` launcher on PATH belongs to."""
        found = super().on_path()
        if found is None:
            return None
        image = os.path.dirname(os.path.dirname(os.path.realpath(found)))
        if not os.path.isdir(os.path.join(image, "lib", "app")):
            LOG.warning("%s on PATH is not a frigate image: ignored", found)
            return None
        return image

    def install(self, paths, built):
        """The launcher needs the ``lib/`` beside it"""
        os.makedirs(paths.binaries_dir, exist_ok=True)
        output = self.dest(paths)
        shutil.rmtree(output, ignore_errors=True)
        shutil.copytree(built, output, symlinks=True)

    def check_jdk(self):
        """gradle compiles with the one version it runs."""
        version = jdk_version()
        if version is None:
            raise CompilerError(
                "%s needs a JDK" % self.name,
                [Exception("no javac under $JAVA_HOME or on PATH")],
            )
        if version < MIN_JDK:
            raise CompilerError(
                "%s needs JDK >= %d" % (self.name, MIN_JDK),
                [Exception("found JDK %d: point $JAVA_HOME at a newer one" % version)],
            )

    def ensure(self, paths, *args, force=False, revision=None, **kwargs) -> str:
        dest = self.dest(paths)
        wanted = {"revision": revision or "latest"}
        wants_specific = revision is not None

        if os.path.exists(dest) and not force:
            if not wants_specific or self.read_build_meta(paths) == wanted:
                LOG.info("%s matching build, skip it", self.name)
                return dest
            LOG.info("%s rebuilding", self.name)
        elif not (force or wants_specific):
            found = self.on_path()
            if found:
                LOG.info("frigate image on PATH: %s", found)
                self.install(paths, found)
                self.write_build_meta(paths, {"revision": "path"})
                return dest

        check_installed("git")
        revision = self.resolve_revision(revision)

        try:
            self.check_jdk()
            with tempfile.TemporaryDirectory() as workdir:
                src = os.path.join(workdir, "frigate")

                LOG.info(f"cloning {self.name} {self.git_ref(revision)}")
                Git.clone(
                    _REPO,
                    src,
                    branch=self.git_ref(revision),
                    depth=1,
                    recurse_submodules=True,
                )

                LOG.info(f"building {self.name}")
                run(
                    [os.path.join(src, "gradlew"), "--no-daemon", "jpackageImage"],
                    cwd=src,
                )

                self.install(paths, os.path.join(src, _IMAGE))
        except CompilerError as exc:
            abort(exc)
        self.write_build_meta(paths, wanted)
        LOG.info(f"{self.name} built at {dest}")
        LOG.info(
            f"reuse it elsewhere with:\n\texport PATH={os.path.dirname(self.launcher(paths))}:$PATH\n\n"
        )
        return dest


class FrigateClient(ElectrumClient):
    """Electrum client for Frigate."""

    @property
    def name(self):
        return _NAME

    def server_version(self, protocol="1.4"):
        return self.call("server.version", self.CLIENT_NAME, protocol)

    def features(self):
        """``silent_payments`` lists the BIP352 versions served"""
        return self.call("server.features")

    def relay_fee(self):
        return self.call("blockchain.relayfee")


class FrigateDaemon(Daemon):
    """Runs ``frigate`` on top of a running bitcoind (Frigate asks for
    ``-txindex=1`` on it), configured through a generated ``config.toml``.

    Frigate does not listen while bitcoind reports initial block download,
    and at regtest genesis it does (the block is from 2011): give that
    bitcoind a ``-maxtipage`` older than it, or mine a block first.

    ``datadir`` is Frigate's home folder (``-d``) and holds ``frigate.log``;
    outside mainnet the config and the DuckDB index go one level down, in a
    folder named after the network."""

    name = _NAME
    client_class = FrigateClient

    def __init__(self, *args, bitcoind=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._bitcoind = bitcoind

    @property
    def bitcoind(self):
        return self._bitcoind

    @property
    def binary_name(self) -> str:
        return _NAME

    @property
    def binary(self) -> str:
        # the launcher inside the cached image
        return os.path.join(self._binaries_dir, _NAME, _LAUNCHER)

    @property
    def home(self) -> str:
        return os.path.join(self.datadir, self.network)

    @property
    def conf_file(self) -> str:
        return os.path.join(self.home, _CONF_NAME)

    @property
    def log_file(self) -> str:
        return os.path.join(self.datadir, _LOG_NAME)

    def attach_bitcoind(self, bitcoind):
        """Point this frigate at a started ``BitcoindDaemon``"""
        self._bitcoind = bitcoind
        return self

    def _conf(self) -> str:
        backend = self._bitcoind
        if backend is None:
            raise RuntimeError(
                "frigate needs a bitcoind: pass bitcoind= or attach_bitcoind()"
            )
        lines = [
            "[core]",
            'server = "http://%s:%d"' % (backend.host, backend.port),
            'authType = "USERPASS"',
            'auth = "%s:%s"' % (backend.rpc_user, backend.rpc_password),
            "",
            "[scan]",
            'computeBackend = "CPU"',
            "",
            "[server]",
            'tcp = "tcp://%s:%d"' % (self.host, self.port),
        ]
        return "\n".join(lines) + "\n"

    def args(self) -> list:
        return ["-d", self.datadir, "-n", self.network]

    def start(self):
        os.makedirs(self.home, exist_ok=True)
        with open(self.conf_file, "w") as handle:
            handle.write(self._conf())
        return super().start()


setattr(FrigateCompiler, "daemon_class", FrigateDaemon)
