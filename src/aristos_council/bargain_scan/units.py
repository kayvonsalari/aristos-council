"""The owner's own EODHD unit budget: a MONTHLY cap that resets on the 1st, and a hard stop per run.

EODHD's real limit (100,000 units a day, refused with HTTP 402, never billed) stays the backstop;
this ledger is the tighter, self-imposed one. A unit is written down BEFORE the request that
spends it, so a crash can only ever over-count.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from pathlib import Path


def month_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


@dataclass
class Refusal:
    reason: str          # "run stop" or "monthly cap"
    sentence: str


class UnitLedger:
    def __init__(self, path: Path, *, monthly_cap: int, run_stop: int, today: date) -> None:
        self.path = path
        self.monthly_cap = monthly_cap
        self.run_stop = run_stop
        self.month = month_key(today)
        self.today = today
        self.run_units = 0
        self._doc = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"months": {}}
        self._doc.setdefault("months", {})

    @property
    def month_units(self) -> int:
        return int(self._doc["months"].get(self.month, {}).get("units", 0))

    def refusal(self, cost: int) -> Refusal | None:
        """Why ``cost`` more units may NOT be spent now, or None when they may."""
        if self.run_units + cost > self.run_stop:
            return Refusal("run stop", f"the {self.run_stop:,}-unit stop for one run was reached")
        if self.month_units + cost > self.monthly_cap:
            return Refusal("monthly cap", f"the monthly cap of {self.monthly_cap:,} EODHD units "
                                          f"was reached ({self.month_units:,} used in {self.month})")
        return None

    def spend(self, cost: int, label: str) -> None:
        """Record ``cost`` units. Call BEFORE the request. Raises if it is not allowed."""
        refused = self.refusal(cost)
        if refused is not None:
            raise RuntimeError(refused.sentence)
        entry = self._doc["months"].setdefault(self.month, {"units": 0, "entries": []})
        entry["units"] = int(entry["units"]) + cost
        entry["entries"].append({"day": self.today.isoformat(), "units": cost, "what": label})
        self.run_units += cost
        self.save()

    def save(self) -> None:
        self._doc["monthly_cap"] = self.monthly_cap
        self._doc["note"] = ("Own cap, resets on the 1st of each month. EODHD's real limit is "
                             "100,000 units a day.")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._doc, indent=1), encoding="utf-8")
