import atexit
import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_VLESS_URI = (
    "vless://94a3c45b-7fe7-48be-8332-4cd6d3240e96@gate.litebase.ir:443"
    "?encryption=none&security=tls&sni=gate.litebase.ir&fp=chrome"
    "&alpn=http%2F1.1&insecure=0&allowInsecure=0&type=ws"
    "&host=gate.litebase.ir&path=%2F%3Fu%3DgqCXyQi2ihsUaXTFsz2fw0XT2ZNzn4uK%26ed%3D2048"
    "#FastDirect"
)

INTERNET_OPTION_REFRESH = 37
INTERNET_OPTION_SETTINGS_CHANGED = 39
WIN_PROXY_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"


def _find_free_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])


def _wait_for_port(host: str, port: int, timeout_sec: float = 10.0) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return True
        except OSError:
            time.sleep(0.2)
    return False


def parse_vless_uri(uri: str) -> Dict[str, Any]:
    parsed = urllib.parse.urlsplit(uri.strip())
    if parsed.scheme.lower() != "vless":
        raise ValueError(f"Unsupported proxy scheme: {parsed.scheme!r}. Expected 'vless'.")
    if not parsed.username or not parsed.hostname or not parsed.port:
        raise ValueError("Invalid VLESS URI: missing UUID, host, or port.")

    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

    def qget(key: str, default: str = "") -> str:
        vals = qs.get(key)
        return vals[0] if vals else default

    allow_insecure = (
        qget("insecure", "0").lower() in ("1", "true", "yes")
        or qget("allowInsecure", "0").lower() in ("1", "true", "yes")
    )
    alpn_raw = urllib.parse.unquote(qget("alpn", ""))
    alpn_list = [item.strip() for item in alpn_raw.split(",") if item.strip()]

    return {
        "uuid": parsed.username,
        "address": parsed.hostname,
        "port": int(parsed.port),
        "encryption": qget("encryption", "none") or "none",
        "flow": qget("flow", ""),
        "security": qget("security", "none").lower(),
        "sni": qget("sni", parsed.hostname),
        "fp": qget("fp", ""),
        "alpn": alpn_list,
        "allow_insecure": allow_insecure,
        "network": qget("type", "tcp").lower(),
        "host": urllib.parse.unquote(qget("host", parsed.hostname)),
        "path": urllib.parse.unquote(qget("path", "/")) or "/",
        "service_name": urllib.parse.unquote(qget("serviceName", "")),
        "pbk": qget("pbk", ""),
        "sid": qget("sid", ""),
    }


def build_xray_config(vless: Dict[str, Any], http_port: int, socks_port: int) -> Dict[str, Any]:
    user_obj: Dict[str, Any] = {
        "id": vless["uuid"],
        "encryption": vless["encryption"],
    }
    if vless.get("flow"):
        user_obj["flow"] = vless["flow"]

    stream_settings: Dict[str, Any] = {
        "network": vless["network"],
        "security": vless["security"],
    }

    if vless["security"] == "tls":
        tls_settings: Dict[str, Any] = {
            "serverName": vless["sni"] or vless["address"],
            "allowInsecure": bool(vless["allow_insecure"]),
        }
        if vless["fp"]:
            tls_settings["fingerprint"] = vless["fp"]
        if vless["alpn"]:
            tls_settings["alpn"] = vless["alpn"]
        stream_settings["tlsSettings"] = tls_settings
    elif vless["security"] == "reality":
        reality_settings: Dict[str, Any] = {
            "serverName": vless["sni"] or vless["address"],
            "publicKey": vless["pbk"],
            "shortId": vless["sid"],
        }
        if vless["fp"]:
            reality_settings["fingerprint"] = vless["fp"]
        stream_settings["realitySettings"] = reality_settings

    if vless["network"] == "ws":
        ws_settings: Dict[str, Any] = {"path": vless["path"]}
        if vless["host"]:
            ws_settings["headers"] = {"Host": vless["host"]}
        stream_settings["wsSettings"] = ws_settings
    elif vless["network"] == "grpc":
        stream_settings["grpcSettings"] = {"serviceName": vless["service_name"]}

    return {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {
                "tag": "http-in",
                "listen": "127.0.0.1",
                "port": http_port,
                "protocol": "http",
                "settings": {},
            },
            {
                "tag": "socks-in",
                "listen": "127.0.0.1",
                "port": socks_port,
                "protocol": "socks",
                "settings": {"udp": True},
            },
        ],
        "outbounds": [
            {
                "tag": "proxy",
                "protocol": "vless",
                "settings": {
                    "vnext": [
                        {
                            "address": vless["address"],
                            "port": vless["port"],
                            "users": [user_obj],
                        }
                    ]
                },
                "streamSettings": stream_settings,
            },
            {
                "tag": "direct",
                "protocol": "freedom",
            },
        ],
        "routing": {
            "domainStrategy": "AsIs",
            "rules": [
                {
                    "type": "field",
                    "ip": ["127.0.0.1/32", "::1/128"],
                    "outboundTag": "direct",
                }
            ],
        },
    }


def find_xray_binary() -> str:
    candidates: List[Optional[str]] = [
        os.environ.get("XRAY_BIN"),
        shutil.which("xray"),
        shutil.which("xray.exe"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "xray.exe"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "xray"),
        os.path.join(os.getcwd(), "xray.exe"),
        os.path.join(os.getcwd(), "xray"),
        "/usr/local/bin/xray",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    raise FileNotFoundError(
        "Xray-core binary ('xray' or 'xray.exe') was not found. "
        "Install Xray-core in PATH or set XRAY_BIN."
    )


class VlessSystemProxy:
    """Starts a local Xray-core VLESS tunnel, sets the system proxy, and verifies egress IP."""

    def __init__(
        self,
        vless_uri: str,
        http_port: int = 10809,
        socks_port: int = 10808,
        bypass_hosts: Optional[List[str]] = None,
    ):
        self.vless_uri = vless_uri.strip()
        self.vless = parse_vless_uri(self.vless_uri)
        self.http_port = _find_free_port(http_port)
        self.socks_port = _find_free_port(socks_port)
        self.http_url = f"http://127.0.0.1:{self.http_port}"
        self.socks_url = f"socks5://127.0.0.1:{self.socks_port}"
        self.bypass_hosts = list(
            dict.fromkeys(
                ["127.0.0.1", "localhost", self.vless["address"]]
                + (bypass_hosts or [])
            )
        )
        self._proc: Optional[subprocess.Popen] = None
        self._config_path: Optional[str] = None
        self._saved_env: Dict[str, Optional[str]] = {}
        self._saved_win_reg: Dict[str, Tuple[bool, Any, Optional[int]]] = {}
        self._started = False
        self.exit_ip: Optional[str] = None

    def _apply_env_proxy(self):
        no_proxy = ",".join(self.bypass_hosts)
        env_updates = {
            "HTTP_PROXY": self.http_url,
            "HTTPS_PROXY": self.http_url,
            "ALL_PROXY": self.socks_url,
            "http_proxy": self.http_url,
            "https_proxy": self.http_url,
            "all_proxy": self.socks_url,
            "NO_PROXY": no_proxy,
            "no_proxy": no_proxy,
        }
        for key, val in env_updates.items():
            self._saved_env[key] = os.environ.get(key)
            os.environ[key] = val

    def _restore_env_proxy(self):
        for key, old_val in self._saved_env.items():
            if old_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_val
        self._saved_env.clear()

    def _apply_windows_system_proxy(self):
        if sys.platform != "win32":
            return
        import winreg

        proxy_server = f"127.0.0.1:{self.http_port}"
        proxy_override = ";".join(self.bypass_hosts + ["<local>"])

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, WIN_PROXY_REG_PATH, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE
        ) as key:
            for name in ("ProxyEnable", "ProxyServer", "ProxyOverride"):
                try:
                    val, reg_type = winreg.QueryValueEx(key, name)
                    self._saved_win_reg[name] = (True, val, reg_type)
                except FileNotFoundError:
                    self._saved_win_reg[name] = (False, None, None)

            winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, proxy_server)
            winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ, proxy_override)

        self._notify_windows_inet()

    def _restore_windows_system_proxy(self):
        if sys.platform != "win32" or not self._saved_win_reg:
            return
        import winreg

        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER, WIN_PROXY_REG_PATH, 0, winreg.KEY_SET_VALUE
            ) as key:
                for name, (existed, val, reg_type) in self._saved_win_reg.items():
                    if existed and reg_type is not None:
                        winreg.SetValueEx(key, name, 0, reg_type, val)
                    else:
                        try:
                            winreg.DeleteValue(key, name)
                        except FileNotFoundError:
                            pass
            self._notify_windows_inet()
        finally:
            self._saved_win_reg.clear()

    @staticmethod
    def _notify_windows_inet():
        try:
            wininet = ctypes.windll.wininet
            wininet.InternetSetOptionW(0, INTERNET_OPTION_SETTINGS_CHANGED, 0, 0)
            wininet.InternetSetOptionW(0, INTERNET_OPTION_REFRESH, 0, 0)
        except Exception:
            pass

    def verify_egress_ip(self, timeout_sec: int = 15) -> str:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": self.http_url, "https": self.http_url})
        )
        endpoints = [
            "https://api.ipify.org?format=json",
            "https://ifconfig.me/ip",
        ]
        last_err: Optional[Exception] = None
        for url in endpoints:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "LemeSync/2.0"})
                with opener.open(req, timeout=timeout_sec) as resp:
                    body = resp.read().decode("utf-8", errors="replace").strip()
                    if url.endswith("format=json"):
                        ip = str(json.loads(body).get("ip", "")).strip()
                    else:
                        ip = body.splitlines()[0].strip()
                    if ip:
                        self.exit_ip = ip
                        return ip
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"VLESS proxy started but egress IP check failed: {last_err}")

    def start(self) -> str:
        if self._started:
            return self.exit_ip or ""

        xray_bin = find_xray_binary()
        cfg = build_xray_config(self.vless, self.http_port, self.socks_port)

        fd, cfg_path = tempfile.mkstemp(prefix="xray_vless_", suffix=".json")
        self._config_path = cfg_path
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)

        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        self._proc = subprocess.Popen(
            [xray_bin, "run", "-c", self._config_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            creationflags=creationflags,
        )

        if not _wait_for_port("127.0.0.1", self.http_port, timeout_sec=10.0):
            output = ""
            if self._proc.poll() is not None and self._proc.stdout:
                output = self._proc.stdout.read().strip()
            self.stop()
            raise RuntimeError(
                f"Xray-core failed to bind 127.0.0.1:{self.http_port}. Output: {output or 'none'}"
            )

        try:
            ip = self.verify_egress_ip(timeout_sec=15)
            self._apply_env_proxy()
            self._apply_windows_system_proxy()
            self._started = True
            atexit.register(self.stop)
            return ip
        except Exception:
            self.stop()
            raise

    def stop(self):
        self._restore_windows_system_proxy()
        self._restore_env_proxy()

        if self._proc is not None:
            try:
                if self._proc.poll() is None:
                    self._proc.terminate()
                    try:
                        self._proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        self._proc.kill()
                        self._proc.wait(timeout=3)
            except Exception:
                pass
            self._proc = None

        if self._config_path and os.path.exists(self._config_path):
            try:
                os.remove(self._config_path)
            except OSError:
                pass
        self._config_path = None
        self._started = False

    def __enter__(self) -> "VlessSystemProxy":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()
        return False
