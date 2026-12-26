"""Structured, host-neutral CI expression and condition AST nodes.

Every reference to job outputs, step outputs, matrix axes, workflow
inputs, secrets, variables, runner attributes, trigger events, and file
hashes is represented as a typed node. Constructors reject raw host
expression tokens so foreign syntax never crosses backend boundaries.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, TypeAlias

from livery.ci._errors import ExpressionError

#: Allowed runner metadata fields for [livery.ci.RunnerRef][].
RunnerField: TypeAlias = Literal["os", "arch", "temp"]
"""Runner metadata fields supported by [livery.ci.RunnerRef][]."""

#: Allowed trigger event metadata fields for [livery.ci.EventRef][].
EventField: TypeAlias = Literal[
    "name",
    "ref",
    "sha",
    "action",
    "label",
    "pr_number",
    "run_id",
    "workflow",
    "default_branch",
]
"""Trigger event fields supported by [livery.ci.EventRef][]."""

_RUNNER_FIELDS: frozenset[str] = frozenset({"os", "arch", "temp"})
_EVENT_FIELDS: frozenset[str] = frozenset(
    {
        "name",
        "ref",
        "sha",
        "action",
        "label",
        "pr_number",
        "run_id",
        "workflow",
        "default_branch",
    }
)

_FOREIGN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Actions expression '${{'", re.compile(r"\$\{\{")),
    ("GitLab input interpolation '$[['", re.compile(r"\$\[\[")),
    ("GitLab predefined variable '$CI_*'", re.compile(r"\$\{?CI_[A-Z0-9_]+")),
)


def reject_foreign_syntax(value: str, *, context: str = "IR field") -> str:
    """Validate that *value* contains no raw host-specific expression tokens.

    Args:
        value: String value supplied to an IR node or expression.
        context: Human-readable field label for diagnostic messages.

    Returns:
        The unmodified *value* when clean.

    Raises:
        ExpressionError: When *value* embeds raw Actions or GitLab tokens.
    """
    for label, pattern in _FOREIGN_PATTERNS:
        if pattern.search(value):
            raise ExpressionError(
                f"{context} must use structured expression nodes, not raw"
                f" {label}: {value!r}"
            )
    return value


def _require_identifier(value: str, *, label: str) -> str:
    reject_foreign_syntax(value, context=label)
    if not value or not value.strip():
        raise ExpressionError(f"{label} must be non-empty")
    return value


def _validate_expr_value(value: ExprValue, *, context: str) -> None:
    if isinstance(value, str):
        reject_foreign_syntax(value, context=context)


@dataclass(frozen=True)
class LiteralVal:
    """Scalar literal value inside a structured CI expression.

    Attributes:
        value: String, integer, or boolean constant.
    """

    value: str | int | bool

    def __post_init__(self) -> None:
        """Reject raw host expression syntax in string literals."""
        if isinstance(self.value, str):
            reject_foreign_syntax(self.value, context="LiteralVal.value")


@dataclass(frozen=True)
class OutputRef:
    """Reference to a named output produced by an upstream job.

    Attributes:
        job: Upstream job identifier.
        output: Output key exported by *job*.
    """

    job: str
    output: str

    def __post_init__(self) -> None:
        """Validate job and output identifiers."""
        _require_identifier(self.job, label="OutputRef.job")
        _require_identifier(self.output, label="OutputRef.output")


@dataclass(frozen=True)
class StepOutputRef:
    """Reference to a named output produced by an earlier step in the same job.

    Attributes:
        step_id: Earlier step identifier.
        output: Output key written by *step_id*.
    """

    step_id: str
    output: str

    def __post_init__(self) -> None:
        """Validate step identifier and output name."""
        _require_identifier(self.step_id, label="StepOutputRef.step_id")
        _require_identifier(self.output, label="StepOutputRef.output")


@dataclass(frozen=True)
class MatrixRef:
    """Reference to one axis value of the current matrix expansion.

    Attributes:
        key: Matrix axis key name.
    """

    key: str

    def __post_init__(self) -> None:
        """Validate the matrix key name."""
        _require_identifier(self.key, label="MatrixRef.key")


@dataclass(frozen=True)
class InputRef:
    """Reference to a typed workflow or pipeline input.

    Attributes:
        name: Declared input parameter name.
    """

    name: str

    def __post_init__(self) -> None:
        """Validate the input name."""
        _require_identifier(self.name, label="InputRef.name")


@dataclass(frozen=True)
class SecretRef:
    """Reference to a named secret managed by the CI host.

    Attributes:
        name: Secret identifier on the CI host.
    """

    name: str

    def __post_init__(self) -> None:
        """Validate the secret name."""
        _require_identifier(self.name, label="SecretRef.name")


@dataclass(frozen=True)
class VarRef:
    """Reference to a non-secret repository or project CI variable.

    Attributes:
        name: Variable identifier on the CI host.
    """

    name: str

    def __post_init__(self) -> None:
        """Validate the variable name."""
        _require_identifier(self.name, label="VarRef.name")


@dataclass(frozen=True)
class EnvRef:
    """Reference to a runtime environment variable inside a CI expression.

    Attributes:
        name: Environment variable identifier.
    """

    name: str

    def __post_init__(self) -> None:
        """Validate the environment variable name."""
        _require_identifier(self.name, label="EnvRef.name")


@dataclass(frozen=True)
class RunnerRef:
    """Reference to runner runtime metadata.

    Attributes:
        field: One of `os`, `arch`, or `temp`.
    """

    field: RunnerField

    def __post_init__(self) -> None:
        """Validate that *field* is a supported runner metadata field."""
        if self.field not in _RUNNER_FIELDS:
            allowed = ", ".join(sorted(_RUNNER_FIELDS))
            raise ExpressionError(
                f"unknown RunnerRef.field {self.field!r}; expected one of {allowed}"
            )


@dataclass(frozen=True)
class EventRef:
    """Reference to metadata describing the event that triggered the run.

    Attributes:
        field: Trigger metadata field name.
    """

    field: EventField

    def __post_init__(self) -> None:
        """Validate that *field* is a supported event metadata field."""
        if self.field not in _EVENT_FIELDS:
            allowed = ", ".join(sorted(_EVENT_FIELDS))
            raise ExpressionError(
                f"unknown EventRef.field {self.field!r}; expected one of {allowed}"
            )


@dataclass(frozen=True)
class NeedResultRef:
    """Reference to the terminal result string of an upstream needed job.

    Attributes:
        job: Upstream job identifier.
    """

    job: str

    def __post_init__(self) -> None:
        """Validate the needed job identifier."""
        _require_identifier(self.job, label="NeedResultRef.job")


@dataclass(frozen=True)
class HashFiles:
    """Content digest computed over files matching glob patterns.

    Attributes:
        patterns: One or more repository-relative file glob patterns.
    """

    patterns: tuple[str, ...]

    def __post_init__(self) -> None:
        """Validate that at least one clean glob pattern is supplied."""
        if not self.patterns:
            raise ExpressionError("HashFiles.patterns must be non-empty")
        for pattern in self.patterns:
            _require_identifier(pattern, label="HashFiles.patterns entry")


@dataclass(frozen=True)
class DefaultToken:
    """Reference to the CI host's built-in ephemeral job token."""


@dataclass(frozen=True)
class FormatExpr:
    """Structured string interpolation concatenating literal and expression parts.

    Attributes:
        parts: Non-empty ordered parts concatenated into one string value.
    """

    parts: tuple[ExprValue, ...]

    def __post_init__(self) -> None:
        """Validate parts are non-empty and free of raw host syntax."""
        if not self.parts:
            raise ExpressionError("FormatExpr.parts must be non-empty")
        for part in self.parts:
            _validate_expr_value(part, context="FormatExpr.parts entry")


@dataclass(frozen=True)
class Coalesce:
    """First truthy value among an ordered sequence of fallback expressions.

    Attributes:
        values: Two or more candidate expressions evaluated left to right.
    """

    values: tuple[ExprValue, ...]

    def __post_init__(self) -> None:
        """Validate at least two clean candidate values."""
        if len(self.values) < 2:
            raise ExpressionError("Coalesce.values requires at least two entries")
        for item in self.values:
            _validate_expr_value(item, context="Coalesce.values entry")


@dataclass(frozen=True)
class Always:
    """Condition that evaluates to true even after upstream failures or skips."""


@dataclass(frozen=True)
class Eq:
    """Equality comparison between two value expressions.

    Attributes:
        left: Left-hand operand.
        right: Right-hand operand.
    """

    left: ExprValue
    right: ExprValue

    def __post_init__(self) -> None:
        """Validate operands are free of raw host syntax."""
        _validate_expr_value(self.left, context="Eq.left")
        _validate_expr_value(self.right, context="Eq.right")


@dataclass(frozen=True)
class Ne:
    """Inequality comparison between two value expressions.

    Attributes:
        left: Left-hand operand.
        right: Right-hand operand.
    """

    left: ExprValue
    right: ExprValue

    def __post_init__(self) -> None:
        """Validate operands are free of raw host syntax."""
        _validate_expr_value(self.left, context="Ne.left")
        _validate_expr_value(self.right, context="Ne.right")


@dataclass(frozen=True)
class Contains:
    """Containment test checking whether *haystack* contains *needle*.

    Attributes:
        haystack: String or collection expression to search.
        needle: Substring or element expression to look for.
    """

    haystack: ExprValue
    needle: ExprValue

    def __post_init__(self) -> None:
        """Validate operands are free of raw host syntax."""
        _validate_expr_value(self.haystack, context="Contains.haystack")
        _validate_expr_value(self.needle, context="Contains.needle")


@dataclass(frozen=True)
class In:
    """Membership test checking whether *item* equals any entry in *values*.

    Attributes:
        item: Expression to test.
        values: Non-empty tuple of candidate values.
    """

    item: ExprValue
    values: tuple[ExprValue, ...]

    def __post_init__(self) -> None:
        """Validate non-empty candidate list and clean operands."""
        _validate_expr_value(self.item, context="In.item")
        if not self.values:
            raise ExpressionError("In.values must be non-empty")
        for candidate in self.values:
            _validate_expr_value(candidate, context="In.values entry")


@dataclass(frozen=True)
class And:
    """Logical conjunction of one or more conditions.

    Attributes:
        terms: Non-empty tuple of conditions that must all hold.
    """

    terms: tuple[Condition, ...]

    def __post_init__(self) -> None:
        """Validate at least one term is supplied."""
        if not self.terms:
            raise ExpressionError("And.terms must be non-empty")


@dataclass(frozen=True)
class Or:
    """Logical disjunction of one or more conditions.

    Attributes:
        terms: Non-empty tuple of conditions where at least one must hold.
    """

    terms: tuple[Condition, ...]

    def __post_init__(self) -> None:
        """Validate at least one term is supplied."""
        if not self.terms:
            raise ExpressionError("Or.terms must be non-empty")


@dataclass(frozen=True)
class Not:
    """Logical negation of one condition.

    Attributes:
        term: Condition to negate.
    """

    term: Condition


@dataclass(frozen=True)
class IfElse:
    """Conditional ternary value expression.

    Attributes:
        condition: Condition selecting the branch.
        if_true: Value returned when *condition* is true.
        if_false: Value returned when *condition* is false.
    """

    condition: Condition
    if_true: ExprValue
    if_false: ExprValue

    def __post_init__(self) -> None:
        """Validate branch values are free of raw host syntax."""
        _validate_expr_value(self.if_true, context="IfElse.if_true")
        _validate_expr_value(self.if_false, context="IfElse.if_false")


#: Boolean condition AST union.
Condition: TypeAlias = Always | Eq | Ne | Contains | In | And | Or | Not
"""Union of all structured boolean condition AST nodes."""

#: Value expression AST union (scalars plus structured expression nodes).
ExprValue: TypeAlias = (
    str
    | int
    | bool
    | LiteralVal
    | OutputRef
    | StepOutputRef
    | MatrixRef
    | InputRef
    | SecretRef
    | VarRef
    | EnvRef
    | RunnerRef
    | EventRef
    | NeedResultRef
    | HashFiles
    | DefaultToken
    | FormatExpr
    | Coalesce
    | IfElse
)
"""Union of scalar values and structured value expression AST nodes."""

#: Any expression or condition AST node.
Expr: TypeAlias = ExprValue | Condition
"""Union of all value expressions and boolean conditions."""
