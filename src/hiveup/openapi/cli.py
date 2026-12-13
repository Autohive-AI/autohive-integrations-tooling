"""HiveUp command for deterministic OpenAPI generation."""

from pathlib import Path
from typing import Annotated

import typer

from .generator import GenerationError, generate, load_document
from .provenance import annotate_changes


def generate_openapi(
    spec: Annotated[Path, typer.Argument(help="Local OpenAPI 3.0 or 3.1 JSON or YAML file.")],
    name: Annotated[str, typer.Option("--name", help="Integration name, e.g. example-api.")],
    output: Annotated[Path, typer.Option("--output", "-o", help="New integration directory; must not exist.")],
    workflow: Annotated[Path | None, typer.Option("--workflow", help="Local action and workflow file.")] = None,
    operation: Annotated[
        list[str] | None, typer.Option("--operation", help="Select an operationId; repeat to select more.")
    ] = None,
) -> None:
    """Generate an SDK 2.1 Python integration from OpenAPI without AI."""
    try:
        generate(load_document(spec), name, output, load_document(workflow) if workflow else None, operation)
    except (GenerationError, OSError) as exc:
        typer.echo(f"Generation failed: {exc}", err=True)
        raise typer.Exit(1) from exc
    typer.echo(f"Generated {output}. Review the code and run its mocked tests before use.")


def annotate_openapi_changes(
    directory: Annotated[Path, typer.Argument(help="Generated integration directory.")],
    check: Annotated[bool, typer.Option(help="Fail if changed files need annotations; do not write.")] = False,
) -> None:
    """Label edits made after the original OpenAPI generation."""
    try:
        changes = annotate_changes(directory, check=check)
    except (GenerationError, OSError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    typer.echo("Changed generated files: " + (", ".join(changes) if changes else "none"))
