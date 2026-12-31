"""Practical adaptive agent control plane for Volta Studio."""

from __future__ import annotations

from typing import Any


class RunController:
    """Tracks progress-gated tool budgets, file rewrite loops, and runaway turns."""

    def __init__(
        self,
        block_size: int = 10,
        hard_cap: int = 40,
        max_turn_tokens: int = 16000,
        rewrite_trigger: int = 3,
    ) -> None:
        self.block_size = block_size
        self.hard_cap = max(10, min(int(hard_cap), 200))
        self.max_turn_tokens = max_turn_tokens
        self.rewrite_trigger = rewrite_trigger

        self.allowance = min(block_size, self.hard_cap)
        self.dispatched = 0
        self.writes_since_test: dict[str, int] = {}
        self.total_writes: dict[str, int] = {}
        self.progress_in_block = False
        self.progress_evidence: list[str] = []
        self.blocks_without_progress = 0
        self.last_error_sig: str | None = None
        self.last_test_status: str | None = None
        self.supervisor_interventions = 0
        self.events: list[dict[str, Any]] = []

    def can_dispatch_more(self) -> bool:
        return self.dispatched < self.allowance and self.dispatched < self.hard_cap

    def record_tool_result(
        self, fn_name: str, args: dict[str, Any], result: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Record one completed/failed tool dispatch and return a supervisor directive if triggered."""
        self.dispatched += 1

        if fn_name == "sandbox_write":
            path = str(args.get("path") or result.get("written") or "unknown")
            self.total_writes[path] = self.total_writes.get(path, 0) + 1
            self.writes_since_test[path] = self.writes_since_test.get(path, 0) + 1
            if self.total_writes[path] == 1:
                self.progress_in_block = True
                self.progress_evidence.append(f"created {path}")
            if self.writes_since_test[path] >= self.rewrite_trigger:
                self.supervisor_interventions += 1
                self.writes_since_test[path] = 0
                directive = {
                    "kind": "stall_rewrite",
                    "message": (
                        f"Supervisor: '{path}' rewritten {self.rewrite_trigger}x without a test — nudged to verify."
                    ),
                    "system_injection": (
                        f"[HARNESS SUPERVISOR] You have rewritten '{path}' {self.rewrite_trigger} times without "
                        "running a verification test. Stop rewriting. Run a targeted test (run_python) or inspect "
                        "sandbox_diff against the last checkpoint before making another edit."
                    ),
                }
                self.events.append({"kind": directive["kind"], "message": directive["message"]})
                return directive

        elif fn_name in ("run_python", "browse_url", "screenshot_url"):
            self.writes_since_test.clear()
            failed = bool(result.get("error")) or (
                fn_name == "run_python" and result.get("exit_code", 0) != 0
            )
            if failed:
                sig = str(result.get("error") or result.get("output") or "")[:240].strip()
                if sig != self.last_error_sig:
                    self.progress_in_block = True
                    self.progress_evidence.append(f"isolated new error in {fn_name}")
                self.last_error_sig = sig
                self.last_test_status = "fail"
            else:
                out_str = str(result.get("output") or "").strip()
                is_trivial_poll = (
                    fn_name == "run_python"
                    and not result.get("bootable_tag")
                    and (out_str in ("(no output)", "True", "") or out_str.startswith("pid "))
                )
                if not is_trivial_poll:
                    self.progress_in_block = True
                    tag = result.get("bootable_tag") or "ok"
                    self.progress_evidence.append(f"{fn_name} passed ({tag})")
                self.last_error_sig = None
                self.last_test_status = "pass"

        return None

    def check_block_boundary(self) -> tuple[bool, dict[str, Any] | None]:
        """Decide whether to grant another block when dispatched reaches allowance."""
        if self.dispatched < self.allowance:
            return True, None
        if self.dispatched >= self.hard_cap:
            evt = {
                "kind": "hard_cap",
                "message": f"Budget cap reached ({self.dispatched}/{self.hard_cap} tool calls). Wrapping up.",
            }
            self.events.append(evt)
            return False, evt

        if self.progress_in_block:
            self.allowance = min(self.hard_cap, self.allowance + self.block_size)
            self.progress_in_block = False
            self.blocks_without_progress = 0
            unique_ev = list(dict.fromkeys(self.progress_evidence))
            reason = "; ".join(unique_ev[-3:]) or "verified progress"
            self.progress_evidence.clear()
            evt = {
                "kind": "block_granted",
                "evidence": reason,
                "message": f"Earned +{self.block_size} calls ({self.allowance}/{self.hard_cap}): {reason}.",
            }
            self.events.append(evt)
            return True, evt

        self.blocks_without_progress += 1
        if self.blocks_without_progress == 1:
            self.supervisor_interventions += 1
            self.allowance = min(self.hard_cap, self.allowance + 5)
            evt = {
                "kind": "diagnostic_block",
                "message": (
                    f"No verified progress in last block — granted +5 diagnostic calls "
                    f"({self.allowance}/{self.hard_cap}) with Supervisor guidance."
                ),
                "system_injection": (
                    "[HARNESS SUPERVISOR] You used a full block of tool calls without verified test progress. "
                    "Use the next 5 calls to run a minimal diagnostic or inspect sandbox_diff/sandbox_history "
                    "rather than broad rewrites."
                ),
            }
            self.events.append({"kind": evt["kind"], "message": evt["message"]})
            return True, evt

        evt = {
            "kind": "stalled_stop",
            "message": (
                f"Stopped after 2 blocks without verified progress ({self.dispatched}/{self.hard_cap} calls). "
                "Use Checkpoints to inspect or rollback."
            ),
        }
        self.events.append(evt)
        return False, evt

    def summary_dict(self) -> dict[str, Any]:
        return {
            "dispatched": self.dispatched,
            "allowance": self.allowance,
            "hard_cap": self.hard_cap,
            "supervisor_interventions": self.supervisor_interventions,
            "rewrites_by_file": dict(self.total_writes),
            "last_test_status": self.last_test_status,
        }
