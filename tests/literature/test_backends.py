"""The literature settings and the backends the daemon builds from them (no network)."""

import sys

import pytest
from pydantic import ValidationError

from growbridge.config import LiteratureLimits, RoleModel, Settings
from growbridge.literature.backends import LiteratureBackends, build_backends
from growbridge.literature.fetch import SafeFetcher
from growbridge.literature.openalex import OpenAlex
from growbridge.literature.web_search import AnthropicWebSearch
from growbridge.sim.clock import FakeClock


def settings(**fields) -> Settings:
    return Settings(device="SIMULATED", token="t" * 32, data_dir="/nonexistent", **fields)


def test_the_limits_default_to_the_design_values():
    limits = LiteratureLimits()
    assert (limits.web_searches_per_run, limits.fetches_per_run) == (5, 15)
    assert (limits.max_source_bytes, limits.max_text_chars) == (20_000_000, 2_000_000)
    assert (limits.page_chars, limits.fetch_timeout_seconds) == (8000, 30)


def test_literature_search_is_on_by_default_with_the_default_limits():
    built = settings()
    assert built.literature_search is True
    assert built.literature_limits == LiteratureLimits()


@pytest.mark.parametrize(
    "fields",
    [{"surprise": 1}, {"fetches_per_run": 0}, {"page_chars": 999}, {"fetch_timeout_seconds": 0}],
)
def test_limits_out_of_range_or_unknown_are_refused(fields):
    with pytest.raises(ValidationError):
        LiteratureLimits(**fields)


def test_the_limits_are_frozen():
    with pytest.raises(ValidationError):
        LiteratureLimits().fetches_per_run = 3


def test_the_backends_carry_the_limits_the_email_and_the_role_model(monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)  # nothing reaches the SDK when building
    limits = LiteratureLimits(max_source_bytes=1_000_000, fetch_timeout_seconds=12)
    role = RoleModel(model="other-model", input_per_mtok=1.0, output_per_mtok=2.0)

    built = build_backends(
        settings(ncbi_email="ops@example.org", literature_limits=limits), FakeClock(), role
    )

    assert isinstance(built, LiteratureBackends)
    assert isinstance(built.papers, OpenAlex) and built.papers._email == "ops@example.org"
    assert isinstance(built.fetcher, SafeFetcher)
    assert (built.fetcher._max_bytes, built.fetcher._timeout) == (1_000_000, 12)
    assert isinstance(built.web, AnthropicWebSearch) and built.web._model == "other-model"
    assert built.web._price.input_per_mtok == 1.0
