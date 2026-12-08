import math
import sqlite3
import threading
from collections import OrderedDict


class Trails:
    def __init__(self, path=None):
        self.lock = threading.Lock()
        self.segments = {}
        self.pending = {}
        self.previous = None
        self.db = sqlite3.connect(path, check_same_thread=False) if path else None
        if self.db:
            with self.db:
                self.db.execute("CREATE TABLE IF NOT EXISTS trails (zone TEXT, cell TEXT, ax REAL, ay REAL, "
                                "bx REAL, by REAL, PRIMARY KEY (zone, cell))")

    def reset(self):
        with self.lock:
            self.previous = None

    def observe(self, zone, point, timestamp):
        with self.lock:
            previous, self.previous = self.previous, (zone, point, timestamp)
            if not previous or previous[0] != zone or timestamp - previous[2] > .8:
                return
            before = previous[1]
            distance = math.dist(before, point)
            if not .15 <= distance <= 4:
                return
            # Spatial deduplication retains the measured endpoints for drawing.
            cells = sorted(tuple(round(value) for value in p) for p in (before, point))
            cell = repr(cells)
            entries = self.entries(zone)
            if cell in entries:
                return
            entries[cell] = (before, point)
            if len(entries) > 1500:
                entries.popitem(last=False)
            if self.db:
                self.pending[zone, cell] = (*before, *point)
                if len(self.pending) >= 30:
                    self.flush()

    def entries(self, zone):
        if zone not in self.segments:
            entries = OrderedDict()
            if self.db:
                rows = self.db.execute("SELECT cell, ax, ay, bx, by FROM trails WHERE zone=? "
                                       "ORDER BY rowid DESC LIMIT 1500", (zone,)).fetchall()
                for cell, ax, ay, bx, by in reversed(rows):
                    entries[cell] = ((ax, ay), (bx, by))
            self.segments[zone] = entries
        return self.segments[zone]

    def for_zone(self, zone):
        with self.lock:
            return list(self.entries(zone).values()) if zone else []

    def flush(self):
        with self.db:
            self.db.executemany("INSERT OR IGNORE INTO trails VALUES (?,?,?,?,?,?)",
                                ((zone, cell, *points) for (zone, cell), points in self.pending.items()))
            for zone in {zone for zone, _ in self.pending}:
                self.db.execute("DELETE FROM trails WHERE zone=? AND rowid NOT IN "
                                "(SELECT rowid FROM trails WHERE zone=? ORDER BY rowid DESC LIMIT 1500)",
                                (zone, zone))
        self.pending.clear()

    def close(self):
        with self.lock:
            if self.db:
                self.flush()
                self.db.close()
