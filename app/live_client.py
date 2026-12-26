"""StarMaker Live Broadcast HTTP client across Org (sm), Lite (tvp), and Suaraku (sm_id)."""
import json
import secrets
import time
import urllib.parse
from typing import Any, Dict, List, Optional

import requests

from .auth import clean_unicode, sign_oauth_request
from .flavors import FlavorSpec, get_flavor


class LiveApiError(RuntimeError):
    """Raised when StarMaker live endpoints return an HTTP or dm_error failure."""

    def __init__(self, message: str, status_code: int = 200, dm_error: Optional[int] = None, raw: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.status_code = status_code
        self.dm_error = dm_error
        self.raw = raw or {}


class LiveClient:
    """Stateless signed HTTP client for StarMaker live broadcast control-plane endpoints."""

    def __init__(self, http_session: Optional[requests.Session] = None, timeout: int = 15):
        self.http = http_session or requests.Session()
        self.timeout = timeout

    def _signed_request(
        self,
        account: Dict[str, Any],
        spec: FlavorSpec,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        url = f"{spec.base_url()}/{path.lstrip('/')}"
        query_str = urllib.parse.urlencode(params) if params else None
        auth_header = sign_oauth_request(
            consumer_key=spec.consumer_key,
            consumer_secret=spec.consumer_secret,
            token_key=str(account["oauth_token"]),
            token_secret=str(account["oauth_token_secret"]),
            url=url,
            method=method,
            query=query_str,
        )
        unique_key = f"{secrets.token_hex(16)}{int(time.time() * 1000)}"
        headers = spec.default_headers(
            device_id=str(account.get("device_id") or "d4ffb044075d5da6"),
            unique_key=unique_key,
            authorization=auth_header,
        )
        full_url = f"{url}?{query_str}" if query_str else url
        if method.upper() == "GET":
            resp = self.http.get(full_url, headers=headers, timeout=self.timeout)
        else:
            resp = self.http.post(full_url, headers=headers, json=json_body or {}, timeout=self.timeout)

        try:
            payload = resp.json()
        except Exception as exc:
            raise LiveApiError(
                f"Non-JSON response from {path} (HTTP {resp.status_code})",
                status_code=resp.status_code,
            ) from exc

        if resp.status_code >= 400:
            err = payload.get("error") if isinstance(payload.get("error"), dict) else {}
            msg = err.get("message") or payload.get("error_msg") or payload.get("message") or f"HTTP {resp.status_code}"
            raise LiveApiError(str(msg), status_code=resp.status_code, dm_error=payload.get("dm_error"), raw=payload)

        dm_error = payload.get("dm_error")
        if dm_error is not None and int(dm_error) != 0:
            msg = payload.get("error_msg") or f"dm_error={dm_error}"
            raise LiveApiError(str(msg), status_code=resp.status_code, dm_error=int(dm_error), raw=payload)

        return payload

    def prepare_live(
        self,
        account: Dict[str, Any],
        flavor_key: str,
        live_name: str = "",
        support_protocal: str = "",
        sdk_type: int = 0,
    ) -> Dict[str, Any]:
        """Call live/live/pre and normalize returned room, token, category, and RTMP push metadata."""
        spec = get_flavor(flavor_key)
        params = spec.build_pre_params(
            uid=int(account["uid"]),
            live_name=live_name,
            support_protocal=support_protocal,
            sdk_type=sdk_type,
        )
        raw = self._signed_request(account, spec, "GET", "live/live/pre", params=params)
        data = raw.get("data") if isinstance(raw.get("data"), dict) else {}

        expiry_time = int(data.get("expiry_time") or 0)
        ban_reason = clean_unicode(data.get("ban_reason") or "")
        if ban_reason or expiry_time > 0:
            raise LiveApiError(
                ban_reason or f"Account live access restricted until {expiry_time}",
                status_code=200,
                dm_error=-1,
                raw=raw,
            )

        parsed_tokens: Dict[str, Any] = {}
        tokens_raw = data.get("tokens")
        if isinstance(tokens_raw, str) and tokens_raw.strip():
            try:
                parsed_tokens = json.loads(tokens_raw)
            except Exception:
                parsed_tokens = {"raw": tokens_raw}
        elif isinstance(tokens_raw, dict):
            parsed_tokens = tokens_raw

        ms_config: Dict[str, Any] = {}
        ms_raw = data.get("msConfig")
        if isinstance(ms_raw, str) and ms_raw.strip():
            try:
                ms_config = json.loads(ms_raw)
            except Exception:
                ms_config = {}

        categories: List[Dict[str, Any]] = []
        for cat in data.get("live_category") or []:
            if isinstance(cat, dict):
                categories.append({"id": int(cat.get("id") or 0), "name": clean_unicode(cat.get("name") or "")})

        push_url = str(data.get("push_url") or "")
        rtn_push_url = str(data.get("rtn_push_url") or "")

        return {
            "flavor_key": spec.key,
            "flavor_label": spec.label,
            "live_id": int(data.get("live_id") or 0),
            "room_id": int(data.get("room_id") or 0),
            "index": int(data.get("index") or 0),
            "stream_type": str(data.get("stream_type") or ""),
            "rtc_type": str(data.get("rtc_type") or ""),
            "push_url": push_url,
            "rtn_push_url": rtn_push_url,
            "has_rtmp_push": bool(push_url.startswith("rtmp://")),
            "room_addr": str(data.get("room_addr") or "sg-front.starmakerstudios.com:20000"),
            "addr_list": list(data.get("addr_list") or []),
            "user_live_name": clean_unicode(data.get("user_live_name") or ""),
            "user_live_category": int(data.get("user_live_category") or (categories[0]["id"] if categories else 1)),
            "categories": categories,
            "tokens": parsed_tokens,
            "ms_config": ms_config,
            "accept_pk": int(data.get("accept_pk") or 0),
            "server_time": int(data.get("server_time") or 0),
        }

    def get_sdk_conf(self, account: Dict[str, Any], flavor_key: str) -> Dict[str, Any]:
        """Fetch flavor-specific streaming SDK configuration."""
        spec = get_flavor(flavor_key)
        raw = self._signed_request(account, spec, "GET", spec.sdk_conf_path)
        return raw.get("data") if isinstance(raw.get("data"), dict) else raw

    def get_rtc_tokens(
        self,
        account: Dict[str, Any],
        flavor_key: str,
        room_id: int,
        scenes: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Request RTC tokens (for Org/Lite live-go-service-v1/rtc-token/live)."""
        spec = get_flavor(flavor_key)
        body = {"room_id": int(room_id), "scenes": scenes or ["join"]}
        raw = self._signed_request(account, spec, "POST", "live-go-service-v1/rtc-token/live", json_body=body)
        data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
        tokens_raw = data.get("tokens")
        if isinstance(tokens_raw, str):
            try:
                return json.loads(tokens_raw)
            except Exception:
                return {"raw": tokens_raw}
        return data

    def start_live(
        self,
        account: Dict[str, Any],
        flavor_key: str,
        live_id: int,
        name: str,
        category_id: int = 1,
        city: str = "",
        lat: float = 0.0,
        lon: float = 0.0,
        ip: str = "49.36.1.1",
        output_width: int = 544,
        output_height: int = 960,
        is_refuse_3d_gift: int = 0,
        is_inform_fans: bool = False,
        channel_type: int = 0,
        bg_mix_mode: int = 0,
        quality_identification_open: bool = False,
    ) -> Dict[str, Any]:
        """Start the live broadcast via live/live/start."""
        spec = get_flavor(flavor_key)
        payload = spec.build_start_payload(
            live_id=live_id,
            name=name,
            category_id=category_id,
            city=city,
            lat=lat,
            lon=lon,
            ip=ip,
            output_width=output_width,
            output_height=output_height,
            is_refuse_3d_gift=is_refuse_3d_gift,
            is_inform_fans=is_inform_fans,
            channel_type=channel_type,
            bg_mix_mode=bg_mix_mode,
            quality_identification_open=quality_identification_open,
        )
        return self._signed_request(account, spec, "POST", "live/live/start", json_body=payload)

    def keep_alive(self, account: Dict[str, Any], flavor_key: str, live_id: int) -> Dict[str, Any]:
        """Send live/live/alive heartbeat for an active broadcast."""
        spec = get_flavor(flavor_key)
        return self._signed_request(account, spec, "POST", "live/live/alive", json_body={"live_id": int(live_id)})

    def stop_live(
        self,
        account: Dict[str, Any],
        flavor_key: str,
        live_id: int,
        is_send_msg: bool = False,
    ) -> Dict[str, Any]:
        """Stop the active live broadcast via live/live/stop."""
        spec = get_flavor(flavor_key)
        payload = spec.build_stop_payload(live_id=live_id, is_send_msg=is_send_msg)
        return self._signed_request(account, spec, "POST", "live/live/stop", json_body=payload)

    def get_live_status(self, account: Dict[str, Any], flavor_key: str, user_id: Optional[int] = None) -> Dict[str, Any]:
        """Fetch live broadcast status for a user via live/live/{user_id}."""
        spec = get_flavor(flavor_key)
        target_uid = int(user_id if user_id is not None else account["uid"])
        raw = self._signed_request(account, spec, "GET", f"live/live/{target_uid}")
        data = raw.get("data") if isinstance(raw.get("data"), dict) else {}
        live = data.get("live") if isinstance(data.get("live"), dict) else None
        return {
            "is_live": bool(live and int(live.get("status") or 0) == 1),
            "status": int(live.get("status") or 0) if live else 0,
            "live_id": int(live.get("live_id") or 0) if live else 0,
            "room_id": int(live.get("room_id") or 0) if live else 0,
            "online_real_users": int(live.get("online_real_users") or 0) if live else 0,
            "stream_info": list(live.get("stream_info") or []) if live else [],
        }

    def submit_stream_info(
        self,
        account: Dict[str, Any],
        flavor_key: str,
        live_id: int,
        stream_type: str,
        info: str,
        is_notice: int = 1,
        rtc_type: str = "",
    ) -> Dict[str, Any]:
        """Report stream metadata via live/stream/info."""
        spec = get_flavor(flavor_key)
        body: Dict[str, Any] = {
            "live_id": int(live_id),
            "type": stream_type,
            "info": info,
            "is_notice": int(is_notice),
        }
        if spec.start_mode == "modern":
            body["rtc_type"] = rtc_type
        return self._signed_request(account, spec, "POST", "live/stream/info", json_body=body)
