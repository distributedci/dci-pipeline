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
import os
import sys

from dciqueue import assignment, attrs, lib

log = logging.getLogger(__name__)

COMMAND = "set-attr"

# Before Python 3.13 argparse cannot parse variadic positionals interleaved
# with optionals, so dciqueue.main hands the leftovers over through this
# attribute on the parsed namespace.
EXTRA_ARGUMENTS_ATTR = "extra_assignments"


def register_command(subparsers):
    parser = subparsers.add_parser(
        COMMAND, help="Declare attribute values on a resource"
    )
    parser.add_argument("pool", help="Name of the pool")
    parser.add_argument("resource", nargs="?", help="Name of the resource")
    parser.add_argument(
        "assignments",
        metavar="ASSIGNMENT",
        nargs="*",
        help=(
            "Either one strict JSON object of typed attributes, @file or "
            "@- to read it from a file or standard input, or key=value pairs"
        ),
    )
    parser.add_argument(
        "--all",
        dest="all_resources",
        action="store_true",
        help="Apply the change to every resource of the pool",
    )
    parser.add_argument(
        "--unset", nargs="+", metavar="KEY", help="Remove the declared attributes"
    )
    parser.add_argument(
        "--clear",
        nargs="?",
        const=True,
        default=None,
        metavar="ASSIGNMENT",
        help="Erase the declared attributes before applying the assignments",
    )
    parser.add_argument(
        "--no-restore",
        action="store_true",
        help="Do not print the command restoring the previous values",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the write report as JSON",
    )
    return COMMAND


def error(msg):
    log.error(msg)
    print(msg, file=sys.stderr)
    return 1


def _decode_object(kind, argument):
    """Decode one non-pair assignment argument into typed values."""
    if kind == assignment.JSON:
        text = argument
    else:
        text = assignment.read_object(argument)
    return assignment.validate_payload(assignment.parse_object(text))


def _parse_pair(argument):
    """Decode one key=value assignment with the dci-queue value dialect."""
    key, sep, raw = argument.partition("=")
    if not sep:
        # A token without '=' may still be a JSON scalar or array, which is
        # refused for its shape, or plain text, which is refused for lacking
        # the '@' that would have made it a file.
        try:
            decoded = assignment.parse_object(argument)
        except ValueError:
            raise ValueError(
                "%s is neither a key=value pair nor a JSON object: "
                "prepend @ to read it as a file" % argument
            )
        if isinstance(decoded, list):
            raise ValueError(assignment.OBJECT_SHAPE)
        if not isinstance(decoded, dict):
            raise ValueError(assignment.SCALAR_SHAPE)
        raise ValueError(
            "%s is neither a key=value pair nor a JSON object: "
            "prepend @ to read it as a file" % argument
        )
    if key == "":
        raise ValueError("%s has an empty key" % argument)
    try:
        return key, attrs.parse_value(raw)
    except ValueError as excp:
        raise ValueError("Invalid value for %s: %s" % (key, excp))


def parse_assignments(arguments):
    """Return the typed values described by the command line arguments.

    The arguments hold either exactly one JSON object (from the command
    line, an ``@file`` or ``@-`` for standard input) or a list of
    key=value pairs read by the dci-queue value dialect. Mixing the two
    forms is refused so that a value is never typed two different ways.
    """
    object_arguments = []
    pair_arguments = []
    for argument in arguments:
        kind = assignment.classify(argument)
        if kind == assignment.PAIRS:
            pair_arguments.append(argument)
        else:
            object_arguments.append((kind, argument))
    if object_arguments and pair_arguments:
        raise ValueError(
            "an assignment is either one JSON object or key=value pairs, "
            "not both: put every attribute in the object"
        )
    if len(object_arguments) > 1:
        raise ValueError("only one JSON object assignment is accepted")
    if object_arguments:
        return _decode_object(*object_arguments[0])
    values = {}
    for argument in pair_arguments:
        key, value = _parse_pair(argument)
        values[key] = value
    return values


def apply_attrs(top_dir, pool, resource, values, unset, clear):
    """Write the attributes of one resource and report what changed.

    The previous and resulting snapshots are returned so that the caller can
    build the write report from the same single load that produced the write,
    and print the command restoring the previous one. Nothing is written when
    the values would not change, which keeps a store-less resource store-less.
    Comparing the mappings treats True and 1 as equal, which is intended for
    this value dialect where both read back as a number.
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
        return False, previous, updated
    # a destructive write replaces the store while a plain assignment still
    # merges, so concurrent non destructive writers do not lose each other
    attrs.save_attrs(top_dir, pool, resource, updated, replace=bool(clear or unset))
    return True, previous, updated


def looks_like_assignment(argument):
    """Tell an assignment argument apart from a resource name.

    A resource name can hold none of these openers nor a '=', so a token
    carrying one is always an assignment and never a resource.
    """
    return argument.startswith(("{", "@", "[", "/", ".")) or "=" in argument


def validate_resource_name(name):
    """Refuse a resource name that cannot be a single store file name.

    The name becomes the last component of the attribute store path, so a
    path separator or a relative path component is refused rather than
    writing outside of the pool directory. A name holding an '=' would be
    read as an assignment, so it is refused as well.
    """
    if (
        not name
        or name.startswith(".")
        or "=" in name
        or "/" in name
        or "\\" in name
        or "\0" in name
    ):
        raise ValueError("%s is not a valid resource name" % name)


def pool_resources(top_dir, pool):
    """Return the resource names of a pool, taken from the pool directory."""
    path = os.path.join(top_dir, "pool", pool)
    try:
        names = os.listdir(path)
    except OSError:
        return []
    return sorted(name for name in names if not name.startswith("."))


def execute_command(args):
    if not lib.check_pool(args.top_dir, args.pool):
        return 1
    resource = args.resource
    assignments = list(args.assignments) + list(getattr(args, EXTRA_ARGUMENTS_ATTR, []))
    clear = args.clear is not None
    if args.clear is not None and args.clear is not True:
        # The optional value of --clear is either a key=value assignment or a
        # JSON object, so route it through the regular assignment parser.
        assignments.insert(0, args.clear)
    # The resource is an optional positional while the assignments are
    # variadic, so the first assignment is read as the resource name whenever
    # another argument follows it: move it back. A resource name can hold
    # neither a '=' nor a leading '{', which is what tells them apart.
    if resource is not None and looks_like_assignment(resource):
        assignments.insert(0, resource)
        resource = None
    # Symmetrically, when no resource name was parsed the first collected
    # token may be the resource that was pushed to the leftovers.
    if resource is None and assignments and not looks_like_assignment(assignments[0]):
        resource = assignments.pop(0)
    if args.all_resources:
        if resource is not None:
            return error("--all cannot be used with a resource name")
    elif resource is None:
        return error("A resource name is required")
    else:
        try:
            validate_resource_name(resource)
        except ValueError as excp:
            return error(str(excp))
    if clear and args.unset:
        return error("--clear cannot be used with --unset")
    if not assignments and not args.unset and not clear:
        return error("At least one assignment, --unset or --clear is required")
    try:
        values = parse_assignments(assignments)
    except ValueError as excp:
        return error(str(excp))
    if args.all_resources:
        resources = pool_resources(args.top_dir, args.pool)
    else:
        resources = [resource]
    entries = []
    failure = None
    for name in resources:
        try:
            changed, previous, updated = apply_attrs(
                args.top_dir,
                args.pool,
                name,
                values,
                args.unset or [],
                clear,
            )
        except OSError as excp:
            failure = "Unable to store the attributes of %s/%s: %s" % (
                args.pool,
                name,
                excp,
            )
            break
        if clear and not assignments:
            warning = (
                "Warning: every declared value of %s/%s is removed: the "
                "resource is undeclared and matches no selector until a "
                "value is declared again" % (args.pool, name)
            )
            log.warning(warning)
            print(warning, file=sys.stderr)
        entries.append(
            {
                "name": name,
                "changed": changed,
                "cleared": sorted(key for key in previous if key not in updated),
                "attributes": updated,
                "restore": (
                    attrs.restore_command(args.pool, name, previous)
                    if changed and not args.no_restore
                    else None
                ),
            }
        )
    # report what has already been written before reporting a failure: the
    # restore lines of a partially applied bulk change are the only way back
    if args.json:
        if entries:
            print(
                json.dumps(
                    json_report(args.pool, entries, args.all_resources),
                    sort_keys=True,
                )
            )
    else:
        if args.all_resources:
            print(updated_resources_message(entries))
        for entry in entries:
            if entry["restore"] is not None:
                print(entry["restore"])
        # a destructive write also reports what it removed and what remains,
        # on stderr so that the restore lines stay the only standard output
        if args.unset or clear:
            for entry in entries:
                print_removed_report(entry, args.all_resources)
    if failure is not None:
        return error(failure)
    return 0


def json_report(pool, entries, all_resources):
    """Return the machine-readable write report of a set-attr command."""

    def render(entry):
        return {
            "pool": pool,
            "resource": entry["name"],
            "cleared": entry["cleared"],
            "attributes": entry["attributes"],
            "restore": entry["restore"],
        }

    if all_resources:
        return [render(entry) for entry in entries if entry["changed"]]
    return render(entries[0])


def print_removed_report(entry, all_resources):
    """Print what a destructive write removed and the resulting values."""
    prefix = "%s: " % entry["name"] if all_resources else ""
    if entry["cleared"]:
        line = "%d removed: %s" % (
            len(entry["cleared"]),
            " ".join(entry["cleared"]),
        )
    else:
        line = "0 removed"
    print(prefix + line, file=sys.stderr)
    for line in attrs.format_attributes(entry["attributes"]):
        print(prefix + line, file=sys.stderr)


def updated_resources_message(entries):
    """Return the summary line reporting how many resources were written."""
    changed = [entry["name"] for entry in entries if entry["changed"]]
    if not changed:
        return "0 resources updated"
    if len(changed) == 1:
        return "1 resource updated: %s" % changed[0]
    return "%d resources updated: %s" % (len(changed), " ".join(changed))


# set_attr_cmd.py ends here
