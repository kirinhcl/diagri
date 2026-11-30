"""What the guide routes need: the store, and the optional model advisor and NCBI client."""

from typing import NamedTuple

from growbridge.agents.budget import CallBudget
from growbridge.agents.llm import ModelClient
from growbridge.config import Settings
from growbridge.guide.advisor import GUIDE_ROLE, GuideAdvisor
from growbridge.guide.ncbi import NcbiTaxonomy
from growbridge.guide.store import GuideStore


class GuideServices(NamedTuple):
    store: GuideStore
    advisor: GuideAdvisor | None = None
    taxonomy: NcbiTaxonomy | None = None


def guide_services(
    store: GuideStore, settings: Settings, budget: CallBudget, client: ModelClient | None
) -> GuideServices:
    """The advisor needs a model client; NCBI is asked only while ``ncbi_lookup`` is on."""
    advisor = None
    if client is not None:
        advisor = GuideAdvisor(client, budget, settings.roles.get("guide", GUIDE_ROLE))
    taxonomy = NcbiTaxonomy(email=settings.ncbi_email) if settings.ncbi_lookup else None
    return GuideServices(store, advisor, taxonomy)
