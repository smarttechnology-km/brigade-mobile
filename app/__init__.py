from flask import Flask, jsonify
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager
from flask_jwt_extended import JWTManager
from flask_cors import CORS
from flask_migrate import Migrate
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import text
import os
import logging
import fcntl
import tempfile

# Load variables from a local .env file (development convenience). In production
# (Render), env vars are set directly in the dashboard and this is a no-op if no
# .env file is present.
from dotenv import load_dotenv
load_dotenv()

logger = logging.getLogger(__name__)

db = SQLAlchemy()
login_manager = LoginManager()
scheduler = BackgroundScheduler()
# Kept open for the worker process's lifetime — closing it (or letting it get
# garbage-collected) would release the flock below and let another worker also
# start the scheduler. See the scheduler-start block in create_app().
_scheduler_lock_fd = None


def _acquire_scheduler_lock():
    """True only for the first worker process (on this machine) to call this.
    Gunicorn runs create_app() once per worker process — without this, scaling
    past 1 worker would start every scheduled job (fine escalation, QR
    regeneration, etc.) once per worker instead of once total. The lock is a
    plain flock on a tmp file; the OS releases it automatically if this worker
    ever exits, so a Gunicorn-respawned replacement worker reacquires it."""
    global _scheduler_lock_fd
    lock_path = os.path.join(tempfile.gettempdir(), 'police_scheduler.lock')
    fd = open(lock_path, 'w')
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fd.close()
        return False
    _scheduler_lock_fd = fd
    return True

# In-memory storage — correctly enforced as long as the app runs as a single
# gunicorn worker/process (current Render config). If workers or instances are
# ever scaled beyond 1, switch storage_uri to a shared Redis instance, or the
# limits will be tracked separately per process and under-enforce.
limiter = Limiter(key_func=get_remote_address, default_limits=[])

def create_app():
    app = Flask(__name__)

    # Configuration
    basedir = os.path.abspath(os.path.dirname(os.path.dirname(__file__)))
    db_path = os.path.join(basedir, 'police.db')
    database_url = os.environ.get('DATABASE_URL', f'sqlite:///{db_path}')
    # Render fournit parfois "postgres://" (ancien format) — SQLAlchemy veut "postgresql://"
    if database_url.startswith('postgres://'):
        database_url = database_url.replace('postgres://', 'postgresql://', 1)
    app.config['SQLALCHEMY_DATABASE_URI'] = database_url
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
        'pool_pre_ping': True,
        'pool_recycle': 280,
    }
    app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'dev-secret-key-change-in-production')
    # JWT configuration (used by mobile app)
    app.config['JWT_SECRET_KEY'] = os.environ.get('JWT_SECRET_KEY', 'dev-jwt-secret-change')
    app.config['JWT_ACCESS_TOKEN_EXPIRES'] = False
    # Upload folder: persistent disk on Render (/data), local static folder in dev
    _default_upload = os.path.join(os.path.dirname(__file__), 'static', 'uploads')
    app.config['UPLOAD_FOLDER'] = os.environ.get('UPLOAD_FOLDER', _default_upload)

    # Initialiser la base de données
    db.init_app(app)
    
    # Initialiser Flask-Migrate
    migrate = Migrate(app, db)

    # Initialiser Flask-Login
    login_manager.init_app(app)
    login_manager.login_view = 'auth.login'

    # Enregistrer les blueprints
    from app.routes import main_bp, vehicle_bp
    from app.api import api_bp
    from app.auth import auth_bp
    from app.citizen_auth import citizen_auth_bp
    from app.mobile_pay import mobile_pay_bp
    from app.smart_tech import smart_tech_bp
    app.register_blueprint(main_bp)
    app.register_blueprint(vehicle_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(citizen_auth_bp)
    app.register_blueprint(mobile_pay_bp)
    app.register_blueprint(smart_tech_bp)

    # CORS: restrict to known app origins. Native mobile HTTP clients (axios in
    # mobile/ and mobile-citizen/) aren't subject to CORS at all — this only
    # gates browser-based JS running on some other domain from calling the API.
    _allowed_origins = [o.strip() for o in os.environ.get(
        'CORS_ALLOWED_ORIGINS', 'https://brigade-mobile.onrender.com'
    ).split(',') if o.strip()]
    if os.environ.get('FLASK_ENV') != 'production':
        _allowed_origins += ['http://localhost:5001', 'http://127.0.0.1:5001']
    CORS(app, resources={r"/api/*": {"origins": _allowed_origins}})

    # Rate limiting on auth-sensitive endpoints (see app/auth.py, app/citizen_auth.py)
    limiter.init_app(app)

    # Initialize JWT
    jwt = JWTManager()
    jwt.init_app(app)

    @jwt.token_in_blocklist_loader
    def is_token_revoked(jwt_header, jwt_payload):
        """Revoke tokens whose session_version no longer matches the user record.
        Mobile tokens are validated against the VehicleOwner session_version so a
        new login on another phone invalidates the previous one."""
        try:
            from flask import g
            # Check if this is a mobile/citizen token.
            # Can be in jwt_payload directly or inside 'sub'
            vehicle_id = jwt_payload.get('vehicle_id')
            if not vehicle_id and isinstance(jwt_payload.get('sub'), dict):
                vehicle_id = jwt_payload.get('sub', {}).get('vehicle_id')

            if vehicle_id:
                from app.models import VehicleOwner

                owner = VehicleOwner.query.filter_by(vehicle_id=int(vehicle_id)).first()
                if not owner or not owner.is_verified:
                    print(f"⚠️  Mobile token rejected: owner missing or unverified for vehicle_id={vehicle_id}")
                    return True

                token_session_version = jwt_payload.get('session_version')
                token_device_id = jwt_payload.get('device_id')
                if token_session_version is None:
                    print(f"⚠️  No session_version in mobile token for vehicle_id={vehicle_id}")
                    return True

                # Only enforce device_id when the owner has one stored.
                # Owners created before OTP login have device_id=None — don't reject their tokens.
                if owner.current_device_id:
                    if not token_device_id or str(owner.current_device_id) != str(token_device_id):
                        print(f"⚠️  Mobile device mismatch for vehicle_id={vehicle_id}")
                        g.jwt_revoke_reason = 'session_revoked'
                        return True

                result = int(token_session_version) != int(getattr(owner, 'session_version', 0))
                if result:
                    print(f"⚠️  Mobile session version mismatch for vehicle_id={vehicle_id}")
                    g.jwt_revoke_reason = 'session_revoked'
                return result

            # This is a web/user token
            uid = jwt_payload.get('sub')

            # If 'sub' is a dict (old format), extract uid from it
            if isinstance(uid, dict):
                uid = uid.get('id') or uid.get('user_id')

            if not uid:
                print(f"⚠️  No uid or vehicle_id in token")
                return True

            from app.models import User
            user = User.query.get(int(uid))
            if not user or not user.is_active:
                print(f"⚠️  User not found or inactive for uid={uid}")
                return True

            token_session_version = jwt_payload.get('session_version')
            if token_session_version is None:
                # Old tokens without session_version are considered invalid.
                print(f"⚠️  No session_version in token for uid={uid}")
                return True

            result = int(token_session_version) != int(getattr(user, 'session_version', 0))
            if result:
                print(f"⚠️  Session version mismatch for uid={uid}")
            return result
        except Exception as e:
            print(f"❌ JWT revocation check failed: {e}")
            import traceback
            traceback.print_exc()
            return True

    @jwt.revoked_token_loader
    def revoked_token_callback(jwt_header, jwt_payload):
        from flask import g
        if getattr(g, 'jwt_revoke_reason', None) == 'session_revoked':
            return jsonify({'error': 'session_revoked'}), 401
        return jsonify({'error': 'Session expired. Please login again.'}), 401

    @jwt.expired_token_loader
    def expired_token_callback(jwt_header, jwt_payload):
        return jsonify({'error': 'Session expired. Please login again.'}), 401

    @jwt.invalid_token_loader
    def invalid_token_callback(reason):
        print(f"❌ JWT Invalid token: {reason}")
        return jsonify({'error': 'Invalid token'}), 401

    @jwt.unauthorized_loader
    def missing_token_callback(reason):
        print(f"❌ JWT Missing token: {reason}")
        return jsonify({'error': 'Missing token'}), 401

    # Error handlers
    @app.errorhandler(403)
    def forbidden(error):
        from flask import render_template
        return render_template('unauthorized.html'), 403

    @app.errorhandler(401)
    def unauthorized(error):
        from flask import render_template
        return render_template('unauthorized.html'), 401

    # Skip scheduler initialization during Flask CLI invocations (e.g. flask db)
    # to avoid side effects while migration commands load the app multiple times.
    # On Render with auto-scale, only instance 0 runs the scheduler to avoid duplicate
    # jobs across instances; _acquire_scheduler_lock() does the same within a single
    # instance when Gunicorn runs more than one worker process.
    _render_instance = os.environ.get('RENDER_INSTANCE_ID', '0')
    if (not os.environ.get('FLASK_RUN_FROM_CLI') and _render_instance == '0'
            and _acquire_scheduler_lock()):
        # Initialize scheduler only once.
        if not scheduler.running:
            scheduler.start()

        # Set app instance for background tasks
        from app.tasks import set_app as tasks_set_app
        tasks_set_app(app)

        # Add the exoneration task to run every hour
        from app.tasks import process_exonerated_fines, regenerate_phone_qr_codes, check_vehicle_qr_code_expiry, send_expiry_notifications, apply_fine_weekly_escalation, apply_license_fine_weekly_escalation, send_technical_inspection_appointment_reminders
        scheduler.add_job(
            func=process_exonerated_fines,
            trigger=IntervalTrigger(hours=1),
            id='process_exonerated_fines',
            name='Process exonerated fines after 24 hours',
            replace_existing=True
        )

        # Add the phone QR code regeneration task to run daily at 01:00 AM
        scheduler.add_job(
            func=regenerate_phone_qr_codes,
            trigger=CronTrigger(hour=1, minute=0),
            id='regenerate_phone_qr_codes',
            name='Regenerate phone QR codes daily at 01:00 AM',
            replace_existing=True
        )

        # Add the vehicle QR code expiry check task to run daily at 02:00 AM
        scheduler.add_job(
            func=check_vehicle_qr_code_expiry,
            trigger=CronTrigger(hour=2, minute=0),
            id='check_vehicle_qr_code_expiry',
            name='Check vehicle QR code expiry and mark as inactive daily at 02:00 AM',
            replace_existing=True
        )

        # Send push notifications for vignette/insurance expiry daily at 08:00 AM
        scheduler.add_job(
            func=send_expiry_notifications,
            trigger=CronTrigger(hour=8, minute=0),
            id='send_expiry_notifications',
            name='Send vignette and insurance expiry push notifications daily at 08:00 AM',
            replace_existing=True
        )

        # Apply weekly fine-category price escalation to unpaid fines daily at 09:00 AM
        scheduler.add_job(
            func=apply_fine_weekly_escalation,
            trigger=CronTrigger(hour=9, minute=0),
            id='apply_fine_weekly_escalation',
            name='Apply weekly category-based price escalation to unpaid fines daily at 09:00 AM',
            replace_existing=True
        )

        # Apply weekly category-based price escalation to unpaid license fines daily at 09:00 AM
        scheduler.add_job(
            func=apply_license_fine_weekly_escalation,
            trigger=CronTrigger(hour=9, minute=0),
            id='apply_license_fine_weekly_escalation',
            name='Apply weekly category-based price escalation to unpaid license fines daily at 09:00 AM',
            replace_existing=True
        )

        # Send a push reminder 2 hours before a confirmed technical-inspection appointment
        scheduler.add_job(
            func=send_technical_inspection_appointment_reminders,
            trigger=IntervalTrigger(minutes=10),
            id='send_technical_inspection_appointment_reminders',
            name='Send technical inspection appointment reminders 2 hours before',
            replace_existing=True
        )

    # Créer les tables et s'assurer que l'admin existe
    with app.app_context():
        # Si license_dossiers.nom est NOT NULL (ancienne version), on recrée la table proprement
        try:
            if str(app.config.get('SQLALCHEMY_DATABASE_URI', '')).startswith('sqlite'):
                from sqlalchemy import text as _text
                with db.engine.connect() as _conn:
                    _tbl = _conn.execute(_text(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name='license_dossiers'"
                    )).first()
                    if _tbl:
                        _cols = {row[1]: row[3] for row in _conn.execute(_text("PRAGMA table_info(license_dossiers)")).fetchall()}
                        if _cols.get('nom', 0) == 1:
                            _conn.execute(_text("DROP TABLE license_dossiers"))
                            logger.info("Dropped license_dossiers (nom was NOT NULL) — will recreate")
        except Exception as _e:
            logger.warning(f"Could not check/drop license_dossiers: {_e}")

        db.create_all()

        # Indexes added after the tables already existed in production —
        # `CREATE INDEX IF NOT EXISTS` is valid on both SQLite and Postgres, so
        # this runs once regardless of engine instead of being duplicated in
        # the dialect-specific blocks below. These back the most frequently
        # polled endpoint in the app (/api/sidebar/pending-counts, every 90s
        # per open session), which filters each of these tables by `status`.
        try:
            with db.engine.begin() as conn:
                for stmt in [
                    "CREATE INDEX IF NOT EXISTS ix_photo_submissions_status ON photo_submissions (status)",
                    "CREATE INDEX IF NOT EXISTS ix_vehicle_transfers_status ON vehicle_transfers (status)",
                    "CREATE INDEX IF NOT EXISTS ix_license_edit_requests_status ON license_edit_requests (status)",
                    "CREATE INDEX IF NOT EXISTS ix_vehicle_edit_requests_status ON vehicle_edit_requests (status)",
                    "CREATE INDEX IF NOT EXISTS ix_technical_inspections_status ON technical_inspections (status)",
                    "CREATE INDEX IF NOT EXISTS ix_license_dossiers_status ON license_dossiers (status)",
                ]:
                    conn.execute(text(stmt))
            logger.info("Ensured status-column indexes exist (sidebar pending-counts)")
        except Exception as _idx_e:
            logger.warning(f"Could not ensure status indexes: {_idx_e}")

        # SQLite compatibility guard:
        # `create_all()` does not alter existing tables, so older databases may
        # miss newly added columns (e.g. users.session_version).
        try:
            if str(app.config.get('SQLALCHEMY_DATABASE_URI', '')).startswith('sqlite'):
                with db.engine.begin() as conn:
                    users_table_exists = conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table' AND name='users'")
                    ).first() is not None

                    if users_table_exists:
                        existing_columns = {
                            row[1] for row in conn.execute(text("PRAGMA table_info(users)")).fetchall()
                        }
                        if 'session_version' not in existing_columns:
                            conn.execute(
                                text("ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0")
                            )
                            logger.info("Added missing users.session_version column for SQLite compatibility")
                        if 'dgrtr_type' not in existing_columns:
                            conn.execute(
                                text("ALTER TABLE users ADD COLUMN dgrtr_type VARCHAR(30)")
                            )
                            logger.info("Added missing users.dgrtr_type column for SQLite compatibility")
                        if 'web_access_enabled' not in existing_columns:
                            conn.execute(
                                text("ALTER TABLE users ADD COLUMN web_access_enabled BOOLEAN NOT NULL DEFAULT 1")
                            )
                            logger.info("Added missing users.web_access_enabled column for SQLite compatibility")
                        if 'mm_sections' not in existing_columns:
                            conn.execute(
                                text("ALTER TABLE users ADD COLUMN mm_sections TEXT")
                            )
                            logger.info("Added missing users.mm_sections column for SQLite compatibility")

                    vehicle_owners_table_exists = conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table' AND name='vehicle_owners'")
                    ).first() is not None

                    if vehicle_owners_table_exists:
                        vehicle_owner_columns = {
                            row[1] for row in conn.execute(text("PRAGMA table_info(vehicle_owners)")).fetchall()
                        }
                        if 'session_version' not in vehicle_owner_columns:
                            conn.execute(
                                text("ALTER TABLE vehicle_owners ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0")
                            )
                            logger.info("Added missing vehicle_owners.session_version column for SQLite compatibility")
                        if 'current_device_id' not in vehicle_owner_columns:
                            conn.execute(
                                text("ALTER TABLE vehicle_owners ADD COLUMN current_device_id VARCHAR(128)")
                            )
                            logger.info("Added missing vehicle_owners.current_device_id column for SQLite compatibility")
                        if 'expo_push_token' not in vehicle_owner_columns:
                            conn.execute(
                                text("ALTER TABLE vehicle_owners ADD COLUMN expo_push_token VARCHAR(255)")
                            )
                            logger.info("Added missing vehicle_owners.expo_push_token column for SQLite compatibility")

                    vehicles_table_exists = conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table' AND name='vehicles'")
                    ).first() is not None

                    if vehicles_table_exists:
                        vehicle_columns = {
                            row[1] for row in conn.execute(text("PRAGMA table_info(vehicles)" )).fetchall()
                        }
                        # Patch fines table
                        fines_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='fines'")
                        ).first() is not None
                        if fines_table_exists:
                            fine_columns = {row[1] for row in conn.execute(text("PRAGMA table_info(fines)")).fetchall()}
                            if 'base_amount' not in fine_columns:
                                conn.execute(text("ALTER TABLE fines ADD COLUMN base_amount NUMERIC(10,2)"))
                                conn.execute(text("UPDATE fines SET base_amount = amount WHERE base_amount IS NULL"))
                                logger.info("Added fines.base_amount column and backfilled from amount")
                            if 'photo_filename' not in fine_columns:
                                conn.execute(text("ALTER TABLE fines ADD COLUMN photo_filename VARCHAR(255)"))
                                logger.info("Added fines.photo_filename column")
                            if 'fine_type_id' not in fine_columns:
                                conn.execute(text("ALTER TABLE fines ADD COLUMN fine_type_id INTEGER REFERENCES fine_types(id)"))
                                logger.info("Added fines.fine_type_id column")

                        # Patch fine_types table (icon shown in web + mobile app; category_id for the
                        # weekly-escalation price-range system replacing the old fixed amount)
                        fine_types_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='fine_types'")
                        ).first() is not None
                        if fine_types_table_exists:
                            fine_type_columns = {row[1] for row in conn.execute(text("PRAGMA table_info(fine_types)")).fetchall()}
                            if 'icon' not in fine_type_columns:
                                conn.execute(text("ALTER TABLE fine_types ADD COLUMN icon VARCHAR(10)"))
                                logger.info("Added fine_types.icon column")
                            if 'category_id' not in fine_type_columns:
                                conn.execute(text("ALTER TABLE fine_types ADD COLUMN category_id INTEGER REFERENCES fine_categories(id)"))
                                logger.info("Added fine_types.category_id column")
                            if 'visible_mobile' not in fine_type_columns:
                                conn.execute(text("ALTER TABLE fine_types ADD COLUMN visible_mobile BOOLEAN NOT NULL DEFAULT 1"))
                                logger.info("Added fine_types.visible_mobile column")
                            if 'amount' in fine_type_columns:
                                # SQLite can't drop a NOT NULL column in place — rebuild the table
                                # without it (superseded by category_id's min/max price range).
                                conn.execute(text("""
                                    CREATE TABLE fine_types_new (
                                        id INTEGER PRIMARY KEY,
                                        code VARCHAR(50) UNIQUE,
                                        label VARCHAR(150) NOT NULL,
                                        category_id INTEGER REFERENCES fine_categories(id),
                                        article_id INTEGER REFERENCES fine_articles(id),
                                        icon VARCHAR(10),
                                        visible_mobile BOOLEAN NOT NULL DEFAULT 1,
                                        created_at DATETIME NOT NULL
                                    )
                                """))
                                conn.execute(text("""
                                    INSERT INTO fine_types_new (id, code, label, category_id, article_id, icon, visible_mobile, created_at)
                                    SELECT id, code, label, category_id, article_id, icon, visible_mobile, created_at FROM fine_types
                                """))
                                conn.execute(text("DROP TABLE fine_types"))
                                conn.execute(text("ALTER TABLE fine_types_new RENAME TO fine_types"))
                                logger.info("Rebuilt fine_types table without the legacy NOT NULL amount column")

                        # Patch fine_categories table (per-category weekly escalation increment)
                        fine_categories_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='fine_categories'")
                        ).first() is not None
                        if fine_categories_table_exists:
                            fine_category_columns = {row[1] for row in conn.execute(text("PRAGMA table_info(fine_categories)")).fetchall()}
                            if 'weekly_increment' not in fine_category_columns:
                                conn.execute(text("ALTER TABLE fine_categories ADD COLUMN weekly_increment NUMERIC(10,2) NOT NULL DEFAULT 5000"))
                                logger.info("Added fine_categories.weekly_increment column")

                        # Patch point_reduction_reasons table (icon shown in licenses settings)
                        reasons_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='point_reduction_reasons'")
                        ).first() is not None
                        if reasons_table_exists:
                            reason_columns = {row[1] for row in conn.execute(text("PRAGMA table_info(point_reduction_reasons)")).fetchall()}
                            if 'icon' not in reason_columns:
                                conn.execute(text("ALTER TABLE point_reduction_reasons ADD COLUMN icon VARCHAR(10)"))
                                logger.info("Added point_reduction_reasons.icon column")
                            if 'category_id' not in reason_columns:
                                conn.execute(text("ALTER TABLE point_reduction_reasons ADD COLUMN category_id INTEGER REFERENCES point_reduction_categories(id)"))
                                logger.info("Added point_reduction_reasons.category_id column")

                        # Patch license_fines table (link back to the point-reduction history
                        # row that created it, so a reclamation can cancel/update the fine too)
                        license_fines_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='license_fines'")
                        ).first() is not None
                        if license_fines_table_exists:
                            lf_columns = {row[1] for row in conn.execute(text("PRAGMA table_info(license_fines)")).fetchall()}
                            if 'history_id' not in lf_columns:
                                conn.execute(text("ALTER TABLE license_fines ADD COLUMN history_id INTEGER REFERENCES point_reduction_history(id)"))
                                logger.info("Added license_fines.history_id column")

                        # Patch payments table
                        payments_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='payments'")
                        ).first() is not None
                        if payments_table_exists:
                            payment_columns = {row[1] for row in conn.execute(text("PRAGMA table_info(payments)")).fetchall()}
                            if 'destination_phone' not in payment_columns:
                                conn.execute(text("ALTER TABLE payments ADD COLUMN destination_phone VARCHAR(20)"))
                                logger.info("Added missing payments.destination_phone column")
                            if 'confirm_token' not in payment_columns:
                                conn.execute(text("ALTER TABLE payments ADD COLUMN confirm_token VARCHAR(64)"))
                                logger.info("Added missing payments.confirm_token column")

                        # Patch technical_inspection_appointments table (payment channel tracking)
                        vt_appt_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='technical_inspection_appointments'")
                        ).first() is not None
                        if vt_appt_table_exists:
                            vt_appt_columns = {row[1] for row in conn.execute(text("PRAGMA table_info(technical_inspection_appointments)")).fetchall()}
                            if 'channel' not in vt_appt_columns:
                                conn.execute(text("ALTER TABLE technical_inspection_appointments ADD COLUMN channel VARCHAR(20) DEFAULT 'app_citoyen'"))
                                logger.info("Added missing technical_inspection_appointments.channel column")
                            if 'recorded_by' not in vt_appt_columns:
                                conn.execute(text("ALTER TABLE technical_inspection_appointments ADD COLUMN recorded_by VARCHAR(100)"))
                                logger.info("Added missing technical_inspection_appointments.recorded_by column")
                            if 'reminder_sent' not in vt_appt_columns:
                                conn.execute(text("ALTER TABLE technical_inspection_appointments ADD COLUMN reminder_sent BOOLEAN NOT NULL DEFAULT 0"))
                                logger.info("Added missing technical_inspection_appointments.reminder_sent column")
                            if 'duration_months' not in vt_appt_columns:
                                conn.execute(text("ALTER TABLE technical_inspection_appointments ADD COLUMN duration_months INTEGER"))
                                logger.info("Added missing technical_inspection_appointments.duration_months column")

                        # Patch technical_inspections table (SmartTech print validation)
                        vt_insp_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='technical_inspections'")
                        ).first() is not None
                        if vt_insp_table_exists:
                            vt_insp_columns = {row[1] for row in conn.execute(text("PRAGMA table_info(technical_inspections)")).fetchall()}
                            if 'smarttech_print_validated' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN smarttech_print_validated BOOLEAN NOT NULL DEFAULT 0"))
                                logger.info("Added missing technical_inspections.smarttech_print_validated column")
                            if 'smarttech_validated_at' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN smarttech_validated_at DATETIME"))
                                logger.info("Added missing technical_inspections.smarttech_validated_at column")
                            if 'smarttech_validated_by' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN smarttech_validated_by VARCHAR(100)"))
                                logger.info("Added missing technical_inspections.smarttech_validated_by column")
                            if 'payment_status' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN payment_status VARCHAR(20) NOT NULL DEFAULT 'unpaid'"))
                                logger.info("Added missing technical_inspections.payment_status column")
                            if 'price_kmf' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN price_kmf NUMERIC(10,2)"))
                                logger.info("Added missing technical_inspections.price_kmf column")
                            if 'payment_channel' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN payment_channel VARCHAR(20)"))
                                logger.info("Added missing technical_inspections.payment_channel column")
                            if 'paid_by' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN paid_by VARCHAR(100)"))
                                logger.info("Added missing technical_inspections.paid_by column")
                            if 'paid_at' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN paid_at DATETIME"))
                                logger.info("Added missing technical_inspections.paid_at column")
                            if 'inspector_name' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN inspector_name VARCHAR(150)"))
                                logger.info("Added missing technical_inspections.inspector_name column")
                            if 'duration_months' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN duration_months INTEGER"))
                                logger.info("Added missing technical_inspections.duration_months column")
                            if 'attestation_printed_at' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN attestation_printed_at DATETIME"))
                                logger.info("Added missing technical_inspections.attestation_printed_at column")
                            if 'attestation_printed_by' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN attestation_printed_by VARCHAR(100)"))
                                logger.info("Added missing technical_inspections.attestation_printed_by column")
                            if 'qr_renewed_at' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN qr_renewed_at DATETIME"))
                                logger.info("Added missing technical_inspections.qr_renewed_at column")
                            if 'qr_renewal_amount' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN qr_renewal_amount NUMERIC(10,2)"))
                                logger.info("Added missing technical_inspections.qr_renewal_amount column")
                            if 'auto_approved' not in vt_insp_columns:
                                conn.execute(text("ALTER TABLE technical_inspections ADD COLUMN auto_approved BOOLEAN NOT NULL DEFAULT 0"))
                                logger.info("Added missing technical_inspections.auto_approved column")

                        # Patch technical_inspection_drafts table (pre-report payment)
                        vt_draft_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='technical_inspection_drafts'")
                        ).first() is not None
                        if vt_draft_table_exists:
                            vt_draft_columns = {row[1] for row in conn.execute(text("PRAGMA table_info(technical_inspection_drafts)")).fetchall()}
                            if 'payment_status' not in vt_draft_columns:
                                conn.execute(text("ALTER TABLE technical_inspection_drafts ADD COLUMN payment_status VARCHAR(20) NOT NULL DEFAULT 'unpaid'"))
                                logger.info("Added missing technical_inspection_drafts.payment_status column")
                            if 'price_kmf' not in vt_draft_columns:
                                conn.execute(text("ALTER TABLE technical_inspection_drafts ADD COLUMN price_kmf NUMERIC(10,2)"))
                                logger.info("Added missing technical_inspection_drafts.price_kmf column")
                            if 'payment_channel' not in vt_draft_columns:
                                conn.execute(text("ALTER TABLE technical_inspection_drafts ADD COLUMN payment_channel VARCHAR(20)"))
                                logger.info("Added missing technical_inspection_drafts.payment_channel column")
                            if 'paid_by' not in vt_draft_columns:
                                conn.execute(text("ALTER TABLE technical_inspection_drafts ADD COLUMN paid_by VARCHAR(100)"))
                                logger.info("Added missing technical_inspection_drafts.paid_by column")
                            if 'paid_at' not in vt_draft_columns:
                                conn.execute(text("ALTER TABLE technical_inspection_drafts ADD COLUMN paid_at DATETIME"))
                                logger.info("Added missing technical_inspection_drafts.paid_at column")
                            if 'duration_months' not in vt_draft_columns:
                                conn.execute(text("ALTER TABLE technical_inspection_drafts ADD COLUMN duration_months INTEGER"))
                                logger.info("Added missing technical_inspection_drafts.duration_months column")

                        # Patch technical_inspection_rates table (validity duration alongside price)
                        vt_rate_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='technical_inspection_rates'")
                        ).first() is not None
                        if vt_rate_table_exists:
                            vt_rate_columns = {row[1] for row in conn.execute(text("PRAGMA table_info(technical_inspection_rates)")).fetchall()}
                            if 'duration_months' not in vt_rate_columns:
                                conn.execute(text("ALTER TABLE technical_inspection_rates ADD COLUMN duration_months INTEGER NOT NULL DEFAULT 12"))
                                logger.info("Added missing technical_inspection_rates.duration_months column")

                        # Patch vehicle_warnings table (officer resolution tracking)
                        veh_warn_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='vehicle_warnings'")
                        ).first() is not None
                        if veh_warn_table_exists:
                            veh_warn_columns = {row[1] for row in conn.execute(text("PRAGMA table_info(vehicle_warnings)")).fetchall()}
                            if 'resolved_by' not in veh_warn_columns:
                                conn.execute(text("ALTER TABLE vehicle_warnings ADD COLUMN resolved_by VARCHAR(100)"))
                                logger.info("Added missing vehicle_warnings.resolved_by column")
                            if 'resolved_at' not in veh_warn_columns:
                                conn.execute(text("ALTER TABLE vehicle_warnings ADD COLUMN resolved_at DATETIME"))
                                logger.info("Added missing vehicle_warnings.resolved_at column")
                            if 'resolution_note' not in veh_warn_columns:
                                conn.execute(text("ALTER TABLE vehicle_warnings ADD COLUMN resolution_note TEXT"))
                                logger.info("Added missing vehicle_warnings.resolution_note column")
                            if 'resolution_photo_filename' not in veh_warn_columns:
                                conn.execute(text("ALTER TABLE vehicle_warnings ADD COLUMN resolution_photo_filename VARCHAR(255)"))
                                logger.info("Added missing vehicle_warnings.resolution_photo_filename column")
                            if 'repair_submitted_by' not in veh_warn_columns:
                                conn.execute(text("ALTER TABLE vehicle_warnings ADD COLUMN repair_submitted_by VARCHAR(100)"))
                                logger.info("Added missing vehicle_warnings.repair_submitted_by column")
                            if 'repair_submitted_at' not in veh_warn_columns:
                                conn.execute(text("ALTER TABLE vehicle_warnings ADD COLUMN repair_submitted_at DATETIME"))
                                logger.info("Added missing vehicle_warnings.repair_submitted_at column")

                        # Patch huri_destination_settings table (per-field update tracking)
                        huri_dest_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='huri_destination_settings'")
                        ).first() is not None
                        if huri_dest_table_exists:
                            huri_dest_columns = {row[1] for row in conn.execute(text("PRAGMA table_info(huri_destination_settings)")).fetchall()}
                            huri_dest_column_definitions = {
                                'fine_phone_updated_at': "ALTER TABLE huri_destination_settings ADD COLUMN fine_phone_updated_at DATETIME",
                                'fine_phone_updated_by': "ALTER TABLE huri_destination_settings ADD COLUMN fine_phone_updated_by VARCHAR(80)",
                                'vignette_phone_updated_at': "ALTER TABLE huri_destination_settings ADD COLUMN vignette_phone_updated_at DATETIME",
                                'vignette_phone_updated_by': "ALTER TABLE huri_destination_settings ADD COLUMN vignette_phone_updated_by VARCHAR(80)",
                                'qr_renewal_phone_updated_at': "ALTER TABLE huri_destination_settings ADD COLUMN qr_renewal_phone_updated_at DATETIME",
                                'qr_renewal_phone_updated_by': "ALTER TABLE huri_destination_settings ADD COLUMN qr_renewal_phone_updated_by VARCHAR(80)",
                                'carte_grise_phone': "ALTER TABLE huri_destination_settings ADD COLUMN carte_grise_phone VARCHAR(20)",
                                'carte_grise_phone_updated_at': "ALTER TABLE huri_destination_settings ADD COLUMN carte_grise_phone_updated_at DATETIME",
                                'carte_grise_phone_updated_by': "ALTER TABLE huri_destination_settings ADD COLUMN carte_grise_phone_updated_by VARCHAR(80)",
                                'permis_phone': "ALTER TABLE huri_destination_settings ADD COLUMN permis_phone VARCHAR(20)",
                                'permis_phone_updated_at': "ALTER TABLE huri_destination_settings ADD COLUMN permis_phone_updated_at DATETIME",
                                'permis_phone_updated_by': "ALTER TABLE huri_destination_settings ADD COLUMN permis_phone_updated_by VARCHAR(80)",
                                'visite_technique_phone': "ALTER TABLE huri_destination_settings ADD COLUMN visite_technique_phone VARCHAR(20)",
                                'visite_technique_phone_updated_at': "ALTER TABLE huri_destination_settings ADD COLUMN visite_technique_phone_updated_at DATETIME",
                                'visite_technique_phone_updated_by': "ALTER TABLE huri_destination_settings ADD COLUMN visite_technique_phone_updated_by VARCHAR(80)",
                            }
                            for column_name, alter_sql in huri_dest_column_definitions.items():
                                if column_name not in huri_dest_columns:
                                    conn.execute(text(alter_sql))
                                    logger.info(f"Added missing huri_destination_settings.{column_name} column")

                        vehicle_column_definitions = {
                            'track_token': "ALTER TABLE vehicles ADD COLUMN track_token VARCHAR(36)",
                            'vignette_payment_approved': "ALTER TABLE vehicles ADD COLUMN vignette_payment_approved BOOLEAN NOT NULL DEFAULT 0",
                            'vignette_payment_approved_at': "ALTER TABLE vehicles ADD COLUMN vignette_payment_approved_at DATETIME",
                            'vignette_payment_approved_by': "ALTER TABLE vehicles ADD COLUMN vignette_payment_approved_by VARCHAR(80)",
                            'vignette_payment_method': "ALTER TABLE vehicles ADD COLUMN vignette_payment_method VARCHAR(50)",
                            'vignette_payment_requested_at': "ALTER TABLE vehicles ADD COLUMN vignette_payment_requested_at DATETIME",
                            'vignette_payment_requested_by': "ALTER TABLE vehicles ADD COLUMN vignette_payment_requested_by VARCHAR(80)",
                            'vignette_payment_requested_expiry': "ALTER TABLE vehicles ADD COLUMN vignette_payment_requested_expiry DATETIME",
                            'vignette_last_paid_at': "ALTER TABLE vehicles ADD COLUMN vignette_last_paid_at DATETIME",
                            'vignette_last_paid_by': "ALTER TABLE vehicles ADD COLUMN vignette_last_paid_by VARCHAR(150)",
                            'vignette_last_paid_vignette_amount': "ALTER TABLE vehicles ADD COLUMN vignette_last_paid_vignette_amount FLOAT NOT NULL DEFAULT 0.0",
                            'vignette_last_paid_penalty_amount': "ALTER TABLE vehicles ADD COLUMN vignette_last_paid_penalty_amount FLOAT NOT NULL DEFAULT 0.0",
                            'vignette_last_paid_fines_amount': "ALTER TABLE vehicles ADD COLUMN vignette_last_paid_fines_amount FLOAT NOT NULL DEFAULT 0.0",
                            'vignette_last_paid_qr_amount': "ALTER TABLE vehicles ADD COLUMN vignette_last_paid_qr_amount FLOAT NOT NULL DEFAULT 0.0",
                            'vignette_last_paid_total_amount': "ALTER TABLE vehicles ADD COLUMN vignette_last_paid_total_amount FLOAT NOT NULL DEFAULT 0.0",
                            'created_by': "ALTER TABLE vehicles ADD COLUMN created_by VARCHAR(80)",
                            'qr_renewed_by': "ALTER TABLE vehicles ADD COLUMN qr_renewed_by VARCHAR(80)",
                            'work_zone': "ALTER TABLE vehicles ADD COLUMN work_zone VARCHAR(100)",
                            'qr_pending_approval': "ALTER TABLE vehicles ADD COLUMN qr_pending_approval BOOLEAN NOT NULL DEFAULT 0",
                            'nombre_chevaux': "ALTER TABLE vehicles ADD COLUMN nombre_chevaux INTEGER",
                        }
                        for column_name, alter_sql in vehicle_column_definitions.items():
                            if column_name not in vehicle_columns:
                                conn.execute(text(alter_sql))
                                logger.info(f"Added missing vehicles.{column_name} column for SQLite compatibility")

                        # Backfill track_token for vehicles that have NULL (created before the column existed)
                        if 'track_token' in vehicle_columns or 'track_token' not in vehicle_columns:
                            import uuid as _uuid
                            null_tokens = conn.execute(
                                text("SELECT id FROM vehicles WHERE track_token IS NULL OR track_token = ''")
                            ).fetchall()
                            for (vid,) in null_tokens:
                                conn.execute(
                                    text("UPDATE vehicles SET track_token = :token WHERE id = :id"),
                                    {'token': str(_uuid.uuid4()), 'id': vid}
                                )
                            if null_tokens:
                                logger.info(f"Backfilled track_token for {len(null_tokens)} vehicle(s)")
                    via_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(vehicle_insurance_assignments)")).fetchall()}
                    if 'driver_license_numbers' not in via_cols:
                        conn.execute(text("ALTER TABLE vehicle_insurance_assignments ADD COLUMN driver_license_numbers TEXT"))
                        logger.info("Added missing vehicle_insurance_assignments.driver_license_numbers column")

                    ia_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(insurance_accounts)")).fetchall()}
                    if 'attestation_template' not in ia_cols:
                        conn.execute(text("ALTER TABLE insurance_accounts ADD COLUMN attestation_template TEXT"))
                        logger.info("Added missing insurance_accounts.attestation_template column")

                    st_subs_exists = conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table' AND name='st_subscriptions'")
                    ).first() is not None
                    if st_subs_exists:
                        sub_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(st_subscriptions)")).fetchall()}
                        st_sub_col_defs = {
                            'payment_mode': "ALTER TABLE st_subscriptions ADD COLUMN payment_mode VARCHAR(20) NOT NULL DEFAULT 'manuel'",
                            'last_paid_at': "ALTER TABLE st_subscriptions ADD COLUMN last_paid_at DATETIME",
                            'last_paid_by': "ALTER TABLE st_subscriptions ADD COLUMN last_paid_by VARCHAR(80)",
                            'phone_id':     "ALTER TABLE st_subscriptions ADD COLUMN phone_id INTEGER",
                            'start_date':   "ALTER TABLE st_subscriptions ADD COLUMN start_date DATE",
                            'employee_id':  "ALTER TABLE st_subscriptions ADD COLUMN employee_id INTEGER REFERENCES st_employees(id)",
                        }
                        for col, sql in st_sub_col_defs.items():
                            if col not in sub_cols:
                                conn.execute(text(sql))
                                logger.info(f"Added missing st_subscriptions.{col} column")

                    st_exp_exists = conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table' AND name='st_expenses'")
                    ).first() is not None
                    if not st_exp_exists:
                        conn.execute(text(
                            "CREATE TABLE IF NOT EXISTS st_expenses ("
                            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                            "description VARCHAR(200) NOT NULL,"
                            "category VARCHAR(80) NOT NULL,"
                            "amount FLOAT NOT NULL DEFAULT 0.0,"
                            "expense_date DATE NOT NULL,"
                            "vendor VARCHAR(120),"
                            "notes TEXT,"
                            "created_at DATETIME NOT NULL,"
                            "created_by VARCHAR(80)"
                            ")"
                        ))
                        logger.info("Created st_expenses table")

                    st_accts_exists = conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table' AND name='smart_tech_accounts'")
                    ).first() is not None
                    if st_accts_exists:
                        acct_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(smart_tech_accounts)")).fetchall()}
                        if 'employee_id' not in acct_cols:
                            conn.execute(text("ALTER TABLE smart_tech_accounts ADD COLUMN employee_id INTEGER REFERENCES st_employees(id)"))
                            conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_smart_tech_accounts_employee_id ON smart_tech_accounts(employee_id) WHERE employee_id IS NOT NULL"))
                            logger.info("Added missing smart_tech_accounts.employee_id column")
                        if 'role' not in acct_cols:
                            conn.execute(text("ALTER TABLE smart_tech_accounts ADD COLUMN role VARCHAR(20) NOT NULL DEFAULT 'admin'"))
                            logger.info("Added missing smart_tech_accounts.role column")

                    st_emp_exists = conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table' AND name='st_employees'")
                    ).first() is not None
                    if not st_emp_exists:
                        conn.execute(text(
                            "CREATE TABLE IF NOT EXISTS st_employees ("
                            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                            "first_name VARCHAR(80) NOT NULL,"
                            "last_name VARCHAR(80) NOT NULL,"
                            "phone VARCHAR(30),"
                            "email VARCHAR(120),"
                            "island VARCHAR(50),"
                            "position VARCHAR(100) NOT NULL,"
                            "salary FLOAT NOT NULL DEFAULT 0.0,"
                            "hire_date DATE,"
                            "status VARCHAR(20) NOT NULL DEFAULT 'actif',"
                            "notes TEXT,"
                            "created_at DATETIME NOT NULL,"
                            "created_by VARCHAR(80)"
                            ")"
                        ))
                        logger.info("Created st_employees table")

                    dl_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(driver_licenses)")).fetchall()}
                    dl_col_defs = {
                        'nationalite':           "ALTER TABLE driver_licenses ADD COLUMN nationalite VARCHAR(100)",
                        'sexe':                  "ALTER TABLE driver_licenses ADD COLUMN sexe VARCHAR(10)",
                        'points':                "ALTER TABLE driver_licenses ADD COLUMN points INTEGER NOT NULL DEFAULT 12",
                        'holder_firstname':      "ALTER TABLE driver_licenses ADD COLUMN holder_firstname VARCHAR(100)",
                        'lieu_naissance':        "ALTER TABLE driver_licenses ADD COLUMN lieu_naissance VARCHAR(150)",
                        'centre_immatriculation':"ALTER TABLE driver_licenses ADD COLUMN centre_immatriculation VARCHAR(150)",
                        'type_permis':           "ALTER TABLE driver_licenses ADD COLUMN type_permis VARCHAR(20) NOT NULL DEFAULT 'permanent'",
                        'registered_phone':           "ALTER TABLE driver_licenses ADD COLUMN registered_phone VARCHAR(20)",
                        'registered_at':              "ALTER TABLE driver_licenses ADD COLUMN registered_at DATETIME",
                        'category_details':           "ALTER TABLE driver_licenses ADD COLUMN category_details TEXT",
                        'smarttech_print_validated':  "ALTER TABLE driver_licenses ADD COLUMN smarttech_print_validated BOOLEAN NOT NULL DEFAULT 0",
                        'smarttech_validated_at':     "ALTER TABLE driver_licenses ADD COLUMN smarttech_validated_at DATETIME",
                        'smarttech_validated_by':     "ALTER TABLE driver_licenses ADD COLUMN smarttech_validated_by VARCHAR(100)",
                        'blood_group':                "ALTER TABLE driver_licenses ADD COLUMN blood_group VARCHAR(10)",
                        'nin':                        "ALTER TABLE driver_licenses ADD COLUMN nin VARCHAR(50)",
                    }
                    for col, sql in dl_col_defs.items():
                        if col not in dl_cols:
                            conn.execute(text(sql))
                            logger.info(f"Added missing driver_licenses.{col} column")

                    ls_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(license_settings)")).fetchall()}
                    if 'directeur_general_name' not in ls_cols:
                        conn.execute(text("ALTER TABLE license_settings ADD COLUMN directeur_general_name VARCHAR(150)"))
                        logger.info("Added missing license_settings.directeur_general_name column")
                    if 'directeur_signature_filename' not in ls_cols:
                        conn.execute(text("ALTER TABLE license_settings ADD COLUMN directeur_signature_filename VARCHAR(255)"))
                        logger.info("Added missing license_settings.directeur_signature_filename column")
                    if 'permanent_validity_years' not in ls_cols:
                        conn.execute(text("ALTER TABLE license_settings ADD COLUMN permanent_validity_years INTEGER NOT NULL DEFAULT 10"))
                        logger.info("Added missing license_settings.permanent_validity_years column")
                    if 'category_validity' not in ls_cols:
                        conn.execute(text("ALTER TABLE license_settings ADD COLUMN category_validity TEXT"))
                        logger.info("Added missing license_settings.category_validity column")
                    if 'renewal_dossier_fee' not in ls_cols:
                        conn.execute(text("ALTER TABLE license_settings ADD COLUMN renewal_dossier_fee FLOAT NOT NULL DEFAULT 0"))
                        logger.info("Added missing license_settings.renewal_dossier_fee column")
                    if 'renewal_license_price' not in ls_cols:
                        conn.execute(text("ALTER TABLE license_settings ADD COLUMN renewal_license_price FLOAT NOT NULL DEFAULT 0"))
                        logger.info("Added missing license_settings.renewal_license_price column")
                    if 'new_dossier_fee' not in ls_cols:
                        conn.execute(text("ALTER TABLE license_settings ADD COLUMN new_dossier_fee FLOAT NOT NULL DEFAULT 0"))
                        logger.info("Added missing license_settings.new_dossier_fee column")
                    if 'new_license_price' not in ls_cols:
                        conn.execute(text("ALTER TABLE license_settings ADD COLUMN new_license_price FLOAT NOT NULL DEFAULT 0"))
                        logger.info("Added missing license_settings.new_license_price column")

                    lpr_exists = conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table' AND name='license_print_requests'")
                    ).first() is not None
                    if lpr_exists:
                        lpr_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(license_print_requests)")).fetchall()}
                        if 'unit_price' not in lpr_cols:
                            conn.execute(text("ALTER TABLE license_print_requests ADD COLUMN unit_price FLOAT NOT NULL DEFAULT 0"))
                            logger.info("Added missing license_print_requests.unit_price column")

                    alerts_table_exists = conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table' AND name='alerts'")
                    ).first() is not None
                    if alerts_table_exists:
                        alert_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(alerts)")).fetchall()}
                        if 'contact_phones' not in alert_cols:
                            conn.execute(text("ALTER TABLE alerts ADD COLUMN contact_phones TEXT"))
                            logger.info("Added missing alerts.contact_phones column")
                        if 'is_pinned' not in alert_cols:
                            conn.execute(text("ALTER TABLE alerts ADD COLUMN is_pinned BOOLEAN NOT NULL DEFAULT 0"))
                            logger.info("Added missing alerts.is_pinned column")

                    # Patch fine_types: add article_id column
                    ft_table_exists = conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table' AND name='fine_types'")
                    ).first() is not None
                    if ft_table_exists:
                        ft_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(fine_types)")).fetchall()}
                        if 'article_id' not in ft_cols:
                            conn.execute(text("ALTER TABLE fine_types ADD COLUMN article_id INTEGER REFERENCES fine_articles(id)"))
                            logger.info("Added fine_types.article_id column")

                    # Patch point_reduction_reasons: add article_id column
                    prr_table_exists = conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table' AND name='point_reduction_reasons'")
                    ).first() is not None
                    if prr_table_exists:
                        prr_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(point_reduction_reasons)")).fetchall()}
                        if 'article_id' not in prr_cols:
                            conn.execute(text("ALTER TABLE point_reduction_reasons ADD COLUMN article_id INTEGER REFERENCES point_reduction_articles(id)"))
                            logger.info("Added point_reduction_reasons.article_id column")

                    # license_dossiers — colonnes ajoutées progressivement
                    ld_table_exists = conn.execute(
                        text("SELECT name FROM sqlite_master WHERE type='table' AND name='license_dossiers'")
                    ).first() is not None
                    if ld_table_exists:
                        ld_cols = {row[1] for row in conn.execute(text("PRAGMA table_info(license_dossiers)")).fetchall()}
                        ld_col_defs = {
                            'nom':                  "ALTER TABLE license_dossiers ADD COLUMN nom VARCHAR(150)",
                            'prenom':               "ALTER TABLE license_dossiers ADD COLUMN prenom VARCHAR(100)",
                            'date_naissance':       "ALTER TABLE license_dossiers ADD COLUMN date_naissance DATE",
                            'telephone':            "ALTER TABLE license_dossiers ADD COLUMN telephone VARCHAR(30)",
                            'country':              "ALTER TABLE license_dossiers ADD COLUMN country VARCHAR(50)",
                            'doc_recu_paiement':      "ALTER TABLE license_dossiers ADD COLUMN doc_recu_paiement BOOLEAN NOT NULL DEFAULT 0",
                            'photo_filename':         "ALTER TABLE license_dossiers ADD COLUMN photo_filename VARCHAR(255)",
                            'final_status':           "ALTER TABLE license_dossiers ADD COLUMN final_status VARCHAR(20) DEFAULT 'actif'",
                            'lieu_naissance':         "ALTER TABLE license_dossiers ADD COLUMN lieu_naissance VARCHAR(150)",
                            'sexe':                   "ALTER TABLE license_dossiers ADD COLUMN sexe VARCHAR(10)",
                            'nationalite':            "ALTER TABLE license_dossiers ADD COLUMN nationalite VARCHAR(100)",
                            'holder_address':         "ALTER TABLE license_dossiers ADD COLUMN holder_address VARCHAR(255)",
                            'license_number_proposed':"ALTER TABLE license_dossiers ADD COLUMN license_number_proposed VARCHAR(50)",
                            'type_permis':            "ALTER TABLE license_dossiers ADD COLUMN type_permis VARCHAR(20)",
                            'issue_date':             "ALTER TABLE license_dossiers ADD COLUMN issue_date DATE",
                            'expiry_date':            "ALTER TABLE license_dossiers ADD COLUMN expiry_date DATE",
                            'centre_immatriculation': "ALTER TABLE license_dossiers ADD COLUMN centre_immatriculation VARCHAR(150)",
                            'categories':             "ALTER TABLE license_dossiers ADD COLUMN categories VARCHAR(100)",
                            'category_details':       "ALTER TABLE license_dossiers ADD COLUMN category_details TEXT",
                            'step2_data':             "ALTER TABLE license_dossiers ADD COLUMN step2_data TEXT",
                            'step2_validated_at':   "ALTER TABLE license_dossiers ADD COLUMN step2_validated_at DATETIME",
                            'step2_validated_by':   "ALTER TABLE license_dossiers ADD COLUMN step2_validated_by VARCHAR(100)",
                            'step3_data':           "ALTER TABLE license_dossiers ADD COLUMN step3_data TEXT",
                            'step3_validated_at':   "ALTER TABLE license_dossiers ADD COLUMN step3_validated_at DATETIME",
                            'step3_validated_by':   "ALTER TABLE license_dossiers ADD COLUMN step3_validated_by VARCHAR(100)",
                            'step4_data':           "ALTER TABLE license_dossiers ADD COLUMN step4_data TEXT",
                            'step4_validated_at':   "ALTER TABLE license_dossiers ADD COLUMN step4_validated_at DATETIME",
                            'step4_validated_by':   "ALTER TABLE license_dossiers ADD COLUMN step4_validated_by VARCHAR(100)",
                            'step5_data':           "ALTER TABLE license_dossiers ADD COLUMN step5_data TEXT",
                            'step5_validated_at':   "ALTER TABLE license_dossiers ADD COLUMN step5_validated_at DATETIME",
                            'step5_validated_by':   "ALTER TABLE license_dossiers ADD COLUMN step5_validated_by VARCHAR(100)",
                            'step6_data':           "ALTER TABLE license_dossiers ADD COLUMN step6_data TEXT",
                            'step6_validated_at':   "ALTER TABLE license_dossiers ADD COLUMN step6_validated_at DATETIME",
                            'step6_validated_by':   "ALTER TABLE license_dossiers ADD COLUMN step6_validated_by VARCHAR(100)",
                            'license_id':           "ALTER TABLE license_dossiers ADD COLUMN license_id INTEGER REFERENCES driver_licenses(id)",
                            'updated_at':           "ALTER TABLE license_dossiers ADD COLUMN updated_at DATETIME",
                            'rejected_at':          "ALTER TABLE license_dossiers ADD COLUMN rejected_at DATETIME",
                            'rejected_by':          "ALTER TABLE license_dossiers ADD COLUMN rejected_by VARCHAR(100)",
                            'rejection_reason':     "ALTER TABLE license_dossiers ADD COLUMN rejection_reason TEXT",
                            'nin':                  "ALTER TABLE license_dossiers ADD COLUMN nin VARCHAR(50)",
                            'amount':               "ALTER TABLE license_dossiers ADD COLUMN amount FLOAT",
                            'paid':                 "ALTER TABLE license_dossiers ADD COLUMN paid BOOLEAN NOT NULL DEFAULT 0",
                            'paid_at':              "ALTER TABLE license_dossiers ADD COLUMN paid_at DATETIME",
                            'paid_by':              "ALTER TABLE license_dossiers ADD COLUMN paid_by VARCHAR(100)",
                            'receipt_number':       "ALTER TABLE license_dossiers ADD COLUMN receipt_number VARCHAR(100)",
                            'blood_group':          "ALTER TABLE license_dossiers ADD COLUMN blood_group VARCHAR(5)",
                            'notes':                "ALTER TABLE license_dossiers ADD COLUMN notes TEXT",
                            'dossier_type':         "ALTER TABLE license_dossiers ADD COLUMN dossier_type VARCHAR(20) NOT NULL DEFAULT 'nouveau'",
                            'doc_permis':           "ALTER TABLE license_dossiers ADD COLUMN doc_permis BOOLEAN NOT NULL DEFAULT 0",
                            'renewal_license_id':   "ALTER TABLE license_dossiers ADD COLUMN renewal_license_id INTEGER REFERENCES driver_licenses(id)",
                            'auto_ecole_id':        "ALTER TABLE license_dossiers ADD COLUMN auto_ecole_id INTEGER REFERENCES auto_ecoles(id)",
                            'step2b_validated_at':  "ALTER TABLE license_dossiers ADD COLUMN step2b_validated_at DATETIME",
                            'step2b_validated_by':  "ALTER TABLE license_dossiers ADD COLUMN step2b_validated_by VARCHAR(100)",
                        }
                        for col, sql in ld_col_defs.items():
                            if col not in ld_cols:
                                conn.execute(text(sql))
                                logger.info(f"Added license_dossiers.{col} column")

                        # auto_ecoles patches
                        ae_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='auto_ecoles'")
                        ).first() is not None
                        if ae_table_exists:
                            ae_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(auto_ecoles)")).fetchall()}
                            ae_col_defs = {
                                'agrement_number':   "ALTER TABLE auto_ecoles ADD COLUMN agrement_number VARCHAR(30)",
                                'agrement_date':     "ALTER TABLE auto_ecoles ADD COLUMN agrement_date DATE",
                                'manager_name':      "ALTER TABLE auto_ecoles ADD COLUMN manager_name VARCHAR(150)",
                                'email':             "ALTER TABLE auto_ecoles ADD COLUMN email VARCHAR(150)",
                                'instructors_count': "ALTER TABLE auto_ecoles ADD COLUMN instructors_count INTEGER",
                                'documents_validated':    "ALTER TABLE auto_ecoles ADD COLUMN documents_validated BOOLEAN NOT NULL DEFAULT 0",
                                'documents_validated_at': "ALTER TABLE auto_ecoles ADD COLUMN documents_validated_at DATETIME",
                                'documents_validated_by': "ALTER TABLE auto_ecoles ADD COLUMN documents_validated_by VARCHAR(100)",
                            }
                            for col, sql in ae_col_defs.items():
                                if col not in ae_cols:
                                    conn.execute(text(sql))
                                    logger.info(f"Added auto_ecoles.{col} column")
                            # is_comfort was this column's working name for one commit before
                            # settling on is_conforme — rename in place so early local DBs
                            # that already ran that migration don't lose the column's data.
                            if 'is_conforme' not in ae_cols:
                                if 'is_comfort' in ae_cols:
                                    conn.execute(text("ALTER TABLE auto_ecoles RENAME COLUMN is_comfort TO is_conforme"))
                                    logger.info("Renamed auto_ecoles.is_comfort to is_conforme")
                                else:
                                    conn.execute(text("ALTER TABLE auto_ecoles ADD COLUMN is_conforme BOOLEAN NOT NULL DEFAULT 0"))
                                    logger.info("Added auto_ecoles.is_conforme column")

                        # exam_settings patches
                        es_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='exam_settings'")
                        ).first() is not None
                        if es_table_exists:
                            es_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(exam_settings)")).fetchall()}
                            es_col_defs = {
                                'link_token': "ALTER TABLE exam_settings ADD COLUMN link_token VARCHAR(32)",
                                'theme_counts_json': "ALTER TABLE exam_settings ADD COLUMN theme_counts_json TEXT",
                                'exam_open_time': "ALTER TABLE exam_settings ADD COLUMN exam_open_time TIME",
                            }
                            for col, sql in es_col_defs.items():
                                if col not in es_cols:
                                    conn.execute(text(sql))
                                    logger.info(f"Added exam_settings.{col} column")

                        # exam_questions patches
                        eq_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='exam_questions'")
                        ).first() is not None
                        if eq_table_exists:
                            eq_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(exam_questions)")).fetchall()}
                            eq_col_defs = {
                                'option_a_image': "ALTER TABLE exam_questions ADD COLUMN option_a_image VARCHAR(255)",
                                'option_b_image': "ALTER TABLE exam_questions ADD COLUMN option_b_image VARCHAR(255)",
                                'option_c_image': "ALTER TABLE exam_questions ADD COLUMN option_c_image VARCHAR(255)",
                                'option_d_image': "ALTER TABLE exam_questions ADD COLUMN option_d_image VARCHAR(255)",
                                'updated_at': "ALTER TABLE exam_questions ADD COLUMN updated_at DATETIME",
                                'updated_by': "ALTER TABLE exam_questions ADD COLUMN updated_by VARCHAR(100)",
                                'created_by_auto_ecole_id': "ALTER TABLE exam_questions ADD COLUMN created_by_auto_ecole_id INTEGER REFERENCES auto_ecoles(id)",
                                'updated_by_auto_ecole_id': "ALTER TABLE exam_questions ADD COLUMN updated_by_auto_ecole_id INTEGER REFERENCES auto_ecoles(id)",
                                'theme': "ALTER TABLE exam_questions ADD COLUMN theme VARCHAR(80)",
                            }
                            for col, sql in eq_col_defs.items():
                                if col not in eq_cols:
                                    conn.execute(text(sql))
                                    logger.info(f"Added exam_questions.{col} column")

                        # exam_attempts patches
                        ea_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='exam_attempts'")
                        ).first() is not None
                        if ea_table_exists:
                            ea_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(exam_attempts)")).fetchall()}
                            if 'paused_at' not in ea_cols:
                                conn.execute(text("ALTER TABLE exam_attempts ADD COLUMN paused_at DATETIME"))
                                logger.info("Added exam_attempts.paused_at column")

                        # practice_attempts patches (pratique du Code accessible sans connexion :
                        # vehicle_id devient optionnel, un device_id identifie les sessions
                        # anonymes. SQLite ne sait pas relâcher une contrainte NOT NULL en
                        # place, d'où la reconstruction de table ci-dessous.)
                        pa_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='practice_attempts'")
                        ).first() is not None
                        if pa_table_exists:
                            pa_info = conn.execute(text("PRAGMA table_info(practice_attempts)")).fetchall()
                            pa_cols = {r[1] for r in pa_info}
                            if 'device_id' not in pa_cols:
                                conn.execute(text("ALTER TABLE practice_attempts ADD COLUMN device_id VARCHAR(120)"))
                                logger.info("Added practice_attempts.device_id column")
                            if 'phone' not in pa_cols:
                                conn.execute(text("ALTER TABLE practice_attempts ADD COLUMN phone VARCHAR(30)"))
                                logger.info("Added practice_attempts.phone column")
                            pa_vehicle_notnull = any(r[1] == 'vehicle_id' and r[3] == 1 for r in pa_info)
                            if pa_vehicle_notnull:
                                conn.execute(text("""
                                    CREATE TABLE practice_attempts_new (
                                        id INTEGER PRIMARY KEY,
                                        vehicle_id INTEGER REFERENCES vehicles(id),
                                        device_id VARCHAR(120),
                                        phone VARCHAR(30),
                                        status VARCHAR(20) NOT NULL DEFAULT 'pending_payment',
                                        is_paid BOOLEAN NOT NULL DEFAULT 0,
                                        payment_id INTEGER REFERENCES payments(id),
                                        price_kmf FLOAT,
                                        question_ids TEXT,
                                        answers TEXT,
                                        total_questions INTEGER,
                                        min_correct_required INTEGER,
                                        score INTEGER,
                                        passed BOOLEAN,
                                        created_at DATETIME NOT NULL,
                                        started_at DATETIME,
                                        submitted_at DATETIME
                                    )
                                """))
                                conn.execute(text("""
                                    INSERT INTO practice_attempts_new (id, vehicle_id, device_id, phone, status, is_paid, payment_id, price_kmf, question_ids, answers, total_questions, min_correct_required, score, passed, created_at, started_at, submitted_at)
                                    SELECT id, vehicle_id, device_id, phone, status, is_paid, payment_id, price_kmf, question_ids, answers, total_questions, min_correct_required, score, passed, created_at, started_at, submitted_at FROM practice_attempts
                                """))
                                conn.execute(text("DROP TABLE practice_attempts"))
                                conn.execute(text("ALTER TABLE practice_attempts_new RENAME TO practice_attempts"))
                                logger.info("Rebuilt practice_attempts table to make vehicle_id nullable (anonymous practice)")

                        # carte_grise_setting patches
                        cgs_cols_res = conn.execute(text("PRAGMA table_info(carte_grise_setting)"))
                        cgs_cols = {r[1] for r in cgs_cols_res.fetchall()}
                        cgs_col_defs = {
                            'signature_filename': "ALTER TABLE carte_grise_setting ADD COLUMN signature_filename VARCHAR(255)",
                            'island': "ALTER TABLE carte_grise_setting ADD COLUMN island VARCHAR(50) NOT NULL DEFAULT 'Grande Comore'",
                        }
                        for col, sql in cgs_col_defs.items():
                            if col not in cgs_cols:
                                conn.execute(text(sql))
                                logger.info(f"Added carte_grise_setting.{col} column")

                        # carte_grise workflow patches
                        cg_cols_res = conn.execute(text("PRAGMA table_info(carte_grise)"))
                        cg_cols = {r[1] for r in cg_cols_res.fetchall()}
                        cg_col_defs = {
                            'status':                 "ALTER TABLE carte_grise ADD COLUMN status VARCHAR(30) NOT NULL DEFAULT 'brouillon'",
                            'signature_requested_at': "ALTER TABLE carte_grise ADD COLUMN signature_requested_at DATETIME",
                            'signature_requested_by': "ALTER TABLE carte_grise ADD COLUMN signature_requested_by VARCHAR(100)",
                            'signed_at':              "ALTER TABLE carte_grise ADD COLUMN signed_at DATETIME",
                            'signed_by':              "ALTER TABLE carte_grise ADD COLUMN signed_by VARCHAR(100)",
                            'prix':                   "ALTER TABLE carte_grise ADD COLUMN prix FLOAT",
                            'nombre_chevaux':         "ALTER TABLE carte_grise ADD COLUMN nombre_chevaux INTEGER",
                            'civilite':               "ALTER TABLE carte_grise ADD COLUMN civilite VARCHAR(10)",
                            'carte_bleue':            "ALTER TABLE carte_grise ADD COLUMN carte_bleue BOOLEAN NOT NULL DEFAULT 0",
                            'qr_price':               "ALTER TABLE carte_grise ADD COLUMN qr_price INTEGER NOT NULL DEFAULT 0",
                            'paid_at':                "ALTER TABLE carte_grise ADD COLUMN paid_at DATETIME",
                            'paid_by':                "ALTER TABLE carte_grise ADD COLUMN paid_by VARCHAR(100)",
                            'receipt_number':         "ALTER TABLE carte_grise ADD COLUMN receipt_number VARCHAR(100)",
                        }
                        for col, sql in cg_col_defs.items():
                            if col not in cg_cols:
                                conn.execute(text(sql))
                                logger.info(f"Added carte_grise.{col} column")

                        # licence_pro_requests patches
                        lpr_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='licence_pro_requests'")
                        ).first() is not None
                        if lpr_table_exists:
                            lpr_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(licence_pro_requests)")).fetchall()}
                            if 'activite_type' not in lpr_cols:
                                conn.execute(text("ALTER TABLE licence_pro_requests ADD COLUMN activite_type VARCHAR(30)"))
                                logger.info("Added licence_pro_requests.activite_type column")
                            lpr_reprint_col_defs = {
                                'reprint_status':       "ALTER TABLE licence_pro_requests ADD COLUMN reprint_status VARCHAR(20)",
                                'reprint_requested_by': "ALTER TABLE licence_pro_requests ADD COLUMN reprint_requested_by VARCHAR(100)",
                                'reprint_requested_at': "ALTER TABLE licence_pro_requests ADD COLUMN reprint_requested_at DATETIME",
                                'reprint_approved_by':  "ALTER TABLE licence_pro_requests ADD COLUMN reprint_approved_by VARCHAR(100)",
                                'reprint_approved_at':  "ALTER TABLE licence_pro_requests ADD COLUMN reprint_approved_at DATETIME",
                            }
                            for col, sql in lpr_reprint_col_defs.items():
                                if col not in lpr_cols:
                                    conn.execute(text(sql))
                                    logger.info(f"Added licence_pro_requests.{col} column")
                            lpr_payment_col_defs = {
                                'amount':         "ALTER TABLE licence_pro_requests ADD COLUMN amount FLOAT",
                                'paid':           "ALTER TABLE licence_pro_requests ADD COLUMN paid BOOLEAN NOT NULL DEFAULT 0",
                                'paid_at':        "ALTER TABLE licence_pro_requests ADD COLUMN paid_at DATETIME",
                                'paid_by':        "ALTER TABLE licence_pro_requests ADD COLUMN paid_by VARCHAR(100)",
                                'receipt_number': "ALTER TABLE licence_pro_requests ADD COLUMN receipt_number VARCHAR(100)",
                            }
                            for col, sql in lpr_payment_col_defs.items():
                                if col not in lpr_cols:
                                    conn.execute(text(sql))
                                    logger.info(f"Added licence_pro_requests.{col} column")
                            lpr_smarttech_col_defs = {
                                'smarttech_print_validated': "ALTER TABLE licence_pro_requests ADD COLUMN smarttech_print_validated BOOLEAN NOT NULL DEFAULT 0",
                                'smarttech_validated_by':    "ALTER TABLE licence_pro_requests ADD COLUMN smarttech_validated_by VARCHAR(100)",
                                'smarttech_validated_at':    "ALTER TABLE licence_pro_requests ADD COLUMN smarttech_validated_at DATETIME",
                                'smarttech_print_price':     "ALTER TABLE licence_pro_requests ADD COLUMN smarttech_print_price FLOAT",
                            }
                            for col, sql in lpr_smarttech_col_defs.items():
                                if col not in lpr_cols:
                                    conn.execute(text(sql))
                                    logger.info(f"Added licence_pro_requests.{col} column")

                        # licence_pro_settings patches (per-activité pricing)
                        lps_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='licence_pro_settings'")
                        ).first() is not None
                        if lps_table_exists:
                            lps_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(licence_pro_settings)")).fetchall()}
                            lps_price_col_defs = {
                                'price_taxi_ville':               "ALTER TABLE licence_pro_settings ADD COLUMN price_taxi_ville FLOAT NOT NULL DEFAULT 0",
                                'price_transport_commun':         "ALTER TABLE licence_pro_settings ADD COLUMN price_transport_commun FLOAT NOT NULL DEFAULT 0",
                                'price_proprietaire_exploitant':  "ALTER TABLE licence_pro_settings ADD COLUMN price_proprietaire_exploitant FLOAT NOT NULL DEFAULT 0",
                                'morality_validity_months':       "ALTER TABLE licence_pro_settings ADD COLUMN morality_validity_months INTEGER NOT NULL DEFAULT 6",
                            }
                            for col, sql in lps_price_col_defs.items():
                                if col not in lps_cols:
                                    conn.execute(text(sql))
                                    logger.info(f"Added licence_pro_settings.{col} column")

                        # morality_inquiries patches
                        mi_table_exists = conn.execute(
                            text("SELECT name FROM sqlite_master WHERE type='table' AND name='morality_inquiries'")
                        ).first() is not None
                        if mi_table_exists:
                            mi_cols = {r[1] for r in conn.execute(text("PRAGMA table_info(morality_inquiries)")).fetchall()}
                            if 'activite_type' not in mi_cols:
                                conn.execute(text("ALTER TABLE morality_inquiries ADD COLUMN activite_type VARCHAR(30)"))
                                logger.info("Added morality_inquiries.activite_type column")

            elif 'postgresql' in str(app.config.get('SQLALCHEMY_DATABASE_URI', '')):
                    pg_patches = [
                        # driver_licenses
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS nationalite VARCHAR(100)",
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS sexe VARCHAR(10)",
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS points INTEGER NOT NULL DEFAULT 12",
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS holder_firstname VARCHAR(100)",
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS lieu_naissance VARCHAR(150)",
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS centre_immatriculation VARCHAR(150)",
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS type_permis VARCHAR(20) NOT NULL DEFAULT 'permanent'",
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS registered_phone VARCHAR(20)",
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS registered_at TIMESTAMP",
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS category_details TEXT",
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS smarttech_print_validated BOOLEAN NOT NULL DEFAULT FALSE",
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS smarttech_validated_at TIMESTAMP",
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS smarttech_validated_by VARCHAR(100)",
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS blood_group VARCHAR(10)",
                        "ALTER TABLE driver_licenses ADD COLUMN IF NOT EXISTS nin VARCHAR(50)",
                        # vehicles
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS track_token VARCHAR(36)",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS vignette_payment_approved BOOLEAN NOT NULL DEFAULT FALSE",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS vignette_payment_approved_at TIMESTAMP",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS vignette_payment_approved_by VARCHAR(80)",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS vignette_payment_method VARCHAR(50)",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS vignette_payment_requested_at TIMESTAMP",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS vignette_payment_requested_by VARCHAR(80)",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS vignette_payment_requested_expiry TIMESTAMP",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS vignette_last_paid_at TIMESTAMP",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS vignette_last_paid_by VARCHAR(150)",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS vignette_last_paid_vignette_amount FLOAT NOT NULL DEFAULT 0.0",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS vignette_last_paid_penalty_amount FLOAT NOT NULL DEFAULT 0.0",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS vignette_last_paid_fines_amount FLOAT NOT NULL DEFAULT 0.0",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS vignette_last_paid_qr_amount FLOAT NOT NULL DEFAULT 0.0",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS vignette_last_paid_total_amount FLOAT NOT NULL DEFAULT 0.0",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS created_by VARCHAR(80)",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS qr_renewed_by VARCHAR(80)",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS work_zone VARCHAR(100)",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS qr_pending_approval BOOLEAN NOT NULL DEFAULT FALSE",
                        "ALTER TABLE vehicles ADD COLUMN IF NOT EXISTS nombre_chevaux INTEGER",
                        # users
                        "ALTER TABLE users ADD COLUMN IF NOT EXISTS session_version INTEGER NOT NULL DEFAULT 0",
                        "ALTER TABLE users ADD COLUMN IF NOT EXISTS dgrtr_type VARCHAR(30)",
                        "ALTER TABLE users ADD COLUMN IF NOT EXISTS web_access_enabled BOOLEAN NOT NULL DEFAULT TRUE",
                        "ALTER TABLE users ADD COLUMN IF NOT EXISTS mm_sections TEXT",
                        # vehicle_owners
                        "ALTER TABLE vehicle_owners ADD COLUMN IF NOT EXISTS session_version INTEGER NOT NULL DEFAULT 0",
                        "ALTER TABLE vehicle_owners ADD COLUMN IF NOT EXISTS current_device_id VARCHAR(128)",
                        "ALTER TABLE vehicle_owners ADD COLUMN IF NOT EXISTS expo_push_token VARCHAR(255)",
                        # fines
                        "ALTER TABLE fines ADD COLUMN IF NOT EXISTS base_amount NUMERIC(10,2)",
                        "ALTER TABLE fines ADD COLUMN IF NOT EXISTS photo_filename VARCHAR(255)",
                        "ALTER TABLE fines ADD COLUMN IF NOT EXISTS fine_type_id INTEGER REFERENCES fine_types(id)",
                        # payments
                        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS destination_phone VARCHAR(20)",
                        "ALTER TABLE payments ADD COLUMN IF NOT EXISTS confirm_token VARCHAR(64)",
                        # technical_inspection_appointments
                        "ALTER TABLE technical_inspection_appointments ADD COLUMN IF NOT EXISTS channel VARCHAR(20) DEFAULT 'app_citoyen'",
                        "ALTER TABLE technical_inspection_appointments ADD COLUMN IF NOT EXISTS recorded_by VARCHAR(100)",
                        "ALTER TABLE technical_inspection_appointments ADD COLUMN IF NOT EXISTS reminder_sent BOOLEAN NOT NULL DEFAULT FALSE",
                        "ALTER TABLE technical_inspection_appointments ADD COLUMN IF NOT EXISTS duration_months INTEGER",
                        # technical_inspections
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS smarttech_print_validated BOOLEAN NOT NULL DEFAULT FALSE",
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS smarttech_validated_at TIMESTAMP",
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS smarttech_validated_by VARCHAR(100)",
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS payment_status VARCHAR(20) NOT NULL DEFAULT 'unpaid'",
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS price_kmf NUMERIC(10,2)",
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS payment_channel VARCHAR(20)",
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS paid_by VARCHAR(100)",
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS paid_at TIMESTAMP",
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS inspector_name VARCHAR(150)",
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS duration_months INTEGER",
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS attestation_printed_at TIMESTAMP",
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS attestation_printed_by VARCHAR(100)",
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS qr_renewed_at TIMESTAMP",
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS qr_renewal_amount NUMERIC(10,2)",
                        "ALTER TABLE technical_inspections ADD COLUMN IF NOT EXISTS auto_approved BOOLEAN NOT NULL DEFAULT FALSE",
                        # technical_inspection_drafts
                        "ALTER TABLE technical_inspection_drafts ADD COLUMN IF NOT EXISTS payment_status VARCHAR(20) NOT NULL DEFAULT 'unpaid'",
                        "ALTER TABLE technical_inspection_drafts ADD COLUMN IF NOT EXISTS price_kmf NUMERIC(10,2)",
                        "ALTER TABLE technical_inspection_drafts ADD COLUMN IF NOT EXISTS payment_channel VARCHAR(20)",
                        "ALTER TABLE technical_inspection_drafts ADD COLUMN IF NOT EXISTS paid_by VARCHAR(100)",
                        "ALTER TABLE technical_inspection_drafts ADD COLUMN IF NOT EXISTS paid_at TIMESTAMP",
                        "ALTER TABLE technical_inspection_drafts ADD COLUMN IF NOT EXISTS duration_months INTEGER",
                        # technical_inspection_rates
                        "ALTER TABLE technical_inspection_rates ADD COLUMN IF NOT EXISTS duration_months INTEGER NOT NULL DEFAULT 12",
                        # vehicle_warnings
                        "ALTER TABLE vehicle_warnings ADD COLUMN IF NOT EXISTS resolved_by VARCHAR(100)",
                        "ALTER TABLE vehicle_warnings ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMP",
                        "ALTER TABLE vehicle_warnings ADD COLUMN IF NOT EXISTS resolution_note TEXT",
                        "ALTER TABLE vehicle_warnings ADD COLUMN IF NOT EXISTS resolution_photo_filename VARCHAR(255)",
                        "ALTER TABLE vehicle_warnings ADD COLUMN IF NOT EXISTS repair_submitted_by VARCHAR(100)",
                        "ALTER TABLE vehicle_warnings ADD COLUMN IF NOT EXISTS repair_submitted_at TIMESTAMP",
                        # huri_destination_settings
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS fine_phone_updated_at TIMESTAMP",
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS fine_phone_updated_by VARCHAR(80)",
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS vignette_phone_updated_at TIMESTAMP",
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS vignette_phone_updated_by VARCHAR(80)",
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS qr_renewal_phone_updated_at TIMESTAMP",
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS qr_renewal_phone_updated_by VARCHAR(80)",
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS carte_grise_phone VARCHAR(20)",
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS carte_grise_phone_updated_at TIMESTAMP",
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS carte_grise_phone_updated_by VARCHAR(80)",
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS permis_phone VARCHAR(20)",
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS permis_phone_updated_at TIMESTAMP",
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS permis_phone_updated_by VARCHAR(80)",
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS visite_technique_phone VARCHAR(20)",
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS visite_technique_phone_updated_at TIMESTAMP",
                        "ALTER TABLE huri_destination_settings ADD COLUMN IF NOT EXISTS visite_technique_phone_updated_by VARCHAR(80)",
                        # vehicle_insurance_assignments
                        "ALTER TABLE vehicle_insurance_assignments ADD COLUMN IF NOT EXISTS driver_license_numbers TEXT",
                        # insurance_accounts
                        "ALTER TABLE insurance_accounts ADD COLUMN IF NOT EXISTS attestation_template TEXT",
                        # license_settings
                        "ALTER TABLE license_settings ADD COLUMN IF NOT EXISTS directeur_general_name VARCHAR(150)",
                        "ALTER TABLE license_settings ADD COLUMN IF NOT EXISTS directeur_signature_filename VARCHAR(255)",
                        "ALTER TABLE license_settings ADD COLUMN IF NOT EXISTS permanent_validity_years INTEGER NOT NULL DEFAULT 10",
                        "ALTER TABLE license_settings ADD COLUMN IF NOT EXISTS category_validity TEXT",
                        "ALTER TABLE license_settings ADD COLUMN IF NOT EXISTS renewal_dossier_fee FLOAT NOT NULL DEFAULT 0",
                        "ALTER TABLE license_settings ADD COLUMN IF NOT EXISTS renewal_license_price FLOAT NOT NULL DEFAULT 0",
                        "ALTER TABLE license_settings ADD COLUMN IF NOT EXISTS new_dossier_fee FLOAT NOT NULL DEFAULT 0",
                        "ALTER TABLE license_settings ADD COLUMN IF NOT EXISTS new_license_price FLOAT NOT NULL DEFAULT 0",
                        # license_print_requests
                        "ALTER TABLE license_print_requests ADD COLUMN IF NOT EXISTS unit_price FLOAT NOT NULL DEFAULT 0",
                        # alerts
                        "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS contact_phones TEXT",
                        "ALTER TABLE alerts ADD COLUMN IF NOT EXISTS is_pinned BOOLEAN NOT NULL DEFAULT FALSE",
                        # fine_types
                        "ALTER TABLE fine_types ADD COLUMN IF NOT EXISTS article_id INTEGER",
                        "ALTER TABLE fine_types ADD COLUMN IF NOT EXISTS icon VARCHAR(10)",
                        "ALTER TABLE fine_types ADD COLUMN IF NOT EXISTS category_id INTEGER REFERENCES fine_categories(id)",
                        "ALTER TABLE fine_types ADD COLUMN IF NOT EXISTS visible_mobile BOOLEAN NOT NULL DEFAULT TRUE",
                        "ALTER TABLE fine_types ALTER COLUMN amount DROP NOT NULL",
                        "ALTER TABLE fine_categories ADD COLUMN IF NOT EXISTS weekly_increment NUMERIC(10,2) NOT NULL DEFAULT 5000",
                        # point_reduction_reasons
                        "ALTER TABLE point_reduction_reasons ADD COLUMN IF NOT EXISTS article_id INTEGER",
                        "ALTER TABLE point_reduction_reasons ADD COLUMN IF NOT EXISTS icon VARCHAR(10)",
                        "ALTER TABLE point_reduction_reasons ADD COLUMN IF NOT EXISTS category_id INTEGER REFERENCES point_reduction_categories(id)",
                        "ALTER TABLE license_fines ADD COLUMN IF NOT EXISTS history_id INTEGER REFERENCES point_reduction_history(id)",
                        # license_dossiers
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS nom VARCHAR(150)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS prenom VARCHAR(100)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS date_naissance DATE",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS telephone VARCHAR(30)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS country VARCHAR(50)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS doc_recu_paiement BOOLEAN NOT NULL DEFAULT FALSE",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS photo_filename VARCHAR(255)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS final_status VARCHAR(20) DEFAULT 'actif'",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS lieu_naissance VARCHAR(150)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS sexe VARCHAR(10)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS nationalite VARCHAR(100)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS holder_address VARCHAR(255)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS license_number_proposed VARCHAR(50)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS type_permis VARCHAR(20)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS issue_date DATE",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS expiry_date DATE",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS centre_immatriculation VARCHAR(150)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS categories VARCHAR(100)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS category_details TEXT",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step2_data TEXT",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step2_validated_at TIMESTAMP",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step2_validated_by VARCHAR(100)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step3_data TEXT",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step3_validated_at TIMESTAMP",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step3_validated_by VARCHAR(100)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step4_data TEXT",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step4_validated_at TIMESTAMP",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step4_validated_by VARCHAR(100)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step5_data TEXT",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step5_validated_at TIMESTAMP",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step5_validated_by VARCHAR(100)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step6_data TEXT",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step6_validated_at TIMESTAMP",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step6_validated_by VARCHAR(100)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS license_id INTEGER",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS rejected_at TIMESTAMP",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS rejected_by VARCHAR(100)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS rejection_reason TEXT",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS nin VARCHAR(50)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS amount FLOAT",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS paid BOOLEAN NOT NULL DEFAULT FALSE",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS paid_at TIMESTAMP",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS paid_by VARCHAR(100)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS receipt_number VARCHAR(100)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS blood_group VARCHAR(5)",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS notes TEXT",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS dossier_type VARCHAR(20) NOT NULL DEFAULT 'nouveau'",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS doc_permis BOOLEAN NOT NULL DEFAULT FALSE",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS renewal_license_id INTEGER",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS auto_ecole_id INTEGER",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step2b_validated_at TIMESTAMP",
                        "ALTER TABLE license_dossiers ADD COLUMN IF NOT EXISTS step2b_validated_by VARCHAR(100)",
                        # auto_ecoles
                        "ALTER TABLE auto_ecoles ADD COLUMN IF NOT EXISTS agrement_number VARCHAR(30)",
                        "ALTER TABLE auto_ecoles ADD COLUMN IF NOT EXISTS agrement_date DATE",
                        "ALTER TABLE auto_ecoles ADD COLUMN IF NOT EXISTS manager_name VARCHAR(150)",
                        "ALTER TABLE auto_ecoles ADD COLUMN IF NOT EXISTS email VARCHAR(150)",
                        "ALTER TABLE auto_ecoles ADD COLUMN IF NOT EXISTS instructors_count INTEGER",
                        "ALTER TABLE auto_ecoles ADD COLUMN IF NOT EXISTS is_conforme BOOLEAN NOT NULL DEFAULT FALSE",
                        "ALTER TABLE auto_ecoles ADD COLUMN IF NOT EXISTS documents_validated BOOLEAN NOT NULL DEFAULT FALSE",
                        "ALTER TABLE auto_ecoles ADD COLUMN IF NOT EXISTS documents_validated_at TIMESTAMP",
                        "ALTER TABLE auto_ecoles ADD COLUMN IF NOT EXISTS documents_validated_by VARCHAR(100)",
                        # exam_settings
                        "ALTER TABLE exam_settings ADD COLUMN IF NOT EXISTS link_token VARCHAR(32)",
                        "ALTER TABLE exam_settings ADD COLUMN IF NOT EXISTS theme_counts_json TEXT",
                        "ALTER TABLE exam_settings ADD COLUMN IF NOT EXISTS exam_open_time TIME",
                        # exam_questions
                        "ALTER TABLE exam_questions ADD COLUMN IF NOT EXISTS option_a_image VARCHAR(255)",
                        "ALTER TABLE exam_questions ADD COLUMN IF NOT EXISTS option_b_image VARCHAR(255)",
                        "ALTER TABLE exam_questions ADD COLUMN IF NOT EXISTS option_c_image VARCHAR(255)",
                        "ALTER TABLE exam_questions ADD COLUMN IF NOT EXISTS option_d_image VARCHAR(255)",
                        "ALTER TABLE exam_questions ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP",
                        "ALTER TABLE exam_questions ADD COLUMN IF NOT EXISTS updated_by VARCHAR(100)",
                        "ALTER TABLE exam_questions ADD COLUMN IF NOT EXISTS created_by_auto_ecole_id INTEGER REFERENCES auto_ecoles(id)",
                        "ALTER TABLE exam_questions ADD COLUMN IF NOT EXISTS updated_by_auto_ecole_id INTEGER REFERENCES auto_ecoles(id)",
                        "ALTER TABLE exam_questions ADD COLUMN IF NOT EXISTS theme VARCHAR(80)",
                        # exam_attempts
                        "ALTER TABLE exam_attempts ADD COLUMN IF NOT EXISTS paused_at TIMESTAMP",
                        # carte_grise_setting
                        "ALTER TABLE carte_grise_setting ADD COLUMN IF NOT EXISTS signature_filename VARCHAR(255)",
                        "ALTER TABLE carte_grise_setting ADD COLUMN IF NOT EXISTS island VARCHAR(50) NOT NULL DEFAULT 'Grande Comore'",
                        # carte_grise
                        "ALTER TABLE carte_grise ADD COLUMN IF NOT EXISTS status VARCHAR(30) NOT NULL DEFAULT 'brouillon'",
                        "ALTER TABLE carte_grise ADD COLUMN IF NOT EXISTS signature_requested_at TIMESTAMP",
                        "ALTER TABLE carte_grise ADD COLUMN IF NOT EXISTS signature_requested_by VARCHAR(100)",
                        "ALTER TABLE carte_grise ADD COLUMN IF NOT EXISTS signed_at TIMESTAMP",
                        "ALTER TABLE carte_grise ADD COLUMN IF NOT EXISTS signed_by VARCHAR(100)",
                        "ALTER TABLE carte_grise ADD COLUMN IF NOT EXISTS prix FLOAT",
                        "ALTER TABLE carte_grise ADD COLUMN IF NOT EXISTS nombre_chevaux INTEGER",
                        "ALTER TABLE carte_grise ADD COLUMN IF NOT EXISTS civilite VARCHAR(10)",
                        "ALTER TABLE carte_grise ADD COLUMN IF NOT EXISTS carte_bleue BOOLEAN NOT NULL DEFAULT FALSE",
                        "ALTER TABLE carte_grise ADD COLUMN IF NOT EXISTS qr_price INTEGER NOT NULL DEFAULT 0",
                        "ALTER TABLE carte_grise ADD COLUMN IF NOT EXISTS paid_at TIMESTAMP",
                        "ALTER TABLE carte_grise ADD COLUMN IF NOT EXISTS paid_by VARCHAR(100)",
                        "ALTER TABLE carte_grise ADD COLUMN IF NOT EXISTS receipt_number VARCHAR(100)",
                        # smart_tech_accounts
                        "ALTER TABLE smart_tech_accounts ADD COLUMN IF NOT EXISTS employee_id INTEGER",
                        "ALTER TABLE smart_tech_accounts ADD COLUMN IF NOT EXISTS role VARCHAR(20) NOT NULL DEFAULT 'admin'",
                        # st_subscriptions
                        "ALTER TABLE st_subscriptions ADD COLUMN IF NOT EXISTS payment_mode VARCHAR(20) NOT NULL DEFAULT 'manuel'",
                        "ALTER TABLE st_subscriptions ADD COLUMN IF NOT EXISTS last_paid_at TIMESTAMP",
                        "ALTER TABLE st_subscriptions ADD COLUMN IF NOT EXISTS last_paid_by VARCHAR(80)",
                        "ALTER TABLE st_subscriptions ADD COLUMN IF NOT EXISTS phone_id INTEGER",
                        "ALTER TABLE st_subscriptions ADD COLUMN IF NOT EXISTS start_date DATE",
                        "ALTER TABLE st_subscriptions ADD COLUMN IF NOT EXISTS employee_id INTEGER",
                        # licence_pro_requests
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS activite_type VARCHAR(30)",
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS reprint_status VARCHAR(20)",
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS reprint_requested_by VARCHAR(100)",
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS reprint_requested_at TIMESTAMP",
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS reprint_approved_by VARCHAR(100)",
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS reprint_approved_at TIMESTAMP",
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS amount FLOAT",
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS paid BOOLEAN NOT NULL DEFAULT FALSE",
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS paid_at TIMESTAMP",
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS paid_by VARCHAR(100)",
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS receipt_number VARCHAR(100)",
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS smarttech_print_validated BOOLEAN NOT NULL DEFAULT FALSE",
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS smarttech_validated_by VARCHAR(100)",
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS smarttech_validated_at TIMESTAMP",
                        "ALTER TABLE licence_pro_requests ADD COLUMN IF NOT EXISTS smarttech_print_price FLOAT",
                        # licence_pro_settings
                        "ALTER TABLE licence_pro_settings ADD COLUMN IF NOT EXISTS price_taxi_ville FLOAT NOT NULL DEFAULT 0",
                        "ALTER TABLE licence_pro_settings ADD COLUMN IF NOT EXISTS price_transport_commun FLOAT NOT NULL DEFAULT 0",
                        "ALTER TABLE licence_pro_settings ADD COLUMN IF NOT EXISTS price_proprietaire_exploitant FLOAT NOT NULL DEFAULT 0",
                        "ALTER TABLE licence_pro_settings ADD COLUMN IF NOT EXISTS morality_validity_months INTEGER NOT NULL DEFAULT 6",
                        # morality_inquiries
                        "ALTER TABLE morality_inquiries ADD COLUMN IF NOT EXISTS activite_type VARCHAR(30)",
                        # license_add_requests
                        "ALTER TABLE license_add_requests ADD COLUMN IF NOT EXISTS verified_by VARCHAR(100)",
                        "ALTER TABLE license_add_requests ADD COLUMN IF NOT EXISTS verified_at TIMESTAMP",
                        "ALTER TABLE license_add_requests ADD COLUMN IF NOT EXISTS rejected_by VARCHAR(100)",
                        "ALTER TABLE license_add_requests ADD COLUMN IF NOT EXISTS rejected_at TIMESTAMP",
                        "ALTER TABLE license_add_requests ADD COLUMN IF NOT EXISTS rejection_reason TEXT",
                        "ALTER TABLE license_add_requests ADD COLUMN IF NOT EXISTS approved_by VARCHAR(100)",
                        "ALTER TABLE license_add_requests ADD COLUMN IF NOT EXISTS approved_at TIMESTAMP",
                        # practice_attempts (pratique du Code accessible sans connexion)
                        "ALTER TABLE practice_attempts ADD COLUMN IF NOT EXISTS device_id VARCHAR(120)",
                        "ALTER TABLE practice_attempts ADD COLUMN IF NOT EXISTS phone VARCHAR(30)",
                        "ALTER TABLE practice_attempts ALTER COLUMN vehicle_id DROP NOT NULL",
                    ]
                    # Each patch runs in its own transaction: on Postgres, one failed
                    # statement poisons the rest of a shared transaction (every later
                    # statement then fails with InFailedSqlTransaction) even though the
                    # except below looks like it isolates failures per-statement.
                    for sql in pg_patches:
                        try:
                            with db.engine.begin() as conn:
                                conn.execute(text(sql))
                        except Exception as _pg_e:
                            logger.warning(f"PG schema patch skipped: {sql} -> {_pg_e}")
                    logger.info("PostgreSQL schema patches applied")

        except Exception as e:
            logger.warning(f"Could not auto-fix SQLite schema: {e}")

        # Backfill theme on exam questions created before the theme feature existed
        try:
            from app.models import ExamQuestion
            from app.exam_theme_backfill import QUESTION_THEME_MAP
            untagged = ExamQuestion.query.filter(
                (ExamQuestion.theme == None) | (ExamQuestion.theme == '')
            ).all()
            backfilled = 0
            for q in untagged:
                theme = QUESTION_THEME_MAP.get(q.question_text)
                if theme:
                    q.theme = theme
                    backfilled += 1
            if backfilled:
                db.session.commit()
                logger.info(f"Backfilled theme on {backfilled} pre-existing exam questions")
        except Exception as e:
            logger.warning(f"Could not backfill exam question themes: {e}")
            db.session.rollback()

        # Initialize QR codes for all phones that don't have one
        from app.models import Phone, User
        try:
            phones_without_qr = Phone.query.filter(
                (Phone.qr_code_data == None) | (Phone.qr_code_data == '')
            ).all()
            
            for phone in phones_without_qr:
                phone.generate_qr_code()
                logger.info(f"Generated initial QR code for phone {phone.phone_code}")
            
            if phones_without_qr:
                db.session.commit()
                logger.info(f"Initialized QR codes for {len(phones_without_qr)} phones")
        except Exception as e:
            logger.warning(f"Could not initialize QR codes (DB columns might not exist yet): {str(e)}")
            db.session.rollback()
        
        # S'assurer que l'utilisateur admin existe toujours
        admin_username = 'admin'
        admin_password = 'admin123'

        admin = User.query.filter_by(username=admin_username).first()
        if not admin:
            admin = User(username=admin_username, is_admin=True, role='administrateur')
            admin.set_password(admin_password)
            db.session.add(admin)
            db.session.commit()
            print(f"✓ Admin créé automatiquement: {admin_username}")
        elif not admin.is_admin or admin.role != 'administrateur':
            admin.is_admin = True
            admin.role = 'administrateur'
            db.session.commit()
            print(f"✓ Droits admin restaurés: {admin_username}")

        # S'assurer qu'un compte SmartTech par défaut existe toujours
        from app.models import SmartTechAccount
        if not SmartTechAccount.query.first():
            default_st = SmartTechAccount(username='smarttech', full_name='Smart Development', role='admin', is_active=True)
            default_st.set_password('smarttech123')
            db.session.add(default_st)
            db.session.commit()
            print("✓ Compte SmartTech par défaut créé : smarttech / smarttech123")

        # Pré-peupler les raisons de soumission par défaut
        from app.models import PhotoSubmissionReason
        if PhotoSubmissionReason.query.count() == 0:
            defaults = [
                "Mise à jour de l'assurance",
                "Vérification du certificat d'immatriculation",
                "Contrôle technique manquant",
                "Inspection du véhicule",
                "Discordance documents/système",
                "Autre",
            ]
            for i, label in enumerate(defaults):
                db.session.add(PhotoSubmissionReason(label=label, sort_order=i + 1))
            db.session.commit()

        # Initialiser les paramètres par défaut Smart Development
        from app.models import SmartTechSetting
        for key, default_val in [('qr_activation_price', '5000'), ('qr_renewal_price', '3000')]:
            if not SmartTechSetting.query.filter_by(key=key).first():
                db.session.add(SmartTechSetting(key=key, value=default_val))
        db.session.commit()

        # Backfill QRCodePayment pour véhicules existants sans enregistrement
        try:
            from app.models import QRCodePayment, VehicleHistory, Vehicle
            from app.timezone_utils import now_comoros as _now
            act_price = SmartTechSetting.get('qr_activation_price', 5000)
            ren_price = SmartTechSetting.get('qr_renewal_price', 3000)

            vehicles_with_qr = Vehicle.query.filter(Vehicle.qr_code_expiry.isnot(None)).all()
            for v in vehicles_with_qr:
                # Activation : une seule fois par véhicule
                if not QRCodePayment.query.filter_by(vehicle_id=v.id, payment_type='activation', status='paid').first():
                    db.session.add(QRCodePayment(
                        vehicle_id=v.id,
                        payment_type='activation',
                        amount=act_price,
                        status='paid',
                        paid_at=v.qr_code_generated_at or v.created_at or _now(),
                        recorded_by=v.created_by or 'system',
                    ))

                # Renouvellements : un enregistrement par entrée d'historique
                renewals = VehicleHistory.query.filter(
                    VehicleHistory.vehicle_id == v.id,
                    VehicleHistory.action.like('%QR Code renouvelé%')
                ).order_by(VehicleHistory.created_at).all()
                for r in renewals:
                    from datetime import timedelta
                    already = QRCodePayment.query.filter(
                        QRCodePayment.vehicle_id == v.id,
                        QRCodePayment.payment_type == 'renewal',
                        QRCodePayment.status == 'paid',
                        QRCodePayment.paid_at >= r.created_at - timedelta(minutes=5),
                        QRCodePayment.paid_at <= r.created_at + timedelta(minutes=5),
                    ).first()
                    if not already:
                        db.session.add(QRCodePayment(
                            vehicle_id=v.id,
                            payment_type='renewal',
                            amount=ren_price,
                            status='paid',
                            paid_at=r.created_at or _now(),
                            recorded_by=r.officer or 'system',
                        ))

            db.session.commit()
        except Exception as e:
            db.session.rollback()
            print(f"Warning: QRCodePayment backfill failed: {e}")

    return app
