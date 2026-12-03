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

"""Classify and decode the assignment arguments of dci-queue set-attr.

An assignment is given either as one strict JSON object, read from the
command line, from a file with ``@path`` or from standard input with
``@-``, or as a list of ``key=value`` pairs read by the dci-queue value
dialect. The two forms are never mixed: a JSON object keeps the type of
each value as written, while a pair is typed by ``attrs.parse_value()``.

Only the standard library JSON parser is used, in its strictest mode: no
comment, no trailing comma, no duplicate key and no non-finite number.
"""

import json
import math
import sys

from dciqueue import attrs

JSON = "json"
FILE = "file"
STDIN = "stdin"
PAIRS = "pairs"

# The same message covers every payload that is not an object so that a
# JSON array is refused for the right reason rather than decoded.
OBJECT_SHAPE = "the payload must be a JSON object, not an array"
SCALAR_SHAPE = "the payload must be a JSON object, not a bare scalar"


def _no_duplicates(pairs):
    """Build the decoded object, refusing a name declared twice."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate attribute name %r in the JSON object" % key)
        result[key] = value
    return result


def _refuse_constant(token):
    """Refuse the NaN and Infinity spellings the JSON parser accepts."""
    raise ValueError("non-finite numbers are not portable JSON: %s" % token)


def parse_object(text):
    """Decode a strict JSON text, refusing anything YAML would accept."""
    try:
        return json.loads(
            text,
            object_pairs_hook=_no_duplicates,
            parse_constant=_refuse_constant,
        )
    except json.JSONDecodeError as excp:
        raise ValueError(
            "only strict JSON is accepted (YAML is not supported): %s" % excp
        )


def read_object(argument):
    """Return the text held by an ``@path`` or ``@-`` assignment argument."""
    if argument == "@-":
        return sys.stdin.read()
    path = argument[1:]
    try:
        with open(path) as fd:
            return fd.read()
    except OSError as excp:
        raise ValueError("Unable to read the assignment file %s: %s" % (path, excp))


def _looks_like_path(argument):
    """Tell whether a bare token is a filesystem path rather than a pair."""
    return argument.startswith("/") or argument.startswith(".")


def classify(argument):
    """Return how one assignment argument has to be decoded.

    The returned value is one of ``JSON``, ``FILE``, ``STDIN`` or
    ``PAIRS``. A payload that clearly cannot be an object is refused here
    so that the caller gets an actionable message instead of a parse error.
    """
    if argument.startswith("{"):
        return JSON
    if argument == "@-":
        return STDIN
    if argument.startswith("@"):
        return FILE
    if argument.startswith("["):
        raise ValueError(OBJECT_SHAPE)
    if "=" not in argument and _looks_like_path(argument):
        raise ValueError("%s is a path: prepend @ to read it as a file" % argument)
    return PAIRS


def validate_payload(payload):
    """Return the storable attributes described by a decoded payload.

    The shape of the payload is checked before its content, then every
    value must be a storable scalar. The returned mapping holds exactly
    the values that ``attrs.save_attrs()`` can write and read back.
    """
    if isinstance(payload, list):
        raise ValueError(OBJECT_SHAPE)
    if not isinstance(payload, dict):
        raise ValueError(SCALAR_SHAPE)
    if not payload:
        raise ValueError("the JSON object is empty: there is nothing to write")
    values = {}
    for key, value in payload.items():
        if key == "":
            raise ValueError("the JSON object has an empty attribute name")
        if value is None:
            raise ValueError(
                "attribute %s is null: omit the key to leave it unset" % key
            )
        if isinstance(value, dict):
            raise ValueError(
                "attribute %s holds an object: objects are not storable" % key
            )
        if isinstance(value, list):
            raise ValueError(
                "attribute %s holds an array: arrays are not storable" % key
            )
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(
                "attribute %s is a non-finite number: "
                "non-finite numbers are not portable JSON" % key
            )
        try:
            values[key] = attrs.validate_value(value)
        except ValueError as excp:
            raise ValueError("Invalid value for %s: %s" % (key, excp))
    return values


# assignment.py ends here
