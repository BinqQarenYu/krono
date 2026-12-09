import datetime
from src.quant.tradfi_session_guard import (
    evaluate_tradfi_entry_window,
    should_flatten_tradfi_eod,
    is_us_cash_open_blackout_dst,
)


def _utc(y, m, d, h, mi=0):
    return datetime.datetime(y, m, d, h, mi, tzinfo=datetime.timezone.utc)


def test_weekend_and_sun_night_stale_atr_blocked():
    # Sat afternoon UTC
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 12, 5, 15, 0))
    assert not ok and "WEEKEND_CLOSED" in r
    # Sun 22:00 UTC (previously leaked into stale ATR!)
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 12, 6, 22, 0))
    assert not ok and "WEEKEND_CLOSED" in r
    # Mon 03:00 UTC (= Sun 22:00 EST)
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 12, 7, 3, 0))
    assert not ok


def test_asia_overnight_blocked_and_london_open_allowed():
    # Tue 07:30 UTC (Asia late) -> blocked
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 12, 8, 7, 30))
    assert not ok and "ASIA_OVERNIGHT" in r
    # Mon 08:00 UTC (London Open, 03:00 EST) -> allowed
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 12, 7, 8, 0))
    assert ok and r == "LONDON_PREMARKET"


def test_dst_aware_macro_and_us_cash_open_blackout():
    # Winter EST (Dec 8, 2026): 08:30 ET = 13:30 UTC, 09:30 ET = 14:30 UTC
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 12, 8, 13, 30))
    assert not ok and "US_MACRO_AND_CASH_OPEN" in r
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 12, 8, 14, 30))
    assert not ok and "US_MACRO_AND_CASH_OPEN" in r
    assert is_us_cash_open_blackout_dst(_utc(2026, 12, 8, 14, 30)) is True
    # 10:15 ET = 15:15 UTC -> allowed
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 12, 8, 15, 15))
    assert ok and r == "US_CORE_TREND"
    assert is_us_cash_open_blackout_dst(_utc(2026, 12, 8, 15, 15)) is False

    # Summer EDT (Jul 7, 2026): 08:30 EDT = 12:30 UTC, 09:30 EDT = 13:30 UTC
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 7, 7, 12, 30))
    assert not ok and "US_MACRO_AND_CASH_OPEN" in r
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 7, 7, 13, 30))
    assert not ok and "US_MACRO_AND_CASH_OPEN" in r
    assert is_us_cash_open_blackout_dst(_utc(2026, 7, 7, 13, 30)) is True
    # 10:15 EDT = 14:15 UTC -> allowed
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 7, 7, 14, 15))
    assert ok and r == "US_CORE_TREND"


def test_us_close_earnings_and_friday_cutoff_and_eod_flatten():
    # Tue 15:30 EST = 20:30 UTC -> blocked (close & earnings)
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 12, 8, 20, 30))
    assert not ok and "US_CLOSE_AND_EARNINGS" in r
    assert should_flatten_tradfi_eod(_utc(2026, 12, 8, 20, 55))[0] is False

    # Fri 13:55 EST = 18:55 UTC -> allowed
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 12, 11, 18, 55))
    assert ok and r == "US_CORE_TREND"
    # Fri 14:00 EST = 19:00 UTC -> blocked
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 12, 11, 19, 0))
    assert not ok and "FRIDAY_PRE_CLOSE_CUTOFF" in r
    # Fri 15:45 EST = 20:45 UTC -> hold ok; Fri 15:50 EST = 20:50 UTC -> EOD flatten!
    assert should_flatten_tradfi_eod(_utc(2026, 12, 11, 20, 45))[0] is False
    do_flat, reason = should_flatten_tradfi_eod(_utc(2026, 12, 11, 20, 50))
    assert do_flat is True and "FRIDAY_PRE_CLOSE_EOD_FLATTEN" in reason


def test_nyse_holidays_and_half_days():
    # Christmas Eve Dec 24, 2026 (13:00 ET early close): 11:20 ET = 16:20 UTC OK, 11:30 ET = 16:30 UTC blocked
    ok, _ = evaluate_tradfi_entry_window(_utc(2026, 12, 24, 16, 20))
    assert ok is True
    ok, r = evaluate_tradfi_entry_window(_utc(2026, 12, 24, 16, 30))
    assert not ok and "NYSE_HALF_DAY_CUTOFF" in r
    # 12:50 ET = 17:50 UTC -> EOD flatten!
    do_flat, r = should_flatten_tradfi_eod(_utc(2026, 12, 24, 17, 50))
    assert do_flat is True and "NYSE_HALF_DAY_EOD_FLATTEN" in r

    # Christmas Day Dec 25, 2026 & New Year's Day Jan 1, 2027 -> full holiday block
    for dt in (_utc(2026, 12, 25, 16, 0), _utc(2027, 1, 1, 16, 0)):
        ok, r = evaluate_tradfi_entry_window(dt)
        assert not ok and "NYSE_HOLIDAY" in r
