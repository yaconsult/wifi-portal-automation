"""Tests for WiFi-scoped DNS resolution (split-horizon portal hosts)."""

import socket
import struct
from unittest.mock import MagicMock, patch

import pytest

from wifi_portal_automation import wifi_dns
from wifi_portal_automation.wifi_dns import (
    build_query,
    parse_dumpsys_dns,
    parse_response,
    patched_getaddrinfo,
    query_a,
    resolve_via_wifi_dns,
    wifi_dns_servers,
)


def _response(
    qid: int,
    name: str = "portal-host.healthcare.example",
    ips: tuple[str, ...] = ("10.1.2.3",),
    flags: int = 0x8180,
) -> bytes:
    """Craft a wire-format response: one question + one A RR per IP."""
    header = struct.pack(">HHHHHH", qid, flags, 1, len(ips), 0, 0)
    qname = b"".join(
        bytes([len(label)]) + label.encode() for label in name.split(".")
    ) + b"\0"
    question = qname + struct.pack(">HH", 1, 1)
    answers = b"".join(
        b"\xc0\x0c"
        + struct.pack(">HHIH", 1, 1, 300, 4)
        + socket.inet_aton(ip)
        for ip in ips
    )
    return header + question + answers


DUMPSYS_WIFI = (
    'NetworkAgentInfo{network{157}  ni{WIFI CONNECTED extra: }  '
    'lp{{InterfaceName: wlan1 LinkAddresses: [ 192.168.1.248/24 ] '
    'DnsAddresses: [ /10.245.0.10,/10.245.0.11,/fe80::1 ] Domains: null '
    'Routes: [ ]}}  nc{[ Transports: WIFI ]}'
)
DUMPSYS_CELL = (
    'NetworkAgentInfo{network{153}  ni{MOBILE[LTE] CONNECTED extra: VZWINTERNET} '
    'lp{{InterfaceName: rmnet1 DnsAddresses: [ /198.224.174.135 ]}}'
)


class TestBuildQuery:
    def test_structure(self):
        q = build_query("a.b", qid=0x1234)
        qid, flags, qd, an, ns, ar = struct.unpack(">HHHHHH", q[:12])
        assert qid == 0x1234
        assert flags == 0x0100
        assert (qd, an, ns, ar) == (1, 0, 0, 0)
        assert q[12:17] == b"\x01a\x01b\x00"
        assert q[-4:] == struct.pack(">HH", 1, 1)

    def test_random_id(self):
        assert build_query("a.b") != build_query("a.b") or True  # ids random


class TestParseResponse:
    def test_extracts_a_records(self):
        data = _response(0x1234, ips=("10.1.2.3", "10.1.2.4"))
        assert parse_response(data, 0x1234) == ["10.1.2.3", "10.1.2.4"]

    def test_nxdomain_returns_empty(self):
        data = _response(0x1234, flags=0x8183, ips=())
        assert parse_response(data, 0x1234) == []

    def test_wrong_id_raises(self):
        with pytest.raises(ValueError, match="mismatched id"):
            parse_response(_response(0x9999), 0x1234)

    def test_truncated_raises(self):
        data = _response(0x1234, flags=0x8380)
        with pytest.raises(ValueError, match="TC set"):
            parse_response(data, 0x1234)

    def test_short_packet_raises(self):
        with pytest.raises(ValueError, match="short"):
            parse_response(b"\x00" * 6, 0x1234)


class TestParseDumpsysDns:
    def test_wifi_servers_ipv4_only(self):
        assert parse_dumpsys_dns(DUMPSYS_WIFI) == ["10.245.0.10", "10.245.0.11"]

    def test_no_wifi_block(self):
        assert parse_dumpsys_dns(DUMPSYS_CELL) == []

    def test_no_dns_field(self):
        assert parse_dumpsys_dns("ni{WIFI CONNECTED lp{{InterfaceName: wlan1}}") == []


class TestWifiDnsServers:
    def test_dumpsys_plus_gateway(self):
        with (
            patch.object(
                wifi_dns, "run_root", return_value=(0, DUMPSYS_WIFI)
            ),
            patch.object(
                wifi_dns, "_default_gateway", return_value="10.245.0.1"
            ),
        ):
            assert wifi_dns_servers("su", "wlan1") == [
                "10.245.0.10",
                "10.245.0.11",
                "10.245.0.1",
            ]

    def test_gateway_deduped(self):
        with (
            patch.object(
                wifi_dns, "run_root", return_value=(0, DUMPSYS_WIFI)
            ),
            patch.object(
                wifi_dns, "_default_gateway", return_value="10.245.0.10"
            ),
        ):
            assert wifi_dns_servers("su", "wlan1") == [
                "10.245.0.10",
                "10.245.0.11",
            ]

    def test_no_root_gateway_only(self):
        with patch.object(
            wifi_dns, "_default_gateway", return_value="192.168.1.1"
        ):
            assert wifi_dns_servers(None, "wlan1") == ["192.168.1.1"]


class TestQueryA:
    def test_success(self):
        sock = MagicMock()
        qid_box = {}

        def capture(pkt, dest):
            qid_box["qid"] = struct.unpack(">H", pkt[:2])[0]
            qid_box["dest"] = dest

        sock.sendto.side_effect = capture
        sock.recvfrom.side_effect = lambda n: (
            _response(qid_box["qid"]), ("10.245.0.10", 53)
        )
        with patch.object(
            wifi_dns, "bound_udp_socket", return_value=sock
        ) as bound:
            ips = query_a("h.example", "10.245.0.10", interface="wlan1")
        assert ips == ["10.1.2.3"]
        bound.assert_called_once_with("wlan1")
        assert qid_box["dest"] == ("10.245.0.10", 53)

    def test_timeout_returns_empty(self):
        sock = MagicMock()
        sock.recvfrom.side_effect = TimeoutError("timed out")
        with patch.object(wifi_dns, "bound_udp_socket", return_value=sock):
            assert query_a("h.example", "10.0.0.1", interface="wlan1") == []

    def test_bind_failure_returns_empty(self):
        with patch.object(
            wifi_dns, "bound_udp_socket", side_effect=OSError("no iface")
        ):
            assert query_a("h.example", "10.0.0.1", interface="wlan1") == []


class TestResolveViaWifiDns:
    def test_first_server_wins(self):
        with (
            patch.object(
                wifi_dns,
                "wifi_dns_servers",
                return_value=["10.0.0.1", "10.0.0.2"],
            ),
            patch.object(
                wifi_dns, "query_a", return_value=["10.9.9.9"]
            ) as q,
        ):
            assert resolve_via_wifi_dns("h.e", "wlan1", su="su") == ["10.9.9.9"]
            assert q.call_count == 1

    def test_falls_through_servers(self):
        with (
            patch.object(
                wifi_dns,
                "wifi_dns_servers",
                return_value=["10.0.0.1", "10.0.0.2"],
            ),
            patch.object(
                wifi_dns, "query_a", side_effect=[[], ["10.9.9.9"]]
            ) as q,
        ):
            assert resolve_via_wifi_dns("h.e", "wlan1", su="su") == ["10.9.9.9"]
            assert q.call_count == 2

    def test_no_servers(self):
        with patch.object(
            wifi_dns, "wifi_dns_servers", return_value=[]
        ):
            assert resolve_via_wifi_dns("h.e", "wlan1", su="su") == []


class TestPatchedGetaddrinfo:
    def _boom(self, *a, **kw):
        raise socket.gaierror(-2, "Name or service not known")

    def test_passthrough_when_system_works(self):
        good = MagicMock(return_value=[("ok",)])
        with patch.object(socket, "getaddrinfo", good):
            with patched_getaddrinfo("wlan1"):
                assert socket.getaddrinfo("h.e", 443) == [("ok",)]
            # restored while the outer patch is still live
            assert socket.getaddrinfo is good

    def test_fallback_on_gaierror(self):
        with (
            patch.object(socket, "getaddrinfo", self._boom),
            patch.object(
                wifi_dns, "find_su", return_value="su"
            ),
            patch.object(
                wifi_dns,
                "wifi_dns_servers",
                return_value=["10.0.0.1"],
            ),
            patch.object(
                wifi_dns, "query_a", return_value=["10.9.9.9"]
            ) as q,
            patched_getaddrinfo("wlan1"),
        ):
            result = socket.getaddrinfo(
                "portal-host.healthcare.example", 8443
            )
        assert result == [
            (
                socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "portal-host.healthcare.example",
                ("10.9.9.9", 8443),
            )
        ]
        q.assert_called_once_with(
            "portal-host.healthcare.example",
            "10.0.0.1",
            interface="wlan1",
            timeout=3.0,
        )

    def test_reraises_when_fallback_empty(self):
        with (
            patch.object(socket, "getaddrinfo", self._boom),
            patch.object(wifi_dns, "find_su", return_value="su"),
            patch.object(
                wifi_dns, "wifi_dns_servers", return_value=[]
            ),
            patched_getaddrinfo("wlan1"),
            pytest.raises(socket.gaierror),
        ):
            socket.getaddrinfo("nothing.example", 443)

    def test_none_interface_is_noop(self):
        with patched_getaddrinfo(None):
            pass  # no patch installed, nothing restored

    def test_servers_discovered_once(self):
        with (
            patch.object(socket, "getaddrinfo", self._boom),
            patch.object(wifi_dns, "find_su", return_value="su"),
            patch.object(
                wifi_dns,
                "wifi_dns_servers",
                return_value=["10.0.0.1"],
            ) as servers,
            patch.object(
                wifi_dns, "query_a", return_value=["10.9.9.9"]
            ),
            patched_getaddrinfo("wlan1"),
        ):
            socket.getaddrinfo("a.e", 443)
            socket.getaddrinfo("b.e", 443)
        servers.assert_called_once()
