# Access control

Objects and the service info can be read by anyone; access URLs need an
access token of any user, by default (see [Requiring login for
reads](#requiring-login-for-reads), also for how to make them public, or
to require login for all reads). Writing, i.e., registering, replacing and
deleting objects and access methods, managing the roles on objects, and
posting the service info (see [API](api.md#endpoints)), and listing the
objects require an access token of an OpenID Connect provider that the
deployment trusts (see [Authentication](#authentication)). Any
authenticated user can register objects and becomes their owner; owners
change their objects, and maintainers delete their access methods (see
[Roles on objects](#roles-on-objects)); admins can do everything, and only they list
the objects and post the service info (see [Admins](#admins)). The identity
provider, its claims and the groups mapped to `admin` are deployment
configuration, without defaults (see [Deployment
configuration](configuration.md#deployment-configuration)). Authentication
and access control are implemented with
[FOCA](https://foca.readthedocs.io/en/latest/access-control/), as in
[TRS-Filer](https://trs-filer.readthedocs.io/en/latest/access-control/) and
[Cloud
Registry](https://cloud-registry.readthedocs.io/en/latest/access-control/);
see the `security` section of the
[configuration](https://github.com/elixir-cloud-aai/drs-filer/blob/dev/drs_filer/config.yaml).

## Authentication

Access URLs (`GET /objects/{object_id}/access/{access_id}`) require an
access token by default, of any user (see [Requiring login for
reads](#requiring-login-for-reads)). The object list (`GET /objects`) always
requires one, of an admin (see [Admins](#admins)). The other read
operations (`GET /objects/{object_id}`), the service info, the API
specification (`/ga4gh/drs/v1/openapi.json`) and the Swagger UI
(`/ga4gh/drs/v1/ui/`) are public, and ignore tokens; so are the
[authorization info](#authorization-info) of objects (`OPTIONS`), which
tells clients which reads need a token, and the [passport `POST`
endpoints](api.md#passport-post-endpoints), which answer `501`. All write
operations of DRS-Filer (`POST /objects/register`, `PUT` and `DELETE
/objects/{object_id}`, `DELETE /objects/{object_id}/access/{access_id}`,
the [roles on objects](#roles-on-objects) under
`/objects/{object_id}/permissions`, `POST /service-info`) require an access
token of a trusted issuer, sent as a bearer token (the scheme `BearerAuth`
of the DRS specification):

```bash
curl -X POST "http://localhost:8080/ga4gh/drs/v1/objects/register" \
  -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d @object.json
```

Requests without a valid token are rejected with `401 Unauthorized` and a
Bearer challenge (`WWW-Authenticate: Bearer`, RFC 6750; with
`error="invalid_token"` for invalid tokens), before their body is validated;
requests with a valid token, but without the required role, with `403
Forbidden`. Both are [problem details](api.md#errors).

Tokens are obtained by logging in with the identity provider through an app
registered as its client (OpenID Connect), e.g., a portal or gateway, or a
client of your own for scripts. DRS-Filer accepts tokens only:

- that are access tokens as per [RFC
  9068](https://www.rfc-editor.org/rfc/rfc9068) (`typ` header `at+jwt`);
  other tokens, such as ID tokens, are rejected;
- of the issuers in `security.auth.issuers` (none by default: each
  deployment sets its identity provider, and the app refuses to start
  without one);
- for the client IDs in `security.auth.audience` (the `aud` claim), which
  each deployment sets to the apps that call it (see
  [Configuration](configuration.md#deployment-configuration)); the Docker
  Compose setup accepts tokens for any audience;
- that haven't expired and are signed with a key of the issuer (RS256).

DRS-Filer reads the user's group memberships from the group claim
(`security.access_control.claim_groups`, needed for the [admin
role](#admins) and [roles of groups](#roles-of-groups)). Claims in
`security.auth.userinfo_claims` are read from the identity provider's user info endpoint with the token, for identity
providers that don't put them in access tokens, so the token must be allowed
to release them (e.g., request the corresponding scopes when logging in).
Tokens are validated by
[FOCA](https://foca.readthedocs.io/en/latest/authentication/).

For local development without an identity provider, authentication can be
disabled with a config overlay (see [Running without
authentication](development.md#running-without-authentication)); never do
this in deployments.

## Roles on objects

As for tools in
[TRS-Filer](https://trs-filer.readthedocs.io/en/latest/access-control/#roles-on-tools)
and services in [Cloud
Registry](https://cloud-registry.readthedocs.io/en/latest/access-control/#roles-on-services):

- Any authenticated user can register an object (`POST /objects/register`,
  or `PUT /objects/{object_id}` with the identifier of no object, unless
  it is [reserved](#deleted-identifiers)) and becomes its **owner**.
  Identifiers of new objects must not contain commas or line breaks (`400
  Bad Request`), as roles can't be stored for them.
- Owners can replace (`PUT`) and delete (`DELETE`) their objects, delete
  their access methods (`DELETE /objects/{object_id}/access/{access_id}`),
  and grant other users the roles `owner` or `maintainer` on them, by
  their user identifier (the `sub` claim, namespaced by its issuer as
  `<namespace>|<sub>`, also with a single trusted issuer, for example
  `https://login.example.org/oidc/|alice`; see [User
  identifiers](configuration.md#user-identifiers); encode it in URLs,
  slashes may also be kept; users that no trusted issuer has, for example
  bare ones like `alice`, get `400 Bad Request` with the code
  `unknown-user`, unless the issuer keeps its subjects bare with
  `namespace: ""`):

  ```bash
  curl -X PUT "http://localhost:8080/ga4gh/drs/v1/objects/<object_id>/permissions/users/<user-id>" \
    -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
    -d '{"role": "maintainer"}'
  ```

  `GET /objects/<object_id>/permissions` lists the roles granted on an
  object, as `{"subject_type": "user", "subject": <user-id>, "role":
  <role>}` (and `"subject_type": "group"` for [groups](#roles-of-groups),
  `"subject_type": "client"` for service clients, see below), and `DELETE
  /objects/<object_id>/permissions/users/<user-id>` revokes them. The
  last owner of an object can't be removed or downgraded (`409
  Conflict`); delete the object instead, which keeps the owner roles as
  the [reservation](#deleted-identifiers) of its identifier.
- **Maintainers** can delete access methods, but not replace or delete the
  object, or change its roles. DRS-Filer has no endpoints to add or replace
  single access methods: they change with the whole object (`PUT`), which
  is for owners.
- [Admins](#admins) can do everything.
- Everybody else gets `403 Forbidden` for changes of objects (`PUT` of a
  stored object included) and their roles, and for listing the roles.

Objects that a service client registers (a client in
`security.auth.service_clients`, with a token of its own) are owned by the
client, or by the user it names if it may act for users
(`on_behalf_of`, see FOCA's [service
clients](https://foca.readthedocs.io/en/latest/access-control/)). The
API has no endpoints for roles of clients: a client's owner role can't be
revoked or changed, only the object deleted (the role then stays as the
[reservation](#deleted-identifiers) of its identifier, until the client
registers it again or an admin clears it); and if the client is removed
from `security.auth.service_clients`, its role no longer applies, and the
objects that only it owns can then only be changed by admins. Have
clients grant an owner to a user or group after registering, or act for
users.

Roles on a bundle (an object with `contents`) apply to the bundle only, not
to the objects it lists; listing an object in a bundle needs no role on it,
as bundles only refer to objects.

### Deleted identifiers

Deleting an object reserves its identifier for its **last owners**: the
users, groups and service clients that own it when it is deleted. Only
they, and admins, can register an object with the identifier again (`PUT
/objects/{object_id}`); everybody else gets `403 Forbidden`, the same
answer as for an identifier in use, which doesn't say whose it is. So a
DRS URI that others still hold can't point to data of somebody else later.
In detail:

- The object is gone: `GET` answers `404 Not Found`, and so do the role
  endpoints (`/objects/{object_id}/permissions/...`), also for its owners.
- Its maintainers lose their role; the owner roles stay on the identifier,
  as the record of its last owners. With the default policies, only owner
  roles count: a role `maintainer` left on a reserved identifier (for
  example granted while the object was deleted) doesn't allow registering
  it again, unless an overlay lets maintainers replace objects. The
  reservation itself (collection `deleted_objects`) holds the identifier,
  the time of the deletion (`deleted_at`) and a random generation, no
  other data of the object.
- Whoever of them registers the identifier again owns the new object
  alone: the other former owners lose their roles, and the reservation is
  removed.
- Objects without an owner (see below) are reserved for admins.
- `POST /objects/register` never generates a reserved identifier.
- Rules that allow users to replace objects of others (for example the
  editors of the [example below](#admins)) allow them to register reserved
  identifiers again too.
- Without authentication, identifiers are reserved, but anybody can
  register them again. If authentication is enabled later, those of
  objects without owners (for example registered without authentication)
  are admins'; the others stay reserved for their last owners.
- One request at a time registers a reserved identifier again: a former
  owner doing so while another one does gets `403`, and the other's new
  object keeps its owner, also if the identifier was registered again and
  deleted while the request ran. The request claims the reservation and
  stores the former owners' roles with its claim while it registers the
  object. A claim of a request that stopped midway (for example a pod
  killed) expires after 5 minutes; then the next request for the
  identifier restores those roles, so that the former owners can register
  it again. A request still running by then (for example on a stalled
  database) checks that it still holds its claim before it changes roles,
  and otherwise stops (`409`); FOCA's role writes can't be conditioned on
  the claim, so a claim that expires within microseconds of that check
  isn't caught. A request blocked by an object such a late request stored
  keeps the roles with the reservation, which the next request restores
  once that object is gone. While roles are restored, a former owner
  registering the identifier gets `403`; retry it.
- A new object whose identifier was reserved between its lookup and its
  insert (by a deletion of an object with it) is deleted again: `PUT` gets
  `403`, `POST` `409` (retry it).
- Identifiers of objects deleted before the reservations were introduced
  aren't reserved (see the [upgrade
  guide](upgrading.md#reserved-identifiers)).

Requests act only on the object stored when they started: if an object is
deleted and registered again while a request authorized for it is still
running (deleting the object or an access method, granting, revoking or
listing roles), the request gets `409 Conflict` and doesn't touch the new
object, also if it comes from the owner who registered it again or from an
admin; retry it. The app compares the time the request started with the
time the object was registered (`_createdAt`), at the millisecond precision
of the database, on the safe side: an object registered in the millisecond
the request started counts as later. So the pods of the app need
synchronized clocks (as Kubernetes nodes usually have, for example with
NTP); a request that starts within the clock difference between two pods
of the deletion and the new registration isn't caught. Deleting an object
doesn't revoke any roles after the deletion, so it never touches the roles
of an object registered again meanwhile, and a deletion that finds its
object registered again changes nothing (`409`); FOCA can't tie role
changes to an object, so only a new registration within microseconds of
that check would lose its maintainers. Deleting writes the reservation
before it revokes the maintainers: if the database fails in between, the
object stays, with its maintainers (or some of them), and a reservation
that applies once it is deleted; deleting it again completes it. If a
registered object is deleted while its owner is granted, the former
owners keep their claim.

Registering, replacing and deleting an object answer only once the current
millisecond is over (at most about a millisecond later), so that the next
request of a client that waits for the answer isn't refused. Requests sent
earlier (for example to delete an object as soon as others can read it), or
answered by a pod whose clock is behind, may still get `409`, or `403` when
they register a deleted identifier again; retry them.

The owner roles left on a reserved identifier name users (their
identifiers), groups and service clients; so does the reservation while a
request that registers the identifier again holds its claim (the roles
stored with it, removed when the request ends). The API never serves them
(the role endpoints answer `404` for deleted objects); admins see them with
FOCA's permissions API (`/admin/access-control/`). To release a
reservation, for example when a user asks for their data to be deleted,
an admin either registers the identifier again and deletes the new object
(which keeps the identifier reserved for the admin, without the user's
identifier), or removes both the reservation and the roles in the
database: the document with the identifier in the collection
`deleted_objects`, and the role rules on the object's path
(`/ga4gh/drs/v1/objects/<object_id>`) with FOCA's permissions API (or in
its collection of rules). After that, anybody can register the identifier.

!!! warning
    Any authenticated user of a trusted issuer can register objects, under
    any identifier not in use or reserved; and nothing limits the number of
    objects and roles a user creates (the size of each object is limited, as
    everybody's reads of large objects would slow the service down, see
    [Request limits](configuration.md#request-limits)). With identity providers whose users
    you don't all trust (for example a broad community login), restrict
    registering to a group: replace the rule `register-objects` (for
    example `register-objects: [p, registrant,
    /ga4gh/drs/v1/objects/register, POST]`, with a group mapped to
    `registrant`). Owners can replace their objects, and register their
    deleted identifiers again, with other data: clients can tell a
    replaced object by its checksums.

Who registered an object and when, and when it last changed (replaced, or an
access method deleted), is stored with the object (internal fields
`_createdBy`, `_createdAt` and `_updatedAt`, not served by the API);
replacing an object keeps who registered it and when.

Objects stored before objects had owners have none: only admins can change
them, and grant them an owner (`PUT
/objects/<object_id>/permissions/users/<user-id>` with `{"role":
"owner"}`); the role `maintainer` is only granted on objects with an owner
(`400 Bad Request` otherwise). See the [upgrade
guide](upgrading.md#owners-of-objects).

The object and its owner role are stored one after the other. If granting
the role fails, the object is deleted again and the request fails (`500
Internal Server Error`); but if the app stops in between (for example a
pod killed during the request), or the database fails both for the role
and for deleting the object again, the object stays without an owner, and
the client gets no answer, an error from the proxy, or `500`. Such an object is
served, but only admins can change it: an admin grants the owner (as
above) or deletes it. The user who registered it is stored with it
(`_createdBy`, see above).

Roles are granted, revoked and listed with FOCA's [resource ownership
helpers](https://foca.readthedocs.io/en/latest/access-control/#resource-ownership)
and its ready-made role controllers, for the roles in
`security.access_control.resource_roles` (`owner` and `maintainer`; don't
change them, as the API and the policies are written for them). What each
role may do is set by the named rules of `security.access_control.policies`
(for example `owners-change-objects`, `maintainers-delete-access-methods`),
which overlays can change by name; `register-objects` lets any
authenticated user register objects. Groups must not be mapped to these
roles (`security.access_control.group_mapping`), as all members of such a
group would have the role on all objects; FOCA refuses to start then.

Without authentication (see [Running without
authentication](development.md#running-without-authentication), for local
development only), objects get no owners, and the roles can't be managed
(`403 Forbidden`).

## Roles of groups

Owners can also grant these roles to **groups** they are members of, by the
group (a value of the group claim, for example a group of the team that
maintains the object), URL-encoded in the path (for example `:` as `%3A`
and `#` as `%23` for entitlements); all members of the group then have the
role, so team changes are handled centrally in the identity provider
instead of per object:

```bash
curl -X PUT "http://localhost:8080/ga4gh/drs/v1/objects/<object_id>/permissions/groups/urn%3Aexample%3Agroup%3Adata-team%23login.example.org" \
  -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -d '{"role": "owner"}'
```

Granting roles to groups the owner is not a member of is refused (`403
Forbidden`), as owners could otherwise hand an object to any group; admins
can grant roles to any group. Any owner can revoke the roles of a group
(`DELETE /objects/<object_id>/permissions/groups/<group>`). Groups count as
owners: the last user owner can be removed while a group is owner, and the
last owner group can't be removed or downgraded (`409 Conflict`). Roles of
groups apply because the base config sets
`security.access_control.keep_group_subjects` (all values of the group
claim are used as subjects, besides the admin group mapping); don't unset
it in overlays.

!!! warning
    All members of an owner group are owners: they can list the identifiers
    of all users with roles on the object, and remove the other owners,
    users and groups. Don't grant roles to broad groups, for example to all
    members of a virtual organization (VO), but to groups of the team that
    maintains the object.

## Admins

Members of the groups that the deployment maps to the role `admin`
(`security.access_control.group_mapping`) are **admins**: they can do
everything, i.e., register, replace and delete all objects and access
methods, manage the roles on all objects, list the objects (`GET
/objects`) and post the service info. Only admins list the objects and post
the service info, as no policy rule allows it to other users, who get `403
Forbidden`. For example, with the group claim `groups`:

```yaml
security:
    access_control:
        claim_groups: groups
        group_mapping:
            drs-admins: admin
```

The app refuses to start without a group mapped to `admin`
(`security.access_control.require_admin`, FOCA), unless a deployment sets
`require_admin: false` (as the Docker Compose setup does): then nobody can
change objects of others, list the objects or post the service info. On
startup, FOCA logs the groups mapped to `admin`. Like TRS-Filer, DRS-Filer
has no admin mode: admins act as admins on every request, without the
header `X-Request-Roles`.

To let other users change all objects, map a group to a role of your own and
give the role write rules in a config overlay, for example for editors who
may register, replace and delete all objects:

```yaml title="editors.yaml"
security:
    access_control:
        group_mapping:
            drs-admins: admin
            drs-editors: editor
        policies:
            editors-register-objects: [p, editor, /ga4gh/drs/v1/objects/register, POST]
            editors-change-objects: [p, editor, "/ga4gh/drs/v1/objects/:object_id", "(PUT)|(DELETE)"]
            editors-delete-access-methods: [p, editor, "/ga4gh/drs/v1/objects/:object_id/access/:access_id", DELETE]
```

Editors can then change all objects, also those that others registered,
but not their roles, nor list the objects or post the service info. Don't
give such roles rules for all paths under `/objects/` (for example
`/ga4gh/drs/v1/objects/*`), as these would also let them change the roles
on objects (`/objects/{object_id}/permissions/...`), i.e., make themselves
owners. Mappings are merged with those of the base config, but
`group_mapping` has no entries there, so an overlay that sets it lists the
admin groups, too.

Rules and FOCA's permissions API can also give roles to single users, named
by their identifier namespaced by issuer (`user:<namespace>|<sub>`, for
example `[g, "user:https://login.example.org/oidc/|alice", admin]`), also
with a single trusted issuer; bare users (`user:alice`) apply to nobody,
unless the issuer keeps its subjects bare with `namespace: ""` (see [User
identifiers](configuration.md#user-identifiers)).
With the app's access control model, rules that name such users are refused:
in `policies` on startup, and by the permissions API with `400`.

### Group membership changes

Group memberships are those of the token: if the group claim is in the
access token, users removed from a group keep its roles, also the role
`admin`, until the token expires. If it is read from the user info
(`security.auth.userinfo_claims`), FOCA caches the user info per token for
up to `security.auth.cache_ttl` seconds (default: 300, but not beyond the
token's expiry; per worker process). So users removed from a group keep its
roles for up to 5 minutes, and users added to a group get them only after
that time (or with a new token). To shorten the delay, lower `cache_ttl`
(which also sets how long the issuers' discovery documents and keys are
cached), or set `security.auth.validate_userinfo: true`, which fetches the
user info for every request with a token (and so also rejects revoked
tokens), at the cost of a request to the identity provider each time (see
FOCA's [authentication](https://foca.readthedocs.io/en/latest/authentication/)).

## Requiring login for reads

Access URLs, which may carry credentials (e.g., the `headers` of an
`access_url`, or presigned URLs), require login by default, and deployments
can make them public, or require login for all reads, except `GET
/service-info`. Both use FOCA's [spec
patches](https://foca.readthedocs.io/en/latest/configuration/api/#patching-specifications)
and [named
entries](https://foca.readthedocs.io/en/latest/configuration/#named-entries),
as TRS-Filer does. DRS-Filer ships two patches, which set the security
requirements of read operations to a bearer token (`BearerAuth`, the
scheme of DRS):

- [`drs_filer/api/patches/login-for-access-urls.yaml`](https://github.com/elixir-cloud-aai/drs-filer/blob/dev/drs_filer/api/patches/login-for-access-urls.yaml),
  for access URLs (`GET /objects/{object_id}/access/{access_id}`), which
  the base config applies:

    ```yaml
    --8<-- "drs_filer/api/patches/login-for-access-urls.yaml"
    ```

- [`drs_filer/api/patches/login-for-reads.yaml`](https://github.com/elixir-cloud-aai/drs-filer/blob/dev/drs_filer/api/patches/login-for-reads.yaml),
  for the reads of objects (`GET /objects/{object_id}`), which deployments
  add:

    ```yaml
    --8<-- "drs_filer/api/patches/login-for-reads.yaml"
    ```

Requests to the patched reads without a valid token are rejected with `401
Unauthorized` (also for objects and access methods that don't exist, so
that their existence doesn't show); any authenticated user may read, by the
default policies (in `security.access_control.policies`, which are only
evaluated for reads that require login): `get-access-urls` (`GET
/objects/{object_id}/access/{access_id}`) and `get-objects` (`GET
/objects/{object_id}`). The object list (`GET /objects`) always requires a
token, of an admin (see [Admins](#admins)), whatever the patches. `GET
/service-info`, the API specification (`openapi.json`) and the Swagger UI (`ui/`) stay public. The
service info has the number and total size of the objects
(`drs.objectCount`, `drs.totalObjectSize`); deployments that require login
for all reads so that not even that shows set `custom.stats.enabled:
false` (see [Service info](configuration.md#service-info) in the
configuration). The rules allow `HEAD` too, which Flask serves from the
`GET` operations and which access control checks as `HEAD`.

### Objects without access URLs

Objects carry the access URLs of their access methods, too (`access_url`).
While access URLs require login, `GET /objects` and `GET
/objects/{object_id}` serve objects without them, also to logged-in users
and admins, so that they can't be read without a token through the
objects; the stored objects stay unchanged. Each access method keeps its
`access_id` (DRS requires one of `access_url` and `access_id`), with which
clients get its access URL, with a token:

```bash
curl "https://drs.example.org/ga4gh/drs/v1/objects/<object_id>/access/<access_id>" \
  -H "Authorization: Bearer <token>"
```

So, while access URLs require login, an object as `GET` serves it is no
body for `PUT /objects/{object_id}`: it would replace the object with one
whose access methods have no access URLs. Build the body from the object as
registered instead.

With public access URLs, objects are served with them, as registered.
DRS-Filer reads whether access URLs require login from the specification as
patched by all config files, and logs it on startup ("Access URLs need
login" or "Access URLs are public").

### Public access URLs

To make access URLs public, leave the patch out of the patches of the
specification (named `drs` in the base config) in an overlay. FOCA merges
mappings of overlays into the base config, but replaces lists, so an
overlay that sets `patches` replaces those of the base config:

```yaml title="public-access-urls.yaml"
api:
    specs:
        drs:
            patches: []
```

With the Helm chart, put the same in the `config` value. Overlays that set
patches of their own (e.g., to change the `info` of the specification) must
list `api/patches/login-for-access-urls.yaml` too, or access URLs become
public: check the startup log.

### Login for all reads

To require login for all reads, list both patches in an overlay (the paths
are relative to the directory of the base config, where the patches are
installed):

```yaml title="login-for-reads.yaml"
api:
    specs:
        drs:
            patches:
                - api/patches/login-for-access-urls.yaml
                - api/patches/login-for-reads.yaml
```

With only `api/patches/login-for-reads.yaml`, objects require login, but
access URLs are public, and objects are served with them.

### Readers

To allow reads for some users only, replace the rules by name in an
overlay, e.g., with rules for a role that a group is mapped to, in addition
to the deployment's admin groups (`null` removes a rule; admins may always
read):

```yaml title="readers.yaml"
security:
    access_control:
        group_mapping:
            drs-admins: admin
            drs-readers: reader
        policies:
            get-access-urls: [p, reader, "/ga4gh/drs/v1/objects/:object_id/access/:access_id", "GET|HEAD"]
            get-objects: [p, reader, "/ga4gh/drs/v1/objects/:object_id", "GET|HEAD"]
```

The rules only apply to the reads that require login: with the default
patches, `get-objects` has no effect, and objects stay public. Readers
don't list the objects, which only admins may. If an overlay of the
deployment gives the policies as a list, which replaces the rules of the
base config, add these rules to the list (FOCA refuses named rules after a
list).

!!! danger "With great power comes great responsibility"
    Patches and rules in overlays can weaken or remove authentication and
    access control as easily as they add them. Review them like code, keep
    them as small as possible, and check the startup logs, which list the
    applied patches, say whether access URLs need login, and warn of
    operations that patches make public (see FOCA's [patching
    specifications](https://foca.readthedocs.io/en/latest/configuration/api/#patching-specifications)).

## Authorization info

Clients can find out how to authorize their reads before they send them
(DRS's `Authorizations`), from the same security requirements of the
patched specification that DRS-Filer enforces (see [Requiring login for
reads](#requiring-login-for-reads)); so the answers change with the
patches, and match what the served specification (`openapi.json`) says:

- **Objects** (`GET /objects/{object_id}`): `OPTIONS /objects/{object_id}`
  answers with the authorization info of the object, and `OPTIONS /objects`
  with that of several objects (`bulk_object_ids` in the request body).
  Both are public, and take no token.
- **Access URLs** (`GET /objects/{object_id}/access/{access_id}`): each
  access method of the objects that `GET /objects` and `GET
  /objects/{object_id}` serve has the authorization info of its access URL
  (`authorizations`), if it has an `access_id`.

While a read requires login, its authorization info lists bearer tokens
(`BearerAuth`) of the trusted issuers (`bearer_auth_issuers`, those of
`security.auth.issuers`); otherwise no authorization (`None`). E.g., with
the default patches, objects are public and access URLs need login:

```console
$ curl -X OPTIONS "https://drs.example.org/ga4gh/drs/v1/objects/<object_id>"
{"drs_object_id": "<object_id>", "supported_types": ["None"]}
$ curl "https://drs.example.org/ga4gh/drs/v1/objects/<object_id>"
{..., "access_methods": [{"type": "https", "access_id": "<access_id>",
  "authorizations": {"supported_types": ["BearerAuth"],
  "bearer_auth_issuers": ["https://login.example.org/oidc/"]}, ...}], ...}
```

With [login for all reads](#login-for-all-reads), `OPTIONS` lists
`BearerAuth` too, and with [public access URLs](#public-access-urls),
access methods list `None`. The authorization info says which token a read
needs, not whether the user may read: with [rules for
readers](#readers), the tokens of other users get `403 Forbidden`.

The authorization info never lists passports (`PassportAuth`,
`passport_auth_issuers`) or basic authentication (`BasicAuth`), which
DRS-Filer doesn't accept (see [Passport POST
endpoints](api.md#passport-post-endpoints)).

While object reads require login, `OPTIONS` answers the same for every
identifier, whether an object exists or not, so that anonymous clients
can't find out which objects exist; they get `404` (or `401`) only from the
reads, with a token. While object reads are public, `OPTIONS
/objects/{object_id}` answers `404 Not Found` for unknown objects, and
`OPTIONS /objects` lists them under `unresolved_drs_objects`, with
`error_code` `404`:

```console
$ curl -X OPTIONS "https://drs.example.org/ga4gh/drs/v1/objects" \
    -H "Content-Type: application/json" \
    -d '{"bulk_object_ids": ["<object_id>", "unknown"]}'
{"summary": {"requested": 2, "resolved": 1, "unresolved": 1},
 "unresolved_drs_objects": [{"error_code": 404, "object_ids": ["unknown"]}],
 "resolved_drs_object": [{"drs_object_id": "<object_id>", "supported_types": ["None"]}]}
```

`OPTIONS /objects` answers each identifier once, in the order of the
request, and counts distinct identifiers in its `summary`. It takes at most
`custom.bulk.max_request_length` identifiers (100 by default, counted as
sent, duplicates too; see [Service info](configuration.md#service-info) in
the configuration), the `maxBulkRequestLength` of the service info; requests
with more get `413 Payload Too Large`, and requests without
`bulk_object_ids` `400 Bad Request`. CORS preflight requests (`OPTIONS`
with `Origin` and `Access-Control-Request-Method`) don't get the
authorization info, but Flask's answer for CORS (see [Deviations from the
specification](api.md#deviations-from-the-specification)).

## Network access

Authentication applies to every request that reaches the app, also from
inside the cluster; to keep FOCA's permissions API (`/admin/access-control/`,
for admins only) off the internet, see [Access](deployment.md#access).
