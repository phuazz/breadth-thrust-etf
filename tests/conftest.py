import pandas_market_calendars as mcal
import pytest


@pytest.fixture
def xshg_through_2026(monkeypatch):
    """Replay the XSHG calendar before the library learnt the 2027 holidays."""
    import china_market_holidays as cmh
    import native_sessions as ns

    get_calendar = ns.get_calendar
    library = get_calendar("XSHG")

    class XSHGThrough2026(mcal.MarketCalendar):
        name = "XSHGThrough2026"
        tz = library.tz
        regular_market_times = library.regular_market_times
        adhoc_holidays = [day for day in library.adhoc_holidays if day.year <= 2026]

    calendar = XSHGThrough2026()

    def calendar_for_venue(venue):
        return calendar if venue in cmh.PINNED_VENUES else get_calendar(venue)

    monkeypatch.setattr(cmh, "_PINNED", {})
    monkeypatch.setattr(ns, "get_calendar", calendar_for_venue)
    return calendar
