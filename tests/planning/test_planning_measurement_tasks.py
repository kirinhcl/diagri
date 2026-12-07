"""A run sheet records the protocol's hand-measured variables with a measurement task; a photo
task records no value, so it never stands in for one (rehearsal 2026-12-07)."""

from growbridge.archive.models import AnalysisPlan, ManualTask
from growbridge.codes import CODES
from growbridge.planning.measurement_tasks import check_measurement_tasks, protocol_variables
from growbridge.sim.fixtures import make_protocol, make_run_sheet
from growbridge.vocab import packaged_catalog

CATALOG = packaged_catalog()
CANOPY = {"label_en": "Canopy area growth", "label_zh": "冠层面积增长"}


def tasks(*kinds: str) -> tuple[ManualTask, ...]:
    return tuple(
        ManualTask(id=f"{kind}-{n}", kind=kind, at="10:00") for n, kind in enumerate(kinds)
    )


def sensor_only(**fields):
    analysis = AnalysisPlan(primary_endpoint="temp", target_effect=0.1, method="paired_block")
    return make_protocol(**{"variables": ("air_temperature",), "analysis": analysis, **fields})


def test_a_sheet_without_a_measurement_task_says_what_goes_unrecorded():
    (finding,) = check_measurement_tasks(make_run_sheet(), make_protocol(), CATALOG)

    assert (finding.code, finding.variant) == ("measurement_task_missing", "")
    assert finding.blocking is False
    assert finding.params == {"variables": [CANOPY], "variable_ids": ["canopy_area_growth"]}
    assert "canopy_area_growth" in finding.message and "measurement task" in finding.message
    assert set(finding.params) == set(CODES["finding"]["measurement_task_missing"].params)


def test_a_photo_task_does_not_stand_in_for_a_measurement():
    sheet = make_run_sheet(manual_tasks=tasks("photo", "irrigation"))  # the rehearsal's draft

    found = check_measurement_tasks(sheet, make_protocol(), CATALOG)

    assert [finding.code for finding in found] == ["measurement_task_missing"]


def test_a_measurement_task_records_the_variable():
    sheet = make_run_sheet(manual_tasks=tasks("photo", "measurement"))

    assert check_measurement_tasks(sheet, make_protocol(), CATALOG) == ()


def test_a_protocol_measured_only_by_sensors_needs_no_measurement_task():
    assert check_measurement_tasks(make_run_sheet(), sensor_only(), CATALOG) == ()


def test_the_primary_endpoint_counts_when_the_protocol_lists_no_variables():
    (finding,) = check_measurement_tasks(make_run_sheet(), make_protocol(variables=()), CATALOG)

    assert finding.params["variable_ids"] == ["canopy_area_growth"]


def test_protocol_variables_keep_the_protocols_names_and_skip_unknown_ones():
    protocol = sensor_only(variables=("temp", "no_such_variable", "canopy_area_growth"))

    found = protocol_variables(protocol, CATALOG)

    assert list(found) == ["temp", "canopy_area_growth"]  # the endpoint "temp" is listed once
    assert found["temp"].id == "air_temperature" and found["temp"].kind == "sensor"
    assert found["canopy_area_growth"].kind == "manual"
