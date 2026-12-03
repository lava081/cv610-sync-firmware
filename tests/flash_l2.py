#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Synthetic Ethernet-only checks: no network access or host changes."""
from pathlib import Path
import socket
import struct
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import flash_l2 as l2

LOCAL = bytes.fromhex("020000000001")
PEER = bytes.fromhex("020000000002")
SOURCE = "192.168.1.100"
TARGET = "192.168.1.168"


def reply(peer=PEER, ip=TARGET, target=LOCAL, target_ip=SOURCE, operation=2, vlan=0):
    ethernet = LOCAL + peer
    for _ in range(vlan):
        ethernet += struct.pack("!HH", 0x8100, 1)
    ethernet += b"\x08\x06"
    return (ethernet + struct.pack("!HHBBH", 1, 0x0800, 6, 4, operation) + peer +
            socket.inet_aton(ip) + target + socket.inet_aton(target_ip))


class FakeSocket:
    def __init__(self, clock, packets=()):
        self.clock, self.packets = clock, list(packets)
        self.sent = []
        self.bound = None
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def bind(self, address): self.bound = address
    def send(self, frame): self.sent.append((self.clock[0], frame))
    def settimeout(self, seconds): self.timeout = seconds
    def recvfrom(self, length):
        if self.packets:
            self.clock[0] += 0.001
            return self.packets.pop(0)
        self.clock[0] += self.timeout
        raise socket.timeout()


class ArpTests(unittest.TestCase):
    def decode(self, frame):
        return l2.decode_reply(frame, LOCAL, SOURCE, {TARGET})
    def test_reply_and_vlan(self):
        for tags in (0, 1, 2):
            self.assertEqual(self.decode(reply(vlan=tags)), (TARGET, "02:00:00:00:00:02"))
    def test_noise_and_malformed(self):
        good = reply()
        bad_frames = [good[:n] for n in range(len(good))]
        bad_frames += [reply(vlan=3), reply(operation=1), reply(peer=LOCAL),
                       reply(peer=b"\xff" * 6), reply(peer=bytes(6)),
                       reply(ip=SOURCE), reply(ip="192.168.1.99"),
                       reply(target=PEER), reply(target_ip=TARGET),
                       b"\xff" * 6 + good[6:], good[:12] + b"\x08\x00" + good[14:],
                       good[:6] + LOCAL + good[12:]]
        for frame in bad_frames:
            self.assertIsNone(self.decode(frame), frame.hex())
        for index, value in ((14, 1), (16, 1), (18, 5), (19, 6)):
            altered = bytearray(good)
            altered[index] = value
            self.assertIsNone(self.decode(altered))
    def probe(self, fake, **kwargs):
        return l2._probe("eth15", [TARGET], SOURCE, LOCAL,
                         socket_factory=lambda *a: fake, clock=lambda: fake.clock[0], **kwargs)
    def test_bound_interface_and_timing(self):
        fake = FakeSocket([0.0], [(reply(), ("tun0", 0, 0)),
                                  (reply(), ("eth15", 0, 4)),
                                  (reply(), ("eth15", 0, 0))])
        self.assertEqual(self.probe(fake, timeout=.2),
                         [{"ip": TARGET, "mac": "02:00:00:00:00:02", "interface": "eth15"}])
        self.assertEqual(fake.bound, ("eth15", 0))
        self.assertEqual(len(fake.sent), 2)
        self.assertGreaterEqual(fake.sent[1][0] - fake.sent[0][0], .05)
        self.assertAlmostEqual(fake.clock[0], .2)
        self.assertEqual(fake.sent[0][1][:6], b"\xff" * 6)
    def test_duplicate_address_fails(self):
        fake = FakeSocket([0.0], [(reply(), ("eth15", 0, 0)),
                     (reply(peer=bytes.fromhex("020000000003")), ("eth15", 0, 0))])
        with self.assertRaisesRegex(l2.L2Error, "Duplicate IPv4"):
            self.probe(fake)
    def test_deadline_can_stop_scan(self):
        fake = FakeSocket([0.0])
        self.assertEqual(self.probe(fake, timeout=.01), [])
        self.assertEqual(len(fake.sent), 1)
        self.assertAlmostEqual(fake.clock[0], .01)
    def test_unsent_candidate_is_noise(self):
        fake = FakeSocket([0.0], [(reply(ip="192.168.1.169"), ("eth15", 0, 0))])
        result = l2._probe("eth15", [TARGET, "192.168.1.169"], SOURCE, LOCAL,
                           timeout=.01, socket_factory=lambda *a: fake,
                           clock=lambda: fake.clock[0])
        self.assertEqual(result, [])
    def test_permission_error(self):
        def denied(*args): raise PermissionError("denied")
        with self.assertRaisesRegex(l2.L2Error, "CAP_NET_RAW"):
            l2._probe("eth15", [TARGET], SOURCE, LOCAL, socket_factory=denied)
    def test_verify_checks_identity_and_local_ip(self):
        with patch.object(l2, "interface_info", return_value=(SOURCE, LOCAL)), \
             patch.object(l2, "_probe", return_value=[{"ip": TARGET, "mac": "02:00:00:00:00:02", "interface": "eth15"}]):
            self.assertEqual(l2.verify("eth15", TARGET, "02:00:00:00:00:02")["ip"], TARGET)
            with self.assertRaisesRegex(l2.L2Error, "identity changed"):
                l2.verify("eth15", TARGET, "02:00:00:00:00:03")
            with self.assertRaisesRegex(l2.L2Error, "host's own"):
                l2.verify("eth15", SOURCE)
    def test_verify_no_reply(self):
        with patch.object(l2, "interface_info", return_value=(SOURCE, LOCAL)), \
             patch.object(l2, "_probe", return_value=[]):
            with self.assertRaisesRegex(l2.L2Error, "No direct Ethernet"):
                l2.verify("eth15", TARGET)
    def test_limits(self):
        fake = FakeSocket([0.0])
        for kwargs in ({"rate": 21}, {"rate": float("nan")}, {"rounds": 3}, {"timeout": -1}):
            with self.assertRaises(l2.L2Error): self.probe(fake, **kwargs)
        with self.assertRaisesRegex(l2.L2Error, "4096"):
            l2.discover("eth15", "192.168.0.0/16")
    def test_interface_ipv4_and_ethernet_enforcement(self):
        address = bytearray(256)
        address[20:24] = socket.inet_aton(SOURCE)
        hardware = bytearray(256)
        struct.pack_into("H", hardware, 16, 1)
        hardware[18:24] = LOCAL
        with patch.object(l2.socket, "if_nametoindex", return_value=15), \
             patch.object(l2.socket, "socket"), \
             patch.object(l2.fcntl, "ioctl", side_effect=[address, hardware]):
            self.assertEqual(l2.interface_info("eth15", SOURCE), (SOURCE, LOCAL))
        with patch.object(l2.socket, "if_nametoindex", return_value=15), \
             patch.object(l2.socket, "socket"), \
             patch.object(l2.fcntl, "ioctl", side_effect=[address, hardware]):
            with self.assertRaisesRegex(l2.L2Error, "actual IPv4"):
                l2.interface_info("eth15", "192.168.1.101")
        struct.pack_into("H", hardware, 16, 65534)
        with patch.object(l2.socket, "if_nametoindex", return_value=15), \
             patch.object(l2.socket, "socket"), \
             patch.object(l2.fcntl, "ioctl", side_effect=[address, hardware]):
            with self.assertRaisesRegex(l2.L2Error, "not an Ethernet"):
                l2.interface_info("tun0")
    def test_discovery_subnet_enforcement(self):
        with patch.object(l2, "interface_info", return_value=(SOURCE, LOCAL)), \
             patch.object(l2, "_probe", return_value=[]) as probe:
            self.assertEqual(l2.discover("eth15", "192.168.1.0/24"), [])
            targets = list(probe.call_args.args[1])
            self.assertEqual(len(targets), 254)
            with self.assertRaisesRegex(l2.L2Error, "outside"):
                l2.discover("eth15", "192.168.50.0/24")


if __name__ == "__main__":
    unittest.main()
