"""Tests for FFmpeg command builder, gateway codec, BroadcastManager, and FastAPI routes."""
import json
import time
from typing import Any, Dict

import pytest
from fastapi.testclient import TestClient

from app.auth import SessionStore, login_with_tokens
from app.gateway import CHAT, ROOM_TYPE_LIVE, blob, decode_frame, encode_frame, fields, first, integer, parse_chat_event, room_request
from app.main import create_app
from app.streamer import BroadcastManager, build_ffmpeg_command, derive_me_peer_url


class FakePopen:
    def __init__(self, cmd, **kwargs):
        self.cmd = cmd
        self.stderr = iter(["frame= 10 fps=24 q=12.0 size=10kB"])
        self._terminated = False

    def poll(self):
        return 0 if self._terminated else None

    def wait(self, timeout=None):
        self._terminated = True
        return 0

    def terminate(self):
        self._terminated = True

    def kill(self):
        self._terminated = True


class StubLiveClient:
    def __init__(self):
        self.calls = []

    def prepare_live(self, account, flavor_key, live_name="", support_protocal="", sdk_type=0):
        self.calls.append(("prepare", flavor_key))
        return {
            "flavor_key": flavor_key,
            "flavor_label": flavor_key,
            "live_id": 430553500,
            "room_id": 11145593,
            "index": 11245593,
            "stream_type": "zego",
            "rtc_type": "",
            "push_url": "rtmp://148.153.96.167:1100/rtmp/stream?token=abc" if flavor_key == "suaraku" else "",
            "rtn_push_url": "",
            "has_rtmp_push": flavor_key == "suaraku",
            "room_addr": "sg-front.starmakerstudios.com:20000",
            "addr_list": [],
            "user_live_name": "Stub Title",
            "user_live_category": 1,
            "categories": [{"id": 1, "name": "Singer"}],
            "tokens": {"join": {"zorro": "z"}},
            "ms_config": {"solo": {"vidSdWidth": 544, "vidSdHeight": 960}},
            "accept_pk": 1,
            "server_time": 1798312119,
        }

    def start_live(self, account, flavor_key, live_id, name, **kwargs):
        self.calls.append(("start", flavor_key, live_id, name))
        return {"dm_error": 0, "error_msg": ""}

    def submit_stream_info(self, account, flavor_key, live_id, stream_type, info, is_notice=1, rtc_type=""):
        self.calls.append(("stream_info", flavor_key, live_id, stream_type, info, is_notice))
        return {"dm_error": 0, "error_msg": ""}

    def get_live_status(self, account, flavor_key, user_id=None):
        self.calls.append(("status", flavor_key))
        stream_info = []
        if flavor_key == "suaraku":
            stream_info = [
                {
                    "type": "kax",
                    "rtc_type": "",
                    "info": json.dumps(
                        {
                            "roomId": 11145593,
                            "livId": 430553500,
                            "groupId": "",
                            "creatorPeerInfo": "me://stream.starmakerstudios.com/TestBucket123456789012/stream",
                        },
                        separators=(",", ":"),
                    ),
                }
            ]
        return {"is_live": True, "status": 1, "live_id": 430553500, "room_id": 11145593, "online_real_users": 0, "stream_info": stream_info}

    def keep_alive(self, account, flavor_key, live_id):
        self.calls.append(("alive", flavor_key, live_id))
        return {"dm_error": 0, "error_msg": ""}

    def stop_live(self, account, flavor_key, live_id, is_send_msg=False):
        self.calls.append(("stop", flavor_key, live_id))
        return {"dm_error": 0, "error_msg": ""}

    def get_sdk_conf(self, account, flavor_key):
        return {"live": {}}

    def get_rtc_tokens(self, account, flavor_key, room_id, scenes=None):
        return {"join": {"zorro": "z"}}


def test_ffmpeg_command_builder(tmp_path):
    cmd = build_ffmpeg_command("rtmp://1.2.3.4/live/key", media_mode="test_card", ffmpeg_bin="ffmpeg")
    assert cmd[0] == "ffmpeg"
    assert cmd[-2:] == ["-f", "flv", "rtmp://1.2.3.4/live/key"][-2:]
    assert "anullsrc=r=44100:cl=stereo" in cmd

    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"fake")
    cmd_file = build_ffmpeg_command("rtmp://1.2.3.4/live/key", media_mode="media_file", source_path=str(vid), ffmpeg_bin="ffmpeg", has_audio=True)
    assert str(vid) in cmd_file
    assert "-map" not in cmd_file

    cmd_silent = build_ffmpeg_command("rtmp://1.2.3.4/live/key", media_mode="media_file", source_path=str(vid), ffmpeg_bin="ffmpeg", has_audio=False)
    assert "anullsrc=r=44100:cl=stereo" in cmd_silent
    assert "-map" in cmd_silent

    with pytest.raises(ValueError, match="rtmp://"):
        build_ffmpeg_command("https://example.com/bad", media_mode="test_card")
    with pytest.raises(ValueError, match="does not exist"):
        build_ffmpeg_command("rtmp://1.2.3.4/live/key", media_mode="media_file", source_path=str(tmp_path / "missing.mp4"))


def test_gateway_frame_and_chat_codec_roundtrip():
    msg_payload = integer(2, 11145593) + integer(3, 7318349400405164) + blob(4, integer(1, 0) + blob(2, blob(1, "hello world"))) + blob(5, "Kuchupuchu")
    raw = encode_frame(7318349400405164, CHAT, msg_payload, sequence=7, kind=1)
    decoded = decode_frame(raw)
    assert decoded.opcode == CHAT
    assert decoded.sequence == 7
    parsed = parse_chat_event(decoded.payload)
    assert parsed is not None
    assert parsed["nickname"] == "Kuchupuchu"
    assert parsed["text"] == "hello world"

    req_fields = fields(room_request(b"tok", room_type=ROOM_TYPE_LIVE))
    base_fields = fields(first(req_fields, 1))
    assert first(base_fields, 1) == 1
    assert first(req_fields, 2) == b"tok"


def test_broadcast_manager_lifecycle_and_keepalive(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "ffmpeg")
    client = StubLiveClient()
    mgr = BroadcastManager(live_client=client, keepalive_interval=0.05, popen_factory=FakePopen)
    acc = login_with_tokens(7318349400405164, "tok", "sec", nickname="Host")

    st = mgr.start(acc, "suaraku", title="Live Set", media_mode="test_card", connect_gateway=False)
    assert st["state"] == "live"
    assert st["ffmpeg_running"] is True
    # RTMP/suaraku skips submit_stream_info so server's creatorPeerInfo (me://...) is preserved; org/lite call stream_info(0) -> start -> stream_info(1).
    assert [c[0] for c in client.calls[:2]] == ["prepare", "start"]

    mgr.stop()
    client.calls.clear()
    mgr.start(acc, "org", title="Org Set", media_mode="none", connect_gateway=False)
    assert [c[0] for c in client.calls[:4]] == ["prepare", "stream_info", "start", "stream_info"]
    assert client.calls[1][-1] == 0
    assert client.calls[3][-1] == 1
    time.sleep(0.16)
    alive = mgr.ping_alive()
    assert alive["keepalive_count"] >= 1

    stopped = mgr.stop()
    assert stopped["stopped"] is True
    assert stopped["status"]["state"] == "idle"
    assert any(c[0] == "stop" for c in client.calls)


def test_fastapi_endpoints_end_to_end(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "ffmpeg")
    store = SessionStore(str(tmp_path / "sessions.json"))
    client = StubLiveClient()
    mgr = BroadcastManager(live_client=client, keepalive_interval=5.0, popen_factory=FakePopen)
    api_app = create_app(session_store=store, live_client=client, broadcast_manager=mgr, media_dir=str(tmp_path / "media"))

    tc = TestClient(api_app)
    assert tc.get("/").status_code == 200
    flavors = tc.get("/api/flavors").json()["flavors"]
    assert [f["key"] for f in flavors] == ["org", "lite", "suaraku"]

    login_res = tc.post(
        "/api/accounts/login",
        json={"mode": "token", "uid": 7318349400405164, "oauth_token": "tok", "oauth_token_secret": "sec", "nickname": "Host"},
    )
    assert login_res.status_code == 200
    assert login_res.json()["account"]["uid"] == "7318349400405164"

    pre_res = tc.post("/api/live/pre", json={"uid": "7318349400405164", "flavor": "lite"})
    assert pre_res.status_code == 200
    assert pre_res.json()["prepared"]["live_id"] == 430553500

    start_res = tc.post(
        "/api/live/start",
        json={"uid": "7318349400405164", "flavor": "lite", "title": "Lite Show", "connect_gateway": False},
    )
    assert start_res.status_code == 200
    assert start_res.json()["status"]["state"] == "live"

    assert tc.post("/api/live/alive").json()["keepalive_count"] == 1
    assert tc.get("/api/live/verify", params={"uid": "7318349400405164", "flavor": "lite"}).json()["live"]["is_live"] is True
    assert tc.post("/api/live/stop", json={"is_send_msg": False}).json()["stopped"] is True
    assert tc.get("/api/live/status").json()["state"] == "idle"

    bad_up = tc.post("/api/media/upload", files={"file": ("bad.exe", b"mz", "application/octet-stream")})
    assert bad_up.status_code == 400

    good_up = tc.post("/api/media/upload", files={"file": ("My Gallery Clip.mp4", b"ftypmp42", "video/mp4")})
    assert good_up.status_code == 200
    saved_info = good_up.json()["file"]
    assert saved_info["kind"] == "video"
    listed = tc.get("/api/media/files").json()["files"]
    assert len(listed) == 1 and listed[0]["name"] == saved_info["name"]
    assert tc.get(saved_info["url"]).status_code == 200
    assert tc.delete(f"/api/media/files/{saved_info['name']}").json()["deleted"] is True
    assert tc.get("/api/media/files").json()["files"] == []


def test_derive_me_peer_url():
    assert (
        derive_me_peer_url("rtmp://148.153.96.167:1100/rtmp/430553500_key?token=abc")
        == "me://stream.starmakerstudios.com/FQyhqmtIQysJi3g4thRWcG/430553500_key"
    )
    assert derive_me_peer_url("") == ""
    assert derive_me_peer_url("rtmp://example.com/other/key") == ""


@pytest.mark.parametrize("flavor", ["org", "lite"])
def test_kax_relay_for_org_and_lite(monkeypatch, flavor):
    monkeypatch.setattr("shutil.which", lambda name: "ffmpeg")
    client = StubLiveClient()
    mgr = BroadcastManager(live_client=client, keepalive_interval=5.0, popen_factory=FakePopen)
    acc = login_with_tokens(7318349400405164, "tok", "sec", nickname="Host")

    st = mgr.start(acc, flavor, title=f"{flavor} Kax", media_mode="test_card", connect_gateway=False)
    try:
        assert st["state"] == "live"
        assert st["ffmpeg_running"] is True
        assert st["has_rtmp_push"] is True
        assert st["kax_relay"] is True
        assert st["stream_type"] == "kax"
        assert st["creator_peer_info"] == "me://stream.starmakerstudios.com/TestBucket123456789012/stream"
        assert [c[0] for c in client.calls[:6]] == ["prepare", "start", "status", "stream_info", "start", "stream_info"]
        assert client.calls[0] == ("prepare", "suaraku")
        assert client.calls[1][:2] == ("start", "suaraku")
        assert client.calls[2] == ("status", "suaraku")
        assert client.calls[3][3] == "kax"
        assert client.calls[3][5] == 0
        assert client.calls[4][1] == flavor
        assert client.calls[5][3] == "kax"
        assert client.calls[5][5] == 1
        submitted = json.loads(client.calls[3][4])
        assert submitted == {
            "roomId": 11145593,
            "livId": 430553500,
            "groupId": "",
            "creatorPeerInfo": "me://stream.starmakerstudios.com/TestBucket123456789012/stream",
        }
    finally:
        mgr.stop()


def test_fastapi_kax_relay_pre_and_custom_override(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "ffmpeg")
    store = SessionStore(str(tmp_path / "sessions.json"))
    client = StubLiveClient()
    mgr = BroadcastManager(live_client=client, keepalive_interval=5.0, popen_factory=FakePopen)
    api_app = create_app(session_store=store, live_client=client, broadcast_manager=mgr, media_dir=str(tmp_path / "media"))
    tc = TestClient(api_app)

    tc.post(
        "/api/accounts/login",
        json={"mode": "token", "uid": 7318349400405164, "oauth_token": "tok", "oauth_token_secret": "sec", "nickname": "Host"},
    )

    pre_res = tc.post("/api/live/pre", json={"uid": "7318349400405164", "flavor": "org", "use_kax_relay": True})
    assert pre_res.status_code == 200
    prepared = pre_res.json()["prepared"]
    assert prepared["flavor_key"] == "org"
    assert prepared["kax_relay"] is True
    assert prepared["stream_type"] == "kax"
    assert prepared["push_url"].startswith("rtmp://")
    assert prepared["creator_peer_info"] == "me://stream.starmakerstudios.com/FQyhqmtIQysJi3g4thRWcG/stream"

    client.calls.clear()
    start_res = tc.post(
        "/api/live/start",
        json={
            "uid": "7318349400405164",
            "flavor": "lite",
            "title": "Custom URL Show",
            "media_mode": "test_card",
            "kax_play_url": "https://cdn.example/live/test.flv",
            "custom_push_url": "rtmp://custom.example/live/test",
            "connect_gateway": False,
        },
    )
    assert start_res.status_code == 200
    st = start_res.json()["status"]
    assert st["ffmpeg_running"] is True
    assert st["push_url"] == "rtmp://custom.example/live/test"
    assert st["creator_peer_info"] == "https://cdn.example/live/test.flv"
    assert st["stream_type"] == "kax"
    assert st["kax_relay"] is False
    # Custom push URL bypasses Suaraku prepare; only Lite prepare + stream_info(0) + start + stream_info(1).
    assert [c[0] for c in client.calls[:4]] == ["prepare", "stream_info", "start", "stream_info"]
    assert client.calls[0] == ("prepare", "lite")
    assert json.loads(client.calls[1][4])["creatorPeerInfo"] == "https://cdn.example/live/test.flv"
    tc.post("/api/live/stop", json={"is_send_msg": False})


def test_health_and_optional_basic_auth(tmp_path):
    store = SessionStore(str(tmp_path / "sessions.json"))
    client = StubLiveClient()
    mgr = BroadcastManager(live_client=client, keepalive_interval=5.0, popen_factory=FakePopen)
    protected_app = create_app(
        session_store=store,
        live_client=client,
        broadcast_manager=mgr,
        media_dir=str(tmp_path / "media"),
        auth_user="admin",
        auth_pass="s3cr3t",
    )
    tc = TestClient(protected_app)

    health = tc.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    assert tc.get("/").status_code == 401
    assert tc.get("/api/flavors").status_code == 401
    assert tc.get("/api/flavors", auth=("admin", "wrong")).status_code == 401
    assert tc.get("/api/flavors", auth=("admin", "s3cr3t")).status_code == 200
    assert tc.get("/", auth=("admin", "s3cr3t")).status_code == 200


def test_multi_user_accounts_isolated_media_shared(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "ffmpeg")
    client = StubLiveClient()
    api_app = create_app(data_dir=str(tmp_path), live_client=client, owner_key="MultiUserOwnerKey_2026!")

    tc_a = TestClient(api_app)
    tc_b = TestClient(api_app)

    # First visit assigns distinct signed workspace cookies.
    res_home_a = tc_a.get("/")
    res_home_b = tc_b.get("/")
    assert res_home_a.status_code == 200
    assert res_home_b.status_code == 200
    assert "golive_sid" in tc_a.cookies
    assert "golive_sid" in tc_b.cookies
    assert tc_a.cookies.get("golive_sid") != tc_b.cookies.get("golive_sid")
    assert tc_a.post("/api/studio/auth/unlock", json={"secret": "MultiUserOwnerKey_2026!"}).status_code == 200
    assert tc_b.post("/api/studio/auth/unlock", json={"secret": "MultiUserOwnerKey_2026!"}).status_code == 200

    # User A logs in, uploads a shared gallery video, and goes live.
    assert (
        tc_a.post(
            "/api/accounts/login",
            json={"mode": "token", "uid": 111111, "oauth_token": "tokA", "oauth_token_secret": "secA", "nickname": "UserA"},
        ).status_code
        == 200
    )
    up_res = tc_a.post("/api/media/upload", files={"file": ("shared_clip.mp4", b"ftypmp42", "video/mp4")})
    assert up_res.status_code == 200
    start_a = tc_a.post(
        "/api/live/start",
        json={"uid": "111111", "flavor": "org", "title": "A Show", "media_mode": "none", "connect_gateway": False},
    )
    assert start_a.status_code == 200
    assert start_a.json()["status"]["state"] == "live"

    # User B does NOT see User A's account or User A's live status, and cannot use User A's UID.
    assert tc_b.get("/api/accounts").json()["accounts"] == []
    assert tc_b.get("/api/live/status").json()["state"] == "idle"
    assert tc_b.post("/api/live/pre", json={"uid": "111111", "flavor": "org"}).status_code == 404

    # User B DOES see the shared gallery video uploaded by User A.
    b_files = tc_b.get("/api/media/files").json()["files"]
    assert len(b_files) == 1
    assert b_files[0]["name"].startswith("shared_clip")

    # User B logs into their own account without seeing User A's account.
    assert (
        tc_b.post(
            "/api/accounts/login",
            json={"mode": "token", "uid": 222222, "oauth_token": "tokB", "oauth_token_secret": "secB", "nickname": "UserB"},
        ).status_code
        == 200
    )
    assert [a["uid"] for a in tc_a.get("/api/accounts").json()["accounts"]] == ["111111"]
    assert [a["uid"] for a in tc_b.get("/api/accounts").json()["accounts"]] == ["222222"]

    # Clean up A's broadcast without affecting B.
    assert tc_a.post("/api/live/stop", json={"is_send_msg": False}).json()["stopped"] is True
    assert tc_a.get("/api/live/status").json()["state"] == "idle"
