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

""" """

import json
import logging
import os
import sys
import time

from dciqueue import lib, pool_spec, run_cmd

if sys.version_info[0] == 2:
    FileNotFoundError = IOError

log = logging.getLogger(__name__)

COMMAND = "schedule"
DEFAULT_REMOVE_REASON = "Removed by scheduled job"


def same_requirements(data, specs):
    """Tell whether a queued job states the same requirements as a new one.

    An entry written before requirements were recorded carries no
    ``requirements`` key: it is matched on the pool alone, so such an old
    job is still treated as a duplicate rather than silently scheduled
    twice.

    The comparison is canonical rather than a raw mapping comparison because
    ``dict.__eq__`` uses ``==`` on values and ``True == 1`` in Python:
    ``requirement_identity()`` tags every value with its comparison bucket,
    so a boolean is never mistaken for the number of the same truth value.
    The declared pool set must match, and the primary requirements and each
    extra-pool requirements are compared by identity, keeping the order of
    the extra pools significant.
    """
    if "requirements" not in data:
        return True
    stored = data["requirements"]
    if not isinstance(stored, dict):
        log.warning("Ignoring a queued job with unreadable requirements")
        return False
    if set(stored) != {spec.pool for spec in specs if spec.requirements}:
        return False
    primary = specs[0]
    if pool_spec.requirement_identity(
        stored.get(primary.pool, {})
    ) != pool_spec.requirement_identity(primary.requirements):
        return False
    return tuple(
        pool_spec.requirement_identity(stored.get(spec.pool, {})) for spec in specs[1:]
    ) == tuple(pool_spec.requirement_identity(spec.requirements) for spec in specs[1:])


def register_command(subparsers):
    parser = subparsers.add_parser(COMMAND, help="Schedule a command on a pool")
    parser.add_argument(
        "-b",
        "--block",
        help="Block until the command is finished and exit with the return code",
        action="store_true",
    )
    parser.add_argument(
        "-C",
        "--command-output",
        action="store_true",
        help="Command output to the console",
    )
    parser.add_argument(
        "-f",
        "--force",
        action="store_true",
        help="Force the command to be scheduled even if it's duplicated",
    )
    removal = parser.add_mutually_exclusive_group()
    removal.add_argument(
        "-r",
        "--remove-resource",
        action="store_true",
        help="Remove the resource with a default reason once the job starts",
    )
    removal.add_argument(
        "--force-remove-resource",
        action="store_true",
        help="Remove the resource fully from the pool, once the job starts",
    )
    parser.add_argument(
        "-p",
        "--priority",
        help="priority level",
        type=int,
        default=0,
    )
    # add -e <pool> option to store multiple pools in the same command
    parser.add_argument("-e", "--extra-pool", action="append", default=[])
    parser.add_argument("pool", help="Name of the pool")
    parser.add_argument("cmd", nargs="*")
    return COMMAND


def parse_pool_specs(args):
    """Parse the positional pool and every extra pool before any queue write.

    Raises ValueError naming the offending part and quoting the whole
    specification, which execute_command() turns into a diagnostic.
    """
    return [pool_spec.parse(spec) for spec in [args.pool] + list(args.extra_pool)]


def execute_command(args):
    try:
        specs = parse_pool_specs(args)
    except ValueError as excp:
        lib.error(str(excp))
        return 1

    # Only the bare pool name flows downstream: the requirements are a
    # property of the job, not part of the name of any pool on disk.
    primary = specs[0]
    extra_specs = specs[1:]
    requirements = {spec.pool: spec.requirements for spec in specs if spec.requirements}
    args.pool = primary.pool
    args.extra_pool = [spec.pool for spec in extra_specs]

    if not lib.check_pool(args.top_dir, args.pool):
        return 1

    remove = args.remove_resource or args.force_remove_resource
    remove_reason = DEFAULT_REMOVE_REASON if args.remove_resource else None

    for c in args.cmd:
        if "@RESOURCE" in c:
            break
    else:
        sys.stderr.write("no @RESOURCE in command: %s\n" % " ".join(args.cmd))
        return 1

    seq_obj = lib.Seq(args)
    seq_obj.lock()
    first, idx = seq_obj.get()

    found = False
    if not args.force:
        for cmdfile in [
            p
            for p in os.listdir(os.path.join(args.top_dir, "queue", args.pool))
            if p not in (".seq", ".seq.lck")
        ]:
            try:
                with open(
                    os.path.join(args.top_dir, "queue", args.pool, cmdfile), "r"
                ) as f:
                    data = json.load(f)
                if (
                    data["cmd"] == args.cmd
                    and data["wd"] == os.getcwd()
                    and data.get("remove", False) == remove
                    and data.get("remove_reason") == remove_reason
                    and same_requirements(data, specs)
                ):
                    found = True
                    break
            except FileNotFoundError:
                continue
            except ValueError:
                # A corrupt hand-edited entry must never abort the scan.
                log.warning("Ignoring unreadable queue file %s", cmdfile)
                continue

    if found:
        log.info("Not scheduling a duplicated command")
    else:
        queuefile = os.path.join(args.top_dir, "queue", args.pool, str(idx))
        cwd = os.getcwd()
        # validate extra pools exist
        for pool in args.extra_pool:
            if not lib.check_pool(args.top_dir, pool):
                log.error("Pool %s does not exist" % pool)
                seq_obj.unlock()
                return 1
        with open(queuefile, "w") as f:
            json.dump(
                {
                    "cmd": args.cmd,
                    "wd": cwd,
                    "remove": remove,
                    "remove_reason": remove_reason,
                    "priority": args.priority,
                    "extra_pools": args.extra_pool,
                    "requirements": requirements,
                },
                f,
            )
        log.info("Command %s (wd: %s) queued as %s" % (args.cmd, cwd, queuefile))
        seq_obj.set(first, idx + 1)

    seq_obj.unlock()

    if args.block:
        log.info("In block mode, running the queue from pool %s" % args.pool)
        while True:
            if run_cmd.execute_command(args):
                return 1
            if os.path.exists(queuefile):
                log.debug("Command not executed. Sleeping 10s.")
                time.sleep(10)
            else:
                log.debug("Command executed")
                return run_cmd.RET_CODE[idx]

    return 0


# schedule_cmd.py ends here
