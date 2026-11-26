"""Переходники к мессенджерам: Telegram Bot API и MAX Bot API.
Только стандартная библиотека Python, ничего устанавливать не нужно."""

import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request


def http(method, url, body=None, headers=None, timeout=40, ctx=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        print(f"[HTTP {e.code}] {method} {url.split('?')[0]}: {e.read().decode('utf-8', 'ignore')[:300]}")
    except Exception as e:  # сеть, таймаут, SSL
        print(f"[ошибка сети] {method} {url.split('?')[0]}: {e}")
    return None


# ======================= Telegram =======================

class TelegramAdapter:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"

    def _call(self, method, **params):
        r = http("POST", self.base + method, params)
        if r and r.get("ok"):
            return r["result"]
        if r:
            print(f"[Telegram] {method}: {r.get('description')}")
        return None

    @staticmethod
    def _markup(buttons):
        rows = []
        for row in buttons or []:
            rows.append([
                {"text": t, "callback_data": v} if kind == "cb" else {"text": t, "url": v}
                for kind, t, v in row
            ])
        return {"inline_keyboard": rows}

    def send(self, chat_id=None, user_id=None, text="", buttons=None):
        target = chat_id if chat_id is not None else user_id
        r = self._call("sendMessage", chat_id=target, text=text,
                       reply_markup=self._markup(buttons), disable_web_page_preview=True)
        return {"chat_id": target, "message_id": r["message_id"]} if r else None

    def edit(self, ref, text, buttons):
        if ref:
            self._call("editMessageText", chat_id=ref["chat_id"], message_id=ref["message_id"],
                       text=text, reply_markup=self._markup(buttons), disable_web_page_preview=True)

    def answer(self, ctx, text, alert=False):
        self._call("answerCallbackQuery", callback_query_id=ctx, text=text[:200], show_alert=alert)

    def run(self, dispatcher):
        print("[Telegram] бот запущен, жду сообщения…")
        offset = None
        while True:
            params = {"timeout": 25, "allowed_updates": ["message", "callback_query"]}
            if offset:
                params["offset"] = offset
            updates = self._call("getUpdates", **params)
            if updates is None:
                time.sleep(3)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                try:
                    self._handle(dispatcher, u)
                except Exception as e:
                    print(f"[Telegram] ошибка обработки: {e!r}")

    def _handle(self, d, u):
        if "message" in u:
            m = u["message"]
            text = m.get("text") or ""
            if text.startswith("/"):
                user = m.get("from", {})
                d.on_command(m["chat"]["id"], user.get("id"), _tg_name(user), text,
                             is_dialog=m["chat"]["type"] == "private")
        elif "callback_query" in u:
            q = u["callback_query"]
            user = q.get("from", {})
            d.on_callback(q["id"], user.get("id"), _tg_name(user), q.get("data") or "")


def _tg_name(user):
    name = " ".join(x for x in [user.get("first_name"), user.get("last_name")] if x)
    return name or user.get("username") or str(user.get("id"))


# ========================= MAX =========================

class MaxAdapter:
    def __init__(self, token, api_url="https://platform-api.max.ru", ca_file=""):
        self.base = api_url.rstrip("/")
        self.headers = {"Authorization": token}
        self.ctx = _make_ssl_context(ca_file, urllib.parse.urlparse(self.base).hostname)

    def _req(self, method, path, params=None, body=None, timeout=40):
        url = self.base + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        return http(method, url, body, self.headers, timeout, self.ctx)

    @staticmethod
    def _body(text, buttons):
        body = {"text": text, "attachments": []}
        if buttons:
            rows = []
            for row in buttons:
                rows.append([
                    {"type": "callback", "text": t, "payload": v} if kind == "cb"
                    else {"type": "link", "text": t, "url": v}
                    for kind, t, v in row
                ])
            body["attachments"] = [{"type": "inline_keyboard", "payload": {"buttons": rows}}]
        return body

    def send(self, chat_id=None, user_id=None, text="", buttons=None):
        params = {"chat_id": chat_id} if chat_id is not None else {"user_id": user_id}
        r = self._req("POST", "/messages", params, self._body(text, buttons))
        try:
            return {"mid": r["message"]["body"]["mid"]}
        except (TypeError, KeyError):
            return None

    def edit(self, ref, text, buttons):
        if ref:
            self._req("PUT", "/messages", {"message_id": ref["mid"]}, self._body(text, buttons))

    def answer(self, ctx, text, alert=False):
        self._req("POST", "/answers", {"callback_id": ctx}, {"notification": text})

    def run(self, dispatcher):
        print("[MAX] бот запущен, жду сообщения…")
        marker = None
        while True:
            params = {"timeout": 25, "limit": 100, "types": "message_created,message_callback,bot_started"}
            if marker is not None:
                params["marker"] = marker
            r = self._req("GET", "/updates", params, timeout=40)
            if r is None:
                time.sleep(3)
                continue
            marker = r.get("marker", marker)
            for u in r.get("updates", []):
                try:
                    self._handle(dispatcher, u)
                except Exception as e:
                    print(f"[MAX] ошибка обработки: {e!r}")

    def _handle(self, d, u):
        t = u.get("update_type")
        if t == "message_created":
            m = u["message"]
            text = (m.get("body") or {}).get("text") or ""
            if text.startswith("/"):
                rec = m.get("recipient", {})
                user = m.get("sender", {})
                d.on_command(rec.get("chat_id"), user.get("user_id"), _max_name(user), text,
                             is_dialog=rec.get("chat_type") == "dialog")
        elif t == "message_callback":
            cb = u["callback"]
            user = cb.get("user", {})
            d.on_callback(cb["callback_id"], user.get("user_id"), _max_name(user), cb.get("payload") or "")
        elif t == "bot_started":
            chat_id = u.get("chat_id")
            if chat_id:
                d.on_command(chat_id, (u.get("user") or {}).get("user_id"), "", "/start", is_dialog=True)


def _load_cert_bytes(ctx, data):
    if b"BEGIN CERTIFICATE" in data:
        ctx.load_verify_locations(cadata=data.decode("ascii", "ignore"))
    else:
        ctx.load_verify_locations(cadata=data)  # DER


def _decode_der(der):
    """Разбирает сертификат стандартными средствами Python (через временный файл)."""
    import os, tempfile
    pem = ssl.DER_cert_to_PEM_cert(der)
    fd, path = tempfile.mkstemp(suffix=".pem")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(pem)
        return ssl._ssl._test_decode_cert(path)
    finally:
        os.remove(path)


def _add_intermediates(ctx, host, port=443, depth=3):
    """Если сервер не присылает промежуточный сертификат, Python (в отличие от браузера)
    не скачивает его сам. Делаем это за него: берём адрес издателя (AIA) из сертификата
    сервера, скачиваем и добавляем в доверенные."""
    import socket
    probe = ssl.create_default_context()
    probe.check_hostname = False
    probe.verify_mode = ssl.CERT_NONE
    try:
        with socket.create_connection((host, port), timeout=10) as s:
            with probe.wrap_socket(s, server_hostname=host) as ss:
                der = ss.getpeercert(binary_form=True)
    except Exception as e:
        print(f"[MAX] не удалось получить сертификат {host}: {e}")
        return
    for _ in range(depth):
        try:
            info = _decode_der(der)
        except Exception as e:
            print(f"[MAX] не удалось разобрать сертификат: {e}")
            return
        issuer = ", ".join("=".join(x) for rdn in info.get("issuer", ()) for x in rdn)
        print(f"[MAX] сертификат выдан: {issuer}")
        urls = [u for u in (info.get("caIssuers") or ()) if u.startswith("http")]
        if not urls:
            return
        try:
            der = urllib.request.urlopen(urls[0], timeout=15).read()
            _load_cert_bytes(ctx, der)
            print(f"[MAX] промежуточный сертификат подгружен: {urls[0]}")
        except Exception as e:
            print(f"[MAX] не удалось подгрузить {urls[0]}: {e}")
            return
        if b"BEGIN CERTIFICATE" in der:
            der = ssl.PEM_cert_to_DER_cert(der.decode("ascii", "ignore"))


def _make_ssl_context(ca_path, host=None):
    """Обычные сертификаты системы + сертификаты Минцифры (Russian Trusted Root/Sub CA)
    + автоматическая подгрузка промежуточных сертификатов сервера.
    ca_path — файл или папка с файлами .crt / .cer / .pem (PEM или DER — любой формат)."""
    import os
    ctx = ssl.create_default_context()
    # Python 3.13+ по умолчанию строже проверяет сертификаты; российские CA эту проверку не всегда проходят
    ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    if host:
        _add_intermediates(ctx, host)
    if not ca_path:
        print("[MAX] папка с сертификатами не указана (в config.json нет \"ca_file\")")
        return ctx
    if not os.path.isabs(ca_path):
        ca_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ca_path)
    files = []
    if os.path.isdir(ca_path):
        files = [os.path.join(ca_path, f) for f in sorted(os.listdir(ca_path))
                 if f.lower().endswith((".crt", ".cer", ".pem"))]
    elif os.path.isfile(ca_path):
        files = [ca_path]
    else:
        print(f"[MAX] не найден файл/папка с сертификатами: {ca_path}")
    for path in files:
        with open(path, "rb") as f:
            data = f.read()
        try:
            _load_cert_bytes(ctx, data)
            print(f"[MAX] сертификат подключён: {os.path.basename(path)}")
        except Exception as e:
            print(f"[MAX] не удалось загрузить {os.path.basename(path)}: {e}")
    return ctx


def _max_name(user):
    name = user.get("name") or " ".join(x for x in [user.get("first_name"), user.get("last_name")] if x)
    return name or str(user.get("user_id"))
