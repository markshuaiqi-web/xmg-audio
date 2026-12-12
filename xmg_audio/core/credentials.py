"""凭据存储（W07）。

任务卡原文：
> 凭据由服务端写入系统凭据库或权限受限的本地密钥存储。
> 前端提交后清空明文，只显示是否已配置和脱敏标识。编辑留空保留，
> 替换和清除需明确操作。禁止在读取接口、网页存储、异常、日志、导出、
> Skill、MCP 或 Agent 上下文暴露密钥。更换端点不得静默沿用旧 Key。

三层保证：

1. **存储**：优先 macOS Keychain（`security` CLI），否则退回 0600 权限文件。
   两者都不落进 `config.yaml`。
2. **读取**：服务端自己读，前端永远拿不到明文；只有 `configured` 与 `masked`。
3. **不泄露**：日志、异常、导出、MCP 响应都过 `redact()`；配置快照里只有 `credential_ref`。

为什么用 Keychain 优先：文件再怎么限权，同一用户的其他进程仍可读；
Keychain 有系统级 ACL 与审计。文件只作为无 Keychain 环境的退路。
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..platform import paths

_log = logging.getLogger("xmg.core.credentials")

__all__ = [
    "CREDENTIAL_PREFIX",
    "CredentialStore",
    "mask_secret",
    "redact",
]

#: Keychain service 名前缀。用固定前缀便于整体清理。
CREDENTIAL_PREFIX = "xmg-audio-webui"

#: 视为敏感的参数名（匹配即脱敏）。
SECRET_KEYS = frozenset({
    "api_key", "apikey", "token", "secret", "password", "passwd",
    "authorization", "bearer", "credential", "access_key", "private_key",
})


def mask_secret(secret: str | None) -> str:
    """脱敏标识：只给「有没有」和末尾一小段，绝不还原。

    空 → 空串；太短（<8）→ 全遮；否则 `sk-…abcd`。
    """
    if not secret:
        return ""
    text = str(secret)
    if len(text) < 8:
        return "•" * len(text)
    head = 3 if len(text) >= 16 else 2
    return f"{text[:head]}…{text[-4:]}"


def redact(payload: Any) -> Any:
    """递归脱敏。用于日志、导出、MCP 响应。"""
    if isinstance(payload, dict):
        out: dict[str, Any] = {}
        for key, value in payload.items():
            lowered = str(key).lower()
            if any(s in lowered for s in SECRET_KEYS):
                out[key] = mask_secret(value) if value else ""
            else:
                out[key] = redact(value)
        return out
    if isinstance(payload, (list, tuple)):
        return [redact(item) for item in payload]
    return payload


@dataclass
class CredentialStatus:
    """给前端看的凭据状态。**不含明文**。"""

    ref: str = ""
    configured: bool = False
    masked: str = ""
    backend: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref,
            "configured": self.configured,
            "masked": self.masked,
            "backend": self.backend,
            "error": self.error,
        }


class CredentialStore:
    """凭据读写。

    Keychain 可用时用 Keychain；不可用时退回 `data_dir()/credentials.json`（0600）。
    两条路径对外接口一致，调用方不用关心用哪个。
    """

    def __init__(self, *, data_dir: Path | None = None, force_file: bool = False) -> None:
        self.data_dir = Path(data_dir) if data_dir else paths.data_dir()
        self.backend = "file" if force_file else ("keychain" if self._keychain_available() else "file")
        if force_file:
            _log.info("按调用方要求使用文件凭据存储（测试模式）")

    # ---------------------------------------------------------------- 探测

    @staticmethod
    def _keychain_available() -> bool:
        if not shutil.which("security"):
            return False
        try:
            result = subprocess.run(
                ["security", "list-keychains"],
                capture_output=True, timeout=5, check=False,
            )
            return result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False

    @property
    def _file_path(self) -> Path:
        return self.data_dir / "credentials.json"

    # ---------------------------------------------------------------- 读

    def get(self, ref: str) -> str:
        """取明文。**只在服务端内部使用**，绝不返回给前端。"""
        if not ref:
            return ""
        if self.backend == "keychain":
            value = self._keychain_get(ref)
            if value is not None:
                return value
            # Keychain 没有就再看文件（迁移期或用户手动导入）
        return self._file_get(ref)

    def status(self, ref: str) -> CredentialStatus:
        """状态查询：只有有没有与脱敏标识。"""
        if not ref:
            return CredentialStatus(ref="", configured=False, backend=self.backend)
        value = self.get(ref)
        return CredentialStatus(
            ref=ref,
            configured=bool(value),
            masked=mask_secret(value),
            backend=self.backend,
        )

    def has(self, ref: str) -> bool:
        return bool(self.get(ref))

    # ---------------------------------------------------------------- 写

    def set(self, ref: str, secret: str) -> CredentialStatus:
        """写入/替换。空字符串表示**清除**（任务卡：替换和清除需明确操作）。"""
        if not ref:
            raise ValueError("缺少凭据引用名")
        value = (secret or "").strip()
        if not value:
            # 编辑时留空 = 保留；但显式 clear() 才删除。这里不删，避免误清。
            return self.status(ref)

        ok = False
        if self.backend == "keychain":
            ok = self._keychain_set(ref, value)
            if not ok:
                _log.warning("Keychain 写入失败，改用文件存储")
                self.backend = "file"
        if self.backend == "file" or not ok:
            self._file_set(ref, value)
        _log.info("凭据已更新：%s（存储 %s）", ref, self.backend)
        return self.status(ref)

    def clear(self, ref: str) -> CredentialStatus:
        """显式清除。两个后端的残留都清掉。"""
        self._keychain_delete(ref)
        self._file_delete(ref)
        _log.info("凭据已清除：%s", ref)
        return self.status(ref)

    # ---------------------------------------------------------------- Keychain

    def _service(self, ref: str) -> str:
        return f"{CREDENTIAL_PREFIX}:{ref}"

    def _keychain_get(self, ref: str) -> str | None:
        try:
            result = subprocess.run(
                ["security", "find-generic-password", "-s", self._service(ref), "-w"],
                capture_output=True, text=True, timeout=5, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None

    def _keychain_set(self, ref: str, value: str) -> bool:
        # -U 表示已存在则更新
        try:
            result = subprocess.run(
                ["security", "add-generic-password", "-U",
                 "-s", self._service(ref), "-a", CREDENTIAL_PREFIX, "-w", value],
                capture_output=True, text=True, timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            _log.debug("Keychain 写入异常：%s", exc)
            return False
        return result.returncode == 0

    def _keychain_delete(self, ref: str) -> bool:
        try:
            result = subprocess.run(
                ["security", "delete-generic-password", "-s", self._service(ref)],
                capture_output=True, text=True, timeout=5, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    # ---------------------------------------------------------------- 文件后备

    def _file_load(self) -> dict[str, str]:
        try:
            raw = json.loads(self._file_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {str(k): str(v) for k, v in raw.items() if isinstance(v, str)}

    def _file_get(self, ref: str) -> str:
        return self._file_load().get(ref, "")

    def _file_set(self, ref: str, value: str) -> None:
        data = self._file_load()
        data[ref] = value
        self._file_write(data)

    def _file_delete(self, ref: str) -> None:
        data = self._file_load()
        if ref in data:
            data.pop(ref)
            self._file_write(data)

    def _file_write(self, data: dict[str, str]) -> None:
        try:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            temporary = self._file_path.with_suffix(".json.tmp")
            temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            os.chmod(temporary, 0o600)
            os.replace(temporary, self._file_path)
            os.chmod(self._file_path, 0o600)
        except OSError as exc:
            _log.warning("写凭据文件失败：%s", exc)
            raise
