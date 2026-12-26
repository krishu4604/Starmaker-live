"""App/flavor configuration matrix and request-shape adapters for StarMaker Go Live."""
from dataclasses import dataclass
from typing import Any, Dict


CONSUMER_KEY_V16 = "59fe8fc0-4447-43ed-b7e3-bf026bb8d1e5"
CONSUMER_SECRET_V16 = "fea29b6a-c20c-4c4f-8c9a-d5957dc6f437"

SUARAKU_CONSUMER_KEY = "a12c43ae-04e8-4759-b072-265162a0121f"
SUARAKU_SECRET = "1d7e28c1-d66b-4abe-a6b8-4502f41220ec"


@dataclass(frozen=True)
class FlavorSpec:
    """Immutable descriptor of protocol and feature differences for each StarMaker app."""

    key: str
    label: str
    flavor: str
    version_name: str
    version_code: int
    consumer_key: str
    consumer_secret: str
    country: str
    locale: str
    app_language: str
    install_src: str
    pre_mode: str  # "modern" | "legacy"
    start_mode: str  # "modern" | "legacy"
    stop_mode: str  # "modern" | "legacy"
    default_support_protocal: str
    supports_multi_mode: bool
    supports_rtmp_push: bool
    sdk_conf_path: str
    gateway_version_name: str
    gateway_version_code: int
    notes: str

    def user_agent(self, device_id: str, os_version: str = "15", network_type: str = "WIFI") -> str:
        """Build the exact User-Agent header format used by OkHttp interceptors in the APKs."""
        return f"{self.flavor}/{self.version_name}/Android/{os_version}/{self.install_src}/{device_id}/{network_type}"

    def base_url(self) -> str:
        """Build the v17 Android base URL for this flavor."""
        return f"https://api.starmakerstudios.com/api/v17/android/{self.flavor}/{self.locale}/phone/xxhdpi"

    def default_headers(self, device_id: str, unique_key: str, authorization: str, os_version: str = "15") -> Dict[str, str]:
        """Return standard HTTP headers matching the APK network stack."""
        return {
            "User-Agent": self.user_agent(device_id=device_id, os_version=os_version),
            "Accept": "application/json",
            "Content-Type": "application/json; charset=UTF-8",
            "country": self.country,
            "x-appengine-country": self.country,
            "locale": self.locale,
            "app-language": self.app_language,
            "unique-key": unique_key,
            "authorization": authorization,
        }

    def build_pre_params(
        self,
        uid: int,
        live_name: str = "",
        device: str = "SM-M325F",
        manufacor: str = "samsung",
        cpu_name: str = "mt6768",
        cpu_cores: int = 8,
        cpu_freq: int = 2000,
        os_version: str = "15",
        support_protocal: str = "",
        sdk_type: int = 0,
    ) -> Dict[str, Any]:
        """Build GET query parameters for live/live/pre tailored to this flavor."""
        if self.pre_mode == "legacy":
            return {
                "live_name": live_name,
                "device": device,
                "manufacor": manufacor,
            }
        return {
            "live_name": live_name,
            "device": device,
            "manufacor": manufacor,
            "cpu_name": cpu_name,
            "cpu_cores": int(cpu_cores),
            "cpu_freq": int(cpu_freq),
            "support_protocal": support_protocal or self.default_support_protocal,
            "os_info": device,
            "os_version": str(os_version),
            "channel": str(uid),
            "streamCreatePara": "{}",
            "sdk_type": int(sdk_type),
        }

    def build_start_payload(
        self,
        live_id: int,
        name: str,
        category_id: int,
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
        """Build POST JSON body for live/live/start matching LiveStartRequest in each APK."""
        payload: Dict[str, Any] = {
            "live_id": int(live_id),
            "name": name,
            "city": city,
            "lat": float(lat),
            "lon": float(lon),
            "ip": ip,
            "category_id": int(category_id),
        }
        if self.start_mode == "modern":
            payload.update(
                {
                    "outputWidth": int(output_width),
                    "outputHeight": int(output_height),
                    "is_refuse_3d_gift": int(is_refuse_3d_gift),
                    "is_inform_fans": bool(is_inform_fans),
                    "channel_type": int(channel_type),
                    "bg_mix_mode": int(bg_mix_mode),
                    "quality_identification_open": bool(quality_identification_open),
                }
            )
        return payload

    def build_stop_payload(self, live_id: int, is_send_msg: bool = False) -> Dict[str, Any]:
        """Build POST JSON body for live/live/stop matching LiveStopRequest in each APK."""
        payload: Dict[str, Any] = {"live_id": int(live_id)}
        if self.stop_mode == "modern":
            payload["is_send_msg"] = bool(is_send_msg)
        return payload

    def to_public_dict(self) -> Dict[str, Any]:
        """Return safe metadata for UI display without internal secrets."""
        return {
            "key": self.key,
            "label": self.label,
            "flavor": self.flavor,
            "version_name": self.version_name,
            "country": self.country,
            "locale": self.locale,
            "pre_mode": self.pre_mode,
            "start_mode": self.start_mode,
            "supports_multi_mode": self.supports_multi_mode,
            "supports_rtmp_push": self.supports_rtmp_push,
            "notes": self.notes,
        }


FLAVORS: Dict[str, FlavorSpec] = {
    "org": FlavorSpec(
        key="org",
        label="StarMaker Org (sm)",
        flavor="sm",
        version_name="9.25.3",
        version_code=85925301,
        consumer_key=CONSUMER_KEY_V16,
        consumer_secret=CONSUMER_SECRET_V16,
        country="in",
        locale="en-IN",
        app_language="en-IN",
        install_src="google play",
        pre_mode="modern",
        start_mode="modern",
        stop_mode="modern",
        default_support_protocal="kax,zorro,3T,zego,zego_hybrid,bigo,zegoplus",
        supports_multi_mode=True,
        supports_rtmp_push=False,
        sdk_conf_path="live-go-service-v1/live/stream/sdk-conf",
        gateway_version_name="9.25.3",
        gateway_version_code=85925301,
        notes="Uses Kax CDN RTMP relay (suaraku ingest + me:// creatorPeerInfo) so FFmpeg gallery media streams without 'Live ended'.",
    ),
    "lite": FlavorSpec(
        key="lite",
        label="StarMaker Lite (tvp)",
        flavor="tvp",
        version_name="9.12.3",
        version_code=85912301,
        consumer_key=CONSUMER_KEY_V16,
        consumer_secret=CONSUMER_SECRET_V16,
        country="in",
        locale="en-IN",
        app_language="en-IN",
        install_src="google play",
        pre_mode="modern",
        start_mode="modern",
        stop_mode="modern",
        default_support_protocal="kax,zorro,3T,zego,zego_hybrid,bigo,zegoplus",
        supports_multi_mode=True,
        supports_rtmp_push=False,
        sdk_conf_path="live-go-service-v1/live/stream/sdk-conf",
        gateway_version_name="9.12.3",
        gateway_version_code=85912301,
        notes="Uses Kax CDN RTMP relay (suaraku ingest + me:// creatorPeerInfo) so FFmpeg gallery media streams without 'Live ended'.",
    ),
    "suaraku": FlavorSpec(
        key="suaraku",
        label="Suaraku (sm_id)",
        flavor="sm_id",
        version_name="7.3.2",
        version_code=82932006,
        consumer_key=SUARAKU_CONSUMER_KEY,
        consumer_secret=SUARAKU_SECRET,
        country="id",
        locale="id-ID",
        app_language="id",
        install_src="google play",
        pre_mode="legacy",
        start_mode="legacy",
        stop_mode="legacy",
        default_support_protocal="",
        supports_multi_mode=False,
        supports_rtmp_push=True,
        sdk_conf_path="live/stream/config",
        gateway_version_name="9.12.3",
        gateway_version_code=486960877,
        notes="Recommended for real Go Live: returns an RTMP push_url so FFmpeg can stream your gallery video/audio and keep the room active on phones.",
    ),
}


def get_flavor(flavor_key: str) -> FlavorSpec:
    """Look up a FlavorSpec by key ('org', 'lite', or 'suaraku'), raising ValueError if unknown."""
    norm = (flavor_key or "").strip().lower()
    if norm not in FLAVORS:
        raise ValueError(f"Unsupported app flavor '{flavor_key}'. Choose from: {', '.join(FLAVORS)}")
    return FLAVORS[norm]
