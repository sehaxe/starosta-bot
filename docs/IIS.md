# IIS endpoints used by the bot

Base: `https://iis.bsuir.by/api/v1`. Login: student ticket + password.

## Read

| Method | Path | Use |
|---|---|---|
| POST | `/auth/login` | session cookie |
| GET | `/headman/students` | roster, `studentId`, `fullName`, `educationInfo.status` |
| GET | `/headman/subjects` | term hours: `{"АиЛОЦУ":[{"id":1117902,"lessonTypeAbbrev":"ЛК"}]}` |
| GET | `/headman/data?termHoursId=...` | `lessons[]`, `attendance[]` with `lessonRecords` |

`attendance[].lessonRecords[lessonId]` is either `null` or:

```json
{"missedHours": 2, "respectfulOmission": true}
```

## Write omission

```http
POST /api/v1/headman/create
Content-Type: application/json

{
  "studentOmissionsHoursDtoList": [
    {"student": 563911, "hours": 2}
  ],
  "idLesson": 1601927
}
```

Captured from the web cabinet on 08.12.2026. IIS has no `respectful` field in this request; only hours and lesson id. The bot therefore stores the reason locally.

Once an omission is written, the bot has no endpoint to remove it. IIS itself does not expose a delete in the cabinet: removing a pushed omission requires the dean's office. The cabinet also appears to have its own time window for editing; the API returns an error after it closes. Treat every push as irreversible.

Before writing, the bot re-reads `/headman/data` and skips any `lessonRecords[lessonId]` that is already non-null.

## Write topic

```http
PUT /api/v1/headman/lessons/topic
Content-Type: application/json

{"lessonId": 1601927, "topic": "..."}
```

## Subgroups

`/headman/students` and `/headman/data` return `subGroup: null` for this group (checked 08.12.2026). The official subgroup split therefore comes from the group file `data/subgroups.json`, not from IIS.
