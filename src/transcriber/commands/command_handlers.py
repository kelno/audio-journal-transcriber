"""Direct command handlers and shared bundle mutation operations.

State-changing commands are executed through action executors. Their shared
mutation functions remain here until they warrant a dedicated module.
"""

from __future__ import annotations

import itertools
from pathlib import Path
from typing import TYPE_CHECKING

from transcriber.constants import (
    MANAGED_BUNDLE_FILENAMES,
    MERGE_FAILED_FILENAME,
    MULTIPLE_TRANSCRIPTS_SEPARATOR,
    SUMMARY_FILENAME,
)
from transcriber.exception import MergeBlockedException, MergeRefusedException
from transcriber.files.metadata import AudioFileMeta
from transcriber.files.text_file import CustomContextFile, TranscriptFile
from transcriber.globals import is_handled_audio_file
from transcriber.logger import logger
from transcriber.transcribe_bundle import BundleCache, TranscribeBundle

if TYPE_CHECKING:
    from transcriber.commands.command import Command
    from transcriber.files.file_system import FileSystemService


def _get_collision_free_destination(
    source_item: Path,
    target_bundle_dir: Path,
    fs_service: FileSystemService,
    reserved_names: frozenset[str],
) -> Path:
    """Choose a target path without overwriting an existing bundle entry or taking a reserved name."""
    destination = target_bundle_dir / source_item.name
    counter = 1
    while destination.name in reserved_names or fs_service.file_exists(destination) or fs_service.directory_exists(destination):
        destination = target_bundle_dir / f"{source_item.stem}_{counter}{source_item.suffix}"
        counter += 1
    return destination


def _move_additional_entries(source: TranscribeBundle, target: TranscribeBundle) -> None:
    """Move top-level user-added files and complete directory trees."""
    target_bundle_dir = target.get_bundle_dir()
    for source_item in source.fs_service.list_directory(source.get_bundle_dir()):
        destination = _get_collision_free_destination(source_item, target_bundle_dir, source.fs_service, frozenset())

        if source.fs_service.file_exists(source_item):
            if source_item.name in MANAGED_BUNDLE_FILENAMES or is_handled_audio_file(source_item.suffix):
                continue
            source.fs_service.move_file(source_item, destination)
        elif source.fs_service.directory_exists(source_item):
            # A colliding directory is renamed as a whole instead of combining
            # unrelated directory trees recursively.
            source.fs_service.rename_directory(source_item, destination)


def _move_audio_to_bundle(source: TranscribeBundle, target: TranscribeBundle, *, resumed: bool) -> None:
    """List the source's audio in the target's metadata, then move it there.

    The listing is on disk before the first file moves. Audio a bundle holds without listing it
    counts as new and makes its transcript be redone, so a merge that stops between two files
    must not leave any.

    Args:
        source: The source bundle containing audio files to move.
        target: The target bundle to receive the audio files.
        resumed: Whether an earlier merge of these two stopped half way, and may have listed the audio already.

    """
    target_bundle_dir = target.get_bundle_dir()
    for source_audio in source.source_audios:
        if not source.fs_service.file_exists(source_audio):
            msg = f"Audio file not found for merge: {source_audio}"
            raise FileNotFoundError(msg)

    # Audio the target lists but no longer holds (archived out of the store)
    # keeps its name, so a copy brought back later is recognised as listed audio.
    taken_names = {audio_meta.filename for audio_meta in target.metadata.audio_files}
    if resumed:
        taken_names -= {path.name for path in source.source_audios}

    destinations: dict[Path, Path] = {}
    for source_audio in source.source_audios:
        destination = _get_collision_free_destination(source_audio, target_bundle_dir, source.fs_service, frozenset(taken_names))
        taken_names.add(destination.name)
        destinations[source_audio] = destination

    source_meta_by_name = {audio_meta.filename: audio_meta for audio_meta in source.metadata.audio_files}
    moved_meta_by_name = {
        destination.name: AudioFileMeta(
            filename=destination.name,
            transcript_model_used=list(source_meta_by_name[path.name].transcript_model_used) if path.name in source_meta_by_name else [],
        )
        for path, destination in destinations.items()
    }
    target_meta_by_name = {audio_meta.filename: audio_meta for audio_meta in target.metadata.audio_files}

    # Sorted where the files are now, since one without a date in its name is dated by its modification time.
    ordered_audios = [
        destinations.get(path, path)
        for path in TranscribeBundle.sort_audio_files_chronologically(
            [*target.source_audios, *source.source_audios],
            target.config,
            target.fs_service,
        )
    ]
    present_audio_files = [
        moved_meta_by_name.get(path.name) or target_meta_by_name.get(path.name) or AudioFileMeta(filename=path.name)
        for path in ordered_audios
    ]
    target.metadata.audio_files = present_audio_files + _listed_missing_audio(source, target, present_audio_files, resumed=resumed)
    target.write_metadata()

    for source_audio, destination in destinations.items():
        source.fs_service.move_file(source_audio, destination)
    target.source_audios = ordered_audios


def _listed_missing_audio(
    source: TranscribeBundle,
    target: TranscribeBundle,
    present_audio_files: list[AudioFileMeta],
    *,
    resumed: bool,
) -> list[AudioFileMeta]:
    """Return the entries of audio both bundles list but no longer hold, to keep listing in the merged bundle.

    Such audio was archived on purpose. Keeping it listed lets a
    copy brought back later count as known audio instead of new audio that resets the
    bundle's transcript, and shows that the bundle's text can't be redone from what it holds.
    """
    kept_names = {audio_meta.filename for audio_meta in present_audio_files}
    present_source_names = {path.name for path in source.source_audios}
    missing: list[AudioFileMeta] = []
    for audio_meta in target.metadata.audio_files:
        if audio_meta.filename not in kept_names:
            kept_names.add(audio_meta.filename)
            missing.append(audio_meta)
    for audio_meta in source.metadata.audio_files:
        if audio_meta.filename in present_source_names:
            continue
        filename = audio_meta.filename
        if filename in kept_names:
            if resumed:
                continue  # listed, and maybe moved, by the merge that stopped
            filename = _free_name(filename, kept_names)
            logger.warning(
                f"Merging {source} into {target}: both list audio named {audio_meta.filename}; "
                f"the source's is now listed as {filename}, the name to give it when bringing it back from the archive.",
            )
        kept_names.add(filename)
        missing.append(AudioFileMeta(filename=filename, transcript_model_used=list(audio_meta.transcript_model_used)))
    return missing


def _free_name(filename: str, taken_names: set[str]) -> str:
    """Return the name with the first number that makes it a new one."""
    path = Path(filename)
    return next(name for counter in itertools.count(1) if (name := f"{path.stem}_{counter}{path.suffix}") not in taken_names)


def _write_merge_failed_marker(
    bundle: TranscribeBundle,
    source_name: str,
    target_name: str,
    error: str,
    fs_service: FileSystemService,
) -> None:
    """Write an on-disk marker that a merge involving `bundle` did not complete.

    Written into both the source and the target bundle directories so a failed merge
    blocks automatic retries regardless of which bundle a later merge resolves to.
    The marker is removed on success (the source is deleted, the target marker cleared).
    """
    marker_path = bundle.get_bundle_dir() / MERGE_FAILED_FILENAME
    content = (
        f"Merge of {source_name} into {target_name} did not complete.\n"
        f"Automatic retry is BLOCKED while this marker is present. HUMAN ACTION REQUIRED: "
        f"once what stopped it is gone, delete {MERGE_FAILED_FILENAME} from both bundles, "
        f"then merge the same two again, which finishes this merge. Error:\n"
        f"{error}\n"
    )
    fs_service.write_file(marker_path, content)


def _remove_merge_failed_marker(target: TranscribeBundle, fs_service: FileSystemService) -> None:
    """Remove the merge-failed marker once the merge has committed successfully."""
    marker_path = target.get_bundle_dir() / MERGE_FAILED_FILENAME
    if fs_service.file_exists(marker_path):
        fs_service.delete_file(marker_path)


def _merge_custom_context(source: TranscribeBundle, target: TranscribeBundle) -> None:
    """Merge custom_context.md from the source bundle into the target.

    The user-provided context of both bundles is concatenated (target's first, then
    the source's) so the combined bundle keeps the context of both recordings.
    Only the effective context is merged (markdown ``[//]:`` comment lines are
    ignored), which avoids duplicating the boilerplate default header.

    If the source has no effective context, the target is left untouched.
    """
    source_ctx = source.get_effective_context()
    if not source_ctx:
        return
    target_ctx = target.get_effective_context()
    if _ends_with_part(target_ctx, source_ctx, "\n\n"):
        return
    merged = f"{target_ctx}\n\n{source_ctx}" if target_ctx else source_ctx
    target.custom_context = CustomContextFile(merged)
    target.custom_context.write(target.get_bundle_dir(), target.fs_service)


def _ends_with_part(text: str, part: str, separator: str) -> bool:
    """Whether a joined text already ends with this part, as after a merge that stopped and is asked for again."""
    return text == part or text.endswith(separator + part)


def _merge_transcripts(source: TranscribeBundle, target: TranscribeBundle) -> bool:
    """Join the source's transcript to the target's.

    Returns:
        Whether the target already ended with the source's text, from an earlier merge of these two that stopped half way.

    """
    if not source.transcript or not source.has_transcript_text:
        return False
    source_text = source.transcript.text
    if not target.transcript or not target.has_transcript_text:
        merged = source_text  # promote current's transcript
    elif _ends_with_part(target.transcript.text, source_text, MULTIPLE_TRANSCRIPTS_SEPARATOR):
        logger.warning(f"{target} already ends with the text of {source}, so it isn't added again")
        return True
    else:
        merged = target.transcript.text + MULTIPLE_TRANSCRIPTS_SEPARATOR + source_text
    target.transcript = TranscriptFile(merged)
    target.transcript.write(target.get_bundle_dir(), target.fs_service)
    return False


def _merge_commands(source: TranscribeBundle, target: TranscribeBundle) -> None:
    """Merge commands from source bundle into target bundle.

    Commands are identified by their stable ``id``. If the same id appears in
    both bundles (e.g. a copy/pasted bundle directory), it is treated as the
    same command and kept only once.

    Args:
        source: The source bundle containing commands to merge.
        target: The target bundle to receive the merged commands.

    Side Effects:
        - Combines commands from both bundles into the target bundle
        - Writes the merged commands file to the target bundle directory

    """
    if target.commands and source.commands:  # merge case
        # Dedupe by id: a repeated id denotes the same command (e.g. a bundle
        # directory that was copy/pasted), so later occurrences are dropped.
        merged_by_id: dict[str, Command] = {}
        for cmd in target.commands.commands + source.commands.commands:
            merged_by_id.setdefault(cmd.id, cmd)
        target.commands.commands = list(merged_by_id.values())
    elif source.commands:  # only source has commands
        # Replace with a copy of the source commands to avoid sharing references.
        target.commands = source.commands
        target.commands.commands = list(source.commands.commands)

    if target.commands:
        target.commands.write(target.get_bundle_dir(), target.fs_service)


def _write_fail_markers(source: TranscribeBundle, target: TranscribeBundle) -> None:
    target_bundle_dir = target.get_bundle_dir()
    source_bundle_dir = source.get_bundle_dir()

    for owner, bundle_dir in (
        (target, target_bundle_dir),
        (source, source_bundle_dir),
    ):
        if owner.fs_service.file_exists(bundle_dir / MERGE_FAILED_FILENAME):
            msg = (
                f"{owner}: MERGE BLOCKED, a previous merge failed "
                f"(marker {MERGE_FAILED_FILENAME} present). Automatic retry is disabled; "
                f"HUMAN ACTION REQUIRED: once what stopped it is gone, delete {MERGE_FAILED_FILENAME} "
                f"from both bundles, then merge the same two again, which finishes that merge."
            )
            logger.error(msg)
            raise MergeBlockedException(msg)

    # Write failure markers up front into BOTH bundles. If the merge aborts mid-way,
    # both directories remain and these cues make any partial state obvious while
    # blocking future auto-retries from either side.
    _write_merge_failed_marker(
        bundle=source,
        source_name=source.bundle_name,
        target_name=target.bundle_name,
        error="merge interrupted before completion (source)",
        fs_service=source.fs_service,
    )
    _write_merge_failed_marker(
        bundle=target,
        source_name=source.bundle_name,
        target_name=target.bundle_name,
        error="merge interrupted before completion (target)",
        fs_service=source.fs_service,
    )


def merge_refusal_reason(
    source: TranscribeBundle,
    target: TranscribeBundle,
    *,
    requested_by_source: bool,
) -> str | None:
    """Return why merging `source` into `target` would be unsafe, or None when it is safe.

    This is the single merge guard: `merge_bundles` applies it, and callers that
    plan several merges ahead (the review script) check it before the first one.

    Args:
        source: Bundle that would be removed after its contents are transferred.
        target: Bundle that would survive.
        requested_by_source: Whether one of the source's own commands asked for
            this merge. Its other pending commands then come from the same
            recording, and acting on the merged bundle is what they were spoken for.

    """
    for bundle in (source, target):
        missing = [path.name for path in bundle.source_audios if not bundle.fs_service.file_exists(path)]
        if missing:
            return (
                f"Merge refused: {bundle} no longer holds {', '.join(missing)}, removed or renamed since it was loaded. "
                "Merge again from its current state."
            )
    # A merged transcript keeps only the text it has, and a bundle with a
    # transcript is never transcribed again, so the untranscribed side's text
    # would be lost for good.
    untranscribed = [f"{side} {bundle}" for side, bundle in (("source", source), ("target", target)) if bundle.is_untranscribed]
    if untranscribed:
        return (
            f"Merge refused: {' and '.join(untranscribed)} {'is' if len(untranscribed) == 1 else 'are'} not transcribed yet, "
            "so the merged transcript would lack its text. "
            "Merge again once both are transcribed."
        )
    # Commands are interpreted later and act on the bundle that holds them, so
    # a source's pending "delete" or "merge with previous" would act on the
    # whole merged bundle instead of the recording it was spoken in.
    if not requested_by_source and source.has_unfinished_commands:
        return (
            f"Merge refused: source {source} has voice commands not yet extracted or carried out, which would then act on the merged bundle. "
            "Merge again once its commands are resolved."
        )
    # The same holds for the target's own, spoken before the source joined it: its
    # "delete" would take the source's recording with it, and its "merge" would be
    # dropped as already done, because the source's merge command moves into it.
    if target.has_unfinished_commands:
        return (
            f"Merge refused: target {target} has voice commands not yet extracted or carried out, which would then act on the merged bundle. "
            "Merge again once its commands are resolved."
        )
    return None


def merge_bundles(
    source: TranscribeBundle,
    target: TranscribeBundle,
    bundles_cache: BundleCache,
    *,
    requested_by_source: bool = False,
) -> TranscribeBundle:
    """Merge one explicitly selected source bundle into a target bundle.

    Args:
        source: Bundle that will be removed after its contents are transferred.
        target: Bundle that survives and receives the source contents.
        bundles_cache: Loaded bundles indexed by persistent ID.
        requested_by_source: Whether one of the source's own commands asked for
            this merge (see `merge_refusal_reason`).

    Returns:
        The surviving target bundle.

    Raises:
        MergeRefusedException: The merge would lose text or misdirect commands;
            nothing was changed.

    Side effects / merge policy:
        - Audio, transcript, commands and transcript-model metadata are merged into
          the target bundle.
        - Other top-level files and complete directory trees move into the target
          with collision-safe names; application-managed files are excluded.
        - The per-bundle custom_context.md is concatenated into the target so the
          combined bundle keeps the context of both recordings.
        - The summary is always cleared (and ``summary_model_used`` reset) so it gets
          regenerated for the combined bundle. This is intentional: a summary written
          for only part of the merged content would be stale. Any summary on the
          current bundle is therefore dropped.
        - AI-generated titles are reset to pending so the name can be regenerated;
          manual titles are preserved.
        - ``keep_forever`` is promoted to True if either source bundle had it set.
        - The source bundle directory is deleted once the merge succeeds.

    """
    if source.bundle_id == target.bundle_id:
        msg = f"Cannot merge bundle {source.bundle_id} into itself"
        raise ValueError(msg)

    # Everything below joins what is in memory and writes it back, so start from the files as they are now.
    source.reload_edited_content()
    target.reload_edited_content()

    if reason := merge_refusal_reason(source, target, requested_by_source=requested_by_source):
        logger.error(reason)
        raise MergeRefusedException(reason)

    logger.info(f"Merging explicitly selected source {source} into target {target}")

    target_bundle_dir = target.get_bundle_dir()
    source_bundle_dir = source.get_bundle_dir()

    # Circuit-breaker: a previous failed merge leaves a _merge_failed.md in BOTH the
    # source and the target. Refuse to merge automatically until a human removes the
    # relevant marker, so we never merge into a partially-mutated target nor retry a
    # source whose earlier merge failed (even if its resolved target later changes).
    _write_fail_markers(source=source, target=target)

    try:
        resumed = _merge_transcripts(source=source, target=target)
        _merge_custom_context(source=source, target=target)

        # Clear the summary on every merge so it regenerates for the combined bundle.
        # Intentional policy: a summary produced from only part of the merged content
        # would be stale, so we always drop it (and any summary on the source bundle).
        if target.summary:
            target.summary = None
            target.metadata.summary_model_used = None
            summary_path = target_bundle_dir / SUMMARY_FILENAME
            if target.fs_service.file_exists(summary_path):
                target.fs_service.delete_file(summary_path)

        target.invalidate_generated_bundle_title()
        target.metadata.keep_forever = target.metadata.keep_forever or source.metadata.keep_forever
        # Move source-owned files only after the target's texts are committed. These are
        # the final mutations before source deletion; failure markers make any partial
        # filesystem move visible and block an unsafe automatic retry.
        _move_audio_to_bundle(source=source, target=target, resumed=resumed)
        _move_additional_entries(source=source, target=target)
        # Commands act on the bundle holding them, so they move only once the target is
        # whole: a merge that stops earlier leaves them with the recording they are about.
        _merge_commands(source=source, target=target)

        # Source removed only after the merge is fully committed to the target.
        source.fs_service.delete_directory(source_bundle_dir)
        bundles_cache.pop(source.bundle_id)
    except Exception:
        logger.exception(
            f"Merge of {source.bundle_name} into {target.bundle_name} failed; "
            f"source directory was not deleted; inspect both marked bundles before retrying.",
        )
        raise

    # Merge is now done and irreversible: clear the failure marker.
    _remove_merge_failed_marker(target, source.fs_service)

    msg = f"Merged bundle {source} into {target}"
    logger.info(msg)
    return target


def delete_bundle(bundle: TranscribeBundle, bundles_cache: BundleCache) -> None:
    """Remove one explicitly selected bundle from disk and the loaded cache."""
    bundle.fs_service.delete_directory(bundle.get_bundle_dir())
    bundles_cache.pop(bundle.bundle_id)
