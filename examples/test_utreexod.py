# The MIT License (MIT)
#
# Copyright (c) 2026 selfcustody
#
# Permission is hereby granted, free of charge, to any person obtaining a copy of
# this software and associated documentation files (the "Software"), to deal in
# the Software without restriction, including without limitation the rights to use,
# copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the
# Software, and to permit persons to whom the Software is furnished to do so,
# subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS
# FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
# COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER
# IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
# CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

"""
target: utreexod, floresta on regtest.

utreexod runs as a bridge node: it mines plain blocks, builds the utreexo
proofs for them and serves both to florestad, a compact node that keeps only
the roots of the accumulator. florestad has no use for a bitcoind here, which
does not serve proofs.

Both nodes have to end up with the same roots: florestad gets there only by
checking the proofs of the bridge.

Build the daemon(s) and run this test with the bornal's ``pytest`` plugin::

    pytest --build-utreexo latest --build-floresta 0.9.1 examples/test_utreexod.py
"""

import time

import pytest

from bornal.daemon import free_port
from bornal.node import IntegrationTest
from bornal.plugins.bitcoind import UNSPENDABLE_ADDRESS
from bornal.testing import assert_block_count, assert_chain


class UtreexodTest(IntegrationTest):
    def set_test_params(self):
        p2p_port = free_port()
        self.add_backend(
            "utreexo", p2p_port=p2p_port, mining_address=UNSPENDABLE_ADDRESS
        )
        self.add_backend("floresta", connect="127.0.0.1:%d" % p2p_port)

    def run_test(self):
        self.log.info("Tests running")


@pytest.fixture(scope="module")
def test_factory(request):
    return UtreexodTest


@pytest.fixture
def utreexod(integration_test):
    return integration_test.backends[0]


@pytest.fixture
def florestad(integration_test):
    return integration_test.backends[1]


def _bridge_state(utreexod):
    return utreexod.client.get_utreexo_roots(utreexod.client.get_best_block_hash())


def _wait_validated(utreexod, florestad, timeout=60):
    """Wait until florestad validated the bridge's tip and left IBD.

    ``sync_blocks`` is not enough: florestad's block count goes up with the
    headers, before it checks any proof. Blocks announced during its IBD are
    missed too."""
    height = utreexod.client.get_block_count()
    die = time.monotonic() + timeout
    while time.monotonic() < die:
        info = florestad.client.get_blockchain_info()
        if info["validated"] == height and not info["ibd"]:
            return
        time.sleep(0.25)
    raise AssertionError("florestad did not validate %d blocks: %s" % (height, info))


def test_000_genesis(utreexod, florestad):
    assert_chain(utreexod, "regtest")
    assert_chain(florestad, "regtest")
    assert_block_count(utreexod, 0)
    assert_block_count(florestad, 0)
    # the genesis coinbase is unspendable: it is not in the accumulator
    assert _bridge_state(utreexod) == {"roots": None, "numleaves": 0}


def test_001_mine_on_bridge(utreexod):
    assert len(utreexod.client.generate(10)) == 10
    assert_block_count(utreexod, 10)
    state = _bridge_state(utreexod)
    # one coinbase output per block; 10 leaves are a tree of 8 and one of 2
    assert state["numleaves"] == 10
    assert len(state["roots"]) == 2


def test_002_sync(utreexod, florestad):
    _wait_validated(utreexod, florestad)
    assert (
        florestad.client.get_best_block_hash() == utreexod.client.get_best_block_hash()
    )
    assert florestad.client.get_roots() == _bridge_state(utreexod)["roots"]


def test_003_follows_tip(utreexod, florestad):
    utreexod.client.generate(5)
    _wait_validated(utreexod, florestad)
    assert_block_count(florestad, 15)
    assert florestad.client.get_roots() == _bridge_state(utreexod)["roots"]


def test_004_peer(utreexod, florestad):
    peers = florestad.client.get_peer_info()
    assert len(peers) == 1
    assert peers[0]["address"] == "127.0.0.1:%d" % utreexod.daemon.p2p_port
