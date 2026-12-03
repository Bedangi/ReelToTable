import unittest
from datetime import date
from unittest.mock import patch

from fastapi import HTTPException

from backend import main as reeltotable


class FakeCursor:
    def __init__(self, documents):
        self.documents = documents

    def sort(self, field, direction=1):
        self.documents.sort(
            key=lambda document: document.get(field),
            reverse=direction < 0,
        )
        return self

    def __aiter__(self):
        self.index = 0
        return self

    async def __anext__(self):
        if self.index >= len(self.documents):
            raise StopAsyncIteration
        document = self.documents[self.index]
        self.index += 1
        return document


class FakeCollection:
    def __init__(self, documents=None):
        self.documents = documents or []

    @staticmethod
    def matches(document, query):
        for field, expected in query.items():
            value = document.get(field)
            if isinstance(expected, dict):
                if "$lt" in expected and not value < expected["$lt"]:
                    return False
            elif expected != value:
                return False
        return True

    async def find_one(self, query):
        return next(
            (document for document in self.documents if self.matches(document, query)),
            None,
        )

    def find(self, query):
        return FakeCursor([
            document for document in self.documents if self.matches(document, query)
        ])

    async def insert_one(self, document):
        self.documents.append(dict(document))

    async def update_one(self, query, update):
        for document in self.documents:
            if not self.matches(document, query):
                continue
            for field, amount in update.get("$inc", {}).items():
                document[field] = document.get(field, 0) + amount
            document.update(update.get("$set", {}))
            return type("UpdateResult", (), {"matched_count": 1})()
        return type("UpdateResult", (), {"matched_count": 0})()


class FakeDatabase:
    def __init__(self, medicine):
        self.medicines = FakeCollection([medicine])
        self.medicine_dose_logs = FakeCollection()


def scheduled_medicine(gap_days=0, times_per_day=3):
    return {
        "id": "medicine-1",
        "userId": "user-1",
        "name": "Example Medicine",
        "gapDays": gap_days,
        "timesPerDay": times_per_day,
        "foodTiming": "after",
        "startDate": "2026-12-01",
        "dosageNote": "As prescribed",
        "createdAt": "2026-12-01T10:00:00+00:00",
    }


class MedicineScheduleTests(unittest.TestCase):
    def test_gap_days_determine_repeating_due_dates(self):
        medicine = scheduled_medicine(gap_days=2)
        self.assertEqual(
            reeltotable.medicine_schedule_dates(medicine, date(2026, 12, 1)),
            (True, date(2026, 12, 1)),
        )
        self.assertEqual(
            reeltotable.medicine_schedule_dates(medicine, date(2026, 12, 3)),
            (False, date(2026, 12, 4)),
        )
        self.assertEqual(
            reeltotable.medicine_schedule_dates(medicine, date(2026, 12, 4)),
            (True, date(2026, 12, 4)),
        )
        self.assertEqual(
            reeltotable.medicine_schedule_dates(medicine, date(2026, 12, 5)),
            (False, date(2026, 12, 7)),
        )
        self.assertEqual(
            reeltotable.medicine_schedule_dates(medicine, date(2026, 11, 30)),
            (False, date(2026, 12, 1)),
        )


class MedicineDoseTests(unittest.IsolatedAsyncioTestCase):
    async def test_daily_view_returns_due_schedule_and_dose_progress(self):
        database = FakeDatabase(scheduled_medicine(times_per_day=3))
        database.medicine_dose_logs.documents.append({
            "userId": "user-1",
            "medicineId": "medicine-1",
            "date": "2026-12-03",
            "dosesTaken": 1,
        })
        with patch.object(reeltotable, "mongo_db", database):
            result = await reeltotable.get_medicines(
                "2026-12-03", {"id": "user-1"}
            )

        self.assertEqual(result["completedDoses"], 1)
        self.assertEqual(result["totalDoses"], 3)
        self.assertEqual(result["todayChecklist"][0]["dosesTaken"], 1)
        self.assertEqual(result["todayChecklist"][0]["timesPerDay"], 3)

    async def test_each_check_records_exactly_one_dose_up_to_daily_limit(self):
        database = FakeDatabase(scheduled_medicine(times_per_day=3))
        with patch.object(reeltotable, "mongo_db", database):
            first = await reeltotable.record_medicine_dose(
                "medicine-1",
                reeltotable.MedicineDoseRecord(date=date(2026, 12, 3)),
                {"id": "user-1"},
            )
            second = await reeltotable.record_medicine_dose(
                "medicine-1",
                reeltotable.MedicineDoseRecord(date=date(2026, 12, 3)),
                {"id": "user-1"},
            )
            third = await reeltotable.record_medicine_dose(
                "medicine-1",
                reeltotable.MedicineDoseRecord(date=date(2026, 12, 3)),
                {"id": "user-1"},
            )
            repeated = await reeltotable.record_medicine_dose(
                "medicine-1",
                reeltotable.MedicineDoseRecord(date=date(2026, 12, 3)),
                {"id": "user-1"},
            )

        self.assertEqual([first["dosesTaken"], second["dosesTaken"], third["dosesTaken"]], [1, 2, 3])
        self.assertEqual([first["complete"], second["complete"], third["complete"]], [False, False, True])
        self.assertEqual(repeated["dosesTaken"], 3)
        self.assertEqual(len(database.medicine_dose_logs.documents), 1)

    async def test_dose_cannot_be_recorded_on_a_non_due_day(self):
        database = FakeDatabase(scheduled_medicine(gap_days=2))
        with patch.object(reeltotable, "mongo_db", database):
            with self.assertRaises(HTTPException) as error:
                await reeltotable.record_medicine_dose(
                    "medicine-1",
                    reeltotable.MedicineDoseRecord(date=date(2026, 12, 2)),
                    {"id": "user-1"},
                )
        self.assertEqual(error.exception.status_code, 409)
