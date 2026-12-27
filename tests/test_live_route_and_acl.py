"""Comprehensive tests for fail-closed Live Route ACL, security gates, and A -> B instant switch lifecycle."""
import json
import time

from fastapi.testclient import TestClient

from app.auth import login_with_tokens
from app.gateway import CHAT, fields, first, parse_chat_event
from app.live_client import LiveClient, parse_live_share_link
from app.live_route import LiveRouteManager
from app.main import create_app
from app.route_acl import ROUTE_COOKIE_NAME


class FakePopen:
    def __init__(self, cmd, **kwargs):
        self.cmd = cmd
        self.stderr = iter(["frame= 12 fps=24 q=12.0 size=14kB"])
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


class FakeGatewayClient:
    def __init__(self):
        self.state = "disconnected"
        self.connected_args = None
        self.switches = []
        self.disconnected = False

    def connect(self, account, target_id, room_addr, app_name, ver_name, app_ver, country, stream_type="zego", room_type=1, owner_uid=None):
        self.connected_args = {
            "uid": account["uid"],
            "target_id": target_id,
            "room_addr": room_addr,
            "app_name": app_name,
            "ver_name": ver_name,
            "app_ver": app_ver,
            "owner_uid": owner_uid,
        }
        self.state = "joined"
        return {"state": "joined"}

    def send_stream_switch(self, creator_peer_info, live_id, room_id=0, stream_type="zorro", source="switch"):
        self.switches.append((creator_peer_info, live_id, room_id, stream_type, source))
        return {"sent": True}

    def disconnect(self):
        self.disconnected = True
        self.state = "disconnected"


class RouteStubLiveClient(LiveClient):
    def __init__(self):
        super().__init__()
        self.calls = []
        self.b_peer = "me://stream.starmakerstudios.com/BucketB/streamB"
        self.a_peer = "me://stream.starmakerstudios.com/BucketA/streamA"
        self.b_live_id = 555001
        self.b_room_id = 990011

    def prepare_live(self, account, flavor_key, live_name="", support_protocal="", sdk_type=0):
        self.calls.append(("prepare", flavor_key, str(account["uid"])))
        return {
            "flavor_key": flavor_key,
            "flavor_label": flavor_key,
            "live_id": 777001,
            "room_id": 880011,
            "index": 880011,
            "stream_type": "kax",
            "rtc_type": "",
            "push_url": "rtmp://148.153.96.167:1100/rtmp/777001_key?token=xyz",
            "rtn_push_url": "",
            "has_rtmp_push": True,
            "room_addr": "sg-front.starmakerstudios.com:20000",
            "addr_list": ["sg-front.starmakerstudios.com:20000"],
            "user_live_name": live_name,
            "user_live_category": 1,
            "categories": [{"id": 1, "name": "Singer"}],
            "tokens": {},
            "ms_config": {},
            "accept_pk": 1,
            "server_time": 1798400000,
        }

    def start_live(self, account, flavor_key, live_id, name, **kwargs):
        self.calls.append(("start", flavor_key, live_id, kwargs.get("is_inform_fans")))
        return {"dm_error": 0, "error_msg": ""}

    def keep_alive(self, account, flavor_key, live_id):
        self.calls.append(("alive", flavor_key, live_id))
        return {"dm_error": 0, "error_msg": ""}

    def stop_live(self, account, flavor_key, live_id, is_send_msg=False):
        self.calls.append(("stop", flavor_key, live_id))
        return {"dm_error": 0, "error_msg": ""}

    def submit_stream_info(self, account, flavor_key, live_id, stream_type, info, is_notice=1, rtc_type=""):
        self.calls.append(("stream_info", flavor_key, live_id, stream_type, info, is_notice, rtc_type))
        parsed = json.loads(info)
        if int(live_id) == self.b_live_id:
            self.b_peer = parsed.get("creatorPeerInfo", self.b_peer)
        return {"dm_error": 0, "error_msg": ""}

    def get_live_status(self, account, flavor_key, user_id=None):
        self.calls.append(("status", flavor_key, str(user_id)))
        return {
            "is_live": True,
            "status": 1,
            "live_id": 777001,
            "room_id": 880011,
            "online_real_users": 0,
            "stream_info": [
                {"type": "kax", "info": json.dumps({"livId": 777001, "creatorPeerInfo": self.a_peer})}
            ],
        }

    def get_target_live_info(self, account, flavor_key, target_uid):
        self.calls.append(("target_info", flavor_key, str(target_uid)))
        return {
            "target_uid": str(target_uid),
            "target_nickname": "TargetB",
            "live_id": self.b_live_id,
            "room_id": self.b_room_id,
            "anchor_uid": str(target_uid),
            "rtc_type": "zorro",
            "stream_info": [{"type": "zorro", "info": json.dumps({"livId": self.b_live_id, "creatorPeerInfo": self.b_peer})}],
            "creator_peer_info": self.b_peer,
            "addr_list": ["sg-front.starmakerstudios.com:20000"],
        }

    def resolve_sid(self, sid):
        self.calls.append(("resolve_sid", str(sid)))
        if str(sid) == "62091589902":
            return "7318349400405164"
        raise ValueError("SID not found")


def test_parse_live_share_link():
    parsed = parse_live_share_link("https://m.starmakerstudios.com/a-vue3/live-share?liveid=430603089&user_sid=62091589902&uid=7318349400405164")
    assert parsed == {"liveid": "430603089", "user_sid": "62091589902", "uid": "7318349400405164"}
    for bad in ("http://m.starmakerstudios.com/live/share?liveid=1&uid=2", "https://evil.example/live/share?liveid=1&uid=2"):
        try:
            parse_live_share_link(bad)
            assert False, "Expected ValueError"
        except ValueError:
            pass


def test_live_route_manager_lifecycle_and_restore(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "ffmpeg")
    client = RouteStubLiveClient()
    gateways = []

    def gw_factory():
        g = FakeGatewayClient()
        gateways.append(g)
        return g

    mgr = LiveRouteManager(live_client=client, keepalive_interval=0.05, popen_factory=FakePopen, gateway_factory=gw_factory)
    acc_a = login_with_tokens(844424942338124, "tokA", "secA", nickname="AccountA")

    st = mgr.start(
        source_account=acc_a,
        share_link="https://m.starmakerstudios.com/live/share?liveid=555001&user_sid=62091589902",
        media_mode="test_card",
    )
    assert st["state"] == "routing"
    assert st["target_uid"] == "7318349400405164"
    assert st["source_me_url"] == "me://stream.starmakerstudios.com/BucketA/streamA"
    assert st["switch_mode"] == "instant_in_room"
    assert client.b_peer == "me://stream.starmakerstudios.com/BucketA/streamA"
    assert len(gateways) == 1
    assert gateways[0].connected_args["owner_uid"] == 7318349400405164
    assert gateways[0].switches[0][0] == "me://stream.starmakerstudios.com/BucketA/streamA"

    # Simulate drift on B and verify monitor re-applies A's stream_info + gateway notify
    client.b_peer = "me://stream.starmakerstudios.com/BucketB/streamB"
    time.sleep(0.14)
    assert client.b_peer == "me://stream.starmakerstudios.com/BucketA/streamA"

    stopped = mgr.stop("done")
    assert stopped["stopped"] is True
    assert stopped["status"]["state"] == "idle"
    assert client.b_peer == "me://stream.starmakerstudios.com/BucketB/streamB"
    assert gateways[0].disconnected is True
    assert gateways[0].switches[-1][0] == "me://stream.starmakerstudios.com/BucketB/streamB"
    assert any(c[0] == "stop" and c[2] == 777001 for c in client.calls)


def test_fail_closed_security_and_permission_workflow(tmp_path, monkeypatch):
    monkeypatch.setattr("shutil.which", lambda name: "ffmpeg")
    client = RouteStubLiveClient()

    # 1. When GOLIVE_OWNER_KEY is unset/too short, owner unlock refuses (503) and all route endpoints fail closed (403).
    locked_app = create_app(data_dir=str(tmp_path / "d1"), live_client=client, owner_key="short", gateway_factory=FakeGatewayClient)
    tc_locked = TestClient(locked_app)
    st0 = tc_locked.get("/api/live-route/auth/state").json()
    assert st0["authorized"] is False
    assert st0["owner_configured"] is False
    assert tc_locked.post("/api/live-route/auth/owner", json={"owner_key": "short"}).status_code == 503
    assert tc_locked.get("/api/live-route/status").status_code == 403

    # 2. Properly configured Owner Key unlocks Owner workspace ONLY and isolates everyone else.
    app = create_app(
        data_dir=str(tmp_path / "d2"),
        live_client=client,
        owner_key="SuperSecretOwnerPassphrase_2026!",
        gateway_factory=FakeGatewayClient,
    )
    owner = TestClient(app, headers={"x-forwarded-for": "198.51.100.10"})
    guest = TestClient(app, headers={"x-forwarded-for": "198.51.100.20"})
    attacker = TestClient(app, headers={"x-forwarded-for": "203.0.113.99"})
    # TestClient direct host is 'testclient' (non-private string), so verify XFF spoofing CANNOT bypass IP lockout,
    # while explicit proxy client IPs isolate owner/guest/attacker cleanly.
    proxied_attacker = TestClient(app, client=("10.0.0.5", 50000), headers={"x-forwarded-for": "9.9.9.9, 203.0.113.99"})
    proxied_attacker.get("/")
    for _ in range(5):
        assert proxied_attacker.post("/api/live-route/auth/owner", json={"owner_key": "wrong"}).status_code == 403
    # Spoofing a different leftmost X-Forwarded-For IP still uses rightmost edge IP 203.0.113.99 -> blocked (429)!
    spoofed_attacker = TestClient(app, client=("10.0.0.5", 50001), headers={"x-forwarded-for": "1.1.1.1, 203.0.113.99"})
    spoofed_attacker.get("/")
    assert spoofed_attacker.post("/api/live-route/auth/owner", json={"owner_key": "SuperSecretOwnerPassphrase_2026!"}).status_code == 429

    # Cross-site Sec-Fetch-Site / Origin mismatch MUST be blocked (403)
    owner = TestClient(app, client=("10.0.0.5", 50002), headers={"x-forwarded-for": "198.51.100.10"})
    guest = TestClient(app, client=("10.0.0.5", 50003), headers={"x-forwarded-for": "198.51.100.20"})
    attacker = TestClient(app, client=("10.0.0.5", 50004), headers={"x-forwarded-for": "203.0.113.77"})

    # Establish workspace cookies
    owner.get("/")
    guest.get("/")
    attacker.get("/")

    assert owner.post(
        "/api/live-route/auth/owner",
        json={"owner_key": "SuperSecretOwnerPassphrase_2026!"},
        headers={"sec-fetch-site": "cross-site"},
    ).status_code == 403

    # Unauthorized guest cannot verify, start, stop, or access admin
    assert guest.get("/api/live-route/status").status_code == 403
    assert guest.get("/api/live-route/admin/overview").status_code == 403
    assert guest.post("/api/live-route/verify", json={"uid": "123", "target_uid": "456"}).status_code == 403

    # Brute force lockout after 5 wrong owner key attempts (even across fresh cookies from same IP)
    for _ in range(5):
        assert attacker.post("/api/live-route/auth/owner", json={"owner_key": "wrong-guess"}).status_code == 403
    assert attacker.post("/api/live-route/auth/owner", json={"owner_key": "SuperSecretOwnerPassphrase_2026!"}).status_code == 429
    attacker_fresh = TestClient(app, client=("10.0.0.5", 50005), headers={"x-forwarded-for": "203.0.113.77"})
    attacker_fresh.get("/")
    assert attacker_fresh.post("/api/live-route/auth/owner", json={"owner_key": "SuperSecretOwnerPassphrase_2026!"}).status_code == 429

    # Owner unlocks
    assert owner.post("/api/live-route/auth/owner", json={"owner_key": "SuperSecretOwnerPassphrase_2026!"}).status_code == 200
    owner_grant_cookie = owner.cookies.get(ROUTE_COOKIE_NAME)
    assert owner_grant_cookie

    # Cross-workspace cookie replay MUST fail (attacker using owner's grant cookie with attacker's workspace cookie)
    attacker.cookies.set(ROUTE_COOKIE_NAME, owner_grant_cookie)
    assert attacker.get("/api/live-route/admin/overview").status_code == 403
    assert attacker.get("/api/live-route/status").status_code == 403
    attacker.cookies.pop(ROUTE_COOKIE_NAME, None)

    # Guest logs in an account A, uploads a gallery video, and requests owner permission
    guest.post("/api/accounts/login", json={"mode": "token", "uid": 844424942338124, "oauth_token": "tA", "oauth_token_secret": "sA"})
    up = guest.post("/api/media/upload", files={"file": ("clip.mp4", b"mp4bytes", "video/mp4")})
    assert up.status_code == 200
    clip_path = up.json()["file"]["path"]

    # Create a one-time pass restricted to Target B UID 7318349400405164
    inv = owner.post("/api/live-route/admin/invites", json={"label": "RestrictedGuest", "ttl_minutes": 30, "max_uses": 1, "allowed_targets": "7318349400405164"})
    assert inv.status_code == 200
    code = inv.json()["code"]
    assert code.startswith("SMR-")

    # Guest redeems once -> permitted, attacker cannot reuse same 1-use code
    assert guest.post("/api/live-route/auth/redeem", json={"code": code}).status_code == 200
    assert attacker.post("/api/live-route/auth/redeem", json={"code": code}).status_code == 403

    # Guest CANNOT hit admin endpoints, CANNOT route to an unapproved target UID, CANNOT pass arbitrary path outside media_dir or custom_kax_url
    assert guest.get("/api/live-route/admin/overview").status_code == 403
    assert guest.post("/api/live-route/verify", json={"uid": "844424942338124", "target_uid": "9999999"}).status_code == 403
    assert guest.post(
        "/api/live-route/start",
        json={"uid": "844424942338124", "target_uid": "7318349400405164", "media_mode": "media_file", "source_path": "/etc/passwd"},
    ).status_code == 403
    assert guest.post(
        "/api/live-route/start",
        json={"uid": "844424942338124", "target_uid": "7318349400405164", "media_mode": "none", "custom_kax_url": "me://evil/a/b"},
    ).status_code == 403

    # Guest CAN verify and start Live Route to allowed target using uploaded gallery clip
    assert guest.post("/api/live-route/verify", json={"uid": "844424942338124", "target_uid": "7318349400405164"}).status_code == 200
    assert guest.post(
        "/api/live-route/start",
        json={"uid": "844424942338124", "target_uid": "7318349400405164", "media_mode": "media_file", "source_path": clip_path},
    ).status_code == 200

    # Owner sees active route & revokes guest's grant -> stops active route immediately & restores B!
    snap = owner.get("/api/live-route/admin/overview").json()
    assert len(snap["active_routes"]) == 1
    guest_grants = [g for g in snap["grants"] if g["role"] == "user"]
    assert len(guest_grants) == 1
    assert owner.post(f"/api/live-route/admin/grants/{guest_grants[0]['grant_id']}/revoke").status_code == 200
    assert client.b_peer == "me://stream.starmakerstudios.com/BucketB/streamB"
    assert guest.get("/api/live-route/status").status_code == 403

    # Test request -> approve -> emergency kill-all workflow
    assert guest.post("/api/live-route/auth/request", json={"note": "Guest Test"}).status_code == 200
    reqs = owner.get("/api/live-route/admin/overview").json()["requests"]
    assert len(reqs) == 1
    assert owner.post(f"/api/live-route/admin/requests/{reqs[0]['request_id']}/approve", json={"ttl_minutes": 15}).status_code == 200
    # Guest picks up the approved cookie automatically on next auth/state poll!
    assert guest.get("/api/live-route/auth/state").json()["authorized"] is True
    assert owner.post("/api/live-route/admin/kill-all").status_code == 200
    assert guest.get("/api/live-route/status").status_code == 403
