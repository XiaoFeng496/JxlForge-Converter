# -*- coding: utf-8 -*-
"""后端协议与返回值类型（与具体引擎解耦）。

* :class:`EncodeResult` 解包时产出 ``(ok, message, tag)`` 三元组，兼容既有代码；
  额外的 ``path_taken`` 字段供上层判断实际走的路径（原生 / Pillow 中转等）。
* :class:`DecodeResult` 解包时产出 ``(ok, message)`` 二元组，兼容 ``converter.decode``。
* :class:`Backend` 是引擎适配器协议基类。新增引擎（如 Pillow 原生输出、FFmpeg）
  时实现 ``capabilities`` / ``can_read`` / ``encode`` / ``decode`` 即可。
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class EncodeResult:
    ok: bool
    message: str
    tag: str = ""
    path_taken: str = "native"

    def __iter__(self):
        yield self.ok
        yield self.message
        yield self.tag

    def __getitem__(self, idx):
        return (self.ok, self.message, self.tag)[idx]

    def __len__(self):
        return 3


@dataclass
class DecodeResult:
    ok: bool
    message: str
    tag: str = ""
    path_taken: str = "decode"

    def __iter__(self):
        yield self.ok
        yield self.message

    def __getitem__(self, idx):
        return (self.ok, self.message)[idx]

    def __len__(self):
        return 2


@dataclass(frozen=True)
class BackendCapabilities:
    """描述一个引擎原生能读/能写哪些扩展名，供路由层做能力查询。"""
    name: str
    native_read_exts: frozenset = field(default_factory=frozenset)
    native_encode_exts: frozenset = field(default_factory=frozenset)
    native_decode_exts: frozenset = field(default_factory=frozenset)
    supports_lossless_jpeg: bool = False


class Backend:
    """引擎后端基类（约定子类覆写四个方法，属性 ``name`` 唯一）。"""
    name = "base"

    def capabilities(self) -> BackendCapabilities:
        raise NotImplementedError

    def can_read(self, input_path) -> bool:
        import os
        ext = os.path.splitext(str(input_path))[1].lower()
        return ext in self.capabilities().native_read_exts

    def encode(self, input_path, output_path, **opts) -> EncodeResult:
        raise NotImplementedError

    def decode(self, input_path, output_path, **opts) -> DecodeResult:
        raise NotImplementedError
