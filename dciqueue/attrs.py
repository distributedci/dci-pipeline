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

log = logging.getLogger(__name__)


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
        return value[1:-1]
    try:
        return int(value)
    except ValueError:
        pass
    try:
        number = float(value)
    except ValueError:
        number = None
    if number is not None:
        if not math.isfinite(number):
            raise ValueError("non finite value")
        return number
    lowered = value.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    return value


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


def save_attrs(top_dir, pool, resource, attrs):
    """Merge attributes into the store of a resource under an exclusive lock."""
    path = attr_path(top_dir, pool, resource)
    directory = os.path.dirname(path)
    tmp_path = "%s.tmp.%d" % (path, os.getpid())
    os.makedirs(directory, exist_ok=True)
    with open(path + ".lck", "a+") as lock_fd:
        fcntl.lockf(lock_fd, fcntl.LOCK_EX)
        try:
            merged = load_attrs(top_dir, pool, resource)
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


# attrs.py ends here
