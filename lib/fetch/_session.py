"""One browser that stays open across a run, entered through the front door.

Since 2026-12-04 immowelt's DataDome blocks every *cold* exposé request — a new
browser whose first page is /expose/<id> gets the 1 489-byte block page from
any address: GitHub runners, the VPS, the residential proxy alike. Its search
and home pages still load. A browser that first opens the home page, then a
search, then clicks a result is let through, and keeps being let through for
the exposés that follow (6 of 6 after the first, ~10 s each, 2026-12-05).

So this fetcher does what the stateless one in _seleniumbase.py must not: it
keeps its browser between fetches. The warm-up is the price of one search page
per browser, paid once per run and again only after a block.
"""

import threading

from seleniumbase import SB

from lib.exceptions import BotDetectedError, FetchNetworkError
from lib.helpers import get_network_error, has_bot_detection
from lib.logger import get_logger

logger = get_logger("_session")

# Seconds to let a page settle after navigation before the first look, then how
# long to poll for the caller's ready marker.
SETTLE_WAIT = 5
MARKER_WAIT = 20
MARKER_POLL = 2
# A fetch that takes longer is a hang, not a slow page; the watchdog closes the
# browser so the stuck CDP call returns, and the next fetch starts a new one.
FETCH_HARD_TIMEOUT = 150


class WarmBrowserSession:
    """A SeleniumBase browser warmed up on `warmup_urls`, reused per fetch.

    `click_selector`, when given, is clicked once on the last warm-up page —
    a real click on a result link, which is part of what DataDome wants to see.
    The SB(uc=True) launcher, not sb_cdp.Chrome with our stealth kwargs: the
    latter stayed blocked through the same warm-up (2026-12-05).
    """

    def __init__(self, warmup_urls: list[str], click_selector: str | None = None,
                 proxy_url: str | None = None):
        self.warmup_urls = warmup_urls
        self.click_selector = click_selector
        self.proxy_url = proxy_url.split("://", 1)[-1] if proxy_url else None
        self._ctx = None
        self._sb = None

    # --- lifecycle -------------------------------------------------------

    def _start(self) -> None:
        kwargs: dict = {"uc": True, "xvfb": True, "locale": "de"}
        if self.proxy_url:
            kwargs["proxy"] = self.proxy_url
        self._ctx = SB(**kwargs)
        sb = self._ctx.__enter__()
        self._sb = sb
        sb.activate_cdp_mode(self.warmup_urls[0])
        sb.sleep(SETTLE_WAIT + 1)
        for url in self.warmup_urls[1:]:
            sb.cdp.open(url)
            sb.sleep(SETTLE_WAIT + 1)
        html = sb.cdp.get_page_source()
        if has_bot_detection(html):
            raise BotDetectedError(self.warmup_urls[-1], len(html))
        if self.click_selector:
            links = sb.cdp.find_elements(self.click_selector)
            if links:
                # Not a leftover: since 2026-12-26 DataDome refuses every exposé
                # unless the result links' DOM properties were read before the
                # click. 0 of 14 runners got through without, 9 of 9 with it, and
                # waiting instead does not help (2026-12-27).
                for link in links:
                    link.get_attribute("href")
                links[0].click()
                sb.sleep(SETTLE_WAIT + 3)
            else:
                logger.warning(f"Warm-up found no '{self.click_selector}' to click.")
        logger.info(f"Browser warmed up on {len(self.warmup_urls)} pages.")

    def close(self) -> None:
        ctx, self._ctx, self._sb = self._ctx, None, None
        if ctx is not None:
            try:
                ctx.__exit__(None, None, None)
            except Exception:
                pass

    # --- fetching --------------------------------------------------------

    def _open(self, url: str, ready_marker: str | None) -> str:
        sb = self._sb
        sb.cdp.open(url)
        sb.sleep(SETTLE_WAIT)
        html = sb.cdp.get_page_source()
        net_error = get_network_error(html)
        if net_error:
            raise FetchNetworkError(url, net_error)
        if ready_marker:
            waited = 0
            while ready_marker not in html and not has_bot_detection(html) and waited < MARKER_WAIT:
                sb.sleep(MARKER_POLL)
                waited += MARKER_POLL
                html = sb.cdp.get_page_source()
        return html

    def _blocked(self, html: str, ready_marker: str | None) -> bool:
        if has_bot_detection(html):
            return True
        # DataDome's captcha page is ~21K and carries no text marker; the
        # missing content marker is what gives it away (see _content_arrived).
        if not ready_marker or ready_marker in html:
            return False
        head = html[:5000].lower()
        return "blocked" in head or "gesperrt" in head

    def _guarded(self, fn, *args):
        """Run fn on this thread with a watchdog that closes the browser on a hang."""
        timer = threading.Timer(FETCH_HARD_TIMEOUT, self._on_hang)
        timer.daemon = True
        timer.start()
        try:
            return fn(*args)
        finally:
            timer.cancel()

    def _on_hang(self) -> None:
        logger.error(f"Fetch stalled >{FETCH_HARD_TIMEOUT}s; closing the browser.")
        self.close()

    def fetch(self, url: str, ready_marker: str | None = None) -> str:
        """Return the page's HTML, or raise BotDetectedError.

        A block gets one retry in the same browser (the first exposé right after
        the warm-up click is sometimes refused), then one in a freshly warmed
        browser. A block after that is a wall, and the scraper's counter decides.
        """
        length = 0
        # 0: as is · 1: again in the same browser · 2: in a freshly warmed one
        for attempt in range(3):
            if attempt == 2:
                self.close()
            try:
                if self._sb is None:
                    self._guarded(self._start)
                html = self._guarded(self._open, url, ready_marker)
            except BotDetectedError as e:
                # The warm-up itself was refused; a new browser may fare better.
                self.close()
                length = e.html_len
                logger.info(f"Warm-up blocked (attempt {attempt + 1}/3).")
                continue
            except FetchNetworkError:
                self.close()
                raise
            except Exception as e:
                self.close()
                raise RuntimeError(f"Failed to fetch {url} in the warm session: {e}")
            if not self._blocked(html, ready_marker):
                return html
            length = len(html)
            logger.info(f"Blocked in the warm session ({length} chars, attempt {attempt + 1}/3).")
            if attempt == 0:
                self._sb.sleep(3)
        self.close()
        logger.warning(f"Blocked even after a fresh warm-up for {url} (len {length}).")
        raise BotDetectedError(url, length)
