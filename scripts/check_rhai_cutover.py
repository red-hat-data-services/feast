#!/usr/bin/env python3
"""Check the RHOAI train against the Feature Server and MCP build inputs."""

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

import yaml
from packaging.requirements import InvalidRequirement, Requirement

MULTICLOUD = Path("sdk/python/feast/infra/feature_servers/multicloud")
REQUIREMENTS = MULTICLOUD / "requirements.in"
SHARED_LOCK = "requirements-rhai.txt"
COMPONENTS = ("feature-server", "feast-mcp")
RELEASE = re.compile(r"(?P<train>\d+\.\d+)(?:\.\d+)?(?:-[a-z]+\.\d+)?")
PUBLIC_RHAI = "https://packages.redhat.com/api/pypi/public-rhai"
INDEX = "https://packages.redhat.com/api/pypi/public-rhai/cpu-torch2.15-el9.8/simple"
BASE_IMAGE_REPOSITORY = "quay.io/aipcc/base-images/cpu-torch2.15-el9.8"
AIPCC_IMAGE = re.compile(
    r"(?P<repository>quay\.io/aipcc/base-images/cpu-[\w.-]+):[\w][\w.-]*"
    r"@sha256:[0-9a-f]{64}"
)
FROM = re.compile(
    r"(?:--platform=\S+\s+)?(?P<base>\S+)(?:\s+(?i:AS)\s+(?P<alias>\S+))?"
)
SHA256 = re.compile(r"sha256:[0-9a-fA-F]{64}")
COMPILE_INDEX = re.compile(r"(?<!\S)--(?:default-index|index-url)(?:=|[ \t]+)(\S+)")
NIGHTLY_WORKFLOW = (
    "https://github.com/red-hat-data-services/feast/actions/workflows/"
    "rhai-feature-server-cutover-nightly.yml"
)


class StaleIndex(ValueError):
    """An otherwise valid input still references a different content channel."""


@dataclass
class Cutover:
    release: str = ""
    locks: set[str] = field(default_factory=set)
    errors: list[str] = field(default_factory=list)
    drift: list[str] = field(default_factory=list)
    index_is_stale: bool = False

    @property
    def index(self) -> str:
        return INDEX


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

    release = params["rhoai-version"]
    release_train(release)
    return release, locks


def configured_index(urls: list[str]) -> str:
    if len(urls) == 1:
        url = urls[0].removesuffix("/")
        if url == INDEX:
            return INDEX
        # Keep recognizing old public-rhai indexes so the nightly job can migrate them.
        if url.startswith(f"{PUBLIC_RHAI}/") and url.endswith("/simple"):
            parsed = urlsplit(url)
            if not parsed.query and not parsed.fragment:
                return url
    found = ", ".join(urls) or "none"
    raise ValueError(f"expected one public-rhai index URL at {INDEX}/, found {found}")


def lockfile_index(lockfile: Path) -> str:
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

    index = configured_index(indexes)
    if pins == 0:
        raise ValueError("no hashed requirements found")
    # uv records the compiler command in generated lockfiles. A stale command
    # can reveal a hand-edited index even when the active --index-url is correct.
    for line in lines:
        if line.startswith("#") and "uv pip compile " in line:
            if configured_index(COMPILE_INDEX.findall(line)) != index:
                raise ValueError("uv compiler command and --index-url disagree")
    return index


def base_image(text: str) -> re.Match[str]:
    values = re.findall(r"(?m)^[ \t]*(?i:ARG)[ \t]+BASE_IMAGE\b([^\n]*)", text)
    definition = (
        re.fullmatch(r"\s*=\s*(['\"]?)([^\s'\"]+)\1\s*", values[0])
        if len(values) == 1
        else None
    )
    image = AIPCC_IMAGE.fullmatch(definition[2]) if definition else None
    if image is None:
        raise ValueError("expected one AIPCC CPU BASE_IMAGE tag pinned by SHA-256")
    return image


def dockerfile_repository(dockerfile: Path) -> str:
    text = dockerfile.read_text(encoding="utf-8")
    image = base_image(text)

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
    return image["repository"]


def check_index(index: str) -> None:
    if index != INDEX:
        raise StaleIndex(f"expected index URL {INDEX}/, found {index}/")


def inspect_cutover(root: Path, branch: str) -> Cutover:
    result = Cutover()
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
            release, locks = pipeline_inputs(root / pipeline, dockerfile)
        except (KeyError, OSError, TypeError, ValueError, yaml.YAMLError) as exc:
            result.errors.append(f"{pipeline}: {exc}")
            continue
        train = release_train(release)
        if branch_train and train != branch_train:
            result.errors.append(
                f"{pipeline}: expected train {branch_train} for {branch}, found {train}"
            )
        if not result.release:
            result.release = release
        elif train != release_train(result.release):
            result.errors.append(
                f"Feature Server and MCP declare different trains: {result.release}, {release}"
            )
        result.locks.update(locks)
        try:
            repository = dockerfile_repository(root / dockerfile)
            if repository != BASE_IMAGE_REPOSITORY:
                result.drift.append(
                    f"{dockerfile}: expected a base image from {BASE_IMAGE_REPOSITORY}, found {repository}"
                )
        except (OSError, ValueError) as exc:
            result.errors.append(f"{dockerfile}: {exc}")

    if not result.release:
        return result
    for path in (REQUIREMENTS, *(MULTICLOUD / name for name in sorted(result.locks))):
        try:
            if path == REQUIREMENTS:
                recipe = (root / path).read_text(encoding="utf-8")
                index = configured_index(COMPILE_INDEX.findall(recipe))
            else:
                index = lockfile_index(root / path)
            check_index(index)
        except StaleIndex as exc:
            result.index_is_stale = True
            result.drift.append(f"{path}: {exc}")
        except (OSError, ValueError) as exc:
            result.errors.append(f"{path}: {exc}")
    return result


def index_is_published(index: str) -> bool:
    url = f"{index}/feast/"
    request = Request(url, headers={"Accept": "application/vnd.pypi.simple.v1+json"})
    try:
        with urlopen(request, timeout=15) as response:
            files = json.load(response)["files"]
            if not isinstance(files, list):
                raise ValueError("invalid files list in the response")
            return any(
                file["filename"].endswith(".whl") and not file.get("yanked", False)
                for file in files
            )
    except HTTPError as exc:
        if exc.code == 404:
            return False
        raise ValueError(f"could not verify {url} (HTTP {exc.code})") from exc
    except (OSError, URLError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"could not verify {url}: {exc}") from exc


def validate(cutover: Cutover) -> int:
    published_drift = (
        not cutover.errors and bool(cutover.drift) and index_is_published(cutover.index)
    )
    if cutover.errors or published_drift:
        for error in cutover.errors + cutover.drift:
            print(f"- {error}", file=sys.stderr)
        if published_drift and cutover.index_is_stale:
            print(
                "::error::The Nightly RHOAI Cutover PR workflow should open a draft PR "
                "against main automatically. Check its latest run. "
                f"{NIGHTLY_WORKFLOW}",
                file=sys.stderr,
            )
        return 1
    if cutover.drift:
        print(f"::warning::Waiting for Feast wheels at {cutover.index}/feast/")
        for mismatch in cutover.drift:
            print(f"- {mismatch}")
    else:
        print("RHOAI cutover validation passed.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--branch", default="main", help="target Git branch")
    args = parser.parse_args()
    try:
        return validate(
            inspect_cutover(Path(__file__).resolve().parents[1], args.branch)
        )
    except ValueError as exc:
        print(f"RHOAI cutover validation failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
