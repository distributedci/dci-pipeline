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

from dciqueue import attrs, lib

log = logging.getLogger(__name__)

COMMAND = "show-attr"


def register_command(subparsers):
    parser = subparsers.add_parser(
        COMMAND, help="Show the attribute values declared on a resource"
    )
    parser.add_argument("pool", help="Name of the pool")
    parser.add_argument("resource", help="Name of the resource")
    return COMMAND


def execute_command(args):
    if not lib.check_pool(args.top_dir, args.pool):
        return 1
    declared = attrs.load_attrs(args.top_dir, args.pool, args.resource)
    if not declared:
        print("No declared values on the %s/%s resource." % (args.pool, args.resource))
        return 0
    width = max(len(key) for key in declared)
    for key in sorted(declared):
        print("%s = %s" % (key.ljust(width), attrs.format_value(declared[key])))
    return 0


# show_attr_cmd.py ends here
