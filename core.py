"""Логика бота-диспетчера. Не зависит от мессенджера.

Адаптер мессенджера (Telegram или MAX) должен уметь:
    send(chat_id=None, user_id=None, text, buttons) -> MsgRef (или None при ошибке)
    edit(ref, text, buttons)
    answer(callback_ctx, text)          # всплывающее уведомление на нажатие кнопки

buttons — список рядов, ряд — список кнопок:
    ("cb", "Текст", "payload")   — кнопка с действием
    ("url", "Текст", "https://...") — кнопка-ссылка
"""

import json
import random
import sqlite3
import threading
import time
from urllib.parse import quote

STATUS_NEW = "new"
STATUS_TAKEN = "taken"
STATUS_ENROUTE = "enroute"
STATUS_DONE = "done"
STATUS_CANCELLED = "cancelled"


class Storage:
    def __init__(self, path="orders.db"):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    platform TEXT NOT NULL,
                    name TEXT, phone TEXT, price TEXT,
                    src TEXT, dst TEXT, eta TEXT,
                    src_coords TEXT, dst_coords TEXT,
                    status TEXT NOT NULL DEFAULT 'new',
                    taker_id TEXT, taker_name TEXT, taker_is_driver INTEGER DEFAULT 0,
                    cancelled_by TEXT,
                    disp_ref TEXT, drv_ref TEXT,
                    created_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS driver_requests (
                    order_id INTEGER, driver_id TEXT, driver_name TEXT,
                    admin_ref TEXT, status TEXT DEFAULT 'pending',
                    PRIMARY KEY (order_id, driver_id)
                );
                """
            )
            self.db.commit()

    def create_order(self, platform, data):
        with self.lock:
            cur = self.db.execute(
                """INSERT INTO orders (platform, name, phone, price, src, dst, eta,
                   src_coords, dst_coords, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (platform, data.get("name"), data.get("phone"), data.get("price"),
                 data.get("src"), data.get("dst"), data.get("eta"),
                 data.get("src_coords"), data.get("dst_coords"), int(time.time())),
            )
            self.db.commit()
            return cur.lastrowid

    def get(self, order_id):
        with self.lock:
            row = self.db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
            return dict(row) if row else None

    def set_refs(self, order_id, disp_ref=None, drv_ref=None):
        with self.lock:
            if disp_ref is not None:
                self.db.execute("UPDATE orders SET disp_ref=? WHERE id=?", (json.dumps(disp_ref), order_id))
            if drv_ref is not None:
                self.db.execute("UPDATE orders SET drv_ref=? WHERE id=?", (json.dumps(drv_ref), order_id))
            self.db.commit()

    def transition(self, order_id, from_statuses, to_status, **fields):
        """Атомарно меняет статус, только если текущий статус в from_statuses.
        Именно это не даёт двум людям взять одну заявку."""
        sets = ["status=?"] + [f"{k}=?" for k in fields]
        params = [to_status] + list(fields.values()) + [order_id] + list(from_statuses)
        marks = ",".join("?" * len(from_statuses))
        with self.lock:
            cur = self.db.execute(
                f"UPDATE orders SET {', '.join(sets)} WHERE id=? AND status IN ({marks})", params
            )
            self.db.commit()
            return cur.rowcount == 1

    def add_driver_request(self, order_id, driver_id, driver_name):
        with self.lock:
            try:
                self.db.execute(
                    "INSERT INTO driver_requests (order_id, driver_id, driver_name) VALUES (?,?,?)",
                    (order_id, str(driver_id), driver_name),
                )
                self.db.commit()
                return True
            except sqlite3.IntegrityError:
                return False  # этот водитель уже просил эту заявку

    def set_request_ref(self, order_id, driver_id, ref):
        with self.lock:
            self.db.execute(
                "UPDATE driver_requests SET admin_ref=? WHERE order_id=? AND driver_id=?",
                (json.dumps(ref), order_id, str(driver_id)),
            )
            self.db.commit()

    def set_request_status(self, order_id, driver_id, status):
        with self.lock:
            self.db.execute(
                "UPDATE driver_requests SET status=? WHERE order_id=? AND driver_id=?",
                (status, order_id, str(driver_id)),
            )
            self.db.commit()

    def requests_for(self, order_id):
        with self.lock:
            rows = self.db.execute("SELECT * FROM driver_requests WHERE order_id=?", (order_id,)).fetchall()
            return [dict(r) for r in rows]


# ---------- Тексты и кнопки ----------

def map_url(o):
    a = o.get("src_coords") or o.get("src") or ""
    b = o.get("dst_coords") or o.get("dst") or ""
    if a and b:
        return "https://yandex.ru/maps/?rtext=" + quote(f"{a}~{b}") + "&rtt=auto"
    point = a or b
    return "https://yandex.ru/maps/?text=" + quote(point)


def status_line(o):
    who = o.get("taker_name") or "—"
    if o.get("taker_is_driver"):
        who = f"водитель {who}"
    s = o["status"]
    if s == STATUS_NEW:
        return "🟢 Новая — свободна"
    if s == STATUS_TAKEN:
        return f"🟡 Взял: {who}"
    if s == STATUS_ENROUTE:
        return f"🚗 В пути: {who}"
    if s == STATUS_DONE:
        return f"✅ Выполнено: {who}"
    if s == STATUS_CANCELLED:
        return f"❌ Отменена ({o.get('cancelled_by') or '—'})"
    return s


def order_body(o, with_phone):
    lines = [f"🚕 Заявка №{o['id']}", f"Имя: {o['name']}"]
    if with_phone:
        lines.append(f"Телефон: {o['phone']}")
    lines += [
        f"Цена: {o['price']} ₽",
        f"Откуда: {o['src']}",
        f"Куда: {o['dst']}",
        f"Время в пути: {o['eta']}",
    ]
    return "\n".join(lines)


def dispatch_text(o):
    return order_body(o, with_phone=True) + f"\n\nСтатус: {status_line(o)}"


def dispatch_buttons(o):
    i = o["id"]
    s = o["status"]
    if s == STATUS_CANCELLED:
        return []
    rows = [[("url", "🗺 Маршрут на карте", map_url(o)), ("cb", "📞 Позвонить", f"d:call:{i}")]]
    if s == STATUS_NEW:
        rows.append([("cb", "✋ Беру", f"d:take:{i}"), ("cb", "❌ Отмена", f"d:cancel:{i}")])
    elif s == STATUS_TAKEN:
        rows.append([("cb", "🚗 В пути", f"d:go:{i}"), ("cb", "❌ Отмена", f"d:cancel:{i}")])
    elif s == STATUS_ENROUTE:
        rows.append([("cb", "✅ Выполнено", f"d:done:{i}"), ("cb", "❌ Отмена", f"d:cancel:{i}")])
    return rows


def driver_text(o):
    body = order_body(o, with_phone=False)
    if o["status"] == STATUS_NEW:
        return body + "\n\nСвободна. Нажмите «Беру», чтобы запросить заявку."
    if o["status"] == STATUS_CANCELLED:
        return body + "\n\n❌ Заявка отменена."
    return body + "\n\n🔒 Заявка уже взята."


def driver_buttons(o):
    if o["status"] == STATUS_NEW:
        return [[("cb", "✋ Беру", f"v:take:{o['id']}")]]
    return []


# ---------- Логика ----------

DEMO_NAMES = ["Анна", "Игорь", "Мария", "Дмитрий", "Ольга", "Сергей"]
DEMO_ROUTES = [
    ("Аэропорт Шереметьево, терминал B", "Москва, ул. Тверская, 7", "55.972,37.414", "55.758,37.611", "50 мин"),
    ("Казанский вокзал", "Москва, Ленинский пр-т, 30", "55.774,37.656", "55.709,37.582", "35 мин"),
    ("ТЦ Европейский", "Аэропорт Внуково", "55.744,37.566", "55.596,37.268", "45 мин"),
]


def demo_order():
    src, dst, sc, dc, eta = random.choice(DEMO_ROUTES)
    return {
        "name": random.choice(DEMO_NAMES),
        "phone": "+7 9" + "".join(random.choice("0123456789") for _ in range(9)),
        "price": str(random.choice([1500, 2200, 2900, 3500])),
        "src": src, "dst": dst, "src_coords": sc, "dst_coords": dc, "eta": eta,
    }


def parse_new(text):
    """/new Имя; Телефон; Цена; Откуда; Куда; Время в пути"""
    parts = [p.strip() for p in text.split(None, 1)[1].split(";")] if " " in text else []
    if len(parts) < 6:
        return None
    keys = ["name", "phone", "price", "src", "dst", "eta"]
    return dict(zip(keys, parts[:6]))


HELP = (
    "Команды:\n"
    "/id — показать ID этого чата и ваш ID\n"
    "/test — создать тестовую заявку\n"
    "/new Имя; Телефон; Цена; Откуда; Куда; Время в пути — создать заявку вручную"
)


class Dispatcher:
    def __init__(self, platform, adapter, cfg, storage):
        self.p = platform
        self.a = adapter
        self.cfg = cfg
        self.s = storage

    def is_admin(self, user_id):
        return str(user_id) == str(self.cfg.get("admin_user_id"))

    def _ref(self, raw):
        return json.loads(raw) if raw else None

    # --- команды ---
    def on_command(self, chat_id, user_id, user_name, text, is_dialog):
        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/id":
            self.a.send(chat_id=chat_id, text=f"ID этого чата: {chat_id}\nВаш ID: {user_id}")
        elif cmd in ("/start", "/help"):
            hello = "Бот-диспетчер на связи.\n\n" if is_dialog else ""
            self.a.send(chat_id=chat_id, text=hello + HELP)
        elif cmd in ("/test", "/new") and not self.cfg.get("dispatch_chat_id"):
            self.a.send(chat_id=chat_id, text="Сначала впишите dispatch_chat_id в config.json и перезапустите бота.")
        elif cmd == "/test":
            self.create_order(demo_order())
        elif cmd == "/new":
            data = parse_new(text)
            if not data:
                self.a.send(chat_id=chat_id, text="Формат: /new Имя; Телефон; Цена; Откуда; Куда; Время в пути")
            else:
                self.create_order(data)

    def create_order(self, data):
        oid = self.s.create_order(self.p, data)
        o = self.s.get(oid)
        disp = self.a.send(chat_id=self.cfg["dispatch_chat_id"], text=dispatch_text(o), buttons=dispatch_buttons(o))
        drv = None
        if self.cfg.get("drivers_chat_id"):
            drv = self.a.send(chat_id=self.cfg["drivers_chat_id"], text=driver_text(o), buttons=driver_buttons(o))
        self.s.set_refs(oid, disp_ref=disp, drv_ref=drv)
        return oid

    def refresh_cards(self, oid, drivers=True):
        o = self.s.get(oid)
        if o.get("disp_ref"):
            self.a.edit(self._ref(o["disp_ref"]), dispatch_text(o), dispatch_buttons(o))
        if drivers and o.get("drv_ref"):
            self.a.edit(self._ref(o["drv_ref"]), driver_text(o), driver_buttons(o))

    # --- кнопки ---
    def on_callback(self, ctx, user_id, user_name, payload):
        try:
            who, action, oid, *rest = payload.split(":")
            oid = int(oid)
        except ValueError:
            return self.a.answer(ctx, "Неизвестная кнопка")
        o = self.s.get(oid)
        if not o:
            return self.a.answer(ctx, "Заявка не найдена")
        handler = getattr(self, f"_{who}_{action}", None)
        if not handler:
            return self.a.answer(ctx, "Неизвестное действие")
        handler(ctx, o, str(user_id), user_name, rest)

    # Диспетчеры
    def _d_call(self, ctx, o, uid, name, rest):
        self.a.answer(ctx, f"Телефон клиента: {o['phone']}", alert=True)

    def _d_take(self, ctx, o, uid, name, rest):
        if self.s.transition(o["id"], [STATUS_NEW], STATUS_TAKEN, taker_id=uid, taker_name=name, taker_is_driver=0):
            self.a.answer(ctx, "Заявка ваша")
            self.close_driver_requests(o["id"], "Заявку взял диспетчер")
            self.refresh_cards(o["id"])
        else:
            cur = self.s.get(o["id"])
            self.a.answer(ctx, f"Уже занято: {status_line(cur)}")

    def _owner_or_admin(self, o, uid):
        return o.get("taker_id") == uid or self.is_admin(uid)

    def _d_go(self, ctx, o, uid, name, rest):
        if not self._owner_or_admin(o, uid):
            return self.a.answer(ctx, "Менять статус может только тот, кто взял заявку")
        if self.s.transition(o["id"], [STATUS_TAKEN], STATUS_ENROUTE):
            self.a.answer(ctx, "Статус: в пути")
            self.refresh_cards(o["id"], drivers=False)
        else:
            self.a.answer(ctx, "Статус уже изменился")

    def _d_done(self, ctx, o, uid, name, rest):
        if not self._owner_or_admin(o, uid):
            return self.a.answer(ctx, "Менять статус может только тот, кто взял заявку")
        if self.s.transition(o["id"], [STATUS_ENROUTE], STATUS_DONE):
            self.a.answer(ctx, "Заявка выполнена")
            self.refresh_cards(o["id"], drivers=False)
        else:
            self.a.answer(ctx, "Статус уже изменился")

    def _d_cancel(self, ctx, o, uid, name, rest):
        if o["status"] != STATUS_NEW and not self._owner_or_admin(o, uid):
            return self.a.answer(ctx, "Отменить взятую заявку может только тот, кто её взял, или админ")
        if self.s.transition(o["id"], [STATUS_NEW, STATUS_TAKEN, STATUS_ENROUTE], STATUS_CANCELLED, cancelled_by=name):
            self.a.answer(ctx, "Заявка отменена")
            self.close_driver_requests(o["id"], "Заявка отменена")
            self.refresh_cards(o["id"])
        else:
            self.a.answer(ctx, "Статус уже изменился")

    # Водители
    def _v_take(self, ctx, o, uid, name, rest):
        if o["status"] != STATUS_NEW:
            return self.a.answer(ctx, "Заявка уже недоступна")
        if not self.s.add_driver_request(o["id"], uid, name):
            return self.a.answer(ctx, "Запрос уже отправлен, ждите подтверждения")
        admin = self.cfg.get("admin_user_id")
        text = (
            f"🙋 Водитель {name} готов взять заявку №{o['id']}\n"
            f"{o['src']} → {o['dst']}, {o['price']} ₽"
        )
        buttons = [[("cb", "✅ Подтвердить", f"a:ok:{o['id']}:{uid}"), ("cb", "✖️ Отклонить", f"a:no:{o['id']}:{uid}")]]
        ref = self.a.send(user_id=admin, text=text, buttons=buttons)
        if ref:
            self.s.set_request_ref(o["id"], uid, ref)
            self.a.answer(ctx, "Запрос отправлен администратору")
        else:
            self.a.answer(ctx, "Не удалось связаться с администратором")

    # Администратор
    def _a_ok(self, ctx, o, uid, name, rest):
        if not self.is_admin(uid):
            return self.a.answer(ctx, "Только для администратора")
        driver_id = rest[0]
        req = next((r for r in self.s.requests_for(o["id"]) if r["driver_id"] == driver_id), None)
        if not req:
            return self.a.answer(ctx, "Запрос не найден")
        if not self.s.transition(o["id"], [STATUS_NEW], STATUS_TAKEN,
                                 taker_id=driver_id, taker_name=req["driver_name"], taker_is_driver=1):
            return self.a.answer(ctx, "Заявку уже взяли")
        self.s.set_request_status(o["id"], driver_id, "approved")
        o = self.s.get(o["id"])
        sent = self.a.send(
            user_id=driver_id,
            text="✅ Заявка ваша!\n\n" + order_body(o, with_phone=True) + "\n\nКарта: " + map_url(o),
        )
        note = "Подтверждено, номер отправлен водителю" if sent else \
            "Подтверждено, но водитель не открыл диалог с ботом — передайте номер вручную"
        self.a.answer(ctx, note)
        if req.get("admin_ref"):
            self.a.edit(self._ref(req["admin_ref"]),
                        f"✅ Заявка №{o['id']} отдана водителю {req['driver_name']}", [])
        self.close_driver_requests(o["id"], "Заявку отдали другому водителю")
        self.refresh_cards(o["id"])

    def _a_no(self, ctx, o, uid, name, rest):
        if not self.is_admin(uid):
            return self.a.answer(ctx, "Только для администратора")
        driver_id = rest[0]
        req = next((r for r in self.s.requests_for(o["id"]) if r["driver_id"] == driver_id), None)
        if not req or req["status"] != "pending":
            return self.a.answer(ctx, "Запрос уже обработан")
        self.s.set_request_status(o["id"], driver_id, "rejected")
        self.a.answer(ctx, "Отклонено")
        if req.get("admin_ref"):
            self.a.edit(self._ref(req["admin_ref"]),
                        f"✖️ Запрос водителя {req['driver_name']} на заявку №{o['id']} отклонён", [])
        self.a.send(user_id=driver_id, text=f"Администратор отклонил ваш запрос на заявку №{o['id']}.")

    def close_driver_requests(self, oid, reason):
        for r in self.s.requests_for(oid):
            if r["status"] == "pending":
                self.s.set_request_status(oid, r["driver_id"], "closed")
                if r.get("admin_ref"):
                    self.a.edit(self._ref(r["admin_ref"]),
                                f"Запрос водителя {r['driver_name']} на заявку №{oid}: {reason}", [])
