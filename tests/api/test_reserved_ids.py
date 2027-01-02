"""App tests of reserved identifiers: deleted objects keep their identifier.

Deleting an object reserves its identifier for its last owners (users,
groups and service clients that own it when it is deleted) and admins, so
that nobody else can register other data under it; requests authorized for
the deleted object don't act on an object registered again with the
identifier (see "Deleted identifiers" in `docs/access-control.md`).
"""

from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

from flask.testing import FlaskClient
from foca.security.access_control import enforcement
from pymongo import MongoClient
from pymongo.collection import Collection
import pytest
import yaml

from drs_filer.app import create_app
from drs_filer.ga4gh.drs import permissions, server
from drs_filer.ga4gh.drs.endpoints import register_objects, service_info
from drs_filer.utils import DB
from tests.api.test_auth import NOAUTH_OVERLAY, _docs_example
from tests.api.test_ownership import (
    OBJECTS,
    STRANGER,
    _access_ids,
    _grant,
    _owner,
    _roles,
    _service_client_app,
    _user_path,
)
from tests.conftest import (
    ADMIN,
    COLLEAGUE,
    EDITOR,
    USER,
    USERS_GROUP,
    make_headers,
    namespaced,
)
from tests.mock_data import body, drs_object

OBJECT_ID = "newobject"
PATH = f"{OBJECTS}/{OBJECT_ID}"


def _reservations(mongo_client: MongoClient[dict[str, Any]]) -> list[dict[str, Any]]:
    """Get the stored reservations, without their database identifiers.

    Args:
        mongo_client: MongoDB client.

    Returns:
        Reservations.
    """
    collection = mongo_client[DB][permissions.RESERVATIONS]
    return list(collection.find({}, {"_id": False}))


def _put(client: FlaskClient, user: str, **fields: Any) -> Any:
    """Register or replace the object `OBJECT_ID`.

    Args:
        client: Test client.
        user: User registering the object.
        **fields: Fields of the object to set.

    Returns:
        Response.
    """
    return client.put(PATH, json={**drs_object(), **fields}, headers=make_headers(user))


def _put_and_delete(client: FlaskClient, user: str = USER) -> None:
    """Register the object `OBJECT_ID` and delete it again.

    Args:
        client: Test client.
        user: User registering and deleting the object.
    """
    assert _put(client, user).status_code == 200
    assert client.delete(PATH, headers=make_headers(user)).status_code == 200


def test_deleted_id_reserved(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
) -> None:
    """Others can't register a deleted identifier; its owner can.

    They get the same answer as for an identifier in use. The deleted
    object isn't found, nor are its roles; the reservation holds the
    identifier and the time of the deletion only. The owner registering it
    again owns the new object alone.

    Args:
        client: Test client.
        objects: Collection `objects`.
        mongo_client: MongoDB client.
    """
    assert _put(client, USER).status_code == 200
    in_use = _put(client, STRANGER)
    assert in_use.status_code == 403
    before = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    reservations = _reservations(mongo_client)
    assert [set(reservation) for reservation in reservations] == [
        {"id", "deleted_at", "generation"}
    ]
    assert reservations[0]["id"] == OBJECT_ID
    assert reservations[0]["deleted_at"] > before
    response = _put(client, STRANGER)
    assert response.status_code == 403
    assert body(response) == body(in_use)
    assert client.get(PATH, headers=make_headers(USER)).status_code == 404
    assert client.get(PATH, headers=make_headers(STRANGER)).status_code == 404
    for user in (USER, ADMIN):
        assert _roles(client, OBJECT_ID, by=user).status_code == 404
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 404
    assert objects.count_documents({}) == 0
    response = _put(client, USER, name="again")
    assert response.status_code == 200, body(response)
    assert body(_roles(client, OBJECT_ID)) == _owner(USER)
    assert _reservations(mongo_client) == []
    stored = objects.find_one({"id": OBJECT_ID})
    assert stored is not None
    assert stored["name"] == "again"


def test_admin_reuses(
    client: FlaskClient, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Admins may register a deleted identifier of others, and own it then.

    Args:
        client: Test client.
        mongo_client: MongoDB client.
    """
    _put_and_delete(client)
    assert _put(client, ADMIN).status_code == 200
    assert body(_roles(client, OBJECT_ID)) == _owner(ADMIN)
    assert _reservations(mongo_client) == []
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 403


def test_all_last_owners_reuse(client: FlaskClient) -> None:
    """Any of the owners at the time of deletion may register it again.

    Groups count as owners. Maintainers lose their role with the deletion;
    the owner registering the identifier again owns the new object alone,
    so the other former owners lose their claim.

    Args:
        client: Test client.
    """
    assert _put(client, USER).status_code == 200
    assert _grant(client, OBJECT_ID, COLLEAGUE, "owner").status_code == 200
    assert _grant(client, OBJECT_ID, STRANGER, "maintainer").status_code == 200
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    assert _put(client, STRANGER).status_code == 403
    assert _put(client, COLLEAGUE).status_code == 200
    assert body(_roles(client, OBJECT_ID)) == _owner(COLLEAGUE)
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 403


def test_group_owner_reuses(client: FlaskClient) -> None:
    """Members of a group owning a deleted object may register it again.

    Args:
        client: Test client.
    """
    assert _put(client, USER).status_code == 200
    response = _grant(client, OBJECT_ID, USERS_GROUP, "owner", group=True)
    assert response.status_code == 200
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    assert _put(client, STRANGER).status_code == 403
    assert _put(client, COLLEAGUE).status_code == 200
    assert body(_roles(client, OBJECT_ID)) == _owner(COLLEAGUE)


def test_service_client_reuses(
    mongo_client: MongoClient[dict[str, Any]], overlay: Path
) -> None:
    """A service client owning a deleted object may register it again.

    Args:
        mongo_client: MongoDB client.
        overlay: Config overlay.
    """
    client = _service_client_app(overlay)
    headers = make_headers("svc", claims={"client_id": "svc"})
    response = client.put(PATH, json=drs_object(), headers=headers)
    assert response.status_code == 200, body(response)
    assert client.delete(PATH, headers=headers).status_code == 200
    assert _put(client, USER).status_code == 403
    response = client.put(PATH, json=drs_object(), headers=headers)
    assert response.status_code == 200, body(response)
    assert body(_roles(client, OBJECT_ID)) == [
        {"subject_type": "client", "subject": "svc", "role": "owner"}
    ]


def test_maintainer_cant_reuse(client: FlaskClient) -> None:
    """Maintainers of a deleted object may not register it again.

    Args:
        client: Test client.
    """
    assert _put(client, USER).status_code == 200
    assert _grant(client, OBJECT_ID, COLLEAGUE, "maintainer").status_code == 200
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    assert _put(client, COLLEAGUE).status_code == 403


def test_ownerless_deleted_admins_only(
    client: FlaskClient, objects: Collection[dict[str, Any]]
) -> None:
    """Deleted objects without owners (registered before) are admins' only.

    Args:
        client: Test client.
        objects: Collection `objects`.
    """
    objects.insert_one({**drs_object(), "id": OBJECT_ID})
    assert client.delete(PATH, headers=make_headers(ADMIN)).status_code == 200
    for user in (USER, STRANGER):
        assert _put(client, user).status_code == 403
    assert _put(client, ADMIN).status_code == 200
    assert body(_roles(client, OBJECT_ID)) == _owner(ADMIN)


def test_editors_reuse(
    mongo_client: MongoClient[dict[str, Any]], overlay: Path
) -> None:
    """Rules that allow replacing objects of others allow reusing them too.

    As for editors of the documented example, who replace and delete any
    object.

    Args:
        mongo_client: MongoDB client.
        overlay: Config overlay.
    """
    overlay.write_text(yaml.safe_dump(_docs_example("editors.yaml")))
    editors_client = create_app().app.test_client()
    _put_and_delete(editors_client)
    assert _put(editors_client, STRANGER).status_code == 403
    assert _put(editors_client, EDITOR).status_code == 200


def test_post_skips_reserved_ids(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Generated identifiers that are reserved are skipped.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the identifier generation.
    """
    _put_and_delete(client)
    ids = iter([OBJECT_ID, "fresh"])
    monkeypatch.setattr(register_objects, "generate_id", lambda **_: next(ids))
    response = client.post(
        f"{OBJECTS}/register", json=drs_object(), headers=make_headers(STRANGER)
    )
    assert response.status_code == 200, body(response)
    assert body(response) == "fresh"
    assert [obj["id"] for obj in objects.find()] == ["fresh"]


def test_without_authentication(
    mongo_client: MongoClient[dict[str, Any]],
    overlay: Path,
    objects: Collection[dict[str, Any]],
) -> None:
    """Without authentication, deleted identifiers are reserved but reusable.

    As anybody may do anything then; a deployment enabling authentication
    later finds them reserved for admins.

    Args:
        mongo_client: MongoDB client.
        overlay: Config overlay.
        objects: Collection `objects`.
    """
    overlay.write_text(NOAUTH_OVERLAY.read_text())
    noauth = create_app().app.test_client()
    assert noauth.put(PATH, json=drs_object()).status_code == 200
    assert noauth.delete(PATH).status_code == 200
    assert [r["id"] for r in _reservations(mongo_client)] == [OBJECT_ID]
    assert noauth.put(PATH, json=drs_object()).status_code == 200
    assert _reservations(mongo_client) == []
    assert objects.count_documents({"id": OBJECT_ID}) == 1


class _Clock:
    """Clock that stands still, except while the app sleeps.

    Attributes:
        time: Current time.
    """

    def __init__(self, time: datetime) -> None:
        """Set the clock.

        Args:
            time: Current time.
        """
        self.time = time

    def now(self, tz: tzinfo | None = None) -> datetime:
        """Get the current time, in place of `datetime.now()`.

        Args:
            tz: Time zone.

        Returns:
            Current time.
        """
        return self.time.astimezone(tz)

    def sleep(self, seconds: float) -> None:
        """Advance the clock, in place of `time.sleep()`.

        Args:
            seconds: Seconds to advance it by.
        """
        self.time += timedelta(seconds=seconds)


@pytest.fixture(params=[0, 1, 500, 999])
def clock(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """Stop the clock of the app, at some microsecond of a millisecond.

    Args:
        request: Request of the fixture, with the microsecond.
        monkeypatch: Patch of the clock.

    Returns:
        The clock.
    """
    clock = _Clock(datetime(2026, 1, 1, microsecond=request.param, tzinfo=UTC))
    for module in (permissions, register_objects):
        monkeypatch.setattr(module, "datetime", clock)
    monkeypatch.setattr(register_objects, "sleep", clock.sleep)
    return clock


@pytest.mark.usefixtures("clock")
def test_immediate_reuse(
    client: FlaskClient, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Requests sent right after the answer to another one aren't refused.

    Even if no time passes between the requests, an object can be deleted
    right after it is registered (with `PUT` or `POST`), and its identifier
    registered again right after the deletion.

    Args:
        client: Test client.
        mongo_client: MongoDB client.
    """
    for _ in range(2):
        response = _put(client, USER)
        assert response.status_code == 200, body(response)
        response = client.delete(PATH, headers=make_headers(USER))
        assert response.status_code == 200, body(response)
    assert [r["id"] for r in _reservations(mongo_client)] == [OBJECT_ID]
    response = client.post(
        f"{OBJECTS}/register", json=drs_object(), headers=make_headers(USER)
    )
    assert response.status_code == 200, body(response)
    response = client.delete(f"{OBJECTS}/{body(response)}", headers=make_headers(USER))
    assert response.status_code == 200, body(response)


def test_stats_stale_before_wait(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kept stats are stale before the wait for the next millisecond.

    Otherwise, the service info would still count without the write then.

    Args:
        client: Test client.
        monkeypatch: Patch of the wait.
    """
    events: list[str] = []
    monkeypatch.setattr(
        service_info, "invalidate_object_stats", lambda: events.append("stale")
    )
    monkeypatch.setattr(register_objects, "sleep", lambda _: events.append("wait"))
    assert _put(client, USER).status_code == 200
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    response = client.post(
        f"{OBJECTS}/register", json=drs_object(), headers=make_headers(USER)
    )
    assert response.status_code == 200, body(response)
    assert events == ["stale", "wait"] * 3


@pytest.mark.parametrize("microsecond", [0, 999])
def test_equal_times_refused(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    microsecond: int,
) -> None:
    """Requests that started in the millisecond of a stored time are refused.

    The stored time doesn't tell which came first, so an object registered
    in that millisecond counts as registered after the request started, and
    a reservation as made after it.

    Args:
        client: Test client.
        objects: Collection `objects`.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the start of the requests.
        microsecond: When in the millisecond the requests started.
    """

    def start_at(stored: datetime) -> None:
        started = stored.replace(tzinfo=UTC) + timedelta(microseconds=microsecond)
        monkeypatch.setattr(permissions, "request_started", lambda: started)

    assert _put(client, USER).status_code == 200
    registered = objects.find_one({"id": OBJECT_ID})
    assert registered is not None
    start_at(registered[register_objects.CREATED_AT])
    response = client.delete(PATH, headers=make_headers(USER))
    assert response.status_code == 409, body(response)
    assert objects.find_one({"id": OBJECT_ID}) == registered
    monkeypatch.undo()
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    reservations = _reservations(mongo_client)
    start_at(reservations[0]["deleted_at"])
    response = _put(client, USER)
    assert response.status_code == 403, body(response)
    assert objects.count_documents({}) == 0
    assert _reservations(mongo_client) == reservations


def test_reuse_fails(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If storing the object fails, the identifier stays reserved for its owners.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the registration of objects.
    """
    assert _put(client, USER).status_code == 200
    assert _grant(client, OBJECT_ID, COLLEAGUE, "owner").status_code == 200
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    register = server.register_object

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("Database down")

    monkeypatch.setattr(server, "register_object", fail)
    assert _put(client, USER).status_code == 500
    monkeypatch.setattr(server, "register_object", register)
    assert objects.count_documents({}) == 0
    assert _put(client, STRANGER).status_code == 403
    assert _put(client, COLLEAGUE).status_code == 200


def test_reuse_lost_to_another_owner(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An owner registering the identifier first wins; the other gets `403`.

    The roles of the deleted object aren't restored on the winner's object.

    Args:
        client: Test client.
        objects: Collection `objects`.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the registration of objects.
    """
    assert _put(client, USER).status_code == 200
    assert _grant(client, OBJECT_ID, COLLEAGUE, "owner").status_code == 200
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    register = server.register_object

    def register_first(*args: Any, **kwargs: Any) -> Any:
        objects.insert_one({**drs_object(), "id": OBJECT_ID, "name": "other"})
        return register(*args, **kwargs)

    monkeypatch.setattr(server, "register_object", register_first)
    assert _put(client, USER).status_code == 403
    assert body(_roles(client, OBJECT_ID)) == []
    assert [r["id"] for r in _reservations(mongo_client)] == [OBJECT_ID]


def test_reserved_before_deleted(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The identifier is reserved before the object is deleted.

    So that no request finds neither the object nor the reservation.

    Args:
        client: Test client.
        objects: Collection `objects`.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the deletion of the stored object.
    """
    assert _put(client, USER).status_code == 200
    delete_stored = server._delete_stored
    seen: list[list[dict[str, Any]]] = []

    def check_reserved(stored_id: Any) -> bool:
        seen.append(_reservations(mongo_client))
        return delete_stored(stored_id)

    monkeypatch.setattr(server, "_delete_stored", check_reserved)
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    assert [[r["id"] for r in reservations] for reservations in seen] == [[OBJECT_ID]]
    assert objects.count_documents({}) == 0


def _reregister(
    objects: Collection[dict[str, Any]], user: str, client: FlaskClient
) -> None:
    """Delete the object `OBJECT_ID` and register it again, as the given user.

    The user grants `STRANGER` the role `maintainer` on the new object.

    Args:
        objects: Collection `objects`.
        user: Owner deleting the object and registering it again.
        client: Test client.
    """
    assert client.delete(PATH, headers=make_headers(user)).status_code == 200
    assert _put(client, user, name="successor").status_code == 200
    stored = objects.find_one({"id": OBJECT_ID})
    assert stored is not None
    assert stored["name"] == "successor"
    assert _grant(client, OBJECT_ID, STRANGER, "maintainer").status_code == 200


def _successor_roles() -> list[dict[str, str]]:
    """Get the roles of the object registered again (cf. `_reregister()`).

    Returns:
        The roles, as listed.
    """
    return [
        *_owner(USER),
        {"subject_type": "user", "subject": namespaced(STRANGER), "role": "maintainer"},
    ]


def _stale_requests(access_id: str) -> dict[str, tuple[str, str, Any]]:
    """Get the requests that may act on an object, by name.

    Args:
        access_id: Identifier of an access method of the object.

    Returns:
        Method, path and body of each request.
    """
    return {
        "delete object": ("DELETE", PATH, None),
        "delete access method": ("DELETE", f"{PATH}/access/{access_id}", None),
        "list roles": ("GET", f"{PATH}/permissions", None),
        "grant role": ("PUT", _user_path(OBJECT_ID, ADMIN), {"role": "maintainer"}),
        "revoke role": ("DELETE", _user_path(OBJECT_ID, STRANGER), None),
    }


@pytest.mark.parametrize("request_name", list(_stale_requests("x")))
@pytest.mark.parametrize("user", [USER, COLLEAGUE, ADMIN])
def test_stale_requests_conflict(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    request_name: str,
    user: str,
) -> None:
    """Requests authorized for a deleted object don't act on its successor.

    A request that started (and was authorized) before the deletion, but
    reaches the database after the object was registered again with the
    identifier, gets `409`, also for the owner who registered it again and
    for admins; the successor keeps its data and its owner.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the start and the authorization of the stale
            request.
        request_name: Request to make (cf. `_stale_requests()`).
        user: User making the stale request: the owner registering the
            identifier again, another former owner, or an admin.
    """
    assert _put(client, USER).status_code == 200
    assert _grant(client, OBJECT_ID, COLLEAGUE, "owner").status_code == 200
    started = datetime.now(UTC) - timedelta(seconds=1)
    _reregister(objects, USER, client)
    successor = objects.find_one({"id": OBJECT_ID})
    assert successor is not None
    method, path, request_body = _stale_requests(_access_ids(objects, OBJECT_ID)[0])[
        request_name
    ]
    # The request started before the deletion, and was authorized then
    monkeypatch.setattr(permissions, "request_started", lambda: started)
    monkeypatch.setattr(enforcement, "is_permitted", lambda *_, **__: True)
    response = client.open(
        path, method=method, json=request_body, headers=make_headers(user)
    )
    assert response.status_code == 409, body(response)
    monkeypatch.undo()
    assert objects.find_one({"id": OBJECT_ID}) == successor
    assert body(_roles(client, OBJECT_ID)) == _successor_roles()


@pytest.mark.parametrize("request_name", list(_stale_requests("x")))
def test_former_owner_no_access(
    client: FlaskClient, objects: Collection[dict[str, Any]], request_name: str
) -> None:
    """Former owners have no role on an object registered again by another.

    Args:
        client: Test client.
        objects: Collection `objects`.
        request_name: Request to make (cf. `_stale_requests()`).
    """
    assert _put(client, USER).status_code == 200
    assert _grant(client, OBJECT_ID, COLLEAGUE, "owner").status_code == 200
    _reregister(objects, USER, client)
    method, path, request_body = _stale_requests(_access_ids(objects, OBJECT_ID)[0])[
        request_name
    ]
    response = client.open(
        path, method=method, json=request_body, headers=make_headers(COLLEAGUE)
    )
    assert response.status_code == 403, body(response)
    assert body(_roles(client, OBJECT_ID)) == _successor_roles()


def test_grant_while_registered_again(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A role granted while the object is deleted and registered again is revoked.

    The grant was checked against the deleted object: it gets `404`, and the
    successor keeps only its owner.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of FOCA's controller granting roles.
    """
    assert _put(client, USER).status_code == 200
    put_user_role = permissions.ownership_server.putUserRole

    def reregister_first(**kwargs: Any) -> Any:
        objects.delete_one({"id": OBJECT_ID})
        objects.insert_one({**drs_object(), "id": OBJECT_ID, "name": "successor"})
        return put_user_role(**kwargs)

    monkeypatch.setattr(permissions.ownership_server, "putUserRole", reregister_first)
    response = _grant(client, OBJECT_ID, STRANGER, "owner")
    assert response.status_code == 404, body(response)
    monkeypatch.undo()
    assert body(_roles(client, OBJECT_ID)) == _owner(USER)


def test_deletion_keeps_successor_roles(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deleting an object doesn't revoke the roles of its successor.

    Also if the identifier is registered again right after the deletion,
    before the deleting request ends.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the deletion of the stored object.
    """
    assert _put(client, USER).status_code == 200
    delete_stored = server._delete_stored
    successor = client.application.test_client()

    def reregister_after(stored_id: Any) -> bool:
        deleted = delete_stored(stored_id)
        monkeypatch.setattr(server, "_delete_stored", delete_stored)
        assert _put(successor, ADMIN, name="successor").status_code == 200
        return deleted

    monkeypatch.setattr(server, "_delete_stored", reregister_after)
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    stored = objects.find_one({"id": OBJECT_ID})
    assert stored is not None
    assert stored["name"] == "successor"
    assert body(_roles(client, OBJECT_ID)) == _owner(ADMIN)


def test_stale_request_without_created_at(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Objects stored without a creation time count as older than any request.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the start of the request.
    """
    objects.insert_one({**drs_object(), "id": OBJECT_ID})
    started = datetime.now(UTC) - timedelta(days=1)
    monkeypatch.setattr(permissions, "request_started", lambda: started)
    assert client.delete(PATH, headers=make_headers(ADMIN)).status_code == 200


@pytest.mark.parametrize("again", [False, True], ids=["deleted", "registered again"])
def test_delete_access_method_deleted_meanwhile(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    again: bool,
) -> None:
    """An access method of an object deleted meanwhile is not found.

    Nor is it deleted from an object registered again with the identifier,
    which gets `409`.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the lookup of the object.
        again: Whether the object is registered again after it is deleted.
    """
    assert _put(client, USER).status_code == 200
    access_id = _access_ids(objects, OBJECT_ID)[0]
    find_object = server.find_object
    successors: list[dict[str, Any]] = []

    def delete_after(object_id: str) -> dict[str, Any]:
        stored = find_object(object_id)
        objects.delete_one({"id": object_id})
        if again:
            successor = {**drs_object(), "id": object_id, "name": "other"}
            objects.insert_one(successor)
            successors.append(successor)
        return stored

    monkeypatch.setattr(server, "find_object", delete_after)
    response = client.delete(f"{PATH}/access/{access_id}", headers=make_headers(USER))
    assert response.status_code == (409 if again else 404), body(response)
    assert list(objects.find()) == successors


def _path_roles(client: FlaskClient, object_id: str) -> set[tuple[str, str, str]]:
    """Get the roles stored on the path of an object, also if it was deleted.

    Args:
        client: Test client.
        object_id: Object identifier.

    Returns:
        Subject type, subject and role of each role.
    """
    with client.application.test_request_context():
        return {
            (role.subject_type, role.subject, role.role)
            for role in permissions.list_roles(permissions.object_path(object_id))
        }


def test_deletion_revokes_maintainers(client: FlaskClient) -> None:
    """Deleting an object keeps only the owner roles on its identifier.

    Args:
        client: Test client.
    """
    assert _put(client, USER).status_code == 200
    assert _grant(client, OBJECT_ID, COLLEAGUE, "maintainer").status_code == 200
    response = _grant(client, OBJECT_ID, USERS_GROUP, "maintainer", group=True)
    assert response.status_code == 200
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    assert _path_roles(client, OBJECT_ID) == {("user", namespaced(USER), "owner")}


def test_request_start_recorded(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The start of a request is recorded before its policies are enforced.

    An object deleted and registered again after the policies of a request
    were enforced is refused (`409`), without patching the start.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the enforcement of the policies.
    """
    assert _put(client, USER).status_code == 200
    is_permitted = enforcement.is_permitted
    nested = client.application.test_client()

    def reregister_after(*args: Any, **kwargs: Any) -> bool:
        permitted = is_permitted(*args, **kwargs)
        monkeypatch.setattr(enforcement, "is_permitted", is_permitted)
        _reregister(objects, USER, nested)
        return permitted

    monkeypatch.setattr(enforcement, "is_permitted", reregister_after)
    response = client.delete(PATH, headers=make_headers(ADMIN))
    assert response.status_code == 409, body(response)
    assert body(_roles(client, OBJECT_ID)) == _successor_roles()


def test_concurrent_reuse_after_winner(
    client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A former owner reusing an identifier after another did gets `403`.

    And doesn't revoke the roles of the other's new object.

    Args:
        client: Test client.
        monkeypatch: Patch of the claim of the identifier.
    """
    assert _put(client, USER).status_code == 200
    assert _grant(client, OBJECT_ID, COLLEAGUE, "owner").status_code == 200
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    claim = server.claim
    nested = client.application.test_client()

    def winner_first(object_id: str) -> permissions.Claim | None:
        monkeypatch.setattr(server, "claim", claim)
        assert _put(nested, COLLEAGUE, name="winner").status_code == 200
        return claim(object_id)

    monkeypatch.setattr(server, "claim", winner_first)
    assert _put(client, USER).status_code == 403
    assert body(_roles(client, OBJECT_ID)) == _owner(COLLEAGUE)


def test_concurrent_reuse_claimed(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A former owner can't reuse an identifier while another one does.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the revocation of the former owners' roles.
    """
    assert _put(client, USER).status_code == 200
    assert _grant(client, OBJECT_ID, COLLEAGUE, "owner").status_code == 200
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    take_roles = server.take_roles
    nested = client.application.test_client()
    statuses: list[int] = []

    def other_meanwhile(object_id: str, claimed: permissions.Claim) -> Any:
        monkeypatch.setattr(server, "take_roles", take_roles)
        statuses.append(_put(nested, COLLEAGUE, name="other").status_code)
        return take_roles(object_id, claimed)

    monkeypatch.setattr(server, "take_roles", other_meanwhile)
    assert _put(client, USER, name="first").status_code == 200
    assert statuses == [403]
    assert body(_roles(client, OBJECT_ID)) == _owner(USER)
    stored = objects.find_one({"id": OBJECT_ID})
    assert stored is not None
    assert stored["name"] == "first"


def test_stale_claim_taken_over(
    client: FlaskClient, mongo_client: MongoClient[dict[str, Any]]
) -> None:
    """Claims of requests that stopped expire.

    Args:
        client: Test client.
        mongo_client: MongoDB client.
    """
    _put_and_delete(client)
    mongo_client[DB][permissions.RESERVATIONS].update_one(
        {"id": OBJECT_ID},
        {
            "$set": {
                "claim": "stopped",
                "claimed_at": datetime.now(UTC) - permissions.CLAIM_TIMEOUT * 2,
            }
        },
    )
    assert _put(client, STRANGER).status_code == 403
    assert _put(client, USER).status_code == 200


def test_release_keeps_later_reservation(
    client: FlaskClient,
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reusing an identifier releases only the reservation it claimed.

    Not one of a deletion of the new object right after it was owned.

    Args:
        client: Test client.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the release of the reservation.
    """
    _put_and_delete(client)
    release = server.release
    nested = client.application.test_client()

    def delete_first(object_id: str, claimed: permissions.Claim) -> None:
        response = nested.delete(PATH, headers=make_headers(USER))
        assert response.status_code == 200, body(response)
        release(object_id, claimed)

    monkeypatch.setattr(server, "release", delete_first)
    assert _put(client, USER).status_code == 200
    assert [r["id"] for r in _reservations(mongo_client)] == [OBJECT_ID]
    monkeypatch.undo()
    assert _put(client, STRANGER).status_code == 403
    assert _put(client, USER).status_code == 200


def test_stale_delete_keeps_successor_roles(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deletion whose object was registered again meanwhile changes nothing.

    It gets `409`; the successor keeps its maintainers, and no reservation is
    written.

    Args:
        client: Test client.
        objects: Collection `objects`.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the reservation of the identifier.
    """
    assert _put(client, USER).status_code == 200
    reserve = server.reserve
    nested = client.application.test_client()

    def reregister_first(object_id: str, stored_id: Any) -> bool:
        monkeypatch.setattr(server, "reserve", reserve)
        _reregister(objects, USER, nested)
        return reserve(object_id, stored_id)

    monkeypatch.setattr(server, "reserve", reregister_first)
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 409
    assert body(_roles(client, OBJECT_ID)) == _successor_roles()
    assert _reservations(mongo_client) == []


def test_reuse_owner_fails(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the owner can't be granted on reuse, the former owners keep their claim.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the grant of the owner role.
    """
    assert _put(client, USER).status_code == 200
    assert _grant(client, OBJECT_ID, COLLEAGUE, "owner").status_code == 200
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200

    def fail(path: str) -> None:
        raise RuntimeError("Can't store roles")

    monkeypatch.setattr(permissions, "add_owner", fail)
    assert _put(client, USER).status_code == 500
    monkeypatch.undo()
    assert objects.count_documents({}) == 0
    assert _put(client, STRANGER).status_code == 403
    assert _put(client, COLLEAGUE).status_code == 200


def test_deletion_fails(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If deleting fails after the reservation, the object stays with its owner.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the deletion of the stored object.
    """
    assert _put(client, USER).status_code == 200

    def fail(stored_id: Any) -> bool:
        raise RuntimeError("Database down")

    monkeypatch.setattr(server, "_delete_stored", fail)
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 500
    monkeypatch.undo()
    assert objects.count_documents({"id": OBJECT_ID}) == 1
    assert body(_roles(client, OBJECT_ID)) == _owner(USER)
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200


def test_deleted_after_reserved(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An object deleted by another request after the reservation isn't found.

    The identifier stays reserved.

    Args:
        client: Test client.
        objects: Collection `objects`.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the deletion of the stored object.
    """
    assert _put(client, USER).status_code == 200
    delete_stored = server._delete_stored

    def delete_first(stored_id: Any) -> bool:
        objects.delete_one({"_id": stored_id})
        return delete_stored(stored_id)

    monkeypatch.setattr(server, "_delete_stored", delete_first)
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 404
    assert [r["id"] for r in _reservations(mongo_client)] == [OBJECT_ID]


def test_claim_needs_reservation_before_request(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request can't claim a reservation of a deletion after it started.

    As it was authorized against the owners of an earlier deletion: a former
    co-owner can't take over an identifier that another owner registered
    again alone and deleted meanwhile.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the claim of the identifier.
    """
    assert _put(client, USER).status_code == 200
    assert _grant(client, OBJECT_ID, COLLEAGUE, "owner").status_code == 200
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    claim = server.claim
    nested = client.application.test_client()

    def reuse_and_delete_first(object_id: str) -> Any:
        monkeypatch.setattr(server, "claim", claim)
        assert _put(nested, COLLEAGUE).status_code == 200
        assert nested.delete(PATH, headers=make_headers(COLLEAGUE)).status_code == 200
        return claim(object_id)

    monkeypatch.setattr(server, "claim", reuse_and_delete_first)
    assert _put(client, USER).status_code == 403
    monkeypatch.undo()
    assert objects.count_documents({}) == 0
    assert _put(client, USER).status_code == 403
    assert _put(client, COLLEAGUE).status_code == 200


def test_reuse_owner_forbidden(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If granting the owner is refused on reuse, the former owners keep their claim.

    As when a caller names a user to act for without being allowed to.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the grant of the owner role.
    """
    assert _put(client, USER).status_code == 200
    assert _grant(client, OBJECT_ID, COLLEAGUE, "owner").status_code == 200
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200

    def refuse(path: str) -> None:
        raise server.Forbidden

    monkeypatch.setattr(permissions, "add_owner", refuse)
    assert _put(client, USER).status_code == 403
    monkeypatch.undo()
    assert objects.count_documents({}) == 0
    assert _put(client, STRANGER).status_code == 403
    assert _put(client, COLLEAGUE).status_code == 200


def test_reuse_object_registered_after_claim(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A claim is given up if an object was registered with the identifier.

    For example, if a late deletion renewed the reservation of an
    identifier while another request registered it again: the roles of that
    object aren't revoked.

    Args:
        client: Test client.
        objects: Collection `objects`.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the claim of the identifier.
    """
    _put_and_delete(client)
    claim = server.claim

    def register_after(object_id: str) -> Any:
        claimed = claim(object_id)
        objects.insert_one({**drs_object(), "id": object_id, "name": "other"})
        return claimed

    monkeypatch.setattr(server, "claim", register_after)
    assert _put(client, USER).status_code == 403
    reservations = _reservations(mongo_client)
    assert [set(r) for r in reservations] == [{"id", "deleted_at", "generation"}]


class _Crash(BaseException):
    """A process stopping during a request (no cleanup runs)."""


def _expire_claim(mongo_client: MongoClient[dict[str, Any]]) -> None:
    """Let the claim on the reservation of `OBJECT_ID` expire.

    Args:
        mongo_client: MongoDB client.
    """
    mongo_client[DB][permissions.RESERVATIONS].update_one(
        {"id": OBJECT_ID, "claim": {"$exists": True}},
        {"$set": {"claimed_at": datetime.now(UTC) - permissions.CLAIM_TIMEOUT * 2}},
    )


def _reserved_by_two(client: FlaskClient) -> None:
    """Register `OBJECT_ID` as `USER`, add `COLLEAGUE` as owner, delete it.

    Args:
        client: Test client.
    """
    assert _put(client, USER).status_code == 200
    assert _grant(client, OBJECT_ID, COLLEAGUE, "owner").status_code == 200
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200


def test_release_same_millisecond(
    client: FlaskClient,
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reservation renewed in the same millisecond isn't released.

    Each reservation has a generation of its own.

    Args:
        client: Test client.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the time and of the release.
    """
    _put_and_delete(client)
    frozen = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=10)
    monkeypatch.setattr(permissions, "now", lambda: frozen)
    release = server.release
    nested = client.application.test_client()

    def delete_first(object_id: str, claimed: permissions.Claim) -> None:
        response = nested.delete(PATH, headers=make_headers(USER))
        assert response.status_code == 200, body(response)
        release(object_id, claimed)

    monkeypatch.setattr(server, "release", delete_first)
    assert _put(client, USER).status_code == 200
    assert [r["id"] for r in _reservations(mongo_client)] == [OBJECT_ID]
    monkeypatch.undo()
    assert _put(client, STRANGER).status_code == 403


def test_interrupted_reuse_recovered(
    client: FlaskClient,
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Roles taken by a request that stopped are restored once its claim expires.

    Args:
        client: Test client.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the registration of objects.
    """
    _reserved_by_two(client)

    def crash(*args: Any, **kwargs: Any) -> Any:
        raise _Crash

    monkeypatch.setattr(server, "register_object", crash)
    with pytest.raises(_Crash):
        _put(client, USER)
    monkeypatch.undo()
    reservations = _reservations(mongo_client)
    assert len(reservations[0]["roles"]) == 2
    assert _path_roles(client, OBJECT_ID) == set()
    assert _put(client, COLLEAGUE).status_code == 403
    _expire_claim(mongo_client)
    assert _put(client, STRANGER).status_code == 403
    assert _path_roles(client, OBJECT_ID) == {
        ("user", namespaced(USER), "owner"),
        ("user", namespaced(COLLEAGUE), "owner"),
    }
    assert _put(client, COLLEAGUE).status_code == 200
    assert body(_roles(client, OBJECT_ID)) == _owner(COLLEAGUE)


def test_expired_claimant_touches_no_roles(
    client: FlaskClient,
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request whose claim expired doesn't restore roles on a successor.

    Args:
        client: Test client.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the registration of objects.
    """
    _reserved_by_two(client)
    nested = client.application.test_client()
    register = server.register_object

    def other_then_fail(*args: Any, **kwargs: Any) -> Any:
        monkeypatch.setattr(server, "register_object", register)
        _expire_claim(mongo_client)
        assert _put(nested, COLLEAGUE, name="other").status_code == 200
        raise RuntimeError("Database down")

    monkeypatch.setattr(server, "register_object", other_then_fail)
    assert _put(client, USER).status_code == 500
    monkeypatch.undo()
    assert body(_roles(client, OBJECT_ID)) == _owner(COLLEAGUE)
    assert _reservations(mongo_client) == []


def test_claim_lost_before_owned(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request that lost its claim before owning the object deletes it again.

    Args:
        client: Test client.
        objects: Collection `objects`.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the registration of objects.
    """
    _put_and_delete(client)
    register = server.register_object

    def lose_claim(*args: Any, **kwargs: Any) -> Any:
        registered = register(*args, **kwargs)
        mongo_client[DB][permissions.RESERVATIONS].update_one(
            {"id": OBJECT_ID}, {"$unset": {"claim": ""}}
        )
        return registered

    monkeypatch.setattr(server, "register_object", lose_claim)
    assert _put(client, USER).status_code == 409
    assert objects.count_documents({}) == 0


@pytest.mark.parametrize("method", ["PUT", "POST"])
def test_reserved_after_lookup(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    method: str,
) -> None:
    """An object whose identifier was reserved after its lookup is deleted again.

    As when a deletion reserves the identifier between the lookup and the
    insert: `PUT` gets `403`, `POST` `409`.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the lookup of reservations and of the
            identifier generation.
        method: How the object is registered.
    """
    _put_and_delete(client)
    is_reserved = server.is_reserved
    looked_up: list[str] = []

    def not_yet_reserved(object_id: str) -> bool:
        # The first lookup happens before the identifier is reserved
        looked_up.append(object_id)
        return len(looked_up) > 1 and is_reserved(object_id)

    monkeypatch.setattr(server, "is_reserved", not_yet_reserved)
    monkeypatch.setattr(register_objects, "generate_id", lambda **_: OBJECT_ID)
    path = f"{OBJECTS}/register" if method == "POST" else PATH
    response = client.open(
        path, method=method, json=drs_object(), headers=make_headers(STRANGER)
    )
    assert response.status_code == (409 if method == "POST" else 403), body(response)
    monkeypatch.undo()
    assert objects.count_documents({}) == 0
    assert _put(client, STRANGER).status_code == 403
    assert _put(client, USER).status_code == 200


def test_stale_request_same_millisecond(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An object registered in the millisecond a request started counts as later.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the start of the request.
    """
    assert _put(client, USER).status_code == 200
    stored = objects.find_one({"id": OBJECT_ID})
    assert stored is not None
    started = stored[register_objects.CREATED_AT].replace(tzinfo=UTC) + timedelta(
        microseconds=500
    )
    monkeypatch.setattr(permissions, "request_started", lambda: started)
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 409
    monkeypatch.undo()
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200


def test_claim_same_millisecond(
    client: FlaskClient,
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reservation of the millisecond a request started can't be claimed.

    Args:
        client: Test client.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the start of the request.
    """
    _put_and_delete(client)
    deleted_at = _reservations(mongo_client)[0]["deleted_at"]
    started = deleted_at.replace(tzinfo=UTC) + timedelta(microseconds=500)
    monkeypatch.setattr(permissions, "request_started", lambda: started)
    assert _put(client, USER).status_code == 403
    monkeypatch.undo()
    assert _put(client, USER).status_code == 200


def test_deleted_while_owned_on_reuse(
    client: FlaskClient,
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reused object deleted while it is owned leaves the former owners' claim.

    Args:
        client: Test client.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the grant of the owner role.
    """
    _reserved_by_two(client)
    add_owner = permissions.add_owner
    nested = client.application.test_client()

    def delete_first(path: str) -> Any:
        monkeypatch.setattr(permissions, "add_owner", add_owner)
        assert nested.delete(PATH, headers=make_headers(ADMIN)).status_code == 200
        return add_owner(path)

    monkeypatch.setattr(permissions, "add_owner", delete_first)
    assert _put(client, USER).status_code == 200
    monkeypatch.undo()
    assert [r["id"] for r in _reservations(mongo_client)] == [OBJECT_ID]
    assert _put(client, STRANGER).status_code == 403
    assert _put(client, COLLEAGUE).status_code == 200


def test_reserve_fails_keeps_maintainers(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If revoking the maintainers fails, the object keeps them.

    The reservation is written first; a retry completes the deletion.

    Args:
        client: Test client.
        objects: Collection `objects`.
        monkeypatch: Patch of the revocation of roles.
    """
    assert _put(client, USER).status_code == 200
    assert _grant(client, OBJECT_ID, COLLEAGUE, "maintainer").status_code == 200

    def fail(**kwargs: Any) -> bool:
        raise RuntimeError("Database down")

    monkeypatch.setattr(permissions, "remove_resource_role", fail)
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 500
    monkeypatch.undo()
    assert objects.count_documents({}) == 1
    assert (
        "user",
        namespaced(COLLEAGUE),
        "maintainer",
    ) in _path_roles(client, OBJECT_ID)
    assert client.delete(PATH, headers=make_headers(USER)).status_code == 200
    assert _path_roles(client, OBJECT_ID) == {("user", namespaced(USER), "owner")}


def test_late_maintainer_cant_reuse(client: FlaskClient) -> None:
    """A maintainer role left on a reserved identifier doesn't allow reuse.

    For example, granted while the object was deleted: only owners (and
    admins, and operators' rules) may register it again.

    Args:
        client: Test client.
    """
    _put_and_delete(client)
    with client.application.test_request_context():
        permissions.add_resource_role(
            subject=namespaced(COLLEAGUE),
            role="maintainer",
            resource=permissions.object_path(OBJECT_ID),
        )
    assert _put(client, COLLEAGUE).status_code == 403


def test_claim_lost_before_roles_taken(
    client: FlaskClient,
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request that lost its claim before taking the roles touches none.

    Args:
        client: Test client.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the claim of the identifier.
    """
    _reserved_by_two(client)
    claim = server.claim

    def lose_claim(object_id: str) -> permissions.Claim | None:
        claimed = claim(object_id)
        mongo_client[DB][permissions.RESERVATIONS].update_one(
            {"id": object_id}, {"$unset": {"claim": ""}}
        )
        return claimed

    monkeypatch.setattr(server, "claim", lose_claim)
    assert _put(client, USER).status_code == 409
    monkeypatch.undo()
    assert _path_roles(client, OBJECT_ID) == {
        ("user", namespaced(USER), "owner"),
        ("user", namespaced(COLLEAGUE), "owner"),
    }


def test_recovery_claims_first(
    client: FlaskClient,
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restoring a stopped request's roles doesn't race with a reuse.

    A former owner reusing the identifier while another request restores
    the roles gets `403` (retry), and the restored roles don't land on a new
    object.

    Args:
        client: Test client.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the registration of objects and of the
            existence check of the recovery.
    """
    _reserved_by_two(client)

    def crash(*args: Any, **kwargs: Any) -> Any:
        raise _Crash

    monkeypatch.setattr(server, "register_object", crash)
    with pytest.raises(_Crash):
        _put(client, USER)
    monkeypatch.undo()
    _expire_claim(mongo_client)
    object_exists = permissions.object_exists
    nested = client.application.test_client()
    statuses: list[int] = []

    def reuse_meanwhile(object_id: str) -> bool:
        monkeypatch.setattr(permissions, "object_exists", object_exists)
        statuses.append(_put(nested, COLLEAGUE).status_code)
        return object_exists(object_id)

    monkeypatch.setattr(permissions, "object_exists", reuse_meanwhile)
    assert _put(client, STRANGER).status_code == 403
    monkeypatch.undo()
    assert statuses == [403]
    assert _path_roles(client, OBJECT_ID) == {
        ("user", namespaced(USER), "owner"),
        ("user", namespaced(COLLEAGUE), "owner"),
    }
    assert _put(client, COLLEAGUE).status_code == 200
    assert body(_roles(client, OBJECT_ID)) == _owner(COLLEAGUE)


def test_reuse_blocked_keeps_roles_for_recovery(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    mongo_client: MongoClient[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reuse blocked by another object keeps the roles for recovery.

    As when a request that lost its claim stores its object late, and then
    deletes it again: the former owners don't lose their claim.

    Args:
        client: Test client.
        objects: Collection `objects`.
        mongo_client: MongoDB client.
        monkeypatch: Patch of the registration of objects.
    """
    _reserved_by_two(client)
    register = server.register_object

    def other_first(*args: Any, **kwargs: Any) -> Any:
        objects.insert_one({**drs_object(), "id": OBJECT_ID, "name": "late"})
        return register(*args, **kwargs)

    monkeypatch.setattr(server, "register_object", other_first)
    assert _put(client, COLLEAGUE).status_code == 403
    monkeypatch.undo()
    reservations = _reservations(mongo_client)
    assert len(reservations[0]["roles"]) == 2
    with client.application.app_context():
        permissions.recover(OBJECT_ID)
    assert _reservations(mongo_client)[0]["roles"] == reservations[0]["roles"]
    objects.delete_one({"id": OBJECT_ID})
    assert _put(client, STRANGER).status_code == 403
    assert _put(client, COLLEAGUE).status_code == 200
    assert body(_roles(client, OBJECT_ID)) == _owner(COLLEAGUE)
