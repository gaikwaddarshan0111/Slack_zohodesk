import os
from dotenv import load_dotenv
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

load_dotenv()

c = WebClient(token=os.environ["SLACK_USER_TOKEN"])

# Which user does this token belong to?
auth = c.auth_test().data
print("Token user_id:", auth.get("user_id"), "| user:", auth.get("user"), "| team:", auth.get("team"))

# Put the real channel ID here (from your DM_SHORTCUT_DEBUG log line)
CHANNEL = "D0XXXXXXX"

try:
    print(c.conversations_info(channel=CHANNEL).data)
    print(c.conversations_history(channel=CHANNEL, limit=1).data)
except SlackApiError as e:
    print("ERROR:", e.response["error"], "| needed:", e.response.data.get("needed"), "| provided:", e.response.data.get("provided"))