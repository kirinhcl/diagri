"""``guide_services`` builds what the guide routes need from the settings."""

from types import SimpleNamespace

import httpx

from growbridge.agents.budget import CallBudget
from growbridge.agents.tools import ROLE_TOOLS
from growbridge.config import RoleModel, Settings
from growbridge.guide.advisor import GUIDE_ROLE
from growbridge.guide.services import guide_services
from growbridge.runtime_agents import make_dispatcher

CLIENT = object()


def settings(**changes):
    return Settings(device="SIMULATED", token="x" * 32, data_dir="/nonexistent", **changes)


def build(config, db, clock, client=CLIENT):
    return guide_services(object(), config, CallBudget(db, clock), client)


def test_no_client_means_no_advisor(db, clock):
    assert build(settings(), db, clock, client=None).advisor is None


def test_the_guide_role_defaults_to_low_effort_and_follows_the_settings(db, clock):
    assert build(settings(), db, clock).advisor.role == GUIDE_ROLE
    own = RoleModel(effort="high", max_tokens=4000)

    assert build(settings(roles={"guide": own}), db, clock).advisor.role == own


def test_ncbi_lookup_can_be_turned_off(db, clock):
    assert build(settings(), db, clock).taxonomy is not None
    assert build(settings(ncbi_lookup=False), db, clock).taxonomy is None


async def test_the_email_goes_to_ncbi_only_when_configured(db, clock):
    seen = []

    def handler(request):
        seen.append(request.url.params)
        return httpx.Response(200, json={"esearchresult": {"count": "0", "idlist": []}})

    for email, expected in ((None, False), ("me@example.org", True)):
        taxonomy = build(settings(ncbi_email=email), db, clock).taxonomy
        taxonomy._transport = httpx.MockTransport(handler)
        await taxonomy.lookup(["Lactuca sativa"])

        assert ("email" in seen[-1]) is expected


def test_dispatcher_ignores_the_guide_role(db, clock, monkeypatch):
    monkeypatch.setattr(
        "growbridge.runtime_agents.role_tools",
        lambda runtime, root, **_: {n: [] for n in ROLE_TOOLS},
    )
    runtime = SimpleNamespace(
        settings=settings(roles={"guide": RoleModel()}),
        workflow=None,
        control=None,
        tasks=None,
        budget=None,
        clock=clock,
        agents_db=db,
    )

    assert "guide" not in make_dispatcher(runtime, object(), None).roles
