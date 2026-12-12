# -*- coding: utf-8 -*-
#
# Copyright (C) 2020-2025 Red Hat, Inc
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations

import argparse
import importlib
import inspect
import io
import json
import multiprocessing
import os
import pkgutil
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
import uuid
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

import dciqueue
from dciqueue import (
    assignment,
    attrs,
    lib,
    main,
    pool_spec,
    run_cmd,
    schedule_cmd,
    set_attr_cmd,
)


def set_attr_worker(top_dir, pool, resource, assignment):
    """Run a set-attr command from a child process."""
    return main.main(
        ["dci-queue", "-t", top_dir, "set-attr", pool, resource, assignment]
    )


class TestQueue(unittest.TestCase):
    def setUp(self):
        self.queue_dir = tempfile.mkdtemp()
        os.environ["DCI_QUEUE_DIR"] = self.queue_dir
        os.environ["DCI_QUEUE_LOG_LEVEL"] = "DEBUG"
        os.environ["DCI_QUEUE_CONSOLE_OUTPUT"] = "t"

    def tearDown(self):
        if self.queue_dir:
            shutil.rmtree(self.queue_dir)

    def test_completion_exposes_every_subcommand_flag(self):
        parser = argparse.ArgumentParser()
        subparsers = parser.add_subparsers()
        for _, name, _ in pkgutil.iter_modules(dciqueue.__path__):
            if name.endswith("_cmd"):
                importlib.import_module("dciqueue." + name).register_command(subparsers)

        completion = os.path.join(
            os.path.dirname(__file__), "dci-queue.bash_completion"
        )
        script = (
            'source "$1"; COMP_WORDS=(dci-queue "$2" -); '
            'COMP_CWORD=2; _dci_queue; printf "%s\\n" "${COMPREPLY[@]}"'
        )
        for verb, command_parser in subparsers.choices.items():
            with self.subTest(verb=verb):
                result = subprocess.run(
                    ["bash", "-c", script, "bash", completion, verb],
                    check=True,
                    capture_output=True,
                    text=True,
                )
                expected = {
                    flag
                    for action in command_parser._actions
                    for flag in action.option_strings
                }
                self.assertEqual(set(result.stdout.splitlines()), expected)

    def test_remove_pool_completion_after_no_uninstall(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "spokes"]), 0)
        completion = os.path.join(
            os.path.dirname(__file__), "dci-queue.bash_completion"
        )
        script = (
            'source "$1"; COMP_WORDS=(dci-queue remove-pool -n ""); '
            'COMP_CWORD=3; _dci_queue; printf "%s\\n" "${COMPREPLY[@]}"'
        )
        result = subprocess.run(
            ["bash", "-c", script, "bash", completion],
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.stdout.splitlines(), ["spokes"])

    def test_attribute_completion_includes_removed_resources(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "spokes"]), 0)
        for resource in ("sno1", "sno2"):
            self.assertEqual(
                main.main(["dci-queue", "add-resource", "spokes", resource]), 0
            )
            self.assertEqual(
                main.main(
                    ["dci-queue", "set-attr", "spokes", resource, "installed=false"]
                ),
                0,
            )

            self.assertEqual(
                main.main(
                    ["dci-queue", "remove-resource", "spokes", resource, "debugging"]
                ),
                0,
            )

        self.assertEqual(main.main(["dci-queue", "add-resource", "spokes", "sno3"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "set-attr", "spokes", "sno3", "installed=true"]),
            0,
        )

        completion = os.path.join(
            os.path.dirname(__file__), "dci-queue.bash_completion"
        )
        for verb in ("show-attr", "set-attr"):
            script = (
                'source "$1"; COMP_WORDS=(dci-queue "$2" spokes ""); '
                'COMP_CWORD=3; _dci_queue; printf "%s\\n" "${COMPREPLY[@]}"'
            )
            result = subprocess.run(
                ["bash", "-c", script, "bash", completion, verb],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.stdout.splitlines(), ["sno1", "sno2", "sno3"])

    def call(self, arg, stdout=None, stderr=None, *args, **kwargs):
        self.arg = arg
        if stdout:
            stdout.close()
        if stderr:
            stderr.close()
        return None

    def fork(self, arg, *args, **kwargs):
        self.arg = arg

    def dir_exists(self, directory, subdir):
        path = os.path.join(self.queue_dir, directory, subdir)
        self.assertTrue(os.path.exists(path) and os.path.isdir(path), path)

    def file_exists(self, directory, subdir, filename):
        path = os.path.join(self.queue_dir, directory, subdir, filename)
        self.assertTrue(os.path.exists(path) and os.path.isfile(path), path)

    def link_exists(self, directory, subdir, filename):
        path = os.path.join(self.queue_dir, directory, subdir, filename)
        self.assertTrue(os.path.exists(path) and os.path.islink(path), path)

    def doesnt_exist(self, directory, subdir, filename=None):
        if filename:
            path = os.path.join(self.queue_dir, directory, subdir, filename)
        else:
            path = os.path.join(self.queue_dir, directory, subdir)
        self.assertFalse(os.path.exists(path), path)

    @patch("dciqueue.main.get_umask", return_value=0o0077)
    def test_umask_0077(self, patched_get_umask):
        with patch("os.umask") as patched_umask:
            main.set_umask()
            patched_umask.assert_called_with(0o0027)

    @patch("dciqueue.main.get_umask", return_value=0o0002)
    def test_umask_0002(self, patched_get_umask):
        with patch("os.umask") as patched_umask:
            main.set_umask()
            patched_umask.assert_not_called()

    def test_add_pool(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        for key in lib.DIRS:
            self.dir_exists(key, "8nodes")

    def test_add_pool_refuses_a_name_with_a_requirement_separator(self):
        before = sorted(os.listdir(self.queue_dir))
        for name in ("sno+has_radio=true", "sno+"):
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                rc = main.main(["dci-queue", "add-pool", "-n", name])
            self.assertEqual(rc, 1)
            self.assertIn("'%s'" % name, stderr.getvalue())
            self.assertIn("'+'", stderr.getvalue())
            for key in lib.DIRS:
                self.doesnt_exist(key, name)
        # nothing was created anywhere in the store
        self.assertEqual(sorted(os.listdir(self.queue_dir)), before)

    @unittest.skipUnless(
        os.path.exists("/bin/bash"),
        "requires bash to run the scheduling tool",
    )
    def test_pool_specification_reaches_the_queue_byte_for_byte(self):
        tools = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"
        )
        tool = os.path.join(tools, "dci-pipeline-schedule")
        if not os.access(tool, os.X_OK):
            self.skipTest("dci-pipeline-schedule is not available")
        bindir = tempfile.mkdtemp(dir=self.queue_dir)
        argv_file = os.path.join(bindir, "argv.json")
        stub = os.path.join(bindir, "dci-queue")
        with open(stub, "w") as fd:
            fd.write(
                "#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "json.dump(sys.argv[1:], open(os.environ['ARGV_OUT'], 'w'))\n"
            )
        os.chmod(stub, 0o755)
        env = dict(os.environ)
        env["PATH"] = bindir + ":" + env["PATH"]
        env["ARGV_OUT"] = argv_file
        env.pop("DCI_QUEUE_RESOURCE", None)
        for spec in (
            "sno+has_radio=true",
            "sno+installed=true,ocp_series=4.18",
            "sno+installed=false",
            "sno+ptp=true",
        ):
            # primary pool: `-p <spec>` reaches the queue verbatim
            subprocess.run(
                [tool, "-p", spec, "dci-pipeline", "my-pipeline.yml"],
                env=env,
                cwd=bindir,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            with open(argv_file) as fd:
                argv = json.load(fd)
            self.assertEqual(argv[1], spec)
            # extra pool: `-p <queue> ... -p <spec>` becomes `-e <spec>`
            subprocess.run(
                [
                    tool,
                    "-p",
                    "sno",
                    "dci-pipeline",
                    "-p",
                    spec,
                    "my-pipeline.yml",
                ],
                env=env,
                cwd=bindir,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            with open(argv_file) as fd:
                argv = json.load(fd)
            self.assertEqual(argv[1:3], ["-e", spec])

    def test_remove_pool(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(main.main(["dci-queue", "remove-pool", "-n", "8nodes"]), 0)
        for key in lib.DIRS:
            self.doesnt_exist(key, "8nodes")

    def test_add_resource(self):
        def validate(key, exist):
            path = os.path.join(self.queue_dir, key, "8nodes", "cluster4")
            if exist:
                self.assertTrue(os.path.exists(path) or os.path.islink(path), path)
            else:
                self.assertFalse(os.path.exists(path) or os.path.islink(path), path)

        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        cmd = os.path.join(self.queue_dir, "queue", "8nodes", "1" + run_cmd.EXT)
        with open(cmd, "w") as fd:
            json.dump({"resource": "cluster4"}, fd)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        for key, exist in (("pool", True), ("available", False)):
            validate(key, exist)
        os.unlink(cmd)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        for key, exist in (("pool", True), ("available", True)):
            validate(key, exist)

    @patch.dict(os.environ, {"TMUX": ""})
    def test_linked_resources_soft_removal_and_independent_reservation(self):
        for pool in ("A", "B"):
            self.assertEqual(main.main(["dci-queue", "add-pool", "-n", pool]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "A", "a"]), 0)
        for child in ("a1", "a2", "a3"):
            self.assertEqual(
                main.main(["dci-queue", "add-resource", "B", child, "--parent", "A/a"]),
                0,
            )
            self.assertEqual(lib.get_parent(self.queue_dir, "B", child), ("A", "a"))
        self.assertEqual(
            main.main(["dci-queue", "remove-resource", "B", "a3", "reserved"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "remove-resource", "A", "a", "redeploy"]), 0
        )
        for child in ("a1", "a2"):
            reason = lib.read_reason(self.queue_dir, "B", child)
            self.assertEqual(reason["reason"], "redeploy")
            self.assertTrue(reason["removed_by_parent"])
            self.doesnt_exist("available", "B", child)
        self.assertEqual(
            lib.read_reason(self.queue_dir, "B", "a3")["reason"], "reserved"
        )
        self.assertEqual(main.main(["dci-queue", "add-resource", "A", "a"]), 0)
        for child in ("a1", "a2"):
            self.link_exists("pool", "B", child)
            self.link_exists("available", "B", child)
            self.doesnt_exist("reason", "B", child)
        self.doesnt_exist("pool", "B", "a3")
        self.assertEqual(main.main(["dci-queue", "add-resource", "B", "a3"]), 0)
        self.link_exists("available", "B", "a3")
        self.assertEqual(lib.get_parent(self.queue_dir, "B", "a3"), ("A", "a"))

    @patch.dict(os.environ, {"TMUX": ""})
    def test_force_parent_removes_independently_reserved_child(self):
        for pool in ("A", "B"):
            self.assertEqual(main.main(["dci-queue", "add-pool", "-n", pool]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "A", "a"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "B", "a1", "--parent", "A/a"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "remove-resource", "B", "a1", "reserved"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "remove-resource", "-f", "A", "a", "gone"]), 0
        )
        for directory in ("pool", "available", "reason"):
            self.doesnt_exist(directory, "B", "a1")
        self.assertEqual(main.main(["dci-queue", "add-resource", "A", "a"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "B", "a1"]), 0)
        self.assertIsNone(lib.get_parent(self.queue_dir, "B", "a1"))

    @patch.dict(os.environ, {"TMUX": ""})
    def test_force_child_clears_relationship(self):
        for pool in ("A", "B"):
            self.assertEqual(main.main(["dci-queue", "add-pool", "-n", pool]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "A", "a"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "B", "a1", "--parent", "A/a"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "remove-resource", "-f", "B", "a1", "gone"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "B", "a1", "--parent", "A/a"]), 0
        )
        self.assertEqual(lib.get_parent(self.queue_dir, "B", "a1"), ("A", "a"))
        self.assertEqual(
            main.main(["dci-queue", "remove-resource", "-f", "B", "a1", "gone"]), 0
        )
        self.assertEqual(main.main(["dci-queue", "add-resource", "B", "a1"]), 0)
        self.assertIsNone(lib.get_parent(self.queue_dir, "B", "a1"))
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "B", "a1", "--parent", "A/a"]), 1
        )

    def test_linked_resource_job_environment_and_parent_booking(self):
        for pool in ("A", "B"):
            self.assertEqual(main.main(["dci-queue", "add-pool", "-n", pool]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "A", "a"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "B", "a1", "--parent", "A/a"]), 0
        )
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main.main(["dci-queue", "list", "A"]), 0)
            self.assertEqual(main.main(["dci-queue", "list", "B"]), 0)
        self.assertIn("a <- B/a1", output.getvalue())
        self.assertIn("a1 -> A/a", output.getvalue())
        self.assertEqual(
            main.main(["dci-queue", "schedule", "A", "echo", "@RESOURCE"]), 0
        )
        self.assertEqual(main.main(["dci-queue", "run", "A"]), 0)
        self.link_exists("available", "B", "a1")
        command = (
            'test "$DCI_QUEUE_PARENT" = A -a "$DCI_QUEUE_PARENT_RES" = a '
            '-a "$DCI_QUEUE_PARENT1" = A -a "$DCI_QUEUE_PARENT_RES1" = a '
            '&& touch "$DCI_QUEUE_DIR/parent-env-ok"; echo @RESOURCE'
        )
        self.assertEqual(
            main.main(["dci-queue", "schedule", "B", "--", "bash", "-c", command]), 0
        )
        self.assertEqual(main.main(["dci-queue", "run", "B"]), 0)
        self.file_exists(".", ".", "parent-env-ok")

    @patch.dict(os.environ, {"TMUX": ""})
    def test_scheduled_parent_removal_cascades(self):
        for pool in ("A", "B"):
            self.assertEqual(main.main(["dci-queue", "add-pool", "-n", pool]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "A", "a"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "B", "a1", "--parent", "A/a"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "schedule", "-r", "A", "echo", "@RESOURCE"]), 0
        )
        self.assertEqual(main.main(["dci-queue", "run", "A"]), 0)
        self.assertEqual(
            lib.read_reason(self.queue_dir, "B", "a1")["reason"],
            schedule_cmd.DEFAULT_REMOVE_REASON,
        )
        self.assertEqual(main.main(["dci-queue", "add-resource", "A", "a"]), 0)
        self.link_exists("available", "B", "a1")
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "--force-remove-resource",
                    "A",
                    "echo",
                    "@RESOURCE",
                ]
            ),
            0,
        )
        self.assertEqual(main.main(["dci-queue", "run", "A"]), 0)
        for directory in ("pool", "available", "reason"):
            self.doesnt_exist(directory, "B", "a1")

    @patch.dict(os.environ, {"TMUX": ""})
    def test_parent_restoration_waits_for_running_child_booking(self):
        for pool in ("A", "B", "jobs"):
            self.assertEqual(main.main(["dci-queue", "add-pool", "-n", pool]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "A", "a"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "B", "a1", "--parent", "A/a"]), 0
        )
        self.assertEqual(run_cmd.book_resource(self.queue_dir, "B"), "a1")
        executing = os.path.join(self.queue_dir, "queue", "jobs", "1.exec")
        with open(executing, "w") as fd:
            json.dump({"booked": [["a1", "B"]]}, fd)
        self.assertEqual(
            main.main(["dci-queue", "remove-resource", "A", "a", "redeploy"]), 0
        )
        self.assertEqual(main.main(["dci-queue", "add-resource", "A", "a"]), 0)
        self.link_exists("pool", "B", "a1")
        self.doesnt_exist("available", "B", "a1")
        os.unlink(executing)
        run_cmd.free_resource("a1", self.queue_dir, "B")
        self.link_exists("available", "B", "a1")

    def test_linked_resource_requires_present_parent_for_booking(self):
        for pool in ("A", "B"):
            self.assertEqual(main.main(["dci-queue", "add-pool", "-n", pool]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "B", "a1", "--parent", "A/a"]), 1
        )
        self.assertEqual(main.main(["dci-queue", "add-resource", "A", "a"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "B", "a1", "--parent", "A/a"]), 0
        )
        os.unlink(lib.resource_path(self.queue_dir, "A", "a"))
        self.assertFalse(run_cmd.has_available_resource(self.queue_dir, "B"))
        self.assertIsNone(run_cmd.book_resource(self.queue_dir, "B"))

    def test_linked_extra_pool_resource_exposes_parent(self):
        for pool in ("A", "B", "jobs"):
            self.assertEqual(main.main(["dci-queue", "add-pool", "-n", pool]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "A", "a"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "B", "a1", "--parent", "A/a"]), 0
        )
        self.assertEqual(main.main(["dci-queue", "add-resource", "jobs", "j"]), 0)
        command = (
            'test -z "$DCI_QUEUE_PARENT" -a "$DCI_QUEUE_PARENT2" = A '
            '-a "$DCI_QUEUE_PARENT_RES2" = a '
            '&& touch "$DCI_QUEUE_DIR/extra-parent-ok"; echo @RESOURCE'
        )
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "-e",
                    "B",
                    "jobs",
                    "--",
                    "bash",
                    "-c",
                    command,
                ]
            ),
            0,
        )
        self.assertEqual(main.main(["dci-queue", "run", "jobs"]), 0)
        self.file_exists(".", ".", "extra-parent-ok")

    @patch.dict(os.environ, {"TMUX": ""})
    def test_add_resource_with_stray_file_in_queue_dir(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        # a stray file directly under queue/ must not break resource scans
        open(os.path.join(self.queue_dir, "queue", ".seq.lck"), "w").close()
        self.assertEqual(
            main.main(["dci-queue", "remove-resource", "8nodes", "cluster4", "test"]),
            0,
        )
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.link_exists("available", "8nodes", "cluster4")
        self.doesnt_exist("reason", "8nodes", "cluster4")

    def test_remove_resource(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        with self.assertRaises(SystemExit):
            main.main(["dci-queue", "remove-resource", "8nodes", "cluster4"])
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "remove-resource",
                    "8nodes",
                    "cluster4",
                    "reserved to debug blabla (fred)",
                ]
            ),
            0,
        )
        for key in ("pool", "available"):
            self.doesnt_exist(key, "8nodes", "cluster4")
        self.file_exists("reason", "8nodes", "cluster4")
        self.assertEqual(main.main(["dci-queue", "list", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.doesnt_exist("reason", "8nodes", "cluster4")

    def test_force_remove_resource(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        with self.assertRaises(SystemExit):
            main.main(["dci-queue", "remove-resource", "-f", "8nodes", "cluster4"])
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "remove-resource",
                    "-f",
                    "8nodes",
                    "cluster4",
                    "not needed",
                ]
            ),
            0,
        )
        for key in ("pool", "available", "reason"):
            self.doesnt_exist(key, "8nodes", "cluster4")

    def test_force_remove_blocked_resource(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "remove-resource",
                    "8nodes",
                    "cluster4",
                    "reserved to debug blabla (fred)",
                ]
            ),
            0,
        )
        for key in ("pool", "available"):
            self.doesnt_exist(key, "8nodes", "cluster4")
        self.file_exists("reason", "8nodes", "cluster4")
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "remove-resource",
                    "-f",
                    "8nodes",
                    "cluster4",
                    "not needed",
                ]
            ),
            0,
        )
        for key in ("pool", "available", "reason"):
            self.doesnt_exist(key, "8nodes", "cluster4")

    def test_remove_nonexistent_resource(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)

        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "remove-resource",
                    "8nodes",
                    "cluster_not_created",
                    "does not matter this",
                ]
            ),
            1,
        )
        for key in ("pool", "available", "reason"):
            self.doesnt_exist(key, "8nodes", "cluster_not_created")

    def test_force_remove_nonexistent_resource(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)

        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "remove-resource",
                    "-f",
                    "8nodes",
                    "cluster_not_created",
                    "does not matter this",
                ]
            ),
            0,
        )
        for key in ("pool", "available", "reason"):
            self.doesnt_exist(key, "8nodes", "cluster_not_created")

    def test_schedule(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(
                ["dci-queue", "schedule", "-p", "1", "8nodes", "echo", "@RESOURCE"]
            ),
            0,
        )
        self.assertEqual(
            main.main(["dci-queue", "schedule", "8nodes", "echo", "@RESOURCE"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "schedule", "8nodes", "ls", "/etc/@RESOURCE"]), 0
        )
        for seq in ("1", "2"):
            path = os.path.join(self.queue_dir, "queue", "8nodes", seq)
            self.assertTrue(os.path.exists(path) and os.path.isfile(path), path)
            data = json.load(open(path))
            self.assertIn("priority", data)
            self.assertEqual(data["priority"], 1 if seq == "1" else 0)
        self.doesnt_exist("queue", "8nodes", "3")

    def test_schedule_force(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "schedule", "-f", "8nodes", "echo", "@RESOURCE"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "schedule", "-f", "8nodes", "echo", "@RESOURCE"]), 0
        )
        for seq in ("1", "2"):
            self.file_exists("queue", "8nodes", seq)

    @patch.dict(os.environ, {"TMUX": ""})
    def test_schedule_remove(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "schedule", "-r", "8nodes", "echo", "@RESOURCE"]),
            0,
        )
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 0)
        self.doesnt_exist("pool", "8nodes", "cluster4")
        self.doesnt_exist("available", "8nodes", "cluster4")
        with open(os.path.join(self.queue_dir, "reason", "8nodes", "cluster4")) as fd:
            self.assertEqual(
                json.load(fd)["reason"], schedule_cmd.DEFAULT_REMOVE_REASON
            )

    def test_schedule_force_remove(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "--force-remove-resource",
                    "8nodes",
                    "echo",
                    "@RESOURCE",
                ]
            ),
            0,
        )
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 0)
        for key in ("pool", "available", "reason"):
            self.doesnt_exist(key, "8nodes", "cluster4")

    def test_remove_resource_requires_non_empty_reason(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "remove-resource", "8nodes", "cluster4", "  "]),
            1,
        )
        self.file_exists("pool", "8nodes", "cluster4")
        self.doesnt_exist("reason", "8nodes", "cluster4")

    def test_schedule_remove_modes_are_not_duplicates(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "-r",
                    "8nodes",
                    "echo",
                    "@RESOURCE",
                ]
            ),
            0,
        )
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "--force-remove-resource",
                    "8nodes",
                    "echo",
                    "@RESOURCE",
                ]
            ),
            0,
        )
        for seq in ("1", "2"):
            self.file_exists("queue", "8nodes", seq)

    def test_queued_remove_without_reason_remains_forceful(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "--force-remove-resource",
                    "8nodes",
                    "echo",
                    "@RESOURCE",
                ]
            ),
            0,
        )
        queuefile = os.path.join(self.queue_dir, "queue", "8nodes", "1")
        with open(queuefile) as fd:
            data = json.load(fd)
        del data["remove_reason"]
        with open(queuefile, "w") as fd:
            json.dump(data, fd)
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 0)
        self.doesnt_exist("reason", "8nodes", "cluster4")
        self.doesnt_exist("pool", "8nodes", "cluster4")

    @patch("dciqueue.run_cmd.remove_resource_cmd.remove_resource", return_value=1)
    def test_failed_scheduled_removal_does_not_run_command(self, remove_resource):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        marker = os.path.join(self.queue_dir, "ran")
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "-r",
                    "8nodes",
                    "--",
                    "bash",
                    "-c",
                    "touch %s; echo @RESOURCE" % marker,
                ]
            ),
            0,
        )
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 1)
        self.assertFalse(os.path.exists(marker))
        self.file_exists("available", "8nodes", "cluster4")

    def test_unschedule(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(main.main(["dci-queue", "unschedule", "8nodes", "1"]), 0)
        self.assertEqual(main.main(["dci-queue", "unschedule", "8nodes", "1"]), 0)
        self.doesnt_exist("queue", "8nodes", "1")

    def test_schedule_block(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "schedule", "-b", "8nodes", "false", "@RESOURCE"]),
            1,
        )

    def test_schedule_block_second_job(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "schedule", "8nodes", "echo", "@RESOURCE"]), 0
        )
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "schedule", "-b", "8nodes", "echo", "@RESOURCE"]),
            0,
        )

    def test_schedule_block_with_extra_pool(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "hub"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "spoke"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "hub", "hub1"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "spoke", "spoke1"]), 0)
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "-b",
                    "-e",
                    "spoke",
                    "hub",
                    "--",
                    "echo",
                    "@RESOURCE",
                ]
            ),
            0,
        )

    def test_run(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "schedule", "8nodes", "echo", "@RESOURCE"]), 0
        )
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "-p",
                    "2",
                    "8nodes",
                    "echo",
                    "@RESOURCE",
                    "first",
                ]
            ),
            0,
        )
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "-p",
                    "2",
                    "8nodes",
                    "echo",
                    "@RESOURCE",
                    "second",
                ]
            ),
            0,
        )
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 0)
        self.file_exists("queue", "8nodes", "1")
        self.doesnt_exist("queue", "8nodes", "2")
        self.file_exists("queue", "8nodes", "3")
        self.file_exists("available", "8nodes", "cluster4")
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 0)
        self.doesnt_exist("queue", "8nodes", "3")

    def test_run_available(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster5"]), 0
        )
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "8nodes",
                    "--",
                    "bash",
                    "-c",
                    "[ -e ${DCI_QUEUE_DIR}/available/8nodes/@RESOURCE ] && touch ${DCI_QUEUE_DIR}/@RESOURCE-available; sleep 10",
                ]
            ),
            0,
        )
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "8nodes",
                    "--",
                    "bash",
                    "-c",
                    "[ -e ${DCI_QUEUE_DIR}/available/8nodes/@RESOURCE ] && touch ${DCI_QUEUE_DIR}/@RESOURCE-available; sleep 10",
                ]
            ),
            0,
        )
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 0)
        self.doesnt_exist(".", ".", "cluster4-available")
        self.doesnt_exist(".", ".", "cluster5-available")

    def test_run_two(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster5"]), 0
        )
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "8nodes",
                    "--",
                    "bash",
                    "-c",
                    "[ -e ${DCI_QUEUE_DIR}/available/8nodes/@RESOURCE ] && touch ${DCI_QUEUE_DIR}/@RESOURCE-available",
                ]
            ),
            0,
        )
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "8nodes",
                    "--",
                    "bash",
                    "-c",
                    "sleep 10; [ -e ${DCI_QUEUE_DIR}/available/8nodes/@RESOURCE ] && touch ${DCI_QUEUE_DIR}/@RESOURCE-available",
                ]
            ),
            0,
        )
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 0)
        self.doesnt_exist(".", ".", "cluster4-available")
        self.doesnt_exist(".", ".", "cluster5-available")

    def test_run_multiple(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "hub"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "hub", "hub1"]), 0)
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "-e",
                    "spoke",
                    "hub",
                    "echo",
                    "@RESOURCE",
                ]
            ),
            1,
        )
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "spoke"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "spoke", "spoke1"]), 0)
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "-e",
                    "spoke",
                    "hub",
                    "--",
                    "bash",
                    "-c",
                    "[ '@RESOURCE' = 'hub1' "
                    "-a \"$DCI_QUEUE\" = 'hub' "
                    "-a \"$DCI_QUEUE1\" = 'hub' "
                    "-a \"$DCI_QUEUE2\" = 'spoke' "
                    "-a \"$DCI_QUEUE_RES\" = 'hub1' "
                    "-a \"$DCI_QUEUE_RES1\" = 'hub1' "
                    "-a \"$DCI_QUEUE_RES2\" = 'spoke1' ] "
                    "&& touch ${DCI_QUEUE_DIR}/test_run_multiple",
                ]
            ),
            0,
        )
        self.file_exists("queue", "hub", "1")
        self.assertEqual(main.main(["dci-queue", "run", "hub"]), 0)
        self.doesnt_exist("queue", "hub", "1")
        self.file_exists("available", "hub", "hub1")
        self.file_exists("available", "spoke", "spoke1")
        self.file_exists(".", ".", "test_run_multiple")

    def test_env_vars(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "8nodes",
                    "--",
                    "bash",
                    "-c",
                    'test "$DCI_QUEUE_JOBID" = "8nodes.1" -a "$DCI_QUEUE" = "8nodes" -a "$DCI_QUEUE_ID" = "1" || exit 1; echo @RESOURCE',
                ]
            ),
            0,
        )
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 0)
        self.assertEqual(run_cmd.RET_CODE[1], 0)

    def test_run_unschedule(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "8nodes",
                    "--",
                    "bash",
                    "-c",
                    "sleep 3000; echo @RESOURCE",
                ]
            ),
            0,
        )
        os.system("dci-queue run 8nodes &")
        time.sleep(5)
        self.doesnt_exist("available", "8nodes", "cluster4")
        self.file_exists("queue", "8nodes", "1" + run_cmd.EXT)
        self.assertEqual(main.main(["dci-queue", "unschedule", "8nodes", "1"]), 0)
        time.sleep(5)
        self.file_exists("available", "8nodes", "cluster4")
        self.doesnt_exist("queue", "8nodes", "1" + run_cmd.EXT)

    def test_run_invalid_command(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(
                ["dci-queue", "schedule", "8nodes", "no-such-command", "@RESOURCE"]
            ),
            0,
        )
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 0)
        self.doesnt_exist("queue", "8nodes", "1" + run_cmd.EXT)
        self.file_exists("available", "8nodes", "cluster4")

    def test_run_no_resource(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "schedule", "8nodes", "echo", "@RESOURCE"]), 0
        )
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 0)
        self.file_exists("queue", "8nodes", "1")

    def test_list(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)

        with io.StringIO() as buf, redirect_stdout(buf):
            rc = main.main(["dci-queue", "list"])
            output = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("8nodes", output)

        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "schedule", "8nodes", "echo", "@RESOURCE"]), 0
        )
        self.assertEqual(main.main(["dci-queue", "list", "8nodes"]), 0)
        self.assertEqual(main.main(["dci-queue", "remove-pool", "-n", "8nodes"]), 0)

        with io.StringIO() as buf, redirect_stdout(buf):
            rc = main.main(["dci-queue", "list"])
            output = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("No pool was found", output)

    def test_list_extra_pools(self):
        # Prepare two pools and resources
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "poolA"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "poolB"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "poolA", "resA"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "poolB", "resB"]), 0)

        # Schedule a command on poolA with an extra poolB
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "-e",
                    "poolB",
                    "poolA",
                    "--",
                    "bash",
                    "-c",
                    "echo @RESOURCE; sleep 10",
                ]
            ),
            0,
        )

        # Run the command in background
        if os.fork() == 0:
            self.assertEqual(main.main(["dci-queue", "run", "poolA"]), 0)
            self.queue_dir = None  # Prevent cleanup in child process
            return

        # wait 1 second to ensure the command has started
        time.sleep(1)

        # Capture and verify list output includes the extra pool
        with io.StringIO() as buf, redirect_stdout(buf):
            rc = main.main(["dci-queue", "list", "poolA"])
            output = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertIn("[resA,resB]", output)

    def test_list_json_pool(self):
        self.add_pool_with_resources("sno", "server05-sno", "server06-sno")
        self.declare("sno", "server05-sno", "installed=true", "ocp_version='4.18.6'")
        rc, output, _ = self.run_queue("list", "sno", "--json")
        self.assertEqual(rc, 0)
        report = json.loads(output)
        self.assertEqual(set(report), {"pool", "resources", "available"})
        self.assertEqual(report["pool"], "sno")
        self.assertIs(report["resources"]["server05-sno"]["installed"], True)
        version = report["resources"]["server05-sno"]["ocp_version"]
        self.assertIsInstance(version, str)
        self.assertEqual(version, "4.18.6")
        self.assertEqual(report["resources"]["server06-sno"], {})
        self.assertEqual(report["available"], ["server05-sno", "server06-sno"])

    def test_list_human_unchanged_with_values(self):
        self.add_pool_with_resources("sno", "server05-sno", "server06-sno")
        self.declare("sno", "server05-sno", "installed=true")
        self.assertEqual(self.stored_attrs("sno", "server05-sno"), {"installed": True})
        rc, before, _ = self.run_queue("list", "sno")
        self.assertEqual(rc, 0)
        self.assertNotIn("installed", before)
        shutil.rmtree(os.path.join(self.queue_dir, "attr", "sno"))
        rc, after, _ = self.run_queue("list", "sno")
        self.assertEqual(rc, 0)
        self.assertEqual(before, after)

    def test_list_json_attribute_free_pool(self):
        self.add_pool_with_resources("sno", "server05-sno", "server06-sno")
        rc, output, stderr = self.run_queue("list", "sno", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(stderr, "")
        report = json.loads(output)
        self.assertEqual(report["resources"], {"server05-sno": {}, "server06-sno": {}})

    def test_list_json_single_resource(self):
        self.add_pool_with_resources("sno", "server05-sno", "server06-sno")
        self.declare("sno", "server05-sno", "has_radio=true")
        rc, output, _ = self.run_queue("list", "sno", "server05-sno", "--json")
        self.assertEqual(rc, 0)
        report = json.loads(output)
        self.assertEqual(set(report), {"pool", "resource", "attributes"})
        self.assertEqual(report["pool"], "sno")
        self.assertEqual(report["resource"], "server05-sno")
        self.assertIs(report["attributes"]["has_radio"], True)

    @unittest.skipUnless(shutil.which("jq"), "requires jq")
    def test_list_json_feeds_jq(self):
        self.add_pool_with_resources("sno", "server05-sno", "server06-sno")
        self.declare("sno", "server05-sno", "installed=true")
        self.declare("sno", "server06-sno", "installed=false")
        _, output, _ = self.run_queue("list", "sno", "--json")
        completed = subprocess.run(
            [
                "jq",
                "-r",
                ".resources | to_entries[] | select(.value.installed == true) | .key",
            ],
            input=output,
            check=True,
            universal_newlines=True,
            stdout=subprocess.PIPE,
        )
        self.assertEqual(completed.stdout.split(), ["server05-sno"])

    def test_list_json_is_read_only(self):
        self.add_pool_with_resources("sno", "server05-sno", "server06-sno")
        self.declare("sno", "server05-sno", "installed=true")
        before = self.tree_snapshot()
        self.assertFalse(
            os.path.exists(attrs.attr_path(self.queue_dir, "sno", "server06-sno"))
        )
        rc, _, _ = self.run_queue("list", "sno", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(self.tree_snapshot(), before)
        self.assertFalse(
            os.path.exists(attrs.attr_path(self.queue_dir, "sno", "server06-sno"))
        )

    def test_list_json_empty_pool(self):
        self.add_pool_with_resources("sno")
        rc, output, _ = self.run_queue("list", "sno", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(
            json.loads(output), {"pool": "sno", "resources": {}, "available": []}
        )

    def test_list_json_missing_pool(self):
        self.add_pool_with_resources("sno", "server05-sno")
        rc, output, stderr = self.run_queue("list", "unknown", "--json")
        self.assertEqual(rc, 1)
        self.assertEqual(output, "")
        self.assertNotEqual(stderr, "")

    def test_list_json_without_pool(self):
        self.add_pool_with_resources("8nodes")
        rc, output, _ = self.run_queue("list", "--json")
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(output), {"pools": ["8nodes"]})

    def test_log_level(self):
        self.assertEqual(
            main.main(["dci-queue", "-l", "CRITICAL", "add-pool", "-n", "8nodes"]), 0
        )
        with self.assertRaises(SystemExit):
            main.main(["dci-queue", "-l", "TOTO", "add-pool", "-n", "8nodes"])

    def test_log(self):
        self.assertEqual(main.main(["dci-queue", "log", "8nodes", "1"]), 1)
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster5"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "schedule", "8nodes", "echo", "@RESOURCE"]), 0
        )
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 0)
        saved = os.execlp
        os.execlp = self.fork
        main.main(["dci-queue", "log", "-f", "8nodes", "1"])
        self.assertEqual(self.arg, "tail")
        main.main(["dci-queue", "log", "-n", "+1", "8nodes", "1"])
        self.assertEqual(self.arg, "tail")
        main.main(["dci-queue", "log", "8nodes", "1"])
        self.assertEqual(self.arg, "less")
        os.execlp = saved

    @patch("dciqueue.log_cmd.time.sleep", side_effect=KeyboardInterrupt)
    def test_log_interrupt_while_waiting(self, _sleep):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "schedule", "8nodes", "echo", "@RESOURCE"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "log", "-f", "8nodes", "1"]),
            130,
        )

    def test_search(self):
        self.assertEqual(main.main(["dci-queue", "log", "8nodes", "1"]), 1)
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "schedule", "8nodes", "echo", "@RESOURCE"]), 0
        )
        self.assertEqual(
            main.main(["dci-queue", "search", "8nodes", "echo", "@RESOURCE"]), 0
        )

    def test_searchdir(self):
        self.assertEqual(main.main(["dci-queue", "log", "8nodes", "1"]), 1)
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        os.chdir("/tmp")
        self.assertEqual(
            main.main(["dci-queue", "schedule", "8nodes", "echo", "@RESOURCE"]), 0
        )
        self.assertEqual(main.main(["dci-queue", "searchdir", "8nodes", "/tmp"]), 0)

    def test_dci_job_via_pipeline(self):
        job_id = uuid.uuid4()
        job_name = "test-dci-pipeline-job"
        job_ids = "%s:%s\n" % (job_name, job_id)
        res = "res"
        with open(os.path.join(self.queue_dir, res), "w") as f:
            f.write("dcipipeline.main - Scheduled DCI job %s\n" % job_id)
            f.write(
                "2024-02-28 12:34:58 - dcipipeline.main - INFO - running jobdef: %s with inventory"
                "/var/lib/dci/inventories/clusterX"
                "private_data_dir=/var/lib/dci-pipeline/%s/%s "
                "env={'ANSIBLE_CALLBACK_PLUGINS': '/usr/share/dci/callback',"
                "'JUNIT_TEST_CASE_PREFIX': 'test_', 'JUNIT_TASK_CLASS': 'yes',"
                "'JUNIT_OUTPUT_DIR': '/tmp/dci-pipeline-tmpdirX'}"
                % (job_name, job_name, job_id)
            )
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "8nodes", res]), 0)
        main.main(
            [
                "dci-queue",
                "schedule",
                "8nodes",
                "cat",
                os.path.join(self.queue_dir, "@RESOURCE"),
            ]
        )
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 0)
        with io.StringIO() as buf, redirect_stdout(buf):
            rc = main.main(["dci-queue", "dci-job", "8nodes", "1"])
            output = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertEqual(output, job_ids)

    def test_dci_job_via_check_change(self):
        job_id = uuid.uuid4()
        job_name = "test-dci-check-change-job"
        job_ids = "%s:%s\n" % (job_name, job_id)
        res = "res"
        with open(os.path.join(self.queue_dir, res), "w") as f:
            f.write(
                'changed: [jumphost] => {"changed": true, "job": {"name": "%s","id": "%s"}}\n'
                % (job_name, job_id)
            )
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "8nodes", res]), 0)
        main.main(
            [
                "dci-queue",
                "schedule",
                "8nodes",
                "cat",
                os.path.join(self.queue_dir, "@RESOURCE"),
            ]
        )
        self.assertEqual(main.main(["dci-queue", "run", "8nodes"]), 0)
        with io.StringIO() as buf, redirect_stdout(buf):
            rc = main.main(["dci-queue", "dci-job", "8nodes", "1"])
            output = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertEqual(output, job_ids)

    def test_add_crontab(self):
        crontab_file = os.path.join(self.queue_dir, "crontab")
        with open(crontab_file, "w"):
            pass
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-crontab", "8nodes", crontab_file]), 0
        )
        with open(crontab_file, "r") as f:
            contab_content = f.read()
            self.assertNotEqual(contab_content, "")
        self.assertEqual(
            main.main(["dci-queue", "remove-crontab", "8nodes", crontab_file]), 0
        )
        with open(crontab_file, "r") as f:
            contab_content = f.read()
            self.assertEqual(contab_content, "\n")

    def test_clean(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "8nodes", "res"]), 0)
        os.unlink(os.path.join(self.queue_dir, "available", "8nodes", "res"))
        self.doesnt_exist("available", "8nodes", "res")
        execfile = os.path.join(self.queue_dir, "queue", "8nodes", "1234" + run_cmd.EXT)
        with open(execfile, "w") as fd:
            json.dump({"resource": "res", "pid": 123456}, fd)
        self.assertEqual(main.main(["dci-queue", "clean", "8nodes"]), 0)
        self.doesnt_exist("queue", "8nodes", "1234" + run_cmd.EXT)
        self.file_exists("available", "8nodes", "res")

    def test_partial_resource_booking_bug(self):
        """Test that demonstrates the bug where jobs launch with partial resource booking.

        This test shows the critical bug: when a job requires multiple resources and one
        extra pool resource is not available, the job still launches with only the primary
        resource booked, leading to inconsistent state.
        """
        # Setup: Create two pools with different resource availability
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "primary"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "extra"]), 0)

        # Add resources: primary pool has resources, extra pool has NO resources
        self.assertEqual(main.main(["dci-queue", "add-resource", "primary", "res1"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "primary", "res2"]), 0)
        # Intentionally NOT adding resources to extra pool to simulate unavailable resources

        # Create a test script that will detect if it runs with partial resources
        test_script = os.path.join(self.queue_dir, "test_partial_booking.sh")
        script_content = """\
#!/bin/bash
# This script detects if it runs with partial resource booking
echo "=== RESOURCE BOOKING TEST ==="
echo "Primary resource: $DCI_QUEUE_RES"
echo "Primary pool: $DCI_QUEUE"
echo "Extra resource 1: $DCI_QUEUE_RES1"
echo "Extra pool 1: $DCI_QUEUE1"
echo "Extra resource 2: $DCI_QUEUE_RES2"
echo "Extra pool 2: $DCI_QUEUE2"

# Check if we have the expected number of resources
resource_count=0
if [ -n "$DCI_QUEUE_RES" ]; then
    resource_count=$((resource_count + 1))
fi
if [ -n "$DCI_QUEUE_RES1" ]; then
    resource_count=$((resource_count + 1))
fi
if [ -n "$DCI_QUEUE_RES2" ]; then
    resource_count=$((resource_count + 1))
fi

echo "Total resources booked: $resource_count"

# Check if we have resources from different pools (the real test)
# We should have primary pool resource AND extra pool resource
has_primary=false
has_extra=false

if [ "$DCI_QUEUE" = "primary" ] && [ -n "$DCI_QUEUE_RES" ]; then
    has_primary=true
fi

# Check if we have extra pool resources
if [ "$DCI_QUEUE1" = "extra" ] && [ -n "$DCI_QUEUE_RES1" ]; then
    has_extra=true
fi
if [ "$DCI_QUEUE2" = "extra" ] && [ -n "$DCI_QUEUE_RES2" ]; then
    has_extra=true
fi

echo "Has primary pool resource: $has_primary"
echo "Has extra pool resource: $has_extra"

# The bug: job should NOT run if extra resources are not available
# But currently it DOES run with only primary resource
if [ "$has_extra" = "false" ]; then
    echo "BUG DETECTED: Job launched without extra pool resource!"
    echo "Expected both primary and extra pool resources, but only got primary"
    echo "This demonstrates the partial resource booking bug!"
    exit 1
else
    echo "SUCCESS: All required resources were booked from both pools"
    exit 0
fi
"""
        with open(test_script, "w") as f:
            f.write(script_content)
        os.chmod(test_script, 0o755)

        # Schedule a job that requires both primary and extra resources
        # This should fail to book extra resources and NOT launch the job
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "-e",
                    "extra",  # Requires extra pool resource
                    "primary",
                    "bash",
                    test_script,
                    "@RESOURCE",  # Add @RESOURCE placeholder
                ]
            ),
            0,
        )

        # Verify the job is queued
        self.file_exists("queue", "primary", "1")

        # Run the job - with the fix, this should NOT launch the job
        result = main.main(["dci-queue", "run", "primary"])

        print(f"Run result: {result}")

        # Check if the job was consumed from queue
        job_was_consumed = not os.path.exists(
            os.path.join(self.queue_dir, "queue", "primary", "1")
        )
        print(f"Job was consumed from queue: {job_was_consumed}")

        # With the fix: job should NOT have run at all because extra resources are not available
        self.assertFalse(
            job_was_consumed,
            "FIXED: Job should NOT have been consumed from queue when extra resources are not available!",
        )

        # The job should still be in the queue waiting for resources
        self.file_exists("queue", "primary", "1")

        # The primary resource should still be available (not booked)
        self.file_exists("available", "primary", "res1")
        self.file_exists("available", "primary", "res2")

        # No log file should exist since the job didn't run
        log_file = os.path.join(self.queue_dir, "log", "primary", "1")
        self.assertFalse(
            os.path.exists(log_file), "No log file should exist since job didn't run"
        )

    def show_attr(self, pool, resource):
        with io.StringIO() as buf, redirect_stdout(buf):
            rc = main.main(["dci-queue", "show-attr", pool, resource])
            return rc, buf.getvalue()

    def stored_attrs(self, pool, resource):
        path = attrs.attr_path(self.queue_dir, pool, resource)
        with open(path) as fd:
            return json.load(fd)

    def add_pool_with_resources(self, pool, *resources):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", pool]), 0)
        for resource in resources:
            self.assertEqual(
                main.main(["dci-queue", "add-resource", pool, resource]), 0
            )

    def set_attr(self, *arguments):
        with io.StringIO() as buf, redirect_stdout(buf):
            rc = main.main(["dci-queue", "set-attr"] + [str(arg) for arg in arguments])
            return rc, buf.getvalue()

    def set_attr_result(self, *arguments, stdin=None):
        """Run set-attr and return the exit code, stdout and stderr.

        ``stdin`` feeds an ``@-`` assignment argument when given.
        """
        stdout = io.StringIO()
        stderr = io.StringIO()
        argv = ["dci-queue", "set-attr"] + [str(arg) for arg in arguments]
        with redirect_stdout(stdout), redirect_stderr(stderr):
            if stdin is None:
                rc = main.main(argv)
            else:
                with patch("sys.stdin", io.StringIO(stdin)):
                    rc = main.main(argv)
        return rc, stdout.getvalue(), stderr.getvalue()

    def assert_refused(self, *arguments, message, stdin=None):
        """Assert that set-attr fails with the exact refusal line.

        A dynamically suffixed message (a parser or OS error detail) is
        matched by prefix so that the fixed part is still asserted
        verbatim.
        """
        rc, output, stderr = self.set_attr_result(*arguments, stdin=stdin)
        self.assertEqual(rc, 1)
        self.assertEqual(output, "")
        lines = stderr.splitlines()
        self.assertTrue(
            any(line == message or line.startswith(message) for line in lines),
            "%r not found in %r" % (message, lines),
        )
        return stderr

    def available_snapshot(self, pool):
        path = os.path.join(self.queue_dir, "available", pool)
        snapshot = {}
        for name in os.listdir(path):
            with open(os.path.join(path, name), "rb") as fd:
                snapshot[name] = fd.read()
        return snapshot

    def attr_snapshot(self, pool):
        """Return the byte content of every store file of a pool."""
        path = os.path.join(self.queue_dir, "attr", pool)
        if not os.path.isdir(path):
            return None
        snapshot = {}
        for name in sorted(os.listdir(path)):
            with open(os.path.join(path, name), "rb") as fd:
                snapshot[name] = fd.read()
        return snapshot

    def declare(self, pool, resource, *assignments):
        rc, output = self.set_attr(pool, resource, *assignments)
        self.assertEqual(rc, 0, output)

    def run_queue(self, *argv):
        """Run a dci-queue command and capture both output streams."""
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            rc = main.main(["dci-queue"] + list(argv))
        return rc, stdout.getvalue(), stderr.getvalue()

    def schedule(self, *arguments):
        """Run dci-queue schedule and return its exit code.

        The ``--`` separator is inserted before the command, since the
        command may carry arguments such as ``-c`` that the top-level
        parser would otherwise take for its own options.
        """
        argv = [str(argument) for argument in arguments]
        for marker in ("bash", "echo"):
            if marker in argv:
                argv.insert(argv.index(marker), "--")
                break
        return main.main(["dci-queue", "schedule"] + argv)

    def run_pool(self, pool):
        """Run dci-queue run for a pool and return its exit code."""
        return main.main(["dci-queue", "run", pool])

    def queued_indices(self, pool):
        """Return the numbered job files currently queued in a pool."""
        path = os.path.join(self.queue_dir, "queue", pool)
        return sorted(
            name for name in os.listdir(path) if name not in (".seq", ".seq.lck")
        )

    def tree_snapshot(self):
        """Return the whole store content, symlinks included as their target."""
        snapshot = {}
        for root, _, names in os.walk(self.queue_dir):
            for name in names:
                path = os.path.join(root, name)
                if os.path.islink(path):
                    snapshot[path] = os.readlink(path)
                else:
                    with open(path, "rb") as fd:
                        snapshot[path] = fd.read()
        return snapshot

    def set_attr_rc(self, pool, resource, *assignments):
        """Run a set-attr command and return its exit status."""
        rc, _, _ = self.run_queue("set-attr", pool, resource, *assignments)
        return rc

    def assert_stderr_line(self, stderr, message):
        """Assert a diagnostic line appears verbatim on stderr."""
        lines = [line for line in stderr.splitlines() if line == message]
        self.assertTrue(lines, "missing %r in %r" % (message, stderr))

    def test_add_pool_creates_attr_store(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        self.dir_exists("attr", "sno")
        self.assertEqual(main.main(["dci-queue", "remove-pool", "-n", "sno"]), 0)
        self.doesnt_exist("attr", "sno")

    def test_pool_without_attr_store_keeps_working(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "8nodes", "cluster4"]), 0
        )
        # simulate a pool created before the attribute store existed
        shutil.rmtree(os.path.join(self.queue_dir, "attr"))
        self.assertEqual(main.main(["dci-queue", "list", "8nodes"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "schedule", "8nodes", "echo", "@RESOURCE"]), 0
        )
        rc, output = self.show_attr("8nodes", "cluster4")
        self.assertEqual(rc, 0)
        self.assertEqual(
            output, "No declared values on the 8nodes/cluster4 resource.\n"
        )

    def test_set_attr_then_show_attr(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "sno", "server05-sno"]), 0
        )
        self.assertEqual(
            main.main(
                ["dci-queue", "set-attr", "sno", "server05-sno", "has_radio=true"]
            ),
            0,
        )
        rc, output = self.show_attr("sno", "server05-sno")
        self.assertEqual(rc, 0)
        self.assertEqual(output, "has_radio = true\n")
        self.assertIs(self.stored_attrs("sno", "server05-sno")["has_radio"], True)

    def test_set_attr_merges_with_existing_values(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        for assignment_value in (
            "has_radio=true",
            "ptp=true",
            "fec=false",
            "version=4.18.6",
        ):
            self.assertEqual(
                main.main(
                    ["dci-queue", "set-attr", "sno", "server05-sno", assignment_value]
                ),
                0,
            )
        self.assertEqual(
            self.stored_attrs("sno", "server05-sno"),
            {
                "has_radio": True,
                "ptp": True,
                "fec": False,
                "version": "4.18.6",
            },
        )
        rc, output = self.show_attr("sno", "server05-sno")
        self.assertEqual(rc, 0)
        self.assertEqual(
            output,
            "fec       = false\nhas_radio = true\nptp       = true\n"
            'version   = "4.18.6"\n',
        )

    def test_set_attr_types(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "set-attr",
                    "sno",
                    "server05-sno",
                    "version=4.18.6",
                    "cpu=4.18",
                    "build=0012",
                ]
            ),
            0,
        )
        stored = self.stored_attrs("sno", "server05-sno")
        self.assertIsInstance(stored["version"], str)
        self.assertIsInstance(stored["cpu"], float)
        self.assertIsInstance(stored["build"], int)
        self.assertNotIsInstance(stored["build"], bool)
        self.assertEqual(stored, {"version": "4.18.6", "cpu": 4.18, "build": 12})

    def test_set_attr_quoted_value_stays_text(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        self.assertEqual(
            main.main(
                ["dci-queue", "set-attr", "sno", "server05-sno", "build_id='0012'"]
            ),
            0,
        )
        stored = self.stored_attrs("sno", "server05-sno")
        self.assertEqual(stored, {"build_id": "0012"})
        rc, output = self.show_attr("sno", "server05-sno")
        self.assertEqual(rc, 0)
        self.assertEqual(output, 'build_id = "0012"\n')

    def test_show_attr_without_store(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "sno", "server05-sno"]), 0
        )
        rc, output = self.show_attr("sno", "server05-sno")
        self.assertEqual(rc, 0)
        self.assertEqual(
            output, "No declared values on the sno/server05-sno resource.\n"
        )
        self.doesnt_exist("attr", "sno", "server05-sno")

    def test_show_attr_with_invalid_store(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        path = attrs.attr_path(self.queue_dir, "sno", "server05-sno")
        with open(path, "w") as fd:
            fd.write("not json at all")
        rc, output = self.show_attr("sno", "server05-sno")
        self.assertEqual(rc, 0)
        self.assertEqual(
            output, "No declared values on the sno/server05-sno resource.\n"
        )
        with open(path, "w") as fd:
            json.dump(["has_radio"], fd)
        rc, output = self.show_attr("sno", "server05-sno")
        self.assertEqual(rc, 0)
        self.assertEqual(
            output, "No declared values on the sno/server05-sno resource.\n"
        )

    def test_set_attr_concurrent_updates_are_merged(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        assignments = [(key, "%s=true" % key) for key in ("has_radio", "ptp", "fec")]
        processes = [
            multiprocessing.Process(
                target=set_attr_worker,
                args=(self.queue_dir, "sno", "server05-sno", assignment),
            )
            for _, assignment in assignments
        ]
        for process in processes:
            process.start()
        for process in processes:
            process.join()
            self.assertEqual(process.exitcode, 0)
        self.assertEqual(
            self.stored_attrs("sno", "server05-sno"),
            {key: True for key, _ in assignments},
        )

    def test_set_attr_rejects_invalid_assignments(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        for assignment_value in (
            "has_radio",
            "=true",
            "has_radio=",
            "ptp=inf",
            "fec=nan",
        ):
            self.assertEqual(
                main.main(
                    ["dci-queue", "set-attr", "sno", "server05-sno", assignment_value]
                ),
                1,
                assignment_value,
            )
            self.doesnt_exist("attr", "sno", "server05-sno")
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "set-attr",
                    "sno",
                    "server05-sno",
                    "has_radio=true",
                    "ptp=",
                ]
            ),
            1,
        )
        self.doesnt_exist("attr", "sno", "server05-sno")

    def test_set_attr_unset_removes_declared_key(self):
        self.add_pool_with_resources("sno", "sno1")
        _, output = self.set_attr("sno", "sno1", "has_radio=true", "ptp=true")
        self.assertEqual(output, "dci-queue set-attr sno sno1 --clear\n")
        rc, output = self.set_attr("sno", "sno1", "--unset", "ptp")
        self.assertEqual(rc, 0)
        self.assertEqual(self.stored_attrs("sno", "sno1"), {"has_radio": True})
        self.assertEqual(
            output,
            "dci-queue set-attr sno sno1 --clear "
            '\'{"has_radio": true, "ptp": true}\'\n',
        )

    def test_set_attr_unset_of_absent_key_is_a_no_op(self):
        self.add_pool_with_resources("sno", "sno1")
        self.assertEqual(self.set_attr("sno", "sno1", "has_radio=true")[0], 0)
        rc, output = self.set_attr("sno", "sno1", "--unset", "ptp")
        self.assertEqual(rc, 0)
        self.assertEqual(output, "")
        self.assertEqual(self.stored_attrs("sno", "sno1"), {"has_radio": True})

    def test_set_attr_clear_replaces_the_store(self):
        self.add_pool_with_resources("sno", "sno1")
        self.assertEqual(
            self.set_attr("sno", "sno1", "has_radio=true", "ptp=true")[0], 0
        )
        rc, output = self.set_attr("sno", "sno1", "--clear", "ptp=false")
        self.assertEqual(rc, 0)
        self.assertEqual(self.stored_attrs("sno", "sno1"), {"ptp": False})
        self.assertEqual(
            output,
            "dci-queue set-attr sno sno1 --clear "
            '\'{"has_radio": true, "ptp": true}\'\n',
        )

    def test_set_attr_refuses_clear_with_unset(self):
        self.add_pool_with_resources("sno", "sno1")
        self.assert_refused(
            "sno",
            "sno1",
            "--clear",
            "--unset",
            "ptp",
            message="--clear cannot be used with --unset",
        )
        self.doesnt_exist("attr", "sno", "sno1")

    def test_set_attr_restore_line_round_trip(self):
        self.add_pool_with_resources("sno", "sno1")
        self.assertEqual(
            self.set_attr("sno", "sno1", "build_id='0012'", "cpu=4.18")[0], 0
        )
        previous = {"build_id": "0012", "cpu": 4.18}
        self.assertEqual(self.stored_attrs("sno", "sno1"), previous)
        rc, output = self.set_attr("sno", "sno1", "--clear", "installed=false")
        self.assertEqual(rc, 0)
        self.assertEqual(self.stored_attrs("sno", "sno1"), {"installed": False})
        line = output.strip()
        self.assertTrue(line.startswith("dci-queue set-attr sno sno1 --clear "))
        rc = main.main(shlex.split(line))
        self.assertEqual(rc, 0)
        self.assertEqual(self.stored_attrs("sno", "sno1"), previous)
        self.assertIsInstance(self.stored_attrs("sno", "sno1")["build_id"], str)
        rc, output = self.show_attr("sno", "sno1")
        self.assertEqual(rc, 0)
        self.assertEqual(output, 'build_id = "0012"\ncpu      = 4.18\n')

    def test_set_attr_refuses_text_with_a_single_quote(self):
        self.add_pool_with_resources("sno", "sno1")
        stderr = self.assert_refused(
            "sno", "sno1", "name=it's", message="Invalid attribute specification"
        )
        self.assertIn("attribute 'name' has an invalid value", stderr)
        self.assertIn("a single quote is not allowed in a text value: it's", stderr)
        self.doesnt_exist("attr", "sno", "sno1")
        expected = (
            "Invalid value for name: a single quote is not allowed "
            "in a text value: it's"
        )
        self.assert_refused("sno", "sno1", '{"name": "it\'s"}', message=expected)
        self.doesnt_exist("attr", "sno", "sno1")

    def test_set_attr_no_restore_silences_the_report(self):
        self.add_pool_with_resources("sno", "sno1")
        rc, output = self.set_attr("sno", "sno1", "--no-restore", "has_radio=true")
        self.assertEqual(rc, 0)
        self.assertEqual(output, "")
        self.assertEqual(self.stored_attrs("sno", "sno1"), {"has_radio": True})

    def test_set_attr_no_restore_still_writes_on_clear(self):
        self.add_pool_with_resources("sno", "sno1")
        self.declare("sno", "sno1", "has_radio=true", "ptp=true")
        rc, output, _ = self.set_attr_result(
            "sno", "sno1", "--no-restore", "--clear", "installed=false"
        )
        self.assertEqual(rc, 0)
        self.assertEqual(output, "")
        self.assertEqual(self.stored_attrs("sno", "sno1"), {"installed": False})

    def test_set_attr_unset_keeps_other_values(self):
        self.add_pool_with_resources("sno", "sno1")
        self.declare("sno", "sno1", "has_radio=true", "installed=false", "ptp=true")
        rc, _, _ = self.set_attr_result("sno", "sno1", "--unset", "ptp")
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.stored_attrs("sno", "sno1"),
            {"has_radio": True, "installed": False},
        )

    def test_set_attr_unset_with_assignment_is_one_write(self):
        self.add_pool_with_resources("sno", "sno1")
        self.declare("sno", "sno1", "has_radio=true", "installed=false", "ptp=true")
        replaced = []
        real_replace = os.replace

        def spy_replace(source, target):
            with open(source, "rb") as fd:
                replaced.append(fd.read())
            return real_replace(source, target)

        with patch.object(attrs, "load_attrs", wraps=attrs.load_attrs) as load_mock:
            with patch.object(attrs, "save_attrs", wraps=attrs.save_attrs) as save_mock:
                with patch.object(attrs.os, "replace", side_effect=spy_replace):
                    rc, _, _ = self.set_attr_result(
                        "sno", "sno1", "--unset", "ptp", "installed=false"
                    )
        self.assertEqual(rc, 0)
        self.assertEqual(load_mock.call_count, 1)
        self.assertEqual(save_mock.call_count, 1)
        self.assertIs(save_mock.call_args.kwargs["replace"], True)
        written = save_mock.call_args.args[3]
        self.assertEqual(written, {"has_radio": True, "installed": False})
        # the file handed to os.replace already holds the final mapping, so
        # the store never holds an intermediate state
        self.assertEqual(len(replaced), 1)
        with open(attrs.attr_path(self.queue_dir, "sno", "sno1"), "rb") as fd:
            final = fd.read()
        self.assertEqual(replaced[0], final)
        self.assertEqual(json.loads(final.decode()), written)

    def test_set_attr_clear_reports_removed_names_and_result(self):
        self.add_pool_with_resources("sno", "server05-sno")
        previous = {
            "installed": False,
            "ocp_version": "4.18.6",
            "ocp_series": 4.18,
            "build_id": "legacy-42",
            "version": "4.18.6",
        }
        self.declare("sno", "server05-sno", json.dumps(previous))
        rc, output, stderr = self.set_attr_result(
            "sno", "server05-sno", "--clear", "installed=false"
        )
        self.assertEqual(rc, 0)
        self.assertIn("4 removed:", stderr)
        for name in ("build_id", "ocp_series", "ocp_version", "version"):
            self.assertIn(name, stderr)
        self.assertIn("installed = false", stderr)
        self.assertTrue(
            output.startswith("dci-queue set-attr sno server05-sno --clear '"),
            output,
        )
        rc = main.main(shlex.split(output.strip()))
        self.assertEqual(rc, 0)
        restored = self.stored_attrs("sno", "server05-sno")
        self.assertEqual(restored, previous)
        self.assertIsInstance(restored["build_id"], str)
        self.assertEqual(restored["build_id"], "legacy-42")
        self.assertIsInstance(restored["ocp_series"], float)
        self.assertEqual(restored["ocp_series"], 4.18)

    def test_set_attr_clear_keeps_only_the_assignment(self):
        self.add_pool_with_resources("sno", "sno1")
        self.declare("sno", "sno1", "has_radio=true", "ptp=true")
        rc = main.main(
            ["dci-queue", "set-attr", "sno", "sno1", "--clear", "installed=false"]
        )
        self.assertEqual(rc, 0)
        stored = self.stored_attrs("sno", "sno1")
        self.assertEqual(stored, {"installed": False})
        self.assertIs(stored["installed"], False)

    def test_set_attr_bare_clear_warns_and_undeclares(self):
        self.add_pool_with_resources("sno", "sno1")
        self.declare("sno", "sno1", "has_radio=true", "ptp=true")
        rc, output, stderr = self.set_attr_result("sno", "sno1", "--clear")
        self.assertEqual(rc, 0)
        self.assertIn("matches no selector", stderr)
        self.assertEqual(self.stored_attrs("sno", "sno1"), {})
        self.assertEqual(
            output,
            "dci-queue set-attr sno sno1 --clear "
            '\'{"has_radio": true, "ptp": true}\'\n',
        )

    def test_set_attr_unset_absent_key_reports_zero_removed(self):
        self.add_pool_with_resources("sno", "sno1")
        self.declare("sno", "sno1", "has_radio=true")
        before = self.attr_snapshot("sno")
        rc, output, stderr = self.set_attr_result("sno", "sno1", "--unset", "fec")
        self.assertEqual(rc, 0)
        self.assertIn("0 removed", stderr)
        self.assertEqual(output, "")
        self.assertEqual(self.attr_snapshot("sno"), before)
        self.assertFalse(
            any(name.endswith(".tmp") for name in before),
            before.keys(),
        )

    def test_set_attr_json_report(self):
        self.add_pool_with_resources("sno", "server05-sno")
        previous = {
            "installed": False,
            "ocp_version": "4.18.6",
            "ocp_series": 4.18,
            "build_id": "legacy-42",
            "version": "4.18.6",
        }
        self.declare("sno", "server05-sno", json.dumps(previous))
        rc, output, _ = self.set_attr_result(
            "sno", "server05-sno", "--json", "--clear", "installed=false"
        )
        self.assertEqual(rc, 0)
        report = json.loads(output)
        self.assertEqual(
            set(report), {"pool", "resource", "cleared", "attributes", "restore"}
        )
        self.assertEqual(report["pool"], "sno")
        self.assertEqual(report["resource"], "server05-sno")
        self.assertEqual(
            report["cleared"],
            ["build_id", "ocp_series", "ocp_version", "version"],
        )
        self.assertEqual(report["attributes"], {"installed": False})
        self.assertIsInstance(report["restore"], str)
        self.assertIn("'{\"", report["restore"])
        embedded = shlex.split(report["restore"])[-1]
        self.assertEqual(json.loads(embedded), previous)
        # nothing but the JSON document is written to standard output
        self.assertEqual(output.count("\n"), 1)

    def test_set_attr_json_report_with_no_restore(self):
        self.add_pool_with_resources("sno", "sno1")
        self.declare("sno", "sno1", "has_radio=true", "ptp=true")
        rc, output, _ = self.set_attr_result(
            "sno", "sno1", "--json", "--no-restore", "--clear", "installed=false"
        )
        self.assertEqual(rc, 0)
        report = json.loads(output)
        self.assertIsNone(report["restore"])
        self.assertEqual(report["cleared"], ["has_radio", "ptp"])
        self.assertEqual(report["attributes"], {"installed": False})
        self.assertEqual(self.stored_attrs("sno", "sno1"), {"installed": False})

    def test_set_attr_json_report_of_a_no_op(self):
        self.add_pool_with_resources("sno", "sno1")
        self.declare("sno", "sno1", "has_radio=true")
        before = self.attr_snapshot("sno")
        rc, output, _ = self.set_attr_result("sno", "sno1", "--json", "--unset", "fec")
        self.assertEqual(rc, 0)
        report = json.loads(output)
        self.assertEqual(report["cleared"], [])
        self.assertIsNone(report["restore"])
        self.assertEqual(report["attributes"], {"has_radio": True})
        self.assertEqual(self.attr_snapshot("sno"), before)

    def test_set_attr_json_report_with_all(self):
        self.add_pool_with_resources("sno", "sno1", "sno2")
        self.declare("sno", "sno1", "has_radio=true")
        self.declare("sno", "sno2", "has_radio=true")
        rc, output, _ = self.set_attr_result(
            "sno", "--all", "--json", "--unset", "has_radio"
        )
        self.assertEqual(rc, 0)
        report = json.loads(output)
        self.assertIsInstance(report, list)
        self.assertEqual([entry["resource"] for entry in report], ["sno1", "sno2"])
        self.assertEqual(self.stored_attrs("sno", "sno1"), {})
        rc, output, _ = self.set_attr_result("sno", "--all", "--json")
        self.assertEqual(rc, 1)
        rc, output, _ = self.set_attr_result(
            "sno", "--all", "--json", "--unset", "has_radio"
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(output), [])

    def test_restore_command_helper(self):
        self.assertEqual(
            attrs.restore_command("sno", "s1", {}),
            "dci-queue set-attr sno s1 --clear",
        )
        previous = {"build_id": "0012", "cpu": 4.18, "has_radio": True}
        line = attrs.restore_command("sno", "s1", previous)
        self.assertIn("'{\"", line)
        argv = shlex.split(line)
        self.assertEqual(argv[:5], ["dci-queue", "set-attr", "sno", "s1", "--clear"])
        self.assertEqual(argv[5], json.dumps(previous, sort_keys=True))

    def test_save_attrs_replace_mode(self):
        self.add_pool_with_resources("sno", "sno1")
        attrs.save_attrs(self.queue_dir, "sno", "sno1", {"a": 1})
        self.assertEqual(attrs.load_attrs(self.queue_dir, "sno", "sno1"), {"a": 1})
        attrs.save_attrs(self.queue_dir, "sno", "sno1", {"b": "0012"}, replace=True)
        stored = attrs.load_attrs(self.queue_dir, "sno", "sno1")
        self.assertEqual(stored, {"b": "0012"})
        self.assertIsInstance(stored["b"], str)
        attrs.save_attrs(self.queue_dir, "sno", "sno1", {"c": True})
        self.assertEqual(
            attrs.load_attrs(self.queue_dir, "sno", "sno1"),
            {"b": "0012", "c": True},
        )

    def test_set_attr_json_object_assignment(self):
        self.add_pool_with_resources("sno", "sno1")
        rc, _ = self.set_attr("sno", "sno1", '{"has_radio": true, "cpu": 4.18}')
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.stored_attrs("sno", "sno1"), {"has_radio": True, "cpu": 4.18}
        )

    def test_set_attr_json_object_preserves_types(self):
        self.add_pool_with_resources("sno", "sno1")
        rc, _ = self.set_attr(
            "sno",
            "sno1",
            '{"version": "4.18.6", "cpu": 4.18, "build": "0012", '
            '"has_radio": true, "count": 3}',
        )
        self.assertEqual(rc, 0)
        stored = self.stored_attrs("sno", "sno1")
        self.assertEqual(
            stored,
            {
                "version": "4.18.6",
                "cpu": 4.18,
                "build": "0012",
                "has_radio": True,
                "count": 3,
            },
        )
        self.assertIsInstance(stored["build"], str)
        self.assertIsInstance(stored["cpu"], float)
        self.assertIs(stored["has_radio"], True)

    def test_set_attr_pairs_typing_contrasts_with_the_object_form(self):
        self.add_pool_with_resources("sno", "sno1", "sno2")
        self.assertEqual(self.set_attr("sno", "sno1", "build=0012", "cpu=4.18")[0], 0)
        self.assertEqual(
            self.set_attr("sno", "sno2", '{"build": "0012", "cpu": "4.18"}')[0],
            0,
        )
        self.assertEqual(self.stored_attrs("sno", "sno1"), {"build": 12, "cpu": 4.18})
        self.assertEqual(
            self.stored_attrs("sno", "sno2"),
            {"build": "0012", "cpu": "4.18"},
        )

    def test_set_attr_reads_a_json_object_from_a_file(self):
        self.add_pool_with_resources("sno", "sno1")
        path = os.path.join(self.queue_dir, "assignment.json")
        with open(path, "w") as fd:
            fd.write('{"cpu": 4.18, "has_radio": true}')
        rc, _, stderr = self.set_attr_result("sno", "sno1", "@" + path)
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(
            self.stored_attrs("sno", "sno1"), {"cpu": 4.18, "has_radio": True}
        )

    def test_set_attr_reads_a_json_object_from_stdin(self):
        self.add_pool_with_resources("sno", "sno1")
        rc, _, stderr = self.set_attr_result(
            "sno", "sno1", "@-", stdin='{"cpu": 4.18, "has_radio": true}'
        )
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(
            self.stored_attrs("sno", "sno1"), {"cpu": 4.18, "has_radio": True}
        )

    def test_set_attr_object_then_pair_keeps_each_type(self):
        self.add_pool_with_resources("sno", "sno1")
        self.assertEqual(
            self.set_attr("sno", "sno1", '{"build": "0012", "cpu": 4.18}')[0],
            0,
        )
        self.assertEqual(self.set_attr("sno", "sno1", "ptp=true")[0], 0)
        stored = self.stored_attrs("sno", "sno1")
        self.assertEqual(stored, {"build": "0012", "cpu": 4.18, "ptp": True})
        self.assertIsInstance(stored["build"], str)
        self.assertIsInstance(stored["cpu"], float)
        self.assertIs(stored["ptp"], True)

    def test_set_attr_refuses_a_json_array(self):
        self.add_pool_with_resources("sno", "sno1")
        self.assert_refused("sno", "sno1", "[1, 2]", message=assignment.OBJECT_SHAPE)
        self.doesnt_exist("attr", "sno", "sno1")

    def test_set_attr_refuses_a_bare_scalar(self):
        self.add_pool_with_resources("sno", "sno1")
        for argument in ("5", "true", "null", '"text"'):
            # Without an '=' the argument is read by the pool_spec key=value
            # parser, which refuses it as a malformed attribute specification.
            self.assert_refused(
                "sno",
                "sno1",
                argument,
                message="Invalid attribute specification '%s': "
                "attribute '%s' is missing '='" % (argument, argument),
            )
        self.doesnt_exist("attr", "sno", "sno1")

    def test_set_attr_refuses_nested_values(self):
        self.add_pool_with_resources("sno", "sno1")
        self.assert_refused(
            "sno",
            "sno1",
            '{"a": {"b": 1}}',
            message="attribute a holds an object: objects are not storable",
        )
        self.assert_refused(
            "sno",
            "sno1",
            '{"a": [1, 2]}',
            message="attribute a holds an array: arrays are not storable",
        )
        self.doesnt_exist("attr", "sno", "sno1")

    def test_set_attr_refuses_non_finite_numbers(self):
        self.add_pool_with_resources("sno", "sno1")
        for literal in ("NaN", "Infinity", "-Infinity"):
            self.assert_refused(
                "sno",
                "sno1",
                '{"a": %s}' % literal,
                message="non-finite numbers are not portable JSON: %s" % literal,
            )
        self.assert_refused(
            "sno",
            "sno1",
            '{"a": 1e999}',
            message=(
                "attribute a is a non-finite number: "
                "non-finite numbers are not portable JSON"
            ),
        )
        self.doesnt_exist("attr", "sno", "sno1")

    def test_set_attr_refuses_a_null_value(self):
        self.add_pool_with_resources("sno", "sno1")
        self.assert_refused(
            "sno",
            "sno1",
            '{"a": null}',
            message="attribute a is null: omit the key to leave it unset",
        )
        self.doesnt_exist("attr", "sno", "sno1")

    def test_set_attr_refuses_a_duplicate_key(self):
        self.add_pool_with_resources("sno", "sno1")
        self.assert_refused(
            "sno",
            "sno1",
            '{"a": 1, "a": 2}',
            message="duplicate attribute name 'a' in the JSON object",
        )
        path = os.path.join(self.queue_dir, "duplicate.json")
        with open(path, "w") as fd:
            fd.write('{"a": 1, "a": 2}')
        self.assert_refused(
            "sno",
            "sno1",
            "@" + path,
            message="duplicate attribute name 'a' in the JSON object",
        )
        self.doesnt_exist("attr", "sno", "sno1")

    def test_set_attr_refuses_yaml_only_syntax(self):
        self.add_pool_with_resources("sno", "sno1")
        for argument in ('{"a": 1,}', '{"a": 1} # comment', "{'a': 1}"):
            self.assert_refused(
                "sno",
                "sno1",
                argument,
                message="only strict JSON is accepted (YAML is not supported)",
            )
        path = os.path.join(self.queue_dir, "assignment.yaml")
        with open(path, "w") as fd:
            fd.write("a: 1\n")
        self.assert_refused(
            "sno",
            "sno1",
            "@" + path,
            message="only strict JSON is accepted (YAML is not supported)",
        )
        self.doesnt_exist("attr", "sno", "sno1")

    def test_set_attr_refuses_a_bare_path(self):
        self.add_pool_with_resources("sno", "sno1")
        for path in ("/tmp/assignment.json", "./assignment.json"):
            self.assert_refused(
                "sno",
                "sno1",
                path,
                message="%s is a path: prepend @ to read it as a file" % path,
            )
        self.doesnt_exist("attr", "sno", "sno1")

    def test_set_attr_refuses_an_unreadable_file(self):
        self.add_pool_with_resources("sno", "sno1")
        path = os.path.join(self.queue_dir, "missing.json")
        self.assert_refused(
            "sno",
            "sno1",
            "@" + path,
            message="Unable to read the assignment file %s: " % path,
        )
        self.doesnt_exist("attr", "sno", "sno1")

    def test_set_attr_refuses_mixed_object_and_pair_forms(self):
        self.add_pool_with_resources("sno", "sno1")
        message = (
            "an assignment is either one JSON object or key=value pairs, "
            "not both: put every attribute in the object"
        )
        self.assert_refused("sno", "sno1", '{"a": 1}', "b=2", message=message)
        self.assert_refused("sno", "sno1", "b=2", '{"a": 1}', message=message)
        self.doesnt_exist("attr", "sno", "sno1")

    def test_set_attr_refuses_an_empty_object(self):
        self.add_pool_with_resources("sno", "sno1")
        self.assert_refused(
            "sno",
            "sno1",
            "{}",
            message="the JSON object is empty: there is nothing to write",
        )
        self.doesnt_exist("attr", "sno", "sno1")

    def test_set_attr_refuses_two_json_objects(self):
        self.add_pool_with_resources("sno", "sno1")
        self.assert_refused(
            "sno",
            "sno1",
            '{"a": 1}',
            '{"b": 2}',
            message="only one JSON object assignment is accepted",
        )
        self.doesnt_exist("attr", "sno", "sno1")

    def test_assignment_classify_and_strict_stdlib_json(self):
        self.assertEqual(assignment.classify('{"a": 1}'), assignment.JSON)
        self.assertEqual(assignment.classify("@file"), assignment.FILE)
        self.assertEqual(assignment.classify("@-"), assignment.STDIN)
        self.assertEqual(assignment.classify("a=1"), assignment.PAIRS)
        with self.assertRaises(ValueError):
            assignment.classify("[1]")
        with self.assertRaises(ValueError):
            assignment.classify("/tmp/assignment.json")
        # the module relies on the standard library JSON parser only
        source = inspect.getsource(assignment)
        self.assertNotIn("import yaml", source)
        self.assertNotIn("yaml.safe_load", source)
        self.assertNotIn("yaml.load", source)
        for text in ('{"a": 1,}', '{"a": 1} # comment', "a: 1"):
            with self.assertRaises(ValueError):
                assignment.parse_object(text)

    def test_set_all_reports_the_single_updated_resource(self):
        self.add_pool_with_resources("sno", "sno1")
        rc, output = self.set_attr("sno", "--all", "has_radio=true")
        self.assertEqual(rc, 0)
        self.assertEqual(
            output,
            "1 resource updated: sno1\ndci-queue set-attr sno sno1 --clear\n",
        )
        self.assertEqual(self.stored_attrs("sno", "sno1"), {"has_radio": True})

    def test_set_all_writes_every_valueless_resource(self):
        self.add_pool_with_resources("sno", "sno1", "sno2", "sno3", "sno4", "sno5")
        rc, output = self.set_attr("sno", "--all", "installed=false")
        self.assertEqual(rc, 0)
        lines = output.splitlines()
        self.assertEqual(lines[0], "5 resources updated: sno1 sno2 sno3 sno4 sno5")
        self.assertEqual(len(lines), 6)
        for name in ("sno1", "sno2", "sno3", "sno4", "sno5"):
            self.assertEqual(self.stored_attrs("sno", name), {"installed": False})
        for index, name in enumerate(("sno1", "sno2", "sno3", "sno4", "sno5"), 1):
            self.assertEqual(lines[index], "dci-queue set-attr sno %s --clear" % name)

    def test_set_all_leaves_the_availability_untouched(self):
        self.add_pool_with_resources("sno", "sno1", "sno2")
        # a powered off resource is not available and must stay that way
        os.unlink(os.path.join(self.queue_dir, "available", "sno", "sno2"))
        before = self.available_snapshot("sno")
        self.assertEqual(sorted(before), ["sno1"])
        rc, _ = self.set_attr("sno", "--all", "installed=false")
        self.assertEqual(rc, 0)
        self.assertEqual(self.available_snapshot("sno"), before)

    def test_set_all_clear_with_a_json_object(self):
        self.add_pool_with_resources("sno", "sno1", "sno2")
        for name in ("sno1", "sno2"):
            self.assertEqual(
                self.set_attr("sno", name, "build_id='0012'", "cpu=4.18")[0], 0
            )
        rc, output = self.set_attr("sno", "--all", "--clear", '{"installed": false}')
        self.assertEqual(rc, 0)
        lines = output.splitlines()
        self.assertEqual(lines[0], "2 resources updated: sno1 sno2")
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[1].startswith("dci-queue set-attr sno sno1 --clear "))
        self.assertTrue(lines[2].startswith("dci-queue set-attr sno sno2 --clear "))
        for name in ("sno1", "sno2"):
            self.assertEqual(self.stored_attrs("sno", name), {"installed": False})
        rc = main.main(shlex.split(lines[1]))
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.stored_attrs("sno", "sno1"), {"build_id": "0012", "cpu": 4.18}
        )

    def test_set_all_on_an_empty_pool_updates_nothing(self):
        self.add_pool_with_resources("sno")
        rc, output = self.set_attr("sno", "--all", "installed=false")
        self.assertEqual(rc, 0)
        self.assertEqual(output, "0 resources updated\n")
        self.assertEqual(os.listdir(os.path.join(self.queue_dir, "attr", "sno")), [])

    def test_set_all_is_not_remembered_for_a_later_resource(self):
        self.add_pool_with_resources("sno", "sno1")
        self.assertEqual(self.set_attr("sno", "--all", "installed=false")[0], 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "sno", "sno2"]), 0)
        self.doesnt_exist("attr", "sno", "sno2")
        rc, output = self.show_attr("sno", "sno2")
        self.assertEqual(rc, 0)
        self.assertEqual(output, "No declared values on the sno/sno2 resource.\n")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc, output = self.set_attr("sno", "--all", "--unset", "installed")
        self.assertEqual(rc, 0)
        self.assertEqual(
            stderr.getvalue(), "sno1: 1 removed: installed\nsno2: 0 removed\n"
        )
        self.assertEqual(
            output,
            "1 resource updated: sno1\n"
            "dci-queue set-attr sno sno1 --clear '{\"installed\": false}'\n",
        )
        self.doesnt_exist("attr", "sno", "sno2")

    def test_set_all_repeated_write_prints_no_restore(self):
        self.add_pool_with_resources("sno", "sno1", "sno2")
        self.assertEqual(self.set_attr("sno", "--all", "has_radio=true")[0], 0)
        rc, output = self.set_attr("sno", "--all", "has_radio=true")
        self.assertEqual(rc, 0)
        self.assertEqual(output, "0 resources updated\n")

    def test_set_all_unset_of_an_absent_name_is_a_no_op(self):
        self.add_pool_with_resources("sno", "sno1", "sno2")
        self.assertEqual(self.set_attr("sno", "--all", "has_radio=true")[0], 0)
        rc, output = self.set_attr("sno", "--all", "--unset", "ptp")
        self.assertEqual(rc, 0)
        self.assertEqual(output, "0 resources updated\n")
        for name in ("sno1", "sno2"):
            self.assertEqual(self.stored_attrs("sno", name), {"has_radio": True})

    def test_set_all_creates_only_the_written_stores(self):
        self.add_pool_with_resources("sno", "sno1", "sno2")
        shutil.rmtree(os.path.join(self.queue_dir, "attr"))
        rc, output = self.set_attr("sno", "--all", "--unset", "has_radio")
        self.assertEqual(rc, 0)
        self.assertEqual(output, "0 resources updated\n")
        self.doesnt_exist("attr", "sno")
        self.assertEqual(self.set_attr("sno", "sno2", "has_radio=true")[0], 0)
        self.doesnt_exist("attr", "sno", "sno1")
        self.file_exists("attr", "sno", "sno2")

    def test_set_all_accepts_several_assignments(self):
        self.add_pool_with_resources("sno", "sno1", "sno2")
        rc, output = self.set_attr("sno", "--all", "has_radio=true", "installed=false")
        self.assertEqual(rc, 0)
        lines = output.splitlines()
        self.assertEqual(lines[0], "2 resources updated: sno1 sno2")
        self.assertEqual(len(lines), 3)
        for name in ("sno1", "sno2"):
            self.assertEqual(
                self.stored_attrs("sno", name),
                {"has_radio": True, "installed": False},
            )
        rc, output = self.set_attr(
            "sno", "--all", "--clear", '{"has_radio": true, "y": 2}'
        )
        self.assertEqual(rc, 0)
        self.assertEqual(output.splitlines()[0], "2 resources updated: sno1 sno2")
        for name in ("sno1", "sno2"):
            self.assertEqual(
                self.stored_attrs("sno", name), {"has_radio": True, "y": 2}
            )

    def test_set_all_no_restore_keeps_the_summary_only(self):
        self.add_pool_with_resources("sno", "sno1", "sno2")
        rc, output = self.set_attr("sno", "--all", "--no-restore", "installed=false")
        self.assertEqual(rc, 0)
        self.assertEqual(output, "2 resources updated: sno1 sno2\n")

    def test_set_all_reports_the_written_resources_before_a_failure(self):
        self.add_pool_with_resources("sno", "sno1", "sno2", "sno3")
        # a directory in place of the second store makes its write fail
        os.makedirs(os.path.join(self.queue_dir, "attr", "sno", "sno2"))
        with redirect_stderr(io.StringIO()):
            rc, output = self.set_attr(
                "sno", "--all", "--clear", '{"installed": false}'
            )
        self.assertEqual(rc, 1)
        self.assertEqual(
            output,
            "1 resource updated: sno1\ndci-queue set-attr sno sno1 --clear\n",
        )
        self.assertEqual(self.stored_attrs("sno", "sno1"), {"installed": False})
        self.doesnt_exist("attr", "sno", "sno3")

    def test_set_all_rejects_the_mixed_forms(self):
        self.add_pool_with_resources("sno", "sno1")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc, output = self.set_attr("sno", "--all", "sno1", "has_radio=true")
        self.assertEqual(rc, 1)
        self.assertEqual(output, "")
        self.assertIn("--all cannot be used with a resource name", stderr.getvalue())
        with redirect_stderr(io.StringIO()):
            rc, _ = self.set_attr("sno", "--all", "has_radio=true", "sno1")
        self.assertEqual(rc, 1)
        with redirect_stderr(io.StringIO()):
            rc, _ = self.set_attr("sno", "--unset", "has_radio")
        self.assertEqual(rc, 1)
        with redirect_stderr(io.StringIO()):
            rc, _ = self.set_attr("sno", "--all")
        self.assertEqual(rc, 1)
        self.doesnt_exist("attr", "sno", "sno1")

    def test_set_attr_rejects_a_forgotten_resource_name(self):
        self.add_pool_with_resources("sno", "sno1")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc, output = self.set_attr("sno", "--clear", "a=1", "b=2")
        self.assertEqual(rc, 1)
        self.assertEqual(output, "")
        self.assertIn("A resource name is required", stderr.getvalue())
        self.assertEqual(os.listdir(os.path.join(self.queue_dir, "attr", "sno")), [])

    def test_set_attr_rejects_an_invalid_resource_name(self):
        self.add_pool_with_resources("sno", "sno1")
        for name in ("../evil", "../../evil", "a/b", "..", ".hidden", "a=b"):
            with redirect_stderr(io.StringIO()):
                rc, output = self.set_attr("sno", name, "has_radio=true")
            self.assertEqual(rc, 1, name)
            self.assertEqual(output, "", name)
        self.assertFalse(os.path.exists(os.path.join(self.queue_dir, "evil")))
        self.assertEqual(os.listdir(os.path.join(self.queue_dir, "attr", "sno")), [])

    def test_set_all_rejects_invalid_assignments_before_writing(self):
        self.add_pool_with_resources("sno", "sno1", "sno2")
        for arguments in (
            ("sno", "--all", "ptp=inf"),
            ("sno", "--all", "has_radio"),
            ("sno", "--all", "--clear", "--unset", "ptp"),
        ):
            with redirect_stderr(io.StringIO()):
                rc, _ = self.set_attr(*arguments)
            self.assertEqual(rc, 1, arguments)
        for name in ("sno1", "sno2"):
            self.doesnt_exist("attr", "sno", name)

    def test_parse_value_dialect(self):
        for raw, expected in (
            ("42", 42),
            ("-3", -3),
            ("4.18", 4.18),
            ("4.18.6", "4.18.6"),
            ("true", True),
            ("TRUE", True),
            ("False", False),
            ("yes", "yes"),
            ("on", "on"),
            ("off", "off"),
            ("null", "null"),
            ("'0012'", "0012"),
            ('"0012"', "0012"),
            ("some text", "some text"),
        ):
            self.assertEqual(attrs.parse_value(raw), expected, raw)
        self.assertIs(attrs.parse_value("1"), 1)
        for raw in ("", "inf", "INF", "-inf", "nan", "NaN"):
            with self.assertRaises(ValueError):
                attrs.parse_value(raw)
        for raw in (None, True, 1, 1.5, [], {}, ()):
            with self.assertRaises(ValueError):
                attrs.parse_value(raw)
        self.assertEqual(attrs.format_value(True), "true")
        self.assertEqual(attrs.format_value(False), "false")
        self.assertEqual(attrs.format_value(12), "12")
        self.assertEqual(attrs.format_value(4.18), "4.18")
        self.assertEqual(attrs.format_value("0012"), '"0012"')

    # A declared value must outlive every resource removal path and every
    # cleanup path: a resource removed by mistake keeps its declared values
    # when it is added back. Each test below compares whole-pool snapshots
    # before and after the operation, which proves both that nothing was
    # rewritten and that no store or temporary file appeared.

    def test_soft_removal_keeps_declared_values(self):
        self.add_pool_with_resources("sno", "server06-sno")
        self.declare("sno", "server06-sno", "has_radio=true")
        before = self.attr_snapshot("sno")
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "remove-resource",
                    "sno",
                    "server06-sno",
                    "hardware maintenance",
                ]
            ),
            0,
        )
        self.doesnt_exist("pool", "sno", "server06-sno")
        self.doesnt_exist("available", "sno", "server06-sno")
        self.file_exists("reason", "sno", "server06-sno")
        self.assertEqual(self.attr_snapshot("sno"), before)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "sno", "server06-sno"]), 0
        )
        self.assertEqual(self.attr_snapshot("sno"), before)
        self.assertIs(self.stored_attrs("sno", "server06-sno")["has_radio"], True)
        rc, output = self.show_attr("sno", "server06-sno")
        self.assertEqual(rc, 0)
        self.assertEqual(output, "has_radio = true\n")

    def test_forced_removal_keeps_declared_values(self):
        self.add_pool_with_resources("sno", "server06-sno")
        self.declare("sno", "server06-sno", "ptp=true")
        before = self.attr_snapshot("sno")
        self.assertEqual(
            main.main(
                ["dci-queue", "remove-resource", "-f", "sno", "server06-sno", "gone"]
            ),
            0,
        )
        for directory in ("pool", "available", "reason"):
            self.doesnt_exist(directory, "sno", "server06-sno")
        self.assertEqual(self.attr_snapshot("sno"), before)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "sno", "server06-sno"]), 0
        )
        self.assertEqual(self.attr_snapshot("sno"), before)
        self.assertIs(self.stored_attrs("sno", "server06-sno")["ptp"], True)

    def test_forced_removal_after_soft_removal_keeps_declared_values(self):
        self.add_pool_with_resources("sno", "server06-sno")
        self.declare("sno", "server06-sno", "fec=true")
        before = self.attr_snapshot("sno")
        self.assertEqual(
            main.main(
                ["dci-queue", "remove-resource", "sno", "server06-sno", "reserved"]
            ),
            0,
        )
        self.file_exists("reason", "sno", "server06-sno")
        self.assertEqual(
            main.main(
                ["dci-queue", "remove-resource", "-f", "sno", "server06-sno", "purged"]
            ),
            0,
        )
        for directory in ("pool", "available", "reason"):
            self.doesnt_exist(directory, "sno", "server06-sno")
        self.assertEqual(self.attr_snapshot("sno"), before)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "sno", "server06-sno"]), 0
        )
        self.assertIs(self.stored_attrs("sno", "server06-sno")["fec"], True)

    @patch.dict(os.environ, {"TMUX": ""})
    def test_parent_removal_keeps_child_declared_values(self):
        for pool in ("A", "B"):
            self.assertEqual(main.main(["dci-queue", "add-pool", "-n", pool]), 0)
        self.assertEqual(main.main(["dci-queue", "add-resource", "A", "a"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "B", "a1", "--parent", "A/a"]), 0
        )
        self.declare("A", "a", "ptp=true")
        self.declare("B", "a1", "has_radio=true")
        before_a = self.attr_snapshot("A")
        before_b = self.attr_snapshot("B")
        self.assertEqual(
            main.main(["dci-queue", "remove-resource", "A", "a", "redeploy"]), 0
        )
        self.doesnt_exist("available", "A", "a")
        self.doesnt_exist("available", "B", "a1")
        self.assertTrue(lib.read_reason(self.queue_dir, "B", "a1")["removed_by_parent"])
        self.assertEqual(self.attr_snapshot("A"), before_a)
        self.assertEqual(self.attr_snapshot("B"), before_b)
        self.assertEqual(main.main(["dci-queue", "add-resource", "A", "a"]), 0)
        self.link_exists("available", "A", "a")
        self.link_exists("available", "B", "a1")
        self.assertEqual(self.attr_snapshot("A"), before_a)
        self.assertEqual(self.attr_snapshot("B"), before_b)
        self.assertIs(self.stored_attrs("A", "a")["ptp"], True)
        self.assertIs(self.stored_attrs("B", "a1")["has_radio"], True)

    @patch.dict(os.environ, {"TMUX": ""})
    def test_scheduled_removal_keeps_declared_values(self):
        self.add_pool_with_resources("sno", "server06-sno")
        self.declare("sno", "server06-sno", "fec=true")
        before = self.attr_snapshot("sno")
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "-r",
                    "sno",
                    "--",
                    "bash",
                    "-c",
                    "echo @RESOURCE",
                ]
            ),
            0,
        )
        self.assertEqual(main.main(["dci-queue", "run", "sno"]), 0)
        self.doesnt_exist("pool", "sno", "server06-sno")
        self.doesnt_exist("available", "sno", "server06-sno")
        self.assertEqual(
            lib.read_reason(self.queue_dir, "sno", "server06-sno")["reason"],
            schedule_cmd.DEFAULT_REMOVE_REASON,
        )
        self.assertEqual(self.attr_snapshot("sno"), before)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "sno", "server06-sno"]), 0
        )
        self.link_exists("available", "sno", "server06-sno")
        self.assertEqual(self.attr_snapshot("sno"), before)
        self.assertIs(self.stored_attrs("sno", "server06-sno")["fec"], True)

    def test_scheduled_force_removal_keeps_declared_values(self):
        self.add_pool_with_resources("sno", "server06-sno")
        self.declare("sno", "server06-sno", "ptp=true")
        before = self.attr_snapshot("sno")
        self.assertEqual(
            main.main(
                [
                    "dci-queue",
                    "schedule",
                    "--force-remove-resource",
                    "sno",
                    "echo",
                    "@RESOURCE",
                ]
            ),
            0,
        )
        self.assertEqual(main.main(["dci-queue", "run", "sno"]), 0)
        for directory in ("pool", "available", "reason"):
            self.doesnt_exist(directory, "sno", "server06-sno")
        self.assertEqual(self.attr_snapshot("sno"), before)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "sno", "server06-sno"]), 0
        )
        self.assertIs(self.stored_attrs("sno", "server06-sno")["ptp"], True)

    def test_clean_keeps_declared_values(self):
        self.add_pool_with_resources("sno", "server06-sno")
        self.declare("sno", "server06-sno", "installed=true")
        os.unlink(os.path.join(self.queue_dir, "available", "sno", "server06-sno"))
        self.doesnt_exist("available", "sno", "server06-sno")
        execfile = os.path.join(self.queue_dir, "queue", "sno", "1234" + run_cmd.EXT)
        with open(execfile, "w") as fd:
            json.dump({"resource": "server06-sno", "pid": 123456}, fd)
        before = self.attr_snapshot("sno")
        self.assertEqual(main.main(["dci-queue", "clean", "sno"]), 0)
        self.doesnt_exist("queue", "sno", "1234" + run_cmd.EXT)
        self.file_exists("available", "sno", "server06-sno")
        self.assertEqual(self.attr_snapshot("sno"), before)
        rc, output = self.show_attr("sno", "server06-sno")
        self.assertEqual(rc, 0)
        self.assertEqual(output, "installed = true\n")

    def test_run_failure_keeps_declared_values(self):
        self.add_pool_with_resources("sno", "server06-sno")
        self.declare("sno", "server06-sno", "has_radio=true")
        before = self.attr_snapshot("sno")
        self.assertEqual(
            main.main(["dci-queue", "schedule", "sno", "no-such-command", "@RESOURCE"]),
            0,
        )
        self.assertEqual(main.main(["dci-queue", "run", "sno"]), 0)
        self.doesnt_exist("queue", "sno", "1" + run_cmd.EXT)
        self.file_exists("available", "sno", "server06-sno")
        self.assertEqual(self.attr_snapshot("sno"), before)
        self.assertIs(self.stored_attrs("sno", "server06-sno")["has_radio"], True)

    def test_remove_pool_deletes_only_its_own_attribute_stores(self):
        """Removing a pool deletes its own attribute stores and no other.

        The deletion is intentional and asserted: the store is keyed by
        pool, so removing a pool is the only operation that erases
        declared values, and it never touches the stores of another pool.
        """
        self.add_pool_with_resources("sno", "server06-sno")
        self.add_pool_with_resources("ptp", "server07-ptp")
        self.declare("sno", "server06-sno", "has_radio=true")
        self.declare("ptp", "server07-ptp", "ptp=true")
        self.assertIsNotNone(self.attr_snapshot("sno"))
        ptp_before = self.attr_snapshot("ptp")
        self.assertEqual(main.main(["dci-queue", "remove-pool", "-n", "sno"]), 0)
        self.doesnt_exist("attr", "sno")
        self.assertIsNone(self.attr_snapshot("sno"))
        self.assertEqual(self.attr_snapshot("ptp"), ptp_before)
        self.assertIs(self.stored_attrs("ptp", "server07-ptp")["ptp"], True)

    def test_readd_without_a_store_creates_none(self):
        for mode in ("soft", "force"):
            with self.subTest(mode=mode):
                self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
                self.assertEqual(
                    main.main(["dci-queue", "add-resource", "sno", "server06-sno"]), 0
                )
                self.assertEqual(self.attr_snapshot("sno"), {})
                if mode == "soft":
                    argv = [
                        "dci-queue",
                        "remove-resource",
                        "sno",
                        "server06-sno",
                        "reserved",
                    ]
                else:
                    argv = [
                        "dci-queue",
                        "remove-resource",
                        "-f",
                        "sno",
                        "server06-sno",
                        "gone",
                    ]
                self.assertEqual(main.main(argv), 0)
                self.assertEqual(
                    main.main(["dci-queue", "add-resource", "sno", "server06-sno"]), 0
                )
                self.assertEqual(self.attr_snapshot("sno"), {})
                path = attrs.attr_path(self.queue_dir, "sno", "server06-sno")
                self.assertFalse(os.path.exists(path), path)
                rc, output = self.show_attr("sno", "server06-sno")
                self.assertEqual(rc, 0)
                self.assertEqual(
                    output, "No declared values on the sno/server06-sno resource.\n"
                )

    # --- pool specifications ------------------------------------------------
    #
    # Every refusal names the offending part and quotes the whole
    # specification, and no message knows anything about a name.

    def malformed_spec(self, spec, message):
        """Assert a malformed specification is refused before any queue write."""
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        rc, stdout, stderr = self.run_queue("schedule", spec, "echo", "@RESOURCE")
        self.assertEqual(rc, 1, spec)
        self.assert_stderr_line(stderr, message)
        self.doesnt_exist("queue", "sno", "1")

    def test_spec_without_equal_is_refused(self):
        self.malformed_spec(
            "sno+has_radio",
            "Invalid pool specification 'sno+has_radio': "
            "attribute 'has_radio' is missing '='",
        )

    def test_spec_with_empty_value_is_refused(self):
        self.malformed_spec(
            "sno+installed=",
            "Invalid pool specification 'sno+installed=': "
            "attribute 'installed' has an empty value",
        )

    def test_spec_with_stray_separator_is_refused(self):
        self.malformed_spec(
            "sno+has_radio=true,,ptp=true",
            "Invalid pool specification 'sno+has_radio=true,,ptp=true': "
            "attribute '' is empty",
        )

    def test_spec_with_invalid_name_character_is_refused(self):
        self.malformed_spec(
            "sno+has radio=true",
            "Invalid pool specification 'sno+has radio=true': "
            "attribute 'has radio' has an invalid character",
        )

    def test_spec_with_repeated_name_is_refused(self):
        self.malformed_spec(
            "sno+ptp=true,ptp=false",
            "Invalid pool specification 'sno+ptp=true,ptp=false': "
            "attribute 'ptp' is repeated",
        )

    def test_spec_with_unparsable_value_is_refused(self):
        self.malformed_spec(
            "sno+cpu=inf",
            "Invalid pool specification 'sno+cpu=inf': "
            "attribute 'cpu' has an invalid value: non finite value",
        )

    def test_malformed_extra_pool_spec_is_refused(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "other"]), 0)
        rc, _, stderr = self.run_queue(
            "schedule", "-e", "other+cpu=nan", "sno", "echo", "@RESOURCE"
        )
        self.assertEqual(rc, 1)
        self.assert_stderr_line(
            stderr,
            "Invalid pool specification 'other+cpu=nan': "
            "attribute 'cpu' has an invalid value: non finite value",
        )
        self.doesnt_exist("queue", "sno", "1")

    def test_refusals_use_one_template_for_any_name(self):
        for name in ("ptp", "installed", "brand_new_key", "x-1.y_2", "n" * 60):
            spec = "sno+%s" % name
            with self.assertRaises(ValueError) as raised:
                pool_spec.parse(spec)
            self.assertEqual(
                str(raised.exception),
                "Invalid pool specification '%s': attribute '%s' is missing '='"
                % (spec, name),
            )
            spec = "sno+%s=" % name
            with self.assertRaises(ValueError) as raised:
                pool_spec.parse(spec)
            self.assertEqual(
                str(raised.exception),
                "Invalid pool specification '%s': attribute '%s' has an empty value"
                % (spec, name),
            )

    def test_unknown_name_is_accepted_silently(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "sno", "server05-sno"]), 0
        )
        rc, stdout, stderr = self.run_queue(
            "set-attr", "sno", "server05-sno", "brand_new_key=42"
        )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self.stored_attrs("sno", "server05-sno"), {"brand_new_key": 42}
        )
        rc, stdout, stderr = self.run_queue(
            "schedule", "sno+brand_new_key=42", "echo", "@RESOURCE"
        )
        self.assertEqual(rc, 0)
        for text in (stdout, stderr):
            self.assertNotIn("unknown", text.lower())
            self.assertNotIn("not declared", text.lower())
            self.assertNotIn("did you mean", text.lower())
        self.file_exists("queue", "sno", "1")
        with open(os.path.join(self.queue_dir, "queue", "sno", "1")) as fd:
            queued = json.load(fd)
        self.assertEqual(queued["requirements"], {"sno": {"brand_new_key": 42}})

    def test_installed_value_reads_back_typed(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        self.assertEqual(self.set_attr_rc("sno", "server05-sno", "installed=true"), 0)
        self.assertIs(self.stored_attrs("sno", "server05-sno")["installed"], True)
        rc, stdout, stderr = self.run_queue("show-attr", "sno", "server05-sno")
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, "installed = true\n")
        for text in (stdout, stderr):
            self.assertNotIn("ready", text.lower())

    def test_hand_created_marker_needs_no_values(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        path = lib.resource_path(self.queue_dir, "sno", "byhand")
        open(path, "w").close()
        lib.make_available(self.queue_dir, "sno", "byhand")
        rc, stdout, stderr = self.run_queue("list", "sno")
        self.assertEqual(rc, 0)
        self.assertIn("byhand", stdout)
        rc, stdout, stderr = self.run_queue("show-attr", "sno", "byhand")
        self.assertEqual(rc, 0)
        self.assertEqual(stdout, "No declared values on the sno/byhand resource.\n")
        self.assertEqual(self.run_queue("schedule", "sno", "echo", "@RESOURCE")[0], 0)
        self.assertEqual(self.run_queue("run", "sno")[0], 0)
        self.doesnt_exist("queue", "sno", "1")

    def test_misspelt_requirement_leaves_the_job_queued(self):
        self.assertEqual(main.main(["dci-queue", "add-pool", "-n", "sno"]), 0)
        self.assertEqual(
            main.main(["dci-queue", "add-resource", "sno", "server05-sno"]), 0
        )
        self.assertEqual(self.set_attr_rc("sno", "server05-sno", "has_radio=true"), 0)
        rc, _, _ = self.run_queue(
            "schedule", "sno+has_radioo=true", "echo", "@RESOURCE"
        )
        self.assertEqual(rc, 0)
        rc, stdout, stderr = self.run_queue("run", "sno")
        self.assertEqual(rc, 0)
        self.file_exists("queue", "sno", "1")
        self.link_exists("available", "sno", "server05-sno")
        for text in (stdout, stderr):
            self.assertNotIn("has_radioo", text)
            self.assertNotIn("suggest", text.lower())

    def test_pool_diagnostic_stays_a_pool_diagnostic(self):
        missing = os.path.join(self.queue_dir, "pool", "nopool")
        rc, _, stderr = self.run_queue("schedule", "nopool", "echo", "@RESOURCE")
        self.assertEqual(rc, 1)
        self.assert_stderr_line(
            stderr,
            "Directory %s doesn't exist. Use add-pool to create it." % missing,
        )
        rc, _, stderr = self.run_queue("set-attr", "nopool", "res", "a=b")
        self.assertEqual(rc, 1)
        self.assert_stderr_line(
            stderr,
            "Directory %s doesn't exist. Use add-pool to create it." % missing,
        )

    def test_no_vocabulary_of_names_in_the_queue(self):
        forbidden = (
            "vocabular",
            "catalog",
            "reserved",
            "suggest",
            "did you mean",
            "probably",
        )
        for module in (pool_spec, schedule_cmd, set_attr_cmd):
            with open(module.__file__) as fd:
                source = fd.read().lower()
            for word in forbidden:
                self.assertNotIn(word, source, "%s in %s" % (word, module.__file__))
            # 'unknown' is the legitimate wording of a new name; a list of
            # names the queue would call 'known' is what must never appear.
            self.assertIsNone(re.search(r"(?<!un)known", source), module.__file__)

    # --- selecting a resource by declared values ----------------------------
    #
    # A bare pool name keeps the pre-feature fast path (no store read); a
    # requirement reads each candidate's store once and only books a
    # resource carrying every requested value.

    def test_selector_books_only_matching_resource(self):
        self.add_pool_with_resources("sno", "server1", "server2")
        self.declare("sno", "server1", "has_radio=false")
        self.declare("sno", "server2", "has_radio=true")
        self.assertEqual(
            self.schedule(
                "sno+has_radio=true",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/booked-@RESOURCE",
            ),
            0,
        )
        self.assertEqual(self.run_pool("sno"), 0)
        self.file_exists(".", ".", "booked-server2")
        self.doesnt_exist(".", ".", "booked-server1")

    def test_selector_is_a_conjunction(self):
        self.add_pool_with_resources("sno", "a", "b", "c")
        self.declare("sno", "a", "has_radio=true", "ocp_series=4.18")
        self.declare("sno", "b", "has_radio=true", "ocp_series=4.17")
        self.declare("sno", "c", "has_radio=false", "ocp_series=4.18")
        self.assertEqual(
            self.schedule(
                "sno+has_radio=true,ocp_series=4.18",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/booked-@RESOURCE",
            ),
            0,
        )
        self.assertEqual(self.run_pool("sno"), 0)
        self.file_exists(".", ".", "booked-a")
        self.doesnt_exist(".", ".", "booked-b")
        self.doesnt_exist(".", ".", "booked-c")

    def test_bare_pool_booking_and_duplicates_unchanged(self):
        self.add_pool_with_resources("8nodes", "cluster4")
        argv = ("8nodes", "bash", "-c", "touch ${DCI_QUEUE_DIR}/booked-@RESOURCE")
        self.assertEqual(self.schedule(*argv), 0)
        # a second identical schedule is still a duplicate
        self.assertEqual(self.schedule(*argv), 0)
        self.assertEqual(self.queued_indices("8nodes"), ["1"])
        with open(os.path.join(self.queue_dir, "queue", "8nodes", "1")) as fd:
            data = json.load(fd)
        self.assertEqual(data["requirements"], {})
        self.assertEqual(data["extra_pools"], [])
        self.assertEqual(self.run_pool("8nodes"), 0)
        self.file_exists(".", ".", "booked-cluster4")

    def test_selector_without_a_match_keeps_the_job_queued(self):
        self.add_pool_with_resources("sno", "server1")
        self.declare("sno", "server1", "has_radio=false")
        before = self.available_snapshot("sno")
        self.assertEqual(
            self.schedule(
                "sno+has_radio=true",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/booked-@RESOURCE",
            ),
            0,
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc = self.run_pool("sno")
        self.assertEqual(rc, 0)
        self.file_exists("queue", "sno", "1")
        self.doesnt_exist(".", ".", "booked-server1")
        self.doesnt_exist("log", "sno", "1")
        self.assertEqual(self.available_snapshot("sno"), before)
        self.assertNotIn("ERROR", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_selector_never_matches_a_resource_without_values(self):
        self.add_pool_with_resources("sno", "server1")
        # no value is declared on server1
        self.assertEqual(
            self.schedule(
                "sno+has_radio=false",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/booked-@RESOURCE",
            ),
            0,
        )
        self.assertEqual(self.run_pool("sno"), 0)
        self.file_exists("queue", "sno", "1")
        self.doesnt_exist(".", ".", "booked-server1")

    def test_unrequested_stale_value_does_not_exclude(self):
        self.add_pool_with_resources("sno", "server1")
        self.declare("sno", "server1", "has_radio=true", "ocp_version=4.16")
        self.assertEqual(
            self.schedule(
                "sno+has_radio=true",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/booked-@RESOURCE",
            ),
            0,
        )
        self.assertEqual(self.run_pool("sno"), 0)
        self.file_exists(".", ".", "booked-server1")

    def test_selector_types_are_not_coerced(self):
        self.add_pool_with_resources("sno", "server1")
        self.declare("sno", "server1", "build_id='0012'")
        self.assertEqual(
            self.schedule(
                "sno+build_id='0012'",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/booked-@RESOURCE",
            ),
            0,
        )
        self.assertEqual(self.run_pool("sno"), 0)
        self.file_exists(".", ".", "booked-server1")
        # the same number does not match the text value
        self.assertEqual(
            self.schedule(
                "sno+build_id=0012",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/booked-numeric-@RESOURCE",
            ),
            0,
        )
        self.assertEqual(self.run_pool("sno"), 0)
        self.file_exists("queue", "sno", "2")
        self.doesnt_exist(".", ".", "booked-numeric-server1")

    def test_extra_pool_selector_books_and_precheck_filters(self):
        self.add_pool_with_resources("primary", "primary1")
        self.add_pool_with_resources("extra", "extra1")
        self.declare("primary", "primary1", "cpu=4.18")
        self.declare("extra", "extra1", "ptp=true")
        self.assertEqual(
            self.schedule(
                "-e",
                "extra+ptp=true",
                "primary+cpu=4.18",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/booked-@RESOURCE",
            ),
            0,
        )
        self.assertEqual(self.run_pool("primary"), 0)
        self.file_exists(".", ".", "booked-primary1")
        self.file_exists("available", "primary", "primary1")
        self.file_exists("available", "extra", "extra1")

        # an extra pool with no matching machine leaves the job queued and
        # keeps the primary resource available
        self.add_pool_with_resources("primary2", "primary2-res")
        self.add_pool_with_resources("extra2", "extra2-res")
        self.declare("primary2", "primary2-res", "cpu=4.18")
        self.declare("extra2", "extra2-res", "ptp=false")
        self.assertEqual(
            self.schedule(
                "-e",
                "extra2+ptp=true",
                "primary2+cpu=4.18",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/booked-@RESOURCE",
            ),
            0,
        )
        self.assertEqual(self.run_pool("primary2"), 0)
        self.file_exists("queue", "primary2", "1")
        self.file_exists("available", "primary2", "primary2-res")
        self.file_exists("available", "extra2", "extra2-res")
        self.doesnt_exist(".", ".", "booked-primary2-res")

    def test_unsupported_comparison_is_refused_before_queueing(self):
        self.add_pool_with_resources("sno", "server1")
        self.declare("sno", "server1", "state=ready")
        before = self.tree_snapshot()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc = self.schedule("sno+state!=quarantined", "echo", "@RESOURCE")
        self.assertEqual(rc, 1)
        self.assertIn(
            "Invalid pool specification 'sno+state!=quarantined': "
            "attribute 'state!' has an invalid character",
            stderr.getvalue(),
        )
        self.doesnt_exist("queue", "sno", "1")
        self.assertEqual(self.tree_snapshot(), before)

    def test_steering_leaves_other_resources_available(self):
        self.add_pool_with_resources("sno", "server1", "server2")
        self.declare("sno", "server1", "has_radio=true")
        self.declare("sno", "server2", "has_radio=false")
        before = self.available_snapshot("sno")
        self.assertEqual(
            self.schedule(
                "sno+has_radio=true",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/booked-@RESOURCE",
            ),
            0,
        )
        self.assertEqual(self.run_pool("sno"), 0)
        self.file_exists(".", ".", "booked-server1")
        self.doesnt_exist(".", ".", "booked-server2")
        # both resources are available again after the job finished
        self.assertEqual(self.available_snapshot("sno"), before)

    def test_selection_reads_each_candidate_once(self):
        self.add_pool_with_resources("sno", "server1", "server2", "server3")
        for resource in ("server1", "server2", "server3"):
            self.declare("sno", resource, "has_radio=false")
        self.assertEqual(
            self.schedule(
                "sno+has_radio=true",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/booked-@RESOURCE",
            ),
            0,
        )
        with patch(
            "dciqueue.attrs.load_attrs", wraps=attrs.load_attrs
        ) as mocked_load_attrs:
            rc = self.run_pool("sno")
        self.assertEqual(rc, 0)
        self.assertEqual(mocked_load_attrs.call_count, 3)
        self.file_exists("queue", "sno", "1")
        self.doesnt_exist(".", ".", "booked-server1")

    def test_duplicate_detection_includes_the_requirement(self):
        self.add_pool_with_resources("sno", "server1")
        self.declare("sno", "server1", "has_radio=true")
        self.assertEqual(self.schedule("sno", "echo", "@RESOURCE"), 0)
        self.assertEqual(self.schedule("sno", "echo", "@RESOURCE"), 0)
        self.assertEqual(self.queued_indices("sno"), ["1"])
        # the same command with a requirement is a different job
        self.assertEqual(self.schedule("sno+has_radio=true", "echo", "@RESOURCE"), 0)
        self.assertEqual(self.schedule("sno+has_radio=true", "echo", "@RESOURCE"), 0)
        self.assertEqual(self.queued_indices("sno"), ["1", "2"])
        # a different requirement is yet another job
        self.assertEqual(self.schedule("sno+has_radio=false", "echo", "@RESOURCE"), 0)
        self.assertEqual(self.queued_indices("sno"), ["1", "2", "3"])

    def test_legacy_queue_entry_without_requirements_is_still_a_duplicate(self):
        self.add_pool_with_resources("sno", "server1")
        self.declare("sno", "server1", "has_radio=true")
        # A queue entry written before requirements were recorded: no
        # "requirements" key. It is job 0, below the next sequence number,
        # so a non-duplicate would be written as job 1.
        legacy = {
            "cmd": ["echo", "@RESOURCE"],
            "wd": os.getcwd(),
            "remove": False,
            "remove_reason": None,
            "priority": 0,
            "extra_pools": [],
        }
        with open(os.path.join(self.queue_dir, "queue", "sno", "0"), "w") as fd:
            json.dump(legacy, fd)
        self.assertEqual(self.schedule("sno+has_radio=true", "echo", "@RESOURCE"), 0)
        self.assertEqual(self.queued_indices("sno"), ["0"])

    def test_pool_spec_requirement_identity(self):
        identity = pool_spec.requirement_identity
        # order does not matter
        self.assertEqual(
            identity({"ptp": True, "has_radio": True}),
            identity({"has_radio": True, "ptp": True}),
        )
        # every boolean spelling of the same value shares one identity
        self.assertEqual(
            identity(pool_spec.parse("sno+has_radio=TRUE").requirements),
            identity(pool_spec.parse("sno+has_radio=true").requirements),
        )
        # two numeric spellings of the same number share one identity
        self.assertEqual(identity({"cpu": 4}), identity({"cpu": 4.0}))
        # a text identifier and a number never share an identity
        self.assertNotEqual(
            identity(pool_spec.parse("sno+build_id='0012'").requirements),
            identity(pool_spec.parse("sno+build_id=0012").requirements),
        )
        # a boolean never collapses onto the number 1
        self.assertNotEqual(identity({"has_radio": True}), identity({"has_radio": 1}))

    def test_duplicate_detection_compares_parsed_requirements(self):
        self.add_pool_with_resources("sno", "server1")
        # reordered requirements describe the same job
        self.assertEqual(
            self.schedule("sno+ptp=true,has_radio=true", "echo", "ONE", "@RESOURCE"),
            0,
        )
        self.assertEqual(
            self.schedule("sno+has_radio=true,ptp=true", "echo", "ONE", "@RESOURCE"),
            0,
        )
        self.assertEqual(self.queued_indices("sno"), ["1"])
        # a boolean spelling does not create a duplicate
        self.assertEqual(
            self.schedule("sno+has_radio=true", "echo", "TWO", "@RESOURCE"), 0
        )
        self.assertEqual(
            self.schedule("sno+has_radio=TRUE", "echo", "TWO", "@RESOURCE"), 0
        )
        self.assertEqual(self.queued_indices("sno"), ["1", "2"])
        # two numeric spellings of 4 are one job
        self.assertEqual(self.schedule("sno+cpu=4", "echo", "THREE", "@RESOURCE"), 0)
        self.assertEqual(self.schedule("sno+cpu=4.0", "echo", "THREE", "@RESOURCE"), 0)
        self.assertEqual(self.queued_indices("sno"), ["1", "2", "3"])
        # a quoted identifier and a number stay two distinct jobs
        self.assertEqual(
            self.schedule("sno+build_id='0012'", "echo", "FOUR", "@RESOURCE"), 0
        )
        self.assertEqual(
            self.schedule("sno+build_id=0012", "echo", "FOUR", "@RESOURCE"), 0
        )
        self.assertEqual(self.queued_indices("sno"), ["1", "2", "3", "4", "5"])

    def test_waiting_job_is_booked_once_a_matching_resource_appears(self):
        self.add_pool_with_resources("sno", "server05-sno", "server06-sno")
        self.declare("sno", "server05-sno", "has_radio=false")
        self.declare("sno", "server06-sno", "has_radio=false")
        self.assertEqual(
            self.schedule(
                "sno+has_radio=true",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/booked-@RESOURCE",
            ),
            0,
        )
        self.assertEqual(self.run_pool("sno"), 0)
        self.file_exists("queue", "sno", "1")
        self.doesnt_exist(".", ".", "booked-server05-sno")
        self.doesnt_exist(".", ".", "booked-server06-sno")
        # the resource now satisfies the requirement
        self.declare("sno", "server05-sno", "has_radio=true")
        self.assertEqual(self.run_pool("sno"), 0)
        self.file_exists(".", ".", "booked-server05-sno")
        self.doesnt_exist(".", ".", "booked-server06-sno")
        self.assertEqual(self.queued_indices("sno"), [])

    def test_waiting_job_reports_nothing_and_books_nothing(self):
        self.add_pool_with_resources("sno", "server05-sno")
        self.declare("sno", "server05-sno", "has_radio=false")
        before = self.available_snapshot("sno")
        self.assertEqual(
            self.schedule(
                "sno+has_radio=true",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/booked-@RESOURCE",
            ),
            0,
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc = self.run_pool("sno")
        self.assertEqual(rc, 0)
        self.file_exists("queue", "sno", "1")
        self.assertEqual(self.available_snapshot("sno"), before)
        self.doesnt_exist("log", "sno", "1")
        self.assertNotIn("ERROR", stderr.getvalue())
        self.assertNotIn("WARNING", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_waiting_job_does_not_block_a_later_runnable_job(self):
        self.add_pool_with_resources("sno", "server1")
        self.declare("sno", "server1", "has_radio=false")
        self.assertEqual(
            self.schedule(
                "sno+has_radio=true",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/waiting-@RESOURCE",
            ),
            0,
        )
        self.assertEqual(
            self.schedule(
                "sno",
                "bash",
                "-c",
                "touch ${DCI_QUEUE_DIR}/ran-@RESOURCE",
            ),
            0,
        )
        self.assertEqual(self.run_pool("sno"), 0)
        self.file_exists(".", ".", "ran-server1")
        self.doesnt_exist(".", ".", "waiting-server1")
        # the waiting job is still queued, the runnable one is gone
        self.file_exists("queue", "sno", "1")
        self.doesnt_exist("queue", "sno", "2")

    def test_unreadable_pool_spec_skips_the_job(self):
        self.add_pool_with_resources("sno", "server1")
        self.declare("sno", "server1", "has_radio=true")
        self.assertEqual(
            self.schedule("sno+has_radio=true", "echo", "FIRST", "@RESOURCE"), 0
        )
        # overwrite the first job with requirements that cannot be used
        path = os.path.join(self.queue_dir, "queue", "sno", "1")
        with open(path) as fd:
            data = json.load(fd)
        data["requirements"] = "sno+bad="
        with open(path, "w") as fd:
            json.dump(data, fd)
        self.assertEqual(
            self.schedule("sno+has_radio=true", "echo", "SECOND", "@RESOURCE"), 0
        )
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with self.assertLogs("dciqueue.run_cmd", level="WARNING") as captured:
                rc = self.run_pool("sno")
        self.assertEqual(rc, 0)
        self.file_exists("queue", "sno", "1")
        self.doesnt_exist("queue", "sno", "2")
        self.assertNotIn("Traceback", stderr.getvalue())
        warning = "\n".join(captured.output)
        self.assertIn("unreadable requirements", warning)
        # the offending value is never echoed back
        self.assertNotIn("bad=", warning)

    def test_environment_carries_the_bare_pool_name(self):
        self.add_pool_with_resources("sno", "server05-sno")
        self.declare("sno", "server05-sno", "has_radio=true")
        self.assertEqual(
            self.schedule(
                "sno+has_radio=true",
                "bash",
                "-c",
                "env > ${DCI_QUEUE_DIR}/env-@RESOURCE",
            ),
            0,
        )
        # Numbered and parent variables inherited from a caller are never
        # attributable to this job and must be purged before the exports.
        stale = {
            "DCI_QUEUE3": "old-pool",
            "DCI_QUEUE_RES3": "old-res",
            "DCI_QUEUE_PARENT7": "old-parent",
        }
        with patch.dict(os.environ, stale):
            self.assertEqual(self.run_pool("sno"), 0)
        with open(os.path.join(self.queue_dir, "env-server05-sno")) as fd:
            job_env = dict(line.partition("=")[::2] for line in fd.read().splitlines())
        self.assertEqual(job_env["DCI_QUEUE"], "sno")
        self.assertEqual(job_env["DCI_QUEUE_RES"], "server05-sno")
        self.assertEqual(job_env["DCI_QUEUE_JOBID"], "sno.1")
        self.assertEqual(job_env["DCI_QUEUE_ID"], "1")
        for name in stale:
            self.assertNotIn(name, job_env)
        exempt = {"DCI_QUEUE_DIR", "DCI_QUEUE_LOG_LEVEL", "DCI_QUEUE_CONSOLE_OUTPUT"}
        for name, value in job_env.items():
            if name.startswith("DCI_QUEUE") and name not in exempt:
                self.assertNotIn("+", value, name)

    def test_extra_pools_export_bare_names(self):
        self.add_pool_with_resources("8nodes", "cluster4")
        self.declare("8nodes", "cluster4", "ptp=true")
        self.add_pool_with_resources("sno", "server05-sno")
        self.declare("sno", "server05-sno", "has_radio=true")
        self.assertEqual(
            self.schedule(
                "-e",
                "sno+has_radio=true",
                "8nodes+ptp=true",
                "bash",
                "-c",
                "env > ${DCI_QUEUE_DIR}/env-@RESOURCE",
            ),
            0,
        )
        self.assertEqual(self.run_pool("8nodes"), 0)
        with open(os.path.join(self.queue_dir, "env-cluster4")) as fd:
            job_env = dict(line.partition("=")[::2] for line in fd.read().splitlines())
        self.assertEqual(job_env["DCI_QUEUE"], "8nodes")
        self.assertEqual(job_env["DCI_QUEUE1"], "8nodes")
        self.assertEqual(job_env["DCI_QUEUE_RES1"], "cluster4")
        self.assertEqual(job_env["DCI_QUEUE2"], "sno")
        self.assertEqual(job_env["DCI_QUEUE_RES2"], "server05-sno")
        self.assertNotIn("DCI_QUEUE3", job_env)
        exempt = {"DCI_QUEUE_DIR", "DCI_QUEUE_LOG_LEVEL", "DCI_QUEUE_CONSOLE_OUTPUT"}
        for name, value in job_env.items():
            if name.startswith("DCI_QUEUE") and name not in exempt:
                self.assertNotIn("+", value, name)

    def test_run_refuses_a_pool_specification(self):
        self.add_pool_with_resources("sno", "server1")
        before = self.available_snapshot("sno")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc = main.main(["dci-queue", "run", "sno+has_radio=true"])
        self.assertEqual(rc, 1)
        self.assertIn("'sno+has_radio=true'", stderr.getvalue())
        self.assertIn("bare pool name", stderr.getvalue())
        self.assertEqual(self.available_snapshot("sno"), before)
        self.assertEqual(self.queued_indices("sno"), [])

    def test_a_binary_that_ignores_specifications_fails_and_books_nothing(self):
        """Mirror the first check of a pre-selector binary.

        Such a binary only ever saw the raw pool argument, so its first
        statement built a directory name carrying the requirement and failed
        loudly without booking anything.
        """
        self.add_pool_with_resources("sno", "server1")
        before = self.available_snapshot("sno")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            allowed = lib.check_pool(self.queue_dir, "sno+has_radio=true")
        self.assertIs(allowed, False)
        message = stderr.getvalue()
        self.assertIn(
            os.path.join(self.queue_dir, "pool", "sno+has_radio=true"), message
        )
        self.assertIn("Use add-pool to create it", message)
        self.assertEqual(self.available_snapshot("sno"), before)
        self.doesnt_exist("queue", "sno+has_radio=true")


if __name__ == "__main__":
    unittest.main()

# test_queue.py ends here
