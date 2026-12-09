#!/usr/bin/env python3
"""Telegram-бот старосты группы 658304.

Регистрация по ФИО, подгруппа, ежедневная перекличка, локальные
уважительные/неуважительные пропуски и выгрузка пропусков в ИИС.

Только stdlib.  Секреты — в .env (chmod 600), не в репозитории.
"""

from __future__ import annotations

import difflib
import faulthandler
import json
import logging
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from db import Db, normalize_fio
import texts
from iis import IisAuthError, IisClient, IisError

ROOT = Path(__file__).resolve().parent
ENV_FILE = ROOT / ".env"
LOG = logging.getLogger("starosta")


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


@dataclass(frozen=True)
class Config:
    token: str
    group_chat_id: int
    group_thread_id: int
    owner_id: int
    headman_fio: str
    group_name: str
    iis_login: str
    iis_password: str
    iis_write: bool
    push_cooldown_min: int
    daily_hour: int
    daily_minute: int
    nudge_hour: int
    nudge_minute: int
    nudge_max: int
    end_hour: int
    end_minute: int
    timezone: str

    @classmethod
    def from_env(cls) -> "Config":
        def env(name: str, default: str = "") -> str:
            return os.environ.get(name, default)

        return cls(
            token=env("BOT_TOKEN"),
            group_chat_id=int(env("GROUP_CHAT_ID", "0") or 0),
            group_thread_id=int(env("GROUP_THREAD_ID", "0") or 0),
            owner_id=int(env("OWNER_TELEGRAM_ID", "0") or 0),
            headman_fio=env("HEADMAN_FIO", "Дерновский Арсений Павлович"),
            group_name=env("GROUP_NAME", "658304"),
            iis_login=env("IIS_LOGIN"),
            iis_password=env("IIS_PASSWORD"),
            iis_write=env("IIS_WRITE", "0").strip() in {"1", "true", "yes"},
            push_cooldown_min=int(env("PUSH_COOLDOWN_MIN", "10") or 10),
            daily_hour=int(env("DAILY_HOUR", "8") or 8),
            daily_minute=int(env("DAILY_MINUTE", "10") or 10),
            nudge_hour=int(env("NUDGE_HOUR", "11") or 11),
            nudge_minute=int(env("NUDGE_MINUTE", "30") or 30),
            nudge_max=int(env("NUDGE_MAX", "4") or 4),
            end_hour=int(env("END_HOUR", "15") or 15),
            end_minute=int(env("END_MINUTE", "0") or 0),
            timezone=env("TZ", "Europe/Minsk"),
        )


class Tg:
    def __init__(self, token: str) -> None:
        self.token = token
        self.base = f"https://api.telegram.org/bot{token}/"

    def call(self, method: str, **params):
        data = json.dumps(params, ensure_ascii=False).encode("utf-8")
        last_error: Exception | None = None
        for attempt in range(4):
            req = urllib.request.Request(
                self.base + method,
                data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=35) as res:
                    payload = json.loads(res.read().decode("utf-8", "replace"))
                break
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", "replace")
                last_error = RuntimeError(f"Telegram HTTP {exc.code}: {body[:300]}")
                if exc.code == 429 or 500 <= exc.code < 600:
                    time.sleep(min(2 ** attempt, 8))
                    continue
                raise last_error from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt < 3:
                    time.sleep(min(2 ** attempt, 8))
                    continue
                raise RuntimeError(f"Telegram network: {exc}") from exc
        else:
            raise RuntimeError(f"Telegram: {last_error}")
        if not payload.get("ok"):
            raise RuntimeError(f"Telegram: {payload.get('description', payload)}")
        return payload.get("result")

    def get_updates(self, offset: int):
        return self.call(
            "getUpdates",
            offset=offset,
            timeout=20,
            allowed_updates=["message", "callback_query", "my_chat_member"],
        )

    def send(self, chat_id: int, text: str, reply_markup: dict | None = None,
             thread_id: int = 0):
        params = {"chat_id": chat_id, "text": text[:4000]}
        if reply_markup:
            params["reply_markup"] = reply_markup
        if thread_id:
            params["message_thread_id"] = thread_id
        return self.call("sendMessage", **params)

    def delete(self, chat_id: int, message_id: int) -> None:
        try:
            self.call("deleteMessage", chat_id=chat_id, message_id=message_id)
        except RuntimeError:
            pass

    def answer(self, callback_id: str, text: str = "", alert: bool = False) -> None:
        self.call("answerCallbackQuery", callback_query_id=callback_id,
                  text=text[:200], show_alert=alert)


def keyboard(rows: list[list[tuple[str, str]]]) -> dict:
    return {"inline_keyboard": [[
        {"text": label, "callback_data": data} for label, data in row
    ] for row in rows]}


def reply_keyboard(rows: list[list[str]], placeholder: str = "Выбери действие") -> dict:
    return {
        "keyboard": [[{"text": label} for label in row] for row in rows],
        "resize_keyboard": True,
        "is_persistent": True,
        "input_field_placeholder": placeholder,
    }


def short(fio: str) -> str:
    parts = fio.split()
    if len(parts) >= 3:
        return f"{parts[0]} {parts[1][0]}.{parts[2][0]}."
    return fio


def sd_notify(state: str) -> None:
    """Minimal sd_notify without systemd-python (READY=1 / WATCHDOG=1)."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        sock.connect(address)
        sock.sendall(state.encode("utf-8"))
        sock.close()
    except OSError:
        pass


def parse_day(value: str) -> str | None:
    value = value.strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y"):
        try:
            return datetime.strptime(value, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def today_iso(tz: str) -> str:
    return datetime.now(ZoneInfo(tz)).date().isoformat()


def lesson_clock(les) -> str:
    try:
        start = str(les["start_time"] or "")
        end = str(les["end_time"] or "")
    except (KeyError, IndexError):
        return ""
    if not start:
        return ""
    return f"{start}–{end} " if end else f"{start} "


def pretty_day(value: str) -> str:
    try:
        d = datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return value
    months = ("января", "февраля", "марта", "апреля", "мая", "июня",
              "июля", "августа", "сентября", "октября", "ноября", "декабря")
    weekdays = ("понедельник", "вторник", "среда", "четверг",
                "пятница", "суббота", "воскресенье")
    return f"{d.day} {months[d.month - 1]} {d.year}, {weekdays[d.weekday()]}"


def is_regular_lesson(les) -> bool:
    """True for ЛК/ПЗ/ЛР; exams and credits are not daily attendance."""
    text = f"{les['lesson_type']} {les['subject']}".lower().replace("ё", "е")
    return not any(word in text for word in ("экзам", "зачет", "зач.", "экз."))


class Bot:
    def __init__(self, cfg: Config, db: Db) -> None:
        self.cfg = cfg
        self.db = db
        self.tg = Tg(cfg.token)
        self.username = ""
        self.offset = 0
        self.tz = ZoneInfo(cfg.timezone)
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="iis")
        self.update_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="tg")
        self.user_locks: dict[int, threading.Lock] = {}

    # ---- login / registration --------------------------------------------
    def student(self, tg_id: int):
        return self.db.student_by_telegram(tg_id)

    def is_owner(self, tg_id: int) -> bool:
        if self.cfg.owner_id and tg_id == self.cfg.owner_id:
            return True
        st = self.student(tg_id)
        return bool(st and st["role"] == "starosta")

    def reg_code_state(self) -> tuple[str, datetime | None]:
        code = self.db.setting("reg_code")
        raw = self.db.setting("reg_code_until")
        until = None
        if raw:
            try:
                until = datetime.fromisoformat(raw)
            except ValueError:
                until = None
        return code, until

    def registration_open(self) -> bool:
        code, until = self.reg_code_state()
        return bool(code and until and datetime.now(self.tz) <= until)

    def make_reg_code(self) -> tuple[str, datetime]:
        code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
        until = datetime.now(self.tz) + timedelta(hours=72)
        self.db.set_setting("reg_code", code)
        self.db.set_setting("reg_code_until", until.isoformat(timespec="seconds"))
        return code, until

    def registration_code(self, tg_id: int, arg: str = "") -> None:
        if not self.require_owner(tg_id):
            return
        if arg.strip().lower() in {"off", "стоп", "0"}:
            self.db.set_setting("reg_code", "")
            self.db.set_setting("reg_code_until", "")
            self.tg.send(tg_id, "Регистрация закрыта.")
            return
        code, until = self.make_reg_code()
        self.tg.send(
            tg_id,
            f"Код регистрации: {code}\nДействует до {until.strftime('%d.%m.%Y %H:%M')} (72 часа).\n"
            "Передай его группе. После срока код не работает.",
        )

    def require_owner(self, tg_id: int) -> bool:
        if self.is_owner(tg_id):
            return True
        self.tg.send(tg_id, "Это команда старосты.")
        return False

    def start(self, msg: dict) -> None:
        tg_id = int(msg["from"]["id"])
        chat_id = int(msg["chat"]["id"])
        if chat_id != tg_id:
            self.tg.send(chat_id, f"Напиши мне в личку: @{self.username} и нажми /start.")
            return
        self.db.clear_state(tg_id)
        st = self.student(tg_id)
        if st:
            self.tg.send(tg_id, self.card(st))
            self.main_menu(tg_id)
            return
        if tg_id == self.cfg.owner_id:
            self.db.set_state(tg_id, "reg_pick")
            self.send_picker(tg_id, 0)
            return
        if not self.registration_open():
            self.tg.send(tg_id, "Регистрация закрыта. Попроси старосту выдать новый код.")
            return
        self.db.set_state(tg_id, "reg_code")
        code, until = self.reg_code_state()
        when = until.strftime("%d.%m.%Y %H:%M") if until else "—"
        self.tg.send(tg_id, f"Введи код регистрации (действует до {when}):")

    def send_picker(self, tg_id: int, page: int = 0) -> None:
        roster = [r for r in self.db.roster() if not r["telegram_id"]]
        if not roster:
            self.tg.send(tg_id, "Свободных студентов в списке нет: все уже зарегистрированы.")
            return
        per_page = 10
        pages = (len(roster) + per_page - 1) // per_page
        page = max(0, min(page, pages - 1))
        chunk = roster[page * per_page:(page + 1) * per_page]
        rows = [[(short(r["fio"]), f"pick:{r['student_id']}")] for r in chunk]
        nav = []
        if page > 0:
            nav.append(("←", f"page:{page - 1}"))
        nav.append((f"{page + 1}/{pages}", "noop"))
        if page + 1 < pages:
            nav.append(("→", f"page:{page + 1}"))
        rows.append(nav)
        self.tg.send(
            tg_id,
            "Выбери себя из списка группы:",
            keyboard(rows),
        )

    def card(self, st) -> str:
        role = "староста" if st["role"] == "starosta" else "студент"
        sg = st["subgroup"] if st["subgroup"] else "не указана"
        return f"{st['fio']}\n{role}, подгруппа: {sg}"

    def undo_menu(self, tg_id: int) -> None:
        ok, msg = self.undo_last(tg_id)
        self.tg.send(tg_id, msg)

    def main_menu(self, tg_id: int) -> None:
        st = self.student(tg_id)
        if not st:
            return
        if st["role"] == "starosta" or self.is_owner(tg_id):
            rows = [
                ["📊 Сводка", "🔄 Расписание"],
                ["📚 Темы", "🏆 Статистика"],
                ["👥 Группа", "🧾 Справки"],
                ["👥 Друзья", "✉️ Написать"],
                ["📅 Мои пары", "📄 Моя справка"],
                ["ℹ️ Помощь"],
            ]
        else:
            rows = [
                ["📅 Мои пары", "✅ Отметиться"],
                ["↩️ Отменить", "⚙️ Подгруппа"],
                ["👥 Друзья", "📄 Моя справка"],
                ["ℹ️ Помощь"],
            ]
        self.tg.send(tg_id, "Меню всегда внизу. Команды тоже работают.", reply_keyboard(rows))

    def group_info(self, tg_id: int) -> None:
        if not self.require_owner(tg_id):
            return
        rows = self.db.roster()
        by: dict[int, list[str]] = {}
        for st in rows:
            sg = int(st["subgroup"] or 0)
            by.setdefault(sg, []).append(short(st["fio"]))
        lines = [f"Активных: {len(rows)}"]
        for sg in sorted(by):
            lines.append(f"Подгруппа {sg or '—'}: {len(by[sg])}")
        self.tg.send(tg_id, "\n".join(lines))

    def dm_menu(self, tg_id: int, page: int = 0) -> None:
        if not self.require_owner(tg_id):
            return
        people = [st for st in self.db.roster() if st["telegram_id"]]
        if not people:
            self.tg.send(tg_id, "Пока никто не зарегистрирован — писать некому.")
            return
        per_page = 10
        pages = (len(people) + per_page - 1) // per_page
        page = max(0, min(page, pages - 1))
        chunk = people[page * per_page:(page + 1) * per_page]
        rows = [[(short(st["fio"]), f"dm:{st['student_id']}")] for st in chunk]
        nav = []
        if page > 0:
            nav.append(("←", f"dmpage:{page - 1}"))
        nav.append((f"{page + 1}/{pages}", "noop"))
        if page + 1 < pages:
            nav.append(("→", f"dmpage:{page + 1}"))
        rows.append(nav)
        self.tg.send(tg_id, "Кому написать лично?", keyboard(rows))

    def dm_start(self, tg_id: int, student_id: int) -> None:
        if not self.require_owner(tg_id):
            return
        st = self.db.student_by_id(student_id)
        if not st or not st["active"]:
            self.tg.send(tg_id, "Студент не найден.")
            return
        if not st["telegram_id"]:
            self.tg.send(tg_id, f"{st['fio']} ещё не зарегистрирован в боте.")
            return
        self.db.set_state(tg_id, "dm_text", {"student_id": student_id})
        self.tg.send(
            tg_id,
            f"Сообщение для {st['fio']}.\nНапиши текст одним сообщением.",
        )

    def send_dm(self, tg_id: int, student_id: int, text: str) -> None:
        st = self.db.student_by_id(student_id)
        if not st or not st["telegram_id"]:
            self.tg.send(tg_id, "Получатель не найден или не зарегистрирован.")
            return
        text = text.strip()
        if not text:
            self.tg.send(tg_id, "Пустое сообщение — отмена.")
            return
        try:
            self.tg.send(
                int(st["telegram_id"]),
                f"Сообщение от старосты:\n\n{text[:3500]}",
            )
            self.db.audit(tg_id, "dm", {"target": student_id, "len": len(text)})
            self.tg.send(tg_id, f"Отправлено: {st['fio']}.")
        except RuntimeError as exc:
            self.tg.send(tg_id, f"Не отправлено: {exc}")

    def friends_menu(self, tg_id: int) -> None:
        st = self.student(tg_id)
        if not st:
            self.tg.send(tg_id, "Сначала регистрация: /start")
            return
        sid = int(st["student_id"])
        friends = self.db.friends(sid)
        incoming = self.db.pending_in(sid)
        outgoing = self.db.pending_out(sid)
        lines = [f"👥 Друзья · {len(friends)}"]
        rows = []
        if incoming:
            lines.append("Заявки:")
            for other in incoming:
                lines.append(f"— {other['fio']}")
                rows.append([
                    ("Принять", f"facc:{other['student_id']}"),
                    ("Отклонить", f"fdec:{other['student_id']}"),
                ])
        if friends:
            lines.append("✅ имя — отметить, 🗑 — удалить.")
            for other in friends:
                rows.append([
                    (f"✅ {other['fio']}", f"fmark:{other['student_id']}"),
                    ("🗑", f"fdel:{other['student_id']}"),
                ])
        else:
            lines.append("Пока никого. Добавь друга по фамилии.")
        if outgoing:
            lines.append("Ждут ответа: " + ", ".join(short(x["fio"]) for x in outgoing))
        rows.append([("➕ Добавить друга", "fadd:0")])
        self.tg.send(tg_id, "\n".join(lines), keyboard(rows))

    def friend_add_menu(self, tg_id: int, page: int = 0) -> None:
        st = self.student(tg_id)
        if not st:
            self.tg.send(tg_id, "Сначала регистрация: /start")
            return
        sid = int(st["student_id"])
        blocked = {int(x["student_id"]) for x in self.db.friends(sid)}
        blocked |= {int(x["student_id"]) for x in self.db.pending_in(sid)}
        blocked |= {int(x["student_id"]) for x in self.db.pending_out(sid)}
        people = [p for p in self.db.roster()
                  if int(p["student_id"]) != sid
                  and int(p["student_id"]) not in blocked]
        if not people:
            self.tg.send(tg_id, "Некого добавлять: все уже в друзьях или без бота.")
            return
        per_page = 15
        pages = (len(people) + per_page - 1) // per_page
        page = max(0, min(page, pages - 1))
        chunk = people[page * per_page:(page + 1) * per_page]
        rows = []
        for p in chunk:
            label = p["fio"] if p["telegram_id"] else p["fio"] + " · не в боте"
            rows.append([(label, f"freq:{p['student_id']}")])
        nav = []
        if page > 0:
            nav.append(("←", f"fapage:{page - 1}"))
        nav.append((f"{page + 1}/{pages}", "noop"))
        if page + 1 < pages:
            nav.append(("→", f"fapage:{page + 1}"))
        rows.append(nav)
        shown_from = page * per_page + 1
        shown_to = min(len(people), (page + 1) * per_page)
        self.tg.send(
            tg_id,
            f"Кому отправить заявку? Всего в списке: {len(people)}.\n"
            f"Стр. {page + 1}/{pages}: {shown_from}–{shown_to}.\n"
            "Заявку можно отправить только тем, кто уже в боте.",
            keyboard(rows),
        )

    def friend_request(self, tg_id: int, target_id: int) -> None:
        actor = self.student(tg_id)
        target = self.db.student_by_id(target_id)
        if not target["telegram_id"]:
            self.tg.send(
                tg_id,
                f"{target['fio']} ещё не в боте. Заявку отправить нельзя — пусть сначала откроет /start.",
            )
            return
        status = self.db.friend_request(int(actor["student_id"]), target_id)
        if status == "already":
            self.tg.send(tg_id, "Вы уже друзья.")
            return
        if status == "pending":
            self.tg.send(tg_id, "Заявка уже отправлена или ждёт ответа.")
            return
        self.db.audit(tg_id, "friend_request", {"target": target_id})
        try:
            self.tg.send(
                int(target["telegram_id"]),
                f"Заявка в друзья от {actor['fio']}.",
                keyboard([[("Принять", f"facc:{actor['student_id']}"),
                           ("Отклонить", f"fdec:{actor['student_id']}")]]),
            )
            self.tg.send(tg_id, f"Заявка отправлена: {target['fio']}.")
        except RuntimeError as exc:
            self.tg.send(tg_id, f"Не отправлено: {exc}")

    def friend_accept(self, tg_id: int, requester_id: int) -> None:
        st = self.student(tg_id)
        if not st:
            return
        if self.db.friend_accept(requester_id, int(st["student_id"])):
            self.db.audit(tg_id, "friend_accept", {"requester": requester_id})
            self.tg.send(tg_id, "Заявка принята.")
            other = self.db.student_by_id(requester_id)
            if other and other["telegram_id"]:
                try:
                    self.tg.send(int(other["telegram_id"]), f"{st['fio']} принял заявку в друзья.")
                except RuntimeError:
                    pass
        else:
            self.tg.send(tg_id, "Заявка уже неактуальна.")

    def friend_decline(self, tg_id: int, requester_id: int) -> None:
        st = self.student(tg_id)
        if not st:
            return
        self.db.friend_decline(requester_id, int(st["student_id"]))
        self.tg.send(tg_id, "Заявка отклонена.")

    def friend_remove_prompt(self, tg_id: int, target_id: int) -> None:
        actor = self.student(tg_id)
        target = self.db.student_by_id(target_id)
        if not actor or not target or not self.db.are_friends(int(actor["student_id"]), target_id):
            self.tg.send(tg_id, "Это не друг.")
            return
        self.tg.send(
            tg_id,
            f"Удалить {target['fio']} из друзей?",
            keyboard([[("Да, удалить", f"fdel2:{target_id}"), ("Отмена", "noop")]]),
        )

    def friend_remove(self, tg_id: int, target_id: int) -> None:
        actor = self.student(tg_id)
        target = self.db.student_by_id(target_id)
        if not actor or not target:
            self.tg.send(tg_id, "Не нашёл студента.")
            return
        if not self.db.friend_remove(int(actor["student_id"]), target_id):
            self.tg.send(tg_id, "Это не друг.")
            return
        self.db.audit(tg_id, "friend_remove", {"target": target_id})
        self.tg.send(tg_id, f"Удалил из друзей: {target['fio']}.")
        if target["telegram_id"] and int(target["telegram_id"]) != tg_id:
            try:
                self.tg.send(
                    int(target["telegram_id"]),
                    f"{actor['fio']} удалил тебя из друзей.",
                )
            except RuntimeError:
                pass

    def friend_mark_menu(self, tg_id: int, target_id: int) -> None:
        actor = self.student(tg_id)
        target = self.db.student_by_id(target_id)
        if not actor or not target:
            self.tg.send(tg_id, "Не нашёл студента.")
            return
        if not self.db.are_friends(int(actor["student_id"]), target_id):
            self.tg.send(tg_id, "Отмечать можно только друзей.")
            return
        lessons = self.lessons_for_student(target, today_iso(self.cfg.timezone))
        if not lessons:
            self.tg.send(tg_id, f"У {target['fio']} сегодня нет пар.")
            return
        lines = [f"{target['fio']}, {pretty_day(today_iso(self.cfg.timezone))}:"]
        for i, les in enumerate(lessons, 1):
            lines.append(f"{i}. {lesson_clock(les)}{les['subject']} {les['lesson_type']} ({les['hours']} ч)")
        rows = [[("✅ На всех", f"fall:{target_id}:p"),
                 ("❌ Нет", f"fall:{target_id}:n")],
                [("Нет: уваж.", f"fall:{target_id}:r"),
                 ("Подробнее", f"fdetail:{target_id}")]]
        self.tg.send(tg_id, "\n".join(lines), keyboard(rows))

    def friend_mark_all(self, tg_id: int, target_id: int, status: str) -> None:
        actor = self.student(tg_id)
        target = self.db.student_by_id(target_id)
        if not actor or not target or not self.db.are_friends(int(actor["student_id"]), target_id):
            self.tg.send(tg_id, "Можно отмечать только друзей.")
            return
        lessons = self.lessons_for_student(target, today_iso(self.cfg.timezone))
        marked = 0
        blocked = 0
        snapshots: list[dict] = []
        for les in lessons:
            old = self.db.attendance_for(int(les["lesson_id"])).get(target_id)
            if old and (str(old["source"]).startswith("self") or str(old["source"]) == "starosta"):
                blocked += 1
                continue
            if self.db.already_omitted(int(les["lesson_id"]), target_id):
                blocked += 1
                continue
            eff = status
            if status == "absent_disrespectful" and self.db.active_spravka(target_id, les["date"]):
                eff = "absent_respectful"
            source = f"friend:{tg_id}"
            self.db.set_attendance(int(les["lesson_id"]), target_id, eff, source)
            snapshots.append({
                "lesson_id": int(les["lesson_id"]),
                "student_id": target_id,
                "prev": ({"status": str(old["status"]), "source": str(old["source"])} if old else None),
                "new": {"status": eff, "source": source},
            })
            marked += 1
        self.db.audit(tg_id, "friend_mark", {"target": target_id, "n": marked})
        if marked:
            self.save_undo(tg_id, "friend_all", snapshots)
        self.tg.send(
            tg_id,
            f"{target['fio']}: отмечено {marked} пар." + (f" Уже было: {blocked}." if blocked else ""),
            keyboard([[("↩️ Отменить", "undo")]]) if marked else None,
        )
        if target["telegram_id"]:
            try:
                self.tg.send(int(target["telegram_id"]), f"{actor['fio']} отметил тебя как друга. Если ошибка — /me.")
            except RuntimeError:
                pass

    def friend_detail(self, tg_id: int, target_id: int) -> None:
        actor = self.student(tg_id)
        target = self.db.student_by_id(target_id)
        if not actor or not target or not self.db.are_friends(int(actor["student_id"]), target_id):
            self.tg.send(tg_id, "Можно отмечать только друзей.")
            return
        lessons = self.lessons_for_student(target, today_iso(self.cfg.timezone))
        for les in lessons:
            self.tg.send(
                tg_id,
                f"{lesson_clock(les)}{les['subject']} {les['lesson_type']} ({les['hours']} ч)",
                keyboard([[
                    ("Был", f"fatt:{target_id}:{les['lesson_id']}:p"),
                    ("Нет", f"fatt:{target_id}:{les['lesson_id']}:n"),
                    ("Нет уваж.", f"fatt:{target_id}:{les['lesson_id']}:r"),
                ]]),
            )

    def friend_single(self, tg_id: int, target_id: int, lesson_id: int, status: str) -> None:
        actor = self.student(tg_id)
        target = self.db.student_by_id(target_id)
        les = self.db.lesson(lesson_id)
        if not actor or not target or not les or not self.db.are_friends(int(actor["student_id"]), target_id):
            self.tg.send(tg_id, "Можно отмечать только друзей.")
            return
        if target_id not in {int(x["student_id"]) for x in self.db.roster_for_lesson(les)}:
            self.tg.send(tg_id, "Он не в списке этой пары.")
            return
        old = self.db.attendance_for(lesson_id).get(target_id)
        if old and (str(old["source"]).startswith("self") or str(old["source"]) == "starosta"):
            self.tg.send(tg_id, "Эта отметка уже подтверждена — не трогаю.")
            return
        if self.db.already_omitted(lesson_id, target_id):
            self.tg.send(tg_id, "Этот пропуск уже отправлен в ИИС — не трогаю.")
            return
        eff = status
        if status == "absent_disrespectful" and self.db.active_spravka(target_id, les["date"]):
            eff = "absent_respectful"
        source = f"friend:{tg_id}"
        self.db.set_attendance(lesson_id, target_id, eff, source)
        self.save_undo(tg_id, "friend_single", [{
            "lesson_id": lesson_id,
            "student_id": target_id,
            "prev": ({"status": str(old["status"]), "source": str(old["source"])} if old else None),
            "new": {"status": eff, "source": source},
        }])
        self.db.audit(tg_id, "friend_single", {"target": target_id, "lesson": lesson_id})
        self.tg.send(
            tg_id,
            f"Записал: {target['fio']} — {les['subject']} {les['lesson_type']}.",
            keyboard([[("↩️ Отменить", "undo")]]),
        )

    def reset_self(self, tg_id: int) -> None:
        st = self.student(tg_id)
        if not st:
            self.tg.send(tg_id, "Ты не зарегистрирован. Открой /start.")
            return
        if self.is_owner(tg_id):
            self.tg.send(tg_id, "Старосте сброс через команду недоступен — это защита от потери роли.")
            return
        fio = self.db.unregister_student(int(st["student_id"]))
        self.db.set_setting(f"undo:{tg_id}", "")
        self.db.clear_state(tg_id)
        self.db.audit(tg_id, "self_unregister", {"student": int(st["student_id"]), "fio": fio})
        self.tg.send(
            tg_id,
            f"Сбросил регистрацию: {fio}.\n"
            "Теперь /start и выбери правильное ФИО. Отметки под старым ФИО удалены.",
        )

    def reg_fio(self, tg_id: int, text: str) -> None:
        found = self.db.find_student_by_fio(text)
        if not found:
            roster = self.db.roster()
            candidates = difflib.get_close_matches(
                normalize_fio(text), [str(r["fio_norm"]) for r in roster], n=3, cutoff=0.55
            )
            by_norm = {str(r["fio_norm"]): str(r["fio"]) for r in roster}
            hint = ""
            if candidates:
                hint = "\n\nПохожие:\n" + "\n".join(f"— {by_norm[c]}" for c in candidates)
            self.tg.send(tg_id, "Не нашёл такое ФИО. Проверь написание и отправь ещё раз." + hint)
            return
        if found["telegram_id"] and int(found["telegram_id"]) != tg_id:
            self.tg.send(tg_id, "Этот студент уже зарегистрирован в боте.")
            return
        self.db.set_state(tg_id, "reg_subgroup", {"student_id": int(found["student_id"])})
        self.tg.send(
            tg_id,
            f"Нашёл: {found['fio']}\n\nВыбери подгруппу:",
            keyboard([[("1", "sub:1"), ("2", "sub:2"), ("не знаю", "sub:0")]]),
        )

    def reg_subgroup(self, tg_id: int, subgroup: int) -> None:
        state = self.db.state(tg_id)
        if not state or state[0] != "reg_subgroup":
            return
        sid = int(state[1].get("student_id") or 0)
        st = self.db.student_by_id(sid)
        if not st:
            self.db.clear_state(tg_id)
            self.tg.send(tg_id, "Не нашёл студента, начни заново: /start")
            return
        role = "starosta" if self.is_owner(tg_id) else "student"
        self.db.register(tg_id, sid, subgroup, role)
        self.db.clear_state(tg_id)
        self.tg.send(tg_id, self.card(self.db.student_by_id(sid)))
        self.tg.send(tg_id, texts.pick("welcome", str(sid), texts.WELCOME, self.db))
        pending = self.db.pending_in(sid)
        if pending:
            self.tg.send(
                tg_id,
                f"У тебя {len(pending)} заявк(и) в друзья. Открой /friends, чтобы принять.",
            )
        self.main_menu(tg_id)

    # ---- IIS sync ---------------------------------------------------------
    def iis(self) -> IisClient:
        if not self.cfg.iis_login or not self.cfg.iis_password:
            raise IisError("В .env нет IIS_LOGIN/IIS_PASSWORD")
        client = IisClient(self.cfg.iis_login, self.cfg.iis_password)
        client.login()
        return client

    def apply_subgroups(self, tg_id: int | None = None) -> None:
        path = ROOT / "data" / "subgroups.json"
        if not path.exists():
            if tg_id:
                self.tg.send(tg_id, "Файл data/subgroups.json не найден.")
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            mapping = {int(k): list(v) for k, v in raw.items()}
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            LOG.warning("subgroups.json: %s", exc)
            return
        matched, missing = self.db.set_subgroups(mapping)
        LOG.info("subgroups applied: %s, missing: %s", matched, missing)
        if tg_id:
            text = f"Подгруппы: {matched} студентов."
            if missing:
                text += "\nНе нашёл: " + ", ".join(missing)
            self.tg.send(tg_id, text)

    def sync(self, tg_id: int) -> None:
        if not self.require_owner(tg_id):
            return
        self.tg.send(tg_id, "Синхронизирую ИИС в фоне: студенты, предметы, занятия…")
        self.pool.submit(self._sync_worker, tg_id)

    def _sync_worker(self, tg_id: int) -> None:
        try:
            client = self.iis()
            students = client.headman_students()
            roster_count = self.db.sync_roster(students)
            self.apply_subgroups()
            times: dict = {}
            try:
                times = client.lesson_times(self.cfg.group_name)
            except IisError as exc:
                LOG.warning("schedule times unavailable: %s", exc)
            subjects = client.headman_subjects()
            lesson_count = 0
            mark_count = 0
            for subject, items in subjects.items():
                for item in items or []:
                    tid = int(item.get("id") or 0)
                    if not tid:
                        continue
                    data = client.headman_data(tid)
                    lesson_ids: list[int] = []
                    for les in data.get("lessons") or []:
                        lid = int(les.get("id") or 0)
                        if not lid:
                            continue
                        row = {
                            "lesson_id": lid,
                            "term_hours_id": tid,
                            "date": str(les.get("date") or ""),
                            "subject": subject,
                            "lesson_type": str(item.get("lessonTypeAbbrev") or ""),
                            "hours": int(les.get("numberOfHours") or 2),
                            "subgroup": int(les.get("subgroup") or 0),
                            "topic": str(les.get("topic") or ""),
                        }
                        sg = int(row["subgroup"])
                        key = (
                            row["date"],
                            row["subject"].strip().casefold(),
                            row["lesson_type"].strip().casefold(),
                            sg,
                        )
                        clock = times.get(key) or (times.get((key[0], key[1], key[2], 0)) if sg else None)
                        if clock:
                            row["start_time"], row["end_time"] = clock
                        if not is_regular_lesson(row):
                            continue
                        lesson_ids.append(lid)
                        self.db.upsert_lesson(row)
                        lesson_count += 1
                    marks = []
                    for att in data.get("attendance") or []:
                        sid = int(att.get("studentId") or 0)
                        records = att.get("lessonRecords") or {}
                        for lid in lesson_ids:
                            rec = records.get(str(lid))
                            if rec:
                                marks.append({
                                    "lesson_id": lid,
                                    "student_id": sid,
                                    "hours": int(rec.get("missedHours") or 0),
                                    "respectful": bool(rec.get("respectfulOmission")),
                                })
                                mark_count += 1
                    self.db.replace_iis_omissions(lesson_ids, marks)
            self.db.set_setting("last_sync", datetime.now(self.tz).isoformat(timespec="seconds"))
            self.tg.send(
                tg_id,
                f"Готово. Студентов: {roster_count}, занятий: {lesson_count}, "
                f"пропусков в ИИС: {mark_count}.",
            )
        except (IisError, IisAuthError) as exc:
            self.tg.send(tg_id, f"ИИС: {exc}")
        except Exception as exc:  # noqa: BLE001
            LOG.exception("sync worker failed")
            self.tg.send(tg_id, f"Синхронизация упала: {exc}")

    # ---- daily / today ----------------------------------------------------
    def today_lessons(self):
        return self.lessons_on_day(today_iso(self.cfg.timezone))

    def lessons_on_day(self, day: str):
        return [les for les in self.db.lessons_on(day) if is_regular_lesson(les)]

    def today(self, tg_id: int) -> None:
        if not self.require_owner(tg_id):
            return
        lessons = self.today_lessons()
        if not lessons:
            self.tg.send(
                tg_id,
                "На сегодня занятий в базе нет. Обнови расписание или проверь дату.",
                keyboard([[("🔄 Обновить расписание", "sync")]]),
            )
            return
        lines = [f"Сегодня {pretty_day(datetime.now(self.tz).date().isoformat())}:"]
        rows = []
        for i, les in enumerate(lessons, 1):
            roster = self.db.roster_for_lesson(les)
            att = self.db.attendance_for(int(les["lesson_id"]))
            present = sum(1 for sid in att if att[sid]["status"] == "present")
            absent = sum(1 for sid in att if str(att[sid]["status"]).startswith("absent_"))
            unknown = max(0, len(roster) - len(att))
            in_iis = self.db.iis_omissions_count(int(les["lesson_id"]))
            sg = f", пг {les['subgroup']}" if les["subgroup"] else ""
            lines.append(
                f"{i}. {lesson_clock(les)}{les['subject']} {les['lesson_type']}{sg} — "
                f"были {present}, нет {absent}, не отм. {unknown}"
                + (f", уже в ИИС {in_iis}" if in_iis else "")
            )
            rows.append([(f"Открыть {i}", f"open:{les['lesson_id']}")])
        rows.append([("🔄 Обновить расписание", "sync")])
        self.tg.send(tg_id, "\n".join(lines), keyboard(rows))

    def open_lesson(self, tg_id: int, lesson_id: int) -> None:
        if not self.require_owner(tg_id):
            return
        les = self.db.lesson(lesson_id)
        if not les:
            self.tg.send(tg_id, "Занятие не найдено. Сделай /sync.")
            return
        roster = self.db.roster_for_lesson(les)
        att = self.db.attendance_for(lesson_id)
        groups = {"present": [], "respectful": [], "disrespectful": [], "unknown": []}
        for st in roster:
            sid = int(st["student_id"])
            if sid not in att:
                groups["unknown"].append(short(st["fio"]))
            elif att[sid]["status"] == "present":
                groups["present"].append(short(st["fio"]))
            elif att[sid]["status"] == "absent_respectful":
                groups["respectful"].append(short(st["fio"]))
            else:
                groups["disrespectful"].append(short(st["fio"]))

        sg = f", пг {les['subgroup']}" if les["subgroup"] else ""
        lines = [
            f"{lesson_clock(les)}{les['subject']} {les['lesson_type']}{sg}, {pretty_day(les['date'])} ({les['hours']} ч)",
            f"Тема: {les['topic'] or '—'}",
            f"Были ({len(groups['present'])}): {', '.join(groups['present']) or '—'}",
            f"Нет уваж. ({len(groups['respectful'])}): {', '.join(groups['respectful']) or '—'}",
            f"Нет неуваж. ({len(groups['disrespectful'])}): {', '.join(groups['disrespectful']) or '—'}",
            f"Не отметились ({len(groups['unknown'])}): {', '.join(groups['unknown']) or '—'}",
        ]
        rows = [
            [("Всех отсутств. → уваж.", f"bulk:{lesson_id}:absent:r"),
             ("→ неуваж.", f"bulk:{lesson_id}:absent:n")],
            [("Вся группа → уваж.", f"bulk:{lesson_id}:all:r"),
             ("→ неуваж.", f"bulk:{lesson_id}:all:n")],
            [("Все присутствуют", f"present:{lesson_id}")],
            [("Все пары: отсутств. → уваж.", "bulkday:absent:r"),
             ("→ неуваж.", "bulkday:absent:n")],
            [("Перекличка в группу", f"call:{lesson_id}")],
            [("Выставить в ИИС", f"write:{lesson_id}"), ("Обновить", f"open:{lesson_id}")],
        ]
        self.tg.send(tg_id, "\n".join(lines), keyboard(rows))

    # ---- undo -------------------------------------------------------------
    def save_undo(self, tg_id: int, label: str, entries: list[dict]) -> None:
        if not entries:
            return
        self.db.set_setting(f"undo:{tg_id}", json.dumps({
            "date": today_iso(self.cfg.timezone),
            "ts": time.time(),
            "label": label,
            "entries": entries,
        }, ensure_ascii=False))

    def undo_last(self, tg_id: int) -> tuple[bool, str]:
        raw = self.db.setting(f"undo:{tg_id}")
        if not raw:
            return False, "Нечего отменять"
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            self.db.set_setting(f"undo:{tg_id}", "")
            return False, "Нечего отменять"
        if str(data.get("date")) != today_iso(self.cfg.timezone):
            self.db.set_setting(f"undo:{tg_id}", "")
            return False, "Отмена работает только в день отметки"
        if time.time() - float(data.get("ts") or 0) > 3600:
            self.db.set_setting(f"undo:{tg_id}", "")
            return False, "Прошло больше часа — отменить нельзя"
        restored = 0
        blocked = 0
        for entry in data.get("entries") or []:
            lid = int(entry.get("lesson_id") or 0)
            sid = int(entry.get("student_id") or 0)
            new = entry.get("new") or {}
            if not lid or not sid:
                continue
            cur = self.db.attendance_for(lid).get(sid)
            if not cur:
                continue
            if (str(cur["status"]) != str(new.get("status"))
                    or str(cur["source"]) != str(new.get("source"))):
                blocked += 1
                continue
            if self.db.already_omitted(lid, sid) or str(cur["source"]) == "starosta":
                blocked += 1
                continue
            prev = entry.get("prev")
            if prev:
                self.db.set_attendance(lid, sid, str(prev["status"]), str(prev["source"]))
            else:
                self.db.delete_attendance(lid, sid)
            self.db.cancel_push(lid, sid)
            restored += 1
        self.db.set_setting(f"undo:{tg_id}", "")
        self.db.audit(tg_id, "undo", {"restored": restored, "blocked": blocked})
        if restored and not blocked:
            return True, texts.pick("undo", str(tg_id), texts.UNDO, self.db)
        if restored:
            return True, f"Отменил: {restored}, не смог: {blocked}"
        return False, "Не смог отменить: отметку уже подтвердили"

    def queue_auto_push(self, lesson_id: int, student_id: int, status: str, hours: int) -> None:
        """В ИИС автоматически уходит только уважительный пропуск, с кулдауном.
        Неуважительные не отправляем никогда без отдельной команды старосты.
        """
        if status == "absent_respectful":
            due = (datetime.now(self.tz) + timedelta(minutes=self.cfg.push_cooldown_min))
            self.db.queue_push(lesson_id, student_id, int(hours), due.isoformat(timespec="seconds"))
        else:
            self.db.cancel_push(lesson_id, student_id)

    def maybe_push(self) -> None:
        if not self.cfg.iis_write:
            return
        due = self.db.due_pushes(datetime.now(self.tz).isoformat(timespec="seconds"))
        if not due:
            return
        self.pool.submit(self._push_worker, [dict(r) for r in due])

    def _push_worker(self, rows: list[dict]) -> None:
        try:
            client = self.iis()
            for row in rows:
                lid = int(row["lesson_id"])
                sid = int(row["student_id"])
                hours = int(row["hours"])
                if self.db.already_omitted(lid, sid):
                    self.db.cancel_push(lid, sid)
                    continue
                rec = self.db.attendance_for(lid).get(sid)
                if not rec or str(rec["status"]) != "absent_respectful":
                    self.db.cancel_push(lid, sid)
                    continue
                try:
                    client.create_omissions(lid, [{"student": sid, "hours": hours}])
                except IisError as exc:
                    LOG.warning("auto push %s/%s: %s", lid, sid, exc)
                    continue
                self.db.add_iis_omissions([{
                    "lesson_id": lid, "student_id": sid, "hours": hours, "respectful": True,
                }])
                self.db.cancel_push(lid, sid)
                self.db.audit(0, "iis_auto_push", {"lesson": lid, "student": sid, "hours": hours})
        except (IisError, IisAuthError) as exc:
            LOG.warning("auto push aborted: %s", exc)

    # ---- student self-marking ---------------------------------------------
    def self_mark(self, tg_id: int, lesson_id: int, status: str, origin: str = "dm",
                  snapshots: list[dict] | None = None) -> tuple[bool, str]:
        st = self.student(tg_id)
        if not st:
            return False, "Сначала регистрация: /start"
        les = self.db.lesson(lesson_id)
        if not les:
            return False, "Занятие не найдено"
        if les["date"] != today_iso(self.cfg.timezone):
            return False, "Это не сегодняшнее занятие"
        roster_ids = {int(x["student_id"]) for x in self.db.roster_for_lesson(les)}
        if int(st["student_id"]) not in roster_ids:
            return False, "Ты не в списке этой подгруппы"
        old = self.db.attendance_for(lesson_id).get(int(st["student_id"]))
        omitted = self.db.already_omitted(lesson_id, int(st["student_id"]))
        if omitted and not self.is_owner(tg_id):
            rec = self.db.iis_omission(lesson_id, int(st["student_id"]))
            hours = int(rec["hours"]) if rec else 2
            return False, f"В ИИС уже стоит пропуск ({hours} ч) — снять может только деканат"
        if old and not self.is_owner(tg_id):
            if old["source"] == "starosta":
                return False, "Староста уже отметил тебя — напиши ему, если ошибка"
        if old and (str(old["source"]).startswith("friend:") or str(old["source"]).startswith("peer:")):
            self.db.audit(tg_id, "self_override", {
                "lesson": lesson_id,
                "old_source": str(old["source"]),
                "old_status": str(old["status"]),
            })
        eff = status
        if status == "absent_disrespectful" and self.db.active_spravka(int(st["student_id"]), les["date"]):
            eff = "absent_respectful"
        source = f"self_{origin}"
        self.db.set_attendance(lesson_id, int(st["student_id"]), eff, source)
        self.queue_auto_push(lesson_id, int(st["student_id"]), eff, les["hours"])
        self.db.note_response(lesson_id, int(st["student_id"]))
        entry = {
            "lesson_id": lesson_id,
            "student_id": int(st["student_id"]),
            "prev": ({"status": str(old["status"]), "source": str(old["source"])} if old else None),
            "new": {"status": eff, "source": source},
        }
        if snapshots is not None:
            snapshots.append(entry)
        else:
            self.save_undo(tg_id, "self", [entry])
        if eff == "absent_respectful" and status == "absent_disrespectful":
            return True, "У тебя активная справка — поставил уважительный пропуск"
        return True, texts.pick(f"confirm:{eff}", str(st["student_id"]), texts.CONFIRM[eff], self.db)

    def self_mark_all(self, tg_id: int, day: str, status: str, origin: str = "dm") -> None:
        st = self.student(tg_id)
        if not st:
            self.tg.send(tg_id, "Сначала регистрация: /start")
            return
        if day != today_iso(self.cfg.timezone):
            self.tg.send(tg_id, "Можно отмечаться только на сегодняшние пары.")
            return
        lessons = self.lessons_for_student(st, day)
        if not lessons:
            self.tg.send(tg_id, "На сегодня занятий нет.")
            return
        marked = 0
        skipped = 0
        errors = []
        snapshots: list[dict] = []
        for les in lessons:
            att = self.db.attendance_for(int(les["lesson_id"]))
            if int(st["student_id"]) in att:
                skipped += 1
                continue
            ok, msg = self.self_mark(tg_id, int(les["lesson_id"]), status, origin, snapshots)
            if ok:
                marked += 1
            else:
                errors.append(f"{les['subject']} {les['lesson_type']}: {msg}")
        parts = [f"Отметил на {marked} парах."]
        if skipped:
            parts.append(f"Уже было отмечено: {skipped}.")
        if errors:
            parts.append("Не вышло:\n" + "\n".join(errors[:5]))
        if marked:
            self.save_undo(tg_id, "self_all", snapshots)
            self.tg.send(
                tg_id, "\n".join(parts),
                keyboard([[("↩️ Отменить", "undo")]]),
            )
        else:
            self.tg.send(tg_id, "\n".join(parts))

    def peer_mark(self, tg_id: int, target_id: int, day: str, status: str) -> None:
        actor = self.student(tg_id)
        target = self.db.student_by_id(target_id)
        if not actor:
            self.tg.send(tg_id, "Сначала регистрация: /start")
            return
        if not target or not target["active"]:
            self.tg.send(tg_id, "Студент не найден.")
            return
        if day != today_iso(self.cfg.timezone):
            self.tg.send(tg_id, "Только сегодняшние пары.")
            return
        lessons = self.lessons_for_student(target, day)
        if not lessons:
            self.tg.send(tg_id, "У него сегодня нет пар.")
            return
        marked = 0
        blocked = 0
        snapshots: list[dict] = []
        for les in lessons:
            old = self.db.attendance_for(int(les["lesson_id"])).get(target_id)
            if old and (str(old["source"]).startswith("self") or str(old["source"]) == "starosta"):
                blocked += 1
                continue
            if self.db.already_omitted(int(les["lesson_id"]), target_id):
                blocked += 1
                continue
            eff = status
            if status == "absent_disrespectful" and self.db.active_spravka(target_id, les["date"]):
                eff = "absent_respectful"
            source = f"peer:{tg_id}"
            self.db.set_attendance(int(les["lesson_id"]), target_id, eff, source)
            snapshots.append({
                "lesson_id": int(les["lesson_id"]),
                "student_id": target_id,
                "prev": ({"status": str(old["status"]), "source": str(old["source"])} if old else None),
                "new": {"status": eff, "source": source},
            })
            marked += 1
        self.db.audit(tg_id, "peer_mark", {"target": target_id, "status": status, "n": marked})
        if marked:
            self.save_undo(tg_id, "peer_all", snapshots)
        self.tg.send(
            tg_id,
            f"Отметил {target['fio']}: {marked} пар.",
            keyboard([[("↩️ Отменить", "undo")]]) if marked else None,
        )
        if blocked:
            self.tg.send(tg_id, f"Не трогал уже подтверждённые: {blocked}.")
        target_tg = int(target["telegram_id"] or 0)
        if target_tg and target_tg != tg_id:
            try:
                self.tg.send(
                    target_tg,
                    f"Тебя отметил одногруппник: {marked} пар.\n"
                    "Если это ошибка — открой /me и исправь.",
                )
            except RuntimeError:
                pass

    def peer_detail(self, tg_id: int, target_id: int, day: str) -> None:
        actor = self.student(tg_id)
        target = self.db.student_by_id(target_id)
        if not actor or not target or not target["active"]:
            self.tg.send(tg_id, "Сначала регистрация: /start")
            return
        lessons = self.lessons_for_student(target, day)
        if not lessons:
            self.tg.send(tg_id, "У него сегодня нет пар.")
            return
        self.tg.send(tg_id, f"{target['fio']}, {pretty_day(day)}:")
        for les in lessons:
            self.tg.send(
                tg_id,
                f"{lesson_clock(les)}{les['subject']} {les['lesson_type']} ({les['hours']} ч)",
                keyboard([[
                    ("Был", f"peeratt:{target_id}:{les['lesson_id']}:p"),
                    ("Нет", f"peeratt:{target_id}:{les['lesson_id']}:n"),
                    ("Нет уваж.", f"peeratt:{target_id}:{les['lesson_id']}:r"),
                ]]),
            )

    def peer_single(self, tg_id: int, target_id: int, lesson_id: int, status: str) -> None:
        actor = self.student(tg_id)
        target = self.db.student_by_id(target_id)
        les = self.db.lesson(lesson_id)
        if not actor or not target or not les:
            self.tg.send(tg_id, "Не нашёл студента или пару.")
            return
        if target_id not in {int(x["student_id"]) for x in self.db.roster_for_lesson(les)}:
            self.tg.send(tg_id, "Он не в списке этой пары.")
            return
        old = self.db.attendance_for(lesson_id).get(target_id)
        if old and (str(old["source"]).startswith("self") or str(old["source"]) == "starosta"):
            self.tg.send(tg_id, "Эта отметка уже подтверждена — не трогаю.")
            return
        if self.db.already_omitted(lesson_id, target_id):
            self.tg.send(tg_id, "Этот пропуск уже отправлен в ИИС — не трогаю.")
            return
        eff = status
        if status == "absent_disrespectful" and self.db.active_spravka(target_id, les["date"]):
            eff = "absent_respectful"
        source = f"peer:{tg_id}"
        self.db.set_attendance(lesson_id, target_id, eff, source)
        self.save_undo(tg_id, "peer_single", [{
            "lesson_id": lesson_id,
            "student_id": target_id,
            "prev": ({"status": str(old["status"]), "source": str(old["source"])} if old else None),
            "new": {"status": eff, "source": source},
        }])
        self.db.audit(tg_id, "peer_single", {"target": target_id, "lesson": lesson_id, "status": eff})
        self.tg.send(
            tg_id,
            f"Записал: {target['fio']} — {les['subject']} {les['lesson_type']}.",
            keyboard([[("↩️ Отменить", "undo")]]),
        )

    def me(self, tg_id: int, day: str | None = None, detail: bool = False) -> None:
        st = self.student(tg_id)
        if not st:
            self.tg.send(tg_id, "Сначала регистрация: /start")
            return
        day = day or today_iso(self.cfg.timezone)
        if day != today_iso(self.cfg.timezone):
            self.tg.send(tg_id, "Можно отмечаться только на сегодняшние пары.")
            return
        lessons = self.lessons_for_student(st, day)
        if not lessons:
            self.tg.send(tg_id, "На сегодня занятий нет.")
            return
        if not detail:
            text, rows = self.schedule_text(st, lessons, f"Пары на {pretty_day(day)}:")
            self.tg.send(
                tg_id,
                text + "\n\nОбычно ты на всех. Если был только на части — «Подробнее».",
                keyboard(rows),
            )
            return
        for les in lessons:
            sg = f", пг {les['subgroup']}" if les["subgroup"] else ""
            self.tg.send(
                tg_id,
                f"{lesson_clock(les)}{les['subject']} {les['lesson_type']}{sg}, {pretty_day(les['date'])} ({les['hours']} ч)",
                keyboard([[
                    ("Я на паре", f"att:{les['lesson_id']}:p"),
                    ("Нет: уваж.", f"att:{les['lesson_id']}:r"),
                    ("Нет: неуваж.", f"att:{les['lesson_id']}:n"),
                ]]),
            )

    # ---- group call / daily ----------------------------------------------
    def call(self, tg_id: int, lesson_id: int) -> None:
        if not self.require_owner(tg_id):
            return
        les = self.db.lesson(lesson_id)
        if not les:
            self.tg.send(tg_id, "Занятие не найдено. Сделай /sync.")
            return
        if not self.cfg.group_chat_id:
            self.tg.send(tg_id, "В .env не задан GROUP_CHAT_ID.")
            return
        self.post_call(les)
        self.tg.send(tg_id, "Перекличка отправлена в группу.")

    def post_call(self, les) -> None:
        text = (
            f"Перекличка: {lesson_clock(les)}{les['subject']} {les['lesson_type']}, {pretty_day(les['date'])} "
            f"({les['hours']} ч).\nОтметься сам:"
        )
        self.tg.send(
            self.cfg.group_chat_id,
            text,
            keyboard([[
                ("Я на паре", f"att:{les['lesson_id']}:p"),
                ("Нет: уваж.", f"att:{les['lesson_id']}:r"),
                ("Нет: неуваж.", f"att:{les['lesson_id']}:n"),
            ]]),
            self.cfg.group_thread_id,
        )

    def lessons_for_student(self, st, day: str):
        return [
            les for les in self.lessons_on_day(day)
            if int(st["student_id"]) in {int(x["student_id"]) for x in self.db.roster_for_lesson(les)}
        ]

    def schedule_text(self, st, lessons, header: str, compact: bool = True) -> tuple[str, list]:
        lines = [header]
        rows = []
        for i, les in enumerate(lessons, 1):
            sg = f", пг {les['subgroup']}" if les["subgroup"] else ""
            lines.append(f"{i}. {lesson_clock(les)}{les['subject']} {les['lesson_type']}{sg} ({les['hours']} ч)")
            if not compact:
                rows.append([
                    ("Я на паре", f"att:{les['lesson_id']}:p"),
                    ("Нет: уваж.", f"att:{les['lesson_id']}:r"),
                    ("Нет: неуваж.", f"att:{les['lesson_id']}:n"),
                ])
        if compact and lessons:
            day = str(lessons[0]["date"])
            rows = [
                [("✅ Я на всех парах", f"all:{day}:p")],
                [("❌ Нет: уваж.", f"all:{day}:r"), ("❌ Нет: неуваж.", f"all:{day}:n")],
                [("Подробнее по парам", f"detail:{day}")],
            ]
        return "\n".join(lines), rows

    def quiet(self) -> bool:
        hour = datetime.now(self.tz).hour
        return hour >= 20 or hour < 8

    def maybe_daily(self) -> None:
        if self.quiet():
            return
        now = datetime.now(self.tz)
        key = f"{now.date().isoformat()} {self.cfg.daily_hour:02d}:{self.cfg.daily_minute:02d}"
        if now.hour != self.cfg.daily_hour or now.minute < self.cfg.daily_minute:
            return
        if self.db.setting("last_daily") == key:
            return
        lessons = self.lessons_on_day(now.date().isoformat())
        if not lessons:
            return
        sent_group = False
        if self.cfg.group_chat_id:
            header = f"{pretty_day(now.date().isoformat())} — пары группы {self.cfg.group_name}:"
            text, rows = self.schedule_text(None, lessons, header)
            try:
                self.tg.send(self.cfg.group_chat_id, text, keyboard(rows), self.cfg.group_thread_id)
                for les in lessons:
                    for st in self.db.roster_for_lesson(les):
                        self.db.note_prompt(int(les["lesson_id"]), int(st["student_id"]))
                sent_group = True
            except RuntimeError as exc:
                LOG.warning("daily group send failed: %s", exc)
        sent_dm = 0
        for st in self.db.roster():
            if not st["telegram_id"]:
                continue
            if self.db.active_spravka(int(st["student_id"]), now.date().isoformat()):
                continue
            own = self.lessons_for_student(st, now.date().isoformat())
            if not own:
                continue
            header = (
                f"Доброе утро. Пары на {pretty_day(now.date().isoformat())}:\n"
                + texts.pick("morning", str(st["student_id"]), texts.MORNING_TAIL, self.db)
            )
            text, rows = self.schedule_text(st, own, header)
            try:
                self.tg.send(int(st["telegram_id"]), text, keyboard(rows))
                for les in own:
                    self.db.note_prompt(int(les["lesson_id"]), int(st["student_id"]))
                sent_dm += 1
            except RuntimeError as exc:
                LOG.warning("daily dm %s: %s", st["student_id"], exc)
        if not sent_group and not sent_dm:
            return
        self.db.set_setting("last_daily", key)

    def maybe_nudge(self) -> None:
        if self.quiet():
            return
        if not self.cfg.group_chat_id:
            return
        now = datetime.now(self.tz)
        key = f"{now.date().isoformat()} {self.cfg.nudge_hour:02d}:{self.cfg.nudge_minute:02d}"
        if now.hour != self.cfg.nudge_hour or now.minute < self.cfg.nudge_minute:
            return
        if self.db.setting("last_nudge") == key:
            return
        day = now.date().isoformat()
        targets = []
        for st in self.db.roster():
            if not st["telegram_id"] or int(st["telegram_id"]) == self.cfg.owner_id:
                continue
            if self.db.active_spravka(int(st["student_id"]), day):
                continue
            lessons = self.lessons_for_student(st, day)
            if not lessons:
                continue
            has_self = False
            open_lessons = 0
            for l in lessons:
                lid = int(l["lesson_id"])
                rec = self.db.attendance_for(lid).get(int(st["student_id"]))
                if rec and str(rec["source"]).startswith("self"):
                    has_self = True
                    break
                if not self.db.already_omitted(lid, int(st["student_id"])):
                    open_lessons += 1
            if has_self or open_lessons == 0:
                continue
            targets.append(st)
        for st in targets[:self.cfg.nudge_max]:
            sid = int(st["student_id"])
            self.tg.send(
                self.cfg.group_chat_id,
                f"Наш сладкий пирожочек {short(st['fio'])} с нами? 🥺\n"
                + texts.pick("nudge", str(sid), texts.NUDGE_LINES, self.db),
                keyboard([
                    [("Да, с нами", f"peer:{sid}:p"), ("Нет", f"peer:{sid}:n")],
                    [("Нет, уваж.", f"peer:{sid}:r"), ("Подробнее", f"peer:{sid}:d")],
                ]),
                self.cfg.group_thread_id,
            )
        if targets:
            self.db.set_setting("last_nudge", key)

    def maybe_backup(self) -> None:
        day = datetime.now(self.tz).date().isoformat()
        if self.db.setting("last_backup") == day:
            return
        target = ROOT / "data" / "backups" / f"{day}.sqlite3"
        try:
            self.db.backup(target)
            self.db.set_setting("last_backup", day)
            LOG.info("backup %s", target)
        except OSError as exc:
            LOG.warning("backup failed: %s", exc)

    def maybe_end(self) -> None:
        if not self.cfg.owner_id:
            return
        now = datetime.now(self.tz)
        key = f"{now.date().isoformat()} {self.cfg.end_hour:02d}:{self.cfg.end_minute:02d}"
        if now.hour != self.cfg.end_hour or now.minute < self.cfg.end_minute:
            return
        if self.db.setting("last_end") == key:
            return
        lessons = self.lessons_on_day(now.date().isoformat())
        if not lessons:
            self.db.set_setting("last_end", key)
            return
        left = self.unmarked_today()
        text = (
            f"Пары закончились. Не отмечено: {left} чел.\n"
            "Если что-то забыл — открой сводку и поставь."
        )
        try:
            self.tg.send(
                self.cfg.owner_id, text,
                keyboard([[("Открыть сводку", "today")]]),
            )
            self.db.set_setting("last_end", key)
        except RuntimeError as exc:
            LOG.warning("end reminder: %s", exc)

    # ---- bulk attendance --------------------------------------------------
    def bulk(self, tg_id: int, lesson_id: int, scope: str, status: str) -> None:
        if not self.require_owner(tg_id):
            return
        les = self.db.lesson(lesson_id)
        if not les:
            self.tg.send(tg_id, "Занятие не найдено.")
            return
        roster = self.db.roster_for_lesson(les)
        att = self.db.attendance_for(lesson_id)
        if scope == "absent":
            ids = [int(st["student_id"]) for st in roster
                   if int(st["student_id"]) in att and str(att[int(st["student_id"])]["status"]).startswith("absent_")]
            what = "отсутствующих"
        else:
            ids = [int(st["student_id"]) for st in roster]
            what = "всю группу"
        if not ids:
            self.tg.send(tg_id, f"Нет {what} для этой пары.")
            return
        label = "absent_respectful" if status == "r" else "absent_disrespectful"
        self.db.set_absent(lesson_id, ids, label, "starosta")
        self.db.audit(tg_id, "bulk", {"lesson": lesson_id, "scope": scope, "status": label, "n": len(ids)})
        self.tg.send(tg_id, f"Поставил {len(ids)} чел. ({what}): {'уваж.' if status == 'r' else 'неуваж.'}")
        self.open_lesson(tg_id, lesson_id)

    def bulk_day(self, tg_id: int, status: str) -> None:
        if not self.require_owner(tg_id):
            return
        lessons = self.today_lessons()
        total = 0
        for les in lessons:
            att = self.db.attendance_for(int(les["lesson_id"]))
            ids = [sid for sid, rec in att.items() if str(rec["status"]).startswith("absent_")]
            if ids:
                label = "absent_respectful" if status == "r" else "absent_disrespectful"
                self.db.set_absent(int(les["lesson_id"]), ids, label, "starosta")
                total += len(ids)
        self.db.audit(tg_id, "bulk_day", {"status": status, "n": total})
        self.tg.send(tg_id, f"Все сегодняшние пары: обновлено {total} отметок.")
        self.today(tg_id)

    def present(self, tg_id: int, lesson_id: int) -> None:
        if not self.require_owner(tg_id):
            return
        les = self.db.lesson(lesson_id)
        if not les:
            self.tg.send(tg_id, "Занятие не найдено.")
            return
        ids = [int(st["student_id"]) for st in self.db.roster_for_lesson(les)]
        self.db.set_all_present(lesson_id, ids, "starosta")
        self.db.audit(tg_id, "all_present", {"lesson": lesson_id, "n": len(ids)})
        self.tg.send(tg_id, f"Отметил присутствующими: {len(ids)} чел.")
        self.open_lesson(tg_id, lesson_id)

    # ---- IIS write --------------------------------------------------------
    def write_preview(self, tg_id: int, lesson_id: int) -> None:
        if not self.require_owner(tg_id):
            return
        les = self.db.lesson(lesson_id)
        if not les:
            self.tg.send(tg_id, "Занятие не найдено.")
            return
        entries, skipped = self.write_entries(les)
        lines = [f"{lesson_clock(les)}{les['subject']} {les['lesson_type']}, {pretty_day(les['date'])}, {les['hours']} ч"]
        if entries:
            lines.append("Будет выставлено:")
            for sid, sid_name, _ in entries:
                lines.append(f"— {sid_name} ({les['hours']} ч)")
        else:
            lines.append("Выставлять нечего: нет отсутствующих.")
        if skipped:
            lines.append("Уже стоит пропуск в ИИС (пропущу): " + ", ".join(skipped))
        if not self.cfg.iis_write:
            lines.append("\nРежим IIS_WRITE=0: запись не отправится.")
        else:
            lines.append(
                "\n⚠️ Убрать пропуск из ИИС нельзя — только через деканат.\n"
                "Проверь список до отправки. Если ИИС уже закрыла редактирование, запись не пройдёт."
            )
        rows = []
        if entries and self.cfg.iis_write:
            rows.append([("Подтвердить запись", f"confirm_write:{lesson_id}")])
        rows.append([("Назад", f"open:{lesson_id}")])
        self.tg.send(tg_id, "\n".join(lines), keyboard(rows))

    def write_entries(self, les):
        roster = {int(st["student_id"]): st for st in self.db.roster_for_lesson(les)}
        att = self.db.attendance_for(int(les["lesson_id"]))
        entries = []
        skipped = []
        for sid, rec in att.items():
            if not str(rec["status"]).startswith("absent_"):
                continue
            st = roster.get(sid)
            name = str(st["fio"]) if st else str(sid)
            if self.db.already_omitted(int(les["lesson_id"]), sid):
                skipped.append(short(name))
                continue
            entries.append((sid, name, int(les["hours"])))
        return entries, skipped

    def confirm_write(self, tg_id: int, lesson_id: int) -> None:
        if not self.require_owner(tg_id):
            return
        if not self.cfg.iis_write:
            self.tg.send(tg_id, "IIS_WRITE=0 — запись выключена.")
            return
        self.tg.send(tg_id, "Проверяю ИИС и выставляю в фоне… Отменить в ИИС нельзя.")
        self.pool.submit(self._confirm_write_worker, tg_id, lesson_id)

    def _confirm_write_worker(self, tg_id: int, lesson_id: int) -> None:
        les = self.db.lesson(lesson_id)
        if not les:
            self.tg.send(tg_id, "Занятие не найдено.")
            return
        entries, _skipped = self.write_entries(les)
        if not entries:
            self.tg.send(tg_id, "Нечего выставлять.")
            return
        try:
            client = self.iis()
            data = client.headman_data(int(les["term_hours_id"]))
            existing = set()
            for att in data.get("attendance") or []:
                sid = int(att.get("studentId") or 0)
                rec = (att.get("lessonRecords") or {}).get(str(lesson_id))
                if rec:
                    existing.add(sid)
            send_entries = []
            skipped_iis = []
            for sid, name, hours in entries:
                if sid in existing:
                    skipped_iis.append(short(name))
                else:
                    send_entries.append({"student": sid, "hours": hours})
            if not send_entries:
                self.tg.send(tg_id, "В ИИС уже стоят все эти пропуски. Ничего не отправлено.")
                return
            client.create_omissions(lesson_id, send_entries)
            self.db.add_iis_omissions([{
                "lesson_id": lesson_id,
                "student_id": e["student"],
                "hours": e["hours"],
                "respectful": False,
            } for e in send_entries])
            self.db.audit(tg_id, "iis_write", {
                "lesson": lesson_id,
                "students": [e["student"] for e in send_entries],
                "hours": int(les["hours"]),
                "skipped": skipped_iis,
            })
            msg = f"Отправлено в ИИС: {len(send_entries)} пропуск(ов)."
            if skipped_iis:
                msg += "\nУже стояли: " + ", ".join(skipped_iis)
            self.tg.send(tg_id, msg)
        except (IisError, IisAuthError) as exc:
            self.tg.send(tg_id, f"ИИС: {exc}")
        except Exception as exc:  # noqa: BLE001
            LOG.exception("write worker failed")
            self.tg.send(tg_id, f"Запись упала: {exc}")

    # ---- spravki ----------------------------------------------------------
    def spravka_cmd(self, tg_id: int, text: str) -> None:
        st = self.student(tg_id)
        if not self.is_owner(tg_id):
            if not st:
                self.tg.send(tg_id, "Сначала регистрация: /start")
                return
            rows = self.db.spravki(int(st["student_id"]))
            body = ["Пришли фото справки — сохраню и не буду писать тебе в эти дни."]
            rows = [r for r in rows if str(r["date_to"]) >= today_iso(self.cfg.timezone)]
            if rows:
                body.append("")
                body.append("Действующие:")
                for r in rows:
                    mark = " · фото" if r["photo_file_id"] else ""
                    body.append(f"— с {r['date_from']} по {r['date_to']}{mark}")
                btns = [[(f"🗑 Удалить {r['date_from'][8:]}.{r['date_from'][5:7]}–{r['date_to'][8:]}.{r['date_to'][5:7]}",
                          f"sdel:{r['id']}")] for r in rows]
            else:
                btns = []
            self.tg.send(tg_id, "\n".join(body), keyboard(btns) if btns else None)
            return
        parts = text.split()
        if len(parts) >= 4:
            d1, d2 = parse_day(parts[-2]), parse_day(parts[-1])
            fio = " ".join(parts[1:-2])
            if d1 and d2 and fio:
                self.add_spravka(tg_id, fio, d1, d2)
                return
        self.db.set_state(tg_id, "spravka_fio")
        self.tg.send(tg_id, "ФИО студента для справки:")

    def spravka_photo(self, tg_id: int, file_id: str, message_id: int) -> None:
        st = self.student(tg_id)
        if not st:
            self.tg.send(tg_id, "Сначала регистрация: /start")
            return
        self.db.set_state(tg_id, "spravka_dates", {
            "photo_file_id": file_id,
            "photo_message_id": message_id,
        })
        self.tg.send(
            tg_id,
            "Фото получил. С какого по какое число?\n"
            "Напиши двумя датами: 12.12.2026 15.12.2026\n"
            "Одна дата — считаю, что справка на один день.",
        )

    @staticmethod
    def parse_dates(text: str) -> list[str]:
        found = re.findall(r"\d{2}\.\d{2}\.\d{4}|\d{4}-\d{2}-\d{2}", text)
        out = []
        for token in found:
            parsed = parse_day(token)
            if parsed and parsed not in out:
                out.append(parsed)
        return out

    def spravka_save_own(self, tg_id: int, text: str) -> None:
        st = self.student(tg_id)
        state = self.db.state(tg_id)
        if not st or not state or state[0] != "spravka_dates":
            self.tg.send(tg_id, "Начни заново: /spravka")
            return
        dates = self.parse_dates(text)
        if not dates:
            self.tg.send(tg_id, "Даты не понял. Напиши так: 12.12.2026 15.12.2026")
            return
        a, b = dates[0], dates[-1]
        if a > b:
            a, b = b, a
        file_id = str(state[1].get("photo_file_id") or "")
        msg_id = int(state[1].get("photo_message_id") or 0)
        self.db.add_spravka(int(st["student_id"]), a, b, "", file_id)
        fixed = self.db.apply_spravka(int(st["student_id"]), a, b)
        self.db.clear_state(tg_id)
        self.db.audit(tg_id, "spravka_self", {"from": a, "to": b})
        self.tg.send(
            tg_id,
            texts.pick("spravka", str(st["student_id"]), texts.SPRAVKA, self.db)
            + f"\nСправка с {a} по {b}: в эти дни не пишу тебе напоминания, "
            "пропуски в периоде считаются уважительными."
            + (f"\nУже стоявшие неуважительные перевёл в уважительные: {fixed}." if fixed else ""),
        )
        if self.cfg.owner_id and msg_id:
            try:
                self.tg.call("copyMessage", chat_id=self.cfg.owner_id,
                             from_chat_id=tg_id, message_id=msg_id)
                self.tg.send(self.cfg.owner_id, f"Справка: {st['fio']}, с {a} по {b}.")
            except RuntimeError as exc:
                LOG.warning("copy spravka to owner: %s", exc)

    def spravka_delete(self, tg_id: int, record_id: int) -> None:
        st = self.student(tg_id)
        if not st:
            return
        if self.is_owner(tg_id):
            ok = self.db.delete_spravka(record_id)
        else:
            ok = self.db.delete_spravka(record_id, int(st["student_id"]))
        self.tg.send(tg_id, "Удалил справку." if ok else "Справка не найдена.")

    def add_spravka(self, tg_id: int, fio: str, date_from: str, date_to: str) -> None:
        st = self.db.find_student_by_fio(fio)
        if not st:
            self.tg.send(tg_id, "Не нашёл такого студента.")
            return
        a, b = parse_day(date_from), parse_day(date_to)
        if not a or not b or a > b:
            self.tg.send(tg_id, "Даты не понял. Формат: 01.12.2026 10.12.2026")
            return
        self.db.add_spravka(int(st["student_id"]), a, b, "")
        fixed = self.db.apply_spravka(int(st["student_id"]), a, b)
        self.db.audit(tg_id, "spravka", {"student": int(st["student_id"]), "from": a, "to": b})
        self.tg.send(
            tg_id,
            f"Справка: {st['fio']} с {a} по {b}. Пропуски в этом периоде будут уважительными."
            + (f"\nПеревёл неуважительных в уважительные: {fixed}." if fixed else ""),
        )

    def spravka_list(self, tg_id: int) -> None:
        if not self.require_owner(tg_id):
            return
        rows = self.db.spravki()
        if not rows:
            self.tg.send(tg_id, "Справок нет.")
            return
        day = today_iso(self.cfg.timezone)
        lines = []
        btns = []
        for r in rows:
            live = " · действует" if str(r["date_from"]) <= day <= str(r["date_to"]) else ""
            photo = " · фото" if r["photo_file_id"] else ""
            lines.append(f"{r['fio']}: {r['date_from']} — {r['date_to']}{photo}{live}")
            btns.append([(f"🗑 {short(str(r['fio']))} {r['date_from']}–{r['date_to']}", f"sdel:{r['id']}")])
        self.tg.send(tg_id, "\n".join(lines), keyboard(btns))

    @staticmethod
    def fmt_sec(value) -> str:
        if value is None:
            return "—"
        sec = int(value)
        if sec < 60:
            return f"{sec} с"
        if sec < 3600:
            return f"{sec // 60} мин"
        return f"{sec // 3600} ч {sec % 3600 // 60} мин"

    def stats(self, tg_id: int) -> None:
        if not self.require_owner(tg_id):
            return
        rows = self.db.stats()
        sources = self.db.source_stats()
        if not rows and not sources:
            self.tg.send(tg_id, "Статистики пока нет: никто ещё не отмечался.")
            return
        total = sum(int(r["total"]) for r in rows)
        present = sum(int(r["present"] or 0) for r in rows)
        respectful = sum(int(r["respectful"] or 0) for r in rows)
        disrespect = sum(int(r["disrespectful"] or 0) for r in rows)
        timed = [r for r in rows if int(r["timed"] or 0) >= 3 and r["avg_sec"] is not None]
        fastest = sorted(timed, key=lambda r: float(r["avg_sec"]))[:3]
        slowest = sorted(timed, key=lambda r: float(r["avg_sec"]), reverse=True)[:3]
        leaders = sorted(rows, key=lambda r: int(r["present"] or 0), reverse=True)[:3]
        walkers = sorted(rows, key=lambda r: int(r["disrespectful"] or 0), reverse=True)[:3]
        walkers = [r for r in walkers if int(r["disrespectful"] or 0) > 0]
        roster = self.db.roster()
        registered = sum(1 for st in roster if st["telegram_id"])
        lessons = self.lessons_on_day(today_iso(self.cfg.timezone))
        cells = sum(len(self.db.roster_for_lesson(les)) for les in lessons)
        marked = sum(len(self.db.attendance_for(int(les["lesson_id"]))) for les in lessons)
        source_labels = {
            "self_group": "из группы",
            "self_dm": "из ЛС",
            "self": "старые self",
            "starosta": "староста",
        }
        source_lines = []
        for r in sources:
            src = str(r["source"])
            label = source_labels.get(src)
            if not label and src.startswith("peer"):
                label = "одногруппники"
            if not label and src.startswith("friend"):
                label = "друзья"
            if label:
                source_lines.append(f"{label}: {int(r['marks'])} отм. / {int(r['people'])} чел.")
        lines = [
            "📊 Статистика",
            f"Группа: {len(roster)} активных · {registered} в боте · {len(roster) - registered} без бота",
            f"Сегодня: {marked}/{cells} ячеек отмечено · {len(lessons)} пар",
            f"Самоотметки: {total} · был {present} · уваж. {respectful} · неуваж. {disrespect}",
        ]
        if source_lines:
            lines.append("Источники: " + " · ".join(source_lines))
        if fastest:
            lines.append("⚡ Быстрее всех:")
            lines += [f"— {r['fio']}: {self.fmt_sec(r['avg_sec'])}" for r in fastest]
        if slowest:
            lines.append("🐢 Дольше всех:")
            lines += [f"— {r['fio']}: {self.fmt_sec(r['avg_sec'])}" for r in slowest]
        if leaders:
            lines.append("🏆 Лидерборд по парам:")
            lines += [f"{i}. {r['fio']} — {int(r['present'] or 0)}" for i, r in enumerate(leaders, 1)]
        if walkers:
            lines.append("💀 Главные прогульщики (неуваж.):")
            lines += [f"— {r['fio']}: {int(r['disrespectful'])}" for r in walkers]
        lines.append(f"\nСегодня не отметились: {self.unmarked_today()} чел.")
        self.tg.send(tg_id, "\n".join(lines))

    def unmarked_today(self) -> int:
        day = today_iso(self.cfg.timezone)
        unmarked: set[int] = set()
        for les in self.lessons_on_day(day):
            att = self.db.attendance_for(int(les["lesson_id"]))
            for st in self.db.roster_for_lesson(les):
                sid = int(st["student_id"])
                if sid not in att:
                    unmarked.add(sid)
        return len(unmarked)

    def topics(self, tg_id: int, arg: str = "") -> None:
        if not self.require_owner(tg_id):
            return
        if arg and arg not in {"all", "все"}:
            day = parse_day(arg)
            if not day:
                self.tg.send(tg_id, "Дата не поняла. /topics 01.12.2026 или /topics all")
                return
        elif arg in {"all", "все"}:
            day = ""
        else:
            day = today_iso(self.cfg.timezone)
        if day:
            lessons = self.lessons_on_day(day)
            title = f"Темы на {pretty_day(day)}:"
        else:
            lessons = self.lessons_on_day(today_iso(self.cfg.timezone))
            title = f"Темы на {today_iso(self.cfg.timezone)} (сегодня):"
        if not lessons:
            self.tg.send(tg_id, "На эту дату занятий нет.")
            return
        lines = [title]
        rows = []
        for i, les in enumerate(lessons, 1):
            topic = str(les["topic"] or "—")
            lines.append(f"{i}. {les['subject']} {les['lesson_type']}: {topic}")
            rows.append([(f"Изменить {i}", f"topic:{les['lesson_id']}")])
        self.tg.send(tg_id, "\n".join(lines), keyboard(rows))

    def topic_start(self, tg_id: int, lesson_id: int) -> None:
        if not self.require_owner(tg_id):
            return
        les = self.db.lesson(lesson_id)
        if not les:
            self.tg.send(tg_id, "Занятие не найдено.")
            return
        self.db.set_state(tg_id, "topic_text", {"lesson_id": lesson_id})
        self.tg.send(
            tg_id,
            f"Тема для {les['subject']} {les['lesson_type']} ({pretty_day(les['date'])}):\n"
            f"Сейчас: {les['topic'] or '—'}\n\nОтправь новый текст темы.",
        )

    def save_topic(self, tg_id: int, lesson_id: int, text: str) -> None:
        les = self.db.lesson(lesson_id)
        if not les:
            self.tg.send(tg_id, "Занятие не найдено.")
            return
        text = text.strip()[:255]
        if not text:
            self.tg.send(tg_id, "Пустая тема — отмена.")
            return
        self.db.set_topic(lesson_id, text)
        self.db.audit(tg_id, "topic_local", {"lesson": lesson_id, "topic": text})
        if self.cfg.iis_write:
            try:
                self.iis().set_topic(lesson_id, text)
                self.db.audit(tg_id, "topic_iis", {"lesson": lesson_id, "topic": text})
                self.tg.send(tg_id, "Тема сохранена и отправлена в ИИС.")
            except (IisError, IisAuthError) as exc:
                self.tg.send(tg_id, f"Локально сохранил, но ИИС: {exc}")
        else:
            self.tg.send(tg_id, "Тема сохранена локально (IIS_WRITE=0).")

    def state_text(self, tg_id: int, text: str) -> bool:
        state = self.db.state(tg_id)
        if not state:
            return False
        name, data = state
        if name == "dm_text":
            self.db.clear_state(tg_id)
            self.send_dm(tg_id, int(data.get("student_id") or 0), text)
            return True
        if name == "reg_code":
            code, until = self.reg_code_state()
            if not code or not until or datetime.now(self.tz) > until:
                self.tg.send(tg_id, "Код истёк. Попроси старосту новый.")
                self.db.clear_state(tg_id)
                return True
            if text.strip().upper() == code.upper():
                self.db.set_state(tg_id, "reg_pick")
                self.send_picker(tg_id, 0)
            else:
                self.tg.send(tg_id, "Неверный код. Попробуй ещё раз.")
            return True
        if name == "topic_text":
            self.db.clear_state(tg_id)
            self.save_topic(tg_id, int(data.get("lesson_id") or 0), text)
            return True
        if name == "reg_fio":
            self.reg_fio(tg_id, text)
            return True
        if name == "spravka_fio":
            st = self.db.find_student_by_fio(text)
            if not st:
                self.tg.send(tg_id, "Не нашёл. Введи ФИО ещё раз.")
                return True
            self.db.set_state(tg_id, "spravka_from", {"student_id": int(st["student_id"])})
            self.tg.send(tg_id, "С какой даты? ДД.ММ.ГГГГ")
            return True
        if name == "spravka_dates":
            self.spravka_save_own(tg_id, text)
            return True
        if name == "spravka_from":
            d = parse_day(text)
            if not d:
                self.tg.send(tg_id, "Дата не поняла. ДД.ММ.ГГГГ")
                return True
            data["date_from"] = d
            self.db.set_state(tg_id, "spravka_to", data)
            self.tg.send(tg_id, "По какую дату? ДД.ММ.ГГГГ")
            return True
        if name == "spravka_to":
            d = parse_day(text)
            if not d:
                self.tg.send(tg_id, "Дата не поняла. ДД.ММ.ГГГГ")
                return True
            st = self.db.student_by_id(int(data.get("student_id") or 0))
            self.db.clear_state(tg_id)
            if not st:
                self.tg.send(tg_id, "Студент потерялся, начни /spravka заново.")
                return True
            self.add_spravka(tg_id, str(st["fio"]), str(data.get("date_from")), d)
            return True
        return False

    # ---- dispatch ---------------------------------------------------------
    def handle_message(self, msg: dict) -> None:
        chat = msg.get("chat") or {}
        chat_id = int(chat.get("id") or 0)
        tg_id = int((msg.get("from") or {}).get("id") or 0)
        if not tg_id or not chat_id:
            return
        photos = msg.get("photo") or []
        document = msg.get("document") or {}
        if chat_id == tg_id and (photos or document.get("file_id")):
            if self.student(tg_id):
                file_id = str(photos[-1]["file_id"]) if photos else str(document["file_id"])
                self.spravka_photo(tg_id, file_id, int(msg.get("message_id") or 0))
            return
        text = (msg.get("text") or "").strip()
        aliases = {
            "📅 Мои пары": self.me,
            "✅ Отметиться": self.me,
            "↩️ Отменить": self.undo_menu,
            "📊 Сводка": self.today,
            "🔄 Расписание": self.sync,
            "📚 Темы": lambda uid: self.topics(uid, ""),
            "🏆 Статистика": self.stats,
            "👥 Группа": self.group_info,
            "🧾 Справки": self.spravka_list,
            "📄 Моя справка": lambda uid: self.spravka_cmd(uid, "/spravka"),
            "⚙️ Подгруппа": self.subgroup_menu,
            "👥 Друзья": self.friends_menu,
            "✉️ Написать": self.dm_menu,
            "ℹ️ Помощь": self.help,
        }
        if chat_id == tg_id and text in aliases:
            aliases[text](tg_id)
            return
        cmds = {
            "/start": self.start,
            "/today": self.today,
            "/me": self.me,
            "/sync": self.sync,
            "/spravki": self.spravka_list,
            "/help": self.help,
            "/whoami": self.whoami,
            "/subgroup": self.subgroup_menu,
            "/menu": self.main_menu,
            "/dm": self.dm_menu,
            "/friends": self.friends_menu,
            "/resetme": self.reset_self,
            "/stats": self.stats,
        }
        cmd = text.split()[0].split("@")[0] if text.startswith("/") else ""
        if cmd in cmds:
            if chat_id != tg_id:
                if cmd == "/start":
                    self.start(msg)
                else:
                    self.tg.send(chat_id, f"Команды — в личке: @{self.username}")
                return
            if cmd == "/start":
                self.start(msg)
            else:
                cmds[cmd](tg_id)
            return
        if text.startswith("/topics"):
            if chat_id != tg_id:
                self.tg.send(chat_id, f"Команды — в личке: @{self.username}")
                return
            self.topics(tg_id, text[7:].strip())
            return
        if text.startswith("/spravka"):
            self.spravka_cmd(tg_id, text)
            return
        if text.startswith("/regcode"):
            if chat_id != tg_id:
                self.tg.send(chat_id, f"Команды — в личке: @{self.username}")
                return
            self.registration_code(tg_id, text[8:])
            return
        if chat_id != tg_id:
            return
        if self.state_text(tg_id, text):
            return
        self.tg.send(
            tg_id,
            texts.pick("unknown", str(tg_id), texts.UNKNOWN, self.db)
            + "\n/me — отметиться, /spravka — справка, /help — всё.",
        )

    def whoami(self, tg_id: int) -> None:
        st = self.student(tg_id)
        if not st:
            self.tg.send(tg_id, f"telegram_id: {tg_id}\nне зарегистрирован")
            return
        self.tg.send(tg_id, f"telegram_id: {tg_id}\n" + self.card(st))

    def subgroup_menu(self, tg_id: int) -> None:
        if not self.student(tg_id):
            self.tg.send(tg_id, "Сначала регистрация: /start")
            return
        self.tg.send(
            tg_id, "Выбери подгруппу:",
            keyboard([[("1", "sg:1"), ("2", "sg:2"), ("не знаю", "sg:0")]]),
        )

    def set_subgroup(self, tg_id: int, subgroup: int) -> None:
        st = self.student(tg_id)
        if not st:
            self.tg.send(tg_id, "Сначала регистрация: /start")
            return
        self.db.set_subgroup(int(st["student_id"]), subgroup)
        self.db.clear_state(tg_id)
        self.tg.send(tg_id, self.card(self.db.student_by_telegram(tg_id)))

    def help(self, tg_id: int) -> None:
        text = (
            "/start — регистрация\n"
            "/menu — главное меню (кнопки внизу)\n"
            "/me — отметить себя на сегодняшних парах\n"
            "/today — пары и сводка (староста)\n"
            "/sync — обновить ИИС (староста)\n"
            "/spravka — справка: пришли фото и даты, в эти дни бот не пишет\n"
            "/spravki — все справки (староста)\n"
            "/stats — статистика и лидерборд (староста)\n"
            "/topics — темы занятий на сегодня (староста)\n"
            "/regcode — код регистрации на 72 часа (староста)\n"
            "/dm — написать студенту лично (староста)\n"
            "/friends — друзья и заявки\n"
            "/resetme — я выбрал не своё ФИО, сбросить регистрацию\n"
            "/subgroup — сменить подгруппу\n"
            "/whoami — мой id и роль"
        )
        self.tg.send(tg_id, text)

    def handle_callback(self, cb: dict) -> None:
        tg_id = int((cb.get("from") or {}).get("id") or 0)
        data = str(cb.get("data") or "")
        cb_id = str(cb.get("id") or "")
        parts = data.split(":")
        msg_obj = cb.get("message") or {}
        chat_obj = msg_obj.get("chat") or {}
        origin = "group" if chat_obj.get("type") in {"group", "supergroup"} else "dm"
        msg_chat_id = int(chat_obj.get("id") or 0)
        msg_id = int(msg_obj.get("message_id") or 0)
        try:
            if parts[0] == "noop":
                self.tg.answer(cb_id, "")
                return
            if parts[0] == "page":
                self.tg.answer(cb_id, "")
                self.send_picker(tg_id, int(parts[1]))
                return
            if parts[0] == "pick":
                if tg_id != self.cfg.owner_id and not self.registration_open():
                    self.tg.answer(cb_id, "Регистрация закрыта", True)
                    return
                st = self.db.student_by_id(int(parts[1]))
                if not st or not st["active"]:
                    self.tg.answer(cb_id, "Студент не найден", True)
                    return
                if st["telegram_id"]:
                    self.tg.answer(cb_id, "Этот студент уже зарегистрирован", True)
                    return
                self.tg.answer(cb_id, "Выбран")
                self.db.set_state(tg_id, "reg_confirm", {"student_id": int(st["student_id"])})
                self.tg.send(
                    tg_id,
                    f"Ты: {st['fio']}\n\nВсё верно?",
                    keyboard([[("✅ Да, это я", "regyes"), ("❌ Нет", "regno")]]),
                )
                return
            if parts[0] == "regyes":
                state = self.db.state(tg_id)
                if not state or state[0] != "reg_confirm":
                    self.tg.answer(cb_id, "Устарело", True)
                    return
                sid = int(state[1].get("student_id") or 0)
                st = self.db.student_by_id(sid)
                if not st or not st["active"]:
                    self.tg.answer(cb_id, "Студент не найден", True)
                    return
                self.tg.answer(cb_id, "Да")
                self.db.set_state(tg_id, "reg_subgroup", {"student_id": sid})
                self.tg.send(
                    tg_id,
                    f"Ты: {st['fio']}\n\nВыбери подгруппу:",
                    keyboard([[("1", "sub:1"), ("2", "sub:2"), ("не знаю", "sub:0")]]),
                )
                return
            if parts[0] == "regno":
                self.db.clear_state(tg_id)
                self.tg.answer(cb_id, "Выбери заново")
                self.send_picker(tg_id, 0)
                return
            if parts[0] == "sg":
                self.tg.answer(cb_id, "Записал")
                self.set_subgroup(tg_id, int(parts[1]))
                return
            if parts[0] == "sub":
                self.tg.answer(cb_id, "Записал")
                self.reg_subgroup(tg_id, int(parts[1]))
                return
            if parts[0] == "att":
                ok, msg = self.self_mark(tg_id, int(parts[1]), {
                    "p": "present", "r": "absent_respectful", "n": "absent_disrespectful"
                }[parts[2]], origin)
                self.tg.answer(cb_id, msg, not ok)
                return
            if parts[0] == "all":
                if not self.student(tg_id):
                    self.tg.answer(cb_id, "Сначала /start в личке", True)
                    return
                self.tg.answer(cb_id, "Записываю")
                self.self_mark_all(tg_id, parts[1], {
                    "p": "present", "r": "absent_respectful", "n": "absent_disrespectful"
                }[parts[2]], origin)
                return
            if parts[0] == "detail":
                if not self.student(tg_id):
                    self.tg.answer(cb_id, "Сначала /start в личке", True)
                    return
                self.tg.answer(cb_id, "")
                self.me(tg_id, parts[1], detail=True)
                return
            if parts[0] == "peer":
                if not self.student(tg_id):
                    self.tg.answer(cb_id, "Сначала /start в личке", True)
                    return
                sid = int(parts[1])
                action = parts[2]
                if action == "d":
                    self.tg.answer(cb_id, "")
                    self.peer_detail(tg_id, sid, today_iso(self.cfg.timezone))
                else:
                    self.tg.answer(cb_id, "Записываю")
                    self.peer_mark(tg_id, sid, today_iso(self.cfg.timezone), {
                        "p": "present", "r": "absent_respectful", "n": "absent_disrespectful"
                    }[action])
                return
            if parts[0] == "peeratt":
                if not self.student(tg_id):
                    self.tg.answer(cb_id, "Сначала /start в личке", True)
                    return
                self.tg.answer(cb_id, "Записал")
                self.peer_single(tg_id, int(parts[1]), int(parts[2]), {
                    "p": "present", "r": "absent_respectful", "n": "absent_disrespectful"
                }[parts[3]])
                return
            if parts[0] == "fadd":
                self.tg.answer(cb_id, "")
                self.friend_add_menu(tg_id, int(parts[1]))
                return
            if parts[0] == "fapage":
                self.tg.answer(cb_id, "")
                self.friend_add_menu(tg_id, int(parts[1]))
                return
            if parts[0] == "freq":
                self.tg.answer(cb_id, "Заявка")
                self.friend_request(tg_id, int(parts[1]))
                return
            if parts[0] == "facc":
                self.tg.answer(cb_id, "Принято")
                self.friend_accept(tg_id, int(parts[1]))
                return
            if parts[0] == "sdel":
                self.tg.answer(cb_id, "Удаляю")
                self.spravka_delete(tg_id, int(parts[1]))
                return
            if parts[0] == "fdec":
                self.tg.answer(cb_id, "Отклонено")
                self.friend_decline(tg_id, int(parts[1]))
                return
            if parts[0] == "fdel":
                self.tg.answer(cb_id, "")
                self.friend_remove_prompt(tg_id, int(parts[1]))
                return
            if parts[0] == "fdel2":
                self.tg.answer(cb_id, "Удаляю")
                self.friend_remove(tg_id, int(parts[1]))
                return
            if parts[0] == "fmark":
                self.tg.answer(cb_id, "")
                self.friend_mark_menu(tg_id, int(parts[1]))
                return
            if parts[0] == "fall":
                self.tg.answer(cb_id, "Записываю")
                self.friend_mark_all(tg_id, int(parts[1]), {
                    "p": "present", "r": "absent_respectful", "n": "absent_disrespectful"
                }[parts[2]])
                return
            if parts[0] == "fdetail":
                self.tg.answer(cb_id, "")
                self.friend_detail(tg_id, int(parts[1]))
                return
            if parts[0] == "fatt":
                self.tg.answer(cb_id, "Записал")
                self.friend_single(tg_id, int(parts[1]), int(parts[2]), {
                    "p": "present", "r": "absent_respectful", "n": "absent_disrespectful"
                }[parts[3]])
                return
            if parts[0] == "undo":
                ok, msg = self.undo_last(tg_id)
                self.tg.answer(cb_id, msg, not ok)
                if ok and msg_chat_id and msg_id:
                    self.tg.delete(msg_chat_id, msg_id)
                return
            if not self.is_owner(tg_id):
                self.tg.answer(cb_id, "Только староста", True)
                return
            if parts[0] == "open":
                self.tg.answer(cb_id, "")
                self.open_lesson(tg_id, int(parts[1]))
            elif parts[0] == "dm":
                self.tg.answer(cb_id, "")
                self.dm_start(tg_id, int(parts[1]))
            elif parts[0] == "dmpage":
                self.tg.answer(cb_id, "")
                self.dm_menu(tg_id, int(parts[1]))
            elif parts[0] == "sync":
                self.tg.answer(cb_id, "Обновляю")
                self.sync(tg_id)
            elif parts[0] == "today":
                self.tg.answer(cb_id, "")
                self.today(tg_id)
            elif parts[0] == "present":
                self.tg.answer(cb_id, "")
                self.present(tg_id, int(parts[1]))
            elif parts[0] == "bulk":
                self.tg.answer(cb_id, "")
                self.bulk(tg_id, int(parts[1]), parts[2], parts[3])
            elif parts[0] == "bulkday":
                self.tg.answer(cb_id, "")
                self.bulk_day(tg_id, parts[2])
            elif parts[0] == "call":
                self.tg.answer(cb_id, "")
                self.call(tg_id, int(parts[1]))
            elif parts[0] == "write":
                self.tg.answer(cb_id, "")
                self.write_preview(tg_id, int(parts[1]))
            elif parts[0] == "confirm_write":
                self.tg.answer(cb_id, "")
                self.confirm_write(tg_id, int(parts[1]))
            elif parts[0] == "topic":
                self.tg.answer(cb_id, "")
                self.topic_start(tg_id, int(parts[1]))
            else:
                self.tg.answer(cb_id, "Неизвестная кнопка", True)
        except (KeyError, IndexError, ValueError):
            self.tg.answer(cb_id, "Кнопка устарела", True)

    # ---- loop -------------------------------------------------------------
    def _dispatch_update(self, upd: dict) -> None:
        if "message" in upd:
            uid = int((upd["message"].get("from") or {}).get("id") or 0)
        elif "callback_query" in upd:
            uid = int((upd["callback_query"].get("from") or {}).get("id") or 0)
        else:
            uid = 0
        lock = self.user_locks.setdefault(uid, threading.Lock())
        with lock:
            try:
                if "message" in upd:
                    self.handle_message(upd["message"])
                elif "callback_query" in upd:
                    self.handle_callback(upd["callback_query"])
            except Exception as exc:  # noqa: BLE001
                LOG.exception("update failed: %s", exc)

    def _maintenance_loop(self) -> None:
        while True:
            try:
                self.maybe_daily()
                self.maybe_nudge()
                self.maybe_push()
                self.maybe_backup()
                self.maybe_end()
            except Exception as exc:  # noqa: BLE001
                LOG.exception("maintenance failed: %s", exc)
            time.sleep(15)

    def run(self) -> None:
        me = self.tg.call("getMe")
        self.username = str((me or {}).get("username") or "")
        LOG.info("bot @%s started", self.username)
        try:
            self.tg.call("setMyCommands", commands=[
                {"command": "menu", "description": "Главное меню"},
                {"command": "me", "description": "Отметиться на парах"},
                {"command": "today", "description": "Сводка (староста)"},
                {"command": "sync", "description": "Обновить расписание"},
                {"command": "topics", "description": "Темы занятий"},
                {"command": "stats", "description": "Статистика"},
                {"command": "spravka", "description": "Справка"},
                {"command": "regcode", "description": "Код регистрации"},
                {"command": "dm", "description": "Написать студенту"},
                {"command": "friends", "description": "Друзья"},
                {"command": "resetme", "description": "Сбросить неверное ФИО"},
                {"command": "help", "description": "Помощь"},
            ])
        except RuntimeError as exc:
            LOG.warning("setMyCommands: %s", exc)
        self.apply_subgroups()
        threading.Thread(
            target=self._maintenance_loop,
            name="maintenance",
            daemon=True,
        ).start()
        sd_notify("READY=1")
        while True:
            sd_notify("WATCHDOG=1")
            try:
                updates = self.tg.get_updates(self.offset) or []
            except RuntimeError as exc:
                LOG.warning("getUpdates: %s", exc)
                sd_notify("WATCHDOG=1")
                time.sleep(3)
                continue
            for upd in updates:
                self.offset = max(self.offset, int(upd.get("update_id") or 0) + 1)
                self.update_pool.submit(self._dispatch_update, upd)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )
    load_env(ENV_FILE)
    faulthandler.enable()
    cfg = Config.from_env()
    if not cfg.token:
        sys.exit("BOT_TOKEN не задан в .env")
    db = Db()
    Bot(cfg, db).run()


if __name__ == "__main__":
    main()
