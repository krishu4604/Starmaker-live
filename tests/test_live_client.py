"""Mocked HTTP tests for LiveClient across Org, Lite, and Suaraku."""
import json
from typing import Any, Dict, List

import pytest

from app.live_client import LiveApiError, LiveClient


class FakeResponse:
    def __init__(self, status_code: int, payload: Dict[str, Any]):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> Dict[str, Any]:
        return self._payload


class FakeHttpSession:
    def __init__(self, responses: List[FakeResponse]):
        self.responses = list(responses)
        self.calls: List[Dict[str, Any]] = []

    def get(self, url: str, headers=None, timeout=15):
        self.calls.append({"method": "GET", "url": url, "headers": headers or {}})
        return self.responses.pop(0)

    def post(self, url: str, headers=None, json=None, timeout=15):
        self.calls.append({"method": "POST", "url": url, "headers": headers or {}, "json": json})
        return self.responses.pop(0)


SAMPLE_ACCOUNT = {
    "uid": 7318349400405164,
    "oauth_token": "tok",
    "oauth_token_secret": "sec",
    "device_id": "dev123",
    "nickname": "Tester",
}


def test_prepare_live_suaraku_parses_rtmp_and_categories():
    http = FakeHttpSession(
        [
            FakeResponse(
                200,
                {
                    "dm_error": 0,
                    "error_msg": "",
                    "data": {
                        "live_id": 430553405,
                        "room_id": 11145593,
                        "stream_type": "zego",
                        "push_url": "rtmp://148.153.96.167:1100/rtmp/abc?token=xyz",
                        "room_addr": "sg-front.starmakerstudios.com:20000",
                        "user_live_name": "My Room",
                        "user_live_category": 1,
                        "live_category": [{"id": 1, "name": "Singer"}, {"id": 2, "name": "Chat"}],
                        "tokens": json.dumps({"join": {"zegoplus": "zp"}}),
                        "msConfig": json.dumps({"solo": {"vidSdWidth": 544, "vidSdHeight": 960}}),
                    },
                },
            )
        ]
    )
    client = LiveClient(http_session=http)
    pre = client.prepare_live(SAMPLE_ACCOUNT, "suaraku")
    assert pre["live_id"] == 430553405
    assert pre["room_id"] == 11145593
    assert pre["has_rtmp_push"] is True
    assert pre["tokens"]["join"]["zegoplus"] == "zp"
    assert pre["categories"][1]["name"] == "Chat"
    assert "sm_id/7.3.2" in http.calls[0]["headers"]["User-Agent"]
    assert "a12c43ae-04e8-4759-b072-265162a0121f" in http.calls[0]["headers"]["authorization"]


def test_prepare_live_rejects_ban_and_dm_error():
    http = FakeHttpSession(
        [
            FakeResponse(200, {"dm_error": -1, "error_msg": "invalid version", "data": {}}),
            FakeResponse(
                200,
                {
                    "dm_error": 0,
                    "error_msg": "",
                    "data": {"ban_reason": "Banned from live", "expiry_time": 1799999999, "live_id": 0},
                },
            ),
        ]
    )
    client = LiveClient(http_session=http)

    with pytest.raises(LiveApiError, match="invalid version"):
        client.prepare_live(SAMPLE_ACCOUNT, "org")

    with pytest.raises(LiveApiError, match="Banned from live"):
        client.prepare_live(SAMPLE_ACCOUNT, "lite")


def test_start_alive_stop_rtc_calls():
    http = FakeHttpSession(
        [
            FakeResponse(200, {"dm_error": 0, "error_msg": ""}),
            FakeResponse(200, {"dm_error": 0, "error_msg": "", "data": {}}),
            FakeResponse(200, {"dm_error": 0, "error_msg": ""}),
            FakeResponse(200, {"dm_error": 0, "data": {"tokens": json.dumps({"join": {"zorro": "ztok"}})}}),
        ]
    )
    client = LiveClient(http_session=http)

    client.start_live(SAMPLE_ACCOUNT, "org", live_id=999, name="Org Live", category_id=1)
    assert http.calls[0]["json"]["live_id"] == 999
    assert "channel_type" in http.calls[0]["json"]

    client.keep_alive(SAMPLE_ACCOUNT, "org", live_id=999)
    assert http.calls[1]["json"] == {"live_id": 999}

    client.stop_live(SAMPLE_ACCOUNT, "suaraku", live_id=999, is_send_msg=True)
    assert http.calls[2]["json"] == {"live_id": 999}

    rtc = client.get_rtc_tokens(SAMPLE_ACCOUNT, "org", room_id=11145593, scenes=["join"])
    assert rtc["join"]["zorro"] == "ztok"


def test_submit_stream_info_and_get_live_status():
    http = FakeHttpSession(
        [
            FakeResponse(200, {"dm_error": 0, "error_msg": ""}),
            FakeResponse(200, {"dm_error": 0, "error_msg": ""}),
            FakeResponse(200, {"dm_error": 0, "data": {"live": {"status": 1, "live_id": 430553984, "room_id": 11145593, "online_real_users": 3}}}),
        ]
    )
    client = LiveClient(http_session=http)

    client.submit_stream_info(SAMPLE_ACCOUNT, "org", live_id=430553984, stream_type="zorro", info='{"roomId":"430553984"}', is_notice=0)
    assert http.calls[0]["json"]["rtc_type"] == ""
    assert http.calls[0]["json"]["is_notice"] == 0

    client.submit_stream_info(SAMPLE_ACCOUNT, "suaraku", live_id=430553984, stream_type="zego", info="rtmp://x/y", is_notice=1)
    assert "rtc_type" not in http.calls[1]["json"]
    assert http.calls[1]["json"]["is_notice"] == 1

    st = client.get_live_status(SAMPLE_ACCOUNT, "org")
    assert st["is_live"] is True
    assert st["live_id"] == 430553984
    assert st["online_real_users"] == 3
