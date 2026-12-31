from flask import Blueprint, render_template, jsonify, request, redirect, url_for, flash, abort, send_file, send_from_directory, current_app
from flask_login import login_required, current_user
from flask_jwt_extended import jwt_required, get_jwt_identity, get_jwt
from functools import wraps
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from app import db
from app.models import Vehicle, User, Phone, Insurance, InsuranceAccount, VehicleInsuranceAssignment, Fine, VehicleHistory, VehicleOwner, VehicleTransfer, MM_AGENT_SECTIONS
from decimal import Decimal
import qrcode
import io
import csv
from datetime import datetime, timedelta
import os
from app.timezone_utils import now_comoros, ensure_comoros
from app.models import _cloud_url
import json
try:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.pagesizes import landscape
    from reportlab.lib import colors
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.platypus import Image as RLImage
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import cm
    REPORTLAB_AVAILABLE = True
except Exception:
    REPORTLAB_AVAILABLE = False

main_bp = Blueprint('main', __name__)
vehicle_bp = Blueprint('vehicles', __name__, url_prefix='/api/vehicles')

# Logo path (optional) - used in PDF exports
logo_path = os.path.join(os.path.dirname(__file__), 'static', 'img', 'logo.png')

# Helper function: Calculate vignette expiry date (March 31st)
def _make_qr_with_plate(data, plate_text, box_size=10, border=2, island_code=''):
    """Generate a QR code image with the license plate text overlaid in the center.
    If island_code is set and plate starts with 'UC ', renders the island code as a subscript."""
    from PIL import Image, ImageDraw, ImageFont
    import qrcode as _qrcode

    qr = _qrcode.QRCode(
        error_correction=_qrcode.constants.ERROR_CORRECT_H,
        box_size=box_size,
        border=border,
    )
    qr.add_data(data)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="black", back_color="white").convert('RGB')

    draw = ImageDraw.Draw(qr_img)
    w, h = qr_img.size
    font_size = max(16, int(h * 0.10))
    pad = int(h * 0.03)

    _font_paths = [
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Arial.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    ]

    def _load_font(size):
        for fp in _font_paths:
            try:
                return ImageFont.truetype(fp, size=size)
            except Exception:
                pass
        try:
            return ImageFont.load_default(size=size)
        except Exception:
            return ImageFont.load_default()

    font = _load_font(font_size)

    if island_code and plate_text and plate_text.startswith('UC '):
        sub_font = _load_font(max(10, int(font_size * 0.65)))
        part1 = 'UC'
        part2 = island_code
        part3 = plate_text[2:]  # ' 0001 A'

        bb1 = draw.textbbox((0, 0), part1, font=font)
        bb2 = draw.textbbox((0, 0), part2, font=sub_font)
        bb3 = draw.textbbox((0, 0), part3, font=font)

        tw1, th1 = bb1[2] - bb1[0], bb1[3] - bb1[1]
        tw2, th2 = bb2[2] - bb2[0], bb2[3] - bb2[1]
        tw3       = bb3[2] - bb3[0]
        total_w   = tw1 + tw2 + tw3

        # Main text centered vertically
        y_main_top  = (h - th1) // 2
        y_main_draw = y_main_top - bb1[1]

        # Subscript: top starts 55% down the main text height
        y_sub_top  = y_main_top + int(th1 * 0.55)
        y_sub_draw = y_sub_top - bb2[1]

        x_start = (w - total_w) // 2
        v_bottom = max(y_main_top + th1, y_sub_top + th2)
        draw.rectangle([x_start - pad, y_main_top - pad, x_start + total_w + pad, v_bottom + pad], fill='white')

        draw.text((x_start - bb1[0],           y_main_draw), part1, fill='black', font=font)
        draw.text((x_start + tw1 - bb2[0],     y_sub_draw),  part2, fill='black', font=sub_font)
        draw.text((x_start + tw1 + tw2 - bb3[0], y_main_draw), part3, fill='black', font=font)
    else:
        bbox = draw.textbbox((0, 0), plate_text, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        draw.rectangle([(w - tw) // 2 - pad, (h - th) // 2 - pad,
                         (w + tw) // 2 + pad, (h + th) // 2 + pad], fill='white')
        draw.text(((w - tw) // 2 - bbox[0], (h - th) // 2 - bbox[1]),
                  plate_text, fill='black', font=font)

    return qr_img


def get_vignette_expiry_date(reference_date=None):
    """
    Calculate vignette expiry date: March 31st of the current or next year.
    
    Aux Comores, les vignettes expirent le 31 mars de chaque année.
    - Si la date de référence est avant ou égale au 31 mars, la vignette expire le 31 mars de l'année courante
    - Si la date de référence est après le 31 mars, la vignette expire le 31 mars de l'année prochaine
    
    Args:
        reference_date: Date de référence (par défaut: maintenant en heure Comores)
    
    Returns:
        datetime: Date d'expiration le 31 mars (23:59:59)
    """
    if reference_date is None:
        reference_date = now_comoros()
    else:
        reference_date = ensure_comoros(reference_date)
    
    current_year = reference_date.year
    march_31_current_year = ensure_comoros(datetime(current_year, 3, 31, 23, 59, 59))
    
    # Si nous sommes avant ou le 31 mars, expiration le 31 mars de cette année
    if reference_date.date() <= march_31_current_year.date():
        return march_31_current_year
    else:
        # Sinon, expiration le 31 mars de l'année prochaine
        return ensure_comoros(datetime(current_year + 1, 3, 31, 23, 59, 59))

def get_renewal_opening_datetime():
    """Return the configured renewal opening date as a timezone-aware datetime, or None."""
    try:
        from app.models import VignetteSetting
        from datetime import datetime as _dt
        setting = VignetteSetting.query.first()
        if setting and setting.renewal_opening_date:
            return ensure_comoros(_dt.combine(setting.renewal_opening_date, _dt.min.time()))
    except Exception:
        pass
    return None


# Helper function to apply island filter for judiciaire and policier users
def apply_island_filter(query, island_field, force_country=None):
    """Apply island/country filter for judiciaire and policier users with assigned country.
    Judiciaire and policier users can only see data for their assigned island/country.
    Administrateur users can optionally filter by a specific country using force_country parameter."""
    # If force_country is explicitly provided and user is admin, apply it
    if force_country and current_user.role == 'administrateur':
        query = query.filter(island_field == force_country)
    # Otherwise apply default role-based filtering
    elif current_user.role in ['judiciaire', 'policier', 'dgrtr'] and current_user.country:
        query = query.filter(island_field == current_user.country)
    return query

def mm_agent_island_filter(query, island_field):
    """A mobile_money_agent sees only their own island's pending payments by
    default; passing ?island_scope=all (the 'Toutes les îles' option) lifts
    this and shows every island, same as before this restriction existed."""
    if (getattr(current_user, 'role', None) == 'mobile_money_agent'
            and current_user.country
            and request.args.get('island_scope', 'mine') != 'all'):
        query = query.filter(island_field == current_user.country)
    return query


def check_island_access(island):
    """Check if current user has access to data from a specific island.
    Raises 403 Forbidden if judiciaire or policier user doesn't have access.
    Insurance accounts can only access their own island."""
    
    # Insurance accounts can only access their own island
    if isinstance(current_user, InsuranceAccount):
        if island != current_user.insurance.island:
            abort(403)
        return True
    
    # Regular users (judiciaire/policier) can only access their country's data
    if hasattr(current_user, 'role') and current_user.role in ['judiciaire', 'policier'] and hasattr(current_user, 'country'):
        if island != current_user.country:
            abort(403)
    return True


def vehicle_has_unpaid_fines(vehicle_id):
    return Fine.query.filter_by(vehicle_id=vehicle_id, paid=False).first() is not None


def _record_qr_payment(vehicle, payment_type, officer):
    """Auto-record a SmartTech QRCodePayment. Activation recorded once; renewal always."""
    try:
        from app.models import QRCodePayment, SmartTechSetting
        if payment_type == 'activation':
            if QRCodePayment.query.filter_by(vehicle_id=vehicle.id, payment_type='activation', status='paid').first():
                return
            amount = SmartTechSetting.get('qr_activation_price', 5000)
        else:
            amount = SmartTechSetting.get('qr_renewal_price', 3000)
        db.session.add(QRCodePayment(
            vehicle_id=vehicle.id,
            payment_type=payment_type,
            amount=amount,
            status='paid',
            paid_at=now_comoros(),
            recorded_by=officer,
        ))
        db.session.commit()
    except Exception as e:
        print(f"Warning: could not record QR payment: {e}")


def _sync_vehicle_owner_link(vehicle):
    """Best-effort sync between vehicles.owner_phone and vehicle_owners.phone."""
    phone = (vehicle.owner_phone or '').strip()
    if not phone:
        return

    owner_name = (vehicle.owner_name or 'Proprietaire').strip() or 'Proprietaire'
    now = now_comoros()

    try:
        vo = VehicleOwner.query.filter_by(vehicle_id=vehicle.id).first()
        if vo:
            vo.phone = phone
            vo.owner_name = owner_name
            vo.updated_at = now
            if not vo.verified_at:
                vo.verified_at = now
            vo.is_verified = True
        else:
            db.session.add(VehicleOwner(
                vehicle_id=vehicle.id,
                owner_name=owner_name,
                phone=phone,
                is_verified=True,
                session_version=0,
                verified_at=now,
                last_login=None,
                created_at=now,
                updated_at=now,
            ))
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f"[VehicleOwner] sync failed for vehicle {vehicle.id}: {e}")


def get_first_unpaid_fine(vehicle_id):
    return Fine.query.filter_by(vehicle_id=vehicle_id, paid=False).order_by(Fine.issued_at.desc()).first()


def format_kmf_amount(amount):
    return int(round(float(amount))) if amount is not None else None


def calculate_penalty_amount(days_late):
    """
    Calculate penalty amount based on days late using configured penalty rates.
    
    Penalties apply to vehicles that have not renewed their vignette after March 31st (expiration date).
    Aux Comores, les vignettes expirent le 31 mars. Les pénalités ne s'appliquent que si le véhicule 
    ne renouvelle pas sa vignette après cette date.
    
    Args:
        days_late (int): Number of days past vignette expiry date (March 31st)
        
    Returns:
        float: Penalty amount in KMF. Returns 0 if no penalty applies or days_late is 0 or negative.
        
    Example (with penalties configured):
        - 0-10 days late: 0 KMF (no penalty)
        - 11-20 days late: (days - 10) × penalty_per_day KMF
        - 21-30 days late: (days - 20) × penalty_per_day KMF (if configured)
    """
    if not days_late or days_late <= 0:
        return 0.0

    try:
        from app.models import PenaltyRate
        rates = PenaltyRate.query.filter(PenaltyRate.is_active == True).all()
        return _penalty_amount_from_rates(days_late, rates)
    except Exception:
        return 0.0


def _penalty_amount_from_rates(days_late, rates):
    """Pure (query-free) part of calculate_penalty_amount — picks the
    best-matching rate out of an already-fetched `rates` list. Split out so
    list endpoints (e.g. get_vignette_vehicles) can fetch PenaltyRate.query
    once for the whole page instead of twice per vehicle (N+1 queries)."""
    if not days_late or days_late <= 0:
        return 0.0

    active_rates = [r for r in rates if r.is_active]
    penalty_rate = next(
        (r for r in active_rates if r.days_late_min <= days_late <= r.days_late_max),
        None
    )
    if not penalty_rate:
        return 0.0

    previous_max = 0
    prev_candidates = [r for r in active_rates if r.days_late_max < penalty_rate.days_late_min]
    if prev_candidates:
        previous_max = max(r.days_late_max for r in prev_candidates)

    penalty_per_day = float(penalty_rate.penalty_per_day)
    penalty_days = max(0, days_late - previous_max)
    return float(penalty_days * penalty_per_day)


def _vignette_price_from_rates(vehicle, rates):
    """Pure (query-free) part of calculate_vignette_price — picks the best-matching
    rate for `vehicle` out of an already-fetched `rates` list. Split out so list
    endpoints can fetch VignetteRate.query once for the whole page instead of once
    per vehicle (see get_vignette_rates_for_calculation / the batch callers below)."""
    if not vehicle:
        return 0.0

    vehicle_age = None
    if vehicle.year:
        try:
            current_year = now_comoros().year
            vehicle_age = current_year - int(vehicle.year)
        except Exception:
            vehicle_age = None

    def matches(rate):
        if vehicle.fiscal_class:
            if rate.fiscal_class is not None and rate.fiscal_class != vehicle.fiscal_class:
                return False
        elif rate.fiscal_class is not None:
            return False

        if vehicle.cv_class:
            if rate.cv_class is not None and rate.cv_class != vehicle.cv_class:
                return False
        elif rate.cv_class is not None:
            return False

        if vehicle.fuel_type:
            if rate.fuel_type is not None and rate.fuel_type != vehicle.fuel_type:
                return False
        elif rate.fuel_type is not None:
            return False

        if vehicle_age is not None:
            if rate.vehicle_age_min is not None and rate.vehicle_age_min > vehicle_age:
                return False
            if rate.vehicle_age_max is not None and rate.vehicle_age_max < vehicle_age:
                return False
        elif rate.vehicle_age_min is not None or rate.vehicle_age_max is not None:
            return False

        return True

    candidates = [r for r in rates if r.is_active and matches(r)]
    if not candidates:
        return 0.0

    def specificity_score(rate):
        score = 0
        if rate.fiscal_class is not None:
            score += 10
        if rate.cv_class is not None:
            score += 10
        if rate.fuel_type is not None:
            score += 10
        if rate.vehicle_age_min is not None or rate.vehicle_age_max is not None:
            score += 5
        return score

    candidates.sort(key=specificity_score, reverse=True)

    best_rate = candidates[0]
    base_price = float(best_rate.price_kmf) if best_rate.price_kmf else 0.0
    annual_ds = float(best_rate.annual_ds) if getattr(best_rate, 'annual_ds', None) is not None else 1000.0
    return base_price + annual_ds


def calculate_vignette_price(vehicle):
    """
    Calculate vignette price based on vehicle attributes using configured rates.

    Args:
        vehicle (Vehicle): Vehicle object with fiscal_class, cv_class, fuel_type, year.

    Returns:
        float: Total price in KMF (vignette base + annual DS). Returns 0.0 if no applicable rate found.
    """
    if not vehicle:
        return 0.0
    try:
        from app.models import VignetteRate
        rates = VignetteRate.query.filter(VignetteRate.is_active == True).all()
        return _vignette_price_from_rates(vehicle, rates)
    except Exception:
        return 0.0


def get_pending_vignette_request_expiry(vehicle):
    """Return a pending requested vignette expiry, if any.

    Only the vehicle's own request field counts — set explicitly by an agent
    via request_vignette_payment(). A Payment row created by the citizen app
    at checkout is NOT enough on its own: the app never tells the backend
    when someone backs out of checkout (it just navigates back), so an
    unconfirmed Payment is not proof anyone is actually paying. Until the
    payment is genuinely confirmed (which sets vignette_expiry directly), the
    vehicle must not show as "En attente".
    """
    return getattr(vehicle, 'vignette_payment_requested_expiry', None)


def get_vehicle_technical_inspection_block_message(vehicle, action="ajouter ou renouveler son assurance"):
    """Message explaining why an action requiring a valid technical inspection
    is blocked for this vehicle (insurance add/renew, vignette add/renew, ...),
    or None if it's valid. `action` is the trailing phrase describing what's
    blocked, e.g. "ajouter ou renouveler son assurance" / "ajouter une vignette"."""
    from app.models import TechnicalInspection
    from app.timezone_utils import now_comoros

    latest = (TechnicalInspection.query
              .filter_by(vehicle_id=vehicle.id, status='approved')
              .order_by(TechnicalInspection.issued_at.desc())
              .first())
    if not latest:
        return f"Ce véhicule n'a jamais fait de visite technique. Vous ne pouvez pas {action}."

    if not (latest.expiry_date and latest.expiry_date >= now_comoros().date()):
        return f"La visite technique de ce véhicule a expiré. Vous ne pouvez pas {action}."

    if not latest.smarttech_print_validated or latest.payment_status != 'paid':
        return f"La visite technique de ce véhicule est en attente de validation. Vous ne pouvez pas {action}."

    if not vehicle.has_valid_technical_inspection():
        return f"Une nouvelle visite technique est en cours pour ce véhicule. Vous ne pouvez pas {action} en attendant sa validation."

    return None


def get_vehicle_block_reason_for_insurance(vehicle):
    unpaid_fine = get_first_unpaid_fine(vehicle.id)
    if unpaid_fine:
        fine_label = f"Amende #{unpaid_fine.id}"
        if unpaid_fine.reason:
            fine_label += f" - {unpaid_fine.reason}"
        if unpaid_fine.amount is not None:
                fine_label += f" ({format_kmf_amount(unpaid_fine.amount)} KMF)"
        return f"{fine_label}. Vous devez d'abord la régler avant d'ajouter ou de modifier l'assurance."

    vt_message = get_vehicle_technical_inspection_block_message(vehicle)
    if vt_message:
        return vt_message

    try:
        qr_expired = vehicle.is_qr_code_expired()
    except Exception:
        qr_expired = False

    inactive_reasons = []
    if vehicle.status == 'inactive':
        inactive_reasons.append(f"statut: {vehicle.status}")
    if qr_expired:
        inactive_reasons.append("QR code expiré")

    if inactive_reasons:
        return "Ce véhicule est inactif (" + " et ".join(inactive_reasons) + "). Vous ne pouvez pas l'ajouter à l'assurance tant qu'il n'est pas réactivé."

    now_dt = now_comoros()
    now_dt_naive = now_dt.replace(tzinfo=None) if getattr(now_dt, 'tzinfo', None) else now_dt
    has_insurance_company = bool(vehicle.insurance_company and vehicle.insurance_company.strip())
    expiry_dt = vehicle.insurance_expiry
    expiry_dt_naive = expiry_dt.replace(tzinfo=None) if (expiry_dt and getattr(expiry_dt, 'tzinfo', None)) else expiry_dt
    has_active_insurance = has_insurance_company and (expiry_dt_naive is None or expiry_dt_naive >= now_dt_naive)

    if has_active_insurance:
        if vehicle.insurance_company:
            return f"Ce véhicule a déjà une assurance active ({vehicle.insurance_company})."
        return "Ce véhicule a déjà une assurance active."

    return None


def fine_to_block_payload(fine):
    if not fine:
        return None
    return {
        'id': fine.id,
        'reason': fine.reason,
        'amount': float(fine.amount) if fine.amount is not None else None,
        'officer': fine.officer,
        'issued_at': fine.issued_at.isoformat() if fine.issued_at else None,
        'issued_at_str': fine.issued_at.strftime('%d/%m/%Y %H:%M') if fine.issued_at else None,
        'receipt_number': fine.receipt_number,
    }


def get_insurance_block_info_for_vehicles(vehicles, action="ajouter ou renouveler son assurance"):
    """Batch equivalent of calling vehicle_has_unpaid_fines / get_first_unpaid_fine /
    get_vehicle_block_reason_for_insurance / Vehicle.has_valid_technical_inspection for each
    vehicle in a list — those do 1 (or more) fresh queries per vehicle, which turns a vehicle
    list page into hundreds of round-trips (very slow on Render's free-tier DB). This fetches
    all fines/inspections/drafts for the whole list in 3 queries total and replicates the exact
    same per-vehicle logic in Python. Returns {vehicle_id: {'has_unpaid_fines', 'unpaid_fine',
    'block_reason', 'has_valid_technical_inspection'}}."""
    from app.models import TechnicalInspection, TechnicalInspectionDraft
    from datetime import datetime as _datetime

    result = {}
    vehicle_ids = [v.id for v in vehicles]
    if not vehicle_ids:
        return result

    unpaid_fine_by_vehicle = {}
    for fine in (Fine.query
                 .filter(Fine.vehicle_id.in_(vehicle_ids), Fine.paid == False)
                 .order_by(Fine.vehicle_id, Fine.issued_at.desc())
                 .all()):
        unpaid_fine_by_vehicle.setdefault(fine.vehicle_id, fine)

    inspections_by_vehicle = {}
    for insp in (TechnicalInspection.query
                 .filter(TechnicalInspection.vehicle_id.in_(vehicle_ids))
                 .all()):
        inspections_by_vehicle.setdefault(insp.vehicle_id, []).append(insp)

    draft_vehicle_ids = {d.vehicle_id for d in (
        TechnicalInspectionDraft.query
        .filter(TechnicalInspectionDraft.vehicle_id.in_(vehicle_ids))
        .all()
    )}

    now_date = now_comoros().date()

    for vehicle in vehicles:
        vid = vehicle.id
        unpaid_fine = unpaid_fine_by_vehicle.get(vid)

        # Technical-inspection validity + block message (same 4-part definition as
        # Vehicle.has_valid_technical_inspection / get_vehicle_technical_inspection_block_message).
        inspections = inspections_by_vehicle.get(vid, [])
        approved = [i for i in inspections if i.status == 'approved']
        if not approved:
            vt_message = f"Ce véhicule n'a jamais fait de visite technique. Vous ne pouvez pas {action}."
            has_valid_ti = False
        else:
            latest = max(approved, key=lambda i: i.issued_at or _datetime.min)
            not_expired = bool(latest.expiry_date and latest.expiry_date >= now_date)
            paid = bool(latest.payment_status == 'paid')
            newer_cycle = any(
                i.inspected_at and latest.inspected_at and i.inspected_at > latest.inspected_at
                for i in inspections
            )
            new_cycle_in_progress = bool(vid in draft_vehicle_ids or newer_cycle)
            has_valid_ti = bool(not_expired and latest.smarttech_print_validated and paid and not new_cycle_in_progress)

            if not not_expired:
                vt_message = f"La visite technique de ce véhicule a expiré. Vous ne pouvez pas {action}."
            elif not latest.smarttech_print_validated or not paid:
                vt_message = f"La visite technique de ce véhicule est en attente de validation. Vous ne pouvez pas {action}."
            elif new_cycle_in_progress:
                vt_message = f"Une nouvelle visite technique est en cours pour ce véhicule. Vous ne pouvez pas {action} en attendant sa validation."
            else:
                vt_message = None

        if unpaid_fine:
            fine_label = f"Amende #{unpaid_fine.id}"
            if unpaid_fine.reason:
                fine_label += f" - {unpaid_fine.reason}"
            if unpaid_fine.amount is not None:
                fine_label += f" ({format_kmf_amount(unpaid_fine.amount)} KMF)"
            block_reason = f"{fine_label}. Vous devez d'abord la régler avant d'ajouter ou de modifier l'assurance."
        elif vt_message:
            block_reason = vt_message
        else:
            try:
                qr_expired = vehicle.is_qr_code_expired()
            except Exception:
                qr_expired = False
            inactive_reasons = []
            if vehicle.status == 'inactive':
                inactive_reasons.append(f"statut: {vehicle.status}")
            if qr_expired:
                inactive_reasons.append("QR code expiré")

            if inactive_reasons:
                block_reason = "Ce véhicule est inactif (" + " et ".join(inactive_reasons) + "). Vous ne pouvez pas l'ajouter à l'assurance tant qu'il n'est pas réactivé."
            else:
                now_dt = now_comoros()
                now_dt_naive = now_dt.replace(tzinfo=None) if getattr(now_dt, 'tzinfo', None) else now_dt
                has_insurance_company = bool(vehicle.insurance_company and vehicle.insurance_company.strip())
                expiry_dt = vehicle.insurance_expiry
                expiry_dt_naive = expiry_dt.replace(tzinfo=None) if (expiry_dt and getattr(expiry_dt, 'tzinfo', None)) else expiry_dt
                has_active_insurance = has_insurance_company and (expiry_dt_naive is None or expiry_dt_naive >= now_dt_naive)

                if has_active_insurance:
                    block_reason = f"Ce véhicule a déjà une assurance active ({vehicle.insurance_company})." if vehicle.insurance_company else "Ce véhicule a déjà une assurance active."
                else:
                    block_reason = None

        result[vid] = {
            'has_unpaid_fines': unpaid_fine is not None,
            'unpaid_fine': fine_to_block_payload(unpaid_fine),
            'block_reason': block_reason,
            'has_valid_technical_inspection': has_valid_ti,
        }

    return result


def _is_noop_vehicle_update_history(action, notes):
    """Return True for old vehicle update history rows that only captured unchanged values."""
    action_text = (action or '').strip().lower()
    if not action_text.startswith('mise à jour:'):
        return False

    notes_text = (notes or '').strip()
    if 'ancien:' not in notes_text.lower() or '→ nouveau:' not in notes_text.lower():
        return False

    try:
        old_part = notes_text.split('Ancien:', 1)[1].split('→ Nouveau:', 1)[0].strip()
        new_part = notes_text.split('→ Nouveau:', 1)[1].strip()
    except Exception:
        return False

    def _normalize(value):
        return (value or '').strip().strip('—').strip()

    old_value = _normalize(old_part)
    new_value = _normalize(new_part)
    return old_value == new_value or (old_value == '' and new_value == '')

def _build_pdf_table(buffer, title_text, headers, rows, landscape_mode=False):
    """Helper function to build a professional PDF table with header/footer."""
    if not REPORTLAB_AVAILABLE:
        return None
    pagesize = landscape(A4) if landscape_mode else A4
    leftMargin = rightMargin = 2*cm
    topMargin = 3.5*cm
    bottomMargin = 2*cm
    doc = SimpleDocTemplate(buffer, pagesize=pagesize, leftMargin=leftMargin, rightMargin=rightMargin, topMargin=topMargin, bottomMargin=bottomMargin)
    styles = getSampleStyleSheet()
    elems = []

    # Date et info du rapport
    date_info = now_comoros().strftime('%d/%m/%Y à %H:%M')
    elems.append(Spacer(1, 0.5*cm))
    
    # Titre principal avec style personnalisé
    from reportlab.lib.styles import ParagraphStyle
    title_style = ParagraphStyle(
        'CustomTitle',
        parent=styles['Heading1'],
        fontSize=18,
        textColor=colors.HexColor('#1a1a1a'),
        spaceAfter=8,
        alignment=1,  # Center
        fontName='Helvetica-Bold'
    )
    elems.append(Paragraph(title_text, title_style))
    
    # Ligne de séparation
    from reportlab.graphics.shapes import Drawing, Line
    d = Drawing(pagesize[0] - leftMargin - rightMargin, 1)
    line = Line(0, 0, pagesize[0] - leftMargin - rightMargin, 0)
    line.strokeColor = colors.HexColor('#007bff')
    line.strokeWidth = 2
    d.add(line)
    elems.append(d)
    elems.append(Spacer(1, 0.3*cm))
    
    # Informations du rapport
    info_style = ParagraphStyle(
        'InfoStyle',
        parent=styles['Normal'],
        fontSize=9,
        textColor=colors.HexColor('#666666')
    )
    elems.append(Paragraph(f'<b>Date du rapport:</b> {date_info}', info_style))
    elems.append(Paragraph(f'<b>Nombre d\'enregistrements:</b> {len(rows)}', info_style))
    elems.append(Spacer(1, 0.5*cm))

    # Prepare table data (headers + rows)
    data = [headers] + rows

    # Estimate column widths
    total_width = pagesize[0] - leftMargin - rightMargin
    col_count = len(headers)
    default_w = total_width / col_count
    colWidths = [default_w] * col_count
    
    # Adjust widths for specific columns
    for i, h in enumerate(headers):
        lh = str(h).lower()
        # Make owner/propriétaire column wider so long names fit nicely
        if 'propri' in lh or ('owner' in lh and 'address' not in lh):
            colWidths[i] = default_w * 2.8
        # Keep address/notes wide as before
        elif 'address' in lh or 'notes' in lh or 'owner_address' in lh:
            colWidths[i] = default_w * 2.5
        # Make "Motif" column wider for fines report
        elif 'motif' in lh:
            colWidths[i] = default_w * 3.0
        # Reduce date columns in fines report
        elif 'mis le' in lh or 'payée le' in lh or 'émis le' in lh:
            colWidths[i] = default_w * 0.7
        # Reduce immatriculation column
        elif 'immatriculation' in lh:
            colWidths[i] = default_w * 0.9
        # Reduce montant column
        elif 'montant' in lh:
            colWidths[i] = default_w * 0.8
        # Reduce agent column
        elif 'agent' in lh or 'officer' in lh:
            colWidths[i] = default_w * 0.7
    
    # Normalize widths
    s = sum(colWidths)
    if s != total_width:
        factor = total_width / s
        colWidths = [w * factor for w in colWidths]

    table = Table(data, repeatRows=1, colWidths=colWidths)
    table.setStyle(TableStyle([
        # En-tête du tableau
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#007bff')),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 9),
        ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
        ('VALIGN', (0, 0), (-1, 0), 'MIDDLE'),
        ('TOPPADDING', (0, 0), (-1, 0), 8),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 8),
        
        # Corps du tableau
        ('BACKGROUND', (0, 1), (-1, -1), colors.white),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f8f9fa')]),
        ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 1), (-1, -1), 8),
        ('ALIGN', (0, 1), (-1, -1), 'LEFT'),
        ('VALIGN', (0, 1), (-1, -1), 'TOP'),
        ('TOPPADDING', (0, 1), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 1), (-1, -1), 6),
        ('LEFTPADDING', (0, 0), (-1, -1), 6),
        ('RIGHTPADDING', (0, 0), (-1, -1), 6),
        
        # Bordures
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#dee2e6')),
        ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#007bff')),
    ]))
    elems.append(table)

    # header/footer callbacks
    def _on_page(c, doc):
        c.saveState()
        
        # En-tête avec fond coloré
        c.setFillColor(colors.HexColor('#007bff'))
        c.rect(0, pagesize[1] - 2.8*cm, pagesize[0], 2.8*cm, fill=True, stroke=False)
        
        # Logo ou nom de l'organisation
        c.setFillColor(colors.white)
        c.setFont('Helvetica-Bold', 16)
        try:
            if os.path.exists(logo_path):
                c.drawImage(logo_path, leftMargin, pagesize[1] - 2.5*cm, width=2*cm, height=2*cm, preserveAspectRatio=True, mask='auto')
                c.drawString(leftMargin + 2.5*cm, pagesize[1] - 1.5*cm, 'SYSTÈME DE CONTRÔLE POLICIER')
            else:
                c.drawString(leftMargin, pagesize[1] - 1.5*cm, '🚔 SYSTÈME DE CONTRÔLE POLICIER')
        except Exception:
            c.drawString(leftMargin, pagesize[1] - 1.5*cm, '🚔 SYSTÈME DE CONTRÔLE POLICIER')
        
        # Sous-titre de l'en-tête
        c.setFont('Helvetica', 10)
        c.drawString(leftMargin, pagesize[1] - 2*cm, 'Direction de la Sécurité Publique')
        
        # Pied de page avec ligne
        c.setStrokeColor(colors.HexColor('#dee2e6'))
        c.setLineWidth(0.5)
        c.line(leftMargin, 1.5*cm, pagesize[0] - rightMargin, 1.5*cm)
        
        # Informations du pied de page
        c.setFillColor(colors.HexColor('#666666'))
        c.setFont('Helvetica', 8)
        page_num = c.getPageNumber()
        
        # Gauche: Date de génération
        c.drawString(leftMargin, 1*cm, f'Généré le {now_comoros().strftime("%d/%m/%Y à %H:%M")}')
        
        # Centre: Confidentiel
        c.drawCentredString(pagesize[0] / 2.0, 1*cm, '📋 Document Officiel - Confidentiel')
        
        # Droite: Numéro de page
        c.drawRightString(pagesize[0] - rightMargin, 1*cm, f'Page {page_num}')
        
        c.restoreState()

    doc.build(elems, onFirstPage=_on_page, onLaterPages=_on_page)
    buffer.seek(0)
    return buffer


def roles_required(*allowed_roles):
    """Decorator to restrict access to users with given roles (or admin)."""
    def deco(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            if not current_user.is_authenticated:
                return redirect(url_for('auth.login', next=request.path))
            # determine role: prefer `role` field, fall back to is_admin
            role = getattr(current_user, 'role', None)
            if not role and getattr(current_user, 'is_admin', False):
                role = 'administrateur'
            if role == 'administrateur' or role in allowed_roles:
                return f(*args, **kwargs)
            abort(403)
        return wrapped
    return deco


def mm_section_required(section):
    """Restrict a page/endpoint dedicated to a single mobile-money section (e.g.
    'cartes_grises') to agents who have been granted that section. Admins and
    agents with no restriction configured (mm_sections empty) always pass."""
    def deco(f):
        @wraps(f)
        @roles_required('mobile_money_agent')
        def wrapped(*args, **kwargs):
            if not current_user.has_mm_section(section):
                abort(403)
            return f(*args, **kwargs)
        return wrapped
    return deco


# Maps each mobile-money section key to its dedicated page route, so an agent
# restricted to a subset of sections can be sent straight there instead of the
# overview Dashboard (reserved for agents with full access).
MM_SECTION_ROUTES = {
    'amendes': 'main.mobile_money_amendes_page',
    'vignettes': 'main.mobile_money_vignettes_page',
    'cartes_grises': 'main.mobile_money_cartes_grises_page',
    'visite_technique': 'main.mobile_money_visite_technique_page',
    'licence_pro': 'main.mobile_money_licence_pro_page',
    'dossiers_permis': 'main.mobile_money_dossiers_permis_page',
    'archive': 'main.mobile_money_archive_page',
}


def mm_agent_landing_url(user):
    """Where a mobile_money_agent should land (on '/' or right after login): the
    overview Dashboard if they have every section, otherwise their first allowed
    section page, or the profile page if none has been granted at all."""
    if user.has_full_mm_access:
        return url_for('main.mobile_money_dashboard')
    for key, _ in MM_AGENT_SECTIONS:
        if user.has_mm_section(key):
            return url_for(MM_SECTION_ROUTES[key])
    return url_for('main.profile_page')


@main_bp.route('/uploads/<path:filename>')
def serve_upload(filename):
    """Serve files from UPLOAD_FOLDER (persistent disk on Render, static/ in dev)."""
    return send_from_directory(current_app.config['UPLOAD_FOLDER'], filename)


@main_bp.route('/')
def index():
    """Page d'accueil du dashboard"""
    # Require login before showing the public index/welcome page
    if not current_user.is_authenticated:
        return redirect(url_for('auth.login', next=url_for('main.index')))
    
    # Redirect insurance accounts to their dashboard
    from app.models import InsuranceAccount
    if isinstance(current_user, InsuranceAccount):
        return redirect(url_for('main.insurance_dashboard'))
    
    # Redirect agent_impot to vignette dashboard
    if getattr(current_user, 'role', None) == 'agent_impot':
        return redirect(url_for('main.vignette_dashboard'))

    # Redirect mobile money agents to their payment dashboard (or their first
    # allowed section page, if they don't have access to every section)
    if getattr(current_user, 'role', None) == 'mobile_money_agent':
        return redirect(mm_agent_landing_url(current_user))
    
    return render_template('index.html')


@main_bp.route('/dashboard')
@roles_required('administrateur','judiciaire','dgrtr')
def dashboard():
    _require_dr_only()
    query = Vehicle.query
    if current_user.role == 'judiciaire' and current_user.country:
        query = query.filter(Vehicle.owner_island == current_user.country)
    recent = query.order_by(Vehicle.registration_date.desc()).limit(10).all()
    initial_vehicles = [v.to_dict() for v in recent]
    return render_template('dashboard.html', initial_vehicles=initial_vehicles)


@main_bp.route('/insurance-dashboard')
@login_required
def insurance_dashboard():
    """Dashboard for insurance accounts to manage their vehicles"""
    # Check if user is an insurance account
    if not isinstance(current_user, InsuranceAccount):
        current_app.logger.warning(f"Non-insurance account tried to access dashboard: {current_user.__class__.__name__} ID={current_user.id}")
        abort(403)

    if not current_user.is_active:
        current_app.logger.warning(f"Inactive insurance account tried to access dashboard: {current_user.username}")
        abort(403)

    return render_template('insurance_dashboard.html')


def _require_auto_ecole_account():
    from app.models import AutoEcoleAccount
    if not isinstance(current_user, AutoEcoleAccount):
        abort(403)
    if not current_user.is_active:
        abort(403)


def _require_auto_ecole_documents_validated():
    """Tant que le DGRTR n'a pas validé les documents de l'auto-école, seules les
    pages Documents et Examen lui restent accessibles."""
    _require_auto_ecole_account()
    if not current_user.auto_ecole or not current_user.auto_ecole.documents_validated:
        flash("Vos documents sont en attente de validation par le DGRTR. Cette page n'est pas encore accessible.", "warning")
        return redirect(url_for('main.auto_ecole_documents_page'))
    return None


@main_bp.route('/auto-ecole-dashboard')
@login_required
def auto_ecole_dashboard():
    blocked = _require_auto_ecole_documents_validated()
    if blocked:
        return blocked
    return render_template('auto_ecole_dashboard.html')


@main_bp.route('/auto-ecole/candidats')
@login_required
def auto_ecole_candidats_page():
    blocked = _require_auto_ecole_documents_validated()
    if blocked:
        return blocked
    return render_template('auto_ecole_candidats.html')


@main_bp.route('/auto-ecole/vehicules')
@login_required
def auto_ecole_vehicules_page():
    blocked = _require_auto_ecole_documents_validated()
    if blocked:
        return blocked
    return render_template('auto_ecole_vehicules.html')


@main_bp.route('/auto-ecole/documents')
@login_required
def auto_ecole_documents_page():
    _require_auto_ecole_account()
    return render_template('auto_ecole_documents.html')


@main_bp.route('/auto-ecole/examen')
@login_required
def auto_ecole_examen_page():
    _require_auto_ecole_account()
    from app.models import ExamQuestion
    return render_template('auto_ecole_examen.html', exam_themes=ExamQuestion.THEMES)


@main_bp.route('/insurance-sigva')
@login_required
def insurance_sigva():
    """S.I.G.V.A commission page for insurance accounts."""
    if not isinstance(current_user, InsuranceAccount) or not current_user.is_active:
        abort(403)
    return render_template('insurance_sigva.html')


@main_bp.route('/insurance-sigva/receipt/<month>')
@login_required
def insurance_sigva_receipt(month):
    """Generate a PDF receipt for a confirmed commission month."""
    import re as _re, io
    from flask import send_file
    from app.models import InsuranceAccount, QRCodePayment, SmartTechSetting, VehicleInsuranceAssignment
    from app.timezone_utils import ensure_comoros, now_comoros
    from datetime import timezone, timedelta, datetime
    import calendar

    if not isinstance(current_user, InsuranceAccount) or not current_user.is_active:
        abort(403)
    if not _re.match(r'^\d{4}-\d{2}$', month):
        abort(400)

    ins = current_user.insurance
    commission_rate = int(SmartTechSetting.get('insurance_commission', 0))
    COMOROS_TZ = timezone(timedelta(hours=3))

    # Check the month is confirmed
    rval = SmartTechSetting.get('commission_received_%s_%s' % (ins.id, month), '')
    if not rval or rval == '0':
        abort(404)
    parts = str(rval).split('|', 1)
    confirmed_at_str = parts[0]
    confirmed_by     = parts[1] if len(parts) > 1 else None

    # Commission data for the month
    year_n, month_n = map(int, month.split('-'))
    last_day = calendar.monthrange(year_n, month_n)[1]
    m_start  = datetime(year_n, month_n, 1, 0, 0, 0, tzinfo=COMOROS_TZ)
    m_end    = datetime(year_n, month_n, last_day, 23, 59, 59, tzinfo=COMOROS_TZ)

    assignments = VehicleInsuranceAssignment.query.filter_by(insurance_account_id=current_user.id).all()
    vehicle_ids = list({a.vehicle_id for a in assignments})
    if vehicle_ids:
        from app.models import QRCodePayment
        qr_all = QRCodePayment.query.filter(
            QRCodePayment.vehicle_id.in_(vehicle_ids),
            QRCodePayment.status == 'paid'
        ).all()
    else:
        qr_all = []
    m_qr = [q for q in qr_all if q.paid_at and m_start <= ensure_comoros(q.paid_at) <= m_end]
    acts = sum(1 for q in m_qr if q.payment_type == 'activation')
    rens = sum(1 for q in m_qr if q.payment_type == 'renewal')
    commission = (acts + rens) * commission_rate

    MONTHS_FR = ['Janvier','Février','Mars','Avril','Mai','Juin',
                 'Juillet','Août','Septembre','Octobre','Novembre','Décembre']
    month_label = MONTHS_FR[month_n - 1] + ' ' + str(year_n)

    # ── Build PDF ──
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import cm, mm
    from reportlab.platypus import (SimpleDocTemplate, Paragraph, Spacer,
                                    Table, TableStyle, HRFlowable, KeepTogether)
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_CENTER, TA_LEFT, TA_RIGHT

    # ── Palette ──
    NAVY     = colors.HexColor('#0B1D35')
    NAVY2    = colors.HexColor('#122540')
    CYAN     = colors.HexColor('#00B4CC')
    CYAN_LT  = colors.HexColor('#E5F7FA')
    GREEN    = colors.HexColor('#0D7A45')
    GREEN_LT = colors.HexColor('#EAF7F0')
    GREEN_BD = colors.HexColor('#A8D5BE')
    SLATE    = colors.HexColor('#556070')
    STEEL    = colors.HexColor('#E4EAF1')
    WHITE    = colors.white

    confirmed_at_display = '—'
    try:
        from datetime import datetime as _dt2
        confirmed_at_display = _dt2.fromisoformat(confirmed_at_str).strftime('%d/%m/%Y à %H:%M')
    except Exception:
        confirmed_at_display = confirmed_at_str

    receipt_ref = f'SIGVA/{ins.id:04d}/{year_n}/{month_n:02d}'
    generated_at = now_comoros().strftime('%d/%m/%Y à %H:%M')

    buf = io.BytesIO()
    MX, MY = 1.8*cm, 1.5*cm
    doc = SimpleDocTemplate(buf, pagesize=A4,
                            leftMargin=MX, rightMargin=MX,
                            topMargin=MY, bottomMargin=MY)
    W = A4[0] - 2*MX
    styles = getSampleStyleSheet()

    # ── Typography ──
    def ps(name, **kw):
        return ParagraphStyle(name, parent=styles['Normal'], **kw)

    hdr_brand  = ps('HB', fontSize=15, fontName='Helvetica-Bold', textColor=WHITE, leading=18)
    hdr_sub    = ps('HS', fontSize=8,  fontName='Helvetica',      textColor=colors.HexColor('#90B8D4'), leading=11, spaceBefore=2)
    hdr_ref_l  = ps('RL', fontSize=8,  fontName='Helvetica',      textColor=colors.HexColor('#90B8D4'), alignment=TA_RIGHT, leading=11)
    hdr_ref_v  = ps('RV', fontSize=13, fontName='Helvetica-Bold', textColor=WHITE, alignment=TA_RIGHT, leading=16)
    hdr_recu   = ps('RC', fontSize=9,  fontName='Helvetica-Bold', textColor=CYAN,  alignment=TA_RIGHT, leading=11, spaceBefore=3)

    meta_s     = ps('ME', fontSize=7.5, textColor=SLATE, alignment=TA_RIGHT)
    sec_s      = ps('SE', fontSize=8.5, fontName='Helvetica-Bold', textColor=SLATE,
                    spaceBefore=14, spaceAfter=5, letterSpacing=0.8)
    lbl_s      = ps('LB', fontSize=8,  textColor=SLATE, leading=11)
    val_s      = ps('VL', fontSize=10, fontName='Helvetica-Bold', textColor=NAVY, leading=13)
    val_sm     = ps('VS', fontSize=8.5,fontName='Helvetica-Bold', textColor=NAVY, leading=11)
    amt_lbl_s  = ps('AL', fontSize=8,  fontName='Helvetica-Bold', textColor=CYAN,
                    alignment=TA_CENTER, letterSpacing=1.2, spaceAfter=2)
    amt_val_s  = ps('AV', fontSize=28, fontName='Helvetica-Bold', textColor=NAVY, alignment=TA_CENTER)
    amt_sub_s  = ps('AS', fontSize=8,  textColor=SLATE, alignment=TA_CENTER, spaceBefore=2)
    det_hdr_s  = ps('DH', fontSize=8,  fontName='Helvetica-Bold', textColor=WHITE,
                    alignment=TA_CENTER, leading=11)
    det_val_s  = ps('DV', fontSize=9,  alignment=TA_CENTER, leading=12, textColor=NAVY)
    det_amt_s  = ps('DA', fontSize=9,  fontName='Helvetica-Bold', alignment=TA_CENTER,
                    leading=12, textColor=NAVY)
    cert_ttl_s = ps('CT', fontSize=13, fontName='Helvetica-Bold', textColor=GREEN,
                    alignment=TA_CENTER, spaceAfter=2)
    cert_lbl_s = ps('CL', fontSize=8,  textColor=SLATE, leading=11)
    cert_val_s = ps('CV', fontSize=9.5,fontName='Helvetica-Bold', textColor=NAVY, leading=13)
    foot_s     = ps('FT', fontSize=7,  textColor=SLATE, alignment=TA_CENTER)

    def p(text, style=None): return Paragraph(str(text) if text else '—', style or det_val_s)
    def fmt(n):              return f'{round(n):,}'.replace(',', ' ') + ' KMF'

    story = []

    # ══════════════════════════════════════════════
    # HEADER BAND
    # ══════════════════════════════════════════════
    hdr_left = [
        Paragraph('Smart Development', hdr_brand),
        Paragraph('Système S.I.G.V.A · Commission Assurance', hdr_sub),
    ]
    hdr_right = [
        Paragraph('REÇU DE COMMISSION', hdr_recu),
        Paragraph(receipt_ref, hdr_ref_v),
        Paragraph('Référence document', hdr_ref_l),
    ]
    hdr_tbl = Table(
        [[hdr_left, hdr_right]],
        colWidths=[W*0.55, W*0.45],
    )
    hdr_tbl.setStyle(TableStyle([
        ('BACKGROUND',    (0,0), (-1,-1), NAVY),
        ('TOPPADDING',    (0,0), (-1,-1), 16),
        ('BOTTOMPADDING', (0,0), (-1,-1), 16),
        ('LEFTPADDING',   (0,0), (0,0),  16),
        ('RIGHTPADDING',  (-1,0),(-1,-1),16),
        ('LEFTPADDING',   (1,0), (1,-1), 8),
        ('VALIGN',        (0,0), (-1,-1), 'MIDDLE'),
    ]))
    story.append(hdr_tbl)

    # Cyan accent stripe
    story.append(Table([['']], colWidths=[W]))
    story[-1].setStyle(TableStyle([
        ('BACKGROUND',    (0,0), (-1,-1), CYAN),
        ('TOPPADDING',    (0,0), (-1,-1), 2),
        ('BOTTOMPADDING', (0,0), (-1,-1), 0),
    ]))

    # Meta line (ref + date) right-aligned
    story.append(Spacer(1, 0.25*cm))
    story.append(Paragraph(
        f'Réf. {receipt_ref}  ·  Généré le {generated_at}',
        meta_s))
    story.append(Spacer(1, 0.5*cm))

    # ══════════════════════════════════════════════
    # PARTIES : Émetteur | Destinataire
    # ══════════════════════════════════════════════
    emetteur = [
        Paragraph('ÉMETTEUR', sec_s),
        Paragraph('Smart Development', val_s),
        Paragraph('Système S.I.G.V.A', ps('e2', fontSize=8.5, textColor=SLATE, leading=11)),
        Paragraph('République des Comores', ps('e3', fontSize=8.5, textColor=SLATE, leading=11)),
    ]
    destinataire = [
        Paragraph('DESTINATAIRE', ps('DS', fontSize=8.5, fontName='Helvetica-Bold',
                  textColor=SLATE, spaceBefore=0, spaceAfter=5, letterSpacing=0.8)),
        Paragraph(ins.company_name, val_s),
        Paragraph(ins.island or 'Comores', ps('d2', fontSize=8.5, textColor=SLATE, leading=11)),
        Paragraph('Compagnie d\'assurance', ps('d3', fontSize=8.5, textColor=SLATE, leading=11)),
    ]
    parties_tbl = Table([[emetteur, destinataire]], colWidths=[W*0.5, W*0.5])
    parties_tbl.setStyle(TableStyle([
        ('BACKGROUND',    (1,0), (1,-1), STEEL),
        ('TOPPADDING',    (0,0), (-1,-1), 12),
        ('BOTTOMPADDING', (0,0), (-1,-1), 12),
        ('LEFTPADDING',   (0,0), (0,-1), 0),
        ('RIGHTPADDING',  (0,0), (0,-1), 16),
        ('LEFTPADDING',   (1,0), (1,-1), 16),
        ('VALIGN',        (0,0), (-1,-1), 'TOP'),
        ('LINEAFTER',     (0,0), (0,-1), 0.5, STEEL),
    ]))
    story.append(parties_tbl)
    story.append(Spacer(1, 0.6*cm))

    # ══════════════════════════════════════════════
    # PÉRIODE
    # ══════════════════════════════════════════════
    period_data = [
        [p('PÉRIODE', ps('PL', fontSize=8, fontName='Helvetica-Bold', textColor=SLATE,
                          letterSpacing=0.8, alignment=TA_CENTER)),
         p('TAUX UNITAIRE', ps('TL', fontSize=8, fontName='Helvetica-Bold', textColor=SLATE,
                                letterSpacing=0.8, alignment=TA_CENTER))],
        [p(month_label, ps('PV', fontSize=12, fontName='Helvetica-Bold', textColor=NAVY,
                            alignment=TA_CENTER)),
         p(f'{commission_rate:,} KMF / véhicule'.replace(',', ' '),
           ps('TV', fontSize=11, fontName='Helvetica-Bold', textColor=NAVY,
               alignment=TA_CENTER))],
    ]
    period_tbl = Table(period_data, colWidths=[W*0.5, W*0.5])
    period_tbl.setStyle(TableStyle([
        ('BACKGROUND',    (0,0), (-1,0), CYAN_LT),
        ('BACKGROUND',    (0,1), (-1,1), colors.white),
        ('BOX',           (0,0), (-1,-1), 0.8, CYAN),
        ('LINEAFTER',     (0,0), (0,-1), 0.5, CYAN),
        ('TOPPADDING',    (0,0), (-1,-1), 8),
        ('BOTTOMPADDING', (0,0), (-1,-1), 8),
        ('VALIGN',        (0,0), (-1,-1), 'MIDDLE'),
    ]))
    story.append(period_tbl)
    story.append(Spacer(1, 0.55*cm))

    # ══════════════════════════════════════════════
    # AMOUNT BOX
    # ══════════════════════════════════════════════
    amt_box = Table([
        [Paragraph('MONTANT DE LA COMMISSION', amt_lbl_s)],
        [Paragraph(fmt(commission), amt_val_s)],
        [Paragraph(f'{acts + rens} véhicule(s) × {commission_rate:,} KMF'.replace(',', ' '), amt_sub_s)],
    ], colWidths=[W])
    amt_box.setStyle(TableStyle([
        ('BACKGROUND',    (0,0), (-1,-1), colors.white),
        ('BOX',           (0,0), (-1,-1), 1.5, CYAN),
        ('TOPPADDING',    (0,0), (-1,-1), 12),
        ('BOTTOMPADDING', (0,0), (-1,0),  4),
        ('BOTTOMPADDING', (0,1), (-1,1),  4),
        ('BOTTOMPADDING', (0,2), (-1,2), 12),
        ('LEFTPADDING',   (0,0), (-1,-1), 10),
        ('RIGHTPADDING',  (0,0), (-1,-1), 10),
        ('VALIGN',        (0,0), (-1,-1), 'MIDDLE'),
    ]))
    story.append(amt_box)
    story.append(Spacer(1, 0.6*cm))

    # ══════════════════════════════════════════════
    # BREAKDOWN TABLE
    # ══════════════════════════════════════════════
    story.append(Paragraph('DÉTAIL DU CALCUL', sec_s))
    det_data = [
        [p('Activations', det_hdr_s), p('Renouvellements', det_hdr_s),
         p('Total véhicules', det_hdr_s), p('Taux unitaire', det_hdr_s), p('Commission', det_hdr_s)],
        [p(str(acts), det_val_s), p(str(rens), det_val_s), p(str(acts + rens), det_val_s),
         p(fmt(commission_rate), det_val_s), p(fmt(commission), det_amt_s)],
    ]
    det_tbl = Table(det_data, colWidths=[W*0.17, W*0.22, W*0.21, W*0.2, W*0.2])
    det_tbl.setStyle(TableStyle([
        ('BACKGROUND',    (0,0), (-1,0), NAVY),
        ('BACKGROUND',    (0,1), (-1,1), colors.HexColor('#F7F9FC')),
        ('BOX',           (0,0), (-1,-1), 0.5, STEEL),
        ('LINEBELOW',     (0,0), (-1,0), 0.5, NAVY2),
        ('GRID',          (0,0), (-1,-1), 0.4, STEEL),
        ('TOPPADDING',    (0,0), (-1,-1), 8),
        ('BOTTOMPADDING', (0,0), (-1,-1), 8),
        ('VALIGN',        (0,0), (-1,-1), 'MIDDLE'),
        # Highlight commission column
        ('BACKGROUND',    (4,1), (4,1), CYAN_LT),
        ('TEXTCOLOR',     (4,1), (4,1), NAVY),
    ]))
    story.append(det_tbl)
    story.append(Spacer(1, 0.7*cm))

    # ══════════════════════════════════════════════
    # CERTIFICATION BLOCK
    # ══════════════════════════════════════════════
    cert_inner = [
        [Paragraph('✓  RÉCEPTION CONFIRMÉE', cert_ttl_s)],
        [Spacer(1, 0.15*cm)],
        [Table([
            [p('Date de confirmation', cert_lbl_s), p(confirmed_at_display, cert_val_s)],
            [p('Validé par',           cert_lbl_s), p(confirmed_by or '—',   cert_val_s)],
        ], colWidths=[W*0.32, W*0.50],
        style=TableStyle([
            ('TOPPADDING',    (0,0), (-1,-1), 5),
            ('BOTTOMPADDING', (0,0), (-1,-1), 5),
            ('LEFTPADDING',   (0,0), (-1,-1), 0),
            ('RIGHTPADDING',  (0,0), (-1,-1), 0),
            ('LINEBELOW',     (0,0), (-1,-2), 0.3, GREEN_BD),
            ('VALIGN',        (0,0), (-1,-1), 'MIDDLE'),
        ]))],
    ]
    cert_content_tbl = Table(cert_inner, colWidths=[W*0.86])
    cert_content_tbl.setStyle(TableStyle([
        ('TOPPADDING',    (0,0), (-1,-1), 4),
        ('BOTTOMPADDING', (0,0), (-1,-1), 4),
        ('LEFTPADDING',   (0,0), (-1,-1), 0),
        ('RIGHTPADDING',  (0,0), (-1,-1), 0),
        ('ALIGN',         (0,0), (-1,-1), 'CENTER'),
    ]))
    cert_outer = Table([[cert_content_tbl]], colWidths=[W])
    cert_outer.setStyle(TableStyle([
        ('BACKGROUND',    (0,0), (-1,-1), GREEN_LT),
        ('BOX',           (0,0), (-1,-1), 1.2, GREEN),
        ('TOPPADDING',    (0,0), (-1,-1), 14),
        ('BOTTOMPADDING', (0,0), (-1,-1), 14),
        ('LEFTPADDING',   (0,0), (-1,-1), 20),
        ('RIGHTPADDING',  (0,0), (-1,-1), 20),
        ('VALIGN',        (0,0), (-1,-1), 'MIDDLE'),
    ]))
    story.append(KeepTogether(cert_outer))
    story.append(Spacer(1, 0.8*cm))

    # ══════════════════════════════════════════════
    # FOOTER
    # ══════════════════════════════════════════════
    story.append(Table([['']], colWidths=[W]))
    story[-1].setStyle(TableStyle([
        ('BACKGROUND',    (0,0), (-1,-1), CYAN),
        ('TOPPADDING',    (0,0), (-1,-1), 1),
        ('BOTTOMPADDING', (0,0), (-1,-1), 0),
    ]))
    story.append(Spacer(1, 0.2*cm))
    story.append(Paragraph(
        f'Ce document est généré automatiquement par le Système S.I.G.V.A — Smart Development · {generated_at}',
        foot_s))

    doc.build(story)
    buf.seek(0)
    filename = f'recu_SIGVA_{ins.company_name.replace(" ", "_")}_{month}.pdf'
    return send_file(buf, mimetype='application/pdf',
                     as_attachment=True, download_name=filename)


@main_bp.route('/mobile-money-dashboard')
@roles_required('mobile_money_agent')
def mobile_money_dashboard():
    """Overview/aperçu dashboard for mobile money agents — reserved for agents
    with full access; a restricted agent is sent to their first allowed section."""
    if not current_user.has_full_mm_access:
        return redirect(mm_agent_landing_url(current_user))
    return render_template('mobile_money_apercu.html')


@main_bp.route('/mobile-money-amendes')
@mm_section_required('amendes')
def mobile_money_amendes_page():
    """Fine payment confirmation page for mobile money agents."""
    return render_template('mobile_money_dashboard.html')


@main_bp.route('/api/mobile-money/stats')
@roles_required('mobile_money_agent')
def api_mm_stats():
    """Quick stats for the mobile money dashboard — SQL aggregates only (no bulk
    row loading), since this is polled every 30s and 'unpaid fines' in particular
    only grows over the system's lifetime, unbounded by any date filter."""
    from app.models import Fine, Vehicle, CarteGrise
    from sqlalchemy import func

    unpaid_vehicles, unpaid_total = db.session.query(
        func.count(func.distinct(Fine.vehicle_id)),
        func.coalesce(func.sum(Fine.amount), 0),
    ).filter(Fine.paid == False).one()

    cg_pending = CarteGrise.query.filter_by(status='en_attente_paiement').count()

    today_start = now_comoros().replace(hour=0, minute=0, second=0, microsecond=0)

    fines_today, fines_today_total = db.session.query(
        func.count(Fine.id),
        func.coalesce(func.sum(Fine.amount), 0),
    ).filter(Fine.paid == True, Fine.paid_at >= today_start).one()

    vignettes_today, vignettes_today_total = db.session.query(
        func.count(Vehicle.id),
        func.coalesce(func.sum(Vehicle.vignette_last_paid_total_amount), 0),
    ).filter(Vehicle.vignette_last_paid_at >= today_start).one()

    cg_today, cg_today_total = db.session.query(
        func.count(CarteGrise.id),
        func.coalesce(func.sum(CarteGrise.prix), 0),
    ).filter(
        CarteGrise.status.in_(['en_attente', 'signee']),
        CarteGrise.updated_at >= today_start,
    ).one()

    fines_today_total = round(float(fines_today_total), 2)
    vignettes_today_total = round(float(vignettes_today_total), 2)
    cg_today_total = round(float(cg_today_total), 2)
    today_total = round(fines_today_total + vignettes_today_total + cg_today_total, 2)

    return jsonify({
        'unpaid_vehicles': unpaid_vehicles,
        'unpaid_total': round(float(unpaid_total), 2),
        'cg_pending': cg_pending,
        'fines_paid_today': fines_today,
        'fines_paid_today_total': fines_today_total,
        'vignettes_today': vignettes_today,
        'vignettes_today_total': vignettes_today_total,
        'cg_today': cg_today,
        'cg_today_total': cg_today_total,
        'today_total': today_total,
    })


@main_bp.route('/mobile-money-vignettes')
@mm_section_required('vignettes')
def mobile_money_vignettes_page():
    """Dashboard for mobile money agents to accept vignette renewal payments."""
    return render_template('mobile_money_vignettes.html')


@main_bp.route('/mobile-money-cartes-grises')
@mm_section_required('cartes_grises')
def mobile_money_cartes_grises_page():
    from app.models import SmartTechSetting
    cg_price = float(SmartTechSetting.get('carte_grise_price', 0) or 0)
    return render_template('mobile_money_cartes_grises.html', cg_price=cg_price)


@main_bp.route('/api/mobile-money/cartes-grises', methods=['GET'])
@mm_section_required('cartes_grises')
def api_mm_cartes_grises_list():
    from app.models import CarteGrise, Vehicle
    query = (CarteGrise.query
             .filter(CarteGrise.status == 'en_attente_paiement')
             .join(Vehicle))
    query = mm_agent_island_filter(query, Vehicle.owner_island)
    cgs = query.order_by(CarteGrise.signature_requested_at.desc()).all()
    result = []
    for cg in cgs:
        v = cg.vehicle
        d = cg.to_dict()
        d['owner_name']  = v.owner_name or ''
        d['owner_phone'] = v.owner_phone or ''
        d['owner_island'] = v.owner_island or ''
        d['license_plate'] = v.license_plate or ''
        result.append(d)
    return jsonify(result)


@main_bp.route('/api/mobile-money/cartes-grises/<int:cg_id>/confirm-payment', methods=['POST'])
@mm_section_required('cartes_grises')
def api_mm_cg_confirm_payment(cg_id):
    from app.models import CarteGrise
    cg = CarteGrise.query.get_or_404(cg_id)
    if cg.status != 'en_attente_paiement':
        return jsonify({'error': 'Statut invalide pour cette action'}), 400
    cg.status = 'en_attente'
    cg.paid_at = now_comoros()
    cg.paid_by = current_user.username
    cg.receipt_number = f'CG-{cg.id}-{int(cg.paid_at.timestamp())}'
    db.session.commit()
    return jsonify({'success': True, 'carte_grise': cg.to_dict()})


@main_bp.route('/mobile-money-visite-technique')
@mm_section_required('visite_technique')
def mobile_money_visite_technique_page():
    """Page for mobile money agents to collect payment for technical inspections,
    before the judiciaire fills in the checklist (inspector already assigned)."""
    return render_template('mobile_money_visite_technique.html')


@main_bp.route('/mobile-money-licence-pro')
@mm_section_required('licence_pro')
def mobile_money_licence_pro_page():
    """Page for mobile money agents to collect payment for Licence Professionnelle
    requests, before they move into the Directeur Général's validation queue."""
    return render_template('mobile_money_licence_pro.html')


@main_bp.route('/mobile-money-dossiers-permis')
@mm_section_required('dossiers_permis')
def mobile_money_dossiers_permis_page():
    """Page for mobile money agents to collect the dossier fee for new driver's
    license applications (searched by NIN), once the first 5 documents have been
    verified by the secretariat."""
    return render_template('mobile_money_dossiers_permis.html')


@main_bp.route('/api/mobile-money/visite-technique/pending', methods=['GET'])
@mm_section_required('visite_technique')
def api_mm_visite_technique_pending():
    """Technical inspection drafts (inspector assigned) still awaiting payment."""
    from app.models import TechnicalInspectionDraft
    q = request.args.get('q', '').strip()
    query = (TechnicalInspectionDraft.query
             .filter_by(payment_status='unpaid')
             .join(Vehicle))
    query = mm_agent_island_filter(query, Vehicle.owner_island)
    if q:
        query = query.filter(
            db.or_(
                Vehicle.license_plate.ilike(f'%{q}%'),
                Vehicle.owner_name.ilike(f'%{q}%'),
            )
        )
    drafts = query.order_by(TechnicalInspectionDraft.created_at.asc()).all()
    from app.mobile_pay import _get_technical_inspection_price
    results = []
    for draft in drafts:
        d = draft.to_dict()
        d['price_kmf'] = draft.price_kmf if draft.price_kmf is not None else _get_technical_inspection_price(draft.vehicle)
        results.append(d)
    return jsonify(results)


@main_bp.route('/api/mobile-money/visite-technique/<int:draft_id>/confirm-payment', methods=['POST'])
@mm_section_required('visite_technique')
def api_mm_confirm_visite_technique_payment(draft_id):
    """Collect payment in person for a technical inspection draft (before the checklist)."""
    from app.models import TechnicalInspectionDraft
    from app.mobile_pay import _get_technical_inspection_price, _get_technical_inspection_duration_months

    draft = TechnicalInspectionDraft.query.get_or_404(draft_id)
    if draft.payment_status == 'paid':
        return jsonify({'error': 'Cette visite technique est déjà payée.'}), 400

    draft.payment_status = 'paid'
    draft.price_kmf = draft.price_kmf if draft.price_kmf is not None else _get_technical_inspection_price(draft.vehicle)
    draft.duration_months = draft.duration_months if draft.duration_months is not None else _get_technical_inspection_duration_months(draft.vehicle)
    draft.payment_channel = 'agent_huri_money'
    draft.paid_by = current_user.username
    draft.paid_at = now_comoros()
    db.session.commit()
    return jsonify(draft.to_dict())


@main_bp.route('/mobile-money-archive')
@mm_section_required('archive')
def mobile_money_archive_page():
    """Archive page for mobile money agents showing paid fines and paid vignettes."""
    return render_template('mobile_money_archive.html')


@main_bp.route('/vignette-dashboard')
@roles_required('agent_impot')
def vignette_dashboard():
    """Dashboard for tax agents to monitor vehicle vignettes"""
    return render_template('vignette_dashboard.html')


@main_bp.route('/vignette-without')
@roles_required('agent_impot')
def vignette_without_dashboard():
    """Dashboard for tax agents to monitor vehicles without vignette"""
    return render_template('vignette_without_dashboard.html')


@main_bp.route('/insurance-profile')
@login_required
def insurance_profile():
    """Profile page for insurance accounts to update their information"""
    if not isinstance(current_user, InsuranceAccount) or not current_user.is_active:
        abort(403)
    return render_template('insurance_profile.html')


@main_bp.route('/insurance-reports')
@login_required
def insurance_reports():
    """Reports page for insurance accounts to view and print reports"""
    if not isinstance(current_user, InsuranceAccount) or not current_user.is_active:
        abort(403)
    return render_template('insurance_reports.html')


@main_bp.route('/insurance-attestation')
@login_required
def insurance_attestation():
    if not isinstance(current_user, InsuranceAccount) or not current_user.is_active:
        abort(403)
    return render_template('insurance_attestation.html')


@main_bp.route('/uninsured-vehicles')
@login_required
def uninsured_vehicles_page():
    """Page showing uninsured vehicles (insurance accounts only)"""
    # Check if user is an insurance account
    if not isinstance(current_user, InsuranceAccount) or not current_user.is_active:
        abort(403)
    return render_template('uninsured_vehicles.html')


@main_bp.route('/add-vehicle-insurance')
@login_required
def add_vehicle_insurance_page():
    """Page for insurance accounts to add new vehicles"""
    # Check if user is an insurance account
    if not isinstance(current_user, InsuranceAccount) or not current_user.is_active:
        abort(403)
    return render_template('add_vehicle_insurance.html')


@main_bp.route('/vehicles')
@roles_required('administrateur','judiciaire','dgrtr')
def vehicles_page():
    _require_dr_only()
    return render_template('vehicles.html')


@main_bp.route('/licenses')
@roles_required('administrateur', 'dgrtr')
def licenses_page():
    # Directeur régional has access here (scoped to their own island) unlike
    # the other DGRTR-internal pages _require_dgrtr_staff() still blocks them
    # from — only employe stays excluded on this one.
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'employe':
        abort(403)
    return render_template('licenses.html')


@main_bp.route('/dgrtr-dashboard')
@roles_required('administrateur', 'dgrtr')
def dgrtr_dashboard():
    # Directeur régional has access here too — scoped to their own island's
    # dossiers (see list_dossiers_permis), can process through verification
    # but doesn't see the DG-signature/DT-print steps (hidden client-side).
    return render_template('dgrtr_dashboard.html')


@main_bp.route('/dgrtr-statistiques')
@roles_required('administrateur', 'dgrtr')
def dgrtr_statistiques():
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_technique', 'directeur_general'):
        abort(403)
    return render_template('dgrtr_stats.html')


@main_bp.route('/dgrtr-dossiers-complets')
@roles_required('administrateur', 'dgrtr')
def dgrtr_dossiers_complets():
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) != 'directeur_technique':
        from flask import abort
        abort(403)
    return render_template('dgrtr_dossiers_complets.html')


@main_bp.route('/dgrtr/licence-professionnelle')
@roles_required('administrateur', 'dgrtr')
def dgrtr_licence_professionnelle():
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_technique', 'directeur_general'):
        abort(403)
    return render_template('dgrtr_licence_professionnelle.html')


@main_bp.route('/dgrtr/auto-ecoles')
@roles_required('administrateur', 'dgrtr')
def dgrtr_auto_ecoles():
    """Gestion des auto-écoles agréées — accessible au DG, DT et DR."""
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_general', 'directeur_technique', 'directeur_regional'):
        abort(403)
    return render_template('dgrtr_auto_ecoles.html')


@main_bp.route('/dgrtr/auto-ecoles/nouvelle')
@roles_required('administrateur', 'dgrtr')
def dgrtr_auto_ecole_new():
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_general', 'directeur_technique', 'directeur_regional'):
        abort(403)
    return render_template('dgrtr_auto_ecole_form.html', auto_ecole=None, auto_ecole_data=None)


@main_bp.route('/driving-test')
def driving_test_page():
    """Page publique où un candidat entre son NIN pour passer l'examen théorique.
    Aucune authentification : inaccessible tant que la date fixée par le DG n'est
    pas arrivée, et le lien doit porter le jeton (?t=...) du round actuellement ouvert."""
    from app.models import ExamSetting
    settings = ExamSetting.get()
    token = (request.args.get('t') or '').strip()
    has_date = settings.exam_date is not None
    is_open = settings.is_open
    link_valid = bool(settings.link_token) and token == settings.link_token
    return render_template('driving_test.html',
                            exam_active=is_open and link_valid,
                            link_invalid=is_open and not link_valid,
                            exam_not_open_yet=has_date and not is_open,
                            exam_date=settings.exam_date.strftime('%d/%m/%Y') if settings.exam_date else '',
                            exam_open_time=settings.exam_open_time.strftime('%H:%M') if settings.exam_open_time else '00:00',
                            exam_token=token,
                            questions_per_exam=settings.questions_per_exam,
                            session_duration_minutes=settings.session_duration_minutes,
                            min_correct_to_pass=settings.min_correct_to_pass)


@main_bp.route('/dgrtr/examen')
@roles_required('administrateur', 'dgrtr')
def dgrtr_examen():
    """Banque de questions de l'examen théorique — accessible au DG, au DT et aux employés DGRTR."""
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_general', 'directeur_technique', 'employe'):
        abort(403)
    from app.models import ExamQuestion
    return render_template('dgrtr_examen.html', exam_themes=ExamQuestion.THEMES)


@main_bp.route('/dgrtr/auto-ecoles/<int:auto_ecole_id>')
@roles_required('administrateur', 'dgrtr')
def dgrtr_auto_ecole_detail(auto_ecole_id):
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_general', 'directeur_technique', 'directeur_regional'):
        abort(403)
    from app.models import AutoEcole
    ae = AutoEcole.query.get_or_404(auto_ecole_id)
    return render_template('dgrtr_auto_ecole_detail.html', auto_ecole=ae, auto_ecole_data=ae.to_dict())


@main_bp.route('/dgrtr/preinscriptions')
@roles_required('administrateur', 'dgrtr')
def dgrtr_preinscriptions():
    if current_user.role == 'dgrtr':
        abort(403)
    return render_template('dgrtr_preinscriptions.html')


@main_bp.route('/dgrtr/auto-ecoles/<int:auto_ecole_id>/modifier')
@roles_required('administrateur', 'dgrtr')
def dgrtr_auto_ecole_edit(auto_ecole_id):
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_general', 'directeur_technique', 'directeur_regional'):
        abort(403)
    from app.models import AutoEcole
    ae = AutoEcole.query.get_or_404(auto_ecole_id)
    return render_template('dgrtr_auto_ecole_form.html', auto_ecole=ae, auto_ecole_data=ae.to_dict())


@main_bp.route('/dgrtr-licence-pro-complet')
@roles_required('administrateur', 'dgrtr')
def dgrtr_licence_pro_complet():
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_technique', 'directeur_general'):
        abort(403)
    return render_template('dgrtr_licence_pro_complet.html')


@main_bp.route('/dgrtr/licence-pro/<int:req_id>/print')
@roles_required('administrateur', 'dgrtr')
def dgrtr_licence_pro_print(req_id):
    from app.models import LicenceProRequest, LicenseSetting, LICENCE_PRO_ACTIVITES
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_technique', 'directeur_general'):
        abort(403)
    req = LicenceProRequest.query.get_or_404(req_id)
    if req.status == 'printed' and req.reprint_status != 'approved':
        abort(403)
    if req.status not in ('validated', 'printed'):
        abort(403)
    lic = req.license
    settings = LicenseSetting.get()
    front_title = LICENCE_PRO_ACTIVITES.get(req.activite_type, {}).get(
        'print_title', 'Licence Professionnelle de Transport Public et Taxi'
    )

    import qrcode, io, base64 as _b64
    qr_data_uri = None
    if lic:
        _qr = qrcode.QRCode(box_size=5, border=2)
        _qr.add_data(f'LICENCE_PRO:{req.lp_number}')
        _qr.make(fit=True)
        _img = _qr.make_image(fill_color='black', back_color='white').convert('RGBA')
        _img.putdata([(255, 255, 255, 0) if px[0] > 200 and px[1] > 200 and px[2] > 200 else px
                      for px in _img.getdata()])
        _buf = io.BytesIO()
        _img.save(_buf, format='PNG')
        qr_data_uri = 'data:image/png;base64,' + _b64.b64encode(_buf.getvalue()).decode('ascii')

    # Printing moved to Smart Tech (like the driver's license biometric card) —
    # the DT/DG only consult this page now, they never actually print from here.
    return render_template(
        'dgrtr_licence_pro_print.html',
        req=req, lic=lic, settings=settings, qr_data_uri=qr_data_uri, front_title=front_title,
        readonly=True,
    )


@main_bp.route('/dgrtr/ajouter-permis')
@roles_required('administrateur', 'dgrtr')
def dgrtr_add_license():
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) != 'employe':
        abort(403)
    return render_template('dgrtr_add_license.html')


@main_bp.route('/dgrtr/validation-permis-existant')
@roles_required('administrateur', 'dgrtr')
def dgrtr_license_add_requests():
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_technique', 'directeur_general'):
        abort(403)
    return render_template('dgrtr_license_add_requests.html')


@main_bp.route('/dgrtr/photo-permis')
@roles_required('administrateur', 'dgrtr')
def dgrtr_photo_license():
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) != 'employe':
        abort(403)
    return render_template('dgrtr_photo_license.html')


def compute_category_expiries(lic, settings, main_expiry):
    """Return {code: 'DD/MM/YYYY'} for each owned category.
    If category_validity[code].mode == 'custom', expiry = date_obtention + years.
    Otherwise falls back to main_expiry (the license-level expiry date)."""
    from dateutil.relativedelta import relativedelta
    try:
        raw_details = json.loads(lic.category_details) if lic.category_details else {}
    except (ValueError, TypeError):
        raw_details = {}
    try:
        cat_validity = json.loads(settings.category_validity) if settings.category_validity else {}
    except (ValueError, TypeError):
        cat_validity = {}
    result = {}
    for code, det in raw_details.items():
        entry = cat_validity.get(code, {})
        expiry = None
        if entry.get('mode') == 'custom' and entry.get('years'):
            date_str = det.get('date')
            if date_str:
                try:
                    obtention = datetime.strptime(date_str, '%Y-%m-%d').date()
                    expiry = obtention + relativedelta(years=int(entry['years']))
                except Exception:
                    pass
        if expiry is None:
            expiry = main_expiry
        if expiry:
            result[code] = expiry.strftime('%d/%m/%Y')
    return result


@main_bp.route('/dgrtr/licenses/<int:license_id>/print-a4')
@roles_required('administrateur', 'dgrtr')
def dgrtr_license_print_a4(license_id):
    _require_dgrtr_staff()
    from app.models import DriverLicense, LicenseSetting
    from dateutil.relativedelta import relativedelta
    lic = DriverLicense.query.get_or_404(license_id)
    settings = LicenseSetting.get()
    category_details = parse_category_details(lic)
    months = settings.temp_validity_months or 12
    computed_expiry = lic.issue_date + relativedelta(months=months) if lic.issue_date else None
    main_expiry = lic.expiry_date or computed_expiry
    computed_cat_expiries = compute_category_expiries(lic, settings, main_expiry)
    # Le PDF A4 DGRTR est toujours un permis temporaire
    return render_template('dgrtr_license_a4.html', lic=lic, settings=settings,
                           category_details=category_details, force_temporaire=True,
                           computed_expiry=main_expiry,
                           computed_cat_expiries=computed_cat_expiries)


@main_bp.route('/licenses/<int:license_id>/qrcode')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def license_qrcode(license_id):
    from app.models import DriverLicense
    lic = DriverLicense.query.get_or_404(license_id)
    qr = qrcode.QRCode(box_size=6, border=2)
    qr.add_data(lic.license_number)
    qr.make(fit=True)
    img = qr.make_image(fill_color='black', back_color='white')
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return send_file(buf, mimetype='image/png')


def parse_category_details(lic):
    """Parse a DriverLicense.category_details JSON blob and reformat its
    date/expiration fields from ISO (YYYY-MM-DD) to display (DD/MM/YYYY)."""
    try:
        raw_details = json.loads(lic.category_details) if lic.category_details else {}
    except (ValueError, TypeError):
        raw_details = {}
    category_details = {}
    for cat, d in raw_details.items():
        formatted = dict(d)
        for field in ('date', 'expiration'):
            if d.get(field):
                try:
                    formatted[field] = datetime.strptime(d[field], '%Y-%m-%d').strftime('%d/%m/%Y')
                except ValueError:
                    pass
        category_details[cat] = formatted
    return category_details


@main_bp.route('/licenses/<int:license_id>/print')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def license_print(license_id):
    from app.models import DriverLicense, LicenseSetting
    from dateutil.relativedelta import relativedelta
    lic = DriverLicense.query.get_or_404(license_id)
    settings = LicenseSetting.get()
    force_temporaire = request.args.get('temporaire') == '1'
    is_temporaire_display = force_temporaire or lic.type_permis == 'temporaire'
    computed_expiry = None
    display_issue_date = lic.issue_date
    if is_temporaire_display:
        # The provisional A4 attestation's validity runs from the day it's
        # printed (not the license's original issue date) for the temp duration.
        from app.timezone_utils import now_comoros
        display_issue_date = now_comoros().date()
        computed_expiry = display_issue_date + relativedelta(months=(settings.temp_validity_months or 12))
    elif not lic.expiry_date and lic.issue_date:
        computed_expiry = lic.issue_date + relativedelta(years=(settings.permanent_validity_years or 10))
    main_expiry = computed_expiry if is_temporaire_display else (lic.expiry_date or computed_expiry)
    computed_cat_expiries = compute_category_expiries(lic, settings, main_expiry)
    category_details = parse_category_details(lic)

    # A directeur_regional printing a temporary attestation signs it under
    # their own name/signature — reusing the same per-island signature
    # already configured in "Paramètres — Cartes Grises" rather than a
    # separate upload. Falls back to the DG's settings otherwise.
    signer_name = settings.directeur_general_name
    signer_signature_url = settings.directeur_signature_url
    signer_title = 'Directeur Général des Routes et Transports Routiers'
    if (is_temporaire_display and getattr(current_user, 'role', '') == 'dgrtr'
            and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional'):
        from app.models import CarteGriseSetting
        cg_settings = CarteGriseSetting.get(current_user.country or 'Grande Comore')
        if cg_settings.signature_filename:
            signer_name = cg_settings.directeur_nom or current_user.full_name or current_user.username
            signer_signature_url = cg_settings.signature_url
            signer_title = 'Directeur Régional des Routes et Transports Routiers'

    return render_template('license_print.html', lic=lic, settings=settings,
                           force_temporaire=force_temporaire, computed_expiry=computed_expiry,
                           display_issue_date=display_issue_date,
                           computed_cat_expiries=computed_cat_expiries,
                           category_details=category_details,
                           signer_name=signer_name, signer_signature_url=signer_signature_url,
                           signer_title=signer_title)


@main_bp.route('/licenses/<int:license_id>/print-folded')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def license_print_folded(license_id):
    from app.models import DriverLicense, LicenseSetting
    from dateutil.relativedelta import relativedelta
    lic = DriverLicense.query.get_or_404(license_id)
    settings = LicenseSetting.get()
    computed_expiry = None
    if not lic.expiry_date and lic.issue_date:
        if lic.type_permis == 'temporaire':
            computed_expiry = lic.issue_date + relativedelta(months=(settings.temp_validity_months or 12))
        else:
            computed_expiry = lic.issue_date + relativedelta(years=(settings.permanent_validity_years or 10))
    main_expiry = lic.expiry_date or computed_expiry
    computed_cat_expiries = compute_category_expiries(lic, settings, main_expiry)
    category_details = parse_category_details(lic)
    return render_template('license_folded_card.html', lic=lic, settings=settings,
                           computed_expiry=computed_expiry, category_details=category_details,
                           computed_cat_expiries=computed_cat_expiries)


@main_bp.route('/licenses/insurance-view/<license_number>')
@login_required
def license_insurance_view(license_number):
    """View a folded license card for an insurance account (only for their registered drivers)."""
    from app.models import DriverLicense, LicenseSetting, VehicleInsuranceAssignment, InsuranceAccount
    from dateutil.relativedelta import relativedelta
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Forbidden"}), 403
    num = license_number.strip().upper()
    assignments = VehicleInsuranceAssignment.query.filter_by(insurance_account_id=current_user.id).all()
    allowed = set()
    for a in assignments:
        if a.driver_license_numbers:
            try:
                allowed.update(json.loads(a.driver_license_numbers))
            except Exception:
                pass
    if num not in allowed:
        return "Permis non autorisé", 403
    lic = DriverLicense.query.filter_by(license_number=num).first_or_404()
    settings = LicenseSetting.get()
    computed_expiry = None
    if not lic.expiry_date and lic.issue_date:
        if lic.type_permis == 'temporaire':
            computed_expiry = lic.issue_date + relativedelta(months=(settings.temp_validity_months or 12))
        else:
            computed_expiry = lic.issue_date + relativedelta(years=(settings.permanent_validity_years or 10))
    main_expiry = lic.expiry_date or computed_expiry
    computed_cat_expiries = compute_category_expiries(lic, settings, main_expiry)
    category_details = parse_category_details(lic)
    return render_template('license_folded_card.html', lic=lic, settings=settings,
                           computed_expiry=computed_expiry, category_details=category_details,
                           computed_cat_expiries=computed_cat_expiries)


def _photo_to_b64(photo_url):
    """Convert a photo URL (Cloudinary or local /uploads/...) to a base64 data URI."""
    if not photo_url:
        return None
    try:
        import base64 as _b64
        if photo_url.startswith('https://'):
            import urllib.request
            with urllib.request.urlopen(photo_url, timeout=8) as resp:
                data = resp.read()
                mime = resp.headers.get_content_type() or 'image/jpeg'
        else:
            # Local file: strip leading slash and resolve under UPLOAD_FOLDER
            rel = photo_url.lstrip('/')  # e.g. "uploads/license_photos/file.jpg"
            local_path = os.path.join(current_app.config['UPLOAD_FOLDER'],
                                      *rel.split('/')[1:])  # skip "uploads/"
            with open(local_path, 'rb') as f:
                data = f.read()
            ext = os.path.splitext(local_path)[1].lower()
            mime = {'jpg': 'image/jpeg', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
                    '.png': 'image/png', '.webp': 'image/webp'}.get(ext, 'image/jpeg')
        return f"data:{mime};base64,{_b64.b64encode(data).decode()}"
    except Exception:
        return None


@main_bp.route('/licenses/<int:license_id>/print-card')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def license_print_card(license_id):
    from app.models import DriverLicense, LicenseSetting
    from dateutil.relativedelta import relativedelta
    lic = DriverLicense.query.get_or_404(license_id)
    is_directeur = current_user.role == 'dgrtr' and current_user.dgrtr_type in ('directeur_general', 'directeur_technique')
    if not lic.smarttech_print_validated and current_user.role != 'administrateur' and not is_directeur:
        abort(403)
    settings = LicenseSetting.get()
    computed_expiry = None
    if not lic.expiry_date and lic.issue_date:
        if lic.type_permis == 'temporaire':
            computed_expiry = lic.issue_date + relativedelta(months=(settings.temp_validity_months or 12))
        else:
            computed_expiry = lic.issue_date + relativedelta(years=(settings.permanent_validity_years or 10))
    main_expiry = lic.expiry_date or computed_expiry
    computed_cat_expiries = compute_category_expiries(lic, settings, main_expiry)
    category_details = parse_category_details(lic)
    # DGRTR/admin only consult the card here — SmartTech is the one that
    # validates and prints it (and marks it printed) from their own dashboard.
    readonly = True
    holder_cats = [c.strip() for c in (lic.categories or '').split(',') if c.strip()]
    template = 'license_card_militaire.html' if 'M' in holder_cats else 'license_card.html'
    photo_b64 = _photo_to_b64(lic.photo_url)
    signature_b64 = _photo_to_b64(settings.directeur_signature_url)
    return render_template(template, lic=lic, settings=settings, now_comoros=now_comoros,
                           computed_expiry=computed_expiry, category_details=category_details,
                           computed_cat_expiries=computed_cat_expiries, readonly=readonly,
                           photo_b64=photo_b64, signature_b64=signature_b64)


@main_bp.route('/licenses/print-requests')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def license_print_requests_page():
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional':
        abort(403)
    return render_template('license_print_requests.html')


@main_bp.route('/licenses/<int:license_id>/print-history')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def license_print_history(license_id):
    from app.models import DriverLicense, LicenseSetting, PointReductionHistory
    lic = DriverLicense.query.get_or_404(license_id)
    settings = LicenseSetting.get()
    history = PointReductionHistory.query.filter_by(license_id=license_id)\
        .order_by(PointReductionHistory.created_at.desc()).all()
    return render_template('license_print_history.html', lic=lic, settings=settings, history=history)


@main_bp.route('/reports')
@roles_required('administrateur','judiciaire','dgrtr')
def reports_page():
    _require_dr_only()
    _block_directeur_general()
    return render_template('reports.html')


@main_bp.route('/fines')
@roles_required('administrateur','policier')
def fines_page():
    """Page d'administration des amandes/fines"""
    return render_template('fines.html')


@main_bp.route('/fines/stats')
@roles_required()
def fines_stats_page():
    """Page de statistiques des amandes"""
    return render_template('fines_stats.html')


@main_bp.route('/exoneration')
@roles_required('administrateur')
def exoneration_page():
    """Page de gestion des véhicules exonérés"""
    return render_template('exoneration.html')


@main_bp.route('/alerts')
@roles_required('policier', 'judiciaire', 'dgrtr')
def alerts_page():
    _require_dr_only()
    return render_template('alerts.html')


@main_bp.route('/recherche')
@roles_required('administrateur', 'policier')
def recherche_page():
    """Page de recherche de permis par véhicule (policier)"""
    return render_template('recherche.html')


@main_bp.route('/avertissements')
@roles_required('administrateur', 'policier')
def avertissements_page():
    """Page listant les avertissements véhicule (éléments constatés non conformes après la visite technique)."""
    return render_template('avertissements.html')


@main_bp.route('/enquete-moralite')
@roles_required('administrateur', 'policier')
def enquete_moralite_page():
    """Enquête de moralité — préalable requis à une demande de Licence Professionnelle."""
    return render_template('enquete_moralite.html')


@main_bp.route('/enquete-moralite/attestation/<int:inquiry_id>')
@roles_required('administrateur', 'policier')
def attestation_moralite_print(inquiry_id):
    """Attestation imprimable du résultat d'une enquête de moralité."""
    from app.models import MoralityInquiry, LICENCE_PRO_ACTIVITES
    inquiry = MoralityInquiry.query.get_or_404(inquiry_id)
    lic = inquiry.license
    issue_city = {
        'Grande Comore': 'Moroni',
        'Anjouan': 'Mutsamudu',
        'Moheli': 'Fomboni',
    }.get(lic.holder_island if lic else None, 'Moroni')
    activite_label = LICENCE_PRO_ACTIVITES.get(inquiry.activite_type, {}).get('label', '')
    return render_template('attestation_moralite.html', inquiry=inquiry, lic=lic, issue_city=issue_city, activite_label=activite_label)


@main_bp.route('/api/avertissements')
@roles_required('administrateur', 'policier')
def api_avertissements():
    from app.models import VehicleWarning
    q = request.args.get('q', '').strip()
    archived = request.args.get('archived', '').strip() == '1'

    query = VehicleWarning.query.join(Vehicle)
    if archived:
        query = query.filter(VehicleWarning.resolved_at.isnot(None))
    else:
        query = query.filter(VehicleWarning.resolved_at.is_(None))
    if q:
        query = query.filter(
            db.or_(
                Vehicle.license_plate.ilike(f'%{q}%'),
                Vehicle.owner_name.ilike(f'%{q}%'),
            )
        )
    query = apply_island_filter(query, Vehicle.owner_island)
    order_col = VehicleWarning.resolved_at if archived else VehicleWarning.issued_at
    warnings = query.order_by(order_col.desc()).limit(300).all()
    return jsonify([w.to_dict() for w in warnings])


@main_bp.route('/api/avertissements/<int:warning_id>/validate', methods=['POST'])
@roles_required('administrateur', 'policier')
def api_avertissement_validate(warning_id):
    """A reviewing officer checks the submitted repair evidence (photo/note) and
    validates it — only then does the warning disappear from the vehicle detail
    screen (mobile) and the citizen dashboard."""
    from app.models import VehicleWarning
    warning = VehicleWarning.query.get_or_404(warning_id)
    if warning.resolved_at:
        return jsonify({'error': 'Cet avertissement est déjà validé.'}), 400
    if not warning.repair_submitted_at:
        return jsonify({'error': 'Aucune confirmation de réparation à valider pour cet avertissement.'}), 400

    warning.resolved_by = current_user.username
    warning.resolved_at = now_comoros()
    db.session.commit()
    return jsonify({'success': True, 'warning': warning.to_dict()})


@vehicle_bp.route('/stats', methods=['GET'])
@login_required
def get_vehicle_stats():
    """Retourner les statistiques des véhicules en JSON"""
    country = request.args.get('country', type=str)  # New country filter for admin
    
    query = db.session.query(Vehicle)
    query = apply_island_filter(query, Vehicle.owner_island, force_country=country)
    
    total_vehicles = query.with_entities(func.count(Vehicle.id)).scalar() or 0

    # Compter par type de véhicule
    vehicle_by_type = query.with_entities(
        Vehicle.vehicle_type,
        func.count(Vehicle.id).label('count')
    ).group_by(Vehicle.vehicle_type).all()

    # Compter par statut
    vehicle_by_status = query.with_entities(
        Vehicle.status,
        func.count(Vehicle.id).label('count')
    ).group_by(Vehicle.status).all()

    return jsonify({
        'total_vehicles': total_vehicles,
        'by_type': [{'type': v[0], 'count': v[1]} for v in vehicle_by_type],
        'by_status': [{'status': v[0], 'count': v[1]} for v in vehicle_by_status],
    })
@vehicle_bp.route('/list', methods=['GET'])
@login_required
def get_vehicles_list():
    """Retourner les véhicules les plus récents (Date d'Inscription) — utilisé
    uniquement par le widget "Véhicules Enregistrés" du dashboard, qui n'en
    affiche jamais que les 10 premiers. Limité côté serveur pour éviter de
    charger tout le parc (des milliers de véhicules) juste pour ça."""
    country = request.args.get('country', type=str)  # New country filter for admin

    query = Vehicle.query
    query = apply_island_filter(query, Vehicle.owner_island, force_country=country)
    vehicles = query.order_by(Vehicle.registration_date.desc()).limit(10).all()
    return jsonify([v.to_dict() for v in vehicles])


@vehicle_bp.route('/last-update', methods=['GET'])
@login_required
def vehicles_last_update():
    """Lightweight endpoint: returns the most recent updated_at and vehicle count.
    Used by the dashboard to detect changes without fetching all vehicle data."""
    from sqlalchemy import func
    country = request.args.get('country', type=str)
    query = Vehicle.query
    query = apply_island_filter(query, Vehicle.owner_island, force_country=country)
    result = query.with_entities(
        func.max(Vehicle.updated_at).label('last_update'),
        func.count(Vehicle.id).label('total')
    ).one()
    last_update = result.last_update.strftime('%Y-%m-%d %H:%M:%S') if result.last_update else ''
    return jsonify({'last_update': last_update, 'total': result.total})


@vehicle_bp.route('/<int:vehicle_id>', methods=['GET'])
@login_required
def get_vehicle_detail(vehicle_id):
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    d = vehicle.to_dict()
    d['fines'] = [f.to_dict() for f in vehicle.fines.filter_by(paid=False).all()]
    cg = getattr(vehicle, 'carte_grise', None)
    if cg:
        d['carte_grise'] = cg.to_dict()
    else:
        d['carte_grise'] = None
    return jsonify(d)


@vehicle_bp.route('/query', methods=['GET'])
@login_required
def query_vehicles():
    """Retourner une liste filtrée de véhicules selon query params"""
    q = request.args.get('q', type=str)
    vtype = request.args.get('type', type=str)
    status = request.args.get('status', type=str)
    start = request.args.get('start_date', type=str)
    end = request.args.get('end_date', type=str)
    country = request.args.get('country', type=str)  # New country filter for admin

    expired = request.args.get('expired', type=str)
    qr_expired = request.args.get('qr_expired', type=str)
    insurance_expired = request.args.get('insurance_expired', type=str)

    query = Vehicle.query
    query = apply_island_filter(query, Vehicle.owner_island, force_country=country)
    from app.models import SmartTechAccount
    if isinstance(current_user, SmartTechAccount):
        # Pending vehicles are only shown in "En attente d'activation QR" /
        # "En attente d'impression QR Code", never in the main "Actifs" table
        query = query.filter(Vehicle.qr_pending_approval == False)
        query = query.filter(Vehicle.qr_code_expiry.isnot(None))
        if current_user.role == 'employe':
            emp_island = current_user.employee.island if current_user.employee else None
            if emp_island:
                query = query.filter(Vehicle.owner_island == emp_island)
    if vtype:
        query = query.filter(Vehicle.vehicle_type == vtype)
    # "pending" (En attente QR) is a status tab in its own right on the
    # frontend, distinct from status=active/inactive/suspended — mirrors the
    # semantics the client used to apply itself after fetching everything.
    pending = request.args.get('pending', type=str)
    exclude_pending = request.args.get('exclude_pending', type=str)
    if pending is not None and pending.lower() in ('1', 'true', 'yes'):
        query = query.filter(Vehicle.qr_pending_approval == True)
    elif status:
        query = query.filter(Vehicle.status == status)
        query = query.filter(Vehicle.qr_pending_approval == False)
    elif exclude_pending is not None and exclude_pending.lower() in ('1', 'true', 'yes'):
        # Visite Technique's walk-in search: a vehicle still "En attente QR"
        # hasn't been approved/activated yet, so it shouldn't be offered as a
        # target to start an inspection on.
        query = query.filter(Vehicle.qr_pending_approval == False)
    if q:
        like = f"%{q}%"
        query = query.filter((Vehicle.license_plate.ilike(like)) | (Vehicle.owner_name.ilike(like)) | (Vehicle.vin.ilike(like)))
    # filter by creation date range
    if start:
        try:
            sd = datetime.fromisoformat(start)
            query = query.filter(Vehicle.created_at >= sd)
        except Exception:
            pass
    if end:
        try:
            ed = datetime.fromisoformat(end)
            query = query.filter(Vehicle.created_at <= ed)
        except Exception:
            pass
    # filter by expired vignette if requested
    if expired is not None:
        try:
            if expired.lower() in ('1','true','yes'):
                query = query.filter(Vehicle.vignette_expiry != None).filter(Vehicle.vignette_expiry <= now_comoros())
        except Exception:
            pass
    
    # filter by expired QR codes if requested
    if qr_expired is not None:
        try:
            if qr_expired.lower() in ('1','true','yes'):
                # include vehicles with qr_code_expiry set and before now
                query = query.filter(Vehicle.qr_code_expiry != None).filter(Vehicle.qr_code_expiry <= now_comoros())
        except Exception:
            pass
    
    # filter by expired insurance if requested
    if insurance_expired is not None:
        try:
            if insurance_expired.lower() in ('1','true','yes'):
                # include vehicles with insurance_expiry set and before now
                query = query.filter(Vehicle.insurance_expiry != None).filter(Vehicle.insurance_expiry <= now_comoros())
        except Exception:
            pass

    query = query.order_by(Vehicle.registration_date.desc())

    # Optional pagination: only kicks in when page/per_page are passed, so
    # every existing caller that just wants the full filtered list (fines,
    # exoneration, alerts, reports, mobile money, DGRTR...) keeps getting a
    # plain JSON array exactly as before. The two heavy list pages (Véhicules,
    # Gestion des Véhicules) pass these to avoid loading thousands of rows
    # (and their full to_dict()) on every request/poll.
    page = request.args.get('page', type=int)
    per_page = request.args.get('per_page', type=int)
    if page or per_page:
        page = max(page or 1, 1)
        per_page = min(max(per_page or 50, 1), 200)
        total = query.order_by(None).count()
        vehicles = query.limit(per_page).offset((page - 1) * per_page).all()
        resp = jsonify([v.to_dict() for v in vehicles])
        resp.headers['X-Total-Count'] = str(total)
        resp.headers['X-Page'] = str(page)
        resp.headers['X-Per-Page'] = str(per_page)
        resp.headers['X-Total-Pages'] = str(max(1, (total + per_page - 1) // per_page))
        return resp

    vehicles = query.all()
    return jsonify([v.to_dict() for v in vehicles])


@vehicle_bp.route('/counts', methods=['GET'])
@login_required
def vehicles_counts():
    """Status-tab counts (Tous/Actif/Inactif/Suspendu/En attente) for the main
    Véhicules page — computed with cheap COUNT queries instead of requiring
    the full vehicle list client-side now that /query is paginated."""
    from sqlalchemy import func
    q = request.args.get('q', type=str)
    vtype = request.args.get('type', type=str)
    country = request.args.get('country', type=str)

    query = Vehicle.query
    query = apply_island_filter(query, Vehicle.owner_island, force_country=country)
    from app.models import SmartTechAccount
    if isinstance(current_user, SmartTechAccount):
        query = query.filter(Vehicle.qr_pending_approval == False)
        query = query.filter(Vehicle.qr_code_expiry.isnot(None))
        if current_user.role == 'employe':
            emp_island = current_user.employee.island if current_user.employee else None
            if emp_island:
                query = query.filter(Vehicle.owner_island == emp_island)
    if vtype:
        query = query.filter(Vehicle.vehicle_type == vtype)
    if q:
        like = f"%{q}%"
        query = query.filter((Vehicle.license_plate.ilike(like)) | (Vehicle.owner_name.ilike(like)) | (Vehicle.vin.ilike(like)))

    rows = query.with_entities(
        Vehicle.status, Vehicle.qr_pending_approval, func.count(Vehicle.id)
    ).group_by(Vehicle.status, Vehicle.qr_pending_approval).all()

    counts = {'all': 0, 'active': 0, 'inactive': 0, 'suspended': 0, 'pending': 0}
    for status, pending, n in rows:
        counts['all'] += n
        if pending:
            counts['pending'] += n
        elif status in counts:
            counts[status] += n
    return jsonify(counts)


@vehicle_bp.route('/report-summary', methods=['GET'])
@login_required
def vehicles_report_summary():
    """Aggregate counts (total/active/suspended/expiring) for the Rapports
    page's summary cards, computed with COUNT queries against the same
    filters as /query so the cards stay accurate now that the results
    table itself is paginated."""
    q = request.args.get('q', type=str)
    vtype = request.args.get('type', type=str)
    status = request.args.get('status', type=str)
    start = request.args.get('start_date', type=str)
    end = request.args.get('end_date', type=str)
    country = request.args.get('country', type=str)
    expired = request.args.get('expired', type=str)
    qr_expired = request.args.get('qr_expired', type=str)
    insurance_expired = request.args.get('insurance_expired', type=str)

    query = Vehicle.query
    query = apply_island_filter(query, Vehicle.owner_island, force_country=country)
    if vtype:
        query = query.filter(Vehicle.vehicle_type == vtype)
    if status:
        query = query.filter(Vehicle.status == status)
        query = query.filter(Vehicle.qr_pending_approval == False)
    if q:
        like = f"%{q}%"
        query = query.filter((Vehicle.license_plate.ilike(like)) | (Vehicle.owner_name.ilike(like)) | (Vehicle.vin.ilike(like)))
    if start:
        try:
            query = query.filter(Vehicle.created_at >= datetime.fromisoformat(start))
        except Exception:
            pass
    if end:
        try:
            query = query.filter(Vehicle.created_at <= datetime.fromisoformat(end))
        except Exception:
            pass
    if expired and expired.lower() in ('1', 'true', 'yes'):
        query = query.filter(Vehicle.vignette_expiry != None).filter(Vehicle.vignette_expiry <= now_comoros())
    if qr_expired and qr_expired.lower() in ('1', 'true', 'yes'):
        query = query.filter(Vehicle.qr_code_expiry != None).filter(Vehicle.qr_code_expiry <= now_comoros())
    if insurance_expired and insurance_expired.lower() in ('1', 'true', 'yes'):
        query = query.filter(Vehicle.insurance_expiry != None).filter(Vehicle.insurance_expiry <= now_comoros())

    total = query.count()
    active = query.filter(Vehicle.status == 'active').count()
    suspended = query.filter(Vehicle.status == 'suspended').count()
    future = now_comoros() + timedelta(days=30)
    expiring = query.filter(
        Vehicle.registration_expiry.isnot(None),
        Vehicle.registration_expiry >= now_comoros(),
        Vehicle.registration_expiry <= future,
    ).count()

    return jsonify({'total': total, 'active': active, 'suspended': suspended, 'expiring': expiring})


@vehicle_bp.route('/export', methods=['GET'])
@login_required
def export_vehicles_csv():
    """Exporter les véhicules filtrés en CSV (utilise mêmes params que /query)."""
    # reuse query logic
    q = request.args.get('q', type=str)
    vtype = request.args.get('type', type=str)
    status = request.args.get('status', type=str)
    start = request.args.get('start_date', type=str)
    end = request.args.get('end_date', type=str)
    country = request.args.get('country', type=str)  # New country filter for admin

    expired = request.args.get('expired', type=str)
    qr_expired = request.args.get('qr_expired', type=str)
    insurance_expired = request.args.get('insurance_expired', type=str)
    
    query = Vehicle.query
    query = apply_island_filter(query, Vehicle.owner_island, force_country=country)
    if vtype:
        query = query.filter(Vehicle.vehicle_type == vtype)
    if status:
        query = query.filter(Vehicle.status == status)
    if q:
        like = f"%{q}%"
        query = query.filter((Vehicle.license_plate.ilike(like)) | (Vehicle.owner_name.ilike(like)) | (Vehicle.vin.ilike(like)))
    if start:
        try:
            sd = datetime.fromisoformat(start)
            query = query.filter(Vehicle.created_at >= sd)
        except Exception:
            pass
    if end:
        try:
            ed = datetime.fromisoformat(end)
            query = query.filter(Vehicle.created_at <= ed)
        except Exception:
            pass
    # handle expired filter for CSV export
    if expired is not None:
        try:
            if expired.lower() in ('1','true','yes'):
                query = query.filter(Vehicle.registration_expiry != None).filter(Vehicle.registration_expiry <= now_comoros())
        except Exception:
            pass
    
    # handle expired QR code filter
    if qr_expired is not None:
        try:
            if qr_expired.lower() in ('1','true','yes'):
                query = query.filter(Vehicle.qr_code_expiry != None).filter(Vehicle.qr_code_expiry <= now_comoros())
        except Exception:
            pass
    
    # handle expired insurance filter
    if insurance_expired is not None:
        try:
            if insurance_expired.lower() in ('1','true','yes'):
                query = query.filter(Vehicle.insurance_expiry != None).filter(Vehicle.insurance_expiry <= now_comoros())
        except Exception:
            pass

    vehicles = query.order_by(Vehicle.created_at.desc()).all()

    export = request.args.get('export', type=str)

    # If PDF requested and reportlab is available, produce a nicer PDF
    if export and export.lower() == 'pdf' and REPORTLAB_AVAILABLE:
        # compact vehicle export: only essential columns to keep PDF minimal
        headers = ['Immatriculation', 'Propriétaire', 'Type', 'Expiration Vignette']
        rows = []
        for v in vehicles:
            expiry_date = ''
            if v.registration_expiry:
                expiry_date = v.registration_expiry.strftime('%d/%m/%Y %H:%M')
            rows.append([
                v.license_plate or '',
                v.owner_name or '',
                v.vehicle_type or '',
                expiry_date
            ])
        buf = io.BytesIO()
        title_text = 'Export Véhicules'
        pdf_buf = _build_pdf_table(buf, title_text, headers, rows, landscape_mode=False)
        if pdf_buf:
            filename = f"vehicles_export_{now_comoros().strftime('%Y%m%d_%H%M%S')}.pdf"
            return send_file(pdf_buf, mimetype='application/pdf', download_name=filename, as_attachment=True)

    # build CSV
    si = io.StringIO()
    writer = csv.writer(si)
    # header
    writer.writerow(['id','license_plate','owner_name','vehicle_type','fuel_type','status','make','model','year','vin','color','owner_phone','owner_address','Expiration Vignette','created_at'])
    for v in vehicles:
        writer.writerow([
            v.id,
            v.license_plate,
            v.owner_name,
            v.vehicle_type,
            v.fuel_type or '',
            v.status,
            v.make or '',
            v.model or '',
            v.year or '',
            v.vin or '',
            v.color or '',
            v.owner_phone or '',
            v.owner_address or '',
            v.registration_expiry.isoformat() if v.registration_expiry else '',
            v.created_at.isoformat() if v.created_at else ''
        ])

    mem = io.BytesIO()
    mem.write(si.getvalue().encode('utf-8'))
    mem.seek(0)
    filename = f"vehicles_export_{now_comoros().strftime('%Y%m%d_%H%M%S')}.csv"
    return send_file(mem, mimetype='text/csv', download_name=filename, as_attachment=True)
@vehicle_bp.route('', methods=['POST'])
@login_required
def create_vehicle():
    """Créer un nouveau véhicule à partir des données JSON ou formulaire"""
    data = request.get_json() or request.form
    license_plate = data.get('license_plate')
    owner_name = data.get('owner_name')
    vehicle_type = data.get('vehicle_type')
    usage_type = data.get('usage_type', 'Personnelle')

    # extra fields
    make = data.get('make')
    model = data.get('model')
    year = data.get('year')
    vin = data.get('vin')
    fuel_type = data.get('fuel_type')
    owner_address = data.get('owner_address')
    registration_expiry = data.get('registration_expiry')
    vignette_expiry = data.get('vignette_expiry')
    insurance_company = data.get('insurance_company')
    insurance_expiry = data.get('insurance_expiry')
    fiscal_class = data.get('fiscal_class')
    cv_class = data.get('cv_class')
    raw_nombre_chevaux = data.get('nombre_chevaux')
    try:
        nombre_chevaux = int(raw_nombre_chevaux) if raw_nombre_chevaux not in (None, '') else None
    except (ValueError, TypeError):
        nombre_chevaux = None

    owner_phone = (data.get('owner_phone') or '').strip()

    if not license_plate or not owner_name or not owner_phone or not vehicle_type:
        return jsonify({'error': 'license_plate, owner_name, owner_phone et vehicle_type requis'}), 400

    # Vérifier unicité immatriculation
    if Vehicle.query.filter_by(license_plate=license_plate).first():
        return jsonify({'error': 'Véhicule avec cette immatriculation existe déjà'}), 400

    vehicle = Vehicle(
        license_plate=license_plate,
        owner_name=owner_name,
        owner_phone=data.get('owner_phone'),
        owner_island=data.get('owner_island'),
        vehicle_type=vehicle_type,
        fuel_type=fuel_type,
        usage_type=usage_type,
        color=data.get('color'),
        status=data.get('status') or 'active',
        make=make,
        model=model,
        year=year,
        vin=vin,
        owner_address=owner_address,
        insurance_company=insurance_company,
        fiscal_class=fiscal_class,
        cv_class=cv_class,
        nombre_chevaux=nombre_chevaux
    )
    # Use vignette_expiry as the source of truth for vignette management.
    # Keep compatibility with older clients that may still send registration_expiry.
    if not vignette_expiry and registration_expiry:
        vignette_expiry = registration_expiry
    # parse registration_expiry if provided
    if registration_expiry:
        try:
            from datetime import datetime
            vehicle.registration_expiry = datetime.fromisoformat(registration_expiry)
        except Exception:
            pass
    if vignette_expiry:
        # Force vignette expiry to March 31st (Comores regulation)
        vehicle.vignette_expiry = get_vignette_expiry_date(now_comoros())
    # parse insurance_expiry if provided
    if insurance_expiry:
        try:
            from datetime import datetime
            vehicle.insurance_expiry = datetime.fromisoformat(insurance_expiry)
        except Exception:
            pass
    if current_user and getattr(current_user, 'is_authenticated', False):
        vehicle.created_by = getattr(current_user, 'username', None)
    pending = data.get('pending_approval')
    vehicle.qr_pending_approval = (str(pending).lower() in ('true', '1', 'yes')) if pending is not None else False
    db.session.add(vehicle)
    db.session.flush()  # Flush to get the vehicle ID before committing
    
    # Auto-assign to insurance account if insurance_company is provided
    if insurance_company and insurance_company.strip() and insurance_company != 'Autre':
        try:
            # Find the insurance by company name
            insurance = Insurance.query.filter_by(company_name=insurance_company).first()
            if insurance and insurance.accounts:
                # Use the first account for this insurance
                account = insurance.accounts[0]
                assignment = VehicleInsuranceAssignment(
                    vehicle_id=vehicle.id,
                    insurance_account_id=account.id,
                    assigned_by='system',
                    notes='Auto-assigned on vehicle creation'
                )
                db.session.add(assignment)
        except Exception as e:
            # Log but don't fail vehicle creation if assignment fails
            print(f"Warning: Could not auto-assign vehicle to insurance account: {e}")
    
    db.session.commit()

    # Create a provisional CarteGrise record only for vehicles added as "Nouveau
    # véhicule" (qr_pending_approval, pending SmartDev validation). A vehicle
    # added as "Véhicule existant" already has its own carte grise and must not
    # show up in the Cartes Grises Provisoires workflow.
    if vehicle.qr_pending_approval:
        try:
            from app.models import CarteGrise as _CG
            from datetime import datetime as _cg_dt
            _s = lambda k: (data.get(k) or '').strip()
            cg = _CG.query.filter_by(vehicle_id=vehicle.id).first()
            if cg is None:
                cg = _CG(vehicle_id=vehicle.id, status='brouillon',
                         created_by=getattr(current_user, 'username', ''))
                db.session.add(cg)
            cg.carrosserie             = _s('carrosserie') or None
            cg.places_assises          = _s('places_assises') or None
            cg.poids_total_autorise    = _s('poids_total_autorise') or None
            cg.poids_a_vide            = _s('poids_a_vide') or None
            cg.charge_utile_ptc        = _s('charge_utile_ptc') or None
            cg.profession_proprietaire = _s('profession_proprietaire') or None
            cg.observation             = _s('observation') or None
            raw_de = _s('date_emission')
            if raw_de:
                try:
                    cg.date_emission = _cg_dt.strptime(raw_de, '%Y-%m-%d').date()
                except Exception:
                    pass
            db.session.commit()
        except Exception as e:
            print(f'Warning: CarteGrise creation failed for vehicle {vehicle.id}: {e}')

        # A brand-new vehicle ("Nouveau véhicule") doesn't need a real physical
        # technical inspection yet — give it one already validated, using
        # whatever's configured in Paramètres — Prix Visite Technique, so it
        # shows up ready to print in SmartTech. A "Véhicule existant" (this
        # branch is qr_pending_approval-only, so that case never reaches here)
        # must go through the real inspection instead.
        try:
            db.session.add(_build_preapproved_technical_inspection(vehicle, getattr(current_user, 'username', '')))
            db.session.commit()
        except Exception as e:
            print(f'Warning: pre-approved technical inspection creation failed for vehicle {vehicle.id}: {e}')

    if vehicle.owner_phone:
        _sync_vehicle_owner_link(vehicle)

    # Log action in user history
    try:
        from app.models import UserHistory
        user_history = UserHistory(
            user_id=current_user.id,
            action='Véhicule créé',
            details=f'Véhicule {vehicle.license_plate} - {owner_name} ({vehicle_type})'
        )
        db.session.add(user_history)
        db.session.commit()
    except Exception as e:
        print(f'Error logging vehicle creation: {e}')

    return jsonify({'message': 'Vehicle created successfully', 'vehicle': vehicle.to_dict()}), 201


def _build_preapproved_technical_inspection(vehicle, actor):
    """A brand-new vehicle ("Nouveau véhicule") has no real inspection report
    behind it, but the business call is that a new vehicle doesn't need one
    yet — so build a TechnicalInspection straight in the same end state a
    normal one reaches after judiciaire report + DR approval + SmartTech
    print-validation, using the duration configured in Paramètres — Prix
    Visite Technique. No fee applies here (nobody actually pays for it), so
    price_kmf stays 0 and paid_by/paid_at stay empty — payment_status is only
    'paid' as the technical flag the print route gates on, not a real
    transaction. Only the print step is left for SmartTech to do. Never used
    for a 'véhicule existant' (bulk import or manual) — those must go through
    a real inspection."""
    from app.models import TechnicalInspection, TECHNICAL_INSPECTION_ITEMS
    from app.mobile_pay import _resolve_technical_inspection_rate
    from dateutil.relativedelta import relativedelta

    now = now_comoros()
    rate = _resolve_technical_inspection_rate(vehicle)
    duration_months = rate.duration_months if rate else 12
    checklist = {k: 'conforme' for k, _ in TECHNICAL_INSPECTION_ITEMS}

    return TechnicalInspection(
        vehicle_id=vehicle.id,
        checklist=json.dumps(checklist),
        observations="Visite technique considérée validée d'office — véhicule neuf, non requise à l'immatriculation. Aucun paiement associé.",
        inspected_by=actor,
        inspected_at=now,
        status='approved',
        auto_approved=True,
        reviewed_by=actor,
        reviewed_at=now,
        issued_at=now,
        expiry_date=now.date() + relativedelta(months=duration_months),
        duration_months=duration_months,
        payment_status='paid',
        price_kmf=0,
        smarttech_print_validated=True,
        smarttech_validated_at=now,
        smarttech_validated_by=actor,
    )


@vehicle_bp.route('/import', methods=['POST'])
@login_required
def import_vehicles_csv():
    """Import en masse de véhicules "existants" (Paramètres > Importer véhicules).

    Chaque ligne devient un véhicule existant : pas de mise en attente
    SmartDev/QR (qr_pending_approval=False), comme lors d'un ajout manuel
    avec le toggle "Véhicule existant". Si le CSV fournit des colonnes
    Carte Grise (places_assises, poids_total_autorise, poids_a_vide,
    charge_utile_ptc, profession_proprietaire), un enregistrement CarteGrise
    lié est aussi créé (statut 'brouillon', comme le fait
    /vehicles/<id>/save-cg pour un ajout manuel).
    """
    from app.models import CarteGrise

    if current_user.role != 'administrateur':
        return jsonify({'error': 'Accès réservé aux administrateurs'}), 403

    file = request.files.get('file')
    if not file or not file.filename:
        return jsonify({'error': 'Aucun fichier fourni'}), 400

    try:
        raw = file.stream.read().decode('utf-8-sig')
    except UnicodeDecodeError:
        return jsonify({'error': 'Encodage du fichier invalide (utilisez UTF-8)'}), 400

    reader = csv.DictReader(io.StringIO(raw))
    if not reader.fieldnames:
        return jsonify({'error': 'Fichier CSV vide ou invalide'}), 400

    field_map = {(name or '').strip().lower(): name for name in reader.fieldnames}

    def get(row, name, maxlen=None):
        col = field_map.get(name)
        val = (row.get(col) or '').strip() if col else ''
        # Defensive truncation to the Vehicle/CarteGrise column limit — a
        # corrupted or overly long value here must never crash the whole
        # import (it did in production: a legacy owner_name padded to 255
        # chars overflowed the 100-char column and aborted the transaction).
        return val[:maxlen] if maxlen else val

    existing_plates = {(p[0] or '').upper() for p in db.session.query(Vehicle.license_plate).all()}
    seen_in_file = set()

    imported = 0
    total_rows = 0
    skipped_duplicates = []
    skipped_invalid = []

    for i, row in enumerate(reader, start=2):  # line 1 is the header
        total_rows += 1
        plate = get(row, 'license_plate', 20).upper()
        owner_name = get(row, 'owner_name', 100)
        if not plate or not owner_name:
            skipped_invalid.append({'ligne': i, 'raison': 'immatriculation ou propriétaire manquant'})
            continue
        if plate in existing_plates or plate in seen_in_file:
            skipped_duplicates.append(plate)
            continue
        seen_in_file.add(plate)

        registration_date = None
        raw_date = get(row, 'registration_date')
        if raw_date:
            for fmt in ('%Y-%m-%d', '%d/%m/%Y'):
                try:
                    registration_date = datetime.strptime(raw_date, fmt)
                    break
                except ValueError:
                    continue

        nombre_chevaux = None
        raw_chevaux = get(row, 'nombre_chevaux')
        if raw_chevaux:
            try:
                nombre_chevaux = int(float(raw_chevaux))
            except ValueError:
                nombre_chevaux = None

        # cv_class is normally auto-derived from nombre_chevaux client-side
        # (cvClassFromChevaux() in vehicles.js) — mirror that here so an
        # imported vehicle isn't left with a horsepower value that doesn't
        # match its CV class.
        cv_class = get(row, 'cv_class')
        if not cv_class and nombre_chevaux is not None:
            if nombre_chevaux <= 5:
                cv_class = '0-5 CV'
            elif nombre_chevaux <= 9:
                cv_class = '6-9 CV'
            elif nombre_chevaux <= 12:
                cv_class = '10-12 CV'
            else:
                cv_class = '12 CV et +'

        vehicle = Vehicle(
            license_plate=plate,
            owner_name=owner_name,
            owner_phone=get(row, 'owner_phone', 15),
            owner_island=get(row, 'owner_island', 50),
            owner_address=get(row, 'owner_address', 255),
            vehicle_type=(get(row, 'vehicle_type', 50) or 'Autre'),
            fuel_type=get(row, 'fuel_type', 50),
            make=get(row, 'make', 50),
            model=get(row, 'model', 50),
            year=get(row, 'year', 10),
            vin=get(row, 'vin', 50),
            color=get(row, 'color', 50),
            status=(get(row, 'status', 20) or 'active'),
            notes=get(row, 'notes'),
            created_by=current_user.username,
            nombre_chevaux=nombre_chevaux,
            fiscal_class=get(row, 'fiscal_class', 10) or None,
            cv_class=cv_class or None,
        )
        vehicle.qr_pending_approval = False
        if registration_date:
            vehicle.registration_date = registration_date
        # Deliberately do NOT activate the QR code here: an imported vehicle
        # hasn't actually paid yet, so its QR code isn't printed yet either.
        # It stays qr_code_expiry=None (shows "Activer QR" in Gestion des
        # Véhicules, and in the "En attente d'impression QR Code" panel)
        # until a SmartTech agent prints/activates it for real — that's the
        # moment the activation fee is charged and recorded (QRCodePayment),
        # which is what feeds "Rapport Journalier QR" and "Rapport".

        db.session.add(vehicle)
        db.session.flush()  # need vehicle.id for the CarteGrise link below
        imported += 1

        places_assises = get(row, 'places_assises', 20)
        poids_total_autorise = get(row, 'poids_total_autorise', 50)
        poids_a_vide = get(row, 'poids_a_vide', 50)
        charge_utile_ptc = get(row, 'charge_utile_ptc', 50)
        profession_proprietaire = get(row, 'profession_proprietaire', 150)
        if places_assises or poids_total_autorise or poids_a_vide or charge_utile_ptc or profession_proprietaire:
            db.session.add(CarteGrise(
                vehicle_id=vehicle.id,
                status='brouillon',
                created_by=current_user.username,
                places_assises=places_assises or None,
                poids_total_autorise=poids_total_autorise or None,
                poids_a_vide=poids_a_vide or None,
                charge_utile_ptc=charge_utile_ptc or None,
                profession_proprietaire=profession_proprietaire or None,
            ))

        if vehicle.owner_phone:
            try:
                _sync_vehicle_owner_link(vehicle)
            except Exception:
                pass

        if imported % 500 == 0:
            db.session.commit()

    db.session.commit()

    try:
        from app.models import UserHistory
        db.session.add(UserHistory(
            user_id=current_user.id,
            action='Import de véhicules (CSV)',
            details=f'{imported} véhicule(s) importé(s) sur {total_rows} ligne(s)'
        ))
        db.session.commit()
    except Exception as e:
        print(f'Error logging vehicle import: {e}')

    return jsonify({
        'total_rows': total_rows,
        'imported': imported,
        'skipped_duplicates': len(skipped_duplicates),
        'duplicate_samples': skipped_duplicates[:20],
        'skipped_invalid': len(skipped_invalid),
        'invalid_samples': skipped_invalid[:20],
    }), 200


PLATE_ISLAND_CODES = {'71': 'Anjouan', '72': 'Moheli', '73': 'Grande Comore'}


@vehicle_bp.route('/fix-missing-islands', methods=['POST'])
@login_required
def fix_missing_vehicle_islands():
    """Maintenance ponctuelle : une partie des véhicules importés depuis le
    registre AUTOTP (Anjouan) s'est retrouvée sans owner_island (le champ
    source était trop incohérent pour en déduire l'île de façon fiable), et
    certaines plaques ont un espace interne (ex: "044 V 71") qu'on retire. Le
    dernier nombre de la plaque donne l'île (71 Anjouan / 72 Moheli / 73 Grande
    Comore), d'où les deux corrections faites ensemble ici."""
    if current_user.role != 'administrateur':
        return jsonify({'error': 'Accès réservé aux administrateurs'}), 403

    all_vehicles = Vehicle.query.all()
    existing_plates = {v.license_plate for v in all_vehicles if v.license_plate}

    islands_fixed = 0
    plates_fixed = 0
    plate_conflicts = []
    for v in all_vehicles:
        plate = (v.license_plate or '').strip()
        # Last two characters once spaces are stripped, so this detects the
        # island code the same way whether the plate still has its internal
        # space ("044 V 71") or not ("044V71").
        island_code = plate.replace(' ', '').upper()[-2:]

        if not (v.owner_island or '').strip() and island_code in PLATE_ISLAND_CODES:
            v.owner_island = PLATE_ISLAND_CODES[island_code]
            islands_fixed += 1

        stripped = plate.replace(' ', '')
        if stripped != plate:
            if stripped in existing_plates:
                plate_conflicts.append(plate)
            else:
                existing_plates.discard(plate)
                existing_plates.add(stripped)
                v.license_plate = stripped
                plates_fixed += 1

    db.session.commit()
    return jsonify({
        'checked': len(all_vehicles),
        'islands_fixed': islands_fixed,
        'plates_fixed': plates_fixed,
        'plate_conflicts': plate_conflicts[:20],
        'plate_conflicts_count': len(plate_conflicts),
    })


@vehicle_bp.route('/lookup-vin', methods=['GET'])
@login_required
def lookup_vehicle_by_vin():
    from app.models import Fine
    vin = request.args.get('vin', '').strip()
    if not vin:
        return jsonify({'vehicle': None})
    vehicle = Vehicle.query.filter(Vehicle.vin.ilike(vin)).first()
    if not vehicle:
        return jsonify({'vehicle': None})
    unpaid = Fine.query.filter_by(vehicle_id=vehicle.id, paid=False).order_by(Fine.issued_at.desc()).all()
    return jsonify({'vehicle': {
        'id': vehicle.id,
        'license_plate': vehicle.license_plate,
        'owner_name': vehicle.owner_name,
        'fines': [f.to_dict() for f in unpaid],
    }})


@vehicle_bp.route('/<int:vehicle_id>', methods=['GET'])
@login_required
def get_vehicle(vehicle_id):
    from app.models import Fine
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    check_island_access(vehicle.owner_island)
    fines = Fine.query.filter_by(vehicle_id=vehicle.id).order_by(Fine.issued_at.desc()).all()
    return jsonify({**vehicle.to_dict(), 'fines': [f.to_dict() for f in fines]})


@vehicle_bp.route('/<int:vehicle_id>/history', methods=['GET'])
@login_required
def get_vehicle_history(vehicle_id):
    from app.models import VehicleHistory
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    check_island_access(vehicle.owner_island)
    from app.models import VehicleHistory, Fine
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    hist = VehicleHistory.query.filter_by(vehicle_id=vehicle.id).order_by(VehicleHistory.created_at.desc()).all()
    fines = Fine.query.filter_by(vehicle_id=vehicle.id).order_by(Fine.issued_at.desc()).all()
    items = []
    for h in hist:
        items.append({'type':'history','created_at':h.created_at.isoformat(),'action':h.action,'officer':h.officer,'notes':h.notes})
    for f in fines:
        items.append({'type':'fine','created_at':f.issued_at.isoformat(),'amount':float(f.amount),'reason':f.reason,'officer':f.officer,'paid':f.paid,'notes':f.notes})
    items.sort(key=lambda x: x['created_at'], reverse=True)
    return jsonify(items)


@vehicle_bp.route('/<int:vehicle_id>/fines', methods=['POST'])
@login_required
def create_fine(vehicle_id):
    from app.models import Fine, VehicleHistory, ExoneratedVehicle
    from app.sms_service import sms_service
    from app.push_notifications import send_fine_push_notification, send_async, ref
    
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    check_island_access(vehicle.owner_island)
    data = request.get_json() or request.form
    # Use the authenticated user's username as the officer to prevent spoofing
    try:
        from flask_login import current_user
        officer = current_user.username if (current_user and getattr(current_user, 'is_authenticated', False)) else (data.get('officer') or '')
    except Exception:
        officer = data.get('officer')
    notes = data.get('notes')
    fine_type_id = data.get('fine_type_id')
    reason = data.get('reason')
    if not reason or not fine_type_id:
        return jsonify({'error':'reason et fine_type_id requis'}), 400
    from app.models import FineType
    try:
        fine_type_id = int(fine_type_id)
    except (ValueError, TypeError):
        return jsonify({'error': 'fine_type_id invalide'}), 400
    fine_type = FineType.query.get(fine_type_id)
    if not fine_type or not fine_type.category:
        return jsonify({'error': 'fine_type_id invalide'}), 400
    amount = float(fine_type.category.min_price)

    # Check if vehicle is exonerated
    exonerated = ExoneratedVehicle.query.filter_by(vehicle_id=vehicle.id).first()
    is_exonerated = exonerated is not None

    fine = Fine(vehicle_id=vehicle.id, amount=amount, base_amount=amount, fine_type_id=fine_type_id, reason=reason, officer=officer, notes=notes)
    
    # If vehicle is exonerated, mark it for automatic deletion after 60 minutes
    # (will be deleted automatically by background task - no trace left)
    if is_exonerated:
        # Add a note indicating this fine will be auto-deleted after 60 minutes
        if notes:
            fine.notes = f"{notes}\n[EXONÉRÉ - Suppression automatique après 60 min]"
        else:
            fine.notes = "[EXONÉRÉ - Suppression automatique après 60 min]"
    
    db.session.add(fine)
    
    # also add a history entry
    action_text = f"Amande émise: {reason} ({amount})"
    hist = VehicleHistory(vehicle_id=vehicle.id, action=action_text, officer=officer, notes=notes)
    db.session.add(hist)
    db.session.commit()
    
    # Log action in user history
    try:
        from app.models import UserHistory
        user_history = UserHistory(
            user_id=current_user.id,
            action='Amende émise',
            details=f'Amende #{fine.id} pour {vehicle.license_plate}: {reason} ({amount} KMF)'
        )
        db.session.add(user_history)
        db.session.commit()
    except Exception as e:
        print(f'Error logging fine creation: {e}')
    
    # Send SMS notification to vehicle owner
    try:
        sms_result = sms_service.send_fine_notification(vehicle, fine)
        print(f"✉️  SMS Notification Result: {sms_result}")
    except Exception as e:
        print(f"❌ SMS Notification Error: {str(e)}")
        sms_result = {'success': False, 'message': str(e)}

    # Send push notification to the current citizen device, if registered.
    # Backgrounded — nothing in the web or mobile UI reads push_sent/push_message,
    # so there's no reason to make the officer's request wait on Expo's response.
    try:
        send_async(send_fine_push_notification, ref(vehicle), ref(fine))
    except Exception as e:
        print(f"❌ Push Notification Error: {str(e)}")

    return jsonify({
        'fine': fine.to_dict(),
        'history': hist.to_dict(),
        'is_exonerated': is_exonerated,
        'sms_sent': sms_result.get('success', False),
        'sms_message': sms_result.get('message', ''),
        'push_sent': True,
        'push_message': 'queued'
    }), 201

@vehicle_bp.route('/<int:vehicle_id>/fines', methods=['GET'])
@login_required
def list_fines(vehicle_id):
    from app.models import Fine
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    check_island_access(vehicle.owner_island)
    fines = Fine.query.filter_by(vehicle_id=vehicle.id).order_by(Fine.issued_at.desc()).all()
    result = []
    for f in fines:
        d = f.to_dict()
        try:
            d['license_plate'] = f.vehicle.license_plate
            d['owner_name'] = f.vehicle.owner_name
            d['vehicle_id'] = f.vehicle_id
            d['track_token'] = f.vehicle.track_token
        except Exception:
            d['license_plate'] = None
            d['owner_name'] = None
            d['vehicle_id'] = None
            d['track_token'] = None
        result.append(d)
    return jsonify(result)


@vehicle_bp.route('/fines/all', methods=['GET'])
@login_required
def list_all_fines():
    from app.models import Fine, Vehicle
    allowed_roles = ('administrateur', 'judiciaire', 'policier', 'mobile_money_agent')
    role = getattr(current_user, 'role', None)
    if role not in allowed_roles and not getattr(current_user, 'is_admin', False):
        abort(403)
    if role == 'mobile_money_agent' and not current_user.has_mm_section('amendes'):
        abort(403)

    # optional filters
    q = request.args.get('q', type=str)
    paid = request.args.get('paid', type=str)
    export = request.args.get('export', type=str)
    start_date = request.args.get('start_date', type=str)
    end_date = request.args.get('end_date', type=str)
    country = request.args.get('country', type=str)  # New country filter for admin
    
    # Debug logging
    print(f"[FINES EXPORT] Received params - start_date: {start_date}, end_date: {end_date}, paid: {paid}, export: {export}")

    query = Fine.query.join(Vehicle)
    query = apply_island_filter(query, Vehicle.owner_island, force_country=country)
    query = mm_agent_island_filter(query, Vehicle.owner_island)
    if q:
        like = f"%{q}%"
        query = query.filter((Vehicle.license_plate.ilike(like)) | (Vehicle.owner_name.ilike(like)))
    if paid is not None:
        if paid.lower() in ('1','true','yes'):
            query = query.filter(Fine.paid.is_(True))
        elif paid.lower() in ('0','false','no'):
            query = query.filter(Fine.paid.is_(False))
    
    # Filter by date range if provided
    if start_date and end_date:
        try:
            start_dt = datetime.strptime(start_date, '%Y-%m-%d')
            # End date at 23:59:59
            end_dt = datetime.strptime(end_date, '%Y-%m-%d')
            end_dt = end_dt.replace(hour=23, minute=59, second=59)
            print(f"[FINES EXPORT] Applying date filter: {start_dt} to {end_dt}")
            # Filter by date range
            query = query.filter(
                Fine.paid_at.isnot(None),
                Fine.paid_at >= start_dt,
                Fine.paid_at <= end_dt
            )
        except ValueError as e:
            print(f"[FINES EXPORT] Error parsing dates: {e}")

    fines = query.order_by(Fine.issued_at.desc()).all()
    print(f"[FINES EXPORT] Found {len(fines)} fines after filtering")
    result = []
    for f in fines:
        d = f.to_dict()
        try:
            d['license_plate'] = f.vehicle.license_plate
            d['track_token'] = f.vehicle.track_token
            d['status'] = f.vehicle.status
            # Add QR code expiry information
            d['qr_code_expiry'] = f.vehicle.qr_code_expiry.isoformat() if f.vehicle.qr_code_expiry else None
            d['is_qr_expired'] = f.vehicle.is_qr_code_expired()
        except Exception as e:
            print(f"[FINES] Error loading vehicle for fine {f.id}: {e}")
            d['license_plate'] = None
            d['track_token'] = None
            d['status'] = None
            d['qr_code_expiry'] = None
            d['is_qr_expired'] = False
        result.append(d)
    # support CSV export for paid fines archive
    if export and export.lower() == 'pdf' and REPORTLAB_AVAILABLE:
        # build a nicer PDF for fines
        headers = ['Immatriculation', 'Motif', 'Montant (KMF)', 'Émis le', 'Payée le', 'Agent']
        rows = []
        total_amount = 0.0
        
        for d in result:
            issued_date = ''
            if d.get('issued_at'):
                try:
                    # Parse ISO date and format to French
                    dt = datetime.fromisoformat(d['issued_at'].replace('Z', '+00:00'))
                    issued_date = dt.strftime('%d/%m/%Y')
                except:
                    issued_date = d.get('issued_at') or ''
            
            paid_date = ''
            if d.get('paid_at'):
                try:
                    dt = datetime.fromisoformat(d['paid_at'].replace('Z', '+00:00'))
                    paid_date = dt.strftime('%d/%m/%Y')
                except:
                    paid_date = d.get('paid_at') or ''
            
            amount = d.get('amount') or 0
            total_amount += float(amount)
            
            rows.append([
                d.get('license_plate') or '',
                d.get('reason') or '',
                f"{int(amount):,}".replace(',', ' '),
                issued_date,
                paid_date,
                d.get('officer') or ''
            ])

        if start_date and end_date:
            buffer = io.BytesIO()
            try:
                start_formatted = datetime.strptime(start_date, '%Y-%m-%d').strftime('%d/%m/%Y')
                end_formatted = datetime.strptime(end_date, '%Y-%m-%d').strftime('%d/%m/%Y')
                title_text = f'Rapport des Amendes Payées<br/><font size="12">Période: {start_formatted} - {end_formatted}</font>'
            except:
                title_text = 'Rapport des Amendes Payées'
        else:
            title_text = 'Rapport Complet des Amendes Payées<br/><font size="12">Toutes les archives</font>'
        
        pdf_buf = _build_pdf_table(buffer, title_text, headers, rows, landscape_mode=True)
        if pdf_buf:
            filename = f"fines_report_{now_comoros().strftime('%Y%m%d_%H%M%S')}.pdf"
            return send_file(pdf_buf, mimetype='application/pdf', download_name=filename, as_attachment=True)

    if export and export.lower() == 'csv':
        # build CSV in memory
        si = io.StringIO()
        writer = csv.writer(si)
        writer.writerow(['id','license_plate','amount','reason','issued_at','paid_at','receipt_number','officer','notes'])
        for d in result:
            writer.writerow([
                d.get('id'),
                d.get('license_plate'),
                d.get('amount'),
                d.get('reason'),
                d.get('issued_at'),
                d.get('paid_at') or '',
                d.get('receipt_number') or '',
                d.get('officer') or '',
                d.get('notes') or ''
            ])
        mem = io.BytesIO()
        mem.write(si.getvalue().encode('utf-8'))
        mem.seek(0)
        filename = f"fines_archive_{now_comoros().strftime('%Y%m%d_%H%M%S')}.csv"
        return send_file(mem, mimetype='text/csv', download_name=filename, as_attachment=True)

    return jsonify(result)


@vehicle_bp.route('/fines/articles', methods=['GET', 'POST'])
@login_required
def manage_fine_articles():
    """GET: list fine articles. POST: create a new fine article."""
    from app.models import FineArticle
    if request.method == 'GET':
        articles = FineArticle.query.order_by(FineArticle.code).all()
        return jsonify([a.to_dict() for a in articles])
    data = request.get_json() or request.form
    code = (data.get('code') or '').strip()
    description = (data.get('description') or '').strip()
    if not code:
        return jsonify({'error': 'code requis'}), 400
    article = FineArticle(code=code, description=description or None)
    db.session.add(article)
    db.session.commit()
    return jsonify(article.to_dict()), 201


@vehicle_bp.route('/fines/articles/<int:article_id>', methods=['PUT', 'DELETE'])
@login_required
def fine_article_detail(article_id):
    from app.models import FineArticle
    article = FineArticle.query.get_or_404(article_id)
    if request.method == 'DELETE':
        db.session.delete(article)
        db.session.commit()
        return jsonify({'message': 'Supprimé'})
    data = request.get_json() or request.form
    if 'code' in data:
        article.code = (data['code'] or '').strip()
    if 'description' in data:
        article.description = (data['description'] or '').strip() or None
    db.session.commit()
    return jsonify(article.to_dict())


@vehicle_bp.route('/fines/types', methods=['GET', 'POST'])
@login_required
def manage_fine_types():
    """GET: list fine types. POST: create a new fine type."""
    from app.models import FineType
    if request.method == 'GET':
        types = FineType.query.order_by(FineType.label).all()
        return jsonify([t.to_dict() for t in types])
    # POST: create
    data = request.get_json() or request.form
    label = data.get('label')
    category_id = data.get('category_id')
    code = data.get('code')
    icon = (data.get('icon') or '').strip() or None
    article_id = data.get('article_id') or None
    visible_mobile = data.get('visible_mobile', True)
    if isinstance(visible_mobile, str):
        visible_mobile = visible_mobile.lower() not in ('false', '0', '')
    if not label or not category_id:
        return jsonify({'error': 'label et category_id requis'}), 400
    try:
        category_id = int(category_id)
    except (ValueError, TypeError):
        return jsonify({'error': 'Catégorie invalide'}), 400
    ft = FineType(label=label, category_id=category_id, code=code, icon=icon,
                  article_id=int(article_id) if article_id else None,
                  visible_mobile=bool(visible_mobile))
    db.session.add(ft)
    db.session.commit()
    return jsonify(ft.to_dict()), 201


@vehicle_bp.route('/fines/types/<int:type_id>', methods=['PUT', 'DELETE'])
@login_required
def fine_type_detail(type_id):
    from app.models import FineType
    ft = FineType.query.get_or_404(type_id)
    if request.method == 'DELETE':
        db.session.delete(ft)
        db.session.commit()
        return jsonify({'message': 'Supprimé'})
    # PUT update
    data = request.get_json() or request.form
    if 'label' in data:
        ft.label = data.get('label')
    if 'category_id' in data:
        try:
            ft.category_id = int(data['category_id']) if data['category_id'] else None
        except (ValueError, TypeError):
            return jsonify({'error': 'Catégorie invalide'}), 400
    if 'code' in data:
        ft.code = data.get('code')
    if 'icon' in data:
        ft.icon = (data.get('icon') or '').strip() or None
    if 'article_id' in data:
        ft.article_id = int(data['article_id']) if data['article_id'] else None
    if 'visible_mobile' in data:
        v = data['visible_mobile']
        ft.visible_mobile = (v.lower() not in ('false', '0', '')) if isinstance(v, str) else bool(v)
    db.session.commit()
    return jsonify(ft.to_dict())


# Mark a fine as paid and create a receipt + history entry
def _apply_fine_payment(fine, paid_by, payment_method=''):
    fine.paid = True
    fine.paid_at = now_comoros()
    fine.paid_by = paid_by
    fine.receipt_number = f"REC-{fine.id}-{int(fine.paid_at.timestamp())}"
    db.session.add(fine)

    hist = VehicleHistory(
        vehicle_id=fine.vehicle_id,
        action=f"Amande payée ({fine.receipt_number}) - {format_kmf_amount(fine.amount)} KMF",
        officer=paid_by,
        notes=(payment_method or '')
    )
    db.session.add(hist)
    return hist


@vehicle_bp.route('/fines/<int:fine_id>/reason', methods=['PATCH'])
@login_required
def update_fine_reason(fine_id):
    from app.models import Fine, FineType, VehicleHistory
    fine = Fine.query.get_or_404(fine_id)
    age = (now_comoros() - ensure_comoros(fine.issued_at)).total_seconds()
    if age > 3 * 24 * 3600:
        return jsonify({'error': 'Le motif ne peut être modifié que dans les 3 jours suivant l\'émission.'}), 403
    data = request.get_json() or {}
    new_reason = (data.get('reason') or '').strip()
    if not new_reason:
        return jsonify({'error': 'Le motif ne peut pas être vide.'}), 400
    old_reason = fine.reason
    old_amount = float(fine.amount)
    fine.reason = new_reason
    new_amount = old_amount
    if data.get('fine_type_id') is not None:
        try:
            fine_type = FineType.query.get(int(data['fine_type_id']))
        except (ValueError, TypeError):
            fine_type = None
        if fine_type and fine_type.category:
            # Changing the type restarts the weekly escalation at the new category's min price.
            fine.fine_type_id = fine_type.id
            new_amount = float(fine_type.category.min_price)
            fine.amount = new_amount
            fine.base_amount = new_amount
    officer = getattr(current_user, 'username', 'inconnu')
    notes = f'Ancien motif : « {old_reason} » ({int(old_amount)} KMF) → Nouveau : « {new_reason} » ({int(new_amount)} KMF)'
    db.session.add(VehicleHistory(
        vehicle_id=fine.vehicle_id,
        action=f'Amende #{fine.id} modifiée',
        officer=officer,
        notes=notes
    ))
    db.session.commit()
    return jsonify({'ok': True, 'reason': fine.reason, 'amount': float(fine.amount)})


@vehicle_bp.route('/fines/<int:fine_id>/pay', methods=['POST'])
@login_required
def pay_fine(fine_id):
    from app.models import Fine
    allowed_roles = ('administrateur', 'judiciaire', 'policier', 'mobile_money_agent')
    role = getattr(current_user, 'role', None)
    if role not in allowed_roles and not getattr(current_user, 'is_admin', False):
        return jsonify({'error': 'Accès refusé'}), 403

    fine = Fine.query.get_or_404(fine_id)
    if fine.paid:
        return jsonify({'error': 'Amande déjà payée'}), 400
    
    # Check if vehicle QR code is expired
    vehicle = fine.vehicle
    if vehicle and vehicle.is_qr_code_expired():
        return jsonify({'error': 'Impossible de payer: le code QR du véhicule est expiré. Veuillez renouveler le code QR.'}), 400
    
    data = request.get_json() or request.form
    # optional: payment_method, paid_by
    payment_method = data.get('payment_method')
    paid_by = data.get('paid_by') or current_user.username if current_user and current_user.is_authenticated else None

    # mark paid
    hist = _apply_fine_payment(fine, paid_by, payment_method)
    db.session.commit()
    
    # Log action in user history
    try:
        from app.models import UserHistory
        user_history = UserHistory(
            user_id=current_user.id,
            action='Amende payée',
            details=f'Amende #{fine.id} ({fine.receipt_number}): {fine.vehicle.license_plate} - {format_kmf_amount(fine.amount)} KMF'
        )
        db.session.add(user_history)
        db.session.commit()
    except Exception as e:
        print(f'Error logging fine payment: {e}')

    # return updated fine and history
    resp = {'fine': fine.to_dict(), 'history': hist.to_dict()}
    return jsonify(resp), 200


@vehicle_bp.route('/<int:vehicle_id>/fines/pay-all', methods=['POST'])
@login_required
def pay_all_fines_for_vehicle(vehicle_id):
    from app.models import Fine, Vehicle, VehicleHistory

    allowed_roles = ('administrateur', 'judiciaire', 'policier', 'mobile_money_agent')
    role = getattr(current_user, 'role', None)
    if role not in allowed_roles and not getattr(current_user, 'is_admin', False):
        return jsonify({'error': 'Accès refusé'}), 403
    if role == 'mobile_money_agent' and not current_user.has_mm_section('amendes'):
        return jsonify({'error': 'Accès refusé'}), 403

    vehicle = Vehicle.query.get_or_404(vehicle_id)
    try:
        check_island_access(vehicle.owner_island)
    except Exception:
        return jsonify({'error': 'Accès refusé pour ce véhicule'}), 403

    # Check if vehicle QR code is expired
    if vehicle.is_qr_code_expired():
        return jsonify({'error': 'Impossible de payer: le code QR du véhicule est expiré. Veuillez renouveler le code QR.'}), 400

    unpaid_fines = Fine.query.filter_by(vehicle_id=vehicle.id, paid=False).order_by(Fine.issued_at.asc()).all()
    if not unpaid_fines:
        return jsonify({'error': 'Aucune amende impayée pour ce véhicule'}), 400

    data = request.get_json() or request.form
    payment_method = data.get('payment_method') or 'mobile_money_manual'
    paid_by = data.get('paid_by') or (current_user.username if current_user and current_user.is_authenticated else None)

    paid_items = []
    total_amount = 0.0
    for fine in unpaid_fines:
        total_amount += float(fine.amount or 0)
        _apply_fine_payment(fine, paid_by, payment_method)
        paid_items.append({
            'id': fine.id,
            'receipt_number': fine.receipt_number,
            'amount': float(fine.amount),
        })

    db.session.add(VehicleHistory(
        vehicle_id=vehicle.id,
        action=f"Paiement groupé de {len(paid_items)} amende(s) - {format_kmf_amount(total_amount)} KMF",
        officer=paid_by,
        notes=payment_method
    ))
    db.session.commit()

    return jsonify({
        'ok': True,
        'vehicle_id': vehicle.id,
        'license_plate': vehicle.license_plate,
        'paid_count': len(paid_items),
        'total_amount': total_amount,
        'paid_items': paid_items,
        'first_fine_id': paid_items[0]['id'],
        'message': 'Paiement groupé confirmé.'
    })


@vehicle_bp.route('/fines/stats', methods=['GET'])
@login_required
def get_fines_stats():
    """Retourner les statistiques des amendes en JSON"""
    from app.models import Fine
    from sqlalchemy import func, extract
    from datetime import datetime, timedelta
    
    country = request.args.get('country', type=str)  # New country filter for admin

    try:
        # Build base query with island filter for judiciaire users
        base_query = db.session.query(Fine).join(Vehicle)
        base_query = apply_island_filter(base_query, Vehicle.owner_island, force_country=country)
        
        # Statistiques générales
        total_fines = base_query.with_entities(func.count(Fine.id)).scalar() or 0
        paid_fines = base_query.filter(Fine.paid == True).with_entities(func.count(Fine.id)).scalar() or 0
        unpaid_fines = total_fines - paid_fines

        # Utiliser coalesce pour éviter les None
        total_amount_result = base_query.with_entities(func.coalesce(func.sum(Fine.amount), 0)).scalar()
        total_amount = float(total_amount_result) if total_amount_result else 0

        paid_amount_result = base_query.filter(Fine.paid == True).with_entities(func.coalesce(func.sum(Fine.amount), 0)).scalar()
        paid_amount = float(paid_amount_result) if paid_amount_result else 0

        unpaid_amount = total_amount - paid_amount

        # Statistiques par agent (officer)
        officer_stats = base_query.with_entities(
            Fine.officer,
            func.count(Fine.id).label('count'),
            func.coalesce(func.sum(Fine.amount), 0).label('total_amount')
        ).filter(Fine.officer.isnot(None)).group_by(Fine.officer).order_by(func.count(Fine.id).desc()).all()

        # Statistiques mensuelles (derniers 12 mois)
        now = now_comoros()  # Utiliser la même fonction que le modèle
        monthly_stats = []
        for i in range(11, -1, -1):
            month_start = (now - timedelta(days=30*i)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            month_end = (month_start + timedelta(days=32)).replace(day=1) - timedelta(seconds=1)

            month_query = base_query.filter(
                Fine.issued_at >= month_start,
                Fine.issued_at <= month_end
            )
            month_fines = month_query.with_entities(func.count(Fine.id)).scalar() or 0

            month_paid = month_query.filter(Fine.paid == True).with_entities(func.count(Fine.id)).scalar() or 0

            monthly_stats.append({
                'month': month_start.strftime('%Y-%m'),
                'total': month_fines,
                'paid': month_paid,
                'unpaid': month_fines - month_paid
            })

        # Statistiques par motif (reason)
        reason_stats = base_query.with_entities(
            Fine.reason,
            func.count(Fine.id).label('count'),
            func.coalesce(func.sum(Fine.amount), 0).label('total_amount')
        ).group_by(Fine.reason).order_by(func.count(Fine.id).desc()).limit(10).all()

        # Statistiques de paiement (derniers 30 jours)
        thirty_days_ago = now - timedelta(days=30)
        recent_payments = base_query.filter(
            Fine.paid_at >= thirty_days_ago
        ).with_entities(func.count(Fine.id)).scalar() or 0

        return jsonify({
            'general': {
                'total_fines': total_fines,
                'paid_fines': paid_fines,
                'unpaid_fines': unpaid_fines,
                'total_amount': total_amount,
                'paid_amount': paid_amount,
                'unpaid_amount': unpaid_amount
            },
            'officers': [{
                'name': stat[0] or 'Non spécifié',
                'count': stat[1],
                'total_amount': float(stat[2]) if stat[2] else 0
            } for stat in officer_stats],
            'monthly': monthly_stats,
            'reasons': [{
                'reason': stat[0] or 'Non spécifié',
                'count': stat[1],
                'total_amount': float(stat[2]) if stat[2] else 0
            } for stat in reason_stats],
            'recent_payments': recent_payments
        })

    except Exception as e:
        print(f"Erreur dans get_fines_stats: {str(e)}")
        return jsonify({'error': f'Erreur serveur: {str(e)}'}), 500


@vehicle_bp.route('/<int:vehicle_id>/qrcode', methods=['GET'])
@login_required
def get_vehicle_qrcode(vehicle_id):
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    check_island_access(vehicle.owner_island)

    if vehicle.qr_pending_approval:
        return jsonify({'error': 'QR Code en attente de validation SmartDev.'}), 403

    # Initialize QR code expiry if not already set
    if not vehicle.qr_code_expiry:
        vehicle.generate_qr_code_with_expiry()
        db.session.commit()
        _record_qr_payment(vehicle, 'activation', current_user.username)

    # URL publique de suivi
    track_url = vehicle.license_plate
    # Générer QR code PNG
    qr = qrcode.QRCode(box_size=6, border=2)
    qr.add_data(track_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return send_file(buf, mimetype='image/png', download_name=f'{vehicle.license_plate}_qrcode.png')


@vehicle_bp.route('/<int:vehicle_id>/qrcode/pdf', methods=['GET'])
@login_required
def get_vehicle_qrcode_pdf(vehicle_id):
    """Retourne un PDF avec QR code + numéro d'immatriculation + texte descriptif"""
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    check_island_access(vehicle.owner_island)

    if vehicle.qr_pending_approval:
        return jsonify({'error': 'QR Code en attente de validation SmartDev.'}), 403

    if not REPORTLAB_AVAILABLE:
        return jsonify({'error': 'PDF generation not available'}), 500
    
    try:
        from reportlab.pdfgen import canvas
        from reportlab.lib.units import mm
        from reportlab.lib.colors import HexColor, white
        from reportlab.lib.utils import ImageReader

        # Générer QR code avec numéro d'immatriculation intégré
        _island_codes = {'Grande Comore': 'NG', 'Anjouan': 'ND', 'Moheli': 'MW'}
        _icode = _island_codes.get(vehicle.owner_island or '', '')
        qr_img = _make_qr_with_plate(vehicle.license_plate, vehicle.license_plate, island_code=_icode)
        qr_buf = io.BytesIO()
        qr_img.save(qr_buf, format='PNG')
        qr_buf.seek(0)
        qr_reader = ImageReader(qr_buf)

        pdf_buf = io.BytesIO()
        PAGE = 50 * mm
        c = canvas.Canvas(pdf_buf, pagesize=(PAGE, PAGE))
        blue = HexColor('#003399')

        header_h = 6 * mm
        footer_h = 6 * mm

        # Header band: "SIGVA"
        c.setFillColor(blue)
        c.rect(0, PAGE - header_h, PAGE, header_h, stroke=0, fill=1)
        c.setFillColor(white)
        c.setFont('Helvetica-Bold', 12)
        c.drawCentredString(PAGE / 2, PAGE - header_h / 2 - 12 * 0.35, 'SIGVA')

        # Footer band: "BRIGADE MOBILE"
        c.setFillColor(blue)
        c.rect(0, 0, PAGE, footer_h, stroke=0, fill=1)
        c.setFillColor(white)
        c.setFont('Helvetica-Bold', 7)
        c.drawCentredString(PAGE / 2, footer_h / 2 - 7 * 0.35, 'BRIGADE MOBILE')

        # QR fills the full remaining space between the two bands
        margin_side = 2 * mm
        avail_h = PAGE - header_h - footer_h
        qr_size = min(PAGE - 2 * margin_side, avail_h - 2 * mm)
        qr_x = (PAGE - qr_size) / 2
        qr_y = footer_h + (avail_h - qr_size) / 2
        c.drawImage(qr_reader, qr_x, qr_y, width=qr_size, height=qr_size, preserveAspectRatio=True, mask='auto')

        # Thin outer border
        c.setStrokeColor(blue)
        c.setLineWidth(1)
        c.rect(0.5, 0.5, PAGE - 1, PAGE - 1, stroke=1, fill=0)

        c.showPage()
        c.save()
        pdf_buf.seek(0)

        return send_file(pdf_buf, mimetype='application/pdf', download_name=f'qrcode_{vehicle.track_token[:8]}.pdf')
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@vehicle_bp.route('/<int:vehicle_id>/sheet.pdf', methods=['GET'])
@login_required
def vehicle_sheet_pdf(vehicle_id):
    """Fiche complète véhicule : infos + QR code"""
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    check_island_access(vehicle.owner_island)

    if not REPORTLAB_AVAILABLE:
        return jsonify({'error': 'PDF generation not available'}), 500

    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib import colors
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image as RLImage, HRFlowable
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import cm
        from reportlab.lib.enums import TA_CENTER, TA_LEFT

        # ── QR code ──────────────────────────────────────────────────────────
        if not vehicle.qr_code_expiry:
            vehicle.generate_qr_code_with_expiry()
            db.session.commit()
            _record_qr_payment(vehicle, 'activation', current_user.username)

        track_url = vehicle.license_plate
        qr = qrcode.QRCode(box_size=6, border=2)
        qr.add_data(track_url)
        qr.make(fit=True)
        qr_img = qr.make_image(fill_color='black', back_color='white')
        qr_buf = io.BytesIO()
        qr_img.save(qr_buf, format='PNG')
        qr_buf.seek(0)

        # ── PDF A4 ────────────────────────────────────────────────────────────
        pdf_buf = io.BytesIO()
        doc = SimpleDocTemplate(
            pdf_buf, pagesize=A4,
            topMargin=1.5*cm, bottomMargin=1.5*cm,
            leftMargin=2*cm, rightMargin=2*cm
        )
        W = A4[0] - 4*cm
        styles = getSampleStyleSheet()

        def ps(name, **kw):
            return ParagraphStyle(name, parent=styles['Normal'], **kw)

        title_s   = ps('T',  fontSize=16, fontName='Helvetica-Bold', textColor=colors.HexColor('#003399'), alignment=TA_CENTER, spaceAfter=10)
        sub_s     = ps('S',  fontSize=9,  textColor=colors.HexColor('#555'), alignment=TA_CENTER, spaceAfter=10)
        section_s = ps('SE', fontSize=10, fontName='Helvetica-Bold', textColor=colors.HexColor('#003399'), spaceBefore=10, spaceAfter=4)
        label_s   = ps('L',  fontSize=8,  textColor=colors.HexColor('#888'))
        value_s   = ps('V',  fontSize=9,  fontName='Helvetica-Bold')
        footer_s  = ps('F',  fontSize=7,  textColor=colors.HexColor('#aaa'), alignment=TA_CENTER)

        def field(lbl, val):
            return [Paragraph(lbl, label_s), Paragraph(str(val) if val else '—', value_s)]

        def date_fmt(d):
            if not d: return '—'
            try: return d.strftime('%d/%m/%Y')
            except: return str(d)

        story = []

        # Header
        story.append(Paragraph('FICHE D\'IMMATRICULATION', title_s))
        story.append(Paragraph('Brigade Mobile — Comores', sub_s))
        story.append(HRFlowable(width=W, thickness=1.5, color=colors.HexColor('#003399'), spaceAfter=10))

        # QR + plaque côte à côte
        qr_rl = RLImage(qr_buf, width=4.5*cm, height=4.5*cm)
        plate_s = ps('PL', fontSize=22, fontName='Helvetica-Bold',
                     textColor=colors.HexColor('#003399'), alignment=TA_CENTER)
        plate_sub = ps('PS', fontSize=8, textColor=colors.HexColor('#666'), alignment=TA_CENTER)
        top_tbl = Table([
            [qr_rl, [
                Paragraph(vehicle.license_plate, plate_s),
                Spacer(1, 12),
                Paragraph(f'{vehicle.make or ""} {vehicle.model or ""}'.strip() or '—', ps('MK', fontSize=11, alignment=TA_CENTER)),
                Spacer(1, 4),
                Paragraph(f'Statut : {vehicle.status or "—"}', plate_sub),
                Paragraph(f'Enregistré le : {date_fmt(vehicle.registration_date)}', plate_sub),
            ]]
        ], colWidths=[4.8*cm, W - 4.8*cm])
        top_tbl.setStyle(TableStyle([
            ('VALIGN',        (0,0), (-1,-1), 'MIDDLE'),
            ('ALIGN',         (1,0), (1,0),  'CENTER'),
            ('LEFTPADDING',   (0,0), (-1,-1), 4),
            ('RIGHTPADDING',  (0,0), (-1,-1), 4),
            ('TOPPADDING',    (0,0), (-1,-1), 4),
            ('BOTTOMPADDING', (0,0), (-1,-1), 4),
            ('BOX',           (0,0), (-1,-1), 0.8, colors.HexColor('#dde')),
            ('BACKGROUND',    (0,0), (-1,-1), colors.HexColor('#f5f7ff')),
        ]))
        story.append(top_tbl)
        story.append(Spacer(1, 6))

        # ── Section véhicule (+ carte grise, fusionnées) ──
        story.append(Paragraph('Informations du Véhicule', section_s))
        veh_data = [
            field('Type', vehicle.vehicle_type) + field("Type d'usage", vehicle.usage_type),
            field('Marque', vehicle.make) + field('Modèle', vehicle.model),
            field('Année', vehicle.year) + field('Couleur', vehicle.color),
            field('Carburant', vehicle.fuel_type) + field('Classe fiscale', vehicle.fiscal_class),
            field('Classe CV', vehicle.cv_class) + field('VIN', vehicle.vin),
        ]

        cg = vehicle.carte_grise
        cg_has_data = cg and any([cg.carrosserie, cg.places_assises, cg.poids_total_autorise,
                                   cg.poids_a_vide, cg.charge_utile_ptc, cg.profession_proprietaire])
        if cg_has_data:
            veh_data += [
                field('Carrosserie', cg.carrosserie) + field('Places assises', cg.places_assises),
                field('PTAC', cg.poids_total_autorise) + field('Poids à vide', cg.poids_a_vide),
                field('Charge utile', cg.charge_utile_ptc) + field('Profession propriétaire', cg.profession_proprietaire),
            ]

        veh_tbl = Table(veh_data, colWidths=[W*0.16, W*0.34, W*0.16, W*0.34])
        veh_tbl.setStyle(TableStyle([
            ('ROWBACKGROUNDS', (0,0), (-1,-1), [colors.white, colors.HexColor('#f8fafc')]),
            ('GRID', (0,0), (-1,-1), 0.3, colors.HexColor('#dde')),
            ('TOPPADDING',    (0,0), (-1,-1), 3),
            ('BOTTOMPADDING', (0,0), (-1,-1), 3),
            ('LEFTPADDING',   (0,0), (-1,-1), 5),
            ('RIGHTPADDING',  (0,0), (-1,-1), 5),
        ]))
        story.append(veh_tbl)

        # ── Section propriétaire ──
        story.append(Paragraph('Propriétaire', section_s))
        own_data = [
            field('Nom complet', vehicle.owner_name) + field('Téléphone', vehicle.owner_phone),
            field('Île', vehicle.owner_island) + field('Adresse', vehicle.owner_address),
        ]
        own_tbl = Table(own_data, colWidths=[W*0.16, W*0.34, W*0.16, W*0.34])
        own_tbl.setStyle(TableStyle([
            ('ROWBACKGROUNDS', (0,0), (-1,-1), [colors.white, colors.HexColor('#f8fafc')]),
            ('GRID', (0,0), (-1,-1), 0.3, colors.HexColor('#dde')),
            ('TOPPADDING',    (0,0), (-1,-1), 3),
            ('BOTTOMPADDING', (0,0), (-1,-1), 3),
            ('LEFTPADDING',   (0,0), (-1,-1), 5),
            ('RIGHTPADDING',  (0,0), (-1,-1), 5),
        ]))
        story.append(own_tbl)

        if cg_has_data and cg.observation:
            story.append(Paragraph(f'Observation (Carte Grise) : {cg.observation}', ps('CGN', fontSize=8, textColor=colors.HexColor('#444'), spaceBefore=4)))

        if vehicle.notes:
            story.append(Paragraph('Notes', section_s))
            story.append(Paragraph(vehicle.notes, ps('N', fontSize=8, textColor=colors.HexColor('#444'))))

        story.append(Spacer(1, 10))
        story.append(HRFlowable(width=W, thickness=0.5, color=colors.HexColor('#ccc'), spaceAfter=4))
        from app.timezone_utils import now_comoros as _now
        story.append(Paragraph(f'Généré le {_now().strftime("%d/%m/%Y à %H:%M")} — Brigade Mobile Comores', footer_s))

        doc.build(story)
        pdf_buf.seek(0)
        return send_file(pdf_buf, mimetype='application/pdf',
                         download_name=f'fiche_{vehicle.license_plate}.pdf')
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@vehicle_bp.route('/<int:vehicle_id>/qrcode/activate', methods=['POST'])
@login_required
def activate_vehicle_qrcode(vehicle_id):
    """Activate QR code for a vehicle (first time) and return receipt data."""
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    check_island_access(vehicle.owner_island)
    try:
        already_active = bool(vehicle.qr_code_expiry and not vehicle.is_qr_code_expired())
        if not vehicle.qr_code_expiry:
            vehicle.generate_qr_code_with_expiry()
        if vehicle.qr_pending_approval:
            vehicle.qr_pending_approval = False
        db.session.commit()
        _record_qr_payment(vehicle, 'activation', current_user.username)
        from app.models import SmartTechSetting
        activation_amount = float(SmartTechSetting.get('qr_activation_price', 5000) or 5000)
        return jsonify({
            'success': True,
            'already_active': already_active,
            'license_plate': vehicle.license_plate,
            'owner_name': vehicle.owner_name or '',
            'new_expiry': vehicle.qr_code_expiry.strftime('%d/%m/%Y'),
            'amount': activation_amount,
            'payment_type': 'activation',
            'recorded_by': current_user.username,
            'paid_at': now_comoros().strftime('%d/%m/%Y %H:%M'),
            'pdf_url': f'/api/vehicles/{vehicle.id}/qrcode/pdf',
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


@vehicle_bp.route('/<int:vehicle_id>/qrcode/last-receipt', methods=['GET'])
@login_required
def vehicle_qrcode_last_receipt(vehicle_id):
    """Return the latest QR payment receipt data for a vehicle."""
    from app.models import QRCodePayment
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    check_island_access(vehicle.owner_island)
    payment = QRCodePayment.query.filter_by(
        vehicle_id=vehicle.id, status='paid'
    ).order_by(QRCodePayment.paid_at.desc()).first()
    if not payment:
        return jsonify({'error': 'Aucun paiement enregistré pour ce véhicule.'}), 404
    return jsonify({
        'license_plate': vehicle.license_plate,
        'owner_name': vehicle.owner_name or '',
        'payment_type': payment.payment_type,
        'amount': float(payment.amount),
        'paid_at': payment.paid_at.strftime('%d/%m/%Y %H:%M') if payment.paid_at else '—',
        'new_expiry': vehicle.qr_code_expiry.strftime('%d/%m/%Y') if vehicle.qr_code_expiry else '—',
        'recorded_by': payment.recorded_by or '—',
    })


@main_bp.route('/vehicles/<int:vehicle_id>/track')
@login_required
def vehicle_track_redirect(vehicle_id):
    """Redirect from vehicle ID to its public track page (used when track_token is unknown client-side)."""
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    if not vehicle.track_token:
        abort(404)
    return redirect(url_for('main_bp.public_track', token=vehicle.track_token))


@main_bp.route('/track/<token>')
def public_track(token):
    # page sécurisée - accessible seulement aux utilisateurs connectés
    if not current_user.is_authenticated:
        abort(403)
    vehicle = Vehicle.query.filter_by(track_token=token).first_or_404()
    # Normalize commonly-used datetime fields to Comoros timezone so templates can compare safely
    datetime_fields = [
        'vignette_expiry', 'registration_expiry', 'qr_code_expiry', 'insurance_expiry',
        'last_inspection_date', 'registration_date', 'created_at', 'updated_at'
    ]
    for f in datetime_fields:
        val = getattr(vehicle, f, None)
        if val:
            try:
                setattr(vehicle, f, ensure_comoros(val))
            except Exception:
                pass
    # collect history entries and fines
    history_items = []
    unpaid_count = 0
    # vehicle history
    try:
        from app.models import VehicleHistory, Fine
        hist = VehicleHistory.query.filter_by(vehicle_id=vehicle.id).order_by(VehicleHistory.created_at.desc()).all()
        for h in hist:
            # Skip exoneration history entries
            if 'exonération' in h.action.lower() or 'exonération' in (h.notes or '').lower():
                continue
            # Skip legacy no-op update rows where nothing actually changed
            if _is_noop_vehicle_update_history(h.action, h.notes):
                continue
            # Skip mobile QR scans — noise for this "Historique des actions"
            # view, which is meant for actual actions taken on the vehicle.
            if h.action == 'Scan mobile':
                continue
            history_items.append({
                'type': 'history',
                'created_at': h.created_at.isoformat(),
                'created_at_str': h.created_at.strftime('%Y-%m-%d %H:%M'),
                'title': h.action,
                'details': h.notes or '',
                'actor': h.officer or ''
            })
        fines = Fine.query.filter_by(vehicle_id=vehicle.id).order_by(Fine.issued_at.desc()).all()
        for f in fines:
            # Skip exonerated fines (with auto-deletion note)
            if f.notes and '[EXONÉRÉ - Suppression automatique après 60 min]' in f.notes:
                continue
            history_items.append({
                'type': 'fine',
                'id': f.id,
                'created_at': f.issued_at.isoformat(),
                'created_at_str': f.issued_at.strftime('%Y-%m-%d %H:%M'),
                'reason': f.reason,
                'amount': float(f.amount),
                'paid': bool(f.paid),
                'paid_at': f.paid_at.isoformat() if f.paid_at else None,
                'receipt_number': f.receipt_number,
                'details': f.notes or '',
                'actor': f.officer or ''
            })
        # sort by date desc
        history_items.sort(key=lambda x: x['created_at'], reverse=True)
        # compute unpaid fines count
        unpaid_count = Fine.query.filter_by(vehicle_id=vehicle.id, paid=False).count()
    except Exception:
        history_items = []
    
    from app.models import TechnicalInspection, TECHNICAL_INSPECTION_SCORE_MAX
    latest_inspection = (TechnicalInspection.query
                         .filter_by(vehicle_id=vehicle.id, status='approved')
                         .order_by(TechnicalInspection.issued_at.desc())
                         .first())

    # Pass Comoros-aware now function for expiry calculations in template
    return render_template('track.html', vehicle=vehicle, history=history_items, unpaid_count=unpaid_count,
                           now=now_comoros, latest_inspection=latest_inspection,
                           technical_inspection_score_max=TECHNICAL_INSPECTION_SCORE_MAX)


@main_bp.route('/payments')
@roles_required()
def payments_page():
    """Page de gestion des paiements des amandes"""
    return render_template('payments.html')


@main_bp.route('/payments/settings')
@roles_required('judiciaire')
def payments_settings_page():
    """Paramètres de la gestion des paiements."""
    accounts_query = User.query.filter_by(role='mobile_money_agent')

    user_country = getattr(current_user, 'country', None)
    user_role = getattr(current_user, 'role', None)
    if user_country and user_role in ('judiciaire', 'policier'):
        accounts_query = accounts_query.filter(User.country == user_country)

    q = (request.args.get('q') or '').strip()
    if q:
        like_q = f'%{q}%'
        accounts_query = accounts_query.filter(
            or_(
                User.username.ilike(like_q),
                User.full_name.ilike(like_q),
                User.phone.ilike(like_q),
                User.email.ilike(like_q),
                User.country.ilike(like_q)
            )
        )

    mobile_money_accounts = accounts_query.order_by(User.created_at.desc()).all()

    status = request.args.get('status', '').strip()
    message = request.args.get('message', '').strip()

    return render_template(
        'payments_settings.html',
        mobile_money_accounts=mobile_money_accounts,
        status=status,
        message=message,
        q=q,
        MM_AGENT_SECTIONS=MM_AGENT_SECTIONS
    )


@main_bp.route('/api/payments/mobile-money-agents/create', methods=['POST'])
@roles_required('judiciaire', 'policier')
def create_mobile_money_agent_account():
    """Créer un compte agent Mobile Money pour le module paiements."""
    data = request.form if request.form else (request.get_json() or {})

    username = (data.get('username') or '').strip()
    password = data.get('password') or ''
    full_name = (data.get('full_name') or '').strip()
    phone = (data.get('phone') or '').strip()
    email = (data.get('email') or '').strip()
    country = (data.get('country') or '').strip()
    valid_section_keys = {key for key, _ in MM_AGENT_SECTIONS}
    selected_sections = [
        s for s in (data.getlist('sections') if hasattr(data, 'getlist') else (data.get('sections') or []))
        if s in valid_section_keys
    ]

    if not username or not password:
        return redirect(url_for(
            'main.payments_settings_page',
            status='error',
            message='Le nom utilisateur et le mot de passe sont obligatoires.'
        ))

    if User.query.filter_by(username=username).first():
        return redirect(url_for(
            'main.payments_settings_page',
            status='error',
            message='Ce nom utilisateur existe déjà.'
        ))

    if not country:
        return redirect(url_for(
            'main.payments_settings_page',
            status='error',
            message='Le pays est obligatoire.'
        ))

    is_all_islands = country == 'ALL_ISLANDS'
    if is_all_islands and getattr(current_user, 'role', None) != 'administrateur':
        return redirect(url_for(
            'main.payments_settings_page',
            status='error',
            message='Seul un administrateur peut créer un compte "Toutes les îles".'
        ))

    creator_country = getattr(current_user, 'country', None)
    creator_region = getattr(current_user, 'region', None)
    if not is_all_islands and creator_country and country != creator_country:
        return redirect(url_for(
            'main.payments_settings_page',
            status='error',
            message='Vous ne pouvez créer un compte que dans votre pays.'
        ))

    account = User(
        username=username,
        role='mobile_money_agent',
        full_name=full_name or None,
        phone=phone or None,
        email=email or None,
        country=None if is_all_islands else country,
        region=creator_region,
        is_active=True,
        mm_sections=json.dumps(selected_sections)
    )
    account.set_password(password)
    db.session.add(account)
    db.session.commit()

    return redirect(url_for(
        'main.payments_settings_page',
        status='success',
        message='Compte agent Mobile Money créé avec succès.'
    ))


@main_bp.route('/api/payments/mobile-money-agents/<int:user_id>/update', methods=['POST'])
@roles_required('judiciaire', 'policier')
def update_mobile_money_agent_account(user_id):
    """Modifier un compte agent Mobile Money."""
    data = request.form if request.form else (request.get_json() or {})

    account = User.query.get_or_404(user_id)
    if account.role != 'mobile_money_agent':
        return redirect(url_for(
            'main.payments_settings_page',
            status='error',
            message='Compte introuvable.'
        ))

    user_country = getattr(current_user, 'country', None)
    user_role = getattr(current_user, 'role', None)
    if user_country and user_role in ('judiciaire', 'policier') and account.country != user_country:
        return redirect(url_for(
            'main.payments_settings_page',
            status='error',
            message='Accès refusé pour ce compte.'
        ))

    username = (data.get('username') or '').strip()
    full_name = (data.get('full_name') or '').strip()
    phone = (data.get('phone') or '').strip()
    email = (data.get('email') or '').strip()
    country = (data.get('country') or '').strip()
    password = data.get('password') or ''
    redirect_q = (data.get('q') or '').strip()
    valid_section_keys = {key for key, _ in MM_AGENT_SECTIONS}
    selected_sections = [
        s for s in (data.getlist('sections') if hasattr(data, 'getlist') else (data.get('sections') or []))
        if s in valid_section_keys
    ]

    if not username or not country:
        return redirect(url_for(
            'main.payments_settings_page',
            q=redirect_q,
            status='error',
            message='Nom utilisateur et pays sont obligatoires.'
        ))

    existing = User.query.filter(User.username == username, User.id != account.id).first()
    if existing:
        return redirect(url_for(
            'main.payments_settings_page',
            q=redirect_q,
            status='error',
            message='Ce nom utilisateur existe déjà.'
        ))

    is_all_islands = country == 'ALL_ISLANDS'
    if is_all_islands and user_role != 'administrateur':
        return redirect(url_for(
            'main.payments_settings_page',
            q=redirect_q,
            status='error',
            message='Seul un administrateur peut définir un compte "Toutes les îles".'
        ))

    if not is_all_islands and user_country and user_role in ('judiciaire', 'policier') and country != user_country:
        return redirect(url_for(
            'main.payments_settings_page',
            q=redirect_q,
            status='error',
            message='Vous ne pouvez définir que votre pays.'
        ))

    account.username = username
    account.full_name = full_name or None
    account.phone = phone or None
    account.email = email or None
    account.country = None if is_all_islands else country
    account.mm_sections = json.dumps(selected_sections)
    if password:
        account.set_password(password)

    db.session.commit()

    return redirect(url_for(
        'main.payments_settings_page',
        q=redirect_q,
        status='success',
        message='Compte agent Mobile Money modifié avec succès.'
    ))


@main_bp.route('/api/payments/mobile-money-agents/<int:user_id>/toggle-active', methods=['POST'])
@roles_required('judiciaire', 'policier')
def toggle_mobile_money_agent_account(user_id):
    """Activer ou désactiver un compte agent Mobile Money."""
    data = request.form if request.form else (request.get_json() or {})

    account = User.query.get_or_404(user_id)
    if account.role != 'mobile_money_agent':
        return redirect(url_for(
            'main.payments_settings_page',
            status='error',
            message='Compte introuvable.'
        ))

    user_country = getattr(current_user, 'country', None)
    user_role = getattr(current_user, 'role', None)
    if user_country and user_role in ('judiciaire', 'policier') and account.country != user_country:
        return redirect(url_for(
            'main.payments_settings_page',
            status='error',
            message='Accès refusé pour ce compte.'
        ))

    redirect_q = (data.get('q') or '').strip()
    action = (data.get('action') or '').strip()
    if action == 'deactivate':
        account.is_active = False
        success_message = 'Compte agent Mobile Money désactivé.'
    else:
        account.is_active = True
        success_message = 'Compte agent Mobile Money activé.'

    db.session.commit()

    return redirect(url_for(
        'main.payments_settings_page',
        q=redirect_q,
        status='success',
        message=success_message
    ))


@main_bp.route('/api/payments/mobile-money-agents/<int:user_id>/delete', methods=['POST'])
@roles_required('judiciaire', 'policier')
def delete_mobile_money_agent_account(user_id):
    """Supprimer un compte agent Mobile Money."""
    data = request.form if request.form else (request.get_json() or {})

    account = User.query.get_or_404(user_id)
    if account.role != 'mobile_money_agent':
        return redirect(url_for(
            'main.payments_settings_page',
            status='error',
            message='Compte introuvable.'
        ))

    user_country = getattr(current_user, 'country', None)
    user_role = getattr(current_user, 'role', None)
    if user_country and user_role in ('judiciaire', 'policier') and account.country != user_country:
        return redirect(url_for(
            'main.payments_settings_page',
            status='error',
            message='Accès refusé pour ce compte.'
        ))

    redirect_q = (data.get('q') or '').strip()
    db.session.delete(account)
    db.session.commit()

    return redirect(url_for(
        'main.payments_settings_page',
        q=redirect_q,
        status='success',
        message='Compte agent Mobile Money supprimé avec succès.'
    ))


@main_bp.route('/fines/receipt/<int:fine_id>')
@login_required
def fine_receipt(fine_id):
    from app.models import Fine, Vehicle
    fine = Fine.query.get_or_404(fine_id)
    vehicle = Vehicle.query.get(fine.vehicle_id)
    payment_notes = (fine.notes or '').lower()
    is_app_mobile_payment = (
        request.args.get('source') == 'app_mobile'
        or (fine.paid_by or '').strip().lower() == 'app mobile'
        or 'app mobile' in payment_notes
        or 'mobile citizen' in payment_notes
        or 'mobile_citizen' in payment_notes
    )
    signature_text = 'App Mobile' if is_app_mobile_payment else (fine.paid_by or '—')
    # receipts are part of payments area: show but ensure access control
    # allow admin, judiciaire and policier to view receipt
    role = getattr(current_user, 'role', None)
    if not role and getattr(current_user, 'is_admin', False):
        role = 'administrateur'
    if role not in ('administrateur','judiciaire','policier'):
        abort(403)
    return render_template(
        'receipt.html',
        fine=fine,
        vehicle=vehicle,
        signature_text=signature_text,
    )


@main_bp.route('/users')
@roles_required('administrateur')
def users_page():
    return render_template('users.html')


@main_bp.route('/api/users/backup')
@roles_required('administrateur')
def api_users_backup():
    import zipfile
    from sqlalchemy import inspect, text
    timestamp = now_comoros().strftime('%Y%m%d_%H%M%S')
    db_uri = current_app.config.get('SQLALCHEMY_DATABASE_URI', '')
    zip_buf = io.BytesIO()

    with zipfile.ZipFile(zip_buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        # --- SQLite: include raw .db file ---
        if db_uri.startswith('sqlite'):
            db_path = db_uri.replace('sqlite:///', '')
            if os.path.isfile(db_path):
                zf.write(db_path, f'police_backup_{timestamp}.db')

        # --- JSON dump of all tables (works on SQLite + PostgreSQL) ---
        inspector = inspect(db.engine)
        all_tables = inspector.get_table_names()
        backup_data = {}
        with db.engine.connect() as conn:
            for table in all_tables:
                try:
                    rows = conn.execute(text(f'SELECT * FROM "{table}"')).mappings().all()
                    backup_data[table] = [dict(r) for r in rows]
                except Exception:
                    backup_data[table] = []

        import decimal
        def default_serial(obj):
            if isinstance(obj, (datetime, )):
                return obj.isoformat()
            if isinstance(obj, decimal.Decimal):
                return float(obj)
            return str(obj)

        json_bytes = json.dumps(backup_data, ensure_ascii=False, indent=2, default=default_serial).encode('utf-8')
        zf.writestr(f'police_backup_{timestamp}.json', json_bytes)

        # --- Manifest ---
        manifest = {
            'timestamp': timestamp,
            'database': 'sqlite' if db_uri.startswith('sqlite') else 'postgresql',
            'tables': {t: len(backup_data.get(t, [])) for t in all_tables},
        }
        zf.writestr('manifest.json', json.dumps(manifest, indent=2))

    zip_buf.seek(0)
    return send_file(
        zip_buf,
        mimetype='application/zip',
        as_attachment=True,
        download_name=f'backup_{timestamp}.zip'
    )


_restore_tasks = {}  # task_id -> {'status': 'running'|'done'|'error', 'message': ..., 'tables': ...}


@main_bp.route('/api/users/restore', methods=['POST'])
@roles_required('administrateur')
def api_users_restore():
    import zipfile
    import threading
    import uuid as _uuid

    f = request.files.get('backup_file')
    if not f or not f.filename.endswith('.zip'):
        return jsonify({'error': 'Fichier ZIP requis.'}), 400

    try:
        zip_buf = io.BytesIO(f.read())
        with zipfile.ZipFile(zip_buf, 'r') as zf:
            json_names = [n for n in zf.namelist() if n.endswith('.json') and 'backup' in n]
            if not json_names:
                return jsonify({'error': 'Aucun fichier JSON de backup trouvé dans le ZIP.'}), 400
            raw = zf.read(json_names[0])
            backup_data = json.loads(raw.decode('utf-8'))
    except Exception as e:
        return jsonify({'error': f'Lecture du ZIP échouée : {e}'}), 400

    task_id = str(_uuid.uuid4())
    _restore_tasks[task_id] = {'status': 'running', 'message': 'Restauration en cours…'}

    app_ref = current_app._get_current_object()

    def do_restore():
        from sqlalchemy import text
        db_uri = app_ref.config.get('SQLALCHEMY_DATABASE_URI', '')
        is_pg = not db_uri.startswith('sqlite')
        sorted_names = [t.name for t in db.metadata.sorted_tables]
        tables_to_restore = [n for n in sorted_names if n in backup_data and backup_data[n]]
        stats = {}
        try:
            with app_ref.app_context():
                with db.engine.begin() as conn:
                    if is_pg:
                        tables_quoted = ', '.join(f'"{n}"' for n in tables_to_restore)
                        conn.execute(text(f'TRUNCATE {tables_quoted} CASCADE'))
                    else:
                        conn.execute(text('PRAGMA foreign_keys = OFF'))
                        for name in reversed(tables_to_restore):
                            conn.execute(text(f'DELETE FROM "{name}"'))

                    from sqlalchemy import Boolean as _SABool

                    def _prepare_rows(name, rows):
                        table_obj = db.metadata.tables.get(name)
                        if table_obj is not None:
                            db_col_map = {c.name: c for c in table_obj.columns}
                        else:
                            db_col_map = {k: None for k in rows[0].keys()}
                        col_names = [c for c in rows[0].keys() if c in db_col_map]
                        if not col_names:
                            return None, None, None
                        bool_cols = {
                            c for c in col_names
                            if db_col_map[c] is not None and isinstance(db_col_map[c].type, _SABool)
                        }
                        def _fix(row):
                            r = {c: row[c] for c in col_names}
                            for bc in bool_cols:
                                if r[bc] is not None:
                                    r[bc] = bool(r[bc])
                            return r
                        return col_names, ', '.join(f'"{c}"' for c in col_names), [_fix(r) for r in rows]

                    deferred = []  # tables qui ont échoué au premier passage (FK)
                    for name in tables_to_restore:
                        rows = backup_data[name]
                        if not rows:
                            continue
                        col_names, cols_sql, filtered_rows = _prepare_rows(name, rows)
                        if not col_names:
                            continue
                        vals_sql = ', '.join(f':{c}' for c in col_names)
                        stmt = text(f'INSERT INTO "{name}" ({cols_sql}) VALUES ({vals_sql})')
                        if is_pg:
                            sp = f'sp_{name.replace("-", "_")}'
                            conn.execute(text(f'SAVEPOINT {sp}'))
                            try:
                                conn.execute(stmt, filtered_rows)
                                conn.execute(text(f'RELEASE SAVEPOINT {sp}'))
                                stats[name] = len(filtered_rows)
                            except Exception:
                                conn.execute(text(f'ROLLBACK TO SAVEPOINT {sp}'))
                                deferred.append((name, col_names, cols_sql, filtered_rows))
                        else:
                            conn.execute(stmt, filtered_rows)
                            stats[name] = len(filtered_rows)

                    # Deuxième passage pour les tables avec FK non résolues au premier tour
                    for name, col_names, cols_sql, filtered_rows in deferred:
                        vals_sql = ', '.join(f':{c}' for c in col_names)
                        stmt = text(f'INSERT INTO "{name}" ({cols_sql}) VALUES ({vals_sql})')
                        sp = f'sp2_{name.replace("-", "_")}'
                        conn.execute(text(f'SAVEPOINT {sp}'))
                        try:
                            conn.execute(stmt, filtered_rows)
                            conn.execute(text(f'RELEASE SAVEPOINT {sp}'))
                            stats[name] = len(filtered_rows)
                        except Exception as e2:
                            conn.execute(text(f'ROLLBACK TO SAVEPOINT {sp}'))
                            stats[name] = f'SKIPPED: {e2}'

                    if not is_pg:
                        conn.execute(text('PRAGMA foreign_keys = ON'))

                if is_pg:
                    for name in tables_to_restore:
                        try:
                            with db.engine.begin() as conn:
                                conn.execute(text(
                                    f"SELECT setval(pg_get_serial_sequence('{name}', 'id'), "
                                    f"COALESCE((SELECT MAX(id) FROM \"{name}\"), 1))"
                                ))
                        except Exception:
                            pass

            _restore_tasks[task_id] = {'status': 'done', 'message': 'Restauration réussie.', 'tables': stats}
        except Exception as e:
            _restore_tasks[task_id] = {'status': 'error', 'message': f'Restauration échouée : {e}'}

    threading.Thread(target=do_restore, daemon=True).start()
    return jsonify({'task_id': task_id, 'status': 'running'})


@main_bp.route('/api/users/restore/status/<task_id>', methods=['GET'])
def api_users_restore_status(task_id):
    # Pas d'auth requise : le task_id UUID 128 bits est non-devinable et ne retourne pas de données sensibles.
    # L'auth session serait de toute façon invalide pendant la restauration (users table vidée).
    task = _restore_tasks.get(task_id)
    if not task:
        return jsonify({'error': 'Tâche introuvable.'}), 404
    return jsonify(task)


@main_bp.route('/api/users/list')
@roles_required('administrateur')
def api_users_list():
    # Determine which users to show based on current user's role
    current_role = getattr(current_user, 'role', None)
    current_country = getattr(current_user, 'country', None)
    
    # Super admin (administrateur, no country restriction) → sees ALL users (all roles)
    # Admin with country → sees judiciaire + policier + agent_impot
    # Judiciaire → sees policier + agent_impot
    # Agent_impot → sees other agent_impot only (if needed)
    
    if current_role == 'administrateur':
        if not current_country:
            # Super admin: show all users (all roles)
            target_roles = ['administrateur', 'judiciaire', 'policier', 'agent_impot', 'dgrtr']
        else:
            # Regular admin: show judiciaire + policier + agent_impot + dgrtr users
            target_roles = ['judiciaire', 'policier', 'agent_impot', 'dgrtr']
    elif current_role == 'judiciaire':
        # Judiciaire: show policier + agent_impot users
        target_roles = ['policier', 'agent_impot']
    else:
        # Other roles cannot access this page (already filtered by roles_required)
        return jsonify([])
    
    # Query users with target roles
    users = User.query.filter(User.role.in_(target_roles)).order_by(User.created_at.desc()).all()
    out = []
    for u in users:
        out.append({
            'id': u.id,
            'username': u.username,
            'role': getattr(u, 'role', 'policier'),
            'full_name': getattr(u, 'full_name', '') or '',
            'email': getattr(u, 'email', '') or '',
            'phone': getattr(u, 'phone', '') or '',
            'country': getattr(u, 'country', '') or '',
            'region': getattr(u, 'region', '') or '',
            'dgrtr_type': getattr(u, 'dgrtr_type', '') or '',
            'is_active': bool(getattr(u, 'is_active', True)),
            'web_access_enabled': bool(getattr(u, 'web_access_enabled', True)),
            'created_at': u.created_at.strftime('%Y-%m-%d %H:%M')
        })
    return jsonify(out)


@main_bp.route('/api/users/create', methods=['POST'])
@roles_required('administrateur', 'dgrtr')
def api_users_create():
    data = request.get_json() or {}
    username = data.get('username')
    password = data.get('password')
    role = data.get('role') or 'policier'
    full_name = data.get('full_name')
    email = data.get('email')
    phone = data.get('phone')
    country = data.get('country')
    region = data.get('region')
    is_active = data.get('is_active', True)
    # dgrtr users: only DG can create dgrtr + judiciaire; others cannot create users
    if current_user.role == 'dgrtr':
        is_dg = getattr(current_user, 'dgrtr_type', None) == 'directeur_general'
        if not is_dg:
            return jsonify({'error': 'Accès refusé'}), 403
        if role not in ('dgrtr', 'judiciaire'):
            return jsonify({'error': 'Accès refusé'}), 403
    if not username or not password:
        return jsonify({'error':'username and password required'}), 400
    if User.query.filter_by(username=username).first():
        return jsonify({'error':'username already exists'}), 400
    u = User(username=username, role=role)
    u.full_name = full_name
    u.email = email
    u.phone = phone
    u.country = country
    u.region = region
    u.dgrtr_type = data.get('dgrtr_type') or None
    u.is_active = bool(is_active)
    u.web_access_enabled = bool(data.get('web_access_enabled', True))
    u.set_password(password)
    # if role is administrateur mark is_admin True for backwards compatibility
    if role == 'administrateur':
        u.is_admin = True
    db.session.add(u)
    db.session.commit()
    return jsonify({'ok': True, 'id': u.id})


@main_bp.route('/api/users/<int:user_id>/update', methods=['POST'])
@roles_required('administrateur', 'dgrtr')
def api_users_update(user_id):
    data = request.get_json() or {}
    u = User.query.get_or_404(user_id)
    # Only update allowed fields
    if 'username' in data and data.get('username'):
        # ensure uniqueness
        existing = User.query.filter(User.username == data.get('username'), User.id != u.id).first()
        if existing:
            return jsonify({'error': 'username already exists'}), 400
        u.username = data.get('username')
    if 'full_name' in data:
        u.full_name = data.get('full_name')
    if 'email' in data:
        u.email = data.get('email')
    if 'phone' in data:
        u.phone = data.get('phone')
    if 'country' in data:
        u.country = data.get('country')
    if 'region' in data:
        u.region = data.get('region')
    if 'role' in data:
        u.role = data.get('role')
        if u.role == 'administrateur':
            u.is_admin = True
        else:
            u.is_admin = False
    if 'is_active' in data:
        u.is_active = bool(data.get('is_active'))
    if 'web_access_enabled' in data:
        u.web_access_enabled = bool(data.get('web_access_enabled'))
    if 'dgrtr_type' in data:
        u.dgrtr_type = data.get('dgrtr_type') or None
    if 'password' in data and data.get('password'):
        u.set_password(data.get('password'))

    db.session.commit()
    return jsonify({'ok': True})


@main_bp.route('/api/users/<int:user_id>/delete', methods=['POST'])
@roles_required('administrateur', 'dgrtr')
def api_users_delete(user_id):
    if current_user.id == user_id:
        return jsonify({'error':'cannot delete yourself'}), 400
    u = User.query.get_or_404(user_id)
    if current_user.role == 'dgrtr' and u.role not in ('dgrtr', 'judiciaire'):
        return jsonify({'error': 'Accès refusé'}), 403
    if u.role == 'administrateur' and User.query.filter_by(role='administrateur').count() <= 1:
        return jsonify({'error': 'Impossible de supprimer le dernier administrateur.'}), 400
    
    from app.models import PhoneUsage, UserHistory
    PhoneUsage.query.filter_by(user_id=user_id).delete()
    UserHistory.query.filter_by(user_id=user_id).delete()

    db.session.delete(u)
    db.session.commit()
    return jsonify({'ok': True})


@main_bp.route('/api/users/<int:user_id>/history')
@roles_required('administrateur')
def api_users_history(user_id):
    """Get action history for a specific user (excluding administrators)"""
    u = User.query.get_or_404(user_id)
    
    # Don't show history for administrators (security)
    if u.role == 'administrateur':
        return jsonify({'error': 'Cannot view history for administrators'}), 403
    
    # Get user history, ordered by most recent first
    from app.models import UserHistory
    history_query = UserHistory.query.filter_by(user_id=user_id)

    day = request.args.get('day', type=str)
    if day:
        try:
            history_query = history_query.filter(func.date(UserHistory.created_at) == day)
        except Exception:
            return jsonify({'error': 'Invalid day format, expected YYYY-MM-DD'}), 400

    history = history_query.order_by(UserHistory.created_at.desc()).all()
    
    return jsonify([h.to_dict() for h in history])


@main_bp.route('/profile')
@login_required
def profile_page():
    return render_template('profile.html')


@main_bp.route('/api/users/me')
@login_required
def api_users_me():
    u = current_user
    return jsonify({
        'id': u.id,
        'username': u.username,
        'full_name': getattr(u, 'full_name', '') or '',
        'email': getattr(u, 'email', '') or '',
        'phone': getattr(u, 'phone', '') or '',
        'is_active': bool(getattr(u, 'is_active', True)),
        'role': getattr(u, 'role', '')
    })


@main_bp.route('/api/profile')
@jwt_required()
def api_profile():
    user_id = get_jwt_identity()
    u = User.query.get(int(user_id))
    if not u:
        return jsonify({'error': 'User not found'}), 404
    return jsonify({
        'id': u.id,
        'username': u.username,
        'full_name': getattr(u, 'full_name', '') or '',
        'email': getattr(u, 'email', '') or '',
        'phone': getattr(u, 'phone', '') or '',
        'country': getattr(u, 'country', '') or '',
        'region': getattr(u, 'region', '') or '',
        'is_active': bool(getattr(u, 'is_active', True)),
        'role': getattr(u, 'role', '')
    })


@main_bp.route('/api/profile/update', methods=['POST'])
@jwt_required()
def api_profile_update():
    user_id = get_jwt_identity()
    u = User.query.get(int(user_id))
    if not u:
        return jsonify({'error':'user not found'}), 404
    data = request.get_json() or {}
    u.full_name = data.get('full_name')
    u.email = data.get('email')
    u.phone = data.get('phone')
    # only admin can toggle is_active for themselves? allow for now
    if 'is_active' in data:
        u.is_active = bool(data.get('is_active'))
    db.session.commit()
    return jsonify({'ok': True})


@main_bp.route('/api/profile/change-password', methods=['POST'])
@jwt_required()
def api_profile_change_password():
    user_id = get_jwt_identity()
    u = User.query.get(int(user_id))
    if not u:
        return jsonify({'error':'user not found'}), 404
    data = request.get_json() or {}
    current_password = data.get('current_password')
    new_password = data.get('new_password')
    if not current_password or not new_password:
        return jsonify({'error':'current and new password required'}), 400
    if not u.check_password(current_password):
        return jsonify({'error':'current password incorrect'}), 400
    u.set_password(new_password)
    db.session.commit()
    return jsonify({'ok': True})


@main_bp.route('/api/users/profile', methods=['POST'])
@login_required
def api_users_profile_update():
    data = request.get_json() or {}
    u = User.query.get(current_user.id)
    if not u:
        return jsonify({'error':'user not found'}), 404
    u.full_name = data.get('full_name')
    u.email = data.get('email')
    u.phone = data.get('phone')
    # only admin can toggle is_active for themselves? allow for now
    if 'is_active' in data:
        u.is_active = bool(data.get('is_active'))
    db.session.commit()
    return jsonify({'ok': True})


@main_bp.route('/api/users/profile/password', methods=['POST'])
@login_required
def api_users_profile_password():
    data = request.get_json() or {}
    current_password = data.get('current_password')
    new_password = data.get('new_password')
    if not current_password or not new_password:
        return jsonify({'error':'current and new password required'}), 400
    u = User.query.get(current_user.id)
    if not u.check_password(current_password):
        return jsonify({'error':'current password incorrect'}), 400
    u.set_password(new_password)
    db.session.commit()
    return jsonify({'ok': True})


@main_bp.route('/track/<token>/qrcode')
def public_track_qrcode(token):
    """Générer un QR sécurisé pour le token (accessible seulement aux utilisateurs connectés)"""
    if not current_user.is_authenticated:
        abort(403)
    vehicle = Vehicle.query.filter_by(track_token=token).first_or_404()
    if vehicle.qr_pending_approval:
        abort(403)
    # point the QR to the public tracking page itself
    track_url = vehicle.license_plate
    qr = qrcode.QRCode(box_size=6, border=2)
    qr.add_data(track_url)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    buf.seek(0)
    return send_file(buf, mimetype='image/png')


@main_bp.route('/track/<token>/qrcode/pdf')
def public_track_qrcode_pdf(token):
    """Télécharger QR code en PDF avec numéro d'immatriculation et texte descriptif"""
    if not current_user.is_authenticated:
        abort(403)
    
    vehicle = Vehicle.query.filter_by(track_token=token).first_or_404()

    if vehicle.qr_pending_approval:
        abort(403)

    if not REPORTLAB_AVAILABLE:
        return jsonify({'error': 'PDF generation not available'}), 500
    
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib import colors
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer, Image as RLImage
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import cm
        from reportlab.lib.enums import TA_CENTER


        # Générer QR code avec numéro d'immatriculation intégré
        _island_codes2 = {'Grande Comore': 'NG', 'Anjouan': 'ND', 'Moheli': 'MW'}
        _icode2 = _island_codes2.get(vehicle.owner_island or '', '')
        qr_img = _make_qr_with_plate(vehicle.license_plate, vehicle.license_plate, island_code=_icode2)
        qr_buf = io.BytesIO()
        qr_img.save(qr_buf, format='PNG')
        qr_buf.seek(0)

        # Générer le PDF avec format petit (carte autocollante 10x10cm)
        pdf_buf = io.BytesIO()
        card_size = (10*cm, 10*cm)  # Petit format pour autocollant parebrise
        doc = SimpleDocTemplate(pdf_buf, pagesize=card_size, topMargin=0.2*cm, bottomMargin=0.2*cm, leftMargin=0.2*cm, rightMargin=0.2*cm)
        styles = getSampleStyleSheet()
        elems = []
        
        # QR Code image (plus grand)
        qr_image = RLImage(qr_buf, width=6.5*cm, height=6.5*cm)
        
        # Créer une table pour centrer l'image
        qr_table = Table([[qr_image]])
        qr_table.setStyle(TableStyle([
            ('ALIGN', (0, 0), (0, 0), 'CENTER'),
            ('VALIGN', (0, 0), (0, 0), 'MIDDLE'),
        ]))
        elems.append(qr_table)
        elems.append(Spacer(1, 0.05*cm))
        
        # Numéro d'immatriculation
        license_plate_style = ParagraphStyle(
            'LicensePlate',
            parent=styles['Normal'],
            fontSize=14,
            textColor=colors.HexColor('#003366'),
            alignment=TA_CENTER,
            fontName='Helvetica-Bold',
            spaceAfter=0.15*cm
        )
        elems.append(Paragraph(f'<b>{vehicle.license_plate}</b>', license_plate_style))
        
        # Espace supplémentaire avant le texte descriptif
        elems.append(Spacer(1, 0.05*cm))
        
        # Texte descriptif "votre identifiant numérique"
        subtitle_style = ParagraphStyle(
            'Subtitle',
            parent=styles['Normal'],
            fontSize=9,
            textColor=colors.HexColor('#0066CC'),
            alignment=TA_CENTER,
            fontName='Helvetica-Oblique',
            spaceAfter=0
        )
        # ── Nouveau design : bandeau bleu + QR grand + footer ──────────────────
        footer_style = ParagraphStyle(
            'QRFooter', parent=styles['Normal'],
            fontSize=7, textColor=colors.HexColor('#555555'),
            alignment=TA_CENTER, fontName='Helvetica-Oblique', leading=9,
        )

        qr_big = RLImage(qr_buf, width=8.0*cm, height=8.0*cm)
        qr_band = Table([[qr_big]], colWidths=[9.2*cm], rowHeights=[8.28*cm])
        qr_band.setStyle(TableStyle([
            ('ALIGN',         (0,0), (-1,-1), 'CENTER'),
            ('VALIGN',        (0,0), (-1,-1), 'MIDDLE'),
            ('BACKGROUND',    (0,0), (-1,-1), colors.white),
            ('TOPPADDING',    (0,0), (-1,-1), 4),
            ('BOTTOMPADDING', (0,0), (-1,-1), 2),
        ]))

        footer_band = Table(
            [[Paragraph('Brigade Mobile — Comores', footer_style)]],
            colWidths=[9.2*cm], rowHeights=[0.46*cm]
        )
        footer_band.setStyle(TableStyle([
            ('BACKGROUND',    (0,0), (-1,-1), colors.HexColor('#eef2ff')),
            ('TOPPADDING',    (0,0), (-1,-1), 3),
            ('BOTTOMPADDING', (0,0), (-1,-1), 3),
        ]))

        card = Table(
            [[qr_band], [footer_band]],
            colWidths=[9.2*cm],
            rowHeights=[8.28*cm, 0.46*cm],
        )
        card.setStyle(TableStyle([
            ('BOX',           (0,0), (-1,-1), 1.5, colors.HexColor('#003399')),
            ('NOSPLIT',       (0,0), (-1,-1)),
            ('TOPPADDING',    (0,0), (-1,-1), 0),
            ('BOTTOMPADDING', (0,0), (-1,-1), 0),
            ('LEFTPADDING',   (0,0), (-1,-1), 0),
            ('RIGHTPADDING',  (0,0), (-1,-1), 0),
        ]))

        doc.build([card])
        pdf_buf.seek(0)

        return send_file(pdf_buf, mimetype='application/pdf', download_name=f'qrcode_{vehicle.track_token[:8]}.pdf')
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@vehicle_bp.route('/<int:vehicle_id>', methods=['PUT'])
@login_required
def update_vehicle(vehicle_id):
    from app.models import VehicleHistory
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    check_island_access(vehicle.owner_island)
    if getattr(current_user, 'role', None) == 'judiciaire':
        return jsonify({
            'error': "Les judiciaires ne peuvent plus modifier un véhicule directement. "
                     "Utilisez « Proposer une modification » — le directeur régional doit valider le changement."
        }), 403
    data = request.get_json() or request.form

    tracked_fields = [
        'license_plate', 'owner_name', 'owner_phone', 'owner_island',
        'vehicle_type', 'fuel_type', 'usage_type', 'color', 'status', 'make', 'model',
        'year', 'vin', 'owner_address', 'registration_expiry',
        'insurance_company', 'insurance_expiry', 'vignette_expiry', 'fiscal_class', 'cv_class', 'notes'
    ]
    old_values = {field: getattr(vehicle, field) for field in tracked_fields}

    insurance_fields_requested = any(field in data for field in ['insurance_company', 'insurance_expiry'])
    if isinstance(current_user, InsuranceAccount) and insurance_fields_requested and vehicle_has_unpaid_fines(vehicle.id):
        return jsonify({'error': "Ce véhicule a une amende non payée. Vous devez d'abord la régler avant de modifier l'assurance."}), 400

    # Prevent insurance accounts from modifying insurance dates when vehicle is inactive or QR code expired
    if isinstance(current_user, InsuranceAccount) and insurance_fields_requested:
        try:
            qr_expired = vehicle.is_qr_code_expired()
        except Exception:
            qr_expired = False
        if vehicle.status == 'inactive' or qr_expired:
            return jsonify({'error': "Impossible de modifier l'assurance: le véhicule est inactif ou le QR code est expiré."}), 400
        # Block modification when the current insurance is still active
        if vehicle.insurance_expiry:
            ins_exp = ensure_comoros(vehicle.insurance_expiry)
            if ins_exp > now_comoros():
                return jsonify({'error': "Impossible de modifier l'assurance: l'assurance actuelle est encore active jusqu'au "
                                         + ins_exp.strftime('%d/%m/%Y') + "."}), 400
        # Insurance agencies can only add/renew insurance on a vehicle that has
        # a currently valid technical inspection.
        vt_message = get_vehicle_technical_inspection_block_message(vehicle)
        if vt_message:
            return jsonify({'error': vt_message}), 400

    # Tax agents can renew vignette only when vehicle QR code is active.
    vignette_update_requested = 'vignette_expiry' in data
    if getattr(current_user, 'role', None) == 'agent_impot' and vignette_update_requested:
        try:
            qr_expired = vehicle.is_qr_code_expired()
        except Exception:
            qr_expired = False
        if qr_expired:
            return jsonify({'error': 'Impossible de renouveler la vignette: le QR code du véhicule est expiré. Activez d\'abord le QR code.'}), 400
        if not getattr(vehicle, 'vignette_payment_approved', False):
            return jsonify({'error': 'Impossible de renouveler la vignette: le paiement Mobile Money doit être approuvé d\'abord.'}), 400
    
    owner_phone = (data.get('owner_phone') or '').strip()
    if 'owner_phone' in data and not owner_phone:
        return jsonify({'error': 'owner_phone requis'}), 400

    # Mettre à jour les champs autorisés
    date_fields = ['registration_expiry', 'insurance_expiry', 'vignette_expiry']
    for field in ['license_plate', 'owner_name', 'owner_phone', 'owner_island', 'vehicle_type', 'fuel_type', 'usage_type', 'color', 'status', 'make', 'model', 'year', 'vin', 'owner_address', 'registration_expiry', 'insurance_company', 'insurance_expiry', 'vignette_expiry', 'fiscal_class', 'cv_class', 'notes', 'work_zone']:
        if field in data and data.get(field) is not None:
            # Handle empty strings for date fields - set to None instead
            if field in date_fields and data.get(field) == '':
                setattr(vehicle, field, None)
            else:
                setattr(vehicle, field, data.get(field))

    if 'nombre_chevaux' in data:
        raw_nombre_chevaux = data.get('nombre_chevaux')
        try:
            vehicle.nombre_chevaux = int(raw_nombre_chevaux) if raw_nombre_chevaux not in (None, '') else None
        except (ValueError, TypeError):
            pass

    # parse registration_expiry if present
    if 'registration_expiry' in data and data.get('registration_expiry'):
        try:
            vehicle.registration_expiry = datetime.fromisoformat(data.get('registration_expiry'))
        except Exception:
            pass
    # parse insurance_expiry if present
    if 'insurance_expiry' in data and data.get('insurance_expiry'):
        try:
            vehicle.insurance_expiry = datetime.fromisoformat(data.get('insurance_expiry'))
        except Exception:
            pass
    # parse vignette_expiry if present - Force to March 31st (Comores regulation)
    if 'vignette_expiry' in data and data.get('vignette_expiry'):
        # If client provided a reference date, compute the March 31st expiry for that date's year
        try:
            ref_dt = datetime.fromisoformat(data.get('vignette_expiry'))
            vehicle.vignette_expiry = get_vignette_expiry_date(ref_dt)
        except Exception:
            # Fallback to compute based on now if parsing fails
            vehicle.vignette_expiry = get_vignette_expiry_date(now_comoros())
    elif 'vignette_expiry' in data and data.get('vignette_expiry') == '':
        # Allow clearing vignette_expiry by sending empty string
        vehicle.vignette_expiry = None

    auto_paid_fines = []
    if getattr(current_user, 'role', None) == 'agent_impot' and vignette_update_requested:
        old_vignette_expiry = old_values.get('vignette_expiry')
        old_vignette_expiry_cmp = old_vignette_expiry.replace(tzinfo=None) if isinstance(old_vignette_expiry, datetime) else None
        now_cmp = now_comoros().replace(tzinfo=None)
        was_vignette_expired = bool(old_vignette_expiry_cmp and old_vignette_expiry_cmp < now_cmp)
        if was_vignette_expired:
            payer_name = current_user.username if (current_user and getattr(current_user, 'is_authenticated', False)) else 'agent_impot'
            unpaid_fines = Fine.query.filter_by(vehicle_id=vehicle.id, paid=False).order_by(Fine.issued_at.asc()).all()
            auto_paid_fines_amount = sum(float(f.amount or 0) for f in unpaid_fines)
            for fine in unpaid_fines:
                _apply_fine_payment(
                    fine,
                    payer_name,
                    'Paiement automatique lors du renouvellement de vignette par agent d\'impôt'
                )
                auto_paid_fines.append(fine)
            if auto_paid_fines_amount > 0:
                vehicle.vignette_last_paid_fines_amount = auto_paid_fines_amount
        vehicle.vignette_payment_approved = False
        vehicle.vignette_payment_approved_at = None
        vehicle.vignette_payment_approved_by = None
        vehicle.vignette_payment_method = None
    
    def _normalize_for_compare(value):
        if isinstance(value, datetime):
            return value.replace(tzinfo=None)
        if isinstance(value, str):
            return value.strip()
        return value

    def _is_blank(value):
        return value is None or (isinstance(value, str) and value.strip() == '')

    def _display_value(field_name, value):
        if value is None or value == '':
            return '—'
        if field_name in ['registration_expiry', 'insurance_expiry', 'vignette_expiry'] and isinstance(value, datetime):
            return value.strftime('%d/%m/%Y')
        if field_name == 'status':
            status_labels = {'active': 'Actif', 'inactive': 'Inactif', 'suspended': 'Suspendu'}
            return status_labels.get(value, value)
        return str(value)

    field_labels = {
        'license_plate': 'Immatriculation',
        'owner_name': 'Propriétaire',
        'owner_phone': 'Téléphone propriétaire',
        'owner_island': 'Île',
        'vehicle_type': 'Type de véhicule',
        'fuel_type': 'Carburant',
        'usage_type': 'Type d\'usage',
        'color': 'Couleur',
        'status': 'Statut',
        'make': 'Marque',
        'model': 'Modèle',
        'year': 'Année',
        'vin': 'VIN',
        'owner_address': 'Adresse propriétaire',
        'registration_expiry': 'Expiration vignette',
        'insurance_company': 'Compagnie d\'assurance',
        'insurance_expiry': 'Expiration assurance',
        'vignette_expiry': 'Expiration vignette automobile',
        'notes': 'Notes'
    }

    try:
        officer = current_user.username if (current_user and getattr(current_user, 'is_authenticated', False)) else 'Système'
    except Exception:
        officer = 'Système'

    for field in tracked_fields:
        old_value = old_values.get(field)
        new_value = getattr(vehicle, field)
        if _is_blank(old_value) and _is_blank(new_value):
            continue
        if _normalize_for_compare(old_value) == _normalize_for_compare(new_value):
            continue

        label = field_labels.get(field, field)
        hist = VehicleHistory(
            vehicle_id=vehicle.id,
            action=f"Mise à jour: {label}",
            officer=officer,
            notes=f"Ancien: {_display_value(field, old_value)} → Nouveau: {_display_value(field, new_value)}"
        )
        db.session.add(hist)
    
    # Auto-assign/reassign to insurance account if insurance_company changed
    if 'insurance_company' in data:
        insurance_company = data.get('insurance_company')
        if insurance_company and insurance_company.strip() and insurance_company != 'Autre':
            try:
                # Remove old assignments for this vehicle
                VehicleInsuranceAssignment.query.filter_by(vehicle_id=vehicle.id).delete()
                
                # Find the insurance by company name
                insurance = Insurance.query.filter_by(company_name=insurance_company).first()
                if insurance and insurance.accounts:
                    # Use the first account for this insurance
                    account = insurance.accounts[0]
                    assignment = VehicleInsuranceAssignment(
                        vehicle_id=vehicle.id,
                        insurance_account_id=account.id,
                        assigned_by='system',
                        notes='Auto-assigned on vehicle update'
                    )
                    db.session.add(assignment)
            except Exception as e:
                # Log but don't fail vehicle update if assignment fails
                print(f"Warning: Could not auto-assign vehicle to insurance account: {e}")
    
    db.session.commit()

    if 'owner_phone' in data or 'owner_name' in data:
        _sync_vehicle_owner_link(vehicle)
    
    # Log action in user history
    try:
        from app.models import UserHistory
        # Build a summary of changes
        changes = []
        for field in tracked_fields:
            old_value = old_values.get(field)
            new_value = getattr(vehicle, field)
            if _normalize_for_compare(old_value) != _normalize_for_compare(new_value):
                label = field_labels.get(field, field)
                changes.append(label)
        
        if changes:
            user_history = UserHistory(
                user_id=current_user.id,
                action='Véhicule modifié',
                details=f'Véhicule {vehicle.license_plate}: {" | ".join(changes[:3])}' + (f' + {len(changes)-3} autres' if len(changes) > 3 else '') + (f' | {len(auto_paid_fines)} amende(s) payée(s) automatiquement' if auto_paid_fines else '')
            )
            db.session.add(user_history)
            db.session.commit()
    except Exception as e:
        print(f'Error logging vehicle update: {e}')
    
    return jsonify(vehicle.to_dict())


# ─────────────────────────────────────────────────────────────
#  Demandes de modification de véhicule (judiciaire → directeur régional)
# ─────────────────────────────────────────────────────────────

VEHICLE_EDIT_REQUEST_FIELDS = [
    'owner_name', 'owner_phone', 'owner_address', 'owner_island',
    'vehicle_type', 'fuel_type', 'usage_type', 'color', 'make', 'model', 'year', 'vin',
    'fiscal_class', 'cv_class', 'nombre_chevaux', 'insurance_company', 'work_zone', 'notes',
]

VEHICLE_EDIT_REQUEST_FIELD_LABELS = {
    'owner_name': 'Propriétaire', 'owner_phone': 'Téléphone propriétaire',
    'owner_address': 'Adresse propriétaire', 'owner_island': 'Île',
    'vehicle_type': 'Type de véhicule', 'fuel_type': 'Carburant', 'usage_type': "Type d'usage",
    'color': 'Couleur', 'make': 'Marque', 'model': 'Modèle', 'year': 'Année', 'vin': 'VIN',
    'fiscal_class': 'Classe fiscale', 'cv_class': 'Classe CV', 'nombre_chevaux': 'Nombre de chevaux',
    'insurance_company': "Compagnie d'assurance", 'work_zone': 'Zone de travail', 'notes': 'Notes',
}


def _is_dr_or_dg():
    """directeur_regional only (dgrtr) — the only dgrtr type that may approve vehicle edit requests."""
    return getattr(current_user, 'role', None) == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional'


@vehicle_bp.route('/<int:vehicle_id>/edit-requests', methods=['POST'])
@login_required
def create_vehicle_edit_request(vehicle_id):
    from app.models import VehicleEditRequest
    if current_user.role != 'judiciaire':
        return jsonify({'error': 'Réservé aux judiciaires'}), 403
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    check_island_access(vehicle.owner_island)

    existing = VehicleEditRequest.query.filter_by(vehicle_id=vehicle_id, status='pending').first()
    if existing:
        return jsonify({'error': 'Une demande est déjà en attente pour ce véhicule.'}), 400

    data = request.get_json() or {}
    changes = {}
    old_values = {}
    for field in VEHICLE_EDIT_REQUEST_FIELDS:
        if field not in data:
            continue
        new_val = data.get(field)
        new_val = new_val.strip() if isinstance(new_val, str) else new_val
        old_val = getattr(vehicle, field)
        if str(new_val or '') != str(old_val or ''):
            changes[field] = new_val
            old_values[field] = old_val

    if not changes:
        return jsonify({'error': 'Aucune modification détectée.'}), 400

    req = VehicleEditRequest(
        vehicle_id=vehicle_id,
        proposed_changes=json.dumps(changes),
        old_values=json.dumps(old_values),
        requested_by=current_user.username,
    )
    db.session.add(req)
    db.session.commit()
    return jsonify(req.to_dict()), 201


@main_bp.route('/api/vehicle-edit-requests', methods=['GET'])
@login_required
def list_vehicle_edit_requests():
    from app.models import VehicleEditRequest
    role = current_user.role

    if role == 'judiciaire':
        query = VehicleEditRequest.query.filter_by(requested_by=current_user.username)
    elif role == 'administrateur' or _is_dr_or_dg():
        query = VehicleEditRequest.query
        if role == 'dgrtr' and current_user.dgrtr_type == 'directeur_regional' and current_user.country:
            query = query.join(Vehicle).filter(Vehicle.owner_island == current_user.country)
    else:
        return jsonify({'error': 'Accès refusé'}), 403

    status_filter = request.args.get('status')
    if status_filter:
        query = query.filter(VehicleEditRequest.status == status_filter)

    reqs = query.order_by(VehicleEditRequest.requested_at.desc()).all()
    return jsonify([r.to_dict() for r in reqs])


@main_bp.route('/api/vehicle-edit-requests/count-pending', methods=['GET'])
@login_required
def count_pending_vehicle_edit_requests():
    from app.models import VehicleEditRequest
    role = current_user.role

    if role == 'judiciaire':
        query = VehicleEditRequest.query.filter_by(requested_by=current_user.username, status='pending')
    elif role == 'administrateur' or _is_dr_or_dg():
        query = VehicleEditRequest.query.filter_by(status='pending')
        if role == 'dgrtr' and current_user.dgrtr_type == 'directeur_regional' and current_user.country:
            query = query.join(Vehicle).filter(Vehicle.owner_island == current_user.country)
    else:
        return jsonify({'pending_count': 0})

    return jsonify({'pending_count': query.count()})


@main_bp.route('/api/vehicle-edit-requests/<int:req_id>/approve', methods=['POST'])
@login_required
def approve_vehicle_edit_request(req_id):
    from app.models import VehicleEditRequest, VehicleHistory
    if not (current_user.role == 'administrateur' or _is_dr_or_dg()):
        return jsonify({'error': 'Accès refusé'}), 403
    req = VehicleEditRequest.query.get_or_404(req_id)
    if req.status != 'pending':
        return jsonify({'error': "Cette demande n'est plus en attente."}), 400
    vehicle = req.vehicle
    if current_user.role == 'dgrtr' and current_user.dgrtr_type == 'directeur_regional' and current_user.country:
        if vehicle.owner_island != current_user.country:
            return jsonify({'error': 'Accès refusé'}), 403

    changes = json.loads(req.proposed_changes)
    old_values = json.loads(req.old_values)
    for field, value in changes.items():
        setattr(vehicle, field, value)
    vehicle.updated_at = now_comoros()

    req.status = 'approved'
    req.reviewed_by = current_user.username
    req.reviewed_at = now_comoros()

    for field, new_value in changes.items():
        label = VEHICLE_EDIT_REQUEST_FIELD_LABELS.get(field, field)
        old_value = old_values.get(field)
        db.session.add(VehicleHistory(
            vehicle_id=vehicle.id,
            action=f"Mise à jour: {label}",
            officer=current_user.username,
            notes=f"Ancien: {old_value or '—'} → Nouveau: {new_value or '—'} (demande de {req.requested_by}, validée par {current_user.username})"
        ))
    db.session.commit()
    return jsonify(req.to_dict())


@main_bp.route('/api/vehicle-edit-requests/<int:req_id>/reject', methods=['POST'])
@login_required
def reject_vehicle_edit_request(req_id):
    from app.models import VehicleEditRequest
    if not (current_user.role == 'administrateur' or _is_dr_or_dg()):
        return jsonify({'error': 'Accès refusé'}), 403
    req = VehicleEditRequest.query.get_or_404(req_id)
    if req.status != 'pending':
        return jsonify({'error': "Cette demande n'est plus en attente."}), 400
    vehicle = req.vehicle
    if current_user.role == 'dgrtr' and current_user.dgrtr_type == 'directeur_regional' and current_user.country:
        if vehicle.owner_island != current_user.country:
            return jsonify({'error': 'Accès refusé'}), 403

    data = request.get_json(silent=True) or {}
    req.status = 'rejected'
    req.reviewed_by = current_user.username
    req.reviewed_at = now_comoros()
    req.review_comment = (data.get('comment') or '').strip()
    db.session.commit()
    return jsonify(req.to_dict())


@main_bp.route('/dgrtr/demandes-modification')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def dgrtr_vehicle_edit_requests_page():
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) != 'directeur_regional':
        abort(403)
    return render_template('dgrtr_vehicle_edit_requests.html')


# ─────────────────────────────────────────────────────────────
#  Visite Technique (judiciaire → directeur régional)
# ─────────────────────────────────────────────────────────────

def _is_visite_technique_reviewer():
    """directeur_regional only (dgrtr) — the only role that may validate/reject technical inspections."""
    return getattr(current_user, 'role', None) == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional'


def _can_view_visite_technique():
    """administrateur and dgrtr (directeur_regional only) can view the page; judiciaire is handled separately."""
    return current_user.role == 'administrateur' or (
        current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional'
    )


@main_bp.route('/api/technical-inspection-inspectors', methods=['GET'])
@login_required
def list_technical_inspection_inspectors():
    """Judiciaire (to pick one on the report form) and administrateur/DR/DG (management) may list."""
    from app.models import TechnicalInspectionInspector
    if not (current_user.role == 'judiciaire' or _can_view_visite_technique()):
        return jsonify({'error': 'Accès refusé'}), 403
    query = TechnicalInspectionInspector.query
    if not (request.args.get('all') == '1' and _is_visite_technique_reviewer()):
        query = query.filter_by(active=True)
    inspectors = query.order_by(TechnicalInspectionInspector.name.asc()).all()
    return jsonify([i.to_dict() for i in inspectors])


@main_bp.route('/api/technical-inspection-inspectors', methods=['POST'])
@login_required
def create_technical_inspection_inspector():
    """directeur_regional only — registers an inspector who performs physical/visual checks."""
    from app.models import TechnicalInspectionInspector
    if not _is_visite_technique_reviewer():
        return jsonify({'error': 'Réservé au directeur régional'}), 403
    data = request.get_json() or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'Le nom est requis.'}), 400
    inspector = TechnicalInspectionInspector(
        name=name,
        phone=(data.get('phone') or '').strip() or None,
        created_by=current_user.username,
    )
    db.session.add(inspector)
    db.session.commit()
    return jsonify(inspector.to_dict()), 201


@main_bp.route('/api/technical-inspection-inspectors/<int:inspector_id>/toggle', methods=['POST'])
@login_required
def toggle_technical_inspection_inspector(inspector_id):
    """directeur_regional only — activate/deactivate an inspector (hidden from the report dropdown when inactive)."""
    from app.models import TechnicalInspectionInspector
    if not _is_visite_technique_reviewer():
        return jsonify({'error': 'Réservé au directeur régional'}), 403
    inspector = TechnicalInspectionInspector.query.get_or_404(inspector_id)
    inspector.active = not inspector.active
    db.session.commit()
    return jsonify(inspector.to_dict())


@vehicle_bp.route('/<int:vehicle_id>/technical-inspections', methods=['POST'])
@login_required
def create_technical_inspection(vehicle_id):
    from app.models import TechnicalInspection, TECHNICAL_INSPECTION_ITEMS
    if current_user.role != 'judiciaire':
        return jsonify({'error': 'Réservé aux judiciaires'}), 403
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    check_island_access(vehicle.owner_island)

    existing = TechnicalInspection.query.filter_by(vehicle_id=vehicle_id, status='pending').first()
    if existing:
        return jsonify({'error': 'Une visite technique est déjà en attente de validation pour ce véhicule.'}), 400

    data = request.get_json() or {}
    raw_checklist = data.get('checklist') or {}
    valid_keys = {k for k, _ in TECHNICAL_INSPECTION_ITEMS}
    checklist = {k: v for k, v in raw_checklist.items() if k in valid_keys and v in ('conforme', 'non_conforme')}

    if len(checklist) != len(valid_keys):
        return jsonify({'error': 'Veuillez renseigner tous les points de contrôle.'}), 400

    inspector_name = (data.get('inspector_name') or '').strip()
    if not inspector_name:
        return jsonify({'error': "Veuillez sélectionner l'inspecteur ayant effectué la vérification physique et visuelle."}), 400

    from app.models import TechnicalInspectionDraft
    draft = TechnicalInspectionDraft.query.filter_by(vehicle_id=vehicle_id).first()
    if not draft or draft.payment_status != 'paid':
        return jsonify({'error': "Le paiement de la visite technique doit être effectué avant de soumettre le rapport."}), 400

    insp = TechnicalInspection(
        vehicle_id=vehicle_id,
        checklist=json.dumps(checklist),
        observations=(data.get('observations') or '').strip(),
        inspector_name=inspector_name,
        inspected_by=current_user.username,
        payment_status=draft.payment_status,
        price_kmf=draft.price_kmf,
        duration_months=draft.duration_months,
        payment_channel=draft.payment_channel,
        paid_by=draft.paid_by,
        paid_at=draft.paid_at,
    )
    db.session.add(insp)

    # A fresh technical inspection re-checks every element, so any earlier
    # "avertissement" (element found damaged after a previous inspection) is
    # now superseded — resolve them for this vehicle (kept as history, not deleted).
    from app.models import VehicleWarning
    for w in VehicleWarning.query.filter_by(vehicle_id=vehicle_id, resolved_at=None).all():
        w.resolved_by = f'Nouvelle visite technique ({current_user.username})'
        w.resolved_at = now_comoros()

    TechnicalInspectionDraft.query.filter_by(vehicle_id=vehicle_id).delete()

    db.session.commit()
    return jsonify(insp.to_dict()), 201


@main_bp.route('/api/vehicles/<int:vehicle_id>/technical-inspection-draft', methods=['GET'])
@login_required
def get_technical_inspection_draft(vehicle_id):
    """Whether the physical/visual verification sheet was already printed for this
    vehicle (step 1 done) — used to resume the report directly at the checklist step."""
    from app.models import TechnicalInspectionDraft
    if current_user.role != 'judiciaire':
        return jsonify({'error': 'Réservé aux judiciaires'}), 403
    draft = TechnicalInspectionDraft.query.filter_by(vehicle_id=vehicle_id).first()
    return jsonify(draft.to_dict() if draft else None)


def _free_reinspection_source(vehicle_id):
    """If the vehicle's most recent technical inspection was rejected, was paid, and
    was reviewed within the last month, the next visit is free (already paid for).
    Returns that TechnicalInspection, or None."""
    from app.models import TechnicalInspection
    from dateutil.relativedelta import relativedelta
    last = (TechnicalInspection.query
            .filter_by(vehicle_id=vehicle_id)
            .order_by(TechnicalInspection.inspected_at.desc())
            .first())
    if not last or last.status != 'rejected' or last.payment_status != 'paid' or not last.reviewed_at:
        return None
    if last.reviewed_at < now_comoros().replace(tzinfo=None) - relativedelta(months=1):
        return None
    return last


def _appointment_prepaid_source(vehicle_id):
    """If the citizen already paid for their appointment in-app at booking time,
    and no report has been created since that payment, the upcoming visit is
    already paid for. Returns that TechnicalInspectionAppointment, or None."""
    from app.models import TechnicalInspectionAppointment, TechnicalInspection
    appt = (TechnicalInspectionAppointment.query
            .filter_by(vehicle_id=vehicle_id, status='confirmed')
            .filter(TechnicalInspectionAppointment.paid_at.isnot(None))
            .order_by(TechnicalInspectionAppointment.paid_at.desc())
            .first())
    if not appt:
        return None
    already_used = TechnicalInspection.query.filter(
        TechnicalInspection.vehicle_id == vehicle_id,
        TechnicalInspection.inspected_at >= appt.paid_at
    ).first()
    if already_used:
        return None
    return appt


@main_bp.route('/api/vehicles/<int:vehicle_id>/technical-inspection-draft', methods=['POST'])
@login_required
def save_technical_inspection_draft(vehicle_id):
    """Called right after printing the verification sheet, so the chosen inspector
    and the fact printing is done survive if the judiciaire leaves and re-searches
    the vehicle later. Payment is now required at THIS stage — before the checklist
    step — unless the vehicle qualifies for a free re-visit (previous rejection,
    already paid, within the last month)."""
    from app.models import TechnicalInspectionDraft
    from app.mobile_pay import _get_technical_inspection_price
    if current_user.role != 'judiciaire':
        return jsonify({'error': 'Réservé aux judiciaires'}), 403
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    check_island_access(vehicle.owner_island)

    inspector_name = (request.get_json(silent=True) or {}).get('inspector_name', '').strip()
    if not inspector_name:
        return jsonify({'error': "Inspecteur requis."}), 400

    draft = TechnicalInspectionDraft.query.filter_by(vehicle_id=vehicle_id).first()
    if draft:
        draft.inspector_name = inspector_name
        draft.created_by = current_user.username
        draft.created_at = now_comoros()
    else:
        draft = TechnicalInspectionDraft(
            vehicle_id=vehicle_id,
            inspector_name=inspector_name,
            created_by=current_user.username,
        )
        free_source = _free_reinspection_source(vehicle_id)
        prepaid_appt = _appointment_prepaid_source(vehicle_id) if not free_source else None
        from app.mobile_pay import _get_technical_inspection_duration_months
        if free_source:
            from dateutil.relativedelta import relativedelta
            free_deadline = free_source.reviewed_at + relativedelta(months=1)
            draft.payment_status = 'paid'
            draft.payment_channel = 'free_reinspection'
            draft.price_kmf = 0
            draft.duration_months = _get_technical_inspection_duration_months(vehicle)
            draft.paid_by = (
                f"Revisite gratuite (rejet du {free_source.reviewed_at.strftime('%d/%m/%Y')}, "
                f"gratuite jusqu'au {free_deadline.strftime('%d/%m/%Y')})"
            )
            draft.paid_at = now_comoros()
        elif prepaid_appt:
            draft.payment_status = 'paid'
            draft.payment_channel = 'app_citoyen'
            draft.price_kmf = prepaid_appt.price_kmf
            draft.duration_months = prepaid_appt.duration_months
            draft.paid_by = "Payé à la prise de rendez-vous (App Citoyen)"
            draft.paid_at = prepaid_appt.paid_at
        else:
            draft.price_kmf = _get_technical_inspection_price(vehicle)
            draft.duration_months = _get_technical_inspection_duration_months(vehicle)
        db.session.add(draft)
    db.session.commit()
    return jsonify(draft.to_dict()), 201


@main_bp.route('/api/technical-inspections', methods=['GET'])
@login_required
def list_technical_inspections():
    from app.models import TechnicalInspection
    role = current_user.role

    if role == 'judiciaire':
        query = TechnicalInspection.query.filter_by(inspected_by=current_user.username)
    elif _can_view_visite_technique():
        query = TechnicalInspection.query
        if role == 'dgrtr' and current_user.dgrtr_type == 'directeur_regional' and current_user.country:
            query = query.join(Vehicle).filter(Vehicle.owner_island == current_user.country)
    else:
        return jsonify({'error': 'Accès refusé'}), 403

    # Auto-validated "Nouveau véhicule" inspections never went through a real
    # judiciaire/DR review — keep them out of this admin worklist entirely;
    # only SmartTech's own queue/print path handles those.
    query = query.filter(TechnicalInspection.auto_approved == False)

    status_filter = request.args.get('status')
    if status_filter:
        query = query.filter(TechnicalInspection.status == status_filter)

    inspections = query.order_by(TechnicalInspection.inspected_at.desc()).all()
    return jsonify([i.to_dict() for i in inspections])


@main_bp.route('/api/technical-inspections/count-pending', methods=['GET'])
@login_required
def count_pending_technical_inspections():
    from app.models import TechnicalInspection
    if not _is_visite_technique_reviewer():
        return jsonify({'pending_count': 0})
    query = TechnicalInspection.query.filter_by(status='pending')
    if current_user.country:
        query = query.join(Vehicle).filter(Vehicle.owner_island == current_user.country)
    return jsonify({'pending_count': query.count()})


@main_bp.route('/api/technical-inspections/<int:insp_id>/approve', methods=['POST'])
@login_required
def approve_technical_inspection(insp_id):
    from app.models import TechnicalInspection
    from dateutil.relativedelta import relativedelta
    if not _is_visite_technique_reviewer():
        return jsonify({'error': 'Accès refusé'}), 403
    insp = TechnicalInspection.query.get_or_404(insp_id)
    if insp.status != 'pending':
        return jsonify({'error': "Cette visite n'est plus en attente."}), 400
    vehicle = insp.vehicle
    if current_user.country and vehicle.owner_island != current_user.country:
        return jsonify({'error': 'Accès refusé'}), 403

    now = now_comoros()
    insp.status = 'approved'
    insp.reviewed_by = current_user.username
    insp.reviewed_at = now
    insp.issued_at = now
    insp.expiry_date = now.date() + relativedelta(months=insp.duration_months or 12)

    db.session.add(VehicleHistory(
        vehicle_id=vehicle.id,
        action='Visite technique validée',
        officer=current_user.username,
        notes=f"Visite réalisée par {insp.inspected_by}, validée par {current_user.username}. Attestation valable jusqu'au {insp.expiry_date.strftime('%d/%m/%Y')}."
    ))
    db.session.commit()
    return jsonify(insp.to_dict())


@main_bp.route('/api/technical-inspections/<int:insp_id>/reject', methods=['POST'])
@login_required
def reject_technical_inspection(insp_id):
    from app.models import TechnicalInspection, TechnicalInspectionAppointment
    if not _is_visite_technique_reviewer():
        return jsonify({'error': 'Accès refusé'}), 403
    insp = TechnicalInspection.query.get_or_404(insp_id)
    if insp.status != 'pending':
        return jsonify({'error': "Cette visite n'est plus en attente."}), 400
    vehicle = insp.vehicle
    if current_user.country and vehicle.owner_island != current_user.country:
        return jsonify({'error': 'Accès refusé'}), 403

    data = request.get_json(silent=True) or {}
    insp.status = 'rejected'
    insp.reviewed_by = current_user.username
    insp.reviewed_at = now_comoros()
    insp.review_comment = (data.get('comment') or '').strip()

    # Free up the appointment slot that led to this rejected visit, so the citizen app
    # shows the booking form again instead of a dead-end "confirmed" appointment.
    appointment = (TechnicalInspectionAppointment.query
                   .filter(TechnicalInspectionAppointment.vehicle_id == vehicle.id,
                           TechnicalInspectionAppointment.status == 'confirmed',
                           TechnicalInspectionAppointment.paid_at <= insp.inspected_at)
                   .order_by(TechnicalInspectionAppointment.paid_at.desc())
                   .first())
    if appointment:
        appointment.status = 'cancelled'
        appointment.cancelled_at = now_comoros()
        appointment.updated_at = now_comoros()

    db.session.commit()
    return jsonify(insp.to_dict())


@main_bp.route('/api/technical-inspection-appointments', methods=['GET'])
@login_required
def list_technical_inspection_appointments():
    from app.models import TechnicalInspectionAppointment, TechnicalInspection
    role = current_user.role

    if role == 'judiciaire':
        pass
    elif not _can_view_visite_technique():
        return jsonify({'error': 'Accès refusé'}), 403

    query = TechnicalInspectionAppointment.query.join(Vehicle)
    if role in ('judiciaire', 'dgrtr') and getattr(current_user, 'country', None):
        if role == 'judiciaire' or (role == 'dgrtr' and current_user.dgrtr_type == 'directeur_regional'):
            query = query.filter(Vehicle.owner_island == current_user.country)

    status_filter = request.args.get('status')
    if status_filter:
        query = query.filter(TechnicalInspectionAppointment.status == status_filter)
    else:
        # Unpaid (pending_payment) appointments aren't real bookings yet — only
        # show confirmed (paid) ones to the judiciaire/DR by default.
        query = query.filter(TechnicalInspectionAppointment.status == 'confirmed')

    q = request.args.get('q', '').strip()
    if q:
        like = f"%{q}%"
        query = query.filter(db.or_(Vehicle.license_plate.ilike(like), Vehicle.owner_name.ilike(like)))

    appointments = query.order_by(
        TechnicalInspectionAppointment.appointment_date.asc(),
        TechnicalInspectionAppointment.appointment_time.asc()
    ).all()

    # Once a judiciaire has actually submitted a technical-inspection report for this
    # vehicle (pending/approved/rejected) since the appointment was booked, it moves to
    # the other tabs — stop showing it as a pending "Prise de rendez-vous" entry.
    visible = []
    for appt in appointments:
        since = appt.paid_at or appt.created_at
        already_visited = TechnicalInspection.query.filter(
            TechnicalInspection.vehicle_id == appt.vehicle_id,
            TechnicalInspection.status.in_(['pending', 'approved', 'rejected']),
            TechnicalInspection.inspected_at >= since
        ).first()
        if not already_visited:
            visible.append(appt)

    return jsonify([a.to_dict() for a in visible])


@main_bp.route('/dgrtr/visite-technique')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def visite_technique_page():
    from app.models import TECHNICAL_INSPECTION_ITEMS
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) != 'directeur_regional':
        abort(403)
    return render_template('dgrtr_visite_technique.html',
                           checklist_items=TECHNICAL_INSPECTION_ITEMS,
                           is_reviewer=_is_visite_technique_reviewer(),
                           can_create=(current_user.role == 'judiciaire'))


@main_bp.route('/dgrtr/visite-technique/<int:insp_id>/print')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def visite_technique_print(insp_id):
    from app.models import TechnicalInspection, CarteGriseSetting, TECHNICAL_INSPECTION_ITEMS, TECHNICAL_INSPECTION_SCORE_MAX
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_regional', 'directeur_general'):
        abort(403)
    insp = TechnicalInspection.query.get_or_404(insp_id)
    if insp.status != 'approved':
        abort(403)
    if not insp.smarttech_print_validated:
        abort(403)
    if insp.payment_status != 'paid':
        abort(403)
    if insp.auto_approved:
        # Only SmartTech prints these (see visite_technique_print in smart_tech.py).
        abort(403)
    vehicle = insp.vehicle
    if current_user.role == 'judiciaire':
        check_island_access(vehicle.owner_island)
    elif current_user.role == 'dgrtr' and current_user.dgrtr_type == 'directeur_regional' and current_user.country:
        if vehicle.owner_island != current_user.country:
            abort(403)

    island = vehicle.owner_island or 'Grande Comore'
    cg_settings = CarteGriseSetting.get(island)

    vehicle_qr_data_uri = None
    if vehicle.track_token:
        try:
            import qrcode, io, base64 as _b64
            _qr = qrcode.QRCode(box_size=5, border=2)
            _qr.add_data(f'VEHICLE_TRACK:{vehicle.track_token}')
            _qr.make(fit=True)
            _img = _qr.make_image(fill_color='black', back_color='white')
            _buf = io.BytesIO()
            _img.save(_buf, format='PNG')
            vehicle_qr_data_uri = 'data:image/png;base64,' + _b64.b64encode(_buf.getvalue()).decode()
        except Exception:
            pass

    return render_template('dgrtr_visite_technique_print.html',
                           vehicle=vehicle, insp=insp,
                           cg_settings=cg_settings,
                           now_comoros=now_comoros,
                           checklist_items=TECHNICAL_INSPECTION_ITEMS,
                           checklist_result=json.loads(insp.checklist) if insp.checklist else {},
                           score_max=TECHNICAL_INSPECTION_SCORE_MAX,
                           vehicle_qr_data_uri=vehicle_qr_data_uri)


@main_bp.route('/dgrtr/visite-technique/<int:insp_id>/receipt')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def visite_technique_receipt(insp_id):
    """Payment receipt — available as soon as the visit is paid, even before
    SmartTech has validated printing of the attestation itself, and also for a
    rejected visit (the payment still covers the free re-visit within 1 month)."""
    from app.models import TechnicalInspection
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_regional', 'directeur_general'):
        abort(403)
    insp = TechnicalInspection.query.get_or_404(insp_id)
    if insp.status not in ('approved', 'rejected'):
        abort(403)
    if insp.payment_status != 'paid':
        abort(403)
    vehicle = insp.vehicle
    if current_user.role == 'judiciaire':
        check_island_access(vehicle.owner_island)
    elif current_user.role == 'dgrtr' and current_user.dgrtr_type == 'directeur_regional' and current_user.country:
        if vehicle.owner_island != current_user.country:
            abort(403)

    free_revisit_deadline = None
    if insp.status == 'rejected' and insp.reviewed_at:
        from dateutil.relativedelta import relativedelta
        free_revisit_deadline = insp.reviewed_at + relativedelta(months=1)

    return render_template('dgrtr_visite_technique_receipt.html', vehicle=vehicle, insp=insp,
                           free_revisit_deadline=free_revisit_deadline)


@main_bp.route('/api/technical-inspections/<int:insp_id>/mark-printed', methods=['POST'])
@login_required
def mark_technical_inspection_printed(insp_id):
    """Called from the attestation print page itself, right before triggering
    window.print() — same pattern as license cards. Reachable from both the
    judiciaire/DR print route and the SmartTech print route, since either can
    be the one that actually prints it. Marks it out of "en attente
    d'impression" on SmartTech's Visite Technique page."""
    from app.models import TechnicalInspection
    is_dgrtr_staff = hasattr(current_user, 'role') and current_user.role in ('administrateur', 'judiciaire', 'dgrtr')
    is_smart_tech = getattr(current_user, 'is_smart_tech', False)
    if not (is_dgrtr_staff or is_smart_tech):
        return jsonify({'error': 'Accès refusé'}), 403
    insp = TechnicalInspection.query.get_or_404(insp_id)
    if not insp.smarttech_print_validated:
        return jsonify({'error': "Cette attestation n'est pas encore validée par SmartTech."}), 409
    insp.attestation_printed_at = now_comoros()
    insp.attestation_printed_by = current_user.username
    db.session.commit()
    return jsonify({'ok': True})


@main_bp.route('/dgrtr/visite-technique/<int:insp_id>/rejection-letter')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def visite_technique_rejection_letter(insp_id):
    """Lists the non-conforme items and the 1-month deadline to fix them and
    return for a free re-inspection (already paid for)."""
    from app.models import TechnicalInspection, TECHNICAL_INSPECTION_ITEMS, TECHNICAL_INSPECTION_SCORE_MAX, CarteGriseSetting
    from dateutil.relativedelta import relativedelta
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_regional', 'directeur_general'):
        abort(403)
    insp = TechnicalInspection.query.get_or_404(insp_id)
    if insp.status != 'rejected':
        abort(403)
    vehicle = insp.vehicle
    if current_user.role == 'judiciaire':
        check_island_access(vehicle.owner_island)
    elif current_user.role == 'dgrtr' and current_user.dgrtr_type == 'directeur_regional' and current_user.country:
        if vehicle.owner_island != current_user.country:
            abort(403)

    checklist_result = json.loads(insp.checklist) if insp.checklist else {}
    non_conforme_items = [label for key, label in TECHNICAL_INSPECTION_ITEMS if checklist_result.get(key) == 'non_conforme']
    deadline = (insp.reviewed_at + relativedelta(months=1)) if insp.reviewed_at else None

    island = vehicle.owner_island or 'Grande Comore'
    cg_settings = CarteGriseSetting.get(island)

    return render_template('dgrtr_visite_technique_rejection_letter.html',
                           vehicle=vehicle, insp=insp,
                           checklist_items=TECHNICAL_INSPECTION_ITEMS,
                           checklist_result=checklist_result,
                           score_max=TECHNICAL_INSPECTION_SCORE_MAX,
                           non_conforme_items=non_conforme_items,
                           deadline=deadline,
                           cg_settings=cg_settings)


def _is_visite_technique_settings_admin():
    """administrateur and dgrtr directeur_regional may manage technical-inspection prices."""
    return current_user.role == 'administrateur' or (
        current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional'
    )


@main_bp.route('/dgrtr/parametres-visite-technique')
@roles_required('administrateur', 'dgrtr')
def visite_technique_settings_page():
    from app.models import TECHNICAL_INSPECTION_VEHICLE_TYPES, TECHNICAL_INSPECTION_USAGE_TYPES
    if not _is_visite_technique_settings_admin():
        abort(403)
    return render_template('dgrtr_parametres_visite_technique.html',
                           vehicle_types=TECHNICAL_INSPECTION_VEHICLE_TYPES,
                           usage_types=TECHNICAL_INSPECTION_USAGE_TYPES)


@main_bp.route('/api/technical-inspection-rates', methods=['GET'])
@login_required
def list_technical_inspection_rates():
    from app.models import TechnicalInspectionRate
    if not _is_visite_technique_settings_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    rates = TechnicalInspectionRate.query.order_by(
        TechnicalInspectionRate.vehicle_type.asc(), TechnicalInspectionRate.usage_type.asc()
    ).all()
    return jsonify([r.to_dict() for r in rates])


@main_bp.route('/api/technical-inspection-rates', methods=['POST'])
@login_required
def create_technical_inspection_rate():
    from app.models import TechnicalInspectionRate
    if not _is_visite_technique_settings_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    data = request.get_json() or {}
    vehicle_type = (data.get('vehicle_type') or '').strip() or None
    usage_type = (data.get('usage_type') or '').strip() or None
    try:
        price_kmf = float(data.get('price_kmf'))
    except (TypeError, ValueError):
        return jsonify({'error': 'Prix invalide'}), 400
    if price_kmf < 0:
        return jsonify({'error': 'Prix invalide'}), 400

    try:
        duration_months = int(data.get('duration_months', 12))
    except (TypeError, ValueError):
        return jsonify({'error': 'Durée invalide'}), 400
    if duration_months not in (3, 6, 12):
        return jsonify({'error': 'Durée invalide (3, 6 ou 12 mois)'}), 400

    existing = TechnicalInspectionRate.query.filter_by(vehicle_type=vehicle_type, usage_type=usage_type).first()
    if existing:
        return jsonify({'error': 'Un tarif existe déjà pour cette combinaison.'}), 400

    rate = TechnicalInspectionRate(vehicle_type=vehicle_type, usage_type=usage_type, price_kmf=price_kmf, duration_months=duration_months)
    db.session.add(rate)
    db.session.commit()
    return jsonify(rate.to_dict()), 201


@main_bp.route('/api/technical-inspection-rates/<int:rate_id>', methods=['PUT'])
@login_required
def update_technical_inspection_rate(rate_id):
    from app.models import TechnicalInspectionRate
    if not _is_visite_technique_settings_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    rate = TechnicalInspectionRate.query.get_or_404(rate_id)
    data = request.get_json() or {}
    if 'price_kmf' in data:
        try:
            price_kmf = float(data.get('price_kmf'))
        except (TypeError, ValueError):
            return jsonify({'error': 'Prix invalide'}), 400
        if price_kmf < 0:
            return jsonify({'error': 'Prix invalide'}), 400
        rate.price_kmf = price_kmf
    if 'duration_months' in data:
        try:
            duration_months = int(data.get('duration_months'))
        except (TypeError, ValueError):
            return jsonify({'error': 'Durée invalide'}), 400
        if duration_months not in (3, 6, 12):
            return jsonify({'error': 'Durée invalide (3, 6 ou 12 mois)'}), 400
        rate.duration_months = duration_months
    if 'is_active' in data:
        rate.is_active = bool(data.get('is_active'))
    rate.updated_at = now_comoros()
    db.session.commit()
    return jsonify(rate.to_dict())


@main_bp.route('/api/technical-inspection-rates/<int:rate_id>', methods=['DELETE'])
@login_required
def delete_technical_inspection_rate(rate_id):
    from app.models import TechnicalInspectionRate
    if not _is_visite_technique_settings_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    rate = TechnicalInspectionRate.query.get_or_404(rate_id)
    db.session.delete(rate)
    db.session.commit()
    return jsonify({'success': True})


@main_bp.route('/dgrtr/demandes-modification-permis')
@roles_required('administrateur', 'dgrtr')
def dgrtr_license_edit_requests_page():
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('employe', 'directeur_technique', 'directeur_general'):
        abort(403)
    return render_template('dgrtr_license_edit_requests.html')


@main_bp.route('/dgrtr/rechercher-permis')
@roles_required('dgrtr')
def dgrtr_search_permis_page():
    if getattr(current_user, 'dgrtr_type', None) != 'employe':
        abort(403)
    return render_template('dgrtr_search_permis.html')


@main_bp.route('/dgrtr/imprimer-permis-temporaire')
@roles_required('dgrtr')
def dgrtr_print_permis_temporaire_page():
    # Directeur régional now manages this through /licenses and /dgrtr-dashboard
    # instead, so this standalone page is retired for them too.
    abort(403)


@vehicle_bp.route('/<int:vehicle_id>', methods=['DELETE'])
@login_required
def delete_vehicle(vehicle_id):
    from app.models import DeletionRequest
    if getattr(current_user, 'role', '') != 'administrateur':
        return jsonify({'error': 'Seul un administrateur peut demander la suppression d\'un véhicule.'}), 403

    vehicle = Vehicle.query.get_or_404(vehicle_id)

    # A vehicle still "En attente QR" was never validated/activated by
    # SmartTech in the first place — nothing real (QR, carte grise) exists
    # for it yet, so the admin can remove it outright instead of going
    # through the SmartTech deletion-approval workflow.
    if vehicle.qr_pending_approval:
        from app.models import (VehicleHistory, VehicleOwner, Fine, QRCodePayment,
                                 VehicleInsuranceAssignment, ExoneratedVehicle,
                                 VehicleTransfer, CarteGrise, PhotoSubmission,
                                 VehicleEditRequest, TechnicalInspection,
                                 TechnicalInspectionDraft, VehicleWarning,
                                 TechnicalInspectionAppointment)
        vid = vehicle.id
        PhotoSubmission.query.filter_by(vehicle_id=vid).update({'vehicle_id': None})
        VehicleHistory.query.filter_by(vehicle_id=vid).delete()
        Fine.query.filter_by(vehicle_id=vid).delete()
        QRCodePayment.query.filter_by(vehicle_id=vid).delete()
        VehicleInsuranceAssignment.query.filter_by(vehicle_id=vid).delete()
        ExoneratedVehicle.query.filter_by(vehicle_id=vid).delete()
        VehicleTransfer.query.filter_by(vehicle_id=vid).delete()
        VehicleEditRequest.query.filter_by(vehicle_id=vid).delete()
        TechnicalInspection.query.filter_by(vehicle_id=vid).delete()
        TechnicalInspectionDraft.query.filter_by(vehicle_id=vid).delete()
        VehicleWarning.query.filter_by(vehicle_id=vid).delete()
        TechnicalInspectionAppointment.query.filter_by(vehicle_id=vid).delete()
        from sqlalchemy import text
        db.session.execute(text('DELETE FROM alert_vehicles WHERE vehicle_id = :vid'), {'vid': vid})
        cg = CarteGrise.query.filter_by(vehicle_id=vid).first()
        if cg:
            db.session.delete(cg)
        owner = VehicleOwner.query.filter_by(vehicle_id=vid).first()
        if owner:
            db.session.delete(owner)
        db.session.flush()
        db.session.delete(vehicle)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Véhicule supprimé (en attente QR, aucune validation SmartTech requise).'})

    # Block if a pending request already exists
    existing = DeletionRequest.query.filter_by(
        object_type='vehicle', object_id=vehicle_id, status='pending'
    ).first()
    if existing:
        return jsonify({'pending': True, 'message': 'Une demande de suppression est déjà en attente de validation SmartTech.'}), 200

    data = request.get_json(silent=True) or {}
    reason = (data.get('reason') or '').strip()

    label = f'{vehicle.license_plate} — {vehicle.owner_name or ""}'
    req = DeletionRequest(
        object_type='vehicle',
        object_id=vehicle_id,
        object_label=label,
        status='pending',
        reason=reason,
        requested_by=current_user.username,
    )
    db.session.add(req)
    db.session.commit()
    return jsonify({'pending': True, 'message': 'Demande de suppression envoyée. En attente de validation par l\'administrateur SmartTech.'})


# Exoneration routes
@vehicle_bp.route('/exonerated/list', methods=['GET'])
@login_required
def get_exonerated_vehicles():
    """Retourner la liste des véhicules exonérés"""
    from app.models import ExoneratedVehicle
    exonerated = ExoneratedVehicle.query.order_by(ExoneratedVehicle.created_at.desc()).all()
    return jsonify([e.to_dict() for e in exonerated])


@vehicle_bp.route('/exonerated/add', methods=['POST'])
@login_required
def add_exonerated_vehicle():
    """Ajouter un véhicule à la liste d'exonération"""
    from app.models import ExoneratedVehicle, VehicleHistory
    
    data = request.get_json() or request.form
    vehicle_id = data.get('vehicle_id')
    reason = data.get('reason')
    notes = data.get('notes', '')
    
    if not vehicle_id or not reason:
        return jsonify({'error': 'vehicle_id et reason requis'}), 400
    
    # Verify vehicle exists
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    
    # Check if already exonerated
    existing = ExoneratedVehicle.query.filter_by(vehicle_id=vehicle_id).first()
    if existing:
        return jsonify({'error': 'Ce véhicule est déjà exonéré'}), 400
    
    # Get current user
    try:
        from flask_login import current_user
        added_by = current_user.username if (current_user and getattr(current_user, 'is_authenticated', False)) else 'Système'
    except Exception:
        added_by = 'Système'
    
    # Create exoneration
    exonerated = ExoneratedVehicle(
        vehicle_id=vehicle_id,
        reason=reason,
        added_by=added_by,
        notes=notes
    )
    db.session.add(exonerated)
    
    # Add history entry
    hist = VehicleHistory(
        vehicle_id=vehicle_id,
        action=f"Véhicule ajouté à la liste d'exonération",
        officer=added_by,
        notes=f"Raison: {reason}"
    )
    db.session.add(hist)
    db.session.commit()
    
    return jsonify(exonerated.to_dict()), 201


@vehicle_bp.route('/exonerated/<int:exoneration_id>', methods=['DELETE'])
@login_required
def remove_exonerated_vehicle(exoneration_id):
    """Retirer un véhicule de la liste d'exonération"""
    from app.models import ExoneratedVehicle, VehicleHistory
    
    exonerated = ExoneratedVehicle.query.get_or_404(exoneration_id)
    vehicle_id = exonerated.vehicle_id
    
    # Get current user
    try:
        from flask_login import current_user
        removed_by = current_user.username if (current_user and getattr(current_user, 'is_authenticated', False)) else 'Système'
    except Exception:
        removed_by = 'Système'
    
    # Add history entry
    hist = VehicleHistory(
        vehicle_id=vehicle_id,
        action=f"Véhicule retiré de la liste d'exonération",
        officer=removed_by,
        notes=""
    )
    db.session.add(hist)
    
    # Remove exoneration
    db.session.delete(exonerated)
    db.session.commit()
    
    return jsonify({'message': 'Exonération supprimée'})


# ===== PHONES MANAGEMENT =====

@main_bp.route('/phones')
@roles_required('administrateur','policier')
def phones_page():
    """Display phones management page"""
    return render_template('phones.html')

@main_bp.route('/phone-usage')
@roles_required('administrateur','policier')
def phone_usage_page():
    """Display phone usage history page"""
    return render_template('phone_usage.html')


@main_bp.route('/phone/<int:phone_id>/history')
@roles_required('administrateur','policier')
def phone_history_page(phone_id):
    """Display usage history for a specific phone"""
    phone = Phone.query.get(phone_id)
    if not phone:
        abort(404)
    check_island_access(phone.island)
    return render_template('phone_history.html', phone_id=phone_id, return_to=request.args.get('return_to', '/phones'))


@main_bp.route('/photo-submissions')
@roles_required('administrateur','judiciaire')
def photo_submissions_page():
    """Display photo submissions page"""
    return render_template('photo_submissions.html')


# Insurance Management Routes
@vehicle_bp.route('/insurances', methods=['GET'])
@login_required
def get_insurances():
    """Get all insurance companies
    - Administrateur: voit toutes les compagnies
    - Judiciaire/Policier: voit seulement les compagnies de leur pays
    """
    query = Insurance.query
    
    # Apply island filter for judiciaire and policier users
    if current_user.role in ['judiciaire', 'policier'] and current_user.country:
        query = query.filter(
            (Insurance.island == current_user.country) | (Insurance.island == '') | (Insurance.island == None)
        )
    
    insurances = query.order_by(Insurance.company_name).all()
    return jsonify({
        "insurances": [ins.to_dict() for ins in insurances]
    })


@vehicle_bp.route('/insurances', methods=['POST'])
@login_required
def create_insurance():
    """Create a new insurance company
    - Administrateur: can add for any island
    - Judiciaire/Policier: can add only for their country
    """
    data = request.get_json() or {}
    company_name = data.get('company_name', '').strip()
    
    if not company_name:
        return jsonify({"error": "Company name is required"}), 400
    
    # Check if already exists
    existing = Insurance.query.filter_by(company_name=company_name).first()
    if existing:
        return jsonify({"error": "This insurance company already exists"}), 400
    
    # For judiciaire/policier, force island to their country
    island = data.get('island', '')
    if current_user.role in ['judiciaire', 'policier']:
        if not current_user.country:
            return jsonify({"error": "Your country must be set"}), 400
        island = current_user.country
    
    insurance = Insurance(
        company_name=company_name,
        phone=data.get('phone', '').strip(),
        island=island,
        address=data.get('address', '').strip()
    )
    
    db.session.add(insurance)
    db.session.commit()
    
    return jsonify(insurance.to_dict()), 201


@vehicle_bp.route('/insurances/<int:insurance_id>', methods=['PUT'])
@login_required
def update_insurance(insurance_id):
    """Update an insurance company
    - Administrateur: can update any insurance
    - Judiciaire/Policier: can update only insurances for their country
    """
    insurance = Insurance.query.get_or_404(insurance_id)
    
    # Check permissions for judiciaire/policier
    if current_user.role in ['judiciaire', 'policier']:
        if insurance.island != current_user.country:
            return jsonify({"error": "Forbidden"}), 403
    
    data = request.get_json() or {}
    
    if 'company_name' in data:
        new_name = data.get('company_name', '').strip()
        # Check if new name conflicts with another insurance
        existing = Insurance.query.filter_by(company_name=new_name).first()
        if existing and existing.id != insurance_id:
            return jsonify({"error": "This insurance company name already exists"}), 400
        insurance.company_name = new_name
    
    if 'phone' in data:
        insurance.phone = data.get('phone', '').strip()
    
    # Island can only be changed by admin
    if 'island' in data and current_user.role == 'administrateur':
        insurance.island = data.get('island', '')
    
    if 'address' in data:
        insurance.address = data.get('address', '').strip()
    
    db.session.commit()
    return jsonify(insurance.to_dict())


@vehicle_bp.route('/insurances/<int:insurance_id>', methods=['DELETE'])
@login_required
def delete_insurance(insurance_id):
    """Delete an insurance company
    - Administrateur: can delete any insurance
    - Judiciaire/Policier: can delete only insurances for their country
    """
    insurance = Insurance.query.get_or_404(insurance_id)
    
    # Check permissions for judiciaire/policier
    if current_user.role in ['judiciaire', 'policier']:
        if insurance.island != current_user.country:
            return jsonify({"error": "Forbidden"}), 403
    
    db.session.delete(insurance)
    db.session.commit()
    
    return jsonify({"message": "Insurance deleted successfully"})


# ==================== INSURANCE ACCOUNT MANAGEMENT ====================

@vehicle_bp.route('/insurance-accounts', methods=['GET'])
@login_required
def get_insurance_accounts():
    """Get all insurance accounts (admin only)"""
    # Check if user is an admin (regular User)
    if not hasattr(current_user, 'role') or current_user.role != 'administrateur':
        return jsonify({"error": "Forbidden"}), 403
    
    accounts = InsuranceAccount.query.order_by(InsuranceAccount.created_at.desc()).all()
    return jsonify({
        "accounts": [acc.to_dict() for acc in accounts]
    })


@vehicle_bp.route('/insurance-accounts', methods=['POST'])
@login_required
def create_insurance_account():
    """Create a new insurance account (admin only)"""
    if not hasattr(current_user, 'role') or current_user.role != 'administrateur':
        return jsonify({"error": "Forbidden"}), 403
    
    data = request.get_json() or {}
    username = data.get('username', '').strip()
    password = data.get('password', '').strip()
    insurance_id = data.get('insurance_id')
    
    if not username or not password or not insurance_id:
        return jsonify({"error": "Username, password, and insurance_id are required"}), 400
    
    # Check if username already exists
    existing = InsuranceAccount.query.filter_by(username=username).first()
    if existing:
        return jsonify({"error": "Username already exists"}), 400
    
    # Verify insurance exists
    insurance = Insurance.query.get(insurance_id)
    if not insurance:
        return jsonify({"error": "Insurance company not found"}), 404
    
    account = InsuranceAccount(
        insurance_id=insurance_id,
        username=username,
        contact_person=data.get('contact_person', '').strip(),
        contact_email=data.get('contact_email', '').strip(),
        contact_phone=data.get('contact_phone', '').strip(),
        is_active=data.get('is_active', True)
    )
    account.set_password(password)
    
    db.session.add(account)
    db.session.commit()
    
    return jsonify(account.to_dict()), 201


@vehicle_bp.route('/insurance-accounts/<int:account_id>', methods=['PUT'])
@login_required
def update_insurance_account(account_id):
    """Update an insurance account (admin only)"""
    if not hasattr(current_user, 'role') or current_user.role != 'administrateur':
        return jsonify({"error": "Forbidden"}), 403
    
    account = InsuranceAccount.query.get_or_404(account_id)
    data = request.get_json() or {}

    if 'username' in data:
        new_username = data.get('username', '').strip()
        if not new_username:
            return jsonify({"error": "Username is required"}), 400
        existing = InsuranceAccount.query.filter_by(username=new_username).first()
        if existing and existing.id != account_id:
            return jsonify({"error": "Username already exists"}), 400
        account.username = new_username

    if 'insurance_id' in data:
        insurance_id = data.get('insurance_id')
        insurance = Insurance.query.get(insurance_id)
        if not insurance:
            return jsonify({"error": "Insurance company not found"}), 404
        account.insurance_id = insurance_id
    
    if 'contact_person' in data:
        account.contact_person = data.get('contact_person', '').strip()
    if 'contact_email' in data:
        account.contact_email = data.get('contact_email', '').strip()
    if 'contact_phone' in data:
        account.contact_phone = data.get('contact_phone', '').strip()
    if 'is_active' in data:
        account.is_active = data.get('is_active')
    if 'password' in data and data.get('password'):
        account.set_password(data.get('password'))
    
    db.session.commit()
    return jsonify(account.to_dict())


@vehicle_bp.route('/insurance-accounts/<int:account_id>', methods=['DELETE'])
@login_required
def delete_insurance_account(account_id):
    """Delete an insurance account (admin only)"""
    if not hasattr(current_user, 'role') or current_user.role != 'administrateur':
        return jsonify({"error": "Forbidden"}), 403
    
    account = InsuranceAccount.query.get_or_404(account_id)
    
    # Delete associated assignments
    VehicleInsuranceAssignment.query.filter_by(insurance_account_id=account_id).delete()
    
    db.session.delete(account)
    db.session.commit()
    
    return jsonify({"message": "Insurance account deleted successfully"})


# ==================== INSURANCE DASHBOARD ====================

@vehicle_bp.route('/insurance-accounts/me', methods=['GET'])
@login_required
def get_current_insurance_account():
    """Get current insurance account info (insurance accounts only)"""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Not an insurance account"}), 403
    
    data = current_user.to_dict()
    data['insurance_id']   = current_user.id
    data['insurance_year'] = current_user.created_at.strftime('%Y') if current_user.created_at else now_comoros().strftime('%Y')
    data['has_attestation_template'] = bool(current_user.attestation_template)
    return jsonify(data)


@vehicle_bp.route('/insurance-accounts/me', methods=['PUT'])
@login_required
def update_insurance_account_profile():
    """Update insurance account profile (insurance accounts only)"""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Not an insurance account"}), 403
    
    data = request.get_json()
    
    # Update allowed fields
    if 'contact_person' in data:
        current_user.contact_person = data['contact_person']
    if 'contact_email' in data:
        current_user.contact_email = data['contact_email']
    if 'contact_phone' in data:
        current_user.contact_phone = data['contact_phone']
    
    try:
        db.session.commit()
        return jsonify({
            "message": "Profile updated successfully",
            "account": current_user.to_dict()
        }), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 400


@vehicle_bp.route('/insurance-accounts/me/attestation-template', methods=['GET'])
@login_required
def get_attestation_template():
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Forbidden"}), 403
    tpl = {}
    if current_user.attestation_template:
        try:
            tpl = json.loads(current_user.attestation_template)
        except Exception:
            tpl = {}
    return jsonify(tpl)


@vehicle_bp.route('/insurance-accounts/me/attestation-template', methods=['PUT'])
@login_required
def save_attestation_template():
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Forbidden"}), 403
    data = request.get_json() or {}
    current_user.attestation_template = json.dumps(data)
    db.session.commit()
    return jsonify({"message": "Maquette enregistrée"}), 200


@vehicle_bp.route('/insurance-accounts/me/attestation-logo', methods=['POST'])
@login_required
def upload_attestation_logo():
    import uuid
    from werkzeug.utils import secure_filename
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Forbidden"}), 403
    file = request.files.get('logo')
    if not file or not file.filename:
        return jsonify({"error": "Aucun fichier reçu"}), 400
    ext = os.path.splitext(secure_filename(file.filename))[1].lower()
    if ext not in {'.jpg', '.jpeg', '.png', '.webp', '.gif'}:
        return jsonify({"error": "Format non autorisé (jpg, png, webp, gif)"}), 400
    from app.cloudinary_utils import is_cloudinary_enabled, upload_file as cloud_upload, delete_file as cloud_delete, file_url as cloud_file_url
    # Delete old logo if exists — use logo_stored (raw value) or fallback to logo_url
    if current_user.attestation_template:
        try:
            tpl = json.loads(current_user.attestation_template)
            old_stored = tpl.get('logo_stored') or tpl.get('logo_url')
            if old_stored:
                cloud_delete(old_stored, local_folder='insurance_logos')
        except Exception:
            pass
    if is_cloudinary_enabled():
        logo_stored = cloud_upload(file, 'insurance_logos')  # full https:// URL
        logo_url = logo_stored
    else:
        upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'insurance_logos')
        os.makedirs(upload_dir, exist_ok=True)
        filename = f"{uuid.uuid4().hex}{ext}"
        file.save(os.path.join(upload_dir, filename))
        logo_stored = filename                              # raw filename for deletion
        logo_url = cloud_file_url(filename, 'insurance_logos')  # display URL
    return jsonify({"logo_url": logo_url, "logo_stored": logo_stored}), 200


@vehicle_bp.route('/insurance-accounts/me/attestation-template', methods=['DELETE'])
@login_required
def delete_attestation_template():
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Forbidden"}), 403
    # Delete logo file — use logo_stored (raw value) or fallback to logo_url
    if current_user.attestation_template:
        try:
            tpl = json.loads(current_user.attestation_template)
            old_stored = tpl.get('logo_stored') or tpl.get('logo_url')
            if old_stored:
                from app.cloudinary_utils import delete_file as cloud_delete
                cloud_delete(old_stored, local_folder='insurance_logos')
        except Exception:
            pass
    current_user.attestation_template = None
    db.session.commit()
    return jsonify({"message": "Maquette supprimée"}), 200


@main_bp.route('/insurance-attestation/<int:vehicle_id>/print')
@login_required
def insurance_attestation_print(vehicle_id):
    if not isinstance(current_user, InsuranceAccount) or not current_user.is_active:
        abort(403)
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    tpl = {}
    if current_user.attestation_template:
        try:
            tpl = json.loads(current_user.attestation_template)
        except Exception:
            tpl = {}
    # Strip logo_b64 from the embedded JSON — it can be hundreds of KB and slows the
    # initial page load. The print page fetches it separately via a lightweight JS call.
    tpl_without_logo = {k: v for k, v in tpl.items() if k != 'logo_b64'}
    created_year = current_user.created_at.strftime('%Y') if current_user.created_at else now_comoros().strftime('%Y')
    vehicle_data = {
        'id': vehicle.id,
        'license_plate': vehicle.license_plate,
        'owner_name': vehicle.owner_name,
        'owner_address': vehicle.owner_address or vehicle.owner_island or '',
        'vehicle_type': vehicle.vehicle_type,
        'model': vehicle.model or '',
        'insurance_expiry': vehicle.insurance_expiry.strftime('%d/%m/%Y') if vehicle.insurance_expiry else '—',
        'today': now_comoros().strftime('%d/%m/%Y'),
        'insurance_id': current_user.id,
        'insurance_year': created_year,
    }
    return render_template('insurance_attestation_print.html',
                           vehicle_json=json.dumps(vehicle_data),
                           tpl_json=json.dumps(tpl_without_logo))


@main_bp.route('/dgrtr/assurances')
@roles_required('administrateur', 'dgrtr')
def dgrtr_insurances_page():
    """Vue d'ensemble, pour DGRTR, des agences d'assurance gérées par Smart Tech."""
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'employe':
        abort(403)
    return render_template('dgrtr_assurances.html')


@main_bp.route('/dgrtr/assurances/<int:insurance_id>')
@roles_required('administrateur', 'dgrtr')
def dgrtr_insurance_detail_page(insurance_id):
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'employe':
        abort(403)
    ins = Insurance.query.get_or_404(insurance_id)
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional' and current_user.country:
        if ins.island and ins.island != current_user.country:
            abort(403)
    return render_template('dgrtr_assurance_detail.html', insurance=ins)


@main_bp.route('/dgrtr/assurances/<int:insurance_id>/vehicles/<int:vehicle_id>/attestation')
@roles_required('administrateur', 'dgrtr')
def dgrtr_insurance_vehicle_attestation(insurance_id, vehicle_id):
    """Aperçu, côté DGRTR, de l'attestation d'un véhicule pour une agence donnée
    — même rendu que insurance_attestation_print, mais l'agence vient de l'URL
    plutôt que de current_user, puisque le visiteur n'est pas ce compte."""
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'employe':
        abort(403)
    ins = Insurance.query.get_or_404(insurance_id)
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional' and current_user.country:
        if ins.island and ins.island != current_user.country:
            abort(403)

    assignment = (VehicleInsuranceAssignment.query
                  .join(InsuranceAccount, VehicleInsuranceAssignment.insurance_account_id == InsuranceAccount.id)
                  .filter(VehicleInsuranceAssignment.vehicle_id == vehicle_id,
                          InsuranceAccount.insurance_id == ins.id)
                  .first_or_404())
    account = assignment.insurance_account
    vehicle = Vehicle.query.get_or_404(vehicle_id)

    tpl = {}
    if account.attestation_template:
        try:
            tpl = json.loads(account.attestation_template)
        except Exception:
            tpl = {}
    created_year = account.created_at.strftime('%Y') if account.created_at else now_comoros().strftime('%Y')
    vehicle_data = {
        'id': vehicle.id,
        'license_plate': vehicle.license_plate,
        'owner_name': vehicle.owner_name,
        'owner_address': vehicle.owner_address or vehicle.owner_island or '',
        'vehicle_type': vehicle.vehicle_type,
        'model': vehicle.model or '',
        'insurance_expiry': vehicle.insurance_expiry.strftime('%d/%m/%Y') if vehicle.insurance_expiry else '—',
        'today': now_comoros().strftime('%d/%m/%Y'),
        'insurance_id': account.id,
        'insurance_year': created_year,
    }
    # Pas d'optimisation "logo chargé à part" ici (cette page est une consultation
    # ponctuelle, pas un aller-retour fréquent comme pour le compte assurance
    # lui-même) — le logo est inclus directement dans le template transmis.
    return render_template('insurance_attestation_print.html',
                           vehicle_json=json.dumps(vehicle_data),
                           tpl_json=json.dumps(tpl))


@vehicle_bp.route('/insurance-accounts/me/password', methods=['PUT'])
@login_required
def update_insurance_account_password():
    """Update insurance account password (insurance accounts only)"""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Not an insurance account"}), 403
    
    data = request.get_json()
    
    if not data.get('current_password'):
        return jsonify({"error": "Current password is required"}), 400
    
    if not data.get('new_password'):
        return jsonify({"error": "New password is required"}), 400
    
    # Verify current password
    if not current_user.check_password(data['current_password']):
        return jsonify({"error": "Current password is incorrect"}), 400
    
    # Check password length
    if len(data['new_password']) < 6:
        return jsonify({"error": "New password must be at least 6 characters"}), 400
    
    # Set new password
    current_user.set_password(data['new_password'])
    
    try:
        db.session.commit()
        return jsonify({"message": "Password updated successfully"}), 200
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 400


@vehicle_bp.route('/insurance-vehicles', methods=['GET'])
@login_required
def get_insurance_vehicles():
    """Get vehicles assigned to current insurance account (insurance accounts only)"""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Not an insurance account"}), 403
    
    # Get the insurance company name for this account
    insurance_company_name = current_user.insurance.company_name if current_user.insurance else None
    
    vehicles = []
    
    # Method 1: Get assignments for this account (new vehicles)
    assignments = VehicleInsuranceAssignment.query.filter_by(insurance_account_id=current_user.id).all()
    vehicle_ids = [a.vehicle_id for a in assignments]
    
    if vehicle_ids:
        assigned_vehicles = Vehicle.query.filter(
            Vehicle.id.in_(vehicle_ids),
            Vehicle.qr_pending_approval == False
        ).order_by(Vehicle.license_plate).all()
        vehicles.extend(assigned_vehicles)

    # Method 2: Also get vehicles that have this insurance company in insurance_company field (for backward compatibility)
    # This handles existing vehicles that haven't been formally assigned yet
    if insurance_company_name:
        legacy_vehicles = Vehicle.query.filter_by(
            insurance_company=insurance_company_name
        ).filter(Vehicle.qr_pending_approval == False).order_by(Vehicle.license_plate).all()
        # Avoid duplicates
        existing_ids = set(v.id for v in vehicles)
        for v in legacy_vehicles:
            if v.id not in existing_ids:
                vehicles.append(v)

    from app.models import QRCodePayment
    # Most recent QR payment per vehicle (for sort order)
    vehicle_ids_all = [v.id for v in vehicles]
    last_payments = {}
    if vehicle_ids_all:
        rows = QRCodePayment.query.filter(
            QRCodePayment.vehicle_id.in_(vehicle_ids_all),
            QRCodePayment.status == 'paid',
        ).order_by(QRCodePayment.paid_at.desc()).all()
        for p in rows:
            if p.vehicle_id not in last_payments:
                last_payments[p.vehicle_id] = p.paid_at

    assignment_map = {a.vehicle_id: a for a in assignments}
    block_info = get_insurance_block_info_for_vehicles(vehicles)

    vehicles_payload = []
    for vehicle in vehicles:
        vehicle_data = vehicle.to_dict()
        info = block_info.get(vehicle.id, {})
        vehicle_data['has_unpaid_fines'] = info.get('has_unpaid_fines', False)
        vehicle_data['block_reason'] = info.get('block_reason')
        vehicle_data['unpaid_fine'] = info.get('unpaid_fine')
        vehicle_data['has_valid_technical_inspection'] = info.get('has_valid_technical_inspection', False)
        lp = last_payments.get(vehicle.id)
        vehicle_data['last_payment_at'] = lp.isoformat() if lp else None
        a = assignment_map.get(vehicle.id)
        vehicle_data['driver_license_numbers'] = json.loads(a.driver_license_numbers) if (a and a.driver_license_numbers) else []
        # Sort key: most recent among assigned_at and vehicle updated_at
        assigned_at = a.assigned_at.isoformat() if (a and a.assigned_at) else '0000'
        updated_at  = vehicle.updated_at.isoformat() if vehicle.updated_at else '0000'
        vehicle_data['_sort_key'] = max(assigned_at, updated_at)
        vehicles_payload.append(vehicle_data)

    # Sort: most recently added or renewed first
    vehicles_payload.sort(key=lambda v: v['_sort_key'], reverse=True)

    return jsonify({
        "vehicles": vehicles_payload
    })


@vehicle_bp.route('/insurance-alerts', methods=['GET'])
@login_required
def get_insurance_alerts():
    """Return alerts linked to vehicles assigned to current insurance account."""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Not an insurance account"}), 403

    from app.models import Alert, alert_vehicles as alert_vehicles_table

    insurance_company_name = current_user.insurance.company_name if current_user.insurance else None

    # Collect vehicle IDs for this account
    assigned_ids = {
        a.vehicle_id
        for a in VehicleInsuranceAssignment.query.filter_by(insurance_account_id=current_user.id).all()
    }
    if insurance_company_name:
        legacy_ids = {
            v.id for v in Vehicle.query.filter_by(insurance_company=insurance_company_name).all()
        }
        assigned_ids |= legacy_ids

    if not assigned_ids:
        return jsonify({"alerts": []})

    # Find alert IDs that link to any of those vehicles
    from sqlalchemy import select as sa_select
    rows = db.session.execute(
        sa_select(alert_vehicles_table.c.alert_id)
        .where(alert_vehicles_table.c.vehicle_id.in_(assigned_ids))
    ).fetchall()
    alert_ids = list({r[0] for r in rows})

    if not alert_ids:
        return jsonify({"alerts": []})

    alerts = Alert.query.filter(Alert.id.in_(alert_ids)).order_by(Alert.starts_at.desc()).all()

    result = []
    for alert in alerts:
        d = alert.to_dict()
        # Only keep vehicles that belong to this account
        d['vehicles'] = [v for v in d['vehicles'] if v['id'] in assigned_ids]
        result.append(d)

    return jsonify({"alerts": result})


@vehicle_bp.route('/vignette-vehicles', methods=['GET'])
@login_required
@roles_required('agent_impot', 'mobile_money_agent')
def get_vignette_vehicles():
    """Get vehicles with vignettes for tax agents"""
    if getattr(current_user, 'role', None) == 'mobile_money_agent' and not current_user.has_mm_section('vignettes'):
        abort(403)
    # Get country/region filter from current user
    user_country = getattr(current_user, 'country', None)

    # Mobile Money agents default to their own island; 'Toutes les îles'
    # (island_scope=all) shows every island, like before this restriction existed.
    if (getattr(current_user, 'role', None) == 'mobile_money_agent'
            and request.args.get('island_scope', 'mine') == 'all'):
        user_country = None

    # Base query: vehicles with an active vignette or a pending payment request
    query = Vehicle.query.filter(
        Vehicle.qr_pending_approval == False,
        (Vehicle.vignette_expiry.isnot(None)) | (Vehicle.vignette_payment_requested_at.isnot(None))
    )
    # Exclude vehicles missing required attributes (treat them as if they don't have a vignette)
    query = query.filter(
        Vehicle.fuel_type.isnot(None), Vehicle.fuel_type != '',
        Vehicle.fiscal_class.isnot(None), Vehicle.fiscal_class != '',
        Vehicle.cv_class.isnot(None), Vehicle.cv_class != '',
        Vehicle.vin.isnot(None), Vehicle.vin != ''
    )
    
    # Filter by user's country if set (regional agent)
    # Super admin agents without country see all vignettes
    if user_country:
        query = query.filter(Vehicle.owner_island == user_country)
    
    vehicles = query.order_by(Vehicle.license_plate).all()

    from app.models import VignetteRate, PenaltyRate
    all_active_rates = VignetteRate.query.filter(VignetteRate.is_active == True).all()
    all_penalty_rates = PenaltyRate.query.filter(PenaltyRate.is_active == True).all()
    vehicle_ids = [v.id for v in vehicles]
    unpaid_fines_by_vehicle = {}
    if vehicle_ids:
        for f in Fine.query.filter(Fine.vehicle_id.in_(vehicle_ids), Fine.paid == False).all():
            unpaid_fines_by_vehicle.setdefault(f.vehicle_id, []).append(f)

    vehicles_payload = []
    now = ensure_comoros(now_comoros())
    renewal_opening = get_renewal_opening_datetime()

    for vehicle in vehicles:
        vehicle_data = vehicle.to_dict()

        # Calculate vignette status
        vignette_expiry = vehicle.vignette_expiry or vehicle.vignette_payment_requested_expiry
        if isinstance(vignette_expiry, str):
            try:
                vignette_expiry = datetime.fromisoformat(vignette_expiry)
            except Exception:
                vignette_expiry = None
        if vignette_expiry:
            try:
                vignette_expiry = ensure_comoros(vignette_expiry)
            except Exception:
                vignette_expiry = None

        pending_request_expiry = get_pending_vignette_request_expiry(vehicle)
        if pending_request_expiry:
            try:
                pending_request_expiry = ensure_comoros(pending_request_expiry)
            except Exception:
                pass
        has_pending_vignette_request = bool(
            pending_request_expiry
            and not getattr(vehicle, 'vignette_payment_approved', False)
        )
        if not vehicle.vignette_expiry and has_pending_vignette_request:
            vignette_status = 'pending'
        else:
            if vignette_expiry:
                if vignette_expiry < now:
                    vignette_status = 'expired'
                elif vignette_expiry < now + timedelta(days=30):
                    vignette_status = 'expiring'
                else:
                    vignette_status = 'active'
            else:
                vignette_status = 'no_vignette'
        
        vehicle_data['vignette_status'] = vignette_status

        vehicle_data['vignette_payment_request_pending'] = bool(
            pending_request_expiry
            and not getattr(vehicle, 'vignette_payment_approved', False)
            and vignette_status in ('expired', 'no_vignette')
        )
        if vignette_status == 'pending':
            vehicle_data['vignette_payment_request_pending'] = True
        vehicle_data['vignette_requested_expiry'] = pending_request_expiry.isoformat() if pending_request_expiry else None

        # Calculate vignette price based on vehicle attributes
        vignette_price = _vignette_price_from_rates(vehicle, all_active_rates)
        vehicle_data['vignette_price'] = vignette_price

        payment_approved = bool(getattr(vehicle, 'vignette_payment_approved', False))

        # QR activation is no longer bundled into the vignette payment — it's
        # handled separately via SmartTech. The historical amount (already
        # collected on a past approved payment) is still shown for the record.
        if payment_approved:
            qr_activation_price = float(getattr(vehicle, 'vignette_last_paid_qr_amount', 0.0) or 0.0)
        else:
            qr_activation_price = 0
        vehicle_data['qr_activation_price'] = qr_activation_price
        vehicle_data['needs_qr_activation'] = vehicle.qr_code_expiry is None

        # Determine renewal period status
        in_renewal_period = (
            renewal_opening is not None
            and now >= renewal_opening
            and (not vignette_expiry or vignette_expiry >= now)
            and not payment_approved
        )
        vehicle_data['renewal_period_open'] = bool(renewal_opening)
        vehicle_data['renewal_needed'] = in_renewal_period

        # Calculate penalty amount based on days late unless payment has already been approved,
        # in which case we keep the approved amount frozen for display.
        #
        # Penalties apply ONLY when the vignette has expired (March 31st has passed).
        # Aux Comores: Les pénalités s'appliquent uniquement après le 31 mars (date d'expiration).
        if payment_approved:
            vehicle_data['penalty_amount'] = float(getattr(vehicle, 'vignette_last_paid_penalty_amount', 0.0) or 0.0)
        elif vignette_expiry and vignette_expiry < now:
            # Vignette is expired: calculate current penalty based on days overdue
            days_late = (now - vignette_expiry).days
            penalty_amount = _penalty_amount_from_rates(days_late, all_penalty_rates)
            vehicle_data['penalty_amount'] = penalty_amount
        else:
            # Vignette still valid (renewal window or active): no current penalty
            vehicle_data['penalty_amount'] = 0.0

        # Add fines amount
        unpaid_fines = unpaid_fines_by_vehicle.get(vehicle.id, [])
        total_fines_amount = sum(float(f.amount) if f.amount else 0 for f in unpaid_fines)
        if payment_approved:
            # Payment approved: freeze what was included in the approved payment
            vehicle_data['unpaid_fines_amount'] = float(getattr(vehicle, 'vignette_last_paid_fines_amount', 0.0) or 0.0)
            vehicle_data['unpaid_fines_count'] = 0
        elif total_fines_amount > 0:
            # Current unpaid fines exist: show them
            vehicle_data['unpaid_fines_amount'] = total_fines_amount
            vehicle_data['unpaid_fines_count'] = len(unpaid_fines)
        else:
            # No current unpaid fines: show 0 (old paid amounts are historical, not due)
            vehicle_data['unpaid_fines_amount'] = 0.0
            vehicle_data['unpaid_fines_count'] = 0
        
        vehicles_payload.append(vehicle_data)
    
    return jsonify({
        "vehicles": vehicles_payload,
        "total": len(vehicles_payload)
    })


@vehicle_bp.route('/<int:vehicle_id>/vignette/payment-approve', methods=['POST'])
@login_required
@mm_section_required('vignettes')
def approve_vignette_payment(vehicle_id):
    """Approve a manual payment for an expired vignette renewal."""
    from app.models import VehicleHistory

    # Normalize vignette expiry to a timezone-aware Comoros datetime before comparing
    from app.timezone_utils import ensure_comoros

    vehicle = Vehicle.query.get_or_404(vehicle_id)
    requested_expiry = ensure_comoros(get_pending_vignette_request_expiry(vehicle))
    current_expiry = ensure_comoros(vehicle.vignette_expiry) if vehicle.vignette_expiry else None
    if not current_expiry and not requested_expiry:
        return jsonify({'error': "Ce vehicule n'a pas de vignette a confirmer."}), 400

    now_time = now_comoros()
    expiry = current_expiry or requested_expiry
    renewal_opening = get_renewal_opening_datetime()
    in_renewal_period = renewal_opening is not None and now_time >= renewal_opening
    if current_expiry and expiry >= now_time and not in_renewal_period:
        return jsonify({'error': "La periode de renouvellement n'est pas encore ouverte."}), 400

    # Early renewal: vignette is still active but the renewal window is open.
    # Approving the payment also extends the vignette to next year's cycle right away.
    early_renewal = bool(current_expiry and current_expiry >= now_time and in_renewal_period)

    if getattr(vehicle, 'vignette_payment_approved', False):
        return jsonify({'error': 'Le paiement de cette vignette est déjà approuvé.'}), 400

    data = request.get_json() or request.form
    payment_method = (data.get('payment_method') or 'mobile_money_manual').strip()

    vehicle.vignette_payment_approved = True
    vehicle.vignette_payment_approved_at = now_time
    agent_display_name = (getattr(current_user, 'full_name', None) or getattr(current_user, 'username', None)) if getattr(current_user, 'is_authenticated', False) else 'Système'
    vehicle.vignette_payment_approved_by = agent_display_name or 'Système'
    vehicle.vignette_payment_method = payment_method

    # Finalize the requested expiry date when this was a payment request for a vehicle
    # without vignette. For expired renewals, keep the renewal date equal to the approved date.
    is_new_vignette = bool(requested_expiry and not current_expiry)
    if is_new_vignette:
        vehicle.vignette_expiry = requested_expiry
    elif early_renewal:
        # Citizen paid ahead of expiry during the open renewal window: extend the
        # vignette to next year's cycle (same day/month, one year later) right away.
        vehicle.vignette_expiry = ensure_comoros(datetime(
            current_expiry.year + 1, current_expiry.month, current_expiry.day, 23, 59, 59
        ))

    vignette_price = calculate_vignette_price(vehicle)
    penalty_amount = 0.0
    days_late = (now_time - expiry).days if expiry else 0
    if days_late > 0:
        penalty_amount = calculate_penalty_amount(days_late)
    unpaid_fines = Fine.query.filter_by(vehicle_id=vehicle.id, paid=False).all()
    unpaid_fines_amount = sum(float(f.amount) if f.amount else 0 for f in unpaid_fines)

    # QR activation is no longer bundled into the vignette payment — it's handled
    # separately via SmartTech, so it's never charged and never auto-activated here.
    qr_activation_price = 0.0

    total_amount = vignette_price + penalty_amount + unpaid_fines_amount

    # Persist last paid breakdown so tax dashboard can still display paid components after renewal.
    vehicle.vignette_last_paid_at = now_time
    vehicle.vignette_last_paid_by = vehicle.vignette_payment_approved_by
    vehicle.vignette_last_paid_vignette_amount = float(vignette_price or 0.0)
    vehicle.vignette_last_paid_penalty_amount = float(penalty_amount or 0.0)
    vehicle.vignette_last_paid_fines_amount = float(unpaid_fines_amount or 0.0)
    vehicle.vignette_last_paid_qr_amount = 0.0
    vehicle.vignette_last_paid_total_amount = float(total_amount or 0.0)
    vehicle.vignette_payment_requested_at = None
    vehicle.vignette_payment_requested_by = None
    vehicle.vignette_payment_requested_expiry = None

    unpaid_fines_count = len(unpaid_fines)

    # Mark bundled fines as paid
    paid_fine_ids = []
    if unpaid_fines_count > 0:
        receipt_ref = f"VIGN-{vehicle.id}-{now_time.strftime('%Y%m%d%H%M%S')}"
        for f in unpaid_fines:
            f.paid = True
            f.paid_at = now_time
            f.paid_by = vehicle.vignette_payment_approved_by
            f.receipt_number = receipt_ref
            db.session.add(f)
            paid_fine_ids.append(f.id)

    # Always create a payment record in vignette payload format so the citizen app
    # can display the receipt in "Retelecharger un recu".
    from app.models import Payment
    vignette_payload = {
        'type': 'vignette_request',
        'vehicle_id': vehicle.id,
        'vignette_price': float(vignette_price or 0.0),
        'annual_ds_amount': 0.0,
        'penalty_amount': float(penalty_amount or 0.0),
        'fines_amount': float(unpaid_fines_amount or 0.0),
        'qr_activation_price': float(qr_activation_price or 0.0),
        'total_amount': float(total_amount or 0.0),
        'requested_expiry': vehicle.vignette_expiry.isoformat() if vehicle.vignette_expiry else None,
        'fine_ids': paid_fine_ids,
    }
    payment_record = Payment(
        amount=total_amount,
        currency='KMF',
        status='paid',
        license_plate=vehicle.license_plate,
        owner_name=vehicle.owner_name,
        payer_name=vehicle.vignette_payment_approved_by,
        payer_email=None,
        paid_at=now_time,
        fines=json.dumps(vignette_payload)
    )
    db.session.add(payment_record)

    history_notes = f"Mode: {payment_method} | Montant total: {round(total_amount, 2)} KMF | Amendes payées: {unpaid_fines_count}"
    db.session.add(VehicleHistory(
        vehicle_id=vehicle.id,
        action='Paiement vignette approuvé',
        officer=vehicle.vignette_payment_approved_by,
        notes=history_notes
    ))
    db.session.commit()

    success_message = 'Paiement vignette approuvé avec succès.'
    if early_renewal and vehicle.vignette_expiry:
        success_message += f" Vignette renouvelée jusqu'au {vehicle.vignette_expiry.strftime('%d/%m/%Y')}."

    return jsonify({
        'ok': True,
        'vehicle': vehicle.to_dict(),
        'message': success_message,
        'vignette_price': round(vignette_price, 2),
        'penalty_amount': round(penalty_amount, 2),
        'unpaid_fines_amount': round(unpaid_fines_amount, 2),
        'qr_activation_price': round(qr_activation_price, 2),
        'total_amount': round(total_amount, 2)
    })


@vehicle_bp.route('/<int:vehicle_id>/vignette/payment', methods=['DELETE'])
@login_required
def delete_vignette_payment(vehicle_id):
    """Annule un paiement de vignette déjà approuvé — réservé à l'administrateur.
    Remet le véhicule à l'état non payé (il n'y a pas d'historique des dates
    d'expiration précédentes, donc il redevient 'Pas de vignette' et non
    'Expirée'), remet en impayé les amendes qui avaient été incluses dans ce
    paiement, et supprime le reçu (Payment) ainsi que la trace dans
    l'historique du véhicule."""
    if getattr(current_user, 'role', None) != 'administrateur':
        return jsonify({'error': 'Seul un administrateur peut supprimer un paiement de vignette.'}), 403

    vehicle = Vehicle.query.get_or_404(vehicle_id)
    if not vehicle.vignette_payment_approved and not vehicle.vignette_last_paid_at:
        return jsonify({'error': "Ce véhicule n'a pas de paiement de vignette à supprimer."}), 400

    from app.models import VehicleHistory, Payment

    # Amendes incluses (regroupées) dans ce paiement -> redeviennent impayées
    bundled_fines = Fine.query.filter(
        Fine.vehicle_id == vehicle.id,
        Fine.paid == True,
        Fine.receipt_number.like(f'VIGN-{vehicle.id}-%')
    ).all()
    for f in bundled_fines:
        f.paid = False
        f.paid_at = None
        f.paid_by = None
        f.receipt_number = None

    # Reçu (utilisé par l'app citoyenne pour "Retélécharger un reçu")
    deleted_payment = False
    if vehicle.vignette_last_paid_at:
        candidates = Payment.query.filter(
            Payment.license_plate == vehicle.license_plate,
            Payment.paid_at == vehicle.vignette_last_paid_at,
        ).all()
        for p in candidates:
            try:
                payload = json.loads(p.fines or '{}')
            except (TypeError, ValueError):
                payload = {}
            if payload.get('type') == 'vignette_request' and payload.get('vehicle_id') == vehicle.id:
                db.session.delete(p)
                deleted_payment = True

    # Dernière ligne d'historique correspondant à ce paiement
    last_history = (VehicleHistory.query
                     .filter_by(vehicle_id=vehicle.id, action='Paiement vignette approuvé')
                     .order_by(VehicleHistory.created_at.desc())
                     .first())
    if last_history:
        db.session.delete(last_history)

    vehicle.vignette_payment_approved = False
    vehicle.vignette_payment_approved_at = None
    vehicle.vignette_payment_approved_by = None
    vehicle.vignette_payment_method = None
    vehicle.vignette_expiry = None
    vehicle.vignette_last_paid_at = None
    vehicle.vignette_last_paid_by = None
    vehicle.vignette_last_paid_vignette_amount = 0.0
    vehicle.vignette_last_paid_penalty_amount = 0.0
    vehicle.vignette_last_paid_fines_amount = 0.0
    vehicle.vignette_last_paid_qr_amount = 0.0
    vehicle.vignette_last_paid_total_amount = 0.0

    db.session.commit()
    return jsonify({
        'success': True,
        'vehicle': vehicle.to_dict(),
        'fines_reverted': len(bundled_fines),
        'payment_deleted': deleted_payment,
    })


@vehicle_bp.route('/<int:vehicle_id>/vignette/payment-request', methods=['POST'])
@login_required
@roles_required('agent_impot')
def request_vignette_payment(vehicle_id):
    """Create a pending vignette payment request for a vehicle without vignette.

    The expiry date is only applied after Mobile Money approval.
    """
    from app.models import VehicleHistory

    vehicle = Vehicle.query.get_or_404(vehicle_id)

    if vehicle.qr_pending_approval:
        return jsonify({'error': 'Ce véhicule est en attente de validation SmartDev. Aucune vignette ne peut être ajoutée pour l\'instant.'}), 403

    # Validation: VIN is required to add a vignette
    if not vehicle.vin or not str(vehicle.vin).strip():
        return jsonify({'error': 'Impossible d\'ajouter une vignette: le véhicule n\'a pas de VIN (Numéro de série) enregistré. Veuillez d\'abord ajouter le VIN du véhicule.'}), 400

    data = request.get_json() or request.form
    requested_expiry_value = data.get('vignette_expiry')

    if not requested_expiry_value:
        return jsonify({'error': "La date d'expiration est requise."}), 400

    try:
        requested_expiry = datetime.fromisoformat(requested_expiry_value)
    except Exception:
        return jsonify({'error': 'Format de date invalide.'}), 400

    if vehicle.vignette_expiry:
        return jsonify({'error': 'Ce véhicule a déjà une vignette. Utilisez le renouvellement.'}), 400

    vignette_price = float(calculate_vignette_price(vehicle) or 0.0)
    if vignette_price <= 0:
        return jsonify({
            'error': "Impossible d'ajouter une vignette: aucun tarif n'est disponible pour cette combinaison."
        }), 400

    now_time = now_comoros()
    vehicle.vignette_payment_requested_at = now_time
    vehicle.vignette_payment_requested_by = current_user.username if getattr(current_user, 'is_authenticated', False) else 'agent_impot'
    vehicle.vignette_payment_requested_expiry = requested_expiry
    vehicle.vignette_payment_approved = False
    vehicle.vignette_payment_approved_at = None
    vehicle.vignette_payment_approved_by = None
    vehicle.vignette_payment_method = None

    db.session.add(VehicleHistory(
        vehicle_id=vehicle.id,
        action='Demande de paiement vignette créée',
        officer=vehicle.vignette_payment_requested_by,
        notes=f"Date souhaitée: {requested_expiry.strftime('%Y-%m-%d')}"
    ))

    try:
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        from app.models import Payment

        pending_payload = {
            'type': 'vignette_request',
            'vehicle_id': vehicle.id,
            'requested_expiry': requested_expiry.isoformat(),
            'vignette_price': vignette_price
        }
        db.session.add(Payment(
            amount=vignette_price,
            currency='KMF',
            status='pending',
            license_plate=vehicle.license_plate,
            owner_name=vehicle.owner_name,
            payer_name=vehicle.vignette_payment_requested_by,
            payer_email=None,
            fines=json.dumps(pending_payload)
        ))
        db.session.commit()

        return jsonify({
            'ok': True,
            'message': 'Demande de paiement envoyée à Mobile Money (file de secours).',
            'vehicle': vehicle.to_dict(),
            'warning': str(exc)
        })

    return jsonify({
        'ok': True,
        'message': 'Demande de paiement envoyée à Mobile Money.',
        'vehicle': vehicle.to_dict()
    })


@vehicle_bp.route('/vignette-vehicles-without', methods=['GET'])
@login_required
@roles_required('agent_impot')
def get_vignette_vehicles_without():
    """Get vehicles without vignette for tax agents"""
    user_country = getattr(current_user, 'country', None)

    # Include vehicles that either have no vignette expiry OR are missing required fields
    query = Vehicle.query.filter(
        Vehicle.qr_pending_approval == False
    ).filter(or_(
        Vehicle.vignette_expiry.is_(None),
        Vehicle.fuel_type.is_(None), Vehicle.fuel_type == '',
        Vehicle.fiscal_class.is_(None), Vehicle.fiscal_class == '',
        Vehicle.cv_class.is_(None), Vehicle.cv_class == '',
        Vehicle.vin.is_(None), Vehicle.vin == ''
    ))

    if user_country:
        query = query.filter(Vehicle.owner_island == user_country)

    vehicles = query.order_by(Vehicle.license_plate).all()

    from app.models import VignetteRate
    all_active_rates = VignetteRate.query.filter(VignetteRate.is_active == True).all()
    vehicle_ids = [v.id for v in vehicles]
    unpaid_fines_by_vehicle = {}
    if vehicle_ids:
        for f in Fine.query.filter(Fine.vehicle_id.in_(vehicle_ids), Fine.paid == False).all():
            unpaid_fines_by_vehicle.setdefault(f.vehicle_id, []).append(f)

    vehicles_payload = []
    
    for vehicle in vehicles:
        vehicle_data = vehicle.to_dict()
        payment_request_pending = bool(get_pending_vignette_request_expiry(vehicle) and not getattr(vehicle, 'vignette_payment_approved', False))
        vehicle_data['vignette_payment_request_pending'] = payment_request_pending
        pending_expiry = get_pending_vignette_request_expiry(vehicle)
        vehicle_data['vignette_payment_requested_expiry'] = pending_expiry.isoformat() if pending_expiry else None
        vehicle_data['vignette_status'] = 'pending' if payment_request_pending and not vehicle.vignette_expiry else 'no_vignette'
        
        # Calculate vignette price based on vehicle attributes
        vignette_price = _vignette_price_from_rates(vehicle, all_active_rates)
        vehicle_data['vignette_price'] = vignette_price

        # QR activation is no longer bundled into the vignette payment — it's
        # handled separately via SmartTech.
        vehicle_data['qr_activation_price'] = 0
        vehicle_data['needs_qr_activation'] = vehicle.qr_code_expiry is None

        # Add unpaid fines amount
        unpaid_fines = unpaid_fines_by_vehicle.get(vehicle.id, [])
        total_fines_amount = sum(float(f.amount) if f.amount else 0 for f in unpaid_fines)
        vehicle_data['unpaid_fines_amount'] = total_fines_amount
        vehicle_data['unpaid_fines_count'] = len(unpaid_fines)

        vehicles_payload.append(vehicle_data)

    return jsonify({
        "vehicles": vehicles_payload,
        "total": len(vehicles_payload)
    })


@vehicle_bp.route('/vignette-finance-stats', methods=['GET'])
@login_required
@roles_required('agent_impot', 'administrateur')
def get_vignette_finance_stats():
    """Get finance statistics for vignettes"""
    # Get date range from query parameters
    start_date_str = request.args.get('start_date', '')
    end_date_str = request.args.get('end_date', '')
    
    now = now_comoros()
    
    # Default to last 30 days if no dates provided
    if not start_date_str:
        start_date = now - timedelta(days=30)
    else:
        try:
            start_date = datetime.fromisoformat(start_date_str)
        except:
            start_date = now - timedelta(days=30)
    start_date = ensure_comoros(start_date)
    
    if not end_date_str:
        end_date = now
    else:
        try:
            end_date = datetime.fromisoformat(end_date_str)
        except:
            end_date = now

    # Adjust end_date to include the entire day and ensure timezone
    end_date = end_date.replace(hour=23, minute=59, second=59)
    end_date = ensure_comoros(end_date)
    
    # Get user country filter
    user_country = getattr(current_user, 'country', None)
    
    # Count total active vignettes
    query_active = Vehicle.query.filter(Vehicle.vignette_expiry.isnot(None))
    if user_country:
        query_active = query_active.filter(Vehicle.owner_island == user_country)
    total_active_vignettes = query_active.count()
    
    # Count paid/renewed vignettes in selected period.
    # Prefer explicit vignette payment timestamp when available.
    query_renewed = Vehicle.query.filter(
        Vehicle.vignette_expiry.isnot(None),
        Vehicle.vignette_last_paid_at.isnot(None),
        Vehicle.vignette_last_paid_at >= start_date,
        Vehicle.vignette_last_paid_at <= end_date
    )
    if user_country:
        query_renewed = query_renewed.filter(Vehicle.owner_island == user_country)
    renewed_count = query_renewed.count()
    
    # Get all vehicles with vignettes to calculate revenue breakdown
    query_vehicles = Vehicle.query.filter(Vehicle.vignette_expiry.isnot(None))
    if user_country:
        query_vehicles = query_vehicles.filter(Vehicle.owner_island == user_country)
    vehicles = query_vehicles.all()
    
    # Calculate total penalties in date range
    total_penalties = 0.0
    total_vignette_revenue = 0.0
    total_fines = 0.0
    total_qr_revenue = 0.0
    
    for vehicle in vehicles:
        paid_at = getattr(vehicle, 'vignette_last_paid_at', None)
        if paid_at:
            try:
                paid_at = ensure_comoros(paid_at)
            except Exception:
                pass
        paid_in_range = bool(paid_at and start_date <= paid_at <= end_date)

        # Fallback for legacy rows that don't have last_paid fields populated yet
        if not paid_in_range and not paid_at and vehicle.updated_at:
            try:
                updated_at = ensure_comoros(vehicle.updated_at)
            except Exception:
                updated_at = vehicle.updated_at
            paid_in_range = start_date <= updated_at <= end_date

        if not paid_in_range:
            continue

        stored_vignette = float(getattr(vehicle, 'vignette_last_paid_vignette_amount', 0.0) or 0.0)
        stored_penalty = float(getattr(vehicle, 'vignette_last_paid_penalty_amount', 0.0) or 0.0)
        stored_fines = float(getattr(vehicle, 'vignette_last_paid_fines_amount', 0.0) or 0.0)
        stored_qr = float(getattr(vehicle, 'vignette_last_paid_qr_amount', 0.0) or 0.0)

        if stored_vignette == 0.0 and stored_penalty == 0.0 and stored_fines == 0.0:
            # Legacy fallback calculation
            stored_vignette = float(calculate_vignette_price(vehicle) or 0.0)
            if vehicle.vignette_expiry:
                try:
                    expiry = ensure_comoros(vehicle.vignette_expiry)
                except Exception:
                    expiry = vehicle.vignette_expiry
                if expiry < now:
                    days_late = (now - expiry).days
                    stored_penalty = float(calculate_penalty_amount(days_late) or 0.0)
                else:
                    stored_penalty = 0.0
            else:
                stored_penalty = 0.0

        total_vignette_revenue += stored_vignette
        total_penalties += stored_penalty
        total_fines += stored_fines
        total_qr_revenue += stored_qr

    # Calculate total revenue
    total_revenue = total_vignette_revenue + total_penalties + total_fines + total_qr_revenue
    
    return jsonify({
        'total_active_vignettes': total_active_vignettes,
        'renewed_vignettes': renewed_count,
        'total_penalties': round(total_penalties, 2),
        'total_vignette_revenue': round(total_vignette_revenue, 2),
        'total_fines': round(total_fines, 2),
        'total_qr_revenue': round(total_qr_revenue, 2),
        'total_revenue': round(total_revenue, 2),
        'date_range': {
            'start': start_date.isoformat(),
            'end': end_date.isoformat()
        }
    })


@vehicle_bp.route('/vignette-finance-vehicles', methods=['GET'])
@login_required
@roles_required('agent_impot', 'administrateur')
def get_vignette_finance_vehicles():
    """Get vehicles with finance details filtered by date range"""
    # Get date range from query parameters
    start_date_str = request.args.get('start_date', '')
    end_date_str = request.args.get('end_date', '')
    
    now = now_comoros()
    
    # Default to last 30 days if no dates provided
    if not start_date_str:
        start_date = now - timedelta(days=30)
    else:
        try:
            start_date = datetime.fromisoformat(start_date_str)
        except:
            start_date = now - timedelta(days=30)
    start_date = ensure_comoros(start_date)
    
    if not end_date_str:
        end_date = now
    else:
        try:
            end_date = datetime.fromisoformat(end_date_str)
        except:
            end_date = now

    # Adjust end_date to include the entire day and ensure timezone
    end_date = end_date.replace(hour=23, minute=59, second=59)
    end_date = ensure_comoros(end_date)
    
    # Get user country filter
    user_country = getattr(current_user, 'country', None)
    
    # Get all vehicles with vignettes
    query = Vehicle.query.filter(Vehicle.vignette_expiry.isnot(None))
    if user_country:
        query = query.filter(Vehicle.owner_island == user_country)
    
    vehicles = query.all()
    
    vehicles_data = []
    
    for vehicle in vehicles:
        paid_at = getattr(vehicle, 'vignette_last_paid_at', None)
        if paid_at:
            try:
                paid_at = ensure_comoros(paid_at)
            except Exception:
                pass
        paid_in_range = bool(paid_at and start_date <= paid_at <= end_date)

        # Fallback for legacy rows
        if not paid_in_range and not paid_at and vehicle.updated_at:
            try:
                updated_at = ensure_comoros(vehicle.updated_at)
            except Exception:
                updated_at = vehicle.updated_at
            paid_in_range = start_date <= updated_at <= end_date

        if not paid_in_range:
            continue

        vignette_price = float(getattr(vehicle, 'vignette_last_paid_vignette_amount', 0.0) or 0.0)
        penalty_amount = float(getattr(vehicle, 'vignette_last_paid_penalty_amount', 0.0) or 0.0)
        fines_amount = float(getattr(vehicle, 'vignette_last_paid_fines_amount', 0.0) or 0.0)
        qr_amount = float(getattr(vehicle, 'vignette_last_paid_qr_amount', 0.0) or 0.0)

        if vignette_price == 0.0 and penalty_amount == 0.0 and fines_amount == 0.0:
            vignette_price = float(calculate_vignette_price(vehicle) or 0.0)
            if vehicle.vignette_expiry:
                try:
                    expiry = ensure_comoros(vehicle.vignette_expiry)
                except Exception:
                    expiry = vehicle.vignette_expiry
                if expiry < now:
                    days_late = (now - expiry).days
                    penalty_amount = float(calculate_penalty_amount(days_late) or 0.0)

        payment_date_dt = paid_at or vehicle.updated_at
        try:
            if payment_date_dt:
                payment_date_dt = ensure_comoros(payment_date_dt)
                payment_date = payment_date_dt.strftime('%Y-%m-%d')
            else:
                payment_date = '-'
        except Exception:
            payment_date = payment_date_dt.strftime('%Y-%m-%d') if payment_date_dt else '-'

        total = vignette_price + penalty_amount + fines_amount + qr_amount

        vehicles_data.append({
            'license_plate': vehicle.license_plate,
            'payment_date': payment_date,
            'vignette_price': round(vignette_price, 2),
            'penalty_amount': round(penalty_amount, 2),
            'fines_amount': round(fines_amount, 2),
            'qr_amount': round(qr_amount, 2),
            'total': round(total, 2),
            'updated_at': payment_date_dt.strftime('%Y-%m-%d %H:%M:%S') if payment_date_dt else None
        })

    return jsonify(vehicles_data)


@vehicle_bp.route('/vignette-daily-report', methods=['GET'])
@login_required
@roles_required('agent_impot', 'administrateur')
def get_vignette_daily_report():
    """Get daily report for vignettes with printable format"""
    # Get date from query parameter
    date_str = request.args.get('date', '')
    
    if not date_str:
        return jsonify({'error': 'Date parameter required'}), 400
    
    try:
        report_date = datetime.fromisoformat(date_str)
    except:
        return jsonify({'error': 'Invalid date format'}), 400

    # Set date range for the entire day and ensure Comoros timezone
    start_date = ensure_comoros(report_date.replace(hour=0, minute=0, second=0))
    end_date = ensure_comoros(report_date.replace(hour=23, minute=59, second=59))
    
    # Get user country filter
    user_country = getattr(current_user, 'country', None)
    
    # Get all vehicles with vignettes
    query = Vehicle.query.filter(Vehicle.vignette_expiry.isnot(None))
    if user_country:
        query = query.filter(Vehicle.owner_island == user_country)
    
    vehicles = query.all()
    
    vehicles_data = []
    total_paid = 0
    total_revenue = 0.0
    total_penalties = 0.0
    total_qr = 0.0
    total_fines = 0.0
    
    now = now_comoros()
    
    for vehicle in vehicles:
        paid_at = getattr(vehicle, 'vignette_last_paid_at', None)
        if paid_at:
            try:
                paid_at = ensure_comoros(paid_at)
            except Exception:
                pass
        paid_in_range = bool(paid_at and start_date <= paid_at <= end_date)

        # Fallback for legacy rows
        if not paid_in_range and not paid_at and vehicle.updated_at:
            try:
                updated_at = ensure_comoros(vehicle.updated_at)
            except Exception:
                updated_at = vehicle.updated_at
            paid_in_range = start_date <= updated_at <= end_date

        if not paid_in_range:
            continue

        vignette_price = float(getattr(vehicle, 'vignette_last_paid_vignette_amount', 0.0) or 0.0)
        penalty_amount = float(getattr(vehicle, 'vignette_last_paid_penalty_amount', 0.0) or 0.0)
        fines_amount = float(getattr(vehicle, 'vignette_last_paid_fines_amount', 0.0) or 0.0)
        qr_amount = float(getattr(vehicle, 'vignette_last_paid_qr_amount', 0.0) or 0.0)

        if vignette_price == 0.0 and penalty_amount == 0.0 and fines_amount == 0.0:
            vignette_price = float(calculate_vignette_price(vehicle) or 0.0)
            if vehicle.vignette_expiry:
                try:
                    expiry = ensure_comoros(vehicle.vignette_expiry)
                except Exception:
                    expiry = vehicle.vignette_expiry
                if expiry < now:
                    days_late = (now - expiry).days
                    penalty_amount = float(calculate_penalty_amount(days_late) or 0.0)

        payment_date_dt = paid_at or vehicle.updated_at
        try:
            if payment_date_dt:
                payment_date_dt = ensure_comoros(payment_date_dt)
                payment_date = payment_date_dt.strftime('%Y-%m-%d')
            else:
                payment_date = '-'
        except Exception:
            payment_date = payment_date_dt.strftime('%Y-%m-%d') if payment_date_dt else '-'

        total = vignette_price + penalty_amount + fines_amount + qr_amount

        vehicles_data.append({
            'license_plate': vehicle.license_plate,
            'payment_date': payment_date,
            'vignette_price': round(vignette_price, 2),
            'penalty_amount': round(penalty_amount, 2),
            'fines_amount': round(fines_amount, 2),
            'qr_amount': round(qr_amount, 2),
            'total': round(total, 2),
            'updated_at': payment_date_dt.strftime('%Y-%m-%d %H:%M:%S') if payment_date_dt else None
        })

        total_paid += 1
        total_revenue += vignette_price
        total_penalties += penalty_amount
        total_fines += fines_amount
        total_qr += qr_amount
    
    return jsonify({
        'date': date_str,
        'total_paid': total_paid,
        'total_revenue': round(total_revenue + total_qr, 2),
        'total_penalties': round(total_penalties, 2),
        'total_fines': round(total_fines, 2),
        'total_qr': round(total_qr, 2),
        'vehicles': vehicles_data
    })


@vehicle_bp.route('/mobile-money-archive', methods=['GET'])
@login_required
@roles_required('mobile_money_agent', 'administrateur', 'dgrtr')
def get_mobile_money_archive():
    """Return archived paid fines and paid vignettes for Mobile Money agents.

    Paid fines that were already included in a vignette payment are kept only in the
    vignette archive section, not in the direct fines archive.
    """
    if getattr(current_user, 'role', None) == 'mobile_money_agent' and not current_user.has_mm_section('archive'):
        abort(403)
    start_date_str = request.args.get('start_date', '')
    end_date_str = request.args.get('end_date', '')
    show_all = request.args.get('all', '').lower() == 'true'

    now = now_comoros()
    if show_all:
        start_date = None
        end_date = None
    else:
        if start_date_str:
            try:
                start_date = datetime.fromisoformat(start_date_str)
            except Exception:
                start_date = now - timedelta(days=30)
        else:
            start_date = now - timedelta(days=30)

        if end_date_str:
            try:
                end_date = datetime.fromisoformat(end_date_str)
            except Exception:
                end_date = now
        else:
            end_date = now

        end_date = end_date.replace(hour=23, minute=59, second=59)
    user_country = getattr(current_user, 'country', None)

    # Mobile Money agents default to their own island; 'Toutes les îles'
    # (island_scope=all) shows every island, like before this restriction existed.
    if (getattr(current_user, 'role', None) == 'mobile_money_agent'
            and request.args.get('island_scope', 'mine') == 'all'):
        user_country = None

    # Show transactions made by mobile_money_agent accounts OR from the citizen app (Huri Money).
    # Exclude only payments made by other system roles (admin, policier, judiciaire, etc.).
    mobile_agent_usernames = [
        u.username for u in User.query.filter_by(role='mobile_money_agent').all()
    ]
    other_system_usernames = [
        u.username for u in User.query.filter(
            User.role.notin_(['mobile_money_agent'])
        ).all()
    ]

    # Direct paid fines: mobile agent OR citizen app (paid_by not a system user).
    fines_filters = [
        Fine.paid == True,
        Fine.paid_at.isnot(None),
    ]
    if start_date:
        fines_filters.append(Fine.paid_at >= start_date)
    if end_date:
        fines_filters.append(Fine.paid_at <= end_date)
    if other_system_usernames:
        fines_filters.append(db.or_(
            Fine.paid_by.in_(mobile_agent_usernames),
            Fine.paid_by.notin_(other_system_usernames),
        ))
    else:
        fines_filters.append(Fine.paid_by.isnot(None))
    fines_query = Fine.query.filter(*fines_filters)
    if user_country:
        fines_query = fines_query.join(Vehicle).filter(Vehicle.owner_island == user_country)

    direct_paid_fines = []
    direct_fines_total = 0.0
    for fine in fines_query.order_by(Fine.paid_at.desc()).all():
        if fine.receipt_number and str(fine.receipt_number).startswith('VIGN-'):
            continue
        raw_paid_by = fine.paid_by or '-'
        if raw_paid_by not in mobile_agent_usernames and not raw_paid_by.startswith('App Citoyen /'):
            paid_by_display = f'App Citoyen / {raw_paid_by}'
        else:
            paid_by_display = raw_paid_by
        direct_paid_fines.append({
            'id': fine.id,
            'license_plate': fine.vehicle.license_plate if fine.vehicle else '-',
            'owner_name': fine.vehicle.owner_name if fine.vehicle else '-',
            'amount': float(fine.amount or 0.0),
            'reason': fine.reason,
            'receipt_number': fine.receipt_number,
            'paid_at': fine.paid_at.isoformat() if fine.paid_at else None,
            'paid_by': paid_by_display,
        })
        direct_fines_total += float(fine.amount or 0.0)

    # Vignettes: mobile agent OR citizen app (vignette_last_paid_by not a system user).
    vignette_filters = [Vehicle.vignette_last_paid_at.isnot(None)]
    if start_date:
        vignette_filters.append(Vehicle.vignette_last_paid_at >= start_date)
    if end_date:
        vignette_filters.append(Vehicle.vignette_last_paid_at <= end_date)
    if other_system_usernames:
        vignette_filters.append(db.or_(
            Vehicle.vignette_last_paid_by.in_(mobile_agent_usernames),
            Vehicle.vignette_last_paid_by.notin_(other_system_usernames),
        ))
    else:
        vignette_filters.append(Vehicle.vignette_last_paid_by.isnot(None))
    vignette_query = Vehicle.query.filter(*vignette_filters)
    if user_country:
        vignette_query = vignette_query.filter(Vehicle.owner_island == user_country)

    vignette_archive = []
    vignette_total = 0.0
    vignette_penalties = 0.0
    vignette_included_fines = 0.0
    for vehicle in vignette_query.order_by(Vehicle.vignette_last_paid_at.desc()).all():
        vignette_price = float(getattr(vehicle, 'vignette_last_paid_vignette_amount', 0.0) or 0.0)
        penalty_amount = float(getattr(vehicle, 'vignette_last_paid_penalty_amount', 0.0) or 0.0)
        fines_amount = float(getattr(vehicle, 'vignette_last_paid_fines_amount', 0.0) or 0.0)
        qr_amount = float(getattr(vehicle, 'vignette_last_paid_qr_amount', 0.0) or 0.0)
        total_amount = float(getattr(vehicle, 'vignette_last_paid_total_amount', 0.0) or (vignette_price + penalty_amount + fines_amount + qr_amount))

        vignette_archive.append({
            'vehicle_id': vehicle.id,
            'license_plate': vehicle.license_plate,
            'owner_name': vehicle.owner_name,
            'owner_island': vehicle.owner_island,
            'paid_at': vehicle.vignette_last_paid_at.isoformat() if vehicle.vignette_last_paid_at else None,
            'vignette_price': vignette_price,
            'penalty_amount': penalty_amount,
            'fines_amount': fines_amount,
            'qr_amount': qr_amount,
            'total_amount': total_amount,
            'approved_by': (lambda raw: f'App Citoyen / {raw}' if raw and raw not in mobile_agent_usernames and not raw.startswith('App Citoyen /') else (raw or '-'))(vehicle.vignette_last_paid_by or vehicle.vignette_payment_approved_by),
            'payment_method': vehicle.vignette_payment_method,
            'receipt_number': f"VIGN-{vehicle.id}-{int(vehicle.vignette_last_paid_at.timestamp())}" if vehicle.vignette_last_paid_at else None,
            'included_fines': float(fines_amount),
        })
        vignette_total += vignette_price
        vignette_penalties += penalty_amount
        vignette_included_fines += fines_amount

    # Cartes grises payées via mobile money (statut en_attente ou signee)
    from app.models import CarteGrise
    cg_paid_at_expr = func.coalesce(CarteGrise.paid_at, CarteGrise.signature_requested_at)
    cg_filters = [
        CarteGrise.status.in_(['en_attente', 'signee']),
        CarteGrise.signature_requested_at.isnot(None),
    ]
    if start_date:
        cg_filters.append(cg_paid_at_expr >= start_date)
    if end_date:
        cg_filters.append(cg_paid_at_expr <= end_date)
    cg_query = CarteGrise.query.filter(*cg_filters).join(Vehicle)
    if user_country:
        cg_query = cg_query.filter(Vehicle.owner_island == user_country)

    cg_archive = []
    cg_total = 0.0
    for cg in cg_query.order_by(cg_paid_at_expr.desc()).all():
        v = cg.vehicle
        amount = float(cg.prix or 0.0)
        effective_paid_at = cg.paid_at or cg.signature_requested_at
        cg_archive.append({
            'id': cg.id,
            'license_plate': v.license_plate if v else '-',
            'owner_name': v.owner_name if v else '-',
            'owner_island': v.owner_island if v else '-',
            'amount': amount,
            'paid_at': effective_paid_at.isoformat() if effective_paid_at else None,
            'paid_by': cg.paid_by or '-',
            'receipt_number': cg.receipt_number or '-',
            'status': cg.status,
            'signed_at': cg.signed_at.strftime('%d/%m/%Y %H:%M') if cg.signed_at else None,
        })
        cg_total += amount

    # Visites techniques payées (rendez-vous confirmés — app citoyen ou agent Huri Money)
    from app.models import TechnicalInspectionAppointment
    vt_filters = [TechnicalInspectionAppointment.status == 'confirmed']
    if start_date:
        vt_filters.append(TechnicalInspectionAppointment.paid_at >= start_date)
    if end_date:
        vt_filters.append(TechnicalInspectionAppointment.paid_at <= end_date)
    vt_query = TechnicalInspectionAppointment.query.filter(*vt_filters).join(Vehicle)
    if user_country:
        vt_query = vt_query.filter(Vehicle.owner_island == user_country)

    vt_archive = []
    vt_total = 0.0
    for appt in vt_query.order_by(TechnicalInspectionAppointment.paid_at.desc()).all():
        v = appt.vehicle
        amount = float(appt.price_kmf or 0.0)
        vt_archive.append({
            'id': appt.id,
            'license_plate': v.license_plate if v else '-',
            'owner_name': v.owner_name if v else '-',
            'owner_island': v.owner_island if v else '-',
            'appointment_date': appt.appointment_date.strftime('%d/%m/%Y') if appt.appointment_date else '-',
            'appointment_time': appt.appointment_time,
            'amount': amount,
            'paid_at': appt.paid_at.isoformat() if appt.paid_at else None,
            'channel': appt.channel,
            'paid_by': 'App Citoyen' if appt.channel == 'app_citoyen' else (appt.recorded_by or 'Agent Huri Money'),
        })
        vt_total += amount

    # Amendes de permis payées (mobile agent ou app citoyen)
    from app.models import LicenseFine
    lf_filters = [
        LicenseFine.paid == True,
        LicenseFine.paid_at.isnot(None),
    ]
    if start_date:
        lf_filters.append(LicenseFine.paid_at >= start_date)
    if end_date:
        lf_filters.append(LicenseFine.paid_at <= end_date)
    if other_system_usernames:
        lf_filters.append(db.or_(
            LicenseFine.paid_by.in_(mobile_agent_usernames),
            LicenseFine.paid_by.notin_(other_system_usernames),
        ))
    else:
        lf_filters.append(LicenseFine.paid_by.isnot(None))
    lf_query = LicenseFine.query.filter(*lf_filters)

    license_fine_archive = []
    license_fines_total = 0.0
    for lf in lf_query.order_by(LicenseFine.paid_at.desc()).all():
        raw_paid_by = lf.paid_by or '-'
        if raw_paid_by not in mobile_agent_usernames and not raw_paid_by.startswith('App Citoyen /'):
            paid_by_display = f'App Citoyen / {raw_paid_by}'
        else:
            paid_by_display = raw_paid_by
        lic = lf.license
        holder_name = f"{lic.holder_firstname or ''} {lic.holder_name or ''}".strip() if lic else '-'
        license_fine_archive.append({
            'id': lf.id,
            'license_number': lic.license_number if lic else '-',
            'holder_name': holder_name or '-',
            'reason_label': lf.reason_label,
            'receipt_number': lf.receipt_number,
            'amount': float(lf.amount or 0.0),
            'paid_at': lf.paid_at.isoformat() if lf.paid_at else None,
            'paid_by': paid_by_display,
        })
        license_fines_total += float(lf.amount or 0.0)

    # Licences Professionnelles payées (agent Mobile Money uniquement)
    from app.models import LicenceProRequest, LICENCE_PRO_ACTIVITES
    lp_filters = [
        LicenceProRequest.paid == True,
        LicenceProRequest.paid_at.isnot(None),
    ]
    if start_date:
        lp_filters.append(LicenceProRequest.paid_at >= start_date)
    if end_date:
        lp_filters.append(LicenceProRequest.paid_at <= end_date)
    lp_query = LicenceProRequest.query.filter(*lp_filters)

    licence_pro_archive = []
    licence_pro_total = 0.0
    for lp in lp_query.order_by(LicenceProRequest.paid_at.desc()).all():
        lic = lp.license
        holder_name = f"{lic.holder_firstname or ''} {lic.holder_name or ''}".strip() if lic else '-'
        licence_pro_archive.append({
            'id': lp.id,
            'lp_number': lp.lp_number,
            'holder_name': holder_name or '-',
            'holder_island': lic.holder_island if lic else None,
            'activite_label': LICENCE_PRO_ACTIVITES.get(lp.activite_type, {}).get('label', ''),
            'receipt_number': lp.receipt_number,
            'amount': float(lp.amount or 0.0),
            'paid_at': lp.paid_at.isoformat() if lp.paid_at else None,
            'paid_by': lp.paid_by or '-',
        })
        licence_pro_total += float(lp.amount or 0.0)

    # Dossiers de nouveaux permis payés (agent Mobile Money uniquement)
    from app.models import LicenseDossier
    ld_filters = [
        LicenseDossier.paid == True,
        LicenseDossier.paid_at.isnot(None),
    ]
    if start_date:
        ld_filters.append(LicenseDossier.paid_at >= start_date)
    if end_date:
        ld_filters.append(LicenseDossier.paid_at <= end_date)
    ld_query = LicenseDossier.query.filter(*ld_filters)

    dossier_permis_archive = []
    dossier_permis_total = 0.0
    for ld in ld_query.order_by(LicenseDossier.paid_at.desc()).all():
        dossier_permis_archive.append({
            'id': ld.id,
            'dossier_number': ld.dossier_number or '-',
            'nin': ld.nin or '-',
            'telephone': ld.telephone or '-',
            'country': ld.country or '-',
            'receipt_number': ld.receipt_number,
            'amount': float(ld.amount or 0.0),
            'paid_at': ld.paid_at.isoformat() if ld.paid_at else None,
            'paid_by': ld.paid_by or '-',
        })
        dossier_permis_total += float(ld.amount or 0.0)

    return jsonify({
        'start_date': start_date.isoformat() if start_date else None,
        'end_date': end_date.isoformat() if end_date else None,
        'totals': {
            'direct_fines_count': len(direct_paid_fines),
            'direct_fines_total': round(direct_fines_total, 2),
            'vignettes_count': len(vignette_archive),
            'vignette_total': round(vignette_total, 2),
            'vignette_penalties_total': round(vignette_penalties, 2),
            'vignette_included_fines_total': round(vignette_included_fines, 2),
            'cg_count': len(cg_archive),
            'cg_total': round(cg_total, 2),
            'vt_count': len(vt_archive),
            'vt_total': round(vt_total, 2),
            'license_fines_count': len(license_fine_archive),
            'license_fines_total': round(license_fines_total, 2),
            'licence_pro_count': len(licence_pro_archive),
            'licence_pro_total': round(licence_pro_total, 2),
            'dossier_permis_count': len(dossier_permis_archive),
            'dossier_permis_total': round(dossier_permis_total, 2),
            'overall_total': round(direct_fines_total + vignette_total + vignette_penalties + vignette_included_fines + cg_total + vt_total + license_fines_total + licence_pro_total + dossier_permis_total, 2),
        },
        'direct_paid_fines': direct_paid_fines,
        'vignette_archive': vignette_archive,
        'cg_archive': cg_archive,
        'vt_archive': vt_archive,
        'license_fine_archive': license_fine_archive,
        'licence_pro_archive': licence_pro_archive,
        'dossier_permis_archive': dossier_permis_archive,
    })


@login_required
@roles_required('administrateur')
def init_vignettes():
    """Initialize vignette expiry dates for vehicles without them"""
    # List of license plates to initialize
    license_plates = ['106CA73', '361AA73', '097AC73', '514AC73', '516AC73', '929BA73']
    
    # Get all vehicles matching these plates
    vehicles = Vehicle.query.filter(Vehicle.license_plate.in_(license_plates)).all()
    
    updated = 0
    skipped = 0
    results = []
    
    # Set different expiry dates based on status (some expired, some active, some expiring)
    from datetime import datetime, timedelta
    now = now_comoros()
    
    # Mix of expired, expiring, and active dates
    expiry_dates = [
        now - timedelta(days=60),    # 106CA73 - expired 60 days ago
        now - timedelta(days=10),    # 361AA73 - expired 10 days ago
        now + timedelta(days=15),    # 097AC73 - expiring in 15 days
        now + timedelta(days=25),    # 514AC73 - expiring in 25 days
        now + timedelta(days=120),   # 516AC73 - active (4 months)
        now + timedelta(days=200),   # 929BA73 - active (6+ months)
    ]
    
    for i, vehicle in enumerate(vehicles):
        if vehicle.vignette_expiry is None:
            vehicle.vignette_expiry = expiry_dates[i]
            db.session.add(vehicle)
            updated += 1
            results.append({
                'license_plate': vehicle.license_plate,
                'vignette_expiry': vehicle.vignette_expiry.strftime('%Y-%m-%d'),
                'status': 'updated'
            })
        else:
            skipped += 1
            results.append({
                'license_plate': vehicle.license_plate,
                'vignette_expiry': vehicle.vignette_expiry.strftime('%Y-%m-%d'),
                'status': 'already_has_vignette'
            })
    
    # Save changes
    if updated > 0:
        db.session.commit()
    
    return jsonify({
        "updated": updated,
        "skipped": skipped,
        "total": len(vehicles),
        "results": results
    })


@vehicle_bp.route('/search-by-license-plate', methods=['GET'])
@login_required
def search_vehicle_by_license_plate():
    """Search for a vehicle by license plate"""
    license_plate = request.args.get('license_plate', '').strip()
    
    if not license_plate:
        return jsonify({"error": "license_plate required"}), 400
    
    vehicle = Vehicle.query.filter_by(license_plate=license_plate).first()
    
    if not vehicle:
        return jsonify({"error": "Vehicle not found"}), 404
    
    # For insurance accounts, only return if vehicle is from their island
    if isinstance(current_user, InsuranceAccount):
        if vehicle.owner_island != current_user.insurance.island:
            return jsonify({"error": "Vehicle is not from your insurance island"}), 403

    has_unpaid_fines = vehicle_has_unpaid_fines(vehicle.id)
    block_reason = get_vehicle_block_reason_for_insurance(vehicle)
    has_active_insurance = bool(block_reason and not has_unpaid_fines and vehicle.insurance_company)
    unpaid_fine = fine_to_block_payload(get_first_unpaid_fine(vehicle.id))
    
    return jsonify({
        "vehicle": vehicle.to_dict(),
        "has_active_insurance": has_active_insurance,
        "has_unpaid_fines": has_unpaid_fines,
        "can_add_to_insurance": block_reason is None,
        "active_insurance_company": vehicle.insurance_company if has_active_insurance else None,
        "block_reason": block_reason,
        "unpaid_fine": unpaid_fine,
        "message": block_reason or ""
    }), 200




@vehicle_bp.route('/reports/expired', methods=['GET'])
@login_required
def get_expired_insurance_report():
    """Get report of vehicles with expired insurance (insurance accounts only)"""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Not an insurance account"}), 403
    
    from datetime import datetime
    now_dt = now_comoros()
    today = now_dt.date() if hasattr(now_dt, 'date') else now_dt.replace(tzinfo=None).date()
    
    # Get vehicles with expired insurance assigned to this account
    vehicles = Vehicle.query.filter(
        Vehicle.insurance_company == current_user.insurance.company_name,
        Vehicle.owner_island == current_user.insurance.island,
        Vehicle.insurance_expiry < today
    ).all()
    
    result = {
        "report_type": "Assurances Expirées",
        "generated_at": now_comoros().isoformat(),
        "insurance_company": current_user.insurance.company_name,
        "count": len(vehicles),
        "vehicles": [v.to_dict() for v in vehicles]
    }
    
    return jsonify(result), 200


@vehicle_bp.route('/reports/expiring-soon', methods=['GET'])
@login_required
def get_expiring_soon_report():
    """Get report of vehicles with insurance expiring in 30 days (insurance accounts only)"""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Not an insurance account"}), 403
    
    from datetime import datetime, timedelta
    now_dt = now_comoros()
    today = now_dt.date() if hasattr(now_dt, 'date') else now_dt.replace(tzinfo=None).date()
    thirty_days = today + timedelta(days=30)
    
    # Get vehicles with insurance expiring in next 30 days
    vehicles = Vehicle.query.filter(
        Vehicle.insurance_company == current_user.insurance.company_name,
        Vehicle.owner_island == current_user.insurance.island,
        Vehicle.insurance_expiry >= today,
        Vehicle.insurance_expiry <= thirty_days
    ).order_by(Vehicle.insurance_expiry).all()
    
    result = {
        "report_type": "Assurances Expirant Bientôt (30 jours)",
        "generated_at": now_comoros().isoformat(),
        "insurance_company": current_user.insurance.company_name,
        "count": len(vehicles),
        "vehicles": [v.to_dict() for v in vehicles]
    }
    
    return jsonify(result), 200


@vehicle_bp.route('/reports/all-vehicles', methods=['GET'])
@login_required
def get_all_vehicles_report():
    """Get comprehensive report of all vehicles (insurance accounts only)"""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Not an insurance account"}), 403
    
    # Get all vehicles assigned to this account
    vehicles = Vehicle.query.filter(
        Vehicle.insurance_company == current_user.insurance.company_name,
        Vehicle.owner_island == current_user.insurance.island
    ).order_by(Vehicle.license_plate).all()
    
    result = {
        "report_type": "Tous les Véhicules",
        "generated_at": now_comoros().isoformat(),
        "insurance_company": current_user.insurance.company_name,
        "count": len(vehicles),
        "vehicles": [v.to_dict() for v in vehicles]
    }
    
    return jsonify(result), 200


@vehicle_bp.route('/reports/activity', methods=['GET'])
@login_required
def get_activity_report():
    """Activity report by month: QR activations and renewals for insurance account vehicles."""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Not an insurance account"}), 403

    import calendar as _cal
    from datetime import datetime
    from app.timezone_utils import COMOROS_TZ
    from app.models import QRCodePayment

    month_param = request.args.get('month')
    if not month_param:
        from app.timezone_utils import now_comoros
        month_param = now_comoros().strftime('%Y-%m')

    try:
        year, month = map(int, month_param.split('-'))
    except (ValueError, AttributeError):
        return jsonify({"error": "Invalid month format. Use YYYY-MM"}), 400

    last_day = _cal.monthrange(year, month)[1]
    start_dt = datetime(year, month, 1, 0, 0, 0, tzinfo=COMOROS_TZ)
    end_dt   = datetime(year, month, last_day, 23, 59, 59, tzinfo=COMOROS_TZ)

    # Vehicles belonging to this insurance account
    assignments = VehicleInsuranceAssignment.query.filter_by(
        insurance_account_id=current_user.id
    ).all()
    vehicle_ids = [a.vehicle_id for a in assignments]

    if not vehicle_ids:
        payments = []
    else:
        payments = QRCodePayment.query.filter(
            QRCodePayment.vehicle_id.in_(vehicle_ids),
            QRCodePayment.status == 'paid',
            QRCodePayment.paid_at >= start_dt,
            QRCodePayment.paid_at <= end_dt,
        ).order_by(QRCodePayment.paid_at.desc()).all()

    # Deduplicate: keep only the most recent payment per vehicle (payments already sorted desc)
    seen = set()
    vehicles_data = []
    for p in payments:
        if p.vehicle_id in seen or not p.vehicle:
            continue
        seen.add(p.vehicle_id)
        v = p.vehicle
        vehicles_data.append({
            'license_plate': v.license_plate,
            'owner_name':    v.owner_name or '—',
            'vehicle_type':  v.vehicle_type or '—',
            'owner_island':  v.owner_island or '—',
            'owner_phone':   v.owner_phone or '—',
            'usage_type':    v.usage_type or '—',
            'payment_type':  p.payment_type,
            'paid_at':       p.paid_at.strftime('%d/%m/%Y %H:%M') if p.paid_at else '—',
        })

    activation_count = sum(1 for v in vehicles_data if v['payment_type'] == 'activation')
    renewal_count    = sum(1 for v in vehicles_data if v['payment_type'] == 'renewal')

    from app.timezone_utils import now_comoros
    return jsonify({
        "report_type":       "Rapport d'Activité",
        "generated_at":      now_comoros().isoformat(),
        "insurance_company": current_user.insurance.company_name,
        "month":             month_param,
        "activation_count":  activation_count,
        "renewal_count":     renewal_count,
        "count":             len(vehicles_data),
        "vehicles":          vehicles_data,
    }), 200


@vehicle_bp.route('/reports/statistics', methods=['GET'])
@login_required
def get_statistics_report():
    """Get statistics report (insurance accounts only)"""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Not an insurance account"}), 403
    
    from datetime import datetime, timedelta
    today = now_comoros().date()
    
    # Total vehicles
    total = Vehicle.query.filter(
        Vehicle.insurance_company == current_user.insurance.company_name,
        Vehicle.owner_island == current_user.insurance.island
    ).count()
    
    # Expired
    expired = Vehicle.query.filter(
        Vehicle.insurance_company == current_user.insurance.company_name,
        Vehicle.owner_island == current_user.insurance.island,
        Vehicle.insurance_expiry < today
    ).count()
    
    # Expiring in 30 days
    thirty_days = today + timedelta(days=30)
    expiring_soon = Vehicle.query.filter(
        Vehicle.insurance_company == current_user.insurance.company_name,
        Vehicle.owner_island == current_user.insurance.island,
        Vehicle.insurance_expiry >= today,
        Vehicle.insurance_expiry <= thirty_days
    ).count()
    
    # Active (not expired and not expiring soon)
    active = Vehicle.query.filter(
        Vehicle.insurance_company == current_user.insurance.company_name,
        Vehicle.owner_island == current_user.insurance.island,
        Vehicle.insurance_expiry > thirty_days
    ).count()
    
    # By vehicle type
    by_type = {}
    types = Vehicle.query.filter(
        Vehicle.insurance_company == current_user.insurance.company_name,
        Vehicle.owner_island == current_user.insurance.island
    ).with_entities(Vehicle.vehicle_type).distinct().all()
    
    for (vtype,) in types:
        count = Vehicle.query.filter(
            Vehicle.insurance_company == current_user.insurance.company_name,
            Vehicle.owner_island == current_user.insurance.island,
            Vehicle.vehicle_type == vtype
        ).count()
        by_type[vtype] = count
    
    result = {
        "report_type": "Statistiques",
        "generated_at": now_comoros().isoformat(),
        "insurance_company": current_user.insurance.company_name,
        "statistics": {
            "total_vehicles": total,
            "expired": expired,
            "expiring_soon": expiring_soon,
            "active": active,
            "by_type": by_type
        }
    }
    
    return jsonify(result), 200


@vehicle_bp.route('/uninsured', methods=['GET'])
@login_required
def get_uninsured_vehicles():
    """Get all vehicles without insurance or with expired insurance on the same island (insurance accounts only)"""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Not an insurance account"}), 403
    
    # Get the island from the insurance company
    insurance_island = current_user.insurance.island
    now_dt = now_comoros()
    now_dt_naive = now_dt.replace(tzinfo=None) if getattr(now_dt, 'tzinfo', None) else now_dt
    
    # Get all vehicles with NO insurance company OR expired insurance on the same island
    uninsured = Vehicle.query.filter(
        Vehicle.qr_pending_approval == False,
        ((Vehicle.insurance_company == None) | (Vehicle.insurance_company == '') | (Vehicle.insurance_expiry < now_dt_naive)) &
        (Vehicle.owner_island == insurance_island)
    ).order_by(Vehicle.license_plate).all()
    
    block_info = get_insurance_block_info_for_vehicles(uninsured)
    uninsured_payload = []
    for vehicle in uninsured:
        vehicle_data = vehicle.to_dict()
        info = block_info.get(vehicle.id, {})
        vehicle_data['has_unpaid_fines'] = info.get('has_unpaid_fines', False)
        vehicle_data['block_reason'] = info.get('block_reason')
        vehicle_data['unpaid_fine'] = info.get('unpaid_fine')
        vehicle_data['has_valid_technical_inspection'] = info.get('has_valid_technical_inspection', False)
        uninsured_payload.append(vehicle_data)

    return jsonify({
        "vehicles": uninsured_payload
    })


@vehicle_bp.route('/assign-to-insurance', methods=['POST'])
@login_required
def assign_vehicle_to_insurance():
    """Assign an uninsured vehicle to the current insurance account"""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Not an insurance account"}), 403
    
    data = request.get_json()
    vehicle_id = data.get('vehicle_id')
    insurance_expiry = data.get('insurance_expiry')
    usage_type = (data.get('usage_type') or '').strip() or None
    driver_license_numbers = [n.strip().upper() for n in (data.get('driver_license_numbers') or []) if n and n.strip()]

    if not vehicle_id:
        return jsonify({"error": "vehicle_id required"}), 400
    if not driver_license_numbers:
        return jsonify({"error": "Au moins un numéro de permis conducteur est requis"}), 400
    
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    
    # Check if vehicle is on the same island as insurance company
    if vehicle.owner_island != current_user.insurance.island:
        return jsonify({"error": "Vehicle must be on the same island as your insurance company"}), 400

    try:
        qr_expired = vehicle.is_qr_code_expired()
    except Exception:
        qr_expired = False
    if vehicle.status == 'inactive' or qr_expired:
        return jsonify({"error": "Impossible d'ajouter ce véhicule: il est inactif ou son QR code est expiré."}), 400

    vt_message = get_vehicle_technical_inspection_block_message(vehicle)
    if vt_message:
        return jsonify({"error": vt_message}), 400

    # Allow reassignment when existing insurance is expired.
    now_dt = now_comoros()
    now_dt_naive = now_dt.replace(tzinfo=None) if getattr(now_dt, 'tzinfo', None) else now_dt
    has_insurance_company = bool(vehicle.insurance_company and vehicle.insurance_company.strip())
    expiry_dt = vehicle.insurance_expiry
    expiry_dt_naive = expiry_dt.replace(tzinfo=None) if (expiry_dt and getattr(expiry_dt, 'tzinfo', None)) else expiry_dt
    insurance_is_expired = bool(expiry_dt_naive and expiry_dt_naive < now_dt_naive)
    if has_insurance_company and not insurance_is_expired:
        return jsonify({"error": "Vehicle already has an active insurance assigned"}), 400
    
    try:
        # Update vehicle with insurance company name
        vehicle.insurance_company = current_user.insurance.company_name

        # Update usage type if provided
        old_usage = vehicle.usage_type
        if usage_type:
            vehicle.usage_type = usage_type

        # Update insurance expiry if provided
        if insurance_expiry:
            try:
                from datetime import datetime
                vehicle.insurance_expiry = datetime.fromisoformat(insurance_expiry)
            except Exception:
                pass
        
        # Transfer ownership to the current insurance account.
        VehicleInsuranceAssignment.query.filter_by(vehicle_id=vehicle.id).delete()
        assignment = VehicleInsuranceAssignment(
            vehicle_id=vehicle.id,
            insurance_account_id=current_user.id,
            assigned_by=current_user.username,
            notes='Assigned by insurance account',
            driver_license_numbers=json.dumps(driver_license_numbers)
        )
        db.session.add(assignment)

        # Historique usage si modifié
        if usage_type and usage_type != old_usage:
            from app.models import VehicleHistory
            db.session.add(VehicleHistory(
                vehicle_id=vehicle.id,
                action='Usage modifié',
                officer=current_user.username,
                notes=f"Usage: {old_usage or '—'} → {usage_type}"
            ))

        db.session.commit()
        return jsonify({
            "success": True,
            "message": "Vehicle assigned successfully",
            "vehicle": vehicle.to_dict()
        }), 200
        
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500


@vehicle_bp.route('/<int:vehicle_id>/assignment-licenses', methods=['PATCH'])
@login_required
def update_assignment_licenses(vehicle_id):
    """Update driver license numbers on an insurance assignment (insurance accounts only)."""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Not an insurance account"}), 403
    assignment = VehicleInsuranceAssignment.query.filter_by(
        vehicle_id=vehicle_id, insurance_account_id=current_user.id
    ).first_or_404()
    data = request.get_json() or {}
    nums = [n.strip().upper() for n in (data.get('driver_license_numbers') or []) if n and n.strip()]
    if not nums:
        return jsonify({"error": "Au moins un numéro de permis conducteur est requis"}), 400
    assignment.driver_license_numbers = json.dumps(nums)
    db.session.commit()
    return jsonify({"success": True, "driver_license_numbers": nums})


@vehicle_bp.route('/check-driver-license', methods=['GET'])
@login_required
def check_driver_license():
    """Check whether a driver license number exists. Used by insurance account forms."""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Forbidden"}), 403
    num = (request.args.get('number') or '').strip().upper()
    if not num:
        return jsonify({"exists": False}), 200
    from app.models import DriverLicense
    lic = DriverLicense.query.filter_by(license_number=num).first()
    if lic:
        return jsonify({
            "exists": True,
            "holder": f"{lic.holder_firstname or ''} {lic.holder_name}".strip(),
            "status": lic.status,
            "is_expired": lic.is_expired
        })
    return jsonify({"exists": False})


@vehicle_bp.route('/driver-license-preview', methods=['GET'])
@login_required
def driver_license_preview():
    """Return license data for the Côté A preview modal (insurance accounts only)."""
    if not isinstance(current_user, InsuranceAccount):
        return jsonify({"error": "Forbidden"}), 403
    num = (request.args.get('number') or '').strip().upper()
    if not num:
        return jsonify({"error": "number required"}), 400
    # Security: number must be registered on one of this account's vehicles
    assignments = VehicleInsuranceAssignment.query.filter_by(insurance_account_id=current_user.id).all()
    allowed = set()
    for a in assignments:
        if a.driver_license_numbers:
            try:
                allowed.update(json.loads(a.driver_license_numbers))
            except Exception:
                pass
    if num not in allowed:
        return jsonify({"error": "Permis non autorisé"}), 403
    from app.models import DriverLicense, LicenseSetting
    from dateutil.relativedelta import relativedelta
    lic = DriverLicense.query.filter_by(license_number=num).first()
    if not lic:
        return jsonify({"error": "Permis introuvable"}), 404
    settings = LicenseSetting.get()
    computed_expiry = None
    if lic.type_permis == 'temporaire' and not lic.expiry_date and lic.issue_date:
        computed_expiry = lic.issue_date + relativedelta(months=(settings.temp_validity_months or 12))
    category_details = parse_category_details(lic)
    holder_cats = [c.strip() for c in lic.categories.split(',') if c.strip()] if lic.categories else []
    display_cats = [c for c in holder_cats if c != 'P']
    expiry = lic.expiry_date or computed_expiry
    return jsonify({
        "license_number":        lic.license_number,
        "holder_name":           lic.holder_name or '',
        "holder_firstname":      lic.holder_firstname or '',
        "holder_island":         lic.holder_island or '',
        "centre_immatriculation":lic.centre_immatriculation or '',
        "type_permis":           lic.type_permis or '',
        "issue_date":            lic.issue_date.strftime('%d/%m/%Y') if lic.issue_date else None,
        "expiry_date":           expiry.strftime('%d/%m/%Y') if expiry else None,
        "status":                lic.status,
        "is_expired":            lic.is_expired,
        "is_pro":                'P' in holder_cats,
        "categories":            display_cats,
        "category_details":      category_details,
        "photo_url":             _cloud_url(lic.photo_filename, 'license_photos'),
    })


# ==================== VEHICLE INSURANCE ASSIGNMENT ====================

@vehicle_bp.route('/assignments', methods=['GET'])
@login_required
def get_vehicle_assignments():
    """Get vehicle assignments
    - Administrateur: see all assignments
    - Insurance accounts: see only their assignments
    """
    if hasattr(current_user, 'role') and current_user.role == 'administrateur':
        assignments = VehicleInsuranceAssignment.query.order_by(VehicleInsuranceAssignment.assigned_at.desc()).all()
    elif isinstance(current_user, InsuranceAccount):
        assignments = VehicleInsuranceAssignment.query.filter_by(insurance_account_id=current_user.id).all()
    else:
        return jsonify({"error": "Forbidden"}), 403
    
    return jsonify({
        "assignments": [a.to_dict() for a in assignments]
    })


@vehicle_bp.route('/assignments', methods=['POST'])
@login_required
def create_vehicle_assignment():
    """Assign a vehicle to an insurance account (admin or the insurance account itself)"""
    is_admin = hasattr(current_user, 'role') and current_user.role == 'administrateur'
    is_insurance = isinstance(current_user, InsuranceAccount)
    if not is_admin and not is_insurance:
        return jsonify({"error": "Forbidden"}), 403

    data = request.get_json() or {}
    vehicle_id = data.get('vehicle_id')
    insurance_account_id = data.get('insurance_account_id')

    if not vehicle_id or not insurance_account_id:
        return jsonify({"error": "vehicle_id and insurance_account_id are required"}), 400

    # Insurance accounts can only create assignments for themselves
    if is_insurance and insurance_account_id != current_user.id:
        return jsonify({"error": "Forbidden"}), 403

    vehicle = Vehicle.query.get_or_404(vehicle_id)
    account = InsuranceAccount.query.get_or_404(insurance_account_id)

    if is_insurance:
        vt_message = get_vehicle_technical_inspection_block_message(vehicle)
        if vt_message:
            return jsonify({"error": vt_message}), 400

    driver_nums = [n.strip().upper() for n in (data.get('driver_license_numbers') or []) if n and n.strip()]
    if not driver_nums:
        return jsonify({"error": "Au moins un numéro de permis conducteur est requis"}), 400

    # Update existing assignment if one already exists
    existing = VehicleInsuranceAssignment.query.filter_by(
        vehicle_id=vehicle_id,
        insurance_account_id=insurance_account_id
    ).first()
    if existing:
        existing.driver_license_numbers = json.dumps(driver_nums)
        existing.notes = data.get('notes', existing.notes or '')
        db.session.commit()
        return jsonify(existing.to_dict()), 200

    assignment = VehicleInsuranceAssignment(
        vehicle_id=vehicle_id,
        insurance_account_id=insurance_account_id,
        assigned_by=current_user.username,
        notes=data.get('notes', ''),
        driver_license_numbers=json.dumps(driver_nums)
    )
    db.session.add(assignment)
    db.session.commit()
    return jsonify(assignment.to_dict()), 201


@vehicle_bp.route('/assignments/<int:assignment_id>', methods=['DELETE'])
@login_required
def delete_vehicle_assignment(assignment_id):
    """Delete a vehicle assignment (admin only)"""
    if not hasattr(current_user, 'role') or current_user.role != 'administrateur':
        return jsonify({"error": "Forbidden"}), 403
    
    assignment = VehicleInsuranceAssignment.query.get_or_404(assignment_id)
    db.session.delete(assignment)
    db.session.commit()
    
    return jsonify({"message": "Assignment deleted successfully"})


# ============= VIGNETTE SETTINGS ROUTES =============

@main_bp.route('/vignette-settings')
@login_required
@roles_required('agent_impot', 'administrateur')
def vignette_settings():
    """Page for managing vignette rates and penalties (tax agents only)"""
    return render_template('vignette_settings.html')


@main_bp.route('/vignette-finance')
@login_required
@roles_required('agent_impot', 'administrateur')
def vignette_finance():
    """Finance page showing vignette statistics"""
    return render_template('vignette_finance.html')


@main_bp.route('/vignette-daily-report')
@login_required
@roles_required('agent_impot', 'administrateur')
def vignette_daily_report():
    """Daily report page for printable vignette report"""
    return render_template('vignette_daily_report.html')


@main_bp.route('/vignette-daily-report-print')
@login_required
@roles_required('agent_impot', 'administrateur')
def vignette_daily_report_print():
    """Clean print version of daily report without base.html"""
    return render_template('vignette_daily_report_print.html')


@vehicle_bp.route('/vehicle-options', methods=['GET'])
@login_required
@roles_required('agent_impot', 'administrateur')
def get_vehicle_options():
    """Get available vehicle types, usage types, and fuel types"""
    # Get unique values from vehicles table
    vehicle_types = db.session.query(Vehicle.vehicle_type).distinct().filter(
        Vehicle.vehicle_type.isnot(None)
    ).order_by(Vehicle.vehicle_type).all()
    
    usage_types = db.session.query(Vehicle.usage_type).distinct().filter(
        Vehicle.usage_type.isnot(None)
    ).order_by(Vehicle.usage_type).all()
    
    fuel_types = db.session.query(Vehicle.fuel_type).distinct().filter(
        Vehicle.fuel_type.isnot(None)
    ).order_by(Vehicle.fuel_type).all()
    
    return jsonify({
        'vehicle_types': [v[0] for v in vehicle_types],
        'usage_types': [u[0] for u in usage_types],
        'fuel_types': [f[0] for f in fuel_types]
    })


@vehicle_bp.route('/vignette-rates', methods=['GET'])
@login_required
@roles_required('agent_impot', 'administrateur')
def get_vignette_rates():
    """Get all vignette rates"""
    from app.models import VignetteRate
    rates = VignetteRate.query.filter_by(is_active=True).all()
    return jsonify({
        'rates': [r.to_dict() for r in rates],
        'total': len(rates)
    })


@vehicle_bp.route('/vignette-rates', methods=['POST'])
@login_required
@roles_required('agent_impot', 'administrateur')
def create_vignette_rate():
    """Create a new vignette rate"""
    from app.models import VignetteRate
    data = request.get_json() or {}
    
    rate = VignetteRate(
        fiscal_class=data.get('fiscal_class'),
        cv_class=data.get('cv_class'),
        fuel_type=data.get('fuel_type'),
        vehicle_age_min=data.get('vehicle_age_min', 0),
        vehicle_age_max=data.get('vehicle_age_max'),
        price_kmf=data.get('price_kmf'),
        annual_ds=data.get('annual_ds', 1000),
        description=data.get('description'),
        is_active=True
    )
    db.session.add(rate)
    db.session.commit()
    
    return jsonify(rate.to_dict()), 201


@vehicle_bp.route('/vignette-rates/<int:rate_id>', methods=['PUT'])
@login_required
@roles_required('agent_impot', 'administrateur')
def update_vignette_rate(rate_id):
    """Update a vignette rate"""
    from app.models import VignetteRate
    rate = VignetteRate.query.get_or_404(rate_id)
    data = request.get_json() or {}
    
    if 'fiscal_class' in data:
        rate.fiscal_class = data.get('fiscal_class')
    if 'cv_class' in data:
        rate.cv_class = data.get('cv_class')
    if 'fuel_type' in data:
        rate.fuel_type = data.get('fuel_type')
    if 'vehicle_age_min' in data:
        rate.vehicle_age_min = data.get('vehicle_age_min')
    if 'vehicle_age_max' in data:
        rate.vehicle_age_max = data.get('vehicle_age_max')
    if 'price_kmf' in data:
        rate.price_kmf = data.get('price_kmf')
    if 'annual_ds' in data:
        rate.annual_ds = data.get('annual_ds')
    if 'description' in data:
        rate.description = data.get('description')
    if 'is_active' in data:
        rate.is_active = data.get('is_active')
    
    db.session.commit()
    return jsonify(rate.to_dict())


@vehicle_bp.route('/vignette-rates/<int:rate_id>', methods=['DELETE'])
@login_required
@roles_required('agent_impot', 'administrateur')
def delete_vignette_rate(rate_id):
    """Delete (deactivate) a vignette rate"""
    from app.models import VignetteRate
    rate = VignetteRate.query.get_or_404(rate_id)
    rate.is_active = False
    db.session.commit()
    
    return jsonify({"message": "Rate deleted successfully"})


# Penalty Rates

@vehicle_bp.route('/penalty-rates', methods=['GET'])
@login_required
@roles_required('agent_impot', 'administrateur')
def get_penalty_rates():
    """Get all penalty rates"""
    from app.models import PenaltyRate
    rates = PenaltyRate.query.filter_by(is_active=True).order_by(PenaltyRate.days_late_min).all()
    return jsonify({
        'rates': [r.to_dict() for r in rates],
        'total': len(rates)
    })


@vehicle_bp.route('/penalty-rates', methods=['POST'])
@login_required
@roles_required('agent_impot', 'administrateur')
def create_penalty_rate():
    """Create a new penalty rate"""
    from app.models import PenaltyRate
    data = request.get_json() or {}
    
    rate = PenaltyRate(
        days_late_min=data.get('days_late_min'),
        days_late_max=data.get('days_late_max'),
        penalty_per_day=data.get('penalty_per_day'),
        description=data.get('description'),
        is_active=True
    )
    db.session.add(rate)
    db.session.commit()
    
    return jsonify(rate.to_dict()), 201


@vehicle_bp.route('/penalty-rates/<int:rate_id>', methods=['PUT'])
@login_required
@roles_required('agent_impot', 'administrateur')
def update_penalty_rate(rate_id):
    """Update a penalty rate"""
    from app.models import PenaltyRate
    rate = PenaltyRate.query.get_or_404(rate_id)
    data = request.get_json() or {}
    
    if 'days_late_min' in data:
        rate.days_late_min = data.get('days_late_min')
    if 'days_late_max' in data:
        rate.days_late_max = data.get('days_late_max')
    if 'penalty_per_day' in data:
        rate.penalty_per_day = data.get('penalty_per_day')
    if 'description' in data:
        rate.description = data.get('description')
    if 'is_active' in data:
        rate.is_active = data.get('is_active')
    
    db.session.commit()
    return jsonify(rate.to_dict())


@vehicle_bp.route('/penalty-rates/<int:rate_id>', methods=['DELETE'])
@login_required
@roles_required('agent_impot', 'administrateur')
def delete_penalty_rate(rate_id):
    """Delete (deactivate) a penalty rate"""
    from app.models import PenaltyRate
    rate = PenaltyRate.query.get_or_404(rate_id)
    rate.is_active = False
    db.session.commit()
    
    return jsonify({"message": "Penalty rate deleted successfully"})


@vehicle_bp.route('/vignette-settings', methods=['GET'])
@login_required
@roles_required('agent_impot', 'administrateur')
def get_vignette_settings():
    """Get global vignette settings."""
    from app.models import VignetteSetting
    setting = VignetteSetting.get()
    return jsonify(setting.to_dict())


@vehicle_bp.route('/vignette-settings', methods=['PUT'])
@login_required
@roles_required('agent_impot', 'administrateur')
def update_vignette_settings():
    """Update global vignette settings."""
    from app.models import VignetteSetting
    from datetime import date
    data = request.get_json() or {}
    setting = VignetteSetting.get()

    raw_date = data.get('renewal_opening_date')
    if raw_date:
        try:
            setting.renewal_opening_date = date.fromisoformat(raw_date)
        except ValueError:
            return jsonify({'error': 'Format de date invalide. Utilisez YYYY-MM-DD.'}), 400
    else:
        setting.renewal_opening_date = None

    setting.updated_by = current_user.username if current_user.is_authenticated else None
    db.session.commit()
    return jsonify({'message': 'Paramètres mis à jour.', **setting.to_dict()})


# ============= HURI MONEY DESTINATION SETTINGS =============

@main_bp.route('/payment-settings')
@login_required
@roles_required('administrateur')
def payment_settings():
    """Page for configuring which Huri Money account receives each payment type's revenue."""
    return render_template('payment_settings.html')


@vehicle_bp.route('/payment-settings', methods=['GET'])
@login_required
@roles_required('administrateur')
def get_payment_settings():
    from app.models import HuriDestinationSetting
    setting = HuriDestinationSetting.get()
    return jsonify(setting.to_dict())


_PAYMENT_PHONE_FIELD_LABELS = {
    'fine_phone': 'Amendes',
    'vignette_phone': 'Vignette',
    'carte_grise_phone': 'Carte grise',
    'permis_phone': 'Permis de conduire',
    'visite_technique_phone': 'Visite technique',
}


@vehicle_bp.route('/payment-settings', methods=['PUT'])
@login_required
@roles_required('administrateur')
def update_payment_settings():
    """Request a change to a destination phone number. The change is NOT applied here —
    a confirmation code is emailed to a fixed, server-side-only address
    (PAYMENT_CHANGE_APPROVAL_EMAIL env var, not editable via the web app), and must be
    confirmed via /payment-settings/confirm before it takes effect. This keeps the
    approval channel outside the in-app account system, so a single compromised or
    malicious admin account cannot redirect payment revenue on its own."""
    from app.models import HuriDestinationSetting, PendingPhoneChange
    from app.email_service import send_approval_email
    import random

    data = request.get_json() or {}
    setting = HuriDestinationSetting.get()
    username = current_user.username if current_user.is_authenticated else None

    known_fields = ('fine_phone', 'vignette_phone', 'carte_grise_phone', 'permis_phone', 'visite_technique_phone')
    field = next((f for f in known_fields if f in data), None)
    if not field:
        return jsonify({'error': 'Aucun champ à modifier.'}), 400
    new_value = (data.get(field) or '').strip() or None
    current_value = getattr(setting, field)

    if new_value == current_value:
        return jsonify({'message': 'Aucun changement.', **setting.to_dict()})

    code = f"{random.randint(0, 999999):06d}"
    pending = PendingPhoneChange(
        field=field,
        old_value=current_value,
        new_value=new_value,
        requested_by=username,
        expires_at=now_comoros() + timedelta(minutes=15),
    )
    pending.set_code(code)

    label = _PAYMENT_PHONE_FIELD_LABELS[field]
    subject = f"Confirmation requise : changement numéro {label}"
    body = (
        f"{username or 'Un administrateur'} demande de changer le numéro Huri Money « {label} » :\n\n"
        f"  Ancien numéro : {current_value or '—'}\n"
        f"  Nouveau numéro : {new_value or '—'}\n\n"
        f"Code de confirmation : {code}\n\n"
        f"Ce code expire dans 15 minutes. Si vous n'êtes pas à l'origine de cette demande, "
        f"ne communiquez pas ce code et vérifiez le compte administrateur concerné."
    )
    email_result = send_approval_email(subject, body)
    if not email_result.get('success'):
        return jsonify({'error': f"Impossible d'envoyer le code de confirmation : {email_result.get('message')}"}), 503

    db.session.add(pending)
    db.session.commit()

    return jsonify({
        'pending': True,
        'change_id': pending.id,
        'message': 'Un code de confirmation a été envoyé. Saisissez-le pour valider le changement.',
    })


@vehicle_bp.route('/payment-settings/confirm', methods=['POST'])
@login_required
@roles_required('administrateur')
def confirm_payment_settings_change():
    """Apply a pending phone number change once the emailed confirmation code is verified."""
    from app.models import HuriDestinationSetting, HuriDestinationPhoneHistory, PendingPhoneChange

    data = request.get_json() or {}
    try:
        change_id = int(data.get('change_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'Demande de changement invalide.'}), 400
    code = str(data.get('code') or '').strip()

    pending = PendingPhoneChange.query.get(change_id)
    if not pending or pending.consumed:
        return jsonify({'error': 'Demande de changement introuvable ou déjà traitée.'}), 404

    if pending.is_expired:
        return jsonify({'error': 'Ce code a expiré. Veuillez recommencer.'}), 400

    if pending.attempts >= PendingPhoneChange.MAX_ATTEMPTS:
        return jsonify({'error': 'Trop de tentatives. Veuillez recommencer.'}), 400

    if not code or not pending.check_code(code):
        pending.attempts += 1
        db.session.commit()
        remaining = max(PendingPhoneChange.MAX_ATTEMPTS - pending.attempts, 0)
        return jsonify({'error': f'Code incorrect. {remaining} tentative(s) restante(s).'}), 400

    setting = HuriDestinationSetting.get()
    db.session.add(HuriDestinationPhoneHistory(
        field=pending.field, old_value=pending.old_value, new_value=pending.new_value, changed_by=pending.requested_by
    ))
    setattr(setting, pending.field, pending.new_value)
    setattr(setting, f'{pending.field}_updated_at', now_comoros())
    setattr(setting, f'{pending.field}_updated_by', pending.requested_by)

    pending.consumed = True
    db.session.commit()

    return jsonify({'message': 'Changement confirmé et appliqué.', **setting.to_dict()})


@vehicle_bp.route('/payment-settings/history', methods=['GET'])
@login_required
@roles_required('administrateur')
def get_payment_settings_history():
    from app.models import HuriDestinationPhoneHistory
    field = request.args.get('field', '').strip()
    if field not in ('fine_phone', 'vignette_phone', 'qr_renewal_phone', 'carte_grise_phone', 'permis_phone', 'visite_technique_phone'):
        return jsonify({'error': 'Champ invalide'}), 400
    entries = (HuriDestinationPhoneHistory.query
               .filter_by(field=field)
               .order_by(HuriDestinationPhoneHistory.changed_at.desc())
               .all())
    return jsonify([e.to_dict() for e in entries])


# Vehicle Transfers - Citizen API

@main_bp.route('/api/vehicle-transfers', methods=['POST'])
@jwt_required()
def submit_vehicle_transfer():
    """Submit a vehicle transfer request (citizen endpoint)"""
    from app.models import VehicleTransfer
    import os
    from werkzeug.utils import secure_filename
    
    try:
        # Get vehicle ID from JWT (identity is stored as str(vehicle.id))
        vehicle_id = get_jwt_identity()
        if not vehicle_id:
            return jsonify({'error': 'Invalid token: missing vehicle_id'}), 401
        try:
            vehicle_id = int(vehicle_id)
        except (TypeError, ValueError):
            return jsonify({'error': 'Invalid token: vehicle_id must be an integer'}), 401

        # Verify vehicle exists
        vehicle = Vehicle.query.get(vehicle_id)
        if not vehicle:
            return jsonify({'error': 'Vehicle not found'}), 404
        
        # Get form data
        transfer_type = (request.form.get('transfer_type') or '').strip()
        new_owner_phone = (request.form.get('new_owner_phone') or '').strip()
        new_owner_name = (request.form.get('new_owner_name') or '').strip()
        transfer_reason = (request.form.get('transfer_reason') or '').strip()
        
        # Validate required fields
        if not transfer_type or not new_owner_phone or not new_owner_name:
            return jsonify({'error': 'Missing required fields: transfer_type, new_owner_phone, new_owner_name'}), 400
        
        # Validate transfer_type
        if transfer_type not in ['sale', 'gift', 'inheritance', 'other']:
            return jsonify({'error': 'Invalid transfer_type'}), 400
        
        # Validate required reason for 'other' type
        if transfer_type == 'other' and not transfer_reason:
            return jsonify({'error': 'Reason required for transfer type "other"'}), 400
        
        # Check for existing pending transfer
        existing_transfer = VehicleTransfer.query.filter_by(
            vehicle_id=vehicle_id,
            status='pending'
        ).first()

        if existing_transfer:
            return jsonify({'error': 'A transfer request is already pending for this vehicle'}), 409

        # Handle optional identity document
        identity_document_path = None
        if 'identity_document' in request.files:
            file = request.files['identity_document']
            if file and file.filename:
                allowed_extensions = {'pdf', 'jpg', 'jpeg', 'png', 'gif'}
                if not ('.' in file.filename and file.filename.rsplit('.', 1)[1].lower() in allowed_extensions):
                    return jsonify({'error': 'Invalid file type. Allowed: PDF, JPG, PNG, GIF'}), 400

                from app.cloudinary_utils import is_cloudinary_enabled, upload_file as cloud_upload
                if is_cloudinary_enabled():
                    identity_document_path = cloud_upload(file, 'vehicle_transfers')
                else:
                    upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'vehicle_transfers')
                    os.makedirs(upload_dir, exist_ok=True)
                    filename = secure_filename(f"{vehicle_id}_{now_comoros().timestamp()}_{file.filename}")
                    file.save(os.path.join(upload_dir, filename))
                    identity_document_path = os.path.join('vehicle_transfers', filename)

        # Create transfer record
        transfer = VehicleTransfer(
            vehicle_id=vehicle_id,
            current_owner_phone=vehicle.owner_phone or '',
            new_owner_phone=new_owner_phone,
            new_owner_name=new_owner_name,
            transfer_type=transfer_type,
            reason=transfer_reason or None,
            identity_document_path=identity_document_path,
            status='pending',
            created_at=now_comoros()
        )

        db.session.add(transfer)
        db.session.commit()

        return jsonify({
            'message': 'Transfer request submitted successfully',
            'transfer': transfer.to_dict()
        }), 201
        
    except Exception as e:
        print(f'Error submitting transfer: {str(e)}')
        return jsonify({'error': f'Server error: {str(e)}'}), 500


# Route removed — handled by api_bp in api.py (supports both session and JWT auth)


# ─────────────────────────────────────────────────────────────
#  DGRTR — Gestion des comptes
# ─────────────────────────────────────────────────────────────

def _is_dgrtr_director():
    """True if the current user is admin OR dgrtr directeur_general."""
    if current_user.role == 'administrateur':
        return True
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_general':
        return True
    return False


@main_bp.route('/dgrtr/comptes')
@roles_required('administrateur', 'dgrtr')
def dgrtr_comptes():
    if not _is_dgrtr_director():
        abort(403)
    return render_template('dgrtr_comptes.html')


@main_bp.route('/api/dgrtr-users')
@roles_required('administrateur', 'dgrtr')
def api_dgrtr_users():
    if not _is_dgrtr_director():
        return jsonify({'error': 'Accès refusé'}), 403
    users = User.query.filter(
        User.role.in_(['dgrtr', 'judiciaire'])
    ).order_by(User.created_at.desc()).all()
    out = []
    for u in users:
        out.append({
            'id': u.id,
            'username': u.username,
            'full_name': u.full_name or '',
            'role': u.role,
            'dgrtr_type': u.dgrtr_type or 'employe',
            'country': u.country or '',
            'is_active': bool(u.is_active),
            'created_at': u.created_at.strftime('%d/%m/%Y'),
        })
    return jsonify(out)


# ─────────────────────────────────────────────────────────────
#  DGRTR — Cartes Grises
# ─────────────────────────────────────────────────────────────

def _require_cg_access():
    """Allow directeur_regional and directeur_general; block all other dgrtr types."""
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_regional', 'directeur_general'):
        abort(403)


def _require_dr_only():
    """Allow directeur_regional and directeur_general; block all other dgrtr types."""
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) not in ('directeur_regional', 'directeur_general'):
        abort(403)


def _block_directeur_general():
    """Directeur général is excluded from the Cartes Grises management page and its reports
    (rapport CG, rapport VT) — those stay directeur_regional-only. DG keeps the combined
    Recettes page (read-only revenue figures)."""
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_general':
        abort(403)


def _require_dgrtr_staff():
    """Block directeur_regional from the A4 license print action — that one stays
    directeur_technique-exclusive (consistent with step 7 being hidden from them
    in the dossier workflow). /licenses and /dgrtr-dashboard no longer call this."""
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional':
        abort(403)

@main_bp.route('/dgrtr/cartes-grises')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def dgrtr_cartes_grises():
    _require_cg_access()
    _block_directeur_general()
    return render_template('dgrtr_cartes_grises.html')


@main_bp.route('/dgrtr/cartes-grises/<int:vehicle_id>/print')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def dgrtr_carte_grise_print(vehicle_id):
    _require_cg_access()
    _block_directeur_general()
    from app.models import Vehicle, CarteGrise, CarteGriseSetting
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    cg = CarteGrise.query.filter_by(vehicle_id=vehicle_id).first()
    if not cg or cg.status != 'signee':
        from flask import abort
        abort(403)
    island = vehicle.owner_island or 'Grande Comore'
    cg_settings = CarteGriseSetting.get(island)

    # Generate vehicle QR code as base64 PNG
    vehicle_qr_data_uri = None
    if vehicle.track_token:
        try:
            import qrcode, io, base64 as _b64
            _qr = qrcode.QRCode(box_size=5, border=2)
            _qr.add_data(f'VEHICLE_TRACK:{vehicle.track_token}')
            _qr.make(fit=True)
            _img = _qr.make_image(fill_color='black', back_color='white')
            _buf = io.BytesIO()
            _img.save(_buf, format='PNG')
            vehicle_qr_data_uri = 'data:image/png;base64,' + _b64.b64encode(_buf.getvalue()).decode()
        except Exception:
            pass

    from datetime import timedelta
    date_expiration = None
    if cg.date_emission and cg_settings.duree_validite:
        date_expiration = cg.date_emission + timedelta(days=cg_settings.duree_validite)

    return render_template('dgrtr_carte_grise_print.html',
                           vehicle=vehicle, cg=cg,
                           cg_settings=cg_settings,
                           vehicle_qr_data_uri=vehicle_qr_data_uri,
                           date_expiration=date_expiration)


@main_bp.route('/dgrtr/parametres-cg')
@roles_required('administrateur')
def dgrtr_parametres_cg():
    return render_template('dgrtr_parametres_cg.html')


@main_bp.route('/api/dgrtr/cartes-grises/search')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def dgrtr_cg_search():
    _require_cg_access()
    _block_directeur_general()
    from app.models import Vehicle, CarteGrise
    q = request.args.get('q', '').strip()
    query = Vehicle.query.filter(Vehicle.qr_pending_approval == False)
    if q:
        query = query.filter(
            db.or_(
                Vehicle.license_plate.ilike(f'%{q}%'),
                Vehicle.owner_name.ilike(f'%{q}%'),
                Vehicle.owner_phone.ilike(f'%{q}%'),
            )
        )
    query = apply_island_filter(query, Vehicle.owner_island)
    limit = int(request.args.get('limit', 200))
    vehicles = query.order_by(Vehicle.created_at.desc()).limit(limit).all()
    results = []
    for v in vehicles:
        d = {
            'id': v.id,
            'license_plate': v.license_plate,
            'owner_name': v.owner_name,
            'owner_phone': v.owner_phone or '',
            'owner_address': v.owner_address or '',
            'vehicle_type': v.vehicle_type or '',
            'make': v.make or '',
            'model': v.model or '',
            'year': v.year or '',
            'fuel_type': v.fuel_type or '',
            'cv_class': v.cv_class or '',
            'nombre_chevaux': v.nombre_chevaux if v.nombre_chevaux is not None else None,
            'vin': v.vin or '',
            'has_carte_grise': v.carte_grise is not None,
            'carte_grise': v.carte_grise.to_dict() if v.carte_grise else None,
        }
        results.append(d)
    return jsonify(results)


@main_bp.route('/api/dgrtr/cartes-grises/<int:vehicle_id>', methods=['GET', 'POST', 'PUT'])
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def dgrtr_cg_vehicle(vehicle_id):
    _require_cg_access()
    _block_directeur_general()
    from app.models import Vehicle, CarteGrise
    from datetime import date
    vehicle = Vehicle.query.get_or_404(vehicle_id)

    if request.method == 'GET':
        cg = vehicle.carte_grise
        return jsonify(cg.to_dict() if cg else {})

    data = request.get_json() or {}
    cg = vehicle.carte_grise
    if cg is None:
        cg = CarteGrise(vehicle_id=vehicle_id, created_by=current_user.username)
        db.session.add(cg)

    # date_emission, prix and civilite are editable from the CG page modal
    raw_civilite = (data.get('civilite') or '').strip()
    if raw_civilite in ('Mr', 'Mme', 'Mlle'):
        cg.civilite = raw_civilite
    if 'date_emission' in data:
        raw_date = (data.get('date_emission') or '').strip()
        if raw_date:
            try:
                cg.date_emission = date.fromisoformat(raw_date)
            except ValueError:
                cg.date_emission = None
        else:
            cg.date_emission = None

    raw_chevaux = data.get('nombre_chevaux')
    if raw_chevaux is not None and raw_chevaux != '':
        try:
            nb_cv = int(float(str(raw_chevaux)))
            cg.nombre_chevaux = nb_cv
        except (ValueError, TypeError):
            pass
    elif 'nombre_chevaux' in data:
        cg.nombre_chevaux = None

    if 'carte_bleue' in data:
        cg.carte_bleue = bool(data['carte_bleue'])

    if 'qr_price' in data:
        try:
            cg.qr_price = max(0, int(data['qr_price']))
        except (ValueError, TypeError):
            cg.qr_price = 0

    nb_cv = cg.nombre_chevaux or 0
    cg.prix = 3000 + nb_cv * 1000 + (2500 if cg.carte_bleue else 0) + (cg.qr_price or 0)

    cg.updated_at = now_comoros()
    db.session.commit()

    try:
        from app.models import UserHistory
        db.session.add(UserHistory(
            user_id=current_user.id,
            action='Carte grise modifiée',
            details=f'Véhicule {vehicle.license_plate} - {vehicle.owner_name}'
        ))
        db.session.commit()
    except Exception as e:
        print(f'Error logging carte grise update: {e}')

    return jsonify({'success': True, 'carte_grise': cg.to_dict()})


@main_bp.route('/api/dgrtr/cartes-grises/<int:vehicle_id>/request-signature', methods=['POST'])
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def dgrtr_cg_request_signature(vehicle_id):
    _require_cg_access()
    _block_directeur_general()
    from app.models import CarteGrise, Vehicle
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    cg = vehicle.carte_grise
    if not cg:
        return jsonify({'error': 'Carte grise non trouvée'}), 404
    if cg.status in ('signee', 'en_attente_paiement', 'en_attente'):
        return jsonify({'error': 'Demande déjà envoyée'}), 400
    cg.status = 'en_attente_paiement'
    cg.signature_requested_at = now_comoros()
    cg.signature_requested_by = current_user.username
    db.session.commit()

    try:
        from app.models import UserHistory
        db.session.add(UserHistory(
            user_id=current_user.id,
            action='Signature carte grise demandée',
            details=f'Véhicule {vehicle.license_plate} - {vehicle.owner_name}'
        ))
        db.session.commit()
    except Exception as e:
        print(f'Error logging carte grise signature request: {e}')

    return jsonify({'success': True, 'carte_grise': cg.to_dict()})


@main_bp.route('/api/dgrtr/cartes-grises/<int:vehicle_id>/sign', methods=['POST'])
@roles_required('administrateur', 'dgrtr')
def dgrtr_cg_sign(vehicle_id):
    # Only DT, DR can sign — not employe, not directeur_general
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) in ('employe', 'directeur_general'):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import CarteGrise, Vehicle
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    cg = vehicle.carte_grise
    if not cg:
        return jsonify({'error': 'Carte grise non trouvée'}), 404
    cg.status = 'signee'
    cg.signed_at = now_comoros()
    cg.signed_by = current_user.username
    db.session.commit()

    try:
        from app.models import UserHistory
        db.session.add(UserHistory(
            user_id=current_user.id,
            action='Carte grise signée',
            details=f'Véhicule {vehicle.license_plate} - {vehicle.owner_name}'
        ))
        db.session.commit()
    except Exception as e:
        print(f'Error logging carte grise signature: {e}')

    return jsonify({'success': True, 'carte_grise': cg.to_dict()})


@main_bp.route('/api/dgrtr/cartes-grises/stats')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def dgrtr_cg_stats():
    _require_cg_access()
    _block_directeur_general()
    from app.models import CarteGrise, Vehicle
    from sqlalchemy import func
    base_q = CarteGrise.query.join(Vehicle)
    base_q = apply_island_filter(base_q, Vehicle.owner_island)
    total    = base_q.count()
    pending  = base_q.filter(CarteGrise.status == 'en_attente').count()
    signed   = base_q.filter(CarteGrise.status == 'signee').count()
    draft    = base_q.filter(CarteGrise.status == 'brouillon').count()
    return jsonify({'total': total, 'en_attente': pending, 'signee': signed, 'brouillon': draft})


@main_bp.route('/api/dgrtr/rapport-cg')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def dgrtr_rapport_cg_api():
    _require_cg_access()
    _block_directeur_general()
    from app.models import CarteGrise, Vehicle
    from collections import defaultdict
    from datetime import date, timedelta
    base_q = CarteGrise.query.join(Vehicle)
    base_q = apply_island_filter(base_q, Vehicle.owner_island)
    cgs = base_q.all()

    monthly = defaultdict(lambda: {'crees': 0, 'signees': 0})
    vehicle_types = defaultdict(int)

    for cg in cgs:
        if cg.created_at:
            monthly[cg.created_at.strftime('%Y-%m')]['crees'] += 1
        if cg.signed_at:
            monthly[cg.signed_at.strftime('%Y-%m')]['signees'] += 1
        if cg.vehicle:
            vehicle_types[cg.vehicle.vehicle_type or 'Autre'] += 1

    today = date.today()
    months_out = []
    for i in range(17, -1, -1):
        d = today.replace(day=1)
        for _ in range(i):
            d = (d - timedelta(days=1)).replace(day=1)
        key = d.strftime('%Y-%m')
        months_out.append({
            'key': key,
            'label': d.strftime('%m/%Y'),
            'crees':   monthly[key]['crees'],
            'signees': monthly[key]['signees'],
        })

    this_month = today.strftime('%Y-%m')
    last_month = ((today.replace(day=1)) - timedelta(days=1)).strftime('%Y-%m')

    total        = len(cgs)
    total_signed = sum(1 for cg in cgs if cg.status == 'signee')
    total_pending= sum(1 for cg in cgs if cg.status == 'en_attente')

    return jsonify({
        'monthly': months_out,
        'vehicle_types': [{'type': k, 'count': v} for k, v in sorted(vehicle_types.items(), key=lambda x: -x[1])],
        'totals': {'total': total, 'signee': total_signed, 'en_attente': total_pending},
        'this_month': monthly[this_month],
        'last_month': monthly[last_month],
    })


@main_bp.route('/dgrtr/rapport-cg')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def dgrtr_rapport_cg():
    _require_cg_access()
    _block_directeur_general()
    return render_template('dgrtr_rapport_cg.html')


@main_bp.route('/api/dgrtr/rapport-vt')
@roles_required('administrateur', 'dgrtr')
def dgrtr_rapport_vt_api():
    _require_cg_access()
    _block_directeur_general()
    from app.models import TechnicalInspection, Vehicle
    from collections import defaultdict
    from datetime import date, timedelta

    base_q = TechnicalInspection.query.join(Vehicle)
    base_q = apply_island_filter(base_q, Vehicle.owner_island)
    insps = base_q.all()

    monthly = defaultdict(lambda: {'crees': 0, 'payees': 0})
    channels = defaultdict(int)

    for insp in insps:
        if insp.inspected_at:
            monthly[insp.inspected_at.strftime('%Y-%m')]['crees'] += 1
        if insp.payment_status == 'paid' and insp.paid_at:
            monthly[insp.paid_at.strftime('%Y-%m')]['payees'] += 1
            channels[insp.payment_channel or 'agent_huri_money'] += 1

    today = date.today()
    months_out = []
    for i in range(17, -1, -1):
        d = today.replace(day=1)
        for _ in range(i):
            d = (d - timedelta(days=1)).replace(day=1)
        key = d.strftime('%Y-%m')
        months_out.append({
            'key': key,
            'label': d.strftime('%m/%Y'),
            'crees':  monthly[key]['crees'],
            'payees': monthly[key]['payees'],
        })

    this_month = today.strftime('%Y-%m')
    last_month = ((today.replace(day=1)) - timedelta(days=1)).strftime('%Y-%m')

    total         = len(insps)
    total_payees  = sum(1 for insp in insps if insp.payment_status == 'paid')
    total_pending = sum(1 for insp in insps if insp.status == 'approved' and insp.payment_status != 'paid')

    CHANNEL_LABELS = {'app_citoyen': 'App Citoyen', 'agent_huri_money': 'Agent Huri Money'}
    channel_rows = [{'type': CHANNEL_LABELS.get(k, k), 'count': v} for k, v in sorted(channels.items(), key=lambda x: -x[1])]

    return jsonify({
        'monthly': months_out,
        'channels': channel_rows,
        'totals': {'total': total, 'payees': total_payees, 'en_attente': total_pending},
        'this_month': monthly[this_month],
        'last_month': monthly[last_month],
    })


@main_bp.route('/dgrtr/rapport-vt')
@roles_required('administrateur', 'dgrtr')
def dgrtr_rapport_vt():
    _require_cg_access()
    _block_directeur_general()
    return render_template('dgrtr_rapport_vt.html')


@main_bp.route('/dgrtr/recettes-cg')
@roles_required('administrateur', 'dgrtr')
def dgrtr_recettes_cg():
    _require_cg_access()
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_general':
        abort(403)
    return render_template('dgrtr_recettes_cg.html')


@main_bp.route('/api/dgrtr/recettes-cg')
@roles_required('administrateur', 'dgrtr')
def dgrtr_recettes_cg_api():
    _require_cg_access()
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_general':
        abort(403)
    from app.models import CarteGrise, Vehicle
    from sqlalchemy import func
    from datetime import date
    date_from = request.args.get('date_from')
    date_to   = request.args.get('date_to')

    q = CarteGrise.query.filter_by(status='signee').join(Vehicle)
    q = apply_island_filter(q, Vehicle.owner_island)
    if date_from:
        try:
            from datetime import datetime
            q = q.filter(CarteGrise.signed_at >= datetime.combine(date.fromisoformat(date_from), datetime.min.time()))
        except ValueError:
            pass
    if date_to:
        try:
            from datetime import datetime, timedelta
            q = q.filter(CarteGrise.signed_at < datetime.combine(date.fromisoformat(date_to) + timedelta(days=1), datetime.min.time()))
        except ValueError:
            pass

    cgs = q.order_by(CarteGrise.signed_at.desc()).all()
    total_montant  = sum(c.prix for c in cgs if c.prix is not None)
    total_droit    = sum(3000 for c in cgs if c.prix is not None)
    total_chevaux  = sum((c.nombre_chevaux or 0) * 1000 for c in cgs)

    rows = []
    for c in cgs:
        v = c.vehicle
        rows.append({
            'id': c.id,
            'vehicle_id': v.id,
            'license_plate': v.license_plate,
            'owner_name': v.owner_name or '',
            'civilite': c.civilite or '',
            'signed_at': c.signed_at.strftime('%d/%m/%Y') if c.signed_at else '',
            'date_emission': c.date_emission.strftime('%d/%m/%Y') if c.date_emission else '',
            'prix': c.prix if c.prix is not None else None,
            'nombre_chevaux': c.nombre_chevaux if c.nombre_chevaux is not None else None,
        })
    return jsonify({
        'count': len(cgs),
        'total_montant': total_montant,
        'total_droit': total_droit,
        'total_chevaux': total_chevaux,
        'rows': rows,
    })


@main_bp.route('/dgrtr/recettes')
@roles_required('administrateur', 'dgrtr')
def dgrtr_recettes_page():
    """Combined revenue page (Carte Grise + Visite Technique) — visible to directeur régional AND directeur général."""
    _require_cg_access()
    return render_template('dgrtr_recettes.html')


@main_bp.route('/api/dgrtr/recettes/carte-grise')
@roles_required('administrateur', 'dgrtr')
def dgrtr_recettes_cg_v2_api():
    """Same Carte Grise revenue data as /api/dgrtr/recettes-cg, but open to directeur général too."""
    _require_cg_access()
    from app.models import CarteGrise, Vehicle
    from datetime import date, datetime, timedelta
    date_from = request.args.get('date_from')
    date_to   = request.args.get('date_to')

    q = CarteGrise.query.filter_by(status='signee').join(Vehicle)
    q = apply_island_filter(q, Vehicle.owner_island)
    if date_from:
        try:
            q = q.filter(CarteGrise.signed_at >= datetime.combine(date.fromisoformat(date_from), datetime.min.time()))
        except ValueError:
            pass
    if date_to:
        try:
            q = q.filter(CarteGrise.signed_at < datetime.combine(date.fromisoformat(date_to) + timedelta(days=1), datetime.min.time()))
        except ValueError:
            pass

    cgs = q.order_by(CarteGrise.signed_at.desc()).all()
    total_montant  = sum(c.prix for c in cgs if c.prix is not None)
    total_droit    = sum(3000 for c in cgs if c.prix is not None)
    total_chevaux  = sum((c.nombre_chevaux or 0) * 1000 for c in cgs)

    rows = []
    for c in cgs:
        v = c.vehicle
        rows.append({
            'id': c.id,
            'vehicle_id': v.id,
            'license_plate': v.license_plate,
            'owner_name': v.owner_name or '',
            'civilite': c.civilite or '',
            'signed_at': c.signed_at.strftime('%d/%m/%Y') if c.signed_at else '',
            'date_emission': c.date_emission.strftime('%d/%m/%Y') if c.date_emission else '',
            'prix': c.prix if c.prix is not None else None,
            'nombre_chevaux': c.nombre_chevaux if c.nombre_chevaux is not None else None,
        })
    return jsonify({
        'count': len(cgs),
        'total_montant': total_montant,
        'total_droit': total_droit,
        'total_chevaux': total_chevaux,
        'rows': rows,
    })


@main_bp.route('/api/dgrtr/recettes/visite-technique')
@roles_required('administrateur', 'dgrtr')
def dgrtr_recettes_vt_api():
    """Visite Technique revenue — paid technical inspections, split by payment channel."""
    _require_cg_access()
    from app.models import TechnicalInspection, Vehicle
    from datetime import date, datetime, timedelta
    date_from = request.args.get('date_from')
    date_to   = request.args.get('date_to')

    q = TechnicalInspection.query.filter_by(payment_status='paid').join(Vehicle)
    q = apply_island_filter(q, Vehicle.owner_island)
    if date_from:
        try:
            q = q.filter(TechnicalInspection.paid_at >= datetime.combine(date.fromisoformat(date_from), datetime.min.time()))
        except ValueError:
            pass
    if date_to:
        try:
            q = q.filter(TechnicalInspection.paid_at < datetime.combine(date.fromisoformat(date_to) + timedelta(days=1), datetime.min.time()))
        except ValueError:
            pass

    insps = q.order_by(TechnicalInspection.paid_at.desc()).all()
    total_montant = sum(float(i.price_kmf or 0) for i in insps)
    app_citoyen_insps = [i for i in insps if i.payment_channel == 'app_citoyen']
    agent_insps = [i for i in insps if i.payment_channel != 'app_citoyen']
    total_app_citoyen = sum(float(i.price_kmf or 0) for i in app_citoyen_insps)
    total_agent = sum(float(i.price_kmf or 0) for i in agent_insps)

    rows = []
    for i in insps:
        v = i.vehicle
        rows.append({
            'id': i.id,
            'vehicle_id': v.id if v else None,
            'license_plate': v.license_plate if v else '',
            'owner_name': v.owner_name if v else '',
            'inspected_at': i.inspected_at.strftime('%d/%m/%Y') if i.inspected_at else '',
            'paid_at': i.paid_at.strftime('%d/%m/%Y %H:%M') if i.paid_at else '',
            'price_kmf': float(i.price_kmf) if i.price_kmf is not None else None,
            'channel': i.payment_channel,
            'channel_display': 'App Citoyen' if i.payment_channel == 'app_citoyen' else 'Agent Huri Money',
            'recorded_by': i.paid_by or '',
        })
    return jsonify({
        'count': len(insps),
        'total_montant': total_montant,
        'count_app_citoyen': len(app_citoyen_insps),
        'total_app_citoyen': total_app_citoyen,
        'count_agent': len(agent_insps),
        'total_agent': total_agent,
        'rows': rows,
    })


@main_bp.route('/api/dgrtr/cartes-grises/stream')
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def dgrtr_cg_stream():
    """SSE stream: pushes events when a new en_attente or signee carte grise appears."""
    _require_cg_access()
    _block_directeur_general()
    from flask import Response, stream_with_context
    from app.models import CarteGrise, Vehicle
    import time, json as _json

    user_country = getattr(current_user, 'country', None) if current_user.role != 'administrateur' else None

    def _q_base(status):
        q = CarteGrise.query.filter_by(status=status).join(Vehicle)
        if user_country:
            q = q.filter(Vehicle.owner_island == user_country)
        return q

    def _en_attente_count():
        return _q_base('en_attente').count()

    def _signed_count():
        return _q_base('signee').count()

    def generate():
        last_en_attente_count = _en_attente_count()
        last_signed_count = _signed_count()
        yield 'data: ' + _json.dumps({'type': 'connected'}) + '\n\n'
        while True:
            time.sleep(3)
            try:
                db.session.expire_all()
                events = []

                current_en_attente_count = _en_attente_count()
                if current_en_attente_count != last_en_attente_count:
                    events.append(_json.dumps({'type': 'new_request', 'count': current_en_attente_count}))
                    last_en_attente_count = current_en_attente_count

                current_signed_count = _signed_count()
                if current_signed_count != last_signed_count:
                    events.append(_json.dumps({'type': 'signed', 'count': current_signed_count}))
                    last_signed_count = current_signed_count

                if events:
                    for ev in events:
                        yield 'data: ' + ev + '\n\n'
                else:
                    yield 'data: {"type":"ping"}\n\n'
            except GeneratorExit:
                break
            except Exception:
                yield 'data: {"type":"ping"}\n\n'

    resp = Response(stream_with_context(generate()), mimetype='text/event-stream')
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['X-Accel-Buffering'] = 'no'
    return resp


@main_bp.route('/api/dgrtr/cartes-grises/pending')
@roles_required('administrateur', 'dgrtr')
def dgrtr_cg_pending():
    _require_cg_access()
    _block_directeur_general()
    from app.models import CarteGrise, Vehicle
    query = CarteGrise.query.filter_by(status='en_attente').join(Vehicle)
    query = apply_island_filter(query, Vehicle.owner_island)
    cgs = query.order_by(CarteGrise.signature_requested_at).all()
    results = []
    for cg in cgs:
        v = cg.vehicle
        results.append({
            'vehicle_id': v.id,
            'license_plate': v.license_plate,
            'owner_name': v.owner_name,
            'make': v.make or '',
            'model': v.model or '',
            'requested_at': cg.signature_requested_at.strftime('%d/%m/%Y %H:%M') if cg.signature_requested_at else '',
            'requested_by': cg.signature_requested_by or '',
        })
    return jsonify(results)


def _require_cg_settings_access():
    """Allow directeur_regional only (own island) among dgrtr types."""
    if current_user.role == 'dgrtr':
        dt = getattr(current_user, 'dgrtr_type', None)
        if dt != 'directeur_regional':
            abort(403)


ISLANDS = ('Grande Comore', 'Anjouan', 'Moheli')


@main_bp.route('/api/dgrtr/cartes-grises/settings', methods=['GET', 'POST'])
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def dgrtr_cg_settings():
    _require_cg_settings_access()
    from app.models import CarteGriseSetting
    island = request.args.get('island') or (request.get_json() or {}).get('island') or 'Grande Comore'
    if island not in ISLANDS:
        return jsonify({'error': 'Île invalide'}), 400
    # Directeur régional can only manage their own island
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional':
        if island != (current_user.country or ''):
            return jsonify({'error': 'Accès refusé — île non autorisée'}), 403
    s = CarteGriseSetting.get(island)
    if request.method == 'GET':
        return jsonify({
            'island':           s.island,
            'directeur_nom':    s.directeur_nom or '',
            'signature_url':    s.signature_url,
            'duree_validite':   s.duree_validite or 90,
            'footer_telephone': s.footer_telephone or '',
            'footer_adresse':   s.footer_adresse or '',
        })
    data = request.get_json() or {}
    if 'directeur_nom' in data:
        s.directeur_nom    = (data['directeur_nom'] or '').strip() or None
    if 'duree_validite' in data:
        try:
            s.duree_validite = int(data['duree_validite'])
        except (ValueError, TypeError):
            pass
    if 'footer_telephone' in data:
        s.footer_telephone = (data['footer_telephone'] or '').strip() or None
    if 'footer_adresse' in data:
        s.footer_adresse   = (data['footer_adresse'] or '').strip() or None
    db.session.commit()
    return jsonify({'success': True})


@main_bp.route('/api/dgrtr/cartes-grises/settings/signature', methods=['POST'])
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def dgrtr_cg_settings_signature_upload():
    _require_cg_settings_access()
    import os, uuid
    from werkzeug.utils import secure_filename
    from app.models import CarteGriseSetting
    from app.cloudinary_utils import is_cloudinary_enabled, upload_file as cloud_upload, delete_file as cloud_delete
    island = request.form.get('island') or 'Grande Comore'
    if island not in ISLANDS:
        return jsonify({'error': 'Île invalide'}), 400
    file = request.files.get('signature')
    if not file or not file.filename:
        return jsonify({'error': 'Aucun fichier reçu'}), 400
    ext = os.path.splitext(secure_filename(file.filename))[1].lower()
    if ext not in {'.jpg', '.jpeg', '.png', '.webp'}:
        return jsonify({'error': 'Format non autorisé (jpg, png, webp)'}), 400
    s = CarteGriseSetting.get(island)
    if s.signature_filename:
        cloud_delete(s.signature_filename, local_folder='signatures')
    if is_cloudinary_enabled():
        filename = cloud_upload(file, 'signatures')
    else:
        upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'signatures')
        os.makedirs(upload_dir, exist_ok=True)
        filename = f'{uuid.uuid4().hex}{ext}'
        file.save(os.path.join(upload_dir, filename))
    s.signature_filename = filename
    db.session.commit()
    return jsonify({'success': True, 'signature_url': s.signature_url})


@main_bp.route('/api/dgrtr/cartes-grises/settings/signature', methods=['DELETE'])
@roles_required('administrateur', 'judiciaire', 'dgrtr')
def dgrtr_cg_settings_signature_delete():
    _require_cg_settings_access()
    from app.models import CarteGriseSetting
    from app.cloudinary_utils import delete_file as cloud_delete
    island = request.args.get('island') or 'Grande Comore'
    if island not in ISLANDS:
        return jsonify({'error': 'Île invalide'}), 400
    s = CarteGriseSetting.get(island)
    if s.signature_filename:
        cloud_delete(s.signature_filename, local_folder='signatures')
        s.signature_filename = None
        db.session.commit()
    return jsonify({'success': True})







