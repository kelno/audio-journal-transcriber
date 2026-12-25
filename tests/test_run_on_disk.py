"""Whole runs on real files: what a run leaves on disk, and what the next one makes of it."""

import contextlib
import errno
import os
import re
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, override

import pytest

from tests.fake_ai_manager import FakeAIManager
from tests.fake_audio_service import FakeAudioService
from transcriber.actions.action import Action, BundleTarget, DeleteAction, MergeAction, SetTitleAction
from transcriber.actions.action_request import ActionRequest, HttpActionOrigin
from transcriber.audio_transcriber import AudioTranscriber
from transcriber.bundle_title import BundleTitleState
from transcriber.commands.command_handlers import merge_bundles
from transcriber.commands.command_interpretation import (
    ArgumentlessCommandInterpretation,
    CommandInterpretation,
    SetTitleCommandArguments,
    SetTitleCommandInterpretation,
)
from transcriber.commands.command_type import CommandType
from transcriber.config import TranscribeConfig
from transcriber.constants import (
    ARCHIVED_AUDIO_FILENAME,
    COMMANDS_FILENAME,
    CUSTOM_CONTEXT_FILENAME,
    MERGE_FAILED_FILENAME,
    METADATA_FILENAME,
    MULTIPLE_TRANSCRIPTS_SEPARATOR,
    SUMMARY_FILENAME,
    TRANSCRIPT_FILENAME,
)
from transcriber.exception import MergeRefusedException
from transcriber.files.commands_file import CommandsFile
from transcriber.files.file_system import RealFileSystemService
from transcriber.files.metadata import AudioFileMeta
from transcriber.transcribe_bundle import TranscribeBundle

if TYPE_CHECKING:
    from collections.abc import Callable

FIRST = "2026-12-01 08.00.00"
SECOND = "2026-12-01 09.00.00"
THIRD = "2026-12-01 10.00.00"

MERGE = ArgumentlessCommandInterpretation(command_type=CommandType.MERGE)
DELETE = ArgumentlessCommandInterpretation(command_type=CommandType.DELETE)


def set_title(title: str) -> CommandInterpretation:
    """Return the interpretation of a spoken title."""
    return SetTitleCommandInterpretation(command_type=CommandType.SET_TITLE, arguments=SetTitleCommandArguments(title=title))


class ScriptedAIManager(FakeAIManager):
    """Transcribes each recording as its own name, and finds in it the commands it was given."""

    def __init__(self) -> None:
        """Start with no commands and every service working."""
        super().__init__()
        self.commands: dict[str, list[CommandInterpretation]] = {}
        self.chat_down: bool = False
        self.extraction_fails_for: str | None = None
        self.before_summary: Callable[[], None] = lambda: None
        self.before_interpretation: Callable[[], None] = lambda: None

    @override
    def transcribe_audio(self, audio_path: Path) -> str:
        assert audio_path.exists()
        self.transcribed_files.append(audio_path)
        return f"words of {audio_path.stem}"

    @override
    def extract_raw_commands(self, text: str, bundle_name: str) -> list[str]:
        if self.extraction_fails_for is not None and self.extraction_fails_for in text:
            msg = "the chat model is away"
            raise TimeoutError(msg)
        return [f"{name}#{index}" for name, commands in self.commands.items() if name in text for index in range(len(commands))]

    @override
    def interpret_command(self, command_string: str) -> CommandInterpretation:
        if self.chat_down:
            msg = "the chat model is away"
            raise TimeoutError(msg)
        self.before_interpretation()
        name, index = command_string.split("#")
        return self.commands[name][int(index)]

    @override
    def get_ai_summary(self, transcript: str, record_context: str | None = None) -> str:
        self.before_summary()
        self.summarized_transcripts.append(transcript)
        return "a summary"

    @override
    def get_bundle_name_summary(self, summary: str) -> str:
        return "Generated"


class Store:
    """A transcriber over real folders, with what the tests ask of it."""

    def __init__(self, config: TranscribeConfig) -> None:
        """Create the input and store folders."""
        config.general.input_dir.mkdir()
        config.general.store_dir.mkdir()
        self.config: TranscribeConfig = config
        self.ai: ScriptedAIManager = ScriptedAIManager()
        self.fs: RealFileSystemService = RealFileSystemService(config)
        self.audio: FakeAudioService = FakeAudioService()
        self.transcriber: AudioTranscriber = AudioTranscriber(
            dry_run=False,
            ai_manager=self.ai,
            config=config,
            fs_service=self.fs,
            audio_service=self.audio,
        )

    def record(self, name: str, *commands: CommandInterpretation) -> None:
        """Drop a recording in the input folder, holding these spoken commands."""
        path = self.config.general.input_dir / f"{name}.m4a"
        _ = path.write_bytes(b"audio")
        self.audio.set_audio_duration(path, 60.0)
        self.ai.commands[name] = list(commands)

    def run(self) -> list[str]:
        """Run once and return why each bundle left unfinished is so."""
        return [unfinished.reason for unfinished in self.transcriber.run()]

    def bundles(self) -> list[TranscribeBundle]:
        """Return the bundles on disk, oldest first."""
        loaded = TranscribeBundle.gather_existing_bundles(
            self.config.general.store_dir,
            dry_run=True,
            cleanup_bundle=False,
            config=self.config,
            fs_service=self.fs,
            audio_service=self.audio,
        )
        return sorted(loaded.values(), key=lambda bundle: bundle.get_bundle_date())

    def submit(self, action: Action) -> str:
        """Submit an action as the HTTP API does and return its request ID."""
        return self.transcriber.action_runtime.service.submit(action, HttpActionOrigin()).request_id

    def request(self, request_id: str) -> ActionRequest:
        """Return a request's saved state."""
        request = self.transcriber.action_runtime.service.get_request(request_id)
        assert request is not None
        return request


@pytest.fixture
def store(fake_config: TranscribeConfig) -> Store:
    """An empty store, ready to record into."""
    return Store(fake_config)


def _text(bundle: TranscribeBundle, filename: str) -> str:
    return (bundle.get_bundle_dir() / filename).read_text(encoding="utf-8")


def _two_recordings(store: Store) -> list[TranscribeBundle]:
    store.record(FIRST)
    store.record(SECOND)
    assert store.run() == []
    return store.bundles()


def _submit_merge(store: Store, source: TranscribeBundle, target: TranscribeBundle) -> str:
    return store.submit(MergeAction(source_bundle_id=source.bundle_id, target=BundleTarget(bundle_id=target.bundle_id)))


class TestTitleThenMerge:
    """A title change moves the bundle's folder, and other work can follow in the same run."""

    def test_renamed_bundle_merges_in_the_same_run(self, store: Store) -> None:
        """Both requests were waiting when the run started, as when they come in during a long one."""
        store.record(FIRST)
        store.record(SECOND)
        assert store.run() == []
        first, second = store.bundles()
        _ = store.submit(SetTitleAction(bundle_id=second.bundle_id, title="Renamed"))
        merge = store.submit(MergeAction(source_bundle_id=second.bundle_id, target=BundleTarget(bundle_id=first.bundle_id)))

        assert store.run() == []

        assert store.request(merge).status == "succeeded"
        (merged,) = store.bundles()
        assert [path.stem for path in merged.source_audios] == [FIRST, SECOND]

    @pytest.mark.parametrize("title", ["???", " . "])
    def test_title_without_a_usable_character_is_a_plain_failure(self, store: Store, title: str) -> None:
        """Nothing changed, so nobody has to inspect anything, and the recording's summary still comes."""
        store.record(FIRST, set_title(title))

        assert store.run() == []

        (bundle,) = store.bundles()
        assert bundle.summary is not None
        request = store.request(store.submit(SetTitleAction(bundle_id=bundle.bundle_id, title=title)))
        assert store.run() == []
        finished = store.request(request.request_id)
        assert finished.error is not None
        assert (finished.status, finished.error.code) == ("failed", "invalid_title")


class TestMergeGuard:
    """Merges that would lose something are refused before anything changes."""

    @pytest.mark.parametrize("pending", [DELETE, MERGE])
    def test_target_with_a_pending_command_is_not_merged_into(self, store: Store, pending: CommandInterpretation) -> None:
        """The target's own "delete" would take the merged-in recording with it, and its own "merge" would be dropped."""
        store.record(FIRST, pending)
        store.record(SECOND)
        # The first recording's command waits to be interpreted, while the second has none.
        store.ai.chat_down = True
        _ = store.run()
        first = store.bundles()[0]
        second = next(bundle for bundle in store.bundles() if bundle.bundle_id != first.bundle_id)

        merge = store.submit(MergeAction(source_bundle_id=second.bundle_id, target=BundleTarget(bundle_id=first.bundle_id)))
        _ = store.run()

        error = store.request(merge).error
        assert error is not None
        assert error.code == "merge_refused"
        assert second.bundle_id in {bundle.bundle_id for bundle in store.bundles()}

    def test_source_audio_gone_since_loading_is_refused_untouched(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
        """A sync tool can remove a file during a run; finding out half way would leave both bundles marked as failed."""
        store.record(FIRST)
        store.record(SECOND)
        assert store.run() == []
        first, second = store.bundles()
        merge = store.submit(MergeAction(source_bundle_id=second.bundle_id, target=BundleTarget(bundle_id=first.bundle_id)))
        gather = store.transcriber.gather_bundles

        def gather_then_lose_audio(input_dir: Path, store_dir: Path) -> dict[str, TranscribeBundle]:
            bundles = gather(input_dir, store_dir)
            second.source_audios[0].unlink()
            return bundles

        monkeypatch.setattr(store.transcriber, "gather_bundles", gather_then_lose_audio)
        _ = store.run()

        error = store.request(merge).error
        assert error is not None
        assert error.code == "merge_refused"
        assert _text(store.bundles()[0], TRANSCRIPT_FILENAME) == f"words of {FIRST}"
        assert not list(store.config.general.store_dir.glob(f"*/{MERGE_FAILED_FILENAME}"))


    @pytest.mark.parametrize("content", [None, ""], ids=["gone", "empty"])
    @pytest.mark.parametrize("side", [0, 1], ids=["target", "source"])
    def test_transcript_gone_since_loading_is_refused(
        self, store: Store, monkeypatch: pytest.MonkeyPatch, side: int, content: str | None,
    ) -> None:
        """With the audio archived, the text in the transcript is the only one left, and a sync tool may bring the file back."""
        bundles = _two_recordings(store)
        lost = bundles[side]
        lost.source_audios[0].unlink()
        merge = _submit_merge(store, bundles[1], bundles[0])
        gather = store.transcriber.gather_bundles

        def gather_then_lose_transcript(input_dir: Path, store_dir: Path) -> dict[str, TranscribeBundle]:
            loaded = gather(input_dir, store_dir)
            path = lost.get_bundle_dir() / TRANSCRIPT_FILENAME
            if content is None:
                path.unlink()
            else:
                _ = path.write_text(content, encoding="utf-8")
            return loaded

        monkeypatch.setattr(store.transcriber, "gather_bundles", gather_then_lose_transcript)
        _ = store.run()

        error = store.request(merge).error
        assert error is not None
        assert error.code == "merge_refused"
        assert len(store.bundles()) == 2

    @pytest.mark.parametrize("side", [0, 1], ids=["target", "source"])
    def test_commands_never_extracted_are_not_lost(self, store: Store, side: int) -> None:
        """What was said in that recording isn't known yet, and might be a "delete"."""
        names = [FIRST, SECOND]
        for index, name in enumerate(names):
            store.record(name, *([DELETE] if index == side else []))
        store.ai.extraction_fails_for = names[side]
        _ = store.run()
        first, second = store.bundles()

        merge = _submit_merge(store, second, first)
        _ = store.run()

        error = store.request(merge).error
        assert error is not None
        assert error.code == "merge_refused"
        store.ai.extraction_fails_for = None
        assert store.run() == []
        assert [path.stem for path in store.bundles()[0].source_audios] == [names[1 - side]]
        assert len(store.bundles()) == 1

    def test_old_bundles_whose_commands_can_no_longer_be_extracted_merge(self, store: Store) -> None:
        """Commands are only looked for while the audio is there, so waiting for them would refuse the merge for good."""
        first, second = _two_recordings(store)
        for bundle in (first, second):
            bundle.source_audios[0].unlink()
            (bundle.get_bundle_dir() / COMMANDS_FILENAME).unlink()

        merge = _submit_merge(store, second, first)
        _ = store.run()

        assert store.request(merge).status == "succeeded"

    def test_archived_audio_of_the_same_name_stays_listed(self, store: Store) -> None:
        """The merged bundle would look complete otherwise, and a redo would drop the archived recording's text."""
        first, second = _two_recordings(store)
        for bundle, model in ((first, "one"), (second, "two")):
            bundle.source_audios[0].unlink()
            bundle.metadata.audio_files = [AudioFileMeta(filename="Voice.m4a", transcript_model_used=[model])]
            bundle.write_metadata()

        _ = _submit_merge(store, second, first)
        _ = store.run()

        (merged,) = store.bundles()
        listed = [(audio.filename, audio.transcript_model_used) for audio in merged.metadata.audio_files]
        assert listed == [("Voice.m4a", ["one"]), ("Voice_1.m4a", ["two"])]


class TestInterruptedMerge:
    """A merge that stopped half way waits for a person, and only the merge does."""

    @pytest.fixture(params=[False, True], ids=["listed in order", "listed in reverse"])
    def listing(self, request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
        """Fix the order folders are listed in, which differs between file systems."""
        real = RealFileSystemService.list_directory

        def list_directory(fs_service: RealFileSystemService, path: Path) -> list[Path]:
            return sorted(real(fs_service, path), reverse=bool(request.param))

        monkeypatch.setattr(RealFileSystemService, "list_directory", list_directory)

    @pytest.mark.usefixtures("listing")
    @pytest.mark.parametrize("stop", [OSError, KeyboardInterrupt], ids=["error", "killed"])
    def test_both_bundles_go_on_without_it(self, store: Store, monkeypatch: pytest.MonkeyPatch, stop: type[BaseException]) -> None:
        """The blocked result reaches the source's own command file, and its other commands never act on the target."""
        store.record(FIRST)
        store.record(SECOND, MERGE, set_title("Wanted for the second"))

        def stop_there(source: Path, destination: Path) -> None:
            msg = f"stopped moving {source} to {destination}"
            raise stop(msg)

        with monkeypatch.context() as patch:
            # Creating the bundles moves files too, so only the merge's moves are stopped.
            store.ai.before_interpretation = lambda: patch.setattr(store.fs, "move_file", stop_there)
            with contextlib.suppress(KeyboardInterrupt):
                _ = store.run()
        store.ai.before_interpretation = lambda: None

        _ = store.run()
        _ = store.run()

        assert store.run() == []
        first, second = store.bundles()
        assert first.summary is not None
        assert second.summary is not None
        assert "Wanted" not in first.bundle_name
        assert second.bundle_name.endswith("Wanted for the second")

    @pytest.mark.parametrize("archived", [False, True], ids=["target's audio present", "target's audio archived"])
    @pytest.mark.parametrize("stop_at", ["text", "audio", "commands"])
    def test_merging_again_completes_it(self, store: Store, monkeypatch: pytest.MonkeyPatch, stop_at: str, archived: bool) -> None:
        """Once the markers are removed, as the docs say, each recording is in the bundle once, wherever the first try stopped."""
        first, second = _two_recordings(store)
        _ = (second.get_bundle_dir() / CUSTOM_CONTEXT_FILENAME).write_text("for Alice", encoding="utf-8")
        if archived:
            first.source_audios[0].unlink()
        real_move, real_write = store.fs.move_file, store.fs.write_file

        def move(source: Path, destination: Path) -> None:
            if stop_at == "text":
                raise KeyboardInterrupt
            real_move(source, destination)
            if stop_at == "audio":
                raise KeyboardInterrupt

        def write(path: Path, content: str) -> None:
            if path.name == COMMANDS_FILENAME:
                raise KeyboardInterrupt
            real_write(path, content)

        _ = _submit_merge(store, second, first)
        with monkeypatch.context() as patch, contextlib.suppress(KeyboardInterrupt):
            patch.setattr(store.fs, "move_file", move)
            patch.setattr(store.fs, "write_file", write)
            _ = store.run()
        _ = store.run()
        for marker in store.config.general.store_dir.glob(f"*/{MERGE_FAILED_FILENAME}"):
            marker.unlink()
        _ = store.run()
        first, second = store.bundles()
        merge = _submit_merge(store, second, first)
        assert store.run() == []

        assert store.request(merge).status == "succeeded"
        (merged,) = store.bundles()
        assert _text(merged, TRANSCRIPT_FILENAME).split(MULTIPLE_TRANSCRIPTS_SEPARATOR) == [f"words of {FIRST}", f"words of {SECOND}"]
        assert _text(merged, CUSTOM_CONTEXT_FILENAME).count("for Alice") == 1
        assert [audio.filename for audio in merged.metadata.audio_files if SECOND in audio.filename] == [f"{SECOND}.m4a"]
        assert len(merged.metadata.audio_files) == 2


class TestAroundAStoppedMerge:
    """Its record is what lets a second try finish it, so nothing else may take its place."""

    @pytest.fixture
    def stopped(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> list[TranscribeBundle]:
        """Return three bundles, after the merge of the second into the first stopped and its markers were deleted."""
        store.record(THIRD)
        _ = _two_recordings(store)
        bundles = store.bundles()

        def move(_source: Path, _destination: Path) -> None:
            raise KeyboardInterrupt

        _ = _submit_merge(store, bundles[1], bundles[0])
        with monkeypatch.context() as patch, contextlib.suppress(KeyboardInterrupt):
            patch.setattr(store.fs, "move_file", move)
            _ = store.run()
        for marker in store.config.general.store_dir.glob(f"*/{MERGE_FAILED_FILENAME}"):
            marker.unlink()
        return bundles

    @pytest.mark.parametrize(("source", "target"), [(2, 0), (0, 2), (0, 1)], ids=["into it", "from it", "the other way round"])
    def test_other_merges_wait_for_it(self, store: Store, stopped: list[TranscribeBundle], source: int, target: int) -> None:
        """The first bundle already holds the second's text, which would end up there twice."""
        other = _submit_merge(store, stopped[source], stopped[target])
        _ = store.run()
        error = store.request(other).error
        assert error is not None
        assert error.code == "merge_refused"

        again = _submit_merge(store, stopped[1], stopped[0])
        after = _submit_merge(store, stopped[2], stopped[0])
        assert store.run() == []

        assert (store.request(again).status, store.request(after).status) == ("succeeded", "succeeded")
        (merged,) = store.bundles()
        assert _text(merged, TRANSCRIPT_FILENAME).split(MULTIPLE_TRANSCRIPTS_SEPARATOR) == [f"words of {name}" for name in (FIRST, SECOND, THIRD)]
        assert [audio.filename for audio in merged.metadata.audio_files] == [f"{name}.m4a" for name in (FIRST, SECOND, THIRD)]

    def test_deleting_the_other_bundle_gives_it_up(self, store: Store, stopped: list[TranscribeBundle]) -> None:
        """There is then nothing left to finish, so the first bundle can merge again."""
        _ = store.submit(DeleteAction(bundle_id=stopped[1].bundle_id))
        merge = _submit_merge(store, stopped[2], stopped[0])
        _ = store.run()

        assert store.request(merge).status == "succeeded"


    @pytest.mark.parametrize(("source", "target"), [(1, 2), (2, 1)], ids=["from its source", "into its source"])
    def test_its_source_waits_too(self, store: Store, stopped: list[TranscribeBundle], source: int, target: int) -> None:
        """Its text is in the first bundle already, so it would be split from its audio, or repeated."""
        other = _submit_merge(store, stopped[source], stopped[target])
        _ = store.run()

        error = store.request(other).error
        assert error is not None
        assert error.code == "merge_refused"
        assert len(store.bundles()) == 3

    def test_the_bundle_it_merges_into_is_not_deleted(self, store: Store, stopped: list[TranscribeBundle]) -> None:
        """It may hold the second bundle's only audio."""
        delete = store.submit(DeleteAction(bundle_id=stopped[0].bundle_id))
        _ = store.run()

        error = store.request(delete).error
        assert error is not None
        assert error.code == "delete_refused"
        assert stopped[0].bundle_id in {bundle.bundle_id for bundle in store.bundles()}

        assert store.run() == []
        _ = _submit_merge(store, stopped[1], stopped[0])
        delete = store.submit(DeleteAction(bundle_id=stopped[0].bundle_id))
        _ = store.run()
        assert store.request(delete).status == "succeeded"


class TestMergeFromAnOldLoad:
    """The review script loads the store, then waits for a person while the transcriber goes on."""

    @pytest.mark.parametrize("changed", [0, 1], ids=["target", "source"])
    def test_bundle_merged_into_meanwhile(self, store: Store, changed: int) -> None:
        """Writing back what was loaded would unlist the audio that joined it, or remove it with the folder."""
        store.record(THIRD, set_title("Third"))
        store.record(FIRST, set_title("First"))
        store.record(SECOND, set_title("Second"))
        assert store.run() == []
        loaded = store.bundles()
        _ = _submit_merge(store, loaded[2], loaded[changed])
        assert store.run() == []
        before = [(bundle.bundle_id, bundle.metadata, bundle.source_audios) for bundle in store.bundles()]

        with pytest.raises(MergeRefusedException, match="changed since it was loaded"):
            _ = merge_bundles(loaded[1], loaded[0], {bundle.bundle_id: bundle for bundle in loaded})

        assert [(bundle.bundle_id, bundle.metadata, bundle.source_audios) for bundle in store.bundles()] == before

    @pytest.mark.parametrize("filename", [METADATA_FILENAME, COMMANDS_FILENAME])
    def test_file_changed_meanwhile(self, store: Store, filename: str) -> None:
        """The listing and the commands are written back whole."""
        first, second = _two_recordings(store)
        path = first.get_bundle_dir() / filename
        if filename == METADATA_FILENAME:
            first.metadata.audio_files.append(AudioFileMeta(filename="archived.m4a"))
            first.write_metadata()
            _ = first.metadata.audio_files.pop()
        else:
            CommandsFile.from_command_list(["delete"]).write(path.parent, store.fs)

        with pytest.raises(MergeRefusedException, match="changed since it was loaded"):
            _ = merge_bundles(second, first, {first.bundle_id: first, second.bundle_id: second})

    def test_unreadable_commands_are_a_refusal(self, store: Store) -> None:
        """Nothing changed, so nobody has to inspect anything."""
        first, second = _two_recordings(store)
        _ = (first.get_bundle_dir() / COMMANDS_FILENAME).write_text("- {", encoding="utf-8")

        with pytest.raises(MergeRefusedException, match="can't be read"):
            _ = merge_bundles(second, first, {first.bundle_id: first, second.bundle_id: second})

    @pytest.mark.parametrize("side", [0, 1], ids=["target", "source"])
    def test_command_without_an_id_is_no_change(self, store: Store, side: int) -> None:
        """Old files have such commands, which get a new ID at each load."""
        store.record(FIRST, set_title("First"))
        store.record(SECOND, set_title("Second"))
        assert store.run() == []
        path = store.bundles()[side].get_bundle_dir() / COMMANDS_FILENAME
        without_id, count = re.subn(r"^- id: \w+\n  ", "- ", path.read_text(encoding="utf-8"), flags=re.MULTILINE)
        assert count == 1
        _ = path.write_text(without_id, encoding="utf-8")
        first, second = store.bundles()

        merge = _submit_merge(store, second, first)
        _ = store.run()

        assert store.request(merge).status == "succeeded"

    def test_audio_added_during_the_run(self, store: Store) -> None:
        """It isn't in the merge, so it would be deleted with the source's folder."""
        store.record(FIRST)
        assert store.run() == []
        store.record(SECOND, MERGE)
        late = "2026-12-01 09.30.00.m4a"

        def add() -> None:
            (directory,) = store.config.general.store_dir.glob("*09.00*")
            _ = (directory / late).write_bytes(b"late")

        store.ai.before_interpretation = add
        _ = store.run()

        assert [path.name for path in store.bundles()[1].source_audios] == [f"{SECOND}.m4a", late]


def test_merge_is_done_once_its_source_is_removed(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """Failing to clear its record changes nothing, and a marker would ask to merge a bundle that is gone."""
    first, second = _two_recordings(store)
    write = store.fs.write_file

    def disk_full_at_the_end(path: Path, content: str) -> None:
        if path.name == METADATA_FILENAME and not second.get_bundle_dir().exists():
            raise OSError(errno.ENOSPC, "No space left on device")
        write(path, content)

    merge = _submit_merge(store, second, first)
    monkeypatch.setattr(store.fs, "write_file", disk_full_at_the_end)
    _ = store.run()

    assert store.request(merge).status == "succeeded"
    assert not list(store.config.general.store_dir.glob(f"*/{MERGE_FAILED_FILENAME}"))


class TestMergingRecordingsOfTheSameName:
    """Undated names repeat, so the names listed must tell the two recordings apart, or one's text could be redone without it."""

    NAME: str = "Voice"

    def _pair(self, store: Store, monkeypatch: pytest.MonkeyPatch, texts: tuple[str, str]) -> list[TranscribeBundle]:
        remaining = iter(texts)
        with monkeypatch.context() as patch:
            patch.setattr(store.ai, "transcribe_audio", lambda _path: next(remaining))  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
            for hour in (8, 9):
                store.record(self.NAME)
                recorded_at = datetime(2026, 12, 1, hour, tzinfo=store.config.general.timezone).timestamp()
                os.utime(store.config.general.input_dir / f"{self.NAME}.m4a", (recorded_at, recorded_at))
                assert store.run() == []
        return store.bundles()

    def test_same_words_are_two_recordings(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
        """Nothing was interrupted, so the same text twice is no sign of an earlier merge."""
        first, second = self._pair(store, monkeypatch, ("ok", "ok"))
        first.source_audios[0].unlink()
        _ = _submit_merge(store, second, first)
        assert store.run() == []

        (merged,) = store.bundles()
        assert _text(merged, TRANSCRIPT_FILENAME) == f"ok{MULTIPLE_TRANSCRIPTS_SEPARATOR}ok"
        assert [path.name for path in merged.source_audios] == ["Voice_1.m4a"]
        assert {audio.filename for audio in merged.metadata.audio_files} == {"Voice.m4a", "Voice_1.m4a"}

    @pytest.mark.parametrize("archived", [None, 0, 1], ids=["both present", "target archived", "source archived"])
    @pytest.mark.parametrize("stop_at", ["listing", "summary", "move"])
    def test_finishing_a_stopped_merge(self, store: Store, monkeypatch: pytest.MonkeyPatch, stop_at: str, archived: int | None) -> None:
        """The second try uses the names the first one chose, wherever it stopped."""
        bundles = self._pair(store, monkeypatch, ("one", "two"))
        if archived is not None:
            bundles[archived].source_audios[0].unlink()
        real_write, real_delete = store.fs.write_file, store.fs.delete_file

        def write(path: Path, content: str) -> None:
            real_write(path, content)
            if stop_at == "listing" and path.name == METADATA_FILENAME:
                raise KeyboardInterrupt

        def delete(path: Path) -> None:
            if stop_at == "summary" and path.name == SUMMARY_FILENAME:
                raise KeyboardInterrupt
            real_delete(path)

        def move(_source: Path, _destination: Path) -> None:
            raise KeyboardInterrupt

        _ = _submit_merge(store, bundles[1], bundles[0])
        with monkeypatch.context() as patch, contextlib.suppress(KeyboardInterrupt):
            patch.setattr(store.fs, "write_file", write)
            patch.setattr(store.fs, "delete_file", delete)
            if stop_at == "move":
                patch.setattr(store.fs, "move_file", move)
            _ = store.run()
        for marker in store.config.general.store_dir.glob(f"*/{MERGE_FAILED_FILENAME}"):
            marker.unlink()
        # With the source archived, no audio moves, so there is nothing left to finish.
        if len(store.bundles()) == 2:
            _ = _submit_merge(store, bundles[1], bundles[0])
        assert store.run() == []

        (merged,) = store.bundles()
        assert _text(merged, TRANSCRIPT_FILENAME) == f"one{MULTIPLE_TRANSCRIPTS_SEPARATOR}two"
        assert sorted(audio.filename for audio in merged.metadata.audio_files) == ["Voice.m4a", "Voice_1.m4a"]
        present = {None: ["Voice.m4a", "Voice_1.m4a"], 0: ["Voice_1.m4a"], 1: ["Voice.m4a"]}[archived]
        assert [path.name for path in merged.source_audios] == present
        assert "unfinished_merge" not in _text(merged, METADATA_FILENAME)


class TestEditsMadeDuringARun:
    """A run lasts minutes, and the store is synced: what a person changes meanwhile is kept."""

    def test_keep_forever_set_during_the_summary(self, store: Store) -> None:
        """Losing it would let the archiver take the audio later."""
        store.record(FIRST)

        def mark() -> None:
            (metadata,) = store.config.general.store_dir.glob(f"2*/{METADATA_FILENAME}")
            _ = metadata.write_text(metadata.read_text(encoding="utf-8").replace("keep_forever: false", "keep_forever: true"), "utf-8")

        store.ai.before_summary = mark
        assert store.run() == []

        assert store.bundles()[0].metadata.keep_forever

    def test_texts_edited_before_a_merge(self, store: Store) -> None:
        """The merge joins the texts as they are on disk, not as they were when the run began."""
        store.record(FIRST)
        assert store.run() == []
        (first,) = store.bundles()
        store.record(SECOND, MERGE)

        def edit() -> None:
            _ = (first.get_bundle_dir() / TRANSCRIPT_FILENAME).write_text("corrected by hand", encoding="utf-8")
            _ = (first.get_bundle_dir() / CUSTOM_CONTEXT_FILENAME).write_text("for Alice", encoding="utf-8")

        store.ai.before_interpretation = edit
        assert store.run() == []

        (merged,) = store.bundles()
        assert _text(merged, TRANSCRIPT_FILENAME).startswith("corrected by hand")
        assert f"words of {SECOND}" in _text(merged, TRANSCRIPT_FILENAME)
        assert "for Alice" in _text(merged, CUSTOM_CONTEXT_FILENAME)


def test_many_recordings_continuing_the_same_one_finish_in_one_run(store: Store) -> None:
    """Each merge removes a bundle, so they can't loop, however many there are."""
    store.record("2026-12-01 08.00.00")
    for minute in range(1, 8):
        store.record(f"2026-12-01 08.{minute:02d}.00", MERGE)

    assert store.run() == []

    (merged,) = store.bundles()
    assert len(merged.source_audios) == 8
    assert (merged.get_bundle_dir() / SUMMARY_FILENAME).exists()


def test_deleted_bundle_leaves_nothing_to_do(store: Store) -> None:
    """A spoken delete ends the recording's work without an error."""
    store.record(THIRD)
    assert store.run() == []
    _ = store.submit(DeleteAction(bundle_id=store.bundles()[0].bundle_id))

    assert store.run() == []
    assert store.bundles() == []


class TestOddStates:
    """What a hand edit, a sync tool or a silent recording leaves must not stop everything else."""

    def test_empty_transcript_is_transcribed_again(self, store: Store) -> None:
        """The recording counts as untranscribed everywhere else, so it could never be archived or merged."""
        store.record(FIRST)
        assert store.run() == []
        path = store.bundles()[0].get_bundle_dir() / TRANSCRIPT_FILENAME
        _ = path.write_text("\n", encoding="utf-8")

        assert store.run() == []

        assert path.read_text(encoding="utf-8") == f"words of {FIRST}"

    def test_redo_keeps_listing_the_archived_audio(self, store: Store) -> None:
        """Its text isn't in the new transcript, and the listing is what tells that it's in the archive."""
        first, second = _two_recordings(store)
        _ = _submit_merge(store, second, first)
        assert store.run() == []
        (merged,) = store.bundles()
        merged.source_audios[0].unlink()
        (merged.get_bundle_dir() / TRANSCRIPT_FILENAME).unlink()

        assert store.run() == []

        (redone,) = store.bundles()
        assert _text(redone, TRANSCRIPT_FILENAME) == f"words of {SECOND}"
        listed = [(audio.filename, audio.transcript_model_used) for audio in redone.metadata.audio_files]
        assert listed == [(f"{SECOND}.m4a", [store.config.audio.model]), (f"{FIRST}.m4a", [])]

    def test_date_written_without_an_offset(self, store: Store) -> None:
        """A corrected date is usually typed without one; it means the configured time zone."""
        store.record(FIRST)
        store.record(SECOND)
        store.ai.chat_down = True
        store.ai.commands[FIRST] = store.ai.commands[SECOND] = [MERGE]
        _ = store.run()
        first = store.bundles()[0]
        metadata_path = first.get_bundle_dir() / METADATA_FILENAME
        lines = metadata_path.read_text(encoding="utf-8").splitlines()
        edited = ["bundle_date: 2026-12-01 08:30:00" if line.startswith("bundle_date") else line for line in lines]
        _ = metadata_path.write_text("\n".join(edited) + "\n", encoding="utf-8")
        store.ai.chat_down = False

        assert store.run() == []

        (merged,) = store.bundles()
        assert merged.get_bundle_date() == datetime(2026, 12, 1, 8, 30, tzinfo=store.config.general.timezone)

    def test_short_recording_that_cannot_be_removed(self, store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
        """The recordings after it are still processed."""
        store.config.general.min_length_seconds = 10.0
        store.config.general.remove_short_files = True
        store.record(FIRST)
        store.audio.set_audio_duration(store.config.general.input_dir / f"{FIRST}.m4a", 1.0)
        store.record(SECOND)

        def refuse(path: Path) -> None:
            raise PermissionError(path)

        monkeypatch.setattr(store.fs, "delete_file", refuse)

        _ = store.run()

        (bundle,) = store.bundles()
        assert bundle.source_audios[0].stem == SECOND
        assert bundle.summary is not None

    def test_bundle_whose_silent_audio_was_removed_has_nothing_left_to_do(self, store: Store) -> None:
        """It can never be named, so trying would fail at every run and end in a warning."""
        store.record(FIRST)
        assert store.run() == []
        (bundle,) = store.bundles()
        bundle.metadata.bundle_title_state = BundleTitleState.PENDING
        bundle.write_metadata()
        for name in (f"{FIRST}.m4a", TRANSCRIPT_FILENAME, SUMMARY_FILENAME):
            (bundle.get_bundle_dir() / name).unlink()

        assert store.run() == []

    def test_file_saved_with_a_byte_order_mark(self, store: Store) -> None:
        """Some Windows editors add one, which made the metadata unreadable."""
        store.record(FIRST)
        assert store.run() == []
        metadata_path = store.bundles()[0].get_bundle_dir() / METADATA_FILENAME
        _ = metadata_path.write_text(metadata_path.read_text(encoding="utf-8"), encoding="utf-8-sig")

        assert len(store.bundles()) == 1


class TestUnreadableBundles:
    """A folder the run can't load holds a recording nobody is working on, so the run names it."""

    @pytest.fixture
    def damaged(self, store: Store) -> Path:
        """Return the folder of a finished recording whose metadata no longer reads."""
        store.record(FIRST)
        assert store.run() == []
        directory = store.bundles()[0].get_bundle_dir()
        _ = (directory / METADATA_FILENAME).write_text("cut short", encoding="utf-8")
        return directory

    def test_named_by_the_run_apart_from_the_unfinished_ones(self, store: Store, damaged: Path) -> None:
        """Retrying can't repair it, so it must not slow down the retries of the others."""
        assert store.run() == []

        (unreadable,) = store.transcriber.unreadable_bundles
        assert unreadable.directory == damaged
        assert unreadable.recorded_at == datetime(2026, 12, 1, 8, 0, tzinfo=store.config.general.timezone)
        assert unreadable.reason == "unreadable folder: InvalidMetadataFileException"

    def test_forgotten_once_repaired(self, store: Store, damaged: Path) -> None:
        """Each run starts its list afresh."""
        _ = store.run()
        for path in damaged.iterdir():
            path.unlink()

        _ = store.run()

        assert store.transcriber.unreadable_bundles == []

    def test_folder_without_metadata_counts_when_it_holds_a_recording(self, store: Store) -> None:
        """A crash between moving the audio and writing the metadata leaves one."""
        directory = store.config.general.store_dir / "My folder"
        directory.mkdir()
        _ = (directory / f"{FIRST}.m4a").write_bytes(b"audio")

        _ = store.run()

        (unreadable,) = store.transcriber.unreadable_bundles
        assert unreadable.recorded_at is None

    def test_leftover_archive_note_and_other_folders_do_not_count(self, store: Store) -> None:
        """They hold no recording: the audio is in the archive, or it was never a bundle."""
        for name, filename in (("2026-12-01 08.00 Gone", ARCHIVED_AUDIO_FILENAME), ("Notes", "ideas.md")):
            directory = store.config.general.store_dir / name
            directory.mkdir()
            _ = (directory / filename).write_text("text", encoding="utf-8")

        _ = store.run()

        assert store.transcriber.unreadable_bundles == []


def test_undated_recordings_sort_by_when_they_were_made(store: Store) -> None:
    """The folder's date is the same for all of them, so it can't order them."""
    store.record(FIRST)
    assert store.run() == []
    (bundle,) = store.bundles()
    recorded_at = datetime(2026, 12, 1, 9, tzinfo=store.config.general.timezone).timestamp()
    names = ["Voice 3.m4a", "Voice 1.m4a", "Voice 2.m4a"]
    for name in names:
        path = bundle.get_bundle_dir() / name
        _ = path.write_bytes(b"audio")
        made_at = recorded_at + 60 * int(path.stem.split()[1])
        os.utime(path, (made_at, made_at))
    paths = [bundle.get_bundle_dir() / name for name in names]

    ordered = TranscribeBundle.sort_audio_files_chronologically([*paths, *bundle.source_audios], store.config, store.fs)

    assert [path.stem for path in ordered] == [FIRST, "Voice 1", "Voice 2", "Voice 3"]


def test_failed_write_keeps_the_file_that_was_there(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    """A transcript may be the only copy of its text, so a full disk or a kill must not empty it."""
    path = store.config.general.store_dir / TRANSCRIPT_FILENAME
    store.fs.write_file(path, "the only copy")
    real_open = Path.open

    def full_disk(self: Path, mode: str = "r", *_args: object, **_kwargs: object) -> object:
        opened = real_open(self, mode, encoding="utf-8")
        if "w" not in mode:
            return opened
        opened.close()
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", full_disk)
        with pytest.raises(OSError, match="No space"):
            store.fs.write_file(path, "a longer text")

    assert path.read_text(encoding="utf-8") == "the only copy"
    assert not list(path.parent.glob("*.partial"))


def test_replaced_file_keeps_its_permissions(store: Store) -> None:
    """The sync tool or a person may write the store's files as another user of the same group."""
    path = store.config.general.store_dir / TRANSCRIPT_FILENAME
    store.fs.write_file(path, "before")
    path.chmod(0o660)

    store.fs.write_file(path, "after")

    assert path.stat().st_mode & 0o777 == 0o660


def test_leftover_of_a_killed_write_is_not_carried_by_a_merge(store: Store) -> None:
    """It would stay as an attachment, holding a cut text."""
    first, second = _two_recordings(store)
    _ = (second.get_bundle_dir() / f"{TRANSCRIPT_FILENAME}.partial").write_text("wor", encoding="utf-8")

    _ = _submit_merge(store, second, first)
    assert store.run() == []

    (merged,) = store.bundles()
    assert not list(merged.get_bundle_dir().glob("*.partial"))
