import json
import os
import re
import socket
import threading
import uuid
from pathlib import Path
from typing import Any, Optional

import requests

from config import APP_CONFIG

_STATE_FILE = Path(__file__).resolve().parents[2] / ".luna_device.json"


def _load_device_state(path: Path = _STATE_FILE) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_device_state(updates: dict, path: Path = _STATE_FILE) -> None:
    try:
        data = _load_device_state(path)
        data.update(updates)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


class ConfigManager:
    """配置管理器 - 单例模式（动态设备ID与验证码持久化到 .luna_device.json，不改写 config.py）"""

    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __init__(self):
        if hasattr(self, "_initialized"):
            return
        self._initialized = True

        saved = _load_device_state()
        network = dict(APP_CONFIG.get("xiaozhi") or {})
        if not network.get("VERIFICATION_CODE") and saved.get("VERIFICATION_CODE"):
            network["VERIFICATION_CODE"] = saved["VERIFICATION_CODE"]
        device_id = network.get("DEVICE_ID") or saved.get("DEVICE_ID") or ""

        self._config = {
            "CLIENT_ID": None,
            "DEVICE_ID": device_id,
            "NETWORK": network,
            "MQTT_INFO": None,
        }

        self._initialize_client_id()
        self._initialize_device_id()
        self._initialize_mqtt_info()

    def get_client_id(self) -> str:
        return self._config["CLIENT_ID"]

    def get_device_id(self) -> Optional[str]:
        return self._config.get("DEVICE_ID")

    def get_network_config(self) -> dict:
        return self._config["NETWORK"]

    def get_config(self, path: str, default: Any = None) -> Any:
        try:
            value = self._config
            for key in path.split("."):
                value = value[key]
            return value
        except (KeyError, TypeError):
            return default

    def update_config(self, path: str, value: Any) -> bool:
        try:
            current = self._config
            *parts, last = path.split(".")
            for part in parts:
                current = current.setdefault(part, {})
            current[last] = value
            return True
        except Exception:
            return False

    def update_config_file(self, path: str, value: Any):
        """将运行时动态状态（如 DEVICE_ID / VERIFICATION_CODE）写入被 gitignore 的 .luna_device.json"""
        if path == "DEVICE_ID":
            self.update_config("DEVICE_ID", value)
            self.update_config("NETWORK.DEVICE_ID", value)
        elif path == "VERIFICATION_CODE":
            self.update_config("NETWORK.VERIFICATION_CODE", value)
        _save_device_state({path: value})

    @classmethod
    def instance(cls):
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
        return cls._instance

    def get_mac_address(self):
        mac = uuid.UUID(int=uuid.getnode()).hex[-12:]
        return ":".join([mac[i : i + 2] for i in range(0, 12, 2)])

    def generate_uuid(self) -> str:
        return str(uuid.uuid4())

    def get_local_ip(self):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            s.close()
            return ip
        except Exception:
            return "127.0.0.1"

    def _initialize_client_id(self):
        if not self._config["CLIENT_ID"]:
            self.update_config("CLIENT_ID", self.generate_uuid())

    def _initialize_device_id(self):
        if self._config["DEVICE_ID"]:
            mac_pattern = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}([0-9A-Fa-f]{2})$")
            if not mac_pattern.match(self._config["DEVICE_ID"]):
                self._config["DEVICE_ID"] = None

        if not self._config["DEVICE_ID"]:
            try:
                device_hash = self.get_mac_address()
                self.update_config("DEVICE_ID", device_hash)
                self.update_config_file("DEVICE_ID", device_hash)
            except Exception:
                pass

    def refresh_mqtt_info(self):
        if not self._config["MQTT_INFO"]:
            self._initialize_mqtt_info()

    def _initialize_mqtt_info(self):
        try:
            mqtt_info = self._get_ota_version()
            if mqtt_info:
                self.update_config("MQTT_INFO", mqtt_info)
                return mqtt_info
            return self.get_config("MQTT_INFO")
        except Exception:
            return self.get_config("MQTT_INFO")

    def _get_ota_version(self):
        MAC_ADDR = self.get_device_id()
        OTA_URL = self.get_config("NETWORK.OTA_URL")
        headers = {
            "Activation-Version": "1",
            "Device-Id": MAC_ADDR,
            "Content-Type": "application/json",
            "Accept-Language": "zh-CN",
        }
        payload = {
            "mac_address": MAC_ADDR,
            "board": {
                "type": "lc-esp32-s3",
                "name": "立创ESP32-S3开发板",
                "features": ["wifi", "ble", "psram", "octal_flash"],
                "ip": self.get_local_ip(),
                "mac": MAC_ADDR,
            },
            "application": {
                "name": "xiaozhi",
                "version": "1.6.0",
                "compile_time": "2025-4-16T12:00:00Z",
                "idf_version": "v5.3.2",
            },
            "psram_size": 8388608,
            "minimum_free_heap_size": 7265024,
            "chip_model_name": "esp32s3",
            "chip_info": {
                "model": 9,
                "cores": 2,
                "revision": 0,
                "features": 20,
            },
            "partition_table": [],
            "ota": {"label": "factory"},
        }
        try:
            response = requests.post(OTA_URL, headers=headers, json=payload, timeout=10)
            if response.status_code != 200:
                raise ValueError(f"OTA服务器返回错误状态码: {response.status_code}")
            response_data = response.json()
            if "mqtt" in response_data:
                return response_data["mqtt"]
            raise ValueError("OTA服务器返回的数据无效，请检查服务器状态或MAC地址！")
        except requests.Timeout:
            raise ValueError("OTA请求超时！请稍后重试。")
        except requests.RequestException:
            raise ValueError("无法连接到OTA服务器，请检查网络连接！")
