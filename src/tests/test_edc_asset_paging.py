"""The EDC asset listing reads every page (BE-64).

The EDC answers a QuerySpec without ``limit`` with its default page (50
assets in EDC 0.18.1). Before this fix ``list_assets`` sent one such query,
so the sync inventory and ``GET /dataspace/catalog`` missed every asset past
the first page. Here the real ``EDCManagementClient`` runs on a stand-in HTTP
client that pages as the EDC does.
"""

from types import SimpleNamespace

import pytest

from sindit.dataspace.edc_client import EDCManagementClient, EDCManagementClientError

EDC_DEFAULT_LIMIT = 50


class PagingEDC:
    """Answers ``POST /v3/assets/request`` from ``assets`` by ``offset`` and
    ``limit`` (default 50, as the EDC); ``ignore_offset`` answers the first
    page every time. Records the request bodies."""

    def __init__(self, count, ignore_offset=False):
        self.assets = [{"@id": f"sindit-{i:04d}"} for i in range(count)]
        self.ignore_offset = ignore_offset
        self.bodies = []

    def _ordered(self, query):
        """Sorted by id when asked; otherwise in an order that differs on
        every request (a store without ORDER BY may do so)."""
        if (query.get("sortField"), query.get("sortOrder")) == ("id", "ASC"):
            return sorted(self.assets, key=lambda a: a["@id"])
        shift = len(self.bodies) * 7 % max(len(self.assets), 1)
        return self.assets[shift:] + self.assets[:shift]

    def post(self, path, json=None, **kwargs):
        assert path == "/v3/assets/request"
        self.bodies.append(json)
        offset = 0 if self.ignore_offset else json.get("offset", 0)
        limit = json.get("limit", EDC_DEFAULT_LIMIT)
        page = self._ordered(json)[offset : offset + limit]
        return SimpleNamespace(status_code=200, json=lambda: list(page))


def _client(edc):
    client = EDCManagementClient(endpoint="http://edc.invalid/management")
    client._client = edc
    return client


@pytest.mark.parametrize("count", [0, 1, 49, 50, 51, 100, 120])
def test_the_listing_returns_every_asset(count):
    """120 assets are three pages; before the fix only the first 50 came."""
    edc = PagingEDC(count)

    listed = _client(edc).list_assets()

    assert [a["@id"] for a in listed] == sorted(a["@id"] for a in edc.assets)
    limit = EDCManagementClient.LIST_PAGE_SIZE
    assert [b["offset"] for b in edc.bodies] == list(
        range(0, count // limit * limit + 1, limit)
    )
    assert {b["limit"] for b in edc.bodies} == {limit}
    assert all(b["sortField"] == "id" and b["sortOrder"] == "ASC" for b in edc.bodies)


def test_the_query_is_kept_on_every_page():
    edc = PagingEDC(120)
    criterion = {"operandLeft": "id", "operator": "like", "operandRight": "sindit-%"}

    _client(edc).list_assets({"filterExpression": [criterion], "offset": 7})

    assert len(edc.bodies) == 3
    assert all(b["filterExpression"] == [criterion] for b in edc.bodies)
    assert [b["offset"] for b in edc.bodies] == [0, 50, 100]


def test_an_asset_moved_onto_the_next_page_is_listed_once():
    """An asset added before the second page shifts the last asset of the
    first page onto it."""
    edc = PagingEDC(60)
    post = edc.post

    def post_then_insert(path, json=None, **kwargs):
        response = post(path, json=json, **kwargs)
        if len(edc.bodies) == 1:
            edc.assets.insert(0, {"@id": "sindit-0000a"})
        return response

    edc.post = post_then_insert

    listed = [a["@id"] for a in _client(edc).list_assets()]

    assert len(listed) == len(set(listed)) == 60
    assert "sindit-0049" in listed


def test_an_edc_that_ignores_the_offset_raises_instead_of_looping():
    edc = PagingEDC(120, ignore_offset=True)

    with pytest.raises(EDCManagementClientError):
        _client(edc).list_assets()

    assert len(edc.bodies) == 2
