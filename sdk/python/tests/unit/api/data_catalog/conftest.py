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

"""Keep contract instance tests off the default unit collection.

``test_contract_instances.py`` fetches the live yaml during parametrization.
A marker skip is not enough — pytest still collects the module. Ignore that
file when unit tests exclude ``data_registry_contract``.
"""

from __future__ import annotations

from pathlib import Path

import pytest


def pytest_ignore_collect(
    collection_path: Path, config: pytest.Config
) -> bool | None:
    name = getattr(collection_path, "name", None) or getattr(
        collection_path, "basename", ""
    )
    if name != "test_contract_instances.py":
        return None
    markexpr = config.option.markexpr or ""
    wants_contract = (
        "data_registry_contract" in markexpr
        and "not data_registry_contract" not in markexpr
    )
    if not wants_contract:
        return True
    return None
