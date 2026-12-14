"""Validate a bounded, sequential workflow step."""

from .errors import require
from .schemas import schema_child


def iteration_scope(step, inputs, steps, referenced_schema):
    """Expose the current item only to arguments of this step."""
    if "foreach" not in step:
        return steps
    rule = step["foreach"]
    require(
        isinstance(rule, dict) and "from" in rule and set(rule) <= {"from", "max_items"},
        "foreach needs a from reference and an optional max_items.",
    )
    limit = rule.setdefault("max_items", 10)
    require(type(limit) is int and 1 <= limit <= 100, "foreach max_items must be an integer from 1 to 100.")
    require(
        not {"pagination", "poll", "url", "response_headers"}.intersection(step),
        "foreach cannot use pagination, poll, url or response_headers.",
    )
    source = referenced_schema({"from": rule["from"]}, inputs, steps)
    item = schema_child(source, "0")
    require(source.get("type") == "array" and item is not None, "foreach must reference a typed array.")
    return {**steps, step["id"]: {"type": "object", "properties": {"item": item}}}
