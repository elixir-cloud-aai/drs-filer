# Upgrading

The [release notes](changelog.md) list the breaking changes of each release.
This page describes how existing setups and data are affected, and what to
change.

## To version 0.2.0

This is the first release of DRS-Filer. These steps are for deployments from
before it: of images built from the repository's default branch (such as `dev`
and `sha-<commit>`), and of the Helm charts up to version 3.0.0, which the
release replaces despite its lower number (see [Helm chart on
foca-common](#helm-chart-on-foca-common)). New installations don't need them.

The changes are listed newest first. Read all sections up to the version that
you run: a later change can replace a setting of an earlier one.

### Python 3.13

!!! warning "Breaking change"
    The package needs Python 3.13 or later.

The published image has Python 3.13 (it is based on
`elixircloud/foca:0.25.0-py3.13`), so deployments of it need no changes, unless
the identity provider's certificate is from a private certificate authority
(CA). Python 3.13 checks certificates more strictly (as per [RFC
5280](https://www.rfc-editor.org/rfc/rfc5280)): if, for example, the
`basicConstraints` of the CA's certificate aren't marked critical, requests to
the identity provider fail (`CERTIFICATE_VERIFY_FAILED`), and so do logins.
Replace such certificates before upgrading.

If you install the package yourself, or build your own image with it, use
Python 3.13. In a development clone, `uv sync --locked --extra dev` creates the
virtual environment again.

### Limits of requests and objects

!!! warning "Breaking changes"
    Request bodies are limited to 1 MiB (before: 10 MiB) and 10000 values,
    those of requests that read or delete to 128 KiB
    (`custom.requests.max_read_body_size`), and the fields of objects in
    their length. Pages of `GET /objects` can
    have fewer objects than `pageSize` before the last page.

Large requests and objects could take the service down (#162; see [Request
limits](configuration.md#request-limits)). Check deployments and clients:

- **Larger objects:** registrations beyond the limits get `413 Payload Too
  Large` or `400 Bad Request` (see [Registering
  objects](api.md#registering-objects)). If you register such objects, for
  example bundles with thousands of `contents`, raise the limits in the same
  step as the upgrade (earlier versions don't start with
  `custom.requests`), and the CPU and memory of the app with them.
- **Objects stored before** aren't checked: they are served as before,
  whatever their size. Find those that may be expensive to read, for example
  with `mongosh`, and register the ones with thousands of values (for example
  `contents` or `aliases`) again with less metadata, or delete them. Reads take
  as long as an object has values, not bytes, so the query lists all objects
  above 100 KiB, also some that are cheap to read:

    ```javascript
    db.getSiblingDB("drsStore").objects.find(
      {$expr: {$gt: [{$bsonSize: "$$ROOT"}, 102400]}}, {id: 1}
    )
    ```

    Objects with a negative `size`, which are no longer accepted, falsify the
    total size in the service info; find them with `{size: {$lt: 0}}`.
- **Object list:** clients of `GET /objects` that stop at the first page with
  fewer objects than `pageSize` must follow `nextPageToken` until a page has
  none.
- **Passport operations** answer `501 Not Implemented` also to requests with an
  invalid body, which got `400 Bad Request` before.
- **Overlays:** if you raised `custom.bulk.max_request_length` to more than
  9998, raise `custom.requests.max_values` too, or the app doesn't start. If
  you raised it at all, also raise `custom.requests.max_read_body_size` if
  that many identifiers don't fit into 128 KiB, or longer requests get `413`.

### Reserved identifiers

!!! warning "Breaking changes"
    `PUT /objects/{object_id}` on the identifier of a deleted object gets
    `403` unless the user owned the object or is an admin. Deleting an
    object keeps its owner roles. Deleting objects and access methods, and
    the role endpoints, get `409` if the object was registered again after
    the request started.

Deleting an object reserves its identifier for its last owners and admins
(#154; see [Deleted identifiers](access-control.md#deleted-identifiers)):
others get `403 Forbidden` when they register it again. Check deployments
and clients:

- **Identifiers deleted before aren't reserved:** the earlier version
  revoked all roles of a deleted object and kept no record of it, so
  anybody can still register those identifiers. Admins who know such
  identifiers can reserve them by registering a placeholder object under
  each and deleting it, which reserves it for the admin.
- **New collection:** the reservations are stored in the collection
  `deleted_objects` of the database `drsStore`, whose unique index the app
  creates when it starts; overlays need no change, as FOCA merges them
  into the base config. Back it up with the rest of the database: losing
  it releases all reservations.
- **Owner roles stay after deletion:** the roles of the owners of a deleted
  object stay in the collection `policy_rules`, as the record of whom its
  identifier is reserved for; admins see them with FOCA's permissions API.
  To release a reservation (for example on a user's request to delete
  their data), see [Deleted identifiers](access-control.md#deleted-identifiers).
- **New `409 Conflict` answers:** deleting an object or an access method,
  and the role endpoints, answer `409` if the object was registered again
  after the request started; retry the request. The pods of the app need
  synchronized clocks for this check (see [Deleted
  identifiers](access-control.md#deleted-identifiers)).
- **Rolling updates:** pods of the earlier version still delete objects
  without reserving their identifiers, and let anybody register reserved
  ones, until they stop. To cover deletions during the upgrade, stop them
  first, as in [Owners of objects](#owners-of-objects) (also required when
  upgrading from a version before that one).
- **Rolling back** to an earlier version: the earlier version ignores the
  collection `deleted_objects` and the owner roles left on deleted
  identifiers (registering one revokes them), so nothing has to be removed;
  reservations then don't apply until the upgrade again. To remove them,
  drop the collection, for example with `mongosh`:

    ```javascript
    db.getSiblingDB("drsStore").deleted_objects.drop()
    ```

    The owner roles of deleted identifiers (user identifiers among them)
    stay in `policy_rules`; remove those of identifiers that hold no object
    with FOCA's permissions API (`/admin/access-control/`), the role rules
    on `/ga4gh/drs/v1/objects/<object_id>`.

### Owners of objects

!!! warning "Breaking changes"
    Objects have owners and maintainers; any authenticated user can
    register objects. The object list (`GET /objects`) needs an admin's
    token. `PUT /objects/{object_id}` refuses new identifiers with commas
    or line breaks (`400`).

Objects have roles, as tools in TRS-Filer (#95; see [Roles on
objects](access-control.md#roles-on-objects)): any authenticated user can
register objects (`POST /objects/register`, or `PUT /objects/{object_id}`
with a new identifier) and becomes their owner; owners replace and delete
their objects, delete their access methods and manage their roles
(`/objects/{object_id}/permissions`); maintainers delete access methods;
admins do everything. Check deployments and clients:

- **Objects stored before:** they have no owner, so only admins can change
  them, until an admin grants an owner, for example with a token of an
  admin:

    ```bash
    curl -X PUT "https://drs.example.org/ga4gh/drs/v1/objects/<object_id>/permissions/users/<user-id>" \
      -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
      -d '{"role": "owner"}'
    ```

    `<user-id>` is the owner's `sub` claim namespaced by its issuer
    (`<namespace>|<sub>`, see [User
    identifiers](configuration.md#user-identifiers)), URL-encoded. Objects
    without owners need no migration otherwise: they are served as before.
- **Who may register:** users other than admins could not write before;
  now any authenticated user of a trusted issuer (and audience) can
  register objects. To keep registration for admins, remove the rule in an
  overlay (`security.access_control.policies`, `register-objects: null`);
  admins can still grant other users roles on single objects.
- **Object list:** `GET /objects` needs an access token of an admin, as
  only admins may list all objects (`401 Unauthorized` without a token, `403
  Forbidden` for other users). Clients that list objects anonymously or as
  other users get an object by its identifier (`GET
  /objects/{object_id}`) instead. The rule `list-objects` is gone, and
  `api/patches/login-for-reads.yaml` covers only `GET /objects/{object_id}`;
  remove `list-objects` from overlays that set it (for example for readers,
  see [Readers](access-control.md#readers)): as the list now always
  requires a token, such a rule is enforced and lets its subjects (for
  example all users, `"*"`) list all objects.
- **New rules and settings:** `security.access_control.resource_roles`
  (`owner`, `maintainer`), `keep_group_subjects: true` and the rules
  `register-objects`, `owners-*` and `maintainers-*` in the base config.
  Overlays that give `security.access_control.policies` as a list replace
  them, and must add them. Don't map groups to `owner` or `maintainer`
  (`group_mapping`): FOCA refuses to start.
- **Internal fields:** new and replaced objects store who registered them
  and when, and when they last changed (`_createdBy`, `_createdAt`,
  `_updatedAt`), which aren't served. Scripts that read objects from the
  database and send them back as registrations (as in [Access methods
  without identifiers](#access-methods-without-identifiers)) leave them out.
- **Bare subjects:** owners are stored as namespaced users
  (`<namespace>|<sub>`), unless the issuer keeps its subjects bare
  (`namespace: ""`, see [FOCA 0.23](#foca-023)); don't change the
  namespace of an issuer later, or its users lose their roles.
- **Identifiers of new objects:** `PUT /objects/{object_id}` with a new
  identifier that contains a comma or a line break, is `*`, `.` or `..`,
  starts with `:`, or is too long gets `400 Bad Request`, as roles can't be
  stored for it. Stored objects with such identifiers can still be read as
  before, and replaced and deleted by admins.
- **Concurrent changes:** `PUT /objects/{object_id}` gets `409 Conflict` if
  the object was deleted, or deleted and registered again, while it was
  replaced, and `403 Forbidden` if another user registered the identifier
  meanwhile; it never replaces an object other than the one it checked.
- **Required: stop all pods of earlier versions before the new one
  starts.** Pods of earlier versions don't know the internal fields: they
  would serve `_createdBy` (user identifiers) and the timestamps of
  objects that new pods store, in public reads, and drop them when they
  replace an object; they also serve the object list without a token. The
  chart's Deployment uses the strategy `RollingUpdate` (from the FOCA
  library chart, `maxSurge: 25%`), which runs old and new pods side by
  side, so check that the upgrade renders, then scale the app's Deployment
  to `0` (a short downtime; selected by its labels, as its name depends on
  the release name and `fullnameOverride`):

    ```bash
    helm upgrade <release> <chart> -n <namespace> -f <values-file> --dry-run=server
    kubectl scale deployment -n <namespace> --replicas=0 \
      -l app.kubernetes.io/instance=<release>,app.kubernetes.io/name=drs-filer,app.kubernetes.io/component=app
    helm upgrade <release> <chart> -n <namespace> -f <values-file>
    ```

    If `helm upgrade` fails after the scale step, scale the Deployment
    back (`--replicas=<n>`) until the values are fixed.

    With Docker Compose, `docker compose up` stops the old container before
    it starts the new one.
- **Rolling back** to an earlier version: stop all pods of this version,
  then remove the internal fields before the earlier version starts, as it
  would serve them, for example with `mongosh`:

    ```javascript
    db.getSiblingDB("drsStore").objects.updateMany(
      {},
      { $unset: { _createdBy: "", _createdAt: "", _updatedAt: "" } }
    )
    ```

    The roles on objects stay in the collection `policy_rules`; the
    earlier version doesn't use them.

### FOCA 0.25

!!! warning "Breaking change"
    The permissions API refuses users that no trusted issuer has.

DRS-Filer is upgraded from FOCA 0.23 to FOCA 0.25 (#152), on the FOCA image
`elixircloud/foca:0.25.0-py3.12` (Python 3.12, as before), which has the
Debian security updates of glibc (CVE-2026-136270), OpenSSL
(CVE-2026-107494, CVE-2026-124709) and shadow-utils (CVE-2026-150246). The
locked wcmatch is updated to 13.0.2 (CVE-2026-141598), as in that image. See
FOCA's release notes ([0.24.0](https://github.com/elixir-cloud-aai/foca/releases/tag/v0.24.0),
[0.25.0](https://github.com/elixir-cloud-aai/foca/releases/tag/v0.25.0)) and
its [migration guide for
0.24](https://foca.readthedocs.io/en/v0.25.0/migration-0.24/); 0.25 needs no
migration. The stored objects, service info and config overlays need no
changes. Check clients of FOCA's permissions API:

- **Users of no trusted issuer are refused:** creating or updating a rule
  that names a user without the namespace of a trusted issuer (for example,
  `user:alice`) gets `400 Bad Request` with the code `unknown-user`. Before,
  such a rule was stored, but applied to nobody. This holds for the app's
  access control model; rules of custom models aren't checked. Name users as
  `user:<namespace>|<sub>` (see [User
  identifiers](configuration.md#user-identifiers)). Bare users of issuers
  with `namespace: ""` stay valid. Stored rules of refused users can still be
  deleted.

### FOCA 0.23

!!! warning "Breaking change"
    Users are namespaced by their issuer, also with a single trusted
    issuer: roles granted to bare users no longer apply.

DRS-Filer is upgraded from FOCA 0.22 to FOCA 0.23 (#143), on the FOCA image
`elixircloud/foca:0.23.0-py3.12` (Python 3.12, as before; see FOCA's
[release notes](https://github.com/elixir-cloud-aai/foca/releases/tag/v0.23.0)
and [migration guide](https://foca.readthedocs.io/en/v0.23.0/migration-0.23/)).
The stored objects and service info need no changes. Check config overlays
and clients:

- **User identifiers (breaking for roles of users):** users are identified
  by the `sub` claim of their tokens namespaced by the issuer
  (`<namespace>|<sub>`, e.g., `https://login.example.org/oidc/|alice`), also
  with a single trusted issuer (see [User
  identifiers](configuration.md#user-identifiers)). Admins by group (the
  default) are not affected, and DRS-Filer stored no users itself before
  objects had owners (see [Owners of objects](#owners-of-objects)). Roles
  granted to bare users before (`user:alice`)
  no longer apply: config overlays that name them in
  `security.access_control.policies` make the app refuse to start, and roles
  granted via FOCA's permissions API apply to nobody (they stay stored, and
  FOCA warns on startup). To keep them, set
  `namespace: ""` for the issuer before upgrading, which keeps its subjects
  bare:

    ```yaml
    security:
        auth:
            issuers:
                - issuer: https://login.example.org/oidc/
                  namespace: ""
    ```

    Alternatively, name the users namespaced in `policies`, and rewrite the
    roles stored via the permissions API with FOCA's `foca
    namespace-subjects` (see the migration guide). Clients and scripts of
    the permissions API must name users namespaced too.

- **Request size limit:** request bodies are limited (`413 Payload Too
  Large`), by FOCA to 10 MiB by default, and by DRS-Filer to less since (see
  [Limits of requests and objects](#limits-of-requests-and-objects)).
- **Token before body:** writes without a valid token get `401
  Unauthorized` also if their body is larger than the limit, as the token is
  checked before the body is read.
- **Patterns:** values with a trailing newline no longer match the patterns
  of the specification (e.g., `pageToken`), so they get `400 Bad Request`
  from the API's validation, as they did from DRS-Filer's own check.

### Pages of the object list

!!! warning "Breaking change"
    `GET /objects` returns a page of objects instead of an array of all
    objects.

`GET /objects` lists the objects one page at a time (#59; see [Listing
objects](api.md#listing-objects)): the response is an object with the
`objects` of the page, newest registered first, and a `nextPageToken`
unless it is the last page, instead of an array. A page has at most 50
objects unless the request sets `pageSize` (at most 200). Before
upgrading:

- Update clients that list objects (scripts, portals) to read `objects`
  of the response, and to request the next pages with `pageToken`, until
  a page has no `nextPageToken`.
- During a rolling update, pods of the earlier version still return
  arrays until they are replaced, so clients may get either shape. To
  avoid that, stop them before the new ones start, e.g., scale the app's
  Deployment to `0` before `helm upgrade`, as described in [Access tokens
  for writes](#access-tokens-for-writes).
- To change the page sizes, set `custom.objects.list.default_page_size`
  and `max_page_size` (see [Settings](configuration.md#settings)); the
  default can't be larger than the maximum, or the app doesn't start.
  The maximum can be at most 10000.
- Pages are ordered by the database identifiers (`_id`) of the objects,
  which DRS-Filer sets as MongoDB `ObjectId`s. Objects inserted into the
  database by other means (e.g., `mongoimport` or `mongorestore` of data
  of another tool) with other types of `_id` aren't listed (they can still
  be read by their `id`). Check with `db.objects.countDocuments({_id:
  {$not: {$type: "objectId"}}})` in `mongosh` (database `drsStore`); if it
  isn't `0`, export these objects first (e.g., `mongoexport --db drsStore
  --collection objects --query '{"_id": {"$not": {"$type":
  "objectId"}}}'`), then delete them and register them again through the
  API (`PUT /objects/{object_id}`, see [Registering
  objects](api.md#registering-objects)).

### Authorization info

`OPTIONS /objects/{object_id}` and `OPTIONS /objects` serve the
authorization info of objects (#98; see [Authorization
info](access-control.md#authorization-info)), instead of `501`. No action
is needed, but note:

- **Access methods** of served objects have the authorization info of
  their access URLs (`authorizations`); clients that validate objects
  strictly against an older schema may need to accept the field.
- **New setting** `custom.bulk.max_request_length` (default `100`): the
  maximum number of identifiers of `OPTIONS /objects`, served as
  `maxBulkRequestLength` in the service info (was `1`; see [Service
  info](configuration.md#service-info) in the configuration).

### Login for access URLs

!!! warning "Breaking changes"
    Access URLs need an access token by default, and objects are served
    without them.

`GET /objects/{object_id}/access/{access_id}` needs an access token of any
user of a trusted issuer (#96; see [Requiring login for
reads](access-control.md#requiring-login-for-reads)): without a valid one,
it gets `401 Unauthorized`. While access URLs need login, `GET /objects` and
`GET /objects/{object_id}` serve objects without the `access_url` of their
access methods (see [Objects without access
URLs](access-control.md#objects-without-access-urls)); the stored objects
are unchanged. The other reads stay public. Before upgrading:

- If objects have access methods without `access_id` (stored before #121),
  register them again first, as described in [Access methods without
  identifiers](#access-methods-without-identifiers): while access URLs need
  login, these methods are served without their access URL, and can't be
  addressed by `access_id` either, so their access URLs can't be read at
  all.
- Don't reuse objects as `GET` serves them as bodies of `PUT
  /objects/{object_id}` (e.g., in scripts or portals that edit objects):
  without their access URLs, the `PUT` would delete them. Build the body
  from the object as registered.
- Expect `401` responses, which FOCA logs as errors with a traceback, from
  clients that still read access URLs without a token.
- During a rolling update, pods of the earlier version still serve access
  URLs without a token until they are replaced. To close that window,
  stop them before the new ones start, e.g., scale the app's Deployment to
  `0` before `helm upgrade`, as described in [Access tokens for
  writes](#access-tokens-for-writes).

Then, either:

- let the clients that read access URLs send a token, and get access URLs
  by their `access_id` instead of from the objects:

    ```bash
    curl "https://drs.example.org/ga4gh/drs/v1/objects/<object_id>/access/<access_id>" \
      -H "Authorization: Bearer <token>"
    ```

- or keep access URLs public, with an overlay that leaves the patch out
  (`api.specs.drs.patches: []`, see [Public access
  URLs](access-control.md#public-access-urls)). Overlays that already set
  `api.specs.drs.patches` replace the patch of the base config: list
  `api/patches/login-for-access-urls.yaml` in them, unless access URLs are
  to be public.

The app logs on startup whether access URLs need login. The default
policies let any authenticated user read access URLs (`get-access-urls`);
overlays that give `security.access_control.policies` as a list replace
them, and must add the rules of [Requiring login for
reads](access-control.md#requiring-login-for-reads) to let users other
than admins read access URLs.

### DRS URIs

!!! warning "Breaking changes"
    The `self_uri` of objects is a DRS URI, and the public URL
    (`custom.service`) is replaced by the host name
    (`custom.drs.hostname`), which is required.

The `self_uri` of objects is the hostname-based DRS URI
`drs://<hostname>/<id>` (#97), as DRS requires, instead of an HTTP URL
(`<url_prefix>://<external_host>:<external_port>/<api_path>/<id>`). The app
computes it when serving an object, from the configured host name, and no
longer stores it: objects registered by earlier versions are served with
the new `self_uri` (the stored value is ignored), and a changed host name
applies to all objects. See [Host name](configuration.md#host-name).

| Removed | Replacement |
| --- | --- |
| `custom.service.external_host` | `custom.drs.hostname` (required, no default) |
| `custom.service.url_prefix`, `custom.service.external_port`, `custom.service.api_path` | none: DRS clients resolve `drs://<hostname>/<id>` to `https://<hostname>/ga4gh/drs/v1/objects/<id>`, always on port 443 |

Before upgrading:

1. Replace `custom.service` in your overlay with the host name, e.g.:

    ```yaml
    custom:
      drs:
        hostname: drs.example.org
    ```

    The app refuses to start with `custom.service`, or without
    `custom.drs.hostname`. The host name has no scheme, port or path, and
    is a lowercase RFC 1123 host name or an IPv4 address: unlike
    `external_host`, it can't have `_` (e.g., of Docker Compose service
    names), uppercase letters or IPv6 addresses. With
    the Helm chart, `hostName` sets it; remove `config.custom.service` from
    your values file, if set (the chart refuses to render with it).
2. Serve the app via HTTPS on port 443 of that host (e.g., behind an
   ingress that terminates TLS), where DRS clients resolve the URIs to.
3. Update clients that took `self_uri` for a URL to fetch: they resolve
   the DRS URI as above, or build the URL from the identifier.

The `Location` of posted service info (`POST /service-info`) is the
relative reference `service-info`, which resolves to the URL it was posted
to, instead of a URL of the public URL of the config.

Objects that the new version registers or replaces (`POST
/objects/register`, `PUT /objects/{object_id}`) are stored without
`self_uri`, which earlier versions require in their responses: they answer
`500` for these objects, and for `GET /objects` as soon as there is one.
This affects pods of the earlier version during a rolling update (stop
them before the new ones start, e.g., scale the app's Deployment to `0`
before `helm upgrade`, as described in [Access tokens for
writes](#access-tokens-for-writes), or don't write until the upgrade is
done), and rollbacks. Before rolling back (e.g., `helm rollback`), restore
the backup of the database from before the upgrade, or set the `self_uri`
of the objects without one to the earlier form,
`<url_prefix>://<external_host>:<external_port>/<api_path>/<id>` of your
earlier `custom.service` (identifiers aren't percent-encoded there), e.g.,
with `mongosh`:

```javascript
db.getSiblingDB("drsStore").objects.updateMany(
  { self_uri: { $exists: false } },
  [{ $set: { self_uri: { $concat: ["https://drs.example.org:443/ga4gh/drs/v1/", "$id"] } } }]
)
```

### Access tokens for writes

!!! warning "Breaking changes"
    Writes need an access token, and the app refuses to start without an
    identity provider, and without an admin group unless
    `require_admin: false` is set.

Registering, replacing and deleting objects and access methods, and
posting the service info (`POST /objects/register`, `PUT` and `DELETE
/objects/{object_id}`, `DELETE /objects/{object_id}/access/{access_id}`,
`POST /service-info`), need an access token (#94; see [Access
control](access-control.md)). Without a valid one, they get `401
Unauthorized`; with the token of a user who may not do so, `403 Forbidden`.
Any user can register objects, and change those they own; maintainers can
delete access methods (see [Owners of objects](#owners-of-objects)); the rest,
including listing the objects, is for admins. Other reads stay public (except
access URLs, see [Login for access URLs](#login-for-access-urls)). Before
upgrading:

1. Choose the identity provider, register a client for the apps or
   scripts that write (e.g., a portal or a client for scripts), and create
   an admin group (or entitlement) for the users who may change all
   objects. Decide who may register objects: by default, any user of the
   identity provider (see [Who may register
   objects](configuration.md#who-may-register-objects)).
2. Set them in your overlay or the Helm chart's `config` value (see
   [Deployment configuration](configuration.md#deployment-configuration)):
   `security.auth.issuers`, `security.auth.audience`,
   `security.access_control.claim_groups` and
   `security.access_control.group_mapping` (or `require_admin: false`, to
   run without admins). Without them, the app refuses to start, and the
   chart refuses to render: add them to the `config` value of your values
   file (see the example in [Configuration](deployment.md#configuration) of
   the chart's README).
3. Send the token with every write, e.g.:

    ```bash
    curl -X POST "https://drs.example.org/ga4gh/drs/v1/objects/register" \
      -H "Authorization: Bearer <token>" \
      -H "Content-Type: application/json" -d @object.json
    ```

During a rolling update (`helm upgrade`, or replacing containers one by
one), pods of the earlier version keep serving until they are replaced,
and still accept writes without a token, against the same database. To
close that window (at the cost of a short downtime), stop all apps of the
earlier version before the new ones start, e.g., scale the app's
Deployment (`<release>-drs-filer`) to `0` before `helm upgrade`:

```bash
kubectl scale deployment <release>-drs-filer -n <namespace> --replicas=0
```

Or keep writes away from the app (e.g., at the ingress controller) until
the upgrade is done.

FOCA stores the policy rules of access control in the collection
`policy_rules` of the database `drsStore`, which it creates on startup;
the stored objects need no migration. Docker Compose trusts a fictitious
identity provider: to write without one locally, see [Running without
authentication](development.md#running-without-authentication).

### DRS 1.5.0

!!! warning "Breaking changes"
    Registration moved to another path, and the API is OpenAPI 3 at
    another URL.

DRS-Filer serves the GA4GH DRS specification 1.5.0 (OpenAPI 3) instead of
1.1.0 (Swagger 2.0) (#89; see [API](api.md)):

- **Registration moved** from `POST /objects` to `POST /objects/register`,
  with the same request body and response. `POST /objects` is now the bulk
  read of DRS (`GetBulkObjects`), which DRS-Filer doesn't implement: it
  answers `501 Not Implemented`, and doesn't register anything. Update
  clients and scripts that register objects, e.g.:

    ```bash
    curl -X POST "https://drs.example.org/ga4gh/drs/v1/objects/register" \
      -H "Content-Type: application/json" -d @object.json
    ```

    `PUT /objects/{object_id}`, `DELETE /objects/{object_id}`, `DELETE
    /objects/{object_id}/access/{access_id}`, `GET /objects` and `POST
    /service-info` are unchanged.
- **Specification URL:** the specification is served at
  `/ga4gh/drs/v1/openapi.json` (was `/ga4gh/drs/v1/swagger.json`, now
  `404`), as OpenAPI 3. The Swagger UI stays at `/ga4gh/drs/v1/ui/`.
- **New endpoints of DRS** answer `501`: the passport `POST` variants of the
  reads (`POST /objects/{object_id}`, `POST
  /objects/{object_id}/access/{access_id}`, `POST /objects`, `POST
  /objects/access`), which DRS-Filer won't implement (see [Passport POST
  endpoints](api.md#passport-post-endpoints)), and `OPTIONS
  /objects/{object_id}` and `OPTIONS /objects`, for now. Before, they
  answered `405`.
- **Service info:** the base config reports `type.version` `1.5.0` (was
  `1.1.0`); remove `service_info.service.type` from your overlays, if set:
  a type other than `org.ga4gh`, `drs`, `1.5.0` now fails the start. `GET
  /service-info` also serves the fields that DRS 1.5 requires
  (`maxBulkRequestLength` and `drs`, with the object stats
  `drs.objectCount` and `drs.totalObjectSize`, see [Service
  info](api.md#service-info); `custom.stats.enabled: false` leaves the
  stats out). `POST /service-info` refuses these fields and other types
  (`400`).
- **Access methods** can be registered with the DRS 1.5 fields `cloud`,
  `region` and `available`; `authorizations` is refused (`400`), as
  DRS-Filer sets it.
- **Errors** are problem details, as before; the served specification now
  describes them as `Problem` (was `Error`).

Stored objects and service info need no migration.

While the upgrade rolls out, apps of both versions share the database and
answer requests: registrations at the old path get `501` from new apps,
those at the new path `404` from old apps, and an old app that starts (or
starts a Gunicorn worker) or takes `POST /service-info` writes service info
of type `1.1.0`, which new apps then serve until they start again. So
don't register objects or post service info until all apps run the new
version, and then restart the apps once, so that they write the service
info of their config again. To avoid the overlap altogether (at the cost
of a short downtime), stop all apps of the old version before the new ones
start, e.g., scale the app's Deployment to `0` before `helm upgrade`.

### Typed configuration

The settings of DRS-Filer itself moved from the untyped section `endpoints`
to the section `custom`, which the app validates on startup (#93,
`drs_filer/custom_config.py`), and the service info to FOCA's section
`service_info`, which FOCA validates against the service info
specification. Invalid values and unknown keys of `custom` (e.g., misspelled
ones) fail the start, with an error that names the setting, but not the
value; before, they failed requests, or were ignored. Invalid service info
fails the start too, with the value in the error; other fields are served as
extra fields (check the spelling of yours). A config with
the section `endpoints` fails the start, too, and so does a Helm value
`config.endpoints` (rendering fails), naming the new keys. Move the
settings of your overlays (and of the Helm value `config`):

| Before | Now |
| --- | --- |
| `endpoints.url_prefix`, `endpoints.external_host`, `endpoints.external_port`, `endpoints.api_path` | `custom.service.url_prefix`, `custom.service.external_host`, `custom.service.external_port`, `custom.service.api_path` |
| `endpoints.objects.id_charset`, `endpoints.objects.id_length` | `custom.objects.id.charset`, `custom.objects.id.length` |
| `endpoints.access_methods.id_charset`, `endpoints.access_methods.id_length` | `custom.access_methods.id.charset`, `custom.access_methods.id.length` |
| `endpoints.service_info` | `service_info.service` |

For example:

```yaml
custom:
  service:
    url_prefix: https
    external_host: drs.example.org
    external_port: 443
  objects:
    id:
      charset: "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
      length: 8
service_info:
  service:
    id: org.example.drs
    name: DRS-Filer of Example
```

- The default public host is `localhost` (was the IP address
  `193.166.24.114`), as in the Compose overlay; deployments set their own,
  as before (the Helm chart sets it from `hostName`).
- `url_prefix` must be `http` or `https`, `external_host` a host name or IP
  address (IPv6 addresses in brackets) without scheme, port or path (e.g.,
  not `https://drs.example.org`, which gave broken `self_uri`s),
  `external_port` an integer from 1 to 65535, and `api_path` segments of
  letters, digits and `-._~` separated by `/` (not `.` or `..`), without
  leading or trailing `/`. Lengths and ports are integers or strings of
  digits (e.g., from `${VAR}`), not booleans or floats. The Helm chart
  refuses a `hostName` that isn't a host name (e.g., with a scheme or
  port).
- The service info reports the version of the installed app (of the image)
  as `version`, unless `service_info.service.version` is set (the base
  config had the placeholder `0.0.0`). The base config no longer sets
  `createdAt` and `updatedAt` (placeholders of 2020); they are served only
  if set. Service info that doesn't conform to the specification (e.g., a
  `documentationUrl` that isn't a URL) fails the start, instead of
  `GET /service-info`. FOCA warns on startup of placeholder values in
  reserved example domains (e.g., `example.org`), as those of the base
  config.
- Code that read the config with `drs_filer.utils.get_endpoints_config()`
  or `get_id_settings()` uses `drs_filer.utils.get_custom_config()`.
- Upgrade the image and the config together, and don't register objects
  while the upgrade rolls out: an app of an earlier version that starts (or
  starts a Gunicorn worker) with the new config ignores `custom` and
  `service_info`, so it builds the `self_uri` of objects it registers from
  its default host and serves its placeholder service info until an app of
  the new version starts. With the Helm chart, both change in one
  `helm upgrade`; pods of the earlier version still read the updated
  ConfigMap until they are replaced. Objects registered meanwhile with
  another host in `self_uri` can be registered again (`PUT
  /objects/{object_id}`, see [Access methods without
  identifiers](#access-methods-without-identifiers)).

### Helm chart on foca-common

The Helm chart is rebuilt on FOCA's library chart `foca-common` (#86), as
the charts of the other FOCA apps: camelCase values (`hostName`,
`drsFiler.*`), resource names derived from the release name (e.g.,
`drs-filer-mongodb` for MongoDB), MongoDB 7.0 with authentication (a Secret
named by `mongodb.auth.existingSecret`), a claim kept on uninstall, an
Ingress, Gateway API HTTPRoute or OpenShift Route, and NetworkPolicies. The
library chart is downloaded with `helm dependency build deployment` before
installing from the repository. From the first release on, the chart's
version is the release version (see [Versioning and
releases](development.md#versioning-and-releases)), which may be lower than
the version of the earlier charts (up to 3.0.0).

- Rendering fails for the values of the earlier charts (`host_name`,
  `drs_filer.*`, `apiServer`, `clusterType`, `mongodb.volumeSize`), with the
  value that replaces each.
- Releases of the earlier charts can't be upgraded (their names and
  selectors differ; `helm upgrade` fails): dump the database, uninstall the
  release, which **deletes the earlier claim `mongodb` with the data**,
  install the current chart and restore the dump, as described in [From
  earlier charts](deployment.md#from-earlier-charts).
- Set `mongodb.image` to an image pinned to a minor version (default
  `docker.io/library/mongo:7.0`), not `mongo:noble`.

### Access methods without identifiers

Before #121, an access identifier that duplicated one of an earlier access
method of the same object left the method without `access_id`. Every
access method gets a unique identifier now; methods stored without one stay
as they are. They can't be addressed by
`GET /objects/{object_id}/access/{access_id}`, but no longer break it for
the other access methods of the object (#123), which failed with
`500 Internal Server Error`. Objects without access methods (e.g.,
bundles) and access methods registered without `access_url` have no access
URL: requests for them get `404 Not Found` (was `500`). Likewise, objects
without access methods have none to delete:
`DELETE /objects/{object_id}/access/{access_id}` gets `404 Not Found` for
them (was `500`, #127).

- List the affected objects in the app's container, e.g., in the Compose
  stack (with the Helm chart: `kubectl exec deploy/drs-filer -- python -c
  ...`):

  ```bash
  docker compose exec drs-filer python -c '
  import json

  from drs_filer.app import create_app
  from drs_filer.utils import get_collection

  with create_app().app.app_context():
      query = {"access_methods": {"$elemMatch": {"access_id": {"$exists": False}}}}
      # Without the database fields of DRS-Filer, which aren't served
      hidden = {"_id": 0, "_createdBy": 0, "_createdAt": 0, "_updatedAt": 0}
      for obj in get_collection("objects").find(query, hidden):
          object_id = obj.pop("id")
          obj.pop("self_uri", None)
          for method in obj.get("access_methods", []):
              method.pop("access_id", None)
          print(object_id, json.dumps(obj))
  ' 2>/dev/null
  ```

  It prints the identifier of each such object, and the object as stored,
  without `id`, `self_uri`, the `access_id` of each access method and the
  internal fields (see [Owners of objects](#owners-of-objects)), which
  registrations don't accept. Like any start of the app, it serves the
  service info of the config again (see [Service info](#service-info)).
- To make their access methods addressable, register them again, as an
  admin or an owner of the object
  (`PUT /objects/{object_id}`, with the object as the script prints it; not
  as `GET /objects/{object_id}` returns it, which is without access URLs
  while these need login, see [Login for access URLs](#login-for-access-urls)):
  this generates new identifiers for all access methods of the object, so
  clients that stored the earlier ones look them up again. `PUT` replaces the whole object:
  changes to it between the `GET` and the `PUT` are lost, so don't change
  the affected objects in the meantime (e.g., pause the clients that
  register objects).

### Service info

On each start, the app serves the service info of its config (#119), also
if service info with another `id` was posted (`POST /service-info`) or
stored by an earlier version: those stayed the ones served, which could make
`GET /service-info` answer `500 Internal Server Error` with a valid config.
The service info is now stored as a single record, and the records of
earlier versions are removed on the first start. Posted service info is
served until the app starts again (also when Gunicorn starts a worker); to
keep it, put it in the config (`service_info.service`, see
[Configuration](configuration.md#service-info) and [Typed
configuration](#typed-configuration)).

### Identifier character sets

The character sets of generated identifiers (`endpoints.objects.id_charset`
and `endpoints.access_methods.id_charset`, now `custom.objects.id.charset`
and `custom.access_methods.id.charset`, see [Typed
configuration](#typed-configuration)) list the characters themselves
and are never evaluated (#54): Python expressions, which earlier versions
evaluated with `eval()`, could run any code. Only unreserved characters of
URLs are allowed (letters, digits and `.-_~`), as identifiers are part of
URLs. Identifiers are generated with FOCA's `generate_id()`, from a
cryptographically secure source.

- Expressions (e.g., `string.ascii_letters + string.digits` or
  `'0123456789abcdef'`, with quotes) and other characters (e.g., spaces or
  `/`) fail the start, with an error that names the setting (e.g.,
  `objects.id.charset`). Replace expressions with the characters, e.g., the
  former default `'string.ascii_letters + string.digits + ".-_~"'` with:

  ```yaml
  custom:
    objects:
      id:
        charset: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-_~"
    access_methods:
      id:
        charset: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-_~"
  ```

  This is the default of the base config now, with the same characters as
  before: overlays that don't set the character sets need no change.
- Character sets of unreserved characters (e.g., `"abc123"`) keep working
  for object identifiers. They now work for access identifiers, too, and
  so do those that happened to be valid Python (e.g., digits only); both
  failed requests with `500 Internal Server Error`.
- An empty or non-string character set (`id_charset`, now `charset`; e.g.,
  a YAML list, which worked for object identifiers), or a length
  (`id_length`, now `length`) that isn't a positive integer, also
  fails the start (before, `0` and negative lengths gave empty identifiers,
  and `true` identifiers of one character).
- Identifiers registered before the upgrade stay as they are.

### FOCA 0.22

DRS-Filer is upgraded from FOCA 0.13 to FOCA 0.22 (#87), on the FOCA image
`elixircloud/foca:0.22.0-py3.12` (Python 3.12, as before). DRS-Filer is no
gateway app, so FOCA's plugin engine doesn't apply to it; it stays on
Connexion 2, as FOCA does.

#### Errors

Errors are problem details (RFC 9457), sent as `application/problem+json`
(was `application/json`): `title`, `status` and `detail`, e.g.:

```json
{"title": "Not found", "detail": "The requested `DrsObject` wasn't found.", "status": 404}
```

They replace `msg` and `status_code` (`{"msg": "...", "status_code": 404}`):
clients that read `msg` read `detail` instead, and `status` instead of
`status_code`. Requests that fail the validation of their body or parameters
against the API specification (`400 Bad Request`) also have `type`
(FOCA's problem type, a URL ending in `/problems/invalid-request/`), `code`
(`invalid-request`) and `errors`, which lists the invalid fields, each with
`detail`, `code` and `pointer` (a JSON Pointer into the request body, e.g.,
`#/created_time`) or `parameter` (the name of an invalid parameter). The
`Error` definition of the API specification
(`drs_filer/api/20200622.383121d.data_repository_service.swagger.yaml`)
describes them, with `FieldError` for the entries of `errors`; only `title`
and `status` are always set (e.g., a body that isn't JSON gets neither
`code` nor `errors`).

#### Formats of URLs and timestamps

Requests and responses are validated against the formats of the API
specification, which FOCA 0.13 didn't check: URLs (`uri`, e.g., of the
service info) and timestamps (`date-time`, RFC 3339, e.g.,
`2026-01-01T00:00:00Z`; `created_time` and `updated_time` of objects, and
`createdAt` and `updatedAt` of the service info).

- Requests with other values are rejected with `400 Bad Request` (e.g., an
  object with `created_time: 2024-06-12`, or service info with
  `documentationUrl: docs/abc`).
- The service info of the config is served as it is, so it must conform
  too: check the service info of your overlay (now
  `service_info.service`, which is validated on startup, see [Typed
  configuration](#typed-configuration)). The
  placeholders of the base config (`drs_filer/config.yaml`) conform now; a
  deployment still replaces them (see
  [Configuration](configuration.md)).
- Objects stored before the upgrade with other values fail the validation
  of responses, too (`500 Internal Server Error`); one
  such object also fails the page of `GET /objects` that has it. Once the
  upgrade has rolled out (no old instance left that could still store such
  values), list the objects whose timestamps FOCA refuses, with FOCA's own
  check (which also refuses dates and times that don't exist, e.g.,
  `2024-02-30T00:00:00Z`), in the app's container, e.g., in the Compose
  stack (with the Helm chart: `kubectl exec deploy/drs-filer -- python -c
  ...`):

  ```bash
  docker compose exec drs-filer python -c '
  from foca.utils.service_info import is_date_time
  from drs_filer.app import create_app
  from drs_filer.utils import get_collection

  with create_app().app.app_context():
      for obj in get_collection("objects").find({}, {"_id": 0, "id": 1, "created_time": 1, "updated_time": 1}):
          invalid = {key: value for key, value in obj.items() if key != "id" and not is_date_time(value)}
          if invalid:
              print(obj["id"], invalid)
  ' 2>/dev/null
  ```

  It prints the identifier and the invalid timestamps of each such object
  (e.g., `abc123 {'created_time': '2024-06-12'}`); register them again with
  valid timestamps (`PUT /objects/{object_id}`). Stored service info
  doesn't matter: the app serves that of its config after each start (see
  [Service info](#service-info)).

#### Configuration

FOCA refuses to start with keys that it removed; drop them from your
overlays:

- `server.environment` and `server.use_reloader`, without replacement:
  `server.debug: True` enables Flask's debugger and reloader (for local
  development only, on a loopback host).
- `exceptions.exceptions`, `exceptions.required_members` and
  `exceptions.status_member`: the base config maps the app's exceptions to
  problem details in `exceptions.mapping`
  (`drs_filer.errors.exceptions.exceptions`); problem details have fixed
  members.

Also changed:

- `api.specs[].add_operation_fields` is no longer set: each operation of
  the API specifications names its controllers
  (`x-swagger-router-controller: drs_filer.ga4gh.drs.server`), as FOCA no
  longer changes fields that operations set. Overlays that replace
  `api.specs` with their own specifications must name the controllers in
  each operation, too.
- Config overlays (`FOCA_CONFIG_OVERLAY`) are merged by FOCA, with the same
  merge rules as before (mappings merged recursively; lists and `null`
  replace values; relative paths of overlays relative to the working
  directory). The app no longer writes the merged config to a temporary
  file, so `TMPDIR` needn't be writable for it.
- FOCA replaces references to environment variables in the config and the
  overlays: `${VAR}`, `${VAR:-default}` and `${VAR:?message}`; the app
  refuses to start if a referenced variable without default isn't set.
  Write a literal `$` before `{` or `$` as `$$` (e.g., `$${VAR}`, `$$5`).

#### Image

The image is built on FOCA's image of the release, which runs as a non-root
user (UID 1000, group 0, as before) and has no pip, compilers, Git, curl or
jq. The app runs as UID 1000 with group 0, as before; nothing changes for
deployments.

### Before the FOCA 0.22 upgrade

- **Error responses:** `status_code` in error bodies is an integer (e.g.,
  `404`), as the API specification defines; it was a string (`"404"`). (With
  FOCA 0.22, errors are problem details, see [Errors](#errors).)
- **Packaging:** `setup.py` and `requirements*.txt` are gone. Install with
  `pip install .` (or `uv sync --locked --extra dev` for development); the
  package's version comes from Git tags.
- **Image:** the app is installed as a package (`drs_filer` in
  `site-packages`); there is no `/app` directory, and no
  `update-config-map.sh`, curl, jq, yq or pip in the image any more. Don't
  mount a config at `/app/drs_filer/config.yaml`: mount an overlay instead
  and set `FOCA_CONFIG_OVERLAY` (see
  [Configuration](configuration.md)). The development server runs
  with `python -m drs_filer.app`, from any directory.
- **Docker Compose:** the app's service is `drs-filer` (was `drs`), published
  on `127.0.0.1:8080` only, and MongoDB is 7.0 (was 3.6), not published on
  the host, with its data in the volume `mongodb-data` (was the directory
  `../data/drs/db`). MongoDB 7.0 can't read the data files of MongoDB 3.6.
  To keep the data, migrate it without the app running, so that no write is
  lost:
  1. With the old checkout: `docker compose stop drs`, then
     `docker compose exec mongodb mongodump --archive > drs.archive`, then
     `docker compose down`.
  2. With the new checkout: `docker compose up --detach --wait mongodb`
     (MongoDB only), then `docker compose exec -T mongodb mongorestore
     --archive < drs.archive`, and only then
     `docker compose up --build --detach --wait`.

  Restored objects keep the access URLs they were registered with; their
  `self_uri` is the DRS URI of the configured host since #97 (see [DRS
  URIs](#drs-uris)).
- **Helm chart (3.0.0):** the Job that wrote the config into the ConfigMap
  (with a service account bound to the `admin` cluster role) is replaced by
  a ConfigMap with the chart's overlay; the value `apiServer` is gone, and
  the ConfigMap is named `<appName>-config` (was `app-config`); `helm
  upgrade` removes the old resources.
