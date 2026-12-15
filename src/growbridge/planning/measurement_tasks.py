"""Whether a run sheet records the variables its protocol measures by hand.

A variable the catalog marks "manual" is entered by a person on site, and a value is recorded only
where the run sheet has a manual task of kind "measurement" (``observer.stage_checks`` then asks
for the measurement once the task is done). A photo task records no value, even when the variable
is worked out from images. The protocol does not say in which stages a variable is measured, so a
sheet without a measurement task gets a hint, never a block: the operator decides at review.
"""

from __future__ import annotations

from growbridge.archive.models import ResearchProtocol, RunSheet
from growbridge.planning.findings import hint as _hint
from growbridge.ports import Finding
from growbridge.vocab import Catalog
from growbridge.vocab.catalog import Variable

MANUAL = "manual"


def protocol_variables(protocol: ResearchProtocol, catalog: Catalog) -> dict[str, Variable]:
    """Each variable the protocol measures, then its primary endpoint, under the name the
    protocol gives it (an alias stays as written). A name the catalog does not know is left out."""
    found: dict[str, Variable] = {}
    for name in (*protocol.variables, protocol.analysis.primary_endpoint):
        variable = catalog.resolve(name)
        if variable is not None and name not in found:
            found[name] = variable
    return found


def check_measurement_tasks(
    sheet: RunSheet, protocol: ResearchProtocol, catalog: Catalog
) -> tuple[Finding, ...]:
    """A hint naming the hand-measured variables when the sheet has no measurement task."""
    manual = {
        name: variable
        for name, variable in protocol_variables(protocol, catalog).items()
        if variable.kind == MANUAL
    }
    if not manual or any(task.kind == "measurement" for task in sheet.manual_tasks):
        return ()
    names = ", ".join(manual)
    message = (
        f"the protocol records {names} by hand, but the run sheet has no measurement task: "
        "no value of it is recorded in this stage (a photo task records none)"
    )
    finding = _hint(
        "measurement_task_missing",
        message,
        variables=[{"label_en": v.label_en, "label_zh": v.label_zh} for v in manual.values()],
        variable_ids=list(manual),
    )
    return (finding,)
