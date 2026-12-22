
import unittest
import json
from unittest.mock import MagicMock, patch

from main import handle_slash_command


class SlashCommandTests(unittest.TestCase):

    def setUp(self):
        self.ack = MagicMock()
        self.client = MagicMock()
        self.logger = MagicMock()

        self.body = {
            "command": "/createticket",
            "channel_id": "C123456",
            "trigger_id": "test-trigger-id",
            "user_id": "U123456"
        }

        self.client.views_open.return_value = {
            "ok": True,
            "view": {"id": "V123456"}
        }

    @patch("main.get_slack_thread_description")
    @patch("main.is_external_channel")
    def test_external_channel(self, external, description):

        external.return_value = True
        description.return_value = "User A: SMS delivery issue"

        handle_slash_command(
            self.ack,
            self.body,
            self.client,
            self.logger
        )

        self.ack.assert_called_once()
        self.client.views_open.assert_called_once()
        self.client.views_update.assert_called_once()

        external.assert_called_once_with("C123456")

        description.assert_called_once_with({
            "channel": {"id": "C123456"},
            "message": {}
        })

        view = self.client.views_update.call_args.kwargs["view"]

        self.assertEqual(view["callback_id"], "ticket_modal")

        self.assertEqual(
            json.loads(view["private_metadata"])["channel_id"],
            "C123456"
        )

        description_block = next(
            block for block in view["blocks"]
            if block.get("block_id") == "description_block"
        )

        self.assertEqual(
            description_block["element"]["initial_value"],
            "User A: SMS delivery issue"
        )

    @patch("main.get_slack_thread_description")
    @patch("main.is_external_channel")
    def test_internal_channel_blocked(self, external, description):

        external.return_value = False

        handle_slash_command(
            self.ack,
            self.body,
            self.client,
            self.logger
        )

        self.ack.assert_called_once()
        description.assert_not_called()

        view = self.client.views_update.call_args.kwargs["view"]

        self.assertEqual(
            view["title"]["text"],
            "Access Restricted"
        )

    @patch("main.get_slack_thread_description")
    @patch("main.is_external_channel")
    def test_empty_conversation(self, external, description):

        external.return_value = True
        description.return_value = ""

        handle_slash_command(
            self.ack,
            self.body,
            self.client,
            self.logger
        )

        view = self.client.views_update.call_args.kwargs["view"]

        description_block = next(
            block for block in view["blocks"]
            if block.get("block_id") == "description_block"
        )

        self.assertEqual(
            description_block["element"]["initial_value"],
            "No Slack conversation available."
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
