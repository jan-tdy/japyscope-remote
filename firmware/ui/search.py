"""SmartSearch across local catalogs and CDS Sesame.

Sesame is deliberately optional.  A failed or slow network request returns
the local matches immediately and records SEARCH-001 instead of making the
controller unusable away from Wi-Fi.
"""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass
from typing import Iterable, Optional
from urllib.parse import quote
from xml.etree.ElementTree import ParseError

import requests
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

logger = logging.getLogger(__name__)

SESAME_URL = "https://cds.unistra.fr/cgi-bin/nph-sesame/-oxp/SNV?{query}"


def _ra_hours(degrees: str) -> str:
    """Sesame's decimal-degree RA as `05h 34m 32s`, the unit every other RA on the screens is in."""
    try:
        total = round(float(degrees) % 360 * 240) % 86400  # 360 deg = 24 h = 86400 s
    except ValueError:
        return degrees
    return f"{total // 3600:02d}h {total % 3600 // 60:02d}m {total % 60:02d}s"


@dataclass(frozen=True)
class SearchResult:
    name: str
    ra: str = ""
    dec: str = ""
    type: str = ""
    source: str = "local"
    alt: Optional[float] = None


def _normalise(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


class SmartSearch:
    def __init__(self, timeout: float = 3.0, session: Optional[requests.Session] = None):
        self.timeout = timeout
        self.session = session or requests.Session()

    def search(
        self, query: str, local_objects: Iterable[SearchResult]
    ) -> tuple[list[SearchResult], bool]:
        """Return `(results, online_available)` with local matches first."""
        needle = _normalise(query)
        # An empty needle (blank or symbols only) is a substring of every name.
        local = [item for item in local_objects if needle and needle in _normalise(item.name)]
        try:
            online = self.resolve_online(query)
        except (requests.RequestException, ParseError, DefusedXmlException, ValueError) as exc:
            logger.warning("SEARCH-001 online lookup failed; local results only: %s", exc)
            return local, False
        if online and all(_normalise(item.name) != _normalise(online.name) for item in local):
            local.append(online)
        return local, True

    def _get_with_deadline(self, url: str) -> requests.Response:
        """`requests`' timeout covers connect and each read, not the whole request and not
        DNS, so a dead nameserver or a trickling server could stall the UI thread for
        many seconds. Run the request in a worker and give up after `timeout` overall."""
        outcome: dict = {}

        def fetch() -> None:
            try:
                outcome["response"] = self.session.get(url, timeout=self.timeout)
            except BaseException as exc:  # noqa: BLE001 -- handed to the caller's thread
                outcome["error"] = exc

        worker = threading.Thread(target=fetch, daemon=True)
        worker.start()
        worker.join(self.timeout)
        if worker.is_alive():
            raise requests.Timeout(f"online lookup did not finish within {self.timeout:g} s")
        if "error" in outcome:
            raise outcome["error"]
        return outcome["response"]

    def resolve_online(self, query: str) -> Optional[SearchResult]:
        response = self._get_with_deadline(SESAME_URL.format(query=quote(query.strip(), safe="")))
        response.raise_for_status()
        root = ElementTree.fromstring(response.text)
        resolver = root.find(".//Resolver")
        if resolver is None:
            return None
        name = resolver.findtext("oname") or query.strip()
        ra = resolver.findtext("jradeg") or ""
        dec = resolver.findtext("jdedeg") or ""
        if not ra or not dec:
            return None
        return SearchResult(name=name, ra=_ra_hours(ra), dec=dec, source="sesame")
