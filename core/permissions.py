"""权限策略：配置化最小权限，核心在调用插件前检查并传入授权范围。

Doctrine（实施方案 4.7）：
- 默认最小权限；
- 插件不能自行扩大权限，只能声明、核心裁决；
- 高风险动作（写文件、执行命令、外部写操作）默认关闭。
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger("core.permissions")


@dataclass
class Permissions:
    network: bool = True
    read_dirs: list[str] = field(default_factory=list)
    write_dirs: list[str] = field(default_factory=list)
    shell: bool = False

    @classmethod
    def from_config(cls, cfg: dict[str, Any] | None) -> "Permissions":
        cfg = cfg or {}
        return cls(
            network=bool(cfg.get("network", True)),
            read_dirs=[os.path.abspath(p) for p in cfg.get("read_dirs", [])],
            write_dirs=[os.path.abspath(p) for p in cfg.get("write_dirs", [])],
            shell=bool(cfg.get("shell", False)),
        )

    # ---------- 检查 ----------
    def require_network(self, who: str) -> None:
        if not self.network:
            raise PermissionError(f"{who} 需要联网权限，但当前配置已关闭网络访问")

    def can_read(self, path: str) -> bool:
        target = os.path.abspath(path)
        return any(_is_within(target, d) for d in self.read_dirs)

    def can_write(self, path: str) -> bool:
        target = os.path.abspath(path)
        return any(_is_within(target, d) for d in self.write_dirs)

    def require_read(self, path: str, who: str) -> None:
        if not self.can_read(path):
            raise PermissionError(f"{who} 无权读取 {path}（不在授权目录内）")

    def require_write(self, path: str, who: str) -> None:
        if not self.can_write(path):
            raise PermissionError(f"{who} 无权写入 {path}（不在授权目录内）")

    def require_shell(self, who: str) -> None:
        if not self.shell:
            raise PermissionError(f"{who} 需要命令执行权限，但当前配置已关闭")

    def to_dict(self) -> dict[str, Any]:
        return {
            "network": self.network,
            "read_dirs": self.read_dirs,
            "write_dirs": self.write_dirs,
            "shell": self.shell,
        }


def _is_within(target: str, root: str) -> bool:
    try:
        return os.path.commonpath([target, root]) == root
    except ValueError:      # 不同盘符
        return False
