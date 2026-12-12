# Context

User requested implementation of a reliable YAM playground demo, including refusal and explicit owner-selected recovery. This work order is the generic native software portion. Requirement: an original withheld packet must remain unsent; only a newly prepared, rechecked proposal may proceed under the same controller authority.

Base:796296d19359425db57fe1cc1f4de04caf97b08c. Scope: controller.py, robocurve_policy.py, trajectory_alternative.py and test_owner_alternatives.py. Architecture: existing RunnerController, SessionAPI, canonical waypoint validator, readiness checks, motion limiter and RoboCurve pending tool lifecycle. Optional local callback owns selection; native remains the only sender. No new dependency or configuration is required for unchanged callers.

Status: review-approved implementation being transferred to current-base PR. Delivery: normal public repository PR and CI. The task invokes the integration-harness/COMPLETION-CHECKLIST.md authorization-by-use contract. No hardware run or service restart is part of this source transfer.
