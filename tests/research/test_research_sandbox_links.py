"""The bwrap sandbox recreates the links on the way to the interpreter that no mount carries.

A uv-managed venv reaches its interpreter through ``.python/cpython-3.12-<platform>``, a link to
``cpython-3.12.13-<platform>``. Only the resolved folder is mounted, so without the link
``execvp`` of the venv's ``python`` failed inside the sandbox and the startup probe refused it.
"""

import sys
from pathlib import Path

from growbridge.research import sandbox as sandbox_module


def make_interpreter(root: Path) -> Path:
    real = root / "cpython-3.12.13" / "bin" / "python3.12"
    real.parent.mkdir(parents=True)
    real.write_text("")
    return real


def test_a_linked_folder_outside_every_mount_is_recreated(tmp_path, monkeypatch):
    real = make_interpreter(tmp_path / "python")
    alias = tmp_path / "python" / "cpython-3.12"
    alias.symlink_to(real.parents[1])  # absolute, as uv writes it
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").symlink_to(alias / "bin" / "python3.12")
    monkeypatch.setattr(sys, "executable", str(venv / "bin" / "python"))

    links = sandbox_module._interpreter_links([real.parents[1], venv])

    assert links == ["--symlink", str(real.parents[1]), str(alias)]


def test_a_link_inside_a_mounted_folder_is_not_repeated(tmp_path, monkeypatch):
    real = make_interpreter(tmp_path / "python")
    bin_dir = tmp_path / "venv" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "python3.12").symlink_to(real)
    (bin_dir / "python").symlink_to("python3.12")
    monkeypatch.setattr(sys, "executable", str(bin_dir / "python"))

    assert sandbox_module._interpreter_links([real.parents[1], bin_dir.parent]) == []


def test_relative_links_with_parent_steps_are_followed(tmp_path, monkeypatch):
    real = make_interpreter(tmp_path / "python")
    alias = tmp_path / "python" / "cpython-3.12"
    alias.symlink_to("cpython-3.12.13")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "py").symlink_to("../python/cpython-3.12/bin/python3.12")
    monkeypatch.setattr(sys, "executable", str(tools / "py"))

    links = sandbox_module._interpreter_links([real.parents[1]])

    assert links == [
        *("--symlink", "../python/cpython-3.12/bin/python3.12", str(tools / "py")),
        *("--symlink", "cpython-3.12.13", str(alias)),
    ]


def test_a_link_the_system_layout_already_makes_is_left_out(tmp_path, monkeypatch):
    real = make_interpreter(tmp_path / "python")
    alias = tmp_path / "python" / "cpython-3.12"
    alias.symlink_to("cpython-3.12.13")
    monkeypatch.setattr(sys, "executable", str(alias / "bin" / "python3.12"))

    assert sandbox_module._interpreter_links([real.parents[1]], skip={str(alias)}) == []


def test_an_interpreter_with_no_link_on_its_way_needs_none(tmp_path, monkeypatch):
    real = make_interpreter(tmp_path / "python")
    monkeypatch.setattr(sys, "executable", str(real))

    assert sandbox_module._interpreter_links([real.parents[1]]) == []
