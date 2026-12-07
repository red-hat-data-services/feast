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

"""Compare Feast catalog OpenAPI to the Data Registry contract yaml.

Kept out of ``feast.api.data_catalog`` so that package stays free of
RestRegistryServer / DATA_REGISTRY_ENABLED identifiers. Pin file:
``feast/api/data_catalog/contract_pin.yaml``.

This is not full OpenAPI compatibility. It checks the advertised catalog
API surface: paths, methods, success/501, requestBody required, success
schema *names*, presence of a few catalog schemas, and that
``asset_type`` is required on the split asset responses. It does not
compare most schema fields, types, formats, examples, or descriptions.
A field-level drift can pass.

FastAPI extra ``422`` and yaml ``401``/``403`` (kube-rbac-proxy) are ignored.
Yaml ``400``/``404``/``409`` that Feast raises from exception handlers but
does not list in generated OpenAPI are not failures. Feast advertising an
error code the yaml does not is a failure. Missing requestBody is the same
as ``required: false``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

from feast.api import data_catalog as data_catalog_pkg

PIN_FILENAME = "contract_pin.yaml"
SUCCESS_STATUSES = frozenset({"200", "201", "204", "501"})
ERROR_STATUSES = frozenset({"400", "404", "409"})
COMPARE_STATUSES = SUCCESS_STATUSES | ERROR_STATUSES
IGNORE_STATUSES = frozenset({"401", "403", "422"})
REQUIRED_SCHEMAS = (
    "StructuredAssetResponse",
    "UnstructuredAssetResponse",
    "AssetListResponse",
    "RhaiConnectionRef",
)
CATALOG_PATH_PREFIXES = (
    "/v1/config",
    "/v1/{project}/config",
    "/v1/{project}/namespaces",
    "/v1/{project}/tables",
    "/v1/{project}/labels",
    "/v1/{project}/search",
    "/v1/{project}/connections",
)
HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")


def pin_path() -> Path:
    return Path(data_catalog_pkg.__file__).resolve().parent / PIN_FILENAME


def load_pin(path: Path | None = None) -> dict[str, str]:
    pin_file = path or pin_path()
    with pin_file.open() as handle:
        loaded = yaml.safe_load(handle) or {}
    repository = os.environ.get("DATA_REGISTRY_CONTRACT_REPOSITORY") or loaded.get(
        "repository", "opendatahub-io/data-registry"
    )
    ref = os.environ.get("DATA_REGISTRY_CONTRACT_REF") or loaded.get("ref", "main")
    spec_path = os.environ.get("DATA_REGISTRY_CONTRACT_PATH") or loaded.get(
        "spec_path", "api-contract/data-registry-api.yaml"
    )
    return {
        "repository": str(repository).strip(),
        "ref": str(ref).strip(),
        "spec_path": str(spec_path).lstrip("/"),
    }


def contract_raw_url(pin: dict[str, str]) -> str:
    return (
        f"https://raw.githubusercontent.com/{pin['repository']}/"
        f"{pin['ref']}/{pin['spec_path']}"
    )


def fetch_contract_yaml(pin: dict[str, str], timeout: float = 30) -> dict[str, Any]:
    url = contract_raw_url(pin)
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "feast-data-registry-openapi-contract"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            text = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"Failed to fetch Data Registry contract {url}: HTTP {exc.code}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"Failed to fetch Data Registry contract {url}: {exc.reason}"
        ) from exc
    loaded = yaml.safe_load(text)
    if not isinstance(loaded, dict):
        raise RuntimeError(f"Contract at {url} is not a YAML mapping")
    return loaded


def load_yaml_file(path: Path) -> dict[str, Any]:
    with path.open() as handle:
        loaded = yaml.safe_load(handle)
    if not isinstance(loaded, dict):
        raise RuntimeError(f"{path} is not a YAML mapping")
    return loaded


def generate_feast_openapi() -> dict[str, Any]:
    os.environ["DATA_REGISTRY_ENABLED"] = "true"
    from fastapi.testclient import TestClient

    from feast import FeatureStore
    from feast.api.registry.rest.rest_registry_server import RestRegistryServer
    from feast.repo_config import RepoConfig

    with tempfile.TemporaryDirectory() as tmp:
        registry_path = Path(tmp) / "registry.db"
        config = RepoConfig.model_validate(
            {
                "registry": {
                    "registry_type": "sql",
                    "path": f"sqlite:///{registry_path}",
                },
                "project": "demo_project",
                "provider": "local",
                "offline_store": {"type": "file"},
                "online_store": {"type": "sqlite", "path": ":memory:"},
            }
        )
        store = FeatureStore(config=config)
        client = TestClient(
            RestRegistryServer(store).app, raise_server_exceptions=False
        )
        response = client.get("/openapi.json")
        if response.status_code != 200:
            raise RuntimeError(
                f"Feast /openapi.json returned HTTP {response.status_code}: {response.text}"
            )
        return response.json()


def is_catalog_path(path: str) -> bool:
    for prefix in CATALOG_PATH_PREFIXES:
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


def list_yaml_cases(spec: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Catalog yaml (path, method, status) excluding 401/403/422."""
    cases: list[tuple[str, str, str]] = []
    for path, item in (spec.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        for method in HTTP_METHODS:
            operation = item.get(method)
            if not isinstance(operation, dict):
                continue
            for code in operation.get("responses") or {}:
                status = str(code)
                if status in IGNORE_STATUSES or not status.isdigit():
                    continue
                cases.append((path, method, status))
    return cases


def operations(
    spec: dict[str, Any], catalog_only: bool
) -> dict[tuple[str, str], dict[str, Any]]:
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for path, item in (spec.get("paths") or {}).items():
        if catalog_only and not is_catalog_path(path):
            continue
        if not isinstance(item, dict):
            continue
        for method in HTTP_METHODS:
            operation = item.get(method)
            if isinstance(operation, dict):
                found[(path, method)] = operation
    return found


def status_codes(operation: dict[str, Any]) -> set[str]:
    codes: set[str] = set()
    for key in operation.get("responses") or {}:
        code = str(key)
        if code in IGNORE_STATUSES:
            continue
        if code in COMPARE_STATUSES:
            codes.add(code)
    return codes


def body_required(operation: dict[str, Any]) -> bool:
    request_body = operation.get("requestBody")
    if not isinstance(request_body, dict):
        return False
    return bool(request_body.get("required", False))


def ref_name(ref: str) -> str:
    return ref.rsplit("/", 1)[-1]


def schema_ref_from_media(schema: Any) -> str | None:
    if not isinstance(schema, dict):
        return None
    if "$ref" in schema:
        return ref_name(str(schema["$ref"]))
    for part in schema.get("allOf") or []:
        name = schema_ref_from_media(part)
        if name:
            return name
    return None


def success_schema_name(operation: dict[str, Any]) -> str | None:
    responses = operation.get("responses") or {}
    for code in ("200", "201"):
        response = responses.get(code) or responses.get(
            int(code) if code.isdigit() else code
        )
        if not isinstance(response, dict):
            continue
        content = response.get("content") or {}
        json_body = content.get("application/json") or {}
        name = schema_ref_from_media(json_body.get("schema"))
        if name:
            return name
    return None


def schema_required_fields(
    spec: dict[str, Any], name: str, seen: set[str] | None = None
) -> set[str]:
    schemas = (spec.get("components") or {}).get("schemas") or {}
    schema = schemas.get(name)
    if not isinstance(schema, dict):
        return set()
    seen = seen or set()
    if name in seen:
        return set()
    seen.add(name)
    required = set(schema.get("required") or [])
    for part in schema.get("allOf") or []:
        if not isinstance(part, dict):
            continue
        if "$ref" in part:
            required |= schema_required_fields(spec, ref_name(str(part["$ref"])), seen)
        else:
            required |= set(part.get("required") or [])
            nested = part.get("$ref")
            if nested:
                required |= schema_required_fields(spec, ref_name(str(nested)), seen)
    return required


def compare_catalog_openapi(
    feast_spec: dict[str, Any], yaml_spec: dict[str, Any]
) -> list[str]:
    diffs: list[str] = []
    feast_ops = operations(feast_spec, catalog_only=True)
    yaml_ops = operations(yaml_spec, catalog_only=False)

    feast_keys = set(feast_ops)
    yaml_keys = set(yaml_ops)
    for path, method in sorted(yaml_keys - feast_keys):
        diffs.append(f"missing in Feast: {method.upper()} {path}")
    for path, method in sorted(feast_keys - yaml_keys):
        diffs.append(f"extra in Feast catalog OpenAPI: {method.upper()} {path}")

    for key in sorted(feast_keys & yaml_keys):
        path, method = key
        feast_op = feast_ops[key]
        yaml_op = yaml_ops[key]
        feast_codes = status_codes(feast_op)
        yaml_codes = status_codes(yaml_op)
        feast_success = feast_codes & SUCCESS_STATUSES
        yaml_success = yaml_codes & SUCCESS_STATUSES
        if feast_success != yaml_success:
            diffs.append(
                f"{method.upper()} {path} success/501: Feast {sorted(feast_success)} "
                f"vs yaml {sorted(yaml_success)}"
            )
        feast_only_errors = (feast_codes - yaml_codes) & ERROR_STATUSES
        if feast_only_errors:
            diffs.append(
                f"{method.upper()} {path} Feast advertises errors yaml does not: "
                f"{sorted(feast_only_errors)}"
            )
        feast_required = body_required(feast_op)
        yaml_required = body_required(yaml_op)
        if feast_required != yaml_required:
            diffs.append(
                f"{method.upper()} {path} requestBody.required: "
                f"Feast {feast_required} vs yaml {yaml_required}"
            )
        feast_schema = success_schema_name(feast_op)
        yaml_schema = success_schema_name(yaml_op)
        if feast_schema != yaml_schema:
            diffs.append(
                f"{method.upper()} {path} success schema: "
                f"Feast {feast_schema} vs yaml {yaml_schema}"
            )

    # Schema check is names + required asset_type only, not field/type equality.
    feast_schemas = (feast_spec.get("components") or {}).get("schemas") or {}
    yaml_schemas = (yaml_spec.get("components") or {}).get("schemas") or {}
    for name in REQUIRED_SCHEMAS:
        if name not in feast_schemas:
            diffs.append(f"missing Feast schema: {name}")
        if name not in yaml_schemas:
            diffs.append(f"missing yaml schema: {name}")

    for name in ("StructuredAssetResponse", "UnstructuredAssetResponse"):
        if name not in feast_schemas or name not in yaml_schemas:
            continue
        feast_fields = schema_required_fields(feast_spec, name)
        yaml_fields = schema_required_fields(yaml_spec, name)
        if "asset_type" not in feast_fields:
            diffs.append(f"Feast {name} does not require asset_type")
        if "asset_type" not in yaml_fields:
            diffs.append(f"yaml {name} does not require asset_type")

    return diffs


def run_check(
    *,
    pin_file: Path | None = None,
    yaml_file: Path | None = None,
    openapi_file: Path | None = None,
) -> int:
    pin = load_pin(pin_file)
    if yaml_file is None:
        env_file = os.environ.get("DATA_REGISTRY_CONTRACT_FILE")
        yaml_file = Path(env_file) if env_file else None

    if yaml_file is not None:
        yaml_spec = load_yaml_file(yaml_file)
        source = str(yaml_file)
    else:
        yaml_spec = fetch_contract_yaml(pin)
        source = contract_raw_url(pin)

    if openapi_file is not None:
        feast_spec = json.loads(openapi_file.read_text())
    else:
        feast_spec = generate_feast_openapi()

    diffs = compare_catalog_openapi(feast_spec, yaml_spec)
    print(f"Data Registry contract: {source}")
    print(f"Pin: {pin['repository']}@{pin['ref']} ({pin['spec_path']})")
    if not diffs:
        print("OK: Feast catalog OpenAPI matches the Data Registry contract API.")
        return 0
    print(f"FAIL: {len(diffs)} difference(s):")
    for diff in diffs:
        print(f"  - {diff}")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare Feast catalog OpenAPI to the Data Registry contract"
    )
    parser.add_argument(
        "--pin", type=Path, default=None, help="Path to contract_pin.yaml"
    )
    parser.add_argument(
        "--yaml-file",
        type=Path,
        default=None,
        help="Local contract yaml (skips GitHub fetch)",
    )
    parser.add_argument(
        "--openapi-file",
        type=Path,
        default=None,
        help="Local Feast /openapi.json (skips generation)",
    )
    args = parser.parse_args(argv)
    try:
        return run_check(
            pin_file=args.pin,
            yaml_file=args.yaml_file,
            openapi_file=args.openapi_file,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
