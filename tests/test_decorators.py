import unittest
from unittest.mock import patch

from tools.decorators import read_tool, write_tool


class AnnotationTests(unittest.TestCase):
    @patch("tools.decorators.tool")
    def test_wire_hints(self, tool):
        read_tool()
        hints = tool.call_args.kwargs["annotations"].model_dump(
            by_alias=True, exclude_none=True
        )
        self.assertEqual(
            hints, {"readOnlyHint": True, "idempotentHint": True, "openWorldHint": True}
        )
        write_tool(destructive=True)
        hints = tool.call_args.kwargs["annotations"].model_dump(
            by_alias=True, exclude_none=True
        )
        self.assertEqual(
            hints,
            {
                "readOnlyHint": False,
                "destructiveHint": True,
                "idempotentHint": False,
                "openWorldHint": True,
            },
        )
