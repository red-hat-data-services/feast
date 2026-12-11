import json
import tempfile
import unittest
from pathlib import Path

import yaml

from check_rhai_cutover import COMPONENTS, INDEX, MULTICLOUD, SHARED_LOCK, validate

DIGEST = "a" * 64


class CutoverTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.write_inputs("3.7")
        for component in COMPONENTS:
            self.write_pipeline(component)

    def write_file(self, path: Path, text: str) -> None:
        path = self.root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def write_pipeline(self, component: str) -> None:
        params = {
            "rhoai-version": "3.7.0-ea.1",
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

    def write_inputs(self, train: str) -> None:
        index = INDEX.format(train=train)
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


if __name__ == "__main__":
    unittest.main()
