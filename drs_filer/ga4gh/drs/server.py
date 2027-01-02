"""Controllers for DRS endpoints."""

from contextlib import closing
import logging
import re
from typing import Any, NoReturn, cast
from urllib.parse import quote

import bson
from bson import ObjectId
from flask import request
from foca.errors import FieldError, InvalidFieldsProblem
from foca.security.access_control import (
    ResourceRole,
    get_current_claims,
    get_current_subject,
    is_permitted,
    is_permitted_for,
)
from foca.utils.logging import escape_log_value, log_traffic
from foca.utils.urls import get_resource_path

from drs_filer.errors.exceptions import (
    AccessMethodNotDeleted,
    AccessMethodNotFound,
    Conflict,
    Forbidden,
    InternalServerError,
    ObjectNotFound,
    PassportOperationNotImplemented,
    UnusableObjectId,
    URLNotFound,
)
from drs_filer.ga4gh.drs.access_urls import served_object
from drs_filer.ga4gh.drs.authorizations import (
    bulk_object_authorizations,
    object_authorizations,
    with_access_method_authorizations,
)
from drs_filer.ga4gh.drs.endpoints.register_objects import (
    INTERNAL_FIELDS,
    UPDATED_AT,
    Registration,
    ends_millisecond,
    now,
    register_object,
)
from drs_filer.ga4gh.drs.endpoints.service_info import (
    RegisterServiceInfo,
    drs_service_fields,
    invalidates_object_stats,
)
from drs_filer.ga4gh.drs.permissions import (
    abandon,
    claim,
    find_object,
    holds,
    is_reserved,
    is_usable_id,
    object_exists,
    own_object,
    recover,
    release,
    remove_roles,
    reserve,
    restore_roles,
    take_roles,
    unclaim,
)
from drs_filer.utils import get_collection, get_custom_config

logger = logging.getLogger(__name__)

# Page tokens of the object list (`ListDrsObjects()`): the database
# identifier (`_id`) of an object, as 24 hexadecimal digits, as the pattern of
# `pageToken` in the specification
PAGE_TOKEN = re.compile(r"[0-9a-f]{24}")
# Number of objects that the object list gets from MongoDB at a time, so that
# few objects beyond the end of a page are loaded if it ends early because of
# its size (`custom.objects.list.max_page_bytes`)
LIST_BATCH_SIZE = 10


def _request_body() -> dict[str, Any]:
    """Get the JSON body of the current request.

    Returns:
        Request body, validated by Connexion against the API specification.
    """
    return cast(dict[str, Any], request.json)


def self_uri(object_id: str) -> str:
    """Get the `self_uri` of an object: its DRS URI on the configured host.

    A hostname-based DRS URI, `drs://<hostname>/<id>`, of the host name of
    the config (`custom.drs.hostname`, not of the request, whose `Host`
    clients set), with the identifier percent-encoded, as DRS requires
    (the unreserved characters of URLs stay as they are, except in the
    identifiers `.` and `..`, which would be dot segments that clients
    remove when resolving the URI, RFC 3986, section 5.2.4).

    Args:
        object_id: Identifier of the object.

    Returns:
        The DRS URI of the object.

    Example:
        With `custom.drs.hostname: drs.example.org`, `self_uri("a:b")` is
        `drs://drs.example.org/a%3Ab`.
    """
    hostname = get_custom_config().drs.hostname
    encoded = quote(object_id, safe="")
    if encoded in {".", ".."}:
        encoded = encoded.replace(".", "%2E")
    return f"drs://{hostname}/{encoded}"


def _served(obj: dict[str, Any]) -> dict[str, Any]:
    """Get a stored object as it is served.

    Without the database's `_id` and the internal fields (who registered the
    object and when, cf. `INTERNAL_FIELDS`), and with the `self_uri` of the
    configured host (`self_uri()`), which isn't stored, and replaces the one
    that earlier versions stored (an HTTP URL, of the host of their config).

    Args:
        obj: Stored object.

    Returns:
        The object, as served.
    """
    hidden = {"_id", *INTERNAL_FIELDS}
    served = {key: value for key, value in obj.items() if key not in hidden}
    served["self_uri"] = self_uri(served["id"])
    return served


def _read(obj: dict[str, Any]) -> dict[str, Any]:
    """Get an object as the object reads serve it.

    Without access URLs while these need login (cf.
    `drs_filer.ga4gh.drs.access_urls.served_object()`), and with the
    authorization info of the access URLs in the access methods (cf.
    `drs_filer.ga4gh.drs.authorizations.with_access_method_authorizations()`).

    Args:
        obj: Object, as served (`_served()`).

    Returns:
        The object, as the object reads serve it.
    """
    return with_access_method_authorizations(served_object(obj))


@log_traffic
def ListDrsObjects(
    pageSize: int | None = None,
    pageToken: str | None = None,
) -> dict[str, Any]:
    """Get a page of the DRS objects.

    Objects are listed by their database identifier (`_id`), descending, and
    served as the object reads serve them (`_read()`). `_id`s are unique, so
    no object is skipped or listed twice; they start with the time of
    registration (in seconds), so the list is newest first, to the second
    (in the same second, and across the app instances and the database
    server, which generates the `_id`s of objects created by `PUT`, with
    clock skew, the order is arbitrary, but fixed). Objects whose `_id` isn't
    an `ObjectId` (not stored by DRS-Filer) aren't listed. Replacing an
    object (`PUT`) keeps
    its `_id`, so its place in the list. The page token is the `_id` of the
    last object of the previous page, as 24 hexadecimal digits
    (`PAGE_TOKEN`). Connexion checks it against the pattern of the
    specification (FOCA anchors `$` at the very end, so a trailing newline
    doesn't match), unless a patch of the specification drops the pattern,
    so it is checked again here. Pages also end before the object with which
    the stored objects would exceed `custom.objects.list.max_page_bytes`, so
    that pages of large objects stay small; they have at least one object.

    Args:
        pageSize: Maximum number of objects of the page; by default
            `custom.objects.list.default_page_size`, and at most
            `max_page_size`, to which larger values are reduced.
        pageToken: `nextPageToken` of the previous page.

    Returns:
        The page (`DrsObjectPage`): its objects, and `nextPageToken` unless it
        is the last page.

    Raises:
        foca.errors.InvalidFieldsProblem: The page token is malformed; the
            problem details don't quote it.
    """
    if pageToken is not None and not PAGE_TOKEN.fullmatch(pageToken):
        raise InvalidFieldsProblem(
            [
                FieldError(
                    detail="Must be the 'nextPageToken' of a page.",
                    code="pattern-mismatch",
                    parameter="pageToken",
                )
            ]
        )
    settings = get_custom_config().objects.list
    size = min(
        settings.default_page_size if pageSize is None else pageSize,
        settings.max_page_size,
    )
    # Only objects with `ObjectId`s, as DRS-Filer stores them: others (e.g.,
    # imported with other `_id`s) sort outside of them and would give tokens
    # that aren't `PAGE_TOKEN`s (see `docs/upgrading.md`)
    condition: dict[str, Any] = {"$type": "objectId"}
    if pageToken is not None:
        condition["$lt"] = ObjectId(pageToken)
    query = {"_id": condition}
    found: list[dict[str, Any]] = []
    total = 0
    page: dict[str, Any] = {}
    # One more than the page, to learn whether there is a next page
    cursor = (
        get_collection("objects")
        .find(query)
        .sort("_id", -1)
        .limit(size + 1)
        .batch_size(LIST_BATCH_SIZE)
    )
    with closing(cursor):
        for obj in cursor:
            total += len(bson.encode(obj))
            if len(found) == size or (found and total > settings.max_page_bytes):
                page["nextPageToken"] = str(found[-1]["_id"])
                break
            found.append(obj)
    page["objects"] = [_read(_served(obj)) for obj in found]
    return page


@log_traffic
def GetObject(object_id: str, expand: bool = False) -> dict[str, Any]:
    """Get DRS object.

    As the object reads serve it (`_read()`).

    Args:
        object_id: Identifier of DRS object to be retrieved.
        expand: Whether to expand nested bundles; ignored, as bundles are
            served as registered.

    Returns:
        DRS object as dictionary, JSONified if returned in app context.
    """
    return _read(_get_object(object_id))


def _get_object(object_id: str) -> dict[str, Any]:
    """Get DRS object, without logging the request (for other controllers).

    Args:
        object_id: Identifier of DRS object to be retrieved.

    Returns:
        DRS object as dictionary.

    Raises:
        drs_filer.errors.exceptions.ObjectNotFound: No object has the
            identifier.
    """
    db_collection = get_collection("objects")
    obj = db_collection.find_one({"id": object_id})
    if not obj:
        raise ObjectNotFound
    return _served(obj)


@log_traffic
def GetAccessURL(object_id: str, access_id: str) -> dict[str, Any]:
    """Get access URL of DRS object.

    Args:
        object_id: Identifier of DRS object to be retrieved.
        access_id: Identifier of method giving access to DRS object.

    Returns:
        Object with access information for DRS object, containing a URL and
        any relevant header information; response is JSONified if returned in
        app context.
    """
    obj = _get_object(object_id)
    # Access methods are optional (e.g., for bundles), and so are their
    # `access_url`s; access methods stored before #121 may lack `access_id`
    # (they can't be addressed, but don't break the lookup of the others)
    matches = [
        d for d in obj.get("access_methods", []) if d.get("access_id") == access_id
    ]
    if not matches:
        raise URLNotFound
    # Access IDs should be unique
    if len(matches) > 1:
        raise InternalServerError
    access_url = matches[0].get("access_url")
    if access_url is None:
        raise URLNotFound
    return access_url


@log_traffic
def GetServiceInfo() -> dict[str, Any]:
    """Show information about this service.

    Returns:
        Service info: the stored one, with the DRS fields that the app
        computes (`drs_service_fields()`).
    """
    service_info = RegisterServiceInfo()
    return {**service_info.get_service_info(), **drs_service_fields()}


@log_traffic
def PostServiceInfo() -> tuple[None, int, dict[str, Any]]:
    """Set information about this service.

    Returns:
        An empty 201 response with headers.
    """
    service_info = RegisterServiceInfo()
    headers = service_info.set_service_info_from_app_context(data=_request_body())
    return None, 201, headers


@log_traffic
@ends_millisecond
@invalidates_object_stats
def DeleteObject(object_id: str) -> str:
    """Delete DRS object, and reserve its identifier for its owners.

    The identifier is reserved before the object is deleted (cf.
    `drs_filer.ga4gh.drs.permissions.reserve()`): the owner roles stay on
    it, so that only the owners of the object, and admins, can register it
    again; the other roles are revoked. No roles are revoked after the
    deletion, so that those of an object registered again with the
    identifier meanwhile stay. Only the object stored before the request
    started is deleted. If deleting fails after the reservation (e.g., the
    database fails), the object stays, without its maintainers, and with a
    reservation that applies only once it is deleted.

    Args:
        object_id: Identifier of DRS object to be deleted.

    Returns:
        `object_id` of deleted object.

    Raises:
        drs_filer.errors.exceptions.ObjectNotFound: No object has the
            identifier (also if it was deleted meanwhile).
        drs_filer.errors.exceptions.Conflict: The object was registered
            (again) after the request started.
    """
    stored = find_object(object_id)
    if not reserve(object_id, stored["_id"]) or not _delete_stored(stored["_id"]):
        _vanished(object_id)
    logger.info(
        "Object '%s' deleted by '%s'; its identifier is reserved.",
        escape_log_value(object_id),
        escape_log_value(get_current_subject()),
    )
    return object_id


def _vanished(object_id: str) -> NoReturn:
    """Refuse a request whose object was deleted after it was looked up.

    Raises:
        drs_filer.errors.exceptions.Conflict: An object was registered again
            with the identifier meanwhile.
        drs_filer.errors.exceptions.ObjectNotFound: Otherwise.
    """
    if object_exists(object_id):
        logger.info(
            "Request on object '%s' refused: the object was registered again "
            "after the request started.",
            escape_log_value(object_id),
        )
        raise Conflict
    raise ObjectNotFound


def _delete_stored(stored_id: Any) -> bool:
    """Delete a stored object by its database identifier.

    Args:
        stored_id: MongoDB identifier (`_id`) of the object.

    Returns:
        Whether the object was deleted (not deleted meanwhile).
    """
    return bool(get_collection("objects").delete_one({"_id": stored_id}).deleted_count)


@log_traffic
def DeleteAccessMethod(object_id: str, access_id: str) -> str:
    """Delete DRS object's Access Method.

    Args:
        object_id: Identifier of DRS object to be deleted.
        access_id: Identifier of the access method to be deleted

    Returns:
        `access_id` of deleted object.

    Raises:
        drs_filer.errors.exceptions.ObjectNotFound: If the object doesn't
            exist.
        drs_filer.errors.exceptions.AccessMethodNotFound: If the object has
            no access method with the given identifier (also if it has no
            access methods, e.g., a bundle).
        drs_filer.errors.exceptions.AccessMethodNotDeleted: If attempting to
            delete the last remaining access method, i.e., if the object has
            no access method with another identifier.
        drs_filer.errors.exceptions.InternalServerError: If the access method
            could be deleted, but wasn't.
        drs_filer.errors.exceptions.Conflict: The object was registered
            (again) after the request started (cf.
            `drs_filer.ga4gh.drs.permissions.find_object()`).
    """
    db_collection = get_collection("objects")
    # Only the object stored before the request started, not one registered
    # again with the identifier meanwhile
    stored_id = find_object(object_id)["_id"]

    # One atomic update: the access method is removed only if the object
    # keeps an access method with another identifier, so that concurrent
    # deletions can't remove the last one
    del_access_methods = db_collection.update_one(
        filter={
            "_id": stored_id,
            "access_methods.access_id": access_id,
            "access_methods": {"$elemMatch": {"access_id": {"$ne": access_id}}},
        },
        update={
            "$pull": {
                "access_methods": {"access_id": access_id},
            },
            "$set": {UPDATED_AT: now()},
        },
    )
    if del_access_methods.modified_count:
        return access_id

    # Nothing deleted: find out why, from the current state of the object
    obj = db_collection.find_one({"_id": stored_id})
    if obj is None:
        _vanished(object_id)
    # Access methods are optional (e.g., for bundles), as in `GetAccessURL`
    access_ids = [m.get("access_id") for m in obj.get("access_methods", [])]
    if access_id not in access_ids:
        raise AccessMethodNotFound
    if all(other == access_id for other in access_ids):
        logger.error(
            "Will not delete only remaining access method for object: %s", object_id
        )
        raise AccessMethodNotDeleted
    # Deletable, but not deleted: the object changed between the update and
    # the read (e.g., a concurrent request), or the database failed
    logger.error(
        "Access method %s of object %s not deleted, though it could be",
        access_id,
        object_id,
    )
    raise InternalServerError


def _owned(registration: Registration) -> str:
    """Make the user registering a new object its owner.

    If the owner role can't be granted, the new object is deleted again.

    Args:
        registration: Result of the registration.

    Returns:
        Identifier of the object.
    """
    if registration.created:
        try:
            own_object(registration.id, registration.stored_id)
        except Exception:
            # Only the object added here, not one registered again meanwhile
            get_collection("objects").delete_one({"_id": registration.stored_id})
            remove_roles(registration.id)
            raise
    return registration.id


def _check_put(object_id: str, exists: bool, reserved: bool = False) -> bool:
    """Check whether the current user may add or replace an object (`PUT`).

    `PUT /objects/{object_id}` adds objects with the identifier of no object,
    or replaces the stored one, and doesn't enforce policies itself
    (`x-foca-access-control: false`), as the policies of the paths of objects
    are for their owners: stored objects may be replaced by users whom the
    policies allow the request (e.g., owners of the object, and admins), and
    so may reserved identifiers of deleted objects be registered again,
    with the owner roles left on them (cf.
    `drs_filer.ga4gh.drs.permissions.reserve()`); other new objects may be
    added only by users whom the policies allow to register objects
    (`POST /objects/register`, e.g., any authenticated user), also if a rule
    for the path of the object would allow the request. Without
    authentication (`disable_auth`), the request is allowed.

    Args:
        object_id: Identifier of the object.
        exists: Whether the object is stored.
        reserved: Whether the identifier of a deleted object is reserved
            (only if the object isn't stored).

    Returns:
        Whether an object stored by another request after the lookup
        (`exists` false) may be replaced (`allow_replace`): true without
        authentication, where anybody may replace any object, and for stored
        objects (where it doesn't matter, as these are replaced by their
        database identifier); false for new objects, so that an object
        registered meanwhile by another user gets `403` instead of being
        replaced.

    Raises:
        Forbidden: The user may not replace the stored object, or may not
            add a new one (or register a reserved identifier again).
    """
    # Only requests without authentication have no token
    if not get_current_claims():
        return True
    if exists:
        if is_permitted():
            return True
    elif reserved:
        if is_permitted():
            return False
    elif is_permitted_for(get_resource_path("objects", "register"), "POST"):
        return False
    logger.info(
        "Object '%s' not %s: '%s' may not %s it.",
        escape_log_value(object_id),
        "replaced" if exists else "added",
        escape_log_value(get_current_subject()),
        "replace" if exists else "add",
    )
    raise Forbidden


@log_traffic
@ends_millisecond
@invalidates_object_stats
def RegisterObject() -> str:
    """Register new DRS object.

    The user registering the object becomes its owner.

    Returns:
        Identifier of the registered object, generated by the app.
    """
    registration = register_object(
        data=_request_body(),
        created_by=get_current_subject(),
        usable=lambda object_id: is_usable_id(object_id) and not is_reserved(object_id),
    )
    _check_unreserved(registration, Conflict)
    return _owned(registration)


# Operations of the DRS specification that DRS-Filer doesn't implement.
# `log_traffic` logs neither request bodies nor parameters (but at `DEBUG`,
# the path), so the passports of the request bodies (credentials) aren't
# logged


@log_traffic
def PostObject(**kwargs: Any) -> NoReturn:
    """Get a DRS object with passports: not implemented.

    Args:
        **kwargs: Parameters and request body of the operation; ignored.

    Raises:
        drs_filer.errors.exceptions.PassportOperationNotImplemented: Always.
    """
    raise PassportOperationNotImplemented


@log_traffic
def PostAccessURL(**kwargs: Any) -> NoReturn:
    """Get the access URL of a DRS object with passports: not implemented.

    Args:
        **kwargs: Parameters and request body of the operation; ignored.

    Raises:
        drs_filer.errors.exceptions.PassportOperationNotImplemented: Always.
    """
    raise PassportOperationNotImplemented


@log_traffic
def GetBulkObjects(**kwargs: Any) -> NoReturn:
    """Get several DRS objects, with passports: not implemented.

    Args:
        **kwargs: Parameters and request body of the operation; ignored.

    Raises:
        drs_filer.errors.exceptions.PassportOperationNotImplemented: Always.
    """
    raise PassportOperationNotImplemented


@log_traffic
def GetBulkAccessURL(**kwargs: Any) -> NoReturn:
    """Get the access URLs of several DRS objects, with passports: not implemented.

    Args:
        **kwargs: Parameters and request body of the operation; ignored.

    Raises:
        drs_filer.errors.exceptions.PassportOperationNotImplemented: Always.
    """
    raise PassportOperationNotImplemented


@log_traffic
def OptionsObject(object_id: str) -> dict[str, Any]:
    """Get the authorization info of a DRS object.

    How to authorize `GetObject` (cf.
    `drs_filer.ga4gh.drs.authorizations.object_authorizations()`).

    Args:
        object_id: Identifier of the DRS object.

    Returns:
        `Authorizations` of the object, JSONified if returned in app context.
    """
    return object_authorizations(object_id)


@log_traffic
def OptionsBulkObject() -> dict[str, Any]:
    """Get the authorization info of several DRS objects.

    How to authorize `GetObject` for each (cf.
    `drs_filer.ga4gh.drs.authorizations.bulk_object_authorizations()`).

    Returns:
        Summary, unresolved identifiers and `Authorizations` of the
        resolved objects, JSONified if returned in app context.
    """
    return bulk_object_authorizations(_request_body())


@log_traffic
@ends_millisecond
@invalidates_object_stats
def PutObject(object_id: str) -> str:
    """Add/replace DRS object with a user-supplied ID.

    Users who may register objects (`POST /objects/register`; by default,
    any authenticated user) may add an object with the identifier of no
    object, and become its owner; only those that the policies allow
    (owners of the object and admins, by default) may replace it, or
    register the reserved identifier of a deleted object again, as its
    last owners and admins (cf. `_check_put()`); they own the new object
    alone.

    Args:
        object_id: Identifier of DRS object to be created/updated.

    Returns:
        Identifier of created/updated DRS object.

    Raises:
        drs_filer.errors.exceptions.UnusableObjectId: The identifier of a new
            object can't be stored in roles (e.g., with commas).
        drs_filer.errors.exceptions.Conflict: The object checked was deleted,
            or deleted and registered again, meanwhile.
        drs_filer.errors.exceptions.Forbidden: The user may not replace the
            object, or may not add it, or it was registered meanwhile.
    """
    stored = get_collection("objects").find_one({"id": object_id}, {"_id": True})
    exists = stored is not None
    # Looked up after the object: deleting an object reserves the identifier
    # first, so that one of them is found
    reserved = not exists and is_reserved(object_id)
    if reserved:
        # Former owners get their roles back from a request that stopped
        recover(object_id)
    allow_replace = _check_put(object_id, exists, reserved)
    if not exists and not is_usable_id(object_id):
        logger.info(
            "Object '%s' not added: unusable identifier.", escape_log_value(object_id)
        )
        raise UnusableObjectId
    if not reserved:
        # Only the object checked may be replaced, not one registered again
        # with the identifier meanwhile
        registration = register_object(
            data=_request_body(),
            object_id=object_id,
            created_by=get_current_subject(),
            stored_id=stored["_id"] if stored is not None else None,
            allow_replace=allow_replace,
        )
        _check_unreserved(registration, Forbidden)
        return _owned(registration)
    return _reuse(object_id)


def _check_unreserved(registration: Registration, error: type[Exception]) -> None:
    """Check that a new object's identifier wasn't reserved before it was added.

    The identifier is looked up before the object is inserted; a deletion of
    an object with it in between (e.g., of a generated identifier) reserves
    it, and the new object is then deleted again.

    Args:
        registration: Result of the registration.
        error: Exception to raise if the identifier is reserved.

    Raises:
        Exception: `error`, if the identifier is reserved.
    """
    if registration.created and is_reserved(registration.id):
        get_collection("objects").delete_one({"_id": registration.stored_id})
        logger.info(
            "Object '%s' not added: its identifier was reserved meanwhile.",
            escape_log_value(registration.id),
        )
        raise error


def _reuse(object_id: str) -> str:
    """Register a reserved identifier again (cf. `PutObject()`).

    One request at a time: it claims the reservation, takes the roles of the
    former owners (stored with the claim), stores and owns the new object,
    and releases the reservation. Every step that changes roles first checks
    that the request still holds its claim (cf.
    `drs_filer.ga4gh.drs.permissions.holds()`); FOCA's role writes can't be
    conditioned on it, so a claim that expires within microseconds of that
    check isn't caught. On failure, the roles are restored and the claim
    given up.

    Args:
        object_id: Identifier of the object.

    Returns:
        Identifier of the object.

    Raises:
        drs_filer.errors.exceptions.Forbidden: Another request claimed the
            identifier, registered it, or deleted it again after the request
            started.
        drs_filer.errors.exceptions.Conflict: The request lost its claim
            (e.g., after `CLAIM_TIMEOUT`).
    """
    claimed = claim(object_id)
    # Also refused if an object was registered with the identifier after the
    # claimed reservation (e.g., when a late deletion renewed it)
    if claimed is None or object_exists(object_id):
        if claimed is not None:
            unclaim(object_id, claimed)
        logger.info(
            "Object '%s' not added: registered again by another request.",
            escape_log_value(object_id),
        )
        raise Forbidden
    roles: list[ResourceRole] = []
    registered = None
    try:
        # The former owners lose their roles before the object is stored, so
        # that they have none on it
        taken = take_roles(object_id, claimed)
        if taken is None:
            raise Conflict
        roles = taken
        registered = register_object(
            data=_request_body(),
            object_id=object_id,
            created_by=get_current_subject(),
        )
        if not holds(object_id, claimed):
            get_collection("objects").delete_one({"_id": registered.stored_id})
            logger.info(
                "Object '%s' not added: its claim was lost.",
                escape_log_value(object_id),
            )
            raise Conflict
        owned = _owned(registered)
        # Deleted meanwhile (e.g., by an admin), while it was owned: the
        # identifier stays reserved for the former owners
        if not get_collection("objects").count_documents(
            {"_id": registered.stored_id}, limit=1
        ):
            restore_roles(object_id, claimed, roles)
            unclaim(object_id, claimed)
            return owned
    except Exception as error:
        # Another object was stored meanwhile (FOCA's `Forbidden` of granting
        # the owner is raised after the object was stored): the roles would
        # apply to that object, so they stay with the claim, for recovery
        # once no object exists (e.g., one of a request that lost its claim)
        if registered is None and isinstance(error, Forbidden):
            abandon(object_id, claimed)
            raise
        try:
            # Not stored, or deleted again as it couldn't be owned: the
            # identifier stays reserved for the former owners
            restore_roles(object_id, claimed, roles)
        finally:
            unclaim(object_id, claimed)
        raise
    release(object_id, claimed)
    return owned
