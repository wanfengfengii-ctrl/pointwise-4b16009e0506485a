import json
from concurrent.futures import ThreadPoolExecutor
import unittest

from tests.support import Gate, RehearsalCase


class OrdinaryFadeControl(RehearsalCase):
    def test_independent_adjustments_can_arrive_after_local(self):
        self.prepare(30)
        lost = self.relay.arm(Gate("/command", matches={"action": "p1"}, drop_reply=True))
        pending = self.adjust("p1", 20)
        self.assertEqual(pending, {"status": "pending", "session": "R1", "action": "p1"})
        self.assertTrue(lost.committed_reply.is_set())

        held = self.relay.arm(Gate("/command", matches={"action": "p2"}, hold=True))
        with ThreadPoolExecutor(max_workers=1) as workers:
            delivery = workers.submit(self.adjust, "p2", 20)
            try:
                self.assertTrue(held.entered.wait(timeout=8))
                local = self.adjust("L", -5, onsite=True)
                self.assertEqual((local["seq"], local["level"]), (3, 45))
            finally:
                held.release.set()
            late = delivery.result(timeout=10)
        self.assertEqual((late["seq"], late["level"]), (4, 65))

        self.restart()
        first = self.receipt("p1")
        self.assertEqual((first["seq"], first["level"]), (2, 50))
        self.assertEqual(self.adjust("p1", 20), first)
        self.reject(404, "unknown_receipt", self.receipt, "P")
        current = self.current()
        self.assertEqual((current["seq"], current["level"]), (4, 65))
        print(json.dumps({"ordinary_control": {
            "first_after_restart": first, "local": local, "late": late, "current": current,
        }}, ensure_ascii=False))


if __name__ == "__main__":
    unittest.main(verbosity=2)
