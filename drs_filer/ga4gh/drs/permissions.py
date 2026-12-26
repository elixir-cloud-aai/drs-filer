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
before objects had owners.
"""

from collections.abc import Callable
import logging
from typing import Any

from foca.security.access_control import (
    add_owner,
    get_current_claims,
    get_current_subject,
    ownership_server,
    remove_resource,
    remove_resource_role,
)
from foca.security.access_control.foca_casbin_adapter.casbin_rule import (
    validate_rule_value,
)
from foca.utils.logging import escape_log_value
from foca.utils.urls import get_resource_path

from drs_filer.errors.exceptions import Forbidden
from drs_filer.utils import get_collection

logger = logging.getLogger(__name__)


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


def object_exists(object_id: str) -> bool:
    """Check whether an object exists.

    Args:
        object_id: Object identifier.

    Returns:
        Whether the object is stored.
    """
    return get_collection("objects").count_documents({"id": object_id}, limit=1) > 0


def own_object(object_id: str, stored_id: Any) -> None:
    """Make the subject of the current request owner of a new object.

    Roles left on the identifier (e.g., if revoking those of a deleted object
    failed) are revoked first, as they don't apply to the new object.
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
    """Revoke all roles granted on an object, e.g., when it is deleted.

    Args:
        object_id: Object identifier.
    """
    if remove_resource(object_path(object_id)):
        logger.info(
            "All roles on object '%s' revoked by '%s'.",
            escape_log_value(object_id),
            escape_log_value(get_current_subject()),
        )


def _call(controller: Callable[..., Any], object_id: str, **kwargs: Any) -> Any:
    """Call a role controller of FOCA with the existence check of an object.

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
    """
    # Only requests without authentication have no token
    if not get_current_claims():
        logger.info("Roles on objects not managed: authentication is disabled.")
        raise Forbidden
    return controller(exists=lambda: object_exists(object_id), **kwargs)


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
