"""Check every tool against the GraphQL schema Monarch's web app ships.

Monarch has no public API, but its web app bundles the full introspection schema.
This downloads that schema (no sign-in needed), then runs every tool against a mock
server built from it. Queries and the variables sent with them are both validated,
so a removed field, a renamed input key, or a bad enum value fails the check.

    uv run --group dev python scripts/check_schema.py
"""

import argparse
import asyncio
import importlib
import inspect
import json
import pkgutil
import re
import sys
import tempfile
import types
import typing
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from graphql import (
    GraphQLEnumType,
    GraphQLInputObjectType,
    GraphQLList,
    GraphQLNonNull,
    GraphQLSchema,
    OperationDefinitionNode,
    build_client_schema,
    get_nullable_type,
    graphql,
    parse,
    print_schema,
    type_from_ast,
    validate,
)
from graphql.validation import NoDeprecatedCustomRule

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

APP_URL = "https://app.monarch.com/"
CHUNK_URL = "https://static.monarch.com/static/js/"
UUID = "00000000-0000-4000-8000-000000000000"

# `login` never calls GraphQL.
SKIPPED_TOOLS = {"login"}

# Values the generic sampler cannot guess. Keys are (tool, argument) or argument.
SAMPLES: dict[tuple[str, str] | str, typing.Any] = {
    "timeframe": "month",
    "review_status": "reviewed",
    "sort_by": "sum",
    "category_type": "expense",
    "budget_variability": "fixed",
    "from_budget_target": "flex_expense",
    "to_budget_target": "flex_expense",
    ("update_goal_priorities", "goals"): [{"id": UUID, "priority": 1}],
    ("get_net_worth_snapshots", "timeframe"): "1Y",
    ("get_spending_report", "group_by"): "category",
    ("split_transaction", "split_data"): [
        {"amount": -1.0, "categoryId": UUID, "merchantName": "Shop", "notes": "note"}
    ],
    ("create_savings_goals", "goals"): [{"name": "Goal", "type": "emergency_fund"}],
    ("update_account_balance_history", "balances"): [
        {"date": "2026-01-01", "signedBalance": -1.0}
    ],
}

# Calls needed to reach a branch the two generic calls miss.
EXTRA_CALLS: dict[str, list[dict]] = {
    "reset_budget_rollover": [{"category_group_id": UUID, "month": "2026-01"}],
}


class AnyInput(dict):
    """Stands in for a raw app-native dict the caller supplies."""


def fetch_schema() -> dict:
    """Find the web bundle chunk holding the introspection result and decode it."""
    headers = {"User-Agent": "Mozilla/5.0"}
    with httpx.Client(headers=headers, timeout=60, follow_redirects=True) as client:
        page = client.get(APP_URL).raise_for_status().text
        chunks = list(dict.fromkeys(re.findall(r'\b(\d+):"([0-9a-f]{8})"', page)))
        for number, digest in chunks:
            response = client.get(f"{CHUNK_URL}{number}.{digest}.chunk.js")
            if response.is_success and "__schema" in response.text:
                return decode_schema(response.text)
    raise RuntimeError(f"No schema found in {len(chunks)} Monarch bundle chunks")


def decode_schema(source: str) -> dict:
    marker = source.index("__schema")
    start = source.rindex("JSON.parse('", 0, marker) + len("JSON.parse('")
    literal = re.compile(r"(?:[^'\\]|\\.)*", re.S).match(source, start)
    assert literal
    text = re.sub(
        r"\\(?:x([0-9a-fA-F]{2})|(['\\]))",
        lambda match: chr(int(match[1], 16)) if match[1] else match[2],
        literal[0],
    )
    data = json.loads(text)
    return data.get("data", data)


def mock_field(source: typing.Any, info: typing.Any, **_: typing.Any) -> typing.Any:
    """Return a plausible value for whatever type the schema declares."""

    def value(kind: typing.Any) -> typing.Any:
        kind = get_nullable_type(kind)
        if isinstance(kind, GraphQLList):
            return [value(kind.of_type)]
        if isinstance(kind, GraphQLEnumType):
            return next(iter(kind.values))
        return {
            "Boolean": True,
            "Date": "2026-01-01",
            "DateTime": "2026-01-01T00:00:00Z",
            "Float": 1.0,
            "Int": 1,
            "JSONString": '{"key": "value"}',
            "ID": UUID,
            "UUID": UUID,
            "String": "uncategorized" if info.field_name == "systemCategory" else "text",
        }.get(kind.name, {})

    # Payload errors would send tools down their failure path.
    return None if info.field_name == "errors" else value(info.return_type)


def first_type(value: typing.Any, info: typing.Any, abstract: typing.Any) -> str:
    return info.schema.get_possible_types(abstract)[0].name


def sample_input(kind: typing.Any) -> typing.Any:
    """Build the smallest valid value for an input type."""
    kind = get_nullable_type(kind)
    if isinstance(kind, GraphQLList):
        return [sample_input(kind.of_type)]
    if isinstance(kind, GraphQLEnumType):
        return next(iter(kind.values))
    if isinstance(kind, GraphQLInputObjectType):
        return {
            name: sample_input(field.type)
            for name, field in kind.fields.items()
            if isinstance(field.type, GraphQLNonNull)
        }
    return {"Float": 1.0, "Int": 1, "Boolean": True, "Date": "2026-01-01"}.get(kind.name, UUID)


class MockMonarch:
    def __init__(self, schema: GraphQLSchema) -> None:
        self.schema = schema
        self.problems: set[str] = set()
        self.deprecated: set[str] = set()
        self.operations: set[str] = set()
        self.tool = ""
        self.partial = False

    async def query(
        self, operation_name: str, query_text: str, variables: dict | None = None
    ) -> dict:
        self.operations.add(operation_name)
        where = f"{self.tool} ({operation_name})"
        document = parse(query_text)
        operation = document.definitions[0]
        assert isinstance(operation, OperationDefinitionNode)
        if operation.name is None or operation.name.value != operation_name:
            self.problems.add(f"{where}: operation name does not match the query")
        invalid = validate(self.schema, document)
        self.problems.update(f"{where}: {error.message}" for error in invalid)
        self.deprecated.update(
            f"{where}: {error.message}"
            for error in validate(self.schema, document, [NoDeprecatedCustomRule])
        )
        if invalid:
            raise RuntimeError("invalid query")

        variables = dict(variables or {})
        declared = {node.variable.name.value: node.type for node in operation.variable_definitions or []}
        for name in variables.keys() - declared.keys():
            self.problems.add(f"{where}: variable ${name} is not declared")
        for name, value in variables.items():
            if isinstance(value, AnyInput) and name in declared:
                variables[name] = sample_input(type_from_ast(self.schema, declared[name]))
        result = await graphql(
            self.schema,
            query_text,
            variable_values=variables,
            field_resolver=mock_field,
            type_resolver=first_type,
        )
        for error in result.errors or []:
            # With raw_input, required keys may arrive there instead.
            if not (self.partial and "to include required field" in error.message):
                self.problems.add(f"{where}: {error.message}")
        return {"data": result.data}


def sample_argument(tool: str, name: str, annotation: typing.Any) -> typing.Any:
    for key in ((tool, name), name):
        if key in SAMPLES:
            return SAMPLES[key]
    if typing.get_origin(annotation) in (types.UnionType, typing.Union):
        annotation = next(a for a in typing.get_args(annotation) if a is not type(None))
    origin = typing.get_origin(annotation) or annotation
    if origin is list:
        return [sample_argument(tool, name, (typing.get_args(annotation) or (str,))[0])]
    if origin is dict:
        return AnyInput()
    if origin is not str:
        return {bool: True, int: 1, float: 1.0}[origin]
    if name == "file_path":
        return str(ROOT / "README.md")
    if name.endswith("month"):
        return "2026-01"
    if name.endswith("date") or name == "closed_on":
        return "2026-01-01"
    return UUID


def load_tools() -> tuple[dict[str, typing.Any], list[types.ModuleType], set[str]]:
    modules, tools, operations = [], {}, set()
    for info in pkgutil.iter_modules([str(ROOT / "tools")]):
        module = importlib.import_module(f"tools.{info.name}")
        source = Path(inspect.getfile(module)).read_text()
        operations.update(re.findall(r"^\s*(?:query|mutation) (\w+)", source, re.M))
        modules.append(module)
        for name, member in vars(module).items():
            if hasattr(member, "__fastmcp__") and member.__module__ == module.__name__:
                tools[name] = member
    return tools, modules, operations


async def run_tools(mock: MockMonarch) -> set[str]:
    """Call each tool with required arguments only, then with every argument."""
    tools, modules, expected = load_tools()
    upload = AsyncMock(return_value=httpx.Response(204))
    patches = [
        patch.object(module, "query", mock.query)
        for module in modules
        if hasattr(module, "query") and module.__name__ != "tools.client"
    ]
    for active in patches:
        active.start()
    try:
        with (
            patch("httpx.AsyncClient.post", upload),
            tempfile.TemporaryDirectory() as output,
            patch.dict("os.environ", {"MONARCH_MCP_OUTPUT_DIR": output}),
        ):
            for name, tool in tools.items():
                if name in SKIPPED_TOOLS:
                    continue
                mock.tool = name
                parameters = inspect.signature(tool).parameters.values()
                hints = typing.get_type_hints(tool)
                every = {p.name: sample_argument(name, p.name, hints[p.name]) for p in parameters}
                required = {
                    p.name: every[p.name] for p in parameters if p.default is inspect.Parameter.empty
                }
                failures = []
                calls = [required, every, *EXTRA_CALLS.get(name, [])]
                for arguments in calls:
                    mock.partial = "raw_input" in every and arguments is required
                    try:
                        await tool(**arguments)
                    except (RuntimeError, ValueError) as error:
                        failures.append(error)
                # Some argument mixes are refused on purpose; refusing them all is not.
                if len(failures) == len(calls):
                    mock.problems.add(f"{name}: could not be exercised: {failures}")
        print(f"Ran {len(tools) - len(SKIPPED_TOOLS)} tools")
    finally:
        for active in patches:
            active.stop()
    return expected - mock.operations


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--save", type=Path, help="also write the schema here as SDL")
    options = parser.parse_args()

    schema = build_client_schema(fetch_schema(), assume_valid=True)  # ty: ignore[invalid-argument-type]
    if options.save:
        options.save.write_text(print_schema(schema))
    mock = MockMonarch(schema)
    missed = asyncio.run(run_tools(mock))

    print(f"Validated {len(mock.operations)} operations")
    for line in sorted(mock.deprecated):
        print(f"DEPRECATED {line}")
    for line in sorted(mock.problems):
        print(f"INVALID {line}")
    for name in sorted(missed):
        print(f"NOT EXERCISED {name}")
    return 1 if mock.problems or missed else 0


if __name__ == "__main__":
    raise SystemExit(main())
