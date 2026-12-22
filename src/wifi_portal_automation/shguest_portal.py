"""Captive portal handler for SHGuestNet (healthcare guest WiFi, Aruba).

Protocol reconstructed 2026-12-04 from on-device probe captures
(``~/storage/shared/shguestnet_capture/capture_20261202_153222``) —
see DEVLOG for the full record.  Summary:

- The walled garden **never HTTP-redirects** the canary — every
  11-2x capture recorded ``redirect_url: ""`` for exactly this
  reason.  Instead it answers with a 200 whose body is a
  meta-refresh page rewriting the *request URL itself*::

      <meta http-equiv='refresh'
            content='1; url=http://<canary>?cmd=redirect&arubalp=<id>'>

- Requesting that URL is what makes the garden emit the real
  redirect to the Aruba login page (Instant/ClearPass style —
  ``arubalp`` is its session token).
- The login page's accept form is replayed generically
  (``parse_forms`` + :func:`form_post_data`): hidden fields echoed
  back, checkboxes checked, submit name/value included.  If a
  facility's variant has no replayable form, the handler saves the
  page under ``--debug-dir`` and refuses rather than guess.
- DNS can be blocked entirely during the first seconds of
  association (12-02 15:23 capture) — the caller retries.
"""

from __future__ import annotations

import argparse
import html
import logging
import re
import sys
import time
from pathlib import Path
from urllib.parse import urljoin

import requests
from requests import RequestException

from wifi_portal_automation.captive_portal import (
    DEFAULT_USER_AGENT,
    verify_internet_connectivity,
)
from wifi_portal_automation.portal_analyzer import (
    PortalForm,
    form_post_data,
    parse_forms,
)
from wifi_portal_automation.wifi_binding import InterfaceBoundAdapter
from wifi_portal_automation.wifi_dns import patched_getaddrinfo

logger = logging.getLogger("wifi_portal_automation.shguest_portal")

# Canary URL the probe/garden conversation starts from (plain HTTP
# so the garden can answer it).
CANARY_URL = "http://detectportal.firefox.com/canonical.html"

# Max meta-refresh hops to follow looking for the real login page —
# the Aruba flow can chain refreshes.
MAX_REFRESH_HOPS = 3

# Post-accept verify polling — the garden releases a few seconds
# after the accept POST (12-16 PAL103: verify failed 1s after
# POST=200, user browser was fine moments later).
VERIFY_RETRIES = 4
VERIFY_DELAY = 4.0


class ShguestPortalError(Exception):
    """SHGuestNet portal operation error."""

    pass


def extract_meta_refresh_url(page_html: str) -> str | None:
    """Extract the target URL from a meta-refresh tag.

    The Aruba hijack page carries ``<meta http-equiv='refresh'
    content='1; url=...'>``; attribute order and quoting vary.

    Args:
        page_html: Raw page HTML.

    Returns:
        The refresh target URL (HTML entities unescaped), or None.
    """
    for tag in re.findall(r"<meta\b[^>]*>", page_html, re.IGNORECASE):
        if "refresh" not in tag.lower():
            continue
        # The URL runs until the next quote, `>`, or whitespace;
        # `;` is kept (entities like &amp; carry one).
        m = re.search(r"url\s*=\s*['\"]?([^'\"> ]+)", tag, re.IGNORECASE)
        if m is None:
            continue
        return html.unescape(m.group(1).strip())
    return None


def find_accept_form(page_html: str) -> PortalForm | None:
    """Find the replayable accept form in an Aruba login page.

    Prefers a form with a checkbox (the typical TOS-accept shape);
    falls back to any form with a submit control or hidden fields.
    Returns None when the page has no replayable form — that variant
    (captive voucher, SMS code, etc.) cannot be automated blindly.

    Args:
        page_html: Raw login page HTML.

    Returns:
        The matching :class:`PortalForm`, or None.
    """
    forms = parse_forms(page_html)
    for form in forms:
        if form.checkboxes:
            return form
    for form in forms:
        if form.submits or form.hiddens:
            return form
    return None


def _save_debug_page(debug_dir: Path | None, name: str, content: str) -> None:
    """Save a failure artifact (portal page or POST response info)."""
    if debug_dir is None:
        return
    try:
        debug_dir.mkdir(parents=True, exist_ok=True)
        (debug_dir / name).write_text(content, encoding="utf-8")
        logger.info("Saved debug artifact %s", debug_dir / name)
    except OSError as e:
        logger.warning("Could not save debug artifact: %s", e)


def accept_shguest_portal(
    session: requests.Session | None = None,
    timeout: int = 10,
    debug_dir: Path | None = None,
) -> bool:
    """Accept the SHGuestNet portal via the Aruba meta-refresh flow.

    1. GET the canary — the garden answers 200 + meta-refresh
    2. Follow the rewritten ``?cmd=redirect&arubalp=`` URL; the
       garden intercepts it and redirects to the real login page
    3. Replay the accept form
    4. Verify internet connectivity

    Args:
        session: Optional requests session for interface binding.
        timeout: Request timeout in seconds.
        debug_dir: Directory for failure artifacts; None disables.

    Returns:
        True if internet access was verified after the POST (or the
        network was already open).

    Raises:
        ShguestPortalError: If the flow diverges from the expected
            shape (no meta-refresh, no replayable form).
    """
    get_func = session.get if session is not None else requests.get
    post_func = session.post if session is not None else requests.post
    headers = {"User-Agent": DEFAULT_USER_AGENT}

    logger.info("Probing canary for Aruba meta-refresh")
    try:
        canary = get_func(
            CANARY_URL,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
    except RequestException as e:
        raise ShguestPortalError(f"Canary request failed: {e}") from e

    body = canary.text or ""
    if canary.status_code == 200 and (
        body.strip().lower() == "success" or "<" not in body
    ):
        logger.info("Canary returned success — network already open")
        return verify_internet_connectivity(session=session)

    refresh_url = extract_meta_refresh_url(body)
    if refresh_url is None:
        _save_debug_page(debug_dir, "canary_no_refresh.html", body)
        raise ShguestPortalError(
            f"Canary answered {canary.status_code} with no meta-refresh "
            f"redirect — not the Aruba flow (page saved under {debug_dir})"
        )

    # The refresh target is the canary URL with the garden's
    # cmd=redirect&arubalp= params — requesting it triggers the real
    # redirect chain to the login page.
    target = urljoin(canary.url, refresh_url)
    logger.info("Following meta-refresh: %s", target)
    try:
        page = get_func(target, headers=headers, timeout=timeout)

        # The Aruba flow can chain another refresh before the login
        # page — hop until a form appears.
        hops = 0
        while not parse_forms(page.text):
            nxt = extract_meta_refresh_url(page.text)
            if nxt is None or hops >= MAX_REFRESH_HOPS:
                break
            page = get_func(
                urljoin(page.url, html.unescape(nxt)),
                headers=headers,
                timeout=timeout,
            )
            hops += 1
    except RequestException as e:
        raise ShguestPortalError(f"Login page fetch failed: {e}") from e

    logger.info(
        "Login page: status=%d, %d bytes, %d form(s), landed on %s",
        page.status_code,
        len(page.text),
        len(parse_forms(page.text)),
        page.url.split("?", 1)[0],
    )

    form = find_accept_form(page.text)
    if form is None or not form.action:
        _save_debug_page(debug_dir, "login_no_accept_form.html", page.text)
        raise ShguestPortalError(
            "No replayable accept form on the login page — this "
            f"facility may require a voucher/SMS (page saved under {debug_dir})"
        )

    post_url = urljoin(page.url, html.unescape(form.action))
    post_data = form_post_data(form)
    logger.info("Posting portal acceptance to %s", post_url.split("?", 1)[0])
    logger.info("POST fields: %s", sorted(post_data.keys()))

    post_headers = dict(headers)
    post_headers["Referer"] = page.url
    try:
        response = post_func(
            post_url,
            data=post_data,
            headers=post_headers,
            timeout=timeout,
            allow_redirects=True,
        )
    except RequestException as e:
        raise ShguestPortalError(f"Accept POST failed: {e}") from e
    logger.info(
        "POST response: status=%d, landed on %s",
        response.status_code,
        response.url.split("?", 1)[0],
    )

    if response.status_code not in (200, 302, 303):
        _save_debug_page(
            debug_dir,
            "portal_post_rejected.txt",
            f"status={response.status_code}\nurl={response.url}\n",
        )
        logger.warning("Portal POST returned %d", response.status_code)
        return False

    # The garden's release can lag the 200 by several seconds — the
    # 2026-12-16 PAL103 run got POST=200 + landed on the AUP form and
    # still read captive on the first probe.  Poll briefly before
    # declaring failure.
    ok = False
    for _ in range(VERIFY_RETRIES):
        time.sleep(VERIFY_DELAY)
        ok = verify_internet_connectivity(session=session)
        if ok:
            break
    logger.info("Internet verification after POST: %s", "OK" if ok else "FAILED")
    if not ok:
        _save_debug_page(
            debug_dir,
            "portal_verify_failed.txt",
            f"POST status={response.status_code}\nfinal_url={response.url}\n"
            "internet verification failed\n",
        )
    return ok


def _bound_interface(session: requests.Session | None) -> str | None:
    """Interface name when *session* is WiFi-bound, else None."""
    if session is None:
        return None
    adapter = session.get_adapter("http://")
    if isinstance(adapter, InterfaceBoundAdapter):
        return adapter.interface
    return None


def handle_shguest_connection(
    max_attempts: int = 3,
    attempt_delay: float = 3.0,
    session: requests.Session | None = None,
    debug_dir: Path | None = None,
) -> bool:
    """Handle the full SHGuestNet captive-portal flow with retries.

    Retries cover the transient window right after association when
    the garden's DNS gate is still up (observed on-device: a probe 7s
    after re-association hit NameResolutionError on both canaries).

    The ClearPass FQDN is split-horizon — invisible to cellular/public
    DNS, resolvable only on the guest network's own resolver — so
    ``patched_getaddrinfo`` routes failed lookups over the bound WiFi
    interface (observed 2026-12-17: all three attempts NXDOMAIN'd on
    the default-network resolver).

    Args:
        max_attempts: Maximum portal attempts.
        attempt_delay: Delay between attempts in seconds.
        session: Optional requests session for interface binding.
        debug_dir: Directory for failure artifacts; None disables.

    Returns:
        True if successfully connected with internet access.
    """
    time.sleep(2)

    with patched_getaddrinfo(_bound_interface(session)):
        for attempt in range(1, max_attempts + 1):
            try:
                logger.info(
                    "Portal accept attempt %d/%d", attempt, max_attempts
                )
                if accept_shguest_portal(
                    session=session, debug_dir=debug_dir
                ):
                    return True
            except ShguestPortalError as e:
                logger.warning("Attempt %d failed: %s", attempt, e)
            if attempt < max_attempts:
                time.sleep(attempt_delay)

    return False


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for the SHGuestNet portal handler.

    Args:
        argv: Command-line arguments (default: ``sys.argv[1:]``).

    Returns:
        0 on success, 1 on failure.
    """
    parser = argparse.ArgumentParser(
        description="Handle the SHGuestNet (Aruba) captive portal",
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
        help="Write logs to a file",
    )
    parser.add_argument(
        "--debug-dir",
        default=None,
        help="Save failure artifacts (portal HTML, POST rejections) here",
    )
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args(argv)

    log_level = logging.DEBUG if args.verbose else logging.INFO
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        datefmt="%H:%M:%S",
    )
    if args.log_file:
        try:
            handler = logging.FileHandler(args.log_file, mode="w")
            handler.setFormatter(
                logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
            )
            logging.getLogger().addHandler(handler)
        except OSError as e:
            print(f"Warning: cannot write to {args.log_file}: {e}")

    from wifi_portal_automation.wifi_binding import InterfaceBindingError, create_wifi_session

    try:
        session = create_wifi_session(args.interface)
    except InterfaceBindingError as e:
        logger.error("Cannot bind to WiFi interface: %s", e)
        return 1

    success = handle_shguest_connection(
        max_attempts=args.max_attempts,
        session=session,
        debug_dir=Path(args.debug_dir) if args.debug_dir else None,
    )

    logging.info("Run %s", "completed successfully" if success else "FAILED")
    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
