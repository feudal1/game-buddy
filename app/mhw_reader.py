"""MHW（怪物猎人：世界）实时数据：ctypes 读进程内存，无注入无依赖。

- 特征码（AOB）来自 HunterPie/longinus 现役配置（monster-hunter-world.yaml），
  每次进游戏重新扫描，游戏小更新不炸；大版本更新后若签名失配会明确报离线。
- 指针链/结构偏移来自 HunterPie 源码（v2 与 legacy 两版一致，跨版本稳定）：
  怪物列表 deref [0x698,0x0] → 组件数组 → +0x138 怪物指针
  怪物: +0x2A0 EM串, +0x12280 ID, +0x7670 血量组件→[+0x60]max/[+0x64]cur,
        +0x1C0F0 耐力, +0x7730 体型(金银冠)
- 队友伤害需要远程调用游戏函数（HunterPie 的做法），Python 侧不复制，v1 不做。

事件：大型怪物出现 / 被讨伐（每只每次一场一次）。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import re
import struct
import threading
import time
from typing import Callable

PROCESS_NAME = "MonsterHunterWorld.exe"
TH32CS_SNAPPROCESS = 0x2
TH32CS_SNAPMODULE = 0x8
TH32CS_SNAPMODULE32 = 0x10
PROCESS_VM_READ = 0x10
PROCESS_QUERY_INFORMATION = 0x400

# 现役特征码（HunterPie/longinus，2024 后 exe 仍有效）
SIGNATURES: dict[str, tuple[str, int, bool]] = {
    # name: (aob, instruction_offset, is_relative)
    "MONSTER_OFFSET": (
        "48 8B 05 ?? ?? ?? ?? 48 8B 88 ?? ?? ?? ?? 48 F7 D1", 3, True),
    "MONSTER_TARGETED_OFFSET": (
        "48 8B 0D ?? ?? ?? ?? E8 ?? ?? ?? ?? 41 8B 86 ?? ?? ?? ?? 44 8B F8", 3, True),
    "WORLD_DATA_OFFSET": (
        "E8 ?? ?? ?? ?? 48 8B 0D ?? ?? ?? ?? E8 ?? ?? ?? ?? 48 8B D0 48 8B CB 48 83", 8, True),
    "ZONE_OFFSET": (
        "48 8B D9 48 8B D1 48 8B 0D ?? ?? ?? ?? E8 ?? ?? ?? ?? 84 C0", 9, True),
    "LEVEL_OFFSET": (
        "48 83 EC 28 48 8B 0D ?? ?? ?? ?? E8 ?? ?? ?? ?? 48 8D 15 ?? ?? ?? ??", 7, True),
}
# 怪物列表解引用链（legacy map: MonsterOffsets 0x698,0x0；组件内 +0x138 由代码处理）
MONSTER_CHAIN = [0x698, 0x0]
MONSTER_ARRAY_COUNT = 128

EVENT_PHRASES = {
    "engage": "发现大型怪物 {name}",
    "slain": "{name} 被讨伐了",
}


def _log(msg: str) -> None:
    from pathlib import Path

    line = f"[{time.strftime('%H:%M:%S')}] [mhw] {msg}\n"
    try:
        with (Path(__file__).with_name("game_buddy.log")).open("a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


# ---------------------------------------------------------------- 内存基础 ----

class Kernel32:
    k32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi

    @classmethod
    def find_pid(cls, name: str) -> int:
        snap = cls.k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snap == -1 or snap == 0:
            return 0

        class PE32(ctypes.Structure):
            _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
                        ("th32ProcessID", wt.DWORD),
                        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                        ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                        ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", wt.DWORD), ("szExeFile", ctypes.c_char * 260)]

        e = PE32(dwSize=ctypes.sizeof(PE32))
        pid = 0
        if cls.k32.Process32First(snap, ctypes.byref(e)):
            while True:
                if e.szExeFile.decode("mbcs", errors="replace").lower() == name.lower():
                    pid = e.th32ProcessID
                    break
                if not cls.k32.Process32Next(snap, ctypes.byref(e)):
                    break
        cls.k32.CloseHandle(snap)
        return pid

    @classmethod
    def module_base(cls, pid: int) -> tuple[int, int]:
        """返回 (主模块基址, 模块大小)。"""
        snap = cls.k32.CreateToolhelp32Snapshot(TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid)
        if snap == -1 or snap == 0:
            return 0, 0

        class ME32(ctypes.Structure):
            _fields_ = [("dwSize", wt.DWORD), ("th32ModuleID", wt.DWORD),
                        ("th32ProcessID", wt.DWORD), ("GlblcntUsage", wt.DWORD),
                        ("ProccntUsage", wt.DWORD), ("modBaseAddr", ctypes.POINTER(ctypes.c_byte)),
                        ("modBaseSize", wt.DWORD), ("hModule", wt.HMODULE),
                        ("szModule", ctypes.c_char * 256), ("szExePath", ctypes.c_char * 260)]

        m = ME32(dwSize=ctypes.sizeof(ME32))
        base = size = 0
        if cls.k32.Module32First(snap, ctypes.byref(m)):
            base = ctypes.cast(m.modBaseAddr, ctypes.c_void_p).value or 0
            size = m.modBaseSize
        cls.k32.CloseHandle(snap)
        return base, size


class MhwReader:
    def __init__(self) -> None:
        self._proc = None
        self._k32 = ctypes.windll.kernel32
        self.base = 0
        self.size = 0
        self.statics: dict[str, int] = {}

    # ---- 生命周期 ----

    def attach(self) -> bool:
        pid = Kernel32.find_pid(PROCESS_NAME)
        if not pid:
            return False
        self._proc = self._k32.OpenProcess(PROCESS_VM_READ | PROCESS_QUERY_INFORMATION, False, pid)
        if not self._proc:
            _log(f"OpenProcess 失败 pid={pid} err={ctypes.GetLastError()}")
            return False
        self.base, self.size = Kernel32.module_base(pid)
        if not self.base:
            self._k32.CloseHandle(self._proc)
            self._proc = None
            return False
        return True

    def detach(self) -> None:
        if self._proc:
            self._k32.CloseHandle(self._proc)
        self._proc = None
        self.statics = {}

    @property
    def attached(self) -> bool:
        return self._proc is not None

    # ---- 原语 ----

    def read(self, addr: int, size: int) -> bytes | None:
        buf = ctypes.create_string_buffer(size)
        got = ctypes.c_size_t(0)
        ok = self._k32.ReadProcessMemory(
            self._proc, ctypes.c_void_p(addr), buf, size, ctypes.byref(got))
        if not ok:
            return None
        return buf.raw[: got.value]

    def read_u32(self, addr: int) -> int | None:
        b = self.read(addr, 4)
        return struct.unpack("<I", b)[0] if b and len(b) == 4 else None

    def read_i32(self, addr: int) -> int | None:
        b = self.read(addr, 4)
        return struct.unpack("<i", b)[0] if b and len(b) == 4 else None

    def read_f32(self, addr: int) -> float | None:
        b = self.read(addr, 4)
        return struct.unpack("<f", b)[0] if b and len(b) == 4 else None

    def read_u64(self, addr: int) -> int | None:
        b = self.read(addr, 8)
        return struct.unpack("<Q", b)[0] if b and len(b) == 8 else None

    def read_str(self, addr: int, maxlen: int = 64) -> str:
        b = self.read(addr, maxlen)
        if not b:
            return ""
        return b.split(b"\x00", 1)[0].decode("ascii", errors="replace")

    def deref(self, addr: int, offsets: list[int]) -> int | None:
        p = addr
        for off in offsets:
            if not p:
                return None
            p = self.read_u64(p + off)
        return p

    # ---- 特征码 ----

    def scan_signatures(self) -> dict[str, int]:
        """扫主模块解析所有签名 → {name: 绝对地址}；MONSTER_OFFSET 必须命中。"""
        image = self._read_image()
        if not image:
            return {}
        resolved: dict[str, int] = {}
        for name, (aob, instr_off, is_rel) in SIGNATURES.items():
            m = aob_search(image, aob)
            if m is None:
                _log(f"签名未命中: {name}")
                continue
            if not is_rel:
                resolved[name] = self.base + m
                continue
            disp_pos = m + instr_off
            disp = struct.unpack_from("<i", image, disp_pos)[0]
            resolved[name] = self.base + disp_pos + 4 + disp
        if "MONSTER_OFFSET" not in resolved:
            _log("MONSTER_OFFSET 未解析（游戏大版本更新？特征码需跟 HunterPie/longinus 同步）")
            return {}
        self.statics = resolved
        _log(f"签名解析成功: {len(resolved)}/{len(SIGNATURES)}")
        return resolved

    def _read_image(self) -> bytes | None:
        """分块读主模块镜像；不可读页以 0 填充（那里只是匹配不到特征码而已）。"""
        chunk = 4 * 1024 * 1024
        out = bytearray()
        pos = 0
        while pos < self.size:
            want = min(chunk, self.size - pos)
            b = self.read(self.base + pos, want)
            out += b if b is not None else b"\x00" * want
            pos += want
        return bytes(out) if out else None

    # ---- 游戏数据 ----

    def read_monsters(self) -> list[dict]:
        """当前场景大型怪物：[{em,id,hp,max_hp,stamina,max_stamina,size}]。"""
        root = self.statics.get("MONSTER_OFFSET")
        if not root:
            return []
        arr = self.deref(root, MONSTER_CHAIN)
        if not arr:
            return []
        ptrs_raw = self.read(arr, 8 * MONSTER_ARRAY_COUNT)
        if not ptrs_raw:
            return []
        monsters: list[dict] = []
        for i in range(MONSTER_ARRAY_COUNT):
            comp = struct.unpack_from("<Q", ptrs_raw, i * 8)[0]
            if not comp:
                continue
            mptr = self.read_u64(comp + 0x138)
            if not mptr:
                continue
            em = self.read_str(mptr + 0x2A0)
            if not em.startswith("em\\em") or em.startswith("em\\ems"):
                continue
            hp = max_hp = None
            hcomp = self.read_u64(mptr + 0x7670)
            if hcomp:
                max_hp = self.read_f32(hcomp + 0x60)
                hp = self.read_f32(hcomp + 0x64)
            monsters.append({
                "em": em.replace("\\", "/"),
                "id": self.read_i32(mptr + 0x12280),
                "hp": hp,
                "max_hp": max_hp,
                "stamina": self.read_f32(mptr + 0x1C0F0),
                "max_stamina": self.read_f32(mptr + 0x1C0F4),
                "size": self.read_f32(mptr + 0x7730),
                "_ptr": mptr,
            })
        return monsters


def aob_search(image: bytes, aob: str) -> int | None:
    """AOB 特征码搜索（?? 为单字节通配），返回相对偏移。"""
    parts = aob.split()
    pattern = bytearray()
    for p in parts:
        pattern.append(int(p, 16) if "?" not in p else 0)
    mask = bytes(0 if "?" in p else 0xFF for p in parts)
    # 正则：确定字节转义，通配为 .
    rx = b"".join(
        re.escape(bytes([b])) if m == 0xFF else b"."
        for b, m in zip(pattern, mask)
    )
    m = re.search(rx, image, re.DOTALL)
    return m.start() if m else None


# ---------------------------------------------------------------- 线程 ----

class MhwWatcher(threading.Thread):
    """与 watcher.Watcher 同形：on_events(phrases, state)/on_online/on_offline/.state。"""

    def __init__(
        self,
        on_events: Callable[[list[str], dict], None],
        on_online: Callable[[], None],
        on_offline: Callable[[], None],
        poll_sec: float = 2.0,
    ):
        super().__init__(daemon=True, name="gb-mhw")
        self.on_events = on_events
        self.on_online = on_online
        self.on_offline = on_offline
        self.poll_sec = poll_sec
        self._stop = threading.Event()
        self._online = False
        self.state: dict = {}
        self._seen: dict[int, dict] = {}  # em_ptr → {slain: bool}
        self._session_slain = 0

    def stop(self) -> None:
        self._stop.set()

    def is_online(self) -> bool:
        return self._online

    def run(self) -> None:
        reader = MhwReader()
        while not self._stop.is_set():
            if not reader.attached:
                if self._online:
                    self._online = False
                    self.on_offline()
                if not reader.attach():
                    self._stop.wait(5)
                    continue
                reader.scan_signatures()
                if not reader.statics:
                    reader.detach()
                    self._stop.wait(15)  # 签名失配，稍后再试
                    continue
                if not self._online:
                    self._online = True
                    self._seen = {}
                    self.on_online()
            self._tick(reader)
            self._stop.wait(self.poll_sec)

    def _tick(self, reader: MhwReader) -> None:
        try:
            monsters = reader.read_monsters()
        except Exception as e:  # noqa: BLE001
            _log(f"读怪物失败: {e}")
            return
        events: list[str] = []
        now_seen: dict[int, dict] = {}
        for m in monsters:
            key = m["_ptr"]
            prev = self._seen.get(key)
            hp = m.get("hp") or 0.0
            if prev is None:
                now_seen[key] = {"slain": False}
                if hp > 0:
                    events.append(EVENT_PHRASES["engage"].format(name=m["em"]))
            else:
                now_seen[key] = prev
                if hp <= 0 and not prev["slain"] and (m.get("max_hp") or 0) > 0:
                    prev["slain"] = True
                    self._session_slain += 1
                    events.append(EVENT_PHRASES["slain"].format(name=m["em"]))
        self._seen = now_seen

        self.state = {
            "game": "mhw",
            "monsters": [
                {k: v for k, v in m.items() if k != "_ptr"} for m in monsters
            ],
            "session_slain": self._session_slain,
            "ts": int(time.time()),
        }
        if events:
            self.on_events(events, dict(self.state))


def mhw_state_summary(state: dict) -> str:
    """MHW 状态摘要（给 LLM 的中文行）。"""
    parts = [
        "游戏:怪物猎人:世界",
        f"本节已讨伐:{state.get('session_slain', 0)}只",
    ]
    monsters = state.get("monsters") or []
    for m in monsters:
        hp = m.get("hp")
        mx = m.get("max_hp") or 0
        if hp is None:
            parts.append(f"{m.get('em','?')}(血量未知)")
        else:
            pct = int(hp / mx * 100) if mx else 0
            parts.append(f"{m.get('em','?')}({pct}%{'已讨伐' if hp <= 0 else ''})")
    return "；".join(parts)
