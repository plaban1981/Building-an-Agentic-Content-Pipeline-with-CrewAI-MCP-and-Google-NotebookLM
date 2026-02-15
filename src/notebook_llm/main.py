"""
CLI entry-point for the NotebookLM CrewAI agentic framework.

Three-stage execution:
  Phase 1: Ingestion Crew (creates notebook, kicks off research)
  GATE:    Python polling loop — calls notebook_get via MCP directly (no LLM)
           until source_count > 0 or 10-minute timeout
  Phase 2: Content Crew (blog, infographic, slides) — only if gate passes

Usage
-----
    python main.py "Agent Observability"
    python main.py "Quantum Computing" --url https://en.wikipedia.org/wiki/Quantum_computing
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv


def main() -> None:
    load_dotenv()

    parser = argparse.ArgumentParser(
        description="NotebookLM Agentic Content Generator — powered by CrewAI + MCP",
    )
    parser.add_argument(
        "topic",
        help="The topic to research and generate content for.",
    )
    parser.add_argument(
        "--url",
        dest="urls",
        action="append",
        default=[],
        help="Seed URL(s) to add to the notebook (repeatable).",
    )
    parser.add_argument(
        "--max-wait",
        type=int,
        default=600,
        help="Max seconds to wait for sources to load (default: 600).",
    )
    parser.add_argument(
        "--poll-interval",
        type=int,
        default=30,
        help="Seconds between source count polls (default: 30).",
    )

    args = parser.parse_args()
    topic: str = args.topic
    urls: list[str] = args.urls

    from src.notebook_llm.crew import (
        CONTENT_AGENTS,
        build_ingestion_crew,
        build_single_content_crew,
        parse_readiness_output,
    )
    from src.notebook_llm.mcp_poll import download_artifact, poll_studio_artifact, poll_until_ready

    # Ensure output dirs
    output_dir = Path(__file__).resolve().parents[2] / "output"
    for subdir in ("blogs", "infographics", "slides"):
        (output_dir / subdir).mkdir(parents=True, exist_ok=True)

    # ==================================================================
    # PHASE 1: Ingestion Crew (create notebook + start research)
    # ==================================================================
    print("=" * 60)
    print("  PHASE 1: Ingestion (create notebook + start research)")
    print(f"  Topic : {topic}")
    print(f"  URLs  : {urls if urls else 'none (web research only)'}")
    print("=" * 60)

    ingestion_crew = build_ingestion_crew(topic=topic, source_urls=urls or None)
    phase1_result = ingestion_crew.kickoff()
    raw_output = str(phase1_result)

    print("\n" + "-" * 60)
    print("  Phase 1 output:")
    print(f"  {raw_output[:500]}")
    print("-" * 60)

    # Extract notebook_id and task_id from Phase 1 (even if readiness agent said "failed")
    readiness = parse_readiness_output(raw_output)
    notebook_id = readiness["notebook_id"]
    task_id = readiness.get("task_id", "")
    source_count = readiness["source_count"]

    if not notebook_id:
        print("\n  FATAL: Could not extract notebook_id from Phase 1 output.")
        print("  Cannot proceed. Check agent logs above.")
        sys.exit(1)

    # Treat "none" string as no task_id
    if task_id and task_id.lower() == "none":
        task_id = ""

    print(f"\n  Notebook ID : {notebook_id}")
    print(f"  Task ID     : {task_id or '(none)'}")
    print(f"  Sources     : {source_count}")

    # ==================================================================
    # GATE: Python-level polling loop (direct MCP, no LLM)
    # Calls notebook_get + research_status + research_import as needed
    # ==================================================================
    if source_count > 0:
        print(f"\n  Sources already loaded ({source_count}). Skipping poll.")
        gate_result = {
            "notebook_id": notebook_id,
            "source_count": source_count,
            "status": "ready",
        }
    else:
        print("\n" + "=" * 60)
        print("  GATE: Waiting for sources to populate...")
        print(f"  Polling via nlm CLI every {args.poll_interval}s")
        print(f"  Max wait: {args.max_wait}s ({args.max_wait // 60} minutes)")
        if task_id:
            print(f"  Will monitor research_status and auto-import when done")
        print("  (No LLM calls — direct CLI subprocess polling)")
        print("=" * 60)

        gate_result = poll_until_ready(
            notebook_id=notebook_id,
            task_id=task_id or None,
            max_wait=args.max_wait,
            interval=args.poll_interval,
        )

    notebook_id = gate_result["notebook_id"]
    source_count = gate_result["source_count"]
    status = gate_result["status"]

    print(f"\n  Gate result:")
    print(f"    notebook_id  = {notebook_id}")
    print(f"    source_count = {source_count}")
    print(f"    status       = {status}")

    if status != "ready" or source_count == 0:
        print("\n" + "!" * 60)
        print("  GATE BLOCKED: Notebook still has 0 sources after polling.")
        print("  Content generation will NOT proceed.")
        print("!" * 60)
        print("\n  Troubleshooting:")
        print("  - Increase --max-wait (e.g. --max-wait 900)")
        print("  - Provide seed URLs: --url https://example.com/article")
        print("  - Check NotebookLM web UI for the notebook status")
        print("  - Run: nlm login --check")
        sys.exit(1)

    print(f"\n  GATE PASSED: {source_count} sources loaded!")

    # ==================================================================
    # PHASE 2: Content Generation (one agent at a time with studio gating)
    # ==================================================================
    print("\n" + "=" * 60)
    print("  PHASE 2: Content Generation")
    print(f"  notebook_id  = {notebook_id}")
    print(f"  source_count = {source_count}")
    print("=" * 60)

    results = {}
    artifact_labels = {"report": "Blog Post", "infographic": "Infographic", "slide_deck": "Slide Deck"}

    # Output paths for downloads
    safe_topic = topic.lower().replace(" ", "_").replace("/", "_")[:50]
    artifact_output_paths = {
        "report": str(output_dir / "blogs" / f"{safe_topic}_blog.md"),
        "infographic": str(output_dir / "infographics" / f"{safe_topic}_infographic"),
        "slide_deck": str(output_dir / "slides" / f"{safe_topic}_slides"),
    }

    for agent_key, task_key, artifact_type in CONTENT_AGENTS:
        label = artifact_labels.get(artifact_type, artifact_type)
        out_path = artifact_output_paths.get(artifact_type, "")

        print(f"\n  {'─' * 56}")
        print(f"  STEP: {label}")
        print(f"  {'─' * 56}")

        # Run the agent crew (studio_create + attempt download)
        crew = build_single_content_crew(
            agent_key=agent_key,
            task_key=task_key,
            topic=topic,
            notebook_id=notebook_id,
            source_count=source_count,
        )
        agent_result = crew.kickoff()
        print(f"\n  Agent output: {str(agent_result)[:300]}")

        # Python-level verification: poll studio_status until completed, then download
        print(f"\n  Verifying {label} generation via CLI...")
        # Slide decks and infographics can take longer to generate
        artifact_timeout = 600 if artifact_type in ("slide_deck", "infographic") else 300
        studio_result = poll_studio_artifact(
            notebook_id=notebook_id,
            artifact_type=artifact_type,
            output_path=out_path,
            max_wait=artifact_timeout,
            interval=20,
        )

        if studio_result["status"] == "completed":
            dl_status = "downloaded" if studio_result.get("downloaded") else "generated (download pending)"
            print(f"  {label}: VERIFIED {dl_status}.")
            results[artifact_type] = {
                "status": "completed",
                "artifact_id": studio_result["artifact_id"],
                "downloaded": studio_result.get("downloaded", False),
                "output_path": out_path,
                "agent_output": str(agent_result)[:200],
            }
        else:
            print(f"  {label}: generation status = {studio_result['status']}")
            results[artifact_type] = {
                "status": studio_result["status"],
                "artifact_id": studio_result.get("artifact_id", ""),
                "downloaded": False,
                "output_path": out_path,
                "agent_output": str(agent_result)[:200],
            }

    # ==================================================================
    # Summary
    # ==================================================================
    print("\n" + "=" * 60)
    print("  ALL PHASES COMPLETE")
    print("=" * 60)
    print(f"\n  Output directory : {output_dir}")
    print(f"  Blogs            : output/blogs/")
    print(f"  Infographics     : output/infographics/")
    print(f"  Slides           : output/slides/")

    print(f"\n  Artifact Status:")
    for atype, info in results.items():
        label = artifact_labels.get(atype, atype)
        if info["status"] == "completed" and info.get("downloaded"):
            status_icon = "OK"
            extra = f" -> {info.get('output_path', '')}"
        elif info["status"] == "completed":
            status_icon = "OK"
            extra = " (generated, download may need manual step)"
        else:
            status_icon = "!!"
            extra = ""
        print(f"    [{status_icon}] {label}: {info['status']}{extra}")

    print()


if __name__ == "__main__":
    main()
