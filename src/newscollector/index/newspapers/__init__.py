from .base import BaseNewspaperAdapter
from .cctv_web import CctvWebAdapter
from .chinanews import ChinaNewsAdapter
from .cyol import CyolAdapter
from .gmw import GmwAdapter
from .people_cn import PeopleCnAdapter
from .people_daily import PeopleDailyAdapter
from .workercn import WorkerCNAdapter
from .xinhua_net import XinhuaNetAdapter

_NEWSPAPER_ADAPTERS = {
    WorkerCNAdapter.source_id: WorkerCNAdapter,
    PeopleDailyAdapter.source_id: PeopleDailyAdapter,
    CyolAdapter.source_id: CyolAdapter,
    GmwAdapter.source_id: GmwAdapter,
}
_WEBSITE_ADAPTERS = {
    PeopleCnAdapter.source_id: PeopleCnAdapter,
    XinhuaNetAdapter.source_id: XinhuaNetAdapter,
    ChinaNewsAdapter.source_id: ChinaNewsAdapter,
    CctvWebAdapter.source_id: CctvWebAdapter,
}
_ADAPTERS = {**_NEWSPAPER_ADAPTERS, **_WEBSITE_ADAPTERS}


def list_sources() -> list[str]:
    return list(_NEWSPAPER_ADAPTERS)


def list_website_sources() -> list[str]:
    return list(_WEBSITE_ADAPTERS)


def is_website_source(source_id: str) -> bool:
    return source_id in _WEBSITE_ADAPTERS


def list_all_sources() -> list[str]:
    return list(_ADAPTERS)


def get_adapter(source_id: str, **kwargs) -> BaseNewspaperAdapter:
    if source_id not in _ADAPTERS:
        raise ValueError("Unknown newspaper")
    return _ADAPTERS[source_id](**kwargs)
