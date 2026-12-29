import base64
import hashlib
import io
import json
import os
import socket
import sys
import urllib.error
from subprocess import TimeoutExpired
from unittest.mock import MagicMock

import pytest

import runpy

from bornal.client import Client, ClientError, SocketClient
from bornal.daemon import Daemon
from bornal.git import Git
from bornal.paths import Paths
from bornal.plugins import bitcoind, electrs, floresta, frigate, liana
from bornal.plugins.bitcoind import BitcoindDaemon
from bornal.node import make_backend
from bornal.testing import COINBASE_MATURITY, BASE_COINBASE_SUBSIDY
from bornal import fixtures
from bornal import main

_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


class MockClient(Client):
    _jsonrpc_version = "1.0"
    _name = "mockd"

    @property
    def jsonrpc_version(self) -> str:
        return self._jsonrpc_version

    @property
    def name(self) -> str:
        """It do not force any type of node, just warn on linters"""
        return self._name


class MockSocketClient(SocketClient):
    @property
    def name(self) -> str:
        return "mockd"

    def is_up(self) -> bool:
        try:
            self.call("ping")
            return True
        except ClientError:
            return False


class MockDaemon(Daemon):
    client_class = MockClient
    rpc_user = "mocku"
    rpc_password = "liar"

    @property
    def binary_name(self):
        return "mocku"

    def args(self):
        return ["--flag"]


def basic_auth_header(user, password):
    """The ``Authorization`` header value for HTTP basic auth"""
    return "Basic %s" % base64.b64encode(("%s:%s" % (user, password)).encode()).decode()


_BASIC_AUTH = basic_auth_header(MockDaemon.rpc_user, MockDaemon.rpc_password)


class MockedSpyPopen:
    """Spy ``subprocess.Popen`` for ``Daemon`` lifecycle"""

    def __init__(self):
        self.stuck = False
        self.processes = []

    def __call__(self, argv, *args, **kwargs):
        mock_proc = MagicMock()
        mock_proc.argv = list(argv)
        mock_proc.killed = False
        mock_proc.terminated = False
        mock_proc.returncode = None

        def mock_poll():
            return mock_proc.returncode

        def mock_terminate():
            mock_proc.terminated = True
            if not self.stuck:
                mock_proc.returncode = 0

        def mock_kill():
            mock_proc.killed = True
            mock_proc.returncode = -9

        def mock_wait(timeout=0):
            if self.stuck and not mock_proc.killed:
                raise TimeoutExpired(cmd=argv[0], timeout=timeout)
            return mock_proc.returncode

        mock_proc.poll.side_effect = mock_poll
        mock_proc.terminate.side_effect = mock_terminate
        mock_proc.kill.side_effect = mock_kill
        mock_proc.wait.side_effect = mock_wait

        self.processes.append(mock_proc)
        return mock_proc


class MockedSpyRpc:
    """Spy JSON-RPC mocked transport for bitcoind responses."""

    _RESPONSES = {
        "uptime": 1,
        "stop": "Bitcoin Core stopping",
        "getblockchaininfo": {
            "chain": "regtest",
            "blocks": 0,
            "headers": 0,
            "bestblockhash": "0f9188f13cb7b2c71f2a335e3a4fc328"
            "bf5beb436012afca590b1a11466e2206",
            "difficulty": 4.656542373906925e-10,
            "mediantime": 1296688602,
            "verificationprogress": 1,
            "initialblockdownload": True,
            "chainwork": "0" * 63 + "2",
            "size_on_disk": 293,
            "pruned": False,
            "softforks": {},
            "warnings": "",
        },
    }

    def __init__(self, basic_auth=None, responses=None):
        self.basic_auth = basic_auth
        self.stored = {**self._RESPONSES, **(responses or {})}
        self.errors = {}
        self.calls = []
        self.requests = []
        self.bodies = []
        self.height = 0
        self._addresses = []
        self._mined_to = None
        self._wallets = {}
        self._peers = 0
        self._peers_info = []
        self._finalizable = []
        self._acceptable = []
        self._roles = {}
        self._reject_reason = (
            "mempool-script-verify-flag-failed "
            "(Operation not valid with the current stack size)"
        )

    @staticmethod
    def _txid(hextx):
        return hashlib.sha256(hextx.encode()).hexdigest()

    @property
    def finalizable(self):
        return self._finalizable

    @property
    def acceptable(self):
        return self._acceptable

    @property
    def roles(self):
        return self._roles

    @property
    def reject_reason(self):
        return self._reject_reason

    def _reject_details(self, hextx):
        txid = self._txid(hextx)
        return "%s, input 0 of %s (wtxid %s), spending %s:0" % (
            self.reject_reason,
            txid,
            txid,
            "00" * 32,
        )

    def _new_address(self):
        address = "bcrt1qspy%d" % len(self._addresses)
        self._addresses.append(address)
        return address

    def _no_wallet_error(self):
        """The body bitcoind answers wallet RPCs with when no wallet is loaded"""
        return {
            "result": None,
            "error": {
                "code": -18,
                "message": "No wallet is loaded. Load a wallet using loadwallet "
                "or create a new one with createwallet. (Note: A default wallet "
                "is no longer automatically created)",
            },
        }

    def _list_unspent(self):
        if self.height <= COINBASE_MATURITY:
            return []
        return [{"address": self._mined_to, "amount": BASE_COINBASE_SUBSIDY}]

    @property
    def req(self):
        return self.requests[-1] if self.requests else None

    @property
    def res(self):
        return self.bodies[-1] if self.bodies else None

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        payload = json.loads(req.data)
        method = payload["method"]
        params = payload["params"]
        self.calls.append(method)
        if self.basic_auth and req.get_header("Authorization") != self.basic_auth:
            body = {"result": None, "error": "Not authorized"}
        elif method in self.errors:
            body = {"result": None, "error": self.errors[method]}
        elif method == "generatetoaddress":
            if 2 <= len(params) <= 3:
                self.height += params[0]
                self._mined_to = params[1]
                body = {
                    "result": ["%064x" % height for height in range(1, params[0] + 1)],
                    "error": None,
                }
            else:
                body = {
                    "result": None,
                    "error": "need 2 or 3 params, provided %d" % len(params),
                }
        elif method in self.stored:
            body = {"result": self.stored[method], "error": None}
        elif method == "getblockcount":
            body = {"result": self.height, "error": None}
        elif method == "createwallet":
            self._wallets[params[0]] = {
                "disable_private_keys": params[1] if len(params) > 1 else False,
                "blank": params[2] if len(params) > 2 else False,
                "avoid_reuse": params[4] if len(params) > 4 else False,
                "descriptors": params[5] if len(params) > 5 else True,
            }
            body = {"result": {"name": params[0]}, "error": None}
        elif method == "getnewaddress":
            body = {"result": self._new_address(), "error": None}
        elif method == "getbalance":
            matured = self.height > COINBASE_MATURITY
            body = {"result": BASE_COINBASE_SUBSIDY if matured else 0, "error": None}
        elif method == "listunspent":
            body = {"result": self._list_unspent(), "error": None}
        elif method == "importdescriptors":
            result = []
            for req in params[0]:
                if "#" in req["desc"]:
                    result.append({"success": True})
                else:
                    error = {"code": -5, "message": "Missing checksum"}
                    result.append({"success": False, "error": error})
            body = {"result": result, "error": None}
        elif method == "listwallets":
            body = {"result": list(self._wallets), "error": None}
        elif method == "getwalletinfo":
            if not self._wallets:
                body = {
                    "result": None,
                    "error": {
                        "code": -18,
                        "message": "No wallet is loaded. Load a wallet using "
                        "loadwallet or create a new one with createwallet. "
                        "(Note: A default wallet is no longer automatically "
                        "created)",
                    },
                }
            elif len(self._wallets) > 1:
                body = {
                    "result": None,
                    "error": {
                        "code": -19,
                        "message": "Multiple wallets are loaded. Please select "
                        "which wallet to use by requesting the RPC through the "
                        "/wallet/<walletname> URI path.",
                    },
                }
            else:
                name, opts = next(iter(self._wallets.items()))
                body = {
                    "result": {
                        "walletname": name,
                        "walletversion": 169900,
                        "format": "sqlite",
                        "txcount": self.height if self._mined_to else 0,
                        "keypoolsize": 0 if opts["blank"] else 1000,
                        "keypoolsize_hd_internal": 0 if opts["blank"] else 1000,
                        "paytxfee": 0.0,
                        "private_keys_enabled": not opts["disable_private_keys"],
                        "avoid_reuse": opts["avoid_reuse"],
                        "scanning": False,
                        "descriptors": opts["descriptors"],
                        "external_signer": False,
                        "blank": opts["blank"],
                        "flags": [],
                    },
                    "error": None,
                }
        elif method == "addnode":
            if len(params) < 2:
                error = {"code": -1, "message": "addnode needs node and command"}
                body = {"result": None, "error": error}
            else:
                self._peers_info.append(
                    {"id": len(self._peers_info), "addr": params[0]}
                )
                self._peers = len(self._peers_info)
                body = {"result": None, "error": None}
        elif method == "finalizepsbt":
            complete = params[0] in self.finalizable
            extract = params[1] if len(params) > 1 else True
            if complete and extract:
                result = {"hex": self._txid(params[0]), "complete": True}
            else:
                result = {"psbt": params[0], "complete": complete}
            body = {"result": result, "error": None}
        elif method == "analyzepsbt":
            role = self.roles.get(params[0], "updater")
            body = {"result": {"next": role}, "error": None}
        elif method == "testmempoolaccept":
            result = []
            exit_early = False
            for hextx in params[0]:
                txid = self._txid(hextx)
                verdict = {"txid": txid, "wtxid": txid}
                if exit_early:
                    pass
                elif hextx in self.acceptable:
                    verdict["allowed"] = True
                    verdict["vsize"] = 110
                    verdict["fees"] = {
                        "base": 0.0001,
                        "effective-feerate": 0.00090909,
                        "effective-includes": [txid],
                    }
                else:
                    verdict["allowed"] = False
                    verdict["reject-reason"] = self.reject_reason
                    verdict["reject-details"] = self._reject_details(hextx)
                    exit_early = True
                result.append(verdict)
            body = {"result": result, "error": None}
        elif method == "sendrawtransaction":
            if params[0] in self.acceptable:
                body = {"result": self._txid(params[0]), "error": None}
            else:
                error = {"code": -26, "message": self._reject_details(params[0])}
                body = {"result": None, "error": error}
        elif method == "getconnectioncount":
            body = {"result": self._peers, "error": None}
        elif method == "getbalances":
            if not self._wallets:
                body = self._no_wallet_error()
            else:
                mine = self._mined_to in self._addresses
                mature = max(0, self.height - COINBASE_MATURITY) if mine else 0
                immature = min(self.height, COINBASE_MATURITY) if mine else 0
                body = {
                    "result": {
                        "mine": {
                            "trusted": BASE_COINBASE_SUBSIDY * mature,
                            "untrusted_pending": 0,
                            "immature": BASE_COINBASE_SUBSIDY * immature,
                        },
                        "lastprocessedblock": {
                            "hash": "%064x" % self.height,
                            "height": self.height,
                        },
                    },
                    "error": None,
                }
        elif method == "getaddressinfo":
            if not self._wallets:
                body = self._no_wallet_error()
            else:
                mine = params[0] in self._addresses
                body = {
                    "result": {
                        "address": params[0],
                        "scriptPubKey": "",
                        "ismine": mine,
                        "solvable": mine,
                        "iswatchonly": False,
                        "isscript": False,
                        "iswitness": True,
                        "ischange": False,
                        "labels": [],
                    },
                    "error": None,
                }
        elif method == "getpeerinfo":
            body = {"result": self._peers_info, "error": None}
        else:
            body = {"result": None, "error": "not implemented"}
        self.bodies.append(body)
        data = json.dumps(body).encode()
        if body["error"]:
            headers = {"Content-Type": "application/json", "X-Custom-Header": "test"}
            raise urllib.error.HTTPError(
                req.full_url, 500, "Internal Server Error", headers, io.BytesIO(data)
            )
        return io.BytesIO(data)


class MockedSpyBuild:
    """Spy the daemon builds' shell output (cmake/make/cargo/go)"""

    def __init__(self):
        self.calls = []

    def __iter__(self):
        return iter(self.calls)

    @staticmethod
    def _setup(bindir, binary="bitcoind"):
        os.makedirs(bindir, exist_ok=True)
        open(os.path.join(bindir, binary), "w").close()

    def run(self, argv, cwd=None, env=None):
        self.calls.append(argv)
        if argv[:2] == ["cmake", "--build"]:
            self._setup(os.path.join(argv[2], "bin"))
        elif argv[0] == "make":
            self._setup(os.path.join(cwd, "src"))
        elif argv[:2] == ["cargo", "build"]:
            binary = argv[argv.index("--bin") + 1] if "--bin" in argv else "electrs"
            self._setup(os.path.join(cwd, "target", "release"), binary)
        elif os.path.basename(argv[0]) == "gradlew":
            # frigate's jpackage image: the launcher sits in its bin/
            image = os.path.join(cwd, "build", "jpackage", "frigate")
            self._setup(os.path.join(image, "bin"), "frigate")
            os.makedirs(os.path.join(image, "lib", "app"))

    def clone(self, repo, dest, branch=None, depth=None, recurse_submodules=False):
        argv = ["git", "clone"]
        if depth:
            argv += ["--depth", str(depth)]
        if branch:
            argv += ["--branch", branch]
        if recurse_submodules:
            argv.append("--recurse-submodules")
        argv += [repo, dest]
        self.calls.append(argv)
        os.makedirs(dest, exist_ok=True)
        return dest


class _MockElectrumSock:
    """One mocked TCP connection with buffers that spy's reply for reads"""

    def __init__(self, spy):
        self._spy = spy
        self._replies = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def sendall(self, data):
        self._replies += [self._spy.respond(line) for line in data.splitlines()]

    def readline(self):
        return self._replies.pop(0) if self._replies else b""

    def close(self):
        pass

    def makefile(self, mode):
        return self


class MockedSpyElectrumRpc:
    """Spy Electrum JSON-RPC over a mocked TCP transport."""

    # similar to blockchain, mock electrum standart default responses
    _RESPONSES = {
        "server.ping": None,
        "server.banner": "mocked electrs",
        "server.version": ["electrs/0.10.10", "1.4"],
        "blockchain.headers.subscribe": {"height": 0, "hex": "00" * 80},
        "blockchain.block.header": "00" * 80,
        "blockchain.estimatefee": 0.0001,
    }

    def __init__(self, responses=None):
        self.stored = {**self._RESPONSES, **(responses or {})}
        self.calls = []
        self.payloads = []
        self.down = False
        self.raw_response = None
        self.id_shift = {}

    def __call__(self, address, timeout=None):
        if self.down:
            raise ConnectionRefusedError("mocked down")
        return _MockElectrumSock(self)

    def respond(self, data):
        payload = json.loads(data)
        method = payload["method"]
        self.calls.append(method)
        self.payloads.append(payload)
        if self.raw_response is not None:
            return self.raw_response
        if method in self.stored:
            body = {
                "id": payload["id"] + self.id_shift.get(method, 0),
                "result": self.stored[method],
            }
        else:
            body = {
                "id": payload["id"],
                "error": {"code": -32601, "message": "unknown method"},
            }
        return json.dumps(body).encode() + b"\n"


class _MockSocketClient:
    def __init__(self, spy):
        self._spy = spy
        self._request = b""
        self._reply = io.BytesIO()
        self._eof = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def settimeout(self, timeout):
        self._spy.timeouts.append(timeout)

    def connect(self, path):
        self._spy.paths.append(path)
        if self._spy.down:
            raise FileNotFoundError(2, "No such file or directory")

    def sendall(self, data):
        self._request += data
        if self._request.endswith(b"\n"):
            self._reply = io.BytesIO(self._spy.respond(self._request))

    def shutdown(self, how):
        self._eof = True

    def recv(self, size):
        chunk = self._reply.read(min(size, self._spy.chunk_size))
        if chunk or self._eof:
            return chunk
        raise TimeoutError("timed out")


# socket.socket is mocked to the spy itself
# it avoids some recursion
_realsocket = socket.socket


class MockedSpySocketClient:
    def __init__(self, responses=None):
        self.stored = dict(responses or {})
        self.calls = []
        self.payloads = []
        self.paths = []
        self.timeouts = []
        self.down = False
        self.raw_response = None
        self.chunk_size = 4096

    def __call__(self, family=socket.AF_INET, *args, **kwargs):
        if family != socket.AF_UNIX:
            return _realsocket(family, *args, **kwargs)
        return _MockSocketClient(self)

    def respond(self, data):
        payload = json.loads(data)
        method = payload["method"]
        self.calls.append(method)
        self.payloads.append(payload)
        if self.raw_response is not None:
            return self.raw_response
        body = {"jsonrpc": "2.0", "id": payload["id"]}
        if method in self.stored:
            body["result"] = self.stored[method]
        else:
            body["error"] = {"code": -32601, "message": "Method not found"}
        return json.dumps(body).encode()


class MockPytestConfig:
    """Minimal config for pytest"""

    def __init__(self, **opts):
        self._opts = opts

    def getoption(self, name, default=None):
        return self._opts.get(name, default)


@pytest.fixture
def git_repo(tmp_path, monkeypatch):
    """A git repo with an 'init' commit, seeded through the ``Git`` wrapper."""
    for key, value in _GIT_ENV.items():
        monkeypatch.setenv(key, value)
    repo = tmp_path / "repo"
    git = Git.init(str(repo))
    file = repo / "test.txt"
    file.write_text("hello\n")
    git.add(str(file))
    git.commit("init: initial commit")
    return repo


@pytest.fixture
def paths(git_repo, tmp_path, monkeypatch):
    """A ``Paths`` rooted at ``git_repo``, with the temp dir under ``tmp_path``."""
    monkeypatch.setenv("BORNAL_TEMP_DIR", str(tmp_path / "src"))
    return Paths(str(git_repo))


@pytest.fixture
def clear_cache_env(monkeypatch):
    """Drop the temp-dir env vars so the default cache path is exercised."""
    monkeypatch.delenv("BORNAL_TEMP_DIR", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)


@pytest.fixture
def mocked_daemon(tmp_path):
    """Initialize some mocked daemon and client for the unit tests."""
    return MockDaemon(
        binaries_dir="/bin", datadir=str(tmp_path), port=5555, extra_args=["-extra"]
    )


@pytest.fixture
def spy_popen(monkeypatch):
    """Spy subprocess so we can test many situations"""
    popen = MockedSpyPopen()
    monkeypatch.setattr("subprocess.Popen", popen)
    return popen


@pytest.fixture
def spy_build(monkeypatch):
    """Spy the daemon builds"""
    # the real ``ensure`` methods run (revision parsing, build dispatch,
    # binary copy), but the shell-out boundary is intercepted by
    # ``MockedSpyBuild`` and host/network lookups are stubbed.
    spy = MockedSpyBuild()
    monkeypatch.setattr(bitcoind.CoreCompiler, "on_path", lambda self: None)
    monkeypatch.setattr(bitcoind.CoreCompiler, "check_compiler", lambda self, *a: None)
    monkeypatch.setattr(bitcoind, "check_installed", lambda *a: None)
    monkeypatch.setattr(bitcoind, "run", spy.run)
    monkeypatch.setattr(bitcoind.Git, "clone", staticmethod(spy.clone))
    monkeypatch.setattr(
        bitcoind.CoreCompiler, "get_latest_revision", lambda self: "30.2"
    )
    monkeypatch.setattr(electrs.ElectrsCompiler, "check_compiler", lambda self: None)
    monkeypatch.setattr(electrs.ElectrsCompiler, "on_path", lambda self: None)
    monkeypatch.setattr(electrs, "check_installed", lambda *a: None)
    monkeypatch.setattr(electrs, "run", spy.run)
    monkeypatch.setattr(
        electrs.ElectrsCompiler, "get_latest_revision", lambda self: "0.10.10"
    )
    monkeypatch.setattr(
        floresta.FlorestaCompiler, "check_compiler", lambda self, *a: None
    )
    monkeypatch.setattr(floresta.FlorestaCompiler, "on_path", lambda self: None)
    monkeypatch.setattr(
        floresta.FlorestaCompiler, "build_env", lambda self, rev, workdir: None
    )
    monkeypatch.setattr(floresta, "check_installed", lambda *a: None)
    monkeypatch.setattr(floresta, "run", spy.run)
    monkeypatch.setattr(
        floresta.FlorestaCompiler, "get_latest_revision", lambda self: "0.9.1"
    )
    monkeypatch.setattr(frigate.FrigateCompiler, "check_jdk", lambda self: None)
    monkeypatch.setattr(frigate.FrigateCompiler, "on_path", lambda self: None)
    monkeypatch.setattr(frigate, "check_installed", lambda *a: None)
    monkeypatch.setattr(frigate, "run", spy.run)
    monkeypatch.setattr(
        frigate.FrigateCompiler, "get_latest_revision", lambda self: "1.6.2"
    )
    monkeypatch.setattr(liana.LianaCompiler, "check_compiler", lambda self, *a: None)
    monkeypatch.setattr(liana.LianaCompiler, "on_path", lambda self: None)
    monkeypatch.setattr(liana, "check_installed", lambda *a: None)
    monkeypatch.setattr(liana, "run", spy.run)
    monkeypatch.setattr(liana.LianaCompiler, "get_latest_revision", lambda self: "16.0")
    return spy


@pytest.fixture
def spy_electrum(monkeypatch):
    """Spy the Electrum TCP transport so electrs client tests can assert calls"""
    spy = MockedSpyElectrumRpc()
    monkeypatch.setattr("socket.create_connection", spy)
    return spy


@pytest.fixture
def spy_socket(monkeypatch):
    """Spy the socket so socket client tests can assert calls"""
    spy = MockedSpySocketClient(responses={"ping": None})
    monkeypatch.setattr("socket.socket", spy)
    return spy


@pytest.fixture
def socket_client(spy_socket):
    """A ``SocketClient`` over the mocked Unix socket transport"""
    return MockSocketClient("/tmp/mockd_rpc")


@pytest.fixture
def mocked_rpc(monkeypatch):
    """Spy ``urllib.request.urlopen``, enforcing ``MockDaemon`` credentials."""
    spy = MockedSpyRpc(basic_auth=_BASIC_AUTH, responses={"getblockcount": 21})
    monkeypatch.setattr("urllib.request.urlopen", spy)
    return spy


@pytest.fixture
def mocked_client(mocked_daemon, spy_popen, mocked_rpc):
    """A started ``MockDaemon``'s client, with process and transport mocked."""
    client = mocked_daemon.make_client()
    mocked_daemon.start()
    try:
        yield client
    finally:
        mocked_daemon.stop()


@pytest.fixture
def mocked_client_noauth(mocked_daemon, spy_popen, mocked_rpc):
    """A started credential-less daemon's client, over the mocked transport."""
    mocked_daemon.rpc_user = None
    mocked_daemon.rpc_password = None
    client = mocked_daemon.make_client()
    mocked_daemon.start()
    try:
        yield client
    finally:
        mocked_daemon.stop()


@pytest.fixture
def mock_bitcoind_cache(paths):
    """Pre-populate ``binaries_dir`` with a fake compiled bitcoind"""

    def _wrap(revision=None, wallet=True):
        os.makedirs(paths.binaries_dir, exist_ok=True)
        dest = os.path.join(paths.binaries_dir, "bitcoind")
        with open(dest, "w") as handle:
            handle.write("cached")
        if revision is not None:
            bitcoind.CoreCompiler().write_build_meta(
                paths, {"revision": revision, "wallet": wallet}
            )
        return dest

    return _wrap


@pytest.fixture
def mock_bitcoind_bin_path(monkeypatch, tmp_path):
    """Put a fake bitcoind 'on PATH' via the ``_on_path`` seam"""

    def _wrap(p):
        binary = tmp_path / p / "bitcoind"
        binary.parent.mkdir()
        binary.write_text("mockuo")
        monkeypatch.setattr(bitcoind.CoreCompiler, "on_path", lambda self: str(binary))
        return binary

    return _wrap


@pytest.fixture
def electrs_compiler():
    """The electrs compiler plugin"""
    return electrs.ElectrsCompiler()


@pytest.fixture
def backend_daemon(tmp_path):
    """A p2p-enabled bitcoind daemon for electrs to ride on but not started"""
    return BitcoindDaemon("/bin", str(tmp_path / "b"), port=18443, p2p_port=18444)


@pytest.fixture
def electrs_daemon(tmp_path, backend_daemon):
    """An electrs daemon wired to ``backend_daemon`` but not started"""
    return electrs.ElectrsDaemon(
        "/bin", str(tmp_path / "e"), port=50001, bitcoind=backend_daemon
    )


@pytest.fixture
def electrs_client(spy_electrum):
    """An ``ElectrsClient`` over the mocked Electrum TCP transport"""
    return electrs.ElectrsClient(host="127.0.0.1", port=50001)


@pytest.fixture
def floresta_compiler():
    """The floresta compiler plugin"""
    return floresta.FlorestaCompiler()


@pytest.fixture
def floresta_daemon(tmp_path):
    """A florestad daemon with fixed ports, not started"""
    return floresta.FlorestaDaemon(
        "/bin", str(tmp_path / "f"), port=18442, electrum_port=20001
    )


@pytest.fixture
def spy_floresta_rpc(monkeypatch):
    """Spy the RPC transport of a credential-less florestad"""
    spy = MockedSpyRpc(
        responses={
            "uptime": 1,
            "getblockchaininfo": {"chain": "regtest", "height": 0, "ibd": True},
            "getbestblockhash": "00" * 32,
            "getblockhash": "00" * 32,
            "getblockheader": {"height": 0},
            "getblock": {"height": 0},
            "getroots": [],
            "disconnectnode": None,
            "ping": None,
            "stop": "Floresta stopping",
        }
    )
    monkeypatch.setattr("urllib.request.urlopen", spy)
    return spy


@pytest.fixture
def liana_compiler():
    """The liana compiler plugin"""
    return liana.LianaCompiler()


@pytest.fixture
def liana_daemon(tmp_path, backend_daemon):
    """A lianad wired to ``backend_daemon`` but not started"""
    return liana.LianaDaemon(
        "/bin",
        str(tmp_path / "l"),
        bitcoind=backend_daemon,
        main_descriptor="wsh(mock)",
    )


@pytest.fixture
def spy_liana_rpc(monkeypatch):
    """Spy lianad's Unix socket transport"""
    spy = MockedSpySocketClient(
        responses={
            "getinfo": {"version": "16.0.0", "network": "regtest", "block_height": 0},
            "getnewaddress": {"address": "bcrt1qliana", "derivation_index": 0},
            "listaddresses": {"addresses": []},
            "listcoins": {"coins": []},
            "createspend": {"psbt": "cHNidP8=", "warnings": []},
            "updatespend": {},
            "listspendtxs": {"spend_txs": []},
            "delspendtx": {},
            "broadcastspend": {},
            "rbfpsbt": {"psbt": "cHNidP8=", "warnings": []},
            "startrescan": {},
            "listconfirmed": {"transactions": []},
            "listtransactions": {"transactions": []},
            "createrecovery": {"psbt": "cHNidP8=", "warnings": []},
            "stop": {},
        }
    )
    monkeypatch.setattr("socket.socket", spy)
    return spy


@pytest.fixture
def mocked_explicit_bin(monkeypatch):
    monkeypatch.setenv("BINARIES_DIR", "/explicit/bin")
    monkeypatch.setenv("INTEGRATION_TEMP_DIR", "/tmp/run")


@pytest.fixture
def mocked_fallback_bin(monkeypatch):
    monkeypatch.delenv("BINARIES_DIR", raising=False)
    monkeypatch.setenv("INTEGRATION_TEMP_DIR", "/tmp/run")


@pytest.fixture
def mocked_env_bin(monkeypatch):
    monkeypatch.setenv("INTEGRATION_TEMP_DIR", "/tmp/run")


@pytest.fixture
def spy_rpc(monkeypatch):
    """Spy the RPC transport so node tests can assert the calls made"""
    spy = MockedSpyRpc(
        basic_auth=basic_auth_header(
            BitcoindDaemon.rpc_user, BitcoindDaemon.rpc_password
        )
    )
    monkeypatch.setattr("urllib.request.urlopen", spy)
    return spy


@pytest.fixture
def pytestconfig_minimal(monkeypatch, git_repo, tmp_path):
    def _wrap(**over):
        for var in (
            "BINARIES_DIR",
            "INTEGRATION_TEMP_DIR",
            "BITCOIND",
            "BITCOIN_CORE_PATH",
        ):
            monkeypatch.setenv(var, "")

        base = dict(
            verbose=0,
            bornal_proj_path=str(git_repo),
            bornal_tmp_path=str(tmp_path / "out"),
            bornal_wallet=False,
            bornal_force_build=False,
            bornal_preserve_data=False,
            bornal_nproc=None,
            bornal_build_bitcoin_core=None,
        )
        base.update(over)
        return MockPytestConfig(**base)

    return _wrap


@pytest.fixture
def prepare_run_minimal(monkeypatch, pytestconfig_minimal):
    def _wrap(version, wallet=False, force=False, nproc=None, preserve=False):
        calls = []
        monkeypatch.setattr(
            fixtures, "ensure_daemons", lambda paths, **kw: calls.append(kw)
        )
        config = pytestconfig_minimal(
            bornal_build_bitcoin_core=version,
            bornal_wallet=wallet,
            bornal_force_build=force,
            bornal_nproc=nproc,
            bornal_preserve_data=preserve,
        )
        tmp = config.getoption("bornal_tmp_path")
        paths = fixtures.prepare_run(config, {"bitcoin-core": version})
        return calls, tmp, paths

    return _wrap


@pytest.fixture
def run_backend(tmp_path):
    def _wrap(name):
        node = make_backend(name, "/bin", str(tmp_path))
        node.start()
        return node

    return _wrap


@pytest.fixture
def run_cli(monkeypatch):
    def _wrap(*argv):
        monkeypatch.setattr(sys, "argv", ["bornal", *argv])
        main()

    return _wrap


@pytest.fixture
def integrate(git_repo, tmp_path, run_cli):
    def _wrap(name, *args):
        tmp = str(tmp_path / "out")
        run_cli("--proj-path", str(git_repo), "--tmp-path", tmp, "create", *args)
        return os.path.join(
            os.path.realpath(str(git_repo)), "tests", "integration", name
        )

    return _wrap


@pytest.fixture
def run(git_repo, tmp_path, monkeypatch):
    """`python -m bornal --proj-path <path> --tmp-path <tmp> <cmd>`"""

    def _wrap(*args):
        tmp = str(tmp_path / "out")
        monkeypatch.setattr(
            sys,
            "argv",
            ["bornal", "--proj-path", str(git_repo), "--tmp-path", tmp, *args],
        )
        runpy.run_module("bornal", run_name="__main__")

    return _wrap


@pytest.fixture
def spy_floresta_electrum(monkeypatch):
    """Spy florestad's Electrum TCP transport"""
    spy = MockedSpyElectrumRpc(
        responses={
            "server.version": ["Floresta 0.9.1", "1.4"],
            "server.banner": "Welcome to Floresta's Electrum Server.",
            "server.features": {"server_version": "Floresta 0.9.1"},
            "blockchain.relayfee": 0.00001,
            "blockchain.block.headers": {"count": 1, "hex": "00" * 80, "max": 2016},
            "blockchain.scripthash.get_balance": {"confirmed": 0, "unconfirmed": 0},
            "blockchain.scripthash.get_history": [],
            "blockchain.scripthash.listunspent": [],
            "blockchain.transaction.get": "02" * 10,
            "blockchain.transaction.broadcast": "11" * 32,
        }
    )
    monkeypatch.setattr("socket.create_connection", spy)
    return spy


@pytest.fixture
def frigate_compiler():
    """The frigate compiler plugin"""
    return frigate.FrigateCompiler()


@pytest.fixture
def frigate_daemon(tmp_path, backend_daemon):
    """A frigate daemon wired to ``backend_daemon`` but not started"""
    return frigate.FrigateDaemon(
        "/bin", str(tmp_path / "f"), port=50001, bitcoind=backend_daemon
    )


@pytest.fixture
def spy_frigate_electrum(monkeypatch):
    """Spy frigate's Electrum TCP transport"""
    spy = MockedSpyElectrumRpc(
        responses={
            "server.version": ["Frigate 1.6.2", "1.4"],
            "server.features": {"server_version": "Frigate 1.6.2"},
            "blockchain.relayfee": 0.00001,
        }
    )
    monkeypatch.setattr("socket.create_connection", spy)
    return spy


@pytest.fixture
def boost_prefixes(tmp_path, monkeypatch):
    """Fake Boost installs: ``make(root, "1.85")`` writes ``boost/version.hpp``;
    ``brew`` is a fake Homebrew prefix and no system prefix is searched"""

    def make(root, version):
        major, minor = (int(p) for p in version.split("."))
        include = root / "include" / "boost"
        include.mkdir(parents=True)
        (include / "version.hpp").write_text(
            "#define BOOST_VERSION %d\n" % (major * 100000 + minor * 100)
        )
        return str(root)

    brew = tmp_path / "brew"
    (brew / "opt").mkdir(parents=True)
    monkeypatch.delenv("BOOST_ROOT", raising=False)
    monkeypatch.setattr(floresta, "_brew_prefix", lambda: str(brew))
    monkeypatch.setattr(floresta, "SYSTEM_PREFIXES", [])
    make.brew = brew
    return make
