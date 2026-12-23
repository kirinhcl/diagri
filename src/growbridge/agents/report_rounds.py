"""Which round a report may deliver: only one that its own cited snapshots belong to."""

from __future__ import annotations

from collections.abc import Mapping

from growbridge.agents.handlers_common import Deps
from growbridge.archive.models import ResearchProtocol
from growbridge.ports import Denied


def require_covered_round(
    deps: Deps, protocol: ResearchProtocol, round_of: Mapping[str, int], round_id: str
) -> None:
    """Refuse to deliver a round that no cited experiment ran in.

    ``round_of`` holds the server's round number of every cited experiment. Rounds are counted
    per project and protocol, so the number names the round only within ``protocol``. The caller
    has checked that ``round_id`` belongs to the task's project. Covering one of several rounds
    is enough: a report on a later round may compare it with the earlier ones.
    """
    store = deps.workflow.store
    protocol_id = store.round(round_id).protocol_id
    if protocol_id != protocol.id:
        raise Denied(
            "param",
            f"round {round_id} runs protocol {protocol_id}, but the cited snapshots were"
            f" collected under {protocol.id}; round_id must be a round they ran in",
            reason="snapshots_other_protocol",
            params={"protocol_id": protocol_id},
        )
    number = store.round_number(round_id)
    if number in round_of.values():
        return
    experiment_id, ran_in = next(iter(round_of.items()))
    raise Denied(
        "param",
        f"round {round_id} is round {number}, but no cited snapshot belongs to it"
        f" (experiment {experiment_id} ran in round {ran_in}); round_id must be a round"
        " the cited snapshots ran in",
        reason="snapshot_round_mismatch",
        params={"experiment_id": experiment_id, "stated_round": number, "round": ran_in},
    )
