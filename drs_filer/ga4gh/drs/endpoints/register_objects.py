"""Controller for registering new DRS objects."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
import functools
import logging
from time import sleep
from typing import Any, NamedTuple

from foca.utils.logging import escape_log_value
from foca.utils.misc import generate_id
from pymongo.errors import DocumentTooLarge, DuplicateKeyError, OperationFailure

from drs_filer.errors.exceptions import (
    Conflict,
    Forbidden,
    InternalServerError,
    ObjectTooLarge,
)
from drs_filer.utils import get_collection, get_custom_config

logger = logging.getLogger(__name__)

# Internal fields of stored objects (not part of DRS, and not served, cf.
# `drs_filer.ga4gh.drs.server._served()`): who registered the object (the
# identifier of the user, or `None` without authentication), when, and when
# it last changed (replaced, or an access method deleted). Objects stored
# before objects had owners lack them
CREATED_BY = "_createdBy"
CREATED_AT = "_createdAt"
UPDATED_AT = "_updatedAt"
INTERNAL_FIELDS = (CREATED_BY, CREATED_AT, UPDATED_AT)
# Error codes of MongoDB for documents that are too large: to insert
# (`BSONObjectTooLarge`), and after an update or upsert
TOO_LARGE_CODES = frozenset({10334, 17419, 17420})


class Registration(NamedTuple):
    """Result of a registration.

    Attributes:
        id: Identifier of the object.
        stored_id: MongoDB identifier (`_id`) of the stored object.
        created: Whether the object was created (not replaced).
    """

    id: str
    stored_id: Any
    created: bool


def now() -> datetime:
    """Get the current time, for the timestamps of objects.

    Returns:
        Current time (UTC), to the millisecond, as MongoDB stores it.
    """
    time = datetime.now(UTC)
    return time.replace(microsecond=time.microsecond // 1000 * 1000)


def ends_millisecond[**P, R](func: Callable[P, R]) -> Callable[P, R]:
    """Decorate the controllers that store when objects are added or deleted.

    They return once the millisecond of the times they stored (cf. `now()`)
    is over (at most about a millisecond later), so that a request sent after
    their response starts in a later one. Otherwise, it would be refused, as
    requests that start in the millisecond of a stored time count as started
    before it (cf. `drs_filer.ga4gh.drs.permissions.check_started_after()`).

    Args:
        func: Controller.

    Returns:
        The controller, which waits before it returns (not if it fails).
    """

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        """Call the controller, then wait for the next millisecond.

        Args:
            *args: Positional arguments of the controller.
            **kwargs: Keyword arguments of the controller.

        Returns:
            The return value of the controller.
        """
        result = func(*args, **kwargs)
        # Once, not until the clock shows it, which may be set back meanwhile
        sleep((1000 - datetime.now(UTC).microsecond % 1000) / 1_000_000)
        return result

    return wrapper


@contextmanager
def _refuse_too_large() -> Iterator[None]:
    """Refuse objects that MongoDB can't store because of their size.

    PyMongo refuses most of them itself; MongoDB refuses those that exceed its
    limit by less than PyMongo's tolerance (16 KiB).

    Yields:
        Nothing.

    Raises:
        ObjectTooLarge: The object written in the context is too large.
    """
    try:
        yield
    except DocumentTooLarge:
        raise ObjectTooLarge from None
    except OperationFailure as error:
        if error.code in TOO_LARGE_CODES:
            raise ObjectTooLarge from None
        raise


@_refuse_too_large()
def register_object(
    data: dict[str, Any],
    object_id: str | None = None,
    created_by: str | None = None,
    stored_id: Any = None,
    allow_replace: bool = False,
    retries: int = 9,
    usable: Callable[[str], bool] = lambda _: True,
) -> Registration:
    """Register data object.

    The object is stored without `self_uri`, which is computed when it is
    served (cf. `drs_filer.ga4gh.drs.server.self_uri()`). New objects store
    who registered them and when; replaced objects keep these, and store
    when they were replaced.

    Args:
        data: Request object of type `DrsObjectRegister`.
        object_id: DRS object identifier. Auto-generated if not provided.
        created_by: Identifier of the user registering the object (`None`
            without authentication).
        stored_id: With `object_id`, the MongoDB identifier (`_id`) of the
            stored object to replace, as checked by the caller; only that
            object is replaced, not one registered again with the identifier
            meanwhile. `None` to add a new object.
        allow_replace: With `object_id` and without `stored_id`, whether an
            object stored with the identifier meanwhile may be replaced
            (e.g., without authentication); otherwise, the request is refused.
        retries: If `object_id` is not supplied, how many times should the
            generation of a random identifier and insertion into the database
            be retried in case of `DuplicateKeyError`s, or of identifiers that
            aren't `usable`.
        usable: Check of generated identifiers (e.g., whether roles can be
            stored for them); others are skipped before they are inserted.

    Returns:
        The identifier of the object, the MongoDB identifier of the stored
        object, and whether it was created.

    Raises:
        Conflict: The stored object to replace was deleted, or deleted and
            registered again, meanwhile.
        Forbidden: An object was registered with the identifier meanwhile,
            and may not be replaced (`allow_replace`).
        InternalServerError: No unique identifier could be generated.
        ObjectTooLarge: The object is larger than MongoDB can store.
    """
    db_collection = get_collection("objects")
    id_config = get_custom_config().objects.id

    # Add unique access identifiers for each access method
    if "access_methods" in data:
        data["access_methods"] = __add_access_ids(data=data["access_methods"])

    timestamp = now()
    internal = {CREATED_BY: created_by, CREATED_AT: timestamp, UPDATED_AT: timestamp}

    # Add or replace the object with the given identifier (PUT)
    if object_id is not None:
        data["id"] = object_id
        if stored_id is not None:
            _replace(data, stored_id, timestamp)
            return Registration(object_id, stored_id, created=False)
        try:
            # A copy, as `insert_one()` adds `_id`
            inserted = db_collection.insert_one({**data, **internal})
        except DuplicateKeyError:
            stored = db_collection.find_one({"id": object_id}, {"_id": True})
            if not allow_replace or stored is None:
                logger.info(
                    "Object '%s' not registered: registered meanwhile.",
                    escape_log_value(object_id),
                )
                raise Forbidden from None
            _replace(data, stored["_id"], timestamp)
            return Registration(object_id, stored["_id"], created=False)
        logger.info("Added object with id '%s'.", escape_log_value(object_id))
        return Registration(object_id, inserted.inserted_id, created=True)

    # Try to generate a unique identifier and insert the object (POST)
    for i in range(retries + 1):
        logger.debug("Trying to insert object: try %s", i)
        data["id"] = generate_id(charset=id_config.charset, length=id_config.length)
        if not usable(data["id"]):
            logger.warning(
                "Generated identifier '%s' skipped: roles can't be stored for it.",
                escape_log_value(data["id"]),
            )
            continue
        try:
            inserted = db_collection.insert_one({**data, **internal})
        except DuplicateKeyError:
            continue
        logger.info("Added object with id '%s'.", data["id"])
        return Registration(data["id"], inserted.inserted_id, created=True)

    logger.error(
        "Could not generate a unique identifier that roles can be stored for "
        "(check `custom.objects.id`, e.g., its length). Tried %s times.",
        retries + 1,
    )
    raise InternalServerError


def _kept_fields(stored_id: Any) -> dict[str, Any] | None:
    """Get the internal fields that replacing an object keeps.

    Args:
        stored_id: MongoDB identifier (`_id`) of the stored object.

    Returns:
        Who registered the object and when, as far as stored; `None` if the
        object was deleted.
    """
    stored = get_collection("objects").find_one(
        {"_id": stored_id}, {CREATED_BY: True, CREATED_AT: True}
    )
    if stored is None:
        return None
    return {
        field: stored[field] for field in (CREATED_BY, CREATED_AT) if field in stored
    }


def _replace(data: dict[str, Any], stored_id: Any, timestamp: datetime) -> None:
    """Replace a stored object, keeping who registered it and when.

    Args:
        data: The object, with its identifier.
        stored_id: MongoDB identifier (`_id`) of the stored object.
        timestamp: Time of the replacement.

    Raises:
        Conflict: The stored object was deleted, or deleted and registered
            again, meanwhile.
    """
    kept = _kept_fields(stored_id)
    matched = kept is not None and bool(
        get_collection("objects")
        .replace_one(
            filter={"_id": stored_id, "id": data["id"]},
            replacement={**data, **kept, UPDATED_AT: timestamp},
        )
        .matched_count
    )
    if not matched:
        logger.info(
            "Object '%s' not replaced: deleted or registered again meanwhile.",
            escape_log_value(data["id"]),
        )
        raise Conflict
    logger.info("Replaced object with id '%s'.", escape_log_value(data["id"]))


def __add_access_ids(
    data: list[dict[str, Any]],
    retries: int = 9,
) -> list[dict[str, Any]]:
    """Add access identifiers to posted access methods metadata.

    Args:
        data: List of access method metadata objects.
        retries: How many times the generation of a random identifier should
            be retried for each access method if it duplicates the identifier
            of an earlier access method of the same object.

    Returns:
        Access methods metadata complete with unique access identifiers.

    Raises:
        InternalServerError: No unique identifier was found for an access
            method within `retries + 1` attempts.
    """
    id_config = get_custom_config().access_methods.id
    access_ids: set[str] = set()
    for method in data:
        for _ in range(retries + 1):
            access_id = generate_id(charset=id_config.charset, length=id_config.length)
            if access_id not in access_ids:
                break
        else:
            logger.error(
                "Could not generate unique access identifier. Tried %s times.",
                retries + 1,
            )
            raise InternalServerError
        method["access_id"] = access_id
        access_ids.add(access_id)

    return data
