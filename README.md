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

## 配置 / Configuration

发送用的设置（webhook 链接等）在每个人自己的 `helper_config.json` 里，由群管理员单独发给群友。
**这个仓库和 Release 里的 exe 都不包含任何链接或密钥。**

## 下载 / Download

[Releases](https://github.com/KirinFeng/aram-helper/releases/latest) 里的 `aram-helper.exe`。已经在用的群友右键托盘图标，点「检查更新」即可。

## 自己打包 / Build

```bash
python -m pip install -r requirements-build.txt
python build.py        # 产物在 dist/aram-helper.exe
```

推送 `v*` 标签时，GitHub Actions（[`release.yml`](.github/workflows/release.yml)）会自动打包、签名并发布 Release。

## 代码签名 / Code signing

Free code signing provided by [SignPath.io](https://about.signpath.io/), certificate by [SignPath Foundation](https://signpath.org/).
详见 [CODE_SIGNING_POLICY.md](CODE_SIGNING_POLICY.md)。

## 许可 / License

[MIT](LICENSE)

`news.json` 是机器人和助手的更新公告，由发布脚本自动更新。
