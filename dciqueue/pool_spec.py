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

"""Parse a dci-queue pool specification.

A specification is a pool name optionally followed by the attribute values a
job states about that pool: ``sno``, ``sno+ptp=true`` or
``sno+ptp=true,fec=false``. Every refusal names the offending part and quotes
the whole specification so the author can fix it without reading the code,
and the typing of a value is delegated to the attribute store.

Nothing here interprets a name. Any syntactically valid name and any
storable value is accepted, so an unknown name is simply a new name: the
queue keeps no list of its users' names and never proposes one name in place
of another.
"""

import re

from dciqueue import attrs

# A name is a single unquoted token: it may not hold a separator, a space or
# a quote, so that it can be written as is on a command line.
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

POOL_KIND = "pool specification"
ATTRIBUTE_KIND = "attribute specification"
EMPTY_ATTRIBUTE = "attribute '' is empty"


class PoolSpecError(ValueError):
    """A specification that cannot be parsed."""


def _refuse(kind, specification, detail):
    return PoolSpecError("Invalid %s '%s': %s" % (kind, specification, detail))


def _split_pair(part, kind, specification):
    """Return the (name, typed value) pair held by one requirement."""
    if part == "":
        raise _refuse(kind, specification, EMPTY_ATTRIBUTE)
    name, separator, raw = part.partition("=")
    if not separator:
        raise _refuse(kind, specification, "attribute '%s' is missing '='" % name)
    if name == "":
        raise _refuse(kind, specification, "attribute '%s' has an empty name" % part)
    if not NAME_RE.match(name):
        raise _refuse(
            kind, specification, "attribute '%s' has an invalid character" % name
        )
    if raw == "":
        raise _refuse(kind, specification, "attribute '%s' has an empty value" % name)
    try:
        value = attrs.parse_value(raw)
    except ValueError as excp:
        raise _refuse(
            kind,
            specification,
            "attribute '%s' has an invalid value: %s" % (name, excp),
        )
    return name, value


def _collect(parts, kind, specification):
    """Return the typed values held by a list of key=value parts."""
    values = {}
    for part in parts:
        name, value = _split_pair(part, kind, specification)
        if name in values:
            raise _refuse(kind, specification, "attribute '%s' is repeated" % name)
        values[name] = value
    return values


def parse_requirements(text, specification=None, kind=POOL_KIND):
    """Return the typed values held by a comma separated requirement list."""
    if specification is None:
        specification = text
    return _collect(text.split(","), kind, specification)


def parse_assignments(assignments):
    """Return the typed values of key=value command line arguments."""
    assignments = list(assignments)
    return _collect(assignments, ATTRIBUTE_KIND, " ".join(assignments))


def satisfies(declared, requirements):
    """Tell whether the values declared on a resource meet the requirements.

    The comparison is strict about booleans so that a stored boolean is never
    confused with the number of the same truth value. An empty requirement
    set is met by any resource, including a marker that carries no value.
    """
    for name, expected in requirements.items():
        if name not in declared:
            return False
        found = declared[name]
        if isinstance(found, bool) != isinstance(expected, bool):
            return False
        if found != expected:
            return False
    return True


def _type_bucket(value):
    """Return the comparison bucket of a scalar value.

    Booleans are checked before numbers because ``bool`` is a subclass of
    ``int``; the buckets are never mixed so that ``True`` never equals ``1``
    and a text value never equals a number that looks the same.
    """
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    return "text"


def requirement_identity(requirements):
    """Return an order-independent identity of a requirement mapping.

    ``requirements`` is the ``dict`` held by :class:`PoolSpec`, whose values
    are already typed by :func:`dciqueue.attrs.parse_value`. The identity is
    a hashable key built from ``(name, bucket, value)`` triples sorted by
    name, so two mappings holding the same values in a different order share
    one identity.

    Comparing the dictionaries directly is not enough: ``dict.__eq__`` uses
    ``==`` on values, and ``True == 1`` in Python, so ``{"ptp": True}`` would
    compare equal to ``{"ptp": 1}``. Tagging every value with its comparison
    bucket keeps a boolean apart from a number and a text value apart from a
    number that looks the same, while two numeric spellings of the same
    number still share one identity (``4 == 4.0``).
    """
    return tuple(
        sorted(
            (name, _type_bucket(value), value) for name, value in requirements.items()
        )
    )


class PoolSpec(object):
    """A pool name and the attribute values a job states about it."""

    def __init__(self, pool, requirements=None):
        self.pool = pool
        self.requirements = requirements or {}

    def __eq__(self, other):
        if not isinstance(other, PoolSpec):
            return NotImplemented
        return (self.pool, self.requirements) == (other.pool, other.requirements)

    def __repr__(self):
        return "PoolSpec(%r, %r)" % (self.pool, self.requirements)


def parse(specification):
    """Return the PoolSpec described by ``pool`` or ``pool+name=value,...``."""
    if not isinstance(specification, str) or specification == "":
        raise _refuse(POOL_KIND, specification, "the pool name is empty")
    pool, separator, text = specification.partition("+")
    if pool == "":
        raise _refuse(POOL_KIND, specification, "the pool name is empty")
    if not separator:
        return PoolSpec(pool)
    if text == "":
        raise _refuse(POOL_KIND, specification, EMPTY_ATTRIBUTE)
    return PoolSpec(pool, parse_requirements(text, specification))


# pool_spec.py ends here
