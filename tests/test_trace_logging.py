"""Tests that the journal's text is logged only at TRACE, below DEBUG."""

import argparse
import logging
import traceback
from pathlib import Path
from unittest.mock import Mock

import pytest

from transcriber.actions.action_runtime import ActionRuntime
from transcriber.ai_manager import RealAIManager
from transcriber.bundle_title import BundleTitleState, normalize_bundle_title
from transcriber.cli import get_log_level
from transcriber.clients.openai_clients import OpenAIAudioClient, OpenAIChatClient
from transcriber.commands.command_interpretation import SetTitleCommandArguments
from transcriber.commands.command_type import CommandType
from transcriber.config import AudioConfig, TranscribeConfig
from transcriber.exception import InvalidCommandFileException, UnexpectedChatClientAnswerException
from transcriber.files.commands_file import CommandsFile
from transcriber.logger import TRACE, get_logger
from transcriber.transcribe_bundle_job import BundleNameJob, RunCommandsJob

from .bundle_fixtures import TranscribeBundleFactory
from .fake_ai_manager import FakeAIManager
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


PRIVATE_TEXT = "A private journal sentence"


def _error_text(error: BaseException) -> str:
    """Return the error as a log's traceback shows it, with whatever caused it."""
    return "".join(traceback.format_exception(error))


def test_unusable_command_answer_is_reported_without_its_text(fake_config: TranscribeConfig, caplog: pytest.LogCaptureFixture) -> None:
    """The model's answer quotes the recording, and the job loop logs the error with its traceback."""
    caplog.set_level(logging.DEBUG, logger=get_logger().name)
    answer = f'{{"command_type": "set_title", "arguments": {{"titre": "{PRIVATE_TEXT}"}}}}'
    ai_manager = RealAIManager(audio_client=FakeAudioClient(), chat_client=FakeChatClient(response=answer), config=fake_config)

    with pytest.raises(UnexpectedChatClientAnswerException) as caught:
        _ = ai_manager.interpret_command("a command")

    assert "title" in str(caught.value)
    assert PRIVATE_TEXT not in _error_text(caught.value) + caplog.text


def test_empty_chat_answer_is_reported_without_its_reasoning(
    fake_config: TranscribeConfig,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A reasoning model can stop before answering, with the journal's text in its reasoning."""
    choice = Mock(message=Mock(content=None, reasoning_content=PRIVATE_TEXT), finish_reason="length")
    completion = Mock(choices=[choice], __str__=Mock(return_value=PRIVATE_TEXT))
    openai = Mock()
    openai.return_value.chat.completions.create.return_value = completion
    monkeypatch.setattr("transcriber.clients.openai_clients.OpenAI", openai)

    with pytest.raises(ValueError, match="length") as caught:
        _ = OpenAIChatClient(fake_config.text).create_completion([])

    assert PRIVATE_TEXT not in _error_text(caught.value) + caplog.text


def test_long_title_is_shortened_without_logging_it(caplog: pytest.LogCaptureFixture) -> None:
    """A title sums up the recording."""
    caplog.set_level(logging.DEBUG, logger=get_logger().name)

    _ = normalize_bundle_title(f"{PRIVATE_TEXT} " * 5)

    assert "shortened" in caplog.text
    assert PRIVATE_TEXT not in caplog.text


def test_unreadable_command_file_is_reported_without_its_text(caplog: pytest.LogCaptureFixture) -> None:
    """The commands are quotes of the recording."""
    with pytest.raises(InvalidCommandFileException) as caught:
        _ = CommandsFile(text=f'- text: "{PRIVATE_TEXT}')

    assert PRIVATE_TEXT not in _error_text(caught.value) + caplog.text


def test_replaced_command_and_generated_title_are_not_logged(
    fake_config: TranscribeConfig,
    transcribe_bundle_factory: TranscribeBundleFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """What the jobs say they did names neither."""
    caplog.set_level(logging.DEBUG, logger=get_logger().name)
    bundle = transcribe_bundle_factory("bundle", "a.mp3", summary_text="summary", commands=[PRIVATE_TEXT, "last title"])
    assert bundle.commands is not None
    for command in bundle.commands.commands:
        command.matched_type = CommandType.SET_TITLE
        command.arguments = SetTitleCommandArguments(title="Kept")
    job = RunCommandsJob(bundle, dry_run=False, action_runtime=ActionRuntime.from_config(fake_config, dry_run=False))
    _ = job.run(FakeAIManager(), fake_config, {bundle.bundle_id: bundle})
    assert "superseded" in caplog.text
    assert PRIVATE_TEXT not in caplog.text

    bundle.metadata.bundle_title_state = BundleTitleState.PENDING
    BundleNameJob(bundle, dry_run=False).run(FakeAIManager(bundle_name=f"{PRIVATE_TEXT}?"), fake_config, {})
    assert PRIVATE_TEXT not in caplog.text
