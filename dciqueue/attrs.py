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

"""Store scalar attribute values declared on dci-queue resources.

The value dialect below is intentionally specific to dci-queue and must
not be unified with the job definition conversion done by dci-pipeline:
here numbers are tried first so that a numeric looking value is a number
unless it is quoted or not a valid number, while dci-pipeline treats
booleans first and accepts extra spellings.
"""

import fcntl
import json
import logging
import math
import os
import shlex

log = logging.getLogger(__name__)


def validate_value(value):
    """Refuse a typed value that cannot be stored or restored faithfully.

    Only scalars are accepted. A text value cannot contain a single quote
    because a restore line wraps the JSON object it prints between single
    quotes, so such a value could never be read back.
    """
    if isinstance(value, str):
        if value == "":
            raise ValueError("empty value")
        if "'" in value:
            raise ValueError(
                "a single quote is not allowed in a text value: %s" % value
            )
        return value
    if not is_scalar(value):
        raise ValueError("only scalar values can be declared")
    return value


def parse_value(value):
    """Return the typed value stored for a command line assignment.

    Integers are tried first, then finite floats, then booleans and finally
    plain text. A value surrounded by a matching pair of quotes is always
    kept as text, which is how a numeric looking identifier survives. Empty
    values and non-finite numbers are refused.
    """
    if not isinstance(value, str):
        raise ValueError("only scalar values can be declared")
    if value == "":
        raise ValueError("empty value")
    if len(value) > 1 and value[0] == value[-1] and value[0] in ("'", '"'):
        return validate_value(value[1:-1])
    try:
        return validate_value(int(value))
    except ValueError:
        pass
    try:
        number = float(value)
    except ValueError:
        number = None
    if number is not None:
        if not math.isfinite(number):
            raise ValueError("non finite value")
        return validate_value(number)
    lowered = value.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    return validate_value(value)


def format_value(value):
    """Render a stored value so that parse_value() reads it back the same.

    Booleans are rendered as true/false and numbers bare, while text is
    emitted between double quotes. parse_value() strips a matching pair of
    surrounding quotes, so a text value reads back as text.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return '"%s"' % value


def format_attributes(declared):
    """Render declared attributes as the sorted ``key = value`` lines shown.

    Keys are padded to the width of the longest one so that show-attr and the
    destructive-write report of set-attr render exactly the same lines.
    """
    if not declared:
        return []
    width = max(len(key) for key in declared)
    return [
        "%s = %s" % (key.ljust(width), format_value(declared[key]))
        for key in sorted(declared)
    ]


def is_scalar(value):
    """Tell whether a decoded JSON value can be stored as an attribute."""
    if isinstance(value, str):
        return True
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return math.isfinite(value)
    return False


def attr_path(top_dir, pool, resource):
    """Return the path of the attribute store of a resource.

    This helper must never be called from a removal or cleanup path:
    removing a resource (soft, forced, scheduled, or cascading from a
    parent), cleaning a stale execution and adding a resource back all
    leave the store untouched, so that a resource removed by mistake
    still carries its declared values when it is added back. Only an
    explicit set-attr write may change or erase a declared value.

    The store is keyed by pool and resource and outlives the resource
    marker. Removing a pool is the only operation that deletes stores,
    and it deletes the stores of that pool only.
    """
    return os.path.join(top_dir, "attr", pool, resource)


def load_attrs(top_dir, pool, resource):
    """Return the declared attributes of a resource, empty when unavailable."""
    path = attr_path(top_dir, pool, resource)
    try:
        with open(path) as fd:
            data = json.load(fd)
    except (OSError, ValueError):
        log.debug("No usable attribute store at %s" % path)
        return {}
    if not isinstance(data, dict):
        log.debug("Attribute store %s does not hold an object" % path)
        return {}
    result = {}
    for key, value in data.items():
        if is_scalar(value):
            result[key] = value
        else:
            log.debug("Ignoring non scalar attribute %s in %s" % (key, path))
    return result


def save_attrs(top_dir, pool, resource, attrs, replace=False):
    """Store attributes for a resource under an exclusive lock.

    By default the values are merged into the ones already declared. With
    replace=True the store is rewritten from the given values only, which is
    what makes removing a key possible.
    """
    path = attr_path(top_dir, pool, resource)
    directory = os.path.dirname(path)
    tmp_path = "%s.tmp.%d" % (path, os.getpid())
    os.makedirs(directory, exist_ok=True)
    with open(path + ".lck", "a+") as lock_fd:
        fcntl.lockf(lock_fd, fcntl.LOCK_EX)
        try:
            merged = {} if replace else load_attrs(top_dir, pool, resource)
            merged.update(attrs)
            with open(tmp_path, "w") as fd:
                json.dump(merged, fd)
                fd.flush()
                os.fsync(fd.fileno())
            os.replace(tmp_path, path)
        finally:
            fcntl.lockf(lock_fd, fcntl.LOCK_UN)
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
    log.debug("Saved attributes %s on %s/%s" % (sorted(attrs), pool, resource))


def restore_command(pool, resource, previous):
    """Return the command line that restores a given attribute snapshot.

    The whole snapshot is passed as a single-quoted JSON object to --clear,
    which is the only form restoring it exactly. A plain object assignment
    would merge, so it would leave behind the keys the wiped command added
    (for instance an assignment that introduced a new key), and a previously
    undeclared resource cannot be expressed as an empty object at all, which
    is why an empty snapshot prints a bare --clear instead. The object stays
    single-quoted so that the shell keeps it as one argument and the stored
    types survive the paste.
    """
    target = "dci-queue set-attr %s %s" % (shlex.quote(pool), shlex.quote(resource))
    if not previous:
        return "%s --clear" % target
    return "%s --clear %s" % (target, shlex.quote(json.dumps(previous, sort_keys=True)))


# attrs.py ends here
