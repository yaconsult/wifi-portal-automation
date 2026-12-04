"""Android/Termux entry point for MVwifiAuto.

Reuses the same portal-handling logic as the Linux/NetworkManager
version, but routes HTTP traffic over WiFi to bypass Android's
cellular-preferred policy routing.

Designed to be called from Tasker via ``Run Shell`` (non-root) or run
directly from the Termux command line::

    wpa-android --once
    wpa-android --once --verbose
    wpa-android --once --verbose --log-file /sdcard/mvwifi.log

Requires:
    - Termux with Python 3.11+
    - ``requests`` installed (``pip install requests``)
    - cmvwifi already connected (via Tasker's Net → Connect to WiFi)
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

from wifi_portal_automation.captive_portal import (
    CaptivePortalError,
    handle_cmvwifi_connection,
)
from wifi_portal_automation.root_shell import find_su
from wifi_portal_automation.shguest_portal import handle_shguest_connection
from wifi_portal_automation.wifi_binding import (
    InterfaceBindingError,
    InterfaceBoundAdapter,
    create_wifi_session,
)
from wifi_portal_automation.wifi_nudge import (
    bounce_wifi,
    wifi_validated,
    write_timestamp,
)

logger = logging.getLogger("wifi_portal_automation.android")

# Per-SSID portal acceptor dispatch — every portal network the
# system can auto-accept maps to its handler here; unlisted SSIDs
# fall back to the municipal handler (cmvwifi/MVwifi share it).
PORTAL_HANDLERS = {
    "SHGuestNet": handle_shguest_connection,
}


def run_once(
    interface: str | None = None,
    verbose: bool = False,
    max_portal_attempts: int = 3,
    ssid: str | None = None,
    bind_retries: int = 5,
    bind_delay: float = 2.0,
) -> bool:
    """Run a single portal-handling cycle on Android.

    Assumes the phone is already associated with a portal SSID
    (handled by Tasker's WiFi Connected profiles).  This function
    creates a WiFi-bound HTTP session, dispatches to the per-SSID
    portal acceptor, and verifies internet connectivity.

    Args:
        interface: WiFi interface name. If None, auto-detects (tries
            wlan0, wlan1, etc.). Default: None.
        verbose: Enable debug logging.
        max_portal_attempts: Maximum captive portal retry attempts.
        ssid: Connected SSID — selects the acceptor in
            :data:`PORTAL_HANDLERS` (default: municipal handler).
        bind_retries: Bind attempts before giving up.  Right after a
            network switch the interface can briefly have no IPv4
            (observed: 12-02 15:37 recheck during the
            SHGuestNet→MVwifi handoff failed auto-detect) — a short
            retry window covers it.
        bind_delay: Seconds between bind attempts.

    Returns:
        True if internet access was established.
    """
    session = None
    for attempt in range(1, bind_retries + 1):
        try:
            session = create_wifi_session(interface)
            break
        except InterfaceBindingError as e:
            if attempt >= bind_retries:
                logger.error("Cannot bind to WiFi interface: %s", e)
                return False
            logger.info(
                "WiFi bind attempt %d/%d failed (%s) — retrying in %.0fs",
                attempt,
                bind_retries,
                e,
                bind_delay,
            )
            time.sleep(bind_delay)
    assert session is not None  # loop either breaks or returns

    adapter = session.get_adapter("http://")
    interface_name = (
        adapter.interface if isinstance(adapter, InterfaceBoundAdapter) else "?"
    )
    handler = PORTAL_HANDLERS.get(ssid) if ssid else None
    logger.info(
        "Handling %s captive portal via %s",
        ssid or "cmvwifi",
        interface_name,
    )
    if handler is not None:
        return handler(max_attempts=max_portal_attempts, session=session)
    return handle_cmvwifi_connection(
        max_attempts=max_portal_attempts,
        session=session,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for the Android/Termux version.

    Args:
        argv: Command-line arguments (default: ``sys.argv[1:]``).

    Returns:
        0 on success, 1 on failure.
    """
    parser = argparse.ArgumentParser(
        description="Handle cmvwifi captive portal on Android (via Termux)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run portal handling once and exit (default)",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Verbose logging",
    )
    parser.add_argument(
        "--interface",
        default=None,
        help="WiFi interface name (default: auto-detect wlan0/wlan1)",
    )
    parser.add_argument(
        "--max-attempts",
        type=int,
        default=3,
        help="Maximum portal retry attempts (default: 3)",
    )
    parser.add_argument(
        "--log-file",
        default=None,
        help="Write logs to a file (e.g. /sdcard/mvwifi.log)",
    )
    parser.add_argument(
        "--no-wifi-bounce",
        action="store_true",
        help="Don't toggle WiFi after handling a captive portal "
        "(default: bounce so Android re-validates immediately)",
    )
    parser.add_argument(
        "--portal-state-file",
        type=Path,
        default=Path.home() / ".cache" / "wifi_portal_automation" / "last_portal",
        metavar="PATH",
        help="Timestamp file recording the last portal handle "
        "(shared with the wifi_nudge recheck cooldown)",
    )

    args = parser.parse_args(argv)

    # Configure logging (console + optional file)
    log_level = logging.DEBUG if args.verbose else logging.INFO
    log_format = logging.Formatter(
        "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)

    # Console handler
    console_handler = logging.StreamHandler()
    console_handler.setLevel(log_level)
    console_handler.setFormatter(log_format)
    root_logger.addHandler(console_handler)

    # File handler (optional)
    if args.log_file:
        try:
            file_handler = logging.FileHandler(args.log_file, mode="w")
            file_handler.setLevel(log_level)
            file_handler.setFormatter(log_format)
            root_logger.addHandler(file_handler)
        except OSError as e:
            print(f"Warning: cannot write to {args.log_file}: {e}")

    # Whether Android currently reports the WiFi network unvalidated —
    # checked before handling so a successful run on a captive network
    # can bounce the radio and collapse NetworkMonitor's probe backoff
    # (observed on-device as a ~10 min lag between portal acceptance
    # and the VALIDATED flag).  Without root or a readable dumpsys the
    # flag stays False: the handler still runs, just no bounce.
    su = find_su() if not args.no_wifi_bounce else None
    captive = su is not None and wifi_validated(su) is False

    # CaptivePortalError propagates after the final retry — catch it
    # so the run still records its outcome line.  An uncaught
    # traceback leaves no "Run FAILED" marker, which troubleshooting
    # docs treat as "the process was killed" — a false diagnosis.
    try:
        success = run_once(
            interface=args.interface,
            verbose=args.verbose,
            max_portal_attempts=args.max_attempts,
        )
    except CaptivePortalError as e:
        logging.error("%s", e)
        logging.info("Run FAILED")
        return 1

    if success and captive and su is not None:
        # Stamp so the wifi_nudge recheck cooldown skips a redundant
        # re-handle while Android catches up.
        write_timestamp(args.portal_state_file)
        bounce_wifi(su)

    # The log file is overwritten each run (mode="w") and kept on
    # success, so its last line always records the outcome of the
    # most recent run — useful when debugging Tasker/plugin issues.
    logging.info(
        "Run %s", "completed successfully" if success else "FAILED"
    )

    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
