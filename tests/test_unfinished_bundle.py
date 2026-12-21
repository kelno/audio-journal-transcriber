"""Tests for how a run says why it left a bundle unfinished."""

from dataclasses import dataclass
from typing import override

import pytest

from transcriber.actions.action_request import ActionEffects
from transcriber.ai_manager import AIManager
from transcriber.audio_transcriber import AudioTranscriber
from transcriber.config import TranscribeConfig
from transcriber.transcribe_bundle import BundleCache, TranscribeBundle
from transcriber.transcribe_bundle_job import SummaryJob, TranscribeBundleJob, UnfinishedBundle, describe_error

JOURNAL_TEXT = "what I said this morning"


class ServiceError(Exception):
    """An error carrying an HTTP status, as the OpenAI client's errors do."""

    def __init__(self, message: str, status_code: int) -> None:
        """Keep the status beside the message."""
        super().__init__(message)
        self.status_code: int = status_code


@dataclass
class FailingJob(TranscribeBundleJob):
    """A job whose error message quotes journal text."""

    @override
    def run(self, ai_manager: AIManager, config: TranscribeConfig, bundle_cache: BundleCache) -> ActionEffects | None:
        msg = f"The model answered: {JOURNAL_TEXT}"
        raise ServiceError(msg, status_code=401)


def test_describe_error_names_the_kind_and_status_only() -> None:
    """An error's message stays out of its description, since it may quote the journal."""
    assert describe_error(ServiceError(JOURNAL_TEXT, status_code=401)) == "ServiceError (HTTP 401)"
    assert describe_error(ValueError(JOURNAL_TEXT)) == "ValueError"


def test_failed_job_leaves_its_bundle_unfinished_with_a_safe_reason(
    generic_bundle: TranscribeBundle,
    fake_transcriber: AudioTranscriber,
) -> None:
    """The reason names the failed job and the error's kind, without its message."""
    failing = FailingJob(generic_bundle, dry_run=False)
    later = SummaryJob(generic_bundle, dry_run=False)

    unfinished = fake_transcriber.process_jobs([[failing, later]], {generic_bundle.bundle_id: generic_bundle})

    assert len(unfinished) == 1
    assert unfinished[0].bundle is generic_bundle
    assert unfinished[0].jobs == [failing, later]
    assert unfinished[0].reason == "FailingJob failed: ServiceError (HTTP 401)"
    assert JOURNAL_TEXT not in unfinished[0].reason


def test_unfinished_bundle_needs_a_job() -> None:
    """Without jobs there is no bundle to name."""
    with pytest.raises(ValueError, match="at least one"):
        UnfinishedBundle(jobs=[], reason="whatever")

