#!/usr/bin/env python3

import tempfile
import textwrap
import unittest
from pathlib import Path

from manifest_contract import check_duplicate_env, manager_flags


DEPLOYMENT = """
apiVersion: apps/v1
kind: Deployment
metadata:
  name: feast-operator-controller-manager
spec:
  template:
    spec:
      initContainers:
        - name: setup
          args: ["--init-flag"]
          env:
            - name: DUPLICATE
              value: one
            - name: DUPLICATE
              value: two
      containers:
        - name: manager
          args: ["--manager-flag"]
        - name: sidecar
          args: ["--sidecar-flag"]
"""


class ManifestContractTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "deployment.yaml"
        self.path.write_text(textwrap.dedent(DEPLOYMENT), encoding="utf-8")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_duplicate_env_in_init_container_is_reported(self):
        failures = check_duplicate_env([self.path])
        self.assertEqual(len(failures), 1)
        self.assertIn("initContainers container setup", failures[0])
        self.assertIn("DUPLICATE", failures[0])

    def test_manager_flags_ignore_init_and_sidecar_containers(self):
        self.assertEqual(manager_flags([self.path]), ["--manager-flag"])


if __name__ == "__main__":
    unittest.main()
