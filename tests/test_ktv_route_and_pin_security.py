"""Tests for KTV Route protocol/codec and dual-PIN (KTV PIN vs Live Password) access isolation."""
import json

from fastapi.testclient import TestClient

from app.gateway import blob, integer, parse_ktv_singer
from app.ktv_route import KtvRouteManager
from app.live_client import LiveClient
from app.main import create_app
from app.route_acl import ROUTE_COOKIE_NAME


class FakePopen:
    def __init__(self, cmd, **kwargs):
        self.cmd = cmd
        self.stdout = iter(["size=   12kB time=00:00:02.00 bitrate=128.0kbits/s"])
        self.returncode = 0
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


class FakeKtvGateway:
    def __init__(self, apub="rtmp://148.153.96.167:1100/rtmp/ktv_turn_99?token=ok", uid="7318349400405164", status=1, singing_id=888123):
        self.state = "disconnected"
        self.apub = apub
        self.uid = uid
        self.status = status
        self.singing_id = singing_id
        self.disconnected = False

    def connect(self, account, target_id, room_addr, app_name, ver_name, app_ver, country, stream_type="zorro", room_type=0, owner_uid=None, password=""):
        self.state = "joined"
        return {"state": "joined"}

    def get_ktv_stream_info(self, room_id):
        return {
            "uid": self.uid,
            "song_id": 9001,
            "duration_sec": 240,
            "current_time_sec": 15,
            "status": self.status,
            "singing_id": self.singing_id,
            "stream_type": 1,
            "song_start_time": 1798400000,
            "sing_prepare_time": 1798399990,
            "apub": self.apub,
            "aply": "me://stream.starmakerstudios.com/ktv/listen",
            "has_apub": bool(self.apub),
            "has_aply": True,
        }

    def get_ktv_queue(self):
        return {"singer": self.get_ktv_stream_info(3738917), "queue_count": 1}

    def disconnect(self):
        self.disconnected = True
        self.state = "disconnected"


class StubKtvClient(LiveClient):
    def resolve_ktv_room(self, account, flavor_key, room_query):
        return {"room_id": 3738917, "title": "Test KTV Room", "addr_list": ["sg-front.starmakerstudios.com:20000"]}

    def resolve_sid(self, sid):
        if str(sid) == "62091589902":
            return "7318349400405164"
        raise ValueError("SID not found")


def test_ktv_singer_protobuf_decoder():
    stream_json = json.dumps({"apub": "rtmp://1.2.3.4/ktv/stream", "aply": "me://stream/play"})
    singer_pb = (
        integer(1, 7318349400405164)
        + integer(2, 5511)
        + integer(4, 210)
        + integer(5, 12)
        + integer(6, 1)
        + integer(7, 991122)
        + blob(9, blob(5, stream_json))
    )
    parsed = parse_ktv_singer(singer_pb)
    assert parsed["uid"] == "7318349400405164"
    assert parsed["song_id"] == 5511
    assert parsed["duration_sec"] == 210
    assert parsed["current_time_sec"] == 12
    assert parsed["status"] == 1
    assert parsed["singing_id"] == 991122
    assert parsed["apub"] == "rtmp://1.2.3.4/ktv/stream"
    assert parsed["has_aply"] is True

    # Also verify fallback_stream_info (response[2]) works when Singer field 9 is empty.
    singer_no_ext = integer(1, 7318349400405164) + integer(6, 1) + integer(7, 991123)
    parsed_fb = parse_ktv_singer(singer_no_ext, fallback_stream_info=stream_json.encode("utf-8"))
    assert parsed_fb["apub"] == "rtmp://1.2.3.4/ktv/stream"
    assert parsed_fb["stream_keys"] == ["aply", "apub"]


def test_dual_pin_vs_live_password_isolation_and_ktv_route(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "ffmpeg")
    client = StubKtvClient()

    # 1. Collision guard: identical KTV PIN & Live Password must refuse fail-closed.
    colliding = create_app(
        data_dir=str(tmp_path / "d_col"),
        live_client=client,
        owner_key="SameSecret123",
        ktv_pin="SameSecret123",
        gateway_factory=FakeKtvGateway,
    )
    tc_col = TestClient(colliding)
    tc_col.get("/")
    assert tc_col.post("/api/studio/auth/unlock", json={"secret": "SameSecret123"}).status_code == 503

    # 2. Separate KTV PIN ("4829") and Live Password ("LiveMasterKey_2026!")
    app = create_app(
        data_dir=str(tmp_path / "d_main"),
        live_client=client,
        owner_key="LiveMasterKey_2026!",
        ktv_pin="4829",
        gateway_factory=FakeKtvGateway,
    )
    ktv_user = TestClient(app, client=("10.0.0.5", 51001), headers={"x-forwarded-for": "198.51.100.31"})
    live_owner = TestClient(app, client=("10.0.0.5", 51002), headers={"x-forwarded-for": "198.51.100.32"})
    attacker = TestClient(app, client=("10.0.0.5", 51003), headers={"x-forwarded-for": "203.0.113.88"})

    ktv_user.get("/")
    live_owner.get("/")
    attacker.get("/")

    # Locked by default -> Live, Live Route, and KTV Route ALL return 403
    assert ktv_user.get("/api/studio/auth/state").json()["scope"] == "locked"
    assert ktv_user.get("/api/live/status").status_code == 403
    assert ktv_user.get("/api/live-route/status").status_code == 403
    assert ktv_user.get("/api/ktv-route/status").status_code == 403

    # Brute force wrong PIN -> locked out (429) even with real PIN afterwards
    for _ in range(5):
        assert attacker.post("/api/studio/auth/unlock", json={"secret": "0000"}).status_code == 403
    assert attacker.post("/api/studio/auth/unlock", json={"secret": "4829"}).status_code == 429

    # KTV user unlocks with KTV PIN -> KTV ONLY (NO Live features!)
    res_ktv = ktv_user.post("/api/studio/auth/unlock", json={"secret": "4829"})
    assert res_ktv.status_code == 200
    assert res_ktv.json()["scope"] == "ktv_only"
    assert ktv_user.cookies.get(ROUTE_COOKIE_NAME)

    # Every Live Studio & Live Route API stays strictly blocked (403) in ktv_only mode!
    assert ktv_user.get("/api/live/status").status_code == 403
    assert ktv_user.post("/api/live/pre", json={"uid": "123", "flavor": "org"}).status_code == 403
    assert ktv_user.post("/api/live/start", json={"uid": "123", "flavor": "org"}).status_code == 403
    assert ktv_user.get("/api/live-route/status").status_code == 403
    assert ktv_user.post("/api/live-route/verify", json={"uid": "123", "target_uid": "456"}).status_code == 403
    assert ktv_user.get("/api/live-route/admin/overview").status_code == 403

    # KTV user logs in Account A, cannot upload video in ktv_only mode, uploads MP3, verifies KTV turn via SID!
    ktv_user.post("/api/accounts/login", json={"mode": "token", "uid": 844424942338124, "oauth_token": "tokA", "oauth_token_secret": "secA"})
    bad_vid = ktv_user.post("/api/media/upload", files={"file": ("clip.mp4", b"mp4data", "video/mp4")})
    assert bad_vid.status_code == 403
    up = ktv_user.post("/api/media/upload", files={"file": ("track.mp3", b"ID3mp3data", "audio/mpeg")})
    assert up.status_code == 200
    mp3_path = up.json()["file"]["path"]

    v = ktv_user.post("/api/ktv-route/verify", json={"uid": "844424942338124", "flavor": "org", "room_query": "3738917", "target_sid": "62091589902"})
    assert v.status_code == 200
    assert v.json()["ktv"]["singing_id"] == 888123
    assert v.json()["ktv"]["apub_scheme"] == "rtmp"

    # KTV PIN session cannot override custom_push_url (owner-only) or arbitrary path outside media dir
    assert ktv_user.post(
        "/api/ktv-route/start",
        json={"uid": "844424942338124", "room_query": "3738917", "media_mode": "audio_file", "audio_path": "/etc/passwd"},
    ).status_code == 403
    assert ktv_user.post(
        "/api/ktv-route/start",
        json={"uid": "844424942338124", "room_query": "3738917", "media_mode": "test_tone", "custom_push_url": "rtmp://evil/x"},
    ).status_code == 403

    # Valid KTV route start (note: monkeypatch popen on KtvRouteManager? Here gateway returns rtmp:// -> replace Popen on workspace or test KtvRouteManager directly)
    # Lock / logout drops KTV access back to locked
    assert ktv_user.post("/api/studio/auth/logout").json()["scope"] == "locked"
    assert ktv_user.get("/api/ktv-route/status").status_code == 403

    # Live Owner enters Live Password -> Full access to Live Studio + Live Route + KTV Route!
    res_live = live_owner.post("/api/studio/auth/unlock", json={"secret": "LiveMasterKey_2026!"})
    assert res_live.status_code == 200
    assert res_live.json()["scope"] == "live_full"
    assert live_owner.get("/api/live/status").status_code == 200
    assert live_owner.get("/api/live-route/status").status_code == 200
    assert live_owner.get("/api/live-route/admin/overview").status_code == 200
    assert live_owner.get("/api/ktv-route/status").status_code == 200

    # Direct KtvRouteManager test with FakePopen for RTMP push & unsupported kax:// rejection
    km = KtvRouteManager(live_client=client, gateway_factory=lambda: FakeKtvGateway(), popen_factory=FakePopen, poll_interval=0.05)
    st = km.start(source_account={"uid": "844424942338124", "nickname": "HostA"}, room_query="3738917", target_sid="62091589902", media_mode="audio_file", audio_path=mp3_path)
    assert st["state"] == "routing"
    assert st["apub_scheme"] == "rtmp"
    km.stop("done")

    km_kax = KtvRouteManager(live_client=client, gateway_factory=lambda: FakeKtvGateway(apub="kax://stream.starmakerstudios.com/ktv/123"), popen_factory=FakePopen)
    try:
        km_kax.start(source_account={"uid": "844424942338124", "nickname": "HostA"}, room_query="3738917", media_mode="test_tone")
        assert False, "Expected ValueError on non-RTMP scheme"
    except ValueError as err:
        assert "libstari" in str(err)


def test_normal_live_pin_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "ffmpeg")
    client = StubKtvClient()

    # Collision with KTV PIN must fail closed (503).
    col_ktv = create_app(
        data_dir=str(tmp_path / "d_ncol"),
        live_client=client,
        owner_key="LiveMasterKey_2026!",
        ktv_pin="7788",
        normal_live_pin="7788",
        gateway_factory=FakeKtvGateway,
    )
    tc_col = TestClient(col_ktv)
    tc_col.get("/")
    assert tc_col.post("/api/studio/auth/unlock", json={"secret": "7788"}).status_code == 503

    app = create_app(
        data_dir=str(tmp_path / "d_norm"),
        live_client=client,
        owner_key="LiveMasterKey_2026!",
        ktv_pin="4829",
        normal_live_pin="5931",
        gateway_factory=FakeKtvGateway,
    )
    normal_user = TestClient(app, client=("10.0.0.5", 52001), headers={"x-forwarded-for": "198.51.100.41"})
    normal_user.get("/")

    assert normal_user.get("/api/live/status").status_code == 403
    res = normal_user.post("/api/studio/auth/unlock", json={"secret": "5931"})
    assert res.status_code == 200
    assert res.json()["scope"] == "live_only"

    st = normal_user.get("/api/studio/auth/state").json()
    assert st["scope"] == "live_only"
    assert st["normal_pin_configured"] is True

    # Normal Live API is accessible
    assert normal_user.get("/api/live/status").status_code == 200

    # Live Route, KTV Route, and Admin remain strictly blocked (403)
    assert normal_user.get("/api/live-route/status").status_code == 403
    assert normal_user.post("/api/live-route/verify", json={"uid": "123", "target_uid": "456"}).status_code == 403
    assert normal_user.get("/api/live-route/admin/overview").status_code == 403
    assert normal_user.get("/api/ktv-route/status").status_code == 403
    assert normal_user.post("/api/ktv-route/verify", json={"uid": "123", "room_query": "3738917"}).status_code == 403

    # Restricted overrides & outside paths blocked in live_only mode
    normal_user.post(
        "/api/accounts/login",
        json={"mode": "token", "uid": 844424942338124, "oauth_token": "tokA", "oauth_token_secret": "secA"},
    )
    assert (
        normal_user.post(
            "/api/live/start",
            json={"uid": "844424942338124", "flavor": "suaraku", "media_mode": "media_file", "source_path": "/etc/passwd"},
        ).status_code
        == 403
    )
    assert (
        normal_user.post(
            "/api/live/start",
            json={"uid": "844424942338124", "flavor": "org", "media_mode": "none", "custom_push_url": "rtmp://evil/x"},
        ).status_code
        == 403
    )

    # Logout restores locked state
    assert normal_user.post("/api/studio/auth/logout").json()["scope"] == "locked"
    assert normal_user.get("/api/live/status").status_code == 403
