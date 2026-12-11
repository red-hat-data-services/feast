#!/usr/bin/env python3
"""Check the RHOAI train against the Feature Server and MCP build inputs."""

import argparse
import json
import re
import sys
from pathlib import Path

import yaml
from packaging.requirements import InvalidRequirement, Requirement

MULTICLOUD = Path("sdk/python/feast/infra/feature_servers/multicloud")
SHARED_LOCK = "requirements-rhai.txt"
COMPONENTS = ("feature-server", "feast-mcp")
RELEASE = re.compile(r"(?P<train>\d+\.\d+)(?:\.\d+)?(?:-[a-z]+\.\d+)?")
INDEX = "https://packages.redhat.com/api/pypi/public-rhai/rhoai/{train}/cpu-ubi9/simple"
AIPCC_IMAGE = re.compile(
    r"quay\.io/aipcc/base-images/cpu-[\w.-]+:(?:base-v)?(?P<release>[^@]+)"
    r"@sha256:[0-9a-f]{64}"
)
FROM = re.compile(
    r"(?:--platform=\S+\s+)?(?P<base>\S+)(?:\s+(?i:AS)\s+(?P<alias>\S+))?"
)
SHA256 = re.compile(r"sha256:[0-9a-fA-F]{64}")
COMPILE_INDEX = re.compile(r"(?<!\S)--(?:default-index|index-url)(?:=|[ \t]+)(\S+)")


def release_train(version: str) -> str:
    match = RELEASE.fullmatch(version)
    if match is None:
        raise ValueError(f"invalid RHOAI version {version!r}")
    return match["train"]


def pipeline_inputs(pipeline: Path, dockerfile: Path) -> tuple[str, set[str]]:
    document = yaml.safe_load(pipeline.read_text(encoding="utf-8"))
    parameters = document["spec"]["params"]
    params = {entry["name"]: entry["value"] for entry in parameters}
    if len(params) != len(parameters):
        raise ValueError("duplicate PipelineRun parameters")
    if Path(params["dockerfile"]) != dockerfile or Path(params["path-context"]) != Path(
        "."
    ):
        raise ValueError(f"expected the repository root and {dockerfile}")
    if params["hermetic"] is not True and params["hermetic"] != "true":
        raise ValueError("the build must enable hermetic mode")

    locks: set[str] = set()
    for source in json.loads(params["prefetch-input"]):
        if source["type"] != "pip":
            continue
        if Path(source["path"]) != MULTICLOUD:
            raise ValueError(f"expected pip prefetch files under {MULTICLOUD}")
        names = source["requirements_files"]
        if not isinstance(names, list) or any(
            Path(name).name != name or Path(name).suffix != ".txt" for name in names
        ):
            raise ValueError("expected requirements filenames in pip prefetch input")
        locks.update(names)
    if SHARED_LOCK not in locks:
        raise ValueError(f"pip prefetch must include {SHARED_LOCK}")

    return release_train(params["rhoai-version"]), locks


def validate_index(urls: list[str], expected: str) -> None:
    if [url.removesuffix("/") for url in urls] != [expected]:
        found = ", ".join(urls) or "none"
        raise ValueError(f"expected one index URL {expected}/, found {found}")


def validate_lockfile(lockfile: Path, index: str) -> None:
    lines = lockfile.read_text(encoding="utf-8").splitlines()
    uncommented = "\n".join(
        re.split(r"(?:^|\s)#", line, maxsplit=1)[0] for line in lines
    )
    entries = re.sub(r"\\[ \t]*\n", " ", uncommented).splitlines()
    indexes: list[str] = []
    pins = 0
    for entry in entries:
        entry = entry.strip()
        if not entry or entry == "--require-hashes":
            continue
        index_option = re.fullmatch(r"--index-url(?:=|\s+)(\S+)", entry)
        if index_option:
            indexes.append(index_option[1])
            continue

        requirement, *hashes = re.split(r"\s+--hash(?:=|\s+)", entry)
        try:
            parsed = Requirement(requirement)
        except InvalidRequirement as exc:
            raise ValueError(f"unsupported lockfile entry {entry!r}") from exc
        specifiers = list(parsed.specifier)
        if (
            parsed.url
            or len(specifiers) != 1
            or specifiers[0].operator != "=="
            or specifiers[0].version.endswith(".*")
            or not hashes
            or any(SHA256.fullmatch(value.strip()) is None for value in hashes)
        ):
            raise ValueError(f"{parsed.name} needs an exact version and SHA-256 hashes")
        pins += 1

    validate_index(indexes, index)
    if pins == 0:
        raise ValueError("no hashed requirements found")
    # uv records the compiler command in generated lockfiles. A stale command
    # can reveal a hand-edited index even when the active --index-url is correct.
    for line in lines:
        if line.startswith("#") and "uv pip compile " in line:
            validate_index(COMPILE_INDEX.findall(line), index)


def validate_dockerfile(dockerfile: Path, train: str) -> None:
    text = dockerfile.read_text(encoding="utf-8")
    values = re.findall(r"(?m)^[ \t]*(?i:ARG)[ \t]+BASE_IMAGE\b([^\n]*)", text)
    definition = (
        re.fullmatch(r"\s*=\s*(['\"]?)([^\s'\"]+)\1\s*", values[0])
        if len(values) == 1
        else None
    )
    image = AIPCC_IMAGE.fullmatch(definition[2]) if definition else None
    if image is None:
        raise ValueError("expected one AIPCC CPU BASE_IMAGE tag pinned by SHA-256")
    actual = release_train(image["release"])
    if actual != train:
        raise ValueError(f"expected a {train} AIPCC base tag, found {image['release']}")

    stages = re.findall(r"(?mi)^[ \t]*FROM[ \t]+([^\n]+)", text)
    if not stages:
        raise ValueError("no FROM instructions found")
    allowed_bases = {"${BASE_IMAGE}", "$BASE_IMAGE"}
    for stage in stages:
        instruction = FROM.fullmatch(stage.strip())
        if instruction is None or instruction["base"] not in allowed_bases:
            raise ValueError(
                f"FROM {stage} must use BASE_IMAGE or a stage derived from it"
            )
        if instruction["alias"]:
            allowed_bases.add(instruction["alias"])


def validate(root: Path, branch: str) -> list[str]:
    errors: list[str] = []
    trains: dict[str, set[str]] = {}
    branch = branch.removeprefix("refs/heads/")
    branch_train = (
        release_train(branch.removeprefix("rhoai-"))
        if branch.startswith("rhoai-")
        else None
    )
    for component in COMPONENTS:
        pipeline = Path(f".tekton/odh-{component}-pull-request.yaml")
        dockerfile = Path(f"Dockerfiles/Dockerfile.{component}.konflux")
        try:
            train, locks = pipeline_inputs(root / pipeline, dockerfile)
        except (KeyError, OSError, TypeError, ValueError, yaml.YAMLError) as exc:
            errors.append(f"{pipeline}: {exc}")
            continue
        if branch_train and train != branch_train:
            errors.append(
                f"{pipeline}: expected train {branch_train} for {branch}, found {train}"
            )
        trains.setdefault(train, set()).update(locks)
        try:
            validate_dockerfile(root / dockerfile, train)
        except (OSError, ValueError) as exc:
            errors.append(f"{dockerfile}: {exc}")

    if len(trains) > 1:
        errors.append(
            f"Feature Server and MCP declare different trains: {', '.join(sorted(trains))}"
        )
    for train, locks in trains.items():
        expected_index = INDEX.format(train=train)
        requirements = MULTICLOUD / "requirements.in"
        try:
            recipe = (root / requirements).read_text(encoding="utf-8")
            validate_index(COMPILE_INDEX.findall(recipe), expected_index)
        except (OSError, ValueError) as exc:
            errors.append(f"{requirements}: {exc}")
        for name in sorted(locks):
            lockfile = MULTICLOUD / name
            try:
                validate_lockfile(root / lockfile, expected_index)
            except (OSError, ValueError) as exc:
                errors.append(f"{lockfile}: {exc}")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--branch", default="main", help="target Git branch")
    args = parser.parse_args()
    try:
        errors = validate(Path(__file__).resolve().parents[1], args.branch)
    except ValueError as exc:
        errors = [str(exc)]
    if errors:
        print("RHOAI cutover validation failed:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    print("RHOAI cutover validation passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
