"""run_python: its description, the result it builds, and calls through an agent."""

from __future__ import annotations

import asyncio
import base64
import gc
import html
import importlib.util
import io
import re
import time
import zipfile
from pathlib import Path
from typing import Any, NoReturn

import pandas as pd
import pytest
from chatlas import ContentToolRequest, ContentToolResult, StreamController, Tool
from chatlas.types import ContentImageInline, ContentText

import commons._run_python
from commons import Injected, data_source, measure, semantic_layer
from commons._agent import Agent
from commons._display import DISPLAY_EXTRA_KEY
from commons._execution._driver import Failure, Worker
from commons._execution._protocol import Error, OpaqueValue, Plot, Result, Text
from commons._execution._sandbox import protection_mode
from commons._provenance import TAG_EXTRA_KEY, Tag
from commons._run_python import (
    NO_OUTPUT,
    RESTART_NOTE,
    highlight_python,
    run_python_description,
    run_python_result,
    session_can_import,
)
from tests._agents import citation_request_of, new_agent, python_of

from ._provider import scripted_chat, text


@measure(description="Total revenue.")
def total_revenue(sales: Injected[Any]) -> float:
    return float(sales.execute("SELECT SUM(revenue) FROM sales").fetchone()[0])


def frame() -> pd.DataFrame:
    return pd.DataFrame({"revenue": [500.0, 900.0, 300.0]})


def png(width: int, height: int) -> bytes:
    """A PNG signature and IHDR header of the given size, which is all Plot reads."""
    header = width.to_bytes(4, "big") + height.to_bytes(4, "big")
    return (
        b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + header + b"\x08\x06\x00\x00\x00"
    )


def plot() -> Plot:
    return Plot(png=png(400, 300), display_png=png(800, 600))


def display(result: ContentToolResult) -> dict[str, Any]:
    assert result.extra is not None
    return result.extra[DISPLAY_EXTRA_KEY]


def tool_request(**arguments: Any) -> list[Any]:
    return [
        ContentToolRequest(id="call-run_python", name="run_python", arguments=arguments)
    ]


def run_python_tool(agent: Agent) -> Tool:
    tool = {tool.name: tool for tool in agent.get_tools()}["run_python"]
    assert isinstance(tool, Tool)
    return tool


def tool_results(agent: Agent) -> list[ContentToolResult]:
    return [
        content
        for turn in agent.get_turns()
        for content in turn.contents
        if isinstance(content, ContentToolResult)
    ]


# ---- the description --------------------------------------------------------


def test_the_preloaded_handles_name_the_registered_tools_that_store_results() -> None:
    description = run_python_description(
        ["search_pool", "call_measure", "run_sql"], has_measures=True, network="none"
    )
    assert "Results from call_measure and run_sql are preloaded" in description
    description = run_python_description(
        ["call_measure", "call_metrics", "run_sql"], has_measures=True, network="none"
    )
    assert "Results from call_measure, call_metrics, and run_sql are preloaded" in (
        description
    )
    description = run_python_description(
        ["call_calculation", "run_sql"], has_measures=False, network="none"
    )
    assert "Results from call_calculation and run_sql are preloaded" in description
    description = run_python_description(
        ["run_sql"], has_measures=False, network="none"
    )
    assert "Results from run_sql are preloaded" in description


def test_measure_sources_are_described_only_when_there_are_measures() -> None:
    with_measures = run_python_description(
        ["run_sql"], has_measures=True, network="none"
    )
    without = run_python_description(["run_sql"], has_measures=False, network="none")
    assert "inspect.getsource()" in with_measures
    assert "inspect.getsource()" not in without


def wheel(name: str, source: str) -> bytes:
    """A pure-Python wheel holding one module, ``name``, with ``source``."""
    buffer = io.BytesIO()
    info = f"{name}-1.0.dist-info"
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(f"{name}.py", source)
        archive.writestr(
            f"{info}/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n"
        )
        archive.writestr(
            f"{info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
            "Tag: py3-none-any\n",
        )
        archive.writestr(f"{info}/RECORD", "")
    return buffer.getvalue()


def sandboxed() -> bool:
    """Whether this host runs the session in a sandbox rather than guardrails."""
    try:
        return protection_mode() == "sandbox"
    except RuntimeError:
        return False


def test_guardrails_offer_no_install_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    # Guardrails deny the child process the install rule starts.
    monkeypatch.setattr(commons._run_python, "protection_mode", lambda: "guardrails")
    description = run_python_description(["run_sql"], has_measures=False, network="full")
    rules = description.split("\n\nRules:")[1]
    assert "only packages that are already installed can be imported" in rules


@pytest.mark.skipif(not session_can_import("pip"), reason="the session has no pip")
@pytest.mark.skipif(not sandboxed(), reason="only the sandbox allows child processes")
async def test_the_install_rule_installs_a_package_in_the_sandbox() -> None:
    description = run_python_description(
        ["run_sql"], has_measures=False, network="full", can_install=True
    )
    snippet = re.search(r"`(import subprocess.*?)`", description)
    assert snippet is not None
    # A local wheel, so the test needs no index: the snippet is what is
    # checked, and it runs in the sandbox the way the model would run it.
    data = base64.b64encode(wheel("commons_probe", "VALUE = 42\n")).decode()
    worker = Worker(network="full")
    try:
        staged = await worker.run(
            "import base64, os, tempfile\n"
            "package = os.path.join(tempfile.mkdtemp(), "
            "'commons_probe-1.0-py3-none-any.whl')\n"
            f"open(package, 'wb').write(base64.b64decode({data!r}))"
        )
        assert isinstance(staged, Result)
        installed = await worker.run(snippet.group(1).replace("'PACKAGE'", "package"))
        assert isinstance(installed, Result)
        imported = await worker.run("import commons_probe\ncommons_probe.VALUE")
        assert isinstance(imported, Result)
        assert imported.value == 42
    finally:
        await worker.aclose()


@pytest.mark.parametrize(
    ("network", "can_install", "rule"),
    [
        ("none", True, "- The session has no network access."),
        ("full", True, "'-m', 'pip', 'install'"),
        ("full", False, "only packages that are already installed can be imported"),
    ],
)
def test_the_network_rule_says_what_the_session_can_reach(
    network: Any, can_install: bool, rule: str
) -> None:
    description = run_python_description(
        ["run_sql"], has_measures=False, network=network, can_install=can_install
    )
    assert rule in description.split("\n\nRules:")[1]


def test_the_plot_rule_says_whether_the_session_can_draw() -> None:
    def rules(can_plot: bool) -> str:
        return run_python_description(
            ["run_sql"], has_measures=False, network="none", can_plot=can_plot
        ).split("\n\nRules:")[1]

    assert "at most one matplotlib figure per call" in rules(True)
    assert "the session cannot draw plots" in rules(False)


def test_a_module_the_isolated_session_cannot_see_is_not_importable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert session_can_import("pytest")
    assert not session_can_import("no_such_module_for_commons")
    # On PYTHONPATH and so on this process's path, but -I ignores both.
    (tmp_path / "only_on_pythonpath.py").write_text("")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.syspath_prepend(str(tmp_path))
    assert importlib.util.find_spec("only_on_pythonpath") is not None
    assert not session_can_import("only_on_pythonpath")


def test_a_probe_that_fails_to_run_is_asked_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Too short for the interpreter to start, so the probe times out.
    monkeypatch.setattr("commons._run_python.PROBE_TIMEOUT", 1e-6)
    assert not session_can_import("email")
    monkeypatch.undo()
    assert session_can_import("email")


# ---- the result -------------------------------------------------------------


def test_a_result_shows_what_was_printed_and_the_value() -> None:
    output = (
        Text(stream="stdout", text="hi\n"),
        Text(stream="stderr", text="warn\n"),
        Text(stream="stdout", text="partial"),
        Text(stream="stdout", text=" line\n"),
    )
    result = run_python_result(
        "print('hi')\n1 + 1", Result(id="c1", value=2, output=output)
    )
    # Streams interleave as written; the value starts its own line.
    assert result.value == "hi\nwarn\npartial line\n2"
    assert result.extra is not None
    assert result.extra[TAG_EXTRA_KEY] == Tag.B
    assert display(result)["title"] == "Analyzed data"
    assert display(result)["open"] is False


def test_a_restarted_session_is_noted_for_the_model_only() -> None:
    result = run_python_result("x", Result(id="c1", value=2), restarted=True)
    assert result.value == f"{RESTART_NOTE}\n2"
    assert "restarted" not in str(display(result)["html"])


def test_a_call_that_shows_nothing_says_so() -> None:
    assert run_python_result("x = 1", Result(id="c1")).value == NO_OUTPUT


def test_a_frame_value_is_a_table_and_an_opaque_value_is_its_repr() -> None:
    table = run_python_result("df", Result(id="c1", value=frame())).value
    assert "| revenue |" in table
    opaque = OpaqueValue(type_name="Connection", text="<Connection at 0x1>")
    assert run_python_result("con", Result(id="c1", value=opaque)).value == (
        "<Connection at 0x1>"
    )


def test_an_error_shows_the_traceback_and_a_failure_its_message() -> None:
    error = Error(
        id="c1",
        message="NameError: name 'y' is not defined",
        traceback="Traceback...\nNameError",
        output=(Text(stream="stdout", text="got this far"),),
    )
    # What ran before the error is kept, so the model sees how far it got.
    assert run_python_result("y", error).value == (
        "got this far\nTraceback...\nNameError"
    )
    failure = run_python_result("1", Failure(message="the Python session crashed."))
    assert failure.value == "Error: the Python session crashed."
    assert failure.extra is not None
    assert failure.extra[TAG_EXTRA_KEY] == Tag.B


def test_plots_reach_the_model_as_images_and_the_reader_at_their_size() -> None:
    output = (
        Text(stream="stdout", text="before\n"),
        plot(),
        Text(stream="stdout", text="after\n"),
    )
    result = run_python_result("fig", Result(id="c1", value=3, output=output))
    parts = result.value
    assert isinstance(parts, list)
    # The plot keeps its place between the text written before and after it.
    assert [type(part) for part in parts] == [
        ContentText,
        ContentImageInline,
        ContentText,
        ContentText,
    ]
    assert parts[0].text == "before"
    assert base64.b64decode(parts[1].data) == plot().png
    assert parts[2].text == "after\n3"
    assert "already visible to the user" in parts[-1].text
    shown = display(result)
    assert shown["open"] is True
    html = str(shown["html"])
    assert 'class="commons-run-details"' in html
    assert base64.b64encode(plot().display_png).decode() in html
    assert 'width="400"' in html and 'height="300"' in html


def test_the_display_shows_the_code_and_its_output_escaped() -> None:
    html = str(
        display(run_python_result("'<b>'", Result(id="c1", value="<b>")))["html"]
    )
    assert 'class="commons-run-code"' in html
    assert "#&gt; &#x27;&lt;b&gt;&#x27;" in html or "#&gt; '&lt;b&gt;'" in html
    assert "<b>" not in html


# ---- highlighting -----------------------------------------------------------


def test_highlighting_marks_tokens_with_the_stylesheets_classes() -> None:
    out = highlight_python("def f(x):\n    return len('a') + 1  # note\n")
    assert '<span class="hl kwa">def</span>' in out
    assert '<span class="hl kwd">len</span>' in out
    assert '<span class="hl sng">&#x27;a&#x27;</span>' in out
    assert '<span class="hl num">1</span>' in out
    assert '<span class="hl com"># note</span>' in out


def test_text_that_does_not_tokenize_is_escaped_plainly() -> None:
    assert highlight_python("'''<open") == "&#x27;&#x27;&#x27;&lt;open"


def test_a_carriage_return_before_non_ascii_text_keeps_its_text() -> None:
    # Python 3.12+ tokenize raises UnicodeDecodeError on this input, and
    # earlier versions highlight it, so only the text is the same everywhere.
    source = "#> 50%\r\u00e9t\u00e9"
    assert html.unescape(re.sub(r"<[^>]+>", "", highlight_python(source))) == source


def test_a_carriage_return_or_form_feed_does_not_shift_the_highlighting() -> None:
    out = highlight_python('#> 50%\r100%\n# a\x0cb\ng("z")')
    assert '<span class="hl kwd">g</span>(<span class="hl sng">&quot;z&quot;</span>)' in out
    assert html.unescape(re.sub(r"<[^>]+>", "", out)) == '#> 50%\r100%\n# a\x0cb\ng("z")'


# ---- through an agent -------------------------------------------------------


def test_an_agent_registers_run_python_with_the_measure_source_note() -> None:
    agent = new_agent(
        scripted_chat(),
        {"sales": data_source(sales=frame())},
        semantic_layer(total_revenue),
    )
    description = run_python_tool(agent).schema["function"]["description"]
    assert "inspect.getsource()" in description
    assert "Results from call_measure and run_sql are preloaded" in description


def test_chat_runs_code_against_a_preloaded_handle() -> None:
    dated = frame().assign(
        month=pd.to_datetime(["2024-01-01", "2024-02-01", "2024-03-01"]).date
    )
    agent = new_agent(
        scripted_chat(
            [
                [
                    ContentToolRequest(
                        id="q", name="run_sql", arguments={"sql": "SELECT * FROM sales"}
                    )
                ],
                tool_request(
                    code="f\"{type(r1).__name__} {r1['revenue'].sum()} "
                    "{r1['month'].min()}\""
                ),
                text("Done."),
            ]
        ),
        data_source(sales=dated),
    )
    agent.chat("Total revenue?", echo="none")
    run = tool_results(agent)[-1]
    # A date column would leave a list of rows unable to cross as data.
    assert run.value == "'DataFrame 1700.0 2024-01-01'"
    # The async tool is back in place for stream_async.
    assert run_python_tool(agent)._is_async


async def test_stream_async_keeps_session_state_and_reads_measure_sources() -> None:
    agent = new_agent(
        scripted_chat(
            [
                tool_request(code="x = 41"),
                tool_request(
                    code="import inspect\nprint(inspect.getsource(total_revenue))\nx + 1"
                ),
                text("Done."),
            ]
        ),
        {"sales": data_source(sales=frame())},
        semantic_layer(total_revenue),
    )
    stream = await agent.stream_async("Go.")
    [chunk async for chunk in stream]
    run = tool_results(agent)[-1]
    assert "def total_revenue(sales" in run.value
    assert "\n42" in run.value


async def test_the_stop_button_ends_a_running_call() -> None:
    # shinychat's stop button only sets the controller's flag, which chatlas
    # reads between chunks, so the agent has to stop the call itself.
    agent = new_agent(
        scripted_chat(
            [
                tool_request(code="x = 41"),
                tool_request(code="import time\ntime.sleep(60)"),
                text("Done."),
                tool_request(code="x"),
                text("Done."),
            ]
        ),
        data_source(sales=frame()),
    )
    controller = StreamController()

    async def consume() -> None:
        stream = await agent.stream_async("Go.", controller=controller)
        [chunk async for chunk in stream]

    started = time.monotonic()
    consuming = asyncio.ensure_future(consume())
    while len(tool_results(agent)) < 1:
        await asyncio.sleep(0.05)
    await asyncio.sleep(1)
    controller.cancel()
    await asyncio.wait_for(consuming, 30)
    assert time.monotonic() - started < 30
    assert "stopped this call" in tool_results(agent)[-1].value

    controller.reset()
    stream = await agent.stream_async("Again.", controller=controller)
    [chunk async for chunk in stream]
    # The stop interrupted the sleep and kept the session, so x survives
    # and there is no restart to report.
    after = tool_results(agent)[-1].value
    assert not after.startswith(RESTART_NOTE)
    assert after.startswith("41")


@pytest.mark.skipif(
    importlib.util.find_spec("matplotlib") is None, reason="needs matplotlib"
)
async def test_a_plot_reaches_the_model_as_an_image() -> None:
    provider_chat = scripted_chat(
        [
            tool_request(code="import matplotlib.pyplot as plt\nplt.plot([1, 2, 3])"),
            text("Done."),
        ]
    )
    agent = new_agent(provider_chat, data_source(sales=frame()))
    stream = await agent.stream_async("Plot it.")
    [chunk async for chunk in stream]
    run = tool_results(agent)[-1]
    assert any(isinstance(part, ContentImageInline) for part in run.value)
    # chatlas moves the image out of the tool result for the provider.
    last_request = agent.provider.requests[-1]  # type: ignore[attr-defined]
    sent = [content for turn in last_request for content in turn.contents]
    assert any(isinstance(content, ContentImageInline) for content in sent)


def test_the_network_argument_reaches_the_description_and_annotations() -> None:
    agent = new_agent(scripted_chat(), data_source(sales=frame()), network="full")
    tool = run_python_tool(agent)
    rules = tool.schema["function"]["description"].split("\n\nRules:")[1]
    assert "The session has network access" in rules
    assert tool.annotations is not None
    assert tool.annotations.get("openWorldHint") is True
    assert python_of(agent)._worker._network == "full"


def test_a_network_other_than_none_or_full_is_refused() -> None:
    with pytest.raises(ValueError):
        new_agent(scripted_chat(), data_source(sales=frame()), network="some")  # type: ignore[arg-type]


def test_chat_restores_the_async_tool_when_the_turn_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = new_agent(scripted_chat(), data_source(sales=frame()))

    def unavailable(**_: Any) -> NoReturn:
        raise ConnectionError("provider unavailable")

    monkeypatch.setattr(agent.provider, "chat_perform", unavailable)
    with pytest.raises(ConnectionError):
        agent.chat("Hello?", echo="none")
    assert run_python_tool(agent)._is_async


def test_chat_leaves_a_removed_run_python_removed() -> None:
    agent = new_agent(scripted_chat([text("Hi.")]), data_source(sales=frame()))
    agent.set_tools([tool for tool in agent.get_tools() if tool.name != "run_python"])
    agent.chat("Hello?", echo="none")
    assert "run_python" not in {tool.name for tool in agent.get_tools()}


def test_the_first_run_python_result_of_a_turn_asks_for_citations() -> None:
    agent = new_agent(
        scripted_chat([tool_request(code="1 + 1"), text("Done.")]),
        data_source(sales=frame()),
    )
    agent.chat("What is one plus one?", echo="none")
    run = tool_results(agent)[-1]
    assert run.value == f"2\n\n{citation_request_of(agent).reminder}"


def test_dropping_the_agent_stops_its_session_thread() -> None:
    agent = new_agent(
        scripted_chat([tool_request(code="1"), text("Done.")]),
        data_source(sales=frame()),
    )
    agent.chat("Go.", echo="none")
    thread = python_of(agent)._thread
    assert thread is not None and thread.is_alive()
    del agent
    gc.collect()
    thread.join(15)
    assert not thread.is_alive()
