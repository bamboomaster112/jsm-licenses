#!/usr/bin/env python3
"""
=============================================================================
JSM Agent License Optimization Audit Script
=============================================================================
Platform:   Atlassian Jira Service Management Cloud

Prerequisites:
  1. Python 3.8+
  2. pip install requests python-dateutil tabulate python-dotenv
  3. A .env file with credentials (copy from .env.example)
  4. Org Admin access for the Admin API

APIs Used (Jira Cloud REST API v3):
  - POST /rest/api/3/search/jql          Fetch issues with nextPageToken pagination
  - GET  /rest/api/3/issue/{key}/changelog  Who transitioned / changed fields
  - GET  /rest/api/3/issue/{key}/comment    Comments with sd.public.comment property
  - GET  /rest/api/3/issue/{key}/worklog    Time logged per user
  - GET  /rest/api/3/group/member           Licensed agent group members
  - GET  /rest/api/3/applicationrole        Auto-detect JSM agent groups
  - GET  /rest/api/3/field                  Detect approver field name
  - GET  /rest/servicedeskapi/servicedesk   Auto-detect JSM projects
  - GET  /admin/v1/orgs/{orgId}/directory/users/{id}/last-active-dates

Scoring (100 points total):
  Issue transitions by agent      20 pts   Only agents can transition JSM tickets
  Issues assigned to agent        15 pts   Only agents can be assigned JSM tickets
  Customer-facing comments        15 pts   Only agents can reply to customers
  Issues created by agent         10 pts   Agents create via Jira UI, not portal
  Worklog entries                 10 pts   Time tracking on service requests
  JSM product login               10 pts   Confirms product access usage
  Internal comments                5 pts   Agent collaboration on tickets
  Approval actions                 5 pts   Agents acting as approvers
  Historical assignment            5 pts   Was assignee at any point
  Admin/config actions             5 pts   JSM configuration changes

Usage:
  1. cp .env.example .env && edit .env
  2. python3 jsm_license_audit.py
  3. Output: Console summary + CSV (jsm_license_audit_report.csv)
=============================================================================
"""

import requests
import json
import csv
import sys
import os
import time
from datetime import datetime, timedelta, timezone
from dateutil import parser as dateparser
from collections import defaultdict

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # dotenv is optional; user can set env vars directly

# =============================================================================
# CONFIGURATION
# =============================================================================

JIRA_BASE_URL = os.getenv("JIRA_BASE_URL", "").rstrip("/")
JIRA_EMAIL = os.getenv("JIRA_EMAIL", "")
JIRA_API_TOKEN = os.getenv("JIRA_API_TOKEN", "")
ADMIN_API_KEY = os.getenv("ADMIN_API_KEY", "")
ORG_ID = os.getenv("ORG_ID", "")

JSM_AGENT_GROUPS = []  # Auto-detects if empty
EXCLUDE_GROUP_PATTERNS = ["customer", "stakeholder"]
LOOKBACK_DAYS = 180
JSM_PROJECT_KEYS = []  # Auto-detects if empty
OUTPUT_CSV = "jsm_license_audit_report.csv"
API_DELAY = 0.1
ISSUE_PAGE_SIZE = 100  # Issues per page when fetching

# =============================================================================

CUTOFF_DATE = datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)
CUTOFF_DATE_STR = CUTOFF_DATE.strftime("%Y-%m-%d")
CUTOFF_ISO = CUTOFF_DATE.isoformat()

session = requests.Session()
session.auth = (JIRA_EMAIL, JIRA_API_TOKEN)
session.headers.update({"Accept": "application/json", "Content-Type": "application/json"})


def log(msg, level="INFO"):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] [{level}] {msg}")


# =========================================================================
# HTTP helpers with rate-limit retry
# =========================================================================
def jira_get(endpoint, params=None):
    url = f"{JIRA_BASE_URL}{endpoint}"
    time.sleep(API_DELAY)
    resp = session.get(url, params=params)
    if resp.status_code == 429:
        wait = int(resp.headers.get("Retry-After", 30))
        log(f"Rate limited, waiting {wait}s...", "WARN")
        time.sleep(wait)
        return jira_get(endpoint, params)
    resp.raise_for_status()
    return resp.json()


def jira_post(endpoint, payload):
    url = f"{JIRA_BASE_URL}{endpoint}"
    time.sleep(API_DELAY)
    resp = session.post(url, json=payload)
    if resp.status_code == 429:
        wait = int(resp.headers.get("Retry-After", 30))
        log(f"Rate limited, waiting {wait}s...", "WARN")
        time.sleep(wait)
        return jira_post(endpoint, payload)
    resp.raise_for_status()
    return resp.json()


def admin_get(endpoint):
    url = f"https://api.atlassian.com{endpoint}"
    headers = {"Authorization": f"Bearer {ADMIN_API_KEY}", "Accept": "application/json"}
    time.sleep(API_DELAY)
    resp = requests.get(url, headers=headers)
    if resp.status_code == 429:
        wait = int(resp.headers.get("Retry-After", 30))
        time.sleep(wait)
        return admin_get(endpoint)
    if resp.status_code != 200:
        return None
    return resp.json()


# =========================================================================
# STEP 1: Detect JSM agent groups and fetch members
# =========================================================================
def detect_jsm_agent_groups():
    if JSM_AGENT_GROUPS:
        log(f"Using configured JSM agent groups: {JSM_AGENT_GROUPS}")
        return JSM_AGENT_GROUPS

    log("Auto-detecting JSM agent groups via /rest/api/3/applicationrole...")
    jsm_groups = []
    try:
        roles = jira_get("/rest/api/3/applicationrole")
        for role in roles:
            key = role.get("key", "").lower()
            if any(k in key for k in ["jira-servicedesk", "jira-servicemanagement",
                                       "jira-service-desk", "jira-service-management"]):
                for g in role.get("defaultGroups", []) + role.get("groups", []):
                    if g not in jsm_groups:
                        jsm_groups.append(g)
    except Exception as e:
        log(f"applicationrole API failed: {e}", "WARN")

    if not jsm_groups:
        log("Falling back to group name pattern matching...", "WARN")
        for pattern in ["jira-servicemanagement", "jira-servicedesk"]:
            try:
                data = jira_get("/rest/api/3/groups/picker",
                                params={"query": pattern, "maxResults": 50})
                for g in data.get("groups", []):
                    name = g.get("name", "")
                    if name and name not in jsm_groups:
                        jsm_groups.append(name)
            except Exception:
                pass

    # Filter out customer/stakeholder groups
    filtered = [g for g in jsm_groups
                if not any(p in g.lower() for p in EXCLUDE_GROUP_PATTERNS)]
    excluded = [g for g in jsm_groups if g not in filtered]
    if excluded:
        log(f"Excluded non-agent groups: {excluded}")
    log(f"Detected {len(filtered)} JSM agent group(s): {filtered}")
    return filtered


def get_group_members(group_name):
    members = []
    start_at = 0
    while True:
        try:
            data = jira_get("/rest/api/3/group/member",
                            params={"groupname": group_name, "startAt": start_at,
                                    "maxResults": 50, "includeInactiveUsers": False})
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                log(f"Group not found: {group_name}", "WARN")
                return []
            raise
        members.extend(data.get("values", []))
        if data.get("isLast", True):
            break
        start_at += 50
    return members


def get_all_jsm_agents(agent_groups):
    """Fetches and deduplicates agents across all groups, tracks group membership."""
    log(f"Fetching members across {len(agent_groups)} group(s)...")
    agents_by_id = {}
    for group in agent_groups:
        members = get_group_members(group)
        log(f"  {group}: {len(members)} member(s)")
        for m in members:
            aid = m["accountId"]
            if aid in agents_by_id:
                agents_by_id[aid]["_groups"].append(group)
            else:
                m["_groups"] = [group]
                agents_by_id[aid] = m
    agents = list(agents_by_id.values())
    log(f"Total unique agents: {len(agents)}")
    return agents


# =========================================================================
# STEP 2: Detect JSM projects
# =========================================================================
def detect_jsm_projects():
    if JSM_PROJECT_KEYS:
        log(f"Using configured projects: {JSM_PROJECT_KEYS}")
        return JSM_PROJECT_KEYS
    log("Auto-detecting JSM projects...")
    projects = []
    start = 0
    while True:
        try:
            data = jira_get("/rest/servicedeskapi/servicedesk",
                            params={"start": start, "limit": 50})
        except Exception as e:
            log(f"Could not detect projects: {e}", "WARN")
            break
        for sd in data.get("values", []):
            pk = sd.get("projectKey")
            if pk and pk not in projects:
                projects.append(pk)
        if data.get("isLastPage", True):
            break
        start += 50
    log(f"Detected {len(projects)} JSM project(s): {projects}")
    return projects


# =========================================================================
# STEP 3: Fetch ALL issues from JSM projects (issue-centric approach)
#         Uses POST /rest/api/3/search/jql with nextPageToken pagination
# =========================================================================
def fetch_all_jsm_issues(project_keys):
    """
    Fetches all issues from JSM projects updated within the lookback period.
    Returns a list of issue dicts with key, fields (assignee, creator, reporter).
    """
    pc = ",".join(project_keys) if project_keys else ""
    jql = f"updated >= '{CUTOFF_DATE_STR}'"
    if pc:
        jql += f" AND project in ({pc})"
    jql += " ORDER BY updated DESC"

    log(f"Fetching issues: {jql[:100]}...")
    all_issues = []
    next_page_token = None
    page = 0

    while True:
        page += 1
        payload = {
            "jql": jql,
            "maxResults": ISSUE_PAGE_SIZE,
            "fields": ["key", "assignee", "creator", "reporter", "status",
                        "updated", "created", "summary", "issuetype", "project"]
        }
        if next_page_token:
            payload["nextPageToken"] = next_page_token

        data = jira_post("/rest/api/3/search/jql", payload)
        issues = data.get("issues", [])
        all_issues.extend(issues)

        total = data.get("total", "?")
        log(f"  Page {page}: fetched {len(issues)} issues "
            f"(total so far: {len(all_issues)}, server total: {total})")

        # nextPageToken-based pagination (new API)
        next_page_token = data.get("nextPageToken")
        if not next_page_token or not issues:
            break

    log(f"Total issues fetched: {len(all_issues)}")
    return all_issues


# =========================================================================
# STEP 4: For each issue, extract activities from changelog, comments, worklogs
# =========================================================================

# Activity accumulator: accountId -> activity dict
# Each activity dict tracks:
#   transitions: int, assigned: int, comments_public: int, comments_internal: int,
#   created: int, worklogs: int, was_assignee: int, approvals: int
def new_activity():
    return {
        "transitions": 0, "assigned": 0, "comments_public": 0,
        "comments_internal": 0, "created": 0, "worklogs": 0,
        "was_assignee": 0, "approvals": 0, "issue_keys": set()
    }


def extract_field_activities(issues, activities):
    """
    Extracts assignee, creator, reporter from issue fields.
    These come directly from the search results — no extra API calls.
    """
    for issue in issues:
        fields = issue.get("fields", {})
        issue_key = issue.get("key", "")

        # Current assignee
        assignee = fields.get("assignee")
        if assignee and assignee.get("accountId"):
            aid = assignee["accountId"]
            activities[aid]["assigned"] += 1
            activities[aid]["issue_keys"].add(issue_key)

        # Creator (agent who created via Jira UI)
        creator = fields.get("creator")
        if creator and creator.get("accountId"):
            aid = creator["accountId"]
            activities[aid]["created"] += 1


def extract_changelog_activities(issues, activities):
    """
    For each issue, fetches the changelog and extracts:
    - Who performed status transitions (strongest agent signal)
    - Who was ever assigned (was_assignee)
    - Who performed approval actions

    Uses: GET /rest/api/3/issue/{key}/changelog with pagination
    """
    total = len(issues)
    for idx, issue in enumerate(issues):
        issue_key = issue.get("key", "")
        if (idx + 1) % 50 == 0 or idx == 0:
            log(f"  Changelog: processing issue {idx+1}/{total} ({issue_key})...")

        start_at = 0
        while True:
            try:
                data = jira_get(f"/rest/api/3/issue/{issue_key}/changelog",
                                params={"startAt": start_at, "maxResults": 100})
            except Exception:
                break

            for history in data.get("values", []):
                author = history.get("author", {})
                author_id = author.get("accountId")
                if not author_id:
                    continue

                # Check timestamp is within lookback
                created_str = history.get("created", "")
                try:
                    created_dt = dateparser.parse(created_str)
                    if created_dt < CUTOFF_DATE:
                        continue
                except Exception:
                    continue

                for item in history.get("items", []):
                    field = item.get("field", "").lower()

                    # Status transition — the strongest agent indicator
                    if field == "status":
                        activities[author_id]["transitions"] += 1
                        activities[author_id]["issue_keys"].add(issue_key)

                    # Track who was ever assigned
                    if field == "assignee":
                        to_id = item.get("to")
                        if to_id:
                            activities[to_id]["was_assignee"] += 1

                    # Approval field changes
                    if "approv" in field:
                        activities[author_id]["approvals"] += 1

            if data.get("isLast", True) or not data.get("values"):
                break
            start_at += 100


def extract_comment_activities(issues, activities):
    """
    For each issue, fetches comments and classifies them as public or internal
    by checking the sd.public.comment property.

    Uses: GET /rest/api/3/issue/{key}/comment?expand=properties
    """
    total = len(issues)
    for idx, issue in enumerate(issues):
        issue_key = issue.get("key", "")
        if (idx + 1) % 50 == 0 or idx == 0:
            log(f"  Comments: processing issue {idx+1}/{total} ({issue_key})...")

        try:
            data = jira_get(f"/rest/api/3/issue/{issue_key}/comment",
                            params={"maxResults": 100, "orderBy": "-created",
                                    "expand": "properties"})
        except Exception:
            continue

        for comment in data.get("comments", []):
            author = comment.get("author", {})
            author_id = author.get("accountId")
            if not author_id:
                continue

            # Check timestamp
            created_str = comment.get("created", "")
            try:
                created_dt = dateparser.parse(created_str)
                if created_dt < CUTOFF_DATE:
                    continue
            except Exception:
                continue

            # Classify as internal or public via sd.public.comment property
            is_internal = False
            for prop in comment.get("properties", []):
                if prop.get("key") == "sd.public.comment":
                    val = prop.get("value", {})
                    if isinstance(val, dict) and val.get("internal") is True:
                        is_internal = True
                    break

            if is_internal:
                activities[author_id]["comments_internal"] += 1
            else:
                activities[author_id]["comments_public"] += 1
            activities[author_id]["issue_keys"].add(issue_key)


def extract_worklog_activities(issues, activities):
    """
    For each issue, fetches worklogs and attributes time entries to agents.

    Uses: GET /rest/api/3/issue/{key}/worklog
    """
    total = len(issues)
    for idx, issue in enumerate(issues):
        issue_key = issue.get("key", "")
        if (idx + 1) % 100 == 0 or idx == 0:
            log(f"  Worklogs: processing issue {idx+1}/{total} ({issue_key})...")

        try:
            data = jira_get(f"/rest/api/3/issue/{issue_key}/worklog",
                            params={"maxResults": 100})
        except Exception:
            continue

        for wl in data.get("worklogs", []):
            author = wl.get("author", {})
            author_id = author.get("accountId")
            if not author_id:
                continue

            started_str = wl.get("started", "")
            try:
                started_dt = dateparser.parse(started_str)
                if started_dt < CUTOFF_DATE:
                    continue
            except Exception:
                continue

            activities[author_id]["worklogs"] += 1
            activities[author_id]["issue_keys"].add(issue_key)


# =========================================================================
# STEP 5: Get last-active-dates from Admin API
# =========================================================================
def get_last_active_dates_batch(agents):
    """Fetches last active date for each agent from Admin API."""
    log("Fetching last-active-dates from Admin API...")
    results = {}  # accountId -> datetime or None
    jsm_keys = {"jira-servicemanagement", "jira-service-desk",
                "jira-servicedesk", "jira-service-management"}

    for i, agent in enumerate(agents):
        aid = agent["accountId"]
        if (i + 1) % 10 == 0:
            log(f"  Last-active: {i+1}/{len(agents)}...")

        data = admin_get(
            f"/admin/v1/orgs/{ORG_ID}/directory/users/{aid}/last-active-dates")
        if not data:
            results[aid] = None
            continue

        jsm_last = None
        for product in data.get("product_access", []):
            key = product.get("key", "").lower()
            last_active = product.get("last_active")
            if last_active and key in jsm_keys:
                try:
                    dt = dateparser.parse(last_active)
                    if jsm_last is None or dt > jsm_last:
                        jsm_last = dt
                except Exception:
                    pass
        results[aid] = jsm_last

    return results


# =========================================================================
# STEP 6: Check audit log for admin actions
# =========================================================================
def get_audit_activity(agents):
    """Checks Jira audit log for config actions by each agent."""
    log("Checking audit log for admin actions...")
    results = {}  # accountId -> count
    cutoff_iso = CUTOFF_DATE.strftime("%Y-%m-%dT%H:%M:%S.000+0000")

    for agent in agents:
        aid = agent["accountId"]
        try:
            data = jira_get("/rest/api/3/auditing/record",
                            params={"from": cutoff_iso, "filter": aid, "limit": 10})
            results[aid] = len(data.get("records", []))
        except Exception:
            results[aid] = 0
    return results


# =========================================================================
# STEP 7: Score each agent and produce recommendations
# =========================================================================
def score_agents(agents, activities, last_active_dates, audit_counts):
    results = []

    for agent in agents:
        aid = agent["accountId"]
        act = activities.get(aid, new_activity())
        display_name = agent.get("displayName", "Unknown")
        email = agent.get("emailAddress", "N/A")
        groups = ", ".join(agent.get("_groups", ["unknown"]))

        score = 0
        justifications = []

        # Login (10 pts)
        jsm_last = last_active_dates.get(aid)
        if jsm_last:
            days_ago = (datetime.now(timezone.utc) - jsm_last).days
            jsm_last_str = jsm_last.strftime("%Y-%m-%d")
            if days_ago <= LOOKBACK_DAYS:
                score += 10
                justifications.append(f"JSM login {days_ago} day(s) ago [+10]")
            else:
                justifications.append(f"Last JSM login {days_ago} days ago (beyond window)")
        else:
            days_ago = "N/A"
            jsm_last_str = "Never / Unknown"
            justifications.append("No JSM login detected")

        # Transitions (20 pts)
        if act["transitions"] > 0:
            score += 20
            justifications.append(f"{act['transitions']} status transition(s) [+20]")
        else:
            justifications.append("No status transitions")

        # Assigned (15 pts)
        if act["assigned"] > 0:
            score += 15
            justifications.append(f"{act['assigned']} issue(s) currently assigned [+15]")
        else:
            justifications.append("No issues assigned")

        # Customer comments (15 pts)
        if act["comments_public"] > 0:
            score += 15
            justifications.append(f"{act['comments_public']} customer-facing comment(s) [+15]")
        else:
            justifications.append("No customer-facing comments")

        # Created (10 pts)
        if act["created"] > 0:
            score += 10
            justifications.append(f"{act['created']} issue(s) created [+10]")
        else:
            justifications.append("No issues created in JSM")

        # Worklogs (10 pts)
        if act["worklogs"] > 0:
            score += 10
            justifications.append(f"{act['worklogs']} worklog entrie(s) [+10]")
        else:
            justifications.append("No time logged")

        # Internal comments (5 pts)
        if act["comments_internal"] > 0:
            score += 5
            justifications.append(f"{act['comments_internal']} internal comment(s) [+5]")
        else:
            justifications.append("No internal comments")

        # Approvals (5 pts)
        if act["approvals"] > 0:
            score += 5
            justifications.append(f"{act['approvals']} approval action(s) [+5]")
        else:
            justifications.append("No approval actions")

        # Was assignee (5 pts)
        if act["was_assignee"] > 0:
            score += 5
            justifications.append(f"Assigned to {act['was_assignee']} issue(s) historically [+5]")
        else:
            justifications.append("No historical assignment")

        # Audit actions (5 pts)
        ac = audit_counts.get(aid, 0)
        if ac > 0:
            score += 5
            justifications.append(f"{ac} admin/config action(s) [+5]")
        else:
            justifications.append("No admin actions")

        # Recommendation
        if score >= 25:
            rec = "ACTIVE - License Justified"
        elif score >= 10:
            rec = "LOW ACTIVITY - Review Recommended"
        else:
            rec = "INACTIVE - License Potentially Unnecessary"

        results.append({
            "display_name": display_name,
            "email": email,
            "account_id": aid,
            "account_type": agent.get("accountType", "unknown"),
            "licensed_groups": groups,
            "jsm_last_active": jsm_last_str,
            "jsm_last_active_days_ago": days_ago,
            "transitions": act["transitions"],
            "assigned": act["assigned"],
            "comments_public": act["comments_public"],
            "comments_internal": act["comments_internal"],
            "created": act["created"],
            "worklogs": act["worklogs"],
            "approvals": act["approvals"],
            "was_assignee": act["was_assignee"],
            "audit_actions": ac,
            "issues_touched": len(act["issue_keys"]),
            "activity_score": score,
            "recommendation": rec,
            "justification": " | ".join(justifications)
        })

    results.sort(key=lambda r: (r["activity_score"], r["display_name"]))
    return results


# =========================================================================
# STEP 8: CSV and console output
# =========================================================================
def write_csv(results):
    fieldnames = [
        "display_name", "email", "account_id", "account_type", "licensed_groups",
        "jsm_last_active", "jsm_last_active_days_ago",
        "transitions", "assigned", "comments_public", "comments_internal",
        "created", "worklogs", "approvals", "was_assignee", "audit_actions",
        "issues_touched", "activity_score", "recommendation", "justification"
    ]
    with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in results:
            writer.writerow(r)
    log(f"CSV report written: {OUTPUT_CSV}")


def print_summary(results):
    try:
        from tabulate import tabulate
        has_tab = True
    except ImportError:
        has_tab = False

    active = sum(1 for r in results if r["recommendation"].startswith("ACTIVE"))
    low = sum(1 for r in results if r["recommendation"].startswith("LOW"))
    inactive = sum(1 for r in results if r["recommendation"].startswith("INACTIVE"))

    print("\n" + "=" * 95)
    print("  JSM AGENT LICENSE AUDIT SUMMARY")
    print("=" * 95)
    print(f"  Audit Date         : {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"  Lookback Period    : {LOOKBACK_DAYS} days (since {CUTOFF_DATE_STR})")
    print(f"  Total Agents       : {len(results)}")
    print(f"  Instance           : {JIRA_BASE_URL}")
    print("-" * 95)
    print(f"  [OK]  ACTIVE (Justified)              : {active}")
    print(f"  [!!]  LOW ACTIVITY (Review)            : {low}")
    print(f"  [XX]  INACTIVE (Potentially Unneeded)  : {inactive}")
    print(f"  [$$]  Potential Savings                 : {inactive + low} license(s) to review")
    print("=" * 95)

    if has_tab:
        table = []
        for r in results:
            si = "[OK]" if r["recommendation"].startswith("ACTIVE") else (
                "[!!]" if r["recommendation"].startswith("LOW") else "[XX]")
            table.append([
                f"{si} {r['display_name'][:22]}",
                r["account_type"][:4],
                str(r["jsm_last_active_days_ago"]),
                r["transitions"], r["assigned"], r["comments_public"],
                r["comments_internal"], r["created"], r["worklogs"],
                r["issues_touched"],
                f"{r['activity_score']}/100",
                r["recommendation"].split("-")[0].strip()
            ])
        headers = ["Agent", "Type", "Login\n(days)", "Trans.", "Asgn.",
                    "Pub.\nComm.", "Int.\nComm.", "Creat.", "Wklog",
                    "Issues\nTouched", "Score", "Status"]
        print(tabulate(table, headers=headers, tablefmt="grid"))

    print("\n" + "-" * 95)
    print("DETAILED JUSTIFICATION:")
    print("-" * 95)
    for r in results:
        si = "[OK]" if r["recommendation"].startswith("ACTIVE") else (
            "[!!]" if r["recommendation"].startswith("LOW") else "[XX]")
        print(f"\n  {si}  {r['display_name']}  <{r['email']}>  ({r['account_type']})")
        print(f"     Licensed via   : {r['licensed_groups']}")
        print(f"     Recommendation : {r['recommendation']}")
        print(f"     Score          : {r['activity_score']}/100")
        print(f"     Issues touched : {r['issues_touched']}")
        for j in r["justification"].split(" | "):
            prefix = "  [+]" if "[+" in j else "  [ ]"
            print(f"     {prefix} {j}")

    print(f"\n{'=' * 95}")
    print(f"Full CSV report: {OUTPUT_CSV}")
    print(f"{'=' * 95}\n")

# =========================================================================
# MAIN
# =========================================================================
def main():
    print("""
+==============================================================+
|   JSM Agent License Optimization Audit Tool                  |
+==============================================================+
    """)

    # Validate env vars
    missing = [v for v in ["JIRA_BASE_URL", "JIRA_EMAIL", "JIRA_API_TOKEN",
                           "ADMIN_API_KEY", "ORG_ID"] if not os.getenv(v)]
    if missing:
        print(f"ERROR: Missing env vars: {', '.join(missing)}")
        print("       Create a .env file. See .env.example.")
        sys.exit(1)

    # 1. Detect agent groups and fetch agents
    agent_groups = detect_jsm_agent_groups()
    if not agent_groups:
        log("No JSM agent groups found.", "ERROR")
        sys.exit(1)
    agents = get_all_jsm_agents(agent_groups)
    if not agents:
        log("No agents found.", "ERROR")
        sys.exit(1)

    # Build set of agent accountIds for filtering later
    agent_ids = {a["accountId"] for a in agents}
    log(f"Agent accountId set: {len(agent_ids)} IDs")

    # 2. Detect JSM projects
    project_keys = detect_jsm_projects()

    # 3. Fetch all issues from JSM projects
    issues = fetch_all_jsm_issues(project_keys)
    if not issues:
        log("No issues found in JSM projects. Check project keys.", "WARN")

    # 4. Build activity map from issue data
    activities = defaultdict(new_activity)

    log("=== Phase 1: Extracting field-level activities (assignee, creator) ===")
    extract_field_activities(issues, activities)

    log("=== Phase 2: Extracting changelog activities (transitions, assignments) ===")
    extract_changelog_activities(issues, activities)

    log("=== Phase 3: Extracting comment activities (public vs internal) ===")
    extract_comment_activities(issues, activities)

    log("=== Phase 4: Extracting worklog activities ===")
    extract_worklog_activities(issues, activities)

    # Log activity summary for agent IDs
    agent_activity_count = sum(1 for aid in agent_ids if aid in activities)
    log(f"Agents with any detected activity: {agent_activity_count}/{len(agent_ids)}")

    # 5. Get last-active-dates
    last_active_dates = get_last_active_dates_batch(agents)

    # 6. Get audit log actions
    audit_counts = get_audit_activity(agents)

    # 7. Score and produce results
    log("Scoring agents...")
    results = score_agents(agents, activities, last_active_dates, audit_counts)

    # 8. Output
    write_csv(results)
    print_summary(results)


if __name__ == "__main__":
    main()
