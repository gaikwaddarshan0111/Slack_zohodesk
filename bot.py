import os
import re
import logging
import json
from datetime import datetime, timezone, timedelta

from dotenv import load_dotenv
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from zoho_ticket import create_zoho_ticket


# ------------------------------------------
# 1. Environment Configuration
# ------------------------------------------

load_dotenv(override=False)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = App(token=os.environ["SLACK_BOT_TOKEN"])

# Use each token only for conversations it is authorized to access.
slack_bot_client = WebClient(token=os.environ["SLACK_BOT_TOKEN"])
slack_user_client = (
    WebClient(token=os.environ["SLACK_USER_TOKEN"])
    if os.getenv("SLACK_USER_TOKEN")
    else None
)


# ------------------------------------------
# External Slack Channel Validation
# ------------------------------------------

def is_external_channel(channel_id):
    """Allow ticket creation only in slack connect channels."""

    if not channel_id:
        logger.warning("CHANNEL_VALIDATION_FAILED missing_channel_id")
        return False

    clients = []

    if slack_user_client is not None:
        clients.append(("user", slack_user_client))

    clients.append(("bot", slack_bot_client))

    for token_type, slack_client in clients:
        try:
            response = slack_client.conversations_info(
                channel=channel_id
            )

            channel = response.get("channel") or {}


            is_external = channel.get("is_ext_shared") is True

            is_conversation_channel = (
                channel.get("is_channel") is True
                or channel.get("is_group") is True
            )

            is_dm = (
                channel.get("is_im") is True
                or channel.get("is_mpim") is True
            )

            allowed = (
                is_external
                and is_conversation_channel
                and not is_dm
            )


            logger.info(
                "CHANNEL_VALIDATION channel=%s token=%s "
                "external=%s allowed=%s",
                channel_id,
                token_type,
                is_external,
                allowed
            )

            return allowed

        except SlackApiError as error:
            logger.warning(
                "CHANNEL_VALIDATION_ERROR channel=%s "
                "token=%s error=%s",
                channel_id,
                token_type,
                error.response.get("error")
            )
    return False


# ------------------------------------------
# 2. Build Description from Slack Conversation
# ------------------------------------------

MAX_DESCRIPTION_LENGTH = 2999
MAX_REPLIES = 10
MAX_CHAT_MESSAGES = 10


# ------------------------------------------
# Slack User Mention Resolver
# ------------------------------------------

slack_user_cache = {}

def resolve_slack_mentions(text):
    """Replace Slack user mentions with readable display names."""

    if not text:
        return ""

    def replace_user(match):
        user_id = match.group(1)

        if user_id in slack_user_cache:
            return "@" + slack_user_cache[user_id]

        clients = [slack_bot_client]

        if slack_user_client is not None:
            clients.append(slack_user_client)

        for client in clients:
            try:
                result = client.users_info(user=user_id)
                user = result.get("user") or {}
                profile = user.get("profile") or {}

                name = (
                    profile.get("display_name")
                    or profile.get("real_name")
                    or user.get("real_name")
                    or user.get("name")
                )

                if name:
                    slack_user_cache[user_id] = name
                    return "@" + name

            except SlackApiError as error:
                logger.warning(
                    "MENTION_RESOLUTION_FAILED user=%s error=%s",
                    user_id,
                    error.response.get("error"),
                )

        return match.group(0)

    return re.sub(
        r"<@([A-Z0-9]+)(?:\|[^>]+)?>",
        replace_user,
        text,
    )





# Bound API work while the Slack modal is being populated.
DAILY_THREAD_LOOKBACK_DAYS = 7
DAILY_HISTORY_MAX_PAGES = 10
DAILY_THREAD_MAX_PAGES = 5
DAILY_MAX_THREADS = 25
DAILY_PAGE_SIZE = 100
DAILY_IST = timezone(timedelta(hours=5, minutes=30))


def get_slack_thread_description(body, *, now=None):
    """Collect today's channel messages and active threads, as of modal open.

    Older thread parents are included only as labeled context for a reply
    posted today. Discover parents from a bounded recent channel history
    plus the explicitly selected thread (regardless of its age).
    """
    now = datetime.now(DAILY_IST) if now is None else now.astimezone(DAILY_IST)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    oldest, latest = start.timestamp(), now.timestamp()
    lookback = (start - timedelta(days=DAILY_THREAD_LOOKBACK_DAYS)).timestamp()
    channel_id = (body.get("channel") or {}).get("id")
    selected = body.get("message") or {}
    selected_ts = selected.get("ts")
    selected_parent = selected.get("thread_ts") or selected_ts
    messages = {}
    contexts = {}
    candidates = {}
    incomplete = False

    def timestamp(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return -1

    def is_today(message):
        return oldest <= timestamp(message.get("ts")) <= latest

    def add_today(message):
        if is_today(message):
            messages[str(message["ts"])] = message

    def consider_parent(message):
        ts = message.get("ts")
        if not ts or (message.get("thread_ts") or ts) != ts:
            return
        try:
            count = int(message.get("reply_count") or 0)
        except (TypeError, ValueError):
            count = 0
        if not count:
            return
        last_reply = timestamp(message.get("latest_reply"))
        # Parents today have only today's replies; older parents must have
        # recent activity (if Slack omits latest_reply, inspect the thread).
        if is_today(message) or last_reply >= oldest or last_reply == -1:
            candidates[str(ts)] = message

    clients = []
    if slack_user_client is not None:
        clients.append(("user", slack_user_client))
    clients.append(("bot", slack_bot_client))

    def paged(method, params, max_pages):
        """Read cursor pages; retry with the other authorized client if needed."""
        best = []
        for label, client in clients:
            collected = []
            cursor = None
            seen = set()
            window = dict(params)
            try:
                for _ in range(max_pages):
                    args = dict(window, limit=DAILY_PAGE_SIZE)
                    if cursor:
                        args["cursor"] = cursor
                    response = getattr(client, method)(**args)
                    page = response.get("messages") or []
                    collected.extend(page)
                    cursor = (response.get("response_metadata") or {}).get(
                        "next_cursor", ""
                    )
                    if not cursor and not response.get("has_more"):
                        return collected, False
                    if cursor:
                        if cursor in seen:
                            break
                        seen.add(cursor)
                        continue

                    # Slack may signal more results using only has_more.
                    # Advance the time boundary by one microsecond to avoid
                    # returning the same boundary message on an inclusive call.
                    if not page:
                        break
                    valid_ts = [
                        timestamp(m.get("ts")) for m in page
                        if timestamp(m.get("ts")) >= 0
                    ]
                    if not valid_ts:
                        break
                    if method == "conversations_history":
                        boundary = min(valid_ts) - 0.000001
                        if boundary >= float(window["latest"]):
                            break
                        window["latest"] = f"{boundary:.6f}"
                    else:
                        boundary = max(valid_ts) + 0.000001
                        if boundary <= float(window["oldest"]):
                            break
                        window["oldest"] = f"{boundary:.6f}"
                    if float(window["oldest"]) > float(window["latest"]):
                        break
                if len(collected) > len(best):
                    best = collected
                # An incomplete page limit is unlikely to be fixed by
                # switching tokens; surface an explicit warning instead.
                return best, True
            except Exception as error:
                logger.warning(
                    "SLACK_DAILY_FETCH_FAILED method=%s token=%s channel=%s error_type=%s",
                    method, label, channel_id, type(error).__name__,
                )
                if len(collected) > len(best):
                    best = collected
        return best, True

    # A message from the shortcut is useful even if API access fails,
    # but never insert a prior-day selected message as today's content.
    add_today(selected)
    if channel_id:
        # Prioritize current-day retrieval before looking for older parents.
        today, partial = paged(
            "conversations_history",
            dict(channel=channel_id, oldest=f"{oldest:.6f}",
                 latest=f"{latest:.6f}", inclusive=True),
            DAILY_HISTORY_MAX_PAGES,
        )
        incomplete |= partial
        for message in today:
            add_today(message)
            consider_parent(message)

        # Threads started before today do not appear in today's history
        # unless a reply is broadcast. Inspect recently created parents.
        recent, partial = paged(
            "conversations_history",
            dict(channel=channel_id, oldest=f"{lookback:.6f}",
                 latest=f"{oldest - 0.000001:.6f}", inclusive=True),
            DAILY_HISTORY_MAX_PAGES,
        )
        incomplete |= partial
        for message in recent:
            consider_parent(message)

        # A broadcast reply in today's history identifies its parent.
        for message in list(messages.values()):
            ts = message.get("thread_ts")
            if ts and ts != message.get("ts"):
                candidates.setdefault(str(ts), {})

        # The selected shortcut may be on a thread whose parent is much
        # older than the history lookback. Probe it explicitly.
        if selected_parent:
            candidates.setdefault(str(selected_parent), {})

        ordered_parents = sorted(
            candidates,
            key=lambda ts: (
                ts == str(selected_parent),
                timestamp(ts) >= oldest,
                timestamp(candidates[ts].get("latest_reply")),
                timestamp(ts),
            ),
            reverse=True,
        )
        if len(ordered_parents) > DAILY_MAX_THREADS:
            incomplete = True

        for parent_ts in ordered_parents[:DAILY_MAX_THREADS]:
            if timestamp(parent_ts) > latest:
                continue
            parent = candidates[parent_ts]
            thread, partial = paged(
                "conversations_replies",
                dict(channel=channel_id, ts=parent_ts,
                     oldest=f"{oldest:.6f}", latest=f"{latest:.6f}",
                     inclusive=True),
                DAILY_THREAD_MAX_PAGES,
            )
            incomplete |= partial
            for message in thread:
                if str(message.get("ts")) == parent_ts:
                    parent = message
                add_today(message)

            # Slack can omit a parent outside the requested time window.
            # Retrieve just that parent for context if today's reply exists.
            active = any(
                str(msg.get("thread_ts")) == parent_ts
                and str(msg.get("ts")) != parent_ts
                for msg in messages.values()
            )
            if active and timestamp(parent_ts) < oldest:
                if not parent.get("text"):
                    if str(selected_ts) == parent_ts:
                        parent = selected
                    else:
                        root, root_partial = paged(
                            "conversations_history",
                            dict(channel=channel_id, oldest=parent_ts,
                                 latest=parent_ts, inclusive=True),
                            1,
                        )
                        incomplete |= root_partial
                        parent = next(
                            (m for m in root if str(m.get("ts")) == parent_ts),
                            {},
                        )
                if parent.get("text"):
                    contexts[parent_ts] = parent
                else:
                    incomplete = True
    else:
        incomplete = True

    # Chronological order, with older parents clearly distinguished from
    # current-day messages. Timestamp keys also deduplicate broadcast replies.
    parts = []
    for ts, msg in sorted(
        {**contexts, **messages}.items(), key=lambda item: timestamp(item[0])
    ):
        content = (msg.get("text") or "").strip()
        if not content:
            continue
        content = resolve_slack_mentions(content)

        # Retrieve slack sender name
        user_id = msg.get("user")

        if user_id:
            mention = chr(60) + "@" + user_id + chr(62)

            sender_name = resolve_slack_mentions(mention)

            if sender_name == mention:
                sender_name = f"User ({user_id})"
            else:
                sender_name = sender_name.lstrip("@")

        elif msg.get("bot_profile"):
            sender_name = (
                msg["bot_profile"].get("name") or "Slack Bot"
            )

        else:
            sender_name = msg.get("username") or "Unknown User"

        # Format message with sender name
        content = f"{sender_name}: {content}"

        # Preserve older thread parent context
        if ts in contexts:
            parent_date = datetime.fromtimestamp(
                timestamp(ts), DAILY_IST
            )

            content = (
                f"[Older thread parent - {parent_date:%d %b %Y %H:%M} IST; "
                f"context only]\n{content}"
            )

        parts.append(content)

    if not parts:
        result = f"[No Slack message text found for {start:%d %b %Y} (IST).]"
    else:
        result = "\n\n".join(parts)

    warning = (
        "[Daily conversation may be incomplete due to Slack access or "
        "retrieval limits. Review before submitting.]\n\n"
        if incomplete else ""
    )

    result = warning + result

    suffix = "\n\n[Conversation truncated; review before submitting.]"

    if len(result) > MAX_DESCRIPTION_LENGTH:
        result = result[:MAX_DESCRIPTION_LENGTH - len(suffix)] + suffix

    return result
# ------------------------------------------
# 3. Slack Ticket Modal Builder
# ------------------------------------------

def build_ticket_modal(description=""):
    """Build the redesigned, Slack-native ticket creation form."""
    description_element = {
        "type": "plain_text_input",
        "action_id": "description",
        "multiline": True,
        "max_length": MAX_DESCRIPTION_LENGTH,
        "placeholder": {
            "type": "plain_text",
            "text": "Enter or review the issue description"
        }
    }
    if description:
        description_element["initial_value"] = description[:MAX_DESCRIPTION_LENGTH]

    return {
        "type": "modal",
        "callback_id": "ticket_modal",
        "title": {"type": "plain_text", "text": "Create Support Ticket"},
        "submit": {"type": "plain_text", "text": "Create Ticket"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": (
                        ":ticket: *Zoho Desk Support*\n"
                        "Create a support ticket from this Slack conversation."
                    )
                }
            },
            {
                "type": "context",
                "elements": [{
                    "type": "mrkdwn",
                    "text": (
                        ":information_source: *Conversation auto-filled.* "
                        "Review and edit the details before creating the ticket."
                    )
                }]
            },
            {"type": "divider"},
            {
                "type": "input",
                "block_id": "subject_block",
                "label": {"type": "plain_text", "text": "Ticket Subject"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": "subject",
                    "max_length": 200,
                    "placeholder": {
                        "type": "plain_text",
                        "text": "e.g. SMS History not visible in Zoho CRM"
                    }
                }
            },
            {
                "type": "input",
                "block_id": "description_block",
                "label": {"type": "plain_text", "text": "Conversation Description"},
                "hint": {
                    "type": "plain_text",
                    "text": "Today (IST) and active thread context. Editable before submission."
                },
                "element": description_element
            },
            {"type": "divider"},
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "*Ticket Details*"}
            },
            {
                "type": "input",
                "block_id": "email_block",
                "label": {"type": "plain_text", "text": "Customer Email"},
                "element": {
                    "type": "email_text_input",
                    "action_id": "email",
                    "placeholder": {
                        "type": "plain_text",
                        "text": "customer@example.com"
                    }
                }
            },
            
            {
                "type": "context",
                "elements": [{
                    "type": "mrkdwn",
                    "text": ":office: *Department:* Support (configured in Zoho Desk)"
                }]
            },
            {"type": "divider"},
            {
                "type": "context",
                "elements": [{
                    "type": "mrkdwn",
                    "text": (
                        ":lock: Remove unrelated or sensitive content "
                        "from the description before submitting."
                    )
                }]
            }
        ]
    }


# ------------------------------------------
# 4. Loading / Result Modal
# ------------------------------------------

def build_status_modal(title, message):

    return {
        "type": "modal",

        "title": {
            "type": "plain_text",
            "text": title
        },

        "close": {
            "type": "plain_text",
            "text": "Close"
        },

        "blocks": [
            {
                "type": "section",

                "text": {
                    "type": "mrkdwn",
                    "text": message
                }
            }
        ]
    }


# ------------------------------------------
# 5. Slack Message Shortcut
# ------------------------------------------

@app.shortcut("create_zoho_ticket")
def create_ticket(ack, body, client):

    # Acknowledge Slack immediately
    ack()

    selected = body.get("message") or {}
    channel = body.get("channel") or {}

    channel_id = channel.get("id")

    # Restrict ticket creation to external channels
    if not is_external_channel(channel_id):

        logger.warning(
            "TICKET_CREATION_BLOCKED channel=%s",
            channel_id
        )

        try:
            client.views_open(
                trigger_id=body["trigger_id"],
                view=build_status_modal(
                    title="Access Restricted",
                    message=(
                        ":no_entry: *Ticket Creation Restricted*\n\n"
                        "Zoho Desk tickets can only be created "
                        "from external Slack Connect channels.\n\n"
                        "Internal channels and direct messages "
                        "are not supported."
                    )
                )
            )

        except SlackApiError:
            logger.exception("Unable to display restriction modal")

        return


    logger.warning(
        "DM_SHORTCUT_DEBUG channel_id=%s channel_name=%s "
        "message_present=%s message_ts=%s thread_ts=%s "
         "text_length=%s user_id=%s",
        channel.get("id"),
        channel.get("name"),
        bool(selected),
        selected.get("ts"),
        selected.get("thread_ts"),
        len(selected.get("text") or ""),
        body.get("user", {}).get("id"),

    )

    try:

        # First open a loading modal
        loading_view = build_status_modal(
            title="Zoho Desk Ticket",
            message=(
                "Fetching Slack conversation..."
            )
        )

        opened = client.views_open(
            trigger_id=body["trigger_id"],
            view=loading_view
        )

        view_id = opened["view"]["id"]

        logger.info(
            "Slack ticket modal opened."
        )

        # Fetch the original message and replies
        description = (
            get_slack_thread_description(body)
        )

        logger.info(
            "Conversation description retrieved. "
            "Length: %s characters",
            len(description)
        )

        # Create final form with description
        ticket_view = build_ticket_modal(
            description=description
        )

        ticket_view["private_metadata"] = json.dumps({
            "channel_id": channel_id
        })

        # Replace loading modal with ticket form
        response = client.views_update(
            view_id=view_id,
            view=ticket_view
        )

        logger.info(
            "Modal update successful: %s",
            response["ok"]
        )

        # Verify description in Slack response
        for block in response["view"]["blocks"]:

            if (
                block.get("block_id")
                == "description_block"
            ):

                populated_value = (
                    block["element"].get(
                        "initial_value", ""
                    )
                )

                logger.info(
                    "Prefilled description length: %s",
                    len(populated_value)
                )

                break

        logger.info(
            "Ticket form displayed successfully."
        )

    except SlackApiError as error:

        logger.error(
            "Slack shortcut API error: %s",
            error.response.get("error")
        )

    except Exception:

        logger.exception(
            "Unexpected shortcut error"
        )


# ------------------------------------------
# 6. Handle Ticket Form Submission
# ------------------------------------------

@app.view("ticket_modal")
def handle_ticket_submission(
    ack,
    body,
    view,
    client
):

    logger.info(
        "Slack ticket form submitted."
    )

    values = view["state"]["values"]

    subject = (
        values["subject_block"]
        ["subject"]["value"]
    )

    description = (
        values["description_block"]
        ["description"]["value"]
    )

    email = (
        values["email_block"]
        ["email"]["value"]
    )

    priority = "P3"
    

    # Keep modal open with processing status
    ack(
        response_action="update",
        view=build_status_modal(
            title="Creating Ticket",
            message=(
                "Creating your "
                "Zoho Desk ticket..."
            )
        )
    )

    logger.info(
        "Processing ticket request from Slack."
    )


    # Revalidate original Slack channel before ticket creation
    try:
        metadata = json.loads(
            view.get("private_metadata") or "{}"
        )
        channel_id = metadata.get("channel_id")

    except (ValueError, TypeError):
        channel_id = None

    if not is_external_channel(channel_id):

        logger.warning(
            "TICKET_SUBMISSION_BLOCKED channel=%s",
            channel_id
        )

        try:
            client.views_update(
                view_id=view["id"],
                view=build_status_modal(
                    title="Access Restricted",
                    message=(
                        ":no_entry: *Ticket creation blocked.*\n\n"
                        "Tickets can only be created from "
                        "external Slack Connect channels."
                    )
                )
            )

        except SlackApiError:
            logger.exception(
                "Failed to show submission restriction"
            )

        return


    try:


        # FINAL SECURITY CHECK BEFORE ZOHO API CALL
        logger.warning(
            "FINAL_CHANNEL_CHECK channel_id=%s",
            channel_id
        )

        if not is_external_channel(channel_id):
            logger.error(
                "SECURITY_BLOCK: Internal channel attempted "
                "ticket creation. channel_id=%s",
                channel_id
            )

            message = (
                ":no_entry: *Ticket Creation Blocked*\n\n"
                "Zoho Desk tickets can only be created "
                "from external Slack Connect channels."
            )

        else:
            logger.info(
                "EXTERNAL_CHANNEL_VERIFIED channel_id=%s",
                channel_id
            )

            result = create_zoho_ticket(
                subject=subject,
                description=description,
                email=email,
                priority=priority
            )

        if result:

            ticket_number = result.get(
                "ticketNumber", "N/A"
            )

            ticket_id = result.get(
                "id", "N/A"
            )

            ticket_url = result.get(
                "webUrl"
            )

            message = (
                "*Ticket created successfully!*\n\n"
                f"*Ticket Number:* {ticket_number}\n"
                f"*Ticket ID:* {ticket_id}\n"
                f"*Priority:* {priority}"
            )

            if ticket_url:
                message += (
                    f"\n\n<{ticket_url}|Open in Zoho Desk>"
                )

            logger.info(
                "Zoho Desk ticket created: %s",
                ticket_number
            )

        else:

            message = (
                ":warning: *Ticket creation failed.*\n"
                "Check the Python terminal for "
                "the Zoho Desk API error."
            )

    except Exception:

        logger.exception(
            "Zoho Desk ticket creation error"
        )

        message = (
            ":warning: *Unable to create ticket.*\n"
            "Please check the application logs."
        )

    # Display final result in Slack
    try:

        response = client.views_update(
            view_id=view["id"],
            view=build_status_modal(
                title="Zoho Desk Result",
                message=message
            )
        )

        logger.info(
            "Ticket result modal updated: %s",
            response["ok"]
        )

    except SlackApiError as error:

        logger.error(
            "Result modal update failed: %s",
            error.response.get("error")
        )


# ------------------------------------------
# 7. Start Slack Bot
# ------------------------------------------

if __name__ == "__main__":

    print("Slack Zoho Desk Bot is running...")

    SocketModeHandler(
        app,
        os.environ["SLACK_APP_TOKEN"]
    ).start()
