from flask import Flask, render_template, request, redirect, url_for, flash, session
from flask_login import LoginManager, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from flask_session import Session
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
import sqlite3, os, re, uuid, json, logging
from openai import OpenAI
from sqlalchemy.pool import NullPool
from sqlalchemy import func, text

# Only load .env if not on Render (ensure we load from project root)
import os
from pathlib import Path

if os.getenv("RENDER") != "true":
    try:
        from dotenv import load_dotenv
        load_dotenv(dotenv_path=Path(__file__).resolve().parent / ".env")
    except Exception as e:
        print(f"[warn] dotenv not loaded: {e}")

from extensions import db, login_manager

logging.basicConfig(level=logging.WARNING)

app = Flask(__name__, instance_relative_config=True, template_folder="Templates")

# ---------------- CONFIG ---------------- #
app.config['SECRET_KEY'] = os.environ.get('FLASK_SECRET_KEY', 'your-secret-key')

# Use Supabase via DATABASE_URL everywhere (local + Render)
_db_url = os.environ.get('DATABASE_URL')
if not _db_url:
    raise RuntimeError("DATABASE_URL is not set. Point it at your Supabase Postgres URI.")

# Ensure SSL required (Supabase) if not present
if _db_url.startswith('postgres') and 'sslmode=' not in _db_url:
    _db_url += ('&' if '?' in _db_url else '?') + 'sslmode=require'

app.config['SQLALCHEMY_DATABASE_URI'] = _db_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['SESSION_TYPE'] = 'filesystem'
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'poolclass': NullPool,
    'connect_args': {'connect_timeout': 5},
}

# Flask-Session fix
app.session_cookie_name = app.config.get('SESSION_COOKIE_NAME', 'session')
Session(app)

# ---------------- INITIALIZE EXTENSIONS ---------------- #
db.init_app(app)
login_manager.init_app(app)
login_manager.login_view = 'login'
login_manager.login_message = None

# ---------------- IMPORT MODELS ---------------- #
from models import User, FoodLog

# ---------------- LOGIN MANAGER LOADER ---------------- #
@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

# ---------------- OPENAI CLIENT ---------------- #
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
if not OPENAI_API_KEY:
    raise ValueError("Missing OPENAI_API_KEY environment variable")

client = OpenAI(api_key=OPENAI_API_KEY)

# ---------------- HELPERS ---------------- #
def get_today():
    """Return today's date as YYYY-MM-DD using client or configured timezone."""
    tz_name = request.cookies.get("timezone") or os.environ.get("TIMEZONE")
    if tz_name:
        try:
            tz = ZoneInfo(tz_name)
            return datetime.now(tz).strftime('%Y-%m-%d')
        except Exception:
            pass
    return datetime.now().strftime('%Y-%m-%d')

def normalize_calories(value):
    """Return a numeric calorie estimate from numbers or ranges.

    Logs and returns ``None`` when the value cannot be parsed.
    """
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        value = value.strip()
        match = re.match(r"^(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)$", value)
        if match:
            low = float(match.group(1))
            high = float(match.group(2))
            return (low + high) / 2
        try:
            return float(value)
        except ValueError:
            logging.warning("Malformed calorie value: %r", value)
            return None
    logging.warning("Unsupported calorie value type: %r", type(value))
    return None

@app.template_filter('format_entry')
def format_entry(quantity, food_name):
    """Return a nicely formatted quantity + food name string."""
    # If quantity is None or empty, just return the food name
    q = str(quantity or "").lower().strip()
    f = food_name.lower().strip()
    if not q:
        return f

    # Avoid duplicating the quantity if it already appears in the name
    if q in f:
        return f

    skip_of_units = {
        "slice", "slices", "medium", "small", "large", "cup", "cups", "piece", "pieces"
    }
    # Protect against IndexError when quantity is a blank string
    first_word = q.split()[0] if q.split() else ""
    if first_word in skip_of_units:
        return f"{q} {f}"

    return f"{q} of {f}"

@app.template_filter('datetimeformat')
def datetimeformat(value, format='%A, %B %d'):
    try:
        return datetime.strptime(value, '%Y-%m-%d').strftime(format)
    except Exception:
        return value
    
@app.template_filter('strip_json_mentions')
def strip_json_mentions(text):
    """Remove any lines that reference JSON from a chat message."""
    lines = []
    for line in text.splitlines():
        if 'json' not in line.lower():
            lines.append(line)
    return '\n'.join(lines)

@app.cli.command("repair-foodlog-seq")
def repair_foodlog_seq():
    """Sync public.food_log_id_seq to MAX(id) so next insert won't collide."""
    with app.app_context():
        max_id = db.session.execute(text("SELECT COALESCE(MAX(id),0) FROM public.food_log")).scalar()
        db.session.execute(text("SELECT setval('public.food_log_id_seq'::regclass, :n, true)"), {"n": max_id})
        db.session.commit()
        print(f"Set sequence to {max_id}; next insert will use {max_id + 1}")

# ---------------- ROUTES ---------------- #
@app.route('/', methods=['GET', 'POST'])
@login_required
def index():
    date = request.values.get('date', get_today())
    entries_for_day = FoodLog.query.filter_by(user_id=current_user.id, date=date).all()
    total_calories = sum(entry.calories for entry in entries_for_day)

    try:
        formatted_today = datetime.strptime(date, '%Y-%m-%d').strftime('%A, %B %d')
    except Exception:
        formatted_today = date

    # determine previous and next dates for navigation
    try:
        curr_dt = datetime.strptime(date, '%Y-%m-%d')
        prev_date = (curr_dt - timedelta(days=1)).strftime('%Y-%m-%d')
        next_date = (curr_dt + timedelta(days=1)).strftime('%Y-%m-%d')
    except Exception:
        prev_date = next_date = date
    is_today = (date == get_today())

    # ----------- ChatGPT Estimator Logic -----------
    if 'messages' not in session:
        session['messages'] = [
            {
                "role": "system",
                "content": (
                    "You are a helpful calorie tracking assistant. When the user describes a meal, "
                    "estimate the calories and respond with a short explanation in plain English. "
                    "Also include a JSON list with food name, quantity, and calories—including zero-calorie items—" 
                    "but do not mention the JSON list or reference it directly. "
                    "Return calories as a single numeric value without ranges."
                )
            }
        ]

    user_input = request.form.get("user_input", "").strip() if request.method == 'POST' else None
    parsed_foods = []

    if user_input:
        session['messages'].append({"role": "user", "content": user_input})
        gpt_reply = ""
        try:
            response = client.chat.completions.create(
                model="gpt-4",
                messages=session['messages'],
                temperature=0
            )
            gpt_reply = response.choices[0].message.content
            session['messages'].append({"role": "assistant", "content": gpt_reply})

            # Extract JSON array using regex (e.g., [{"food": ..., "calories": ...}])
            match = re.search(r"\[\s*{.*?}\s*\]", gpt_reply, re.DOTALL)
            if match:
                food_json = match.group(0)
                parsed_foods = json.loads(food_json)  # do NOT skip 0-calorie items
        except Exception as e:
            print("JSON parse error:", e)
            if gpt_reply:
                print("GPT reply was:", gpt_reply)
            session['messages'].append({"role": "assistant", "content": "Sorry, there was a problem generating a response."})

    return render_template(
        "index.html",
        entries=entries_for_day,
        total=total_calories,
        today=date,
        formatted_today=formatted_today,
        messages=session['messages'],
        parsed_foods=parsed_foods,
        prev_date=prev_date,
        next_date=next_date,
        is_today=is_today
    )

@app.route('/add', methods=['POST'])
@login_required
def add():
    date = request.form.get('date', get_today())
    selected = request.form.getlist('selected')
    entries_to_add = []

    for idx in selected:
        food = request.form.get(f'food_{idx}', '').strip()
        quantity = request.form.get(f'quantity_{idx}', '').strip()
        calories_raw = request.form.get(f'calories_{idx}', '')
        try:
            calories = round(float(calories_raw))
            entries_to_add.append({
                "food": food,
                "quantity": quantity,
                "calories": calories
            })
        except:
            continue

    for entry in entries_to_add:
        new_entry = FoodLog(
            user_id=current_user.id,
            date=date,
            food=entry["food"],
            quantity=entry.get("quantity", ""),
            calories=entry["calories"]
        )
        db.session.add(new_entry)
    db.session.commit()
    return redirect(url_for('index', date=date))

@app.route('/history')
@login_required
def history():
    results = (
        db.session.query(FoodLog.date, func.sum(FoodLog.calories))
        .filter(FoodLog.user_id == current_user.id)
        .group_by(FoodLog.date)
        .order_by(FoodLog.date)
        .all()
    )

    chart_data = {
        datetime.strptime(date, "%Y-%m-%d").strftime("%A, %B %d"): total
        for date, total in results
    }
    return render_template("history.html", daily_totals=results, chart_data=chart_data)

@app.route('/day/<date>')
@login_required
def view_day(date):
     # maintain backward compatibility with old view route
    return redirect(url_for('index', date=date))

@app.route("/delete/<date>/<int:entry_id>")
@login_required
def delete(date, entry_id):
    entry = FoodLog.query.filter_by(id=entry_id, user_id=current_user.id).first()
    if entry:
        db.session.delete(entry)
        db.session.commit()
    return redirect(url_for('index', date=date))

@app.route('/signup', methods=['GET', 'POST'])
def signup():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')

        if User.query.filter_by(username=username).first():
            flash('Username already taken.', 'error')
            return redirect(url_for('signup'))

        hashed_pw = generate_password_hash(password)
        new_user = User(username=username, password_hash=hashed_pw)
        db.session.add(new_user)
        db.session.commit()

        login_user(new_user)
        return redirect(url_for('index'))

    return render_template("signup.html")

@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username')
        password = request.form.get('password')
        user = User.query.filter_by(username=username).first()
        if user and check_password_hash(user.password_hash, password):
            login_user(user)
            return redirect(url_for('index'))
        flash("Invalid credentials", "error")
        return redirect(url_for('login'))

    return render_template("login.html")

@app.route('/logout')
@login_required
def logout():
    logout_user()
    session.pop('messages', None)
    return redirect(url_for('login'))

# ---------------- RUN ---------------- #
if __name__ == '__main__':
    app.run(debug=True)
