"""Structured result of interpreting a natural-language command."""

from typing import Annotated, ClassVar, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from transcriber.bundle_title import RequestedBundleTitle
from transcriber.commands.command_type import CommandType


class StrictCommandModel(BaseModel):
    """Base model that rejects fields outside a command's declared schema."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid")


def _is_blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


class StrictCommandArguments(StrictCommandModel):
    """Base for a command's arguments, which forgives undeclared fields as long as they say nothing.

    Models like to fill in every field they know, so a merge may come with `"title": null`. An
    undeclared field that has a value is still refused, since it may qualify the command
    (which recording to delete, say) and dropping it would carry out something else.
    """

    @model_validator(mode="before")
    @classmethod
    def _drop_blank_undeclared_fields(cls, value: object) -> object:
        if not isinstance(value, dict):
            return value
        fields = cast("dict[str, object]", value)
        return {name: field for name, field in fields.items() if name in cls.model_fields or not _is_blank(field)}


class EmptyCommandArguments(StrictCommandArguments):
    """Arguments for commands that do not accept structured values."""


class SetTitleCommandArguments(StrictCommandArguments):
    """Arguments extracted for a SET_TITLE command."""

    title: RequestedBundleTitle


type CommandArguments = EmptyCommandArguments | SetTitleCommandArguments
type ArgumentlessCommandType = Literal[
    CommandType.MERGE,
    CommandType.DELETE,
    CommandType.UNKNOWN,
    CommandType.IGNORE,
]


class ArgumentlessCommandInterpretation(StrictCommandModel):
    """Interpretation of a command that accepts no structured arguments."""

    command_type: ArgumentlessCommandType
    arguments: EmptyCommandArguments = Field(default_factory=EmptyCommandArguments)


class SetTitleCommandInterpretation(StrictCommandModel):
    """Interpretation of a command that supplies a manual recording title."""

    command_type: Literal[CommandType.SET_TITLE]
    arguments: SetTitleCommandArguments


type CommandInterpretation = Annotated[
    ArgumentlessCommandInterpretation | SetTitleCommandInterpretation,
    Field(discriminator="command_type"),
]

_COMMAND_INTERPRETATION_ADAPTER = TypeAdapter(CommandInterpretation)


def parse_command_interpretation(value: object) -> CommandInterpretation:
    """Parse a structured response using its command type as discriminator."""
    # Pydantic selects a discriminated-union branch before coercing field
    # values, so normalize the JSON string to the enum used by our Literal tags.
    if isinstance(value, dict) and isinstance(command_type := value.get("command_type"), str):
        try:
            normalized_command_type = CommandType(command_type)
        except ValueError:
            pass
        else:
            value = {**value, "command_type": normalized_command_type}

    return _COMMAND_INTERPRETATION_ADAPTER.validate_python(value)
