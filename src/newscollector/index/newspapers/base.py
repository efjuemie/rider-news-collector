from dataclasses import dataclass, replace
from typing import Literal, Protocol

from ...parse.base import ParseResult
from ..base import IndexPageResult, IndexRecordInput
from ..planner import PlanAction, Window, plan_windows_from_probe

CarrierType = Literal["newspaper", "website", "unknown"]
PageResult = IndexPageResult


@dataclass(frozen=True)
class SourceCapabilities:
    supports_date_filter: bool = False
    supports_sort: bool = False
    pagination_type: str = "page"
    page_size: int | None = None
    max_pages: int | None = None
    display_cap: int | None = None
    supports_direct_fulltext: bool = False
    requires_browser: bool = False


@dataclass(frozen=True)
class ProbeResult:
    reported_hits: int | None
    page_size: int | None
    record_count: int
    is_last: bool
    empty_confirmed: bool
    pagination_type: str
    status: str = "succeeded"
    plan_action: PlanAction | None = None

    def with_plan(self, window: Window, capabilities: SourceCapabilities) -> "ProbeResult":
        action, _ = plan_windows_from_probe(window, self, capabilities)
        return replace(self, plan_action=action)


@dataclass(frozen=True)
class DetailResult:
    detail_url: str
    original_url: str | None = None
    raw_bytes: bytes | None = None
    content_encoding: str = "identity"
    status_code: int | None = None
    final_url: str | None = None
    parse_result: ParseResult | None = None


class BaseNewspaperAdapter(Protocol):
    source_id: str

    def capabilities(self) -> SourceCapabilities: ...

    async def probe(self, keyword: str, window: Window) -> ProbeResult: ...

    async def fetch_page(self, keyword: str, window: Window, page_state: dict | None = None) -> PageResult: ...

    async def resolve_detail(self, record: IndexRecordInput) -> DetailResult: ...

    def validate_carrier(self, record: IndexRecordInput) -> CarrierType: ...

    def parse_article_html(self, html_text: str, url: str, index_title: str | None = None) -> ParseResult | None: ...
