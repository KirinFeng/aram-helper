"""把对战助手打包成一个 exe（旧的发布方式，给还在用 exe 的群友自动更新；GitHub Actions 自动发布时用）。

新群友用便携版（portable.py）：PyInstaller 打出来的 exe 没有签名，开着「智能应用控制」的电脑会拦。

    python -m pip install -r requirements-build.txt
    python build.py            # 产物：dist/aram-helper.exe

打出来的 exe 里没有任何 webhook 链接或密钥：发送用的设置在每个人自己的 helper_config.json 里，
由群管理员单独发给群友，不放进这个仓库，也不放进 exe。
"""
from __future__ import annotations

import ast
import base64
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "custom_game_helper.py"
DIST = HERE / "dist"
ASSET = "aram-helper"          # GitHub 上的文件名用英文（中文文件名会被改掉）


def make_ico(path: Path) -> None:
    """exe 图标：用助手源码里嵌着的同一个 .ico（ICON_ICO），不用执行源码。"""
    for node in ast.parse(SOURCE.read_text("utf-8")).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "ICON_ICO":
            path.write_bytes(base64.b64decode(ast.literal_eval(node.value.args[0])))
            return
    sys.exit("custom_game_helper.py 里找不到 ICON_ICO")


def main() -> None:
    DIST.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        ico = Path(tmp) / "icon.ico"
        make_ico(ico)
        subprocess.run([sys.executable, "-m", "PyInstaller", "--onefile", "--noconsole",
                        "--name", ASSET, "--icon", str(ico),
                        "--hidden-import", "certifi", "--collect-data", "certifi",   # 检查更新用的证书库
                        "--distpath", str(DIST), "--workpath", f"{tmp}/build", "--specpath", tmp,
                        "--noconfirm", str(SOURCE)], check=True)
    print(f"完成：{DIST / (ASSET + '.exe')}")


if __name__ == "__main__":
    main()
