"""The complete app: what it composes for local development and demos."""

from __future__ import annotations

from pathlib import Path

import pytest

# shinychat brings shiny and htmltools with it, so it stands for the extra.
pytest.importorskip("shinychat", reason="commons[shiny] is not installed")

import pandas as pd
import shiny
from htmltools import RenderedHTML
from shiny.session import session_context

import commons
from commons._agent import Agent
from tests._agents import new_agent

from ._provider import scripted_chat
from ._session import IdleSession


def agent() -> Agent:
    frame = pd.DataFrame({"revenue": [500.0, 900.0], "region": ["EMEA", "Americas"]})
    return new_agent(scripted_chat(), commons.data_source(sales=frame))


def test_the_app_is_a_shiny_app() -> None:
    assert isinstance(commons.ui.app(agent()), shiny.App)


def test_the_conversation_id_rides_in_the_url() -> None:
    # R's app enables URL bookmarking so a conversation can be linked to.
    # shinychat's `url` restore mode is that, without a bookmark store.
    built = commons.ui.app(agent())
    session = IdleSession()

    with session_context(session):
        chat = built.server(session.input, session.output, session)

    assert chat is not None
    assert chat.history._restore_mode == "url"


def rendered(built: shiny.App) -> RenderedHTML:
    # `shiny.App` renders the page at construction.
    assert isinstance(built.ui, dict)
    return built.ui


def test_the_page_serves_the_commons_chat_assets() -> None:
    dependencies = rendered(commons.ui.app(agent()))["dependencies"]

    assert "commons-chat" in [dependency.name for dependency in dependencies]


def test_the_development_toolbar_carries_a_dark_mode_switch() -> None:
    html = rendered(commons.ui.app(agent()))["html"]

    assert "bslib-input-dark-mode" in html


def test_the_toolbar_can_be_turned_off_for_anyone_else() -> None:
    html = rendered(commons.ui.app(agent(), toolbar=False))["html"]

    assert "bslib-input-dark-mode" not in html
    assert 'id="chat"' in html


def test_the_page_has_a_drawer_wide_enough_for_documents() -> None:
    html = rendered(commons.ui.app(agent()))["html"]

    # Documents open in the drawer, and shinychat's default width is too
    # narrow to read one.
    assert '<shiny-chat-drawer width="640px"' in html


def test_the_client_has_to_be_a_commons_agent() -> None:
    # Refused when the app is built, not when the first visitor arrives, as
    # `commons_app()` does.
    with pytest.raises(TypeError, match="client"):
        commons.ui.app(scripted_chat())  # type: ignore[arg-type]


def test_kwargs_reach_shiny_app(tmp_path: Path) -> None:
    built = commons.ui.app(agent(), static_assets={"/assets": tmp_path})

    assert built._static_assets == {"/assets": tmp_path}


def test_the_app_warms_the_agent_once_it_serves_its_first_page(
    tmp_path: Path,
) -> None:
    notes = tmp_path / "notes.md"
    notes.write_text("# Revenue\n\nRevenue means booked revenue.", encoding="utf-8")
    the_agent = new_agent(
        scripted_chat(),
        commons.data_source(
            sales=pd.DataFrame({"revenue": [500.0], "region": ["EMEA"]})
        ),
        context_layer=commons.context_layer(files=[notes]),
    )
    layer = the_agent._context_layer
    assert layer is not None
    built = commons.ui.app(the_agent)
    session = IdleSession()

    with session_context(session):
        built.server(session.input, session.output, session)

    # server() prewarms on idle; this guards the wiring through app(), and
    # test_ui_server.py covers the mechanism itself.
    assert layer._store_cache is None
    session.go_idle()
    assert layer._store_cache is not None
