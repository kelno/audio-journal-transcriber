"""Lifecycle tests for the default continuous coordinator."""

import threading
from typing import TYPE_CHECKING, cast, override
from unittest.mock import Mock

import pytest

import transcriber.daemon as daemon_module
from transcriber.actions.http_api import ActionHttpServer
from transcriber.config import ReportConfig, TranscribeConfig
from transcriber.daemon import TranscriptionDaemon
from transcriber.files.file_watcher import FileWatcher
from transcriber.job_report import JobReporter

if TYPE_CHECKING:
    from transcriber.audio_transcriber import AudioTranscriber


def test_continuous_mode_owns_initial_update_and_watcher_lifecycle(
    fake_config: TranscribeConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default coordinator starts infrastructure before its first update."""
    raw_transcriber = Mock()
    transcriber = cast("AudioTranscriber", raw_transcriber)
    raw_server = Mock(spec=ActionHttpServer)
    server_factory = Mock(return_value=raw_server)
    monkeypatch.setattr(daemon_module, "ActionHttpServer", server_factory)
    daemon = TranscriptionDaemon(transcriber, fake_config)

    raw_watcher = Mock(spec=FileWatcher)
    daemon.watcher = cast("FileWatcher", raw_watcher)

    def run_initial_update() -> list[object]:
        raw_server.start.assert_called_once_with()
        raw_watcher.start.assert_called_once_with()
        daemon.stop()
        return []

    raw_transcriber.run.side_effect = run_initial_update

    daemon.run()

    raw_transcriber.run.assert_called_once_with()
    raw_watcher.stop.assert_called_once_with()
    raw_server.stop.assert_called_once_with()


def test_each_run_is_handed_to_the_job_reporter(fake_config: TranscribeConfig) -> None:
    """With reports on, every run's unfinished and unreadable bundles go to the reporter, and only the first are retried."""
    fake_config.report = ReportConfig(url="https://example.org/job-report", token="a-token")  # noqa: S106 - a test value
    raw_transcriber = Mock()
    unfinished = [object()]
    raw_transcriber.run.return_value = unfinished
    unreadable = raw_transcriber.unreadable_bundles = [object()]
    daemon = TranscriptionDaemon(cast("AudioTranscriber", raw_transcriber), fake_config)
    raw_reporter = Mock(spec=JobReporter)
    daemon.job_reporter = cast("JobReporter", raw_reporter)

    daemon._process("test run")  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001

    raw_reporter.after_run.assert_called_once()
    assert raw_reporter.after_run.call_args.args[0] is unfinished
    assert raw_reporter.after_run.call_args.args[2] is unreadable
    assert daemon.state.unprocessed is unfinished


def test_reports_stay_off_without_a_url(fake_config: TranscribeConfig) -> None:
    """The default sends nothing anywhere."""
    daemon = TranscriptionDaemon(cast("AudioTranscriber", Mock()), fake_config)
    assert daemon.job_reporter is None


class _WorkArrivesAsTheWaitEnds(threading.Event):
    """An event set by another thread right after a wait gave up."""

    @override
    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        self.set()
        return False


def test_work_arriving_as_the_wait_times_out_is_not_lost(fake_config: TranscribeConfig) -> None:
    """An HTTP request accepted at that moment would otherwise wait for the hourly run."""
    daemon = TranscriptionDaemon(cast("AudioTranscriber", Mock()), fake_config)
    daemon.work_event = _WorkArrivesAsTheWaitEnds()

    assert not daemon._wait_for_work()  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001

    assert daemon._wait_for_work()  # pyright: ignore[reportPrivateUsage]  # noqa: SLF001
