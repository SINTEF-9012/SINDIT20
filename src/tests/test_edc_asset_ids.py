"""EDC asset ids include the dataspace; offers under the old ids move (BE-15,
decision 4).

Before this fix the asset id (and the contract definition id derived from it)
depended on the node URI alone, and publishing an id that existed updated it,
whoever had published it: two workspaces publishing the same URI to one EDC
overwrote each other's offer.

- Publishing never overwrites an asset of another dataspace or workspace; the
  check runs in the real ``EDCManagementClient`` on a stand-in HTTP client.
- ``sync`` moves the offers published under the old ids (the one-off
  migration, safe to run again) on an in-memory EDC.
"""

import json
from types import SimpleNamespace

import pytest

from sindit.dataspace.connector_dataspace import DataspaceConnector
from sindit.dataspace.edc_client import EDCAssetOwnedElsewhere, EDCManagementClient
from sindit.dataspace.edc_mapping import (
    asset_belongs_to,
    build_http_asset,
    contract_definition_id_for,
    edc_asset_id,
    legacy_edc_asset_id,
)

NS = "http://example.org/test#"
DS_A, WS_A = NS + "dataspace-a", NS + "workspace-a"
DS_B, WS_B = NS + "dataspace-b", NS + "workspace-b"
NODE, OTHER_NODE, MISSING = NS + "node", NS + "other-node", NS + "missing"
BASE_URL = "http://sindit.invalid:9017"


def _asset(node_uri, dataspace_uri, workspace_uri=None, asset_id=None):
    asset = build_http_asset(
        SimpleNamespace(uri=node_uri),
        sindit_api_base_url=BASE_URL,
        dataspace_uri=dataspace_uri,
        workspace_uri=workspace_uri,
    )
    if asset_id is not None:
        asset["@id"] = asset["dataAddress"]["name"] = asset_id
    return asset


def _connector(dataspace_uri=DS_A, workspace_uri=WS_A, client=None):
    def load(uri):
        return None if uri == MISSING else SimpleNamespace(uri=uri)

    connector = DataspaceConnector(
        endpoint="http://edc.invalid/management",
        sindit_api_base_url=BASE_URL,
        sindit_workspace_uri=workspace_uri,
        uri=dataspace_uri,
        kg_connector=SimpleNamespace(load_node_by_uri=load),
    )
    if client is not None:
        connector.client = client
    return connector


# ------------------------------------------------------------------- ids


def test_the_id_depends_on_workspace_dataspace_and_node():
    ids = {
        edc_asset_id(NODE, DS_A, WS_A),
        edc_asset_id(NODE, DS_A, WS_B),
        edc_asset_id(NODE, DS_B, WS_A),
        edc_asset_id(OTHER_NODE, DS_A, WS_A),
        legacy_edc_asset_id(NODE),
    }
    assert len(ids) == 5
    assert edc_asset_id(NODE, DS_A, WS_A) == edc_asset_id(NODE, DS_A, WS_A)
    assert all(i.startswith("sindit-") and len(i) == 23 for i in ids)


# --------------------------------------------- refusal in the real client


class StandInHTTP:
    """Answers the EDC client's HTTP calls: POST /v3/assets gets 409 (the id
    exists), GET returns ``existing``; PUTs are recorded."""

    def __init__(self, existing):
        self.existing = existing
        self.puts = []

    @staticmethod
    def _response(status, body=None):
        return SimpleNamespace(status_code=status, json=lambda: body)

    def post(self, path, **kwargs):
        assert path == "/v3/assets"
        return self._response(409)

    def get_raw(self, path, **kwargs):
        if self.existing is None:
            return self._response(404)
        return self._response(200, json.loads(json.dumps(self.existing)))

    def put(self, path, json=None, **kwargs):
        self.puts.append(json)
        return self._response(204)


def _real_client(existing):
    client = EDCManagementClient(endpoint="http://edc.invalid/management")
    client._client = StandInHTTP(existing)
    return client


@pytest.mark.parametrize(
    "owner",
    [(DS_A, WS_B), (DS_B, WS_A), (DS_A, None)],
    ids=["other-workspace", "other-dataspace", "no-workspace"],
)
def test_publish_does_not_overwrite_an_asset_published_elsewhere(owner):
    """An asset with the id Alice's dataspace computes, but whose data address
    names another owner, is left as it is (before: 409 became an update)."""
    asset_id = edc_asset_id(NODE, DS_A, WS_A)
    client = _real_client(_asset(NODE, *owner, asset_id=asset_id))
    connector = _connector(client=client)

    with pytest.raises(EDCAssetOwnedElsewhere):
        connector.publish_node(SimpleNamespace(uri=NODE))

    assert client._client.puts == []


def test_publish_updates_its_own_asset():
    asset_id = edc_asset_id(NODE, DS_A, WS_A)
    client = _real_client(_asset(NODE, DS_A, WS_A))
    client.create_contract_definition = lambda payload: payload["@id"]
    connector = _connector(client=client)

    assert connector.publish_node(SimpleNamespace(uri=NODE)) == asset_id
    (put,) = client._client.puts
    assert put["@id"] == asset_id


# ------------------------------------------------------------- migration


class InMemoryEDC:
    """Assets and contract definitions by id; ``agreements`` holds the ids of
    assets a contract agreement references (they cannot be deleted without
    deleting the agreement)."""

    def __init__(self, *assets, agreements=()):
        self.assets, self.contracts = {}, {}
        self.agreements = set(agreements)
        self.deleted_agreements = []
        for asset in assets:
            self._add(asset)

    def _add(self, asset):
        self.assets[asset["@id"]] = asset
        cd_id = contract_definition_id_for(asset["@id"])
        self.contracts[cd_id] = {"@id": cd_id, "asset": asset["@id"]}

    def create_policy_definition(self, payload):
        return payload["@id"]

    def list_assets(self, query=None):
        return [json.loads(json.dumps(a)) for a in self.assets.values()]

    def create_asset(self, payload, may_replace=None):
        existing = self.assets.get(payload["@id"])
        if existing is not None and may_replace and not may_replace(existing):
            raise EDCAssetOwnedElsewhere(payload["@id"])
        self.assets[payload["@id"]] = payload
        return payload["@id"]

    def create_contract_definition(self, payload):
        asset_id = payload["assetsSelector"][0]["operandRight"]
        self.contracts.setdefault(payload["@id"], {"@id": payload["@id"]})
        self.contracts[payload["@id"]]["asset"] = asset_id
        return payload["@id"]

    def delete_contract_definition(self, cd_id):
        return self.contracts.pop(cd_id, None) is not None

    def delete_asset(self, asset_id, delete_agreements=True):
        if asset_id in self.agreements:
            if not delete_agreements:
                return False
            self.agreements.discard(asset_id)
            self.deleted_agreements.append(asset_id)
        return self.assets.pop(asset_id, None) is not None

    def snapshot(self):
        return json.dumps([self.assets, self.contracts, sorted(self.agreements)])


def _listing(*node_uris):
    return SimpleNamespace(dataspaceAssets=[SimpleNamespace(uri=u) for u in node_uris])


def _legacy(node_uri, dataspace_uri, workspace_uri=None):
    return _asset(
        node_uri, dataspace_uri, workspace_uri, asset_id=legacy_edc_asset_id(node_uri)
    )


def _offered(edc, asset_id):
    """The asset exists and a contract definition offers it."""
    contract = edc.contracts.get(contract_definition_id_for(asset_id))
    return asset_id in edc.assets and contract is not None


def test_sync_moves_its_offers_to_the_new_ids_and_can_run_again():
    """Alice's offers under the old ids (with and without a workspace in the
    data address) move to her new ids; Bob's old offer stays; a second sync
    changes nothing."""
    alices = [_legacy(NODE, DS_A, WS_A), _legacy(OTHER_NODE, DS_A)]
    bobs = _legacy(NS + "bobs-node", DS_B, WS_B)
    edc = InMemoryEDC(*alices, bobs)
    connector = _connector(client=edc)

    connector.sync(_listing(NODE, OTHER_NODE))

    for node_uri, old in zip((NODE, OTHER_NODE), alices):
        new_id = edc_asset_id(node_uri, DS_A, WS_A)
        assert _offered(edc, new_id)
        assert asset_belongs_to(edc.assets[new_id], DS_A, WS_A, strict=True)
        assert old["@id"] not in edc.assets
        assert contract_definition_id_for(old["@id"]) not in edc.contracts
    assert _offered(edc, bobs["@id"])
    assert edc.assets[bobs["@id"]] == bobs
    assert len(edc.assets) == 3

    before = edc.snapshot()
    connector.sync(_listing(NODE, OTHER_NODE))
    assert edc.snapshot() == before


def test_sync_leaves_an_old_offer_another_workspace_wrote_last():
    """Both workspaces published NODE under its old id; Alice wrote last. Bob's
    sync publishes his own offer and leaves the old one, which is Alice's to
    move."""
    old = _legacy(NODE, DS_A, WS_A)
    edc = InMemoryEDC(old)

    _connector(DS_B, WS_B, client=edc).sync(_listing(NODE))

    assert _offered(edc, edc_asset_id(NODE, DS_B, WS_B))
    assert _offered(edc, old["@id"])
    assert edc.assets[old["@id"]] == old


def test_an_old_asset_with_a_contract_agreement_is_kept_but_not_offered():
    """A partner's agreement on the old asset is not deleted (decision 11 is
    open): the asset stays, so the agreement still works, without its
    contract definition; the node is offered under its new id."""
    old = _legacy(NODE, DS_A, WS_A)
    edc = InMemoryEDC(old, agreements=[old["@id"]])
    connector = _connector(client=edc)

    connector.sync(_listing(NODE))

    assert edc.assets[old["@id"]] == old
    assert contract_definition_id_for(old["@id"]) not in edc.contracts
    assert edc.agreements == {old["@id"]}
    assert edc.deleted_agreements == []
    assert _offered(edc, edc_asset_id(NODE, DS_A, WS_A))

    before = edc.snapshot()
    connector.sync(_listing(NODE))
    assert edc.snapshot() == before


def test_an_old_offer_stays_until_its_new_offer_is_published():
    """If the node cannot be published under its new id, its old offer is
    kept, so the node does not drop out of the catalog."""
    old = _legacy(MISSING, DS_A, WS_A)
    edc = InMemoryEDC(old)

    _connector(client=edc).sync(_listing(MISSING))

    assert _offered(edc, old["@id"])
    assert edc_asset_id(MISSING, DS_A, WS_A) not in edc.assets


def test_an_old_offer_of_an_unlisted_node_is_removed_as_before():
    old = _legacy(NODE, DS_A, WS_A)
    edc = InMemoryEDC(old)

    _connector(client=edc).sync(_listing())

    assert edc.assets == {}
    assert edc.contracts == {}
