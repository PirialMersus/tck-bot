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
    def __init__(self, ttl_minutes: int):
        self.ttl = ttl_minutes * 60
        self.items: list[Event] = []

    def purge(self, now=None):
        now = now or time.time()
        self.items = [e for e in self.items if now - e.ts <= self.ttl]

    def add(self, ev: Event, now=None) -> bool:
        now = now or time.time()
        self.purge(now)
        if now - ev.ts > self.ttl:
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
        self.purge(now)
        return sorted(self.items, key=lambda e: -e.ts)
