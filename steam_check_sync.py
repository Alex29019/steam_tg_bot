"""Steam credential check (RSA + dologin) + optional extended profile scan."""
from __future__ import annotations

import base64
import os
import re
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

TIMEOUT = 15.0
RETRIES = 3
BACKOFF_SEC = 1.5
USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 13; Mobile) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)

RSA_URL = "https://steamcommunity.com/login/getrsakey/"
DOLOGIN_URL = "https://steamcommunity.com/login/dologin/"
AUTH_BEGIN_URL = (
    "https://api.steampowered.com/IAuthenticationService/BeginAuthSessionViaCredentials/v1/"
)
STEAM_API_KEY = os.getenv("STEAM_API_KEY", "").strip()


def build_session() -> requests.Session:
    session = requests.Session()
    retry = Retry(
        total=RETRIES,
        connect=RETRIES,
        read=RETRIES,
        backoff_factor=BACKOFF_SEC,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET", "POST"),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Referer": "https://steamcommunity.com/login/home/",
            "Origin": "https://steamcommunity.com",
            "Connection": "close",
        }
    )
    return session


def encrypt_password_pkcs1_v15(password: str, mod_hex: str, exp_hex: str) -> str:
    n = int(mod_hex, 16)
    e = int(exp_hex, 16)
    k = (n.bit_length() + 7) // 8
    msg = password.encode("utf-8")
    if len(msg) > k - 11:
        raise ValueError("Пароль длиннее блока RSA")
    ps_len = k - len(msg) - 3
    ps = bytearray()
    while len(ps) < ps_len:
        for b in os.urandom(ps_len - len(ps)):
            if b != 0:
                ps.append(b)
    em = b"\x00\x02" + bytes(ps) + b"\x00" + msg
    m_int = int.from_bytes(em, "big")
    c_int = pow(m_int, e, n)
    return base64.b64encode(c_int.to_bytes(k, "big")).decode("ascii")


def post_with_fallback(session: requests.Session, url: str, data: dict) -> dict:
    last_exc: Exception | None = None
    for attempt in range(RETRIES):
        try:
            resp = session.post(url, data=data, timeout=TIMEOUT)
            return resp.json()
        except Exception as exc:
            last_exc = exc
            time.sleep(BACKOFF_SEC * (attempt + 1))
    raise RuntimeError(f"Сбой канала после {RETRIES} попыток ({last_exc})")


def _login_attempt(session: requests.Session, username: str, password: str) -> dict[str, Any]:
    """Low-level login. Returns status + raw data + steamid if any."""
    rsa_data = post_with_fallback(
        session,
        RSA_URL,
        {"username": username, "donotcache": str(int(time.time() * 1000))},
    )
    if not rsa_data.get("success") or not rsa_data.get("publickey_mod"):
        return {"status": "fail", "verdict": "НЕВЕРНЫЙ ПАРОЛЬ", "data": rsa_data}

    enc_pw = encrypt_password_pkcs1_v15(
        password, rsa_data["publickey_mod"], rsa_data["publickey_exp"]
    )
    payload = {
        "username": username,
        "password": enc_pw,
        "emailauth": "",
        "loginfriendlyname": "",
        "captchagid": "-1",
        "captcha_text": "",
        "emailsteamid": "",
        "rsatimestamp": rsa_data["timestamp"],
        "remember_login": "false",
        "twofactorcode": "",
        "twofactortype": "-1",
        "donotcache": str(int(time.time() * 1000)),
    }
    data = post_with_fallback(session, DOLOGIN_URL, payload)

    steamid = (
        str(data.get("transfer_parameters", {}).get("steamid") or "")
        or str(data.get("steamid") or "")
        or str(data.get("emailsteamid") or "")
    )

    if data.get("success"):
        return {
            "status": "ok",
            "verdict": "ВЕРНЫЙ ПАРОЛЬ",
            "data": data,
            "steamid": steamid,
            "session": session,
        }

    if data.get("requires_twofactor") or data.get("emailauth_needed"):
        return {
            "status": "2fa",
            "verdict": "СТИМ ГВАРД",
            "data": data,
            "steamid": steamid,
            "session": session,
        }

    if data.get("captcha_needed"):
        try:
            api_data = post_with_fallback(
                session,
                AUTH_BEGIN_URL,
                {
                    "account_name": username,
                    "encrypted_password": enc_pw,
                    "encryption_timestamp": rsa_data["timestamp"],
                    "persistence": "1",
                },
            ).get("response", {})
            allowed = api_data.get("allowed_confirmations") or []
            if api_data.get("client_id"):
                if any(c.get("confirmation_type") in (2, 3) for c in allowed):
                    return {
                        "status": "2fa",
                        "verdict": "СТИМ ГВАРД",
                        "data": data,
                        "steamid": steamid,
                        "session": session,
                    }
                return {
                    "status": "ok",
                    "verdict": "ВЕРНЫЙ ПАРОЛЬ",
                    "data": data,
                    "steamid": steamid,
                    "session": session,
                }
        except Exception:
            pass
        return {"status": "fail", "verdict": "НЕВЕРНЫЙ ПАРОЛЬ", "data": data}

    msg = str(data.get("message") or "").lower()
    if "guard" in msg or "authenticator" in msg or "code" in msg:
        return {
            "status": "2fa",
            "verdict": "СТИМ ГВАРД",
            "data": data,
            "steamid": steamid,
            "session": session,
        }

    return {"status": "fail", "verdict": "НЕВЕРНЫЙ ПАРОЛЬ", "data": data}


def check_steam_credentials(username: str, password: str) -> str:
    session = build_session()
    try:
        r = _login_attempt(session, username, password)
        return str(r.get("verdict") or "НЕВЕРНЫЙ ПАРОЛЬ")
    finally:
        session.close()


def _fetch_bans(steamid: str) -> dict[str, Any]:
    out = {
        "vac": None,
        "community": None,
        "economy": None,
        "game_bans": None,
        "days_since_last_ban": None,
    }
    if not steamid:
        return out
    # Official API if key present
    if STEAM_API_KEY:
        try:
            r = requests.get(
                "https://api.steampowered.com/ISteamUser/GetPlayerBans/v1/",
                params={"key": STEAM_API_KEY, "steamids": steamid},
                timeout=TIMEOUT,
                headers={"User-Agent": USER_AGENT},
            )
            players = (r.json() or {}).get("players") or []
            if players:
                p = players[0]
                out["vac"] = bool(p.get("VACBanned"))
                out["community"] = str(p.get("CommunityBanned") or False)
                # CommunityBanned is bool in API
                out["community"] = bool(p.get("CommunityBanned"))
                out["economy"] = str(p.get("EconomyBan") or "none")
                out["game_bans"] = int(p.get("NumberOfGameBans") or 0)
                out["days_since_last_ban"] = p.get("DaysSinceLastBan")
                return out
        except Exception:
            pass
    # Public profile HTML / XML fallback
    try:
        r = requests.get(
            f"https://steamcommunity.com/profiles/{steamid}?xml=1",
            timeout=TIMEOUT,
            headers={"User-Agent": USER_AGENT},
        )
        text = r.text or ""
        if "VAC ban" in text or "vacBanned" in text or "<vacBanned>1</vacBanned>" in text:
            out["vac"] = True
        elif "<vacBanned>0</vacBanned>" in text:
            out["vac"] = False
        if "communityBanned>1" in text or "isLimitedAccount>1" in text:
            # limited != community ban but related
            pass
        if re.search(r"<isLimitedAccount>\s*1\s*</isLimitedAccount>", text, re.I):
            out["limited"] = True
        if re.search(r"<isLimitedAccount>\s*0\s*</isLimitedAccount>", text, re.I):
            out["limited"] = False
        # community trade ban often on full profile page
        r2 = requests.get(
            f"https://steamcommunity.com/profiles/{steamid}/",
            timeout=TIMEOUT,
            headers={"User-Agent": USER_AGENT},
        )
        html = (r2.text or "").lower()
        if "vac ban" in html or "vac-banned" in html:
            out["vac"] = True
        if "community ban" in html or "permanently community banned" in html:
            out["community"] = True
        if "trade banned" in html or "trade-ban" in html:
            out["economy"] = "banned"
        if out["vac"] is None and "profile_ban" not in html:
            # soft default if profile loads
            if r2.status_code == 200 and "steamnavid" in html:
                out["vac"] = out["vac"] if out["vac"] is not None else False
                out["community"] = out["community"] if out["community"] is not None else False
    except Exception:
        pass
    return out


def _fetch_games(session: requests.Session | None, steamid: str) -> list[str]:
    games: list[str] = []
    if not steamid:
        return games
    # API with key
    if STEAM_API_KEY:
        try:
            r = requests.get(
                "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/",
                params={
                    "key": STEAM_API_KEY,
                    "steamid": steamid,
                    "include_appinfo": 1,
                    "include_played_free_games": 1,
                },
                timeout=TIMEOUT,
                headers={"User-Agent": USER_AGENT},
            )
            glist = ((r.json() or {}).get("response") or {}).get("games") or []
            for g in glist:
                name = g.get("name")
                if name:
                    games.append(str(name))
            if games:
                return games
        except Exception:
            pass
    # XML public games list
    try:
        s = session or requests.Session()
        r = s.get(
            f"https://steamcommunity.com/profiles/{steamid}/games/?tab=all&xml=1",
            timeout=TIMEOUT,
            headers={"User-Agent": USER_AGENT},
        )
        text = r.text or ""
        names = re.findall(r"<name><!\[CDATA\[(.*?)\]\]></name>", text)
        if not names:
            names = re.findall(r"<name>(.*?)</name>", text)
        for n in names:
            n = re.sub(r"<[^>]+>", "", n).strip()
            if n and n not in games:
                games.append(n)
    except Exception:
        pass
    return games


def _resolve_steamid_from_login(username: str) -> str:
    """Best-effort: custom URL sometimes equals login."""
    try:
        r = requests.get(
            f"https://steamcommunity.com/id/{username}/?xml=1",
            timeout=TIMEOUT,
            headers={"User-Agent": USER_AGENT},
            allow_redirects=True,
        )
        m = re.search(r"<steamID64>(\d{15,20})</steamID64>", r.text or "")
        if m:
            return m.group(1)
    except Exception:
        pass
    return ""


def check_steam(
    username: str,
    password: str,
    captcha_gid: str = "-1",
    captcha_text: str = "",
    extended: bool = False,
) -> dict:
    """Обёртка для бота: status ok|fail|2fa|error; extended добавляет bans/games."""
    session = build_session()
    try:
        r = _login_attempt(session, username, password)
        status = r.get("status") or "error"
        verdict = r.get("verdict") or status
        out: dict[str, Any] = {
            "status": status,
            "message": verdict,
            "verdict": verdict,
        }
        if not extended:
            return out

        steamid = str(r.get("steamid") or "")
        if not steamid:
            steamid = _resolve_steamid_from_login(username)
        out["steamid"] = steamid or None

        # bans/games only meaningful when account exists (ok or 2fa)
        if status in ("ok", "2fa"):
            bans = _fetch_bans(steamid) if steamid else {}
            games = _fetch_games(session if status == "ok" else None, steamid) if steamid else []
            out["bans"] = bans
            out["games"] = games
            out["games_count"] = len(games)
            out["extended"] = True
            # human summary lines
            lines = []
            if bans.get("vac") is True:
                lines.append("VAC: ДА")
            elif bans.get("vac") is False:
                lines.append("VAC: нет")
            else:
                lines.append("VAC: неизвестно")
            if bans.get("community") is True:
                lines.append("Community ban: ДА")
            elif bans.get("community") is False:
                lines.append("Community ban: нет")
            else:
                lines.append("Community ban: неизвестно")
            econ = bans.get("economy")
            if econ and str(econ).lower() not in ("none", "false", "0"):
                lines.append(f"Trade/Economy: {econ}")
            else:
                lines.append("Trade ban: нет" if econ is not None else "Trade ban: неизвестно")
            gb = bans.get("game_bans")
            if gb is not None:
                lines.append(f"Game bans: {gb}")
            if bans.get("limited") is True:
                lines.append("Limited account: да")
            elif bans.get("limited") is False:
                lines.append("Limited account: нет")
            if games:
                preview = ", ".join(games[:40])
                if len(games) > 40:
                    preview += f" … (+{len(games) - 40})"
                lines.append(f"Игр в библиотеке: {len(games)}")
                lines.append(preview)
            else:
                lines.append(
                    "Библиотека: скрыта / пуста / нет steamid "
                    "(нужен публичный профиль или STEAM_API_KEY)"
                )
            out["extended_text"] = "\n".join(lines)
        else:
            out["extended"] = True
            out["extended_text"] = "Расширенная проверка только для рабочих / Guard-аккаунтов"
        return out
    except Exception as exc:
        return {"status": "error", "message": str(exc), "verdict": "ОШИБКА"}
    finally:
        try:
            session.close()
        except Exception:
            pass
