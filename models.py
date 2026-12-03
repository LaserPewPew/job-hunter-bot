from dataclasses import dataclass, field, asdict
from typing import List, Optional


DEFAULT_SOURCES = [
    "workday",
    "microsoft",
    "amazon",
    "greenhouse",
    "lever",
    "smartrecruiters",
    "ashby",
    "startup_jobs",
    "remotive",
    "arbeitnow",
    "remoteok",
    "himalayas",
]


@dataclass
class JobItem:
    id: str
    source: str
    company: str
    title: str
    location: str
    remote: bool
    url: str
    published_at: str
    tags: List[str] = field(default_factory=list)
    department: Optional[str] = None
    description_snippet: Optional[str] = None
    is_new: bool = False
    first_seen_at: Optional[str] = None
    also_found_in: List[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class SearchPreset:
    name: str
    keywords: List[str] = field(default_factory=list)
    exclude: List[str] = field(default_factory=list)
    locations: List[str] = field(default_factory=list)
    remote_only: bool = False
    sources: List[str] = field(default_factory=lambda: list(DEFAULT_SOURCES))
    only_new: bool = False

    def to_dict(self) -> dict:
        return asdict(self)
