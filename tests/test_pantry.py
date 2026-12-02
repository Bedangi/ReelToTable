import unittest
from unittest.mock import patch

from backend import main as reeltotable


class FakeCursor:
    def __init__(self, documents):
        self.documents = documents

    def sort(self, ordering):
        fields = ordering if isinstance(ordering, list) else [(ordering, 1)]
        for field, direction in reversed(fields):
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
        def nested_values(value, path):
            if not path:
                return [value]
            if isinstance(value, list):
                return [
                    nested
                    for child in value
                    for nested in nested_values(child, path)
                ]
            if not isinstance(value, dict) or path[0] not in value:
                return []
            return nested_values(value[path[0]], path[1:])

        for field, expected in query.items():
            values = nested_values(document, field.split("."))
            if isinstance(expected, dict):
                if "$gt" in expected and not any(value > expected["$gt"] for value in values):
                    return False
                if "$gte" in expected and not any(value >= expected["$gte"] for value in values):
                    return False
                if "$lte" in expected and not any(value <= expected["$lte"] for value in values):
                    return False
            elif expected not in values:
                return False
        return True

    def find(self, query, session=None):
        return FakeCursor([
            document for document in self.documents if self.matches(document, query)
        ])

    async def find_one(self, query, session=None):
        return next(
            (document for document in self.documents if self.matches(document, query)),
            None,
        )

    async def update_one(self, query, update, session=None):
        for document in self.documents:
            if self.matches(document, query):
                for field, amount in update["$inc"].items():
                    document[field] += amount
                return type("UpdateResult", (), {"matched_count": 1})()
        return type("UpdateResult", (), {"matched_count": 0})()

    async def insert_one(self, document, session=None):
        self.documents.append(dict(document))

    async def delete_one(self, query, session=None):
        for index, document in enumerate(self.documents):
            if self.matches(document, query):
                self.documents.pop(index)
                return type("DeleteResult", (), {"deleted_count": 1})()
        return type("DeleteResult", (), {"deleted_count": 0})()

    async def update_many(self, query, update, session=None):
        modified_count = 0
        batch_id = update["$pull"]["ingredients.$[].allocations"]["batchId"]
        for document in self.documents:
            if not self.matches(document, query):
                continue
            for ingredient in document.get("ingredients", []):
                allocations = ingredient.get("allocations", [])
                ingredient["allocations"] = [
                    allocation for allocation in allocations
                    if allocation.get("batchId") != batch_id
                ]
            modified_count += 1
        return type("UpdateResult", (), {"modified_count": modified_count})()


class FakeDatabase:
    def __init__(self, batches):
        self.pantry_batches = FakeCollection(batches)
        self.pantry_deductions = FakeCollection()


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def with_transaction(self, callback):
        return await callback(self)


class FakeMongoClient:
    async def start_session(self):
        return FakeSession()


def pantry_batches():
    return [
        {
            "_id": "oldest",
            "id": "oldest",
            "userId": "user-1",
            "normalizedName": "paneer",
            "unit": "g",
            "purchaseDate": "2025-01-01",
            "createdAt": "2025-01-01T10:00:00+00:00",
            "remainingQuantity": 200.0,
        },
        {
            "_id": "next",
            "id": "next",
            "userId": "user-1",
            "normalizedName": "paneer",
            "unit": "g",
            "purchaseDate": "2025-01-02",
            "createdAt": "2025-01-02T10:00:00+00:00",
            "remainingQuantity": 300.0,
        },
        {
            "_id": "future",
            "id": "future",
            "userId": "user-1",
            "normalizedName": "paneer",
            "unit": "g",
            "purchaseDate": "2025-01-04",
            "createdAt": "2025-01-04T10:00:00+00:00",
            "remainingQuantity": 500.0,
        },
    ]


class PantryNormalizationTests(unittest.TestCase):
    def test_normalizes_mass_and_volume_units(self):
        self.assertEqual(reeltotable.normalize_pantry_quantity(0.5, "kg"), (500.0, "g"))
        self.assertEqual(reeltotable.normalize_pantry_quantity(1.25, "L"), (1250.0, "ml"))
        self.assertEqual(reeltotable.normalize_pantry_quantity(250, "millilitres"), (250, "ml"))

    def test_normalizes_names_without_merging_distinct_units(self):
        self.assertEqual(reeltotable.normalize_pantry_item_name("Paneer (cubed)"), "paneer")
        self.assertEqual(reeltotable.normalize_pantry_item_name("  Red-chili, flakes "), "red chili flake")
        self.assertEqual(reeltotable.normalize_pantry_item_name("Onions, finely chopped"), "onion")
        self.assertEqual(reeltotable.normalize_pantry_item_name("Garlic cloves"), "garlic")
        self.assertNotEqual(
            reeltotable.normalize_pantry_quantity(1, "cup")[1],
            reeltotable.normalize_pantry_quantity(1, "g")[1],
        )

    def test_dish_signature_matches_normalized_equivalent_quantities(self):
        kilograms = {
            "ingredients": [{"name": "Paneer (cubed)", "quantity": 0.25, "unit": "kg"}]
        }
        grams = {
            "ingredients": [{"name": "paneer", "quantity": 250, "unit": "g"}]
        }
        self.assertEqual(
            reeltotable.pantry_dish_signature(kilograms),
            reeltotable.pantry_dish_signature(grams),
        )


class PantryAllocationTests(unittest.IsolatedAsyncioTestCase):
    async def test_deleting_stock_removes_batch_and_its_meal_allocations(self):
        database = FakeDatabase(pantry_batches())
        database.pantry_deductions.documents.append({
            "userId": "user-1",
            "date": "2025-01-03",
            "dishId": "dish-1",
            "ingredients": [{
                "name": "Paneer",
                "allocations": [
                    {"batchId": "oldest", "quantity": 100.0},
                    {"batchId": "next", "quantity": 25.0},
                ],
            }],
        })
        with (
            patch.object(reeltotable, "mongo_db", database),
            patch.object(reeltotable, "mongo_client", FakeMongoClient()),
        ):
            result = await reeltotable.delete_pantry_stock("oldest", {"id": "user-1"})

        self.assertEqual(result, {"deleted": True, "id": "oldest"})
        self.assertNotIn(
            "oldest",
            [batch["id"] for batch in database.pantry_batches.documents],
        )
        self.assertEqual(
            database.pantry_deductions.documents[0]["ingredients"][0]["allocations"],
            [{"batchId": "next", "quantity": 25.0}],
        )

    async def test_deducts_oldest_batches_and_restores_them(self):
        database = FakeDatabase(pantry_batches())
        dish = {
            "id": "dish-1",
            "name": "Paneer",
            "ingredients": [{"name": "Paneer (cubed)", "quantity": 0.35, "unit": "kg"}],
        }
        with patch.object(reeltotable, "mongo_db", database):
            shortages = await reeltotable.deduct_pantry_dish(
                "user-1", "2025-01-03", dish, object(), "2025-01-03T12:00:00+00:00"
            )
            self.assertEqual(shortages, [])
            remaining = {
                batch["id"]: batch["remainingQuantity"]
                for batch in database.pantry_batches.documents
            }
            self.assertEqual(remaining, {"oldest": 0.0, "next": 150.0, "future": 500.0})

            await reeltotable.restore_pantry_dish(
                "user-1", "2025-01-03", "dish-1", object()
            )
            restored = {
                batch["id"]: batch["remainingQuantity"]
                for batch in database.pantry_batches.documents
            }
            self.assertEqual(restored, {"oldest": 200.0, "next": 300.0, "future": 500.0})
            self.assertEqual(database.pantry_deductions.documents, [])

    async def test_reports_shortage_without_deducting_future_purchases(self):
        database = FakeDatabase(pantry_batches())
        dish = {
            "id": "dish-2",
            "name": "Paneer",
            "ingredients": [{"name": "Paneer", "quantity": 600, "unit": "g"}],
        }
        with patch.object(reeltotable, "mongo_db", database):
            shortages = await reeltotable.deduct_pantry_dish(
                "user-1", "2025-01-03", dish, object(), "2025-01-03T12:00:00+00:00"
            )
        self.assertEqual(shortages, [{"name": "Paneer", "quantity": 100.0, "unit": "g"}])
        remaining = {
            batch["id"]: batch["remainingQuantity"]
            for batch in database.pantry_batches.documents
        }
        self.assertEqual(remaining, {"oldest": 0.0, "next": 0.0, "future": 500.0})


if __name__ == "__main__":
    unittest.main()
