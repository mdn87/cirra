"""Provider-compatible strict JSON Schema for direct HTTPS review responses.

OpenAI strict Structured Outputs and Anthropic Structured Outputs reject several
JSON Schema bound keywords (minLength, maxLength, minimum, maximum, maxItems)
and untyped enums on the wire. This module emits the closed-object wire schema
while cirra.reviewer.validate_response() continues enforcing every exact bound
and hunk line-range check locally after parsing.
"""

WIRE_SCHEMA_VERSION = "cirra.wire-schema.v1"


def review_wire_schema():
    """Return a strict, closed-object review schema accepted by Anthropic and OpenAI."""
    finding = {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "side": {"type": "string", "enum": ["old", "new"]},
            "start_line": {"type": "integer"},
            "end_line": {"type": "integer"},
            "severity": {
                "type": "string",
                "enum": ["info", "low", "medium", "high", "critical"],
            },
            "title": {"type": "string"},
            "evidence": {"type": "string"},
        },
        "required": [
            "path",
            "side",
            "start_line",
            "end_line",
            "severity",
            "title",
            "evidence",
        ],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {
            "findings": {"type": "array", "items": finding},
            "notes": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["findings", "notes"],
        "additionalProperties": False,
    }
