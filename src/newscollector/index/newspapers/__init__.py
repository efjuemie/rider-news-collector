from .base import BaseNewspaperAdapter
from .cyol import CyolAdapter
from .gmw import GmwAdapter
from .people_daily import PeopleDailyAdapter
from .workercn import WorkerCNAdapter

_ADAPTERS = {
    WorkerCNAdapter.source_id: WorkerCNAdapter,
    PeopleDailyAdapter.source_id: PeopleDailyAdapter,
    CyolAdapter.source_id: CyolAdapter,
    GmwAdapter.source_id: GmwAdapter,
}


def list_sources() -> list[str]:
    return list(_ADAPTERS)


def get_adapter(source_id: str, **kwargs) -> BaseNewspaperAdapter:
    if source_id not in _ADAPTERS:
        raise ValueError("Unknown newspaper")
    return _ADAPTERS[source_id](**kwargs)
