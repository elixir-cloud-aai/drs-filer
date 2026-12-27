"""Roles on objects: owners, maintainers and the permission controllers.

As for tools in TRS-Filer and services in Cloud Registry: any authenticated
user may register objects and becomes their owner; roles on objects
(`security.access_control.resource_roles`: `owner` and `maintainer`) are
granted to users (by their identifier, the `sub` claim namespaced by its
issuer) and to groups (values of the group claim), and objects that a
service client registers are owned by the client, with FOCA's resource
ownership helpers, which keep the last owner of an object (`409 Conflict`)
and log changes of roles. What each role may do is decided by the policies
in `config.yaml` (`security.access_control.policies`), which FOCA enforces;
subjects with the role `admin` may do everything.

The permission controllers are FOCA's ready-made ones
(`foca.security.access_control.ownership_server`), with a check that the
object exists, so that admins can grant the first owner of objects stored
before objects had owners, and that roles left on deleted objects aren't
managed.

Deleting an object reserves its identifier (`reserve()`): a record in the
collection `RESERVATIONS` holds the identifier and the time of the deletion,
and the owner roles of the object stay on its path, so that only its last
owners (users, groups and service clients), and admins, can register the
identifier again, as FOCA's enforcement of the policy for replacing objects
decides (cf. `drs_filer.ga4gh.drs.server._check_put()`). Requests act only
on objects stored before they started (`check_started_after()`), so that
requests authorized for a deleted object don't act on one registered again
with the identifier.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
import logging
from typing import Any, NamedTuple
from uuid import uuid4

from flask import has_request_context, request
from foca.security.access_control import (
    ResourceRole,
    add_owner,
    add_resource_role,
    get_current_claims,
    get_current_subject,
    list_roles,
    ownership_server,
    remove_resource,
    remove_resource_role,
)
from foca.security.access_control.foca_casbin_adapter.casbin_rule import (
    validate_rule_value,
)
from foca.utils.logging import escape_log_value
from foca.utils.urls import get_resource_path

from drs_filer.errors.exceptions import Conflict, Forbidden, ObjectNotFound
from drs_filer.ga4gh.drs.endpoints.register_objects import CREATED_AT, now
from drs_filer.utils import get_collection

logger = logging.getLogger(__name__)

# Collection of the identifiers of deleted objects, with the time of their
# deletion (`reserve()`)
RESERVATIONS = "deleted_objects"
# How long a claim on a reserved identifier holds (`claim()`): longer than
# any request
CLAIM_TIMEOUT = timedelta(minutes=5)
# Role that stays on reserved identifiers (`reserve()`)
OWNER = "owner"
# Key of the WSGI environment of a request with the time it started (per
# request, unlike `flask.g`, which nested requests of tests share)
_STARTED = "drs_filer.request_started"


def object_path(object_id: str) -> str:
    """Get the resource path of an object, i.e., the path roles are granted on.

    Args:
        object_id: Object identifier.

    Returns:
        Request path of the object, including the base path of the API
        (e.g., `/ga4gh/drs/v1/objects/abc123`).

    Raises:
        ValueError: The identifier can't be part of a resource path (cf.
            FOCA's `get_resource_path()`).
    """
    return get_resource_path("objects", object_id)


def is_usable_id(object_id: str) -> bool:
    """Check whether roles can be granted on an object with an identifier.

    Args:
        object_id: Object identifier.

    Returns:
        Whether the path of the object is a valid resource of roles: not a
        wildcard or dot segment of policy rules, and a valid value of policy
        rules (e.g., without commas or line breaks).
    """
    try:
        validate_rule_value(object_path(object_id))
    except ValueError:
        return False
    return True


def is_reserved(object_id: str) -> bool:
    """Check whether the identifier of a deleted object is reserved.

    Args:
        object_id: Object identifier.

    Returns:
        Whether an object with the identifier was deleted (and its
        identifier not registered again since).
    """
    reservations = get_collection(RESERVATIONS)
    return reservations.count_documents({"id": object_id}, limit=1) > 0


def reserve(object_id: str, stored_id: Any) -> bool:
    """Reserve the identifier of an object about to be deleted.

    Each reservation gets a generation of its own, which a new reservation
    of the identifier replaces (a claim on the earlier one then can't
    release it, cf. `release()`). The reservation is written first; then
    the roles other than `owner` (maintainers) are revoked, so that a
    failure leaves them their role, and a retry completes it. The owner
    roles stay on the path of the object, for its owners to register the
    identifier again. Call this before deleting the object, so that
    requests find either the object or the reservation.

    Nothing changes if the object was deleted meanwhile, so that a request
    authorized for it doesn't touch an object registered again with the
    identifier. FOCA's role writes can't be conditioned on the object, so an
    object registered again between this check and the revocation
    (microseconds) would lose its maintainers.

    Args:
        object_id: Object identifier.
        stored_id: MongoDB identifier (`_id`) of the object to delete.

    Returns:
        Whether the identifier was reserved; `False` if the object was
        deleted meanwhile.
    """
    if not get_collection("objects").count_documents({"_id": stored_id}, limit=1):
        return False
    get_collection(RESERVATIONS).update_one(
        {"id": object_id},
        {"$set": {"deleted_at": now(), "generation": uuid4().hex}},
        upsert=True,
    )
    path = object_path(object_id)
    for role in list_roles(path):
        if role.role != OWNER:
            remove_resource_role(
                subject=role.subject,
                role=role.role,
                resource=path,
                subject_type=role.subject_type,
            )
    return True


class Claim(NamedTuple):
    """Claim on a reserved identifier (cf. `claim()`).

    Attributes:
        token: Token of the claim.
        generation: Generation of the claimed reservation.
        roles: Roles of the former owners that an earlier claim of a request
            that stopped took (cf. `take_roles()`).
    """

    token: str
    generation: str | None
    roles: list[ResourceRole]


def _stored_roles(document: dict[str, Any]) -> list[ResourceRole]:
    """Get the roles stored with a claim of a reservation.

    Args:
        document: The reservation.

    Returns:
        The roles.
    """
    return [ResourceRole(**role) for role in document.get("roles", [])]


def claim(object_id: str) -> Claim | None:
    """Claim a reserved identifier, before registering it again.

    Only one request at a time may register a reserved identifier again, so
    that the others don't revoke the roles of its new object (cf.
    `take_roles()`). Claims older than `CLAIM_TIMEOUT` (of requests that
    stopped before they released or gave up their claim) may be taken over,
    with the roles they took. Only a reservation of a deletion before the
    current request started may be claimed (cf. `started_before()`), as the
    request was authorized against the roles of an earlier one.

    Args:
        object_id: Object identifier.

    Returns:
        The claim, to release it (cf. `release()`, `unclaim()`); `None` if
        the identifier isn't reserved (any more), another request claimed
        it, or it was deleted again after the request started.
    """
    token = uuid4().hex
    claimed = get_collection(RESERVATIONS).find_one_and_update(
        {
            "id": object_id,
            "deleted_at": {"$lt": _started_ms()},
            "$or": [
                {"claim": {"$exists": False}},
                {"claimed_at": {"$lt": now() - CLAIM_TIMEOUT}},
            ],
        },
        {"$set": {"claim": token, "claimed_at": now()}},
    )
    if claimed is None:
        return None
    return Claim(token, claimed.get("generation"), _stored_roles(claimed))


def recover(object_id: str) -> None:
    """Restore the roles that a stopped request took from a reserved identifier.

    A request that stopped (e.g., a pod killed) while it registered a
    reserved identifier again leaves its claim, with the roles of the former
    owners it took (cf. `take_roles()`). Once the claim has expired, and no
    object was registered, the roles are restored on the identifier, so that
    the former owners can register it again, and the claim is removed. The
    expired claim is taken over first, so that no other request claims the
    identifier while the roles are restored; if an object exists, the claim
    is left as it was (cf. `abandon()`).

    Args:
        object_id: Object identifier.
    """
    reservations = get_collection(RESERVATIONS)
    token = uuid4().hex
    stale = reservations.find_one_and_update(
        {
            "id": object_id,
            "claimed_at": {"$lt": now() - CLAIM_TIMEOUT},
            "roles": {"$exists": True},
        },
        {"$set": {"claim": token, "claimed_at": now()}},
    )
    if stale is None:
        return
    claimed = Claim(token, stale.get("generation"), _stored_roles(stale))
    if object_exists(object_id):
        abandon(object_id, claimed)
        return
    path = object_path(object_id)
    for role in claimed.roles:
        add_resource_role(
            subject=role.subject,
            role=role.role,
            resource=path,
            subject_type=role.subject_type,
        )
    unclaim(object_id, claimed)
    logger.warning(
        "Roles on reserved identifier '%s' restored: a request that registered "
        "it again stopped.",
        escape_log_value(object_id),
    )


def holds(object_id: str, claimed: Claim) -> bool:
    """Check that the current request still holds its claim.

    A claim held longer than `CLAIM_TIMEOUT` may have been taken over, or
    recovered (cf. `recover()`): the request then touches no roles.

    Args:
        object_id: Object identifier.
        claimed: The claim.

    Returns:
        Whether the claim is still the request's.
    """
    reservations = get_collection(RESERVATIONS)
    return (
        reservations.count_documents({"id": object_id, "claim": claimed.token}, limit=1)
        > 0
    )


def unclaim(object_id: str, claimed: Claim) -> None:
    """Give up a claim on a reserved identifier (cf. `claim()`).

    Args:
        object_id: Object identifier.
        claimed: The claim.
    """
    get_collection(RESERVATIONS).update_one(
        {"id": object_id, "claim": claimed.token},
        {"$unset": {"claim": "", "claimed_at": "", "roles": ""}},
    )


def abandon(object_id: str, claimed: Claim) -> None:
    """Give up a claim, but keep the roles stored with it, for recovery.

    The claim counts as expired, so that the next request for the identifier
    restores the roles once no object exists (cf. `recover()`). For a
    request that couldn't store its object because another one was stored
    meanwhile (e.g., by a request that lost its claim and deletes it again).

    Args:
        object_id: Object identifier.
        claimed: The claim.
    """
    get_collection(RESERVATIONS).update_one(
        {"id": object_id, "claim": claimed.token},
        {"$set": {"claimed_at": datetime.fromtimestamp(0, UTC)}},
    )


def release(object_id: str, claimed: Claim) -> None:
    """Release the reserved identifier of an object registered again.

    Only the claimed generation of the reservation is removed, not one of a
    later deletion of the new object, whose claim is given up instead.

    Args:
        object_id: Object identifier.
        claimed: The claim (cf. `claim()`).
    """
    reservations = get_collection(RESERVATIONS)
    released = reservations.delete_one(
        {"id": object_id, "claim": claimed.token, "generation": claimed.generation}
    )
    if not released.deleted_count:
        unclaim(object_id, claimed)
        return
    logger.info(
        "Reserved identifier '%s' registered again by '%s'.",
        escape_log_value(object_id),
        escape_log_value(get_current_subject()),
    )


def take_roles(object_id: str, claimed: Claim) -> list[ResourceRole] | None:
    """Revoke the roles left on a reserved identifier, before it is reused.

    So that the former owners have no role on the new object, not even
    until its owner is granted (cf. `own_object()`). The roles are stored
    with the claim first, so that they can be restored if the request stops
    (cf. `recover()`); they include those of a claim taken over.

    Args:
        object_id: Object identifier.
        claimed: The claim of the request (cf. `claim()`).

    Returns:
        The revoked roles, to restore if the new object can't be stored
        (cf. `restore_roles()`); `None` if the request lost its claim, and
        nothing was revoked.
    """
    path = object_path(object_id)
    roles = list(dict.fromkeys([*claimed.roles, *list_roles(path)]))
    stored = get_collection(RESERVATIONS).update_one(
        {"id": object_id, "claim": claimed.token},
        {"$set": {"roles": [role._asdict() for role in roles]}},
    )
    if not stored.matched_count:
        return None
    remove_resource(path)
    return roles


def restore_roles(object_id: str, claimed: Claim, roles: list[ResourceRole]) -> None:
    """Restore the roles left on a reserved identifier (cf. `take_roles()`).

    Only while the request holds its claim (cf. `holds()`).

    Args:
        object_id: Object identifier.
        claimed: The claim of the request.
        roles: Roles to restore.
    """
    if not holds(object_id, claimed):
        return
    path = object_path(object_id)
    for role in roles:
        add_resource_role(
            subject=role.subject,
            role=role.role,
            resource=path,
            subject_type=role.subject_type,
        )


def record_request_start() -> None:
    """Record when a request started, before its policies are enforced.

    Registered with `before_request`, so that the time precedes FOCA's
    enforcement of the policies, which happens when the operation is called.
    """
    request.environ[_STARTED] = datetime.now(UTC)


def request_started() -> datetime:
    """Get when the current request started (cf. `record_request_start()`).

    Returns:
        Time the request started; the current time if it wasn't recorded
        (outside requests of the app).
    """
    started: datetime | None = (
        request.environ.get(_STARTED) if has_request_context() else None
    )
    return started or datetime.now(UTC)


def _started_ms() -> datetime:
    """Get when the current request started, to the millisecond.

    Returns:
        The time the request started (cf. `request_started()`), rounded down
        to the millisecond, the precision of the times MongoDB stores; a time
        stored in the same millisecond counts as later, on the safe side.
    """
    started = request_started()
    return started.replace(microsecond=started.microsecond // 1000 * 1000)


def check_started_after(object_id: str, stored: dict[str, Any]) -> None:
    """Check that an object was stored before the current request started.

    Otherwise, the request was authorized for an object deleted meanwhile,
    not for the one registered again with the identifier. Objects registered
    in the millisecond the request started count as later (cf.
    `_started_ms()`). Objects stored without the time they were registered
    (before it was stored) count as older than any request.

    Args:
        object_id: Object identifier.
        stored: The stored object, with the time it was registered.

    Raises:
        Conflict: The object was registered after the request started.
    """
    created = stored.get(CREATED_AT)
    if created is None:
        return
    # MongoDB returns times without time zone, in UTC
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    if created >= _started_ms():
        logger.info(
            "Request on object '%s' refused: the object was registered again "
            "after the request started.",
            escape_log_value(object_id),
        )
        raise Conflict


def find_object(object_id: str) -> dict[str, Any]:
    """Find the stored object that the current request may act on.

    Args:
        object_id: Object identifier.

    Returns:
        Database identifier (`_id`) and time of registration of the object.

    Raises:
        ObjectNotFound: No object has the identifier.
        Conflict: The object was registered after the request started (cf.
            `check_started_after()`).
    """
    stored = get_collection("objects").find_one(
        {"id": object_id}, {"_id": True, CREATED_AT: True}
    )
    if stored is None:
        raise ObjectNotFound
    check_started_after(object_id, stored)
    return stored


def object_exists(object_id: str) -> bool:
    """Check whether an object with an identifier is stored.

    Args:
        object_id: Object identifier.

    Returns:
        Whether the object is stored.
    """
    return get_collection("objects").count_documents({"id": object_id}, limit=1) > 0


def own_object(object_id: str, stored_id: Any) -> None:
    """Make the subject of the current request owner of a new object.

    Roles left on the identifier (e.g., the owner roles of a reserved
    identifier, or roles granted by a concurrent request) are revoked first,
    as they don't apply to the new object.
    Nothing is granted to requests without a subject, which only happen when
    authentication is disabled (see "Running without authentication" in
    `docs/development.md`). If the object was deleted meanwhile (and maybe
    registered again with the identifier), the role granted here is revoked
    again.

    Args:
        object_id: Object identifier.
        stored_id: MongoDB identifier (`_id`) of the new object.

    Raises:
        ValueError: The role can't be stored, e.g., for identifiers with
            commas (cf. `is_usable_id()`).
    """
    subject = get_current_subject()
    if subject is None:
        return
    path = object_path(object_id)
    remove_resource(path)
    # The owner is the subject the request is attributed to: the user, or a
    # service client of `security.auth.service_clients` (or the user it acts
    # for)
    owner = add_owner(path)
    if not get_collection("objects").count_documents({"_id": stored_id}, limit=1):
        remove_resource_role(
            subject=owner.subject,
            role=owner.role,
            resource=path,
            subject_type=owner.subject_type,
        )


def remove_roles(object_id: str) -> None:
    """Revoke all roles granted on a new object whose registration failed.

    Args:
        object_id: Object identifier.
    """
    remove_resource(object_path(object_id))
    logger.warning(
        "All roles on object '%s' revoked: its registration failed.",
        escape_log_value(object_id),
    )


def _call(controller: Callable[..., Any], object_id: str, **kwargs: Any) -> Any:
    """Call a role controller of FOCA with the existence check of an object.

    The request acts only on the object stored before it started, not on
    one registered again with the identifier meanwhile (cf.
    `find_object()`): FOCA's controllers revoke a role granted after that
    object was deleted again, as the existence check is bound to its
    database identifier (`_id`). Roles left on reserved identifiers (cf.
    `reserve()`) aren't managed here.

    Args:
        controller: Controller of `foca.security.access_control.ownership_server`.
        object_id: Object identifier.
        **kwargs: Further arguments that Connexion passes (path parameters,
            the request body as `body`).

    Returns:
        Response of the controller.

    Raises:
        Forbidden: Authentication is disabled (`disable_auth`): roles can't be
            managed without users, and FOCA's controllers refuse requests on
            which policies aren't enforced.
        ObjectNotFound: No object has the identifier.
        Conflict: The object was registered after the request started.
    """
    # Only requests without authentication have no token
    if not get_current_claims():
        logger.info("Roles on objects not managed: authentication is disabled.")
        raise Forbidden
    stored_id = find_object(object_id)["_id"]
    objects = get_collection("objects")
    return controller(
        exists=lambda: objects.count_documents({"_id": stored_id}, limit=1) > 0,
        **kwargs,
    )


# GET /objects/{object_id}/permissions
def GetObjectPermissions(object_id: str, **kwargs: Any) -> list[dict[str, str]]:
    """List the roles granted on an object.

    See FOCA's `getResourceRoles()`.

    Args:
        object_id: Object identifier.
        **kwargs: Further arguments that Connexion passes.

    Returns:
        Subject type, subject and role of each role granted on the object.
    """
    roles: list[dict[str, str]] = _call(
        ownership_server.getResourceRoles, object_id, **kwargs
    )
    return roles


# PUT /objects/{object_id}/permissions/users/{userId}
def PutObjectPermission(object_id: str, **kwargs: Any) -> dict[str, str]:
    """Grant a user a role on an object, replacing any other role.

    See FOCA's `putUserRole()`.

    Args:
        object_id: Object identifier.
        **kwargs: Further arguments that Connexion passes (`userId`, `body`).

    Returns:
        Subject type (`user`), user identifier and granted role.
    """
    role: dict[str, str] = _call(ownership_server.putUserRole, object_id, **kwargs)
    return role


# DELETE /objects/{object_id}/permissions/users/{userId}
def DeleteObjectPermission(object_id: str, **kwargs: Any) -> str:
    """Revoke the roles of a user on an object.

    See FOCA's `deleteUserRole()`.

    Args:
        object_id: Object identifier.
        **kwargs: Further arguments that Connexion passes (`userId`).

    Returns:
        User identifier.
    """
    user: str = _call(ownership_server.deleteUserRole, object_id, **kwargs)
    return user


# PUT /objects/{object_id}/permissions/groups/{group}
def PutObjectGroupPermission(object_id: str, **kwargs: Any) -> dict[str, str]:
    """Grant a group a role on an object, replacing any other role.

    See FOCA's `putGroupRole()`: owners may only grant roles to groups they
    are members of, admins to any group.

    Args:
        object_id: Object identifier.
        **kwargs: Further arguments that Connexion passes (`group`, `body`).

    Returns:
        Subject type (`group`), group and granted role.
    """
    role: dict[str, str] = _call(ownership_server.putGroupRole, object_id, **kwargs)
    return role


# DELETE /objects/{object_id}/permissions/groups/{group}
def DeleteObjectGroupPermission(object_id: str, **kwargs: Any) -> str:
    """Revoke the roles of a group on an object.

    See FOCA's `deleteGroupRole()`.

    Args:
        object_id: Object identifier.
        **kwargs: Further arguments that Connexion passes (`group`).

    Returns:
        The group.
    """
    group: str = _call(ownership_server.deleteGroupRole, object_id, **kwargs)
    return group
