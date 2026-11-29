"""What the guide routes need: the store, and the optional model advisor and NCBI client."""

from typing import NamedTuple

from growbridge.guide.advisor import GuideAdvisor
from growbridge.guide.ncbi import NcbiTaxonomy
from growbridge.guide.store import GuideStore


class GuideServices(NamedTuple):
    store: GuideStore
    advisor: GuideAdvisor | None = None
    taxonomy: NcbiTaxonomy | None = None
