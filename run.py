import os
import re
import requests
from datetime import datetime, timezone
from dotenv import load_dotenv

load_dotenv()

APP_ID = os.getenv("APP_ID")
APP_SECRET = os.getenv("APP_SECRET")
SPREADSHEET_TOKEN = os.getenv("SPREADSHEET_TOKEN")
SHEET_ID = os.getenv("SHEET_ID")
TARGET_WIKI_TOKEN = os.getenv("TARGET_WIKI_TOKEN", "").strip()
TARGET_SHEET_ID = os.getenv("TARGET_SHEET_ID", "").strip()

BASE_URL = "https://open.feishu.cn/open-apis"
TARGET_SHEET_NAME = "Task Dimension"
COLUMNS_WANTED = ["query", "user", "submit_time", "status", "stage"]
COLUMNS_OPTIONAL = {"stage"}
TARGET_HEADERS = [
    "Task Name",
    "Query",
    "User",
    "Submit Time (UTC+0)",
    "Status",
    "Stage",
]


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

def get_tenant_access_token():
    resp = requests.post(
        f"{BASE_URL}/auth/v3/tenant_access_token/internal",
        json={"app_id": APP_ID, "app_secret": APP_SECRET},
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Failed to get token: {data}")
    return data["tenant_access_token"]


# ---------------------------------------------------------------------------
# Wiki resolution
# ---------------------------------------------------------------------------

def resolve_wiki_token(wiki_token, headers):
    """Resolve a wiki token to a spreadsheet token (obj_token)."""
    resp = requests.get(
        f"{BASE_URL}/wiki/v2/spaces/get_node?token={wiki_token}",
        headers=headers,
        timeout=15,
    )
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Cannot resolve wiki token {wiki_token}: {data.get('msg')}")
    node = data.get("data", {}).get("node", {})
    obj_token = node.get("obj_token")
    obj_type = node.get("obj_type", "")
    if not obj_token:
        raise RuntimeError(f"No obj_token in wiki node for {wiki_token}")
    return obj_token, obj_type


def extract_token_from_url(url):
    """
    Extract (token, type, sheet_param) from a Lark/Feishu URL.
    Handles:
      - .../sheets/TOKEN?sheet=SHEET_ID
      - .../wiki/TOKEN?sheet=SHEET_ID
    """
    sheet_param = None
    qs_match = re.search(r"[?&]sheet=([^&]+)", url)
    if qs_match:
        sheet_param = qs_match.group(1)
    token_match = re.search(r"/(sheets|wiki)/([A-Za-z0-9]+)", url)
    if not token_match:
        return None, None, None
    url_type = token_match.group(1)   # "sheets" or "wiki"
    token = token_match.group(2)
    return token, url_type, sheet_param


# ---------------------------------------------------------------------------
# Sheet metadata helpers
# ---------------------------------------------------------------------------

def get_spreadsheet_sheets(spreadsheet_token, headers):
    """Return list of {sheetId, title} for a spreadsheet."""
    resp = requests.get(
        f"{BASE_URL}/sheets/v2/spreadsheets/{spreadsheet_token}/metainfo",
        headers=headers,
        timeout=15,
    )
    data = resp.json()
    if data.get("code") != 0:
        return None, data.get("msg", "unknown error")
    sheets = data.get("data", {}).get("sheets", [])
    return sheets, None


def find_sheet_id_by_name(spreadsheet_token, name, headers):
    """Return sheetId of the sheet whose title contains `name`, or error string."""
    sheets, err = get_spreadsheet_sheets(spreadsheet_token, headers)
    if sheets is None:
        return None, err
    for s in sheets:
        if name.lower() in s.get("title", "").lower():
            return s.get("sheetId"), None
    titles = [s.get("title", "") for s in sheets]
    return None, f"Sheet containing '{name}' not found. Available: {titles}"


# ---------------------------------------------------------------------------
# Read data from a sheet
# ---------------------------------------------------------------------------

COL_LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def canonical_name(value):
    """Normalize header-like text for robust matching across naming styles."""
    return re.sub(r"[^a-z0-9]", "", extract_cell_text(value).lower())


SOURCE_HEADER_ALIASES = {
    "query": ["query"],
    "user": ["user", "owner", "assignee", "operator"],
    "submit_time": [
        "submittime",
        "submitdate",
        "submitdatetime",
        "submittedat",
        "timestamp",
    ],
    "status": ["status", "result", "state"],
    "stage": ["stage", "phase", "step"],
}

def col_index_to_letter(idx):
    """Convert 0-based column index to spreadsheet letter(s): 0->A, 25->Z, 26->AA."""
    result = ""
    idx += 1
    while idx > 0:
        idx, rem = divmod(idx - 1, 26)
        result = COL_LETTERS[rem] + result
    return result


def read_range(spreadsheet_token, sheet_id, range_str, auth_headers):
    """Read a specific range and return values list."""
    url = (
        f"{BASE_URL}/sheets/v2/spreadsheets/{spreadsheet_token}"
        f"/values/{sheet_id}!{range_str}"
    )
    resp = requests.get(url, headers=auth_headers, timeout=30)
    data = resp.json()
    if data.get("code") != 0:
        return None, data.get("msg", "unknown error")
    values = data.get("data", {}).get("valueRange", {}).get("values", [])
    return values, None


def read_sheet_rows_targeted(spreadsheet_token, sheet_id, auth_headers):
    """
    Read ONLY the 4 needed columns (query, user, submit_time, status) to stay
    well under the 10 MB API limit.

    Strategy:
      1. Read row 1 (up to column AZ) to find exact column letter for each needed column.
      2. For each needed column, fetch that single column in batches of 1000 rows.
      3. Zip the columns together into rows.
    """
    # Step 1: read header row
    header_values, err = read_range(spreadsheet_token, sheet_id, "A1:AZ1", auth_headers)
    if err:
        return None, None, err, None
    if not header_values:
        return [], [], None, {}

    header_row = header_values[0]
    headers_norm = [canonical_name(h) for h in header_row]

    # Step 2: find column indices
    col_map = {}  # col_name -> 0-based index
    for col_name in COLUMNS_WANTED:
        aliases = SOURCE_HEADER_ALIASES.get(col_name, [col_name])
        aliases = [canonical_name(a) for a in aliases]

        # Exact alias match first.
        found_idx = None
        for alias in aliases:
            if alias in headers_norm:
                found_idx = headers_norm.index(alias)
                break

        # Then substring match for lightly customized labels.
        if found_idx is None:
            for i, h in enumerate(headers_norm):
                if any(alias in h for alias in aliases):
                    found_idx = i
                    break

        if found_idx is not None:
            col_map[col_name] = found_idx

    missing = [c for c in COLUMNS_WANTED if c not in col_map]
    hard_missing = [c for c in missing if c not in COLUMNS_OPTIONAL]
    if hard_missing:
        return None, None, f"Missing columns: {hard_missing}. Found headers: {headers_norm}", None

    col_letters = {name: col_index_to_letter(idx) for name, idx in col_map.items()}
    print(f"    Column mapping: { {n: col_letters[n] for n in COLUMNS_WANTED} }")

    # Step 3: get actual row count from sheet metadata
    sheets, err = get_spreadsheet_sheets(spreadsheet_token, auth_headers)
    last_data_row = None
    if sheets:
        for s in sheets:
            if s.get("sheetId") == sheet_id:
                last_data_row = s.get("rowCount")
                break
    if not last_data_row:
        last_data_row = 5000  # fallback

    print(f"    Sheet row count: {last_data_row}")

    # Step 4: fetch each needed column in one call (row 2 to last_data_row)
    col_data = {name: [] for name in COLUMNS_WANTED}

    for col_name in COLUMNS_WANTED:
        if col_name not in col_letters:
            print(f"    Column '{col_name}' not found in sheet, will be empty.")
            continue
        letter = col_letters[col_name]
        range_str = f"{letter}2:{letter}{last_data_row}"
        print(f"    Reading column '{col_name}' ({letter}, rows 2-{last_data_row})...", end="", flush=True)
        values, err = read_range(spreadsheet_token, sheet_id, range_str, auth_headers)
        if err:
            return None, None, f"Error reading column {col_name}: {err}", None
        col_data[col_name] = [v[0] if v else None for v in (values or [])]
        print(f" {len(col_data[col_name])} rows")

    # Step 4: zip columns into rows aligned by row index
    num_rows = max(len(col_data[c]) for c in COLUMNS_WANTED)
    all_data_rows = []
    for i in range(num_rows):
        row = []
        for col_name in COLUMNS_WANTED:
            vals = col_data[col_name]
            row.append(vals[i] if i < len(vals) else None)
        all_data_rows.append(row)

    # Remap col_map indices to 0-3 (position in COLUMNS_WANTED order)
    remapped_col_map = {name: idx for idx, name in enumerate(COLUMNS_WANTED)}

    return header_row, all_data_rows, None, remapped_col_map


def extract_cell_text(cell):
    """Get plain text from a cell value (handles rich text lists and primitives)."""
    if cell is None:
        return ""
    if isinstance(cell, list):
        parts = []
        for seg in cell:
            if isinstance(seg, dict):
                parts.append(str(seg.get("text", "")))
            else:
                parts.append(str(seg))
        return "".join(parts).strip()
    return str(cell).strip()


def convert_submit_time(raw):
    """
    Convert submit_time to UTC+0 string.
    Numeric values are treated as milliseconds since epoch.
    """
    if raw is None or raw == "":
        return ""
    if isinstance(raw, (int, float)):
        try:
            dt = datetime.fromtimestamp(raw / 1000, tz=timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, OverflowError, ValueError):
            return str(int(raw))
    s = str(raw).strip()
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S+00:00",
        "%Y/%m/%d %H:%M:%S",
        "%m/%d/%Y %H:%M:%S",
    ):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return s  # return as-is if unparseable


def read_task_data_record(spreadsheet_token, sheet_id, task_name, auth_headers):
    """
    Read the 'Task Data Record' sheet and return rows as dicts keyed by
    logical field name, not positional index.
    """
    result = read_sheet_rows_targeted(spreadsheet_token, sheet_id, auth_headers)
    header_row, data_rows, err, col_map = result
    if err:
        return None, err
    if not header_row or not data_rows:
        return [], None

    rows_out = []
    for row in data_rows:
        def get_col(col_name, _row=row):
            idx = col_map[col_name]
            return _row[idx] if idx < len(_row) else None

        query = extract_cell_text(get_col("query"))
        user = extract_cell_text(get_col("user"))
        submit_time_raw = get_col("submit_time")
        if isinstance(submit_time_raw, list):
            submit_time_raw = extract_cell_text(submit_time_raw)
        submit_time = convert_submit_time(submit_time_raw)
        status = extract_cell_text(get_col("status"))
        stage = extract_cell_text(get_col("stage")) if "stage" in col_map else ""

        if not any([query, user, submit_time, status, stage]):
            continue
        if user == "eval_bot@bytedance.com":
            continue

        rows_out.append(
            {
                "task_name": task_name,
                "query": query,
                "user": user,
                "submit_time": submit_time,
                "status": status,
                "stage": stage,
            }
        )

    return rows_out, None


# ---------------------------------------------------------------------------
# Source links
# ---------------------------------------------------------------------------

def get_appeal_doc_links(token):
    headers = {"Authorization": f"Bearer {token}"}

    # Find the "Investigating Extended Hours" column letter from the header row
    header_url = (
        f"{BASE_URL}/sheets/v2/spreadsheets"
        f"/{SPREADSHEET_TOKEN}/values/{SHEET_ID}!A1:AZ1"
    )
    header_resp = requests.get(header_url, headers=headers, timeout=15)
    header_resp.raise_for_status()
    header_data = header_resp.json()
    header_rows = header_data.get("data", {}).get("valueRange", {}).get("values", [])

    investigate_col_letter = None
    if header_rows:
        for idx, cell in enumerate(header_rows[0]):
            cell_text = extract_cell_text(cell)
            if "investigating extended hours" in cell_text.lower():
                investigate_col_letter = col_index_to_letter(idx)
                print(f"  Found 'Investigating Extended Hours' column: {investigate_col_letter}")
                break

    # Read the "Investigating Extended Hours" column values (rows 1-500)
    investigate_values = []
    if investigate_col_letter:
        inv_url = (
            f"{BASE_URL}/sheets/v2/spreadsheets"
            f"/{SPREADSHEET_TOKEN}/values/{SHEET_ID}"
            f"!{investigate_col_letter}1:{investigate_col_letter}500"
        )
        inv_resp = requests.get(inv_url, headers=headers, timeout=15)
        inv_data = inv_resp.json()
        if inv_data.get("code") == 0:
            inv_rows = inv_data.get("data", {}).get("valueRange", {}).get("values", [])
            investigate_values = [extract_cell_text(r[0]) if r else "" for r in inv_rows]

    url = (
        f"{BASE_URL}/sheets/v2/spreadsheets"
        f"/{SPREADSHEET_TOKEN}/values/{SHEET_ID}!R1:R500"
    )
    resp = requests.get(url, headers=headers, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 0:
        raise RuntimeError(f"Failed to read source sheet: {data}")

    links = []
    rows = data.get("data", {}).get("valueRange", {}).get("values", [])
    for row_idx, row in enumerate(rows):
        if not row:
            continue

        # Skip rows where "Investigating Extended Hours" is "Done Investigate"
        if investigate_col_letter and row_idx < len(investigate_values):
            if investigate_values[row_idx].strip() == "Done Investigate":
                continue

        cell = row[0]
        if not isinstance(cell, list):
            continue
        for segment in cell:
            if isinstance(segment, dict) and segment.get("type") == "mention":
                link = segment.get("link")
                text = segment.get("text", "").strip()
                if link:
                    links.append({"text": text, "link": link, "row_num": row_idx + 1})
    return links, investigate_col_letter


# ---------------------------------------------------------------------------
# Write to target
# ---------------------------------------------------------------------------

def mark_done_investigate(col_letter, row_num, auth_headers):
    """Write 'Done Investigate' to the given cell in the source spreadsheet."""
    if not col_letter:
        return
    cell_range = f"{SHEET_ID}!{col_letter}{row_num}:{col_letter}{row_num}"
    url = f"{BASE_URL}/sheets/v2/spreadsheets/{SPREADSHEET_TOKEN}/values"
    body = {"valueRange": {"range": cell_range, "values": [["Done Investigate"]]}}
    resp = requests.put(
        url,
        headers={**auth_headers, "Content-Type": "application/json"},
        json=body,
        timeout=15,
    )
    data = resp.json()
    if data.get("code") != 0:
        print(f"  WARNING: Failed to mark 'Done Investigate': {data.get('msg')}")


def canonical_header_key(header_name):
    """Normalize a header string to alphanumeric lowercase for matching."""
    return re.sub(r"[^a-z0-9]", "", str(header_name).lower())


def map_header_to_field(header_name):
    """Map target header text to internal row dict field names."""
    key = canonical_header_key(header_name)
    header_map = {
        "taskname": "task_name",
        "query": "query",
        "user": "user",
        "submittimeutc0": "submit_time",
        "submittimeutc": "submit_time",
        "submittime": "submit_time",
        "submitdate": "submit_time",
        "submitdatetime": "submit_time",
        "submitdateandtime": "submit_time",
        "status": "status",
        "stage": "stage",
    }
    if key in header_map:
        return header_map[key]

    # Heuristic fallback for customized header labels in target sheets.
    if "task" in key and "name" in key:
        return "task_name"
    if key == "task":
        return "task_name"
    if "query" in key:
        return "query"
    if "user" in key:
        return "user"
    if "status" in key:
        return "status"
    if "stage" in key:
        return "stage"
    if "submit" in key and ("time" in key or "date" in key):
        return "submit_time"

    return None


def select_headers_for_upload(raw_headers):
    """Choose a stable header list for upload alignment."""
    headers = [extract_cell_text(h) for h in raw_headers]
    while headers and not headers[-1].strip():
        headers.pop()
    if not headers:
        return TARGET_HEADERS[:]

    recognized = sum(1 for h in headers if map_header_to_field(h))
    # If the existing row is sparse or custom in a way we cannot map safely,
    # fall back to the default upload schema.
    if recognized < 3:
        return TARGET_HEADERS[:]
    return headers


def append_rows_to_sheet(spreadsheet_token, sheet_id, rows, auth_headers, target_headers):
    """Append rows using a stable 6-column schema to avoid header-shape failures."""
    if not rows:
        return None

    values = []
    for row in rows:
        values.append(
            [
                row.get("task_name", ""),
                row.get("query", ""),
                row.get("user", ""),
                row.get("submit_time", ""),
                row.get("status", ""),
                row.get("stage", ""),
            ]
        )

    url = f"{BASE_URL}/sheets/v2/spreadsheets/{spreadsheet_token}/values_append"
    body = {
        "valueRange": {
            "range": f"{sheet_id}!B1:G5000",
            "values": values,
        }
    }
    resp = requests.post(
        url,
        headers={**auth_headers, "Content-Type": "application/json"},
        json=body,
        timeout=30,
    )
    data = resp.json()
    if data.get("code") != 0:
        return data.get("msg", "unknown error")
    return None


def ensure_header_row(spreadsheet_token, sheet_id, auth_headers):
    """Ensure header row exists and return target header names in sheet order."""
    url = (
        f"{BASE_URL}/sheets/v2/spreadsheets/{spreadsheet_token}"
        f"/values/{sheet_id}!B1:AZ1"
    )
    resp = requests.get(url, headers=auth_headers, timeout=15)
    data = resp.json()
    existing = data.get("data", {}).get("valueRange", {}).get("values", [])
    if existing and any(existing[0]):
        return select_headers_for_upload(existing[0])

    header = [TARGET_HEADERS]
    write_url = f"{BASE_URL}/sheets/v2/spreadsheets/{spreadsheet_token}/values"
    body = {"valueRange": {"range": f"{sheet_id}!B1:G1", "values": header}}
    requests.put(
        write_url,
        headers={**auth_headers, "Content-Type": "application/json"},
        json=body,
        timeout=15,
    )
    return TARGET_HEADERS


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    print("Getting tenant access token...")
    token = get_tenant_access_token()
    auth_headers = {"Authorization": f"Bearer {token}"}
    print("Token acquired.\n")

    # Resolve target spreadsheet token from wiki
    print(f"Resolving target wiki token: {TARGET_WIKI_TOKEN}")
    try:
        target_spreadsheet_token, _ = resolve_wiki_token(TARGET_WIKI_TOKEN, auth_headers)
        print(f"Target spreadsheet token: {target_spreadsheet_token}")
    except RuntimeError as e:
        print(f"ERROR: {e}")
        print(
            "\nCannot proceed without access to the target sheet.\n"
            "Please share the target wiki/sheet with the app and try again."
        )
        return

    # Determine target sheet ID
    if TARGET_SHEET_ID:
        target_sheet_id = TARGET_SHEET_ID
        print(f"Using target sheet ID from .env: {target_sheet_id}")
    else:
        sheets, err = get_spreadsheet_sheets(target_spreadsheet_token, auth_headers)
        if err or not sheets:
            print(f"ERROR: Cannot get target sheet list: {err}")
            return
        target_sheet_id = sheets[0]["sheetId"]
        print(f"Using first sheet of target: '{sheets[0].get('title')}' ({target_sheet_id})")

    # Ensure header row exists in target
    target_headers = ensure_header_row(
        target_spreadsheet_token, target_sheet_id, auth_headers
    )

    # Read source links
    print("\nReading 'Extracted/Appeal Doc' column from source spreadsheet...")
    links, investigate_col_letter = get_appeal_doc_links(token)
    print(f"Found {len(links)} link(s).\n")
    print("=" * 70)

    total_rows_written = 0

    for i, entry in enumerate(links, 1):
        task_name = entry["text"]
        url = entry["link"]
        print(f"[{i}/{len(links)}] {task_name}")
        print(f"  URL: {url}")

        src_token, url_type, sheet_param = extract_token_from_url(url)
        if not src_token:
            print("  SKIPPED: Cannot parse token from URL\n")
            continue

        # Resolve wiki URL to spreadsheet token
        spreadsheet_token = src_token
        if url_type == "wiki":
            try:
                spreadsheet_token, _ = resolve_wiki_token(src_token, auth_headers)
                print(f"  Resolved wiki -> spreadsheet token: {spreadsheet_token}")
            except RuntimeError as e:
                print(f"  SKIPPED: {e}\n")
                continue

        # Find "Task Data Record" sheet
        task_sheet_id, err = find_sheet_id_by_name(
            spreadsheet_token, TARGET_SHEET_NAME, auth_headers
        )
        if err:
            print(f"  SKIPPED: {err}\n")
            continue
        print(f"  Found '{TARGET_SHEET_NAME}' sheet: {task_sheet_id}")

        # Read data
        rows, err = read_task_data_record(
            spreadsheet_token, task_sheet_id, task_name, auth_headers
        )
        if err:
            print(f"  SKIPPED: {err}\n")
            continue

        if not rows:
            print("  No data rows found.\n")
            continue

        print(f"  Read {len(rows)} data row(s). Writing to target...")

        err = append_rows_to_sheet(
            target_spreadsheet_token,
            target_sheet_id,
            rows,
            auth_headers,
            target_headers,
        )
        if err:
            print(f"  ERROR writing to target: {err}\n")
        else:
            total_rows_written += len(rows)
            print(f"  Written {len(rows)} row(s) OK.")
            mark_done_investigate(investigate_col_letter, entry["row_num"], auth_headers)
            print(f"  Marked 'Done Investigate' in source sheet.\n")

    print("=" * 70)
    print(f"Done. Total rows written to target: {total_rows_written}")


if __name__ == "__main__":
    main()
