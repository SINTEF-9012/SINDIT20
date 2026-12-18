# AGENTS.md - SINDIT Digital Twin Framework

## Project Overview
SINDIT (SINTEF Digital Twin) is a Python-based digital twin framework developed by SINTEF. It provides a semantic knowledge graph backend for managing digital twin assets, their properties, and connections to various data sources. The framework exposes a REST API for interacting with the knowledge graph and supports real-time data streaming from IoT devices and databases.

**Version:** 2.4.1
**Python:** 3.11 - 3.12
**License:** MIT
**Repository:** https://github.com/SINTEF-9012/SINDIT20

## Architecture Overview

### High-Level Components
```
┌─────────────────────────────────────────────────────────────────┐
│                        FastAPI REST API                         │
│  (Authentication, KG Endpoints, Vault, Workspace, Dataspace)    │
├─────────────────────────────────────────────────────────────────┤
│                    Knowledge Graph Layer                        │
│         (RDF Models, SPARQL Queries, Graph Models)              │
├─────────────────────────────────────────────────────────────────┤
│                    Connector Layer                              │
│     (InfluxDB, MQTT, S3, PostgreSQL - Observer Pattern)         │
├─────────────────────────────────────────────────────────────────┤
│                    Persistence Layer                            │
│              (GraphDB, Vault, Workspace)                        │
└─────────────────────────────────────────────────────────────────┘
```

### Technology Stack
- **API Framework:** FastAPI with uvicorn
- **Knowledge Graph:** GraphDB (RDF triple store)
- **Data Modeling:** RDFLib with Pydantic models
- **Authentication:** OAuth2 (in-memory or Keycloak)
- **Connectors:** InfluxDB, MQTT, S3/MinIO, PostgreSQL
- **Secret Management:** File-based vault or HashiCorp Vault

## Directory Structure

```
sindit/
├── src/
│   ├── sindit/                      # Main package
│   │   ├── api/                     # FastAPI endpoints
│   │   │   ├── api.py               # FastAPI app initialization
│   │   │   ├── kg_endpoints.py      # Knowledge graph CRUD operations
│   │   │   ├── kg_relationship_endpoints.py
│   │   │   ├── authentication_endpoints.py
│   │   │   ├── workspace_endpoints.py
│   │   │   ├── vault_endpoints.py
│   │   │   ├── dataspace_endpoints.py
│   │   │   ├── connection_endpoints.py
│   │   │   └── metamodel_endpoints.py
│   │   ├── authentication/          # Auth implementations
│   │   │   ├── authentication_service.py  # Base auth interface
│   │   │   ├── in_memory.py         # File-based auth
│   │   │   ├── keycloak.py          # Keycloak integration
│   │   │   └── workspace_service.py
│   │   ├── common/
│   │   │   ├── semantic_knowledge_graph/
│   │   │   │   ├── rdf_model.py     # Base RDF/Pydantic model
│   │   │   │   ├── SemanticKGPersistenceService.py
│   │   │   │   └── GraphDBPersistenceService.py
│   │   │   └── vault/
│   │   │       ├── vault.py         # Secret management
│   │   │       └── token_renewal.py # HashiCorp Vault token renewal
│   │   ├── connectors/              # Data source connectors
│   │   │   ├── connector.py         # Base Connector/Property classes
│   │   │   ├── connector_factory.py # Factory pattern implementation
│   │   │   ├── connector_influxdb.py
│   │   │   ├── connector_mqtt.py
│   │   │   ├── connector_s3.py
│   │   │   ├── connector_postgresql.py
│   │   │   ├── property_influxdb.py
│   │   │   ├── property_mqtt.py
│   │   │   ├── property_s3.py
│   │   │   ├── property_postgresql.py
│   │   │   └── setup_connectors.py
│   │   ├── knowledge_graph/
│   │   │   ├── graph_model.py       # Domain models (Asset, Property, Connection)
│   │   │   ├── relationship_model.py
│   │   │   ├── dataspace_model.py
│   │   │   ├── kg_connector.py      # KG operations (CRUD, queries)
│   │   │   └── queries/             # SPARQL query templates
│   │   ├── dataspace/
│   │   │   └── connector_dataspace.py
│   │   ├── util/
│   │   │   ├── log.py
│   │   │   ├── environment_and_configuration.py
│   │   │   ├── datetime_util.py
│   │   │   └── client_api.py
│   │   ├── environment_and_configuration/
│   │   │   ├── config.cfg
│   │   │   ├── dev_environment_backend.env
│   │   │   └── docker_environment_backend.env
│   │   ├── run_sindit.py            # Application entry point (`serve()`; a checkout or the image)
│   │   ├── cli.py                   # The package's command `sindit` (B11.1)
│   │   ├── initialize_kg_connectors.py
│   │   ├── initialize_vault.py
│   │   └── initialize_authentication.py
│   └── tests/                       # Test suite
├── README.md                        # What SINDIT is, quick start, install options table, development (B9.4)
├── CHANGELOG.md                     # Changes with upgrading notes (newest first; `## Unreleased` on top)
├── docs/                            # Reference: install.md (every install option, add-ons), configuration.md,
│                                    # api.md (Using the API), operations.md (accounts, vault and workspace files)
├── examples/                        # API scripts: seed_nordic_test_lab.py (load demo data), s3_upload_via_api.py
├── GraphDB/                         # GraphDB Docker configuration
├── keycloak/                        # Keycloak configuration
├── docker-compose.yaml              # GraphDB, Keycloak, backend, frontend (profiles)
├── .env.example                     # Compose settings; copied to the git-ignored .env
├── scripts/check-compose-config.sh  # Renders every Compose option (CI job compose-config)
├── setup.sh                         # One-command Docker setup (B9.2): .env, Vault, start, first user
├── Dockerfile
├── pyproject.toml                   # Project and dependency configuration (uv); what the package ships
├── README.pypi.md                   # The package's PyPI page (absolute links)
└── .gitlab-ci.yml                   # CI/CD pipeline
```

## Core Concepts

### 1. RDF Model System (`common/semantic_knowledge_graph/rdf_model.py`)
The `RDFModel` base class combines Pydantic validation with RDF serialization:
- Extends Pydantic `BaseModel` for data validation
- Provides `rdf()` method for turtle serialization
- `deserialize()` for loading from RDF graphs
- Handles circular references and nested objects
- Maps Python types to XSD datatypes; `reverse_to_type()` converts a value to an XSD datatype matched by exact URI (or a Python type), keeps dicts and lists as they are and falls back to text; `typed_literal()` gives a converted value as a literal of the declared datatype (property value writes in `connectors/connector.py`) (BE-56)
- Every subclass maps `label` to `rdfs:label` when it is defined (`__pydantic_init_subclass__`), so `update_node` sees it before any instance exists (BE-59)

### 2. Domain Models (`knowledge_graph/graph_model.py`)
Core entities representing digital twin concepts:

- **`SINDITKG`** - Root knowledge graph container
- **`AbstractAsset`** - Base class for physical/virtual assets
- **`Connection`** - Data source connection configuration
- **`AbstractAssetProperty`** - Base property class
- **`DatabaseProperty`** - Properties backed by database queries
- **`StreamingProperty`** - Real-time streaming properties (MQTT)
- **`TimeseriesProperty`** - Time-series database properties (InfluxDB)
- **`S3ObjectProperty`** - Object storage references
- **`PropertyCollection`** - Grouped properties
- **`File`** - File references (deprecated, use S3ObjectProperty)

### 3. Relationship Models (`knowledge_graph/relationship_model.py`)
Predefined relationship types between assets:
- `ConsistOfRelationship`, `PartOfRelationship`
- `ConnectedToRelationship`, `DependsOnRelationship`
- `DerivedFromRelationship`, `MonitorsRelationship`
- `ControlsRelationship`, `SimulatesRelationship`
- `UsesRelationship`, `CommunicatesWithRelationship`
- `IsTypeOfRelationship`

### 4. Connector System (`connectors/`)
Observer pattern implementation for data source integration:

**Base Classes:**
- `Connector` - Observable that manages property observers
- `Property` - Observer that receives updates from connectors

**Implementations:**
- `InfluxDBConnector` - Time-series database queries
- `MQTTConnector` - Real-time message streaming
- `S3Connector` - Object storage with presigned URLs
- `PostgreSQLConnector` - Relational database queries

**Factory Pattern:**
- `connector_factory` - Creates connector instances by type
- `property_factory` - Creates property instances by type

### 5. Knowledge Graph Connector (`knowledge_graph/kg_connector.py`)
`SINDITKGConnector` provides high-level KG operations:
- `load_node_by_uri()` - Load single node with depth traversal
- `load_nodes_by_class()` - Paginated loading by type
- `save_node()` - Create/update nodes
- `delete_node()` - Remove nodes
- `update_node()` - PATCH: replaces the values of the given keys as stored when the update runs; a nested node with a uri is only linked (its own triples are left alone); a node with several classes is updated as the class loading uses (`mapped_class_uri`: a mapped one, the most specific); writes nothing if the node no longer has that class (BE-35, BE-36, B6.4)
- `update_node_values()`, `add_node_values()`, `remove_node_values()`, `set_node_flag()`, `set_connection_status()` - Background writers (property values, AI results, connection/deployment/dataspace status) and publish/unpublish (members of a dataspace's published list) write only their own values in one update, never a whole node they loaded, so edits made meanwhile are kept (BE-23). A property value is written only while the data type it was converted with is stored
- `find_node_by_attribute()` - Advanced search
- `get_relationships_by_node()` - Load relationships
- Named graph support: `for_graph(graph_uri)` returns a connector bound to one workspace graph for its whole life (its `set_graph_uri()` raises). Code that works on a workspace gets such a connector passed to it (`kg_connector`, required on the setup functions). The shared `sindit_kg_connector` is the root: it has no workspace graph, no login changes it, and a workspace query on it raises `NoWorkspaceGraph`; it makes bound connectors and runs the global queries (units, data types, node and relationship types, the named-graph list) (BE-01, decision 26)

### 6. API Endpoints
All endpoints require OAuth2 authentication token.

**Errors (BE-32, BE-33):** a route that catches an exception answers `api_error(e, action)` (`api/errors.py`), and `install_error_handlers` (an ASGI middleware inside CORS) gives the same JSON answers for any exception nobody caught: a fixed `detail`; the log has a fixed action label, the status and the exception types (where the innermost was raised), at DEBUG their traceback frames, never the exception texts (they can quote what the caller sent). `NodeExists` 409, `InvalidNode` 422 (the fields, from `update_node`), `InvalidSparqlValue` 422, `NodeNotFound` and `UnknownNodeClass` (`rdf_model.py`) 404, `GraphDBTimeoutError` 504, `GraphDBQueryError` 503, `EDCAssetOwnedElsewhere` 409, `EDCManagementClientError` 502, `requests.RequestException` 503, anything else 500; the cause chain is followed, so a plain `Exception` the KG connector raised while handling a GraphDB error is still 503. `GraphDBPersistenceService.graph_update` raises `GraphDBQueryError` on an HTTP error or no response, as `graph_query` does. `save_node(overwrite=True)` over a node of another class raises `NodeExists(replaceable=False)`. `InferenceFailed` keeps its own status and message (`/ai_inference/invoke`). Keycloak (`authentication/keycloak.py`): refused credentials or tokens (401, 400, 403 from Keycloak) answer a generic 401; an unreachable or failing Keycloak, one that refuses the backend's client (`invalid_client` ...) or accepts a token without a (non-blank) username answers 503; usernames are not logged. The vault routes answer 503 when HashiCorp Vault cannot be reached (`requests.RequestException`, handled before the file-storage `OSError`).

**Knowledge Graph (`/kg/*`):**
- `GET /kg/nodes` - List all nodes (paginated)
- `GET /kg/nodes`, `/kg/nodes_by_type`, `/kg/advanced_search_node` and the AI and relationship lists page (`skip`/`limit`) over nodes with a loadable class only (a `VALUES` list from the class mapping, `_class_values` in `kg_connector.py`, checked apart from the requested type), so only the last page is short; `limit` is at most 1000 on every paged list route, `/dataspace` too (`Limit` in `api/paging.py`; a larger one answers FastAPI's 422, not capped: B6.7, decision 36); `depth` at most 5 on those that take one, on `GET /kg/node` and the AI single-node routes (`/ai_inference/property`, `/ai_deployment/deployment`) (`Depth`, same file; defaults unchanged; B6.11, B6.12, decision 37; the callback's ignored `depth` is not bounded); a node without a class in the mapping (also one only of a class extending a mapped one) is not listed, and a node with several classes is loaded with a mapped one, the most specific, of unrelated ones the smallest IRI (`mapped_class_uri` in `rdf_model.py`, also for `/kg/node`, nested nodes and `POST /kg/node`; a literal `rdf:type` is no class) (BE-60)
- `GET /kg/node` - Get node by URI
- `POST /kg/asset`, `/kg/connection`, `/kg/timeseries_property`, etc. - Create entities. They only create (X-01, decision 3): a URI with any triple in the workspace, also of a node sent in full inside the body (not a `{"uri"}` reference), answers 409 and nothing is saved or started, unless `overwrite=true` (query) replaces it. `SINDITKGConnector.check_new` and `save_node(node, overwrite=False)` raise `NodeExists` (`replaceable` false for a node of another class: of several stored classes, the one loading uses; never replaced when its mapped classes belong to more than one of the node, relationship and dataspace mappings: `_replaceable_as`, B6.10); check and write run under the workspace write lock (one backend process per repository); `api/create_only.py` has the parameter and the 409. Same for `POST /dataspace/management`; the AI create routes and `POST /kg/relationship` still replace.
- `POST /kg/node` - Update a node (PATCH-style). If it changes the stored value of a setting of a connection, property, AI deployment or AI inference property (any key but `label`, descriptions, `propertyName`, `propertySemanticID`, `propertyUnit`, values, status: `_DESCRIPTIVE_KEYS` in `kg_endpoints.py`; `update_node(changed_keys=...)` reports what changed), the node's runtime is rebuilt from the stored node in the caller's workspace, as its create endpoint does (BE-18; an AI node's invoker with `update_deployment_invoker`/`update_inference_property_node`, `replace=True`, `reload=True`, owner's vault, a deployment's properties attached to its new invoker, B6.6; a rebuild that failed after the write is done by the next update of the node, also an unchanged one: `_unrefreshed`); a changed S3 object reference clears the old URL in the same graph update (`clear_when_changed`). Nested nodes in the body are not refreshed. An MQTT property without a topic gets no runtime; a topic filter no attached property uses any more is unsubscribed
- `DELETE /kg/node` - Delete by URI. An asset (`assetProperties`) or `PropertyCollection` (`collectionProperties`) takes the named properties of a known class it lists, directly or through inline (blank-node) collections at any depth, that no other node of the workspace refers to (`SINDITKGConnector.properties_owned_by`: links and relationships from `referrers`, links from blank nodes and inline AI properties' `inputMapping`s from `inline_links`, named AI `inputMapping`s from `input_mapping_users`; a dataspace's published list and a relationship with another end deleted with it don't count; nodes that only refer to each other go together), each with its own cleanup, and the inline property collections reached that way (`InlineLinks.deleted_with`); other blank nodes stay as they are. All dataspace lists are read once, then every node's runtime is stopped and its offer withdrawn, then one update request deletes everything (`delete_with_owned`: marks the inline nodes with a mark of its own, unmarks those something staying refers to, deletes the named nodes and the marked ones), then the runtimes are stopped again, also when it fails; a failed delete is finished by a retry (BE-72, decision 10)
- `DELETE /kg/relationship` - Deletes relationships only: 404 for a URI without a class, 422 for a node of another class (`SINDITKGConnector.stored_classes`) or an invalid URI; `SINDITKGConnector.delete_relationship` deletes the relationship's triples and the triples referring to it, only while it has a relationship class (`delete_relationship.sparql`). A relationship has no runtime and is never published, so it has no other cleanup (BE-34)
- `GET /kg/stream` - A stream of JSON chunks (not SSE), one per new value of a streaming, timeseries or AI inference property. It ends when the server begins to shut down (`api/shutdown.py`, marked by `run_sindit.Server`, which `serve()` runs with `run_server`), also during a GraphDB read (`call_unless_shutting_down`: a daemon thread, not waited for; at most `STREAM_READ_LIMIT` reads at once, a slot freed when its read returns); one still running `STALLED_STREAM_GRACE` seconds later (a client that stopped reading) is cut (`StreamUntilShutdown`), and the server drops the connections of streams that ended during the shutdown, cut or finished, while their buffered data are not taken (by the peer address `KeepPeer`, the outermost middleware, keeps before proxy headers; other connections are left alone). uvicorn waits for open responses before the app's shutdown handlers run, so Ctrl+C or SIGTERM with a stream open waited for ever (B11.2)
- `GET /kg/advanced_search_node` - Search with filters
- The node routes (`/kg/node`, `/kg/nodes`, `/kg/nodes_by_type`, advanced search) answer with one union of every node class, `AnyNode` in `kg_endpoints.py`; a class added to `NodeURIClassMapping` goes there too

**Health:** `GET /health/live` is always 204; `GET /health/ready` (plain `def`) is 204 when GraphDB answers `ASK {}` with a SPARQL JSON `true` within `READY_TIMEOUT` (5 s), else 503 (`SINDITKGConnector.is_ready`, BE-77). At most one probe is in flight (`_ReadyProbe`, a daemon thread; one `requests` call with the `GRAPHDB_TIMEOUT` inactivity timeout, its body read for at most `GRAPHDB_TIMEOUT` in all); a check while an earlier probe still runs answers 503 without starting another. Known limit (decision 28): any peer that keeps the probe busy (response headers trickled forever, or a body that never decodes to a byte) keeps it alive past `GRAPHDB_TIMEOUT` (per-read), and readiness answers 503 meanwhile.

**Workspace (`/workspace/*`):** Multi-tenant workspace management
- A workspace graph URI is `<KG_NS><graph_name(username)>/<workspace>`; `graph_name` (`authentication/workspace_service.py`) replaces every character other than a letter, digit or `-` with `-`, so distinct usernames can share it. The account that first gets a workspace owns the name (`graph_name_owners`, derived from the registry, no stored field); `WorkspaceService` refuses any other account with `UsernameCollisionError`, checked under the registry lock, and `get_current_active_user` answers 403 on every route (BE-13, decision 5). Logs name refused accounts by `account_ref` (SHA-256 prefix), never by username.
- The workspace of a request (X-06, decision 12): `get_request_workspace` uses the workspace the `X-Workspace` header names (one of the caller's workspace URIs, stored or effective, matched whole first, else a name as in `/ws/switch`; URIs as sent, then percent-decoded (UTF-8); names decoded only: `WorkspaceService.find_workspace`, which creates nothing and leaves the current workspace), else the current one (`get_current_workspace`). A header naming none of the caller's workspaces answers 403 with one text (`UNKNOWN_WORKSPACE`) whether unknown or another account's. `RequestWorkspace.record` is the stored workspace; `GET /ws/get` returns it. The write lock and the refresh status key on `workspace.uri`, so they follow the header. Every answer has `Vary: X-Workspace` (`VaryOnWorkspace` in `api/network_access.py`).
- `POST /ws/switch` takes an optional query `create_only` (default false): a name the account already has (`workspace_key`) answers 409 with a fixed `detail` (`WORKSPACE_EXISTS`), nothing created or switched; `create_workspace(create_only=True)` raises `WorkspaceExists`, checked and created under the registry lock (B8.2). Its login dependency is `get_request_account` (refuses as `get_request_workspace` does, creates no `DefaultWorkspace`); without `create_only` the route reads the current workspace first, as before.
- `DELETE /ws/workspace` (B10.1, decisions 49-50) takes `{"workspace"}` in the JSON body (matched as `X-Workspace`; 404 `WORKSPACE_NOT_FOUND` for none of the caller's); login `get_request_account`; `DefaultWorkspace` 409, a graph not the workspace's own (`WorkspaceService.check_deletable`: not `<KG_NS><graph_name>/<its name>`, or another stored workspace of any account selects it) 409, a refresh of it running 409 (`reserve_refreshes` in `connection_endpoints`). Under the write lock of the workspace deleted (`@one_write_per_workspace(refuse_deleted=False)`), after its startup loading: `close_workspace` (`util/runtime_registry.py`: every registry refuses to install a runtime whose bound KG connector's workspace is gone, `workspace_gone`: its graph closed, or created again since, a newer `workspace_generation` than the one `for_graph` stamped, bound under the registry lock where the workspace is looked up (`WorkspaceService.selecting`); a stale request, refresh or load changes and records nothing; checked under the registry's own lock; `one_write_per_workspace` answers 403 `UNKNOWN_WORKSPACE` for a write that waited behind the delete; the dataspace loaders record nothing for a closed graph), then `stop_workspace_connectors`, `stop_workspace_invokers`, the S3 poller's `unregister_workspace`, `take_down_workspace_dataspaces` (each as `take_down_dataspace`, raises as GraphDB did before anything if the list cannot be read; they stay not started until `forget_workspace_dataspaces` after the delete, or `reconcile_dataspace` after a failure), `drop_workspace_graph` (`drop_graph.sparql`), `WorkspaceService.delete_workspace` (decision 50: `DefaultWorkspace` current, created if missing, in the same registry change). A failure while the workspace is still listed reopens the graph (`reopen_workspace`); a retry finishes. `create_workspace` (and the `DefaultWorkspace` the delete creates) calls `new_workspace`: reopens the graph with a new generation. Answers the current `Workspace`.
**Vault (`/vault/*`):** Secret management. `POST /vault/secret` takes `secret_path` and `secret_value` in the JSON body only; query parameters are ignored (the deprecated query form is removed, BE-71); optional `create_only` (default false): a stored path answers 409 with a fixed `detail` (`SECRET_EXISTS`) and is kept, checked and written in one step (`storeSecret(create_only=True)` raises `SecretExists`: the file vault under its lock, HashiCorp KV v2 `cas=0`; B8.1). `DELETE /vault/secret` takes `{"secret_path"}` the same way and deletes from the caller's own vault: 400 for an invalid path (`check_secret_path`), 404 when not stored (`SecretNotFound` from `FsVault` and HashiCorp, which reads the metadata first), deleted even while nodes name it (B6.13, decisions 40-42)
- Each user has their own vault (`vault_service.get_vault(username)`). Secret paths on a user's nodes (connections, dataspaces, AI deployments) are resolved with `resolve_user_secret(username, path)` from `initialize_vault.py`: the owner's vault only. Without a username it raises `VaultOwnerRequired`; a path not in that vault raises `UnresolvedSecret`, and the connector is not started. A failed dataspace rebuild leaves no connector and marks the dataspace inactive; a failed connection or AI deployment replacement stops the instance it would replace (in the same workspace) and marks it not connected or inactive; its properties wait and are attached again when the connection or deployment is built again (B2.2). A bulk refresh skips the properties of connections it could not build. The global vault (`secret_vault`) holds server secrets (the token signing key) and is never used for user paths. Secret paths follow `check_secret_path` in `common/vault/vault.py` (no empty, `.` or `..` segments, also percent-encoded; no backslash or control character), and usernames naming a vault `check_vault_owner` (one segment); both raise `InvalidSecretPath`. HashiCorp Vault checks every path before a request; the file vault checks on store only, so older keys stay readable. With HashiCorp Vault, a user's `listSecretPaths` lists the user's prefix recursively and returns paths relative to it.
**Connection refresh (`/connections/refresh`, `/connection/refresh`, `/property/refresh`):** queue a refresh in the caller's current workspace and answer at once. One refresh runs per user and workspace (`_refreshes_running` in `api/connection_endpoints.py`); another of the same user in that workspace answers 409, other users and workspaces are not affected (BE-57). The single-item routes answer 404 before queuing anything unless the URI is a connection (property) of the caller's workspace. `GET /connections/refresh/status` (`{"status": "running"|"idle", "running": bool}`) reports the caller's refresh in their current workspace: running until the connection updates and starts (an MQTT start until the broker's answer is written: `Connector.handshake`; a refused CONNACK sets `isConnected` false) and property updates it queued, or found under way and relied on, have ended. A connector's start stays reserved (`start_lock`) until its handshake has ended, so a refresh meanwhile waits instead of restarting it; connection and property updates stay listed (`_connection_updates`, `_property_updates`) until they and their work have ended, for a refresh that finds them under way (`collect_queued_work` in `setup_connectors`, waited for through future callbacks, no thread held); the client polls it, then reads the nodes again (`isConnected`) (X-05).
**Connections at startup (B7.1):** when the app starts, `_start_connections_at_startup` (`api/connection_endpoints.py`) starts the connections and properties of every stored workspace (`WorkspaceService.stored_workspaces`, refused accounts left out) in the background: `start_all_connections` in `setup_connectors`, `STARTUP_WORKERS` workspaces at a time, each bound with `for_graph`, through `initialize_connections_and_properties(replace=False, async_start=True)` with the owner's username (owner's vault, outbound policy, tickets as a refresh); nodes are read page by page after the last URI read (`load_nodes_by_class_after`, for refreshes too), and `stop` (shutdown) ends the reading. A default refresh does not restart a connector found connected once its start is reserved (`unless_connected`). A workspace that fails is logged by `account_ref` and left to the refresh routes; nothing is retried. `startup_loading(graph)` is a future resolved when a workspace's loading has returned; a refresh of that workspace (all three routes) answers as before and awaits it on the event loop before it runs, so it starts nothing twice (with `replace=true` it then restarts, as asked). At shutdown, `_stop_connectors` runs `stop_all_connectors` (`setup_connectors`, in a worker thread): every registered connector is taken out of the registry under a ticket, retired (no status write) and stopped through its own `stop`, its properties kept as orphans as for a replaced connection (`_retire_connector`); no connector starts until the next startup (`_shut_down`, cleared by `allow_connector_starts`), and a start under way then stops its connector again when it returns, also after a later startup (B7.3). A connector taken out of the registry (deleted, replaced, its workspace deleted, shutdown, a start no longer current) whose own `stop` raises is kept in `_failed_stops` (by registry key; retired, never attached again) and `retry_failed_stops` calls its `stop` again at the next refresh of its workspace (all three routes, and the startup loading), at the workspace's delete (`stop_workspace_connectors`) and at shutdown (which first waits up to `SHUTDOWN_RETRY_WAIT` for retries under way; a retry it stopped waiting for is handed the last try, `_handed_over`), until a stop of it returns, a retry's or another teardown's (B12.2); no lock is held during a stop.
**AI inference (`/ai_inference/*`):** `AIModelInvoker` (one per deployment) polls each attached `AIInferencePropertyInvoker` at the property's `updateInterval` (`update_interval_of`, read again on every poll; default 60 s), not one interval for the deployment (BE-41); polls run in the invoker's pool (`POLL_WORKERS`), without `observers_lock`, one at a time per property. A step that stores no result raises `InferenceFailed` (status code and generic message) when run with `raise_errors` (on-demand `POST /ai_inference/invoke`, which answers that status and returns the result read back under the invoker's `status_lock`) and is only logged in a poll (BE-40).
**Dataspace (`/dataspace/*`):** Data sharing configuration (EDC)
- A dataspace belongs to the caller's current workspace: `POST /dataspace/management` stores that workspace in `sinditWorkspaceUri` and ignores a client value. The dataspace routes read and write that workspace's graph (`SINDITKGConnector.for_graph`), as do the dataspace connectors.
- `GET /dataspace/node` is the EDC data-plane callback. It needs no user token, only the dataspace's callback key (`X-Api-Key`, from the owner's vault at `sinditCallbackKeyPath`). It serves only nodes in the dataspace's published list (`dataspaceAssets`, managed by `POST`/`DELETE /dataspace/publish`) at depth 1, and returns 404 for anything else. `depth` is deprecated and ignored.
- `GET /dataspace/catalog` returns the dataspace's EDC assets without callback-key fields (`authCode`, `authKey`). EDC error bodies are neither logged nor returned.
- Only assets and properties are offered (`PUBLISHABLE_CLASSES` in `dataspace/connector_dataspace.py`: `AbstractAsset`, `AbstractAssetProperty` and its subclasses, the frontend's publish list; `is_publishable`, and `publish_node` raises `NotPublishable`): publish answers `not publishable` for any other node, sync withdraws the offers of such a node listed from before (`not publishable` in `failed`; it stays listed), and the callback answers 404 for it (B8.3).
- `POST /dataspace/publish` validates every URI (absolute IRI, node in the workspace) before anything is stored, lists only nodes the EDC accepted, and returns `failed` (URI to reason; an EDC asset another dataspace or workspace owns is `OWNED_ELSEWHERE`, as in sync and unpublish, B3.4e). `DELETE /dataspace/publish` and `POST /dataspace/sync` also return `failed` (URI to a fixed reason: the constants in `dataspace/connector_dataspace.py`, never EDC texts), with 200 also when nodes fail (B3.4c). It, `DELETE /dataspace/publish`, `POST /dataspace/sync`, `POST /dataspace/test_connection` (it writes `isActive` and may start the connector), `POST /dataspace/management` and `DELETE /dataspace/management` hold the workspace write lock (`@one_write_per_workspace`) before the dataspace lock, and load the workspace's dataspaces only under it (B6.8); an outcome they cannot establish is left to a resync (`reconcile_dataspace`). `DELETE /dataspace/management` does not load the workspace's dataspaces: it stops a registered connector, withdraws the dataspace's offers (`take_down_dataspace`, `DataspaceConnector.withdraw_offers`; a withdraw-only connector with the management key when none runs; agreements never deleted), then deletes the node (BE-20, BE-63).
- At startup the dataspace connectors of every stored workspace are started (`_start_dataspaces_at_startup` in `api/dataspace_endpoints.py`, `start_all_dataspaces` in `dataspace/setup_dataspace.py`), so the callback works before the owner sends a request (BE-21): in the background, `STARTUP_WORKERS` workspaces at a time (`WorkspaceService.stored_workspaces`, refused accounts left out), each bound with `for_graph`, secrets from the owner's vault, node URIs read page by page after the last one read (`get_uris_by_classes_after.sparql`). A workspace whose nodes cannot be read, or with a dataspace that did not start or whose EDC was not reached or initial sync failed, is tried again after each of `STARTUP_RETRY_DELAYS`; running connectors are kept. A callback that arrives before its workspace's first attempt has ended (without `workspace_uri`: before every workspace's) waits for it (`CALLBACK_STARTUP_WAIT`), then answers 503 with `Retry-After` if it is still starting; without `workspace_uri`, a dataspace URI that several workspaces run is resolved by the callback key, never by registration order, and not at all (503) while a workspace's dataspaces could not be listed or one with that URI did not start (`dataspace_ownership_unknown`). Starting, replacing, syncing, publishing, unpublishing, saving and deleting one dataspace hold its own lock (`dataspace_lock`); the registry lock is never held during I/O; the dataspace routes are sync (`def`), so waiting for that lock does not block the event loop. `GraphDBPersistenceService.graph_query` raises `GraphDBQueryError` on an HTTP error or no response instead of returning the error body. A request loads its workspace's dataspaces as a fallback: again on the next request after a failed node read, after `LAZY_RETRY_INTERVAL` when a dataspace did not start.
- EDC asset ids are `edc_asset_id(node_uri, dataspace_uri, workspace_uri)` (`dataspace/edc_mapping.py`, decision 4); the contract definition id derives from it. Publishing never updates, and unpublishing never deletes, an existing asset that another dataspace or workspace published (`EDCAssetOwnedElsewhere`). `DataspaceConnector.sync` moves offers under the old node-URI-only ids (`legacy_edc_asset_id`, read by id for listed nodes) to the new ids, only those whose data address names the dataspace and its workspace, and never deletes contract agreements (`delete_asset_unless_agreed`) (`docs/api.md`, "Dataspace offers"). Nothing deletes contract agreements (decision 11, BE-73; EDC has no agreement delete): unpublish, sync's removal of unlisted offers and a dataspace delete remove the contract definition, then the asset unless an agreement references it (`DataspaceConnector._withdraw_asset`); `unpublish_node` returns the outcome (`deleted`, `referenced`, `absent`, `elsewhere`), and only `deleted` counts as unpublished.
- `DELETE /kg/node` of an asset or property unpublishes it only through the running dataspaces of the caller's workspace whose `dataspaceAssets` list it (`dataspaces_listing_nodes`, read before the delete removes it from the lists; if that read fails, nothing is deleted; `unpublish_node_from_dataspaces`), never through another workspace's (BE-14).

## Development Guidelines

### Running Locally
```bash
# Install the locked dependencies
uv sync --locked --extra test

# Start GraphDB (from GraphDB/ directory)
bash graphdb_install.sh
bash graphdb_preload.sh
bash graphdb_start.sh

# Run API server (from the repository root; any working directory works:
# query templates and config.cfg are found from the package folder)
uv run --no-sync python src/sindit/run_sindit.py
```

### The Python package (B11.1, decisions 59-61)
`pip install sindit` installs the command `sindit` (`[project.scripts]`, `sindit/cli.py`): it fills in defaults for the settings `run_sindit.py` requires (API on `127.0.0.1:9017`, GraphDB at `localhost:7200`, repository `SINDIT`, empty GraphDB credentials, Keycloak realm and client `sindit`, `LOG_LEVEL=INFO`) where the environment has none, puts `USER_PATH`, `WORKSPACE_PATH` and `FSVAULT_PATH` into the data folder (`--data-dir` or `SINDIT_DATA_DIR`, created 0700, refused if another user owns it or group or others can write to it; relative paths from it; refuses to start without one unless all three are absolute), and calls `run_sindit.serve()`; it never loads `dev_environment_backend.env` (`run_sindit.py` loads it only when run as a script: `load_checkout_settings`). The package's long description is `README.pypi.md`. `[tool.hatch.build]` `include` is an allow-list (hatchling reads only the top-level `.gitignore`, and local data can sit anywhere in `src/sindit`): `*.py`, the query templates, `connectors/README.md` and, of `environment_and_configuration`, `config.cfg`, the two env templates and `user.example.json`; a new kind of packaged file goes there and into the test's allow-list. No tests, no `src/sindit/docs`. `src/tests/test_package_contents.py` builds both with `uv build` from a copy with local data files added and checks the file lists against an allow-list. The API's version falls back to the installed package's metadata when there is no `pyproject.toml`. Nothing is uploaded from CI (docs/install.md, "The Python package (PyPI)").

### Running with Docker
```bash
./setup.sh            # or by hand: cp .env.example .env, fill in the secrets,
                      # docker compose up -d --build
```
One `docker-compose.yaml` (B9.1, decisions 45-47): GraphDB always; `COMPOSE_PROFILES` in `.env` picks `vault` (B9.8b, decisions 53-56: `hashicorp/vault` pinned, server mode, raft in volume `vault_data`, port on `127.0.0.1`, no UI, healthy once unsealed; `vault-unseal`, as root, unseals it every 5 s when sealed with the first line of `.vault-unseal-key`, a Compose secret; the backend gets `USE_HASHICORP_VAULT` (default `false`, so an existing `.env` keeps the file vault), `HASHICORP_URL=http://vault:8200` and `HASHICORP_TOKEN` from `.env`, and depends on it healthy, `required: false`; at startup `run_sindit.py` also waits for an unsealed Vault, `wait_for_vault_at_startup` in `initialize_vault.py` / `wait_until_unsealed` in `common/vault/vault.py`, 60 checks 5 s apart, then exit 1, since Docker restarts containers without that order), `keycloak` (the all-in-one `keycloak/` image), `backend` (service `sindit`) and `frontend` (built from `SINDIT_FRONTEND_DIR`, default `../sindit-frontend`; reaches the backend at `http://sindit:9017`; `SINDIT_API_PUBLIC_URL` in `.env`, empty by default, is its `PUBLIC_SINDIT_BACKEND_PUBLIC_URL`, the dataspace form's default API URL: B9.2b). Start order through health checks (`depends_on: service_healthy`; the backend's Keycloak dependency is `required: false`). Every port on `127.0.0.1` (frontend and Keycloak HTTP through `SINDIT_FRONTEND_BIND`/`KC_HTTP_BIND`); the Keycloak secrets are required (`${VAR:?}`) in every option. `USE_KEYCLOAK` (default `true`) and `KEYCLOAK_SERVER_URL` (default `http://keycloak:8080`) come from `.env`, not from `docker_environment_backend.env`; the token issuer is `KC_HOSTNAME`. `scripts/check-compose-config.sh` renders each option (`docs/install.md`, *Run with Docker Compose*); a test checks the file's structure.

`setup.sh` (B9.2, POSIX sh, shellcheck clean; `src/tests/test_setup_script.py` runs it with a fake `docker`): creates or completes `.env` (mode 0600; hex secrets from `/dev/urandom`; existing values kept), applies an option (`--keycloak`, `--accounts`, `--keycloak-url`, `--no-frontend`, `--services-only`; none: an existing `.env` keeps its choice) to `COMPOSE_PROFILES`/`USE_KEYCLOAK`/`KEYCLOAK_SERVER_URL`, stops services of profiles left out, `docker compose build`, then with the `vault` profile `prepare_vault` (Vault alone; init with one share into `.vault-unseal-key`, mode 0600, never a temporary file; unseal; KV v2 mount `secret`, policy `sindit`; refuses a `secret/` mount other than KV v2; keeps `HASHICORP_TOKEN`, renewed, while it is an orphan periodic token of the policies `default` and `sindit` alone without an explicit max TTL, else creates one, `VAULT_TOKEN_PERIOD`; the key file must be a regular file, made 0600, created exclusively; a failed init says what to undo, Vault only; through `VAULT_ADMIN_SCRIPT` in the vault container, keys and tokens on its standard input and output only; a key file without Vault data, or Vault data without the key file, stops it), then `up -d --wait`, and creates the first Keycloak user only when the realm has none, through `kcadm.sh` in the keycloak container (the bootstrap admin's password from that container's environment as `KC_CLI_PASSWORD`, the new user as JSON on standard input, token in a temporary config file); with the accounts file, only when it has no account, through `authentication/first_account.py` in the backend container (`USER_PATH`; username and password on standard input; a username that names a vault, `check_vault_owner`, and a password of at most 72 bytes; `has-accounts` prints `accounts` or `none`, anything else stops setup), then restarts the backend. A new `.env` gets Vault (`USE_HASHICORP_VAULT=true`, profile `vault`) unless `./data_sindit` has a file vault; `--vault`/`--file-vault` (decisions 56-58) choose the store: one with secrets is moved by `move_secrets` after the services start (backend stopped; `docker compose run --rm --no-deps -T sindit python /app/sindit/common/vault/migrate.py to-hashicorp|to-files`, the backend's token on stdin; the target mirrors the source, every secret read back, unmappable keys refuse with a count; only then `USE_HASHICORP_VAULT` and the `vault` profile switch; the source is kept; refused with `--services-only`); without flags an existing `.env` keeps its sign-in, services and vault; a sign-in change on an installation with workspaces asks first; your own Keycloak's client secret is asked (the bundled one kept in `SETUP_BUNDLED_CLIENT_SECRET`); settings exported in the shell are refused; one run per checkout (`.setup.lock`). Secrets pass only through shell builtins (`read`, `printf`) and standard input, never a command line. A failed `docker compose build` ends with one line (`.env` kept, run it again). `start` (also `prepare_vault`), `stop`, `status` (says when nothing runs, and when Vault is sealed or down), `reset` (asks; refuses symbolic links; `down --volumes`, then empties `./GraphDB/home/data` and `./data_sindit` in a throwaway container of the GraphDB image, refuses before deleting anything when `.vault-unseal-key` does not open this project's Vault (`key_opens_vault`: unseals with it, root token valid), deletes it and empties `HASHICORP_TOKEN` once Docker confirms the volume is gone: `vault_volume`; `prepare_vault` refuses a key file when the project has no Vault volume).

### Running Tests
```bash
# All tests (excluding slow and gitlab_exempt)
uv run --extra test pytest -m "not slow and not gitlab_exempt"

# With coverage
uv run --extra test coverage run -m pytest -m "not slow and not gitlab_exempt"
uv run --extra test coverage report
```

### Test Markers
- `slow` - Long-running tests
- `gitlab_exempt` - Tests that don't work in CI

### Code Style
- Formatter: Black (line length 88)
- Import sorting: isort (black profile)
- Linting: Use existing patterns in codebase
- Logging (B4.2): log a caught exception with `log_error(message, e, *args)` from `util/log.py` (types, S3/HTTP/PostgreSQL status and where it was raised; frames at DEBUG), never with `{e}`, `logger.exception` or `exc_info`: texts can quote presigned URLs, payloads, queries or credentials. Exceptions whose texts are made for the log subclass `LogSafe` (`UnusableQuery`, `UnresolvedSecret`, `EDCManagementClientError`: request, ids and numeric status, endpoint through `redact_url`). No values, payloads, presigned URLs or `inputMapping` values in log lines; URLs through `redact_url`. No usernames, nor paths that contain one (a user's file vault): name an account by `account_ref` (`util/log.py`), as the user vaults (`FsVault(log_name=...)`, `read_private_file(log_name=...)`) do (B6.2). Node URIs (connections, properties, AI nodes, dataspaces, registry keys made of them) start with the workspace prefix, which holds the username: log them as `node_ref(uri)` (`util/log.py`, the same SHA-256 prefix), never the URI, also not S3 object keys, nor in thread names; EDC ids through `id_for_log`/`path_for_log` (`dataspace/edc_mapping.py`: an id SINDIT made as it is, any other by `node_ref`), also in `EDCManagementClientError` texts; `src/tests/test_log_node_refs.py` checks every log call statically (B12.1). uvicorn's access log (`uvicorn.access`) has no query strings: `AccessLogWithoutQuery` in `util/log.py` cuts the path argument at `?`, installed on that logger when `util/log.py` and `api/api.py` are imported (`install_access_log_filter`, B8.4). The image and Compose default is `LOG_LEVEL=INFO`

### Documentation (B9.4, decision 48)
README.md stays short (what SINDIT is, quick start, the install options table, development). Behaviour is documented in `docs/`: `install.md` (each install option as numbered steps, the add-ons), `configuration.md` (GraphDB port and connection, browser origins and proxies, outbound destinations, Keycloak in Compose), `api.md` (the former *Using the API* sections), `operations.md` (accounts, vault and workspace files); changes go to `CHANGELOG.md` under `## Unreleased`. Code and messages name a section as `docs/<file>.md, "<heading>"`. `src/tests/test_markdown_links.py` checks every relative link and anchor in the tracked Markdown files (an anchor with `--` is refused: GitLab and GitHub differ there).

## Environment Variables

### Core Configuration
- `FAST_API_HOST` - API host (default: `0.0.0.0`)
- `FAST_API_PORT` - API port (default: `9017`)
- `GRAPHDB_HOST` - GraphDB host
- `GRAPHDB_PORT` - GraphDB port (default: `7200`)
- `GRAPHDB_USERNAME`, `GRAPHDB_PASSWORD` - GraphDB credentials
- `GRAPHDB_TIMEOUT` - Seconds a GraphDB query or update waits to connect, and between parts of the answer (default: `60`; not a limit on the whole call); past it, `GraphDBTimeoutError` (a `GraphDBQueryError`), not retried
- A GraphDB query or update without a connection is retried 5 times (1 to 16 s apart) and then raises `GraphDBQueryError`; `ClientAPI` sleeps only between attempts and raises the last request error, never returns `None` (BE-26)
- Startup: importing the API does not contact GraphDB; `run_sindit.py` calls `connect_at_startup()` (`initialize_kg_connectors.py`, `GraphDBPersistenceService.connect`) before it imports the API modules: HTTP 401/403/404 from the repository's health check stop at once, other failures after `CONNECT_ATTEMPTS` (30) attempts `CONNECT_RETRY_DELAY` (10 s) apart, with exit status 1 (BE-76)
- `LOG_LEVEL` - Logging level (default: `INFO`)
- `CORS_ALLOWED_ORIGINS` - Comma-separated web origins (`scheme://host[:port]`) that get CORS allow headers, with credentials (default: none; the bundled frontend calls the API from its server-side proxy). `TRUSTED_PROXIES` - Comma-separated IP addresses or CIDR networks whose `X-Forwarded-For`/`-Proto` are used (default: none; uvicorn's own proxy headers are off in `run_sindit.py`). `*`, host names in `TRUSTED_PROXIES` or other invalid entries stop the start (`api/network_access.py`, BE-70)
- `OUTBOUND_ALLOWED_NETWORKS` - Comma-separated IP addresses, CIDR networks and host names that connections (MQTT, InfluxDB, PostgreSQL, S3), AI `endpointUrl`s and EDC endpoints may reach besides public addresses (default: none, so loopback, private, link-local/metadata, unique-local and other non-global addresses are refused). `util/outbound.py` (BE-69): a host is checked on every address it resolves to, and clients connect to a checked address (urllib3 pools of `requests`/InfluxDB/botocore via `guard_pool_manager`/`checked_pool_classes`, paho `_create_socket_connection`, psycopg2 `hostaddr`); never through a proxy (`CheckedSession` ignores environment proxies, botocore `proxies={}`, paho's proxy unused); `CheckedSession`/`checked_requests` follow redirects only on the same origin (scheme, host, port) to an allowed destination; the AI POST follows none. A refusal raises `DestinationRefused` (LogSafe, no address; 422 in `api/errors.py`): 422 on `POST /kg/connection`, `/ai_deployment/deployment`, `/dataspace/management` and `POST /kg/node` (`host`, `endpointUrl`, `endpoint`; a connection's every `host` with every type it has after the update, the stored values read with `SINDITKGConnector.stored_values`: `_check_patched_host` in `kg_endpoints.py`, B6.5); otherwise the runtime is not built (status not connected/inactive, as for `UnresolvedSecret`; PostgreSQL stops polling), and a refused dataspace counts as settled at startup but keeps workspace-less callbacks for its URI closed (`_refused` in `setup_dataspace`). `*`, `/0` or other invalid entries stop the start (`configure_from_environment` in `api/api.py`). Tests: `src/tests/conftest.py` turns the lookup and policy off except in `test_outbound_policy.py`

### Authentication
- `USE_KEYCLOAK` - Enable Keycloak auth (`True`/`False`)
- `KEYCLOAK_SERVER_URL`, `KEYCLOAK_REALM`, `KEYCLOAK_CLIENT_ID`, `KEYCLOAK_CLIENT_SECRET`
- `SECRET_KEY` - Token signing key (in-memory auth); if unset, the key stored in the vault at `SECRET_KEY` is used, or generated and stored on first start (never logged)
- `USER_PATH` - Path to user JSON (in-memory auth)
- `WORKSPACE_PATH` - Path to workspace JSON; in-memory auth keeps refresh-token hashes in `refresh_tokens.json` in the same folder

### Secret Management
- `USE_HASHICORP_VAULT` - Enable HashiCorp Vault
- `HASHICORP_URL`, `HASHICORP_TOKEN` - Vault address and the backend's token. The backend renews the token in the background (B9.8a, decision 55): `VaultTokenRenewer` (`common/vault/token_renewal.py`, created in `initialize_vault.py` as `token_renewer`, `None` for the file vault; started and stopped with the app in `api/vault_endpoints.py`) reads the TTL with `lookup_self` (then from each renewal's answer) and calls `renew_self` once `RENEW_FRACTION` (half) of it has passed (at least `MIN_WAIT` apart, unless that reaches the expiry); a thread still in a request after `stop` ends after it, and `start` starts a new one (steps one at a time), in a daemon thread; a token with no TTL or not renewable is left alone (one INFO line); a failure is logged with `log_error` (never Vault's answers, which hold the token) and retried after `RETRY_DELAYS`, sooner near expiry
- `FSVAULT_PATH` - File vault path

## Key Design Patterns

### 1. Observer Pattern (Connectors)
Connectors notify attached properties when data changes:
```python
connector.attach(property)  # Subscribe
connector.notify()          # Broadcast updates
property.update_value()     # Receive update
```

### 2. Factory Pattern (Connector Creation)
```python
connector_factory.register_builder("influxdb", InfluxDBConnectorBuilder())
connector = connector_factory.create("influxdb", host=..., port=...)
```

### 3. Repository Pattern (KG Operations)
`SINDITKGConnector` abstracts SPARQL operations behind a clean interface.

### 4. Named Graph Isolation
Multi-tenant support via named graphs - each workspace has its own graph URI. A route takes `workspace: RequestWorkspace = Depends(get_request_workspace)` (`api/authentication_endpoints.py`) and uses `workspace.kg`, bound to the caller's workspace; runtime objects (connectors, properties, AI invokers, dataspace connectors) get the bound connector of their workspace when they are created (`kg_connector`), so their writes never follow another request's graph. Every route that reads or writes a workspace does this (B2.1a) and passes `workspace.kg` to what it calls or queues: `setup_connectors`, the AI setup functions (`kg_connector`), the `/kg/stream` generator, the dataspace loading. No route calls `set_graph_uri`; `POST /ws/switch` loads the new workspace's dataspaces through `for_graph(<new workspace>)`. Routes that read no workspace (vault, `/ws/get`, `/ws/list`, metamodel, node and relationship types) keep `get_current_active_user`. The runtime registries (`connections`, `properties` in `setup_connectors`, `ai_model_invokers`, `ai_inference_properties` in `setup_ai_inference`, the S3 upload poller) are keyed by `(workspace graph, node URI)` (`registry_key` in `util/runtime_registry.py`, B2.2): the same URI in two workspaces has two runtimes, a property attaches only to a connection of its own workspace, and `DELETE /kg/node` removes only the caller's runtimes (also AI invokers; a deployment without `endpointUrl` has none). Every request that changes a key's runtime (save, refresh, delete, queued start) takes a ticket (`Tickets`); only the newest may install, replace or tear down the runtime or write its status, and a request with `replace=False` does nothing while another is in progress. Updates of one property run one at a time, and so do starts of one connector. Refreshes, recoveries and AI saves read each node again when their update runs (so of two saves the later settings run, B6.9); a node that is not stored raises `NodeNotFound` (a `ValueError`), told apart from a stored node of an unknown class. A replaced connection or deployment invoker is retired (`retire()`, writes nothing afterwards) and stopped, and its properties are rebuilt from the knowledge graph for the new one. The AI registry lock (`_registry_lock` in `setup_ai_inference`) is held only while the registries change: requests of one AI node run one at a time (`Tickets.lock`, `KeyLocks`), reads, vault lookups and starts run outside it, and a replaced or removed invoker is retired (waiting only for a result it is storing) and stopped after it is released, so a slow model endpoint or result write holds up no other AI change. The invokers of one inference property share a store lock (`_store_locks`), so a new one stores after its predecessor; a step checks again before the model call that its invokers are not retired; a property waits as an orphan for the deployment it names before that deployment is read (B6.9). Status writes (`isConnected`, `isActive`) are status-only (`SINDITKGConnector.set_node_flag`) and write nothing for a deleted node. Background work (connector and property threads, AI invokers, dataspace connectors, the stream generator, queued refreshes) writes only through the connector it was given, so a workspace switch changes later requests only. When `setup_connectors` cannot build a connection or its start raises, it sets only the stored status (`SINDITKGConnector.set_connection_status`), as does `Connector.update_connection_status`.

### 5. No Blocking Calls on the Event Loop
Routes and dependencies that call GraphDB, Keycloak, EDC, a model endpoint or the vault are plain `def` (FastAPI runs them in its thread pool); `async def` only for routes without blocking I/O (`/health/live`, refresh queueing and status, `/users/me/`). Async generators run blocking calls with `run_in_threadpool` (`/kg/stream`). Routes that change a workspace's graph and runtimes (node, connection, property, relationship and AI create/update/delete, `/ai_inference/invoke`, and the dataspace routes that write: management, publish, unpublish, sync, test_connection) are decorated with `@one_write_per_workspace` (`api/workspace_writes.py`): one at a time per workspace, as when they ran on the event loop; a request waiting for its workspace waits on the event loop, not in a worker thread. Clients shared between threads must not keep per-request state: `KeycloakAuthService` keeps one `KeycloakOpenID` per thread (`userinfo` sets the bearer token on its connection headers). BE-24.

## SPARQL Queries
Query templates in `knowledge_graph/queries/`:
- `load_node.sparql`, `load_nodes.sparql`
- `delete_node.sparql`, `delete_node_values.sparql` (all values of the given predicates, at write time, class-guarded)
- `update_if_matches.sparql`, `change_node_values.sparql` (targeted value writes of one node, class-guarded)
- `insert_data.sparql`, `insert_delete.sparql`
- `get_uris_by_class_uri.sparql`, `get_uris_by_class_uri_after.sparql` (a page after the last URI read: the refresh and startup loading of connections and properties), `node_has_triples.sparql` (create-only check)
- `get_referrers.sparql`, `get_members.sparql`, `get_input_mappings.sparql`, `get_inline_links.sparql` (references to a node, an asset's or collection's named properties, AI input mappings, the links around blank nodes: for the delete of an asset's own properties); `mark_inline_members.sparql`, `prune_inline_marks.sparql`, `delete_marked_inline.sparql` (its inline collections, in the same update)
- `advanced_search_node.sparql`
- `find_unit.sparql`, `get_all_units.sparql`

Placeholders are filled with `fill_template()` from `knowledge_graph/sparql_values.py`, and every value goes through `sparql_iri()` (validated absolute IRI) or `sparql_literal()` (escaped string), never through plain string formatting. Advanced search takes an `operator` from a fixed set, not a SPARQL condition.

## CI/CD Pipeline (GitLab)
CI and the Docker image install the versions in `uv.lock` (`uv sync --locked`, which fails when the lock does not match `pyproject.toml`; run `uv lock` after changing either). uv itself is pinned to one version in the `Dockerfile` and in `.locked-install` in `.gitlab-ci.yml` (decision 29); upgrade both together. Tag pipelines run `pytest` before the image builds (BE-67).

Stages:
1. `test` - pytest, coverage, shellcheck (`setup.sh` and `scripts/*.sh`, image `koalaman/shellcheck-alpine` pinned; MRs and branches, not tags: no image contains the scripts; B9.7), `newest-dependencies` (the `slow` test `test_newest_dependencies.py`: the built wheel installed with the newest versions `pyproject.toml` allows, as pip does, started, signed in to, stopped by SIGINT and SIGTERM without a traceback; not tags; B11.2)
2. `build` - Docker images (sindit, sindit-graphdb, sindit-keycloak), push to GitHub mirror

## Common Tasks

### Adding a New Connector Type
1. Create `connector_<type>.py` extending `Connector`; override `check_destination()` and connect only to addresses from `util/outbound.py` (BE-69)
   - Threads it starts are daemon threads (`daemon=True`; a thread otherwise inherits its creator's flag, a request's worker thread is not one), so one started after the shutdown's stop cannot keep the process alive; `stop()` ends them (B7.3)
2. Create `property_<type>.py` extending `Property`
3. Register with factory: `connector_factory.register_builder()`
4. Add to `setup_connectors.py` initialization

### Adding a New Property Type
1. Create model in `graph_model.py` extending appropriate base
2. Add to `NodeURIClassMapping`
3. Add API endpoint in `kg_endpoints.py`
4. Add to the response union `AnyNode` in `kg_endpoints.py` (a test checks it)

### Adding a New Relationship Type
1. Create class in `relationship_model.py`
2. Add to `RelationshipURIClassMapping`

## Namespace URIs
- **SINDIT Model:** `urn:samm:sindit.sintef.no:1.0.0#`
- **SINDIT KG:** `http://sindit.sintef.no/2.0#`
- **SAMM Units:** `urn:samm:org.eclipse.esmf.samm:unit:2.1.0#`
- **SAMM Meta:** `urn:samm:org.eclipse.esmf.samm:meta-model:2.1.0#`

## API Authentication Flow
1. `POST /token` with username/password (form data)
2. Receive JWT access token (in-memory auth: a disabled account gets 401, as for a wrong password; BE-74)
3. Include `Authorization: Bearer <token>` in subsequent requests
4. Token validated via `get_current_active_user` dependency
5. Refresh (X-03, decisions 13, 32-35): `/token` also returns `refresh_token`, `expires_in`, `refresh_expires_in` (optional fields of `Token`). `POST /token/refresh` and `POST /token/logout` take `{"refresh_token"}` in the JSON body (`RefreshTokenRequest`); `AuthService.refresh_access_token` / `logout`. In-memory: `authentication/refresh_tokens.py` (`RefreshTokenStore`): random tokens, SHA-256 hashes only in `refresh_tokens.json` beside `WORKSPACE_PATH` (atomic owner-only writes), 8 h per token, 7 days per sign-in, rotated on each refresh; a spent token used again, or an account disabled or removed, ends the whole sign-in (401). Logout answers 204 for any token. In-memory logout revokes the sign-in's refresh tokens only: an access token (a signed JWT, not recorded) stays valid until it expires, at most 30 minutes (known limit, decision 44). Keycloak: its refresh token and lifetimes passed through (`refresh_token()`, `logout()`); every request checks the access token through `userinfo` (`verify_token`), so once logout has ended the session, new requests with its access tokens are refused (a `/kg/stream` already open is not checked again); refused 401, outage 503; the realm import has `revokeRefreshToken` on

## External Services
- **GraphDB** - Port 7200 (RDF triple store)
- **Keycloak** - Port 8081 on the host, 8080 in the container; management 9000 (Identity provider)
- **PostgreSQL** - Inside the Keycloak container only (Keycloak backend)
- **Frontend** - Port 5173 on the host, 3000 in the container
