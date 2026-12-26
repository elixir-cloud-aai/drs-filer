"""Tests of the shipped app config and the Compose overlay."""

from pathlib import Path
import string
import tomllib

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "drs_filer" / "config.yaml"
DEV_OVERLAY_PATH = ROOT / "config.dev.yaml"
# HTTP methods of the Path Item Objects of OpenAPI 3
METHODS = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
# Controllers of the roles on objects, the only other module of the package
# that operations name
PERMISSIONS_CONTROLLER = "drs_filer.ga4gh.drs.permissions"


def test_debug_mode_off() -> None:
    """The shipped config disables Flask's debug mode.

    Debug mode can enable the Werkzeug debugger, which allows code execution
    for anyone who can reach an error page.
    """
    server = yaml.safe_load(CONFIG_PATH.read_text())["server"]
    assert server["debug"] is False


def test_operations_routed_to_package() -> None:
    """All operations are routed to the controllers of the installed package.

    FOCA adds `drs_filer.ga4gh.drs.server` to all operations
    (`add_operation_fields`), unless they name another controller of the
    package, which only the roles on objects do
    (`drs_filer.ga4gh.drs.permissions`). Connexion reads
    `x-openapi-router-controller` for OpenAPI 3; the vendored specification
    names `ga4gh.drs.server` in
    `x-swagger-router-controller` (of OpenAPI 2), which Connexion ignores
    here, and which wouldn't be importable from an installed package.
    """
    spec = yaml.safe_load(CONFIG_PATH.read_text())["api"]["specs"]["drs"]
    assert spec["add_operation_fields"] == {
        "x-openapi-router-controller": "drs_filer.ga4gh.drs.server"
    }
    assert spec["path"]
    for path in spec["path"]:
        content = yaml.safe_load((CONFIG_PATH.parent / path).read_text())
        operations = [
            operation
            for path_item in content["paths"].values()
            for method, operation in path_item.items()
            if method in METHODS
        ]
        assert operations, path
        for operation in operations:
            # Only the roles on objects go to FOCA's role controllers, via
            # the package's own module
            controller = operation.get("x-openapi-router-controller")
            assert controller in (None, PERMISSIONS_CONTROLLER), path


def test_dev_overlay() -> None:
    """The Compose overlay sets the host it publishes the app on.

    It sets the host name for the `self_uri` of objects
    (`drs://localhost/<id>`), trusts a fictitious issuer, as the app refuses
    to start without one, accepts tokens for any audience and starts without
    admins; it changes nothing else, so that it keeps Flask's debug mode off
    and authentication on.
    """
    overlay = yaml.safe_load(DEV_OVERLAY_PATH.read_text())
    assert overlay == {
        "security": {
            "auth": {
                "issuers": ["https://login.example.org/oidc/"],
                "verify_audience": False,
            },
            "access_control": {"require_admin": False, "claim_groups": "groups"},
        },
        "custom": {"drs": {"hostname": "localhost"}},
    }


def test_noauth_overlay() -> None:
    """The overlay without authentication changes only `disable_auth`."""
    overlay = yaml.safe_load((ROOT / "config.noauth.yaml").read_text())
    assert overlay == {"api": {"specs": {"drs": {"disable_auth": True}}}}


def test_auth_without_deployment_defaults() -> None:
    """The shipped config trusts no issuer and maps no group to `admin`.

    Each deployment sets its own (the app refuses to start without them);
    access control is enabled and enforced, and admins are required.
    Any authenticated user may register objects and read (where reads need
    login); owners and maintainers change their objects (roles on objects,
    `tests/api/test_ownership.py`); no rule allows listing the objects or
    posting the service info (admins only).
    """
    security = yaml.safe_load(CONFIG_PATH.read_text())["security"]
    assert security["auth"]["issuers"] == []
    assert "audience" not in security["auth"]
    assert security["auth"]["verify_token_type"] is True
    access_control = security["access_control"]
    assert access_control["enabled"] is True
    assert access_control["enforce"] is True
    assert access_control["require_enforced"] is True
    assert access_control["require_admin"] is True
    assert access_control["resource_roles"] == ["owner", "maintainer"]
    assert access_control["keep_group_subjects"] is True
    assert "group_mapping" not in access_control
    objects = "/ga4gh/drs/v1/objects"
    assert access_control["policies"] == {
        "register-objects": ["p", "*", f"{objects}/register", "POST"],
        "owners-change-objects": [
            "p",
            "owner",
            f"{objects}/:object_id",
            "(PUT)|(DELETE)",
        ],
        "owners-delete-access-methods": [
            "p",
            "owner",
            f"{objects}/:object_id/access/:access_id",
            "DELETE",
        ],
        "owners-list-permissions": [
            "p",
            "owner",
            f"{objects}/:object_id/permissions",
            "GET",
        ],
        "owners-change-permissions": [
            "p",
            "owner",
            f"{objects}/:object_id/permissions/users/*",
            "(PUT)|(DELETE)",
        ],
        "owners-change-group-permissions": [
            "p",
            "owner",
            f"{objects}/:object_id/permissions/groups/*",
            "(PUT)|(DELETE)",
        ],
        "maintainers-delete-access-methods": [
            "p",
            "maintainer",
            f"{objects}/:object_id/access/:access_id",
            "DELETE",
        ],
        "get-access-urls": [
            "p",
            "*",
            f"{objects}/:object_id/access/:access_id",
            "GET|HEAD",
        ],
        "get-objects": ["p", "*", f"{objects}/:object_id", "GET|HEAD"],
    }
    spec = yaml.safe_load(CONFIG_PATH.read_text())["api"]["specs"]["drs"]
    assert spec["disable_auth"] is False


def test_access_urls_patch_applied() -> None:
    """The base config requires login for access URLs, with the shipped patch.

    The patch and the opt-in patch for the other reads are package data.
    """
    spec = yaml.safe_load(CONFIG_PATH.read_text())["api"]["specs"]["drs"]
    assert spec["patches"] == ["api/patches/login-for-access-urls.yaml"]
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text())
    patterns = pyproject["tool"]["setuptools"]["package-data"]["drs_filer"]
    assert "api/patches/*.yaml" in patterns
    for name in ("login-for-access-urls.yaml", "login-for-reads.yaml"):
        assert (CONFIG_PATH.parent / "api" / "patches" / name).is_file()


def test_id_charsets_literal() -> None:
    """Identifiers are drawn from the characters of the shipped config.

    The characters are listed themselves (no expression), and are those that
    earlier versions evaluated `string.ascii_letters + string.digits +
    ".-_~"` to: letters, digits and the unreserved characters of URLs.
    """
    custom = yaml.safe_load(CONFIG_PATH.read_text())["custom"]
    expected = string.ascii_letters + string.digits + ".-_~"
    for section in ("objects", "access_methods"):
        assert custom[section]["id"] == {"charset": expected, "length": 6}


def test_service_info_defaults() -> None:
    """The service info is that of a DRS 1.5.0, with the package's version.

    `version` isn't set, so that it is that of the installed package.
    """
    service_info = yaml.safe_load(CONFIG_PATH.read_text())["service_info"]
    assert service_info["package"] == "drs-filer"
    assert "version" not in service_info["service"]
    assert service_info["service"]["type"] == {
        "group": "org.ga4gh",
        "artifact": "drs",
        "version": "1.5.0",
    }
