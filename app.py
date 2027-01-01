"""
iGlobals Educational Services - Flask Application
Main application file
"""

from flask import Flask
from datetime import datetime, timedelta, timezone
import os
from urllib.parse import urlsplit
from dotenv import load_dotenv
from extensions import db, login_manager, init_mongo
from flask_migrate import Migrate

# Load environment variables
load_dotenv()

# Initialize Flask app
app = Flask(__name__)


@app.context_processor
def inject_copyright_year():
    # Compute on every render, including warm serverless invocations.
    # Nigeria uses West Africa Time (UTC+1) throughout the year.
    return {'copyright_year': datetime.now(timezone(timedelta(hours=1))).year}

app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'dev-secret-key-change-in-production')
database_url = os.environ.get('DATABASE_URL', 'postgresql://localhost/iglobals_db')
# Force the psycopg2 driver explicitly - requirements.txt only installs
# psycopg2-binary, but a bare "postgresql://" URL (what Neon and most hosted
# Postgres providers hand you by default) lets SQLAlchemy pick its own
# default driver, and recent SQLAlchemy versions default that to psycopg
# (v3), which isn't installed at all - crashes with
# "ModuleNotFoundError: No module named 'psycopg'" at engine creation,
# even though the actually-installed driver (psycopg2) would have worked fine.
if database_url.startswith('postgresql://'):
    database_url = database_url.replace('postgresql://', 'postgresql+psycopg2://', 1)
elif database_url.startswith('postgres://'):
    database_url = database_url.replace('postgres://', 'postgresql+psycopg2://', 1)
app.config['SQLALCHEMY_DATABASE_URI'] = database_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'pool_pre_ping': True,       # test connection before using it — drops stale ones
    'pool_recycle': 280,         # recycle connections before Neon's 300s idle timeout
    'pool_size': 5,
    'max_overflow': 2,
}

# MongoDB - book/chapter/page CONTENT only (see mongo_books.py). Book metadata
# (title, price, etc.) stays in Postgres above.
app.config['MONGODB_URI'] = os.environ.get('MONGODB_URI')

# Paystack configuration
app.config['PAYSTACK_PUBLIC_KEY'] = os.environ.get('PAYSTACK_PUBLIC_KEY', '')
app.config['PAYSTACK_SECRET_KEY'] = os.environ.get('PAYSTACK_SECRET_KEY', '')

# ICA centralized Paystack webhook relay (see ica_webhook_routes.py) - the
# secret ICA generated for THIS app specifically, from Settings > Clients >
# this app > Payment webhooks in the ICA admin panel. Not Paystack's own key.
app.config['ICA_WEBHOOK_RELAY_SECRET'] = os.environ.get('ICA_WEBHOOK_RELAY_SECRET', '')

# StudyNeat partner SSO (AI features integration - see studyneat_client.py)
app.config['STUDYNEAT_API_BASE_URL'] = os.environ.get('STUDYNEAT_API_BASE_URL', 'https://api.studyneat.xyz')
app.config['STUDYNEAT_CLIENT_KEY'] = os.environ.get('STUDYNEAT_CLIENT_KEY', '')
app.config['STUDYNEAT_CLIENT_SECRET'] = os.environ.get('STUDYNEAT_CLIENT_SECRET', '')

# iTest exam-access webhook — e-library fires this after a book + exam purchase.
# ITEST_WEBHOOK_SECRET here must equal iTest's IGS_WEBHOOK_SECRET.
# If blank, exam grants are left pending and retried later (no break in payment).
itest_base_url = os.environ.get('ITEST_BASE_URL', '').strip().rstrip('/')
# Existing Vercel deployments may still define the retired iTest Vercel host.
# Route only that specific legacy value to the current iTest domain; preserve
# other configured iTest hosts.
if not itest_base_url or (urlsplit(itest_base_url).hostname or '').lower() in {
    'itest-seven.vercel.app', 'www.itest-seven.vercel.app'
}:
    itest_base_url = 'https://itest.ng'
app.config['ITEST_BASE_URL'] = itest_base_url
app.config['ITEST_WEBHOOK_SECRET'] = os.environ.get('ITEST_WEBHOOK_SECRET', '')
# Accepted alias (same value as iTest's IGS_WEBHOOK_SECRET); ITEST_WEBHOOK_SECRET wins if both are set.
app.config['IGS_WEBHOOK_SECRET'] = os.environ.get('IGS_WEBHOOK_SECRET', '')

# Optional, independently scoped server-to-server iTEST tutor access.
# Never reuse the payment/entitlement webhook secret here.
app.config['ITEST_KEYPOINTS_AI_ENABLED'] = os.environ.get('ITEST_KEYPOINTS_AI_ENABLED', '').strip().lower() == 'true'
app.config['ITEST_KEYPOINTS_AI_SECRET'] = os.environ.get('ITEST_KEYPOINTS_AI_SECRET', '')

# iGlobals Central Auth (ICA) configuration
app.config['ICA_BASE_URL'] = os.environ.get('ICA_BASE_URL')
app.config['ICA_CLIENT_ID'] = os.environ.get('ICA_CLIENT_ID')
app.config['ICA_CLIENT_SECRET'] = os.environ.get('ICA_CLIENT_SECRET')
app.config['ICA_REDIRECT_URI'] = os.environ.get('ICA_REDIRECT_URI', 'http://localhost:5000/auth/callback')

# Cloudinary configuration
import cloudinary
cloudinary.config(
    cloud_name  = os.environ.get('CLOUDINARY_CLOUD_NAME', ''),
    api_key     = os.environ.get('CLOUDINARY_API_KEY', ''),
    api_secret  = os.environ.get('CLOUDINARY_API_SECRET', ''),
    secure      = True
)

# Initialize extensions with app
db.init_app(app)
login_manager.init_app(app)
init_mongo(app)
app.config['ITEST_KEYPOINTS_AI_INDEX_READY'] = False
if app.config['ITEST_KEYPOINTS_AI_ENABLED'] and app.mongo is not None:
    try:
        from keypoints_ai_routes import ensure_ai_indexes
        ensure_ai_indexes(app.mongo)
        app.config['ITEST_KEYPOINTS_AI_INDEX_READY'] = True
    except Exception:
        app.logger.warning('iTEST Keypoints retrieval indexes unavailable; library remains online.')
migrate = Migrate(app, db)

# Import models AFTER initializing db and login_manager
from models import User, Book, Review, Favorite, Purchase, Note, LibraryItem, SubscriptionPlan, Subscription, SubscriptionPayment

# User loader for Flask-Login (must be AFTER importing User model)
@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

# Import routes AFTER importing models
from routes import *
import auth_routes
import admin_routes
import referral_routes
import subscription_routes
import studyneat_routes
import ica_webhook_routes
from keypoints_ai_routes import keypoints_ai_bp
app.register_blueprint(keypoints_ai_bp)

# Public-only Markdown, discovery metadata and trust pages.
from agent_readiness import register as register_agent_readiness
register_agent_readiness(app)

# Vercel handler
def handler(request):
    return app(request)

# app.run(debug=True, host='0.0.0.0', port=5000) // app.run()
if __name__ == '__main__':
    with app.app_context():
        db.create_all()
    app.run(debug=True, host='0.0.0.0', port=5000)
