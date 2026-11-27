"""核对求助归并、派发与接岗确认。"""

import copy
import threading
import unittest

from bench import listen, observations, read
from dispatch import Ledger, Notifier, follow, render


def scene_ledger():
    ledger = Ledger(read("devices.json"), read("policy.json"))
    for row in observations():
        ledger.feed(row)
    return ledger


def radio(seq, device="E", radio_at=0, arrived=1, boot=1, counter=1,
          button="help", zone="east", level=4, worn="band", target=None):
    row = {
        "seq": seq, "device": device, "kind": "radio", "radio_at": radio_at,
        "arrived": arrived, "worn": worn, "boot": boot, "counter": counter,
        "button": button, "zone": zone, "level": level,
    }
    if target:
        row["target"] = target
    return row


def allow(seq, at, version="v1"):
    return {"seq": seq, "device": "desk", "kind": "allow", "at": at, "version": version, "worn": "band"}


def duty(seq, at, console, kind="off_duty"):
    return {"seq": seq, "device": "desk", "kind": kind, "at": at, "console": console}


def claim(seq, device, at, boot, call=1, case="case-X"):
    return {"seq": seq, "device": device, "kind": "claim", "at": at, "boot": boot, "call": call, "case": case}


def contact(seq, device, at, boot, call=1, case="case-X", result="checked"):
    return {"seq": seq, "device": device, "kind": "contact", "at": at, "boot": boot,
            "call": call, "case": case, "ref": "desk-contact", "result": result}


class SceneTest(unittest.TestCase):
    """用项目自带观测回放完整叙事。"""

    def setUp(self):
        self.ledger = scene_ledger()
        self.case_a = self.ledger.cases[("band", 2, 1)]
        self.case_b = self.ledger.cases[("band", 3, 1)]

    def test_press_identity(self):
        # 重启后计数重开：(2,1) 与 (3,1) 是两案；自检与取消不立案
        self.assertEqual(set(self.ledger.cases), {("band", 2, 1), ("band", 3, 1)})
        self.assertEqual(self.ledger.health["band"]["seq"], 9)

    def test_case_a(self):
        case = self.case_a
        self.assertEqual(case.version, "v1")          # 按键发生时刻有效的授权
        self.assertEqual(case.assignees, ["night"])
        self.assertTrue(case.manual_review)           # 在派任务遇上本次求助的取消
        self.assertEqual(case.cancel_evidence, [8])
        self.assertEqual(case.closed["by"], "night")  # 停岗后确认通道仍保留
        self.assertEqual(case.closed["seq"], 12)      # 现场核对才结案
        self.assertEqual(case.closed["result"], "checked")

    def test_case_b(self):
        case = self.case_b
        self.assertEqual(case.version, "v2")
        self.assertEqual(case.assignees, ["rover"])
        self.assertEqual(case.confirmed["zone"], "east-gate")
        self.assertEqual(case.closed["seq"], 14)

    def test_offers(self):
        self.assertEqual({o["terminal"] for o in self.case_a.offers}, {"night", "rover"})
        # v2 只向 rover 披露，且 night 已停岗：宁晚勿错，不往停岗的地方误派
        self.assertEqual([o["terminal"] for o in self.case_b.offers], ["rover"])

    def test_delivered_is_not_confirmed(self):
        # 110 已投递，143 才结案：投递不结束案件
        self.assertEqual(self.case_a.offers[0]["at"], 110)
        self.assertEqual(self.case_a.closed["at"], 143)

    def test_maintain_after_repeat(self):
        kinds = [a["kind"] for a in self.ledger.audit if a.get("case") == "band#3:1"]
        self.assertIn("maintain", kinds)              # seq11 再次听见 → 维持原任务

    def test_no_stale(self):
        self.assertEqual([a for a in self.ledger.audit if a["kind"].startswith("stale")], [])

    def test_alias(self):
        self.assertEqual(self.ledger.alias["case-A"], ("band", 2, 1))
        self.assertEqual(self.ledger.alias["case-B"], ("band", 3, 1))

    def test_candidates_expire_and_confirm(self):
        # 现场确认后，较早的接收报告不再改变候选
        self.assertEqual(self.ledger.candidates(self.case_b, 150), {"east-gate"})
        # 超出观察时效的证据不计入候选
        self.assertEqual(self.ledger.candidates(self.case_a, 200), set())

    def test_report_render(self):
        text = render(self.ledger.report())
        self.assertIn("band#2:1", text)
        self.assertIn("人工核对", text)
        self.assertIn("east-gate", text)


class RuleTest(unittest.TestCase):
    """用合成观测逐条核对判定规则。"""

    def setUp(self):
        self.devices = read("devices.json")
        self.policy = read("policy.json")

    def ledger(self, rows, policy=None):
        ledger = Ledger(self.devices, policy or self.policy)
        for row in rows:
            ledger.feed(row)
        return ledger

    def test_ttl_blocks_claim(self):
        policy = copy.deepcopy(self.policy)
        policy["timeout_s"] = 200
        rows = [allow(1, 0), radio(2, radio_at=0, arrived=1), claim(3, "rover", 50, 1)]
        ledger = self.ledger(rows, policy)
        self.assertEqual(ledger.cases[("band", 1, 1)].claims, [])
        reasons = [a["reason"] for a in ledger.audit if a["kind"] == "claim_rejected"]
        self.assertIn("证据不覆盖该岗", reasons)

    def test_capability_blocks_zone(self):
        # W 的能力不含 east，报告不计入候选
        rows = [allow(1, 0), radio(2, device="W", zone="east", radio_at=0, arrived=1)]
        ledger = self.ledger(rows)
        case = ledger.cases[("band", 1, 1)]
        self.assertFalse(case.receptions[0]["capable"])
        self.assertEqual(case.offers, [])

    def test_off_duty_claim_rejected(self):
        rows = [allow(1, 0), radio(2, radio_at=0, arrived=1), duty(3, 5, "rover"), claim(4, "rover", 6, 1)]
        ledger = self.ledger(rows)
        self.assertEqual(ledger.cases[("band", 1, 1)].claims, [])

    def test_late_claim_and_backup(self):
        rows = [
            allow(1, 0),
            radio(2, radio_at=0, arrived=1),
            claim(3, "night", 40, 1),   # 过受理截止且非候补 → 拒绝
            claim(4, "rover", 41, 1),   # 候补联系人 → 受理
        ]
        ledger = self.ledger(rows)
        case = ledger.cases[("band", 1, 1)]
        self.assertEqual(case.assignees, ["rover"])
        self.assertTrue(case.claims[0]["late"])
        self.assertTrue(case.escalated)

    def test_unclaimed_cancel_closes(self):
        rows = [
            allow(1, 0),
            radio(2, radio_at=0, arrived=1),
            radio(3, counter=2, button="cancel", radio_at=2, arrived=3, target={"boot": 1, "counter": 1}),
        ]
        ledger = self.ledger(rows)
        case = ledger.cases[("band", 1, 1)]
        self.assertIsNotNone(case.cancelled)
        self.assertIsNone(case.closed)

    def test_stale_cancel_after_close(self):
        rows = [
            allow(1, 0),
            radio(2, radio_at=0, arrived=1),
            claim(3, "rover", 5, 1),
            contact(4, "rover", 10, 1),
            radio(5, counter=2, button="cancel", radio_at=11, arrived=12, target={"boot": 1, "counter": 1}),
        ]
        ledger = self.ledger(rows)
        case = ledger.cases[("band", 1, 1)]
        self.assertEqual(case.closed["result"], "checked")
        self.assertFalse(case.manual_review)
        self.assertIn("stale_cancel", [a["kind"] for a in ledger.audit])

    def test_contact_requires_claim(self):
        rows = [allow(1, 0), radio(2, radio_at=0, arrived=1), contact(3, "rover", 5, 1)]
        ledger = self.ledger(rows)
        self.assertIsNone(ledger.cases[("band", 1, 1)].closed)

    def test_duplicate_ignored(self):
        rows = [allow(1, 0), radio(2, radio_at=0, arrived=1), radio(3, radio_at=0, arrived=2)]
        ledger = self.ledger(rows)
        case = ledger.cases[("band", 1, 1)]
        self.assertEqual(len(case.receptions), 1)
        self.assertIn("duplicate", [a["kind"] for a in ledger.audit])

    def test_supplementary_from_second_receiver(self):
        # 两个接收器带回同一按键：补充接收，候选站区取并集，不为发单随意选一处
        rows = [allow(1, 0), radio(2, radio_at=0, arrived=1),
                radio(3, device="W", zone="east-gate", radio_at=1, arrived=2)]
        ledger = self.ledger(rows)
        case = ledger.cases[("band", 1, 1)]
        self.assertEqual(len(ledger.cases), 1)
        self.assertEqual(ledger.candidates(case, 2), {"east", "east-gate"})

    def test_onsite_overrides_stronger_earlier(self):
        # 较强但更早的接收报告不能替代后来的现场确认
        rows = [
            allow(1, 0),
            radio(2, radio_at=0, arrived=1, zone="east", level=4),
            radio(3, device="W", zone="west", level=8, radio_at=1, arrived=2),
            claim(4, "rover", 5, 1),
            {"seq": 5, "device": "rover", "kind": "locate", "at": 6, "case": "case-X",
             "zone": "east", "source": "onsite"},
        ]
        ledger = self.ledger(rows)
        self.assertEqual(ledger.candidates(ledger.cases[("band", 1, 1)], 7), {"east"})

    def test_reassign_after_off_duty(self):
        rows = [
            allow(1, 0),
            radio(2, radio_at=0, arrived=1),
            claim(3, "night", 5, 1),
            duty(4, 8, "night"),
            radio(5, radio_at=9, arrived=10),   # 再次听见，接岗人已停岗 → 换岗
            claim(6, "rover", 12, 1),           # 换岗后的共同接岗
            contact(7, "night", 20, 1),         # 原接岗人的确认仍有效
        ]
        ledger = self.ledger(rows)
        case = ledger.cases[("band", 1, 1)]
        self.assertEqual(case.assignees, ["night", "rover"])
        self.assertEqual(case.closed["by"], "night")
        self.assertIn("reassign", [a["kind"] for a in ledger.audit])

    def test_escalation(self):
        rows = [
            allow(1, 0),
            radio(2, radio_at=0, arrived=1),
            radio(3, counter=9, button="selfcheck", radio_at=100, arrived=100),
        ]
        ledger = self.ledger(rows)
        case = ledger.cases[("band", 1, 1)]
        self.assertTrue(case.escalated)
        self.assertTrue(case.manual_review)
        self.assertIn(("rover", "escalate"), [(s["device"], s["action"]) for s in ledger.notifier.sent])

    def test_new_band_and_shift_onboard(self):
        rows = [
            allow(1, 0),
            duty(2, 0, "late", kind="on_duty"),              # 新班次登记
            radio(3, worn="band-2", radio_at=0, arrived=1),  # 新腕带直接立案
        ]
        ledger = self.ledger(rows)
        self.assertIn(("band-2", 1, 1), ledger.cases)


class FollowTest(unittest.TestCase):
    """经回放端 HTTP 接入：投递只是通道收到，结案仍靠现场核对。"""

    def test_follow_replay(self):
        rows = observations()
        with listen(rows, 0) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                ledger = Ledger(read("devices.json"), read("policy.json"), Notifier(base))
                follow(base, ledger, once=True)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(set(ledger.cases), {("band", 2, 1), ("band", 3, 1)})
        self.assertTrue(ledger.notifier.sent)
        self.assertTrue(all(s["delivered"] for s in ledger.notifier.sent))
        self.assertEqual(ledger.cases[("band", 2, 1)].closed["seq"], 12)
        self.assertEqual(ledger.cases[("band", 3, 1)].closed["seq"], 14)


if __name__ == "__main__":
    unittest.main()
