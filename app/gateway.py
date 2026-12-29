"""Lightweight StarMaker TCP gateway codec & room monitor for live chat/viewers."""
import asyncio
import contextlib
import hashlib
import struct
import threading
import time
import zlib
from collections import deque
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple


MAGIC = 0x57A73A13
MAX_FRAME = 4 * 1024 * 1024
LOGIN, GATEWAY_PING = 0x01000102, 0x01000101
JOIN, LEAVE, HEARTBEAT, CHAT = 0x02000101, 0x02000102, 0x02000103, 0x02000109
KTV_JOIN_QUEUE = 0x02000104
KTV_GET_QUEUE = 0x02000105
KTV_QUIT_QUEUE = 0x02000106
KTV_UPDATE_SINGER = 0x02000107
KTV_GET_STREAM_INFO = 0x02000114
MSG_TYPE_CHAT = 0
MSG_TYPE_COMMON = 4
LIVE_COMMON_STREAM_INFO_CHANGE = 15


def varint(value: int) -> bytes:
    if not 0 <= value < (1 << 64):
        raise ValueError("unsigned 64-bit value required")
    out = bytearray()
    while value >= 128:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def integer(number: int, value: int) -> bytes:
    return varint(number << 3) + varint(value)


def blob(number: int, value: Any) -> bytes:
    raw = value.encode("utf-8") if isinstance(value, str) else value
    return varint((number << 3) | 2) + varint(len(raw)) + raw


def read_varint(data: bytes, pos: int) -> Tuple[int, int]:
    val = 0
    for idx in range(10):
        if pos >= len(data):
            raise ValueError("truncated varint")
        b = data[pos]
        pos += 1
        if idx == 9 and b > 1:
            raise ValueError("varint overflow")
        val |= (b & 127) << (idx * 7)
        if not b & 128:
            return val, pos
    raise ValueError("varint overflow")


def fields(data: bytes) -> Dict[int, List[Any]]:
    out: Dict[int, List[Any]] = {}
    pos = 0
    while pos < len(data):
        tag, pos = read_varint(data, pos)
        num, wire = tag >> 3, tag & 7
        if not num:
            raise ValueError("invalid protobuf field")
        if wire == 0:
            val, pos = read_varint(data, pos)
        elif wire == 2:
            length, pos = read_varint(data, pos)
            if length > len(data) - pos:
                raise ValueError("truncated protobuf field")
            val, pos = data[pos : pos + length], pos + length
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
            if size > len(data) - pos:
                raise ValueError("truncated fixed-width field")
            val, pos = data[pos : pos + size], pos + size
        else:
            raise ValueError("unsupported protobuf wire type")
        out.setdefault(num, []).append(val)
    return out


def first(values: Dict[int, List[Any]], number: int, default: Any = None) -> Any:
    return values.get(number, [default])[0]


@dataclass(frozen=True)
class Frame:
    kind: int
    uid: int
    opcode: int
    sequence: Optional[int]
    status: int
    payload: bytes


def encode_frame(uid: int, opcode: int, payload: bytes, sequence: int = 0, kind: int = 1, status: int = 0) -> bytes:
    if kind not in (1, 2, 3):
        raise ValueError("invalid packet type")
    envelope = struct.pack(">III", 0, 0, len(payload)) + payload
    body = struct.pack(">QI", uid, opcode)
    if kind != 3:
        body += struct.pack(">I", sequence)
    if kind == 2:
        body += struct.pack(">I", status)
    body += struct.pack(">I", len(envelope)) + envelope
    checksum = struct.pack(">I", zlib.adler32(body) & 0xFFFFFFFF)
    if len(body) + 16 > MAX_FRAME:
        raise ValueError("frame too large")
    return struct.pack(">III", MAGIC, kind, len(body) + 4) + body + checksum


def decode_frame(data: bytes) -> Frame:
    if len(data) < 12:
        raise ValueError("truncated header")
    magic, kind, length = struct.unpack_from(">III", data)
    if magic != MAGIC or kind not in (1, 2, 3):
        raise ValueError("invalid gateway header")
    start = {1: 32, 2: 36, 3: 28}[kind]
    if length + 12 != len(data) or not start + 16 <= len(data) <= MAX_FRAME:
        raise ValueError("invalid gateway length")
    if zlib.adler32(data[12:-4]) & 0xFFFFFFFF != struct.unpack_from(">I", data, len(data) - 4)[0]:
        raise ValueError("gateway checksum mismatch")
    extent = struct.unpack_from(">I", data, start - 4)[0]
    reserved, compression, payload_size = struct.unpack_from(">III", data, start)
    payload = data[start + 12 : -4]
    if extent != len(data) - start - 4 or payload_size != len(payload) or reserved != 0:
        raise ValueError("invalid gateway envelope")
    if compression == 1:
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
        payload = inflater.decompress(payload, MAX_FRAME + 1)
        if len(payload) > MAX_FRAME or not inflater.eof or inflater.unused_data:
            raise ValueError("invalid or oversized gzip payload")
    elif compression != 0:
        raise ValueError("unsupported gateway compression")
    uid, opcode = struct.unpack_from(">QI", data, 12)
    seq = struct.unpack_from(">I", data, 24)[0] if kind != 3 else None
    status = struct.unpack_from(">I", data, 28)[0] if kind == 2 else 0
    return Frame(kind, uid, opcode, seq, status, payload)


ROOM_TYPE_KTV = 0
ROOM_TYPE_LIVE = 1


def room_request(token: bytes, room_type: int = ROOM_TYPE_LIVE) -> bytes:
    if not token:
        raise ValueError("room token is missing")
    base_req = integer(1, int(room_type)) if int(room_type) != 0 else b""
    return blob(1, base_req) + blob(2, token)


def chat_request(token: bytes, text: str, nickname: str, room_type: int = ROOM_TYPE_LIVE) -> bytes:
    message = blob(2, blob(1, text))
    return room_request(token, room_type=room_type) + blob(4, message) + blob(5, nickname)


def stream_info_change_request(token: bytes, wrap_json: str, nickname: str, room_type: int = ROOM_TYPE_LIVE) -> bytes:
    """Build SendRoomMessageRequest with MessageType.COMMON (4) + TinyPacket(type=15 STREAM_INFO_CHANGE_NOTIFY)."""
    tiny = integer(1, LIVE_COMMON_STREAM_INFO_CHANGE) + blob(2, str(wrap_json)) + blob(3, "")
    message = integer(1, MSG_TYPE_COMMON) + blob(2, tiny)
    return room_request(token, room_type=room_type) + blob(4, message) + blob(5, nickname)


def ktv_stream_info_request(room_id: int) -> bytes:
    """Build GetSingerStreamInfoReq (opcode 0x02000114, ignoreRoomToken=true)."""
    return blob(1, b"") + integer(2, int(room_id))


def _collect_nested_strings(data: Any, depth: int = 0, out: Optional[List[str]] = None) -> List[str]:
    if out is None:
        out = []
    if depth > 4 or not isinstance(data, (bytes, bytearray)) or not data:
        return out
    try:
        parsed = fields(bytes(data))
        for vals in parsed.values():
            for v in vals:
                if isinstance(v, (bytes, bytearray)):
                    _collect_nested_strings(v, depth + 1, out)
    except Exception:
        txt = bytes(data).decode("utf-8", errors="ignore").strip()
        if txt and ("{" in txt or "://" in txt):
            out.append(txt)
    if depth == 0:
        # Also include raw UTF-8 strings on leaf bytes even if they partially resemble protobuf
        pass
    return out


def parse_ktv_singer(raw: bytes, fallback_stream_info: Any = b"") -> Dict[str, Any]:
    """Decode KTV Singer protobuf message (uid, song_id, status, singing_id, apub/aply)."""
    import json as _json

    f = fields(raw) if raw else {}
    uid = int(first(f, 1, 0) or 0)
    song_id = int(first(f, 2, 0) or 0)
    duration = int(first(f, 4, 0) or 0)
    current_time = int(first(f, 5, 0) or 0)
    status = int(first(f, 6, 0) or 0)
    singing_id = int(first(f, 7, 0) or 0)
    stream_type = int(first(f, 10, 0) or 0)
    song_start_time = int(first(f, 18, 0) or 0)
    sing_prepare_time = int(first(f, 19, 0) or 0)

    def _to_text(val: Any) -> str:
        if isinstance(val, (bytes, bytearray)):
            return val.decode("utf-8", errors="replace")
        return str(val or "")

    candidates: List[str] = []
    ext_bytes = first(f, 9, b"")
    if isinstance(ext_bytes, (bytes, bytearray)) and ext_bytes:
        try:
            ext_fields = fields(ext_bytes)
            for tag_vals in ext_fields.values():
                for item in tag_vals:
                    txt = _to_text(item).strip()
                    if txt and txt not in candidates:
                        candidates.append(txt)
        except Exception:
            pass
    for nested in _collect_nested_strings(raw):
        if nested not in candidates:
            candidates.append(nested)
    fb_list = fallback_stream_info if isinstance(fallback_stream_info, list) else [fallback_stream_info]
    for fb_raw in fb_list:
        fb = _to_text(fb_raw).strip()
        if fb and fb not in candidates:
            candidates.append(fb)
        if isinstance(fb_raw, (bytes, bytearray)):
            for nested in _collect_nested_strings(fb_raw):
                if nested not in candidates:
                    candidates.append(nested)

    apub = ""
    aply = ""
    stream_keys: List[str] = []
    for raw_json in candidates:
        if raw_json.startswith("{"):
            try:
                parsed = _json.loads(raw_json)
                if isinstance(parsed, dict):
                    for k in parsed.keys():
                        sk = str(k)
                        if sk not in stream_keys:
                            stream_keys.append(sk)
                    cand_pub = str(parsed.get("apub") or parsed.get("pub_url") or parsed.get("push_url") or "").strip()
                    cand_ply = str(parsed.get("aply") or parsed.get("play_url") or "").strip()
                    if cand_pub and not apub:
                        apub = cand_pub
                    if cand_ply and not aply:
                        aply = cand_ply
                    if apub:
                        break
            except Exception:
                pass
        elif "://" in raw_json and not apub:
            if "apub" in raw_json or raw_json.startswith(("rtmp://", "rtmps://", "kax://", "me://")):
                apub = raw_json
    stream_keys.sort()

    return {
        "uid": str(uid) if uid > 0 else "",
        "song_id": song_id,
        "duration_sec": duration,
        "current_time_sec": current_time,
        "status": status,
        "singing_id": singing_id,
        "stream_type": stream_type,
        "song_start_time": song_start_time,
        "sing_prepare_time": sing_prepare_time,
        "apub": apub,
        "aply": aply,
        "has_apub": bool(apub),
        "has_aply": bool(aply),
        "stream_keys": stream_keys,
        "singer_tags": sorted(int(k) for k in f.keys()),
    }


def parse_chat_event(payload: bytes) -> Optional[Dict[str, Any]]:
    command = fields(payload)
    message = fields(first(command, 4, b""))
    if first(message, 1, 0) != 0:
        return None
    content = fields(first(message, 2, b""))
    return {
        "room_id": first(command, 2, 0),
        "uid": str(first(command, 3, 0)),
        "nickname": first(command, 5, b"").decode("utf-8", errors="replace"),
        "text": first(content, 1, b"").decode("utf-8", errors="replace"),
        "message_id": first(content, 4, 0),
    }


def parse_host_port(addr: str) -> Tuple[str, int]:
    clean = (addr or "sg-front.starmakerstudios.com:20000").strip()
    if ":" in clean:
        host, port_str = clean.rsplit(":", 1)
        try:
            return host.strip(), int(port_str.strip())
        except ValueError:
            pass
    return clean, 20000


class LiveGatewayClient:
    """Thread-owned asyncio gateway client for room chat and viewer count."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._stop_gw: Optional[asyncio.Event] = None
        self._pending: Dict[int, asyncio.Future] = {}
        self._seq = 0
        self._token = b""
        self._uid = 0
        self._nickname = ""
        self._room_type = ROOM_TYPE_LIVE
        self.state = "disconnected"
        self.error = ""
        self.online_users = 0
        self.events: deque = deque(maxlen=150)

    def _add_event(self, kind: str, **details: Any) -> None:
        self.events.append({"time": time.time(), "kind": kind, **details})

    def status(self) -> Dict[str, Any]:
        return {
            "state": self.state,
            "error": self.error,
            "online_users": self.online_users,
            "events": list(self.events),
        }

    def connect(
        self,
        account: Dict[str, Any],
        target_id: int,
        room_addr: str,
        app_name: str,
        ver_name: str,
        app_ver: int,
        country: str,
        stream_type: str = "zego",
        room_type: int = ROOM_TYPE_LIVE,
        owner_uid: Optional[int] = None,
        password: str = "",
    ) -> Dict[str, Any]:
        self.disconnect()
        host, port = parse_host_port(room_addr)
        ready = threading.Event()
        result_box: Dict[str, Any] = {}

        def _runner() -> None:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._loop = loop
            try:
                loop.run_until_complete(
                    self._connect_and_run(
                        account,
                        int(target_id),
                        host,
                        port,
                        app_name,
                        ver_name,
                        app_ver,
                        country,
                        stream_type,
                        int(room_type),
                        ready,
                        result_box,
                        owner_uid=int(owner_uid) if owner_uid is not None else None,
                        password=password or "",
                    )
                )
            finally:
                with contextlib.suppress(Exception):
                    loop.close()
                self._loop = None

        self._thread = threading.Thread(target=_runner, name="golive-gateway", daemon=True)
        self._thread.start()
        if not ready.wait(timeout=12):
            self.disconnect()
            raise ValueError("Gateway connection timed out")
        if "error" in result_box:
            self.disconnect()
            raise ValueError(result_box["error"])
        return self.status()

    async def _connect_and_run(
        self,
        account: Dict[str, Any],
        target_id: int,
        host: str,
        port: int,
        app_name: str,
        ver_name: str,
        app_ver: int,
        country: str,
        stream_type: str,
        room_type: int,
        ready: threading.Event,
        result_box: Dict[str, Any],
        owner_uid: Optional[int] = None,
        password: str = "",
    ) -> None:
        self._uid = int(account["uid"])
        self._nickname = str(account.get("nickname") or f"User {self._uid}")
        self._room_type = int(room_type)
        session_id = str(account.get("oauth_token") or account.get("sid") or "")
        token = str(account.get("gateway_user_token") or account.get("gateway_token") or "")
        device = str(account.get("device_id") or hashlib.md5(f"gw_{self._uid}".encode("utf-8")).hexdigest()[:16])
        base_req = integer(1, room_type) if room_type != 0 else b""
        self.state = "connecting"
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=10)
            self._writer = writer
            self._reader_task = asyncio.create_task(self._read_loop(reader))

            login_payload = (
                blob(1, base_req)
                + integer(2, self._uid)
                + (blob(3, token) if token else b"")
                + integer(4, int(app_ver))
                + blob(5, device)
                + blob(6, session_id)
                + blob(7, app_name)
                + blob(8, ver_name)
                + integer(9, 2)
                + blob(10, "15")
                + blob(11, "SM-M325F")
            )
            await self._request(LOGIN, login_payload)

            join_channel = str(self._uid) if owner_uid is not None else str(target_id)
            mode_tag = "voicechat" if room_type == ROOM_TYPE_KTV else "live"
            source_tag = "native_my-rooms" if room_type == ROOM_TYPE_KTV else "native_live"
            join_payload = (
                blob(1, base_req)
                + integer(2, target_id)
                + blob(3, password or "")
                + blob(4, self._nickname)
                + blob(5, ver_name)
                + blob(6, app_name)
                + blob(7, "android")
                + blob(9, stream_type or "zego")
                + blob(10, mode_tag)
                + blob(11, join_channel)
                + blob(12, source_tag)
                + blob(16, blob(1, device) + blob(2, country) + blob(3, "SM-M325F"))
            )
            if owner_uid is not None:
                join_payload += blob(17, "") + integer(19, int(owner_uid)) + blob(20, "live_room") + integer(21, 0)
            reply = await self._request(JOIN, join_payload)
            room_token = first(reply, 2, b"")
            if not isinstance(room_token, bytes) or not room_token:
                raise ValueError("Gateway join response did not provide a room token")
            self._token = room_token
            self.online_users = int(first(reply, 6, 0) or 0)
            self.state = "joined"
            self.error = ""
            self._stop_gw = asyncio.Event()
            ready.set()

            while self.state == "joined" and not self._stop_gw.is_set():
                try:
                    await asyncio.wait_for(self._stop_gw.wait(), timeout=20)
                    break
                except asyncio.TimeoutError:
                    if self.state != "joined" or not self._writer:
                        break
                    with contextlib.suppress(Exception):
                        await self._request(HEARTBEAT, room_request(self._token, room_type=room_type))
        except Exception as exc:
            self.state = "failed"
            self.error = str(exc)
            result_box["error"] = self.error
            if not ready.is_set():
                ready.set()
        finally:
            await self._close_async()

    async def _request(self, opcode: int, payload: bytes, timeout: int = 8) -> Dict[int, List[Any]]:
        if not self._writer or self._writer.is_closing():
            raise ValueError("Gateway socket is not open")
        self._seq += 1
        seq = self._seq
        fut = asyncio.get_running_loop().create_future()
        self._pending[seq] = fut
        try:
            self._writer.write(encode_frame(self._uid, opcode, payload, seq))
            await self._writer.drain()
            frame = await asyncio.wait_for(fut, timeout=timeout)
            if frame.kind != 2 or frame.status != 0:
                raise ValueError(f"Gateway rejected opcode 0x{opcode:x} (status={frame.status})")
            vals = fields(frame.payload)
            base = fields(first(vals, 1, b""))
            ret = first(base, 1, 0)
            if ret != 0:
                raise ValueError(f"Room request rejected (code={ret})")
            return vals
        finally:
            self._pending.pop(seq, None)

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        try:
            while True:
                header = await reader.readexactly(12)
                magic, kind, length = struct.unpack(">III", header)
                if magic != MAGIC or kind not in (1, 2, 3) or not 32 <= length <= MAX_FRAME - 12:
                    break
                body = await reader.readexactly(length)
                frame = decode_frame(header + body)
                if frame.kind == 2 and frame.sequence in self._pending:
                    fut = self._pending[frame.sequence]
                    if not fut.done():
                        fut.set_result(frame)
                elif frame.opcode == CHAT:
                    msg = parse_chat_event(frame.payload)
                    if msg and msg.get("text"):
                        self._add_event("chat", **msg)
                elif frame.opcode == JOIN:
                    vals = fields(frame.payload)
                    count = first(vals, 6)
                    if isinstance(count, int):
                        self.online_users = count
                    nick = first(vals, 4, b"")
                    if isinstance(nick, bytes) and nick:
                        self._add_event("join", nickname=nick.decode("utf-8", errors="replace"))
        except Exception:
            pass
        finally:
            if self.state == "joined":
                self.state = "disconnected"
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ValueError("Gateway connection closed"))

    async def _close_async(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
        if self._writer:
            with contextlib.suppress(Exception):
                self._writer.close()
        self._writer = None
        self._token = b""

    def send_chat(self, text: str) -> Dict[str, Any]:
        clean = str(text or "").strip()
        if not clean:
            raise ValueError("Chat message cannot be empty.")
        loop = self._loop
        if not loop or loop.is_closed() or self.state != "joined":
            raise ValueError("Live room gateway is not connected.")
        fut = asyncio.run_coroutine_threadsafe(
            self._request(CHAT, chat_request(self._token, clean, self._nickname, room_type=self._room_type)),
            loop,
        )
        fut.result(timeout=8)
        self._add_event("chat", uid=str(self._uid), nickname=self._nickname, text=clean)
        return {"sent": True, "text": clean}

    def send_stream_switch(
        self,
        creator_peer_info: str,
        live_id: int,
        room_id: int = 0,
        stream_type: str = "zorro",
        source: str = "switch",
    ) -> Dict[str, Any]:
        """Broadcast STREAM_INFO_CHANGE_NOTIFY (tinyType=15) so in-room viewers switch streams immediately."""
        peer = str(creator_peer_info or "").strip()
        if not peer:
            raise ValueError("creator_peer_info is required.")
        loop = self._loop
        if not loop or loop.is_closed() or self.state != "joined":
            raise ValueError("Live room gateway is not connected.")
        import json as _json

        info_obj: Dict[str, Any] = {"livId": int(live_id), "groupId": "", "creatorPeerInfo": peer}
        if room_id and int(room_id) > 0:
            info_obj["roomId"] = int(room_id)
        wrap_json = _json.dumps(
            [
                {
                    "type": stream_type,
                    "rtc_type": stream_type,
                    "info": _json.dumps(info_obj, separators=(",", ":")),
                    "render_view": 1,
                    "source": source,
                }
            ],
            separators=(",", ":"),
        )
        fut = asyncio.run_coroutine_threadsafe(
            self._request(
                CHAT,
                stream_info_change_request(self._token, wrap_json, self._nickname, room_type=self._room_type),
            ),
            loop,
        )
        fut.result(timeout=8)
        self._add_event("stream_switch", uid=str(self._uid), peer=peer)
        return {"sent": True, "creator_peer_info": peer}

    def get_ktv_stream_info(self, room_id: int) -> Dict[str, Any]:
        """Query KTV_GET_STREAM_INFO (0x02000114) on an active gateway connection."""
        loop = self._loop
        if not loop or loop.is_closed() or self.state != "joined":
            raise ValueError("Gateway is not connected to a room.")
        fut = asyncio.run_coroutine_threadsafe(
            self._request(KTV_GET_STREAM_INFO, ktv_stream_info_request(int(room_id)), timeout=8),
            loop,
        )
        resp_fields = fut.result(timeout=9)
        singer_raw = first(resp_fields, 6, b"")
        fallbacks = [first(resp_fields, t, b"") for t in sorted(resp_fields.keys()) if t not in (1, 6)]
        parsed = parse_ktv_singer(
            singer_raw if isinstance(singer_raw, (bytes, bytearray)) else b"",
            fallback_stream_info=fallbacks,
        )
        parsed["response_tags"] = sorted(int(k) for k in resp_fields.keys())
        return parsed

    def get_ktv_queue(self) -> Dict[str, Any]:
        """Fetch current KTV singing queue snapshot (0x02000105)."""
        loop = self._loop
        if not loop or loop.is_closed() or self.state != "joined" or not self._token:
            raise ValueError("Gateway is not joined to a KTV room.")
        fut = asyncio.run_coroutine_threadsafe(
            self._request(KTV_GET_QUEUE, room_request(self._token, room_type=self._room_type), timeout=8),
            loop,
        )
        resp_fields = fut.result(timeout=9)
        singer_raw = first(resp_fields, 3, b"")
        entries = resp_fields.get(2, [])
        return {
            "singer": parse_ktv_singer(singer_raw if isinstance(singer_raw, (bytes, bytearray)) else b""),
            "queue_count": len(entries),
        }

    def disconnect(self) -> None:
        loop = self._loop
        if loop and not loop.is_closed():
            if self.state == "joined" and self._token:
                with contextlib.suppress(Exception):
                    asyncio.run_coroutine_threadsafe(
                        self._request(LEAVE, room_request(self._token, room_type=self._room_type), timeout=2), loop
                    ).result(timeout=2)
            self.state = "disconnected"
            if self._stop_gw is not None:
                with contextlib.suppress(Exception):
                    loop.call_soon_threadsafe(self._stop_gw.set)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)
        self._thread = None
        self.state = "disconnected"
        self.online_users = 0
