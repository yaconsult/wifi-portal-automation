"""Tests for the SHGuestNet (Aruba) captive portal handler."""

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from requests import RequestException

from wifi_portal_automation.shguest_portal import (
    CANARY_URL,
    ShguestPortalError,
    accept_shguest_portal,
    extract_meta_refresh_url,
    find_accept_form,
    handle_shguest_connection,
    main,
)

# Exact body captured on-device 2026-12-02 (both canaries got this):
# the garden answers 200 + a meta-refresh rewriting the URL itself.
CANARY_HIJACK = """
<html>
<head>
<meta http-equiv='refresh' content='1; url=http://detectportal.firefox.com/canonical.html?cmd=redirect&arubalp=12345'>
</head>
</html>
"""

# Minimal replica of a typical Aruba ClearPass TOS-accept page.
LOGIN_HTML = """
<html><body>
<form name='accept' action='https://securelogin.example/aruba/accept' method='post'>
  <input type="hidden" name="guest_id" value="g123" />
  <input type="hidden" name="redirect" value="http://a/?x=1&amp;y=2" />
  <input type='checkbox' name='tos' value='yes'>
  <input type='submit' name='accept_button' value='I Accept'>
</form>
</body></html>
"""

# Voucher/code-only variant — not replayable without a code.
CODE_ONLY_HTML = """
<html><body>
<form action='login'>
  <input type='text' name='voucher_code'>
  <input type='submit' value='Login'>
</form>
</body></html>
"""


def _resp(status=200, text="", url="http://x/"):
    r = MagicMock()
    r.status_code = status
    r.text = text
    r.url = url
    return r


class TestExtractMetaRefresh:
    def test_extracts_hijack_url(self):
        url = extract_meta_refresh_url(CANARY_HIJACK)
        assert url == (
            "http://detectportal.firefox.com/canonical.html"
            "?cmd=redirect&arubalp=12345"
        )

    def test_no_meta_tag(self):
        assert extract_meta_refresh_url("<html><body></body></html>") is None

    def test_meta_without_refresh(self):
        assert (
            extract_meta_refresh_url("<meta charset='utf-8'>") is None
        )

    def test_double_quoted(self):
        page = (
            '<meta http-equiv="refresh" '
            'content="0; url=https://p.example/login?a=1&amp;b=2">'
        )
        assert extract_meta_refresh_url(page) == (
            "https://p.example/login?a=1&b=2"
        )


class TestFindAcceptForm:
    def test_prefers_checkbox_form(self):
        form = find_accept_form(LOGIN_HTML)
        assert form is not None
        assert form.action == "https://securelogin.example/aruba/accept"

    def test_falls_back_to_any_form(self):
        assert find_accept_form(CODE_ONLY_HTML) is not None

    def test_empty_page_returns_none(self):
        assert find_accept_form("<html></html>") is None


class TestAcceptShguestPortal:
    def _session(self, responses):
        session = MagicMock()
        session.get.side_effect = responses
        session.post.return_value = _resp(302, url="https://done/")
        return session

    def test_successful_acceptance(self, tmp_path: Path):
        session = self._session(
            [
                _resp(200, CANARY_HIJACK, CANARY_URL),
                _resp(200, LOGIN_HTML, "https://p.example/login"),
            ]
        )
        with patch(
            "wifi_portal_automation.shguest_portal.verify_internet_connectivity",
            return_value=True,
        ):
            assert accept_shguest_portal(session=session) is True
        session.post.assert_called_once()
        post_data = session.post.call_args.kwargs["data"]
        assert post_data["guest_id"] == "g123"
        assert post_data["redirect"] == "http://a/?x=1&y=2"
        assert post_data["tos"] == "yes"
        assert post_data["accept_button"] == "I Accept"

    def test_already_open_network(self):
        session = self._session([_resp(200, "success\n", CANARY_URL)])
        with patch(
            "wifi_portal_automation.shguest_portal.verify_internet_connectivity",
            return_value=True,
        ):
            assert accept_shguest_portal(session=session) is True
        session.post.assert_not_called()

    def test_no_meta_refresh_raises_and_saves(self, tmp_path: Path):
        session = self._session(
            [_resp(200, "<html>random page</html>", CANARY_URL)]
        )
        with pytest.raises(ShguestPortalError):
            accept_shguest_portal(session=session, debug_dir=tmp_path)
        assert (tmp_path / "canary_no_refresh.html").exists()

    def test_no_accept_form_saves_page(self, tmp_path: Path):
        """A form-less landing page saves the artifact and raises."""
        session = self._session(
            [
                _resp(200, CANARY_HIJACK, CANARY_URL),
                _resp(200, "<html><body>JS-only portal</body></html>",
                      "https://p.example/login"),
            ]
        )
        with pytest.raises(ShguestPortalError):
            accept_shguest_portal(session=session, debug_dir=tmp_path)
        assert (tmp_path / "login_no_accept_form.html").exists()

    def test_post_rejected_returns_false(self, tmp_path: Path):
        session = self._session(
            [
                _resp(200, CANARY_HIJACK, CANARY_URL),
                _resp(200, LOGIN_HTML, "https://p.example/login"),
            ]
        )
        session.post.return_value = _resp(500)
        assert (
            accept_shguest_portal(session=session, debug_dir=tmp_path)
            is False
        )
        assert (tmp_path / "portal_post_rejected.txt").exists()

    def test_verify_fails_returns_false(self, tmp_path: Path):
        session = self._session(
            [
                _resp(200, CANARY_HIJACK, CANARY_URL),
                _resp(200, LOGIN_HTML, "https://p.example/login"),
            ]
        )
        with (
            patch(
                "wifi_portal_automation.shguest_portal.verify_internet_connectivity",
                return_value=False,
            ),
            patch("wifi_portal_automation.shguest_portal.time.sleep"),
        ):
            assert (
                accept_shguest_portal(session=session, debug_dir=tmp_path)
                is False
            )
        assert (tmp_path / "portal_verify_failed.txt").exists()

    def test_verify_retry_succeeds(self):
        """A slow garden release is caught by the verify retry —
        the 12-16 PAL103 run failed the probe 1s after a 200 POST."""
        session = self._session(
            [
                _resp(200, CANARY_HIJACK, CANARY_URL),
                _resp(200, LOGIN_HTML, "https://p.example/login"),
            ]
        )
        with (
            patch(
                "wifi_portal_automation.shguest_portal.verify_internet_connectivity",
                side_effect=[False, False, True],
            ) as m_verify,
            patch("wifi_portal_automation.shguest_portal.time.sleep"),
        ):
            assert accept_shguest_portal(session=session) is True
        assert m_verify.call_count == 3

    def test_canary_error_raises(self):
        session = MagicMock()
        session.get.side_effect = RequestException("DNS blocked")
        with pytest.raises(ShguestPortalError):
            accept_shguest_portal(session=session)


class TestHandleShguestConnection:
    def test_successful_connection(self):
        with (
            patch(
                "wifi_portal_automation.shguest_portal.accept_shguest_portal",
                return_value=True,
            ),
            patch("wifi_portal_automation.shguest_portal.time.sleep"),
        ):
            assert handle_shguest_connection() is True

    def test_retries_then_succeeds(self):
        with (
            patch(
                "wifi_portal_automation.shguest_portal.accept_shguest_portal",
                side_effect=[ShguestPortalError("dns"), True],
            ) as m,
            patch("wifi_portal_automation.shguest_portal.time.sleep"),
        ):
            assert handle_shguest_connection(max_attempts=3) is True
            assert m.call_count == 2

    def test_all_fail_returns_false(self):
        with (
            patch(
                "wifi_portal_automation.shguest_portal.accept_shguest_portal",
                side_effect=ShguestPortalError("nope"),
            ) as m,
            patch("wifi_portal_automation.shguest_portal.time.sleep"),
        ):
            assert handle_shguest_connection(max_attempts=2) is False
            assert m.call_count == 2

    def test_wifi_dns_fallback_installed_for_bound_session(self):
        """A WiFi-bound session wraps attempts in patched_getaddrinfo."""
        from wifi_portal_automation.wifi_binding import InterfaceBoundAdapter

        session = MagicMock()
        adapter = MagicMock(spec=InterfaceBoundAdapter)
        adapter.interface = "wlan1"
        session.get_adapter.return_value = adapter

        with (
            patch(
                "wifi_portal_automation.shguest_portal.accept_shguest_portal",
                return_value=True,
            ),
            patch("wifi_portal_automation.shguest_portal.time.sleep"),
            patch(
                "wifi_portal_automation.shguest_portal.patched_getaddrinfo"
            ) as pgi,
        ):
            assert handle_shguest_connection(session=session) is True
            pgi.assert_called_once_with("wlan1")

    def test_unbound_session_gets_no_dns_patch(self):
        """session=None -> interface None -> resolver untouched."""
        session = None

        with (
            patch(
                "wifi_portal_automation.shguest_portal.accept_shguest_portal",
                return_value=True,
            ),
            patch("wifi_portal_automation.shguest_portal.time.sleep"),
            patch(
                "wifi_portal_automation.shguest_portal.patched_getaddrinfo"
            ) as pgi,
        ):
            assert handle_shguest_connection(session=session) is True
            pgi.assert_called_once_with(None)


class TestMain:
    def test_bind_failure_returns_1(self):
        from wifi_portal_automation.wifi_binding import InterfaceBindingError

        with patch(
            "wifi_portal_automation.wifi_binding.create_wifi_session",
            side_effect=InterfaceBindingError("no wlan"),
        ):
            assert main(["--verbose"]) == 1

    def test_success_returns_0(self):
        with (
            patch(
                "wifi_portal_automation.wifi_binding.create_wifi_session",
                return_value=MagicMock(),
            ),
            patch(
                "wifi_portal_automation.shguest_portal.handle_shguest_connection",
                return_value=True,
            ),
        ):
            assert main([]) == 0

    def test_failure_returns_1(self):
        with (
            patch(
                "wifi_portal_automation.wifi_binding.create_wifi_session",
                return_value=MagicMock(),
            ),
            patch(
                "wifi_portal_automation.shguest_portal.handle_shguest_connection",
                return_value=False,
            ),
        ):
            assert main([]) == 1
