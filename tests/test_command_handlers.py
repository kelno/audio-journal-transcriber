from datetime import datetime
from pathlib import Path

import pytest

from tests.bundle_fixtures import TranscribeBundleFactory
from tests.fake_audio_service import FakeAudioService
from tests.fake_file_system import FakeFileSystemService
from transcriber.actions.action import BundleTarget, MergeAction, PreviousBundleTarget, SetTitleAction
from transcriber.actions.action_executors import BundleActionExecutor
from transcriber.actions.action_request import ActionFailed, ActionResult, CommandActionOrigin, HttpActionOrigin
from transcriber.bundle_title import BundleTitleState
from transcriber.commands.command import Command
from transcriber.commands.command_handlers import merge_bundles
from transcriber.commands.command_resolution import MigratedCommandResolution
from transcriber.config import TranscribeConfig
from transcriber.constants import ARCHIVED_AUDIO_FILENAME, MERGE_FAILED_FILENAME, MULTIPLE_TRANSCRIPTS_SEPARATOR, TRANSCRIPT_FILENAME
from transcriber.exception import MergeBlockedException, MergeRefusedException
from transcriber.transcribe_bundle import TranscribeBundle


def _bundle_cache(*bundles: TranscribeBundle) -> dict[str, TranscribeBundle]:
    """Index test bundles by their persistent IDs.

    Args:
        *bundles: Bundle instances to include in the test cache.

    Returns:
        A cache keyed by each bundle's persistent ID.

    """
    return {bundle.bundle_id: bundle for bundle in bundles}


def _execute_previous_merge(
    source: TranscribeBundle,
    _config: TranscribeConfig,
    bundle_cache: dict[str, TranscribeBundle],
    command: Command,
) -> ActionResult:
    """Exercise the production action boundary used by a voice merge command."""
    return BundleActionExecutor(bundle_cache).execute(
        MergeAction(
            source_bundle_id=source.bundle_id,
            target=PreviousBundleTarget(),
        ),
        CommandActionOrigin(bundle_id=source.bundle_id, command_id=command.id),
    )


class TestMergeActionExecutor:
    def test_merge_bundles_uses_explicit_target_without_a_command(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        fake_audio_service: FakeAudioService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """A reviewed merge can target any distinct bundle and needs no fake command."""
        source = transcribe_bundle_factory(
            bundle_name="2025-01-15_older-source",
            audio_filename="Recording 20250115090000.mp3",
            bundle_date=datetime(2025, 1, 15, 9, tzinfo=fake_config.general.timezone),
            transcript_text="source transcript",
            commands=["already carried out"],
            commands_resolved=True,
        )
        target = transcribe_bundle_factory(
            bundle_name="2025-01-15_newer-target",
            audio_filename="Recording 20250115100000.mp3",
            bundle_date=datetime(2025, 1, 15, 10, tzinfo=fake_config.general.timezone),
            transcript_text="target transcript",
            summary_text="stale target summary",
        )
        target.metadata.bundle_title_state = BundleTitleState.GENERATED
        target.metadata.write(target.get_bundle_dir(), fake_fs)
        bundle_cache = _bundle_cache(source, target)

        merged_target = merge_bundles(source, target, bundle_cache)

        assert merged_target is target
        assert source.bundle_id not in bundle_cache
        assert target.bundle_id in bundle_cache
        assert not fake_fs.directory_exists(source.get_bundle_dir())

        reloaded = TranscribeBundle.from_existing_directory(
            existing_dir=target.get_bundle_dir(),
            config=fake_config,
            fs_service=fake_fs,
            audio_service=fake_audio_service,
        )
        assert reloaded.bundle_id == target.bundle_id
        assert reloaded.transcript is not None
        assert reloaded.transcript.text == ("target transcript" + MULTIPLE_TRANSCRIPTS_SEPARATOR + "source transcript")
        assert reloaded.summary is None
        assert reloaded.metadata.bundle_title_state is BundleTitleState.PENDING
        assert reloaded.commands is not None
        assert reloaded.commands.commands[0].is_resolved

    def test_merge_dedupes_commands_with_same_id(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        fake_audio_service: FakeAudioService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Verify commands sharing a stable id collapse to one on merge (copy/paste scenario)."""
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115010000.mp3",
            transcript_text="transcribed",
            commands=["shared", "only previous"],
            commands_resolved=True,
        )
        previous_bundle.metadata.bundle_title_state = BundleTitleState.GENERATED
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_meeting",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="transcribed",
            commands=["shared", "only current"],
        )

        bundle_cache = _bundle_cache(current_bundle, previous_bundle)
        # Simulate a copy/pasted bundle: the "shared" command carries the same id
        # in both bundles, while the distinct commands keep their own ids.
        assert previous_bundle.commands
        assert current_bundle.commands
        shared_cmd = previous_bundle.commands.commands[0]
        shared_id = shared_cmd.id
        current_bundle.commands.commands[0].id = shared_id
        previous_bundle.commands.write(previous_bundle.get_bundle_dir(), fake_fs)
        current_bundle.commands.write(current_bundle.get_bundle_dir(), fake_fs)

        previous_bundle_dir = previous_bundle.get_bundle_dir()
        current_bundle_dir = current_bundle.get_bundle_dir()
        target_id = previous_bundle.bundle_id
        source_id = current_bundle.bundle_id

        _execute_previous_merge(current_bundle, fake_config, bundle_cache, shared_cmd)

        assert not fake_fs.directory_exists(current_bundle_dir)
        assert target_id in bundle_cache
        assert source_id not in bundle_cache

        merged_bundle = TranscribeBundle.from_existing_directory(
            existing_dir=previous_bundle_dir,
            config=fake_config,
            fs_service=fake_fs,
            audio_service=fake_audio_service,
        )

        # The shared id appears once; the two distinct commands are both kept.
        assert merged_bundle.commands is not None
        commands = merged_bundle.commands.commands
        assert len(commands) == 3
        assert merged_bundle.bundle_id == target_id
        assert [cmd.text for cmd in commands] == ["shared", "only previous", "only current"]
        assert sum(1 for cmd in commands if cmd.id == shared_id) == 1

    def test_merge_merges_with_recent_previous_bundle(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        fake_audio_service: FakeAudioService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Verify merge can join bundles while preserving all command state and other metadata."""
        previous_audio_filename = "Recording 20250115010000.mp3"
        previous_cmd_raw1 = "keep this"
        previous_cmd_raw2 = "execute me too"
        previous_transcript_text = "previous transcript"
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename=previous_audio_filename,
            transcript_text="previous transcript",
            summary_text="previous summary",
            commands=[previous_cmd_raw1, previous_cmd_raw2],
            # A target with pending commands is refused (see TestMergeGuard in test_run_on_disk.py).
            commands_resolved=True,
            transcript_model_used="model-a",
            keep_forever=True,
        )
        previous_bundle_dir = previous_bundle.get_bundle_dir()

        current_audio_filename = "Recording 20250115090000.mp3"
        current_command_raw1 = "merge this"
        current_command_raw2 = "blah blah"
        current_command_raw3 = "final command"
        current_transcript_text = "current transcript"
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_meeting",
            audio_filename=current_audio_filename,
            transcript_text=current_transcript_text,
            commands=[current_command_raw1, current_command_raw2, current_command_raw3],
            commands_resolved=False,
            transcript_model_used="model-b",
            keep_forever=False,
        )
        # Resolve only the second command.
        assert current_bundle.commands
        bundle_cache = _bundle_cache(current_bundle, previous_bundle)
        merge_cmd = current_bundle.commands.commands[0]
        assert merge_cmd.resolution is None
        current_bundle.commands.commands[1].resolution = MigratedCommandResolution()
        current_bundle_dir = current_bundle.get_bundle_dir()
        current_bundle.commands.write(current_bundle_dir, fake_fs)

        _execute_previous_merge(current_bundle, fake_config, bundle_cache, merge_cmd)

        assert not fake_fs.directory_exists(current_bundle_dir)

        merged_bundle = TranscribeBundle.from_existing_directory(
            existing_dir=previous_bundle_dir,
            config=fake_config,
            fs_service=fake_fs,
            audio_service=fake_audio_service,
        )

        # Verify audio files were merged
        assert {path.name for path in merged_bundle.source_audios} == {
            previous_audio_filename,
            current_audio_filename,
        }

        # Verify transcripts were concatenated
        assert merged_bundle.transcript is not None
        assert previous_transcript_text in merged_bundle.transcript.text
        assert current_transcript_text in merged_bundle.transcript.text
        assert MULTIPLE_TRANSCRIPTS_SEPARATOR in merged_bundle.transcript.text

        # Verify summary was cleared
        assert merged_bundle.summary is None
        assert merged_bundle.metadata.bundle_title_state is BundleTitleState.PENDING

        # Verify all commands were preserved with their resolution states.
        assert merged_bundle.commands is not None
        commands = merged_bundle.commands.commands
        assert len(commands) == 5
        assert [cmd.text for cmd in commands] == [
            previous_cmd_raw1,
            previous_cmd_raw2,
            current_command_raw1,
            current_command_raw2,
            current_command_raw3,
        ]

        # Verify resolution states were preserved from source bundles.
        assert commands[0].is_resolved
        assert commands[1].is_resolved
        # The executor preserves the unresolved merge command; the request
        # lifecycle writes its terminal receipt after mutation succeeds.
        assert commands[2].resolution is None
        assert commands[3].is_resolved
        assert commands[4].resolution is None

        # Verify transcript model usage was merged (both models present across files)
        merged_models = [model for audio_meta in merged_bundle.metadata.audio_files for model in audio_meta.transcript_model_used]
        assert "model-a" in merged_models
        assert "model-b" in merged_models

        # Verify keep_forever is promoted to True when either source bundle is kept forever
        assert merged_bundle.metadata.keep_forever is True

    def test_merge_preserves_audio_metadata_when_filenames_collide(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        fake_audio_service: FakeAudioService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Each same-named audio keeps its own metadata after collision renaming."""
        audio_filename = "Recording 20250115090000.mp3"
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename=audio_filename,
            transcript_text="transcribed",
            bundle_date=datetime(2025, 1, 15, 8, tzinfo=fake_config.general.timezone),
            transcript_model_used="target-model",
        )
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_current",
            audio_filename=audio_filename,
            transcript_text="transcribed",
            bundle_date=datetime(2025, 1, 15, 9, tzinfo=fake_config.general.timezone),
            transcript_model_used="source-model",
            commands=["merge"],
        )
        assert current_bundle.commands is not None

        _execute_previous_merge(
            current_bundle,
            fake_config,
            _bundle_cache(previous_bundle, current_bundle),
            current_bundle.commands.commands[0],
        )

        merged_bundle = TranscribeBundle.from_existing_directory(
            existing_dir=previous_bundle.get_bundle_dir(),
            config=fake_config,
            fs_service=fake_fs,
            audio_service=fake_audio_service,
        )

        metadata_by_filename = {audio_meta.filename: audio_meta.transcript_model_used for audio_meta in merged_bundle.metadata.audio_files}
        assert metadata_by_filename == {
            audio_filename: ["target-model"],
            "Recording 20250115090000_1.mp3": ["source-model"],
        }

    def test_merge_moves_additional_files_and_renames_collisions(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """User-added top-level files survive merge without overwriting target files."""
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115080000.mp3",
            transcript_text="transcribed",
            bundle_date=datetime(2025, 1, 15, 8, tzinfo=fake_config.general.timezone),
        )
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_current",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="transcribed",
            bundle_date=datetime(2025, 1, 15, 9, tzinfo=fake_config.general.timezone),
            commands=["merge"],
        )
        assert current_bundle.commands is not None

        target_dir = previous_bundle.get_bundle_dir()
        source_dir = current_bundle.get_bundle_dir()
        fake_fs.write_file(target_dir / "notes.txt", "target notes")
        fake_fs.write_file(target_dir / "notes_1.txt", "earlier collision")
        fake_fs.write_file(source_dir / "notes.txt", "source notes")
        fake_fs.write_file(source_dir / "attachment.pdf", "source attachment")

        _execute_previous_merge(
            current_bundle,
            fake_config,
            _bundle_cache(previous_bundle, current_bundle),
            current_bundle.commands.commands[0],
        )

        assert fake_fs.read_file(target_dir / "notes.txt") == "target notes"
        assert fake_fs.read_file(target_dir / "notes_1.txt") == "earlier collision"
        assert fake_fs.read_file(target_dir / "notes_2.txt") == "source notes"
        assert fake_fs.read_file(target_dir / "attachment.pdf") == "source attachment"

    @pytest.mark.parametrize("source_archived", [True, False], ids=["both archived", "target archived"])
    def test_merge_keeps_listing_archived_audio_so_a_restore_keeps_the_transcript(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        fake_audio_service: FakeAudioService,
        transcribe_bundle_factory: TranscribeBundleFactory,
        source_archived: bool,
    ) -> None:
        """Audio moved out of a bundle stays listed through a merge, so copying it back is not new audio."""
        previous_audio = "Recording 20250115080000.mp3"
        current_audio = "Recording 20250115090000.mp3"
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename=previous_audio,
            bundle_date=datetime(2025, 1, 15, 8, tzinfo=fake_config.general.timezone),
            transcript_text="previous words",
            transcript_model_used="model-a",
        )
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_current",
            audio_filename=current_audio,
            bundle_date=datetime(2025, 1, 15, 9, tzinfo=fake_config.general.timezone),
            transcript_text="current words",
            transcript_model_used="model-b",
            commands=["merge"],
        )
        assert current_bundle.commands is not None
        archived = [(previous_bundle, previous_audio)] + ([(current_bundle, current_audio)] if source_archived else [])
        for bundle, audio_filename in archived:
            fake_fs.delete_file(bundle.get_bundle_dir() / audio_filename)
            bundle.source_audios = []

        _execute_previous_merge(
            current_bundle,
            fake_config,
            _bundle_cache(previous_bundle, current_bundle),
            current_bundle.commands.commands[0],
        )
        target_dir = previous_bundle.get_bundle_dir()
        merged_bundle = TranscribeBundle.from_existing_directory(target_dir, fake_config, fake_fs, fake_audio_service)

        metadata_by_filename = {audio_meta.filename: audio_meta.transcript_model_used for audio_meta in merged_bundle.metadata.audio_files}
        assert metadata_by_filename == {previous_audio: ["model-a"], current_audio: ["model-b"]}

        for _bundle, audio_filename in archived:
            fake_fs.write_file(target_dir / audio_filename, "audio brought back from the archive")
        restored_bundle = TranscribeBundle.from_existing_directory(target_dir, fake_config, fake_fs, fake_audio_service)
        restored_bundle.cleanup_inconsistencies(dry_run=False)

        assert restored_bundle.transcript is not None
        assert fake_fs.file_exists(target_dir / TRANSCRIPT_FILENAME)

    def test_merge_keeps_both_archived_audio_records(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Each bundle's record of where its archived audio went survives a merge, under a collision-safe name."""
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115080000.mp3",
            transcript_text="transcribed",
            bundle_date=datetime(2025, 1, 15, 8, tzinfo=fake_config.general.timezone),
        )
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_current",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="transcribed",
            bundle_date=datetime(2025, 1, 15, 9, tzinfo=fake_config.general.timezone),
            commands=["merge"],
        )
        assert current_bundle.commands is not None

        target_dir = previous_bundle.get_bundle_dir()
        source_dir = current_bundle.get_bundle_dir()
        fake_fs.write_file(target_dir / ARCHIVED_AUDIO_FILENAME, "previous bundle's archive")
        fake_fs.write_file(source_dir / ARCHIVED_AUDIO_FILENAME, "current bundle's archive")

        _execute_previous_merge(
            current_bundle,
            fake_config,
            _bundle_cache(previous_bundle, current_bundle),
            current_bundle.commands.commands[0],
        )

        archived_audio = Path(ARCHIVED_AUDIO_FILENAME)
        assert fake_fs.read_file(target_dir / archived_audio) == "previous bundle's archive"
        assert fake_fs.read_file(target_dir / f"{archived_audio.stem}_1{archived_audio.suffix}") == "current bundle's archive"

    def test_merge_moves_directory_trees_and_renames_collisions(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """A top-level directory moves intact under one collision-safe name."""
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115080000.mp3",
            transcript_text="transcribed",
            bundle_date=datetime(2025, 1, 15, 8, tzinfo=fake_config.general.timezone),
        )
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_current",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="transcribed",
            bundle_date=datetime(2025, 1, 15, 9, tzinfo=fake_config.general.timezone),
            commands=["merge"],
        )
        assert current_bundle.commands is not None

        target_dir = previous_bundle.get_bundle_dir()
        source_dir = current_bundle.get_bundle_dir()
        fake_fs.write_file(target_dir / "attachments" / "target.txt", "target attachment")
        fake_fs.write_file(target_dir / "attachments_1" / "earlier.txt", "earlier collision")
        fake_fs.write_file(source_dir / "attachments" / "nested" / "source.txt", "source attachment")
        fake_fs.write_file(source_dir / "photos" / "image.jpg", "source photo")

        _execute_previous_merge(
            current_bundle,
            fake_config,
            _bundle_cache(previous_bundle, current_bundle),
            current_bundle.commands.commands[0],
        )

        assert fake_fs.read_file(target_dir / "attachments" / "target.txt") == "target attachment"
        assert fake_fs.read_file(target_dir / "attachments_1" / "earlier.txt") == "earlier collision"
        assert fake_fs.read_file(target_dir / "attachments_2" / "nested" / "source.txt") == "source attachment"
        assert fake_fs.read_file(target_dir / "photos" / "image.jpg") == "source photo"

    def test_merge_does_not_move_managed_files_as_additional_files(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Application-owned files keep their semantic merge behavior."""
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115080000.mp3",
            bundle_date=datetime(2025, 1, 15, 8, tzinfo=fake_config.general.timezone),
            transcript_text="target transcript",
            summary_text="target summary",
            commands=["target command"],
            custom_context="target context",
        )
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_current",
            audio_filename="Recording 20250115090000.mp3",
            bundle_date=datetime(2025, 1, 15, 9, tzinfo=fake_config.general.timezone),
            transcript_text="source transcript",
            summary_text="source summary",
            commands=["merge"],
            custom_context="source context",
        )
        assert current_bundle.commands is not None

        _execute_previous_merge(
            current_bundle,
            fake_config,
            _bundle_cache(previous_bundle, current_bundle),
            current_bundle.commands.commands[0],
        )

        target_dir = previous_bundle.get_bundle_dir()
        collision_copies = {
            "_metadata_1.md",
            "transcript_1.md",
            "summary_1.md",
            "_commands_1.md",
            "custom_context_1.md",
            "_merge_failed_1.md",
        }
        assert collision_copies.isdisjoint(path.name for path in fake_fs.list_directory(target_dir))

    def test_merge_merges_transcript_model_and_keep_forever_edge_cases(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Verify transcript_model_used dedup/None handling and keep_forever promotion."""
        # Previous has no model, current has one -> model carried over from current
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115010000.mp3",
            transcript_text="previous transcript",
            transcript_model_used=None,
            keep_forever=False,
        )
        # Current reuses the same model as previous would have, plus keep_forever True
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_meeting",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="current transcript",
            transcript_model_used="model-a",
            keep_forever=True,
            commands=["merge"],
        )
        assert current_bundle.commands
        bundle_cache = _bundle_cache(current_bundle, previous_bundle)

        _execute_previous_merge(current_bundle, fake_config, bundle_cache, current_bundle.commands.commands[0])
        # The request lifecycle, which this executor test leaves out, records the result.
        assert previous_bundle.commands
        previous_bundle.commands.commands[0].resolution = MigratedCommandResolution()

        # Model carried over from current since previous had none
        # (previous bundle's file has no model, current bundle's file has ['model-a'])
        assert previous_bundle.metadata.audio_files[0].transcript_model_used == []
        assert previous_bundle.metadata.audio_files[1].transcript_model_used == ["model-a"]
        # keep_forever promoted to True because current bundle set it
        assert previous_bundle.metadata.keep_forever is True

        # Now merge again with a bundle that reuses the same model and no keep_forever.
        # Its timestamp (12:00) must be strictly later than the merged previous
        # bundle's first audio (01:00) and within the 12h merge window.
        third_model = "model-a"
        third_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_later",
            audio_filename="Recording 20250115120000.mp3",
            transcript_text="third transcript",
            transcript_model_used=third_model,
            keep_forever=False,
            commands=["merge"],
        )
        assert third_bundle.commands
        third_bundle_dir = third_bundle.get_bundle_dir()
        bundle_cache[third_bundle.bundle_id] = third_bundle

        _execute_previous_merge(third_bundle, fake_config, bundle_cache, third_bundle.commands.commands[0])

        # Duplicate model is not appended again (per-file models travel with their files)
        # After two merges we have 3 files: first has [], second has ['model-a'], third has ['model-a']
        assert previous_bundle.metadata.audio_files[0].transcript_model_used == []
        assert previous_bundle.metadata.audio_files[1].transcript_model_used == ["model-a"]
        assert previous_bundle.metadata.audio_files[2].transcript_model_used == ["model-a"]
        # keep_forever stays True from the earlier merge
        assert previous_bundle.metadata.keep_forever is True
        assert not fake_fs.directory_exists(third_bundle_dir)

    def test_merge_concatenates_custom_context(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        fake_audio_service: FakeAudioService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Merge concatenates the source's custom_context into the target."""
        previous_context = "Context about the previous recording.\n"
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115010000.mp3",
            transcript_text="previous transcript",
            custom_context=previous_context,
        )
        current_context = "Context about the current recording.\n"
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_meeting",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="current transcript",
            commands=["merge"],
            custom_context=current_context,
        )
        assert current_bundle.commands
        bundle_cache = _bundle_cache(current_bundle, previous_bundle)
        previous_bundle_dir = previous_bundle.get_bundle_dir()
        current_bundle_dir = current_bundle.get_bundle_dir()

        merge_cmd = current_bundle.commands.commands[0]
        _execute_previous_merge(current_bundle, fake_config, bundle_cache, merge_cmd)

        assert not fake_fs.directory_exists(current_bundle_dir)

        merged_bundle = TranscribeBundle.from_existing_directory(
            existing_dir=previous_bundle_dir,
            config=fake_config,
            fs_service=fake_fs,
            audio_service=fake_audio_service,
        )
        # Both contexts are present in the merged bundle (concatenated, target first).
        assert merged_bundle.get_effective_context() == (f"{previous_context.strip()}\n\n{current_context.strip()}")

    def test_merge_concatenates_different_transcript_models(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        fake_audio_service: FakeAudioService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Verify different transcript models from both bundles are both present after merge."""
        previous_model = "whisper"
        current_model = "gpt-4o-transcribe"
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115010000.mp3",
            transcript_text="previous transcript",
            transcript_model_used=previous_model,
            keep_forever=False,
        )
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_meeting",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="current transcript",
            transcript_model_used=current_model,
            keep_forever=False,
            commands=["merge"],
        )
        assert current_bundle.commands
        bundle_cache = _bundle_cache(current_bundle, previous_bundle)

        previous_bundle_dir = previous_bundle.get_bundle_dir()

        _execute_previous_merge(current_bundle, fake_config, bundle_cache, current_bundle.commands.commands[0])

        merged_bundle = TranscribeBundle.from_existing_directory(
            existing_dir=previous_bundle_dir,
            config=fake_config,
            fs_service=fake_fs,
            audio_service=fake_audio_service,
        )

        # Both models should be present in the merged metadata, regardless of exact syntax.
        merged_models = [model for audio_meta in merged_bundle.metadata.audio_files for model in audio_meta.transcript_model_used]
        assert previous_model in merged_models
        assert current_model in merged_models

    @pytest.mark.parametrize(
        ("source_transcribed", "target_transcribed"),
        [(True, False), (False, True), (False, False)],
        ids=["target-untranscribed", "source-untranscribed", "neither-transcribed"],
    )
    def test_voice_merge_is_refused_while_a_side_is_untranscribed(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        transcribe_bundle_factory: TranscribeBundleFactory,
        source_transcribed: bool,
        target_transcribed: bool,
    ) -> None:
        """A merged transcript would lack the untranscribed side's text for good, so nothing is merged."""
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115010000.mp3",
            transcript_text="previous transcript" if target_transcribed else None,
        )
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_meeting",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="merge with previous" if source_transcribed else None,
            commands=["merge"],
        )
        assert current_bundle.commands
        bundle_cache = _bundle_cache(current_bundle, previous_bundle)

        result = _execute_previous_merge(current_bundle, fake_config, bundle_cache, current_bundle.commands.commands[0])

        assert isinstance(result, ActionFailed)
        assert result.error.code == "merge_refused"
        assert set(bundle_cache) == {current_bundle.bundle_id, previous_bundle.bundle_id}
        for bundle in (previous_bundle, current_bundle):
            bundle_dir = bundle.get_bundle_dir()
            assert fake_fs.file_exists(bundle.source_audios[0])
            assert not fake_fs.file_exists(bundle_dir / MERGE_FAILED_FILENAME)
        assert fake_fs.file_exists(previous_bundle.get_bundle_dir() / TRANSCRIPT_FILENAME) is target_transcribed
        assert not fake_fs.file_exists(previous_bundle.get_bundle_dir() / "Recording 20250115090000.mp3")

    def test_explicit_merge_is_refused_while_a_side_is_untranscribed(
        self,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Merges from the HTTP API or the review script go through the same guard."""
        source = transcribe_bundle_factory(
            bundle_name="2025-01-15_source",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="source transcript",
        )
        target = transcribe_bundle_factory(
            bundle_name="2025-01-15_target",
            audio_filename="Recording 20250115010000.mp3",
        )
        bundle_cache = _bundle_cache(source, target)

        with pytest.raises(MergeRefusedException, match="target"):
            merge_bundles(source, target, bundle_cache)

        assert source.bundle_id in bundle_cache
        assert source.transcript is not None
        assert target.transcript is None

    def test_merge_of_a_bundle_whose_audio_was_archived_is_allowed(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        fake_audio_service: FakeAudioService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Its transcript has the text of the audio that left, so nothing is lost."""
        target = transcribe_bundle_factory(
            bundle_name="2025-01-15_target",
            audio_filename="Recording 20250115010000.mp3",
            transcript_text="target transcript",
        )
        fake_fs.delete_file(target.source_audios[0])
        target.source_audios = []
        source = transcribe_bundle_factory(
            bundle_name="2025-01-15_source",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="source transcript",
        )

        merge_bundles(source, target, _bundle_cache(source, target))

        merged_bundle = TranscribeBundle.from_existing_directory(
            existing_dir=target.get_bundle_dir(),
            config=fake_config,
            fs_service=fake_fs,
            audio_service=fake_audio_service,
        )
        assert merged_bundle.transcript is not None
        assert merged_bundle.transcript.text == f"target transcript{MULTIPLE_TRANSCRIPTS_SEPARATOR}source transcript"

    def test_explicit_merge_is_refused_while_the_source_has_pending_commands(
        self,
        fake_fs: FakeFileSystemService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """A source's pending "delete" would otherwise act on the whole merged bundle."""
        target = transcribe_bundle_factory(
            bundle_name="2025-01-15_target",
            audio_filename="Recording 20250115010000.mp3",
            transcript_text="target transcript",
        )
        source = transcribe_bundle_factory(
            bundle_name="2025-01-15_source",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="source transcript, delete this",
            commands=["delete this"],
        )
        bundle_cache = _bundle_cache(source, target)

        result = BundleActionExecutor(bundle_cache).execute(
            MergeAction(source_bundle_id=source.bundle_id, target=BundleTarget(bundle_id=target.bundle_id)),
            HttpActionOrigin(),
        )

        assert isinstance(result, ActionFailed)
        assert result.error.code == "merge_refused"
        assert "commands" in result.error.message
        assert fake_fs.directory_exists(source.get_bundle_dir())
        assert source.bundle_id in bundle_cache

    def test_voice_merge_carries_the_sources_other_pending_commands(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        fake_audio_service: FakeAudioService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Commands spoken with the merge were meant for the merged bundle, so they follow it."""
        target = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115010000.mp3",
            transcript_text="previous transcript",
        )
        source = transcribe_bundle_factory(
            bundle_name="2025-01-15_meeting",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="merge with previous, title it planning",
            commands=["merge with previous", "title it planning"],
        )
        assert source.commands
        bundle_cache = _bundle_cache(source, target)

        result = _execute_previous_merge(source, fake_config, bundle_cache, source.commands.commands[0])

        assert not isinstance(result, ActionFailed)
        merged_bundle = TranscribeBundle.from_existing_directory(
            existing_dir=target.get_bundle_dir(),
            config=fake_config,
            fs_service=fake_fs,
            audio_service=fake_audio_service,
        )
        assert merged_bundle.commands is not None
        assert [command.text for command in merged_bundle.commands.commands] == ["merge with previous", "title it planning"]

    def test_merge_bundles_refuses_a_self_merge(
        self,
        fake_fs: FakeFileSystemService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """A self-merge would delete the bundle's own folder after merging it into itself."""
        bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_bundle",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="transcript",
        )
        bundle_cache = _bundle_cache(bundle)

        with pytest.raises(ValueError, match="into itself"):
            merge_bundles(bundle, bundle, bundle_cache)

        assert fake_fs.directory_exists(bundle.get_bundle_dir())
        assert not fake_fs.file_exists(bundle.get_bundle_dir() / MERGE_FAILED_FILENAME)
        assert bundle.bundle_id in bundle_cache

    def test_executor_finds_no_target_when_the_explicit_target_is_the_source(
        self,
        fake_fs: FakeFileSystemService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """An explicit target equal to the source is not an eligible target."""
        bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_bundle",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="transcript",
        )
        bundle_cache = _bundle_cache(bundle)

        result = BundleActionExecutor(bundle_cache).execute(
            MergeAction(source_bundle_id=bundle.bundle_id, target=BundleTarget(bundle_id=bundle.bundle_id)),
            HttpActionOrigin(),
        )

        assert isinstance(result, ActionFailed)
        assert result.error.code == "target_not_found"
        assert fake_fs.directory_exists(bundle.get_bundle_dir())

    def test_previous_bundle_is_never_the_source_itself(
        self,
        fake_config: TranscribeConfig,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """The chronological search skips any bundle carrying the source's identity, even an earlier one."""
        bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_bundle",
            audio_filename="Recording 20250115090000.mp3",
            bundle_date=datetime(2025, 1, 15, 9, tzinfo=fake_config.general.timezone),
            transcript_text="transcript",
        )
        # An earlier stale view of the same bundle (same identity), which the
        # date check alone would accept as the previous bundle.
        earlier_view = transcribe_bundle_factory(
            bundle_name="2025-01-15_earlier-view",
            audio_filename="Recording 20250115080000.mp3",
            bundle_date=datetime(2025, 1, 15, 8, tzinfo=fake_config.general.timezone),
            transcript_text="transcript",
            bundle_id=bundle.bundle_id,
        )

        assert TranscribeBundle.find_previous_bundle(bundle, [bundle, earlier_view]) is None

    def test_merge_copies_source_commands_when_target_has_none(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        fake_audio_service: FakeAudioService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Verify source commands are copied when the target bundle has no commands."""
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115010000.mp3",
            transcript_text="transcribed",
        )
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_meeting",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="transcribed",
            commands=["merge", "do something"],
        )
        assert current_bundle.commands
        bundle_cache = _bundle_cache(current_bundle, previous_bundle)

        previous_bundle_dir = previous_bundle.get_bundle_dir()
        current_bundle_dir = current_bundle.get_bundle_dir()

        merge_cmd = current_bundle.commands.commands[0]
        other_cmd = current_bundle.commands.commands[1]
        _execute_previous_merge(current_bundle, fake_config, bundle_cache, merge_cmd)

        assert not fake_fs.directory_exists(current_bundle_dir)

        merged_bundle = TranscribeBundle.from_existing_directory(
            existing_dir=previous_bundle_dir,
            config=fake_config,
            fs_service=fake_fs,
            audio_service=fake_audio_service,
        )

        # Target had no commands; source commands are copied over and preserved.
        assert merged_bundle.commands is not None
        commands = merged_bundle.commands.commands
        assert [cmd.text for cmd in commands] == [merge_cmd.text, other_cmd.text]
        # Mutation preserves unresolved commands. The request lifecycle writes
        # the terminal receipt after the executor returns.
        assert commands[0].resolution is None
        assert commands[1].resolution is None

    def test_merge_removes_failure_marker_on_success(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """On a successful merge, the _merge_failed.md cue is cleared."""
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115010000.mp3",
        )
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_meeting",
            audio_filename="Recording 20250115090000.mp3",
            commands=["merge"],
        )
        assert current_bundle.commands
        bundle_cache = _bundle_cache(current_bundle, previous_bundle)
        previous_bundle_dir = previous_bundle.get_bundle_dir()

        _execute_previous_merge(current_bundle, fake_config, bundle_cache, current_bundle.commands.commands[0])

        assert not fake_fs.file_exists(previous_bundle_dir / MERGE_FAILED_FILENAME)

    def test_merge_leaves_marker_and_source_on_failure(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """A failed merge keeps the source bundle (and its audio) and writes a failure cue.

        The merge command must remain unresolved, so the merge stays retryable.
        """
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115010000.mp3",
            transcript_text="transcribed",
        )
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_meeting",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="transcribed",
            commands=["merge"],
        )
        assert current_bundle.commands
        bundle_cache = _bundle_cache(current_bundle, previous_bundle)

        previous_bundle_dir = previous_bundle.get_bundle_dir()
        current_bundle_dir = current_bundle.get_bundle_dir()

        # Make the target metadata write fail to simulate a mid-merge crash.
        original_write = fake_fs.write_file

        def _failing_write(path: Path, content: str) -> None:
            if path.name == "_metadata.md":
                msg = "simulated metadata write failure"
                raise OSError(msg)
            original_write(path, content)

        fake_fs.write_file = _failing_write  # type: ignore[method-assign]

        # The merge aborts; the original exception propagates.
        with pytest.raises(OSError, match="simulated metadata write failure"):
            _execute_previous_merge(current_bundle, fake_config, bundle_cache, current_bundle.commands.commands[0])

        # Source bundle (and its audio) is preserved and retryable.
        assert fake_fs.directory_exists(current_bundle_dir)
        assert fake_fs.file_exists(current_bundle_dir / "Recording 20250115090000.mp3")
        # Failure cue is present in BOTH the target and the source bundle.
        assert fake_fs.file_exists(previous_bundle_dir / MERGE_FAILED_FILENAME)
        assert fake_fs.file_exists(current_bundle_dir / MERGE_FAILED_FILENAME)
        # Merge command remains unresolved, so the merge can be retried.
        assert current_bundle.commands is not None
        assert current_bundle.commands.commands[0].resolution is None

        # A subsequent merge attempt into the same (marked) target is blocked, so the
        # system does not auto-retry against a potentially inconsistent target.
        with pytest.raises(MergeBlockedException):
            _execute_previous_merge(current_bundle, fake_config, bundle_cache, current_bundle.commands.commands[0])
        # The markers are still present after the blocked attempt.
        assert fake_fs.file_exists(previous_bundle_dir / MERGE_FAILED_FILENAME)
        assert fake_fs.file_exists(current_bundle_dir / MERGE_FAILED_FILENAME)

        # A subsequent merge attempt into the same (marked) target is blocked, so the
        # system does not auto-retry against a potentially inconsistent target.
        with pytest.raises(MergeBlockedException):
            _execute_previous_merge(current_bundle, fake_config, bundle_cache, current_bundle.commands.commands[0])
        # The marker is still present after the blocked attempt.
        assert fake_fs.file_exists(previous_bundle_dir / MERGE_FAILED_FILENAME)

    def test_merge_blocks_further_bundle_merging_into_failed_target(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Both source and target markers block retries, independent of bundle order.

        A failed merge writes a marker into BOTH bundles. The source marker protects
        the source even when it later becomes the target of a newer bundle (i.e. its
        resolved predecessor shifts), which the target-only marker would miss.
        """
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115010000.mp3",
            transcript_text="transcribed",
        )
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_meeting",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="transcribed",
            commands=["merge"],
        )
        assert current_bundle.commands
        previous_bundle_dir = previous_bundle.get_bundle_dir()
        current_bundle_dir = current_bundle.get_bundle_dir()

        # Simulate a failed merge: markers already present in BOTH bundles.
        fake_fs.write_file(
            previous_bundle_dir / MERGE_FAILED_FILENAME,
            "Merge of 2025-01-15_meeting into 2025-01-15_previous did not complete.\n",
        )
        fake_fs.write_file(
            current_bundle_dir / MERGE_FAILED_FILENAME,
            "Merge of 2025-01-15_meeting into 2025-01-15_previous did not complete.\n",
        )

        bundle_cache = _bundle_cache(current_bundle, previous_bundle)

        # The original source retrying into the failed target is blocked.
        with pytest.raises(MergeBlockedException):
            _execute_previous_merge(current_bundle, fake_config, bundle_cache, current_bundle.commands.commands[0])

        current_bundle.commands.commands[0].resolution = MigratedCommandResolution()

        # A newer bundle merges into its immediate predecessor, which is the failed
        # source (meeting, 09:00). Because the source carries its own marker, this
        # merge is blocked too -- the target-only marker would have missed this.
        newer_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_later",
            audio_filename="Recording 20250115120000.mp3",
            transcript_text="transcribed",
            commands=["merge"],
        )
        assert newer_bundle.commands
        bundle_cache[newer_bundle.bundle_id] = newer_bundle
        with pytest.raises(MergeBlockedException):
            _execute_previous_merge(newer_bundle, fake_config, bundle_cache, newer_bundle.commands.commands[0])

        # Neither source bundle was deleted; both markers remain.
        assert fake_fs.directory_exists(current_bundle_dir)
        assert fake_fs.file_exists(previous_bundle_dir / MERGE_FAILED_FILENAME)
        assert fake_fs.file_exists(current_bundle_dir / MERGE_FAILED_FILENAME)

    def test_merge_merges_transcript_models_as_ordered_set(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        fake_audio_service: FakeAudioService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Verify models merge as an exact-match ordered set, not a substring join."""
        # These names are intentionally chosen so a substring check would wrongly dedup.
        previous_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_previous",
            audio_filename="Recording 20250115010000.mp3",
            transcript_text="previous transcript",
            transcript_model_used=["whisper", "whisper-large"],
            keep_forever=False,
            commands=["merge"],
            commands_resolved=True,
        )
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_meeting",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="current transcript",
            transcript_model_used=["whisper-large", "gpt-4o-transcribe"],
            keep_forever=False,
            commands=["merge"],
        )
        assert current_bundle.commands

        previous_bundle_dir = previous_bundle.get_bundle_dir()

        _execute_previous_merge(
            current_bundle,
            fake_config,
            _bundle_cache(current_bundle, previous_bundle),
            current_bundle.commands.commands[0],
        )

        merged_bundle = TranscribeBundle.from_existing_directory(
            existing_dir=previous_bundle_dir,
            config=fake_config,
            fs_service=fake_fs,
            audio_service=fake_audio_service,
        )

        # Per-file models: each file keeps its own model list (no cross-file dedup).
        # Previous file: ['whisper', 'whisper-large'], Current file: ['whisper-large', 'gpt-4o-transcribe']
        assert merged_bundle.metadata.audio_files[0].transcript_model_used == [
            "whisper",
            "whisper-large",
        ]
        assert merged_bundle.metadata.audio_files[1].transcript_model_used == [
            "whisper-large",
            "gpt-4o-transcribe",
        ]

    def test_merge_fails_when_previous_bundle_is_too_old(
        self,
        fake_config: TranscribeConfig,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Verify merge rejects a previous bundle that is older than the configured merge window."""
        transcribe_bundle_factory(
            bundle_name="2025-01-14_previous",
            audio_filename="Recording 20250114090000.mp3",
            bundle_date=datetime(year=2025, month=1, day=14, tzinfo=fake_config.general.timezone),
        )

        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_meeting",
            audio_filename="Recording 20250115090000.mp3",
            commands=["merge"],
        )
        assert current_bundle.commands

        merge_cmd = current_bundle.commands.commands[0]
        result = _execute_previous_merge(current_bundle, fake_config, _bundle_cache(current_bundle), merge_cmd)

        assert isinstance(result, ActionFailed)
        assert result.error.code == "target_not_found"

    def test_merge_fails_without_previous_bundle(
        self,
        fake_config: TranscribeConfig,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Verify merge raises a clear error when there is no prior bundle to merge into."""
        current_bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_meeting",
            audio_filename="curr.mp3",
            commands=["merge"],
        )

        assert current_bundle.commands
        merge_cmd = current_bundle.commands.commands[0]
        result = _execute_previous_merge(current_bundle, fake_config, _bundle_cache(current_bundle), merge_cmd)

        assert isinstance(result, ActionFailed)
        assert result.error.code == "target_not_found"

    def test_merge_preserves_manual_target_title_state(
        self,
        fake_config: TranscribeConfig,
        fake_fs: FakeFileSystemService,
        fake_audio_service: FakeAudioService,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """Merging new content does not unlock the target's explicit title."""
        target = transcribe_bundle_factory(
            bundle_name="2025-01-15_manual-target",
            audio_filename="Recording 20250115010000.mp3",
            transcript_text="transcribed",
        )
        target.metadata.bundle_title_state = BundleTitleState.MANUAL
        source = transcribe_bundle_factory(
            bundle_name="2025-01-15_source",
            audio_filename="Recording 20250115090000.mp3",
            transcript_text="transcribed",
            commands=["merge"],
        )
        assert source.commands is not None

        _execute_previous_merge(source, fake_config, _bundle_cache(target, source), source.commands.commands[0])

        reloaded_target = TranscribeBundle.from_existing_directory(
            target.get_bundle_dir(),
            fake_config,
            fake_fs,
            fake_audio_service,
        )
        assert reloaded_target.metadata.bundle_title_state is BundleTitleState.MANUAL


class TestSetTitleActionExecutor:
    """Tests for applying a title action to a bundle."""

    def test_executor_applies_manual_normalized_title(
        self,
        transcribe_bundle_factory: TranscribeBundleFactory,
    ) -> None:
        """The executor delegates normalization and persists manual provenance."""
        bundle = transcribe_bundle_factory(
            bundle_name="2025-01-15_recording",
            audio_filename="recording.mp3",
        )
        bundle_cache = _bundle_cache(bundle)

        BundleActionExecutor(bundle_cache).execute(
            SetTitleAction(
                bundle_id=bundle.bundle_id,
                title="  Quarterly / Planning  ",
            ),
            HttpActionOrigin(),
        )

        assert bundle.bundle_name.endswith("Quarterly Planning")
        assert bundle.metadata.bundle_title_state is BundleTitleState.MANUAL
