"""Extract the three selected operations from Bitly's published OpenAPI document."""

import argparse
import copy
import hashlib
import json
from pathlib import Path

OPERATIONS = {"/user": "get", "/expand": "post", "/bitlinks/{bitlink}/clicks/summary": "get"}
SOURCE_URL = "https://dev.bitly.com/v4/v4.json"


def prepare(source):
    result = {key: copy.deepcopy(source[key]) for key in ("openapi", "info", "servers", "security")}
    result["paths"] = {
        path: {method: copy.deepcopy(source["paths"][path][method])} for path, method in OPERATIONS.items()
    }
    result["components"] = {"securitySchemes": copy.deepcopy(source["components"]["securitySchemes"])}
    visited = set()

    def collect(value):
        if isinstance(value, list):
            for child in value:
                collect(child)
        elif isinstance(value, dict):
            if "$ref" in value:
                reference = value["$ref"]
                if reference not in visited:
                    if not reference.startswith("#/components/"):
                        raise ValueError(f"Unsupported reference: {reference}")
                    visited.add(reference)
                    parts = [part.replace("~1", "/").replace("~0", "~") for part in reference[2:].split("/")]
                    original = source
                    destination = result
                    for part in parts[:-1]:
                        original = original[part]
                        destination = destination.setdefault(part, {})
                    definition = copy.deepcopy(original[parts[-1]])
                    destination[parts[-1]] = definition
                    collect(definition)
            for child in value.values():
                collect(child)

    collect(result["paths"])
    # The workflow also sends the expansion response ID as a path parameter.
    result["components"]["parameters"]["Bitlink"]["schema"]["allOf"] = [
        {"type": "string", "pattern": r"^(?!-|[^/]*(?:\.-|-\.|-/))(?:[A-Za-z0-9-]{1,63}\.)+[A-Za-z0-9-]{1,63}/"},
        {"type": "string", "pattern": r"^[^/]+/(?!\.{1,2}$)[A-Za-z0-9._~-]+$(?!\n)"},
    ]
    result["components"]["schemas"]["ExpandedBitlink"]["properties"]["long_url"]["pattern"] = r"\S"
    examples = {
        "/expand": {"id": "bit.ly/example", "long_url": "https://example.com/"},
        "/bitlinks/{bitlink}/clicks/summary": {"total_clicks": 12, "unit": "day", "units": -1},
    }
    for path, example in examples.items():
        result["paths"][path][OPERATIONS[path]]["responses"]["200"]["content"]["application/json"]["example"] = example
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Downloaded official v4.json")
    parser.add_argument("output", type=Path, help="New selected-spec file")
    args = parser.parse_args()
    raw = args.source.read_bytes()
    result = prepare(json.loads(raw))
    result["x-autohive-source"] = {
        "url": SOURCE_URL,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "changes": "Selected three operations. Added examples and checks for Bitlink paths and nonblank destinations.",
    }
    with args.output.open("x", encoding="utf-8", newline="\n") as file:
        file.write(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
