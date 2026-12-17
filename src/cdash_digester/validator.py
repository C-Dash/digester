"""
CDASH Validator Module

Validates CDASH resources (Places, Item Sets) using the Omeka-S REST API,
with offline fallback to previously cached batch-database records.

PYTHONPATH=src python -m cdash_digester.validator place 196223
PYTHONPATH=src python -m cdash_digester.validator --api <root> place 196223

Coordinates are read from the Omeka **Mapping 2.x** module only
(`o-module-mapping:feature`, GeoJSON geometry in [lng, lat] order). A server
still answering in the Mapping 1.x shape (`o-module-mapping:marker`) is
reported as an error rather than silently yielding blank coordinates.
"""

import json
import requests
from typing import Optional, Tuple

# ---------------------------------------------------------------------------
# API configuration
# ---------------------------------------------------------------------------

from .constants import (  # noqa: F401  (re-exported for callers/tests)
    DEFAULT_API_BASE, STAGE_API_BASE, normalize_api_base,
)

_FEATURE_KEY = "o-module-mapping:feature"
_MARKER_KEY = "o-module-mapping:marker"       # Mapping 1.x — not supported
_GEO_TYPE_KEY = "o-module-mapping:geography-type"
_GEO_COORDS_KEY = "o-module-mapping:geography-coordinates"

_RESOURCE_TEMPLATES = {
    "place":  4,
    "folder": 8,
    "doc":    5,
}

_ENDPOINT_PATHS = {
    "place":  "items",
    "folder": "item_sets",
    "doc":    "items",
}


class MappingVersionError(Exception):
    """The server answered in the Omeka Mapping 1.x shape (markers)."""


# ---------------------------------------------------------------------------
# Geometry — GeoJSON coordinates are [lng, lat]
# ---------------------------------------------------------------------------

def _flatten_positions(coords) -> list:
    """Every [x, y] position in a (possibly nested) GeoJSON coordinate array."""
    if (isinstance(coords, (list, tuple)) and len(coords) >= 2
            and all(isinstance(c, (int, float, str)) for c in coords[:2])):
        return [(float(coords[0]), float(coords[1]))]
    out = []
    for part in coords:
        out.extend(_flatten_positions(part))
    return out


def _mean(points) -> Tuple[float, float]:
    n = len(points)
    return (sum(p[0] for p in points) / n, sum(p[1] for p in points) / n)


def _polygon_centroid(ring) -> Tuple[float, float]:
    """Area-weighted centroid of a ring (shoelace); vertex mean if degenerate."""
    pts = [(float(x), float(y)) for x, y, *_ in ring]
    if len(pts) > 1 and pts[0] == pts[-1]:
        pts = pts[:-1]
    a = cx = cy = 0.0
    for i in range(len(pts)):
        x0, y0 = pts[i]
        x1, y1 = pts[(i + 1) % len(pts)]
        cross = x0 * y1 - x1 * y0
        a += cross
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    if abs(a) < 1e-18:
        return _mean(pts)
    return (cx / (3 * a), cy / (3 * a))


def _line_centroid(line) -> Tuple[float, float]:
    """Length-weighted mean of segment midpoints; vertex mean if zero length."""
    pts = [(float(x), float(y)) for x, y, *_ in line]
    total = sx = sy = 0.0
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        seg = ((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5
        total += seg
        sx += seg * (x0 + x1) / 2
        sy += seg * (y0 + y1) / 2
    if total == 0:
        return _mean(pts)
    return (sx / total, sy / total)


def _centroid(geo_type: str, coords) -> Tuple[float, float]:
    """Planar centroid (x=lng, y=lat) of a GeoJSON geometry. Raises on bad input."""
    if geo_type == "Point":
        return (float(coords[0]), float(coords[1]))
    if geo_type == "Polygon":
        return _polygon_centroid(coords[0])          # outer ring
    if geo_type == "LineString":
        return _line_centroid(coords)
    pts = _flatten_positions(coords)                  # Multi* / unknown
    if not pts:
        raise ValueError("no coordinates")
    return _mean(pts)


def feature_latlon(item: dict) -> Tuple[Optional[float], Optional[float]]:
    """(lat, lon) for an Omeka item from its Mapping 2.x features.

    The first Point feature wins; with no Point, the centroid of the first
    feature. No features, or malformed geometry, gives (None, None).
    Raises MappingVersionError for a Mapping 1.x (marker-only) item.
    """
    features = item.get(_FEATURE_KEY) or []
    if not features and item.get(_MARKER_KEY):
        raise MappingVersionError()
    if not features:
        return None, None
    chosen = next((f for f in features if f.get(_GEO_TYPE_KEY) == "Point"),
                  features[0])
    try:
        lon, lat = _centroid(chosen.get(_GEO_TYPE_KEY),
                             chosen.get(_GEO_COORDS_KEY))
        return lat, lon
    except (KeyError, IndexError, TypeError, ValueError, ZeroDivisionError):
        return None, None


def probe(api_base: str, timeout: int = 10) -> Tuple[bool, str]:
    """Check that api_base is an Omeka S API and report its Mapping version."""
    base = normalize_api_base(api_base)
    try:
        r = requests.get(f"{base}/items", params={"per_page": 1,
                         "resource_template_id": _RESOURCE_TEMPLATES["place"]},
                         timeout=timeout)
    except requests.exceptions.RequestException as e:
        return False, f"Unreachable: {e}"
    if r.status_code != 200 or "Omeka-S-Total-Results" not in r.headers:
        return False, f"Not an Omeka S API (HTTP {r.status_code})"
    try:
        data = r.json()
    except ValueError:
        return False, "Not an Omeka S API (invalid JSON)"
    item = data[0] if data else {}
    if _FEATURE_KEY in item:
        return True, "Omeka S OK — Mapping 2.x"
    if _MARKER_KEY in item:
        return False, ("Omeka S OK, but Mapping 1.x (markers) — this build "
                       "reads Mapping 2.x features only")
    return True, "Omeka S OK — Mapping version not detected"


# ---------------------------------------------------------------------------
# CDASHValidator
# ---------------------------------------------------------------------------

class CDASHValidator:
    """Validates CDASH resources against the Omeka-S REST API."""

    def __init__(self, timeout: int = 10, api_base: Optional[str] = None):
        self.timeout = timeout
        self.session = requests.Session()
        self.api_base = api_base

    @property
    def api_base(self) -> str:
        return self._api_base

    @api_base.setter
    def api_base(self, url: Optional[str]):
        self._api_base = normalize_api_base(url)
        self.endpoints = {k: f"{self._api_base}/{path}"
                          for k, path in _ENDPOINT_PATHS.items()}

    # ------------------------------------------------- generic validation

    def validate_resource(self, resource_type: str,
                          resource_id: int) -> Tuple[str, str]:
        """Validate any resource type. Returns (status, title)."""
        if resource_type not in _RESOURCE_TEMPLATES:
            return f"ERROR: Unknown resource type '{resource_type}'", "Undefined"
        try:
            endpoint = self.endpoints[resource_type]
            template_id = _RESOURCE_TEMPLATES[resource_type]
            params = {"id": resource_id, "resource_template_id": template_id}
            response = self.session.get(endpoint, params=params,
                                        timeout=self.timeout)
            total = int(response.headers.get("Omeka-S-Total-Results", "0"))
            if response.status_code != 200:
                return f"ERROR: HTTP {response.status_code}", "Undefined"
            if total == 0:
                return (
                    f"Not found: no {resource_type} with ID {resource_id}",
                    "Undefined",
                )
            data = response.json()
            title = self._extract_title(data, resource_type)
            return f"Valid CDASH {resource_type}", title
        except requests.exceptions.RequestException as e:
            return f"ERROR: Request failed — {e}", "Undefined"
        except json.JSONDecodeError:
            return "ERROR: Invalid JSON response", "Undefined"
        except Exception as e:
            return f"ERROR: {e}", "Undefined"

    def _extract_title(self, data: list, resource_type: str) -> str:
        if not data:
            return "Undefined"
        item = data[0]
        try:
            if resource_type == "place":
                return item["cdash:placeItem"][0]["@value"]
            if resource_type in ("folder", "doc"):
                return item.get("o:title", "Undefined")
        except (KeyError, IndexError, TypeError):
            pass
        return "Undefined"

    # -------------------------------------------- place with DB integration

    def _extract_place_properties(self, data: list) -> dict:
        """Extract full place properties from an API response."""
        if not data:
            return {}
        item = data[0]

        def _val(key):
            try:
                return item[key][0]["@value"]
            except (KeyError, IndexError, TypeError):
                return None

        def _multi(key):
            try:
                vals = []
                for v in item.get(key, []):
                    if "@value" in v:
                        vals.append(v["@value"])
                    elif "o:id" in v:
                        vals.append(str(v["o:id"]))
                return ", ".join(vals) or None
            except (KeyError, TypeError):
                return None

        lat, lon = feature_latlon(item)   # may raise MappingVersionError

        return {
            # Two distinct Omeka properties, deliberately kept apart:
            # placeItem is the full item string ("105 Spring St - East End
            # Union") and is what every slug, filename and doc title is built
            # from; placeName is the proper/building name alone ("East End
            # Union") and is frequently absent.
            "place_item":   _val("cdash:placeItem"),
            "place_name":   _val("cdash:placeName"),
            "place_type":   _val("cdash:placeType"),
            "house_num":    _val("cdash:houseNum"),
            "street_name":  _val("cdash:streetName"),
            "street_sort":  _val("cdash:streetSort"),
            "neighborhood": _multi("cdash:Neighborhood"),
            "chc_dist":     _multi("cdash:chcDist"),
            "item_set_ids": _multi("o:item_set"),
            "lat":          lat,
            "lon":          lon,
        }

    def validate_place(self, place_id: int) -> Tuple[str, dict]:
        """Validate a place ID via the Omeka-S API.

        Returns (status, properties) where properties is a dict with all
        place fields (place_name, place_type, house_num, …) on success,
        or an empty dict on failure.  The caller (cdash_place) is
        responsible for caching and DB registration.
        """
        try:
            params = {
                "id": place_id,
                "resource_template_id": _RESOURCE_TEMPLATES["place"],
            }
            response = self.session.get(self.endpoints["place"], params=params,
                                        timeout=self.timeout)
            total = int(response.headers.get("Omeka-S-Total-Results", "0"))
            if response.status_code != 200 or total == 0:
                return f"Not found: place ID {place_id}", {}
            props = self._extract_place_properties(response.json())
            return "Valid CDASH place", props
        except MappingVersionError:
            return (f"ERROR: {self.api_base} uses Omeka Mapping module 1.x "
                    f"(o-module-mapping:marker) — this build reads Mapping "
                    f"2.7 features only", {})
        except requests.exceptions.RequestException as e:
            return f"ERROR: API unreachable — {e}", {}
        except Exception as e:
            return f"ERROR: {e}", {}

    # --------------------------------------------- folder validation

    def validate_folder(self, item_set_id: int) -> Tuple[str, str]:
        """Validate an Item Set ID via the Omeka-S API.

        Returns (status, folder_name).  The caller (cdash_folder) is
        responsible for caching and DB registration.
        """
        try:
            params = {
                "id": item_set_id,
                "resource_template_id": _RESOURCE_TEMPLATES["folder"],
            }
            response = self.session.get(self.endpoints["folder"], params=params,
                                        timeout=self.timeout)
            total = int(response.headers.get("Omeka-S-Total-Results", "0"))
            if response.status_code != 200 or total == 0:
                return f"Not found: item set ID {item_set_id}", ""
            name = self._extract_title(response.json(), "folder")
            return "Valid CDASH folder", name
        except requests.exceptions.RequestException as e:
            return f"ERROR: API unreachable — {e}", ""
        except Exception as e:
            return f"ERROR: {e}", ""

    def close(self):
        self.session.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import sys

    def _usage():
        print("Usage: python -m cdash_digester.validator [--api <url>] "
              "<resource_type> <id>")
        print("       resource_type: place | folder | doc")
        print("Example: python -m cdash_digester.validator place 196223")
        sys.exit(1)

    args = sys.argv[1:]
    api = None
    if args[:1] == ["--api"]:
        if len(args) < 2:
            _usage()
        api, args = args[1], args[2:]

    if len(args) != 2:
        _usage()

    resource_type = args[0].lower()
    try:
        resource_id = int(args[1])
    except ValueError:
        print(f"ERROR: id must be an integer, got '{args[1]}'")
        _usage()

    v = CDASHValidator(api_base=api)
    print(f"Omeka API: {v.api_base}")
    try:
        if resource_type == "place":
            status, props = v.validate_place(resource_id)
            print(f"Status: {status}")
            if props:
                for k, val in props.items():
                    print(f"  {k:<16s}: {val}")
        elif resource_type in ("folder", "doc"):
            status, title = v.validate_folder(resource_id) \
                if resource_type == "folder" \
                else v.validate_resource("doc", resource_id)
            print(f"Status: {status}")
            print(f"  title: {title}")
        else:
            print(f"ERROR: unknown resource type '{resource_type}'")
            _usage()
    finally:
        v.close()
