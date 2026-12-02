# -*- coding: utf-8 -*-
#
# Copyright (C) 2025 Red Hat, Inc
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

import logging
import sys

from dciqueue import attrs, lib

log = logging.getLogger(__name__)

COMMAND = "set-attr"


def register_command(subparsers):
    parser = subparsers.add_parser(
        COMMAND, help="Declare attribute values on a resource"
    )
    parser.add_argument("pool", help="Name of the pool")
    parser.add_argument("resource", help="Name of the resource")
    parser.add_argument(
        "assignments",
        metavar="key=value",
        nargs="+",
        help="Attribute assignment",
    )
    return COMMAND


def error(msg):
    log.error(msg)
    print(msg, file=sys.stderr)
    return 1


def execute_command(args):
    if not lib.check_pool(args.top_dir, args.pool):
        return 1
    values = {}
    for assignment in args.assignments:
        key, sep, raw = assignment.partition("=")
        if not sep:
            return error("%s is not a key=value assignment" % assignment)
        if key == "":
            return error("%s has an empty key" % assignment)
        try:
            values[key] = attrs.parse_value(raw)
        except ValueError as excp:
            return error("Invalid value for %s: %s" % (key, excp))
    attrs.save_attrs(args.top_dir, args.pool, args.resource, values)
    return 0


# set_attr_cmd.py ends here
