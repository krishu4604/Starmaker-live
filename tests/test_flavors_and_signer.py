"""Tests for flavor configuration matrix, OAuth signing, and session persistence."""
import urllib.parse

import pytest

from app.auth import SessionStore, login_with_tokens, sanitize_account, sign_oauth_request
from app.flavors import CONSUMER_KEY_V16, SUARAKU_CONSUMER_KEY, get_flavor


def test_flavor_lookup_and_rejection():
    org = get_flavor("org")
    lite = get_flavor("LITE")
    suaraku = get_flavor("suaraku")
    assert org.flavor == "sm"
    assert lite.flavor == "tvp"
    assert suaraku.flavor == "sm_id"
    assert org.consumer_key == CONSUMER_KEY_V16
    assert lite.consumer_key == CONSUMER_KEY_V16
    assert suaraku.consumer_key == SUARAKU_CONSUMER_KEY

    with pytest.raises(ValueError, match="Unsupported app flavor"):
        get_flavor("unknown_app")


def test_user_agent_and_pre_params_differ_by_flavor():
    org = get_flavor("org")
    lite = get_flavor("lite")
    suaraku = get_flavor("suaraku")

    assert org.user_agent("dev123") == "sm/9.25.3/Android/15/google play/dev123/WIFI"
    assert lite.user_agent("dev123") == "tvp/9.12.3/Android/15/google play/dev123/WIFI"
    assert suaraku.user_agent("dev123") == "sm_id/7.3.2/Android/15/google play/dev123/WIFI"

    org_pre = org.build_pre_params(uid=7318349400405164)
    assert org_pre["channel"] == "7318349400405164"
    assert org_pre["streamCreatePara"] == "{}"
    assert org_pre["sdk_type"] == 0
    assert "zegoplus" in org_pre["support_protocal"]

    suaraku_pre = suaraku.build_pre_params(uid=7318349400405164, live_name="Hello")
    assert suaraku_pre == {"live_name": "Hello", "device": "SM-M325F", "manufacor": "samsung"}


def test_start_and_stop_payload_shapes():
    org_start = get_flavor("org").build_start_payload(live_id=101, name="Room", category_id=1, is_inform_fans=False)
    assert len(org_start) == 14
    assert org_start["channel_type"] == 0
    assert org_start["is_inform_fans"] is False

    suaraku_start = get_flavor("suaraku").build_start_payload(live_id=101, name="Room", category_id=2)
    assert set(suaraku_start.keys()) == {"live_id", "name", "city", "lat", "lon", "ip", "category_id"}

    assert get_flavor("org").build_stop_payload(101, is_send_msg=False) == {"live_id": 101, "is_send_msg": False}
    assert get_flavor("suaraku").build_stop_payload(101, is_send_msg=True) == {"live_id": 101}


def test_oauth_signature_deterministic():
    url = "https://api.starmakerstudios.com/api/v17/android/sm_id/id-ID/phone/xxhdpi/live/live/pre"
    q = urllib.parse.urlencode({"live_name": "", "device": "SM-M325F", "manufacor": "samsung"})
    hdr1 = sign_oauth_request(
        SUARAKU_CONSUMER_KEY,
        get_flavor("suaraku").consumer_secret,
        "tok123",
        "sec456",
        url,
        method="GET",
        query=q,
        timestamp=1700000000,
        nonce="17000000001700000000",
    )
    hdr2 = sign_oauth_request(
        SUARAKU_CONSUMER_KEY,
        get_flavor("suaraku").consumer_secret,
        "tok123",
        "sec456",
        url,
        method="GET",
        query=q,
        timestamp=1700000000,
        nonce="17000000001700000000",
    )
    assert hdr1 == hdr2
    assert f'oauth_consumer_key="{SUARAKU_CONSUMER_KEY}"' in hdr1
    assert 'oauth_token="tok123"' in hdr1


def test_session_store_and_redaction(tmp_path):
    store = SessionStore(str(tmp_path / "sessions.json"))
    acc = login_with_tokens(
        uid=123456,
        oauth_token="secret_tok",
        oauth_token_secret="super_secret",
        nickname="Tester",
        email="tester@example.com",
    )
    store.upsert(acc)
    public_list = store.list_public()
    assert len(public_list) == 1
    assert public_list[0]["uid"] == "123456"
    assert "oauth_token_secret" not in public_list[0]
    assert "oauth_token" not in sanitize_account(acc)

    assert store.get(123456)["oauth_token_secret"] == "super_secret"
    assert store.delete(123456) is True
    assert store.delete(123456) is False
