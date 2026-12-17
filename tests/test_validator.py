"""Tests for CDASHValidator — the Omeka-S REST client.

Network-free: the validator's requests.Session is replaced with a fake that
returns canned responses, so these exercise response handling (status codes,
the Omeka-S-Total-Results header, JSON shape) without touching the API.

This module had no coverage at all before; it is the only network-facing code
in the app, so it is the riskiest thing to refactor blind.
"""

import json

import pytest
import requests

from cdash_digester.validator import (
    DEFAULT_API_BASE, CDASHValidator, feature_latlon, normalize_api_base,
)


class _FakeResponse:
    def __init__(self, payload=None, status_code=200, total=None, raises=None):
        self._payload = payload if payload is not None else []
        self.status_code = status_code
        self._raises = raises
        # Omeka-S reports match count in a header, not the body.
        if total is None:
            total = len(self._payload)
        self.headers = {"Omeka-S-Total-Results": str(total)}

    def json(self):
        if self._raises is not None:
            raise self._raises
        return self._payload


class _FakeSession:
    """Stands in for requests.Session, recording calls."""

    def __init__(self, response=None, raise_on_get=None):
        self.response = response
        self.raise_on_get = raise_on_get
        self.calls = []

    def get(self, url, params=None, timeout=None):
        self.calls.append({"url": url, "params": params, "timeout": timeout})
        if self.raise_on_get is not None:
            raise self.raise_on_get
        return self.response

    def close(self):
        pass


def _validator(response=None, raise_on_get=None):
    v = CDASHValidator()
    v.session = _FakeSession(response, raise_on_get)
    return v


def _place_item(name="Main Place", **extra):
    item = {
        "cdash:placeItem":   [{"@value": name}],
        "cdash:placeType":   [{"@value": "Building"}],
        "cdash:houseNum":    [{"@value": "10"}],
        "cdash:streetName":  [{"@value": "Main St"}],
        "cdash:streetSort":  [{"@value": "Main St 0010"}],
        "cdash:Neighborhood": [{"@value": "Test"}],
        # Mapping 2.x: GeoJSON geometry, coordinates in [lng, lat] order.
        "o-module-mapping:feature": [_feature("Point", [-71.25, 42.5])],
    }
    item.update(extra)
    return item


def _feature(geo_type, coords):
    return {"o-module-mapping:geography-type": geo_type,
            "o-module-mapping:geography-coordinates": coords}


# --------------------------------------------------------------- validate_place

def test_validate_place_success_extracts_properties():
    v = _validator(_FakeResponse([_place_item("Mass Ave")]))
    status, props = v.validate_place(43296)

    assert "Valid" in status
    assert props["place_item"] == "Mass Ave"
    assert props["place_type"] == "Building"
    assert props["house_num"] == "10"
    assert props["lat"] == 42.5
    assert props["lon"] == -71.25
    # The place ID and template are sent as query params.
    assert v.session.calls[0]["params"]["id"] == 43296


def test_validate_place_keeps_item_and_name_apart():
    """cdash:placeItem and cdash:placeName are two different properties.

    They used to be collapsed: the validator read placeItem into the key
    place_name, so the item string was exported as both columns of place.csv
    and placeName was never fetched at all.
    """
    v = _validator(_FakeResponse([_place_item(
        "105 Spring St - East End Union",
        **{"cdash:placeName": [{"@value": "East End Union"}]},
    )]))
    status, props = v.validate_place(378)

    assert "Valid" in status
    assert props["place_item"] == "105 Spring St - East End Union"
    assert props["place_name"] == "East End Union"


def test_validate_place_without_a_proper_name_yields_none():
    """The common case: a plain address has a placeItem but no placeName."""
    v = _validator(_FakeResponse([_place_item("9-15 Berkshire St")]))
    _, props = v.validate_place(78396)

    assert props["place_item"] == "9-15 Berkshire St"
    assert props["place_name"] is None


def test_validate_place_not_found_when_total_is_zero():
    v = _validator(_FakeResponse([], total=0))
    status, props = v.validate_place(999)
    assert "Not found" in status
    assert props == {}


def test_validate_place_not_found_on_http_error():
    v = _validator(_FakeResponse([_place_item()], status_code=500, total=1))
    status, props = v.validate_place(1)
    assert "Not found" in status
    assert props == {}


def test_validate_place_reports_unreachable_api():
    v = _validator(raise_on_get=requests.exceptions.ConnectionError("no route"))
    status, props = v.validate_place(1)
    assert status.startswith("ERROR: API unreachable")
    assert props == {}


def test_validate_place_missing_fields_become_none():
    """A sparse item must not raise — absent properties come back as None."""
    v = _validator(_FakeResponse([{"cdash:placeItem": [{"@value": "Bare"}]}]))
    status, props = v.validate_place(7)
    assert "Valid" in status
    assert props["place_item"] == "Bare"
    assert props["place_name"] is None
    assert props["place_type"] is None
    assert props["lat"] is None and props["lon"] is None


def test_validate_place_multi_value_fields_are_joined():
    v = _validator(_FakeResponse([_place_item(**{
        "cdash:Neighborhood": [{"@value": "North"}, {"@value": "South"}],
        "o:item_set": [{"o:id": 101}, {"o:id": 102}],
    })]))
    _, props = v.validate_place(1)
    assert props["neighborhood"] == "North, South"
    assert props["item_set_ids"] == "101, 102"


def test_validate_place_bad_coordinates_become_none():
    v = _validator(_FakeResponse([_place_item(**{
        "o-module-mapping:feature": [_feature("Point", ["-71.0", "nope"])],
    })]))
    status, props = v.validate_place(1)
    assert "Valid" in status
    assert props["lat"] is None
    assert props["lon"] is None


# ------------------------------------------------------- Mapping 2.x geometry

def test_mapping_1x_marker_is_a_meaningful_error():
    item = _place_item()
    del item["o-module-mapping:feature"]
    item["o-module-mapping:marker"] = [
        {"o-module-mapping:lat": "42.5", "o-module-mapping:lng": "-71.25"}]
    v = _validator(_FakeResponse([item]))
    status, props = v.validate_place(1)
    assert status.startswith("ERROR")
    assert "Mapping module 1.x" in status
    assert DEFAULT_API_BASE in status
    assert props == {}


def test_place_without_features_is_valid_with_blank_coordinates():
    item = _place_item()
    del item["o-module-mapping:feature"]
    status, props = _validator(_FakeResponse([item])).validate_place(1)
    assert "Valid" in status
    assert (props["lat"], props["lon"]) == (None, None)


def test_point_is_preferred_over_an_earlier_polygon():
    item = {"o-module-mapping:feature": [
        _feature("Polygon", [[[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]]]),
        _feature("Point", [-71.1, 42.3]),
    ]}
    assert feature_latlon(item) == (42.3, -71.1)


def test_polygon_gives_its_centroid():
    square = [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]
    lat, lon = feature_latlon({"o-module-mapping:feature": [
        _feature("Polygon", square)]})
    assert (lat, lon) == pytest.approx((0.5, 0.5))


def test_polygon_centroid_is_area_weighted_not_a_vertex_mean():
    # L-shape: a 2x1 bar along the bottom plus a 1x1 block on its left end.
    # Area-weighted centroid is (5/6, 5/6); the mean of the six corners is
    # (1, 1), so a vertex-mean implementation fails here.
    ring = [[0, 0], [2, 0], [2, 1], [1, 1], [1, 2], [0, 2], [0, 0]]
    lat, lon = feature_latlon({"o-module-mapping:feature": [
        _feature("Polygon", [ring])]})
    assert lon == pytest.approx(5 / 6)
    assert lat == pytest.approx(5 / 6)   # symmetric about y = x
    # An asymmetric case pins the weighting: 3x1 bar with a 1x1 block on top.
    ring = [[0, 0], [3, 0], [3, 1], [1, 1], [1, 2], [0, 2], [0, 0]]
    lat, lon = feature_latlon({"o-module-mapping:feature": [
        _feature("Polygon", [ring])]})
    assert lon == pytest.approx((3 * 1.5 + 1 * 0.5) / 4)    # 1.25
    assert lat == pytest.approx((3 * 0.5 + 1 * 1.5) / 4)    # 0.75


def test_linestring_gives_its_length_weighted_centroid():
    # Segment of length 3 along x, then length 1 up: midpoints (1.5, 0) and
    # (3, 0.5), weighted 3:1.
    line = [[0, 0], [3, 0], [3, 1]]
    lat, lon = feature_latlon({"o-module-mapping:feature": [
        _feature("LineString", line)]})
    assert lon == pytest.approx((3 * 1.5 + 1 * 3) / 4)
    assert lat == pytest.approx((3 * 0 + 1 * 0.5) / 4)


def test_degenerate_polygon_falls_back_to_vertex_mean():
    ring = [[0, 0], [2, 0], [4, 0], [0, 0]]       # collinear: zero area
    lat, lon = feature_latlon({"o-module-mapping:feature": [
        _feature("Polygon", [ring])]})
    assert (lat, lon) == pytest.approx((0, 2))


def test_multipolygon_uses_the_vertex_mean():
    coords = [[[[0, 0], [2, 0], [2, 2], [0, 2]]]]
    lat, lon = feature_latlon({"o-module-mapping:feature": [
        _feature("MultiPolygon", coords)]})
    assert (lat, lon) == pytest.approx((1, 1))


@pytest.mark.parametrize("geo_type, coords", [
    ("Point", None),
    ("Point", []),
    ("Polygon", []),
    ("LineString", [["a", "b"], [1, 1]]),
    (None, None),
])
def test_malformed_geometry_gives_blank_coordinates(geo_type, coords):
    assert feature_latlon({"o-module-mapping:feature": [
        _feature(geo_type, coords)]}) == (None, None)


# --------------------------------------------------------------- API root

@pytest.mark.parametrize("given, expected", [
    ("https://host.example", "https://host.example/api"),
    ("https://host.example/", "https://host.example/api"),
    ("https://host.example/api", "https://host.example/api"),
    ("  https://host.example/api/  ", "https://host.example/api"),
    ("", DEFAULT_API_BASE),
    (None, DEFAULT_API_BASE),
])
def test_normalize_api_base(given, expected):
    assert normalize_api_base(given) == expected


def test_api_base_setter_redirects_requests():
    v = _validator(_FakeResponse([_place_item()]))
    v.validate_place(1)
    assert v.session.calls[-1]["url"] == f"{DEFAULT_API_BASE}/items"
    v.api_base = "https://stage.example/"
    v.validate_place(1)
    v.validate_folder(2)
    assert v.session.calls[-2]["url"] == "https://stage.example/api/items"
    assert v.session.calls[-1]["url"] == "https://stage.example/api/item_sets"


def test_api_base_constructor_argument():
    v = CDASHValidator(api_base="https://stage.example")
    assert v.api_base == "https://stage.example/api"
    assert v.endpoints["folder"] == "https://stage.example/api/item_sets"


# -------------------------------------------------------------- validate_folder

def test_validate_folder_success_returns_title():
    v = _validator(_FakeResponse([{"o:title": "Mass Ave Folder"}]))
    status, name = v.validate_folder(43111)
    assert "Valid" in status
    assert name == "Mass Ave Folder"


def test_validate_folder_not_found_when_total_is_zero():
    v = _validator(_FakeResponse([], total=0))
    status, name = v.validate_folder(404)
    assert "Not found" in status
    assert name == ""


def test_validate_folder_reports_unreachable_api():
    v = _validator(raise_on_get=requests.exceptions.Timeout("slow"))
    status, name = v.validate_folder(1)
    assert status.startswith("ERROR: API unreachable")
    assert name == ""


def test_validate_folder_untitled_item_is_undefined():
    v = _validator(_FakeResponse([{"o:id": 5}]))
    status, name = v.validate_folder(5)
    assert "Valid" in status
    assert name == "Undefined"


# ------------------------------------------------------------ validate_resource

def test_validate_resource_rejects_unknown_type():
    v = _validator(_FakeResponse([]))
    status, title = v.validate_resource("sandwich", 1)
    assert "Unknown resource type" in status
    assert title == "Undefined"
    assert v.session.calls == []   # never hits the network


@pytest.mark.parametrize("rtype,payload,expected", [
    ("place",  [{"cdash:placeItem": [{"@value": "P"}]}], "P"),
    ("folder", [{"o:title": "F"}], "F"),
    ("doc",    [{"o:title": "D"}], "D"),
])
def test_validate_resource_extracts_title_per_type(rtype, payload, expected):
    v = _validator(_FakeResponse(payload))
    status, title = v.validate_resource(rtype, 1)
    assert "Valid" in status
    assert title == expected


def test_validate_resource_http_error_is_reported():
    v = _validator(_FakeResponse([], status_code=404, total=1))
    status, title = v.validate_resource("place", 1)
    assert "HTTP 404" in status
    assert title == "Undefined"


def test_validate_resource_handles_invalid_json():
    v = _validator(_FakeResponse(
        [], total=1, raises=json.JSONDecodeError("bad", "doc", 0)))
    status, title = v.validate_resource("place", 1)
    assert status.startswith("ERROR")
    assert title == "Undefined"
