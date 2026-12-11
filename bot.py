"""Бот заказов: читает сообщения Эмиля в «Заказы ЦС Бектемир» и раскидывает их поставщикам.

Запускается по расписанию (GitHub Actions) около 17:00, кроме субботы, и работает,
пока заказ не раскидан: напоминает Эмилю, ждёт кнопок, слушает доп. заказы до 21:00.
Состояние (очередь, кто возил в прошлый раз, выученные названия) — в STATE_FILE.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

from catalog import CATEGORIES, ITEMS
from parser import fmt_qty, normalize, parse_message

TZ = timezone(timedelta(hours=5))   # Ташкент
WEEKDAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
WEEKDAYS_ON = ["понедельник", "вторник", "среду", "четверг", "пятницу", "субботу", "воскресенье"]
STATE_FILE = os.environ.get("STATE_FILE", "state/state.json")
MAX_REMINDERS = 6


# ---------------------------------------------------------------- Telegram
class Telegram:
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, **params):
        data = json.dumps(params).encode()
        req = urllib.request.Request(self.base + method, data=data,
                                     headers={"Content-Type": "application/json"})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    res = json.load(r)
                return res.get("result")
            except urllib.error.HTTPError as e:
                body = e.read().decode(errors="replace")
                if e.code == 429 and attempt < 2:
                    time.sleep(int(json.loads(body).get("parameters", {}).get("retry_after", 3)))
                    continue
                raise RuntimeError(f"{method}: HTTP {e.code} {body}") from None
            except urllib.error.URLError:
                if attempt == 2:
                    raise
                time.sleep(2)

    def send(self, chat_id, text, buttons=None, reply_to=None):
        params = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
        if buttons:
            params["reply_markup"] = {"inline_keyboard": buttons}
        if reply_to:
            params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        return self.call("sendMessage", **params)


# ---------------------------------------------------------------- Бот
class Bot:
    def __init__(self, tg, config, state):
        self.tg = tg
        self.cfg = config
        self.st = state
        self.owner = config.get("owner_id")
        self.test = config.get("test_mode", True)
        for k, v in {"offset": 0, "learned": {}, "last_supplier": {}, "orders": {},
                     "pending": {}, "known_chats": [], "next_pid": 1}.items():
            self.st.setdefault(k, v)

    # ----- служебное
    def cat(self, category):
        return self.cfg["categories"].get(category, {"mode": "manual", "suppliers": []})

    def supplier_name(self, category, idx):
        sup = self.cat(category)["suppliers"]
        return sup[idx]["name"] if idx is not None and idx < len(sup) else "?"

    def notify(self, text, buttons=None, reply_to=None):
        if not self.owner:
            print("[owner не задан]", text)
            return None
        return self.tg.send(self.owner, text, buttons, reply_to)

    def new_pid(self):
        pid = str(self.st["next_pid"])
        self.st["next_pid"] += 1
        return pid

    # ----- время
    def now(self):
        return time.time()

    def local(self, ts=None):
        return datetime.fromtimestamp(self.now() if ts is None else ts, TZ)

    def at(self, hhmm):
        """Сегодняшнее время «ЧЧ:ММ» по Ташкенту в секундах epoch."""
        h, m = map(int, hhmm.split(":"))
        return self.local().replace(hour=h, minute=m, second=0, microsecond=0).timestamp()

    # ----- главный цикл
    def run(self, once=False):
        """Работает с запуска (17:00) до тех пор, пока заказ не раскидан.

        once=True — один проход без ожидания (для проверки и ручного запуска).
        """
        today = self.local().date().isoformat()
        day = self.st.get("day") or {}
        if day.get("date") != today:
            day = {"date": today, "order": False, "no_order": False, "nudges": 0, "last_nudge": 0,
                   "nudge_msgs": [], "closed": False}
        self.st["day"] = day
        work_until = self.at(self.cfg.get("work_until", "21:00"))
        hard_stop = min(self.at(self.cfg.get("hard_stop", "22:30")),
                        self.now() + self.cfg.get("max_minutes", 340) * 60)
        first = True
        while True:
            self.poll(0 if (once or first) else 50)
            first = False
            self.nudge_emil()
            self.remind()
            save_state(self.st)
            if once:
                break
            finished = (day["order"] or day["no_order"]) and not self.st["pending"]
            if finished and self.now() >= work_until:
                what = "заказ раскидан" if day["order"] else "заказа сегодня нет"
                self.notify(f"✅ На сегодня всё: {what}. Выключаюсь {self.next_start()}.")
                break
            if self.now() >= hard_stop:
                self.shutdown_report()
                break
        self.cleanup()

    def poll(self, timeout):
        updates = self.tg.call("getUpdates", offset=self.st["offset"], timeout=timeout, limit=100,
                               allowed_updates=["message", "edited_message", "callback_query",
                                                "my_chat_member"]) or []
        if updates:
            print(f"Событий: {len(updates)}", flush=True)
        for upd in updates:
            try:
                self.handle(upd)
            except Exception as e:  # одно сломанное событие не должно останавливать бота
                print("Ошибка обработки", upd.get("update_id"), repr(e), file=sys.stderr)
                try:
                    self.notify(f"⚠️ Бот не смог обработать событие: {e!r}")
                except Exception:
                    pass
            self.st["offset"] = upd["update_id"] + 1
            save_state(self.st)
        if updates and len(updates) == 100:
            self.poll(0)

    def nudge_emil(self):
        """Нет заказа на завтра — напоминает Эмилю в группе каждые 30 минут."""
        day = self.st["day"]
        if day["order"] or day["no_order"] or not self.cfg.get("source_chat_id"):
            return
        if not (self.at(self.cfg.get("start_time", "17:00")) <= self.now()
                < self.at(self.cfg.get("work_until", "21:00"))):
            return
        every = self.cfg.get("nudge_minutes", 30) * 60
        if self.now() - day["last_nudge"] < every:
            return
        tomorrow = self.delivery_label(self.now())
        names = " ".join("@" + n.lstrip("@") for n in self.cfg.get("emil_usernames", []))
        text = self.cfg.get("nudge_text", "{emil}, добрый день! Заказа на завтра {date} пока нет. "
                                          "Пришлите, пожалуйста 🙏").format(emil=names, date=tomorrow)
        if day["nudges"]:
            text = "⏰ " + text
        if self.test:
            self.notify(f"🧪 ТЕСТ — в группу Эмиля ушло бы:\n\n{text}")
        else:
            sent = self.tg.send(self.cfg["source_chat_id"], text)
            if sent:
                day["nudge_msgs"].append(sent["message_id"])
        day["nudges"] += 1
        day["last_nudge"] = self.now()
        if day["nudges"] == 1:
            self.notify(f"📭 Заказа от Эмиля на {tomorrow} нет — написал ему в группу и буду "
                        f"напоминать каждые {every // 60} мин.",
                        [[{"text": "⏹ Заказа сегодня не будет", "callback_data": "noorder"}]])

    def next_start(self):
        tomorrow = self.local().date() + timedelta(days=1)
        start = self.cfg.get("start_time", "17:00")
        if tomorrow.weekday() == 5:          # суббота — выходной
            return f"до воскресенья {start}"
        return f"до завтра {start}"

    def shutdown_report(self):
        day = self.st["day"]
        lines = [f"🔌 Выключаюсь {self.next_start()}."]
        if not day["order"] and not day["no_order"]:
            lines.append("❗ Эмиль так и не прислал заказ.")
        if self.st["pending"]:
            lines.append(f"❗ Без решения осталось {len(self.st['pending'])} — закажите вручную:")
            for p in self.st["pending"].values():
                lines.append("\n" + (p.get("text") or p["u"]["line"]))
            self.st["pending"] = {}
        self.notify("\n".join(lines))

    def handle(self, upd):
        if "callback_query" in upd:
            return self.on_callback(upd["callback_query"])
        if "my_chat_member" in upd:
            return self.on_chat(upd["my_chat_member"]["chat"])
        msg = upd.get("message") or upd.get("edited_message")
        if not msg:
            return
        chat = msg["chat"]
        if chat["type"] == "private":
            return self.on_private(msg)
        self.on_chat(chat)
        if chat["id"] == self.cfg.get("source_chat_id") and self.is_emil(msg.get("from", {})):
            self.on_order(msg, edited="edited_message" in upd)

    def is_emil(self, user):
        names = [n.lower().lstrip("@") for n in self.cfg.get("emil_usernames", [])]
        return (user.get("username") or "").lower() in names or user.get("id") in self.cfg.get("emil_ids", [])

    def on_chat(self, chat):
        """Сообщает владельцу id новых групп — так их проще вписать в настройки."""
        if chat["type"] == "private" or chat["id"] in self.st["known_chats"] or not self.owner:
            return
        self.st["known_chats"].append(chat["id"])
        self.notify(f"ℹ️ Я в группе «{chat.get('title', '')}»\nid: {chat['id']}")

    def on_private(self, msg):
        uid = msg["from"]["id"]
        text = (msg.get("text") or "").strip()
        if not self.owner or uid != self.owner:
            self.tg.send(msg["chat"]["id"], f"Ваш Telegram id: {uid}")
            return
        if text.startswith("/status"):
            p = self.st["pending"]
            self.notify(f"Режим: {'🧪 тестовый' if self.test else '✅ рабочий'}\n"
                        f"Ждут решения: {len(p)}\n"
                        f"Курица в прошлый раз: {self.supplier_name('chicken', self.st['last_supplier'].get('chicken'))}\n"
                        f"Мясо в прошлый раз: {self.supplier_name('beef', self.st['last_supplier'].get('beef'))}")
        else:
            self.notify(f"Я на месте. Ваш id: {uid}. Команда /status — состояние.")

    # ----- заказ
    def delivery_label(self, ts):
        d = datetime.fromtimestamp(ts, TZ).date() + timedelta(days=1)
        return f"{d:%d.%m} ({WEEKDAYS[d.weekday()]})"

    @staticmethod
    def ship_date(when):
        return when.split()[0]          # «12.12 (сб)» → «12.12»

    def on_order(self, msg, edited):
        text = msg.get("text") or msg.get("caption") or ""
        base = self.local(msg["date"]).date()
        parsed = parse_message(text, self.st["learned"], base)
        parsed["stale"] = False
        parsed["base"] = base.isoformat()
        mid = str(msg["message_id"])
        if not parsed["items"] and not parsed["unknown"]:
            self.maybe_no_order(text, msg)
            return
        msg_day = self.local(msg["date"]).date().isoformat()
        if msg_day == self.st.get("day", {}).get("date"):
            self.st["day"]["order"] = True
        elif msg_day < self.local().date().isoformat() and not edited:
            parsed["stale"] = True     # вчерашнее сообщение: дата доставки, возможно, уже прошла
            parsed["comments"].insert(0, "(это сообщение пришло, когда бот был выключен — проверьте дату)")
        if edited and mid in self.st["orders"]:
            return self.on_edit(mid, parsed, msg)

        when = self.delivery_label(msg["date"])
        order = {"date": msg["date"], "items": parsed["items"], "sent": {}, "extra": parsed["extra"]}
        self.st["orders"][mid] = order
        report = []
        groups = {}                    # (категория, день) → позиции; другой день — отдельным сообщением
        for it in parsed["items"]:
            groups.setdefault((ITEMS[it["key"]][0], it.get("day")), []).append(it)
        for (category, day), items in groups.items():
            report.append(self.route(category, items, day, parsed["stale"], parsed["extra"], when, mid,
                                     base=base))
        for u in parsed["unknown"]:
            self.ask_unknown(u, parsed, when, mid)
            report.append(f"❓ Не понял строку: «{u['line']}» — спросил отдельно")
        head = f"📥 Заказ Эмиля на {when}" + (" (доп.)" if parsed["extra"] else "")
        if parsed["stale"]:
            head += "\n⚠️ Сообщение пришло, пока бот был выключен — ничего не отправлял без вас"
        elif any(it.get("day") for it in parsed["items"]):
            head += "\n📅 Часть позиций на другой день — их отправлю после вашего нажатия"
        body = "\n".join(r for r in report if r)
        if parsed["comments"]:
            body += "\n\n💬 Эмиль также пишет:\n" + "\n".join(f"— {c}" for c in parsed["comments"])
        self.notify(f"{head}\n\n{body}")

    NO_ORDER = ("не нужн", "не надо", "не будет", "не заказыва", "на завтра есть", "заказа нет",
                "не требуется")

    def maybe_no_order(self, text, msg):
        """«На завтра есть», «не нужно» после напоминания — значит, заказа не будет."""
        day = self.st.get("day") or {}
        low = text.lower()
        if day.get("nudges") and not day.get("order") and any(w in low for w in self.NO_ORDER):
            day["no_order"] = True
            self.notify(f"📭 Эмиль ответил: «{text.strip()[:200]}». Считаю, что заказа сегодня нет, "
                        f"напоминать больше не буду.")

    def fmt_line(self, it, original=False):
        if original:
            return it["line"]
        line = f"{ITEMS[it['key']][1]} - {fmt_qty(it['qty'], it['unit'])}"
        return line + (f" ({it['note']})" if it.get("note") else "")

    @staticmethod
    def day_words(day, base):
        """«завтра 13.12», «среду 16.12», «сегодня 12.12»; None — если день не понять."""
        if day is None:
            return None
        if day == "?":
            return None
        d = date.fromisoformat(day)
        if base and d == base:
            return f"сегодня {d:%d.%m}"
        return f"{WEEKDAYS_ON[d.weekday()]} {d:%d.%m}"

    def supplier_text(self, lines, extra, when, header=None, day=None, stale=False, base=None):
        """Заголовок с датой отгрузки: «На завтра 12.12 в Бектемир :», «На среду 16.12 в Бектемир :»."""
        if not header:
            if stale or day == "?":   # день не понять — дату не пишем, строки Эмиля идут как есть
                header = "Заказ в Бектемир :"
            else:
                target = f"завтра {self.ship_date(when)}" if day is None else self.day_words(day, base)
                header = ("Доп. заказ на " if extra else "На ") + target + " в Бектемир :"
                if not extra:
                    header = header[0].upper() + header[1:]
        return header + "\n\n" + "\n".join(lines)

    def route(self, category, items, day, stale, extra, when, mid, header=None, reason=None, base=None):
        """Отправляет сам или создаёт вопрос владельцу. Возвращает строку для отчёта."""
        cfg = self.cat(category)
        title = CATEGORIES[category]
        warn = stale or day is not None
        lines = [self.fmt_line(it, original=(stale or day == "?")) for it in items]
        text = self.supplier_text(lines, extra, when, header, day, stale, base)
        target = self.day_words(day, base)
        if target:
            when = target
        sups = cfg.get("suppliers", [])
        checks = [it.get("alert") or f"⚠️ пометка: {it['line']}" for it in items if it.get("check")]
        if cfg.get("mode") == "manual" or not sups or not any(s.get("chat_id") for s in sups):
            name = sups[0]["name"] if sups else "поставщику"
            self.notify(f"{title}: группы с поставщиком нет. Перешлите {name} вручную:\n\n{text}")
            return f"{title}: переслать вручную ({name})"
        if cfg["mode"] == "auto" and not warn and not checks and not reason:
            self.deliver(category, 0, text, mid)
            return f"✅ {title} → {sups[0]['name']} ({len(items)} поз.)"
        why = reason or ("⚠️ сообщение пришло, пока бот был выключен" if stale else
                         "📅 день не понять — проверьте дату" if day == "?" else
                         f"📅 на {target}" if day else
                         "\n".join(checks) if checks else "")
        if day and checks:
            why += "\n" + "\n".join(checks)
        self.ask_supplier(category, text, when, mid, why)
        return f"⏳ {title}: ждёт вашего выбора"

    def ask_supplier(self, category, text, when, mid, why="", prefer=None):
        cfg = self.cat(category)
        sups = cfg["suppliers"]
        last = self.st["last_supplier"].get(category)
        pid = self.new_pid()
        star = prefer
        if star is None and cfg["mode"] == "rotate" and len(sups) > 1:
            star = 0 if last is None else (last + 1) % len(sups)
        buttons, row = [], []
        for i, s in enumerate(sups):
            if not s.get("chat_id"):
                continue
            label = s["name"]
            if i == star:
                label = "⭐ " + label
            elif cfg["mode"] == "choose" and i == last:
                label += " (прошлый)"
            row.append({"text": label, "callback_data": f"{pid}:{i}"})
            if len(row) == 2:
                buttons.append(row)
                row = []
        if row:
            buttons.append(row)
        buttons.append([{"text": "✖️ Пропустить", "callback_data": f"{pid}:s"}])
        info = [f"{CATEGORIES[category]} — заказ на {when}"]
        if why:
            info.append(why)
        if last is not None:
            info.append(f"В прошлый раз: {self.supplier_name(category, last)}")
        if star is not None:
            info.append(f"⭐ {'тот же поставщик' if prefer is not None else 'по очереди'}: {sups[star]['name']}")
        body = "\n".join(info) + "\n\nТекст для поставщика:\n" + text
        sent = self.notify(body, buttons)
        self.st["pending"][pid] = {"kind": "supplier", "category": category, "text": text, "mid": mid,
                                   "body": body, "owner_msg": sent and sent["message_id"],
                                   "created": self.now(), "reminded": self.now(), "reminders": 0}

    def ask_unknown(self, u, parsed, when, mid):
        pid = self.new_pid()
        cands = u["candidates"][:4]
        buttons = [[{"text": ITEMS[k][1], "callback_data": f"{pid}:k:{k}"}] for k in cands]
        buttons.append([{"text": "✖️ Пропустить", "callback_data": f"{pid}:s"}])
        body = (f"❓ Не понял строку из заказа на {when}:\n«{u['line']}»\n\n"
                f"Что это? Выберите — я запомню и в следующий раз пойму сам. "
                f"Если позиции нет в списке, нажмите «Пропустить» и закажите её вручную.")
        sent = self.notify(body, buttons)
        self.st["pending"][pid] = {"kind": "unknown", "u": u, "stale": parsed.get("stale", False),
                                   "base": parsed.get("base"),
                                   "extra": parsed["extra"], "when": when, "mid": mid, "body": body,
                                   "owner_msg": sent and sent["message_id"],
                                   "created": self.now(), "reminded": self.now(), "reminders": 0}

    def deliver(self, category, idx, text, mid):
        sup = self.cat(category)["suppliers"][idx]
        if self.test:
            self.notify(f"🧪 ТЕСТ — это ушло бы в группу «{sup['name']}»:\n\n{text}")
        else:
            self.tg.send(sup["chat_id"], text)
        if category in ("chicken", "beef") or len(self.cat(category)["suppliers"]) > 1:
            self.st["last_supplier"][category] = idx
        order = self.st["orders"].get(mid)
        if order is not None:
            order["sent"][category] = idx

    # ----- правка сообщения Эмилем
    def on_edit(self, mid, parsed, msg):
        order = self.st["orders"][mid]
        old = {it["key"]: it for it in order["items"]}
        new = {it["key"]: it for it in parsed["items"]}
        changes = {}
        for key in set(old) | set(new):
            a, b = old.get(key), new.get(key)
            if a and b and (a["qty"], a["unit"]) == (b["qty"], b["unit"]):
                continue
            title = ITEMS[key][1]
            if a and b:
                line = f"{title} - {fmt_qty(b['qty'], b['unit'])} (было {fmt_qty(a['qty'], a['unit'])})"
            elif b:
                line = f"{title} - {fmt_qty(b['qty'], b['unit'])} (добавлено)"
            else:
                line = f"{title} - отменить ({fmt_qty(a['qty'], a['unit'])} не нужно)"
            changes.setdefault(ITEMS[key][0], []).append(line)
        order["items"] = parsed["items"]
        when = self.delivery_label(order["date"])
        if not changes and not parsed["unknown"]:
            return
        self.notify(f"✏️ Эмиль изменил заказ на {when}.")
        for category, lines in changes.items():
            text = self.supplier_text(lines, False, when,
                                      header=f"Исправление к заказу на {self.ship_date(when)} в Бектемир :")
            prev = order["sent"].get(category)
            why = "✏️ Исправление" + (f" (заказ уходил: {self.supplier_name(category, prev)})"
                                      if prev is not None else " (заказ ещё не отправлялся)")
            if self.cat(category).get("mode") == "manual":
                self.notify(f"{CATEGORIES[category]}: перешлите вручную:\n\n{text}")
            else:
                self.ask_supplier(category, text, when, mid, why, prefer=prev)
        for u in parsed["unknown"]:
            self.ask_unknown(u, parsed, when, mid)

    # ----- кнопки
    def on_callback(self, cq):
        try:
            self.tg.call("answerCallbackQuery", callback_query_id=cq["id"])
        except Exception:
            pass   # кнопку могли нажать давно — Telegram уже не принимает ответ, это не страшно
        if cq["from"]["id"] != self.owner:
            return
        if cq.get("data") == "noorder":
            self.st.setdefault("day", {})["no_order"] = True
            self.notify("⏹ Понял, сегодня Эмилю больше не напоминаю.")
            return
        pid, _, choice = cq.get("data", "").partition(":")
        p = self.st["pending"].pop(pid, None)
        if not p:
            return
        if choice == "s":
            result = "✖️ Пропущено"
        elif p["kind"] == "supplier":
            idx = int(choice)
            self.deliver(p["category"], idx, p["text"], p["mid"])
            result = f"✅ Отправлено → {self.supplier_name(p['category'], idx)}"
        else:
            key = choice.split(":", 1)[1]
            u = p["u"]
            self.st["learned"][u["name"]] = key
            item = {"key": key, "qty": u["qty"], "unit": u["unit"], "note": u.get("note", ""),
                    "line": u["line"], "check": False, "day": u.get("day")}
            order = self.st["orders"].get(p["mid"])
            if order is not None:
                order["items"].append(item)
            base = date.fromisoformat(p["base"]) if p.get("base") else None
            rep = self.route(ITEMS[key][0], [item], u.get("day"), p.get("stale", False), p["extra"],
                             p["when"], p["mid"], base=base)
            result = f"📚 Запомнил: «{u['name']}» = {ITEMS[key][1]}\n{rep}"
        if p.get("owner_msg"):
            try:
                self.tg.call("editMessageText", chat_id=self.owner, message_id=p["owner_msg"],
                             text=f"{p['body']}\n\n{result}")
            except Exception:
                self.notify(result)

    # ----- напоминания и уборка
    def remind(self):
        every = self.cfg.get("reminder_minutes", 30) * 60
        now = self.now()
        due = [p for p in self.st["pending"].values()
               if now - p["reminded"] >= every and p["reminders"] < MAX_REMINDERS]
        if not due:
            return
        self.notify(f"⏰ Ждут вашего выбора: {len(self.st['pending'])}. Первый — выше 👆",
                    reply_to=min(due, key=lambda p: p["created"]).get("owner_msg"))
        for p in due:
            p["reminded"] = now
            p["reminders"] += 1

    def cleanup(self):
        limit = self.now() - 4 * 86400
        self.st["orders"] = {k: v for k, v in self.st["orders"].items() if v["date"] > limit}
        self.st["pending"] = {k: v for k, v in self.st["pending"].items() if v["created"] > limit}


# ---------------------------------------------------------------- запуск
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE) or ".", exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_FILE)


def load_config():
    raw = os.environ.get("CONFIG_JSON")
    if raw:
        return json.loads(raw)
    with open(os.environ.get("CONFIG_FILE", "config.json"), encoding="utf-8") as f:
        return json.load(f)


def main():
    token = os.environ.get("BOT_TOKEN")
    if not token:
        sys.exit("Не задан BOT_TOKEN")
    state = load_state()
    tg = Telegram(token)
    me = tg.call("getMe") or {}
    hook = (tg.call("getWebhookInfo") or {}).get("url")
    print(f"Бот: @{me.get('username')}, вебхук: {hook or 'нет'}, offset: {state.get('offset', 0)}", flush=True)
    bot = Bot(tg, load_config(), state)
    bot.run(once=os.environ.get("RUN_ONCE") == "1")
    save_state(state)


if __name__ == "__main__":
    main()
