"""WiFi-scoped DNS resolution for split-horizon portal hosts.

Python's ``getaddrinfo`` goes through Android's netd, which sends
queries to the *default* network's resolver.  While WiFi is
unvalidated that default is cellular — and when Private DNS is
enabled, every query goes to the provider's public resolver instead.
Either way, internal-only portal names never resolve.  Observed
on-device 2026-12-17: ``portal-host.healthcare.example`` (the venue's
ClearPass FQDN, NXDOMAIN on every public resolver) made the
SHGuestNet handler's login-page fetch fail with
``NameResolutionError`` on all attempts — while the captive-portal
sign-in browser, bound to WiFi, resolved it fine.

This module resolves names the way that browser does: a UDP query
to the WiFi network's DHCP-assigned DNS server from a socket bound
to the WiFi interface.  :func:`patched_getaddrinfo` installs the
fallback only for names the system resolver fails on, so public
resolution is untouched and TLS/SNI/certificate checks still see
the real hostname.
"""

from __future__ import annotations

import logging
import random
import re
import socket
import struct
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from wifi_portal_automation.root_shell import find_su, run_root
from wifi_portal_automation.wifi_binding import bound_udp_socket

logger = logging.getLogger("wifi_portal_automation.wifi_dns")

_DNS_PORT = 53
_TYPE_A = 1
_CLASS_IN = 1
_RCODE_MASK = 0x0F
_FLAG_TRUNCATED = 0x0200


def _encode_name(name: str) -> bytes:
    """Encode a dotted hostname as DNS question labels."""
    out = bytearray()
    for label in name.rstrip(".").split("."):
        out.append(len(label))
        out += label.encode("ascii")
    out.append(0)
    return bytes(out)


def build_query(name: str, qid: int | None = None) -> bytes:
    """Build a minimal recursive A-record DNS query.

    Args:
        name: Hostname to resolve.
        qid: Query ID; random when None.

    Returns:
        Wire-format query packet.
    """
    if qid is None:
        qid = random.randrange(0x10000)
    header = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    return header + _encode_name(name) + struct.pack(">HH", _TYPE_A, _CLASS_IN)


def _skip_name(data: bytes, offset: int) -> int:
    """Return the offset past a DNS name, following a pointer's size.

    Compression pointers (0xC0) terminate the name in-place — the
    pointed-to bytes are elsewhere, but for *skipping* only the two
    pointer bytes count.
    """
    while True:
        if offset >= len(data):
            raise ValueError("truncated name")
        length = data[offset]
        if length & 0xC0 == 0xC0:
            return offset + 2
        if length == 0:
            return offset + 1
        offset += 1 + length


def parse_response(data: bytes, qid: int) -> list[str]:
    """Extract A-record IPv4 addresses from a DNS response.

    Args:
        data: Raw response packet.
        qid: Expected query ID (mismatched packets are rejected).

    Returns:
        List of IPv4 addresses (empty on NXDOMAIN or no A records).

    Raises:
        ValueError: On malformed packets.
    """
    if len(data) < 12:
        raise ValueError("short response")
    rid, flags, qdcount, ancount, _, _ = struct.unpack(
        ">HHHHHH", data[:12]
    )
    if rid != qid:
        raise ValueError("mismatched id")
    if flags & _RCODE_MASK != 0:
        return []
    if flags & _FLAG_TRUNCATED:
        raise ValueError("truncated response (TC set)")
    offset = 12
    for _ in range(qdcount):
        offset = _skip_name(data, offset) + 4  # name + QTYPE + QCLASS
    ips: list[str] = []
    for _ in range(ancount):
        offset = _skip_name(data, offset)
        if offset + 10 > len(data):
            raise ValueError("truncated answer")
        rtype, rclass, _ttl, rdlen = struct.unpack(
            ">HHIH", data[offset : offset + 10]
        )
        offset += 10
        rdata = data[offset : offset + rdlen]
        if len(rdata) != rdlen:
            raise ValueError("truncated rdata")
        if rtype == _TYPE_A and rclass == _CLASS_IN and rdlen == 4:
            ips.append(socket.inet_ntoa(rdata))
        offset += rdlen
    return ips


def parse_dumpsys_dns(text: str) -> list[str]:
    """Extract the WiFi agent's DNS servers from ``dumpsys connectivity``.

    Args:
        text: Raw dumpsys output.

    Returns:
        IPv4 DNS servers from the ``ni{WIFI`` agent's LinkProperties,
        e.g. ``["10.245.0.10", "10.245.0.11"]`` (empty if absent).
    """
    for line in text.splitlines():
        if "ni{WIFI" not in line:
            continue
        match = re.search(r"DnsAddresses:\s*\[([^\]]*)\]", line)
        if match is None:
            continue
        servers = [
            s.strip().lstrip("/") for s in match.group(1).split(",")
        ]
        return [s for s in servers if re.fullmatch(r"\d+\.\d+\.\d+\.\d+", s)]
    return []


def _default_gateway(interface: str) -> str | None:
    """Default gateway on *interface* from ``ip route``.

    Runs unprivileged — on Android the per-network route table is
    readable from the shell user but may be empty for app uids; the
    caller treats None as "no gateway candidate", not an error.

    Args:
        interface: WiFi interface name (e.g. ``wlan1``).

    Returns:
        Gateway IPv4 or None.
    """
    try:
        result = subprocess.run(
            ["ip", "route", "show", "table", "all"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in result.stdout.splitlines():
        match = re.match(
            r"default\s+via\s+(\d+\.\d+\.\d+\.\d+)\s+dev\s+(\S+)",
            line.strip(),
        )
        if match and match.group(2) == interface:
            return match.group(1)
    return None


def wifi_dns_servers(
    su: str | None,
    interface: str | None,
) -> list[str]:
    """Ordered DNS candidates on the WiFi network.

    DHCP-assigned servers from ``dumpsys connectivity`` (root) first;
    the interface's default gateway last — a weak guess, but a real
    resolver on small guest networks.

    Args:
        su: Root shell from :func:`find_su`, or None.
        interface: WiFi interface name.

    Returns:
        IPv4 candidate list (may be empty).
    """
    servers: list[str] = []
    if su is not None:
        rc, out = run_root(su, "dumpsys connectivity", timeout=15)
        if rc == 0:
            servers = parse_dumpsys_dns(out)
        if not servers:
            logger.info("dumpsys connectivity gave no WiFi DNS servers")
    if interface is not None:
        gateway = _default_gateway(interface)
        if gateway is not None and gateway not in servers:
            servers.append(gateway)
    return servers


def query_a(
    host: str,
    server: str,
    interface: str | None = None,
    timeout: float = 3.0,
) -> list[str]:
    """One-shot A-record query against *server* over *interface*.

    Args:
        host: Hostname to resolve.
        server: DNS server IPv4.
        interface: Interface to bind the query socket to (None =
            default routing).
        timeout: Socket timeout in seconds.

    Returns:
        IPv4 addresses; empty on failure/NXDOMAIN.
    """
    qid = random.randrange(0x10000)
    query = build_query(host, qid)
    try:
        sock = (
            bound_udp_socket(interface)
            if interface is not None
            else socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        )
    except OSError as e:
        logger.debug("DNS socket bind failed on %s: %s", interface, e)
        return []
    try:
        sock.settimeout(timeout)
        sock.sendto(query, (server, _DNS_PORT))
        while True:
            data, _ = sock.recvfrom(4096)
            try:
                return parse_response(data, qid)
            except ValueError as e:
                if "mismatched id" in str(e):
                    continue  # stray packet — keep waiting
                logger.debug("bad DNS response from %s: %s", server, e)
                return []
    except OSError as e:
        logger.debug("DNS query to %s failed: %s", server, e)
        return []
    finally:
        sock.close()


def resolve_via_wifi_dns(
    host: str,
    interface: str,
    su: str | None = None,
    timeout: float = 3.0,
) -> list[str]:
    """Resolve *host* using the WiFi network's own DNS servers.

    Args:
        host: Hostname to resolve.
        interface: WiFi interface the DNS query and later connection
            should leave through.
        su: Root shell for ``dumpsys``; discovered lazily when None.
        timeout: Per-server query timeout.

    Returns:
        IPv4 addresses; empty when no server answers with an answer.
    """
    if su is None:
        su = find_su()
    servers = wifi_dns_servers(su, interface)
    if not servers:
        logger.info("No WiFi DNS candidates found for %s", interface)
        return []
    for server in servers:
        ips = query_a(host, server, interface=interface, timeout=timeout)
        if ips:
            logger.info(
                "Resolved %s via %s DNS %s -> %s",
                host,
                interface,
                server,
                ips,
            )
            return ips
    return []


@contextmanager
def patched_getaddrinfo(
    interface: str | None,
    su: str | None = None,
    timeout: float = 3.0,
) -> Iterator[None]:
    """Install a ``socket.getaddrinfo`` that falls back to WiFi DNS.

    The wrapped resolver tries the system path first and only queries
    the WiFi network's DNS when it raises ``gaierror`` — so public
    names resolve normally, and split-horizon portal names work while
    cellular is the default network (or Private DNS is on).  Restored
    on exit.  A no-op when *interface* is None (an unbound session
    can't direct queries over WiFi anyway).

    Args:
        interface: WiFi interface for fallback queries.
        su: Root shell for DNS-server discovery (lazy; only looked up
            when a fallback resolution is actually needed).
        timeout: Per-server query timeout.
    """
    if interface is None:
        yield
        return

    real_getaddrinfo = socket.getaddrinfo
    state: dict[str, Any] = {"su": su, "servers": None}

    def _fallback_ips(host: str) -> list[str]:
        if state["su"] is None:
            state["su"] = find_su()
        if state["servers"] is None:
            state["servers"] = wifi_dns_servers(state["su"], interface)
        for server in state["servers"]:
            ips = query_a(
                host, server, interface=interface, timeout=timeout
            )
            if ips:
                logger.info(
                    "Resolved %s via %s DNS %s -> %s",
                    host,
                    interface,
                    server,
                    ips,
                )
                return ips
        return []

    def _wrapped(
        host: Any,
        port: Any,
        family: int = 0,
        type_: int = 0,
        proto: int = 0,
        flags: int = 0,
    ) -> Any:
        try:
            return real_getaddrinfo(host, port, family, type_, proto, flags)
        except socket.gaierror:
            if not isinstance(host, str) or family == socket.AF_INET6:
                raise
            ips = _fallback_ips(host)
            if not ips:
                raise
            portnum = port if isinstance(port, int) else 0
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, host, (ip, portnum))
                for ip in ips
            ]

    socket.getaddrinfo = _wrapped  # type: ignore[assignment]
    try:
        yield
    finally:
        socket.getaddrinfo = real_getaddrinfo
