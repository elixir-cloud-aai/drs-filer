"""App tests of the limits of requests and objects.

Bodies are limited in size (`server.max_content_length`, and
`custom.requests.max_read_body_size` for requests that read or delete), in
the number of their values (`custom.requests.max_values`) and in their
nesting (`MAX_DEPTH`), before they are validated; objects by the registration
schemas and by what MongoDB can store.
"""

from collections.abc import Callable
import io
import json
from pathlib import Path
import re
from typing import Any

import bson
from flask.testing import FlaskClient
from pymongo.collection import Collection
from pymongo.errors import DocumentTooLarge, OperationFailure, WriteError
import pytest
import yaml

from drs_filer.app import create_app
from drs_filer.ga4gh.drs.endpoints.register_objects import TOO_LARGE_CODES
from drs_filer.request_limits import MAX_DEPTH
from tests.conftest import USER, admin_client, make_headers
from tests.mock_data import API, body, drs_object, validate_error

ROOT = Path(__file__).parents[2]
MAX_BODY_SIZE = 1024 * 1024
MAX_READ_BODY_SIZE = 128 * 1024
MAX_VALUES = 10000
MAX_BULK_LENGTH = 100
MAX_SIZE = 2**63 - 1
JSON = "application/json"
# The passport operations, which are public
PASSPORT_PATHS = ["/objects", "/objects/x", "/objects/access", "/objects/x/access/y"]


class CountingStream(io.BytesIO):
    """Request body that counts the bytes read from it."""

    count = 0

    def read(self, size: int | None = -1, /) -> bytes:
        """Read from the body.

        Args:
            size: Maximum number of bytes to read.

        Returns:
            The bytes read.
        """
        data = super().read(size)
        self.count += len(data)
        return data

    def readinto(self, buffer: Any, /) -> int:
        """Read from the body into a buffer.

        Args:
            buffer: The buffer.

        Returns:
            Number of bytes read.
        """
        count = super().readinto(buffer)
        self.count += count
        return count


def _chunked(stream: io.BytesIO) -> dict[str, Any]:
    """Get the arguments of a request whose body has no declared size.

    Args:
        stream: The body.

    Returns:
        Arguments of the test client, as Gunicorn passes chunked bodies.
    """
    return {
        "input_stream": stream,
        "content_type": JSON,
        "headers": {"Transfer-Encoding": "chunked"},
        "environ_overrides": {"wsgi.input_terminated": True},
    }


def _nested(levels: int) -> dict[str, Any]:
    """Get an object whose JSON body has a number of levels.

    Args:
        levels: Nesting of arrays and objects of the body, an odd number: the
            object has one, and each level of `contents` two.

    Returns:
        Request body.
    """
    content: dict[str, Any] = {"name": "inner", "id": "x"}
    for _ in range((levels - 3) // 2):
        content = {"name": "bundle", "contents": [content]}
    return {**drs_object(), "contents": [content]}


def _with_values(count: int) -> dict[str, Any]:
    """Get an object whose JSON body has a number of values.

    Args:
        count: Number of values: each object, array, string and number.

    Returns:
        Request body.
    """
    # The object, its size, time and `contents`; `checksums` has four
    values = 1 + 1 + 1 + 1 + 4
    contents: list[dict[str, Any]] = [{"name": "a"}] * ((count - values) // 2)
    if (count - values) % 2:
        contents[0] = {"name": "a", "id": "x"}
    return {
        "size": 1,
        "created_time": "2024-06-12T12:58:19Z",
        "checksums": [{"checksum": "a", "type": "md5"}],
        "contents": contents,
    }


def _assert_problem(response: Any, status: int, detail: str | None = None) -> None:
    """Check that a response is an error with problem details.

    Args:
        response: Response of the test client.
        status: Expected status code.
        detail: Expected `detail`, if any.
    """
    problem = body(response)
    assert response.status_code == status, problem
    validate_error(problem)
    assert problem["status"] == status
    if detail is not None:
        assert problem["detail"] == detail


# Requests that anybody may send


@pytest.mark.parametrize("path", PASSPORT_PATHS)
def test_passport_operations_ignore_body(
    anonymous_client: FlaskClient, path: str
) -> None:
    """Passport operations get `501` without parsing the body.

    Bodies with a declared size aren't even read.
    """
    stream = CountingStream(b"{" * MAX_BODY_SIZE)
    response = anonymous_client.post(
        f"{API}{path}",
        input_stream=stream,
        content_length=MAX_BODY_SIZE,
        content_type=JSON,
    )
    _assert_problem(response, 501)
    assert stream.count == 0


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("OPTIONS", "/objects"),
        ("OPTIONS", "/objects/x"),
        ("GET", "/objects/x"),
        ("HEAD", "/objects/x"),
        ("GET", "/service-info"),
    ],
)
def test_large_body_of_read_not_parsed(
    anonymous_client: FlaskClient, method: str, path: str
) -> None:
    """Reads with a body above their limit get `413`, and it isn't read."""
    stream = CountingStream(b"{" * (MAX_READ_BODY_SIZE + 1))
    response = anonymous_client.open(
        f"{API}{path}",
        method=method,
        input_stream=stream,
        content_length=MAX_READ_BODY_SIZE + 1,
        content_type=JSON,
    )
    assert response.status_code == 413
    if method != "HEAD":
        _assert_problem(response, 413)
    assert stream.count == 0


def _bulk_body(size: int) -> bytes:
    """Get a bulk request of a size in bytes.

    Args:
        size: Size of the body.

    Returns:
        JSON body, padded with spaces.
    """
    return json.dumps({"bulk_object_ids": ["x"]}).encode().ljust(size)


@pytest.mark.parametrize("chunked", [False, True])
def test_read_body_limit(anonymous_client: FlaskClient, chunked: bool) -> None:
    """Bodies of reads may be as large as the limit, also without a size."""
    for size, status in ((MAX_READ_BODY_SIZE, 200), (MAX_READ_BODY_SIZE + 1, 413)):
        data = _bulk_body(size)
        arguments = (
            _chunked(io.BytesIO(data))
            if chunked
            else {"data": data, "content_type": JSON}
        )
        response = anonymous_client.options(f"{API}/objects", **arguments)
        assert response.status_code == status, body(response)


def test_chunked_body_without_app_limit(
    mongo_client: Any, overlay: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a limit of all bodies, chunked ones of reads are limited still.

    FOCA then doesn't read them, so the app does, up to the limit.
    """
    overlay.write_text(yaml.safe_dump({"server": {"max_content_length": None}}))
    client = create_app().app.test_client()
    data = _bulk_body(MAX_READ_BODY_SIZE)
    response = client.options(f"{API}/objects", **_chunked(io.BytesIO(data)))
    assert response.status_code == 200, body(response)
    stream = CountingStream(_bulk_body(MAX_BODY_SIZE))
    response = client.options(f"{API}/objects", **_chunked(stream))
    _assert_problem(response, 413)
    assert stream.count <= 2 * MAX_READ_BODY_SIZE


def test_longest_bulk_request(anonymous_client: FlaskClient) -> None:
    """Bulk requests of the maximum length fit, also with long identifiers."""
    object_ids = [f"{number:01000}" for number in range(MAX_BULK_LENGTH)]
    response = anonymous_client.options(
        f"{API}/objects", json={"bulk_object_ids": object_ids}
    )
    assert response.status_code == 200, body(response)


@pytest.mark.parametrize("count", [MAX_BULK_LENGTH + 1, 2 * MAX_BULK_LENGTH, 9000])
def test_long_bulk_request_refused(anonymous_client: FlaskClient, count: int) -> None:
    """Longer bulk requests name the maximum, however long they are."""
    response = anonymous_client.options(
        f"{API}/objects", json={"bulk_object_ids": ["x"] * count}
    )
    _assert_problem(
        response,
        413,
        "The bulk request has more identifiers than the service info allows"
        " (`maxBulkRequestLength`).",
    )


def test_bulk_request_with_other_values_refused(anonymous_client: FlaskClient) -> None:
    """Too many values of other fields aren't reported as identifiers."""
    response = anonymous_client.options(
        f"{API}/objects", json={"bulk_object_ids": ["x"], "passports": ["y"] * 200}
    )
    _assert_problem(response, 413, "The request body has too many values.")


def test_values_of_reads_not_validated(
    anonymous_client: FlaskClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reads with more values than a bulk request can have aren't validated.

    Validation takes about 0.1 seconds for 10000 values, and anybody may send
    such requests, also with other methods than those of bulk requests.
    """

    def fail(*args: Any, **kwargs: Any) -> None:
        """Fail as the body must not be validated."""
        raise AssertionError("validated")

    monkeypatch.setattr(
        "connexion.decorators.validation.RequestBodyValidator.validate_schema", fail
    )
    values = ["x"] * (2 * MAX_BULK_LENGTH)
    response = anonymous_client.options(
        f"{API}/objects", json={"bulk_object_ids": values}
    )
    assert response.status_code == 413
    response = anonymous_client.options(f"{API}/objects/x", json=values)
    _assert_problem(response, 413, "The request body has too many values.")


def test_delete_body_limited(client: FlaskClient) -> None:
    """Requests that delete have the lower limit too."""
    response = client.delete(f"{API}/objects/x", data=b"x" * (MAX_READ_BODY_SIZE + 1))
    _assert_problem(response, 413)


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_unknown_path_not_checked(anonymous_client: FlaskClient, method: str) -> None:
    """Paths that nothing serves get `404`, whatever the body."""
    response = anonymous_client.open(
        "/unknown", method=method, data=b"[" * MAX_BODY_SIZE, content_type=JSON
    )
    assert response.status_code == 404


# Writes


def test_write_body_limit(client: FlaskClient) -> None:
    """Bodies of writes may have 1 MiB by default."""
    data = json.dumps(drs_object()).encode()
    for size, status in ((MAX_BODY_SIZE, 200), (MAX_BODY_SIZE + 1, 413)):
        response = client.post(
            f"{API}/objects/register", data=data.ljust(size), content_type=JSON
        )
        assert response.status_code == status, body(response)


def test_values_limit(client: FlaskClient) -> None:
    """Bodies may have 10000 values by default, and such objects are served."""
    response = client.post(f"{API}/objects/register", json=_with_values(MAX_VALUES))
    assert response.status_code == 200, body(response)
    response = client.get(f"{API}/objects/{body(response)}")
    assert response.status_code == 200
    for count in (MAX_VALUES + 1, 3 * MAX_VALUES):
        response = client.post(f"{API}/objects/register", json=_with_values(count))
        _assert_problem(response, 413, "The request body has too many values.")


def test_values_limit_configurable(mongo_client: Any, overlay: Path) -> None:
    """Deployments set how many values bodies may have."""
    overlay.write_text(
        yaml.safe_dump(
            {
                "custom": {
                    "requests": {"max_values": 50},
                    "bulk": {"max_request_length": 10},
                }
            }
        )
    )
    client = admin_client(create_app())
    for count, status in ((50, 200), (51, 413)):
        response = client.post(f"{API}/objects/register", json=_with_values(count))
        assert response.status_code == status, body(response)


def test_values_limit_of_reads(mongo_client: Any, overlay: Path) -> None:
    """The limit of values of reads follows the bulk maximum, if lower."""
    settings = {"requests": {"max_values": 20}, "bulk": {"max_request_length": 18}}
    overlay.write_text(yaml.safe_dump({"custom": settings}))
    client = create_app().app.test_client()
    for count, status in ((18, 200), (19, 413)):
        response = client.options(
            f"{API}/objects", json={"bulk_object_ids": ["x"] * count}
        )
        assert response.status_code == status, body(response)


def test_depth_limit(client: FlaskClient) -> None:
    """Objects can be nested up to the limit, and are then served and listed."""
    deepest = MAX_DEPTH - 1  # objects have an odd number of levels
    obj = _nested(deepest)
    response = client.post(f"{API}/objects/register", json=obj)
    assert response.status_code == 200, body(response)
    response = client.get(f"{API}/objects/{body(response)}")
    assert response.status_code == 200
    assert body(response)["contents"] == obj["contents"]
    assert client.get(f"{API}/objects").status_code == 200
    response = client.post(f"{API}/objects/register", json=_nested(deepest + 2))
    _assert_problem(response, 400, "The request body is nested too deeply.")


@pytest.mark.parametrize("depth", [MAX_DEPTH + 1, 5000, 500000])
def test_deep_arrays_refused(client: FlaskClient, depth: int) -> None:
    """Bodies nested more deeply than Python can parse get `400`, not `500`."""
    response = client.post(
        f"{API}/objects/register", data="[" * depth + "]" * depth, content_type=JSON
    )
    _assert_problem(response, 400, "The request body is nested too deeply.")


@pytest.mark.parametrize("data", [b"{", b"\xff", b"", b"null", b"1" * 5000])
def test_invalid_json_refused(client: FlaskClient, data: bytes) -> None:
    """Bodies that aren't JSON objects are left to the validation (`400`)."""
    response = client.post(f"{API}/objects/register", data=data, content_type=JSON)
    _assert_problem(response, 400)


# Fields of objects


@pytest.mark.parametrize("size", [0, MAX_SIZE])
def test_size_stored(client: FlaskClient, size: int) -> None:
    """Sizes up to the largest integer of MongoDB are stored."""
    response = client.post(
        f"{API}/objects/register", json={**drs_object(), "size": size}
    )
    assert response.status_code == 200, body(response)
    assert body(client.get(f"{API}/objects/{body(response)}"))["size"] == size


@pytest.mark.parametrize("size", [-1, MAX_SIZE + 1, 2**100])
def test_size_out_of_bounds(client: FlaskClient, size: int) -> None:
    """Negative sizes, and those that MongoDB can't store, get `400`."""
    response = client.post(
        f"{API}/objects/register", json={**drs_object(), "size": size}
    )
    _assert_problem(response, 400)


def _access_method(**fields: Any) -> dict[str, Any]:
    """Get an access method.

    Args:
        fields: Fields besides the type.

    Returns:
        The access method, as part of a request body.
    """
    return {"access_methods": [{"type": "https", **fields}]}


def _access_url(**fields: Any) -> dict[str, Any]:
    """Get an access method with an access URL.

    Args:
        fields: Fields of the access URL, which replace the URL's.

    Returns:
        The access method, as part of a request body.
    """
    return _access_method(access_url={"url": "https://example.org/x", **fields})


# Makes the fields of an object with a value of a length, by the documented
# maximum of the length (see "Registering objects" in `docs/api.md`)
FIELDS: dict[str, tuple[int, Callable[[int], dict[str, Any]]]] = {
    "name": (1024, lambda n: {"name": "x" * n}),
    "version": (256, lambda n: {"version": "x" * n}),
    "mime_type": (256, lambda n: {"mime_type": "x" * n}),
    "description": (10000, lambda n: {"description": "x" * n}),
    "created_time": (64, lambda n: {"created_time": _timestamp(n)}),
    "updated_time": (64, lambda n: {"updated_time": _timestamp(n)}),
    "aliases": (1000, lambda n: {"aliases": ["x"] * n}),
    "alias": (1024, lambda n: {"aliases": ["x" * n]}),
    "checksums": (20, lambda n: {"checksums": [{"type": "md5", "checksum": "x"}] * n}),
    "checksum": (1024, lambda n: {"checksums": [{"type": "md5", "checksum": "x" * n}]}),
    "checksum type": (
        64,
        lambda n: {"checksums": [{"type": "x" * n, "checksum": "x"}]},
    ),
    "access_methods": (100, lambda n: {"access_methods": [{"type": "https"}] * n}),
    "cloud": (256, lambda n: _access_method(cloud="x" * n)),
    "region": (256, lambda n: _access_method(region="x" * n)),
    "url": (8192, lambda n: _access_url(url="https://example.org/".ljust(n, "x"))),
    "headers": (50, lambda n: _access_url(headers=["A: b"] * n)),
    "header": (8192, lambda n: _access_url(headers=["A: ".ljust(n, "x")])),
    "content name": (1024, lambda n: {"contents": [{"name": "x" * n}]}),
    "content id": (1024, lambda n: {"contents": [{"name": "x", "id": "x" * n}]}),
    "drs_uris": (
        20,
        lambda n: {"contents": [{"name": "x", "drs_uri": ["drs://example.org/x"] * n}]},
    ),
    "drs_uri": (
        2048,
        lambda n: {
            "contents": [{"name": "x", "drs_uri": ["drs://example.org/".ljust(n, "x")]}]
        },
    ),
}


def _timestamp(length: int) -> str:
    """Get a timestamp of a length, padded with digits of the second."""
    return "2026-01-01T00:00:00.".ljust(length - 1, "0") + "Z"


@pytest.mark.parametrize("field", FIELDS)
def test_field_limits(client: FlaskClient, field: str) -> None:
    """Fields may have the documented length; longer ones get `400`."""
    maximum, make = FIELDS[field]
    for length, status in ((maximum, 200), (maximum + 1, 400)):
        response = client.post(
            f"{API}/objects/register", json={**drs_object(), **make(length)}
        )
        assert response.status_code == status, (length, body(response))


def test_field_limits_patched(mongo_client: Any, overlay: Path) -> None:
    """Deployments change the limits of fields with a patch, as documented.

    The overlay is the example of "Request limits" in `docs/configuration.md`.
    """
    docs = (ROOT / "docs" / "configuration.md").read_text()
    (example,) = [
        text
        for text in re.findall(r"^```yaml\n(.*?)^```", docs, re.MULTILINE | re.DOTALL)
        if "maxItems" in text
    ]
    overlay.write_text(example)
    client = admin_client(create_app())
    for count, status in ((2000, 200), (2001, 400)):
        response = client.post(
            f"{API}/objects/register",
            json={**drs_object(), "aliases": ["x"] * count},
        )
        assert response.status_code == status, body(response)
    # Access URLs still require login
    path_of_url = f"{API}/objects/x/access/y"
    assert create_app().app.test_client().get(path_of_url).status_code == 401


# Objects that MongoDB can't store


@pytest.mark.parametrize(
    "error",
    [
        DocumentTooLarge("too large"),
        *(WriteError("too large", code=code) for code in sorted(TOO_LARGE_CODES)),
    ],
    ids=["driver", *(str(code) for code in sorted(TOO_LARGE_CODES))],
)
@pytest.mark.parametrize("replace", [False, True])
def test_object_too_large_for_database(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    replace: bool,
) -> None:
    """Objects that MongoDB refuses because of their size get `413`.

    Simulated, as the default limits don't allow such objects.
    """
    if replace:
        path = f"{API}/objects/stored"
        assert client.put(path, json=drs_object()).status_code == 200

    def fail(*args: Any, **kwargs: Any) -> None:
        """Fail as for objects that are too large."""
        raise error

    method = "replace_one" if replace else "insert_one"
    monkeypatch.setattr(type(objects), method, fail)
    response = (
        client.put(path, json=drs_object())
        if replace
        else client.post(f"{API}/objects/register", json=drs_object())
    )
    _assert_problem(response, 413, "The object is too large to be stored.")


def test_other_database_errors_not_hidden(
    client: FlaskClient,
    objects: Collection[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Other errors of MongoDB still get `500`."""

    def fail(*args: Any, **kwargs: Any) -> None:
        """Fail for another reason."""
        raise OperationFailure("not authorized", code=13)

    monkeypatch.setattr(type(objects), "insert_one", fail)
    response = client.post(f"{API}/objects/register", json=drs_object())
    _assert_problem(response, 500)


@pytest.mark.parametrize("excess", [-8000, 8000, 32000])
def test_large_object_without_app_limits(
    mongo_client: Any,
    overlay: Path,
    objects: Collection[dict[str, Any]],
    excess: int,
) -> None:
    """With the app's limits raised, MongoDB's own limit gets `413`.

    MongoDB refuses objects that exceed it by less than 16 KiB, PyMongo
    larger ones. Only with a real MongoDB: the in-memory one has no limit.
    """
    if type(objects).__module__.startswith("mongomock"):
        pytest.skip("needs MongoDB (`MONGODB_TEST_URI`)")
    overlay.write_text(
        yaml.safe_dump({"server": {"max_content_length": 32 * 1024 * 1024}})
    )
    client = admin_client(create_app())
    path = f"{API}/objects/stored"
    assert client.put(path, json=drs_object()).status_code == 200
    # About 40 KiB, and 1 KiB, per entry
    contents: list[dict[str, Any]] = [{"name": "x", "drs_uri": ["x" * 2048] * 20}] * 400
    obj = {**drs_object(), "contents": contents}
    missing = 16 * 1024 * 1024 + excess - len(bson.encode(obj))
    contents += [{"name": "x" * 1024}] * (missing // 1050)
    status = 200 if excess < 0 else 413
    for response in (
        client.post(f"{API}/objects/register", json=obj),
        client.put(path, json=obj),
    ):
        assert response.status_code == status, body(response)


def test_user_can_register_within_limits(anonymous_client: FlaskClient) -> None:
    """The limits apply to users who aren't admins in the same way."""
    headers = make_headers(USER)
    for obj, status in ((drs_object(), 200), (_with_values(MAX_VALUES + 1), 413)):
        response = anonymous_client.post(
            f"{API}/objects/register", json=obj, headers=headers
        )
        assert response.status_code == status, body(response)
