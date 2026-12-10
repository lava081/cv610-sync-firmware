#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Bounded Linux Ethernet ARP discovery; never changes addresses or routes.

An ARP reply proves an Ethernet peer answered, not that it is a camera. Callers
must still authenticate and inspect the board before authorizing a flash.
"""
import argparse
import errno
import fcntl
import ipaddress
import json
import math
import socket
import struct
import subprocess
import time


class L2Error(RuntimeError):
    pass


def _mac(value):
    try:
        parts = value.split(":")
        if len(parts) != 6 or any(len(p) != 2 for p in parts):
            raise ValueError()
        raw = bytes(int(p, 16) for p in parts)
        if raw[0] & 1 or raw == bytes(6):
            raise ValueError()
        return raw
    except (ValueError, AttributeError):
        raise L2Error("Expected a nonzero unicast Ethernet MAC address") from None


def _mac_text(raw):
    return ":".join(f"{b:02x}" for b in raw)


def _interface_ipv4s(interface, fallback_ip):
    """Return all configured IPv4 interface objects on `interface`, primary first."""
    found = []
    try:
        out = subprocess.check_output(
            ["ip", "-4", "-o", "addr", "show", "dev", interface],
            text=True, stderr=subprocess.DEVNULL, timeout=2,
        )
        for line in out.splitlines():
            parts = line.split()
            if "inet" in parts:
                cidr = parts[parts.index("inet") + 1]
                found.append(ipaddress.IPv4Interface(cidr))
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    if not found:
        found.append(ipaddress.IPv4Interface(f"{fallback_ip}/32"))
    return found


def interface_info(interface, source_ip=None, target_ip=None):
    """Read the selected interface's actual IPv4/MAC, rejecting non-Ethernet."""
    if not isinstance(interface, str) or not interface or len(interface.encode()) > 15:
        raise L2Error("Invalid Linux interface name")
    request = struct.pack("256s", interface.encode())
    try:
        socket.if_nametoindex(interface)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
            address = fcntl.ioctl(control.fileno(), 0x8915, request)  # SIOCGIFADDR
            hardware = fcntl.ioctl(control.fileno(), 0x8927, request)  # SIOCGIFHWADDR
        if struct.unpack_from("H", hardware, 16)[0] != 1:  # ARPHRD_ETHER
            raise L2Error(f"{interface} is not an Ethernet interface")
        primary_ip = socket.inet_ntoa(address[20:24])
        local_mac = hardware[18:24]
        _mac(_mac_text(local_mac))
        ifaces = _interface_ipv4s(interface, primary_ip)
        ips = [str(item.ip) for item in ifaces]
        if source_ip is not None:
            wanted = str(ipaddress.IPv4Address(source_ip))
            if wanted not in ips:
                raise L2Error(f"Source IPv4 must match {interface}'s actual IPv4 ({', '.join(ips)})")
            return wanted, local_mac
        if target_ip is not None:
            target_addr = ipaddress.IPv4Address(target_ip)
            for item in ifaces:
                if target_addr in item.network:
                    return str(item.ip), local_mac
        return primary_ip, local_mac
    except (OSError, ValueError) as exc:
        raise L2Error(f"Cannot read Ethernet/IPv4 configuration for {interface}: {exc}") from exc


def arp_request(local_mac, source_ip, target_ip):
    return (b"\xff" * 6 + local_mac + b"\x08\x06" +
            struct.pack("!HHBBH", 1, 0x0800, 6, 4, 1) + local_mac +
            socket.inet_aton(source_ip) + bytes(6) + socket.inet_aton(target_ip))


def decode_reply(frame, local_mac, source_ip, candidates):
    """Validate an ARP reply addressed to us (including up to two VLAN tags).

    Candidate source IPv4, Ethernet/ARP sender MAC agreement and both target
    addresses are checked. Ignore unrelated, malformed and outgoing frames.
    """
    if len(frame) < 14 or frame[:6] != local_mac:
        return None
    kind = struct.unpack_from("!H", frame, 12)[0]
    offset = 14
    for _ in range(2):
        if kind not in (0x8100, 0x88a8):
            break
        if len(frame) < offset + 4:
            return None
        kind = struct.unpack_from("!H", frame, offset + 2)[0]
        offset += 4
    if kind != 0x0806 or len(frame) < offset + 28:
        return None
    if struct.unpack_from("!HHBBH", frame, offset) != (1, 0x0800, 6, 4, 2):
        return None
    sender = frame[offset + 8:offset + 14]
    sender_ip = socket.inet_ntoa(frame[offset + 14:offset + 18])
    target = frame[offset + 18:offset + 24]
    target_ip = socket.inet_ntoa(frame[offset + 24:offset + 28])
    if (sender != frame[6:12] or sender == local_mac or sender[0] & 1 or
            sender == bytes(6) or target != local_mac or target_ip != source_ip or
            sender_ip == source_ip or sender_ip not in candidates):
        return None
    return sender_ip, _mac_text(sender)


def _probe(interface, targets, source_ip, local_mac, *, rounds=2, rate=20,
           timeout=None, socket_factory=socket.socket, clock=time.monotonic):
    if not 1 <= rounds <= 2 or not 0 < rate <= 20 or not math.isfinite(rate):
        raise L2Error("ARP probing requires 1..2 rounds and a rate of at most 20 packets/s")
    targets = list(dict.fromkeys(str(ipaddress.IPv4Address(ip)) for ip in targets
                                 if str(ip) != source_ip))
    if len(targets) > 4096:
        raise L2Error("ARP discovery is limited to 4096 target addresses")
    if not targets:
        return []
    duration = len(targets) * rounds / rate + 1.0 if timeout is None else timeout
    if not math.isfinite(duration) or duration <= 0:
        raise L2Error("ARP timeout must be a positive finite number")
    candidates = set(targets)
    requested = set()
    found = {}
    try:
        # ETH_P_ALL also delivers tagged ARP. Bind keeps reception off other NICs.
        with socket_factory(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3)) as raw:
            raw.bind((interface, 0))
            deadline = clock() + duration
            next_send = clock()
            sent = 0
            while clock() < deadline:
                now = clock()
                if sent < len(targets) * rounds and now >= next_send:
                    raw.send(arp_request(local_mac, source_ip, targets[sent % len(targets)]))
                    requested.add(targets[sent % len(targets)])
                    sent += 1
                    # No catch-up bursts after scheduler stalls.
                    next_send = clock() + 1.0 / rate
                wake = deadline if sent >= len(targets) * rounds else min(deadline, next_send)
                raw.settimeout(max(0.000001, wake - clock()))
                try:
                    frame, address = raw.recvfrom(65535)
                except socket.timeout:
                    continue
                if not address or address[0] != interface or (len(address) > 2 and address[2] == 4):
                    continue
                reply = decode_reply(frame, local_mac, source_ip, candidates & requested)
                if reply is None:
                    continue
                ip, mac = reply
                if ip in found and found[ip] != mac:
                    raise L2Error(f"Duplicate IPv4 address {ip}: multiple Ethernet MAC addresses replied")
                found[ip] = mac
    except PermissionError as exc:
        raise L2Error("Raw ARP requires root or CAP_NET_RAW on the selected Ethernet interface") from exc
    except OSError as exc:
        if exc.errno in (errno.EPERM, errno.EACCES):
            raise L2Error("Raw ARP requires root or CAP_NET_RAW on the selected Ethernet interface") from exc
        raise L2Error(f"ARP probe failed on {interface}: {exc}") from exc
    return [{"ip": ip, "mac": found[ip], "interface": interface}
            for ip in sorted(found, key=ipaddress.IPv4Address)]


def discover(interface, subnet, source_ip=None, *, rounds=2, rate=20, timeout=None):
    try:
        network = ipaddress.IPv4Network(subnet, strict=True)
    except ValueError as exc:
        raise L2Error(f"Invalid IPv4 discovery subnet: {exc}") from exc
    if network.num_addresses > 4096:
        raise L2Error("ARP discovery subnet is limited to 4096 addresses")
    actual_ip, local_mac = interface_info(interface, source_ip)
    if ipaddress.IPv4Address(actual_ip) not in network:
        raise L2Error(f"{interface}'s IPv4 ({actual_ip}) is outside discovery subnet {network}")
    return _probe(interface, network.hosts(), actual_ip, local_mac,
                  rounds=rounds, rate=rate, timeout=timeout)


def verify(interface, ip, mac=None, source_ip=None, *, timeout=1.0):
    try:
        ip = str(ipaddress.IPv4Address(ip))
    except ValueError as exc:
        raise L2Error(f"Invalid peer IPv4: {exc}") from exc
    expected = _mac_text(_mac(mac)) if mac is not None else None
    actual_ip, local_mac = interface_info(interface, source_ip, target_ip=ip)
    if ip == actual_ip:
        raise L2Error("Refusing to verify the host's own IPv4 as a board")
    peers = _probe(interface, [ip], actual_ip, local_mac, timeout=timeout)
    if not peers:
        raise L2Error(f"No direct Ethernet ARP reply from {ip} on {interface}")
    if expected is not None and peers[0]["mac"] != expected:
        raise L2Error(f"Ethernet identity changed for {ip}: expected {expected}, got {peers[0]['mac']}")
    return peers[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interface", required=True)
    parser.add_argument("--source-ip")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--subnet")
    action.add_argument("--verify-ip")
    parser.add_argument("--mac")
    parser.add_argument("--timeout", type=float)
    args = parser.parse_args()
    try:
        if args.subnet:
            if args.mac:
                parser.error("--mac requires --verify-ip")
            result = discover(args.interface, args.subnet, args.source_ip, timeout=args.timeout)
        else:
            result = verify(args.interface, args.verify_ip, args.mac, args.source_ip,
                            timeout=1.0 if args.timeout is None else args.timeout)
        print(json.dumps(result, sort_keys=True))
    except L2Error as exc:
        parser.exit(2, f"ARP verification: {exc}\n")


if __name__ == "__main__":
    main()
