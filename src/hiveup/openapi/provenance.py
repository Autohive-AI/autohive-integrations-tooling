"""Record original generated sections and annotate subsequent edits."""

import hashlib
import json
import os
import re
from pathlib import Path

from .errors import GenerationError, require

GENERATOR_VERSION = "0.4.4"
MANIFEST = ".hiveup-openapi.json"
MODIFIED = "# Modified after initial generation: "
SECTION = re.compile(r"^# hiveup:begin ([^\r\n]+)\n(.*?)^# hiveup:end \1$", re.MULTILINE | re.DOTALL)


def digest(text):
    text = "\n".join(line for line in text.splitlines() if not line.startswith(MODIFIED)) + "\n"
    return hashlib.sha256(text.encode()).hexdigest()


def snapshot(files, hiveup_version):
    return {
        "format": 1,
        "generator_version": GENERATOR_VERSION,
        "hiveup_version": hiveup_version,
        "files": {
            name: {
                "sha256": digest(content) if isinstance(content, str) else hashlib.sha256(content).hexdigest(),
                "binary": isinstance(content, bytes),
                "sections": {match[1]: digest(match[2]) for match in SECTION.finditer(content)}
                if isinstance(content, str)
                else {},
            }
            for name, content in files.items()
        },
    }


def annotate_changes(directory, check=False):
    directory = Path(directory).resolve()
    try:
        manifest = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GenerationError(f"Cannot read generation provenance: {exc}") from None
    require(
        manifest.get("format") == 1 and isinstance(manifest.get("files"), dict), "Unsupported generation provenance."
    )
    changes, pending = [], {}
    for name, original in manifest["files"].items():
        path = (directory / name).resolve()
        require(path.is_relative_to(directory), "Provenance paths must stay inside the integration.")
        if not path.is_file():
            changes.append(f"{name} (removed)")
            continue
        if original.get("binary"):
            if hashlib.sha256(path.read_bytes()).hexdigest() != original["sha256"]:
                changes.append(name)
            continue
        source = path.read_text(encoding="utf-8")
        if digest(source) == original["sha256"]:
            continue
        changes.append(name)
        if not name.endswith(".py"):
            continue
        sections = original.get("sections", {})
        found = {}

        def mark(match):
            label, content = match[1], match[2]
            found[label] = digest(content)
            if found[label] != sections.get(label):
                marker = MODIFIED + label
                if marker not in content.splitlines():
                    content = marker + "\n" + content
            return f"# hiveup:begin {label}\n{content}# hiveup:end {label}"

        marked = SECTION.sub(mark, source)
        for missing in sections.keys() - found.keys():
            marker = MODIFIED + "removed section " + missing
            if marker not in marked.splitlines():
                marked = marker + "\n" + marked
        # The file marker also covers edits outside sections and removed markers.
        marker = MODIFIED + name
        if marker not in marked.splitlines():
            marked = marker + "\n" + marked
        if marked != source:
            pending[name] = marked
    source_name = manifest.get("entry_point")
    for parent, directories, filenames in os.walk(directory, followlinks=False):
        directories[:] = sorted(
            d
            for d in directories
            if d not in {"dependencies", ".venv", ".git", "__pycache__", ".pytest_cache", ".ruff_cache"}
        )
        for filename in sorted(filenames):
            path = Path(parent) / filename
            name = path.relative_to(directory).as_posix()
            if name in manifest["files"] or filename in {MANIFEST, ".env"} or path.suffix in {".pyc", ".pyo"}:
                continue
            require(path.resolve().is_relative_to(directory), "New files must stay inside the integration.")
            changes.append(name + " (added)")
            if path.suffix == ".py":
                source = path.read_text(encoding="utf-8")
                marker = MODIFIED + name + " (added)"
                if marker not in source.splitlines():
                    pending[name] = marker + "\n" + source
    if changes and source_name:
        source_path = (directory / source_name).resolve()
        require(source_path.is_relative_to(directory), "The provenance entry point must stay inside the integration.")
        require(source_path.is_file(), "The generated entry point is missing; restore it before annotating changes.")
        if source_path.is_file():
            text = pending.get(source_name, source_path.read_text(encoding="utf-8"))
            for name in changes:
                marker = MODIFIED + "file " + name
                if marker not in text.splitlines():
                    text = marker + "\n" + text
            if text != source_path.read_text(encoding="utf-8"):
                pending[source_name] = text
    if check:
        require(
            not pending, "Changed generated files need annotations. Run hiveup annotate-openapi-changes <directory>."
        )
    else:
        for name, content in pending.items():
            (directory / name).write_text(content, encoding="utf-8", newline="\n")
    return changes
