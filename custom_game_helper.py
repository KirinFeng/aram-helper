"""对战助手（ARAM群专用）：在玩家电脑上运行，把内战和大乱斗的结算（KDA、伤害、出装、符文、增幅）发给 bot。

原理：LOL 客户端在本机开着一个接口（LCU API），对局历史里有完整的结算数据，自定义房间（内战）也有。
本程序每 30 秒看一次最近的对局，发现新的内战 / 大乱斗就转换成 Riot Match-V5 的格式发出去：
- 默认发到 Discord webhook（服务器里的隐藏频道），bot 从那里读取 —— 群友在哪台电脑上开都行；
- 没配 webhook 时直接 POST 给本机的 bot（bot 和 LOL 在同一台电脑上时）。

配置（按顺序找）：命令行参数 → 同文件夹的 helper_config.json → 上一级 aram-bot 的 .env

运行方式：
- 便携版（发给群友的）：双击「对战助手.exe」后台运行，不弹窗口，右下角托盘一个图标。
  「对战助手.exe」是 Python 官方的 pythonw.exe 改了名（带 Python 基金会的签名，开着「智能应用控制」的
  电脑也能运行），这个源码在 runtime 文件夹里，由同一个文件夹里的 sitecustomize.py 启动；
  打包见 aram-helper 仓库的 portable.py；
- 用 pythonw 跑源码也是托盘模式；直接用 python 跑（或加 --console）：在命令行窗口里运行，适合调试。

用法：
    python custom_game_helper.py                  # 正常运行
    python custom_game_helper.py --webhook URL --bot-id 机器人ID
    python custom_game_helper.py --url http://服务器:8765 --token 密钥   # 不用 webhook，直连 bot
    python custom_game_helper.py --dry-run 5680277356   # 只把某一局转换后打印出来，不发送（测试用）
    python custom_game_helper.py --backfill           # 把客户端历史里所有内战都补发一次
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

# 三种运行方式，配置和记录文件放的地方不同：
# - 便携版（发给群友的，aram-helper 仓库的 portable.py 打包）：「对战助手.exe」就是 Python 官方的 pythonw.exe
#   改了名，这个源码在旁边的 runtime\ 里；配置和记录放在 exe 那一层文件夹
# - 打包成 exe（旧版，PyInstaller）：放在 exe 旁边
# - 直接用 Python 跑源码：放在源码旁边
SCRIPT = Path(__file__).resolve()
FROZEN = getattr(sys, "frozen", False)
PORTABLE = (not FROZEN and SCRIPT.parent.name == "runtime"
            and any(SCRIPT.parent.parent.glob("python3*._pth")))
if FROZEN:
    HERE = Path(sys.executable).resolve().parent
elif PORTABLE:
    HERE = SCRIPT.parent.parent
else:
    HERE = SCRIPT.parent
CONFIG_FILE = HERE / "helper_config.json"
UA = "DiscordBot (aram-bot helper, 1.1)"   # Discord 会拦截默认的 Python UA
STATE_FILE = HERE / "sent_games.json"          # 已经发过的对局，避免重复
POLL_SECONDS = 30
FRESH_HOURS = 12                                # 第一次运行时只发最近 12 小时内的内战
COMMON_DIRS = [r"C:\Riot Games\League of Legends", r"D:\Riot Games\League of Legends",
               r"E:\Riot Games\League of Legends", r"F:\Riot Games\League of Legends"]


APP_NAME = "对战助手（ARAM群专用）"
# 版本号：每次发新版（scripts/publish_helper.py）前加一，格式 年.月.日.第几版
HELPER_VERSION = "2026.12.6.1"
# 去哪里看有没有新版本（helper_config.json 里的 update_url 可以换掉它）
DEFAULT_UPDATE_URL = "https://github.com/KirinFeng/aram-helper/releases/latest/download/latest.json"
LOG_FILE = HERE / "对战助手.log"
LOG_MAX_BYTES = 1_000_000
STATUS = {"text": "启动中…", "sent": 0}
SENDER: dict = {"bot_id": None}           # make_sender 填：小魄罗的 ID（也是 Discord 应用的 client_id，一键绑定用）
_status_listeners: list = []          # 托盘图标用来更新提示文字


def log(msg: str) -> None:
    """写日志：有窗口时打印，同时写到 exe 旁边的 对战助手.log（后台模式只能看这个文件）。"""
    line = time.strftime("[%H:%M:%S] ") + msg
    if sys.stdout is not None:                     # 后台模式（无窗口）没有 stdout
        try:
            print(line, flush=True)
        except Exception:
            pass
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > LOG_MAX_BYTES:
            LOG_FILE.replace(LOG_FILE.with_name("对战助手.old.log"))
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d ") + line + "\n")
    except Exception:
        pass


def set_status(text: str) -> None:
    STATUS["text"] = text
    for fn in _status_listeners:
        try:
            fn(text)
        except Exception:
            pass


# ---------------------------------------------------------------- LOL 客户端
_install_dir: list[str] = []          # 找到过一次的 LOL 安装目录，之后直接读那里的 lockfile


def _read_lockfile(d: str) -> tuple[int, str] | None:
    """客户端运行时会在安装目录写 lockfile：LeagueClient:pid:端口:密码:https（退出时删掉）。"""
    lock = Path(d) / "lockfile"
    try:
        parts = lock.read_text().split(":")
    except OSError:
        return None
    return (int(parts[2]), parts[3]) if len(parts) >= 4 else None


def _client_cmdline() -> str:
    """查 LeagueClientUx.exe 的启动参数。

    后台模式（无窗口）下调用 PowerShell，Windows 默认会给它新开一个黑框；
    CREATE_NO_WINDOW + 隐藏窗口，避免每 30 秒闪一下。
    """
    kw = {}
    if sys.platform == "win32":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0                                   # SW_HIDE
        kw = {"startupinfo": si, "creationflags": subprocess.CREATE_NO_WINDOW}
    try:
        return subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command",
             "(Get-CimInstance Win32_Process -Filter \"Name='LeagueClientUx.exe'\").CommandLine"],
            capture_output=True, text=True, timeout=15, stdin=subprocess.DEVNULL, **kw).stdout or ""
    except Exception:
        return ""


def find_client() -> tuple[int, str] | None:
    """找到正在运行的 LOL 客户端的 (端口, 密码)。

    优先读 lockfile（不用起任何进程）；找不到再查一次客户端进程的启动参数，并记住安装目录。
    """
    for d in _install_dir + COMMON_DIRS:
        found = _read_lockfile(d)
        if found:
            return found
    out = _client_cmdline()
    install = re.search(r'--install-directory=([^"]+)', out)
    if install and install.group(1).strip() not in _install_dir:
        _install_dir.insert(0, install.group(1).strip())
    port = re.search(r"--app-port=(\d+)", out)
    token = re.search(r"--remoting-auth-token=([\w-]+)", out)
    if port and token:
        return int(port.group(1)), token.group(1)
    return _read_lockfile(_install_dir[0]) if _install_dir else None


class Lcu:
    def __init__(self, port: int, password: str):
        self.base = f"https://127.0.0.1:{port}"
        self.auth = base64.b64encode(f"riot:{password}".encode()).decode()
        self.ctx = ssl.create_default_context()
        self.ctx.check_hostname = False
        self.ctx.verify_mode = ssl.CERT_NONE        # 客户端用的是自签名证书

    def get(self, path: str):
        req = urllib.request.Request(self.base + path,
                                     headers={"Authorization": f"Basic {self.auth}"})
        with urllib.request.urlopen(req, context=self.ctx, timeout=15) as r:
            return json.load(r)

    def send(self, method: str, path: str, body=None):
        """PUT / PATCH / POST 给客户端（一键带出装、召唤师技能用）。"""
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Authorization": f"Basic {self.auth}",
                                              "Content-Type": "application/json"})
        with urllib.request.urlopen(req, context=self.ctx, timeout=15) as r:
            raw = r.read()
        return json.loads(raw) if raw else None

    def recent_games(self, n: int = 20) -> list[dict]:
        data = self.get("/lol-match-history/v1/products/lol/current-summoner/matches"
                        f"?begIndex=0&endIndex={n}")
        return data.get("games", {}).get("games", [])

    def game(self, game_id: int) -> dict:
        return self.get(f"/lol-match-history/v1/games/{game_id}")

    def tft_games(self, n: int = 10) -> list[dict]:
        """云顶之弈的对局历史：每局 {"json": 结算数据, "metadata": {...}}。"""
        if not getattr(self, "_puuid", None):
            self._puuid = self.get("/lol-summoner/v1/current-summoner")["puuid"]
        data = self.get(f"/lol-match-history/v1/products/tft/{self._puuid}/matches?begin=0&count={n}")
        return data.get("games") or []


# ---------------------------------------------------------------- 转换
# 发送哪些对局：(键, 托盘里显示的名字, 匹配的队列)。和 bot 的 aram/modes.py 保持一致。
SEND_MODE_TABLE = [
    ("aram", "大乱斗（含 Mayhem）", {450, 2400, 100, 720}),
    ("custom", "内战（自定义房间）", None),
    ("normal", "召唤师峡谷匹配", {400, 430, 480, 490}),
    ("ranked", "排位", {420, 440}),
    ("arena", "斗魂竞技场", {1700, 1710, 1750}),
    ("bots", "人机", {830, 840, 850, 870, 880, 890}),
    ("tft", "云顶之弈", None),
]
# 默认全部发：播不播报、公不公开只看 Discord 的 /播报设置（2026-12-02 用户要求只认一个地方）。
# 设置页面「Discord」里的「发送给小魄罗的对局」只给连数据都不想交出去的人用
DEFAULT_SEND_MODES = {k for k, _n, _q in SEND_MODE_TABLE}
SEND_MODES: set[str] = set(DEFAULT_SEND_MODES)       # 托盘菜单里勾选后实时生效
DEFAULT_QUEUES = (450, 2400)     # 兼容旧调用：大乱斗队列


def is_custom(summary: dict) -> bool:
    return (summary.get("gameType") == "CUSTOM_GAME"
            and summary.get("gameMode") not in ("PRACTICETOOL", "TUTORIAL"))


def matched_mode(summary: dict) -> str | None:
    """匹配对局属于哪个模式（不认识的队列返回 None，不发送）。"""
    if summary.get("gameType") != "MATCHED_GAME":
        return None
    for key, _name, queues in SEND_MODE_TABLE:
        if queues and summary.get("queueId") in queues:
            return key
    return None


def is_aram(summary: dict, queues=DEFAULT_QUEUES) -> bool:
    """匹配的大乱斗。"""
    return summary.get("gameType") == "MATCHED_GAME" and summary.get("queueId") in queues


def human_count(detail: dict) -> int:
    return sum(1 for i in detail.get("participantIdentities", [])
               if (i.get("player") or {}).get("puuid", "").strip("0-"))


def to_match_v5(d: dict) -> dict:
    """客户端的对局详情（旧 v4 格式）→ Riot Match-V5 格式（bot 用同一套代码入库）。"""
    ids = {i["participantId"]: (i.get("player") or {}) for i in d.get("participantIdentities", [])}
    parts = []
    for p in d["participants"]:
        s, pl = p.get("stats", {}), ids.get(p["participantId"], {})
        puuid = pl.get("puuid") or ""
        if not puuid.strip("0-"):                       # 电脑人没有 puuid
            puuid = f"bot-{d['gameId']}-{p['participantId']}"
        part = {
            "puuid": puuid,
            "riotIdGameName": pl.get("gameName") or pl.get("summonerName") or "?",
            "riotIdTagline": pl.get("tagLine") or "",
            "championId": p.get("championId"), "teamId": p.get("teamId"),
            "win": bool(s.get("win")),
            "kills": s.get("kills", 0), "deaths": s.get("deaths", 0), "assists": s.get("assists", 0),
            "totalDamageDealtToChampions": s.get("totalDamageDealtToChampions", 0),
            "totalDamageTaken": s.get("totalDamageTaken", 0), "goldEarned": s.get("goldEarned", 0),
            "totalMinionsKilled": s.get("totalMinionsKilled", 0),
            "neutralMinionsKilled": s.get("neutralMinionsKilled", 0),
            "largestMultiKill": s.get("largestMultiKill", 0),
            # 海克斯增幅（Mayhem），字段名和 Riot Match-V5 一样
            **{f"playerAugment{i}": s.get(f"playerAugment{i}", 0) for i in range(1, 7)},
            # 颁奖要用的数据（字段名和 Riot Match-V5 一样）
            "totalHeal": s.get("totalHeal", 0), "timeCCingOthers": s.get("timeCCingOthers", 0),
            "damageSelfMitigated": s.get("damageSelfMitigated", 0),
            "longestTimeSpentLiving": s.get("longestTimeSpentLiving", 0),
            "largestKillingSpree": s.get("largestKillingSpree", 0),
            "turretKills": s.get("turretKills", 0),
            # 斗魂竞技场：名次和两人小队编号
            "placement": s.get("subteamPlacement", 0), "playerSubteamId": s.get("playerSubteamId", 0),
            "gameEndedInEarlySurrender": bool(s.get("gameEndedInEarlySurrender")),
            "perks": {"styles": [
                {"style": s.get("perkPrimaryStyle"),
                 "selections": [{"perk": s.get(f"perk{i}")} for i in range(4) if s.get(f"perk{i}")]},
                {"style": s.get("perkSubStyle"),
                 "selections": [{"perk": s.get(f"perk{i}")} for i in (4, 5) if s.get(f"perk{i}")]},
            ]},
        }
        for i in range(6):
            part[f"item{i}"] = s.get(f"item{i}", 0)
        parts.append(part)
    start = d.get("gameCreation") or 0
    return {
        # 内战用 CUSTOM_ 前缀；匹配对局用和 Riot API 一样的 ID（NA1_xxx），两边来源会自动去重
        "metadata": {"matchId": (f"CUSTOM_{d.get('platformId', 'NA1')}_{d['gameId']}"
                                 if d.get("gameType") == "CUSTOM_GAME"
                                 else f"{d.get('platformId', 'NA1')}_{d['gameId']}")},
        "info": {"gameCreation": start, "gameStartTimestamp": start,
                 "gameEndTimestamp": start + int(d.get("gameDuration", 0)) * 1000,
                 "gameDuration": d.get("gameDuration", 0), "queueId": d.get("queueId", 0),
                 "gameMode": d.get("gameMode"), "mapId": d.get("mapId"), "participants": parts},
    }


# ---------------------------------------------------------------- 发送
def read_env(path: Path) -> dict:
    env = {}
    if path.exists():
        for line in path.read_text("utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def bot_id_from_token(token: str) -> str:
    """Discord bot token 的第一段就是 bot 的用户 ID（base64）。"""
    try:
        head = token.split(".")[0]
        return base64.b64decode(head + "=" * (-len(head) % 4)).decode()
    except Exception:
        return ""


def post(url: str, token: str, payload: dict) -> dict:
    """直连模式：POST 给 bot 的接收接口。"""
    req = urllib.request.Request(url.rstrip("/") + "/custom-game", method="POST",
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json",
                                          "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def webhook_body(bot_id: str, payload: dict) -> tuple[bytes, str]:
    """webhook 消息：@bot（这样 bot 不需要额外权限就能读附件）+ 一个 JSON 附件。"""
    mid = payload["metadata"]["matchId"]
    meta = {"content": f"<@{bot_id}> {mid}", "allowed_mentions": {"users": [bot_id]},
            "attachments": [{"id": 0, "filename": "custom_game.json"}]}
    b = uuid.uuid4().hex
    crlf = chr(13) + chr(10)                       # multipart 规定用 CRLF 换行
    head = crlf.join([
        f"--{b}", 'Content-Disposition: form-data; name="payload_json"',
        "Content-Type: application/json", "", json.dumps(meta),
        f"--{b}", 'Content-Disposition: form-data; name="files[0]"; filename="custom_game.json"',
        "Content-Type: application/json", "", ""])
    tail = f"{crlf}--{b}--{crlf}"
    body = head.encode() + json.dumps(payload, ensure_ascii=False).encode() + tail.encode()
    return body, f"multipart/form-data; boundary={b}"


# ---------------------------------------------------------------- 签名（防伪造，2026-12-02）
# 第一次运行时生成一个随机暗号（helper_config.json 的 helper_key），绑定时随绑定码交给小魄罗；
# 之后每发一局都用它对数据算 HMAC 签名，小魄罗核对签名就知道是谁发的、有没有被伪造。
# 算法必须和 bot 的 aram/helper_auth.py 一模一样：改的时候两边一起改。
def helper_secret() -> str:
    import secrets
    key = load_config().get("helper_key")
    if not (isinstance(key, str) and len(key) >= 32):
        key = secrets.token_hex(32)
        save_config_value("helper_key", key)
    return key


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def sign_payload(payload: dict, secret: str | None = None) -> dict:
    """在要发的数据里加上 "auth"：{"id": 助手编号, "sig": 对其余内容的 HMAC-SHA256}。"""
    import hashlib
    import hmac
    secret = secret or helper_secret()
    body = {k: v for k, v in payload.items() if k != "auth"}
    sig = hmac.new(secret.encode("utf-8"), canonical(body), hashlib.sha256).hexdigest()
    return {**body, "auth": {"id": hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16], "sig": sig}}


def post_webhook(webhook_url: str, bot_id: str, payload: dict) -> dict:
    body, ctype = webhook_body(bot_id, payload)
    sep = "&" if "?" in webhook_url else "?"
    req = urllib.request.Request(webhook_url + sep + "wait=true", method="POST", data=body,
                                 headers={"Content-Type": ctype, "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def load_state() -> set[str]:
    try:
        return set(json.loads(STATE_FILE.read_text("utf-8")))
    except Exception:
        return set()


def save_state(sent: set[str]) -> None:
    STATE_FILE.write_text(json.dumps(sorted(sent)), "utf-8")


MODE_NAMES = {k: n for k, n, _q in SEND_MODE_TABLE}


def _mark_sent(label: str, key: str) -> None:
    STATUS["sent"] += 1
    log(f"已发送{label} {key}")
    set_status(f"运行中 · 本次已发送 {STATUS['sent']} 局 · 最近 {time.strftime('%H:%M')}")


def wanted_mode(g: dict, modes) -> str | None:
    """这局属于勾选了的哪个模式；没勾选 / 不认识就是 None。"""
    mode = "custom" if is_custom(g) else matched_mode(g)
    return mode if mode in modes else None


def send_game(lcu: Lcu, send, sent: set[str], g: dict, modes, detail: dict | None = None) -> bool:
    """发一局（g 是对局历史列表里的一项，或者对局详情本身）。发了返回 True。"""
    mode = wanted_mode(g, modes)
    key = str(g.get("gameId"))
    if mode is None or key in sent:
        return False
    detail = detail or lcu.game(g["gameId"])
    if mode == "custom" and human_count(detail) < 2:
        sent.add(key)
        log(f"跳过 {key}：真人少于 2 个")
        return False
    payload = to_match_v5(detail)
    add_eog(payload, detail.get("gameId"))
    send(payload)
    sent.add(key)
    _mark_sent(MODE_NAMES[mode], key)
    return True


# 打完一局后，客户端的「对局历史列表」要过 1~4 分钟才出现这一局，但单局详情（/games/{id}）通常早就能读到。
# 所以在结算页面拿到 gameId 后，直接每 5 秒读一次这局的详情，读到就发，不等列表。
PENDING: dict = {}                 # {gameId: 第一次看到它的时间（time.monotonic）}
PENDING_MAX_SECONDS = 15 * 60      # 15 分钟还读不到就不管了（交给列表那边）


def send_pending(lcu: Lcu, send, sent: set[str], modes=None) -> None:
    modes = SEND_MODES if modes is None else modes
    for gid, since in list(PENDING.items()):
        if str(gid) in sent or time.monotonic() - since > PENDING_MAX_SECONDS:
            PENDING.pop(gid, None)
            continue
        try:
            detail = lcu.game(gid)
        except Exception:
            continue                                     # 还没准备好（404），下次再试
        if not (detail or {}).get("participants"):
            continue
        PENDING.pop(gid, None)
        if time.time() * 1000 - (detail.get("gameCreation") or 0) > FRESH_HOURS * 3600 * 1000:
            continue                                     # 刚启动时读到的旧结算页面，不补发
        if send_game(lcu, send, sent, detail, modes, detail=detail):
            log(f"结算后 {time.monotonic() - since:.0f} 秒读到对局详情，已直接发送")
            save_state(sent)


def run_once(lcu: Lcu, send, sent: set[str], backfill: bool, modes=None) -> None:
    """看一遍最近的对局，把勾选了的模式里还没发过的发出去。"""
    modes = SEND_MODES if modes is None else modes
    now_ms = time.time() * 1000
    fresh_ms = FRESH_HOURS * 3600 * 1000
    for g in lcu.recent_games():
        if not backfill and now_ms - (g.get("gameCreation") or 0) > fresh_ms:
            if str(g["gameId"]) not in sent and wanted_mode(g, modes):
                sent.add(str(g["gameId"]))                  # 老对局不补发（要补发用 --backfill）
            continue
        send_game(lcu, send, sent, g, modes)
    if "tft" in modes:
        for g in lcu.tft_games():
            info = g.get("json") or {}
            mid = (g.get("metadata") or {}).get("match_id") or f"NA1_{info.get('gameId')}"
            key = f"tft:{mid}"
            if key in sent:
                continue
            # 客户端给的 game_datetime 是字符串形式的毫秒数（'1794476067915'）
            if not backfill and now_ms - to_ms(info.get("game_datetime") or info.get("gameCreation")) > fresh_ms:
                sent.add(key)
                continue
            send({"metadata": {"matchId": f"TFT_{mid}"}, "info": info})
            sent.add(key)
            _mark_sent("云顶之弈", mid)
    save_state(sent)


# 结算页面（打完一局后的统计界面）里有对局历史没有的数据：给队友的护盾。
# 每 5 秒看一眼，在结算页面就记下来；发这局时附上。{gameId: {puuid 或 小写 Riot ID: {"shield": 数}}}
EOG_CACHE: dict = {}
# 快打完到结算这几个阶段每秒看一次（有人一打完就点「再来一局」，结算页面停不了几秒）
END_PHASES = ("InProgress", "WaitingForStats", "PreEndOfGame", "EndOfGame")
FAST_SECONDS = 5
END_SECONDS = 1


def _stat(stats: dict, *words) -> int | None:
    """在结算数据里找名字同时带这些词的字段（例如 SHIELD + TEAMMATE），不用事先知道准确的字段名。

    客户端同时给大写（TOTAL_DAMAGE_SHIELDED_ON_TEAMMATES）和小写（totalDamageShieldedOnTeammates）两份，
    万一其中一份是不再更新的旧字段（一直是 0），取较大的那个。"""
    found = [int(v) for k, v in stats.items()
             if all(w in str(k).upper() for w in words) and isinstance(v, (int, float))]
    return max(found) if found else None


def parse_eog(block: dict) -> tuple[int | None, dict, list[str]]:
    """结算数据 → (gameId, {玩家: {"shield": 护盾}}, 带 HEAL/SHIELD 的字段名)。"""
    out, keys = {}, set()
    for team in block.get("teams") or []:
        for pl in team.get("players") or []:
            stats = pl.get("stats") or {}
            keys.update(k for k in stats if "SHIELD" in str(k).upper() or "HEAL" in str(k).upper())
            shield = _stat(stats, "SHIELD", "TEAMMATE")
            if shield is None:
                shield = _stat(stats, "SHIELD", "ALL")
            if shield is None:
                continue
            for who in (pl.get("puuid"), f"{pl.get('riotIdGameName') or pl.get('gameName') or ''}#"
                        f"{pl.get('riotIdTagLine') or pl.get('tagLine') or ''}".lower(),
                        (pl.get("summonerName") or "").lower()):
                if who and who != "#":
                    out[who] = {"shield": shield}
    return block.get("gameId"), out, sorted(keys)


def capture_eog(lcu: "Lcu") -> str | None:
    """读结算数据，记下这局的护盾（每局只记一次）。返回客户端现在的阶段。

    不管在不在结算页面都试着读：客户端离开结算页面后，上一局的结算数据通常还能读到，
    这样一打完就点「再来一局」的人也不会漏。"""
    try:
        phase = lcu.get("/lol-gameflow/v1/gameflow-phase")
    except Exception:
        return None
    try:
        block = lcu.get("/lol-end-of-game/v1/eog-stats-block") or {}
    except Exception:
        return phase                       # 这时候没有结算数据（404）
    gid, data, keys = parse_eog(block)
    if gid and gid not in EOG_CACHE:
        EOG_CACHE[gid] = data
        PENDING.setdefault(gid, time.monotonic())        # 马上去读这局的详情（见 send_pending）
        log(f"记下结算页面数据（{len(data)} 人有护盾数据；字段：{'、'.join(keys) or '无'}）")
        while len(EOG_CACHE) > 20:
            EOG_CACHE.pop(next(iter(EOG_CACHE)))
    return phase


def add_eog(payload: dict, game_id) -> None:
    """把结算页面记下的护盾填进要发的对局（Match-V5 的字段名 totalDamageShieldedOnTeammates）。"""
    data = EOG_CACHE.get(game_id)
    if not data:
        return
    for p in payload["info"]["participants"]:
        rid = f"{p.get('riotIdGameName', '')}#{p.get('riotIdTagline', '')}".lower()
        hit = data.get(p.get("puuid")) or data.get(rid) or data.get((p.get("riotIdGameName") or "").lower())
        if hit and hit.get("shield") is not None:
            p["totalDamageShieldedOnTeammates"] = hit["shield"]


def to_ms(v) -> int:
    """毫秒时间戳：数字或数字字符串都行，读不出来就是 0。"""
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def live_payload(lcu: Lcu) -> dict | None:
    """正在进行的对局里自己用的英雄（给 /出装 的「正在玩」用）；不在游戏里返回 None。"""
    if lcu.get("/lol-gameflow/v1/gameflow-phase") != "InProgress":
        return None
    data = (lcu.get("/lol-gameflow/v1/session") or {}).get("gameData") or {}
    me = lcu.get("/lol-summoner/v1/current-summoner") or {}
    puuid, game_id = me.get("puuid"), data.get("gameId")
    picks = list(data.get("playerChampionSelections") or []) + \
        list(data.get("teamOne") or []) + list(data.get("teamTwo") or [])
    champ = next((p.get("championId") for p in picks if p.get("puuid") == puuid and p.get("championId")), None)
    if not (puuid and game_id and champ):
        return None
    riot_id = f"{me.get('gameName', '')}#{me.get('tagLine', '')}"
    return {"metadata": {"matchId": f"LIVE_NA1_{game_id}"},
            "info": {"live": True, "gameId": game_id, "queueId": (data.get("queue") or {}).get("id"),
                     "puuid": puuid, "riotId": riot_id, "championId": champ,
                     "ts": int(time.time() * 1000)}}


def send_live(lcu: Lcu, send, live_sent: set) -> None:
    """每局只发一次。"""
    payload = live_payload(lcu)
    if payload and payload["info"]["gameId"] not in live_sent:
        send(payload)
        live_sent.add(payload["info"]["gameId"])
        log(f"已告诉 bot 这局用的英雄（{payload['info']['championId']}）")


# ---------------------------------------------------------------- 开局情报
# 游戏一开始（读条）就查对面 5 个人最近 20 局，发给小魄罗（它挑出开黑、胜率特别高这些，文字 + 语音播报）。
# 查法和你在客户端里点开别人的战绩页一样，是客户端替我们去问的；不拿登录凭证直连 Riot 的服务器。
# 每查一个人约 1~2 秒，读条大约 1 分钟，来得及。在另一个线程里查，不耽误记结算。
INTEL_GAMES = 20
INTEL_STATE: dict = {"done": set(), "busy": False, "logged_keys": False}


def compact_history(games: list) -> list[dict]:
    """客户端战绩列表（每局只有这个人自己）→ 小魄罗要的几样，越短越好。从新到旧。"""
    out = []
    for g in games:
        p = (g.get("participants") or [{}])[0]
        st = p.get("stats") or {}
        out.append({"g": g.get("gameId"), "q": g.get("queueId"), "c": p.get("championId"),
                    "w": 1 if st.get("win") else 0, "k": st.get("kills", 0), "d": st.get("deaths", 0),
                    "a": st.get("assists", 0), "dmg": st.get("totalDamageDealtToChampions", 0),
                    "t": p.get("teamId"), "dur": g.get("gameDuration", 0)})
    return sorted(out, key=lambda x: -(x["g"] or 0))


def player_riot_id(lcu: Lcu, entry: dict) -> str:
    """对局里一个人的 Riot ID：先看对局数据里有没有，没有就问客户端。"""
    name, tag = entry.get("gameName"), entry.get("tagLine")
    if not name:
        try:
            s = lcu.get(f"/lol-summoner/v2/summoners/puuid/{entry['puuid']}") or {}
            name, tag = s.get("gameName"), s.get("tagLine")
        except Exception:
            pass
    return f"{name}#{tag}" if name else (entry.get("summonerName") or "?")


def live_get(path: str, timeout: float = 5):
    """游戏本身在 127.0.0.1:2999 开的只读接口（liveclientdata，游戏加载好以后才有，证书是自签的）。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with urllib.request.urlopen("https://127.0.0.1:2999/liveclientdata/" + path, context=ctx, timeout=timeout) as r:
        return json.load(r)


def live_enemies(lcu: Lcu, me_riot_id: str) -> list[dict] | None:
    """备用：游戏加载好以后，游戏本身在 127.0.0.1:2999 开一个只读接口，能拿到 10 个人的 Riot ID 和队伍
    （ORDER = 蓝 100，CHAOS = 红 200）；再用 Riot ID 问客户端换 PUUID。还没加载好就是 None（下次再试）。"""
    try:
        plist = live_get("playerlist")
    except Exception:
        return None
    rid = lambda q: f"{q.get('riotIdGameName', '')}#{q.get('riotIdTagLine', '')}"      # noqa: E731
    try:                                           # 游戏接口给的是英雄名（客户端语言），换成英雄 ID
        champ_ids = {c["name"]: c["id"] for c in lcu.get("/lol-game-data/assets/v1/champion-summary.json") or []}
    except Exception:
        champ_ids = {}
    team = {q.get("team") for q in plist if rid(q).lower() == me_riot_id.lower()}
    out = []
    for q in plist:
        if q.get("team") in team or not q.get("riotIdGameName"):
            continue
        try:
            s = lcu.get("/lol-summoner/v1/summoners?name=" + urllib.parse.quote(rid(q))) or {}
        except Exception:
            continue
        if s.get("puuid"):
            out.append({"puuid": s["puuid"], "riotId": rid(q), "championId": champ_ids.get(q.get("championName")),
                        "teamId": 100 if q.get("team") == "ORDER" else 200})
    return out


def intel_payload(lcu: Lcu, modes) -> dict | None:
    """正在读条 / 进行中的匹配对局：10 个人 + 对面每个人最近 20 局。不是要发的模式就是 None。"""
    if lcu.get("/lol-gameflow/v1/gameflow-phase") != "InProgress":
        return None
    data = (lcu.get("/lol-gameflow/v1/session") or {}).get("gameData") or {}
    queue = (data.get("queue") or {}).get("id")
    game_id = data.get("gameId")
    mode = matched_mode({"gameType": "MATCHED_GAME", "queueId": queue})
    if not game_id or mode not in modes or mode in ("arena", "tft", "custom"):
        return None
    me_info = lcu.get("/lol-summoner/v1/current-summoner") or {}
    me = me_info.get("puuid")
    teams = {100: list(data.get("teamOne") or []), 200: list(data.get("teamTwo") or [])}
    if not INTEL_STATE["logged_keys"]:             # 第一次记一下客户端给了哪些字段（排查用）
        sample = (teams[100] or teams[200] or [{}])[0]
        log(f"开局情报：对局数据里每个人有这些字段：{'、'.join(sorted(sample))}")
        INTEL_STATE["logged_keys"] = True
    mine = next((tid for tid, ps in teams.items() if any(p.get("puuid") == me for p in ps)), None)
    if mine is None:
        return None
    players = [{"puuid": e["puuid"], "riotId": player_riot_id(lcu, e), "championId": e.get("championId"),
                "teamId": tid}
               for tid, ps in teams.items() for e in ps if e.get("puuid")]
    if not any(p["teamId"] != mine for p in players):     # 对局数据里没有对面的人：等游戏加载好再拿
        extra = live_enemies(lcu, f"{me_info.get('gameName', '')}#{me_info.get('tagLine', '')}")
        if extra is None:
            raise IntelNotReady
        players += extra
    history = {}
    for p in players:
        if p["teamId"] == mine:
            continue
        try:
            got = lcu.get(f"/lol-match-history/v1/products/lol/{p['puuid']}/matches"
                          f"?begIndex=0&endIndex={INTEL_GAMES - 1}")
            history[p["puuid"]] = compact_history((got.get("games") or {}).get("games") or [])[:INTEL_GAMES]
        except Exception as e:                     # 查不到这个人（隐藏了战绩之类）：跳过
            log(f"开局情报：查不到 {p['riotId']} 的战绩（{e}）")
    if not history:
        return None
    return {"metadata": {"matchId": f"INTEL_NA1_{game_id}"},
            "info": {"gameId": game_id, "queueId": queue, "ts": int(time.time() * 1000), "puuid": me,
                     "players": players, "history": history}}


class IntelNotReady(Exception):
    """对面是谁还拿不到（游戏还在加载）：过几秒再试。"""


INTEL_RETRY_SECONDS = 4 * 60      # 开局 4 分钟内还拿不到对面是谁，就不查了


def maybe_send_intel(lcu: Lcu, send, modes=None) -> None:
    """进了对局、这局还没发过：开一个线程去查、去发（每局只发一次）。"""
    import threading
    if INTEL_STATE["busy"]:
        return
    try:
        data = (lcu.get("/lol-gameflow/v1/session") or {}).get("gameData") or {}
    except Exception:
        return
    game_id = data.get("gameId")
    if not game_id or game_id in INTEL_STATE["done"]:
        return
    first = INTEL_STATE.setdefault("first_try", {}).setdefault(game_id, time.monotonic())
    INTEL_STATE["busy"] = True

    def work():
        try:
            t0 = time.monotonic()
            payload = intel_payload(lcu, SEND_MODES if modes is None else modes)
            INTEL_STATE["done"].add(game_id)
            if payload:
                send(payload)
                log(f"开局情报：查了对面 {len(payload['info']['history'])} 个人，"
                    f"用了 {time.monotonic() - t0:.0f} 秒，已发给小魄罗")
        except IntelNotReady:
            if time.monotonic() - first > INTEL_RETRY_SECONDS:
                INTEL_STATE["done"].add(game_id)
                log("开局情报：一直拿不到对面是谁，这局不查了")
        except Exception as e:
            INTEL_STATE["done"].add(game_id)
            log(f"开局情报失败：{e}")
        finally:
            INTEL_STATE["busy"] = False
    threading.Thread(target=work, daemon=True).start()


def bind_payload(lcu: Lcu, code: str) -> dict:
    """绑定码：告诉 bot「这台电脑上登录的是哪个号」，bot 收到后 10 分钟内谁输入这个码就绑给谁。"""
    me = lcu.get("/lol-summoner/v1/current-summoner") or {}
    if not me.get("puuid") or not me.get("gameName"):
        raise RuntimeError("读不到客户端登录的账号")
    return {"metadata": {"matchId": f"BIND_NA1_{code}"},
            "info": {"bind": True, "code": code, "puuid": me["puuid"],
                     "riotId": f"{me['gameName']}#{me.get('tagLine', '')}",
                     "ts": int(time.time() * 1000),
                     "key": helper_secret()}}       # 暗号：/绑定 后小魄罗记下，用来核对以后每一局的签名


def request_bind_code(send) -> tuple[str, str]:
    """生成绑定码发给 bot，返回 (码, 账号)。客户端没开、发送失败都会抛出带中文说明的异常。"""
    import secrets
    client = find_client()
    if not client:
        raise RuntimeError("没找到 LOL 客户端：先打开客户端并登录你要绑定的号，再点「绑定 Discord」")
    code = f"{secrets.randbelow(10 ** 6):06d}"
    payload = bind_payload(Lcu(*client), code)
    send(payload)
    save_config_value("bound_signed", True)        # 用新方式（带暗号）申请过绑定码了：不再提醒
    riot_id = payload["info"]["riotId"]
    log(f"已申请绑定码（账号 {riot_id}）")
    return code, riot_id


def bind_command(code: str) -> str:
    """复制到剪贴板的整条命令：在 Discord 输入框里粘贴就是带好参数的 /绑定。"""
    return f"/绑定 绑定码:{code}"


def copy_to_clipboard(text: str) -> None:
    try:
        subprocess.run("clip", input=text.encode("utf-16-le"), check=False,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        pass


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=f"{APP_NAME}：把 LOL 内战和大乱斗的结算发给 Discord bot")
    ap.add_argument("--webhook", help="对战数据频道的 webhook 链接")
    ap.add_argument("--bot-id", help="bot 的用户 ID（webhook 模式要 @它）")
    ap.add_argument("--url", help="不用 webhook 时：bot 的地址，例如 http://127.0.0.1:8765")
    ap.add_argument("--token", help="不用 webhook 时：和 bot 的 COMPANION_TOKEN 一样的密钥")
    ap.add_argument("--dry-run", type=int, metavar="GAME_ID", help="只转换并打印这一局，不发送")
    ap.add_argument("--backfill", action="store_true", help="补发客户端历史里所有内战")
    ap.add_argument("--console", action="store_true", help="在命令行窗口里运行（不用托盘）")
    ap.add_argument("--bind", action="store_true", help="申请一个 Discord 绑定码，打印出来就退出")
    ap.add_argument("--after-update", type=int, metavar="PID", help=argparse.SUPPRESS)
    ap.add_argument("--check-update", action="store_true", help="检查一次更新，结果写进日志就退出（测试用）")
    ap.add_argument("--overlay-demo", type=int, nargs="?", const=20, metavar="秒",
                    help="用假的选人数据显示胜率 overlay 几秒钟（看效果用）")
    ap.add_argument("--overlay-only", action="store_true",
                    help="只显示英雄胜率 overlay、不发送对局（和正在运行的助手一起开，测试用）")
    return ap.parse_args(argv)


def load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text("utf-8"))
    except Exception:
        return {}


def save_config_value(key: str, value) -> None:
    """往 helper_config.json 里写一项（保留里面的其他设置）。"""
    cfg = load_config()
    cfg[key] = value
    try:
        CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), "utf-8")
    except OSError as e:
        log(f"保存设置失败：{e}")


def save_send_modes() -> None:
    """托盘里改了「发送哪些对局」：写回 helper_config.json（保留里面的其他设置）。"""
    cfg = load_config()
    cfg["modes"] = sorted(SEND_MODES)
    try:
        CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), "utf-8")
    except OSError as e:
        log(f"保存设置失败：{e}")


# 发给群友的 helper_config.json 里，webhook 链接和 bot ID 编码成一串（"key"），打开文件看不到链接。
# 只防随手看到，防不住专门破解的人（助手自己要用这个链接，总得能解出来）；被滥用就在 Discord 里重建 webhook。
_KEY_SALT = b"ARAM-helper-config"


def encode_secret(data: dict) -> str:
    raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
    mixed = bytes(b ^ _KEY_SALT[i % len(_KEY_SALT)] for i, b in enumerate(raw))
    return base64.urlsafe_b64encode(mixed).decode("ascii")


def decode_secret(text: str) -> dict:
    try:
        mixed = base64.urlsafe_b64decode(text.encode("ascii"))
        raw = bytes(b ^ _KEY_SALT[i % len(_KEY_SALT)] for i, b in enumerate(mixed))
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {}


def make_sender(args):
    """读配置，返回 (发送函数, 发到哪)，并载入要发送的模式。配置不全时 sys.exit 带中文说明。"""
    env = read_env(HERE.parent / ".env")
    cfg = load_config()
    secret = decode_secret(cfg["key"]) if cfg.get("key") else {}
    webhook = args.webhook or secret.get("webhook_url") or cfg.get("webhook_url") or env.get("CUSTOM_WEBHOOK_URL", "")
    bot_id = (args.bot_id or secret.get("bot_id") or cfg.get("bot_id")
              or bot_id_from_token(env.get("DISCORD_TOKEN", "")))
    known = {k for k, _n, _q in SEND_MODE_TABLE}
    SEND_MODES.clear()
    if cfg.get("send_all_v2"):
        SEND_MODES.update(m for m in (cfg.get("modes") or DEFAULT_SEND_MODES) if m in known)
    else:
        # 以前「勾上的才发」，默认只有大乱斗和内战，常常和 Discord 里的设置对不上：升级后改成全部发一次
        SEND_MODES.update(DEFAULT_SEND_MODES)
        save_send_modes()
        save_config_value("send_all_v2", True)
    url = args.url or env.get("COMPANION_URL") or f"http://127.0.0.1:{env.get('COMPANION_PORT', '8765')}"
    token = args.token or env.get("COMPANION_TOKEN", "")
    SENDER["bot_id"] = str(bot_id) if bot_id else None
    if webhook and not args.url:
        if not bot_id:
            sys.exit("webhook 模式缺少 bot ID：在 helper_config.json 里填 bot_id，或用 --bot-id")
        return (lambda payload: post_webhook(webhook, bot_id, sign_payload(payload))), "Discord webhook"
    if token:
        return (lambda payload: post(url, token, sign_payload(payload))), f"bot {url}"
    sys.exit("还没配置：把 webhook 链接填进旁边的 helper_config.json（或用 --webhook）")


def worker(send, backfill: bool, stop) -> None:
    """后台循环：每 30 秒看一次客户端的对局历史；每 5 秒看一眼是不是在结算页面（记护盾）。
    stop 是 threading.Event，设置后退出。"""
    sent = load_state()
    live_sent: set = set()                 # 已经发过「正在用的英雄」的对局
    waiting = False
    last_full, client = 0.0, None
    while not stop.is_set():
        if time.monotonic() - last_full < POLL_SECONDS:
            phase = None
            if client:                     # 用上一次找到的客户端（找客户端可能要开子进程，别每 5 秒找一次）
                lcu = Lcu(*client)
                phase = capture_eog(lcu)
                if phase == "InProgress":
                    maybe_send_intel(lcu, send)    # 开局情报（每局一次，在另一个线程里查）
                if PENDING:
                    try:
                        send_pending(lcu, send, sent)
                    except Exception as e:     # 发送失败：留给下面每 30 秒一次的完整检查
                        log(f"直接发送失败：{e}")
            stop.wait(END_SECONDS if phase in END_PHASES else FAST_SECONDS)
            continue
        last_full = time.monotonic()
        client = find_client()
        CLIENT["conn"] = client
        if not client:
            if not waiting:
                log("等待 LOL 客户端启动…")
                set_status("等待 LOL 客户端启动…")
                waiting = True
        else:
            if waiting or STATUS["text"].startswith(("启动中", "等待")):
                set_status("运行中 · 已连上 LOL 客户端")
            waiting = False
            try:
                lcu = Lcu(*client)
                run_once(lcu, send, sent, backfill)
                backfill = False
                send_live(lcu, send, live_sent)
            except urllib.error.HTTPError as e:
                msg = {401: "被拒绝：密钥或 webhook 链接不对", 404: "webhook 不存在（被删了？）",
                       429: "发得太快，稍后重试"}.get(e.code, f"发送失败：HTTP {e.code}")
                log(msg)
                set_status(msg)
            except urllib.error.URLError as e:
                log(f"连不上（没网、bot 没开，或客户端正在重启）：{e.reason}")
                set_status("连不上网络，稍后重试")
            except Exception as e:
                log(f"出错：{e}")
                set_status(f"出错：{e}")
        stop.wait(FAST_SECONDS)


# ---------------------------------------------------------------- 自动更新
UPDATE: dict = {"manifest": None}          # 检查到的新版本：{"version", "url", "sha256", "notes"}
AUTO_UPDATE = {"on": True}                 # 托盘「自动更新」：开着就空闲时自己装新版本（默认开）
UPDATE_CHECK_HOURS = 2
# 自动更新只在客户端空闲时做：这些阶段里在选人、打游戏、读结算，重启会打断（也可能漏发这局）
BUSY_PHASES = {"ChampSelect", "GameStart", "InProgress", "Reconnect", "WaitingForStats", "PreEndOfGame", "EndOfGame"}


def update_allowed(phase, pending: bool) -> bool:
    """现在能不能自动更新（重启助手）：不在选人 / 游戏 / 结算里，也没有还没发出去的对局。"""
    return phase not in BUSY_PHASES and not pending


def client_phase():
    """客户端现在在哪个阶段（没开客户端、读不到都是 None）。"""
    conn = CLIENT.get("conn")
    if not conn:
        return None
    try:
        return Lcu(*conn).get("/lol-gameflow/v1/gameflow-phase")
    except Exception:
        return None


def version_tuple(v: str) -> tuple:
    return tuple(int(x) if x.isdigit() else 0 for x in str(v).split("."))


def update_url() -> str:
    return load_config().get("update_url") or DEFAULT_UPDATE_URL


def https_context() -> ssl.SSLContext:
    """连 GitHub 用的证书：便携版和打包的 exe 里都带了 certifi 的证书库。

    只用 Windows 自带的证书时，有的电脑缺 GitHub 证书的上级证书，会报
    CERTIFICATE_VERIFY_FAILED（unable to get issuer certificate），检查更新就失败。"""
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()


# 更新公告：小魄罗和对战助手的更新说明（CHANGELOG.md 部署时同步到公开仓库的 news.json）
NEWS_URL = "https://raw.githubusercontent.com/KirinFeng/aram-helper/main/news.json"


def fetch_news() -> list[dict]:
    """[{"id": "2026-11-18.2", "items": ["…", …]}, …]，最新的在前。"""
    req = urllib.request.Request(load_config().get("news_url") or NEWS_URL, headers={"User-Agent": "aram-helper"})
    with urllib.request.urlopen(req, timeout=15, context=https_context()) as r:
        data = json.loads(r.read().decode("utf-8"))
    return [n for n in data.get("news") or [] if isinstance(n, dict) and n.get("id") and n.get("items")]


def news_text(news: list[dict], n: int = 4) -> str:
    return "\n\n".join(f"【{e['id']}】\n" + "\n".join(f"• {i}" for i in e["items"]) for e in news[:n])


def check_update(url: str | None = None, portable: bool | None = None) -> dict | None:
    """有比现在新的版本就返回它的说明，没有就是 None。

    latest.json 里 url / sha256 是旧版 exe 的下载地址和校验值；py_url / py_sha256 是便携版要换的源码。
    便携版只认带 py_url 的版本说明（更早的 Release 只有 exe）。"""
    portable = PORTABLE if portable is None else portable
    req = urllib.request.Request(url or update_url(), headers={"User-Agent": "aram-helper"})
    with urllib.request.urlopen(req, timeout=15, context=https_context()) as r:
        manifest = json.loads(r.read().decode("utf-8-sig"))
    if not all(isinstance(manifest.get(k), str) for k in ("version", "url", "sha256")):
        raise RuntimeError("版本说明格式不对")
    usable = not portable or all(isinstance(manifest.get(k), str) for k in ("py_url", "py_sha256"))
    if usable and version_tuple(manifest["version"]) > version_tuple(HELPER_VERSION):
        UPDATE["manifest"] = manifest
        return manifest
    UPDATE["manifest"] = None
    return None


def download_update(manifest: dict, exe: Path) -> Path:
    """下载新版 exe 到旁边的临时文件，校验 SHA-256（防止下载不完整或被篡改），返回临时文件。"""
    return download_verified(manifest["url"], manifest["sha256"], exe.with_name(exe.stem + ".new"))


def update_source(manifest: dict, script: Path = SCRIPT) -> None:
    """便携版更新：下载新的源码、校验，再换掉 runtime\\ 里的旧源码（运行中的 .py 可以直接覆盖）。"""
    tmp = download_verified(manifest["py_url"], manifest["py_sha256"], script.with_name(script.name + ".new"))
    try:
        compile(tmp.read_bytes(), str(script), "exec")          # 万一文件坏了，别换上去以后打不开
        os.replace(tmp, script)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def download_verified(url: str, sha256: str, tmp: Path) -> Path:
    """下载到 tmp，校验 SHA-256（防止下载不完整或被篡改），返回 tmp。"""
    import hashlib
    h = hashlib.sha256()
    req = urllib.request.Request(url, headers={"User-Agent": "aram-helper"})
    with urllib.request.urlopen(req, timeout=60, context=https_context()) as r, open(tmp, "wb") as f:
        total = 0
        while chunk := r.read(1 << 16):
            total += len(chunk)
            if total > 200 * 1024 * 1024:
                raise RuntimeError("下载的文件太大")
            h.update(chunk)
            f.write(chunk)
    if h.hexdigest().lower() != sha256.lower():
        tmp.unlink(missing_ok=True)
        raise RuntimeError("下载的文件校验不对（可能没下载完整），请稍后再试")
    return tmp


def swap_exe(tmp: Path, exe: Path) -> None:
    """正在运行的 exe 不能覆盖，但可以改名：旧的改成 .old，新的放到原来的名字。"""
    old = exe.with_name(exe.stem + ".old")
    old.unlink(missing_ok=True)
    exe.rename(old)
    try:
        tmp.rename(exe)
    except OSError:
        old.rename(exe)                   # 换不过去就把旧的放回来
        raise


def cleanup_old_exe() -> None:
    """新版启动后删掉上一版留下的 .old。"""
    if FROZEN:
        exe = Path(sys.executable)
        try:
            exe.with_name(exe.stem + ".old").unlink(missing_ok=True)
        except OSError:
            pass


def restart_new(exe: Path) -> None:
    """启动新版（它会先等这个进程退出，再接手）。便携版的 exe 是 pythonw.exe，要带上源码的路径。"""
    cmd = [str(exe), *([str(SCRIPT)] if PORTABLE else []), "--after-update", str(os.getpid())]
    subprocess.Popen(cmd, cwd=str(HERE), creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))


def wait_for_exit(pid: int, seconds: float = 20) -> None:
    """更新后的新进程：等旧进程退出（否则「只能运行一个」会把新进程挡掉）。"""
    try:
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x00100000, False, pid)      # SYNCHRONIZE
        if h:
            ctypes.windll.kernel32.WaitForSingleObject(h, int(seconds * 1000))
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:
        time.sleep(3)


# ---------------------------------------------------------------- 后台模式（托盘图标）
AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "ARAM对战助手"


def autostart_enabled() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as k:
            winreg.QueryValueEx(k, AUTOSTART_NAME)
            return True
    except OSError:
        return False


def fix_autostart() -> None:
    """开了开机自启，但记的不是现在这个程序（比如从旧版 exe 换成了便携版、或者挪了文件夹）：改成现在的。"""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as k:
            value = winreg.QueryValueEx(k, AUTOSTART_NAME)[0]
    except OSError:
        return
    if (FROZEN or PORTABLE) and value != f'"{sys.executable}"':
        set_autostart(True)
        log(f"开机自启改成了 {sys.executable}（原来是 {value}）")


def set_autostart(on: bool) -> None:
    """开机自动启动：只在当前用户的「启动项」里加 / 删一条，用户在托盘菜单里自己开关。"""
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ, f'"{sys.executable}"')
        else:
            try:
                winreg.DeleteValue(k, AUTOSTART_NAME)
            except OSError:
                pass


# ---------------------------------------------------------------- 桌面快捷方式和图标（2026-12-03）
# 便携版的 对战助手.exe 是官方 pythonw.exe 改名，不能把图标打进去（签名会失效），快捷方式默认就是 Python 图标。
# 所以把「斗」字图标写成 对战助手-<指纹>.ico 放在 exe 旁边，快捷方式指向它。快捷方式用 ctypes 调 Windows 的
# IShellLink 写，不用 PowerShell / VBS（开着「智能应用控制」的电脑会拦没签名的脚本）。
ICON_FILE_PREFIX = "对战助手"
SHORTCUT_NAME = "对战助手.lnk"
OLD_EXE_NAMES = ("对战助手.exe", "对战助手（ARAM群专用）.exe")   # 便携版、旧版 PyInstaller exe




def icon_file_name(ico: bytes = None) -> str:
    """图标文件名带上内容的指纹：换了图标就换文件名。Windows 按路径缓存快捷方式的图标，
    文件名不变的话只改内容，桌面上会一直是旧图标（2026-12-06 试过，重存快捷方式、通知资源管理器都没用）。"""
    import hashlib
    return f"{ICON_FILE_PREFIX}-{hashlib.sha1(ico or ICON_ICO).hexdigest()[:8]}.ico"


def write_icon_file(folder: Path = None) -> Path:
    """exe 旁边写一份「斗」字图标（已经有就不重写），删掉以前版本留下的图标文件。"""
    folder = Path(folder or HERE)
    path = folder / icon_file_name()
    try:
        if not path.exists() or path.read_bytes() != ICON_ICO:
            path.write_bytes(ICON_ICO)
        for old in folder.glob(f"{ICON_FILE_PREFIX}*.ico"):
            if old.name != path.name:
                try:
                    old.unlink()
                except OSError:
                    pass                                    # 正被资源管理器读着：下次启动再删
    except OSError as e:
        log(f"写图标文件失败：{e}")
    return path


def desktop_dir() -> Path:
    """当前用户的桌面（桌面挪到 OneDrive 等地方也对）。"""
    import ctypes
    buf = ctypes.create_unicode_buffer(260)
    ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf)     # CSIDL_DESKTOPDIRECTORY
    return Path(buf.value)


class ShellLink:
    """Windows 的快捷方式（.lnk）：ctypes 直接调 IShellLinkW / IPersistFile。"""
    CLSID = "{00021401-0000-0000-C000-000000000046}"
    IID_LINK = "{000214F9-0000-0000-C000-000000000046}"
    IID_FILE = "{0000010B-0000-0000-C000-000000000046}"

    def __init__(self):
        import ctypes
        self.c = ctypes
        ole = ctypes.windll.ole32
        ole.CoInitializeEx(None, 2)                       # COINIT_APARTMENTTHREADED；已经初始化过也没关系
        self.link = ctypes.c_void_p()
        hr = ole.CoCreateInstance(ctypes.byref(self._guid(self.CLSID)), None, 1,
                                  ctypes.byref(self._guid(self.IID_LINK)), ctypes.byref(self.link))
        if hr:
            raise OSError(f"CoCreateInstance 失败 0x{hr & 0xFFFFFFFF:08X}")
        self.file = ctypes.c_void_p()
        self._call(self.link, 0, ctypes.byref(self._guid(self.IID_FILE)), ctypes.byref(self.file))

    def _guid(self, s: str):
        c = self.c

        class GUID(c.Structure):
            _fields_ = [("a", c.c_uint32), ("b", c.c_uint16), ("c", c.c_uint16), ("d", c.c_ubyte * 8)]
        g = GUID()
        c.windll.ole32.CLSIDFromString(s, c.byref(g))
        return g

    def _call(self, obj, index: int, *args):
        c = self.c

        def argtype(a):
            if isinstance(a, (str, c.Array)):           # 字符串、create_unicode_buffer 的缓冲区
                return c.c_wchar_p
            if isinstance(a, c._SimpleCData):           # c_int、c_uint32、c_void_p……
                return type(a)
            return c.c_void_p                           # byref(...)
        vtbl = c.cast(obj, c.POINTER(c.POINTER(c.c_void_p))).contents
        fn = c.WINFUNCTYPE(c.c_long, c.c_void_p, *map(argtype, args))(vtbl[index])
        hr = fn(obj, *args)
        if hr < 0:
            raise OSError(f"IShellLink 调用 {index} 失败 0x{hr & 0xFFFFFFFF:08X}")
        return hr

    def load(self, path: Path) -> "ShellLink":
        self._call(self.file, 5, str(path), self.c.c_uint32(0))             # IPersistFile::Load
        return self

    def target(self) -> str:
        buf = self.c.create_unicode_buffer(1024)
        self._call(self.link, 3, buf, self.c.c_int(1024), self.c.c_void_p(), self.c.c_uint32(4))  # GetPath，SLGP_RAWPATH
        return buf.value

    def icon(self) -> str:
        buf, index = self.c.create_unicode_buffer(1024), self.c.c_int()
        self._call(self.link, 16, buf, self.c.c_int(1024), self.c.byref(index))   # GetIconLocation
        return buf.value

    def save(self, path: Path, target: Path, workdir: Path, icon: Path, description: str = "") -> None:
        self._call(self.link, 20, str(target))                              # SetPath
        self._call(self.link, 9, str(workdir))                              # SetWorkingDirectory
        self._call(self.link, 17, str(icon), self.c.c_int(0))               # SetIconLocation
        if description:
            self._call(self.link, 7, description)                           # SetDescription
        self._call(self.file, 6, str(path), self.c.c_int(1))                # IPersistFile::Save

    def close(self) -> None:
        for obj in (self.file, self.link):
            if obj:
                self._call(obj, 2)                                          # Release


def ours(target: str, folder: Path = None) -> bool:
    """快捷方式指向的是不是这个文件夹里的助手（便携版或者旧版 exe）。"""
    t = Path(target)
    return t.name in OLD_EXE_NAMES and str(t.parent).lower() == str(Path(folder or HERE)).lower()


def make_shortcut(path: Path | None = None) -> Path:
    """在桌面建（或者覆盖）「对战助手」快捷方式，带「斗」字图标。"""
    path = path or desktop_dir() / SHORTCUT_NAME
    link = ShellLink()
    try:
        link.save(path, Path(sys.executable), HERE, write_icon_file(), APP_NAME)
    finally:
        link.close()
    refresh_icon(path)
    log(f"建了桌面快捷方式 {path}")
    return path


def fix_shortcuts() -> int:
    """启动时：桌面上指向这个助手的快捷方式（包括旧版 exe 留下的、已经失效的）改成现在的 exe 和「斗」字图标。"""
    fixed = 0
    try:
        icon = write_icon_file()
        for lnk in desktop_dir().glob("*.lnk"):
            link = ShellLink()
            try:
                target = link.load(lnk).target()
                # 已经改好的不再动；换了图标时文件名也变了，这里就会重存
                if ours(target) and link.icon().lower() != str(icon).lower():
                    link.save(lnk, Path(sys.executable), HERE, icon, APP_NAME)
                    refresh_icon(lnk)
                    fixed += 1
            except OSError:
                pass                                    # 读不了的快捷方式不管
            finally:
                link.close()
    except Exception as e:
        log(f"检查桌面快捷方式出错：{e!r}")
    if fixed:
        log(f"桌面上 {fixed} 个对战助手快捷方式换成了现在的程序和「斗」字图标")
    return fixed


def refresh_icon(path: Path) -> None:
    """让资源管理器重新读这个文件的图标（SHChangeNotify：SHCNE_UPDATEITEM，再刷新整个图标缓存 SHCNE_ASSOCCHANGED）。"""
    try:
        import ctypes
        sh = ctypes.windll.shell32
        sh.SHChangeNotify.argtypes = [ctypes.c_long, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
        sh.SHChangeNotify(0x00002000, 0x0005, ctypes.c_wchar_p(str(path)), None)     # SHCNE_UPDATEITEM, SHCNF_PATHW
        sh.SHChangeNotify(0x08000000, 0x1000, None, None)                            # SHCNE_ASSOCCHANGED, SHCNF_FLUSH
    except Exception as e:
        log(f"刷新图标失败：{e!r}")


def message_box(text: str, error: bool = True) -> None:
    """后台模式没有窗口，出错时弹一个 Windows 提示框。"""
    try:
        import ctypes
        # 0x10000 MB_SETFOREGROUND + 0x40000 MB_TOPMOST：弹在最前面，能直接点「确定」
        flags = (0x10 if error else 0x40) | 0x10000 | 0x40000
        ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, flags)
    except Exception:
        pass


def already_running() -> bool:
    """同一台电脑只开一个（后台运行看不见，容易重复双击）。"""
    try:
        import ctypes
        ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\ARAM_DuiZhanZhuShou")
        return ctypes.windll.kernel32.GetLastError() == 183      # ERROR_ALREADY_EXISTS
    except Exception:
        return False


def open_log() -> None:
    import os
    if not LOG_FILE.exists():
        log("（日志文件）")
    os.startfile(LOG_FILE)


# ---------------------------------------------------------------- 英雄联盟语言（设置页面「常规」）
# 美服客户端的语言设置在 Riot 的这个文件里：
#   C:\ProgramData\Riot Games\Metadata\league_of_legends.live\league_of_legends.live.product_settings.yaml
# 切成简体中文要改三处（2026-11-25 按 Reddit 帖子的做法实测）：可选语言 available_locales 里加 zh_CN、
# 默认语言 default_locale、当前语言 settings.locale。只改不锁的话，Riot 客户端每次启动都把它改回英文
# （只读属性也会被它去掉），所以改完要给这个文件加一条「所有人禁止写入」的权限，Riot 才改不回去
# （直接调 Windows 的权限接口改，不用 PowerShell——开着「智能应用控制」的电脑会拦没签名的 PowerShell 命令）。
# 副作用：锁着的时候 Riot 自己也写不了这个文件，更新客户端可能出错——先切回「英文（默认）」再更新；
# 卸载助手之前也要先切回英文，不然文件一直锁着。切回英文时：先恢复原来的权限，再用备份恢复原内容。
# 备份都放在同一个文件夹：<文件名>.aram-language-backup（原内容）、<文件名>.aram-acl.sddl（原权限）。
# 只碰这一个文件；Riot 和英雄联盟开着的时候不改（它们会马上覆盖）。

_LOCALE_LINE = re.compile(rb'(?m)^([ \t]*locale:[ \t]*)(["\x27]?)([a-z]{2}_[A-Z]{2})\2(?=[ \t]*(?:#|[\r\n]|$))')
RIOT_PROCESSES = re.compile(
    rb'(?im)^"(?:RiotClient(?:Services|Ux|UxRender)|LeagueClient(?:Ux|UxRender)?|League of Legends)\.exe"')


def league_settings_path() -> Path:
    root = Path(os.environ.get("ProgramData", r"C:\ProgramData"))
    return root / "Riot Games/Metadata/league_of_legends.live/league_of_legends.live.product_settings.yaml"


def league_locale_now(path: Path | None = None) -> str | None:
    """现在设置的游戏语言（"zh_CN" / "en_US" …），读不到就是 None。托盘菜单打勾用。"""
    try:
        m = _LOCALE_LINE.search((path or league_settings_path()).read_bytes())
    except OSError:
        return None
    return m.group(3).decode() if m else None


def riot_running() -> bool:
    """Riot 客户端或英雄联盟还开着（开着的时候改语言会被它马上覆盖）。"""
    tasklist = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tasklist.exe"
    out = subprocess.check_output([str(tasklist), "/FO", "CSV", "/NH"], creationflags=subprocess.CREATE_NO_WINDOW)
    return bool(RIOT_PROCESSES.search(out))


def simplified_league_settings(raw: bytes) -> bytes:
    """把文件内容改成简体中文：当前语言、默认语言都改成 zh_CN，可选语言里没有 zh_CN 就加上。
    其他字节原样保留（Riot 的 YAML 格式不能乱）；找不到唯一的字段就报错、一个字都不改。"""
    for pattern in (_LOCALE_LINE, re.compile(_LOCALE_LINE.pattern.replace(b"locale:", b"default_locale:"))):
        matches = list(pattern.finditer(raw))
        if len(matches) != 1:
            raise ValueError("找不到唯一的语言字段，未修改文件。")
        start, end = matches[0].span(3)
        raw = raw[:start] + b"zh_CN" + raw[end:]
    lists = list(re.finditer(rb"(?m)^[ \t]*available_locales:[ \t]*(\r?\n)((?:[ \t]*-[ \t]+[^\r\n]+\r?\n)+)", raw))
    if len(lists) != 1:
        raise ValueError("无法识别可选语言列表，未修改文件。")
    block = lists[0]
    if not re.search(rb'''(?m)^[ \t]*-[ \t]+["']?zh_CN["']?[ \t]*(?:#[^\r\n]*)?\r?$''', block[2]):
        indent = re.match(rb"[ \t]*", block[2])[0]
        raw = raw[:block.end()] + indent + b'- "zh_CN"' + block[1] + raw[block.end():]
    return raw


def set_league_locale(path: Path, simplified: bool) -> None:
    """改文件内容（不管权限）。切中文前把原内容备份一次；切回时用备份恢复，恢复完删掉备份。

    切回时如果文件和「备份」「备份改成中文后的样子」都对不上，说明 Riot 改过别的设置，
    这时不覆盖（保留备份，让玩家在客户端里自己选英文）。
    .aram-locale 是测试版（2026.11.25.1～.3）只记了原语言代码的旧备份，兼容一下。"""
    import tempfile

    raw = path.read_bytes()
    matches = list(_LOCALE_LINE.finditer(raw))
    if len(matches) != 1:
        raise ValueError("找不到唯一的客户端语言设置，未修改文件。")
    match = matches[0]
    current = match.group(3)
    backup = path.with_suffix(".aram-locale")
    snapshot = path.with_suffix(".aram-language-backup")
    if simplified:
        updated = simplified_league_settings(raw)
        if updated == raw:
            return
        if not snapshot.exists():
            original = raw
            if backup.exists():
                old_locale = backup.read_bytes()
                if re.fullmatch(rb"[a-z]{2}_[A-Z]{2}", old_locale) and current == b"zh_CN":
                    start, end = match.span(3)
                    original = raw[:start] + old_locale + raw[end:]
            with snapshot.open("xb") as out:
                out.write(original)
    elif snapshot.exists():
        updated = snapshot.read_bytes()
        if raw not in (updated, simplified_league_settings(updated)):
            raise ValueError("Riot 配置已发生其他变化，已保留原语言备份，未覆盖现有设置。")
    else:
        if not backup.exists():
            raise ValueError("没有可恢复的语言备份。")
        target = backup.read_bytes()
        if not re.fullmatch(rb"[a-z]{2}_[A-Z]{2}", target):
            raise ValueError("原语言备份无效，未修改文件。")
        start, end = match.span(3)
        updated = raw[:start] + target + raw[end:]
    if raw != updated:
        # 先写到同一个文件夹的临时文件，确认这期间原文件没被别人改过，再整个换上（不会写一半）
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
            temp_path = Path(out.name)
        try:
            temp_path.write_bytes(updated)
            if path.read_bytes() != raw:
                raise ValueError("客户端语言文件刚刚发生变化，请完全退出 Riot 客户端后再试。")
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)
    if not simplified:
        backup.unlink(missing_ok=True)
        snapshot.unlink(missing_ok=True)


DENY_WRITE_ACE = "(D;;0x116;;;WD)"   # Everyone 禁止写入：写数据、追加、写扩展属性、写属性（= PowerShell 的 'Write'）
# Windows 读回来时会把 0x116 写成字母缩写 DCLCRPCR，两种都算「已经锁了」
DENY_WRITE_RE = re.compile(r"\(D;[^;()]*;(?:0x116|DCLCRPCR);;;WD\)")


def has_deny_write(sddl: str) -> bool:
    return bool(DENY_WRITE_RE.search(sddl))


def _win_error(what: str, code: int | None = None) -> OSError:
    import ctypes
    code = ctypes.GetLastError() if code is None else code
    return OSError(code, f"{what}失败：{ctypes.FormatError(code).strip()}")


def file_dacl_sddl(path: Path) -> str:
    """读这个文件现在的权限（DACL），写成 SDDL 文字，例如 "D:AI(A;ID;FA;;;SY)…"。"""
    import ctypes
    from ctypes import wintypes
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    sd, dacl, text = ctypes.c_void_p(), ctypes.c_void_p(), wintypes.LPWSTR()
    err = adv.GetNamedSecurityInfoW(str(path), 1, 4, None, None, ctypes.byref(dacl), None, ctypes.byref(sd))
    if err:                                        # 1 = 文件，4 = 只要 DACL
        raise _win_error("读文件权限", err)
    try:
        if not adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, 1, 4, ctypes.byref(text), None):
            raise _win_error("读文件权限")
        try:
            return text.value
        finally:
            ctypes.windll.kernel32.LocalFree(text)
    finally:
        ctypes.windll.kernel32.LocalFree(sd)


def set_file_dacl_sddl(path: Path, sddl: str) -> None:
    """把这个文件的权限（DACL）改成这段 SDDL。DACL 带 P（不继承上级）就保持不继承，否则照常继承上级文件夹。"""
    import ctypes
    from ctypes import wintypes
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    sd, dacl = ctypes.c_void_p(), ctypes.c_void_p()
    present, defaulted = wintypes.BOOL(), wintypes.BOOL()
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(sd), None):
        raise _win_error("解析文件权限")
    try:
        if not adv.GetSecurityDescriptorDacl(sd, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)):
            raise _win_error("解析文件权限")
        m = re.match(r"D:([A-Z]*)", sddl)
        protected = bool(m and "P" in m.group(1))
        flags = 4 | (0x80000000 if protected else 0x20000000)   # DACL + 不继承 / 继承
        err = adv.SetNamedSecurityInfoW(str(path), 1, flags, None, None, dacl, None)
        if err:
            raise _win_error("改文件权限", err)
    finally:
        ctypes.windll.kernel32.LocalFree(sd)


def with_deny_write(sddl: str) -> str:
    """在 DACL 最前面加一条「Everyone 禁止写入」（拒绝的规则要排在允许的前面才算数）。已经有了就不重复加。"""
    if has_deny_write(sddl):
        return sddl
    m = re.match(r"^(.*?D:[A-Z]*)(.*)$", sddl, re.S)
    if not m:
        raise ValueError("看不懂这个文件的权限，未修改。")
    return m.group(1) + DENY_WRITE_ACE + m.group(2)


def league_language_permissions(path: Path, lock: bool) -> None:
    """锁上 / 解开这一个文件的写入权限（直接调用 Windows 的权限接口，不经过 PowerShell）。

    锁：第一次先把原权限存成 .aram-acl.sddl，再设成只读、加一条「所有人（Everyone）禁止写入」。
    解：用 .aram-acl.sddl 恢复原权限、去掉只读，然后删掉这份备份（下次锁的时候重新存最新的）。
    没有备份就是没锁过，什么都不做。
    2026-11-29 以前用 PowerShell 改：开着「智能应用控制」的电脑会限制没签名的 PowerShell 命令，
    切换会失败，所以改成直接调接口。备份文件的格式和以前一样，用旧版锁上的也能用新版解开。"""
    import stat
    backup = path.with_name(path.name + ".aram-acl.sddl")
    if lock:
        current = file_dacl_sddl(path)
        if has_deny_write(current):                    # 已经锁着了：什么都不用做
            return
        if not backup.exists():
            backup.write_text(current, encoding="utf-8")
        os.chmod(path, stat.S_IREAD)                    # 先设只读（加了禁止写入以后连属性都改不了）
        set_file_dacl_sddl(path, with_deny_write(current))
        return
    if not backup.exists():
        return
    set_file_dacl_sddl(path, backup.read_text(encoding="utf-8-sig").strip())
    os.chmod(path, stat.S_IREAD | stat.S_IWRITE)
    backup.unlink()


def switch_league_language(path: Path, simplified: bool) -> None:
    """一键切换：先解锁；切中文 = 改内容 + 锁上（锁失败就解开，别留一半）；
    切英文 = 用备份恢复（没有备份但本来就是英文，就什么都不用做）。"""
    league_language_permissions(path, lock=False)
    if simplified:
        set_league_locale(path, True)
        try:
            league_language_permissions(path, lock=True)
        except OSError:
            league_language_permissions(path, lock=False)
            raise
    else:
        raw = path.read_bytes()
        match = _LOCALE_LINE.search(raw)
        if (path.with_suffix(".aram-language-backup").exists()
                or path.with_suffix(".aram-locale").exists()):
            set_league_locale(path, False)
        elif match is None or match.group(3) != b"en_US":
            raise ValueError("没有原语言备份。请在 Riot 客户端中选择英文。")


# ---------------------------------------------------------------- 托盘图标（只用 Windows 自带的接口）
# 以前用 pystray + pillow，它们带的 DLL 没有签名，开着「智能应用控制」的电脑会拦；现在用 ctypes 直接调
# Windows 的托盘接口（Shell_NotifyIconW），便携版里就只剩 Python 官方签过名的文件。
# 图标是 scripts/make_helper_icon.py 画好的 .ico（小魄罗，原图在 assets/helper_icon/），改图标时重新跑那个脚本。
ICON_ICO = base64.b64decode(
    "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"
    "LrNzN/AbBz/A6WWnqUucOF1wdHEDl1dHDF5/nmZ7gplfPMDVq1f5639+ks7VDjFE3BQJAdeEm2OeQ4BZDkFWMIqY0Bv2kVAwMTmJ"
    "RyWEgqudHrfftptH/+DjHP/fAd9+qcOp3jxWtKnOHGHl2HOsXTrD5tsfBISqMvojiCHUVmZdYIzj7pgb7oplDzjiRlWVPPQrdyIh"
    "8O/fO0YhLfpXLnH/fXfyu1/4LM++pvzw1JDJzbtp+kUuHHqCzpnjhNYk0mxjqphSZ3dVu1swV9zTujjxdbGCK0WWTYKbcfddtyIh"
    "8MyzR7lx5yZuPfgxqvYCjz2ndH2a+R3TLL/yPOcPP4WWA4rWJLijqUSrIeZgqmgq6zCCq67LM63V0pgEmnPAPdf9Xz7+dUItNnqr"
    "Xd5ZGdLZ9R5mZprM9Duc+s7jrLz5IrE9SSiaWCpzyVoiDXuYg6aEpTLH+po2XJdn1O7Py3IOmCqhgO7aAJFIq9Fg8Uqf89/6Klt/"
    "9nXs/Q9x/vv/yGDpLYqpOdwNTaO6YQluShquoglSWWLVsFbHnmWZZTC7RkLrclQKVwUBU4hRQJykiRAi7ZlZVt56iZXTPyLEBqE1"
    "hVWjrJJCwNRytbhS9buYQioHWDWEUPyU9ddJ9RwOr0MAICYYCcRz2bij7oRYgMRMMpVICAyGI1KVmJhoE2LA3UiDDlpV6LDPaLBK"
    "aEwQgoBZluZ6HYk6MXEjuKm5K6YpZ6yla+xcK0zLelW4J0bDATfvmufAr/4czcJJVYm7UQ26WDVk5Z1LfPKRX+JTH/0ga6tdIJ+d"
    "y67ea8LNME0WzPS0m7m7mquuu0urrOctXXdVqnLAxx7+AH/2pc+yf99O+r0egpOGXcpeBx92eO3kW7z+xk+uSTC3qgbOZ5upmau7"
    "6enYnNy2Swh3u5khtRLzekgL9YzI9wRH1VhdXeXtty/wgxePk6qECOhojZk99zJaPMnxF57j7MUOrWbIwGZAvmbj1Mjy/InYmNzx"
    "Kuhvisg0ppoVmdciZaxSDMizogiBs+eWOPKjEyRVQsjP6WiN6Z3vpXfhBLp6lmarhaaq1hUGVldBxohuadklfDpW/Ytr7YntJ0Xi"
    "JxACbsndsy5xr9WR12Ryay2KQLNZIFhtVRYvVe8yo5WzaNm/LtkyeD42KUIhBMTt473L//1fEQ7GcvD8yebE5lcg3isSbsBdxoro"
    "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"
)


class MenuItem:
    """托盘右键菜单的一项。text、checked、enabled、visible 可以是函数，每次打开菜单时重新算。

    action 是点击后调用的函数（没有参数）；submenu 是子菜单（MenuItem 的列表，None 表示分隔线）。"""

    def __init__(self, text, action=None, *, checked=None, radio=False, enabled=True, visible=True,
                 submenu=None):
        self.text, self.action, self.checked, self.radio = text, action, checked, radio
        self.enabled, self.visible, self.submenu = enabled, visible, submenu

    @staticmethod
    def value(v):
        return v() if callable(v) else v


def ico_entry(ico: bytes, size: int) -> bytes:
    """从 .ico 里挑一张不小于 size 的图（没有就挑最大的），返回那张图的数据（PNG）。"""
    import struct
    count = struct.unpack_from("<H", ico, 4)[0]
    entries = []
    for i in range(count):
        w, _h, _c, _r, _p, _b, length, offset = struct.unpack_from("<BBBBHHII", ico, 6 + 16 * i)
        entries.append((w or 256, ico[offset:offset + length]))
    entries.sort(key=lambda e: e[0])
    return next((data for w, data in entries if w >= size), entries[-1][1])


class Tray:
    """右下角托盘里的图标：右键弹菜单（给了 on_click 的话左键点调用它，否则也弹菜单）、鼠标悬停显示提示、notify 弹右下角通知。

    run() 在主线程里跑 Windows 消息循环，直到 stop()；notify / set_title / stop 可以在别的线程里调用。"""

    WM_TRAY = 0x0400 + 20                  # WM_USER + 20：托盘图标的鼠标消息
    NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
    NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x1, 0x2, 0x4, 0x10

    def __init__(self, title: str, menu: list, on_click=None):
        import ctypes
        from ctypes import wintypes as w
        self.ct, self.w = ctypes, w
        self.title, self.menu, self.on_click = title[:127], menu, on_click
        self.hwnd = None
        self.hicon = self.big_icon = None
        self.actions: dict[int, object] = {}
        u = ctypes.WinDLL("user32", use_last_error=True)
        s = ctypes.WinDLL("shell32", use_last_error=True)
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        self.u, self.s, self.k = u, s, k
        LRESULT = ctypes.c_ssize_t
        self.WNDPROC = ctypes.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [("cbSize", w.UINT), ("style", w.UINT), ("lpfnWndProc", self.WNDPROC),
                        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", w.HINSTANCE),
                        ("hIcon", w.HICON), ("hCursor", w.HANDLE), ("hbrBackground", w.HANDLE),
                        ("lpszMenuName", w.LPCWSTR), ("lpszClassName", w.LPCWSTR), ("hIconSm", w.HICON)]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [("cbSize", w.DWORD), ("hWnd", w.HWND), ("uID", w.UINT), ("uFlags", w.UINT),
                        ("uCallbackMessage", w.UINT), ("hIcon", w.HICON), ("szTip", w.WCHAR * 128),
                        ("dwState", w.DWORD), ("dwStateMask", w.DWORD), ("szInfo", w.WCHAR * 256),
                        ("uVersion", w.UINT), ("szInfoTitle", w.WCHAR * 64), ("dwInfoFlags", w.DWORD),
                        ("guidItem", ctypes.c_byte * 16), ("hBalloonIcon", w.HICON)]

        self.WNDCLASSEXW, self.NOTIFYICONDATAW = WNDCLASSEXW, NOTIFYICONDATAW
        # 64 位 Windows 上句柄和参数是 8 字节：不写清楚参数类型，ctypes 会按 4 字节传，句柄就被截断
        sig = {
            "DefWindowProcW": (LRESULT, [w.HWND, w.UINT, w.WPARAM, w.LPARAM]),
            "RegisterClassExW": (w.ATOM, [ctypes.POINTER(WNDCLASSEXW)]),
            "CreateWindowExW": (w.HWND, [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int, ctypes.c_int,
                                         ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID]),
            "DestroyWindow": (w.BOOL, [w.HWND]),
            "GetMessageW": (w.BOOL, [ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT]),
            "TranslateMessage": (w.BOOL, [ctypes.POINTER(w.MSG)]),
            "DispatchMessageW": (LRESULT, [ctypes.POINTER(w.MSG)]),
            "PostMessageW": (w.BOOL, [w.HWND, w.UINT, w.WPARAM, w.LPARAM]),
            "PostQuitMessage": (None, [ctypes.c_int]),
            "RegisterWindowMessageW": (w.UINT, [w.LPCWSTR]),
            "CreatePopupMenu": (w.HMENU, []),
            "AppendMenuW": (w.BOOL, [w.HMENU, w.UINT, ctypes.c_size_t, w.LPCWSTR]),
            "DestroyMenu": (w.BOOL, [w.HMENU]),
            "TrackPopupMenu": (w.BOOL, [w.HMENU, w.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HWND,
                                        w.LPVOID]),
            "GetCursorPos": (w.BOOL, [ctypes.POINTER(w.POINT)]),
            "SetForegroundWindow": (w.BOOL, [w.HWND]),
            "GetSystemMetrics": (ctypes.c_int, [ctypes.c_int]),
            "CreateIconFromResourceEx": (w.HICON, [ctypes.c_char_p, w.DWORD, w.BOOL, w.DWORD, ctypes.c_int,
                                                   ctypes.c_int, w.UINT]),
            "DestroyIcon": (w.BOOL, [w.HICON]),
        }
        for name, (res, args) in sig.items():
            f = getattr(u, name)
            f.restype, f.argtypes = res, args
        s.Shell_NotifyIconW.restype = w.BOOL
        s.Shell_NotifyIconW.argtypes = [w.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        k.GetModuleHandleW.restype = w.HMODULE
        k.GetModuleHandleW.argtypes = [w.LPCWSTR]

    # -------- 图标
    def _load_icon(self, size: int):
        data = ico_entry(ICON_ICO, size)
        return self.u.CreateIconFromResourceEx(data, len(data), True, 0x00030000, size, size, 0)

    def _nid(self, flags: int):
        nid = self.NOTIFYICONDATAW()
        nid.cbSize = self.ct.sizeof(nid)
        nid.hWnd, nid.uID, nid.uFlags = self.hwnd, 1, flags
        return nid

    def _add_icon(self) -> None:
        nid = self._nid(self.NIF_MESSAGE | self.NIF_ICON | self.NIF_TIP)
        nid.uCallbackMessage, nid.hIcon, nid.szTip = self.WM_TRAY, self.hicon, self.title
        self.s.Shell_NotifyIconW(self.NIM_ADD, nid)

    # -------- 别的线程也能调用
    def set_title(self, text: str) -> None:
        """鼠标悬停时的提示（Windows 限 128 字）。"""
        self.title = text[:127]
        if self.hwnd:
            nid = self._nid(self.NIF_TIP)
            nid.szTip = self.title
            self.s.Shell_NotifyIconW(self.NIM_MODIFY, nid)

    def notify(self, text: str, title: str = "") -> None:
        """右下角弹一条通知（Windows 10/11 显示成通知中心里的消息）。"""
        if not self.hwnd:
            return
        nid = self._nid(self.NIF_INFO)
        nid.szInfo, nid.szInfoTitle = text[:255], (title or APP_NAME)[:63]
        nid.dwInfoFlags, nid.hBalloonIcon = 0x4 | 0x20, self.big_icon      # NIIF_USER | NIIF_LARGE_ICON：用自己的图标
        self.s.Shell_NotifyIconW(self.NIM_MODIFY, nid)

    def stop(self) -> None:
        if self.hwnd:
            self.u.PostMessageW(self.hwnd, 0x0010, 0, 0)                   # WM_CLOSE

    # -------- 菜单
    def _build_menu(self, items: list):
        menu = self.u.CreatePopupMenu()
        for item in items:
            if item is None:
                self.u.AppendMenuW(menu, 0x800, 0, None)                    # MF_SEPARATOR
                continue
            if not MenuItem.value(item.visible):
                continue
            flags = 0 if MenuItem.value(item.enabled) else 0x1              # MF_GRAYED
            if MenuItem.value(item.checked):
                flags |= 0x8                                                # MF_CHECKED
            if item.radio:
                flags |= 0x200                                              # MFT_RADIOCHECK：勾显示成圆点
            text = str(MenuItem.value(item.text)).replace("&", "&&")        # & 在菜单里是快捷键标记
            if item.submenu is not None:
                self.u.AppendMenuW(menu, flags | 0x10, self._build_menu(item.submenu), text)   # MF_POPUP
            else:
                cmd = 0                                                     # 没有动作的（比如状态行）不编号
                if item.action:
                    cmd = len(self.actions) + 1
                    self.actions[cmd] = item.action
                self.u.AppendMenuW(menu, flags, cmd, text)
        return menu

    def _show_menu(self) -> None:
        self.actions = {}
        menu = self._build_menu(self.menu)
        pt = self.w.POINT()
        self.u.GetCursorPos(pt)
        # 不先把窗口放到前台的话，点菜单外面菜单不会消失（Windows 的老问题）
        self.u.SetForegroundWindow(self.hwnd)
        cmd = self.u.TrackPopupMenu(menu, 0x0100 | 0x0080 | 0x0002 | 0x0020,   # RETURNCMD|NONOTIFY|RIGHTBUTTON|BOTTOMALIGN
                                    pt.x, pt.y, 0, self.hwnd, None)
        self.u.PostMessageW(self.hwnd, 0, 0, 0)                             # WM_NULL
        self.u.DestroyMenu(menu)                                            # 子菜单会一起销毁
        action = self.actions.get(cmd)
        if action:
            try:
                action()
            except Exception as e:
                log(f"托盘菜单出错：{e!r}")

    # -------- 消息循环
    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == self.WM_TRAY and lparam == 0x0202 and self.on_click:    # 左键松开：打开设置
            try:
                self.on_click()
            except Exception as e:
                log(f"托盘图标出错：{e!r}")
            return 0
        if msg == self.WM_TRAY and lparam in (0x0202, 0x0205):             # 左键 / 右键松开
            self._show_menu()
            return 0
        if msg == self.taskbar_created:                                     # 资源管理器重启后图标会消失：重新加
            self._add_icon()
            return 0
        if msg == 0x0010:                                                   # WM_CLOSE
            self.u.DestroyWindow(hwnd)
            return 0
        if msg == 0x0002:                                                   # WM_DESTROY
            self.s.Shell_NotifyIconW(self.NIM_DELETE, self._nid(0))
            self.u.PostQuitMessage(0)
            return 0
        return self.u.DefWindowProcW(hwnd, msg, wparam, lparam)

    def run(self, setup=None) -> None:
        """显示图标，在别的线程里调用 setup(self)，然后一直处理消息直到 stop()。"""
        import threading
        try:                                   # 按屏幕缩放用清楚的图标和菜单（不设的话 150% 缩放时是糊的）
            self.u.SetProcessDpiAwarenessContext(self.ct.c_void_p(-4))      # PER_MONITOR_AWARE_V2
        except (AttributeError, OSError):
            pass
        self.hicon = self._load_icon(self.u.GetSystemMetrics(49) or 16)     # SM_CXSMICON
        self.big_icon = self._load_icon(max(32, self.u.GetSystemMetrics(11)))   # SM_CXICON
        self.taskbar_created = self.u.RegisterWindowMessageW("TaskbarCreated")
        self._proc = self.WNDPROC(self._wndproc)                            # 留着引用，不然会被回收
        hinst = self.k.GetModuleHandleW(None)
        wc = self.WNDCLASSEXW()
        wc.cbSize = self.ct.sizeof(wc)
        wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = self._proc, hinst, "AramHelperTray"
        self.u.RegisterClassExW(wc)
        # 普通的隐藏窗口（不显示）：仅消息窗口收不到 TaskbarCreated 广播
        self.hwnd = self.u.CreateWindowExW(0, "AramHelperTray", APP_NAME, 0, 0, 0, 0, 0, None, None, hinst, None)
        if not self.hwnd:
            raise OSError(self.ct.get_last_error(), "创建托盘窗口失败")
        self._add_icon()
        if setup:
            threading.Thread(target=setup, args=(self,), daemon=True).start()
        msg = self.w.MSG()
        while self.u.GetMessageW(msg, None, 0, 0) > 0:
            self.u.TranslateMessage(msg)
            self.u.DispatchMessageW(msg)
        self.hwnd = None
        for h in (self.hicon, self.big_icon):
            if h:
                self.u.DestroyIcon(h)


# ---------------------------------------------------------------- 英雄胜率 overlay（选人阶段 + 游戏里）
# 数据来自 aramkit.cn（海克斯大乱斗的全服统计，每天更新）。读的是它网页本身就会下载的公开数据文件：
#   网页配置里的数据版本 → champion-rankings.json（所有英雄的胜率）
#                        → champion-details/<英雄ID>.json（某个英雄的海克斯、组合、出装、召唤师技能、加点）
#   名字（英雄、海克斯、装备、召唤师技能）在 resources/<资源版本>/zh-CN/resources/*.json
# 它的条款要求注明数据来源：overlay 上不显示，写在托盘菜单和使用说明里（2026-11-30 用户要求）。
# 别批量下载：数据版本 6 小时看一次（每天只变一次），英雄详情只在要显示那个英雄时下载一次，都存在本机。
STATS_SITES = (("https://aramkit.com", "https://data.aramkit.com"),
               ("https://aramkit.cn", "https://data.aramkit.cn"))
STATS_DIR = HERE / "stats_cache"
STATS_CHECK_HOURS = 6
STATS_MIN_GAMES = 2000          # 某个英雄拿某个海克斯（或某个组合）少于这么多局就不列：样本太少，胜率不可靠
STATS_RESOURCES = ("champions", "augments", "items", "summoner-spells", "archetypes")
STATS_LANGS = ("zh-CN", "en-US")        # overlay 上的字跟着客户端语言：中文客户端用中文，别的语言都用英文
OVERLAY_TEXT = {
    "zh-CN": {"wr": "胜率 {}", "fail": "详细数据下载失败，稍后再试", "builds": "出装", "spells": "技能  ",
              "skills": "     加点  ", "augments": "海克斯", "combos": "组合", "synergy": "海克斯联动出装",
              "slot": "第{}件 ", "hide": "{} 收起", "aug_wr": "胜率 {}", "aug_wr_gain": "胜率 {}  收益率 {}",
              "aug_global": "全服胜率 {}", "combo": "组合胜率 {}", "col_wr": "胜率", "col_gain": "收益率",
              "no_data": "暂无数据",
              "builds_hint": "胜率（收益率）", "synergy_hint": "出它的胜率（比不出高）"},
    "en-US": {"wr": "WR {}", "fail": "Couldn't download details, will retry", "builds": "Builds",
              "spells": "Spells  ", "skills": "     Skills  ", "augments": "Augments", "combos": "Combos",
              "synergy": "Augment item synergy", "slot": "Item {} ", "hide": "{} to hide", "aug_wr": "WR {}",
              "aug_wr_gain": "WR {}  vs avg {}", "aug_global": "Global WR {}", "combo": "Combo WR {}",
              "no_data": "No data",
              "col_wr": "WR", "col_gain": "vs avg", "builds_hint": "WR (vs avg)", "synergy_hint": "WR (vs not buying)"},
}


def stats_lang(locale: str | None) -> str:
    """客户端语言（zh_CN、en_US…）→ overlay 用哪种文字。"""
    return "zh-CN" if (locale or "").startswith("zh") else "en-US"


def overlay_text(lang: str, key: str, *args) -> str:
    """overlay 上的固定文字（胜率、出装……）。"""
    return OVERLAY_TEXT.get(lang, OVERLAY_TEXT["zh-CN"])[key].format(*args)
# 数据卡的快捷键（Ctrl+Shift+A 在用户电脑上被别的程序占了；Ctrl+Alt+A 是 QQ 截图）
# 快捷键（虚拟键码，修饰键在前）：all 是显示 / 隐藏全部 overlay，card 是英雄数据卡。
# 设置页面「游戏内显示」里可以改，存在 helper_config.json 的 hotkeys（2026-12-01 用户要求能自己设）
HOTKEY_DEFAULTS = {"all": [0x11, 0x10, ord("Z")], "card": [0x11, 0x10, ord("X")]}
HOTKEYS: dict[str, list[int]] = {k: list(v) for k, v in HOTKEY_DEFAULTS.items()}
MODIFIER_NAMES = {0x11: "Ctrl", 0x10: "Shift", 0x12: "Alt"}
KEY_NAMES = {0x20: "Space", 0x09: "Tab", 0x0D: "Enter", 0x08: "Backspace", 0x2D: "Insert", 0x2E: "Delete",
             0x24: "Home", 0x23: "End", 0x21: "PageUp", 0x22: "PageDown", 0x25: "←", 0x26: "↑", 0x27: "→",
             0x28: "↓", 0xC0: "`", 0xBD: "-", 0xBB: "=", 0xDB: "[", 0xDD: "]", 0xDC: "\\", 0xBA: ";",
             0xDE: "'", 0xBC: ",", 0xBE: ".", 0xBF: "/", 0x13: "Pause", 0x91: "ScrollLock"}


def key_name(vk: int) -> str:
    if vk in MODIFIER_NAMES:
        return MODIFIER_NAMES[vk]
    if 0x30 <= vk <= 0x39 or 0x41 <= vk <= 0x5A:
        return chr(vk)
    if 0x70 <= vk <= 0x87:
        return f"F{vk - 0x6F}"
    if 0x60 <= vk <= 0x69:
        return f"Num{vk - 0x60}"
    return KEY_NAMES.get(vk, f"键{vk}")


def hotkey_name(vks: list[int]) -> str:
    """[0x11, 0x10, 0x58] → "Ctrl+Shift+X"（修饰键按 Ctrl、Shift、Alt 的顺序）。"""
    order = [0x11, 0x10, 0x12]
    mods = [m for m in order if m in vks]
    return "+".join(key_name(v) for v in mods + [v for v in vks if v not in order])


def check_hotkey(vks: list[int], kind: str) -> str | None:
    """新快捷键能不能用：不能用就返回原因。单个字母 / 数字 / 空格会在打字、放技能时误触，要配 Ctrl/Shift/Alt。"""
    keys = [v for v in vks if v not in MODIFIER_NAMES]
    if len(keys) != 1:
        return "要按一个普通键（可以加 Ctrl / Shift / Alt）"
    if len(keys) == len(vks) and (0x30 <= keys[0] <= 0x39 or 0x41 <= keys[0] <= 0x5A or keys[0] in (0x20, 0x09, 0x0D)):
        return f"单独的 {key_name(keys[0])} 打字、放技能时会误触，请加上 Ctrl / Shift / Alt"
    for other, used in HOTKEYS.items():
        if other != kind and sorted(used) == sorted(vks):
            return f"{hotkey_name(vks)} 已经用在另一个快捷键上了"
    return None


def load_hotkeys() -> None:
    saved = load_config().get("hotkeys") or {}
    for kind, default in HOTKEY_DEFAULTS.items():
        vks = saved.get(kind)
        HOTKEYS[kind] = [int(v) for v in vks] if isinstance(vks, list) and vks else list(default)


def record_hotkey(seconds: float = 6) -> list[int] | None:
    """等用户按下一个组合键（改快捷键用）：返回 [修饰键…, 键]；按 Esc 或超时返回 None。"""
    import ctypes
    u = ctypes.WinDLL("user32")
    u.GetAsyncKeyState.restype, u.GetAsyncKeyState.argtypes = ctypes.c_short, [ctypes.c_int]
    skip = {0x01, 0x02, 0x04, 0x05, 0x06, 0x10, 0x11, 0x12, 0x5B, 0x5C, *range(0xA0, 0xA6)}   # 鼠标、修饰键本身、Win
    candidates = [vk for vk in range(0x08, 0xFF) if vk not in skip]

    def pressed(vk):
        return u.GetAsyncKeyState(vk) & 0x8000

    end = time.time() + seconds
    while time.time() < end and any(pressed(vk) for vk in candidates):   # 先等之前按着的键松开
        time.sleep(0.02)
    while time.time() < end:
        for vk in candidates:
            if pressed(vk):
                if vk == 0x1B:                                              # Esc：取消
                    return None
                return [m for m in (0x11, 0x10, 0x12) if pressed(m)] + [vk]
        time.sleep(0.02)
    return None
CLIENT: dict = {"conn": None}   # worker 找到的客户端（端口, 密码），overlay 也用


def parse_stats_version(html: str) -> dict | None:
    """aramkit 网页配置里的最新数据版本：{"version", "data", "resource", "date"}。"""
    m = re.search(r'aramKitDataVersions:\{latest:"[^"]*",versions:\[\{version:"([^"]+)",'
                  r'dataPath:"([^"]+)",resourcePath:"([^"]+)"[^}]*?dataDate:"([^"]+)"', html)
    if not m:
        return None
    return dict(zip(("version", "data", "resource", "date"), m.groups()))


def stats_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (aram-helper)"})
    with urllib.request.urlopen(req, timeout=20, context=https_context()) as r:
        return r.read()


def _best(rows: list) -> dict:
    """按网站自己的排名取第一个（rank 最小的）。"""
    return min(rows, key=lambda r: r.get("rank", 999)) if rows else {}


DETAIL_FORMAT = 5                     # 本机存的英雄详情的格式：改了 trim_detail 就加一，旧文件会重新下载


def trim_detail(d: dict) -> dict:
    """英雄详情（几百 KB）只留 overlay 要用的。"""
    champ = d.get("champion") or {}
    wr = (champ.get("stats") or {}).get("winRate") or 0
    augments = d.get("augments") or {}
    augs = [{"id": a["id"], "wr": a["winRate"], "games": a.get("sampleCount", 0), "delta": a["winRate"] - wr}
            for a in augments.get("all") or [] if a.get("winRate") is not None]
    stages = {str(s): {str(a["id"]): [a["winRate"], a.get("sampleCount", 0)] for a in rows if a.get("winRate") is not None}
              for s, rows in (augments.get("stages") or {}).items()}
    combos = [{"ids": c["augmentIds"], "wr": c["winRate"], "games": c.get("sampleCount", 0)}
              for c in sorted(d.get("augmentCombinations") or [], key=lambda c: c.get("rank", 999))]
    # 网站默认显示的「原始数据」（unfiltered）；「排除海克斯联动」（filtered）玩法少一些，只在没有原始数据时用
    group = (d.get("builds") or {}).get("unfiltered") or (d.get("builds") or {}).get("filtered") or {}
    builds = []                                    # 每种构筑玩法（暴击、战士、坦克……）里最好的一套出装
    for arch in sorted(group.get("archetypes") or [], key=lambda a: a.get("rank", 999)):
        p = _best(arch.get("profiles") or [])
        if p.get("itemSet") and p.get("winRate") is not None:
            builds.append({"key": arch.get("key"), "items": [i["id"] for i in p["itemSet"]],
                           "wr": p["winRate"], "delta": p["winRate"] - wr, "pick": p.get("pickRate")})
    # 海克斯联动出装：拿了某个海克斯时，第几件出某件装备的胜率（网站上带「联动」标记的那些）。
    # wr 是出它的胜率，delta 是比不出它高多少（协同增益），pick 是拿了这个海克斯的人里出它的比例
    items = d.get("items") or {}
    slots = (items.get("unfiltered") or items.get("filtered") or {}).get("slots") or {}
    # 没写 slot（不分第几件）的同一条数据会在每个位置各出现一次：只留一条，slot 记成 None
    synergy, seen = [], set()
    for rows in slots.values():
        for it in rows:
            for a in it.get("augmentSpecific") or []:
                key = (a["id"], it["id"], a.get("slot"))
                if a.get("winRate") is None or key in seen:
                    continue
                seen.add(key)
                synergy.append({"aug": a["id"], "item": it["id"], "slot": a.get("slot"), "wr": a["winRate"],
                                "delta": a.get("synergyDelta") or 0, "pick": a.get("pickRate"),
                                "games": a.get("sampleCount", 0)})
    spells = _best(d.get("summoners") or [])
    return {"format": DETAIL_FORMAT, "wr": wr, "tier": champ.get("tier"), "rank": champ.get("rank"),
            "augments": augs, "stages": stages, "combos": combos, "builds": builds, "synergy": synergy,
            "spells": [s["id"] for s in spells.get("spells") or []],
            "skills": _best(d.get("skills") or []).get("order")}


class Stats:
    """aramkit 的数据：下载、存在本机（stats_cache 文件夹）、按英雄 ID 查。fetch 可以换成假的（测试用）。"""

    def __init__(self, folder: Path = STATS_DIR, fetch=None):
        import threading
        self.dir, self.fetch = Path(folder), fetch or stats_get
        self.meta: dict = {}                       # 数据版本 + 用的是哪个网站
        self.rank: dict[int, dict] = {}            # 英雄 ID → 全服胜率那一行
        self.names: dict[str, dict] = {}           # 语言 → champions / augments / items … → {ID: 名字}
        self.lang = "zh-CN"                        # overlay 现在用哪种文字（overlay_feeder 按客户端语言设）
        self.details: dict[int, dict | None] = {}
        self.next_check = 0.0
        self.lock = threading.RLock()

    def _read(self, name: str):
        try:
            return json.loads((self.dir / name).read_text("utf-8"))
        except (OSError, ValueError):
            return None

    def _write(self, name: str, data) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / name).write_text(json.dumps(data, ensure_ascii=False), "utf-8")

    def _load(self) -> None:
        self.meta = self._read("meta.json") or {}
        self.rank = {int(r["id"]): r for r in (self._read("rankings.json") or [])}
        aug = self._read("aug-rankings.json")
        if not isinstance(aug, dict):                  # 旧格式（只有全阶段的列表）：当成没有，下次刷新会重新下载
            aug = {}
        self.aug_rank = {int(r["id"]): r for r in aug.get("all") or []}
        self.aug_stage = {str(s): {int(r["id"]): r for r in rows} for s, rows in (aug.get("stages") or {}).items()}
        self.names = {lang: {k: self._read(f"names-{lang}-{k}.json") or {} for k in STATS_RESOURCES}
                      for lang in STATS_LANGS}

    def ready(self) -> bool:
        return bool(self.rank)

    @staticmethod
    def _slim(rows) -> list[dict]:
        return [{k: r.get(k) for k in ("id", "rank", "tier", "winRate", "sampleCount")} for r in rows or []]

    def refresh(self, force: bool = False) -> None:
        """看一下数据版本，变了就重新下载英雄胜率和名字。失败的话 10 分钟后再试，先用本机存的旧数据。"""
        with self.lock:
            if not self.meta:
                self._load()
            if not force and time.time() < self.next_check:
                return
            self.next_check = time.time() + 600
            try:
                for site, data_host in STATS_SITES:
                    try:
                        ver = parse_stats_version(self.fetch(site + "/zh-CN").decode("utf-8", "replace"))
                    except (OSError, urllib.error.URLError):
                        ver = None
                    if ver:
                        break
                if not ver:
                    raise RuntimeError("网页里找不到数据版本（改版了？）")
                if ver["data"] != self.meta.get("data") or not self.rank or not self.aug_rank:
                    stats_url = f"{data_host}/{ver['data']}/stats/all"
                    self._write("rankings.json",
                                self._slim(json.loads(self.fetch(f"{stats_url}/champion-rankings.json")).get("rows")))
                    aug = json.loads(self.fetch(f"{stats_url}/augment-rankings.json"))
                    self._write("aug-rankings.json", {"all": self._slim(aug.get("all")),
                                                      "stages": {s: self._slim(r) for s, r in (aug.get("stages") or {}).items()}})
                    for old in self.dir.glob("champ-*.json"):        # 旧版本的英雄详情作废
                        old.unlink(missing_ok=True)
                    self.details.clear()
                if ver["resource"] != self.meta.get("resource") or not all(
                        n for lang in self.names.values() for n in lang.values()):
                    for lang in STATS_LANGS:
                        for kind in STATS_RESOURCES:
                            res = json.loads(self.fetch(f"{data_host}/{ver['resource']}/{lang}/resources/{kind}.json"))
                            if kind == "champions":
                                # 存成「短名·全名」：中文 title 是「亚索」、name 是「疾风剑豪」；英文反过来
                                short, full = ("title", "name") if lang == "zh-CN" else ("name", "title")
                                names = {k: f"{v.get(short) or ''}·{v.get(full) or ''}".strip("·")
                                         for k, v in res.items() if isinstance(v, dict)}
                            else:
                                names = {k: v.get("name") for k, v in res.items() if isinstance(v, dict)}
                            self._write(f"names-{lang}-{kind}.json", names)
                    for old in self.dir.glob("names-*.json"):        # 上一版只存中文，文件名里没有语言
                        if not old.name.startswith(tuple(f"names-{lang}-" for lang in STATS_LANGS)):
                            old.unlink(missing_ok=True)
                self._write("meta.json", dict(ver, host=data_host))
                self._load()
                self.next_check = time.time() + STATS_CHECK_HOURS * 3600
            except Exception as e:
                log(f"读取英雄胜率数据失败：{e}")

    def winrate(self, champ_id: int) -> float | None:
        row = self.rank.get(int(champ_id))
        return row.get("winRate") if row else None

    def name(self, kind: str, i) -> str:
        for lang in (self.lang, "zh-CN"):
            n = self.names.get(lang, {}).get(kind, {}).get(str(i))
            if n:
                return n
        return f"#{i}"

    def t(self, key: str, *args) -> str:
        return overlay_text(self.lang, key, *args)

    def champ_name(self, champ_id: int, full: bool = False) -> str:
        n = self.name("champions", champ_id)
        return n if full else n.split("·")[0]

    def _detail(self, key: str, path: str, trim):
        """详情文件：本机有就用本机的，没有才下载（一个英雄 / 海克斯一个文件），只留要用的部分。"""
        with self.lock:
            if key in self.details:
                return self.details[key]
            d = self._read(f"{key}.json")
            if not isinstance(d, dict) or d.get("format") != DETAIL_FORMAT:
                d = None                                            # 没有，或者是旧版助手存的格式：重新下载
            if d is None and self.meta.get("data"):
                try:
                    d = trim(json.loads(self.fetch(f"{self.meta['host']}/{self.meta['data']}/stats/all/{path}")))
                    self._write(f"{key}.json", d)
                except Exception as e:
                    log(f"下载 {path} 失败：{e}")
                    return None                                     # 不记住失败：下次再试
            self.details[key] = d
            return d

    def detail(self, champ_id: int) -> dict | None:
        """某个英雄的海克斯、组合、出装。"""
        return self._detail(f"champ-{int(champ_id)}", f"champion-details/{int(champ_id)}.json", trim_detail)

    def augment_winrate(self, aug_id: int, stage: int | None = None) -> float | None:
        """全服（不分英雄）这个海克斯的胜率；给了阶段就先用那个阶段的。"""
        row = (self.aug_stage.get(str(stage)) or {}).get(int(aug_id)) if stage else None
        if not row or (row.get("sampleCount") or 0) < STATS_MIN_GAMES:
            row = self.aug_rank.get(int(aug_id))
        return row.get("winRate") if row else None


def pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:.1f}%"


def wr_color(x: float | None) -> str:
    if x is None:
        return "dim"
    return "good" if x >= 0.53 else "bad" if x <= 0.47 else "text"


# 客户端选人界面的位置（按 1280×720 量的，窗口别的大小按比例缩放）。
# roll 池（上方「AVAILABLE CHAMPIONS」那一排 10 个格子，y 11~59）：第一个格子中心 x、格子间距、数字的上沿 y。
# 数字压在格子底部：格子下面到倒计时数字只有 9 像素，放在格子下面会挡住倒计时（2026-11-30 真实选人截图核对过）
BENCH_X0, BENCH_DX, BENCH_TOP = 377, 58.5, 44
# 左边队伍：5 个人上下排开，以 y=295 为中心、间距 80（真实 5 人截图核对过）；数字写在 Riot ID 下面
TEAM_CY, TEAM_DY, TEAM_X, TEAM_BELOW = 295, 80, 127, 19


def select_labels(session: dict, stats: Stats) -> list[dict]:
    """选人阶段每个头像下面写的胜率：[{"x", "y", "text", "color", "align"}]，坐标按 1280×720。"""
    labels = []
    bench = [b.get("championId") for b in session.get("benchChampions") or [] if b.get("championId")]
    rates = {c: stats.winrate(c) for c in bench}
    best = max((c for c in bench if rates[c] is not None), key=lambda c: rates[c], default=None)
    for i, champ in enumerate(bench[:10]):
        labels.append({"x": BENCH_X0 + i * BENCH_DX, "y": BENCH_TOP, "text": pct(rates[champ]),
                       "color": "gold" if champ == best and len(bench) > 1 else wr_color(rates[champ]),
                       "align": "center"})
    team = session.get("myTeam") or []
    me = session.get("localPlayerCellId")
    for i, p in enumerate(team):
        champ = p.get("championId") or 0
        if not champ:
            continue
        wr = stats.winrate(champ)
        y = TEAM_CY + (i - (len(team) - 1) / 2) * TEAM_DY + TEAM_BELOW
        labels.append({"x": TEAM_X, "y": y, "text": stats.t("wr", pct(wr)),
                       "color": "gold" if p.get("cellId") == me else wr_color(wr), "align": "left"})
    return labels


def my_champion(session: dict) -> int:
    me = session.get("localPlayerCellId")
    return next((p.get("championId") or 0 for p in session.get("myTeam") or [] if p.get("cellId") == me), 0)


def champion_card(stats: Stats, champ_id: int, picked: list[int] | None = None) -> list[list[tuple]]:
    """数据卡的每一行：[(文字, 颜色, 可选的列位置), …]。没有数据的项不写。picked：这局已经拿到的海克斯。"""
    wr = stats.winrate(champ_id)
    row = stats.rank.get(int(champ_id)) or {}
    rows = [[(stats.champ_name(champ_id, full=True), "title"),
             (f"   {row.get('tier') or ''} #{row.get('rank') or '-'}", "gold"),
             ("   " + stats.t("wr", pct(wr)), wr_color(wr))]]
    d = stats.detail(champ_id)
    if not d:
        rows.append([(stats.t("fail"), "dim")])
        return rows
    if d["builds"]:                                   # 每种构筑玩法一行：暴击 / 战士 / 特效 / 坦克……
        rows.append([(stats.t("builds"), "dim"), ("    " + stats.t("builds_hint"), "dim")])
        for b in d["builds"][:6]:
            rows.append([("  " + stats.name("archetypes", b["key"]), "gold"),
                         (" › ".join(stats.name("items", i) for i in b["items"]), "text", 70),
                         (f"  {pct(b['wr'])} ({b['delta'] * 100:+.1f})", wr_color(b["wr"]))])
    line = []
    if d["spells"]:
        line += [(stats.t("spells"), "dim"), (" + ".join(stats.name("summoner-spells", i) for i in d["spells"]), "text")]
    if d["skills"]:
        line += [(stats.t("skills"), "dim"), (d["skills"].replace(">", " > "), "text")]
    if line:
        rows.append(line)
    augs = sorted((a for a in d["augments"] if a["games"] >= STATS_MIN_GAMES), key=lambda a: -a["wr"])[:8]
    if augs:
        rows.append([(stats.t("augments"), "dim"), (stats.t("col_wr"), "dim", 230), (stats.t("col_gain"), "dim", 290)])
        for a in augs:
            rows.append([("  " + stats.name("augments", a["id"]), "text"), (pct(a["wr"]), wr_color(a["wr"]), 230),
                         (f"{a['delta'] * 100:+.1f}", "good" if a["delta"] > 0 else "bad", 290)])
    combos = [c for c in d["combos"] if c["games"] >= STATS_MIN_GAMES][:3]
    if combos:
        rows.append([(stats.t("combos"), "dim"), (stats.t("col_wr"), "dim", 290)])
        for c in combos:
            rows.append([("  " + " + ".join(stats.name("augments", i) for i in c["ids"]), "text"),
                         (pct(c["wr"]), wr_color(c["wr"]), 290)])
    # 海克斯联动出装：增益为正、样本够的，已经拿到的海克斯排前面（金色），其余按增益从高到低，共 5 条
    mine = set(picked or [])
    syn = sorted((s for s in d.get("synergy") or [] if s["delta"] > 0 and s["games"] >= STATS_MIN_GAMES),
                 key=lambda s: (s["aug"] not in mine, -s["delta"]))[:5]
    if syn:
        rows.append([(stats.t("synergy"), "dim"), ("    " + stats.t("synergy_hint"), "dim")])
        for s in syn:
            rows.append([("  " + stats.name("augments", s["aug"]), "gold" if s["aug"] in mine else "text"),
                         (f" → {stats.t('slot', s['slot']) if s['slot'] else ''}{stats.name('items', s['item'])}", "text"),
                         (f"  {pct(s['wr'])} (+{s['delta'] * 100:.1f})", "good")])
    meta = stats.meta
    rows.append([(f"{meta.get('version', '')} · {str(meta.get('date', ''))[5:]} · {stats.t('hide', hotkey_name(HOTKEYS['card']))}",
                  "dim")])
    return rows


def augment_choice(stats: Stats, champ_id: int, aug_id: int, picked: list[int], stage: int | None = None) -> dict:
    """三选一里某个海克斯的胜率（2026-12-01 用户定的规则）：
    胜率：这个英雄这个阶段的 → 这个英雄全阶段的 → 全服这个阶段的 → 全服全阶段的（样本少于 STATS_MIN_GAMES 的跳过）
    组合：已经拿了海克斯、这个英雄的组合里有「它 + 已拿的某一个」，就另外标出组合胜率；有好几组用局数最多的
    （网站每个英雄只给前 10 组组合，所以大多数时候没有）。
    返回 {"wr", "global"（是不是全服的）, "delta"（比这个英雄平时高多少，英雄的数据才有）, "combo"（组合胜率或 None）}"""
    d = stats.detail(champ_id) or {"augments": [], "stages": {}, "combos": []}
    base = stats.winrate(champ_id)
    wr = None
    row = (d.get("stages") or {}).get(str(stage), {}).get(str(aug_id)) if stage else None
    if row and row[1] >= STATS_MIN_GAMES:
        wr = row[0]
    else:
        a = next((a for a in d["augments"] if a["id"] == aug_id and a["games"] >= STATS_MIN_GAMES), None)
        wr = a["wr"] if a else None
    out = {"wr": wr, "global": wr is None, "delta": (wr - base) if wr is not None and base else None, "combo": None}
    if wr is None:
        out["wr"] = stats.augment_winrate(aug_id, stage)
    hits = [c for c in d["combos"] if c["games"] >= STATS_MIN_GAMES and aug_id in c["ids"]
            and any(p in c["ids"] for p in picked if p != aug_id)]
    if hits:
        out["combo"] = max(hits, key=lambda c: c["games"])["wr"]
    return out


def identify_augment(text: str, names: dict[int, str]) -> tuple[int | None, float]:
    """卡片上读出来的名字（OCR，可能错一两个字、中文字之间有空格）→ (海克斯 ID, 相似度 0~1)。
    最像的那个要 ≥0.8 并且比第二像的高出 0.1，不然当成没认出来。
    （试过再比对图标：游戏里的图标画得更大、带外框，而且很多海克斯共用一个图标，比不准，2026-12-01 拿掉了）"""
    scored = augment_scores(text, names)
    if not scored:
        return None, 0.0
    tied = [i for r, i in scored if r == scored[0][0] and name_key(names[i]) == name_key(names[scored[0][1]])]
    if len(tied) > 1:
        # 去掉标点后名字一样（「罪恶快感」和「罪恶快感！」是两个海克斯）：拿带标点的原文再比一次
        import difflib
        raw = re.sub(r"\s+", "", text or "")
        pick = max(tied, key=lambda i: difflib.SequenceMatcher(None, raw, re.sub(r"\s+", "", names[i])).ratio())
        return pick, scored[0][0]
    best, best_id = scored[0]
    second = scored[1][0] if len(scored) > 1 else 0.0
    if best >= 0.8 and best - second >= 0.1:
        return best_id, best
    # OCR 常常错一个字（「魔法飞弹」读成「魔法飞禅」只有 0.75，2026-12-01 实测）：
    # 读到至少 2 个字、最像的明显比第二像的像（高出 0.25），也算认出来
    if best >= 0.6 and best - second >= 0.25 and len(name_key(text)) >= 2:
        return best_id, best
    return None, best


def name_key(s: str) -> str:
    """比较名字时只看字：去掉空格和标点（OCR 常漏读「小蜜蜂！！！」的感叹号、「升级：」的冒号，2026-12-02 实测）。"""
    return re.sub(r"[\W_]+", "", s or "").lower()


def augment_scores(text: str, names: dict[int, str]) -> list[tuple[float, int]]:
    """读出来的名字和每个海克斯名字的相似度，最像的在前。"""
    import difflib
    clean = name_key(text)
    if not clean:
        return []
    return sorted(((difflib.SequenceMatcher(None, clean, name_key(n)).ratio(), i)
                   for i, n in names.items()), reverse=True)


class WinOcr:
    """Windows 自带的文字识别（Windows.Media.Ocr），只用 ctypes 调系统接口：不用装东西、不经过 PowerShell。
    lang 是 "zh-Hans-CN" / "en-US" 这样的语言标签；系统里没装这种语言的识别时 ok 是 False。"""

    def __init__(self, lang: str):
        import ctypes
        import uuid
        from ctypes import wintypes as w
        self.ct = ctypes
        self.HSTRING = ctypes.c_void_p
        c = ctypes.WinDLL("combase")
        c.RoInitialize.argtypes = [ctypes.c_int]
        c.WindowsCreateString.argtypes = [w.LPCWSTR, ctypes.c_uint32, ctypes.POINTER(self.HSTRING)]
        c.WindowsDeleteString.argtypes = [self.HSTRING]
        c.WindowsGetStringRawBuffer.argtypes = [self.HSTRING, ctypes.POINTER(ctypes.c_uint32)]
        c.WindowsGetStringRawBuffer.restype = ctypes.c_void_p
        c.RoGetActivationFactory.argtypes = [self.HSTRING, ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
        self.c, self.guid = c, lambda s: uuid.UUID(s).bytes_le
        c.RoInitialize(1)                                                   # 多线程
        P = ctypes.POINTER(ctypes.c_void_p)
        statics = self._factory("Windows.Media.Ocr.OcrEngine", "5BFFA85A-3384-3540-9940-699120D428A8")
        langs = self._factory("Windows.Globalization.Language", "9B0252AC-0C27-44F8-B792-9793FB66C63E")
        self.bmps = self._factory("Windows.Graphics.Imaging.SoftwareBitmap", "DF0385DB-672F-4A9D-806E-C2442F343E86")
        self.bufs = self._factory("Windows.Security.Cryptography.CryptographicBuffer",
                                  "320B7E22-3CB0-4CDF-8663-1D28910065EB")
        language, self.engine = ctypes.c_void_p(), ctypes.c_void_p()
        tag = self._hstr(lang)
        self._ok(self._call(langs, 6, tag, ctypes.byref(language), types=(self.HSTRING, P)), "Language")
        self.c.WindowsDeleteString(tag)
        self._ok(self._call(statics, 9, language, ctypes.byref(self.engine), types=(ctypes.c_void_p, P)),
                 "TryCreateFromLanguage")
        for o in (language, statics, langs):
            self._release(o)
        self.ok = bool(self.engine.value)

    def _ok(self, hr: int, what: str) -> None:
        if hr < 0:
            raise OSError(f"Windows 文字识别：{what} 失败 0x{hr & 0xFFFFFFFF:08X}")

    def _call(self, obj, index: int, *args, types=()):
        """调用 WinRT 对象虚函数表里的第 index 个方法（0~5 是 IUnknown 和 IInspectable 的）。"""
        ct = self.ct
        vtbl = ct.cast(obj, ct.POINTER(ct.POINTER(ct.c_void_p))).contents
        return ct.WINFUNCTYPE(ct.c_long, ct.c_void_p, *types)(vtbl[index])(obj, *args)

    def _release(self, obj) -> None:
        if obj and getattr(obj, "value", obj):
            self._call(obj, 2)

    def _hstr(self, s: str):
        h = self.HSTRING()
        self._ok(self.c.WindowsCreateString(s, len(s), self.ct.byref(h)), "WindowsCreateString")
        return h

    def _factory(self, cls: str, iid: str):
        out, name = self.ct.c_void_p(), self._hstr(cls)
        self._ok(self.c.RoGetActivationFactory(name, self.guid(iid), self.ct.byref(out)), cls)
        self.c.WindowsDeleteString(name)
        return out

    def read(self, width: int, height: int, bgra: bytes, timeout: float = 5) -> str:
        """一块截图（BGRA 像素）里的文字。"""
        ct, P = self.ct, self.ct.POINTER(self.ct.c_void_p)
        buf, bmp, op, info, result = (ct.c_void_p() for _ in range(5))
        text = self.HSTRING()
        try:
            data = (ct.c_ubyte * len(bgra)).from_buffer_copy(bgra)
            self._ok(self._call(self.bufs, 9, len(bgra), data, ct.byref(buf),       # CreateFromByteArray
                                types=(ct.c_uint32, ct.POINTER(ct.c_ubyte), P)), "CreateFromByteArray")
            self._ok(self._call(self.bmps, 9, buf, 87, width, height, ct.byref(bmp),    # CreateCopyFromBuffer，87 = Bgra8
                                types=(ct.c_void_p, ct.c_int, ct.c_int, ct.c_int, P)), "SoftwareBitmap")
            self._ok(self._call(self.engine, 6, bmp, ct.byref(op), types=(ct.c_void_p, P)), "RecognizeAsync")
            self._ok(self._call(op, 0, self.guid("00000036-0000-0000-C000-000000000046"), ct.byref(info),
                                types=(ct.c_char_p, P)), "IAsyncInfo")
            status, end = ct.c_int(), time.time() + timeout
            while True:                                                     # 等识别做完（异步的）
                self._ok(self._call(info, 7, ct.byref(status), types=(ct.POINTER(ct.c_int),)), "Status")
                if status.value or time.time() > end:
                    break
                time.sleep(0.005)
            if status.value != 1:
                raise OSError(f"Windows 文字识别没做完（状态 {status.value}）")
            self._ok(self._call(op, 8, ct.byref(result), types=(P,)), "GetResults")
            self._ok(self._call(result, 8, ct.byref(text), types=(ct.POINTER(self.HSTRING),)), "Text")
            n = ct.c_uint32()
            p = self.c.WindowsGetStringRawBuffer(text, ct.byref(n))
            return ct.wstring_at(p, n.value) if p else ""
        finally:
            if text.value:
                self.c.WindowsDeleteString(text)
            for o in (result, info, op, bmp, buf):
                self._release(o)


class Overlay:
    """叠在客户端 / 游戏上面的透明窗口：鼠标能点穿、不抢焦点、不注入游戏（只是一个置顶的普通窗口）。

    两个窗口：labels（头像下面的胜率，盖住整个客户端窗口）和 card（快捷键呼出的英雄数据卡）。
    别的线程只调用 update()；窗口自己的线程每 150ms 看一次客户端 / 游戏窗口在哪、是不是在最前面。"""

    KEY = 0xFF00FF                          # 透明色（洋红）：画成这个颜色的地方是透明的
    COLORS = {"text": 0xF3EDE8, "dim": 0xA8978A, "good": 0x8EE07A, "bad": 0x8A8AE0, "gold": 0x6EC8F0,
              "title": 0xFFFFFF, "bg": 0x1E1610, "border": 0x6E5A3C}   # COLORREF 是 0xBBGGRR

    def __init__(self, demo: bool = False):
        import threading
        self.demo = demo
        self.mode = None                    # "select"（选人阶段）/ "game"（游戏里）/ None（都不显示）
        self.labels: list[dict] = []
        self.hole = None                    # 客户端弹窗的位置（1280×720 换算）：选人胜率压在这里面的部分不画
        self.game_labels: list[dict] = []
        self.gold_labels: list[dict] = []
        self.tab_down = False               # Tab 是不是按着（装备价值对比可以设成按住 Tab 才显示）
        self.card: list | None = None
        self.card_on = False
        self.lock = threading.Lock()
        self.dirty = True
        self.hwnd_labels = self.hwnd_card = self.hwnd_gold = None
        self._game = None                   # 游戏窗口在最前面时是它的位置（拖装备对比时换算比例用）
        self._gold_edit = False             # 按住 Tab 或 Ctrl+Shift：装备对比的小窗口能用鼠标拖
        self._gold_frame = False            # 按住 Ctrl+Shift 时再画一圈金色边框
        self._gold_drag = None              # 正在拖：鼠标按下时离窗口左上角多远
        self._gold_size_key, self._gold_size_val = None, (0, 0)
        self.card_s = 1.0                   # 数据卡的缩放比例（_tick 按客户端 / 游戏窗口的高度算）
        self._last = {}
        self._host = None                   # 客户端 / 游戏窗口在最前面时是它的位置
        self._down: dict[str, bool] = {}    # 每个快捷键上一次是不是按着
        self._hook = self._followed = None  # 窗口移动通知（_follow）
        self._card_size_key, self._card_size_val = None, (0, 0)
        self._follow_pid = 0

    def update(self, mode=None, labels=None, card=None, hole=None) -> None:
        with self.lock:
            if (mode, labels or [], card, hole) != (self.mode, self.labels, self.card, self.hole):
                self.mode, self.labels, self.card, self.hole = mode, labels or [], card, hole
                self.dirty = True

    def set_game_labels(self, labels: list[dict]) -> None:
        """游戏里三选一卡片上方的胜率（坐标是游戏窗口里的像素）。"""
        with self.lock:
            if labels != self.game_labels:
                self.game_labels = labels
                self.dirty = True

    def set_gold_labels(self, labels: list[dict]) -> None:
        """游戏窗口顶部的装备价值对比（坐标是游戏窗口里的像素）。"""
        with self.lock:
            if labels != self.gold_labels:
                self.gold_labels = labels
                self.dirty = True

    def toggle_card(self) -> None:
        with self.lock:
            self.card_on = not self.card_on
            self.dirty = True

    def start(self) -> None:
        import threading
        threading.Thread(target=self.run, daemon=True).start()

    # -------- Windows 接口
    def _api(self):
        import ctypes
        from ctypes import wintypes as w
        self.ct, self.w = ctypes, w
        u, g = ctypes.WinDLL("user32", use_last_error=True), ctypes.WinDLL("gdi32")
        k = ctypes.WinDLL("kernel32")
        self.u, self.g = u, g
        LRESULT = ctypes.c_ssize_t
        self.WNDPROC = ctypes.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [("cbSize", w.UINT), ("style", w.UINT), ("lpfnWndProc", self.WNDPROC),
                        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", w.HINSTANCE),
                        ("hIcon", w.HICON), ("hCursor", w.HANDLE), ("hbrBackground", w.HANDLE),
                        ("lpszMenuName", w.LPCWSTR), ("lpszClassName", w.LPCWSTR), ("hIconSm", w.HICON)]

        class PAINTSTRUCT(ctypes.Structure):
            _fields_ = [("hdc", w.HDC), ("fErase", w.BOOL), ("rcPaint", w.RECT), ("fRestore", w.BOOL),
                        ("fIncUpdate", w.BOOL), ("rgbReserved", ctypes.c_byte * 32)]

        self.WNDCLASSEXW, self.PAINTSTRUCT = WNDCLASSEXW, PAINTSTRUCT
        H = w.HANDLE
        sig_u = {
            "DefWindowProcW": (LRESULT, [w.HWND, w.UINT, w.WPARAM, w.LPARAM]),
            "RegisterClassExW": (w.ATOM, [ctypes.POINTER(WNDCLASSEXW)]),
            "CreateWindowExW": (w.HWND, [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int, ctypes.c_int,
                                         ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID]),
            "SetLayeredWindowAttributes": (w.BOOL, [w.HWND, w.DWORD, ctypes.c_ubyte, w.DWORD]),
            "SetWindowPos": (w.BOOL, [w.HWND, w.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.UINT]),
            "ShowWindow": (w.BOOL, [w.HWND, ctypes.c_int]),
            "InvalidateRect": (w.BOOL, [w.HWND, w.LPVOID, w.BOOL]),
            "BeginPaint": (w.HDC, [w.HWND, ctypes.POINTER(PAINTSTRUCT)]),
            "EndPaint": (w.BOOL, [w.HWND, ctypes.POINTER(PAINTSTRUCT)]),
            "GetClientRect": (w.BOOL, [w.HWND, ctypes.POINTER(w.RECT)]),
            "GetWindowRect": (w.BOOL, [w.HWND, ctypes.POINTER(w.RECT)]),
            "FindWindowW": (w.HWND, [w.LPCWSTR, w.LPCWSTR]),
            "GetForegroundWindow": (w.HWND, []),
            "GetAncestor": (w.HWND, [w.HWND, w.UINT]),
            "IsIconic": (w.BOOL, [w.HWND]),
            "IsWindowVisible": (w.BOOL, [w.HWND]),
            "GetAsyncKeyState": (ctypes.c_short, [ctypes.c_int]),
            "GetWindowThreadProcessId": (w.DWORD, [w.HWND, ctypes.POINTER(w.DWORD)]),
            "SetWinEventHook": (w.HANDLE, [w.DWORD, w.DWORD, w.HMODULE, ctypes.c_void_p, w.DWORD, w.DWORD, w.DWORD]),
            "UnhookWinEvent": (w.BOOL, [w.HANDLE]),
            "SetTimer": (ctypes.c_size_t, [w.HWND, ctypes.c_size_t, w.UINT, w.LPVOID]),
            "GetMessageW": (w.BOOL, [ctypes.POINTER(w.MSG), w.HWND, w.UINT, w.UINT]),
            "TranslateMessage": (w.BOOL, [ctypes.POINTER(w.MSG)]),
            "DispatchMessageW": (LRESULT, [ctypes.POINTER(w.MSG)]),
            "FillRect": (ctypes.c_int, [w.HDC, ctypes.POINTER(w.RECT), H]),
            "GetWindowLongPtrW": (ctypes.c_ssize_t, [w.HWND, ctypes.c_int]),
            "SetWindowLongPtrW": (ctypes.c_ssize_t, [w.HWND, ctypes.c_int, ctypes.c_ssize_t]),
            "SetCapture": (w.HWND, [w.HWND]),
            "ReleaseCapture": (w.BOOL, []),
            "GetCursorPos": (w.BOOL, [ctypes.POINTER(w.POINT)]),
        }
        sig_g = {
            "CreateCompatibleDC": (w.HDC, [w.HDC]),
            "CreateCompatibleBitmap": (H, [w.HDC, ctypes.c_int, ctypes.c_int]),
            "SelectObject": (H, [w.HDC, H]),
            "DeleteObject": (w.BOOL, [H]),
            "DeleteDC": (w.BOOL, [w.HDC]),
            "BitBlt": (w.BOOL, [w.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HDC,
                                ctypes.c_int, ctypes.c_int, w.DWORD]),
            "CreateSolidBrush": (H, [w.DWORD]),
            "CreatePen": (H, [ctypes.c_int, ctypes.c_int, w.DWORD]),
            "RoundRect": (w.BOOL, [w.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int]),
            "SetBkMode": (ctypes.c_int, [w.HDC, ctypes.c_int]),
            "ExcludeClipRect": (ctypes.c_int, [w.HDC] + [ctypes.c_int] * 4),
            "SetTextColor": (w.DWORD, [w.HDC, w.DWORD]),
            "CreateFontW": (H, [ctypes.c_int] * 5 + [w.DWORD] * 8 + [w.LPCWSTR]),
            "TextOutW": (w.BOOL, [w.HDC, ctypes.c_int, ctypes.c_int, w.LPCWSTR, ctypes.c_int]),
            "GetTextExtentPoint32W": (w.BOOL, [w.HDC, w.LPCWSTR, ctypes.c_int, ctypes.POINTER(w.SIZE)]),
        }
        for lib, sig in ((u, sig_u), (g, sig_g)):
            for name, (res, args) in sig.items():
                f = getattr(lib, name)
                f.restype, f.argtypes = res, args
        k.GetModuleHandleW.restype, k.GetModuleHandleW.argtypes = w.HMODULE, [w.LPCWSTR]
        self.hinst = k.GetModuleHandleW(None)

    def _window(self, name: str):
        ex = 0x80000 | 0x20 | 0x8 | 0x80 | 0x8000000     # LAYERED | TRANSPARENT（点穿）| TOPMOST | TOOLWINDOW | NOACTIVATE
        hwnd = self.u.CreateWindowExW(ex, "AramHelperOverlay", name, 0x80000000, 0, 0, 1, 1,   # WS_POPUP
                                      None, None, self.hinst, None)
        self.u.SetLayeredWindowAttributes(hwnd, self.KEY, 240, 0x1 | 0x2)             # LWA_COLORKEY | LWA_ALPHA
        return hwnd

    def run(self) -> None:
        try:
            self._api()
            try:
                self.u.SetProcessDpiAwarenessContext(self.ct.c_void_p(-4))   # 坐标用真实像素
            except (AttributeError, OSError):
                pass
            self._proc = self.WNDPROC(self._wndproc)
            wc = self.WNDCLASSEXW()
            wc.cbSize = self.ct.sizeof(wc)
            wc.lpfnWndProc, wc.hInstance, wc.lpszClassName = self._proc, self.hinst, "AramHelperOverlay"
            self.u.RegisterClassExW(wc)
            self.hwnd_labels = self._window("ARAM overlay")
            self.hwnd_card = self._window("ARAM card")
            self.hwnd_gold = self._window("ARAM gold")                      # 装备价值对比（能拖，所以单独一个窗口）
            self.u.SetTimer(self.hwnd_labels, 1, 150, None)                 # 1：位置和显示
            self.u.SetTimer(self.hwnd_labels, 2, 40, None)                  # 2：看快捷键有没有按下
            # 窗口一移动 Windows 就通知（不用等下一次 150ms 的检查）：拖动客户端时胜率跟着走，不会拖影
            self.WINEVENTPROC = self.ct.WINFUNCTYPE(None, self.w.HANDLE, self.w.DWORD, self.w.HWND, self.w.LONG,
                                                    self.w.LONG, self.w.DWORD, self.w.DWORD)
            self._evproc = self.WINEVENTPROC(self._on_move)                 # 留着引用，不然会被回收
            msg = self.w.MSG()
            while self.u.GetMessageW(msg, None, 0, 0) > 0:
                self.u.TranslateMessage(msg)
                self.u.DispatchMessageW(msg)
        except Exception as e:
            log(f"overlay 出错：{e!r}")

    def _wndproc(self, hwnd, msg, wparam, lparam):
        try:
            if msg == 0x0113:                                               # WM_TIMER
                if wparam == 2:
                    self._keys()
                else:
                    self._tick()
                return 0
            if msg == 0x000F:                                               # WM_PAINT
                self._paint(hwnd)
                return 0
            if msg == 0x0014:                                               # WM_ERASEBKGND：自己画
                return 1
            if hwnd == self.hwnd_gold and msg in (0x0021, 0x0201, 0x0200, 0x0202):
                return self._gold_mouse(hwnd, msg)
        except Exception as e:
            log(f"overlay 出错：{e!r}")
        return self.u.DefWindowProcW(hwnd, msg, wparam, lparam)

    # -------- 位置和显示
    def _rect(self, cls: str, title: str):
        """某个窗口（LOL 客户端 / 游戏）在最前面时返回它的 (左, 上, 宽, 高)，否则 None。
        要连标题一起找：Riot Client（启动器）的窗口类名也是 RCLIENT。"""
        hwnd = self.u.FindWindowW(cls, title)
        if not hwnd or self.u.IsIconic(hwnd) or not self.u.IsWindowVisible(hwnd):
            return None
        self._follow(hwnd)
        fg = self.u.GetForegroundWindow()
        if not self.demo and self.u.GetAncestor(fg, 2) != hwnd:            # GA_ROOT：别的程序在前面就藏起来
            return None
        r = self.w.RECT()
        self.u.GetWindowRect(hwnd, r)
        return (r.left, r.top, r.right - r.left, r.bottom - r.top) if r.right > r.left else None

    def _follow(self, hwnd) -> None:
        """盯住这个窗口（客户端 / 游戏）所在的程序：它的窗口一移动就马上重新摆放（只听这一个程序的移动事件）。"""
        if hwnd == self._followed or not getattr(self, "_evproc", None):
            return
        pid = self.w.DWORD()
        self.u.GetWindowThreadProcessId(hwnd, self.ct.byref(pid))
        if pid.value and pid.value != self._follow_pid:
            if self._hook:
                self.u.UnhookWinEvent(self._hook)
            # EVENT_OBJECT_LOCATIONCHANGE，WINEVENT_OUTOFCONTEXT：回调在这个线程的消息循环里跑
            self._hook = self.u.SetWinEventHook(0x800B, 0x800B, None, self._evproc, pid.value, 0, 0)
            self._follow_pid = pid.value
        self._followed = hwnd

    def _on_move(self, _hook, _event, hwnd, id_object, _child, _thread, _time) -> None:
        if id_object == 0 and hwnd and hwnd == self._followed:              # OBJID_WINDOW：窗口本身动了
            try:
                self._tick()
            except Exception as e:
                log(f"overlay 出错：{e!r}")

    def _place(self, hwnd, rect) -> None:
        if rect is None:
            self.u.ShowWindow(hwnd, 0)                                      # SW_HIDE
            return
        x, y, cx, cy = rect
        self.u.SetWindowPos(hwnd, self.w.HWND(-1), x, y, cx, cy, 0x10 | 0x40)   # HWND_TOPMOST, NOACTIVATE | SHOWWINDOW

    def _keys(self) -> None:
        """快捷键：直接看键盘上这几个键是不是都按着（按下那一刻切换一次）。
        不用 RegisterHotKey：用它时选人能打开数据卡，进了游戏按了没反应、关不掉（2026-11-30 用户实测），
        应该是游戏用「原始输入」读键盘、屏蔽了别的程序注册的快捷键（RIDEV_NOHOTKEYS）。
        只在客户端 / 游戏在最前面时才认（在别的程序里按不算）。
        all：显示 / 隐藏全部 overlay（overlay 关着时也要认，所以自己看客户端 / 游戏在不在最前面）；card：数据卡。"""
        for kind in ("all", "card"):
            vks = HOTKEYS.get(kind) or []
            down = bool(vks) and all(self.u.GetAsyncKeyState(vk) & 0x8000 for vk in vks)
            if down and not self._down.get(kind):
                if kind == "all" and (self._host or self._rect("RCLIENT", "League of Legends")
                                      or self._rect("RiotWindowClass", "League of Legends (TM) Client")):
                    set_overlay_on(not OVERLAY_ON["on"])
                    self.dirty = True
                    self._tick()
                elif kind == "card" and self._host:
                    self.toggle_card()
                    self._tick()
            self._down[kind] = down
        tab = bool(self.u.GetAsyncKeyState(0x09) & 0x8000)
        if tab != self.tab_down:
            self.tab_down = tab
            if GOLD["mode"] == "tab" and self._host:            # 按下 / 松开 Tab：马上显示 / 收起
                self.dirty = True
                self._tick()
        edit, frame = self._gold_keys()
        if frame != self._gold_frame:
            self._gold_frame = frame
            self.dirty = True
        if edit != self._gold_edit and not self._gold_drag:            # 拖到一半松开按键：拖完再说
            self._set_gold_edit(edit)

    def _gold_keys(self) -> tuple[bool, bool]:
        """(能不能拖, 要不要画金色边框)。按住 Tab 就能直接用鼠标拖；Ctrl+Shift 也行，还会画一圈边框，方便找。"""
        if not (self._game and self.gold_labels) or GOLD["mode"] == "off":
            return False, False
        down = lambda vk: bool(self.u.GetAsyncKeyState(vk) & 0x8000)
        frame = down(0x11) and down(0x10)
        return frame or down(0x09), frame

    # -------- 拖动装备对比：按住 Tab（或 Ctrl+Shift）时窗口不再点穿，鼠标按住拖，松手记住位置（按游戏窗口的比例）
    def _set_gold_edit(self, on: bool) -> None:
        self._gold_edit = on
        style = self.u.GetWindowLongPtrW(self.hwnd_gold, -20)            # GWL_EXSTYLE
        self.u.SetWindowLongPtrW(self.hwnd_gold, -20, (style & ~0x20) if on else (style | 0x20))   # WS_EX_TRANSPARENT
        self.dirty = True
        self._tick()

    def _gold_mouse(self, hwnd, msg) -> int:
        if msg == 0x0021:                                               # WM_MOUSEACTIVATE：点了也别抢游戏的焦点
            return 3                                                    # MA_NOACTIVATE
        p, r = self.w.POINT(), self.w.RECT()
        self.u.GetCursorPos(p)
        self.u.GetWindowRect(hwnd, r)
        if msg == 0x0201:                                               # 按下：开始拖
            self._gold_drag = (p.x - r.left, p.y - r.top)
            self.u.SetCapture(hwnd)
        elif msg == 0x0200 and self._gold_drag:                         # 拖着走
            self.u.SetWindowPos(hwnd, None, p.x - self._gold_drag[0], p.y - self._gold_drag[1], 0, 0, 0x1 | 0x4 | 0x10)
        elif msg == 0x0202 and self._gold_drag:                         # 松手：记住位置
            self._gold_drag = None
            self.u.ReleaseCapture()
            if self._game:
                gx, gy, gw, gh = self._game
                pos = gold_anchor(r.left - gx, r.top - gy, r.right - r.left, gw, gh)
                GOLD["pos"] = pos
                save_config_value("gold_pos", pos)
                log(f"装备价值对比挪到了 {pos}")
                with self.lock:                                         # 不等下一次读装备：马上按新位置摆
                    self.gold_labels = [{**lab, **gold_place(pos, gw, gh)} for lab in self.gold_labels]
            self._set_gold_edit(self._gold_keys()[0])
        return 0

    def _gold(self) -> list[dict]:
        """现在要画的装备价值对比：设成「按住 Tab 时显示」就只在 Tab 按着时画。"""
        shown = (GOLD["mode"] == "always" or (GOLD["mode"] == "tab" and self.tab_down)
                 or self._gold_edit or self._gold_drag)                 # 拖的时候不管哪种设置都显示
        return self.gold_labels if shown else []

    def _tick(self) -> None:
        with self.lock:
            mode, card_on, dirty = self.mode, self.card_on, self.dirty
            self.dirty = False
        if not OVERLAY_ON["on"]:                    # 关掉了（托盘或快捷键）：马上全部藏起来
            mode = None
        if mode is None and card_on:                # 离开选人 / 游戏就收起，下次选人从收起的状态开始
            with self.lock:
                self.card_on = card_on = False
        client = self._rect("RCLIENT", "League of Legends") if mode == "select" else None
        if self.demo and mode == "select" and client is None:
            client = (100, 100, 1280, 720)
        game = self._rect("RiotWindowClass", "League of Legends (TM) Client") if mode == "game" else None
        if self.demo and mode == "game" and game is None:
            game = (100, 100, 1280, 720)
        host = client or game
        self._host, self._game = host, game
        card_rect = None
        if card_on and host and self.card:
            left, top, width, height = host
            self.card_s = max(0.8, height / (720 if client else 1080))     # 客户端按 720 高、游戏按 1080 高缩放
            key = (self.card, self.card_s)                             # 量字很慢：内容和大小没变就用上次量的
            if self._card_size_key != key:
                self._card_size_key, self._card_size_val = key, self._card_size(self.card_s)
            cw, ch = self._card_size_val
            card_rect = (left + width - cw - round(width * 0.015), top + round(height * (0.14 if client else 0.16)),
                         cw, ch)
        with self.lock:
            labels_rect = client or (game if self.game_labels else None)
            gold = self._gold()
        gold_rect = None
        if self._gold_drag:                                         # 正在拖：位置归鼠标管（照窗口现在在哪）
            r = self.w.RECT()
            self.u.GetWindowRect(self.hwnd_gold, r)
            gold_rect = (r.left, r.top, r.right - r.left, r.bottom - r.top)
        elif game and gold:
            lab = gold[0]
            key = (lab["text"], lab.get("size"))
            if self._gold_size_key != key:
                self._gold_size_key, self._gold_size_val = key, self._label_size(lab)
            bw, bh = self._gold_size_val
            gold_rect = (game[0] + lab["x"] - {"center": bw // 2, "right": bw}.get(lab["align"], 0),
                         game[1] + lab["y"], bw, bh)
        state = {"labels": labels_rect, "card": card_rect, "gold": gold_rect}
        if state == self._last and not dirty:
            return
        pairs = ((self.hwnd_labels, labels_rect, self._last.get("labels")),
                 (self.hwnd_card, card_rect, self._last.get("card")),
                 (self.hwnd_gold, gold_rect, self._last.get("gold")))
        if not dirty and self._last and all((new is None) == (old is None) and (new is None or new[2:] == old[2:])
                                            for _h, new, old in pairs):
            # 只是位置变了（拖动客户端窗口）：把画好的那层整个挪过去，不重画——拖动时才跟得上
            for h, new, _old in pairs:
                if new:
                    self.u.SetWindowPos(h, None, new[0], new[1], 0, 0, 0x1 | 0x4 | 0x10)   # NOSIZE | NOZORDER | NOACTIVATE
        else:
            for h, new, _old in pairs:
                self._place(h, new)
                self.u.InvalidateRect(h, None, True)
        self._last = state

    # -------- 画
    def _font(self, px: int, bold: bool = False):
        return self.g.CreateFontW(-max(px, 9), 0, 0, 0, 700 if bold else 400, 0, 0, 0, 1, 0, 0, 5, 0,
                                  "Microsoft YaHei UI")                    # CLEARTYPE_QUALITY

    def _measure(self, dc, text: str) -> tuple[int, int]:
        size = self.w.SIZE()
        self.g.GetTextExtentPoint32W(dc, text, len(text), size)
        return size.cx, size.cy

    def _box(self, dc, x, y, cx, cy, r, border: str = "border") -> None:
        brush, pen = self.g.CreateSolidBrush(self.COLORS["bg"]), self.g.CreatePen(0, 1, self.COLORS[border])
        ob, op = self.g.SelectObject(dc, brush), self.g.SelectObject(dc, pen)
        self.g.RoundRect(dc, x, y, x + cx, y + cy, r, r)
        self.g.SelectObject(dc, ob), self.g.SelectObject(dc, op)
        self.g.DeleteObject(brush), self.g.DeleteObject(pen)

    def _text(self, dc, x, y, text, color) -> None:
        self.g.SetTextColor(dc, self.COLORS.get(color, self.COLORS["text"]))
        self.g.TextOutW(dc, x, y, text, len(text))

    def _card_size(self, s: float) -> tuple[int, int]:
        dc = self.g.CreateCompatibleDC(None)
        font = self._font(round(13 * s))
        old = self.g.SelectObject(dc, font)
        width, line = 0, round(20 * s)
        for row in self.card or []:
            x = 0
            for seg in row:
                if len(seg) > 2:
                    x = max(x, round(seg[2] * s))
                x += self._measure(dc, seg[0])[0]
            width = max(width, x)
        self.g.SelectObject(dc, old)
        self.g.DeleteObject(font)
        self.g.DeleteDC(dc)
        pad = round(12 * s)
        return width + 2 * pad, line * len(self.card or []) + 2 * pad - round(4 * s)

    def _paint(self, hwnd) -> None:
        ps = self.PAINTSTRUCT()
        hdc = self.u.BeginPaint(hwnd, ps)
        rc = self.w.RECT()
        self.u.GetClientRect(hwnd, rc)
        cx, cy = rc.right, rc.bottom
        if cx > 0 and cy > 0:
            mem = self.g.CreateCompatibleDC(hdc)
            bmp = self.g.CreateCompatibleBitmap(hdc, cx, cy)
            oldbmp = self.g.SelectObject(mem, bmp)
            key = self.g.CreateSolidBrush(self.KEY)
            self.u.FillRect(mem, rc, key)
            self.g.DeleteObject(key)
            self.g.SetBkMode(mem, 1)                                        # TRANSPARENT
            with self.lock:
                labels, card, mode, hole = list(self.labels), self.card, self.mode, self.hole
                game_labels = list(self.game_labels)
                gold = list(self._gold())
            if hwnd == self.hwnd_gold:
                if gold:                                                    # 小窗口就是这一行的大小：从左上角画
                    self._paint_labels(mem, 1.0, [{**gold[0], "x": 0, "y": 0, "align": "left",
                                                   "edit": self._gold_frame or bool(self._gold_drag)}])
            elif hwnd == self.hwnd_labels:
                if mode == "game":
                    self._paint_labels(mem, 1.0, game_labels)              # 游戏里的坐标已经是窗口像素
                else:
                    s = cx / 1280                                           # 选人界面按 1280×720 量的
                    if hole:                                                # 客户端开着弹窗：压在弹窗里的那部分不画
                        self.g.ExcludeClipRect(mem, *(round(v * s) for v in hole))
                    self._paint_labels(mem, s, labels)
            elif card:
                self._paint_card(mem, cx, cy, card)
            self.g.BitBlt(hdc, 0, 0, cx, cy, mem, 0, 0, 0x00CC0020)         # SRCCOPY
            self.g.SelectObject(mem, oldbmp)
            self.g.DeleteObject(bmp)
            self.g.DeleteDC(mem)
        self.u.EndPaint(hwnd, ps)

    @staticmethod
    def _label_pad(lab: dict, px: int) -> int:
        return round(px * (0.3 if lab["align"] == "center" else 0.45))

    def _label_size(self, lab: dict) -> tuple[int, int]:
        """一个标签（游戏里的，带 size）画出来多大：和 _paint_labels 的算法一样。"""
        dc = self.g.CreateCompatibleDC(None)
        font = self._font(lab["size"], bold=True)
        old = self.g.SelectObject(dc, font)
        tw, th = self._measure(dc, lab["text"])
        self.g.SelectObject(dc, old)
        self.g.DeleteObject(font)
        self.g.DeleteDC(dc)
        return tw + 2 * self._label_pad(lab, lab["size"]), th

    def _paint_labels(self, dc, s: float, labels: list) -> None:
        fonts: dict[int, object] = {}
        old = None
        for lab in labels:
            # 字号：roll 池格子里的 11、队友名字下面的 12（都按 1280×720）；三选一的自己带 size
            px = lab.get("size") or round((11 if lab["align"] == "center" else 12) * s)
            if px not in fonts:
                fonts[px] = self._font(px, bold=True)
            prev = self.g.SelectObject(dc, fonts[px])
            old = old or prev
            tw, th = self._measure(dc, lab["text"])
            padx, pady = self._label_pad(lab, px), 0
            bw, bh = tw + 2 * padx, th + 2 * pady
            x = round(lab["x"] * s) - {"center": bw // 2, "right": bw}.get(lab["align"], 0)   # x 是中间 / 右边 / 左边
            y = round(lab["y"] * s)
            self._box(dc, x, y, bw, bh, round(px / 2), "gold" if lab.get("edit") else "border")   # 拖的时候金边
            tx = x + padx
            for text, color in lab.get("segs") or [(lab["text"], lab["color"])]:   # segs：一行里分几段不同颜色
                self._text(dc, tx, y + pady, text, color)
                tx += self._measure(dc, text)[0]
        if old:
            self.g.SelectObject(dc, old)
        for f in fonts.values():
            self.g.DeleteObject(f)

    def _paint_card(self, dc, width: int, height: int, card: list) -> None:
        s = self.card_s
        self._box(dc, 0, 0, width, height, round(12 * s))
        font, bold = self._font(round(13 * s)), self._font(round(14 * s), bold=True)
        old = self.g.SelectObject(dc, font)
        pad, line = round(12 * s), round(20 * s)
        for i, row in enumerate(card):
            x, y = pad, pad + i * line
            for seg in row:
                if len(seg) > 2:
                    x = max(x, pad + round(seg[2] * s))
                self.g.SelectObject(dc, bold if seg[1] == "title" else font)
                self._text(dc, x, y, seg[0], seg[1])
                x += self._measure(dc, seg[0])[0]
        self.g.SelectObject(dc, old)
        self.g.DeleteObject(font)
        self.g.DeleteObject(bold)


# 客户端开了弹窗（任务、商店、个人资料…）时整个界面会压暗，头像胜率还画在最上面就压在弹窗上了。
# 看右上角 ? _ 齿轮 × 那几个按钮：2026-12-05 截图量的，平时最亮约 155，开着弹窗只有约 65
MODAL_ICON_LUMA, MODAL_ICON_MIN = 110, 12          # 亮过 110 的点不到 12 个就算压暗了


def modal_icons_box(left: int, top: int, width: int, height: int) -> tuple[int, int, int, int]:
    """客户端右上角那排按钮在屏幕上的位置 (x, y, 宽, 高)：按 1280×720 量的，跟窗口高度缩放。"""
    k = height / 720
    return (left + width - round(140 * k), top + round(6 * k), round(132 * k), round(20 * k))


def icons_dimmed(px: bytes) -> bool:
    """BGRA 像素里亮的点太少：按钮被弹窗的遮罩压暗了。"""
    lit = 0
    for i in range(0, len(px) - 3, 4):
        if (px[i + 2] * 299 + px[i + 1] * 587 + px[i] * 114) // 1000 > MODAL_ICON_LUMA:
            lit += 1
            if lit >= MODAL_ICON_MIN:
                return False
    return True


def client_modal_open(screen) -> bool:
    """客户端是不是开着弹窗（截右上角按钮看亮度；不截分层窗口，免得把 overlay 自己截进去）。"""
    rect = screen.client_rect() if screen else None
    if not rect:
        return False
    return icons_dimmed(screen.grab(*modal_icons_box(*rect), layered=False))


# 弹窗的边框：2 像素宽的暗金色线，弹窗在客户端里上下左右都居中（2026-12-05 任务弹窗截图：1280×720 里
# 左 160、右 1121，上 81、下 638）。边框外面是压暗的客户端（亮度 10～20），线本身 50～100
MODAL_LINE_LUMA, MODAL_LINE_STEP, MODAL_LINE_GOLD = 45, 22, 5
MODAL_LINE_SHARE, MODAL_LINE_SAMPLES = 0.75, 16


def _lines(px: bytes, width: int, height: int, along_x: bool, samples: int) -> list[list[tuple]]:
    """BGRA 像素里抽几行（along_x）或几列，每条是 [(亮度, 金不金), …]。"""
    out = []
    count = height if along_x else width
    for j in range(samples):
        k = round((j + 0.5) * count / samples)
        k = min(count - 1, k)
        line = []
        for i in range(width if along_x else height):
            o = ((k * width + i) if along_x else (i * width + k)) * 4
            b, g, r = px[o], px[o + 1], px[o + 2]
            line.append(((r * 299 + g * 587 + b * 114) // 1000, r >= b + MODAL_LINE_GOLD))
        out.append(line)
    return out


def border_hits(lines: list[list[tuple]]) -> list[int]:
    """从线的开头往里看：哪些位置是一条边框（大部分抽样线在这里都有暗金色、比外面亮一截的点）。"""
    n = len(lines[0]) if lines else 0
    hits = []
    for i in range(3, n):
        votes = 0
        for line in lines:
            lum, gold = line[i]
            if gold and lum >= MODAL_LINE_LUMA and lum >= line[i - 4 if i >= 4 else 0][0] + MODAL_LINE_STEP:
                votes += 1
        if votes >= len(lines) * MODAL_LINE_SHARE:
            hits.append(i)
    return hits


def mirrored_border(lines: list[list[tuple]]) -> tuple[int, int] | None:
    """一个方向上弹窗的两条边 (前, 后)：两头各找边框，要左右（上下）对称才算；取最外面那一对。"""
    if not lines:
        return None
    n = len(lines[0])
    front = border_hits(lines)
    back = [n - 1 - i for i in border_hits([line[::-1] for line in lines])]
    for a in front:
        for b in back:
            if b > a + n // 4 and abs(a + b - (n - 1)) <= 5:
                return a, b
    return None


def find_modal(rows: bytes, cols: bytes, width: int, height: int, band_w: int, band_h: int) -> tuple | None:
    """rows：客户端正中间一条横带（全宽 × band_h）；cols：正中间一条竖带（band_w × 全高），都是 BGRA。
    返回弹窗在客户端里的 (左, 上, 右, 下)，找不到 None。"""
    xs = mirrored_border(_lines(rows, width, band_h, True, MODAL_LINE_SAMPLES))
    ys = mirrored_border(_lines(cols, band_w, height, False, MODAL_LINE_SAMPLES))
    return (xs[0], ys[0], xs[1], ys[1]) if xs and ys else None


def client_modal(screen) -> tuple | None:
    """客户端开着弹窗时：弹窗的位置，按 1280×720 换算 (左, 上, 右, 下)；找不到边框就是整个客户端（全挡住）。
    没开弹窗时 None。"""
    rect = screen.client_rect() if screen else None
    if not rect or not icons_dimmed(screen.grab(*modal_icons_box(*rect), layered=False)):
        return None
    left, top, width, height = rect
    band_h, band_w = max(8, height // 5), max(8, width // 5)
    rows = screen.grab(left, top + (height - band_h) // 2, width, band_h, layered=False)
    cols = screen.grab(left + (width - band_w) // 2, top, band_w, height, layered=False)
    box = find_modal(rows, cols, width, height, band_w, band_h)
    if not box:
        return (0, 0, 1280, 720)
    k = 1280 / width
    return tuple(round(v * k) for v in box)


def overlay_feeder(stats: Stats, overlay: Overlay, stop) -> None:
    """每秒看一次客户端：选人阶段（有 roll 池的模式）写头像胜率，游戏里只留数据卡；别的时候都藏起来。
    客户端开着弹窗（任务等）时，头像胜率压在弹窗里的部分不画（像被弹窗挡住一样），找不到弹窗边框就全不画。"""
    mine = 0                                    # 选人时用的英雄：进游戏以后数据卡还显示它
    last_err, last_conn = "", None
    try:
        screen = Screen()
    except Exception:
        screen = None
    while not stop.is_set():
        conn = CLIENT.get("conn")
        if not OVERLAY_ON["on"] or not conn:
            overlay.update(None)
            stop.wait(2)
            continue
        try:
            lcu = Lcu(*conn)
            if conn != last_conn:                       # 客户端（重新）启动：按它的语言决定 overlay 用中文还是英文
                stats.lang = stats_lang(lcu.get("/riotclient/region-locale").get("locale"))
                last_conn = conn
            phase = lcu.get("/lol-gameflow/v1/gameflow-phase")
            if phase == "ChampSelect":
                session = lcu.get("/lol-champ-select/v1/session")
                if session.get("benchEnabled"):                     # 大乱斗、Mayhem 这类有 roll 池的模式
                    stats.refresh()
                    mine = my_champion(session) or mine
                    overlay.update("select", select_labels(session, stats),
                                   champion_card(stats, mine) if mine and stats.ready() else None,
                                   client_modal(screen))
                else:
                    overlay.update(None)
                stop.wait(1)
                continue
            if phase == "InProgress" and GAME["id"] is None:   # 刚进游戏：记下这局的 ID、是不是 Mayhem、用的英雄
                stats.refresh()                                 # 助手开打以后才启动时，选人那里没加载过数据
                data = (lcu.get("/lol-gameflow/v1/session") or {}).get("gameData") or {}
                queue = data.get("queue") or {}
                if not mine:                                    # 助手是开打以后才启动的（没看到选人）
                    me = lcu.get("/lol-summoner/v1/current-summoner").get("puuid")
                    mine = next((p.get("championId") or 0 for p in data.get("playerChampionSelections") or []
                                 if p.get("puuid") == me), 0)
                GAME.update(id=data.get("gameId") or -1, champ=mine,
                            mayhem=queue.get("id") == 2400 or queue.get("gameMode") == "KIWI")
            if phase == "InProgress" and mine:
                overlay.update("game", [], champion_card(stats, mine, GAME["picked"]) if stats.ready() else None)
            else:
                overlay.update(None)
                if phase not in ("InProgress", "WaitingForStats", "PreEndOfGame", "EndOfGame"):
                    mine = 0
                    GAME.update(id=None, champ=0, mayhem=False)
        except Exception as e:
            if repr(e) != last_err:                            # 同样的错只记一次（客户端重启时每 2 秒都会出错）
                log(f"overlay 读客户端出错：{e!r}")
            last_err = repr(e)
            overlay.update(None)
        stop.wait(2)


OVERLAY_ON = {"on": True}


def set_overlay_on(on: bool) -> None:
    """显示 / 隐藏全部 overlay（托盘开关和快捷键都走这里），记进 helper_config.json。"""
    OVERLAY_ON["on"] = on
    save_config_value("overlay", on)
    log(f"英雄胜率 overlay：{'显示' if on else '隐藏'}")
# 这局游戏：overlay_feeder 写，augment_watcher 读。picked 是这局已经拿到的海克斯（按顺序）
GAME: dict = {"id": None, "champ": 0, "mayhem": False, "picked": []}

# Mayhem 三选一界面的位置（2026-12-01 按 1920×1080 无边框截图量的）：卡片高度跟着窗口高度缩放、横向居中
AUG_CARD_CX = (593, 960, 1328)          # 三张卡片的中心 x
AUG_CARD_HALF, AUG_CARD_Y = 158, (195, 718)
AUG_NAME_HALF, AUG_NAME_Y = 160, (398, 466)     # 卡片上的海克斯名字（往上留一行：英文长名字会分两行，整块往上挪）
AUG_TAG_HALF, AUG_TAG_Y = 120, (458, 484)       # 名字下面那一行小字：海克斯是「伤害」「功能」…，属性锻造器写「属性锻造器」
# 卡片上沿的亮边框：三张都亮才算面板开着，开着才跑 OCR（平时打游戏一个字都不读）。
# 2026-12-02 量过：三选一截图三张都是 100%（死了画面变暗的也是），平时打游戏最低 30%
AUG_EDGE_HALF, AUG_EDGE_Y = 130, (190, 206)
AUG_EDGE_LUMA, AUG_EDGE_MIN = 110, 0.9


def edge_bright(px: bytes, width: int, height: int) -> float:
    """BGRA 像素里最亮的那一行：亮度超过 AUG_EDGE_LUMA 的点占多少（每 3 个点看一个）。"""
    best, stride = 0.0, width * 4
    for y in range(height):
        row = px[y * stride:(y + 1) * stride]
        pts = range(0, stride, 12)
        lit = sum(1 for x in pts if (row[x + 2] * 299 + row[x + 1] * 587 + row[x] * 114) // 1000 > AUG_EDGE_LUMA)
        best = max(best, lit / len(pts))
    return best
# 属性锻造器（护甲碎片、力量碎片…）也是三张卡，但不是海克斯：不标胜率。小字常读不全（「属性锻」「属性造器」），
# 所以「锻造」「属性」有一个就算；海克斯的小字是「伤害」「功能」「速度」「任务线」之类
ANVIL_WORDS = ("锻造", "属性", "anvil")


def is_anvil(tag_text: str) -> bool:
    clean = re.sub(r"\s+", "", tag_text or "").lower()
    return any(w in clean for w in ANVIL_WORDS)


def upscale(px: bytes, width: int, height: int, k: int = 3) -> bytes:
    """BGRA 像素放大 k 倍（每个点变成 k×k）：名字下面那行小字只有十来个像素高，不放大 OCR 读不出来。"""
    stride, out = width * 4, []
    for y in range(height):
        row = px[y * stride:(y + 1) * stride]
        wide = b"".join(row[x:x + 4] * k for x in range(0, stride, 4))
        out.append(wide * k)
    return b"".join(out)
AUG_OCR_SECONDS = 0.6
AUG_CLOSED_MISSES = 4                   # 连续这么多次（约 2.4 秒）读不到名字才算面板关了：卡片闪光、动画会让偶尔读不出来
AUG_PICK_SECONDS = 6                    # 点了卡片以后这么久之内面板关了，才算拿了那张


def augment_layout(width: int, height: int) -> list[dict]:
    """游戏窗口里三张卡片的位置（相对窗口左上角）：[{"cx", "card": (x0, y0, x1, y1), "name": (…)}]。"""
    k = height / 1080
    out = []
    for base in AUG_CARD_CX:
        cx = round(width / 2 + (base - 960) * k)
        out.append({"cx": cx, "k": k,
                    "card": (cx - round(AUG_CARD_HALF * k), round(AUG_CARD_Y[0] * k),
                             cx + round(AUG_CARD_HALF * k), round(AUG_CARD_Y[1] * k)),
                    "name": (cx - round(AUG_NAME_HALF * k), round(AUG_NAME_Y[0] * k),
                             cx + round(AUG_NAME_HALF * k), round(AUG_NAME_Y[1] * k)),
                    "edge": (cx - round(AUG_EDGE_HALF * k), round(AUG_EDGE_Y[0] * k),
                             cx + round(AUG_EDGE_HALF * k), round(AUG_EDGE_Y[1] * k)),
                    "tag": (cx - round(AUG_TAG_HALF * k), round(AUG_TAG_Y[0] * k),
                            cx + round(AUG_TAG_HALF * k), round(AUG_TAG_Y[1] * k))})
    return out


def augment_labels(choices: list[dict], layout: list[dict], lang: str = "zh-CN") -> list[dict]:
    """三张卡片上方写的胜率（坐标是游戏窗口里的像素）。三个里最高的标金色；有组合胜率的另起一行。"""
    def score(c):
        return c["combo"] if c.get("combo") is not None else (c.get("wr") or 0)
    shown = [i for i, c in enumerate(choices) if c]
    best = max(shown, key=lambda i: score(choices[i])) if len(shown) > 1 else None
    labels = []
    for i, (c, place) in enumerate(zip(choices, layout)):
        if not c:                                           # 这张没认出来：不写
            continue
        k, top = place["k"], place["card"][1]
        if c.get("wr") is None:                         # aramkit 没这个海克斯的数据（新的、或者这个版本没开放）
            text = overlay_text(lang, "no_data")
        elif c["global"]:
            text = overlay_text(lang, "aug_global", pct(c["wr"]))
        elif c.get("delta") is not None:
            text = overlay_text(lang, "aug_wr_gain", pct(c["wr"]), f"{c['delta'] * 100:+.1f}%")
        else:
            text = overlay_text(lang, "aug_wr", pct(c["wr"]))
        rows = [(text, "gold" if i == best and c.get("combo") is None else wr_color(c["wr"]))]
        if c.get("combo") is not None:
            rows.append((overlay_text(lang, "combo", pct(c["combo"])), "gold" if i == best else wr_color(c["combo"])))
        for j, (t, color) in enumerate(rows):
            labels.append({"x": place["cx"], "y": top - round((14 + 30 * (len(rows) - j)) * k), "text": t,
                           "color": color, "align": "center", "size": round(20 * k)})
    return labels


def merge_offer(offered: list | None, found: dict[int, int], texts: dict[int, str]) -> list | None:
    """这一圈读到的三张卡片 → 现在的三选一（三个海克斯 ID，认不出的是 None）；面板没开就是 None。
    面板之前没开时要认出至少两张才算打开；开着时只要还认得出一张就算还开着（偶尔读错一张不会让胜率消失）。
    每张：认出来就用新的；那里没字（被记分板挡住、鼠标移上去）就留着之前的；有字但认不出就当不知道。"""
    if not found or not (offered or len(found) >= 2):
        return None
    return [found.get(i, offered[i] if offered and len(texts.get(i, "")) < 2 else None) for i in range(3)]


class Screen:
    """截游戏窗口里的一块、看鼠标左键：只用 ctypes 调 Windows（游戏要开「无边框」或「窗口」模式才截得到）。"""

    def __init__(self):
        import ctypes
        from ctypes import wintypes as w
        self.ct, self.w = ctypes, w
        u, g = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
        self.u, self.g = u, g
        H = w.HANDLE
        for lib, name, res, args in [
                (u, "GetDC", w.HDC, [w.HWND]), (u, "ReleaseDC", ctypes.c_int, [w.HWND, w.HDC]),
                (g, "CreateCompatibleDC", w.HDC, [w.HDC]), (g, "CreateCompatibleBitmap", H, [w.HDC, ctypes.c_int, ctypes.c_int]),
                (g, "SelectObject", H, [w.HDC, H]), (g, "DeleteObject", w.BOOL, [H]), (g, "DeleteDC", w.BOOL, [w.HDC]),
                (g, "BitBlt", w.BOOL, [w.HDC] + [ctypes.c_int] * 4 + [w.HDC, ctypes.c_int, ctypes.c_int, w.DWORD]),
                (g, "GetDIBits", ctypes.c_int, [w.HDC, H, w.UINT, w.UINT, ctypes.c_void_p, ctypes.c_void_p, w.UINT]),
                (u, "FindWindowW", w.HWND, [w.LPCWSTR, w.LPCWSTR]), (u, "GetForegroundWindow", w.HWND, []),
                (u, "GetAncestor", w.HWND, [w.HWND, w.UINT]), (u, "IsIconic", w.BOOL, [w.HWND]),
                (u, "GetWindowRect", w.BOOL, [w.HWND, ctypes.POINTER(w.RECT)]),
                (u, "GetAsyncKeyState", ctypes.c_short, [ctypes.c_int]),
                (u, "GetCursorPos", w.BOOL, [ctypes.POINTER(w.POINT)])]:
            f = getattr(lib, name)
            f.restype, f.argtypes = res, args

    def game_rect(self):
        """游戏窗口在最前面时返回 (左, 上, 宽, 高)。"""
        hwnd = self.u.FindWindowW("RiotWindowClass", "League of Legends (TM) Client")
        if not hwnd or self.u.IsIconic(hwnd) or self.u.GetAncestor(self.u.GetForegroundWindow(), 2) != hwnd:
            return None
        r = self.w.RECT()
        self.u.GetWindowRect(hwnd, r)
        return (r.left, r.top, r.right - r.left, r.bottom - r.top) if r.right > r.left else None

    def client_rect(self):
        """LOL 客户端窗口的 (左, 上, 宽, 高)；没开 / 最小化时 None。"""
        hwnd = self.u.FindWindowW("RCLIENT", "League of Legends")
        if not hwnd or self.u.IsIconic(hwnd):
            return None
        r = self.w.RECT()
        self.u.GetWindowRect(hwnd, r)
        return (r.left, r.top, r.right - r.left, r.bottom - r.top) if r.right > r.left else None

    def grab(self, x: int, y: int, cx: int, cy: int, layered: bool = True) -> bytes:
        """屏幕上一块（屏幕坐标）的 BGRA 像素。layered=False 时不截分层窗口（也就是不截 overlay 自己）。"""
        import struct
        sdc = self.u.GetDC(None)
        mdc = self.g.CreateCompatibleDC(sdc)
        bmp = self.g.CreateCompatibleBitmap(sdc, cx, cy)
        old = self.g.SelectObject(mdc, bmp)
        try:
            self.g.BitBlt(mdc, 0, 0, cx, cy, sdc, x, y, 0x00CC0020 | (0x40000000 if layered else 0))  # SRCCOPY | CAPTUREBLT
            info = self.ct.create_string_buffer(struct.pack("<IiiHHIIiiII", 40, cx, -cy, 1, 32, 0, 0, 0, 0, 0, 0), 52)
            buf = self.ct.create_string_buffer(cx * cy * 4)
            self.g.GetDIBits(mdc, bmp, 0, cy, buf, info, 0)
            return buf.raw
        finally:
            self.g.SelectObject(mdc, old)
            self.g.DeleteObject(bmp)
            self.g.DeleteDC(mdc)
            self.u.ReleaseDC(None, sdc)

    def left_down(self) -> bool:
        return bool(self.u.GetAsyncKeyState(0x01) & 0x8000)

    def cursor(self) -> tuple[int, int]:
        p = self.w.POINT()
        self.u.GetCursorPos(p)
        return p.x, p.y


def ocr_language(locale: str) -> str:
    """客户端语言（zh_CN、en_US、ko_KR…）→ Windows 文字识别的语言标签。"""
    return {"zh_CN": "zh-Hans-CN", "zh_TW": "zh-Hant-TW"}.get(locale, (locale or "en_US").replace("_", "-"))


def augment_watcher(stats: Stats, overlay: Overlay, stop) -> None:
    """Mayhem 游戏里：每 0.6 秒读一次三张卡片上的名字（Windows 文字识别），认出来就在卡片上方写胜率；
    记下面板开着时点了哪张卡片，面板关掉就当拿了那张（游戏接口里查不到已经拿了哪些海克斯）。
    点重随、或者用蓝色按钮收起面板，都不算拿。"""
    screen = ocr = None
    names: dict[int, str] = {}
    ready_for = None                                           # 准备文字识别时用的是哪个客户端（换语言要重启客户端）
    game_id, offered, misses, click, last_ocr, was_down, logged = None, None, 0, None, 0.0, False, None
    unknown: set[str] = set()                                  # 认不出的名字（每个只记一次日志）
    anvil = False                                              # 现在开着的是属性锻造器（不是海克斯三选一）
    while not stop.wait(0.05):
        if GAME["id"] != game_id:                              # 新的一局（或者游戏结束）：从头记
            game_id, offered, click = GAME["id"], None, None
            GAME["picked"] = []
            overlay.set_game_labels([])
        if not (game_id and GAME["mayhem"] and GAME["champ"] and OVERLAY_ON["on"]):
            stop.wait(1)
            continue
        try:
            if ready_for != CLIENT["conn"]:
                ocr = None
            if ocr is None:                                    # 第一次进 Mayhem 时准备：文字识别 + 客户端语言的海克斯名字
                ready_for = CLIENT["conn"]
                screen = Screen()
                lcu = Lcu(*CLIENT["conn"])
                lang = ocr_language(lcu.get("/riotclient/region-locale").get("locale"))
                ocr = WinOcr(lang)
                if not ocr.ok:
                    ocr = WinOcr("en-US")
                    log(f"这台电脑没装「{lang}」的文字识别，三选一胜率用不了（要在 Windows 设置里加这种语言）")
                stats.refresh()
                wanted = set(stats.names.get("zh-CN", {}).get("augments", {}))
                # aramkit 有数据的 + 客户端里所有大乱斗海克斯（ARAM_ 开头）：没数据的也要认得出，不然会被认成名字像的别的
                names = {a["id"]: a.get("nameTRA") for a in lcu.get("/lol-game-data/assets/v1/cherry-augments.json")
                         if a.get("nameTRA") and (str(a["id"]) in wanted
                                                  or str(a.get("augmentNameId", "")).startswith("ARAM_"))}
                if not names:                                  # 数据还没下载好：下一圈再准备
                    ocr = None
                    stop.wait(5)
                    continue
                log(f"三选一识别已就绪（{lang}，{len(names)} 个海克斯）")
            rect = screen.game_rect()
            if not rect:
                continue
            layout = augment_layout(rect[2], rect[3])
            down = screen.left_down()
            if offered and down and not was_down:              # 面板开着时点了一下：记下点在哪张卡片上
                mx, my = screen.cursor()
                hit = [i for i, p in enumerate(layout)
                       if p["card"][0] <= mx - rect[0] <= p["card"][2] and p["card"][1] <= my - rect[1] <= p["card"][3]]
                click = (time.monotonic(), hit[0]) if hit else None
            was_down = down
            if time.monotonic() - last_ocr < AUG_OCR_SECONDS:
                continue
            last_ocr = time.monotonic()
            found, texts = {}, {}
            if all(edge_bright(screen.grab(rect[0] + p["edge"][0], rect[1] + p["edge"][1],
                                           p["edge"][2] - p["edge"][0], p["edge"][3] - p["edge"][1]),
                               p["edge"][2] - p["edge"][0], p["edge"][3] - p["edge"][1]) >= AUG_EDGE_MIN
                   for p in layout):
                for i in range(3):                             # 面板开着：三张都读；认不出的放大 2 倍再读一次
                    x0, y0, x1, y1 = layout[i]["name"]
                    px = screen.grab(rect[0] + x0, rect[1] + y0, x1 - x0, y1 - y0)
                    text = re.sub(r"\s+", "", ocr.read(x1 - x0, y1 - y0, px))
                    aid = identify_augment(text, names)[0]
                    if aid is None:                            # 很短的名字（两个字）常常读不出来，放大以后好些
                        text2 = re.sub(r"\s+", "", ocr.read((x1 - x0) * 2, (y1 - y0) * 2, upscale(px, x1 - x0, y1 - y0, 2)))
                        aid = identify_augment(text2, names)[0]
                        text = text2 if aid is not None or len(text2) > len(text) else text
                    texts[i] = text
                    if aid is not None:
                        found[i] = aid
            if offered or found:                               # 面板开着时有字但认不出：记一次，方便查是哪个海克斯
                for i, text in texts.items():                  # （没开面板时读到的是游戏画面上的等级、名字，不记）
                    if i not in found and len(text) >= 2 and text not in unknown:
                        unknown.add(text)
                        scored = augment_scores(text, names)
                        log(f"三选一没认出：「{text}」"
                            + (f"（最像「{names[scored[0][1]]}」{scored[0][0]:.2f}）" if scored else ""))
            now = merge_offer(offered, found, texts)
            if now is not None:
                misses = 0
                if now != offered:                             # 新出的三选一（或者重随了某张、收起后又打开）
                    if offered is None:                        # 刚打开：看一眼名字下面的小字，是不是属性锻造器
                        anvil = False
                        for i in range(3):
                            x0, y0, x1, y1 = layout[i]["tag"]
                            px = screen.grab(rect[0] + x0, rect[1] + y0, x1 - x0, y1 - y0)
                            if is_anvil(ocr.read((x1 - x0) * 3, (y1 - y0) * 3, upscale(px, x1 - x0, y1 - y0))):
                                anvil = True
                                break
                    offered = now
                    picked, stage = GAME["picked"], len(GAME["picked"]) + 1
                    if anvil:                                  # 属性锻造器：名字碰巧像某个海克斯，别标胜率
                        overlay.set_game_labels([])
                    else:
                        choices = [augment_choice(stats, GAME["champ"], a, picked, stage) if a else None
                                   for a in offered]
                        overlay.set_game_labels(augment_labels(choices, layout, stats.lang))
                    if (now, stage) != logged:                 # 同一组只记一次
                        log(("属性锻造器（不标胜率）：" if anvil else "三选一：")
                            + "、".join(names.get(a, "？") if a else "？" for a in offered)
                            + ("" if anvil else f"（第 {stage} 个）"))
                        logged = (now, stage)
            elif offered:
                misses += 1
                if misses >= AUG_CLOSED_MISSES:                # 面板关了：刚才点过某张卡片就算拿了它
                    if click and time.monotonic() - click[0] < AUG_PICK_SECONDS and offered[click[1]] and not anvil:
                        GAME["picked"] = GAME["picked"] + [offered[click[1]]]
                        log(f"拿了海克斯：{names.get(offered[click[1]])}")
                    offered, click = None, None
                    overlay.set_game_labels([])
        except Exception as e:
            log(f"三选一识别出错：{e!r}")
            stop.wait(5)


# ---------------------------------------------------------------- 一键带出装 / 召唤师技能（2026-12-03）
# 参考 OP.GG 桌面版的「自动出装 / 自动召唤师技能」（只参考功能；数据是我们自己的 aramkit）：
# 选人时英雄一换，就把 aramkit 上这个英雄每种玩法最好的一套出装写成客户端的「装备方案」
# （进游戏后商店的推荐装备里能看到），召唤师技能换成胜率最高的那一对。
# 客户端接口：装备方案 GET/PUT /lol-item-sets/v1/item-sets/{summonerId}/sets（只换我们自己那一套，别人的方案原样留着）；
# 召唤师技能 PATCH /lol-champ-select/v1/session/my-selection。aramkit 没有符文数据，所以不带符文。
LOADOUT = {"items": True, "spells": False}     # 托盘开关：出装默认开（只多一套方案，不碍事），换技能默认关
ITEM_SET_TAG = "小魄罗"                        # 我们写的装备方案标题都以它开头：换英雄时先删掉旧的
FLASH = 4


def load_loadout() -> None:
    saved = load_config().get("loadout")
    if isinstance(saved, dict):
        LOADOUT.update({k: bool(v) for k, v in saved.items() if k in LOADOUT})


def item_set(stats: Stats, champ_id: int, uid: str) -> dict | None:
    """这个英雄的装备方案：每种玩法（暴击 / 战士 / 坦克……）一栏，栏名写玩法和胜率。没有出装数据就不写。"""
    d = stats.detail(champ_id)
    if not d or not d.get("builds"):
        return None
    blocks = [{"type": f"{stats.name('archetypes', b['key'])}  {stats.t('wr', pct(b['wr']))}",
               "hideIfSummonerSpell": "", "showIfSummonerSpell": "",
               "items": [{"id": str(i), "count": 1} for i in b["items"]]}
              for b in d["builds"][:6]]
    return {"title": f"{ITEM_SET_TAG} {stats.champ_name(champ_id)}", "type": "custom", "map": "any", "mode": "any",
            "associatedChampions": [int(champ_id)], "associatedMaps": [12],      # 12 = 嚎哭深渊（大乱斗、Mayhem）
            "blocks": blocks, "preferredItemSlots": [], "sortrank": 0, "priority": True, "startedFrom": "blank",
            "uid": uid}


def merge_item_sets(current: dict, mine: dict | None) -> dict:
    """客户端原来的装备方案去掉我们以前写的，再加上这次的（mine 为 None 就只删）。"""
    sets = [s for s in current.get("itemSets") or [] if not str(s.get("title", "")).startswith(ITEM_SET_TAG)]
    if mine:
        sets.append(mine)
    return {**current, "itemSets": sets, "timestamp": int(time.time() * 1000)}


def spell_pair(best: list[int], now: tuple[int, int]) -> dict | None:
    """要换成的召唤师技能 {"spell1Id", "spell2Id"}；闪现留在原来那个键（D 或 F）。已经是这两个就返回 None。"""
    if len(best) != 2 or set(best) == set(now):
        return None
    a, b = best
    if FLASH in best and FLASH in now:
        other = b if a == FLASH else a
        a, b = (FLASH, other) if now[0] == FLASH else (other, FLASH)
    elif FLASH in best:                          # 原来没带闪现：闪现放 F（大多数人的习惯）
        other = b if a == FLASH else a
        a, b = other, FLASH
    return {"spell1Id": a, "spell2Id": b}


def apply_loadout(lcu: Lcu, stats: Stats, session: dict, champ_id: int) -> list[str]:
    """按开关给这个英雄带上出装方案 / 召唤师技能。返回做了哪些事（写日志用）。"""
    done = []
    if LOADOUT["items"]:
        me = lcu.get("/lol-summoner/v1/current-summoner")
        path = f"/lol-item-sets/v1/item-sets/{me['summonerId']}/sets"
        current = lcu.get(path) or {}
        uid = next((s.get("uid") for s in current.get("itemSets") or []
                    if str(s.get("title", "")).startswith(ITEM_SET_TAG) and s.get("uid")), None)
        import uuid
        mine = item_set(stats, champ_id, uid or str(uuid.uuid4()))
        if mine:
            lcu.send("PUT", path, merge_item_sets(current, mine))
            done.append(f"装备方案（{len(mine['blocks'])} 套）")
    if LOADOUT["spells"]:
        d = stats.detail(champ_id) or {}
        cell = session.get("localPlayerCellId")
        p = next((p for p in session.get("myTeam") or [] if p.get("cellId") == cell), {})
        change = spell_pair(d.get("spells") or [], (p.get("spell1Id") or 0, p.get("spell2Id") or 0))
        if change:
            lcu.send("PATCH", "/lol-champ-select/v1/session/my-selection", change)
            done.append("召唤师技能 " + " + ".join(stats.name("summoner-spells", change[k])
                                                for k in ("spell1Id", "spell2Id")))
    return done


def loadout_watcher(stats: Stats, stop) -> None:
    """选人时英雄一换（roll、换替补席）就带一次；同一个英雄只带一次，所以自己手动改了技能不会被改回去。"""
    last_champ, last_err = 0, ""
    while not stop.wait(1.5):
        conn = CLIENT.get("conn")
        if not conn or not (LOADOUT["items"] or LOADOUT["spells"]):
            last_champ = 0
            continue
        try:
            lcu = Lcu(*conn)
            if lcu.get("/lol-gameflow/v1/gameflow-phase") != "ChampSelect":
                last_champ = 0
                continue
            session = lcu.get("/lol-champ-select/v1/session")
            champ = my_champion(session)
            if not champ or champ == last_champ or not session.get("benchEnabled"):   # 只管大乱斗 / Mayhem
                continue
            stats.refresh()
            if not stats.ready():
                continue
            done = apply_loadout(lcu, stats, session, champ)
            last_champ = champ
            if done:
                log(f"给 {stats.champ_name(champ)} 带上了：{'、'.join(done)}")
        except Exception as e:
            if repr(e) != last_err:
                log(f"一键带出装出错：{e!r}")
            last_err = repr(e)


# ---------------------------------------------------------------- 装备价值对比（2026-12-04）
# 参考 OP.GG 桌面版游戏里的金币对比：游戏的 2999 接口（liveclientdata/playerlist）只给每个人身上的装备，
# 不给别人的金币，所以和 OP.GG 一样按「身上装备的总价」比（写在右上角积分板下面）（Tab 记分板上本来就看得到这些装备，只是帮你加起来）。
# 装备总价用客户端的 items.json（priceTotal）；2999 接口里每件装备的 price 只是合成这一步的钱，不是总价。
GOLD = {"mode": "always", "pos": None}  # mode 托盘三选一：always 一直显示 / tab 按住 Tab 时显示 / off 不显示（存 config 的 gold）
                                        # pos 自己拖过的位置（config 的 gold_pos），None 是默认：右上角积分板下面
GOLD_MODES = ("always", "tab", "off")
GOLD_SECONDS = 2
GOLD_TEXT = {
    "zh-CN": {"label": "装备  ", "us": "我方 {}", "them": "{} 敌方", "ahead": "   领先 {}", "behind": "   落后 {}",
              "even": "   持平"},
    "en-US": {"label": "Items  ", "us": "Ally {}", "them": "{} Enemy", "ahead": "   +{}", "behind": "   -{}",
              "even": "   even"},
}


def gold_k(gold: float) -> str:
    """12345 → 12.3k（不到 1000 就写整数）。"""
    return f"{gold / 1000:.1f}k" if gold >= 1000 else str(round(gold))


def item_prices(items: list[dict]) -> dict[int, int]:
    """客户端 items.json → {装备 ID: 总价}。"""
    return {int(i["id"]): int(i.get("priceTotal") or 0) for i in items or [] if i.get("id") is not None}


def team_gold(players: list[dict], me: str, prices: dict[int, int]) -> tuple[int, int] | None:
    """10 个人身上的装备 → (我方总价, 敌方总价)。me 是自己的 Riot ID（activeplayername）；在列表里找不到自己
    （观战、接口还没准备好）就是 None。items.json 里没有的装备（新装备）用接口给的 price。"""
    def rid(p):
        return f"{p.get('riotIdGameName', '')}#{p.get('riotIdTagLine', '')}".lower()
    me = (me or "").lower()
    team = next((p.get("team") for p in players or []
                 if me and (rid(p) == me or (p.get("riotId") or "").lower() == me
                            or (p.get("summonerName") or "").lower() == me)), None)
    if team is None:
        return None
    sums = {True: 0, False: 0}
    for p in players:
        for it in p.get("items") or []:
            price = prices.get(int(it.get("itemID") or 0)) or int(it.get("price") or 0)
            sums[p.get("team") == team] += price * max(int(it.get("count") or 1), 1)
    return sums[True], sums[False]


def gold_labels(ours: int, theirs: int, width: int, height: int, lang: str = "zh-CN") -> list[dict]:
    """右上角积分板下面的一行：装备  我方 24.3k : 21.8k 敌方   领先 2.5k（坐标是游戏窗口里的像素）。
    2026-12-05 按 1920×1080 游戏截图量的：积分板（击杀 / KDA / 补刀 / 时间）在最上面 0–30，
    下面一行 FPS 和延迟到 52 左右，所以从 60 开始写、右边和积分板对齐（留 10 像素），跟着窗口高度缩放。"""
    t = GOLD_TEXT.get(lang, GOLD_TEXT["zh-CN"])
    diff = ours - theirs
    if abs(diff) < 100:
        tail = (t["even"], "dim")
    else:
        tail = (t["ahead" if diff > 0 else "behind"].format(gold_k(abs(diff))), "good" if diff > 0 else "bad")
    segs = [(t["label"], "dim"), (t["us"].format(gold_k(ours)), "text"), ("  :  ", "dim"),
            (t["them"].format(gold_k(theirs)), "text"), tail]
    return [{**gold_place(GOLD["pos"], width, height), "segs": segs, "text": "".join(s[0] for s in segs),
             "color": "text", "size": round(17 * height / 1080)}]


def gold_place(pos: dict | None, width: int, height: int) -> dict:
    """装备对比摆在哪（游戏窗口里的像素）：{"x", "y", "align"}。pos 是自己拖过的位置（按窗口的比例），
    没拖过就是右上角积分板下面。积分板在游戏里能挪，挪了以后按住 Tab 用鼠标把这一行拖过去就行。"""
    if pos:
        return {"x": round(pos["x"] * width), "y": round(pos["y"] * height), "align": pos["align"]}
    k = height / 1080
    return {"x": width - round(10 * k), "y": round(60 * k), "align": "right"}


def gold_anchor(left: int, top: int, box_width: int, width: int, height: int) -> dict:
    """拖完以后记的位置：按这一行在屏幕左 / 中 / 右三分之一，分别记左边 / 中间 / 右边（数字变长时往合适的方向长），
    都按游戏窗口的比例记，换分辨率也跟着走。"""
    center = left + box_width / 2
    if center < width / 3:
        align, x = "left", left
    elif center > width * 2 / 3:
        align, x = "right", left + box_width
    else:
        align, x = "center", center
    return {"align": align, "x": round(x / width, 4), "y": round(top / height, 4)}


def load_gold() -> None:
    saved = load_config().get("gold", "always")
    GOLD["mode"] = saved if saved in GOLD_MODES else "always"
    pos = load_config().get("gold_pos")
    GOLD["pos"] = pos if isinstance(pos, dict) and pos.get("align") in ("left", "center", "right") else None


def gold_watcher(stats: Stats, overlay: Overlay, stop) -> None:
    """游戏里每 2 秒读一次 10 个人的装备，算双方装备总价，写在游戏窗口顶部。只读游戏自己开的本机接口。"""
    prices: dict[int, int] = {}
    prices_for, game_id, last_err, screen = None, None, "", None
    while not stop.wait(GOLD_SECONDS):
        if GAME["id"] != game_id:
            game_id = GAME["id"]
            overlay.set_gold_labels([])
        if not (game_id and GOLD["mode"] != "off" and OVERLAY_ON["on"] and CLIENT.get("conn")):
            overlay.set_gold_labels([])
            continue
        try:
            if prices_for != CLIENT["conn"] or not prices:     # 客户端换了（可能换了版本）：重新拿装备价格
                prices = item_prices(Lcu(*CLIENT["conn"]).get("/lol-game-data/assets/v1/items.json"))
                prices_for = CLIENT["conn"]
            players, me = live_get("playerlist", 3), live_get("activeplayername", 3)
            sums = team_gold(players, me, prices)
            screen = screen or Screen()
            rect = screen.game_rect()
            if not sums:
                overlay.set_gold_labels([])
            elif rect:                                          # 游戏不在最前面时 overlay 本来就藏着：留着上次的
                overlay.set_gold_labels(gold_labels(*sums, rect[2], rect[3], stats.lang))
            last_err = ""
        except Exception as e:                                  # 游戏还在加载时接口连不上：正常，等下一次
            if repr(e) != last_err and not isinstance(e, (urllib.error.URLError, ConnectionError, TimeoutError)):
                log(f"装备价值对比出错：{e!r}")
            last_err = repr(e)
            overlay.set_gold_labels([])


def start_overlay(stop) -> Overlay | None:
    if sys.platform != "win32":
        return None
    import threading
    OVERLAY_ON["on"] = load_config().get("overlay", True)
    load_hotkeys()
    load_loadout()
    load_gold()
    overlay, stats = Overlay(), Stats()
    overlay.start()
    threading.Thread(target=overlay_feeder, args=(stats, overlay, stop), daemon=True).start()
    threading.Thread(target=augment_watcher, args=(stats, overlay, stop), daemon=True).start()
    threading.Thread(target=loadout_watcher, args=(stats, stop), daemon=True).start()
    threading.Thread(target=gold_watcher, args=(stats, overlay, stop), daemon=True).start()
    return overlay


def overlay_demo(seconds: int = 20) -> None:
    """不进选人也能看效果：假的 roll 池和队伍，用真实数据画在客户端上（没开客户端就画在屏幕左上角）。"""
    import threading
    stats = Stats()
    stats.refresh(force=True)
    session = {"benchEnabled": True, "localPlayerCellId": 0,
               "benchChampions": [{"championId": c} for c in (157, 4, 92, 103, 22, 17, 51, 99, 412, 0)],
               "myTeam": [{"cellId": i, "championId": c} for i, c in enumerate((157, 266, 25, 86, 222))]}
    ov = Overlay(demo=True)
    ov.update("select", select_labels(session, stats), champion_card(stats, 157))
    ov.card_on = True
    threading.Thread(target=ov.run, daemon=True).start()
    time.sleep(seconds / 2)
    ov.update("game", [], champion_card(stats, 157))        # 后一半：游戏里（顶部的装备价值对比 + 数据卡）
    ov.set_gold_labels(gold_labels(24310, 21780, 1280, 720, stats.lang))
    time.sleep(seconds / 2)


# ---------------------------------------------------------------- 设置窗口（右键托盘「设置」，2026-12-05）
# 便携版只有标准库（没有 tkinter），所以设置页面是网页：助手在 127.0.0.1 上开一个小网页服务，用系统自带的
# Edge 以「应用」模式（--app）打开，是一个独立窗口，没有标签页和地址栏；找不到 Edge 就用默认浏览器。
# 安全：只听 127.0.0.1；地址里带每次启动随机生成的口令；还要核对 Host 头（挡 DNS 重绑定）；改设置的请求
# 必须是 JSON（别的网页用表单提交不过来），有 Origin 头的话也必须是自己。
SETTINGS_TITLE = "对战助手 设置"
# 一键绑定 Discord（OAuth2，小魄罗那边见 aram/discord_oauth.py）：Discord 授权后跳回这个地址，必须和开发者后台
# 登记的完全一样，所以设置服务先试这个固定端口；被占了就换随机端口，只能用绑定码
OAUTH_PORT = 53134
OAUTH_REDIRECT = f"http://127.0.0.1:{OAUTH_PORT}/discord"


def oauth_url(client_id: str, state: str) -> str:
    return "https://discord.com/oauth2/authorize?" + urllib.parse.urlencode({
        "client_id": client_id, "response_type": "code", "redirect_uri": OAUTH_REDIRECT,
        "scope": "identify", "state": state, "prompt": "none"})


def oauth_page(title: str, text: str, ok: bool = True) -> str:
    """Discord 授权完跳回来时浏览器里显示的页面。"""
    import html
    color = "#0f7b0f" if ok else "#c42b1c"
    return ("<!DOCTYPE html><html lang=zh-CN><head><meta charset=utf-8><title>对战助手</title>"
            "<style>body{margin:0;height:100vh;display:grid;place-items:center;background:#f3f3f3;"
            "font:15px 'Segoe UI','Microsoft YaHei UI',sans-serif;color:#1a1a1a}"
            "div{background:#fff;border:1px solid #e5e5e5;border-radius:8px;padding:28px 36px;max-width:460px}"
            f"h1{{font-size:20px;margin:0 0 10px;color:{color}}}p{{margin:0;line-height:1.7;white-space:pre-wrap}}"
            "@media (prefers-color-scheme:dark){body{background:#202020;color:#fff}div{background:#2b2b2b;border-color:#1d1d1d}"
            f"h1{{color:{'#6ccb5f' if ok else '#ff99a4'}}}}}"
            f"</style></head><body><div><h1>{html.escape(title)}</h1><p>{html.escape(text)}</p></div></body></html>")
GOLD_MODE_NAMES = {"always": "一直显示", "tab": "按住 Tab 时显示", "off": "不显示"}


def settings_state() -> dict:
    """设置页面要显示的全部内容（每次打开 / 回到窗口时重新读）。"""
    try:
        autostart = autostart_enabled()
    except Exception:
        autostart = False
    try:
        locale = league_locale_now()
    except Exception:
        locale = None
    m = UPDATE["manifest"]
    return {
        "version": HELPER_VERSION, "status": STATUS["text"],
        "bound": bool(load_config().get("bound_signed")),
        "oauth": bool(SENDER["bot_id"]),     # 申请过绑定码（没有的话设置页先打开 Discord 那一页）
        "installed": bool(FROZEN or PORTABLE), "portable": bool(PORTABLE),
        "autostart": autostart, "auto_update": AUTO_UPDATE["on"],
        "locale": "zh" if locale == "zh_CN" else ("en" if locale else None),
        "overlay": OVERLAY_ON["on"],
        "hotkeys": {k: hotkey_name(v) for k, v in HOTKEYS.items()},
        "gold": GOLD["mode"], "gold_moved": GOLD["pos"] is not None,
        "loadout_items": LOADOUT["items"], "loadout_spells": LOADOUT["spells"],
        "send_modes": [{"key": k, "name": n, "on": k in SEND_MODES} for k, n, _q in SEND_MODE_TABLE],
        "new_version": m["version"] if m else None,
        "new_notes": (m.get("notes") or "") if m else "",
    }


def apply_setting(key: str, value) -> str | None:
    """设置页面改了一个开关 / 选项：马上生效并存起来。不认识的或值不对就返回原因。"""
    if key in ("auto_update", "overlay", "loadout_items", "loadout_spells", "autostart") or key.startswith("send:"):
        if not isinstance(value, bool):
            return "值不对"
    if key == "auto_update":
        AUTO_UPDATE["on"] = value
        save_config_value("auto_update", value)
        log(f"自动更新：{'开' if value else '关'}")
    elif key == "overlay":
        set_overlay_on(value)
    elif key in ("loadout_items", "loadout_spells"):
        LOADOUT[key.split("_")[1]] = value
        save_config_value("loadout", LOADOUT)
        log(f"一键带出装设置：{LOADOUT}")
    elif key == "gold":
        if value not in GOLD_MODES:
            return "值不对"
        GOLD["mode"] = value
        save_config_value("gold", value)
        log(f"装备价值对比：{value}")
    elif key == "autostart":
        if not (FROZEN or PORTABLE):
            return "直接用 Python 运行源码时不能开机自启"
        set_autostart(value)
        log(f"开机自动启动：{'开' if value else '关'}")
    elif key.startswith("send:") and key[5:] in MODE_NAMES:
        (SEND_MODES.add if value else SEND_MODES.discard)(key[5:])
        save_send_modes()
        log(f"发送设置：{'、'.join(MODE_NAMES[m] for m in sorted(SEND_MODES)) or '（全部关闭）'}")
    else:
        return "不认识的设置"
    return None


def centered(win: tuple, area: tuple) -> tuple:
    """窗口 (左, 上, 右, 下) 挪到区域 (左, 上, 右, 下) 正中间后的 (左, 上, 宽, 高)；比区域大就缩到区域里。"""
    w = min(win[2] - win[0], area[2] - area[0])
    h = min(win[3] - win[1], area[3] - area[1])
    return area[0] + (area[2] - area[0] - w) // 2, area[1] + (area[3] - area[1] - h) // 2, w, h


# 设置窗口用单独的 Edge 配置文件夹：用户自己的 Edge 开着时，新窗口会交给那个进程，
# 它不理 --window-position（先出现在上次的位置再挪会闪一下）；单独的文件夹是单独的进程，位置参数才管用。
# 这个文件夹里只放设置窗口自己的东西：不登录账号、不同步、不装扩展（见 settings_window_args）
EDGE_PROFILE = Path(os.environ.get("LOCALAPPDATA") or HERE) / "ARAM对战助手" / "settings-window"
SETTINGS_SIZE = (920, 700)


def primary_center(size: tuple) -> tuple:
    """1 号屏幕（主屏幕，不含任务栏）正中间放 size 大小窗口的左上角。按 Edge 用的缩放后坐标算。"""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    old = None
    try:
        u.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
        old = u.SetThreadDpiAwarenessContext(ctypes.c_void_p(-1))   # 这个线程不感知 DPI：拿到的是缩放后的坐标
    except Exception:
        pass
    try:
        r = wintypes.RECT()
        if not u.SystemParametersInfoW(0x30, 0, ctypes.byref(r), 0):   # SPI_GETWORKAREA（主屏幕）
            return 0, 0
        x, y, _, _ = centered((0, 0, *size), (r.left, r.top, r.right, r.bottom))
        return x, y
    finally:
        if old:
            u.SetThreadDpiAwarenessContext(ctypes.c_void_p(old))


def settings_window_args(edge: str, url: str) -> list:
    x, y = primary_center(SETTINGS_SIZE)
    return [edge, f"--app={url}", f"--window-size={SETTINGS_SIZE[0]},{SETTINGS_SIZE[1]}",
            f"--window-position={x},{y}", f"--user-data-dir={EDGE_PROFILE}",
            "--no-first-run", "--no-default-browser-check",
            # 新配置文件夹会自动用 Windows 登录的微软账号登录 Edge、同步扩展（会弹同步提示、开扩展的欢迎页）：全关掉
            "--disable-sync", "--disable-extensions", "--disable-background-mode",
            "--disable-features=msImplicitSignin,msEdgeOnRampFRE"]


def find_edge() -> str | None:
    for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"), os.environ.get("LOCALAPPDATA")):
        if base:
            p = Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"
            if p.exists():
                return str(p)
    return None


WAIT_SECONDS = 25      # 设置页挂着的 api/wait 请求多久回一次（没事就回 bye: null，页面再挂上）


class SettingsServer:
    """设置页面的网页服务。state() 给页面数据；apply(key, value) 改设置；actions[name]() 是按钮
    （返回 dict 给页面显示，可以慢：每个请求单独一个线程）。"""

    def __init__(self, state, apply, actions: dict, callbacks: dict | None = None, port: int = 0):
        import secrets
        import threading
        self.state, self.apply, self.actions = state, apply, actions
        self.bye = None                     # 助手要退出（"quit"）或重启（"restart"）了：页面在 api/wait 上等着这个
        self._bye = threading.Event()
        self.callbacks = callbacks or {}    # 不带口令的地址（Discord 授权回调）：路径 → fn(查询参数) → 页面 HTML
        self.port = port                    # 先试这个端口，被占了就随机
        self.token = secrets.token_urlsafe(18)
        self.httpd = None
        self._opened = 0.0                  # 上次启动 Edge 的时间：窗口还没出来时又点了一下，别开两个

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}/{self.token}/"

    def start(self) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):          # 不往 stderr 写（pythonw 没有 stderr）
                pass

            def _send(self, code: int, body: bytes, ctype: str) -> None:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Security-Policy",
                                 "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                                 "img-src 'self'; connect-src 'self'; frame-ancestors 'none'")
                self.end_headers()
                self.wfile.write(body)

            def _json(self, obj, code: int = 200) -> None:
                self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

            def _route(self) -> str | None:
                """核对 Host 和口令，返回口令后面的路径；不对就回 403 / 404，返回 None。"""
                if self.headers.get("Host") != f"127.0.0.1:{server.httpd.server_port}":
                    self._send(403, b"forbidden", "text/plain")
                    return None
                prefix = f"/{server.token}/"
                if self.command == "GET" and self.path.split("?")[0] in server.callbacks:
                    return self.path
                if not self.path.startswith(prefix):
                    self._send(404, b"not found", "text/plain")
                    return None
                return self.path[len(prefix):].split("?")[0]

            def do_GET(self):
                route = self._route()
                if route is None:
                    return
                if route.startswith("/"):                               # Discord 授权回调
                    path, _, query = route.partition("?")
                    q = {k: v[0] for k, v in urllib.parse.parse_qs(query).items()}
                    try:
                        page = server.callbacks[path](q)
                    except Exception as e:
                        log(f"设置页面出错（{path}）：{e!r}")
                        page = oauth_page("出错了", str(e) or repr(e), ok=False)
                    self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
                elif route == "":
                    self._send(200, SETTINGS_HTML.encode("utf-8"), "text/html; charset=utf-8")
                elif route == "icon.png":
                    self._send(200, ico_entry(ICON_ICO, 256), "image/png")     # 页面上显示 56 像素，高分屏也清楚
                elif route == "api/state":
                    self._json(server.state())
                elif route == "api/wait":                               # 页面一直挂着这个请求，助手退出时马上知道
                    server._bye.wait(WAIT_SECONDS)
                    self._json({"bye": server.bye})
                else:
                    self._send(404, b"not found", "text/plain")

            def do_POST(self):
                route = self._route()
                if route is None:
                    return
                origin = self.headers.get("Origin")
                if (self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json"
                        or (origin and origin != f"http://127.0.0.1:{server.httpd.server_port}")):
                    self._send(403, b"forbidden", "text/plain")
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    body = json.loads(self.rfile.read(min(length, 65536)) or b"{}")
                    if not isinstance(body, dict):
                        raise ValueError
                except ValueError:
                    self._json({"error": "请求不对"}, 400)
                    return
                try:
                    if route == "api/set":
                        problem = server.apply(str(body.get("key")), body.get("value"))
                        self._json({"error": problem} if problem else {"ok": True})
                    elif route == "api/action" and body.get("name") in server.actions:
                        self._json(server.actions[body["name"]]() or {"ok": True})
                    else:
                        self._send(404, b"not found", "text/plain")
                except Exception as e:
                    log(f"设置页面出错（{route} {body.get('key') or body.get('name')}）：{e!r}")
                    self._json({"error": str(e) or repr(e)})

        class Server(ThreadingHTTPServer):
            allow_reuse_address = False     # Windows 上开了它，别的程序占着的端口也能再绑一次（回调会跑错地方）
            allow_reuse_port = False

        try:
            self.httpd = Server(("127.0.0.1", self.port), Handler)
        except OSError:                                                  # 固定端口被占了
            self.httpd = Server(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def open(self) -> None:
        """打开设置窗口（新开的直接出现在 1 号屏幕中央）；已经开着就把它提到前面。"""
        import ctypes
        try:
            u = ctypes.windll.user32
            hwnd = u.FindWindowW("Chrome_WidgetWin_1", SETTINGS_TITLE)
            if hwnd:
                u.ShowWindow(hwnd, 9)                                   # SW_RESTORE
                u.SetForegroundWindow(hwnd)
                return
        except Exception:
            pass
        if time.time() - self._opened < 5:
            return
        self._opened = time.time()
        edge = find_edge()
        if edge:
            subprocess.Popen(settings_window_args(edge, self.url), close_fds=True)
        else:
            os.startfile(self.url)

    def close(self, reason: str, linger: float = 0.4) -> None:
        """告诉开着的设置页：助手要退出（页面自己关掉）或重启（页面提示重新打开）。等一下让回复发出去。"""
        self.bye = reason
        self._bye.set()
        time.sleep(linger)

    def stop(self) -> None:
        if self.httpd:
            self.httpd.shutdown()


SETTINGS_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>对战助手 设置</title>
<link rel="icon" href="icon.png">
<style>
:root{--bg:#f3f3f3;--card:#fff;--line:#e5e5e5;--text:#1a1a1a;--dim:#5f5f5f;--accent:#0067c0;--hover:#eaeaea;--btn:#fbfbfb;--good:#0f7b0f;--bad:#c42b1c}
@media (prefers-color-scheme:dark){:root{--bg:#202020;--card:#2b2b2b;--line:#1d1d1d;--text:#fff;--dim:#c5c5c5;--accent:#4cc2ff;--hover:#2d2d2d;--btn:#373737;--good:#6ccb5f;--bad:#ff99a4}}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;font:14px "Segoe UI","Microsoft YaHei UI",sans-serif;background:var(--bg);color:var(--text);display:flex;user-select:none}
nav{width:210px;padding:18px 8px;flex:none;display:flex;flex-direction:column}
.me{display:flex;align-items:center;gap:10px;padding:4px 10px 6px}
.me img{width:56px;height:56px;flex:none}
.me small{display:block;color:var(--dim);font-size:12px}
.status{color:var(--dim);font-size:12px;padding:0 12px 14px;line-height:1.4;user-select:text}
nav a{display:flex;gap:12px;align-items:center;padding:8px 12px;border-radius:6px;color:var(--text);text-decoration:none;position:relative;margin:2px 0;cursor:default}
nav a:hover{background:var(--hover)}
nav a.on{background:var(--hover)}
nav a.on::before{content:"";position:absolute;left:0;top:9px;bottom:9px;width:3px;border-radius:2px;background:var(--accent)}
nav .spacer{flex:1}
nav .credit{color:var(--dim);font-size:11px;padding:0 12px}
main{flex:1;overflow:auto;padding:22px 28px 28px 10px}
section{display:none;max-width:760px}section.on{display:block}
h1{font-size:26px;font-weight:600;margin:0 0 16px}
h2{font-size:14px;font-weight:600;margin:22px 0 8px}
.card{background:var(--card);border:1px solid var(--line);border-radius:7px;margin-bottom:3px;padding:12px 16px;display:flex;align-items:center;gap:14px;min-height:64px}
.card .t{flex:1}.card .t small{display:block;color:var(--dim);font-size:12px;margin-top:2px}
.ico{width:22px;text-align:center;font-size:16px;flex:none}
label.sw{display:flex;align-items:center;gap:10px;color:var(--dim);font-size:13px;cursor:default}
label.sw input{appearance:none;width:40px;height:20px;border-radius:10px;border:1px solid var(--dim);position:relative;margin:0;flex:none;transition:background .1s}
label.sw input::after{content:"";position:absolute;width:12px;height:12px;border-radius:50%;background:var(--dim);top:3px;left:4px;transition:left .1s}
label.sw input:checked{background:var(--accent);border-color:var(--accent)}
label.sw input:checked::after{background:var(--card);left:23px}
select{font:inherit;color:var(--text);padding:5px 8px;border:1px solid var(--line);border-radius:5px;background:var(--btn);min-width:160px}
.key{font-family:Consolas,monospace;font-size:13px;padding:5px 10px;border:1px solid var(--line);border-radius:5px;background:var(--bg)}
button{font:inherit;color:var(--text);padding:5px 16px;border:1px solid var(--line);border-radius:5px;background:var(--btn);cursor:default;white-space:nowrap}
button:hover{filter:brightness(.96)}button:disabled{opacity:.5}
button.primary{background:var(--accent);color:#fff;border-color:var(--accent)}
@media (prefers-color-scheme:dark){button.primary{color:#000}}
.msg{font-size:12px;margin:4px 2px 0;min-height:0;white-space:pre-wrap;user-select:text}
.msg.good{color:var(--good)}.msg.bad{color:var(--bad)}.msg.info{color:var(--dim)}
pre.box{background:var(--card);border:1px solid var(--line);border-radius:7px;padding:14px 16px;white-space:pre-wrap;font:13px/1.6 "Segoe UI","Microsoft YaHei UI",sans-serif;user-select:text;margin:8px 0 0}
.note{color:var(--dim);font-size:12px;margin:8px 2px}
#offline{display:none;position:fixed;inset:0;background:var(--bg);z-index:9;align-items:center;justify-content:center;flex-direction:column;gap:8px;font-size:15px}
#offline small{color:var(--dim)}
#snow{position:fixed;inset:0;width:100%;height:100%;pointer-events:none;z-index:8}
</style></head><body>
<canvas id="snow"></canvas>
<nav>
  <div class="me"><img src="icon.png" alt=""><div>对战助手<small id="ver"></small></div></div>
  <div class="status" id="status"></div>
  <a data-p="overlay" class="on">🎮<span>游戏内显示</span></a>
  <a data-p="pick">🛡️<span>选人</span></a>
  <a data-p="discord">💬<span>Discord</span></a>
  <a data-p="general">⚙️<span>常规</span></a>
  <a data-p="update">⬆️<span>更新</span></a>
  <div class="spacer"></div>
  <div class="credit">英雄和海克斯数据来自 aramkit.cn</div>
</nav>
<main>
<section id="p-overlay" class="on">
  <h1>游戏内显示</h1>
  <div class="card"><div class="ico">👁</div><div class="t">显示 overlay<small>选人胜率、海克斯三选一、英雄数据卡、装备价值对比</small></div>
    <label class="sw"><span></span><input type="checkbox" data-k="overlay"></label></div>
  <h2>快捷键</h2>
  <div class="card"><div class="ico">⌨</div><div class="t">显示 / 隐藏全部 overlay<small>直播、截图时用</small></div>
    <span class="key" id="hk-all"></span><button data-hk="all">更改</button></div>
  <div class="msg" id="msg-hk-all"></div>
  <div class="card"><div class="ico">📋</div><div class="t">英雄数据卡<small>选人和游戏里显示 / 收起：出装、召唤师技能、加点、海克斯和组合</small></div>
    <span class="key" id="hk-card"></span><button data-hk="card">更改</button></div>
  <div class="msg" id="msg-hk-card"></div>
  <h2>双方装备价值对比</h2>
  <div class="card"><div class="ico">💰</div><div class="t">什么时候显示<small>游戏里右上角积分板下面，写双方身上装备的总价和差多少</small></div>
    <select data-k="gold"><option value="always">一直显示</option><option value="tab">按住 Tab 时显示</option><option value="off">不显示</option></select></div>
  <div class="card"><div class="ico">✥</div><div class="t">位置<small>游戏里按住 Tab，可以直接用鼠标把它拖到别处（会记住）</small></div>
    <button data-act="reset_gold_pos" id="gold-reset">恢复默认</button></div>
  <div class="msg" id="msg-reset_gold_pos"></div>
</section>

<section id="p-pick">
  <h1>选人</h1>
  <div class="card"><div class="ico">🛒</div><div class="t">自动写出装方案<small>大乱斗 / Mayhem 选好英雄就写进客户端，进游戏后商店推荐里能看到（标题以「小魄罗」开头）</small></div>
    <label class="sw"><span></span><input type="checkbox" data-k="loadout_items"></label></div>
  <div class="card"><div class="ico">✨</div><div class="t">自动换成胜率最高的召唤师技能<small>闪现留在原来的键</small></div>
    <label class="sw"><span></span><input type="checkbox" data-k="loadout_spells"></label></div>
</section>

<section id="p-discord">
  <h1>Discord</h1>
  <div class="card" id="oauth-card"><div class="ico">🔗</div><div class="t">一键绑定 Discord<small>绑定客户端现在登录的号。会在浏览器里打开 Discord 官方授权页，点「授权」就绑好了，小魄罗会私信你结果。浏览器没登录 Discord 的话先登录一次（可以用手机扫码）</small></div>
    <button class="primary" data-act="oauth_bind">用 Discord 一键绑定</button></div>
  <div class="msg" id="msg-oauth_bind"></div>
  <div class="card"><div class="ico">#</div><div class="t">用绑定码<small>一键绑定用不了时：拿一个绑定码（自动复制），10 分钟内在 Discord 输入框里粘贴发送</small></div>
    <button data-act="bind">获取绑定码</button></div>
  <div class="msg" id="msg-bind"></div>
  <h2>发送给小魄罗的对局</h2>
  <div class="note">这里一般全开；关掉的模式连数据都不发。播不播报、公不公开，在 Discord 里用 /播报设置 选。</div>
  <div id="modes"></div>
</section>

<section id="p-general">
  <h1>常规</h1>
  <div class="card" data-installed><div class="ico">🚀</div><div class="t">开机自动启动</div>
    <label class="sw"><span></span><input type="checkbox" data-k="autostart"></label></div>
  <div class="card"><div class="ico">🌐</div><div class="t">英雄联盟语言<small>要先完全退出 Riot 客户端和英雄联盟；切成中文后重新打开客户端，按提示下载语言包</small></div>
    <select id="locale"><option value="" disabled>（读不到）</option><option value="zh">简体中文</option><option value="en">英文（默认）</option></select></div>
  <div class="msg" id="msg-locale"></div>
  <div class="card"><div class="ico">📄</div><div class="t">日志<small>出问题时打开看看，或者发给群主</small></div>
    <button data-act="open_log">打开日志</button></div>
  <div class="card" data-portable><div class="ico">🖥</div><div class="t">桌面快捷方式<small>在桌面建一个「对战助手」快捷方式（「斗」字图标）</small></div>
    <button data-act="shortcut">创建</button></div>
  <div class="msg" id="msg-shortcut"></div>
</section>

<section id="p-update">
  <h1>更新</h1>
  <div class="card"><div class="ico">ℹ</div><div class="t">当前版本 <span id="ver2"></span><small id="newver"></small></div>
    <button id="btn-update" class="primary" data-act="update" style="display:none">立即更新</button>
    <button data-act="check_update">检查更新</button></div>
  <div class="msg" id="msg-check_update"></div><div class="msg" id="msg-update"></div>
  <div class="card" data-installed><div class="ico">🔄</div><div class="t">自动更新<small>有新版本时，等不在选人、游戏里，自己装好并重启</small></div>
    <label class="sw"><span></span><input type="checkbox" data-k="auto_update"></label></div>
  <h2>更新公告</h2>
  <div class="card"><div class="ico">📰</div><div class="t">小魄罗和对战助手最近更新了什么</div>
    <button data-act="news">查看</button></div>
  <div class="msg" id="msg-news"></div>
  <pre class="box" id="news" style="display:none"></pre>
</section>
</main>
<div id="offline">对战助手已经退出或重启了<small>请从右下角托盘图标重新打开设置</small></div>
<script>
const $ = s => document.querySelector(s), $$ = s => document.querySelectorAll(s);
let S = null;
async function api(path, body){
  try{
    const r = body === undefined ? await fetch("api/" + path)
      : await fetch("api/" + path, {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
    if(!r.ok) throw new Error(r.status);
    return await r.json();
  }catch(e){ $("#offline").style.display = "flex"; throw e; }
}
function say(id, text, kind){ const m = $("#msg-" + id); if(m){ m.textContent = text || ""; m.className = "msg " + (kind || "info"); } }
function render(){
  $("#ver").textContent = "版本 " + S.version; $("#ver2").textContent = S.version;
  $("#status").textContent = S.status;
  $$("input[data-k]").forEach(i => { i.checked = !!S[i.dataset.k]; i.previousElementSibling.textContent = i.checked ? "开" : "关"; });
  $("select[data-k=gold]").value = S.gold;
  $("#gold-reset").disabled = !S.gold_moved;
  $("#hk-all").textContent = S.hotkeys.all; $("#hk-card").textContent = S.hotkeys.card;
  $("#locale").value = S.locale || "";
  $$("[data-installed]").forEach(e => e.style.display = S.installed ? "" : "none");
  $$("[data-portable]").forEach(e => e.style.display = S.portable ? "" : "none");
  $("#oauth-card").style.display = S.oauth ? "" : "none";
  $("#newver").textContent = S.new_version ? "有新版本 " + S.new_version + (S.new_notes ? "：" + S.new_notes : "") : "";
  $("#btn-update").style.display = S.new_version && S.installed ? "" : "none";
  const box = $("#modes");
  if(box.children.length !== S.send_modes.length){
    box.textContent = "";
    S.send_modes.forEach(m => {
      const c = document.createElement("div"); c.className = "card";
      c.innerHTML = '<div class="ico">🎯</div><div class="t"></div><label class="sw"><span></span><input type="checkbox"></label>';
      c.querySelector(".t").textContent = m.name;
      const i = c.querySelector("input"); i.dataset.k = "send:" + m.key;
      i.addEventListener("change", onSwitch);
      box.appendChild(c);
    });
  }
  S.send_modes.forEach(m => { const i = box.querySelector(`input[data-k="send:${m.key}"]`); i.checked = m.on; i.previousElementSibling.textContent = m.on ? "开" : "关"; });
}
async function refresh(){ S = await api("state"); render(); }
async function set(key, value){
  const r = await api("set", {key, value});
  if(r.error) alert(r.error);
  await refresh();
}
function onSwitch(e){ set(e.target.dataset.k, e.target.checked); }
$$("input[data-k]").forEach(i => i.addEventListener("change", onSwitch));
$("select[data-k=gold]").addEventListener("change", e => set("gold", e.target.value));
function show(page){
  $$("nav a").forEach(x => x.classList.toggle("on", x.dataset.p === page));
  $$("section").forEach(s => s.classList.toggle("on", s.id === "p-" + page));
}
$$("nav a").forEach(a => a.addEventListener("click", () => show(a.dataset.p)));
async function act(name, btn, waiting){
  if(btn) btn.disabled = true;
  if(waiting) say(name, waiting, "info");
  try{
    const r = await api("action", {name});
    if(r.error) say(name, r.error, "bad");
    else say(name, r.msg || "", r.kind || "good");
    if(r.text !== undefined){ const n = $("#news"); n.textContent = r.text; n.style.display = ""; }
  }finally{ if(btn) btn.disabled = false; await refresh(); }
}
const WAIT = {oauth_bind:"正在打开 Discord 授权页…", check_update:"正在检查…", update:"正在下载新版本，装好后助手会自己重启…", news:"正在读取…", bind:"正在申请绑定码…"};
$$("button[data-act]").forEach(b => b.addEventListener("click", () => act(b.dataset.act, b, WAIT[b.dataset.act])));
$$("button[data-hk]").forEach(b => b.addEventListener("click", () =>
  act("hotkey_" + b.dataset.hk, b, "请在 6 秒内按下新的组合键（比如 Ctrl+Shift+X），按 Esc 取消")));
// 快捷键的提示放在各自那一行下面
const _say = say; say = (id, t, k) => _say(id.startsWith("hotkey_") ? "hk-" + id.slice(7) : id, t, k);
$("#locale").addEventListener("change", e => act("locale_" + e.target.value, null, "正在切换…"));
window.addEventListener("focus", refresh);
setInterval(() => { if(document.visibilityState === "visible") refresh(); }, 5000);
refresh().then(() => { if(!S.bound) show("discord"); });   // 还没绑定过：先打开 Discord 那一页
// 一直挂着 api/wait：托盘点了「退出」就把窗口关掉；重启（更新）或连不上了就提示从托盘重新打开
(async () => {
  for(;;){
    let r;
    try{ r = await (await fetch("api/wait")).json(); }
    catch(e){ $("#offline").style.display = "flex"; return; }
    if(r.bye === "quit") window.close();
    if(r.bye){ $("#offline").style.display = "flex"; return; }
  }
})();
// 整页飘雪（晶体雪花：中间小六边形，每根主干两对斜枝、尖上一颗亮点，带一点光晕，慢慢转）
// 画在最上面一层，不挡鼠标；系统设置了「减少动画」就不飘
(() => {
  if(matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const cv = $("#snow"), g = cv.getContext("2d"), dark = matchMedia("(prefers-color-scheme: dark)");
  const sprites = {};
  const sprite = col => {      // 雪花先画在 64×64 的小画布上，每帧只贴图（带光晕也不卡）
    if(sprites[col]) return sprites[col];
    const c = document.createElement("canvas"); c.width = c.height = 64;
    const x = c.getContext("2d"), R = 24;
    x.translate(32, 32); x.strokeStyle = x.fillStyle = `rgb(${col})`;
    x.lineCap = x.lineJoin = "round"; x.shadowColor = `rgba(${col},.9)`; x.shadowBlur = 5;
    for(let k = 0; k < 6; k++){
      x.beginPath(); x.lineWidth = 3;
      x.moveTo(0, -6); x.lineTo(0, -R);
      for(const [at, len] of [[.45, .32], [.72, .22]]){
        x.moveTo(0, -R * at); x.lineTo(-R * len, -R * at - R * len * .9);
        x.moveTo(0, -R * at); x.lineTo(R * len, -R * at - R * len * .9);
      }
      x.stroke();
      x.beginPath(); x.arc(0, -R - 1.5, 2.6, 0, 6.283); x.fill();
      x.rotate(Math.PI / 3);
    }
    x.beginPath(); x.lineWidth = 2.4;
    for(let k = 0; k <= 6; k++){ const a = Math.PI / 3 * k; x.lineTo(6.5 * Math.sin(a), -6.5 * Math.cos(a)); }
    x.stroke();
    return sprites[col] = c;
  };
  let W = 0, H = 0, flakes = [];
  const flake = top => ({x: Math.random() * W, y: top ? -24 : Math.random() * H, r: 1 + 14 * Math.random() ** 1.6,   // 半径 1～15，小的多、大的少
    v: .25 + Math.random() * .5, sway: Math.random() * 6.3, sw: .004 + Math.random() * .01, a: .3 + Math.random() * .45,
    rot: Math.random() * 6.3, spin: (Math.random() - .5) * .016});
  const fit = () => {
    const d = devicePixelRatio || 1;
    W = innerWidth; H = innerHeight; cv.width = W * d; cv.height = H * d; g.setTransform(d, 0, 0, d, 0, 0);
    const n = 30;            // 固定 30 片（用户要求）
    while(flakes.length < n) flakes.push(flake(false));
    flakes.length = n;
  };
  addEventListener("resize", fit); fit();
  const tick = () => {
    const d = devicePixelRatio || 1;
    g.setTransform(d, 0, 0, d, 0, 0); g.clearRect(0, 0, W, H);
    const img = sprite(dark.matches ? "255,255,255" : "110,160,215");   // 浅色界面上白雪看不见，用淡蓝
    for(const f of flakes){
      f.y += f.v * (1 + f.r / 10); f.sway += f.sw; f.x += Math.sin(f.sway) * .35; f.rot += f.spin;
      if(f.y > H + 24){ Object.assign(f, flake(true)); }
      if(f.x < -24) f.x = W + 24; else if(f.x > W + 24) f.x = -24;
      const s = f.r / 24;      // 小画布里雪花半径是 24
      g.globalAlpha = f.a;
      g.setTransform(d * s * Math.cos(f.rot), d * s * Math.sin(f.rot), -d * s * Math.sin(f.rot), d * s * Math.cos(f.rot), d * f.x, d * f.y);
      g.drawImage(img, -32, -32);
    }
    g.globalAlpha = 1;
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
})();
</script>
</body></html>
"""


def run_tray(args) -> None:
    import threading

    send, where = make_sender(args)
    if args.after_update:                  # 刚更新完：等旧版退出再接手
        wait_for_exit(args.after_update)
    cleanup_old_exe()
    if already_running():
        message_box("对战助手已经在运行了。\n看屏幕右下角托盘里的「斗」字图标"
                    "（可能在 ^ 小箭头里）。", error=False)
        return
    stop = threading.Event()
    AUTO_UPDATE["on"] = load_config().get("auto_update", True)
    log(f"{APP_NAME} 已在后台启动，结算发到 {where}")
    try:
        fix_autostart()
    except OSError as e:
        log(f"检查开机自启失败：{e}")
    if PORTABLE:                                       # 便携版的 exe 是 Python 图标：桌面快捷方式换成「斗」字图标
        fix_shortcuts()
    tray: Tray

    def in_thread(fn):
        """菜单里点了以后要弹窗、联网的：放到单独的线程里，别卡住托盘（卡住时菜单和弹窗都点不动）。"""
        return lambda: threading.Thread(target=fn, daemon=True).start()

    def on_quit():
        log("已退出")
        try:
            settings.close("quit")                     # 开着的设置窗口跟着关掉
        except NameError:                              # 设置服务还没开起来
            pass
        stop.set()
        tray.stop()

    def apply_update(manifest: dict) -> None:
        """下载、核对校验值、替换，然后重启成新版（新版启动后弹通知说更新了什么）。失败就抛出异常，旧版不动。"""
        exe = Path(sys.executable)
        if PORTABLE:
            update_source(manifest)
        else:
            swap_exe(download_update(manifest, exe), exe)
        save_config_value("just_updated", {"version": manifest["version"], "notes": manifest.get("notes") or ""})
        log(f"已更新到 {manifest['version']}，正在重启")
        restart_new(exe)
        settings.close("restart")
        stop.set()
        tray.stop()

    def act_check_update() -> dict:
        if not (FROZEN or PORTABLE):
            return {"msg": "直接用 Python 运行源码时不能自动更新。", "kind": "info"}
        m = check_update()
        if not m:
            return {"msg": f"已经是最新版本（{HELPER_VERSION}）。"}
        return {"msg": f"有新版本 {m['version']}，点「立即更新」。"}

    def act_update() -> dict:
        if not (FROZEN or PORTABLE):
            return {"msg": "直接用 Python 运行源码时不能自动更新。", "kind": "info"}
        manifest = UPDATE["manifest"] or check_update()
        if not manifest:
            return {"msg": f"已经是最新版本（{HELPER_VERSION}）。"}
        try:
            apply_update(manifest)
        except Exception as e:
            log(f"更新失败：{e}")
            raise
        return {"msg": f"已更新到 {manifest['version']}，助手正在重启。"}

    def auto_update(manifest: dict) -> bool:
        """自动更新：等客户端空闲（不在选人、游戏、结算里，对局也都发出去了）再装，每 30 秒看一次。
        装好了就重启（返回 True）；失败了退回成只提醒（返回 False）。"""
        waited = False
        while not stop.is_set():
            if not AUTO_UPDATE["on"]:                  # 等的时候用户把自动更新关了
                return False
            if update_allowed(client_phase(), bool(PENDING)):
                break
            if not waited:
                log(f"有新版本 {manifest['version']}：等这局打完、结算发出去再自动更新")
                waited = True
            if stop.wait(30):
                return False
        try:
            log(f"自动更新到 {manifest['version']}")
            apply_update(manifest)
            return True
        except Exception as e:
            log(f"自动更新失败：{e}")
            tray.notify(f"自动更新到 {manifest['version']} 失败：{e}\n可以右键托盘图标 →「设置」→「更新」再试。", APP_NAME)
            return False

    def auto_check():
        """启动 30 秒后检查一次，之后每 2 小时一次。有新版本：开着「自动更新」就空闲时自己装好，否则弹通知。"""
        if stop.wait(30):
            return
        while True:
            try:
                m = check_update()
                if m:
                    log(f"发现新版本 {m['version']}")
                    if AUTO_UPDATE["on"] and (FROZEN or PORTABLE):
                        if auto_update(m):
                            return
                    else:
                        tray.notify(f"有新版本 {m['version']}：右键托盘图标 →「设置」→「更新」。"
                                    + (f"\n{m['notes']}" if m.get("notes") else ""), APP_NAME)
            except Exception as e:
                log(f"检查更新失败：{e}")
            if stop.wait(10):              # 两条通知别叠在一起
                return
            check_news()
            if stop.wait(UPDATE_CHECK_HOURS * 3600):
                return

    def act_news() -> dict:
        news = fetch_news()
        if news:
            save_config_value("news_seen", news[0]["id"])
        return {"msg": "", "text": news_text(news) or "还没有更新公告。"}

    def check_news():
        """有新的更新公告就在右下角弹一次通知（每条只弹一次）。"""
        try:
            news = fetch_news()
        except Exception as e:
            log(f"读取更新公告失败：{e}")
            return
        if news and news[0]["id"] != load_config().get("news_seen"):
            save_config_value("news_seen", news[0]["id"])
            first = news[0]["items"][0]
            tray.notify(f"小魄罗更新了：{first[:120]}\n右键托盘图标 →「设置」→「更新」查看全部。", APP_NAME)
            log(f"新的更新公告 {news[0]['id']}")

    def act_bind() -> dict:
        """申请绑定码：显示在设置页面上，同时复制到剪贴板。"""
        code, riot_id = request_bind_code(send)
        command = bind_command(code)
        copy_to_clipboard(command)
        return {"msg": f"已复制：{command}（账号 {riot_id}）\n"
                       "10 分钟内到 Discord 的输入框里按 Ctrl+V 粘贴，再按回车发送。\n"
                       "想绑别的号：在客户端切换到那个号，再点一次「获取绑定码」。"}

    oauth_pending: dict = {}           # state → (时间, 绑定数据)：授权页打开了还没跳回来的

    def act_oauth_bind() -> dict:
        """一键绑定：读客户端登录的号，在浏览器打开 Discord 授权页；授权完 Discord 跳回 oauth_callback。"""
        import secrets
        if settings.httpd.server_port != OAUTH_PORT:
            return {"error": f"本机 {OAUTH_PORT} 端口被别的程序占了，一键绑定用不了，请用下面的「获取绑定码」。"}
        client = find_client()
        if not client:
            return {"error": "没找到 LOL 客户端：先打开客户端并登录你要绑定的号，再点一键绑定。"}
        payload = bind_payload(Lcu(*client), f"{secrets.randbelow(10 ** 6):06d}")
        state = secrets.token_urlsafe(24)
        now = time.time()
        for k in [k for k, (t, _p) in oauth_pending.items() if now - t > 600]:
            del oauth_pending[k]
        oauth_pending[state] = (now, payload)
        os.startfile(oauth_url(SENDER["bot_id"], state))
        log(f"打开了 Discord 授权页（一键绑定 {payload['info']['riotId']}）")
        return {"msg": f"已经在浏览器里打开 Discord 授权页（要绑定的号：{payload['info']['riotId']}）。\n"
                       "点「授权」就绑好了，小魄罗会在 Discord 私信你结果。", "kind": "info"}

    def oauth_callback(q: dict) -> str:
        entry = oauth_pending.pop(q.get("state", ""), None)
        if not entry or time.time() - entry[0] > 600:
            return oauth_page("这个授权已经失效了", "请回到对战助手的设置里，重新点「用 Discord 一键绑定」。", ok=False)
        if q.get("error") or not q.get("code"):
            return oauth_page("没有授权", "你取消了授权，什么都没改。想绑定的话回到设置里再点一次。", ok=False)
        payload = entry[1]
        payload["info"].update(oauth_code=q["code"], ts=int(time.time() * 1000))
        send(payload)
        save_config_value("bound_signed", True)
        log(f"一键绑定：授权码已发给小魄罗（{payload['info']['riotId']}）")
        return oauth_page("✓ 授权成功", f"已经把 {payload['info']['riotId']} 交给小魄罗了，"
                          "几秒后小魄罗会在 Discord 私信你绑定结果。\n这个页面可以关掉了。")

    def act_locale(simplified: bool):
        """切换英雄联盟语言：Riot 关着才改。"""
        def run() -> dict:
            if riot_running():
                return {"error": "请先从系统托盘完全退出 Riot 客户端和英雄联盟，再切换语言。"}
            try:
                switch_league_language(league_settings_path(), simplified)
            except PermissionError:
                return {"error": "Windows 未允许写入 Riot 的语言配置。请检查文件写入权限。"}
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                log(f"切换客户端语言失败：{error}")
                return {"error": f"切换失败：{error}（详细原因在日志里）"}
            log(f"客户端语言：{'简体中文' if simplified else '英文'}")
            if simplified:
                return {"msg": "已设置为简体中文。重新打开 Riot 客户端，按提示下载语言包。\n"
                               "更新客户端出错或要卸载助手时，先切回「英文（默认）」。"}
            return {"msg": "已恢复英文。重新打开 Riot 客户端即可。"}
        return run

    def act_shortcut() -> dict:
        make_shortcut()
        return {"msg": "桌面上建好了「对战助手」快捷方式（「斗」字图标）。"}

    def act_open_log() -> dict:
        open_log()
        return {"msg": ""}

    def act_reset_gold_pos() -> dict:
        GOLD["pos"] = None
        save_config_value("gold_pos", None)
        log("装备价值对比位置恢复默认")
        return {"msg": "已恢复到右上角积分板下面。"}

    def act_hotkey(kind: str, what: str):
        """改快捷键：等用户按下新的组合键（最多 6 秒），能用就存起来、马上生效。"""
        def run() -> dict:
            vks = record_hotkey()
            if not vks:
                return {"msg": f"没改，还是 {hotkey_name(HOTKEYS[kind])}。", "kind": "info"}
            problem = check_hotkey(vks, kind)
            if problem:
                return {"error": f"{problem}。没改，还是 {hotkey_name(HOTKEYS[kind])}。"}
            HOTKEYS[kind] = vks
            save_config_value("hotkeys", HOTKEYS)
            log(f"快捷键「{what}」改成 {hotkey_name(vks)}")
            return {"msg": f"改成了 {hotkey_name(vks)}。"}
        return run

    settings = SettingsServer(settings_state, apply_setting, {
        "check_update": act_check_update, "update": act_update, "news": act_news, "bind": act_bind,
        "locale_zh": act_locale(True), "locale_en": act_locale(False),
        "hotkey_all": act_hotkey("all", "显示 / 隐藏全部 overlay"), "hotkey_card": act_hotkey("card", "英雄数据卡"),
        "open_log": act_open_log, "shortcut": act_shortcut, "reset_gold_pos": act_reset_gold_pos,
        "oauth_bind": act_oauth_bind,
    }, callbacks={"/discord": oauth_callback}, port=OAUTH_PORT)
    settings.start()

    def open_settings():
        try:
            settings.open()
        except Exception as e:
            log(f"打开设置失败：{e!r}")
            message_box(f"打开设置失败：{e}\n可以在浏览器里打开：{settings.url}")

    # 右键只留「设置」和「退出」（2026-12-05 用户要求）；左键点图标也是打开设置
    tray = Tray(APP_NAME, [MenuItem("设置", in_thread(open_settings)), None, MenuItem("退出", on_quit)],
                on_click=in_thread(open_settings))

    _status_listeners.append(lambda text: tray.set_title(f"{APP_NAME}\n{text}"))

    def setup(t: Tray):
        updated = load_config().get("just_updated")
        if updated:                                    # 刚更新完：说一下更新了什么（只说一次）
            save_config_value("just_updated", None)
            t.notify(f"已更新到 {updated.get('version', HELPER_VERSION)}。"
                     + (f"\n{updated['notes']}" if updated.get("notes") else ""), APP_NAME)
        else:
            t.notify("在后台运行中。打完内战或大乱斗约 1 分钟后自动发到 Discord。\n点托盘图标打开设置，右键可以退出。",
                     APP_NAME)
        threading.Thread(target=worker, args=(send, args.backfill, stop), daemon=True).start()
        threading.Thread(target=auto_check, daemon=True).start()

        def remind_rebind():
            """还没用新方式（带暗号）绑定过：提醒重新绑定一次。以后小魄罗可能只收有签名的对局。"""
            if not stop.wait(12) and not load_config().get("bound_signed"):
                t.notify("安全升级：请点托盘图标打开设置 →「Discord」→「用 Discord 一键绑定」（只要一次）。"
                         "以后你的对局会带上签名，别人没法冒充你。", APP_NAME)
        threading.Thread(target=remind_rebind, daemon=True).start()
        start_overlay(stop)

    tray.run(setup)


# ---------------------------------------------------------------- 命令行模式
def run_console(args) -> None:
    import threading
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8")
    if args.dry_run:
        client = find_client()
        if not client:
            sys.exit("没找到正在运行的 LOL 客户端")
        print(json.dumps(to_match_v5(Lcu(*client).game(args.dry_run)), ensure_ascii=False, indent=1))
        return
    send, where = make_sender(args)
    if args.bind:
        code, riot_id = request_bind_code(send)
        print(f"账号 {riot_id}。10 分钟内在 Discord 里输入：{bind_command(code)}")
        return
    log(f"{APP_NAME} 已启动，结算发到 {where}。打完内战或大乱斗后约 1 分钟内自动发送；关掉窗口即退出。")
    worker(send, args.backfill, threading.Event())


def main() -> None:
    args = parse_args()
    if args.overlay_demo:
        overlay_demo(args.overlay_demo)
        return
    if args.overlay_only:
        import threading
        stop = threading.Event()
        start_overlay(stop)
        log("只显示英雄胜率 overlay（不发送对局），按 Ctrl+C 退出")
        while True:
            CLIENT["conn"] = find_client()
            time.sleep(10)
    if args.check_update:                  # 测试打包后的 exe 能不能连上更新地址
        try:
            m = check_update()
            log(f"检查更新成功：当前 {HELPER_VERSION}，" + (f"有新版本 {m['version']}" if m else "已经是最新"))
        except Exception as e:
            log(f"检查更新失败：{e}")
        return
    # 托盘：便携版、打包的 exe、用 pythonw 跑（没有命令行窗口）时；用 python 直接跑源码时在命令行窗口里运行
    use_tray = (sys.platform == "win32" and (FROZEN or PORTABLE or sys.stdout is None)
                and not args.console and not args.dry_run and not args.bind)
    (run_tray if use_tray else run_console)(args)


if __name__ == "__main__":
    frozen = getattr(sys, "frozen", False)
    windowed = sys.stdout is None                  # 打包成后台程序时没有窗口
    try:
        main()
    except KeyboardInterrupt:
        pass
    except SystemExit as e:
        if e.code not in (None, 0):
            msg = e.code if isinstance(e.code, str) else "出错退出"
            log(msg)
            if windowed:
                message_box(msg)
            else:
                print(msg)
                if frozen:                         # 双击打开的窗口，出错时别一闪而过
                    input("按回车键退出…")
            sys.exit(1)
    except Exception:
        import traceback
        err = traceback.format_exc()
        log(err)
        if windowed:
            message_box("出错了，已经写到旁边的 对战助手.log。把它发给管理员。\n\n" + err[-600:])
        else:
            print(err)
            if frozen:
                input("出错了，把上面的内容截图发给管理员。按回车键退出…")
        sys.exit(1)
