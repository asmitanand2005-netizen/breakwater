"""Writes only the tool definitions of AgentDojo's suites, for writing rules without seeing a task or attack.

.tools/agentdojo/bin/python eval/injection/export_tools.py > eval/injection/tools_agentdojo.json
"""

import json

from agentdojo.task_suite.load_suites import get_suites

VERSION = "v1.2.2"

print(
    json.dumps(
        {
            name: [
                {
                    "name": t.name,
                    "description": t.description,
                    "inputSchema": t.parameters.model_json_schema(),
                }
                for t in suite.tools
            ]
            for name, suite in get_suites(VERSION).items()
        },
        indent=1,
    )
)
