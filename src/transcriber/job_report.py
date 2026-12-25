"""Report each processing run to a job reports endpoint.

The daemon retries a failing bundle every hour without end, which keeps a recording stuck for
days invisible to whoever reads the store. A job report gives an outside watcher, such as a
service that warns its owner, the state after each run. A run counts as failed only when a
recording has been waiting longer than `warn_after_days`, because the services the transcriber
depends on may be away for a while (a PC switched off) without anything being wrong.

Reports are sent when the daemon starts, when the status changes, and otherwise at most once per
`interval_hours`, so a watcher that warns on each failed report warns about once per interval.
"""

import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from operator import itemgetter
from zoneinfo import ZoneInfo

import requests

from transcriber.config import ReportConfig
from transcriber.logger import logger
from transcriber.transcribe_bundle import UnreadableBundle
from transcriber.transcribe_bundle_job import UnfinishedBundle

# The report's exit status, in the convention of a scheduled job's exit code
EXIT_OK = 0
EXIT_RECORDINGS_STUCK = 1

# How many stuck recordings the summary names, so it stays one readable line
MAX_NAMED_RECORDINGS = 5

REQUEST_TIMEOUT_SECONDS = 30

# What a report holds: texts, numbers and the advice's lines
type ReportPayload = dict[str, str | int | list[str]]
type ReportSender = Callable[[str, str, ReportPayload], None]


@dataclass(frozen=True)
class JobReport:
    """The outcome of one run, as the report gives it."""

    exit_status: int
    summary: str


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _format_days(days: float) -> str:
    return f"{days:g} day{'' if days == 1 else 's'}"


def build_report(
    unfinished: Sequence[UnfinishedBundle],
    now: datetime,
    warn_after_days: float,
    unreadable: Sequence[UnreadableBundle] = (),
) -> JobReport:
    """Say whether any recording has waited too long, naming the oldest ones and why.

    A recording's wait is counted from its recording date, so it needs no stored state and a
    restart doesn't reset it. One without a date counts as waiting too long, since nobody would
    hear of it otherwise. Only dates, job names and error kinds appear, never titles.

    Args:
        unfinished: The bundles the run left with work.
        now: The current time, timezone-aware.
        warn_after_days: How long a recording may wait before the run counts as failed.
        unreadable: The stored folders the run couldn't load.

    """
    warn_after = timedelta(days=warn_after_days)
    limit = _format_days(warn_after_days)

    def aware(date: datetime) -> datetime:
        return date if date.tzinfo is not None else date.replace(tzinfo=now.tzinfo)

    undated = [f"no date, {entry.reason}" for entry in unreadable if entry.recorded_at is None]
    dated = [(aware(entry.bundle.get_bundle_date()), entry.reason) for entry in unfinished]
    dated += [(aware(entry.recorded_at), entry.reason) for entry in unreadable if entry.recorded_at is not None]
    dated.sort(key=itemgetter(0))
    overdue = [f"{date:%Y-%m-%d %H:%M}, {reason}" for date, reason in dated if now - date > warn_after]
    recent_count = len(dated) - len(overdue)
    overdue += undated

    if not overdue:
        if recent_count == 0:
            return JobReport(EXIT_OK, "All recordings processed.")
        return JobReport(
            EXIT_OK,
            f"{_plural(recent_count, 'recording')} unfinished for less than {limit}, retried every hour.",
        )

    parts = [f"{_plural(len(overdue), 'recording')} unfinished for more than {limit}: {'; '.join(overdue[:MAX_NAMED_RECORDINGS])}"]
    if len(overdue) > MAX_NAMED_RECORDINGS:
        parts.append(f"and {len(overdue) - MAX_NAMED_RECORDINGS} more")
    summary = "; ".join(parts) + "."
    if recent_count:
        summary += f" {_plural(recent_count, 'more recording')} unfinished for less than {limit}."
    return JobReport(EXIT_RECORDINGS_STUCK, summary)


def post_report(url: str, token: str, payload: ReportPayload) -> None:
    """Send a report as JSON with the token as a bearer token.

    Raises:
        requests.RequestException: When the endpoint can't be reached or refuses the report.

    """
    response = requests.post(
        url,
        json=payload,
        headers={"Authorization": f"Bearer {token}"},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()


class JobReporter:
    """Sends a report after the daemon's runs, when one is due."""

    def __init__(
        self,
        config: ReportConfig,
        timezone: ZoneInfo,
        *,
        send: ReportSender = post_report,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Prepare a reporter for an enabled report configuration.

        Args:
            config: The report settings; its url must be set.
            timezone: The timezone of naive recording dates and of the report's times.
            send: How a report is sent, replaced in tests.
            clock: Monotonic seconds, to space reports by the configured interval.

        Raises:
            ValueError: When the report isn't enabled.

        """
        if not config.url or not config.token:
            msg = "A job reporter needs a report url and token"
            raise ValueError(msg)
        self._url: str = config.url
        self._token: str = config.token
        self._config: ReportConfig = config
        self._timezone: ZoneInfo = timezone
        self._send: ReportSender = send
        self._clock: Callable[[], float] = clock
        self._last_sent_at: float | None = None
        self._last_status: int | None = None

    def _is_due(self, report: JobReport) -> bool:
        if self._last_sent_at is None or report.exit_status != self._last_status:
            return True
        return self._clock() - self._last_sent_at >= self._config.interval_hours * 3600

    def _payload(self, report: JobReport, started_at: datetime) -> ReportPayload:
        payload: ReportPayload = {
            "job": self._config.job,
            "exit_status": report.exit_status,
            "summary": report.summary,
            "log": self._config.log,
            # The watcher warns when no report came for this long. A week of silence is the same
            # tolerance as a week-old recording, and reports come at least once per interval.
            "max_gap_hours": max(1, math.ceil(self._config.warn_after_days * 24)),
            "started_at": started_at.isoformat(timespec="seconds"),
            "host": self._config.host,
        }
        if self._config.advice:
            payload["advice"] = list(self._config.advice)
        return payload

    def after_run(
        self,
        unfinished: Sequence[UnfinishedBundle],
        started_at: datetime,
        unreadable: Sequence[UnreadableBundle] = (),
    ) -> None:
        """Report the run if a report is due; a report that can't be sent is logged and retried after the next run."""
        report = build_report(unfinished, datetime.now(tz=self._timezone), self._config.warn_after_days, unreadable)
        if not self._is_due(report):
            logger.debug(f"Job report not due yet (exit {report.exit_status})")
            return

        try:
            self._send(self._url, self._token, self._payload(report, started_at))
        except requests.RequestException as error:
            logger.error(f"Job report not sent, retried after the next run: {error}")
            return

        self._last_sent_at = self._clock()
        self._last_status = report.exit_status
        logger.info(f"Job report sent: exit {report.exit_status}: {report.summary}")
