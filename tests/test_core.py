import tempfile
import unittest
from datetime import date
from pathlib import Path

from bot import Bot, Config, is_regular_lesson, parse_day
from db import Db, normalize_fio


def cfg() -> Config:
    return Config(
        token="x", group_chat_id=-1, group_thread_id=0, owner_id=1,
        headman_fio="Дерновский Арсений Павлович", group_name="658304",
        iis_login="", iis_password="", iis_write=False, push_cooldown_min=10,
        daily_hour=8, daily_minute=10, nudge_hour=11, nudge_minute=30, nudge_max=4,
        end_hour=15, end_minute=0, timezone="Europe/Minsk",
    )


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Db(Path(self.tmp.name) / "test.sqlite3")
        self.db.sync_roster([
            {"studentId": 1, "fullName": "Иванов Иван Иванович", "educationInfo": {"status": None}},
            {"studentId": 2, "fullName": "Петров Пётр Петрович", "educationInfo": {"status": None}},
            {"studentId": 3, "fullName": "Сидоров Сидор Сидорович", "educationInfo": {"status": "EXPELLED"}},
        ])
        self.db.upsert_lesson({
            "lesson_id": 100, "term_hours_id": 1, "date": date.today().isoformat(),
            "subject": "АиЛОЦУ", "lesson_type": "ПЗ", "hours": 2, "subgroup": 0,
        })

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_normalize(self):
        self.assertEqual(normalize_fio("  Петров  Пётр. "), "петров петр")

    def test_roster_and_expelled(self):
        self.assertEqual(len(self.db.roster()), 2)
        self.assertIsNone(self.db.find_student_by_fio("Сидоров Сидор Сидорович"))

    def test_register_and_attendance(self):
        self.db.register(10, 1, 1, "student")
        self.assertEqual(self.db.student_by_telegram(10)["fio"], "Иванов Иван Иванович")
        self.assertTrue(self.db.active_spravka(1, date.today().isoformat()) is False)
        self.db.add_spravka(1, "2026-01-01", "2026-01-10")
        self.assertTrue(self.db.active_spravka(1, "2026-01-05"))
        self.assertFalse(self.db.active_spravka(1, "2026-01-11"))
        self.db.set_attendance(100, 1, "absent_respectful", "self")
        self.assertEqual(self.db.attendance_for(100)[1]["status"], "absent_respectful")

    def test_existing_iis_skip(self):
        self.db.add_iis_omissions([{"lesson_id": 100, "student_id": 1, "hours": 2, "respectful": False}])
        self.assertTrue(self.db.already_omitted(100, 1))
        self.assertFalse(self.db.already_omitted(100, 2))

    def test_parse_day(self):
        self.assertEqual(parse_day("08.12.2026"), "2026-12-08")
        self.assertEqual(parse_day("2026-12-08"), "2026-12-08")
        self.assertIsNone(parse_day("8 декабря"))

    def test_exam_filter(self):
        self.assertTrue(is_regular_lesson({"subject": "АиЛОЦУ", "lesson_type": "ПЗ"}))
        self.assertFalse(is_regular_lesson({"subject": "АиЛОЦУ", "lesson_type": "Экзамен"}))
        self.assertFalse(is_regular_lesson({"subject": "Логика", "lesson_type": "Зачёт"}))

    def test_registration_code(self):
        b = Bot(cfg(), self.db)
        self.assertFalse(b.registration_open())
        code, until = b.make_reg_code()
        self.assertTrue(b.registration_open())
        self.assertEqual(len(code), 8)
        self.db.set_setting("reg_code_until", "2000-01-01T00:00:00+03:00")
        self.assertFalse(b.registration_open())

    def test_friends_mutual(self):
        self.db.register(10, 1, 1, "student")
        self.db.register(20, 2, 1, "student")
        self.assertEqual(self.db.friend_request(1, 2), "sent")
        self.assertEqual(self.db.friend_status(1, 2), "pending")
        self.assertFalse(self.db.are_friends(1, 2))
        self.assertTrue(self.db.friend_accept(1, 2))
        self.assertTrue(self.db.are_friends(2, 1))
        self.assertEqual(len(self.db.friends(1)), 1)
        self.assertEqual(self.db.friend_request(1, 2), "already")
        self.assertFalse(self.db.are_friends(1, 3))
        self.assertTrue(self.db.friend_remove(1, 2))
        self.assertFalse(self.db.are_friends(1, 2))
        self.assertFalse(self.db.friend_remove(1, 2))

    def test_friend_request_offline(self):
        self.db.register(10, 1, 1, "student")
        b = Bot(cfg(), self.db)
        b.tg.send = lambda *args, **kwargs: None
        b.friend_request(10, 2)
        self.assertIsNone(self.db.friend_status(1, 2))

    def test_undo_mark(self):
        self.db.register(10, 1, 1, "student")
        b = Bot(cfg(), self.db)
        ok, _ = b.self_mark(10, 100, "present", "dm")
        self.assertTrue(ok)
        self.assertEqual(self.db.attendance_for(100)[1]["status"], "present")
        ok, _ = b.undo_last(10)
        self.assertTrue(ok)
        self.assertNotIn(1, self.db.attendance_for(100))
        b.self_mark(10, 100, "absent_respectful", "dm")
        b.self_mark(10, 100, "present", "dm")
        ok, _ = b.undo_last(10)
        self.assertTrue(ok)
        self.assertEqual(self.db.attendance_for(100)[1]["status"], "absent_respectful")

    def test_unregister_wrong_fio(self):
        self.db.register(10, 1, 1, "student")
        self.db.set_attendance(100, 1, "present", "self_dm")
        fio = self.db.unregister_student(1)
        self.assertEqual(fio, "Иванов Иван Иванович")
        self.assertIsNone(self.db.student_by_id(1)["telegram_id"])
        self.assertNotIn(1, self.db.attendance_for(100))
        self.assertEqual(self.db.student_by_id(1)["subgroup"], 0)

    def test_spravka_photo_and_suppression(self):
        self.db.register(10, 1, 1, "student")
        self.db.add_spravka(1, "2026-01-05", "2026-01-06", "", "FILE_ID")
        row = self.db.spravki(1)[0]
        self.assertEqual(row["photo_file_id"], "FILE_ID")
        self.assertTrue(self.db.active_spravka(1, "2026-01-05"))
        self.assertFalse(self.db.active_spravka(1, "2026-01-07"))
        self.db.set_attendance(100, 1, "absent_disrespectful", "self_dm")
        changed = self.db.apply_spravka(1, date.today().isoformat(), date.today().isoformat())
        self.assertEqual(changed, 1)
        self.assertEqual(self.db.attendance_for(100)[1]["status"], "absent_respectful")
        self.assertTrue(self.db.delete_spravka(int(row["id"]), 1))

    def test_texts_random_no_repeats(self):
        import texts
        texts.reset_bags()
        n = len(texts.NUDGE_LINES)
        first = [texts.pick("nudge", "1", texts.NUDGE_LINES) for _ in range(n)]
        self.assertEqual(len(set(first)), n)
        second = [texts.pick("nudge", "1", texts.NUDGE_LINES) for _ in range(n)]
        self.assertEqual(len(set(second)), n)
        self.assertNotEqual(first[-1], second[0])

    def test_texts_counter_persists(self):
        import texts
        texts.reset_bags()
        first = texts.pick("nudge", "1", texts.NUDGE_LINES, self.db)
        texts.reset_bags()
        second = texts.pick("nudge", "1", texts.NUDGE_LINES, self.db)
        self.assertNotEqual(first, second)

    def test_parse_dates(self):
        b = Bot(cfg(), self.db)
        self.assertEqual(b.parse_dates("12.12.2026 15.12.2026"), ["2026-12-12", "2026-12-15"])
        self.assertEqual(b.parse_dates("одна 12.12.2026"), ["2026-12-12"])
        self.assertEqual(b.parse_dates("нет дат"), [])

    def test_self_beats_friend(self):
        self.db.register(10, 1, 1, "student")
        self.db.set_attendance(100, 1, "absent_disrespectful", "friend:20")
        b = Bot(cfg(), self.db)
        ok, _ = b.self_mark(10, 100, "present", "dm")
        self.assertTrue(ok)
        self.assertEqual(self.db.attendance_for(100)[1]["status"], "present")
        self.assertEqual(self.db.attendance_for(100)[1]["source"], "self_dm")

    def test_edit_until_iis_push(self):
        b = Bot(cfg(), self.db)
        self.db.register(10, 1, 1, "student")
        self.db.set_attendance(100, 1, "absent_disrespectful", "self")
        ok, _ = b.self_mark(10, 100, "present")
        self.assertTrue(ok)
        self.db.add_iis_omissions([{"lesson_id": 100, "student_id": 1, "hours": 2, "respectful": False}])
        ok, msg = b.self_mark(10, 100, "present")
        self.assertFalse(ok)
        self.assertIn("ИИС", msg)


if __name__ == "__main__":
    unittest.main()
