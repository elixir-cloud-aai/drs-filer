# Configuration

DRS-Filer is configured with a [FOCA](https://foca.readthedocs.io/)
configuration (FOCA 0.25; see [FOCA's configuration
reference](https://foca.readthedocs.io/en/latest/configuration/)):
[`drs_filer/config.yaml`](https://github.com/elixir-cloud-aai/drs-filer/blob/dev/drs_filer/config.yaml),
which is installed with the package and part of the image. The comments in
the file describe each section; the section `custom` holds the settings of
DRS-Filer itself, and FOCA's section `service_info` the service info.

## Overlays

To override some values, write them to a config overlay file and list it in
the environment variable `FOCA_CONFIG_OVERLAY` (several files separated by
`:`); FOCA merges the overlays into the config on startup, in order.
Mappings are merged recursively; all other values, including lists and
`null`, replace those of the base config. Relative paths of API
specifications are relative to the package, relative paths of overlays
relative to the working directory. A missing overlay fails the start, and so
do keys that FOCA removed (see [Upgrading](upgrading.md)).

Config files can reference environment variables: `${VAR}`,
`${VAR:-default}` and `${VAR:?message}`; the app refuses to start if a
referenced variable without default isn't set. Write a literal `$` before
`{` or `$` as `$$` (e.g., `$${VAR}`).

## Settings

The settings that deployments usually change:

| Setting | Default | Description |
| --- | --- | --- |
| `security.auth.issuers`, `security.auth.audience` | none (required) | Trusted token issuers and the client IDs of their tokens, see [Deployment configuration](#deployment-configuration) |
| `security.access_control.claim_groups`, `security.access_control.group_mapping` | none (required) | Claim with the groups of users, and the groups whose members are admins, see [Deployment configuration](#deployment-configuration) |
| `custom.drs.hostname` | none (required) | Public host name of the app, for the `self_uri` (DRS URI) of objects, see [Host name](#host-name) |
| `service_info.service` | placeholders | Service info (`GET /service-info`), see [Service info](#service-info) |
| `custom.objects.id`, `custom.access_methods.id` | 6 characters, letters, digits and `.-_~` | Generated identifiers, see [Identifiers](#identifiers) |
| `custom.objects.list.default_page_size`, `custom.objects.list.max_page_size` | `50`, `200` | Number of objects of a page of `GET /objects` if the request has no `pageSize`, and the most it can have (at most 10000; larger `pageSize`s are reduced to it; the default can't be larger), see [Listing objects](api.md#listing-objects) |
| `custom.objects.list.max_page_bytes` | `1048576` (1 MiB) | Total size of the objects of a page of `GET /objects`, at which pages end early, see [Request limits](#request-limits) |
| `server.max_content_length`, `custom.requests.max_read_body_size`, `custom.requests.max_values` | `1048576` (1 MiB), `131072` (128 KiB), `10000` | Maximum size of request bodies, of all requests and of those that read or delete, and maximum number of values of JSON bodies, see [Request limits](#request-limits) |
| `custom.stats.enabled`, `custom.stats.cache_seconds` | `true`, `60` | Stats of the objects in the service info, and how long each process keeps them, see [Service info](#service-info) |
| `custom.bulk.max_request_length` | `100` | Maximum number of identifiers of bulk requests (`OPTIONS /objects`), served as `maxBulkRequestLength`, see [Authorization info](access-control.md#authorization-info) |
| `db.host`, `db.port` | `mongodb`, `27017` | MongoDB |
| `server.debug` | `False` | Flask's debug mode, which allows executing arbitrary code: only for local development, see [Development](development.md#development-server) |
| `log` | console, level `INFO` | Logging (Python's `logging.config` dictionary) |

The app validates its settings on startup
([`drs_filer/custom_config.py`](https://github.com/elixir-cloud-aai/drs-filer/blob/dev/drs_filer/custom_config.py)
for `custom`, FOCA for the other sections): invalid values and unknown keys
of `custom` (e.g., misspelled ones) fail the start, with an error that names
the setting and the reason, but not the value. So does the section
`endpoints` of earlier versions (see
[Upgrading](upgrading.md#typed-configuration)). The service info is
checked against the service info specification instead, which allows other
fields (a misspelled field is served as an extra field), and its errors
show the invalid value.

## Deployment configuration

Writes need an access token: any authenticated user can register objects, and
owns them; owners and admins change them, and maintainers can delete access
methods; and only admins list the objects
and post the service info (see [Access control](access-control.md), and
[Who may register objects](#who-may-register-objects) to restrict
registering). DRS-Filer works with any OpenID Connect
provider that issues access tokens as per [RFC
9068](https://www.rfc-editor.org/rfc/rfc9068) (JWTs). The identity provider,
its claims and the groups mapped to the role `admin` are deployment
configuration: the base config has no defaults for them, so each deployment
sets them in an overlay (or in the Helm chart's `config` value), otherwise
the app refuses to start (and the chart refuses to render):

- `security.auth.issuers`: the trusted token issuers (the `iss` claim of
  their tokens, e.g., `https://login.example.org/oidc/`); tokens of other
  issuers are rejected (see
  [Authentication](access-control.md#authentication));
- `security.auth.audience`: the client IDs of the apps whose tokens are
  accepted (the `aud` claim, e.g., of a portal or gateway that registers
  objects, or of a client for scripts), unless
  `security.auth.verify_audience` is `false`, which accepts tokens for any
  audience (not recommended);
- `security.access_control.claim_groups`: the claim with the groups of users
  (e.g., `groups`), needed for admins; add it to
  `security.auth.userinfo_claims` if the identity provider releases it via
  user info only, not in access tokens;
- `security.access_control.group_mapping`: the group(s) whose members are
  admins (values of the group claim, see
  [Admins](access-control.md#admins)), or
  `security.access_control.require_admin: false` to run without admins
  (users can still register objects and change their own then, but nobody
  can change those of others, list the objects or post the service info).

For example:

```yaml
security:
    auth:
        issuers:
            - https://login.example.org/oidc/
        audience:
            - drs-portal
        userinfo_claims:
            - groups
    access_control:
        claim_groups: groups
        group_mapping:
            drs-admins: admin
```

Notes:

- Groups that contain `:` or `#` (e.g., entitlements, which are URNs) must
  be quoted as keys in YAML.
- Without the group claim in the token or in `userinfo_claims`, no user gets
  the role `admin`. Clients must request the scope that releases the claim
  when logging in, and the identity provider must allow it for the client.
- DRS-Filer accepts only access tokens with the `typ` header `at+jwt`
  (`security.auth.verify_token_type`, enabled by default). Before going live,
  check that the identity provider issues such tokens to the clients, and
  that their `aud` matches `audience`: otherwise writes fail with `401
  Unauthorized`.
- To accept tokens of some clients only (e.g., of a portal in front of
  DRS-Filer), list their client IDs in `security.auth.clients` (FOCA
  compares them with the `client_id` claim of tokens, or `azp` without it).

The policy rules (`security.access_control.policies`, see FOCA's [access
control](https://foca.readthedocs.io/en/latest/access-control/#configuring-policies))
say what each role may do. The base config lets any authenticated user
register objects (`register-objects`) and get access URLs, and gives owners
and maintainers of objects their rights (see [Roles on
objects](access-control.md#roles-on-objects)); admins can do everything
without a rule. The rules are named, so that an overlay can add, change or
remove single rules by name (FOCA's [named
entries](https://foca.readthedocs.io/en/latest/configuration/#named-entries)).
Settings for specific identity providers belong to the documentation of the
deployment, not here.

### Who may register objects

By default, every user with an accepted token can register objects, under any
free identifier. If you don't trust all users of your identity provider, for
example of a broad community login, restrict registering in your overlay (or
the Helm chart's `config` value) before you make the service public. To let
only the members of a group register objects (and admins), map the group to a
role of your own, and replace the rule `register-objects` with one for that
role:

```yaml title="registrants.yaml"
security:
  access_control:
    group_mapping:
      drs-admins: admin
      drs-registrants: registrant
    policies:
      register-objects: [p, registrant, /ga4gh/drs/v1/objects/register, POST]
```

To let only admins register objects, remove the rule:

```yaml
security:
  access_control:
    policies:
      register-objects: null
```

The rule also applies to `PUT /objects/{object_id}` with an identifier that
isn't in use. Users who own objects keep their rights on them.

### User identifiers

Users are identified by the `sub` claim of their tokens, namespaced by the
issuer (`<namespace>|<sub>`, by default with the issuer as namespace, e.g.,
`https://login.example.org/oidc/|alice`), also if only one issuer is trusted
(FOCA 0.23), so that trusting another issuer later changes nothing about
what is stored. DRS-Filer stores them in the roles on objects and as who
registered an object (see [Roles on
objects](access-control.md#roles-on-objects)); they also name users in rules of
`security.access_control.policies` (`user:<namespace>|<sub>`, e.g., `[g,
"user:https://login.example.org/oidc/|alice", admin]`) and in roles granted
via FOCA's permissions API (`/admin/access-control/`). Bare users
(`user:alice`) apply to nobody: in `policies`, they make the app refuse to
start, and the permissions API refuses them (`400` with the code
`unknown-user`). Both hold for the app's access control model; with a custom
model, the app only warns on startup, and the permissions API stores such
rules. An issuer may get a shorter
`namespace` (e.g., `ls`; it must not change later, and must differ from
those of the other trusted issuers, or the app refuses to start):

```yaml
security:
    auth:
        issuers:
            - issuer: https://login.example.org/oidc/
              namespace: ls
```

`namespace: ""` keeps the issuer's subjects bare (`alice`), as before FOCA
0.23: for deployments with roles of users granted before (see [FOCA
0.23](upgrading.md#foca-023)); new deployments shouldn't use it. See FOCA's
[migration
guide](https://foca.readthedocs.io/en/v0.23.0/migration-0.23/#subjects-are-always-namespaced-by-issuer).

### Request limits

Most reads are public, and the app validates every request, so large requests
and objects could keep it busy, or exceed the memory of its container. These
limits prevent that. Requests beyond the limits of size, values and nesting
are refused before their body is validated:

| Limit | Setting | Default | Answer |
| --- | --- | --- | --- |
| Size of request bodies | `server.max_content_length` (bytes) | 1 MiB | `413 Payload Too Large` |
| Size of the bodies of requests that read or delete (only `OPTIONS /objects` takes one) | `custom.requests.max_read_body_size` (bytes) | 128 KiB | `413 Payload Too Large` |
| Number of values of a JSON body: each object, array, string, number, boolean and `null` | `custom.requests.max_values` | 10000 | `413 Payload Too Large` |
| Number of values of the bodies of requests that read or delete | `custom.bulk.max_request_length` plus 10, but at most `max_values` | 110 | `413 Payload Too Large` |
| Nesting of arrays and objects in a JSON body | none | 64 levels, that is, about 30 levels of bundles in `contents` | `400 Bad Request` |
| Lengths of strings and arrays of objects, and `size` | specification, see below | see [Registering objects](api.md#registering-objects) | `400 Bad Request` |
| Total size of the objects of a page of `GET /objects`, as stored | `custom.objects.list.max_page_bytes` (bytes) | 1 MiB | The page ends early, but has at least one object |

The number of values matters most, as it determines how long an object takes
to validate when it is registered, and to serve each time it is read:
about 0.1 seconds of a CPU core for 10000 values (measured on a laptop), and
several seconds for a million. The chart gives the app a tenth of a core by
default, so that such reads take ten times as long there.

Requests to operations that need a token check the token first: without a
valid one, they get `401 Unauthorized`, whatever their body. The passport
operations (see [Passport POST endpoints](api.md#passport-post-endpoints))
answer `501 Not Implemented` without parsing the body, unless it is larger than
`server.max_content_length`. FOCA also limits
URL-encoded bodies, which the API doesn't take, to 500 kB
(`server.max_form_memory_size`).

To register larger objects, for example bundles with many `contents` (an entry
with a `name`, an `id` and a DRS URI has five values), raise the limits in an
overlay, and the CPU and memory of the app with them:

```yaml
server:
  max_content_length: 4194304  # 4 MiB
custom:
  requests:
    max_values: 50000
```

`max_values` must be larger than the bulk maximum
(`custom.bulk.max_request_length`) by at least 2, or the app doesn't start.
If you raise the bulk maximum, also raise `max_read_body_size` if the
identifiers wouldn't fit: by default, 100 identifiers of 1000 characters do.
MongoDB stores objects of up to 16 MiB; larger ones get `413 Payload Too
Large`, whatever the limits. The lengths of the fields of objects are part of the API specification: change them with a [patch of the
specification](https://foca.readthedocs.io/en/latest/configuration/api/#patching-specifications).
For example, to allow 2000 aliases, add a patch to an overlay (or to the Helm
chart's `config` value). The list replaces that of the base config, so keep its
patch: without it, access URLs are public (see [Requiring login for
reads](access-control.md#requiring-login-for-reads)):

```yaml
api:
  specs:
    drs:
      patches:
        - api/patches/login-for-access-urls.yaml
        - components:
            schemas:
              DrsObjectRegister:
                properties:
                  aliases:
                    maxItems: 2000
```

The limits apply to new requests: objects that were registered before with
higher limits, or without any, are still served. The app doesn't limit how many
requests a client sends, or how many objects a user registers: set rate limits
at the proxy in front of the app, and see [Roles on
objects](access-control.md#roles-on-objects) on who may register objects.

## Host name

A deployment's overlay sets at least its public host name, which has no
default (the app refuses to start without it), and its service info, as
the base config has placeholders for it:

```yaml
custom:
  drs:
    hostname: drs.example.org
```

The `self_uri` of each object is its hostname-based [DRS
URI](https://ga4gh.github.io/data-repository-service-schemas/preview/release/drs-1.5.0/docs/#section/DRS-URIs),
`drs://<hostname>/<id>` (e.g., `drs://drs.example.org/a1B2c3`), with the
identifier percent-encoded (e.g., `x:y` as `x%3Ay`). DRS clients resolve it
to `https://<hostname>/ga4gh/drs/v1/objects/<id>`, i.e., always via HTTPS
on port 443, so serve the app there (e.g., behind an ingress that
terminates TLS). The app computes `self_uri` when it serves an object, from
the configured host name, not from the `Host` of the request (which clients
set), and doesn't store it: a new host name applies to all objects, also
those registered before.

`hostname` is a lowercase host name (RFC 1123: labels of letters, digits
and `-`, separated by `.`, without `_`; not a number) or an IPv4 address,
without scheme, port or path; DRS URIs can't have ports or IPv6
addresses. It can be set from an environment variable
(e.g., `hostname: ${PUBLIC_HOST}`). Integer settings (the lengths of
identifiers) take integers or strings of digits, so they can be set from
environment variables too.

## Service info

The service info (`GET /service-info`) is configured in FOCA's section
`service_info`: the fields in `service_info.service`, and the package whose
version is served as `version` (`service_info.package: drs-filer`, i.e., the
version of the installed app, or of the image), unless
`service_info.service.version` is set. FOCA validates it on startup against
the service info specification, including the formats of URLs and
timestamps, and warns of values in reserved example domains (e.g.,
`example.org`), as the placeholders of the base config. Fields set to `null`
in an overlay are removed (e.g., `createdAt: null`). The optional timestamps
`createdAt` and `updatedAt` are served only if set.

The config takes precedence: on each start, the app serves the service info
of its config, and replaces any service info stored in the database with it,
also service info with another `id`. Service info posted with `POST
/service-info` is served until the app starts again: when a pod or container
restarts, but also when Gunicorn starts a worker (each worker creates the
app, e.g., after a worker timed out). To change the service info for good,
set it in the deployment's overlay, not with `POST /service-info`:

```yaml
service_info:
  service:
    id: org.example.drs
    name: DRS-Filer of Example
    description: Data Repository Service of Example
    organization:
      name: Example
      url: https://example.org
    contactUrl: mailto:drs@example.org
    documentationUrl: https://drs-filer.readthedocs.io/
    createdAt: "2026-01-01T00:00:00Z"
    environment: prod
```

The base config sets `type` (`org.ga4gh`, `drs`, `1.5.0`: the version of
the DRS specification that the app serves), which mappings in overlays are
merged with; don't set `type` in overlays: it must be the type of the API
that the app serves, and other types fail the start.
The app adds the fields that DRS 1.5 requires (`maxBulkRequestLength`,
`drs`, with the stats of the objects), which it computes (see [Service
info](api.md#service-info) in the API docs); don't set them in the config.

The stats of the objects (`drs.objectCount`, `drs.totalObjectSize`) are
set in `custom.stats`:

```yaml
custom:
  stats:
    # `false` leaves the stats out of the service info, e.g., where reads
    # require login and the number of objects shouldn't show either
    enabled: true
    # How long each process (Gunicorn worker) keeps the stats, in seconds;
    # `0` computes them for each request
    cache_seconds: 60
```

Computing the stats reads every object, so each process keeps them for
`cache_seconds`, which bounds the load that frequent requests to the public
`GET /service-info` put on the database. Writes through a process
recompute its stats at once; with several workers or replicas, the others
serve theirs up to `cache_seconds` late.

The bulk maximum (`maxBulkRequestLength` and `drs.maxBulkRequestLength`) is
set in `custom.bulk`: bulk requests for the authorization info of objects
(`OPTIONS /objects`, see [Authorization
info](access-control.md#authorization-info)) with more identifiers get `413
Payload Too Large`:

```yaml
custom:
  bulk:
    # Maximum number of identifiers of a bulk request, counted as sent
    # (duplicates too); a positive integer
    max_request_length: 100
```

## Identifiers

Objects registered without an identifier (`POST /objects/register`) and
their access methods get random identifiers of `length` characters (default
6), drawn from `charset` (default: letters, digits and `.-_~`), in
`custom.objects.id` and `custom.access_methods.id`. `charset` lists the
characters themselves, which must be unreserved characters of URLs (letters,
digits and `.-_~`); other characters and expressions such as
`string.ascii_letters + string.digits` fail the start, and so does a
`length` that is not a positive integer (see
[Upgrading](upgrading.md#identifier-character-sets)):

```yaml
custom:
  objects:
    id:
      charset: "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
      length: 8
```

## Docker Compose

Docker Compose uses the overlay
[`config.dev.yaml`](https://github.com/elixir-cloud-aai/drs-filer/blob/dev/config.dev.yaml)
(host name `localhost`, i.e., `self_uri`s `drs://localhost/<id>`; a
fictitious token issuer, tokens for
any audience, and no admins required, so that the app starts, but nobody
can get a valid token, and so write, until you set your identity provider, or
disable authentication, see [Running without
authentication](development.md#running-without-authentication)). If your
overlay sets your own identity provider, also set
`security.auth.audience` (your client ID) and
`security.auth.verify_audience: True`, as `config.dev.yaml` accepts tokens
for any audience, i.e., also those issued for other apps of that provider,
and map an admin group (`security.access_control.group_mapping`), as it
requires none. Any user of that provider can register objects then, see [Who
may register objects](#who-may-register-objects). To use your own overlays instead, set
`DRS_FILER_CONFIG_OVERLAY` on the host to their paths in the container, and
mount them in a `docker-compose.override.yaml`, e.g.:

```yaml
services:
  drs-filer:
    environment:
      FOCA_CONFIG_OVERLAY: /etc/drs-filer/config.dev.yaml:/etc/drs-filer/config.local.yaml
    volumes:
      - ./config.local.yaml:/etc/drs-filer/config.local.yaml:ro
```

## Helm chart

The Helm chart writes its overlay to a ConfigMap: the host name
(`custom.drs.hostname`, from the value `hostName`) and the MongoDB host, merged
with the value `config`, which takes the settings of this page (e.g., the
service info, `service_info.service`; see
[Configuration](deployment.md#configuration) in the deployment guide).
