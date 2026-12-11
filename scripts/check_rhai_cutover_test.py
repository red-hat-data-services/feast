import json
import tempfile
import unittest
from pathlib import Path

import yaml

from check_rhai_cutover import COMPONENTS, INDEX, MULTICLOUD, SHARED_LOCK, validate

DIGEST = "a" * 64
POWER_LOCK = "requirements-ppc64le2.txt"


class CutoverTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.write_inputs("3.7")
        for component in COMPONENTS:
            self.write_pipeline(component, "3.7.0-ea.1")

    def write_file(self, path: Path, text: str) -> None:
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def write_pipeline(
        self, component: str, release: str, locks: tuple[str, ...] = (SHARED_LOCK,)
    ) -> None:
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
                        "requirements_files": locks,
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

    def write_inputs(self, train: str) -> None:
        index = INDEX.format(train=train)
        self.write_file(
            MULTICLOUD / "requirements.in", f"# --default-index {index}/ \\" + "\n"
        )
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
                f'ARG BASE_IMAGE="quay.io/aipcc/base-images/cpu-el9.8:{train}.0@sha256:{DIGEST}"\n'
                "FROM ${BASE_IMAGE} AS builder\nFROM ${BASE_IMAGE}\n",
            )

    def test_matching_train_passes(self) -> None:
        self.assertEqual(validate(self.root, "refs/heads/rhoai-3.7-ea.1"), [])
        self.assertEqual(validate(self.root, "main"), [])

    def test_stale_inputs_fail_even_when_they_agree(self) -> None:
        self.write_inputs("3.6")
        issues = "\n".join(validate(self.root, "main"))
        for filename in (
            SHARED_LOCK,
            "requirements.in",
            "Dockerfile.feature-server.konflux",
            "Dockerfile.feast-mcp.konflux",
        ):
            self.assertIn(filename, issues)
        self.assertIn("expected a 3.7 AIPCC base tag, found 3.6.0", issues)

    def test_target_release_branch_catches_a_stale_pipeline_train(self) -> None:
        self.write_inputs("3.6")
        for component in COMPONENTS:
            self.write_pipeline(component, "3.6.0")
        self.assertIn("expected train 3.7", "\n".join(validate(self.root, "rhoai-3.7")))

    def test_components_must_declare_the_same_train(self) -> None:
        self.write_pipeline("feast-mcp", "3.6.0")
        self.assertIn("different trains", "\n".join(validate(self.root, "main")))

    def test_invalid_requirements_cannot_pass_hash_validation(self) -> None:
        index = INDEX.format(train="3.7")
        for entry in (
            "example==1.2.3",
            "example==1.2.3 --hash=sha256:abc",
            f"example==1.* --hash=sha256:{DIGEST}",
            f"example @ https://example.org/example.whl --hash=sha256:{DIGEST}",
            "--extra-index-url https://example.org/simple/",
        ):
            with self.subTest(entry=entry):
                self.write_file(
                    MULTICLOUD / SHARED_LOCK, f"--index-url {index}/\n{entry}\n"
                )
                self.assertIn(SHARED_LOCK, "\n".join(validate(self.root, "main")))

    def test_each_prefetched_lockfile_is_checked(self) -> None:
        self.write_pipeline("feature-server", "3.7.0-ea.1", (SHARED_LOCK, POWER_LOCK))
        self.assertIn(POWER_LOCK, "\n".join(validate(self.root, "main")))
        lock = (self.root / MULTICLOUD / SHARED_LOCK).read_text(encoding="utf-8")
        self.write_file(MULTICLOUD / POWER_LOCK, lock.replace("/3.7/", "/3.6/"))
        self.assertIn(POWER_LOCK, "\n".join(validate(self.root, "main")))
        self.write_file(MULTICLOUD / POWER_LOCK, lock)
        self.assertEqual(validate(self.root, "main"), [])

    def test_updating_only_the_index_directive_leaves_a_stale_lock_header(self) -> None:
        path = MULTICLOUD / SHARED_LOCK
        lock = (self.root / path).read_text(encoding="utf-8")
        stale_index = INDEX.format(train="3.6")
        self.write_file(
            path,
            f"# uv pip compile requirements.in --default-index {stale_index}/\n{lock}",
        )
        self.assertIn(stale_index, "\n".join(validate(self.root, "main")))

    def test_prefetch_must_include_the_shared_lock(self) -> None:
        self.write_pipeline("feature-server", "3.7.0-ea.1", ())
        self.assertIn(
            "pip prefetch must include", "\n".join(validate(self.root, "main"))
        )

    def test_base_image_must_be_pinned_and_used(self) -> None:
        path = Path("Dockerfiles/Dockerfile.feature-server.konflux")
        dockerfile = (self.root / path).read_text(encoding="utf-8")
        self.write_file(path, dockerfile.replace(f"@sha256:{DIGEST}", ""))
        self.assertIn("pinned by SHA-256", "\n".join(validate(self.root, "main")))
        self.write_file(
            path, dockerfile.replace("FROM ${BASE_IMAGE}\n", "FROM scratch\n")
        )
        self.assertIn("FROM scratch must use", "\n".join(validate(self.root, "main")))
        self.write_file(path, dockerfile + "FROM builder AS another_stage\n")
        self.assertEqual(validate(self.root, "main"), [])


if __name__ == "__main__":
    unittest.main()
