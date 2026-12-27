"""Live Route (A -> B) controller: streams A's media via Kax relay and switches B live in-room + on re-join."""
import json
import subprocess
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .flavors import get_flavor
from .gateway import LiveGatewayClient, ROOM_TYPE_LIVE
from .live_client import LiveApiError, LiveClient, parse_live_share_link
from .streamer import FfmpegProcessController, derive_me_peer_url, fetch_suaraku_peer_info


class LiveRouteManager:
    """Coordinates A -> B Live Route lifecycle for a single isolated workspace."""

    def __init__(
        self,
        live_client: LiveClient,
        keepalive_interval: float = 15.0,
        popen_factory: Callable[..., Any] = subprocess.Popen,
        gateway_factory: Optional[Callable[[], LiveGatewayClient]] = None,
    ) -> None:
        self.live_client = live_client
        self.keepalive_interval = keepalive_interval
        self.gateway_factory = gateway_factory or LiveGatewayClient
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._monitor_thread: Optional[threading.Thread] = None
        self._ffmpeg = FfmpegProcessController(popen_factory=popen_factory, lock=self._lock)
        self._gateway: Optional[LiveGatewayClient] = None

        self.state: str = "idle"  # idle | routing | error
        self.error: str = ""
        self.source_account: Optional[Dict[str, Any]] = None
        self.source_live_id: int = 0
        self.source_room_id: int = 0
        self.source_me_url: str = ""
        self.push_url: str = ""
        self.target_uid: str = ""
        self.target_nickname: str = ""
        self.target_live_id: int = 0
        self.target_room_id: int = 0
        self.original_creator_peer_info: str = ""
        self.switch_mode: str = ""
        self.started_at: float = 0.0
        self.keepalive_count: int = 0
        self.drift_reapplied_count: int = 0
        self.media_mode: str = "none"

    def resolve_and_verify(
        self,
        source_account: Dict[str, Any],
        target_uid: str = "",
        target_sid: str = "",
        share_link: str = "",
        allowed_targets: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Resolve B's identity (from UID, SID, or share link) and verify B is currently live."""
        own_uid = str(source_account["uid"])
        clean_uid = str(target_uid or "").strip()
        clean_sid = str(target_sid or "").strip()
        clean_link = str(share_link or "").strip()
        link_fields: Dict[str, str] = {}

        if clean_link:
            link_fields = parse_live_share_link(clean_link)
            if "uid" in link_fields:
                if clean_uid and clean_uid != link_fields["uid"]:
                    raise ValueError("Entered Target UID does not match the share link UID.")
                clean_uid = link_fields["uid"]
            if "user_sid" in link_fields:
                if clean_sid and clean_sid != link_fields["user_sid"]:
                    raise ValueError("Entered Target SID does not match the share link SID.")
                clean_sid = link_fields["user_sid"]

        if not clean_uid and clean_sid:
            clean_uid = self.live_client.resolve_sid(clean_sid)

        if not clean_uid or not clean_uid.isdigit() or int(clean_uid) <= 0:
            raise ValueError("Enter Target B internal UID, public SID, or live share link.")
        if clean_uid == own_uid:
            raise ValueError("Source A and Target B must be different accounts.")

        if allowed_targets and clean_uid not in allowed_targets:
            raise PermissionError(f"Permission scope restricts Live Route to target UID(s): {', '.join(allowed_targets)}")

        info = self.live_client.get_target_live_info(source_account, "org", clean_uid)
        if link_fields.get("liveid") and int(link_fields["liveid"]) != int(info["live_id"]):
            raise LiveApiError("Target B's current live ID differs from the pasted share link.")

        return {
            "target_uid": info["target_uid"],
            "target_sid": clean_sid,
            "target_nickname": info.get("target_nickname") or "",
            "live_id": int(info["live_id"]),
            "room_id": int(info["room_id"]),
            "creator_peer_info": info.get("creator_peer_info") or "",
            "addr_list": list(info.get("addr_list") or ["sg-front.starmakerstudios.com:20000"]),
        }

    def start(
        self,
        source_account: Dict[str, Any],
        target_uid: str = "",
        target_sid: str = "",
        share_link: str = "",
        media_mode: str = "media_file",
        source_path: str = "",
        audio_path: str = "",
        custom_kax_url: str = "",
        allowed_targets: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Start A's Kax stream via FFmpeg, update B stream_info, and trigger instant in-room switch."""
        with self._lock:
            if self.state == "routing":
                raise ValueError("Live Route is already active in this workspace. Stop it first.")

            chosen_mode = (media_mode or "media_file").strip().lower()
            clean_custom = str(custom_kax_url or "").strip()
            if chosen_mode == "none" and not clean_custom:
                raise ValueError("Select a video/media source (or provide a custom me:// URL) to stream into B.")

            verified = self.resolve_and_verify(
                source_account=source_account,
                target_uid=target_uid,
                target_sid=target_sid,
                share_link=share_link,
                allowed_targets=allowed_targets,
            )

            self._ffmpeg.clear_logs()
            self.error = ""
            relay_live_id = 0
            relay_room_id = 0
            active_me_url = clean_custom
            push_url = ""

            if not clean_custom:
                pre = self.live_client.prepare_live(source_account, "suaraku", live_name="LiveRoute")
                relay_live_id = int(pre["live_id"])
                relay_room_id = int(pre["room_id"])
                push_url = str(pre.get("push_url") or "")
                if not push_url.startswith("rtmp://"):
                    raise LiveApiError("Source A Kax relay did not return an RTMP push URL.")

                self._ffmpeg.start(
                    push_url=push_url,
                    media_mode=chosen_mode,
                    source_path=source_path,
                    audio_path=audio_path,
                )
                time.sleep(0.5)

                try:
                    self.live_client.start_live(
                        account=source_account,
                        flavor_key="suaraku",
                        live_id=relay_live_id,
                        name="LiveRoute",
                        category_id=int(pre.get("user_live_category") or 1),
                        is_inform_fans=False,
                    )
                    server_peer = fetch_suaraku_peer_info(self.live_client, source_account, relay_live_id)
                    active_me_url = server_peer or derive_me_peer_url(push_url)
                    if not active_me_url:
                        raise LiveApiError("Could not resolve Source A's server me:// stream URL.")
                except Exception:
                    self._ffmpeg.stop()
                    try:
                        if relay_live_id > 0:
                            self.live_client.stop_live(source_account, "suaraku", relay_live_id, is_send_msg=False)
                    except Exception:
                        pass
                    raise

            target_live_id = int(verified["live_id"])
            target_room_id = int(verified["room_id"])
            target_uid_resolved = str(verified["target_uid"])
            original_peer = str(verified.get("creator_peer_info") or "")

            info_json = json.dumps(
                {
                    "roomId": target_room_id,
                    "livId": target_live_id,
                    "groupId": "",
                    "creatorPeerInfo": active_me_url,
                },
                separators=(",", ":"),
            )
            try:
                self.live_client.submit_stream_info(
                    account=source_account,
                    flavor_key="org",
                    live_id=target_live_id,
                    stream_type="zorro",
                    info=info_json,
                    is_notice=1,
                    rtc_type="zorro",
                )
            except Exception:
                self._ffmpeg.stop()
                if relay_live_id > 0:
                    try:
                        self.live_client.stop_live(source_account, "suaraku", relay_live_id, is_send_msg=False)
                    except Exception:
                        pass
                raise

            gw = self.gateway_factory()
            switch_mode = "rejoin_only"
            addrs = verified.get("addr_list") or ["sg-front.starmakerstudios.com:20000"]
            org_spec = get_flavor("org")
            try:
                gw.connect(
                    account=source_account,
                    target_id=target_live_id,
                    room_addr=addrs[0],
                    app_name=org_spec.flavor,
                    ver_name=org_spec.gateway_version_name,
                    app_ver=org_spec.gateway_version_code,
                    country=org_spec.country,
                    stream_type="zorro",
                    room_type=ROOM_TYPE_LIVE,
                    owner_uid=int(target_uid_resolved),
                )
                gw.send_stream_switch(
                    creator_peer_info=active_me_url,
                    live_id=target_live_id,
                    room_id=target_room_id,
                    stream_type="zorro",
                    source="switch",
                )
                switch_mode = "instant_in_room"
                self._ffmpeg.logs.append("Instant in-room switch broadcast sent (tinyType=15).")
            except Exception as exc:
                switch_mode = f"rejoin_only ({exc})"
                self._ffmpeg.logs.append(f"Gateway instant switch skipped: {exc}. Re-joining viewers see A.")
                try:
                    gw.disconnect()
                except Exception:
                    pass
                gw = None

            self.source_account = dict(source_account)
            self.source_live_id = relay_live_id
            self.source_room_id = relay_room_id
            self.source_me_url = active_me_url
            self.push_url = push_url
            self.target_uid = target_uid_resolved
            self.target_nickname = str(verified.get("target_nickname") or "")
            self.target_live_id = target_live_id
            self.target_room_id = target_room_id
            self.original_creator_peer_info = original_peer
            self.switch_mode = switch_mode
            self.media_mode = chosen_mode
            self.started_at = time.time()
            self.keepalive_count = 0
            self.drift_reapplied_count = 0
            self._gateway = gw
            self.state = "routing"

            self._stop_event.clear()
            self._monitor_thread = threading.Thread(
                target=self._monitor_loop,
                args=(dict(source_account), relay_live_id, target_uid_resolved, target_live_id, target_room_id, active_me_url),
                name="golive-route-monitor",
                daemon=True,
            )
            self._monitor_thread.start()
            return self.status()

    def _monitor_loop(
        self,
        source_account: Dict[str, Any],
        relay_live_id: int,
        target_uid: str,
        target_live_id: int,
        target_room_id: int,
        active_me_url: str,
    ) -> None:
        while not self._stop_event.wait(self.keepalive_interval):
            try:
                if relay_live_id > 0:
                    self.live_client.keep_alive(source_account, "suaraku", relay_live_id)
                info = self.live_client.get_target_live_info(source_account, "org", target_uid)
                if int(info["live_id"]) != int(target_live_id):
                    with self._lock:
                        self.error = "Target B's live session changed or ended."
                    break
                if info.get("creator_peer_info") != active_me_url:
                    reapply = json.dumps(
                        {
                            "roomId": target_room_id,
                            "livId": target_live_id,
                            "groupId": "",
                            "creatorPeerInfo": active_me_url,
                        },
                        separators=(",", ":"),
                    )
                    self.live_client.submit_stream_info(
                        account=source_account,
                        flavor_key="org",
                        live_id=target_live_id,
                        stream_type="zorro",
                        info=reapply,
                        is_notice=1,
                        rtc_type="zorro",
                    )
                    with self._lock:
                        gw = self._gateway
                    if gw is not None and gw.state == "joined":
                        try:
                            gw.send_stream_switch(active_me_url, target_live_id, target_room_id)
                        except Exception:
                            pass
                    with self._lock:
                        self.drift_reapplied_count += 1
                with self._lock:
                    if self.state == "routing" and self.target_live_id == target_live_id:
                        self.keepalive_count += 1
            except Exception as exc:
                with self._lock:
                    self.error = f"Monitor notice: {exc}"
        if not self._stop_event.is_set():
            self.stop(reason=self.error or "Live Route monitor stopped.")

    def stop(self, reason: str = "") -> Dict[str, Any]:
        """Stop FFmpeg, restore Target B's original stream_info, disconnect gateway, and stop A's relay live."""
        with self._lock:
            self._stop_event.set()
            was_routing = self.state == "routing"
            account = dict(self.source_account) if self.source_account else None
            relay_live_id = self.source_live_id
            target_live_id = self.target_live_id
            target_room_id = self.target_room_id
            restore_peer = self.original_creator_peer_info
            gw = self._gateway
            self._gateway = None

        self._ffmpeg.stop()
        if self._monitor_thread and self._monitor_thread.is_alive() and threading.current_thread() is not self._monitor_thread:
            self._monitor_thread.join(timeout=2)

        restore_error = ""
        if was_routing and account is not None:
            if restore_peer and target_live_id > 0:
                try:
                    info_json = json.dumps(
                        {
                            "roomId": target_room_id,
                            "livId": target_live_id,
                            "groupId": "",
                            "creatorPeerInfo": restore_peer,
                        },
                        separators=(",", ":"),
                    )
                    self.live_client.submit_stream_info(
                        account=account,
                        flavor_key="org",
                        live_id=target_live_id,
                        stream_type="zorro",
                        info=info_json,
                        is_notice=1,
                        rtc_type="zorro",
                    )
                    if gw is not None and gw.state == "joined":
                        gw.send_stream_switch(restore_peer, target_live_id, target_room_id)
                except Exception as exc:
                    restore_error = str(exc)

            if gw is not None:
                try:
                    gw.disconnect()
                except Exception:
                    pass

            if relay_live_id > 0:
                try:
                    self.live_client.stop_live(account, "suaraku", relay_live_id, is_send_msg=False)
                except Exception:
                    pass

        with self._lock:
            self.state = "idle"
            self.error = reason or restore_error
            self.source_live_id = 0
            self.source_room_id = 0
            self.source_me_url = ""
            self.push_url = ""
            self.target_uid = ""
            self.target_nickname = ""
            self.target_live_id = 0
            self.target_room_id = 0
            self.original_creator_peer_info = ""
            self.switch_mode = ""
            self.media_mode = "none"
            self.started_at = 0.0

        return {"stopped": True, "error": restore_error or reason, "status": self.status()}

    def status(self) -> Dict[str, Any]:
        """Return safe Live Route telemetry (no OAuth secrets or raw RTMP keys leaked unless active)."""
        with self._lock:
            uptime = int(time.time() - self.started_at) if self.state == "routing" and self.started_at > 0 else 0
            return {
                "state": self.state,
                "error": self.error,
                "source_uid": str(self.source_account["uid"]) if self.source_account else "",
                "source_nickname": (self.source_account or {}).get("nickname", ""),
                "source_live_id": self.source_live_id,
                "source_me_url": self.source_me_url,
                "target_uid": self.target_uid,
                "target_nickname": self.target_nickname,
                "target_live_id": self.target_live_id,
                "target_room_id": self.target_room_id,
                "switch_mode": self.switch_mode,
                "media_mode": self.media_mode,
                "uptime_sec": uptime,
                "keepalive_count": self.keepalive_count,
                "drift_reapplied_count": self.drift_reapplied_count,
                "ffmpeg_running": self._ffmpeg.running,
                "ffmpeg_exit_code": self._ffmpeg.exit_code,
                "ffmpeg_logs": list(self._ffmpeg.logs),
            }
