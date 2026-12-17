import asyncio
import time
from dataclasses import dataclass

from geo import haversine_m

MOBILE_THREAT_KINDS = {"van", "patrol"}


@dataclass
class Event:
    ts: float
    lat: float
    lon: float
    place: str
    kind: str
    confirmations: int = 1


def _same_threat_group(kind_a: str, kind_b: str) -> bool:
    if kind_a == kind_b:
        return True
    return kind_a in MOBILE_THREAT_KINDS and kind_b in MOBILE_THREAT_KINDS


class Store:
    def __init__(self, ttl_minutes: int, checkpoint_ttl_minutes: int | None = None, groups_count: int = 0):
        self.write_lock = asyncio.Lock()
        self.ttl = ttl_minutes * 60
        self.checkpoint_ttl = (checkpoint_ttl_minutes * 60) if checkpoint_ttl_minutes is not None else self.ttl
        self.groups_count = groups_count
        self.last_message_ts: float | None = None
        self.last_event_ts: float | None = None
        self.items: list[Event] = []

    def record_group_message(self, ts: float | None = None):
        ts_val = ts if ts is not None else time.time()
        if self.last_message_ts is None or ts_val > self.last_message_ts:
            self.last_message_ts = ts_val

    def _item_ttl(self, ev: Event) -> float:
        return self.checkpoint_ttl if ev.kind == "checkpoint" else self.ttl

    def purge(self, now=None):
        now = now or time.time()
        self.items = [e for e in self.items if now - e.ts <= self._item_ttl(e)]

    def add(self, ev: Event, now=None) -> bool:
        now = now or time.time()
        self.purge(now)
        if now - ev.ts > self._item_ttl(ev):
            return False
        for existing in self.items:
            if _same_threat_group(existing.kind, ev.kind) and haversine_m(existing.lat, existing.lon, ev.lat, ev.lon) < 150:
                if ev.ts > existing.ts + 30:
                    existing.confirmations += 1
                existing.ts = max(existing.ts, ev.ts)
                if self.last_event_ts is None or ev.ts > self.last_event_ts:
                    self.last_event_ts = ev.ts
                if len(ev.place.strip()) > len(existing.place.strip()):
                    existing.place = ev.place.strip()
                return False
        self.items.append(ev)
        if self.last_event_ts is None or ev.ts > self.last_event_ts:
            self.last_event_ts = ev.ts
        return True

    def remove_near(
        self,
        lat: float,
        lon: float,
        radius_m: float = 300,
        cleared_ts: float | None = None,
        target_kinds: set[str] | None = None,
    ) -> int:
        before = len(self.items)
        kept = []
        for ev in self.items:
            within_radius = haversine_m(ev.lat, ev.lon, lat, lon) <= radius_m
            time_allows = cleared_ts is None or ev.ts <= cleared_ts + 60
            kind_matches = target_kinds is None or ev.kind in target_kinds
            if within_radius and time_allows and kind_matches:
                continue
            kept.append(ev)
        self.items = kept
        return before - len(self.items)

    def active(self, now=None) -> list[Event]:
        now = now or time.time()
        self.purge(now)
        return sorted(self.items, key=lambda e: -e.ts)

    def active_overview(self, now=None) -> list[Event]:
        return self.active(now)

    def load_events(self, events: list[Event], now=None) -> int:
        now = now or time.time()
        loaded = 0
        for ev in sorted(events, key=lambda item: item.ts):
            if self.add(ev, now=now):
                loaded += 1
        return loaded
