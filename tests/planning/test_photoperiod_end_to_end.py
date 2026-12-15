"""A photoperiod goes from a catalog proposal to the round report check."""

from photoperiod_support import (
    HEL,
    LONG,
    SHORT,
    light_points,
    photoperiod_protocol,
    timed,
)
from test_planning_daily_hours import hours

from growbridge.planning.treatment import check_treatment, delivered_hours
from growbridge.vocab import packaged_catalog
from growbridge.vocab.checks import check_protocol
from growbridge.vocab.desk import CatalogDesk
from growbridge.vocab.proposals import CatalogProposals, ProposalOrigin

FIELDS = {
    "id": "photoperiod",
    "kind": "factor",
    "label_en": "Photoperiod",
    "label_zh": "光周期",
    "quantity": "duration",
    "unit": "h/d",
    "min": 0,
    "max": 24,
    "applies_channel": "light",
    "applies_measure": "daily_hours",
}


def test_a_proposed_photoperiod_is_checked_from_protocol_to_report(db, clock):
    installed = []
    desk = CatalogDesk(CatalogProposals(db, clock), packaged_catalog(), installed.append)
    proposal = desk.propose(FIELDS, "operator:alice", ProposalOrigin(), packaged_catalog())
    desk.confirm(proposal.proposal.id, "operator:root")
    catalog = installed[-1]
    protocol = photoperiod_protocol()

    # the protocol that declares the photoperiod is accepted in the new catalog
    assert check_protocol(protocol, catalog, frozenset()) == []

    # a light on 06:00-15:00 is 9 h: round 1 (short) agrees, round 2 (long, 18 h) does not
    sheet = hours(("06:00", 80), ("15:00", 0))
    assert check_treatment(sheet, protocol, 1, catalog) == ()
    (finding,) = check_treatment(sheet, protocol, 2, catalog)
    assert [p["kind"] for p in finding.params["problems"]] == ["daily_hours"]

    # two complete days recorded from that sheet: 9 h agrees with SHORT, contradicts LONG
    samples = timed(light_points("2026-12-08T23:50", "2026-12-11T00:10"))
    assert delivered_hours(samples, SHORT, catalog, None, HEL) == []
    assert delivered_hours(samples, LONG, catalog, None, HEL) == [
        {
            "channel": "light",
            "kind": "daily_hours",
            "hours": 18.0,
            "days": [
                {"date": "2026-12-09", "hours": 9.0},
                {"date": "2026-12-10", "hours": 9.0},
            ],
        }
    ]

    # the packaged catalog does not know the factor: today's behaviour
    assert check_protocol(protocol, packaged_catalog(), frozenset()) == [
        "treatment short: factor photoperiod is not a factor in the catalog",
        "treatment long: factor photoperiod is not a factor in the catalog",
    ]
