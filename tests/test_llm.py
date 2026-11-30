"""LLM parsing: everything except the real engine and model (those are checked by hand
and by the speed check). The engine is replaced by canned JSON."""

import hashlib
import json
import threading
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QColor, QImage

from fellowship_curator.llm import download
from fellowship_curator.llm.catalog import BY_ID, ModelFile, ModelSpec, Tier, fits, recommend
from fellowship_curator.llm.drafts import (
    SAME,
    SIMILAR,
    DraftEvent,
    draft_from_model,
    external_id,
    join_parts,
    match,
    parse_time,
    to_scraped,
)
from fellowship_curator.llm.engine import CONTEXT, EngineConfig
from fellowship_curator.llm.extract import (
    MAX_OUTPUT_TOKENS,
    SYSTEM,
    TEXT_CHUNK,
    TILE_HEIGHT,
    TILE_OVERLAP,
    UnreadableImage,
    extract,
    parse_response,
    prepare_image,
    prepare_text,
    request_body,
)
from fellowship_curator.llm.hardware import GIB, Gpu, Hardware, parse_device_list
from fellowship_curator.llm.settings import CPU, LlmSettings

TZ = ZoneInfo("America/Chicago")
REF = date(2026, 11, 1)


def _hw(ram_gib: float, gpus: tuple[Gpu, ...] = ()) -> Hardware:
    return Hardware("Test CPU", 8, int(ram_gib * GIB), 100 * GIB, gpus)


def _png(width: int, height: int) -> bytes:
    image = QImage(width, height, QImage.Format.Format_RGB888)
    image.fill(QColor("white"))
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    image.save(buffer, "PNG")  # type: ignore[call-overload]
    return bytes(buffer.data().data())


# ---- hardware and recommendations -------------------------------------------------------


def test_parse_device_list() -> None:
    output = """ggml_vulkan: Found 2 Vulkan devices:
Available devices:
  Vulkan0: NVIDIA GeForce RTX 3090 Ti (24309 MiB, 23541 MiB free)
  Vulkan1: AMD Radeon(TM) Graphics (32586 MiB, 30956 MiB free)
"""
    assert parse_device_list(output) == [
        ("Vulkan0", "NVIDIA GeForce RTX 3090 Ti", 24309 * 1024 * 1024),
        ("Vulkan1", "AMD Radeon(TM) Graphics", 32586 * 1024 * 1024),
    ]


@pytest.mark.parametrize(
    ("ram", "gpus", "expected"),
    [
        (64, (Gpu("Vulkan0", "RTX 3090 Ti", 24 * GIB, False),), "qwen3vl-8b"),
        (32, (Gpu("Vulkan0", "RTX 3060", 12 * GIB, False),), "qwen3vl-8b"),
        (16, (Gpu("Vulkan0", "RTX 3060 Ti", 8 * GIB, False),), "qwen3vl-4b"),
        (16, (Gpu("Vulkan0", "GTX 1050", 2 * GIB, False),), "qwen3vl-4b"),  # card too small
        (16, (Gpu("Vulkan0", "Radeon(TM) Graphics", 8 * GIB, True),), "qwen3vl-4b"),  # built-in
        (16, (), "qwen3vl-4b"),
        (8, (), "qwen3vl-2b"),
        (4, (), "qwen3vl-2b"),
    ],
)
def test_recommend(ram: int, gpus: tuple[Gpu, ...], expected: str) -> None:
    assert recommend(_hw(ram, gpus)).model.id == expected


def test_fits_warns_about_memory() -> None:
    assert fits(BY_ID["qwen3vl-8b"], _hw(64, (Gpu("V0", "Big", 24 * GIB, False),))) is None
    assert "memory" in (fits(BY_ID["qwen3vl-4b"], _hw(8)) or "")
    assert fits(BY_ID["qwen3vl-2b"], _hw(8)) is None


def test_catalog_is_pinned() -> None:
    for spec in BY_ID.values():
        assert len(spec.revision) == 40
        for f in spec.files:
            assert len(f.sha256) == 64 and f.size > 0
            assert spec.revision in spec.url(f)


# ---- reading model output -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [("19:00", time(19)), ("7pm", time(19)), ("7:30 PM", time(19, 30)), ("12am", time(0)),
     ("12 p.m.", time(12)), ("9", time(9)), ("25:00", None), ("noonish", None), (None, None)],
)
def test_parse_time(text: str | None, expected: time | None) -> None:
    assert parse_time(text) == expected


def test_draft_from_model_cleans_up() -> None:
    draft = draft_from_model({
        "title": " Pumpkin Smash ", "start_date": "2026-11-07", "end_date": "2026-11-07",
        "start_time": "10:00", "end_time": "null", "location": "null", "cost": "($)",
    })
    assert draft == DraftEvent(title="Pumpkin Smash", start_date=date(2026, 11, 7),
                               start_time=time(10), cost="Paid")


def test_problems_and_warnings() -> None:
    assert DraftEvent(title="x", start_date=REF).problems() == []
    assert DraftEvent().problems() == ["Title is missing", "Start date is missing"]
    assert "End date is before the start date" in DraftEvent(
        title="x", start_date=REF, end_date=date(2026, 10, 1)).problems()
    assert "End time without a start time" in DraftEvent(
        title="x", start_date=REF, end_time=time(9)).problems()
    far = DraftEvent(title="x", start_date=date(2027, 11, 1))
    assert any("check the year" in w for w in far.warnings(REF))


def test_to_scraped_all_day_timed_and_overnight() -> None:
    all_day = to_scraped(DraftEvent(title="Fest", start_date=REF, end_date=date(2026, 11, 3),
                                    cost="$10", source_label="IG"), TZ)
    assert all_day.start == REF and all_day.end == date(2026, 11, 3)
    assert all_day.cost_min == 10 and all_day.summary == "Source: IG"

    timed = to_scraped(DraftEvent(title="Jazz", start_date=REF, start_time=time(21),
                                  end_time=time(1)), TZ)
    assert timed.start == datetime(2026, 11, 1, 21, tzinfo=TZ)
    assert timed.end == datetime(2026, 11, 2, 1, tzinfo=TZ)  # crosses midnight

    span = to_scraped(DraftEvent(title="Fair", start_date=REF, end_date=date(2026, 11, 2),
                                 start_time=time(10)), TZ)
    assert span.all_day and "Starts 10:00" in span.summary

    with pytest.raises(ValueError):
        to_scraped(DraftEvent(title="", start_date=REF), TZ)


def test_external_id_is_stable_and_distinct() -> None:
    a = DraftEvent(title="Pumpkin Smash!", start_date=REF)
    assert external_id(a) == external_id(DraftEvent(title="pumpkin smash", start_date=REF))
    assert external_id(a) != external_id(DraftEvent(title="Pumpkin Smash", start_date=date(
        2026, 11, 2)))
    # Same title, day and time at two venues: two events, not one.
    venue_a = DraftEvent(title="Open House", start_date=REF, location="Venue A")
    venue_b = DraftEvent(title="Open House", start_date=REF, location="Venue B")
    assert external_id(venue_a) != external_id(venue_b)


def test_match_tells_same_from_similar() -> None:
    assert match("Vjosa Market", REF, "vjosa market!", REF) == SAME
    assert match("Chicago Vintage Fest", REF, "Chicago Vintage Fst", REF) == SAME  # misread
    assert match("Farmers Market", REF, "Uptown Farmers Market", REF) == SIMILAR
    assert match("Jazz Night 1", REF, "Jazz Night 2", REF) is None  # numbers must agree
    assert match("Farmers Market", REF, "Farmers Market", date(2026, 11, 2)) is None
    assert match("Jazz Night", REF, "Pumpkin Smash", REF) is None


def test_join_parts_drops_only_overlap_repeats() -> None:
    first = [DraftEvent(title="Farmers Market", start_date=REF, location="Lincoln Square"),
             DraftEvent(title="Uptown Farmers Market", start_date=REF),  # kept: same part
             DraftEvent(title="Vjosa Market", start_date=REF)]
    second = [DraftEvent(title="Vjosa Market", start_date=REF),  # the overlap, read again
              DraftEvent(title="Farmers Market", start_date=REF, location="Logan Square"),
              DraftEvent(title="Vjosa Market", start_date=date(2026, 11, 8))]
    titles = [(d.title, d.location, d.start_date.day if d.start_date else 0)
              for d in join_parts([first, second])]
    assert titles == [("Farmers Market", "Lincoln Square", 1), ("Uptown Farmers Market", "", 1),
                      ("Vjosa Market", "", 1), ("Farmers Market", "Logan Square", 1),
                      ("Vjosa Market", "", 8)]


def test_parse_response_salvages_truncated_output() -> None:
    content = ('{"events": [{"title": "A", "start_date": "2026-11-01", "end_date": null, '
               '"start_time": null, "end_time": null, "location": null, "cost": null}, '
               '{"title": "B", "start_da')
    assert [d.title for d in parse_response(content)] == ["A"]


# ---- preparing input ----------------------------------------------------------------------


def test_prepare_image_scales_and_tiles(qapp: object) -> None:
    [single] = prepare_image(_png(2000, 1500))
    assert single.png is not None
    assert QImage.fromData(single.png).width() == 1280

    parts = prepare_image(_png(1000, 5000))
    assert len(parts) > 1
    heights = [QImage.fromData(p.png or b"").height() for p in parts]
    assert max(heights) <= TILE_HEIGHT and sum(heights) > 5000  # overlap

    with pytest.raises(UnreadableImage):
        prepare_image(b"not an image")


def test_prepare_text_chunks_on_paragraphs() -> None:
    text = "\n\n".join(f"Event {i}: " + "x" * 3000 for i in range(8))
    parts = prepare_text(text)
    assert len(parts) > 1
    assert all(p.text and len(p.text) <= TEXT_CHUNK for p in parts)
    assert prepare_text("   ") == []


def test_request_fits_the_engine_context(qapp: object) -> None:
    # The largest single image part, the instructions, and the answer must all fit.
    tallest = TILE_HEIGHT + TILE_OVERLAP
    image_tokens = (1280 // 32) * (tallest // 32)
    instructions = len(SYSTEM) // 3
    assert image_tokens + instructions + MAX_OUTPUT_TOKENS < CONTEXT
    assert TEXT_CHUNK // 3 + instructions + MAX_OUTPUT_TOKENS < CONTEXT


def test_request_body_shape(qapp: object) -> None:
    [part] = prepare_image(_png(800, 600))
    body = request_body(part, REF)
    content = body["messages"][1]["content"]
    assert content[0]["text"].startswith("Reference date: Sunday, 2026-11-01.")
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert body["response_format"]["type"] == "json_schema"


def _events_json(*titles: str) -> str:
    return json.dumps({"events": [
        {"title": t, "start_date": "2026-11-01", "end_date": None, "start_time": None,
         "end_time": None, "location": None, "cost": None} for t in titles]})


def test_extract_runs_each_part_and_reports_progress() -> None:
    calls = []
    messages: list[str] = []

    def generate(body: dict[str, object], on_stream: object) -> tuple[str, bool]:
        calls.append(body)
        return _events_json(f"Event {len(calls)}"), False

    parts = prepare_text("one\n\n" + "y" * (TEXT_CHUNK - 1))
    drafts = extract(parts, REF, generate, messages.append)
    assert [d.title for d in drafts] == ["Event 1", "Event 2"]
    assert any(m.startswith("Part 2 of 2") for m in messages)


def test_extract_splits_a_part_whose_answer_was_cut_off() -> None:
    text = "\n".join(f"Nov 1: Event {i} at Some Venue" for i in range(120))
    seen: list[int] = []
    warnings: list[str] = []

    def generate(body: dict[str, object], on_stream: object) -> tuple[str, bool]:
        prompt = body["messages"][1]["content"][0]["text"]  # type: ignore[index]
        size = len(prompt)
        seen.append(size)
        if size > 2500:  # too long to answer in one go: the answer gets cut off
            return _events_json("Event 0")[:-20], True
        lines = [ln.split(": ", 1)[1] for ln in prompt.splitlines() if ln.startswith("Nov 1:")]
        return _events_json(*lines), False

    drafts = extract(prepare_text(text), REF, generate, warn=warnings.append)
    assert len({d.title for d in drafts}) == 120 and not warnings
    assert len(seen) > 1  # it was read again in halves

    def always_cut(body: dict[str, object], on_stream: object) -> tuple[str, bool]:
        return _events_json("Event 0", "Event 1")[:-30], True

    drafts = extract(prepare_text(text), REF, always_cut, warn=warnings.append)
    assert drafts and warnings and "may be missing" in warnings[0]


def test_bound_service_uses_the_runs_cancel(tmp_path: Path) -> None:
    from fellowship_curator.llm.service import LlmService

    service = LlmService(tmp_path, tmp_path / "llm.json", engine=None)
    cancel = threading.Event()
    bound = service.bound(cancel)
    assert bound.default_cancel is cancel and service.default_cancel is None
    assert bound.engine is service.engine and bound.settings_path == service.settings_path


def test_saved_device_is_found_again_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fellowship_curator.llm import service as service_module
    from fellowship_curator.llm.engine import Engine
    from fellowship_curator.llm.service import LlmService

    devices = [("Vulkan0", "AMD Radeon(TM) Graphics", 1), ("Vulkan1", "RTX 3090 Ti", 1)]
    monkeypatch.setattr(service_module, "list_devices", lambda exe: devices)
    service = LlmService(tmp_path, tmp_path / "llm.json", Engine(Path("x.exe"), tmp_path / "l"))
    saved = LlmSettings(model_id="qwen3vl-8b", device="Vulkan0", device_name="RTX 3090 Ti")
    assert service._current_device(saved) == "Vulkan1"  # the card moved
    assert LlmSettings.load(tmp_path / "llm.json").device == "Vulkan1"  # and that was saved
    gone = LlmSettings(model_id="qwen3vl-8b", device="Vulkan2", device_name="Old GPU")
    assert service._current_device(gone) == CPU
    assert service._current_device(LlmSettings(device=CPU, device_name="Ryzen")) == CPU


# ---- engine config and settings -----------------------------------------------------------


def test_engine_args(tmp_path: Path) -> None:
    spec = BY_ID["qwen3vl-4b"]
    gpu = EngineConfig(spec, tmp_path, "Vulkan0").args(Path("llama-server.exe"), 1234)
    assert gpu[gpu.index("--device") + 1] == "Vulkan0"
    assert "--no-mmproj-offload" not in gpu and "-ngl" not in gpu  # engine fits layers itself
    assert gpu[gpu.index("--host") + 1] == "127.0.0.1"
    cpu = EngineConfig(spec, tmp_path, CPU).args(Path("llama-server.exe"), 1234)
    assert "--no-mmproj-offload" in cpu


def test_settings_round_trip_and_bad_file(tmp_path: Path) -> None:
    path = tmp_path / "llm.json"
    assert LlmSettings.load(path) == LlmSettings()
    LlmSettings(model_id="qwen3vl-2b", device="Vulkan1").save(path)
    loaded = LlmSettings.load(path)
    assert loaded.model is BY_ID["qwen3vl-2b"] and loaded.device == "Vulkan1"
    path.write_text("{nope", encoding="utf-8")
    assert LlmSettings.load(path) == LlmSettings()


# ---- downloading --------------------------------------------------------------------------


def _fake_spec(blobs: dict[str, bytes]) -> ModelSpec:
    files = [ModelFile(name, len(data), hashlib.sha256(data).hexdigest())
             for name, data in blobs.items()]
    return ModelSpec("test", "Test", Tier.LIGHT, "org/Test-GGUF", "0" * 40, files[0], files[1],
                     "")


def _server(blobs: dict[str, bytes], requests: list[httpx.Request],
            ignore_range: bool = False) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        data = blobs[request.url.path.rsplit("/", 1)[1]]
        if (r := request.headers.get("Range")) and not ignore_range:
            start = int(r.split("=")[1].rstrip("-"))
            return httpx.Response(206, content=data[start:])
        return httpx.Response(200, content=data)

    return httpx.Client(transport=httpx.MockTransport(handler))


BLOBS = {"weights.gguf": b"w" * 5000 + b"x" * 5000, "mmproj.gguf": b"p" * 3000}


def test_download_verifies_and_resumes(tmp_path: Path) -> None:
    spec = _fake_spec(BLOBS)
    folder = tmp_path / spec.folder
    folder.mkdir()
    (folder / "weights.gguf.part").write_bytes(BLOBS["weights.gguf"][:4000])  # interrupted
    requests: list[httpx.Request] = []
    seen: list[tuple[int, int]] = []
    download.download_model(tmp_path, spec, lambda d, t: seen.append((d, t)), threading.Event(),
                            _server(BLOBS, requests))
    assert download.is_downloaded(tmp_path, spec)
    assert (folder / "weights.gguf").read_bytes() == BLOBS["weights.gguf"]
    assert requests[0].headers["Range"] == "bytes=4000-"
    assert seen[-1] == (spec.download_size, spec.download_size)
    assert not list(folder.glob("*.part"))


def test_download_restarts_when_range_ignored(tmp_path: Path) -> None:
    spec = _fake_spec(BLOBS)
    (tmp_path / spec.folder).mkdir()
    (tmp_path / spec.folder / "weights.gguf.part").write_bytes(b"w" * 100)
    download.download_model(tmp_path, spec, lambda d, t: None, threading.Event(),
                            _server(BLOBS, [], ignore_range=True))
    assert download.is_downloaded(tmp_path, spec)


def test_download_rejects_corrupt_file(tmp_path: Path) -> None:
    spec = _fake_spec(BLOBS)
    corrupt = dict(BLOBS, **{"mmproj.gguf": b"q" * 3000})
    with pytest.raises(download.ChecksumMismatch):
        download.download_model(tmp_path, spec, lambda d, t: None, threading.Event(),
                                _server(corrupt, []))
    assert not download.is_downloaded(tmp_path, spec)
    assert not (tmp_path / spec.folder / "mmproj.gguf.part").exists()
    assert (tmp_path / spec.folder / "weights.gguf").exists()  # the good file is kept


def test_download_cancel_and_delete(tmp_path: Path) -> None:
    spec = _fake_spec(BLOBS)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(download.DownloadCancelled):
        download.download_model(tmp_path, spec, lambda d, t: None, cancel, _server(BLOBS, []))
    download.delete_model(tmp_path, spec)
    assert not (tmp_path / spec.folder).exists()


def test_time_estimates() -> None:
    from fellowship_curator.llm.catalog import rough_estimate

    big_gpu = _hw(32, (Gpu("Vulkan0", "RTX", 24 * GIB, False),))
    low, high = rough_estimate(BY_ID["qwen3vl-8b"], big_gpu)
    assert low < 60 and high == low * 3
    cpu_low, _ = rough_estimate(BY_ID["qwen3vl-8b"], _hw(32))
    assert cpu_low > low * 5  # the processor is much slower than a graphics card
    assert LlmSettings().estimate(30) is None
    assert LlmSettings(seconds_per_event=0.5, image_seconds=2).estimate(30) == 17
