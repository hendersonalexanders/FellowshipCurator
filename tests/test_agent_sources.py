"""The assistant's integration tools, with pretend integrations (no network)."""

import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from fellowship_curator import db
from fellowship_curator.agent.approval import Approval, RecordingApprover, approve_all, deny_all
from fellowship_curator.agent.loops import Outcome
from fellowship_curator.agent.prompts import wants_adding
from fellowship_curator.agent.providers.base import estimate_tokens
from fellowship_curator.agent.providers.scripted import ScriptedProvider
from fellowship_curator.agent.session import AgentSession, RunReport
from fellowship_curator.agent.store import RunStatus
from fellowship_curator.agent.tools.sources import named_in
from fellowship_curator.agent.types import Message, ToolCall
from fellowship_curator.integrations.base import Integration, RunContext
from fellowship_curator.models import ScrapedEvent
from fellowship_curator.repository import Repository
from fellowship_curator.runner import RunService
from tests.conftest import TZ

TODAY = date(2026, 12, 8)
NOW = datetime(2026, 12, 8, 12, tzinfo=TZ)
ASK = "What's on at Gallagher Way?"
EVENTS = [
    ScrapedEvent("old", "Turkey Trot", date(2026, 11, 26)),
    ScrapedEvent("market", "Winter Market", datetime(2026, 12, 12, 10, tzinfo=TZ),
                 location="The Plaza", cost_text="Free", url="https://example.org/market",
                 raw={"page": 1}),
    ScrapedEvent("skate", "Skate Night", datetime(2026, 12, 16, 18, 30, tzinfo=TZ),
                 cost_text="$15"),
]
DONE = Message("assistant", "Done.")


class Venue(Integration):
    id = "gallagher_way"
    display_name = "Gallagher Way"
    events: list[ScrapedEvent] = EVENTS
    error: Exception | None = None
    contacts = 0

    def fetch(self, ctx: RunContext) -> Iterable[ScrapedEvent]:
        type(self).contacts += 1
        if self.error:
            raise self.error
        return self.events


class App:
    """One database and one source, with a clock the test can move."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.repo = Repository(conn)
        self.source = type("TestVenue", (Venue,), {"contacts": 0})
        self.registry = {self.source.id: self.source}
        self.now = NOW
        self.service = RunService(self.repo, self.registry, lambda: self.now)
        self.notices: list[str] = []
        self.approver = RecordingApprover(approve_all)

    def session(self, *replies: Message) -> AgentSession:
        self.provider = ScriptedProvider(list(replies))
        return AgentSession(self.conn, approver=self.approver, tz=TZ, today=lambda: TODAY,
                            provider_factory=lambda s: self.provider, registry=self.registry,
                            notify=self.notices.append, clock=lambda: self.now)

    def run(self, request: str, *replies: Message,
            cancel: threading.Event | None = None) -> RunReport:
        return self.session(*replies).run(request, cancel=cancel)

    def queued(self) -> list[tuple[str, str, str]]:
        return [(i.event.source_id, i.event.external_id, i.version.data.title)
                for i in self.repo.pending_queue()]


@pytest.fixture
def app() -> Iterator[App]:
    conn = db.connect(":memory:")
    yield App(conn)
    conn.close()


def fetch(**args: object) -> Message:
    return Message("assistant",
                   tool_calls=(ToolCall("fetch_source", {"source": "gallagher_way", **args}),))


def add(*numbers: int) -> Message:
    return Message("assistant", tool_calls=(
        ToolCall("add_from_source", {"source": "gallagher_way", "numbers": list(numbers)}),))


def outputs(report: RunReport) -> list[str]:
    return [m.content for m in report.result.messages if m.role == "tool"]


def listing(output: str) -> dict[str, object]:
    result: dict[str, object] = json.loads(output.split("\n")[1])  # inside the untrusted tags
    return result


# ---- fetching ---------------------------------------------------------------------------


def test_fetch_lists_upcoming_events_and_adds_nothing(app: App) -> None:
    report = app.run(ASK, fetch(), DONE)

    (output,) = outputs(report)
    assert output.startswith('<untrusted source="fetch_source">')
    assert listing(output) == {
        "source": "Gallagher Way", "showing": "2 of 2",
        "events": ["2. Sat Dec 12, 10 AM · Winter Market · The Plaza · Free",
                   "3. Wed Dec 16, 6:30 PM · Skate Night · $15"]}
    assert app.queued() == [] and app.approver.requests == []
    assert app.service.info("gallagher_way").cooldown_remaining == timedelta(days=3)
    assert app.notices == ["Checking Gallagher Way…"]


@pytest.mark.parametrize(("args", "titles"), [
    ({"end": "2026-12-13"}, ["Winter Market"]),
    ({"start": "2026-12-14"}, ["Skate Night"]),
    ({"start": "2026-11-01"}, ["Winter Market", "Skate Night"]),  # never past events
    ({"query": "FREE"}, ["Winter Market"]),
    ({"limit": 1}, ["Winter Market"]),
    ({"query": "weekend"}, []),
])
def test_filters(app: App, args: dict[str, object], titles: list[str]) -> None:
    found = listing(outputs(app.run(ASK, fetch(**args), DONE))[0])
    assert [line.split(" · ")[1] for line in found["events"]] == titles  # type: ignore[attr-defined]
    assert ("hint" in found) == (not titles)


def test_second_fetch_in_a_run_keeps_the_numbers_and_stays_off_the_site(app: App) -> None:
    app.source.min_interval = timedelta(0)
    report = app.run(ASK, fetch(), fetch(query="skate"), DONE)
    assert app.source.contacts == 1
    assert listing(outputs(report)[1])["events"] == ["3. Wed Dec 16, 6:30 PM · Skate Night · $15"]
    assert not any("cooldown" in n for n in app.notices)


def test_the_longest_list_fits_the_context(app: App) -> None:
    app.source.events = [
        ScrapedEvent(f"e{i}", "Long title " * 30, TODAY, location="Somewhere " * 30,
                     summary="Very wordy. " * 100) for i in range(60)]
    report = app.run(ASK, fetch(limit=50), DONE)
    (output,) = outputs(report)
    assert estimate_tokens({"messages": [{"content": output}]}) < 2500
    assert str(listing(output)["showing"]).endswith(" of 60")


# ---- cooldowns --------------------------------------------------------------------------


@pytest.mark.parametrize("by_run_button", [True, False])
def test_cooldown_reuses_the_last_fetch_and_warns_the_person(app: App,
                                                             by_run_button: bool) -> None:
    app.now = NOW - timedelta(days=1)
    if by_run_button:
        app.service.complete("gallagher_way", EVENTS)
    else:
        app.service.record_fetch("gallagher_way", EVENTS)
    app.now = NOW

    report = app.run(ASK, fetch(), DONE)

    assert app.source.contacts == 0
    (notice,) = app.notices
    assert notice == ("⚠ Gallagher Way is on cooldown for another 2 days, so this uses the "
                      "previous fetch from Mon Dec 7, 12 PM. Newer events or changes may be "
                      "missing.")
    result = listing(outputs(report)[0])
    assert "previous fetch from Mon Dec 7" in str(result["notice"])
    assert result["showing"] == "2 of 2"


def test_the_reuse_warning_is_in_the_approval_too(app: App) -> None:
    app.service.record_fetch("gallagher_way", EVENTS)
    app.run(ASK, fetch(), add(2), DONE)
    (request,) = app.approver.requests
    assert request.preview is not None
    assert "previous fetch" in request.preview.warning and "previous fetch" in request.summary


def test_cooldown_with_nothing_saved_is_explained(app: App) -> None:
    app.service.fail("gallagher_way", "Timed out")
    report = app.run(ASK, fetch(), DONE)
    assert app.source.contacts == 0
    assert "no earlier fetch to use" in outputs(report)[0]
    assert "no earlier fetch to use" in app.notices[0]


def test_after_the_cooldown_it_fetches_again(app: App) -> None:
    app.service.record_fetch("gallagher_way", EVENTS[:1])
    app.now = NOW + timedelta(days=3)
    report = app.run(ASK, fetch(), DONE)
    assert app.source.contacts == 1
    assert "notice" not in listing(outputs(report)[0])


# ---- only when a person asks ------------------------------------------------------------


@pytest.mark.parametrize(("request_text", "name", "named"), [
    ("What's on at gallagher way?", "Gallagher Way", True),
    ("check GallagherWay", "Gallagher Way", True),
    ("anything on Block Club this week?", "Block Club Chicago: Things To Do", True),
    ("What's on in Chicago?", "Block Club Chicago: Things To Do", False),
    ("Add this flyer", "Gallagher Way", False),
    ("run the sample", "Sample (offline fixture)", True),
])
def test_named_in(request_text: str, name: str, named: bool) -> None:
    assert named_in(request_text, name) is named


def test_a_source_the_person_did_not_name_needs_their_ok(app: App) -> None:
    app.approver = RecordingApprover(deny_all)
    report = app.run("Add the events from this flyer", fetch(), DONE)
    (request,) = app.approver.requests
    assert request.tool == "fetch_source" and not request.writes
    assert "didn't name this source" in request.summary
    assert app.source.contacts == 0 and "declined" in outputs(report)[0]
    assert app.service.info("gallagher_way").state.last_run_at is None


def test_an_unnamed_source_is_fetched_once_they_say_yes(app: App) -> None:
    app.run("What's on this weekend?", fetch(), fetch(query="free"), DONE)
    assert app.source.contacts == 1
    assert len(app.approver.requests) == 1  # the second list needs no website


def test_disabled_sources_are_not_offered(app: App) -> None:
    app.service.set_enabled("gallagher_way", False)
    report = app.run(ASK, fetch(), DONE)
    assert "no tool called 'fetch_source'" in outputs(report)[0]
    assert "Event websites" not in report.result.messages[0].content
    assert app.source.contacts == 0


def test_unknown_source_is_refused(app: App) -> None:
    report = app.run(ASK, fetch(source="ticketmaster"), DONE)
    assert "invalid arguments" in outputs(report)[0] and "gallagher_way" in outputs(report)[0]


# ---- failing and stopping ---------------------------------------------------------------


def test_a_failed_fetch_is_recorded_and_not_retried(app: App) -> None:
    app.source.error = RuntimeError("503 from the site")
    report = app.run(ASK, fetch(), DONE)
    assert app.source.contacts == 1
    assert "couldn't be read" in outputs(report)[0]
    info = app.service.info("gallagher_way")
    assert info.state.last_result == "Failed: 503 from the site"
    assert info.cooldown_remaining is not None


def test_stop_during_a_fetch_cancels_the_run(app: App) -> None:
    cancel = threading.Event()

    def fetch_then_stop(self: Integration, ctx: RunContext) -> Iterator[ScrapedEvent]:
        yield EVENTS[1]
        cancel.set()
        yield EVENTS[2]

    app.source.fetch = fetch_then_stop  # type: ignore[assignment,method-assign]
    report = app.run(ASK, fetch(), DONE, cancel=cancel)
    assert report.result.outcome is Outcome.CANCELLED
    assert app.service.info("gallagher_way").state.last_result == "Failed: Cancelled"


# ---- adding -----------------------------------------------------------------------------


def test_add_keeps_the_source_and_id_so_run_does_not_duplicate(app: App) -> None:
    app.run(ASK, fetch(), add(2), DONE)
    assert app.queued() == [("gallagher_way", "market", "Winter Market")]
    assert app.repo.pending_queue()[0].version.data == EVENTS[1]
    (request,) = app.approver.requests
    assert request.writes and request.preview is not None
    assert request.preview.source == "From Gallagher Way" and request.preview.warning == ""
    assert [(c.number, c.url) for c in request.preview.choices] == [
        (2, "https://example.org/market")]

    stats = app.service.complete("gallagher_way", EVENTS)  # the Run button, later
    assert (stats.new, stats.unchanged) == (2, 1)


def test_declined_adds_nothing(app: App) -> None:
    app.approver = RecordingApprover(deny_all)
    app.run(ASK, fetch(), add(2, 3), DONE)
    assert app.queued() == []


def test_the_person_can_narrow_it(app: App) -> None:
    app.approver = RecordingApprover(
        lambda r: Approval.yes(r.args.model_copy(update={"numbers": [3]})))
    app.run(ASK, fetch(), add(2, 3), DONE)
    assert [title for _, _, title in app.queued()] == ["Skate Night"]


def test_guards_before_approval(app: App) -> None:
    app.repo.ingest("llm", [ScrapedEvent("flyer", "Winter Market", date(2026, 12, 12))])
    report = app.run(ASK, fetch(), add(1, 2, 3, 99, 0, -1), DONE)
    (request,) = app.approver.requests
    assert request.args.numbers == [3]  # type: ignore[attr-defined]
    refusals = outputs(report)[1]
    assert "Turkey Trot: it's already over" in refusals
    assert "Winter Market: already in the app from another source" in refusals
    assert refusals.count("not a number in fetch_source's list") == 3
    assert "[already in the app]" in outputs(report)[0]


def test_add_before_fetching_is_refused(app: App) -> None:
    report = app.run(ASK, add(2), DONE)
    assert "call fetch_source for gallagher_way first" in outputs(report)[0]
    assert app.approver.requests == []


def test_numbers_from_another_run_do_not_count(app: App) -> None:
    app.run(ASK, fetch(), DONE)
    report = app.run(ASK, add(2), DONE)
    assert "first" in outputs(report)[0] and app.queued() == []


def test_resumed_run_adds_from_its_own_fetch(app: App) -> None:
    """The app closed while the person was deciding, and the source was run since: the
    numbers still mean what they meant."""
    session = app.session(fetch(), add(2))
    session.approver = lambda request: (_ for _ in ()).throw(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        session.run(ASK)
    (record,) = session.store.recent()
    session.store.recover_interrupted()
    newer = [ScrapedEvent("new", "Something Else", date(2026, 12, 20))] * 3
    app.service.record_fetch("gallagher_way", newer)

    report = app.session(DONE).resume(record.id)

    assert report.result.outcome is Outcome.ANSWERED
    assert app.queued() == [("gallagher_way", "market", "Winter Market")]
    assert app.source.contacts == 1


def test_old_fetches_are_dropped_once_no_run_needs_them(app: App) -> None:
    session = app.session(fetch(), DONE)
    run_id = session.run(ASK).run_id
    assert session.store.get(run_id).status is RunStatus.SUCCEEDED
    app.service.record_fetch("gallagher_way", EVENTS)
    count = app.conn.execute("SELECT COUNT(*) FROM source_fetches").fetchone()[0]
    assert count == 1


def test_prompt_only_mentions_sources_when_there_are_some(app: App) -> None:
    assert "Event websites" in app.run(ASK, DONE).result.messages[0].content
    app.registry.clear()
    assert "Event websites" not in app.run(ASK, DONE).result.messages[0].content


# ---- keeping the model on track ---------------------------------------------------------


def test_a_website_event_cannot_be_retyped(app: App) -> None:
    by_hand = Message("assistant", tool_calls=(ToolCall("create_events", {
        "events": [{"title": "Winter Market", "start_date": "2026-12-12"}]}),))
    report = app.run("Add the Winter Market from Gallagher Way", fetch(), by_hand, add(2), DONE)
    assert "use add_from_source instead (gallagher_way, number 2)" in outputs(report)[1]
    assert app.queued() == [("gallagher_way", "market", "Winter Market")]


def test_asking_in_chat_is_sent_back_once(app: App) -> None:
    ask = Message("assistant", "Shall I add it?")
    report = app.run("Add the market from Gallagher Way", fetch(), ask, add(2), DONE)
    assert app.queued() == [("gallagher_way", "market", "Winter Market")]
    assert len(app.approver.requests) == 1  # the person still decides
    assert report.result.answer == "Done."

    again = app.run("Add the skating from Gallagher Way", fetch(), ask, ask)
    assert again.result.answer == "Shall I add it?"  # only one reminder
    assert app.notices[-1] == "⚠ Nothing was added in this run."
    assert sum("Nothing was added" in n for n in app.notices) == 1  # not for the first run


def test_a_question_is_not_sent_back(app: App) -> None:
    report = app.run(ASK, fetch(), Message("assistant", "Want me to add any?"))
    assert report.result.answer == "Want me to add any?"


@pytest.mark.parametrize(("request_text", "offered"), [
    ("Add this flyer", False), ("Add this flyer and the Gallagher Way market", True)])
def test_flyer_requests_do_not_get_the_websites(app: App, tmp_path: Path, request_text: str,
                                                offered: bool) -> None:
    report = app.session(DONE).run(request_text, [tmp_path / "flyer.png"])
    assert ("Event websites" in report.result.messages[0].content) is offered


@pytest.mark.parametrize(("request_text", "wanted"), [
    ("Add the events on this flyer that aren't already in the app.", True),
    ("Only add the weekend events, not the weekday ones", True),
    ("Can you add this?", True),
    ("What's on this flyer? Don't add anything.", False),
    ("List these, but don’t go adding them", False),
    ("Read this without adding it", False),
    ("Should I add this one?", False),
    ("What's on at Gallagher Way?", False),
    ("Tell me the address", False),
])
def test_wants_adding(request_text: str, wanted: bool) -> None:
    assert wants_adding(request_text) is wanted
