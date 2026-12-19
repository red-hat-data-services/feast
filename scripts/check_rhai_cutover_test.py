import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import yaml

from check_rhai_cutover import (
    BASE_IMAGE_REPOSITORY,
    COMPONENTS,
    INDEX,
    MULTICLOUD,
    NIGHTLY_WORKFLOW,
    SHARED_LOCK,
    inspect_cutover,
    validate,
)
from prepare_rhai_cutover import prepare

DIGEST = "a" * 64
OLD_INDEX = "https://packages.redhat.com/api/pypi/public-rhai/previous-content/simple"
BASE_IMAGE_TAG = "cpu-torch2.15-1796975703"
BASE_IMAGE = f"{BASE_IMAGE_REPOSITORY}:{BASE_IMAGE_TAG}"
OLD_BASE_IMAGE = "quay.io/aipcc/base-images/cpu-el9.8:3.6.0"


class CutoverTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.write_inputs()
        for component in COMPONENTS:
            self.write_pipeline(component)

    def write_file(self, path: Path, text: str) -> None:
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def write_pipeline(self, component: str, release: str = "3.7.0-ea.1") -> None:
        params = {
            "rhoai-version": release,
            "dockerfile": f"Dockerfiles/Dockerfile.{component}.konflux",
            "path-context": ".",
            "hermetic": True if component == "feast-mcp" else "true",
            "prefetch-input": json.dumps(
                [
                    {
                        "type": "pip",
                        "path": MULTICLOUD.as_posix(),
                        "requirements_files": [SHARED_LOCK],
                    }
                ]
            ),
        }
        document = {
            "spec": {"params": [{"name": k, "value": v} for k, v in params.items()]}
        }
        self.write_file(
            Path(f".tekton/odh-{component}-pull-request.yaml"), yaml.safe_dump(document)
        )

    def write_inputs(self, index: str = INDEX, image: str = BASE_IMAGE) -> None:
        self.write_file(MULTICLOUD / "requirements.in", f"# --default-index {index}/\n")
        self.write_file(
            MULTICLOUD / SHARED_LOCK,
            f"--index-url {index}/\n"
            "example[extra]==1.2.3 ; sys_platform == 'linux' \\\n"
            f"    --hash=sha256:{DIGEST} \\\n"
            f"    --hash=sha256:{'b' * 64}\n"
            "    # via another-package\n",
        )
        for component in COMPONENTS:
            self.write_file(
                Path(f"Dockerfiles/Dockerfile.{component}.konflux"),
                f'ARG BASE_IMAGE="{image}@sha256:{DIGEST}"\n'
                "FROM ${BASE_IMAGE} AS builder\nFROM ${BASE_IMAGE}\n",
            )

    def test_matching_inputs_use_the_same_index_across_trains(self) -> None:
        for train in ("3.7", "3.8"):
            with self.subTest(train=train):
                for component in COMPONENTS:
                    self.write_pipeline(component, f"{train}.0-ea.1")
                status = inspect_cutover(self.root, f"refs/heads/rhoai-{train}-ea.1")
                self.assertEqual(status.index, INDEX)
                with (
                    patch("check_rhai_cutover.index_is_published") as lookup,
                    redirect_stdout(StringIO()),
                ):
                    self.assertEqual(validate(status), 0)
                lookup.assert_not_called()

    def test_stale_inputs_fail_even_when_they_agree(self) -> None:
        self.write_inputs(OLD_INDEX, OLD_BASE_IMAGE)
        status = inspect_cutover(self.root, "main")
        self.assertEqual(status.errors, [])
        issues = "\n".join(status.drift)
        for filename in (
            SHARED_LOCK,
            "requirements.in",
            "Dockerfile.feature-server.konflux",
            "Dockerfile.feast-mcp.konflux",
        ):
            self.assertIn(filename, issues)
        self.assertIn(f"expected a base image from {BASE_IMAGE_REPOSITORY}", issues)
        self.assertIn(f"expected index URL {INDEX}/, found {OLD_INDEX}/", issues)
        with (
            patch("check_rhai_cutover.index_is_published", return_value=False),
            redirect_stdout(StringIO()) as output,
        ):
            self.assertEqual(validate(status), 0)
        self.assertIn("::warning::Waiting for Feast wheels", output.getvalue())
        self.assertNotIn(NIGHTLY_WORKFLOW, output.getvalue())
        with (
            patch("check_rhai_cutover.index_is_published", return_value=True) as lookup,
            redirect_stderr(StringIO()) as output,
        ):
            self.assertEqual(validate(status), 1)
        lookup.assert_called_once_with(INDEX)
        self.assertIn(issues.splitlines()[0], output.getvalue())
        self.assertIn(
            "should open a draft PR against main automatically", output.getvalue()
        )
        self.assertIn(NIGHTLY_WORKFLOW, output.getvalue())

    def test_nightly_prepares_a_cutover_only_after_publication(self) -> None:
        self.write_inputs(OLD_INDEX, OLD_BASE_IMAGE)
        lockfile = self.root / MULTICLOUD / SHARED_LOCK
        stale_lock = lockfile.read_text(encoding="utf-8")
        with (
            patch("prepare_rhai_cutover.index_is_published", return_value=False),
            redirect_stdout(StringIO()),
        ):
            self.assertIsNone(prepare(self.root))
        self.assertEqual(lockfile.read_text(encoding="utf-8"), stale_lock)

        def compile_lock(requirements_dir: Path, index: str) -> str:
            self.assertEqual(requirements_dir, self.root / MULTICLOUD)
            self.assertEqual(index, INDEX)
            return f"--index-url {index}/\nexample==1.2.3 --hash=sha256:{'c' * 64}\n"

        with (
            patch("prepare_rhai_cutover.index_is_published", return_value=True),
            patch("prepare_rhai_cutover.compile_lock", side_effect=compile_lock),
            patch(
                "prepare_rhai_cutover.resolve_image",
                side_effect=lambda repository,
                tag: f"{repository}:{tag}@sha256:{DIGEST}",
            ) as resolve_image,
        ):
            self.assertEqual(prepare(self.root, BASE_IMAGE_TAG), "3.7")
        resolve_image.assert_called_once_with(BASE_IMAGE_REPOSITORY, BASE_IMAGE_TAG)
        self.assertIn("c" * 64, lockfile.read_text(encoding="utf-8"))
        status = inspect_cutover(self.root, "main")
        self.assertEqual(status.errors + status.drift, [])
        with (
            patch("prepare_rhai_cutover.index_is_published") as lookup,
            redirect_stdout(StringIO()),
        ):
            self.assertIsNone(prepare(self.root))
        lookup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
