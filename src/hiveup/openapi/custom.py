"""Validate and stage recipe-owned Python actions without importing them."""

import ast
import hashlib
import keyword
from pathlib import PureWindowsPath

from .errors import GenerationError, require
from .schemas import schema


def recipe_path(root, value, extensions):
    require(
        isinstance(value, str)
        and value
        and not PureWindowsPath(value).anchor
        and ":" not in value
        and ".." not in PureWindowsPath(value).parts
        and not any(ord(char) < 32 for char in value),
        "Custom action files must be relative paths under the workflow directory.",
    )
    path = (root / value).resolve()
    require(path.is_relative_to(root) and path.is_file(), f"Missing or external custom action file: {value}")
    require(path.suffix.lower() in extensions, f"Invalid custom action file extension: {value}")
    return path


def python_source(path):
    data = path.read_bytes()
    try:
        text = data.decode("utf-8")
        tree = ast.parse(text, filename=str(path))
        compile(data, str(path), "exec")
    except (SyntaxError, UnicodeError, ValueError) as exc:
        raise GenerationError(f"Invalid UTF-8 Python in {path.name}: {exc}") from None
    require(
        not any(isinstance(n, ast.ImportFrom) and n.level for n in ast.walk(tree)),
        "Custom files must be self-contained. Relative imports are unsupported.",
    )
    return data, tree


def validate_handler(tree, name):
    require(
        isinstance(name, str) and name.isidentifier() and not keyword.iskeyword(name), "Invalid Python handler name."
    )
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == name]
    require(len(classes) == 1, f"Expected one top-level handler class named {name}.")
    handler = classes[0]
    require(
        any(
            isinstance(base, ast.Name)
            and base.id == "ActionHandler"
            or isinstance(base, ast.Attribute)
            and base.attr == "ActionHandler"
            for base in handler.bases
        ),
        f"{name} must inherit from ActionHandler.",
    )
    methods = [
        n for n in handler.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "execute"
    ]
    require(
        len(methods) == 1 and isinstance(methods[0], ast.AsyncFunctionDef), f"{name} needs one async execute method."
    )
    args = methods[0].args
    require(
        [arg.arg for arg in args.posonlyargs + args.args] == ["self", "inputs", "context"]
        and not (args.vararg or args.kwarg or args.kwonlyargs or methods[0].decorator_list)
        and not any(isinstance(n, (ast.Yield, ast.YieldFrom)) for n in ast.walk(methods[0])),
        "Use async def execute(self, inputs, context) without decorators.",
    )


def prepare_custom(workflow, module, load_document):
    """Return normalized action configs, copied files and recipe provenance."""
    configs, files, records = {}, {}, {}
    taken = {f"tests/test_{module}_unit.py"}
    for name, action in workflow.get("actions", {}).items():
        if not isinstance(action, dict) or "python" not in action:
            continue
        require(hasattr(workflow, "source_path"), "Load the custom action workflow with load_document().")
        root = workflow.source_path.parent
        require(
            set(action) <= {"python", "description", "display_name"}, "Python actions cannot mix other action forms."
        )
        options = action["python"]
        require(
            isinstance(options, dict)
            and set(options) - {"security_scheme"} == {"file", "handler", "contract", "tests"},
            "Python actions require file, handler, contract and tests.",
        )
        if "security_scheme" in options:
            scheme = options["security_scheme"]
            require(isinstance(scheme, str) and scheme.strip(), "Python security_scheme must name an OpenAPI scheme.")
        description = action.get("description")
        display = action.get("display_name", name.replace("_", " ").title())
        require(
            all(isinstance(s, str) and s.strip() for s in (description, display)),
            "Invalid custom action description or display name.",
        )
        tests = options["tests"]
        require(isinstance(tests, list) and tests, "Custom actions need offline tests.")
        contract_path = recipe_path(root, options["contract"], {".json", ".yaml", ".yml"})
        contract = load_document(contract_path)
        require(
            set(contract) == {"input_schema", "output_schema"},
            "Custom contracts require input_schema and output_schema.",
        )
        config = {"description": description, "display_name": display}
        for key in ("input_schema", "output_schema"):
            model = schema(contract[key])
            require(model.get("type") == "object", f"Custom {key} must be an object schema.")
            config[key] = model
        configs[name] = config
        records[name] = {
            "handler": options["handler"],
            "contract": options["contract"],
            "contract_sha256": hashlib.sha256(contract_path.read_bytes()).hexdigest(),
            "sources": {},
        }
        test_names = set()
        seen = set()
        for index, source in enumerate([options["file"], *tests]):
            path = recipe_path(root, source, {".py"})
            require(path not in seen, "Duplicate Python file in custom action.")
            seen.add(path)
            data, tree = python_source(path)
            if not index:
                validate_handler(tree, options["handler"])
                destination = f"custom_actions/{name}.py"
            else:
                names = {
                    node.name
                    for node in tree.body
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
                }
                require(names, f"{source} needs top-level pytest tests.")
                test_names.update((index, test) for test in names)
                destination = f"tests/test_custom_{name}_{index}_unit.py"
            require(destination not in taken, f"Custom action file collision: {destination}")
            taken.add(destination)
            files[destination] = data
            records[name]["sources"][destination] = {"path": source, "sha256": hashlib.sha256(data).hexdigest()}
        require(len(test_names) >= 2, f"Provide success and failure tests for {name}.")
    return configs, files, records


LOADER = '''
def _load_custom_handler(action, handler):
    """Load the copy next to this entry point, independent of the working directory."""
    import hashlib
    import importlib.util
    import sys

    path = Path(__file__).resolve().parent / "custom_actions" / (action + ".py")
    identity = hashlib.sha256(str(path).encode()).hexdigest()
    spec = importlib.util.spec_from_file_location(f"{__name__}.custom_actions.{action}_{identity}", path)
    loaded = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = loaded
    try:
        spec.loader.exec_module(loaded)
        cls = getattr(loaded, handler)
        if not issubclass(cls, ActionHandler):
            raise TypeError("Custom handler must derive from the SDK ActionHandler.")
        return cls
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
'''


def registration(module, name, handler, config):
    source = f"""
# hiveup:begin action {name}
# Custom Python action. Edit the recipe source and regenerate.
_Custom_{name} = _load_custom_handler({name!r}, {handler!r})

@{module}.action({name!r})
class CustomAction_{name}(ActionHandler):
    async def execute(self, inputs, context):
        values = {{}}
"""
    model = config["input_schema"]
    for field in model.get("properties", {}):
        if field in model.get("required", []):
            source += f"        values[{field!r}] = inputs[{field!r}]\n"
        else:
            source += f"        if {field!r} in inputs:\n            values[{field!r}] = inputs.get({field!r})\n"
    if model.get("additionalProperties", True) is not False:
        source += "        values.update({k: v for k, v in inputs.items() if k not in values})\n"
    return source + f"        return await _Custom_{name}().execute(values, context)\n# hiveup:end action {name}\n"


def registration_tests(module, configs):
    return f"""
@pytest.mark.parametrize("name,expected", {list(configs.items())!r})
async def test_custom_action_contract(name, expected):
    assert name in {module}._action_handlers
    action = {module}.config.actions[name]
    assert action.input_schema == expected["input_schema"]
    assert action.output_schema == expected["output_schema"]
"""
