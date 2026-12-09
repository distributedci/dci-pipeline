#
# Copyright (C) 2023 Red Hat, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

import os
import tempfile
import unittest
from unittest import mock

from dcipipeline import auto


class TestAuto(unittest.TestCase):
    def test_parse_desctription(self):
        description = "TestFoo: bar"
        self.assertEqual(
            auto.parse_description(description), {("Foo", "", ("bar",)): ["bar"]}
        )

    def test_parse_description_specification(self):
        description = "TestFoo+installed=true: bar"
        self.assertEqual(
            auto.parse_description(description),
            {("Foo", "installed=true", ("bar",)): ["bar"]},
        )

    def test_parse_description_keeps_two_specifications_apart(self):
        description = "TestFoo+installed=true: bar\nTestFoo+installed=false: baz"
        self.assertEqual(
            auto.parse_description(description),
            {
                ("Foo", "installed=true", ("bar",)): ["bar"],
                ("Foo", "installed=false", ("baz",)): ["baz"],
            },
        )

    def test_parse_description_keeps_two_argument_sets_apart(self):
        # two hints for the same section with the same (empty) specification
        # and different arguments launch two jobs, the second one used to
        # silently overwrite the first one
        description = "TestFoo: bar\nTestFoo: baz qux"
        self.assertEqual(
            auto.parse_description(description),
            {
                ("Foo", "", ("bar",)): ["bar"],
                ("Foo", "", ("baz", "qux")): ["baz", "qux"],
            },
        )

    def test_parse_description_deduplicates_an_identical_line(self):
        description = "TestFoo: bar\nTestFoo: bar"
        self.assertEqual(
            auto.parse_description(description),
            {("Foo", "", ("bar",)): ["bar"]},
        )

    def test_apply_spec(self):
        self.assertEqual(
            auto.apply_spec(["dci-pipeline-check", "url", "-p", "pool"], "x=1"),
            ["dci-pipeline-check", "url", "-p", "pool+x=1"],
        )
        self.assertIsNone(auto.apply_spec(["dci-pipeline-check", "url"], "x=1"))
        self.assertIsNone(auto.apply_spec(["cmd", "-p"], "x=1"))

    def test_cleanup(self):
        self.assertEqual(auto.cleanup("foo; bar"), "foo bar")
        self.assertEqual(auto.cleanup("foo& bar"), "foo bar")

    def test_list_sections(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "auto.conf")
            with open(path, "w", encoding="utf-8") as fobj:
                fobj.write("[Lab]\ncmd = dci-pipeline-check @URL -p pool\n")
                fobj.write("[Workload]\ncmd = dci-queue schedule wrkld\n")
            self.assertEqual(
                auto.list_sections(auto.load_config(path)), ["Lab", "Workload"]
            )

    def test_list_sections_empty(self):
        self.assertEqual(
            auto.list_sections(auto.load_config("/nonexistent/auto.conf")), []
        )

    def test_main_list_sections(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "auto.conf")
            with open(path, "w", encoding="utf-8") as fobj:
                fobj.write("[Lab]\ncmd = dci-pipeline-check @URL -p pool\n")
            with mock.patch.object(auto, "CONFIG_PATH", path):
                with mock.patch("sys.stdout") as stdout:
                    self.assertEqual(
                        auto.main(["dci-auto-launch", "--list-sections"]), 0
                    )
            self.assertEqual(
                [call.args[0] for call in stdout.write.call_args_list],
                ["Lab", "\n"],
            )

    def test_main_list_sections_does_not_launch(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "auto.conf")
            with open(path, "w", encoding="utf-8") as fobj:
                fobj.write("[Lab]\ncmd = dci-pipeline-check @URL -p pool\n")
            with mock.patch.object(auto, "CONFIG_PATH", path):
                with mock.patch("sys.stdout"):
                    with mock.patch("subprocess.check_call") as check_call:
                        auto.main(["dci-auto-launch", "--list-sections"])
        check_call.assert_not_called()

    def test_main_requires_url(self):
        with mock.patch("sys.stderr"):
            with self.assertRaises(SystemExit) as exc:
                auto.main(["dci-auto-launch"])
        self.assertEqual(exc.exception.code, 2)

    def _run_main(self, config_text, description):
        with tempfile.TemporaryDirectory() as tmpdir:
            config = os.path.join(tmpdir, "auto.conf")
            with open(config, "w", encoding="utf-8") as fobj:
                fobj.write(config_text)
            desc = os.path.join(tmpdir, "description.txt")
            with open(desc, "w", encoding="utf-8") as fobj:
                fobj.write(description)
            with mock.patch.object(auto, "CONFIG_PATH", config):
                with mock.patch("sys.stderr") as stderr:
                    with mock.patch("subprocess.check_call") as check_call:
                        rc = auto.main(["dci-auto-launch", "http://url", desc])
        return rc, check_call, stderr

    def test_main_applies_the_specification_to_the_pool(self):
        rc, check_call, _ = self._run_main(
            "[Lab]\ncmd = dci-pipeline-check @URL -p pool\n",
            "TestLab+installed=true: ocp-vanilla",
        )
        self.assertEqual(rc, 0)
        check_call.assert_called_once_with(
            [
                "dci-pipeline-check",
                "http://url",
                "-p",
                "pool+installed=true",
                "ocp-vanilla",
            ],
            shell=False,
        )

    def test_main_launches_two_specifications_of_the_same_section(self):
        rc, check_call, _ = self._run_main(
            "[Lab]\ncmd = dci-pipeline-check @URL -p pool\n",
            "TestLab+installed=true: ocp-vanilla\n"
            "TestLab+installed=false: ocp-vanilla",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(check_call.call_count, 2)
        self.assertEqual(
            [call.args[0][3] for call in check_call.call_args_list],
            ["pool+installed=true", "pool+installed=false"],
        )

    def test_main_launches_two_argument_sets_of_the_same_section(self):
        rc, check_call, _ = self._run_main(
            "[Lab]\ncmd = dci-pipeline-check @URL -p pool\n",
            "TestLab: ocp-4.22-spoke-ztp-gitops\n" "TestLab: ocp-4.20-spoke-ztp-gitops",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(check_call.call_count, 2)
        self.assertEqual(
            [call.args[0][4] for call in check_call.call_args_list],
            ["ocp-4.22-spoke-ztp-gitops", "ocp-4.20-spoke-ztp-gitops"],
        )

    def test_main_warns_when_the_command_has_no_pool(self):
        rc, check_call, stderr = self._run_main(
            "[Workload]\ncmd = dci-queue schedule wrkld\n",
            "TestWorkload+installed=true: workload",
        )
        self.assertEqual(rc, 1)
        check_call.assert_not_called()
        message = "".join(call.args[0] for call in stderr.write.call_args_list)
        self.assertIn("no '-p <pool>' option", message)
        self.assertIn("TestWorkload+installed=true", message)


if __name__ == "__main__":
    unittest.main()

# test_auto.py ends here
