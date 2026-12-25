"""Direct command handlers and shared bundle mutation operations.

State-changing commands are executed through action executors. Their shared
mutation functions remain here until they warrant a dedicated module.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from transcriber.constants import (
    MANAGED_BUNDLE_FILENAMES,
    MERGE_FAILED_FILENAME,
    MULTIPLE_TRANSCRIPTS_SEPARATOR,
    SUMMARY_FILENAME,
)
from transcriber.exception import DeleteRefusedException, MergeBlockedException, MergeRefusedException
from transcriber.files.file_system import PARTIAL_SUFFIX
from transcriber.files.metadata import AudioFileMeta, UnfinishedMerge
from transcriber.files.text_file import CustomContextFile, TranscriptFile
from transcriber.globals import is_handled_audio_file
from transcriber.logger import logger
from transcriber.transcribe_bundle import BundleCache, TranscribeBundle

if TYPE_CHECKING:
    from pathlib import Path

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
            # The suffix is what a write killed half way leaves.
            if source_item.name.removesuffix(PARTIAL_SUFFIX) in MANAGED_BUNDLE_FILENAMES or is_handled_audio_file(source_item.suffix):
                continue
            source.fs_service.move_file(source_item, destination)
        elif source.fs_service.directory_exists(source_item):
            # A colliding directory is renamed as a whole instead of combining
            # unrelated directory trees recursively.
            source.fs_service.rename_directory(source_item, destination)


def _choose_audio_names(source: TranscribeBundle, target: TranscribeBundle) -> dict[str, str]:
    """Return the name each of the source's audio files, here or archived, takes in the target.

    A name the target already lists is never reused, even when its audio is archived, so a copy
    brought back later is recognised. The names a stopped merge of these two chose are kept.
    """
    unfinished = target.metadata.unfinished_merge
    names = dict(unfinished.audio_names) if unfinished and unfinished.source_bundle_id == source.bundle_id else {}
    taken_names = {audio_meta.filename for audio_meta in target.metadata.audio_files}
    target_bundle_dir = target.get_bundle_dir()
    present_names = {path.name for path in source.source_audios}
    # Audio both listed and present comes once, and a dict keeps its order.
    for name in dict.fromkeys([*(path.name for path in source.source_audios), *(meta.filename for meta in source.metadata.audio_files)]):
        chosen = names.get(name)
        if chosen is not None and not (name in present_names and target.fs_service.file_exists(target_bundle_dir / chosen)):
            continue
        names[name] = _get_collision_free_destination(
            source.get_bundle_dir() / name,
            target_bundle_dir,
            target.fs_service,
            frozenset(taken_names),
        ).name
        taken_names.add(names[name])
        if name not in present_names and names[name] != name:
            logger.warning(
                f"Merging {source} into {target}: both list audio named {name}; "
                f"the source's is now listed as {names[name]}, the name to give it when bringing it back from the archive.",
            )
    return names


def _list_source_audio(source: TranscribeBundle, target: TranscribeBundle, names: dict[str, str]) -> list[Path]:
    """List the source's audio in the target's in-memory metadata, under its new names.

    Audio a bundle holds without listing it counts as new and makes its transcript be redone, so
    the listing must be on disk before the first file moves. Archived audio stays listed too,
    which shows that the bundle's text can't be redone from the audio it holds.

    Returns:
        The audio files the target holds once the source's have moved, in chronological order.

    """
    target_bundle_dir = target.get_bundle_dir()
    destinations = {path: target_bundle_dir / names[path.name] for path in source.source_audios}
    # Sorted where the files are now, since one without a date in its name is dated by its modification time.
    ordered_audios = [
        destinations.get(path, path)
        for path in TranscribeBundle.sort_audio_files_chronologically(
            [*target.source_audios, *source.source_audios],
            target.config,
            target.fs_service,
        )
    ]
    metas = {audio_meta.filename: audio_meta for audio_meta in target.metadata.audio_files}
    for audio_meta in source.metadata.audio_files:
        name = names[audio_meta.filename]
        _ = metas.setdefault(name, AudioFileMeta(filename=name, transcript_model_used=list(audio_meta.transcript_model_used)))
    present = [metas.pop(path.name, None) or AudioFileMeta(filename=path.name) for path in ordered_audios]
    target.metadata.audio_files = [*present, *metas.values()]
    return ordered_audios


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
        f"then merge the same two again, which finishes this merge. If {source_name} is gone, "
        f"the merge had finished, so just delete {MERGE_FAILED_FILENAME}. Error:\n"
        f"{error}\n"
    )
    fs_service.write_file(marker_path, content)


def _remove_merge_failed_marker(target: TranscribeBundle, fs_service: FileSystemService) -> None:
    """Remove the merge-failed marker once the merge has committed successfully."""
    marker_path = target.get_bundle_dir() / MERGE_FAILED_FILENAME
    if fs_service.file_exists(marker_path):
        fs_service.delete_file(marker_path)


def _merge_custom_context(source: TranscribeBundle, target: TranscribeBundle, *, resumed: bool) -> None:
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
    if resumed and _ends_with_part(target_ctx, source_ctx, "\n\n"):
        return
    merged = f"{target_ctx}\n\n{source_ctx}" if target_ctx else source_ctx
    target.custom_context = CustomContextFile(merged)
    target.custom_context.write(target.get_bundle_dir(), target.fs_service)


def _ends_with_part(text: str, part: str, separator: str) -> bool:
    """Whether a joined text already ends with this part."""
    return text == part or text.endswith(separator + part)


def _merge_transcripts(source: TranscribeBundle, target: TranscribeBundle, *, resumed: bool) -> None:
    """Join the source's transcript to the target's, unless a stopped merge of these two already did."""
    if not source.transcript or not source.has_transcript_text:
        return
    source_text = source.transcript.text
    if not target.transcript or not target.has_transcript_text:
        merged = source_text  # promote current's transcript
    elif resumed and _ends_with_part(target.transcript.text, source_text, MULTIPLE_TRANSCRIPTS_SEPARATOR):
        return
    else:
        merged = target.transcript.text + MULTIPLE_TRANSCRIPTS_SEPARATOR + source_text
    target.transcript = TranscriptFile(merged)
    target.transcript.write(target.get_bundle_dir(), target.fs_service)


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


def _raise_if_blocked(source: TranscribeBundle, target: TranscribeBundle) -> None:
    """Refuse to merge while either bundle holds the marker of a merge that failed.

    So a merge never goes into a partially-mutated target, nor retries a source whose
    earlier merge failed, even if its resolved target changed since.
    """
    for owner in (target, source):
        if owner.fs_service.file_exists(owner.get_bundle_dir() / MERGE_FAILED_FILENAME):
            msg = (
                f"{owner}: MERGE BLOCKED, a previous merge failed "
                f"(marker {MERGE_FAILED_FILENAME} present). Automatic retry is disabled; "
                f"HUMAN ACTION REQUIRED: once what stopped it is gone, delete {MERGE_FAILED_FILENAME} "
                f"from both bundles, then merge the same two again, which finishes that merge."
            )
            logger.error(msg)
            raise MergeBlockedException(msg)


def _write_fail_markers(source: TranscribeBundle, target: TranscribeBundle) -> None:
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


def _find_unfinished_merges(bundles_cache: BundleCache) -> list[tuple[TranscribeBundle, TranscribeBundle]]:
    """Return the source and target of each merge that stopped half way, unless its source is gone and nothing is left to finish."""
    return [
        (source, target)
        for target in bundles_cache.values()
        if (unfinished := target.metadata.unfinished_merge) and (source := bundles_cache.get(unfinished.source_bundle_id))
    ]


def merge_refusal_reason(
    source: TranscribeBundle,
    target: TranscribeBundle,
    bundles_cache: BundleCache,
    *,
    requested_by_source: bool,
) -> str | None:
    """Return why merging `source` into `target` would be unsafe, or None when it is safe.

    This is the single merge guard: `merge_bundles` applies it, and callers that
    plan several merges ahead (the review script) check it before the first one.

    Args:
        source: Bundle that would be removed after its contents are transferred.
        target: Bundle that would survive.
        bundles_cache: Loaded bundles indexed by persistent ID.
        requested_by_source: Whether one of the source's own commands asked for
            this merge. Its other pending commands then come from the same
            recording, and acting on the merged bundle is what they were spoken for.

    """
    # Until a stopped merge is finished, its source's text and audio are in either bundle or in both.
    for unfinished_source, unfinished_target in _find_unfinished_merges(bundles_cache):
        pair = {unfinished_source.bundle_id, unfinished_target.bundle_id}
        is_same_merge = (source.bundle_id, target.bundle_id) == (unfinished_source.bundle_id, unfinished_target.bundle_id)
        if not is_same_merge and pair & {source.bundle_id, target.bundle_id}:
            return (
                f"Merge refused: an earlier merge of {unfinished_source} into {unfinished_target} stopped half way. "
                "Merge these two again first, which finishes it."
            )
    for bundle in (source, target):
        if change := bundle.find_change_since_loading():
            return f"Merge refused: {bundle} changed since it was loaded, {change}. Merge again from its current state."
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
        MergeBlockedException: An earlier merge of either bundle failed, and its marker is still there.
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

    # First, as a merge that failed leaves the bundles in a state the guard below would name less clearly.
    _raise_if_blocked(source=source, target=target)

    # Everything below joins what is in memory and writes it back, so start from the files as they are now.
    source.reload_edited_content()
    target.reload_edited_content()

    if reason := merge_refusal_reason(source, target, bundles_cache, requested_by_source=requested_by_source):
        logger.error(reason)
        raise MergeRefusedException(reason)

    logger.info(f"Merging explicitly selected source {source} into target {target}")

    target_bundle_dir = target.get_bundle_dir()
    source_bundle_dir = source.get_bundle_dir()

    _write_fail_markers(source=source, target=target)

    try:
        # First commit what this merge decides, with the names the source's audio takes. If it
        # stops at any later point, merging the same two again reads them back and finishes it.
        unfinished = target.metadata.unfinished_merge
        resumed = unfinished is not None and unfinished.source_bundle_id == source.bundle_id
        names = _choose_audio_names(source, target)
        merged_audios = _list_source_audio(source, target, names)
        target.metadata.unfinished_merge = UnfinishedMerge(source_bundle_id=source.bundle_id, audio_names=names)
        target.metadata.keep_forever = target.metadata.keep_forever or source.metadata.keep_forever
        target.invalidate_generated_bundle_title()
        if target.summary:
            target.metadata.summary_model_used = None
        target.write_metadata()

        _merge_transcripts(source=source, target=target, resumed=resumed)
        _merge_custom_context(source=source, target=target, resumed=resumed)

        # Clear the summary on every merge so it regenerates for the combined bundle.
        # Intentional policy: a summary produced from only part of the merged content
        # would be stale, so we always drop it (and any summary on the source bundle).
        if target.summary:
            target.summary = None
            summary_path = target_bundle_dir / SUMMARY_FILENAME
            if target.fs_service.file_exists(summary_path):
                target.fs_service.delete_file(summary_path)

        # Move source-owned files only after the target's texts are committed. These are
        # the final mutations before source deletion; failure markers make any partial
        # filesystem move visible and block an unsafe automatic retry.
        for source_audio in source.source_audios:
            source.fs_service.move_file(source_audio, target_bundle_dir / names[source_audio.name])
        target.source_audios = merged_audios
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

    # Merge is now done and irreversible: clear its record and the failure marker.
    target.metadata.unfinished_merge = None
    try:
        target.write_metadata()
    except OSError as error:
        # Harmless: the record names a bundle that is gone, and the next write drops it.
        logger.warning(f"{target}: merged, but the record of the merge could not be cleared yet: {error}")
    _remove_merge_failed_marker(target, source.fs_service)

    msg = f"Merged bundle {source} into {target}"
    logger.info(msg)
    return target


def delete_bundle(bundle: TranscribeBundle, bundles_cache: BundleCache) -> None:
    """Remove one explicitly selected bundle from disk and the loaded cache.

    Raises:
        DeleteRefusedException: A merge into it stopped half way, so it may hold the other
            bundle's only audio; nothing was changed.

    """
    for source, target in _find_unfinished_merges(bundles_cache):
        if target.bundle_id == bundle.bundle_id:
            msg = f"Delete refused: a merge of {source} into {bundle} stopped half way. Merge these two again first, which finishes it."
            logger.error(msg)
            raise DeleteRefusedException(msg)
    bundle.fs_service.delete_directory(bundle.get_bundle_dir())
    bundles_cache.pop(bundle.bundle_id)
