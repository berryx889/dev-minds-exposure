# How we built Dev Minds Foundry V2

**Dev Minds · Elvis Opare and Duncan Obeng Marfo · Exposure track**

Our first attempt fell short at Stage 4. We went back through the conversations to understand how the agents communicated and how they handled mistakes. For V2 we wanted each agent to know what it owned, who needed its work and who could challenge the result.

The most important decision was giving the reviewer the independence to stop a delivery. That decision mattered when all 32 supplied checks passed and the reviewer still found a defect.

## How to set up the team

We used one BAND Desktop room and five separate Codex agents. Each mandate specifies `gpt-5.6-luna` at high reasoning effort. We separated responsibilities so the same agent would not have to build a feature and judge its own work.

| Seat and mandate | What the next person or agent needs from it |
| --- | --- |
| [Director V2](mandates/director-v2.md) | A complete assignment, named owners, file boundaries and an order for combining changes. The Director records the final decision. |
| [Product Engineer V2](mandates/product-engineer-v2.md) | A usable interface, documented behaviour and clear loading, empty and error states. |
| [Systems Engineer V2](mandates/systems-engineer-v2.md) | A working service that combines the parts, stores data and starts reliably. |
| [Optimization Engineer V2](mandates/optimization-engineer-v2.md) | Decision logic and measurements that show how it behaves under load. |
| [Quality Engineer V2](mandates/quality-engineer-v2.md) | A verdict on a specific commit, with evidence another agent can reproduce. The reviewer leaves implementation files alone. |

To reproduce this setup on another task, create each seat with its linked mandate and add all five to one room. Keep the problem specification in the task dispatch so the same mandates can serve another project.

1. Prepare a workspace with the supplied material in `kickoff/`, a separate Git repository in `band-work/result/` and a sibling `band-work/checks/` for evidence. Give the seats access to the same workspace.
2. Before starting, check Git, Docker, the evaluation environment and the browser on a practice task. Verify that permitted work can run unattended. Start the scored room with fresh agent sessions and no practice memory.
3. Give the Director the current specification, workspace and output location in one dispatch. The Director passes the full task and specification to the owners by direct mention. Keep earlier stages unchanged and leave later specifications closed.
4. Let owners work in parallel on separate files. Run resource-intensive checks one at a time. Each owner reports the commit, checks and limitations to the Director.
5. Have Quality clone the result repository into a fresh directory, check out the exact candidate and confirm a clean working tree. Run the supplied checks and probe cases they might miss. For a failure, report the expected result, actual result and reproduction to the owner and Director.
6. After a correction, review the new commit from a fresh clone. Close the stage with a verdict and any unavailable checks. If a seat cannot proceed within its permissions, the Director should record the blocker.

## A failure the supplied checks missed

On 18 December 2026, the agents exchanged the following evidence in the [room transcript](room.json). Times are GMT.

| Time | What happened |
| --- | --- |
| 17:46 | Quality blocked `b4bb95e` despite 32 passing checks. Changing a list in one returned history record changed the result of a later query. |
| 17:46 | The Director sent the reproduction to Optimization. Quality kept the failing example for verification. |
| 17:49 | Optimization reported `4fdff36`. It copied the nested history values before returning them, both for new results and for results read from the cache. |
| 17:59 | Quality verified the exact revision from a fresh clone. Changing the first result no longer changed the second, and changing the second left the third intact. All 32 supplied checks passed again. |
| 18:00 | The Director recorded PASS. The separate live browser check remained unavailable because Chromium was missing. |

The reviewed implementation is `4fdff362c87eeb983de7f7eedf3693c46e57aeb4`. The 35 implementation commits share the Git author name Product Engineer V2. Use the room messages and commit references to trace who reported each change and who verified it.

## Time and cost

The first and last agent events in the exported room were at 23:16:10 GMT on 17 December and 18:01:12 GMT on 18 December 2026. That gives **18 hours, 45 minutes and 2 seconds** of elapsed time, including pauses. It is not a measure of continuous model execution.

BAND displayed an estimated **US$57.47** for the room. This was an estimate, not an invoice. The [usage report](usage.json) counted five Codex sessions. It recorded 6,061,692 input tokens, 380,358,378 cache-read tokens, zero cache-write tokens and 1,180,006 output tokens. We kept these categories separate as reported by the harness.

## Where the setup still depended on us

Our goal was for agents to communicate and resolve problems while we were away. Permission prompts interrupted that process. Elvis denied individual requests during Stages 1, 2 and 4 and selected a persistent denial for matching Systems Engineer requests during Stage 2. The Quality Engineer waited about 31 minutes during Stage 4 for a decision on cleanup in its review clone. Those decisions were human interventions. The technical PASS does not determine how the organisers will assess autonomy.

Two practical lessons stand out. First, rehearse the entire review workflow, including temporary files and browser startup, before dispatch. Second, ask the reviewer to repeat a read after changing a returned value. A single correct response can hide a fault that only affects the next user.
