# Fellowship Curator

Application for managing/sourcing events for the Fellowship of the Sidequests calendar.

A cross-platform desktop app (Windows, macOS, Linux) that collects events from modular
scraper integrations, queues them for manual review, and exports accepted events as a
Google Calendar-importable `.ics` file.

## Development

Requires Python 3.14.

```bash
py -3.14 -m venv .venv          # macOS/Linux: python3.14 -m venv .venv
.venv/Scripts/activate          # macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
python -m fellowship_curator    # run the app
pytest                          # tests
ruff check . && mypy            # lint + types
```

Data lives in the per-OS user data directory (e.g. `%LOCALAPPDATA%\Fellowship Curator`
on Windows) as a single SQLite file.

## How it works

1. **Integrations** tab: enable integrations and press **Run selected**. Nothing ever runs
   on a schedule. Each integration has a cooldown (`min_interval`, default 3 days) and the
   app asks for confirmation before running one early.
2. **Review Queue**: every new or changed event lands here. Accept with `A`, reject with `R`.
   A changed event is marked *Updated* and shows a field-by-field diff. Content you rejected
   never comes back unless the source changes it again.
   - **Grouped** layout (default): *Updated* and *New* folders, and an event listed on several
     dates collapses into one row you can expand. Selecting a folder or a multi-date row and
     pressing `A`/`R` acts on everything inside it that the filters show; 10 or more events at
     once asks for confirmation. **Table** layout shows one flat row per event.
   - Filter bar: search (`Ctrl+F`, every word must match title, location, cost or source),
     source, New/Updated, date window and *Free only*. Click headers to sort; right-click a
     header to show or hide columns. Layout and hidden columns are remembered.
3. **Accepted**: press **Export .ics**. "Pending changes only" (the default) writes only
   events that are new or changed since the last export, and "All accepted" writes everything.
   Import the file in Google Calendar under *Settings → Import & export*.

### Updating events already in Google Calendar

Each event has a permanent `UID` derived from its integration id and its id at the source.
When you accept a change to an event that was already exported, its `SEQUENCE` is bumped.
If you import the new file into **the same calendar**, Google should update the existing
event instead of adding a duplicate.

Caveats:
- Importing into a different calendar always creates copies.
- If you delete an imported event in Google, Google may refuse to re-import its UID.

## Writing an integration

Add a module or package under `src/fellowship_curator/integrations/` (discovered
automatically), or ship it as a separate package that registers an entry point in the
`fellowship_curator.integrations` group.

```python
class CityParks(Integration):
    id = "city_parks"                    # stable forever: part of every event's UID
    display_name = "City Parks & Rec"
    min_interval = timedelta(days=3)

    def fetch(self, ctx: RunContext) -> Iterator[ScrapedEvent]:
        html = ctx.http.get_text("https://example.org/events")
        for node in HTMLParser(html).css(".event"):
            ctx.check_cancelled()
            yield ScrapedEvent(external_id=..., title=..., start=..., ...)
```

- Always use `ctx.http`. It identifies the app, waits 2–5 s between requests, honours
  `robots.txt`, and retries once.
- `external_id` must be stable for the same real-world event (a source id or a canonical
  URL). If it changes, the event looks like a new one.
- Datetimes must be timezone-aware (`ZoneInfo`). A bare `date` means an all-day event.
- `integrations/helpers.py` has `parse_cost`, `parse_when`, and `clean_text`.
- See `integrations/sample/` for a complete example. Run the app with
  `FELLOWSHIP_SAMPLE_VARIANT=2` to simulate the source changing.

## Packaging and releases (Windows)

The version lives in one place: `__version__` in `src/fellowship_curator/__init__.py`.

**Build the installer locally** (needs Inno Setup 6: `winget install JRSoftware.InnoSetup`):

```bash
powershell -ExecutionPolicy Bypass -File packaging\build.ps1
```

This builds the PyInstaller bundle, smoke-tests it, and writes
`dist\FellowshipCurator-Setup-<version>.exe`. The installer installs per user (no admin
prompt) into `%LOCALAPPDATA%\Programs\Fellowship Curator`, adds a Start menu entry and an
uninstaller, and upgrades in place. User data in `%LOCALAPPDATA%\Fellowship Curator` is never
touched by installs, upgrades or uninstalls.

**Release through CI:** bump `__version__`, commit, then push a matching tag:

```bash
git tag v0.1.1
git push origin v0.1.1
```

CI runs the tests, refuses a tag that doesn't match `__version__`, builds the installer and
attaches it to a GitHub Release. The repo is private, so share the installer file directly
(Drive/OneDrive) with anyone who doesn't have repo access.

- The installer is unsigned: Windows SmartScreen shows "Windows protected your PC". Click
  **More info → Run anyway**.
- Release builds hide the developer-only *Sample* integration. Set
  `FELLOWSHIP_SHOW_DEV_INTEGRATIONS=1` to show it.
- To change the icon, replace `src/fellowship_curator/resources/icon.png` and run
  `python packaging/make_icon.py` to regenerate `packaging/icon.ico`.
- CI tests on Windows only, to stay within the free GitHub Actions minutes. Add
  `ubuntu-latest` / `macos-latest` to the matrix in `.github/workflows/ci.yml` when needed.
