# aram-helper · 对战助手

ARAM 群用的英雄联盟对战助手（Windows 托盘小程序）。在玩家自己的电脑上运行，读取本机英雄联盟客户端的接口（LCU），
把内战、大乱斗（包括 Riot 官方 API 拿不到的 ARAM: Mayhem）等对局的结算发给群里的 Discord 机器人，用来播报战绩和统计。

A small Windows tray app for a League of Legends ARAM group: it reads match results from the local League client (LCU API)
and sends them to the group's Discord bot, including modes the public Riot API does not expose (e.g. ARAM: Mayhem).

## 它会做什么 / What it does

- 每局结束后，读取客户端里这局的结算（KDA、伤害、出装、符文、海克斯……），发到 `helper_config.json` 里配置的 Discord webhook。
- 开局时（可选）用客户端自己的查战绩功能查对面 5 个人的近期战绩，发给机器人做「开局情报」。
- 托盘菜单：检查更新、更新公告、绑定 Discord、选择发送哪些模式、开机自启、切换英雄联盟语言（简体中文 / 英文）。

不读取账号密码，不读取或修改游戏内存，不向游戏发送按键。「英雄联盟语言」是唯一会改东西的功能：只改 Riot 的语言设置文件，
改之前会备份，切回英文就恢复原样。

## 隐私 / Privacy

只读取同一台电脑上英雄联盟客户端的本机接口（对局结算等），发到使用者自己在 `helper_config.json` 里配置的
Discord webhook 或 bot 地址；另外会从本仓库检查更新和公告（`news.json`）。不读取密码，不读取游戏内存，不向其他地方发送任何信息。

It only reads the local League client API on the same computer and sends results to the Discord webhook or bot address
configured in `helper_config.json`; it also checks this repository for updates and announcements. Nothing else is sent anywhere.

## 配置 / Configuration

发送用的设置（webhook 链接等）在每个人自己的 `helper_config.json` 里，由群管理员单独发给群友。
**这个仓库和 Release 里的文件都不包含任何链接或密钥。**

## 下载 / Download

[Releases](https://github.com/KirinFeng/aram-helper/releases/latest) 里的 `aram-helper-portable.zip`（便携版），解压后双击「对战助手.exe」。
已经在用的群友右键托盘图标，点「检查更新」即可。

### 为什么是便携版 / Why a portable build

PyInstaller 打包的 exe 没有代码签名，开着 Windows「智能应用控制」（Smart App Control）的电脑会直接拦掉。
便携版是 Python 官方的 [embeddable package](https://docs.python.org/3/using/windows.html#the-embeddable-package)
加上助手源码：「对战助手.exe」就是官方的 `pythonw.exe` 改了名，它和所有 DLL / `.pyd` 都带 Python Software Foundation
（或 Microsoft）的签名；助手只用标准库（托盘用 ctypes 直接调 Windows 接口），外加纯 Python 的 `certifi`。
所以整个文件夹里没有没签名的可执行文件。双击时由 `runtime/sitecustomize.py` 启动 `runtime/custom_game_helper.py`。
自动更新只替换这个源码文件（校验 SHA-256）。

`aram-helper.exe`（PyInstaller）还会继续发布，给以前用 exe 的群友自动更新。

## 自己打包 / Build

```bash
python -m pip install -r requirements-build.txt
python portable.py     # 便携版：dist/aram-helper-portable.zip
python build.py        # 旧版 exe：dist/aram-helper.exe
```

推送 `v*` 标签时，GitHub Actions（[`release.yml`](.github/workflows/release.yml)）会自动打包并发布 Release。

## 许可 / License

[MIT](LICENSE)

`news.json` 是机器人和助手的更新公告，由发布脚本自动更新。
