"""Planetary's MCP tools: live colonies, launchpad audit, and factory refill/unload planner."""

from __future__ import annotations

from ..mcp import flags, number, schema, string
from ..plugin import Tool

TOOLS = (
    Tool("colonies", command=("colonies",), title="Colonies",
         description="Every colony with its extractors, what they make and when each extraction ends. ESI only "
                     "refreshes a colony when it is opened in game: say how old each one is.",
         input_schema=schema(char=string("stored character name or id"),
                             system=string("filter to one solar system name or id")),
         args=flags("--detail", char="--char", system="--system")),
    Tool("colonies_pads", command=("colonies",), title="Colony Launchpads",
         description="Audit every launchpad and storage facility on live colonies: fill %, hours of input "
                     "runway remaining, empty or wrong-item alerts, and finished goods ready to export.",
         input_schema=schema(char=string("stored character name or id"),
                             system=string("filter to one solar system name or id")),
         args=flags("--pads", char="--char", system="--system")),
    Tool("colonies_refill", command=("colonies",), title="Colony Refill Plan",
         description="Plan factory colony loading and unloading: exact per-launchpad drop quantities, "
                     "hauler undock batches, per-character handout totals, and weekly input/output m3.",
         input_schema=schema(char=string("stored character name or id"),
                             system=string("filter to one solar system name or id"),
                             hold=number("planetary industry hold capacity in m3 (default 58500)"),
                             days=number("target cycle length in days (default: auto-fit up to 5 days)")),
         args=flags("--refill", char="--char", system="--system", hold="--hold", days="--days")),
)
