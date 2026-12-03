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

import json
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
    parser.add_argument("resource", nargs="?", help="Name of the resource")
    parser.add_argument(
        "assignments",
        metavar="key=value",
        nargs="*",
        help="Attribute assignment, or a JSON object of them",
    )
    parser.add_argument(
        "--unset", nargs="+", metavar="KEY", help="Remove the declared attributes"
    )
    parser.add_argument(
        "--clear",
        action="store_true",
        help="Erase the declared attributes before applying the assignments",
    )
    parser.add_argument(
        "--no-restore",
        action="store_true",
        help="Do not print the command restoring the previous values",
    )
    return COMMAND


def error(msg):
    log.error(msg)
    print(msg, file=sys.stderr)
    return 1


def parse_assignments(arguments):
    """Return the typed values described by the command line arguments.

    An argument starting with an opening brace is a JSON object holding
    already typed values, while anything else is a key=value assignment
    read by the dci-queue value dialect.
    """
    values = {}
    for argument in arguments:
        if argument.startswith("{"):
            try:
                decoded = json.loads(argument)
            except ValueError as excp:
                raise ValueError("Invalid JSON object %s: %s" % (argument, excp))
            if not isinstance(decoded, dict):
                raise ValueError("%s is not a JSON object" % argument)
            for key, value in decoded.items():
                if key == "":
                    raise ValueError("%s has an empty key" % argument)
                try:
                    values[key] = attrs.validate_value(value)
                except ValueError as excp:
                    raise ValueError("Invalid value for %s: %s" % (key, excp))
            continue
        key, sep, raw = argument.partition("=")
        if not sep:
            raise ValueError("%s is not a key=value assignment" % argument)
        if key == "":
            raise ValueError("%s has an empty key" % argument)
        try:
            values[key] = attrs.parse_value(raw)
        except ValueError as excp:
            raise ValueError("Invalid value for %s: %s" % (key, excp))
    return values


def apply_attrs(top_dir, pool, resource, values, unset, clear):
    """Write the attributes of one resource and report what changed.

    The previous snapshot is returned so that the caller can print the
    command restoring it. Nothing is written when the values would not
    change, which keeps a store-less resource store-less. Comparing the
    mappings treats True and 1 as equal, which is intended for this value
    dialect where both read back as a number.
    """
    previous = attrs.load_attrs(top_dir, pool, resource)
    if clear:
        updated = {}
    else:
        updated = dict(previous)
        for key in unset:
            updated.pop(key, None)
    updated.update(values)
    if updated == previous:
        return False, previous
    # a destructive write replaces the store while a plain assignment still
    # merges, so concurrent non destructive writers do not lose each other
    attrs.save_attrs(top_dir, pool, resource, updated, replace=bool(clear or unset))
    return True, previous


def looks_like_assignment(argument):
    return argument.startswith("{") or "=" in argument


def execute_command(args):
    if not lib.check_pool(args.top_dir, args.pool):
        return 1
    resource = args.resource
    assignments = list(args.assignments)
    # The resource is an optional positional while the assignments are
    # variadic, so an assignment written after the flags is read as the
    # resource: move it back when nothing else followed it.
    if resource is not None and not assignments and looks_like_assignment(resource):
        assignments = [resource]
        resource = None
    if resource is None:
        return error("A resource name is required")
    if args.clear and args.unset:
        return error("--clear cannot be used with --unset")
    if not assignments and not args.unset and not args.clear:
        return error(
            "At least one key=value assignment, --unset or --clear is required"
        )
    try:
        values = parse_assignments(assignments)
    except ValueError as excp:
        return error(str(excp))
    try:
        changed, previous = apply_attrs(
            args.top_dir,
            args.pool,
            resource,
            values,
            args.unset or [],
            args.clear,
        )
    except OSError as excp:
        return error(
            "Unable to store the attributes of %s/%s: %s" % (args.pool, resource, excp)
        )
    if changed and not args.no_restore:
        print(attrs.restore_command(args.pool, resource, previous))
    return 0


# set_attr_cmd.py ends here
