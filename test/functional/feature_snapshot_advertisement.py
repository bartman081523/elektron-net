#!/usr/bin/env python3
# Copyright (c) 2026-present The Elektron Net developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or http://www.opensource.org/licenses/mit-license.php.
"""Only a requested snapshot with consistent metadata may enroll peers."""

import struct
import time

from test_framework.messages import (
    CBlockHeader,
    NODE_NETWORK,
    NODE_WITNESS,
    deser_uint256,
    from_hex,
    msg_generic,
    msg_headers,
    ser_string,
    ser_uint256,
)
from test_framework.p2p import MESSAGEMAP, P2PInterface, p2p_lock
from test_framework.test_framework import BitcoinTestFramework
from test_framework.util import assert_equal

NODE_SNAPSHOT = 1 << 12
MAX_SNAPSHOT_FILE_SIZE = 64 << 30


class msg_getutxosnap:
    msgtype = b"getutxosnap"

    def deserialize(self, f):
        self.checkpoint_hash = deser_uint256(f)


class msg_getsnapdata:
    msgtype = b"getsnapdata"

    def deserialize(self, f):
        self.checkpoint_hash = deser_uint256(f)
        self.offset, self.length = struct.unpack("<QI", f.read(12))


class SnapshotPeer(P2PInterface):
    def on_getutxosnap(self, message):
        pass

    def on_getsnapdata(self, message):
        pass

    def advertise(self, height, checkpoint_hash, utxo_hash, file_size):
        payload = struct.pack("<i", height) + ser_uint256(checkpoint_hash)
        payload += ser_uint256(utxo_hash) + struct.pack("<Q", file_size)
        self.send_and_ping(msg_generic(b"utxosnapshot", payload))

    def send_chunk(self, checkpoint_hash, offset, data):
        payload = ser_uint256(checkpoint_hash) + struct.pack("<Q", offset) + ser_string(data)
        self.send_and_ping(msg_generic(b"snapshotdata", payload))

    def count_chunk_requests(self):
        with p2p_lock:
            return self.message_count["getsnapdata"]


class SnapshotAdvertisementTest(BitcoinTestFramework):
    def set_test_params(self):
        self.setup_clean_chain = True
        self.num_nodes = 2
        self.extra_args = [["-fastprune"], ["-fastprune", "-debug=net"]]

    def setup_network(self):
        self.setup_nodes()

    def run_test(self):
        MESSAGEMAP.update({b"getutxosnap": msg_getutxosnap, b"getsnapdata": msg_getsnapdata})
        source, target = self.nodes
        services = NODE_NETWORK | NODE_WITNESS | NODE_SNAPSHOT
        peer_a = target.add_p2p_connection(SnapshotPeer(), services=services)
        peer_b = target.add_p2p_connection(SnapshotPeer(), services=services)
        snapshot_dir = target.chain_path / "snapshots"

        self.log.info("Unrequested checkpoint advertisements cannot initialize a download")
        with target.assert_debug_log(["Ignoring utxosnapshot"], unexpected_msgs=["Initialized download for checkpoint"]):
            peer_a.advertise(100, 1, 2, 128)
            peer_a.advertise(200, 3, 4, 128)
        assert_equal(list(snapshot_dir.glob("*.download")), [])
        assert_equal(peer_a.count_chunk_requests(), 0)

        self.log.info("Provide real headers but not blocks, so target requests its own checkpoint")
        address = source.get_deterministic_priv_key().address
        self.generatetoaddress(source, 250, address, sync_fun=self.no_op)
        headers = [from_hex(CBlockHeader(), source.getblockheader(source.getblockhash(h), False)) for h in range(1, 251)]
        height = 200  # Regtest mandatory prune depth is 100; latest checkpoint below 250.
        checkpoint_hex = source.getblockhash(height)
        checkpoint = int(checkpoint_hex, 16)
        source_path = source.chain_path / "snapshots" / f"{height}-{checkpoint_hex}.dat"
        source_hash_path = source_path.with_suffix(".dat.hash")
        self.wait_until(lambda: source_path.is_file() and source_hash_path.is_file())
        snapshot = source_path.read_bytes()
        utxo_hash = int.from_bytes(source_hash_path.read_bytes(), "little")
        assert 1 < len(snapshot) <= 1024 * 1024
        assert utxo_hash != 0

        peer_a.send_and_ping(msg_headers(headers))
        self.wait_until(lambda: target.getblockchaininfo()["headers"] == 250)
        target.setmocktime(int(time.time()) + 61)
        target.mockscheduler(60)
        peer_a.wait_until(lambda: peer_a.last_message.get("getutxosnap") is not None)
        with p2p_lock:
            assert_equal(peer_a.last_message["getutxosnap"].checkpoint_hash, checkpoint)

        self.log.info("Reject wrong checkpoint, height, zero/oversized file, and null UTXO hash")
        bad_adverts = [
            (height, checkpoint ^ 1, utxo_hash, len(snapshot)),
            (height + 1, checkpoint, utxo_hash, len(snapshot)),
            (height, checkpoint, utxo_hash, 0),
            (height, checkpoint, utxo_hash, MAX_SNAPSHOT_FILE_SIZE + 1),
            (height, checkpoint, 0, len(snapshot)),
        ]
        for args in bad_adverts:
            with target.assert_debug_log(["Ignoring utxosnapshot"], unexpected_msgs=["Initialized download for checkpoint"]):
                peer_b.advertise(*args)
        assert_equal(list(snapshot_dir.glob("*.download")), [])
        assert_equal(list(snapshot_dir.glob("*.hash")), [])
        assert_equal(peer_b.count_chunk_requests(), 0)

        self.log.info("Correct metadata initializes a download; conflicting peer advertisements do not join")
        final_path = snapshot_dir / source_path.name
        temp_path = final_path.with_suffix(".dat.download")
        with target.assert_debug_log([f"Initialized download for checkpoint {height}"]):
            peer_a.advertise(height, checkpoint, utxo_hash, len(snapshot))
        self.wait_until(temp_path.is_file)
        peer_a.wait_until(lambda: peer_a.message_count["getsnapdata"] > 0)
        assert_equal(temp_path.stat().st_size, 0)

        for conflicting_hash, conflicting_size in [(utxo_hash ^ 1, len(snapshot)), (utxo_hash, len(snapshot) + 1)]:
            with target.assert_debug_log(["conflicting metadata"]):
                peer_b.advertise(height, checkpoint, conflicting_hash, conflicting_size)
        peer_b.send_chunk(checkpoint, 0, b"bad")
        assert_equal(temp_path.stat().st_size, 0)
        assert_equal(peer_b.count_chunk_requests(), 0)

        self.log.info("Identical metadata joins the download; valid peers complete a real snapshot")
        midpoint = len(snapshot) // 2
        peer_a.send_chunk(checkpoint, 0, snapshot[:midpoint])
        assert_equal(temp_path.read_bytes(), snapshot[:midpoint])
        peer_b.advertise(height, checkpoint, utxo_hash, len(snapshot))
        peer_b.wait_until(lambda: peer_b.message_count["getsnapdata"] > 0)
        with p2p_lock:
            request = peer_b.last_message["getsnapdata"]
            assert_equal(request.checkpoint_hash, checkpoint)
            assert_equal(request.offset, midpoint)
        with target.assert_debug_log(["Download complete for"]):
            peer_b.send_chunk(checkpoint, midpoint, snapshot[midpoint:])
        assert_equal(final_path.read_bytes(), snapshot)
        assert not temp_path.exists()
        target.setmocktime(0)

        self.log.info("Activate the downloaded snapshot and sync remaining blocks from the real peer")
        self.connect_nodes(1, 0)
        self.wait_until(lambda: target.getblockcount() == 250, timeout=300)
        assert_equal(target.getbestblockhash(), source.getbestblockhash())
        assert target.getchainstates()["chainstates"][0]["snapshot_blockhash"] is not None
        assert_equal(target.gettxoutsetinfo("hash_serialized_3")["hash_serialized_3"],
                     source.gettxoutsetinfo("hash_serialized_3")["hash_serialized_3"])


if __name__ == "__main__":
    SnapshotAdvertisementTest(__file__).main()
