"""Tests for reading a recording's length with the real ffmpeg."""

import tracemalloc
import wave
from pathlib import Path

import pytest

from transcriber.audio_service import RealAudioService

SAMPLE_RATE = 48_000
MEGABYTE = 1024 * 1024

pytestmark = pytest.mark.skipif(not RealAudioService().validate_ffmpeg(), reason="needs ffmpeg")


def _write_silence(path: Path, seconds: int, channels: int = 1) -> None:
    second = bytes(SAMPLE_RATE * 2 * channels)
    with wave.open(str(path), "wb") as writer:
        writer.setnchannels(channels)
        writer.setsampwidth(2)
        writer.setframerate(SAMPLE_RATE)
        for _ in range(seconds):
            writer.writeframes(second)


@pytest.mark.parametrize("channels", [1, 2])
def test_length_in_seconds(tmp_path: Path, channels: int) -> None:
    """The length doesn't depend on the number of channels."""
    recording = tmp_path / "2026-12-01 été.wav"
    _write_silence(recording, 12, channels)

    assert RealAudioService().get_audio_duration(recording) == pytest.approx(12.0, abs=0.01)


def test_memory_does_not_grow_with_the_recording(tmp_path: Path) -> None:
    """An hour of stereo decodes to over a gigabyte, more than a small server can spare."""
    recording = tmp_path / "long.wav"
    _write_silence(recording, 600)

    tracemalloc.start()
    try:
        _ = RealAudioService().get_audio_duration(recording)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 5 * MEGABYTE


def test_undecodable_file_is_an_error_naming_the_cause(tmp_path: Path) -> None:
    """A file that isn't audio fails instead of having a length."""
    recording = tmp_path / "broken.m4a"
    _ = recording.write_bytes(b"not audio" * 100)

    with pytest.raises(Exception, match="Invalid data"):
        _ = RealAudioService().get_audio_duration(recording)


def test_missing_file(tmp_path: Path) -> None:
    """A recording a sync tool removed meanwhile is reported as missing, not as broken."""
    with pytest.raises(FileNotFoundError):
        _ = RealAudioService().get_audio_duration(tmp_path / "gone.m4a")
