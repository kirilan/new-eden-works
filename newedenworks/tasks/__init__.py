"""The `tasks` plugin: a to-do board per stream of work, on the dashboard and as `neworks tasks`."""

from __future__ import annotations

import os

from .. import __version__
from ..mcp import boolean, flags, schema
from ..panels import PAGE
from ..plugin import API_VERSION, Command, ConfigSpec, Panel, Plugin, Schema, Tool
from . import board, cmd_tasks


# The agent skill this plugin ships (`neworks agent install`, MCP prompts).
SKILLS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "skills")


def plugin() -> Plugin:
    return Plugin(
        name="tasks",
        version=__version__,
        api=API_VERSION,
        summary="a to-do board per stream of work; installed industry jobs tick themselves off",
        enhances=("industry",),
        config=ConfigSpec(defaults={"streams": list(board.DEFAULT_STREAMS), "site": None},
                          validate=cmd_tasks.validate),
        commands=(Command(("tasks",), help=("to-do board per stream (rigs, ships, planetary, ...): add, import a plan, "
                                            "move, tick off; installed jobs tick themselves off, and a "
                                            "review suggests new numbers"),
                          configure=cmd_tasks.configure, handler=cmd_tasks.cmd_tasks),),
        tables=(Schema("tasks", (board.TASKS_V1, board.tasks_v2), board.TABLES),),
        # Quick: read again between full rebuilds, so an installed job is ticked off within that time.
        panels=(Panel("tasks.board", "To-do", PAGE, data=cmd_tasks.panel_data, prefetch=cmd_tasks.prefetch, quick=True),),
        skills=SKILLS,
        hooks={"board": cmd_tasks.document, "edit": cmd_tasks.edit},
        tools=(Tool("tasks_list", command=("tasks",), title="To-do board",
                    description=("Open tasks per stream with their planned times, how many jobs are installed, and "
                                 "what the last review suggests for them."),
                    input_schema=schema(closed=boolean("also tasks closed in the last days")),
                    args=flags("list", closed="--closed")),),
    )
