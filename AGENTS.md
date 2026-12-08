# AGENTS.md — starosta-bot

## Contract

- Python 3.11+, stdlib only. No frameworks, no new dependencies without a measured reason.
- `bot.py` owns Telegram UI and scenarios. `db.py` owns SQL and invariant. `iis.py` owns IIS HTTP.
- Never write directly to IIS outside `iis.py`.
- Never overwrite an existing IIS omission: read `/headman/data` first and skip students who already have a record for that lesson.
- IIS stores hours only. `respectful` / `disrespectful` is local and must stay in SQLite.
- Every owner action writes to `audit`.
- `.env`, `data/*.sqlite3`, `data/subgroups.json` are private. Do not commit, log, or print them.

## Product rules

- Default path = fewest taps: all present / all absent, then "Подробнее" for the exception.
- A student may correct their own mark until the starosta pushes it to IIS. After push only the starosta can change it.
- Existing starosta marks cannot be overwritten by a student.
- A student must be in the lesson roster (subgroup) to mark themselves.
- The daily message is 08:00 Europe/Minsk; reminder 18:00; one per day.
- No mass tagging, no public shaming: statistics are visible to the starosta.

## Verification

```bash
python3 -m unittest discover -s tests -v
python3 -m py_compile bot.py db.py iis.py
systemctl --user status starosta-bot.service
```

Any claim about IIS write must name the endpoint, the payload and the lesson id used.
