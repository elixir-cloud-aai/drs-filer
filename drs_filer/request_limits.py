"""Limits of request bodies, checked before the API operations.

Connexion reads the body of every request, and parses and validates JSON
bodies, also of operations that take no body and of those that need no access
token. FOCA limits the size of all bodies (`server.max_content_length`) and
refuses requests without a valid token, where operations need one, before
their body is read. This module limits what is left (`check_request()`):

- bodies of requests that only read or delete, which anybody may send to the
  public operations, are limited to `custom.requests.max_read_body_size`;
- the passport operations, which are public and not implemented, are answered
  without parsing or validating their body;
- JSON bodies are limited in the number of their values
  (`custom.requests.max_values`), which determines how long they take to
  validate, and objects to serve, and in their nesting (`MAX_DEPTH`). Those of
  requests that read or delete can have no more values than a bulk request of
  the maximum length (`custom.bulk.max_request_length`) needs.
"""

from collections.abc import Callable
from typing import Any, NoReturn

from flask import request
from foca.api.routes import match

from drs_filer.errors.exceptions import (
    BulkRequestTooLarge,
    PayloadTooLarge,
    RequestTooComplex,
    RequestTooDeep,
)
from drs_filer.ga4gh.drs.server import (
    GetBulkAccessURL,
    GetBulkObjects,
    PostAccessURL,
    PostObject,
)
from drs_filer.utils import get_custom_config

# Methods of the operations that take objects, service info or roles, all of
# which need a token; the limit of FOCA applies to them, that of reads to all
# others
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH"})
# Controllers of the passport operations, by `operationId`
PASSPORT_OPERATIONS: dict[str, Callable[..., NoReturn]] = {
    "GetBulkAccessURL": GetBulkAccessURL,
    "GetBulkObjects": GetBulkObjects,
    "PostAccessURL": PostAccessURL,
    "PostObject": PostObject,
}
# Operation (`operationId`) of bulk requests
BULK_OPERATION = "OptionsBulkObject"
# Values that a bulk request may have besides the identifiers: the body, the
# list of identifiers and a few fields that the operation ignores
BULK_OTHER_VALUES = 10
# Maximum nesting of arrays and objects in JSON bodies: MongoDB supports 100
# levels, and validation is recursive, so that Python's recursion limit is
# reached at a few hundred. Each bundle in the `contents` of a bundle takes two
# levels, so objects can have about 30 levels of nested bundles
MAX_DEPTH = 64


def check_request() -> None:
    """Refuse request bodies beyond the limits before they are validated.

    Registered with `before_request`, after FOCA's checks of the token and the
    body size. Requests that no operation or other route serves are left to
    Flask, which refuses them without parsing their body.

    Raises:
        drs_filer.errors.exceptions.PassportOperationNotImplemented: The
            request is for a passport operation.
        drs_filer.errors.exceptions.PayloadTooLarge: The body of a request
            that reads or deletes is too large.
        drs_filer.errors.exceptions.RequestTooDeep: The JSON body is nested
            too deeply.
        drs_filer.errors.exceptions.BulkRequestTooLarge: The JSON body of a
            bulk request has too many values, and too many identifiers.
        drs_filer.errors.exceptions.RequestTooComplex: The JSON body of
            another request, or other fields of it, have too many values.
    """
    if request.url_rule is None:
        return
    found = match(request.path, request.method)
    operation = None if found is None else found.route.operation_id
    if operation in PASSPORT_OPERATIONS:
        PASSPORT_OPERATIONS[operation]()
    custom = get_custom_config()
    max_values = custom.requests.max_values
    if request.method not in WRITE_METHODS:
        _check_size(custom.requests.max_read_body_size)
        max_values = min(max_values, custom.bulk.max_request_length + BULK_OTHER_VALUES)
    try:
        _check_json(max_values)
    except RequestTooComplex:
        # Not if other fields have the values: fewer identifiers wouldn't help
        if operation == BULK_OPERATION and _too_many_ids(
            custom.bulk.max_request_length
        ):
            raise BulkRequestTooLarge from None
        raise


def _check_size(limit: int) -> None:
    """Refuse a body larger than a limit.

    Bodies with a declared size aren't read. Others (chunked) are read up to
    one byte more than the limit, unless FOCA has read them already, to the
    limit of all bodies; Connexion then gets what was read.

    Args:
        limit: Maximum size, in bytes.

    Raises:
        drs_filer.errors.exceptions.PayloadTooLarge: The body is larger.
    """
    size = request.content_length
    if size is None:
        request.max_content_length = limit + 1
        size = len(request.get_data())
    if size > limit:
        raise PayloadTooLarge


def _too_many_ids(maximum: int) -> bool:
    """Check whether a bulk request has more identifiers than allowed.

    Args:
        maximum: Maximum number of identifiers.

    Returns:
        Whether the parsed body has a list of more identifiers.
    """
    data = request.get_json(silent=True)
    object_ids = data.get("bulk_object_ids") if isinstance(data, dict) else None
    return isinstance(object_ids, list) and len(object_ids) > maximum


def _check_json(max_values: int) -> None:
    """Refuse a JSON body with too many values, or nested too deeply.

    Flask keeps the parsed body, so that Connexion doesn't parse it again.
    Bodies of other types, and invalid ones, are left to Connexion.

    Args:
        max_values: Maximum number of values.

    Raises:
        drs_filer.errors.exceptions.RequestTooDeep: The body is nested too
            deeply (also if it can't be parsed for that reason).
        drs_filer.errors.exceptions.RequestTooComplex: The body has too many
            values.
    """
    try:
        level: list[Any] = [request.get_json(silent=True)]
    except RecursionError:
        raise RequestTooDeep from None
    # Level by level, without recursion
    count = len(level)
    depth = 0
    while level:
        if count > max_values:
            raise RequestTooComplex
        parents = [value for value in level if isinstance(value, dict | list)]
        if parents:
            depth += 1
        if depth > MAX_DEPTH:
            raise RequestTooDeep
        level = [
            value
            for parent in parents
            for value in (parent.values() if isinstance(parent, dict) else parent)
        ]
        count += len(level)
