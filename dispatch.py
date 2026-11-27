"""主动求助的归并、派发与接岗确认。

把 bench.py 回放的原始观测归并成处置案件：同一腕带的同一按键只立一案，
按按键发生时刻有效的授权决定站区可披露对象，向证据覆盖且当班的接岗终端
投递；接岗后再次听见腕带或收到旧周期取消时判定维持、换岗或人工核对；
只有接岗终端提交该骑手的核对结果才结案。全部判定留痕供班组复查。
只使用合成站区编号，不接管物理设备。
"""

import argparse
import copy
import json
import time
import urllib.request
from pathlib import Path

from bench import observations, read

HELP, CANCEL, SELFCHECK = "help", "cancel", "selfcheck"


class Notifier:
    """向回放通道投递命令。202 只表示通道收到，不代表接岗人本人确认。"""

    def __init__(self, base=None):
        self.base = base
        self.sent = []

    def send(self, device, case_id, action):
        entry = {"device": device, "id": case_id, "action": action, "delivered": None}
        if self.base:
            entry["delivered"] = False
            body = json.dumps(
                {"device": device, "id": case_id, "action": action}, ensure_ascii=False
            ).encode("utf-8")
            try:
                request = urllib.request.Request(self.base + "/intents", data=body)
                with urllib.request.urlopen(request, timeout=4) as response:
                    entry["delivered"] = response.status == 202
            except OSError:
                pass
        self.sent.append(entry)
        return entry


class Case:
    """一次按键求助的处置。身份是 (腕带, boot, 计数)；设备重启重开计数即新案。"""

    def __init__(self, key, row, version, permission):
        self.key = key
        self.id = f"{key[0]}#{key[1]}:{key[2]}"
        self.radio_at = row["radio_at"]
        self.opened = row["arrived"]
        self.version = version
        self.permission = permission
        self.receptions = []
        self.offers = []
        self.claims = []
        self.aliases = []
        self.confirmed = None
        self.cancel_evidence = []
        self.manual_review = False
        self.reassign_open = False
        self.escalated = False
        self.closed = None
        self.cancelled = None

    @property
    def assignees(self):
        return [c["device"] for c in self.claims]

    @property
    def active(self):
        return not self.closed and not self.cancelled


class Ledger:
    """按回放顺序归并观测，并留下全部判定依据。"""

    def __init__(self, devices, policy, notifier=None):
        self.devices = devices
        self.policy = policy
        self.roster = copy.deepcopy(policy.get("roster", {}))
        self.notifier = notifier or Notifier()
        self.cases = {}
        self.alias = {}
        self.allows = []
        self.duty_events = {}
        self.health = {}
        self.seen_radio = set()
        self.audit = []

    # ---------- 基础查询 ----------

    def log(self, kind, seq, at, text, **detail):
        self.audit.append({"kind": kind, "seq": seq, "at": at, "text": text, **detail})

    @staticmethod
    def _now(row):
        return row.get("at", row.get("arrived"))

    @staticmethod
    def _zones(zones):
        return "、".join(sorted(zones)) if zones else "无"

    def on_duty(self, console, t):
        """t 时刻该岗是否可接新任务：未停岗且在当班时段内。"""
        state = None
        for at, mark in sorted(self.duty_events.get(console, [])):
            if at <= t:
                state = mark
        if state == "off":
            return False
        roster = self.roster.get(console)
        if roster and "hours" in roster:
            start, end = roster["hours"]
            return start <= t <= end
        return state == "on"

    def permission_at(self, t):
        """t 时刻有效的授权版本。改授权不扩大历史已发内容。"""
        version = None
        for at, name in sorted(self.allows):
            if at <= t:
                version = name
        permission = self.policy.get("permissions", {}).get(version)
        return version, dict(permission or {"zone": [], "backup": None})

    def candidates(self, case, t):
        """t 时刻仍有效的候选站区。现场确认优先；接收报告要在观察时效内且接收器有能力。"""
        if case.confirmed and case.confirmed["at"] <= t:
            return {case.confirmed["zone"]}
        ttl = self.policy["zone_ttl"]
        return {
            r["zone"]
            for r in case.receptions
            if r["capable"] and r["radio_at"] <= t <= r["radio_at"] + ttl
        }

    def candidates_any(self, case):
        """不限时效的全部有能力站区证据，供受理截止后的候补联系人参考。"""
        if case.confirmed:
            return {case.confirmed["zone"]}
        return {r["zone"] for r in case.receptions if r["capable"]}

    def eligible(self, case, t):
        """有证据覆盖、当班且授权允许披露的接岗终端。宁晚勿错，不停岗不误派。"""
        zones = self.candidates(case, t)
        if not zones:
            return []
        out = []
        for name, dev in self.devices.items():
            if dev.get("kind") != "terminal":
                continue
            if name not in case.permission.get("zone", []):
                continue
            if not self.on_duty(name, t):
                continue
            if not zones & set(self.roster.get(name, {}).get("zones", [])):
                continue
            out.append(name)
        return out

    # ---------- 事件入口 ----------

    def feed(self, row):
        device = row.get("device")
        if device not in self.devices:
            self.log("unknown_device", row.get("seq"), self._now(row), f"未登记的来源 {device}，忽略")
            return
        kind = row.get("kind")
        if kind == "radio":
            self._radio(row)
        elif kind == "allow":
            self.allows.append((row["at"], row["version"]))
            self.log("allow", row["seq"], row["at"], f"授权 {row['version']} 生效")
        elif kind in ("on_duty", "off_duty"):
            self._duty(row)
        elif kind == "claim":
            self._claim(row)
        elif kind == "locate":
            self._locate(row)
        elif kind == "contact":
            self._contact(row)
        else:
            self.log("unknown_kind", row.get("seq"), self._now(row), f"未识别的类型 {kind}，忽略")
        self._sweep(self._now(row))

    def _duty(self, row):
        console = row["console"]
        mark = "off" if row["kind"] == "off_duty" else "on"
        self.duty_events.setdefault(console, []).append((row["at"], mark))
        if mark == "on":
            roster = self.roster.setdefault(console, {})
            if "zones" in row:
                roster["zones"] = row["zones"]
            if "hours" in row:
                roster["hours"] = row["hours"]
        self.log(row["kind"], row["seq"], row["at"], f"{console} {'停岗' if mark == 'off' else '上岗'}")

    def _radio(self, row):
        fingerprint = (
            row["device"], row["worn"], row["boot"], row["counter"], row["button"], row["radio_at"],
        )
        if fingerprint in self.seen_radio:
            self.log("duplicate", row["seq"], row["arrived"], "同一接收器同一采样时刻的重复报告，忽略")
            return
        self.seen_radio.add(fingerprint)
        if row["button"] == SELFCHECK:
            self.health[row["worn"]] = {"seq": row["seq"], "radio_at": row["radio_at"]}
            self.log("selfcheck", row["seq"], row["arrived"], f"{row['worn']} 普通自检，不立案")
            return
        reception = {
            "seq": row["seq"],
            "receiver": row["device"],
            "zone": row.get("zone"),
            "level": row.get("level"),
            "radio_at": row["radio_at"],
            "arrived": row["arrived"],
            "via": row["button"],
            "capable": row.get("zone") in self.devices[row["device"]].get("zones", []),
        }
        if row["button"] == CANCEL:
            self._cancel(row, reception)
        else:
            self._help(row, reception)

    def _help(self, row, reception):
        key = (row["worn"], row["boot"], row["counter"])
        case = self.cases.get(key)
        if case is None:
            version, permission = self.permission_at(row["radio_at"])
            case = Case(key, row, version, permission)
            case.receptions.append(reception)
            self.cases[key] = case
            zones = self.candidates(case, row["arrived"])
            self.log(
                "case_opened", row["seq"], row["arrived"],
                f"新求助立案 {case.id}，候选站区 {self._zones(zones)}，授权 {version}",
                case=case.id, candidates=sorted(zones),
            )
            self._offer(case, row["seq"], row["arrived"])
            return
        case.receptions.append(reception)
        if not case.active:
            self.log("stale_reception", row["seq"], row["arrived"], "案件已结束，缓存重发不重开", case=case.id)
        elif case.claims:
            self._after_dispatch(case, row)
        else:
            zones = self.candidates(case, row["arrived"])
            self.log(
                "supplementary", row["seq"], row["arrived"],
                f"同一求助的补充接收，候选站区 {self._zones(zones)}",
                case=case.id, candidates=sorted(zones),
            )
            self._offer(case, row["seq"], row["arrived"])

    def _cancel(self, row, reception):
        target = row.get("target") or {}
        key = (row["worn"], target.get("boot"), target.get("counter"))
        case = self.cases.get(key)
        if case is None or not case.active:
            self.log("stale_cancel", row["seq"], row["arrived"], "旧周期取消，无在办案件，不生效")
            return
        case.receptions.append(reception)
        case.cancel_evidence.append(row["seq"])
        if case.claims:
            case.manual_review = True
            keep = "、".join(case.assignees)
            self.log(
                "manual_review", row["seq"], row["arrived"],
                f"收到本次求助的取消，与在派任务冲突，交人工核对；{keep} 的任务保留",
                case=case.id, keep=case.assignees,
            )
            self._send(case, "desk", "review", row["seq"], row["arrived"])
        else:
            case.cancelled = {"at": row["arrived"], "seq": row["seq"]}
            self.log("cancel_close", row["seq"], row["arrived"], "未派出前收到本次求助的取消，按取消结案", case=case.id)

    # ---------- 派发与接岗 ----------

    def _send(self, case, terminal, action, seq, at):
        entry = self.notifier.send(terminal, case.id, action)
        state = "已投递" if entry["delivered"] else ("未送达" if entry["delivered"] is False else "仅记录")
        return entry, state

    def _offer(self, case, seq, now):
        """向当前可接岗的终端投递。受理截止后不再新发，由升级流程处理。"""
        if case.claims or not case.active:
            return
        if now > case.radio_at + self.policy["timeout_s"]:
            return
        for name in self.eligible(case, now):
            if any(o["terminal"] == name for o in case.offers):
                continue
            entry, state = self._send(case, name, "offer", seq, now)
            case.offers.append({"terminal": name, "at": now, "seq": seq, "delivered": entry["delivered"]})
            self.log("offer", seq, now, f"向 {name} 投递接岗邀请（{state}，投递不等于本人确认）", case=case.id, terminal=name)

    def _after_dispatch(self, case, row):
        """任务派出后再次听见腕带：维持、换岗或交人工核对。已接岗人的确认通道始终保留。"""
        now = row["arrived"]
        primary = case.assignees[0]
        if self.on_duty(primary, now):
            self.log("maintain", row["seq"], now, f"再次听见腕带，维持 {'、'.join(case.assignees)} 的原任务", case=case.id, keep=case.assignees)
            return
        others = [n for n in self.eligible(case, now) if n not in case.assignees]
        if not others:
            case.manual_review = True
            self.log("manual_review", row["seq"], now, f"接岗人 {primary} 已停岗且无人可换，交人工核对；任务保留", case=case.id, keep=case.assignees)
            return
        case.reassign_open = True
        for name in others:
            entry, state = self._send(case, name, "offer", row["seq"], now)
            case.offers.append({"terminal": name, "at": now, "seq": row["seq"], "delivered": entry["delivered"]})
        self.log(
            "reassign", row["seq"], now,
            f"接岗人 {primary} 已停岗且求助仍在继续，向 {'、'.join(others)} 换岗投递；{primary} 的确认通道保留",
            case=case.id, keep=primary, offered=others,
        )

    def _claim(self, row):
        now = row["at"]
        device = row["device"]
        matches = [c for (w, b, n), c in self.cases.items() if b == row["boot"] and n == row["call"]]

        def reject(reason):
            self.log("claim_rejected", row["seq"], now, f"拒绝 {device} 接岗：{reason}", device=device, reason=reason)

        if len(matches) != 1:
            reject("无对应求助" if not matches else "按键归属不唯一")
            return
        case = matches[0]
        alias = row.get("case")
        if alias and self.alias.get(alias, case.key) != case.key:
            reject("案件号已被其他按键占用")
            return
        if self.devices[device].get("kind") != "terminal":
            reject("非接岗终端")
            return
        if not case.active:
            reject("案件已结束")
            return
        if device in case.assignees:
            self.log("claim_duplicate", row["seq"], now, f"{device} 重复接岗，忽略", case=case.id)
            return
        if case.claims and not case.reassign_open:
            reject("已有接岗")
            return
        if not self.on_duty(device, now):
            reject("已停岗或不在当班")
            return
        first = not case.claims
        deadline = case.radio_at + self.policy["timeout_s"]
        backup = case.permission.get("backup")
        late = now > deadline
        if first and late and device != backup:
            reject("受理截止已过")
            return
        zones = self.candidates_any(case) if late else self.candidates(case, now)
        if not zones & set(self.roster.get(device, {}).get("zones", [])):
            reject("证据不覆盖该岗")
            return
        if device not in case.permission.get("zone", []) and device != backup:
            reject("授权未向其披露站区")
            return
        case.claims.append({"device": device, "at": now, "seq": row["seq"], "late": late})
        if alias:
            self.alias[alias] = case.key
            if alias not in case.aliases:
                case.aliases.append(alias)
        co = len(case.claims) > 1
        note = f"（受理截止 {deadline} 后，按候补联系人受理）" if first and late else ""
        self.log("claim_accepted", row["seq"], now, f"{device} {'共同' if co else ''}接岗{note}", case=case.id, device=device, co=co)

    def _locate(self, row):
        now = row["at"]
        case = self.cases.get(self.alias.get(row.get("case"), ()))
        if case is None:
            self.log("locate_rejected", row["seq"], now, "拒绝现场确认：无对应案件", device=row["device"])
            return
        if row["device"] not in case.assignees:
            self.log("locate_rejected", row["seq"], now, "拒绝现场确认：须来自接岗人", case=case.id, device=row["device"])
            return
        case.confirmed = {"zone": row["zone"], "at": now, "seq": row["seq"], "source": row.get("source")}
        self.log("locate_applied", row["seq"], now, f"{row['device']} 现场确认站区 {row['zone']}，取代较早接收报告", case=case.id, zone=row["zone"])

    def _contact(self, row):
        now = row["at"]
        case = self.cases.get(self.alias.get(row.get("case"), ()))
        if case is None:
            matches = [c for (w, b, n), c in self.cases.items() if b == row.get("boot") and n == row.get("call")]
            case = matches[0] if len(matches) == 1 else None
        if case is None:
            self.log("contact_rejected", row["seq"], now, "拒绝核对：无对应案件", device=row["device"])
            return
        if not case.active:
            self.log("contact_stale", row["seq"], now, "案件已结束，重复核对忽略", case=case.id, device=row["device"])
            return
        if row["device"] not in case.assignees:
            self.log("contact_rejected", row["seq"], now, "拒绝核对：接岗单须由接岗人提交", case=case.id, device=row["device"])
            return
        case.closed = {"result": row.get("result"), "at": now, "seq": row["seq"], "by": row["device"], "ref": row.get("ref")}
        self.log("case_closed", row["seq"], now, f"{row['device']} 提交核对结果 {row.get('result')}，结案", case=case.id, result=row.get("result"))

    def _sweep(self, now):
        """超过受理截止仍无人接岗的案件升级给候补联系人并交人工核对。"""
        for case in self.cases.values():
            if not case.active or case.claims or case.escalated:
                continue
            if now > case.radio_at + self.policy["timeout_s"]:
                case.escalated = True
                case.manual_review = True
                backup = case.permission.get("backup")
                if backup:
                    self._send(case, backup, "escalate", None, now)
                self.log("escalate", None, now, f"超过受理截止无人接岗，通知候补联系人 {backup or '无'} 并交人工核对", case=case.id, backup=backup)

    # ---------- 台账 ----------

    def report(self):
        cases = []
        for case in self.cases.values():
            cases.append({
                "id": case.id,
                "aliases": case.aliases,
                "worn": case.key[0],
                "boot": case.key[1],
                "counter": case.key[2],
                "radio_at": case.radio_at,
                "opened": case.opened,
                "permission_version": case.version,
                "permission": case.permission,
                "receptions": case.receptions,
                "offers": case.offers,
                "claims": case.claims,
                "assignees": case.assignees,
                "confirmed": case.confirmed,
                "cancel_evidence": case.cancel_evidence,
                "manual_review": case.manual_review,
                "escalated": case.escalated,
                "closed": case.closed,
                "cancelled": case.cancelled,
            })
        return {
            "cases": cases,
            "health": self.health,
            "audit": self.audit,
            "sent": self.notifier.sent,
        }


def render(report):
    lines = [f"== 处置台账（{len(report['cases'])} 案）=="]
    by_case = {}
    loose = []
    for entry in report["audit"]:
        if entry.get("case"):
            by_case.setdefault(entry["case"], []).append(entry)
        else:
            loose.append(entry)
    for case in report["cases"]:
        head = f"案件 {case['id']}"
        if case["aliases"]:
            head += f"（别名 {'、'.join(case['aliases'])}）"
        if case["closed"]:
            head += f" → 已结案：{case['closed']['by']} 核对 {case['closed']['result']}"
        elif case["cancelled"]:
            head += " → 未派出即取消"
        elif case["assignees"]:
            head += f" → 处置中：接手人 {'、'.join(case['assignees'])}"
        else:
            head += " → 待接岗"
        if case["manual_review"]:
            head += "［人工核对］"
        lines.append(head)
        lines.append(
            f"  按键: 腕带 {case['worn']} boot={case['boot']} 计数={case['counter']}，"
            f"采样 {case['radio_at']}，入站 {case['opened']}，授权 {case['permission_version']}"
        )
        for r in case["receptions"]:
            mark = "有效" if r["capable"] else "超出接收器能力"
            via = "求助" if r["via"] == HELP else "取消"
            lines.append(
                f"  证据 seq{r['seq']}: {r['receiver']} {via} 站区{r['zone']} 强度{r['level']} "
                f"采样{r['radio_at']} 入站{r['arrived']}（{mark}）"
            )
        for entry in by_case.get(case["id"], []):
            lines.append(f"  经过 @{entry['at']}: {entry['text']}")
    if report["health"]:
        lines.append("== 设备自检（不立案）==")
        for worn, health in report["health"].items():
            lines.append(f"  {worn}: 最近自检 seq{health['seq']} 采样{health['radio_at']}")
    if loose:
        lines.append("== 其他事件 ==")
        for entry in loose:
            lines.append(f"  @{entry['at']} {entry['text']}")
    if report["sent"]:
        lines.append("== 投递记录（投递不等于本人确认）==")
        for sent in report["sent"]:
            state = "已投递" if sent["delivered"] else ("未送达" if sent["delivered"] is False else "仅记录")
            lines.append(f"  →{sent['device']} {sent['action']} {sent['id']}（{state}）")
    return "\n".join(lines)


def follow(base, ledger, interval=1.0, once=False):
    """按游标跟随回放端，直到没有新观测（once）或键盘中断。"""
    cursor = 0
    try:
        while True:
            with urllib.request.urlopen(f"{base}/observations?after={cursor}&limit=100", timeout=4) as response:
                page = json.load(response)
            for row in page["items"]:
                ledger.feed(row)
            cursor = page["cursor"]
            if not page["items"]:
                if once:
                    return
                time.sleep(interval)
    except KeyboardInterrupt:
        pass


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main():
    cli = argparse.ArgumentParser(description="主动求助的归并与接岗确认")
    cli.add_argument("--scene", type=Path, help="同格式的观测记录")
    cli.add_argument("--devices", type=Path, help="设备能力表，默认 devices.json")
    cli.add_argument("--policy", type=Path, help="现场合同，默认 policy.json")
    cli.add_argument("--follow", help="回放端地址，如 http://127.0.0.1:8765")
    cli.add_argument("--once", action="store_true", help="只处理当前已有观测后退出")
    cli.add_argument("--interval", type=float, default=1.0, help="跟随轮询间隔秒")
    cli.add_argument("--json", action="store_true", help="输出机读台账")
    args = cli.parse_args()

    devices = load(args.devices) if args.devices else read("devices.json")
    policy = load(args.policy) if args.policy else read("policy.json")
    base = args.follow.rstrip("/") if args.follow else None
    ledger = Ledger(devices, policy, Notifier(base))
    if base:
        follow(base, ledger, args.interval, args.once)
    else:
        for row in observations(args.scene):
            ledger.feed(row)
    report = ledger.report()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render(report))


if __name__ == "__main__":
    main()
