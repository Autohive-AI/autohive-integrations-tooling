"""Build the local Bitly MVP from the checked-in spec and workflow."""

import argparse
import shutil
from pathlib import Path

from hiveup.openapi import generate
from hiveup.openapi.generator import load_document
from hiveup.openapi.provenance import annotate_changes

RECIPE = Path(__file__).resolve().parent
REPOSITORY = RECIPE.parents[2]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=REPOSITORY / "build" / "bitly-generated", help="New output directory"
    )
    args = parser.parse_args()
    generate(
        load_document(RECIPE / "openapi.json"), "bitly-generated", args.output, load_document(RECIPE / "workflow.yaml")
    )
    shutil.copyfile(RECIPE / "contract_tests.py.tmpl", args.output / "tests" / "test_bitly_generated_contract_unit.py")
    shutil.copyfile(RECIPE / "icon.png", args.output / "icon.png")
    with (args.output / "README.md").open("a", encoding="utf-8", newline="\n") as file:
        file.write("\n" + (RECIPE / "integration-notes.md").read_text(encoding="utf-8"))
    annotate_changes(args.output)
    print(f"Built {args.output}. Run examples/openapi/bitly/run_local.py for an offline demonstration.")


if __name__ == "__main__":
    main()
