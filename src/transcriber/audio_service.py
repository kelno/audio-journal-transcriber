"""Abstract audio service for dependency injection."""

import subprocess
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path
from typing import override

from pydub.exceptions import CouldntDecodeError
from pydub.utils import which as pydub_which

from transcriber.logger import logger

# The length is measured on a small mono version of the decoded audio, enough to count its seconds.
_MEASURED_SAMPLE_RATE = 8000
_MEASURED_BYTES_PER_SECOND = _MEASURED_SAMPLE_RATE * 2
_READ_CHUNK_BYTES = 1024 * 1024
# How much of ffmpeg's error output an error message quotes, from its end
_QUOTED_ERROR_CHARACTERS = 500


class AudioService(ABC):
    """Abstract interface for audio operations."""

    @abstractmethod
    def validate_ffmpeg(self) -> bool:
        """Validate that ffmpeg is available in the system path.

        Returns:
            bool: True if ffmpeg is found, False otherwise.

        """
        ...

    @abstractmethod
    def get_audio_duration(self, file_path: Path) -> float:
        """Return audio duration in seconds.

        Args:
            file_path: Path to the audio file.

        Returns:
            float: Audio duration in seconds.

        Raises:
            FileNotFoundError: If the file does not exist.
            CouldntDecodeError: If the audio file is unsupported or corrupted.
            ValueError: If the decoded audio duration is zero or negative.
            Exception: For other unexpected errors from the underlying decoder.

        """
        ...


class RealAudioService(AudioService):
    """Real audio operations."""

    @override
    def validate_ffmpeg(self) -> bool:
        """Validate that ffmpeg is available in the system path."""
        ffmpeg_path = pydub_which("ffmpeg")
        if not ffmpeg_path:
            logger.error("ffmpeg was not found in path")
            return False

        logger.debug(f"ffmpeg found at {ffmpeg_path}")
        return True

    @override
    def get_audio_duration(self, file_path: Path) -> float:
        """Return audio duration in seconds by decoding the file with ffmpeg.

        Decoding it all, rather than trusting the length its header gives, also tells
        whether the file can be decoded. The decoded audio is counted as it comes and
        never held: an hour of stereo takes more than a gigabyte.

        Missing, unsupported or corrupted files raise; the caller is responsible for
        logging the affected file path.
        """
        if not file_path.is_file():
            raise FileNotFoundError(file_path)

        command = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(file_path), "-map", "0:a:0"]
        command += ["-ac", "1", "-ar", str(_MEASURED_SAMPLE_RATE), "-f", "s16le", "pipe:1"]
        decoded_bytes = 0
        # Errors go to a file, since a pipe nobody reads yet would block ffmpeg once full.
        with tempfile.TemporaryFile() as errors:
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors) as process:  # noqa: S603 - a fixed command, with no shell
                assert process.stdout is not None
                while chunk := process.stdout.read(_READ_CHUNK_BYTES):
                    decoded_bytes += len(chunk)
            if process.returncode != 0:
                _ = errors.seek(0)
                details = errors.read().decode("utf-8", errors="replace").strip()
                msg = f"ffmpeg could not decode the file (exit {process.returncode}): {details[-_QUOTED_ERROR_CHARACTERS:]}"
                raise CouldntDecodeError(msg)
        duration = decoded_bytes / _MEASURED_BYTES_PER_SECOND

        if duration <= 0.0:
            msg = "Audio duration is zero or negative"
            raise ValueError(msg)

        return duration
