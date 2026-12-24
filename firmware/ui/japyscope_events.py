"""JapyScope observing events reported to Visual Astro."""
from __future__ import annotations

import logging
import math
import uuid
from typing import Optional

from shared import astro

from .state import (
    JAPYSCOPE_EVENT_INACTIVITY_SECONDS, JAPYSCOPE_MATCH_TOLERANCE_DEGREES, _ActiveJapyScopeEvent,
    _describe_unmatched_position,
)

logger = logging.getLogger(__name__)


class JapyScopeEventMixin:
    def _start_japyscope_event(self) -> None:
        """Called the moment `_poll_slew()` confirms tracking on a fresh
        goto -- opens a JapyScope observing event for whatever object was
        selected. Any previously open event must already have been closed
        by whichever of `_begin_slew()`/the PARK_CONFIRM handler issued the
        command that led here; this never overwrites one still open (that
        would silently drop it instead of queuing it)."""
        if self._active_japyscope_event is not None:
            logger.warning("JapyScope event for %r still open at new tracking confirmation -- closing it first", self._active_japyscope_event.object_name)
            self._close_japyscope_event()
        obj = self.state.selected
        if obj is None or not obj.name:
            return
        self._active_japyscope_event = _ActiveJapyScopeEvent(
            object_name=obj.name, started_at=self.clock(), ra=obj.ra, dec=obj.dec,
            started_mono=self._mono(),
        )

    def _find_catalog_match_by_position(self, ra_deg: float, dec_deg: float) -> Optional[str]:
        """Best-effort reverse lookup for a manually-jogged-to position
        with no catalog selection behind it: the nearest catalog item
        within `JAPYSCOPE_MATCH_TOLERANCE_DEGREES` of (`ra_deg`,
        `dec_deg`), or `None` if nothing is close enough. `ra_deg`/
        `dec_deg` are equinox-of-date (the mount's own
        EQUATORIAL_EOD_COORD, same as `get_status()` reports); catalog
        items are stored in J2000 (`shared/astro.py`'s module docstring),
        so each candidate is precessed forward before comparing -- the
        same direction `IndiClient._ra_dec_to_indi()` precesses when
        slewing to one."""
        now = self.clock()
        best_name: Optional[str] = None
        best_sep = JAPYSCOPE_MATCH_TOLERANCE_DEGREES
        for catalog in self.catalogs.list_catalogs():
            for item in self.catalogs.list_items(catalog["id"]):
                item_ra_deg = astro.ra_to_degrees(item["ra"])
                item_dec_deg = astro.dec_to_degrees(item["dec"])
                if item_ra_deg is None or item_dec_deg is None:
                    continue
                item_ra_deg, item_dec_deg = astro.precess_j2000_to_date(item_ra_deg, item_dec_deg, now)
                sep = astro.angular_separation_degrees(ra_deg, dec_deg, item_ra_deg, item_dec_deg)
                if sep <= best_sep:
                    best_sep = sep
                    best_name = item["name"]
        return best_name

    def _start_japyscope_event_from_jog(self) -> None:
        """Opens a JapyScope observing event the first time a manual jog
        settles with none already open -- the equivalent of
        `_poll_slew()` confirming tracking after a catalog GoTo, but for
        "nudge the mount by hand from IDLE/TRACK" instead (see the IDLE
        jog comment above). Not from ALIGN_JOG: that jog centers a known
        alignment star, not an observing target. A later jog stop while
        this event is still open (fine-centering mid-observation) is a
        no-op here -- JapyScope wants one continuing event per target,
        not one per nudge -- and it only closes the same way a
        GoTo-sourced one does: a new GoTo, a park, or
        `_poll_japyscope_event_timeout()`'s inactivity timeout."""
        if self.state.screen == "ALIGN_JOG" or self._active_japyscope_event is not None:
            return
        if self._truth(self.runtime.get("parked", "false")):
            return  # the driver rejects jogs while parked: nothing was observed
        ra = self.runtime.get("ra", "")
        dec = self.runtime.get("dec", "")
        ra_deg = astro.ra_to_degrees(ra) if ra else None
        dec_deg = astro.dec_to_degrees(dec) if dec else None
        name = self._find_catalog_match_by_position(ra_deg, dec_deg) if ra_deg is not None and dec_deg is not None else None
        self._active_japyscope_event = _ActiveJapyScopeEvent(
            object_name=name or _describe_unmatched_position(ra, dec),
            started_at=self.clock(), ra=ra, dec=dec, started_mono=self._mono(),
        )

    def _close_japyscope_event(self) -> None:
        """Closes the open JapyScope event, if any, and queues it for
        Visual Astro -- unless it tracked its target for less than the
        configured minimum duration (`japyscope_min_duration_seconds`,
        default 85s per the spec's "1.42 min"), in which case it's
        discarded here and never reaches the offline outbox at all."""
        event = self._active_japyscope_event
        if event is None:
            return
        self._active_japyscope_event = None
        duration = max(0.0, self._mono() - event.started_mono)
        ended_at = event.started_at + duration  # not the wall clock, which NTP may have stepped
        try:
            threshold = float(self.settings.get("japyscope_min_duration_seconds", "85"))
        except (TypeError, ValueError):
            threshold = 85.0
        if not (math.isfinite(threshold) and threshold >= 0):
            threshold = 85.0
        if duration < threshold:
            logger.debug("JapyScope event for %r discarded: %.1fs below %.1fs threshold", event.object_name, duration, threshold)
            return
        self.events.enqueue(
            event_id=str(uuid.uuid4()), object_name=event.object_name,
            started_at=event.started_at, ended_at=ended_at, ra=event.ra, dec=event.dec,
        )

    def _poll_japyscope_event_timeout(self) -> None:
        """Closes an open JapyScope event on its own once it's been open
        for `JAPYSCOPE_EVENT_INACTIVITY_SECONDS` with no new goto/park --
        the "dlhá nečinnosť" auto-close case. Otherwise an event the owner
        never explicitly ends (walking away mid-session, leaving the mount
        tracking) would simply never queue for upload."""
        event = self._active_japyscope_event
        if event is None:
            return
        if self._mono() - event.started_mono >= JAPYSCOPE_EVENT_INACTIVITY_SECONDS:
            self._close_japyscope_event()
