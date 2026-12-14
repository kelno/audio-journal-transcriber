"""Tests that the journal's text is logged only at TRACE, below DEBUG."""

import argparse
import logging

import pytest

from transcriber.ai_manager import RealAIManager
from transcriber.cli import get_log_level
from transcriber.config import TranscribeConfig
from transcriber.logger import TRACE, get_logger

from .fake_clients import FakeAudioClient, FakeChatClient

SUMMARY = "# Summary\nA private journal sentence"


def summarize(config: TranscribeConfig) -> None:
    """Generate a summary through the real AI manager, with a fake chat client."""
    ai_manager = RealAIManager(
        audio_client=FakeAudioClient(),
        chat_client=FakeChatClient(response=SUMMARY),
        config=config,
    )
    ai_manager.get_ai_summary("transcript text here")


def test_debug_logs_hold_no_journal_text(fake_config: TranscribeConfig, caplog: pytest.LogCaptureFixture) -> None:
    """At DEBUG, the summary step is logged without its text."""
    caplog.set_level(logging.DEBUG, logger=get_logger().name)

    summarize(fake_config)

    assert "get_ai_summary succeeded" in caplog.text
    assert "A private journal sentence" not in caplog.text


def test_trace_logs_hold_the_journal_text(fake_config: TranscribeConfig, caplog: pytest.LogCaptureFixture) -> None:
    """At TRACE, the summary's excerpt is logged too."""
    caplog.set_level(TRACE, logger=get_logger().name)

    summarize(fake_config)

    assert "A private journal sentence" in caplog.text


@pytest.mark.parametrize(
    ("trace", "debug", "expected"),
    [(True, False, TRACE), (True, True, TRACE), (False, True, logging.DEBUG), (False, False, logging.INFO)],
)
def test_get_log_level(trace: bool, debug: bool, expected: int) -> None:
    """--trace wins over --debug, and INFO is the default."""
    assert get_log_level(argparse.Namespace(trace=trace, debug=debug)) == expected
