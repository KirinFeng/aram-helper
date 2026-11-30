# Code signing policy / 代码签名说明

Free code signing provided by [SignPath.io](https://about.signpath.io/), certificate by [SignPath Foundation](https://signpath.org/).

## What is signed / 签名的是什么

Only `aram-helper.exe` attached to the [GitHub Releases](https://github.com/KirinFeng/aram-helper/releases) of this repository.
It is built by the GitHub Actions workflow [`release.yml`](.github/workflows/release.yml) from the source code in this repository
(`custom_game_helper.py`, packaged with PyInstaller by `build.py`) and then signed through SignPath.

只有本仓库 Release 里的 `aram-helper.exe` 会被签名。它由 GitHub Actions 用本仓库的源码自动打包，再交给 SignPath 签名。

## Team roles / 角色

- Committers and reviewers: [KirinFeng](https://github.com/KirinFeng)
- Approvers (each signing request is approved manually): [KirinFeng](https://github.com/KirinFeng)

All team members use multi-factor authentication for GitHub and SignPath.

## Privacy / 隐私

This program reads match results from the League of Legends client running on the same computer (the local LCU API)
and sends them only to the Discord webhook or bot address that the person operating it configured in `helper_config.json`.
It also checks this repository for updates and announcements (`news.json`).
It does not read passwords, does not read game memory, and does not send any other information to other networked systems.

本程序只读取同一台电脑上英雄联盟客户端的本机接口（对局结算等），发到使用者自己在 `helper_config.json` 里配置的
Discord webhook 或 bot 地址；另外会从本仓库检查更新和公告。不读取密码，不读取游戏内存，不向其他地方发送任何信息。
