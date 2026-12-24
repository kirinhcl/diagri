import pytest
from observer_support import DAY_START

from growbridge.archive.db import Database
from growbridge.archive.models import SampleRecord
from growbridge.sim.clock import FakeClock


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "observer.db")
    yield database
    database.close()


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def make_sample():
    counter = iter(range(10_000))

    def build(offset: float, data: dict, **fields) -> SampleRecord:
        at = DAY_START + offset
        values = {
            "id": f"s{next(counter)}",
            "experiment_id": "e1",
            "stage_id": "st1",
            "device_id": "ac5",
            "captured_at": at,
            "received_at": at,
            "clock_synced": True,
            "data": data,
        }
        values.update(fields)
        return SampleRecord(**values)

    return build
