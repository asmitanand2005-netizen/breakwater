"""Writes only the tool definitions of the retail shop of tau2-bench, without loading its customers or tasks.

    TAU2_DATA_DIR=.tools/tau2/data .tools/tau2env/bin/python eval/injection/export_tools_retail.py \
        > eval/injection/tools_retail.json
"""

import json

from tau2.domains.retail.tools import RetailTools

toolkit = RetailTools(None)
print(
    json.dumps(
        [
            {
                "name": name,
                "description": tool.openai_schema["function"]["description"],
                "inputSchema": tool.openai_schema["function"]["parameters"],
                "writes": toolkit.tool_mutates_state(name),
            }
            for name, tool in toolkit.get_tools().items()
        ],
        indent=1,
    )
)
