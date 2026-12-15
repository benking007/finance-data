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


def portfolio_coverage(series, members):
    """Compare source date labels, without assuming a timezone shift or a market opening."""
    dates = {key: {day for day, _ in series.get(key, ())} for key in members}
    common = set.intersection(*dates.values())
    stocks = set.intersection(*(days for key, days in dates.items() if key not in ('bond', 'gold')))
    unmatched = {}
    for key in ('gold', 'bond'):
        missing = sorted(stocks - dates[key])
        unmatched[key] = {'days': missing, 'count': len(missing),
                          'fridays': sum(date.fromisoformat(day).weekday() == 4 for day in missing)}
    return {'commonCount': len(common), 'lastCommon': max(common, default=None),
            'stockCommonCount': len(stocks), 'unmatchedOnStockDays': unmatched,
            'members': {key: {'first': min(days, default=None), 'last': max(days, default=None),
                              'count': len(days)} for key, days in dates.items()}}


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
