import os
import json
import base64
import logging

import gspread
from google.oauth2.service_account import Credentials

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets"
]


def get_worksheet():
    encoded_credentials = os.environ.get(
        "GOOGLE_SERVICE_ACCOUNT_JSON_BASE64"
    )
    sheet_id = os.environ.get("GOOGLE_SHEET_ID")

    if not encoded_credentials or not sheet_id:
        raise ValueError("Google Sheets environment variables missing")

    credentials_json = base64.b64decode(
        encoded_credentials
    ).decode("utf-8")

    credentials_info = json.loads(credentials_json)

    credentials = Credentials.from_service_account_info(
        credentials_info,
        scopes=SCOPES
    )

    client = gspread.authorize(credentials)
    spreadsheet = client.open_by_key(sheet_id)

    return spreadsheet.worksheet("Registrations")


def sync_registration(user, team):
    try:
        worksheet = get_worksheet()

        worksheet.append_row([
            str(user.id),
            user.username,
            user.first_name,
            user.last_name,
            user.email,
            team.leader_phone_no,
            team.team_name,
            str(team.created_at),
            str(team.is_verified)
        ])

    except Exception:
        logger.exception("Google Sheets registration sync failed")
        