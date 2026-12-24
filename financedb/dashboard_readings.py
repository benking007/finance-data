"""Read-only diagnostics and dated observations for the public dashboard."""

from datetime import date

from .dashboard_data import months_before, pct_rank, window_label, within


def reading(points, months, **meta):
    """Keep the last value, prior observation and percentile on the same sampled series."""
    if not points:
        return None
    shown = within(points, months)
    day, value = shown[-1]
    prior_day, prior = points[-2] if len(points) > 1 else (None, None)
    return dict(v=value, date=day, prev=prior, prevDate=prior_day, start=shown[0][0], count=len(shown),
                window=window_label(shown, months),
                pct=pct_rank([v for _, v in shown], value) if len(shown) > 1 else None, **meta)


def dxy_change(points, reported):
    """Use the two displayed closes before rounding, even if the stored change used a different prior."""
    if len(points) < 2:
        return {"chg": None, "prevDate": None}
    previous, current = points[-2:]
    change = 100 * (current[1] / previous[1] - 1)
    result = {"chg": round(change, 2), "prevDate": previous[0], "changeBasis": "adjacent_closes"}
    if reported is not None and abs(change - reported) > 0.01:
        result.update(changeMismatch=True, timingNote=f"原涨跌幅与点位不符，已按 {previous[0]} 和 {current[0]} 的收盘点位复算。")
    return result


def paired_spread(left, right, left_name, right_name, months, **meta):
    """Use a common close for both legs. Report each leg's date even when one is ahead."""
    points = [(day, (left[day] - right[day]) * 100) for day in sorted(left.keys() & right.keys())]
    if not points:
        return None
    dates = {left_name: max(left), right_name: max(right)}
    common = points[-1][0]
    note = None
    if max(dates.values()) > common:
        note = '、'.join(f'{name}到 {day}' for name, day in dates.items()) + f'，利差取共同日 {common}。'
    return reading(points, months, inputDates=dates, timingNote=note, **meta)


PORTFOLIO_MEMBER_NAMES = {
    "bond": "中证全债", "sse": "上证指数", "hs300": "沪深300", "cyb": "创业板指",
    "nasdaq": "纳斯达克", "spx": "标普500", "gold": "伦敦金",
}


def portfolio_coverage(series, members):
    """Compare source date labels, without assuming a timezone shift or a market opening."""
    dates = {key: {day for day, _ in series.get(key, ())} for key in members}
    common = set.intersection(*dates.values()) if dates else set()
    union = set.union(*dates.values()) if dates else set()
    stocks = set.intersection(*(days for key, days in dates.items() if key not in ('bond', 'gold')))
    unmatched = {}
    for key in ('gold', 'bond'):
        missing = sorted(stocks - dates[key])
        unmatched[key] = {'days': missing, 'count': len(missing),
                          'fridays': sum(date.fromisoformat(day).weekday() == 4 for day in missing)}
    return {'commonCount': len(common), 'lastCommon': max(common, default=None),
            'unionCount': len(union), 'lastUnion': max(union, default=None),
            'stockCommonCount': len(stocks), 'unmatchedOnStockDays': unmatched,
            'members': {key: {'first': min(days, default=None), 'last': max(days, default=None),
                              'count': len(days)} for key, days in dates.items()}}


def portfolio_waiting(coverage, last):
    """Note members whose latest stored quote is behind the portfolio date; do not treat the curve as stopped."""
    behind = []
    for key, info in coverage.get("members", {}).items():
        member_last = info.get("last")
        if member_last and last and member_last < last:
            behind.append(PORTFOLIO_MEMBER_NAMES.get(key, key))
    if behind:
        return f"{last} {'、'.join(behind)}沿用上一交易日收盘价，组合净值按沿用价格计算。"
    return None


def month_context(points):
    """Compare consecutive months only. A 60-period check must not tunnel through a missing month."""
    last, value = points[-1]
    labels = {day[:7]: v for day, v in points}
    periods = [months_before(last, i)[:7] for i in range(60)]
    sample = [labels[period] for period in periods if period in labels]
    gaps = [period for period in reversed(periods) if period >= points[0][0][:7] and period not in labels]
    adjacent = periods[1] in labels
    return dict(previousAdjacent=adjacent, gaps=gaps,
                delta=round(value - labels[periods[1]], 4) if adjacent else None,
                comparison60={"count": len(sample), "pct": pct_rank(sample, value) if len(sample) == 60 else None})
