"""Google Flights through Apify's "Google Flights API" actor (lergassy/google-flights-api).

Google Flights lists every US airline -- Delta, United, American, Southwest, JetBlue,
Alaska and the low-cost carriers -- with Basic Economy fares, which no site we can read
from GitHub's runners does (docs/backup-fare-sources.md). Google refuses those runners
directly; this actor fetches through its own proxies, so being refused is its problem,
and it bills per itinerary row, with Apify's free plan including $5 of usage a month. The
row price has changed ($0.0002 until 2026-11-25, $0.001 since), so the budget measures
what runs actually cost rather than trusting a figure.

One search is one actor run, started and then checked on, so a dropped connection costs
a check, not a second billed run. It asks for the FFS_APIFY_OUTBOUNDS cheapest outbound
flights (default 5), each with up to 20 of its returns priced as the round trip's total;
every such pairing is stored. A route that allows stops but whose cheapest outbounds are
all connections gets a second, nonstop-only run, as Kayak gets a nonstop pass. Its
fallback to Kayak is turned off, so every row is Google's. The returns inside a row aren't
billed, and a run that finds nothing is free (measured).

A city code (NYC, LON) works, but Google answers it from its results page, which gives
each outbound's round-trip price and no returns: those rows are stored with the return
fields empty. Listing the airports instead isn't accepted, and a search per airport pair
would cost several times as much.
"""

import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from .. import redact
from ..models import SearchQuery
from .api import ApiScraper
from .base import ScraperError, SearchTimeoutError, SourceUnavailableError
from .google_flights import Itinerary, Leg, Segment, airports_for, env_count


def env_float(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, default))
        return value if value > 0 else default
    except ValueError:
        return default

logger = logging.getLogger(__name__)

ACTOR = "lergassy~google-flights-api"
RUNS_URL = f"https://api.apify.com/v2/acts/{ACTOR}/runs"
RUN_URL = "https://api.apify.com/v2/actor-runs/{}"
ITEMS_URL = "https://api.apify.com/v2/datasets/{}/items"
RUN_SECONDS = 600  # give up on a run that hasn't finished in this long: on 2026-12-01 Apify
# took over 5 minutes for several runs that then succeeded, unread
CHECK_RETRIES = 3  # a dropped status check or results fetch is retried; it costs nothing
LIMITS_URL = "https://api.apify.com/v2/users/me/limits"  # this cycle's usage and cap, and when it resets
OUTBOUNDS_ENV = "FFS_APIFY_OUTBOUNDS"
# The free plan stops at its monthly credit rather than charging, so the budget only
# spreads the credit over the month, in actor runs (a search is one run, or two with a
# nonstop rerun). A run's cost is the average Apify charged over this account's recent
# runs of the actor; until there are enough of them, FFS_APIFY_COST_PER_RUN.
COST_ENV, DEFAULT_COST_PER_RUN = "FFS_APIFY_COST_PER_RUN", 0.0025  # 3 rows at $0.001, measured 2026-12-03
COST_SAMPLE_RUNS, MIN_COST_SAMPLE = 200, 20
RESERVE_ENV, DEFAULT_RESERVE_USD = "FFS_APIFY_RESERVE_USD", 0.25
DAILY_RUNS_ENV, DEFAULT_DAILY_RUNS = "FFS_APIFY_DAILY_RUNS", 150  # also the cap if usage can't be read
FINISHED = {"SUCCEEDED", "FAILED", "ABORTED", "TIMED-OUT"}
RETURNS_PER_OUTBOUND = 20
NOT_FLIGHTS = {"search", "notice", "calendar_day", "error"}  # other kinds of row the actor can add


def _first(item: dict, *keys: str) -> Any:
    for key in keys:
        if item.get(key) not in (None, ""):
            return item[key]
    return None


def _moment(text: Any) -> Optional[datetime]:
    """Google's local time, "2027-03-15T15:05"; any offset is dropped, as for the other sources."""
    try:
        return datetime.fromisoformat(str(text).replace("Z", "")).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> Optional[int]:
    try:
        return int(value) if value is not None and not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


def _airport(value: Any) -> Optional[str]:
    """An airport code, whether given as "DEN" or as {"code": "DEN", ...}."""
    if isinstance(value, dict):
        value = _first(value, "code", "iata", "id", "airport")
    return value.upper() if isinstance(value, str) and len(value) == 3 else None


def _segment(part: dict) -> Segment:
    return Segment(
        airline=_first(part, "airline", "airlineName", "carrier"),
        flight_number=_first(part, "flightNumber", "flight_number", "number"),
        from_airport=_airport(_first(part, "from", "departureAirport", "origin", "departure_airport")),
        to_airport=_airport(_first(part, "to", "arrivalAirport", "destination", "arrival_airport")),
        depart=_moment(_first(part, "departAt", "departureTime", "departure_time", "departure")),
        arrive=_moment(_first(part, "arriveAt", "arrivalTime", "arrival_time", "arrival")),
        duration_min=_int(_first(part, "durationMinutes", "duration")),
        aircraft=_first(part, "aircraft", "airplane"),
        operated_by=_first(part, "operatedBy", "operatingCarrier", "operated_by"),
    )


def parse_leg(item: dict) -> Leg:
    """One direction: its flights if the row lists them, with the row's summary fields."""
    segments = [_segment(part) for part in item.get("legs") or [] if isinstance(part, dict)]
    layovers = [layover for layover in item.get("layovers") or [] if isinstance(layover, dict)]
    waits = [_int(_first(layover, "durationMinutes", "duration")) for layover in layovers]
    airlines = item.get("airline")
    return Leg(
        segments=segments,
        airline=airlines if isinstance(airlines, str) else None,
        depart=_moment(item.get("departAt")), arrive=_moment(item.get("arriveAt")),
        duration_min=_int(item.get("totalDurationMinutes")),
        stops=_int(item.get("stops")),
        layover_airports=[code for code in (_airport(_first(layover, "airport", "code")) for layover in layovers)
                          if code] or None,
        layover_min=sum(waits) if layovers and None not in waits else None,
    )


def _ends(leg: Leg) -> tuple:
    if leg.segments:
        return leg.segments[0].from_airport, leg.segments[-1].to_airport
    return None, None


def _flight_rows(rows: Any) -> List[dict]:
    if not isinstance(rows, list):
        raise ScraperError("apify: answer was not a list of rows")
    flights = [row for row in rows if isinstance(row, dict) and row.get("type") not in NOT_FLIGHTS]
    if not flights:
        errors = [row for row in rows if isinstance(row, dict) and row.get("type") == "error"]
        if errors:
            raise ScraperError("apify: the actor reported an error for this search")
    return flights


def parse_rows(query: SearchQuery, rows: Iterable[dict]) -> List[Itinerary]:
    """Every outbound paired with each of its returns, between the query's own airports."""
    origins, destinations = set(airports_for(query.origin)), set(airports_for(query.destination))
    found = []
    for row in rows:
        outbound = parse_leg(row)
        out_from, out_to = _ends(outbound)
        if (out_from and out_from not in origins) or (out_to and out_to not in destinations):
            continue
        options = [option for option in row.get("returnOptions") or [] if isinstance(option, dict)]
        if not options:
            # Google gave no returns (a city code's results page does this): the row's own
            # price is still the round trip's, with its cheapest return.
            price = row.get("price")
            if isinstance(price, (int, float)) and not isinstance(price, bool):
                found.append(Itinerary(outbound, Leg(), float(price), currency=row.get("currency") or "USD",
                                       price_level=row.get("priceLevel")))
            continue
        for option in options:
            total = _first(option, "totalPrice", "price", "roundTripPrice")
            if not isinstance(total, (int, float)):
                continue
            inbound = parse_leg(option)
            back_from, back_to = _ends(inbound)
            if (back_from and back_from not in destinations) or (back_to and back_to not in origins):
                continue
            found.append(Itinerary(outbound, inbound, float(total), currency=row.get("currency") or "USD",
                                   price_level=row.get("priceLevel")))
    return found


def measured_run_cost(runs: Any) -> Optional[float]:
    """The average charge of the finished runs in Apify's list of this actor's runs, or
    None with fewer than MIN_COST_SAMPLE of them."""
    items = (runs.get("data") or {}).get("items") if isinstance(runs, dict) else None
    costs = [float(run["usageTotalUsd"]) for run in items or []
             if isinstance(run, dict) and run.get("status") in FINISHED
             and isinstance(run.get("usageTotalUsd"), (int, float)) and not isinstance(run.get("usageTotalUsd"), bool)]
    return sum(costs) / len(costs) if len(costs) >= MIN_COST_SAMPLE else None


def daily_allowance(limits: dict, now: datetime, cost_per_run: float, reserve_usd: float) -> Optional[int]:
    """Actor runs today can afford: the month's credit left, less a reserve, spread evenly
    over the days left in the usage cycle. None if Apify's answer can't be read."""
    data = limits.get("data") if isinstance(limits, dict) else None
    try:
        cap = float(data["limits"]["maxMonthlyUsageUsd"])
        used = float(data["current"]["monthlyUsageUsd"])
        ends = datetime.fromisoformat(str(data["monthlyUsageCycle"]["endAt"]).replace("Z", "+00:00"))
    except (KeyError, TypeError, ValueError):
        return None
    days_left = max(1, -(-(ends.replace(tzinfo=None) - now).total_seconds() // 86400))
    return max(0, int((cap - used - reserve_usd) / days_left / cost_per_run))


class ApifyGoogleScraper(ApiScraper):
    name = "apify_google"
    key_env = "FFS_APIFY_TOKEN"
    timeout_s = 90.0  # each call waits at most a minute on Apify's side

    def __enter__(self) -> "ApifyGoogleScraper":
        super().__enter__()
        self.allowance: Optional[int] = None  # actor runs today; worked out at the first search
        self.used_at_start: Optional[float] = None
        self.searched = 0
        self.runs = 0
        return self

    def _auth(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}  # keeps the token out of the URL

    def _budget(self) -> int:
        """Today's share of the month's credit, in actor runs, read from Apify once a run."""
        fallback = env_count(DAILY_RUNS_ENV, DEFAULT_DAILY_RUNS)
        try:
            limits = self.request("GET", LIMITS_URL, headers=self._auth())
        except SourceUnavailableError:
            raise
        except ScraperError as error:
            logger.warning("apify: couldn't read the account's usage (%s); allowing %d runs", error, fallback)
            return fallback
        cost, source = self._run_cost()
        allowance = daily_allowance(limits, datetime.now(timezone.utc).replace(tzinfo=None), cost,
                                    env_float(RESERVE_ENV, DEFAULT_RESERVE_USD))
        if allowance is None:
            logger.warning("apify: the account's usage was unreadable; allowing %d runs", fallback)
            return fallback
        data = limits["data"]
        self.used_at_start = float(data["current"]["monthlyUsageUsd"])
        logger.info("apify: $%.2f of $%.2f used this cycle; today's share is %d actor runs at ~$%.4f each (%s)",
                    self.used_at_start, float(data["limits"]["maxMonthlyUsageUsd"]), allowance, cost, source)
        return min(allowance, fallback) if os.environ.get(DAILY_RUNS_ENV) else allowance

    def _run_cost(self) -> tuple:
        """What a run costs, and where the figure came from: the average of Apify's own
        record of recent runs if there are enough, else FFS_APIFY_COST_PER_RUN."""
        configured = env_float(COST_ENV, DEFAULT_COST_PER_RUN)
        try:
            runs = self.request("GET", RUNS_URL, params={"desc": 1, "limit": COST_SAMPLE_RUNS}, headers=self._auth())
        except SourceUnavailableError:
            raise
        except ScraperError:
            runs = None
        measured = measured_run_cost(runs)
        if measured is None:
            return configured, "too few past runs to measure; set figure"
        if measured <= 0:
            return configured, "past runs were all free; set figure"
        return measured, "measured over recent runs"

    def search(self, query: SearchQuery):
        if not getattr(self, "api_key", ""):
            return super().search(query)  # raises: no key
        if self.allowance is None:
            self.allowance = self._budget()
        if self.runs >= self.allowance:
            raise SourceUnavailableError(
                f"apify: today's share of the free credit is used ({self.runs} runs, {self.searched} searches)")
        self.searched += 1
        return super().search(query)

    def __exit__(self, exc_type, exc, tb) -> None:
        if self.searched and self.used_at_start is not None:
            try:
                used = float(self.request("GET", LIMITS_URL, headers=self._auth())["data"]["current"]["monthlyUsageUsd"])
                logger.info("apify: this run used ~$%.4f for %d searches in %d actor runs "
                            "(~$%.5f a search; Apify's figure can lag)",
                            used - self.used_at_start, self.searched, self.runs, (used - self.used_at_start) / self.searched)
            except (ScraperError, KeyError, TypeError, ValueError):
                pass
        super().__exit__(exc_type, exc, tb)

    def run_input(self, query: SearchQuery, nonstop: bool) -> Dict[str, Any]:
        outbounds = env_count(OUTBOUNDS_ENV, 5, minimum=1)
        return {
            "origin": query.origin, "destination": query.destination,
            "departureDate": query.depart_date.isoformat(), "returnDate": query.return_date.isoformat(),
            "adults": 1, "cabinClass": "economy", "currency": "USD", "market": "US", "language": "en",
            "maxStops": "0" if nonstop else "any", "sortBy": "price", "maxResults": outbounds,
            "resolveReturnFlights": True, "maxReturnResolutions": outbounds,
            "maxReturnOptions": RETURNS_PER_OUTBOUND,
            "kayakWhenGoogleEmpty": False, "fillMissingPricesFromKayak": False, "resolveBookingOptions": False,
            "includeSearchSummary": False, "includeRunSummary": False,
        }

    def _run(self, query: SearchQuery, nonstop: bool) -> List[dict]:
        """Start an actor run, wait for it, and fetch its rows."""
        self.runs += 1
        run = self.request("POST", RUNS_URL, params={"waitForFinish": 0}, body=self.run_input(query, nonstop),
                           headers=self._auth())["data"]
        started = time.monotonic()
        while run.get("status") in ("READY", "RUNNING"):
            if time.monotonic() - started > RUN_SECONDS:
                raise SearchTimeoutError(f"apify: run unfinished after {RUN_SECONDS}s")
            run = self._checked(RUN_URL.format(run["id"]), {"waitForFinish": 60})["data"]
        if run.get("status") != "SUCCEEDED":
            raise ScraperError(f"apify: run {str(run.get('status')).lower()}")
        return _flight_rows(self._checked(ITEMS_URL.format(run["defaultDatasetId"]), {"clean": "true", "format": "json"}))

    def _checked(self, url: str, params: Dict[str, Any]) -> Any:
        """A GET that is retried when the connection drops: reading a run is free."""
        for attempt in range(CHECK_RETRIES):
            try:
                return self.request("GET", url, params=params, headers=self._auth())
            except SearchTimeoutError:
                if attempt == CHECK_RETRIES - 1:
                    raise
                logger.warning("apify: reading the run failed (attempt %d); trying again", attempt + 1)

    def itineraries(self, query: SearchQuery) -> List[Itinerary]:
        rows = self._run(query, nonstop=query.nonstop_only)
        if not query.nonstop_only and rows and all(_int(row.get("stops")) for row in rows):
            logger.info("%s: cheapest outbounds all connect, so a nonstop-only run too", redact.label(query))
            rows += self._run(query, nonstop=True)
        return parse_rows(query, rows)
