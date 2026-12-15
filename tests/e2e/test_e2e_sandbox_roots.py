"""The runtime's sandbox denies reads of the data directory and of the backup directory."""

import pytest

from growbridge.research.sandbox import BubblewrapSandbox, SeatbeltSandbox


@pytest.fixture
def settings(settings, tmp_path):
    return settings.model_copy(update={"backup_dir": tmp_path / "backups"})


async def test_the_runtime_sandbox_denies_the_data_and_backup_directories(world, settings):
    runtime = await world.boot()

    sandbox = runtime.sandbox
    if not isinstance(sandbox, SeatbeltSandbox | BubblewrapSandbox):
        pytest.skip("no isolation backend is usable on this host")

    assert settings.data_dir.resolve() in sandbox.deny_read
    assert settings.backup_dir.resolve() in sandbox.deny_read
