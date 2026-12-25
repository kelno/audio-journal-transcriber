"""Action executors that apply typed intent to the loaded bundle cache."""

from __future__ import annotations

from typing import TYPE_CHECKING

from transcriber.actions.action import BundleTarget, DeleteAction, MergeAction, SetTitleAction
from transcriber.actions.action_request import (
    ActionEffects,
    ActionError,
    ActionFailed,
    ActionResult,
    ActionSucceeded,
    CommandActionOrigin,
)
from transcriber.bundle_title import BundleTitleState
from transcriber.commands.command_handlers import delete_bundle, merge_bundles
from transcriber.exception import DeleteRefusedException, InvalidBundleTitleException, MergeRefusedException
from transcriber.logger import logger

if TYPE_CHECKING:
    from transcriber.actions.action import Action
    from transcriber.actions.action_request import ActionOrigin
    from transcriber.transcribe_bundle import BundleCache, TranscribeBundle


class BundleActionExecutor:
    """Apply one action to the currently loaded bundles and return its result."""

    def __init__(self, bundle_cache: BundleCache) -> None:
        """Bind action execution to the currently loaded bundle state.

        Args:
            bundle_cache: Mutable bundles indexed by persistent identity.

        """
        self._bundle_cache: BundleCache = bundle_cache

    def execute(self, action: Action, origin: ActionOrigin, /) -> ActionResult:
        """Dispatch a supported action to its sole mutation implementation.

        Args:
            action: Immutable intent to apply to the loaded bundle state.
            origin: Who asked for the action.

        Returns:
            The terminal outcome and scheduler-visible bundle effects.

        """
        match action:
            case MergeAction():
                return self._execute_merge(action, origin)
            case DeleteAction():
                return self._execute_delete(action)
            case SetTitleAction():
                return self._execute_set_title(action)

    def _execute_merge(self, action: MergeAction, origin: ActionOrigin) -> ActionResult:
        """Resolve and merge two bundles without recreating command logic.

        Args:
            action: Source identity and target-selection rule to apply.
            origin: Who asked for the merge.

        Returns:
            Success with changed/removed bundle effects, or a bounded failure
            when the source or an eligible target no longer exists, or when the
            merge guard refuses the merge.

        """
        source = self._bundle_cache.get(action.source_bundle_id)
        if source is None:
            return ActionFailed(
                error=ActionError(code="source_not_found", message="The source bundle no longer exists."),
            )

        target = self._resolve_merge_target(source, action)
        if target is None:
            return ActionFailed(
                error=ActionError(code="target_not_found", message="No eligible merge target was found."),
            )

        gap_hours = (source.get_bundle_date() - target.get_bundle_date()).total_seconds() / 3600
        logger.info(
            f"{source}: Merge target selected -> {target}, gap = {gap_hours:.1f}h "
            f"(merge window: {source.config.general.merge_max_hours:.1f}h)",
        )
        requested_by_source = isinstance(origin, CommandActionOrigin) and origin.bundle_id == source.bundle_id
        try:
            merge_bundles(
                source=source,
                target=target,
                bundles_cache=self._bundle_cache,
                requested_by_source=requested_by_source,
            )
        except MergeRefusedException as refusal:
            # Nothing changed, so this is a plain failure: the bundles stay apart
            # and can be merged by hand once the refusal's cause is gone.
            return ActionFailed(error=ActionError(code="merge_refused", message=str(refusal)))
        return ActionSucceeded(
            effects=ActionEffects(
                changed_bundle_ids=(target.bundle_id,),
                removed_bundle_ids=(source.bundle_id,),
            ),
        )

    def _resolve_merge_target(self, source: TranscribeBundle, action: MergeAction) -> TranscribeBundle | None:
        """Resolve an explicit or chronology-based target for a merge.

        Args:
            source: Loaded bundle that will be merged into the target.
            action: Merge intent containing the target-selection rule.

        Returns:
            A distinct loaded target, or ``None`` when no eligible target exists.

        """
        if isinstance(action.target, BundleTarget):
            target = self._bundle_cache.get(action.target.bundle_id)
            return target if target is not None and target.bundle_id != source.bundle_id else None
        return source.find_previous_bundle(source, self._bundle_cache.values())

    def _execute_delete(self, action: DeleteAction) -> ActionResult:
        """Delete the identified bundle through the shared mutation function.

        Args:
            action: Persistent identity of the bundle to remove.

        Returns:
            Success with a removal effect, or a bounded failure when the bundle is
            missing or an unfinished merge holds it.

        """
        bundle = self._bundle_cache.get(action.bundle_id)
        if bundle is None:
            return ActionFailed(
                error=ActionError(code="bundle_not_found", message="The bundle no longer exists."),
            )
        try:
            delete_bundle(bundle, self._bundle_cache)
        except DeleteRefusedException as refusal:
            return ActionFailed(error=ActionError(code="delete_refused", message=str(refusal)))
        return ActionSucceeded(effects=ActionEffects(removed_bundle_ids=(action.bundle_id,)))

    def _execute_set_title(self, action: SetTitleAction) -> ActionResult:
        """Apply a requested manual title through the shared title logic.

        Args:
            action: Bundle identity and validated requested title.

        Returns:
            Success with a changed-bundle effect, or a bounded failure when the
            bundle is missing or nothing of the title can name a folder.

        """
        bundle = self._bundle_cache.get(action.bundle_id)
        if bundle is None:
            return ActionFailed(
                error=ActionError(code="bundle_not_found", message="The bundle no longer exists."),
            )
        try:
            bundle.set_and_write_bundle_title(action.title, title_state=BundleTitleState.MANUAL)
        except InvalidBundleTitleException:
            return ActionFailed(
                error=ActionError(code="invalid_title", message="The title holds no character a folder name can use."),
            )
        return ActionSucceeded(effects=ActionEffects(changed_bundle_ids=(action.bundle_id,)))
