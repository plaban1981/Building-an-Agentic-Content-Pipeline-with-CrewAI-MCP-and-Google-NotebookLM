"""
NotebookLM CrewAI — Two-phase crew with a Python MCP polling gate.

Phase 1 (Ingestion Crew):
  Agent 1: Topic Ingestion Agent  – creates/reuses notebook, kicks off research
  Agent 2: Readiness Gate Agent   – attempts to poll/import sources

  After Phase 1, Python directly polls notebook_get via MCP (no LLM)
  until source_count > 0.

Phase 2 (Content Generation Crew):  — only starts after gate passes
  Agent 3: Blog Generator Agent
  Agent 4: Infographic Agent
  Agent 5: Slide Deck Agent
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import yaml
from crewai import Agent, Crew, LLM, Process, Task
from crewai.mcp import MCPServerStdio
from crewai.mcp.filters import create_static_tool_filter

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------
_CONFIG_DIR = Path(__file__).parent / "config"
_PROJECT_ROOT = Path(__file__).resolve().parents[2]  # notebook-llm/
_OUTPUT_DIR = _PROJECT_ROOT / "output"


def _load_yaml(name: str) -> dict:
    with open(_CONFIG_DIR / name, encoding="utf-8") as f:
        return yaml.safe_load(f)


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------
def _build_llm() -> LLM:
    api_key = os.environ.get("GEMINI_API_KEY", "")
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY environment variable is not set. "
            "Get your key at https://aistudio.google.com/apikey"
        )
    return LLM(
        model="gemini/gemini-2.5-flash",
        api_key=api_key,
        temperature=0.4,
        max_output_tokens=8192,
    )


# ---------------------------------------------------------------------------
# MCP server definitions
# ---------------------------------------------------------------------------

def _mcp_ingestion() -> MCPServerStdio:
    return MCPServerStdio(
        command="notebooklm-mcp",
        args=[],
        tool_filter=create_static_tool_filter(
            allowed_tool_names=[
                "notebook_list",
                "notebook_create",
                "notebook_get",
                "source_add",
                "research_start",
                "refresh_auth",
            ]
        ),
        cache_tools_list=True,
    )


def _mcp_readiness() -> MCPServerStdio:
    return MCPServerStdio(
        command="notebooklm-mcp",
        args=[],
        tool_filter=create_static_tool_filter(
            allowed_tool_names=[
                "research_status",
                "research_import",
                "notebook_get",
                "refresh_auth",
            ]
        ),
        cache_tools_list=True,
    )


def _mcp_studio() -> MCPServerStdio:
    return MCPServerStdio(
        command="notebooklm-mcp",
        args=[],
        tool_filter=create_static_tool_filter(
            allowed_tool_names=[
                "studio_create",
                "studio_status",
                "download_artifact",
                "notebook_get",
                "refresh_auth",
            ]
        ),
        cache_tools_list=True,
    )


# ---------------------------------------------------------------------------
# Phase 1: Ingestion + Readiness attempt
# ---------------------------------------------------------------------------
def build_ingestion_crew(
    topic: str, source_urls: list[str] | None = None
) -> Crew:
    agents_cfg = _load_yaml("agents.yaml")
    tasks_cfg = _load_yaml("tasks.yaml")
    llm = _build_llm()
    urls_str = ", ".join(source_urls) if source_urls else "none"
    interp = {"topic": topic, "source_urls": urls_str}

    ingestion_agent = Agent(
        role=agents_cfg["topic_ingestion_agent"]["role"],
        goal=agents_cfg["topic_ingestion_agent"]["goal"],
        backstory=agents_cfg["topic_ingestion_agent"]["backstory"],
        llm=llm,
        mcps=[_mcp_ingestion()],
        max_iter=20,
        max_retry_limit=3,
        verbose=True,
    )

    readiness_agent = Agent(
        role=agents_cfg["notebook_readiness_agent"]["role"],
        goal=agents_cfg["notebook_readiness_agent"]["goal"],
        backstory=agents_cfg["notebook_readiness_agent"]["backstory"],
        llm=llm,
        mcps=[_mcp_readiness()],
        max_iter=50,
        max_retry_limit=5,
        verbose=True,
    )

    ingest_task = Task(
        description=tasks_cfg["ingest_topic_task"]["description"].format(**interp),
        expected_output=tasks_cfg["ingest_topic_task"]["expected_output"],
        agent=ingestion_agent,
    )

    readiness_task = Task(
        description=tasks_cfg["check_readiness_task"]["description"].format(**interp),
        expected_output=tasks_cfg["check_readiness_task"]["expected_output"],
        agent=readiness_agent,
        context=[ingest_task],
    )

    return Crew(
        agents=[ingestion_agent, readiness_agent],
        tasks=[ingest_task, readiness_task],
        process=Process.sequential,
        verbose=True,
    )


# ---------------------------------------------------------------------------
# Phase 2: Individual content crews (one agent per crew for Python gating)
# ---------------------------------------------------------------------------

# Mapping: (agent_key, task_key, artifact_type)
CONTENT_AGENTS = [
    ("blog_generator_agent", "generate_blog_task", "report"),
    ("infographic_agent", "generate_infographic_task", "infographic"),
    ("slide_deck_agent", "generate_slide_deck_task", "slide_deck"),
]


def build_single_content_crew(
    agent_key: str,
    task_key: str,
    topic: str,
    notebook_id: str,
    source_count: int,
) -> Crew:
    """Build a crew with a single content-generation agent + task."""
    agents_cfg = _load_yaml("agents.yaml")
    tasks_cfg = _load_yaml("tasks.yaml")
    llm = _build_llm()
    interp = {"topic": topic, "source_urls": "n/a"}

    notebook_context = (
        f'The notebook is CONFIRMED READY. notebook_id="{notebook_id}", '
        f"source_count={source_count}. Proceed with content generation.\n\n"
    )

    agent = Agent(
        role=agents_cfg[agent_key]["role"],
        goal=agents_cfg[agent_key]["goal"],
        backstory=agents_cfg[agent_key]["backstory"],
        llm=llm,
        mcps=[_mcp_studio()],
        max_iter=30,
        max_retry_limit=3,
        verbose=True,
    )

    task = Task(
        description=notebook_context + tasks_cfg[task_key]["description"].format(**interp),
        expected_output=tasks_cfg[task_key]["expected_output"].format(**interp),
        agent=agent,
    )

    return Crew(
        agents=[agent],
        tasks=[task],
        process=Process.sequential,
        verbose=True,
    )


# ---------------------------------------------------------------------------
# Parse readiness output
# ---------------------------------------------------------------------------
def parse_readiness_output(raw: str) -> dict:
    """Extract notebook_id, task_id, source_count, status from crew output."""
    # Try JSON parse first
    try:
        json_match = re.search(r"\{[^}]+\}", raw, re.DOTALL)
        if json_match:
            data = json.loads(json_match.group())
            return {
                "notebook_id": data.get("notebook_id", ""),
                "task_id": data.get("task_id", ""),
                "source_count": int(data.get("source_count", 0)),
                "status": data.get("status", "failed"),
            }
    except (json.JSONDecodeError, ValueError):
        pass

    # Fallback: regex
    result = {"notebook_id": "", "task_id": "", "source_count": 0, "status": "failed"}

    nb_match = re.search(r'notebook_id["\s:=]+([a-f0-9-]+)', raw, re.IGNORECASE)
    if nb_match:
        result["notebook_id"] = nb_match.group(1)

    tid_match = re.search(r'task_id["\s:=]+([a-f0-9-]+)', raw, re.IGNORECASE)
    if tid_match:
        result["task_id"] = tid_match.group(1)

    sc_match = re.search(r'source_count["\s:=]+(\d+)', raw, re.IGNORECASE)
    if sc_match:
        result["source_count"] = int(sc_match.group(1))

    if "ready" in raw.lower() and result["source_count"] > 0:
        result["status"] = "ready"

    return result
