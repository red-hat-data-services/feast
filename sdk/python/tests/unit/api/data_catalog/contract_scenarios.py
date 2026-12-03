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

"""Scenario registry for Data Registry contract instance tests.

Each yaml ``(path, method, status)`` except 401/403/422 must have a
function here that produces that HTTP response from Feast.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.responses import Response

from feast import FeatureStore
from feast.api.data_catalog.catalog_utils import (
    CATALOG_PROJECT,
    DEFAULT_COLLECTION,
    scoped_name,
)
from feast.api.registry.rest.rest_registry_server import RestRegistryServer
from feast.infra.offline_stores.file_source import SavedDatasetFileStorage
from feast.repo_config import RepoConfig
from feast.saved_dataset import SavedDataset

PROJECT = "demo-user-1"
COLLECTION = "underwriting"
DEST_COLLECTION = "archive"
VOLUME = "claims-docs"
PARQUET = "claims"
ICEBERG = "events"
LABEL = "pii"
CONNECTION_ID = "550e8400-e29b-41d4-a716-446655440000"
AUTH = {"X-User": "test-user"}

ScenarioFn = Callable[["ScenarioContext"], Response]
SCENARIOS: dict[tuple[str, str, str], ScenarioFn] = {}


def scenario(path: str, method: str, status: str) -> Callable[[ScenarioFn], ScenarioFn]:
    key = (path, method.lower(), str(status))

    def decorator(fn: ScenarioFn) -> ScenarioFn:
        if key in SCENARIOS:
            raise ValueError(f"duplicate scenario {key}")
        SCENARIOS[key] = fn
        return fn

    return decorator


@dataclass
class ScenarioContext:
    client: TestClient
    store: FeatureStore
    request_json: Any = field(default=None)

    def call(
        self,
        method: str,
        url: str,
        *,
        json: Any = None,
        headers: dict[str, str] | None = None,
    ) -> Response:
        if json is not None:
            self.request_json = json
        kwargs: dict[str, Any] = {}
        if json is not None:
            kwargs["json"] = json
        if headers is not None:
            kwargs["headers"] = headers
        elif method.lower() in {"post", "patch", "put"}:
            kwargs["headers"] = AUTH
        return getattr(self.client, method.lower())(url, **kwargs)

    def ensure_collection(self, collection: str = COLLECTION) -> None:
        self.client.post(
            f"/v1/{PROJECT}/namespaces",
            json={"namespace": [collection], "properties": {}},
        )

    def create_volume(self, name: str = VOLUME) -> Response:
        return self.call(
            "post",
            f"/v1/{PROJECT}/namespaces/{COLLECTION}/volumes",
            json={
                "name": name,
                "format": "documents",
                "storage_location": "s3://bucket/claims/",
            },
        )

    def create_table(self, name: str = PARQUET) -> Response:
        return self.call(
            "post",
            f"/v1/{PROJECT}/namespaces/{COLLECTION}/generic-tables",
            json={"name": name, "format": "parquet"},
        )

    def seed_iceberg(self, name: str = ICEBERG) -> None:
        self.store.registry.apply_saved_dataset(
            SavedDataset(
                name=scoped_name(PROJECT, COLLECTION, name),
                features=["fv:feature"],
                join_keys=["entity_id"],
                storage=SavedDatasetFileStorage(path="s3://bucket/events/"),
                namespace=PROJECT,
                collection=COLLECTION,
                tags={
                    "_catalog_managed": "true",
                    "asset_type": "table",
                    "format": "iceberg",
                    "owner": "uw",
                    "uuid": "00000000-0000-4000-8000-000000000001",
                },
            ),
            CATALOG_PROJECT,
        )


def make_context(tmp_path) -> ScenarioContext:
    registry_path = tmp_path / "registry.db"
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
    with patch("feast.metrics.start_metrics_server"):
        client = TestClient(
            RestRegistryServer(store).app, raise_server_exceptions=False
        )
    return ScenarioContext(client=client, store=store)


@scenario("/v1/config", "get", "200")
def get_global_config(ctx: ScenarioContext) -> Response:
    return ctx.call("get", "/v1/config")


@scenario("/v1/{project}/config", "get", "200")
def get_project_config(ctx: ScenarioContext) -> Response:
    return ctx.call("get", f"/v1/{PROJECT}/config")


@scenario("/v1/{project}/namespaces", "get", "200")
def list_namespaces(ctx: ScenarioContext) -> Response:
    return ctx.call("get", f"/v1/{PROJECT}/namespaces")


@scenario("/v1/{project}/namespaces", "post", "200")
def create_namespace(ctx: ScenarioContext) -> Response:
    return ctx.call(
        "post",
        f"/v1/{PROJECT}/namespaces",
        json={"namespace": [COLLECTION], "properties": {}},
    )


@scenario("/v1/{project}/namespaces", "post", "409")
def create_namespace_conflict(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call(
        "post",
        f"/v1/{PROJECT}/namespaces",
        json={"namespace": [COLLECTION], "properties": {}},
    )


@scenario("/v1/{project}/namespaces/{collection}", "get", "200")
def get_namespace(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call("get", f"/v1/{PROJECT}/namespaces/{COLLECTION}")


@scenario("/v1/{project}/namespaces/{collection}", "get", "404")
def get_namespace_missing(ctx: ScenarioContext) -> Response:
    return ctx.call("get", f"/v1/{PROJECT}/namespaces/{COLLECTION}")


@scenario("/v1/{project}/namespaces/{collection}", "delete", "204")
def delete_namespace(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call("delete", f"/v1/{PROJECT}/namespaces/{COLLECTION}")


@scenario("/v1/{project}/namespaces/{collection}", "delete", "400")
def delete_default_namespace(ctx: ScenarioContext) -> Response:
    return ctx.call("delete", f"/v1/{PROJECT}/namespaces/{DEFAULT_COLLECTION}")


@scenario("/v1/{project}/namespaces/{collection}", "delete", "404")
def delete_namespace_missing(ctx: ScenarioContext) -> Response:
    return ctx.call("delete", f"/v1/{PROJECT}/namespaces/{COLLECTION}")


@scenario("/v1/{project}/namespaces/{collection}", "delete", "409")
def delete_namespace_not_empty(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.create_volume()
    return ctx.call("delete", f"/v1/{PROJECT}/namespaces/{COLLECTION}")


@scenario("/v1/{project}/namespaces/{collection}", "head", "204")
def head_namespace(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call("head", f"/v1/{PROJECT}/namespaces/{COLLECTION}")


@scenario("/v1/{project}/namespaces/{collection}", "head", "404")
def head_namespace_missing(ctx: ScenarioContext) -> Response:
    return ctx.call("head", f"/v1/{PROJECT}/namespaces/{COLLECTION}")


@scenario("/v1/{project}/namespaces/{collection}/properties", "post", "200")
def update_namespace_properties(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call(
        "post",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/properties",
        json={"updates": {"owner": "data-team"}, "removals": []},
    )


@scenario("/v1/{project}/namespaces/{collection}/tables", "get", "200")
def list_iceberg_tables(ctx: ScenarioContext) -> Response:
    return ctx.call("get", f"/v1/{PROJECT}/namespaces/{DEFAULT_COLLECTION}/tables")


@scenario("/v1/{project}/namespaces/{collection}/tables", "post", "501")
def create_iceberg_table(ctx: ScenarioContext) -> Response:
    return ctx.call("post", f"/v1/{PROJECT}/namespaces/{DEFAULT_COLLECTION}/tables")


@scenario("/v1/{project}/namespaces/{collection}/tables/{table}", "get", "200")
def get_iceberg_table(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.seed_iceberg()
    return ctx.call("get", f"/v1/{PROJECT}/namespaces/{COLLECTION}/tables/{ICEBERG}")


@scenario("/v1/{project}/namespaces/{collection}/tables/{table}", "get", "404")
def get_iceberg_table_missing(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call("get", f"/v1/{PROJECT}/namespaces/{COLLECTION}/tables/missing")


@scenario("/v1/{project}/namespaces/{collection}/tables/{table}", "post", "501")
def update_iceberg_table(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call("post", f"/v1/{PROJECT}/namespaces/{COLLECTION}/tables/{ICEBERG}")


@scenario("/v1/{project}/namespaces/{collection}/tables/{table}", "delete", "501")
def delete_iceberg_table(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call("delete", f"/v1/{PROJECT}/namespaces/{COLLECTION}/tables/{ICEBERG}")


@scenario("/v1/{project}/namespaces/{collection}/tables/{table}", "head", "204")
def head_iceberg_table(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.seed_iceberg()
    return ctx.call("head", f"/v1/{PROJECT}/namespaces/{COLLECTION}/tables/{ICEBERG}")


@scenario("/v1/{project}/namespaces/{collection}/tables/{table}", "head", "404")
def head_iceberg_table_missing(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call("head", f"/v1/{PROJECT}/namespaces/{COLLECTION}/tables/missing")


@scenario("/v1/{project}/tables/rename", "post", "501")
def rename_iceberg_table(ctx: ScenarioContext) -> Response:
    return ctx.call("post", f"/v1/{PROJECT}/tables/rename")


@scenario("/v1/{project}/namespaces/{collection}/volumes", "get", "200")
def list_volumes(ctx: ScenarioContext) -> Response:
    return ctx.call("get", f"/v1/{PROJECT}/namespaces/{DEFAULT_COLLECTION}/volumes")


@scenario("/v1/{project}/namespaces/{collection}/volumes", "post", "200")
def create_volume(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.create_volume()


@scenario("/v1/{project}/namespaces/{collection}/volumes", "post", "409")
def create_volume_conflict(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.create_volume()
    return ctx.create_volume()


@scenario("/v1/{project}/namespaces/{collection}/volumes/{volume}", "get", "200")
def get_volume(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.create_volume()
    return ctx.call("get", f"/v1/{PROJECT}/namespaces/{COLLECTION}/volumes/{VOLUME}")


@scenario("/v1/{project}/namespaces/{collection}/volumes/{volume}", "get", "404")
def get_volume_missing(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call("get", f"/v1/{PROJECT}/namespaces/{COLLECTION}/volumes/missing")


@scenario("/v1/{project}/namespaces/{collection}/volumes/{volume}", "patch", "200")
def patch_volume(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.create_volume()
    return ctx.call(
        "patch",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/volumes/{VOLUME}",
        json={"description": "updated"},
    )


@scenario("/v1/{project}/namespaces/{collection}/volumes/{volume}", "patch", "400")
def patch_volume_bad(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.create_volume()
    return ctx.call(
        "patch",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/volumes/{VOLUME}",
        json={"remove_properties": ["purpose"]},
    )


@scenario("/v1/{project}/namespaces/{collection}/volumes/{volume}", "patch", "404")
def patch_volume_missing(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call(
        "patch",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/volumes/missing",
        json={"description": "updated"},
    )


@scenario("/v1/{project}/namespaces/{collection}/volumes/{volume}", "delete", "204")
def delete_volume(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.create_volume()
    return ctx.call("delete", f"/v1/{PROJECT}/namespaces/{COLLECTION}/volumes/{VOLUME}")


@scenario("/v1/{project}/namespaces/{collection}/volumes/{volume}", "delete", "404")
def delete_volume_missing(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call("delete", f"/v1/{PROJECT}/namespaces/{COLLECTION}/volumes/missing")


@scenario("/v1/{project}/namespaces/{collection}/volumes/{volume}", "head", "204")
def head_volume(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.create_volume()
    return ctx.call("head", f"/v1/{PROJECT}/namespaces/{COLLECTION}/volumes/{VOLUME}")


@scenario("/v1/{project}/namespaces/{collection}/volumes/{volume}", "head", "404")
def head_volume_missing(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call("head", f"/v1/{PROJECT}/namespaces/{COLLECTION}/volumes/missing")


@scenario("/v1/{project}/namespaces/{collection}/generic-tables", "get", "200")
def list_generic_tables(ctx: ScenarioContext) -> Response:
    return ctx.call(
        "get", f"/v1/{PROJECT}/namespaces/{DEFAULT_COLLECTION}/generic-tables"
    )


@scenario("/v1/{project}/namespaces/{collection}/generic-tables", "post", "201")
def create_generic_table(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.create_table()


@scenario("/v1/{project}/namespaces/{collection}/generic-tables", "post", "409")
def create_generic_table_conflict(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.create_table()
    return ctx.create_table()


@scenario("/v1/{project}/namespaces/{collection}/generic-tables/{table}", "get", "200")
def get_generic_table(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.create_table()
    return ctx.call(
        "get",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/generic-tables/{PARQUET}",
    )


@scenario("/v1/{project}/namespaces/{collection}/generic-tables/{table}", "get", "404")
def get_generic_table_missing(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call(
        "get",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/generic-tables/missing",
    )


@scenario(
    "/v1/{project}/namespaces/{collection}/generic-tables/{table}",
    "patch",
    "200",
)
def patch_generic_table(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.create_table()
    return ctx.call(
        "patch",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/generic-tables/{PARQUET}",
        json={"description": "updated"},
    )


@scenario(
    "/v1/{project}/namespaces/{collection}/generic-tables/{table}",
    "patch",
    "400",
)
def patch_generic_table_bad(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.create_table()
    return ctx.call(
        "patch",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/generic-tables/{PARQUET}",
        json={"remove_properties": ["purpose"]},
    )


@scenario(
    "/v1/{project}/namespaces/{collection}/generic-tables/{table}",
    "patch",
    "404",
)
def patch_generic_table_missing(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call(
        "patch",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/generic-tables/missing",
        json={"description": "updated"},
    )


@scenario(
    "/v1/{project}/namespaces/{collection}/generic-tables/{table}",
    "delete",
    "204",
)
def delete_generic_table(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.create_table()
    return ctx.call(
        "delete",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/generic-tables/{PARQUET}",
    )


@scenario(
    "/v1/{project}/namespaces/{collection}/generic-tables/{table}",
    "delete",
    "404",
)
def delete_generic_table_missing(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call(
        "delete",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/generic-tables/missing",
    )


@scenario("/v1/{project}/labels", "get", "200")
def list_labels(ctx: ScenarioContext) -> Response:
    return ctx.call("get", f"/v1/{PROJECT}/labels")


@scenario("/v1/{project}/labels", "post", "201")
def create_label(ctx: ScenarioContext) -> Response:
    return ctx.call("post", f"/v1/{PROJECT}/labels", json={"name": LABEL})


@scenario("/v1/{project}/labels", "post", "409")
def create_label_conflict(ctx: ScenarioContext) -> Response:
    ctx.call("post", f"/v1/{PROJECT}/labels", json={"name": LABEL})
    return ctx.call("post", f"/v1/{PROJECT}/labels", json={"name": LABEL})


@scenario("/v1/{project}/labels/{label}", "delete", "204")
def delete_label(ctx: ScenarioContext) -> Response:
    ctx.call("post", f"/v1/{PROJECT}/labels", json={"name": LABEL})
    return ctx.call("delete", f"/v1/{PROJECT}/labels/{LABEL}")


@scenario("/v1/{project}/labels/{label}", "delete", "404")
def delete_label_missing(ctx: ScenarioContext) -> Response:
    return ctx.call("delete", f"/v1/{PROJECT}/labels/{LABEL}")


@scenario("/v1/{project}/connections/{source}/{connection_id}/assets", "get", "200")
def list_connection_assets(ctx: ScenarioContext) -> Response:
    return ctx.call("get", f"/v1/{PROJECT}/connections/dch/{CONNECTION_ID}/assets")


@scenario("/v1/{project}/connections/{source}/{connection_id}/assets", "get", "400")
def list_connection_assets_bad(ctx: ScenarioContext) -> Response:
    return ctx.call("get", f"/v1/{PROJECT}/connections/dch/not-a-uuid/assets")


@scenario("/v1/{project}/search", "get", "200")
def search(ctx: ScenarioContext) -> Response:
    return ctx.call("get", f"/v1/{PROJECT}/search")


@scenario("/v1/{project}/search", "get", "400")
def search_bad(ctx: ScenarioContext) -> Response:
    return ctx.client.get(f"/v1/{PROJECT}/search?sort_by=match_score")


# Collection rename and asset move are in the yaml. Feast does not mount
# them. The instance tests still call the URLs and fail until the routes
# exist — do not skip or xfail.


@scenario("/v1/{project}/namespaces/{collection}/rename", "post", "200")
def rename_collection(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call(
        "post",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/rename",
        json={"newNamespace": [DEST_COLLECTION]},
    )


@scenario("/v1/{project}/namespaces/{collection}/rename", "post", "400")
def rename_collection_bad(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call(
        "post",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/rename",
        json={"newNamespace": []},
    )


@scenario("/v1/{project}/namespaces/{collection}/rename", "post", "404")
def rename_collection_missing(ctx: ScenarioContext) -> Response:
    return ctx.call(
        "post",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/rename",
        json={"newNamespace": [DEST_COLLECTION]},
    )


@scenario("/v1/{project}/namespaces/{collection}/rename", "post", "409")
def rename_collection_conflict(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.ensure_collection(DEST_COLLECTION)
    return ctx.call(
        "post",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/rename",
        json={"newNamespace": [DEST_COLLECTION]},
    )


@scenario("/v1/{project}/namespaces/{collection}/assets/{asset}/move", "post", "200")
def move_asset(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.ensure_collection(DEST_COLLECTION)
    ctx.create_volume()
    return ctx.call(
        "post",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/assets/{VOLUME}/move",
        json={"destinationNamespace": [DEST_COLLECTION]},
    )


@scenario("/v1/{project}/namespaces/{collection}/assets/{asset}/move", "post", "400")
def move_asset_bad(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.create_volume()
    return ctx.call(
        "post",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/assets/{VOLUME}/move",
        json={"destinationNamespace": []},
    )


@scenario("/v1/{project}/namespaces/{collection}/assets/{asset}/move", "post", "404")
def move_asset_missing(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    return ctx.call(
        "post",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/assets/{VOLUME}/move",
        json={"destinationNamespace": [DEST_COLLECTION]},
    )


@scenario("/v1/{project}/namespaces/{collection}/assets/{asset}/move", "post", "409")
def move_asset_conflict(ctx: ScenarioContext) -> Response:
    ctx.ensure_collection()
    ctx.ensure_collection(DEST_COLLECTION)
    ctx.create_volume()
    ctx.call(
        "post",
        f"/v1/{PROJECT}/namespaces/{DEST_COLLECTION}/volumes",
        json={
            "name": VOLUME,
            "format": "documents",
            "storage_location": "s3://bucket/archive/",
        },
    )
    return ctx.call(
        "post",
        f"/v1/{PROJECT}/namespaces/{COLLECTION}/assets/{VOLUME}/move",
        json={"destinationNamespace": [DEST_COLLECTION]},
    )
