from app import db
from datetime import datetime
from werkzeug.security import generate_password_hash, check_password_hash
from flask_login import UserMixin
from sqlalchemy import event
import uuid
import json
from app.timezone_utils import now_comoros, COMOROS_TZ


def _cloud_url(stored_value, local_folder):
    """Return the public URL for a stored file — Cloudinary URL or local /uploads/ path."""
    if not stored_value:
        return None
    if stored_value.startswith('https://'):
        return stored_value
    return f'/uploads/{local_folder}/{stored_value}'


class User(UserMixin, db.Model):
    __tablename__ = 'users'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(128), nullable=False)
    is_admin = db.Column(db.Boolean, default=False)
    # role can be 'administrateur', 'policier', or 'judiciaire'
    role = db.Column(db.String(30), nullable=False, default='policier')
    full_name = db.Column(db.String(150), nullable=True)
    email = db.Column(db.String(150), nullable=True)
    phone = db.Column(db.String(30), nullable=True)
    country = db.Column(db.String(50), nullable=True)  # Grand Comores, Anjouan, Moheli
    region = db.Column(db.String(100), nullable=True)  # Region based on country
    dgrtr_type = db.Column(db.String(30), nullable=True)  # 'employe' | 'directeur_technique' | 'directeur_general'
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    # Policier accounts only: when False, blocks login on the web dashboard while
    # leaving mobile app login (a separate JWT flow) untouched.
    web_access_enabled = db.Column(db.Boolean, nullable=False, default=True)
    session_version = db.Column(db.Integer, nullable=False, default=0)  # Incremented on each login to invalidate old tokens
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    # mobile_money_agent accounts only: JSON list of allowed section keys (see
    # MM_AGENT_SECTIONS). Null/empty means full access — keeps existing accounts
    # created before this restriction working exactly as before.
    mm_sections = db.Column(db.Text, nullable=True)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def get_id(self):
        """Return a typed session ID to avoid collisions with insurance accounts."""
        return f'user:{self.id}'

    @property
    def is_insurance_account(self):
        return False

    @property
    def mm_sections_list(self):
        if not self.mm_sections:
            return []
        try:
            return json.loads(self.mm_sections)
        except (TypeError, ValueError):
            return []

    def has_mm_section(self, key):
        """Whether a mobile_money_agent account can access a given section.
        Always True for any other role, and for an agent with no restriction set."""
        if self.role != 'mobile_money_agent':
            return True
        if not self.mm_sections:
            return True
        return key in self.mm_sections_list

    @property
    def has_full_mm_access(self):
        """Whether a mobile_money_agent sees the overview Dashboard — reserved for
        agents with every section granted (explicitly or via the legacy null = all)."""
        if self.role != 'mobile_money_agent':
            return True
        if not self.mm_sections:
            return True
        all_keys = {key for key, _ in MM_AGENT_SECTIONS}
        return all_keys.issubset(set(self.mm_sections_list))

    def __repr__(self):
        return f'<User {self.username}>'


# Sections an admin/judiciaire/policier can grant to a mobile_money_agent account
# when creating or editing it. Key = used in access checks + sidebar; label = UI text.
MM_AGENT_SECTIONS = [
    ('amendes', 'Paiement Amendes'),
    ('vignettes', 'Paiement Vignettes'),
    ('cartes_grises', 'Cartes Grises'),
    ('visite_technique', 'Visite Technique'),
    ('licence_pro', 'Licence Pro'),
    ('dossiers_permis', 'Dossiers Permis'),
    ('archive', 'Archive Paiements'),
]


class UserHistory(db.Model):
    __tablename__ = 'user_history'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    action = db.Column(db.String(200), nullable=False)
    details = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    user = db.relationship('User', backref=db.backref('history', lazy='dynamic'))

    def to_dict(self):
        return {
            'id': self.id,
            'user_id': self.user_id,
            'action': self.action,
            'details': self.details,
            'created_at': self.created_at.strftime('%d/%m/%Y à %H:%M:%S') if self.created_at else None
        }


class Vehicle(db.Model):
    __tablename__ = 'vehicles'
    
    id = db.Column(db.Integer, primary_key=True)
    license_plate = db.Column(db.String(20), unique=True, nullable=False, index=True)
    owner_name = db.Column(db.String(100), nullable=False)
    owner_phone = db.Column(db.String(15))
    owner_island = db.Column(db.String(50), index=True)  # Grande Comore, Anjouan, Moheli
    vehicle_type = db.Column(db.String(50), nullable=False)  # voiture, moto, camion, etc.
    fuel_type = db.Column(db.String(50))  # Essence, Gazoil, Electric, autre
    usage_type = db.Column(db.String(50), default='Personnelle')  # Personnelle, Taxi, Transport public, other
    color = db.Column(db.String(50))
    status = db.Column(db.String(20), default='active', index=True)  # active, inactive, suspended
    make = db.Column(db.String(50))
    model = db.Column(db.String(50))
    year = db.Column(db.String(10))
    vin = db.Column(db.String(50))
    owner_address = db.Column(db.String(255))
    registration_expiry = db.Column(db.DateTime)
    track_token = db.Column(db.String(36), unique=True, nullable=False, default=lambda: str(uuid.uuid4()))
    registration_date = db.Column(db.DateTime, nullable=False, default=now_comoros)
    last_inspection_date = db.Column(db.DateTime)
    insurance_company = db.Column(db.String(100))
    insurance_expiry = db.Column(db.DateTime)
    vignette_expiry = db.Column(db.DateTime)
    vignette_payment_approved = db.Column(db.Boolean, nullable=False, default=False)
    vignette_payment_approved_at = db.Column(db.DateTime, nullable=True)
    vignette_payment_approved_by = db.Column(db.String(80), nullable=True)
    vignette_payment_method = db.Column(db.String(50), nullable=True)
    vignette_payment_requested_at = db.Column(db.DateTime, nullable=True)
    vignette_payment_requested_by = db.Column(db.String(80), nullable=True)
    vignette_payment_requested_expiry = db.Column(db.DateTime, nullable=True)
    vignette_last_paid_at = db.Column(db.DateTime, nullable=True)
    vignette_last_paid_by = db.Column(db.String(150), nullable=True)
    vignette_last_paid_vignette_amount = db.Column(db.Float, nullable=False, default=0.0)
    vignette_last_paid_penalty_amount = db.Column(db.Float, nullable=False, default=0.0)
    vignette_last_paid_fines_amount = db.Column(db.Float, nullable=False, default=0.0)
    vignette_last_paid_qr_amount = db.Column(db.Float, nullable=False, default=0.0)
    vignette_last_paid_total_amount = db.Column(db.Float, nullable=False, default=0.0)
    qr_code_generated_at = db.Column(db.DateTime, nullable=True)  # When QR code was generated or renewed
    qr_code_expiry = db.Column(db.DateTime, nullable=True)  # When QR code expires (1 year after generation)
    qr_pending_approval = db.Column(db.Boolean, nullable=False, default=False)  # True until SmartTech validates QR creation
    fiscal_class = db.Column(db.String(10))  # A, B, C, D
    cv_class = db.Column(db.String(20))  # 0-5 CV, 6-9 CV, 10-12 CV, 12 CV et +
    nombre_chevaux = db.Column(db.Integer, nullable=True)
    work_zone = db.Column(db.String(100))  # Zone de travail for Taxi / Transport public
    notes = db.Column(db.Text)
    created_by = db.Column(db.String(80), nullable=True)   # username who registered the vehicle
    qr_renewed_by = db.Column(db.String(80), nullable=True)  # username who last renewed the QR code
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    updated_at = db.Column(db.DateTime, nullable=False, default=now_comoros, onupdate=now_comoros)
    
    def __repr__(self):
        return f'<Vehicle {self.license_plate}>'
    
    def generate_qr_code_with_expiry(self):
        """
        Renew the QR code expiry for this vehicle without changing its track token.
        Expiry date = Today + 1 year (365 days)
        """
        from app.timezone_utils import now_comoros
        from datetime import timedelta
        
        # Use current date/time as generation date
        current_time = now_comoros()
        self.qr_code_generated_at = current_time
        
        # Set expiry to 1 year (365 days) from today
        ONE_YEAR_IN_DAYS = 365
        self.qr_code_expiry = current_time + timedelta(days=ONE_YEAR_IN_DAYS)
        
        return self.qr_code_expiry
    
    def is_qr_code_expired(self):
        """Check if the QR code has expired"""
        if not self.qr_code_expiry:
            return False
        from app.timezone_utils import now_comoros, ensure_comoros
        return now_comoros() > ensure_comoros(self.qr_code_expiry)

    def has_valid_technical_inspection(self):
        """Same 4-part 'is_valid' definition used elsewhere for this vehicle's
        latest technical inspection (see app/api.py: api_track / app/mobile_pay.py:
        lookup): approved by the directeur régional, validated by SmartTech, paid,
        not expired, and with no newer inspection cycle already in progress."""
        from app.timezone_utils import now_comoros

        latest = (TechnicalInspection.query
                  .filter_by(vehicle_id=self.id, status='approved')
                  .order_by(TechnicalInspection.issued_at.desc())
                  .first())
        if not latest:
            return False
        not_expired = bool(latest.expiry_date and latest.expiry_date >= now_comoros().date())
        paid = bool(latest.payment_status == 'paid')

        newer_cycle = (TechnicalInspection.query
                       .filter_by(vehicle_id=self.id)
                       .filter(TechnicalInspection.inspected_at > latest.inspected_at)
                       .order_by(TechnicalInspection.inspected_at.desc())
                       .first())
        draft = TechnicalInspectionDraft.query.filter_by(vehicle_id=self.id).first()
        new_cycle_in_progress = bool(draft or newer_cycle)

        return bool(not_expired and latest.smarttech_print_validated and paid and not new_cycle_in_progress)

    def to_dict(self):
        def format_date(value, date_format='%Y-%m-%d'):
            if not value:
                return None
            if isinstance(value, str):
                try:
                    value = datetime.fromisoformat(value)
                except Exception:
                    return value
            return value.strftime(date_format)

        return {
            'id': self.id,
            'license_plate': self.license_plate,
            'owner_name': self.owner_name,
            'owner_phone': self.owner_phone,
            'owner_island': self.owner_island,
            'owner_address': self.owner_address,
            'vehicle_type': self.vehicle_type,
            'fuel_type': self.fuel_type,
            'usage_type': self.usage_type,
            'status': self.status,
            'make': self.make,
            'model': self.model,
            'year': self.year,
            'color': self.color,
            'vin': self.vin,
            'fiscal_class': self.fiscal_class,
            'cv_class': self.cv_class,
            'nombre_chevaux': self.nombre_chevaux if self.nombre_chevaux is not None else None,
            'work_zone': self.work_zone,
            'registration_expiry': format_date(self.registration_expiry),
            'insurance_company': self.insurance_company,
            'insurance_expiry': format_date(self.insurance_expiry),
            'vignette_expiry': format_date(self.vignette_expiry),
            'vignette_payment_approved': bool(self.vignette_payment_approved),
            'vignette_payment_approved_at': self.vignette_payment_approved_at.isoformat() if self.vignette_payment_approved_at else None,
            'vignette_payment_approved_by': self.vignette_payment_approved_by,
            'vignette_payment_method': self.vignette_payment_method,
            'vignette_payment_requested_at': self.vignette_payment_requested_at.isoformat() if self.vignette_payment_requested_at else None,
            'vignette_payment_requested_by': self.vignette_payment_requested_by,
            'vignette_payment_requested_expiry': self.vignette_payment_requested_expiry.isoformat() if self.vignette_payment_requested_expiry else None,
            'vignette_last_paid_at': self.vignette_last_paid_at.isoformat() if self.vignette_last_paid_at else None,
            'vignette_last_paid_by': self.vignette_last_paid_by,
            'vignette_last_paid_vignette_amount': float(self.vignette_last_paid_vignette_amount or 0),
            'vignette_last_paid_penalty_amount': float(self.vignette_last_paid_penalty_amount or 0),
            'vignette_last_paid_fines_amount': float(self.vignette_last_paid_fines_amount or 0),
            'vignette_last_paid_qr_amount': float(self.vignette_last_paid_qr_amount or 0),
            'vignette_last_paid_total_amount': float(self.vignette_last_paid_total_amount or 0),
            'qr_code_generated_at': format_date(self.qr_code_generated_at),
            'qr_code_expiry': format_date(self.qr_code_expiry),
            'qr_pending_approval': bool(self.qr_pending_approval),
            'track_token': self.track_token,
            'registration_date': format_date(self.registration_date),
            'last_inspection_date': format_date(self.last_inspection_date),
            'created_at': format_date(self.created_at),
            'updated_at': format_date(self.updated_at, '%Y-%m-%d %H:%M:%S'),
            'notes': self.notes,
        }


def _generate_confirm_token():
    import secrets
    return secrets.token_urlsafe(24)


class Payment(db.Model):
    __tablename__ = 'payments'
    id = db.Column(db.Integer, primary_key=True)
    amount = db.Column(db.Float, nullable=False)
    currency = db.Column(db.String(10), nullable=False, default='USD')
    status = db.Column(db.String(30), nullable=False, default='pending')
    huri_payment_id = db.Column(db.String(128), nullable=True)
    # Per-payment secret returned only to the client that created this payment.
    # /pay/webhook and /pay/confirm require it to match — without it, anyone
    # who guesses/enumerates a payment id could mark someone else's fine/vignette/
    # inspection as paid without actually paying (there is no real Huri Money
    # signature check yet, since that integration isn't wired up).
    confirm_token = db.Column(db.String(64), nullable=True, default=_generate_confirm_token)
    phone_number = db.Column(db.String(20), nullable=True)
    destination_phone = db.Column(db.String(20), nullable=True)  # Huri Money account this payment's revenue is routed to (per payment type)
    license_plate = db.Column(db.String(50), nullable=False)
    owner_name = db.Column(db.String(150), nullable=False)
    payer_name = db.Column(db.String(150), nullable=True)
    payer_email = db.Column(db.String(150), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    paid_at = db.Column(db.DateTime, nullable=True)
    fines = db.Column(db.Text, nullable=True)  # JSON-encoded list of fine IDs

    def to_dict(self):
        return {
            'id': self.id,
            'amount': float(self.amount),
            'currency': self.currency,
            'status': self.status,
            'huri_payment_id': self.huri_payment_id,
            'phone_number': self.phone_number,
            'destination_phone': self.destination_phone,
            'license_plate': self.license_plate,
            'owner_name': self.owner_name,
            'payer_name': self.payer_name,
            'payer_email': self.payer_email,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'paid_at': self.paid_at.isoformat() if self.paid_at else None,
            'fines': self.fines,
        }



class VehicleHistory(db.Model):
    __tablename__ = 'vehicle_history'
    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)
    action = db.Column(db.String(200), nullable=False)
    officer = db.Column(db.String(100))
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    vehicle = db.relationship('Vehicle', backref=db.backref('history', lazy='dynamic'))

    def to_dict(self):
        return {
            'id': self.id,
            'vehicle_id': self.vehicle_id,
            'action': self.action,
            'officer': self.officer,
            'notes': self.notes,
            'created_at': self.created_at.isoformat()
        }


class VehicleEditRequest(db.Model):
    """A judiciaire's proposed edit to a vehicle, pending directeur_regional approval."""
    __tablename__ = 'vehicle_edit_requests'
    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)
    proposed_changes = db.Column(db.Text, nullable=False)  # JSON: {field: new_value}
    old_values = db.Column(db.Text, nullable=False)        # JSON: {field: old_value} snapshot at request time
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)  # pending / approved / rejected
    requested_by = db.Column(db.String(100), nullable=False)
    requested_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    reviewed_by = db.Column(db.String(100), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    review_comment = db.Column(db.Text, nullable=True)

    vehicle = db.relationship('Vehicle', backref=db.backref('edit_requests', lazy='dynamic'))

    def to_dict(self):
        has_pending_sibling = bool(
            self.vehicle and self.vehicle.edit_requests.filter_by(status='pending').first()
        )
        return {
            'id': self.id,
            'vehicle_id': self.vehicle_id,
            'license_plate': self.vehicle.license_plate if self.vehicle else None,
            'owner_name': self.vehicle.owner_name if self.vehicle else None,
            'owner_island': self.vehicle.owner_island if self.vehicle else None,
            'proposed_changes': json.loads(self.proposed_changes) if self.proposed_changes else {},
            'old_values': json.loads(self.old_values) if self.old_values else {},
            'has_signed_carte_grise': bool(
                self.vehicle and self.vehicle.carte_grise and self.vehicle.carte_grise.status == 'signee'
            ) and not has_pending_sibling,
            'status': self.status,
            'requested_by': self.requested_by,
            'requested_at': self.requested_at.strftime('%d/%m/%Y %H:%M') if self.requested_at else None,
            'reviewed_by': self.reviewed_by,
            'reviewed_at': self.reviewed_at.strftime('%d/%m/%Y %H:%M') if self.reviewed_at else None,
            'review_comment': self.review_comment,
        }


TECHNICAL_INSPECTION_ITEMS = [
    ('freins', 'Freins'),
    ('pneus', 'Pneus'),
    ('eclairage', 'Éclairage / Signalisation'),
    ('direction', 'Direction'),
    ('suspension', 'Suspension'),
    ('carrosserie', 'Carrosserie / Châssis'),
    ('pollution', 'Pollution / Émissions'),
    ('klaxon', 'Klaxon'),
    ('essuie_glaces', 'Essuie-glaces'),
    ('ceintures', 'Ceintures de sécurité'),
    ('retroviseurs', 'Rétroviseurs'),
    ('plaque', "Plaque d'immatriculation"),
]

TECHNICAL_INSPECTION_SCORE_MAX = 60


class TechnicalInspection(db.Model):
    """A judiciaire's vehicle technical-inspection report, pending directeur_regional validation.
    Once approved, it stands as a 1-year technical-inspection attestation."""
    __tablename__ = 'technical_inspections'
    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)

    checklist = db.Column(db.Text, nullable=False)  # JSON: {item_key: 'conforme'/'non_conforme'}
    observations = db.Column(db.Text)

    # Name of the inspector (from TechnicalInspectionInspector) who performed the
    # physical/visual verification, selected by the judiciaire when filling the report.
    inspector_name = db.Column(db.String(150), nullable=True)

    status = db.Column(db.String(20), nullable=False, default='pending', index=True)  # pending / approved / rejected

    inspected_by = db.Column(db.String(100), nullable=False)
    inspected_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    reviewed_by = db.Column(db.String(100), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    review_comment = db.Column(db.Text, nullable=True)

    issued_at = db.Column(db.DateTime, nullable=True)
    expiry_date = db.Column(db.Date, nullable=True)
    # Frozen from the matching TechnicalInspectionRate at draft/report time, so a
    # later rate change never retroactively changes an already-issued attestation.
    duration_months = db.Column(db.Integer, nullable=True)

    # True for a "Nouveau véhicule" inspection auto-created and pre-validated
    # at registration (see _build_preapproved_technical_inspection) — no real
    # judiciaire report/DR review happened. Kept out of the judiciaire/DR
    # "Visite Technique" admin page and its print route; only SmartTech's own
    # queue/print path ever shows or prints these.
    auto_approved = db.Column(db.Boolean, nullable=False, default=False)

    # SmartTech must validate before the attestation print button is enabled.
    smarttech_print_validated = db.Column(db.Boolean, nullable=False, default=False)
    smarttech_validated_at = db.Column(db.DateTime, nullable=True)
    smarttech_validated_by = db.Column(db.String(100), nullable=True)

    # Set the first time the attestation is actually printed (not just validated),
    # so SmartTech's "Visite Technique" page can move it out of "en attente
    # d'impression" into a separate printed/history tab.
    attestation_printed_at = db.Column(db.DateTime, nullable=True)
    attestation_printed_by = db.Column(db.String(100), nullable=True)

    # Set when validating this inspection also renewed the vehicle's QR code
    # (see api_visite_technique_validate) — lets SmartTech's "Véhicules" page
    # show this as a "Renouvellement" event with its own amount (the "Traitement
    # des données numérique" fee), without double-billing via a QRCodePayment
    # row (that fee is already collected inside price_kmf above).
    qr_renewed_at = db.Column(db.DateTime, nullable=True)
    qr_renewal_amount = db.Column(db.Numeric(10, 2), nullable=True)

    # Payment now happens AFTER approval (not at appointment booking). The
    # attestation requires BOTH smarttech_print_validated AND payment_status='paid'.
    payment_status = db.Column(db.String(20), nullable=False, default='unpaid')  # unpaid / paid
    price_kmf = db.Column(db.Numeric(10, 2), nullable=True)
    payment_channel = db.Column(db.String(20), nullable=True)  # app_citoyen / agent_huri_money
    paid_by = db.Column(db.String(100), nullable=True)
    paid_at = db.Column(db.DateTime, nullable=True)

    vehicle = db.relationship('Vehicle', backref=db.backref('technical_inspections', lazy='dynamic'))

    @property
    def score(self):
        """Score out of TECHNICAL_INSPECTION_SCORE_MAX: one equal share per conforme item."""
        checklist = json.loads(self.checklist) if self.checklist else {}
        if not TECHNICAL_INSPECTION_ITEMS:
            return 0
        conforme_count = sum(1 for v in checklist.values() if v == 'conforme')
        return round(conforme_count / len(TECHNICAL_INSPECTION_ITEMS) * TECHNICAL_INSPECTION_SCORE_MAX)

    def to_dict(self):
        checklist = json.loads(self.checklist) if self.checklist else {}
        return {
            'id': self.id,
            'vehicle_id': self.vehicle_id,
            'license_plate': self.vehicle.license_plate if self.vehicle else None,
            'owner_name': self.vehicle.owner_name if self.vehicle else None,
            'owner_island': self.vehicle.owner_island if self.vehicle else None,
            'checklist': checklist,
            'has_non_conforme': any(v == 'non_conforme' for v in checklist.values()),
            'score': self.score,
            'score_max': TECHNICAL_INSPECTION_SCORE_MAX,
            'observations': self.observations or '',
            'inspector_name': self.inspector_name,
            'status': self.status,
            'inspected_by': self.inspected_by,
            'inspected_at': self.inspected_at.strftime('%d/%m/%Y %H:%M') if self.inspected_at else None,
            'reviewed_by': self.reviewed_by,
            'reviewed_at': self.reviewed_at.strftime('%d/%m/%Y %H:%M') if self.reviewed_at else None,
            'review_comment': self.review_comment,
            'issued_at': self.issued_at.strftime('%d/%m/%Y') if self.issued_at else None,
            'expiry_date': self.expiry_date.strftime('%Y-%m-%d') if self.expiry_date else None,
            'expiry_date_display': self.expiry_date.strftime('%d/%m/%Y') if self.expiry_date else None,
            'is_expired': bool(self.expiry_date and self.expiry_date < now_comoros().date()),
            'auto_approved': bool(self.auto_approved),
            'smarttech_print_validated': bool(self.smarttech_print_validated),
            'smarttech_validated_at': self.smarttech_validated_at.strftime('%d/%m/%Y %H:%M') if self.smarttech_validated_at else None,
            'smarttech_validated_by': self.smarttech_validated_by,
            'is_printed': bool(self.attestation_printed_at),
            'attestation_printed_at': self.attestation_printed_at.strftime('%d/%m/%Y %H:%M') if self.attestation_printed_at else None,
            'attestation_printed_by': self.attestation_printed_by,
            'qr_renewed_at': self.qr_renewed_at.strftime('%d/%m/%Y %H:%M') if self.qr_renewed_at else None,
            'qr_renewal_amount': float(self.qr_renewal_amount) if self.qr_renewal_amount is not None else None,
            'payment_status': self.payment_status,
            'is_paid': self.payment_status == 'paid',
            'pending_payment': bool(self.status == 'approved' and self.payment_status != 'paid'),
            'price_kmf': float(self.price_kmf) if self.price_kmf is not None else None,
            'duration_months': self.duration_months or 12,
            'payment_channel': self.payment_channel,
            'paid_by': self.paid_by,
            'paid_at': self.paid_at.strftime('%d/%m/%Y %H:%M') if self.paid_at else None,
        }


class TechnicalInspectionInspector(db.Model):
    """A named inspector (no login) registered by a directeur_regional, who can be
    selected on a technical-inspection report as having performed the physical/visual
    verification. Simple reference list — no auth, no role."""
    __tablename__ = 'technical_inspection_inspectors'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(150), nullable=False)
    phone = db.Column(db.String(30), nullable=True)
    active = db.Column(db.Boolean, nullable=False, default=True)
    created_by = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'phone': self.phone,
            'active': bool(self.active),
        }


class TechnicalInspectionDraft(db.Model):
    """Marks that the physical/visual verification sheet has already been printed
    for a vehicle (inspector chosen, step 1 done) so re-opening the report later —
    even after leaving and re-searching the vehicle — resumes at the checklist step
    instead of asking to print again.

    Payment now happens at THIS stage — before the checklist is filled in — via the
    citizen app or a mobile-money agent, same as before but moved earlier in the
    circuit. The checklist step is blocked until payment_status='paid'. Cleared once
    the report is actually submitted (its payment fields are copied onto the new
    TechnicalInspection first, so the paid record survives)."""
    __tablename__ = 'technical_inspection_drafts'
    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, unique=True)
    inspector_name = db.Column(db.String(150), nullable=False)
    created_by = db.Column(db.String(100), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    payment_status = db.Column(db.String(20), nullable=False, default='unpaid')  # unpaid / paid
    price_kmf = db.Column(db.Numeric(10, 2), nullable=True)
    duration_months = db.Column(db.Integer, nullable=True)
    payment_channel = db.Column(db.String(20), nullable=True)  # app_citoyen / agent_huri_money / free_reinspection
    paid_by = db.Column(db.String(100), nullable=True)
    paid_at = db.Column(db.DateTime, nullable=True)

    vehicle = db.relationship('Vehicle', backref=db.backref('technical_inspection_draft', uselist=False))

    def to_dict(self):
        return {
            'id': self.id,
            'vehicle_id': self.vehicle_id,
            'license_plate': self.vehicle.license_plate if self.vehicle else None,
            'owner_name': self.vehicle.owner_name if self.vehicle else None,
            'owner_island': self.vehicle.owner_island if self.vehicle else None,
            'inspector_name': self.inspector_name,
            'created_by': self.created_by,
            'created_at': self.created_at.strftime('%d/%m/%Y %H:%M') if self.created_at else None,
            'payment_status': self.payment_status,
            'is_paid': self.payment_status == 'paid',
            'price_kmf': float(self.price_kmf) if self.price_kmf is not None else None,
            'duration_months': self.duration_months or 12,
            'payment_channel': self.payment_channel,
            'paid_by': self.paid_by,
            'paid_at': self.paid_at.strftime('%d/%m/%Y %H:%M') if self.paid_at else None,
        }


class VehicleWarning(db.Model):
    """A police-issued warning noting that a vehicle element failed after its
    technical inspection was approved (e.g. a headlight later found broken).
    Purely informational for other officers scanning the vehicle — never
    modifies the original TechnicalInspection checklist."""
    __tablename__ = 'vehicle_warnings'
    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)

    item_key = db.Column(db.String(50), nullable=False)  # matches TECHNICAL_INSPECTION_ITEMS keys
    description = db.Column(db.Text, nullable=True)

    issued_by = db.Column(db.String(100), nullable=False)
    issued_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    # Step 1 — an officer at the vehicle submits repair evidence (photo/note).
    # This alone does NOT clear the warning yet.
    repair_submitted_by = db.Column(db.String(100), nullable=True)
    repair_submitted_at = db.Column(db.DateTime, nullable=True)
    resolution_note = db.Column(db.Text, nullable=True)
    resolution_photo_filename = db.Column(db.String(255), nullable=True)

    # Step 2 — a reviewing officer checks the submitted evidence on the
    # Avertissements page and validates it. Only then does the warning
    # disappear from the vehicle detail screen and the citizen dashboard.
    resolved_by = db.Column(db.String(100), nullable=True)
    resolved_at = db.Column(db.DateTime, nullable=True)

    vehicle = db.relationship('Vehicle', backref=db.backref('warnings', lazy='dynamic'))

    def to_dict(self):
        item_label = dict(TECHNICAL_INSPECTION_ITEMS).get(self.item_key, self.item_key)
        return {
            'id': self.id,
            'vehicle_id': self.vehicle_id,
            'license_plate': self.vehicle.license_plate if self.vehicle else None,
            'owner_name': self.vehicle.owner_name if self.vehicle else None,
            'owner_island': self.vehicle.owner_island if self.vehicle else None,
            'track_token': self.vehicle.track_token if self.vehicle else None,
            'item_key': self.item_key,
            'item_label': item_label,
            'description': self.description or '',
            'issued_by': self.issued_by,
            'issued_at': self.issued_at.strftime('%d/%m/%Y %H:%M') if self.issued_at else None,
            'repair_submitted_by': self.repair_submitted_by,
            'repair_submitted_at': self.repair_submitted_at.strftime('%d/%m/%Y %H:%M') if self.repair_submitted_at else None,
            'resolution_note': self.resolution_note or '',
            'resolution_photo_url': _cloud_url(self.resolution_photo_filename, 'warning_photos'),
            'resolved_by': self.resolved_by,
            'resolved_at': self.resolved_at.strftime('%d/%m/%Y %H:%M') if self.resolved_at else None,
            'pending_validation': bool(self.repair_submitted_at and not self.resolved_at),
        }


TECHNICAL_INSPECTION_VEHICLE_TYPES = [
    ('voiture', 'Voiture'), ('pickup', 'Pick up'), ('moto', 'Moto'), ('camion', 'Camion'),
    ('minibus', 'Minibus'), ('bus', 'Bus'), ('ambulance', 'Ambulance'), ('suv', 'SUV'),
]

TECHNICAL_INSPECTION_USAGE_TYPES = [
    ('Personnelle', 'Personnelle'), ('Taxi', 'Taxi'), ('Transport public', 'Transport public'),
    ('Location', 'Location'), ('Véhicule de service', 'Véhicule de service'),
    ('Véhicule utilitaire', 'Véhicule utilitaire'), ('Transport scolaire', 'Transport scolaire'),
    ('Transport touristique', 'Transport touristique'), ('Auto-école', 'Auto-école'),
]


class TechnicalInspectionRate(db.Model):
    """Technical-inspection price, keyed by vehicle type and usage type (NULL = 'toutes')."""
    __tablename__ = 'technical_inspection_rates'
    id = db.Column(db.Integer, primary_key=True)
    vehicle_type = db.Column(db.String(50), nullable=True)
    usage_type = db.Column(db.String(50), nullable=True)
    price_kmf = db.Column(db.Numeric(10, 2), nullable=False)
    # How long the resulting attestation stays valid — 12/6/3 months, chosen
    # together with the price (e.g. a cheaper 3-month rate for taxis).
    duration_months = db.Column(db.Integer, nullable=False, default=12)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    updated_at = db.Column(db.DateTime, nullable=False, default=now_comoros, onupdate=now_comoros)

    def to_dict(self):
        return {
            'id': self.id,
            'vehicle_type': self.vehicle_type,
            'usage_type': self.usage_type,
            'price_kmf': float(self.price_kmf) if self.price_kmf is not None else 0.0,
            'duration_months': self.duration_months or 12,
            'is_active': bool(self.is_active),
            'updated_at': self.updated_at.strftime('%d/%m/%Y %H:%M') if self.updated_at else None,
        }


TECHNICAL_INSPECTION_APPOINTMENT_SLOTS = [
    '08:30', '09:30', '10:30', '11:30', '12:30', '13:30', '14:30', '15:30', '16:30',
]

TECHNICAL_INSPECTION_APPOINTMENT_SLOT_CAPACITY = 5


class TechnicalInspectionAppointment(db.Model):
    """A booked slot reservation for a technical inspection visit. The citizen pays
    for the visit in-app at booking time (channel='app_citoyen'); once paid_at is
    set, the eventual TechnicalInspectionDraft created when a judiciaire assigns an
    inspector is automatically marked paid too, skipping the payment step."""
    __tablename__ = 'technical_inspection_appointments'
    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)

    appointment_date = db.Column(db.Date, nullable=False)
    appointment_time = db.Column(db.String(5), nullable=False)  # 'HH:MM'

    price_kmf = db.Column(db.Numeric(10, 2), nullable=False, default=0)  # frozen at booking time
    duration_months = db.Column(db.Integer, nullable=True)  # frozen at booking time, alongside price_kmf
    status = db.Column(db.String(20), nullable=False, default='confirmed')  # pending_payment / confirmed / cancelled

    payment_id = db.Column(db.Integer, db.ForeignKey('payments.id'), nullable=True, index=True)
    paid_at = db.Column(db.DateTime, nullable=True)  # set once paid in-app (or immediately for a free re-visit)

    # 'app_citoyen' (booked by the citizen through the mobile app) or
    # 'judiciaire_agence' (walk-in citizen, registered in person by a judiciaire)
    channel = db.Column(db.String(20), nullable=False, default='app_citoyen')
    recorded_by = db.Column(db.String(100), nullable=True)  # judiciaire username, when channel is judiciaire_agence

    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    updated_at = db.Column(db.DateTime, nullable=False, default=now_comoros, onupdate=now_comoros)
    cancelled_at = db.Column(db.DateTime, nullable=True)

    # Set once the "2 hours before" push reminder has been sent, to avoid duplicates.
    reminder_sent = db.Column(db.Boolean, nullable=False, default=False)

    vehicle = db.relationship('Vehicle', backref=db.backref('technical_inspection_appointments', lazy='dynamic'))

    def to_dict(self):
        return {
            'id': self.id,
            'vehicle_id': self.vehicle_id,
            'license_plate': self.vehicle.license_plate if self.vehicle else None,
            'owner_name': self.vehicle.owner_name if self.vehicle else None,
            'owner_island': self.vehicle.owner_island if self.vehicle else None,
            'appointment_date': self.appointment_date.strftime('%Y-%m-%d') if self.appointment_date else None,
            'appointment_date_display': self.appointment_date.strftime('%d/%m/%Y') if self.appointment_date else None,
            'appointment_time': self.appointment_time,
            'price_kmf': float(self.price_kmf) if self.price_kmf is not None else 0.0,
            'duration_months': self.duration_months or 12,
            'status': self.status,
            'payment_id': self.payment_id,
            'is_paid': bool(self.paid_at),
            'paid_at': self.paid_at.strftime('%d/%m/%Y %H:%M') if self.paid_at else None,
            'channel': self.channel,
            'channel_display': 'App Citoyen' if self.channel == 'app_citoyen' else 'Judiciaire (agence)',
            'recorded_by': self.recorded_by,
            'created_at': self.created_at.strftime('%d/%m/%Y %H:%M') if self.created_at else None,
        }


class VehicleOwner(db.Model):
    """Mobile app owner authentication and registration"""
    __tablename__ = 'vehicle_owners'
    
    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, unique=True)
    owner_name = db.Column(db.String(100), nullable=False)
    phone = db.Column(db.String(15), nullable=False)
    is_verified = db.Column(db.Boolean, default=False)
    session_version = db.Column(db.Integer, nullable=False, default=0)
    current_device_id = db.Column(db.String(128), nullable=True)
    expo_push_token = db.Column(db.String(255), nullable=True)
    verified_at = db.Column(db.DateTime)
    last_login = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    updated_at = db.Column(db.DateTime, nullable=False, default=now_comoros, onupdate=now_comoros)
    
    vehicle = db.relationship('Vehicle', backref=db.backref('owner_account', uselist=False))
    
    def to_dict(self):
        return {
            'id': self.id,
            'vehicle_id': self.vehicle_id,
            'owner_name': self.owner_name,
            'phone': self.phone,
            'is_verified': self.is_verified,
            'session_version': self.session_version,
            'current_device_id': self.current_device_id,
            'expo_push_token': self.expo_push_token,
            'verified_at': self.verified_at.isoformat() if self.verified_at else None,
            'last_login': self.last_login.isoformat() if self.last_login else None,
            'created_at': self.created_at.isoformat() if self.created_at else None,
        }


class Fine(db.Model):
    __tablename__ = 'fines'
    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)
    amount = db.Column(db.Numeric(10,2), nullable=False)
    base_amount = db.Column(db.Numeric(10,2), nullable=True)  # original amount before weekly escalation increases
    fine_type_id = db.Column(db.Integer, db.ForeignKey('fine_types.id'), nullable=True)
    reason = db.Column(db.String(255), nullable=False)
    officer = db.Column(db.String(100))
    paid = db.Column(db.Boolean, default=False)
    paid_at = db.Column(db.DateTime)
    paid_by = db.Column(db.String(100), nullable=True)
    receipt_number = db.Column(db.String(100), nullable=True)
    notes = db.Column(db.Text)
    issued_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    photo_filename = db.Column(db.String(255), nullable=True)

    vehicle = db.relationship('Vehicle', backref=db.backref('fines', lazy='dynamic'))
    fine_type = db.relationship('FineType', backref=db.backref('fines', lazy='dynamic'))

    def to_dict(self):
        category = self.fine_type.category if self.fine_type else None
        return {
            'id': self.id,
            'vehicle_id': self.vehicle_id,
            'amount': float(self.amount),
            'base_amount': float(self.base_amount) if self.base_amount else float(self.amount),
            'fine_type_id': self.fine_type_id,
            'category_min_price': float(category.min_price) if category else None,
            'category_max_price': float(category.max_price) if category else None,
            'reason': self.reason,
            'officer': self.officer,
            'paid': self.paid,
            'paid_at': self.paid_at.isoformat() if self.paid_at else None,
            'paid_at_str': self.paid_at.strftime('%d/%m/%Y %H:%M') if self.paid_at else None,
            'paid_by': self.paid_by,
            'receipt_number': self.receipt_number,
            'notes': self.notes,
            'issued_at': self.issued_at.isoformat(),
            'issued_at_str': self.issued_at.strftime('%d/%m/%Y %H:%M') if self.issued_at else None,
            'photo_url': _cloud_url(self.photo_filename, 'fine_photos')
        }


def _delete_upload_file(filename, subdir):
    """Remove a file — from Cloudinary if it's a URL, else from local disk."""
    if not filename:
        return
    try:
        from app.cloudinary_utils import delete_file as cloud_delete
        cloud_delete(filename, local_folder=subdir)
    except Exception:
        pass


def _delete_fine_photo_file(filename):
    """Remove a fine's photo from disk, regardless of which code path marked it paid/deleted."""
    _delete_upload_file(filename, 'fine_photos')


@event.listens_for(Fine, 'before_update')
def _fine_delete_photo_on_paid(mapper, connection, target):
    """Once a fine is paid, its photo proof is no longer needed — free up disk space."""
    history = db.inspect(target).attrs.paid.history
    if history.has_changes() and target.paid and target.photo_filename:
        _delete_fine_photo_file(target.photo_filename)
        target.photo_filename = None


@event.listens_for(Fine, 'before_delete')
def _fine_delete_photo_on_delete(mapper, connection, target):
    """If a fine record is deleted outright (e.g. exoneration cleanup), don't orphan its photo."""
    _delete_fine_photo_file(target.photo_filename)


class FineArticle(db.Model):
    __tablename__ = 'fine_articles'
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(50), nullable=False)          # e.g. "Art. 234-2"
    description = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    def to_dict(self):
        return {
            'id': self.id,
            'code': self.code,
            'description': self.description,
            'created_at': self.created_at.isoformat(),
        }


class FineCategory(db.Model):
    """A price range (min/max, in KMF) that a FineType belongs to. Drives the weekly
    escalation of unpaid fines: week 1 = min_price, week N = min(min_price +
    (N-1) * weekly_increment, max_price)."""
    __tablename__ = 'fine_categories'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    min_price = db.Column(db.Numeric(10, 2), nullable=False)
    max_price = db.Column(db.Numeric(10, 2), nullable=False)
    weekly_increment = db.Column(db.Numeric(10, 2), nullable=False, default=5000)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'min_price': float(self.min_price),
            'max_price': float(self.max_price),
            'weekly_increment': float(self.weekly_increment),
            'created_at': self.created_at.isoformat(),
        }


class FineType(db.Model):
    __tablename__ = 'fine_types'
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(50), unique=True, nullable=True)
    label = db.Column(db.String(150), nullable=False)
    category_id = db.Column(db.Integer, db.ForeignKey('fine_categories.id'), nullable=False)
    article_id = db.Column(db.Integer, db.ForeignKey('fine_articles.id'), nullable=True)
    icon = db.Column(db.String(10), nullable=True)  # emoji, shown in web + mobile app
    visible_mobile = db.Column(db.Boolean, nullable=False, default=True)  # shown in the police mobile app's fine-type picker
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    article = db.relationship('FineArticle', backref='fine_types', lazy=True)
    category = db.relationship('FineCategory', backref='fine_types', lazy=True)

    def __repr__(self):
        return f'<FineType {self.label} (category {self.category_id})>'

    def to_dict(self):
        return {
            'id': self.id,
            'code': self.code,
            'label': self.label,
            'category_id': self.category_id,
            'category_name': self.category.name if self.category else None,
            'category_min_price': float(self.category.min_price) if self.category else None,
            'category_max_price': float(self.category.max_price) if self.category else None,
            'article_id': self.article_id,
            'article_code': self.article.code if self.article else None,
            'icon': self.icon,
            'visible_mobile': bool(self.visible_mobile),
            'created_at': self.created_at.isoformat(),
        }


class Insurance(db.Model):
    __tablename__ = 'insurances'
    id = db.Column(db.Integer, primary_key=True)
    company_name = db.Column(db.String(150), nullable=False, unique=True)
    phone = db.Column(db.String(30), nullable=True)
    island = db.Column(db.String(50), nullable=True)  # Grande Comore, Anjouan, Moheli
    address = db.Column(db.String(255), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    updated_at = db.Column(db.DateTime, nullable=False, default=now_comoros, onupdate=now_comoros)

    def __repr__(self):
        return f'<Insurance {self.company_name}>'

    def to_dict(self):
        return {
            'id': self.id,
            'company_name': self.company_name,
            'phone': self.phone,
            'island': self.island,
            'address': self.address,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None
        }


class InsuranceAccount(db.Model, UserMixin):
    """Represents an insurance company account with login credentials"""
    __tablename__ = 'insurance_accounts'
    id = db.Column(db.Integer, primary_key=True)
    insurance_id = db.Column(db.Integer, db.ForeignKey('insurances.id'), nullable=False, index=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(128), nullable=False)
    contact_person = db.Column(db.String(150), nullable=True)
    contact_email = db.Column(db.String(150), nullable=True)
    contact_phone = db.Column(db.String(30), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    attestation_template = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    updated_at = db.Column(db.DateTime, nullable=False, default=now_comoros, onupdate=now_comoros)

    insurance = db.relationship('Insurance', backref=db.backref('accounts', lazy=True))
    
    def set_password(self, password):
        self.password_hash = generate_password_hash(password)
    
    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def get_id(self):
        """Return a typed session ID to avoid collisions with regular users."""
        return f'insurance:{self.id}'
    
    def __repr__(self):
        return f'<InsuranceAccount {self.username}>'
    
    @property
    def is_insurance_account(self):
        """Property to easily check if user is an insurance account"""
        return True
    
    def to_dict(self):
        return {
            'id': self.id,
            'insurance_id': self.insurance_id,
            'insurance_name': self.insurance.company_name if self.insurance else None,
            'username': self.username,
            'contact_person': self.contact_person,
            'contact_email': self.contact_email,
            'contact_phone': self.contact_phone,
            'is_active': self.is_active,
            'created_at': self.created_at.isoformat() if self.created_at else None
        }


class QRCodePayment(db.Model):
    """Tracks QR code activation and renewal payments managed by Smart Development."""
    __tablename__ = 'qr_code_payments'
    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)
    # 'activation' = first QR code for a new vehicle
    # 'renewal'    = renewing an expired QR code
    payment_type = db.Column(db.String(20), nullable=False)
    amount = db.Column(db.Float, nullable=False, default=0.0)
    status = db.Column(db.String(20), nullable=False, default='paid')  # 'pending' | 'paid'
    paid_at = db.Column(db.DateTime, nullable=True)
    recorded_by = db.Column(db.String(80), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    vehicle = db.relationship('Vehicle', backref=db.backref('qr_payments', lazy='dynamic'))

    def to_dict(self):
        return {
            'id': self.id,
            'vehicle_id': self.vehicle_id,
            'license_plate': self.vehicle.license_plate if self.vehicle else None,
            'owner_name': self.vehicle.owner_name if self.vehicle else None,
            'payment_type': self.payment_type,
            'amount': float(self.amount),
            'status': self.status,
            'paid_at': self.paid_at.strftime('%d/%m/%Y %H:%M') if self.paid_at else None,
            'recorded_by': self.recorded_by,
            'notes': self.notes,
            'created_at': self.created_at.strftime('%d/%m/%Y %H:%M') if self.created_at else None,
        }


class SmartTechAccount(db.Model, UserMixin):
    """Smart Development agency account — independent finance dashboard login."""
    __tablename__ = 'smart_tech_accounts'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(128), nullable=False)
    full_name = db.Column(db.String(150), nullable=True)
    email = db.Column(db.String(150), nullable=True)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    employee_id = db.Column(db.Integer, db.ForeignKey('st_employees.id'), nullable=True, unique=True)
    employee = db.relationship('Employee', backref=db.backref('account', uselist=False))
    role = db.Column(db.String(20), nullable=False, default='admin')

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def get_id(self):
        return f'smarttech:{self.id}'

    @property
    def is_smart_tech(self):
        return True

    def __repr__(self):
        return f'<SmartTechAccount {self.username}>'


class VehicleInsuranceAssignment(db.Model):
    """Links vehicles to insurance accounts for management"""
    __tablename__ = 'vehicle_insurance_assignments'
    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)
    insurance_account_id = db.Column(db.Integer, db.ForeignKey('insurance_accounts.id'), nullable=False, index=True)
    assigned_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    assigned_by = db.Column(db.String(100), nullable=True)  # Username who assigned it
    notes = db.Column(db.Text)
    driver_license_numbers = db.Column(db.Text)  # JSON array of license number strings
    
    vehicle = db.relationship('Vehicle', backref=db.backref('insurance_assignments', lazy=True))
    insurance_account = db.relationship('InsuranceAccount', backref=db.backref('vehicle_assignments', lazy=True))
    
    __table_args__ = (db.UniqueConstraint('vehicle_id', 'insurance_account_id', name='unique_vehicle_insurance'),)
    
    def __repr__(self):
        return f'<VehicleInsuranceAssignment {self.vehicle_id} -> {self.insurance_account_id}>'
    
    def to_dict(self):
        return {
            'id': self.id,
            'vehicle_id': self.vehicle_id,
            'insurance_account_id': self.insurance_account_id,
            'assigned_at': self.assigned_at.isoformat() if self.assigned_at else None,
            'assigned_by': self.assigned_by,
            'notes': self.notes,
            'driver_license_numbers': self.driver_license_numbers
        }


class ExoneratedVehicle(db.Model):
    __tablename__ = 'exonerated_vehicles'
    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, unique=True)
    reason = db.Column(db.String(255), nullable=False)
    added_by = db.Column(db.String(100), nullable=True)
    notes = db.Column(db.Text)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    vehicle = db.relationship('Vehicle', backref=db.backref('exoneration', uselist=False, lazy=True))

    def __repr__(self):
        return f'<ExoneratedVehicle {self.vehicle_id}>'

    def to_dict(self):
        return {
            'id': self.id,
            'vehicle_id': self.vehicle_id,
            'license_plate': self.vehicle.license_plate if self.vehicle else None,
            'owner_name': self.vehicle.owner_name if self.vehicle else None,
            'reason': self.reason,
            'added_by': self.added_by,
            'notes': self.notes,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'created_at_str': self.created_at.strftime('%d/%m/%Y %H:%M') if self.created_at else None
        }

class Phone(db.Model):
    __tablename__ = 'phones'
    id = db.Column(db.Integer, primary_key=True)
    phone_code = db.Column(db.String(20), unique=True, nullable=True)  # Compact ID like TP00001
    color = db.Column(db.String(100), nullable=True)
    brand = db.Column(db.String(100), nullable=False)
    model = db.Column(db.String(100), nullable=False)
    island = db.Column(db.String(50), nullable=True)  # Grande Comore, Anjouan, Moheli
    status = db.Column(db.String(30), nullable=False, default='active')  # 'active' or 'inactive'
    qr_code_data = db.Column(db.String(255), nullable=True)  # Dynamic QR code data (changes daily)
    qr_code_generated_at = db.Column(db.DateTime, nullable=True)  # When QR code was last generated
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    notes = db.Column(db.Text, nullable=True)

    def generate_qr_code(self):
        """Generate a new QR code for this phone"""
        import uuid
        from app.timezone_utils import now_comoros
        self.qr_code_data = f"{self.phone_code}_{uuid.uuid4().hex[:12]}"
        self.qr_code_generated_at = now_comoros()
        return self.qr_code_data

    def to_dict(self):
        return {
            'id': self.id,
            'phone_code': self.phone_code,
            'color': self.color,
            'brand': self.brand,
            'model': self.model,
            'island': self.island,
            'status': self.status,
            'qr_code_data': self.qr_code_data if self.qr_code_data else self.phone_code,
            'qr_code_generated_at': self.qr_code_generated_at.isoformat() if self.qr_code_generated_at else None,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'created_at_str': self.created_at.strftime('%d/%m/%Y %H:%M') if self.created_at else None,
            'notes': self.notes,
        }


class PhoneUsage(db.Model):
    __tablename__ = 'phone_usages'
    id = db.Column(db.Integer, primary_key=True)
    phone_id = db.Column(db.Integer, db.ForeignKey('phones.id'), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    checkout_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    checkin_at = db.Column(db.DateTime, nullable=True)  # NULL if not returned yet
    notes = db.Column(db.Text, nullable=True)

    # Relationships
    phone = db.relationship('Phone', backref='usages')
    user = db.relationship('User', backref='phone_usages')

    def to_dict(self):
        return {
            'id': self.id,
            'phone_id': self.phone_id,
            'phone_code': self.phone.phone_code if self.phone else None,
            'phone_brand': self.phone.brand if self.phone else None,
            'phone_model': self.phone.model if self.phone else None,
            'user_id': self.user_id,
            'user_username': self.user.username if self.user else None,
            'user_email': self.user.email if self.user else None,
            'user_role': self.user.role if self.user else None,
            'checkout_at': self.checkout_at.isoformat() if self.checkout_at else None,
            'checkout_at_str': self.checkout_at.strftime('%d/%m/%Y %H:%M') if self.checkout_at else None,
            'checkin_at': self.checkin_at.isoformat() if self.checkin_at else None,
            'checkin_at_str': self.checkin_at.strftime('%d/%m/%Y %H:%M') if self.checkin_at else None,
            'is_active': self.checkin_at is None,
            'notes': self.notes,
        }


class PhotoSubmission(db.Model):
    __tablename__ = 'photo_submissions'
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=True, index=True)
    license_plate = db.Column(db.String(20), nullable=True)
    description = db.Column(db.Text, nullable=True)
    photo_filename = db.Column(db.String(255), nullable=False)
    photo_path = db.Column(db.String(500), nullable=False)
    status = db.Column(db.String(20), default='pending', index=True)  # pending, approved, rejected, resolved
    submitted_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    reviewed_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    review_notes = db.Column(db.Text, nullable=True)
    
    # Relationships
    submitter = db.relationship('User', foreign_keys=[user_id], backref='photo_submissions')
    vehicle = db.relationship('Vehicle', backref='photo_submissions')
    reviewer = db.relationship('User', foreign_keys=[reviewed_by])
    
    def to_dict(self):
        return {
            'id': self.id,
            'user_id': self.user_id,
            'submitter_username': self.submitter.username if self.submitter else None,
            'submitter_full_name': self.submitter.full_name if self.submitter else None,
            'vehicle_id': self.vehicle_id,
            'license_plate': self.license_plate,
            'description': self.description,
            'photo_filename': self.photo_filename,
            'status': self.status,
            'submitted_at': self.submitted_at.isoformat() if self.submitted_at else None,
            'submitted_at_str': self.submitted_at.strftime('%d/%m/%Y %H:%M') if self.submitted_at else None,
            'reviewed_by': self.reviewed_by,
            'reviewer_username': self.reviewer.username if self.reviewer else None,
            'reviewed_at': self.reviewed_at.isoformat() if self.reviewed_at else None,
            'reviewed_at_str': self.reviewed_at.strftime('%d/%m/%Y %H:%M') if self.reviewed_at else None,
            'review_notes': self.review_notes,
            'vehicle_type': self.vehicle.vehicle_type if self.vehicle else None,
            'usage_type': self.vehicle.usage_type if self.vehicle else None,
            'photo_url': _cloud_url(self.photo_filename, 'photo_submissions'),
        }


class VignetteRate(db.Model):
    """Vignette pricing rules based on fiscal class, CV class, fuel, and age"""
    __tablename__ = 'vignette_rates'
    
    id = db.Column(db.Integer, primary_key=True)
    fiscal_class = db.Column(db.String(10), nullable=True)  # A, B, C, D or NULL for all
    cv_class = db.Column(db.String(20), nullable=True)  # 0-5 CV, 6-9 CV, 10-12 CV, 12 CV et + or NULL for all
    fuel_type = db.Column(db.String(50), nullable=True)  # Essence, Gazoil, Electric or NULL for all
    vehicle_age_min = db.Column(db.Integer, nullable=True, default=0)  # Min age in years
    vehicle_age_max = db.Column(db.Integer, nullable=True)  # Max age in years (NULL for unlimited)
    price_kmf = db.Column(db.Numeric(10, 2), nullable=False)  # Price in KMF
    annual_ds = db.Column(db.Numeric(10, 2), nullable=True, default=1000)  # Annual DS (Droits de Stationnement) in KMF
    description = db.Column(db.String(255), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    updated_at = db.Column(db.DateTime, nullable=False, default=now_comoros, onupdate=now_comoros)
    
    def __repr__(self):
        return f'<VignetteRate {self.fiscal_class}/{self.cv_class}/{self.fuel_type}>'
    
    def to_dict(self):
        price = float(self.price_kmf) if self.price_kmf else 0.0
        annual_ds = float(self.annual_ds) if self.annual_ds else 1000.0
        return {
            'id': self.id,
            'fiscal_class': self.fiscal_class,
            'cv_class': self.cv_class,
            'fuel_type': self.fuel_type,
            'vehicle_age_min': self.vehicle_age_min,
            'vehicle_age_max': self.vehicle_age_max,
            'price_kmf': price,
            'annual_ds': annual_ds,
            'total_price_kmf': price + annual_ds,
            'description': self.description,
            'is_active': self.is_active,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
        }


class VehicleTransfer(db.Model):
    """Record of vehicle ownership transfers requested by owners"""
    __tablename__ = 'vehicle_transfers'
    
    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=False, index=True)
    current_owner_phone = db.Column(db.String(15), nullable=False)  # Phone of current owner making the request
    new_owner_phone = db.Column(db.String(15), nullable=False)  # Phone of new owner (may not be registered yet)
    new_owner_name = db.Column(db.String(100), nullable=True)  # Name of new owner if known
    transfer_type = db.Column(db.String(50), nullable=False)  # 'sale', 'gift', 'inheritance', 'other'
    reason = db.Column(db.Text, nullable=True)  # Details about the transfer reason
    identity_document_path = db.Column(db.String(255), nullable=True)  # Path to uploaded identity document (PDF or image)
    status = db.Column(db.String(20), default='pending', index=True)  # 'pending', 'approved', 'rejected', 'completed'
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    processed_at = db.Column(db.DateTime, nullable=True)
    processed_by = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=True, index=True)  # Admin who processed it
    notes = db.Column(db.Text, nullable=True)  # Admin notes
    
    vehicle = db.relationship('Vehicle', backref='transfers')
    processor = db.relationship('User', foreign_keys=[processed_by])
    
    def to_dict(self):
        return {
            'id': self.id,
            'vehicle_id': self.vehicle_id,
            'current_owner_phone': self.current_owner_phone,
            'current_owner_name': (self.vehicle.owner_name or '') if self.vehicle else '',
            'new_owner_phone': self.new_owner_phone,
            'new_owner_name': self.new_owner_name,
            'transfer_type': self.transfer_type,
            'reason': self.reason,
            'identity_document_path': self.identity_document_path,
            'identity_document_url': _cloud_url(self.identity_document_path, 'identity_documents'),
            'status': self.status,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'processed_at': self.processed_at.isoformat() if self.processed_at else None,
            'processed_by': self.processed_by,
            'processor_username': self.processor.username if self.processor else None,
            'notes': self.notes,
        }


class PenaltyRate(db.Model):
    """Penalty pricing based on days late for vignette renewal"""
    __tablename__ = 'penalty_rates'
    
    id = db.Column(db.Integer, primary_key=True)
    days_late_min = db.Column(db.Integer, nullable=False)  # Minimum days late
    days_late_max = db.Column(db.Integer, nullable=False)  # Maximum days late
    penalty_per_day = db.Column(db.Numeric(10, 2), nullable=False)  # Penalty amount per day in KMF
    description = db.Column(db.String(255), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    updated_at = db.Column(db.DateTime, nullable=False, default=now_comoros, onupdate=now_comoros)
    
    __table_args__ = (
        db.UniqueConstraint('days_late_min', 'days_late_max', name='unique_penalty_range'),
    )
    
    def __repr__(self):
        return f'<PenaltyRate {self.days_late_min}-{self.days_late_max} days>'
    
    def to_dict(self):
        return {
            'id': self.id,
            'days_late_min': self.days_late_min,
            'days_late_max': self.days_late_max,
            'penalty_per_day': float(self.penalty_per_day),
            'description': self.description,
            'is_active': self.is_active,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
        }


class VignetteSetting(db.Model):
    """Global vignette renewal settings — single-row table (singleton)."""
    __tablename__ = 'vignette_settings'

    id = db.Column(db.Integer, primary_key=True)
    renewal_opening_date = db.Column(db.Date, nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True, default=now_comoros, onupdate=now_comoros)
    updated_by = db.Column(db.String(80), nullable=True)

    @classmethod
    def get(cls):
        """Return the singleton row, creating it if it doesn't exist."""
        setting = cls.query.first()
        if not setting:
            setting = cls()
            db.session.add(setting)
            db.session.commit()
        return setting

    def to_dict(self):
        return {
            'renewal_opening_date': self.renewal_opening_date.isoformat() if self.renewal_opening_date else None,
            'updated_at': self.updated_at.isoformat() if self.updated_at else None,
            'updated_by': self.updated_by,
        }


class Subscription(db.Model):
    """Smart Development recurring cost subscriptions."""
    __tablename__ = 'st_subscriptions'

    id           = db.Column(db.Integer, primary_key=True)
    name         = db.Column(db.String(120), nullable=False)
    sub_type     = db.Column(db.String(80),  nullable=False)
    frequency    = db.Column(db.String(30),  nullable=False)
    amount       = db.Column(db.Float, nullable=False, default=0.0)
    payment_mode = db.Column(db.String(20), nullable=False, default='manuel')  # automatique / manuel
    phone_id     = db.Column(db.Integer, db.ForeignKey('phones.id'), nullable=True)
    notes        = db.Column(db.Text, nullable=True)
    is_active    = db.Column(db.Boolean, nullable=False, default=True)
    start_date   = db.Column(db.Date, nullable=True)
    last_paid_at = db.Column(db.DateTime, nullable=True)
    last_paid_by = db.Column(db.String(80), nullable=True)
    created_at   = db.Column(db.DateTime, nullable=False, default=now_comoros)
    created_by   = db.Column(db.String(80), nullable=True)
    employee_id  = db.Column(db.Integer, db.ForeignKey('st_employees.id'), nullable=True)
    phone        = db.relationship('Phone',     backref=db.backref('subscriptions', lazy=True), foreign_keys=[phone_id])
    employee     = db.relationship('Employee',  backref=db.backref('subscriptions', lazy=True), foreign_keys=[employee_id])

    _MONTHLY_FACTOR = {
        'hebdomadaire':  52 / 12,
        'mensuelle':     1,
        'trimestrielle': 1 / 3,
        'semestrielle':  1 / 6,
        'annuelle':      1 / 12,
        'ponctuelle':    0,
    }

    _NEXT_DUE_DELTA = {
        'hebdomadaire':  {'weeks': 1},
        'mensuelle':     {'months': 1},
        'trimestrielle': {'months': 3},
        'semestrielle':  {'months': 6},
        'annuelle':      {'years': 1},
    }

    def monthly_cost(self):
        return self.amount * self._MONTHLY_FACTOR.get(self.frequency, 1)

    def _build_delta(self):
        delta_kwargs = self._NEXT_DUE_DELTA.get(self.frequency)
        if not delta_kwargs:
            return None
        try:
            from dateutil.relativedelta import relativedelta
            return relativedelta(**delta_kwargs)
        except ImportError:
            from datetime import timedelta
            approx = {'weeks': 7, 'months': 30, 'years': 365}
            return timedelta(days=sum(approx.get(k, 30) * v for k, v in delta_kwargs.items()))

    def next_payment_date(self):
        """Next upcoming debit date (>= today) for automatic subscriptions."""
        delta = self._build_delta()
        if delta is None:
            return None
        base = self.start_date
        if base is None:
            return None
        from app.timezone_utils import now_comoros
        today = now_comoros().date()
        d = base
        while d < today:
            d = d + delta
        return d

    def next_manual_due_date(self):
        """Next due date for manual subscriptions: last_paid_at + delta, or start_date if never paid."""
        delta = self._build_delta()
        if delta is None:
            return None
        if self.last_paid_at:
            return self.last_paid_at.date() + delta
        return self.start_date

    def last_debit_date(self):
        """Date of the most recent past debit (next_payment_date − one period).
        Returns None when the first debit hasn't happened yet."""
        npd = self.next_payment_date()
        if npd is None or npd == self.start_date:
            return None
        delta = self._build_delta()
        if delta is None:
            return None
        return npd - delta

    def is_payment_due(self):
        """Return True when this manual subscription needs a new payment."""
        if self.payment_mode == 'automatique':
            return False
        if self.frequency == 'ponctuelle':
            return self.last_paid_at is None
        if self.last_paid_at is None:
            return True
        from app.timezone_utils import now_comoros, ensure_comoros
        delta = self._build_delta()
        if delta is None:
            return False
        return now_comoros() >= ensure_comoros(self.last_paid_at) + delta

    def to_dict(self):
        return {
            'id':           self.id,
            'name':         self.name,
            'sub_type':     self.sub_type,
            'frequency':    self.frequency,
            'amount':       self.amount,
            'payment_mode': self.payment_mode,
            'phone_id':       self.phone_id,
            'phone_label':    (f"{self.phone.phone_code} — {self.phone.brand} {self.phone.model}" if self.phone else None),
            'employee_id':    self.employee_id,
            'employee_label':  (f"{self.employee.full_name} — {self.employee.position}" if self.employee else None),
            'employee_island': (self.employee.island if self.employee else None),
            'employee_phone':  (self.employee.phone if self.employee else None),
            'employee_hire_date': (self.employee.hire_date.strftime('%d/%m/%Y') if self.employee and self.employee.hire_date else None),
            'notes':        self.notes,
            'is_active':    self.is_active,
            'monthly_cost': round(self.monthly_cost(), 2),
            'is_due':       self.is_payment_due(),
            'start_date':        self.start_date.strftime('%d/%m/%Y') if self.start_date else None,
            'start_date_iso':    self.start_date.isoformat() if self.start_date else None,
            'next_payment_date': (
                (self.next_manual_due_date().strftime('%d/%m/%Y') if self.next_manual_due_date() else None)
                if self.payment_mode == 'manuel'
                else (self.next_payment_date().strftime('%d/%m/%Y') if self.next_payment_date() else None)
            ),
            'last_debit_date':   self.last_debit_date().strftime('%d/%m/%Y') if self.last_debit_date() else None,
            'last_paid_at': self.last_paid_at.strftime('%d/%m/%Y %H:%M') if self.last_paid_at else None,
            'last_paid_by': self.last_paid_by,
            'created_at':   self.created_at.strftime('%d/%m/%Y') if self.created_at else None,
            'created_by':   self.created_by,
        }


class Employee(db.Model):
    """Smart Development employee registry."""
    __tablename__ = 'st_employees'

    id         = db.Column(db.Integer, primary_key=True)
    first_name = db.Column(db.String(80),  nullable=False)
    last_name  = db.Column(db.String(80),  nullable=False)
    phone      = db.Column(db.String(30),  nullable=True)
    email      = db.Column(db.String(120), nullable=True)
    island     = db.Column(db.String(50),  nullable=True)
    position   = db.Column(db.String(100), nullable=False)
    salary     = db.Column(db.Float, nullable=False, default=0.0)
    hire_date  = db.Column(db.Date, nullable=True)
    status     = db.Column(db.String(20),  nullable=False, default='actif')
    notes      = db.Column(db.Text, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    created_by = db.Column(db.String(80), nullable=True)

    POSITIONS = [
        'Directeur', 'Responsable technique', 'Technicien',
        'Commercial', 'Comptable', 'Secrétaire', 'Agent de terrain', 'Autre',
    ]
    ISLANDS = ['Grande Comore', 'Anjouan', 'Moheli']

    @property
    def full_name(self):
        return f'{self.first_name} {self.last_name}'

    def to_dict(self):
        return {
            'id':         self.id,
            'first_name': self.first_name,
            'last_name':  self.last_name,
            'full_name':  self.full_name,
            'phone':      self.phone,
            'email':      self.email,
            'island':     self.island,
            'position':   self.position,
            'salary':     self.salary,
            'hire_date':     self.hire_date.strftime('%d/%m/%Y') if self.hire_date else None,
            'hire_date_iso': self.hire_date.isoformat()          if self.hire_date else None,
            'status':     self.status,
            'notes':      self.notes,
            'created_at': self.created_at.strftime('%d/%m/%Y')  if self.created_at else None,
            'created_by': self.created_by,
            'account_id':       self.account.id        if self.account else None,
            'account_username': self.account.username  if self.account else None,
            'account_active':   self.account.is_active if self.account else None,
            'account_role':     self.account.role      if self.account else None,
        }


class Expense(db.Model):
    """Smart Development one-off expenses (purchases, travel, training, etc.)."""
    __tablename__ = 'st_expenses'

    id           = db.Column(db.Integer, primary_key=True)
    description  = db.Column(db.String(200), nullable=False)
    category     = db.Column(db.String(80),  nullable=False)
    amount       = db.Column(db.Float, nullable=False, default=0.0)
    expense_date = db.Column(db.Date, nullable=False)
    vendor       = db.Column(db.String(120), nullable=True)
    notes        = db.Column(db.Text, nullable=True)
    created_at   = db.Column(db.DateTime, nullable=False, default=now_comoros)
    created_by   = db.Column(db.String(80), nullable=True)

    CATEGORIES = [
        'Achat produit',
        'Équipement',
        'Déplacement',
        'Formation',
        'Maintenance',
        'Logiciel',
        'Fournitures',
        'Autre',
    ]

    def to_dict(self):
        return {
            'id':           self.id,
            'description':  self.description,
            'category':     self.category,
            'amount':       self.amount,
            'expense_date': self.expense_date.strftime('%d/%m/%Y') if self.expense_date else None,
            'expense_date_iso': self.expense_date.isoformat() if self.expense_date else None,
            'vendor':       self.vendor,
            'notes':        self.notes,
            'created_at':   self.created_at.strftime('%d/%m/%Y') if self.created_at else None,
            'created_by':   self.created_by,
        }


class StockItem(db.Model):
    """Smart Development sellable item catalog (name, unit price, quantity on hand)."""
    __tablename__ = 'st_stock_items'

    id              = db.Column(db.Integer, primary_key=True)
    name            = db.Column(db.String(150), nullable=False)
    price           = db.Column(db.Float, nullable=False, default=0.0)
    quantity        = db.Column(db.Integer, nullable=False, default=0)
    alert_threshold = db.Column(db.Integer, nullable=False, default=5)
    notes           = db.Column(db.Text, nullable=True)
    created_at      = db.Column(db.DateTime, nullable=False, default=now_comoros)
    updated_at      = db.Column(db.DateTime, nullable=False, default=now_comoros, onupdate=now_comoros)
    created_by      = db.Column(db.String(80), nullable=True)

    @property
    def is_low_stock(self):
        return self.quantity <= self.alert_threshold

    def to_dict(self):
        return {
            'id':              self.id,
            'name':            self.name,
            'price':           self.price,
            'quantity':        self.quantity,
            'alert_threshold': self.alert_threshold,
            'is_low_stock':    self.is_low_stock,
            'notes':           self.notes,
            'created_at':      self.created_at.strftime('%d/%m/%Y %H:%M') if self.created_at else None,
            'created_by':      self.created_by,
        }


class StockSale(db.Model):
    """A recorded sale of a StockItem — decrements stock and generates a receipt."""
    __tablename__ = 'st_stock_sales'

    id             = db.Column(db.Integer, primary_key=True)
    stock_item_id  = db.Column(db.Integer, db.ForeignKey('st_stock_items.id'), nullable=False, index=True)
    item_name      = db.Column(db.String(150), nullable=False)  # snapshot, survives item edits/deletion
    quantity       = db.Column(db.Integer, nullable=False)
    unit_price     = db.Column(db.Float, nullable=False)        # price at time of sale
    total_amount   = db.Column(db.Float, nullable=False)
    customer_name  = db.Column(db.String(150), nullable=True)
    sold_at        = db.Column(db.DateTime, nullable=False, default=now_comoros)
    sold_by        = db.Column(db.String(80), nullable=True)

    stock_item = db.relationship('StockItem', backref=db.backref('sales', lazy='dynamic'))

    def to_dict(self):
        return {
            'id':            self.id,
            'stock_item_id': self.stock_item_id,
            'item_name':     self.item_name,
            'quantity':      self.quantity,
            'unit_price':    self.unit_price,
            'total_amount':  self.total_amount,
            'customer_name': self.customer_name,
            'sold_at':       self.sold_at.strftime('%d/%m/%Y %H:%M') if self.sold_at else None,
            'sold_by':       self.sold_by,
        }


class SmartTechSetting(db.Model):
    """Key-value config store for Smart Development parameters."""
    __tablename__ = 'st_settings'

    id         = db.Column(db.Integer, primary_key=True)
    key        = db.Column(db.String(60), unique=True, nullable=False)
    value      = db.Column(db.String(200), nullable=False, default='0')
    updated_at = db.Column(db.DateTime, nullable=False, default=now_comoros, onupdate=now_comoros)

    @staticmethod
    def get(key, default=0):
        row = SmartTechSetting.query.filter_by(key=key).first()
        if not row:
            return default
        try:
            f = float(row.value)
            return int(f) if f == int(f) else f
        except (ValueError, TypeError):
            return row.value

    @staticmethod
    def set(key, value):
        row = SmartTechSetting.query.filter_by(key=key).first()
        if row:
            row.value = str(value)
            row.updated_at = now_comoros()
        else:
            db.session.add(SmartTechSetting(key=key, value=str(value)))
        db.session.commit()


class PhotoSubmissionReason(db.Model):
    __tablename__ = 'photo_submission_reasons'
    id = db.Column(db.Integer, primary_key=True)
    label = db.Column(db.String(200), nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    sort_order = db.Column(db.Integer, default=0, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    def to_dict(self):
        return {
            'id': self.id,
            'label': self.label,
            'is_active': self.is_active,
            'sort_order': self.sort_order,
        }


class DriverLicense(db.Model):
    __tablename__ = 'driver_licenses'
    id = db.Column(db.Integer, primary_key=True)
    license_number = db.Column(db.String(50), unique=True, nullable=False, index=True)
    holder_name = db.Column(db.String(150), nullable=False)   # nom de famille
    holder_firstname = db.Column(db.String(100))              # prénom
    holder_phone = db.Column(db.String(30))
    nin          = db.Column(db.String(50), nullable=True, index=True)
    holder_island = db.Column(db.String(50))
    holder_address = db.Column(db.String(255))
    nationalite = db.Column(db.String(100))
    sexe = db.Column(db.String(10))  # 'masculin' | 'feminin'
    points = db.Column(db.Integer, nullable=False, default=12)
    date_of_birth = db.Column(db.Date)
    lieu_naissance = db.Column(db.String(150))
    centre_immatriculation = db.Column(db.String(150))
    blood_group = db.Column(db.String(10), nullable=True)  # 'A+', 'A-', 'B+', 'B-', 'AB+', 'AB-', 'O+', 'O-'
    type_permis = db.Column(db.String(20), nullable=False, default='permanent')  # 'permanent' | 'temporaire'
    categories = db.Column(db.String(100))  # comma-separated: "A,B,C"
    category_details = db.Column(db.Text, nullable=True)  # JSON: {"A": {"identifiant": "...", "date": "YYYY-MM-DD"}, ...}
    issue_date = db.Column(db.Date)
    expiry_date = db.Column(db.Date)
    status = db.Column(db.String(20), nullable=False, default='actif')  # actif, suspendu, revoque, expire
    photo_filename = db.Column(db.String(255))
    notes = db.Column(db.Text)
    created_by = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    updated_at = db.Column(db.DateTime, nullable=False, default=now_comoros, onupdate=now_comoros)
    # Links this license to a citizen app account (VehicleOwner.phone is the stable
    # identity across that person's vehicles), so it can show on their dashboard.
    registered_phone = db.Column(db.String(20), nullable=True, unique=True, index=True)
    registered_at = db.Column(db.DateTime, nullable=True)
    # SmartTech must validate before the biometric card print button is enabled for admins.
    smarttech_print_validated = db.Column(db.Boolean, nullable=False, default=False)
    smarttech_validated_at = db.Column(db.DateTime, nullable=True)
    smarttech_validated_by = db.Column(db.String(100), nullable=True)

    @property
    def photo_url(self):
        return _cloud_url(self.photo_filename, 'license_photos') or ''

    @property
    def is_expired(self):
        if not self.expiry_date:
            return False
        return self.expiry_date < now_comoros().date()

    def missing_required_fields_for_print(self):
        """Fields required for a valid biometric card print. Used to block an
        automatic print request from being created for an incomplete license
        (e.g. missing photo) rather than sending SmartTech a card that can't
        actually be printed properly."""
        missing = []
        if not self.photo_filename:
            missing.append('photo')
        if not (self.holder_firstname or '').strip():
            missing.append('prénom')
        if not self.date_of_birth:
            missing.append('date de naissance')
        if not (self.categories or '').strip():
            missing.append('catégories')
        return missing

    def to_dict(self):
        try:
            category_details = json.loads(self.category_details) if self.category_details else {}
        except (ValueError, TypeError):
            category_details = {}
        return {
            'id': self.id,
            'license_number': self.license_number,
            'holder_name': self.holder_name,
            'holder_firstname': self.holder_firstname or '',
            'holder_phone': self.holder_phone or '',
            'nin': self.nin or '',
            'holder_island': self.holder_island or '',
            'holder_address': self.holder_address or '',
            'nationalite': self.nationalite or '',
            'sexe': self.sexe or '',
            'blood_group': self.blood_group or '',
            'points': self.points if self.points is not None else 12,
            'date_of_birth': self.date_of_birth.strftime('%Y-%m-%d') if self.date_of_birth else '',
            'lieu_naissance': self.lieu_naissance or '',
            'centre_immatriculation': self.centre_immatriculation or '',
            'type_permis': self.type_permis or 'permanent',
            'categories': self.categories or '',
            'category_details': category_details,
            'issue_date': self.issue_date.strftime('%Y-%m-%d') if self.issue_date else '',
            'expiry_date': self.expiry_date.strftime('%Y-%m-%d') if self.expiry_date else '',
            'status': self.status,
            'photo_filename': self.photo_filename or '',
            'photo_url': self.photo_url,
            'notes': self.notes or '',
            'created_by': self.created_by or '',
            'created_at': self.created_at.strftime('%d/%m/%Y %H:%M') if self.created_at else '',
            'updated_at': self.updated_at.strftime('%d/%m/%Y %H:%M') if self.updated_at else '',
            'is_expired': self.is_expired,
            'registered_phone': self.registered_phone or '',
            'registered_at': self.registered_at.strftime('%d/%m/%Y %H:%M') if self.registered_at else '',
            'smarttech_print_validated': bool(self.smarttech_print_validated),
            'smarttech_validated_at': self.smarttech_validated_at.strftime('%d/%m/%Y %H:%M') if self.smarttech_validated_at else '',
            'smarttech_validated_by': self.smarttech_validated_by or '',
        }


class LicenseEditRequest(db.Model):
    """An employé's proposed edit to a driver's license, pending directeur technique/général approval."""
    __tablename__ = 'license_edit_requests'
    id = db.Column(db.Integer, primary_key=True)
    license_id = db.Column(db.Integer, db.ForeignKey('driver_licenses.id'), nullable=False, index=True)
    proposed_changes = db.Column(db.Text, nullable=False)  # JSON: {field: new_value}
    old_values = db.Column(db.Text, nullable=False)        # JSON: {field: old_value} snapshot at request time
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)  # pending / approved / rejected
    requested_by = db.Column(db.String(100), nullable=False)
    requested_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    reviewed_by = db.Column(db.String(100), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)
    review_comment = db.Column(db.Text, nullable=True)

    license = db.relationship('DriverLicense', backref=db.backref('edit_requests', lazy='dynamic'))

    def to_dict(self):
        return {
            'id': self.id,
            'license_id': self.license_id,
            'license_number': self.license.license_number if self.license else None,
            'holder_name': self.license.holder_name if self.license else None,
            'holder_island': self.license.holder_island if self.license else None,
            'proposed_changes': json.loads(self.proposed_changes) if self.proposed_changes else {},
            'old_values': json.loads(self.old_values) if self.old_values else {},
            'status': self.status,
            'requested_by': self.requested_by,
            'requested_at': self.requested_at.strftime('%d/%m/%Y %H:%M') if self.requested_at else None,
            'reviewed_by': self.reviewed_by,
            'reviewed_at': self.reviewed_at.strftime('%d/%m/%Y %H:%M') if self.reviewed_at else None,
            'review_comment': self.review_comment,
        }


class LicenseAddRequest(db.Model):
    """An employé's submission of an existing driver's license to digitize via
    'Ajouter un permis existant', required for employés based in Anjouan or
    Mohéli. Two-stage approval: Directeur Technique vérifie d'abord (pending ->
    verified / rejected), puis Directeur Général valide les vérifiées (verified
    -> approved, qui crée le DriverLicense). No DriverLicense row exists until
    approved, so a pending/verified submission never shows up anywhere else in
    the app (search, stats, fines, print...)."""
    __tablename__ = 'license_add_requests'
    id = db.Column(db.Integer, primary_key=True)
    submitted_data = db.Column(db.Text, nullable=False)  # JSON: same fields as POST /api/licenses
    photo_filename = db.Column(db.String(255), nullable=True)
    status = db.Column(db.String(20), nullable=False, default='pending')  # pending / verified / rejected / approved
    requested_by = db.Column(db.String(100), nullable=False)
    requested_island = db.Column(db.String(50), nullable=True)
    requested_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    verified_by = db.Column(db.String(100), nullable=True)
    verified_at = db.Column(db.DateTime, nullable=True)
    rejected_by = db.Column(db.String(100), nullable=True)
    rejected_at = db.Column(db.DateTime, nullable=True)
    rejection_reason = db.Column(db.Text, nullable=True)
    approved_by = db.Column(db.String(100), nullable=True)
    approved_at = db.Column(db.DateTime, nullable=True)
    license_id = db.Column(db.Integer, db.ForeignKey('driver_licenses.id'), nullable=True)  # set once approved

    license = db.relationship('DriverLicense', backref=db.backref('add_requests', lazy='dynamic'))

    @property
    def photo_url(self):
        return _cloud_url(self.photo_filename, 'license_photos')

    def to_dict(self):
        data = json.loads(self.submitted_data) if self.submitted_data else {}
        return {
            'id': self.id,
            'data': data,
            'license_number': data.get('license_number'),
            'holder_name': data.get('holder_name'),
            'holder_firstname': data.get('holder_firstname'),
            'holder_island': data.get('holder_island'),
            'photo_url': self.photo_url,
            'status': self.status,
            'requested_by': self.requested_by,
            'requested_island': self.requested_island,
            'requested_at': self.requested_at.strftime('%d/%m/%Y %H:%M') if self.requested_at else None,
            'verified_by': self.verified_by,
            'verified_at': self.verified_at.strftime('%d/%m/%Y %H:%M') if self.verified_at else None,
            'rejected_by': self.rejected_by,
            'rejected_at': self.rejected_at.strftime('%d/%m/%Y %H:%M') if self.rejected_at else None,
            'rejection_reason': self.rejection_reason,
            'approved_by': self.approved_by,
            'approved_at': self.approved_at.strftime('%d/%m/%Y %H:%M') if self.approved_at else None,
            'license_id': self.license_id,
        }


class LicensePrintRequest(db.Model):
    __tablename__ = 'license_print_requests'
    id           = db.Column(db.Integer, primary_key=True)
    license_id   = db.Column(db.Integer, db.ForeignKey('driver_licenses.id'), nullable=False, index=True)
    requested_by = db.Column(db.String(100), nullable=False)
    requested_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    status       = db.Column(db.String(20), nullable=False, default='pending', index=True)  # pending | printed | cancelled
    printed_by   = db.Column(db.String(100))
    printed_at   = db.Column(db.DateTime)
    unit_price   = db.Column(db.Float, nullable=False, default=0)
    notes        = db.Column(db.Text)

    license = db.relationship('DriverLicense', backref=db.backref('print_requests', lazy='dynamic'))

    def to_dict(self):
        lic = self.license
        return {
            'id':           self.id,
            'license_id':   self.license_id,
            'license_number': lic.license_number if lic else '',
            'holder_name':    lic.holder_name    if lic else '',
            'holder_firstname': lic.holder_firstname if lic else '',
            'type_permis':  lic.type_permis      if lic else '',
            'categories':   lic.categories       if lic else '',
            'photo_filename': lic.photo_filename  if lic else '',
            'photo_url':      lic.photo_url       if lic else '',
            'requested_by': self.requested_by,
            'requested_at': self.requested_at.strftime('%d/%m/%Y %H:%M') if self.requested_at else '',
            'status':       self.status,
            'printed_by':   self.printed_by or '',
            'printed_at':   self.printed_at.strftime('%d/%m/%Y %H:%M') if self.printed_at else '',
            'unit_price':   self.unit_price or 0,
            'notes':        self.notes or '',
            'smarttech_validated_by': (lic.smarttech_validated_by or '') if lic else '',
            'smarttech_validated_at': (lic.smarttech_validated_at.strftime('%d/%m/%Y %H:%M') if lic.smarttech_validated_at else '') if lic else '',
        }


LICENCE_PRO_ACTIVITES = {
    'taxi_ville': {
        'label': 'Taxi ville',
        'print_title': 'Licence Professionnelle de conducteur de Taxi',
    },
    'transport_commun': {
        'label': 'Transport en commun de personnes',
        'print_title': 'Licence Professionnelle de conducteur de Transport Publique',
    },
    'proprietaire_exploitant': {
        'label': 'Conducteur propriétaire exploitant',
        'print_title': 'Licence Professionnelle de conducteur de propriétaire exploitant',
    },
}


class LicenceProRequest(db.Model):
    """A 'Licence Professionnelle' (taxi driver permit) request for an existing
    DriverLicense holder. Workflow: directeur_technique creates it (en_attente_paiement)
    → a Mobile Money agent collects payment (pending) → directeur_general validates it
    (validated, DG signature now applies) → directeur_technique prints it (printed) →
    shows up in 'Licence Pro Complet'."""
    __tablename__ = 'licence_pro_requests'
    id              = db.Column(db.Integer, primary_key=True)
    license_id      = db.Column(db.Integer, db.ForeignKey('driver_licenses.id'), nullable=False, index=True)
    lp_number       = db.Column(db.String(50), unique=True, nullable=False, index=True)
    activite_type   = db.Column(db.String(30), nullable=True)  # taxi_ville | transport_commun | proprietaire_exploitant
    zone_activite   = db.Column(db.String(255), nullable=False)
    validity_date   = db.Column(db.Date, nullable=False)
    status          = db.Column(db.String(20), nullable=False, default='en_attente_paiement', index=True)  # en_attente_paiement | pending | validated | printed
    requested_by    = db.Column(db.String(100), nullable=False)
    requested_at    = db.Column(db.DateTime, nullable=False, default=now_comoros)
    amount          = db.Column(db.Float, nullable=True)  # snapshot of LicenceProSetting.price_for(activite_type) at creation
    paid            = db.Column(db.Boolean, nullable=False, default=False)
    paid_at         = db.Column(db.DateTime, nullable=True)
    paid_by         = db.Column(db.String(100), nullable=True)  # mobile money agent username
    receipt_number  = db.Column(db.String(100), nullable=True)
    validated_by    = db.Column(db.String(100), nullable=True)
    validated_at    = db.Column(db.DateTime, nullable=True)
    printed_by      = db.Column(db.String(100), nullable=True)
    printed_at      = db.Column(db.DateTime, nullable=True)
    notes           = db.Column(db.Text, nullable=True)
    # Reprint sub-workflow (only relevant once status == 'printed'): DT requests a
    # reprint → DG approves it → DT can print again; the approval is consumed (reset
    # to None) once that reprint happens, so each further reprint needs a new cycle.
    reprint_status        = db.Column(db.String(20), nullable=True)  # None | pending | approved
    reprint_requested_by  = db.Column(db.String(100), nullable=True)
    reprint_requested_at  = db.Column(db.DateTime, nullable=True)
    reprint_approved_by   = db.Column(db.String(100), nullable=True)
    reprint_approved_at   = db.Column(db.DateTime, nullable=True)
    # Printing itself moved to Smart Tech (like the driver's license biometric
    # card): once the DG validates (status='validated'), Smart Tech must
    # validate it again here before the print button unlocks on their side —
    # the DT's own print page stays read-only (see dgrtr_licence_pro_print).
    smarttech_print_validated = db.Column(db.Boolean, nullable=False, default=False)
    smarttech_validated_by    = db.Column(db.String(100), nullable=True)
    smarttech_validated_at    = db.Column(db.DateTime, nullable=True)
    smarttech_print_price     = db.Column(db.Float, nullable=True)  # snapshot of licence_pro_print_price at validation

    license = db.relationship('DriverLicense', backref=db.backref('licence_pro_requests', lazy='dynamic'))

    def to_dict(self):
        lic = self.license
        return {
            'id':              self.id,
            'license_id':      self.license_id,
            'license_number':  lic.license_number if lic else '',
            'holder_name':     lic.holder_name if lic else '',
            'holder_firstname': lic.holder_firstname if lic else '',
            'date_of_birth':   lic.date_of_birth.strftime('%d/%m/%Y') if (lic and lic.date_of_birth) else '',
            'lieu_naissance':  lic.lieu_naissance if lic else '',
            'photo_url':       lic.photo_url if lic else '',
            'lp_number':       self.lp_number,
            'activite_type':   self.activite_type or '',
            'activite_label':  LICENCE_PRO_ACTIVITES.get(self.activite_type, {}).get('label', ''),
            'zone_activite':   self.zone_activite,
            'validity_date':   self.validity_date.strftime('%d/%m/%Y') if self.validity_date else '',
            'validity_date_iso': self.validity_date.isoformat() if self.validity_date else '',
            'status':          self.status,
            'requested_by':    self.requested_by,
            'requested_at':    self.requested_at.strftime('%d/%m/%Y %H:%M') if self.requested_at else '',
            'amount':          float(self.amount) if self.amount is not None else 0,
            'paid':            self.paid,
            'paid_at':         self.paid_at.strftime('%d/%m/%Y %H:%M') if self.paid_at else '',
            'paid_by':         self.paid_by or '',
            'receipt_number':  self.receipt_number or '',
            'validated_by':    self.validated_by or '',
            'validated_at':    self.validated_at.strftime('%d/%m/%Y %H:%M') if self.validated_at else '',
            'printed_by':      self.printed_by or '',
            'printed_at':      self.printed_at.strftime('%d/%m/%Y %H:%M') if self.printed_at else '',
            'notes':           self.notes or '',
            'reprint_status':       self.reprint_status or '',
            'reprint_requested_by': self.reprint_requested_by or '',
            'reprint_requested_at': self.reprint_requested_at.strftime('%d/%m/%Y %H:%M') if self.reprint_requested_at else '',
            'reprint_approved_by':  self.reprint_approved_by or '',
            'reprint_approved_at':  self.reprint_approved_at.strftime('%d/%m/%Y %H:%M') if self.reprint_approved_at else '',
            'smarttech_print_validated': self.smarttech_print_validated,
            'smarttech_validated_by':    self.smarttech_validated_by or '',
            'smarttech_validated_at':    self.smarttech_validated_at.strftime('%d/%m/%Y %H:%M') if self.smarttech_validated_at else '',
            'smarttech_print_price':     float(self.smarttech_print_price) if self.smarttech_print_price is not None else 0,
        }


class MoralityInquiry(db.Model):
    """Enquête de moralité menée par la police — condition préalable à une demande
    de Licence Professionnelle. Une fois validée (result='passed') et tant qu'elle
    n'est pas expirée ni consommée, elle apparaît côté Directeur Technique dans
    'Nouvelle demande' ; créer la LicenceProRequest la consomme définitivement."""
    __tablename__ = 'morality_inquiries'
    id = db.Column(db.Integer, primary_key=True)
    license_id = db.Column(db.Integer, db.ForeignKey('driver_licenses.id'), nullable=False, index=True)
    activite_type = db.Column(db.String(30), nullable=True)  # taxi_ville | transport_commun | proprietaire_exploitant
    result = db.Column(db.String(20), nullable=False)  # 'passed' | 'failed'
    notes = db.Column(db.Text, nullable=True)
    checked_by = db.Column(db.String(100), nullable=False)
    checked_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    expires_at = db.Column(db.DateTime, nullable=True)
    attestation_number = db.Column(db.String(50), unique=True, nullable=True)
    consumed_at = db.Column(db.DateTime, nullable=True)
    consumed_by_request_id = db.Column(db.Integer, db.ForeignKey('licence_pro_requests.id'), nullable=True)

    license = db.relationship('DriverLicense', backref=db.backref('morality_inquiries', lazy='dynamic'))

    @property
    def is_expired(self):
        if not self.expires_at:
            return False
        from app.timezone_utils import ensure_comoros
        return now_comoros() > ensure_comoros(self.expires_at)

    @property
    def is_usable(self):
        return self.result == 'passed' and not self.consumed_at and not self.is_expired

    def to_dict(self):
        lic = self.license
        return {
            'id': self.id,
            'license_id': self.license_id,
            'license_number': lic.license_number if lic else '',
            'holder_name': lic.holder_name if lic else '',
            'holder_firstname': lic.holder_firstname if lic else '',
            'holder_island': lic.holder_island if lic else '',
            'photo_url': lic.photo_url if lic else '',
            'activite_type': self.activite_type or '',
            'activite_label': LICENCE_PRO_ACTIVITES.get(self.activite_type, {}).get('label', ''),
            'result': self.result,
            'notes': self.notes or '',
            'checked_by': self.checked_by,
            'checked_at': self.checked_at.strftime('%d/%m/%Y %H:%M') if self.checked_at else '',
            'expires_at': self.expires_at.strftime('%d/%m/%Y') if self.expires_at else '',
            'is_expired': self.is_expired,
            'attestation_number': self.attestation_number or '',
            'consumed_at': self.consumed_at.strftime('%d/%m/%Y %H:%M') if self.consumed_at else '',
            'is_usable': self.is_usable,
        }


class LicenceProSetting(db.Model):
    """Singleton: Directeur Général-configured validity duration (in years) for each
    Licence Professionnelle activité type. Drives the auto-computed validity_date on
    LicenceProRequest creation/edit — DT no longer picks the date manually."""
    __tablename__ = 'licence_pro_settings'
    id = db.Column(db.Integer, primary_key=True)
    validity_years_taxi_ville = db.Column(db.Integer, nullable=False, default=1)
    validity_years_transport_commun = db.Column(db.Integer, nullable=False, default=1)
    validity_years_proprietaire_exploitant = db.Column(db.Integer, nullable=False, default=1)
    price_taxi_ville = db.Column(db.Float, nullable=False, default=0)
    price_transport_commun = db.Column(db.Float, nullable=False, default=0)
    price_proprietaire_exploitant = db.Column(db.Float, nullable=False, default=0)
    # Durée de validité (en mois) d'une enquête de moralité validée par la police,
    # avant qu'elle ne puisse plus être utilisée pour créer une demande de LP.
    morality_validity_months = db.Column(db.Integer, nullable=False, default=6)

    @classmethod
    def get(cls):
        obj = cls.query.first()
        if not obj:
            obj = cls()
            db.session.add(obj)
            db.session.commit()
        return obj

    def years_for(self, activite_type):
        return {
            'taxi_ville': self.validity_years_taxi_ville,
            'transport_commun': self.validity_years_transport_commun,
            'proprietaire_exploitant': self.validity_years_proprietaire_exploitant,
        }.get(activite_type, 1)

    def price_for(self, activite_type):
        return {
            'taxi_ville': self.price_taxi_ville,
            'transport_commun': self.price_transport_commun,
            'proprietaire_exploitant': self.price_proprietaire_exploitant,
        }.get(activite_type, 0)

    def to_dict(self):
        return {
            'taxi_ville': self.validity_years_taxi_ville,
            'transport_commun': self.validity_years_transport_commun,
            'proprietaire_exploitant': self.validity_years_proprietaire_exploitant,
            'price_taxi_ville': self.price_taxi_ville or 0,
            'price_transport_commun': self.price_transport_commun or 0,
            'price_proprietaire_exploitant': self.price_proprietaire_exploitant or 0,
            'morality_validity_months': self.morality_validity_months or 6,
        }


class PointReductionArticle(db.Model):
    __tablename__ = 'point_reduction_articles'
    id          = db.Column(db.Integer, primary_key=True)
    code        = db.Column(db.String(50), nullable=False)   # e.g. "Art. R234-2"
    description = db.Column(db.Text, nullable=True)
    created_at  = db.Column(db.DateTime, nullable=False, default=now_comoros)

    def to_dict(self):
        return {
            'id': self.id,
            'code': self.code,
            'description': self.description,
            'created_at': self.created_at.isoformat(),
        }


class PointReductionCategory(db.Model):
    """A price range (min/max, in KMF) that a point-reduction reason ("classe de
    contravention") belongs to. Drives the weekly escalation of unpaid license fines,
    mirroring FineCategory for vehicle fines: week 1 = min_price, week N =
    min(min_price + (N-1) * weekly_increment, max_price)."""
    __tablename__ = 'point_reduction_categories'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(100), nullable=False)
    min_price = db.Column(db.Numeric(10, 2), nullable=False)
    max_price = db.Column(db.Numeric(10, 2), nullable=False)
    weekly_increment = db.Column(db.Numeric(10, 2), nullable=False, default=5000)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'min_price': float(self.min_price),
            'max_price': float(self.max_price),
            'weekly_increment': float(self.weekly_increment),
            'created_at': self.created_at.isoformat(),
        }


class PointReductionReason(db.Model):
    __tablename__ = 'point_reduction_reasons'
    id               = db.Column(db.Integer, primary_key=True)
    label            = db.Column(db.String(200), nullable=False)
    points_to_deduct = db.Column(db.Integer, nullable=False, default=1)
    article_id       = db.Column(db.Integer, db.ForeignKey('point_reduction_articles.id'), nullable=True)
    category_id      = db.Column(db.Integer, db.ForeignKey('point_reduction_categories.id'), nullable=True)
    icon             = db.Column(db.String(10), nullable=True)  # emoji, shown in the reasons table
    created_at       = db.Column(db.DateTime, nullable=False, default=now_comoros)

    article = db.relationship('PointReductionArticle', backref='reasons', lazy=True)
    category = db.relationship('PointReductionCategory', backref='reasons', lazy=True)

    def to_dict(self):
        return {
            'id': self.id,
            'label': self.label,
            'points_to_deduct': self.points_to_deduct,
            'article_id': self.article_id,
            'article_code': self.article.code if self.article else None,
            'category_id': self.category_id,
            'category_name': self.category.name if self.category else None,
            'category_min_price': float(self.category.min_price) if self.category else None,
            'category_max_price': float(self.category.max_price) if self.category else None,
            'icon': self.icon,
        }


class LicenseStatusRule(db.Model):
    __tablename__ = 'license_status_rules'
    id        = db.Column(db.Integer, primary_key=True)
    status    = db.Column(db.String(20), nullable=False)   # 'suspendu' | 'revoque'
    operator  = db.Column(db.String(5),  nullable=False, default='lte')  # 'lte' | 'eq'
    threshold = db.Column(db.Integer,    nullable=False)

    def to_dict(self):
        return {'id': self.id, 'status': self.status, 'operator': self.operator, 'threshold': self.threshold}


class PointReductionHistory(db.Model):
    __tablename__ = 'point_reduction_history'
    id              = db.Column(db.Integer, primary_key=True)
    license_id      = db.Column(db.Integer, db.ForeignKey('driver_licenses.id', ondelete='CASCADE'), nullable=False, index=True)
    reason_label    = db.Column(db.String(200), nullable=False)
    points_deducted = db.Column(db.Integer, nullable=False)
    points_before   = db.Column(db.Integer, nullable=False)
    points_after    = db.Column(db.Integer, nullable=False)
    created_by      = db.Column(db.String(100))
    created_at      = db.Column(db.DateTime, nullable=False, default=now_comoros)

    def to_dict(self):
        from datetime import timedelta
        from app.timezone_utils import now_comoros, ensure_comoros
        is_reset = self.points_after > self.points_before
        in_window = bool(self.created_at) and now_comoros() <= ensure_comoros(self.created_at) + timedelta(days=7)
        return {
            'id':              self.id,
            'license_id':      self.license_id,
            'reason_label':    self.reason_label,
            'points_deducted': self.points_deducted,
            'points_before':   self.points_before,
            'points_after':    self.points_after,
            'created_by':      self.created_by,
            'created_at':      self.created_at.strftime('%d/%m/%Y %H:%M') if self.created_at else None,
            'is_reset':        is_reset,
            'reclaimable':     (not is_reset) and in_window,
        }


class LicenseFine(db.Model):
    """A fine tied to a driver's license point reduction — the license-system
    counterpart of `Fine` (which is tied to a Vehicle). Created automatically when
    a point reduction is applied for a reason that has a `PointReductionCategory`
    priced; escalates weekly like vehicle fines (see app/tasks.py)."""
    __tablename__ = 'license_fines'
    id = db.Column(db.Integer, primary_key=True)
    license_id = db.Column(db.Integer, db.ForeignKey('driver_licenses.id'), nullable=False, index=True)
    amount = db.Column(db.Numeric(10, 2), nullable=False)
    base_amount = db.Column(db.Numeric(10, 2), nullable=True)
    reason_id = db.Column(db.Integer, db.ForeignKey('point_reduction_reasons.id'), nullable=True)
    reason_label = db.Column(db.String(255), nullable=False)
    history_id = db.Column(db.Integer, db.ForeignKey('point_reduction_history.id'), nullable=True, index=True)
    officer = db.Column(db.String(100))
    paid = db.Column(db.Boolean, default=False)
    paid_at = db.Column(db.DateTime)
    paid_by = db.Column(db.String(100), nullable=True)
    receipt_number = db.Column(db.String(100), nullable=True)
    notes = db.Column(db.Text)
    issued_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    license = db.relationship('DriverLicense', backref=db.backref('fines', lazy='dynamic'))
    reason = db.relationship('PointReductionReason', backref=db.backref('fines', lazy='dynamic'))

    def to_dict(self):
        from datetime import timedelta
        from app.timezone_utils import now_comoros as _now_comoros, ensure_comoros as _ensure_comoros
        category = self.reason.category if self.reason else None
        in_window = bool(self.issued_at) and _now_comoros() <= _ensure_comoros(self.issued_at) + timedelta(days=7)
        return {
            'id': self.id,
            'license_id': self.license_id,
            'license_number': self.license.license_number if self.license else None,
            'holder_name': self.license.holder_name if self.license else None,
            'holder_firstname': self.license.holder_firstname if self.license else None,
            'amount': float(self.amount),
            'base_amount': float(self.base_amount) if self.base_amount else float(self.amount),
            'reason_id': self.reason_id,
            'history_id': self.history_id,
            'reclaimable': bool(self.history_id) and not self.paid and in_window,
            'category_min_price': float(category.min_price) if category else None,
            'category_max_price': float(category.max_price) if category else None,
            'reason_label': self.reason_label,
            'officer': self.officer,
            'paid': self.paid,
            'paid_at': self.paid_at.isoformat() if self.paid_at else None,
            'paid_at_str': self.paid_at.strftime('%d/%m/%Y %H:%M') if self.paid_at else None,
            'paid_by': self.paid_by,
            'receipt_number': self.receipt_number,
            'notes': self.notes,
            'issued_at': self.issued_at.isoformat(),
            'issued_at_str': self.issued_at.strftime('%d/%m/%Y %H:%M') if self.issued_at else None,
        }


class LicenseSetting(db.Model):
    __tablename__ = 'license_settings'
    id                   = db.Column(db.Integer, primary_key=True)
    initial_points       = db.Column(db.Integer, nullable=False, default=12)
    temp_validity_months = db.Column(db.Integer, nullable=False, default=12)
    permanent_validity_years = db.Column(db.Integer, nullable=False, default=10)
    directeur_general_name = db.Column(db.String(150), nullable=True)
    directeur_signature_filename = db.Column(db.String(255), nullable=True)
    category_validity = db.Column(db.Text, nullable=True)
    renewal_dossier_fee = db.Column(db.Float, nullable=False, default=0)
    renewal_license_price = db.Column(db.Float, nullable=False, default=0)
    new_dossier_fee = db.Column(db.Float, nullable=False, default=0)
    new_license_price = db.Column(db.Float, nullable=False, default=0)

    @property
    def directeur_signature_url(self):
        return _cloud_url(self.directeur_signature_filename, 'signatures') or ''

    @staticmethod
    def get():
        s = LicenseSetting.query.first()
        if not s:
            s = LicenseSetting()
            db.session.add(s)
            db.session.commit()
        return s

    def to_dict(self):
        try:
            cat_validity = json.loads(self.category_validity) if self.category_validity else {}
        except (ValueError, TypeError):
            cat_validity = {}
        return {
            'initial_points':       self.initial_points,
            'temp_validity_months': self.temp_validity_months,
            'permanent_validity_years': self.permanent_validity_years,
            'directeur_general_name': self.directeur_general_name or '',
            'directeur_signature_filename': self.directeur_signature_filename or '',
            'directeur_signature_url': self.directeur_signature_url,
            'category_validity': cat_validity,
            'renewal_dossier_fee': self.renewal_dossier_fee or 0,
            'renewal_license_price': self.renewal_license_price or 0,
            'new_dossier_fee': self.new_dossier_fee or 0,
            'new_license_price': self.new_license_price or 0,
        }


class HuriDestinationSetting(db.Model):
    """Singleton config: which Huri Money account (phone number) receives the revenue
    for each mobile payment type, so fines/vignette/QR renewal income can be kept
    separate once real Huri Money payouts are wired up (currently a stub/simulation)."""
    __tablename__ = 'huri_destination_settings'
    id                = db.Column(db.Integer, primary_key=True)
    fine_phone        = db.Column(db.String(20), nullable=True)
    fine_phone_updated_at = db.Column(db.DateTime, nullable=True)
    fine_phone_updated_by = db.Column(db.String(80), nullable=True)
    vignette_phone    = db.Column(db.String(20), nullable=True)
    vignette_phone_updated_at = db.Column(db.DateTime, nullable=True)
    vignette_phone_updated_by = db.Column(db.String(80), nullable=True)
    qr_renewal_phone  = db.Column(db.String(20), nullable=True)
    qr_renewal_phone_updated_at = db.Column(db.DateTime, nullable=True)
    qr_renewal_phone_updated_by = db.Column(db.String(80), nullable=True)
    carte_grise_phone = db.Column(db.String(20), nullable=True)
    carte_grise_phone_updated_at = db.Column(db.DateTime, nullable=True)
    carte_grise_phone_updated_by = db.Column(db.String(80), nullable=True)
    permis_phone      = db.Column(db.String(20), nullable=True)
    permis_phone_updated_at = db.Column(db.DateTime, nullable=True)
    permis_phone_updated_by = db.Column(db.String(80), nullable=True)
    visite_technique_phone      = db.Column(db.String(20), nullable=True)
    visite_technique_phone_updated_at = db.Column(db.DateTime, nullable=True)
    visite_technique_phone_updated_by = db.Column(db.String(80), nullable=True)

    @staticmethod
    def get():
        s = HuriDestinationSetting.query.first()
        if not s:
            s = HuriDestinationSetting()
            db.session.add(s)
            db.session.commit()
        return s

    def phone_for(self, payment_type):
        return {
            'fine': self.fine_phone,
            'vignette': self.vignette_phone,
            'qr_renewal': self.qr_renewal_phone,
            'carte_grise': self.carte_grise_phone,
            'permis': self.permis_phone,
            'visite_technique': self.visite_technique_phone,
        }.get(payment_type)

    def to_dict(self):
        def fmt(dt):
            return dt.strftime('%d/%m/%Y %H:%M') if dt else None
        return {
            'fine_phone': self.fine_phone or '',
            'fine_phone_updated_at': fmt(self.fine_phone_updated_at),
            'fine_phone_updated_by': self.fine_phone_updated_by,
            'vignette_phone': self.vignette_phone or '',
            'vignette_phone_updated_at': fmt(self.vignette_phone_updated_at),
            'vignette_phone_updated_by': self.vignette_phone_updated_by,
            'qr_renewal_phone': self.qr_renewal_phone or '',
            'qr_renewal_phone_updated_at': fmt(self.qr_renewal_phone_updated_at),
            'qr_renewal_phone_updated_by': self.qr_renewal_phone_updated_by,
            'carte_grise_phone': self.carte_grise_phone or '',
            'carte_grise_phone_updated_at': fmt(self.carte_grise_phone_updated_at),
            'carte_grise_phone_updated_by': self.carte_grise_phone_updated_by,
            'permis_phone': self.permis_phone or '',
            'permis_phone_updated_at': fmt(self.permis_phone_updated_at),
            'permis_phone_updated_by': self.permis_phone_updated_by,
            'visite_technique_phone': self.visite_technique_phone or '',
            'visite_technique_phone_updated_at': fmt(self.visite_technique_phone_updated_at),
            'visite_technique_phone_updated_by': self.visite_technique_phone_updated_by,
        }


class HuriDestinationPhoneHistory(db.Model):
    """Audit log of changes to Huri Money destination phone numbers, one row per change,
    so admins can see who changed which number and when (per payment type)."""
    __tablename__ = 'huri_destination_phone_history'
    id         = db.Column(db.Integer, primary_key=True)
    field      = db.Column(db.String(20), nullable=False)  # 'fine_phone' | 'vignette_phone' | 'qr_renewal_phone'
    old_value  = db.Column(db.String(20), nullable=True)
    new_value  = db.Column(db.String(20), nullable=True)
    changed_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    changed_by = db.Column(db.String(80), nullable=True)

    def to_dict(self):
        return {
            'id': self.id,
            'old_value': self.old_value or '—',
            'new_value': self.new_value or '—',
            'changed_at': self.changed_at.strftime('%d/%m/%Y %H:%M') if self.changed_at else None,
            'changed_by': self.changed_by,
        }


class PendingPhoneChange(db.Model):
    """A requested change to a Huri Money destination phone number, awaiting confirmation
    via a code sent out-of-band (email) to a server-side-only address. Only applied once
    confirmed, so a single compromised/malicious admin account cannot redirect payment
    revenue on its own — the confirmation channel is outside the in-app account system."""
    __tablename__ = 'pending_phone_changes'
    id           = db.Column(db.Integer, primary_key=True)
    field        = db.Column(db.String(20), nullable=False)  # 'fine_phone' | 'vignette_phone'
    old_value    = db.Column(db.String(20), nullable=True)
    new_value    = db.Column(db.String(20), nullable=True)
    code_hash    = db.Column(db.String(255), nullable=False)
    attempts     = db.Column(db.Integer, nullable=False, default=0)
    requested_by = db.Column(db.String(80), nullable=True)
    requested_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    expires_at   = db.Column(db.DateTime, nullable=False)
    consumed     = db.Column(db.Boolean, nullable=False, default=False)

    MAX_ATTEMPTS = 5

    def set_code(self, code):
        self.code_hash = generate_password_hash(code)

    def check_code(self, code):
        return check_password_hash(self.code_hash, code)

    @property
    def is_expired(self):
        from app.timezone_utils import ensure_comoros
        return now_comoros() > ensure_comoros(self.expires_at)


alert_vehicles = db.Table(
    'alert_vehicles',
    db.Column('alert_id', db.Integer, db.ForeignKey('alerts.id'), primary_key=True),
    db.Column('vehicle_id', db.Integer, db.ForeignKey('vehicles.id'), primary_key=True),
)


class Alert(db.Model):
    __tablename__ = 'alerts'

    ALERT_TYPE_LABELS = {
        'accident':              'Accident',
        'recherche_vehicule':    'Recherche de véhicule',
        'route_construction':    'Route en construction',
        'evenement_circulation': 'Évènement bloquant la circulation',
        'travaux_planifies':     'Travaux planifiés',
        'autre':                 'Autre',
    }
    ISLANDS = ['Grande Comore', 'Anjouan', 'Moheli']
    NATIONAL = 'National'  # special island value: visible on all three islands
    ISLAND_OPTIONS = ISLANDS + [NATIONAL]
    VEHICLE_LINK_TYPES = ('accident', 'recherche_vehicule')  # alert types that link to vehicles in the database
    ZONE_TYPES = ('route_construction', 'evenement_circulation', 'travaux_planifies')  # alert types that show the zone field

    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(255), nullable=False)
    alert_type = db.Column(db.String(50), nullable=False)
    custom_type_label = db.Column(db.String(100), nullable=True)  # used when alert_type == 'autre'
    island = db.Column(db.String(50), nullable=False)
    zone = db.Column(db.String(255), nullable=True)
    description = db.Column(db.Text, nullable=True)
    contact_phones = db.Column(db.Text, nullable=True)  # comma-separated phone numbers to call if the vehicle is found (recherche_vehicule)
    is_pinned = db.Column(db.Boolean, nullable=False, default=False)  # pinned alerts show first in the citizen app
    send_notification = db.Column(db.Boolean, nullable=False, default=False)
    starts_at = db.Column(db.DateTime, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=True)
    manually_expired = db.Column(db.Boolean, nullable=False, default=False)
    created_by = db.Column(db.String(100), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    photos = db.relationship('AlertPhoto', backref='alert', lazy='dynamic', cascade='all, delete-orphan')
    vehicles = db.relationship('Vehicle', secondary='alert_vehicles', lazy='dynamic')

    @property
    def is_expired(self):
        if self.manually_expired:
            return True
        if self.expires_at is None:
            return False
        from app.timezone_utils import ensure_comoros
        return now_comoros() > ensure_comoros(self.expires_at)

    def to_dict(self):
        photos = self.photos.order_by(AlertPhoto.id.asc()).all()
        primary = next((p for p in photos if p.is_primary), photos[0] if photos else None)
        label = self.custom_type_label if (self.alert_type == 'autre' and self.custom_type_label) \
            else self.ALERT_TYPE_LABELS.get(self.alert_type, self.alert_type)
        return {
            'id': self.id,
            'title': self.title,
            'alert_type': self.alert_type,
            'alert_type_label': label,
            'custom_type_label': self.custom_type_label or '',
            'island': self.island,
            'zone': self.zone or '',
            'description': self.description or '',
            'contact_phones': [p.strip() for p in (self.contact_phones or '').split(',') if p.strip()],
            'vehicles': [
                {'id': v.id, 'license_plate': v.license_plate, 'owner_name': v.owner_name}
                for v in self.vehicles
            ],
            'send_notification': self.send_notification,
            'is_pinned': self.is_pinned,
            'starts_at': self.starts_at.isoformat() if self.starts_at else None,
            'starts_at_str': self.starts_at.strftime('%d/%m/%Y %H:%M') if self.starts_at else None,
            'expires_at': self.expires_at.isoformat() if self.expires_at else None,
            'expires_at_str': self.expires_at.strftime('%d/%m/%Y %H:%M') if self.expires_at else None,
            'is_expired': self.is_expired,
            'manually_expired': self.manually_expired,
            'created_by': self.created_by or '',
            'created_at': self.created_at.strftime('%d/%m/%Y %H:%M') if self.created_at else None,
            'photos': [p.to_dict() for p in photos],
            'primary_photo_url': primary.to_dict()['photo_url'] if primary else None,
        }


class AlertPhoto(db.Model):
    __tablename__ = 'alert_photo_files'

    id = db.Column(db.Integer, primary_key=True)
    alert_id = db.Column(db.Integer, db.ForeignKey('alerts.id'), nullable=False)
    filename = db.Column(db.String(255), nullable=False)
    is_primary = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    def to_dict(self):
        return {
            'id': self.id,
            'photo_url': _cloud_url(self.filename, 'alert_photos'),
            'is_primary': self.is_primary,
        }


@event.listens_for(AlertPhoto, 'before_delete')
def _alert_photo_delete_file(mapper, connection, target):
    _delete_upload_file(target.filename, 'alert_photos')


class AutoEcole(db.Model):
    """Auto-école agréée — gérée par le DG/DT/DR de DGRTR. Rattachée aux dossiers
    'nouveau permis' pour savoir quelle auto-école a formé quel candidat, et pour
    compter combien de ses candidats ont effectivement obtenu leur permis."""
    __tablename__ = 'auto_ecoles'
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False, unique=True)
    agrement_number = db.Column(db.String(30), unique=True, nullable=True)  # ex: AE-2026-0001, auto-généré
    agrement_date = db.Column(db.Date, nullable=True)
    manager_name = db.Column(db.String(150), nullable=True)  # Responsable / gérant
    email = db.Column(db.String(150), nullable=True)
    instructors_count = db.Column(db.Integer, nullable=True)  # Nombre de moniteurs
    island = db.Column(db.String(50), nullable=True)
    address = db.Column(db.String(255), nullable=True)
    phone = db.Column(db.String(30), nullable=True)
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    is_conforme = db.Column(db.Boolean, nullable=False, default=False)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    created_by = db.Column(db.String(100), nullable=True)

    # Validation des documents par le DGRTR (agrément, patente, contrat de bail...) —
    # tant que False, l'auto-école n'a accès qu'à ses pages Documents et Examen
    # (voir _require_auto_ecole_account dans routes.py).
    documents_validated = db.Column(db.Boolean, nullable=False, default=False)
    documents_validated_at = db.Column(db.DateTime, nullable=True)
    documents_validated_by = db.Column(db.String(100), nullable=True)

    def to_dict(self):
        dossiers = self.dossiers.all()
        completed = [d for d in dossiers if d.status == 'complet']
        vehicules = self.vehicules.order_by(AutoEcoleVehicule.id.asc()).all()
        return {
            'id': self.id,
            'name': self.name,
            'is_conforme': self.is_conforme,
            'agrement_number': self.agrement_number or '',
            'agrement_date': self.agrement_date.strftime('%d/%m/%Y') if self.agrement_date else '',
            'manager_name': self.manager_name or '',
            'email': self.email or '',
            'instructors_count': self.instructors_count if self.instructors_count is not None else 0,
            'island': self.island or '',
            'address': self.address or '',
            'phone': self.phone or '',
            'is_active': self.is_active,
            'created_at': self.created_at.strftime('%d/%m/%Y') if self.created_at else '',
            'created_by': self.created_by or '',
            'documents_validated': self.documents_validated,
            'documents_validated_at': self.documents_validated_at.strftime('%d/%m/%Y %H:%M') if self.documents_validated_at else '',
            'documents_validated_by': self.documents_validated_by or '',
            'total_candidats': len(dossiers),
            'candidats_avec_permis': len(completed),
            'vehicules': [v.to_dict() for v in vehicules],
            'vehicules_count': len(vehicules),
            'account': self.account.to_dict() if self.account else None,
        }


class AutoEcoleAccount(db.Model, UserMixin):
    """Identifiants de connexion propres à une auto-école — même logique que
    InsuranceAccount pour Insurance. Ne peut être créé que si l'auto-école est
    conforme (voir create_auto_ecole_account)."""
    __tablename__ = 'auto_ecole_accounts'
    id = db.Column(db.Integer, primary_key=True)
    auto_ecole_id = db.Column(db.Integer, db.ForeignKey('auto_ecoles.id'), nullable=False, unique=True, index=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(128), nullable=False)
    is_active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    created_by = db.Column(db.String(100), nullable=True)

    auto_ecole = db.relationship('AutoEcole', backref=db.backref('account', uselist=False))

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    def get_id(self):
        """Return a typed session ID to avoid collisions with regular users."""
        return f'autoecole:{self.id}'

    def __repr__(self):
        return f'<AutoEcoleAccount {self.username}>'

    @property
    def is_auto_ecole_account(self):
        return True

    def to_dict(self):
        return {
            'id': self.id,
            'auto_ecole_id': self.auto_ecole_id,
            'username': self.username,
            'is_active': self.is_active,
            'created_at': self.created_at.strftime('%d/%m/%Y') if self.created_at else '',
        }


class AutoEcolePreinscription(db.Model):
    """Pré-inscription d'un candidat par une auto-école — juste les infos de
    base. Le DGRTR reste seul responsable de créer le vrai LicenseDossier et
    de vérifier physiquement les documents ; ceci n'est qu'une liste d'attente
    que le DGRTR consulte pour gagner du temps de saisie."""
    __tablename__ = 'auto_ecole_preinscriptions'
    id = db.Column(db.Integer, primary_key=True)
    auto_ecole_id = db.Column(db.Integer, db.ForeignKey('auto_ecoles.id'), nullable=False, index=True)
    nom = db.Column(db.String(100), nullable=False)
    prenom = db.Column(db.String(100), nullable=True)
    nin = db.Column(db.String(50), nullable=True)
    telephone = db.Column(db.String(30), nullable=True)
    notes = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), nullable=False, default='pending', index=True)  # pending | processed | rejected
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    processed_at = db.Column(db.DateTime, nullable=True)
    processed_by = db.Column(db.String(100), nullable=True)
    resulting_dossier_id = db.Column(db.Integer, db.ForeignKey('license_dossiers.id'), nullable=True)

    auto_ecole = db.relationship('AutoEcole', backref=db.backref('preinscriptions', lazy='dynamic'))

    def to_dict(self):
        return {
            'id': self.id,
            'auto_ecole_id': self.auto_ecole_id,
            'auto_ecole_name': self.auto_ecole.name if self.auto_ecole else '',
            'nom': self.nom,
            'prenom': self.prenom or '',
            'nin': self.nin or '',
            'telephone': self.telephone or '',
            'notes': self.notes or '',
            'status': self.status,
            'created_at': self.created_at.strftime('%d/%m/%Y %H:%M') if self.created_at else '',
            'processed_at': self.processed_at.strftime('%d/%m/%Y %H:%M') if self.processed_at else '',
            'processed_by': self.processed_by or '',
            'resulting_dossier_id': self.resulting_dossier_id,
        }


class AutoEcoleVehicule(db.Model):
    """Véhicule (immatriculation) appartenant à une auto-école — saisi librement,
    sans obligation qu'il soit déjà enregistré comme Vehicle dans le système."""
    __tablename__ = 'auto_ecole_vehicules'
    id = db.Column(db.Integer, primary_key=True)
    auto_ecole_id = db.Column(db.Integer, db.ForeignKey('auto_ecoles.id'), nullable=False, index=True)
    license_plate = db.Column(db.String(50), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)

    auto_ecole = db.relationship('AutoEcole', backref=db.backref('vehicules', lazy='dynamic'))

    def to_dict(self):
        v = Vehicle.query.filter(Vehicle.license_plate.ilike(self.license_plate)).first()
        return {
            'id': self.id,
            'auto_ecole_id': self.auto_ecole_id,
            'license_plate': self.license_plate,
            'created_at': self.created_at.strftime('%d/%m/%Y') if self.created_at else '',
            'owner_name': (v.owner_name or '') if v else '',
            'make': (v.make or '') if v else '',
            'model': (v.model or '') if v else '',
            'vehicle_type': (v.vehicle_type or '') if v else '',
            'status': (v.status or '') if v else '',
        }


AUTO_ECOLE_DOC_TYPES = [
    ('agrement', 'Agrément'),
    ('patente', 'Patente'),
    ('contrat_bail', 'Contrat de bail'),
    ('autre', 'Autre'),
]


class AutoEcoleDocument(db.Model):
    """Document scanné (image) rattaché à une auto-école — agrément, patente,
    contrat de bail, ou autre. Plusieurs documents possibles, y compris
    plusieurs du même type (ex: renouvellement d'agrément)."""
    __tablename__ = 'auto_ecole_documents'
    id = db.Column(db.Integer, primary_key=True)
    auto_ecole_id = db.Column(db.Integer, db.ForeignKey('auto_ecoles.id'), nullable=False, index=True)
    doc_type = db.Column(db.String(30), nullable=False)
    label = db.Column(db.String(150), nullable=True)  # texte libre, surtout utile pour 'autre'
    filename = db.Column(db.String(255), nullable=False)
    uploaded_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    uploaded_by = db.Column(db.String(100), nullable=True)

    auto_ecole = db.relationship('AutoEcole', backref=db.backref('documents', lazy='dynamic'))

    def to_dict(self):
        doc_type_labels = dict(AUTO_ECOLE_DOC_TYPES)
        return {
            'id': self.id,
            'auto_ecole_id': self.auto_ecole_id,
            'doc_type': self.doc_type,
            'doc_type_label': doc_type_labels.get(self.doc_type, self.doc_type),
            'label': self.label or '',
            'filename': self.filename,
            'url': _cloud_url(self.filename, 'auto_ecole_documents'),
            'uploaded_at': self.uploaded_at.strftime('%d/%m/%Y %H:%M') if self.uploaded_at else '',
            'uploaded_by': self.uploaded_by or '',
        }


class ExamQuestion(db.Model):
    """Question de l'examen théorique du permis de conduire (QCM à 4 choix, 1 seule
    bonne réponse). Gérée par le DG/DT depuis la page Examen."""
    __tablename__ = 'exam_questions'
    id = db.Column(db.Integer, primary_key=True)
    question_text = db.Column(db.Text, nullable=False)
    image_filename = db.Column(db.String(255), nullable=True)
    option_a = db.Column(db.String(255), nullable=False)
    option_b = db.Column(db.String(255), nullable=False)
    option_c = db.Column(db.String(255), nullable=False)
    option_d = db.Column(db.String(255), nullable=False)
    option_a_image = db.Column(db.String(255), nullable=True)
    option_b_image = db.Column(db.String(255), nullable=True)
    option_c_image = db.Column(db.String(255), nullable=True)
    option_d_image = db.Column(db.String(255), nullable=True)
    correct_option = db.Column(db.String(1), nullable=False)  # 'a' | 'b' | 'c' | 'd'
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    created_by = db.Column(db.String(100), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(100), nullable=True)
    # Set when an auto-école account created/last-edited this question — the
    # question is forced back to is_active=False until a DG/DT reviews it (see
    # create_exam_question_as_auto_ecole / update_exam_question_as_auto_ecole),
    # keeping the official bank shared but auditable and moderated.
    created_by_auto_ecole_id = db.Column(db.Integer, db.ForeignKey('auto_ecoles.id'), nullable=True)
    updated_by_auto_ecole_id = db.Column(db.Integer, db.ForeignKey('auto_ecoles.id'), nullable=True)
    theme = db.Column(db.String(80), nullable=True)

    created_by_auto_ecole = db.relationship('AutoEcole', foreign_keys=[created_by_auto_ecole_id])
    updated_by_auto_ecole = db.relationship('AutoEcole', foreign_keys=[updated_by_auto_ecole_id])

    THEMES = [
        'Signalisation et Panneaux',
        'Marquage au sol',
        'Priorités et Intersections',
        'Circulation et Dépassement',
        'Vitesse et Distance de Sécurité',
        'Sécurité Routière et Comportement',
        'Mécanique et Équipement du Véhicule',
        'Permis Secours et Conduite Responsable',
    ]

    def to_dict(self, include_correct=False):
        data = {
            'id': self.id,
            'theme': self.theme or '',
            'question_text': self.question_text,
            'image_filename': self.image_filename or '',
            'image_url': _cloud_url(self.image_filename, 'exam_questions') if self.image_filename else '',
            'option_a': self.option_a,
            'option_b': self.option_b,
            'option_c': self.option_c,
            'option_d': self.option_d,
            'option_a_image_url': _cloud_url(self.option_a_image, 'exam_questions') if self.option_a_image else '',
            'option_b_image_url': _cloud_url(self.option_b_image, 'exam_questions') if self.option_b_image else '',
            'option_c_image_url': _cloud_url(self.option_c_image, 'exam_questions') if self.option_c_image else '',
            'option_d_image_url': _cloud_url(self.option_d_image, 'exam_questions') if self.option_d_image else '',
            'is_active': self.is_active,
            'created_at': self.created_at.strftime('%d/%m/%Y') if self.created_at else '',
            'created_by': self.created_by or '',
            'updated_at': self.updated_at.strftime('%d/%m/%Y %H:%M') if self.updated_at else '',
            'updated_by': self.updated_by or '',
            'created_by_auto_ecole_id': self.created_by_auto_ecole_id,
            'created_by_auto_ecole_name': self.created_by_auto_ecole.name if self.created_by_auto_ecole else '',
            'updated_by_auto_ecole_id': self.updated_by_auto_ecole_id,
            'updated_by_auto_ecole_name': self.updated_by_auto_ecole.name if self.updated_by_auto_ecole else '',
            'pending_auto_ecole_review': bool(not self.is_active and (self.created_by_auto_ecole_id or self.updated_by_auto_ecole_id)),
        }
        if include_correct:
            data['correct_option'] = self.correct_option
        return data


class ExamSetting(db.Model):
    """Configuration unique (singleton) de l'examen théorique — nombre de questions
    par session, date de l'examen (la page DrivingTest n'est accessible que si elle
    est renseignée), durée de la session et minimum de bonnes réponses pour réussir."""
    __tablename__ = 'exam_settings'
    id = db.Column(db.Integer, primary_key=True)
    questions_per_exam = db.Column(db.Integer, nullable=False, default=20)
    exam_date = db.Column(db.Date, nullable=True)
    exam_open_time = db.Column(db.Time, nullable=True)  # heure d'ouverture le jour J — minuit (00:00) si non renseignée
    session_duration_minutes = db.Column(db.Integer, nullable=False, default=30)
    min_correct_to_pass = db.Column(db.Integer, nullable=False, default=15)
    link_token = db.Column(db.String(32), nullable=True)  # jeton d'accès à la page DrivingTest — régénéré à chaque nouvelle ouverture d'examen
    theme_counts_json = db.Column(db.Text, nullable=True)  # JSON {theme: count} — questions_per_exam est dérivé de la somme
    updated_at = db.Column(db.DateTime, nullable=True)
    updated_by = db.Column(db.String(100), nullable=True)

    MAX_TOTAL_QUESTIONS = 40

    @classmethod
    def get(cls):
        s = cls.query.first()
        if not s:
            s = cls()
            db.session.add(s)
            db.session.commit()
        return s

    @property
    def is_open(self):
        """La page DrivingTest n'est réellement accessible aux candidats qu'à partir
        de la date et de l'heure d'ouverture fixées (pas avant), même si cette date
        est déjà enregistrée."""
        import datetime as _dt
        if self.exam_date is None:
            return False
        open_dt = _dt.datetime.combine(self.exam_date, self.exam_open_time or _dt.time.min)
        open_dt = open_dt.replace(tzinfo=COMOROS_TZ)
        return now_comoros() >= open_dt

    def get_theme_counts(self):
        """Nombre de questions configuré par thème — {theme: count}, toujours les
        8 thèmes officiels (0 si jamais configuré)."""
        import json
        try:
            data = json.loads(self.theme_counts_json) if self.theme_counts_json else {}
        except Exception:
            data = {}
        return {t: int(data.get(t, 0) or 0) for t in ExamQuestion.THEMES}

    def set_theme_counts(self, counts):
        """Enregistre la répartition par thème et dérive questions_per_exam comme
        la somme des 8 compteurs (plafonnée à MAX_TOTAL_QUESTIONS)."""
        import json
        clean = {t: max(0, int(counts.get(t, 0) or 0)) for t in ExamQuestion.THEMES}
        total = sum(clean.values())
        if total > self.MAX_TOTAL_QUESTIONS:
            raise ValueError(f"Le total ({total}) dépasse le maximum autorisé de {self.MAX_TOTAL_QUESTIONS} questions.")
        self.theme_counts_json = json.dumps(clean, ensure_ascii=False)
        self.questions_per_exam = total

    def theme_deficits(self):
        """{theme: questions manquantes} pour les thèmes dont le compteur configuré
        dépasse le nombre de questions actives disponibles dans ce thème — utilisé
        pour bloquer le démarrage d'un examen/pratique et alerter l'admin."""
        from sqlalchemy import func
        counts = self.get_theme_counts()
        active_by_theme = dict(
            db.session.query(ExamQuestion.theme, func.count(ExamQuestion.id))
            .filter(ExamQuestion.is_active == True)
            .group_by(ExamQuestion.theme)
            .all()
        )
        deficits = {}
        for theme, needed in counts.items():
            if needed <= 0:
                continue
            have = active_by_theme.get(theme, 0)
            if needed > have:
                deficits[theme] = needed - have
        return deficits

    def to_dict(self):
        return {
            'questions_per_exam': self.questions_per_exam,
            'theme_counts': self.get_theme_counts(),
            'theme_deficits': self.theme_deficits(),
            'exam_date': self.exam_date.strftime('%Y-%m-%d') if self.exam_date else '',
            'exam_open_time': self.exam_open_time.strftime('%H:%M') if self.exam_open_time else '00:00',
            'session_duration_minutes': self.session_duration_minutes,
            'min_correct_to_pass': self.min_correct_to_pass,
            'is_active': self.exam_date is not None,
            'is_open': self.is_open,
            'link_token': self.link_token or '',
            'updated_at': self.updated_at.strftime('%d/%m/%Y %H:%M') if self.updated_at else '',
            'updated_by': self.updated_by or '',
        }


def build_themed_exam_sample(settings):
    """Pioche des questions actives selon la répartition par thème configurée dans
    `settings` (ExamSetting). Les questions sont regroupées par thème : un thème
    tiré au hasard est entièrement épuisé (ses questions mélangées entre elles)
    avant de passer à un autre thème tiré au hasard, jusqu'à épuisement de tous
    les thèmes configurés. Lève ValueError si un thème n'a pas assez de questions
    actives disponibles — les appelants doivent vérifier `settings.theme_deficits()`
    en amont pour renvoyer une erreur claire côté utilisateur plutôt que de laisser
    cette exception remonter."""
    import random
    counts = settings.get_theme_counts()
    if sum(counts.values()) <= 0:
        raise ValueError("Aucune question configurée par thème.")
    themes = [theme for theme, n in counts.items() if n > 0]
    random.shuffle(themes)
    chosen = []
    for theme in themes:
        n = counts[theme]
        pool = ExamQuestion.query.filter_by(is_active=True, theme=theme).all()
        if len(pool) < n:
            raise ValueError(
                f"Thème « {theme} » : {len(pool)} question(s) active(s) disponible(s), {n} requise(s)."
            )
        chosen.extend(random.sample(pool, n))
    return chosen


class ExamAttempt(db.Model):
    """Tentative d'examen théorique d'un candidat, identifié par son NIN. Une seule
    tentative par NIN et par 'round' (exam_date de l'ExamSetting au moment du
    démarrage, figée sur cette tentative) — en cas d'échec, le candidat doit
    attendre que le DG fixe une nouvelle date pour retenter."""
    __tablename__ = 'exam_attempts'
    id = db.Column(db.Integer, primary_key=True)
    nin = db.Column(db.String(50), nullable=False, index=True)
    dossier_id = db.Column(db.Integer, db.ForeignKey('license_dossiers.id'), nullable=True)
    candidate_name = db.Column(db.String(200), nullable=True)
    exam_date = db.Column(db.Date, nullable=False, index=True)
    question_ids = db.Column(db.Text, nullable=False)  # JSON [int, ...] — ordre figé de la session
    answers = db.Column(db.Text, nullable=True)  # JSON {"<question_id>": "a"|"b"|"c"|"d"}
    total_questions = db.Column(db.Integer, nullable=False)
    min_correct_required = db.Column(db.Integer, nullable=False)  # seuil figé au démarrage
    score = db.Column(db.Integer, nullable=True)
    passed = db.Column(db.Boolean, nullable=True)
    started_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    expires_at = db.Column(db.DateTime, nullable=False)
    submitted_at = db.Column(db.DateTime, nullable=True)
    paused_at = db.Column(db.DateTime, nullable=True)  # non-null tant que le candidat a quitté le quiz — le temps restant est figé

    dossier = db.relationship('LicenseDossier', backref=db.backref('exam_attempts', lazy='dynamic'))

    def to_dict(self):
        return {
            'id': self.id,
            'nin': self.nin,
            'dossier_id': self.dossier_id,
            'candidate_name': self.candidate_name or '',
            'exam_date': self.exam_date.strftime('%Y-%m-%d') if self.exam_date else '',
            'total_questions': self.total_questions,
            'min_correct_required': self.min_correct_required,
            'score': self.score,
            'passed': self.passed,
            'started_at': self.started_at.strftime('%d/%m/%Y %H:%M') if self.started_at else '',
            'expires_at': self.expires_at.isoformat() if self.expires_at else '',
            'submitted_at': self.submitted_at.strftime('%d/%m/%Y %H:%M') if self.submitted_at else '',
        }


class PracticeAttempt(db.Model):
    """Session de pratique du Code de la route pour un citoyen (app mobile), tirée
    de la même banque de questions que l'examen DGRTR mais sans lien avec un
    dossier/NIN — un simple entraînement. Les X premières sessions sont gratuites
    (seuil réglé par Smart Tech), au-delà chaque nouvelle session nécessite un
    paiement (Huri Money) avant que les questions ne soient tirées.
    Accessible sans connexion : un citoyen connecté est identifié par vehicle_id,
    un citoyen anonyme par son numéro vérifié par SMS (phone) — device_id reste en
    base pour l'historique mais n'est plus utilisé pour compter le quota, un
    device_id étant perdu à chaque désinstallation de l'app alors qu'un numéro
    vérifié ne l'est pas."""
    __tablename__ = 'practice_attempts'
    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), nullable=True, index=True)
    device_id = db.Column(db.String(120), nullable=True, index=True)
    phone = db.Column(db.String(30), nullable=True, index=True)
    status = db.Column(db.String(20), nullable=False, default='pending_payment')  # 'pending_payment' | 'ready' | 'completed'
    is_paid = db.Column(db.Boolean, nullable=False, default=False)
    payment_id = db.Column(db.Integer, db.ForeignKey('payments.id'), nullable=True)
    price_kmf = db.Column(db.Float, nullable=True)  # figé si payante
    question_ids = db.Column(db.Text, nullable=True)  # JSON [int, ...] — renseigné une fois 'ready'
    answers = db.Column(db.Text, nullable=True)  # JSON {"<question_id>": "a"|"b"|"c"|"d"}
    total_questions = db.Column(db.Integer, nullable=True)
    min_correct_required = db.Column(db.Integer, nullable=True)  # seuil figé au moment où les questions sont tirées
    score = db.Column(db.Integer, nullable=True)
    passed = db.Column(db.Boolean, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    started_at = db.Column(db.DateTime, nullable=True)  # renseigné quand les questions sont tirées (session 'ready')
    submitted_at = db.Column(db.DateTime, nullable=True)

    def to_dict(self):
        return {
            'id': self.id,
            'vehicle_id': self.vehicle_id,
            'device_id': self.device_id,
            'status': self.status,
            'is_paid': self.is_paid,
            'price_kmf': self.price_kmf,
            'total_questions': self.total_questions,
            'min_correct_required': self.min_correct_required,
            'score': self.score,
            'passed': self.passed,
            'created_at': self.created_at.strftime('%d/%m/%Y %H:%M') if self.created_at else '',
            'started_at': self.started_at.strftime('%d/%m/%Y %H:%M') if self.started_at else '',
            'submitted_at': self.submitted_at.strftime('%d/%m/%Y %H:%M') if self.submitted_at else '',
        }


class PracticePhoneVerification(db.Model):
    """Numéro de téléphone vérifié par SMS (OTP) pour pratiquer le Code de la
    route sans compte/véhicule. Remplace device_id comme identité de quota une
    fois vérifié, car un numéro survit à une désinstallation de l'app."""
    __tablename__ = 'practice_phone_verifications'
    id = db.Column(db.Integer, primary_key=True)
    phone = db.Column(db.String(30), unique=True, nullable=False, index=True)
    verified_at = db.Column(db.DateTime, nullable=False, default=now_comoros)


class LicenseDossier(db.Model):
    """Dossier de demande de permis de conduire — workflow en 5 étapes.
    Le permis est créé dans DriverLicense uniquement quand toutes les étapes sont validées."""
    __tablename__ = 'license_dossiers'
    id               = db.Column(db.Integer, primary_key=True)
    dossier_number   = db.Column(db.String(30), unique=True, nullable=True, index=True)
    dossier_type     = db.Column(db.String(20), nullable=False, default='nouveau')  # 'nouveau' | 'renouvellement'
    # Renouvellement : permis existant qu'on renouvelle/complète (au lieu d'en créer un nouveau à l'étape 6)
    renewal_license_id = db.Column(db.Integer, db.ForeignKey('driver_licenses.id'), nullable=True, index=True)

    # Informations du candidat (saisies à l'étape 2)
    nom                    = db.Column(db.String(150), nullable=True)
    prenom                 = db.Column(db.String(100), nullable=True)
    date_naissance         = db.Column(db.Date, nullable=True)
    lieu_naissance         = db.Column(db.String(150), nullable=True)
    sexe                   = db.Column(db.String(10), nullable=True)
    blood_group            = db.Column(db.String(5), nullable=True)
    nationalite            = db.Column(db.String(100), nullable=True)
    holder_address         = db.Column(db.String(255), nullable=True)
    telephone              = db.Column(db.String(30), nullable=True)
    nin                    = db.Column(db.String(50), nullable=True)
    country                = db.Column(db.String(50), nullable=True)
    notes                  = db.Column(db.Text, nullable=True)
    # Détails du permis (étape 2)
    license_number_proposed = db.Column(db.String(50), nullable=True)
    type_permis            = db.Column(db.String(20), nullable=True)
    issue_date             = db.Column(db.Date, nullable=True)
    expiry_date            = db.Column(db.Date, nullable=True)
    centre_immatriculation = db.Column(db.String(150), nullable=True)
    categories             = db.Column(db.String(100), nullable=True)
    category_details       = db.Column(db.Text, nullable=True)

    # Étape 1 — Validation des documents
    doc_autoecole          = db.Column(db.Boolean, nullable=False, default=False)
    auto_ecole_id          = db.Column(db.Integer, db.ForeignKey('auto_ecoles.id'), nullable=True)  # 'nouveau' uniquement
    doc_permis             = db.Column(db.Boolean, nullable=False, default=False)  # renouvellement : remplace doc_autoecole
    doc_medical            = db.Column(db.Boolean, nullable=False, default=False)
    doc_residence          = db.Column(db.Boolean, nullable=False, default=False)
    doc_fiche_individuelle = db.Column(db.Boolean, nullable=False, default=False)
    doc_carte_nationale    = db.Column(db.Boolean, nullable=False, default=False)
    doc_recu_paiement      = db.Column(db.Boolean, nullable=False, default=False)
    step1_validated_at     = db.Column(db.DateTime, nullable=True)
    step1_validated_by     = db.Column(db.String(100), nullable=True)

    # Paiement des frais de dossier (collecté par un agent Mobile Money une fois les
    # 5 premiers documents validés ; une fois payé, le secrétariat coche "Reçu de
    # paiement" ci-dessus pour clôturer l'étape 1).
    amount         = db.Column(db.Float, nullable=True)  # snapshot LicenseSetting.new_dossier_fee + new_license_price
    paid           = db.Column(db.Boolean, nullable=False, default=False)
    paid_at        = db.Column(db.DateTime, nullable=True)
    paid_by        = db.Column(db.String(100), nullable=True)  # mobile money agent username
    receipt_number = db.Column(db.String(100), nullable=True)

    # Step 3 — Photo du candidat
    photo_filename         = db.Column(db.String(255), nullable=True)
    # Step 4 — Statut final du permis à créer
    final_status           = db.Column(db.String(20), nullable=True, default='actif')

    # Étapes 2–5 — données JSON + validation
    step2_data         = db.Column(db.Text, nullable=True)
    step2_validated_at = db.Column(db.DateTime, nullable=True)
    step2_validated_by = db.Column(db.String(100), nullable=True)

    # Détails du permis & Catégories autorisées — séparés des informations du
    # candidat (step2) pour pouvoir y insérer la validation de l'examen théorique
    # entre les deux (voir LicenseDossier.step2b_done / exam_passed).
    step2b_validated_at = db.Column(db.DateTime, nullable=True)
    step2b_validated_by = db.Column(db.String(100), nullable=True)

    step3_data         = db.Column(db.Text, nullable=True)
    step3_validated_at = db.Column(db.DateTime, nullable=True)
    step3_validated_by = db.Column(db.String(100), nullable=True)

    step4_data         = db.Column(db.Text, nullable=True)
    step4_validated_at = db.Column(db.DateTime, nullable=True)
    step4_validated_by = db.Column(db.String(100), nullable=True)

    step5_data         = db.Column(db.Text, nullable=True)
    step5_validated_at = db.Column(db.DateTime, nullable=True)
    step5_validated_by = db.Column(db.String(100), nullable=True)

    step6_data         = db.Column(db.Text, nullable=True)
    step6_validated_at = db.Column(db.DateTime, nullable=True)
    step6_validated_by = db.Column(db.String(100), nullable=True)

    # État du workflow
    current_step = db.Column(db.Integer, nullable=False, default=0)
    status       = db.Column(db.String(20), nullable=False, default='en_cours', index=True)  # en_cours | complet | rejete

    # Rejet
    rejected_at     = db.Column(db.DateTime, nullable=True)
    rejected_by     = db.Column(db.String(100), nullable=True)
    rejection_reason = db.Column(db.Text, nullable=True)

    # Permis créé en fin de chaîne (step 5)
    license_id = db.Column(db.Integer, db.ForeignKey('driver_licenses.id'), nullable=True, index=True)

    created_at = db.Column(db.DateTime, nullable=False, default=now_comoros)
    created_by = db.Column(db.String(100), nullable=True)
    updated_at = db.Column(db.DateTime, nullable=False, default=now_comoros, onupdate=now_comoros)

    license = db.relationship('DriverLicense', foreign_keys=[license_id])
    renewal_license = db.relationship('DriverLicense', foreign_keys=[renewal_license_id])
    auto_ecole = db.relationship('AutoEcole', backref=db.backref('dossiers', lazy='dynamic'))

    @property
    def all_docs_checked(self):
        return self.docs_checked_before_payment and self.doc_recu_paiement

    @property
    def docs_checked_before_payment(self):
        """The 5 physical documents verified before the dossier can be paid for
        (everything except the payment receipt itself). For a renouvellement,
        the old physical license card ("Permis") replaces the Auto-école certificate."""
        if self.dossier_type == 'renouvellement':
            return all([self.doc_permis, self.doc_medical, self.doc_residence,
                        self.doc_fiche_individuelle, self.doc_carte_nationale])
        return all([self.doc_autoecole, self.doc_medical, self.doc_residence,
                    self.doc_fiche_individuelle, self.doc_carte_nationale])

    @property
    def awaiting_payment(self):
        # Only relevant while step 1 hasn't been validated yet — dossiers created
        # before the payment step existed already have step1_validated_at set and
        # must not be flagged as unpaid just because the new `paid` column defaults
        # to False for them.
        return not self.step1_validated_at and self.docs_checked_before_payment and not self.paid

    @property
    def awaiting_receipt_confirmation(self):
        return not self.step1_validated_at and self.paid and not self.doc_recu_paiement

    @property
    def exam_passed(self):
        """Un 'nouveau' dossier ne peut avoir 'Détails du permis' / 'Catégories
        autorisées' saisis qu'une fois que son candidat a réussi l'examen théorique
        — une fois réussi, c'est définitif (indépendant des rounds suivants)."""
        return self.exam_attempts.filter_by(passed=True).first() is not None

    @property
    def exam_last_attempt(self):
        return self.exam_attempts.order_by(ExamAttempt.id.desc()).first()

    @property
    def step2b_done(self):
        """Détails du permis & Catégories autorisées validés. Les dossiers créés
        avant la séparation des étapes 3/4 n'ont pas de step2b_validated_at propre
        mais ont déjà type_permis rempli (saisi en même temps que les informations
        à l'époque) — on les traite comme complets pour ne pas les bloquer."""
        return bool(self.step2b_validated_at) or (bool(self.step2_validated_at) and bool(self.type_permis))

    def _ui_current_step(self):
        # Ordre UI : 1=documents/paiement, 2=photo, 3=informations candidat,
        # 4=détails du permis & catégories, 5=vérification, 6=signature DG, 7=impression
        if self.step5_validated_at:
            return 7  # signature DG faite → en attente impression (ou déjà complet)
        if self.step4_validated_at:
            return 6  # vérification faite → en attente signature DG
        if self.step2b_done:
            return 5  # détails/catégories validés → en attente vérification
        if self.step2_validated_at:
            return 4  # informations validées → en attente examen/détails du permis
        if self.step3_validated_at:
            return 3
        if self.step1_validated_at:
            return 2
        return 1

    def to_dict(self):
        last_attempt = self.exam_last_attempt
        return {
            'id': self.id,
            'dossier_number': self.dossier_number or '',
            'dossier_type': self.dossier_type or 'nouveau',
            'renewal_license_id': self.renewal_license_id,
            'renewal_license_number': self.renewal_license.license_number if self.renewal_license else '',
            'doc_permis': self.doc_permis,
            'nom': self.nom or '',
            'prenom': self.prenom or '',
            'date_naissance': self.date_naissance.strftime('%Y-%m-%d') if self.date_naissance else '',
            'lieu_naissance': self.lieu_naissance or '',
            'sexe': self.sexe or '',
            'blood_group': self.blood_group or '',
            'nationalite': self.nationalite or '',
            'holder_address': self.holder_address or '',
            'telephone': self.telephone or '',
            'nin': self.nin or '',
            'country': self.country or '',
            'notes': self.notes or '',
            'license_number_proposed': self.license_number_proposed or '',
            'type_permis': self.type_permis or '',
            'issue_date': self.issue_date.strftime('%Y-%m-%d') if self.issue_date else '',
            'expiry_date': self.expiry_date.strftime('%Y-%m-%d') if self.expiry_date else '',
            'centre_immatriculation': self.centre_immatriculation or '',
            'categories': self.categories or '',
            'category_details': json.loads(self.category_details) if self.category_details else {},
            'photo_filename': self.photo_filename or '',
            'photo_url': _cloud_url(self.photo_filename, 'license_photos') or '',
            'final_status': self.final_status or 'actif',
            'doc_autoecole': self.doc_autoecole,
            'auto_ecole_id': self.auto_ecole_id,
            'auto_ecole_name': self.auto_ecole.name if self.auto_ecole else '',
            'exam_required': self.dossier_type == 'nouveau',
            'exam_passed': self.exam_passed,
            'exam_last_attempt': {
                'id': last_attempt.id,
                'score': last_attempt.score,
                'total_questions': last_attempt.total_questions,
                'passed': last_attempt.passed,
                'exam_date': last_attempt.exam_date.strftime('%d/%m/%Y') if last_attempt.exam_date else '',
                'submitted_at': last_attempt.submitted_at.strftime('%d/%m/%Y %H:%M') if last_attempt.submitted_at else '',
            } if last_attempt else None,
            'doc_medical': self.doc_medical,
            'doc_residence': self.doc_residence,
            'doc_fiche_individuelle': self.doc_fiche_individuelle,
            'doc_carte_nationale': self.doc_carte_nationale,
            'doc_recu_paiement': self.doc_recu_paiement,
            'amount': float(self.amount) if self.amount is not None else 0,
            'paid': self.paid,
            'paid_at': self.paid_at.strftime('%d/%m/%Y %H:%M') if self.paid_at else '',
            'paid_by': self.paid_by or '',
            'receipt_number': self.receipt_number or '',
            'docs_checked_before_payment': self.docs_checked_before_payment,
            'awaiting_payment': self.awaiting_payment,
            'awaiting_receipt_confirmation': self.awaiting_receipt_confirmation,
            'step1_validated_at': self.step1_validated_at.strftime('%d/%m/%Y %H:%M') if self.step1_validated_at else '',
            'step1_validated_by': self.step1_validated_by or '',
            'step2_validated_at': self.step2_validated_at.strftime('%d/%m/%Y %H:%M') if self.step2_validated_at else '',
            'step2_validated_by': self.step2_validated_by or '',
            'step2b_validated_at': self.step2b_validated_at.strftime('%d/%m/%Y %H:%M') if self.step2b_validated_at else '',
            'step2b_validated_by': self.step2b_validated_by or '',
            'step2b_done': self.step2b_done,
            'step3_validated_at': self.step3_validated_at.strftime('%d/%m/%Y %H:%M') if self.step3_validated_at else '',
            'step3_validated_by': self.step3_validated_by or '',
            'step4_validated_at': self.step4_validated_at.strftime('%d/%m/%Y %H:%M') if self.step4_validated_at else '',
            'step4_validated_by': self.step4_validated_by or '',
            'step5_validated_at': self.step5_validated_at.strftime('%d/%m/%Y %H:%M') if self.step5_validated_at else '',
            'step5_validated_by': self.step5_validated_by or '',
            'step6_validated_at': self.step6_validated_at.strftime('%d/%m/%Y %H:%M') if self.step6_validated_at else '',
            'step6_validated_by': self.step6_validated_by or '',
            'completed_at': (self.step6_validated_at or self.step5_validated_at).strftime('%d/%m/%Y %H:%M') if (self.step6_validated_at or self.step5_validated_at) else '',
            'completed_by': self.step6_validated_by or self.step5_validated_by or '',
            'current_step': self._ui_current_step(),
            'all_docs_checked': self.all_docs_checked,
            'status': self.status,
            'rejected_at': self.rejected_at.strftime('%d/%m/%Y %H:%M') if self.rejected_at else '',
            'rejected_by': self.rejected_by or '',
            'rejection_reason': self.rejection_reason or '',
            'license_id': self.license_id,
            'created_at': self.created_at.strftime('%d/%m/%Y %H:%M') if self.created_at else '',
            'created_by': self.created_by or '',
            'updated_at': self.updated_at.strftime('%d/%m/%Y %H:%M') if self.updated_at else '',
        }


class CarteGrise(db.Model):
    __tablename__ = 'carte_grise'

    id = db.Column(db.Integer, primary_key=True)
    vehicle_id = db.Column(db.Integer, db.ForeignKey('vehicles.id'), unique=True, nullable=False)

    civilite               = db.Column(db.String(10))
    carrosserie            = db.Column(db.String(100))
    places_assises         = db.Column(db.String(20))
    poids_total_autorise   = db.Column(db.String(50))
    poids_a_vide           = db.Column(db.String(50))
    charge_utile_ptc       = db.Column(db.String(50))
    profession_proprietaire = db.Column(db.String(150))
    observation            = db.Column(db.Text)
    date_emission          = db.Column(db.Date)
    prix                   = db.Column(db.Float)
    nombre_chevaux         = db.Column(db.Integer, nullable=True)
    carte_bleue            = db.Column(db.Boolean, default=False, nullable=False)
    qr_price               = db.Column(db.Integer, default=0, nullable=False)

    # Workflow: brouillon → en_attente → signee
    status                     = db.Column(db.String(30), default='brouillon', nullable=False)
    signature_requested_at     = db.Column(db.DateTime)
    signature_requested_by     = db.Column(db.String(100))
    signed_at                  = db.Column(db.DateTime)
    signed_by                  = db.Column(db.String(100))

    # Paiement des frais (collecté par un agent Mobile Money pendant 'en_attente_paiement')
    paid_at         = db.Column(db.DateTime)
    paid_by         = db.Column(db.String(100))
    receipt_number  = db.Column(db.String(100))

    created_at  = db.Column(db.DateTime, default=now_comoros)
    updated_at  = db.Column(db.DateTime, default=now_comoros, onupdate=now_comoros)
    created_by  = db.Column(db.String(100))

    vehicle = db.relationship('Vehicle', backref=db.backref('carte_grise', uselist=False))

    def to_dict(self):
        return {
            'id': self.id,
            'vehicle_id': self.vehicle_id,
            'civilite': self.civilite or '',
            'carrosserie': self.carrosserie or '',
            'places_assises': self.places_assises or '',
            'poids_total_autorise': self.poids_total_autorise or '',
            'poids_a_vide': self.poids_a_vide or '',
            'charge_utile_ptc': self.charge_utile_ptc or '',
            'profession_proprietaire': self.profession_proprietaire or '',
            'observation': self.observation or '',
            'date_emission': self.date_emission.strftime('%Y-%m-%d') if self.date_emission else '',
            'prix': self.prix if self.prix is not None else '',
            'nombre_chevaux': self.nombre_chevaux if self.nombre_chevaux is not None else '',
            'carte_bleue': bool(self.carte_bleue),
            'qr_price': int(self.qr_price or 0),
            'status': self.status or 'brouillon',
            'signature_requested_at': self.signature_requested_at.strftime('%d/%m/%Y %H:%M') if self.signature_requested_at else '',
            'signature_requested_by': self.signature_requested_by or '',
            'signed_at': self.signed_at.strftime('%d/%m/%Y %H:%M') if self.signed_at else '',
            'signed_by': self.signed_by or '',
            'paid_at': self.paid_at.strftime('%d/%m/%Y %H:%M') if self.paid_at else '',
            'paid_by': self.paid_by or '',
            'receipt_number': self.receipt_number or '',
            'created_at': self.created_at.strftime('%d/%m/%Y %H:%M') if self.created_at else '',
            'created_by': self.created_by or '',
            'updated_at': self.updated_at.strftime('%d/%m/%Y %H:%M') if self.updated_at else '',
        }




class DeletionRequest(db.Model):
    __tablename__ = 'deletion_requests'
    id           = db.Column(db.Integer, primary_key=True)
    object_type  = db.Column(db.String(20), nullable=False)   # 'vehicle' or 'license'
    object_id    = db.Column(db.Integer, nullable=False)
    object_label = db.Column(db.String(300))                  # plate / license number + owner
    status       = db.Column(db.String(20), default='pending', nullable=False)  # pending / approved / rejected
    reason       = db.Column(db.Text)
    requested_by = db.Column(db.String(100))
    requested_at = db.Column(db.DateTime, default=now_comoros)
    reviewed_by  = db.Column(db.String(100))
    reviewed_at  = db.Column(db.DateTime)
    review_comment = db.Column(db.Text)

    def to_dict(self):
        return {
            'id':             self.id,
            'object_type':    self.object_type,
            'object_id':      self.object_id,
            'object_label':   self.object_label or '',
            'status':         self.status,
            'reason':         self.reason or '',
            'requested_by':   self.requested_by or '',
            'requested_at':   self.requested_at.strftime('%d/%m/%Y %H:%M') if self.requested_at else '',
            'reviewed_by':    self.reviewed_by or '',
            'reviewed_at':    self.reviewed_at.strftime('%d/%m/%Y %H:%M') if self.reviewed_at else '',
            'review_comment': self.review_comment or '',
        }


class EmployeeChangeRequest(db.Model):
    """Secretaire-initiated employee add/delete requests awaiting admin approval.
    Admin's own add/delete actions bypass this entirely — only used when a
    'secretaire' SmartTechAccount submits the action."""
    __tablename__ = 'employee_change_requests'
    id           = db.Column(db.Integer, primary_key=True)
    action       = db.Column(db.String(10), nullable=False)  # 'create' or 'delete'
    employee_id  = db.Column(db.Integer, db.ForeignKey('st_employees.id'), nullable=True)
    first_name   = db.Column(db.String(80))
    last_name    = db.Column(db.String(80))
    phone        = db.Column(db.String(30))
    email        = db.Column(db.String(120))
    island       = db.Column(db.String(50))
    position     = db.Column(db.String(100))
    salary       = db.Column(db.Float)
    hire_date    = db.Column(db.Date)
    notes        = db.Column(db.Text)
    status       = db.Column(db.String(20), default='pending', nullable=False)  # pending / approved / rejected
    requested_by = db.Column(db.String(80))
    requested_at = db.Column(db.DateTime, default=now_comoros)
    reviewed_by  = db.Column(db.String(80))
    reviewed_at  = db.Column(db.DateTime)
    review_comment = db.Column(db.Text)

    employee = db.relationship('Employee', foreign_keys=[employee_id])

    def to_dict(self):
        snapshot_name = f'{self.first_name or ""} {self.last_name or ""}'.strip()
        return {
            'id':             self.id,
            'action':         self.action,
            'employee_id':    self.employee_id,
            'full_name':      snapshot_name or (self.employee.full_name if self.employee else ''),
            'first_name':     self.first_name,
            'last_name':      self.last_name,
            'phone':          self.phone,
            'email':          self.email,
            'island':         self.island,
            'position':       self.position,
            'salary':         self.salary,
            'hire_date':      self.hire_date.strftime('%d/%m/%Y') if self.hire_date else None,
            'hire_date_iso':  self.hire_date.isoformat() if self.hire_date else None,
            'notes':          self.notes,
            'status':         self.status,
            'requested_by':   self.requested_by or '',
            'requested_at':   self.requested_at.strftime('%d/%m/%Y %H:%M') if self.requested_at else '',
            'reviewed_by':    self.reviewed_by or '',
            'reviewed_at':    self.reviewed_at.strftime('%d/%m/%Y %H:%M') if self.reviewed_at else '',
            'review_comment': self.review_comment or '',
        }


class CarteGriseSetting(db.Model):
    __tablename__ = 'carte_grise_setting'
    id                    = db.Column(db.Integer, primary_key=True)
    island                = db.Column(db.String(50), nullable=False, default='Grande Comore')
    directeur_nom         = db.Column(db.String(200))
    signature_filename    = db.Column(db.String(255))
    duree_validite        = db.Column(db.Integer, default=90)
    footer_telephone      = db.Column(db.String(100))
    footer_adresse        = db.Column(db.String(200))

    @property
    def signature_url(self):
        return _cloud_url(self.signature_filename, 'signatures') or ''

    @classmethod
    def get(cls, island='Grande Comore'):
        obj = cls.query.filter_by(island=island).first()
        if obj is None:
            obj = cls(island=island, duree_validite=90)
            db.session.add(obj)
            db.session.commit()
        return obj


class PlateSettings(db.Model):
    __tablename__ = 'plate_settings'
    id                    = db.Column(db.Integer, primary_key=True)
    island                = db.Column(db.String(50), nullable=False, unique=True)
    principal_letter      = db.Column(db.String(1), nullable=False, default='A')
    current_second_letter = db.Column(db.String(1), nullable=False, default='A')
    current_number        = db.Column(db.Integer, nullable=False, default=1)
    enabled               = db.Column(db.Boolean, nullable=False, default=False)

    LETTERS     = 'ABCDEFGHJKLMNPQRSTUVWXYZ'
    ISLAND_CODE = {'Grande Comore': 'NG', 'Anjouan': 'ND', 'Moheli': 'MW'}
    GLOBAL_KEY  = '__global__'

    @classmethod
    def get_global(cls):
        return cls.get(cls.GLOBAL_KEY)

    @classmethod
    def get(cls, island):
        obj = cls.query.filter_by(island=island).first()
        if obj is None:
            obj = cls(island=island)
            db.session.add(obj)
            db.session.commit()
        return obj

    @classmethod
    def format_plate(cls, island, number, letter):
        return f"UC {number:04d} {letter}"

    def advance(self):
        if self.current_number < 9999:
            self.current_number += 1
        else:
            self.current_number = 1
            idx = self.LETTERS.find(self.current_second_letter)
            self.current_second_letter = self.LETTERS[idx + 1] if idx < len(self.LETTERS) - 1 else self.LETTERS[0]

    def to_dict(self):
        return {
            'current_second_letter': self.current_second_letter,
            'current_number':        self.current_number,
            'enabled':               self.enabled,
        }
