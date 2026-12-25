import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from transcriber.actions.http_api import ActionHttpServer
from transcriber.audio_transcriber import AudioTranscriber
from transcriber.config import HttpConfig, TranscribeConfig
from transcriber.files.file_watcher import FileWatcher
from transcriber.job_report import JobReporter
from transcriber.logger import logger
from transcriber.retry_manager import RetryManager
from transcriber.transcribe_bundle_job import UnfinishedBundle

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

# Maximum time allowed between processing attempts.
#
# This guarantees periodic processing even when no filesystem activity is
# detected.
MAX_PROCESSING_INTERVAL = 3600.0

# Maximum delay between retries of failed processing attempts.
#
# Retries use increasing delays up to this limit to avoid continuously
# retrying bundles that cannot currently succeed.
MAX_RETRY_DELAY = 3600.0


@dataclass
class DaemonState:
    """
    Runtime state maintained by the daemon loop.

    State changes are performed by a single thread, so synchronization is not
    required for these fields.
    """

    unprocessed: list[UnfinishedBundle]
    retry_manager: RetryManager
    next_hourly_run: float


class TranscriptionDaemon:
    """Coordinates filesystem watching and transcription scheduling.

    Processing can be triggered by:
    - Filesystem activity
    - HTTP action submission
    - Retry deadlines after failed processing
    - Hourly fallback deadlines

    File watching and processing are separated:
    - The watcher only reports activity
    - The daemon loop owns processing and state updates.
    """

    def __init__(
        self,
        transcriber: AudioTranscriber,
        config: TranscribeConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Initialize the transcription daemon.

        Args:
            transcriber: Transcriber instance used to process pending bundles.
            config: Daemon configuration, including the input directory to watch.
            clock:
                Function returning the current monotonic time in seconds.
                Injected mainly to make scheduling behavior deterministic in
                tests. Defaults to time.monotonic.
                Using monotonic time makes this independent from wall-clock
                changes such as NTP corrections or manual clock adjustments.

        """
        self.transcriber: AudioTranscriber = transcriber
        self.clock: Callable[[], float] = clock

        self.state: DaemonState = DaemonState(
            unprocessed=[],
            retry_manager=RetryManager(
                initial_delay=1.0,
                max_delay=MAX_RETRY_DELAY,
            ),
            next_hourly_run=clock() + MAX_PROCESSING_INTERVAL,
        )

        # Signals that filesystem or HTTP activity has occurred.
        #
        # The event is only used for communication between threads. Processing
        # itself remains in the daemon loop so that state updates happen in a
        # single execution context.
        self.work_event: threading.Event = threading.Event()

        # Used to interrupt the waiting loop during shutdown.
        self.stop_event: threading.Event = threading.Event()

        self.watcher: FileWatcher = FileWatcher(
            config.general.input_dir,
            self._on_files_changed,
            stable_delay=5.0,
        )
        self.http_config: HttpConfig = config.http
        self.http_server: ActionHttpServer | None = None
        self.job_reporter: JobReporter | None = (
            JobReporter(config.report, config.general.timezone) if config.report.enabled else None
        )
        self.timezone: ZoneInfo = config.general.timezone

    def run(self) -> None:
        """Start the daemon lifecycle.

        The method blocks until stop() is called or the process is interrupted.
        """
        logger.info("Starting continuous mode")

        watcher_started = False
        try:
            if self.http_config.enabled:
                self.http_server = ActionHttpServer(
                    host=self.http_config.host,
                    port=self.http_config.port,
                    service=self.transcriber.action_runtime.service,
                    on_submission=self._on_http_submission,
                )
                self.http_server.start()

            self.watcher.start()
            watcher_started = True
            self._process("Running initial processing")

            while not self.stop_event.is_set():
                work_triggered: bool = self._wait_for_work()

                if self.stop_event.is_set():
                    break

                self._process_if_needed(work_triggered)

        finally:
            logger.info("Stopping continuous mode...")
            if watcher_started:
                self.watcher.stop()
            if self.http_server is not None:
                self.http_server.stop()

    def stop(self) -> None:
        """Request daemon shutdown."""
        self.stop_event.set()

        # Wake the wait loop immediately if it is currently blocked.
        self.work_event.set()

    def _on_files_changed(self, _file_path: Path) -> None:
        """
        Receive filesystem notifications from FileWatcher.

        The callback only signals that work may be available. Processing is
        performed by the daemon loop.
        """
        self.work_event.set()

    def _on_http_submission(self) -> None:
        """Wake the single execution loop after durable HTTP submission."""
        self.work_event.set()

    def _wait_for_work(self) -> bool:
        """Wait until filesystem activity occurs or a scheduled deadline expires.

        Returns:
            Whether new work triggered the wake-up.

        """
        triggered: bool = self.work_event.wait(
            timeout=self._seconds_until_next_run(),
        )
        if triggered:
            # Work signalled just after a timed-out wait stays set for the next
            # wait: clearing it here would leave it to the hourly run.
            self.work_event.clear()

        return triggered

    def _process_if_needed(self, work_triggered: bool) -> None:
        """Decide whether processing should happen.

        New filesystem or HTTP work takes priority. Retry and hourly processing
        happen when their respective deadlines are reached.
        """
        now: float = self.clock()

        if work_triggered:
            self._process("New work detected")

        elif self.state.unprocessed:
            self._process(f"Retrying {len(self.state.unprocessed)} failed bundles...")

        elif now >= self.state.next_hourly_run:
            self._process("Running hourly fallback processing...")

    def _process(self, reason: str) -> None:
        """Execute transcription and update scheduling state.

        This is the only location where transcription is executed.
        """
        logger.info(reason)

        started_at = datetime.now(tz=self.timezone)
        self.state.unprocessed = self.transcriber.run()
        if self.job_reporter is not None:
            self.job_reporter.after_run(self.state.unprocessed, started_at, self.transcriber.unreadable_bundles)

        # The fallback interval is measured from the end of processing.
        self.state.next_hourly_run = self.clock() + MAX_PROCESSING_INTERVAL

        if self.state.unprocessed:
            self.state.retry_manager.increase_delay()

            logger.info(
                "Retrying in %.1fs",
                self.state.retry_manager.get_current_delay(),
            )

        else:
            self.state.retry_manager.reset_delay()

    def _seconds_until_next_run(self) -> float:
        """Calculate how long the daemon can wait before the next scheduled run.

        The daemon wakes at whichever deadline comes first:
        - retry delay
        - hourly fallback deadline

        Filesystem activity can interrupt this wait immediately.
        """
        now: float = self.clock()

        retry_delay: float = self.state.retry_manager.get_current_delay()
        hourly_delay: float = max(
            0.0,
            self.state.next_hourly_run - now,
        )

        return min(
            retry_delay,
            hourly_delay,
        )
