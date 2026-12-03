"""Code defaults: 720p and 4-second HLS segments, with env overrides."""

import pytest

from app.services import convert, hls


def test_default_resolution_is_720p():
    assert convert.DEFAULT_RESOLUTION == "1280x720"
    assert convert._parse_resolution(convert.DEFAULT_RESOLUTION) == (1280, 720)


def test_station_resolution_env_overrides_the_default():
    # conftest sets STATION_RESOLUTION=320x240 before convert is imported.
    assert (convert.WIDTH, convert.HEIGHT) == (320, 240)


def test_default_hls_time_is_4_seconds_with_2s_keyframes():
    assert hls.DEFAULT_HLS_TIME == 4
    assert hls.DEFAULT_KEYFRAME_INTERVAL == 2
    assert any("n_forced*2" in part for part in hls._VIDEO_OUT)
    assert hls._VIDEO_OUT[hls._VIDEO_OUT.index("-g") + 1] == "60"
    assert hls._VIDEO_OUT[hls._VIDEO_OUT.index("-keyint_min") + 1] == "60"


def test_hls_out_uses_four_second_segments_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("STATION_HLS_TIME", raising=False)
    out = hls._hls_out(tmp_path, tmp_path / "index.m3u8")
    assert out[out.index("-hls_time") + 1] == "4"


def test_hls_time_env_overrides_the_default(tmp_path, monkeypatch):
    monkeypatch.setenv("STATION_HLS_TIME", "6")
    out = hls._hls_out(tmp_path, tmp_path / "index.m3u8")
    assert out[out.index("-hls_time") + 1] == "6"


@pytest.mark.parametrize("bad", ["0", "-1", "abc"])
def test_hls_time_rejects_bad_values(monkeypatch, bad):
    monkeypatch.setenv("STATION_HLS_TIME", bad)
    with pytest.raises(RuntimeError, match="STATION_HLS_TIME"):
        hls.hls_time()
