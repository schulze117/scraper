import json
import re
from datetime import datetime
from typing import Any
from bs4 import BeautifulSoup, Tag
from lib.config import get_config, resolve_proxy
from lib.models import IMMOSCOUT_SEARCH_CATEGORIES, ListingSource, NewListing
from lib.exceptions import (
    ElementNotFoundError,
    NotBeautifulSoupError,
    ResultTailReachedError,
    StructureChangedError,
)
from .base import BaseFinder, run_finder

config = get_config()

# Since 2026-12-01 a result entry carries no dates at all and its id has moved
# one level down: `@id`, `@creation` and `@modification` used to sit on the
# entry itself, now only `realEstateId` and `resultlist.realEstate.@id` do. The
# id is therefore the one thing an entry must have; the dates are read when an
# entry still brings them and are otherwise left to the database (see
# extract_listing_data).
#
# Exchange flats and drafts are real offers we do not store. They used to be
# told apart by their missing `@creation`, which every entry now lacks, so they
# are recognised by their own markers instead.
UNSTORED_MARKERS = ("tenantNetwork", "draftListing")

def listing_id(entry: Any) -> str | None:
    """The listing's id, wherever this generation of the JSON keeps it."""
    if not isinstance(entry, dict):
        return None
    real_estate = entry.get("resultlist.realEstate")
    candidates = (
        entry.get("@id"),
        real_estate.get("@id") if isinstance(real_estate, dict) else None,
        entry.get("realEstateId"),
    )
    for candidate in candidates:
        if candidate not in (None, ""):
            return str(candidate)
    return None

def is_unstored_entry(entry: Any) -> bool:
    """An intact exchange flat or draft: a real offer, but not one we keep."""
    return (isinstance(entry, dict)
            and listing_id(entry) is not None
            and any(_is_truthy(entry.get(k)) for k in UNSTORED_MARKERS))

def _is_truthy(value: Any) -> bool:
    # The JSON is converted from XML, so booleans arrive as "true"/"false".
    if isinstance(value, str):
        return value.strip().lower() not in ("", "false", "0")
    return bool(value)

def has_listing_keys(entry: Any) -> bool:
    return listing_id(entry) is not None and not is_unstored_entry(entry)

def tail_markers(entries: list[Any]) -> str:
    """Which unstored kinds this page held — logged, never used as the condition."""
    counts: dict[str, int] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        kind = next((k for k in (*UNSTORED_MARKERS, "project") if _is_truthy(entry.get(k))), "untagged")
        counts[kind] = counts.get(kind, 0) + 1
    return ", ".join(f"{n}x {k}" for k, n in sorted(counts.items()))

def get_similar_entries(entry: dict[str, Any]) -> list[Any]:
    """The similarObject dicts nested under one result entry.

    similarObjects is a bonus field, so no shape it arrives in may take the page
    down with it — the main entries on that page are the data we actually came
    for. Returns [] for anything unexpected rather than raising.
    """
    groups = entry.get("similarObjects")
    if isinstance(groups, dict):
        groups = [groups]
    if not isinstance(groups, list) or not groups or not isinstance(groups[0], dict):
        return []

    similar = groups[0].get("similarObject")
    if isinstance(similar, dict):
        return [similar]
    return similar if isinstance(similar, list) else []

def _parse_date(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None

# "1.490.000 €", "883,50 €". Anything else ("ab 300.000 €", a range, "Preis auf
# Anfrage") is no single price and must not count as one.
_PRICE = re.compile(r"(\d{1,3}(?:\.\d{3})*|\d+)(?:,(\d{1,2}))?\s*€")
PRICE_KEYS = ("purchasePrice", "baseRent")

def listing_price(entry: dict[str, Any]) -> float | None:
    """The price shown on the results page, or None. Never raises: it is a bonus
    field, and the listing itself matters more."""
    groups = entry.get("attributes")
    for group in groups if isinstance(groups, list) else [groups]:
        attributes = group.get("attribute") if isinstance(group, dict) else None
        for attribute in attributes if isinstance(attributes, list) else [attributes]:
            if isinstance(attribute, dict) and attribute.get("key") in PRICE_KEYS:
                match = _PRICE.fullmatch(str(attribute.get("value")).strip())
                if match:
                    return float(match[1].replace(".", "") + "." + (match[2] or "0"))
    return None

def extract_listing_data(listing: dict[str, Any]) -> NewListing:
    """One listing from one entry.

    Without dates on the page, `created_at` falls back to the moment we first
    saw the listing (the database fills it in on insert and never overwrites
    it), and `modified_at` stays empty — the upsert keeps whatever is stored.
    What still tells us of an edit is the price: where it differs from the one
    we scraped, the database sets `modified_at` and the listing is scraped again
    (MARK_PRICE_CHANGES_SQL). Edits that leave the price alone go unnoticed.
    """
    external_id = listing_id(listing)
    if external_id is None:
        raise ValueError(f"No listing id in entry: {sorted(listing)}")

    return NewListing(
        external_id=external_id,
        created_at=_parse_date(listing.get("@creation")),
        modified_at=_parse_date(listing.get("@modification")),
        source=ListingSource.IMMOBILIENSCOUT24,
        price=listing_price(listing),
    )

class ImmoscoutFinder(BaseFinder):
    SOURCE = ListingSource.IMMOBILIENSCOUT24
    CONCURRENT_LOCATIONS = False
    BASE_URL = "https://www.immobilienscout24.de/Suche/shape"
    # After the WAF challenge clears, wait until the results JSON is actually in
    # the page (it hydrates in after the SSR shell) before capturing — see
    # get_json_data, which parses IS24.resultList.
    READY_MARKER = "IS24.resultList"
    # Newest-first, ~453 pages/category at ~30s each through the proxy — stop once
    # 3 consecutive pages have no new listings (page 1 carries pinned promoted
    # listings we usually already know, so a 1-page stop quit far too early), and
    # never crawl past MAX_PAGES as a safety net.
    STOP_WHEN_NO_NEW = True
    NO_NEW_PAGES_TO_STOP = 3
    MAX_PAGES = 40
    # A results page holds 20 entries. Fewer means the result set really does end
    # here; a full one with no pagination cannot — see get_pages_count.
    FULL_PAGE_ENTRIES = 20

    def __init__(self):
        method = config.find.immoscout.method
        super().__init__(method=method, proxy_url=resolve_proxy("find", "immoscout"))

    def get_categories(self):
        return IMMOSCOUT_SEARCH_CATEGORIES.items()

    def get_locations(self):
        return self.config.finder.locations.immoscout

    def build_url(self, category: str, location: str, page: int = 0) -> str:
        url = f"{self.BASE_URL}/{category}?shape={location}&enteredFrom=result_list&sorting=2"
        if page > 1:
            url += f"&pagenumber={page}"
        return url

    def get_json_data(self, soup: BeautifulSoup) -> dict[str, Any]:
        json_script_tag = soup.find("script", string=lambda text: text is not None and "IS24.resultList" in text)  # type: ignore

        if json_script_tag is None:
            raise ElementNotFoundError("Script tag containing JSON data")
        if type(json_script_tag) != Tag:
            raise NotBeautifulSoupError("json_script")

        json_data: str = (
            str(json_script_tag)
            .split("resultListModel: ")[1]
            .split("isUserLoggedIn")[0]
            .strip()[:-1]
            .replace(": undefined", ": null")
        )
        

        return json.loads(json_data)

    def get_result_entries(self, soup: BeautifulSoup) -> list[dict[str, Any]]:
        """The raw resultlistEntry list, normalised to a list.

        The JSON is converted from XML, so a page holding a single hit collapses
        resultlistEntry to a bare dict instead of a one-element list. Iterating
        that yields key strings, which look like unparsable entries — and with
        get_listings now raising on "nothing parsed", that would fail a perfectly
        good page.
        """
        json_data = self.get_json_data(soup)
        result_list = json_data["searchResponseModel"]["resultlist.resultlist"]["resultlistEntries"][0]

        entries = result_list.get("resultlistEntry")
        if isinstance(entries, dict):
            return [entries]
        return entries if isinstance(entries, list) else []

    def get_listings(self, soup: BeautifulSoup) -> list[NewListing]:
        result_entries = self.get_result_entries(soup)
        if not result_entries:
            self.logger.warning("No listings found on this page, skipping")
            return []

        listings: list[NewListing] = []
        skipped = 0

        for entry in result_entries:
            if not has_listing_keys(entry):
                skipped += 1
                continue
            listings.append(extract_listing_data(entry))

            # The same guard as above, so one odd similar object can never cost
            # the whole category its page 1.
            for similar_entry in get_similar_entries(entry):
                if not has_listing_keys(similar_entry):
                    skipped += 1
                    continue
                listings.append(extract_listing_data(similar_entry))

        # Nothing parsed. That is either the end of the result set or a renamed
        # field, and the two must not be confused: one is the crawl finishing,
        # the other is the crawl silently losing everything.
        #
        # A page made entirely of intact exchange flats and drafts says tail:
        # they are offers we do not store, and they sort behind the rest.
        # BaseFinder decides whether to believe it — it wants three such pages
        # in a row and real depth first, because a renamed id field must never
        # pass as "the category ended on page 1".
        if not listings and result_entries and all(is_unstored_entry(e) for e in result_entries):
            raise ResultTailReachedError(
                "resultlistEntry",
                f"all {len(result_entries)} entries intact but not stored ({tail_markers(result_entries)})",
            )

        # Skipping a stray entry is routine; skipping every one of them is a
        # renamed field, and it must not pass as "no new listings" — that scores
        # as new_count=0, feeds the early-stop streak, and exits the run green.
        if not listings:
            raise StructureChangedError(
                "resultlistEntry",
                f"{len(result_entries)} entries on the page, none carrying a listing id "
                f"(@id, resultlist.realEstate.@id or realEstateId)",
            )
        if skipped:
            self.logger.info(
                f"Skipped {skipped} of {len(result_entries)} entries on the page "
                f"({tail_markers(result_entries)}) — exchange flats and drafts are "
                f"expected; a rising share of 'untagged' is the warning before a "
                f"renamed id reaches all of them."
            )

        return listings

    def get_pages_count(self, soup: BeautifulSoup) -> int:
        pagination_buttons = soup.find_all(attrs={"data-testid": "pagination-button"})
        if len(pagination_buttons) >= 2:
            return int(pagination_buttons[-1].get_text(strip=True))

        # No pagination on this page: either the result set fits on one page, or
        # data-testid moved and the page count is no longer visible to us.
        # Answering 1 to both used to cap every category at page 1 while the run
        # still exited green — up to MAX_PAGES worth of listings, silently gone.
        # A full page cannot be a one-page result set, so that combination is the
        # selector breaking and has to fail loudly. Re-parsing the JSON here costs
        # milliseconds against a ~30 s fetch.
        # The trade is deliberate: a category with exactly FULL_PAGE_ENTRIES hits
        # and no pagination trips this falsely, costing one red run that fixes
        # itself on the next crawl. The silent version costs weeks of missing data.
        entry_count = len(self.get_result_entries(soup))
        if entry_count >= self.FULL_PAGE_ENTRIES:
            raise StructureChangedError(
                "pagination-button",
                f"{entry_count} entries on the page but no pagination buttons",
            )

        self.logger.info(f"No pagination buttons, {entry_count} entries — single-page result set.")
        return 1

# --- Entry Point ---
if __name__ == "__main__":
    run_finder(ImmoscoutFinder)