"""生化危机4：重制版陪玩数据源一键安装：REFramework Lua 状态探针。

用法（仓库根目录）：
  python install_re4.py                # 自动找游戏（扫 Steam 库里的 appmanifest_2050650.acf）
  python install_re4.py --game-dir "G:\\SteamLibrary\\steamapps\\common\\RESIDENT EVIL 4  BIOHAZARD RE4"
  python install_re4.py --uninstall    # 移除 autorun 探针文件

做什么：
  1. 检查游戏目录里已有 REFramework（dinput8.dll + reframework\\ 目录）
  2. 复制 plugin/re4_game_state.lua → reframework\\autorun\\game_buddy_state.lua
  3. 把状态文件路径（reframework\\data\\re4_game_buddy_state.json）写进 app/config.json 的 re4.state_file
     （REFramework 沙箱里 io.open 的相对路径实际落在 reframework\\data\\，不是游戏根目录）

探针只读不写游戏数据，REFramework 没装时按提示装 RE4.zip 版即可。重跑安全（覆盖升级）。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path

REPO = Path(__file__).resolve().parent
CONFIG_PATH = REPO / "app" / "config.json"
PLUGIN_LUA = REPO / "plugin" / "re4_game_state.lua"

APPID = 2050650            # Resident Evil 4 (Remake)
GAME_EXE = "re4.exe"
STATE_NAME = "re4_game_buddy_state.json"
AUTORUN_NAME = "game_buddy_state.lua"

REFW_URL = "https://github.com/praydog/REFramework-nightly/releases/latest (下 RE4.zip)"


def log(msg: str) -> None:
    print(f"[install] {msg}", flush=True)


def find_game_dir() -> Path | None:
    """扫 Steam 库找 RE4 Remake（appid 2050650）。"""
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
                installdir = m.group(1) if m else "RESIDENT EVIL 4  BIOHAZARD RE4"
            except OSError:
                installdir = "RESIDENT EVIL 4  BIOHAZARD RE4"
            game = root / "steamapps" / "common" / installdir
            if (game / GAME_EXE).exists():
                return game
            log(f"发现 manifest 但目录不标准: {game}")
    return None


def state_file_path(game_dir: Path) -> Path:
    """探针在 REFramework 沙箱里写相对路径，实际落在 reframework\\data\\（不是游戏根目录）。"""
    return game_dir / "reframework" / "data" / STATE_NAME


def update_config(state_file: Path) -> None:
    cfg: dict = {}
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            cfg = {}
    re4 = cfg.get("re4") if isinstance(cfg.get("re4"), dict) else {}
    re4["state_file"] = str(state_file)
    cfg["re4"] = re4
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    log("app/config.json 已写入 re4.state_file")


def uninstall(game_dir: Path) -> None:
    target = game_dir / "reframework" / "autorun" / AUTORUN_NAME
    if target.exists():
        target.unlink()
        log(f"已移除: {target}")
    else:
        log("探针本来就没装")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--game-dir", help="RE4 Remake 安装目录（默认自动探测）")
    ap.add_argument("--uninstall", action="store_true", help="移除 autorun 探针")
    args = ap.parse_args()

    game_dir = Path(args.game_dir) if args.game_dir else find_game_dir()
    if not game_dir or not (game_dir / GAME_EXE).exists():
        raise SystemExit("[install] 未找到 RE4 Remake，请用 --game-dir 指定")
    log(f"游戏目录: {game_dir}")

    if args.uninstall:
        uninstall(game_dir)
        return

    # 1) REFramework 检查
    refw_dir = game_dir / "reframework"
    if not (game_dir / "dinput8.dll").exists() or not refw_dir.is_dir():
        raise SystemExit(
            "[install] 游戏目录里没有 REFramework（缺 dinput8.dll / reframework\\）。\n"
            f"          先去 {REFW_URL}\n"
            "          解压 RE4.zip 到游戏根目录（出现 dinput8.dll + reframework\\）后重跑本脚本。"
        )
    autorun = refw_dir / "autorun"
    autorun.mkdir(parents=True, exist_ok=True)
    log("REFramework 已就位")

    # 2) 复制探针
    if not PLUGIN_LUA.exists():
        raise SystemExit(f"[install] 仓库里缺 {PLUGIN_LUA}")
    shutil.copyfile(PLUGIN_LUA, autorun / AUTORUN_NAME)
    log(f"探针安装: reframework\\autorun\\{AUTORUN_NAME}")

    # 3) 配置
    update_config(state_file_path(game_dir))

    print()
    print("完成。验证步骤：")
    print("  1. Steam 启动 RE4 Remake → 进游戏（标题画面不采，进关卡才写盘）")
    print(f"  2. {state_file_path(game_dir)} 每秒刷新")
    print("  3. 双击 start_game_buddy.bat，字幕出「生化危机4：重制版 · 数据已连接」")
    print("  4. 探针异常看游戏内 REFramework Console（Insert 键）里 [game-buddy] 行")


if __name__ == "__main__":
    main()
