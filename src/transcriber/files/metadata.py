from datetime import datetime
from pathlib import Path

import yaml
from pydantic import BaseModel, Field, field_serializer

from transcriber.bundle_id import BundleId
from transcriber.bundle_title import BundleTitleState
from transcriber.constants import METADATA_FILENAME
from transcriber.exception import InvalidMetadataFileException
from transcriber.files.file_system import FileSystemService

FRONTMATTER_FENCE = "---"


def extract_frontmatter(text: str) -> str | None:
    """Return the YAML frontmatter of a Markdown text.

    Only a line holding nothing but the fence opens or closes the frontmatter, since a
    value inside it, such as an audio filename, may hold the same characters.

    Args:
        text: The full text, starting with a ``---`` line when it has frontmatter.

    Returns:
        str | None: The frontmatter YAML, or None when there is none or its closing fence is missing.

    """
    first_line, *other_lines = text.split("\n")
    if first_line.rstrip() != FRONTMATTER_FENCE:
        return None
    for index, line in enumerate(other_lines):
        if line.rstrip() == FRONTMATTER_FENCE:
            return "\n".join(other_lines[:index]).strip()
    return None


class AudioFileMeta(BaseModel):
    """Metadata for a single source audio file within a bundle.

    Stores the filename and the transcript model(s) used for that specific file.
    Keeping this per-file (rather than a single bundle-level value) is more correct:
    different files in a merged bundle may have been transcribed by different models.
    """

    filename: str
    transcript_model_used: list[str] = Field(default_factory=list)


class UnfinishedMerge(BaseModel):
    """What a merge into this bundle decided, kept until it is done, so that a second try finishes the same merge."""

    source_bundle_id: BundleId
    # The name each of the source's audio files has in this bundle, by its name in the source.
    audio_names: dict[str, str]


class Metadata(BaseModel):
    """A bundle metadata is kept in this single database file as YAML data.

    We use pydantic BaseModel to ensure validity as data loaded from the file could be bad.
    """

    # Bundle identity. It is assigned once at creation and never changes after that.
    bundle_id: BundleId = Field(frozen=True)
    audio_files: list[AudioFileMeta] = Field(default_factory=list)
    # Canonical date of the bundle (precise datetime up to seconds).
    # Computed once at creation from the first audio file's timestamp.
    bundle_date: datetime
    summary_model_used: str | None = None
    bundle_title_state: BundleTitleState
    keep_forever: bool = False
    # sha256[:16] of the effective custom_context.md content. None means the hash
    # has not been computed yet (e.g. metadata written before this field existed).
    summary_context_hash: str | None = None
    unfinished_merge: UnfinishedMerge | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_serializer("bundle_title_state")
    def serialize_bundle_title_state(self, value: BundleTitleState) -> str:
        """Serialize title state as a portable YAML string."""
        return value.value


class MetadataFile(Metadata):
    @classmethod
    def from_file(
        cls,
        meta_file: Path,
        fs_service: FileSystemService,
    ) -> "MetadataFile":
        """Create a MetadataFile instance from a metadata file.

        Args:
            meta_file: Path to the metadata file.
            fs_service: FileSystemService instance for reading files.

        Returns:
            MetadataFile: The loaded metadata.

        Raises:
            InvalidMetadataFileException: If the metadata file has invalid format.

        """
        text = fs_service.read_file(meta_file)
        if frontmatter := extract_frontmatter(text):
            data = yaml.safe_load(frontmatter)
        else:
            raise InvalidMetadataFileException(
                metadata_file=meta_file,
                error="failed to find frontmatter",
            )

        return MetadataFile.model_validate(data)

    def write(self, bundle_dir: Path, fs_service: FileSystemService) -> None:
        """Write the metadata to a file in the bundle directory.

        Args:
            bundle_dir: Path to the bundle directory where the metadata should be written.
            fs_service: FileSystemService instance for writing files.

        """
        yaml_text = f"---\n{yaml.safe_dump(self.model_dump(), sort_keys=False).strip()}\n---\n"
        output_file = bundle_dir / METADATA_FILENAME
        fs_service.write_file(output_file, yaml_text)
