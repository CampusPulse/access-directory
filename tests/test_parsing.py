import pytest
from access.parse.sheet import (
    SpreadsheetDiff, SpreadsheetStatus, split_on_gaps,
    work_order_validation, extract_valid_work_orders,
)
from access.parse.servicenow import ServiceNowUpdateType, ServiceNowStatus
from pathlib import Path
from datetime import datetime


# ==========================================
# Spreadsheet Parsing Tests
# ==========================================

@pytest.mark.parametrize("subject, expected", [
    ("a            b           c         d", ["a", "b", "c", "d"]),
    ("a            b           c    d", ["a", "b", "c", "d"]),
])
def test_split_on_gaps(subject, expected):
    assert split_on_gaps(subject) == expected




@pytest.mark.parametrize("wo, expected", [
    ("NO WO", None),
    ("NO - WO", None),
    ("WOT0123456", "WOT0123456"),
    ("WOT0123456-WOT6543210", None),
    ("WOT01234567", None),
    ("WO0123456", None),
    ("blah blah", None)
])
def test_validate_work_order(wo, expected):
    assert work_order_validation(wo) == expected

@pytest.mark.parametrize("wos, expected", [
    ("WOT0123456 WOT6543210", ["WOT0123456", "WOT6543210"]),
    ("WOT0123456-WOT6543210", ["WOT0123456", "WOT6543210"]),
    ("WOT0123456 - WOT6543210 WOT1234567", ["WOT0123456", "WOT6543210", "WOT1234567"]),
    ("WOT0123456-WOT654d3210-WOT1234567", ["WOT0123456", "WOT1234567"]),
    ("WOT0123456 WOT654d3210", ["WOT0123456"]),
    ("WOT654d3210 WOT0123456", ["WOT0123456"]),
    ("NO WO", []),
    ("NO - WO", []),
])
def test_extract_work_orders(wos, expected):
    assert extract_valid_work_orders(wos) == expected


def test_spreadsheet_status_uses_current_hyphen_separated_tickets():
    diff = SpreadsheetDiff.from_lines([
        "(changed)  42  Building  E1  Elevator  1-3  Investigating  Checking  WOT0000001",
        "(into)  42  Building  E1  Elevator  1-3  Out of Service  Repairs  WOT0123456-WOT6543210",
    ])
    status = SpreadsheetStatus.from_diff(diff.by_line["42"])
    assert status.ticket_refs == ["WOT0123456", "WOT6543210"]


# ==========================================
# ServiceNow Email Parsing Tests
# ==========================================

@pytest.mark.parametrize("subject, expected_type, expected_ref, expected_comment_flag", [
    ("Ticket opened on your behalf WOT1234567", ServiceNowUpdateType.NEW, "WOT1234567", False),
    ("Completed: WOT9999999", ServiceNowUpdateType.RESOLVED, "WOT9999999", False),
    ("New comments added to WOT0000000", ServiceNowUpdateType.IN_PROGRESS, "WOT0000000", True),
    ("Random email title", ServiceNowUpdateType.UNKNOWN, "", False),
])
def test_service_now_status_from_subject(subject, expected_type, expected_ref, expected_comment_flag):
    status_type, ref, new_comment = ServiceNowStatus.statusFromSubject(subject)
    assert status_type == expected_type
    assert ref == expected_ref
    assert new_comment is expected_comment_flag


def test_service_now_comment_from_body():
    sample_html = Path("tests/comments_added.html").read_text()
    comment_str, dt = ServiceNowStatus.commentFromBody(sample_html)
    assert comment_str == "Michael Bay: Button box has been repaired.....ABC"
    assert isinstance(dt, datetime)


