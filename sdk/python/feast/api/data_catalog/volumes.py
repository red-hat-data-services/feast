# Copyright 2026 The Feast Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""RHOAI volume catalog routes (RHAI-376).

Register/list/update/delete SavedDataset rows with asset_type=volume.
Does not create or delete object-storage files.
"""

from __future__ import annotations

from fastapi import APIRouter, Header, Request, Response

from feast.api.data_catalog.catalog_assets import (
    DISPLAY_NAME_TAG,
    connection_ref_to_tag,
    delete_catalog_dataset,
    get_catalog_dataset,
    insert_catalog_dataset,
    labels_to_tag,
    list_catalog_datasets,
    merge_labels,
    merge_public_properties,
    notes_from_properties,
    owner_from_identity,
    remove_custom_properties,
    replace_catalog_dataset,
    unstructured_catalog_response,
    validate_property_overlap,
)
from feast.api.data_catalog.catalog_utils import (
    _registry,
    _require_namespace,
    _require_part,
    resolve_namespace,
    validate_namespace_exists,
)
from feast.api.data_catalog.errors import (
    BadRequestException,
    NoSuchNamespaceException,
    NoSuchVolumeException,
)
from feast.api.data_catalog.models import (
    CreateVolumeRequest,
    ListVolumesResponse,
    UnstructuredAssetResponse,
    UpdateVolumeRequest,
)
from feast.infra.offline_stores.file_source import SavedDatasetFileStorage
from feast.infra.registry.base_registry import BaseRegistry
from feast.saved_dataset import SavedDataset


def _as_bad_request(exc: ValueError) -> BadRequestException:
    return BadRequestException(str(exc))


def _rhai_ns(project: str) -> str:
    try:
        return _require_namespace(project)
    except ValueError as exc:
        raise _as_bad_request(exc) from exc


def _collection_name(collection: str) -> str:
    try:
        return resolve_namespace(collection)
    except ValueError as exc:
        raise _as_bad_request(exc) from exc


def _resource_name(volume: str) -> str:
    try:
        return _require_part("name", volume)
    except ValueError as exc:
        raise _as_bad_request(exc) from exc


def _require_collection(registry: BaseRegistry, rhai_ns: str, collection: str) -> None:
    if not validate_namespace_exists(registry, rhai_ns, collection):
        raise NoSuchNamespaceException(f"Namespace does not exist: {collection}")


def _get_volume(
    registry: BaseRegistry, rhai_ns: str, collection: str, volume: str
) -> SavedDataset:
    dataset = get_catalog_dataset(registry, rhai_ns, collection, volume)
    if dataset is None or (dataset.tags or {}).get("asset_type") != "volume":
        raise NoSuchVolumeException(f"Volume does not exist: {collection}.{volume}")
    return dataset


def get_volume_router() -> APIRouter:
    router = APIRouter(tags=["volumes"])

    @router.get(
        "/v1/{project}/namespaces/{collection}/volumes",
        response_model=ListVolumesResponse,
        response_model_exclude_unset=True,
    )
    def list_volumes(
        project: str, collection: str, request: Request
    ) -> ListVolumesResponse:
        rhai_ns = _rhai_ns(project)
        col = _collection_name(collection)
        registry = _registry(request)
        _require_collection(registry, rhai_ns, col)
        volumes = [
            unstructured_catalog_response(dataset, col)
            for dataset in list_catalog_datasets(
                registry, rhai_ns, col, asset_type="volume"
            )
        ]
        return ListVolumesResponse(volumes=volumes)

    @router.post(
        "/v1/{project}/namespaces/{collection}/volumes",
        response_model=UnstructuredAssetResponse,
        response_model_exclude_unset=True,
    )
    def create_volume(
        project: str,
        collection: str,
        body: CreateVolumeRequest,
        request: Request,
        x_remote_user: str | None = Header(default=None, alias="X-Remote-User"),
        x_user: str | None = Header(default=None, alias="X-User"),
        kubeflow_userid: str | None = Header(default=None, alias="kubeflow-userid"),
    ) -> UnstructuredAssetResponse:
        rhai_ns = _rhai_ns(project)
        col = _collection_name(collection)
        registry = _registry(request)
        _require_collection(registry, rhai_ns, col)
        resource_name = _resource_name(body.name)
        try:
            label_tags = labels_to_tag(body.labels)
            ref_tags = connection_ref_to_tag(body.connection_ref)
        except ValueError as exc:
            raise _as_bad_request(exc) from exc
        tags = {
            **notes_from_properties(body.properties),
            **label_tags,
            **ref_tags,
            "asset_type": "volume",
            "format": body.format,
            "owner": owner_from_identity(x_remote_user, x_user, kubeflow_userid),
        }
        for key in ("purpose", "license", "maturity", "domain", "pii"):
            value = getattr(body, key)
            if value:
                tags[key] = value
        dataset = insert_catalog_dataset(
            registry,
            rhai_ns=rhai_ns,
            collection=col,
            resource_name=resource_name,
            display_name=body.display_name or resource_name,
            location=(body.storage_location or "").strip(),
            tags=tags,
            description=body.description or "",
        )
        return unstructured_catalog_response(dataset, col)

    @router.get(
        "/v1/{project}/namespaces/{collection}/volumes/{volume}",
        response_model=UnstructuredAssetResponse,
        response_model_exclude_unset=True,
    )
    def get_volume(
        project: str, collection: str, volume: str, request: Request
    ) -> UnstructuredAssetResponse:
        rhai_ns = _rhai_ns(project)
        col = _collection_name(collection)
        registry = _registry(request)
        _require_collection(registry, rhai_ns, col)
        dataset = _get_volume(registry, rhai_ns, col, _resource_name(volume))
        return unstructured_catalog_response(dataset, col)

    @router.head(
        "/v1/{project}/namespaces/{collection}/volumes/{volume}",
        status_code=204,
    )
    def volume_exists(
        project: str, collection: str, volume: str, request: Request
    ) -> Response:
        rhai_ns = _rhai_ns(project)
        col = _collection_name(collection)
        registry = _registry(request)
        _require_collection(registry, rhai_ns, col)
        _get_volume(registry, rhai_ns, col, _resource_name(volume))
        return Response(status_code=204)

    @router.patch(
        "/v1/{project}/namespaces/{collection}/volumes/{volume}",
        response_model=UnstructuredAssetResponse,
        response_model_exclude_unset=True,
    )
    def update_volume(
        project: str,
        collection: str,
        volume: str,
        body: UpdateVolumeRequest,
        request: Request,
    ) -> UnstructuredAssetResponse:
        rhai_ns = _rhai_ns(project)
        col = _collection_name(collection)
        registry = _registry(request)
        _require_collection(registry, rhai_ns, col)
        dataset = _get_volume(registry, rhai_ns, col, _resource_name(volume))
        tags = dict(dataset.tags or {})
        if body.display_name is not None:
            tags[DISPLAY_NAME_TAG] = body.display_name
        if body.format is not None:
            tags["format"] = body.format
        if "connection_ref" in body.model_fields_set:
            tags.pop("_connection_ref", None)
            try:
                tags.update(connection_ref_to_tag(body.connection_ref))
            except ValueError as exc:
                raise _as_bad_request(exc) from exc
        if body.add_labels or body.remove_labels:
            try:
                tags = merge_labels(
                    tags, add=body.add_labels, remove=body.remove_labels
                )
            except ValueError as exc:
                raise _as_bad_request(exc) from exc
        if body.properties is not None or body.remove_properties:
            validate_property_overlap(body.properties, body.remove_properties)
        if body.properties is not None:
            tags = merge_public_properties(tags, body.properties)
        if body.remove_properties:
            tags = remove_custom_properties(tags, body.remove_properties)
        for key in ("purpose", "license", "maturity", "domain", "pii"):
            if key in body.model_fields_set:
                value = getattr(body, key)
                if value is None:
                    tags.pop(key, None)
                else:
                    tags[key] = value
        if body.description is not None:
            dataset.description = body.description
        if "storage_location" in body.model_fields_set:
            path = body.storage_location or ""
            dataset.storage = SavedDatasetFileStorage(path=path)
        tags["asset_type"] = "volume"
        dataset.tags = tags
        updated = replace_catalog_dataset(registry, dataset)
        return unstructured_catalog_response(updated, col)

    @router.delete(
        "/v1/{project}/namespaces/{collection}/volumes/{volume}",
        status_code=204,
    )
    def delete_volume(
        project: str, collection: str, volume: str, request: Request
    ) -> Response:
        rhai_ns = _rhai_ns(project)
        col = _collection_name(collection)
        registry = _registry(request)
        _require_collection(registry, rhai_ns, col)
        resource_name = _resource_name(volume)
        _get_volume(registry, rhai_ns, col, resource_name)
        delete_catalog_dataset(registry, rhai_ns, col, resource_name)
        return Response(status_code=204)

    return router
