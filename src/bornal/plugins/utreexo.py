import os
import tempfile

from ..client import Client
from ..daemon import Compiler, CompilerError, Daemon, abort, run
from ..deps import check_installed
from ..git import Git
from ..logger import LOG

__all__ = ["UtreexoClient", "UtreexoCompiler", "UtreexoDaemon"]

_NAME = "utreexo"
_BINARY = "utreexod"
_REPO = "https://github.com/utreexo/utreexod"
_BUILD_META = "utreexod.build.json"
_CONF_NAME = "utreexod.conf"


class UtreexoCompiler(Compiler):
    """Builds utreexod with go, without the BDK wallet (no rust needed).
    ``--nproc`` is ignored."""

    name = _NAME
    repo = _REPO
    binary_name = _BINARY
    build_meta = _BUILD_META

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
                LOG.info("utreexod on PATH: %s", found)
                self.install(paths, found)
                self.write_build_meta(paths, {"revision": "path"})
                return dest

        check_installed("git", "go")
        revision = self.resolve_revision(revision)

        try:
            with tempfile.TemporaryDirectory() as workdir:
                src = os.path.join(workdir, "utreexod")
                built = os.path.join(src, _BINARY)

                LOG.info(f"cloning {self.name} {self.git_ref(revision)}")
                Git.clone(_REPO, src, branch=self.git_ref(revision), depth=1)

                LOG.info(f"building {self.name}")
                run(["go", "build", "-o", _BINARY, "."], cwd=src)

                self.install(paths, built)
        except CompilerError as exc:
            abort(exc)
        self.write_build_meta(paths, wanted)
        LOG.info(f"{self.name} built at {paths.binaries_dir}")
        LOG.info(
            f"reuse it elsewhere with:\n\texport PATH={paths.binaries_dir}:$PATH\n\n"
        )
        return dest


class UtreexoClient(Client):
    """utreexod JSON-RPC client (btcd's RPC, served without TLS)"""

    @property
    def name(self):
        return _NAME

    def get_blockchain_info(self):
        return self.call("getblockchaininfo")

    def get_block_count(self):
        return self.call("getblockcount")

    def get_best_block_hash(self):
        return self.call("getbestblockhash")

    def get_block_hash(self, height: int):
        return self.call("getblockhash", height)

    def get_peer_info(self):
        return self.call("getpeerinfo")

    def get_connection_count(self):
        return self.call("getconnectioncount")

    def add_node(self, node: str, command: str = "onetry"):
        return self.call("addnode", node, command)

    def get_utreexo_roots(self, block_hash: str):
        return self.call("getutreexoroots", block_hash)

    def uptime(self):
        return self.call("uptime")

    def ping(self):
        return self.call("ping")

    def generate(self, nblocks: int):
        """Mine to the daemon's ``mining_address``"""
        return self.call("generate", nblocks)

    def stop(self):
        return self.call("stop")


class UtreexoDaemon(Daemon):
    """Runs ``utreexod``.

    bitcoind does not serve utreexo proofs, so by default it runs as a bridge
    node (``--flatutreexoproofindex``): it builds the proofs itself from the
    blocks it gets, and can then serve them to utreexo nodes such as
    florestad. ``bridge=False`` runs it as a compact state node instead,
    which needs a bridge peer to sync.

    It reaches its peer through ``connect`` (``host:port``) or the ``addnode``
    rpc, and listens for p2p on ``p2p_port`` when one is given. The
    ``generate`` rpc pays to ``mining_address``, and fails without one."""

    name = _NAME
    client_class = UtreexoClient
    rpc_user = _NAME
    rpc_password = _NAME

    def __init__(
        self,
        *args,
        p2p_port=None,
        connect=None,
        bridge=True,
        mining_address=None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        if self.network != "regtest":
            raise ValueError("bornal runs utreexod on regtest, not '%s'" % self.network)
        self._p2p_port = p2p_port
        self._connect = connect
        self._bridge = bridge
        self._mining_address = mining_address

    @property
    def binary_name(self) -> str:
        return _BINARY

    @property
    def p2p_port(self):
        """p2p listen port, or ``None`` when p2p is disabled"""
        return self._p2p_port

    @property
    def connect(self):
        """The only peer utreexod dials at start, or ``None``"""
        return self._connect

    @property
    def bridge(self) -> bool:
        return self._bridge

    @property
    def mining_address(self):
        """Where ``generate`` pays the coinbases, or ``None``"""
        return self._mining_address

    @property
    def configfile(self) -> str:
        return os.path.join(self.datadir, _CONF_NAME)

    def start(self):
        # without a config file utreexod tries to copy a sample one that is
        # not installed, and logs an error on every start
        os.makedirs(self.datadir, exist_ok=True)
        with open(self.configfile, "a"):
            pass
        return super().start()

    def args(self) -> list:
        argv = [
            "--regtest",
            "--configfile=%s" % self.configfile,
            "--datadir=%s" % os.path.join(self.datadir, "data"),
            "--logdir=%s" % os.path.join(self.datadir, "logs"),
            "--rpclisten=%s:%d" % (self.host, self.port),
            "--rpcuser=%s" % self.rpc_user,
            "--rpcpass=%s" % self.rpc_password,
            "--notls",
            "--nodnsseed",
            "--nobdkwallet",
        ]
        if self._p2p_port is None:
            argv.append("--nolisten")
        else:
            argv.append("--listen=%s:%d" % (self.host, self._p2p_port))
        if self._connect is not None:
            argv.append("--connect=%s" % self._connect)
        if self._bridge:
            # --utreexoproofindex has no leaves in getutreexoroots (v0.6.0)
            argv.append("--flatutreexoproofindex")
            # a pruned bridge does not serve the proofs of past blocks, so a
            # florestad gets the headers from it but validates nothing
            argv.append("--prune=0")
        if self._mining_address is not None:
            argv.append("--miningaddr=%s" % self._mining_address)
        return argv


setattr(UtreexoCompiler, "daemon_class", UtreexoDaemon)
