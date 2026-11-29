import logging

import pandas as pd
import pytest
from swissmetnet import data

INDIVIDUAL_READERS = [
    ("read_foehn", "Foehn index"),
    ("read_globalstrahlung", "Global radiation W/m²"),
    ("read_luftdruck_700", "Pressure gpm"),
    ("read_luftdruck_850", "Pressure gpm"),
    ("read_luftdruck_qfe", "Pressure hPa"),
    ("read_luftdruck_qff", "Pressure hPa"),
    ("read_luftdruck_qnh", "Pressure hPa"),
    ("read_luftfeuchtigkeit", "Humidity %"),
    ("read_lufttemperatur", "Temperature °C"),
    ("read_niederschlag", "Precipitation mm"),
    ("read_sonnenscheindauer", "Sunshine min"),
    ("read_taupunkt", "Dew point °C"),
    ("read_wind_boeenspitze", "Gust km/h"),
    ("read_windgeschwindigkeit", "Wind km/h"),
]


def test_read_vqha80_live():
    df = data.read_vqha80()
    assert len(df) > 100
    assert {"Station/Location", "Date", "tre200s0", "rre150z0", "readAt"} <= set(
        df.columns
    )
    assert pd.api.types.is_datetime64_any_dtype(df["Date"])
    assert pd.api.types.is_datetime64_any_dtype(df["readAt"])
    assert df["Date"].notna().all()


def test_read_vqha98_live():
    df = data.read_vqha98()
    assert len(df) > 50
    assert {"Station/Location", "Date", "rre150z0", "readAt"} <= set(df.columns)
    assert pd.api.types.is_datetime64_any_dtype(df["Date"])
    assert df["Date"].notna().all()


def test_read_cosmo2e_live(caplog):
    with caplog.at_level(logging.WARNING):
        df = data.read_cosmo2e()
    assert any("frozen dump" in rec.message for rec in caplog.records)
    assert len(df) > 1000
    assert {"Station", "leadtime", "T_2M", "Date", "readAt"} <= set(df.columns)
    assert "schedule" not in df.columns
    sample = df["T_2M"].dropna().iloc[0]
    assert isinstance(sample, list)
    assert len(sample) > 1


@pytest.mark.parametrize("reader_name,metric_col", INDIVIDUAL_READERS)
def test_individual_station_readers_live(reader_name, metric_col):
    df = getattr(data, reader_name)()
    assert len(df) > 5
    assert {"Abbr.", "WIGOS-ID", metric_col, "Date", "readAt"} <= set(df.columns)
    assert pd.api.types.is_datetime64_any_dtype(df["Date"])
    assert df["Abbr."].str.fullmatch(r"[A-Z0-9]{3,5}").all()
    assert df["Date"].notna().mean() > 0.8


def test_local_forecast_live():
    issue_at, assets = data._latest_local_issue()
    assert len(assets) >= 20
    assert {"tre200dn", "tre200dx"} <= set(assets)

    df = data.read_local_forecast(params=("tre200dn", "tre200dx"))
    assert len(df) > 1000
    assert {
        "point_id",
        "point_type_id",
        "Date",
        "tre200dn",
        "tre200dx",
        "station_abbr",
        "point_name",
        "issueAt",
        "readAt",
    } <= set(df.columns)
    assert pd.api.types.is_datetime64_any_dtype(df["Date"])
    assert (df["issueAt"] == issue_at).all()
    assert df["point_name"].notna().all()
    assert (df["point_type_id"] == 1).all()
    assert set(df["station_abbr"]) <= data._measured_stations()


def test_icon_ch2e_discovery_and_grib_live():
    ref = data.latest_complete_icon_ref()
    assert ref is not None
    assert ref.endswith("Z")

    assets = data.icon_asset_list(ref)
    assert len(assets) == len(data._ICON_VARS) * len(data._ICON_STEPS_H) * 2
    assert len({a["key"] for a in assets}) == len(assets)
    assert {a["variable"] for a in assets} == set(data._ICON_VARS)

    want = ("T_2M", False, "P0DT06H00M00S")
    sample = next(
        a for a in assets if (a["variable"], a["perturbed"], a["horizon"]) == want
    )
    body = data.icon_grib_bytes(sample, ref)
    assert len(body) > 10_000
    assert body[:4] == b"GRIB"
    assert body[-4:] == b"7777"
