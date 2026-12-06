import io
import json
import os
import uuid
import threading
import tempfile
import traceback
import time
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import FastAPI, UploadFile, File, Form
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from dateutil.parser import parse as parse_date
import pypdf
from starlette.exceptions import HTTPException as StarletteHTTPException

from ai_helper import LLM, AIError, make_llm, split_work_into_days, generate_all_journals, entry_key, wait_message
from pdf_filler import fill_pdf_with_overlay
from pdf_editor import PDFEditError, apply_pdf_edits

# Set temp directory for Vercel
if 'VERCEL' in os.environ:
    tempfile.tempdir = '/tmp'

# Resolve bundled files from this file's folder, so the app works no matter
# which directory it is started from.
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATE_PDF = BASE_DIR / "ojt_template.pdf"

app = FastAPI(title="OJT Journal Maker")

# Configure for larger uploads (50MB limit)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Error handler for large uploads
@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request, exc):
    if exc.status_code == 413:
        return JSONResponse(
            status_code=413,
            content={"error": "File too large. Maximum upload size is 50MB. Please use a smaller PDF or compress it."}
        )
    return JSONResponse(status_code=exc.status_code, content={"error": str(exc.detail)})

# In-memory task storage
tasks: dict = {}
task_files: dict = {}  # task_id -> temp file path
task_timestamps: dict = {}  # task_id -> creation time (for cleanup)

TASK_TTL_SECONDS = 3600  # Clean up tasks older than 1 hour


def cleanup_old_tasks():
    """Remove tasks and temp files older than TASK_TTL_SECONDS."""
    now = time.time()
    stale = [tid for tid, ts in list(task_timestamps.items()) if now - ts > TASK_TTL_SECONDS]
    for tid in stale:
        path = task_files.pop(tid, None)
        if path and os.path.exists(path):
            try:
                os.unlink(path)
            except OSError:
                pass
        tasks.pop(tid, None)
        task_timestamps.pop(tid, None)


def get_working_days(start: datetime, end: datetime, skip: list) -> list:
    """Return list of date strings (YYYY-MM-DD) between start and end, excluding only explicitly skipped dates."""
    skip_set = set()
    for s in skip:
        s = s.strip()
        if s:
            try:
                skip_set.add(parse_date(s).date())
            except Exception:
                pass

    days = []
    current = start.date()
    end_date = end.date()
    while current <= end_date:
        if current not in skip_set:
            days.append(current.strftime("%Y-%m-%d"))
        current += timedelta(days=1)
    return days

def generate_pdf_background(task_id: str, llm: LLM):
    """Background thread: generate all journal entries and fill PDF."""
    task = tasks.get(task_id)
    if not task:
        return

    try:
        task["status"] = "generating"
        task["progress"] = 0
        daily_work = task["daily_work"]
        pdf_bytes = task["pdf_bytes"]
        ojt_timing = task["ojt_timing"]
        department = task["department"]
        designation = task["designation"]
        user_details = task.get("user_details", {})
        journal_start_page = task.get("journal_start_page", 8)
        journal_end_page = task.get("journal_end_page")
        total = len(daily_work)

        # STEP 1: Write the entries (Gemini, OpenRouter or Groq, in batches). A failure stops the task with
        # a readable reason rather than filling the journal with placeholder text.
        task["message"] = "Writing journal entries..."
        print(f"[Task {task_id}] Writing {total} entries...")

        def on_progress(done, _total):
            task["current_page"] = done
            task["progress"] = int(done / total * 90)
            task["message"] = f"Written {done} of {total} days..."

        def on_retry(seconds, kind):
            task["message"] = wait_message(llm, seconds, kind)

        all_entries = generate_all_journals(llm, daily_work, on_progress=on_progress, on_retry=on_retry,
                                            saved=task["entries"])
        print(f"[Task {task_id}] All entries written")

        # STEP 2: Build pages_data locally (NO API CALLS HERE)
        pages_data = []

        for i, day_item in enumerate(daily_work):
            entry = all_entries[i]

            pages_data.append({
                "date": day_item["date"],
                "ojt_timing": ojt_timing,
                "department": department,
                "designation": designation,
                "my_space": entry.get("my_space", ""),
                "tasks_carried_out": entry.get("tasks_carried_out", ""),
                "key_learnings": entry.get("key_learnings", ""),
                "tools_used": entry.get("tools_used", ""),
                "special_achievements": entry.get("special_achievements", ""),
            })

        task["message"] = "Filling PDF template..."
        print(f"[Task {task_id}] {task['message']}")
        filled_pdf = fill_pdf_with_overlay(
            pdf_bytes, pages_data, user_details,
            journal_start_page=journal_start_page,
            journal_end_page=journal_end_page
        )
        print(f"[Task {task_id}] PDF filled successfully")

        # Write to a temp file
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".pdf")
        tmp.write(filled_pdf)
        tmp.flush()
        tmp.close()

        task_files[task_id] = tmp.name
        task["status"] = "done"
        task["progress"] = 100
        task["message"] = "PDF generated successfully!"
        print(f"[Task {task_id}] COMPLETE - File saved to {tmp.name}")

    except Exception as e:
        message = str(e)
        kept = sum(entry_key(d) in task["entries"] for d in task["daily_work"])
        if isinstance(e, AIError) and kept:
            message += f" {kept} of {len(task['daily_work'])} days are kept; trying again writes only the rest."
        task["message"] = message
        task["status"] = "error"
        print(f"[Task {task_id}] FAILED: {e}")
        print(traceback.format_exc())
    finally:
        task["running"] = False


class DayItem(BaseModel):
    day: int
    date: str
    work: str


class GenerateRequest(BaseModel):
    task_id: str
    api_key: str
    daily_work: list[DayItem]
    provider: str = "gemini"
    model: str = ""


@app.post("/upload")
async def upload(
    pdf_file: UploadFile = File(...),
    start_date: str = Form(...),
    end_date: str = Form(...),
    skip_dates: str = Form(""),
    ojt_timing: str = Form(...),
    department: str = Form(...),
    designation: str = Form(...),
    name: str = Form(default=""),
    registration_number: str = Form(default=""),
    program_name: str = Form(default=""),
    semester: str = Form(default=""),
    location: str = Form(default=""),
    industry_partner_name: str = Form(default=""),
    phone_no: str = Form(default=""),
    email_id: str = Form(default=""),
    journal_page_type: str = Form(default="all"),
    journal_custom_range: str = Form(default=""),
    work_description: str = Form(...),
    api_key: str = Form(...),
    provider: str = Form(default="gemini"),
    model: str = Form(default=""),
):
    # Opportunistically clean up old tasks on each upload
    cleanup_old_tasks()

    try:
        llm = make_llm(provider, api_key, model)

        # Parse dates
        start_dt = parse_date(start_date)
        end_dt = parse_date(end_date)
        if end_dt < start_dt:
            return JSONResponse(status_code=400, content={"error": "end_date must be after start_date"})

        skip_list = [s.strip() for s in skip_dates.split(",") if s.strip()] if skip_dates else []
        working_days = get_working_days(start_dt, end_dt, skip_list)

        if not working_days:
            return JSONResponse(status_code=400, content={"error": "No working days found in the given range."})

        num_days = len(working_days)

        # Read PDF
        pdf_bytes = await pdf_file.read()

        # Get page count using pypdf
        try:
            reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
            page_count = len(reader.pages)
        except Exception as e:
            return JSONResponse(status_code=400, content={"error": "Invalid PDF file: " + str(e)})

        # Validate N <= PDF page count
        if num_days > page_count:
            return JSONResponse(
                status_code=400,
                content={
                    "error": (
                        f"The selected date range produces {num_days} working days, "
                        f"but the uploaded PDF has only {page_count} page(s). "
                        "Please upload a PDF with more pages or shorten the date range."
                    )
                },
            )

        # Parse journal pages
        journal_start_page = 8
        journal_end_page = None
        if journal_page_type == "custom" and journal_custom_range:
            parts = journal_custom_range.split("-")
            try:
                journal_start_page = int(parts[0].strip())
                if len(parts) > 1 and parts[1].strip():
                    journal_end_page = int(parts[1].strip())
            except ValueError:
                pass

        # Split work into days via the chosen AI provider
        daily_work = await run_in_threadpool(split_work_into_days, llm, work_description, working_days, num_days)

        task_id = str(uuid.uuid4())
        tasks[task_id] = {
            "status": "pending",
            "pdf_bytes": pdf_bytes,
            "working_days": working_days,
            "daily_work": daily_work,
            "entries": {},  # finished entries, kept across retries
            "running": False,
            "ojt_timing": ojt_timing,
            "department": department,
            "designation": designation,
            "user_details": {
                "name": name,
                "registration_number": registration_number,
                "start_date": start_date,
                "program_name": program_name,
                "semester": semester,
                "location": location,
                "industry_partner_name": industry_partner_name,
                "phone_no": phone_no,
                "email_id": email_id,
            },
            "journal_start_page": journal_start_page,
            "journal_end_page": journal_end_page,
            "progress": 0,
            "total_pages": num_days,
            "current_page": 0,
            "message": "Ready to generate.",
        }
        task_timestamps[task_id] = time.time()

        return {
            "task_id": task_id,
            "working_days": working_days,
            "total_days": num_days,
            "pdf_pages": page_count,
            "daily_work": daily_work,
        }

    except AIError as e:
        return JSONResponse(status_code=502, content={"error": str(e)})
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})
    except Exception:
        return JSONResponse(status_code=500, content={"error": traceback.format_exc()})


@app.post("/generate")
async def generate(req: GenerateRequest):
    task = tasks.get(req.task_id)
    if not task:
        return JSONResponse(status_code=404, content={"error": "Task not found"})
    try:
        llm = make_llm(req.provider, req.api_key, req.model)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"error": str(e)})

    if task["running"]:
        return JSONResponse(status_code=409, content={"error": "This journal is already being generated. Please wait for it to finish."})

    # Update daily_work with user edits
    task["running"] = True
    task["daily_work"] = [d.model_dump() for d in req.daily_work]
    task["status"] = "pending"
    task["progress"] = 0
    task["current_page"] = 0
    task["message"] = "Starting generation…"

    thread = threading.Thread(
        target=generate_pdf_background,
        args=(req.task_id, llm),
        daemon=True,
    )
    thread.start()

    return {"task_id": req.task_id, "status": "generating"}


@app.get("/status/{task_id}")
async def get_status(task_id: str):
    task = tasks.get(task_id)
    if not task:
        return JSONResponse(status_code=404, content={"error": "Task not found"})
    return {
        "task_id": task_id,
        "status": task["status"],
        "progress": task["progress"],
        "current_page": task["current_page"],
        "total_pages": task["total_pages"],
        "message": task.get("message", ""),
    }


@app.get("/download/{task_id}")
async def download(task_id: str):
    task = tasks.get(task_id)
    if not task:
        return JSONResponse(status_code=404, content={"error": "Task not found"})
    if task["status"] != "done":
        return JSONResponse(status_code=400, content={"error": "PDF not ready yet"})

    file_path = task_files.get(task_id)
    if not file_path or not os.path.exists(file_path):
        return JSONResponse(status_code=404, content={"error": "File not found"})

    return FileResponse(
        path=file_path,
        media_type="application/pdf",
        filename=f"ojt_journal_{task_id[:8]}.pdf",
    )


@app.get("/")
async def root():
    return FileResponse(STATIC_DIR / "home.html")


@app.get("/ojt")
async def ojt_page():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/editor")
async def editor_page():
    return FileResponse(STATIC_DIR / "editor.html")


@app.post("/pdf/edit")
async def edit_pdf(
    pdf_file: UploadFile = File(...),
    operations: str = Form(...),
    asset_keys: str = Form(default="[]"),
    assets: list[UploadFile] = File(default=[]),
):
    try:
        ops = json.loads(operations)
        if not isinstance(ops, list):
            return JSONResponse(status_code=400, content={"error": "operations must be a JSON array."})
        keys = json.loads(asset_keys)
        if not isinstance(keys, list):
            return JSONResponse(status_code=400, content={"error": "asset_keys must be a JSON array."})
    except json.JSONDecodeError as exc:
        return JSONResponse(status_code=400, content={"error": f"Invalid JSON payload: {exc}"})

    pdf_bytes = await pdf_file.read()
    asset_map: dict[str, bytes] = {}
    for i, upload_item in enumerate(assets):
        key = str(keys[i]) if i < len(keys) else (upload_item.filename or f"asset_{i}")
        asset_map[key] = await upload_item.read()

    try:
        edited_bytes = await run_in_threadpool(apply_pdf_edits, pdf_bytes, ops, asset_map)
    except PDFEditError as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})
    except Exception:
        return JSONResponse(status_code=500, content={"error": traceback.format_exc()})

    base_name = Path(pdf_file.filename or "document.pdf").stem
    return Response(
        content=edited_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{base_name}_edited.pdf"'},
    )


@app.get("/download-template")
async def download_template():
    """Download the template PDF if it exists."""
    if TEMPLATE_PDF.exists():
        return FileResponse(
            path=TEMPLATE_PDF,
            media_type="application/pdf",
            filename="ojt_template.pdf",
        )
    else:
        return JSONResponse(
            status_code=404,
            content={"error": "Template PDF not available. Please upload ojt_template.pdf to the deployment or use your own PDF template."}
        )


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
