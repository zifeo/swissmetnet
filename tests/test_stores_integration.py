import io
import os
import uuid

import pandas as pd
import pymongo
import pytest
from swissmetnet import data
from swissmetnet import stores


def _require_env(*names):
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        msg = f"missing required integration env vars: {', '.join(missing)}"
        if os.environ.get("CI"):
            pytest.fail(msg)
        pytest.skip(msg)


def test_s3_parquet_roundtrip_and_idempotency(monkeypatch):
    _require_env("S3_ENDPOINT", "S3_REGION", "S3_ACCESS_KEY", "S3_SECRET_KEY")
    bucket = f"swn-test-{uuid.uuid4().hex[:10]}"
    monkeypatch.setenv("S3_BUCKET", bucket)

    store = stores.S3()
    df = data.read_vqha98()
    store.insert_once("vqha98", df)

    stamp = df["Date"].dropna().max().isoformat()
    key = f"vqha98/{stamp}.parquet"
    assert store.exists(key)

    obj = store.client.get_object(Bucket=bucket, Key=key)
    loaded = pd.read_parquet(io.BytesIO(obj["Body"].read()))
    assert len(loaded) == len(df)
    assert list(loaded.columns) == list(df.columns)

    etag = obj["ETag"]
    store.insert_once("vqha98", df)
    assert store.client.head_object(Bucket=bucket, Key=key)["ETag"] == etag

    local_df = data.read_local_forecast(params=("tre200dn",))
    store.insert_once("local_forecast", local_df)
    local_key = (
        f"local_forecast/{local_df['issueAt'].dropna().max().isoformat()}.parquet"
    )
    assert store.exists(local_key)

    empty_df = pd.DataFrame({"Date": pd.to_datetime([pd.NaT])})
    with pytest.raises(RuntimeError, match="empty timestamp column"):
        store.insert_once("empty", empty_df)


def test_s3_icon_ch2e_live_grib_sync(monkeypatch):
    _require_env("S3_ENDPOINT", "S3_REGION", "S3_ACCESS_KEY", "S3_SECRET_KEY")
    bucket = f"swn-icon-{uuid.uuid4().hex[:10]}"
    monkeypatch.setenv("S3_BUCKET", bucket)

    ref = data.latest_complete_icon_ref()
    assert ref is not None
    stamp = ref.replace(":", "")
    href_t2m = data._icon_refresh_href("T_2M", False, "P0DT06H00M00S", ref)
    href_dursun = data._icon_refresh_href("DURSUN", False, "P0DT00H00M00S", ref)
    subset = [
        {
            "variable": "T_2M",
            "perturbed": False,
            "horizon": "P0DT06H00M00S",
            "href": href_t2m,
            "key": f"icon_ch2e/{stamp}/T_2M/P0DT06H00M00S/ctrl.grib2",
        },
        {
            "variable": "DURSUN",
            "perturbed": False,
            "horizon": "P0DT00H00M00S",
            "href": href_dursun,
            "key": f"icon_ch2e/{stamp}/DURSUN/P0DT00H00M00S/ctrl.grib2",
        },
    ]

    monkeypatch.setattr(data, "latest_complete_icon_ref", lambda: ref)
    monkeypatch.setattr(data, "icon_asset_list", lambda _ref: subset)

    store = stores.S3()
    data.sync_icon_ch2e(store)

    keys = store.list_keys(f"icon_ch2e/{stamp}/")
    assert keys == {a["key"] for a in subset}
    body = store.client.get_object(Bucket=bucket, Key=subset[0]["key"])["Body"].read()
    assert body[:4] == b"GRIB"
    assert body[-4:] == b"7777"


def test_mongo_insert_once_duplicates_and_bson_types():
    _require_env("MONGO_URI")
    store = stores.Mongo()
    collection = f"test_vqha98_{uuid.uuid4().hex[:8]}"
    coll = store.db[collection]
    try:
        coll.create_index(
            [("Station/Location", pymongo.ASCENDING), ("Date", pymongo.ASCENDING)],
            unique=True,
        )
        df = data.read_vqha98()
        store.insert_once(collection, df)
        assert coll.count_documents({}) == len(df)

        doc = coll.find_one()
        assert isinstance(doc["Date"], int) and not isinstance(doc["Date"], bool)
        assert isinstance(doc["readAt"], int) and not isinstance(doc["readAt"], bool)

        # Duplicate insert must ignore error 11000 without adding documents.
        store.insert_once(collection, df)
        assert coll.count_documents({}) == len(df)
    finally:
        coll.drop()
