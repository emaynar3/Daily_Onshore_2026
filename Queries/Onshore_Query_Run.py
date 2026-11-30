import os
import sys
import json
import time
import threading
from datetime import datetime

import pyodbc
import pandas as pd

# -----------------------------
# CONN CONFIG
# -----------------------------
CONN_STR = (
    "DRIVER={ODBC Driver 18 for SQL Server};"
    "SERVER=athena.optum.com,1433;"
    "DATABASE=Athena;"
    "Trusted_Connection=yes;"
    "Encrypt=yes;"
    "TrustServerCertificate=yes;"
    "Connection Timeout=30;"
)

# -----------------------------
# PATHS
# -----------------------------
QUERY_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = r"C:\Users\emaynar3\OneDrive - UHG\Koppula, Ashwini's files - Daily_Onshore_2026\Data_Source"
HISTORY_FILE = os.path.join(QUERY_DIR, "query_runtime_history.json")

os.makedirs(OUTPUT_DIR, exist_ok=True)

# -----------------------------
# FILE CONFIG
# -----------------------------
QUERY_FILES = [
    ("Daily_Onshore_Query.sql", "Daily_Onshore_2026.csv"),
    ("Open_Inventory_MRM.sql", "Open_Inventory_MRM.csv"),
    ("Daily_CoderQA_Onshore_Query.sql", "Daily_Onshore_CoderQA_2026.csv"),
    ("Open_Inventory_CoderQA.sql", "CoderQA_Inventory.csv"),
    ("Daily_QA_Onshore_Query.sql", "Daily_Onshore_Gamma_2026.csv"),
    ("Open_Inventory_Gamma.sql", "Open_Inventory_Gamma.csv"),
    ("QA_Performance_Onshore_Query.sql","QA_Performance_Onshore_Query.csv"),
]

# -----------------------------
# HISTORY HELPERS
# -----------------------------
def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_history(history):
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2)


def format_seconds(seconds):
    if seconds is None:
        return "N/A"

    seconds = max(0, int(seconds))
    mins, secs = divmod(seconds, 60)
    hrs, mins = divmod(mins, 60)

    if hrs > 0:
        return f"{hrs}h {mins}m {secs}s"
    if mins > 0:
        return f"{mins}m {secs}s"
    return f"{secs}s"


def get_average_runtime(history, sql_file):
    runtimes = history.get(sql_file, {}).get("runtimes", [])
    if not runtimes:
        return None
    return sum(runtimes) / len(runtimes)


def update_runtime_history(history, sql_file, runtime_seconds, row_count):
    entry = history.setdefault(sql_file, {"runtimes": [], "last_run": None, "last_row_count": None})
    entry["runtimes"].append(runtime_seconds)

    # keep only recent history to avoid drift from very old runs
    entry["runtimes"] = entry["runtimes"][-10:]
    entry["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    entry["last_row_count"] = row_count


def estimate_total_remaining_seconds(history, pending_query_files):
    total = 0
    has_any_estimate = False
    for sql_file in pending_query_files:
        avg = get_average_runtime(history, sql_file)
        if avg is not None:
            total += avg
            has_any_estimate = True
    return total if has_any_estimate else None

# -----------------------------
# SPINNER
# -----------------------------
class QuerySpinner:
    def __init__(self, sql_file, est_seconds=None):
        self.sql_file = sql_file
        self.est_seconds = est_seconds
        self.stop_event = threading.Event()
        self.thread = None
        self.start_time = None
        self.frames = "|/-\\"
        self.frame_index = 0

    def start(self):
        self.start_time = time.time()
        self.thread = threading.Thread(target=self._spin, daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join()
        sys.stdout.write("\r" + " " * 120 + "\r")
        sys.stdout.flush()

    def _spin(self):
        while not self.stop_event.is_set():
            elapsed = time.time() - self.start_time
            frame = self.frames[self.frame_index % len(self.frames)]
            self.frame_index += 1

            if self.est_seconds is not None:
                remaining = max(0, int(self.est_seconds - elapsed))
                msg = (
                    f"\r   {frame} Running {self.sql_file} | "
                    f"elapsed: {format_seconds(elapsed)} | "
                    f"est. remaining: {format_seconds(remaining)}"
                )
            else:
                msg = (
                    f"\r   {frame} Running {self.sql_file} | "
                    f"elapsed: {format_seconds(elapsed)} | "
                    f"est. remaining: learning..."
                )

            sys.stdout.write(msg)
            sys.stdout.flush()
            time.sleep(0.2)

# -----------------------------
# QUERY EXECUTION
# -----------------------------
def run_query_to_csv(cursor, sql_file_path, output_path, chunksize=10000):
    with open(sql_file_path, "r", encoding="utf-8") as f:
        query = f.read()

    start = time.time()
    cursor.execute(query)

    if cursor.description is None:
        raise ValueError("Query returned no result set.")

    columns = [col[0] for col in cursor.description]
    total_rows = 0
    first_chunk = True

    while True:
        rows = cursor.fetchmany(chunksize)
        if not rows:
            break

        df_chunk = pd.DataFrame.from_records(rows, columns=columns)
        df_chunk.to_csv(output_path, mode="w" if first_chunk else "a", header=first_chunk, index=False)
        first_chunk = False

        total_rows += len(df_chunk)
        sys.stdout.write(f"\r   → Fetched {total_rows:,} rows...")
        sys.stdout.flush()

    if first_chunk:
        # Query returned 0 rows. Still write headers so downstream steps don't break.
        pd.DataFrame(columns=columns).to_csv(output_path, index=False)

    sys.stdout.write("\n")
    sys.stdout.flush()

    runtime = time.time() - start
    return total_rows, runtime

# -----------------------------
# MAIN
# -----------------------------
def main():
    print("🔐 Connecting to Athena (Kerberos required)...")

    history = load_history()
    total_queries = len(QUERY_FILES)

    try:
        conn = pyodbc.connect(CONN_STR)
    except Exception as e:
        print("❌ Connection failed.")
        print("Likely causes: expired Kerberos ticket, ODBC env issue, or network/auth problem.")
        raise e

    cursor = conn.cursor()
    job_start = time.time()

    try:
        for i, (sql_file, output_file) in enumerate(QUERY_FILES, start=1):
            sql_path = os.path.join(QUERY_DIR, sql_file)
            output_path = os.path.join(OUTPUT_DIR, output_file)

            completed_pct = int(((i - 1) / total_queries) * 100)
            avg_runtime = get_average_runtime(history, sql_file)
            pending_files = [qf for qf, _ in QUERY_FILES[i-1:]]
            total_remaining_est = estimate_total_remaining_seconds(history, pending_files)

            print("\n" + "=" * 90)
            print(f"▶ [{i}/{total_queries}] {completed_pct}% complete - Running: {sql_file}")
            print(f"   Output: {output_file}")
            print(f"   Historical runtime for this query: {format_seconds(avg_runtime)}")
            print(f"   Estimated remaining for all pending queries: {format_seconds(total_remaining_est)}")

            if not os.path.exists(sql_path):
                print(f"❌ SQL file not found: {sql_path}")
                continue

            spinner = QuerySpinner(sql_file=sql_file, est_seconds=avg_runtime)

            try:
                spinner.start()
                row_count, runtime = run_query_to_csv(cursor, sql_path, output_path, chunksize=10000)
                spinner.stop()

                update_runtime_history(history, sql_file, runtime, row_count)
                save_history(history)

                done_pct = int((i / total_queries) * 100)
                print(f"✅ [{i}/{total_queries}] {done_pct}% complete - Saved: {output_file}")
                print(f"   Rows written: {row_count:,}")
                print(f"   Runtime: {format_seconds(runtime)}")

                new_avg = get_average_runtime(history, sql_file)
                print(f"   Updated average runtime: {format_seconds(new_avg)}")

            except Exception as e:
                spinner.stop()
                print(f"❌ FAILED: {sql_file}")
                print(f"   Error: {str(e)}")
                print("   Continuing to next query...")
                continue

    finally:
        try:
            cursor.close()
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass

    total_runtime = time.time() - job_start
    print("\n" + "=" * 90)
    print("✅ All queries processed.")
    print(f"Total job runtime: {format_seconds(total_runtime)}")
    print(f"Runtime history file: {HISTORY_FILE}")


if __name__ == "__main__":
    main()
