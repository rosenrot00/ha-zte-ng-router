from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import json
import ipaddress
import os
import re
import time
import string
import ssl
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

import aiohttp
from aiohttp import ClientError, ClientSession, CookieJar
from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


class ZteTlsError(RuntimeError):
    """A TLS failure safe to report without certificate or URL contents."""

    def __init__(self, reason: str = "tls_error") -> None:
        self.reason = reason
        super().__init__({
            "tls_error": "Router TLS certificate verification failed",
            "tls_fingerprint_mismatch": "Router TLS certificate fingerprint does not match",
            "tls_redirect": "Pinned HTTPS connection refused a redirect; use the router's direct HTTPS URL",
        }[reason])


def normalize_tls_fingerprint(value: str | None, host: str) -> str:
    """Accept an optional SHA-256 certificate digest, never a pin for HTTP."""
    if value is None or value == "":
        return ""
    if not isinstance(value, str):
        raise ValueError("invalid_tls_fingerprint")
    if not value.strip():
        return ""
    fingerprint = value.strip().replace(":", "").lower()
    if re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
        raise ValueError("invalid_tls_fingerprint")
    try:
        is_https = urlsplit(host).scheme.lower() == "https"
    except ValueError:
        is_https = False
    if not is_https:
        raise ValueError("tls_fingerprint_requires_https")
    return fingerprint


class ZteLoginRejected(RuntimeError):
    """The router answered the login request but refused it."""


class ZteAuthError(ZteLoginRejected):
    """Raised when the router rejects the supplied password.

    Distinct from connection/protocol errors so the coordinator can start the
    reauth flow and the config flow can report ``invalid_auth``.
    """


class ZteSmsDeleteUnsupported(ValueError):
    """The active router protocol has no supported SMS deletion command."""


def normalize_sms_id(value: Any) -> str:
    """Accept one positive decimal ID, never a router command or ID list."""
    if isinstance(value, (int, str)) and not isinstance(value, bool):
        sms_id = str(value)
        if re.fullmatch(r"[1-9][0-9]{0,9}", sms_id) and int(sms_id) <= 2_147_483_647:
            return sms_id
    raise ValueError("Expected a single positive SMS ID")


def _sms_delete_debug_reply(reply: dict[str, Any]) -> str:
    """Keep UBUS result types and status codes, not IDs, free text or echoed requests."""
    fields = ("result", "code", "status", "success", "sms_cmd", "sms_cmd_status_result")

    def safe_value(value: Any) -> Any:
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, int) and -99999 <= value <= 99999:
            return value
        if isinstance(value, str) and (
            re.fullmatch(r"-?[0-9]{1,5}", value)
            or value.lower() in {"", "ok", "success", "fail", "failed", "failure", "error",
                                 "true", "false", "pending", "busy"}
        ):
            return value
        return f"<redacted:{type(value).__name__}>"

    def safe_payload(data: Any) -> Any:
        if not isinstance(data, dict):
            return safe_value(data)
        return {key: safe_value(data[key]) for key in fields if key in data}

    summary = {}
    if "result" in reply:
        result = reply["result"]
        summary["result"] = (
            [safe_payload(item) for item in result[:2]]
            if isinstance(result, list) else safe_payload(result)
        )
    if "error" in reply:
        summary["error"] = safe_payload(reply["error"])
    return json.dumps(summary, separators=(",", ":"))


class ZteRouterApi:
    """Async low-level API wrapper for ZTE 5G routers (e.g. G5TC)."""
    _GOFORM_MAX_CONCURRENCY = 8
    _GOFORM_STATIC_FIELDS = frozenset({"hardware_version", "wa_inner_version"})
    _WIFI_CLIENT_PAGE_SIZE = 64
    _MAX_WIFI_CLIENTS = 2048
    _OPTIONAL_UBUS_RETRY_SECONDS = 3600
    _SMS_CMD_SEND = 4
    _SMS_CMD_DELETE = 6
    _GSM7_TABLE_HEX = {
        "000A", "000C", "000D", "0020", "0021", "0022", "0023", "0024", "0025",
        "0026", "0027", "0028", "0029", "002A", "002B", "002C", "002D", "002E",
        "002F", "0030", "0031", "0032", "0033", "0034", "0035", "0036", "0037",
        "0038", "0039", "003A", "003B", "003C", "003D", "003E", "003F", "0040",
        "0041", "0042", "0043", "0044", "0045", "0046", "0047", "0048", "0049",
        "004A", "004B", "004C", "004D", "004E", "004F", "0050", "0051", "0052",
        "0053", "0054", "0055", "0056", "0057", "0058", "0059", "005A", "005B",
        "005C", "005D", "005E", "005F", "0061", "0062", "0063", "0064", "0065",
        "0066", "0067", "0068", "0069", "006A", "006B", "006C", "006D", "006E",
        "006F", "0070", "0071", "0072", "0073", "0074", "0075", "0076", "0077",
        "0078", "0079", "007A", "007B", "007C", "007D", "007E", "00A0", "00A1",
        "00A3", "00A4", "00A5", "00A7", "00BF", "00C4", "00C5", "00C6", "00C7",
        "00C9", "00D1", "00D6", "00D8", "00DC", "00DF", "00E0", "00E4", "00E5",
        "00E6", "00E8", "00E9", "00EC", "00F1", "00F2", "00F6", "00F8", "00F9",
        "00FC", "0393", "0394", "0398", "039B", "039E", "03A0", "03A3", "03A6",
        "03A8", "03A9", "20AC",
    }
    _GSM7_TABLE_EXT_HEX = {
        "007B", "007D", "005B", "005D", "007E", "005C", "005E", "20AC", "007C",
    }

    def __init__(
        self,
        hass: HomeAssistant | None = None,
        base_url: str = "",
        password: str = "",
        verify_tls: bool = True,
        session: ClientSession | None = None,
        track_clients: bool = False,
        tls_fingerprint: str | None = None,
        username: str = "",
    ) -> None:
        # base_url like "http://192.168.254.1" or "https://192.168.254.1"
        self.hass = hass
        self.base_url = base_url.rstrip("/")
        self._browser_base_url = self._strip_url_userinfo(self.base_url)
        self.username = username.strip()
        self.password = password
        self.verify_tls = verify_tls
        self.tls_fingerprint = normalize_tls_fingerprint(tls_fingerprint, self.base_url)
        self._ssl = (
            aiohttp.Fingerprint(bytes.fromhex(self.tls_fingerprint))
            if self.tls_fingerprint else verify_tls
        )
        self._sms_encryption: str | None = None
        self.track_clients = track_clients
        self._client_snapshot_ok: bool | None = None
        self._optional_ubus_retry_at: dict[str, float] = {}

        self._owns_session = session is None
        if session is not None:
            self._session = session
        else:
            # ZTE write ACL checks depend on the router cookie jar, not only the
            # explicit webtoken header. Home Assistant's shared client session
            # uses a dummy cookie jar, so use a dedicated router session.
            connector = aiohttp.TCPConnector(ssl=self._ssl)
            jar = CookieJar(unsafe=True)
            self._session = aiohttp.ClientSession(connector=connector, cookie_jar=jar)

        self._session_id: Optional[str] = None
        self._logged_in: bool = False
        self._auth_failed: bool = False
        self._http_encryption_key: Optional[str] = None

        self._auth_lock = asyncio.Lock()
        # Serialize poll batches and writes. Some firmwares rotate request state
        # and reject a write when another router request is in flight.
        self._request_lock = asyncio.Lock()
        self._rpc_id = 1

        # API mode: "ubus" (default) or "goform" (auto-detected during login)
        self._api_mode: str = "ubus"
        self._goform_session: Optional[aiohttp.ClientSession] = None
        self._goform_field_cache: dict[str, Any] = {}

        # Headers similar to the JS script environment
        self._base_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "de-DE,de;q=0.9,en;q=0.8",
            "User-Agent": "Mozilla/5.0 (Home Assistant; ZTE NG Router)",
            "Z-Mode": "1",
            "Origin": self._browser_base_url,
            "Referer": self._browser_base_url + "/",
        }

    # --------------------------------------------------------------------
    # Helper: ubus URL
    # --------------------------------------------------------------------
    def _ubus_url(self) -> str:
        # WebUI uses a cache-busting timestamp query param
        return f"{self.base_url}/ubus/?t={int(time.time() * 1000)}"

    @asynccontextmanager
    async def _request(self, session: ClientSession, method: str, url: str, **kwargs: Any):
        """Use one TLS policy for every request, including injected sessions."""
        if urlsplit(url).scheme.lower() == "https":
            kwargs["ssl"] = self._ssl
        if self.tls_fingerprint:
            # aiohttp redirects may change origin or downgrade to HTTP.
            kwargs["allow_redirects"] = False
        try:
            async with getattr(session, method.lower())(url, **kwargs) as response:
                if self.tls_fingerprint and 300 <= response.status < 400:
                    raise ZteTlsError("tls_redirect")
                yield response
        except Exception as exc:
            if isinstance(exc, ZteTlsError):
                self._mark_session_stale()
                raise
            reason = None
            if isinstance(exc, getattr(aiohttp, "ServerFingerprintMismatch", ())):
                reason = "tls_fingerprint_mismatch"
            elif isinstance(exc, ssl.SSLError) or isinstance(exc, getattr(aiohttp, "ClientSSLError", ())):
                reason = "tls_error"
            if reason is not None:
                self._mark_session_stale()
                raise ZteTlsError(reason) from None
            raise

    @staticmethod
    def _strip_url_userinfo(url: str) -> str:
        """Return browser-visible URL without basic-auth userinfo."""
        parts = urlsplit(url)
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = host
        if parts.port is not None:
            netloc = f"{netloc}:{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))

    def _next_rpc_id(self) -> int:
        rpc_id = self._rpc_id
        self._rpc_id += 1
        return rpc_id

    @property
    def is_logged_in(self) -> bool:
        """Return whether an authenticated router session is active."""
        return self._logged_in

    @property
    def login_method(self) -> str | None:
        """Return the active protocol (ubus/goform) without exposing session ids."""
        return self._api_mode if self._logged_in else None

    @staticmethod
    def _normalize_pem(text: str) -> str:
        """Normalize compact PEM returned by some ZTE firmwares."""
        value = (text or "").strip()
        match = re.match(
            r"^(-----BEGIN ([^-]+)-----)\s*(.*?)\s*(-----END \2-----)$",
            value,
            re.S,
        )
        if not match:
            return value

        body = re.sub(r"\s+", "", match.group(3))
        wrapped = "\n".join(body[i : i + 64] for i in range(0, len(body), 64))
        return f"{match.group(1)}\n{wrapped}\n{match.group(4)}\n"

    # --------------------------------------------------------------------
    # Helper: hashing
    # --------------------------------------------------------------------
    @staticmethod
    def sha256(text: str) -> str:
        import hashlib

        return hashlib.sha256(text.encode("utf-8")).hexdigest().upper()

    @staticmethod
    def _is_conn_reset_104(exc: BaseException) -> bool:
        """Return True if exception chain contains errno 104 (Connection reset by peer)."""
        seen: set[int] = set()
        cur: BaseException | None = exc

        while cur is not None and id(cur) not in seen:
            seen.add(id(cur))

            if isinstance(cur, ConnectionResetError) and getattr(cur, "errno", None) == 104:
                return True
            if isinstance(cur, OSError) and getattr(cur, "errno", None) == 104:
                return True

            cur = cur.__cause__ or cur.__context__

        return False

    def _mark_session_stale(self) -> None:
        """Drop authentication state before a real re-login."""
        self._logged_in = False
        self._session_id = None
        self._http_encryption_key = None
        self._goform_field_cache.clear()

    async def async_close(self) -> None:
        """Close router-owned HTTP sessions."""
        if self._goform_session is not None and not self._goform_session.closed:
            await self._goform_session.close()
        self._goform_session = None

        if self._owns_session and not self._session.closed:
            await self._session.close()

    async def async_end_validation_session(self) -> None:
        """Release the temporary login before setup opens its own session."""
        if not self._logged_in:
            return
        try:
            async with asyncio.timeout(3):
                if self._api_mode == "goform":
                    await self._async_goform_set({"isTest": "false", "goformId": "LOGOUT"})
                elif self._session_id is not None:
                    await self.async_call_ubus(
                        {"service": "zwrt_web", "method": "web_logout", "params": {}},
                        session_id=self._session_id,
                        retry_on_access_denied=False,
                        retry_on_connreset_104=False,
                    )
        except Exception as exc:
            _LOGGER.debug("Could not release validation session: %s", type(exc).__name__)
        finally:
            self._mark_session_stale()

    @staticmethod
    def _decode_sms_content(raw_content: Any) -> str:
        """Decode SMS payload returned as hex string (typically UCS2/UTF-16BE)."""
        if raw_content is None:
            return ""

        text = str(raw_content).strip()
        if not text:
            return ""

        is_hex = len(text) % 2 == 0 and all(c in string.hexdigits for c in text)
        if not is_hex:
            return text

        try:
            payload = bytes.fromhex(text)
        except ValueError:
            return text

        for encoding in ("utf-16-be", "utf-8", "latin-1"):
            try:
                return payload.decode(encoding).strip("\x00\r\n")
            except UnicodeDecodeError:
                continue
        return text

    @staticmethod
    def _decode_sms_number(raw_number: Any) -> str:
        """Decode UCS2 sender addresses without changing ordinary phone numbers."""
        text = str(raw_number or "").strip()
        if not text or len(text) % 4 or not all(c in string.hexdigits for c in text):
            return text
        try:
            decoded = bytes.fromhex(text).decode("utf-16-be").strip("\x00")
        except (ValueError, UnicodeDecodeError):
            return text
        return decoded if decoded.isascii() and decoded.isprintable() else text

    def _update_sms_encryption_from_device(self, *sources: dict[str, Any]) -> None:
        """Use already-polled firmware identifiers; never issue detection writes."""
        identity = " ".join(
            str(source.get(key) or "")
            for source in sources
            for key in ("model", "model_name", "hardware_version", "wa_inner_version", "wa_version")
        ).upper()
        # Firmware strings append versions directly, e.g. BD_G5TCV1.0 / G5TCHW1.0.
        suffix = r"(?=$|[^A-Z0-9]|V[0-9]|HW[0-9])"
        if re.search(r"(?<![A-Z0-9])(?:G51F|MC7510)" + suffix, identity):
            self._sms_encryption = "aes_gcm"
        elif self._sms_encryption is None and re.search(
            r"(?<![A-Z0-9])(?:G5TC|MC8830|G5TS|G5C|G5 ?MAX|G5 ?ULTRA)" + suffix,
            identity,
        ):
            self._sms_encryption = "plain"

    def _decrypt_sms_field(self, value: Any) -> Any:
        """Recognize encrypted fields only after successful authentication."""
        if not self._http_encryption_key:
            return value
        if not isinstance(value, str) or len(value.strip()) < 40:
            return value

        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        try:
            raw = base64.b64decode(value.strip(), validate=True)
            if len(raw) < 28:
                return value
            iv, tag, ciphertext = raw[:12], raw[12:28], raw[28:]
            plaintext = AESGCM(bytes.fromhex(self._http_encryption_key)).decrypt(
                iv, ciphertext + tag, None
            ).decode("utf-8")
        except (binascii.Error, ValueError, InvalidTag, UnicodeDecodeError):
            return value

        self._sms_encryption = "aes_gcm"
        return plaintext

    def _encrypt_sms_field(self, value: str) -> str:
        """Use base64(12-byte IV + 16-byte tag + ciphertext) when required."""
        if self._sms_encryption is None:
            raise ValueError(
                "Cannot determine SMS encryption from router metadata or inbox; no SMS sent"
            )
        if self._sms_encryption != "aes_gcm":
            return value
        if not self._http_encryption_key:
            raise ValueError("SMS encryption requires an established router session key")

        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        iv = os.urandom(12)
        sealed = AESGCM(bytes.fromhex(self._http_encryption_key)).encrypt(
            iv, value.encode("utf-8"), None
        )
        return base64.b64encode(iv + sealed[-16:] + sealed[:-16]).decode("ascii")

    @staticmethod
    def _normalize_sms_capacity(capacity: Any) -> dict[str, Any]:
        """Prefer the WebUI's component sum over unreliable firmware totals."""
        if not isinstance(capacity, dict):
            return {}
        normalized = dict(capacity)
        try:
            counts = [
                int(capacity[key])
                for key in ("sms_nv_rev_total", "sms_nv_send_total", "sms_nv_draftbox_total")
            ]
        except (KeyError, TypeError, ValueError, OverflowError):
            return normalized
        if all(count >= 0 for count in counts):
            normalized["sms_nvused_total"] = sum(counts)
        return normalized

    def _parse_sms_message(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Normalize SMS addresses and contents for both API backends."""
        number = self._decrypt_sms_field(msg.get("number"))
        content = self._decrypt_sms_field(msg.get("content"))
        decoded = self._decode_sms_content(content)
        if (
            self._sms_encryption is None
            and isinstance(content, str)
            and re.fullmatch(r"(?:[0-9a-fA-F]{4})+", content)
            and decoded
            and all(char.isprintable() or char in "\r\n\t" for char in decoded)
        ):
            self._sms_encryption = "plain"
        return {
            "id": msg.get("id"),
            "number": self._decode_sms_number(number),
            "date": msg.get("date"),
            "tag": msg.get("tag"),
            "mem_store": msg.get("mem_store"),
            "content_raw": msg.get("content"),
            "content_decoded": decoded,
        }

    @staticmethod
    def parse_sms_compose_input(value: str) -> tuple[str, str]:
        """Parse and validate compose value in format 'number,message'."""
        raw = (value or "").strip()
        if "," not in raw:
            raise ValueError("Expected format: number,message")

        number_raw, message_raw = raw.split(",", 1)
        number = number_raw.strip().replace(" ", "")
        message = message_raw.strip()

        if not number:
            raise ValueError("Missing destination number")
        if not all(c.isdigit() or c == "+" for c in number):
            raise ValueError("Number may contain only '+' and digits")
        if number.count("+") > 1 or ("+" in number and not number.startswith("+")):
            raise ValueError("Invalid '+' placement in number")
        if not message:
            raise ValueError("Message must not be empty")

        return number, message

    @staticmethod
    def _build_sms_time_string() -> str:
        """Build router expected SMS time string: yy;MM;dd;HH;mm;ss;+TZ."""
        now = datetime.now().astimezone()
        offset = now.utcoffset()
        tz_hours = (offset.total_seconds() / 3600.0) if offset is not None else 0.0
        if abs(tz_hours - int(tz_hours)) < 1e-9:
            tz_num = str(int(tz_hours))
        else:
            tz_num = str(tz_hours).rstrip("0").rstrip(".")
        tz_part = f"+{tz_num}" if tz_hours >= 0 else tz_num
        return (
            f"{now.strftime('%y')};{now.strftime('%m')};{now.strftime('%d')};"
            f"{now.strftime('%H')};{now.strftime('%M')};{now.strftime('%S')};{tz_part}"
        )

    @staticmethod
    def _get_sms_encode_type(message: str) -> str:
        """Return modem encode type for SMS."""
        for ch in message:
            cp_hex = f"{ord(ch):04X}"
            if (
                cp_hex not in ZteRouterApi._GSM7_TABLE_HEX
                and cp_hex not in ZteRouterApi._GSM7_TABLE_EXT_HEX
            ):
                return "UNICODE"
        return "GSM7_default"

    @staticmethod
    def _encode_sms_message(message: str) -> str:
        """Encode SMS message like WebUI helper encodeMessage()."""
        encoded: list[str] = []
        for ch in message:
            codepoint = ord(ch)
            if codepoint <= 0xFFFF:
                encoded.append(f"{codepoint:04X}")
            else:
                encoded.append(f"{codepoint:X}")
        return "".join(encoded)

    # --------------------------------------------------------------------
    # Band helpers (simplified)
    # --------------------------------------------------------------------
    @staticmethod
    def _convert_lte_earfcn_to_band(earfcn: int | None) -> int | None:
        """Map LTE EARFCN to band number (subset of common bands)."""
        if earfcn is None:
            return None

        # [band, n_min, n_max]
        lte_bands = [
            (1, 0, 599),
            (3, 1200, 1949),
            (4, 1950, 2399),
            (5, 2400, 2649),
            (7, 2750, 3449),
            (8, 3450, 3799),
            (20, 6150, 6449),
            (28, 9210, 9659),
            (32, 9920, 10359),
            (38, 37750, 38249),
            (40, 38650, 39649),
            (42, 41590, 43589),
            (43, 43590, 45589),
        ]
        for band, nmin, nmax in lte_bands:
            if nmin <= earfcn <= nmax:
                return band

        return None

    @staticmethod
    def _convert_nr_arfcn_to_band(arfcn: int | None) -> int | None:
        """Map NR ARFCN to band number (subset of n1/n3/n28/n78...)."""
        if arfcn is None:
            return None

        # [band, n_min, n_max]
        nr_bands = [
            (1, 422000, 434000),
            (3, 361000, 376000),
            (5, 173800, 178800),
            (7, 524000, 538000),
            (8, 185000, 192000),
            (28, 151600, 160600),
            (40, 460000, 480000),
            (41, 499200, 537999),
            (75, 286400, 303400),
            (78, 620000, 653333),
            (79, 693334, 733333),
        ]

        for band, nmin, nmax in nr_bands:
            if nmin <= arfcn <= nmax:
                return band

        return None

    def _compute_bands_and_bw(self, netinfo: dict[str, Any]) -> tuple[str, float]:
        """Compute a simple band summary and total bandwidth in MHz."""
        bands: list[str] = []
        total_bw: float = 0.0

        # LTE primary
        try:
            lte_earfcn = int(netinfo.get("lte_action_channel"))
        except (TypeError, ValueError):
            lte_earfcn = None
        try:
            lte_bw = float(netinfo.get("lte_bandwidth"))
        except (TypeError, ValueError):
            lte_bw = None

        if lte_earfcn is not None and lte_bw is not None and lte_bw > 0:
            b = self._convert_lte_earfcn_to_band(lte_earfcn)
            if b is not None:
                bands.append(f"B{b}")
            total_bw += lte_bw

        # NR primary
        try:
            nr_arfcn = int(netinfo.get("nr5g_action_channel"))
        except (TypeError, ValueError):
            nr_arfcn = None
        try:
            nr_bw = float(netinfo.get("nr5g_bandwidth"))
        except (TypeError, ValueError):
            nr_bw = None

        if nr_arfcn is not None and nr_bw is not None and nr_bw > 0:
            b = self._convert_nr_arfcn_to_band(nr_arfcn)
            if b is not None:
                bands.append(f"n{b}")
            total_bw += nr_bw

        bands_summary = " + ".join(bands) if bands else "-"
        return bands_summary, total_bw

    # --------------------------------------------------------------------
    # Authentication
    # --------------------------------------------------------------------
    async def async_init_session(self) -> None:
        """Fetch the start page to get cookies/CSRF (if any)."""
        url = self.base_url + "/"
        try:
            async with self._request(self._session, "GET", url, timeout=10) as resp:
                await resp.read()
                _LOGGER.debug("async_init_session: status=%s", resp.status)
        except (ClientError, asyncio.TimeoutError, OSError) as exc:
            _LOGGER.warning("Router session initialization failed: %s", type(exc).__name__)

    async def async_login(self) -> None:
        """Perform login.

        Try UBUS first for compatibility/performance. If UBUS is unavailable on this
        firmware (or the request fails), attempt GoForm as fallback.
        """
        ubus_exc: Exception | None = None

        try:
            await self._async_ubus_login()
            self._api_mode = "ubus"
            return
        except (ZteLoginRejected, ZteTlsError):
            # Don't submit the password again after a definitive protocol reply.
            raise
        except Exception as exc:
            ubus_exc = exc
            _LOGGER.debug("UBUS login failed (%s), trying GoForm fallback", type(exc).__name__)

        try:
            await self._async_goform_login()
            return
        except (ZteLoginRejected, ZteTlsError):
            raise
        except Exception as goform_exc:
            if ubus_exc is None:
                raise RuntimeError(f"GoForm login failed: {goform_exc}") from goform_exc
            raise RuntimeError(
                f"Login failed: UBUS={ubus_exc}; GoForm={goform_exc}"
            ) from goform_exc

    async def _async_ubus_login(self) -> None:
        """Perform UBUS-based web_login to ZTE router and store ubus session ID."""

        # 1) get salt
        salt_req = {
            "service": "zwrt_web",
            "method": "web_login_info",
            "params": {},
        }
        no_session = {
            "session_id": "0" * 32,
            "retry_on_access_denied": False,
            "retry_on_connreset_104": False,
        }
        salt_res = await self.async_call_ubus(
            salt_req,
            **no_session,
        )

        data = salt_res.get("data")
        salt = data.get("zte_web_sault") if isinstance(data, dict) else None
        if not isinstance(salt, str) or not salt:
            raise RuntimeError("Could not retrieve login salt")

        # 2) final hash = SHA256(SHA256(password) + salt)
        pw_hash = self.sha256(self.password)
        final = self.sha256(pw_hash + salt)

        # Some carrier firmwares require the WebUI username. Other routers
        # expect only the password, not an empty username.
        params = {"password": final}
        if self.username:
            params["username"] = self.username
        login_req = {
            "service": "zwrt_web",
            "method": "web_login",
            "params": params,
        }
        login_res = await self.async_call_ubus(
            login_req,
            **no_session,
        )
        d = login_res.get("data")
        if not login_res.get("success") or not isinstance(d, dict):
            raise RuntimeError("No usable UBUS web_login response")
        sid = d.get("ubus_rpc_session")
        if not isinstance(sid, str) or not sid:
            result = d.get("result")
            if str(result) in {"badPassword", "invalid_password"}:
                raise ZteAuthError("The router rejected the password")
            if type(result) in (int, str) and str(result) not in {"", "0"}:
                # Numeric rejection codes vary. Only a consumed password attempt
                # confirms the rejection; a lockout or active login need not.
                count = self._parse_login_attempts(data)
                if count is not None and count > 0:
                    current = await self.async_call_ubus(salt_req, **no_session)
                    if current.get("success") and self._parse_login_attempts(current.get("data")) == count - 1:
                        raise ZteAuthError("The router rejected the password")
                raise ZteLoginRejected("The router refused UBUS login")
            raise RuntimeError("UBUS web_login returned no session")

        self._session_id = sid
        self._logged_in = True
        _LOGGER.info("ZTE NG Router UBUS login successful")
        await self._async_setup_http_encryption()

    @staticmethod
    def _parse_login_attempts(data: Any) -> int | None:
        if isinstance(data, dict):
            value = str(data.get("login_fail_num", ""))
            if value.isascii() and value.isdecimal() and len(value) <= 3:
                return int(value)
        return None

    async def _async_setup_http_encryption(self) -> None:
        """Mirror WebUI web_http_enstr_set step after login.

        Some firmware gates sensitive UBUS methods until the WebUI has set this
        encrypted per-session string. The JS flow runs this immediately after
        web_login.
        """
        if not self._session_id:
            return

        try:
            from cryptography import x509
            from cryptography.hazmat.primitives import serialization
            from cryptography.hazmat.primitives.asymmetric import padding

            crt_res = await self.async_call_ubus(
                {
                    "service": "zwrt_web",
                    "method": "web_crt_get",
                    "params": {},
                },
                z_mode_override="0",
                retry_on_access_denied=False,
            )
            crt_data = crt_res.get("data") or {}
            crt = str(crt_data.get("result") or crt_data.get("crt") or "").strip()
            if not crt:
                _LOGGER.debug("Skipping web_http_enstr_set: web_crt_get returned no certificate")
                return

            normalized_crt = self._normalize_pem(crt)
            pem_candidates = [normalized_crt]
            if "-----BEGIN" not in crt:
                pem_candidates.append(
                    "-----BEGIN PUBLIC KEY-----\n"
                    + crt
                    + "\n-----END PUBLIC KEY-----\n"
                )

            public_key = None
            last_exc: Exception | None = None
            for pem_text in pem_candidates:
                pem = pem_text.encode("utf-8")
                try:
                    public_key = serialization.load_pem_public_key(pem)
                    break
                except Exception as exc:
                    last_exc = exc
                try:
                    public_key = x509.load_pem_x509_certificate(pem).public_key()
                    break
                except Exception as exc:
                    last_exc = exc

            if public_key is None:
                raise RuntimeError(f"Could not parse router public key: {last_exc}")

            # WebUI uses CryptoJS WordArray.random(32).toString(Hex): 32 bytes
            # rendered as 64 hex characters.
            key_hex = os.urandom(32).hex()
            encrypted = public_key.encrypt(
                key_hex.encode("utf-8"),
                padding.PKCS1v15(),
            )
            web_enstr = base64.b64encode(encrypted).decode("ascii")

            set_res = await self.async_call_ubus(
                {
                    "service": "zwrt_web",
                    "method": "web_http_enstr_set",
                    "params": {"web_enstr": web_enstr},
                },
                retry_on_access_denied=False,
            )
            set_data = set_res.get("data")
            set_result = (
                str(set_data.get("result")).lower()
                if isinstance(set_data, dict) and set_data.get("result") is not None
                else None
            )
            if set_res.get("success") and set_result not in {"failure", "fail", "false"}:
                self._http_encryption_key = key_hex
                _LOGGER.debug("ZTE web_http_enstr_set successful")
            else:
                _LOGGER.warning("ZTE web_http_enstr_set did not succeed (code=%s)",
                                self._rpc_error_code(set_res.get("error")))
        except ZteTlsError:
            raise
        except Exception as exc:
            _LOGGER.debug("Failed to setup ZTE web HTTP encryption: %s", type(exc).__name__)

    # --------------------------------------------------------------------
    # GoForm helpers
    # --------------------------------------------------------------------
    async def _async_get_goform_session(self) -> aiohttp.ClientSession:
        """Return (creating if needed) a dedicated aiohttp session with unsafe cookie jar."""
        if self._goform_session is None:
            connector = aiohttp.TCPConnector(ssl=self._ssl)
            jar = aiohttp.CookieJar(unsafe=True)
            self._goform_session = aiohttp.ClientSession(connector=connector, cookie_jar=jar)
        return self._goform_session

    async def _async_goform_get(
        self, cmd: str, extra_params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """GET /goform/goform_get_cmd_process?cmd=<cmd>&…"""
        session = await self._async_get_goform_session()
        params: dict[str, str] = {
            "isTest": "false",
            "cmd": cmd,
            "multi_data": "1",
            "_": str(int(time.time() * 1000)),
        }
        if extra_params:
            params.update(extra_params)
        url = f"{self.base_url}/goform/goform_get_cmd_process"
        headers = {
            "Referer": f"{self._browser_base_url}/index.html",
            "X-Requested-With": "XMLHttpRequest",
        }
        try:
            async with self._request(
                session, "GET", url, params=params, headers=headers,
                timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                return await resp.json(content_type=None)
        except ZteTlsError:
            raise
        except Exception as exc:
            _LOGGER.warning("GoForm GET %s failed: %s", cmd, type(exc).__name__)
            return {}

    async def _async_goform_set(self, data: dict[str, str]) -> dict[str, Any]:
        """POST /goform/goform_set_cmd_process with URL-encoded form data."""
        session = await self._async_get_goform_session()
        url = f"{self.base_url}/goform/goform_set_cmd_process"
        headers = {
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "Referer": f"{self._browser_base_url}/index.html",
            "X-Requested-With": "XMLHttpRequest",
        }
        try:
            async with self._request(
                session, "POST", url, data=data, headers=headers,
                timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                return await resp.json(content_type=None)
        except ZteTlsError:
            raise
        except Exception as exc:
            _LOGGER.warning("GoForm POST failed: %s", type(exc).__name__)
            return {}

    async def _async_goform_init_session(self) -> None:
        """Load router index page to establish GoForm session cookie."""
        session = await self._async_get_goform_session()
        url = f"{self.base_url}/index.html"
        try:
            async with self._request(session, "GET", url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                await resp.read()
                _LOGGER.debug("GoForm session init: status=%s", resp.status)
        except ZteTlsError:
            raise
        except Exception as exc:
            _LOGGER.warning("GoForm session initialization failed: %s", type(exc).__name__)

    async def _async_goform_login(self) -> None:
        """Login via GoForm API (SHA256(SHA256(password).upper() + LD))."""
        import hashlib
        # 1. Establish session cookie
        await self._async_goform_init_session()
        # 2. Get LD nonce
        ld_resp = await self._async_goform_get("LD")
        ld = ld_resp.get("LD", "")
        if not ld:
            raise RuntimeError("GoForm: LD nonce is empty; cannot login")
        # 3. Hash: SHA256(SHA256(password).upper() + LD)
        h1 = hashlib.sha256(self.password.encode("utf-8")).hexdigest().upper()
        final = hashlib.sha256((h1 + ld).encode("utf-8")).hexdigest().upper()
        # 4. POST login
        login_resp = await self._async_goform_set({
            "isTest": "false",
            "goformId": "LOGIN",
            "password": final,
        })
        result = login_resp.get("result") if isinstance(login_resp, dict) else None
        if str(result) == "1":
            raise ZteAuthError("The router rejected the password")
        if str(result) != "0":
            raise RuntimeError("GoForm login did not return a successful result")
        self._logged_in = True
        self._api_mode = "goform"
        _LOGGER.info("ZTE GoForm login successful")

    @staticmethod
    def _goform_has_usable_payload(values: dict[str, Any]) -> bool:
        """Heuristic to detect empty/invalid GoForm responses.

        Some firmwares return mostly empty objects when the session expired.
        """
        probe_keys = (
            "network_type",
            "network_provider_fullname",
            "ppp_status",
            "network_rmcc",
            "wifi_chip1_ssid1_ssid",
        )
        return any(values.get(k) not in (None, "", "-", "null") for k in probe_keys)

    async def _async_goform_get_fields(
        self,
        fields: list[str],
    ) -> dict[str, Any]:
        """Fetch GoForm fields with bounded concurrency."""
        semaphore = asyncio.Semaphore(self._GOFORM_MAX_CONCURRENCY)

        async def _fetch(field: str) -> tuple[str, Any]:
            async with semaphore:
                response = await self._async_goform_get(field)
            value = response.get(field) if isinstance(response, dict) else None
            return field, value

        return dict(await asyncio.gather(*(_fetch(field) for field in fields)))

    async def _async_goform_update_all(self) -> dict[str, Any]:
        """Fetch all router data via GoForm API using SINGLE-field queries.
        
        IMPORTANT: GoForm API does NOT support multi-field queries (e.g., "field1,field2").
        We must query each field individually. Requests are concurrency-limited to
        avoid overwhelming the router's web server.
        """
        # Define which fields we need (grouped for documentation)
        basic_fields = [
            "network_type", "network_signalbar", "network_provider_fullname",
            "lte_pci", "lte_rssi", "lte_rsrq", "lte_snr", "network_lte_rsrp",
            "Z5g_rsrp", "Z5g_rsrq", "Z5g_snr", "Z5g_SINR", "Z5g_rssi",
            "network_Z5g_PCI", "network_Z5g_CELL_ID", "nr5g_action_channel",
            "wan_active_channel", "network_lte_ca_pcell_arfcn",
            "network_lte_ca_pcell_band", "network_lte_ca_pcell_bandwidth",
            "nr5g_action_band", "nr5g_nsa_bandwidth",
            "network_rmcc", "network_rmnc",
            "modem_main_state", "RadioOff", "hightemp_datalimit_status",
            "5g_modem_temperature", "modem_5g_temperature", "Z5g_modem_temperature",
            "nr5g_modem_temperature", "nr5g_modem_temp", "modem_temperature",
            "modem_temp", "pa_temp_level", "pa_temperature_level",
            "tj_temp_level", "tj_temperature_level",
            "cpu_usage", "cpuUsage", "cpu_load", "cpuload",
            "wifi_onoff_state", "wifi_chip1_ssid1_ssid", "wifi_chip2_ssid1_ssid",
            "wifi_chip1_ssid1_access_sta_num", "wifi_chip2_ssid1_access_sta_num",
            "mwan_wanlan1_wan_ipaddr", "mwan_wanlan1_link_state", "mwan_wanlan1_ipv6_wan_ipaddr",
            "ppp_status", "wan_ipaddr", "ipv6_wan_ipaddr",
            "hardware_version", "wa_inner_version", "device_uptime",
            "flux_realtime_rx_thrpt", "flux_realtime_tx_thrpt", "flux_realtime_time",
            "flux_monthly_rx_bytes", "flux_monthly_tx_bytes",
        ]

        main = {
            field: self._goform_field_cache[field]
            for field in basic_fields
            if field in self._goform_field_cache
        }
        fields_to_fetch = [field for field in basic_fields if field not in main]
        main.update(await self._async_goform_get_fields(fields_to_fetch))
        self._update_sms_encryption_from_device(main)

        for field in self._GOFORM_STATIC_FIELDS:
            value = main.get(field)
            if value not in (None, "", "-", "null"):
                self._goform_field_cache[field] = value

        if not self._goform_has_usable_payload(main):
            raise RuntimeError("GoForm returned no usable payload (session expired or unsupported response)")

        # Query independent special endpoints in parallel.
        lan_resp, sms_cap_resp, sms_msgs_resp = await asyncio.gather(
            self._async_goform_get("lan_station_list"),
            self._async_goform_get("sms_capacity_info"),
            self._async_goform_get(
                "sms_data_total",
                {
                    "page": "0",
                    "data_per_page": "50",
                    "mem_store": "1",
                    "tags": "10",
                    "order_by": "order by id desc",
                },
            ),
        )

        # Build response structure (same as UBUS update)
        netinfo: dict[str, Any] = {
            "network_type": main.get("network_type"),
            "network_provider_fullname": main.get("network_provider_fullname"),
            "signalbar": main.get("network_signalbar"),
            "rmcc": main.get("network_rmcc"),
            "rmnc": main.get("network_rmnc"),
            "nr5g_cell_id": main.get("network_Z5g_CELL_ID"),
            "lte_pci": main.get("lte_pci"),
            "lte_action_channel": main.get("wan_active_channel") or main.get("network_lte_ca_pcell_arfcn"),
            "lte_action_band": main.get("network_lte_ca_pcell_band"),
            "network_lte_ca_pcell_band": main.get("network_lte_ca_pcell_band"),
            "lte_bandwidth": main.get("network_lte_ca_pcell_bandwidth"),
            "lte_rsrp": main.get("network_lte_rsrp"),
            "lte_rsrq": main.get("lte_rsrq"),
            "lte_snr": main.get("lte_snr"),
            "lte_rssi": main.get("lte_rssi"),
            "nr5g_pci": main.get("network_Z5g_PCI"),
            "nr5g_action_band": main.get("nr5g_action_band"),
            "wan_active_band": main.get("wan_active_band"),
            "nr5g_action_channel": main.get("nr5g_action_channel"),
            "nr5g_bandwidth": main.get("nr5g_nsa_bandwidth"),
            "nr5g_rsrp": main.get("Z5g_rsrp"),
            "nr5g_rsrq": main.get("Z5g_rsrq"),
            "nr5g_snr": main.get("Z5g_SINR") or main.get("Z5g_snr"),
            "nr5g_rssi": main.get("Z5g_rssi"),
        }
        wlan: dict[str, Any] = {
            "wifi_onoff": main.get("wifi_onoff_state"),
            "RadioOff": main.get("RadioOff"),
            "main2g_ssid": main.get("wifi_chip1_ssid1_ssid"),
            "main5g_ssid": main.get("wifi_chip2_ssid1_ssid"),
        }
        sim_info: dict[str, Any] = {
            "modem_main_state": main.get("modem_main_state"),
            "5g_modem_temperature": main.get("5g_modem_temperature"),
            "modem_5g_temperature": main.get("modem_5g_temperature"),
            "Z5g_modem_temperature": main.get("Z5g_modem_temperature"),
            "nr5g_modem_temperature": main.get("nr5g_modem_temperature"),
            "nr5g_modem_temp": main.get("nr5g_modem_temp"),
            "modem_temperature": main.get("modem_temperature"),
            "modem_temp": main.get("modem_temp"),
            "pa_temp_level": main.get("pa_temp_level"),
            "pa_temperature_level": main.get("pa_temperature_level"),
            "tj_temp_level": main.get("tj_temp_level"),
            "tj_temperature_level": main.get("tj_temperature_level"),
        }
        thermal: dict[str, Any] = {
            "5g_modem_temperature": main.get("5g_modem_temperature"),
            "modem_5g_temperature": main.get("modem_5g_temperature"),
            "Z5g_modem_temperature": main.get("Z5g_modem_temperature"),
            "nr5g_modem_temperature": main.get("nr5g_modem_temperature"),
            "nr5g_modem_temp": main.get("nr5g_modem_temp"),
            "modem_temperature": main.get("modem_temperature"),
            "modem_temp": main.get("modem_temp"),
            "pa_temp_level": main.get("pa_temp_level"),
            "pa_temperature_level": main.get("pa_temperature_level"),
            "tj_temp_level": main.get("tj_temp_level"),
            "tj_temperature_level": main.get("tj_temperature_level"),
        }
        wan: dict[str, Any] = {
            "mwan_wanlan1_wan_ipaddr": main.get("mwan_wanlan1_wan_ipaddr") or main.get("wan_ipaddr"),
            "mwan_wanlan1_ipv6_wan_ipaddr": main.get("mwan_wanlan1_ipv6_wan_ipaddr") or main.get("ipv6_wan_ipaddr"),
            "mwan_wanlan1_link_state": main.get("mwan_wanlan1_link_state"),
            "current_wan_status": main.get("ppp_status"),
            "real_rx_speed": main.get("flux_realtime_rx_thrpt"),
            "real_tx_speed": main.get("flux_realtime_tx_thrpt"),
            "real_time": main.get("flux_realtime_time"),
        }
        lan_list = lan_resp.get("lan_station_list") if isinstance(lan_resp, dict) else None
        lan_count = len(lan_list) if isinstance(lan_list, list) else 0
        try:
            wifi2g = int(main.get("wifi_chip1_ssid1_access_sta_num") or 0)
        except (TypeError, ValueError):
            wifi2g = 0
        try:
            wifi5g = int(main.get("wifi_chip2_ssid1_access_sta_num") or 0)
        except (TypeError, ValueError):
            wifi5g = 0
        user_list_num: dict[str, Any] = {
            "lan_num": lan_count,
            "wireless_num": wifi2g + wifi5g,
        }
        common_config: dict[str, Any] = {
            "hardware_version": main.get("hardware_version"),
            "wa_inner_version": main.get("wa_inner_version"),
        }
        wwandst: dict[str, Any] = {
            "real_rx_speed": main.get("flux_realtime_rx_thrpt"),
            "real_tx_speed": main.get("flux_realtime_tx_thrpt"),
            "real_time": main.get("flux_realtime_time"),
        }
        wwandst_monthly: dict[str, Any] = {
            "month_rx_bytes": main.get("flux_monthly_rx_bytes"),
            "month_tx_bytes": main.get("flux_monthly_tx_bytes"),
        }
        sms_cap_raw = sms_cap_resp if isinstance(sms_cap_resp, dict) else {}
        try:
            nv_used = (
                int(sms_cap_raw.get("sms_nv_rev_total") or 0)
                + int(sms_cap_raw.get("sms_nv_send_total") or 0)
                + int(sms_cap_raw.get("sms_nv_draftbox_total") or 0)
            )
        except (TypeError, ValueError):
            nv_used = 0
        try:
            unread = (
                int(sms_cap_raw.get("sms_nv_rev_total") or 0)
                + int(sms_cap_raw.get("sms_sim_rev_total") or 0)
            )
        except (TypeError, ValueError):
            unread = 0
        sms_cap_mapped: dict[str, Any] = {
            "sms_nv_total": sms_cap_raw.get("sms_nv_total"),
            "sms_sim_total": sms_cap_raw.get("sms_sim_total"),
            "sms_nvused_total": str(nv_used),
            "sms_dev_unread_num": str(unread),
        }
        raw_messages = sms_msgs_resp.get("messages") if isinstance(sms_msgs_resp, dict) else None
        sms_messages: list[dict[str, Any]] = []
        if isinstance(raw_messages, list):
            sms_messages = [self._parse_sms_message(msg) for msg in raw_messages if isinstance(msg, dict)]

        bands_summary, total_bw_mhz = self._compute_bands_and_bw(netinfo)
        return {
            "netinfo": netinfo,
            "wlan": wlan,
            "wifi_main_2g": {},
            "wifi_main_5g": {},
            "odu_led": {},
            "thermal": thermal,
            "device": {
                "hightemp_datalimit_status": main.get("hightemp_datalimit_status"),
                "cpu_usage": main.get("cpu_usage"),
                "cpuUsage": main.get("cpuUsage"),
                "cpu_load": main.get("cpu_load"),
                "cpuload": main.get("cpuload"),
                "device_uptime": main.get("device_uptime"),
            },
            "sim_info": sim_info,
            "common_config": common_config,
            "wan": wan,
            "user_list_num": user_list_num,
            "wwandst": wwandst,
            "wwaniface": {},
            "wwandst_monthly": wwandst_monthly,
            "sms": {
                "inbox_available": isinstance(raw_messages, list),
                "messages": sms_messages,
                "latest": sms_messages[0] if sms_messages else None,
                "capacity": sms_cap_mapped,
            },
            "bands_summary": bands_summary,
            "total_bw_mhz": total_bw_mhz,
        }

    async def _async_goform_update_fast(self) -> dict[str, Any]:
        """Fetch only fast-changing stats via GoForm API."""
        traffic_fields = ("flux_realtime_rx_thrpt", "flux_realtime_tx_thrpt", "flux_realtime_time")
        cpu_fields = ("cpu_usage", "cpu_load", "cpuload")
        values = await self._async_goform_get_fields(
            [*traffic_fields, "ppp_status", *cpu_fields]
        )
        if not any(values[key] not in (None, "", "-", "null") for key in traffic_fields):
            raise RuntimeError("GoForm fast update returned no usable values")
        return {
            "wan": {
                "current_wan_status": values["ppp_status"],
                "real_time": values["flux_realtime_time"],
            },
            "wwandst": {
                "real_rx_speed": values["flux_realtime_rx_thrpt"],
                "real_tx_speed": values["flux_realtime_tx_thrpt"],
            },
            "device": {key: values[key] for key in cpu_fields},
        }

    async def _async_ensure_logged_in(self, *, force: bool = False) -> None:
        """Ensure we have a valid session (UBUS or GoForm).

        Uses a lock to prevent concurrent logins and avoids repeated logins within the same update cycle.
        """
        async with self._auth_lock:
            if self._auth_failed:
                raise ZteAuthError("The router rejected the password")
            if force:
                self._mark_session_stale()

            if not force and self._logged_in:
                # For UBUS mode also require a session_id
                if self._api_mode != "goform" and not self._session_id:
                    pass  # fall through to login
                else:
                    return

            # Discard the GoForm session so _async_goform_login() starts with a
            # completely fresh cookie jar.  Stale cookies from a previous session
            # prevent a successful re-login after a browser login has invalidated
            # the old session.
            if force and self._goform_session is not None:
                try:
                    await self._goform_session.close()
                except Exception:
                    pass
                self._goform_session = None

            await self.async_init_session()
            try:
                await self.async_login()
            except ZteAuthError:
                self._auth_failed = True
                raise

    # --------------------------------------------------------------------
    # ubus caller with automatic re-login on -32002
    # --------------------------------------------------------------------
    async def async_call_ubus(
        self,
        call: dict,
        session_id: Optional[str] = None,
        *,
        z_mode_override: str | None = None,
        retry_on_access_denied: bool = True,
        retry_on_connreset_104: bool = True,
    ) -> dict:
        """Call ubus. If access denied (-32002), try a re-login and retry once."""

        if self._api_mode == "goform" and not self._session_id:
            _LOGGER.debug(
                "Skipping ubus call in goform mode without ubus session: %s.%s",
                call.get("service"),
                call.get("method"),
            )
            return {
                "success": False,
                "data": None,
                "error": {"message": "ubus_unavailable_in_goform_mode"},
            }

        if session_id is None:
            # Lazily login only when we actually need an authenticated call.
            if not self._session_id or not self._logged_in:
                await self._async_ensure_logged_in()
            session_id = self._session_id

        req = [
            {
                "jsonrpc": "2.0",
                "id": self._next_rpc_id(),
                "method": "call",
                "params": [
                    session_id,
                    call["service"],
                    call["method"],
                    call.get("params", {}) or {},
                ],
            }
        ]

        url = self._ubus_url()
        try:
            service = str(call.get("service") or "")
            method = str(call.get("method") or "")

            _LOGGER.debug("ubus call: service=%s method=%s", service, method)
            headers = dict(self._base_headers)
            # Match WebUI behavior: Z-Mode=1 only for authenticated calls
            if z_mode_override is not None:
                headers["Z-Mode"] = z_mode_override
            elif self._logged_in and self._session_id and session_id != "0" * 32:
                headers["Z-Mode"] = "1"
            else:
                headers["Z-Mode"] = "0"

            # jQuery adds this header; some firmwares are picky for action calls
            headers.setdefault("X-Requested-With", "XMLHttpRequest")

            # WebUI sets Z-Tag to the ubus method name (or UCI config name for uci.get)
            try:
                if service == "uci":
                    ztag = str((call.get("params") or {}).get("config") or "")
                else:
                    ztag = method
                if ztag:
                    headers["Z-Tag"] = ztag
            except Exception:
                pass

            async with self._request(
                self._session, "POST", url,
                data=json.dumps(req, separators=(",", ":")),
                headers=headers,
                timeout=10,
            ) as resp:
                resp.raise_for_status()
                res_list = await resp.json(content_type=None)
        except ZteTlsError:
            raise
        except Exception as exc:
            _LOGGER.warning("HTTP error while calling ubus: %s", type(exc).__name__)

            # Handle TCP reset-by-peer (errno 104) with a single retry
            if retry_on_connreset_104 and self._is_conn_reset_104(exc):
                _LOGGER.warning("Connection reset by peer (104), attempting re-login")

                self._mark_session_stale()

                try:
                    await self._async_ensure_logged_in(force=True)
                except ZteTlsError:
                    raise
                except Exception as exc2:
                    _LOGGER.error("Re-login failed after 104: %s", type(exc2).__name__)
                    return {"success": False, "data": None, "error": {"message": "login_failed"}}

                return await self.async_call_ubus(
                    call,
                    session_id=None,
                    z_mode_override=z_mode_override,
                    retry_on_access_denied=retry_on_access_denied,
                    retry_on_connreset_104=False,
                )

            # Non-104 network error – mark session as stale so the next poll
            # triggers a re-login (e.g. router sent HTML redirect after a browser
            # login invalidated the HA session).
            self._mark_session_stale()
            return {"success": False, "data": None, "error": {"message": type(exc).__name__}}

        if not isinstance(res_list, list) or not res_list or not isinstance(res_list[0], dict):
            _LOGGER.warning("Invalid JSON from ubus – marking session as stale for re-login")
            self._mark_session_stale()
            return {"success": False, "data": None, "error": {"message": "invalid_json"}}

        res0 = res_list[0]

        _LOGGER.debug(
            "ubus response: service=%s method=%s has_error=%s",
            call.get("service"),
            call.get("method"),
            "error" in res0,
        )
        if _LOGGER.isEnabledFor(logging.DEBUG) and service == "zwrt_wms":
            params = call.get("params")
            if method == "zwrt_wms_delete_sms" or (
                method == "zwrt_wms_get_cmd_status"
                and isinstance(params, dict)
                and params.get("sms_cmd") == self._SMS_CMD_DELETE
            ):
                _LOGGER.debug(
                    "SMS delete response: method=%s reply=%s", method, _sms_delete_debug_reply(res0)
                )

        # Error case
        if "error" in res0:
            err = res0["error"]
            code = self._rpc_error_code(err)

            # Access denied → re-login (expected on some firmwares when session expires)
            if code == -32002 and retry_on_access_denied:
                _LOGGER.debug(
                    "ubus access denied: service=%s method=%s code=%s; attempting re-login",
                    call.get("service"),
                    call.get("method"),
                    code,
                )

                # Mark current session as invalid and perform a single forced re-login.
                self._mark_session_stale()

                try:
                    await self._async_ensure_logged_in(force=True)
                except ZteTlsError:
                    raise
                except Exception as exc:
                    _LOGGER.error("Re-login failed: %s", type(exc).__name__)
                    return {"success": False, "data": None, "error": {"message": "login_failed"}}

                return await self.async_call_ubus(
                    call,
                    session_id=None,
                    z_mode_override=z_mode_override,
                    retry_on_access_denied=False,
                    retry_on_connreset_104=retry_on_connreset_104,
                )

            # Non-retryable error (or retry disabled)
            if code == -32002:
                # Avoid log spam: this can happen even after a re-login attempt on some firmwares.
                _LOGGER.debug(
                    "ubus access denied: service=%s method=%s code=%s (no further retry)",
                    call.get("service"),
                    call.get("method"),
                    code,
                )
            else:
                _LOGGER.warning(
                    "ubus error: service=%s method=%s code=%s",
                    call.get("service"),
                    call.get("method"),
                    code,
                )
            return {"success": False, "data": None, "error": err}

        # Normal result
        result = res0.get("result") or []
        if isinstance(result, list) and result and result[0] == 0:
            # Some ubus methods (especially SET/actions) may return only [0] without a payload.
            data = result[1] if len(result) > 1 else None
            return {"success": True, "data": data}

        return {
            "success": False,
            "data": None,
            "error": {"message": "ubus_result_failure", "result": result},
        }


    async def async_call_ubus_batch(
        self,
        calls: list[dict[str, Any]],
        *,
        batch_name: str | None = None,
        z_mode_override: str | None = None,
        retry_on_connreset_104: bool = True,
        retry_on_access_denied: bool = True,
    ) -> list[dict[str, Any]]:
        """Send multiple ubus calls in a single JSON-RPC batch request.

        Returns a list of per-call results in the same order as `calls`, each item:
          {"success": bool, "data": Any, "error": Optional[dict]}

        Note: all calls in a batch share the same ubus session id.
        """

        if not self._session_id or not self._logged_in:
            await self._async_ensure_logged_in()
        session_id = self._session_id

        # Build JSON-RPC batch
        req: list[dict[str, Any]] = []
        id_to_index: dict[int, int] = {}
        for idx, call in enumerate(calls):
            rpc_id = self._next_rpc_id()
            id_to_index[rpc_id] = idx
            req.append(
                {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "method": "call",
                    "params": [
                        session_id,
                        call["service"],
                        call["method"],
                        call.get("params", {}) or {},
                    ],
                }
            )

        url = self._ubus_url()
        try:
            _LOGGER.debug("ubus batch call: name=%s n=%s", batch_name or "-", len(req))
            headers = dict(self._base_headers)
            headers["Z-Mode"] = z_mode_override if z_mode_override is not None else "1"
            headers.setdefault("X-Requested-With", "XMLHttpRequest")
            async with self._request(
                self._session, "POST", url,
                data=json.dumps(req, separators=(",", ":")),
                headers=headers,
                timeout=10,
            ) as resp:
                resp.raise_for_status()
                # Reply bodies can include credentials, messages or identifiers.
                res_list = json.loads(await resp.text())
                # An optional ACL can reject a call even with a valid session.
                if retry_on_access_denied and isinstance(res_list, list):
                    denied = required_ok = required_denied = False
                    for it in res_list:
                        if not isinstance(it, dict) or type(it.get("id")) is not int:
                            continue
                        if (idx := id_to_index.get(it["id"])) is None:
                            continue
                        err = it.get("error")
                        is_denied = isinstance(err, dict) and err.get("code") == -32002
                        denied |= is_denied
                        if not calls[idx].get("optional"):
                            required_denied |= is_denied
                            result = it.get("result")
                            required_ok |= "error" not in it and isinstance(result, list) and result[:1] == [0]

                    if required_denied or (denied and not required_ok):
                        _LOGGER.debug("ubus batch access denied (-32002) detected; re-login and retry once")
                        self._mark_session_stale()
                        await self._async_ensure_logged_in(force=True)
                        return await self.async_call_ubus_batch(
                            calls,
                            batch_name=batch_name,
                            z_mode_override=z_mode_override,
                            retry_on_connreset_104=retry_on_connreset_104,
                            retry_on_access_denied=False,
                        )
        except (ZteAuthError, ZteTlsError):
            raise
        except Exception as exc:
            _LOGGER.warning(
                "Error while calling ubus batch '%s': %s",
                batch_name or "-",
                type(exc).__name__,
            )

            # Handle TCP reset-by-peer (errno 104) with a single retry
            if retry_on_connreset_104 and self._is_conn_reset_104(exc):
                _LOGGER.warning("Connection reset by peer (104) during batch, attempting re-login")
                self._mark_session_stale()
                try:
                    await self._async_ensure_logged_in(force=True)
                except (ZteAuthError, ZteTlsError):
                    raise
                except Exception as exc2:
                    _LOGGER.error("Re-login failed after 104 during batch: %s", type(exc2).__name__)
                    return [{"success": False, "data": None, "error": {"message": "login_failed"}} for _ in calls]
                return await self.async_call_ubus_batch(
                    calls,
                    batch_name=batch_name,
                    z_mode_override=z_mode_override,
                    retry_on_connreset_104=False,
                    retry_on_access_denied=retry_on_access_denied,
                )

            # Non-104 network error – mark session as stale so the next poll
            # triggers a re-login (e.g. router sent HTML redirect after a browser
            # login invalidated the HA session).
            self._mark_session_stale()
            return [{"success": False, "data": None, "error": {"message": type(exc).__name__}} for _ in calls]

        if not isinstance(res_list, list):
            _LOGGER.warning("Invalid JSON from ubus batch – marking session as stale for re-login")
            self._mark_session_stale()
            return [{"success": False, "data": None, "error": {"message": "invalid_json"}} for _ in calls]

        # Prepare output list
        out: list[dict[str, Any]] = [{"success": False, "data": None, "error": None} for _ in calls]

        for item in res_list:
            if not isinstance(item, dict):
                continue
            rpc_id = item.get("id")
            if type(rpc_id) is not int or rpc_id not in id_to_index:
                continue
            idx = id_to_index[rpc_id]

            if "error" in item:
                out[idx] = {"success": False, "data": None, "error": item.get("error")}
                continue

            result = item.get("result") or []
            if isinstance(result, list) and result and result[0] == 0:
                # Some ubus methods return only [0] (no payload) on success.
                data = result[1] if len(result) > 1 else None
                out[idx] = {"success": True, "data": data, "error": None}
            else:
                error = {"message": "nonzero_result"}
                if isinstance(result, list) and result and type(result[0]) is int:
                    error["ubus_status"] = result[0]
                out[idx] = {"success": False, "data": None, "error": error}

        _LOGGER.debug("ubus batch response: name=%s successful=%s/%s",
                      batch_name or "-", sum(item["success"] for item in out), len(out))
        return out

    @staticmethod
    def _rpc_error_code(error: Any) -> int | None:
        code = error.get("code") if isinstance(error, dict) else None
        return code if type(code) is int else None

    @staticmethod
    def _read_payload(result: dict[str, Any]) -> dict[str, Any]:
        data = result.get("data")
        return data if result.get("success") and isinstance(data, dict) else {}

    @classmethod
    def _read_uci_values(cls, result: dict[str, Any]) -> dict[str, Any]:
        values = cls._read_payload(result).get("values")
        return values if isinstance(values, dict) else {}

    @staticmethod
    def _batch_call_name(call: dict[str, Any]) -> str:
        name = f"{call['service']}.{call['method']}"
        if name == "uci.get":
            params = call.get("params") or {}
            scope = ", ".join(f"{key}={params[key]}" for key in ("config", "section") if key in params)
            if scope:
                name = f"{name}({scope})"
        return name

    @staticmethod
    def _log_batch_failures(
        batch_name: str,
        calls: list[dict[str, Any]],
        results: list[dict[str, Any]],
    ) -> None:
        """Log failed calls in a named batch without aborting the whole update."""
        required: list[str] = []
        optional: list[str] = []
        for call, result in zip(calls, results, strict=False):
            if result.get("success"):
                continue
            name = ZteRouterApi._batch_call_name(call)
            error = result.get("error")
            if isinstance(error, dict):
                for key in ("code", "ubus_status"):
                    if type(code := error.get(key)) is int:
                        name += f" [{key}={code}]"
            (optional if call.get("optional") else required).append(name)

        if required:
            _LOGGER.warning(
                "ubus batch '%s' had failed calls: %s",
                batch_name,
                ", ".join(required),
            )
        if optional:
            _LOGGER.debug(
                "ubus batch '%s' had failed optional calls: %s",
                batch_name,
                ", ".join(optional),
            )

    async def _async_read_poll_batch(
        self, batch_name: str, calls: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Back off unsupported optional reads while preserving response positions."""
        now = time.monotonic()
        active = []
        slots = []
        results = [{"success": False, "data": None, "error": None} for _ in calls]
        for idx, call in enumerate(calls):
            if call.get("optional") and self._optional_ubus_retry_at.get(self._batch_call_name(call), 0) > now:
                continue
            active.append(call)
            slots.append(idx)
        if not active:
            return results

        responses = await self.async_call_ubus_batch(active, batch_name=batch_name)
        self._log_batch_failures(batch_name, active, responses)
        for idx, call, response in zip(slots, active, responses, strict=True):
            results[idx] = response
            if not call.get("optional"):
                continue
            name = self._batch_call_name(call)
            error = response.get("error")
            # Only explicit method/object/not-supported statuses imply a capability
            # issue. Authorization, timeouts and incomplete replies remain retryable.
            if not response.get("success") and isinstance(error, dict) and (
                error.get("code") in (-32601, -32000)
                or error.get("ubus_status") in (3, 4, 8)
            ):
                self._optional_ubus_retry_at[name] = now + self._OPTIONAL_UBUS_RETRY_SECONDS
            else:
                self._optional_ubus_retry_at.pop(name, None)
        return results
    
    def build_ubus_call(
        self,
        service: str,
        method: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build a ubus call dict in the format expected by `async_call_ubus`."""
        return {
            "service": service,
            "method": method,
            "params": params or {},
        }


    async def async_execute_ubus_action(
        self,
        call: dict[str, Any],
        *,
        success_key: str | None = None,
        success_values: set[str] | None = None,
        z_mode_override: str | None = None,
    ) -> bool:
        """Execute an action-style ubus call and return True if it succeeded.

        Intended for HA Buttons/Services (reboot, poweroff, factory reset, start update, etc.).

        If `success_key` is provided, we additionally check the returned payload
        (e.g. {"result": "success"}).
        """
        async with self._request_lock:
            return await self._async_execute_ubus_action_locked(
                call,
                success_key=success_key,
                success_values=success_values,
                z_mode_override=z_mode_override,
            )

    async def _async_execute_ubus_action_locked(
        self,
        call: dict[str, Any],
        *,
        success_key: str | None = None,
        success_values: set[str] | None = None,
        z_mode_override: str | None = None,
    ) -> bool:
        """Execute an action while the shared router request lock is held."""
        res = await self.async_call_ubus(call, z_mode_override=z_mode_override)
        if not res.get("success"):
            _LOGGER.warning(
                "ZTE action ubus failed: service=%s method=%s code=%s",
                call.get("service"),
                call.get("method"),
                self._rpc_error_code(res.get("error")),
            )
            return False

        if success_key is None:
            data = res.get("data")
            if isinstance(data, dict) and "result" in data:
                result = str(data.get("result")).lower()
                if result in {"failure", "fail", "false"}:
                    _LOGGER.warning(
                        "ZTE action returned failure: service=%s method=%s",
                        call.get("service"),
                        call.get("method"),
                    )
                    return False
            return True

        data = res.get("data") or {}
        v = data.get(success_key)
        if v is None:
            return False

        if success_values is None:
            return bool(v)

        return str(v) in success_values


    async def async_execute_action_def(self, action: dict[str, Any]) -> bool:
        """Execute an action definition.

        Expected shape:
        {
            "service": "...",
            "method": "...",
            "params": {...},               # optional
            "success_key": "result",       # optional
            "success_values": ["success"], # optional (list/tuple/set)
            "force_relogin": true          # optional, defaults to false
        }
        """
        service = action.get("service")
        method = action.get("method")
        if not service or not method:
            _LOGGER.warning("Invalid action definition: missing service/method")
            return False

        params = action.get("params")
        if params is not None and not isinstance(params, dict):
            _LOGGER.warning("Invalid action definition: params must be a dict")
            return False

        call = self.build_ubus_call(service, method, params)

        success_key = action.get("success_key")

        success_values = action.get("success_values")
        if success_values is not None:
            if isinstance(success_values, (list, tuple, set)):
                success_values = {str(x) for x in success_values}
            else:
                _LOGGER.warning("Invalid action definition: success_values must be list/tuple/set")
                success_values = None

        async with self._request_lock:
            if action.get("force_relogin", False):
                try:
                    await self._async_ensure_logged_in(force=True)
                except Exception as exc:
                    _LOGGER.warning(
                        "ZTE action re-login failed before write: service=%s method=%s error=%s",
                        service,
                        method,
                        type(exc).__name__,
                    )
                    return False

            return await self._async_execute_ubus_action_locked(
                call,
                success_key=success_key,
                success_values=success_values,
                z_mode_override=action.get("z_mode_override"),
            )

    @staticmethod
    def firmware_update_action(info: dict[str, Any]) -> dict[str, Any] | None:
        """Choose only WebUI-defined update actions for explicitly ready states."""
        upgrade = str(info.get("current_upgrade_state") or "").strip()
        if upgrade == "download_completed":
            return {"service": "zwrt_fota_res.api", "method": "start_update",
                    "params": {"moduleName": "zte_web"}}
        available = str(info.get("new_version_state") or "").strip() in {
            "1", "version_has_new_critical_software", "version_has_new_optional_software",
        }
        if available and upgrade in {"", "idle", "fota_idle", "upgrade_pack_redownload"}:
            return {"service": "zwrt_zte_dm", "method": "confirm_download", "params": {}}
        return None

    async def _async_firmware_command_locked(self, call: dict[str, Any]) -> bool:
        """Never replay an update command after an ambiguous transport failure."""
        result = await self.async_call_ubus(call, retry_on_connreset_104=False)
        if not result.get("success"):
            _LOGGER.warning("Firmware command %s failed (code=%s)", call["method"],
                            self._rpc_error_code(result.get("error")))
            return False
        data = result.get("data")
        if isinstance(data, dict) and "result" in data:
            return str(data["result"]).lower() in {"0", "success", "true"}
        return data is None or isinstance(data, dict)

    async def async_check_firmware_update(self) -> bool:
        """Request a version check only; never approve a download or installation."""
        async with self._request_lock:
            await self._async_ensure_logged_in()
            if self._api_mode != "ubus":
                raise ValueError("Manual firmware checks are not supported by this router API")
            return await self._async_firmware_command_locked(
                self.build_ubus_call("zwrt_zte_dm", "check_new_version")
            )

    async def async_start_firmware_update(self) -> bool:
        """Start only on an explicit user request after rechecking current state."""
        async with self._request_lock:
            await self._async_ensure_logged_in()
            if self._api_mode != "ubus":
                raise ValueError("Firmware installation is not supported by this router API")
            result = await self.async_call_ubus(
                self.build_ubus_call("zwrt_zte_dm", "get_update_info"), z_mode_override="0"
            )
            info = result.get("data")
            if not result.get("success") or not isinstance(info, dict):
                raise ValueError("Cannot verify firmware update status; no update started")
            call = self.firmware_update_action(info)
            if call is None:
                raise ValueError("No firmware update is ready, or an update is already in progress")
            return await self._async_firmware_command_locked(call)

    async def async_update_fast(self) -> dict[str, Any] | None:
        """Fetch fast-changing stats (WAN rates/time/counters + CPU/RAM usage).

        Keeps the payload small and avoids polling heavy endpoints at high frequency.
        Returns a partial data dict containing at least:
          - "wan": router_get_status payload
          - "wwandst": get_wwandst(type=4) payload (for real_time on firmwares that omit it in router_get_status)
          - "device": get_device_info(cpuinfo, meminfo) payload
        """
        async with self._request_lock:
            return await self._async_update_fast_locked()

    async def _async_update_fast_locked(self) -> dict[str, Any] | None:
        """Fetch fast data while the shared router request lock is held."""
        # Ensure we have an authenticated session.
        if not self._logged_in:
            await self._async_ensure_logged_in()

        if self._api_mode == "goform":
            try:
                return await self._async_goform_update_fast()
            except ZteTlsError:
                raise
            except Exception as exc:
                _LOGGER.warning("GoForm fast update failed, retrying with re-login: %s", exc)
                self._mark_session_stale()
                await self._async_ensure_logged_in(force=True)
                return await self._async_goform_update_fast()

        batch_calls = [
            {"service": "zwrt_router.api", "method": "router_get_status"},
            {
                "service": "zwrt_data",
                "method": "get_wwandst",
                "params": {"source_module": "web", "cid": 1, "type": 4},
            },
            {
                "service": "zwrt_mc.device.manager",
                "method": "get_device_info",
                "params": {"deviceInfoList": ["cpuinfo", "meminfo"]},
                "optional": True,
            },
        ]

        results = await self.async_call_ubus_batch(batch_calls)
        if not isinstance(results, list) or len(results) != 3:
            return None

        data = {
            key: self._read_payload(result)
            for key, result in zip(("wan", "wwandst", "device"), results, strict=True)
        }
        return data if any(data.values()) else None



    # --------------------------------------------------------------------
    # Public API used by the HA DataUpdateCoordinator
    # --------------------------------------------------------------------
    @staticmethod
    def normalize_client_mac(value: Any) -> str | None:
        """Normalize unicast MAC addresses, including private/randomized ones."""
        if not isinstance(value, str):
            return None
        compact = re.sub(r"[:.\-]", "", value.strip()).lower()
        if not re.fullmatch(r"[0-9a-f]{12}", compact):
            return None
        if compact == "0" * 12 or int(compact[:2], 16) & 1:
            return None
        return ":".join(compact[i:i + 2] for i in range(0, 12, 2))

    @staticmethod
    def _normalize_network_client(row: Any) -> dict[str, Any] | None:
        if not isinstance(row, dict):
            return None
        mac = ZteRouterApi.normalize_client_mac(row.get("mac_address"))
        if mac is None:
            return None

        def text(field: str) -> str | None:
            value = row.get(field)
            if isinstance(value, str):
                return value.strip()[:255] or None
            return None

        def address(field: str, version: int) -> str | None:
            try:
                value = ipaddress.ip_address(text(field) or "")
                return str(value) if value.version == version and not value.is_unspecified else None
            except ValueError:
                return None

        return {"mac_address": mac, "hostname": text("hostname"),
                "ip_address": address("ip_address", 4), "ipv6_address": address("ipv6_address", 6),
                "interface_type": str(row["interface_type"]) if isinstance(row.get("interface_type"), int)
                                  else text("interface_type")}

    @classmethod
    def _network_client_counts(cls, data: Any) -> tuple[int, int, int] | None:
        if not isinstance(data, dict):
            return None
        values = []
        for field in ("access_total_num", "wireless_num", "lan_num"):
            value = data.get(field)
            if isinstance(value, bool) or not re.fullmatch(r"[0-9]+", str(value)):
                return None
            values.append(int(value))
        total, wireless, lan = values
        return (total, wireless, lan) if max(wireless, lan) <= total <= cls._MAX_WIFI_CLIENTS else None

    async def _async_read_network_clients_locked(self, initial_counts: Any) -> dict[str, Any] | None:
        """Read both active client lists; partial snapshots only prove presence."""
        counts = self._network_client_counts(initial_counts)
        if self._api_mode != "ubus" or counts is None:
            return None
        total, wireless, lan = counts
        # Match the WebUI's total-count pagination, then verify the WLAN count.
        calls = [self.build_ubus_call("zwrt_router.api", "router_wireless_access_list", {
            "start_id": start, "end_id": start + self._WIFI_CLIENT_PAGE_SIZE - 1,
        }) for start in range(1, total + 1, self._WIFI_CLIENT_PAGE_SIZE)] if wireless else []
        wifi_pages = len(calls)
        if lan:
            calls.append(self.build_ubus_call("zwrt_router.api", "router_lan_access_list"))
        calls.append(self.build_ubus_call("zwrt_router.api", "router_get_user_list_num"))
        results = await self.async_call_ubus_batch(
            calls, batch_name="network_clients", z_mode_override="0",
            retry_on_access_denied=False,
        )
        if len(results) != len(calls) or not results[-1].get("success"):
            return None
        final_counts = self._network_client_counts(results[-1].get("data"))
        if final_counts != counts:
            return None
        def collect(pages: list[dict[str, Any]], key: str, expected: int,
                    page_limit: int) -> dict[str, dict[str, Any]] | None:
            clients = {}
            for result in pages:
                payload = result.get("data")
                rows = payload.get(key) if isinstance(payload, dict) else None
                if not result.get("success") or not isinstance(rows, list) or len(rows) > page_limit:
                    return None
                for row in rows:
                    client = self._normalize_network_client(row)
                    if client is None:
                        return None
                    clients[client["mac_address"]] = client
            return clients if len(clients) == expected else None

        wifi_clients = collect(results[:wifi_pages], "wireless_access_list_info",
                               wireless, self._WIFI_CLIENT_PAGE_SIZE)
        lan_clients = collect(results[wifi_pages:-1], "lan_access_list_info",
                              lan, self._MAX_WIFI_CLIENTS)
        if wifi_clients is None and lan_clients is None:
            return None
        complete = wifi_clients is not None and lan_clients is not None
        clients: dict[str, dict[str, Any]] = {}
        for connection, source in (("wifi", wifi_clients), ("lan", lan_clients)):
            for mac, metadata in (source or {}).items():
                if mac not in clients:
                    clients[mac] = {**metadata, "connection_types": [connection]}
                else:
                    # A MAC can occur in both lists during a connection handover.
                    clients[mac]["connection_types"].append(connection)
                    for key, value in metadata.items():
                        if clients[mac].get(key) is None:
                            clients[mac][key] = value
                clients[mac]["connection_type"] = "+".join(clients[mac]["connection_types"])
        _LOGGER.debug("Read network client snapshot: count=%s complete=%s", len(clients), complete)
        return {"clients": clients, "complete": complete, "observed_at": datetime.now(timezone.utc)}

    async def async_update_all(self) -> dict[str, Any] | None:
        """Fetch all relevant router data for Home Assistant in one go."""
        async with self._request_lock:
            return await self._async_update_all_locked()

    async def _async_update_all_locked(self) -> dict[str, Any] | None:
        """Fetch all data while the shared router request lock is held."""
        if not self._logged_in:
            await self._async_ensure_logged_in()

        if self._api_mode == "goform":
            try:
                return await self._async_goform_update_all()
            except ZteTlsError:
                raise
            except Exception as exc:
                _LOGGER.warning("GoForm full update failed, retrying with re-login: %s", exc)
                self._mark_session_stale()
                await self._async_ensure_logged_in(force=True)
                return await self._async_goform_update_all()

        core_batch_calls = [
            {"service": "zte_nwinfo_api", "method": "nwinfo_get_netinfo"},
            {"service": "zwrt_wlan", "method": "report", "optional": True},
            {
                "service": "uci", "method": "get", "optional": True,
                "params": {"config": "wireless", "section": "zte_mbb"},
            },
            {"service": "zwrt_bsp.thermal", "method": "get_cpu_temp"},
            {"service": "zwrt_mc.device.manager", "method": "get_device_info"},
            {"service": "zwrt_zte_mdm.api", "method": "get_sim_info"},
            {"service": "zwrt_router.api", "method": "router_get_status"},
            {"service": "zwrt_router.api", "method": "router_get_user_list_num"},
            {
                "service": "uci", "method": "get", "optional": True,
                "params": {"config": "zwrt_common_info", "section": "common_config"},
            },
            {"service": "zwrt_led", "method": "get_ODU_switch_state", "optional": True, "params": {}},
            {
                "service": "uci", "method": "get", "optional": True,
                "params": {"config": "wireless", "section": "main_2g"},
            },
            {
                "service": "uci", "method": "get", "optional": True,
                "params": {"config": "wireless", "section": "main_5g"},
            },
            {
                "service": "zwrt_data",
                "method": "get_wwandst",
                "params": {"source_module": "web", "cid": 1, "type": 4},
            },
            {
                "service": "zwrt_data",
                "method": "get_wwaniface",
                "params": {"source_module": "web", "cid": 1},
            },
        ]
        monthly_batch_calls = [
            {
                "service": "zwrt_data",
                "method": "get_wwandst",
                "params": {"source_module": "web", "cid": 1, "type": 2},
            },
            self.build_ubus_call("zwrt_data", "get_wwandst_monthlimit", {
                "source_module": "web", "cid": 1,
            }),
            self.build_ubus_call("zwrt_data", "get_wwandst_clearday", {
                "source_module": "web", "cid": 1,
            }),
        ]
        sms_batch_calls = [
            {
                "service": "zwrt_wms",
                "method": "zte_libwms_get_sms_data",
                "params": {
                    "page": 0,
                    "data_per_page": 500,
                    "mem_store": 1,
                    "tags": 10,
                    "order_by": "order by id desc",
                },
            },
            {
                "service": "zwrt_wms",
                "method": "zwrt_wms_get_wms_capacity",
                "params": {},
            },
        ]

        core_results = await self._async_read_poll_batch("core", core_batch_calls)
        monthly_results = await self.async_call_ubus_batch(monthly_batch_calls, batch_name="monthly")
        metadata_results = await self.async_call_ubus_batch(
            [
                self.build_ubus_call("zwrt_zte_dm", "get_update_info"),
                self.build_ubus_call("uci", "get", {
                    "config": "zwrt_zte_topsw_gnss_gen", "section": "INFO",
                }),
            ],
            batch_name="firmware_gnss",
            z_mode_override="0",
            retry_on_access_denied=False,
        )
        firmware_res, gnss_res = metadata_results
        firmware = self._read_payload(firmware_res) or None
        gnss = self._read_uci_values(gnss_res)
        # SMS reads need Z-Mode=0 on this firmware.
        sms_results = await self.async_call_ubus_batch(
            sms_batch_calls,
            batch_name="sms",
            z_mode_override="0",
        )

        self._log_batch_failures("monthly", monthly_batch_calls, monthly_results)
        self._log_batch_failures("sms", sms_batch_calls, sms_results)

        if not any(self._read_payload(result) for result in
                   (*core_results, *monthly_results, *metadata_results, *sms_results)):
            return None

        wwandst_monthly_res, monthlimit_res, clearday_res = monthly_results
        data_limit = self._read_payload(monthlimit_res)
        traffic_reset = self._read_payload(clearday_res)

        results = [*core_results, wwandst_monthly_res, *sms_results]
        (
            netinfo_res,
            wlan_res,
            wifi_module_res,
            temp_res,
            dev_res,
            sim_info_res,
            wan_res,
            user_list_num_res,
            uci_common_res,
            odu_led_res,
            uci_wifi_2g_res,
            uci_wifi_5g_res,
            wwandst_res,
            wwaniface_res,
            wwandst_monthly_res,
            sms_res,
            sms_capacity_res,
        ) = results

        wan = self._read_payload(wan_res)
        sim_info = self._read_payload(sim_info_res)
        user_list_num = self._read_payload(user_list_num_res)
        network_clients = None
        if self.track_clients:
            try:
                network_clients = await self._async_read_network_clients_locked(
                    user_list_num if user_list_num_res.get("success") else None
                )
            except ZteTlsError:
                raise
            except Exception:
                # Client tracking is optional; do not fail unrelated sensors/SMS.
                _LOGGER.debug("Network client snapshot unavailable")
            snapshot_ok = network_clients is not None and network_clients.get("complete", True)
            if not snapshot_ok and self._client_snapshot_ok is not False:
                _LOGGER.warning("Network client tracking incomplete: missing clients cannot be confirmed absent")
            elif snapshot_ok and self._client_snapshot_ok is False:
                _LOGGER.info("Network client tracking recovered")
            self._client_snapshot_ok = snapshot_ok
        common_config = self._read_uci_values(uci_common_res)
        device = self._read_payload(dev_res)
        self._update_sms_encryption_from_device(common_config, device)
        odu_led = self._read_payload(odu_led_res)
        wifi_module = self._read_uci_values(wifi_module_res)
        wifi_main_2g = self._read_uci_values(uci_wifi_2g_res)
        wifi_main_5g = self._read_uci_values(uci_wifi_5g_res)
        wwandst = self._read_payload(wwandst_res)
        wwaniface = self._read_payload(wwaniface_res)
        wwandst_monthly = self._read_payload(wwandst_monthly_res)
        sms_capacity = self._normalize_sms_capacity(self._read_payload(sms_capacity_res))
        raw_messages = self._read_payload(sms_res).get("messages")
        sms_messages: list[dict[str, Any]] = []
        if isinstance(raw_messages, list):
            for msg in raw_messages:
                if not isinstance(msg, dict):
                    continue
                sms_messages.append(self._parse_sms_message(msg))

        netinfo = self._read_payload(netinfo_res)
        bands_summary, total_bw_mhz = self._compute_bands_and_bw(netinfo)

        wlan = self._read_payload(wlan_res)
        # A missing report alone does not rule out WLAN on other firmwares.
        # A zero client count alone also means nothing when the radio is idle.
        wifi_unavailable = (
            "zwrt_wlan.report" in self._optional_ubus_retry_at
            and str(user_list_num.get("wireless_num")) == "0"
            and all(res.get("success") for res in (wifi_module_res, uci_wifi_2g_res, uci_wifi_5g_res))
            and not (wlan or wifi_module or wifi_main_2g or wifi_main_5g)
        )

        return {
            "netinfo": netinfo,
            "wlan": wlan,
            "wifi_available": not wifi_unavailable,
            "wifi_module": wifi_module,
            "wifi_main_2g": wifi_main_2g,
            "wifi_main_5g": wifi_main_5g,
            "odu_led": odu_led,
            "thermal": self._read_payload(temp_res) or None,
            "device": device or None,
            "sim_info": sim_info,
            "common_config": common_config,
            "wan": wan,
            "user_list_num": user_list_num,
            "network_clients": network_clients,
            "wwandst": wwandst,
            "wwaniface": wwaniface,
            "wwandst_monthly": wwandst_monthly,
            "data_limit": data_limit,
            "traffic_reset": traffic_reset,
            "firmware": firmware,
            "gnss": gnss,
            "sms": {
                "inbox_available": isinstance(raw_messages, list),
                "messages": sms_messages,
                "latest": sms_messages[0] if sms_messages else None,
                "capacity": sms_capacity,
            },
            # derived fields
            "bands_summary": bands_summary,
            "total_bw_mhz": total_bw_mhz,
        }
    # --------------------------------------------------------------------
    # Cell lock helpers (4G / 5G)
    # --------------------------------------------------------------------

    _LTE_CELL_UNLOCKED = "0,0"
    _NR_CELL_UNLOCKED = "0,0,0"

    @staticmethod
    def _norm_cell_lock_str(value: Any) -> str:
        """Normalize a lock string returned by the router."""
        if value is None:
            return ""
        s = str(value).strip()
        # Some firmwares may return whitespace or trailing separators
        s = s.strip(";")
        return s

    @classmethod
    def get_4g_cell_lock_value(cls, netinfo: dict[str, Any] | None) -> str:
        """Return the raw LTE cell lock string (e.g. '123,1300') or '0,0' if unknown."""
        if not netinfo:
            return cls._LTE_CELL_UNLOCKED
        s = cls._norm_cell_lock_str(netinfo.get("lock_lte_cell"))
        return s or cls._LTE_CELL_UNLOCKED

    @classmethod
    def get_5g_cell_lock_value(cls, netinfo: dict[str, Any] | None) -> str:
        """Return the raw NR cell lock string (e.g. '12,630000,78') or '0,0,0' if unknown."""
        if not netinfo:
            return cls._NR_CELL_UNLOCKED
        s = cls._norm_cell_lock_str(netinfo.get("lock_nr_cell"))
        return s or cls._NR_CELL_UNLOCKED

    @classmethod
    def suggest_4g_cell_lock_text(cls, netinfo: dict[str, Any] | None) -> str:
        """Suggest a lock text 'PCI,EARFCN'.

        Preference order:
        1) If a LTE lock is already configured (lock_lte_cell not '0,0'), return that.
        2) Otherwise, suggest the currently serving LTE cell (lte_pci + lte_action_channel).
        """
        if not netinfo:
            return ""

        cur_lock = cls._norm_cell_lock_str(netinfo.get("lock_lte_cell"))
        if cur_lock and cur_lock != cls._LTE_CELL_UNLOCKED:
            return cur_lock

        pci = netinfo.get("lte_pci")
        earfcn = netinfo.get("lte_action_channel")
        try:
            if pci is None or earfcn is None:
                return ""
            return f"{int(pci)},{int(earfcn)}"
        except (TypeError, ValueError):
            return ""

    @classmethod
    def suggest_5g_cell_lock_text(cls, netinfo: dict[str, Any] | None) -> str:
        """Suggest a lock text 'PCI,ARFCN,BAND'.

        Preference order:
        1) If a NR lock is already configured (lock_nr_cell not '0,0,0'), return that.
        2) Otherwise, suggest the currently serving NR cell (nr5g_pci + nr5g_action_channel + band).
        """
        if not netinfo:
            return ""

        cur_lock = cls._norm_cell_lock_str(netinfo.get("lock_nr_cell"))
        if cur_lock and cur_lock != cls._NR_CELL_UNLOCKED:
            return cur_lock

        pci = netinfo.get("nr5g_pci")
        arfcn = netinfo.get("nr5g_action_channel")

        # Band can come as 'n78' or similar
        band_raw = netinfo.get("nr5g_action_band")
        band: int | None = None
        if band_raw:
            try:
                band = int(str(band_raw).strip().lower().lstrip("n"))
            except (TypeError, ValueError):
                band = None

        # If band is missing, try to infer from ARFCN (subset mapping)
        if band is None:
            try:
                if arfcn is not None:
                    band = cls._convert_nr_arfcn_to_band(int(arfcn))
            except Exception:
                band = None

        try:
            if pci is None or arfcn is None or band is None:
                return ""
            return f"{int(pci)},{int(arfcn)},{int(band)}"
        except (TypeError, ValueError):
            return ""
    @classmethod
    def is_4g_cell_lock_active(cls, netinfo: dict[str, Any] | None) -> bool:
        """Return True if LTE cell lock is active according to netinfo."""
        if not netinfo:
            return False
        s = cls._norm_cell_lock_str(netinfo.get("lock_lte_cell"))
        return bool(s) and s != cls._LTE_CELL_UNLOCKED

    @classmethod
    def is_5g_cell_lock_active(cls, netinfo: dict[str, Any] | None) -> bool:
        """Return True if NR cell lock is active according to netinfo."""
        if not netinfo:
            return False
        s = cls._norm_cell_lock_str(netinfo.get("lock_nr_cell"))
        return bool(s) and s != cls._NR_CELL_UNLOCKED

    @staticmethod
    def parse_4g_cell_lock_input(text: str) -> tuple[int, int]:
        """Parse 'PCI,EARFCN' into integers. Raises ValueError on invalid input."""
        if text is None:
            raise ValueError("empty")
        parts = [p.strip() for p in str(text).split(",")]
        if len(parts) != 2:
            raise ValueError("expected format: PCI,EARFCN")
        pci = int(parts[0])
        earfcn = int(parts[1])
        if pci < 0 or pci > 503:
            raise ValueError("LTE PCI out of range (0..503)")
        if earfcn < 0:
            raise ValueError("LTE EARFCN must be >= 0")
        return pci, earfcn

    @staticmethod
    def parse_5g_cell_lock_input(text: str) -> tuple[int, int, int]:
        """Parse 'PCI,ARFCN,BAND' into integers. Raises ValueError on invalid input."""
        if text is None:
            raise ValueError("empty")
        parts = [p.strip() for p in str(text).split(",")]
        if len(parts) != 3:
            raise ValueError("expected format: PCI,ARFCN,BAND")
        pci = int(parts[0])
        arfcn = int(parts[1])
        band = int(parts[2])
        if pci < 0 or pci > 1007:
            raise ValueError("NR PCI out of range (0..1007)")
        if arfcn < 0:
            raise ValueError("NR ARFCN must be >= 0")
        if band < 0:
            raise ValueError("NR band must be >= 0")
        return pci, arfcn, band

    async def async_lock_4g_cell(self, pci: int, earfcn: int) -> bool:
        """Lock LTE cell by PCI+EARFCN."""
        call = self.build_ubus_call(
            "zte_nwinfo_api",
            "nwinfo_lock_lte_cell",
            {
                "lock_lte_pci": str(int(pci)),
                "lock_lte_earfcn": str(int(earfcn)),
            },
        )
        return await self.async_execute_ubus_action(call)

    async def async_unlock_4g_cell(self) -> bool:
        """Disable LTE cell lock (sets 0,0)."""
        return await self.async_lock_4g_cell(0, 0)

    async def async_lock_5g_cell(self, pci: int, arfcn: int, band: int) -> bool:
        """Lock NR (5G) cell by PCI+ARFCN+Band."""
        call = self.build_ubus_call(
            "zte_nwinfo_api",
            "nwinfo_lock_nr_cell",
            {
                "lock_nr_pci": str(int(pci)),
                "lock_nr_earfcn": str(int(arfcn)),
                "lock_nr_cell_band": str(int(band)),
            },
        )
        return await self.async_execute_ubus_action(call)

    async def async_unlock_5g_cell(self) -> bool:
        """Disable NR (5G) cell lock (sets 0,0,0)."""
        return await self.async_lock_5g_cell(0, 0, 0)

    async def async_set_4g_cell_lock_from_text(self, value: str) -> bool:
        """Set LTE cell lock from UI text 'PCI,EARFCN'."""
        pci, earfcn = self.parse_4g_cell_lock_input(value)
        return await self.async_lock_4g_cell(pci, earfcn)

    async def async_set_5g_cell_lock_from_text(self, value: str) -> bool:
        """Set NR cell lock from UI text 'PCI,ARFCN,BAND'."""
        pci, arfcn, band = self.parse_5g_cell_lock_input(value)
        return await self.async_lock_5g_cell(pci, arfcn, band)

    async def async_set_4g_cell_lock_enabled(self, enabled: bool, *, value: str | None = None) -> bool:
        """Convenience for HA switch: enable uses `value`, disable sets 0,0."""
        if not enabled:
            return await self.async_unlock_4g_cell()
        if not value:
            raise ValueError("Missing value for enabling 4G cell lock")
        return await self.async_set_4g_cell_lock_from_text(value)

    async def async_send_sms(self, number: str, message: str, *, sms_id: str = "0") -> bool:
        """Send SMS and wait for command status completion."""
        async with self._request_lock:
            return await self._async_send_sms_locked(number, message, sms_id=sms_id)

    async def _async_send_sms_locked(
        self,
        number: str,
        message: str,
        *,
        sms_id: str = "0",
        retry_on_access_denied: bool = True,
    ) -> bool:
        """Send SMS while the shared router request lock is held."""
        await self._async_ensure_logged_in()
        payload = {
            "number": self._encrypt_sms_field(number),
            "sms_time": self._build_sms_time_string(),
            "message_body": self._encrypt_sms_field(self._encode_sms_message(message)),
            "id": str(sms_id),
            "encode_type": self._get_sms_encode_type(message),
        }

        send_call = self.build_ubus_call("zwrt_wms", "zte_libwms_send_sms", payload)
        # A login rotates the encryption key. Rebuild instead of replaying the
        # ciphertext, and never resend after an ambiguous transport failure.
        send_res = await self.async_call_ubus(
            send_call, retry_on_access_denied=False, retry_on_connreset_104=False
        )
        if not send_res.get("success"):
            error = send_res.get("error") or {}
            if retry_on_access_denied and error.get("code") == -32002:
                await self._async_ensure_logged_in(force=True)
                return await self._async_send_sms_locked(
                    number, message, sms_id=sms_id, retry_on_access_denied=False
                )
            return False

        await asyncio.sleep(1)
        return await self._async_wait_sms_command(self._SMS_CMD_SEND)

    async def async_delete_sms(self, sms_id: str | int) -> bool:
        """Delete exactly one SMS using the WebUI's UBUS delete command."""
        message_id = normalize_sms_id(sms_id)
        async with self._request_lock:
            await self._async_ensure_logged_in()
            if self._api_mode != "ubus":
                raise ZteSmsDeleteUnsupported("Deleting SMS requires UBUS")

            # The router accepts a semicolon-terminated list. Supply one ID
            # and never replay a destructive write after a connection reset.
            call = self.build_ubus_call("zwrt_wms", "zwrt_wms_delete_sms", {"id": f"{message_id};"})
            response = await self.async_call_ubus(call, retry_on_connreset_104=False)
            if not response.get("success"):
                return False
            data = response.get("data")
            if data is not None and (
                not isinstance(data, dict)
                or str(data.get("result", "0")).lower() not in {"0", "success", "true"}
            ):
                return False
            return await self._async_wait_sms_command(self._SMS_CMD_DELETE)

    async def _async_wait_sms_command(self, command: int) -> bool:
        """Read command status while the caller holds the router request lock."""
        status_call = self.build_ubus_call("zwrt_wms", "zwrt_wms_get_cmd_status", {"sms_cmd": command})
        for attempt in range(20):
            if attempt:
                await asyncio.sleep(1)
            status_res = await self.async_call_ubus(status_call, z_mode_override="0")
            status_data = self._read_payload(status_res)
            # A rejected status read is not a pending delete. Repeated reads
            # could each trigger another login while holding the request lock.
            if command == self._SMS_CMD_DELETE and not status_data:
                return False
            if str(status_data.get("sms_cmd", command)) != str(command):
                continue
            cmd_result = str(status_data.get("sms_cmd_status_result"))
            if cmd_result == "3":
                return True
            if cmd_result == "2":
                _LOGGER.warning("Router reported SMS command %s failure (status 2)", command)
                return False
        return False

    async def async_set_5g_cell_lock_enabled(self, enabled: bool, *, value: str | None = None) -> bool:
        """Convenience for HA switch: enable uses `value`, disable sets 0,0,0."""
        if not enabled:
            return await self.async_unlock_5g_cell()
        if not value:
            raise ValueError("Missing value for enabling 5G cell lock")
        return await self.async_set_5g_cell_lock_from_text(value)
