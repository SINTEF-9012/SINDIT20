"""Unpublish and sync keep consumers' contract agreements (BE-73, decision 11).

Before this fix ``DELETE /dataspace/publish`` and sync's removal of unlisted
offers called ``EDCManagementClient.delete_asset``: on 409 (an agreement
references the asset) it listed the asset's agreements, deleted them and
deleted the asset again. EDC 0.18.1 has no agreement delete (405), and
decision 11 keeps them anyway. Now both delete the contract definition, then
the asset unless an agreement references it, and never send an agreement
request. The real client and ``DataspaceConnector`` run on a stand-in HTTP
EDC that records every request.
"""

from types import SimpleNamespace
from urllib.parse import quote

import pytest

from sindit.dataspace.connector_dataspace import DataspaceConnector
from sindit.dataspace.edc_client import EDCManagementClient, EDCManagementClientError
from sindit.dataspace.edc_mapping import (
    build_http_asset,
    contract_definition_id_for,
    edc_asset_id,
)

NS = "http://example.org/test#"
DS, WS = NS + "dataspace", NS + "workspace"
NODE = NS + "node"
BASE_URL = "http://sindit.invalid:9017"
ASSET_ID = edc_asset_id(NODE, DS, WS)
CD_ID = contract_definition_id_for(ASSET_ID)


def _response(status, body=None):
    return SimpleNamespace(status_code=status, json=lambda: body)


class StandInEDC:
    """Assets and contract definitions by id; ``agreed`` holds the ids of
    assets a contract agreement references (deleting one answers 409, as EDC
    0.18.1 does). Agreement requests answer as EDC 0.18.1 (query: the
    agreements, delete: 405). ``calls`` has ``(method, path)`` of every
    request; ``failing`` paths answer 500."""

    def __init__(self, *assets, agreed=()):
        self.assets = {a["@id"]: a for a in assets}
        self.contracts = {contract_definition_id_for(i): {} for i in self.assets}
        self.agreed = set(agreed)
        self.failing = set()
        self.calls = []

    def _call(self, method, path):
        self.calls.append((method, path))
        return _response(500) if path in self.failing else None

    def get_raw(self, path, **kwargs):
        failed = self._call("GET", path)
        if failed:
            return failed
        asset = self.assets.get(path.rsplit("/", 1)[-1])
        return _response(404) if asset is None else _response(200, asset)

    def post(self, path, json=None, **kwargs):
        failed = self._call("POST", path)
        if failed:
            return failed
        if path == "/v3/assets/request":
            start, stop = json["offset"], json["offset"] + json["limit"]
            return _response(200, list(self.assets.values())[start:stop])
        if path == "/v3/contractagreements/request":
            return _response(
                200, [{"@id": "agreement", "assetId": a} for a in self.agreed]
            )
        assert path == "/v3/policydefinitions", path
        return _response(200, {"@id": json["@id"]})

    def delete(self, path, **kwargs):
        failed = self._call("DELETE", path)
        if failed:
            return failed
        kind, some_id = path.split("/")[-2:]
        if kind == "contractagreements":
            return _response(405)
        if kind == "contractdefinitions":
            return _response(
                204 if self.contracts.pop(some_id, None) is not None else 404
            )
        assert kind == "assets", path
        if some_id in self.agreed:
            return _response(409)
        return _response(204 if self.assets.pop(some_id, None) is not None else 404)

    def agreement_requests(self):
        return [c for c in self.calls if "agreement" in c[1]]


def _connector(edc):
    connector = DataspaceConnector(
        endpoint="http://edc.invalid/management",
        sindit_api_base_url=BASE_URL,
        sindit_workspace_uri=WS,
        uri=DS,
        kg_connector=SimpleNamespace(load_node_by_uri=lambda uri: None),
    )
    client = EDCManagementClient(endpoint="http://edc.invalid/management")
    client._client = edc
    connector.client = client
    return connector


def _offer():
    asset = build_http_asset(
        SimpleNamespace(uri=NODE),
        sindit_api_base_url=BASE_URL,
        dataspace_uri=DS,
        workspace_uri=WS,
    )
    asset["@id"] = asset["dataAddress"]["name"] = ASSET_ID
    return asset


def _unpublish(connector):
    return connector.unpublish_node(NODE)


def _sync(connector):
    """The node is no longer listed: sync removes its offer. Returns the
    number of assets it removed."""
    summary = connector.sync(SimpleNamespace(dataspaceAssets=[]))
    assert connector.last_sync_complete
    return summary["removed"]


@pytest.mark.parametrize(
    "withdraw, expected",
    [(_unpublish, "referenced"), (_sync, 0)],
    ids=["unpublish", "sync"],
)
def test_an_asset_with_an_agreement_is_kept_without_its_offer(withdraw, expected):
    edc = StandInEDC(_offer(), agreed=[ASSET_ID])

    assert withdraw(_connector(edc)) == expected

    assert ASSET_ID in edc.assets
    assert CD_ID not in edc.contracts
    assert edc.agreement_requests() == []


@pytest.mark.parametrize(
    "withdraw, expected",
    [(_unpublish, "deleted"), (_sync, 1)],
    ids=["unpublish", "sync"],
)
def test_an_asset_without_an_agreement_is_deleted(withdraw, expected):
    edc = StandInEDC(_offer())

    assert withdraw(_connector(edc)) == expected

    assert edc.assets == {} and edc.contracts == {}
    assert edc.agreement_requests() == []


@pytest.mark.parametrize("withdraw", [_unpublish, _sync], ids=["unpublish", "sync"])
def test_the_asset_stays_when_its_contract_definition_cannot_be_deleted(withdraw):
    """An asset whose contract definition is still there stays, so a retry
    (the next sync) deletes both."""
    edc = StandInEDC(_offer())
    edc.failing.add(f"/v3/contractdefinitions/{CD_ID}")
    connector = _connector(edc)

    if withdraw is _unpublish:
        with pytest.raises(EDCManagementClientError):
            _unpublish(connector)
    else:
        connector.sync(SimpleNamespace(dataspaceAssets=[]))
        assert not connector.last_sync_complete

    assert ASSET_ID in edc.assets
    assert ("DELETE", f"/v3/assets/{ASSET_ID}") not in edc.calls


def test_an_offer_read_that_is_no_json_fails_only_that_offer():
    """A 200 answer to reading one unlisted offer that is not JSON: sync goes
    on, reports the node and is incomplete, and the error names no body
    (B3.4c; before: the decoding error ended the whole sync)."""
    edc = StandInEDC(_offer())
    get_raw = edc.get_raw

    def garbled(path, **kwargs):
        response = get_raw(path, **kwargs)
        if path == f"/v3/assets/{ASSET_ID}":
            return SimpleNamespace(
                status_code=200, json=lambda: (_ for _ in ()).throw(ValueError("x"))
            )
        return response

    edc.get_raw = garbled
    connector = _connector(edc)

    summary = connector.sync(SimpleNamespace(dataspaceAssets=[]))

    assert summary["failed"] == {NODE: "EDC unpublish failed"}
    assert not connector.last_sync_complete
    assert ASSET_ID in edc.assets and CD_ID in edc.contracts
    with pytest.raises(EDCManagementClientError, match="not JSON$"):
        connector.client.get_asset(ASSET_ID)


def test_the_client_has_no_agreement_delete():
    for name in ("delete_asset", "delete_agreement", "list_agreements_for_asset"):
        assert not hasattr(EDCManagementClient, name)


@pytest.mark.parametrize("change", ["gone", "other workspace", "no workspace"])
def test_sync_withdraws_an_unlisted_offer_only_as_it_is_now(change):
    """Sync reads an unlisted offer again by id before withdrawing it: one
    that is gone, or now names another workspace or none, is left alone."""
    offer = _offer()
    edc = StandInEDC(offer)
    get_raw = edc.get_raw

    def changed(path, **kwargs):
        response = get_raw(path, **kwargs)
        if change == "gone":
            return _response(404)
        current = response.json()
        query = current["dataAddress"]["queryParams"]
        workspace = NS + "other-workspace" if change == "other workspace" else ""
        current["dataAddress"]["queryParams"] = query.replace(
            quote(WS, safe=""), quote(workspace, safe="")
        )
        assert current["dataAddress"]["queryParams"] != query
        return _response(200, current)

    edc.get_raw = changed

    assert _sync(_connector(edc)) == 0

    assert edc.assets == {ASSET_ID: offer}
    assert CD_ID in edc.contracts
