"""The export routes download a round's or a project's results; the reads say whether they can."""

import asyncio
import io
import zipfile

from export_support import frozen_round

from growbridge.archive import snapshot as snapshots
from growbridge.workbench import export as export_routes


def detail(response) -> dict:
    return response.json()["detail"]


def test_round_export_downloads_a_zip(bench, operator):
    round_id, _ = frozen_round(bench)
    response = operator.get(f"/wb/rounds/{round_id}/export")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    disposition = response.headers["content-disposition"]
    assert disposition == 'attachment; filename="diagri-lettuce-light-series-round-1.zip"'
    assert int(response.headers["content-length"]) == len(response.content)
    assert "README.md" in zipfile.ZipFile(io.BytesIO(response.content)).namelist()


def test_project_export_downloads_a_zip(bench, operator):
    frozen_round(bench)
    response = operator.get(f"/wb/projects/{bench.project_id}/export")
    assert response.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(response.content)).namelist()
    assert "README.md" in names and "round-1/README.md" in names


def test_round_without_snapshot_is_409_export_not_ready(bench, operator):
    round_id = bench.seed_round()
    response = operator.get(f"/wb/rounds/{round_id}/export")
    assert response.status_code == 409
    assert detail(response)["reason"] == "export_not_ready"


def test_lang_zh_changes_readme_language(bench, operator):
    round_id, _ = frozen_round(bench)
    response = operator.get(f"/wb/rounds/{round_id}/export", params={"lang": "zh"})
    text = zipfile.ZipFile(io.BytesIO(response.content)).read("README.md").decode("utf-8")
    assert "缺了什么" in text


def test_bad_lang_is_422(bench, operator):
    round_id, _ = frozen_round(bench)
    assert operator.get(f"/wb/rounds/{round_id}/export", params={"lang": "fr"}).status_code == 422


def test_round_read_carries_export_state(bench, operator):
    round_id = bench.seed_round()
    assert operator.get(f"/wb/rounds/{round_id}").json()["export"] == {
        "ready": False,
        "reason": "export_not_ready",
    }
    round_id, _ = frozen_round(bench)
    assert operator.get(f"/wb/rounds/{round_id}").json()["export"] == {
        "ready": True,
        "reason": None,
    }


def test_project_read_carries_export_state_and_export_ready(bench, operator):
    bench.seed_round()
    body = operator.get(f"/wb/projects/{bench.project_id}").json()
    assert body["export_ready"] is False
    assert body["rounds"][0]["export"] == {"ready": False, "reason": "export_not_ready"}
    frozen_round(bench)
    body = operator.get(f"/wb/projects/{bench.project_id}").json()
    assert body["export_ready"] is True


def test_project_read_does_not_verify_snapshots(bench, operator, monkeypatch):
    frozen_round(bench)

    def refuse(*args):
        raise AssertionError("a page read must not re-hash snapshots")

    monkeypatch.setattr(snapshots, "verify", refuse)
    response = operator.get(f"/wb/projects/{bench.project_id}")
    assert response.status_code == 200
    assert response.json()["rounds"][0]["export"]["ready"] is True
    assert operator.get(f"/wb/rounds/{bench.round_id}").status_code == 200


def test_export_runs_off_the_event_loop(bench, operator, monkeypatch):
    round_id, _ = frozen_round(bench)
    calls = []
    real = asyncio.to_thread

    async def recording(func, *args, **kwargs):
        calls.append(getattr(func, "__name__", ""))
        return await real(func, *args, **kwargs)

    monkeypatch.setattr(export_routes.asyncio, "to_thread", recording)
    assert operator.get(f"/wb/rounds/{round_id}/export").status_code == 200
    assert operator.get(f"/wb/projects/{bench.project_id}/export").status_code == 200
    assert calls == ["round_zip", "project_zip"]


def test_the_workbench_starts_without_touching_the_export_key(tmp_path):
    from workbench_support import Bench

    key = tmp_path / "export" / "pseudonym.key"
    key.parent.mkdir()
    key.write_bytes(b"short")  # a broken key file must not stop the workbench
    instance = Bench(tmp_path)
    try:
        assert key.read_bytes() == b"short"
    finally:
        instance.db.close()


def test_the_export_key_is_made_on_the_first_export(bench, operator, tmp_path):
    key = tmp_path / "export" / "pseudonym.key"
    assert not key.exists()
    round_id, _ = frozen_round(bench)
    assert operator.get(f"/wb/rounds/{round_id}/export").status_code == 200
    assert key.exists()
