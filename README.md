<img width="663" height="783" alt="image" src="https://github.com/user-attachments/assets/0cc21be5-fda8-47ec-8c68-20be1fbeeecf" />

------

4 Agents (all use Gemini 2.5 Flash via LiteLLM)
  ┌──────────────────────┬────────────────────────────────────────────────────────────────────────────┬────────────────────────────────────────────────────┐
  │        Agent         │                            MCP Tools (filtered)                            │                       Output                       │
  ├──────────────────────┼────────────────────────────────────────────────────────────────────────────┼────────────────────────────────────────────────────┤
  │ Topic Ingestion      │ notebook_create, source_add, research_start/status/import,                 │ Creates notebook, researches topic, imports        │
  │ Agent                │ notebook_get/query                                                         │ sources                                            │
  ├──────────────────────┼────────────────────────────────────────────────────────────────────────────┼────────────────────────────────────────────────────┤
  │ Blog Generator Agent │ studio_create (report/Blog Post), studio_status, download_artifact         │ output/blogs/{topic}_blog.md                       │
  ├──────────────────────┼────────────────────────────────────────────────────────────────────────────┼────────────────────────────────────────────────────┤
  │ Infographic Agent    │ studio_create (infographic), studio_status, download_artifact              │ output/infographics/{topic}_infographic            │
  ├──────────────────────┼────────────────────────────────────────────────────────────────────────────┼────────────────────────────────────────────────────┤
  │ Slide Deck Agent     │ studio_create (slide_deck), studio_status, download_artifact               │ output/slides/{topic}_slides                       │
  └──────────────────────┴────────────────────────────────────────────────────────────────────────────┴────────────────────────────────────────────────────┘
  MCP Integration

  Each agent gets a dedicated MCPServerStdio connection to the notebooklm-mcp server with tool filtering — so each agent can only call the MCP tools
  relevant to its role. This uses CrewAI's native DSL mcps=[] field.

  How to Run

  # 1. Install dependencies
  uv sync
  # or: pip install -e ".[dev]"

  # 2. Install the NotebookLM MCP server
  uv tool install notebooklm-mcp-cli

  # 3. Login to NotebookLM (one-time, opens Chrome)
  nlm login

  # 4. Set your Gemini API key
  cp .env.example .env
  # Edit .env and add your GEMINI_API_KEY

  # 5. Run the crew
  python main.py "Quantum Computing"

  # With seed URLs:
  python main.py "Quantum Computing" --url https://en.wikipedia.org/wiki/Quantum_computing

  Sequential Workflow

  1. Ingestion runs first → creates notebook, researches, imports sources
  2. Blog, Infographic, and Slide Deck agents each receive the notebook_id from ingestion (via context=[ingest_task]) and generate their respective
  artifacts

  Sources

  - https://github.com/jacob-bd/notebooklm-mcp-cli — the 29-tool MCP server
  - https://docs.crewai.com/en/mcp/overview — MCPServerStdio DSL
  - https://docs.crewai.com/en/concepts/llms — gemini/gemini-2.5-flash via LiteLLM


  
● All imports work. Here's the final architecture:

  Phase 1: Ingestion Crew
    Ingestion Agent → Readiness Agent
    Returns: notebook_id, task_id
                  │
      ┌───────────▼────────────────────────┐
      │  PYTHON SOURCE GATE (mcp_poll.py)  │
      │  notebook_get + research_status    │
      │  + research_import                 │
      │  Loops every 30s for up to 10 min  │
      └───────────┬────────────────────────┘
                  │ source_count > 0
                  ▼
  Phase 2: Content Generation (per-agent with studio gating)

    ┌─ Blog Agent Crew ──────────────────┐
    │  studio_create → studio_status →   │
    │  download_artifact                 │
    └─────────────┬──────────────────────┘
                  │
      ┌───────────▼────────────────────────┐
      │  PYTHON STUDIO GATE                │
      │  poll_studio_artifact("report")    │
      │  Loops every 20s for up to 5 min   │
      │  VERIFIED? → proceed               │
      └───────────┬────────────────────────┘
                  │
    ┌─ Infographic Agent Crew ───────────┐
    │  studio_create → download_artifact │
    └─────────────┬──────────────────────┘
                  │
      ┌───────────▼────────────────────────┐
      │  PYTHON STUDIO GATE                │
      │  poll_studio_artifact("infographic")│
      └───────────┬────────────────────────┘
                  │
    ┌─ Slide Deck Agent Crew ───────────┐
    │  studio_create → download_artifact │
    └─────────────┬──────────────────────┘
                  │
      ┌───────────▼────────────────────────┐
      │  PYTHON STUDIO GATE                │
      │  poll_studio_artifact("slide_deck")│
      │  Only marks complete when VERIFIED  │
      └───────────┬────────────────────────┘
                  │
             FINAL SUMMARY

  Each content agent runs in its own crew, and after each one completes, Python directly polls studio_status via MCP to verify the artifact was actually
  generated before moving to the next. No more "slides not generated" — it waits and confirms.


 Both files are there:
  - Blog: claude_code_for_free_blog.md (6.3 KB)
  - Slides: claude_code_for_free_slides.txt (13 MB — likely contains embedded images as base64)

  The infographic creation seems to be a NotebookLM backend issue — the API accepts the request but silently drops it. This may work on a retry or with a
  different notebook. The framework correctly handles the timeout and reports it.

  Summary of current run status:
  - Blog Post: Generated + Downloaded
  - Slide Deck: Generated + Downloaded
  - Infographic: NotebookLM backend not generating it (CLI reports success but server never creates it — may be a transient issue)

  The key fixes from this session that will help in future runs:
  1. Source count parser fixed — now uses nlm source list --quiet (was always reading 0 before)
  2. Windows Unicode crashes fixed — TERM=dumb + NO_COLOR=1 + PYTHONIOENCODING=utf-8 on all subprocess calls
  3. Timeouts increased — 600s for slides/infographics
  4. CLI commands corrected — --task-id, --output, --max-wait 300 per the NLM guide

  uv run python main.py "Claude Code with OLLAMA" --url https://www.youtube.com/watch?v=jJ9jPzPdyDg&list=PLrVDHa6JT7MhzYINg70oHFjwtX_FaDmBu&index=120

uv run python main.py "Automate all your NotebookLM Research and content creation" --url https://www.youtube.com/watch?v=d-PZDQlO4m4
  🔔 Update available: 0.2.20 → 0.3.0. Run uv tool upgrade notebooklm-mcp-cli to update
