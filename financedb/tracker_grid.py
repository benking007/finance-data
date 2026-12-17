"""Shared grid for the ETF tracker's intraday cumulative turnover, Beijing time."""

# 09:35 through 11:30 and 13:05 through 15:00, excluding the lunch break.
MINUTES = (*range(575, 691, 5), *range(785, 901, 5))
GRID_HHMM = tuple(f"{m // 60:02d}{m % 60:02d}" for m in MINUTES)
