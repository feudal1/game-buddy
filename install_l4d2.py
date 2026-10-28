"""L4D2 陪玩数据源一键安装：MetaMod:Source + SourceMod + 编译本仓库插件。

用法（仓库根目录）：
  python install_l4d2.py                 # 自动找游戏（扫 Steam 库里的 appmanifest_550.acf）
  python install_l4d2.py --game-dir "G:\\SteamLibrary\\steamapps\\common\\Left 4 Dead 2"

做什么：
  1. 下载/解压 MetaMod:Source 与 SourceMod（GitHub 官方 release，Windows 包）
  2. 确保 left4dead2/addons/metamod.vdf 存在（zip 里没有就自己生成）
  3. 用自带 spcomp 编译 plugin/l4d2_game_state.sp → addons/sourcemod/plugins/
  4. 把状态文件路径写进 app/config.json

只装进游戏目录的 addons/，不碰游戏本体；重跑安全（覆盖升级）。
打官方匹配时本地服插件根本不加载，无 VAC 风险。
"""
from __future__ import annotations

import argparse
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
PLUGIN_SP = REPO / "plugin" / "l4d2_game_state.sp"
STATE_REL = Path("left4dead2/addons/sourcemod/data/game_buddy_state.json")

GITHUB_LATEST = {
    "metamod": "https://api.github.com/repos/alliedmodders/metamod-source/releases/latest",
    "sourcemod": "https://api.github.com/repos/alliedmodders/sourcemod/releases/latest",
}
FALLBACK_URLS = {
    "metamod": "https://www.metamodsource.net/latest.php?os=windows",
    "sourcemod": "https://www.sourcemod.net/latest.php?os=windows",
}

METAMOD_VDF = '''"Plugin"
{
\t"file"\t"../left4dead2/addons/metamod/bin/server"
}
'''


def log(msg: str) -> None:
    print(f"[install] {msg}", flush=True)


def find_game_dir() -> Path | None:
    """扫 Steam 库找 L4D2（appid 550）。"""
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
        manifest = root / "steamapps" / "appmanifest_550.acf"
        if manifest.exists():
            game = root / "steamapps" / "common" / "Left 4 Dead 2"
            if (game / "left4dead2.exe").exists():
                return game
            log(f"发现 manifest 但目录不标准: {game}")
    return None


def download(name: str, dest: Path) -> Path:
    """按 GitHub latest → 官网 latest.php 顺序下载，返回 zip 路径。"""
    candidates: list[str] = []
    try:
        req = urllib.request.Request(
            GITHUB_LATEST[name], headers={"User-Agent": "game-buddy-installer"}
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            assets = json.load(r).get("assets", [])
        candidates += [
            a["browser_download_url"]
            for a in assets
            if a["name"].endswith("windows.zip")
        ]
    except Exception as e:  # noqa: BLE001
        log(f"GitHub API 不可用（{e}），走官网兜底")
    candidates.append(FALLBACK_URLS[name])

    for url in candidates:
        try:
            log(f"下载 {name}: {url}")
            req = urllib.request.Request(url, headers={"User-Agent": "game-buddy-installer"})
            with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
                shutil.copyfileobj(r, f)
            if dest.stat().st_size > 1_000_000:
                return dest
            log("下载内容异常（太小），换下一个源")
        except Exception as e:  # noqa: BLE001
            log(f"下载失败: {e}")
    raise SystemExit(f"[install] {name} 全部下载源失败，请手动下载 zip 后放到 {dest}")


def extract_into_game(zip_path: Path, game_dir: Path) -> None:
    """zip 内是 addons/... 结构；L4D2 的 mod 目录是 left4dead2/，解进去。"""
    with zipfile.ZipFile(zip_path) as z:
        z.extractall(game_dir / "left4dead2")


def ensure_metamod_vdf(game_dir: Path) -> None:
    vdf = game_dir / "left4dead2" / "addons" / "metamod.vdf"
    if vdf.exists():
        log("metamod.vdf 已存在")
        return
    vdf.parent.mkdir(parents=True, exist_ok=True)
    vdf.write_text(METAMOD_VDF, encoding="ascii")
    log(f"生成 {vdf}")


def compile_plugin(game_dir: Path) -> Path:
    scripting = game_dir / "left4dead2" / "addons" / "sourcemod" / "scripting"
    spcomps = sorted(scripting.glob("spcomp*.exe"))
    if not spcomps:
        raise SystemExit(f"[install] 找不到编译器: {scripting}\\spcomp*.exe")
    spcomp = spcomps[0]

    out_smx = game_dir / "left4dead2" / "addons" / "sourcemod" / "plugins" / "l4d2_game_state.smx"
    out_smx.parent.mkdir(parents=True, exist_ok=True)

    log(f"编译 {PLUGIN_SP.name} → {out_smx.name}")
    proc = subprocess.run(
        [str(spcomp), str(PLUGIN_SP), f"-o{out_smx}"],
        capture_output=True, text=True, cwd=str(scripting), timeout=120,
    )
    if proc.returncode != 0 or not out_smx.exists():
        print(proc.stdout)
        print(proc.stderr)
        raise SystemExit("[install] spcomp 编译失败（看上方输出）")
    log(f"编译通过: {out_smx}")
    return out_smx


def update_config(state_file: Path) -> None:
    cfg = {}
    if CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            cfg = {}
    cfg["state_file"] = str(state_file)
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    log(f"app/config.json 已写入 state_file")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--game-dir", help="Left 4 Dead 2 安装目录（默认自动探测）")
    ap.add_argument("--force", action="store_true", help="已安装也强制重新下载解压")
    args = ap.parse_args()

    game_dir = Path(args.game_dir) if args.game_dir else find_game_dir()
    if not game_dir or not (game_dir / "left4dead2.exe").exists():
        found = find_game_dir()
        game_dir = game_dir or found
    if not game_dir or not (game_dir / "left4dead2.exe").exists():
        raise SystemExit("[install] 未找到 Left 4 Dead 2，请用 --game-dir 指定")
    log(f"游戏目录: {game_dir}")

    already = (game_dir / "left4dead2/addons/sourcemod/scripting/spcomp.exe").exists()
    if already and not args.force:
        log("SourceMod 已安装，跳过下载（--force 可强制重装）")
    else:
        with tempfile.TemporaryDirectory(prefix="game_buddy_") as td:
            mm_zip = download("metamod", Path(td) / "mmsource.zip")
            extract_into_game(mm_zip, game_dir)
            log("MetaMod:Source 就位")

            sm_zip = download("sourcemod", Path(td) / "sourcemod.zip")
            extract_into_game(sm_zip, game_dir)
            log("SourceMod 就位")

    ensure_metamod_vdf(game_dir)
    compile_plugin(game_dir)
    update_config((game_dir / STATE_REL))

    print()
    print("完成。启动方式：游戏内开「单人游戏/本地服务器」自动加载；")
    print("控制台输入 meta list / sm plugins list 可验证；sm_gbstate 可看计数。")


if __name__ == "__main__":
    main()
