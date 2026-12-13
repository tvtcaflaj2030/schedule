import io
import re
import os
import time
import json
import shutil
import sqlite3
import base64
import requests
from datetime import datetime, timedelta, timezone
import fitz  # PyMuPDF
import pandas as pd
from flask import Flask, render_template, request, send_file, jsonify, redirect, url_for, session

app = Flask(__name__)

# --- 1. إعدادات الأمان ومتغيرات البيئة ---
app.secret_key = os.environ.get("SECRET_KEY", "secret_admin_key_turki_aflaj")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", ".").strip()

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8)
)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SCHEDULES_PDF = os.path.join(BASE_DIR, "schedules.pdf")
TRAINERS_SCHEDULES_PDF = os.path.join(BASE_DIR, "trainers_schedules.pdf")
DB_PATH = os.path.join(BASE_DIR, "attendance_archive.db")

GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "").strip()
GITHUB_REPO = os.environ.get("GITHUB_REPO", "tvtcaflaj2030/schedule").strip()
STORAGE_BRANCH = "storage"

# توقيت المملكة العربية السعودية (UTC+3)
KSA_TZ = timezone(timedelta(hours=3))

ROLE_LABELS = {
    "general_admin": "مسؤول عام",
    "manager": "مسؤول عام",
    "vp": "وكيل شؤون المتدربين",
    "counselor": "مرشد طلابي",
    "head_of_dept": "رئيس قسم",
    "trainer": "مدرب"
}

FULL_ACCESS_ROLES = ("general_admin", "manager", "vp", "counselor")

def get_role_label(role, dept=""):
    base = ROLE_LABELS.get(role, "مدرب")
    if role == "head_of_dept" and dept:
        return f"رئيس قسم ({dept})"
    return base

def get_ksa_now_formatted():
    now_ksa = datetime.now(KSA_TZ)
    period = "مساءً" if now_ksa.hour >= 12 else "صباحاً"
    hour_12 = now_ksa.hour % 12 or 12
    return f"{now_ksa.strftime('%Y/%m/%d')} الساعة {hour_12:02d}:{now_ksa.minute:02d} {period}"

# --- 2. نظام المزامنة الموثوق مع GitHub (مع إعادة المحاولة التلقائية لمنع التضارب) ---
def _github_headers():
    return {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"
    }

def ensure_storage_branch():
    if not GITHUB_TOKEN:
        return False, "متغير GITHUB_TOKEN غير موجود في إعدادات Render Environment"
    try:
        branch_url = f"https://api.github.com/repos/{GITHUB_REPO}/git/ref/heads/{STORAGE_BRANCH}"
        res = requests.get(branch_url, headers=_github_headers(), timeout=15)
        if res.status_code == 200:
            return True, "فرع storage موجود وجاهز"
        if res.status_code == 401:
            return False, "الرمز GITHUB_TOKEN غير صالح أو منتهي الصلاحية (401 Unauthorized)"

        repo_url = f"https://api.github.com/repos/{GITHUB_REPO}"
        repo_res = requests.get(repo_url, headers=_github_headers(), timeout=15)
        if repo_res.status_code != 200:
            return False, f"تعذر الوصول للمستودع ({GITHUB_REPO}): كود {repo_res.status_code}"

        default_branch = repo_res.json().get("default_branch", "main")
        main_url = f"https://api.github.com/repos/{GITHUB_REPO}/git/ref/heads/{default_branch}"
        main_res = requests.get(main_url, headers=_github_headers(), timeout=15)
        if main_res.status_code != 200:
            return False, f"تعذر قراءة الفرع الرئيسي {default_branch}: كود {main_res.status_code}"

        main_sha = main_res.json()["object"]["sha"]
        create_url = f"https://api.github.com/repos/{GITHUB_REPO}/git/refs"
        create_res = requests.post(
            create_url,
            headers=_github_headers(),
            json={"ref": f"refs/heads/{STORAGE_BRANCH}", "sha": main_sha},
            timeout=15
        )
        if create_res.status_code in (200, 201):
            return True, "تم إنشاء فرع storage الجديد بنجاح"
        return False, f"فشل إنشاء فرع storage: {create_res.text}"
    except Exception as e:
        return False, f"خطأ اتصال بـ GitHub: {str(e)}"

def sync_file_to_github(local_path, repo_filename, commit_msg="Auto-backup file"):
    if not GITHUB_TOKEN:
        return False, "متغير GITHUB_TOKEN غير مضاف في Render"
    if not os.path.exists(local_path):
        return False, "الملف المحلي غير موجود"

    ok_branch, branch_msg = ensure_storage_branch()
    if not ok_branch:
        return False, branch_msg

    try:
        with open(local_path, "rb") as f:
            raw_bytes = f.read()
        content_encoded = base64.b64encode(raw_bytes).decode("utf-8")
        url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{repo_filename}"

        # محاولة الرفع حتى 3 مرات لتفادي خطأ 409 Conflict عند تتابع الطلبات
        last_error = ""
        for attempt in range(3):
            get_res = requests.get(url, headers=_github_headers(), params={"ref": STORAGE_BRANCH}, timeout=20)
            sha = get_res.json().get("sha") if get_res.status_code == 200 else None

            data = {
                "message": commit_msg,
                "content": content_encoded,
                "branch": STORAGE_BRANCH
            }
            if sha:
                data["sha"] = sha

            put_res = requests.put(url, headers=_github_headers(), json=data, timeout=90)
            if put_res.status_code in (200, 201):
                return True, "تم الحفظ في GitHub فرع storage بنجاح"
            
            last_error = f"كود {put_res.status_code}: {put_res.json().get('message', '')}"
            if put_res.status_code in (409, 500, 502, 503, 504):
                time.sleep(1.0)
                continue
            break

        return False, f"رفض GitHub حفظ الملف ({last_error})"
    except Exception as e:
        return False, f"استثناء أثناء الرفع إلى GitHub: {str(e)}"

def delete_file_from_github(repo_filename):
    if not GITHUB_TOKEN:
        return
    try:
        url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{repo_filename}"
        get_res = requests.get(url, headers=_github_headers(), params={"ref": STORAGE_BRANCH}, timeout=15)
        if get_res.status_code == 200:
            sha = get_res.json().get("sha")
            requests.delete(
                url,
                headers=_github_headers(),
                json={"message": f"Delete {repo_filename}", "sha": sha, "branch": STORAGE_BRANCH},
                timeout=20
            )
    except Exception as e:
        print(f"GitHub Delete Error ({repo_filename}):", e)

def backup_db_to_github():
    return sync_file_to_github(DB_PATH, "attendance_archive.db", "Auto-backup database")

def restore_file_from_github(local_path, repo_filename, only_storage=False):
    if not GITHUB_TOKEN:
        return False
    branches = [STORAGE_BRANCH] if only_storage else [STORAGE_BRANCH, "main"]
    for branch in branches:
        try:
            url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{repo_filename}"
            res = requests.get(url, headers=_github_headers(), params={"ref": branch}, timeout=25)
            if res.status_code == 200:
                file_data = res.json()
                if file_data.get("content"):
                    content_bytes = base64.b64decode(file_data["content"])
                    with open(local_path, "wb") as f:
                        f.write(content_bytes)
                    return True
                elif file_data.get("download_url"):
                    dl_res = requests.get(file_data["download_url"], headers=_github_headers(), timeout=60)
                    if dl_res.status_code == 200:
                        with open(local_path, "wb") as f:
                            f.write(dl_res.content)
                        return True
        except Exception as e:
            print(f"GitHub Restore Error ({repo_filename} on {branch}):", e)
    return False

def restore_all_from_github():
    if not GITHUB_TOKEN:
        return
    restore_file_from_github(DB_PATH, "attendance_archive.db", only_storage=True)
    restore_file_from_github(TRAINERS_SCHEDULES_PDF, "trainers_schedules.pdf", only_storage=True)
    restore_file_from_github(SCHEDULES_PDF, "schedules.pdf", only_storage=True)
    for base_name in ["absence_data", "so09_data"]:
        for ext in ['.xlsx', '.xls', '.csv']:
            target_path = os.path.join(BASE_DIR, f"{base_name}{ext}")
            if restore_file_from_github(target_path, f"{base_name}{ext}", only_storage=True):
                break

# --- 3. نظام الحماية من تخمين كلمات المرور ---
_LOGIN_ATTEMPTS = {}
MAX_ATTEMPTS = 5
LOCKOUT_SECONDS = 600

def is_rate_limited(ip):
    now = time.time()
    record = _LOGIN_ATTEMPTS.get(ip)
    if not record:
        return False
    attempts, last_time = record
    if now - last_time > LOCKOUT_SECONDS:
        _LOGIN_ATTEMPTS.pop(ip, None)
        return False
    return attempts >= MAX_ATTEMPTS

def record_failed_attempt(ip):
    now = time.time()
    attempts, last_time = _LOGIN_ATTEMPTS.get(ip, (0, now))
    if now - last_time > LOCKOUT_SECONDS:
        attempts = 0
    _LOGIN_ATTEMPTS[ip] = (attempts + 1, now)

def clear_failed_attempts(ip):
    _LOGIN_ATTEMPTS.pop(ip, None)

# --- 4. التخزين المؤقت الذكي مع الاسترجاع التلقائي ---
_DATAFRAME_CACHE = {
    "absence": {"mtime": None, "path": None, "df": None},
    "so09": {"mtime": None, "path": None, "df": None}
}

_PDF_INDEX_CACHE = {
    SCHEDULES_PDF: {"mtime": None, "pages_norm": []},
    TRAINERS_SCHEDULES_PDF: {"mtime": None, "pages_raw": [], "pages_no_zeros": []}
}

def invalidate_caches():
    for key in _DATAFRAME_CACHE:
        _DATAFRAME_CACHE[key] = {"mtime": None, "path": None, "df": None}
    for pdf_path in _PDF_INDEX_CACHE:
        _PDF_INDEX_CACHE[pdf_path]["mtime"] = None

def normalize_digits(text):
    if not text:
        return ""
    arabic_digits = "٠١٢٣٤٥٦٧٨٩"
    english_digits = "0123456789"
    return str(text).translate(str.maketrans(arabic_digits, english_digits)).strip()

def clean_employee_id(text):
    digits = normalize_digits(text)
    return digits.lstrip('0')

def extract_row_course_status(row):
    for col in ['حالة المقرر', 'حالة المتدرب', 'الحالة']:
        if col in row and pd.notna(row[col]):
            val = str(row[col]).strip()
            if val and val.lower() != 'nan':
                return val
    return ""

def is_reenrolled_course_text(status_str):
    if not status_str:
        return False
    reenroll_keywords = ["معاد قيده", "تعديل الحرمان", "اعادة قيد", "إعادة قيد"]
    return any(k in status_str for k in reenroll_keywords)

def is_folded_or_deprived_text(status_str):
    if not status_str:
        return False
    # استبعاد حالة المقرر المعاد قيده لتعديل الحرمان حتى لا يُعامل كطي قيد أو حرمان
    if is_reenrolled_course_text(status_str):
        return False
    keywords = ["مطوي", "طي قيد", "قيده", "محروم", "حرمان", "منقطع", "انقطاع", "إنقطاع", "مفصول"]
    return any(k in status_str for k in keywords)

def calculate_remaining_hours(row, rate, hours):
    """حساب الساعات المتبقية قبل بلوغ سقف الحرمان (20%)"""
    if rate >= 20.0:
        return 0
    total_hours = 0.0
    for col in ['إجمالي ساعات المقرر', 'ساعات المقرر', 'مجموع الساعات', 'الساعات الكلية', 'ساعات الاتصال']:
        if col in row and pd.notna(row[col]):
            try:
                val = float(row[col])
                if val > 0:
                    total_hours = val
                    break
            except (ValueError, TypeError):
                pass

    # استنتاج إجمالي ساعات المقرر من ساعات الغياب ونسبة الغياب إذا لم يتوفر عمود صريح
    if total_hours <= 0 and rate > 0 and hours > 0:
        total_hours = round((hours * 100.0) / rate)

    if total_hours > 0:
        max_allowed = total_hours * 0.20
        rem = max_allowed - hours
        if rem <= 0:
            return 0
        rem_rounded = round(rem, 1)
        return int(rem_rounded) if rem_rounded.is_integer() else rem_rounded
    return None

# --- 5. إدارة قاعدة البيانات والترقية التلقائية للأعمدة ---
def get_db_connection():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS approved_reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                approval_date TEXT NOT NULL,
                training_week TEXT NOT NULL,
                training_term TEXT NOT NULL,
                department TEXT NOT NULL,
                trainers_count INTEGER DEFAULT 0,
                trainers_attendance_rate REAL DEFAULT 0,
                trainees_count INTEGER DEFAULT 0,
                trainees_present_count INTEGER DEFAULT 0,
                trainees_attendance_rate REAL DEFAULT 0,
                sections_total INTEGER DEFAULT 0,
                sections_executed INTEGER DEFAULT 0,
                notes TEXT,
                full_data_json TEXT NOT NULL
            )
        ''')
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS trainers_roles (
                employee_id TEXT PRIMARY KEY,
                trainer_name TEXT NOT NULL,
                department TEXT DEFAULT '',
                role TEXT DEFAULT 'trainer'
            )
        ''')
        # فحص وإضافة عمود department تلقائياً إذا كانت قاعدة البيانات قديمة
        cursor.execute("PRAGMA table_info(trainers_roles)")
        cols = [col[1] for col in cursor.fetchall()]
        if "department" not in cols:
            cursor.execute("ALTER TABLE trainers_roles ADD COLUMN department TEXT DEFAULT ''")

        cursor.execute('''
            CREATE TABLE IF NOT EXISTS system_meta (
                meta_key TEXT PRIMARY KEY,
                meta_value TEXT NOT NULL
            )
        ''')
        conn.commit()

def set_meta_value(key, value):
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("INSERT OR REPLACE INTO system_meta (meta_key, meta_value) VALUES (?, ?)", (key, value))
        conn.commit()

def get_meta_value(key, default=""):
    try:
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT meta_value FROM system_meta WHERE meta_key = ?", (key,))
            row = cursor.fetchone()
            if row and row["meta_value"]:
                return row["meta_value"]
    except Exception:
        pass
    return default

def get_absence_last_update_text():
    return get_meta_value("absence_last_update", "")

restore_all_from_github()
init_db()

SERVICES_LIST = [
    {"title": "الخدمات الذاتية للمتدربين (رايات)", "url": "https://tvtc.gov.sa/ar/Departments/tvtcdepartments/Rayat/pages/E-Services.aspx", "icon": "fa-user-gear"},
    {"title": "شرح اضافة الايبان", "url": "https://youtu.be/rTF7pRETF2A?si=4x6fBDz-oXKRSxKp", "icon": "fa-money-bill-transfer"},
    {"title": "عرض جدول المتدرب", "url": "/schedule", "icon": "fa-table-cells"},
    {"title": "طلب شهادة تعريف", "url": "https://mttvtcedu-my.sharepoint.com/:b:/g/personal/turki_a4_tvtc_gov_sa/IQA2Gb2Q9NNZTq_Hx5qOJWYkAUlCJmtt6aUFNpaymdYv9Mc?e=QomvaC", "icon": "fa-file-lines"},
    {"title": "التدرب عن بعد (تقني)", "url": "https://tvtclms.edu.sa/?ref=saudiwins.com", "icon": "fa-laptop-code"},
    {"title": "البريد الإلكتروني", "url": "https://outlook.office.com", "icon": "fa-envelope"}
]

TRAINER_SERVICES = [
    {"title": "نظام رايات للمدربين", "url": "https://tvtc.gov.sa/ar/Departments/tvtcdepartments/Rayat/pages/E-Services.aspx", "icon": "fa-chalkboard-user"},
    {"title": "منصة التدرب الإلكتروني (تقني)", "url": "https://tvtclms.edu.sa/?ref=saudiwins.com", "icon": "fa-laptop-code"},
    {"title": "البريد الإلكتروني", "url": "https://outlook.office.com", "icon": "fa-envelope"},
    {"title": "بوابة للموظفين", "url": "https://serv.tvtc.gov.sa/", "icon": "fa-id-card"}
]

def _load_cached_dataframe(cache_key, base_filename):
    possible_exts = ['.xlsx', '.xls', '.csv']
    
    # استرجاع تلقائي من فرع storage إذا لم يكن الملف موجوداً محلياً
    file_exists_locally = any(os.path.exists(os.path.join(BASE_DIR, f"{base_filename}{ext}")) for ext in possible_exts)
    if not file_exists_locally and GITHUB_TOKEN:
        for ext in possible_exts:
            target_path = os.path.join(BASE_DIR, f"{base_filename}{ext}")
            if restore_file_from_github(target_path, f"{base_filename}{ext}", only_storage=True):
                break

    for ext in possible_exts:
        filepath = os.path.join(BASE_DIR, f"{base_filename}{ext}")
        if os.path.exists(filepath):
            try:
                mtime = os.path.getmtime(filepath)
                cache_entry = _DATAFRAME_CACHE[cache_key]
                if cache_entry["path"] == filepath and cache_entry["mtime"] == mtime and cache_entry["df"] is not None:
                    return cache_entry["df"].copy()

                if filepath.endswith(('.xlsx', '.xls')):
                    df = pd.read_excel(filepath)
                else:
                    try:
                        df = pd.read_csv(filepath, encoding='utf-8-sig')
                    except UnicodeDecodeError:
                        df = pd.read_csv(filepath, encoding='windows-1256')

                # تنظيف أسماء الأعمدة من أي مسافات أو رموز BOM خفية
                df.columns = [str(c).replace('\ufeff', '').strip() for c in df.columns]

                if cache_key == "absence" and 'رقم المتدرب' in df.columns:
                    df['رقم_نظيف'] = df['رقم المتدرب'].astype(str).apply(lambda x: normalize_digits(x).split('.')[0].strip())
                if cache_key == "so09" and 'رقم الحاسب' in df.columns:
                    df['emp_clean'] = df['رقم الحاسب'].astype(str).apply(clean_employee_id)

                _DATAFRAME_CACHE[cache_key] = {"mtime": mtime, "path": filepath, "df": df}
                return df.copy()
            except Exception as e:
                print(f"Error loading {filepath}:", e)
                continue
    return None

def load_absence_dataframe():
    return _load_cached_dataframe("absence", "absence_data")

def load_so09_dataframe():
    return _load_cached_dataframe("so09", "so09_data")

def get_trainer_sections(emp_id):
    df_sec = load_so09_dataframe()
    if df_sec is None or df_sec.empty:
        return []
    clean_target = clean_employee_id(emp_id)
    if 'emp_clean' not in df_sec.columns:
        df_sec['emp_clean'] = df_sec['رقم الحاسب'].astype(str).apply(clean_employee_id)
    matched = df_sec[df_sec['emp_clean'] == clean_target]
    if matched.empty:
        return []
    sections = []
    for s in matched['رمز المقرر'].dropna():
        s_str = str(s).split('.')[0].strip()
        if s_str:
            sections.append(s_str)
    return list(set(sections))

def _ensure_student_pdf_index(pdf_path):
    if not os.path.exists(pdf_path):
        return []
    mtime = os.path.getmtime(pdf_path)
    cache = _PDF_INDEX_CACHE.setdefault(pdf_path, {"mtime": None, "pages_norm": []})
    if cache["mtime"] == mtime and cache["pages_norm"]:
        return cache["pages_norm"]
    pages_norm = []
    with fitz.open(pdf_path) as doc:
        for page_num in range(len(doc)):
            pages_norm.append(normalize_digits(doc[page_num].get_text()))
    cache["mtime"] = mtime
    cache["pages_norm"] = pages_norm
    return pages_norm

def find_student_pages(pdf_path, trainee_id):
    clean_id = normalize_digits(trainee_id).strip()
    if len(clean_id) < 9 or not clean_id.isdigit():
        return []
    id_pattern = re.compile(rf'(?<!\d){re.escape(clean_id)}(?!\d)|(?<!\d){re.escape(clean_id[::-1])}(?!\d)')
    try:
        pages_norm = _ensure_student_pdf_index(pdf_path)
        return [idx for idx, text in enumerate(pages_norm) if id_pattern.search(text)]
    except Exception:
        return []

def find_trainer_pages(pdf_path, search_term):
    if not search_term or not os.path.exists(pdf_path):
        return []
    term_clean = clean_employee_id(search_term)
    try:
        mtime = os.path.getmtime(pdf_path)
        cache = _PDF_INDEX_CACHE.setdefault(pdf_path, {"mtime": None, "pages_raw": [], "pages_no_zeros": []})
        if cache["mtime"] != mtime or not cache.get("pages_raw"):
            pages_raw, pages_no_zeros = [], []
            with fitz.open(pdf_path) as doc:
                for page_num in range(len(doc)):
                    raw_t = doc[page_num].get_text()
                    norm_t = normalize_digits(raw_t)
                    no_zeros_t = re.sub(r'\b0+(\d+)\b', r'\1', norm_t)
                    pages_raw.append(raw_t)
                    pages_no_zeros.append(no_zeros_t)
            cache["mtime"] = mtime
            cache["pages_raw"] = pages_raw
            cache["pages_no_zeros"] = pages_no_zeros

        matched_pages = []
        for idx in range(len(cache["pages_raw"])):
            if (term_clean and term_clean in cache["pages_no_zeros"][idx]) or (search_term in cache["pages_raw"][idx]):
                matched_pages.append(idx)
        return matched_pages
    except Exception:
        return []

# --- الواجهات العامة للمتدربين ---
@app.route("/")
def home():
    return render_template("home.html")

@app.route("/schedule")
def schedule_page():
    return render_template("schedule.html")

@app.route("/attendance")
def attendance_page():
    last_update = get_absence_last_update_text()
    return render_template("attendance.html", absence_last_update=last_update)

@app.route("/services")
def services():
    return render_template("services.html", services=SERVICES_LIST)

@app.route("/search_absence", methods=["POST"])
def search_absence():
    trainee_id = normalize_digits(request.form.get("trainee_id", "").strip())
    if len(trainee_id) < 9 or not trainee_id.isdigit():
        return jsonify({"success": False, "message": "يرجى إدخال الرقم التدريبي بشكل صحيح (9 أرقام)."})

    df = load_absence_dataframe()
    if df is None or df.empty:
        return jsonify({"success": False, "message": "لم يتم رفع أو تحديث بيانات الغياب من قبل الإدارة بعد."})

    if 'رقم_نظيف' not in df.columns:
        df['رقم_نظيف'] = df['رقم المتدرب'].astype(str).apply(lambda x: normalize_digits(x).split('.')[0].strip())
    matched = df[df['رقم_نظيف'] == trainee_id]

    if matched.empty:
        return jsonify({"success": False, "message": "لم يتم العثور على سجلات غياب مطابقة لهذا الرقم التدريبي."})

    trainee_name = matched.iloc[0]['اسم المتدرب']
    department = matched.iloc[0]['اسم القسم'] if 'اسم القسم' in matched.columns else ''
    program = matched.iloc[0]['اسم البرنامج'] if 'اسم البرنامج' in matched.columns else ''

    courses = []
    max_rate = 0.0

    for _, row in matched.iterrows():
        course_name = row['اسم المقرر']
        section_no = str(row['أرقام شعب المقرر']).split('.')[0] if 'أرقام شعب المقرر' in row else ''
        raw_rate = row.get('إجمالي نسبة الغياب بعذر وبدون عذر', 0)
        raw_hours = row.get('إجمالي ساعات الغياب بعذر وبدون عذر', 0)
        course_status_raw = extract_row_course_status(row)

        try:
            rate = float(raw_rate)
        except (ValueError, TypeError):
            rate = 0.0

        try:
            hours = float(raw_hours)
        except (ValueError, TypeError):
            hours = 0.0

        is_folded = is_folded_or_deprived_text(course_status_raw)
        is_reenrolled = is_reenrolled_course_text(course_status_raw)
        rem_hours = 0 if is_folded else calculate_remaining_hours(row, rate, hours)

        if is_folded:
            if "مطوي" in course_status_raw or "قيده" in course_status_raw or "انقطاع" in course_status_raw or "إنقطاع" in course_status_raw:
                status_text = f"تم طي قيد المتدرب من المعهد ({course_status_raw})"
            else:
                status_text = f"محروم نظاماً ({course_status_raw})"
            status_color = "danger"
            if max_rate < 20.0:
                max_rate = 20.0
        elif rate >= 20.0:
            status_text = "محروم نظاماً"
            status_color = "danger"
        elif rate >= 15.0:
            status_text = "إنذار ثانٍ (خطر حرمان)"
            status_color = "warning-high"
        elif rate >= 10.0:
            status_text = "إنذار أول"
            status_color = "warning-low"
        else:
            status_text = "مقرر معاد قيده" if is_reenrolled else "مستمر (وضع آمن)"
            status_color = "safe"

        if rate > max_rate:
            max_rate = rate

        courses.append({
            "course_name": course_name,
            "section_no": str(section_no),
            "absence_rate": round(rate, 2),
            "absence_hours": round(hours, 1),
            "remaining_hours": rem_hours,
            "status_text": status_text,
            "status_color": status_color,
            "course_status": course_status_raw
        })

    return jsonify({
        "success": True,
        "trainee_name": trainee_name,
        "trainee_id": trainee_id,
        "department": department,
        "program": program,
        "max_rate": round(max_rate, 2),
        "courses": courses,
        "last_update": get_absence_last_update_text()
    })

@app.route("/search_schedule", methods=["POST"])
def search_schedule():
    trainee_id = normalize_digits(request.form.get("trainee_id", "").strip())
    if len(trainee_id) < 9 or not trainee_id.isdigit():
        return jsonify({"success": False, "message": "يرجى إدخال الرقم التدريبي بشكل صحيح."})
    pages = find_student_pages(SCHEDULES_PDF, trainee_id)
    if not pages:
        return jsonify({"success": False, "message": "لم يتم العثور على جدول مطابق لهذا الرقم."})
    pages_str = ",".join(map(str, pages))
    return jsonify({
        "success": True,
        "pages": pages_str,
        "pdf_url": f"/get_schedule_pdf?pages={pages_str}&trainee_id={trainee_id}"
    })

@app.route("/get_schedule_pdf")
def get_schedule_pdf():
    pages_param = request.args.get("pages", "")
    trainee_id = normalize_digits(request.args.get("trainee_id", "")).strip()
    if not pages_param or not os.path.exists(SCHEDULES_PDF):
        return """
        <div style='font-family:sans-serif; text-align:center; padding:50px; direction:rtl;'>
            <h2 style='color:#b91c1c;'>ملف جداول المتدربين غير متوفر حالياً</h2>
            <p style='color:#64748b;'>يرجى التأكد من رفع ملف الجداول من قبل الإدارة أو إعادة المحاولة.</p>
            <a href='/schedule' style='display:inline-block; margin-top:15px; padding:10px 20px; background:#0f2d59; color:#fff; text-decoration:none; border-radius:8px;'>العودة لصفحة الاستعلام</a>
        </div>
        """, 404

    try:
        page_indices = [int(p) for p in pages_param.split(",") if p.isdigit()][:10]
        pdf_bytes = io.BytesIO()
        with fitz.open(SCHEDULES_PDF) as doc, fitz.open() as out_doc:
            for p_num in page_indices:
                if 0 <= p_num < len(doc):
                    out_doc.insert_pdf(doc, from_page=p_num, to_page=p_num)
            if len(out_doc) == 0:
                return "لم يتم العثور على صفحات مطابقة", 404
            out_doc.save(pdf_bytes)

        pdf_bytes.seek(0)
        filename = f"جدول_المتدرب_{trainee_id}.pdf" if trainee_id else "جدول_المتدرب.pdf"
        return send_file(pdf_bytes, mimetype="application/pdf", download_name=filename)
    except Exception as e:
        return str(e), 500

@app.route("/get_schedule_image")
def get_schedule_image():
    pages_param = request.args.get("pages", "")
    if not pages_param or not os.path.exists(SCHEDULES_PDF):
        return "معلمات غير صالحة أو الملف غير متوفر", 400

    try:
        page_indices = [int(p) for p in pages_param.split(",") if p.isdigit()][:5]
        with fitz.open(SCHEDULES_PDF) as doc, fitz.open() as temp_doc:
            for p_num in page_indices:
                if 0 <= p_num < len(doc):
                    temp_doc.insert_pdf(doc, from_page=p_num, to_page=p_num)
            if len(temp_doc) == 0:
                return "لم يتم العثور على صفحات", 404
            if len(temp_doc) == 1:
                pix = temp_doc[0].get_pixmap(dpi=200)
                img_bytes = pix.tobytes("png")
            else:
                with fitz.open() as combined_doc:
                    p_width = max(p.rect.width for p in temp_doc)
                    p_height = sum(p.rect.height for p in temp_doc)
                    new_page = combined_doc.new_page(width=p_width, height=p_height)
                    cur_y = 0
                    for p in temp_doc:
                        new_page.show_pdf_page(fitz.Rect(0, cur_y, p.rect.width, cur_y + p.rect.height), temp_doc, p.number)
                        cur_y += p.rect.height
                    img_bytes = new_page.get_pixmap(dpi=200).tobytes("png")
        return send_file(io.BytesIO(img_bytes), mimetype="image/png", download_name="schedule.png")
    except Exception as e:
        return str(e), 500

# --- بوابة المدربين والمسؤولين ---

@app.route("/trainer")
def trainer_login_page():
    return render_template("trainer_login.html")

@app.route("/trainer/login", methods=["POST"])
def trainer_login_action():
    client_ip = request.headers.get("X-Forwarded-For", request.remote_addr)
    if is_rate_limited(client_ip):
        return render_template("trainer_login.html", error="تم إيقاف المحاولات مؤقتاً بسبب تكرار الإدخال الخاطئ. حاول بعد 10 دقائق.")

    emp_id = clean_employee_id(request.form.get("employee_id", ""))
    if not emp_id:
        return render_template("trainer_login.html", error="يرجى إدخال الرقم الوظيفي.")

    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM trainers_roles WHERE employee_id = ?", (emp_id,))
        user = cursor.fetchone()

    if not user:
        df_sec = load_so09_dataframe()
        found_trainer = None
        if df_sec is not None and not df_sec.empty:
            if 'emp_clean' not in df_sec.columns:
                df_sec['emp_clean'] = df_sec['رقم الحاسب'].astype(str).apply(clean_employee_id)
            matched = df_sec[df_sec['emp_clean'] == emp_id]
            if not matched.empty:
                t_name = matched.iloc[0]['اسم المدرب']
                with get_db_connection() as conn:
                    c = conn.cursor()
                    c.execute("INSERT OR REPLACE INTO trainers_roles (employee_id, trainer_name, department, role) VALUES (?, ?, '', 'trainer')", (emp_id, t_name))
                    conn.commit()
                backup_db_to_github()
                found_trainer = {"employee_id": emp_id, "trainer_name": t_name, "department": "", "role": "trainer"}

        if not found_trainer:
            record_failed_attempt(client_ip)
            return render_template("trainer_login.html", error="الرقم الوظيفي غير مسجل في النظام. تواصل مع الإدارة لتفعيل حسابك.")
        user = found_trainer

    clear_failed_attempts(client_ip)
    session.permanent = True
    session["trainer_id"] = emp_id
    session["trainer_name"] = user["trainer_name"]
    session["trainer_role"] = user["role"]
    session["trainer_dept"] = user["department"] if "department" in user.keys() and user["department"] else ""
    return redirect(url_for("trainer_dashboard"))

@app.route("/trainer/dashboard")
def trainer_dashboard():
    if not session.get("trainer_id"):
        return redirect(url_for("trainer_login_page"))

    emp_id = session.get("trainer_id")
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT role, department, trainer_name FROM trainers_roles WHERE employee_id = ?", (emp_id,))
        row = cursor.fetchone()
        if row:
            session["trainer_role"] = row["role"]
            session["trainer_dept"] = row["department"] or ""
            session["trainer_name"] = row["trainer_name"]

    role = session.get("trainer_role", "trainer")
    dept = session.get("trainer_dept", "")
    return render_template("trainer_dashboard.html",
                           trainer_id=emp_id,
                           trainer_name=session.get("trainer_name"),
                           trainer_role=role,
                           trainer_dept=dept,
                           role_label=get_role_label(role, dept),
                           services=TRAINER_SERVICES)

@app.route("/trainer/my_schedule_pdf")
def trainer_my_schedule_pdf():
    if not session.get("trainer_id"):
        return redirect(url_for("trainer_login_page"))

    emp_id = session.get("trainer_id")
    t_name = session.get("trainer_name", "")

    if not os.path.exists(TRAINERS_SCHEDULES_PDF):
        return """
        <div style='font-family:sans-serif; text-align:center; padding:50px; direction:rtl;'>
            <h2 style='color:#b91c1c;'>ملف جداول المدربين غير متوفر حالياً</h2>
            <p style='color:#64748b;'>يرجى من إدارة المعهد رفع ملف جداول المدربين (PDF) من لوحة التحكم.</p>
            <a href='/trainer/dashboard' style='display:inline-block; margin-top:15px; padding:10px 20px; background:#1e293b; color:#fff; text-decoration:none; border-radius:8px;'>العودة للوحة المدرب</a>
        </div>
        """, 404

    pages = find_trainer_pages(TRAINERS_SCHEDULES_PDF, emp_id)
    if not pages and t_name:
        pages = find_trainer_pages(TRAINERS_SCHEDULES_PDF, t_name)

    if not pages:
        return f"""
        <div style='font-family:sans-serif; text-align:center; padding:50px; direction:rtl;'>
            <h2 style='color:#b91c1c;'>لم يتم العثور على جدول مطابق</h2>
            <p style='color:#64748b;'>لم نتمكن من إيجاد صفحة الجدول للرقم الوظيفي ({emp_id}) أو الاسم ({t_name}) داخل الملف المرفوع.</p>
            <a href='/trainer/dashboard' style='display:inline-block; margin-top:15px; padding:10px 20px; background:#1e293b; color:#fff; text-decoration:none; border-radius:8px;'>العودة للوحة المدرب</a>
        </div>
        """, 404

    try:
        pdf_bytes = io.BytesIO()
        with fitz.open(TRAINERS_SCHEDULES_PDF) as doc, fitz.open() as out_doc:
            for p in pages:
                if 0 <= p < len(doc):
                    out_doc.insert_pdf(doc, from_page=p, to_page=p)
            out_doc.save(pdf_bytes)
        pdf_bytes.seek(0)
        return send_file(pdf_bytes, mimetype="application/pdf", download_name=f"جدول_المدرب_{emp_id}.pdf")
    except Exception as e:
        return str(e), 500

@app.route("/trainer/absence_view")
def trainer_absence_view():
    if not session.get("trainer_id"):
        return redirect(url_for("trainer_login_page"))

    emp_id = session.get("trainer_id")
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT role, department, trainer_name FROM trainers_roles WHERE employee_id = ?", (emp_id,))
        row = cursor.fetchone()
        if row:
            session["trainer_role"] = row["role"]
            session["trainer_dept"] = row["department"] or ""
            session["trainer_name"] = row["trainer_name"]

    role = session.get("trainer_role", "trainer")
    trainer_dept = session.get("trainer_dept", "")

    df_abs = load_absence_dataframe()
    departments = []
    programs = []
    courses = []

    if df_abs is not None and not df_abs.empty:
        if role in FULL_ACCESS_ROLES:
            if 'اسم القسم' in df_abs.columns:
                departments = sorted([d for d in df_abs['اسم القسم'].dropna().unique() if str(d).strip()])
            if 'اسم البرنامج' in df_abs.columns:
                programs = sorted([p for p in df_abs['اسم البرنامج'].dropna().unique() if str(p).strip()])
            if 'اسم المقرر' in df_abs.columns:
                courses = sorted([c for c in df_abs['اسم المقرر'].dropna().unique() if str(c).strip()])
        elif role == "head_of_dept":
            if trainer_dept and 'اسم القسم' in df_abs.columns:
                dept_records = df_abs[df_abs['اسم القسم'] == trainer_dept]
            else:
                dept_records = df_abs.iloc[0:0]
            if 'اسم البرنامج' in dept_records.columns:
                programs = sorted([p for p in dept_records['اسم البرنامج'].dropna().unique() if str(p).strip()])
            if 'اسم المقرر' in dept_records.columns:
                courses = sorted([c for c in dept_records['اسم المقرر'].dropna().unique() if str(c).strip()])
        else:
            assigned_sections = get_trainer_sections(emp_id)
            if assigned_sections:
                df_abs_copy = df_abs.copy()
                df_abs_copy['sec_clean'] = df_abs_copy['أرقام شعب المقرر'].astype(str).apply(lambda x: str(x).split('.')[0].strip())
                trainer_records = df_abs_copy[df_abs_copy['sec_clean'].isin(assigned_sections)]
                if 'اسم البرنامج' in trainer_records.columns:
                    programs = sorted([p for p in trainer_records['اسم البرنامج'].dropna().unique() if str(p).strip()])
                if 'اسم المقرر' in trainer_records.columns:
                    courses = sorted([c for c in trainer_records['اسم المقرر'].dropna().unique() if str(c).strip()])

    last_update = get_absence_last_update_text()

    return render_template("trainer_absence_view.html",
                           trainer_name=session.get("trainer_name"),
                           trainer_role=role,
                           trainer_dept=trainer_dept,
                           role_label=get_role_label(role, trainer_dept),
                           is_full_access=(role in FULL_ACCESS_ROLES),
                           departments=departments,
                           programs=programs,
                           courses=courses,
                           absence_last_update=last_update)

@app.route("/trainer/logout")
def trainer_logout():
    session.pop("trainer_id", None)
    session.pop("trainer_name", None)
    session.pop("trainer_role", None)
    session.pop("trainer_dept", None)
    return redirect(url_for("trainer_login_page"))

@app.route("/api/absence_records_query")
def api_absence_records_query():
    source = request.args.get("source", "")
    is_admin = session.get("logged_in", False)
    trainer_id = session.get("trainer_id", None)

    if source == "trainer" and not trainer_id:
        return jsonify({"success": False, "message": "غير مصرح للمدرب"}), 403
    elif source == "admin" and not is_admin:
        return jsonify({"success": False, "message": "غير مصرح للإدارة"}), 403
    elif not is_admin and not trainer_id:
        return jsonify({"success": False, "message": "غير مصرح"}), 403

    trainer_role = session.get("trainer_role", "trainer")
    trainer_dept = session.get("trainer_dept", "")

    if source == "trainer" and trainer_id:
        with get_db_connection() as conn:
            c = conn.cursor()
            c.execute("SELECT role, department FROM trainers_roles WHERE employee_id = ?", (trainer_id,))
            r_row = c.fetchone()
            if r_row:
                trainer_role = r_row["role"]
                trainer_dept = r_row["department"] or ""

    df = load_absence_dataframe()
    if df is None or df.empty:
        return jsonify({"success": False, "records": [], "stats": {}, "courses": [], "programs": []})

    filtered = df.copy()
    rate_col = 'إجمالي نسبة الغياب بعذر وبدون عذر'
    hours_col = 'إجمالي ساعات الغياب بعذر وبدون عذر'
    filtered['rate'] = pd.to_numeric(filtered[rate_col], errors='coerce').fillna(0.0)
    filtered['hours'] = pd.to_numeric(filtered[hours_col], errors='coerce').fillna(0.0)
    filtered['status_raw'] = filtered.apply(extract_row_course_status, axis=1)
    filtered['is_folded_or_deprived'] = filtered['status_raw'].apply(is_folded_or_deprived_text)
    filtered['is_reenrolled'] = filtered['status_raw'].apply(is_reenrolled_course_text)

    dept_filter = request.args.get("department", "ALL")
    program_filter = request.args.get("program", "ALL")
    course_filter = request.args.get("course", "ALL")
    status_filter = request.args.get("status", "ALL")
    view_mode = request.args.get("view_mode", "role_scope")

    if source == "trainer":
        if trainer_role == "trainer" or view_mode == "my_sections":
            assigned_sections = get_trainer_sections(trainer_id)
            if assigned_sections:
                filtered['sec_clean'] = filtered['أرقام شعب المقرر'].astype(str).apply(lambda x: str(x).split('.')[0].strip())
                filtered = filtered[filtered['sec_clean'].isin(assigned_sections)]
            else:
                filtered = filtered.iloc[0:0]
        elif trainer_role == "head_of_dept":
            if trainer_dept and 'اسم القسم' in filtered.columns:
                filtered = filtered[filtered['اسم القسم'] == trainer_dept]
            else:
                filtered = filtered.iloc[0:0]
        elif trainer_role in FULL_ACCESS_ROLES:
            if dept_filter != "ALL" and 'اسم القسم' in filtered.columns:
                filtered = filtered[filtered['اسم القسم'] == dept_filter]
    else:
        if dept_filter != "ALL" and 'اسم القسم' in filtered.columns:
            filtered = filtered[filtered['اسم القسم'] == dept_filter]

    available_programs = sorted([p for p in filtered['اسم البرنامج'].dropna().unique() if str(p).strip()]) if 'اسم البرنامج' in filtered.columns else []

    if program_filter != "ALL" and 'اسم البرنامج' in filtered.columns:
        filtered = filtered[filtered['اسم البرنامج'] == program_filter]

    available_courses = sorted([c for c in filtered['اسم المقرر'].dropna().unique() if str(c).strip()]) if 'اسم المقرر' in filtered.columns else []

    if course_filter != "ALL" and 'اسم المقرر' in filtered.columns:
        filtered = filtered[filtered['اسم المقرر'] == course_filter]

    total_records = len(filtered)
    total_unique_trainees = int(filtered['رقم المتدرب'].nunique()) if 'رقم المتدرب' in filtered.columns else total_records

    danger_mask = (filtered['rate'] >= 20.0) | (filtered['is_folded_or_deprived'])
    warn2_mask = (~danger_mask) & (filtered['rate'] >= 15.0) & (filtered['rate'] < 20.0)
    warn1_mask = (~danger_mask) & (filtered['rate'] >= 10.0) & (filtered['rate'] < 15.0)
    safe_mask = (~danger_mask) & (filtered['rate'] < 10.0)

    danger_count = int(danger_mask.sum())
    warn2_count = int(warn2_mask.sum())
    warn1_count = int(warn1_mask.sum())
    safe_count = int(safe_mask.sum())

    if status_filter == "danger":
        filtered = filtered[danger_mask]
    elif status_filter == "warn2":
        filtered = filtered[warn2_mask]
    elif status_filter == "warn1":
        filtered = filtered[warn1_mask]
    elif status_filter == "safe":
        filtered = filtered[safe_mask]

    current_filtered_trainees = int(filtered['رقم المتدرب'].nunique()) if 'رقم المتدرب' in filtered.columns else len(filtered)

    filtered = filtered.sort_values(by=['is_folded_or_deprived', 'rate'], ascending=[False, False])
    records = []
    for _, row in filtered.iterrows():
        rate = float(row['rate'])
        course_status_raw = row['status_raw']
        reenroll_tag = " [معاد قيده]" if row['is_reenrolled'] else ""

        if row['is_folded_or_deprived']:
            if "مطوي" in course_status_raw or "قيده" in course_status_raw or "انقطاع" in course_status_raw or "إنقطاع" in course_status_raw:
                st_text = f"مطوي قيده ({course_status_raw})"
            else:
                st_text = f"محروم ({course_status_raw})"
            st_badge = "danger"
        elif rate >= 20.0:
            st_text = f"محروم (20%+){reenroll_tag}"
            st_badge = "danger"
        elif rate >= 15.0:
            st_text = f"إنذار ثانٍ (15-20%){reenroll_tag}"
            st_badge = "warn2"
        elif rate >= 10.0:
            st_text = f"إنذار أول (10-15%){reenroll_tag}"
            st_badge = "warn1"
        else:
            st_text = "مقرر معاد قيده" if row['is_reenrolled'] else "مستمر طبيعي"
            st_badge = "safe"

        records.append({
            "trainee_id": str(row.get('رقم المتدرب', '')).split('.')[0],
            "trainee_name": str(row.get('اسم المتدرب', '')),
            "department": str(row.get('اسم القسم', '')),
            "program": str(row.get('اسم البرنامج', '')),
            "course_name": str(row.get('اسم المقرر', '')),
            "section_no": str(row.get('أرقام شعب المقرر', '')).split('.')[0],
            "absence_rate": round(rate, 2),
            "absence_hours": round(float(row['hours']), 1),
            "status_text": st_text,
            "status_badge": st_badge
        })

    return jsonify({
        "success": True,
        "records": records,
        "courses": available_courses,
        "programs": available_programs,
        "stats": {
            "total_records": total_records,
            "total_trainees": total_unique_trainees,
            "current_trainees": current_filtered_trainees,
            "danger": danger_count,
            "warn2": warn2_count,
            "warn1": warn1_count,
            "safe": safe_count
        }
    })

@app.route("/admin/test_github")
def admin_test_github():
    if not session.get("logged_in"):
        return redirect(url_for("admin"))

    token_status = f"موجود (يبدأ بـ {GITHUB_TOKEN[:4]}... وطوله {len(GITHUB_TOKEN)} حرف)" if GITHUB_TOKEN else "غير موجود (فارغ)!"
    ok_branch, branch_msg = ensure_storage_branch()
    ok_db, db_msg = backup_db_to_github()

    html = f"""
    <div style="font-family:sans-serif; direction:rtl; max-width:650px; margin:40px auto; padding:25px; border-radius:16px; border:1px solid #cbd5e1; background:#f8fafc;">
        <h2 style="margin-top:0; color:#0f172a;">فحص الربط السحابي بين Render و GitHub</h2>
        <ul style="line-height:2; font-size:14px; color:#334155;">
            <li><strong>المستودع المستهدف:</strong> <code>{GITHUB_REPO}</code></li>
            <li><strong>حالة GITHUB_TOKEN في Render:</strong> {token_status}</li>
            <li><strong>فحص/إنشاء فرع التخزين (storage):</strong> <span style="color:{'green' if ok_branch else 'red'}; font-weight:bold;">{branch_msg}</span></li>
            <li><strong>تجربة حفظ قاعدة البيانات الآن:</strong> <span style="color:{'green' if ok_db else 'red'}; font-weight:bold;">{db_msg}</span></li>
        </ul>
        <a href="/admin" style="display:inline-block; margin-top:10px; padding:10px 20px; background:#065f46; color:#fff; text-decoration:none; border-radius:10px; font-weight:bold;">العودة للوحة الإدارة</a>
    </div>
    """
    return html

# --- لوحة الإدارة الرئيسية ---

@app.route("/admin", methods=["GET", "POST"])
def admin():
    msg = None
    msg_type = None
    client_ip = request.headers.get("X-Forwarded-For", request.remote_addr)

    if request.method == "POST":
        action = request.form.get("action")

        if action == "login":
            if is_rate_limited(client_ip):
                msg = "تم حظر الدخول مؤقتاً لتجاوز عدد المحاولات المسموح بها. انتظر 10 دقائق."
                msg_type = "error"
            else:
                entered_pw = request.form.get("password", "").strip()
                if entered_pw == ADMIN_PASSWORD:
                    clear_failed_attempts(client_ip)
                    session.permanent = True
                    session["logged_in"] = True
                else:
                    record_failed_attempt(client_ip)
                    msg = "كلمة المرور غير صحيحة"
                    msg_type = "error"

        elif action == "upload_schedule":
            if not session.get("logged_in"): return redirect(url_for("admin"))
            file = request.files.get("pdf_file")
            if file and file.filename.lower().endswith(".pdf"):
                file.save(SCHEDULES_PDF)
                invalidate_caches()
                ok, sync_msg = sync_file_to_github(SCHEDULES_PDF, "schedules.pdf", "Update schedules.pdf")
                msg = "تم رفع جدول المتدربين وحفظه في GitHub بنجاح!" if ok else f"تم الرفع محلياً فقط، وفشل الحفظ في GitHub: {sync_msg}"
                msg_type = "success" if ok else "error"

        elif action == "upload_trainers_schedule":
            if not session.get("logged_in"): return redirect(url_for("admin"))
            file = request.files.get("pdf_file")
            if file and file.filename.lower().endswith(".pdf"):
                file.save(TRAINERS_SCHEDULES_PDF)
                invalidate_caches()
                ok, sync_msg = sync_file_to_github(TRAINERS_SCHEDULES_PDF, "trainers_schedules.pdf", "Update trainers_schedules.pdf")
                msg = "تم رفع جدول المدربين وحفظه في GitHub بنجاح!" if ok else f"تم الرفع محلياً فقط، وفشل الحفظ في GitHub: {sync_msg}"
                msg_type = "success" if ok else "error"

        elif action == "upload_absence_file":
            if not session.get("logged_in"): return redirect(url_for("admin"))
            try:
                file = request.files.get("absence_file")
                if not file or not file.filename:
                    msg = "يرجى اختيار ملف الغياب أولاً."
                    msg_type = "error"
                elif not file.filename.lower().endswith((".csv", ".xlsx", ".xls")):
                    msg = "صيغة الملف غير مدعومة. يرجى رفع ملف بصيغة CSV أو Excel."
                    msg_type = "error"
                else:
                    ext = os.path.splitext(file.filename)[1].lower()
                    for old_ext in ['.xlsx', '.xls', '.csv']:
                        old_path = os.path.join(BASE_DIR, f"absence_data{old_ext}")
                        if os.path.exists(old_path) and old_ext != ext:
                            try: os.remove(old_path)
                            except Exception: pass
                            delete_file_from_github(f"absence_data{old_ext}")

                    save_path = os.path.join(BASE_DIR, f"absence_data{ext}")
                    file.save(save_path)
                    invalidate_caches()

                    # التحقق من قراءة الملف بنجاح
                    df_check = load_absence_dataframe()
                    rows_count = len(df_check) if df_check is not None else 0

                    now_str = get_ksa_now_formatted()
                    set_meta_value("absence_last_update", now_str)

                    # رفع ملف الغياب أولاً ثم قاعدة البيانات
                    ok, sync_msg = sync_file_to_github(save_path, f"absence_data{ext}", "Update absence_data")
                    backup_db_to_github()

                    if ok:
                        msg = f"تم رفع ملف الغياب ({rows_count} سجل) وحفظه في GitHub بنجاح! (تاريخ التحديث: {now_str})"
                        msg_type = "success"
                    else:
                        msg = f"تم حفظ الملف وتفعيله في الموقع ({rows_count} سجل)، وتنبيه GitHub: {sync_msg}"
                        msg_type = "success" if rows_count > 0 else "error"
            except Exception as e:
                msg = f"حدث خطأ أثناء رفع ملف الغياب: {str(e)}"
                msg_type = "error"

        elif action == "upload_so09_file":
            if not session.get("logged_in"): return redirect(url_for("admin"))
            file = request.files.get("so09_file")
            if file and file.filename.lower().endswith((".csv", ".xlsx", ".xls")):
                ext = os.path.splitext(file.filename)[1].lower()
                for old_ext in ['.xlsx', '.xls', '.csv']:
                    old_path = os.path.join(BASE_DIR, f"so09_data{old_ext}")
                    if os.path.exists(old_path) and old_ext != ext:
                        try: os.remove(old_path)
                        except Exception: pass
                        delete_file_from_github(f"so09_data{old_ext}")
                save_path = os.path.join(BASE_DIR, f"so09_data{ext}")
                file.save(save_path)
                invalidate_caches()
                ok, sync_msg = sync_file_to_github(save_path, f"so09_data{ext}", "Update so09_data")
                df_sec = load_so09_dataframe()
                if df_sec is not None and not df_sec.empty:
                    with get_db_connection() as conn:
                        c = conn.cursor()
                        for _, row in df_sec.iterrows():
                            raw_emp = str(row.get('رقم الحاسب', ''))
                            clean_emp = clean_employee_id(raw_emp)
                            t_name = str(row.get('اسم المدرب', '')).strip()
                            if clean_emp and t_name:
                                c.execute("INSERT OR IGNORE INTO trainers_roles (employee_id, trainer_name, department, role) VALUES (?, ?, '', 'trainer')", (clean_emp, t_name))
                        conn.commit()
                    backup_db_to_github()
                msg = "تم رفع ملف الشعب (SO09) واستيراد المدربين وحفظهم في GitHub بنجاح!" if ok else f"تم الرفع محلياً فقط، وفشل الحفظ في GitHub: {sync_msg}"
                msg_type = "success" if ok else "error"

    df_abs = load_absence_dataframe()
    departments = []
    if df_abs is not None and not df_abs.empty and 'اسم القسم' in df_abs.columns:
        departments = sorted([d for d in df_abs['اسم القسم'].dropna().unique() if str(d).strip()])

    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM trainers_roles ORDER BY CASE WHEN role = 'trainer' THEN 1 ELSE 0 END, trainer_name ASC")
        trainers_list = cursor.fetchall()

    return render_template("admin.html",
                           logged_in=session.get("logged_in", False),
                           trainers_list=trainers_list,
                           departments=departments,
                           msg=msg,
                           msg_type=msg_type)

@app.route("/admin/delete_file/<file_type>", methods=["POST"])
def admin_delete_file(file_type):
    if not session.get("logged_in"):
        return redirect(url_for("admin"))

    if file_type == "schedules" and os.path.exists(SCHEDULES_PDF):
        try: os.remove(SCHEDULES_PDF)
        except Exception: pass
        delete_file_from_github("schedules.pdf")
    elif file_type == "trainers_schedules" and os.path.exists(TRAINERS_SCHEDULES_PDF):
        try: os.remove(TRAINERS_SCHEDULES_PDF)
        except Exception: pass
        delete_file_from_github("trainers_schedules.pdf")
    elif file_type == "absence":
        for ext in ['.xlsx', '.xls', '.csv']:
            p = os.path.join(BASE_DIR, f"absence_data{ext}")
            if os.path.exists(p):
                try: os.remove(p)
                except Exception: pass
            delete_file_from_github(f"absence_data{ext}")
        set_meta_value("absence_last_update", "")
        backup_db_to_github()
    elif file_type == "so09":
        for ext in ['.xlsx', '.xls', '.csv']:
            p = os.path.join(BASE_DIR, f"so09_data{ext}")
            if os.path.exists(p):
                try: os.remove(p)
                except Exception: pass
            delete_file_from_github(f"so09_data{ext}")

    invalidate_caches()
    return redirect(url_for("admin"))

@app.route("/admin/backup_db")
def admin_backup_db():
    if not session.get("logged_in"):
        return redirect(url_for("admin"))
    if not os.path.exists(DB_PATH):
        return "قاعدة البيانات غير موجودة", 404
    timestamp = datetime.now().strftime("%Y%m%d_%H%M")
    return send_file(DB_PATH, as_attachment=True, download_name=f"attendance_archive_{timestamp}.db")

@app.route("/admin/restore_db", methods=["POST"])
def admin_restore_db():
    if not session.get("logged_in"):
        return redirect(url_for("admin"))
    file = request.files.get("db_file")
    if file and file.filename.lower().endswith(".db"):
        backup_copy = f"{DB_PATH}.bak"
        if os.path.exists(DB_PATH):
            shutil.copy2(DB_PATH, backup_copy)
        file.save(DB_PATH)
        init_db()
        backup_db_to_github()
    return redirect(url_for("admin"))

@app.route("/admin/trainer_role/update", methods=["POST"])
def update_trainer_role():
    if not session.get("logged_in"):
        return jsonify({"success": False, "message": "غير مصرح"}), 403
    emp_id = clean_employee_id(request.form.get("employee_id", ""))
    new_role = request.form.get("role", "trainer")
    new_dept = request.form.get("department", "").strip()
    if not emp_id:
        return jsonify({"success": False, "message": "رقم المدرب مفقود"})

    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("UPDATE trainers_roles SET role = ?, department = ? WHERE employee_id = ?", (new_role, new_dept, emp_id))
        conn.commit()
    backup_db_to_github()
    return jsonify({"success": True})

@app.route("/admin/trainer_role/add", methods=["POST"])
def add_trainer_role():
    if not session.get("logged_in"):
        return redirect(url_for("admin"))
    emp_id = clean_employee_id(request.form.get("employee_id", ""))
    t_name = request.form.get("trainer_name", "").strip()
    role = request.form.get("role", "trainer")
    dept = request.form.get("department", "").strip()
    if emp_id and t_name:
        with get_db_connection() as conn:
            c = conn.cursor()
            c.execute("INSERT OR REPLACE INTO trainers_roles (employee_id, trainer_name, department, role) VALUES (?, ?, ?, ?)", (emp_id, t_name, dept, role))
            conn.commit()
        backup_db_to_github()
    return redirect(url_for("admin"))

@app.route("/admin/trainer_role/delete/<emp_id>", methods=["POST"])
def delete_trainer_role(emp_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin"))
    clean_id = clean_employee_id(emp_id)
    with get_db_connection() as conn:
        c = conn.cursor()
        c.execute("DELETE FROM trainers_roles WHERE employee_id = ?", (clean_id,))
        conn.commit()
    backup_db_to_github()
    return redirect(url_for("admin"))

@app.route("/admin/logout")
def admin_logout():
    session.pop("logged_in", None)
    return redirect(url_for("admin"))

@app.route("/admin/absence_dashboard")
def absence_dashboard():
    if not session.get("logged_in"):
        return redirect(url_for("admin"))
    df = load_absence_dataframe()
    departments = []
    programs = []
    courses = []
    if df is not None and not df.empty:
        if 'اسم القسم' in df.columns:
            departments = sorted([d for d in df['اسم القسم'].dropna().unique() if str(d).strip()])
        if 'اسم البرنامج' in df.columns:
            programs = sorted([p for p in df['اسم البرنامج'].dropna().unique() if str(p).strip()])
        if 'اسم المقرر' in df.columns:
            courses = sorted([c for c in df['اسم المقرر'].dropna().unique() if str(c).strip()])

    return render_template("admin_absence_dashboard.html",
                           has_data=df is not None and not df.empty,
                           departments=departments,
                           programs=programs,
                           courses=courses,
                           absence_last_update=get_absence_last_update_text())

@app.route('/admin/attendance')
def attendance_tracker():
    if not session.get("logged_in"):
        return redirect(url_for("admin"))
    return render_template('attendance_tracker.html', is_archived_view=False)

@app.route('/admin/attendance/approve', methods=['POST'])
def approve_report():
    if not session.get("logged_in"):
        return jsonify({'success': False, 'message': 'غير مصرح'}), 403
    try:
        data = request.get_json()
        approval_date = datetime.now().strftime('%Y-%m-%d %H:%M')
        training_week = data.get('training_week', 'غير محدد')
        training_term = data.get('training_term', 'الفصل الأول 1448')
        department = data.get('department', 'القسم التدريبي')
        notes = data.get('notes', '')
        kpis = data.get('kpis', {})
        data['approval_date'] = approval_date
        full_json = json.dumps(data, ensure_ascii=False)

        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO approved_reports (
                    approval_date, training_week, training_term, department,
                    trainers_count, trainers_attendance_rate,
                    trainees_count, trainees_present_count, trainees_attendance_rate,
                    sections_total, sections_executed, notes, full_data_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                approval_date, training_week, training_term, department,
                int(kpis.get('trainers_count', 0)), float(kpis.get('trainers_attendance_rate', 0.0)),
                int(kpis.get('trainees_count', 0)), int(kpis.get('trainees_present_count', 0)), float(kpis.get('trainees_attendance_rate', 0.0)),
                int(kpis.get('sections_total', 0)), int(kpis.get('sections_executed', 0)), notes, full_json
            ))
            conn.commit()
        backup_db_to_github()
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/admin/attendance/archive')
def attendance_archive():
    if not session.get("logged_in"):
        return redirect(url_for("admin"))
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT * FROM approved_reports ORDER BY id DESC')
        reports = cursor.fetchall()
    return render_template('attendance_archive.html', reports=reports)

@app.route('/admin/attendance/archive/<int:report_id>')
def get_archived_report(report_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin"))
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT full_data_json FROM approved_reports WHERE id = ?', (report_id,))
        row = cursor.fetchone()
    if not row:
        return "التقرير غير موجود", 404
    return render_template('attendance_tracker.html', archived_json=row['full_data_json'], is_archived_view=True)

@app.route('/admin/attendance/archive/<int:report_id>/delete', methods=['POST'])
def delete_archived_report(report_id):
    if not session.get("logged_in"):
        return redirect(url_for("admin"))
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('DELETE FROM approved_reports WHERE id = ?', (report_id,))
        conn.commit()
    backup_db_to_github()
    return redirect(url_for('attendance_archive'))

if __name__ == "__main__":
    is_debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=is_debug)
