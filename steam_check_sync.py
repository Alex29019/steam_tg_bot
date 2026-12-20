"""Steam credential check (RSA + dologin), без внешних crypto-библиотек."""
from __future__ import annotations

import base64
import os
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


def check_steam_credentials(username: str, password: str) -> str:
    """Возвращает: ВЕРНЫЙ ПАРОЛЬ | СТИМ ГВАРД | НЕВЕРНЫЙ ПАРОЛЬ"""
    session = build_session()
    try:
        rsa_data = post_with_fallback(
            session,
            RSA_URL,
            {"username": username, "donotcache": str(int(time.time() * 1000))},
        )
        if not rsa_data.get("success") or not rsa_data.get("publickey_mod"):
            return "НЕВЕРНЫЙ ПАРОЛЬ"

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

        if data.get("success"):
            return "ВЕРНЫЙ ПАРОЛЬ"

        if data.get("requires_twofactor") or data.get("emailauth_needed"):
            return "СТИМ ГВАРД"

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
                        return "СТИМ ГВАРД"
                    return "ВЕРНЫЙ ПАРОЛЬ"
            except Exception:
                pass
            return "НЕВЕРНЫЙ ПАРОЛЬ"

        msg = str(data.get("message") or "").lower()
        if "guard" in msg or "authenticator" in msg or "code" in msg:
            return "СТИМ ГВАРД"

        return "НЕВЕРНЫЙ ПАРОЛЬ"
    finally:
        session.close()


def check_steam(
    username: str,
    password: str,
    captcha_gid: str = "-1",
    captcha_text: str = "",
) -> dict[str, Any]:
    """Обёртка для бота: status ok|fail|2fa|error."""
    try:
        verdict = check_steam_credentials(username, password)
    except Exception as exc:
        return {"status": "error", "message": str(exc), "verdict": "ОШИБКА"}

    if verdict == "ВЕРНЫЙ ПАРОЛЬ":
        return {"status": "ok", "message": verdict, "verdict": verdict}
    if verdict == "СТИМ ГВАРД":
        return {"status": "2fa", "message": verdict, "verdict": verdict}
    return {"status": "fail", "message": verdict, "verdict": verdict}
