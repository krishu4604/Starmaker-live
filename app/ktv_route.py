"""KTV Room (A -> B singing turn) inspector, gateway monitor, and FFmpeg audio router."""
import os
import shutil
import subprocess
import threading
import time
import urllib.parse
from collections import deque
from typing import Any, Callable, Dict, Optional

from .gateway import ROOM_TYPE_KTV, LiveGatewayClient
from .live_client import LiveClient


KTV_STATUS_LABELS = {
    0: "INIT",
    1: "SINGING",
    2: "FINISHED",
    3: "GAVE_UP",
}


def build_ktv_audio_ffmpeg_command(
    push_url: str,
    audio_path: str = "",
    media_mode: str = "audio_file",
    ffmpeg_bin: Optional[str] = None,
) -> list[str]:
    """Build an FFmpeg AAC-to-FLV RTMP publish command for KTV audio routing."""
    clean_url = str(push_url or "").strip()
    if not clean_url.startswith(("rtmp://", "rtmps://")):
        raise ValueError("Valid rtmp:// or rtmps:// destination is required for FFmpeg KTV push.")
    exe = ffmpeg_bin or shutil.which("ffmpeg")
    if not exe:
        raise ValueError("FFmpeg binary is not installed or not in PATH.")

    mode = (media_mode or "audio_file").strip().lower()
    if mode not in ("audio_file", "test_tone", "stream_url"):
        raise ValueError(f"Unsupported KTV media mode: '{mode}'")

    cmd = [exe, "-hide_banner", "-loglevel", "warning"]
    if mode == "test_tone":
        cmd.extend(["-re", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-ac", "2"])
    elif mode == "stream_url":
        src = str(audio_path or "").strip()
        if not src.lower().startswith(("http://", "https://", "rtmp://", "rtmps://")):
            raise ValueError("Stream URL must start with http://, https://, rtmp://, or rtmps://.")
        cmd.extend(["-re", "-i", src])
    else:
        src = str(audio_path or "").strip()
        if not src or not os.path.isfile(src):
            raise ValueError(f"Uploaded KTV audio file not found: '{src}'")
        cmd.extend(["-re", "-stream_loop", "-1", "-i", src])

    cmd.extend([
        "-vn",
        "-c:a", "aac",
        "-b:a", "128k",
        "-ar", "48000",
        "-ac", "2",
        "-f", "flv",
        clean_url,
    ])
    return cmd


def _url_scheme(raw_url: str) -> str:
    clean = str(raw_url or "").strip()
    if not clean or "://" not in clean:
        return ""
    return urllib.parse.urlparse(clean).scheme.lower()


class KtvRouteManager:
    """Manages one Account A KTV inspection & optional RTMP audio route session."""

    def __init__(
        self,
        live_client: Optional[LiveClient] = None,
        gateway_factory: Optional[Callable[[], LiveGatewayClient]] = None,
        popen_factory: Optional[Callable[..., Any]] = None,
        poll_interval: float = 2.0,
    ) -> None:
        self.live_client = live_client or LiveClient()
        self.gateway_factory = gateway_factory or LiveGatewayClient
        self.popen_factory = popen_factory or subprocess.Popen
        self.poll_interval = max(0.2, float(poll_interval))

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._monitor_thread: Optional[threading.Thread] = None
        self._gateway: Optional[LiveGatewayClient] = None
        self._ffmpeg_proc: Optional[Any] = None
        self._ffmpeg_log_thread: Optional[threading.Thread] = None

        self.state: str = "idle"
        self.error: str = ""
        self.room_id: int = 0
        self.room_title: str = ""
        self.target_uid: str = ""
        self.singing_id: int = 0
        self.song_id: int = 0
        self.singer_status: int = 0
        self.apub_scheme: str = ""
        self.media_mode: str = "none"
        self.started_at: float = 0.0
        self.logs: deque[str] = deque(maxlen=80)

    def resolve_and_verify(
        self,
        source_account: Dict[str, Any],
        flavor_key: str = "org",
        room_query: str = "",
        target_uid: str = "",
        target_sid: str = "",
        room_password: str = "",
        keep_gateway: bool = False,
    ) -> Dict[str, Any]:
        """Resolve target UID + KTV room and query current singer metadata via Gateway 0x02000114."""
        room_meta = self.live_client.resolve_ktv_room(source_account, flavor_key, room_query)
        resolved_room_id = int(room_meta["room_id"])
        addrs = list(room_meta.get("addr_list") or []) or ["sg-front.starmakerstudios.com:20000"]

        resolved_target = str(target_uid or "").strip()
        if not resolved_target and str(target_sid or "").strip():
            resolved_target = self.live_client.resolve_sid(str(target_sid).strip())

        gw = self.gateway_factory()
        from .flavors import get_flavor
        spec = get_flavor(flavor_key)
        try:
            gw.connect(
                account=source_account,
                target_id=resolved_room_id,
                room_addr=addrs[0],
                app_name=spec.flavor,
                ver_name=spec.gateway_version_name,
                app_ver=spec.gateway_version_code,
                country=spec.country,
                stream_type="zorro",
                room_type=ROOM_TYPE_KTV,
                password=room_password or "",
            )
            singer = gw.get_ktv_stream_info(resolved_room_id)
            queue_info = gw.get_ktv_queue()
            q_singer = queue_info.get("singer") or {}
            if not singer.get("apub") and q_singer.get("apub"):
                singer = dict(singer)
                singer["apub"] = q_singer["apub"]
                singer["aply"] = q_singer.get("aply") or singer.get("aply", "")
                singer["stream_keys"] = q_singer.get("stream_keys") or singer.get("stream_keys", [])
        except Exception:
            gw.disconnect()
            raise

        current_uid = str(singer.get("uid") or "")
        target_matches = (not resolved_target) or (current_uid == resolved_target)
        status_code = int(singer.get("status") or 0)
        apub = str(singer.get("apub") or "")
        aply = str(singer.get("aply") or "")

        result = {
            "room_id": resolved_room_id,
            "room_title": str(room_meta.get("title") or f"KTV Room {resolved_room_id}"),
            "target_uid": resolved_target,
            "current_singer_uid": current_uid,
            "target_matches": target_matches,
            "singer_status": status_code,
            "status_label": KTV_STATUS_LABELS.get(status_code, str(status_code)),
            "song_id": int(singer.get("song_id") or 0),
            "singing_id": int(singer.get("singing_id") or 0),
            "duration_sec": int(singer.get("duration_sec") or 0),
            "current_time_sec": int(singer.get("current_time_sec") or 0),
            "stream_type": int(singer.get("stream_type") or 0),
            "has_apub": bool(apub),
            "apub_scheme": _url_scheme(apub),
            "has_aply": bool(aply),
            "aply_scheme": _url_scheme(aply),
            "stream_keys": list(singer.get("stream_keys") or []),
            "singer_tags": list(singer.get("singer_tags") or []),
            "response_tags": list(singer.get("response_tags") or []),
            "queue_count": int(queue_info.get("queue_count") or 0),
            "addrs": addrs,
            "_apub_raw": apub,
            "_gateway": gw if keep_gateway else None,
        }
        if not keep_gateway:
            gw.disconnect()
            result.pop("_apub_raw", None)
        return result

    def start(
        self,
        source_account: Dict[str, Any],
        flavor_key: str = "org",
        room_query: str = "",
        target_uid: str = "",
        target_sid: str = "",
        room_password: str = "",
        media_mode: str = "audio_file",
        audio_path: str = "",
        custom_push_url: str = "",
    ) -> Dict[str, Any]:
        """Connect to Target KTV room and push audio into B's active singing turn."""
        with self._lock:
            if self.state == "routing":
                self.stop(reason="Restarting KTV route")

        verified = self.resolve_and_verify(
            source_account=source_account,
            flavor_key=flavor_key,
            room_query=room_query,
            target_uid=target_uid,
            target_sid=target_sid,
            room_password=room_password,
            keep_gateway=True,
        )
        gw = verified.pop("_gateway", None)
        apub = verified.pop("_apub_raw", "")
        try:
            if verified["target_uid"] and not verified["target_matches"]:
                raise ValueError(
                    f"Target UID {verified['target_uid']} is not the active singer (current: {verified['current_singer_uid'] or 'none'})."
                )
            if verified["singer_status"] != 1 or verified["singing_id"] <= 0:
                raise ValueError(f"Target KTV turn is not actively SINGING (status={verified['status_label']}).")

            clean_custom = str(custom_push_url or "").strip()
            push_url = clean_custom or apub
            scheme = _url_scheme(push_url)
            if not push_url or not push_url.startswith(("rtmp://", "rtmps://")):
                diag = (
                    f"stream_type={verified.get('stream_type', 0)}, "
                    f"aply_scheme={verified.get('aply_scheme') or 'none'}, "
                    f"rtags={verified.get('response_tags')}, "
                    f"stags={verified.get('singer_tags')}, "
                    f"keys={verified.get('stream_keys')}"
                )
                raise ValueError(
                    f"KTV publisher returned scheme '{scheme or 'empty'}' ({diag}), which requires StarMaker native Kax (libstari) transport or missing KAX stream metadata."
                )

            cmd = build_ktv_audio_ffmpeg_command(
                push_url=push_url,
                audio_path=audio_path,
                media_mode=media_mode,
            )
            proc = self.popen_factory(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except Exception:
            if gw is not None:
                try:
                    gw.disconnect()
                except Exception:
                    pass
            raise

        with self._lock:
            self.logs.clear()
            self.logs.append(f"KTV turn verified: singing_id={verified['singing_id']}, scheme={scheme}")
            self._gateway = gw
            self._ffmpeg_proc = proc
            self.state = "routing"
            self.error = ""
            self.room_id = verified["room_id"]
            self.room_title = verified["room_title"]
            self.target_uid = verified["target_uid"] or verified["current_singer_uid"]
            self.singing_id = verified["singing_id"]
            self.song_id = verified["song_id"]
            self.singer_status = verified["singer_status"]
            self.apub_scheme = scheme
            self.media_mode = media_mode
            self.started_at = time.time()
            self._stop_event.clear()

        self._ffmpeg_log_thread = threading.Thread(
            target=self._drain_ffmpeg, args=(proc,), name="ktv-ffmpeg-logs", daemon=True
        )
        self._ffmpeg_log_thread.start()

        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            args=(verified["room_id"], verified["singing_id"]),
            name="ktv-turn-monitor",
            daemon=True,
        )
        self._monitor_thread.start()
        return self.status()

    def _drain_ffmpeg(self, proc: Any) -> None:
        stream = getattr(proc, "stderr", None) or getattr(proc, "stdout", None)
        if not stream:
            return
        try:
            for line in stream:
                clean = str(line).strip()
                if clean:
                    with self._lock:
                        self.logs.append(clean)
        except Exception:
            pass

    def _monitor_loop(self, room_id: int, expected_singing_id: int) -> None:
        while not self._stop_event.wait(self.poll_interval):
            with self._lock:
                gw = self._gateway
                proc = self._ffmpeg_proc
            if proc is not None and proc.poll() is not None:
                with self._lock:
                    self.error = f"FFmpeg exited (code {proc.returncode})"
                break
            if gw is None or gw.state != "joined":
                with self._lock:
                    self.error = "Gateway disconnected"
                break
            try:
                singer = gw.get_ktv_stream_info(room_id)
                if int(singer.get("singing_id") or 0) != expected_singing_id or int(singer.get("status") or 0) != 1:
                    with self._lock:
                        self.error = "KTV singing turn ended"
                    break
            except Exception as exc:
                with self._lock:
                    self.error = f"KTV poll failed: {exc}"
                break
        if not self._stop_event.is_set():
            self.stop(reason=self.error or "KTV turn ended")

    def stop(self, reason: str = "") -> Dict[str, Any]:
        with self._lock:
            self._stop_event.set()
            proc = self._ffmpeg_proc
            gw = self._gateway
            self._ffmpeg_proc = None
            self._gateway = None

        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if gw is not None:
            try:
                gw.disconnect()
            except Exception:
                pass

        with self._lock:
            self.state = "idle"
            self.error = reason
            self.singing_id = 0
            self.song_id = 0
            self.singer_status = 0
            self.apub_scheme = ""
            self.media_mode = "none"
            self.started_at = 0.0
            if reason:
                self.logs.append(f"Stopped: {reason}")
        return {"stopped": True, "reason": reason, "status": self.status()}

    def status(self) -> Dict[str, Any]:
        with self._lock:
            uptime = int(time.time() - self.started_at) if self.state == "routing" and self.started_at > 0 else 0
            running = self._ffmpeg_proc is not None and self._ffmpeg_proc.poll() is None
            return {
                "state": self.state,
                "error": self.error,
                "room_id": self.room_id,
                "room_title": self.room_title,
                "target_uid": self.target_uid,
                "singing_id": self.singing_id,
                "song_id": self.song_id,
                "singer_status": self.singer_status,
                "apub_scheme": self.apub_scheme,
                "media_mode": self.media_mode,
                "uptime_sec": uptime,
                "ffmpeg_running": running,
                "logs": list(self.logs),
            }
