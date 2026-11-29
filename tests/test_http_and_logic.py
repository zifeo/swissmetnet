from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import sys
import threading

import pandas as pd
import pytest
import requests
from swissmetnet import data
from swissmetnet import main
from swissmetnet import stores


@contextmanager
def _http_server(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_request_retries_503_and_fails_fast_on_404(monkeypatch):
    monkeypatch.setattr(data.time, "sleep", lambda _: None)
    hits = {"flaky": 0, "missing": 0}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/flaky":
                hits["flaky"] += 1
                code = 503 if hits["flaky"] < 3 else 200
                self.send_response(code)
                self.end_headers()
                self.wfile.write(b"ok" if code == 200 else b"busy")
                return
            hits["missing"] += 1
            self.send_response(404)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    with _http_server(Handler) as base:
        resp = data._get(f"{base}/flaky")
        assert resp.content == b"ok"
        assert hits["flaky"] == 3

        with pytest.raises(requests.HTTPError) as exc:
            data._get(f"{base}/missing")
        assert exc.value.response.status_code == 404
        assert hits["missing"] == 1


def test_stac_pages_pagination_and_cycle_guard(monkeypatch):
    cursors_seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            cursor = body.get("cursor")
            cursors_seen.append(cursor)
            pages = {
                None: {
                    "features": [{"id": "f1"}],
                    "links": [{"rel": "next", "body": {"cursor": "c1"}}],
                },
                "c1": {
                    "features": [{"id": "f2"}],
                    "links": [{"rel": "next", "body": {"cursor": "c2"}}],
                },
                "c2": {
                    "features": [{"id": "f3"}],
                    "links": [{"rel": "next", "body": {"cursor": "c1"}}],
                },
            }
            payload = json.dumps(pages[cursor]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    with _http_server(Handler) as base:
        monkeypatch.setattr(data, "_STAC", base)
        features = data._stac_features(collections=["test"])
        assert [f["id"] for f in features] == ["f1", "f2", "f3"]
        assert cursors_seen == [None, "c1", "c2"]


def test_icon_grib_bytes_refreshes_expired_signed_url(monkeypatch):
    refreshed = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/expired.grib2":
                self.send_response(403)
                self.end_headers()
                return
            if self.path == "/fresh.grib2":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"GRIBfresh7777")
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            refreshed.append(body)
            host, port = self.server.server_address
            payload = {
                "features": [
                    {
                        "properties": {"expires": "2099-01-01T00:00:00Z"},
                        "assets": {
                            "grib": {"href": f"http://{host}:{port}/fresh.grib2"}
                        },
                    }
                ]
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def log_message(self, format, *args):
            pass

    with _http_server(Handler) as base:
        monkeypatch.setattr(data, "_STAC", base)
        asset = {
            "variable": "T_2M",
            "perturbed": False,
            "horizon": "P0DT06H00M00S",
            "href": f"{base}/expired.grib2",
            "key": "icon_ch2e/20261129T060000Z/T_2M/P0DT06H00M00S/ctrl.grib2",
        }
        body = data.icon_grib_bytes(asset, "2026-11-29T06:00:00Z")
        assert body == b"GRIBfresh7777"
        assert len(refreshed) == 1
        assert refreshed[0]["forecast:variable"] == "T_2M"
        assert refreshed[0]["forecast:perturbed"] is False


def test_latest_local_issue_skips_partial_inflight_issue(monkeypatch):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            payload = {
                "features": [
                    {
                        "assets": {
                            "a.b.202611291300.p1.csv": {"href": "https://ex/13_p1.csv"},
                            "a.b.202611291200.p1.csv": {"href": "https://ex/12_p1.csv"},
                            "a.b.202611291200.p2.csv": {"href": "https://ex/12_p2.csv"},
                            "a.b.202611291200.p3.csv": {"href": "https://ex/12_p3.csv"},
                        }
                    }
                ]
            }
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def log_message(self, format, *args):
            pass

    with _http_server(Handler) as base:
        monkeypatch.setattr(data, "_STAC", base)
        issue_at, assets = data._latest_local_issue()
        assert issue_at == pd.Timestamp("2026-11-29 12:00:00").to_pydatetime()
        assert set(assets) == {"p1", "p2", "p3"}


def test_sync_icon_ch2e_fast_path_and_partial_resume(monkeypatch):
    ref = "2026-11-29T06:00:00Z"
    total = len(data._ICON_VARS) * len(data._ICON_STEPS_H) * 2
    monkeypatch.setattr(data, "latest_complete_icon_ref", lambda: ref)

    class MemoryStore:
        def __init__(self, initial):
            self.keys = set(initial)
            self.saved = {}
            self.ensured = False

        def list_keys(self, prefix):
            return {k for k in self.keys if k.startswith(prefix)}

        def ensure_bucket(self):
            self.ensured = True

        def put_bytes(self, key, body):
            self.keys.add(key)
            self.saved[key] = body

    # Fast-path when already complete must not call icon_asset_list.
    stamp = ref.replace(":", "")
    full = MemoryStore({f"icon_ch2e/{stamp}/file_{i}.grib2" for i in range(total)})
    monkeypatch.setattr(
        data,
        "icon_asset_list",
        lambda _ref: (_ for _ in ()).throw(AssertionError("should not enumerate")),
    )
    data.sync_icon_ch2e(full)
    assert not full.saved

    # Partial resume only downloads missing keys.
    k_have = f"icon_ch2e/{stamp}/T_2M/P0DT00H00M00S/ctrl.grib2"
    k_miss = f"icon_ch2e/{stamp}/T_2M/P0DT06H00M00S/ctrl.grib2"
    partial = MemoryStore({k_have})
    monkeypatch.setattr(
        data,
        "icon_asset_list",
        lambda _ref: [
            {"key": k_have, "href": "unused"},
            {"key": k_miss, "href": "unused"},
        ],
    )
    monkeypatch.setattr(data, "icon_grib_bytes", lambda asset, _ref: b"GRIBdata7777")
    data.sync_icon_ch2e(partial)
    assert partial.ensured
    assert list(partial.saved) == [k_miss]
    assert partial.saved[k_miss] == b"GRIBdata7777"


def test_records_preserves_int_epoch_ms_and_nat_as_none():
    df = pd.DataFrame(
        {
            "station": ["BER", "GVE"],
            "Date": pd.to_datetime(["2026-11-29 12:00:00", pd.NaT]),
        }
    )
    rows = stores._records(df)
    assert rows[0]["Date"] == int(pd.Timestamp("2026-11-29 12:00:00").value // 10**6)
    assert type(rows[0]["Date"]) is int
    assert rows[1]["Date"] is None


def test_cli_rejects_icon_ch2e_with_mongo(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["swn", "-d", "icon_ch2e", "-s", "mongo"])
    with pytest.raises(SystemExit) as exc:
        main.run()
    assert exc.value.code == 2
    assert "icon_ch2e requires --storage s3" in capsys.readouterr().err


def test_mongo_insert_once_reraises_write_concern_error():
    import pymongo

    class FailingCollection:
        def insert_many(self, batch, ordered=False):
            raise pymongo.errors.BulkWriteError(
                {
                    "writeErrors": [{"code": 11000}],
                    "writeConcernErrors": [{"code": 64, "errmsg": "wtimeout"}],
                }
            )

    mongo = stores.Mongo.__new__(stores.Mongo)
    mongo.db = {"vqha98": FailingCollection()}
    df = pd.DataFrame({"Date": pd.to_datetime(["2026-11-29 12:00:00"])})
    with pytest.raises(pymongo.errors.BulkWriteError):
        mongo.insert_once("vqha98", df)


def test_s3_put_sends_a_plain_body(monkeypatch):
    # Swift's S3 API (Infomaniak) refuses aws-chunked bodies, which boto3 sends over https by default since 1.36.
    from botocore.awsrequest import AWSResponse

    class Raw:
        def stream(self, **_):
            yield b""

    sent = []

    def capture(request, **_):
        sent.append(request)
        return AWSResponse(request.url, 200, {}, Raw())

    for name, value in {
        "S3_ENDPOINT": "https://s3.example.invalid",
        "S3_BUCKET": "bucket",
        "S3_REGION": "us-east-1",
        "S3_ACCESS_KEY": "access",
        "S3_SECRET_KEY": "secret",
    }.items():
        monkeypatch.setenv(name, value)
    store = stores.S3()
    store.client.meta.events.register("before-send.s3", capture)
    store.put_bytes("vqha80/x.parquet", b"payload")

    put = next(r for r in sent if r.method == "PUT")
    headers = {
        k.lower(): v.decode() if isinstance(v, bytes) else v
        for k, v in put.headers.items()
    }
    assert "aws-chunked" not in headers.get("content-encoding", "")
    assert "x-amz-trailer" not in headers
