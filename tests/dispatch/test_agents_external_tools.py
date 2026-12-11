from growbridge.agents.tools import build_toolset

EXPECTED = {
    "submit_compute_job",
    "get_compute_job",
    "fetch_compute_artifacts",
    "search_papers",
    "search_web",
    "fetch_source",
}


def test_every_web_tool_that_reaches_out_is_external(env):
    """read_source reads web text from the local archive: reads_web, but nothing to replay."""
    for tools in env.tools().values():
        for tool in tools:
            if tool.reads_web and tool.name != "read_source":
                assert tool.external, tool.name


def test_external_tools_are_exactly_the_reviewed_list(env):
    names = {t.name for tools in env.tools().values() for t in tools if t.external}
    assert names == EXPECTED


def test_toolset_reports_external_by_name(env):
    toolset = build_toolset("literature", env.tools()["literature"])
    assert toolset.external("search_papers")
    assert not toolset.external("read_source")
    assert not toolset.external("no_such_tool")
