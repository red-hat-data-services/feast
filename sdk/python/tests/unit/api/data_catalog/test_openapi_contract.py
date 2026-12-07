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

from pathlib import Path
from typing import Any

from pytest import MonkeyPatch

from feast.api.registry.rest.data_catalog_openapi_contract import (
    body_required,
    compare_catalog_openapi,
    is_catalog_path,
    list_yaml_cases,
    load_pin,
    schema_required_fields,
)


def _spec(
    paths: dict[str, Any], schemas: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {"paths": paths, "components": {"schemas": schemas or {}}}


def test_pin_defaults_are_overridable(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    pin_file = tmp_path / "contract_pin.yaml"
    pin_file.write_text(
        "repository: opendatahub-io/data-registry\n"
        "ref: main\n"
        "spec_path: api-contract/data-registry-api.yaml\n"
    )
    pin = load_pin(pin_file)
    assert pin["repository"] == "opendatahub-io/data-registry"
    assert pin["ref"] == "main"
    monkeypatch.setenv("DATA_REGISTRY_CONTRACT_REPOSITORY", "aniketpalu/data-registry")
    monkeypatch.setenv(
        "DATA_REGISTRY_CONTRACT_REF", "feat/align-openapi-to-feast-runtime"
    )
    pin = load_pin(pin_file)
    assert pin["repository"] == "aniketpalu/data-registry"
    assert pin["ref"] == "feat/align-openapi-to-feast-runtime"


def test_missing_request_body_equals_not_required():
    assert body_required({}) is False
    assert body_required({"requestBody": {"required": False}}) is False
    assert body_required({"requestBody": {"required": True}}) is True


def test_compare_identical_catalog_is_empty():
    schemas = {
        "StructuredAssetResponse": {
            "required": ["asset_type", "format"],
            "properties": {"asset_type": {"const": "table"}},
        },
        "UnstructuredAssetResponse": {
            "required": ["asset_type", "format"],
            "properties": {"asset_type": {"const": "volume"}},
        },
        "AssetListResponse": {"required": ["assets"]},
        "RhaiConnectionRef": {"properties": {"type": {"const": "secret"}}},
    }
    paths = {
        "/v1/{project}/namespaces/{collection}/generic-tables": {
            "get": {
                "responses": {
                    "200": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "$ref": "#/components/schemas/AssetListResponse"
                                }
                            }
                        }
                    },
                    "401": {},
                    "422": {},
                }
            }
        }
    }
    diffs = compare_catalog_openapi(_spec(paths, schemas), _spec(paths, schemas))
    assert diffs == []


def test_compare_reports_missing_path_and_success_mismatch():
    feast = _spec(
        {
            "/v1/{project}/namespaces/{collection}/generic-tables": {
                "get": {"responses": {"200": {}, "422": {}}},
                "post": {"responses": {"200": {}}},
            }
        },
        {
            "StructuredAssetResponse": {"required": ["asset_type"]},
            "UnstructuredAssetResponse": {"required": ["asset_type"]},
            "AssetListResponse": {},
            "RhaiConnectionRef": {},
        },
    )
    yaml_spec = _spec(
        {
            "/v1/{project}/namespaces/{collection}/generic-tables": {
                "get": {"responses": {"200": {}, "400": {}, "401": {}}},
                "post": {"responses": {"201": {}, "409": {}}},
            }
        },
        {
            "StructuredAssetResponse": {"allOf": [{"required": ["asset_type"]}]},
            "UnstructuredAssetResponse": {"required": ["asset_type"]},
            "AssetListResponse": {},
            "RhaiConnectionRef": {},
        },
    )
    diffs = compare_catalog_openapi(feast, yaml_spec)
    assert any("success/501" in diff and "POST" in diff for diff in diffs)


def test_yaml_extra_404_is_not_a_failure():
    schemas = {
        "StructuredAssetResponse": {"required": ["asset_type"]},
        "UnstructuredAssetResponse": {"required": ["asset_type"]},
        "AssetListResponse": {},
        "RhaiConnectionRef": {},
    }
    feast = _spec(
        {
            "/v1/{project}/namespaces/{collection}/generic-tables/{table}": {
                "get": {"responses": {"200": {}}},
            }
        },
        schemas,
    )
    yaml_spec = _spec(
        {
            "/v1/{project}/namespaces/{collection}/generic-tables/{table}": {
                "get": {"responses": {"200": {}, "404": {}, "401": {}}},
            }
        },
        schemas,
    )
    assert compare_catalog_openapi(feast, yaml_spec) == []


def test_feast_extra_error_code_is_a_failure():
    schemas = {
        "StructuredAssetResponse": {"required": ["asset_type"]},
        "UnstructuredAssetResponse": {"required": ["asset_type"]},
        "AssetListResponse": {},
        "RhaiConnectionRef": {},
    }
    feast = _spec(
        {
            "/v1/{project}/namespaces/{collection}/generic-tables": {
                "post": {"responses": {"201": {}, "409": {}}},
            }
        },
        schemas,
    )
    yaml_spec = _spec(
        {
            "/v1/{project}/namespaces/{collection}/generic-tables": {
                "post": {"responses": {"201": {}}},
            }
        },
        schemas,
    )
    diffs = compare_catalog_openapi(feast, yaml_spec)
    assert any("409" in diff and "yaml does not" in diff for diff in diffs)


def test_optional_body_matches_omitted_body():
    feast = _spec(
        {
            "/v1/{project}/namespaces/{collection}/tables": {
                "post": {"responses": {"501": {}}},
            }
        }
    )
    yaml_spec = _spec(
        {
            "/v1/{project}/namespaces/{collection}/tables": {
                "post": {
                    "requestBody": {"required": False},
                    "responses": {"501": {}},
                }
            }
        }
    )
    diffs = [
        diff
        for diff in compare_catalog_openapi(feast, yaml_spec)
        if "requestBody.required" in diff
    ]
    assert diffs == []


def test_catalog_path_filter():
    assert is_catalog_path("/v1/config")
    assert is_catalog_path("/v1/{project}/namespaces/default/generic-tables")
    assert is_catalog_path("/v1/{project}/connections/{source}/{connection_id}/assets")
    assert not is_catalog_path("/entities")
    assert not is_catalog_path("/v1/projects")


def test_list_yaml_cases_skips_proxy_and_fastapi_errors():
    spec = {
        "paths": {
            "/v1/config": {
                "get": {
                    "responses": {
                        200: {},
                        401: {},
                        403: {},
                        422: {},
                    }
                }
            },
            "/v1/{project}/search": {
                "get": {"responses": {200: {}, 400: {}}},
            },
        }
    }
    assert set(list_yaml_cases(spec)) == {
        ("/v1/config", "get", "200"),
        ("/v1/{project}/search", "get", "200"),
        ("/v1/{project}/search", "get", "400"),
    }


def test_allof_required_includes_asset_type():
    spec = {
        "components": {
            "schemas": {
                "AssetResponseBase": {"required": ["name"]},
                "StructuredAssetResponse": {
                    "allOf": [
                        {"$ref": "#/components/schemas/AssetResponseBase"},
                        {"required": ["asset_type", "format"]},
                    ]
                },
            }
        }
    }
    required = schema_required_fields(spec, "StructuredAssetResponse")
    assert "asset_type" in required
    assert "name" in required
