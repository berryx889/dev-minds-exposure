# Dev Minds Foundry V2

**Team** Dev Minds · **Track** Exposure · **Competition** Dark Factory Hackathon

**Team members** Elvis Opare and Duncan Obeng Marfo

Dev Minds Foundry is the five-agent team we set up in BAND. It built Exposure, a service that helps teams decide which vulnerable software to upgrade first.

## Why we built Dev Minds Foundry

We wanted to bring the cybersecurity concepts taught in Ghanaian lecture halls into a practical engineering project. As a cybersecurity student in Ghana, Elvis wanted more opportunities to apply what he was learning.

We drew on a lesson from Systems Analysis and Design. Each part of a system has a job, but the parts also have to work together. We gave five AI agents distinct responsibilities and made one of them responsible for independently checking the others’ work.

Our ambition is to help cybersecurity students in Ghana gain practical experience and help institutions protect the services people rely on. We want to start here in Ghana and eventually share what we learn with students and institutions around the world.

## The problem

At a university, cybersecurity concerns can easily go unheard. Even a large organisation can struggle to spot vulnerabilities when the people responsible for its systems lack the tools or training to keep up with changing security standards.

When teams skip routine maintenance, they can miss a vulnerable software version. Human error and delays can leave that software in use long after a fix becomes available.

## Our solution

Imagine you run a university and your IT team has time for just two software upgrades this week. How do you decide where to start?

The five agents in Dev Minds Foundry built Exposure to help answer that question. It compares software scan results with security advisories to identify known vulnerabilities. It also checks the components that applications depend on, so the team can spot a risk even when it comes from software they didn’t install directly.

As an administrator, you can open the dashboard to see how many issues remain open, how many are overdue and how many involve vulnerabilities that attackers are known to exploit. Your IT team can use Exposure to prioritise upgrades within the time available, taking into account risks the university has already agreed to accept temporarily.

Our longer-term goal is to give administrators an early warning when unusual activity appears, so they can investigate before it disrupts services students rely on.

## Meet the agents

An office might close at 5 p.m. Cyberattacks don’t wait for business hours. That’s why we wanted the agents to talk directly to one another. If one agent found a problem after we’d gone home, it should be able to explain the problem to the agent responsible for fixing it without waiting for us to pass on the message.

We gave each agent a specific responsibility for building Exposure.

| Agent | Responsibility |
| --- | --- |
| [Director V2](mandates/director-v2.md) | Coordinates the team, assigns work and records the final decision. |
| [Product Engineer V2](mandates/product-engineer-v2.md) | Designs the dashboard and user workflows and documents how to use them. |
| [Systems Engineer V2](mandates/systems-engineer-v2.md) | Builds the service, manages data storage and integrates the team’s work. |
| [Optimization Engineer V2](mandates/optimization-engineer-v2.md) | Develops the upgrade planner and measures how efficiently it runs. |
| [Quality Engineer V2](mandates/quality-engineer-v2.md) | Independently checks each revision and tests cases the supplied checks might miss. |

The Stage 4 review showed us how that independence could work. All 32 supplied checks had passed, yet the Quality Engineer found that changing one history result could affect the next. The Director assigned the fix to the Optimization Engineer, and the Quality Engineer verified it from a fresh copy of the code.

The agents handled that fix independently. Earlier in the run, Elvis denied several permission requests, including one persistent denial for the Systems Engineer. Those pauses showed us where our setup still depended on human decisions.

## Our engineering journey

Our first attempt fell short at Stage 4. We reviewed the agents’ conversations to understand where communication had broken down. We used those lessons to rebuild the factory for V2, with clearer responsibilities and independent review.

## Verified results

Our Quality Engineer reviewed commit `4fdff362c87eeb983de7f7eedf3693c46e57aeb4` in a fresh clone and confirmed that the history bug was fixed. The same revision passed all 32 supplied checks.

| Stage | Supplied checks passed |
| --- | ---: |
| [Stage 1](stage-1/RUN.md) | 8/8 |
| [Stage 2](stage-2/RUN.md) | 12/12 |
| [Stage 3](stage-3/RUN.md) | 6/6 |
| [Stage 4](stage-4/RUN.md) | 6/6 |
| **Total** | **32/32** |

The dashboard passed static checks. We couldn’t verify it in a live browser during the final review because Chromium was unavailable. The organisers’ hidden tests and final judging remain separate from these results.

### What this meant to me — Elvis

I found out about the competition on the day we started. I had no time to prepare, so I jumped straight into research. After spending so long on Stage 4 and reading about other participants’ struggles on Discord, I started to wonder if we’d ever get through it.

Seeing all six Stage 4 checks pass was my proudest moment. I thank God we kept going. As a cybersecurity student in Ghana, I hope what Duncan and I achieved starts a conversation in our department. Some of my classmates have begun to doubt whether cybersecurity has a future. I’d love for them to see what we built and start asking what they could build too.

## Repository guide

Each stage is a complete service with its own source, Dockerfile and run instructions. The results table above links to each stage’s guide. Start with [Stage 4](stage-4/) for the latest version.

- [Agent mandates](mandates/) describe each agent’s responsibilities and review process.
- [BAND room transcript](room.json) records how the agents divided the work, reported defects and reviewed fixes.
- [Usage report](usage.json) summarises model and token usage across the five agent sessions.

## Getting started

With Docker running, open a terminal at the root of this repository, where the four stage folders sit side by side. The commands below use paths relative to that directory.

```sh
docker build -t exposure-stage-4 ./stage-4
docker run --rm -p 127.0.0.1:8080:8080 exposure-stage-4
```

Open [the health endpoint](http://127.0.0.1:8080/health) to check that the service is responding. Then open [the dashboard](http://127.0.0.1:8080/dashboard). The page loads without a token. To see the summary and exposure records, enter the operations token for your test data.

Press Ctrl+C in the terminal to stop the demo. The `--rm` option removes the container and its local data when it stops.

## Where we want to take this

We want students in Ghana to practise making real security decisions. Our next goal is to use a university example to teach students how to read an advisory, trace the affected software and explain which upgrade they would prioritise. We hope to share these exercises with other institutions across Africa.

## Our team

Duncan Obeng Marfo encouraged Elvis to register for the competition and helped plan and organise the project. He explored a separate interface for presenting the service, worked on the presentation and prepared the YouTube channel for the demo. The dashboard included in this repository was built by the BAND agents.

Elvis Opare coordinated the five-agent setup, reviewed how the agents communicated across attempts and used those lessons to refine the factory for V2.
