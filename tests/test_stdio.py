"""Real MCP subprocess handshake; does not require Fusion or change a board."""
import sys
import os
from pathlib import Path
import unittest

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class StdioTest(unittest.IsolatedAsyncioTestCase):
    async def test_initialize_and_tool_schema(self):
        root=Path(__file__).resolve().parents[1]
        parameters = StdioServerParameters(command=sys.executable,
                                           args=["-m", "fusion_mcp.routing_only"],
                                           env={"PYTHONPATH":os.pathsep.join(str(root/p) for p in ("server","offline"))})
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write) as client:
                initialized = await client.initialize()
                self.assertEqual(initialized.server_info.name, "fusion-routing")
                result = await client.list_tools()
                self.assertEqual({t.name for t in result.tools}, {"board_context", "route_connection", "move_parts", "check_board", "reroute_board"})
                self.assertEqual(initialized.server_info.version,"0.2.1")
                route = next(t for t in result.tools if t.name == "route_connection")
                self.assertEqual(set(route.input_schema["required"]), {"design", "from_pad", "to_pad"})


if __name__ == "__main__":
    unittest.main()
