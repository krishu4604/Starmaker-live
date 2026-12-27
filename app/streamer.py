"""Active Go Live session manager: keepalive loop, FFmpeg RTMP publisher, and gateway chat."""
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from typing import Any, Callable, Dict, List, Optional

from .flavors import get_flavor
from .gateway import LiveGatewayClient
from .live_client import LiveApiError, LiveClient


ALLOWED_MEDIA_MODES = ("none", "test_card", "media_file", "image_audio", "stream_url")
STARMAKER_ME_BUCKET = "FQyhqmtIQysJi3g4thRWcG"


def derive_me_peer_url(push_url: str, bucket: str = STARMAKER_ME_BUCKET) -> str:
    """Derive StarMaker's Kax playback URI (me://...) from a Suaraku RTMP push_url."""
    clean = str(push_url or "").strip()
    if "/rtmp/" not in clean:
        return ""
    stream_key = clean.split("/rtmp/", 1)[1].split("?", 1)[0].strip("/")
    if not stream_key:
        return ""
    return f"me://stream.starmakerstudios.com/{bucket}/{stream_key}"


def _probe_has_audio(source_path: str) -> bool:
    """Return True if ffprobe detects an audio stream (or if ffprobe is unavailable)."""
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return True
    try:
        proc = subprocess.run(
            [
                ffprobe_bin,
                "-v",
                "error",
                "-select_streams",
                "a",
                "-show_entries",
                "stream=index",
                "-of",
                "csv=p=0",
                source_path,
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return bool(proc.stdout.strip())
    except Exception:
        return True


def build_ffmpeg_command(
    push_url: str,
    media_mode: str = "test_card",
    source_path: str = "",
    audio_path: str = "",
    width: int = 544,
    height: int = 960,
    fps: int = 24,
    video_kbps: int = 900,
    audio_kbps: int = 64,
    ffmpeg_bin: Optional[str] = None,
    has_audio: Optional[bool] = None,
) -> List[str]:
    """Build an FFmpeg FLV/RTMP publish command for the requested media source."""
    if not push_url or not push_url.startswith("rtmp://"):
        raise ValueError("Valid rtmp:// push_url is required to publish media.")
    mode = (media_mode or "none").strip().lower()
    if mode not in ALLOWED_MEDIA_MODES or mode == "none":
        raise ValueError(f"Invalid FFmpeg media mode: {media_mode}")

    exe = ffmpeg_bin or shutil.which("ffmpeg") or "ffmpeg"
    cmd: List[str] = [exe, "-hide_banner", "-loglevel", "info", "-y", "-re"]
    extra_map: List[str] = []

    if mode == "test_card":
        cmd.extend(
            [
                "-f",
                "lavfi",
                "-i",
                f"testsrc2=size={int(width)}x{int(height)}:rate={int(fps)}",
                "-f",
                "lavfi",
                "-i",
                "anullsrc=r=44100:cl=stereo",
            ]
        )
    elif mode == "media_file":
        clean_src = str(source_path or "").strip()
        if not clean_src or not os.path.isfile(clean_src):
            raise ValueError(f"Media file does not exist: {clean_src}")
        cmd.extend(["-stream_loop", "-1", "-i", clean_src])
        detected_audio = _probe_has_audio(clean_src) if has_audio is None else bool(has_audio)
        if not detected_audio:
            cmd.extend(["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"])
            extra_map = ["-map", "0:v:0", "-map", "1:a:0"]
    elif mode == "image_audio":
        clean_img = str(source_path or "").strip()
        if not clean_img or not os.path.isfile(clean_img):
            raise ValueError(f"Image file does not exist: {clean_img}")
        cmd.extend(["-loop", "1", "-r", str(int(fps)), "-i", clean_img])
        clean_aud = str(audio_path or "").strip()
        if clean_aud:
            if not os.path.isfile(clean_aud):
                raise ValueError(f"Audio file does not exist: {clean_aud}")
            cmd.extend(["-stream_loop", "-1", "-i", clean_aud])
        else:
            cmd.extend(["-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo"])
    elif mode == "stream_url":
        clean_url = str(source_path or "").strip()
        if not clean_url:
            raise ValueError("Source stream URL is required.")
        cmd.extend(["-i", clean_url])

    vf = f"scale={int(width)}:{int(height)}:force_original_aspect_ratio=decrease,pad={int(width)}:{int(height)}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
    cmd.extend(extra_map)
    cmd.extend(
        [
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-profile:v",
            "baseline",
            "-level",
            "3.1",
            "-bf",
            "0",
            "-preset",
            "veryfast",
            "-tune",
            "zerolatency",
            "-g",
            str(int(fps) * 2),
            "-b:v",
            f"{int(video_kbps)}k",
            "-maxrate",
            f"{int(video_kbps)}k",
            "-bufsize",
            f"{int(video_kbps) * 2}k",
            "-c:a",
            "aac",
            "-ar",
            "44100",
            "-b:a",
            f"{int(audio_kbps)}k",
            "-f",
            "flv",
            push_url,
        ]
    )
    return cmd


def fetch_suaraku_peer_info(live_client: LiveClient, account: Dict[str, Any], live_id: int) -> str:
    """Query StarMaker's live status under suaraku to read the server-assigned me:// bucket URL."""
    uid = str(account["uid"])
    for attempt in range(4):
        if attempt > 0:
            time.sleep(0.35)
        try:
            status = live_client.get_live_status(account=account, flavor_key="suaraku", user_id=uid)
        except Exception:
            continue
        for entry in status.get("stream_info") or []:
            raw_info = entry.get("info")
            if not raw_info:
                continue
            try:
                parsed = json.loads(raw_info) if isinstance(raw_info, str) else raw_info
            except Exception:
                continue
            if isinstance(parsed, dict):
                peer = str(parsed.get("creatorPeerInfo") or "").strip()
                entry_live_id = parsed.get("livId") or status.get("live_id")
                if peer and (not entry_live_id or int(entry_live_id) == int(live_id)):
                    return peer
    return ""


class FfmpegProcessController:
    """Shared lifecycle wrapper for an FFmpeg RTMP push subprocess and stderr tailer."""

    def __init__(
        self,
        popen_factory: Callable[..., Any] = subprocess.Popen,
        max_logs: int = 120,
        lock: Optional[threading.RLock] = None,
    ) -> None:
        self.popen_factory = popen_factory
        self._lock = lock if lock is not None else threading.RLock()
        self.proc: Optional[Any] = None
        self.log_thread: Optional[threading.Thread] = None
        self.logs: deque = deque(maxlen=max_logs)
        self.running: bool = False
        self.exit_code: Optional[int] = None

    def clear_logs(self) -> None:
        with self._lock:
            self.logs.clear()
            self.exit_code = None

    def start(
        self,
        push_url: str,
        media_mode: str,
        source_path: str,
        audio_path: str,
        width: int = 544,
        height: int = 960,
    ) -> None:
        if not shutil.which("ffmpeg"):
            raise ValueError("ffmpeg executable was not found in PATH.")
        cmd = build_ffmpeg_command(
            push_url=push_url,
            media_mode=media_mode,
            source_path=source_path,
            audio_path=audio_path,
            width=width,
            height=height,
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = self.popen_factory(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
        )
        with self._lock:
            self.proc = proc
            self.running = True
            self.logs.append(f"Started FFmpeg ({media_mode}) -> RTMP ingest.")

        def _tail_logs() -> None:
            try:
                if proc.stderr is not None:
                    for raw_line in proc.stderr:
                        line = re.sub(r"(rtmps?://[^\s'\"?]+)\?[^\s'\"]+", r"\1?[redacted]", raw_line.strip())
                        if line:
                            self.logs.append(line)
            finally:
                rc = proc.poll()
                if rc is None:
                    rc = proc.wait()
                with self._lock:
                    self.exit_code = rc
                    if self.proc is proc:
                        self.running = False
                        self.logs.append(f"FFmpeg exited with code {rc}.")

        self.log_thread = threading.Thread(target=_tail_logs, name="golive-ffmpeg-log", daemon=True)
        self.log_thread.start()

    def stop(self) -> None:
        with self._lock:
            proc = self.proc
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
        except Exception:
            pass
        finally:
            with self._lock:
                self.running = False
                self.proc = None


class BroadcastManager:
    """Coordinates live prepare, start, keepalive heartbeats, FFmpeg RTMP push, gateway chat, and stop."""

    def __init__(
        self,
        live_client: LiveClient,
        keepalive_interval: float = 20.0,
        popen_factory: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        self.live_client = live_client
        self.keepalive_interval = keepalive_interval
        self.popen_factory = popen_factory
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._keepalive_thread: Optional[threading.Thread] = None
        self._ffmpeg = FfmpegProcessController(popen_factory=popen_factory, lock=self._lock)
        self._ffmpeg_logs = self._ffmpeg.logs
        self._gateway = LiveGatewayClient()

        self.state: str = "idle"  # idle | prepared | live | error
        self.error: str = ""
        self.account: Optional[Dict[str, Any]] = None
        self.flavor_key: str = ""
        self.prepared: Optional[Dict[str, Any]] = None
        self.live_id: int = 0
        self.room_id: int = 0
        self.title: str = ""
        self.category_id: int = 1
        self.started_at: float = 0.0
        self.keepalive_count: int = 0
        self.last_keepalive_at: float = 0.0
        self.media_mode: str = "none"

    @property
    def ffmpeg_running(self) -> bool:
        return self._ffmpeg.running

    @ffmpeg_running.setter
    def ffmpeg_running(self, value: bool) -> None:
        self._ffmpeg.running = bool(value)

    @property
    def ffmpeg_exit_code(self) -> Optional[int]:
        return self._ffmpeg.exit_code

    @ffmpeg_exit_code.setter
    def ffmpeg_exit_code(self, value: Optional[int]) -> None:
        self._ffmpeg.exit_code = value

    def _fetch_suaraku_peer_info(self, account: Dict[str, Any], live_id: int) -> str:
        return fetch_suaraku_peer_info(self.live_client, account, live_id)

    def prepare(
        self,
        account: Dict[str, Any],
        flavor_key: str,
        live_name: str = "",
        support_protocal: str = "",
        use_kax_relay: bool = False,
    ) -> Dict[str, Any]:
        """Prepare a live broadcast and cache the prepared session."""
        with self._lock:
            if self.state == "live":
                raise ValueError("A broadcast is already live. Stop it before preparing a new stream.")
            spec = get_flavor(flavor_key)
            if use_kax_relay and spec.key != "suaraku":
                # Allocate ONLY via suaraku: calling a second prepare_live on org/lite creates a new
                # live_id on the server and invalidates suaraku's RTMP push_url.
                pre = dict(
                    self.live_client.prepare_live(
                        account=account,
                        flavor_key="suaraku",
                        live_name=live_name,
                        support_protocal=support_protocal,
                    )
                )
                pre["flavor_key"] = spec.key
                pre["flavor_label"] = spec.label
                push_url = str(pre.get("push_url") or "")
                pre["kax_relay"] = push_url.startswith("rtmp://")
                if push_url.startswith("rtmp://"):
                    pre["stream_type"] = "kax"
                    pre["creator_peer_info"] = derive_me_peer_url(push_url)
            else:
                pre = self.live_client.prepare_live(
                    account=account,
                    flavor_key=flavor_key,
                    live_name=live_name,
                    support_protocal=support_protocal,
                )
                if str(pre.get("push_url") or "").startswith("rtmp://") and spec.key == "suaraku":
                    pre = dict(pre)
                    pre.setdefault("creator_peer_info", derive_me_peer_url(str(pre["push_url"])))
                    pre["kax_relay"] = False
            self.account = dict(account)
            self.flavor_key = pre["flavor_key"]
            self.prepared = pre
            self.live_id = int(pre["live_id"])
            self.room_id = int(pre["room_id"])
            self.title = live_name or pre.get("user_live_name") or f"{account.get('nickname', 'Live')} Stream"
            self.category_id = int(pre.get("user_live_category") or 1)
            self.state = "prepared"
            self.error = ""
            return pre

    def start(
        self,
        account: Dict[str, Any],
        flavor_key: str,
        title: str = "",
        category_id: Optional[int] = None,
        city: str = "",
        lat: float = 0.0,
        lon: float = 0.0,
        ip: str = "49.36.1.1",
        is_inform_fans: bool = False,
        channel_type: int = 0,
        bg_mix_mode: int = 0,
        media_mode: str = "none",
        source_path: str = "",
        audio_path: str = "",
        connect_gateway: bool = False,
        live_id: Optional[int] = None,
        kax_play_url: str = "",
        custom_push_url: str = "",
    ) -> Dict[str, Any]:
        """Start the live broadcast, begin keepalive heartbeats, and optionally launch FFmpeg & gateway."""
        with self._lock:
            if self.state == "live":
                raise ValueError("A broadcast is already live. Stop it first.")

            norm_flavor = get_flavor(flavor_key).key
            chosen_mode = (media_mode or "none").strip().lower()
            clean_kax_url = (kax_play_url or "").strip()
            clean_custom_push = (custom_push_url or "").strip()
            need_suaraku_relay = (
                norm_flavor != "suaraku"
                and not clean_custom_push
                and (chosen_mode != "none" or bool(clean_kax_url))
            )

            # Reuse matching prepared session (if it satisfies relay needs) or prepare automatically.
            if (
                self.prepared
                and self.account
                and str(self.account["uid"]) == str(account["uid"])
                and self.flavor_key == norm_flavor
                and (live_id is None or int(live_id) == int(self.prepared["live_id"]))
                and (
                    not need_suaraku_relay
                    or str(self.prepared.get("push_url") or "").startswith("rtmp://")
                )
            ):
                pre = self.prepared
            else:
                pre = self.prepare(
                    account=account,
                    flavor_key=flavor_key,
                    live_name=title,
                    use_kax_relay=need_suaraku_relay,
                )

            used_live_id = int(live_id or pre["live_id"])
            used_room_id = int(pre["room_id"])
            used_title = (title or "").strip() or pre.get("user_live_name") or "Live Stream"
            used_cat = int(category_id or pre.get("user_live_category") or 1)

            ms = pre.get("ms_config") or {}
            solo = ms.get("solo") if isinstance(ms.get("solo"), dict) else {}
            out_w = int(solo.get("vidSdWidth") or 544)
            out_h = int(solo.get("vidSdHeight") or 960)
            if out_w > out_h and out_w >= 640 and out_h <= 400:
                # Some legacy configs swap portrait width/height; normalize to portrait 544x960 for modern mode.
                out_w, out_h = 544, 960

            self.media_mode = chosen_mode
            self._ffmpeg_logs.clear()
            self.ffmpeg_exit_code = None

            push_url = clean_custom_push or str(pre.get("push_url") or "")
            stream_type = str(pre.get("stream_type") or "zego")
            has_rtmp = push_url.startswith("rtmp://")
            is_native_suaraku = self.flavor_key == "suaraku"

            active_peer_info = ""
            if not is_native_suaraku:
                active_peer_info = clean_kax_url or str(pre.get("creator_peer_info") or "")
                if not active_peer_info and has_rtmp:
                    active_peer_info = derive_me_peer_url(push_url)

            is_kax_relay = (not is_native_suaraku) and bool(active_peer_info)
            if is_kax_relay or clean_custom_push:
                pre = dict(pre)
                pre["push_url"] = push_url
                pre["has_rtmp_push"] = has_rtmp
                if is_kax_relay:
                    pre["stream_type"] = "kax"
                    pre["creator_peer_info"] = active_peer_info
                    pre["kax_relay"] = not bool(clean_custom_push)
                self.prepared = pre

            # Start RTMP push first when available so keyframes hit ingest before viewers join.
            if chosen_mode != "none":
                if not has_rtmp:
                    self._ffmpeg_logs.append(
                        f"Skipping FFmpeg media push: flavor '{self.flavor_key}' uses RTC SDK tokens without RTMP push_url."
                    )
                else:
                    self._start_ffmpeg_locked(
                        push_url=push_url,
                        media_mode=chosen_mode,
                        source_path=source_path,
                        audio_path=audio_path,
                    )
                    time.sleep(0.6)

            try:
                # For native Suaraku, never overwrite the backend-populated creatorPeerInfo.
                # For Org/Lite auto Kax relay, bootstrap the live session via suaraku start_live first
                # so StarMaker allocates & activates the per-ingest me:// bucket on the CDN, read that
                # exact creatorPeerInfo, then hand off the same live_id to the target flavor.
                if is_kax_relay:
                    if not clean_kax_url and not clean_custom_push and bool(pre.get("kax_relay")):
                        self.live_client.start_live(
                            account=account,
                            flavor_key="suaraku",
                            live_id=used_live_id,
                            name=used_title,
                            category_id=used_cat,
                            city=city,
                            lat=lat,
                            lon=lon,
                            ip=ip,
                            output_width=out_w,
                            output_height=out_h,
                            is_inform_fans=False,
                            channel_type=0,
                            bg_mix_mode=0,
                        )
                        server_peer = self._fetch_suaraku_peer_info(account, used_live_id)
                        if server_peer:
                            active_peer_info = server_peer
                            pre = dict(pre)
                            pre["creator_peer_info"] = active_peer_info
                            self.prepared = pre

                    info_payload = json.dumps(
                        {
                            "roomId": used_room_id,
                            "livId": used_live_id,
                            "groupId": "",
                            "creatorPeerInfo": active_peer_info,
                        },
                        separators=(",", ":"),
                    )
                    self.live_client.submit_stream_info(
                        account=account,
                        flavor_key=flavor_key,
                        live_id=used_live_id,
                        stream_type="kax",
                        info=info_payload,
                        is_notice=0,
                        rtc_type=str(pre.get("rtc_type") or ""),
                    )
                elif not is_native_suaraku:
                    rtc_info = json.dumps({"livId": used_live_id, "creatorPeerInfo": ""}, separators=(",", ":"))
                    self.live_client.submit_stream_info(
                        account=account,
                        flavor_key=flavor_key,
                        live_id=used_live_id,
                        stream_type=stream_type,
                        info=rtc_info,
                        is_notice=0,
                        rtc_type=str(pre.get("rtc_type") or ""),
                    )

                self.live_client.start_live(
                    account=account,
                    flavor_key=flavor_key,
                    live_id=used_live_id,
                    name=used_title,
                    category_id=used_cat,
                    city=city,
                    lat=lat,
                    lon=lon,
                    ip=ip,
                    output_width=out_w,
                    output_height=out_h,
                    is_inform_fans=is_inform_fans,
                    channel_type=channel_type,
                    bg_mix_mode=bg_mix_mode,
                )

                if is_kax_relay:
                    info_payload = json.dumps(
                        {
                            "roomId": used_room_id,
                            "livId": used_live_id,
                            "groupId": "",
                            "creatorPeerInfo": active_peer_info,
                        },
                        separators=(",", ":"),
                    )
                    self.live_client.submit_stream_info(
                        account=account,
                        flavor_key=flavor_key,
                        live_id=used_live_id,
                        stream_type="kax",
                        info=info_payload,
                        is_notice=1,
                        rtc_type=str(pre.get("rtc_type") or ""),
                    )
                elif not is_native_suaraku:
                    rtc_info = json.dumps({"livId": used_live_id, "creatorPeerInfo": ""}, separators=(",", ":"))
                    self.live_client.submit_stream_info(
                        account=account,
                        flavor_key=flavor_key,
                        live_id=used_live_id,
                        stream_type=stream_type,
                        info=rtc_info,
                        is_notice=1,
                        rtc_type=str(pre.get("rtc_type") or ""),
                    )
            except Exception:
                self._stop_ffmpeg()
                raise

            self.account = dict(account)
            self.flavor_key = get_flavor(flavor_key).key
            self.prepared = pre
            self.live_id = used_live_id
            self.room_id = int(pre["room_id"])
            self.title = used_title
            self.category_id = used_cat
            self.started_at = time.time()
            self.keepalive_count = 0
            self.last_keepalive_at = 0.0
            self.state = "live"
            self.error = ""

            self._stop_event.clear()
            self._keepalive_thread = threading.Thread(
                target=self._keepalive_loop,
                args=(dict(account), self.flavor_key, used_live_id),
                name="golive-keepalive",
                daemon=True,
            )
            self._keepalive_thread.start()

            if connect_gateway and self.live_id > 0:
                spec = get_flavor(self.flavor_key)
                try:
                    self._gateway.connect(
                        account=account,
                        target_id=self.live_id,
                        room_addr=pre.get("room_addr") or "sg-front.starmakerstudios.com:20000",
                        app_name=spec.flavor,
                        ver_name=spec.gateway_version_name,
                        app_ver=spec.gateway_version_code,
                        country=spec.country,
                        stream_type=stream_type,
                        room_type=1,
                    )
                except Exception as exc:
                    self._gateway.error = str(exc)

            return self.status()

    def _start_ffmpeg_locked(
        self,
        push_url: str,
        media_mode: str,
        source_path: str,
        audio_path: str,
    ) -> None:
        self._ffmpeg.start(
            push_url=push_url,
            media_mode=media_mode,
            source_path=source_path,
            audio_path=audio_path,
        )

    def _stop_ffmpeg(self) -> None:
        self._ffmpeg.stop()

    def _keepalive_loop(self, account: Dict[str, Any], flavor_key: str, live_id: int) -> None:
        while not self._stop_event.wait(self.keepalive_interval):
            try:
                self.live_client.keep_alive(account=account, flavor_key=flavor_key, live_id=live_id)
                with self._lock:
                    if self.live_id == live_id and self.state == "live":
                        self.keepalive_count += 1
                        self.last_keepalive_at = time.time()
            except LiveApiError as exc:
                with self._lock:
                    if self.live_id == live_id:
                        self.error = f"Keepalive error: {exc}"
            except Exception as exc:
                with self._lock:
                    if self.live_id == live_id:
                        self.error = f"Keepalive failed: {exc}"

    def ping_alive(self) -> Dict[str, Any]:
        """Manually send a live/live/alive ping for the active broadcast."""
        with self._lock:
            if self.state != "live" or not self.account or not self.live_id:
                raise ValueError("No active live broadcast.")
            account = dict(self.account)
            flavor_key = self.flavor_key
            live_id = self.live_id
        res = self.live_client.keep_alive(account=account, flavor_key=flavor_key, live_id=live_id)
        with self._lock:
            self.keepalive_count += 1
            self.last_keepalive_at = time.time()
        return {"ok": True, "keepalive_count": self.keepalive_count, "response": res}

    def send_chat(self, text: str) -> Dict[str, Any]:
        """Send a live chat message through the connected room gateway."""
        return self._gateway.send_chat(text)

    def stop(self, is_send_msg: bool = False) -> Dict[str, Any]:
        """Stop FFmpeg, disconnect gateway, halt keepalive loop, and call live/live/stop."""
        with self._lock:
            self._stop_event.set()
            account = dict(self.account) if self.account else None
            flavor_key = self.flavor_key
            live_id = self.live_id
            was_live = self.state == "live" and account is not None and live_id > 0

        self._stop_ffmpeg()
        self._gateway.disconnect()

        if self._keepalive_thread and self._keepalive_thread.is_alive():
            self._keepalive_thread.join(timeout=2)

        stop_response: Dict[str, Any] = {}
        stop_error = ""
        if was_live and account is not None:
            try:
                stop_response = self.live_client.stop_live(
                    account=account,
                    flavor_key=flavor_key,
                    live_id=live_id,
                    is_send_msg=is_send_msg,
                )
            except Exception as exc:
                stop_error = str(exc)

        with self._lock:
            self.state = "idle"
            self.error = stop_error
            self.live_id = 0
            self.started_at = 0.0
            self.media_mode = "none"
            self.ffmpeg_running = False
            self.prepared = None

        return {
            "stopped": True,
            "error": stop_error,
            "response": stop_response,
            "status": self.status(),
        }

    def status(self) -> Dict[str, Any]:
        """Return safe current status snapshot for the UI."""
        with self._lock:
            pre = self.prepared or {}
            uptime = int(time.time() - self.started_at) if self.state == "live" and self.started_at > 0 else 0
            return {
                "state": self.state,
                "error": self.error,
                "flavor_key": self.flavor_key,
                "uid": str(self.account["uid"]) if self.account else "",
                "nickname": (self.account or {}).get("nickname", ""),
                "live_id": self.live_id,
                "room_id": self.room_id,
                "title": self.title,
                "category_id": self.category_id,
                "uptime_sec": uptime,
                "keepalive_count": self.keepalive_count,
                "last_keepalive_at": self.last_keepalive_at,
                "stream_type": pre.get("stream_type", ""),
                "has_rtmp_push": bool(pre.get("has_rtmp_push")),
                "kax_relay": bool(pre.get("kax_relay")),
                "push_url": pre.get("push_url", ""),
                "creator_peer_info": pre.get("creator_peer_info", ""),
                "room_addr": pre.get("room_addr", ""),
                "media_mode": self.media_mode,
                "ffmpeg_available": bool(shutil.which("ffmpeg")),
                "ffmpeg_running": self.ffmpeg_running,
                "ffmpeg_exit_code": self.ffmpeg_exit_code,
                "ffmpeg_logs": list(self._ffmpeg_logs),
                "gateway": self._gateway.status(),
            }
