"""JSON schemas sent to the model for constrained decoding."""

from __future__ import annotations

import copy
from typing import Any

from pydantic import BaseModel

_DROP = frozenset({"title", "description", "examples"})


def wire_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Model JSON schema with ``$ref`` inlined and titles dropped.

    Grammar-based decoders (ollama ``format``) handle flat schemas most reliably, and titles
    only cost tokens.
    """
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})
    inlined = _inline(schema, defs)
    if not isinstance(inlined, dict):  # pragma: no cover - a model schema is always an object
        raise TypeError(f"schema of {model.__name__} is not an object")
    return inlined


def _inline(node: Any, defs: dict[str, Any], *, field_names: bool = False) -> Any:
    """Resolve ``$ref``; drop annotation keys, but never fields named like them."""
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            return _inline(copy.deepcopy(defs[ref.removeprefix("#/$defs/")]), defs)
        return {
            k: _inline(v, defs, field_names=k == "properties" and not field_names)
            for k, v in node.items()
            if field_names or k not in _DROP
        }
    if isinstance(node, list):
        return [_inline(item, defs) for item in node]
    return node
