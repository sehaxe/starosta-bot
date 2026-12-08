"""Thin IIS BSUIR client for the headman journal.

Only the endpoints the bot needs are implemented.  The write endpoint was
verified against the web cabinet: POST /headman/create takes
{"studentOmissionsHoursDtoList":[{"student":<iis id>,"hours":<int>}],
 "idLesson":<iis lesson id>}.  IIS stores only missed hours; the
respectful/unrespectful distinction is local to the bot.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar

BASE = "https://iis.bsuir.by/api/v1"
TIMEOUT = 20
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


class IisError(RuntimeError):
    pass


class IisAuthError(IisError):
    pass


class IisClient:
    def __init__(self, login: str, password: str) -> None:
        self.username = login.strip()
        self.password = password
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )

    def _request(self, path: str, method: str = "GET", payload: dict | None = None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            f"{BASE}{path}",
            data=data,
            method=method,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "User-Agent": UA,
                "Origin": "https://iis.bsuir.by",
                "Referer": "https://iis.bsuir.by/",
            },
        )
        try:
            with self.opener.open(req, timeout=TIMEOUT) as res:
                body = res.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            if exc.code == 280:
                try:
                    return json.loads(exc.read().decode("utf-8", "replace") or "{}")
                except json.JSONDecodeError:
                    return {}
            if exc.code in (401, 403):
                raise IisAuthError("ИИС не приняла логин или пароль") from exc
            if exc.code == 409:
                raise IisError("ИИС: конфликт запроса (возможно, пропуск уже стоит)") from exc
            raise IisError(f"ИИС ответила HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise IisError("ИИС не отвечает — проверь сеть") from exc
        if not body:
            return {}
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise IisError("ИИС вернула не JSON") from exc

    def login(self) -> None:
        self._request(
            "/auth/login",
            "POST",
            {"username": self.username, "password": self.password, "rememberDevice": False},
        )

    def headman_students(self) -> list[dict]:
        data = self._request("/headman/students")
        return data if isinstance(data, list) else []

    def headman_subjects(self) -> dict:
        data = self._request("/headman/subjects")
        return data if isinstance(data, dict) else {}

    def headman_data(self, term_hours_id: int) -> dict:
        data = self._request(f"/headman/data?termHoursId={int(term_hours_id)}")
        return data if isinstance(data, dict) else {}

    def create_omissions(self, lesson_id: int, entries: list[dict]) -> dict:
        """entries: [{"student": 563911, "hours": 2}, ...]"""
        if not entries:
            return {}
        data = self._request(
            "/headman/create",
            "POST",
            {"studentOmissionsHoursDtoList": entries, "idLesson": int(lesson_id)},
        )
        return data if isinstance(data, dict) else {}

    def set_topic(self, lesson_id: int, topic: str) -> dict:
        data = self._request(
            "/headman/lessons/topic",
            "PUT",
            {"lessonId": int(lesson_id), "topic": topic},
        )
        return data if isinstance(data, dict) else {}
