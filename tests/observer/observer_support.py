from datetime import date, datetime
from zoneinfo import ZoneInfo

TZ = "Europe/Helsinki"
DAY = date(2026, 11, 10)
DAY_START = datetime(2026, 11, 10, tzinfo=ZoneInfo(TZ)).timestamp()
