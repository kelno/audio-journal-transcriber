"""Tests that the journal's text is logged only at TRACE, below DEBUG."""

import argparse
import logging
from pathlib import Path
from unittest.mock import Mock

import pytest

from transcriber.ai_manager import RealAIManager
from transcriber.cli import get_log_level
from transcriber.clients.openai_clients import OpenAIAudioClient
from transcriber.config import AudioConfig, TranscribeConfig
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


def test_streaming_transcript_text_only_at_trace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The first streamed piece of transcript is logged at TRACE, and DEBUG only says the stream started."""
    audio_path = tmp_path / "recording.mp3"
    audio_path.write_bytes(b"audio")
    lines = [
        b'data: {"type": "transcript.text.delta", "delta": "A private journal sentence"}',
        b'data: {"type": "transcript.text.done", "text": "A private journal sentence"}',
    ]
    response = Mock(status_code=200, iter_lines=Mock(return_value=lines))
    monkeypatch.setattr("transcriber.clients.openai_clients.requests.post", Mock(return_value=response))
    client = OpenAIAudioClient(
        AudioConfig(api_base_url="http://audio.example/v1", model="test-model", api_key="test-key", stream=True),
    )

    caplog.set_level(logging.DEBUG, logger=get_logger().name)
    client.transcribe(audio_path)
    assert "Transcript streaming started" in caplog.text
    assert "A private journal sentence" not in caplog.text

    caplog.clear()
    caplog.set_level(TRACE, logger=get_logger().name)
    client.transcribe(audio_path)
    assert "A private journal sentence" in caplog.text
