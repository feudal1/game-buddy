"""GTA5（增强版）陪玩数据源一键安装：ScriptHookV + 编译本仓库 .asi 状态插件。

用法（仓库根目录）：
  python install_gta5.py                # 自动找游戏（扫 Steam 库里的 appmanifest_3240220.acf）
  python install_gta5.py --game-dir "G:\\SteamLibrary\\steamapps\\common\\Grand Theft Auto V Enhanced"
  python install_gta5.py --uninstall    # 移除 3 个文件，恢复 GTA Online

做什么：
  1. 下载/解压 ScriptHookV 本体（dev-c.com，带 Referer 才能下）→ ScriptHookV.dll +
     xinput1_4.dll（Enhanced 版的 .asi 加载器，Legacy 才用 dinput8.dll，两者别共存）+
     args.txt（-nobattleye，故事模式免手动关 BattlEye）放进游戏根目录
  2. 下载/解压 ScriptHookV SDK 到 plugin/_build/shv_sdk，用本机 MSVC 编译
     plugin/gta5_game_state.cpp → gta5_game_state.asi 放进游戏根目录
  3. 把状态文件路径写进 app/config.json 的 gta5.state_file

只往游戏根目录放 3 个文件，不碰游戏本体；重跑安全（覆盖升级）。
仅故事模式可用：SHV 检测到进 GTA Online 会直接关游戏；args.txt 在时也上不了
线上（BattlEye 关闭态）。想玩线上：--uninstall 后在启动器里重新打开 BattlEye。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent
CONFIG_PATH = REPO / "app" / "config.json"
PLUGIN_CPP = REPO / "plugin" / "gta5_game_state.cpp"
BUILD_DIR = REPO / "plugin" / "_build"

APPID = 3240220          # GTA V Enhanced
GAME_EXE = "GTA5_Enhanced.exe"
STATE_NAME = "game_buddy_state_gta5.json"

SHV_PAGE = "https://www.dev-c.com/gtav/scripthookv/"
SHV_ZIP_URL = "https://www.dev-c.com/files/ScriptHookV_3889.0_1158.13.zip"
SHV_SDK_ZIP_URL = "https://www.dev-c.com/files/ScriptHookV_SDK_1.0.617.1a.zip"
# SHV 官方页（2026-10-31）列的增强版支持版本；只用于提醒，不阻断安装
SHV_SUPPORTED_ENHANCED = "1.0.1158.13"

# 往游戏根目录放的文件（--uninstall 按此清理；args.txt 含 -nobattleye 才删）
# Enhanced 用 xinput1_4 加载器；dinput8 是 Legacy 的，留着一起清理防冲突
SHV_FILES = ["xinput1_4.dll", "dinput8.dll", "ScriptHookV.dll"]
ARGS_FILE = "args.txt"


def log(msg: str) -> None:
    print(f"[install] {msg}", flush=True)


def find_game_dir() -> Path | None:
    """扫 Steam 库找 GTA V Enhanced（appid 3240220）。"""
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam"
        ) as k:
            steam, _ = winreg.QueryValueEx(k, "InstallPath")
    except OSError:
        steam = None

    roots: list[Path] = []
    if steam:
        roots.append(Path(steam))
        vdf = Path(steam) / "steamapps" / "libraryfolders.vdf"
        if vdf.exists():
            text = vdf.read_text(encoding="utf-8", errors="replace")
            roots += [Path(p.replace("\\\\", "\\")) for p in re.findall(r'"path"\s+"([^"]+)"', text)]

    for root in roots:
        manifest = root / "steamapps" / f"appmanifest_{APPID}.acf"
        if manifest.exists():
            try:
                m = re.search(r'"installdir"\s+"([^"]+)"', manifest.read_text(encoding="utf-8", errors="replace"))
                installdir = m.group(1) if m else "Grand Theft Auto V Enhanced"
            except OSError:
                installdir = "Grand Theft Auto V Enhanced"
            game = root / "steamapps" / "common" / installdir
            if (game / GAME_EXE).exists():
                return game
            log(f"发现 manifest 但目录不标准: {game}")
    return None


def download_devc(url: str, dest: Path) -> Path:
    """dev-c.com 下载必须带 Referer，否则返回的是网站首页 HTML。"""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "game-buddy-installer",
            "Referer": SHV_PAGE,
        },
    )
    with urllib.request.urlopen(req, timeout=180) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)
    data = dest.read_bytes()
    if len(data) < 100_000 or data[:2] != b"PK":
        raise RuntimeError(f"下载内容不是 zip（{len(data)} 字节），dev-c.com 可能又改了地址")
    return dest


def exe_version(game_dir: Path) -> str:
    """读 GTA5_Enhanced.exe 的 FileVersion（ctypes 版本 API）。"""
    path = str(game_dir / GAME_EXE)
    size = ctypes.windll.version.GetFileVersionInfoSizeW(path, None)
    if not size:
        return "?"
    data = ctypes.create_string_buffer(size)
    if not ctypes.windll.version.GetFileVersionInfoW(path, 0, size, data):
        return "?"
    val = ctypes.c_void_p()
    val_len = ctypes.c_uint()
    if not ctypes.windll.version.VerQueryValueW(
        data, "\\", ctypes.byref(val), ctypes.byref(val_len)
    ):
        return "?"
    # VS_FIXEDFILEINFO: dwFileVersionMS 高16位=主 低16位=次，LS 同理
    ffi = ctypes.cast(val, ctypes.POINTER(ctypes.c_uint32 * 13)).contents
    ms, ls = ffi[2], ffi[3]
    return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"


def find_msvc() -> tuple[Path, Path]:
    """找 (cl.exe, vcvars64.bat)：已知 VS 安装位置里挑 MSVC 版本最高的。"""
    vs_roots = [
        Path(r"D:\vs"),
        Path(r"C:\Program Files\Microsoft Visual Studio"),
        Path(r"C:\Program Files (x86)\Microsoft Visual Studio"),
        Path(r"C:\BuildTools"),
    ]
    for root in vs_roots:
        msvc_root = root / "VC" / "Tools" / "MSVC"
        if not msvc_root.exists():
            continue
        versions = sorted((d for d in msvc_root.iterdir() if d.is_dir()), reverse=True)
        for vdir in versions:
            cl = vdir / "bin" / "Hostx64" / "x64" / "cl.exe"
            if cl.exists():
                vcvars = root / "VC" / "Auxiliary" / "Build" / "vcvars64.bat"
                if not vcvars.exists():
                    continue
                return cl, vcvars
    raise SystemExit("[install] 找不到 MSVC（cl.exe + vcvars64.bat），请装 VS C++ 生成工具后重试")


def build_asi(build_dir: Path) -> Path:
    """SDK inc/lib + 本仓库 .cpp → gta5_game_state.asi。"""
    sdk_inc = build_dir / "shv_sdk" / "inc"
    sdk_lib = build_dir / "shv_sdk" / "lib"
    if not (sdk_inc / "main.h").exists() or not (sdk_lib / "ScriptHookV.lib").exists():
        raise SystemExit(f"[install] SDK 不完整: {build_dir / 'shv_sdk'}")
    cl, vcvars = find_msvc()

    bat = build_dir / "build_gta5_state.bat"
    bat.write_text(
        "@echo off\r\n"
        f"call \"{vcvars}\" >nul\r\n"
        "cd /d \"" + str(build_dir) + "\"\r\n"
        f"\"{cl}\" /nologo /LD /O2 /EHsc /utf-8 /I \"{sdk_inc}\" "
        f"\"{PLUGIN_CPP}\" /link /LIBPATH:\"{sdk_lib}\" ScriptHookV.lib\r\n",
        encoding="ascii",
    )
    log(f"编译 {PLUGIN_CPP.name}（MSVC {cl.parents[3].name}）")
    proc = subprocess.run(["cmd", "/c", str(bat)], capture_output=True, text=True, timeout=300)
    dll = build_dir / "gta5_game_state.dll"
    if proc.returncode != 0 or not dll.exists():
        print(proc.stdout[-4000:])
        print(proc.stderr[-2000:])
        raise SystemExit("[install] MSVC 编译失败（看上方输出）")
    asi = build_dir / "gta5_game_state.asi"
    shutil.move(str(dll), str(asi))
    log(f"编译通过: {asi.name}（{asi.stat().st_size // 1024} KB）")
    return asi


def update_config(state_file: Path) -> None:
    cfg: dict = {}
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            cfg = {}
    gta5 = cfg.get("gta5") if isinstance(cfg.get("gta5"), dict) else {}
    gta5["state_file"] = str(state_file)
    cfg["gta5"] = gta5
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    log("app/config.json 已写入 gta5.state_file")


def uninstall(game_dir: Path) -> None:
    removed = []
    for name in SHV_FILES + ["gta5_game_state.asi"]:
        p = game_dir / name
        if p.exists():
            p.unlink()
            removed.append(name)
    args = game_dir / ARGS_FILE
    if args.exists() and "-nobattleye" in args.read_text(encoding="ascii", errors="ignore"):
        args.unlink()
        removed.append(ARGS_FILE)
    log("已移除: " + (", ".join(removed) if removed else "（本来就没装）"))
    print()
    print("已还原。想上 GTA Online：Rockstar Games Launcher → 设置 → GTAV → 重新勾选 BattlEye；")
    print("Steam 启动参数里如有 -nobattleye 也一并删掉。")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--game-dir", help="GTA V Enhanced 安装目录（默认自动探测）")
    ap.add_argument("--force", action="store_true", help="SDK 已下载也强制重下重编")
    ap.add_argument("--uninstall", action="store_true", help="移除安装的文件，恢复 GTA Online")
    args = ap.parse_args()

    game_dir = Path(args.game_dir) if args.game_dir else find_game_dir()
    if not game_dir or not (game_dir / GAME_EXE).exists():
        raise SystemExit("[install] 未找到 GTA V Enhanced，请用 --game-dir 指定")
    log(f"游戏目录: {game_dir}")

    if args.uninstall:
        uninstall(game_dir)
        return

    ver = exe_version(game_dir)
    log(f"游戏版本: {ver}")
    if ver != "?" and ver != SHV_SUPPORTED_ENHANCED:
        log(f"注意: ScriptHookV 官方页（2026-10-31）支持到 {SHV_SUPPORTED_ENHANCED}，")
        log("      当前版本可能不被支持。装完进游戏看 ScriptHookV.log，报 unsupported 就等 SHV 更新。")

    log("注意: 仅故事模式可用；装完想上 GTA Online 用 --uninstall 还原")

    BUILD_DIR.mkdir(parents=True, exist_ok=True)

    # 1) SHV 本体 → 游戏根目录 3 个文件
    shv_present = (game_dir / "ScriptHookV.dll").exists() and (game_dir / "xinput1_4.dll").exists()
    if shv_present and not args.force:
        log("ScriptHookV 已就位，跳过下载（--force 可强制重装）")
    else:
        with tempfile.TemporaryDirectory(prefix="game_buddy_") as td:
            zip_path = download_devc(SHV_ZIP_URL, Path(td) / "shv.zip")
            with zipfile.ZipFile(zip_path) as z:
                names = z.namelist()
                for member, target in (
                    ("bin/xinput1_4.dll", "xinput1_4.dll"),
                    ("bin/ScriptHookV.dll", "ScriptHookV.dll"),
                    ("bin/args.txt", ARGS_FILE),
                ):
                    hit = next((n for n in names if n.replace("\\", "/") == member), None)
                    if not hit:
                        raise SystemExit(f"[install] SHV zip 里找不到 {member}")
                    z.extract(hit, td)
                    shutil.copyfile(Path(td) / hit, game_dir / target)
        stray = game_dir / "dinput8.dll"
        if stray.exists():
            stray.unlink()  # Legacy 加载器，与 xinput1_4 共存会双加载
        log("ScriptHookV 本体就位（xinput1_4.dll + ScriptHookV.dll + args.txt[-nobattleye]）")

    # 2) SDK → plugin/_build/shv_sdk
    if (BUILD_DIR / "shv_sdk" / "inc" / "main.h").exists() and not args.force:
        log("SDK 已下载，跳过（--force 可强制重下）")
    else:
        with tempfile.TemporaryDirectory(prefix="game_buddy_") as td:
            sdk_zip = download_devc(SHV_SDK_ZIP_URL, Path(td) / "sdk.zip")
            sdk_dir = BUILD_DIR / "shv_sdk"
            if sdk_dir.exists():
                shutil.rmtree(sdk_dir)
            with zipfile.ZipFile(sdk_zip) as z:
                z.extractall(sdk_dir)
        log("ScriptHookV SDK 就位")

    # 3) 编译 .asi 并放进游戏根目录
    asi = build_asi(BUILD_DIR)
    shutil.copyfile(asi, game_dir / asi.name)

    # 4) 配置
    update_config(game_dir / STATE_NAME)

    print()
    print("完成。验证步骤：")
    print("  1. Steam 启动 GTA V 增强版 → 进故事模式")
    print("  2. 游戏根目录出现 game_buddy_state_gta5.json 且每秒刷新；")
    print("     ScriptHookV.log 无 unsupported/错误")
    print("  3. 双击 start_game_buddy.bat，字幕出「🎮 GTA5 剧情模式 · 数据已连接」")
    print("  4. 只能玩故事模式：进 GTA Online 会被 ScriptHookV 直接关游戏（安全设计）")
    print("     想上线上：python install_gta5.py --uninstall 后重新打开 BattlEye")


if __name__ == "__main__":
    main()
