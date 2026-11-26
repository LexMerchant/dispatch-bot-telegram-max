"""Запуск: python run.py  (на Windows можно: py run.py)"""

import json
import os
import sys
import threading

from adapters import MaxAdapter, TelegramAdapter
from core import Dispatcher, Storage

HERE = os.path.dirname(os.path.abspath(__file__))


def main():
    cfg_path = os.path.join(HERE, "config.json")
    if not os.path.exists(cfg_path):
        print("Нет файла config.json. Скопируйте config.example.json в config.json и впишите токены.")
        sys.exit(1)
    with open(cfg_path, encoding="utf-8") as f:
        cfg = json.load(f)

    storage = Storage(os.path.join(HERE, "orders.db"))
    threads = []

    tg = cfg.get("telegram", {})
    if tg.get("enabled") and tg.get("token"):
        d = Dispatcher("telegram", TelegramAdapter(tg["token"]), tg, storage)
        threads.append(threading.Thread(target=d.a.run, args=(d,), daemon=True))

    mx = cfg.get("max", {})
    if mx.get("enabled") and mx.get("token"):
        adapter = MaxAdapter(mx["token"], mx.get("api_url") or "https://platform-api.max.ru", mx.get("ca_file") or "")
        d = Dispatcher("max", adapter, mx, storage)
        threads.append(threading.Thread(target=d.a.run, args=(d,), daemon=True))

    if not threads:
        print("В config.json не включён ни один мессенджер (enabled: true + token).")
        sys.exit(1)

    for t in threads:
        t.start()
    print("Остановить бота: Ctrl+C")
    try:
        for t in threads:
            t.join()
    except KeyboardInterrupt:
        print("\nБот остановлен.")


if __name__ == "__main__":
    main()
