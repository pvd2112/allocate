"""Worker receipts for human launches and scripted invocations."""

import io
import json
import unittest
from contextlib import redirect_stdout

from allocator import receipt


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        network = {"subnet": "default", "create": False, "nat": "shared"}
        attempt = {
            "placement": {
                "region": "us-east4",
                "zone": "us-east4-a",
                "source": "capacity advisor",
                "checked_at": 100,
            },
            "network": network,
            "status": "allocated",
            "request_id": "request",
            "operation": "operation",
            "queue_seconds": 0,
        }
        self.lease = {
            "name": "worker",
            "project": "test",
            "zone": "us-east4-a",
            "machine": "machine",
            "model": "SPOT",
            "status": "allocated",
            "seconds": 3600,
            "deadline": 3700,
            "image": "ubuntu",
            "id": "1",
            "disk_id": "2",
            "lease": "lease",
            "attempts": [attempt],
            "network": network,
        }

    def render(self, kind="cpu", **options):
        with redirect_stdout(io.StringIO()) as output:
            receipt.emit(kind, self.lease, "direct command", **options)
        return output.getvalue()

    def test_generic_receipt_preserves_placement_network_and_connection(self):
        for kind in ("cpu", "gpu"):
            with self.subTest(kind=kind):
                text = self.render(kind)
                self.assertIn(f"{kind.upper()} worker", text)
                self.assertEqual("NVIDIA L4" in text, kind == "gpu")
                self.assertIn("Placement 1 · allocated", text)
                self.assertIn("Queue limit     00:00:00", text)
                self.assertIn("Cleanup         external", text)
                self.assertNotIn("\nSetup\n", text)
                self.assertTrue(text.endswith("Direct SSH\ndirect command\n\n"))

    def test_project_fallback_without_revision(self):
        self.lease.update(
            code_project="demo",
            branch="research",
            image_selection={"match": "fallback", "reason": "No verified image."},
            setup=["Environment ready · 118 packages"],
        )
        text = self.render()
        self.assertIn("Fallback · No verified image.", text)
        self.assertIn("Branch          research", text)
        self.assertNotIn("Commit", text)
        self.assertEqual(text.count("Environment ready · 118 packages"), 1)

    def test_library_versions_wrap_as_pairs_and_json_keeps_the_full_list(self):
        names = [f"package-{i} 1.2.3" for i in range(12)]
        setup = ["Libraries · " + " · ".join(names)]
        self.lease["setup"] = setup
        text = self.render()
        self.assertEqual(text.count("Libraries"), 1)
        for name in names:
            self.assertIn(name, text)
        rows = text.split("\nSetup\n")[1].split("\n\n")[0].splitlines()
        self.assertGreater(len(rows), 1)
        self.assertTrue(all(len(line) <= 88 for line in rows))
        self.assertEqual(json.loads(self.render(as_json=True))["setup"], setup)

    def test_only_the_human_receipt_abbreviates_changes(self):
        selection = {
            "match": "compatible",
            "reason": "Matching runtime.",
            "changes": [f"package{i}  1 → 2" for i in range(7)],
        }
        self.lease.update(
            code_project="project",
            branch="main",
            revision="a" * 40,
            image_selection=selection,
        )
        text = self.render()
        self.assertIn("a" * 40, text)
        self.assertIn("Compatible · Matching runtime.", text)
        self.assertIn("package4", text)
        self.assertNotIn("package5", text)
        self.assertIn("… and 2 more", text)
        with redirect_stdout(io.StringIO()) as plan:
            receipt.show_selection(selection)
        self.assertIn("package6", plan.getvalue())
        self.assertEqual(
            json.loads(self.render(as_json=True)),
            {**self.lease, "connect": "direct command"},
        )
        self.assertNotIn("connect", self.lease)
