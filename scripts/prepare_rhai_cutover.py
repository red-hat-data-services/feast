#!/usr/bin/env python3
"""Prepare a reviewable AIPCC cutover once the new train is published."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from check_rhai_cutover import (
    BASE_IMAGE_REPOSITORY,
    COMPONENTS,
    COMPILE_INDEX,
    MULTICLOUD,
    REQUIREMENTS,
    SHARED_LOCK,
    base_image,
    configured_index,
    index_is_published,
    inspect_cutover,
    release_train,
)


def compile_lock(requirements_dir: Path, index: str) -> str:
    # The shared lock is prefetched for Python 3.12 on all three Linux architectures.
    environments = json.dumps(
        [
            f"sys_platform == 'linux' and platform_machine == '{arch}' and python_version == '3.12'"
            for arch in ("x86_64", "aarch64", "ppc64le")
        ]
    )
    with tempfile.TemporaryDirectory() as temp:
        config = Path(temp) / "pyproject.toml"
        output = Path(temp) / SHARED_LOCK
        shutil.copyfile(
            requirements_dir / "requirements.in", Path(temp) / "requirements.in"
        )
        config.write_text(
            '[project]\nname = "rhai-cutover"\nversion = "0.0.0"\n'
            'requires-python = ">=3.12,<3.13"\n'
            f"[tool.uv]\nenvironments = {environments}\nrequired-environments = {environments}\n",
            encoding="utf-8",
        )
        subprocess.run(
            [
                "uv",
                "pip",
                "compile",
                "requirements.in",
                "--universal",
                "--python-version",
                "3.12",
                "--only-binary",
                ":all:",
                "--default-index",
                f"{index}/",
                "--prerelease=if-necessary",
                "--no-strip-markers",
                "--generate-hashes",
                "--emit-index-url",
                "--no-header",
                "--output-file",
                str(output),
            ],
            cwd=temp,
            check=True,
        )
        return (
            "# Generated from requirements.in by scripts/prepare_rhai_cutover.py.\n"
            + output.read_text(encoding="utf-8")
        )


def resolve_image(repository: str, release: str) -> str:
    reference = f"{repository}:{release}"
    manifest = subprocess.check_output(
        [
            "docker",
            "buildx",
            "imagetools",
            "inspect",
            "--raw",
            reference,
        ]
    )
    # Pin the manifest index so a single reference can still select each platform.
    platforms = {
        item["platform"]["architecture"]
        for item in json.loads(manifest)["manifests"]
        if item.get("platform", {}).get("os") == "linux"
    }
    if not {"amd64", "arm64"}.issubset(platforms):
        raise ValueError(
            f"{reference} must cover the Linux amd64 and arm64 image builds"
        )
    return f"{reference}@sha256:{hashlib.sha256(manifest).hexdigest()}"


def prepare(root: Path, approved_base_tag: str = "") -> str | None:
    status = inspect_cutover(root, "main")
    if status.errors:
        raise ValueError("\n".join(status.errors))
    if not status.index_is_stale:
        print("The package index already matches the AIPCC content channel.")
        return None
    if not index_is_published(status.index):
        print(f"::warning::Waiting for Feast wheels at {status.index}/feast/")
        return None
    if status.locks != {SHARED_LOCK}:
        raise ValueError("automatic regeneration supports the shared RHAI lockfile")

    train = release_train(status.release)
    dockerfiles: list[tuple[Path, str, str]] = []
    pinned_channel_image = ""
    for component in COMPONENTS:
        path = root / f"Dockerfiles/Dockerfile.{component}.konflux"
        dockerfile = path.read_text(encoding="utf-8")
        image = base_image(dockerfile)
        dockerfiles.append((path, dockerfile, image[0]))
        if not pinned_channel_image and image["repository"] == BASE_IMAGE_REPOSITORY:
            pinned_channel_image = image[0]

    if approved_base_tag:
        pinned_channel_image = resolve_image(BASE_IMAGE_REPOSITORY, approved_base_tag)
    if not pinned_channel_image:
        raise ValueError(
            f"set RHAI_CUTOVER_BASE_TAG to a published tag from {BASE_IMAGE_REPOSITORY}"
        )
    changes = {
        path: dockerfile.replace(current, pinned_channel_image, 1)
        for path, dockerfile, current in dockerfiles
    }

    recipe_path = root / REQUIREMENTS
    recipe = recipe_path.read_text(encoding="utf-8")
    current_index = configured_index(COMPILE_INDEX.findall(recipe))
    if current_index != status.index:
        changes[recipe_path] = recipe.replace(current_index, status.index)
    changes[root / MULTICLOUD / SHARED_LOCK] = compile_lock(
        root / MULTICLOUD, status.index
    )
    for path, text in changes.items():
        path.write_text(text, encoding="utf-8")

    result = inspect_cutover(root, "main")
    if result.errors or result.drift:
        raise ValueError("\n".join(result.errors + result.drift))
    return train


def main() -> int:
    try:
        train = prepare(
            Path(__file__).resolve().parents[1],
            os.environ.get("RHAI_CUTOVER_BASE_TAG", ""),
        )
        if train and (output := os.environ.get("GITHUB_OUTPUT")):
            with Path(output).open("a", encoding="utf-8") as handle:
                print(f"train={train}", file=handle)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        print(f"RHAI cutover preparation failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
