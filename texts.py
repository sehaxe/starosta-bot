"""Тексты бота: короткие, с характером кота-старосты.

Выбор варианта детерминированный: hash(дата + кто + повод), поэтому у разных
людей в один день разные фразы, а один и тот же человек не видит одно и то же
дважды подряд. Никакой случайности в рантайме — тесты воспроизводимы.
"""

from __future__ import annotations

import hashlib
import json
import random
import threading

_mem: dict[tuple[str, str], str] = {}
_lock = threading.Lock()


MORNING_TAIL = [
    "Отметься до 11:30 — и я не приду. 🐾",
    "Я проверю. 🐾",
    "Кто отметится утром, тот свободен днём.",
]

NUDGE_LINES = [
    "Свободы воли не существует. Есть расписание и кнопка.",
    "Я не злюсь. Я просто жду.",
    "По данным бота сегодня ещё не отмечался.",
    "Отметься. Потом поговорим о детерминизме.",
    "Сегодня без тебя скучно.",
    "Кнопка ниже. Нажми, и я отстану.",
    "Ты где? Я волнуюсь, а я не умею.",
    "А Где мой Папа???",
]

CONFIRM = {
    "present": [
        "Записал. Хороший.",
        "Был. Принято.",
        "Отмечено. Свобода воли торжествует.",
    ],
    "absent_respectful": [
        "Записал: уважительная. Отдыхай.",
        "Уважительная. Болезнь — не выбор, в отличие от прогула.",
        "Принято: уважительная.",
    ],
    "absent_disrespectful": [
        "Записал: неуважительная. Смело.",
        "Неуважительная. Причины у тебя были, я их не сужу.",
        "Записал. Детерминизм: так было предопределено.",
    ],
}

UNDO = [
    "Передумал? Бывает. Записи нет.",
    "Отменил. Свобода воли существует, оказывается.",
    "Убрал. Журнал чист.",
]

SPRAVKA = [
    "Болеешь — отдыхай. Но я запомнил. 🩹",
    "Справка принята. В эти дни я молчу.",
    "Лечись. Журнал подождёт.",
]

WELCOME = [
    "Ты в списке. Теперь от меня не спрячешься.",
    "Добро пожаловать. Свобода воли закончилась на регистрации.",
    "Записал. Дальше только кнопки.",
]

UNKNOWN = [
    "Не понял. Ещё раз, по-человечески.",
    "Не понял. /help — там всё.",
    "Мимо. Попробуй ещё.",
]


def _load(store, key: str) -> dict | None:
    raw = store.setting(key, "") if store is not None else _mem.get(key, "")
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or "order" not in data:
        return None
    return data


def _save(store, key: str, data: dict) -> None:
    raw = json.dumps(data)
    if store is not None:
        store.set_setting(key, raw)
    else:
        _mem[key] = raw


def pick(bucket: str, who: str, options: list[str], store=None) -> str:
    """Рандом без повторов: мешок индексов перемешивается и опустошается,
    только потом набирается новый круг.

    Порядок случайный, но каждая фраза выпадает ровно один раз за круг,
    и первая фраза нового круга не совпадает с последней прошлого.
    Состояние мешка лежит в базе, поэтому перезапуск бота его не сбрасывает.
    """
    if not options:
        return ""
    key = f"txt:{bucket}:{who}"
    with _lock:
        state = _load(store, key)
        size = len(options)
        if not state or state.get("i", 0) >= len(state.get("order") or []):
            cycle = int((state or {}).get("cycle", 0)) + 1
            order = list(range(size))
            seed = int(hashlib.sha1(f"{bucket}|{who}|{cycle}".encode()).hexdigest(), 16)
            random.Random(seed).shuffle(order)
            last = (state or {}).get("last")
            if last is not None and size > 1 and order[0] == last:
                order[0], order[1] = order[1], order[0]
            state = {"order": order, "i": 0, "cycle": cycle, "last": last}
        idx = state["order"][state["i"]]
        state["i"] += 1
        state["last"] = idx
        _save(store, key, state)
    return options[idx % size]


def reset_bags() -> None:
    with _lock:
        _mem.clear()
