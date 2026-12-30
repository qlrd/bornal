import base64
import io
import json
import urllib.error

import pytest

from bornal.client import ClientError, ElectrumClient, SocketClient
from bornal.plugins.electrs import ElectrsClient
from bornal.plugins.bitcoind import BitcoindClient
from bornal.plugins.floresta import FlorestaClient, FlorestaElectrumClient


def test_fail_basic_noauth_header(mocked_client_noauth, mocked_rpc):
    with pytest.raises(ClientError, match="Not authorized"):
        mocked_client_noauth.call("getblockchaininfo")
    assert mocked_rpc.req is None


def test_basic_auth_header(mocked_client, mocked_rpc):
    mocked_client.call("getblockchaininfo")
    req, res = mocked_rpc.req, mocked_rpc.res
    assert req.method == "POST"
    assert req.full_url == "http://127.0.0.1:5555"
    auth = req.get_header("Authorization")
    assert auth == "Basic %s" % base64.b64encode(b"mocku:liar").decode()
    assert json.loads(req.data) == {
        "jsonrpc": "1.0",
        "id": 0,
        "method": "getblockchaininfo",
        "params": [],
    }
    assert res["result"]["chain"] == "regtest"
    assert not res["error"]


def test_not_implemented(mocked_client, mocked_rpc):
    with pytest.raises(ClientError, match="not implemented"):
        mocked_client.call("h")
    req, res = mocked_rpc.req, mocked_rpc.res
    assert req.method == "POST"
    assert req.full_url == "http://127.0.0.1:5555"
    assert json.loads(req.data) == {
        "jsonrpc": "1.0",
        "id": 0,
        "method": "h",
        "params": [],
    }
    assert res["result"] is None
    assert res["error"] == "not implemented"


def test_payload(mocked_client, mocked_rpc):
    mocked_client.call("getblockcount")
    req, res = mocked_rpc.req, mocked_rpc.res
    assert req.method == "POST"
    assert req.full_url == "http://127.0.0.1:5555"
    assert json.loads(req.data) == {
        "jsonrpc": "1.0",
        "id": 0,
        "method": "getblockcount",
        "params": [],
    }
    assert res["result"] == 21
    assert not res["error"]


def test_generatetoaddress(mocked_client, mocked_rpc):
    hashes = mocked_client.call("generatetoaddress", 101, "bcrt1qaddr")
    req, res = mocked_rpc.req, mocked_rpc.res
    assert req.method == "POST"
    assert req.full_url == "http://127.0.0.1:5555"
    assert json.loads(req.data) == {
        "jsonrpc": "1.0",
        "id": 0,
        "method": "generatetoaddress",
        "params": [101, "bcrt1qaddr"],
    }
    assert hashes == res["result"]
    assert len(hashes) == 101
    assert all(len(block_hash) == 64 for block_hash in hashes)
    assert not res["error"]


def test_error_response_raises(mocked_client, mocked_rpc):
    with pytest.raises(ClientError, match="need 2 or 3 params, provided 1"):
        mocked_client.call("generatetoaddress", 101)


def test_clierror_internal(mocked_client, monkeypatch):
    def rpc_error(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url,
            500,
            "Internal Server Error",
            {},
            io.BytesIO(json.dumps({"error": {"message": "rpc fail"}}).encode()),
        )

    monkeypatch.setattr("urllib.request.urlopen", rpc_error)
    with pytest.raises(ClientError, match="rpc fail"):
        mocked_client.call("getblockcount")


def test_httperror(mocked_client, monkeypatch):
    def handle(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 503, "handle", {}, io.BytesIO(b"not json")
        )

    monkeypatch.setattr("urllib.request.urlopen", handle)
    with pytest.raises(ClientError, match="HTTP 503"):
        mocked_client.call("getblockcount")


def test_urlerror(mocked_client, monkeypatch):
    def refused(req, timeout=None):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", refused)
    with pytest.raises(ClientError, match="unreachable"):
        mocked_client.call("getblockcount")


def test_is_up_(mocked_client, monkeypatch):
    assert mocked_client.is_up() is True

    def down(req, timeout=None):
        raise urllib.error.URLError("down")

    monkeypatch.setattr("urllib.request.urlopen", down)
    assert mocked_client.is_up() is False


def test_wait_until_up(mocked_client):
    mocked_client.wait_until_up(timeout=1)


def test_timeout(mocked_client, monkeypatch):
    def handle(req, timeout=None):
        raise urllib.error.URLError("mocku")

    monkeypatch.setattr("urllib.request.urlopen", handle)
    with pytest.raises(ClientError, match="not up"):
        mocked_client.wait_until_up(timeout=0)


def test_electrum_client(spy_electrum):
    with pytest.raises(TypeError, match="abstract method 'name'"):
        _ = ElectrumClient(host="127.0.0.1", port=50001)


def test_electrum_servers_share_transport():
    assert issubclass(ElectrsClient, ElectrumClient)
    assert issubclass(FlorestaElectrumClient, ElectrumClient)


def test_payload_ids_increment(mocked_client, mocked_rpc, mocked_daemon):
    mocked_client.call("getblockcount")
    mocked_client.call("getblockcount")
    assert [json.loads(r.data)["id"] for r in mocked_rpc.requests] == [0, 1]
    # each client counts on its own
    mocked_daemon.make_client().call("getblockcount")
    assert json.loads(mocked_rpc.req.data)["id"] == 0


def test_client_names():
    host = {"host": "127.0.0.1", "port": 1}
    assert BitcoindClient(**host).name == "bitcoin-core"
    assert ElectrsClient(**host).name == "electrs"
    assert FlorestaClient(**host).name == "floresta"
    assert FlorestaElectrumClient(**host).name == "floresta"
    with pytest.raises(TypeError, match="abstract method 'name'"):
        _ = ElectrumClient(**host).name


def test_requires_auth():
    host = {"host": "127.0.0.1", "port": 1}
    assert BitcoindClient(**host).requires_auth
    assert not FlorestaClient(**host).requires_auth
    assert not ElectrsClient(**host).requires_auth


def test_unix_client_abstract():
    with pytest.raises(TypeError, match="abstract method"):
        _ = SocketClient("/tmp/mockd_rpc")


def test_unix_client(socket_client, spy_socket):
    assert socket_client.url == "unix:///tmp/mockd_rpc"
    assert not socket_client.requires_auth
    assert socket_client.call("ping") is None
    assert spy_socket.paths == ["/tmp/mockd_rpc"]
    assert spy_socket.timeouts == [socket_client.TIMEOUT]
    assert spy_socket.payloads == [
        {"jsonrpc": "2.0", "id": 0, "method": "ping", "params": []}
    ]


def test_unix_client_reads_until_hang_up(socket_client, spy_socket):
    spy_socket.stored["getinfo"] = {"version": "16.0.0", "block_height": 101}
    spy_socket.chunk_size = 7
    assert socket_client.call("getinfo") == {"version": "16.0.0", "block_height": 101}


def test_unix_client_error(socket_client):
    with pytest.raises(ClientError, match="Method not found"):
        socket_client.call("nope")


def test_unix_client_down(socket_client, spy_socket):
    spy_socket.down = True
    with pytest.raises(ClientError, match="unreachable"):
        socket_client.call("ping")
    assert not socket_client.is_up()


def test_unix_client_connection_closed(socket_client, spy_socket):
    spy_socket.raw_response = b""
    with pytest.raises(ClientError, match="connection closed"):
        socket_client.call("ping")


def test_unix_client_invalid_response(socket_client, spy_socket):
    spy_socket.raw_response = b"not json"
    with pytest.raises(ClientError, match="invalid response"):
        socket_client.call("ping")
