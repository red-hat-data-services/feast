# Copyright 2026 The Feast Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Hit every Data Registry yaml (path, method, status) except 401/403/422.

JSON bodies are checked against the yaml response schema. Request JSON
for successful POST/PATCH is checked against the yaml request schema.

Not collected by ``make test-python-unit``: parametrization fetches the
live yaml. Run via ``make test-data-registry-openapi`` or
``pytest -m data_registry_contract``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from pytest import MonkeyPatch
from starlette.responses import Response

from feast.api.registry.rest.data_catalog_openapi_contract import (
    fetch_contract_yaml,
    list_yaml_cases,
    load_pin,
    load_yaml_file,
)

from .contract_scenarios import SCENARIOS, make_context

pytestmark = pytest.mark.data_registry_contract

_NO_BODY_STATUSES = frozenset({"204"})
_REQUEST_CHECK_STATUSES = frozenset({"200", "201"})


def _load_contract_spec() -> dict[str, Any]:
    env_file = os.environ.get("DATA_REGISTRY_CONTRACT_FILE")
    if env_file:
        return load_yaml_file(Path(env_file))
    return fetch_contract_yaml(load_pin())


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "contract_case" not in metafunc.fixturenames:
        return
    cases = list_yaml_cases(_load_contract_spec())
    metafunc.parametrize(
        "contract_case",
        cases,
        ids=[f"{method.upper()} {path} {status}" for path, method, status in cases],
    )


@pytest.fixture(scope="session")
def contract_spec() -> dict[str, Any]:
    return _load_contract_spec()


def _operation(spec: dict[str, Any], path: str, method: str) -> dict[str, Any]:
    item = (spec.get("paths") or {}).get(path) or {}
    operation = item.get(method)
    if not isinstance(operation, dict):
        pytest.fail(f"yaml has no operation {method.upper()} {path}")
    return operation


def _deref(spec: dict[str, Any], obj: Any) -> dict[str, Any] | None:
    seen: set[str] = set()
    while isinstance(obj, dict) and "$ref" in obj:
        ref = str(obj["$ref"])
        if ref in seen:
            break
        seen.add(ref)
        cursor: Any = spec
        for part in ref.lstrip("#/").split("/"):
            if not isinstance(cursor, dict):
                return None
            cursor = cursor.get(part)
        obj = cursor
    return obj if isinstance(obj, dict) else None


def _response_entry(
    spec: dict[str, Any], operation: dict[str, Any], status: str
) -> dict[str, Any] | None:
    responses = operation.get("responses") or {}
    entry = responses.get(status)
    if entry is None and status.isdigit():
        entry = responses.get(int(status))
    return _deref(spec, entry)


def _unmounted_route(response: Response) -> bool:
    """FastAPI 404 ``{"detail": "Not Found"}`` means the path is not in Feast."""
    if response.status_code != 404:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return body == {"detail": "Not Found"}


def _json_schema(entry: dict[str, Any] | None) -> dict[str, Any] | None:
    if not entry:
        return None
    content = entry.get("content") or {}
    media = content.get("application/json") or {}
    schema = media.get("schema")
    return schema if isinstance(schema, dict) else None


def _request_schema(operation: dict[str, Any]) -> dict[str, Any] | None:
    request_body = operation.get("requestBody")
    if not isinstance(request_body, dict):
        return None
    content = request_body.get("content") or {}
    media = content.get("application/json") or {}
    schema = media.get("schema")
    return schema if isinstance(schema, dict) else None


def _validate_json(
    spec: dict[str, Any], schema: dict[str, Any], instance: Any, *, where: str
) -> None:
    document = {**schema, "components": spec.get("components") or {}}
    try:
        jsonschema.Draft202012Validator(
            document,
            format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER,
        ).validate(instance)
    except jsonschema.ValidationError as exc:
        pytest.fail(f"{where}: {exc.message}")


def test_scenario_registry_covers_yaml(contract_spec: dict[str, Any]) -> None:
    expected = set(list_yaml_cases(contract_spec))
    registered = set(SCENARIOS)
    missing = sorted(expected - registered)
    extra = sorted(registered - expected)
    assert not missing, f"missing scenarios: {missing}"
    assert not extra, f"scenarios not in yaml: {extra}"


def test_contract_instance(
    contract_case: tuple[str, str, str],
    contract_spec: dict[str, Any],
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    path, method, status = contract_case
    scenario = SCENARIOS.get((path, method, status))
    if scenario is None:
        pytest.fail(f"missing scenario for {method.upper()} {path} {status}")

    monkeypatch.setenv("DATA_REGISTRY_ENABLED", "true")
    ctx = make_context(tmp_path)
    response = scenario(ctx)
    if _unmounted_route(response):
        pytest.fail(
            f"{method.upper()} {path} is not present in Feast "
            f"(yaml expects HTTP {status})"
        )
    assert response.status_code == int(status), (
        f"{method.upper()} {path} {status}: HTTP {response.status_code}: "
        f"{response.text}"
    )

    operation = _operation(contract_spec, path, method)
    if method == "head" or status in _NO_BODY_STATUSES:
        assert not response.content, (
            f"{method.upper()} {path} {status} should have an empty body, "
            f"got {response.content!r}"
        )
        return

    schema = _json_schema(_response_entry(contract_spec, operation, status))
    assert schema is not None, (
        f"yaml {method.upper()} {path} {status} has no application/json schema"
    )
    _validate_json(
        contract_spec,
        schema,
        response.json(),
        where=f"{method.upper()} {path} {status} response",
    )

    if (
        method in {"post", "patch", "put"}
        and status in _REQUEST_CHECK_STATUSES
        and ctx.request_json is not None
    ):
        request_schema = _request_schema(operation)
        if request_schema is not None:
            _validate_json(
                contract_spec,
                request_schema,
                ctx.request_json,
                where=f"{method.upper()} {path} {status} request",
            )
