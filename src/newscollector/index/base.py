import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass


@dataclass(frozen=True)
class IndexRecordInput:
    provider_id: str
    title_raw: str
    provider: str = "ringdata"
    publisher_raw: str | None = None
    date_raw: str | None = None
    summary_raw: str | None = None
    detail_url: str | None = None
    original_url: str | None = None
    source_id: str = "ringdata"
    carrier: str = "unknown"
    edition_raw: str | None = None
    author_raw: str | None = None
    paper_name: str | None = None
    intro_title: str | None = None
    subtitle: str | None = None


def compute_page_fingerprint(provider_ids: Iterable[str]) -> str:
    payload = json.dumps(list(provider_ids), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


@dataclass(frozen=True)
class IndexPageResult:
    page_no: int
    records: list[IndexRecordInput]
    is_last: bool = False
    reported_hits: int | None = None
    page_size: int | None = None
    empty_confirmed: bool = False
    next_page_state: dict | None = None

    @property
    def page_fingerprint(self) -> str:
        return compute_page_fingerprint(r.provider_id for r in self.records)


class PaginationDrift(ValueError):
    """Page evidence contradicts the stored cursor or the reported result count."""


def validate_page_count(number: int, count: int, total: int | None, size: int | None, last: bool):
    if total is None:
        return
    if not size:
        if last and number == 1 and count < total:
            raise PaginationDrift("Incomplete final page")
        return
    remaining = total - (number - 1) * size
    if (total > 0 and not count) or count != min(size, remaining) or (last and count < remaining):
        raise PaginationDrift("Incomplete or inconsistent page")
