import os
import subprocess
import tempfile

from ..client import ClientError, SocketClient
from ..daemon import Compiler, CompilerError, Daemon, abort, run
from ..deps import check_installed
from ..git import Git
from ..logger import LOG

__all__ = ["LianaClient", "LianaCompiler", "LianaDaemon"]

_NAME = "liana"
_BINARY = "lianad"
_REPO = "https://github.com/wizardsardine/liana"
_BUILD_META = "lianad.build.json"
_CONF_NAME = "config.toml"
_SOCKET_NAME = "lianad_rpc"
_METHOD_NOT_FOUND = "-32601"

MIN_REVISION = (5, 0)


def parse_revision(rev):
    """``"v16.0"`` -> ``(16, 0)``; ``None`` for branches and commits"""
    parts = rev.lstrip("v").split(".")
    if parts and all(p.isdigit() for p in parts):
        return tuple(int(p) for p in parts)
    return None


def _given(*params):
    """Helper for Liana client for None values on parameters."""
    params = list(params)
    while params and params[-1] is None:
        params.pop()
    return params


class LianaCompiler(Compiler):
    """Builds lianad with cargo. ``--nproc`` is ignored."""

    name = _NAME
    repo = _REPO
    binary_name = _BINARY
    build_meta = _BUILD_META

    def check_revision(self, revision):
        """Refuse releases older than ``MIN_REVISION``"""
        version = parse_revision(revision)
        if version is None:
            LOG.warning("%s %s is not a release: unchecked", self.name, revision)
        elif version < MIN_REVISION:
            raise CompilerError(
                "%s >= %s is required" % (self.name, ".".join(map(str, MIN_REVISION))),
                [Exception("requested %s" % revision)],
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
                LOG.info("lianad on PATH: %s", found)
                self.install(paths, found)
                self.write_build_meta(paths, {"revision": "path"})
                return dest
        check_installed("git", "cargo")
        revision = self.resolve_revision(revision)

        try:
            self.check_revision(revision)
            self.check_compiler("gcc", "clang")
            with tempfile.TemporaryDirectory() as workdir:
                src = os.path.join(workdir, "liana")

                LOG.info(f"cloning {self.name} {self.git_ref(revision)}")
                Git.clone(_REPO, src, branch=self.git_ref(revision), depth=1)

                LOG.info(f"building {self.name}")
                run(
                    ["cargo", "build", "--locked", "--release", "--bin", _BINARY],
                    cwd=src,
                )

                self.install(paths, os.path.join(src, "target", "release", _BINARY))
        except CompilerError as exc:
            abort(exc)
        self.write_build_meta(paths, wanted)
        LOG.info(f"{self.name} built at {paths.binaries_dir}")
        LOG.info(
            f"reuse it elsewhere with:\n\texport PATH={paths.binaries_dir}:$PATH\n\n"
        )
        return dest


class LianaClient(SocketClient):
    """lianad JSON-RPC client (from ``doc/API.md`` in the liana repo) with addition
    of a `is_up` method helper."""

    @property
    def name(self):
        return _NAME

    def is_up(self) -> bool:
        try:
            self.get_info()
            return True
        except ClientError:
            return False

    def get_info(self):
        return self.call("getinfo")

    def get_new_address(self):
        return self.call("getnewaddress")

    def list_addresses(self, start_index: int = 0, count: int | None = None):
        return self.call("listaddresses", *_given(start_index, count))

    def list_coins(
        self, statuses: list[str] | None = None, outpoints: list[str] | None = None
    ):
        return self.call("listcoins", *_given(statuses, outpoints))

    def create_spend(
        self,
        destinations: dict[str, int],
        outpoints: list[str],
        feerate: int,
        change_address: str | None = None,
    ):
        return self.call(
            "createspend", *_given(destinations, outpoints, feerate, change_address)
        )

    def update_spend(self, psbt: str):
        return self.call("updatespend", psbt)

    def list_spend_txs(self, txids: list[str] | None = None):
        return self.call("listspendtxs", *_given(txids))

    def del_spend_tx(self, txid: str):
        return self.call("delspendtx", txid)

    def broadcast_spend(self, txid: str):
        return self.call("broadcastspend", txid)

    def rbf_psbt(self, txid: str, is_cancel: bool, feerate: int | None = None):
        return self.call("rbfpsbt", *_given(txid, is_cancel, feerate))

    def start_rescan(self, timestamp: int):
        return self.call("startrescan", timestamp)

    def list_confirmed(self, start: int, end: int, limit: int):
        return self.call("listconfirmed", start, end, limit)

    def list_transactions(self, txids: list[str]):
        return self.call("listtransactions", txids)

    def create_recovery(self, address: str, feerate: int, timelock: int | None = None):
        return self.call("createrecovery", *_given(address, feerate, timelock))

    def stop(self):
        return self.call("stop")


class LianaDaemon(Daemon):
    """Runs ``lianad`` on top of a running bitcoind"""

    name = _NAME
    client_class = LianaClient

    def __init__(
        self, *args, main_descriptor=None, bitcoind=None, poll_interval_secs=1, **kwargs
    ):
        super().__init__(*args, **kwargs)
        self._main_descriptor = main_descriptor
        self._bitcoind = bitcoind
        self._poll_interval_secs = poll_interval_secs

    @property
    def binary_name(self) -> str:
        return _BINARY

    @property
    def bitcoind(self):
        return self._bitcoind

    @property
    def main_descriptor(self):
        return self._main_descriptor

    @property
    def conf_file(self) -> str:
        return os.path.join(self.datadir, _CONF_NAME)

    @property
    def rpc_socket(self) -> str:
        return os.path.join(self.datadir, self.network, _SOCKET_NAME)

    def attach_bitcoind(self, bitcoind):
        self._bitcoind = bitcoind
        return self

    def make_client(self):
        return LianaClient(self.rpc_socket, log=self._log)

    def _conf(self) -> str:
        backend = self._bitcoind
        if backend is None:
            raise RuntimeError(
                "liana needs a bitcoind: pass bitcoind= or attach_bitcoind()"
            )
        if self._main_descriptor is None:
            raise RuntimeError("liana needs a main_descriptor")
        lines = [
            'data_dir = "%s"' % self.datadir,
            'log_level = "info"',
            'main_descriptor = "%s"' % self._main_descriptor,
            "",
            "[bitcoin_config]",
            'network = "%s"' % self.network,
            "poll_interval_secs = %d" % self._poll_interval_secs,
            "",
            "[bitcoind_config]",
            'addr = "%s:%d"' % (backend.host, backend.port),
            'auth = "%s:%s"' % (backend.rpc_user, backend.rpc_password),
        ]
        return "\n".join(lines) + "\n"

    def args(self) -> list:
        return ["--conf", self.conf_file]

    def _require_wallet(self):
        try:
            self._bitcoind.make_client().list_wallets()
        except ClientError as exc:
            if _METHOD_NOT_FOUND not in str(exc):
                raise
            raise RuntimeError(
                "liana needs a bitcoind with wallet support (build it with --wallet)"
            ) from exc

    def start(self):
        conf = self._conf()
        self._require_wallet()
        os.makedirs(self.datadir, exist_ok=True)
        with open(self.conf_file, "w") as handle:
            handle.write(conf)
        return super().start()

    def stop(self, timeout=30):
        if self.is_running:
            try:
                self.make_client().stop()
                self._process.wait(timeout=timeout)
            except (ClientError, subprocess.TimeoutExpired) as exc:
                self._log.warning("%s did not stop over rpc: %s", self.binary_name, exc)
        super().stop(timeout)


setattr(LianaCompiler, "daemon_class", LianaDaemon)
