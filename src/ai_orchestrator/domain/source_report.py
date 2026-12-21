"""Source-grounded document reports and exact VND comparison rules. No I/O."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

CLASSIFICATIONS = ("public", "internal", "confidential", "restricted", "secret")

#: Scripts a report must not *introduce*: the prose is written in the sources'
#: language, so a character from one of these ranges is leakage unless the
#: sources themselves contain it. This is the deterministic half of the
#: content-quality rule -- an observed live failure mixed the Chinese term
#: 筛查 into an otherwise Vietnamese finding while its quote stayed Vietnamese.
_FOREIGN_SCRIPT_RANGES: tuple[tuple[int, int], ...] = (
    (0x0370, 0x03FF),  # Greek
    (0x0400, 0x04FF),  # Cyrillic
    (0x0530, 0x058F),  # Armenian
    (0x0590, 0x05FF),  # Hebrew
    (0x0600, 0x06FF),  # Arabic
    (0x0900, 0x097F),  # Devanagari
    (0x0E00, 0x0E7F),  # Thai
    (0x3040, 0x30FF),  # Hiragana / Katakana
    (0x3400, 0x4DBF),  # CJK Unified Ideographs Extension A
    (0x4E00, 0x9FFF),  # CJK Unified Ideographs
    (0xAC00, 0xD7AF),  # Hangul syllables
    (0xF900, 0xFAFF),  # CJK compatibility ideographs
    (0x20000, 0x2FA1F),  # CJK extensions B-F and compatibility supplement
)


def foreign_script_leakage(text: str, source_characters: set[str]) -> list[str]:
    """Characters in *text* from a script the sources never use.

    Returns a sorted, de-duplicated list. A character is allowed when it falls
    outside every foreign range, or when the selected sources already contain
    it, so a genuinely multilingual source is not misflagged.
    """
    leaked: set[str] = set()
    for char in text:
        code = ord(char)
        if char in source_characters:
            continue
        if any(low <= code <= high for low, high in _FOREIGN_SCRIPT_RANGES):
            leaked.add(char)
    return sorted(leaked)


def highest_classification(values: list[str]) -> str:
    return max(("internal", *values), key=CLASSIFICATIONS.index)


#: The vocabulary a claim may use. A derived score, a threshold application and a
#: recommendation are never ``confirmed_fact``: the source may confirm the rule,
#: but applying it is a calculation. ``proposed`` is the only honest label for a
#: Go/No-Go recommendation that still awaits a person.
GROUNDING_LABELS = ("confirmed_fact", "inferred", "proposed", "missing")

#: A rule belongs either to the official SOP or to the operator's trial policy.
#: Keeping the scope on every rule is what stops the two from being merged into a
#: single "confirmed" basis (the audit's second business gap).
RULE_SCOPES = ("official_sop", "operator_test")

SALES_SOP_CODE = "ONX-FO-BD-SOP-001"
SALES_DELIVERABLE_KEYS = (
    "opportunity_record",
    "exclusion_screen",
    "score",
    "go_no_go",
    "reason",
)

RISK_FIELDS = (
    "risk",
    "basis",
    "conditional_impact",
    "confirming_owner",
    "next_action",
)

#: Values that pretend to name an owner while naming nobody. A risk cannot be
#: handed to "TBD"; that is the same as leaving the field empty.
_UNNAMED_OWNERS = {"", "tbd", "tba", "n/a", "na", "none", "unknown", "anyone", "team"}


def _normalise_text(value: str) -> str:
    """Whitespace/case-insensitive comparison key for names and rule prose."""
    return " ".join(value.split()).casefold()


def _requirement_names(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError(label + " must be a nonempty array of names")
    names: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(label + " must contain nonempty string names")
        key = _normalise_text(item)
        if key in seen:
            raise ValueError(label + " must not contain duplicate names")
        seen.add(key)
        names.append(item.strip())
    return tuple(names)


def _requirement_rules(value: Any, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError(label + " must be an array of rules")
    rules: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(label + " must contain nonempty strings")
        key = _normalise_text(item)
        if key in seen:
            raise ValueError(label + " must not contain duplicate rules")
        seen.add(key)
        rules.append(item.strip())
    return tuple(rules)


def _requirement_scopes(
    raw: Any, names: tuple[str, ...], label: str
) -> tuple[tuple[str, str], ...]:
    """Absent legacy scope metadata means operator input, never official policy.

    Explicit mappings are confirmed input, not claims extracted from model output.
    Requiring exact coverage prevents an omitted field inheriting official status.
    """
    if raw is None:
        return tuple((name, "operator_test") for name in names)
    if not isinstance(raw, dict):
        raise ValueError(label + " must be an object mapping every required name to its scope")
    expected = {_normalise_text(name) for name in names}
    normalised: dict[str, str] = {}
    for name, scope in raw.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError(label + " needs nonempty names")
        key = _normalise_text(name)
        if key in normalised or scope not in RULE_SCOPES:
            raise ValueError(label + " has duplicate names or an invalid scope")
        normalised[key] = scope
    if set(normalised) != expected:
        raise ValueError(label + " must cover the confirmed required names exactly")
    return tuple((name, normalised[_normalise_text(name)]) for name in names)


@dataclass(frozen=True, slots=True)
class SalesRequirements:
    """Confirmed operator input that is the sole authority for a Sales report.

    The model output is evidence, never authority: required field names, screening
    criteria, rubric points, threshold and the official/operator rule split all
    come from the operator's confirmed input. The report validator compares the
    model's claims against this object, so relabelling a rule or inventing a
    weight cannot turn a proposal into an official SOP rule.

    `rubric` is a tuple of ``(criterion, max_points)`` pairs. Parsing is strict on
    purpose: a malformed, boolean, negative, duplicate or ambiguous requirement is
    rejected at the boundary instead of being silently coerced into a plausible
    rubric.
    """

    required_crm_fields: tuple[str, ...]
    screening_criteria: tuple[str, ...]
    rubric: tuple[tuple[str, int], ...]
    threshold: int | None
    threshold_scope: str
    official_rules: tuple[str, ...]
    operator_rules: tuple[str, ...]
    confirmed_by: str
    crm_field_scopes: tuple[tuple[str, str], ...] = ()
    screening_scopes: tuple[tuple[str, str], ...] = ()

    @property
    def maximum(self) -> int:
        return sum(points for _, points in self.rubric)

    @classmethod
    def parse(cls, raw: Any) -> SalesRequirements:
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, dict):
            raise ValueError("sales_requirements must be an object")
        expected = {
            "required_crm_fields",
            "screening_criteria",
            "rubric",
            "threshold",
            "threshold_scope",
            "official_rules",
            "operator_rules",
            "confirmed_by",
        }
        optional = {"crm_field_scopes", "screening_scopes"}
        if not expected <= set(raw) or set(raw) - expected - optional:
            raise ValueError(
                "sales_requirements must contain exactly: " + ", ".join(sorted(expected))
            )
        required_crm_fields = _requirement_names(
            raw["required_crm_fields"], "sales_requirements.required_crm_fields"
        )
        screening_criteria = _requirement_names(
            raw["screening_criteria"], "sales_requirements.screening_criteria"
        )

        raw_rubric = raw["rubric"]
        if not isinstance(raw_rubric, list) or not raw_rubric:
            raise ValueError("sales_requirements.rubric must be a nonempty array")
        rubric: list[tuple[str, int]] = []
        seen_criteria: set[str] = set()
        for component in raw_rubric:
            if not isinstance(component, dict) or set(component) != {"criterion", "max_points"}:
                raise ValueError("Each rubric component needs exactly criterion and max_points")
            criterion = component["criterion"]
            if not isinstance(criterion, str) or not criterion.strip():
                raise ValueError("Each rubric component needs a nonempty criterion")
            key = _normalise_text(criterion)
            if key in seen_criteria:
                raise ValueError("Rubric criteria must not be duplicated")
            seen_criteria.add(key)
            points = component["max_points"]
            if isinstance(points, bool) or not isinstance(points, int) or points <= 0:
                raise ValueError("Each rubric max_points must be a positive integer")
            rubric.append((criterion.strip(), points))

        total = sum(points for _, points in rubric)
        threshold = raw["threshold"]
        if threshold is not None and (
            isinstance(threshold, bool)
            or not isinstance(threshold, int)
            or threshold < 0
            or threshold > total
        ):
            raise ValueError(
                "sales_requirements.threshold must be null or an integer within rubric"
            )
        threshold_scope = raw["threshold_scope"]
        if threshold_scope not in RULE_SCOPES:
            raise ValueError(
                "sales_requirements.threshold_scope must be official_sop or operator_test"
            )

        official_rules = _requirement_rules(
            raw["official_rules"], "sales_requirements.official_rules"
        )
        operator_rules = _requirement_rules(
            raw["operator_rules"], "sales_requirements.operator_rules"
        )
        if {_normalise_text(rule) for rule in official_rules} & {
            _normalise_text(rule) for rule in operator_rules
        }:
            raise ValueError("A rule cannot be both an official SOP rule and an operator rule")

        confirmed_by = raw["confirmed_by"]
        if not isinstance(confirmed_by, str) or not confirmed_by.strip():
            raise ValueError("sales_requirements.confirmed_by must name who confirmed the input")

        return cls(
            required_crm_fields=required_crm_fields,
            screening_criteria=screening_criteria,
            rubric=tuple(rubric),
            threshold=threshold,
            threshold_scope=threshold_scope,
            official_rules=official_rules,
            operator_rules=operator_rules,
            confirmed_by=confirmed_by.strip(),
            crm_field_scopes=_requirement_scopes(
                raw.get("crm_field_scopes"), required_crm_fields, "crm_field_scopes"
            ),
            screening_scopes=_requirement_scopes(
                raw.get("screening_scopes"), screening_criteria, "screening_scopes"
            ),
        )


def is_sales_contract(sop_keys: tuple[str, ...] | None, sop_code: str | None = None) -> bool:
    """True when the selected SOP is Sales opportunity qualification.

    Detected from the SOP code when the caller has it, otherwise from the exact
    deliverable keys the Sales SOP declares. The fallback keeps every existing
    caller that only passes ``sop_keys`` on the structural contract.
    """
    if sop_code:
        return sop_code == SALES_SOP_CODE
    return bool(sop_keys) and set(sop_keys or ()) == set(SALES_DELIVERABLE_KEYS)


def _string(min_length: int = 1, **extra: Any) -> dict[str, Any]:
    return {"type": "string", "minLength": min_length, **extra}


def _nullable_string() -> dict[str, Any]:
    return {"type": ["string", "null"]}


def _sales_contract_schema(
    requirements: SalesRequirements | None = None,
) -> dict[str, Any]:
    """The Sales-only structural fields, added beside the shared SOP layer.

    A free-form `deliverables` string cannot tell a confirmed source fact from a
    derived score, cannot carry a five-part risk, and cannot say that a decision
    still awaits a person. These fields are what the writer and the export consume.

    When confirmed operator requirements are present their exact names become the
    schema enums, so the model cannot invent an extra CRM field or criterion even
    before the validator sees the output.
    """
    crm_field_schema = _string()
    criterion_schema = _string()
    rule_schema = _string(8)
    rubric_criterion_schema = _string()
    if requirements is not None:
        crm_field_schema["enum"] = list(requirements.required_crm_fields)
        criterion_schema["enum"] = list(requirements.screening_criteria)
        rule_schema["enum"] = list(requirements.official_rules + requirements.operator_rules)
        rubric_criterion_schema["enum"] = [criterion for criterion, _ in requirements.rubric]
    return {
        "crm_fields": {
            "type": "array",
            "minItems": 1,
            "maxItems": 30,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "field": crm_field_schema,
                    "value": _string(),
                    "grounding": {"type": "string", "enum": list(GROUNDING_LABELS)},
                    "rule_scope": {"type": "string", "enum": list(RULE_SCOPES)},
                    "source_id": _nullable_string(),
                },
                "required": ["field", "value", "grounding", "rule_scope", "source_id"],
            },
        },
        "screening": {
            "type": "array",
            "minItems": 1,
            "maxItems": 30,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "criterion": criterion_schema,
                    "status": {
                        "type": "string",
                        "enum": ["pass", "fail", "unverified", "not_applicable"],
                    },
                    "grounding": {"type": "string", "enum": list(GROUNDING_LABELS)},
                    "rule_scope": {"type": "string", "enum": list(RULE_SCOPES)},
                    "source_id": _nullable_string(),
                },
                "required": ["criterion", "status", "grounding", "rule_scope", "source_id"],
            },
        },
        "rules": {
            "type": "array",
            "minItems": 1,
            "maxItems": 30,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "rule": rule_schema,
                    "rule_scope": {"type": "string", "enum": list(RULE_SCOPES)},
                    "source_id": _nullable_string(),
                },
                "required": ["rule", "rule_scope", "source_id"],
            },
        },
        "score_analysis": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "value": {"type": "integer", "minimum": 0},
                "maximum": {"type": "integer", "minimum": 1},
                "threshold": {"type": ["integer", "null"], "minimum": 0},
                "threshold_scope": {"type": "string", "enum": list(RULE_SCOPES)},
                "grounding": {"type": "string", "enum": ["inferred"]},
                "calculation": _string(4),
                "components": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 30,
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "criterion": rubric_criterion_schema,
                            "weight": {"type": "integer", "minimum": 1},
                            "value": {"type": "integer", "minimum": 0},
                        },
                        "required": ["criterion", "weight", "value"],
                    },
                },
                # A numeric score is verified only when an authoritative rubric
                # exists. Without one the model must submit it as unverified; the
                # validator refuses a self-declared "verified" claim.
                "verification": {"type": "string", "enum": ["verified", "unverified"]},
            },
            "required": [
                "value",
                "maximum",
                "threshold",
                "threshold_scope",
                "grounding",
                "calculation",
                "components",
                "verification",
            ],
        },
        "risks": {
            "type": "array",
            "minItems": 1,
            "maxItems": 20,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {key: _string() for key in RISK_FIELDS},
                "required": list(RISK_FIELDS),
            },
        },
        "decision": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "recommendation": {
                    "type": "string",
                    "enum": ["Go", "No-Go", "Hold"],
                },
                "reason": _string(8),
                # A recommendation is never an autonomous decision. The constant
                # is in the wire schema, so a model cannot set it to `false` and
                # claim it decided.
                "awaiting_authority": {"type": "boolean", "enum": [True]},
            },
            "required": ["recommendation", "reason", "awaiting_authority"],
        },
    }


def sop_deliverable_keys(sop: Any) -> tuple[str, ...]:
    """The deliverable keys a playbook SOP declares, as a tuple.

    Reads `required` from anything shaped like a `PlaybookSop` so the domain does
    not import the application layer. An SOP that declares nothing yields an
    empty tuple, which callers treat as "no SOP-deliverables layer".
    """
    required = getattr(sop, "required", None)
    if not required:
        return ()
    return tuple(str(key) for key in required if str(key).strip())


def report_schema(
    comparison: bool,
    sop_keys: tuple[str, ...] | None = None,
    sop_code: str | None = None,
    sales_requirements: SalesRequirements | dict[str, Any] | None = None,
) -> dict[str, Any]:
    requirements = (
        SalesRequirements.parse(sales_requirements) if sales_requirements is not None else None
    )
    fields: dict[str, Any] = {
        "summary": {"type": "string", "minLength": 20},
        "findings": {
            "type": "array",
            "minItems": 1,
            "maxItems": 20,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    k: {"type": "string", "minLength": 1}
                    for k in ("text", "source_id", "locator", "quote")
                },
                "required": ["text", "source_id", "locator", "quote"],
            },
        },
        "limitations": {"type": "array", "items": {"type": "string"}},
    }
    if comparison:
        fields.update(winner={"type": ["string", "null"]}, total_vnd={"type": ["integer", "null"]})
    if sop_keys:
        # Additive layer: only present when a playbook SOP was chosen. Without
        # this the schema above is byte-for-byte the pre-SOP contract.
        fields["deliverables"] = {
            "type": "object",
            "additionalProperties": False,
            "properties": {key: {"type": "string", "minLength": 1} for key in sop_keys},
            "required": list(sop_keys),
        }
        fields["grounding"] = {
            "type": "array",
            "minItems": 1,
            "maxItems": 20,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "deliverable": {"type": "string", "enum": list(sop_keys)},
                    "source_id": {"type": ["string", "null"]},
                    "claim": {"type": "string", "minLength": 1},
                    "basis": {"type": "string", "enum": list(GROUNDING_LABELS)},
                },
                "required": ["deliverable", "source_id", "claim", "basis"],
            },
        }
        if is_sales_contract(sop_keys, sop_code):
            fields.update(_sales_contract_schema(requirements))
            fields["deliverables"]["properties"]["score"]["description"] = (
                "Canonical score only: value/maximum, exactly matching score_analysis. "
                "Put explanations in score_analysis, never append another score or prose."
            )
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def compare_quotes(tables: list[dict[str, Any]]) -> dict[str, Any]:
    rows = [row for table in tables for row in table["rows"]]
    if len(rows) < 2:
        raise ValueError(
            "Supply at least two CSV quotes with "
            "quote_id,item,quantity,unit_price,delivery,certified"
        )
    ids: set[str] = set()
    scope: set[tuple[str, int]] = set()
    totals = {}
    for row in rows:
        try:
            quote_id = str(row["quote_id"]).strip()
            item = str(row["item"]).strip()
            numbers = [Decimal(str(row[key])) for key in ("quantity", "unit_price", "delivery")]
            if any(
                not n.is_finite() or n < 0 or n != n.to_integral_value() or n > 10**12
                for n in numbers
            ):
                raise ValueError("Quote numbers must be bounded non-negative VND integers")
            quantity, unit_price, delivery = map(int, numbers)
            certified = str(row["certified"]).strip().lower()
        except (KeyError, InvalidOperation, TypeError) as exc:
            raise ValueError(
                "Invalid quote row; required: quote_id,item,quantity,unit_price,delivery,certified"
            ) from exc
        if (
            not quote_id
            or not item
            or quote_id in ids
            or quantity <= 0
            or certified not in {"true", "false"}
        ):
            raise ValueError(
                "Quote ID must be unique; item, positive quantity "
                "and true/false certified are required"
            )
        ids.add(quote_id)
        scope.add((item, quantity))
        if certified == "true":
            totals[quote_id] = quantity * unit_price + delivery
    if len(scope) != 1:
        raise ValueError(
            "Compare one item and the same requested quantity; "
            "normalize units/currency before running"
        )
    if not totals:
        return {"winner": None, "total_vnd": None}
    winner = min(totals, key=lambda key: (totals[key], key))
    return {"winner": winner, "total_vnd": totals[winner]}


def _validate_sop_deliverables(
    output: dict[str, Any], sop_keys: tuple[str, ...], source_ids: set[str]
) -> None:
    """Enforce the additive SOP layer: exact deliverable keys and grounded bases.

    Only called when a SOP was selected, so the default cited-report contract is
    untouched. Raises ValueError with the same style as the rest of the validator.
    """
    deliverables = output["deliverables"]
    if (
        not isinstance(deliverables, dict)
        or set(deliverables) != set(sop_keys)
        or any(not isinstance(value, str) or not value.strip() for value in deliverables.values())
    ):
        raise ValueError(
            "Deliverables must contain exactly these non-empty keys: " + ", ".join(sop_keys)
        )
    grounding = output["grounding"]
    if (
        not isinstance(grounding, list)
        or not 1 <= len(grounding) <= 20
        or any(
            not isinstance(entry, dict)
            or set(entry) != {"deliverable", "source_id", "claim", "basis"}
            or entry["deliverable"] not in sop_keys
            or (
                entry["source_id"] is not None
                and (
                    not isinstance(entry["source_id"], str) or entry["source_id"] not in source_ids
                )
            )
            or (entry["basis"] != "missing" and entry["source_id"] is None)
            or not isinstance(entry["claim"], str)
            or not entry["claim"].strip()
            or entry["basis"] not in GROUNDING_LABELS
            for entry in grounding
        )
        or {
            entry["deliverable"]
            for entry in grounding
            if isinstance(entry, dict) and "deliverable" in entry
        }
        != set(sop_keys)
    ):
        raise ValueError(
            "Grounding must cover every deliverable with a valid source reference and one "
            "of " + ", ".join(GROUNDING_LABELS)
        )


def _source_field_values(crm_fields: list[dict[str, Any]], source_ids: set[str]) -> set[str]:
    """Field names/values a risk may cite: only confirmed facts with a real source.

    An inferred or missing CRM row is not evidence. Accepting every declared field
    let a model certify a risk by inventing a field, which is the provenance gap
    this restriction closes.
    """
    values: set[str] = set()
    for row in crm_fields:
        if row.get("grounding") != "confirmed_fact" or row.get("source_id") not in source_ids:
            continue
        for key in ("field", "value"):
            value = row.get(key)
            if isinstance(value, str) and value.strip():
                values.add(value.strip())
    return values


def _basis_is_grounded(basis: str, sources: list[dict[str, Any]], source_fields: set[str]) -> bool:
    """A risk basis is either an exact source passage or a declared source field.

    Exact means exact: a paraphrase, a translation or a summary is refused. This
    is what makes the risk table auditable instead of plausible prose.
    """
    if basis.strip() in source_fields:
        return True
    if len(basis) < 8:
        return False
    return any(basis in segment["text"] for source in sources for segment in source["segments"])


def _require_rule_scope(value: Any, where: str) -> None:
    if value not in RULE_SCOPES:
        raise ValueError(where + " rule_scope must be official_sop or operator_test")


def _rule_authorities(
    requirements: SalesRequirements | None, sop_guidance: dict[str, Any] | None
) -> tuple[dict[str, str], dict[str, str]]:
    """Normalised rule text mapped to the only scope it may claim.

    With confirmed operator requirements the authority is explicit. Without them,
    the SOP guidance (its steps and control point) is the only official text; a
    model may still label an operator trial rule, but never an official one it
    cannot point to.
    """
    official: dict[str, str] = {}
    operator: dict[str, str] = {}
    if requirements is not None:
        for rule in requirements.official_rules:
            official[_normalise_text(rule)] = "official_sop"
        for rule in requirements.operator_rules:
            operator[_normalise_text(rule)] = "operator_test"
        return official, operator
    if isinstance(sop_guidance, dict):
        texts: list[Any] = []
        steps = sop_guidance.get("steps")
        if isinstance(steps, list):
            texts.extend(steps)
        texts.append(sop_guidance.get("control_point"))
        for text in texts:
            if isinstance(text, str) and text.strip():
                official[_normalise_text(text)] = "official_sop"
    return official, operator


def _validate_sales_contract(
    output: dict[str, Any],
    sources: list[dict[str, Any]],
    source_ids: set[str],
    requirements: SalesRequirements | None = None,
    sop_guidance: dict[str, Any] | None = None,
) -> None:
    """Validate Sales opportunity structure, not just its presence.

    Each check below answers a gap named in the independent audit: an unstructured
    risk list, a score presented as a source fact, an operator trial rule merged
    with the official SOP, and a Go/No-Go that pretends to be a decision. When
    confirmed operator requirements exist they are the only authority for fields,
    criteria, weights, thresholds and rule scope.
    """
    crm_authority = {
        _normalise_text(name): scope
        for name, scope in (requirements.crm_field_scopes if requirements else ())
    }
    screening_authority = {
        _normalise_text(name): scope
        for name, scope in (requirements.screening_scopes if requirements else ())
    }
    crm_fields = output.get("crm_fields")
    if not isinstance(crm_fields, list) or not 1 <= len(crm_fields) <= 30:
        raise ValueError("Sales contract requires at least one CRM field")
    seen_fields: set[str] = set()
    for row in crm_fields:
        if not isinstance(row, dict) or set(row) != {
            "field",
            "value",
            "grounding",
            "rule_scope",
            "source_id",
        }:
            raise ValueError("Each CRM field needs field, value, grounding, rule_scope, source_id")
        if not isinstance(row["field"], str) or not row["field"].strip():
            raise ValueError("Each CRM field needs a non-empty field name")
        key = _normalise_text(row["field"])
        if key in seen_fields:
            raise ValueError("CRM fields must be declared at most once")
        seen_fields.add(key)
        if not isinstance(row["value"], str) or not row["value"].strip():
            raise ValueError("Each CRM field needs a value or an explicit missing marker")
        if row["grounding"] not in GROUNDING_LABELS:
            raise ValueError("CRM field grounding must be one of " + ", ".join(GROUNDING_LABELS))
        _require_rule_scope(row["rule_scope"], "CRM field")
        if row["grounding"] == "confirmed_fact" and row["source_id"] not in source_ids:
            raise ValueError("A confirmed_fact CRM field needs a selected source")
        if row["source_id"] is not None and row["source_id"] not in source_ids:
            raise ValueError("CRM field source_id must belong to the selected sources")
    if requirements is not None:
        expected_fields = {_normalise_text(name) for name in requirements.required_crm_fields}
        if seen_fields != expected_fields:
            raise ValueError(
                "CRM fields must match the confirmed operator requirements exactly: "
                + ", ".join(requirements.required_crm_fields)
            )

    for row in crm_fields:
        if row["rule_scope"] != crm_authority.get(_normalise_text(row["field"]), "operator_test"):
            raise ValueError("CRM field rule_scope must match its authoritative input scope")

    screening = output.get("screening")
    if not isinstance(screening, list) or not 1 <= len(screening) <= 30:
        raise ValueError("Sales contract requires at least one screening criterion")
    seen_criteria: set[str] = set()
    for row in screening:
        if not isinstance(row, dict) or set(row) != {
            "criterion",
            "status",
            "grounding",
            "rule_scope",
            "source_id",
        }:
            raise ValueError(
                "Each screening criterion needs criterion, status, grounding, rule_scope, source_id"
            )
        if not isinstance(row["criterion"], str) or not row["criterion"].strip():
            raise ValueError("Each screening criterion needs a name")
        key = _normalise_text(row["criterion"])
        if key in seen_criteria:
            raise ValueError("Screening criteria must be declared at most once")
        seen_criteria.add(key)
        if row["status"] not in {"pass", "fail", "unverified", "not_applicable"}:
            raise ValueError("Screening status must be pass, fail, unverified or not_applicable")
        if row["grounding"] not in GROUNDING_LABELS:
            raise ValueError("Screening grounding must be one of " + ", ".join(GROUNDING_LABELS))
        _require_rule_scope(row["rule_scope"], "Screening criterion")
        if row["grounding"] == "confirmed_fact" and row["source_id"] not in source_ids:
            raise ValueError("A confirmed_fact screening result needs a selected source")
        if row["source_id"] is not None and row["source_id"] not in source_ids:
            raise ValueError("Screening source_id must belong to the selected sources")
    if requirements is not None:
        expected_criteria = {_normalise_text(name) for name in requirements.screening_criteria}
        if seen_criteria != expected_criteria:
            raise ValueError(
                "Screening criteria must match the confirmed operator requirements exactly: "
                + ", ".join(requirements.screening_criteria)
            )

    for row in screening:
        if row["rule_scope"] != screening_authority.get(
            _normalise_text(row["criterion"]), "operator_test"
        ):
            raise ValueError(
                "Screening criterion rule_scope must match its authoritative input scope"
            )

    rules = output.get("rules")
    if not isinstance(rules, list) or not 1 <= len(rules) <= 30:
        raise ValueError("Sales contract requires the rules used, with their policy scope")
    official_authority, operator_authority = _rule_authorities(requirements, sop_guidance)
    for row in rules:
        if not isinstance(row, dict) or set(row) != {"rule", "rule_scope", "source_id"}:
            raise ValueError("Each rule needs rule, rule_scope and source_id")
        if not isinstance(row["rule"], str) or len(row["rule"].strip()) < 8:
            raise ValueError("Each rule needs a substantive description")
        _require_rule_scope(row["rule_scope"], "Rule")
        if row["source_id"] is not None and row["source_id"] not in source_ids:
            raise ValueError("Rule source_id must belong to the selected sources")
        key = _normalise_text(row["rule"])
        if requirements is not None:
            authority = official_authority.get(key) or operator_authority.get(key)
            if authority is None:
                raise ValueError(
                    "Each rule must match a confirmed official SOP or operator rule; "
                    "an invented rule is not authoritative"
                )
            if row["rule_scope"] != authority:
                raise ValueError(
                    "Rule scope must match its authoritative "
                    + authority
                    + " source; a model cannot relabel an operator rule as official_sop"
                )
        elif row["rule_scope"] == "official_sop" and key not in official_authority:
            raise ValueError(
                "An official_sop rule must match the supplied SOP guidance; "
                "otherwise declare the rule as operator_test"
            )

    score = output.get("score_analysis")
    if not isinstance(score, dict) or set(score) != {
        "value",
        "maximum",
        "threshold",
        "threshold_scope",
        "grounding",
        "calculation",
        "components",
        "verification",
    }:
        raise ValueError(
            "Sales contract requires a score_analysis object with value, maximum, "
            "threshold, threshold_scope, grounding, calculation, components and verification"
        )
    if (
        not isinstance(score["value"], int)
        or isinstance(score["value"], bool)
        or not isinstance(score["maximum"], int)
        or isinstance(score["maximum"], bool)
        or score["maximum"] <= 0
        or not 0 <= score["value"] <= score["maximum"]
    ):
        raise ValueError("Score value must be an integer within its declared maximum")
    if score["threshold"] is not None and (
        not isinstance(score["threshold"], int)
        or isinstance(score["threshold"], bool)
        or not 0 <= score["threshold"] <= score["maximum"]
    ):
        raise ValueError("Score threshold must be null or an integer within the maximum")
    _require_rule_scope(score["threshold_scope"], "Score threshold")
    if score["grounding"] != "inferred":
        raise ValueError("A derived score is inferred, never a confirmed source fact")
    if not isinstance(score["calculation"], str) or not score["calculation"].strip():
        raise ValueError("A derived score needs its calculation")

    components = score["components"]
    if not isinstance(components, list) or not 1 <= len(components) <= 30:
        raise ValueError("A derived score needs one component per rubric criterion")
    component_values: list[int] = []
    component_weights: list[int] = []
    seen_components: set[str] = set()
    component_map: dict[str, int] = {}
    for component in components:
        if not isinstance(component, dict) or set(component) != {
            "criterion",
            "weight",
            "value",
        }:
            raise ValueError("Each score component needs criterion, weight and value")
        criterion = component["criterion"]
        if not isinstance(criterion, str) or not criterion.strip():
            raise ValueError("Each score component needs a nonempty criterion")
        key = _normalise_text(criterion)
        if key in seen_components:
            raise ValueError("Score component criteria must not be duplicated")
        seen_components.add(key)
        weight = component["weight"]
        value = component["value"]
        if (
            isinstance(weight, bool)
            or not isinstance(weight, int)
            or weight <= 0
            or isinstance(value, bool)
            or not isinstance(value, int)
            or not 0 <= value <= weight
        ):
            raise ValueError("Each component weight must be positive and 0 <= value <= weight")
        component_values.append(value)
        component_weights.append(weight)
        component_map[key] = weight
    if sum(component_values) != score["value"]:
        raise ValueError("Score value must equal the sum of its component values")
    if sum(component_weights) != score["maximum"]:
        raise ValueError("Score maximum must equal the sum of its component weights")

    canonical_calculation = " + ".join(str(value) for value in component_values)
    canonical_calculation += " = " + str(score["value"])
    if canonical_calculation != score["calculation"]:
        raise ValueError(
            "Score calculation must state the rubric arithmetic (" + canonical_calculation + ")"
        )

    if requirements is not None:
        expected_rubric = {
            _normalise_text(criterion): points for criterion, points in requirements.rubric
        }
        if component_map != expected_rubric:
            raise ValueError(
                "Score components must match the confirmed rubric criteria and weights exactly"
            )
        if score["threshold"] != requirements.threshold:
            raise ValueError("Score threshold must match the confirmed operator threshold")
        if score["threshold_scope"] != requirements.threshold_scope:
            raise ValueError("Score threshold_scope must match the confirmed authoritative scope")
        if score["verification"] != "verified":
            raise ValueError("A score against a confirmed rubric must be marked verified")
    else:
        if score["verification"] != "unverified":
            raise ValueError(
                "A score without a confirmed rubric is unverified; request or flag the missing "
                "rubric instead of claiming it is verified"
            )

    deliverable_score = output["deliverables"]["score"]
    score_marker = f"{score['value']}/{score['maximum']}"
    if score_marker != deliverable_score:
        raise ValueError(
            "deliverables.score must equal only the validated score '" + score_marker + "'"
        )

    source_fields = _source_field_values(crm_fields, source_ids)
    risks = output.get("risks")
    if not isinstance(risks, list) or not 1 <= len(risks) <= 20:
        raise ValueError("Sales contract requires at least one main risk, not only missing facts")
    for row in risks:
        if not isinstance(row, dict) or set(row) != set(RISK_FIELDS):
            raise ValueError(
                "Each risk needs " + ", ".join(RISK_FIELDS) + "; a missing-facts list is invalid"
            )
        if any(not isinstance(row[key], str) or not row[key].strip() for key in RISK_FIELDS):
            raise ValueError("Every risk field must be a non-empty string")
        if not _basis_is_grounded(row["basis"], sources, source_fields):
            raise ValueError(
                "Risk basis must be a verbatim passage from a selected source or a declared "
                "source field; paraphrase is not evidence"
            )
        owner = row["confirming_owner"].strip().lower()
        if owner in _UNNAMED_OWNERS:
            raise ValueError("Each risk needs a named role or person who can confirm it")
        if len(row["next_action"].strip()) < 4:
            raise ValueError("Each risk needs a concrete next action")

    decision = output.get("decision")
    if not isinstance(decision, dict) or set(decision) != {
        "recommendation",
        "reason",
        "awaiting_authority",
    }:
        raise ValueError(
            "Sales contract requires decision with recommendation, reason and awaiting_authority"
        )
    if decision["recommendation"] not in {"Go", "No-Go", "Hold"}:
        raise ValueError("Decision recommendation must be Go, No-Go or Hold")
    if not isinstance(decision["reason"], str) or len(decision["reason"].strip()) < 8:
        raise ValueError("Decision recommendation needs a substantive reason")
    if decision["awaiting_authority"] is not True:
        raise ValueError(
            "Go/No-Go is a recommendation awaiting a person; an autonomous decision is refused"
        )

    # The grounding table must not launder a derived score or a recommendation as
    # a confirmed source fact. The labels are the audit's third business gap.
    for entry in output["grounding"]:
        if entry["deliverable"] == "score" and entry["basis"] == "confirmed_fact":
            raise ValueError("A derived score is inferred, not a confirmed_fact")
        if entry["deliverable"] == "go_no_go" and entry["basis"] == "confirmed_fact":
            raise ValueError("Go/No-Go is a proposed recommendation, not a confirmed_fact")


def revision_relation(input_payload: dict[str, Any]) -> dict[str, Any] | None:
    """The revision envelope, accepting the two names the platform uses."""
    relation = input_payload.get("source_revision")
    return relation if isinstance(relation, dict) else None


def validate_revision_lineage(
    *,
    original_task_id: str,
    original_goal: str,
    original_input: dict[str, Any],
    revision_goal: str,
    revision_input: dict[str, Any],
) -> None:
    """A revision may change sources, never the goal, the SOP or its lineage.

    Called by the API layer before a revision task is created. Kept in the domain
    so it is testable without a database and so "revision" has one definition.
    """
    if revision_goal.strip() != original_goal.strip():
        raise ValueError("A revision must preserve the original goal")
    if revision_input.get("sop_code") != original_input.get("sop_code"):
        raise ValueError("A revision must preserve the chosen SOP")
    if list(revision_input.get("sop_keys") or []) != list(original_input.get("sop_keys") or []):
        raise ValueError("A revision must preserve the SOP deliverable keys")
    if revision_input.get("sales_requirements") != original_input.get("sales_requirements"):
        raise ValueError("A revision must preserve the confirmed operator sales requirements")
    relation = revision_relation(revision_input)
    if relation is None:
        raise ValueError("A revision must declare its relation to the previous task")
    previous = relation.get("previous_task_id") or relation.get("revises_task_id")
    if previous != original_task_id:
        raise ValueError("A revision must name the previous task it revises")
    if not relation.get("previous_manifest_id"):
        raise ValueError("A revision must preserve the relation to the original sources")
    version = relation.get("version", relation.get("revision_version"))
    if version is not None and (not isinstance(version, int) or version < 2):
        raise ValueError("A revision version must be an integer of at least 2")


def validate_report(
    output: dict[str, Any],
    sources: list[dict[str, Any]],
    expected: dict[str, Any] | None = None,
    sop_keys: tuple[str, ...] | None = None,
    sop_code: str | None = None,
    sop_guidance: dict[str, Any] | None = None,
    sales_requirements: SalesRequirements | dict[str, Any] | None = None,
) -> None:
    requirements = (
        SalesRequirements.parse(sales_requirements) if sales_requirements is not None else None
    )
    required = {"summary", "findings", "limitations"} | (set(expected) if expected else set())
    deliverable = bool(sop_keys)
    sales = deliverable and is_sales_contract(tuple(sop_keys or ()), sop_code)
    if deliverable:
        required = required | {"deliverables", "grounding"}
        if sales:
            required = required | {
                "crm_fields",
                "screening",
                "rules",
                "score_analysis",
                "risks",
                "decision",
            }
    if set(output) != required:
        missing = ", ".join(sorted(required - set(output))) or "none"
        extra = ", ".join(sorted(set(output) - required)) or "none"
        raise ValueError(
            "Return exactly the declared report fields; "
            f"missing fields: {missing}; undeclared fields: {extra}"
        )
    if not isinstance(output["summary"], str) or len(output["summary"].strip()) < 20:
        raise ValueError(
            "Return a substantive summary of at least 20 non-padding characters "
            "containing the requested work product; punctuation alone is not a report"
        )
    findings = output["findings"]
    if not isinstance(findings, list) or not 1 <= len(findings) <= 20:
        raise ValueError("Report requires 1-20 grounded findings")
    if not isinstance(output["limitations"], list) or any(
        not isinstance(x, str) for x in output["limitations"]
    ):
        raise ValueError("Limitations must be a list of strings")
    if deliverable:
        _validate_sop_deliverables(
            output, tuple(sop_keys or ()), {source["id"] for source in sources}
        )
        if sales:
            _validate_sales_contract(
                output,
                sources,
                {source["id"] for source in sources},
                requirements,
                sop_guidance,
            )
    segments = {
        (source["id"], s["locator"]): s["text"] for source in sources for s in source["segments"]
    }
    covered = set()
    for finding in findings:
        if not isinstance(finding, dict) or set(finding) != {
            "text",
            "source_id",
            "locator",
            "quote",
        }:
            raise ValueError("Each finding needs text, source_id, locator and verbatim quote")
        if any(not isinstance(value, str) or not value.strip() for value in finding.values()):
            raise ValueError("Finding values must be non-empty strings")
        key = (finding["source_id"], finding["locator"])
        if (
            key not in segments
            or len(finding["quote"]) < 8
            or finding["quote"] not in segments[key]
        ):
            raise ValueError(
                "Citation must reference a selected source locator "
                "and an exact quote of at least 8 characters"
            )
        covered.add(finding["source_id"])
    if covered != {s["id"] for s in sources}:
        raise ValueError("Every selected source needs at least one grounded finding")
    # Surface-integrity guard: the report is written in the sources' language.
    # A quote can be an exact substring while the finding text around it leaks a
    # foreign script (the live 筛查 case), so check the prose, not the citation.
    source_characters = set("".join(segments.values()))
    prose = [output["summary"], *(f["text"] for f in findings), *output["limitations"]]
    if deliverable:
        # SOP prose is held to the same language check as the report body.
        prose.extend(output["deliverables"].values())
        prose.extend(entry["claim"] for entry in output["grounding"])
    leaked = sorted(
        {char for text in prose for char in foreign_script_leakage(text, source_characters)}
    )
    if leaked:
        raise ValueError(
            "Report prose uses characters from a script absent from the sources "
            "(write in the sources' language): " + "".join(leaked)
        )
    if expected is not None and any(
        output.get(key) != value or isinstance(output.get(key), bool)
        for key, value in expected.items()
    ):
        raise ValueError(
            "Quote winner/total must match the deterministic eligibility and VND calculation: "
            + str(expected)
        )
