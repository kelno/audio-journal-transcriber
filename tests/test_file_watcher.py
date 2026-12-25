"""Tests for the input folder's watcher, on real files and real filesystem events."""

import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from transcriber.files.file_watcher import FileWatcher

STABLE_DELAY = 0.05
# Long enough for an event to go through the observer's thread and the quiet period
EVENT_TIMEOUT = 2.0
# How long to watch for a notification that must not come
SILENCE = 0.5


@pytest.fixture
def leftover(tmp_path: Path) -> Path:
    """A recording that was in the input folder before the watcher started."""
    path = tmp_path / "leftover.m4a"
    _ = path.write_bytes(b"not decodable")
    return path


@pytest.fixture
def notified(tmp_path: Path, leftover: Path) -> Iterator[threading.Event]:
    """Watch the folder; the event is set when the watcher reports activity."""
    assert leftover.exists()
    event = threading.Event()
    watcher = FileWatcher(tmp_path, lambda _path: event.set(), stable_delay=STABLE_DELAY)
    watcher.start()
    yield event
    watcher.stop()


def test_reading_a_file_is_not_activity(leftover: Path, notified: threading.Event) -> None:
    """Each run reads the recordings left in the input folder, so a read that counted as new work would start runs without end."""
    _ = leftover.read_bytes()

    assert not notified.wait(SILENCE)


def test_a_new_file_is_activity(tmp_path: Path, notified: threading.Event) -> None:
    """A recording written into the folder wakes the daemon."""
    _ = (tmp_path / "new.m4a").write_bytes(b"audio")

    assert notified.wait(EVENT_TIMEOUT)


def test_a_file_renamed_into_place_is_activity(tmp_path: Path, notified: threading.Event) -> None:
    """Syncthing writes a temporary file, then renames it to the recording's name."""
    temporary = tmp_path / ".syncthing.synced.m4a.tmp"
    _ = temporary.write_bytes(b"audio")
    assert notified.wait(EVENT_TIMEOUT)
    notified.clear()

    _ = temporary.rename(tmp_path / "synced.m4a")

    assert notified.wait(EVENT_TIMEOUT)
