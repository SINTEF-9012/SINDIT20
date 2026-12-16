#!/usr/bin/env python3
"""Seed the simplified "Nordic Test Lab" demo into SINDIT through its REST API.

Three nodes, chosen to show three things:

* Climate Testing Service  - a service offer (static properties)
* Climate Chamber CC-01    - equipment with a datasheet in MinIO (S3 connection) and
                             live temperature + status over MQTT (with --mqtt-host)
* Test Report TC-2026-014  - an internal record that is NOT shared via the dataspace

Links: Service --uses--> Chamber, Report --derivedFrom--> Service.

Only the Python standard library is used. Re-running is safe: every node has a
deterministic URI, and the seeder sends ``overwrite=true``, so SINDIT's create
endpoints replace an existing demo node instead of answering 409 (an existing
S3 property is kept, see below).

Usage:
    python examples/seed_nordic_test_lab.py --api http://localhost:9017 \
        --username <user> [--mqtt-host <broker>] --workspace NordicTestLab \
        [--s3-connection <uri> --s3-bucket sindit-demo --s3-key <key>]
    python examples/seed_nordic_test_lab.py ... --reset   # delete the demo nodes again

--api, --username and --mqtt-host can also come from the environment
(SINDIT_API, SINDIT_USERNAME, SINDIT_MQTT_HOST). The MQTT broker is named as the
SINDIT backend reaches it; without one, the MQTT connection and the chamber's
live properties are left out. The password is asked for (or set SINDIT_PASSWORD;
there is no option for it: shell history would keep it). The seeder makes
--workspace the user's current workspace.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

XSD = "http://www.w3.org/2001/XMLSchema#"
QUDT = "http://qudt.org/vocab/unit/"

CLIMATE_TOPIC = "nordic-test-lab/cc01/climate"
STATUS_TOPIC = "nordic-test-lab/cc01/status"

# Static properties: (slug, name, value, xsd type, QUDT unit or None)
SERVICE_PROPS = [
    ("standards", "Applicable standards", "IEC 60068-2-1, -2-2, -2-78", "string", None),
    ("lead-time", "Typical lead time (weeks)", 2, "integer", None),
]
CHAMBER_PROPS = [
    ("temp-range", "Temperature range", "-70 to +180 °C", "string", None),
]
REPORT_PROPS = [
    ("result", "Result", "Pass", "string", None),
    ("max-deviation", "Max temperature deviation", 0.4, "float", "DEG_C"),
]

# Live MQTT properties on the chamber: (slug, name, topic, JSON field, xsd, unit)
CHAMBER_STREAMS = [
    (
        "live-temperature",
        "Chamber temperature (live)",
        CLIMATE_TOPIC,
        "temperature",
        "float",
        "DEG_C",
    ),
    ("live-status", "Chamber status (live)", STATUS_TOPIC, "status", "string", None),
]

ASSETS = {
    # slug: (label, assetType, description)
    "svc-climate-testing": (
        "Climate Testing Service",
        "Service",
        "Temperature and humidity testing of components and products.",
    ),
    "climate-chamber-cc01": (
        "Climate Chamber CC-01",
        "Equipment",
        "Walk-in climate chamber. Datasheet in MinIO, live readings over MQTT.",
    ),
    "test-report-tc-2026-014": (
        "Test Report TC-2026-014",
        "Test record",
        "Completed customer test. Internal - not shared via the dataspace.",
    ),
}

RELATIONSHIPS = [
    (
        "uses",
        "svc-climate-testing",
        "climate-chamber-cc01",
        "Service is performed with",
    ),
    (
        "derivedFrom",
        "test-report-tc-2026-014",
        "svc-climate-testing",
        "Report delivered under",
    ),
]

# Nodes to publish to the dataspace in the demo (the report stays internal).
PUBLISH_SUGGESTION = ["svc-climate-testing", "climate-chamber-cc01"]


# ----------------------------------------------------------------- HTTP helpers
class ApiError(RuntimeError):
    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.code = code


class Api:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.token: str | None = None

    def _call(self, method, path, *, params=None, body=None, form=None):
        url = f"{self.base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Accept": "application/json"}
        data = None
        if form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            raise ApiError(
                f"{method} {path} -> HTTP {e.code}: {detail}", e.code
            ) from None

    def login(self, username, password):
        res = self._call(
            "POST", "/token", form={"username": username, "password": password}
        )
        self.token = res["access_token"]

    def get(self, path, **params):
        return self._call("GET", path, params=params or None)

    def post(self, path, body=None, **params):
        return self._call("POST", path, params=params or None, body=body)

    def delete(self, path, **params):
        return self._call("DELETE", path, params=params or None)


def uri_prefix_from_workspace(ws_uri: str) -> str:
    """Same rule as the frontend's create-node modal: up to the last '#' or '/'."""
    idx = max(ws_uri.rfind("#"), ws_uri.rfind("/"))
    return ws_uri[: idx + 1] if idx >= 0 else ws_uri + "#"


# ----------------------------------------------------------------- seeding
def static_prop(uri, name, value, xsd_type, unit):
    payload = {
        "uri": uri,
        "label": name,
        "propertyName": name,
        "propertyValue": value,
        "propertyDataType": {"uri": XSD + xsd_type},
    }
    if unit:
        payload["propertyUnit"] = {"uri": QUDT + unit}
    return payload


def node_exists(api: Api, uri: str) -> bool:
    """Whether the workspace has the node; any answer but 404 stops the seed."""
    try:
        return bool(api.get("/kg/node", node_uri=uri, depth=0))
    except ApiError as e:
        if e.code == 404:
            return False
        raise


def wait_connected(api: Api, uri: str, timeout: int = 60) -> bool:
    print(f"  conn   waiting up to {timeout} s for the broker...", flush=True)
    end = time.time() + timeout
    while time.time() < end:
        node = api.get("/kg/node", node_uri=uri, depth=1) or {}
        if str(node.get("isConnected")).lower() == "true":
            return True
        time.sleep(3)
    return False


def seed(api: Api, prefix: str, args) -> None:
    def u(slug: str) -> str:
        return f"{prefix}ntl-{slug}"

    # MQTT connection (cluster-internal broker; SINDIT and the simulator use it)
    mqtt_uri = u("demo-mqtt")
    if args.mqtt_host:
        api.post(
            "/kg/connection",
            {
                "uri": mqtt_uri,
                "label": "Demo MQTT broker",
                "type": "MQTT",
                "host": args.mqtt_host,
                "port": args.mqtt_port,
                "connectionDescription": (
                    "Demo broker with simulated climate-chamber data"
                ),
            },
            overwrite="true",
        )
        ok = wait_connected(api, mqtt_uri)
        print(
            f"  conn   Demo MQTT broker ({args.mqtt_host}:{args.mqtt_port})"
            f" connected={ok}"
        )

    prop_refs: dict[str, list[dict]] = {}

    def add_static(asset_slug, props):
        refs = prop_refs.setdefault(asset_slug, [])
        for slug, name, value, xsd_type, unit in props:
            uri = u(f"{asset_slug}-{slug}")
            api.post(
                "/kg/asset_property",
                static_prop(uri, name, value, xsd_type, unit),
                overwrite="true",
            )
            refs.append({"uri": uri})

    add_static("svc-climate-testing", SERVICE_PROPS)
    add_static("climate-chamber-cc01", CHAMBER_PROPS)
    add_static("test-report-tc-2026-014", REPORT_PROPS)

    # Live MQTT properties on the chamber (without a broker: those an earlier
    # run stored stay linked, as they are)
    kept = 0
    for slug, name, topic, field, xsd_type, unit in CHAMBER_STREAMS:
        uri = u(f"climate-chamber-cc01-{slug}")
        if not args.mqtt_host:
            if node_exists(api, uri):
                prop_refs["climate-chamber-cc01"].append({"uri": uri})
                kept += 1
            continue
        payload = {
            "uri": uri,
            "label": name,
            "propertyName": name,
            "propertyDataType": {"uri": XSD + xsd_type},
            "propertyConnection": {"uri": mqtt_uri},
            "streamingTopic": topic,
            "streamingPath": field,
        }
        if unit:
            payload["propertyUnit"] = {"uri": QUDT + unit}
        api.post("/kg/streaming_property", payload, overwrite="true")
        prop_refs["climate-chamber-cc01"].append({"uri": uri})
        print(f"  mqtt   {name}: topic {topic}, field '{field}'")
    if not args.mqtt_host and kept:
        print(
            f"  mqtt   no --mqtt-host: kept {kept} live properties of an earlier run"
            " and their MQTT connection, as they are (--reset deletes them)"
        )
    elif not args.mqtt_host:
        print(
            "  mqtt   no --mqtt-host: no new MQTT connection or live properties"
            " (run again with --mqtt-host <broker> to add them)"
        )

    # Datasheet in MinIO through an existing S3 connection (optional)
    if args.s3_connection:
        uri = u("climate-chamber-cc01-datasheet-pdf")
        try:
            exists = bool(api.get("/kg/node", node_uri=uri, depth=0))
        except RuntimeError:
            exists = False
        if exists:
            # An existing S3 property is linked, not re-saved: the seeder leaves
            # it and its object as they are.
            prop_refs["climate-chamber-cc01"].append({"uri": uri})
            print(f"  s3     Datasheet (PDF): kept existing property ({uri})")
            args.s3_connection = None
    if args.s3_connection:
        api.post(
            "/kg/s3_object",
            {
                "uri": uri,
                "label": "Datasheet (PDF)",
                "propertyName": "Datasheet (PDF)",
                "propertyDescription": "Equipment datasheet stored in MinIO",
                "propertyConnection": {"uri": args.s3_connection},
                "bucket": args.s3_bucket,
                "key": args.s3_key,
            },
        )
        prop_refs["climate-chamber-cc01"].append({"uri": uri})
        print(f"  s3     Datasheet (PDF): {args.s3_bucket}/{args.s3_key}")

    for slug, (label, asset_type, description) in ASSETS.items():
        api.post(
            "/kg/asset",
            {
                "uri": u(slug),
                "label": label,
                "assetType": asset_type,
                "assetDescription": description,
                "assetProperties": prop_refs.get(slug, []),
            },
            overwrite="true",
        )
        print(
            f"  asset  {label:<26} ({asset_type}, "
            f"{len(prop_refs.get(slug, []))} properties)"
        )

    for rel_type, src, tgt, desc in RELATIONSHIPS:
        api.post(
            "/kg/relationship",
            {
                "uri": u(f"rel-{rel_type}-{src}-{tgt}"),
                "relationshipType": rel_type,
                "relationshipDescription": desc,
                "relationshipSource": {"uri": u(src)},
                "relationshipTarget": {"uri": u(tgt)},
            },
        )
        print(f"  link   {ASSETS[src][0]} --{rel_type}--> {ASSETS[tgt][0]}")

    print("\nPublish these to the dataspace in the demo (the report stays internal):")
    for slug in PUBLISH_SUGGESTION:
        print(f"  {u(slug)}")


def relationship_uris(prefix: str) -> list[str]:
    return [f"{prefix}ntl-rel-{t}-{s}-{g}" for t, s, g, _ in RELATIONSHIPS]


def all_uris(prefix: str, include_s3: bool) -> list[str]:
    def u(slug: str) -> str:
        return f"{prefix}ntl-{slug}"

    uris = relationship_uris(prefix)
    uris += [u(f"svc-climate-testing-{p[0]}") for p in SERVICE_PROPS]
    uris += [u(f"climate-chamber-cc01-{p[0]}") for p in CHAMBER_PROPS + CHAMBER_STREAMS]
    uris += [u(f"test-report-tc-2026-014-{p[0]}") for p in REPORT_PROPS]
    if include_s3:
        uris.append(u("climate-chamber-cc01-datasheet-pdf"))
    uris += [u(slug) for slug in ASSETS]
    uris.append(u("demo-mqtt"))
    return uris


def delete_relationship(api: Api, uri: str) -> None:
    """`DELETE /kg/node` refuses relationships (404); a 404 here means gone."""
    try:
        api.delete("/kg/relationship", relationship_uri=uri)
    except ApiError as e:
        if e.code != 404:
            raise


def reset(api: Api, prefix: str, args) -> None:
    uris = all_uris(prefix, include_s3=bool(args.s3_connection))
    relationships = set(relationship_uris(prefix))
    for uri in uris:
        try:
            if uri in relationships:
                delete_relationship(api, uri)
            else:
                api.delete("/kg/node", node_uri=uri)
        except RuntimeError as e:
            print(f"  skip {uri}: {e}")
    print(f"Deleted up to {len(uris)} demo nodes (files in MinIO are not touched).")


class NoPasswordOption(argparse.Action):
    """--password is refused without echoing its value (argparse would)."""

    def __call__(self, parser, namespace, values, option_string=None):
        parser.error(
            "there is no --password option (shell history would keep it):"
            " the seeder asks for the password, or set SINDIT_PASSWORD"
        )


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--api",
        default=os.environ.get("SINDIT_API", "http://localhost:9017"),
        help="the SINDIT API's URL (or SINDIT_API; default %(default)s)",
    )
    ap.add_argument(
        "--username",
        default=os.environ.get("SINDIT_USERNAME"),
        help="the SINDIT user to sign in as (or SINDIT_USERNAME); the password"
        " is asked for, or read from SINDIT_PASSWORD",
    )
    ap.add_argument(
        "--password", nargs="?", action=NoPasswordOption, help=argparse.SUPPRESS
    )
    ap.add_argument(
        "--workspace",
        default="NordicTestLab",
        help="the workspace to seed, created if missing; it becomes the user's"
        " current workspace (default %(default)s)",
    )
    ap.add_argument(
        "--mqtt-host",
        default=os.environ.get("SINDIT_MQTT_HOST"),
        help="the MQTT broker's host as the backend reaches it (or"
        " SINDIT_MQTT_HOST); without it, no new MQTT connection or live"
        " properties",
    )
    ap.add_argument(
        "--mqtt-port",
        type=int,
        default=1883,
        help="the MQTT broker's port (default %(default)s)",
    )
    ap.add_argument(
        "--s3-connection",
        help="URI of an existing S3 connection in SINDIT; with it, the chamber"
        " gets its datasheet as an S3 object",
    )
    ap.add_argument(
        "--s3-bucket",
        default="sindit-demo",
        help="the datasheet's bucket (default %(default)s)",
    )
    ap.add_argument(
        "--s3-key",
        default="nordic-test-lab/datasheets/CC01-datasheet.pdf",
        help="the datasheet's object key (default %(default)s)",
    )
    ap.add_argument(
        "--reset",
        action="store_true",
        help="delete the demo nodes instead (files in MinIO are kept)",
    )
    return ap


def main() -> int:
    ap = parser()
    args = ap.parse_args()

    if not args.username:
        ap.error("--username (or SINDIT_USERNAME) is required")
    password = os.environ.get("SINDIT_PASSWORD") or getpass.getpass(
        f"SINDIT password for {args.username}: "
    )

    api = Api(args.api)
    api.login(args.username, password)
    ws = api.post("/ws/switch", workspace_name=args.workspace)
    ws_uri = (ws or {}).get("uri") or api.get("/ws/get")["uri"]
    prefix = uri_prefix_from_workspace(ws_uri)
    print(f"Workspace: {ws_uri}\nNode URI prefix: {prefix}ntl-\n")

    (reset if args.reset else seed)(api, prefix, args)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RuntimeError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
