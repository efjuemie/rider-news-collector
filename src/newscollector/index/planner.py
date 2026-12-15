from dataclasses import dataclass, replace
from datetime import date, timedelta
from typing import Literal

PlanAction = Literal["collect", "split", "partial_capacity"]


@dataclass(frozen=True)
class Window:
    keyword: str
    start_date: date
    end_exclusive: date
    sort_order: str = "date_desc"
    source_id: str = "ringdata"

    def __post_init__(self):
        if self.end_exclusive <= self.start_date:
            raise ValueError("Empty window")


def expand_keywords(keywords: dict[str, list[str]], tiers: list[str]) -> list[str]:
    return list(dict.fromkeys(word for tier in tiers for word in keywords[tier]))


def full_range_window(keyword: str, start_date: date, end_date: date, source_id: str = "ringdata") -> Window:
    return Window(keyword, start_date, end_date + timedelta(days=1), source_id=source_id)


def decide_window_plan(window: Window, reported_hits: int | None, capabilities,
                       split_threshold: int | None = None) -> tuple[Window, ...] | str:
    limits = [capabilities.display_cap, split_threshold]
    if capabilities.max_pages and capabilities.page_size:
        limits.append(capabilities.max_pages * capabilities.page_size)
    if reported_hits is None or not any(reported_hits > cap for cap in limits if cap is not None):
        return (window,)
    if not capabilities.supports_date_filter or (window.end_exclusive - window.start_date).days == 1:
        return "partial_capacity"
    return bisect_window(window)


def plan_windows_from_probe(window: Window, probe, capabilities) -> tuple[PlanAction, tuple[Window, ...]]:
    """Return the action and the windows to collect or probe next, newest first."""
    if capabilities.page_size is None and probe.page_size:
        capabilities = replace(capabilities, page_size=probe.page_size)
    decision = decide_window_plan(window, probe.reported_hits, capabilities)
    if decision == "partial_capacity":
        return "partial_capacity", ()
    return ("collect" if decision == (window,) else "split"), decision


def monthly_windows(keyword: str, start_date: date, end_date: date) -> list[Window]:
    end = end_date + timedelta(days=1)
    windows = []
    while end > start_date:
        start = max(start_date, (end - timedelta(days=1)).replace(day=1))
        windows.append(Window(keyword, start, end))
        end = start
    return windows


def bisect_window(window: Window) -> tuple[Window, Window]:
    days = (window.end_exclusive - window.start_date).days
    if days <= 1:
        raise ValueError("Cannot split a single day")
    mid = window.start_date + timedelta(days=days // 2)
    return replace(window, start_date=mid), replace(window, end_exclusive=mid)


def plan_capacity(window: Window, hits: int, split_threshold: int,
                  supports_sort: bool = False, display_cap: int | None = None
                  ) -> tuple[Window, ...] | str:
    effective_threshold = min(split_threshold, display_cap) if display_cap is not None else split_threshold
    if hits < effective_threshold:
        return (window,)
    if (window.end_exclusive - window.start_date).days > 1:
        return bisect_window(window)
    if display_cap is not None and hits <= display_cap:
        return (window,)
    if display_cap is not None and hits > 2 * display_cap:
        return "partial_capacity"
    if supports_sort and window.sort_order == "date_desc":
        return window, replace(window, sort_order="date_asc")
    return "partial_capacity"
