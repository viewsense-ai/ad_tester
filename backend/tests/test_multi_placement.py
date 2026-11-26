import unittest

from pydantic import ValidationError

from app.schemas import AdScreenshotRequest, MultiPlacementRequest, PlacementTarget


class MultiPlacementRequestTests(unittest.TestCase):
    def test_targets_are_deduplicated_in_order(self):
        request = MultiPlacementRequest(
            url="https://example.com",
            targets=[
                PlacementTarget(publisher_id="24", slot_id="167"),
                PlacementTarget(publisher_id="24", slot_id="168"),
                PlacementTarget(publisher_id="24", slot_id="167"),
            ],
        )
        self.assertEqual(
            [(t.publisher_id, t.slot_id) for t in request.targets],
            [("24", "167"), ("24", "168")],
        )

    def test_rejects_non_digit_and_empty_targets(self):
        with self.assertRaises(ValidationError):
            PlacementTarget(publisher_id="24", slot_id="16a")
        with self.assertRaises(ValidationError):
            MultiPlacementRequest(url="https://example.com", targets=[])
        too_many = [
            PlacementTarget(publisher_id="24", slot_id=str(100 + i)) for i in range(41)
        ]
        with self.assertRaises(ValidationError):
            MultiPlacementRequest(url="https://example.com", targets=too_many)

    def test_from_single_keeps_options(self):
        single = AdScreenshotRequest(
            url="https://example.com",
            publisher_id="24",
            slot_id="167",
            capture_recording=True,
        )
        request = MultiPlacementRequest.from_single(single)
        self.assertEqual(len(request.targets), 1)
        self.assertEqual(
            (request.targets[0].publisher_id, request.targets[0].slot_id),
            ("24", "167"),
        )
        self.assertIs(request.capture_recording, True)


if __name__ == "__main__":
    unittest.main()
