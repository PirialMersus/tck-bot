"""Хранилище отметок в памяти. Тексты сообщений не сохраняются."""
import time
from dataclasses import dataclass

from geo import haversine_m


@dataclass
class Event:
    ts: float
    lat: float
    lon: float
    place: str
    kind: str


class Store:
    def __init__(self, ttl_minutes: int, checkpoint_ttl_minutes: int | None = None):
        self.ttl = ttl_minutes * 60
        self.checkpoint_ttl = (checkpoint_ttl_minutes * 60) if checkpoint_ttl_minutes is not None else self.ttl
        self.items: list[Event] = []

    def _item_ttl(self, ev: Event) -> float:
        return max(self.ttl, self.checkpoint_ttl) if ev.kind == "checkpoint" else self.ttl

    def purge(self, now=None):
        now = now or time.time()
        self.items = [e for e in self.items if now - e.ts <= self._item_ttl(e)]

    def add(self, ev: Event, now=None) -> bool:
        now = now or time.time()
        self.purge(now)
        if now - ev.ts > self._item_ttl(ev):
            return False
        for e in self.items:
            if e.kind == ev.kind and haversine_m(e.lat, e.lon, ev.lat, ev.lon) < 150:
                e.ts = max(e.ts, ev.ts)
                return False
        self.items.append(ev)
        return True

    def remove_near(self, lat, lon, radius_m=300) -> int:
        before = len(self.items)
        self.items = [e for e in self.items if haversine_m(e.lat, e.lon, lat, lon) > radius_m]
        return before - len(self.items)

    def active(self, now=None) -> list[Event]:
        now = now or time.time()
        self.purge(now)
        return sorted((e for e in self.items if now - e.ts <= self.ttl), key=lambda e: -e.ts)

    def active_overview(self, now=None) -> list[Event]:
        now = now or time.time()
        self.purge(now)
        return sorted(self.items, key=lambda e: -e.ts)
