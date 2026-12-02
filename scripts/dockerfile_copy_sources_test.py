#!/usr/bin/env python3

import io
import unittest

from dockerfile_copy_sources import copy_sources


def sources(text):
    return list(copy_sources(io.StringIO(text)))


class CopySourcesTest(unittest.TestCase):
    def test_shell_form_with_multiple_sources(self):
        self.assertEqual(sources("COPY a.txt b.txt /dest\n"), ["a.txt", "b.txt"])

    def test_options_are_not_sources(self):
        self.assertEqual(
            sources("COPY --chown=1001:0 --chmod=755 a.txt /dest\n"), ["a.txt"]
        )
        self.assertEqual(
            sources("COPY --chown 1001:0 a.txt /dest\n"), ["a.txt"]
        )

    def test_json_form(self):
        self.assertEqual(
            sources('COPY ["a.txt", "b.txt", "/dest"]\n'), ["a.txt", "b.txt"]
        )
        self.assertEqual(sources('COPY --chown=1001:0 ["a.txt", "/dest"]\n'), ["a.txt"])

    def test_from_stage_is_not_a_build_context_source(self):
        self.assertEqual(sources("COPY --from=builder /src /dest\n"), [])
        self.assertEqual(sources('COPY --from=builder ["/src", "/dest"]\n'), [])

    def test_line_continuation(self):
        self.assertEqual(sources("COPY a.txt \\\n b.txt /dest\n"), ["a.txt", "b.txt"])

    def test_copy_without_destination_is_rejected(self):
        with self.assertRaises(ValueError):
            sources("COPY a.txt\n")

    def test_invalid_json_is_rejected(self):
        with self.assertRaises(ValueError):
            sources('COPY ["a.txt", 1, "/dest"]\n')


if __name__ == "__main__":
    unittest.main()
