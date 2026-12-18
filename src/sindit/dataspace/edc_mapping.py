"""Mapping helpers SINDIT KG node -> EDC 0.17 JSON-LD payloads.

The dataspace integration publishes one EDC HTTP asset per SINDIT KG node.
Each asset's data address points back at the SINDIT API
(``GET /kg/node?node_uri=<uri>``). The provider's data plane authenticates
to SINDIT using a bearer header **inlined into the data address** as
``authCode``. This avoids depending on the optional EDC ``secrets-api``
extension, which is not part of the default management API BOM and is not
present in the SINTEF MVD build. When the bearer rotates,
:class:`DataspaceConnector.sync` re-publishes the affected assets so they
pick up the fresh value.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any
from urllib.parse import parse_qs, quote

from sindit.util.log import node_ref

EDC_NS = "https://w3id.org/edc/v0.0.1/ns/"
# Mirror the canonical context used by the SINTEF MVD seed payloads
# (``deployment/requests/create-asset.json`` & friends): a single ``@vocab``
# entry pointing at the EDC namespace. Adding extra prefixes (``edc``,
# ``odrl``, ``sindit``, ``dct`` ...) here previously caused EDC 0.17's
# JSON-LD transformers to reject the payload with a 500 inside Jersey.
DEFAULT_CONTEXT: dict[str, Any] = {"@vocab": EDC_NS}

# Retained for backward compatibility with code that previously used the EDC
# vault secrets API. Current implementation inlines the bearer as
# ``authCode``; this constant is no longer referenced by ``build_http_asset``
# but kept exported so external imports do not break.
SINDIT_BEARER_SECRET_NAME = "sindit-kg-bearer"

# Fixed ids for the single public policy and the asset id prefix. Kept short
# because some EDC stores impose length limits.
DEFAULT_PUBLIC_POLICY_ID = "sindit-public-policy"
ASSET_ID_PREFIX = "sindit-"
CONTRACT_DEFINITION_ID_PREFIX = "sindit-cd-"


def edc_asset_id(
    node_uri: str, dataspace_uri: str, workspace_uri: str | None = None
) -> str:
    """The EDC asset id of ``node_uri`` published by one dataspace node.

    The id depends on the workspace graph and the ``DataspaceManagement`` node
    as well as the node URI (decision 4, BE-15): two workspaces that publish
    the same node URI to one EDC get distinct assets and contract definitions,
    also when their dataspace nodes share a URI. A 16-char hex SHA-256 prefix
    keeps it short and EDC-safe, as the ids before it.
    """
    owner = json.dumps([str(workspace_uri or ""), str(dataspace_uri), str(node_uri)])
    digest = hashlib.sha256(owner.encode("utf-8")).hexdigest()
    return f"{ASSET_ID_PREFIX}{digest[:16]}"


def legacy_edc_asset_id(uri: str) -> str:
    """The asset id published before decision 4, from the node URI alone.

    Any workspace publishing the URI wrote the same EDC asset (BE-15). Used
    only to find such offers and move them to :func:`edc_asset_id` (see
    :meth:`DataspaceConnector.sync`).
    """
    digest = hashlib.sha256(str(uri).encode("utf-8")).hexdigest()
    return f"{ASSET_ID_PREFIX}{digest[:16]}"


def contract_definition_id_for(asset_id: str) -> str:
    return f"{CONTRACT_DEFINITION_ID_PREFIX}{asset_id}"


# The ids SINDIT makes: an asset's (:func:`edc_asset_id`,
# :func:`legacy_edc_asset_id`) and its contract definition's, and the fixed
# ones. Each is a hash or a constant, so it names no node.
_GENERATED_ID = re.compile(
    "(?:"
    + re.escape(CONTRACT_DEFINITION_ID_PREFIX)
    + ")?"
    + re.escape(ASSET_ID_PREFIX)
    + "[0-9a-f]{16}"
)
_FIXED_IDS = frozenset({DEFAULT_PUBLIC_POLICY_ID, SINDIT_BEARER_SECRET_NAME})
# Path segments of the management API that are not ids.
_API_WORDS = frozenset(
    {
        "",
        "v3",
        "assets",
        "request",
        "policydefinitions",
        "contractdefinitions",
        "contractagreements",
        "secrets",
    }
)


def id_for_log(edc_id: Any) -> str:
    """An EDC id as the log shows it (B12.1): an id SINDIT makes as it is;
    any other (an EDC answer or its inventory can hold any id, a node URI
    too) by ``node_ref``."""
    text = str(edc_id)
    if text in _FIXED_IDS or _GENERATED_ID.fullmatch(text):
        return text
    return f"other id {node_ref(text)}"


def path_for_log(path: str) -> str:
    """A management API path with the id in it through :func:`id_for_log`:
    everything after the API's words, as one id (``/v3/assets/<id>``), so
    an id with a ``/`` gets the reference the connector's lines give it."""
    segments = str(path).split("/")
    for i, segment in enumerate(segments):
        if segment not in _API_WORDS:
            return "/".join(segments[:i] + [id_for_log("/".join(segments[i:]))])
    return str(path)


def _sindit_query_params(asset: Any) -> dict[str, list[str]] | None:
    """The query parameters of a SINDIT asset's data address (see
    :func:`build_http_asset`), or None for any other asset."""
    if not isinstance(asset, dict):
        return None
    asset_id = asset.get("@id")
    if not isinstance(asset_id, str) or not asset_id.startswith(ASSET_ID_PREFIX):
        return None
    data_address = asset.get("dataAddress") or asset.get(f"{EDC_NS}dataAddress") or {}
    if not isinstance(data_address, dict):
        return None
    query = data_address.get("queryParams") or data_address.get(f"{EDC_NS}queryParams")
    if isinstance(query, dict):  # expanded JSON-LD value
        query = query.get("@value")
    if not isinstance(query, str):
        return None
    return parse_qs(query)


def is_legacy_asset(asset: Any) -> bool:
    """True if ``asset`` has the id the node in its data address had before
    decision 4 (:func:`legacy_edc_asset_id`)."""
    params = _sindit_query_params(asset)
    node_uri = (params or {}).get("node_uri") or [None]
    return node_uri[0] is not None and asset["@id"] == legacy_edc_asset_id(node_uri[0])


def asset_node_uri(asset: Any) -> str | None:
    """The node URI in a SINDIT asset's data address, or None."""
    return ((_sindit_query_params(asset) or {}).get("node_uri") or [None])[0]


def asset_belongs_to(
    asset: Any,
    dataspace_uri: str,
    workspace_uri: str | None = None,
    *,
    strict: bool = False,
) -> bool:
    """Return True if an EDC asset was published by this dataspace node.

    Several SINDIT dataspace nodes (in different workspaces) can share one EDC
    connector, and every SINDIT asset id starts with ``sindit-``, so the prefix
    alone does not identify the owner. The owner is encoded in the asset's data
    address (see :func:`build_http_asset`): ``dataspace_uri`` and, for assets
    published since multi-workspace support, ``workspace_uri``.

    Assets without a ``dataspace_uri`` (unknown owner) never match, so sync and
    cleanup leave them alone rather than deleting another node's offers.
    With ``strict``, the asset's ``workspace_uri`` must equal the given one,
    which is required (nothing matches without it): used before overwriting
    or deleting an asset.
    """
    params = _sindit_query_params(asset)
    if params is None:
        return False
    owner_dataspace = (params.get("dataspace_uri") or [None])[0]
    if owner_dataspace != str(dataspace_uri):
        return False
    owner_workspace = (params.get("workspace_uri") or [None])[0]
    if strict and (not workspace_uri or owner_workspace != str(workspace_uri)):
        return False
    if owner_workspace and workspace_uri and owner_workspace != str(workspace_uri):
        return False
    return True


# Data-address fields an API response may show, by local name. Everything
# else is dropped, in particular ``authCode`` (the callback key) and
# ``authKey``: the EDC needs them, the browser does not (BE-27).
PUBLIC_DATA_ADDRESS_FIELDS = frozenset(
    {
        "@type",
        "type",
        "name",
        "baseUrl",
        "queryParams",
        "proxyQueryParams",
        "proxyPath",
        "proxyMethod",
        "proxyBody",
        "method",
        "path",
        "contentType",
    }
)


def _local_name(key: str) -> str:
    """``edc:authCode``, ``https://w3id.org/edc/v0.0.1/ns/authCode`` and
    ``authCode`` all have the local name ``authCode``."""
    if key.startswith("@"):
        return key
    return key.replace("#", "/").replace(":", "/").rsplit("/", 1)[-1]


def redact_asset_secrets(asset: Any) -> Any:
    """Return a copy of an EDC asset record whose data address (under any
    spelling of ``dataAddress``) keeps only :data:`PUBLIC_DATA_ADDRESS_FIELDS`
    (matched by local name, so compact and expanded JSON-LD keys are covered).
    """
    if not isinstance(asset, dict):
        return asset
    redacted = dict(asset)
    for slot, data_address in asset.items():
        if _local_name(slot) != "dataAddress":
            continue
        if isinstance(data_address, dict):
            redacted[slot] = {
                key: value
                for key, value in data_address.items()
                if _local_name(key) in PUBLIC_DATA_ADDRESS_FIELDS
            }
        else:
            # Unexpected shape (e.g. an expanded JSON-LD list): show nothing.
            redacted[slot] = {}
    return redacted


def build_http_asset(
    node: Any,
    sindit_api_base_url: str,
    dataspace_uri: str,
    workspace_uri: str | None = None,
    callback_api_key: str | None = None,
) -> dict:
    """Build the EDC 0.17 JSON-LD payload for an HTTP asset backed by SINDIT.

    Parameters:
        node: A SINDIT KG node (typically ``AbstractAsset`` or
            ``AbstractAssetProperty``). Only ``uri`` is required.
        sindit_api_base_url: Public base URL where SINDIT's REST API is
            reachable from the EDC data plane (e.g. ``http://sindit:9017``).
        dataspace_uri: URI of the ``DataspaceManagement`` node that published
            this asset.  Embedded as a query parameter so the callback endpoint
            can look up the right in-memory connector.
        workspace_uri: Named-graph URI of the workspace that owns this
            DataspaceManagement node.  Required to uniquely identify the
            connector when multiple workspaces have nodes with the same URI
            (since X-Api-Key is user-defined and not guaranteed unique).
        callback_api_key: Static API key inlined into the data address as
            ``authCode``; sent by the EDC data plane as ``X-Api-Key``.
            Pass ``None`` to omit auth.
    """
    node_uri = str(getattr(node, "uri", node))
    asset_id = edc_asset_id(node_uri, dataspace_uri, workspace_uri)

    # Point to the dedicated callback endpoint that resolves the workspace
    # from the DataspaceManagement node rather than from a user token.
    base_url = sindit_api_base_url.rstrip("/") + "/dataspace/node"
    query_params = f"dataspace_uri={quote(dataspace_uri, safe='')}"
    if workspace_uri:
        query_params += f"&workspace_uri={quote(workspace_uri, safe='')}"
    query_params += f"&node_uri={quote(node_uri, safe='')}&depth=1"

    # Plain, unprefixed property keys to match the canonical seed payload
    # (``deployment/requests/create-asset.json``). With ``@vocab=edc`` they
    # all resolve under the EDC namespace.
    properties: dict[str, Any] = {
        "name": node_uri,
        "contenttype": "application/json",
        "sinditUri": node_uri,
    }
    node_class = getattr(node.__class__, "CLASS_URI", None)
    if node_class is not None:
        properties["sinditType"] = str(node_class)
    label = getattr(node, "label", None)
    if label:
        properties["title"] = str(label)
    description = getattr(node, "assetDescription", None) or getattr(
        node, "propertyDescription", None
    )
    if description:
        properties["description"] = str(description)

    # Drop the explicit ``@type: DataAddress`` to match the seed payload;
    # EDC infers it from the ``dataAddress`` slot.
    data_address: dict[str, Any] = {
        "type": "HttpData",
        "name": asset_id,
        "baseUrl": base_url,
        "queryParams": query_params,
        "proxyQueryParams": "true",
        "proxyPath": "false",
        "proxyMethod": "false",
    }
    if callback_api_key:
        data_address["authKey"] = "X-Api-Key"
        data_address["authCode"] = callback_api_key

    # No top-level ``@type: Asset`` either - matches the seed payload.
    #
    # We extend the default ``@context`` with explicit term definitions for
    # the SINDIT-specific property keys whose *values* are full IRIs
    # (``http://sindit.sintef.no/...`` or ``urn:samm:...``). Without this,
    # EDC's JSON-LD compactor warns ``IRI_CONFUSED_WITH_PREFIX`` because
    # those string values' leading ``http:`` / ``urn:`` segments look like
    # undeclared CURIE prefixes. Marking them as ``@type: "@id"`` (for the
    # IRI-valued ones) and leaving plain literals untyped keeps the
    # compactor quiet without changing the wire format.
    asset_context: dict[str, Any] = {
        **DEFAULT_CONTEXT,
        "sinditUri": {
            "@id": f"{EDC_NS}sinditUri",
            "@type": "@id",
        },
        "sinditType": {
            "@id": f"{EDC_NS}sinditType",
            "@type": "@id",
        },
    }
    return {
        "@context": asset_context,
        "@id": asset_id,
        "properties": properties,
        "dataAddress": data_address,
    }


def build_default_public_policy(
    policy_id: str = DEFAULT_PUBLIC_POLICY_ID,
) -> dict:
    """A permission-less ODRL policy: anyone may USE the bound assets.

    Mirrors the canonical payload used by the SINTEF MVD seed scripts
    (``deployment/requests/create-policy.json``): the outer envelope uses
    the EDC management vocabulary, while the inner ``policy`` block opts
    into the standard ODRL JSON-LD context so ``@type: "Set"`` and
    unprefixed ``permission``/``prohibition``/``obligation`` arrays
    resolve under the ODRL vocabulary. This avoids relying on a custom
    ``odrl:`` prefix and matches the form EDC 0.17's Management API
    accepts out of the box.
    """
    # Byte-for-byte mirror of ``deployment/requests/create-policy.json``
    # in the SINTEF MVD repo: that payload is known to be accepted by EDC
    # 0.17's policy-definition transformer. In particular, do *not* add a
    # top-level ``@type: PolicyDefinition`` - the management API infers it
    # from the route, and adding it triggers a JSON-LD validation error
    # that surfaces as a 500 inside Jersey's response pipeline.
    return {
        "@context": [
            "https://w3id.org/edc/connector/management/v0.0.1",
            {"@vocab": EDC_NS},
        ],
        "@id": policy_id,
        "policy": {
            "@context": "http://www.w3.org/ns/odrl.jsonld",
            "@type": "Set",
            "permission": [],
            "prohibition": [],
            "obligation": [],
        },
    }


def build_contract_definition(asset_id: str, policy_id: str) -> dict:
    """A contract definition that binds exactly one asset to ``policy_id``.

    Both the access and contract policies are set to the same public policy
    so the asset is freely discoverable in the catalog and freely contractable.

    Mirrors ``deployment/requests/create-contractdef.json`` from the MVD
    repo: no top-level ``@type: ContractDefinition`` (only the inner
    ``Criterion`` keeps its ``@type``).
    """
    return {
        "@context": dict(DEFAULT_CONTEXT),
        "@id": contract_definition_id_for(asset_id),
        "accessPolicyId": policy_id,
        "contractPolicyId": policy_id,
        "assetsSelector": [
            {
                "@type": "Criterion",
                "operandLeft": f"{EDC_NS}id",
                "operator": "=",
                "operandRight": asset_id,
            }
        ],
    }
