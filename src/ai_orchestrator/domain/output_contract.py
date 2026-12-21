"""What a task said it would produce, and whether it did.

## The gap this closes, measured

`tasks.expected_output_schema` was **stored, passed to the agent in its context, and never
checked**. Measured on the development tenant: **113 tasks** carried one, and nothing anywhere
read it back. So a task could declare `produces: approved_headcount`, finish `completed`, and
write `{proposal_count, scripted}` instead — which is exactly what happened when the first
stage of `ONX-BO-HR-SOP-004` was run for real. The stage reported success and produced
something else.

A declared output that is never checked is a **comment in a column**. The process advanced, the
UI showed the stage green, and nobody was told.

## Two shapes, one question

The column is read as either:

```python
{"required": ["job_description", "rubric"]}   # explicit list
{"produces": "job_description, rubric"}       # the label the 113 existing rows use
```

Both ask *"which keys must be present?"* and both are answered by the same function, so the
113 rows already in the database are enforced **without a data migration** — a migration would
have had to rewrite rows to express something the field already said.

Explicit JSON Schema types and value constraints are checked by `contract_violations`.
Legacy declarations that only name keys retain their original meaning. Shape validation
does not establish factual accuracy; source workflows apply separate evidence checks.

## Why it fails the task rather than warning

A warning is a log line, and the reader of a green stage does not read log lines. The rule has
to be at the boundary where `completed` is granted, because that is the moment the claim is
made. `task_execution._finish` refuses the transition, so the task ends `failed` with the
missing keys named — and a person can retry it, which is a thing they can do about it.

Enforced on `COMPLETED` only. A task that is `paused`, `blocked` or waiting for approval has
not claimed to have finished, and failing it for missing output would make the whole process
unrunnable.
"""

from __future__ import annotations

import json
import re
from typing import Any

from jsonschema.exceptions import SchemaError
from jsonschema.validators import validator_for
from referencing import Registry
from referencing.exceptions import Unresolvable

#: The key that means "these keys are required", in its explicit form.
REQUIRED = "required"
#: ... and in the form the existing rows use.
PRODUCES = "produces"

#: A JSON value the repair pass understands: a string (with escapes), a small
#: object or array without nesting, a number, or a literal. Deliberately not a
#: full parser — the repair must be deterministic and must never invent a value,
#: so anything shaped beyond this is left missing rather than guessed at.
_VALUE_PATTERN = r'"(?:\\.|[^"\\])*"|\{[^{}]*\}|\[[^\[\]]*\]|-?\d[\d.]*|true|false|null'


def schema_from_fields(fields: dict[str, Any]) -> dict[str, Any] | None:
    """Preserve field descriptions and review metadata on every task creation path."""
    if not fields:
        return None
    return {
        "required": sorted(fields),
        "field_meaning": {
            key: value.get("description", key) if isinstance(value, dict) else value
            for key, value in fields.items()
        },
        "properties": {
            key: dict(value) for key, value in fields.items() if isinstance(value, dict)
        },
    }


def required_keys(schema: dict[str, Any] | None) -> tuple[str, ...]:
    """Which output keys this task said it would produce.

    Empty when the task declared nothing, which is most tasks: an `execution` that returns
    whatever it returns has no contract, and inventing one for it would be noise.
    """
    if not schema:
        return ()
    if isinstance(schema.get(REQUIRED), (list, tuple)):
        return tuple(str(k) for k in schema[REQUIRED] if str(k).strip())
    if isinstance(schema.get(PRODUCES), str):
        return tuple(
            part.strip() for part in schema[PRODUCES].replace(";", ",").split(",") if part.strip()
        )
    if isinstance(schema.get(PRODUCES), (list, tuple)):
        return tuple(str(k) for k in schema[PRODUCES] if str(k).strip())
    return ()


def missing_keys(output: dict[str, Any] | None, schema: dict[str, Any] | None) -> tuple[str, ...]:
    """The declared keys the output does not have. Empty means the contract was met.

    `output is None` counts as producing nothing, which is the honest reading: a task that
    declared an output and returned nothing has not produced it.
    """
    needed = required_keys(schema)
    if not needed:
        return ()
    present = set(output or {})
    return tuple(k for k in needed if k not in present)


def contract_violations(
    output: dict[str, Any] | None, schema: dict[str, Any] | None
) -> tuple[str, ...]:
    """Validate a declared JSON Schema while preserving legacy key contracts.

    The registry never retrieves external resources. Local references generated
    by Pydantic remain supported. Formats follow JSON Schema's annotation
    semantics; factual accuracy still belongs to independent business validators.
    """
    if not schema:
        return ()
    normalized = dict(schema)
    if "produces" in normalized and "required" not in normalized:
        normalized["required"] = list(required_keys(normalized))
    try:
        dialect = normalized.get("$schema")
        if dialect is not None and dialect not in {
            "http://json-schema.org/draft-03/schema#",
            "http://json-schema.org/draft-04/schema#",
            "http://json-schema.org/draft-06/schema#",
            "http://json-schema.org/draft-07/schema#",
            "https://json-schema.org/draft/2019-09/schema",
            "https://json-schema.org/draft/2020-12/schema",
        }:
            return ("output declares an unsupported schema dialect",)
        cls = validator_for(normalized)
        cls.check_schema(normalized)
        # Reject non-JSON numbers and runtime truncation markers before shape
        # checking. JSON Schema alone treats NaN as a Python number.
        json.dumps(output or {}, allow_nan=False)
        pending: list[tuple[Any, str, int]] = [(output or {}, "output", 0)]
        while pending:
            value, path, depth = pending.pop()
            if depth > 64:
                return ("output exceeds the validation nesting limit",)
            if _is_truncated(value):
                return (path + " was truncated",)
            if isinstance(value, dict):
                pending.extend((v, path + "." + str(k), depth + 1) for k, v in value.items())
            elif isinstance(value, list):
                pending.extend((v, f"{path}[{i}]", depth + 1) for i, v in enumerate(value))
        validator = cls(normalized, registry=Registry())
        errors = []
        for error in validator.iter_errors(output or {}):
            path = "output" + "".join(
                f"[{p}]" if isinstance(p, int) else "." + p for p in error.absolute_path
            )
            # Paths and violated keywords are sufficient diagnostics. Avoid
            # copying sensitive artifact contents into failure messages.
            errors.append(path + " violates " + str(error.validator))
            if len(errors) >= 10:
                break
        return tuple(errors)
    except SchemaError:
        return ("output has a malformed schema declaration",)
    except Unresolvable:
        return ("output has an unresolved schema reference; external retrieval is disabled",)
    except TypeError, ValueError, RecursionError:
        return ("output or its schema is not valid finite JSON",)


def contract_repair_guidance(
    output: dict[str, Any] | None, schema: dict[str, Any] | None
) -> tuple[str, ...]:
    """Explain schema corrections to a model without repeating its artifact values.

    Audit diagnostics retain their terse form in ``contract_violations``. These
    instructions expose only declared schema expectations, with bounded size and
    no external reference retrieval.
    """
    violations = contract_violations(output, schema)
    fallback = tuple(item[:300] for item in violations[:10])
    if not violations or not schema or any(" violates " not in item for item in violations):
        return fallback
    normalized = dict(schema)
    if "produces" in normalized and "required" not in normalized:
        normalized["required"] = list(required_keys(normalized))
    declared_names: set[str] = set()
    pending = [normalized]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            properties = item.get("properties")
            if isinstance(properties, dict):
                declared_names.update(properties)
            required = item.get("required")
            if isinstance(required, list):
                declared_names.update(k for k in required if isinstance(k, str))
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)

    def declared_value(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, allow_nan=False)[:256]

    messages: list[str] = []
    remaining = 3000
    try:
        validator = validator_for(normalized)(normalized, registry=Registry())
        for error in validator.iter_errors(output or {}):
            path = "output" + "".join(
                f"[{part}]"
                if isinstance(part, int)
                else "." + (part if part in declared_names else "*")
                for part in error.absolute_path
            )
            keyword = str(error.validator)
            expectation = "must satisfy " + keyword
            if (
                keyword == "required"
                and isinstance(error.instance, dict)
                and isinstance(error.validator_value, list)
            ):
                missing = [key for key in error.validator_value if key not in error.instance]
                expectation = "must include required keys " + declared_value(missing)
            elif keyword in {
                "const",
                "enum",
                "type",
                "pattern",
                "minLength",
                "maxLength",
                "minItems",
                "maxItems",
                "minimum",
                "maximum",
                "exclusiveMinimum",
                "exclusiveMaximum",
                "uniqueItems",
                "additionalProperties",
            }:
                expectation += " = " + declared_value(error.validator_value)
            message = (path[:128] + ": " + expectation)[:384]
            if message in messages:
                continue
            message = message[:remaining]
            messages.append(message)
            remaining -= len(message)
            if len(messages) >= 10 or remaining <= 0:
                break
    except Unresolvable, TypeError, ValueError, RecursionError:
        return fallback
    return tuple(messages) or fallback


def describe_mismatch(output: dict[str, Any] | None, schema: dict[str, Any] | None) -> str:
    """A sentence a person can act on, naming what was required and what arrived.

    Both halves, because "it did not do what it said" without saying which part is the kind of
    message that gets a task retried without anybody looking at why.

    **And a third case, which is not a failure of the department.** A value the model
    began and did not finish is a *platform* fault — the answer was cut off in transit,
    not withheld — and it is reported as such. Measured on a real procurement run: a
    department produced exactly the right answer and it was truncated, and the message
    said `produced nothing`. That is a confident, specific and wrong statement about
    work that was done, and it sends the review loop to rerun the same work forever.
    """
    needed = required_keys(schema)
    present = sorted(output or {})
    if present and all(_is_truncated(v) for v in (output or {}).values()):
        return (
            f"this task said it would produce {', '.join(needed)}, and began "
            f"{', '.join(present)} but every value was cut off before it finished. "
            "This is a runtime fault, not a department that declined to answer: the "
            "answer was truncated, so the task is recorded as failed and the keys it did "
            "not reach are not counted as produced"
        )
    if present and any(_is_truncated(v) for v in (output or {}).values()):
        cut = sorted(k for k, v in (output or {}).items() if _is_truncated(v))
        return (
            f"this task said it would produce {', '.join(needed)}, and produced "
            f"{', '.join(present)} — but {', '.join(cut)} was cut off mid-answer. "
            "The missing part is a runtime limit, not missing work"
        )
    return (
        f"this task said it would produce {', '.join(needed)}, and produced "
        f"{', '.join(present) if present else 'nothing'}. A task that does not produce what "
        "it declared has not done the work, so it is recorded as failed rather than finished"
    )


def _is_truncated(value: Any) -> bool:
    """True for a value the runtime knows was cut off.

    Duck-typed on the marker rather than imported from the runtime, because this is
    `domain/` and it may not import upward. The marker is a `str` subclass carrying a
    `truncated` property, and anything else — including a plain string the model wrote
    itself — is not truncated.
    """
    return getattr(value, "truncated", False) is True


#: Marks "this text was searched and the key was not in it", distinct from a found
#: `None` value. Without it a legitimately-null answer and an absent one merge,
#: and the repair either drops a real answer or invents one.
_ABSENT: Any = object()


def _find_key_value(text: str, key: str) -> Any:
    """The value stored under `key` in a prose/JSON-ish text, or `_ABSENT`.

    Exact key-name match only, and the value must parse as JSON. A miss returns
    `_ABSENT` rather than raising, because a summary that never mentions the key
    is the normal case, not an error — most summaries are prose around a partial
    object, not the object itself.
    """
    match = re.search(r'"' + re.escape(key) + r'"\s*:\s*(' + _VALUE_PATTERN + r")", text)
    if match is None:
        return _ABSENT
    try:
        return json.loads(match.group(1))
    except json.JSONDecodeError, ValueError:
        return _ABSENT


def repair_from_text(
    output: dict[str, Any] | None, schema: dict[str, Any] | None, text: str
) -> dict[str, Any]:
    """Fill missing contract keys from a free-text summary, deterministically.

    The department did the work and the answer exists — in `executions.summary`,
    in the previous attempt's prose the office carried into the rerun — but the
    parsed `output` map lost it: prose instead of an object, a truncated tail,
    keys translated into another language. Failing that task throws away work
    that was done and sends the review loop to re-derive it at full model cost.

    Only keys actually found under their exact declared name count. Anything not
    found stays missing and the task still fails honestly. Nothing is invented,
    translated back, or generated: the repair reads, it does not write prose.
    """
    repaired = dict(output or {})
    if not text:
        return repaired
    for key in missing_keys(output, schema):
        value = _find_key_value(text, key)
        if value is not _ABSENT:
            repaired[key] = value
    return repaired


__all__ = [
    "PRODUCES",
    "REQUIRED",
    "describe_mismatch",
    "missing_keys",
    "repair_from_text",
    "required_keys",
]
