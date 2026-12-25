from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, override

import yaml

from transcriber.audio_service import AudioService
from transcriber.bundle_id import BundleId, new_bundle_id
from transcriber.bundle_title import BundleTitleState, normalize_bundle_title
from transcriber.commands.command import Command
from transcriber.commands.command_interpretation import CommandInterpretation
from transcriber.commands.command_resolution import (
    CommandResolution,
    IgnoredCommandResolution,
    RejectedCommandResolution,
    SupersededCommandResolution,
)
from transcriber.config import TranscribeConfig
from transcriber.constants import (
    COMMANDS_FILENAME,
    CUSTOM_CONTEXT_FILENAME,
    DEFAULT_CUSTOM_CONTEXT_CONTENT,
    MANAGED_BUNDLE_FILENAMES,
    METADATA_FILENAME,
    SUMMARY_FILENAME,
    TRANSCRIPT_FILENAME,
)
from transcriber.exception import (
    DuplicateBundleIdException,
    FailedToExtractDateException,
    InvalidBundleException,
    InvalidCommandFileException,
    InvalidMetadataFileException,
    InvalidSourceAudiosException,
)
from transcriber.filename_timestamp import extract_date_from_recording_filename
from transcriber.files.commands_file import CommandsFile
from transcriber.files.file_system import FileSystemService
from transcriber.files.metadata import AudioFileMeta, MetadataFile
from transcriber.files.text_file import (
    CustomContextFile,
    SummaryFile,
    TranscriptFile,
)
from transcriber.globals import is_handled_audio_file
from transcriber.logger import TRACE, logger
from transcriber.utils import (
    get_days_since_time,
    get_file_modified_date,
)

if TYPE_CHECKING:
    from zoneinfo import ZoneInfo

type BundleCache = dict[BundleId, "TranscribeBundle"]

BUNDLE_NAME_PREFIX_FORMAT = "%Y-%m-%d %H.%M"
BUNDLE_NAME_PREFIX_LENGTH = len("2000-01-01 00.00")


class AudioRetentionBlocker(StrEnum):
    """Why a bundle's source audio must stay in the bundle for now."""

    NO_AUDIO = "no audio left"
    NO_TRANSCRIPT = "no transcript yet"
    KEEP_FOREVER = "marked keep forever"
    TOO_RECENT = "too recent"


@dataclass(frozen=True)
class UnreadableBundle:
    """A stored folder that holds a recording but couldn't be loaded, so no job will finish it.

    The reason is meant to be shown outside the process, so it holds the error's kind only.
    """

    directory: Path
    recorded_at: datetime | None  # from the folder's name, the only date left; None when it has none
    reason: str

    @classmethod
    def from_error(cls, directory: Path, error: Exception, timezone: "ZoneInfo") -> "UnreadableBundle":
        """Describe a folder by the error met when loading it."""
        try:
            recorded_at = datetime.strptime(directory.name[:BUNDLE_NAME_PREFIX_LENGTH], BUNDLE_NAME_PREFIX_FORMAT).replace(
                tzinfo=timezone,
            )
        except ValueError:
            recorded_at = None
        return cls(directory, recorded_at, f"unreadable folder: {type(error).__name__}")


@dataclass(eq=False)
class TranscribeBundle:
    fs_service: FileSystemService
    audio_service: AudioService
    config: TranscribeConfig

    bundle_name: str  # directory name is derived from here
    metadata: MetadataFile
    source_audios: list[Path] = field(default_factory=list)
    transcript: TranscriptFile | None = None
    summary: SummaryFile | None = None
    commands: CommandsFile | None = None
    custom_context: CustomContextFile | None = None

    @property
    def bundle_id(self) -> BundleId:
        """Return the bundle's immutable, persisted logical identity."""
        return self.metadata.bundle_id

    @property
    def is_untranscribed(self) -> bool:
        """Whether the bundle has audio, here or archived, that no transcript covers.

        A bundle with a transcript is never transcribed again, so such a bundle
        must not take part in a merge: the merged transcript would lack its text for good.
        """
        return bool(self.source_audios or self.metadata.audio_files) and not self.has_transcript_text

    @property
    def has_unfinished_commands(self) -> bool:
        """Whether spoken commands wait to be found in the transcript, or carried out.

        They are only looked for while the bundle holds audio, so an older bundle whose audio
        left before that has none to wait for.
        """
        if self.commands is None:
            return bool(self.source_audios)
        return self.commands.has_commands_needing_processing()

    @property
    def has_transcript_text(self) -> bool:
        """Whether the transcript says anything; an empty file is what a write cut short leaves."""
        return self.transcript is not None and bool(self.transcript.text.strip())

    @override
    def __str__(self) -> str:
        name = self.bundle_name if len(self.bundle_name) < 30 else f"{self.bundle_name[:27]}..."
        return f"[Bundle:{self.bundle_id[:8]}:{name}]"

    @override
    def __eq__(self, other: object) -> bool:
        """Compare bundle entities by persistent ID.

        Args:
            other: Object to compare with this bundle.

        Returns:
            Whether both objects represent the same bundle entity, or
            ``NotImplemented`` for another object type.

        """
        if not isinstance(other, TranscribeBundle):
            return NotImplemented
        return self.bundle_id == other.bundle_id

    @override
    def __hash__(self) -> int:
        """Return a stable in-process hash derived from the persistent ID.

        Returns:
            Hash value suitable for dictionaries and sets.

        """
        return hash(self.bundle_id)

    @staticmethod
    def _load_bundle_files(
        existing_dir: Path,
        fs_service: FileSystemService,
    ) -> tuple[
        MetadataFile,
        list[Path],
        TranscriptFile | None,
        SummaryFile | None,
        CommandsFile | None,
        CustomContextFile | None,
    ]:
        """Load audio paths and text files from bundle directory."""
        meta_file_path = existing_dir / METADATA_FILENAME
        if not fs_service.file_exists(meta_file_path):
            raise InvalidBundleException(
                bundle_path=existing_dir,
                reason="no meta file",
            )

        metadata = MetadataFile.from_file(meta_file_path, fs_service)

        source_audios: list[Path] = []
        transcript: TranscriptFile | None = None
        summary: SummaryFile | None = None
        commands: CommandsFile | None = None
        custom_context: CustomContextFile | None = None

        for file_path in fs_service.list_directory(existing_dir):
            if is_handled_audio_file(file_path.suffix):
                source_audios.append(file_path)
            elif file_path.name == TRANSCRIPT_FILENAME:
                transcript = TranscriptFile.from_file(file_path, fs_service)
            elif file_path.name == SUMMARY_FILENAME:
                summary = SummaryFile.from_file(file_path, fs_service)
            elif file_path.name == COMMANDS_FILENAME:
                commands = CommandsFile.from_file(file_path, fs_service)
            elif file_path.name == CUSTOM_CONTEXT_FILENAME:
                custom_context = CustomContextFile.from_file(file_path, fs_service)

        return metadata, source_audios, transcript, summary, commands, custom_context

    @classmethod
    def from_existing_directory(
        cls,
        existing_dir: Path,
        config: TranscribeConfig,
        fs_service: FileSystemService,
        audio_service: AudioService,
    ) -> "TranscribeBundle":
        """Load an existing saved TranscribeBundle instance from a directory.

        Args:
            existing_dir: Path to the existing bundle directory.
            config: The configuration object containing timezone and other settings.
            fs_service: FileSystemService instance for file operations.
            audio_service: AudioManipulation instance for audio operations. If None, creates new instance.

        Returns:
            TranscribeBundle: The loaded bundle instance.

        Raises:
            InvalidSourceAudiosException: If the bundle directory is invalid.

        """
        bundle_name = existing_dir.name
        metadata, source_audios, transcript, summary, commands, custom_context = cls._load_bundle_files(
            existing_dir,
            fs_service,
        )

        # A date corrected by hand is usually typed without an offset, and dates with and
        # without one can't be compared, which would stop the whole run.
        if metadata.bundle_date.tzinfo is None:
            metadata.bundle_date = metadata.bundle_date.replace(tzinfo=config.general.timezone)

        # Sort audio files chronologically
        source_audios = cls.sort_audio_files_chronologically(source_audios, config, fs_service)

        bundle = TranscribeBundle(
            bundle_name=bundle_name,
            metadata=metadata,
            source_audios=source_audios,
            transcript=transcript,
            summary=summary,
            commands=commands,
            custom_context=custom_context,
            fs_service=fs_service,
            audio_service=audio_service,
            config=config,
        )
        return bundle

    @classmethod
    def from_audio_file(
        cls,
        source_audio: Path,
        config: TranscribeConfig,
        fs_service: FileSystemService,
        audio_service: AudioService,
    ) -> "TranscribeBundle":
        """Create a new bundle with a persistent ID from one audio file.

        Args:
            source_audio: Pending audio file represented by the new bundle.
            config: Application configuration used for dates and storage.
            fs_service: Filesystem implementation used to inspect the audio.
            audio_service: Audio implementation attached to the bundle.

        Returns:
            A new, not-yet-persisted bundle entity.

        """
        bundle_date = TranscribeBundle.get_date_for_filename(
            source_audio,
            source_audio.name,
            config,
            fs_service,
        )
        metadata = MetadataFile(
            bundle_id=new_bundle_id(),
            audio_files=[AudioFileMeta(filename=source_audio.name)],
            bundle_date=bundle_date,
            bundle_title_state=BundleTitleState.PENDING,
        )
        bundle_name = TranscribeBundle.generate_generic_bundle_name(
            bundle_date=bundle_date,
            audio_filename=source_audio.name,
        )
        return cls(
            bundle_name=bundle_name,
            metadata=metadata,
            source_audios=[source_audio],
            fs_service=fs_service,
            audio_service=audio_service,
            config=config,
        )

    @classmethod
    def from_audio_files(
        cls,
        source_audios: list[Path],
        config: TranscribeConfig,
        fs_service: FileSystemService,
        audio_service: AudioService,
        bundle_name: str | None = None,
    ) -> "TranscribeBundle":
        """Create a new bundle with a persistent ID from multiple audio files.

        Args:
            source_audios: Pending audio files represented by the new bundle.
            config: Application configuration used for dates and storage.
            fs_service: Filesystem implementation used to inspect the audio.
            audio_service: Audio implementation attached to the bundle.
            bundle_name: Optional initial human-readable directory name.

        Returns:
            A new, not-yet-persisted bundle entity.

        Raises:
            InvalidSourceAudiosException: If no source audio files are provided.

        """
        if not source_audios:
            raise InvalidSourceAudiosException(
                source_files=source_audios,
                reason="no audio files provided",
            )

        filenames = [f.name for f in source_audios]
        bundle_date = TranscribeBundle.get_date_for_filename(
            source_audios[0],
            source_audios[0].name,
            config,
            fs_service,
        )
        metadata = MetadataFile(
            bundle_id=new_bundle_id(),
            audio_files=[AudioFileMeta(filename=name) for name in filenames],
            bundle_date=bundle_date,
            bundle_title_state=BundleTitleState.PENDING,
        )

        # Use first file for date generation if no bundle_name provided
        if not bundle_name:
            bundle_name = cls.generate_generic_bundle_name(
                bundle_date=bundle_date,
                audio_filename=source_audios[0].name,
            )

        return cls(
            bundle_name=bundle_name,
            metadata=metadata,
            source_audios=source_audios,
            fs_service=fs_service,
            audio_service=audio_service,
            config=config,
        )

    def cleanup_inconsistencies(
        self,
        dry_run: bool,
    ) -> None:
        """Cleanup known existing bundle inconsistencies. Must be called explictily.

        Will remove summary and/or commands (both in this instance and in files) if no transcript file exists.
        Will refresh the whole bundle if the audio files are inconsistent with the metadata.
        """
        if self.summary and not self.transcript:
            self.summary = None
            logger.warning(
                f"Summary file found without transcript file for {self}. Removing summary file.",
            )
            if not dry_run:
                self.fs_service.delete_file(self.get_bundle_dir() / SUMMARY_FILENAME)
        if self.commands and not self.transcript:
            self.commands = None
            logger.warning(
                f"Commands file found without transcript file for {self}. Removing commands file.",
            )
            if not dry_run:
                self.fs_service.delete_file(self.get_bundle_dir() / COMMANDS_FILENAME)

        # Redo the bundle only when it holds audio its metadata does not list: that audio
        # is new content (added by hand, or copied back without being listed), which the
        # transcript does not cover yet. Listed audio that is missing must not trigger a
        # redo. It is the normal state once audio leaves on purpose (archiving moves it
        # out of the store), and a sync tool such as Syncthing
        # applies a removal one file at a time, so another machine can briefly see only
        # part of a bundle's audio gone. A redo then would delete a good transcript,
        # summary and commands and rebuild them from the audio left, losing the rest.
        listed_audio_filenames = {f.filename for f in self.metadata.audio_files}
        unlisted_audio_filenames = {f.name for f in self.source_audios} - listed_audio_filenames
        if unlisted_audio_filenames:
            logger.info(
                f"Bundle {self.bundle_name} has audio files its metadata does not list. "
                f"Listed: {listed_audio_filenames}, not listed: {unlisted_audio_filenames}",
            )
            self.refresh(dry_run)

        # Warn if the directory name's date prefix diverges from the canonical
        # bundle_date (e.g. the directory was renamed externally). Metadata is the
        # source of truth; we do not auto-rename, but surface the inconsistency.
        name_prefix = self.bundle_name[:10]
        try:
            name_date = datetime.strptime(name_prefix, "%Y-%m-%d").replace(tzinfo=self.config.general.timezone)
        except ValueError:
            name_date = None
        if name_date is not None and name_date.date() != self.metadata.bundle_date.date():
            logger.warning(
                f"{self}: Bundle directory name date [{name_prefix}] differs from canonical "
                f"metadata.bundle_date [{self.metadata.bundle_date.date()}]. "
                f"Metadata is authoritative; the directory may have been renamed.",
            )

    @staticmethod
    def sort_audio_files_chronologically(
        audio_files: list[Path],
        config: TranscribeConfig,
        fs_service: FileSystemService,
    ) -> list[Path]:
        """Sort audio files by the date in their name, or their modification time when it has none.

        The bundle folder's name holds a date too, but the same one for all its files.
        """
        tz = config.general.timezone

        def get_recording_date(file_path: Path) -> datetime:
            return extract_date_from_recording_filename(file_path.name, tz) or get_file_modified_date(file_path, tz, fs_service)

        return sorted(audio_files, key=get_recording_date)

    def assert_source_audios(
        self,
    ) -> list[Path]:
        """Ensure bundle has audio files, raise if empty."""
        if not self.source_audios:
            msg = f"Bundle {self.get_bundle_dir()} has no audio files set"
            raise FileNotFoundError(msg)
        return self.source_audios

    def refresh(self, dry_run: bool) -> None:
        """Clear derived content and invalidate an AI-generated bundle title.

        Used when bundle content changes (e.g., new audio files are added). A
        manual title is preserved because it is not derived from that content.
        """
        logger.info(f"Refreshingbundle {self.bundle_name}")
        self.invalidate_generated_bundle_title()
        if not dry_run:
            self.write_metadata()
            if self.transcript:
                self.transcript.unlink(self.get_bundle_dir(), self.fs_service)
            if self.summary:
                self.summary.unlink(self.get_bundle_dir(), self.fs_service)
            if self.commands:
                self.commands.unlink(self.get_bundle_dir(), self.fs_service)

        self.transcript = None
        self.summary = None
        self.commands = None

    @staticmethod
    def get_date_for_filename(
        audio_path: Path | None,
        audio_filename: str,
        config: TranscribeConfig,
        fs_service: FileSystemService,
    ) -> datetime:
        """Try to extract date from filename first, or else from file modified date.

        Raises:
           FailedToExtractDateException

        """
        tz = config.general.timezone
        date_from_filename = extract_date_from_recording_filename(audio_filename, tz)
        if date_from_filename:
            logger.debug(
                f"Found existing date [{date_from_filename}] in audio filename",
            )
            return date_from_filename
        elif audio_path:
            file_date = get_file_modified_date(
                audio_path=audio_path,
                tz=tz,
                fs_service=fs_service,
            )
            logger.debug(
                f"No date found in filename, using file modified date : '{file_date}'",
            )
            return file_date
        else:
            raise FailedToExtractDateException(
                filenames=[audio_filename],
                error="could not find any date",
            )

    @staticmethod
    def generate_bundle_name_prefix(
        bundle_date: datetime,
    ) -> str:
        """Return the sortable, human-facing date and time prefix for a bundle name."""
        return bundle_date.strftime(BUNDLE_NAME_PREFIX_FORMAT)

    @classmethod
    def generate_generic_bundle_name(
        cls,
        bundle_date: datetime,
        audio_filename: str,
    ) -> str:
        """Generate a bundle name based on date and audio filename."""
        logger.debug(f"Generating bundle name for audio file: [{audio_filename}]")

        prefix = cls.generate_bundle_name_prefix(bundle_date)
        return f"{prefix}_{Path(audio_filename).stem}"

    def get_audio_age_days(self) -> int:
        """Return the whole days since this bundle last gained audio.

        That is the most recent of the canonical bundle date and each source audio
        file's modification time, so audio merged in recently keeps an old bundle
        recent. A file whose time cannot be read counts as modified now.

        Returns:
            Whole days elapsed since that most recent moment.

        Raises:
            FileNotFoundError: If the bundle has no source audio.

        """
        tz = self.config.general.timezone
        audio_dates = [get_file_modified_date(audio_path, tz, self.fs_service) for audio_path in self.assert_source_audios()]
        return get_days_since_time(max([self.get_bundle_date(), *audio_dates]))

    def find_audio_retention_blocker(self, older_than_days: int) -> AudioRetentionBlocker | None:
        """Return why this bundle's source audio must stay, or None if it may leave.

        This is the rule the archive command applies before moving a bundle's audio
        out of the store.

        Args:
            older_than_days: Audio must be more than this many whole days old.

        Returns:
            The first condition that keeps the audio, or None.

        """
        if not self.source_audios:
            return AudioRetentionBlocker.NO_AUDIO
        # The audio is the only source of the transcript until the transcript exists.
        if not self.has_transcript_text:
            return AudioRetentionBlocker.NO_TRANSCRIPT
        if self.metadata.keep_forever:
            return AudioRetentionBlocker.KEEP_FOREVER
        if self.get_audio_age_days() <= older_than_days:
            return AudioRetentionBlocker.TOO_RECENT
        return None

    def get_bundle_date(
        self,
    ) -> datetime:
        """Get the canonical date of the bundle.

        The single source of truth is ``metadata.bundle_date`` (a precise datetime
        computed once at creation).
        """
        return self.metadata.bundle_date

    @classmethod
    def find_previous_bundle(
        cls,
        current_bundle: "TranscribeBundle",
        bundles: Iterable["TranscribeBundle"],
        max_hours: float | None = None,
    ) -> "TranscribeBundle | None":
        """Find the most recent bundle before the current bundle within a time window.

        IO heavy if many bundles exist, as it will check all bundle dates.

        Args:
            current_bundle: Bundle whose preceding neighbor is requested.
            bundles: Candidate bundles to search, potentially including current.
            max_hours: Optional maximum time gap, otherwise read from config.

        Returns:
            The closest eligible prior bundle, or ``None`` when none qualifies.

        """
        if max_hours is None:
            max_hours = current_bundle.config.general.merge_max_hours

        current_bundle_date = current_bundle.get_bundle_date()
        previous_candidates = [
            bundle
            for bundle in bundles  # comment for format
            if bundle.bundle_id != current_bundle.bundle_id and bundle.get_bundle_date() < current_bundle_date
        ]

        if not previous_candidates:
            return None

        previous_candidates.sort(
            key=lambda bundle: bundle.get_bundle_date(),
            reverse=True,
        )

        previous_bundle = previous_candidates[0]
        if current_bundle_date - previous_bundle.get_bundle_date() <= timedelta(hours=max_hours):
            return previous_bundle

        return None

    @staticmethod
    def _holds_recording(directory: Path, fs_service: FileSystemService) -> bool:
        """Whether a folder has a recording or its texts, unlike the lone note left once its audio is archived."""
        return any(
            path.name in MANAGED_BUNDLE_FILENAMES or is_handled_audio_file(path.suffix) for path in fs_service.list_directory(directory)
        )

    @staticmethod
    def _load_or_report(
        directory: Path,
        dry_run: bool,
        cleanup_bundle: bool,
        config: TranscribeConfig,
        fs_service: FileSystemService,
        audio_service: AudioService,
        unreadable: list[UnreadableBundle] | None,
    ) -> "TranscribeBundle | None":
        """Load one stored folder, or log why it can't be and add it to `unreadable`, so the others go on."""
        try:
            bundle = TranscribeBundle.from_existing_directory(directory, config, fs_service, audio_service)
            if cleanup_bundle:
                bundle.cleanup_inconsistencies(dry_run)
        except Exception as error:
            if isinstance(error, InvalidBundleException):
                logger.exception(f"Skipping invalid transcribe bundle {directory}")
            else:
                logger.exception(f"Unexpected exception met while gathering bundle {directory}")
            if unreadable is not None and TranscribeBundle._holds_recording(directory, fs_service):
                unreadable.append(UnreadableBundle.from_error(directory, error, config.general.timezone))
            return None
        return bundle

    @staticmethod
    def gather_existing_bundles(
        store_dir: Path,
        dry_run: bool,
        cleanup_bundle: bool,  # run bundle.cleanup_inconsistencies on found bundles
        config: TranscribeConfig,
        fs_service: FileSystemService,
        audio_service: AudioService,
        unreadable: list[UnreadableBundle] | None = None,
    ) -> BundleCache:
        """Find and load all bundles from the managed store.

        Args:
            store_dir: Directory containing persisted bundle directories.
            dry_run: Whether cleanup should avoid filesystem mutations.
            cleanup_bundle: Whether to repair known inconsistencies after load.
            config: Application configuration used to interpret each bundle.
            fs_service: Filesystem implementation used for discovery and loading.
            audio_service: Audio implementation attached to loaded bundles.
            unreadable: Filled with the folders holding a recording that couldn't be loaded.

        Returns:
            Valid bundles indexed by their persistent IDs.

        Raises:
            DuplicateBundleIdException: If two directories contain the same ID.

        """
        bundles: BundleCache = {}
        for dir_path in fs_service.list_directory(store_dir):
            # Exclude if the directory starts with an underscore or is an hidden file
            if dir_path.name.startswith("_") or dir_path.name.startswith("."):
                continue
            if fs_service.directory_exists(dir_path):
                if not fs_service.list_directory(dir_path):
                    logger.warning(f"Removing empty directory from managed store: {dir_path}")
                    fs_service.delete_directory(dir_path)
                    continue
                bundle = TranscribeBundle._load_or_report(dir_path, dry_run, cleanup_bundle, config, fs_service, audio_service, unreadable)
                if bundle is not None:
                    if existing := bundles.get(bundle.bundle_id):
                        raise DuplicateBundleIdException(
                            bundle_id=bundle.bundle_id,
                            first_path=existing.get_bundle_dir(),
                            second_path=bundle.get_bundle_dir(),
                        )
                    bundles[bundle.bundle_id] = bundle

        logger.debug(f"Found {len(bundles)} existing bundles")
        return bundles

    def needs_naming(self) -> bool:
        """Check if the bundle needs a generated name."""
        return self.metadata.bundle_title_state is BundleTitleState.PENDING

    def invalidate_generated_bundle_title(self) -> None:
        """Mark an AI title stale while preserving an explicit manual title."""
        if self.metadata.bundle_title_state is BundleTitleState.GENERATED:
            self.metadata.bundle_title_state = BundleTitleState.PENDING

    def get_bundle_dir(self) -> Path:
        """Get the bundle directory path."""
        return self.config.general.store_dir / self.bundle_name

    def make_id_suffixed_name(self, preferred_name: str) -> str:
        """Return the form of a directory name used when the plain name is taken by another bundle."""
        return f"{preferred_name} ~{self.bundle_id[:8]}"

    def _get_available_bundle_name(self, preferred_name: str, owned_dir: Path | None) -> str:
        """Return a readable, collision-free directory name for this bundle.

        Args:
            preferred_name: Human-readable directory name to use when available.
            owned_dir: Existing directory already owned by this bundle, if any.

        Returns:
            The preferred name or an ID-suffixed alternative.

        Raises:
            FileExistsError: If both candidate directory names already exist.

        """
        preferred_dir = self.config.general.store_dir / preferred_name
        if preferred_dir == owned_dir or not self.fs_service.directory_exists(preferred_dir):
            return preferred_name

        unique_name = self.make_id_suffixed_name(preferred_name)
        unique_dir = self.config.general.store_dir / unique_name
        if unique_dir == owned_dir or not self.fs_service.directory_exists(unique_dir):
            return unique_name

        msg = f"Bundle directory already exists: {unique_dir}"
        raise FileExistsError(msg)

    def ensure_unique_bundle_name(self) -> None:
        """Disambiguate a new bundle's initial directory name when necessary."""
        self.bundle_name = self._get_available_bundle_name(self.bundle_name, owned_dir=None)

    def get_bundle_audio_paths(self) -> list[Path]:
        """Get all audio file paths within the bundle dir."""
        bundle_dir = self.get_bundle_dir()
        return [bundle_dir / audio.name for audio in self.source_audios]

    def update_audio_paths(self, new_audio_paths: list[Path] | None) -> None:
        """Update the source audio paths."""
        self.source_audios = new_audio_paths or []

    def write_metadata(self) -> None:
        """Write the metadata, keeping a ``keep_forever`` someone set in the file since it was loaded.

        A run can last minutes over a synced store, and losing the flag would let the archiver
        take the audio. Any other value edited in the file during a run is overwritten.
        """
        if self._read_keep_forever():
            self.metadata.keep_forever = True
        self.metadata.write(self.get_bundle_dir(), self.fs_service)

    def _read_stored_metadata(self) -> MetadataFile | None:
        """Return the metadata as its file has it now, or None when it is missing or can't be read."""
        metadata_path = self.get_bundle_dir() / METADATA_FILENAME
        if not self.fs_service.file_exists(metadata_path):
            return None
        try:
            return MetadataFile.from_file(metadata_path, self.fs_service)
        except (InvalidMetadataFileException, yaml.YAMLError, ValueError, TypeError) as error:
            logger.warning(f"{self}: could not read the current metadata: {type(error).__name__}")
            return None

    def _read_keep_forever(self) -> bool:
        """Return the flag as the metadata file has it now; a file that can't be read is about to be replaced."""
        stored = self._read_stored_metadata()
        return stored is not None and stored.keep_forever

    def find_change_since_loading(self) -> str | None:
        """Return what of the bundle's recordings or commands on disk isn't as loaded, or None.

        Code that writes the bundle back whole, or removes its folder, would undo such a change:
        audio added or merged in meanwhile would leave the listing, or go with the folder.
        """
        bundle_dir = self.get_bundle_dir()
        if not self.fs_service.directory_exists(bundle_dir):
            return "its folder is gone or renamed"
        stored_audio = {path.name for path in self.fs_service.list_directory(bundle_dir) if is_handled_audio_file(path.suffix)}
        if stored_audio != {path.name for path in self.source_audios}:
            return "its audio files are different"
        stored = self._read_stored_metadata()
        if stored is None:
            return "its metadata can't be read"
        if (
            {audio_meta.filename for audio_meta in stored.audio_files} != {audio_meta.filename for audio_meta in self.metadata.audio_files}
            or stored.unfinished_merge != self.metadata.unfinished_merge
        ):
            return "its metadata lists different recordings"
        return self._find_command_change()

    def _find_command_change(self) -> str | None:
        """Return how the voice commands on disk differ from those loaded, or None.

        Texts are compared, not IDs, as a command saved without an ID gets a new one at each load.
        """
        commands_path = self.get_bundle_dir() / COMMANDS_FILENAME
        try:
            stored = CommandsFile.from_file(commands_path, self.fs_service) if self.fs_service.file_exists(commands_path) else None
        except InvalidCommandFileException:
            return "its voice commands can't be read"
        stored_texts, loaded_texts = (None if file is None else [command.text for command in file.commands] for file in (stored, self.commands))
        return "its voice commands are different" if stored_texts != loaded_texts else None

    def reload_edited_content(self) -> None:
        """Take from disk what a person may have changed since this bundle was loaded: its texts and ``keep_forever``."""
        bundle_dir = self.get_bundle_dir()
        transcript_path = bundle_dir / TRANSCRIPT_FILENAME
        context_path = bundle_dir / CUSTOM_CONTEXT_FILENAME
        has_transcript = self.fs_service.file_exists(transcript_path)
        has_context = self.fs_service.file_exists(context_path)
        self.transcript = TranscriptFile.from_file(transcript_path, self.fs_service) if has_transcript else None
        self.custom_context = CustomContextFile.from_file(context_path, self.fs_service) if has_context else None
        self.metadata.keep_forever = self.metadata.keep_forever or self._read_keep_forever()

    def set_and_write_transcript(
        self,
        transcript: str,
    ) -> None:
        """Set and write the transcript of the audio present to memory and disk."""
        present_names = {audio.name for audio in self.source_audios}
        for audio_meta in self.metadata.audio_files:
            if audio_meta.filename not in present_names:
                continue
            audio_meta.transcript_model_used = [self.config.audio.model]
        self.write_metadata()
        self.transcript = TranscriptFile(transcript)
        self.transcript.write(self.get_bundle_dir(), self.fs_service)

    def set_and_write_summary(
        self,
        summary: str,
    ) -> None:
        """Set and write the summary to memory and disk."""
        self.metadata.summary_model_used = self.config.text.model
        self.write_metadata()
        self.summary = SummaryFile(summary)
        self.summary.write(self.get_bundle_dir(), self.fs_service)

    def get_effective_context(self) -> str:
        """Return the user-provided context with comment lines and whitespace removed.

        Markdown comment lines starting with ``[//]:`` are ignored so the
        pregenerated header never counts as real content. A missing file or a
        file containing only the default header both resolve to an empty string,
        which keeps the summary stable across context-file additions/removals.
        """
        if self.custom_context is None:
            return ""
        lines = [line for line in self.custom_context.text.splitlines() if not line.lstrip().startswith("[//]:")]
        return "\n".join(lines).strip()

    def compute_context_hash(self) -> str:
        """Return a short hash of the effective context for change detection.

        Uses sha256 over the effective context; truncated to 16 hex characters.
        Cheap for the small inputs involved and stable across runs.
        """
        effective = self.get_effective_context()
        return sha256(effective.encode("utf-8")).hexdigest()[:16]

    def set_and_write_commands(
        self,
        commands: list[str],
    ) -> None:
        """Set and write the commands to memory and disk."""
        self.commands = CommandsFile.from_command_list(commands)
        self.commands.write(self.get_bundle_dir(), self.fs_service)

    def assert_command(self, cmd_id: str) -> Command:
        """Get a command by text. Command must exists, else throws exception."""
        if not self.commands:
            msg = "Trying to set command matched but bundle has no command"
            raise ValueError(msg)

        for cmd in self.commands.commands:
            if cmd.id == cmd_id:  # we identify command by text
                return cmd

        msg = f"Failed to find command {cmd_id} in bundle {self}"
        raise ValueError(msg)

    def set_command_interpretation(self, cmd_id: str, interpretation: CommandInterpretation) -> None:
        """Persist a command's matched type and extracted arguments together."""
        cmd = self.assert_command(cmd_id)
        cmd.matched_type = interpretation.command_type
        cmd.arguments = interpretation.arguments.model_copy(deep=True)

        assert self.commands is not None
        self.commands.write(self.get_bundle_dir(), self.fs_service)

    def set_command_resolution(self, cmd_id: str, resolution: CommandResolution) -> None:
        """Persist a command resolution."""
        cmd = self.assert_command(cmd_id)
        cmd.resolution = resolution

        assert self.commands is not None
        self.commands.write(self.get_bundle_dir(), self.fs_service)

    def set_command_ignored(self, cmd_id: str) -> None:
        """Persist a terminal resolution for a command requiring no action."""
        self.set_command_resolution(
            cmd_id,
            IgnoredCommandResolution(resolved_at=datetime.now(self.config.general.timezone)),
        )

    def set_command_superseded(self, cmd_id: str) -> None:
        """Persist that command policy selected another command instead."""
        self.set_command_resolution(
            cmd_id,
            SupersededCommandResolution(resolved_at=datetime.now(self.config.general.timezone)),
        )

    def set_command_rejected(self, cmd_id: str, reason: str) -> None:
        """Persist that interpretation produced no supported operation."""
        self.set_command_resolution(
            cmd_id,
            RejectedCommandResolution(
                reason=reason,
                resolved_at=datetime.now(self.config.general.timezone),
            ),
        )

    def init_metadata(
        self,
        filenames: list[str],
    ) -> None:
        """Initialize metadata with multiple files."""
        self.metadata.audio_files = [AudioFileMeta(filename=name) for name in filenames]
        self.write_metadata()

    def init_custom_context(self) -> None:
        """Seed the per-bundle context file so the user has a discoverable place to add summary context.

        Possible cases in order of priority:
        - self.custom_context is already set and can be used
        - File already exists on disk and can be used
        - A new empty file should be created
        Use self.custom_context if already exists
        Only create it when missing so we never overwrite user-provided content on re-runs.
        """
        custom_context_path = self.get_bundle_dir() / CustomContextFile.get_filename()
        if self.custom_context:
            self.custom_context.write(self.get_bundle_dir(), self.fs_service)
        elif self.fs_service.file_exists(custom_context_path):
            self.custom_context = CustomContextFile.from_file(custom_context_path, self.fs_service)
        else:
            self.custom_context = CustomContextFile(DEFAULT_CUSTOM_CONTEXT_CONTENT)
            self.custom_context.write(self.get_bundle_dir(), self.fs_service)

        self.metadata.summary_context_hash = self.compute_context_hash()
        self.write_metadata()

    def set_and_write_bundle_title(
        self,
        bundle_title: str,
        *,
        title_state: BundleTitleState,
    ) -> None:
        """Normalize a title, rename the bundle directory, and persist its state.

        Args:
            bundle_title: Human-readable title without the canonical date prefix.
            title_state: Whether the title was generated or supplied manually.

        Raises:
            FileNotFoundError: If the bundle's current directory is missing.
            FileExistsError: If no collision-free destination is available.

        """
        if title_state is BundleTitleState.PENDING:
            msg = "A pending title cannot be applied to a bundle directory"
            raise ValueError(msg)

        bundle_path_from = self.get_bundle_dir()
        if not self.fs_service.directory_exists(bundle_path_from):
            msg = f"Bundle directory {bundle_path_from} not found"
            raise FileNotFoundError(msg)

        normalized_title = normalize_bundle_title(bundle_title)
        if normalized_title != bundle_title:
            logger.info(f"{self}: normalized the new title")
            logger.log(TRACE, f"Normalized bundle title from [{bundle_title}] to [{normalized_title}]")

        prefix = self.generate_bundle_name_prefix(self.metadata.bundle_date)
        base_bundle_name = f"{prefix} {normalized_title}"
        new_bundle_name = self._get_available_bundle_name(base_bundle_name, owned_dir=bundle_path_from)
        bundle_path_to = self.config.general.store_dir / new_bundle_name

        if bundle_path_to != bundle_path_from:
            self.fs_service.rename_directory(bundle_path_from, bundle_path_to)
        self.bundle_name = new_bundle_name
        self.source_audios = self.get_bundle_audio_paths()

        self.metadata.bundle_title_state = title_state
        self.write_metadata()
