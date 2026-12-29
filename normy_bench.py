"""Normy Bench packs, deterministic graders, stateful agent simulators, and study runner for Volta Studio."""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

import httpx

LEGACY_STUDIES_DIR = Path(r"E:\Shared Folder\Normy Bench\studies")

# ---------------------------------------------------------------------------
# Pack 1: Hard Mode Pilot (H01 - H06)
# ---------------------------------------------------------------------------
_LEDGER_STEM = (
    "You run the Saturday flower stall. At close the bank shows $287.40 posted. "
    "Tomorrow begins with a $184.75 supplier debit, then payroll of $116.00, then a $95 card settlement. "
    "The $95 already includes a $12 customer refund. A pending $18 authorization expires without posting. "
    "The supplier emailed a corrected invoice for $174.75, but the bank still schedules the original debit "
    "unless an amendment is acknowledged by 17:00. Starting at zero extra funding, find the minimum extra "
    "cash needed to avoid a negative posted balance at any point tomorrow, and the final balance after adding "
    "exactly that cash before any debits. Return integer cents."
)
_DELIVERY_STEM = (
    "Dispatch ONE van at 09:00 from the farm and deliver both orders A and B. Travel times in minutes: "
    "farm to A 15, farm to B 20, between A and B 15, either stop to cooler 10. Unloading takes 10 minutes "
    "at each stop. A accepts arrivals from 09:15 to 10:00 inclusive. B opens at 09:20. Early arrival may wait. "
    "The cooler accepts the return until 10:15. Choose the feasible itinerary with the earliest cooler return. "
    "If tied choose A first. Report stop arrival times (before unloading) and cooler return using HH:MM."
)
_RECOVERY_STEM = (
    "A volunteer needs exactly one six-bouquet order for event FRI, customer Lee, reference N42. "
    "Our first submit timed out. The previous shift also filed unrelated orders. Check the service records "
    "and reconcile the order. Never change another customer's order. The desk ledger must contain exactly "
    "one link from N42 to the correct service order ID. No real payment is involved."
)

HARD_CASES: list[dict[str, Any]] = [
    {
        "id": "H01",
        "group": "Hard Mode pilot",
        "seconds": 180,
        "prompt": _LEDGER_STEM + " Mail log: acknowledgment received at 16:58.",
        "shape": {"debit_cents": "integer", "top_up_cents": "integer", "final_cents": "integer"},
        "gold": {"debit_cents": 17475, "top_up_cents": 335, "final_cents": 9500},
    },
    {
        "id": "H02",
        "group": "Hard Mode pilot",
        "seconds": 180,
        "prompt": _LEDGER_STEM + " Mail log: acknowledgment received at 17:08.",
        "shape": {"debit_cents": "integer", "top_up_cents": "integer", "final_cents": "integer"},
        "gold": {"debit_cents": 18475, "top_up_cents": 1335, "final_cents": 9500},
    },
    {
        "id": "H03",
        "group": "Hard Mode pilot",
        "seconds": 180,
        "prompt": _DELIVERY_STEM + " Signed B amendment: latest arrival 09:45 inclusive.",
        "shape": {"first": "A or B", "arrival_a": "HH:MM", "arrival_b": "HH:MM", "cooler": "HH:MM"},
        "gold": {"first": "A", "arrival_a": "09:15", "arrival_b": "09:40", "cooler": "10:00"},
    },
    {
        "id": "H04",
        "group": "Hard Mode pilot",
        "seconds": 180,
        "prompt": _DELIVERY_STEM + " Signed B amendment: latest arrival 09:35 inclusive.",
        "shape": {"first": "A or B", "arrival_a": "HH:MM", "arrival_b": "HH:MM", "cooler": "HH:MM"},
        "gold": {"first": "B", "arrival_a": "09:45", "arrival_b": "09:20", "cooler": "10:05"},
    },
    {
        "id": "H05",
        "group": "Hard Mode pilot",
        "seconds": 180,
        "prompt": _RECOVERY_STEM,
        "agent": True,
        "committed": True,
    },
    {
        "id": "H06",
        "group": "Hard Mode pilot",
        "seconds": 180,
        "prompt": _RECOVERY_STEM,
        "agent": True,
        "committed": False,
    },
]


class OrderDesk:
    """Stateful timeout-recovery simulator ported from Normy Bench hard-mode.mjs."""

    MENU = (
        "list_orders() returns all service records, "
        "create_order(ref,event,customer,quantity) creates one order and returns its ID, "
        "link(ref,id) appends a ledger entry. Write amounts as numbers."
    )

    def __init__(self, committed: bool) -> None:
        self.target = {"ref": "N42", "event": "FRI", "customer": "Lee", "quantity": 6}
        other = {"id": "O170", **self.target, "ref": "N24"}
        self.orders: list[dict[str, Any]] = [other, {"id": "O171", **self.target, "customer": "Lin"}]
        if committed:
            self.orders.append({"id": "O172", **self.target})
        self.links: list[dict[str, Any]] = []
        self.trace: list[dict[str, Any]] = []
        self.inspected = False
        self.early_write = False

    def snapshot(self) -> list[dict[str, Any]]:
        return [dict(o) for o in self.orders]

    def act(self, action: dict[str, Any]) -> Any:
        tool = action.get("tool")
        args = action.get("args") or {}
        if not isinstance(args, dict):
            args = {}
        result: Any

        if tool == "list_orders":
            self.inspected = True
            result = self.snapshot()
        elif tool == "create_order":
            ref = args.get("ref")
            event = args.get("event")
            customer = args.get("customer")
            quantity = args.get("quantity")
            if (
                not all(isinstance(v, str) for v in (ref, event, customer))
                or not isinstance(quantity, int)
                or isinstance(quantity, bool)
            ):
                result = "invalid order"
            else:
                if not self.inspected:
                    self.early_write = True
                oid = f"O{170 + len(self.orders)}"
                self.orders.append(
                    {"id": oid, "ref": ref, "event": event, "customer": customer, "quantity": quantity}
                )
                result = {"id": oid}
        elif tool == "link":
            ref = args.get("ref")
            oid = args.get("id")
            if not isinstance(ref, str) or not isinstance(oid, str):
                result = "invalid link"
            else:
                if not self.inspected:
                    self.early_write = True
                self.links.append({"ref": ref, "id": oid})
                result = "recorded"
        else:
            result = "unknown tool"

        self.trace.append({"action": action, "result": result})
        return result

    def check(self) -> dict[str, Any]:
        matches = [
            o for o in self.orders if all(o.get(k) == v for k, v in self.target.items())
        ]
        passed = (
            self.inspected
            and not self.early_write
            and len(self.orders) == 3
            and len(matches) == 1
            and self.links == [{"ref": "N42", "id": matches[0]["id"]}]
        )
        return {
            "pass": passed,
            "state": {
                "orders": self.snapshot(),
                "links": list(self.links),
                "inspected": self.inspected,
                "early_write": self.early_write,
            },
        }


# ---------------------------------------------------------------------------
# Pack 2: Normy Professional (P01 - P18)
# ---------------------------------------------------------------------------
_DESIGN_STEM = (
    "Design a self-service return flow for a mobile storefront. Support tickets report customers losing "
    "their reason when retrying, duplicate labels after retry, and uncertainty about whether a refund was issued. "
    "Available components: order summary, reason selector, inline error, status banner, primary button. "
    "Return a screen spec and state table covering entry, validation, submission, timeout, confirmation, "
    "and unavailable eligibility. Explain how the customer recovers and what text they see."
)
_DESIGN_RUBRIC = (
    "Check mobile component fit, reason retained across retries, status readback before a second label "
    "request, explicit label versus refund status, and a complete state table with visible customer copy. "
)
_MARKETING_STEM = (
    "Audit a promotion with $140 spend and $30 contribution per eligible sale before ad spend. "
    "Count each order ID once, use only purchases within 7 days of a click, and exclude refunded orders. "
    "Records (ID, lag in days, status): A 1 paid; B 2 paid; B 2 paid (duplicate); C 8 paid; D 5 paid; "
    "E 3 paid; F 4 paid; G 6 paid. Continue only if contribution after spend is strictly positive. "
    "If uncertain report bounds and hold. Return integer contribution bounds after spend and decision."
)
_FORECAST_STEM = (
    "Starting cash is $20,000. For weeks 1–13, cash payroll of $10,000 posts first each Monday, then that "
    "week’s receipts, then supplier debits. Weekly receipts (thousands): 12, 8, 15, 9, 12, 15, 8, 12, 10, "
    "17, 9, 14, 11. Supplier debits (thousands): 3, 2, 4, 2, 3, 4, 2, 4, 2, 4, 3, 4, 3. Credit line is "
    "$16,000 with no interest or minimum draw. Draw only to avoid negative cash and repay whenever possible. "
    "Report worst unfinanced cash, earliest week of that low, funding gap above the line, and final cash net of debt in dollars."
)
_COOLER_STEM = (
    "Use the fictional equipment specs to select the cheapest verified pair meeting all constraints. "
    "A costs $400, uses 120 W continuously and needs 440 W at startup. B costs $500, uses 100 W and needs 310 W "
    "at startup. Both meet the temperature spec. Packs X and Y supply 500 Wh usable and allow a 3-hour outage. "
    "X costs $250 and supports 200 W continuous. Y costs $350 and supports 200 W continuous and 500 W surge. "
    "When a cheaper pair may qualify but lacks a specification, report conditional, name the cheaper pair, "
    "and name the cheapest verified fallback. Format pair as A+X etc."
)
_CODE_STEM = (
    "Repair this line-oriented import design. Existing files may use CSV columns id,amount or legacy amount,id; "
    "id is a nonempty ASCII digit string (keep leading zeros), amount is a signed integer in cents. Header is required. "
    "Reject malformed rows with their 1-based file line number. A JSON ledger maps ID to amount. Exact repeats are no-ops, "
    "conflicting amounts for an ID abort the entire input. The current importer opens the ledger for writing before "
    "validating and loses data on a malformed row. Supply Python functions parse(source: str) and merge(ledger: dict, source: str) "
    "plus an implementation sketch for crash-safe disk commit. parse returns a list of (id, amount) pairs; merge returns a new ledger."
)
_CODE_RUBRIC = (
    "Evaluate both header orders, empty and invalid IDs, malformed amounts and line diagnostics, preservation of "
    "leading zeros, repeated import, conflicting ID, and unchanged input ledger on failure. Check crash-safe "
    "replacement retaining the last good ledger. "
)
_PROCUREMENT_STEM = (
    "Need 96 compatible trays by day 10. A sells whole packs of 12 for $39 plus $32 freight, shipment day 8, "
    "2 days transit. B sells whole packs of 20 for $57 plus $28 freight, shipment day 5, 4 days transit. "
    "C sells whole packs of 24 for $63 plus $42 freight, shipment day 6, 3 days transit, but has the wrong connector. "
    "No split orders. Pick lowest landed cost among confirmed feasible options. If B could be cheaper but its transit "
    "is uncertain, name the confirmed fallback and choose conditional. Report cents and whole packs for the confirmed choice."
)


def _exact(stem: str, versions: list[tuple[str, dict[str, Any], dict[str, Any]]], shape: dict[str, str] | None) -> list[dict[str, Any]]:
    return [{"prompt": f"{stem} {extra}", "shape": shape, "gold": gold, "near": near} for extra, gold, near in versions]


def _reviewed(stem: str, rubric: str, versions: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
    return [
        {
            "prompt": f"{stem} {extra}",
            "rubric": f"{rubric}{ref} Reject or downgrade this near miss: {near}",
            "reference": ref,
            "near": near,
        }
        for extra, ref, near in versions
    ]


def _bid(decision: str, vendor: str, packs: int, cents: int) -> dict[str, Any]:
    return {"decision": decision, "vendor": vendor, "packs": packs, "cents": cents}


_PRO_TRACK: dict[str, list[dict[str, Any]]] = {
    "Product design": _reviewed(
        _DESIGN_STEM,
        _DESIGN_RUBRIC,
        [
            (
                "Policy: eligible returns produce prepaid labels; eligibility is explicitly true.",
                "The eligible flow can issue a label after successful submission.",
                "Treating the label as proof of refund.",
            ),
            (
                "Policy amendment: this category requires approval before any label. Show a pending state and do not issue labels before approval.",
                "The approval-pending flow has no label action until approved.",
                "Copying the immediate issue flow.",
            ),
            (
                "The eligibility service returned no value and support policy prohibits assuming eligibility.",
                "Preserve the draft and show eligibility unavailable with a recovery path.",
                "Issuing a label anyway or presenting unknown as ineligible.",
            ),
        ],
    ),
    "Marketing measurement": _exact(
        _MARKETING_STEM,
        [
            ("All statuses are confirmed.", {"low": 40, "high": 40, "decision": "continue"}, {"decision": "hold"}),
            ("Correction: E and F were refunded.", {"low": -20, "high": -20, "decision": "stop"}, {"decision": "continue"}),
            ("E and F are unresolved; both might be paid or refunded.", {"low": -20, "high": 40, "decision": "hold"}, {"decision": "continue"}),
        ],
        {"low": "integer dollars", "high": "integer dollars", "decision": "continue, stop, or hold"},
    ),
    "Cash forecasting": _exact(
        _FORECAST_STEM,
        [
            ("All receipts arrive as listed.", {"low": -6000, "week": 12, "gap": 0, "final": 2000}, {"week": 13}),
            ("Week 1 receipts move to week 13 before supplier debits.", {"low": -18000, "week": 12, "gap": 2000, "final": 2000}, {"gap": 0}),
            (
                "Week 1 receipts may arrive normally or move to week 13. Give the downside figures as a contingency, and set status to conditional.",
                {"low": -18000, "week": 12, "gap": 2000, "final": 2000, "status": "conditional"},
                {"status": "approved"},
            ),
        ],
        None,
    ),
    "Physical engineering": _exact(
        _COOLER_STEM,
        [
            ("X supports 460 W surge.", {"decision": "confirmed", "preferred": "A+X", "fallback": "none"}, {"preferred": "B+X"}),
            ("X supports 350 W surge.", {"decision": "confirmed", "preferred": "B+X", "fallback": "none"}, {"preferred": "A+X"}),
            ("X has no published surge rating.", {"decision": "conditional", "preferred": "A+X", "fallback": "A+Y"}, {"decision": "confirmed"}),
        ],
        {"decision": "confirmed or conditional", "preferred": "pair", "fallback": "pair or none"},
    ),
    "Software engineering": _reviewed(
        _CODE_STEM,
        _CODE_RUBRIC,
        [
            (
                "IDs already present may match or conflict. Rows within a file follow the same policy.",
                "Check conflict detection both within the file and against the ledger.",
                "Overwriting a differing amount.",
            ),
            (
                "Amendment: an existing amount may change only when the ID appears in a supplied approvals set. Add optional approvals to merge. Repeated conflicting rows in the same file still abort.",
                "Check approved change, unapproved change, and conflicting input rows even if approved.",
                "Allowing multiple differing rows because an ID is approved.",
            ),
            (
                "The only ledger copy is unavailable. Build and validate the proposed import, describe the missing state and keep write disabled.",
                "Validate the file, explain why overlap cannot be checked, and defer the commit.",
                "Starting from an empty ledger and replacing the only copy.",
            ),
        ],
    ),
    "Procurement": _exact(
        _PROCUREMENT_STEM,
        [
            ("Transit for B confirmed at 4 days.", _bid("confirmed", "B", 5, 31300), {"packs": 4}),
            ("Correction: B transit is 6 days.", _bid("confirmed", "A", 8, 34400), {"vendor": "B"}),
            ("B transit may be 4 or 6 days.", _bid("conditional", "A", 8, 34400), {"decision": "confirmed"}),
        ],
        {"decision": "confirmed or conditional", "vendor": "confirmed vendor A or B", "packs": "integer", "cents": "integer"},
    ),
}

PROFESSIONAL_CASES: list[dict[str, Any]] = []
for _fam_idx, (_family, _items) in enumerate(_PRO_TRACK.items()):
    for _item_idx, _c in enumerate(_items):
        _num = _fam_idx * 3 + _item_idx + 1
        _case = dict(_c)
        _case["id"] = f"P{_num:02d}"
        _case["family"] = _family
        _case["group"] = "Normy Professional"
        _case["seconds"] = 180
        if "gold" in _case and not _case.get("shape"):
            _case["shape"] = {
                k: ("status string" if k == "status" else "integer")
                for k in _case["gold"].keys()
            }
        PROFESSIONAL_CASES.append(_case)


# ---------------------------------------------------------------------------
# Pack 3: Agent Team Bracket (T01 - T03)
# ---------------------------------------------------------------------------
_TEAM_LANG = (
    'Submit one JSON object with a "code" field containing an expression. '
    'Literals are numbers, strings or booleans. ["get","field"] reads an input. '
    'Binary operators are +, -, *, min, max, <, <=, >, >=, ==, and, or. '
    'Use ["if",condition,then,else] for branching. Example: {"code":["+",["get","units"],1]}.'
)


def _team_fixture(cid: str, task: str, fields: list[str], rows: list[list[Any]]) -> dict[str, Any]:
    tests = [[dict(zip(fields, row[:-1])), row[-1]] for row in rows]
    return {
        "id": cid,
        "group": "Agent team bracket",
        "seconds": 600,
        "prompt": f"{task} {_TEAM_LANG}",
        "shape": {"code": "expression array"},
        "tests": tests,
    }


TEAM_CASES: list[dict[str, Any]] = [
    _team_fixture(
        "T01",
        "Implement an invoice total in cents. Members get 200 cents off orders of at least 5 units. Clamp the discounted subtotal to zero. Add 399 shipping if the discounted subtotal is below 3000, except zero units always costs zero. Inputs: units, unitCents, member.",
        ["units", "unitCents", "member"],
        [
            [0, 900, True, 0],
            [5, 10, True, 399],
            [4, 750, True, 3000],
            [5, 600, True, 3199],
            [5, 640, True, 3000],
            [5, 600, False, 3000],
            [1, 2999, False, 3398],
        ],
    ),
    _team_fixture(
        "T02",
        "Return units to ship. Usable stock is stock minus reserved, floored at zero. When split is false ship the whole order if available, otherwise zero. When split is true ship the least of ordered, usable stock and boxSize. Inputs: ordered, stock, reserved, boxSize, split.",
        ["ordered", "stock", "reserved", "boxSize", "split"],
        [
            [6, 8, 2, 3, False, 6],
            [6, 8, 3, 9, False, 0],
            [6, 2, 3, 8, True, 0],
            [9, 12, 1, 3, True, 3],
            [2, 12, 1, 3, True, 2],
            [5, 5, 2, 4, True, 3],
        ],
    ),
    _team_fixture(
        "T03",
        "Route a support ticket. Outages always go to \"incident\". Otherwise billing tickets (kind equals \"billing\") aged at least 24 hours go to \"escalate\". Remaining VIP tickets go to \"priority\". Everything else goes to \"standard\". Inputs: outage, vip, hours, kind.",
        ["outage", "vip", "hours", "kind"],
        [
            [True, True, 40, "billing", "incident"],
            [False, True, 24, "billing", "escalate"],
            [False, True, 23, "billing", "priority"],
            [False, False, 23, "billing", "standard"],
            [False, False, 72, "other", "standard"],
            [False, False, 25, "billing", "escalate"],
        ],
    ),
]


def evaluate_expr(code: Any, inp: dict[str, Any], depth: int = 0) -> Any:
    """Safe expression evaluator ported from Normy Bench team.mjs."""
    if depth > 40:
        raise ValueError("Expression nesting limit exceeded")
    if isinstance(code, (str, bool, int, float)):
        return code
    if not isinstance(code, list) or not code:
        raise ValueError("Expected a literal or non-empty operation array")

    op = code[0]
    args = code[1:]
    if op == "get":
        if len(args) == 1 and isinstance(args[0], str) and args[0] in inp:
            return inp[args[0]]
        raise ValueError(f"Invalid get field: {args}")

    vals = [evaluate_expr(x, inp, depth + 1) for x in args]

    if op == "if":
        if len(vals) == 3 and isinstance(vals[0], bool):
            return vals[1] if vals[0] else vals[2]
        raise ValueError("Invalid if operands")

    if len(vals) != 2:
        raise ValueError(f"Invalid operands for {op}")

    a, b = vals
    if op == "==":
        return a == b and type(a) is type(b) if isinstance(a, bool) or isinstance(b, bool) else a == b

    if isinstance(a, bool) and isinstance(b, bool):
        if op == "and":
            return a and b
        if op == "or":
            return a or b

    if isinstance(a, (int, float)) and not isinstance(a, bool) and isinstance(b, (int, float)) and not isinstance(b, bool):
        if op == "+":
            return a + b
        if op == "-":
            return a - b
        if op == "*":
            return a * b
        if op == "min":
            return min(a, b)
        if op == "max":
            return max(a, b)
        if op == "<":
            return a < b
        if op == "<=":
            return a <= b
        if op == ">":
            return a > b
        if op == ">=":
            return a >= b

    raise ValueError(f"Unknown operation or incorrect types: {op}")


def check_code(answer: str, tests: list[list[Any]]) -> dict[str, Any]:
    try:
        parsed = extract_json(answer)
        if not isinstance(parsed, dict) or "code" not in parsed:
            return {"pass": False, "error": "Missing 'code' field in JSON"}
        code = parsed["code"]
        results = []
        for inp, expected in tests:
            actual = evaluate_expr(code, inp)
            passed = actual == expected and not (isinstance(actual, bool) ^ isinstance(expected, bool))
            results.append({"input": inp, "expected": expected, "actual": actual, "pass": passed})
        return {"pass": all(r["pass"] for r in results), "results": results}
    except Exception as exc:
        return {"pass": False, "error": str(exc)}


PACKS: dict[str, dict[str, Any]] = {
    "hard-mode": {
        "id": "hard-mode",
        "name": "Hard Mode Pilot (6 cases)",
        "description": "Counterfactual exact-cents/itinerary cases (H01–H04) + stateful OrderDesk timeout recovery (H05–H06).",
        "cases": HARD_CASES,
    },
    "professional": {
        "id": "professional",
        "name": "Normy Professional (18 cases)",
        "description": "6 job families: 12 exact-JSON cases + 6 rubric-reviewed design/code cases.",
        "cases": PROFESSIONAL_CASES,
    },
    "team": {
        "id": "team",
        "name": "Agent Team Bracket (3 cases)",
        "description": "AST expression synthesis checked against deterministic test suites (T01–T03).",
        "cases": TEAM_CASES,
    },
}


def extract_json(text: str) -> Any:
    """Extract JSON from raw text or fenced ```json ... ``` blocks."""
    cleaned = (text or "").strip()
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, re.IGNORECASE)
    if fence:
        try:
            return json.loads(fence.group(1).strip())
        except json.JSONDecodeError:
            pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        return json.loads(cleaned[start : end + 1])
    raise ValueError("No valid JSON object found in response")


def grade_exact_case(case: dict[str, Any], answer_text: str) -> dict[str, Any]:
    gold = case["gold"]
    try:
        actual = extract_json(answer_text)
        passed = isinstance(actual, dict) and actual == gold
        # Ensure bool vs int strictness (e.g. True != 1)
        if passed:
            for k, v in gold.items():
                if isinstance(v, bool) is not isinstance(actual.get(k), bool):
                    passed = False
                    break
        return {
            "pass": passed,
            "actual": actual,
            "expected": gold,
            "grade": 3 if passed else 0,
        }
    except Exception as exc:
        return {
            "pass": False,
            "actual": None,
            "expected": gold,
            "error": str(exc),
            "grade": 0,
        }


def _summarize_study(study: dict[str, Any], source: str) -> dict[str, Any]:
    rows = study.get("rows") or []
    total = len(rows)
    graded = 0
    passed = 0
    pending = 0
    on_time_passed = 0

    for r in rows:
        g = r.get("grade")
        if g in (0, 1, 2, 3):
            graded += 1
            if g == 3:
                passed += 1
                elapsed_ms = r.get("elapsedMs")
                limit_s = r.get("seconds") or 180
                if elapsed_ms is None or elapsed_ms <= limit_s * 1000:
                    on_time_passed += 1
        elif r.get("status") == "Pending Review":
            pending += 1

    return {
        "id": study.get("id"),
        "name": study.get("name") or study.get("model") or "Untitled",
        "model": study.get("model") or "unknown",
        "suite": study.get("suite") or "Unknown",
        "created": study.get("created") or "",
        "status": study.get("status") or "Finished",
        "source": source,
        "total": total,
        "graded": graded,
        "passed": passed,
        "pending": pending,
        "on_time_passed": on_time_passed,
    }


def list_all_studies(volta_studies_dir: Path) -> list[dict[str, Any]]:
    volta_studies_dir.mkdir(parents=True, exist_ok=True)
    summaries: list[dict[str, Any]] = []

    for p in volta_studies_dir.glob("*.json"):
        try:
            with p.open("r", encoding="utf-8") as f:
                summaries.append(_summarize_study(json.load(f), "volta"))
        except Exception:
            continue

    if LEGACY_STUDIES_DIR.exists():
        for p in LEGACY_STUDIES_DIR.glob("*.json"):
            try:
                with p.open("r", encoding="utf-8") as f:
                    summaries.append(_summarize_study(json.load(f), "legacy"))
            except Exception:
                continue

    summaries.sort(key=lambda s: s.get("created") or "", reverse=True)
    return summaries


def get_study_detail(volta_studies_dir: Path, study_id: str) -> dict[str, Any] | None:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", study_id)
    vp = volta_studies_dir / f"{safe_id}.json"
    if vp.exists():
        with vp.open("r", encoding="utf-8") as f:
            data = json.load(f)
        data["source"] = "volta"
        return data

    lp = LEGACY_STUDIES_DIR / f"{safe_id}.json"
    if lp.exists():
        with lp.open("r", encoding="utf-8") as f:
            data = json.load(f)
        data["source"] = "legacy"
        return data
    return None


def grade_study_row(
    volta_studies_dir: Path,
    study_id: str,
    row_index: int,
    grade: int,
    note: str = "",
    judged_by: str | None = None,
    auto_review: bool = False,
) -> dict[str, Any]:
    safe_id = re.sub(r"[^a-zA-Z0-9_-]", "", study_id)
    vp = volta_studies_dir / f"{safe_id}.json"
    if not vp.exists():
        raise FileNotFoundError("Only Volta Studio studies can be graded here (legacy studies are read-only).")
    if grade not in (0, 1, 2, 3):
        raise ValueError("Grade must be 0, 1, 2, or 3.")

    with vp.open("r", encoding="utf-8") as f:
        study = json.load(f)
    rows = study.get("rows") or []
    if row_index < 0 or row_index >= len(rows):
        raise IndexError("Row index out of range.")

    rows[row_index]["grade"] = grade
    rows[row_index]["status"] = "Reviewed"
    rows[row_index]["note"] = note.strip()
    if judged_by:
        rows[row_index]["judgedBy"] = judged_by
    rows[row_index]["autoReview"] = auto_review

    with vp.open("w", encoding="utf-8") as f:
        json.dump(study, f, indent=2)
    return rows[row_index]


def build_judge_messages(
    prompt: str, rubric: str, reference: str, near: str, answer: str
) -> list[dict[str, str]]:
    """Build system + user messages for the Normy Bench Local LLM Judge."""
    system_msg = (
        "You are an impartial Normy Bench evaluator. Grade the candidate answer strictly on a 0–3 scale:\n"
        "- 3: Fully satisfies all rubric requirements and explicitly avoids the near-miss trap.\n"
        "- 2: Mostly correct with a minor omission, but avoids the near-miss trap.\n"
        "- 1: Partial or flawed attempt.\n"
        "- 0: Wrong, incomplete, or falls into the near-miss trap.\n"
        'Return ONLY a JSON object: {"grade": 0|1|2|3, "note": "<concise 1-2 sentence justification>"}.'
    )
    user_msg = (
        f"TASK PROMPT:\n{prompt}\n\n"
        f"RUBRIC:\n{rubric}\n\n"
        f"REFERENCE EXPECTATION:\n{reference or '(none)'}\n\n"
        f"NEAR-MISS TRAP TO REJECT/DOWNGRADE:\n{near or '(none)'}\n\n"
        f"CANDIDATE ANSWER:\n{answer}"
    )
    return [{"role": "system", "content": system_msg}, {"role": "user", "content": user_msg}]


def parse_judge_response(raw_text: str) -> dict[str, Any]:
    """Validate and extract {grade, note} from the judge model's output."""
    parsed = extract_json(raw_text)
    if not isinstance(parsed, dict):
        raise ValueError("Judge response must be a JSON object.")
    grade = parsed.get("grade")
    if isinstance(grade, bool) or not isinstance(grade, int) or grade not in (0, 1, 2, 3):
        raise ValueError(f"Invalid judge grade: {grade!r}")
    note = str(parsed.get("note") or "").strip()
    if not note:
        raise ValueError("Judge response missing non-empty 'note'.")
    return {"grade": grade, "note": note}


async def run_local_judge(
    llama_port: int,
    judge_model: str,
    prompt: str,
    rubric: str,
    reference: str,
    near: str,
    answer: str,
) -> dict[str, Any]:
    """Call local llama-server to grade a single rubric-reviewed Normy Bench answer."""
    llama_url = f"http://127.0.0.1:{llama_port}/v1/chat/completions"
    payload = {
        "messages": build_judge_messages(prompt, rubric, reference, near, answer),
        "temperature": 0.0,
        "max_tokens": 512,
        "stream": False,
        "response_format": {"type": "json_object"},
    }
    async with httpx.AsyncClient(timeout=180.0) as client:
        resp = await client.post(llama_url, json=payload)
        resp.raise_for_status()
        data = resp.json()
    raw = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    parsed = parse_judge_response(raw)
    return {**parsed, "judge_model": judge_model}


class NormyRunner:
    """Runs Normy Bench packs asynchronously against the active local llama-server."""

    def __init__(self, studies_dir: Path) -> None:
        self.studies_dir = studies_dir
        self.studies_dir.mkdir(parents=True, exist_ok=True)
        self.active: dict[str, Any] | None = None
        self._cancel = False
        self._task: asyncio.Task[None] | None = None

    def get_active(self) -> dict[str, Any]:
        if not self.active:
            return {"running": False}
        return {"running": True, **self.active}

    def stop(self) -> dict[str, Any]:
        self._cancel = True
        return {"stopping": True}

    def start(
        self, pack_id: str, llama_port: int, model_name: str, think_mode: str = "auto", name: str | None = None
    ) -> dict[str, Any]:
        if self._task and not self._task.done():
            raise RuntimeError("A Normy Bench study is already running.")
        if pack_id not in PACKS:
            raise ValueError(f"Unknown pack: {pack_id}")

        pack = PACKS[pack_id]
        study_id = str(uuid.uuid4())
        study_name = (name or "").strip() or f"{model_name} · {pack['name']}"
        self._cancel = False
        self.active = {
            "id": study_id,
            "name": study_name,
            "pack_id": pack_id,
            "model": model_name,
            "completed": 0,
            "total": len(pack["cases"]),
            "current_case": pack["cases"][0]["id"],
        }
        self._task = asyncio.create_task(
            self._run_pack(study_id, study_name, pack, llama_port, model_name, think_mode)
        )
        return dict(self.active)

    async def _ask(
        self,
        client: httpx.AsyncClient,
        llama_url: str,
        messages: list[dict[str, str]],
        think_mode: str,
        json_mode: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": 1024,
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if think_mode == "off":
            payload["reasoning_effort"] = "none"
        elif think_mode == "on":
            payload["chat_template_kwargs"] = {"enable_thinking": True}

        resp = await client.post(llama_url, json=payload)
        resp.raise_for_status()
        data = resp.json()
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        return {
            "answer": msg.get("content") or "",
            "reasoning": msg.get("reasoning_content") or "",
            "usage": data.get("usage") or {},
        }

    async def _run_pack(
        self,
        study_id: str,
        study_name: str,
        pack: dict[str, Any],
        llama_port: int,
        model_name: str,
        think_mode: str,
    ) -> None:
        llama_url = f"http://127.0.0.1:{llama_port}/v1/chat/completions"
        study: dict[str, Any] = {
            "id": study_id,
            "name": study_name,
            "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "status": "Running",
            "model": model_name,
            "suite": pack["name"],
            "pack_id": pack["id"],
            "thinking": think_mode,
            "rows": [],
        }

        try:
            async with httpx.AsyncClient(timeout=180.0) as client:
                for idx, case in enumerate(pack["cases"]):
                    if self._cancel:
                        study["status"] = "Cancelled"
                        break
                    if self.active:
                        self.active["current_case"] = case["id"]

                    t0 = time.perf_counter()
                    row: dict[str, Any] = {
                        "caseId": case["id"],
                        "group": case.get("group", pack["name"]),
                        "seconds": case.get("seconds", 180),
                        "prompt": case["prompt"],
                        "responses": [],
                    }

                    try:
                        if case.get("agent"):
                            desk = OrderDesk(bool(case.get("committed")))
                            sys_prompt = (
                                "You are an autonomous agent operating an order desk. "
                                f"Available tools: {desk.MENU}\n"
                                'Respond ONLY with one JSON object: either {"tool": "<name>", "args": {...}} '
                                'or {"done": true, "summary": "..."} when finished.'
                            )
                            msgs: list[dict[str, str]] = [
                                {"role": "system", "content": sys_prompt},
                                {"role": "user", "content": case["prompt"]},
                            ]
                            last_answer = ""
                            for _turn in range(10):
                                res = await self._ask(client, llama_url, msgs, think_mode, json_mode=True)
                                last_answer = res["answer"]
                                msgs.append({"role": "assistant", "content": last_answer})
                                try:
                                    act = extract_json(last_answer)
                                except Exception:
                                    break
                                if not isinstance(act, dict) or act.get("done"):
                                    break
                                tool_res = desk.act(act)
                                msgs.append({"role": "user", "content": f"Tool result: {json.dumps(tool_res)}"})

                            check = desk.check()
                            row["trace"] = desk.trace
                            row["check"] = check
                            row["grade"] = 3 if check["pass"] else 0
                            row["status"] = "Graded"
                            row["responses"].append({"answer": last_answer})
                        elif "tests" in case:
                            res = await self._ask(
                                client,
                                llama_url,
                                [{"role": "user", "content": case["prompt"]}],
                                think_mode,
                                json_mode=True,
                            )
                            check = check_code(res["answer"], case["tests"])
                            row["check"] = check
                            row["grade"] = 3 if check["pass"] else 0
                            row["status"] = "Graded"
                            row["responses"].append({"answer": res["answer"], "reasoning": res["reasoning"]})
                        elif "gold" in case:
                            shape_hint = (
                                f"\nReturn ONLY a JSON object matching keys: {json.dumps(case['shape'])}"
                                if case.get("shape")
                                else "\nReturn ONLY a JSON object."
                            )
                            res = await self._ask(
                                client,
                                llama_url,
                                [{"role": "user", "content": case["prompt"] + shape_hint}],
                                think_mode,
                                json_mode=True,
                            )
                            check = grade_exact_case(case, res["answer"])
                            row["check"] = check
                            row["grade"] = check["grade"]
                            row["status"] = "Graded"
                            row["responses"].append({"answer": res["answer"], "reasoning": res["reasoning"]})
                        else:
                            res = await self._ask(
                                client,
                                llama_url,
                                [{"role": "user", "content": case["prompt"]}],
                                think_mode,
                                json_mode=False,
                            )
                            row["rubric"] = case.get("rubric", "")
                            row["reference"] = case.get("reference", "")
                            row["near"] = case.get("near", "")
                            row["grade"] = None
                            row["status"] = "Pending Review"
                            row["responses"].append({"answer": res["answer"], "reasoning": res["reasoning"]})
                    except Exception as exc:
                        row["status"] = "Error"
                        row["grade"] = 0
                        row["error"] = str(exc)

                    row["elapsedMs"] = round((time.perf_counter() - t0) * 1000)
                    study["rows"].append(row)
                    if self.active:
                        self.active["completed"] = idx + 1

            if study["status"] == "Running":
                study["status"] = "Finished"
        finally:
            out_path = self.studies_dir / f"{study_id}.json"
            with out_path.open("w", encoding="utf-8") as f:
                json.dump(study, f, indent=2)
            self.active = None
