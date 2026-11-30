"""打包便携版对战助手：Python 官方的便携版（embeddable）+ 助手源码，不用 PyInstaller。

为什么：PyInstaller 打出来的 exe 没有签名，开着「智能应用控制」（Smart App Control）的电脑会直接拦掉；
代码签名证书要钱。Python 官方便携版里的 pythonw.exe 和所有 DLL / .pyd 都带 Python 基金会（或微软）的签名，
「智能应用控制」认这些签名；助手源码是 .py 文件，Windows 不拦。助手只用标准库（托盘也是 ctypes 直接调
Windows 接口），外加纯 Python 的 certifi 证书库，所以整个文件夹里没有一个没签名的可执行文件。

    python portable.py        # 要能联网、有 pip；产物：dist/aram-helper-portable.zip

压缩包里是一个文件夹「对战助手（ARAM群专用）」：
    对战助手.exe                 Python 官方的 pythonw.exe，只改了名字（签名不变）；双击就运行助手
    python312.dll、vcruntime140*.dll、python312._pth   它要用的 Python 本体和设置（必须和 exe 放在一起）
    runtime/                     Python 标准库、助手源码 custom_game_helper.py、启动用的 sitecustomize.py、certifi
不包含任何 webhook 链接或密钥：helper_config.json 由群管理员单独发给群友。
"""
from __future__ import annotations

import hashlib
import io
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SOURCE = HERE / "custom_game_helper.py"
DIST = HERE / "dist"
FOLDER = "对战助手（ARAM群专用）"
EXE = "对战助手.exe"
ASSET = "aram-helper-portable.zip"

# Python 官方便携版，版本和校验值写死（换版本时到 python.org 下载页核对新的 SHA-256）
PY_VERSION = "3.12.10"
PY_URL = f"https://www.python.org/ftp/python/{PY_VERSION}/python-{PY_VERSION}-embed-amd64.zip"
PY_SHA256 = "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3"
PY_TAG = "python312"
# 必须和 exe 放在同一层的文件（Windows 在 exe 旁边找 python312.dll；VC 运行库给所有 .pyd 用）
TOP_LEVEL = {f"{PY_TAG}.dll", "vcruntime140.dll", "vcruntime140_1.dll"}
# 助手用不到的，不放进去（python.exe 是带命令行窗口的版本，放在 runtime 里也找不到 DLL）
SKIP = {"python.exe", "pythonw.exe", f"{PY_TAG}._pth", "LICENSE.txt"}

PTH = f"""runtime\\{PY_TAG}.zip
runtime
import site
"""

SITECUSTOMIZE = '''"""双击「对战助手.exe」时运行对战助手。

「对战助手.exe」就是 Python 官方的 pythonw.exe，只改了名字（Python 基金会的签名还在，「智能应用控制」认它）。
不带参数启动时 Python 本来什么都不做；这里换成启动 runtime\\\\custom_game_helper.py，然后自己退出。
带参数时（比如更新后重启：对战助手.exe runtime\\\\custom_game_helper.py --after-update 1234）照常运行。
"""
import os
import subprocess
import sys

if len(getattr(sys, "orig_argv", sys.argv)) <= 1:
    here = os.path.dirname(os.path.abspath(__file__))
    subprocess.Popen([sys.executable, os.path.join(here, "custom_game_helper.py")],
                     cwd=os.path.dirname(sys.executable))
    os._exit(0)
'''


def certifi_version() -> str:
    m = re.search(r"^certifi==([\w.]+)", (HERE / "requirements-build.txt").read_text("utf-8"), re.M)
    if not m:
        sys.exit("requirements-build.txt 里没有 certifi==版本")
    return m.group(1)


def download_python() -> bytes:
    with urllib.request.urlopen(PY_URL, timeout=120) as r:
        data = r.read()
    if hashlib.sha256(data).hexdigest() != PY_SHA256:
        sys.exit(f"下载的 Python 便携版校验值不对：{PY_URL}")
    return data


def build() -> Path:
    out = DIST / FOLDER
    if out.exists():
        shutil.rmtree(out)
    runtime = out / "runtime"
    runtime.mkdir(parents=True)

    with zipfile.ZipFile(io.BytesIO(download_python())) as z:
        for name in z.namelist():
            if "/" in name or name in SKIP:
                continue
            target = out / name if name in TOP_LEVEL else runtime / name
            target.write_bytes(z.read(name))
        (out / EXE).write_bytes(z.read("pythonw.exe"))
        (runtime / "LICENSE-Python.txt").write_bytes(z.read("LICENSE.txt"))
    (out / f"{PY_TAG}._pth").write_text(PTH, "utf-8")
    (runtime / "sitecustomize.py").write_text(SITECUSTOMIZE, "utf-8")
    shutil.copy2(SOURCE, runtime / "custom_game_helper.py")
    subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "--no-deps", "--no-compile",
                    "--target", str(runtime), f"certifi=={certifi_version()}"], check=True)
    for junk in runtime.glob("bin"):
        shutil.rmtree(junk)

    # 自检：用打出来的 Python 跑一下，能导入助手、能找到证书库
    check = subprocess.run([str(runtime.parent / EXE), "-c",
                            "import sys, ssl, ctypes, certifi, custom_game_helper as h;"
                            "assert h.PORTABLE, h.SCRIPT; open(sys.argv[1], 'w').write(h.HELPER_VERSION)",
                            str(out / "_check.txt")], cwd=out, timeout=60)
    marker = out / "_check.txt"
    if check.returncode or not marker.exists():
        sys.exit("自检失败：打出来的便携版导入不了助手")
    print(f"自检通过：版本 {marker.read_text()}")
    marker.unlink()
    for cache in out.rglob("__pycache__"):
        shutil.rmtree(cache)

    zip_path = DIST / ASSET
    zip_path.unlink(missing_ok=True)
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for f in sorted(out.rglob("*")):
            if f.is_file():
                z.write(f, f.relative_to(DIST).as_posix())
    print(f"完成：{zip_path}（{zip_path.stat().st_size // 1024} KB）")
    return zip_path


if __name__ == "__main__":
    build()
