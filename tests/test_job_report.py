"""Tests for the daemon's job reports."""

import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import requests

from tests.bundle_fixtures import TranscribeBundleFactory
from transcriber.config import ReportConfig, TranscribeConfig
from transcriber.job_report import EXIT_OK, EXIT_RECORDINGS_STUCK, JobReporter, ReportPayload, build_report
from transcriber.transcribe_bundle import UnreadableBundle
from transcriber.transcribe_bundle_job import SummaryJob, UnfinishedBundle

TZ = ZoneInfo("UTC")
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=TZ)
REASON = "GatherCommandsJob failed: AuthenticationError (HTTP 401)"
URL = "https://example.org/job-report"
TOKEN = "a-token"  # noqa: S105 - a test value

# Makes an unfinished bundle recorded some days before NOW, with a title
type MakeUnfinished = Callable[..., UnfinishedBundle]


@pytest.fixture
def unfinished_recorded(transcribe_bundle_factory: TranscribeBundleFactory) -> MakeUnfinished:
    """Make an unfinished bundle recorded a given number of days before NOW."""

    def make(days_ago: float, title: str = "Secret title") -> UnfinishedBundle:
        recorded = NOW - timedelta(days=days_ago)
        bundle = transcribe_bundle_factory(
            bundle_name=f"{recorded:%Y-%m-%d %H.%M} {title}",
            audio_filename=f"{recorded:%Y-%m-%d %H.%M.%S}.ogg",
            bundle_date=recorded,
        )
        return UnfinishedBundle(jobs=[SummaryJob(bundle, dry_run=False)], reason=REASON)

    return make


class TestBuildReport:
    """What a report says about a run's unfinished bundles."""

    def test_nothing_unfinished_is_ok(self) -> None:
        """A run that finished everything says so."""
        report = build_report([], NOW, 7)
        assert report.exit_status == EXIT_OK
        assert report.summary == "All recordings processed."

    def test_recent_recordings_are_not_a_failure(self, unfinished_recorded: MakeUnfinished) -> None:
        """A recording waiting less than the limit may only be waiting for a service to come back."""
        report = build_report([unfinished_recorded(1), unfinished_recorded(6.9)], NOW, 7)
        assert report.exit_status == EXIT_OK
        assert report.summary == "2 recordings unfinished for less than 7 days, retried every hour."

    def test_overdue_recording_fails_with_date_and_reason(self, unfinished_recorded: MakeUnfinished) -> None:
        """Overdue recordings are named oldest first, and the recent ones counted."""
        report = build_report([unfinished_recorded(1), unfinished_recorded(15), unfinished_recorded(8)], NOW, 7)
        assert report.exit_status == EXIT_RECORDINGS_STUCK
        assert report.summary == (
            f"2 recordings unfinished for more than 7 days: 2026-12-06 12:00, {REASON}; 2026-12-13 12:00, {REASON}."
            " 1 more recording unfinished for less than 7 days."
        )

    def test_titles_stay_out_of_the_summary(self, unfinished_recorded: MakeUnfinished) -> None:
        """Titles are journal content, and the report may travel through outside services."""
        report = build_report([unfinished_recorded(10, title="Mon secret")], NOW, 7)
        assert "Mon secret" not in report.summary

    def test_long_lists_are_cut(self, unfinished_recorded: MakeUnfinished) -> None:
        """The summary stays one readable line."""
        report = build_report([unfinished_recorded(10 + day) for day in range(7)], NOW, 7)
        assert report.summary.count(REASON) == 5
        assert "; and 2 more." in report.summary


class TestUnreadableBundlesInReport:
    """Folders the run couldn't load, which no job will ever finish."""

    @staticmethod
    def _unreadable(days_ago: float | None) -> UnreadableBundle:
        recorded_at = None if days_ago is None else NOW - timedelta(days=days_ago)
        return UnreadableBundle(Path("/store/2026 Secret title"), recorded_at, "unreadable folder: InvalidBundleException")

    def test_old_one_fails_the_run(self) -> None:
        """Otherwise the report says that everything is processed."""
        report = build_report([], NOW, 7, [self._unreadable(8)])
        assert report.exit_status == EXIT_RECORDINGS_STUCK
        assert report.summary == (
            "1 recording unfinished for more than 7 days: 2026-12-13 12:00, unreadable folder: InvalidBundleException."
        )

    def test_recent_one_is_counted(self) -> None:
        """A sync tool may still be bringing its files."""
        report = build_report([], NOW, 7, [self._unreadable(1)])
        assert report.exit_status == EXIT_OK
        assert report.summary == "1 recording unfinished for less than 7 days, retried every hour."

    def test_undated_one_fails_the_run(self) -> None:
        """Nothing says how long it has waited, and nobody would hear of it otherwise."""
        report = build_report([], NOW, 7, [self._unreadable(None)])
        assert report.exit_status == EXIT_RECORDINGS_STUCK
        assert "no date, unreadable folder" in report.summary
        assert "Secret title" not in report.summary

    def test_listed_with_the_unfinished_ones_by_date(self, unfinished_recorded: MakeUnfinished) -> None:
        """The oldest come first, whatever the reason."""
        report = build_report([unfinished_recorded(9)], NOW, 7, [self._unreadable(8), self._unreadable(10)])
        dates = [part.split(",")[0][-16:] for part in report.summary.split("; ")]
        assert dates == ["2026-12-11 12:00", "2026-12-12 12:00", "2026-12-13 12:00"]


class RecordingSender:
    """Stands in for the HTTP post, keeping what was sent."""

    def __init__(self) -> None:
        """Start with nothing sent and no failure."""
        self.sent: list[ReportPayload] = []
        self.fail_with: Exception | None = None

    def __call__(self, url: str, token: str, payload: ReportPayload) -> None:
        """Keep the payload, or raise the failure set."""
        assert url == URL
        assert token == TOKEN
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.append(payload)


class FakeClock:
    """A monotonic clock moved by hand."""

    def __init__(self) -> None:
        """Start at an arbitrary time."""
        self.now: float = 1000.0

    def __call__(self) -> float:
        """Return the current time."""
        return self.now


def make_reporter(**config: object) -> tuple[JobReporter, RecordingSender, FakeClock]:
    """Make a reporter with a recording sender and a hand-moved clock."""
    sender = RecordingSender()
    clock = FakeClock()
    report_config = ReportConfig.model_validate({"url": URL, "token": TOKEN, "host": "omique", **config})
    return JobReporter(report_config, TZ, send=sender, clock=clock), sender, clock


class TestJobReporter:
    """When reports are sent, and what they carry."""

    def test_first_run_reports_with_everything_the_endpoint_needs(self) -> None:
        """The first run after a start always reports."""
        reporter, sender, _ = make_reporter(log="journalctl -u audio_transcriber", advice=["Check the text API key"])
        reporter.after_run([], NOW)
        assert sender.sent == [
            {
                "job": "audio transcriber",
                "exit_status": EXIT_OK,
                "summary": "All recordings processed.",
                "log": "journalctl -u audio_transcriber",
                "max_gap_hours": 168,
                "started_at": "2026-12-21T12:00:00+00:00",
                "host": "omique",
                "advice": ["Check the text API key"],
            },
        ]

    def test_no_advice_sends_no_advice_field(self) -> None:
        """The endpoint then gives its own advice."""
        reporter, sender, _ = make_reporter()
        reporter.after_run([], NOW)
        assert "advice" not in sender.sent[0]

    def test_same_status_waits_for_the_interval(self) -> None:
        """A watcher warns at each failed report, so reports are spaced while nothing changes."""
        reporter, sender, clock = make_reporter(interval_hours=24)
        reporter.after_run([], NOW)
        clock.now += 23 * 3600
        reporter.after_run([], NOW)
        assert len(sender.sent) == 1
        clock.now += 3600
        reporter.after_run([], NOW)
        assert len(sender.sent) == 2

    def test_status_change_reports_at_once(self, unfinished_recorded: MakeUnfinished) -> None:
        """A recording becoming overdue, or a fix, is reported without waiting."""
        reporter, sender, clock = make_reporter()
        reporter.after_run([], NOW)
        clock.now += 60
        reporter.after_run([unfinished_recorded(30)], NOW)
        assert [payload["exit_status"] for payload in sender.sent] == [EXIT_OK, EXIT_RECORDINGS_STUCK]

    def test_unreadable_bundles_reach_the_report(self) -> None:
        """The daemon hands them over beside the unfinished ones."""
        reporter, sender, _ = make_reporter()
        reporter.after_run([], NOW, [UnreadableBundle(Path("/store/x"), None, "unreadable folder: InvalidBundleException")])
        assert sender.sent[0]["exit_status"] == EXIT_RECORDINGS_STUCK

    def test_failed_send_is_logged_and_retried_next_run(self, caplog: pytest.LogCaptureFixture) -> None:
        """An unreachable endpoint never stops the daemon, and the report goes out once it is back."""
        reporter, sender, clock = make_reporter()
        sender.fail_with = requests.ConnectionError("unreachable")
        with caplog.at_level(logging.ERROR, logger="transcriber"):
            reporter.after_run([], NOW)
        assert "Job report not sent" in caplog.text
        assert TOKEN not in caplog.text
        sender.fail_with = None
        clock.now += 60
        reporter.after_run([], NOW)
        assert len(sender.sent) == 1


class TestReportConfig:
    """The report settings."""

    def test_reports_are_off_by_default(self, fake_config: TranscribeConfig) -> None:
        """Nothing is sent anywhere unless a deployment asks for it."""
        assert not fake_config.report.enabled

    def test_url_needs_a_token(self) -> None:
        """The endpoint would refuse every report without one."""
        with pytest.raises(ValueError, match=r"report\.token"):
            _ = ReportConfig(url=URL)

    def test_token_stays_out_of_its_string(self) -> None:
        """The settings are logged at start."""
        assert TOKEN not in str(ReportConfig(url=URL, token=TOKEN))

    def test_advice_comes_from_the_environment_as_json(
        self,
        monkeypatch: pytest.MonkeyPatch,
        fake_config: TranscribeConfig,
    ) -> None:
        """A deployment sets every setting through environment variables."""
        monkeypatch.setenv("TRANSCRIBER_REPORT__URL", URL)
        monkeypatch.setenv("TRANSCRIBER_REPORT__TOKEN", TOKEN)
        monkeypatch.setenv("TRANSCRIBER_REPORT__ADVICE", json.dumps(["First", "Second"]))
        config = TranscribeConfig(general=fake_config.general, text=fake_config.text, audio=fake_config.audio)
        assert config.report.enabled
        assert config.report.advice == ["First", "Second"]
