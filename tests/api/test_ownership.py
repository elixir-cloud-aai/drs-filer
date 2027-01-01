"""App tests of roles on objects: owners, maintainers, groups and admins.

As for tools in TRS-Filer: any authenticated user registers objects and
becomes their owner; owners replace and delete them, delete their access
methods and manage their roles; maintainers delete access methods; admins
do everything, and alone list the objects and post the service info (see
"Roles on objects" in `docs/access-control.md`). The app is created from
`config.yaml` and the test overlay, whose identity provider is mocked (see
`tests/conftest.py`).
"""

from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from typing import Any
from urllib.parse import quote

from flask.testing import FlaskClient
from pymongo import MongoClient
from pymongo.collection import Collection
import pytest
import yaml

from drs_filer.app import create_app
from drs_filer.ga4gh.drs import permissions, server
from drs_filer.ga4gh.drs.endpoints import register_objects
from drs_filer.ga4gh.drs.endpoints.register_objects import (
    CREATED_AT,
    CREATED_BY,
    UPDATED_AT,
)
from drs_filer.utils import DB
from tests.api.test_auth import NOAUTH_OVERLAY, _docs_example
from tests.conftest import (
    ADMIN,
    ADMIN_GROUP,
    COLLEAGUE,
    EDITOR,
    GROUP_CLAIM,
    ISSUER,
    USER,
    USERS_GROUP,
    make_headers,
    namespaced,
)
from tests.mock_data import API, SERVICE_INFO, body, drs_object

OBJECTS = f"{API}/objects"
# Another user, without a role on the objects of the tests and in no group
STRANGER = "mallory@example.org"
# Internal fields of stored objects, never served
INTERNAL_FIELDS = (CREATED_BY, CREATED_AT, UPDATED_AT)


def _user_path(object_id: str, user: str) -> str:
    """Get the path of the role of a user on an object.

    Args:
        object_id: Object identifier.
        user: User (its `sub` claim, namespaced here).

    Returns:
        Path of the role, with the namespaced user encoded.
    """
    subject = quote(namespaced(user), safe="")
    return f"{OBJECTS}/{object_id}/permissions/users/{subject}"


def _group_path(object_id: str, group: str) -> str:
    """Get the path of the role of a group on an object.

    Args:
        object_id: Object identifier.
        group: Group (a value of the group claim).

    Returns:
        Path of the role, with the group encoded.
    """
    return f"{OBJECTS}/{object_id}/permissions/groups/{quote(group, safe='')}"


def _register(client: FlaskClient, user: str = USER, access_methods: int = 3) -> str:
    """Register an object.

    Args:
        client: Test client.
        user: User registering the object.
        access_methods: Number of access methods of the object.

    Returns:
        Identifier of the object.
    """
    response = client.post(
        f"{OBJECTS}/register",
        json=drs_object(access_methods),
        headers=make_headers(user),
    )
    assert response.status_code == 200, body(response)
    object_id: str = body(response)
    return object_id


def _access_ids(objects: Collection[dict[str, Any]], object_id: str) -> list[str]:
    """Get the identifiers of the access methods of a stored object.

    Args:
        objects: Collection `objects`.
        object_id: Object identifier.

    Returns:
        Access identifiers, in order.
    """
    stored = objects.find_one({"id": object_id})
    assert stored is not None
    return [method["access_id"] for method in stored["access_methods"]]


def _grant(
    client: FlaskClient,
    object_id: str,
    subject: str,
    role: str,
    by: str = USER,
    group: bool = False,
) -> Any:
    """Grant a user or group a role on an object.

    Args:
        client: Test client.
        object_id: Object identifier.
        subject: User (its `sub` claim, namespaced here) or group.
        role: Role to grant.
        by: User granting the role.
        group: Whether the subject is a group.

    Returns:
        Response.
    """
    path = _group_path(object_id, subject) if group else _user_path(object_id, subject)
    return client.put(path, json={"role": role}, headers=make_headers(by))


def _roles(client: FlaskClient, object_id: str, by: str = ADMIN) -> Any:
    """List the roles on an object.

    Args:
        client: Test client.
        object_id: Object identifier.
        by: User listing the roles.

    Returns:
        Response.
    """
    return client.get(f"{OBJECTS}/{object_id}/permissions", headers=make_headers(by))


def _owner(user: str) -> list[dict[str, str]]:
    """Get the roles of an object that a user owns alone.

    Args:
        user: The owner (its `sub` claim, namespaced here).

    Returns:
        The roles, as listed.
    """
    return [{"subject_type": "user", "subject": namespaced(user), "role": "owner"}]


def _changes(object_id: str, access_id: str) -> dict[str, tuple[str, str, Any, int]]:
    """Get the changes of an object, by name, in an order that works for all.

    Args:
        object_id: Object identifier.
        access_id: Identifier of an access method of the object.

    Returns:
        Method, path, body and status on success of each change.
    """
    path = f"{OBJECTS}/{object_id}"
    return {
        "delete access method": ("DELETE", f"{path}/access/{access_id}", None, 200),
        "replace object": ("PUT", path, drs_object(2), 200),
        "list roles": ("GET", f"{path}/permissions", None, 200),
        "grant role": (
            "PUT",
            _user_path(object_id, STRANGER),
            {"role": "maintainer"},
            200,
        ),
        "revoke role": ("DELETE", _user_path(object_id, STRANGER), None, 200),
        "delete object": ("DELETE", path, None, 200),
    }


def _check_changes(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    object_id: str,
    user: str,
    allowed: set[str],
) -> None:
    """Check which changes of an object a user may make.

    Changes that the user may not make are made by an admin instead, so
    that the next ones find the object as they expect (e.g., a role to
    revoke).

    Args:
        client: Test client.
        objects: Collection `objects`.
        object_id: Object identifier.
        user: User making the changes.
        allowed: Names of the changes the user may make (cf. `_changes()`).
    """
    changes = _changes(object_id, _access_ids(objects, object_id)[0])
    for name, (method, path, request_body, status) in changes.items():
        response = client.open(
            path, method=method, json=request_body, headers=make_headers(user)
        )
        if name in allowed:
            assert response.status_code == status, (name, body(response))
            continue
        assert response.status_code == 403, (name, body(response))
        response = client.open(
            path, method=method, json=request_body, headers=make_headers(ADMIN)
        )
        assert response.status_code == status, (name, body(response))


def test_creator_owns_object(client: FlaskClient) -> None:
    """The user registering an object becomes its owner.

    Owners and admins list the roles; other users may not, and anonymous
    requests need a token.

    Args:
        client: Test client.
    """
    object_id = _register(client)
    for user in (USER, ADMIN):
        response = _roles(client, object_id, by=user)
        assert response.status_code == 200, body(response)
        assert body(response) == _owner(USER)
    assert _roles(client, object_id, by=STRANGER).status_code == 403
    anonymous = client.application.test_client()
    response = anonymous.get(f"{OBJECTS}/{object_id}/permissions")
    assert response.status_code == 401


def test_owner_changes(
    client: FlaskClient, objects: Collection[dict[str, Any]]
) -> None:
    """Owners may make all changes of their objects.

    Args:
        client: Test client.
        objects: Collection `objects`.
    """
    object_id = _register(client)
    _check_changes(client, objects, object_id, USER, set(_changes(object_id, "x")))


def test_maintainer_changes(
    client: FlaskClient, objects: Collection[dict[str, Any]]
) -> None:
    """Maintainers may delete access methods, nothing else.

    Args:
        client: Test client.
        objects: Collection `objects`.
    """
    object_id = _register(client)
    assert _grant(client, object_id, COLLEAGUE, "maintainer").status_code == 200
    _check_changes(client, objects, object_id, COLLEAGUE, {"delete access method"})


def test_others_changes(
    client: FlaskClient, objects: Collection[dict[str, Any]]
) -> None:
    """Users without a role on an object may not change it.

    Args:
        client: Test client.
        objects: Collection `objects`.
    """
    object_id = _register(client)
    _check_changes(client, objects, object_id, STRANGER, set())


def test_admin_changes(
    client: FlaskClient, objects: Collection[dict[str, Any]]
) -> None:
    """Admins may make all changes of objects of others.

    Args:
        client: Test client.
        objects: Collection `objects`.
    """
    object_id = _register(client)
    _check_changes(client, objects, object_id, ADMIN, set(_changes(object_id, "x")))


@pytest.mark.parametrize(
    ("user", "status"),
    [(USER, 403), (COLLEAGUE, 403), (STRANGER, 403), (ADMIN, 200)],
    ids=["owner", "maintainer", "stranger", "admin"],
)
def test_list_objects_admins_only(client: FlaskClient, user: str, status: int) -> None:
    """Only admins list the objects, also not their owners or maintainers.

    Args:
        client: Test client.
        user: User listing the objects.
        status: Expected status.
    """
    object_id = _register(client)
    assert _grant(client, object_id, COLLEAGUE, "maintainer").status_code == 200
    response = client.get(OBJECTS, headers=make_headers(user))
    assert response.status_code == status, body(response)
    response = client.head(OBJECTS, headers=make_headers(user))
    assert response.status_code == status
    anonymous = client.application.test_client()
    assert anonymous.get(OBJECTS).status_code == 401


@pytest.mark.parametrize(
    ("user", "status"),
    [(USER, 403), (COLLEAGUE, 403), (STRANGER, 403), (ADMIN, 201)],
    ids=["owner", "maintainer", "stranger", "admin"],
)
def test_post_service_info_admins_only(
    client: FlaskClient,
    service_info: Collection[dict[str, Any]],
    user: str,
    status: int,
) -> None:
    """Only admins post the service info, also not owners of objects.

    Args:
        client: Test client.
        service_info: Collection `service_info`.
        user: User posting the service info.
        status: Expected status.
    """
    object_id = _register(client)
    assert _grant(client, object_id, COLLEAGUE, "maintainer").status_code == 200
    before = list(service_info.find({}, {"_id": False}))
    info = {**SERVICE_INFO, "name": "Changed"}
    response = client.post(f"{API}/service-info", json=info, headers=make_headers(user))
    assert response.status_code == status, response.data
    changed = list(service_info.find({}, {"_id": False}))
    assert (changed != before) is (status == 201)


def test_register_any_user(client: FlaskClient) -> None:
    """Any authenticated user registers objects, each its own.

    Args:
        client: Test client.
    """
    for user in (USER, STRANGER, ADMIN):
        object_id = _register(client, user=user)
        assert body(_roles(client, object_id)) == _owner(user)


def test_put_new_object(client: FlaskClient) -> None:
    """Any user registers an object with `PUT`; only its owners replace it.

    Args:
        client: Test client.
    """
    path = f"{OBJECTS}/newobject"
    response = client.put(path, json=drs_object(), headers=make_headers(USER))
    assert response.status_code == 200, body(response)
    assert body(_roles(client, "newobject")) == _owner(USER)
    response = client.put(path, json=drs_object(), headers=make_headers(STRANGER))
    assert response.status_code == 403
    response = client.put(path, json=drs_object(), headers=make_headers(USER))
    assert response.status_code == 200
    # The owner stays the user who registered it
    assert body(_roles(client, "newobject")) == _owner(USER)


@pytest.mark.parametrize("object_id", ["a,b", "a%0Ab", ":x", "%2A"])
def test_put_object_unusable_id(
    client: FlaskClient, objects: Collection[dict[str, Any]], object_id: str
) -> None:
    """New objects with identifiers that can't be stored in roles are refused.

    Args:
        client: Test client.
        objects: Collection `objects`.
        object_id: Identifier, as sent in the path.
    """
    response = client.put(
        f"{OBJECTS}/{object_id}", json=drs_object(), headers=make_headers(USER)
    )
    assert response.status_code == 400, body(response)
    assert "commas" in body(response)["detail"]
    assert objects.count_documents({}) == 0


def test_stored_unusable_id_for_admins(
    client: FlaskClient, objects: Collection[dict[str, Any]]
) -> None:
    """Stored objects with unusable identifiers stay changeable by admins.

    Args:
        client: Test client.
        objects: Collection `objects`.
    """
    objects.insert_one({**drs_object(), "id": "a,b"})
    url = f"{OBJECTS}/a,b"
    response = client.put(url, json=drs_object(3), headers=make_headers(USER))
    assert response.status_code == 403, body(response)
    response = client.put(url, json=drs_object(3), headers=make_headers(ADMIN))
    assert response.status_code == 200, body(response)
    assert client.get(url).status_code == 200
    response = client.delete(url, headers=make_headers(ADMIN))
    assert response.status_code == 200, body(response)
    assert objects.count_documents({}) == 0


def test_put_object_registered_meanwhile(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An object registered by another user after the check isn't replaced.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the check of `PUT`.
    """
    check_put = server._check_put

    def register_first(object_id: str, *args: Any) -> bool:
        allowed = check_put(object_id, *args)
        objects.insert_one({**drs_object(), "id": object_id, "name": "other"})
        return allowed

    monkeypatch.setattr(server, "_check_put", register_first)
    response = client.put(
        f"{OBJECTS}/newobject", json=drs_object(), headers=make_headers(USER)
    )
    assert response.status_code == 403, body(response)
    stored = objects.find_one({"id": "newobject"})
    assert stored is not None
    assert stored["name"] == "other"


@pytest.mark.parametrize("again", [False, True], ids=["deleted", "registered again"])
def test_object_deleted_while_owned(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    again: bool,
) -> None:
    """The owner role of an object deleted while it is granted is revoked again.

    Also if an object is registered again with the identifier meanwhile: the
    role isn't granted on that one.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the grant of the owner role.
        again: Whether the object is registered again after it is deleted.
    """
    add_owner = permissions.add_owner

    def delete_first(path: str) -> Any:
        objects.delete_one({"id": "newobject"})
        if again:
            objects.insert_one({**drs_object(), "id": "newobject", "name": "other"})
        return add_owner(path)

    monkeypatch.setattr(permissions, "add_owner", delete_first)
    response = client.put(
        f"{OBJECTS}/newobject", json=drs_object(), headers=make_headers(USER)
    )
    assert response.status_code == 200
    monkeypatch.setattr(permissions, "add_owner", add_owner)
    if not again:
        # To list the roles left on the identifier
        objects.insert_one({**drs_object(), "id": "newobject"})
    assert body(_roles(client, "newobject")) == []


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_owner_role_fails(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    """A new object is deleted again if its owner role can't be granted.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the grant of the owner role.
        method: How the object is registered.
    """

    def fail(path: str) -> None:
        raise RuntimeError("Can't store roles")

    monkeypatch.setattr(permissions, "add_owner", fail)
    path = f"{OBJECTS}/register" if method == "POST" else f"{OBJECTS}/newobject"
    response = client.open(
        path, method=method, json=drs_object(), headers=make_headers(USER)
    )
    assert response.status_code == 500
    assert objects.count_documents({}) == 0


def test_delete_object_revokes_roles(client: FlaskClient) -> None:
    """Deleting an object revokes its roles, except those of its owners.

    The owner roles stay on the reserved identifier (see
    `tests/api/test_reserved_ids.py`); registering it again revokes them.

    Args:
        client: Test client.
    """
    path = f"{OBJECTS}/newobject"
    response = client.put(path, json=drs_object(), headers=make_headers(USER))
    assert response.status_code == 200
    assert _grant(client, "newobject", COLLEAGUE, "maintainer").status_code == 200
    assert client.delete(path, headers=make_headers(USER)).status_code == 200
    response = client.put(path, json=drs_object(), headers=make_headers(COLLEAGUE))
    assert response.status_code == 403
    response = client.put(path, json=drs_object(), headers=make_headers(ADMIN))
    assert response.status_code == 200
    assert body(_roles(client, "newobject")) == _owner(ADMIN)
    assert client.delete(path, headers=make_headers(USER)).status_code == 403


@pytest.mark.parametrize("again", [False, True], ids=["deleted", "registered again"])
def test_delete_object_concurrently(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    again: bool,
) -> None:
    """An object deleted meanwhile is not found.

    An object registered again with the identifier meanwhile isn't deleted
    (`409`).

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the reservation of the identifier, called
            between the check and the deletion.
        again: Whether the object is registered again after it is deleted.
    """
    object_id = _register(client)
    reserve = server.reserve

    def delete_first(id: str, stored_id: Any) -> bool:
        if objects.delete_one({"id": id}).deleted_count and again:
            objects.insert_one({**drs_object(), "id": id, "name": "other"})
        return reserve(id, stored_id)

    monkeypatch.setattr(server, "reserve", delete_first)
    response = client.delete(f"{OBJECTS}/{object_id}", headers=make_headers(ADMIN))
    assert response.status_code == (409 if again else 404)
    assert objects.count_documents({"id": object_id}) == int(again)


@pytest.mark.parametrize("again", [False, True], ids=["deleted", "registered again"])
def test_put_object_replaced_concurrently(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    again: bool,
) -> None:
    """Only the object checked is replaced, not one registered again meanwhile.

    Nor is an object deleted meanwhile added again.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the registration of objects.
        again: Whether the object is registered again after it is deleted.
    """
    path = f"{OBJECTS}/newobject"
    response = client.put(path, json=drs_object(), headers=make_headers(USER))
    assert response.status_code == 200
    register = server.register_object

    def delete_first(*args: Any, **kwargs: Any) -> Any:
        # The object is deleted (and registered again) after the check
        objects.delete_one({"id": "newobject"})
        if again:
            objects.insert_one({**drs_object(), "id": "newobject", "name": "other"})
        return register(*args, **kwargs)

    monkeypatch.setattr(server, "register_object", delete_first)
    response = client.put(path, json=drs_object(), headers=make_headers(USER))
    assert response.status_code == 409, body(response)
    assert body(response)["status"] == 409
    stored = objects.find_one({"id": "newobject"})
    if again:
        assert stored is not None
        assert stored["name"] == "other"
    else:
        assert stored is None


def test_put_object_deleted_while_replaced(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An object deleted after it was read for replacing isn't added again.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the read of the fields that replacing keeps.
    """
    path = f"{OBJECTS}/newobject"
    response = client.put(path, json=drs_object(), headers=make_headers(USER))
    assert response.status_code == 200
    kept_fields = register_objects._kept_fields

    def delete_first(stored_id: Any) -> dict[str, Any] | None:
        kept = kept_fields(stored_id)
        objects.delete_one({"id": "newobject"})
        return kept

    monkeypatch.setattr(register_objects, "_kept_fields", delete_first)
    response = client.put(path, json=drs_object(), headers=make_headers(USER))
    assert response.status_code == 409
    assert objects.find_one({"id": "newobject"}) is None


def test_last_owner(client: FlaskClient) -> None:
    """The last owner of an object can't be removed or downgraded.

    Once another owner is granted, they can.

    Args:
        client: Test client.
    """
    object_id = _register(client)
    path = _user_path(object_id, USER)
    response = client.delete(path, headers=make_headers(USER))
    assert response.status_code == 409
    assert body(response)["status"] == 409
    assert _grant(client, object_id, USER, "maintainer").status_code == 409
    assert _grant(client, object_id, COLLEAGUE, "owner").status_code == 200
    assert _grant(client, object_id, USER, "maintainer").status_code == 200
    response = _grant(client, object_id, COLLEAGUE, "maintainer", by=COLLEAGUE)
    assert response.status_code == 409
    assert client.delete(path, headers=make_headers(COLLEAGUE)).status_code == 200
    assert body(_roles(client, object_id)) == _owner(COLLEAGUE)


def test_role_errors(client: FlaskClient) -> None:
    """Invalid roles, objects and subjects without roles are refused.

    Args:
        client: Test client.
    """
    object_id = _register(client)
    assert _grant(client, object_id, COLLEAGUE, "admin").status_code == 400
    response = client.put(
        _user_path(object_id, COLLEAGUE),
        json={"role": "owner", "other": True},
        headers=make_headers(USER),
    )
    assert response.status_code == 400
    response = client.delete(
        _user_path(object_id, STRANGER), headers=make_headers(USER)
    )
    assert response.status_code == 404
    assert _grant(client, "noobject", COLLEAGUE, "owner", by=ADMIN).status_code == 404
    assert _roles(client, "noobject").status_code == 404
    assert _grant(client, "noobject", COLLEAGUE, "owner").status_code == 403


def test_group_roles(client: FlaskClient, objects: Collection[dict[str, Any]]) -> None:
    """Owners grant roles to their groups, whose members then have them.

    Args:
        client: Test client.
        objects: Collection `objects`.
    """
    object_id = _register(client)
    response = _grant(client, object_id, USERS_GROUP, "maintainer", group=True)
    assert response.status_code == 200
    assert body(response) == {
        "subject_type": "group",
        "subject": USERS_GROUP,
        "role": "maintainer",
    }
    assert body(_roles(client, object_id)) == [
        *_owner(USER),
        {"subject_type": "group", "subject": USERS_GROUP, "role": "maintainer"},
    ]
    access_id = _access_ids(objects, object_id)[0]
    response = client.delete(
        f"{OBJECTS}/{object_id}/access/{access_id}", headers=make_headers(COLLEAGUE)
    )
    assert response.status_code == 200
    response = client.put(
        f"{OBJECTS}/{object_id}", json=drs_object(), headers=make_headers(COLLEAGUE)
    )
    assert response.status_code == 403
    # Groups count as owners
    assert _grant(client, object_id, USERS_GROUP, "owner", group=True).status_code == (
        200
    )
    path = _user_path(object_id, USER)
    assert client.delete(path, headers=make_headers(USER)).status_code == 200
    response = client.delete(
        _group_path(object_id, USERS_GROUP), headers=make_headers(COLLEAGUE)
    )
    assert response.status_code == 409


def test_group_roles_members_only(client: FlaskClient) -> None:
    """Owners grant roles only to their groups; admins to any group.

    Any owner may revoke the roles of groups.

    Args:
        client: Test client.
    """
    object_id = _register(client)
    response = _grant(client, object_id, ADMIN_GROUP, "maintainer", group=True)
    assert response.status_code == 403
    assert body(response)["status"] == 403
    response = _grant(
        client, object_id, "other-team", "maintainer", by=ADMIN, group=True
    )
    assert response.status_code == 200
    path = _group_path(object_id, "other-team")
    assert client.delete(path, headers=make_headers(USER)).status_code == 200
    assert client.delete(path, headers=make_headers(USER)).status_code == 404


def test_objects_without_owners(
    client: FlaskClient, objects: Collection[dict[str, Any]]
) -> None:
    """Objects stored before objects had owners: admins grant the first owner.

    Until then, only admins change them.

    Args:
        client: Test client.
        objects: Collection `objects`.
    """
    objects.insert_one({**drs_object(2), "id": "oldobject"})
    path = f"{OBJECTS}/oldobject"
    response = client.put(path, json=drs_object(), headers=make_headers(USER))
    assert response.status_code == 403
    assert client.delete(path, headers=make_headers(USER)).status_code == 403
    assert body(_roles(client, "oldobject")) == []
    assert _roles(client, "oldobject", by=USER).status_code == 403
    assert _grant(client, "oldobject", USER, "owner").status_code == 403
    assert _grant(client, "oldobject", USER, "maintainer", by=ADMIN).status_code == 400
    assert _grant(client, "oldobject", USER, "owner", by=ADMIN).status_code == 200
    response = client.put(path, json=drs_object(), headers=make_headers(USER))
    assert response.status_code == 200
    stored = objects.find_one({"id": "oldobject"})
    assert stored is not None
    # Who registered it is unknown; when it changed is stored
    assert CREATED_BY not in stored
    assert UPDATED_AT in stored
    assert client.delete(path, headers=make_headers(USER)).status_code == 200


def test_internal_fields(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Who registered an object and when is stored, but not served.

    Replacing the object keeps them; replacing it and deleting an access
    method update when it last changed.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the clock, which advances a second per call.
    """
    start = datetime(2026, 1, 1, tzinfo=UTC)
    seconds = count()

    def clock() -> datetime:
        return start + timedelta(seconds=next(seconds))

    monkeypatch.setattr(register_objects, "now", clock)
    monkeypatch.setattr(server, "now", clock)
    object_id = _register(client)
    stored = objects.find_one({"id": object_id})
    assert stored is not None
    assert stored[CREATED_BY] == namespaced(USER)
    assert stored[CREATED_AT] == stored[UPDATED_AT]
    for response in (
        client.get(f"{OBJECTS}/{object_id}"),
        client.get(OBJECTS, headers=make_headers(ADMIN)),
    ):
        assert response.status_code == 200
        for field in INTERNAL_FIELDS:
            assert field not in response.get_data(as_text=True)
    updated = stored[UPDATED_AT]
    # The access method is looked up after the replacement, which gives the
    # access methods new identifiers
    changes = [
        ("PUT", lambda: f"{OBJECTS}/{object_id}", drs_object(3), ADMIN),
        (
            "DELETE",
            lambda: (
                f"{OBJECTS}/{object_id}/access/{_access_ids(objects, object_id)[0]}"
            ),
            None,
            USER,
        ),
    ]
    for method, path, request_body, user in changes:
        response = client.open(
            path(), method=method, json=request_body, headers=make_headers(user)
        )
        assert response.status_code == 200, body(response)
        changed = objects.find_one({"id": object_id})
        assert changed is not None
        assert changed[CREATED_BY] == namespaced(USER)
        assert changed[CREATED_AT] == stored[CREATED_AT]
        assert changed[UPDATED_AT] > updated
        updated = changed[UPDATED_AT]


def test_editors_no_roles(
    mongo_client: MongoClient[dict[str, Any]], overlay: Path
) -> None:
    """Editors of the documented example may not change roles on objects.

    They change the objects of others, though.

    Args:
        mongo_client: MongoDB client.
        overlay: Config overlay.
    """
    overlay.write_text(yaml.safe_dump(_docs_example("editors.yaml")))
    editors_client = create_app().app.test_client()
    object_id = _register(editors_client)
    response = _grant(editors_client, object_id, EDITOR, "owner", by=EDITOR)
    assert response.status_code == 403
    assert _roles(editors_client, object_id, by=EDITOR).status_code == 403
    response = editors_client.delete(
        f"{OBJECTS}/{object_id}", headers=make_headers(EDITOR)
    )
    assert response.status_code == 200


def test_restricted_registering(
    mongo_client: MongoClient[dict[str, Any]], overlay: Path
) -> None:
    """Without the rule for registering, users register with neither method.

    Admins still do.

    Args:
        mongo_client: MongoDB client.
        overlay: Config overlay.
    """
    overlay.write_text(
        yaml.safe_dump(
            {"security": {"access_control": {"policies": {"register-objects": None}}}}
        )
    )
    restricted = create_app().app.test_client()
    writes = [("POST", f"{OBJECTS}/register"), ("PUT", f"{OBJECTS}/newobject")]
    for user, expected in ((USER, 403), (ADMIN, 200)):
        for method, path in writes:
            response = restricted.open(
                path, method=method, json=drs_object(), headers=make_headers(user)
            )
            assert response.status_code == expected, (user, method)


def test_registrants_example(
    mongo_client: MongoClient[dict[str, Any]], overlay: Path
) -> None:
    """Only the group of the example in the docs, and admins, register objects.

    Args:
        mongo_client: MongoDB client.
        overlay: Config overlay.
    """
    example = _docs_example("registrants.yaml", page="configuration.md")
    overlay.write_text(yaml.safe_dump(example))
    restricted = create_app().app.test_client()
    registrant = make_headers(USER, claims={GROUP_CLAIM: ["drs-registrants"]})
    for headers, expected in (
        (make_headers(STRANGER), 403),
        (registrant, 200),
        (make_headers(ADMIN), 200),
    ):
        response = restricted.post(
            f"{OBJECTS}/register", json=drs_object(), headers=headers
        )
        assert response.status_code == expected, body(response)


def test_replace_rules_dont_add(
    mongo_client: MongoClient[dict[str, Any]], overlay: Path
) -> None:
    """Rules for the paths of objects let users replace them, not add them.

    Adding with `PUT` needs the rule for registering (`POST
    /objects/register`), also for editors, or users with a role left on the
    identifier.

    Args:
        mongo_client: MongoDB client.
        overlay: Config overlay.
    """
    editors = _docs_example("editors.yaml")
    policies = editors["security"]["access_control"]["policies"]
    policies["register-objects"] = None
    policies.pop("editors-register-objects", None)
    overlay.write_text(yaml.safe_dump(editors))
    editors_client = create_app().app.test_client()
    path = f"{OBJECTS}/newobject"
    response = editors_client.put(path, json=drs_object(), headers=make_headers(EDITOR))
    assert response.status_code == 403
    response = editors_client.put(path, json=drs_object(), headers=make_headers(ADMIN))
    assert response.status_code == 200
    response = editors_client.put(path, json=drs_object(), headers=make_headers(EDITOR))
    assert response.status_code == 200


def test_bare_subjects(
    mongo_client: MongoClient[dict[str, Any]], overlay: Path
) -> None:
    """With `namespace: ""` for the issuer, subjects are stored bare.

    As before FOCA 0.23 (D-286's opt-out, see `docs/upgrading.md`).

    Args:
        mongo_client: MongoDB client.
        overlay: Config overlay.
    """
    overlay.write_text(
        yaml.safe_dump(
            {"security": {"auth": {"issuers": [{"issuer": ISSUER, "namespace": ""}]}}}
        )
    )
    bare_client = create_app().app.test_client()
    object_id = _register(bare_client)
    response = bare_client.get(
        f"{OBJECTS}/{object_id}/permissions", headers=make_headers(USER)
    )
    assert body(response) == [
        {"subject_type": "user", "subject": USER, "role": "owner"}
    ]
    stored = mongo_client[DB]["objects"].find_one({"id": object_id})
    assert stored is not None
    assert stored[CREATED_BY] == USER
    response = bare_client.put(
        f"{OBJECTS}/{object_id}/permissions/users/{COLLEAGUE}",
        json={"role": "maintainer"},
        headers=make_headers(USER),
    )
    assert response.status_code == 200
    access_id = _access_ids(mongo_client[DB]["objects"], object_id)[0]
    response = bare_client.delete(
        f"{OBJECTS}/{object_id}/access/{access_id}", headers=make_headers(COLLEAGUE)
    )
    assert response.status_code == 200


def test_without_authentication(
    mongo_client: MongoClient[dict[str, Any]],
    overlay: Path,
    objects: Collection[dict[str, Any]],
) -> None:
    """Without authentication, objects get no owners, and roles can't be managed.

    Args:
        mongo_client: MongoDB client.
        overlay: Config overlay.
        objects: Collection `objects`.
    """
    overlay.write_text(NOAUTH_OVERLAY.read_text())
    noauth = create_app().app.test_client()
    response = noauth.post(f"{OBJECTS}/register", json=drs_object())
    assert response.status_code == 200
    object_id = body(response)
    stored = objects.find_one({"id": object_id})
    assert stored is not None
    assert stored[CREATED_BY] is None
    assert noauth.get(f"{OBJECTS}/{object_id}/permissions").status_code == 403
    response = noauth.put(_user_path(object_id, USER), json={"role": "owner"})
    assert response.status_code == 403
    assert noauth.put(f"{OBJECTS}/newobject", json=drs_object()).status_code == 200
    assert noauth.put(f"{OBJECTS}/newobject", json=drs_object()).status_code == 200
    assert noauth.get(OBJECTS).status_code == 200
    assert noauth.delete(f"{OBJECTS}/newobject").status_code == 200


def test_without_authentication_registered_meanwhile(
    mongo_client: MongoClient[dict[str, Any]],
    overlay: Path,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without authentication, an object registered meanwhile is replaced.

    As anybody may replace any object then.

    Args:
        mongo_client: MongoDB client.
        overlay: Config overlay.
        objects: Collection `objects`.
        monkeypatch: Patch of the check of `PUT`.
    """
    overlay.write_text(NOAUTH_OVERLAY.read_text())
    noauth = create_app().app.test_client()
    check_put = server._check_put

    def register_first(object_id: str, *args: Any) -> bool:
        allowed = check_put(object_id, *args)
        objects.insert_one({**drs_object(), "id": object_id, "name": "other"})
        return allowed

    monkeypatch.setattr(server, "_check_put", register_first)
    response = noauth.put(f"{OBJECTS}/newobject", json=drs_object())
    assert response.status_code == 200, body(response)
    stored = objects.find_one({"id": "newobject"})
    assert stored is not None
    assert stored["name"] == drs_object()["name"]
    assert objects.count_documents({"id": "newobject"}) == 1


def test_service_client_owns(
    mongo_client: MongoClient[dict[str, Any]], overlay: Path
) -> None:
    """Objects registered by a service client are owned by the client.

    As FOCA's `add_owner()` attributes them; the roles list them with the
    subject type `client`.

    Args:
        mongo_client: MongoDB client.
        overlay: Config overlay.
    """
    client = _service_client_app(overlay)
    headers = make_headers("svc", claims={"client_id": "svc"})
    response = client.post(f"{OBJECTS}/register", json=drs_object(), headers=headers)
    assert response.status_code == 200, body(response)
    object_id = body(response)
    response = client.get(
        f"{OBJECTS}/{object_id}/permissions", headers=make_headers(ADMIN)
    )
    assert response.status_code == 200, body(response)
    assert body(response) == [
        {"subject_type": "client", "subject": "svc", "role": "owner"}
    ]
    response = client.delete(f"{OBJECTS}/{object_id}", headers=headers)
    assert response.status_code == 200, body(response)


def _service_client_app(overlay: Path) -> FlaskClient:
    """Get a test client of an app with the service client `svc`.

    Args:
        overlay: Config overlay.

    Returns:
        Test client.
    """
    overlay.write_text(
        yaml.safe_dump(
            {"security": {"auth": {"service_clients": [{"client_id": "svc"}]}}}
        )
    )
    return create_app().app.test_client()


def test_service_client_object_deleted_while_owned(
    mongo_client: MongoClient[dict[str, Any]],
    overlay: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner role of a service client is revoked if the object is gone.

    Args:
        mongo_client: MongoDB client.
        overlay: Config overlay.
        monkeypatch: Patch of granting the owner role.
    """
    client = _service_client_app(overlay)
    objects = mongo_client[DB]["objects"]
    add_owner = permissions.add_owner

    def delete_first(path: str) -> Any:
        objects.delete_one({"id": "newobject"})
        return add_owner(path)

    monkeypatch.setattr(permissions, "add_owner", delete_first)
    headers = make_headers("svc", claims={"client_id": "svc"})
    response = client.put(f"{OBJECTS}/newobject", json=drs_object(), headers=headers)
    assert response.status_code == 200, body(response)
    monkeypatch.setattr(permissions, "add_owner", add_owner)
    objects.insert_one({**drs_object(), "id": "newobject"})
    response = client.get(
        f"{OBJECTS}/newobject/permissions", headers=make_headers(ADMIN)
    )
    assert response.status_code == 200, body(response)
    assert body(response) == []


def test_grant_unknown_user(client: FlaskClient) -> None:
    """Roles aren't granted to users that no trusted issuer has (FOCA 0.25).

    Such users (for example bare ones) would apply to nobody.

    Args:
        client: Test client.
    """
    response = client.post(
        f"{OBJECTS}/register", json=drs_object(), headers=make_headers(USER)
    )
    object_id = body(response)
    response = client.put(
        f"{OBJECTS}/{object_id}/permissions/users/{COLLEAGUE}",
        json={"role": "maintainer"},
        headers=make_headers(USER),
    )
    assert response.status_code == 400, body(response)
    errors = [(e["parameter"], e["code"]) for e in body(response)["errors"]]
    assert errors == [("userId", "unknown-user")]
    assert body(_roles(client, object_id)) == _owner(USER)


def test_generated_id_unusable(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Generated identifiers that roles can't be stored for are skipped.

    Another one is generated instead (for example for a charset of the
    deployment with commas), before anything is inserted.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the identifier generation.
    """
    ids = iter(["a,b", ".", "usable"])
    monkeypatch.setattr(register_objects, "generate_id", lambda **_: next(ids))
    response = client.post(
        f"{OBJECTS}/register", json=drs_object(), headers=make_headers(USER)
    )
    assert response.status_code == 200, body(response)
    assert body(response) == "usable"
    assert [obj["id"] for obj in objects.find()] == ["usable"]
    assert body(_roles(client, "usable")) == _owner(USER)
