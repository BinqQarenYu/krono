"""
TradFi Institutional Session Watch (DST-Aware, Continental Transitions & NYSE Holidays)

Protects Binance USD-M TRADIFI_PERPETUAL equity contracts (NVDAUSDT, TQQQUSDT) from
6 empirically verified market-microstructure holes without restricting 24/7 crypto trading:
  1. Weekend Spot Closure & Sun Night / Mon Early Stale ATR (Fri close -> Mon 08:00 UTC)
  2. Asia Overnight Thin-Book Sweep (Mon-Fri 00:00-07:59 UTC)
  3. DST-Aware US Macro Data (08:30 ET) & US Cash Open Sweep (09:30-10:15 ET)
  4. US Cash Close & After-Hours Tech Earnings Print (>= 15:30 ET)
  5. Friday Pre-Close Cutoff (14:00 ET) & EOD Auto-Flatten (15:50 ET) -> zero weekend carry
  6. NYSE Full Holidays & 13:00 ET Early-Close Half-Days (2026-2027)
"""

from __future__ import annotations

import datetime
from typing import Tuple

try:
    from zoneinfo import ZoneInfo
    NY_TZ = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - fallback only if OS lacks tzdata
    NY_TZ = datetime.timezone(datetime.timedelta(hours=-5))


# Official NYSE Full-Day Market Closures (2026-2027)
NYSE_FULL_HOLIDAYS = frozenset({
    # 2026
    "2026-01-01",  # New Year's Day
    "2026-01-19",  # MLK Jr. Day
    "2026-02-16",  # Washington's Birthday
    "2026-04-03",  # Good Friday
    "2026-05-25",  # Memorial Day
    "2026-06-19",  # Juneteenth
    "2026-07-03",  # Independence Day (observed)
    "2026-09-07",  # Labor Day
    "2026-11-26",  # Thanksgiving
    "2026-12-25",  # Christmas Day
    # 2027
    "2027-01-01",  # New Year's Day
    "2027-01-18",  # MLK Jr. Day
    "2027-02-15",  # Washington's Birthday
    "2027-03-26",  # Good Friday
    "2027-05-31",  # Memorial Day
    "2027-06-18",  # Juneteenth (observed)
    "2027-07-05",  # Independence Day (observed)
    "2027-09-06",  # Labor Day
    "2027-11-25",  # Thanksgiving
    "2027-12-24",  # Christmas Day (observed)
})

# Official NYSE 13:00 ET Early-Close Half-Days (2026-2027)
NYSE_HALF_DAYS = frozenset({
    "2026-11-27",  # Day after Thanksgiving
    "2026-12-24",  # Christmas Eve
    "2027-11-26",  # Day after Thanksgiving
})


def _to_utc(now_utc: datetime.datetime) -> datetime.datetime:
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=datetime.timezone.utc)
    return now_utc.astimezone(datetime.timezone.utc)


def is_us_cash_open_blackout_dst(now_utc: datetime.datetime) -> bool:
    """
    DST-aware US Cash Open liquidity sweep blackout (09:00-10:15 America/New_York).
    Maps to 14:00-15:15 UTC in Winter (EST) and 13:00-14:15 UTC in Summer (EDT).
    """
    utc_dt = _to_utc(now_utc)
    ny_dt = utc_dt.astimezone(NY_TZ)
    if ny_dt.weekday() >= 5 or ny_dt.date().isoformat() in NYSE_FULL_HOLIDAYS:
        return False
    ny_hm = ny_dt.hour * 60 + ny_dt.minute
    return (9 * 60) <= ny_hm < (10 * 60 + 15)


def evaluate_tradfi_entry_window(now_utc: datetime.datetime) -> Tuple[bool, str]:
    """
    Returns (allowed: bool, reason_or_session: str) for NEW TradFi equity perp entries.
    Active entry windows (Mon-Fri, non-holiday):
      - LONDON_PREMARKET: 08:00 UTC -> 08:24 ET
      - US_CORE_TREND:    10:15 ET  -> 15:29 ET (13:59 ET on Fri; 11:29 ET on NYSE half-days)
    """
    utc_dt = _to_utc(now_utc)
    ny_dt = utc_dt.astimezone(NY_TZ)
    ny_date_str = ny_dt.date().isoformat()
    ny_hm = ny_dt.hour * 60 + ny_dt.minute

    # 1. Pure Weekend & Sun Night Stale-ATR Guard (either UTC or NY is Sat/Sun)
    if utc_dt.weekday() >= 5 or ny_dt.weekday() >= 5:
        return False, "WEEKEND_CLOSED: US equity spot closed until Mon 08:00 UTC London Open"

    # 2. NYSE Full Holiday Guard
    if ny_date_str in NYSE_FULL_HOLIDAYS:
        return False, f"NYSE_HOLIDAY: US equity markets closed ({ny_date_str})"

    # 3. Asia Overnight / Post-Weekend Stale ATR Block (00:00-07:59 UTC)
    if utc_dt.hour < 8:
        return False, "ASIA_OVERNIGHT_STALE_ATR: Blocked 00:00-07:59 UTC until London Open (08:00 UTC)"

    # 4. DST-Aware US Macro Data (08:30 ET) & US Cash Open Sweep (09:30-10:15 ET)
    if (8 * 60 + 25) <= ny_hm < (10 * 60 + 15):
        return False, "US_MACRO_AND_CASH_OPEN_SWEEP: Blocked 08:25-10:15 ET (DST-aware)"

    # 5. NYSE Half-Day Early Cutoff (11:30 ET on 13:00 ET close days)
    if ny_date_str in NYSE_HALF_DAYS and ny_hm >= (11 * 60 + 30):
        return False, f"NYSE_HALF_DAY_CUTOFF: No new TradFi entries after 11:30 ET ({ny_date_str})"

    # 6. Friday Early Pre-Close Cutoff (14:00 ET)
    if ny_dt.weekday() == 4 and ny_hm >= (14 * 60):
        return False, "FRIDAY_PRE_CLOSE_CUTOFF: No new TradFi entries after 14:00 ET Friday"

    # 7. US Cash Close & After-Hours Earnings Cutoff (15:30 ET)
    if ny_hm >= (15 * 60 + 30):
        return False, "US_CLOSE_AND_EARNINGS_BLOCK: No new TradFi entries after 15:30 ET"

    if ny_hm < (8 * 60 + 25):
        return True, "LONDON_PREMARKET"
    return True, "US_CORE_TREND"


def should_flatten_tradfi_eod(now_utc: datetime.datetime) -> Tuple[bool, str]:
    """
    Returns (should_flatten: bool, reason: str) for OPEN TradFi equity perp positions
    to eliminate Friday-to-Monday weekend gap & funding carry risk.
    Triggers at:
      - Friday >= 15:50 ET (10m before 16:00 ET US Cash Close)
      - NYSE Half-Day >= 12:50 ET (10m before 13:00 ET early close)
      - Weekend fail-safe (Sat/Sun NY time)
    """
    utc_dt = _to_utc(now_utc)
    ny_dt = utc_dt.astimezone(NY_TZ)
    ny_date_str = ny_dt.date().isoformat()
    ny_hm = ny_dt.hour * 60 + ny_dt.minute

    if ny_dt.weekday() >= 5:
        return True, "WEEKEND_FAILSAFE_FLATTEN"
    if ny_date_str in NYSE_HALF_DAYS and ny_hm >= (12 * 60 + 50):
        return True, f"NYSE_HALF_DAY_EOD_FLATTEN ({ny_date_str} >= 12:50 ET)"
    if ny_dt.weekday() == 4 and ny_hm >= (15 * 60 + 50):
        return True, "FRIDAY_PRE_CLOSE_EOD_FLATTEN (>= 15:50 ET)"
    return False, "HOLD_OK"
