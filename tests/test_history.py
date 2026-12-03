import unittest
from datetime import date

from backend import main as reeltotable


class HistorySummaryTests(unittest.TestCase):
    def test_calorie_badge_distinguishes_goal_met_from_over_target(self):
        self.assertEqual(reeltotable.calorie_goal_status(2100, 2200), "met")
        self.assertEqual(reeltotable.calorie_goal_status(2200, 2200), "met")
        self.assertEqual(reeltotable.calorie_goal_status(2201, 2200), "over")
        self.assertIsNone(reeltotable.calorie_goal_status(0, 2200))
        self.assertIsNone(reeltotable.calorie_goal_status(2100, None))

    def test_calories_sum_from_daily_dishes(self):
        meal_log = {
            "dishes": [
                {"totalKcal": 490},
                {"ingredients": [{"calories": 400}, {"calories": 125}]},
            ]
        }
        self.assertEqual(reeltotable.calories_for_meal_log(meal_log), 1015)

    def test_medicine_day_summary_reports_complete_and_missed_doses(self):
        schedules = [
            {
                "id": "daily-medicine",
                "name": "Daily Medicine",
                "gapDays": 0,
                "timesPerDay": 2,
                "foodTiming": "after",
                "startDate": "2026-12-01",
                "dosageNote": "",
            },
            {
                "id": "alternate-medicine",
                "name": "Alternate Day Medicine",
                "gapDays": 1,
                "timesPerDay": 1,
                "foodTiming": "before",
                "startDate": "2026-12-02",
                "dosageNote": "",
            },
        ]
        complete = reeltotable.medicine_progress_for_date(
            date(2026, 12, 2),
            schedules,
            {"daily-medicine": 2, "alternate-medicine": 1},
        )
        self.assertEqual(complete["status"], "complete")
        self.assertEqual((complete["dosesTaken"], complete["totalDoses"]), (3, 3))

        missed = reeltotable.medicine_progress_for_date(
            date(2026, 12, 4), schedules, {}
        )
        self.assertEqual(missed["status"], "missed")
        self.assertEqual((missed["dosesTaken"], missed["totalDoses"]), (0, 3))

        not_due = reeltotable.medicine_progress_for_date(
            date(2026, 11, 30), schedules, {}
        )
        self.assertIsNone(not_due["status"])
        self.assertEqual(not_due["totalDoses"], 0)


if __name__ == "__main__":
    unittest.main()
