from datetime import date, timedelta

import pytest

from newscollector.index.base import compute_page_fingerprint
from newscollector.index.planner import Window, expand_keywords, monthly_windows, plan_capacity


def test_months(cfg):
    s = cfg.search
    months = monthly_windows("骑手", s.start_date, s.end_date)
    assert len(months) == 83
    assert months[0] == Window("骑手", date(2026, 11, 1), date(2026, 12, 1))
    assert months[1].start_date == date(2026, 10, 1)
    assert months[-1].start_date == date(2020, 1, 1)
    assert all(a.start_date == b.end_exclusive for a, b in zip(months, months[1:]))


@pytest.mark.parametrize("days", [2, 29, 30, 31])
def test_split(days):
    d = date(2024, 2, 1)
    w = Window("K", d, d + timedelta(days=days))
    assert plan_capacity(w, 8499, 8500) == (w,)
    new, old = plan_capacity(w, 8500, 8500)
    assert old.start_date == d < old.end_exclusive == new.start_date < new.end_exclusive == w.end_exclusive
    assert old.end_exclusive == d + timedelta(days=days // 2)


def test_day():
    w = Window("K", date(2024, 2, 29), date(2024, 3, 1))
    assert plan_capacity(w, 10001, 8500) == "partial_capacity"
    assert plan_capacity(w, 8500, 8500, False, 10000) == (w,)
    assert [x.sort_order for x in plan_capacity(w, 10001, 8500, True)] == ["date_desc", "date_asc"]


def test_order():
    assert expand_keywords({"b": ["甲", "乙"], "a": ["乙", "丙"]}, ["b", "a"]) == ["甲", "乙", "丙"]
    assert len({compute_page_fingerprint(ids) for ids in (["a", "bc"], ["bc", "a"], ["ab", "c"])}) == 3


def test_display_cap():
    month = Window("甲", date(2026, 1, 1), date(2026, 2, 1))
    assert len(plan_capacity(month, 100, 8500, True, 100)) == 2
    day = Window("甲", date(2026, 1, 1), date(2026, 1, 2))
    assert plan_capacity(day, 100, 8500, True, 100) == (day,)
    assert len(plan_capacity(day, 200, 8500, True, 100)) == 2
    assert plan_capacity(day, 201, 8500, True, 100) == "partial_capacity"
    assert plan_capacity(day, 101, 8500, False, 100) == "partial_capacity"

