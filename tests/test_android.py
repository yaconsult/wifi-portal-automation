"""Tests for the Android/Termux entry point."""

from unittest.mock import MagicMock, patch

from wifi_portal_automation.android import main, run_once


class TestRunOnce:
    """Test the run_once function."""

    def test_successful_portal_handling(self):
        """Test successful portal handling with WiFi-bound session."""
        mock_session = MagicMock()

        with (
            patch(
                "wifi_portal_automation.android.create_wifi_session",
                return_value=mock_session,
            ),
            patch(
                "wifi_portal_automation.android.handle_cmvwifi_connection",
                return_value=True,
            ) as mock_handle,
        ):
            result = run_once(interface="wlan0", verbose=False)

        assert result is True
        mock_handle.assert_called_once()
        call_kwargs = mock_handle.call_args.kwargs
        assert call_kwargs["session"] is mock_session

    def test_binding_failure_returns_false(self):
        """Test that interface binding failure returns False."""
        from wifi_portal_automation.wifi_binding import InterfaceBindingError

        with (
            patch(
                "wifi_portal_automation.android.create_wifi_session",
                side_effect=InterfaceBindingError("no wlan0"),
            ),
            patch("wifi_portal_automation.android.time.sleep"),
        ):
            result = run_once(interface="wlan0")

        assert result is False

    def test_binding_retries_then_succeeds(self):
        """A transient bind failure (mid-handoff, no IPv4 yet) is
        retried before giving up."""
        from wifi_portal_automation.wifi_binding import InterfaceBindingError

        mock_session = MagicMock()
        with (
            patch(
                "wifi_portal_automation.android.create_wifi_session",
                side_effect=[
                    InterfaceBindingError("no ip yet"),
                    mock_session,
                ],
            ) as mock_create,
            patch("wifi_portal_automation.android.time.sleep"),
            patch(
                "wifi_portal_automation.android.handle_cmvwifi_connection",
                return_value=True,
            ),
        ):
            assert run_once() is True
            assert mock_create.call_count == 2

    def test_shguest_ssid_dispatches_to_aruba_handler(self):
        """ssid='SHGuestNet' routes to the Aruba acceptor, not the
        municipal handler."""
        mock_session = MagicMock()
        mock_shg = MagicMock(return_value=True)
        with (
            patch(
                "wifi_portal_automation.android.create_wifi_session",
                return_value=mock_session,
            ),
            patch.dict(
                "wifi_portal_automation.android.PORTAL_HANDLERS",
                {"SHGuestNet": mock_shg},
            ),
            patch(
                "wifi_portal_automation.android.handle_cmvwifi_connection",
            ) as mock_cmv,
        ):
            assert run_once(ssid="SHGuestNet") is True
        mock_shg.assert_called_once()
        assert mock_shg.call_args.kwargs["session"] is mock_session
        mock_cmv.assert_not_called()

    def test_other_ssid_uses_municipal_handler(self):
        mock_session = MagicMock()
        with (
            patch(
                "wifi_portal_automation.android.create_wifi_session",
                return_value=mock_session,
            ),
            patch(
                "wifi_portal_automation.android.handle_cmvwifi_connection",
                return_value=True,
            ) as mock_cmv,
        ):
            assert run_once(ssid="MVwifi") is True
        mock_cmv.assert_called_once()

    def test_portal_handling_failure_returns_false(self):
        """Test that portal handling failure returns False."""
        mock_session = MagicMock()

        with (
            patch(
                "wifi_portal_automation.android.create_wifi_session",
                return_value=mock_session,
            ),
            patch(
                "wifi_portal_automation.android.handle_cmvwifi_connection",
                return_value=False,
            ),
        ):
            result = run_once(interface="wlan0")

        assert result is False

    def test_custom_interface_passed_through(self):
        """Test that a custom interface is passed to create_wifi_session."""
        mock_session = MagicMock()

        with (
            patch(
                "wifi_portal_automation.android.create_wifi_session",
                return_value=mock_session,
            ) as mock_create,
            patch(
                "wifi_portal_automation.android.handle_cmvwifi_connection",
                return_value=True,
            ),
        ):
            run_once(interface="wlan1")

        mock_create.assert_called_once_with("wlan1")

    def test_max_attempts_passed_through(self):
        """Test that max_attempts is passed to handle_cmvwifi_connection."""
        mock_session = MagicMock()

        with (
            patch(
                "wifi_portal_automation.android.create_wifi_session",
                return_value=mock_session,
            ),
            patch(
                "wifi_portal_automation.android.handle_cmvwifi_connection",
                return_value=True,
            ) as mock_handle,
        ):
            run_once(max_portal_attempts=5)

        call_kwargs = mock_handle.call_args.kwargs
        assert call_kwargs["max_attempts"] == 5


class TestMain:
    """Test the CLI entry point."""

    def test_main_success(self):
        """Test that main returns 0 on success."""
        with patch("wifi_portal_automation.android.run_once", return_value=True):
            exit_code = main(["--once"])

        assert exit_code == 0

    def test_main_failure(self):
        """Test that main returns 1 on failure."""
        with patch("wifi_portal_automation.android.run_once", return_value=False):
            exit_code = main(["--once"])

        assert exit_code == 1

    def test_main_verbose_flag(self):
        """Test that --verbose flag is passed through."""
        with patch("wifi_portal_automation.android.run_once", return_value=True) as mock_run:
            main(["--once", "--verbose"])

        call_kwargs = mock_run.call_args.kwargs
        assert call_kwargs["verbose"] is True

    def test_main_custom_interface(self):
        """Test that --interface is passed through."""
        with patch("wifi_portal_automation.android.run_once", return_value=True) as mock_run:
            main(["--once", "--interface", "wlan1"])

        call_kwargs = mock_run.call_args.kwargs
        assert call_kwargs["interface"] == "wlan1"

    def test_main_custom_max_attempts(self):
        """Test that --max-attempts is passed through."""
        with patch("wifi_portal_automation.android.run_once", return_value=True) as mock_run:
            main(["--once", "--max-attempts", "5"])

        call_kwargs = mock_run.call_args.kwargs
        assert call_kwargs["max_portal_attempts"] == 5

    def test_main_portal_error_returns_1(self, caplog):
        """A CaptivePortalError after the final retry still records
        the outcome line and returns 1 — an uncaught traceback leaves
        no "Run FAILED" marker, which reads as 'process killed'."""
        import logging

        from wifi_portal_automation.captive_portal import CaptivePortalError

        with (
            patch(
                "wifi_portal_automation.android.run_once",
                side_effect=CaptivePortalError("portal gone"),
            ),
            caplog.at_level(logging.INFO),
        ):
            exit_code = main(["--once"])

        assert exit_code == 1
        assert "Run FAILED" in caplog.text

    def test_main_bounces_wifi_when_captive(self, tmp_path):
        """Captive pre-check + successful handle -> stamp + bounce."""
        stamp = tmp_path / "last_portal"
        with (
            patch("wifi_portal_automation.android.find_su", return_value="su"),
            patch("wifi_portal_automation.android.wifi_validated", return_value=False),
            patch("wifi_portal_automation.android.run_once", return_value=True),
            patch("wifi_portal_automation.android.bounce_wifi") as mock_bounce,
        ):
            exit_code = main(
                ["--once", "--portal-state-file", str(stamp)]
            )

        assert exit_code == 0
        mock_bounce.assert_called_once_with("su")
        assert stamp.exists()

    def test_main_no_bounce_when_validated(self, tmp_path):
        """Already-validated network -> handler runs, no bounce."""
        stamp = tmp_path / "last_portal"
        with (
            patch("wifi_portal_automation.android.find_su", return_value="su"),
            patch("wifi_portal_automation.android.wifi_validated", return_value=True),
            patch("wifi_portal_automation.android.run_once", return_value=True),
            patch("wifi_portal_automation.android.bounce_wifi") as mock_bounce,
        ):
            exit_code = main(
                ["--once", "--portal-state-file", str(stamp)]
            )

        assert exit_code == 0
        mock_bounce.assert_not_called()
        assert not stamp.exists()

    def test_main_no_bounce_flag_skips_check(self, tmp_path):
        """--no-wifi-bounce skips the dumpsys pre-check entirely."""
        with (
            patch("wifi_portal_automation.android.find_su") as mock_su,
            patch("wifi_portal_automation.android.run_once", return_value=True),
            patch("wifi_portal_automation.android.bounce_wifi") as mock_bounce,
        ):
            exit_code = main(
                [
                    "--once",
                    "--no-wifi-bounce",
                    "--portal-state-file",
                    str(tmp_path / "last_portal"),
                ]
            )

        assert exit_code == 0
        mock_su.assert_not_called()
        mock_bounce.assert_not_called()

    def test_main_no_bounce_on_failure(self, tmp_path):
        """A failed handle never bounces even when captive."""
        stamp = tmp_path / "last_portal"
        with (
            patch("wifi_portal_automation.android.find_su", return_value="su"),
            patch("wifi_portal_automation.android.wifi_validated", return_value=False),
            patch("wifi_portal_automation.android.run_once", return_value=False),
            patch("wifi_portal_automation.android.bounce_wifi") as mock_bounce,
        ):
            exit_code = main(
                ["--once", "--portal-state-file", str(stamp)]
            )

        assert exit_code == 1
        mock_bounce.assert_not_called()
        assert not stamp.exists()

    def test_log_file_kept_on_success(self, tmp_path):
        """Test that the log file is kept (overwritten) on success."""
        log_file = tmp_path / "mvwifi.log"
        log_file.write_text("some log content")

        with patch("wifi_portal_automation.android.run_once", return_value=True):
            main(["--once", "--log-file", str(log_file)])

        assert log_file.exists()
        assert "completed successfully" in log_file.read_text()

    def test_log_file_kept_on_failure(self, tmp_path):
        """Test that the log file is kept on failure."""
        log_file = tmp_path / "mvwifi.log"
        log_file.write_text("some log content")

        with patch("wifi_portal_automation.android.run_once", return_value=False):
            main(["--once", "--log-file", str(log_file)])

        assert log_file.exists()
        assert "FAILED" in log_file.read_text()

    def test_log_file_missing_on_success_no_error(self, tmp_path):
        """Test that an unwritable log file path doesn't cause an error."""
        log_file = tmp_path / "missing_dir" / "nonexistent.log"

        with patch("wifi_portal_automation.android.run_once", return_value=True):
            exit_code = main(["--once", "--log-file", str(log_file)])

        assert exit_code == 0
