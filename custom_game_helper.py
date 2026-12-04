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
HELPER_VERSION = "2026.12.3.2"
# 去哪里看有没有新版本（helper_config.json 里的 update_url 可以换掉它）
DEFAULT_UPDATE_URL = "https://github.com/KirinFeng/aram-helper/releases/latest/download/latest.json"
LOG_FILE = HERE / "对战助手.log"
LOG_MAX_BYTES = 1_000_000
STATUS = {"text": "启动中…", "sent": 0}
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
# 托盘里「高级：发送给小魄罗的对局」只给连数据都不想交出去的人用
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


def live_enemies(lcu: Lcu, me_riot_id: str) -> list[dict] | None:
    """备用：游戏加载好以后，游戏本身在 127.0.0.1:2999 开一个只读接口，能拿到 10 个人的 Riot ID 和队伍
    （ORDER = 蓝 100，CHAOS = 红 200）；再用 Riot ID 问客户端换 PUUID。还没加载好就是 None（下次再试）。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen("https://127.0.0.1:2999/liveclientdata/playerlist",
                                    context=ctx, timeout=5) as r:
            plist = json.load(r)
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
# 所以把「战」字图标写成 对战助手.ico 放在 exe 旁边，快捷方式指向它。快捷方式用 ctypes 调 Windows 的
# IShellLink 写，不用 PowerShell / VBS（开着「智能应用控制」的电脑会拦没签名的脚本）。
ICON_FILE_NAME = "对战助手.ico"
SHORTCUT_NAME = "对战助手.lnk"
OLD_EXE_NAMES = ("对战助手.exe", "对战助手（ARAM群专用）.exe")   # 便携版、旧版 PyInstaller exe


def write_icon_file(folder: Path = None) -> Path:
    """exe 旁边写一份「战」字图标（内容一样就不重写）。"""
    path = Path(folder or HERE) / ICON_FILE_NAME
    try:
        if not path.exists() or path.read_bytes() != ICON_ICO:
            path.write_bytes(ICON_ICO)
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
    """在桌面建（或者覆盖）「对战助手」快捷方式，带「战」字图标。"""
    path = path or desktop_dir() / SHORTCUT_NAME
    link = ShellLink()
    try:
        link.save(path, Path(sys.executable), HERE, write_icon_file(), APP_NAME)
    finally:
        link.close()
    log(f"建了桌面快捷方式 {path}")
    return path


def fix_shortcuts() -> int:
    """启动时：桌面上指向这个助手的快捷方式（包括旧版 exe 留下的、已经失效的）改成现在的 exe 和「战」字图标。"""
    fixed = 0
    try:
        icon = write_icon_file()
        for lnk in desktop_dir().glob("*.lnk"):
            link = ShellLink()
            try:
                target = link.load(lnk).target()
                if ours(target) and link.icon().lower() != str(icon).lower():   # 已经改好的不再动
                    link.save(lnk, Path(sys.executable), HERE, icon, APP_NAME)
                    fixed += 1
            except OSError:
                pass                                    # 读不了的快捷方式不管
            finally:
                link.close()
    except Exception as e:
        log(f"检查桌面快捷方式出错：{e!r}")
    if fixed:
        log(f"桌面上 {fixed} 个对战助手快捷方式换成了现在的程序和「战」字图标")
    return fixed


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


# ---------------------------------------------------------------- 英雄联盟语言（托盘「英雄联盟语言」）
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
# 图标是 scripts/make_helper_icon.py 画好的 .ico（蓝色圆底白色「战」字），改图标时重新跑那个脚本。
ICON_ICO = base64.b64decode(
    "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"
    "TnvQDEJhFlTuLi26SNE/asuhdUcO6ZwruLMfOXjoxSxOdDtQFSabDs2aR4UUIP3+6wc2/JqNq0YQ5JsYxCImsd09qm2lQieUof3L"
    "/hSK6MsfPvSEeWSwQZtZMoy6So/M4I1TttxaKSjqDV6NyZbbP+xuTJR5MifkWYB2Qp/OsOeEiW2Hs8gghIZQh/nswse1xJDxSuTW"
    "fSvyTPZJh9JH21vNQwMNmg/DcioDXmV02VF7dgT1BDYKzy9ZCsKjMuiKI/tHjhV8+qGU0QL9cQtm3LN5+GJ/6R1WLnuSol09eYfF"
    "tYDQ9IC7QAQJTcCvQ24wY+FuIgJhr3Dhlh9CCYgV5Tus5xY+rpFP8k0MYuW/kth/4sOETr0z/t0Pk/+LTzPkg/hffpyOtf/G5/k/"
    "AH1KwkT5BMhuAAAAAElFTkSuQmCCiVBORw0KGgoAAAANSUhEUgAAACgAAAAoCAYAAACM/rhtAAAKoElEQVR4nNWZe3BVxR3Hv7t7"
    "7j33JvcmNwkxBEgVeWiCKRRaQauGVFoLqNQ/grX9R0vr+Bhn2tpWax1bbe3gOHWmZWqtVWHa0VYzHSqiVAVD1KJQQSmSaAURMYSY"
    "d+7zPHa389uTm9w8kOg/HX4zO9zcu+f8Pvvb32sXhqkJa2lpEI2NrX7+i75Xmj4nPediweUSpmQth3cmZ6yYflNapxVCRzUX7VKJ"
    "vSJkv1J+cfOH+WdbWhqsxsZWCUCfUvGpJmj9c87Y3Yo+dz3VEItML/sGZ863wzq3LBzxE+Ac8ENIulG4UphnwkIiHs4ClgcoBTdn"
    "Dbgs8rrS9uO5E/3/qFrbmhr/7s8EOLxSXwNscOflN4aE/+Oi4txZkByH+mrwZv956uDQAn08N4MNuGXMVeEAkLtIhPv1jMhxvaDk"
    "IPtC2dt8bvkxQChk0pEPPGndX7p86x8YoPM6PjWgfqpJsLXNsvul1Usilt4Qi2UvcDMWtndeKP/ZtRJtyQU86ccYvUAwBcEkGAt2"
    "TGsGqQWk5mYP41ZK18UPqq9XbcOK6l0iXOQjlYq+lvPZLZVfeXZvXteUAbVuEow1y57tq9bFInKDbWejLx8739907FpOYKQ2InKw"
    "WLBwDWagxryYmW/NZ19byMkIFBgI9NqaTeqSmj2W40SzqZy4ZdqK5x7N6zwVINMtDYI1tvp9O1avL0v4t6WSCr8/dIN8+sRVgjGF"
    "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"
    "AAAASUVORK5CYII="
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
    """右下角托盘里的图标：右键（或左键）弹菜单、鼠标悬停显示提示、notify 弹右下角通知。

    run() 在主线程里跑 Windows 消息循环，直到 stop()；notify / set_title / stop 可以在别的线程里调用。"""

    WM_TRAY = 0x0400 + 20                  # WM_USER + 20：托盘图标的鼠标消息
    NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
    NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x1, 0x2, 0x4, 0x10

    def __init__(self, title: str, menu: list):
        import ctypes
        from ctypes import wintypes as w
        self.ct, self.w = ctypes, w
        self.title, self.menu = title[:127], menu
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
# 托盘「英雄胜率显示」里可以改，存在 helper_config.json 的 hotkeys（2026-12-01 用户要求能自己设）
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
        self.game_labels: list[dict] = []
        self.card: list | None = None
        self.card_on = False
        self.lock = threading.Lock()
        self.dirty = True
        self.hwnd_labels = self.hwnd_card = None
        self.card_s = 1.0                   # 数据卡的缩放比例（_tick 按客户端 / 游戏窗口的高度算）
        self._last = {}
        self._host = None                   # 客户端 / 游戏窗口在最前面时是它的位置
        self._down: dict[str, bool] = {}    # 每个快捷键上一次是不是按着
        self._hook = self._followed = None  # 窗口移动通知（_follow）
        self._card_size_key, self._card_size_val = None, (0, 0)
        self._follow_pid = 0

    def update(self, mode=None, labels=None, card=None) -> None:
        with self.lock:
            if (mode, labels, card) != (self.mode, self.labels, self.card):
                self.mode, self.labels, self.card = mode, labels or [], card
                self.dirty = True

    def set_game_labels(self, labels: list[dict]) -> None:
        """游戏里三选一卡片上方的胜率（坐标是游戏窗口里的像素）。"""
        with self.lock:
            if labels != self.game_labels:
                self.game_labels = labels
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
        host = client or game
        self._host = host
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
        state = {"labels": labels_rect, "card": card_rect}
        if state == self._last and not dirty:
            return
        pairs = ((self.hwnd_labels, labels_rect, self._last.get("labels")),
                 (self.hwnd_card, card_rect, self._last.get("card")))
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

    def _box(self, dc, x, y, cx, cy, r) -> None:
        brush, pen = self.g.CreateSolidBrush(self.COLORS["bg"]), self.g.CreatePen(0, 1, self.COLORS["border"])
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
                labels, card, mode = list(self.labels), self.card, self.mode
                game_labels = list(self.game_labels)
            if hwnd == self.hwnd_labels:
                if mode == "game":
                    self._paint_labels(mem, 1.0, game_labels)              # 游戏里的坐标已经是窗口像素
                else:
                    self._paint_labels(mem, cx / 1280, labels)             # 选人界面按 1280×720 量的
            elif card:
                self._paint_card(mem, cx, cy, card)
            self.g.BitBlt(hdc, 0, 0, cx, cy, mem, 0, 0, 0x00CC0020)         # SRCCOPY
            self.g.SelectObject(mem, oldbmp)
            self.g.DeleteObject(bmp)
            self.g.DeleteDC(mem)
        self.u.EndPaint(hwnd, ps)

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
            padx, pady = round(px * (0.3 if lab["align"] == "center" else 0.45)), 0
            bw, bh = tw + 2 * padx, th + 2 * pady
            x = round(lab["x"] * s) - (bw // 2 if lab["align"] == "center" else 0)
            y = round(lab["y"] * s)
            self._box(dc, x, y, bw, bh, round(px / 2))
            self._text(dc, x + padx, y + pady, lab["text"], lab["color"])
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


def overlay_feeder(stats: Stats, overlay: Overlay, stop) -> None:
    """每秒看一次客户端：选人阶段（有 roll 池的模式）写头像胜率，游戏里只留数据卡；别的时候都藏起来。"""
    mine = 0                                    # 选人时用的英雄：进游戏以后数据卡还显示它
    last_err, last_conn = "", None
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
                                   champion_card(stats, mine) if mine and stats.ready() else None)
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

    def grab(self, x: int, y: int, cx: int, cy: int) -> bytes:
        """屏幕上一块（屏幕坐标）的 BGRA 像素。"""
        import struct
        sdc = self.u.GetDC(None)
        mdc = self.g.CreateCompatibleDC(sdc)
        bmp = self.g.CreateCompatibleBitmap(sdc, cx, cy)
        old = self.g.SelectObject(mdc, bmp)
        try:
            self.g.BitBlt(mdc, 0, 0, cx, cy, sdc, x, y, 0x00CC0020 | 0x40000000)     # SRCCOPY | CAPTUREBLT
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


def start_overlay(stop) -> Overlay | None:
    if sys.platform != "win32":
        return None
    import threading
    OVERLAY_ON["on"] = load_config().get("overlay", True)
    load_hotkeys()
    load_loadout()
    overlay, stats = Overlay(), Stats()
    overlay.start()
    threading.Thread(target=overlay_feeder, args=(stats, overlay, stop), daemon=True).start()
    threading.Thread(target=augment_watcher, args=(stats, overlay, stop), daemon=True).start()
    threading.Thread(target=loadout_watcher, args=(stats, stop), daemon=True).start()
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
    time.sleep(seconds)


def run_tray(args) -> None:
    import threading

    send, where = make_sender(args)
    if args.after_update:                  # 刚更新完：等旧版退出再接手
        wait_for_exit(args.after_update)
    cleanup_old_exe()
    if already_running():
        message_box("对战助手已经在运行了。\n看屏幕右下角托盘里的蓝色「战」字图标"
                    "（可能在 ^ 小箭头里）。", error=False)
        return
    stop = threading.Event()
    AUTO_UPDATE["on"] = load_config().get("auto_update", True)
    log(f"{APP_NAME} 已在后台启动，结算发到 {where}")
    try:
        fix_autostart()
    except OSError as e:
        log(f"检查开机自启失败：{e}")
    if PORTABLE:                                       # 便携版的 exe 是 Python 图标：桌面快捷方式换成「战」字图标
        fix_shortcuts()
    tray: Tray

    def in_thread(fn):
        """菜单里点了以后要弹窗、联网的：放到单独的线程里，别卡住托盘（卡住时菜单和弹窗都点不动）。"""
        return lambda: threading.Thread(target=fn, daemon=True).start()

    def on_quit():
        log("已退出")
        stop.set()
        tray.stop()

    def update_label() -> str:
        m = UPDATE["manifest"]
        return f"⬆ 更新到新版本 {m['version']}（点一下）" if m else "检查更新"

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
        stop.set()
        tray.stop()

    def update_dialog():
        if not (FROZEN or PORTABLE):
            message_box("直接用 Python 运行源码时不能自动更新。", error=False)
            return
        try:
            manifest = UPDATE["manifest"] or check_update()
        except Exception as e:
            message_box(f"检查更新失败：{e}")
            return
        if not manifest:
            message_box(f"已经是最新版本（{HELPER_VERSION}）。", error=False)
            return
        try:
            tray.notify(f"正在下载新版本 {manifest['version']}…", APP_NAME)
            apply_update(manifest)
        except Exception as e:
            log(f"更新失败：{e}")
            message_box(f"更新失败：{e}")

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
            tray.notify(f"自动更新到 {manifest['version']} 失败：{e}\n可以右键托盘图标 →「更新到新版本」再试。", APP_NAME)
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
                        tray.notify(f"有新版本 {m['version']}：右键托盘图标 →「更新到新版本」。"
                                    + (f"\n{m['notes']}" if m.get("notes") else ""), APP_NAME)
            except Exception as e:
                log(f"检查更新失败：{e}")
            if stop.wait(10):              # 两条通知别叠在一起
                return
            check_news()
            if stop.wait(UPDATE_CHECK_HOURS * 3600):
                return

    def toggle_auto_update():
        AUTO_UPDATE["on"] = not AUTO_UPDATE["on"]
        save_config_value("auto_update", AUTO_UPDATE["on"])
        log(f"自动更新：{'开' if AUTO_UPDATE['on'] else '关'}")

    def news_dialog():
        try:
            news = fetch_news()
        except Exception as e:
            message_box(f"读取更新公告失败：{e}")
            return
        if news:
            save_config_value("news_seen", news[0]["id"])
        message_box(news_text(news) or "还没有更新公告。", error=False)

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
            tray.notify(f"小魄罗更新了：{first[:120]}\n右键托盘图标 →「更新公告」查看全部。", APP_NAME)
            log(f"新的更新公告 {news[0]['id']}")

    def bind_dialog():
        """申请绑定码：弹窗显示，同时复制到剪贴板。"""
        try:
            code, riot_id = request_bind_code(send)
        except Exception as e:
            message_box(f"申请绑定码失败：{e}")
            return
        command = bind_command(code)
        copy_to_clipboard(command)
        message_box(f"已复制：{command}\n\n账号：{riot_id}\n\n"
                    "10 分钟内到 Discord 的输入框里按 Ctrl+V 粘贴，再按回车发送。\n"
                    "想绑别的号：在客户端切换到那个号，再点一次「绑定 Discord」。", error=False)

    def change_locale(simplified: bool):
        """「英雄联盟语言」里的一项：Riot 关着才改；结果用右下角通知（会自己消失，不用点确定）。"""
        def apply():
            try:
                if riot_running():
                    tray.notify("请先从系统托盘完全退出 Riot 客户端和英雄联盟，再切换语言。", "英雄联盟语言")
                    return
                switch_league_language(league_settings_path(), simplified)
            except PermissionError:
                tray.notify("Windows 未允许写入 Riot 的语言配置。请检查文件写入权限。", "切换语言失败")
            except (OSError, ValueError, subprocess.CalledProcessError) as error:
                log(f"切换客户端语言失败：{error}")
                tray.notify("请通过托盘菜单打开日志查看具体原因。", "切换语言失败")
            else:
                if simplified:
                    msg = ("已设置为简体中文。重新打开 Riot 客户端，按提示下载语言包。\n"
                           "更新客户端出错或要卸载助手时，先切回「英文（默认）」。")
                else:
                    msg = "已恢复英文。重新打开 Riot 客户端即可。"
                log(f"客户端语言：{'简体中文' if simplified else '英文'}")
                tray.notify(msg, "英雄联盟语言")
        return apply

    def mode_item(key: str, name: str) -> MenuItem:
        """「发送哪些对局」里的一项：勾上 / 取消，马上生效并存进 helper_config.json。"""
        def toggle():
            if key in SEND_MODES:
                SEND_MODES.discard(key)
            else:
                SEND_MODES.add(key)
            save_send_modes()
            log(f"发送设置：{'、'.join(MODE_NAMES[m] for m in sorted(SEND_MODES)) or '（全部关闭）'}")
        return MenuItem(name, toggle, checked=lambda: key in SEND_MODES)

    def toggle_overlay():
        set_overlay_on(not OVERLAY_ON["on"])

    def shortcut_dialog():
        try:
            make_shortcut()
            tray.notify("桌面上建好了「对战助手」快捷方式（蓝色「战」字图标）。", APP_NAME)
        except Exception as e:
            log(f"建桌面快捷方式失败：{e!r}")
            tray.notify(f"建快捷方式失败：{e}", APP_NAME)

    def toggle_loadout(key: str):
        def run():
            LOADOUT[key] = not LOADOUT[key]
            save_config_value("loadout", LOADOUT)
            log(f"一键带出装设置：{LOADOUT}")
        return run

    def change_hotkey(kind: str, what: str):
        """「改快捷键」：等用户按下新的组合键，能用就存起来、马上生效。"""
        def run():
            tray.notify(f"请在 6 秒内按下「{what}」的新快捷键，按 Esc 取消。", "改快捷键")
            vks = record_hotkey()
            if not vks:
                tray.notify(f"没改，还是 {hotkey_name(HOTKEYS[kind])}。", "改快捷键")
                return
            problem = check_hotkey(vks, kind)
            if problem:
                tray.notify(f"{problem}。没改，还是 {hotkey_name(HOTKEYS[kind])}。", "改快捷键")
                return
            HOTKEYS[kind] = vks
            save_config_value("hotkeys", HOTKEYS)
            log(f"快捷键「{what}」改成 {hotkey_name(vks)}")
            tray.notify(f"「{what}」改成了 {hotkey_name(vks)}。", "改快捷键")
        return in_thread(run)

    tray = Tray(APP_NAME, [
        MenuItem(lambda: STATUS["text"], enabled=False),
        MenuItem(f"版本 {HELPER_VERSION}", enabled=False),
        None,
        MenuItem(update_label, in_thread(update_dialog)),
        MenuItem("自动更新（空闲时自己装好新版本）", toggle_auto_update, checked=lambda: AUTO_UPDATE["on"],
                 visible=FROZEN or PORTABLE),
        MenuItem("更新公告", in_thread(news_dialog)),
        MenuItem("英雄联盟语言", submenu=[
            MenuItem("简体中文", change_locale(True), radio=True,
                     checked=lambda: league_locale_now() == "zh_CN"),
            MenuItem("英文（默认）", change_locale(False), radio=True,
                     checked=lambda: league_locale_now() not in ("zh_CN", None))]),
        MenuItem("绑定 Discord（获取绑定码）", in_thread(bind_dialog)),
        MenuItem("高级：发送给小魄罗的对局", submenu=[
            MenuItem("播不播报、公不公开，在 Discord 用 /播报设置 选", enabled=False),
            MenuItem("这里一般全勾；去掉的模式连数据都不发", enabled=False),
            None,
            *[mode_item(k, n) for k, n, _q in SEND_MODE_TABLE]]),
        MenuItem("英雄胜率显示", submenu=[
            MenuItem(lambda: f"显示 overlay（选人胜率、三选一、数据卡）   {hotkey_name(HOTKEYS['all'])}",
                     toggle_overlay, checked=lambda: OVERLAY_ON["on"]),
            MenuItem(lambda: f"英雄数据卡：{hotkey_name(HOTKEYS['card'])}", enabled=False),
            None,
            MenuItem(lambda: f"改快捷键：显示 / 隐藏全部（现在是 {hotkey_name(HOTKEYS['all'])}）",
                     change_hotkey("all", "显示 / 隐藏全部 overlay")),
            MenuItem(lambda: f"改快捷键：英雄数据卡（现在是 {hotkey_name(HOTKEYS['card'])}）",
                     change_hotkey("card", "英雄数据卡")),
            None,
            MenuItem("选人时自动写出装方案（进游戏后商店推荐里能看到）", toggle_loadout("items"),
                     checked=lambda: LOADOUT["items"]),
            MenuItem("选人时自动换成胜率最高的召唤师技能", toggle_loadout("spells"),
                     checked=lambda: LOADOUT["spells"]),
            None,
            MenuItem("英雄和海克斯数据来自 aramkit.cn", enabled=False)]),
        MenuItem("打开日志", open_log),
        MenuItem("开机自动启动", lambda: set_autostart(not autostart_enabled()),
                 checked=autostart_enabled, visible=FROZEN or PORTABLE),
        MenuItem("在桌面创建快捷方式", in_thread(shortcut_dialog), visible=PORTABLE),
        MenuItem("退出", on_quit)])

    _status_listeners.append(lambda text: tray.set_title(f"{APP_NAME}\n{text}"))

    def setup(t: Tray):
        updated = load_config().get("just_updated")
        if updated:                                    # 刚更新完：说一下更新了什么（只说一次）
            save_config_value("just_updated", None)
            t.notify(f"已更新到 {updated.get('version', HELPER_VERSION)}。"
                     + (f"\n{updated['notes']}" if updated.get("notes") else ""), APP_NAME)
        else:
            t.notify("在后台运行中。打完内战或大乱斗约 1 分钟后自动发到 Discord。\n右键托盘图标可以退出。",
                     APP_NAME)
        threading.Thread(target=worker, args=(send, args.backfill, stop), daemon=True).start()
        threading.Thread(target=auto_check, daemon=True).start()

        def remind_rebind():
            """还没用新方式（带暗号）绑定过：提醒重新绑定一次。以后小魄罗可能只收有签名的对局。"""
            if not stop.wait(12) and not load_config().get("bound_signed"):
                t.notify("安全升级：请右键托盘图标 →「绑定 Discord」，再在 Discord 里发一次 /绑定（只要一次）。"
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
