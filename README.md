# Briefly (BriefReady)

[![CI](https://github.com/avg03/Brief-Discuss/actions/workflows/ci.yml/badge.svg)](https://github.com/avg03/Brief-Discuss/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-8c294b)](LICENSE)
[![React and TypeScript](https://img.shields.io/badge/React-TypeScript-3178c6)](#architecture)
[![FastAPI and LangGraph](https://img.shields.io/badge/FastAPI-LangGraph-087f73)](#architecture)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-17-336791)](#architecture)

**From first idea to a clear brief.** Briefly turns a conversation about a website or online store into an editable project brief. A client types or dictates an idea, answers questions about the work, and reviews a brief before handing it to a freelancer.

## Product overview and impact

- **For clients and business owners.** Describe what the site needs to do in your own words and see the decisions that still need your input.


## Watch the demo

[![Watch the 40-second Briefly demo](frontend/src/assets/briefly-demo-poster.webp)](frontend/src/assets/briefly-demo.mp4)

[Open the 40-second MP4](frontend/src/assets/briefly-demo.mp4). The recording follows a ceramics studio from intake through clarification, freelancer recommendations, evidence review, and brief versions. The landing page also has an interactive bakery walkthrough.

## Architecture

![Briefly architecture. The React workspace sends text or voice to the FastAPI and LangGraph backend, which uses PostgreSQL, Azure OpenAI, and Microsoft Decisions to produce a reviewed brief for copy, text, or PDF export.](docs/briefly-architecture.png)

The React workspace sends text or voice input to FastAPI. LangGraph guides the conversation and review, Azure handles model inference and screening, and PostgreSQL stores projects and their progress.

### Overall system

```mermaid
flowchart LR
    visitor["Client or freelancer"] --> web["Vercel · React workspace"]
    web <-->|"HTTPS JSON and exports"| api["Render · FastAPI modular monolith"]
    api --> orchestration["LangGraph · stage routing and question interrupts"]
    api <-->|"Records, versions, public spend counter"| db[("PostgreSQL")]
    orchestration <-->|"Question checkpoint tables"| db
    orchestration --> catalog["Versioned domain JSON · NetworkX"]
    api <-->|"Input screening"| foundry["Microsoft Decisions · Foundry"]
    api <-->|"Structured inference"| azure["Azure OpenAI"]
    api -.->|"Optional working-memory projection"| cache[("Redis")]
    api -->|"Render text and PDF exports"| export["Brief delivery · Jinja2 and WeasyPrint"]
    api -.->|"Explicitly approved private delivery"| slack["Slack webhook"]
```

### LangGraph execution graphs

**Automatic stage dispatch.** The graph checks project progress and selects the next review step.

```mermaid
flowchart TD
    start([START]) --> inspect_project["inspect_project"]
    inspect_project -->|"compile_primary"| compile_primary["Compile primary answers"]
    inspect_project -->|"run_simulation"| run_simulation["Run freelancer simulation"]
    inspect_project -->|"plan_secondary"| plan_secondary["Plan secondary questions"]
    inspect_project -->|"generate_brief"| generate_brief["Generate brief"]
    inspect_project -->|"run_quality"| run_quality["Run quality audit"]
    compile_primary & run_simulation & plan_secondary & generate_brief & run_quality --> inspect_project
    inspect_project -->|"answer_secondary"| pause_for_questions["pause_for_questions"]
    pause_for_questions --> finish([END])
    inspect_project -->|"No automatic step"| finish
```

**Question pause and resume.** The graph waits for a client answer or deferral, then resumes the current question phase.

```mermaid
flowchart TD
    start([START]) --> mark_awaiting["mark_awaiting"]
    mark_awaiting --> wait_for_answer["wait_for_answer · interrupt and resume"]
    wait_for_answer -->|"primary"| primary_resumed["primary_resumed"]
    wait_for_answer -->|"secondary"| secondary_resumed["secondary_resumed"]
    primary_resumed & secondary_resumed --> finish([END])
```

## Technical overview

The React and TypeScript workspace is built with Vite and hosted on Vercel. A FastAPI modular monolith runs on Render and uses Pydantic for validation. LangGraph coordinates adaptive questions, freelancer review, and brief validation. PostgreSQL stores project records and workflow checkpoints in separate tables so conversations can resume after a pause.

Versioned JSON rules and NetworkX dependencies guide what the system asks next. Microsoft Decisions screens public text and voice transcripts, and Azure OpenAI proposes structured requirements and drafts. The backend validates model output, links confirmed requirements to client evidence, and keeps unresolved decisions visible in the brief. Jinja2 and WeasyPrint render PDF exports.

## License and credits

The project is licensed under the [MIT License](LICENSE). The bundled Press Start 2P font includes its own [SIL Open Font License notice](frontend/src/assets/press-start-2p-OFL.txt).

Built by `avg03` with AI assistance and Azure services. The recorded demo was supplied by the builder, and the architecture illustration was generated with GPT Image. The public-trial and interface updates followed the hackathon build window.
