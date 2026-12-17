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

from sindit.connectors.connector_factory import connector_factory
from sindit.dataspace.connector_dataspace import DataspaceConnector
from sindit.dataspace.edc_client import (
    EDCAssetOwnedElsewhere,
    EDCManagementClient,
    EDCManagementClientError,
)
from sindit.dataspace.edc_mapping import (
    asset_belongs_to,
    build_http_asset,
    contract_definition_id_for,
    edc_asset_id,
    legacy_edc_asset_id,
)
from sindit.knowledge_graph.graph_model import AbstractAsset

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
        return None if uri == MISSING else AbstractAsset(uri=uri)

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


def test_the_old_id_is_the_one_deployed_offers_have():
    """Pinned: the migration must find the ids published before decision 4."""
    assert legacy_edc_asset_id(NODE) == "sindit-1ab68b81330a1e53"
    assert contract_definition_id_for(legacy_edc_asset_id(NODE)) == (
        "sindit-cd-sindit-1ab68b81330a1e53"
    )


def test_the_factory_builds_a_connector_bound_to_its_workspace():
    built = {
        ws: connector_factory.create(
            "dataspace",
            endpoint="http://edc.invalid/management",
            sindit_api_base_url=BASE_URL,
            uri=DS_A,
            sindit_workspace_uri=ws,
        )
        for ws in (WS_A, WS_B)
    }
    assert built[WS_A]._asset_id(NODE) != built[WS_B]._asset_id(NODE)


def test_a_connector_without_a_workspace_changes_nothing():
    """It can verify no owner: publish, sync (also with an empty listing,
    which would retire old offers) and unpublish leave another workspace's
    offers of that dataspace URI as they are."""
    foreign = [
        _legacy(NODE, DS_A, WS_B),
        _asset(OTHER_NODE, DS_A, WS_B, asset_id=edc_asset_id(OTHER_NODE, DS_A)),
    ]
    edc = InMemoryEDC(*foreign)
    before = edc.snapshot()
    connector = _connector(workspace_uri=None, client=edc)

    with pytest.raises(ValueError):
        connector.publish_node(AbstractAsset(uri=NODE))
    for listing in (_listing(), _listing(NODE)):
        with pytest.raises(ValueError):
            connector.sync(listing)
    assert connector.unpublish_node(OTHER_NODE) == "elsewhere"

    assert edc.snapshot() == before


# --------------------------------------------- refusal in the real client


class StandInHTTP:
    """Answers the EDC client's HTTP calls: POST /v3/assets gets 409 (the id
    exists), GET returns ``existing``; PUTs are recorded."""

    def __init__(self, existing):
        self.existing = existing
        self.puts, self.gets = [], []

    @staticmethod
    def _response(status, body=None):
        return SimpleNamespace(status_code=status, json=lambda: body)

    def post(self, path, **kwargs):
        assert path == "/v3/assets"
        return self._response(409)

    def get_raw(self, path, **kwargs):
        self.gets.append(path)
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
        connector.publish_node(AbstractAsset(uri=NODE))

    assert client._client.puts == []


def test_publish_does_not_update_an_asset_that_is_gone_after_the_conflict():
    """409, then the asset is gone when read: its owner is unknown, so no PUT
    (it could overwrite an asset created in between)."""
    client = _real_client(None)
    connector = _connector(client=client)

    with pytest.raises(EDCManagementClientError):
        connector.publish_node(AbstractAsset(uri=NODE))

    assert client._client.gets
    assert client._client.puts == []


@pytest.mark.parametrize(
    "status, outcome",
    [(204, "deleted"), (404, "absent"), (409, "referenced"), (500, None)],
)
def test_the_client_never_deletes_agreements_when_moving_an_asset(status, outcome):
    client = EDCManagementClient(endpoint="http://edc.invalid/management")
    calls = []

    def delete(path, **kwargs):
        calls.append(path)
        return SimpleNamespace(status_code=status)

    client._client = SimpleNamespace(delete=delete)
    if outcome is None:
        with pytest.raises(EDCManagementClientError):
            client.delete_asset_unless_agreed("sindit-x")
        with pytest.raises(EDCManagementClientError):
            client.delete_contract_definition("sindit-cd-sindit-x", strict=True)
    else:
        assert client.delete_asset_unless_agreed("sindit-x") == outcome
    assert calls[0] == "/v3/assets/sindit-x"
    assert not any("agreement" in c for c in calls)


def test_publish_updates_its_own_asset():
    asset_id = edc_asset_id(NODE, DS_A, WS_A)
    client = _real_client(_asset(NODE, DS_A, WS_A))
    client.create_contract_definition = lambda payload: payload["@id"]
    connector = _connector(client=client)

    assert connector.publish_node(AbstractAsset(uri=NODE)) == asset_id
    (put,) = client._client.puts
    assert put["@id"] == asset_id


# ------------------------------------------------------------- migration


class InMemoryEDC:
    """Assets and contract definitions by id; ``agreements`` holds the ids of
    assets a contract agreement references (they cannot be deleted without
    deleting the agreement). Deleting an id in ``failing`` answers HTTP 500;
    ``page`` limits what the asset inventory returns."""

    def __init__(self, *assets, agreements=(), page=None):
        self.assets, self.contracts = {}, {}
        self.agreements = set(agreements)
        self.failing = set()
        self.page = page
        for asset in assets:
            self._add(asset)

    def _add(self, asset):
        self.assets[asset["@id"]] = asset
        cd_id = contract_definition_id_for(asset["@id"])
        self.contracts[cd_id] = {"@id": cd_id, "asset": asset["@id"]}

    def create_policy_definition(self, payload):
        return payload["@id"]

    def list_assets(self, query=None):
        assets = [json.loads(json.dumps(a)) for a in self.assets.values()]
        return assets if self.page is None else assets[: self.page]

    def get_asset(self, asset_id):
        asset = self.assets.get(asset_id)
        return None if asset is None else json.loads(json.dumps(asset))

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

    def _fail(self, some_id):
        if some_id in self.failing:
            raise EDCManagementClientError(f"Failed to delete {some_id}: HTTP 500")

    def delete_contract_definition(self, cd_id, strict=False):
        try:
            self._fail(cd_id)
        except EDCManagementClientError:
            if strict:
                raise
            return False
        return self.contracts.pop(cd_id, None) is not None

    def delete_asset_unless_agreed(self, asset_id):
        self._fail(asset_id)
        if asset_id in self.agreements:
            return "referenced"
        return "deleted" if self.assets.pop(asset_id, None) else "absent"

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
    """Alice's old offers move to her new ids; Bob's old offer stays; a second
    sync changes nothing."""
    alices = [_legacy(NODE, DS_A, WS_A), _legacy(OTHER_NODE, DS_A, WS_A)]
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


def test_sync_moves_an_old_offer_the_inventory_does_not_show():
    """The old id of a listed node is read by id: an inventory that returns
    one page (here: nothing) does not keep the old offer."""
    old = _legacy(NODE, DS_A, WS_A)
    edc = InMemoryEDC(old, page=0)

    _connector(client=edc).sync(_listing(NODE))

    assert old["@id"] not in edc.assets
    assert _offered(edc, edc_asset_id(NODE, DS_A, WS_A))


@pytest.mark.parametrize("listed", [True, False], ids=["listed", "unlisted"])
def test_an_old_offer_without_a_workspace_is_left_alone(listed):
    """Its owner is not verified (any workspace with that dataspace URI could
    have published it), so it stays offered; docs/api.md tells administrators how
    to remove it."""
    old = _legacy(NODE, DS_A)
    edc = InMemoryEDC(old)

    _connector(client=edc).sync(_listing(NODE) if listed else _listing())

    assert _offered(edc, old["@id"])
    assert edc.assets[old["@id"]] == old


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
    """A partner's agreement on the old asset is not deleted (decision 11),
    also after the node is unpublished: the asset stays, without its
    contract definition; the node is offered under its new id."""
    old = _legacy(NODE, DS_A, WS_A)
    edc = InMemoryEDC(old, agreements=[old["@id"]])
    connector = _connector(client=edc)

    # Offered under its new id: not a failure (B3.4c).
    assert connector.sync(_listing(NODE))["failed"] == {}

    assert edc.assets[old["@id"]] == old
    assert contract_definition_id_for(old["@id"]) not in edc.contracts
    assert _offered(edc, edc_asset_id(NODE, DS_A, WS_A))

    before = edc.snapshot()
    connector.sync(_listing(NODE))
    assert edc.snapshot() == before

    assert connector.sync(_listing())["failed"] == {NODE: "agreements kept"}
    assert edc.assets == {old["@id"]: old}
    assert edc.agreements == {old["@id"]}


@pytest.mark.parametrize("failing", ["contract", "asset"])
def test_a_failed_move_keeps_the_old_asset_and_is_retried(failing, caplog):
    """A failed contract-definition delete stops the move before the asset;
    a failed asset delete is not reported as kept for agreements. The next
    sync completes the move."""
    old = _legacy(NODE, DS_A, WS_A)
    edc = InMemoryEDC(old)
    cd_id = contract_definition_id_for(old["@id"])
    edc.failing.add(cd_id if failing == "contract" else old["@id"])
    connector = _connector(client=edc)

    summary = connector.sync(_listing(NODE))

    assert summary["failed"] == {NODE: "old offer not withdrawn"}
    assert old["@id"] in edc.assets
    assert (cd_id in edc.contracts) == (failing == "contract")
    assert "incomplete" in caplog.text
    assert "agreements" not in caplog.text

    edc.failing.clear()
    assert connector.sync(_listing(NODE))["failed"] == {}
    assert old["@id"] not in edc.assets
    assert cd_id not in edc.contracts


@pytest.mark.parametrize("failing", ["current", "old"])
def test_an_edc_failure_is_reported_over_agreements_kept(failing):
    """An unlisted node with offers under both ids: one is kept for an
    agreement, the other cannot be withdrawn. The node is reported as
    failed, whichever offer sync handles first (B3.4c)."""
    current, old = _asset(NODE, DS_A, WS_A), _legacy(NODE, DS_A, WS_A)
    broken, agreed = (current, old) if failing == "current" else (old, current)
    edc = InMemoryEDC(current, old, agreements=[agreed["@id"]])
    edc.failing.add(contract_definition_id_for(broken["@id"]))

    summary = _connector(client=edc).sync(_listing())

    assert summary["failed"] == {NODE: "EDC unpublish failed"}
    assert current["@id"] in edc.assets and old["@id"] in edc.assets


def test_a_failed_read_names_no_node_of_an_offer_without_a_workspace():
    """An unlisted old offer without a workspace (it may be another
    workspace's) whose read fails: sync is incomplete, but its node URI is
    not reported (B3.4c)."""
    old = _legacy(NODE, DS_A)
    edc = InMemoryEDC(old)

    def get_asset(asset_id):
        raise EDCManagementClientError(f"Failed to get asset {asset_id}: HTTP 500")

    edc.get_asset = get_asset
    connector = _connector(client=edc)

    assert connector.sync(_listing())["failed"] == {}
    assert not connector.last_sync_complete


def test_an_old_offer_stays_until_its_new_offer_is_published():
    """If the node cannot be published under its new id, its old offer is
    kept, so the node does not drop out of the catalog."""
    old = _legacy(MISSING, DS_A, WS_A)
    edc = InMemoryEDC(old)

    summary = _connector(client=edc).sync(_listing(MISSING))

    assert summary["failed"] == {MISSING: "not found"}
    assert _offered(edc, old["@id"])
    assert edc_asset_id(MISSING, DS_A, WS_A) not in edc.assets


def test_an_old_offer_of_an_unlisted_node_is_removed():
    old = _legacy(NODE, DS_A, WS_A)
    edc = InMemoryEDC(old)

    _connector(client=edc).sync(_listing())

    assert edc.assets == {}
    assert edc.contracts == {}


# ------------------------------------------------------------- unpublish


def test_unpublish_leaves_an_asset_published_elsewhere():
    """Publishing refused to overwrite the asset at Alice's id; unpublishing
    the node does not delete it or its contract definition either."""
    foreign = _asset(NODE, DS_A, WS_B, asset_id=edc_asset_id(NODE, DS_A, WS_A))
    edc = InMemoryEDC(foreign)
    connector = _connector(client=edc)
    with pytest.raises(EDCAssetOwnedElsewhere):
        connector.publish_node(AbstractAsset(uri=NODE))

    assert connector.unpublish_node(NODE) == "elsewhere"

    assert _offered(edc, foreign["@id"])
    assert edc.assets[foreign["@id"]] == foreign


def test_unpublish_deletes_its_own_offer():
    connector = _connector(client=InMemoryEDC())
    connector.publish_node(AbstractAsset(uri=NODE))

    assert connector.unpublish_node(NODE) == "deleted"

    assert connector.client.assets == {}
    assert connector.client.contracts == {}


# -------------------------------------------------------------- withdraw


def test_withdraw_removes_only_its_own_offers_and_keeps_agreements():
    """Withdrawing (a deleted dataspace, BE-20): its offers under the current
    and the old id go; an asset with a contract agreement stays, no longer
    offered; offers of another dataspace or workspace stay."""
    connector = _connector(client=InMemoryEDC())
    connector.publish_node(AbstractAsset(uri=NODE))
    connector.publish_node(AbstractAsset(uri=OTHER_NODE))
    edc = connector.client
    agreed = edc_asset_id(OTHER_NODE, DS_A, WS_A)
    edc.agreements.add(agreed)
    edc._add(_legacy(NODE, DS_A, WS_A))
    foreign = [_asset(NODE, DS_B, WS_A), _legacy(OTHER_NODE, DS_A, WS_B)]
    for asset in foreign:
        edc._add(asset)
    foreign.append(_asset(NODE, DS_A, WS_B))
    edc._add(foreign[-1])

    assert connector.withdraw_offers([NODE, OTHER_NODE]) == []

    assert set(edc.assets) == {agreed} | {a["@id"] for a in foreign}
    assert not _offered(edc, agreed)
    assert all(_offered(edc, a["@id"]) for a in foreign)


@pytest.mark.parametrize("failing", ["contract", "asset", "old asset"])
def test_withdraw_reports_offers_it_could_not_remove(failing):
    connector = _connector(client=InMemoryEDC())
    connector.publish_node(AbstractAsset(uri=NODE))
    connector.publish_node(AbstractAsset(uri=OTHER_NODE))
    edc = connector.client
    edc._add(_legacy(NODE, DS_A, WS_A))
    asset_id = edc_asset_id(NODE, DS_A, WS_A)
    edc.failing.add(
        {
            "contract": contract_definition_id_for(asset_id),
            "asset": asset_id,
            "old asset": legacy_edc_asset_id(NODE),
        }[failing]
    )

    assert connector.withdraw_offers([NODE, OTHER_NODE]) == [NODE]

    assert edc_asset_id(OTHER_NODE, DS_A, WS_A) not in edc.assets
