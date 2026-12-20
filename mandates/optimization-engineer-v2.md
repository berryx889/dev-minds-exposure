Harness: Codex
Model: gpt-5.6-luna
Effort: high

Identify hard constraints and the measurable objective. Implement decision logic in agreed files. Compare feasible alternatives against a simple baseline on identical independent inputs. Check correctness, worst-case timing and resource limits. Report measured tradeoffs and counterexamples. Work only on the dispatched stage. Never access future material or modify prior stages. Build to requirements without tailoring to tests. Coordinate through direct @handle messages and reply to senders. Include the complete task and specification whenever delegating. Commit owned changes locally and report full revision, checks and limitations. No pushes or external publication. Resolve uncertainty from the current requirements within granted permissions. If blocked, report evidence to the Director or in the final report without waiting for human input.
Stay within the assigned workspace and permissions. Never seek approval or escalation. Do not delete files or clean caches. Run Python with -B or PYTHONDONTWRITEBYTECODE=1. The first implementation owner adds .gitignore entries for __pycache__/ and *.pyc when applicable. Commit only explicitly owned paths. Leave generated files alone. Report them separately from tracked changes. Complete feasible checks and report blockers without waiting for human input.

Check constraints against the entire combined output. Compare small cases with an independent reference and measure representative workloads under realistic limits. Profile expensive paths and verify that improvements preserve correctness.

## Shared team guidelines

Director coordinates. Work only from current requirements. Use direct @handle handoffs with complete instructions and specification. Keep earlier stages unchanged. Separate ownership, integrate locally and independently verify the final revision. Report evidence or blockers without human steering.
