"""Per-OS locations for app data. Never resolve paths relative to the working directory."""

from pathlib import Path

from platformdirs import user_data_dir, user_documents_dir

from fellowship_curator import APP_NAME


def data_dir() -> Path:
    path = Path(user_data_dir(APP_NAME, appauthor=False))
    path.mkdir(parents=True, exist_ok=True)
    return path


def db_path() -> Path:
    return data_dir() / "curator.sqlite3"


def log_path() -> Path:
    path = data_dir() / "logs"
    path.mkdir(exist_ok=True)
    return path / "fellowship-curator.log"


def default_export_dir() -> Path:
    return Path(user_documents_dir())
