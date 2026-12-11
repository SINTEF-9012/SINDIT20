# Fix plan: 2026-12 code review, backend (`sindit`)

Written 2026-12-04 against `main` at `f587e8d`. Source: a two-model review (Claude and GPT, each verifying the other's findings against the code) of both SINDIT repositories. Issue ids (BE-nn backend, FE-nn frontend, X-nn both) are shared between the two repositories' plans. Execution lists for `/run-plan` are kept locally in `.claude/plans/` and refer to the steps here.

This document describes weaknesses that are not fixed yet. `main` is mirrored publicly: see decision 18 before merging it into `main`.

## Principles

- Security first, then workspace isolation, then broken features, then hygiene.
- Workspace isolation (BE-01) is the foundation: BE-12, BE-14, BE-21, BE-24, BE-57 and X-06 build on it.
- Every step leaves the system working; interface changes (endpoints and models, stored formats, graph and EDC ids, environment variables) are decisions for a maintainer.
- Every fix comes with a regression test that reproduces the failure described for its issue.

## Decisions

| # | Topic | Options | Recommendation | Status |
|---|---|---|---|---|
| 1 | Workspace isolation design (BE-01) | (a) workspace graph passed explicitly per request and per background worker; (b) one KG connector instance per workspace; (c) keep the global and lock it (serialises everything; background threads still wrong) | (a) | decided (owner, 2026-12-04): (a) workspace passed explicitly per request and per background worker |
| 2 | Metamodel endpoints require login (X-07) | require auth; stay public but escaped | require auth, after the frontend routes them through its proxy | decided (owner, 2026-12-04): require login on /metamodel (after frontend F1.3) |
| 3 | Create semantics (X-01) | create endpoints reject an existing URI with 409; frontend checks first; both | backend 409 plus a frontend message | decided (owner, 2026-12-04): backend 409 on an existing URI plus a frontend message |
| 4 | EDC asset/contract id scheme (BE-15) | ids include the dataspace, with a one-off migration of existing offers; keep ids and add a lookup table | ids include the dataspace; migrate | decided (owner, 2026-12-04): ids include the dataspace, with a one-off migration |
| 5 | Username to workspace graph naming (BE-13) | collision-free encoding plus migration of existing graphs; reject colliding usernames at provisioning | reject collisions now | decided (owner, 2026-12-04): reject colliding usernames (no migration) |
| 6 | Credentials in git history (BE-08, BE-09, BE-80) | rotate and remove going forward; additionally rewrite history (irreversible; the public mirror already has them) | rotate and remove going forward | decided (owner, 2026-12-04): rotate and remove going forward, no history rewrite |
| 7 | Outbound request policy (BE-69) | allowlist; block private/link-local/metadata ranges; admin-only destinations | block private, link-local and metadata ranges by default, configurable allowlist | decided (owner, 2026-12-08): block private, loopback, link-local and metadata ranges by default, with an environment-configured allowlist (B5.3) |
| 8 | CORS and trusted proxy headers (BE-70) | configure origins and trusted proxies via environment; keep as is | environment-configured, safe defaults | decided (owner, 2026-12-08): origins and trusted proxies from the environment, safe defaults (B5.2) |
| 9 | Deprecated vault query-parameter endpoint (BE-71) | remove; keep with a deprecation date | remove | decided (owner, 2026-12-08): remove the query-parameter form (B5.1) |
| 10 | Property ownership on asset/collection delete (BE-72) | cascade unshared properties; leave and show orphans; block the delete | cascade unshared properties | decided (owner, 2026-12-08): cascade properties no other node references (B5.4); narrowed by the owner on 2026-12-08 (B5.4, after review round 6 on !50) to named members; the narrowing lifted by the owner on 2026-12-10 (B6.3): inline (blank-node) collections are followed too and go when nothing else refers to them |
| 11 | Agreement deletion on unpublish (BE-73) | confirm against the deployed MVD build first | - | open (owner, 2026-12-08): stays open, checked at CHECKPOINT EDC (deploy) |
| 12 | Active workspace per session or per user (X-06) | per session/tab; per user (today) | per session, after BE-01 | decided (owner, 2026-12-08): workspace per session/tab, sent with each request (B5.5) |
| 13 | Password cookie replacement (X-03) | refresh tokens as in sindit-frontend docs/auth-refresh-tokens.md; keep for now | refresh tokens | decided (owner, 2026-12-08): refresh tokens as in sindit-frontend `docs/auth-refresh-tokens.md` |
| 14 | Legacy components and /dashboards, /3d prototypes (FE-44) | delete; finish; hide behind a flag | delete what is unreachable; decide on the prototypes | decided (owner, 2026-12-08): frontend only (delete what is unreachable; the /dashboards and /3d prototypes stay open), nothing in this repository |
| 15 | Dependency upgrades (BE-67, npm audit) | one upgrade item per repository; per package | one item per repository | decided (owner, 2026-12-04): one upgrade item per repository |
| 16 | Integration branch | develop created from main for this plan | done (this plan is on develop) | decided |
| 17 | Where the plan lives | committed on develop in docs/; local only | committed on develop (this file) | decided |
| 18 | This plan on main (public mirror) | merge docs/ into main as is; remove or shorten the plan before the first develop-to-main merge; merge only after all must-fix items are deployed | merge only after the must-fix steps are deployed | decided (owner, 2026-12-08): merge into `main` only after the must-fix steps are deployed |
| 19 | streamingPath syntax (B1.1, review finding on !5) | reject code-like characters (`()[]{}'";\`, `__`) with 422; reject only expression-looking paths | any text without control characters is a literal key or slash path; paths are never evaluated; an expression-style path is a literal key that matches only identical key text (a warning is logged once when a path matches nothing) | decided (owner, 2026-12-04) |
| 20 | Delete's EDC cleanup (B1.5, review finding 9 on !9) | keep it inert until ids include the dataspace; harden it now (no initial sync, strict owner match, `get_asset` per item); accept the risk until B2.3b | keep it inert | decided (owner, 2026-12-04): keep it inert; offers stay in the EDC after a dataspace delete until B2.3b (decision 4) and B3.4a (BE-20) |
| 21 | Failed connection/AI invoker replacement (B1.6a, !10 review findings after round 3) | extra round 4 to finish teardown and recovery here; revert to develop's behaviour and move it to B2.2; keep it and defer the findings | revert and move to B2.2 | decided (owner, 2026-12-04): a failed replacement leaves the running connection or AI invoker unchanged (it keeps the secret it was started with); teardown and recovery move to B2.2; nothing in !10 may delete an S3 object |
| 22 | Development accounts file (BE-09, after B1.7a) | keep the tracked `user.json` with development accounts (README: never on a reachable machine); untrack it, git-ignore it and ship `user.example.json` with a placeholder account | untrack it with an example | decided (owner, 2026-12-04): `user.json` untracked and git-ignored, `user.example.json` with a placeholder account and no hash; developers create their own local account (B1.7d) |
| 23 | Frontend user profile storage (sindit-frontend F1.2) | keep the user profile (no token) in localStorage; move it out of localStorage | keep it in localStorage | decided (owner, 2026-12-04): F1.2 keeps the user profile, without any token, in localStorage |
| 24 | Frontend session check on page load (sindit-frontend F1.4b) | keep the user signed in when the check gets no clear answer; sign the user out on any failed check | keep signed in | decided (owner, 2026-12-04): when the page-load session check gets no clear answer, the user stays signed in |
| 25 | Explicit "delete the stored file" option for S3 properties (B3.1a, review finding 4 on !11) | add a confirmed API option that deletes the S3 object; no such option for now (`DELETE /kg/node` stays reference-only) | none for now | decided (owner, 2026-12-04): no explicit delete-file API option for now; stored objects are never deleted through the API |
| 26 | When the legacy shared-graph selection goes (CHECKPOINT B2.0, review finding 5 on !19) | (A) keep the `set_graph_uri` line in `get_request_workspace` until the end of B2.1b and remove it there; (B) B2.1a also migrates the setup modules and workers and removes it | (A) | decided (owner, 2026-12-07): (A); B2.1a migrates the routes only, B2.1b migrates the workers, makes `kg_connector` required, removes the line and makes the root connector strict |
| 27 | Newest row of a PostgreSQL table/field property (B3.7c, BE-50) | (1) optional `orderBy` column in `propertyIdentifiers` (`ORDER BY <col> DESC LIMIT 1`), without it one unordered row and a warning when built; (2) required `orderBy`, properties without it are not built; (3) no new setting, `LIMIT 1` only, the newest row only through `query` | (1) | decided (owner, 2026-12-07): (1); no stored property breaks, README documents `orderBy` |
| 28 | How `/health/ready` bounds a slow GraphDB (B4.3, BE-77, review rounds 1-6 on !43) | (A) a socket-level deadline: probe sockets registered through a custom adapter and shut down at 5 s; (B) at most one probe in flight, the check waits up to 5 s for it and answers 503 otherwise (also while an earlier probe still runs), the probe bounded by `GRAPHDB_TIMEOUT` | (B) | decided (owner, 2026-12-08): (B); the adapter, `_get_connection` and socket `dup()` machinery removed. Known limit, accepted by the owner (2026-12-08, review round 7 finding 14 on !43, extended the same day to round 8 finding 15): any peer that keeps the single probe busy (response headers trickled forever, or a body that never decodes to a byte, such as a compressed stream) keeps it alive past `GRAPHDB_TIMEOUT` (a per-read timeout), and readiness answers 503 meanwhile; GraphDB is an internal service, and such a peer is broken. Options not taken: a socket-level cancel for headers only; a fresh probe once the one in flight is older than `GRAPHDB_TIMEOUT` |
| 29 | uv version in the Docker image and CI (B4.4, BE-67, review round 1 finding 5 on !44) | (1) keep `pip install uv` unpinned; (2) pin one uv version in the Dockerfile and the CI `.locked-install` template | (2) | decided (owner, 2026-12-08): (2), `uv==0.11.23` (the version that wrote `uv.lock`); README and AGENTS.md say where it is pinned, so an upgrade is a deliberate change in both places. Option not taken: (1) |
| 30 | The unmaintained `coverage-badge` (needs `pkg_resources`, gone from the fixed setuptools) (B4.6, BE-67, review round 1 finding 1 on !46) | (1) drop it from the `test` extra and the CI badge step and `coverage.svg` artifact; (2) replace it with genbadge on `coverage.xml`; (3) hold setuptools below 81, its two advisories left open | (1) | decided (owner, 2026-12-08): (1); the README shows SonarQube's coverage badge, not `coverage.svg`. Options not taken: (2), (3) |
| 31 | Client-visible effects of FastAPI 0.165 / Starlette 1.10 (B4.6, BE-67, review round 1 finding 4 on !46) | (1) accept them; (2) upgrade and restore the old 422 body and the 401 for another `grant_type` with a custom handler; (3) stay on FastAPI 0.110 / Starlette 0.37, its 7 advisories open | (1) | decided (owner, 2026-12-08): (1): 422 bodies without pydantic's `url`, `/token` with a `grant_type` other than `password` answers 422 (was 401), CORS answers echo the `Origin` with `Vary: Origin` (tests in `src/tests/test_dependency_upgrades.py`); follow-up: restrict CORS to known origins. Options not taken: (2), (3) |
| 32 | Where in-memory refresh-token hashes are stored (B5.6, X-03) | (a) `refresh_tokens.json` beside `WORKSPACE_PATH`, atomic owner-only writes, hashes only, expired entries pruned, survives restarts, no new variable; (b) process memory only (a restart ends every sign-in); (c) a file at a new `REFRESH_TOKEN_PATH` | (a) | decided (owner, 2026-12-08): (a) |
| 33 | In-memory refresh lifetimes (B5.6, X-03) | (a) 8 h per refresh token, renewed by each refresh, sign-in at most 7 days after the password login, code constants (access token stays 30 min); (b) the same from new environment variables (`REFRESH_TOKEN_IDLE_HOURS`, `REFRESH_TOKEN_MAX_DAYS`); (c) other values | (a) | decided (owner, 2026-12-08): (a) |
| 34 | A spent refresh token used again (B5.6, X-03) | (a) 401 and every token of that sign-in revoked (RFC 9700); (b) 401 only, the newest token stays valid | (a); the frontend proxy refreshes one at a time per sign-in | decided (owner, 2026-12-08): (a) |
| 35 | `POST /token/logout` answer and Keycloak rotation (B5.6, X-03) | (a) 204 for any refresh token, no access token needed, 503 if Keycloak is down; `revokeRefreshToken: true` in the shipped realm import, keycloak/README for existing realms; (b) as (a) but the realm import unchanged; (c) 401 for an unknown or expired token | (a) | decided (owner, 2026-12-08): (a) |
| 36 | Upper bound for `limit` on the paged list routes (B6.7, B3.10's follow-up) | (1) 1000, a larger `limit` answers 422 (FastAPI validation, `le=1000`); (2) another bound; (3) cap a larger `limit` silently | (1) | decided (owner, 2026-12-10): (1). Options not taken: (2), (3) |
| 37 | Upper bound for `depth` on the paged list routes and `GET /kg/node` (B6.11, B6.7's follow-up) | (1) 5, a larger `depth` answers 422 (FastAPI validation, `le=5`), defaults unchanged; (2) another bound; (3) cap a larger `depth` silently; (4) no bound | (1) | decided (owner, 2026-12-11): (1). Options not taken: (2), (3), (4). `GET /ai_inference/property` and `GET /ai_deployment/deployment` are included (B6.12; owner, 2026-12-11) |
| 38 | Inline (blank-node) non-collection members of an asset on its delete (B6.3's follow-up, decision 10) | (1) they stay after the asset's delete, as before; (2) delete them with the asset | (1) | decided (owner, 2026-12-11): (1). Options not taken: (2) |
| 39 | `/token` when the refresh-token file cannot be written at login (B5.6, X-03; the implementer's decision, confirmed) | (1) 200 with an access token only (refresh answers 503); (2) 503 | (1) | decided (owner, 2026-12-11): (1). Options not taken: (2) |
| 40 | Form of the secret delete route (B6.13) | (1) `DELETE /vault/secret` with the JSON body `{"secret_path"}`, as `POST /vault/secret` (query parameters ignored, no body: 422); (2) a query parameter; (3) `POST /vault/secret/delete` | (1) | decided (owner, 2026-12-11): (1). Options not taken: (2), (3) |
| 41 | Deleting a path not in the caller's vault (B6.13) | (1) 404, for the file vault and HashiCorp Vault alike (HashiCorp: checked before deleting); (2) success anyway | (1) | decided (owner, 2026-12-11): (1). Options not taken: (2) |
| 42 | Deleting a secret a node still names (B6.13) | (1) delete anyway; running runtimes keep working and fail as for a missing secret (`UnresolvedSecret`) when next built; (2) 409 unless `force` | (1) | decided (owner, 2026-12-11): (1). Options not taken: (2) |
| 43 | Per-node failure reasons on `DELETE /dataspace/publish` and `POST /dataspace/sync` (frontend retest 2026-12-11) | (1) after CHECKPOINT EDC, as B3.4c, since the reasons depend on the EDC's real behaviour (and on decision 11); (2) now, against a mocked EDC; (3) leave as is | (1) | decided (owner, 2026-12-11): (1). Options not taken: (2), (3) |
| 44 | Access tokens after logout with in-memory authentication (frontend retest 2026-12-11) | (1) keep: an access token stays valid until it expires (30 minutes) after logout, which revokes the refresh token's sign-in only; a known limit (with Keycloak every request checks the session through `userinfo`, so logout ends it at once); (2) 15-minute access tokens; (3) a revocation list | (1) | decided (owner, 2026-12-11): (1). Options not taken: (2), (3) |

Checkpoints that only concern deployed systems (credential rotation, deploy order) are done by the owner before deploying main; the run does not wait for them (owner, 2026-12-04).

Answers given during a run are added here as the next numbers, with the options not chosen.

## Steps

### Phase B1 – Close the worst security holes
Small, independent fixes. No step here depends on the workspace-isolation redesign.

#### B1.1 – Remove eval() from MQTT streamingPath

**Do:** In `connectors/property_mqtt.py` replace the `eval()` fallback with a dotted JSON-path lookup only; validate `streamingPath` when a streaming property is created or updated (`kg_endpoints.py` streaming_property handlers) and reject anything that is not a plain path with 422.

**Tests:** a streamingPath containing Python code is rejected on save (422) and never evaluated; dotted paths and plain keys still extract values from nested JSON; a missing path returns None without raising.

- **BE-02 – MQTT streamingPath falls back to eval(): any authenticated user can run Python in the backend** (must-fix, confirmed)
  - Problem: MQTTProperty passes a streamingPath that has no "/" and is not a top-level JSON key to eval() with an empty globals dict (builtins remain reachable) and the decoded payload as local. streamingPath is a free string saved and activated by POST /kg/property/streaming.
  - Fails when: A workspace user creates a streaming property whose path is a Python expression; when the next JSON message arrives the backend evaluates it with the server process's privileges (files, environment, network, other workspaces).
  - Where: `src/sindit/knowledge_graph/graph_model.py:161`; `src/sindit/connectors/property_mqtt.py:101`; `src/sindit/connectors/property_mqtt.py:103`; `src/sindit/connectors/property_mqtt.py:89`
  - Fix direction: Remove eval entirely; support only a declarative path syntax (key/index traversal or a vetted JSONPath library) and validate streamingPath on input. Existing stored paths that relied on expressions need a migration note.

#### B1.2 – Escape every value placed into SPARQL

**Do:** Add one helper for IRIs (validate as absolute IRI, reject `<>"{}|^`\\` and whitespace) and one for literals (escape per SPARQL 1.1) in `knowledge_graph/`; use them for every `[placeholder]` replacement in `kg_connector.py` and the metamodel queries. Replace the raw `filtering_condition` of advanced search with a fixed set of operators. Make unit search case-insensitive on both sides.

**Not in this step:** Authentication on /metamodel (B1.3).

**Tests:** IRI parameters with `>` or whitespace are rejected; literals with quotes and backslashes are escaped and still match; advanced search accepts only the allowed operators; unit search finds a unit with an upper-case search term.

- **BE-03 – Request values are spliced into SPARQL without escaping (incl. raw filtering_condition and unauthenticated unit lookups)** (must-fix, confirmed)
  - Problem: node_uri, type_uri, relationship_uri, attribute, attribute_value, search_term and unit uri are inserted into SPARQL templates with str.replace/f-strings (BIND(<...>), FILTER CONTAINS literals, predicate positions, the delete update). Advanced search additionally inserts filtering_condition verbatim into FILTER(...), which cannot be made safe by escaping. /metamodel/search_unit and /metamodel/unit do this without authentication, and dataspace routes pass raw URIs to the same builders. The verifier notes that GET /kg/node disclosure of foreign subjects is not straightforward because hydration needs a typed subject, but the injection surface (including cross-graph EXISTS probes and the update path) is real.
  - Fails when: A user (or an anonymous caller on the unit routes) closes the IRI or literal and adds graph patterns, reading or probing data in other users' named graphs or altering the delete update.
  - Where: `src/sindit/api/metamodel_endpoints.py:9`; `src/sindit/api/kg_endpoints.py:626`; `src/sindit/knowledge_graph/kg_connector.py:444`; `src/sindit/knowledge_graph/kg_connector.py:189`; `src/sindit/knowledge_graph/kg_connector.py:80`; `src/sindit/knowledge_graph/kg_connector.py:83`
  - Fix direction: Validate IRIs (strict IRI grammar, reject <>"{}| and whitespace) and escape literals through one helper used by every template, or move to parameterised bindings (VALUES / initBindings). Replace filtering_condition with a structured filter (operator + typed value) and keep queries scoped to the caller's graph.
- **BE-62 – Unit search lower-cases the stored text but not the search term** (should-fix, confirmed)
  - Problem: find_unit.sparql applies LCASE to the label only; search_unit inserts the term unchanged.
  - Fails when: A user types "Celsius" and gets no units.
  - Where: `src/sindit/knowledge_graph/queries/find_unit.sparql:18`
  - Fix direction: Lower-case both sides (after escaping, see BE-03).

#### CHECKPOINT DEC-2 – Metamodel login and frontend order
Answer decision 2. If auth is required: confirm that frontend step F1.3 (metamodel calls through the proxy) is merged and deployed, otherwise the unit search in the UI breaks when B1.3 lands.

#### B1.3 – Require authentication on /metamodel

**Do:** Add the `get_current_active_user` dependency to all routes in `api/metamodel_endpoints.py`, as decision 2 says.

**Needs:** CHECKPOINT DEC-2.

**Tests:** each /metamodel route returns 401 without a token and 200 with one.

- **X-07 – Metamodel endpoints are unauthenticated** (decision, confirmed)
  - Problem: All four /metamodel routes lack an auth dependency; the frontend calls them directly from the browser (FE-13).
  - Fails when: An anonymous client enumerates the unit catalogue (and today reaches the injectable queries, BE-03).
  - Where: `src/sindit/api/metamodel_endpoints.py:9`
  - Fix direction: Options: add get_current_active_user and route frontend calls through the proxy; or document them as public read-only reference data after BE-03.

#### B1.4 – Never log the JWT signing key; keep it across restarts

**Do:** In `authentication/in_memory.py` remove the key from the log line; when no `SECRET_KEY` is set, reuse the key stored in the vault before generating a new one.

**Tests:** no log record contains the generated key (caplog); a second InMemoryAuthService instance reuses the stored key, so tokens stay valid.

- **BE-11 – Generated JWT signing key is logged at INFO and regenerated on every start** (must-fix, partly)
  - Problem: InMemoryAuthService generates an HS256 key when none is configured, logs it with logger.info and stores it in the global vault without ever reloading it. Scope per verifier: restart invalidates bearer tokens, but the frontend proxy re-logs in silently, so users are not visibly signed out.
  - Fails when: Logs are shipped to a shared aggregator; a reader copies the key and mints a token for another user.
  - Where: `src/sindit/authentication/in_memory.py:20`; `src/sindit/authentication/in_memory.py:23`
  - Fix direction: Never log the key; require SECRET_KEY from the environment/secret store (fail fast in production) or persist the generated key in a location only the server reads, and load it on start.

#### B1.5 – Dataspace: server-side workspace, published-only callback

**Do:** In `api/dataspace_endpoints.py` ignore any client `sinditWorkspaceUri` and use the caller's current workspace; the callback serves only nodes in the dataspace's published list, with a fixed depth (no client `depth`), and returns 404 otherwise; the catalog response drops `authCode`/callback-key fields.

**Tests:** a management request with another workspace URI binds the caller's own workspace; the callback returns 404 for an unpublished node and ignores a depth parameter; catalog responses contain no callback key.

- **BE-04 – Dataspace management accepts a client-chosen sinditWorkspaceUri, binding a dataspace callback to another user's graph** (must-fix, confirmed)
  - Problem: POST /dataspace/management only fills sinditWorkspaceUri when it is empty; any other value is saved and used as the connector's workspace and registry key without an ownership check. The callback then switches to that graph and serves nodes from it.
  - Fails when: User A creates a dataspace with sinditWorkspaceUri set to B's workspace graph and their own callback key, then calls the callback with that key to read B's nodes.
  - Where: `src/sindit/api/dataspace_endpoints.py:122`
  - Fix direction: Always derive the workspace from the authenticated user and reject (403) any client value that is not one of the caller's workspaces; consider dropping the field from the request model.
- **BE-05 – Dataspace callback serves any node of the workspace at any depth, not only published assets** (must-fix, partly)
  - Problem: dataspace_node_callback validates only the per-dataspace X-Api-Key and then loads any node_uri at a caller-chosen depth; it never checks dataspaceAssets and keeps working after an asset is unpublished. Confirmed for any holder of the callback key (EDC data plane, its operators). Whether an external consumer can also override node_uri/depth through the data plane's query proxying depends on the deployed EDC build and was not established.
  - Fails when: A party that has the callback key (or a consumer whose query parameters are proxied) requests an unpublished node URI with a large depth and receives the workspace's unpublished data.
  - Where: `src/sindit/api/dataspace_endpoints.py:352`; `src/sindit/api/dataspace_endpoints.py:391`; `src/sindit/api/dataspace_endpoints.py:390`
  - Fix direction: Require node_uri to be in the dataspace's dataspaceAssets (and the asset to still be published), cap depth to the published value, and stop forwarding consumer-supplied node_uri/depth parameters. Check the EDC proxy settings in edc_mapping.
- **BE-27 – Catalog endpoint returns raw EDC asset records including the callback key (authCode)** (should-fix, partly)
  - Problem: publish_node puts the resolved callback key into dataAddress.authCode, and GET /dataspace/catalog returns list_assets records unredacted (ownership filtering relies on dataAddress being present). Scope: the key goes to the owner's browser and logs, not to other users.
  - Fails when: The owner opens the catalog view; the key is visible in the browser's network log and any proxy logging.
  - Where: `src/sindit/api/dataspace_endpoints.py:340`; `src/sindit/api/dataspace_endpoints.py:341`
  - Fix direction: Return a projection without dataAddress secrets (or redact authCode/authKey) and do not log raw EDC bodies at DEBUG.

#### B1.6a – No global-vault fallback for user secrets

**Do:** Connector rebuilds (`dataspace/setup_dataspace.py`, `connectors/setup_connectors.py`, `connector_dataspace.py`) resolve vault paths only in the owning user's vault; a missing username raises instead of falling back to the global vault.

**Tests:** a rebuild with a path that exists only in the global vault fails and sends nothing; a rebuild without username raises.

- **BE-06 – Dataspace connector rebuilds resolve vault paths in the global vault (which holds the JWT signing key)** (must-fix, confirmed)
  - Problem: test_connection, publish, sync and catalog call update_dataspace_node without username; on a registry miss the builder resolves the node's key paths through get_vault_for_username(None), i.e. the global vault, where in-memory auth stores its generated signing key. A miss is reachable because the bulk loader marks a workspace initialised even when it failed, and a user-controlled EDC can make start() fail.
  - Fails when: A user configures a dataspace whose management key path names a global-vault entry and whose endpoint is their own server, forces a registry miss and calls Test; the resolved global secret is sent in the management header.
  - Where: `src/sindit/api/dataspace_endpoints.py:201`; `src/sindit/api/dataspace_endpoints.py:239`; `src/sindit/dataspace/setup_dataspace.py:44`; `src/sindit/api/dataspace_endpoints.py:199`
  - Fix direction: Pass the caller's username on every rebuild and make the vault lookup fail closed when no user is given; never fall back to the global vault for user-supplied paths. Keep server secrets out of any vault that user paths can address.

#### B1.6b – HashiCorp vault: path segments and per-user listing

**Do:** In `common/vault/` reject secret paths with `..`, absolute or empty segments before building the HashiCorp path; make `listSecretPaths` return the user's paths relative to their prefix.

**Tests:** `..` and absolute paths are rejected; listing returns the user's own paths and none of another user's (hvac mocked).

- **BE-16 – HashiCorp vault per-user prefixes can be escaped with ".." path segments** (must-fix, confirmed)
  - Problem: UserScopedHashiCorpVault._scoped builds "{prefix}/{path}" without validation; hvac keeps ".." segments and urllib3 normalises them, so a path can reach another user's prefix under the shared token. Applies only when the HashiCorp backend (marked untested) is enabled.
  - Fails when: A user sets a connection passwordPath that climbs into another user's prefix and points the connection at their own host.
  - Where: `src/sindit/common/vault/vault.py:128`
  - Fix direction: Validate vault paths (no empty, "." or ".." segments, restricted character set) in one place for both vault backends, and use per-user Vault policies or tokens rather than a shared token where possible.
- **BE-29 – HashiCorp per-user listSecretPaths never returns the user's secrets** (should-fix, confirmed)
  - Problem: HashiCorpVault.listSecretPaths lists only the KV v2 mount root (LIST is not recursive), so the user wrapper's prefix filter turns the user's folder entry into an empty string instead of the user's keys.
  - Fails when: With USE_HASHICORP_VAULT the vault page shows no secrets (or a single blank entry) for every user.
  - Where: `src/sindit/common/vault/vault.py:144`
  - Fix direction: List under the user's prefix (recursively if nested paths are allowed) and return paths relative to it; add a test against a dev Vault.

#### B1.6c – Atomic, owner-only vault and workspace files

**Do:** Write the file vault and the workspace registry via temp file + `os.replace`, created with mode 0600; a corrupt file is reported, not silently reset.

**Tests:** an interrupted write leaves the old file intact; new files have mode 0600; a corrupt registry raises a clear error instead of resetting.

- **BE-28 – Workspace registry and vault files are rewritten in place; a torn write resets all mappings** (should-fix, confirmed)
  - Problem: _save_workspaces and FsVault open the live file with "w" and dump into it; on load a JSON error becomes an empty registry, which the next save persists.
  - Fails when: The container is killed during a workspace switch; after restart every user lands in a fresh default workspace.
  - Where: `src/sindit/authentication/workspace_service.py:27`; `src/sindit/authentication/workspace_service.py:84`
  - Fix direction: Write to a temp file, fsync and os.replace; on parse errors fail loudly and keep a backup instead of resetting.
- **BE-30 – File vault files are created with default (umask) permissions** (should-fix, confirmed)
  - Problem: FsVault writes per-user and global vault files with plain open(..., "wb"), typically 0644, into the bind-mounted ./data_sindit.
  - Fails when: Another local account on the host reads ./data_sindit/vault files.
  - Where: `src/sindit/common/vault/vault.py:53`
  - Fix direction: Create files with 0600 (os.open with mode or chmod after write) and the data directory with 0700.

#### B1.7a – Safe compose and image defaults

**Do:** In `docker-compose.yaml` stop publishing GraphDB on all interfaces (internal network, or `127.0.0.1` for local use); the production image does not seed the development account or load the development env; fix the Keycloak URL and client-secret wiring in `docker_environment_backend.env`. Remove the plaintext password from committed files (as decision 6 says).

**Not in this step:** Rotating credentials on deployments (CHECKPOINT ROTATE).

**Tests:** `docker compose config` shows no GraphDB port on 0.0.0.0; the image starts without the dev account (documented check); gitleaks with the repository config passes.

- **BE-07 – Default Compose publishes GraphDB on all interfaces with security off** (must-fix, confirmed)
  - Problem: docker-compose.yaml maps 7200:7200 on all host interfaces; the GraphDB image (ontotext/graphdb 10.2.2) runs with security disabled by default and nothing in GraphDB/ enables it. The backend only needs the internal Compose network.
  - Fails when: An operator starts the documented compose on a server; anyone on the network opens the GraphDB workbench or SPARQL endpoint and reads or deletes all users' data.
  - Where: `docker-compose.yaml:4`
  - Fix direction: Drop the host port mapping (or bind it to 127.0.0.1) and enable GraphDB security with credentials supplied via environment; document how to reach the workbench for admins.
- **BE-09 – Backend image and compose ship development defaults, including a seeded account whose password appears in the repository** (must-fix, confirmed)
  - Problem: The entrypoint copies the tracked user.json (two enabled accounts with password hashes) into /app/data on first start; one hash matches a password literal in a repository script (checked locally, not quoted). The image also sets LOG_LEVEL=DEBUG, bakes GraphDB credentials and a placeholder Keycloak secret into ENV, defines no SECRET_KEY and runs as root.
  - Fails when: An operator deploys with the documented compose; anyone who has read the repository signs in with the seeded account.
  - Where: `Dockerfile:31`
  - Fix direction: Do not seed accounts; create the first admin from an operator-supplied secret on first start. Default LOG_LEVEL to INFO, move credentials to env/secret files, require SECRET_KEY, and add a non-root USER. Rotate the seeded password wherever it was deployed.
- **BE-66 – Docker backend env points Keycloak at the container's own localhost with a non-matching client secret** (should-fix, confirmed)
  - Problem: docker_environment_backend.env sets KEYCLOAK_SERVER_URL to localhost (the backend container) and a client secret that does not match the realm.
  - Fails when: An operator sets USE_KEYCLOAK=True in Docker; every login fails.
  - Where: `src/sindit/environment_and_configuration/docker_environment_backend.env:22`
  - Fix direction: Use the Keycloak service name/host-gateway, read the client secret from an env/secret file and document it.

#### B1.7b – Keycloak: no secrets in the realm import, consistent variables

**Do:** Strip keys, client secrets, users and credentials from `keycloak/import/sindit-realm.json` (Keycloak generates keys; the client secret comes from the environment); make README, compose and entrypoint use the same admin and hostname variables; enable brute-force protection and require TLS outside local dev; the entrypoint stops retrying after a bounded time.

**Tests:** the realm file contains no private key, client secret, user or credential (script check in tests); compose fails fast when the admin password variable is unset; the entrypoint exits non-zero after the retry limit.

- **BE-08 – Keycloak realm import ships private realm keys, a confidential client secret and user password hashes** (must-fix, partly)
  - Problem: keycloak/import/sindit-realm.json contains populated RSA signing/encryption private keys, HS512/AES secrets, a confidential client secret with service accounts enabled and two enabled users with password credential records; the image copies it to the import folder and imports it on first start. Scope per verifier: affects deployments created from a fresh database; a direct SINDIT login with a client-credentials token was not established.
  - Fails when: An operator builds the published Keycloak image; anyone with the repository can mint realm tokens or use the client secret against that Keycloak.
  - Where: `keycloak/import/sindit-realm.json:1529`; `keycloak/import/sindit-realm.json:1526`
  - Fix direction: Replace the export with a sanitised realm (no keys, no users, no client secret; let Keycloak generate keys), rotate the affected keys/secret wherever the realm was imported, and add a CI check that rejects private keys in the import file.
- **BE-10 – Keycloak compose ignores the documented KC_ADMIN_PASSWORD/KC_HOSTNAME, leaving the example bootstrap admin password active** (must-fix, partly)
  - Problem: The README tells operators to set KC_ADMIN_PASSWORD and KC_HOSTNAME, but compose and the entrypoint read KC_BOOTSTRAP_ADMIN_PASSWORD (set to a public example value in .env.example) and never pass KC_HOSTNAME (hostname strictness is off). Scope per verifier: the operator must copy .env.example as instructed and not change the bootstrap variable themselves.
  - Fails when: Operator copies .env.example, sets the variables named in the README, starts Keycloak behind the documented reverse proxy; the admin console accepts the example admin password.
  - Where: `keycloak/docker-compose.keycloak.yaml:10`
  - Fix direction: Align README, .env.example and compose on one set of variable names, make the admin password required with no example default, pass KC_HOSTNAME and enable hostname strictness for production.
- **BE-65 – Keycloak image disables TLS on the master realm and brute-force protection, and publishes the management port** (should-fix, partly)
  - Problem: entrypoint.sh sets the master realm sslRequired to NONE; the shipped realm has SSL and brute-force protection off; compose publishes port 9000 on all interfaces.
  - Fails when: With the example bind, admin logins travel over plain HTTP and can be brute-forced.
  - Where: `keycloak/entrypoint.sh:50`
  - Fix direction: Keep sslRequired at external, enable brute-force detection in the realm export, bind 9000 to localhost.
- **BE-68 – Keycloak entrypoint loops forever before reaching process supervision** (should-fix, confirmed)
  - Problem: entrypoint.sh has unbounded until-loops for readiness and kcadm login before wait -n.
  - Fails when: The bootstrap admin is rotated; on restart the container never becomes healthy and never exits.
  - Where: `keycloak/entrypoint.sh:46`
  - Fix direction: Bound the loops with a timeout and exit non-zero; check the Keycloak child while waiting.

#### B1.7c – Telegraf demo token from the environment

**Do:** Replace the literal token in `ruuvitag/telegraf.d/toyfactory.telegraf.conf` with `${INFLUX_TOKEN}` and document it; find out why the repository gitleaks config does not flag the file and fix the allowlist if it is too broad.

**Tests:** gitleaks with the repository config flags a literal token in that file (fixture) and passes on the new file.

- **BE-80 – InfluxDB API token committed in the RuuviTag Telegraf demo configuration** (should-fix, to-confirm)
  - Problem: ruuvitag/telegraf.d/toyfactory.telegraf.conf contains a literal InfluxDB v2 token in the influxdb_v2 output. The repository's own gitleaks run does not flag it, so the pre-commit hook would not have caught it either.
  - Fails when: Anyone with access to the public mirror uses the token against an InfluxDB that still accepts it and reads or writes the toy-factory buckets.
  - Where: `ruuvitag/telegraf.d/toyfactory.telegraf.conf:16`
  - Fix direction: Replace the literal with an environment variable reference (Telegraf supports ${VAR}), rotate the token on any instance that accepted it, and check why the repository's gitleaks configuration does not flag this file.

#### CHECKPOINT ROTATE – Rotate exposed credentials
A person, outside the run: rotate the Keycloak realm keys and client secret, the seeded account password, the Keycloak admin password, the InfluxDB token and any logged `SECRET_KEY` on every deployment that used the committed files; confirm no deployed GraphDB is reachable from outside. The values are public through the GitHub mirror.

#### CHECKPOINT DEC-5 – Username to workspace naming
Answer decision 5 before B1.8.

#### B1.8 – No silent username collisions on workspace graphs

**Do:** Implement decision 5 in the username sanitisation used for workspace graph URIs (`authentication/`, `workspace` service).

**Needs:** CHECKPOINT DEC-5.

**Tests:** two usernames that sanitise to the same value no longer share a graph (rejected or distinct, as decided).

- **BE-13 – Username sanitisation maps distinct accounts onto the same workspace graph** (must-fix, confirmed)
  - Problem: workspace_service maps every character other than letters, digits and "-" to "-" when building the graph URI, while the registry is keyed by the raw username and nothing checks graph ownership. Accounts such as "a.b" and "a_b" get the same DefaultWorkspace graph. Self-registration is disabled in the shipped realm, so collisions come from provisioned usernames (or an external identity provider).
  - Fails when: An administrator provisions two users whose names differ only in punctuation; both see and edit the same workspace.
  - Where: `src/sindit/authentication/workspace_service.py:57`; `src/sindit/authentication/workspace_service.py:61`
  - Fix direction: Use an injective encoding (percent-encoding or a stable user id/hash) for new graph URIs, and refuse to create a workspace whose graph URI is already owned by another username; keep existing URIs valid.

### Phase B2 – Workspace isolation
Needs decision 1. B2.0 checks the design before the larger changes.

#### CHECKPOINT DEC-1 – Isolation design
Answer decision 1.

#### B2.0 – Design check: workspace carried explicitly (spike)

**Do:** Short design note in this plan (Results) plus a minimal change that carries the workspace explicitly through one request path (`GET /kg/node`) and one background observer (MQTT property write), behind the existing API, as decision 1 says. Stops for review before B2.1.

**Needs:** CHECKPOINT DEC-1.

**Tests:** two users in different workspaces reading the same node URI concurrently each get their own graph; an MQTT write lands in the workspace the property belongs to, whatever the last request set.

- **BE-01 – Workspace isolation relies on one process-global graph URI that every request overwrites** (must-fix, confirmed)
  - Problem: get_current_active_user calls set_graph_uri on the single module-level SINDITKGConnector, and every query reads that attribute at execution time. Work that runs after or concurrently with another request (the /kg/stream generator, BackgroundTasks for refresh, MQTT/Influx/S3/AI threads, sync dependencies dispatched to worker threads, the dataspace callback which switches the graph and never restores it) therefore uses whichever workspace was set last.
  - Fails when: User A opens a stream or triggers a connection refresh; user B makes any authenticated request; A's stream, refresh or connector write-back now reads/writes B's graph (or A's values land in B's workspace).
  - Where: `src/sindit/api/authentication_endpoints.py:25`; `src/sindit/knowledge_graph/kg_connector.py:51`; `src/sindit/knowledge_graph/kg_connector.py:63`; `src/sindit/connectors/connector.py:93`; `src/sindit/api/dataspace_endpoints.py:23`; `src/sindit/api/authentication_endpoints.py:30`
  - Fix direction: Make the graph a per-request/per-job value (explicit parameter, per-request connector object or contextvar), and bind background tasks, connector/property/AI threads and dataspace connectors to the graph of the workspace that owns them at creation time. Remove set_graph_uri from the auth dependency.

#### B2 design – How the workspace is carried (B2.0, for CHECKPOINT B2.0)

Decision 1 = (a): the workspace is passed explicitly. What is passed is a **workspace-bound KG connector**: `SINDITKGConnector.for_graph(graph_uri)` (introduced in B1.5 for the dataspace module) returns a connector on the shared KG service that reads and writes that one graph for its whole life. Since B2.0 its `set_graph_uri` raises, so nobody can move a worker holding it to another workspace. It costs no I/O (it shares the KG service and its HTTP session), so it is made per request, not cached.

- **Requests.** `get_request_workspace` (in `api/authentication_endpoints.py`) returns a `RequestWorkspace(user, uri, kg)`: the active user, their current workspace read once from `WorkspaceService` (never from the client, as in B1.5), and `kg = sindit_kg_connector.for_graph(uri)`. `get_current_active_user` depends on it, so FastAPI's per-request cache reads the registry once and both see the same workspace. A migrated route takes `workspace: RequestWorkspace = Depends(get_request_workspace)` and uses `workspace.kg` for every workspace query. Decision 12 (workspace per session, X-06) will later change only how `get_request_workspace` picks the workspace, not how it is carried.
- **Background work.** Every runtime object already gets a `kg_connector` in its constructor: connectors, properties, AI invokers and dataspace connectors. Each gets the bound connector of the workspace it was created for and never reads the shared one; status and value writes (`update_connection_status`, `update_property_value_to_kg`, S3 URLs, AI results) go through it. Work queued by a request gets `workspace.kg` (and the username, for vault lookups, as today) as arguments when it is queued. That covers BackgroundTasks for refresh, `_connection_pool` submits and the `/kg/stream` generator: they never look up the graph later. Setup functions (`setup_connectors`, `setup_ai_inference`, `setup_dataspace`) take `kg_connector` as a parameter. B2.0 adds it as an optional parameter to `update_property_node`, `create_property`, `update_connection_node`, `create_connector`, `initialize_connections_and_properties`, `refresh_connection` and `refresh_property` (every request caller passes it), Every connector `create_connector` builds is bound to its node's graph for its whole life; for callers that pass no connector yet, that is the shared connector's graph at creation, which they just read the node from. A failed start sets only the stored connection's `isConnected`, through the KG connector of the runtime that tried to connect (`_mark_start_failed`). It uses `SINDITKGConnector.set_connection_status`: one SPARQL update that replaces every stored value and writes nothing if the connection is not stored in that graph. It never writes the requesting node, since the runtime reused for a URI can belong to another workspace until B2.2, and a shared connector may have moved by the time a queued start fails. It becomes required by the end of B2.1b. A workspace switch changes only the user's current workspace for later requests. Workers already running keep writing to the workspace they belong to (before, they followed the switch).
- **Runtime registries (B2.2).** Keyed by `(kg_connector.get_graph_uri(), node URI)`, the graph taken from the object's own bound connector, so there is no second copy of the workspace to keep in sync. A property attaches only to a connection of its own workspace. Until B2.2, the B2.0 property is bound to its workspace, but the connection it attaches to is still looked up by URI only (BE-12).
- **What replaces `set_graph_uri`.** Nothing global. The shared `sindit_kg_connector` stays as the root: it holds the KG service, makes bound connectors (`for_graph`) and runs the queries that do not depend on a workspace: units (`find_unit`, `find_unit_by_uri`, `get_all_units`), node and relationship types, and the named-graph list. These queries are the metamodel/ontology data and stay global. At the end of B2.1b the root stops having a workspace. `set_graph_uri` is removed from `get_request_workspace` and `POST /ws/switch`. A workspace query on the root raises an error instead of reading `DefaultGraph`, so a missed call site fails loudly in tests rather than writing to a shared graph. The vault and workspace registry are per user already; they are not affected.
- **Migration order.** B2.0 (this step): `RequestWorkspace` and `GET /kg/node`. The routes that build runtime connectors or properties pass `workspace.kg` to them: `POST /kg/connection`, `/kg/streaming_property`, `/kg/asset_property`, `/kg/database_property`, `/kg/timeseries_property`, `/kg/file`, `/kg/s3_object`, `/kg/property_collection` and the three refresh routes (`/connections/refresh`, `/connection/refresh`, `/property/refresh`). The connectors and properties those routes newly build, MQTT included, write to the requesting workspace. A runtime that a refresh with `replace=false` reuses (found by URI only) keeps the workspace it was built for, also for a failed retry, until B2.2 scopes the registry lookup (the review of !19 showed that binding only some of them lets a connection started for one route be built from another workspace's graph). Every login still selects the shared graph (one legacy line in `get_request_workspace`), so routes and workers not migrated yet behave exactly as before. B2.1a: every route takes `RequestWorkspace` and passes `workspace.kg` to everything it calls or queues; that includes the dataspace routes, whose `_load_dataspaces` then stops reading the registry a second time. Two routes keep their own rule. `POST /ws/switch` loads the dataspaces of the **new** workspace it creates or selects, through `for_graph(<new workspace>)`, not the request's `workspace.kg`, which is the workspace before the switch. The callback `GET /dataspace/node` keeps its callback-key authentication (no user token). It reads through the dataspace connector's own bound `kg_connector`, as since B1.5. B2.1b: the setup modules and workers use only the connector they were given (also on error paths such as `update_connection_node` saving `isConnected`), the parameters become required, and then the legacy line goes and the root becomes strict. B2.2 then keys the registries; B2.3a and B2.4 rely on bound dataspace connectors (done in B1.5).
- **Decided at this checkpoint (decision 26).** The list's B2.1a said it removes `set_graph_uri` from the login dependency. Removing it before B2.1b would send background writes that are not migrated yet to `DefaultGraph` until B2.1b is merged. The owner chose (A) on 2026-12-07: the legacy line stays until the end of B2.1b and is removed there. The alternative, B2.1a also converting the setup modules' internal calls (possibly split into a-1/a-2), was not taken.

Alternatives rejected:
1. *A `graph_uri` argument on every `SINDITKGConnector` method* (23 public methods, called from about 20 modules). It carries the same information as a bound connector, but every call site can forget it or pass the wrong one, and a default (shared graph) would keep the bug silently. The workers already hold a connector object, so binding the graph to that object changes construction sites only.
2. *A contextvar set per request.* It reaches asyncio tasks and FastAPI's thread pool, but not `threading.Thread`, `ThreadPoolExecutor.submit` (`_connection_pool`), paho's network thread, the S3 poller or the AI invoker threads, which are the background half of BE-01. It is also implicit, while decision 1 chose explicit passing.
3. *A long-lived registry with one connector per workspace* (decision 1 (b)). It adds lifecycle (creation, eviction, renamed workspaces) for nothing, since a bound connector is free to make.
4. *A lock around the global* (decision 1 (c)). It serialises every request and leaves background threads reading the wrong graph.
5. *A middleware that sets the graph per request.* This is the same shared attribute, so it has the same race.

#### CHECKPOINT B2.0 – Review the isolation design
Check the B2.0 note and spike before the rest of phase B2 is built on it.

#### B2.1a – Explicit workspace on every request path

**Do:** Remove `set_graph_uri` from the endpoints; every KG connector call on the request path gets the caller's workspace graph. The legacy line in `get_request_workspace` stays until the end of B2.1b (decision 26).

**Tests:** concurrency test over the main KG endpoints: no request reads or writes another workspace.

- **BE-01 – Workspace isolation relies on one process-global graph URI that every request overwrites** (must-fix, confirmed)
  - Problem: get_current_active_user calls set_graph_uri on the single module-level SINDITKGConnector, and every query reads that attribute at execution time. Work that runs after or concurrently with another request (the /kg/stream generator, BackgroundTasks for refresh, MQTT/Influx/S3/AI threads, sync dependencies dispatched to worker threads, the dataspace callback which switches the graph and never restores it) therefore uses whichever workspace was set last.
  - Fails when: User A opens a stream or triggers a connection refresh; user B makes any authenticated request; A's stream, refresh or connector write-back now reads/writes B's graph (or A's values land in B's workspace).
  - Where: `src/sindit/api/authentication_endpoints.py:25`; `src/sindit/knowledge_graph/kg_connector.py:51`; `src/sindit/knowledge_graph/kg_connector.py:63`; `src/sindit/connectors/connector.py:93`; `src/sindit/api/dataspace_endpoints.py:23`; `src/sindit/api/authentication_endpoints.py:30`
  - Fix direction: Make the graph a per-request/per-job value (explicit parameter, per-request connector object or contextvar), and bind background tasks, connector/property/AI threads and dataspace connectors to the graph of the workspace that owns them at creation time. Remove set_graph_uri from the auth dependency.

#### B2.1b – Background workers carry their workspace

**Do:** Observers, connector threads, AI invokers and the dataspace callback write to the workspace they were created for; `kg_connector` becomes required; then remove the legacy `set_graph_uri` line from `get_request_workspace` and make the root connector strict (decision 26).

**Tests:** each background writer type writes to its own workspace while another user switches workspace.

- **BE-01 – Workspace isolation relies on one process-global graph URI that every request overwrites** (must-fix, confirmed)
  - Problem: get_current_active_user calls set_graph_uri on the single module-level SINDITKGConnector, and every query reads that attribute at execution time. Work that runs after or concurrently with another request (the /kg/stream generator, BackgroundTasks for refresh, MQTT/Influx/S3/AI threads, sync dependencies dispatched to worker threads, the dataspace callback which switches the graph and never restores it) therefore uses whichever workspace was set last.
  - Fails when: User A opens a stream or triggers a connection refresh; user B makes any authenticated request; A's stream, refresh or connector write-back now reads/writes B's graph (or A's values land in B's workspace).
  - Where: `src/sindit/api/authentication_endpoints.py:25`; `src/sindit/knowledge_graph/kg_connector.py:51`; `src/sindit/knowledge_graph/kg_connector.py:63`; `src/sindit/connectors/connector.py:93`; `src/sindit/api/dataspace_endpoints.py:23`; `src/sindit/api/authentication_endpoints.py:30`
  - Fix direction: Make the graph a per-request/per-job value (explicit parameter, per-request connector object or contextvar), and bind background tasks, connector/property/AI threads and dataspace connectors to the graph of the workspace that owns them at creation time. Remove set_graph_uri from the auth dependency.

#### B2.2 – Runtime registries keyed by workspace and URI

**Do:** Key connector, property and AI-invoker registries by (workspace, URI); stop invokers when their deployment or property is deleted or the endpoint cleared; a newer start replaces an older one.

Also: failed-replacement teardown/recovery for connections and AI invokers (!10 findings 8–10, 12–16)

**Tests:** the same node URI in two workspaces gets two independent connectors; deleting an AI property stops its invoker; a second start with new settings wins.

- **BE-12 – Connector, property and AI-invoker runtime registries are keyed by node URI only** (must-fix, confirmed)
  - Problem: connections/properties (setup_connectors) and ai_model_invokers/ai_inference_properties (setup_ai_inference) are process-wide dicts keyed by bare URI. Save/delete/invoke handlers look them up without a workspace, so update_connection_node stops the existing entry for that IRI and moves its observers to the new connector, and invoke/update act on whichever entry exists.
  - Fails when: User A posts a connection with the URI of B's MQTT connection pointing at A's broker; B's properties are moved to A's connector and B's values now come from A (or B's connector is stopped by A's delete).
  - Where: `src/sindit/api/kg_endpoints.py:251`; `src/sindit/api/ai_inference_endpoints.py:114`; `src/sindit/api/kg_endpoints.py:253`; `src/sindit/ai_inference/setup_ai_inference.py:44`; `src/sindit/connectors/setup_connectors.py:28`
  - Fix direction: Key all runtime registries by (workspace graph, node URI) and pass the owning workspace from the request; keep the workspace on each runtime object so background writes go to its graph.
- **BE-39 – AI invokers keep running after the deployment/property is deleted or its endpoint is cleared** (should-fix, confirmed)
  - Problem: Generic node deletion never calls the AI removal helpers, and update_deployment_invoker/update_inference_property_node return early on an empty endpointUrl before stopping/detaching the old invoker.
  - Fails when: A user deletes an inference property; its invoker keeps calling the model every 60 s and writing results.
  - Where: `src/sindit/ai_inference/setup_ai_inference.py:216`; `src/sindit/ai_inference/setup_ai_inference.py:106`
  - Fix direction: Call the AI removal helpers from DELETE /kg/node for AI classes and stop/detach the old invoker before validating the new configuration.
- **BE-42 – Connector start de-duplication by URI drops the newer request** (should-fix, confirmed)
  - Problem: update_connection_node installs the replacement before _start_connector_async checks _running_connection_tasks; if an earlier start for the same URI is pending, the new object is never started and the old task restarts the stale object.
  - Fails when: A user saves a connection twice quickly; the second configuration is shown but never connected.
  - Where: `src/sindit/connectors/setup_connectors.py:364`; `src/sindit/connectors/setup_connectors.py:327`
  - Fix direction: Key pending tasks by connector object/generation, or let the pending task always start the current registry entry.

#### B2.3a – Unpublish only through the caller's own dataspaces

**Do:** Node deletion unpublishes the URI only via the dataspaces of the caller's workspace.

**Tests:** deleting a node in workspace A leaves workspace B's published asset with the same URI alone.

- **BE-14 – Deleting a KG node unpublishes that URI through every workspace's dataspace connectors** (must-fix, confirmed)
  - Problem: DELETE /kg/node calls unpublish_node_from_all_active_dataspaces(node_uri), which loops over every registered connector of every user and removes the EDC asset derived from that URI.
  - Fails when: User A creates and deletes a node with the URI of an asset B has published; B's offer disappears from B's EDC.
  - Where: `src/sindit/api/kg_endpoints.py:173`; `src/sindit/api/kg_endpoints.py:169`; `src/sindit/api/kg_endpoints.py:179`; `src/sindit/dataspace/setup_dataspace.py:229`
  - Fix direction: Unpublish only through the connectors of the caller's workspace, and only for dataspaces whose dataspaceAssets contain the node.

#### CHECKPOINT DEC-4 – EDC id scheme and migration
Answer decision 4 (stored format; needs a migration of existing offers).

#### B2.3b – EDC ids include the dataspace

**Do:** Implement decision 4 in `dataspace/` id generation, with the migration it names.

**Needs:** CHECKPOINT DEC-4.

**Tests:** two workspaces publishing the same node URI to one EDC create distinct assets and contracts; migration maps existing ids.

- **BE-15 – EDC asset and contract ids depend only on the node URI, so offers collide across workspaces sharing an EDC** (must-fix, confirmed)
  - Problem: sindit_uri_to_edc_asset_id hashes only the node URI and the contract-definition id derives from it; create_asset turns a 409 into an update. Two workspaces publishing the same URI to the same EDC overwrite each other's data address and callback key.
  - Fails when: B publishes asset X; A publishes a node with the same URI to the same EDC; the EDC entry now points to A's callback, and partners consuming X get A's data. Deleting either removes both.
  - Where: `src/sindit/api/dataspace_endpoints.py:269`; `src/sindit/dataspace/edc_mapping.py:41`; `src/sindit/dataspace/edc_mapping.py:118`
  - Fix direction: Derive ids from (dataspace/workspace, node URI) and refuse to update an existing asset whose ownership query parameters belong to another workspace. Changing the id scheme is a stored-format change: plan a migration of existing offers.

#### B2.4 – Load dataspace connectors at startup

**Do:** Load all active dataspace connectors when the backend starts, so the callback works before any user calls a dataspace endpoint.

**Tests:** after a fresh start, a callback for an active dataspace is served without any prior user request.

- **BE-21 – Dataspace connectors are only loaded when the owner calls a dataspace endpoint, so callbacks fail after every restart** (must-fix, confirmed)
  - Problem: No startup hook loads DataspaceManagement nodes; connectors are created lazily by the authenticated _load_dataspaces dependency or a workspace switch, and the callback looks only at the in-memory registry. A failed initial load is cached as initialised and never retried.
  - Fails when: The backend is redeployed; a partner pulls a contracted asset and gets 404 until the owner logs in.
  - Where: `src/sindit/dataspace/setup_dataspace.py:190`; `src/sindit/api/dataspace_endpoints.py:371`
  - Fix direction: Restore all active dataspace connectors for all workspaces at startup (each bound to its own graph), retry failed loads, and keep lazy loading only as a fallback.

#### B2.5 – Refresh status per user and workspace

**Do:** Replace the process-wide refresh flag with per-(user, workspace) state; refresh endpoints return 404 for unknown URIs; document the status endpoint for the frontend.

**Not in this step:** Frontend polling (frontend F4.4).

**Tests:** one user's refresh does not return 409 to another; unknown URI returns 404.

- **BE-57 – One process-wide refresh flag makes any user's refresh return 409 to all other users** (should-fix, confirmed)
  - Problem: All three refresh handlers share one flag without user/workspace key.
  - Fails when: User A refreshes connections; user B's refresh fails with 409 (shown as a generic error).
  - Where: `src/sindit/api/connection_endpoints.py:13`
  - Fix direction: Track refresh state per workspace and expose it via the status endpoint.
- **X-05 – Connection refresh/test is asynchronous but the frontend waits a fixed delay; unknown URIs return 200** (should-fix, confirmed)
  - Problem: The refresh endpoints only queue BackgroundTasks (single-item routes document 404 but look up the node after returning 200); the connections page and modals sleep 1-1.5 s, reload and report success, ignore /connections/refresh/status and show 409 as a generic failure.
  - Fails when: A user tests a connection with a wrong host; after 1.5 s the page says it was refreshed while the background task fails.
  - Where: `src/sindit/api/connection_endpoints.py:141`; `src/sindit/api/connection_endpoints.py:182`; `src/routes/connections/+page.svelte:37`; `src/routes/connections/+page.svelte:83`; `src/routes/connections/+page.svelte:41`
  - Fix direction: Validate the target synchronously (404), return a job/status the frontend polls until done, and show 409 as "refresh already running".

#### B2.6 – No blocking calls on the event loop; GraphDB timeouts

**Do:** Run blocking GraphDB, Keycloak, EDC and model HTTP calls in a thread pool (or make the endpoints sync); add a configurable timeout to all GraphDB queries and updates.

**Tests:** a slow (mocked) GraphDB call does not block a concurrent health request; a GraphDB call past the timeout raises a clear error.

- **BE-24 – Async endpoints run blocking GraphDB, Keycloak, EDC and model HTTP calls on the event loop** (should-fix, confirmed)
  - Problem: Most handlers are async def but call synchronous requests-based code directly (get_current_user/verify_token and /token in Keycloak mode, KG list/stream, AI invoke, dataspace publish/sync/catalog, thread joins); some network I/O happens under the global dataspace registry lock. Depth/limit on list endpoints are unbounded.
  - Fails when: A user invokes inference against a slow model endpoint; all other users' requests wait until it returns.
  - Where: `src/sindit/api/authentication_endpoints.py:21`; `src/sindit/knowledge_graph/kg_connector.py:169`; `src/sindit/api/kg_endpoints.py:145`; `src/sindit/api/ai_inference_endpoints.py:114`; `src/sindit/api/ai_inference_endpoints.py:124`; `src/sindit/api/dataspace_endpoints.py:212`
  - Fix direction: Declare handlers that do blocking I/O as plain def (thread pool) or wrap calls in run_in_threadpool; move network I/O out of the registry lock; cap depth and limit.
- **BE-25 – GraphDB queries and updates are sent without a timeout** (should-fix, confirmed)
  - Problem: GraphDBPersistenceService.graph_query/graph_update call ClientAPI.post without a timeout and ClientAPI passes none to requests; only the startup health GET has one.
  - Fails when: GraphDB stops responding mid-query; the worker and background threads block forever.
  - Where: `src/sindit/util/client_api.py:209`; `src/sindit/common/semantic_knowledge_graph/GraphDBPersistenceService.py:104`
  - Fix direction: Give ClientAPI a default connect/read timeout and let GraphDB calls pass explicit values; surface timeouts as 503/504.

### Phase B3 – Broken features and data integrity

#### B3.1a – Re-saving an S3 property never deletes the object

**Do:** S3 property save, refresh with `replace=true` and delete never remove the stored object unless the user explicitly asks to delete the file; `__del__` no longer unregisters a replacement from the upload poller.

**Tests:** re-saving and refreshing keep the object (S3 client mocked); replacing a property keeps the new one registered.

Also: !10 finding 17 (refresh with replace=True after a connection change detaches and cleans up an S3 property through the old connection); B3.1a runs next after B1.6a (owner, 2026-12-04)

- **BE-17 – Re-saving, refreshing or deleting an S3 property deletes the S3 object it points to** (must-fix, confirmed)
  - Problem: _update_property_sync detaches the old property whenever replace=True; Connector.detach calls property.cleanup() with the default delete_s3_object=True, so S3Property deletes bucket/key. POST /kg/property/s3 on an existing property, a refresh with replacement and DELETE /kg/node all reach it.
  - Fails when: A user edits the description of an S3 property (or presses Refresh); the referenced object is deleted from the bucket while the KG still references it.
  - Where: `src/sindit/api/kg_endpoints.py:426`; `src/sindit/connectors/property_s3.py:137`; `src/sindit/connectors/setup_connectors.py:77`; `src/sindit/api/kg_endpoints.py:171`
  - Fix direction: Detach without deleting by default; delete the object only on an explicit, user-confirmed delete if that behaviour is wanted (maintainer choice for DELETE /kg/node).
- **BE-46 – S3Property.__del__ can unregister its replacement from the upload poller** (should-fix, confirmed)
  - Problem: S3UploadPoller.unregister removes by URI; the old property, still referenced locally during replacement, unregisters the new instance when it is collected.
  - Fails when: A user re-saves an S3 property; the new property never notices the uploaded file.
  - Where: `src/sindit/connectors/property_s3.py:160`
  - Fix direction: Remove __del__ cleanup or unregister only if the registered instance is self.

#### B3.1b – S3 connector robustness

**Do:** No MinIO default credentials when the vault lookup fails; `start()` clears the stop event; key existence uses a targeted lookup instead of the first 1000 objects; honour the `secure` setting.

**Tests:** vault failure raises instead of using defaults; restart keeps the URL refresh thread alive; key check finds object 1001; secure=true uses TLS on any port.

- **BE-38 – S3 connector falls back to MinIO default root credentials when the vault lookup fails** (should-fix, confirmed)
  - Problem: A missing file-vault entry returns None and resolver errors are swallowed; the S3 constructor substitutes the development default access/secret keys.
  - Fails when: A user mistypes the secret path; the connector logs in to a MinIO that still has default credentials.
  - Where: `src/sindit/connectors/setup_connectors.py:237`
  - Fix direction: Fail the connection with a clear status when a configured secret cannot be resolved; remove credential defaults.
- **BE-43 – S3Connector.start() never clears its stop event, so the URL refresh thread exits after a restart** (should-fix, partly)
  - Problem: stop() sets _stop_event; start() does not clear it (unlike InfluxDB/PostgreSQL/AI invoker), so the poller exits immediately on restart.
  - Fails when: A refresh restarts an S3 connector; presigned URLs stop being refreshed.
  - Where: `src/sindit/connectors/connector_s3.py:122`; `src/sindit/connectors/connector_s3.py:145`
  - Fix direction: Clear the event in start() and add a stop/start test.
- **BE-44 – S3 _key_exists checks only the first 1000 objects of the bucket** (should-fix, confirmed)
  - Problem: list_objects_v2 is called once without Prefix or pagination; any exception also returns False.
  - Fails when: In a large bucket the property keeps asking for an upload and a user overwrites the existing object.
  - Where: `src/sindit/connectors/property_s3.py:184`; `src/sindit/connectors/property_s3.py:191`
  - Fix direction: Use head_object for the exact key (distinguishing 404 from other errors).
- **BE-45 – S3 "secure" setting is ignored; TLS only for port 443 or an explicit https:// host** (should-fix, confirmed)
  - Problem: S3ConnectorBuilder parses configuration.secure but S3Connector.__init__ overwrites it with port==443 or an https prefix.
  - Fails when: A MinIO on port 9443 with TLS cannot be connected; one that accepts both gets plain HTTP.
  - Where: `src/sindit/connectors/connector_s3.py:57`
  - Fix direction: Honour the configured secure flag and only infer it when unset.

#### B3.2 – MQTT values, wildcards and failures

**Do:** Store numeric payloads; route wildcard-subscription messages to their properties; an exception in a callback is logged and the loop continues; a refused connection is reported as not connected.

**Tests:** numeric payload updates the property value; wildcard subscription updates matching properties; a raising callback does not stop the loop; CONNACK refusal sets isConnected False.

- **BE-19 – Numeric MQTT payloads are never written to the knowledge graph** (must-fix, confirmed)
  - Problem: The MQTT connector converts numeric payloads to float; MQTTProperty.update_value only sets self.value in that branch, and the only KG write is inside the JSON-extraction branch. The stream emits only when the stored timestamp changes.
  - Fails when: A sensor publishes "21.5" to a subscribed topic; the property value and timestamp in the KG never change and the canvas shows no live data.
  - Where: `src/sindit/connectors/property_mqtt.py:40`
  - Fix direction: Persist the value (and timestamp) for numeric payloads through the same update path as JSON values; add a test for numeric, string and JSON payloads.
- **BE-47 – MQTT wildcard subscriptions receive messages but never update their properties** (should-fix, confirmed)
  - Problem: Messages are stored by concrete topic and the property looks up an exact key equal to its filter.
  - Fails when: A property subscribes to "sensors/+/temp"; it never gets a value.
  - Where: `src/sindit/connectors/property_mqtt.py:31`
  - Fix direction: Match stored topics against the filter with paho's topic_matches_sub (and define which match wins).
- **BE-54 – An exception in an MQTT callback ends loop_forever and the connector stops silently** (should-fix, confirmed)
  - Problem: A strict UTF-8 decode error escapes the callback before notify's own handling; paho's loop thread exits and nothing restarts it.
  - Fails when: A device publishes a binary payload; the connection stops updating.
  - Where: `src/sindit/connectors/connector_mqtt.py:134`
  - Fix direction: Catch all exceptions in _on_message, decode with errors handling, and supervise the loop thread.
- **BE-55 – MQTT _on_connect marks the connection connected even when the broker refused it** (should-fix, confirmed)
  - Problem: The v2 callback receives a failure reason code, logs it and still persists isConnected=True and subscribes.
  - Fails when: Wrong MQTT password; the UI shows the connection as connected with no data.
  - Where: `src/sindit/connectors/connector_mqtt.py:95`
  - Fix direction: Check reason_code.is_failure and persist a disconnected/error status.

#### B3.3 – Node updates refresh running observers

**Do:** `POST /kg/node` restarts or reconfigures the running connector/property when connection or property settings change (after B1.1 and B2.2).

**Needs:** B1.1, B2.2.

**Tests:** changing an MQTT topic takes effect without restart; changing an S3 bucket takes effect.

- **BE-18 – POST /kg/node updates live properties and connections in the graph but never refreshes the running observers** (must-fix, confirmed)
  - Problem: The generic update handler calls only update_node; it never calls update_property_node/update_connection_node. MQTTProperty and other observers copy topic, path, bucket etc. at construction, so they keep using the old configuration.
  - Fails when: A user changes a property's MQTT topic in the edit panel; the stored node shows the new topic but values keep coming from the old one.
  - Where: `src/sindit/api/kg_endpoints.py:471`; `src/sindit/api/kg_endpoints.py:511`; `src/sindit/api/kg_endpoints.py:509`
  - Fix direction: After a successful update of a property/connection class, schedule the same runtime reconciliation the typed create endpoints use (with the workspace from BE-01/BE-12). Fix BE-02 first, because this makes streamingPath edits live.

#### B3.4a – Dataspace delete cleanup and publish results

**Do:** DELETE /dataspace/management uses the registry key it was stored under; publish validates URIs before storing and reports per-asset failures.

**Tests:** delete runs EDC cleanup; publish with an invalid URI stores nothing and reports the failure.

**Also:** re-enable delete's EDC cleanup only after B2.3b; !9 finding 9 (B1.5 removed the cleanup that never ran: with node-URI asset ids it could delete another workspace's offer for the same URI).

- **BE-20 – DELETE /dataspace/management looks up the connector with the bare URI, so EDC cleanup never runs** (must-fix, confirmed)
  - Problem: The registry key is "<workspace>::<uri>" but the delete handler calls dataspace_connectors.get(node_uri), which always misses, so the unpublish loop is skipped; removal then uses the caller's current workspace rather than the stored binding. Test has the same lookup but recovers via the helper.
  - Fails when: A user deletes a dataspace with published assets; the KG node is gone but the assets and contract definitions remain in the EDC catalog.
  - Where: `src/sindit/api/dataspace_endpoints.py:159`; `src/sindit/api/dataspace_endpoints.py:155`; `src/sindit/api/dataspace_endpoints.py:157`
  - Fix direction: Look up via the registry helper with the stored workspace binding, unpublish all dataspaceAssets before removal, and remove the connector by its real key.
- **BE-63 – Dataspace publish stores unvalidated URIs first and can report success for a failed publish** (should-fix, confirmed)
  - Problem: publish saves dataspaceAssets before resolving the nodes; an unknown URI raises after the save (500), and on the reused-connector path load failures are not detected, so URIs are reported as published.
  - Fails when: A user publishes a mistyped URI; the KG now lists it as published and the response claims success.
  - Where: `src/sindit/api/dataspace_endpoints.py:233`; `src/sindit/api/dataspace_endpoints.py:244`
  - Fix direction: Resolve and validate all nodes first, publish, then persist only what succeeded and return per-URI results.

#### CHECKPOINT EDC – Confirm EDC behaviour
Against the deployed MVD build: does an unpaginated asset query return only the first page (BE-64)? Does unpublish delete consumers' agreements (BE-73, decision 11)? Can consumers override `node_uri`/`depth` through query passthrough (BE-05)?

#### B3.4b – EDC asset listing reads all pages

**Do:** Page through `list_assets` in `dataspace/edc_client.py` (only if CHECKPOINT EDC confirmed the limit).

**Needs:** CHECKPOINT EDC.

**Tests:** listing across two mocked pages returns all assets.

- **BE-64 – EDC list_assets reads only the first page, so sync and catalog may miss assets** (should-fix, to-confirm)
  - Problem: edc_client.list_assets makes one query without limit or pagination; sync and catalog filter only the returned records.
  - Fails when: A dataspace with many assets: sync never sees later assets and the catalog is incomplete.
  - Where: `src/sindit/dataspace/edc_client.py:158`
  - Fix direction: Page through the management API with explicit offset/limit until exhausted.

#### B3.5 – AI classes in search and stream

**Do:** Add the AI deployment and inference classes to the advanced-search response model; allow inference properties in `/kg/stream` as documented (or correct the documentation).

**Tests:** advanced search matching an AI node returns 200; /kg/stream accepts an inference property.

- **BE-22 – Advanced-search response model omits AI deployment/inference classes, so matching searches return 500** (must-fix, confirmed)
  - Problem: find_node_by_attribute hydrates via NodeURIClassMapping, which includes AIModelDeployment and AIInferenceProperty, but the /kg/advanced_search response_model union does not list them; FastAPI re-validation then fails for the whole response.
  - Fails when: An API client searches by label or endpointUrl and one result is an AI deployment; the request returns 500.
  - Where: `src/sindit/api/kg_endpoints.py:611`
  - Fix direction: Add the AI classes to the response union (ideally build all node unions from one shared definition) and add a test that every mapped class serialises through each list/search endpoint.
- **BE-61 – Inference properties are documented as streamable via /kg/stream but are rejected** (should-fix, confirmed)
  - Problem: AIInferenceProperty subclasses AbstractAssetProperty, not StreamingProperty, so the stream precheck rejects it.
  - Fails when: A client follows the docstring and gets an error for an inference property.
  - Where: `src/sindit/api/kg_endpoints.py:586`
  - Fix direction: Allow AIInferenceProperty in the stream precheck or correct the documentation.

#### CHECKPOINT DEC-3 – Create semantics
Answer decision 3 (interface change used by the frontend).

#### B3.6 – Create endpoints reject an existing URI

**Do:** Implement decision 3 for node, connection and dataspace creation; document the response for the frontend.

**Needs:** CHECKPOINT DEC-3.

**Not in this step:** Frontend handling (frontend F2.3).

**Tests:** creating an existing URI returns 409 and changes nothing; update with overwrite still works.

- **X-01 – Create forms derive the URI from the name and silently overwrite an existing node, connection or dataspace** (must-fix, confirmed)
  - Problem: The canvas create form and the create-connection/create-dataspace modals build the URI from slugify(label) under the workspace prefix and never check for an existing node; the backend create endpoints are upserts (save_node deletes all triples of the subject before inserting).
  - Fails when: A user creates an asset named like an existing one; the existing asset is replaced by a new one with empty assetProperties and a success toast is shown.
  - Where: `src/routes/canvas/RightPanel.svelte:182`; `src/routes/canvas/RightPanel.svelte:414`; `src/lib/modals/create-new-connection.svelte:47`; `src/lib/modals/create-new-connection.svelte:127`
  - Fix direction: Make backend create endpoints create-only (409 when the URI exists, explicit replace flag otherwise) and in the frontend add a unique suffix or ask the user on collision.

#### B3.7a – Database properties from the canvas work

**Do:** The PostgreSQL property builder accepts the query-based payload the frontend sends (no `propertyIdentifiers` required); the InfluxDB builder handles partial selectors; background creation failures are logged at ERROR.

**Tests:** a PostgreSQL property with only a query is created and polled (driver mocked); InfluxDB with two of four selectors builds; a failing build logs at ERROR.

- **X-02 – PostgreSQL DatabaseProperty created from the canvas crashes: backend needs propertyIdentifiers, frontend sends only a query** (must-fix, confirmed)
  - Problem: The canvas sends a query and no propertyIdentifiers; the backend model defaults propertyIdentifiers to None, the save returns success, and the PostgreSQL builder tests membership on None in the background worker (error logged at DEBUG); the query field is ignored.
  - Fails when: A user creates a database property with a SQL query; it appears saved but never produces values.
  - Where: `src/sindit/connectors/property_postgresql.py:96`
  - Fix direction: Agree on one contract: either support the query field in the builder (with BE-37 parameterisation rules) or have the form send table/field/conditions identifiers; validate required fields synchronously and return 422.
- **BE-48 – InfluxDB property builder raises UnboundLocalError unless all four selector keys are present** (should-fix, confirmed)
  - Problem: InfluxDBPropertyBuilder.build assigns measurement/field/org/bucket only when present but passes all four.
  - Fails when: A user omits org in the identifiers JSON; the property is saved but never created.
  - Where: `src/sindit/connectors/property_influxdb.py:131`; `src/sindit/connectors/property_influxdb.py:135`
  - Fix direction: Initialise optional selectors to None, validate required keys at the API with 422.
- **BE-49 – Background property-creation failures are logged only at DEBUG** (should-fix, partly)
  - Problem: Typed property saves return before the worker runs, and exceptions escaping the worker are logged at DEBUG.
  - Fails when: A property cannot be built; the API answered 200 and nothing is visible in INFO logs.
  - Where: `src/sindit/connectors/setup_connectors.py:133`
  - Fix direction: Log at ERROR and record a status on the node so the UI can show it; validate synchronously where possible.

#### B3.7b – Parameterised SQL and Flux selectors

**Do:** Build PostgreSQL and InfluxDB queries with parameters/quoted identifiers instead of string concatenation.

**Tests:** selector values with quotes cannot change the query structure.

- **BE-37 – PostgreSQL and InfluxDB property selectors are concatenated into SQL/Flux queries** (should-fix, confirmed)
  - Problem: property_postgresql builds SELECTs with f-strings from table, field and conditions and executes them with autocommit; connector_influxdb interpolates bucket, measurement, field, tag keys and values into Flux.
  - Fails when: A tag value containing a quote breaks every poll, or a conditions string runs an extra statement against the connected database.
  - Where: `src/sindit/connectors/property_postgresql.py:37`; `src/sindit/connectors/property_postgresql.py:42`; `src/sindit/connectors/connector_influxdb.py:221`
  - Fix direction: Use psycopg sql.Identifier/Literal composition and bound parameters; escape Flux string literals and validate identifiers.

#### B3.7c – PostgreSQL and InfluxDB polling lifecycle

**Do:** Poll incrementally and pick the newest row; reconnect after a dropped connection and report it; sleep on the stop event; `stop()` works when never started.

**Tests:** newest row is used; a dropped connection is retried and isConnected reflects it; stop() returns promptly; stop() before start() does not raise.

- **BE-50 – PostgreSQL property polls the whole table every cycle and uses an arbitrary (usually oldest) row** (should-fix, partly)
  - Problem: An unordered, unbounded SELECT with fetchall runs every 30 s under the observer lock and keeps row zero.
  - Fails when: A time-series table grows; the property shows the oldest row and polling gets slower.
  - Where: `src/sindit/connectors/property_postgresql.py:42`
  - Fix direction: Require an ordering column (or query) and LIMIT 1; fetch one row.
- **BE-51 – PostgreSQL connector never reconnects and keeps isConnected=True after the connection drops** (should-fix, confirmed)
  - Problem: start opens one connection without a connect timeout; the poll loop reuses it without checking state or reconnecting and does not update status on failure.
  - Fails when: The database restarts; the property stops updating while the connection shows as connected.
  - Where: `src/sindit/connectors/connector_postgresql.py:58`
  - Fix direction: Check/reconnect with backoff in the poll loop, set connect_timeout, and persist the disconnected status.
- **BE-52 – InfluxDB and PostgreSQL poll threads sleep without the stop event, so stop() blocks up to the interval** (should-fix, confirmed)
  - Problem: InfluxDB uses time.sleep(update_interval); PostgreSQL waits on a fresh Event; joins have no deadline.
  - Fails when: A user deletes a connection; the request waits up to 30 s.
  - Where: `src/sindit/connectors/connector_influxdb.py:336`; `src/sindit/connectors/connector_influxdb.py:337`
  - Fix direction: Wait on self._stop_event.wait(interval) and join with a timeout.
- **BE-53 – InfluxDB/S3 stop() raises if the connector never started, leaving a stale runtime entry** (should-fix, confirmed)
  - Problem: InfluxDB closes a None client unconditionally; S3 reads self.client that was never assigned.
  - Fails when: A connection with a missing token is deleted; the delete errors and the registry keeps the entry.
  - Where: `src/sindit/connectors/connector_influxdb.py:94`
  - Fix direction: Guard stop() against unstarted clients and always remove the registry entry.

#### B3.8 – No lost updates from background writers

**Do:** Background value/status writes update only their own triples instead of saving whole nodes; PATCH deletes old nested values before inserting and computes deletions inside the update.

**Tests:** a user edit between a background read and write survives; PATCH of a nested reference leaves one value.

Also: review finding #13 on !6, class-guarded deletes in update_node.

- **BE-23 – Background value/status writes save whole nodes and overwrite concurrent edits (lost update)** (should-fix, confirmed)
  - Problem: Connector/property/AI/dataspace background writers load a node, change one or two fields and call save_node, which deletes all triples of the subject and inserts the snapshot; failed-start closures save the original request object. Publish similarly rewrites dataspaceAssets while status persistence rewrites the same node, so a just-published node can be dropped and later removed by sync.
  - Fails when: A user renames a property while an MQTT update is between load and save; the rename is reverted. A status save racing a publish drops the new asset from dataspaceAssets.
  - Where: `src/sindit/knowledge_graph/kg_connector.py:788`; `src/sindit/connectors/connector.py:133`; `src/sindit/connectors/connector.py:161`; `src/sindit/api/dataspace_endpoints.py:227`
  - Fix direction: Use targeted SPARQL updates for value/timestamp/status/dataspaceAssets fields instead of full-node saves, or add optimistic versioning to save_node.
- **BE-35 – PATCH (update_node) inserts nested reference triples without deleting their old values** (should-fix, partly)
  - Problem: update_node copies every nested-subject triple (including rdf:type and label) into the insert graph but builds deletions only for the root, so a nested {uri,label} adds a second label or a conflicting type to a separately managed node. The full-replace behaviour of save_node for embedded nodes is documented and intended.
  - Fails when: An API client patches assetProperties with embedded objects; the referenced property now has two labels and two types and fails to hydrate.
  - Where: `src/sindit/knowledge_graph/kg_connector.py:794`
  - Fix direction: Treat nested objects in PATCH as references only (insert the link, not their triples), or reject embedded objects in PATCH.
- **BE-36 – PATCH computes deletions from a stale read, leaving duplicate scalar values when a write races** (should-fix, partly)
  - Problem: update_node reads g_old and sends ground DELETE DATA triples; a value committed between the read and the update survives next to the new one.
  - Fails when: A PATCH of propertyValue races an MQTT write; the node briefly has two values and hydration picks one arbitrarily.
  - Where: `src/sindit/knowledge_graph/kg_connector.py:718`
  - Fix direction: Use DELETE WHERE patterns on the predicates being replaced instead of ground triples from a prior read.

#### B3.9 – Node update and delete details

**Do:** Relationship DELETE only deletes relationships (and runs cleanup); `reverse_to_type` matches XSD types exactly; collection creation without `collectionProperties` succeeds; `label` changes apply regardless of earlier instances.

**Tests:** DELETE /kg/relationship on an asset URI is rejected; "false" stays False; collection without properties returns 200; label update applies on a fresh process.

- **BE-34 – Relationship DELETE route deletes any node type and skips runtime/dataspace cleanup** (should-fix, confirmed)
  - Problem: DELETE /kg/relationship passes relationship_uri straight to delete_node, whose SPARQL has no type constraint and removes the subject, inbound references and incident relationships, without the connector/dataspace hooks of DELETE /kg/node.
  - Fails when: A script calls the relationship delete with an asset URI; the asset is deleted and its connector keeps running.
  - Where: `src/sindit/api/kg_relationship_endpoints.py:255`; `src/sindit/api/kg_relationship_endpoints.py:94`
  - Fix direction: Check that the subject is a relationship class before deleting (404/422 otherwise), or add a type constraint to the delete template.
- **BE-56 – reverse_to_type matches XSD URIs by substring: "false" becomes True, dict members are stringified** (should-fix, confirmed)
  - Problem: reverse_to_type checks substrings of the datatype URI, uses bool(str) for booleans, truncates fractions for integer hints and defaults to str() (dict/list members become Python repr text).
  - Fails when: A model returns {"ok": "false", "scores": [0.1]}; the KG stores True and the string "[0.1]".
  - Where: `src/sindit/common/semantic_knowledge_graph/rdf_model.py:260`
  - Fix direction: Map exact XSD URIs to parsers (with proper boolean parsing) and store JSON values as JSON literals.
- **BE-58 – Collection creation saves the node and then returns 500 when collectionProperties is omitted** (should-fix, confirmed)
  - Problem: collectionProperties defaults to None and the handler iterates it after save_node committed.
  - Fails when: An API client creates an empty collection; it gets 500 but the collection exists.
  - Where: `src/sindit/api/kg_endpoints.py:452`
  - Fix direction: Treat None as an empty list and validate before saving.
- **BE-59 – update_node ignores "label" until an instance of that class has been created in the process** (should-fix, confirmed)
  - Problem: label is added to a class mapping only in RDFModel.__init__; update_node resolves predicates from the mapping before instantiating the class.
  - Fails when: After a restart a user renames an asset; the rename is ignored.
  - Where: `src/sindit/knowledge_graph/kg_connector.py:659`; `src/sindit/knowledge_graph/kg_connector.py:662`
  - Fix direction: Put label in the static base mapping (or resolve predicates after instantiation).

#### B3.10 – List endpoints return full pages

**Do:** Apply type filtering before LIMIT/OFFSET (or over-fetch) so a short page means the end.

**Not in this step:** Frontend pagination (frontend F4.4).

**Tests:** with unregistered types in the graph, every page but the last is full.

- **BE-60 – Pages are cut before hydration filtering, so list endpoints return short pages while more exist** (should-fix, confirmed)
  - Problem: get_uris_by_class(es) apply OFFSET/LIMIT to root URIs; nodes whose class cannot be hydrated are dropped afterwards, so a page can have fewer than limit items.
  - Fails when: A workspace contains a few unmapped-class nodes; the frontend stops at the first short page and hides later nodes.
  - Where: `src/sindit/knowledge_graph/kg_connector.py:362`
  - Fix direction: Filter to mapped classes inside the SPARQL query, or return a next-offset/has-more indicator.

#### B3.11 – AI inference failures and interval

**Do:** On-demand inference returns an error status when the prediction fails; deployments honour `updateInterval`.

**Tests:** a failing model call returns an error, not the old value; updateInterval 5 polls every 5 s (time mocked).

- **BE-40 – On-demand inference returns 200 with the previous value when the prediction fails** (should-fix, confirmed)
  - Problem: AIInferencePropertyInvoker.update_value logs and returns None on any failure; invoke_and_update then reloads and returns the old propertyValue/timestamp as success.
  - Fails when: The model endpoint is down; the user clicks Invoke and sees the old value as a fresh result.
  - Where: `src/sindit/ai_inference/setup_ai_inference.py:368`; `src/sindit/ai_inference/setup_ai_inference.py:369`
  - Fix direction: Propagate failures from update_value and map them to 502/503 with a sanitized message.
- **BE-41 – AIInferenceProperty.updateInterval is ignored; deployments always poll every 60 s** (should-fix, confirmed)
  - Problem: setup_ai_inference reads updateInterval from the AIModelDeployment node, but only AIInferenceProperty declares it.
  - Fails when: A user sets a 5 s interval on an inference property; it still updates every minute.
  - Where: `src/sindit/ai_inference/setup_ai_inference.py:138`; `src/sindit/ai_inference/setup_ai_inference.py:139`
  - Fix direction: Read the interval from the inference property (per observer) or move the field to the deployment model consistently.

### Phase B4 – Errors, logging and build hygiene

#### B4.1 – Status codes without internal details

**Do:** Map errors to the right status codes; responses carry a generic message and the details go to the log; fix the TypeError in the delete error path; Keycloak outages become 503, not 401.

**Tests:** not-found 404, invalid input 422, backend failure 500/503 without exception text; Keycloak down returns 503.

- **BE-32 – Errors are mapped blanket-wise to 404/500 with internal exception text, and the delete error path raises TypeError** (should-fix, partly)
  - Problem: About 45 handlers use detail=str(e); list/delete catches map any exception to 404 or 500; an asset-class conflict becomes 500; the node-delete error path itself raises TypeError. The frontend proxy relays the JSON unchanged.
  - Fails when: A GraphDB outage returns "404 not found" with a connection string fragment in the body.
  - Where: `src/sindit/api/kg_endpoints.py:43`; `src/routes/api/proxy/+server.ts:131`
  - Fix direction: Introduce typed domain exceptions mapped to 404/409/422/503 by an exception handler, log the details server-side and return generic messages; fix the delete error path.
- **BE-33 – Keycloak failures of any kind become 401 with the raw exception text** (should-fix, confirmed)
  - Problem: keycloak.py catches all exceptions in verify_token/create_access_token, returns 401 with str(e), and logs the failed username.
  - Fails when: Keycloak is briefly unreachable; every request answers 401, the proxy re-logs in repeatedly and users are signed out.
  - Where: `src/sindit/authentication/keycloak.py:29`
  - Fix direction: Return 503 for connection/provider errors and a generic 401 for invalid credentials/tokens; do not log usernames of failed logins at INFO.

#### B4.2 – Logging hygiene

**Do:** No presigned URLs or raw payloads in logs; INFO as the image default; the missing-variable error names the variable.

**Tests:** no log record contains a presigned URL (caplog); error message names the variable.

- **BE-31 – Presigned S3 URLs and raw payloads are written to debug logs (DEBUG is the image default)** (should-fix, confirmed)
  - Problem: Property.update_property_value_to_kg logs the full value at DEBUG, which for S3 is the presigned PUT/GET URL; MQTT and PostgreSQL log raw payloads/values. Combined with LOG_LEVEL=DEBUG in the image, they are logged by default.
  - Fails when: A log reader copies a presigned PUT URL within its validity and overwrites the object.
  - Where: `src/sindit/connectors/connector.py:172`; `src/sindit/connectors/connector.py:170`
  - Fix direction: Redact URL query strings and values in these log lines (log URI and type only) and fix the DEBUG default (BE-09).
- **BE-75 – Missing-environment-variable error does not name the variable (missing f-string)** (nit, confirmed)
  - Problem: The required-variable branch builds a plain string containing a literal {key}.
  - Fails when: GRAPHDB_PASSWORD is missing; the error does not say which variable.
  - Where: `src/sindit/util/environment_and_configuration.py:49`
  - Fix direction: Add the f prefix.

#### B4.3 – Retries, startup and readiness

**Do:** Retry helpers raise after the last attempt without a final sleep; startup stops on permanent configuration errors; readiness checks GraphDB; `graphdb_reload.sh` fails on rejected uploads.

**Tests:** retry raises after N attempts; readiness 503 when GraphDB is down; reload script exits non-zero on a rejected upload (shell test).

- **BE-26 – ClientAPI retry loop sleeps after the last attempt and returns None instead of raising** (should-fix, partly)
  - Problem: post/get_raw retry with exponential sleep even after the final attempt (63 s total for retries=5) and return None; reads can pass None to parsing and writes fail on .ok. The get_json backoff defect reported alongside is in currently unused code.
  - Fails when: GraphDB is unreachable; a request waits about a minute and then fails with an AttributeError-style 500.
  - Where: `src/sindit/util/client_api.py:18`; `src/sindit/util/client_api.py:64`
  - Fix direction: Do not sleep after the last attempt, raise the last exception, and remove or fix get_json.
- **BE-76 – Permanent GraphDB configuration errors make startup retry forever** (nit, confirmed)
  - Problem: _connect loops with a 10 s sleep on any exception including 401/404.
  - Fails when: Wrong repository name: the backend never starts and never exits.
  - Where: `src/sindit/common/semantic_knowledge_graph/GraphDBPersistenceService.py:51`
  - Fix direction: Fail fast on 401/403/404 and cap retries for transport errors.
- **BE-77 – Readiness endpoint is always 204, even when GraphDB is down** (nit, confirmed)
  - Problem: health_endpoints returns 204 unconditionally for ready, same as live.
  - Fails when: An orchestrator would route traffic to a backend without a database.
  - Where: `src/sindit/api/health_endpoints.py:10`
  - Fix direction: Check GraphDB (cheap ASK with timeout) in readiness.
- **BE-78 – graphdb_reload.sh exits 0 when uploads are rejected** (nit, confirmed)
  - Problem: curl runs without --fail and only the last status counts.
  - Fails when: A rejected model upload looks successful.
  - Where: `GraphDB/graphdb_reload.sh:11`
  - Fix direction: Use curl --fail and aggregate statuses.

#### B4.4 – Builds from the lockfile; tests on tags

**Do:** Fix the lock version mismatch; Dockerfile and CI install from `uv.lock`; tag pipelines run the tests.

**Not in this step:** Dependency upgrades (CHECKPOINT DEC-15).

**Tests:** `uv sync --locked` passes; CI config runs tests on tags.

- **BE-67 – Docker builds and CI ignore uv.lock and resolve open version ranges at build time** (should-fix, confirmed)
  - Problem: The Dockerfile copies only pyproject.toml and runs uv pip install -e .; CI does the same; tag builds run no tests.
  - Fails when: A transitive release breaks or weakens the published image without any code change.
  - Where: `Dockerfile:17`
  - Fix direction: Copy uv.lock and use uv sync --frozen in Docker and CI; regenerate the lock (pip-audit reports 87 known vulnerabilities to address at the same time); run tests on tag pipelines.

#### CHECKPOINT DEC-15 – Dependency upgrades
Answer decision 15; then add the upgrade item(s) for the 87 known vulnerabilities (pyjwt, starlette, cryptography, python-multipart, urllib3 and others) to this list.

#### B4.5 – Disabled users get no token

**Do:** The in-memory login rejects disabled users.

**Tests:** login of a disabled user returns 400/401.

- **BE-74 – In-memory login issues a token to disabled users** (nit, confirmed)
  - Problem: create_access_token checks only username and password; the frontend reports a successful login.
  - Fails when: A disabled user logs in successfully and then every request fails with 400.
  - Where: `src/lib/components/states/auth.svelte.ts:54`
  - Fix direction: Reject disabled users in create_access_token with 401/403.

#### CHECKPOINT DECISIONS – Remaining decisions
Decisions 7–14 (BE-69, BE-70, BE-71, BE-72, BE-73, X-06, X-03, FE-44) gate the remaining backend issues. Answer them; their items are added to this list then.

## Cross-repository order

| First | Then | Why |
|---|---|---|
| frontend F1.3 deployed | backend B1.3 | otherwise the unit search breaks |
| backend B3.6 | frontend F2.3 | the frontend needs the 409 response |
| frontend F2.3 deployed (dataspace edits send `overwrite=true`) | backend B3.6 deployed | otherwise every dataspace edit answers 409; an older backend ignores the parameter |
| backend B3.7a and frontend F2.2 | – | database properties work only with both |
| backend B3.10, B2.5 | frontend F4.4 | paging and refresh status |
| backend B2.1 | X-06 (decision 12) | per-session workspace builds on it |

## Results

One line per merged step: step, what was built, deviations, merge request.

- **B1.1** (BE-02): `eval()` removed. Streaming paths are literal keys or slash paths with list indices (decision 19); every create endpoint and `POST /kg/node` reject unusable paths, including nested ones, with 422 before writing; README documents the syntax. Deviation: kept the existing slash syntax instead of the dotted syntax the step text mentions. Stored expression-style paths are no longer evaluated and usually stop matching (warning logged once). !5
- **B1.2** (BE-03, BE-62): `knowledge_graph/sparql_values.py` validates IRIs and escapes literals; every placeholder in `kg_connector.py` and the metamodel queries is filled through it in one pass, and invalid values are rejected before a query is sent. Advanced search takes `operator` (eq, ne, lt, le, gt, ge, contains, starts_with, ends_with) instead of `filtering_condition`, which now returns 422; unit search lower-cases both sides. Deviations: `attribute=label` must match exactly; invalid values give 422 only on advanced search, other routes keep their statuses until B4.1. !6
- **B1.4** (BE-11): the in-memory auth service never logs its signing key; without `SECRET_KEY` it reuses the key stored in the vault at `SECRET_KEY` and generates and stores one only when the vault confirms none is stored, so tokens survive restarts; startup fails on any other vault read error or if the new key cannot be stored. The service takes an optional vault (default: the global vault, imported when needed). README documents the key, replicas and the upgrade step. No deviations. Deploy: a key stored before this change was logged and would now be reused, so delete the vault entry once before starting (setting `SECRET_KEY` alone leaves it there). !7
- **B1.3** (X-07, decision 2): the four /metamodel routes depend on `get_current_active_user` like the other knowledge-graph routes; without a valid token they return 401. Paths, parameters and response bodies are unchanged; the unit queries have no workspace-graph clause, so the graph the dependency selects (BE-01) does not change what they read (tested). No deviations. Deploy: the frontend with its /metamodel proxy route (sindit-frontend !9, F1.3) must be deployed first, or the unit search breaks. !8
- **B1.5** (BE-04, BE-05, BE-27): `POST /dataspace/management` always stores the caller's workspace; a client `sinditWorkspaceUri` is accepted but ignored (documented; the field stays in the model). The dataspace routes, connector loading and each dataspace connector read and write their workspace through a workspace-bound KG connector (`SINDITKGConnector.for_graph`), not the shared graph; connector rebuilds use the graph a node is stored in. The callback `GET /dataspace/node` serves only nodes in the dataspace's `dataspaceAssets`, read on every call, at a fixed depth of 1. `depth` stays in the API, deprecated and ignored. Anything else returns 404. A KG error that the KG service raises returns 503 without detail. An empty GraphDB error response still reads as "absent" and gives 404, so access is still denied; GraphDB status checking goes to B4.1. The callback no longer switches the shared graph. `GET /dataspace/catalog` keeps only public data-address fields, so `authCode` and `authKey` are dropped under any spelling; EDC errors carry the numeric status only, never the body. Deleting a dataspace no longer has an EDC cleanup step. The step never ran on develop (BE-20); offers stay in the EDC until B2.3b and B3.4a make ids and cleanup safe (owner decision after round 3, !9 finding 9). AGENTS.md documents the routes. Route tests run over HTTP on an in-memory rdflib dataset and a fake EDC. Deviations: the workspace binding covers the dataspace module only, as an early part of B2 (BE-01); the EDC asset format (`proxyQueryParams`, `depth=1` in the asset) is unchanged until B2.3b. !9
- **B1.6a** (BE-06): user secret paths are resolved in the owner's vault only (`resolve_user_secret` in `initialize_vault.py`); `get_vault_for_username` no longer falls back to the global vault and raises `VaultOwnerRequired` without a username, as do the dataspace, connection and AI deployment rebuild entry points. The dataspace test, publish, sync and catalog routes pass the caller's username on rebuild. A set path that is not in the owner's vault (or holds an empty value) starts no connector, invoker or EDC client (before, they started without the secret); a dataspace connector it replaces is stopped and the dataspace is marked inactive; a running connection or AI invoker it would replace keeps running unchanged, nothing is written, and a bulk refresh skips that connection's properties (owner decision 21 after round 3: teardown moves to B2.2), and `POST /kg/connection` then omits `connection_starting`. README and AGENTS.md document it, with the HashiCorp caveat until B1.6b. Deviation: AI deployments (`apiKeyPath`) are covered too, beyond the three files the step names. Deploy: a secret only in the global vault must be stored again by its owner; deployments without `SECRET_KEY` replace the signing key if untrusted users could create dataspaces (README). !10
- **B3.1a** (BE-17, BE-46, !10 finding 17): SINDIT never deletes a stored S3 object. Detaching an S3 property only stops its upload polling, so re-saving it (`POST /kg/s3_object`), refreshing it or all properties with `replace=true`, a refresh after its connection changed from A to B (the property moves to B; nothing is deleted through A) and `DELETE /kg/node` keep the object. The upload poller unregisters a property only if the registered instance is that property, and `S3Property.__del__` is removed, so a re-saved property that waits for an upload stays registered; a worker told to stop never leaves a newly registered property unpolled; a detached property writes no URL afterwards, so a check that finishes after a re-save cannot overwrite the replacement's URL; URLs are stored with a partial update of the URL, timestamp and URL mode, made only if the stored node still has the property's bucket, key and connection (one SPARQL update, new `SINDITKGConnector.update_node_if_matches`), so a late write never restores an older bucket or key and never lands on a node re-saved with a different object or connection; removing a connection cleans up its properties (stops their polling). README documents it. HTTP route tests use a fake S3 client and an in-memory KG with the SINDIT ontology. Deviation: no option to delete the file explicitly (an API change; follow-up for the owner). !11
- **B1.6b** (BE-16, BE-29): `check_secret_path` in `common/vault/vault.py` rejects secret paths that are absolute, end with `/`, or have an empty, `.` or `..` segment (also percent-encoded, although hvac encodes `%` so these reach Vault literally; tested), a backslash or a control character, with `InvalidSecretPath` (a `ValueError`; `POST /vault/secret` answers 400 as before for errors). HashiCorp Vault checks every path, global and per-user, before any request; the vault owner name must be one segment (`check_vault_owner`, both backends), so no user's prefix lies inside another's. Percent-decoding is bounded (a segment still changing after three passes is rejected). A user's HashiCorp `listSecretPaths` lists the user's prefix recursively and returns paths relative to it, skipping listed names that are not valid segments (an invalid folder is not listed further); the global vault's listing keeps its top-level contract. A missing HashiCorp secret resolves to `None` (B1.4 follow-up). `GET /vault/path` runs in FastAPI's thread pool (sync handler), so the file vault takes a lock for reads, writes and listing; the store route logs only the error type, never the path. Routes and models unchanged. README documents an upgrade check for HashiCorp deployments: secrets of a username (current or retired) that is not a single segment lie inside another user's prefix and are moved out by an administrator, as are paths the new rules reject. An opt-in test against a dev Vault (`SINDIT_TEST_VAULT_URL`, `SINDIT_TEST_VAULT_TOKEN`) is included but was not run here. Deviation: the file vault checks paths on store only (reads and deletes stay literal key lookups, so secrets stored under older paths stay readable; the stored layout is unchanged). Not tested against a running Vault (hvac mocked; one test runs the real hvac client with a recording HTTP transport). !12
- **B1.6c** (BE-28, BE-30): the file vault and the workspace registry are written through `sindit.util.private_file` (temporary file `.sindit-<random>.tmp` in the same folder, fsync, `os.replace`, folder fsync), as files with mode 0600; a file readable or writable by others is restricted to its owner when it is read (`fchmod` on the open file; a warning if not permitted). A replaced file keeps its owner and group; as with the old in-place write, a file the backend may not write is not replaced, nor one whose owner or group it cannot keep (`PermissionError`, file unchanged). Any failure to open, sync or close the folder after the rename (other than a file system that cannot sync a folder) raises `NotDurableError` and the change stays in memory, as in the file. A vault or registry file that cannot be read or parsed raises `VaultFileError` / `WorkspaceRegistryError` at load and is left unchanged, instead of being treated as empty; a registry that is not `{user: {workspace: Workspace}}` counts as broken. A change that cannot be saved is not kept in memory. Registry changes run under a lock; B1.6b's file-vault lock covers the whole save. `/vault` routes answer 500 "Vault storage error" for a user's vault file that cannot be read or written (before: 400 with the error text). The Docker entrypoint creates `/app/data` with mode 0700 when absent and copies the initial files with mode 0600. Stored formats and paths unchanged. README documents the files, one writer process, the startup error, pre-creating `data_sindit` with mode 0700 and the one-time `chmod` for existing deployments. Deviations: a symlinked file keeps its link (its target is replaced); a single file mounted on its own (EBUSY) can no longer be written (the folder must be mounted); on Windows the files are written atomically but modes and owners are not set (README: give the folder a private ACL before the first write); `user.json` is only covered by the entrypoint and the deploy step (in-memory auth still reads a broken one as empty, follow-up). !13
- **B1.7a** (BE-07, BE-09, BE-66, decision 6): `docker-compose.yaml` publishes GraphDB on `127.0.0.1:7200` only (local development); the backend uses the Compose network. The backend image leaves out every file of `src/sindit/environment_and_configuration` except `config.cfg` (new `.dockerignore`: development accounts, env files, local vault and workspace files), and the entrypoint copies nothing into `/app/data`, so a new Docker installation has no account until the operator adds one (README "Add a user", hash made with a getpass one-liner). The Docker env file points `KEYCLOAK_SERVER_URL` at `host.docker.internal:8081` (with a host-gateway entry in Compose) instead of the backend container, and holds no client secret: Compose passes `KEYCLOAK_CLIENT_SECRET` from the shell or a git-ignored `.env`. The one committed password value of a seeded account (in `test_s3_upload_from_api.py`) is gone; the script reads `SINDIT_PASSWORD` or prompts; a test checks that no tracked file holds a password value matching a hash in `user.json`. The tracked `user.json` keeps its development accounts for local runs (README: never on a reachable machine). Not tested in a built image (no Docker daemon here; documented check in the merge request); `docker compose config` validated the file. Deviations: GraphDB security, the Dockerfile `ENV` defaults (DEBUG, credentials, Keycloak placeholder), `SECRET_KEY`, a non-root user and a first admin from an operator secret are left as follow-ups. !14
- **B1.7b** (BE-08, BE-10, BE-65, BE-68, decision 6): `keycloak/import/sindit-realm.json` holds no users (and so no names, e-mail addresses or password hashes), no realm key providers (Keycloak generates the keys) and no client secret: the confidential `sindit` client's secret is the placeholder `${KEYCLOAK_CLIENT_SECRET}`, which Keycloak fills from the container's environment on import; the backend's `dev_environment_backend.env` no longer holds the same secret. The realm has `sslRequired: external` and brute-force detection on; the entrypoint no longer sets the master realm's `sslRequired` to NONE (and no longer logs in with `kcadm`). Compose and the entrypoint use the variables Keycloak documents and require `KC_BOOTSTRAP_ADMIN_PASSWORD` (no example value in `.env.example`), `KEYCLOAK_CLIENT_SECRET` and `KC_HOSTNAME` (passed now; hostname strict instead of off); the README names these instead of `KC_ADMIN_PASSWORD`. The management port is published on `127.0.0.1` only, and Keycloak reads `X-Forwarded-*` headers only when `KC_PROXY_TRUSTED_ADDRESSES` names the proxy, and only from it (the image no longer enables them by default; the README's Nginx block overwrites `X-Forwarded-For`). The entrypoint stops with an error when the startup (every setup step including the volume's `chown`, PostgreSQL ready, then `/health/ready` answering 200, checked by the new `keycloak-ready` script that the Compose healthcheck also uses) takes longer than `STARTUP_TIMEOUT` seconds (default 300) or PostgreSQL or Keycloak exits during it, exits non-zero when either exits later, and kills both after `STOP_GRACE` seconds (default 20; Compose stops the container after 30 s) if TERM does not stop them; PostgreSQL starts through `setpriv`, so TERM reaches the postmaster itself. The image copies only `import/sindit-realm.json`, and `keycloak/.dockerignore` keeps the operator's `.env` out of the build context. README: users added in the admin console (no pending required actions, since SINDIT uses the password grant), client secret shared with the backend (exported in the shell for local runs), upgrade steps (rotate keys, secret and accounts; retire the old bootstrap admin; brute force and *Require SSL* back on in both realms), brute-force detection for `master` after the first login. Tests read the realm (no users, credentials, key material or personal data), run `docker compose config` and run the entrypoint with stand-in PostgreSQL and Keycloak. Deviations: brute-force detection for the `master` realm is a README step (Keycloak creates that realm); new variables `STARTUP_TIMEOUT`, `STOP_GRACE` and `KC_PROXY_TRUSTED_ADDRESSES` (a Keycloak option); not tested against a running Keycloak (no Docker daemon here). !15
- **B1.7c** (BE-80, decision 6): `ruuvitag/telegraf.d/toyfactory.telegraf.conf` reads its InfluxDB token from the environment (`token = "${INFLUX_TOKEN}"`) instead of holding a literal one; `ruuvitag/README.md` documents both demo token variables (`INFLUX_TOKEN`, and `INFLUX_WRITE_ALL` that `ruuvitag.telegraf.conf` already used). The rest of `ruuvitag/` holds no credential. Cause of the missed finding: `.gitleaks.toml` had no rules (a gitleaks v8 custom config without `[extend] useDefault = true` or `[[rules]]` loads none), so the pre-commit hook never reported anything; its allowlist used `files`, a v7 key v8 ignores. The config now extends the built-in rules and exempts no file: the only exception is a found secret that is a SonarQube project badge token (`sqb_` and 40 hex digits, in the top-level README's badge links; read-only and public by design), so another secret on the same line is still reported; the two backend env files and the README are no longer exempt. `ruuvitag/README.md` has an upgrade note (new token, check writes, delete the old one). Tests check the Telegraf configs and the gitleaks config and run the hook's command (`gitleaks protect --staged`) on staged fixtures with random tokens; those need a gitleaks binary and skip without one (CI; running them in CI is a follow-up for the owner). Deviations: none; a full-history scan with the new config reports older commits (decision 6, no rewrite; nothing in CI scans history). Deploy: rotate the token (CHECKPOINT ROTATE). !16
- **B1.7d** (BE-09, decisions 6 and 22): `src/sindit/environment_and_configuration/user.json` is no longer tracked and is git-ignored (its development accounts stay in the history, decision 6); `user.example.json` next to it holds a placeholder account whose `hashed_password` is not a hash. `password_hash.py` asks for the password twice at a prompt and prints only the hash; it refuses a terminal that cannot hide the input and passwords over bcrypt's 72 bytes. In-memory auth stops a local run whose account file is missing (`USER_PATH` unset or pointing at that file) with `UserFileMissingError`, naming the file, the example, the script and `USER_PATH`; a missing file at any other path (a data folder, as with Docker) is still created empty (B1.7a; entrypoint unchanged). An account whose hash is missing or not a complete bcrypt hash is reported in a startup warning by its position in the file (not its username) and its login fails with 401 (passlib or the account model raised before). README: new "Local account" section (copy with `install -m 600`), "Add a user" uses the script, also in the container; the README's example hash and password were already removed in B1.7a. Tests: no tracked file contains a bcrypt hash (`git ls-files` scan, all `$2…$` forms), the file is untracked and ignored, the example holds no hash, missing-file error, Docker-path creation, placeholder and damaged hashes (401), the script (prompts, 72 bytes, visible-input refusal); B1.7a's seeded-password check is replaced (no seeded accounts left to check against). Decisions 22-25 recorded. !17
- **B1.8** (BE-13, decision 5): usernames that map to the same workspace graph name (every character other than a letter, digit or `-` becomes `-`, so `a.b`, `a_b` and `a-b` give `a-b`) are refused instead of sharing a graph. The account that first gets a workspace owns the name: `graph_name_owners` in `authentication/workspace_service.py` derives the owners from the registry (its order is creation order; each account owns its own graph name and what each workspace URI it has stored selects, read as the API reads it: stripped, relative to `KG_NS` unless it starts with `http`), so the stored format is unchanged. An account is refused if another owns any of these. `WorkspaceService.get_current_workspace`, `create_workspace` and `list_workspaces` raise `UsernameCollisionError` for any other account, checked and claimed under B1.6c's registry lock, so of two concurrent first requests only one gets the name; `get_current_active_user` turns it into 403 on every route that needs a login, before any graph is selected (in-memory accounts and Keycloak users alike; `/token` still issues the token). The message names neither account. A registry that already holds a collision keeps the earlier account and refuses the later ones (logged at startup); nothing is migrated and existing graphs keep their names. In-memory authentication warns at startup about colliding accounts by their position in `USER_PATH`; an account-file entry whose `username` differs from its key (or is missing) can no longer log in (it got a token for that other username), warned by position. Logs name a refused account by `account_ref` (first 12 hex digits of the SHA-256 of the username), once per account and process, never by username. README ("Usernames and workspace graphs", with an upgrade note: keep the workspace file's order, review graphs two accounts already shared) and AGENTS.md document it. Deviation: rejection instead of the plan's injective encoding (decision 5). !18
- **B2.0** (BE-01, decision 1): design note "B2 design" under phase B2 (bound KG connector per request and per worker, migration order, what stays global, rejected alternatives, a proposed list change for CHECKPOINT B2.0). `get_request_workspace` gives a `RequestWorkspace(user, uri, kg)` whose `kg` is `sindit_kg_connector.for_graph(<caller's workspace>)`, read once per request; `get_current_active_user` depends on it. `GET /kg/node` reads through `workspace.kg`; `POST /kg/streaming_property` saves through it and passes it to `update_property_node`/`create_property` (new optional `kg_connector`), so the property it creates (MQTT) writes its values to that workspace whatever graph later requests select; a connection it has to start gets the same connector (`update_connection_node`/`create_connector`, new optional `kg_connector`), so its status writes stay in that workspace. The KG create routes that start connections or properties (`POST /kg/connection`, `/kg/*_property`, `/kg/file`, `/kg/s3_object`, `/kg/property_collection`) and the three refresh routes pass their `workspace.kg` too (also `initialize_connections_and_properties`, `refresh_connection`, `refresh_property`), so every connector `create_connector` builds is bound to its node's graph. A failed connection start sets only the stored `isConnected` through the runtime's bound connector (`_mark_start_failed`, new `SINDITKGConnector.set_connection_status`: one SPARQL update, nothing read first, nothing written for a connection not stored there) instead of saving the requesting node through the shared connector. A connector from `for_graph` refuses `set_graph_uri` (bound for its whole life). Every login still selects the shared graph (one legacy line), so routes and workers not migrated yet behave as before. Tests (HTTP, in-memory KG, fake paho client): two users read the same node URI concurrently and each gets their own; an MQTT message lands in the property's workspace while the shared graph is on another user's; a failed cold start, failed retries with another workspace's connection at the same URI or after the shared graph moved, a failed queued start of a connection saved through `POST /kg/connection`, and a refresh whose shared graph moves between reading and building, mark only the connection that tried, in its own workspace; a failed start replaces the status in one update that reads nothing; failed on develop. Not here: the connection a property attaches to and the runtime a refresh reuses are still looked up by URI (BE-12, B2.2); other routes (B2.1a). Deviation: beyond `GET /kg/node` and the MQTT property, the create and refresh routes that build runtimes pass their workspace too, because review rounds 1-5 showed that a partial binding lets a runtime pick up another workspace's graph. !19
- **B2.1a** (BE-01, decisions 1 and 26): every route that reads or writes a workspace takes `RequestWorkspace` and uses `workspace.kg` (KG node, search, update, delete and stream routes, relationships, AI deployment and inference, dataspace), and passes it to what it calls or queues (the `/kg/stream` generator; new optional `kg_connector` on the AI setup functions and `load_dataspaces_for_current_graph`, so invokers built by a request are bound to its workspace). `_load_dataspaces` uses the login dependency's workspace (one registry read); `POST /ws/switch` calls no `set_graph_uri` and loads the new workspace's dataspaces through `for_graph`; the callback reads through the dataspace connector's own `kg_connector`. An AI invoker found by URI that runs for another workspace is neither used, replaced nor given observers (review round 1: else a request could send its data to another workspace's model and write there). Global queries stay on the root; the legacy line in `get_request_workspace` stays until B2.1b (decision 26). Tests: concurrent reads over ten routes, eight writes, stream, AI and dataspace routes; failed on develop. !20
- **B2.1b** (BE-01, decisions 1 and 26): the shared `sindit_kg_connector` is a root without a workspace graph: `get_request_workspace` no longer selects one on it, `set_graph_uri` raises on every connector, and a workspace query on the root raises `NoWorkspaceGraph` before anything is sent (global queries such as units and node types still run there). `kg_connector` is a required keyword argument of the setup functions (`setup_connectors`, the AI setup functions, `update_dataspace_node` and `load_dataspaces_for_current_graph`, whose `workspace_uri` is gone); none falls back to the root, and a dataspace connector's workspace is the graph of the connector it is given. A connection that cannot be built sets only its stored status through the given connector (`set_connection_status`) instead of saving the node it was given; if that fails too, the error reaches the caller as before. Tests: the root and login, required parameters and the error path failed on develop; connection status (MQTT, InfluxDB, PostgreSQL, S3), property values (the same four), AI invokers and dataspace connectors write to their own workspace after another user switches workspace over HTTP. No startup path builds runtimes yet (B2.4 will need a bound connector per workspace). !21
- **B2.2** (BE-12, BE-39, BE-42, decision 21): the runtime registries of connectors, properties, AI invokers and the S3 upload poller are keyed by `(workspace graph, node URI)` (`registry_key`, `util/runtime_registry.py`); a property attaches only to a connection of its own workspace, `DELETE /kg/node` removes only the caller's runtimes and now also stops AI invokers (property, deployment), and a deployment saved without `endpointUrl` stops its invoker. Every request that changes a key's runtime (save, refresh, delete, queued start) takes a ticket (`Tickets`) and only the newest may change it, so a newer save is never dropped, a queued start never undoes a later save or delete, and a replaced connector never starts; refreshes read each node again when their update runs, and `replace=False` does nothing while another request is in progress. Replaced or removed connectors and invokers are retired (write nothing afterwards) and stopped; their properties are rebuilt from the knowledge graph. Status writes (`isConnected`, `isActive`, also `Connector.update_connection_status`) change only that value and nothing for a deleted node (`set_node_flag`). A failed replacement (missing secret or build error) stops the same workspace's running connector or invoker and marks it not connected or inactive; its properties, and those a refresh or save could not attach (also an inference property saved before its deployment), wait as orphans per (workspace, URI) and are rebuilt when it is built (!10 findings 8-10, 12-16). `/ai_inference/invoke` runs the invoker of the deployment the property names now. Deviations: the S3 poller is keyed too; runtime constructors keep an optional `kg_connector` (keys come from the setup function's bound connector). !22
- **B2.3a** (BE-14): `DELETE /kg/node` of an asset or property unpublishes it only through the running dataspaces of the caller's workspace that list it in `dataspaceAssets`, read before the delete removes it from those lists (`dataspaces_listing_node`, `unpublish_node_from_dataspaces` in `dataspace/setup_dataspace.py`); if that read fails, the node is not deleted. `unpublish_node_from_all_active_dataspaces` is gone. Tests: deleting a node in Alice's workspace leaves Bob's offer of the same URI in the EDC (also with the same dataspace URI); with both publishing it on their own EDCs, only Alice's EDC gets the deletes; her own published node is unpublished once, not through her other dataspace; a failed read keeps the node and its listing. No deviations. !23
- **B2.3b** (BE-15, decision 4): EDC asset ids (and the contract definition ids derived from them) hash the workspace graph, the dataspace node and the node URI (`edc_asset_id`). Publish updates an existing asset, and unpublish deletes one, only if its data address names the same dataspace and workspace (`EDCAssetOwnedElsewhere`; a 409 whose asset is gone sends no PUT); a connector without a workspace publishes, syncs and unpublishes nothing. The migration is part of `DataspaceConnector.sync`: once a listed node is published under its new id, its old asset (`legacy_edc_asset_id`, read by id) loses its contract definition and is deleted unless a contract agreement references it; old assets of unlisted nodes the same way; agreements are never deleted (decision 11 open); old assets without `workspace_uri` are left (README admin step); a failed EDC delete stops the move until the next sync; a no-op once done. Tests: two workspaces publishing one URI to one EDC get distinct assets and contracts; refusal through the real EDC client; migration (re-run, inventory page, agreements, failures, other workspaces); pinned old id. Deviation: no separate migration script; delete's EDC cleanup stays off (B3.4a). !24
- **B2.4** (BE-21): at startup the backend starts the dataspace connectors of every stored workspace (refused accounts left out) in the background, four workspaces at a time, each bound to its graph with `for_graph` and using its owner's vault, so the callback works before any user request; a callback arriving before its workspace's first attempt waits for it (up to 20 s, then 503 with `Retry-After`). A workspace whose nodes cannot be read (also a GraphDB error page), or with a dataspace not started, not connected to its EDC or not synced, is tried again after 10 s to 10 min, keeping running connectors; requests' loading stays as the fallback and tries such workspaces again. Each dataspace has its own lock (start, sync, save, publish, unpublish, delete); the registry lock no longer covers I/O; the dataspace routes became sync. A sync that logged an EDC error counts as incomplete and is retried. Deviations: all stored dataspaces are started, not only those with `isActive` true (it records EDC reachability); a callback without `workspace_uri` for a dataspace URI several workspaces run is resolved by its key, waits for every workspace's first attempt and answers 503 while a workspace is unlisted or a dataspace of that URI did not start (review of !25); dataspace URIs are paged after the last URI read (new `get_uris_by_classes_after.sparql`); GraphDB query HTTP errors now raise for every caller instead of reading as empty results (part of what B1.5 left to B4.1). !25
- **B2.5** (BE-57, X-05): the refresh routes keep one running refresh per (user, workspace) instead of one process-wide flag, so only another refresh of the same user in the same workspace answers 409; `/connection/refresh` and `/property/refresh` answer 404 before queuing unless the URI is a connection (property) of the caller's workspace. `GET /connections/refresh/status` (same response) now reports the caller's current workspace and stays `running` until the connection starts (MQTT: until the broker answered) and property updates the refresh queued or found under way have ended, documented for frontend F4.4. Deviations: the two single-item routes became sync (they read GraphDB before answering); an MQTT connector's start exposes its handshake as a future (`Connector.handshake`) and stays reserved until it has ended; a refused CONNACK now sets `isConnected` false and subscribes nothing (the CONNACK part of BE-55, from B3.2, needed for the status; review of !26). !26
- **B2.6** (BE-24, BE-25): routes and authentication dependencies that call GraphDB, Keycloak, EDC, model endpoints or the vault are plain `def` (thread pool), `/kg/stream` polls with `run_in_threadpool`; only routes without blocking I/O stay `async`. Write routes run one at a time per workspace (`@one_write_per_workspace`) and Keycloak clients are per thread, so the thread pool keeps the ordering and identities of the event loop. GraphDB queries and updates wait at most `GRAPHDB_TIMEOUT` seconds (new optional variable, default 60) to connect and between parts of the answer, and then raise `GraphDBTimeoutError` without retrying; `ClientAPI` requests get a 300 s default timeout. Not here: capping depth/limit on list endpoints (BE-24's fix direction, an interface change outside the step's *Do*). !27
- **B3.1b** (BE-38, BE-43, BE-44, BE-45): an S3 connector needs an access key id and secret (no MinIO defaults; without them it is not built and the connection is stored as not connected), `start()` clears its stop event so a restart keeps refreshing URLs, an object is found with `head_object` (only "not found" means missing; other errors leave the property's URL unchanged), and `configuration.secure` decides TLS on any port, inferred from the host's scheme or port 443 only when unset. Beyond the step: a `secure` value other than true/false, or one contradicting the host's `http://`/`https://` scheme, is refused; S3 lookup errors are logged without their message (it can hold the bucket and key); `stop()` before `start()` no longer raises. !28
- **B3.2** (BE-19, BE-47, BE-54, BE-55): a numeric MQTT payload (an integer stays exact) is written to the property node with its timestamp, like a value read from JSON; a property's topic filter is matched with paho's `topic_matches_sub`, so wildcard filters get their messages (the message received last wins, by arrival order, not timestamp); the message, connect and disconnect callbacks log exceptions instead of ending paho's loop (a failed status write no longer skips resubscription), a payload that is not UTF-8 is ignored, and a loop that still ends with an exception reconnects (retried after `restart_delay` until `stop()`) and runs again. Stored messages carry a `sequence`. The CONNACK refusal (BE-55) came with B2.5 and is covered by a unit test here. Plain text payloads (no number, no JSON) still give no value. !29
- **B3.3** (BE-18): `POST /kg/node` rebuilds the runtime of the connection or property it updates when the stored value of a setting changed (`update_node(changed_keys=...)`; label, descriptions, name, semantic ID, unit, values and status do not count), through `update_property_node`/`update_connection_node` with `replace` and `reload` in the caller's workspace (a connection's properties move to the new connector). Beyond the step (review rounds 1-2): a changed S3 object reference clears the old URL in the same graph update (`update_node(clear_when_changed=...)`); an MQTT property without a topic gets no runtime, a failed attach leaves no observer, and an MQTT filter no property uses any more is unsubscribed. Not done: nested nodes in the body, AI nodes (follow-up). Merge request: !30.
- **B3.4a** (BE-20, BE-63): `DELETE /dataspace/management` withdraws the dataspace's EDC offers of its listed nodes (current and pre-decision-4 ids, only its own in its workspace, agreements never deleted) and then deletes the node; it no longer loads the workspace's dataspaces, stops only a registered connector and, when none runs, builds one from the owner's vault for the cleanup only. If the EDC cannot be reached the delete goes on and the offers stay (not served). `POST /dataspace/publish` validates every URI first, lists only nodes the EDC accepted (withdrawn again if the list cannot be saved), returns `failed` per URI with status 200; a failed publish of an unlisted node is withdrawn, and a list save of unknown outcome leads to a resync. Publish and delete hold the workspace write lock. Merge request: !31.
- **B3.5** (BE-22, BE-61): the node routes (`/kg/node`, `/kg/nodes`, `/kg/nodes_by_type`, `/kg/advanced_search_node`) share one response union of every node class (`AnyNode`), so an advanced search that finds an AI deployment or inference property returns it instead of failing with 500; `/kg/stream` accepts AI inference properties, as documented. A test checks that every class in `NodeURIClassMapping` is in each route's response model. Merge request: !32.
- **B3.6** (X-01, decision 3): the node, connection and dataspace create routes answer 409 (`detail` names the URIs) when a node is stored in the workspace under the URI or under a node sent in full inside the body, and save or restart nothing; `overwrite=true` replaces as before (`save_node(overwrite=False)`, `NodeExists`, `api/create_only.py`); `POST /dataspace/management` now holds the workspace write lock. Deviation: the frontend's dataspace edit uses the create route, so frontend F2.3 must send `overwrite=true` and deploy first (README, cross-repository order); AI create routes and `/kg/relationship` unchanged. Merge request !33.
- **B3.7a** (X-02, BE-48, BE-49): a PostgreSQL database property without `propertyIdentifiers` reads the first row of its `query` (what the canvas sends; one column gives the value, several an object by column name), if it is one read statement (checked before it runs: no second statement, backslash or dollar quoting), in a read-only transaction that is rolled back, with the session reset (`DISCARD ALL`) after each query, also for identifier-built queries, whose condition values are now bound as parameters; nodes with table and field read those as before. The InfluxDB builder needs only `bucket` and `field` (`org` falls back to the connection's new optional `configuration.org`); refused nodes and failing background property updates are logged at ERROR, and polled PostgreSQL values are no longer logged. Deviation: no synchronous 422 and no status on the node (the step's Do asks neither; both would change the API). !34
- **B3.7b** (BE-37): a PostgreSQL property's table, field and condition names are quoted identifiers (`quote_name`; plain names, also non-ASCII, fold as PostgreSQL folds them, double-quoted names are kept, `schema.table` and `t.col` work, `%` is doubled when parameters are bound); anything else (an expression, `*`, a second statement) is refused when the property is built and logged at ERROR without the name (README says how to move an expression into `query`). Condition values stay bound parameters. InfluxDB bucket, measurement, field, tag keys and tag values are escaped Flux string literals (`flux_string`; tags read as `r["key"]`); Escaping, not the client's `params` (sent as `extern`), is a choice: the client documents parameterized queries as InfluxDB Cloud only, escaping works on every server, and tag keys need it anyway. Deviation: own quoting instead of `psycopg2.sql.Identifier`, which needs a live connection to render, so the final text can be checked before it runs. !35
- **B3.7c** (BE-50 to BE-53, decision 27): a PostgreSQL table/field property reads one row (`LIMIT 1`), the newest by its optional `orderBy` column (`DESC NULLS LAST`), else any row with a warning when built; a lost or failed PostgreSQL connection is stored as not connected (status only, a failed write retried) and the polling thread, which owns its connection, keeps reconnecting with doubling delays (5 s to 5 min, connect timeout 10 s); PostgreSQL and InfluxDB polling waits on the stop event, a second `start()` does nothing, `stop()` waits at most 5 s for the thread, never for the database, and works on a connector that never started. Merge request: !36.
- **B3.8** (BE-23, BE-35, BE-36, finding #13 on !6): background writers write only their own fields in one update: property values (MQTT, InfluxDB, PostgreSQL, AI results) through `update_node_values` (class-guarded `update_if_matches`; written only while the data type the value was converted with is stored), dataspace status through `set_node_flag`, and publish/unpublish add or remove only their members (`add_node_values`/`remove_node_values`). PATCH (`update_node`) deletes the replaced predicates' values by pattern when the update runs, links nested nodes with a uri without writing their triples, and its deletes, like its insert, need the node's class. Merge request: !37.
- **B3.9** (BE-34, BE-56, BE-58, BE-59): `DELETE /kg/relationship` deletes relationships only (404 without a class, 422 for another class or an invalid URI) with a relationship-only delete (`delete_relationship.sparql`: its triples and the triples referring to it, class-guarded; relationships have no runtime or dataspace listing to clean up); `reverse_to_type` converts by exact XSD URI (string, integer, int, float, double, boolean, dateTime, dateTimeStamp) with strict boolean and exact integer parsing, keeps dicts and lists as JSON (dates as ISO text) and falls back to text, and a converted scalar is stored with its declared datatype; a collection without `collectionProperties` is created (200); `label` is mapped when each model class is defined, so a PATCH rename works in a fresh process. Merge request: !38.
- **B3.10** (BE-60): the list queries (`/kg/nodes`, `/kg/nodes_by_type`, advanced search, the AI and relationship lists, the background batch loaders and the dataspace startup listing) keep only nodes with a class in the class mapping (a `VALUES` list, checked apart from the requested type) before OFFSET/LIMIT, so every page but the last is full; a node with several classes is loaded with a mapped one, the most specific (`mapped_class_uri`, also for single and nested nodes). Nodes of an unmapped class extending a mapped one are no longer listed (they could not be loaded before either). Merge request: !39.
- **B3.11** (BE-40, BE-41): a failed inference step (model endpoint unreachable or answering an error, no value at `responseField`, disabled property, invalid `inputMapping`, result not stored) raises `InferenceFailed`, and `POST /ai_inference/invoke` answers its status (502/503, 409, 422) with a generic message instead of 200 with the stored value; polls only log it. The route returns this call's result as read back, 409 if the guarded write stored nothing. Each inference property is polled at its own `updateInterval` (read on every poll, default 60 s, at least 1 s, first poll when attached), the deployment invoker keeping one schedule per property and running polls in its own pool of four. Merge request: !40.
- **B4.1** (BE-32, BE-33): routes answer `api_error` (`api/errors.py`) and app-wide handlers do the same for known errors no route caught: 404 not found (also a class the API cannot load), 422 invalid URI or values (`InvalidNode` lists the fields), 409 conflicts, 503 GraphDB or another service down, 504 GraphDB timeout, 502 EDC error, else 500, each with a fixed message and the exception only in the log (the cause chain is followed). `graph_update` raises on HTTP errors, so the node delete's error path no longer raises TypeError; `overwrite=true` over a node of another class is 409. Keycloak refusals are a generic 401, outages 503, and no username is logged. Deviations: the vault keeps 400 for an invalid secret path; `InferenceFailed` keeps its own statuses (it fits the mapping), and an invoke without a usable invoker stays 400. Merge request: !41.
- **B4.2** (BE-31, BE-75): background errors (connectors, property updates, AI inference, refreshes) are logged with `log_error` (`util/log.py`, shared with `api/errors.py`): exception types, S3/HTTP/PostgreSQL status and where raised, frames at DEBUG, never the texts; exceptions whose texts are made for the log subclass `LogSafe` (`UnusableQuery`). MQTT messages are logged by size; `LOG_LEVEL` is INFO in the Dockerfile and the Compose env file; the missing-variable error names the variable. Endpoint URLs (model, S3, InfluxDB, EDC, `ClientAPI`) are logged without user info and query, `inputMapping` values not at all; `UnresolvedSecret` and `EDCManagementClientError` texts are `LogSafe` (EDC texts no longer quote the `requests` error); unknown S3 error codes are logged as "other". Deviations: the dataspace modules are covered too (review round 1); a database error's own text is no longer logged (two B3.7a tests changed). !42
- **B4.3** (BE-26, BE-76, BE-77, BE-78): `ClientAPI` sleeps only between attempts and raises the last request error (GraphDB calls: `GraphDBQueryError`, 503, after 6 attempts); the GraphDB service no longer connects when made, so the API imports without GraphDB, and `run_sindit.py` waits for it first (`connect_at_startup`: 401/403/404 exit at once, other failures after 30 attempts 10 s apart). `/health/ready` is 204 only when GraphDB answers `ASK {}` with `true` within 5 s, else 503, with at most one probe in flight (a check while one still runs is 503; owner decision after round 6, replacing a socket-level deadline); `graphdb_reload.sh` tries every file and exits 1 if any upload got no 2xx answer. Deviations: `/health/ready` became a plain `def`; `get_json` was fixed, not removed. !43
- **B4.4** (BE-67): `uv.lock` records the project's version again (2.1.2; only that line changed, no upgrades). The Docker image copies `uv.lock` and installs with `uv sync --locked --no-install-project` (the image's Python, no downloads); the `pytest` and `coverage` jobs install with `uv sync --locked --extra test` and run through `uv run --no-sync`, so a lock that does not match `pyproject.toml` fails the build; uv itself is pinned to 0.11.23 in both (decision 29). Tag pipelines run `pytest`, and the image builds of the later build stage wait for it. Deviation: the unused `junit-xml` install is gone (pytest writes the report itself). !44
- **B4.5** (BE-74): the in-memory login refuses an account with `disabled` true after checking its password, with the same 401, message and headers as a wrong password, so the answer does not tell that the account exists or is disabled; accounts without the field or with `null` still log in. No deviations. !45
- **B4.6** (BE-67, decision 15): every package pip-audit flagged in `uv.lock` is upgraded (baseline 108 advisory entries in 15 packages, now none in all 122 exported packages, the platform-marked ones included): fastapi 0.165.2 with starlette 1.10.0, PyJWT 2.15.1, python-multipart 0.0.34, cryptography 51.0.1, urllib3 2.8.0, requests 2.34.2 and the transitive or dev ones; uv stays 0.11.23. The unmaintained `coverage-badge` (needs `pkg_resources`) is dropped from the `test` extra and CI (decision 30). Code kept as it behaved: the dataspace startup hooks are registered on FastAPI's router (Starlette 1.x has no app-level handlers) and FastAPI's new built-in OpenTelemetry is off. Seen by clients: 422 bodies no longer carry pydantic's `url`, a `grant_type` other than `password` is a 422, and CORS answers echo the `Origin` with `Vary: Origin` (decision 31). !46
- **B5.1** (BE-71, decision 9): `POST /vault/secret` no longer reads `secret_path`/`secret_value` from the query string; the JSON body is the only form, and a request with only query parameters stores nothing and answers 422 (FastAPI's answer for the missing body, now required in the OpenAPI schema). README has a changelog note; decisions 7–14 and 18 carry the owner's answers of 2026-12-08. No deviations. !47
- **B5.2** (BE-70, decision 8): CORS allows only the origins in `CORS_ALLOWED_ORIGINS`, and `X-Forwarded-For`/`-Proto` are read only on connections from `TRUSTED_PROXIES` (IPs or CIDR networks); both are comma-separated and empty by default, a wildcard or invalid entry stops the start (`api/network_access.py`), and uvicorn's own proxy headers are off in `run_sindit.py`. Compose passes both from the operator's environment; the bundled frontend needs no origin (it calls the backend from its server-side proxy). No deviations. !48
- **B5.3** (BE-69, decision 7): one outbound policy (`util/outbound.py`) for connection hosts (MQTT, InfluxDB, PostgreSQL, S3), AI `endpointUrl`s and EDC endpoints: only public addresses unless `OUTBOUND_ALLOWED_NETWORKS` (IPs, CIDRs, host names; empty by default, `*`/`/0`/invalid stops the start) lists them, checked on every resolved address and again when each client connects (to the checked address); http(s) only, the AI POST follows no redirects. Refused: 422 on the create routes, otherwise no runtime and status not connected/inactive; a refused dataspace counts as settled at startup. Deviation: the item's *Watch* assumed InfluxDB, MQTT, MinIO and an EDC in the shipped Compose file, which has none, so Compose passes the variable with an empty default and the README names what to list. !49
- **B5.4** (BE-72, decision 10): confirmed with a regression test (an asset's MQTT property stayed stored and running after the asset's delete). `DELETE /kg/node` of an asset or `PropertyCollection` now deletes the named properties of a known class it lists that no other node of the workspace refers to (links, inline collections, relationships unless they go with a deleted node, AI `inputMapping`s; a dataspace's published list does not), recursively, members before their collection and properties before the asset. Every dataspace list is read once first; each node's runtime is stopped and its offer withdrawn before its graph delete, so a failed delete (also one applied with its answer lost) is finished by a retry. Deviations: a delete that fails now leaves the node stored without its runtime or offer until the retry (before, they kept running); narrowed by the owner to named members (decision 10): inline (blank-node) collections are not followed and stay unchanged. !50
- **B5.5** (X-06, decision 12): `get_request_workspace` uses the workspace the optional `X-Workspace` header names (a name as in `/ws/switch`, or one of the caller's workspace URIs matched whole; `WorkspaceService.find_workspace` creates nothing and keeps the current workspace), else the current one as before; the write lock, refresh status and `GET /ws/get` follow it. Deviation: an unknown name and another account's workspace both answer 403 with one text (the item said 404 for unknown), so the answer does not tell whether another account has the workspace. Frontend follow-up: each tab sends `X-Workspace`. !51
- **B5.6** (X-03, decisions 13, 32-35): `/token` also returns `refresh_token`, `expires_in` and `refresh_expires_in`; `POST /token/refresh` rotates and `POST /token/logout` (204) revokes, the token in the JSON body. In-memory refresh tokens are random, stored as SHA-256 hashes in `refresh_tokens.json` beside `WORKSPACE_PATH` (8 h each, 7 days per sign-in; reuse, a disabled or removed account ends the sign-in); Keycloak's are passed through and the realm import turns on rotation. Deviation: a refresh-token file that cannot be written leaves `/token` with an access token only (refresh 503). MR !52.
- **B6.1** (owner's local test, 2026-12-10): the SPARQL query templates (`kg_connector.py`, `QUERY_DIR`) and `config.cfg` (`PATH_TO_CONFIG`) are found from the package folder, so the backend started from the repository root no longer answers 500 on every graph query; no other working-directory-relative read of a shipped file was found, operator paths unchanged. The tests' `chdir` workarounds are removed; README notes any working directory works, AGENTS.md runs with uv instead of poetry. !53
- **B6.2** (owner's local test, 2026-12-10; B4.2's logging rules): a user's file vault (`vault_<username>.properties`) is logged as `user vault of account <account_ref>`, also in the permission warning of `read_private_file` (new `log_name`); the global vault still logs its path. `account_ref` moved to `util/log.py` (still importable from `workspace_service`). The HashiCorp URL is logged through `redact_url` (it may carry proxy credentials); the HashiCorp, workspace and refresh-token log lines named no username (tested); `VaultFileError`'s text still names the path but is never logged (types only). !54
- **B6.3** (BE-72, decision 10 in full): `DELETE /kg/node` of an asset or `PropertyCollection` also follows inline (blank-node) collections at any depth; the named properties listed through them that nothing else refers to go with their cleanup, and the inline nodes reached go once nothing that stays refers to them. Deviation from B5.4: after every runtime stop and offer withdrawal, the graph delete is one update request (fresh per-delete mark, unmark of what something staying refers to, then the deletes), so a failure leaves all or nothing stored. !55
- **B6.4** (B3.10's follow-up, BE-60): `update_node` (`POST /kg/node`) resolves a node stored with several classes as loading does (`most_specific_mapped_class` in `rdf_model.py`, shared with `mapped_class_uri`: a mapped class, the most specific), not by the first class the graph returns; the class guard of the write (B3.8) uses that class. A node of unmapped classes only still answers 422. Deviation from B3.10: of unrelated mapped classes the smallest IRI wins (was the first stored, which GET and PATCH could see in different orders), and a literal `rdf:type` value is no class (`get_class_uri_by_uri.sparql` filters IRIs). !56
- **B6.5** (B5.3's follow-up, BE-69, decision 7): `POST /kg/node` checks a connection's `host` as `POST /kg/connection` does (`_check_connection_host`: an MQTT or PostgreSQL host is a host name or address), with every type it has after the update, and every host it then has (the stored values, `SINDITKGConnector.stored_values`, replaced, added to with `overwrite=false`, or cleared by `null` as `update_node` does), so a new type is also checked with the stored hosts it keeps. 422 before anything is written; a node that is not a stored connection has its host checked as before. !57
- **B6.6** (B3.3's follow-up, BE-18): `POST /kg/node` also rebuilds the invoker of an AI deployment or inference property whose setting it changes (`update_deployment_invoker`/`update_inference_property_node` with `replace=True`, the caller's workspace and vault, as the AI create routes do); a deployment's properties are attached to its new invoker. `deploymentDescription` and `isActive` count as descriptive; a refused `endpointUrl` still answers 422 before anything is written. Beyond the step (review round 1): a rebuild that failed after the write is done by the next update of the node, also an unchanged one (also for connections and properties); `/ai_inference/refresh` reads each inference property again under the registry lock. !58
- **B6.7** (B3.10's follow-up, decision 36): `limit` on `/kg/nodes`, `/kg/nodes_by_type`, `/kg/advanced_search_node`, `/kg/relationship`, the AI lists and `/dataspace` is at most 1000 (`Limit` in `api/paging.py`); a larger one answers FastAPI's 422 and reads nothing. The bundled frontend asks for at most 1000 per page (its live-values page is exactly 1000), so it needs no change. No deviations. !59
- **B6.8** (B3.4a's follow-up, B2.4's lock order): `DELETE /dataspace/publish`, `POST /dataspace/sync` and `POST /dataspace/test_connection` run under `@one_write_per_workspace`, before the dataspace lock, as publish and the management routes do; the connection test writes `isActive` and may start the connector, so it is a write. These three and publish load the workspace's dataspaces under the lock, no longer in their dependency before it (review round 1: loading can start a connector, which writes its status and syncs offers). Tests: each waits while another write of its workspace holds the lock and not for another workspace's. No deviations. !60
- **B6.9** (B2.2's follow-ups, noted again in B3.11): the AI registry lock is held only while the registries change; a replaced or removed invoker is taken out under it and retired (a property invoker waits only for its own result being stored, `_store_lock`) and stopped after it, so a slow result write or model call holds up no AI change of another property or workspace; the successive invokers of one property share a store lock, so an older result never lands after a newer one, and a retired invoker sends no inputs it read meanwhile to a model (review round 1). Requests of one deployment run one at a time under its ticket's lock, of one inference property under `KeyLocks`; reads, vault lookups and starts run outside the registry lock. The AI create routes (for a named node) and `POST /kg/node` build from the node as stored when the update runs (`reload=True`), and so does the deployment a property refresh builds, so of two racing saves the later settings run. A hanging model call already held up nothing since B3.11 (tested). !61
- **B6.10** (B6.4's follow-up): the class checks of a save (`save_node(overwrite=True)` and `NodeExists.replaceable`, `_replaceable_as`) compare the body's class with the class loading uses of a node stored with several classes (`most_specific_mapped_class` in the node, relationship or dataspace mapping its classes belong to), not with the first class the store returns; a node of unmapped classes only is compared with its smallest class IRI (was the first). Beyond the step (review round 1): a URI with mapped classes of more than one of those mappings is never replaced (409, `replaceable` false). X-01 and decision 3 unchanged. !62
- **B6.11** (B6.7's follow-up, decision 37): `depth` on `/kg/nodes`, `/kg/nodes_by_type`, `/kg/advanced_search_node`, the AI lists and `GET /kg/node` is at most 5 (`Depth` in `api/paging.py`, defaults unchanged); a larger one answers FastAPI's 422 and reads nothing. `/kg/relationship` and `/dataspace` take no `depth`; the callback's ignored `depth` and the AI single-node routes (`/ai_inference/property`, `/ai_deployment/deployment`) are left as they were. The bundled frontend sends at most 3. Decisions 38 and 39 recorded. !63
- **B6.12** (B6.11's follow-up, decision 37): `GET /ai_inference/property` and `GET /ai_deployment/deployment` take `depth` at most 5 as well (`Depth`, defaults 2 unchanged); 6 answers 422 and reads nothing. No other route takes an unbounded `depth` (the callback's ignored one stays); the test now fails for any new unbounded one. Decision 37's row names both routes. !64
- **B6.13** (owner request, decisions 40-42): `DELETE /vault/secret` deletes a secret from the caller's own vault, the path in the JSON body as for store (checked with `check_secret_path`, 400; query only or no body 422), `{"result": true}`; a path not stored answers 404 for both vaults (`SecretNotFound`, a `LookupError` naming no path; HashiCorp reads the metadata first), and a secret nodes still name is deleted anyway. Error mapping and logging as store (no path, no username); a file vault that cannot be written keeps the secret (a folder sync failing after the file was replaced answers 500 with the secret gone, as store). Beyond the step (review round 1): HashiCorp deletes of one path run one at a time in a backend process, so of two one answers 404. No deviations. !65
- **B6.14** (frontend retest 2026-12-11, decisions 43, 44): docs only. Decisions 43 (per-node failure reasons on unpublish and sync after CHECKPOINT EDC, B3.4c) and 44 (in-memory access tokens stay valid until they expire, at most 30 minutes, after logout: a known limit) recorded; README (*Refresh tokens*) and AGENTS.md describe the limit and that Keycloak checks every request's token through `userinfo` (`KeycloakAuthService.verify_token`, checked in the code), so new requests are refused once its logout has ended the session; a `/kg/stream` already open is not checked again (either authentication). Beyond the item (review round 1): the README's reuse point says that a reused refresh token revokes the sign-in's refresh tokens only. No deviations. !66
