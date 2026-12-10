"""Tools, declared once. A tool is a function whose single parameter is a Pydantic model:
that model is both the JSON Schema the model is shown and the validator its arguments
go through, so the two can't drift apart.

    registry = ToolRegistry()

    @registry.tool("Today's date and the day of the week.")
    def get_today(args: NoArgs) -> str: ...
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, get_type_hints

from pydantic import BaseModel, ConfigDict

from fellowship_curator.agent.approval import Preview
from fellowship_curator.agent.types import ToolSpec


class ToolError(Exception):
    """A failure the model should hear about and can act on ("no event on that date",
    "that file wasn't attached"). Never retried: it would fail the same way again."""


class NoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


type ToolFunction = Callable[[Any], str | BaseModel]


@dataclass(frozen=True, slots=True)
class Preflight:
    """What a tool's checks decided before approval: the arguments that may go ahead (None:
    nothing may) and, in plain words, what was refused and why."""

    args: BaseModel | None
    refused: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    args: type[BaseModel]
    func: ToolFunction
    writes: bool = False  # changes the user's data: needs their approval every time
    untrusted_output: bool = False  # returns outside text (flyers, web pages)
    # Plain-words description of a call, for the approval dialog. Defaults to the args.
    describe: Callable[[Any], str] | None = field(default=None, compare=False)
    # Checks in code that run before approval and can refuse some or all of a call.
    preflight: Callable[[Any], Preflight] | None = field(default=None, compare=False)
    # For calls that name events by number: the events, for the approval dialog.
    preview: Callable[[Any], Preview] | None = field(default=None, compare=False)
    # For tools that don't write: whether this particular call needs the person's OK.
    asks_first: Callable[[Any], bool] | None = field(default=None, compare=False)

    def needs_approval(self, args: BaseModel) -> bool:
        return self.writes or (self.asks_first is not None and self.asks_first(args))

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(self.name, self.description, json_schema(self.args))

    def run(self, args: BaseModel) -> str:
        result = self.func(args)
        return result.model_dump_json(exclude_none=True) if isinstance(result, BaseModel) \
            else result

    def summary(self, args: BaseModel) -> str:
        if self.describe is not None:
            return self.describe(args)
        return args.model_dump_json(indent=2, exclude_none=True)


class ToolRegistry:
    def __init__(self, tools: Iterable[Tool] = ()) -> None:
        self._tools: dict[str, Tool] = {}
        for tool in tools:
            self.add(tool)

    def add(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Tool {tool.name!r} is already registered")
        self._tools[tool.name] = tool

    def tool(
        self,
        description: str,
        *,
        name: str | None = None,
        writes: bool = False,
        untrusted_output: bool = False,
        describe: Callable[[Any], str] | None = None,
        preflight: Callable[[Any], Preflight] | None = None,
    ) -> Callable[[ToolFunction], ToolFunction]:
        """Register the decorated function. Its one parameter's type is the args model."""

        def register(func: ToolFunction) -> ToolFunction:
            self.add(Tool(name or func.__name__, description, _args_model(func), func,
                          writes, untrusted_output, describe, preflight))
            return func

        return register

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def specs(self) -> list[ToolSpec]:
        return [tool.spec for tool in self._tools.values()]

    @property
    def names(self) -> list[str]:
        return list(self._tools)

    def __iter__(self) -> Iterator[Tool]:
        return iter(self._tools.values())

    def __contains__(self, name: object) -> bool:
        return name in self._tools

    def __len__(self) -> int:
        return len(self._tools)


def _args_model(func: ToolFunction) -> type[BaseModel]:
    params = list(inspect.signature(func).parameters)
    if len(params) != 1:
        raise TypeError(f"Tool {func.__name__} must take exactly one argument (its args model)")
    hint = get_type_hints(func).get(params[0])
    if not (isinstance(hint, type) and issubclass(hint, BaseModel)):
        raise TypeError(f"Tool {func.__name__}'s argument must be annotated with a BaseModel")
    return hint


def json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """The model's JSON Schema, simplified for small local models: references to nested
    models are written out in place, and Pydantic's generated titles are dropped."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def clean(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return clean(defs[node["$ref"].rsplit("/", 1)[-1]])
            # "title" is Pydantic's label for a schema, except inside "properties", where
            # the keys are field names: an event's "title" field must survive.
            return {k: (fields(v) if k == "properties" else clean(v))
                    for k, v in node.items() if k != "title"}
        if isinstance(node, list):
            return [clean(v) for v in node]
        return node

    def fields(properties: dict[str, Any]) -> dict[str, Any]:
        return {name: clean(field) for name, field in properties.items()}

    cleaned: dict[str, Any] = clean(schema)
    cleaned.setdefault("properties", {})
    return cleaned
