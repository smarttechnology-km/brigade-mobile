from flask import Blueprint, request, jsonify, send_file, redirect, g, current_app
from app.models import User, Vehicle, VehicleOwner, Fine, FineType, FineCategory, Phone, PhoneUsage, PhotoSubmission, Insurance, VehicleTransfer, VignetteSetting, PhotoSubmissionReason, VehicleHistory, DriverLicense, LicenseSetting, PointReductionReason, PointReductionHistory, LicenseStatusRule, LicensePrintRequest, Alert, AlertPhoto, VehicleInsuranceAssignment, LicenseDossier, LicenseFine
from app import db
from flask_jwt_extended import create_access_token, jwt_required, get_jwt_identity, get_jwt
from flask_login import login_required, current_user
from datetime import timedelta, datetime
from app.timezone_utils import now_comoros, ensure_comoros
from app.push_notifications import send_fine_push_notification, send_alert_broadcast_notification, send_point_reduction_notification, send_point_reset_notification, send_async, ref
from io import BytesIO
import qrcode
import os
import re
import json
import uuid
import random
import secrets
from werkzeug.utils import secure_filename

api_bp = Blueprint('api', __name__, url_prefix='/api')


# Helper function to validate JWT session version
def validate_jwt_session():
    """Validate that the JWT's session_version matches user's current session_version.
    This allows admins to invalidate all tokens by incrementing session_version."""
    try:
        claims = get_jwt()
        uid = get_jwt_identity()
        user = User.query.get(int(uid))
        
        if not user or not user.is_active:
            return jsonify({"error": "User not found or inactive"}), 401
        
        # Check if session_version in token matches user's current version
        token_session_version = claims.get('session_version', 0)
        if token_session_version != user.session_version:
            print(f"[SESSION] Token invalid for {user.username}: version {token_session_version} != {user.session_version}")
            return jsonify({"error": "Session expired. Please login again."}), 401
        
        return None  # Valid
    except Exception as e:
        print(f"[SESSION] Validation error: {e}")
        return jsonify({"error": "Invalid token"}), 401


# Helper function to apply island filter for judiciaire and policier users
def apply_island_filter(query, island_field, force_country=None):
    """Apply island/country filter for judiciaire, policier and dgrtr users.
    - Administrateur users can optionally filter by a specific country using force_country parameter.
    - Judiciaire and policier users can only see data for their assigned island/country.
    - dgrtr users are scoped the same way only if they have a country set — in
      practice that's directeur_regional; directeur_technique/général/employe
      normally have none, so this is a no-op for them (national scope)."""
    # If force_country is explicitly provided and user is admin, apply it
    if force_country and current_user.role == 'administrateur':
        query = query.filter(island_field == force_country)
    # Otherwise apply default role-based filter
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
    Raises 403 Forbidden if judiciaire user doesn't have access.
    Insurance accounts can only access their own island."""
    from app.models import InsuranceAccount
    
    # Insurance accounts can only access their own island
    if isinstance(current_user, InsuranceAccount):
        if island != current_user.insurance.island:
            return jsonify({"error": "Forbidden"}), 403
        return None
    
    # Regular users (judiciaire) can only access their country's data
    if hasattr(current_user, 'role') and current_user.role == 'judiciaire' and hasattr(current_user, 'country'):
        if island != current_user.country:
            return jsonify({"error": "Forbidden"}), 403
    return None


def get_current_user():
    """Get current user from JWT (mobile) or session (web).
    Citizen mobile tokens have identity=str(vehicle_id) and a 'vehicle_id' claim.
    Web tokens have identity=str(user_id) with no 'vehicle_id' claim.
    """
    try:
        from flask_jwt_extended import get_jwt_identity, get_jwt
        uid = get_jwt_identity()
        claims = get_jwt()

        # Citizen mobile token: has 'vehicle_id' in additional claims
        if claims.get('vehicle_id'):
            vehicle_id = claims['vehicle_id']
            owner = VehicleOwner.query.filter_by(vehicle_id=int(vehicle_id)).first()
            if owner:
                return owner
            return None

        # Web/police token: identity is the user id
        user = User.query.get(int(uid))
        if user:
            return user
    except Exception:
        pass

    # Fall back to session auth (web)
    if current_user and current_user.is_authenticated:
        return current_user

    return None


def log_user_history(user, action, details):
    """Write a best-effort entry to UserHistory without breaking the main request."""
    if not user:
        return
    try:
        from app.models import UserHistory
        db.session.add(UserHistory(user_id=user.id, action=action, details=details))
        db.session.commit()
    except Exception as e:
        print(f'[UserHistory] {action} logging failed for {getattr(user, "username", user)}: {e}')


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


@api_bp.route('/health', methods=['GET'])
def api_health():
    """Health check endpoint - lightweight, no auth required"""
    return jsonify({
        "status": "ok",
        "message": "Police API is running"
    }), 200


@api_bp.route('/auth/login', methods=['POST'])
def api_login():
    data = request.get_json() or {}
    username = data.get('username')
    password = data.get('password')
    if not username or not password:
        return jsonify({"error": "Missing credentials"}), 400
    user = User.query.filter_by(username=username).first()
    if not user or not user.check_password(password):
        return jsonify({"error": "Invalid credentials"}), 401
    # Check if user is active
    if not user.is_active:
        return jsonify({"error": "Account is disabled"}), 403
    # Allow policier and administrateur roles for mobile
    if user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Unauthorized role"}), 403
    
    # Invalidate all previous sessions by incrementing session_version
    # This ensures only the current device stays logged in
    user.session_version += 1
    db.session.commit()
    
    # Create JWT token with the current session_version
    # This version will be validated on every protected request
    access = create_access_token(
        identity=str(user.id), 
        expires_delta=timedelta(hours=8),
        additional_claims={'session_version': user.session_version}
    )
    log_user_history(user, 'Connexion mobile', f'Connexion réussie depuis l\'application mobile (Session v{user.session_version})')
    return jsonify({"access_token": access, "username": user.username, "role": user.role})



@api_bp.route('/track/<token>', methods=['GET'])
@jwt_required()
def api_track(token):
    # Validate session version (ensure token hasn't been invalidated)
    validation_error = validate_jwt_session()
    if validation_error:
        return validation_error
    
    # Verify caller is a policier or administrateur
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Forbidden"}), 403
    vehicle = Vehicle.query.filter_by(track_token=token).first()
    if not vehicle or vehicle.qr_pending_approval:
        return jsonify({"error": "Not found"}), 404

    # Note: Policiers can access vehicles from any island (patrol can happen anywhere)
    # Island filtering only applies to judiciaire/dashboard access
    if user.role == 'judiciaire' and user.country:
        if vehicle.owner_island != user.country:
            return jsonify({"error": "Forbidden"}), 403
    
    # include recent fines
    fines_q = vehicle.fines.order_by(Fine.issued_at.desc()).limit(20).all()
    fines = [f.to_dict() for f in fines_q]

    vehicle_dict = vehicle.to_dict()

    # Attach suspension info when vehicle is suspended
    if vehicle.status == 'suspended':
        # Look in all history entries that could indicate a suspension
        suspension_entry = (
            VehicleHistory.query
            .filter(
                VehicleHistory.vehicle_id == vehicle.id,
                db.or_(
                    VehicleHistory.action == 'Véhicule suspendu',
                    db.and_(
                        VehicleHistory.action.in_(['Statut du véhicule modifié (mobile)', 'Mise à jour: Statut']),
                        VehicleHistory.notes.ilike('%suspendu%')
                    )
                )
            )
            .order_by(VehicleHistory.created_at.desc())
            .first()
        )
        if suspension_entry:
            notes = suspension_entry.notes or ''
            motif = ''
            if 'Motif : ' in notes:
                motif = notes.split('Motif : ', 1)[-1].strip()
            vehicle_dict['suspension_motif'] = motif or ''
            vehicle_dict['suspension_by'] = suspension_entry.officer or ''
            vehicle_dict['suspension_date'] = (
                suspension_entry.created_at.strftime('%d/%m/%Y %H:%M')
                if suspension_entry.created_at else ''
            )

    # Attach whether the vehicle's insurance company has uploaded a maquette
    from app.models import InsuranceAccount as _InsAcct
    _assign = VehicleInsuranceAssignment.query.filter_by(vehicle_id=vehicle.id).first()
    _has_tpl = False
    if _assign:
        _acc = _InsAcct.query.get(_assign.insurance_account_id)
        if _acc and _acc.attestation_template:
            try:
                _has_tpl = bool(json.loads(_acc.attestation_template))
            except Exception:
                pass
    vehicle_dict['has_attestation_template'] = _has_tpl

    # Attach technical inspection (Visite Technique) status
    from app.models import TechnicalInspection, TechnicalInspectionDraft, TECHNICAL_INSPECTION_SCORE_MAX
    _latest_vt = (TechnicalInspection.query
                  .filter_by(vehicle_id=vehicle.id, status='approved')
                  .order_by(TechnicalInspection.issued_at.desc())
                  .first())
    _vt_not_expired = bool(_latest_vt and _latest_vt.expiry_date and _latest_vt.expiry_date >= now_comoros().date())
    _vt_paid = bool(_latest_vt and _latest_vt.payment_status == 'paid')

    # Payment now happens BEFORE the report (once the inspector is assigned), tracked
    # on the draft — not after approval. Kept the legacy post-approval-unpaid check too
    # as a fallback for any historical/edge-case record.
    _draft = TechnicalInspectionDraft.query.filter_by(vehicle_id=vehicle.id).first()
    _draft_unpaid = bool(_draft and _draft.payment_status != 'paid')
    _legacy_pending_payment = bool(_latest_vt and _vt_not_expired and not _vt_paid and not _draft_unpaid)
    _pending_payment = bool(_draft_unpaid or _legacy_pending_payment)

    # Any inspection cycle (pending, rejected, or otherwise) more recent than the
    # currently-approved one supersedes it — the old attestation, even if still
    # within its 1-year validity, must stop being shown as "currently valid" so the
    # app doesn't display a stale checkmark (or a stale "SmartTech validated" state)
    # once a newer visit has started (and possibly already been rejected).
    _newer_cycle = (TechnicalInspection.query
                    .filter_by(vehicle_id=vehicle.id)
                    .filter(TechnicalInspection.inspected_at > _latest_vt.inspected_at)
                    .order_by(TechnicalInspection.inspected_at.desc())
                    .first()) if _latest_vt else None
    _pending_vt = _newer_cycle if (_newer_cycle and _newer_cycle.status == 'pending') else None

    _new_cycle_in_progress = bool(_draft or _newer_cycle)
    _pending_dr_validation = bool(_pending_vt and not _draft)

    vehicle_dict['technical_inspection'] = {
        'expiry_date': _latest_vt.expiry_date.isoformat() if _latest_vt and _latest_vt.expiry_date else None,
        'score': _latest_vt.score if _latest_vt else None,
        'score_max': TECHNICAL_INSPECTION_SCORE_MAX,
        'is_valid': bool(_vt_not_expired and _latest_vt.smarttech_print_validated and _vt_paid and not _new_cycle_in_progress) if _latest_vt else False,
        'pending_smarttech_validation': bool(_latest_vt and _vt_not_expired and not _latest_vt.smarttech_print_validated and not _pending_payment and not _new_cycle_in_progress),
        'pending_payment': _pending_payment,
        'pending_dr_validation': _pending_dr_validation,
    } if (_latest_vt or _draft or _pending_vt) else None

    # Attach active warnings (element found non-compliant after inspection)
    from app.models import VehicleWarning
    warnings = (VehicleWarning.query
                .filter_by(vehicle_id=vehicle.id, resolved_at=None)
                .order_by(VehicleWarning.issued_at.desc())
                .all())
    vehicle_dict['warnings'] = [w.to_dict() for w in warnings]

    return jsonify({"vehicle": vehicle_dict, "fines": fines})


@api_bp.route('/mobile/sync', methods=['GET'])
@jwt_required()
def mobile_sync():
    """Bulk sync endpoint for offline mode. Returns vehicles + unpaid fines for the officer's island."""
    validation_error = validate_jwt_session()
    if validation_error:
        return validation_error

    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({'error': 'Forbidden'}), 403

    updated_since_str = request.args.get('updated_since')
    updated_since = None
    if updated_since_str:
        try:
            updated_since = datetime.fromisoformat(updated_since_str.replace('Z', '+00:00'))
        except Exception:
            pass

    query = Vehicle.query.filter(Vehicle.qr_pending_approval != True)
    if user.role == 'policier' and user.country:
        query = query.filter(Vehicle.owner_island == user.country)

    if updated_since:
        # Include vehicles updated recently OR vehicles that have new fines since last sync
        new_fine_vehicle_ids = db.session.query(Fine.vehicle_id).filter(
            Fine.issued_at >= updated_since
        ).distinct()
        query = query.filter(
            db.or_(
                Vehicle.updated_at >= updated_since,
                Vehicle.id.in_(new_fine_vehicle_ids)
            )
        )

    vehicles = query.limit(10000).all()

    result = []
    for v in vehicles:
        d = v.to_dict()
        unpaid_fines = (Fine.query
                        .filter_by(vehicle_id=v.id, paid=False)
                        .order_by(Fine.issued_at.desc())
                        .limit(20).all())
        d['fines'] = [f.to_dict() for f in unpaid_fines]
        result.append(d)

    return jsonify({
        'sync_at': now_comoros().isoformat(),
        'count': len(result),
        'vehicles': result,
    })


@api_bp.route('/mobile/sync-licenses', methods=['GET'])
@jwt_required()
def mobile_sync_licenses():
    """Bulk sync of driver licenses for offline read mode (no photos synced)."""
    validation_error = validate_jwt_session()
    if validation_error:
        return validation_error

    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({'error': 'Forbidden'}), 403

    updated_since_str = request.args.get('updated_since')
    updated_since = None
    if updated_since_str:
        try:
            updated_since = datetime.fromisoformat(updated_since_str.replace('Z', '+00:00'))
        except Exception:
            pass

    query = DriverLicense.query
    if user.role == 'policier' and user.country:
        query = query.filter(DriverLicense.holder_island == user.country)
    if updated_since:
        query = query.filter(DriverLicense.updated_at >= updated_since)

    licenses = query.limit(20000).all()

    result = []
    for lic in licenses:
        d = lic.to_dict()
        # Strip photo data — not available offline (Cloudinary URLs require internet)
        d['photo_url'] = ''
        d['photo_filename'] = ''
        result.append(d)

    return jsonify({
        'sync_at': now_comoros().isoformat(),
        'count': len(result),
        'licenses': result,
    })


@api_bp.route('/mobile/vehicle-scans', methods=['POST'])
@jwt_required()
def mobile_vehicle_scans_upload():
    """Batch-upload vehicle scans recorded by a mobile officer (online or offline)."""
    validation_error = validate_jwt_session()
    if validation_error:
        return validation_error
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({'error': 'Forbidden'}), 403

    data = request.get_json() or {}
    scans = data.get('scans', [])

    recorded = 0
    for scan in scans[:500]:
        track_token  = (scan.get('track_token') or '').strip()
        license_plate = (scan.get('license_plate') or '').strip()
        scanned_at_str = scan.get('scanned_at', '')

        vehicle = None
        if track_token:
            vehicle = Vehicle.query.filter_by(track_token=track_token).first()
        if not vehicle and license_plate:
            vehicle = Vehicle.query.filter(
                db.func.upper(Vehicle.license_plate) == license_plate.upper()
            ).first()
        if not vehicle:
            continue

        try:
            # The phone sends its own device-clock UTC timestamp (with a 'Z'
            # suffix) — convert to Comoros time before storing, since the
            # created_at column is naive and keeps whatever wall-clock digits
            # it's given (storing the UTC value as-is would read back 3h early).
            scanned_at = ensure_comoros(datetime.fromisoformat(scanned_at_str.replace('Z', '+00:00')))
        except Exception:
            scanned_at = now_comoros()

        entry = VehicleHistory(
            vehicle_id=vehicle.id,
            action='Scan mobile',
            officer=user.username,
            notes=None,
        )
        entry.created_at = scanned_at
        db.session.add(entry)
        recorded += 1

    db.session.commit()
    return jsonify({'recorded': recorded})


@api_bp.route('/fine-types/list', methods=['GET'])
@jwt_required()
def api_fine_types_list():
    # Validate session version (ensure token hasn't been invalidated)
    validation_error = validate_jwt_session()
    if validation_error:
        return validation_error
    
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Forbidden"}), 403
    
    fine_types = FineType.query.filter_by(visible_mobile=True).all()
    return jsonify({
        "fine_types": [{
            "id": ft.id,
            "name": ft.label,
            "default_amount": float(ft.category.min_price) if ft.category else 0,
            "category_id": ft.category_id,
            "category_name": ft.category.name if ft.category else None,
            "category_min_price": float(ft.category.min_price) if ft.category else None,
            "category_max_price": float(ft.category.max_price) if ft.category else None,
            "article_code": ft.article.code if ft.article else None,
            "article_description": ft.article.description if ft.article else None,
            "icon": ft.icon,
        } for ft in fine_types]
    })


# Fine Category Routes (price range driving the weekly escalation of unpaid fines)
@api_bp.route('/fine-categories', methods=['GET'])
def get_fine_categories():
    user = get_current_user()
    if not user or user.role not in ['administrateur', 'judiciaire', 'policier']:
        return jsonify({'error': 'Access denied'}), 403
    categories = FineCategory.query.order_by(FineCategory.min_price).all()
    return jsonify([c.to_dict() for c in categories]), 200


def _validate_fine_category_payload(data):
    name = (data.get('name') or '').strip()
    min_price = data.get('min_price')
    max_price = data.get('max_price')
    weekly_increment = data.get('weekly_increment')
    if not name:
        return None, ('Le nom de la catégorie est requis', 400)
    try:
        min_price = float(min_price)
        max_price = float(max_price)
        weekly_increment = float(weekly_increment)
    except (ValueError, TypeError):
        return None, ('Prix min/max/augmentation invalides', 400)
    if min_price <= 0 or max_price <= 0 or weekly_increment <= 0:
        return None, ('Les prix et l\'augmentation doivent être positifs', 400)
    if max_price < min_price:
        return None, ('Le prix max doit être supérieur ou égal au prix min', 400)
    return (name, min_price, max_price, weekly_increment), None


@api_bp.route('/fine-categories', methods=['POST'])
def create_fine_category():
    user = get_current_user()
    if not user or user.role != 'administrateur':
        return jsonify({'error': 'Access denied'}), 403
    data = request.get_json() or {}
    parsed, error = _validate_fine_category_payload(data)
    if error:
        return jsonify({'error': error[0]}), error[1]
    name, min_price, max_price, weekly_increment = parsed
    category = FineCategory(name=name, min_price=min_price, max_price=max_price, weekly_increment=weekly_increment)
    db.session.add(category)
    db.session.commit()
    return jsonify(category.to_dict()), 201


@api_bp.route('/fine-categories/<int:category_id>', methods=['PUT'])
def update_fine_category(category_id):
    user = get_current_user()
    if not user or user.role != 'administrateur':
        return jsonify({'error': 'Access denied'}), 403
    category = FineCategory.query.get_or_404(category_id)
    data = request.get_json() or {}
    parsed, error = _validate_fine_category_payload(data)
    if error:
        return jsonify({'error': error[0]}), error[1]
    name, min_price, max_price, weekly_increment = parsed
    category.name = name
    category.min_price = min_price
    category.max_price = max_price
    category.weekly_increment = weekly_increment
    db.session.commit()

    # Re-apply escalation immediately — the price range just changed
    try:
        from app.tasks import apply_fine_weekly_escalation
        apply_fine_weekly_escalation()
    except Exception as e:
        print(f"⚠️ apply_fine_weekly_escalation after category update: {e}")

    return jsonify(category.to_dict()), 200


@api_bp.route('/fine-categories/<int:category_id>', methods=['DELETE'])
def delete_fine_category(category_id):
    user = get_current_user()
    if not user or user.role != 'administrateur':
        return jsonify({'error': 'Access denied'}), 403
    category = FineCategory.query.get_or_404(category_id)
    if FineType.query.filter_by(category_id=category_id).first():
        return jsonify({'error': 'Cette catégorie est utilisée par au moins un type d\'amende'}), 409
    db.session.delete(category)
    db.session.commit()
    return jsonify({'message': 'Catégorie supprimée'}), 200


@api_bp.route('/fine-categories/apply-now', methods=['POST'])
def apply_fine_categories_now():
    user = get_current_user()
    if not user or user.role != 'administrateur':
        return jsonify({'error': 'Access denied'}), 403
    try:
        from app.tasks import apply_fine_weekly_escalation
        apply_fine_weekly_escalation()
        return jsonify({'message': 'Majorations appliquées'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# Insurance Management Routes
@api_bp.route('/insurances', methods=['GET'])
@jwt_required(optional=True)
def api_insurances_list():
    insurances = Insurance.query.order_by(Insurance.company_name).all()
    return jsonify({
        "insurances": [ins.to_dict() for ins in insurances]
    })


@api_bp.route('/insurances', methods=['POST'])
@jwt_required()
def api_insurances_create():
    # Validate session version (ensure token hasn't been invalidated)
    validation_error = validate_jwt_session()
    if validation_error:
        return validation_error
    
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['administrateur']:
        return jsonify({"error": "Forbidden"}), 403
    
    data = request.get_json() or {}
    company_name = data.get('company_name', '').strip()
    
    if not company_name:
        return jsonify({"error": "Company name is required"}), 400
    
    # Check if already exists
    existing = Insurance.query.filter_by(company_name=company_name).first()
    if existing:
        return jsonify({"error": "This insurance company already exists"}), 400
    
    insurance = Insurance(
        company_name=company_name,
        phone=data.get('phone', '').strip(),
        island=data.get('island', ''),
        address=data.get('address', '').strip()
    )
    
    db.session.add(insurance)
    db.session.commit()
    
    return jsonify(insurance.to_dict()), 201


@api_bp.route('/insurances/<int:insurance_id>', methods=['PUT'])
@jwt_required()
def api_insurances_update(insurance_id):
    # Validate session version (ensure token hasn't been invalidated)
    validation_error = validate_jwt_session()
    if validation_error:
        return validation_error
    
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['administrateur']:
        return jsonify({"error": "Forbidden"}), 403
    
    insurance = Insurance.query.get_or_404(insurance_id)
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
    
    if 'island' in data:
        insurance.island = data.get('island', '')
    
    if 'address' in data:
        insurance.address = data.get('address', '').strip()
    
    db.session.commit()
    return jsonify(insurance.to_dict())


@api_bp.route('/insurances/<int:insurance_id>', methods=['DELETE'])
@jwt_required()
def api_insurances_delete(insurance_id):
    # Validate session version (ensure token hasn't been invalidated)
    validation_error = validate_jwt_session()
    if validation_error:
        return validation_error
    
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['administrateur']:
        return jsonify({"error": "Forbidden"}), 403
    
    insurance = Insurance.query.get_or_404(insurance_id)
    db.session.delete(insurance)
    db.session.commit()
    
    return jsonify({"message": "Insurance deleted successfully"})


@api_bp.route('/vehicles/lookup-phone', methods=['GET'])
@jwt_required(optional=True)
def api_lookup_phone():
    user = get_current_user()
    if not user:
        return jsonify({"error": "Forbidden"}), 403
    phone = request.args.get('phone', '').strip()
    if not phone:
        return jsonify({"found": False})
    from app.models import VehicleOwner, CarteGrise
    vehicle = Vehicle.query.filter_by(owner_phone=phone).order_by(Vehicle.created_at.desc()).first()
    if vehicle and vehicle.owner_name:
        cg = CarteGrise.query.filter_by(vehicle_id=vehicle.id).first()
        return jsonify({
            "found": True,
            "owner_name": vehicle.owner_name,
            "owner_island": vehicle.owner_island or '',
            "owner_address": vehicle.owner_address or '',
            "profession": cg.profession_proprietaire if cg else '',
        })
    vo = VehicleOwner.query.filter_by(phone=phone).order_by(VehicleOwner.created_at.desc()).first()
    if vo and vo.owner_name:
        return jsonify({"found": True, "owner_name": vo.owner_name, "owner_island": '', "owner_address": '', "profession": ''})
    return jsonify({"found": False})


@api_bp.route('/vehicles/check-plate', methods=['GET'])
@jwt_required(optional=True)
def api_check_plate():
    user = get_current_user()
    if not user:
        return jsonify({"error": "Forbidden"}), 403
    plate = request.args.get('plate', '').upper().strip()
    if not plate:
        return jsonify({"exists": False})
    exists = Vehicle.query.filter_by(license_plate=plate).first() is not None
    return jsonify({"exists": exists, "plate": plate})


_PLATE_ISLANDS = ('Grande Comore', 'Anjouan', 'Moheli')


def _check_plate_settings_access():
    u = get_current_user()
    if not u:
        return False
    if u.role == 'administrateur':
        return True
    if u.role == 'dgrtr' and getattr(u, 'dgrtr_type', None) in ('directeur_regional', 'directeur_general'):
        return True
    return False


def _dr_island():
    """Return the island for a directeur_regional, None for admin."""
    u = get_current_user()
    if u and u.role == 'dgrtr' and getattr(u, 'dgrtr_type', None) == 'directeur_regional':
        return getattr(u, 'country', None) or None
    return None


@api_bp.route('/smarttech/qr-activation-price', methods=['GET'])
def api_smarttech_qr_activation_price():
    from app.models import SmartTechSetting
    price = int(SmartTechSetting.get('qr_activation_price', 5000))
    return jsonify({'price': price})


@api_bp.route('/vehicles/plate-settings', methods=['GET'])
@jwt_required(optional=True)
def api_plate_settings_get():
    if not _check_plate_settings_access():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import PlateSettings
    return jsonify(PlateSettings.get_global().to_dict())


@api_bp.route('/vehicles/plate-settings', methods=['PUT'])
@jwt_required(optional=True)
def api_plate_settings_update():
    if not _check_plate_settings_access():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import PlateSettings
    s = PlateSettings.get_global()
    data = request.get_json() or {}
    if 'enabled' in data:
        s.enabled = bool(data['enabled'])
    if 'current_second_letter' in data:
        l = (data['current_second_letter'] or '').upper().strip()
        if l and l in PlateSettings.LETTERS:
            s.current_second_letter = l
    if 'current_number' in data:
        try:
            n = int(data['current_number'])
            if 1 <= n <= 9999:
                s.current_number = n
        except (ValueError, TypeError):
            pass
    db.session.commit()
    return jsonify({'success': True, 'settings': s.to_dict()})


@api_bp.route('/vehicles/next-plate', methods=['GET'])
@jwt_required(optional=True)
def api_vehicles_next_plate():
    user = get_current_user()
    if not user:
        return jsonify({'error': 'Forbidden'}), 403
    island = request.args.get('island', '').strip()
    if not island:
        return jsonify({'plate': None})
    from app.models import PlateSettings
    if island not in PlateSettings.ISLAND_CODE:
        return jsonify({'plate': None})
    s = PlateSettings.get_global()
    if not s.enabled:
        return jsonify({'plate': None, 'enabled': False})
    letters = PlateSettings.LETTERS
    num = s.current_number
    letter = s.current_second_letter
    for _ in range(9999 * len(letters)):
        plate = PlateSettings.format_plate(island, num, letter)
        if not Vehicle.query.filter_by(license_plate=plate).first():
            return jsonify({'plate': plate, 'enabled': True})
        if num < 9999:
            num += 1
        else:
            num = 1
            idx = letters.find(letter)
            letter = letters[idx + 1] if idx < len(letters) - 1 else letters[0]
    return jsonify({'plate': None, 'enabled': True, 'exhausted': True})


@api_bp.route('/vehicles/search', methods=['GET'])
@jwt_required(optional=True)
def api_vehicles_search():
    user = get_current_user()
    if not user or user.role not in ['policier', 'administrateur', 'judiciaire']:
        return jsonify({"error": "Forbidden"}), 403
    
    q = request.args.get('q', '').strip()
    if not q:
        return jsonify({"vehicles": []})
    
    # Exact plate match only — no partial search
    vehicles_query = Vehicle.query.filter(
        Vehicle.license_plate == q.upper().strip(),
        Vehicle.qr_pending_approval == False
    )

    if user.role == 'judiciaire' and user.country:
        vehicles_query = vehicles_query.filter(Vehicle.owner_island == user.country)

    vehicles = vehicles_query.limit(10).all()

    setting = VignetteSetting.get()
    renewal_opening = None
    if setting and setting.renewal_opening_date:
        from datetime import date
        renewal_opening = setting.renewal_opening_date
    now_date = now_comoros().date()

    def vehicle_dict_with_renewal(v):
        d = v.to_dict()
        if renewal_opening:
            in_renewal = now_date >= renewal_opening
            expiry_str = d.get('vignette_expiry')
            vignette_active = bool(expiry_str and expiry_str >= str(now_date))
            payment_approved = bool(getattr(v, 'vignette_payment_approved', False))
            d['renewal_needed'] = in_renewal and vignette_active and not payment_approved
            d['renewal_period_open'] = in_renewal
        else:
            d['renewal_needed'] = False
            d['renewal_period_open'] = False
        return d

    return jsonify({
        "vehicles": [vehicle_dict_with_renewal(v) for v in vehicles]
    })


@api_bp.route('/vehicles', methods=['POST'])
@jwt_required(optional=True)
def api_vehicles_create():
    user = get_current_user()
    if not user or user.role not in ['administrateur', 'judiciaire']:
        return jsonify({"error": "Forbidden"}), 403

    data = request.get_json() or {}
    license_plate = data.get('license_plate', '').upper().strip()

    if not license_plate:
        return jsonify({"error": "License plate is required"}), 400

    # Check if vehicle already exists
    existing = Vehicle.query.filter_by(license_plate=license_plate).first()
    if existing:
        return jsonify({"error": "Vehicle with this license plate already exists"}), 400

    vehicle = Vehicle(
        license_plate=license_plate,
        owner_name=data.get('owner_name', ''),
        owner_phone=data.get('owner_phone', ''),
        owner_island=data.get('owner_island', ''),
        vehicle_type=data.get('vehicle_type', ''),
        usage_type=data.get('usage_type', 'Personnelle'),
        color=data.get('color', ''),
        make=data.get('make', ''),
        model=data.get('model', ''),
        year=data.get('year', ''),
        owner_address=data.get('owner_address', ''),
        vin=data.get('vin', ''),
        status=data.get('status', 'active'),
        insurance_company=data.get('insurance_company', ''),
        work_zone=data.get('work_zone', ''),
        notes=data.get('notes', '')
    )
    
    # Handle dates
    if data.get('registration_date'):
        try:
            vehicle.registration_date = datetime.strptime(data['registration_date'], '%Y-%m-%d')
        except:
            pass
    
    if data.get('registration_expiry'):
        try:
            vehicle.registration_expiry = datetime.strptime(data['registration_expiry'], '%Y-%m-%d')
        except:
            pass
    
    if data.get('insurance_expiry'):
        try:
            vehicle.insurance_expiry = datetime.strptime(data['insurance_expiry'], '%Y-%m-%d')
        except:
            pass
    
    if data.get('vignette_expiry'):
        try:
            vehicle.vignette_expiry = datetime.strptime(data['vignette_expiry'], '%Y-%m-%d')
        except:
            pass
    
    if data.get('last_inspection_date'):
        try:
            vehicle.last_inspection_date = datetime.strptime(data['last_inspection_date'], '%Y-%m-%d')
        except:
            pass
    
    vehicle.qr_pending_approval = True
    if data.get('fuel_type'):
        vehicle.fuel_type = data['fuel_type']
    if data.get('fiscal_class'):
        vehicle.fiscal_class = data['fiscal_class']
    if data.get('cv_class'):
        vehicle.cv_class = data['cv_class']
    if data.get('nombre_chevaux') is not None and data['nombre_chevaux'] != '':
        try:
            vehicle.nombre_chevaux = int(data['nombre_chevaux'])
        except (ValueError, TypeError):
            pass

    db.session.add(vehicle)
    db.session.commit()

    # Advance plate settings counter when the saved plate matches the sequential pattern
    _owner_island = data.get('owner_island', '')
    if _owner_island:
        import re as _re
        from app.models import PlateSettings as _PS
        _ps = _PS.get_global()
        if _ps and _ps.enabled:
            _code = _PS.ISLAND_CODE.get(_owner_island, '')
            if _re.match(r'^UC \d{4} [A-Z]$', license_plate):
                _ps.advance()
                db.session.commit()

    # Always create (or update) a CarteGrise record for admin-created vehicles
    from app.models import CarteGrise
    from datetime import datetime as _dt
    _s = lambda k: (data.get(k) or '').strip()
    cg = CarteGrise.query.filter_by(vehicle_id=vehicle.id).first()
    if cg is None:
        cg = CarteGrise(vehicle_id=vehicle.id, status='brouillon', created_by=user.username)
        db.session.add(cg)
    cg.carrosserie            = _s('carrosserie') or None
    cg.places_assises         = _s('places_assises') or None
    cg.poids_total_autorise   = _s('poids_total_autorise') or None
    cg.poids_a_vide           = _s('poids_a_vide') or None
    cg.charge_utile_ptc       = _s('charge_utile_ptc') or None
    cg.profession_proprietaire = _s('profession_proprietaire') or None
    cg.observation            = _s('observation') or None
    if _s('date_emission'):
        try:
            cg.date_emission = _dt.strptime(_s('date_emission'), '%Y-%m-%d').date()
        except Exception:
            pass
    db.session.commit()

    if vehicle.owner_phone:
        _sync_vehicle_owner_link(vehicle)

    log_user_history(
        user,
        'Véhicule créé (mobile)',
        f"Véhicule {vehicle.license_plate} - {vehicle.owner_name} ({vehicle.vehicle_type})"
    )

    return jsonify({
        "message": "Vehicle created successfully",
        "vehicle": vehicle.to_dict()
    }), 201


@api_bp.route('/vehicles/<int:vehicle_id>', methods=['PUT'])
@jwt_required(optional=True)
def api_vehicles_update(vehicle_id):
    from app.models import InsuranceAccount as _InsuranceAccount
    user = get_current_user()
    is_insurance = isinstance(user, _InsuranceAccount)
    if not user or (not is_insurance and getattr(user, 'role', None) not in ['administrateur', 'judiciaire', 'policier']):
        return jsonify({"error": "Forbidden"}), 403
    
    vehicle = Vehicle.query.get(vehicle_id)
    if not vehicle:
        return jsonify({"error": "Vehicle not found"}), 404
    
    # Check island access for judiciaire users
    if not is_insurance and getattr(user, 'role', None) == 'judiciaire' and getattr(user, 'country', None):
        if vehicle.owner_island != user.country:
            return jsonify({"error": "Forbidden"}), 403

    data = request.get_json() or {}

    # Insurance accounts may only update usage_type, insurance_company and insurance_expiry
    if is_insurance:
        allowed = {k: v for k, v in data.items() if k in ('usage_type', 'insurance_company', 'insurance_expiry', 'work_zone')}
        if not allowed:
            return jsonify({"error": "Aucun champ modifiable fourni"}), 400
        old_usage = vehicle.usage_type
        if 'usage_type' in allowed and allowed['usage_type']:
            vehicle.usage_type = allowed['usage_type']
        if 'insurance_company' in allowed:
            vehicle.insurance_company = allowed['insurance_company']
        if 'work_zone' in allowed:
            vehicle.work_zone = allowed['work_zone']
        if 'insurance_expiry' in allowed and allowed['insurance_expiry']:
            try:
                vehicle.insurance_expiry = datetime.strptime(allowed['insurance_expiry'], '%Y-%m-%d')
            except Exception:
                pass
        vehicle.updated_at = now_comoros()
        db.session.commit()
        if 'usage_type' in allowed and allowed['usage_type'] and allowed['usage_type'] != old_usage:
            db.session.add(VehicleHistory(
                vehicle_id=vehicle.id,
                action='Usage modifié',
                officer=getattr(user, 'username', str(user.id)),
                notes=f"Usage: {old_usage or '—'} → {allowed['usage_type']}"
            ))
            db.session.commit()
        return jsonify({"message": "Vehicle updated successfully", "vehicle": vehicle.to_dict()})

    # Update string fields
    if 'license_plate' in data:
        new_plate = data['license_plate'].upper().strip()
        # Check if new plate already exists (and is not this vehicle)
        existing = Vehicle.query.filter(
            Vehicle.license_plate == new_plate,
            Vehicle.id != vehicle_id
        ).first()
        if existing:
            return jsonify({"error": "Another vehicle with this license plate already exists"}), 400
        vehicle.license_plate = new_plate
    
    if 'owner_name' in data:
        vehicle.owner_name = data['owner_name']
    if 'owner_phone' in data:
        vehicle.owner_phone = data['owner_phone']
    if 'owner_island' in data:
        vehicle.owner_island = data['owner_island']
    if 'vehicle_type' in data:
        vehicle.vehicle_type = data['vehicle_type']
    if 'usage_type' in data:
        vehicle.usage_type = data['usage_type']
    if 'color' in data:
        vehicle.color = data['color']
    if 'make' in data:
        vehicle.make = data['make']
    if 'model' in data:
        vehicle.model = data['model']
    if 'year' in data:
        vehicle.year = data['year']
    if 'owner_address' in data:
        vehicle.owner_address = data['owner_address']
    if 'vin' in data:
        vehicle.vin = data['vin']
    if 'fuel_type' in data:
        vehicle.fuel_type = data['fuel_type']
    if 'fiscal_class' in data:
        vehicle.fiscal_class = data['fiscal_class']
    if 'cv_class' in data:
        vehicle.cv_class = data['cv_class']
    if 'nombre_chevaux' in data:
        raw_nb = data['nombre_chevaux']
        vehicle.nombre_chevaux = int(raw_nb) if raw_nb not in (None, '') else None
    if 'status' in data:
        vehicle.status = data['status']
    if 'insurance_company' in data:
        vehicle.insurance_company = data['insurance_company']
    if 'work_zone' in data:
        vehicle.work_zone = data['work_zone']
    if 'notes' in data:
        vehicle.notes = data['notes']

    # Update date fields
    if 'registration_date' in data and data['registration_date']:
        try:
            vehicle.registration_date = datetime.strptime(data['registration_date'], '%Y-%m-%d')
        except:
            pass
    
    if 'registration_expiry' in data and data['registration_expiry']:
        try:
            vehicle.registration_expiry = datetime.strptime(data['registration_expiry'], '%Y-%m-%d')
        except:
            pass
    
    if 'insurance_expiry' in data and data['insurance_expiry']:
        try:
            vehicle.insurance_expiry = datetime.strptime(data['insurance_expiry'], '%Y-%m-%d')
        except:
            pass
    
    if 'vignette_expiry' in data and data['vignette_expiry']:
        try:
            vehicle.vignette_expiry = datetime.strptime(data['vignette_expiry'], '%Y-%m-%d')
        except:
            pass
    
    if 'last_inspection_date' in data and data['last_inspection_date']:
        try:
            vehicle.last_inspection_date = datetime.strptime(data['last_inspection_date'], '%Y-%m-%d')
        except:
            pass
    
    vehicle.updated_at = now_comoros()
    db.session.commit()

    # Always update (or create) CarteGrise record from the edited vehicle form
    from app.models import CarteGrise
    from datetime import datetime as _cg_dt
    _cs = lambda k: (data.get(k) or '').strip()
    cg = CarteGrise.query.filter_by(vehicle_id=vehicle.id).first()
    if cg is None:
        cg = CarteGrise(vehicle_id=vehicle.id, status='brouillon', created_by=getattr(user, 'username', ''))
        db.session.add(cg)
    if 'carrosserie' in data:
        cg.carrosserie = _cs('carrosserie') or None
    if 'places_assises' in data:
        cg.places_assises = _cs('places_assises') or None
    if 'poids_total_autorise' in data:
        cg.poids_total_autorise = _cs('poids_total_autorise') or None
    if 'poids_a_vide' in data:
        cg.poids_a_vide = _cs('poids_a_vide') or None
    if 'charge_utile_ptc' in data:
        cg.charge_utile_ptc = _cs('charge_utile_ptc') or None
    if 'profession_proprietaire' in data:
        cg.profession_proprietaire = _cs('profession_proprietaire') or None
    if 'observation' in data:
        cg.observation = _cs('observation') or None
    if 'date_emission' in data:
        raw_de = _cs('date_emission')
        if raw_de:
            try:
                cg.date_emission = _cg_dt.strptime(raw_de, '%Y-%m-%d').date()
            except Exception:
                pass
        else:
            cg.date_emission = None
    db.session.commit()

    if 'owner_phone' in data or 'owner_name' in data:
        _sync_vehicle_owner_link(vehicle)

    changed_fields = []
    for field in [
        'license_plate', 'owner_name', 'owner_phone', 'owner_island',
        'vehicle_type', 'usage_type', 'color', 'make', 'model', 'year',
        'owner_address', 'vin', 'status', 'insurance_company', 'notes',
        'registration_date', 'registration_expiry', 'insurance_expiry',
        'vignette_expiry', 'last_inspection_date'
    ]:
        if field in data:
            changed_fields.append(field.replace('_', ' '))

    if changed_fields:
        log_user_history(
            user,
            'Véhicule modifié (mobile)',
            f"Véhicule {vehicle.license_plate}: {', '.join(changed_fields)}"
        )
    
    return jsonify({
        "message": "Vehicle updated successfully",
        "vehicle": vehicle.to_dict()
    })


@api_bp.route('/vehicles/<int:vehicle_id>/save-cg', methods=['POST'])
@login_required
def api_vehicle_save_cg(vehicle_id):
    """Dedicated endpoint to save Carte Grise fields for a vehicle."""
    from app.models import CarteGrise
    from datetime import datetime as _cg_dt
    user = get_current_user()
    if not user or getattr(user, 'role', None) not in ['administrateur', 'judiciaire']:
        return jsonify({'error': 'Forbidden'}), 403
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    data = request.get_json() or {}
    _s = lambda k: (data.get(k) or '').strip()
    cg = CarteGrise.query.filter_by(vehicle_id=vehicle_id).first()
    if cg is None:
        cg = CarteGrise(vehicle_id=vehicle_id, status='brouillon', created_by=getattr(user, 'username', ''))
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
    else:
        cg.date_emission = None
    db.session.commit()
    return jsonify({'success': True, 'carte_grise': cg.to_dict()})


@api_bp.route('/vehicles/<int:vehicle_id>/status', methods=['PUT'])
@jwt_required(optional=True)
def api_vehicles_update_status(vehicle_id):
    user = get_current_user()
    if not user or user.role not in ['administrateur', 'judiciaire', 'policier']:
        return jsonify({"error": "Forbidden"}), 403

    validation_error = validate_jwt_session()
    if validation_error:
        return validation_error

    vehicle = Vehicle.query.get(vehicle_id)
    if not vehicle:
        return jsonify({"error": "Vehicle not found"}), 404

    if user.role == 'judiciaire' and user.country:
        if vehicle.owner_island != user.country:
            return jsonify({"error": "Forbidden"}), 403

    data = request.get_json() or {}
    status = str(data.get('status', '')).strip().lower()
    if status not in ['active', 'inactive', 'suspended']:
        return jsonify({"error": "Invalid status"}), 400

    old_status = vehicle.status
    vehicle.status = status
    vehicle.updated_at = now_comoros()

    from app.models import VehicleHistory
    status_labels = {
        'active': 'Actif',
        'inactive': 'Inactif',
        'suspended': 'Suspendu',
    }
    db.session.add(VehicleHistory(
        vehicle_id=vehicle.id,
        action='Statut du véhicule modifié (mobile)',
        officer=getattr(user, 'username', '') or '',
        notes=f"Statut changé de {status_labels.get(old_status, old_status or 'Inconnu')} à {status_labels.get(status, status or 'Inconnu')}"
    ))
    db.session.commit()

    return jsonify({
        "message": "Vehicle status updated successfully",
        "vehicle": vehicle.to_dict()
    })


@api_bp.route('/fines/create', methods=['POST'])
@jwt_required()
def api_fines_create():
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Forbidden"}), 403

    # Accept both JSON (no photo) and multipart/form-data (optional photo)
    if request.content_type and 'multipart/form-data' in request.content_type:
        data = request.form
    else:
        data = request.get_json() or {}

    vehicle_id = data.get('vehicle_id')
    fine_type_id = data.get('fine_type_id')
    reason = data.get('reason')

    if not vehicle_id or not fine_type_id or not reason:
        return jsonify({"error": "Missing required fields"}), 400

    try:
        vehicle_id = int(vehicle_id)
        fine_type_id = int(fine_type_id)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid vehicle_id or fine_type_id"}), 400

    vehicle = Vehicle.query.get(vehicle_id)
    if not vehicle:
        return jsonify({"error": "Vehicle not found"}), 404

    fine_type = FineType.query.get(fine_type_id)
    if not fine_type or not fine_type.category:
        return jsonify({"error": "Invalid fine_type_id"}), 400
    amount = float(fine_type.category.min_price)

    photo_filename = None
    # Accept direct Cloudinary URL (mobile direct-upload flow)
    photo_url_direct = request.form.get('photo_url') or request.json.get('photo_url') if request.is_json else request.form.get('photo_url')
    if photo_url_direct and photo_url_direct.startswith('https://'):
        photo_filename = photo_url_direct
    else:
        photo_file = request.files.get('photo')
        if photo_file and photo_file.filename:
            if not photo_file.content_type.startswith('image/'):
                return jsonify({"error": "Only image files allowed for photo"}), 400
            from app.cloudinary_utils import is_cloudinary_enabled, upload_file as cloud_upload
            if is_cloudinary_enabled():
                photo_filename = cloud_upload(photo_file, 'fine_photos')
            else:
                upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'fine_photos')
                os.makedirs(upload_dir, exist_ok=True)
                ext = secure_filename(photo_file.filename).rsplit('.', 1)[-1] if '.' in photo_file.filename else 'jpg'
                photo_filename = f"{uuid.uuid4()}.{ext}"
                photo_file.save(os.path.join(upload_dir, photo_filename))

    fine = Fine(
        vehicle_id=vehicle_id,
        amount=amount,
        base_amount=amount,
        fine_type_id=fine_type_id,
        reason=reason,
        officer=user.username,
        issued_at=now_comoros(),
        paid=False,
        photo_filename=photo_filename
    )

    db.session.add(fine)
    db.session.commit()

    log_user_history(
        user,
        'Amende créée (mobile)',
        f"Amende pour {vehicle.license_plate}: {reason} ({amount})"
    )

    # Send push notification to vehicle owner (backgrounded — never delays this response)
    send_async(send_fine_push_notification, ref(vehicle), ref(fine))

    return jsonify({
        "message": "Fine created successfully",
        "fine": fine.to_dict()
    }), 201


@api_bp.route('/profile', methods=['GET'])
@jwt_required()
def api_profile():
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user:
        return jsonify({"error": "User not found"}), 404
    
    return jsonify({
        "user": {
            "id": user.id,
            "username": user.username,
            "full_name": user.full_name,
            "email": user.email,
            "phone": user.phone,
            "role": user.role
        }
    })


@api_bp.route('/profile/update', methods=['POST'])
@jwt_required()
def api_profile_update():
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user:
        return jsonify({"error": "User not found"}), 404
    
    data = request.get_json() or {}
    
    if 'full_name' in data:
        user.full_name = data['full_name']
    if 'email' in data:
        user.email = data['email']
    if 'phone' in data:
        user.phone = data['phone']
    
    db.session.commit()

    log_user_history(
        user,
        'Profil modifié (mobile)',
        'Modification du profil depuis l\'application mobile'
    )
    
    return jsonify({
        "message": "Profile updated successfully",
        "user": {
            "id": user.id,
            "username": user.username,
            "full_name": user.full_name,
            "email": user.email,
            "phone": user.phone,
            "role": user.role
        }
    })


@api_bp.route('/profile/change-password', methods=['POST'])
@jwt_required()
def api_profile_change_password():
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user:
        return jsonify({"error": "User not found"}), 404
    
    data = request.get_json() or {}
    current_password = data.get('current_password')
    new_password = data.get('new_password')
    
    if not current_password or not new_password:
        return jsonify({"error": "Missing required fields"}), 400
    
    if not user.check_password(current_password):
        return jsonify({"error": "Current password is incorrect"}), 401
    
    if len(new_password) < 6:
        return jsonify({"error": "New password must be at least 6 characters"}), 400
    
    user.set_password(new_password)
    db.session.commit()

    log_user_history(
        user,
        'Mot de passe modifié (mobile)',
        'Changement du mot de passe depuis l\'application mobile'
    )
    
    return jsonify({"message": "Password changed successfully"})


@api_bp.route('/reports/vehicles-with-fines', methods=['GET'])
@jwt_required()
def api_reports_vehicles_with_fines():
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Forbidden"}), 403
    
    # Get vehicles with their fines count and amounts
    from sqlalchemy import func, case
    
    vehicles_with_fines = db.session.query(
        Vehicle.id,
        Vehicle.license_plate,
        Vehicle.owner_name,
        Vehicle.vehicle_type,
        Vehicle.track_token,
        func.count(Fine.id).label('fines_count'),
        func.sum(Fine.amount).label('total_amount')
    ).join(
        Fine, Vehicle.id == Fine.vehicle_id
    )
    
    # Apply island filter for judiciaire and policier users
    if user.role in ['judiciaire', 'policier'] and user.country:
        vehicles_with_fines = vehicles_with_fines.filter(Vehicle.owner_island == user.country)
    
    vehicles_with_fines = vehicles_with_fines.group_by(
        Vehicle.id
    ).order_by(
        func.count(Fine.id).desc()
    ).all()
    
    vehicles_data = []
    for v in vehicles_with_fines:
        # Count unpaid fines for this vehicle
        unpaid_count = db.session.query(func.count(Fine.id)).filter(
            Fine.vehicle_id == v.id,
            Fine.paid == False
        ).scalar() or 0
        
        unpaid_amount = db.session.query(func.sum(Fine.amount)).filter(
            Fine.vehicle_id == v.id,
            Fine.paid == False
        ).scalar() or 0
        
        vehicles_data.append({
            'id': v.id,
            'license_plate': v.license_plate,
            'owner_name': v.owner_name,
            'vehicle_type': v.vehicle_type,
            'track_token': v.track_token,
            'fines_count': v.fines_count,
            'total_amount': float(v.total_amount or 0),
            'unpaid_count': unpaid_count,
            'unpaid_amount': float(unpaid_amount or 0)
        })
    
    # Calculate statistics
    stats_query = db.session.query(Fine).join(Vehicle)
    if user.role in ['judiciaire', 'policier'] and user.country:
        stats_query = stats_query.filter(Vehicle.owner_island == user.country)
    
    total_fines = stats_query.with_entities(func.count(Fine.id)).scalar() or 0
    unpaid_fines = stats_query.filter(Fine.paid == False).with_entities(func.count(Fine.id)).scalar() or 0
    total_amount = stats_query.with_entities(func.sum(Fine.amount)).scalar() or 0
    
    expired_query = db.session.query(Vehicle).filter(
        Vehicle.registration_expiry < now_comoros().date()
    )
    if user.role in ['judiciaire', 'policier'] and user.country:
        expired_query = expired_query.filter(Vehicle.owner_island == user.country)
    expired_count = expired_query.with_entities(func.count(Vehicle.id)).scalar() or 0
    
    stats = {
        'totalFines': total_fines,
        'unpaidFines': unpaid_fines,
        'totalAmount': float(total_amount),
        'expiredCount': expired_count
    }
    
    return jsonify({
        "vehicles": vehicles_data,
        "stats": stats
    })


@api_bp.route('/reports/expired-registrations', methods=['GET'])
@jwt_required()
def api_reports_expired_registrations():
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Forbidden"}), 403
    
    # Get vehicles with expired vignette
    now = now_comoros()
    expired_vehicles_query = Vehicle.query.filter(
        Vehicle.vignette_expiry != None,
        Vehicle.vignette_expiry < now
    )

    # Apply island filter for judiciaire and policier users
    if user.role in ['judiciaire', 'policier'] and user.country:
        expired_vehicles_query = expired_vehicles_query.filter(Vehicle.owner_island == user.country)

    expired_vehicles = expired_vehicles_query.order_by(
        Vehicle.vignette_expiry.asc()
    ).all()

    vehicles_data = []
    for vehicle in expired_vehicles:
        vehicles_data.append({
            'id': vehicle.id,
            'license_plate': vehicle.license_plate,
            'owner_name': vehicle.owner_name,
            'vehicle_type': vehicle.vehicle_type,
            'registration_expiry': vehicle.vignette_expiry.isoformat() if vehicle.vignette_expiry else None,
            'track_token': vehicle.track_token
        })
    
    return jsonify({
        "vehicles": vehicles_data
    })


@api_bp.route('/reports/expired-insurances', methods=['GET'])
@jwt_required()
def api_reports_expired_insurances():
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Forbidden"}), 403

    # Get vehicles with expired insurance
    expired_insurance_query = Vehicle.query.filter(
        Vehicle.insurance_expiry != None,
        Vehicle.insurance_expiry < now_comoros().date()
    )
    
    # Apply island filter for judiciaire and policier users
    if user.role in ['judiciaire', 'policier'] and user.country:
        expired_insurance_query = expired_insurance_query.filter(Vehicle.owner_island == user.country)
    
    expired_insurance_vehicles = expired_insurance_query.order_by(
        Vehicle.insurance_expiry.asc()
    ).all()

    vehicles_data = []
    for vehicle in expired_insurance_vehicles:
        vehicles_data.append({
            'id': vehicle.id,
            'license_plate': vehicle.license_plate,
            'owner_name': vehicle.owner_name,
            'vehicle_type': vehicle.vehicle_type,
            'insurance_company': vehicle.insurance_company or '',
            'insurance_expiry': vehicle.insurance_expiry.isoformat() if vehicle.insurance_expiry else None,
            'track_token': vehicle.track_token
        })

    return jsonify({
        "vehicles": vehicles_data
    })


@api_bp.route('/vehicles/<int:vehicle_id>/qr-code', methods=['GET'])
@jwt_required()
def api_vehicle_qr_code(vehicle_id):
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Forbidden"}), 403
    
    vehicle = Vehicle.query.get(vehicle_id)
    if not vehicle:
        return jsonify({"error": "Vehicle not found"}), 404
    
    # Apply island filter for policier and judiciaire users
    if user.role in ['policier', 'judiciaire'] and user.country:
        if vehicle.owner_island != user.country:
            return jsonify({"error": "Forbidden"}), 403
    
    try:
        import qrcode
        import io
        import base64
        from PIL import Image
        
        # Create QR code with tracking token
        qr_data = f"VEHICLE_TRACK:{vehicle.track_token}"
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_L,
            box_size=10,
            border=4,
        )
        qr.add_data(qr_data)
        qr.make(fit=True)
        
        # Create image
        img = qr.make_image(fill_color="black", back_color="white")
        
        # Convert to base64
        buffer = io.BytesIO()
        img.save(buffer, format='PNG')
        buffer.seek(0)
        
        qr_code_base64 = base64.b64encode(buffer.getvalue()).decode()
        
        return jsonify({
            "qr_code": f"data:image/png;base64,{qr_code_base64}",
            "track_token": vehicle.track_token,
            "vehicle": vehicle.to_dict()
        })
        
    except Exception as e:
        return jsonify({"error": f"Failed to generate QR code: {str(e)}"}), 500


# ===== PHONES MANAGEMENT =====

@api_bp.route('/phones/list', methods=['GET'])
@login_required
def api_phones_list():
    """Get all phones"""
    country = request.args.get('country', '')
    query = Phone.query
    query = apply_island_filter(query, Phone.island, force_country=country)
    phones = query.order_by(Phone.created_at.desc()).all()
    return jsonify({
        'success': True,
        'phones': [p.to_dict() for p in phones]
    })


@api_bp.route('/phones', methods=['POST'])
@login_required
def api_phone_create():
    """Create a new phone"""
    data = request.get_json() or {}
    
    if not data.get('brand') or not data.get('model'):
        return jsonify({'error': 'Brand and model are required'}), 400
    
    phone = Phone(
        brand=data.get('brand').strip(),
        model=data.get('model').strip(),
        color=data.get('color', '').strip() or None,
        island=data.get('island', '').strip() or None,
        status=data.get('status', 'active'),
        notes=data.get('notes', '').strip() or None
    )
    
    db.session.add(phone)
    db.session.flush()  # Generate ID
    phone.phone_code = f"TP{phone.id:05d}"  # Generate compact code like TP00001
    db.session.commit()

    log_user_history(
        current_user,
        'Téléphone créé (mobile)',
        f"Téléphone {phone.phone_code} - {phone.brand} {phone.model}"
    )
    
    return jsonify(phone.to_dict()), 201


@api_bp.route('/phones/<int:phone_id>', methods=['GET'])
@login_required
def api_phone_get(phone_id):
    """Get a specific phone"""
    phone = Phone.query.get(phone_id)
    if not phone:
        return jsonify({'error': 'Phone not found'}), 404
    
    # Check island access for policier users
    if current_user.role == 'policier' and current_user.country:
        if not phone.island or phone.island != current_user.country:
            return jsonify({'error': 'Unauthorized access to phone from different island'}), 403
    
    return jsonify(phone.to_dict())


@api_bp.route('/phones/<int:phone_id>', methods=['PUT'])
@login_required
def api_phone_update(phone_id):
    """Update a phone"""
    phone = Phone.query.get(phone_id)
    if not phone:
        return jsonify({'error': 'Phone not found'}), 404
    
    # Check island access for policier users - restrict to own island
    if current_user.role == 'policier' and current_user.country:
        if not phone.island or phone.island != current_user.country:
            return jsonify({'error': 'Cannot update phone from different island'}), 403
    
    data = request.get_json() or {}
    
    if data.get('brand'):
        phone.brand = data['brand'].strip()
    if data.get('model'):
        phone.model = data['model'].strip()
    if 'color' in data:
        phone.color = data['color'].strip() if data['color'] else None
    if 'island' in data:
        phone.island = data['island'].strip() if data['island'] else None
    if data.get('status'):
        phone.status = data['status']
    if 'notes' in data:
        phone.notes = data['notes'].strip() if data['notes'] else None
    
    db.session.commit()

    log_user_history(
        current_user,
        'Téléphone modifié (mobile)',
        f"Téléphone {phone.phone_code} mis à jour"
    )
    
    return jsonify(phone.to_dict())


@api_bp.route('/phones/<int:phone_id>', methods=['DELETE'])
@login_required
def api_phone_delete(phone_id):
    """Delete a phone"""
    phone = Phone.query.get(phone_id)
    if not phone:
        return jsonify({'error': 'Phone not found'}), 404

    phone_code = phone.phone_code
    
    db.session.delete(phone)
    db.session.commit()

    log_user_history(
        current_user,
        'Téléphone supprimé (mobile)',
        f"Téléphone {phone_code} supprimé"
    )
    
    return jsonify({'ok': True})


@api_bp.route('/phone/<int:phone_id>/qrcode', methods=['GET'])
@login_required
def api_phone_qrcode(phone_id):
    """Generate QR code for a phone - encodes the dynamic qr_code_data"""
    phone = Phone.query.get(phone_id)
    if not phone:
        return jsonify({'error': 'Phone not found'}), 404
    
    # Check island access for policier users
    if current_user.role == 'policier' and current_user.country:
        if not phone.island or phone.island != current_user.country:
            return jsonify({'error': 'Unauthorized access to phone from different island'}), 403
    
    # If phone doesn't have a QR code, generate one
    if not phone.qr_code_data:
        phone.generate_qr_code()
        db.session.commit()
    
    try:
        # Generate QR code with the dynamic qr_code_data
        # This includes phone_code + daily-changing UUID
        qr = qrcode.QRCode(
            version=1,
            error_correction=qrcode.constants.ERROR_CORRECT_H,
            box_size=10,
            border=2,
        )
        qr.add_data(phone.qr_code_data)
        qr.make(fit=True)
        
        img = qr.make_image(fill_color="black", back_color="white")
        
        # Save to BytesIO object
        img_io = BytesIO()
        img.save(img_io, 'PNG')
        img_io.seek(0)
        
        return send_file(
            img_io,
            mimetype='image/png',
            as_attachment=True,
            download_name=f'phone_{phone.phone_code}_qrcode.png'
        )
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ===== PHONE USAGE MANAGEMENT =====

@api_bp.route('/phone-usage/checkout', methods=['POST'])
@login_required
def api_checkout_phone():
    """Check out a phone to a user"""
    data = request.get_json() or {}
    phone_id = data.get('phone_id')
    user_id = data.get('user_id')
    # Handle notes safely - can be None or empty string
    notes = data.get('notes')
    if notes:
        notes = notes.strip() or None
    else:
        notes = None
    checkout_at = data.get('checkout_at')  # Optional: for manual borrow by admin/judiciaire
    
    if not phone_id or not user_id:
        return jsonify({'error': 'phone_id and user_id are required'}), 400
    
    phone = Phone.query.get(phone_id)
    if not phone:
        return jsonify({'error': 'Phone not found'}), 404
    
    user = User.query.get(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404
    
    # Check if phone is already checked out
    active_usage = PhoneUsage.query.filter_by(phone_id=phone_id, checkin_at=None).first()
    if active_usage:
        return jsonify({'error': f'Phone already checked out to {active_usage.user.username}'}), 400
    
    # Use provided checkout_at or current time
    if checkout_at:
        try:
            from datetime import datetime
            # Clean up the ISO string for parsing
            # Remove 'Z' and replace it with empty (assume UTC)
            clean_checkout = checkout_at.replace('Z', '')
            # Remove timezone offset if present
            if '+' in clean_checkout:
                clean_checkout = clean_checkout.split('+')[0]
            elif clean_checkout.count('-') > 2:  # More than date dashes
                # Has timezone offset
                clean_checkout = clean_checkout[:clean_checkout.rfind('-')]
            
            # Parse using fromisoformat
            checkout_datetime = datetime.fromisoformat(clean_checkout)
        except Exception as e:
            print(f'Date parsing error: {str(e)}, Input: {checkout_at}')
            return jsonify({'error': f'Invalid date format. Please use ISO 8601 format.'}), 400
    else:
        checkout_datetime = now_comoros()
    
    usage = PhoneUsage(
        phone_id=phone_id,
        user_id=user_id,
        checkout_at=checkout_datetime,
        notes=notes
    )
    
    db.session.add(usage)
    db.session.commit()

    lender_name = getattr(current_user, 'username', 'system') if current_user else 'system'
    log_user_history(
        user,
        'Téléphone emprunté',
        f"Téléphone {phone.phone_code} emprunté à {lender_name}" + (f" - Notes: {notes}" if notes else '')
    )
    
    return jsonify(usage.to_dict()), 201


@api_bp.route('/phone-usage/<int:usage_id>/checkin', methods=['POST'])
@login_required
def api_checkin_phone(usage_id):
    """Check in a phone from a user"""
    usage = PhoneUsage.query.get(usage_id)
    if not usage:
        return jsonify({'error': 'Usage record not found'}), 404
    
    if usage.checkin_at:
        return jsonify({'error': 'Phone already checked in'}), 400
    
    usage.checkin_at = now_comoros()
    db.session.commit()

    log_user_history(
        usage.user,
        'Téléphone retourné',
        f"Téléphone {usage.phone.phone_code if usage.phone else usage.phone_id} retourné"
    )
    
    return jsonify(usage.to_dict())


@api_bp.route('/phone-usage/list', methods=['GET'])
@login_required
def api_phone_usage_list():
    """Get phone usage records - by default only active (checked out) phones"""
    # Get query parameter: show_all=true to show all records, otherwise only active
    show_all = request.args.get('show_all', 'false').lower() == 'true'
    country = request.args.get('country', '')
    
    query = PhoneUsage.query.join(Phone)
    query = apply_island_filter(query, Phone.island, force_country=country)
    
    if show_all:
        usages = query.order_by(PhoneUsage.checkout_at.desc()).all()
    else:
        # Show only currently checked out phones (checkin_at is NULL)
        usages = query.filter(PhoneUsage.checkin_at.is_(None)).order_by(PhoneUsage.checkout_at.desc()).all()
    
    return jsonify([u.to_dict() for u in usages])


@api_bp.route('/phone-usage/stats', methods=['GET'])
@login_required
def api_phone_usage_stats():
    """Get phone usage statistics"""
    country = request.args.get('country', '')
    
    query_phones = Phone.query
    query_phones = apply_island_filter(query_phones, Phone.island, force_country=country)
    
    total_phones = query_phones.count()
    active_phones = query_phones.filter_by(status='active').count()
    inactive_phones = query_phones.filter_by(status='inactive').count()
    
    query_usages = PhoneUsage.query.join(Phone)
    query_usages = apply_island_filter(query_usages, Phone.island, force_country=country)
    active_usages = query_usages.filter(PhoneUsage.checkin_at.is_(None)).count()
    
    return jsonify({
        'total_phones': total_phones,
        'active_phones': active_phones,
        'inactive_phones': inactive_phones,
        'phones_currently_checked_out': active_usages
    })


@api_bp.route('/users/list', methods=['GET'])
@login_required
def api_users_list():
    """Get all users - no country filtering"""
    # Show all policiers and admins regardless of country
    query = User.query.filter(User.role.in_(['policier', 'administrateur']))
    users = query.order_by(User.username).all()
    
    return jsonify([{
        'id': u.id,
        'username': u.username,
        'full_name': u.full_name,
        'email': u.email,
        'phone': u.phone,
        'country': u.country,
        'region': u.region,
        'role': u.role,
        'is_active': u.is_active,
        'created_at': u.created_at.strftime('%d/%m/%Y %H:%M') if u.created_at else None
    } for u in users])


@api_bp.route('/users/policiers', methods=['GET'])
@login_required
def api_policiers_list():
    """Get list of policiers - accessible to admin, judiciaire and policier.
    If judiciaire or policier, filters by their country. If admin, shows all."""
    # Allow admin, judiciaire and policier to access this endpoint
    if not (current_user.is_admin or current_user.role in ('judiciaire', 'policier')):
        return jsonify({'error': 'Unauthorized'}), 403

    query = User.query.filter(User.role == 'policier')

    # If user is judiciaire or policier, filter by their country
    if current_user.role in ('judiciaire', 'policier') and current_user.country:
        query = query.filter(User.country == current_user.country)
    
    users = query.order_by(User.username).all()
    return jsonify([{
        'id': u.id,
        'username': u.username,
        'full_name': u.full_name,
        'email': u.email,
        'phone': u.phone,
        'country': u.country,
        'region': u.region,
        'role': u.role,
        'is_active': u.is_active,
        'created_at': u.created_at.strftime('%d/%m/%Y %H:%M') if u.created_at else None
    } for u in users])


@api_bp.route('/users/<int:user_id>/details', methods=['GET'])
@login_required
def api_user_details(user_id):
    """Get details for a specific user"""
    user = User.query.get(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404
    
    return jsonify({
        'id': user.id,
        'username': user.username,
        'full_name': user.full_name,
        'email': user.email,
        'phone': user.phone,
        'country': user.country,
        'region': user.region,
        'role': user.role,
        'is_active': user.is_active,
        'created_at': user.created_at.strftime('%d/%m/%Y %H:%M') if user.created_at else None
    })


@api_bp.route('/users/<int:user_id>/officer-history', methods=['GET'])
@login_required
def api_officer_history(user_id):
    """Fines issued and point reductions done by a given officer (by username)."""
    user = User.query.get(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404

    fines = Fine.query.filter_by(officer=user.username).order_by(Fine.issued_at.desc()).limit(200).all()
    fines_data = []
    for f in fines:
        fines_data.append({
            'id':         f.id,
            'plate':      f.vehicle.license_plate if f.vehicle else '—',
            'reason':     f.reason,
            'amount':     float(f.amount),
            'paid':       f.paid,
            'issued_at':  f.issued_at.strftime('%d/%m/%Y %H:%M') if f.issued_at else '—',
        })

    reductions = PointReductionHistory.query.filter_by(created_by=user.username)\
        .order_by(PointReductionHistory.created_at.desc()).limit(200).all()
    reductions_data = []
    for r in reductions:
        lic = DriverLicense.query.get(r.license_id)
        holder = f"{lic.holder_firstname or ''} {lic.holder_name}".strip() if lic else '—'
        reductions_data.append({
            'id':              r.id,
            'holder':          holder,
            'license_number':  lic.license_number if lic else '—',
            'reason':          r.reason_label,
            'points_deducted': r.points_deducted,
            'points_before':   r.points_before,
            'points_after':    r.points_after,
            'created_at':      r.created_at.strftime('%d/%m/%Y %H:%M') if r.created_at else '—',
        })

    scans = (VehicleHistory.query
             .filter_by(action='Scan mobile', officer=user.username)
             .order_by(VehicleHistory.created_at.desc())
             .limit(500).all())
    scans_data = []
    today = now_comoros().date()
    for s in scans:
        v = s.vehicle
        insurance_ok = bool(v and v.insurance_expiry and v.insurance_expiry.date() >= today)
        vignette_ok  = bool(v and v.vignette_expiry  and v.vignette_expiry.date()  >= today)
        unpaid_fines = []
        if v:
            try:
                for f in Fine.query.filter_by(vehicle_id=v.id, paid=False).all():
                    unpaid_fines.append({
                        'reason': f.reason or '',
                        'amount': float(f.amount or 0),
                        'issued_at': f.issued_at.strftime('%d/%m/%Y') if f.issued_at else '—',
                    })
            except Exception:
                pass
        scans_data.append({
            'id':            s.id,
            'plate':         v.license_plate if v else '—',
            'owner':         v.owner_name if v else '—',
            'scanned_at':    s.created_at.strftime('%d/%m/%Y %H:%M') if s.created_at else '—',
            'insurance_ok':  insurance_ok,
            'vignette_ok':   vignette_ok,
            'insurance_expiry': v.insurance_expiry.strftime('%d/%m/%Y') if v and v.insurance_expiry else None,
            'vignette_expiry':  v.vignette_expiry.strftime('%d/%m/%Y')  if v and v.vignette_expiry  else None,
            'unpaid_fines':  unpaid_fines,
        })

    return jsonify({'fines': fines_data, 'reductions': reductions_data, 'scans': scans_data})


@api_bp.route('/phone/<int:phone_id>/usage-history', methods=['GET'])
@login_required
def api_phone_usage_history(phone_id):
    """Get usage history for a specific phone"""
    from sqlalchemy import and_, or_
    
    phone = Phone.query.get(phone_id)
    if not phone:
        return jsonify({'error': 'Phone not found'}), 404
    error_response = check_island_access(phone.island)
    if error_response:
        return error_response
    
    usages_query = PhoneUsage.query.filter_by(phone_id=phone_id)
    
    # For judiciaire users, filter usages to only show their country's users
    if current_user.role == 'judiciaire' and current_user.country:
        # Join with User table and filter by country
        # Show only: administrators (any country) OR users with same country (must not be NULL)
        usages_query = usages_query.join(User).filter(
            or_(
                User.role == 'administrateur',
                and_(
                    User.country == current_user.country,
                    User.country.isnot(None)  # Ensure country is not NULL
                )
            )
        )
    
    usages = usages_query.order_by(PhoneUsage.checkout_at.desc()).all()
    
    return jsonify({
        'phone': phone.to_dict(),
        'usages': [u.to_dict() for u in usages]
    })


@api_bp.route('/phone/scan', methods=['POST'])
@jwt_required()
def api_scan_phone_qr():
    """Mobile app: Scan QR code to checkout/checkin a phone"""
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Unauthorized"}), 403
    
    data = request.get_json() or {}
    phone_id = data.get('phone_id')
    phone_code = data.get('phone_code')
    qr_code_data = data.get('qr_code_data')  # The scanned QR code (format: T00001_abc123)
    
    # If qr_code_data is provided, extract phone_code from it
    if qr_code_data and not phone_code:
        # Format: "T00001_uuid" - extract the phone_code part
        phone_code = qr_code_data.split('_')[0] if '_' in qr_code_data else qr_code_data
    
    # Find phone by ID or code
    phone = None
    if phone_id:
        phone = Phone.query.get(phone_id)
    elif phone_code:
        phone = Phone.query.filter_by(phone_code=phone_code).first()
    else:
        return jsonify({'error': 'phone_id, phone_code, or qr_code_data required'}), 400
    
    if not phone:
        return jsonify({
            'error': 'Phone not found',
            'phone_code': phone_code,
            'qr_data_received': qr_code_data
        }), 404
    
    if phone.status != 'active':
        return jsonify({'error': 'Phone is inactive'}), 400
    
    # For policier users with assigned country, check island match
    if user.role == 'policier' and user.country:
        if not phone.island or phone.island != user.country:
            return jsonify({
                'error': f'Cannot checkout phone from {phone.island or "unknown island"}. You are assigned to {user.country}.',
                'user_country': user.country,
                'phone_island': phone.island,
                'reason': 'Island mismatch'
            }), 400
    
    # Check if phone is currently checked out
    active_usage = PhoneUsage.query.filter_by(phone_id=phone.id, checkin_at=None).first()
    
    if active_usage:
        # Phone is checked out - check if it's by this user
        if active_usage.user_id != user.id:
            return jsonify({
                'error': f'Phone is currently checked out by {active_usage.user.username}',
                'current_user': active_usage.user.username
            }), 400
        
        # For check-in, verify QR code if provided
        if qr_code_data:
            # The scanned QR code must match the current phone's QR code
            if not phone.qr_code_data or phone.qr_code_data != qr_code_data:
                return jsonify({
                    'error': 'Invalid QR code. The QR code for this phone has changed. Please scan the current QR code at the station.',
                    'phone_code': phone.phone_code,
                    'reason': 'QR code mismatch - daily QR code rotation active',
                    'expected_qr': phone.qr_code_data,
                    'received_qr': qr_code_data
                }), 400
        
        # Check in the phone
        active_usage.checkin_at = now_comoros()
        db.session.commit()

        log_user_history(
            user,
            'Téléphone retourné (mobile)',
            f"Téléphone {phone.phone_code} retourné via scan QR"
        )
        
        return jsonify({
            'action': 'checkin',
            'message': f'Phone {phone.phone_code} returned successfully',
            'usage': active_usage.to_dict()
        }), 200
    else:
        # Check out the phone
        usage = PhoneUsage(
            phone_id=phone.id,
            user_id=user.id,
            checkout_at=now_comoros()
        )
        db.session.add(usage)
        db.session.commit()

        log_user_history(
            user,
            'Téléphone attribué (mobile)',
            f"Téléphone {phone.phone_code} attribué via scan QR"
        )
        
        return jsonify({
            'action': 'checkout',
            'message': f'Phone {phone.phone_code} checked out successfully',
            'usage': usage.to_dict()
        }), 201


@api_bp.route('/phone/<phone_code>/current-status', methods=['GET'])
@jwt_required()
def api_phone_current_status(phone_code):
    """Check the current status of a phone (if it's still checked out)"""
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Unauthorized"}), 403
    
    # Find phone by code
    phone = Phone.query.filter_by(phone_code=phone_code).first()
    if not phone:
        return jsonify({'error': 'Phone not found'}), 404
    
    # Check for active (checked out) usage
    active_usage = PhoneUsage.query.filter_by(phone_id=phone.id, checkin_at=None).first()
    
    # For policiers, allow status check if they have the phone checked out, even if island doesn't match
    # (This handles legacy data where phones might not have island assigned)
    if user.role == 'policier' and not active_usage:
        # Phone is not checked out by anyone - only allow check if user has island access
        if user.country and phone.island and phone.island != user.country:
            return jsonify({'error': 'Unauthorized: Phone from different island'}), 403
    
    return jsonify({
        'phone_code': phone_code,
        'is_checked_out': active_usage is not None,
        'checked_out_by': active_usage.user.username if active_usage else None,
        'checked_out_at': active_usage.checkout_at.isoformat() if active_usage else None,
        'is_checked_out_by_current_user': active_usage and active_usage.user_id == user.id
    })

@api_bp.route('/phone/manual-checkout', methods=['POST'])
@jwt_required()
def api_manual_checkout_debug():
    """Admin endpoint to manually checkout a phone to a user (for setup purposes)"""
    uid = get_jwt_identity()
    admin = User.query.get(int(uid))
    
    if not admin or admin.role != 'administrateur':
        return jsonify({"error": "Only admins can use this"}), 403
    
    data = request.get_json()
    phone_code = data.get('phone_code')
    username = data.get('username')
    
    if not phone_code or not username:
        return jsonify({"error": "phone_code and username required"}), 400
    
    # Find phone
    phone = Phone.query.filter_by(phone_code=phone_code).first()
    if not phone:
        return jsonify({"error": f"Phone {phone_code} not found"}), 404
    
    # Find user
    user = User.query.filter_by(username=username).first()
    if not user:
        return jsonify({"error": f"User {username} not found"}), 404
    
    # Check if already checked out to someone else
    existing = PhoneUsage.query.filter_by(phone_id=phone.id, checkin_at=None).first()
    if existing and existing.user_id != user.id:
        return jsonify({"error": f"Phone already checked out to {existing.user.username}"}), 409
    
    # If already checked out to same user, return it
    if existing and existing.user_id == user.id:
        return jsonify({
            'message': f'Phone {phone_code} already checked out to {user.username}',
            'phone': existing.to_dict()
        })
    
    # Create new checkout
    from datetime import datetime
    usage = PhoneUsage(
        phone_id=phone.id,
        user_id=user.id,
        checkout_at=now_comoros(),
        notes=f"Manual checkout by admin {admin.username}"
    )
    db.session.add(usage)
    db.session.commit()

    log_user_history(
        user,
        'Téléphone emprunté',
        f"Téléphone {phone.phone_code} attribué par {admin.username}"
    )

    log_user_history(
        admin,
        'Téléphone attribué manuellement (mobile)',
        f"Téléphone {phone.phone_code} attribué à {user.username}"
    )
    
    print(f"[MANUAL CHECKOUT] Phone {phone_code} checked out to {user.username}")
    
    return jsonify({
        'message': f'Phone {phone_code} successfully checked out to {user.username}',
        'phone': usage.to_dict()
    }), 201

@api_bp.route('/debug/user-phones', methods=['GET'])
@jwt_required()
def api_debug_user_phones():
    """Debug endpoint to see user's phone assignments"""
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    
    if not user:
        return jsonify({"error": "User not found"}), 404
    
    # Find ALL phone usages for this user (active or not)
    all_usages = PhoneUsage.query.filter_by(user_id=user.id).all()
    
    usages = []
    for usage in all_usages:
        usages.append({
            'id': usage.id,
            'phone_id': usage.phone_id,
            'phone_code': usage.phone.phone_code if usage.phone else 'N/A',
            'checkout_at': usage.checkout_at.isoformat() if usage.checkout_at else None,
            'checkin_at': usage.checkin_at.isoformat() if usage.checkin_at else None,
            'is_active': usage.checkin_at is None,
            'notes': usage.notes
        })
    
    return jsonify({
        'user_id': user.id,
        'username': user.username,
        'role': user.role,
        'total_usages': len(all_usages),
        'active_usages': sum(1 for u in all_usages if u.checkin_at is None),
        'usages': usages
    })

@api_bp.route('/phone/my-checkout', methods=['GET'])
@jwt_required()
def api_my_checked_out_phone():
    """Get current user's checked-out phone (if any)"""
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    
    print(f"[my-checkout] User ID: {uid}, User: {user.username if user else 'NOT FOUND'}")
    
    if not user or user.role not in ['policier', 'administrateur']:
        print(f"[my-checkout] Unauthorized: role={user.role if user else 'N/A'}")
        return jsonify({"error": "Unauthorized"}), 403
    
    # Find active (checked out) phone usage for current user
    active_usage = PhoneUsage.query.filter_by(user_id=user.id, checkin_at=None).first()
    
    print(f"[my-checkout] Query result for user {user.id}: {active_usage}")
    
    if not active_usage:
        # Debug: Log if no phone found
        print(f"[my-checkout] No active phone usage found for user {user.id} ({user.username})")
        # Also list all usages to debug
        all_usages = PhoneUsage.query.filter_by(user_id=user.id).all()
        print(f"[my-checkout] Total usages for user: {len(all_usages)}")
        for usage in all_usages:
            print(f"  - Usage {usage.id}: phone_id={usage.phone_id}, checkout={usage.checkout_at}, checkin={usage.checkin_at}")
        return jsonify({'phone': None})
    
    phone = active_usage.phone
    if not phone:
        print(f"[my-checkout] PhoneUsage exists but phone is None for usage {active_usage.id}")
        return jsonify({'phone': None})
    
    print(f"[my-checkout] Found phone {phone.phone_code} for user {user.username}")
    
    phone_data = {
        'phone_code': phone.phone_code,
        'brand': phone.brand,
        'model': phone.model,
        'color': phone.color,
        'check_out_time': active_usage.checkout_at.isoformat() if active_usage.checkout_at else None,
        'qr_code_data': phone.qr_code_data,
        'phone_id': phone.id,
        'usage_id': active_usage.id
    }
    
    print(f"[my-checkout] Returning phone data: {phone_data}")
    
    return jsonify({
        'phone': phone_data,
        'success': True
    })

@api_bp.route('/photo-submissions/upload', methods=['POST'])
@jwt_required()
def upload_photo_submission():
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Forbidden"}), 403
    
    description = request.form.get('description', '').strip() or None
    license_plate = request.form.get('license_plate', '').strip().upper() or None
    vehicle_id = request.form.get('vehicle_id', type=int)

    # Accept direct Cloudinary URL (mobile direct-upload flow)
    photo_url_direct = request.form.get('photo_url')
    if photo_url_direct and photo_url_direct.startswith('https://'):
        filename = photo_url_direct
        filepath = photo_url_direct
    else:
        if 'photo' not in request.files:
            return jsonify({"error": "No photo provided"}), 400
        photo_file = request.files['photo']
        if photo_file.filename == '':
            return jsonify({"error": "No photo selected"}), 400
        if not photo_file.content_type.startswith('image/'):
            return jsonify({"error": "Only image files allowed"}), 400
        from app.cloudinary_utils import is_cloudinary_enabled, upload_file as cloud_upload
        ext = secure_filename(photo_file.filename).split('.')[-1]
        if is_cloudinary_enabled():
            url = cloud_upload(photo_file, 'photo_submissions')
            filename = url
            filepath = url
        else:
            upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'photo_submissions')
            os.makedirs(upload_dir, exist_ok=True)
            filename = f"{uuid.uuid4()}.{ext}"
            filepath = os.path.join(upload_dir, filename)
            photo_file.save(filepath)

    # Create database entry
    submission = PhotoSubmission(
        user_id=user.id,
        vehicle_id=vehicle_id,
        license_plate=license_plate,
        description=description,
        photo_filename=filename,
        photo_path=filepath,
        status='pending'
    )
    db.session.add(submission)
    db.session.commit()

    # Get vehicle details if available
    vehicle_info = {}
    if vehicle_id:
        vehicle = Vehicle.query.get(vehicle_id)
        if vehicle:
            vehicle_info = {
                'vehicle_type': vehicle.vehicle_type,
                'usage_type': vehicle.usage_type,
                'color': vehicle.color,
                'owner_name': vehicle.owner_name
            }
    elif license_plate:
        # Try to find vehicle by license plate
        vehicle = Vehicle.query.filter_by(license_plate=license_plate).first()
        if vehicle:
            vehicle_info = {
                'vehicle_type': vehicle.vehicle_type,
                'usage_type': vehicle.usage_type,
                'color': vehicle.color,
                'owner_name': vehicle.owner_name
            }

    log_user_history(
        user,
        'Photo soumise (mobile)',
        f"Photo soumise pour {license_plate or 'véhicule non précisé'}"
    )
    
    return jsonify({
        "message": "Photo submitted successfully",
        "submission_id": submission.id,
        "status": "pending",
        "license_plate": license_plate,
        "description": description,
        "vehicle": vehicle_info
    }), 201


@api_bp.route('/photo-submissions/count-pending', methods=['GET'])
def count_pending_photo_submissions():
    """Get count of pending photo submissions + pending vehicle transfers"""
    user = get_current_user()
    if not user:
        return jsonify({"error": "Unauthorized"}), 401

    photos_count = PhotoSubmission.query.filter_by(status='pending').count()
    transfers_count = VehicleTransfer.query.filter_by(status='pending').count()
    pending_count = photos_count + transfers_count
    return jsonify({
        'pending_count': pending_count,
        'photos_count': photos_count,
        'transfers_count': transfers_count,
    })


@api_bp.route('/sidebar/pending-counts', methods=['GET'])
@login_required
def api_sidebar_pending_counts():
    """Combined poll for the 5 sidebar approval badges (photo submissions,
    vehicle-edit requests, license-edit requests, dossier signatures,
    technical-inspection validations), replacing 5 separate 90s-interval
    requests from base.html with a single one.

    The 4 dgrtr-review badges (ver/ler/dossier_sig/vt) only ever render
    together for directeur_general/technique/regional accounts — no other
    role sees more than the photo badge — so DG/DT/DR sessions were making
    5x the sidebar traffic of every other role on every single page.
    Mirrors each original endpoint's own role-gating exactly, so counts and
    visibility stay identical.
    """
    from app.models import LicenseEditRequest, VehicleEditRequest, TechnicalInspection
    from app.routes import _is_dr_or_dg, _is_visite_technique_reviewer

    photo_count = (
        PhotoSubmission.query.filter_by(status='pending').count()
        + VehicleTransfer.query.filter_by(status='pending').count()
    )

    if _is_license_employe():
        ler_count = LicenseEditRequest.query.filter_by(requested_by=current_user.username, status='pending').count()
    elif _is_license_reviewer():
        ler_count = LicenseEditRequest.query.filter_by(status='pending').count()
    else:
        ler_count = 0

    role = getattr(current_user, 'role', None)
    if role == 'judiciaire':
        ver_count = VehicleEditRequest.query.filter_by(requested_by=current_user.username, status='pending').count()
    elif role == 'administrateur' or _is_dr_or_dg():
        ver_query = VehicleEditRequest.query.filter_by(status='pending')
        if role == 'dgrtr' and current_user.dgrtr_type == 'directeur_regional' and current_user.country:
            ver_query = ver_query.join(Vehicle).filter(Vehicle.owner_island == current_user.country)
        ver_count = ver_query.count()
    else:
        ver_count = 0

    if _is_visite_technique_reviewer():
        vt_query = TechnicalInspection.query.filter_by(status='pending')
        if current_user.country:
            vt_query = vt_query.join(Vehicle).filter(Vehicle.owner_island == current_user.country)
        vt_count = vt_query.count()
    else:
        vt_count = 0

    is_dg = getattr(current_user, 'is_admin', False) or (role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_general')
    dossier_sig_count = LicenseDossier.query.filter(
        LicenseDossier.step4_validated_at.isnot(None),
        LicenseDossier.step5_validated_at.is_(None),
        LicenseDossier.status == 'en_cours',
    ).count() if is_dg else 0

    from app.models import LicenceProRequest
    is_dt = getattr(current_user, 'is_admin', False) or (role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_technique')
    if is_dg:
        lp_count = LicenceProRequest.query.filter_by(status='pending').count()
    elif is_dt:
        lp_count = LicenceProRequest.query.filter_by(status='validated').count()
    else:
        lp_count = 0

    from app.models import LicenseAddRequest
    if is_dt:
        license_add_count = LicenseAddRequest.query.filter_by(status='pending').count()
    elif is_dg:
        license_add_count = LicenseAddRequest.query.filter_by(status='verified').count()
    else:
        license_add_count = 0

    if is_dt or is_dg:
        from app.models import ExamQuestion
        exam_count = ExamQuestion.query.filter(
            ExamQuestion.is_active.is_(False),
            db.or_(
                ExamQuestion.created_by_auto_ecole_id.isnot(None),
                ExamQuestion.updated_by_auto_ecole_id.isnot(None),
            ),
        ).count()
    else:
        exam_count = 0

    return jsonify({
        'photo': photo_count,
        'ver': ver_count,
        'ler': ler_count,
        'dossier_sig': dossier_sig_count,
        'vt': vt_count,
        'lp': lp_count,
        'license_add': license_add_count,
        'exam': exam_count,
    })


@api_bp.route('/photo-submissions/list', methods=['GET'])
def list_photo_submissions():
    # Support both JWT (mobile) and session auth (web admin)
    user = get_current_user()
    
    print(f"[DEBUG] /photo-submissions/list - User: {user}")
    print(f"[DEBUG] current_user: {current_user}, is_authenticated: {current_user.is_authenticated if current_user else 'N/A'}")
    
    if not user or user.role not in ['administrateur', 'policier', 'judiciaire']:
        print(f"[DEBUG] Access denied - user={user}, role={user.role if user else 'N/A'}")
        return jsonify({"error": "Forbidden", "user": str(user)}), 403
    
    status = request.args.get('status', 'all')
    country = request.args.get('country', '')
    
    # Join with Vehicle (for owner_island) and User (for submitter's country)
    query = PhotoSubmission.query.join(
        Vehicle, PhotoSubmission.vehicle_id == Vehicle.id, isouter=True
    ).join(
        User, PhotoSubmission.user_id == User.id
    )
    
    # Apply island filter: 
    # - Administrators can filter by country parameter, or see all if no country specified
    # - Policiers and Judiciaires see submissions for vehicles in their country OR submissions by officers in their country
    if user.role == 'administrateur' and country:
        # Admin with country filter: show submissions for vehicles in that country
        # OR submissions submitted by officers in that country (some submissions may not be linked to a vehicle)
        query = query.filter(
            (Vehicle.owner_island == country) | (User.country == country)
        )
    elif user.role in ['policier', 'judiciaire'] and user.country:
        # Non-admin: filter by their country
        query = query.filter(
            (Vehicle.owner_island == user.country) | 
            (User.country == user.country)
        )
    
    if status != 'all':
        query = query.filter(PhotoSubmission.status == status)
    
    submissions = query.order_by(PhotoSubmission.submitted_at.desc()).all()
    
    print(f"[DEBUG] Found {len(submissions)} photo submissions")
    return jsonify({
        "submissions": [s.to_dict() for s in submissions]
    })


@api_bp.route('/photo-submissions/<int:submission_id>/review', methods=['POST'])
def review_photo_submission(submission_id):
    # Support both JWT (mobile) and session auth (web admin)
    user = get_current_user()
    
    if not user or user.role not in ['administrateur', 'policier', 'judiciaire']:
        return jsonify({"error": "Forbidden"}), 403
    
    submission = PhotoSubmission.query.get(submission_id)
    if not submission:
        return jsonify({"error": "Submission not found"}), 404
    
    if submission.vehicle_id:
        vehicle = Vehicle.query.get(submission.vehicle_id)
        if vehicle and user.role == 'judiciaire':
            check_island_access(vehicle.owner_island)
    
    data = request.get_json() or {}
    status = data.get('status')  # only 'resolved' is allowed
    review_notes = data.get('review_notes', '')
    
    if status != 'resolved':
        return jsonify({"error": "Invalid status - only 'resolved' is allowed"}), 400
    
    submission.status = status
    submission.reviewed_by = user.id
    submission.reviewed_at = now_comoros()
    submission.review_notes = review_notes
    submitter = submission.submitter
    vehicle_plate = submission.license_plate or (submission.vehicle.license_plate if submission.vehicle else None)
    
    # Delete photo file if status is 'resolved' to save disk space
    if status == 'resolved' and submission.photo_path:
        try:
            from app.cloudinary_utils import delete_file as cloud_delete
            cloud_delete(submission.photo_path, local_folder='photo_submissions')
            print(f"Deleted photo file: {submission.photo_path}")
        except Exception as e:
            print(f"Error deleting photo file: {e}")
    
    db.session.commit()

    log_user_history(
        user,
        'Photo traitée',
        f"Photo #{submission.id} traitée pour {vehicle_plate or 'véhicule non précisé'} - statut: {status}"
        + (f" - Notes: {review_notes}" if review_notes else '')
    )

    if submitter and submitter.id != user.id:
        log_user_history(
            submitter,
            'Photo traitée',
            f"Votre photo #{submission.id} pour {vehicle_plate or 'véhicule non précisé'} a été traitée par {user.username}"
        )
    
    return jsonify({
        "message": "Submission reviewed",
        "submission": submission.to_dict()
    })


@api_bp.route('/photo-submissions/<int:submission_id>/delete', methods=['DELETE'])
def delete_photo_submission(submission_id):
    # Support both JWT (mobile) and session auth (web admin)
    user = get_current_user()
    
    if not user or user.role not in ['administrateur', 'policier', 'judiciaire']:
        return jsonify({"error": "Forbidden"}), 403
    
    submission = PhotoSubmission.query.get(submission_id)
    if not submission:
        return jsonify({"error": "Submission not found"}), 404

    submitter = submission.submitter
    vehicle_plate = submission.license_plate or (submission.vehicle.license_plate if submission.vehicle else None)
    
    if submission.vehicle_id:
        vehicle = Vehicle.query.get(submission.vehicle_id)
        if vehicle and user.role == 'judiciaire':
            error_response = check_island_access(vehicle.owner_island)
            if error_response:
                return error_response
    
    # Delete photo file if it exists
    if submission.photo_path:
        try:
            from app.cloudinary_utils import delete_file as cloud_delete
            cloud_delete(submission.photo_path, local_folder='photo_submissions')
        except Exception as e:
            print(f"Error deleting photo file: {e}")
    
    # Delete from database
    db.session.delete(submission)
    db.session.commit()

    log_user_history(
        user,
        'Photo supprimée',
        f"Photo #{submission_id} supprimée pour {vehicle_plate or 'véhicule non précisé'}"
    )

    if submitter and submitter.id != user.id:
        log_user_history(
            submitter,
            'Photo supprimée',
            f"Votre photo #{submission_id} pour {vehicle_plate or 'véhicule non précisé'} a été supprimée par {user.username}"
        )
    
    return jsonify({
        "message": "Submission deleted successfully"
    })


@api_bp.route('/photo-submissions/<int:submission_id>/photo', methods=['GET'])
def get_photo_submission(submission_id):
    # Support both JWT (mobile) and session auth (web admin)
    user = get_current_user()
    
    if not user or user.role not in ['administrateur', 'policier', 'judiciaire']:
        return jsonify({"error": "Forbidden"}), 403
    
    submission = PhotoSubmission.query.get(submission_id)
    if not submission or not submission.photo_path:
        return jsonify({"error": "Photo not found"}), 404

    if submission.vehicle_id:
        vehicle = Vehicle.query.get(submission.vehicle_id)
        if vehicle and user.role == 'judiciaire':
            error_response = check_island_access(vehicle.owner_island)
            if error_response:
                return error_response

    # Cloudinary URL — redirect directly to CDN
    if submission.photo_path.startswith('https://'):
        return redirect(submission.photo_path)

    if not os.path.exists(submission.photo_path):
        return jsonify({"error": "Photo not found"}), 404

    with open(submission.photo_path, 'rb') as photo:
        return send_file(photo, mimetype='image/jpeg', as_attachment=False)
    

# ============================================================================
# VEHICLE TRANSFER ENDPOINTS (ADMIN)
# ============================================================================

@api_bp.route('/vehicle-transfers', methods=['GET'])
def get_vehicle_transfers():
    """Get all vehicle transfer requests"""
    try:
        # Get current user
        user = get_current_user()
        print(f"[DEBUG] /vehicle-transfers - User: {user}")

        if not user or user.role not in ['administrateur', 'judiciaire']:
            print(f"[DEBUG] Access denied - user={user}, role={user.role if user else 'N/A'}")
            return jsonify({'error': 'Access denied'}), 403

        # Get query parameters for filtering
        status = request.args.get('status', '')
        license_plate = request.args.get('license_plate', '').upper()
        transfer_type = request.args.get('transfer_type', '')
        country = request.args.get('country', '')

        # Join with Vehicle to allow island filtering and plate search
        query = VehicleTransfer.query.join(
            Vehicle, VehicleTransfer.vehicle_id == Vehicle.id, isouter=True
        )

        # Apply island filter:
        # - Judiciaire: automatically restricted to their island
        # - Administrateur: filtered only when a country param is explicitly provided
        if user.role == 'judiciaire' and user.country:
            query = query.filter(Vehicle.owner_island == user.country)
        elif user.role == 'administrateur' and country:
            query = query.filter(Vehicle.owner_island == country)

        # Apply other filters
        if status:
            query = query.filter(VehicleTransfer.status == status)
        if transfer_type:
            query = query.filter(VehicleTransfer.transfer_type == transfer_type)
        if license_plate:
            query = query.filter(Vehicle.license_plate.ilike(f'%{license_plate}%'))

        # Sort by created date descending
        transfers = query.order_by(VehicleTransfer.created_at.desc()).all()

        # Pre-fetch vehicles by ID in one query — bypasses ORM relationship loading
        # issues (e.g. SQLite FK enforcement off, or joinedload conflict with explicit join).
        transfer_vehicle_ids = list({t.vehicle_id for t in transfers if t.vehicle_id})
        vehicles_by_id = {}
        if transfer_vehicle_ids:
            vehicles_by_id = {
                v.id: v for v in Vehicle.query.filter(Vehicle.id.in_(transfer_vehicle_ids)).all()
            }

        # Build result with proper current_owner_name
        result = []
        for t in transfers:
            transfer_dict = t.to_dict()
            vehicle = t.vehicle or vehicles_by_id.get(t.vehicle_id)
            if vehicle:
                transfer_dict['current_owner_name'] = vehicle.owner_name
                transfer_dict['vehicle'] = {
                    'id': vehicle.id,
                    'license_plate': vehicle.license_plate,
                    'current_owner': vehicle.owner_name,
                    'track_token': vehicle.track_token,
                }
            result.append(transfer_dict)
        
        print(f"✅ Fetched {len(result)} vehicle transfers")
        return jsonify(result), 200
    
    except Exception as e:
        print(f"❌ Error fetching transfers: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@api_bp.route('/vehicle-transfers', methods=['POST'])
def create_vehicle_transfer():
    """Create a new vehicle transfer request (citizen submission)"""
    try:
        # Get current user (mobile app)
        user = get_current_user()
        if not user:
            return jsonify({'error': 'Authentication required'}), 401
        
        # Get form data
        vehicle_id = request.form.get('vehicle_id', type=int)
        transfer_type = request.form.get('transfer_type', '').strip()
        new_owner_phone = request.form.get('new_owner_phone', '').strip()
        new_owner_name = request.form.get('new_owner_name', '').strip()
        transfer_reason = request.form.get('transfer_reason', '').strip() or None
        
        # Validate required fields
        if not vehicle_id or not transfer_type or not new_owner_phone or not new_owner_name:
            return jsonify({'error': 'Missing required fields'}), 400
        
        # Validate transfer type
        valid_types = ['sale', 'gift', 'inheritance', 'other']
        if transfer_type not in valid_types:
            return jsonify({'error': f'Invalid transfer type. Must be one of: {", ".join(valid_types)}'}), 400
        
        # Get vehicle
        vehicle = Vehicle.query.get(vehicle_id)
        if not vehicle:
            return jsonify({'error': 'Vehicle not found'}), 404
        
        # Verify user owns the vehicle
        if vehicle.owner_phone != user.phone:
            return jsonify({'error': 'You can only transfer vehicles you own'}), 403
        
        # Handle identity document upload
        identity_document_path = None
        # Accept direct Cloudinary URL (mobile direct-upload flow)
        doc_url_direct = request.form.get('identity_document_url')
        if doc_url_direct and doc_url_direct.startswith('https://'):
            identity_document_path = doc_url_direct
        elif 'identity_document' in request.files:
            doc_file = request.files['identity_document']
            if doc_file.filename != '':
                allowed_types = ['application/pdf', 'image/jpeg', 'image/png', 'image/jpg', 'image/gif', 'image/webp']
                if doc_file.content_type not in allowed_types:
                    return jsonify({'error': 'Only PDF and image files (JPEG, PNG, GIF, WebP) are allowed'}), 400
                ext = secure_filename(doc_file.filename).split('.')[-1]
                from app.cloudinary_utils import is_cloudinary_enabled, upload_file as cloud_upload
                if is_cloudinary_enabled():
                    identity_document_path = cloud_upload(doc_file, 'identity_documents')
                else:
                    upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'identity_documents')
                    os.makedirs(upload_dir, exist_ok=True)
                    filename = f"transfer_{uuid.uuid4()}.{ext}"
                    filepath = os.path.join(upload_dir, filename)
                    doc_file.save(filepath)
                    identity_document_path = filename
                print(f"[DEBUG] Identity document saved: {identity_document_path}")
        
        # Create vehicle transfer record
        transfer = VehicleTransfer(
            vehicle_id=vehicle_id,
            current_owner_phone=user.phone,
            new_owner_phone=new_owner_phone,
            new_owner_name=new_owner_name,
            transfer_type=transfer_type,
            reason=transfer_reason,
            identity_document_path=identity_document_path,
            status='pending'
        )
        
        db.session.add(transfer)
        db.session.commit()
        
        print(f"✅ Vehicle transfer created: {vehicle.license_plate} by {user.phone}")
        
        return jsonify({
            'message': 'Transfer request submitted successfully',
            'transfer': transfer.to_dict()
        }), 201
    
    except Exception as e:
        db.session.rollback()
        print(f"❌ Error creating transfer: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500




@api_bp.route('/vehicle-transfers/<int:transfer_id>', methods=['PUT'])
def update_vehicle_transfer(transfer_id):
    """Update a vehicle transfer request.
    - Admins (Flask session): can edit all fields including current owner info.
    - Citizens (JWT): can only edit their own pending transfers (new owner fields + reason).
    """
    try:
        user = get_current_user()
        is_admin = user and hasattr(user, 'role') and user.role in ['administrateur', 'judiciaire']
        is_citizen = False

        if not user:
            # Fall back to JWT for citizen mobile app
            try:
                from flask_jwt_extended import verify_jwt_in_request, get_jwt_identity as _get_identity
                verify_jwt_in_request()
                citizen_id = _get_identity()
                citizen = User.query.get(citizen_id)
                if citizen and citizen.role == 'citizen':
                    user = citizen
                    is_citizen = True
            except Exception:
                return jsonify({'error': 'Authentication required'}), 401
        elif not is_admin:
            is_citizen = True

        if not user:
            return jsonify({'error': 'Authentication required'}), 401

        transfer = VehicleTransfer.query.get(transfer_id)
        if not transfer:
            return jsonify({'error': 'Transfer not found'}), 404

        if not is_admin:
            # Citizens can only edit their own pending transfers
            vehicle = Vehicle.query.get(transfer.vehicle_id)
            if not vehicle or vehicle.owner_phone != getattr(user, 'phone', None):
                return jsonify({'error': 'You can only edit your own transfer requests'}), 403

        if transfer.status != 'pending':
            return jsonify({'error': 'Can only edit pending transfer requests'}), 400

        data = request.get_json()

        # Fields editable by everyone
        if 'new_owner_phone' in data:
            transfer.new_owner_phone = data['new_owner_phone']
        if 'new_owner_name' in data:
            transfer.new_owner_name = data['new_owner_name']
        if 'reason' in data:
            transfer.reason = data['reason']

        # Fields editable by admins only
        vehicle = transfer.vehicle or Vehicle.query.get(transfer.vehicle_id)
        if is_admin:
            if 'current_owner_phone' in data:
                transfer.current_owner_phone = data['current_owner_phone']
            if 'current_owner_name' in data and vehicle:
                vehicle.owner_name = data['current_owner_name']

        db.session.commit()
        result = transfer.to_dict()
        if vehicle:
            result['current_owner_name'] = vehicle.owner_name
            result['vehicle'] = {
                'id': vehicle.id,
                'license_plate': vehicle.license_plate,
                'current_owner': vehicle.owner_name
            }
        return jsonify(result), 200

    except Exception as e:
        db.session.rollback()
        return jsonify({'error': f'Error updating transfer: {str(e)}'}), 500


@api_bp.route('/vehicle-transfers/<int:transfer_id>/identity-document', methods=['GET'])
def get_transfer_identity_document(transfer_id):
    """Get identity document for a vehicle transfer (admin only)"""
    try:
        # Get current user
        user = get_current_user()
        if not user or user.role not in ['administrateur', 'judiciaire']:
            return jsonify({'error': 'Access denied'}), 403
        
        # Get transfer
        transfer = VehicleTransfer.query.get(transfer_id)
        if not transfer or not transfer.identity_document_path:
            return jsonify({'error': 'Document not found'}), 404
        
        doc_path_val = transfer.identity_document_path

        # Cloudinary URL — redirect directly to CDN
        if doc_path_val.startswith('https://'):
            return redirect(doc_path_val)

        # Local file — handle two upload conventions:
        # - Mobile: filename only → identity_documents/<filename>
        # - Web: includes dir prefix → vehicle_transfers/<filename>
        upload_base = current_app.config['UPLOAD_FOLDER']
        if os.sep in doc_path_val or '/' in doc_path_val:
            doc_path = os.path.join(upload_base, doc_path_val)
        else:
            doc_path = os.path.join(upload_base, 'identity_documents', doc_path_val)

        if not os.path.exists(doc_path):
            return jsonify({'error': 'Document file not found'}), 404

        ext = doc_path_val.rsplit('.', 1)[-1].lower()
        mime_type = 'application/pdf' if ext == 'pdf' else f'image/{ext}' if ext in ('jpg', 'jpeg', 'png', 'gif') else 'application/octet-stream'

        return send_file(
            doc_path,
            mimetype=mime_type,
            as_attachment=False,
            download_name=f"transfer_{transfer.id}_identity.{ext}"
        )
    
    except Exception as e:
        print(f"❌ Error retrieving identity document: {e}")
        return jsonify({'error': str(e)}), 500


@api_bp.route('/vehicle-transfers/approve', methods=['POST'])
def approve_vehicle_transfer():
    """Approve a vehicle transfer request (admin only)"""
    try:
        # Get current user
        user = get_current_user()
        if not user or user.role not in ['administrateur', 'judiciaire']:
            return jsonify({'error': 'Access denied'}), 403
        
        data = request.get_json() or {}
        transfer_id = data.get('transfer_id')
        notes = data.get('notes', '')
        
        if not transfer_id:
            return jsonify({'error': 'transfer_id required'}), 400
        
        # Get the transfer
        transfer = VehicleTransfer.query.get(transfer_id)
        if not transfer:
            return jsonify({'error': 'Transfer not found'}), 404
        
        if transfer.status != 'pending':
            return jsonify({'error': 'Only pending transfers can be approved'}), 400
        
        # Get the vehicle
        vehicle = Vehicle.query.get(transfer.vehicle_id)
        if not vehicle:
            return jsonify({'error': 'Vehicle not found'}), 404
        
        # Capture old owner details before overwriting
        old_owner_name = vehicle.owner_name or ''
        old_owner_phone = vehicle.owner_phone or ''

        # Update transfer status
        transfer.status = 'approved'
        transfer.processed_at = now_comoros()
        transfer.processed_by = user.id
        transfer.notes = notes

        # Update vehicle owner information
        vehicle.owner_name = transfer.new_owner_name
        vehicle.owner_phone = transfer.new_owner_phone
        vehicle.updated_at = now_comoros()

        # Save old owner push token before we hand the VehicleOwner record to the new owner
        current_owner = VehicleOwner.query.filter_by(vehicle_id=vehicle.id).first()
        old_push_token = current_owner.expo_push_token if current_owner else None

        # Force-logout current owner: bump session_version so their JWT is rejected
        if current_owner:
            current_owner.session_version = (current_owner.session_version or 0) + 1
            current_owner.current_device_id = None
            current_owner.expo_push_token = None  # new owner registers their own token

        # Force-logout new owner: they may have an account on another vehicle
        for acct in VehicleOwner.query.filter_by(phone=transfer.new_owner_phone).all():
            acct.session_version = (acct.session_version or 0) + 1
            acct.current_device_id = None

        # Create or update VehicleOwner record for this vehicle
        vehicle_owner = current_owner
        if not vehicle_owner:
            vehicle_owner = VehicleOwner(
                vehicle_id=vehicle.id,
                phone=transfer.new_owner_phone,
                owner_name=transfer.new_owner_name,
                session_version=1
            )
            db.session.add(vehicle_owner)
        else:
            vehicle_owner.owner_name = transfer.new_owner_name
            vehicle_owner.phone = transfer.new_owner_phone
            vehicle_owner.updated_at = now_comoros()

        # Record the transfer approval in the vehicle history so the track page shows it
        approver_name = getattr(user, 'username', None) or str(user.id)
        _type_labels = {'sale': 'Vente', 'gift': 'Donation', 'inheritance': 'Héritage', 'other': 'Autre'}
        _type_label = _type_labels.get(transfer.transfer_type, transfer.transfer_type)
        history_notes = (
            f"Ancien: {old_owner_name} ({old_owner_phone}) → "
            f"Nouveau: {transfer.new_owner_name} ({transfer.new_owner_phone}) | "
            f"Type: {_type_label}"
        )
        if notes:
            history_notes += f" | Notes: {notes}"
        db.session.add(VehicleHistory(
            vehicle_id=vehicle.id,
            action='Transfert de propriété approuvé',
            officer=approver_name,
            notes=history_notes,
        ))

        db.session.commit()

        # Notify old owner that the transfer was approved (token saved before reassignment)
        try:
            from app.push_notifications import send_transfer_approved_notification, send_async
            send_async(send_transfer_approved_notification, old_push_token, vehicle.license_plate)
        except Exception as notif_err:
            print(f"⚠️ Transfer approval notification failed: {notif_err}")

        print(f"✅ Transfer approved: {vehicle.license_plate} to {transfer.new_owner_name}")

        return jsonify({
            'message': 'Transfer approved and vehicle owner updated',
            'transfer': transfer.to_dict(),
            'vehicle': {
                'id': vehicle.id,
                'license_plate': vehicle.license_plate,
                'owner_name': vehicle.owner_name,
                'owner_phone': vehicle.owner_phone
            }
        }), 200
    
    except Exception as e:
        db.session.rollback()
        print(f"❌ Error approving transfer: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': str(e)}), 500


@api_bp.route('/vehicle-transfers/reject', methods=['POST'])
def reject_vehicle_transfer():
    """Reject a vehicle transfer request (admin only)"""
    try:
        # Get current user
        user = get_current_user()
        if not user or user.role not in ['administrateur', 'judiciaire']:
            return jsonify({'error': 'Access denied'}), 403
        
        data = request.get_json() or {}
        transfer_id = data.get('transfer_id')
        notes = data.get('notes', '')
        
        if not transfer_id:
            return jsonify({'error': 'transfer_id required'}), 400
        
        # Get the transfer
        transfer = VehicleTransfer.query.get(transfer_id)
        if not transfer:
            return jsonify({'error': 'Transfer not found'}), 404
        
        if transfer.status != 'pending':
            return jsonify({'error': 'Only pending transfers can be rejected'}), 400
        
        # Update transfer status
        transfer.status = 'rejected'
        transfer.processed_at = now_comoros()
        transfer.processed_by = user.id
        transfer.notes = notes

        # Record the rejection in the vehicle history
        rejecter_name = getattr(user, 'username', None) or str(user.id)
        _type_labels = {'sale': 'Vente', 'gift': 'Donation', 'inheritance': 'Héritage', 'other': 'Autre'}
        _type_label = _type_labels.get(transfer.transfer_type, transfer.transfer_type)
        rejection_notes = (
            f"Vers: {transfer.new_owner_name} ({transfer.new_owner_phone}) | "
            f"Type: {_type_label}"
        )
        if notes:
            rejection_notes += f" | Motif: {notes}"
        if transfer.vehicle:
            db.session.add(VehicleHistory(
                vehicle_id=transfer.vehicle_id,
                action='Transfert de propriété refusé',
                officer=rejecter_name,
                notes=rejection_notes,
            ))

        db.session.commit()

        # Notify the owner that their transfer request was rejected
        try:
            from app.push_notifications import send_transfer_rejected_notification, send_async, ref
            if transfer.vehicle:
                send_async(send_transfer_rejected_notification, ref(transfer.vehicle), notes)
        except Exception as notif_err:
            print(f"⚠️ Transfer rejection notification failed: {notif_err}")

        print(f"✅ Transfer rejected: {transfer.vehicle.license_plate if transfer.vehicle else 'Unknown'}")

        return jsonify({
            'message': 'Transfer rejected',
            'transfer': transfer.to_dict()
        }), 200
    
    except Exception as e:
        db.session.rollback()
        print(f"❌ Error rejecting transfer: {e}")
        return jsonify({'error': str(e)}), 500
@api_bp.route('/vehicle-transfers/<int:transfer_id>', methods=['DELETE'])
def delete_vehicle_transfer(transfer_id):
    user = get_current_user()
    if not user or user.role not in ['administrateur', 'judiciaire']:
        return jsonify({'error': 'Access denied'}), 403
    transfer = VehicleTransfer.query.get(transfer_id)
    if not transfer:
        return jsonify({'error': 'Transfer not found'}), 404
    db.session.delete(transfer)
    db.session.commit()
    return jsonify({'message': 'Transfer deleted'}), 200


@api_bp.route('/vehicle-transfers/check/<int:vehicle_id>', methods=['GET'])
@jwt_required()
def check_vehicle_transfer_status(vehicle_id):
    """Check if there's a pending vehicle transfer for this vehicle"""
    try:
        # Citizen tokens have identity=str(vehicle.id) and a vehicle_id claim
        claims = get_jwt()
        token_vehicle_id = claims.get('vehicle_id')
        if not token_vehicle_id or int(token_vehicle_id) != vehicle_id:
            return jsonify({'error': 'You can only check transfers for vehicles you own'}), 403

        # Get vehicle
        vehicle = Vehicle.query.get(vehicle_id)
        if not vehicle:
            return jsonify({'error': 'Vehicle not found'}), 404
        
        # Get the pending transfer for this vehicle (most recent one)
        transfer = VehicleTransfer.query.filter_by(
            vehicle_id=vehicle_id,
            status='pending'
        ).order_by(VehicleTransfer.created_at.desc()).first()
        
        if transfer:
            return jsonify({
                'has_pending_transfer': True,
                'transfer': transfer.to_dict()
            }), 200
        else:
            return jsonify({
                'has_pending_transfer': False,
                'transfer': None
            }), 200
            
    except Exception as e:
        print(f"Error checking transfer status: {str(e)}")
        return jsonify({'error': str(e)}), 500


# ── Photo Submission Reasons ──────────────────────────────────────────────────

def _sort_reasons(reasons):
    """'Autre' always last, rest by sort_order."""
    return sorted(reasons, key=lambda r: (r.label.strip().lower() == 'autre', r.sort_order))


@api_bp.route('/photo-submission-reasons', methods=['GET'])
def get_photo_submission_reasons():
    """Public endpoint used by mobile app to fetch active reasons."""
    reasons = PhotoSubmissionReason.query.filter_by(is_active=True)\
        .order_by(PhotoSubmissionReason.sort_order).all()
    return jsonify([r.to_dict() for r in _sort_reasons(reasons)])


@api_bp.route('/photo-submission-reasons/manage', methods=['GET'])
@login_required
def manage_photo_submission_reasons():
    """Admin list — includes inactive reasons."""
    reasons = PhotoSubmissionReason.query.order_by(PhotoSubmissionReason.sort_order).all()
    return jsonify([r.to_dict() for r in _sort_reasons(reasons)])


@api_bp.route('/photo-submission-reasons', methods=['POST'])
@login_required
def create_photo_submission_reason():
    data = request.get_json() or {}
    label = (data.get('label') or '').strip()
    if not label:
        return jsonify({'error': 'Le libellé est requis.'}), 400
    max_order = db.session.query(db.func.max(PhotoSubmissionReason.sort_order)).scalar() or 0
    reason = PhotoSubmissionReason(label=label, sort_order=max_order + 1)
    db.session.add(reason)
    db.session.commit()
    return jsonify(reason.to_dict()), 201


@api_bp.route('/photo-submission-reasons/<int:reason_id>', methods=['PUT'])
@login_required
def update_photo_submission_reason(reason_id):
    reason = PhotoSubmissionReason.query.get_or_404(reason_id)
    data = request.get_json() or {}
    if 'label' in data:
        label = data['label'].strip()
        if not label:
            return jsonify({'error': 'Le libellé est requis.'}), 400
        reason.label = label
    if 'is_active' in data:
        if reason.label.strip().lower() == 'autre':
            return jsonify({'error': '"Autre" ne peut pas être désactivé.'}), 400
        reason.is_active = bool(data['is_active'])
    db.session.commit()
    return jsonify(reason.to_dict())


@api_bp.route('/photo-submission-reasons/<int:reason_id>', methods=['DELETE'])
@login_required
def delete_photo_submission_reason(reason_id):
    reason = PhotoSubmissionReason.query.get_or_404(reason_id)
    if reason.label.strip().lower() == 'autre':
        return jsonify({'error': '"Autre" ne peut pas être supprimé.'}), 400
    db.session.delete(reason)
    db.session.commit()
    return jsonify({'ok': True})


# ── Driver Licenses ──────────────────────────────────────────────────────────

def _is_license_admin():
    """True for administrateur and all dgrtr accounts (full license management)."""
    return current_user.is_admin or getattr(current_user, 'role', '') == 'dgrtr'


@api_bp.route('/licenses/settings', methods=['GET'])
@login_required
def api_licenses_settings_get():
    return jsonify(LicenseSetting.get().to_dict())


@api_bp.route('/licenses/settings', methods=['PUT'])
@login_required
def api_licenses_settings_put():
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    data = request.get_json() or {}
    s = LicenseSetting.get()
    if 'initial_points' in data:
        try:
            s.initial_points = max(0, min(20, int(data['initial_points'])))
        except (ValueError, TypeError):
            pass
    if 'temp_validity_months' in data:
        try:
            s.temp_validity_months = max(1, min(120, int(data['temp_validity_months'])))
        except (ValueError, TypeError):
            pass
    if 'permanent_validity_years' in data:
        try:
            s.permanent_validity_years = max(1, min(50, int(data['permanent_validity_years'])))
        except (ValueError, TypeError):
            pass
    if 'directeur_general_name' in data:
        s.directeur_general_name = (data['directeur_general_name'] or '').strip() or None
    if 'category_validity' in data:
        s.category_validity = json.dumps(data['category_validity']) if data['category_validity'] else None
    for field in ('renewal_dossier_fee', 'renewal_license_price', 'new_dossier_fee', 'new_license_price'):
        if field in data:
            try:
                setattr(s, field, max(0, float(data[field])))
            except (ValueError, TypeError):
                pass
    # Propagate new initial_points to all existing licenses
    DriverLicense.query.update({'points': s.initial_points})
    # Recompute every license's expiry_date from its own issue_date using the
    # (possibly just-changed) default validity periods, so updating these
    # settings immediately reflects on all existing licenses.
    from dateutil.relativedelta import relativedelta
    for lic in DriverLicense.query.filter(DriverLicense.issue_date.isnot(None)).all():
        if lic.type_permis == 'temporaire':
            lic.expiry_date = lic.issue_date + relativedelta(months=s.temp_validity_months)
        else:
            lic.expiry_date = lic.issue_date + relativedelta(years=s.permanent_validity_years)
    db.session.commit()
    return jsonify(s.to_dict())


@api_bp.route('/licenses/settings/signature', methods=['POST'])
@login_required
def api_licenses_settings_signature():
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    file = request.files.get('signature')
    if not file or not file.filename:
        return jsonify({'error': 'Aucun fichier reçu'}), 400
    ext = os.path.splitext(secure_filename(file.filename))[1].lower()
    if ext not in {'.jpg', '.jpeg', '.png', '.webp'}:
        return jsonify({'error': 'Format non autorisé (jpg, png, webp)'}), 400
    s = LicenseSetting.get()
    from app.cloudinary_utils import is_cloudinary_enabled, upload_file as cloud_upload, delete_file as cloud_delete
    if s.directeur_signature_filename:
        cloud_delete(s.directeur_signature_filename, local_folder='signatures')
    if is_cloudinary_enabled():
        filename = cloud_upload(file, 'signatures')
    else:
        upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'signatures')
        os.makedirs(upload_dir, exist_ok=True)
        filename = f'{uuid.uuid4().hex}{ext}'
        file.save(os.path.join(upload_dir, filename))
    s.directeur_signature_filename = filename
    db.session.commit()
    return jsonify(s.to_dict())


@api_bp.route('/licenses/settings/signature', methods=['DELETE'])
@login_required
def api_licenses_settings_signature_delete():
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.cloudinary_utils import delete_file as cloud_delete
    s = LicenseSetting.get()
    if s.directeur_signature_filename:
        cloud_delete(s.directeur_signature_filename, local_folder='signatures')
        s.directeur_signature_filename = None
        db.session.commit()
    return jsonify(s.to_dict())


@api_bp.route('/licenses/point-articles', methods=['GET'])
@login_required
def api_point_articles_list():
    from app.models import PointReductionArticle
    articles = PointReductionArticle.query.order_by(PointReductionArticle.code).all()
    return jsonify([a.to_dict() for a in articles])


@api_bp.route('/licenses/point-articles', methods=['POST'])
@login_required
def api_point_articles_create():
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import PointReductionArticle
    data = request.get_json() or {}
    code = (data.get('code') or '').strip()
    if not code:
        return jsonify({'error': 'Code requis'}), 400
    description = (data.get('description') or '').strip() or None
    a = PointReductionArticle(code=code, description=description)
    db.session.add(a)
    db.session.commit()
    return jsonify(a.to_dict()), 201


@api_bp.route('/licenses/point-articles/<int:article_id>', methods=['PUT'])
@login_required
def api_point_articles_update(article_id):
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import PointReductionArticle
    a = PointReductionArticle.query.get_or_404(article_id)
    data = request.get_json() or {}
    if 'code' in data:
        a.code = (data['code'] or '').strip()
    if 'description' in data:
        a.description = (data['description'] or '').strip() or None
    db.session.commit()
    return jsonify(a.to_dict())


@api_bp.route('/licenses/point-articles/<int:article_id>', methods=['DELETE'])
@login_required
def api_point_articles_delete(article_id):
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import PointReductionArticle
    a = PointReductionArticle.query.get_or_404(article_id)
    db.session.delete(a)
    db.session.commit()
    return jsonify({'ok': True})


@api_bp.route('/licenses/point-reasons', methods=['GET'])
@login_required
def api_point_reasons_list():
    reasons = PointReductionReason.query.order_by(PointReductionReason.created_at).all()
    return jsonify([r.to_dict() for r in reasons])


@api_bp.route('/licenses/point-reasons', methods=['POST'])
@login_required
def api_point_reasons_create():
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    data  = request.get_json() or {}
    label = (data.get('label') or '').strip()
    if not label:
        return jsonify({'error': 'Libellé obligatoire'}), 400
    try:
        pts = max(1, int(data.get('points_to_deduct', 1)))
    except (ValueError, TypeError):
        pts = 1
    article_id = data.get('article_id') or None
    category_id = data.get('category_id') or None
    icon = (data.get('icon') or '').strip() or None
    r = PointReductionReason(label=label, points_to_deduct=pts, icon=icon,
                             article_id=int(article_id) if article_id else None,
                             category_id=int(category_id) if category_id else None)
    db.session.add(r)
    db.session.commit()
    return jsonify(r.to_dict()), 201


@api_bp.route('/licenses/point-reasons/<int:reason_id>', methods=['PUT'])
@login_required
def api_point_reasons_update(reason_id):
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    r = PointReductionReason.query.get_or_404(reason_id)
    data = request.get_json() or {}
    if 'label' in data:
        r.label = data['label'].strip()
    if 'points_to_deduct' in data:
        r.points_to_deduct = int(data['points_to_deduct'])
    if 'article_id' in data:
        r.article_id = int(data['article_id']) if data['article_id'] else None
    if 'category_id' in data:
        r.category_id = int(data['category_id']) if data['category_id'] else None
    if 'icon' in data:
        r.icon = (data.get('icon') or '').strip() or None
    db.session.commit()
    return jsonify(r.to_dict())


@api_bp.route('/licenses/point-reasons/<int:reason_id>', methods=['DELETE'])
@login_required
def api_point_reasons_delete(reason_id):
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    r = PointReductionReason.query.get_or_404(reason_id)
    db.session.delete(r)
    db.session.commit()
    return jsonify({'ok': True})


@api_bp.route('/licenses/point-categories', methods=['GET'])
@login_required
def api_point_categories_list():
    from app.models import PointReductionCategory
    categories = PointReductionCategory.query.order_by(PointReductionCategory.min_price).all()
    return jsonify([c.to_dict() for c in categories])


def _validate_point_category_payload(data):
    name = (data.get('name') or '').strip()
    min_price = data.get('min_price')
    max_price = data.get('max_price')
    weekly_increment = data.get('weekly_increment')
    if not name:
        return None, ('Le nom de la classe est requis', 400)
    try:
        min_price = float(min_price)
        max_price = float(max_price)
        weekly_increment = float(weekly_increment)
    except (ValueError, TypeError):
        return None, ('Prix min/max/augmentation invalides', 400)
    if min_price <= 0 or max_price <= 0 or weekly_increment <= 0:
        return None, ('Les prix et l\'augmentation doivent être positifs', 400)
    if max_price < min_price:
        return None, ('Le prix max doit être supérieur ou égal au prix min', 400)
    return (name, min_price, max_price, weekly_increment), None


@api_bp.route('/licenses/point-categories', methods=['POST'])
@login_required
def api_point_categories_create():
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import PointReductionCategory
    data = request.get_json() or {}
    parsed, error = _validate_point_category_payload(data)
    if error:
        return jsonify({'error': error[0]}), error[1]
    name, min_price, max_price, weekly_increment = parsed
    category = PointReductionCategory(name=name, min_price=min_price, max_price=max_price, weekly_increment=weekly_increment)
    db.session.add(category)
    db.session.commit()
    return jsonify(category.to_dict()), 201


@api_bp.route('/licenses/point-categories/<int:category_id>', methods=['PUT'])
@login_required
def api_point_categories_update(category_id):
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import PointReductionCategory
    category = PointReductionCategory.query.get_or_404(category_id)
    data = request.get_json() or {}
    parsed, error = _validate_point_category_payload(data)
    if error:
        return jsonify({'error': error[0]}), error[1]
    name, min_price, max_price, weekly_increment = parsed
    category.name = name
    category.min_price = min_price
    category.max_price = max_price
    category.weekly_increment = weekly_increment
    db.session.commit()

    try:
        from app.tasks import apply_license_fine_weekly_escalation
        apply_license_fine_weekly_escalation()
    except Exception as e:
        print(f"⚠️ apply_license_fine_weekly_escalation after category update: {e}")

    return jsonify(category.to_dict()), 200


@api_bp.route('/licenses/point-categories/<int:category_id>', methods=['DELETE'])
@login_required
def api_point_categories_delete(category_id):
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import PointReductionCategory
    category = PointReductionCategory.query.get_or_404(category_id)
    if PointReductionReason.query.filter_by(category_id=category_id).first():
        return jsonify({'error': 'Cette classe est utilisée par au moins un motif de réduction'}), 409
    db.session.delete(category)
    db.session.commit()
    return jsonify({'message': 'Classe supprimée'}), 200


@api_bp.route('/licenses/point-categories/apply-now', methods=['POST'])
@login_required
def api_point_categories_apply_now():
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    try:
        from app.tasks import apply_license_fine_weekly_escalation
        apply_license_fine_weekly_escalation()
        return jsonify({'message': 'Majorations appliquées'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _apply_license_fine_payment(fine, paid_by):
    fine.paid = True
    fine.paid_at = now_comoros()
    fine.paid_by = paid_by
    fine.receipt_number = f"LRC-{fine.id}-{int(fine.paid_at.timestamp())}"


@api_bp.route('/licenses/fines', methods=['GET'])
@login_required
def api_license_fines_list():
    allowed_roles = ('administrateur', 'judiciaire', 'policier', 'mobile_money_agent', 'dgrtr')
    role = getattr(current_user, 'role', None)
    if role not in allowed_roles and not getattr(current_user, 'is_admin', False):
        return jsonify({'error': 'Accès refusé'}), 403
    if role == 'mobile_money_agent' and not current_user.has_mm_section('amendes'):
        return jsonify({'error': 'Accès refusé'}), 403

    q = request.args.get('q', type=str)
    paid = request.args.get('paid', type=str)
    country = request.args.get('country', type=str)

    query = LicenseFine.query.join(DriverLicense, LicenseFine.license_id == DriverLicense.id)
    query = apply_island_filter(query, DriverLicense.holder_island, force_country=country)
    query = mm_agent_island_filter(query, DriverLicense.holder_island)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (DriverLicense.license_number.ilike(like)) |
            (DriverLicense.holder_name.ilike(like)) |
            (DriverLicense.holder_firstname.ilike(like))
        )
    if paid is not None:
        if paid.lower() in ('1', 'true', 'yes'):
            query = query.filter(LicenseFine.paid.is_(True))
        elif paid.lower() in ('0', 'false', 'no'):
            query = query.filter(LicenseFine.paid.is_(False))

    fines = query.order_by(LicenseFine.issued_at.desc()).all()
    return jsonify([f.to_dict() for f in fines])


@api_bp.route('/licenses/<int:license_id>/fines/pay-all', methods=['POST'])
@login_required
def api_license_fines_pay_all(license_id):
    allowed_roles = ('administrateur', 'judiciaire', 'policier', 'mobile_money_agent', 'dgrtr')
    role = getattr(current_user, 'role', None)
    if role not in allowed_roles and not getattr(current_user, 'is_admin', False):
        return jsonify({'error': 'Accès refusé'}), 403
    if role == 'mobile_money_agent' and not current_user.has_mm_section('amendes'):
        return jsonify({'error': 'Accès refusé'}), 403

    lic = DriverLicense.query.get_or_404(license_id)
    unpaid_fines = LicenseFine.query.filter_by(license_id=lic.id, paid=False).order_by(LicenseFine.issued_at.asc()).all()
    if not unpaid_fines:
        return jsonify({'error': 'Aucune amende impayée pour ce permis'}), 400

    data = request.get_json(silent=True) or request.form or {}
    paid_by = data.get('paid_by') or (current_user.username if current_user and current_user.is_authenticated else None)

    total_amount = 0.0
    for fine in unpaid_fines:
        total_amount += float(fine.amount or 0)
        _apply_license_fine_payment(fine, paid_by)
    db.session.commit()

    return jsonify({
        'paid_count': len(unpaid_fines),
        'total_amount': total_amount,
        'fines': [f.to_dict() for f in unpaid_fines],
    }), 200


@api_bp.route('/licenses/fines/stats', methods=['GET'])
@login_required
def get_license_fines_stats():
    """Statistiques des amendes de permis (mirrors /api/vehicles/fines/stats)."""
    from sqlalchemy import func
    from datetime import timedelta

    country = request.args.get('country', type=str)

    try:
        base_query = db.session.query(LicenseFine).join(DriverLicense, LicenseFine.license_id == DriverLicense.id)
        base_query = apply_island_filter(base_query, DriverLicense.holder_island, force_country=country)

        total_fines = base_query.with_entities(func.count(LicenseFine.id)).scalar() or 0
        paid_fines = base_query.filter(LicenseFine.paid == True).with_entities(func.count(LicenseFine.id)).scalar() or 0
        unpaid_fines = total_fines - paid_fines

        total_amount_result = base_query.with_entities(func.coalesce(func.sum(LicenseFine.amount), 0)).scalar()
        total_amount = float(total_amount_result) if total_amount_result else 0

        paid_amount_result = base_query.filter(LicenseFine.paid == True).with_entities(func.coalesce(func.sum(LicenseFine.amount), 0)).scalar()
        paid_amount = float(paid_amount_result) if paid_amount_result else 0

        unpaid_amount = total_amount - paid_amount

        officer_stats = base_query.with_entities(
            LicenseFine.officer,
            func.count(LicenseFine.id).label('count'),
            func.coalesce(func.sum(LicenseFine.amount), 0).label('total_amount')
        ).filter(LicenseFine.officer.isnot(None)).group_by(LicenseFine.officer).order_by(func.count(LicenseFine.id).desc()).all()

        now = now_comoros()
        monthly_stats = []
        for i in range(11, -1, -1):
            month_start = (now - timedelta(days=30 * i)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            month_end = (month_start + timedelta(days=32)).replace(day=1) - timedelta(seconds=1)

            month_query = base_query.filter(
                LicenseFine.issued_at >= month_start,
                LicenseFine.issued_at <= month_end
            )
            month_fines = month_query.with_entities(func.count(LicenseFine.id)).scalar() or 0
            month_paid = month_query.filter(LicenseFine.paid == True).with_entities(func.count(LicenseFine.id)).scalar() or 0

            monthly_stats.append({
                'month': month_start.strftime('%Y-%m'),
                'total': month_fines,
                'paid': month_paid,
                'unpaid': month_fines - month_paid
            })

        reason_stats = base_query.with_entities(
            LicenseFine.reason_label,
            func.count(LicenseFine.id).label('count'),
            func.coalesce(func.sum(LicenseFine.amount), 0).label('total_amount')
        ).group_by(LicenseFine.reason_label).order_by(func.count(LicenseFine.id).desc()).limit(10).all()

        thirty_days_ago = now - timedelta(days=30)
        recent_payments = base_query.filter(
            LicenseFine.paid_at >= thirty_days_ago
        ).with_entities(func.count(LicenseFine.id)).scalar() or 0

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
        print(f"Erreur dans get_license_fines_stats: {str(e)}")
        return jsonify({'error': f'Erreur serveur: {str(e)}'}), 500


@api_bp.route('/licenses/status-rules', methods=['GET'])
@login_required
def api_status_rules_list():
    return jsonify([r.to_dict() for r in LicenseStatusRule.query.order_by(LicenseStatusRule.threshold).all()])


@api_bp.route('/licenses/status-rules', methods=['POST'])
@login_required
def api_status_rules_create():
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    data = request.get_json() or {}
    rule = LicenseStatusRule(
        status    = data.get('status', 'revoque'),
        operator  = data.get('operator', 'lt'),
        threshold = int(data.get('threshold', 0)),
    )
    db.session.add(rule)
    db.session.commit()
    return jsonify(rule.to_dict()), 201


@api_bp.route('/licenses/status-rules/apply', methods=['POST'])
@login_required
def api_status_rules_apply():
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    rules = LicenseStatusRule.query.order_by(LicenseStatusRule.threshold.asc()).all()
    updated = 0
    for lic in DriverLicense.query.all():
        pts = lic.points if lic.points is not None else 0
        for rule in rules:
            matched = (rule.operator == 'lt'  and pts <  rule.threshold) or \
                      (rule.operator == 'lte' and pts <= rule.threshold) or \
                      (rule.operator == 'eq'  and pts == rule.threshold)
            if matched:
                if lic.status != rule.status:
                    lic.status = rule.status
                    updated += 1
                break
    db.session.commit()
    return jsonify({'updated': updated})


@api_bp.route('/licenses/status-rules/<int:rule_id>', methods=['DELETE'])
@login_required
def api_status_rules_delete(rule_id):
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    r = LicenseStatusRule.query.get_or_404(rule_id)
    db.session.delete(r)
    db.session.commit()
    return jsonify({'ok': True})


@api_bp.route('/licenses/<int:license_id>/reduce-points', methods=['POST'])
@login_required
def api_licenses_reduce_points(license_id):
    lic = DriverLicense.query.get_or_404(license_id)
    err = check_island_access(lic.holder_island)
    if err:
        return err
    data      = request.get_json() or {}
    reason_id = data.get('reason_id')
    reason    = PointReductionReason.query.get_or_404(reason_id)
    before     = lic.points or 0
    after      = max(0, before - reason.points_to_deduct)
    lic.points = after

    # Apply status rules
    rules = LicenseStatusRule.query.order_by(LicenseStatusRule.threshold.asc()).all()
    for rule in rules:
        matched = (rule.operator == 'lt'  and after <  rule.threshold) or \
                  (rule.operator == 'lte' and after <= rule.threshold) or \
                  (rule.operator == 'eq'  and after == rule.threshold)
        if matched:
            lic.status = rule.status
            break

    history = PointReductionHistory(
        license_id      = lic.id,
        reason_label    = reason.label,
        points_deducted = reason.points_to_deduct,
        points_before   = before,
        points_after    = after,
        created_by      = current_user.username,
    )
    db.session.add(history)
    db.session.flush()  # assigns history.id, needed below

    license_fine = None
    if reason.category:
        amount = float(reason.category.min_price)
        license_fine = LicenseFine(
            license_id=lic.id,
            amount=amount,
            base_amount=amount,
            reason_id=reason.id,
            reason_label=reason.label,
            history_id=history.id,
            officer=current_user.username,
        )
        db.session.add(license_fine)

    db.session.commit()

    log_user_history(current_user, 'Points retirés', f'Permis {lic.license_number} - {lic.holder_name}: -{reason.points_to_deduct} pts ({reason.label})')

    send_async(send_point_reduction_notification, ref(lic), reason.points_to_deduct, after, reason.label)
    result = lic.to_dict()
    if license_fine:
        result['license_fine'] = license_fine.to_dict()
    return jsonify(result)


@api_bp.route('/licenses/<int:license_id>/reset-points', methods=['POST'])
@login_required
def api_licenses_reset_points(license_id):
    is_admin = hasattr(current_user, 'role') and current_user.role == 'administrateur'
    is_dgrtr_manager = (
        hasattr(current_user, 'role') and current_user.role == 'dgrtr'
        and getattr(current_user, 'dgrtr_type', None) in ('directeur_technique', 'directeur_general')
    )
    if not (is_admin or is_dgrtr_manager):
        return jsonify({'error': 'Forbidden'}), 403
    lic = DriverLicense.query.get_or_404(license_id)
    err = check_island_access(lic.holder_island)
    if err:
        return err
    s = LicenseSetting.get()
    before       = lic.points or 0
    lic.points   = s.initial_points
    lic.status   = 'actif'
    history = PointReductionHistory(
        license_id      = lic.id,
        reason_label    = 'Réinitialisation des points',
        points_deducted = 0,
        points_before   = before,
        points_after    = s.initial_points,
        created_by      = current_user.username,
    )
    db.session.add(history)
    db.session.commit()
    send_async(send_point_reset_notification, ref(lic), s.initial_points)
    return jsonify(lic.to_dict())


@api_bp.route('/licenses/<int:license_id>/point-history', methods=['GET'])
@login_required
def api_licenses_point_history(license_id):
    lic = DriverLicense.query.get_or_404(license_id)
    err = check_island_access(lic.holder_island)
    if err:
        return err
    last_reset = PointReductionHistory.query.filter_by(
        license_id=license_id,
        reason_label='Réinitialisation des points'
    ).order_by(PointReductionHistory.created_at.desc()).first()

    q = PointReductionHistory.query.filter_by(license_id=license_id)
    if last_reset:
        q = q.filter(PointReductionHistory.created_at >= last_reset.created_at)
    rows = q.order_by(PointReductionHistory.created_at.desc()).all()
    return jsonify([r.to_dict() for r in rows])


def _apply_status_rules(lic, points):
    """Set lic.status from LicenseStatusRule thresholds, defaulting to 'actif' if none match."""
    rules = LicenseStatusRule.query.order_by(LicenseStatusRule.threshold.asc()).all()
    matched_rule = None
    for rule in rules:
        matched = (rule.operator == 'lt'  and points <  rule.threshold) or \
                  (rule.operator == 'lte' and points <= rule.threshold) or \
                  (rule.operator == 'eq'  and points == rule.threshold)
        if matched:
            matched_rule = rule
            break
    lic.status = matched_rule.status if matched_rule else 'actif'


@api_bp.route('/licenses/point-history/<int:history_id>/reclamation', methods=['POST'])
@login_required
def api_licenses_point_history_reclamation(history_id):
    if not hasattr(current_user, 'role') or current_user.role != 'administrateur':
        return jsonify({'error': 'Forbidden'}), 403

    history = PointReductionHistory.query.get_or_404(history_id)
    lic = DriverLicense.query.get_or_404(history.license_id)
    err = check_island_access(lic.holder_island)
    if err:
        return err

    if history.points_after > history.points_before:
        return jsonify({'error': "Cette ligne n'est pas un retrait de points."}), 400
    if not history.to_dict()['reclaimable']:
        return jsonify({'error': 'Le délai de réclamation (7 jours) est dépassé.'}), 400

    data   = request.get_json() or {}
    action = data.get('action')
    s      = LicenseSetting.get()
    restored = min(s.initial_points, (lic.points or 0) + history.points_deducted)

    if action == 'cancel':
        lic.points = restored
        _apply_status_rules(lic, restored)
        linked_fine = LicenseFine.query.filter_by(history_id=history.id, paid=False).first()
        if linked_fine:
            db.session.delete(linked_fine)
        db.session.delete(history)
        db.session.commit()
        return jsonify(lic.to_dict())

    elif action == 'change_reason':
        reason_id = data.get('reason_id')
        new_reason = PointReductionReason.query.get_or_404(reason_id)
        new_after = max(0, restored - new_reason.points_to_deduct)
        history.points_before   = restored
        history.points_after    = new_after
        history.points_deducted = new_reason.points_to_deduct
        history.reason_label    = new_reason.label
        lic.points = new_after
        _apply_status_rules(lic, new_after)

        linked_fine = LicenseFine.query.filter_by(history_id=history.id, paid=False).first()
        if linked_fine:
            if new_reason.category:
                new_amount = float(new_reason.category.min_price)
                linked_fine.reason_id = new_reason.id
                linked_fine.reason_label = new_reason.label
                linked_fine.amount = new_amount
                linked_fine.base_amount = new_amount
            else:
                # New reason has no priced category — the fine no longer applies.
                db.session.delete(linked_fine)

        db.session.commit()
        return jsonify(lic.to_dict())

    return jsonify({'error': 'Action invalide.'}), 400


@api_bp.route('/licenses/stats', methods=['GET'])
@login_required
def api_licenses_stats():
    country = request.args.get('country', '').strip()
    base_q  = apply_island_filter(DriverLicense.query, DriverLicense.holder_island, force_country=country)

    total      = base_q.count()
    actif      = base_q.filter_by(status='actif').count()
    suspendu   = base_q.filter_by(status='suspendu').count()
    revoque    = base_q.filter_by(status='revoque').count()
    temporaire = base_q.filter_by(type_permis='temporaire').count()
    permanent  = base_q.filter_by(type_permis='permanent').count()

    return jsonify({
        'total':      total,
        'actif':      actif,
        'suspendu':   suspendu,
        'revoque':    revoque,
        'temporaire': temporaire,
        'permanent':  permanent,
    })


@api_bp.route('/licenses/last-update', methods=['GET'])
@login_required
def api_licenses_last_update():
    from sqlalchemy import func
    country = request.args.get('country', '').strip()
    q = apply_island_filter(DriverLicense.query, DriverLicense.holder_island, force_country=country)
    result = db.session.query(
        func.max(DriverLicense.updated_at).label('last_update'),
        func.count(DriverLicense.id).label('total'),
    ).select_from(q.subquery()).one()
    ts = result.last_update.strftime('%Y-%m-%d %H:%M:%S') if result.last_update else ''
    return jsonify({'key': f'{ts}|{result.total}'})


@api_bp.route('/licenses', methods=['GET'])
@login_required
def api_licenses_list():
    search    = request.args.get('q', '').strip()
    status_f  = request.args.get('status', '').strip()
    type_f    = request.args.get('type', '').strip()
    country   = request.args.get('country', '').strip()
    print_f   = request.args.get('print_status', '').strip()
    page      = request.args.get('page', 1, type=int)
    per_page  = 50

    query = apply_island_filter(DriverLicense.query, DriverLicense.holder_island, force_country=country)
    if search:
        # Match each word separately (AND across words, OR across fields) so a
        # full "Prénom Nom" (or "Nom Prénom") search works — holder_name and
        # holder_firstname are two separate columns, so searching the whole
        # phrase against either one alone would never match.
        for word in search.split():
            term = f'%{word}%'
            query = query.filter(
                db.or_(
                    DriverLicense.license_number.ilike(term),
                    DriverLicense.holder_name.ilike(term),
                    DriverLicense.holder_firstname.ilike(term),
                    DriverLicense.holder_phone.ilike(term),
                    DriverLicense.nin.ilike(term),
                )
            )
    if status_f:
        query = query.filter(DriverLicense.status == status_f)
    if type_f:
        query = query.filter(DriverLicense.type_permis == type_f)
    if print_f in ('pending', 'validated'):
        from sqlalchemy import exists as sa_exists
        query = query.filter(
            sa_exists().where(
                db.and_(
                    LicensePrintRequest.license_id == DriverLicense.id,
                    LicensePrintRequest.status == print_f,
                )
            )
        )
    elif print_f == 'printed':
        from sqlalchemy import exists as sa_exists
        # Validé ou imprimé, et aucune demande en attente actuellement
        query = query.filter(
            sa_exists().where(
                db.and_(
                    LicensePrintRequest.license_id == DriverLicense.id,
                    LicensePrintRequest.status.in_(['printed', 'validated']),
                )
            )
        ).filter(
            ~sa_exists().where(
                db.and_(
                    LicensePrintRequest.license_id == DriverLicense.id,
                    LicensePrintRequest.status == 'pending',
                )
            )
        )
    elif print_f == 'never_printed':
        from sqlalchemy import exists as sa_exists
        # Jamais validé ni imprimé
        query = query.filter(
            ~sa_exists().where(
                db.and_(
                    LicensePrintRequest.license_id == DriverLicense.id,
                    LicensePrintRequest.status.in_(['printed', 'validated']),
                )
            )
        )

    total   = query.count()
    # Tri par numéro de permis (du plus grand au plus petit), en ignorant les espaces
    # pour comparer numériquement malgré les formats hétérogènes ("06 592" / "73773").
    # SQLite est permissif : CAST('150824BIS' AS INTEGER) renvoie 150824 sans erreur.
    # Postgres est strict et lève une exception sur ce même cast — il faut donc d'abord
    # ne garder que le préfixe numérique (et NULLIF le vide en NULL) avant de caster.
    cleaned_number = db.func.replace(DriverLicense.license_number, ' ', '')
    if db.engine.dialect.name == 'postgresql':
        digits_only = db.func.regexp_replace(cleaned_number, '[^0-9].*$', '')
        license_number_as_int = db.func.cast(db.func.nullif(digits_only, ''), db.BigInteger)
        order_clause = license_number_as_int.desc().nullslast()
    else:
        license_number_as_int = db.func.cast(cleaned_number, db.Integer)
        order_clause = license_number_as_int.desc()
    items   = query.order_by(order_clause).offset((page - 1) * per_page).limit(per_page).all()
    ids     = [l.id for l in items]

    # Statut d'impression par permis (batch, évite N+1)
    print_rows = LicensePrintRequest.query.filter(
        LicensePrintRequest.license_id.in_(ids)
    ).order_by(LicensePrintRequest.requested_at.desc()).all()
    print_status_map = {}
    for pr in print_rows:
        if pr.license_id not in print_status_map:
            print_status_map[pr.license_id] = pr.status  # premier = plus récent

    # Demande de modification en attente par permis (batch, évite N+1)
    from app.models import LicenseEditRequest
    pending_edit_ids = {
        r.license_id for r in LicenseEditRequest.query.filter(
            LicenseEditRequest.license_id.in_(ids),
            LicenseEditRequest.status == 'pending'
        ).all()
    }

    def item_dict(l):
        d = l.to_dict()
        d['print_status'] = print_status_map.get(l.id)  # 'pending'|'printed'|'cancelled'|None
        d['has_pending_edit_request'] = l.id in pending_edit_ids
        return d

    return jsonify({
        'items': [item_dict(l) for l in items],
        'total': total,
        'page': page,
        'per_page': per_page,
        'pages': max(1, (total + per_page - 1) // per_page),
    })


@api_bp.route('/licenses', methods=['POST'])
@login_required
def api_licenses_create():
    if not (current_user.is_admin or getattr(current_user, 'role', '') in ('administrateur', 'judiciaire', 'dgrtr')):
        return jsonify({'error': 'Accès refusé'}), 403
    if getattr(current_user, 'role', '') == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) in ('directeur_regional', 'directeur_general'):
        return jsonify({'error': 'Accès refusé'}), 403
    data = request.get_json() or {}
    num = (data.get('license_number') or '').strip().upper()
    name = (data.get('holder_name') or '').strip()
    if not num or not name:
        return jsonify({'error': 'Numéro de permis et nom obligatoires'}), 400
    if DriverLicense.query.filter_by(license_number=num).first():
        return jsonify({'error': 'Ce numéro de permis existe déjà'}), 400

    # Judiciaire can only create licenses for their assigned island
    if getattr(current_user, 'role', '') == 'judiciaire' and getattr(current_user, 'country', None):
        data['holder_island'] = current_user.country

    # DGRTR employés basés à Anjouan ou Mohéli : l'ajout d'un permis existant doit
    # être validé par le Directeur Général avant de devenir un permis réel — on ne
    # crée donc pas encore le DriverLicense, seulement une demande en attente.
    if (getattr(current_user, 'role', '') == 'dgrtr'
            and getattr(current_user, 'dgrtr_type', None) == 'employe'
            and getattr(current_user, 'country', None) in ('Anjouan', 'Moheli')):
        from app.models import LicenseAddRequest
        data['license_number'] = num
        data['holder_name'] = name
        add_req = LicenseAddRequest(
            submitted_data=json.dumps(data),
            requested_by=current_user.username,
            requested_island=current_user.country,
        )
        db.session.add(add_req)
        db.session.commit()
        return jsonify({
            'pending_validation': True,
            'request_id': add_req.id,
            'message': 'Permis soumis pour validation du Directeur Général.',
        }), 202

    lic = DriverLicense(
        license_number        = num,
        holder_name           = name,
        holder_firstname      = (data.get('holder_firstname') or '').strip() or None,
        holder_phone          = (data.get('holder_phone') or '').strip() or None,
        nin                   = (data.get('nin') or '').strip() or None,
        holder_island         = data.get('holder_island') or None,
        holder_address        = (data.get('holder_address') or '').strip() or None,
        nationalite           = (data.get('nationalite') or '').strip() or None,
        sexe                  = data.get('sexe') or None,
        blood_group           = (data.get('blood_group') or '').strip() or None,
        points                = LicenseSetting.get().initial_points,
        lieu_naissance        = (data.get('lieu_naissance') or '').strip() or None,
        centre_immatriculation= (data.get('centre_immatriculation') or '').strip() or None,
        type_permis           = data.get('type_permis') or 'permanent',
        categories            = (data.get('categories') or '').strip() or None,
        category_details      = json.dumps(data.get('category_details')) if data.get('category_details') else None,
        status                = data.get('status') or 'actif',
        notes                 = (data.get('notes') or '').strip() or None,
        created_by            = current_user.username,
    )
    for field, fmt in [('date_of_birth', '%Y-%m-%d'), ('issue_date', '%Y-%m-%d'), ('expiry_date', '%Y-%m-%d')]:
        val = data.get(field)
        if val:
            try:
                from datetime import date
                setattr(lic, field, datetime.strptime(val, fmt).date())
            except ValueError:
                pass
    db.session.add(lic)
    db.session.flush()
    missing = lic.missing_required_fields_for_print()
    if not missing:
        from app.models import SmartTechSetting
        pr = LicensePrintRequest(
            license_id   = lic.id,
            requested_by = current_user.username,
            status       = 'pending',
            unit_price   = float(SmartTechSetting.get('license_print_price', 0)),
        )
        db.session.add(pr)
    db.session.commit()

    log_user_history(current_user, 'Permis créé', f'Permis {num} - {name}')

    result = lic.to_dict()
    result['print_request_created'] = not missing
    if missing:
        result['print_request_missing'] = missing
    return jsonify(result), 201


@api_bp.route('/licenses/<int:license_id>', methods=['GET'])
@login_required
def api_licenses_get(license_id):
    lic = DriverLicense.query.get_or_404(license_id)
    err = check_island_access(lic.holder_island)
    if err:
        return err
    d = lic.to_dict()
    reqs = (LicensePrintRequest.query
            .filter_by(license_id=lic.id)
            .order_by(LicensePrintRequest.requested_at.desc())
            .all())
    statuses = {r.status for r in reqs}
    if 'pending' in statuses:
        d['print_status'] = 'pending'
    elif statuses & {'printed', 'validated'}:
        d['print_status'] = 'printed'
    else:
        d['print_status'] = None
    return jsonify(d)


@api_bp.route('/licenses/scan-by-number', methods=['GET'])
@jwt_required()
def api_licenses_scan_by_number():
    """JWT-protected: find a license by its license_number (from QR code)."""
    validation_error = validate_jwt_session()
    if validation_error:
        return validation_error
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur', 'judiciaire']:
        return jsonify({'error': 'Accès refusé'}), 403
    number = request.args.get('number', '').strip().upper()
    if not number:
        return jsonify({'error': 'Numéro manquant'}), 400
    lic = DriverLicense.query.filter_by(license_number=number).first()
    if not lic:
        return jsonify({'error': 'Permis introuvable'}), 404
    return jsonify(lic.to_dict())


@api_bp.route('/licenses/<int:license_id>/scan', methods=['GET'])
@jwt_required()
def api_licenses_scan(license_id):
    """JWT-protected license lookup for police mobile app."""
    validation_error = validate_jwt_session()
    if validation_error:
        return validation_error
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur', 'judiciaire']:
        return jsonify({'error': 'Accès refusé'}), 403
    lic = DriverLicense.query.get_or_404(license_id)
    data = lic.to_dict()
    unpaid_fines = LicenseFine.query.filter_by(license_id=lic.id, paid=False).order_by(LicenseFine.issued_at.desc()).all()
    data['unpaid_fines_count'] = len(unpaid_fines)
    data['unpaid_fines_amount'] = sum(float(f.amount) for f in unpaid_fines)
    data['unpaid_fines'] = [f.to_dict() for f in unpaid_fines]
    return jsonify(data)


@api_bp.route('/licenses/public-scan', methods=['GET'])
def api_licenses_public_scan():
    """Public lookup by license_number, for the citizen mobile app's QR scanner.

    No login required — the physical card's QR code (license_number, the same value
    printed on it) is itself the proof of access, mirroring the public vehicle
    tracking page. Includes the point reduction history but strips the issuing
    officer's username, which isn't relevant to a citizen verifying a license."""
    number = request.args.get('number', '').strip().upper()
    if not number:
        return jsonify({'error': 'Numéro manquant'}), 400
    lic = DriverLicense.query.filter_by(license_number=number).first()
    if not lic:
        return jsonify({'error': 'Permis introuvable'}), 404

    last_reset = (PointReductionHistory.query
                  .filter_by(license_id=lic.id)
                  .filter(PointReductionHistory.points_after > PointReductionHistory.points_before)
                  .order_by(PointReductionHistory.created_at.desc())
                  .first())
    hist_q = PointReductionHistory.query.filter_by(license_id=lic.id)
    if last_reset:
        hist_q = hist_q.filter(PointReductionHistory.created_at > last_reset.created_at)
    history = hist_q.order_by(PointReductionHistory.created_at.desc()).all()

    # Batch-lookup article info by reason label
    reason_labels = {h.reason_label for h in history if h.reason_label}
    reasons = PointReductionReason.query.filter(PointReductionReason.label.in_(reason_labels)).all() if reason_labels else []
    article_map = {
        r.label: {
            'article_code': r.article.code if r.article else None,
            'article_description': r.article.description if r.article else None,
        }
        for r in reasons
    }

    fines = LicenseFine.query.filter_by(license_id=lic.id).all()
    fine_by_history = {f.history_id: f for f in fines if f.history_id}

    data = lic.to_dict()
    data['point_history'] = []
    for h in history:
        row = {k: v for k, v in h.to_dict().items() if k != 'created_by'}
        info = article_map.get(h.reason_label, {})
        row['article_code'] = info.get('article_code')
        row['article_description'] = info.get('article_description')
        fine = fine_by_history.get(h.id)
        row['fine_paid'] = fine.paid if fine else None
        row['fine_amount'] = float(fine.amount) if fine else None
        row['fine_paid_at'] = fine.paid_at.strftime('%d/%m/%Y %H:%M') if (fine and fine.paid_at) else None
        data['point_history'].append(row)
    # is_registered tells the citizen app whether this license is already claimed by
    # SOME account, without leaking the actual phone number of whoever holds it.
    data['is_registered'] = bool(data.get('registered_phone'))
    data.pop('registered_phone', None)
    data.pop('registered_at', None)
    return jsonify(data)


@api_bp.route('/licenses/mobile/point-reasons', methods=['GET'])
@jwt_required()
def api_mobile_point_reasons():
    """JWT-protected: list reduction reasons for mobile police app."""
    validation_error = validate_jwt_session()
    if validation_error:
        return validation_error
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur', 'judiciaire']:
        return jsonify({'error': 'Accès refusé'}), 403
    reasons = PointReductionReason.query.order_by(PointReductionReason.created_at).all()
    return jsonify([r.to_dict() for r in reasons])


@api_bp.route('/licenses/<int:license_id>/mobile/reduce-points', methods=['POST'])
@jwt_required()
def api_mobile_reduce_points(license_id):
    """JWT-protected: reduce license points from mobile police app."""
    validation_error = validate_jwt_session()
    if validation_error:
        return validation_error
    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur', 'judiciaire']:
        return jsonify({'error': 'Accès refusé'}), 403
    lic = DriverLicense.query.get_or_404(license_id)
    data      = request.get_json() or {}
    reason_id = data.get('reason_id')
    reason    = PointReductionReason.query.get_or_404(reason_id)
    before    = lic.points or 0
    after     = max(0, before - reason.points_to_deduct)
    lic.points = after

    rules = LicenseStatusRule.query.order_by(LicenseStatusRule.threshold.asc()).all()
    for rule in rules:
        matched = (rule.operator == 'lt'  and after <  rule.threshold) or \
                  (rule.operator == 'lte' and after <= rule.threshold) or \
                  (rule.operator == 'eq'  and after == rule.threshold)
        if matched:
            lic.status = rule.status
            break

    history = PointReductionHistory(
        license_id      = lic.id,
        reason_label    = reason.label,
        points_deducted = reason.points_to_deduct,
        points_before   = before,
        points_after    = after,
        created_by      = user.username,
    )
    db.session.add(history)
    db.session.flush()  # assigns history.id, needed below

    license_fine = None
    if reason.category:
        amount = float(reason.category.min_price)
        license_fine = LicenseFine(
            license_id=lic.id,
            amount=amount,
            base_amount=amount,
            reason_id=reason.id,
            reason_label=reason.label,
            history_id=history.id,
            officer=user.username,
        )
        db.session.add(license_fine)

    db.session.commit()
    send_async(send_point_reduction_notification, ref(lic), reason.points_to_deduct, after, reason.label)
    result = lic.to_dict()
    if license_fine:
        result['license_fine'] = license_fine.to_dict()
    return jsonify(result)


@api_bp.route('/licenses/<int:license_id>', methods=['PUT'])
@login_required
def api_licenses_update(license_id):
    if not (current_user.is_admin or getattr(current_user, 'role', '') in ('administrateur', 'judiciaire', 'dgrtr')):
        return jsonify({'error': 'Accès refusé'}), 403
    if getattr(current_user, 'role', '') == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'employe':
        return jsonify({
            'error': "Les employés ne peuvent plus modifier un permis directement. "
                     "Utilisez « Proposer une modification » — le directeur technique ou général doit valider le changement."
        }), 403
    lic  = DriverLicense.query.get_or_404(license_id)
    err = check_island_access(lic.holder_island)
    if err:
        return err
    data = request.get_json() or {}

    # Snapshot avant modification pour détecter les changements réels
    def _norm_str(v):
        return (v or '').strip() or None
    def _norm_date(v):
        return v.isoformat() if v else None

    before = {
        'license_number':        lic.license_number,
        'holder_name':           lic.holder_name,
        'holder_firstname':      lic.holder_firstname,
        'holder_phone':          lic.holder_phone,
        'holder_island':         lic.holder_island,
        'holder_address':        lic.holder_address,
        'nationalite':           lic.nationalite,
        'sexe':                  lic.sexe,
        'blood_group':           lic.blood_group,
        'lieu_naissance':        lic.lieu_naissance,
        'centre_immatriculation':lic.centre_immatriculation,
        'type_permis':           lic.type_permis,
        'categories':            lic.categories,
        'status':                lic.status,
        'notes':                 lic.notes,
        'points':                lic.points,
        'category_details':      lic.category_details,
        'date_of_birth':         _norm_date(lic.date_of_birth),
        'issue_date':            _norm_date(lic.issue_date),
        'expiry_date':           _norm_date(lic.expiry_date),
    }

    num = (data.get('license_number') or '').strip().upper()
    if num and num != lic.license_number:
        if DriverLicense.query.filter(DriverLicense.license_number == num, DriverLicense.id != lic.id).first():
            return jsonify({'error': 'Ce numéro de permis existe déjà'}), 400
        lic.license_number = num

    if 'points' in data:
        try:
            lic.points = max(0, min(12, int(data['points'])))
        except (ValueError, TypeError):
            pass
    for field in ['holder_name', 'holder_firstname', 'holder_phone', 'nin', 'holder_island', 'holder_address',
                  'nationalite', 'sexe', 'blood_group', 'lieu_naissance', 'centre_immatriculation', 'type_permis', 'categories', 'status', 'notes']:
        if field in data:
            setattr(lic, field, (data[field] or '').strip() or None)
    if 'category_details' in data:
        lic.category_details = json.dumps(data['category_details']) if data['category_details'] else None
    if 'holder_name' in data and not (data['holder_name'] or '').strip():
        return jsonify({'error': 'Nom obligatoire'}), 400

    for field, fmt in [('date_of_birth', '%Y-%m-%d'), ('issue_date', '%Y-%m-%d'), ('expiry_date', '%Y-%m-%d')]:
        if field in data:
            val = data[field]
            if val:
                try:
                    setattr(lic, field, datetime.strptime(val, fmt).date())
                except ValueError:
                    pass
            else:
                setattr(lic, field, None)

    # Vérifie s'il y a eu un vrai changement
    after = {
        'license_number':        lic.license_number,
        'holder_name':           lic.holder_name,
        'holder_firstname':      lic.holder_firstname,
        'holder_phone':          lic.holder_phone,
        'holder_island':         lic.holder_island,
        'holder_address':        lic.holder_address,
        'nationalite':           lic.nationalite,
        'sexe':                  lic.sexe,
        'blood_group':           lic.blood_group,
        'lieu_naissance':        lic.lieu_naissance,
        'centre_immatriculation':lic.centre_immatriculation,
        'type_permis':           lic.type_permis,
        'categories':            lic.categories,
        'status':                lic.status,
        'notes':                 lic.notes,
        'points':                lic.points,
        'category_details':      lic.category_details,
        'date_of_birth':         _norm_date(lic.date_of_birth),
        'issue_date':            _norm_date(lic.issue_date),
        'expiry_date':           _norm_date(lic.expiry_date),
    }
    has_changes = (before != after)

    if has_changes:
        # Réinitialise la validation SmartTech
        lic.smarttech_print_validated = False
        lic.smarttech_validated_at    = None
        lic.smarttech_validated_by    = None

        # Crée une demande d'impression si aucune n'est déjà en attente,
        # et seulement si le permis a toutes les données requises (photo, etc.)
        existing_pending = LicensePrintRequest.query.filter_by(
            license_id=lic.id, status='pending'
        ).first()
        if not existing_pending and not lic.missing_required_fields_for_print():
            db.session.add(LicensePrintRequest(
                license_id=lic.id,
                requested_by=current_user.username,
                notes='Demande automatique après modification du permis',
            ))

    db.session.commit()

    if has_changes:
        log_user_history(current_user, 'Permis modifié', f'Permis {lic.license_number} - {lic.holder_name}')

    return jsonify(lic.to_dict())


# ─────────────────────────────────────────────────────────────
#  Demandes de modification de permis (employé DGRTR → directeur technique/général)
# ─────────────────────────────────────────────────────────────

LICENSE_EDIT_REQUEST_FIELDS = [
    'holder_name', 'holder_firstname', 'holder_phone', 'nin', 'holder_island', 'holder_address',
    'nationalite', 'sexe', 'blood_group', 'lieu_naissance', 'centre_immatriculation',
    'type_permis', 'categories', 'category_details', 'date_of_birth', 'issue_date', 'expiry_date', 'notes',
]
LICENSE_EDIT_REQUEST_DATE_FIELDS = {'date_of_birth', 'issue_date', 'expiry_date'}
LICENSE_EDIT_REQUEST_JSON_FIELDS = {'category_details'}
LICENSE_EDIT_REQUEST_FIELD_LABELS = {
    'holder_name': 'Nom', 'holder_firstname': 'Prénom', 'holder_phone': 'Téléphone',
    'nin': 'NIN', 'holder_island': 'Île', 'holder_address': 'Adresse',
    'nationalite': 'Nationalité', 'sexe': 'Sexe', 'blood_group': 'Groupe sanguin',
    'lieu_naissance': 'Lieu de naissance', 'centre_immatriculation': "Centre d'immatriculation",
    'type_permis': 'Type de permis', 'categories': 'Catégories', 'category_details': 'Détails des catégories',
    'date_of_birth': 'Date de naissance', 'issue_date': 'Date de délivrance',
    'expiry_date': "Date d'expiration", 'notes': 'Notes',
}


def _is_license_employe():
    return getattr(current_user, 'role', '') == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'employe'


def _is_grande_comore_license_employe():
    """Les employés DGRTR de Grande Comore voient les demandes de modification
    de permis de toutes les îles, pas seulement les leurs."""
    return _is_license_employe() and getattr(current_user, 'country', None) == 'Grande Comore'


def _is_license_reviewer():
    return getattr(current_user, 'is_admin', False) or (getattr(current_user, 'role', '') == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) in ('directeur_technique', 'directeur_general'))


@api_bp.route('/licenses/<int:license_id>/edit-requests', methods=['POST'])
@login_required
def create_license_edit_request(license_id):
    from app.models import LicenseEditRequest
    if not _is_license_employe():
        return jsonify({'error': 'Réservé aux employés DGRTR'}), 403
    lic = DriverLicense.query.get_or_404(license_id)

    existing = LicenseEditRequest.query.filter_by(license_id=license_id, status='pending').first()
    if existing:
        return jsonify({'error': 'Une demande est déjà en attente pour ce permis.'}), 400

    data = request.get_json() or {}
    changes = {}
    old_values = {}
    for field in LICENSE_EDIT_REQUEST_FIELDS:
        if field not in data:
            continue
        raw_new = data.get(field)
        if field in LICENSE_EDIT_REQUEST_DATE_FIELDS:
            new_val = (raw_new or '').strip() or None
            current_val = getattr(lic, field)
            old_val = current_val.isoformat() if current_val else None
            changed = str(new_val or '') != str(old_val or '')
        elif field in LICENSE_EDIT_REQUEST_JSON_FIELDS:
            new_val = raw_new or {}
            current_val = getattr(lic, field)
            old_val = json.loads(current_val) if current_val else {}
            changed = json.dumps(new_val, sort_keys=True) != json.dumps(old_val, sort_keys=True)
        else:
            new_val = raw_new.strip() if isinstance(raw_new, str) else raw_new
            old_val = getattr(lic, field)
            changed = str(new_val or '') != str(old_val or '')
        if changed:
            changes[field] = new_val
            old_values[field] = old_val

    if not changes:
        return jsonify({'error': 'Aucune modification détectée.'}), 400

    req = LicenseEditRequest(
        license_id=license_id,
        proposed_changes=json.dumps(changes),
        old_values=json.dumps(old_values),
        requested_by=current_user.username,
    )
    db.session.add(req)
    db.session.commit()
    return jsonify(req.to_dict()), 201


@api_bp.route('/license-edit-requests', methods=['GET'])
@login_required
def list_license_edit_requests():
    from app.models import LicenseEditRequest

    if _is_grande_comore_license_employe() or _is_license_reviewer():
        query = LicenseEditRequest.query
    elif _is_license_employe():
        query = LicenseEditRequest.query.filter_by(requested_by=current_user.username)
    else:
        return jsonify({'error': 'Accès refusé'}), 403

    status_filter = request.args.get('status')
    if status_filter:
        query = query.filter(LicenseEditRequest.status == status_filter)

    reqs = query.order_by(LicenseEditRequest.requested_at.desc()).all()
    return jsonify([r.to_dict() for r in reqs])


@api_bp.route('/license-edit-requests/count-pending', methods=['GET'])
@login_required
def count_pending_license_edit_requests():
    from app.models import LicenseEditRequest

    if _is_grande_comore_license_employe() or _is_license_reviewer():
        query = LicenseEditRequest.query.filter_by(status='pending')
    elif _is_license_employe():
        query = LicenseEditRequest.query.filter_by(requested_by=current_user.username, status='pending')
    else:
        return jsonify({'pending_count': 0})

    return jsonify({'pending_count': query.count()})


@api_bp.route('/license-edit-requests/<int:req_id>/approve', methods=['POST'])
@login_required
def approve_license_edit_request(req_id):
    from app.models import LicenseEditRequest
    if not _is_license_reviewer():
        return jsonify({'error': 'Accès refusé'}), 403
    req = LicenseEditRequest.query.get_or_404(req_id)
    if req.status != 'pending':
        return jsonify({'error': "Cette demande n'est plus en attente."}), 400
    lic = req.license

    changes = json.loads(req.proposed_changes)
    old_values = json.loads(req.old_values)
    for field, value in changes.items():
        if field in LICENSE_EDIT_REQUEST_DATE_FIELDS:
            try:
                setattr(lic, field, datetime.strptime(value, '%Y-%m-%d').date() if value else None)
            except ValueError:
                continue
        elif field in LICENSE_EDIT_REQUEST_JSON_FIELDS:
            setattr(lic, field, json.dumps(value) if value else None)
        else:
            setattr(lic, field, value)
    lic.updated_at = now_comoros()
    # Modifying identity fields should re-trigger SmartTech print validation, same as a direct edit
    lic.smarttech_print_validated = False
    lic.smarttech_validated_at = None
    lic.smarttech_validated_by = None

    req.status = 'approved'
    req.reviewed_by = current_user.username
    req.reviewed_at = now_comoros()

    # Auto-request a print, same as a direct edit in api_licenses_update
    existing_pending = LicensePrintRequest.query.filter_by(license_id=lic.id, status='pending').first()
    if not existing_pending and not lic.missing_required_fields_for_print():
        db.session.add(LicensePrintRequest(
            license_id=lic.id,
            requested_by=current_user.username,
            notes=f'Demande automatique après modification du permis (demande de {req.requested_by})',
        ))

    db.session.commit()

    for field, new_value in changes.items():
        label = LICENSE_EDIT_REQUEST_FIELD_LABELS.get(field, field)
        old_value = old_values.get(field)
        log_user_history(
            current_user,
            f"Permis modifié (demande employé) : {label}",
            f"Permis {lic.license_number} - Ancien: {old_value or '—'} → Nouveau: {new_value or '—'} (demande de {req.requested_by})"
        )

    return jsonify(req.to_dict())


@api_bp.route('/license-edit-requests/<int:req_id>/reject', methods=['POST'])
@login_required
def reject_license_edit_request(req_id):
    from app.models import LicenseEditRequest
    if not _is_license_reviewer():
        return jsonify({'error': 'Accès refusé'}), 403
    req = LicenseEditRequest.query.get_or_404(req_id)
    if req.status != 'pending':
        return jsonify({'error': "Cette demande n'est plus en attente."}), 400

    data = request.get_json(silent=True) or {}
    req.status = 'rejected'
    req.reviewed_by = current_user.username
    req.reviewed_at = now_comoros()
    req.review_comment = (data.get('comment') or '').strip()
    db.session.commit()
    return jsonify(req.to_dict())


@api_bp.route('/licenses/<int:license_id>/suspend', methods=['PATCH'])
@login_required
def api_licenses_suspend(license_id):
    if not (current_user.is_admin or getattr(current_user, 'role', '') == 'policier'):
        return jsonify({'error': 'Accès refusé'}), 403
    lic = DriverLicense.query.get_or_404(license_id)
    if lic.status == 'suspendu':
        return jsonify({'error': 'Ce permis est déjà suspendu'}), 400
    if lic.status in ('revoque', 'expire') or lic.is_expired:
        return jsonify({'error': 'Impossible de suspendre un permis révoqué ou expiré'}), 400
    data = request.get_json() or {}
    motif = (data.get('motif') or '').strip()
    if not motif:
        return jsonify({'error': 'Le motif est obligatoire'}), 400
    lic.status = 'suspendu'
    timestamp = now_comoros().strftime('%d/%m/%Y %H:%M')
    note_line = f"[Suspendu le {timestamp} par {current_user.username}] Motif: {motif}"
    lic.notes = (lic.notes + '\n' + note_line) if lic.notes else note_line
    db.session.commit()
    return jsonify(lic.to_dict())


@api_bp.route('/vehicles/<int:vehicle_id>/suspend', methods=['PATCH'])
@login_required
def api_vehicles_suspend(vehicle_id):
    if not (current_user.is_admin or getattr(current_user, 'role', '') in ('policier', 'judiciaire')):
        return jsonify({'error': 'Accès refusé'}), 403
    vehicle = Vehicle.query.get_or_404(vehicle_id)
    if vehicle.status == 'suspended':
        return jsonify({'error': 'Ce véhicule est déjà suspendu'}), 400
    if vehicle.status == 'inactive':
        return jsonify({'error': 'Impossible de suspendre un véhicule inactif'}), 400
    data = request.get_json() or {}
    motif = (data.get('motif') or '').strip()
    if not motif:
        return jsonify({'error': 'Le motif est obligatoire'}), 400
    vehicle.status = 'suspended'
    vehicle.updated_at = now_comoros()
    timestamp = now_comoros().strftime('%d/%m/%Y %H:%M')
    from app.models import VehicleHistory
    db.session.add(VehicleHistory(
        vehicle_id=vehicle.id,
        action='Véhicule suspendu',
        officer=getattr(current_user, 'username', '') or '',
        notes=f"Suspendu le {timestamp} par {current_user.username}. Motif : {motif}"
    ))
    db.session.commit()
    return jsonify(vehicle.to_dict())


@api_bp.route('/licenses/<int:license_id>/associated-vehicles', methods=['GET'])
@login_required
def api_license_associated_vehicles(license_id):
    if not (current_user.is_admin or getattr(current_user, 'role', '') == 'policier'):
        return jsonify({'error': 'Accès refusé'}), 403
    lic = DriverLicense.query.get_or_404(license_id)
    # Find all assignments that contain this license number in their JSON array
    assignments = VehicleInsuranceAssignment.query.filter(
        VehicleInsuranceAssignment.driver_license_numbers.like(f'%"{lic.license_number}"%')
    ).all()
    vehicle_ids = list({a.vehicle_id for a in assignments})
    vehicles = Vehicle.query.filter(Vehicle.id.in_(vehicle_ids)).all() if vehicle_ids else []
    return jsonify({
        'vehicles': [
            {
                'id': v.id,
                'license_plate': v.license_plate,
                'vehicle_type': v.vehicle_type or '',
                'make': v.make or '',
                'model': v.model or '',
                'color': v.color or '',
                'usage_type': v.usage_type or '',
                'owner_name': v.owner_name or '',
            }
            for v in vehicles
        ]
    })


@api_bp.route('/licenses/<int:license_id>', methods=['DELETE'])
@login_required
def api_licenses_delete(license_id):
    from app.models import DeletionRequest
    if getattr(current_user, 'role', '') != 'administrateur':
        return jsonify({'error': 'Seul un administrateur peut demander la suppression d\'un permis.'}), 403

    lic = DriverLicense.query.get_or_404(license_id)

    existing = DeletionRequest.query.filter_by(
        object_type='license', object_id=license_id, status='pending'
    ).first()
    if existing:
        return jsonify({'pending': True, 'message': 'Une demande de suppression est déjà en attente de validation SmartTech.'}), 200

    data = request.get_json(silent=True) or {}
    reason = (data.get('reason') or '').strip()

    label = f'{lic.license_number} — {lic.holder_firstname or ""} {lic.holder_name or ""}'.strip(' —')
    req = DeletionRequest(
        object_type='license',
        object_id=license_id,
        object_label=label,
        status='pending',
        reason=reason,
        requested_by=current_user.username,
    )
    db.session.add(req)
    db.session.commit()
    return jsonify({'pending': True, 'message': 'Demande de suppression envoyée. En attente de validation par l\'administrateur SmartTech.'})


@api_bp.route('/licenses/<int:license_id>/photo', methods=['POST'])
@login_required
def api_licenses_photo(license_id):
    lic  = DriverLicense.query.get_or_404(license_id)
    file = request.files.get('photo')
    if not file or not file.filename:
        return jsonify({'error': 'Aucun fichier reçu'}), 400
    ext = os.path.splitext(secure_filename(file.filename))[1].lower()
    if ext not in {'.jpg', '.jpeg', '.png', '.webp'}:
        return jsonify({'error': 'Format non autorisé (jpg, png, webp)'}), 400
    from app.cloudinary_utils import is_cloudinary_enabled, upload_file as cloud_upload, delete_file as cloud_delete, file_url as cloud_file_url
    if lic.photo_filename:
        cloud_delete(lic.photo_filename, local_folder='license_photos')
    if is_cloudinary_enabled():
        filename = cloud_upload(file, 'license_photos')
    else:
        upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'license_photos')
        os.makedirs(upload_dir, exist_ok=True)
        filename = f'{uuid.uuid4().hex}{ext}'
        file.save(os.path.join(upload_dir, filename))
    lic.photo_filename = filename
    db.session.commit()
    return jsonify({'photo_url': cloud_file_url(filename, 'license_photos')})


@api_bp.route('/license-add-requests/<int:req_id>/photo', methods=['POST'])
@login_required
def api_license_add_request_photo(req_id):
    from app.models import LicenseAddRequest
    req = LicenseAddRequest.query.get_or_404(req_id)
    if req.requested_by != current_user.username and not current_user.is_admin:
        return jsonify({'error': 'Accès refusé'}), 403
    if req.status != 'pending':
        return jsonify({'error': "Cette demande n'est plus en attente."}), 400
    file = request.files.get('photo')
    if not file or not file.filename:
        return jsonify({'error': 'Aucun fichier reçu'}), 400
    ext = os.path.splitext(secure_filename(file.filename))[1].lower()
    if ext not in {'.jpg', '.jpeg', '.png', '.webp'}:
        return jsonify({'error': 'Format non autorisé (jpg, png, webp)'}), 400
    from app.cloudinary_utils import is_cloudinary_enabled, upload_file as cloud_upload, delete_file as cloud_delete, file_url as cloud_file_url
    if req.photo_filename:
        cloud_delete(req.photo_filename, local_folder='license_photos')
    if is_cloudinary_enabled():
        filename = cloud_upload(file, 'license_photos')
    else:
        upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'license_photos')
        os.makedirs(upload_dir, exist_ok=True)
        filename = f'{uuid.uuid4().hex}{ext}'
        file.save(os.path.join(upload_dir, filename))
    req.photo_filename = filename
    db.session.commit()
    return jsonify({'photo_url': cloud_file_url(filename, 'license_photos')})


# ── License add requests (Anjouan / Mohéli employés) ──────────────────────────
# Two-stage approval: Directeur Technique vérifie (pending -> verified/rejected),
# puis Directeur Général valide les vérifiées (verified -> approved).

def _is_license_add_dt():
    return current_user.is_admin or (
        getattr(current_user, 'role', '') == 'dgrtr'
        and getattr(current_user, 'dgrtr_type', None) == 'directeur_technique'
    )


def _is_license_add_dg():
    return current_user.is_admin or (
        getattr(current_user, 'role', '') == 'dgrtr'
        and getattr(current_user, 'dgrtr_type', None) == 'directeur_general'
    )


@api_bp.route('/license-add-requests', methods=['GET'])
@login_required
def list_license_add_requests():
    from app.models import LicenseAddRequest
    if _is_license_employe():
        query = LicenseAddRequest.query.filter_by(requested_by=current_user.username)
    elif _is_license_add_dt() or _is_license_add_dg():
        query = LicenseAddRequest.query
    else:
        return jsonify({'error': 'Accès refusé'}), 403

    status_filter = request.args.get('status')
    if status_filter:
        query = query.filter(LicenseAddRequest.status == status_filter)

    reqs = query.order_by(LicenseAddRequest.requested_at.desc()).all()
    return jsonify([r.to_dict() for r in reqs])


@api_bp.route('/license-add-requests/stats', methods=['GET'])
@login_required
def stats_license_add_requests():
    from app.models import LicenseAddRequest
    if not (_is_license_add_dt() or _is_license_add_dg()):
        return jsonify({'error': 'Accès refusé'}), 403
    counts = dict(
        db.session.query(LicenseAddRequest.status, db.func.count(LicenseAddRequest.id))
        .group_by(LicenseAddRequest.status).all()
    )
    return jsonify({
        'pending': counts.get('pending', 0),
        'verified': counts.get('verified', 0),
        'rejected': counts.get('rejected', 0),
        'approved': counts.get('approved', 0),
        'total': sum(counts.values()),
    })


@api_bp.route('/license-add-requests/<int:req_id>/verify', methods=['POST'])
@login_required
def verify_license_add_request(req_id):
    """Directeur Technique : première vérification. Ne crée pas encore le permis."""
    from app.models import LicenseAddRequest
    if not _is_license_add_dt():
        return jsonify({'error': 'Accès refusé'}), 403
    req = LicenseAddRequest.query.get_or_404(req_id)
    if req.status != 'pending':
        return jsonify({'error': "Cette demande n'est plus en attente."}), 400

    req.status = 'verified'
    req.verified_by = current_user.username
    req.verified_at = now_comoros()
    db.session.commit()
    return jsonify(req.to_dict())


@api_bp.route('/license-add-requests/<int:req_id>/approve', methods=['POST'])
@login_required
def approve_license_add_request(req_id):
    """Directeur Général : validation finale d'une demande déjà vérifiée par le DT — crée le permis."""
    from app.models import LicenseAddRequest
    if not _is_license_add_dg():
        return jsonify({'error': 'Accès refusé'}), 403
    req = LicenseAddRequest.query.get_or_404(req_id)
    if req.status != 'verified':
        return jsonify({'error': "Cette demande doit d'abord être vérifiée par le Directeur Technique."}), 400

    data = json.loads(req.submitted_data)
    num = (data.get('license_number') or '').strip().upper()
    if DriverLicense.query.filter_by(license_number=num).first():
        return jsonify({'error': 'Ce numéro de permis existe déjà.'}), 400

    lic = DriverLicense(
        license_number         = num,
        holder_name            = (data.get('holder_name') or '').strip(),
        holder_firstname       = (data.get('holder_firstname') or '').strip() or None,
        holder_phone           = (data.get('holder_phone') or '').strip() or None,
        nin                    = (data.get('nin') or '').strip() or None,
        holder_island          = data.get('holder_island') or None,
        holder_address         = (data.get('holder_address') or '').strip() or None,
        nationalite            = (data.get('nationalite') or '').strip() or None,
        sexe                   = data.get('sexe') or None,
        blood_group            = (data.get('blood_group') or '').strip() or None,
        points                 = data.get('points') or LicenseSetting.get().initial_points,
        lieu_naissance         = (data.get('lieu_naissance') or '').strip() or None,
        centre_immatriculation = (data.get('centre_immatriculation') or '').strip() or None,
        type_permis            = data.get('type_permis') or 'permanent',
        categories             = (data.get('categories') or '').strip() or None,
        category_details       = json.dumps(data.get('category_details')) if data.get('category_details') else None,
        status                 = data.get('status') or 'actif',
        notes                  = (data.get('notes') or '').strip() or None,
        photo_filename         = req.photo_filename,
        created_by             = req.requested_by,
    )
    for field, fmt in [('date_of_birth', '%Y-%m-%d'), ('issue_date', '%Y-%m-%d'), ('expiry_date', '%Y-%m-%d')]:
        val = data.get(field)
        if val:
            try:
                setattr(lic, field, datetime.strptime(val, fmt).date())
            except ValueError:
                pass
    db.session.add(lic)
    db.session.flush()

    missing = lic.missing_required_fields_for_print()
    if not missing:
        from app.models import SmartTechSetting
        db.session.add(LicensePrintRequest(
            license_id   = lic.id,
            requested_by = req.requested_by,
            status       = 'pending',
            unit_price   = float(SmartTechSetting.get('license_print_price', 0)),
        ))

    req.status = 'approved'
    req.approved_by = current_user.username
    req.approved_at = now_comoros()
    req.license_id = lic.id
    db.session.commit()

    log_user_history(
        current_user, 'Permis existant validé',
        f'Permis {num} - {lic.holder_name} (demande de {req.requested_by}, île {req.requested_island}, '
        f'vérifiée par {req.verified_by})'
    )
    return jsonify(req.to_dict())


@api_bp.route('/license-add-requests/<int:req_id>/reject', methods=['POST'])
@login_required
def reject_license_add_request(req_id):
    """Rejet par le DT (sur une demande en attente) ou le DG (sur une demande déjà vérifiée)."""
    from app.models import LicenseAddRequest
    req = LicenseAddRequest.query.get_or_404(req_id)
    if req.status == 'pending' and not _is_license_add_dt():
        return jsonify({'error': 'Accès refusé'}), 403
    if req.status == 'verified' and not _is_license_add_dg():
        return jsonify({'error': 'Accès refusé'}), 403
    if req.status not in ('pending', 'verified'):
        return jsonify({'error': "Cette demande ne peut plus être rejetée."}), 400

    data = request.get_json(silent=True) or {}
    comment = (data.get('comment') or '').strip()
    if not comment:
        return jsonify({'error': 'Motif de rejet obligatoire.'}), 400

    if req.photo_filename:
        from app.cloudinary_utils import delete_file as cloud_delete
        try:
            cloud_delete(req.photo_filename, local_folder='license_photos')
        except Exception:
            pass

    req.status = 'rejected'
    req.rejected_by = current_user.username
    req.rejected_at = now_comoros()
    req.rejection_reason = comment
    db.session.commit()
    return jsonify(req.to_dict())


# ── License print requests ────────────────────────────────────────────────────

@api_bp.route('/licenses/<int:license_id>/print-request', methods=['POST'])
@login_required
def api_license_print_request_create(license_id):
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'judiciaire', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    lic = DriverLicense.query.get_or_404(license_id)
    data  = request.get_json(silent=True) or {}
    notes = (data.get('notes') or '').strip() or None

    existing = LicensePrintRequest.query.filter_by(license_id=lic.id, status='pending').first()
    if existing:
        return jsonify({'error': 'Une demande d\'impression est déjà en attente pour ce permis.'}), 409

    missing = lic.missing_required_fields_for_print()
    if missing:
        return jsonify({'error': f"Impossible de créer la demande d'impression : données manquantes ({', '.join(missing)})."}), 400

    req = LicensePrintRequest(
        license_id=lic.id,
        requested_by=current_user.username,
        notes=notes,
    )
    db.session.add(req)
    db.session.commit()

    log_user_history(current_user, 'Demande d\'impression permis', f'Permis {lic.license_number} - {lic.holder_name}')

    return jsonify({'ok': True, 'request': req.to_dict()}), 201


@api_bp.route('/licenses/<int:license_id>/print-requests', methods=['GET'])
@login_required
def api_license_print_requests_list(license_id):
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'judiciaire', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    DriverLicense.query.get_or_404(license_id)
    reqs = (LicensePrintRequest.query
            .filter_by(license_id=license_id)
            .order_by(LicensePrintRequest.requested_at.desc())
            .all())
    return jsonify([r.to_dict() for r in reqs])


@api_bp.route('/licenses/print-requests/<int:req_id>', methods=['DELETE'])
@login_required
def api_license_print_request_cancel(req_id):
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'judiciaire', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    req = LicensePrintRequest.query.get_or_404(req_id)
    req.status = 'cancelled'
    db.session.commit()
    return jsonify({'ok': True})


@api_bp.route('/licenses/<int:license_id>/mark-printed', methods=['POST'])
@login_required
def api_license_mark_printed(license_id):
    is_dgrtr_staff = hasattr(current_user, 'role') and current_user.role in ('administrateur', 'judiciaire', 'dgrtr')
    is_smart_tech  = getattr(current_user, 'is_smart_tech', False)
    if not (is_dgrtr_staff or is_smart_tech):
        return jsonify({'error': 'Accès refusé'}), 403
    # A license can end up with more than one 'validated' request (re-validated
    # after an edit, duplicate manual requests, etc.) — printing the card
    # resolves all of them at once instead of leaving stale duplicates behind.
    reqs = LicensePrintRequest.query.filter_by(license_id=license_id, status='validated').all()
    if not reqs:
        return jsonify({'ok': True})  # already printed or no request
    from app.timezone_utils import now_comoros
    now = now_comoros()
    for req in reqs:
        req.status     = 'printed'
        req.printed_by = current_user.username
        req.printed_at = now
    db.session.commit()

    # log_user_history writes against the `users` table FK — skip it for
    # SmartTechAccount actors (a different table) rather than mis-link it.
    lic = DriverLicense.query.get(license_id)
    if lic and is_dgrtr_staff:
        log_user_history(current_user, 'Permis marqué imprimé', f'Permis {lic.license_number} - {lic.holder_name}')

    return jsonify({'ok': True})


@api_bp.route('/licenses/print-requests/pending-count', methods=['GET'])
@login_required
def api_license_print_requests_pending_count():
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'judiciaire', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    _auto_cancel_incomplete_pending_print_requests()
    count = LicensePrintRequest.query.filter_by(status='pending').count()
    return jsonify({'count': count})


def _auto_cancel_incomplete_pending_print_requests():
    """Silently cancel any pending print request whose license is missing
    required data (photo, prénom, date de naissance, catégories) — covers
    requests created before missing_required_fields_for_print() existed, or
    licenses later edited to drop a required field. No log_user_history entry:
    this is a data-consistency correction, not an admin action."""
    pending = LicensePrintRequest.query.filter_by(status='pending').all()
    changed = False
    for r in pending:
        lic = r.license
        if lic and lic.missing_required_fields_for_print():
            r.status = 'cancelled'
            changed = True
    if changed:
        db.session.commit()


def _license_print_requests_base_query():
    _auto_cancel_incomplete_pending_print_requests()
    q = LicensePrintRequest.query
    date_from = request.args.get('date_from')
    date_to = request.args.get('date_to')
    if date_from:
        try:
            q = q.filter(LicensePrintRequest.requested_at >= datetime.strptime(date_from, '%Y-%m-%d'))
        except ValueError:
            pass
    if date_to:
        try:
            q = q.filter(LicensePrintRequest.requested_at < datetime.strptime(date_to, '%Y-%m-%d') + timedelta(days=1))
        except ValueError:
            pass
    return q


@api_bp.route('/licenses/print-requests', methods=['GET'])
@login_required
def api_license_print_requests_all():
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'judiciaire', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    status_filter = request.args.get('status')
    page = max(1, request.args.get('page', 1, type=int))
    per_page = min(200, max(1, request.args.get('per_page', 100, type=int)))

    q = _license_print_requests_base_query()
    if status_filter:
        q = q.filter_by(status=status_filter)
    q = q.order_by(LicensePrintRequest.requested_at.desc())

    total = q.count()
    reqs = q.offset((page - 1) * per_page).limit(per_page).all()
    return jsonify({
        'items': [r.to_dict() for r in reqs],
        'total': total,
        'page': page,
        'per_page': per_page,
        'pages': max(1, (total + per_page - 1) // per_page),
    })


@api_bp.route('/licenses/print-requests/counts', methods=['GET'])
@login_required
def api_license_print_requests_counts():
    """Counts per status (pending/validated/printed), respecting the date filter —
    used to keep the stat cards/tab badges accurate without fetching every row."""
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'judiciaire', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    q = _license_print_requests_base_query()
    rows = q.with_entities(LicensePrintRequest.status, db.func.count(LicensePrintRequest.id)).group_by(LicensePrintRequest.status).all()
    counts = {status: count for status, count in rows}
    return jsonify({
        'pending': counts.get('pending', 0),
        'validated': counts.get('validated', 0),
        'printed': counts.get('printed', 0),
    })


def _is_license_dg_or_admin():
    return current_user.is_admin or (
        getattr(current_user, 'role', '') == 'dgrtr'
        and getattr(current_user, 'dgrtr_type', None) == 'directeur_general'
    )


@api_bp.route('/licenses/performance', methods=['GET'])
@login_required
def api_licenses_performance():
    """Nombre de permis créés par employé DGRTR sur une période — réservé au
    directeur général et à l'administrateur (bouton "Performant" côté page Licences)."""
    if not _is_license_dg_or_admin():
        return jsonify({'error': 'Accès refusé'}), 403

    date_from = request.args.get('date_from')
    date_to = request.args.get('date_to')
    if not date_from and not date_to:
        today = now_comoros().date()
        date_from = date_to = today.isoformat()

    q = db.session.query(
        DriverLicense.created_by,
        db.func.count(DriverLicense.id),
    )
    if date_from:
        try:
            q = q.filter(DriverLicense.created_at >= datetime.strptime(date_from, '%Y-%m-%d'))
        except ValueError:
            pass
    if date_to:
        try:
            q = q.filter(DriverLicense.created_at < datetime.strptime(date_to, '%Y-%m-%d') + timedelta(days=1))
        except ValueError:
            pass
    rows = q.group_by(DriverLicense.created_by).all()

    usernames = [r[0] for r in rows if r[0]]
    users_by_username = {
        u.username: u for u in User.query.filter(User.username.in_(usernames)).all()
    } if usernames else {}

    results = []
    for username, count in rows:
        if not username:
            continue
        u = users_by_username.get(username)
        results.append({
            'username': username,
            'full_name': (u.full_name if u and u.full_name else username),
            'role': u.role if u else None,
            'dgrtr_type': u.dgrtr_type if u else None,
            'count': count,
        })
    results.sort(key=lambda r: r['count'], reverse=True)

    return jsonify({
        'date_from': date_from,
        'date_to': date_to,
        'results': results,
        'total': sum(r['count'] for r in results),
    })


@api_bp.route('/licenses/performance-daily', methods=['GET'])
@login_required
def api_licenses_performance_daily():
    """Nombre de permis créés par jour sur un mois donné — réservé au directeur
    général et à l'administrateur (onglet 'Par jour' du modal Performances DGRTR)."""
    if not _is_license_dg_or_admin():
        return jsonify({'error': 'Accès refusé'}), 403

    month_str = request.args.get('month')
    if month_str:
        try:
            month_start = datetime.strptime(month_str, '%Y-%m').date()
        except ValueError:
            return jsonify({'error': 'Mois invalide (format attendu: YYYY-MM)'}), 400
    else:
        month_start = now_comoros().date().replace(day=1)
        month_str = month_start.strftime('%Y-%m')

    next_month = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
    days_in_month = (next_month - month_start).days

    rows = db.session.query(
        db.func.date(DriverLicense.created_at),
        db.func.count(DriverLicense.id),
    ).filter(
        DriverLicense.created_at >= datetime.combine(month_start, datetime.min.time()),
        DriverLicense.created_at < datetime.combine(next_month, datetime.min.time()),
    ).group_by(db.func.date(DriverLicense.created_at)).all()

    counts_by_day = {}
    for day_str, count in rows:
        counts_by_day[str(day_str)] = count

    days = []
    for i in range(days_in_month):
        d = month_start + timedelta(days=i)
        days.append({'date': d.isoformat(), 'day': d.day, 'count': counts_by_day.get(d.isoformat(), 0)})

    return jsonify({
        'month': month_str,
        'days': days,
        'total': sum(d['count'] for d in days),
    })


@api_bp.route('/licenses/search-by-number', methods=['GET'])
@login_required
def api_licenses_search_by_number():
    """Recherche de permis par sous-chaîne du numéro, avec l'employé qui l'a
    saisi — réservé au directeur général et à l'administrateur (onglet
    'Recherche par numéro' du modal Performances DGRTR)."""
    if not _is_license_dg_or_admin():
        return jsonify({'error': 'Accès refusé'}), 403

    q = (request.args.get('q') or '').strip()
    if not q:
        return jsonify({'query': q, 'results': []})

    cleaned = q.replace(' ', '')
    licenses = DriverLicense.query.filter(
        db.func.replace(DriverLicense.license_number, ' ', '').ilike(f'%{cleaned}%')
    ).order_by(DriverLicense.license_number).all()

    usernames = [l.created_by for l in licenses if l.created_by]
    users_by_username = {
        u.username: u for u in User.query.filter(User.username.in_(usernames)).all()
    } if usernames else {}

    results = []
    for l in licenses:
        u = users_by_username.get(l.created_by) if l.created_by else None
        results.append({
            'id': l.id,
            'license_number': l.license_number,
            'holder_name': l.holder_name,
            'holder_firstname': l.holder_firstname,
            'created_by': l.created_by,
            'created_by_full_name': (u.full_name if u and u.full_name else l.created_by) or '—',
            'created_at': l.created_at.strftime('%d/%m/%Y %H:%M') if l.created_at else None,
        })

    return jsonify({'query': q, 'results': results})


@api_bp.route('/licenses/search-by-length', methods=['GET'])
@login_required
def api_licenses_search_by_length():
    """Recherche de permis par nombre de caractères du numéro (espaces compris),
    avec l'employé qui l'a saisi — réservé au directeur général et à
    l'administrateur (onglet 'Par nombre de caractères' du modal Performances DGRTR)."""
    if not _is_license_dg_or_admin():
        return jsonify({'error': 'Accès refusé'}), 403

    length_raw = (request.args.get('length') or '').strip()
    if not length_raw or not length_raw.isdigit():
        return jsonify({'error': 'Nombre de caractères invalide'}), 400
    length = int(length_raw)

    licenses = DriverLicense.query.filter(
        db.func.length(DriverLicense.license_number) == length
    ).order_by(DriverLicense.license_number).all()

    usernames = [l.created_by for l in licenses if l.created_by]
    users_by_username = {
        u.username: u for u in User.query.filter(User.username.in_(usernames)).all()
    } if usernames else {}

    results = []
    for l in licenses:
        u = users_by_username.get(l.created_by) if l.created_by else None
        results.append({
            'id': l.id,
            'license_number': l.license_number,
            'holder_name': l.holder_name,
            'holder_firstname': l.holder_firstname,
            'created_by': l.created_by,
            'created_by_full_name': (u.full_name if u and u.full_name else l.created_by) or '—',
            'created_at': l.created_at.strftime('%d/%m/%Y %H:%M') if l.created_at else None,
        })

    return jsonify({'length': length, 'results': results})


# ── Alertes (accidents, recherches de véhicule, travaux...) ──────────────────

def _sanitize_description_html(html):
    """Strip script/style tags and inline event handlers from the rich-text description.
    Authors are trusted internal roles, but we still avoid storing obvious XSS vectors."""
    if not html:
        return html
    html = re.sub(r'<(script|style)[^>]*>.*?</\1>', '', html, flags=re.IGNORECASE | re.DOTALL)
    html = re.sub(r'\son\w+\s*=\s*(".*?"|\'.*?\'|[^\s>]+)', '', html, flags=re.IGNORECASE)
    html = re.sub(r'(href|src)\s*=\s*["\']\s*javascript:[^"\']*["\']', '', html, flags=re.IGNORECASE)
    return html


def _html_to_plain_text(html):
    """Convert the rich-text description to plain text for clients that can't render HTML
    (e.g. the citizen mobile app)."""
    if not html:
        return html
    text = re.sub(r'<(br|/p|/div|/li)\s*/?>', '\n', html, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', '', text)
    text = text.replace('&nbsp;', ' ').replace('&amp;', '&').replace('&lt;', '<').replace('&gt;', '>').replace('&quot;', '"').replace('&#39;', "'")
    return '\n'.join(line.strip() for line in text.strip().splitlines() if line.strip())


def _alerts_allowed():
    return hasattr(current_user, 'role') and current_user.role in ('administrateur', 'policier', 'judiciaire')


@api_bp.route('/alerts/public', methods=['GET'])
def api_alerts_public_list():
    """Public, unauthenticated list of active alerts for the citizen mobile app.
    Strips internal/sensitive fields (officer username, vehicle owner names)."""
    alerts = Alert.query.order_by(Alert.starts_at.desc()).all()
    items = []
    for a in alerts:
        d = a.to_dict()
        if d['is_expired']:
            continue
        d.pop('created_by', None)
        d['vehicles'] = [{'license_plate': v['license_plate']} for v in d.get('vehicles', [])]
        # description_html keeps the rich formatting for the alert detail screen;
        # description stays plain text for list previews and native Share text.
        d['description_html'] = d.get('description')
        d['description'] = _html_to_plain_text(d.get('description'))
        items.append(d)
    # Pinned alerts show first; stable sort preserves the starts_at-desc order within each group.
    items.sort(key=lambda d: not d['is_pinned'])
    return jsonify(items)


@api_bp.route('/alerts/public/<int:alert_id>', methods=['GET'])
def api_alerts_public_detail(alert_id):
    """Public, unauthenticated fetch of a single alert by ID (used by push notification tap)."""
    a = Alert.query.get(alert_id)
    if not a:
        return jsonify({'error': 'Not found'}), 404
    d = a.to_dict()
    d.pop('created_by', None)
    d['vehicles'] = [{'license_plate': v['license_plate']} for v in d.get('vehicles', [])]
    d['description_html'] = d.get('description')
    d['description'] = _html_to_plain_text(d.get('description'))
    return jsonify(d)


@api_bp.route('/alerts/mobile', methods=['GET'])
@jwt_required()
def api_alerts_mobile_list():
    """Alerts for the police agent mobile app: only the types relevant to an officer on
    patrol (accident / vehicle search), with full vehicle details (plate, owner, track
    token) since this audience is internal — unlike the public citizen endpoint, which
    strips that info for privacy."""
    validation_error = validate_jwt_session()
    if validation_error:
        return validation_error

    alerts = Alert.query.filter(
        Alert.alert_type.in_(['accident', 'recherche_vehicule'])
    ).order_by(Alert.starts_at.desc()).all()

    items = []
    for a in alerts:
        d = a.to_dict()
        if d['is_expired']:
            continue
        d.pop('created_by', None)
        d['vehicles'] = [
            {'id': v.id, 'license_plate': v.license_plate, 'owner_name': v.owner_name, 'track_token': v.track_token}
            for v in a.vehicles
        ]
        # description_html keeps the rich formatting for the detail screen;
        # description stays plain text for list previews.
        d['description_html'] = d.get('description')
        d['description'] = _html_to_plain_text(d.get('description'))
        items.append(d)
    return jsonify(items)


@api_bp.route('/alerts', methods=['GET'])
@login_required
def api_alerts_list():
    if not _alerts_allowed():
        return jsonify({'error': 'Accès refusé'}), 403

    country = request.args.get('country', type=str)
    status_filter = request.args.get('status', type=str)  # 'active' | 'expired' | None (=all)

    query = Alert.query
    # 'National' alerts are always visible regardless of island restriction
    if country and current_user.role == 'administrateur':
        query = query.filter(db.or_(Alert.island == country, Alert.island == Alert.NATIONAL))
    elif current_user.role in ('judiciaire', 'policier') and current_user.country:
        query = query.filter(db.or_(Alert.island == current_user.country, Alert.island == Alert.NATIONAL))
    alerts = query.order_by(Alert.starts_at.desc()).all()

    items = [a.to_dict() for a in alerts]
    if status_filter == 'active':
        items = [a for a in items if not a['is_expired']]
    elif status_filter == 'expired':
        items = [a for a in items if a['is_expired']]

    return jsonify(items)


def _parse_alert_fields(data, current_user):
    """Validate and parse alert fields shared by create/edit.
    Returns (fields_dict, vehicles_list, error_response_or_None)."""
    title = (data.get('title') or '').strip()
    alert_type = (data.get('alert_type') or '').strip()
    island = (data.get('island') or '').strip()
    zone = (data.get('zone') or '').strip() or None
    description = _sanitize_description_html((data.get('description') or '').strip()) or None
    custom_type_label = (data.get('custom_type_label') or '').strip() or None
    starts_at_raw = (data.get('starts_at') or '').strip()
    expires_at_raw = (data.get('expires_at') or '').strip()
    send_notification = str(data.get('send_notification', '')).lower() in ('1', 'true', 'on', 'yes')
    is_pinned = str(data.get('is_pinned', '')).lower() in ('1', 'true', 'on', 'yes')

    if hasattr(data, 'getlist'):
        vehicle_ids_raw = data.getlist('vehicle_ids')
        contact_phones_raw = data.getlist('contact_phones')
    else:
        vehicle_ids_raw = data.get('vehicle_ids') or []
        contact_phones_raw = data.get('contact_phones') or []
    try:
        vehicle_ids = [int(v) for v in vehicle_ids_raw if str(v).strip()]
    except (TypeError, ValueError):
        return None, None, (jsonify({'error': 'Identifiant de véhicule invalide'}), 400)
    contact_phones_list = [str(p).strip() for p in contact_phones_raw if str(p).strip()]

    if not title:
        return None, None, (jsonify({'error': 'Le titre est obligatoire'}), 400)
    if alert_type not in Alert.ALERT_TYPE_LABELS:
        return None, None, (jsonify({'error': "Type d'alerte invalide"}), 400)
    if island not in Alert.ISLAND_OPTIONS:
        return None, None, (jsonify({'error': 'Île invalide'}), 400)
    if alert_type == 'autre' and not custom_type_label:
        return None, None, (jsonify({'error': 'Veuillez préciser le type d\'alerte'}), 400)
    if alert_type in Alert.ZONE_TYPES and not zone:
        return None, None, (jsonify({'error': 'Veuillez préciser la zone'}), 400)
    if alert_type in Alert.VEHICLE_LINK_TYPES and not vehicle_ids:
        return None, None, (jsonify({'error': 'Veuillez sélectionner au moins un véhicule'}), 400)
    if alert_type == 'recherche_vehicule' and not contact_phones_list:
        return None, None, (jsonify({'error': 'Veuillez indiquer au moins un numéro à contacter'}), 400)

    vehicles = []
    if vehicle_ids:
        vehicles = Vehicle.query.filter(Vehicle.id.in_(vehicle_ids)).all()
        if len(vehicles) != len(set(vehicle_ids)):
            return None, None, (jsonify({'error': 'Un ou plusieurs véhicules sont introuvables'}), 400)

    try:
        starts_at = datetime.strptime(starts_at_raw, '%Y-%m-%dT%H:%M')
    except (TypeError, ValueError):
        return None, None, (jsonify({'error': 'Date de début invalide'}), 400)
    expires_at = None
    if expires_at_raw:
        try:
            expires_at = datetime.strptime(expires_at_raw, '%Y-%m-%dT%H:%M')
        except (TypeError, ValueError):
            return None, None, (jsonify({'error': 'Date de fin invalide'}), 400)
        if expires_at <= starts_at:
            return None, None, (jsonify({'error': 'La date de fin doit être après la date de début'}), 400)

    # Island-restricted users (policier/judiciaire) can only manage alerts for their own island or National
    if current_user.role in ('policier', 'judiciaire') and current_user.country \
            and island not in (current_user.country, Alert.NATIONAL):
        return None, None, (jsonify({'error': 'Accès refusé à cette île'}), 403)

    fields = dict(
        title=title,
        alert_type=alert_type,
        custom_type_label=custom_type_label if alert_type == 'autre' else None,
        island=island,
        zone=zone if alert_type in Alert.ZONE_TYPES else None,
        description=description,
        contact_phones=','.join(contact_phones_list) if alert_type == 'recherche_vehicule' and contact_phones_list else None,
        send_notification=send_notification,
        is_pinned=is_pinned,
        starts_at=starts_at,
        expires_at=expires_at,
    )
    return fields, (vehicles if alert_type in Alert.VEHICLE_LINK_TYPES else []), None


def _save_alert_photos(alert, photo_files, primary_index=None):
    """Save uploaded photo files for an alert. Returns (saved_photos, None) on success,
    or (None, (response, status)) on failure. If primary_index is given (relative to
    these new files), mark that one primary and unset any previous primary."""
    from app.cloudinary_utils import is_cloudinary_enabled, upload_file as cloud_upload
    saved = []
    for idx, photo_file in enumerate(photo_files):
        if not photo_file or not photo_file.filename:
            continue
        if not photo_file.content_type.startswith('image/'):
            return None, (jsonify({'error': 'Seules les images sont autorisées pour les photos'}), 400)
        if is_cloudinary_enabled():
            filename = cloud_upload(photo_file, 'alert_photos')
        else:
            upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'alert_photos')
            os.makedirs(upload_dir, exist_ok=True)
            ext = secure_filename(photo_file.filename).rsplit('.', 1)[-1] if '.' in photo_file.filename else 'jpg'
            filename = f"{uuid.uuid4()}.{ext}"
            photo_file.save(os.path.join(upload_dir, filename))
        is_primary = primary_index is not None and idx == primary_index
        if is_primary:
            for p in alert.photos:
                p.is_primary = False
        photo = AlertPhoto(alert_id=alert.id, filename=filename, is_primary=is_primary)
        db.session.add(photo)
        saved.append(photo)
    return saved, None


@api_bp.route('/alerts', methods=['POST'])
@login_required
def api_alerts_create():
    if not _alerts_allowed():
        return jsonify({'error': 'Accès refusé'}), 403

    data = request.form if request.content_type and 'multipart/form-data' in request.content_type else (request.get_json(silent=True) or {})

    fields, vehicles, error = _parse_alert_fields(data, current_user)
    if error:
        return error

    alert = Alert(created_by=getattr(current_user, 'username', None), **fields)
    alert.vehicles = vehicles
    db.session.add(alert)
    db.session.flush()  # assign alert.id before attaching photos

    try:
        primary_index = int(data.get('primary_index', 0))
    except (TypeError, ValueError):
        primary_index = 0

    photo_files = request.files.getlist('photos')
    _, photo_error = _save_alert_photos(alert, photo_files, primary_index=primary_index)
    if photo_error:
        db.session.rollback()
        return photo_error

    db.session.commit()

    if alert.send_notification:
        send_async(send_alert_broadcast_notification, ref(alert))

    return jsonify(alert.to_dict()), 201


@api_bp.route('/alerts/<int:alert_id>', methods=['PUT'])
@login_required
def api_alerts_update(alert_id):
    if not _alerts_allowed():
        return jsonify({'error': 'Accès refusé'}), 403

    alert = Alert.query.get_or_404(alert_id)
    if current_user.role in ('policier', 'judiciaire') and current_user.country \
            and alert.island not in (current_user.country, Alert.NATIONAL):
        return jsonify({'error': 'Accès refusé à cette île'}), 403

    data = request.form if request.content_type and 'multipart/form-data' in request.content_type else (request.get_json(silent=True) or {})

    fields, vehicles, error = _parse_alert_fields(data, current_user)
    if error:
        return error

    for key, value in fields.items():
        setattr(alert, key, value)
    alert.vehicles = vehicles

    # The chosen primary can be an EXISTING photo (primary_photo_id) or one of the
    # newly uploaded files (primary_index, relative to the "photos" files in this request).
    primary_photo_id = data.get('primary_photo_id')
    primary_index = None
    if not primary_photo_id:
        try:
            raw_idx = data.get('primary_index')
            if raw_idx is not None and raw_idx != '':
                primary_index = int(raw_idx)
        except (TypeError, ValueError):
            primary_index = None

    photo_files = request.files.getlist('photos')
    new_photos, photo_error = _save_alert_photos(alert, photo_files, primary_index=primary_index)
    if photo_error:
        return photo_error

    if primary_photo_id:
        try:
            primary_photo_id = int(primary_photo_id)
            for p in alert.photos:
                p.is_primary = (p.id == primary_photo_id)
        except (TypeError, ValueError):
            pass
    elif new_photos and not any(p.is_primary for p in alert.photos):
        new_photos[0].is_primary = True

    db.session.commit()
    return jsonify(alert.to_dict())


@api_bp.route('/alerts/<int:alert_id>/photos/<int:photo_id>', methods=['DELETE'])
@login_required
def api_alerts_delete_photo(alert_id, photo_id):
    if not _alerts_allowed():
        return jsonify({'error': 'Accès refusé'}), 403

    alert = Alert.query.get_or_404(alert_id)
    if current_user.role in ('policier', 'judiciaire') and current_user.country \
            and alert.island not in (current_user.country, Alert.NATIONAL):
        return jsonify({'error': 'Accès refusé à cette île'}), 403

    photo = AlertPhoto.query.filter_by(id=photo_id, alert_id=alert_id).first()
    if not photo:
        return jsonify({'error': 'Photo introuvable'}), 404

    from app.cloudinary_utils import delete_file as cloud_delete
    was_primary = photo.is_primary
    cloud_delete(photo.filename, local_folder='alert_photos')
    db.session.delete(photo)
    db.session.flush()
    if was_primary:
        remaining = alert.photos.order_by(AlertPhoto.id.asc()).first()
        if remaining:
            remaining.is_primary = True

    db.session.commit()
    return jsonify(alert.to_dict())


@api_bp.route('/alerts/<int:alert_id>', methods=['DELETE'])
@login_required
def api_alerts_delete(alert_id):
    if not _alerts_allowed():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.cloudinary_utils import delete_file as cloud_delete
    alert = Alert.query.get_or_404(alert_id)
    if current_user.role in ('policier', 'judiciaire') and current_user.country \
            and alert.island not in (current_user.country, Alert.NATIONAL):
        return jsonify({'error': 'Accès refusé à cette île'}), 403
    for photo in alert.photos:
        cloud_delete(photo.filename, local_folder='alert_photos')
    db.session.delete(alert)
    db.session.commit()
    return jsonify({'message': 'Alerte supprimée'})


@api_bp.route('/alerts/<int:alert_id>/expire', methods=['POST'])
@login_required
def api_alerts_mark_expired(alert_id):
    if not _alerts_allowed():
        return jsonify({'error': 'Accès refusé'}), 403
    alert = Alert.query.get_or_404(alert_id)
    if current_user.role in ('policier', 'judiciaire') and current_user.country \
            and alert.island not in (current_user.country, Alert.NATIONAL):
        return jsonify({'error': 'Accès refusé à cette île'}), 403
    alert.manually_expired = True
    db.session.commit()
    return jsonify(alert.to_dict())


@api_bp.route('/vehicles/search-drivers', methods=['GET'])
@login_required
def api_search_drivers():
    """Search vehicles by plate/details and return their assigned driver licenses."""
    if not (current_user.is_admin or current_user.role == 'policier'):
        return jsonify({'error': 'Accès refusé'}), 403

    license_plate = (request.args.get('license_plate') or '').strip()
    vehicle_type  = (request.args.get('vehicle_type')  or '').strip()
    make          = (request.args.get('make')          or '').strip()
    model         = (request.args.get('model')         or '').strip()
    color         = (request.args.get('color')         or '').strip()
    usage_type    = (request.args.get('usage_type')    or '').strip()
    work_zone     = (request.args.get('work_zone')     or '').strip()

    try:
        page     = max(1, int(request.args.get('page', 1)))
        per_page = min(50, max(1, int(request.args.get('per_page', 50))))
    except (ValueError, TypeError):
        page, per_page = 1, 50

    vehicle_types = [v for v in vehicle_type.split(',') if v] if vehicle_type else []
    usage_types   = [v for v in usage_type.split(',')   if v] if usage_type   else []

    if not any([license_plate, vehicle_types, make, model, color, usage_types, work_zone]):
        return jsonify({'error': 'Au moins un critère de recherche est requis'}), 400

    q = Vehicle.query.filter(Vehicle.qr_pending_approval == False)
    if license_plate:
        q = q.filter(Vehicle.license_plate.ilike(f'%{license_plate}%'))
    if vehicle_types:
        q = q.filter(Vehicle.vehicle_type.in_(vehicle_types))
    if make:
        q = q.filter(Vehicle.make.ilike(f'%{make}%'))
    if model:
        q = q.filter(Vehicle.model.ilike(f'%{model}%'))
    if color:
        q = q.filter(Vehicle.color.ilike(f'%{color}%'))
    if usage_types:
        q = q.filter(Vehicle.usage_type.in_(usage_types))
    if work_zone:
        q = q.filter(Vehicle.work_zone.ilike(f'%{work_zone}%'))

    total      = q.count()
    pagination = q.offset((page - 1) * per_page).limit(per_page).all()

    vehicle_ids = [v.id for v in pagination]

    # Fetch all assignments for this page's vehicles in one query
    assignments_all = VehicleInsuranceAssignment.query.filter(
        VehicleInsuranceAssignment.vehicle_id.in_(vehicle_ids)
    ).all()

    # Group license numbers by vehicle_id
    license_nums_by_vehicle = {vid: [] for vid in vehicle_ids}
    for asgn in assignments_all:
        if asgn.driver_license_numbers:
            try:
                nums = json.loads(asgn.driver_license_numbers)
                if isinstance(nums, list):
                    license_nums_by_vehicle[asgn.vehicle_id].extend(nums)
            except (ValueError, TypeError):
                pass

    # Collect all unique license numbers across the page
    all_nums = list(dict.fromkeys(
        n for nums in license_nums_by_vehicle.values() for n in nums
    ))

    # Fetch all licenses in one query
    licenses_map = {}
    if all_nums:
        found = DriverLicense.query.filter(DriverLicense.license_number.in_(all_nums)).all()
        for lic in found:
            d = lic.to_dict()
            licenses_map[lic.license_number] = d

    results = []
    for vehicle in pagination:
        nums = list(dict.fromkeys(license_nums_by_vehicle[vehicle.id]))
        licenses = []
        for num in nums:
            if num in licenses_map:
                licenses.append(licenses_map[num])
            else:
                licenses.append({'license_number': num, 'not_found': True})

        results.append({
            'vehicle': {
                'id': vehicle.id,
                'license_plate': vehicle.license_plate,
                'vehicle_type': vehicle.vehicle_type,
                'make': vehicle.make or '',
                'model': vehicle.model or '',
                'color': vehicle.color or '',
                'usage_type': vehicle.usage_type or '',
                'owner_name': vehicle.owner_name or '',
                'status': vehicle.status or 'active',
            },
            'licenses': licenses,
        })

    return jsonify({
        'results': results,
        'total': total,
        'page': page,
        'per_page': per_page,
        'has_more': (page * per_page) < total,
    })


# ─────────────────────────────────────────────
#  DGRTR — Comptes
# ─────────────────────────────────────────────

@api_bp.route('/dgrtr-users', methods=['GET'])
@login_required
def list_dgrtr_users():
    if not _is_license_admin():
        return jsonify({'error': 'Accès refusé'}), 403
    users = User.query.filter_by(role='dgrtr').order_by(User.full_name).all()
    return jsonify([{
        'id': u.id,
        'username': u.username,
        'full_name': u.full_name or '',
        'country': u.country or '',
        'dgrtr_type': u.dgrtr_type or '',
        'is_active': u.is_active,
        'created_at': u.created_at.strftime('%d/%m/%Y') if u.created_at else '',
    } for u in users])


# ─────────────────────────────────────────────
#  DGRTR — Auto-écoles (DG, DT, DR)
# ─────────────────────────────────────────────

def _is_auto_ecole_manager():
    return getattr(current_user, 'role', None) == 'administrateur' or (
        getattr(current_user, 'role', '') == 'dgrtr'
        and getattr(current_user, 'dgrtr_type', None) in ('directeur_general', 'directeur_technique', 'directeur_regional')
    )


def _can_manage_auto_ecole(auto_ecole_id):
    """DGRTR staff can manage any auto-école; an AutoEcoleAccount can only
    manage its own (vehicules, documents, candidats...) — never another one's,
    and never the core identity/conformité fields (that stays DGRTR-only)."""
    from app.models import AutoEcoleAccount
    if isinstance(current_user, AutoEcoleAccount):
        return current_user.is_active and current_user.auto_ecole_id == auto_ecole_id
    return _is_auto_ecole_manager()


@api_bp.route('/auto-ecoles/check-vehicle', methods=['GET'])
@login_required
def check_vehicle_for_auto_ecole():
    """Vérifie qu'une immatriculation existe bien dans le système, avant de
    l'ajouter à la liste des véhicules d'une auto-école."""
    from app.models import AutoEcoleAccount
    if not (_is_auto_ecole_manager() or isinstance(current_user, AutoEcoleAccount)):
        return jsonify({'error': 'Accès refusé'}), 403
    plate = (request.args.get('plate') or '').strip()
    if not plate:
        return jsonify({'exists': False})
    v = Vehicle.query.filter(Vehicle.license_plate.ilike(plate)).first()
    if not v:
        return jsonify({'exists': False})
    return jsonify({'exists': True, 'license_plate': v.license_plate, 'owner_name': v.owner_name or ''})


def _parse_date_or_none(value):
    if not value:
        return None
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except (ValueError, TypeError):
        return None


def _fetch_photo_bytes(stored_value, local_folder):
    """Raw bytes for a stored photo (Cloudinary URL or local filename under
    UPLOAD_FOLDER/<local_folder>), for embedding into a generated PDF. None if
    missing or unreachable."""
    if not stored_value:
        return None
    try:
        if stored_value.startswith('https://'):
            import urllib.request
            with urllib.request.urlopen(stored_value, timeout=8) as resp:
                return resp.read()
        local_path = os.path.join(current_app.config['UPLOAD_FOLDER'], local_folder, stored_value)
        with open(local_path, 'rb') as f:
            return f.read()
    except Exception:
        return None


@api_bp.route('/auto-ecoles', methods=['GET'])
@login_required
def list_auto_ecoles():
    """Liste des auto-écoles — un directeur_regional ne voit que celles de son île,
    DT/DG/admin voient toutes les îles. Un employé DGRTR y a aussi accès en lecture
    seule (sans droits de gestion) : il en a besoin pour choisir l'auto-école lors
    de la création d'un nouveau dossier de permis."""
    is_employe = getattr(current_user, 'role', '') == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'employe'
    if not (_is_auto_ecole_manager() or is_employe):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcole
    query = AutoEcole.query
    q = (request.args.get('q') or '').strip()
    if q:
        query = query.filter(AutoEcole.name.ilike(f'%{q}%'))
    user_country = getattr(current_user, 'country', None)
    if getattr(current_user, 'role', '') == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional' and user_country:
        query = query.filter(AutoEcole.island == user_country)
    else:
        # The global island filter in base.html (admin-only) injects ?country=
        # into every /api/ fetch — this is what actually makes it apply here.
        country_filter = (request.args.get('country') or '').strip()
        if country_filter:
            query = query.filter(AutoEcole.island == country_filter)
    items = query.order_by(AutoEcole.name.asc()).all()
    return jsonify([a.to_dict() for a in items])


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>', methods=['GET'])
@login_required
def get_auto_ecole(auto_ecole_id):
    if not _can_manage_auto_ecole(auto_ecole_id):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcole
    ae = AutoEcole.query.get_or_404(auto_ecole_id)
    return jsonify(ae.to_dict())


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>/dossiers', methods=['GET'])
@login_required
def list_auto_ecole_dossiers(auto_ecole_id):
    """Liste légère des candidats (dossiers 'nouveau permis') rattachés à une auto-école,
    pour la page de détail."""
    if not _can_manage_auto_ecole(auto_ecole_id):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcole, LicenseDossier
    ae = AutoEcole.query.get_or_404(auto_ecole_id)
    dossiers = ae.dossiers.order_by(LicenseDossier.created_at.desc()).all()

    def _exam_attempt_dict(d):
        a = d.exam_last_attempt
        if not a or not a.submitted_at:
            return None
        return {
            'score': a.score, 'total_questions': a.total_questions, 'passed': a.passed,
            'submitted_at': a.submitted_at.strftime('%d/%m/%Y'),
        }

    return jsonify([{
        'id': d.id,
        'dossier_number': d.dossier_number or '',
        'nom': d.nom or '',
        'prenom': d.prenom or '',
        'status': d.status,
        'license_number': d.license.license_number if d.license else (d.license_number_proposed or ''),
        'created_at': d.created_at.strftime('%d/%m/%Y') if d.created_at else '',
        'completed_at': (d.step6_validated_at or d.step5_validated_at).strftime('%d/%m/%Y') if (d.step6_validated_at or d.step5_validated_at) else '',
        'exam_passed': d.exam_passed,
        'exam_last_attempt': _exam_attempt_dict(d),
    } for d in dossiers])


@api_bp.route('/auto-ecoles', methods=['POST'])
@login_required
def create_auto_ecole():
    if not _is_auto_ecole_manager():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcole
    data = request.get_json() or {}
    name = (data.get('name') or '').strip()
    agrement_number = (data.get('agrement_number') or '').strip()
    island = (data.get('island') or '').strip()
    address = (data.get('address') or '').strip()
    phone = (data.get('phone') or '').strip()
    manager_name = (data.get('manager_name') or '').strip()
    email = (data.get('email') or '').strip()
    agrement_date = _parse_date_or_none(data.get('agrement_date'))
    instructors_count = data.get('instructors_count')
    try:
        instructors_count = int(instructors_count) if instructors_count not in (None, '') else None
    except (ValueError, TypeError):
        instructors_count = None

    if not name:
        return jsonify({'error': "Le nom de l'auto-école est requis."}), 400
    if AutoEcole.query.filter(AutoEcole.name.ilike(name)).first():
        return jsonify({'error': 'Une auto-école avec ce nom existe déjà.'}), 400
    # Le reste (agrément, île, véhicules) n'est plus obligatoire pour créer
    # l'auto-école — un dossier incomplet est juste marqué non conforme au lieu
    # d'être bloqué, pour que l'enregistrement initial ne traîne pas en attendant
    # chaque pièce.
    if agrement_number and AutoEcole.query.filter(AutoEcole.agrement_number.ilike(agrement_number)).first():
        return jsonify({'error': 'Une auto-école avec ce numéro d\'agrément existe déjà.'}), 400

    plates = [(p or '').strip().upper() for p in (data.get('vehicules') or []) if (p or '').strip()]
    missing = [p for p in plates if not Vehicle.query.filter(Vehicle.license_plate.ilike(p)).first()]
    if missing:
        return jsonify({'error': "Véhicule(s) introuvable(s) dans le système : " + ', '.join(missing)}), 400

    # Un directeur_regional ne peut créer que pour sa propre île.
    if getattr(current_user, 'role', '') == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional':
        island = getattr(current_user, 'country', None) or island

    is_complete = bool(agrement_number and island and plates)

    ae = AutoEcole(
        name=name,
        agrement_number=agrement_number or None,
        agrement_date=agrement_date,
        manager_name=manager_name or None,
        email=email or None,
        instructors_count=instructors_count,
        island=island or None,
        address=address or None,
        phone=phone or None,
        is_conforme=bool(data.get('is_conforme')) if is_complete else False,
        created_by=current_user.username,
    )
    db.session.add(ae)
    db.session.flush()

    from app.models import AutoEcoleVehicule
    for plate in plates:
        db.session.add(AutoEcoleVehicule(auto_ecole_id=ae.id, license_plate=plate))

    db.session.commit()
    return jsonify(ae.to_dict()), 201


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>', methods=['PUT'])
@login_required
def update_auto_ecole(auto_ecole_id):
    if not _is_auto_ecole_manager():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcole
    ae = AutoEcole.query.get_or_404(auto_ecole_id)
    data = request.get_json() or {}
    name = (data.get('name') or '').strip()
    agrement_number = (data.get('agrement_number') or '').strip()
    if not name:
        return jsonify({'error': "Le nom de l'auto-école est requis."}), 400
    island = (data.get('island') or '').strip()
    # Agrément, île et véhicules restent optionnels ici aussi (voir create_auto_ecole) —
    # un dossier incomplet est simplement non conforme plutôt que bloqué.

    existing = AutoEcole.query.filter(AutoEcole.name.ilike(name), AutoEcole.id != auto_ecole_id).first()
    if existing:
        return jsonify({'error': 'Une auto-école avec ce nom existe déjà.'}), 400

    if agrement_number:
        existing_num = AutoEcole.query.filter(
            AutoEcole.agrement_number.ilike(agrement_number), AutoEcole.id != auto_ecole_id
        ).first()
        if existing_num:
            return jsonify({'error': 'Une auto-école avec ce numéro d\'agrément existe déjà.'}), 400

    instructors_count = data.get('instructors_count')
    try:
        instructors_count = int(instructors_count) if instructors_count not in (None, '') else None
    except (ValueError, TypeError):
        instructors_count = None

    is_complete = bool(agrement_number and island and ae.vehicules.count() > 0)

    ae.name = name
    ae.agrement_number = agrement_number or None
    ae.island = island or None
    ae.address = (data.get('address') or '').strip() or None
    ae.phone = (data.get('phone') or '').strip() or None
    ae.manager_name = (data.get('manager_name') or '').strip() or None
    ae.email = (data.get('email') or '').strip() or None
    ae.agrement_date = _parse_date_or_none(data.get('agrement_date'))
    ae.instructors_count = instructors_count
    ae.is_conforme = bool(data.get('is_conforme')) if is_complete else False
    db.session.commit()
    return jsonify(ae.to_dict())


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>/toggle-active', methods=['POST'])
@login_required
def toggle_auto_ecole_active(auto_ecole_id):
    if not _is_auto_ecole_manager():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcole
    ae = AutoEcole.query.get_or_404(auto_ecole_id)
    ae.is_active = not ae.is_active
    db.session.commit()
    return jsonify(ae.to_dict())


def _can_delete_auto_ecole():
    return current_user.role == 'administrateur' or (
        getattr(current_user, 'role', '') == 'dgrtr'
        and getattr(current_user, 'dgrtr_type', None) == 'directeur_general'
    )


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>', methods=['DELETE'])
@login_required
def delete_auto_ecole(auto_ecole_id):
    """Suppression d'une auto-école — réservée au DG (et admin). Bloquée si des
    candidats (dossiers permis) y sont encore rattachés."""
    if not _can_delete_auto_ecole():
        return jsonify({'error': 'Accès refusé — seul le Directeur Général peut supprimer une auto-école.'}), 403
    from app.models import AutoEcole, AutoEcoleVehicule
    ae = AutoEcole.query.get_or_404(auto_ecole_id)
    if ae.dossiers.count() > 0:
        return jsonify({'error': 'Impossible de supprimer : des candidats sont rattachés à cette auto-école.'}), 400
    AutoEcoleVehicule.query.filter_by(auto_ecole_id=ae.id).delete()
    db.session.delete(ae)
    db.session.commit()
    return jsonify({'success': True})


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>/vehicules', methods=['POST'])
@login_required
def add_auto_ecole_vehicule(auto_ecole_id):
    if not _can_manage_auto_ecole(auto_ecole_id):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcole, AutoEcoleVehicule
    ae = AutoEcole.query.get_or_404(auto_ecole_id)
    data = request.get_json() or {}
    plate = (data.get('license_plate') or '').strip().upper()
    if not plate:
        return jsonify({'error': "L'immatriculation est requise."}), 400
    if not Vehicle.query.filter(Vehicle.license_plate.ilike(plate)).first():
        return jsonify({'error': f"Aucun véhicule avec l'immatriculation '{plate}' n'existe dans le système."}), 400
    if AutoEcoleVehicule.query.filter_by(auto_ecole_id=ae.id, license_plate=plate).first():
        return jsonify({'error': 'Ce véhicule est déjà enregistré pour cette auto-école.'}), 400
    v = AutoEcoleVehicule(auto_ecole_id=ae.id, license_plate=plate)
    db.session.add(v)
    db.session.commit()
    return jsonify(ae.to_dict()), 201


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>/vehicules/<int:vehicule_id>', methods=['DELETE'])
@login_required
def delete_auto_ecole_vehicule(auto_ecole_id, vehicule_id):
    if not _can_manage_auto_ecole(auto_ecole_id):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcole, AutoEcoleVehicule
    ae = AutoEcole.query.get_or_404(auto_ecole_id)
    v = AutoEcoleVehicule.query.filter_by(id=vehicule_id, auto_ecole_id=ae.id).first_or_404()
    db.session.delete(v)
    db.session.commit()
    return jsonify(ae.to_dict())


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>/documents', methods=['GET'])
@login_required
def list_auto_ecole_documents(auto_ecole_id):
    if not _can_manage_auto_ecole(auto_ecole_id):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcole, AutoEcoleDocument
    ae = AutoEcole.query.get_or_404(auto_ecole_id)
    docs = ae.documents.order_by(AutoEcoleDocument.uploaded_at.desc()).all()
    return jsonify([d.to_dict() for d in docs])


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>/documents', methods=['POST'])
@login_required
def upload_auto_ecole_document(auto_ecole_id):
    if not _can_manage_auto_ecole(auto_ecole_id):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcole, AutoEcoleDocument, AUTO_ECOLE_DOC_TYPES

    ae = AutoEcole.query.get_or_404(auto_ecole_id)
    doc_type = (request.form.get('doc_type') or '').strip()
    if doc_type not in dict(AUTO_ECOLE_DOC_TYPES):
        return jsonify({'error': 'Type de document invalide.'}), 400
    label = (request.form.get('label') or '').strip()

    file = request.files.get('file')
    if not file or not file.filename:
        return jsonify({'error': 'Aucun fichier fourni.'}), 400
    ext = os.path.splitext(secure_filename(file.filename))[1].lower()
    if ext not in {'.jpg', '.jpeg', '.png', '.webp'}:
        return jsonify({'error': 'Format image non autorisé (jpg, png, webp)'}), 400

    resized, resize_error = _resize_exam_image(file)
    if resize_error:
        return jsonify({'error': resize_error}), 400

    from app.cloudinary_utils import is_cloudinary_enabled, upload_file as cloud_upload
    if is_cloudinary_enabled():
        filename = cloud_upload(resized, 'auto_ecole_documents')
    else:
        upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'auto_ecole_documents')
        os.makedirs(upload_dir, exist_ok=True)
        filename = f'{uuid.uuid4().hex}.jpg'
        with open(os.path.join(upload_dir, filename), 'wb') as f:
            f.write(resized.getvalue())

    doc = AutoEcoleDocument(
        auto_ecole_id=ae.id,
        doc_type=doc_type,
        label=label or None,
        filename=filename,
        uploaded_by=current_user.username,
    )
    db.session.add(doc)
    db.session.commit()
    return jsonify(doc.to_dict()), 201


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>/documents/<int:doc_id>', methods=['DELETE'])
@login_required
def delete_auto_ecole_document(auto_ecole_id, doc_id):
    if not _can_manage_auto_ecole(auto_ecole_id):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcoleDocument
    doc = AutoEcoleDocument.query.filter_by(id=doc_id, auto_ecole_id=auto_ecole_id).first_or_404()
    from app.cloudinary_utils import delete_file as cloud_delete
    cloud_delete(doc.filename, local_folder='auto_ecole_documents')
    db.session.delete(doc)
    db.session.commit()
    return jsonify({'ok': True})


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>/documents/validate', methods=['POST'])
@login_required
def validate_auto_ecole_documents(auto_ecole_id):
    """Le DG/DT/DR valide (ou invalide) les documents d'une auto-école. Tant que ce
    n'est pas validé, l'auto-école n'a accès qu'à ses pages Documents et Examen —
    voir _require_auto_ecole_account dans routes.py."""
    if not _is_auto_ecole_manager():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcole
    ae = AutoEcole.query.get_or_404(auto_ecole_id)
    data = request.get_json() or {}
    validated = bool(data.get('validated'))
    ae.documents_validated = validated
    ae.documents_validated_at = now_comoros() if validated else None
    ae.documents_validated_by = current_user.username if validated else None
    db.session.commit()
    return jsonify(ae.to_dict())


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>/account', methods=['POST'])
@login_required
def create_auto_ecole_account(auto_ecole_id):
    """Crée les identifiants de connexion d'une auto-école — seulement possible
    si elle est conforme (voir AutoEcole.is_conforme)."""
    if not _is_auto_ecole_manager():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcole, AutoEcoleAccount

    ae = AutoEcole.query.get_or_404(auto_ecole_id)
    if not ae.is_conforme:
        return jsonify({'error': "L'auto-école doit être conforme pour avoir un compte."}), 400
    if ae.account:
        return jsonify({'error': 'Cette auto-école a déjà un compte.'}), 400

    data = request.get_json() or {}
    username = (data.get('username') or '').strip()
    password = (data.get('password') or '').strip()
    if not username or not password:
        return jsonify({'error': "Nom d'utilisateur et mot de passe requis."}), 400
    if len(password) < 6:
        return jsonify({'error': 'Le mot de passe doit faire au moins 6 caractères.'}), 400
    if AutoEcoleAccount.query.filter_by(username=username).first():
        return jsonify({'error': "Ce nom d'utilisateur est déjà pris."}), 400

    account = AutoEcoleAccount(auto_ecole_id=ae.id, username=username, created_by=current_user.username)
    account.set_password(password)
    db.session.add(account)
    db.session.commit()
    return jsonify(account.to_dict()), 201


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>/account', methods=['PUT'])
@login_required
def update_auto_ecole_account(auto_ecole_id):
    """Réinitialiser le mot de passe et/ou activer/désactiver le compte."""
    if not _is_auto_ecole_manager():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcole

    ae = AutoEcole.query.get_or_404(auto_ecole_id)
    if not ae.account:
        return jsonify({'error': "Cette auto-école n'a pas de compte."}), 404

    data = request.get_json() or {}
    if 'password' in data and (data.get('password') or '').strip():
        password = data['password'].strip()
        if len(password) < 6:
            return jsonify({'error': 'Le mot de passe doit faire au moins 6 caractères.'}), 400
        ae.account.set_password(password)
    if 'is_active' in data:
        ae.account.is_active = bool(data['is_active'])

    db.session.commit()
    return jsonify(ae.account.to_dict())


@api_bp.route('/auto-ecoles/me', methods=['GET'])
@login_required
def get_own_auto_ecole():
    """L'auto-école connectée consulte sa propre fiche — pour son dashboard."""
    from app.models import AutoEcoleAccount
    if not isinstance(current_user, AutoEcoleAccount):
        return jsonify({'error': 'Accès refusé'}), 403
    return jsonify(current_user.auto_ecole.to_dict())


@api_bp.route('/auto-ecoles/me/password', methods=['PUT'])
@login_required
def change_own_auto_ecole_password():
    """Self-service password change — requires the current password, unlike
    the admin reset above."""
    from app.models import AutoEcoleAccount
    if not isinstance(current_user, AutoEcoleAccount):
        return jsonify({'error': 'Accès refusé'}), 403

    data = request.get_json() or {}
    current_password = (data.get('current_password') or '').strip()
    new_password = (data.get('new_password') or '').strip()
    if not current_user.check_password(current_password):
        return jsonify({'error': 'Mot de passe actuel incorrect.'}), 400
    if len(new_password) < 6:
        return jsonify({'error': 'Le nouveau mot de passe doit faire au moins 6 caractères.'}), 400

    current_user.set_password(new_password)
    db.session.commit()
    return jsonify({'ok': True})


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>/preinscriptions', methods=['GET'])
@login_required
def list_auto_ecole_preinscriptions(auto_ecole_id):
    if not _can_manage_auto_ecole(auto_ecole_id):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcolePreinscription
    items = (AutoEcolePreinscription.query.filter_by(auto_ecole_id=auto_ecole_id)
             .order_by(AutoEcolePreinscription.created_at.desc()).all())
    return jsonify([p.to_dict() for p in items])


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>/preinscriptions', methods=['POST'])
@login_required
def create_auto_ecole_preinscription(auto_ecole_id):
    """Pré-inscription d'un candidat — juste les infos de base. Ne crée PAS de
    LicenseDossier : le DGRTR garde la main sur la création du vrai dossier et
    la vérification physique des documents (voir process_preinscription)."""
    if not _can_manage_auto_ecole(auto_ecole_id):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcole, AutoEcolePreinscription

    AutoEcole.query.get_or_404(auto_ecole_id)
    data = request.get_json() or {}
    nom = (data.get('nom') or '').strip()
    if not nom:
        return jsonify({'error': 'Le nom du candidat est requis.'}), 400

    p = AutoEcolePreinscription(
        auto_ecole_id=auto_ecole_id,
        nom=nom,
        prenom=(data.get('prenom') or '').strip() or None,
        nin=(data.get('nin') or '').strip() or None,
        telephone=(data.get('telephone') or '').strip() or None,
        notes=(data.get('notes') or '').strip() or None,
    )
    db.session.add(p)
    db.session.commit()
    return jsonify(p.to_dict()), 201


@api_bp.route('/auto-ecoles/<int:auto_ecole_id>/preinscriptions/<int:preinscription_id>', methods=['DELETE'])
@login_required
def delete_auto_ecole_preinscription(auto_ecole_id, preinscription_id):
    if not _can_manage_auto_ecole(auto_ecole_id):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcolePreinscription
    p = AutoEcolePreinscription.query.filter_by(id=preinscription_id, auto_ecole_id=auto_ecole_id).first_or_404()
    if p.status != 'pending':
        return jsonify({'error': 'Cette pré-inscription a déjà été traitée.'}), 400
    db.session.delete(p)
    db.session.commit()
    return jsonify({'ok': True})


@api_bp.route('/preinscriptions', methods=['GET'])
@login_required
def list_all_preinscriptions():
    """Vue DGRTR : toutes les pré-inscriptions en attente, toutes auto-écoles
    confondues (filtrées par île pour un directeur_regional, comme ailleurs)."""
    if not _is_auto_ecole_manager():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcolePreinscription, AutoEcole

    query = AutoEcolePreinscription.query.filter_by(status='pending')
    if getattr(current_user, 'role', '') == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional' and current_user.country:
        query = query.join(AutoEcole, AutoEcolePreinscription.auto_ecole_id == AutoEcole.id).filter(AutoEcole.island == current_user.country)
    items = query.order_by(AutoEcolePreinscription.created_at.asc()).all()
    return jsonify([p.to_dict() for p in items])


@api_bp.route('/preinscriptions/<int:preinscription_id>/process', methods=['POST'])
@login_required
def process_preinscription(preinscription_id):
    """Le DGRTR marque une pré-inscription comme traitée (dossier réel créé à
    la main ailleurs) ou rejetée — ceci ne crée pas le LicenseDossier lui-même."""
    if not _is_auto_ecole_manager():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import AutoEcolePreinscription

    p = AutoEcolePreinscription.query.get_or_404(preinscription_id)
    data = request.get_json() or {}
    new_status = (data.get('status') or '').strip()
    if new_status not in ('processed', 'rejected'):
        return jsonify({'error': "Statut invalide ('processed' ou 'rejected')."}), 400

    p.status = new_status
    p.processed_at = now_comoros()
    p.processed_by = current_user.username
    dossier_id = data.get('dossier_id')
    if dossier_id:
        p.resulting_dossier_id = int(dossier_id)
    db.session.commit()
    return jsonify(p.to_dict())


# ─────────────────────────────────────────────
#  DGRTR — Agences d'assurance (lecture seule)
#  Les agences et leurs comptes sont gérés depuis Smart Tech ; DGRTR n'a ici
#  qu'une vue d'ensemble + le détail des véhicules assurés par chacune.
# ─────────────────────────────────────────────

def _is_dgrtr_viewer():
    return current_user.is_admin or getattr(current_user, 'role', '') == 'dgrtr'


@api_bp.route('/dgrtr/insurances', methods=['GET'])
@login_required
def dgrtr_list_insurances():
    if not _is_dgrtr_viewer():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import InsuranceAccount

    query = Insurance.query
    # Un directeur_regional ne voit que les agences de sa propre île — même
    # logique que pour les auto-écoles et les dossiers permis.
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional' and current_user.country:
        query = query.filter(Insurance.island == current_user.country)

    companies = query.order_by(Insurance.company_name).all()
    account_ids_by_insurance = {}
    for ins in companies:
        account_ids_by_insurance[ins.id] = [a.id for a in ins.accounts]

    all_account_ids = [aid for ids in account_ids_by_insurance.values() for aid in ids]
    counts_by_account = {}
    if all_account_ids:
        rows = (db.session.query(VehicleInsuranceAssignment.insurance_account_id, db.func.count(VehicleInsuranceAssignment.id))
                .filter(VehicleInsuranceAssignment.insurance_account_id.in_(all_account_ids))
                .group_by(VehicleInsuranceAssignment.insurance_account_id).all())
        counts_by_account = dict(rows)

    result = []
    for ins in companies:
        data = ins.to_dict()
        data['accounts_count'] = len(account_ids_by_insurance[ins.id])
        data['vehicles_count'] = sum(counts_by_account.get(aid, 0) for aid in account_ids_by_insurance[ins.id])
        result.append(data)
    return jsonify(result)


@api_bp.route('/dgrtr/insurances/<int:insurance_id>', methods=['GET'])
@login_required
def dgrtr_get_insurance_detail(insurance_id):
    if not _is_dgrtr_viewer():
        return jsonify({'error': 'Accès refusé'}), 403

    ins = Insurance.query.get_or_404(insurance_id)
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_regional' and current_user.country:
        if ins.island and ins.island != current_user.country:
            return jsonify({'error': 'Accès refusé'}), 403

    accounts = ins.accounts
    account_ids = [a.id for a in accounts]
    assignments = (VehicleInsuranceAssignment.query
                   .filter(VehicleInsuranceAssignment.insurance_account_id.in_(account_ids))
                   .order_by(VehicleInsuranceAssignment.assigned_at.desc())
                   .all()) if account_ids else []

    accounts_by_id = {a.id: a for a in accounts}
    vehicle_ids = [a.vehicle_id for a in assignments]
    vehicles_by_id = {v.id: v for v in Vehicle.query.filter(Vehicle.id.in_(vehicle_ids)).all()} if vehicle_ids else {}

    vehicles = []
    for a in assignments:
        v = vehicles_by_id.get(a.vehicle_id)
        account = accounts_by_id.get(a.insurance_account_id)
        if not v:
            continue
        vehicles.append({
            'assignment_id': a.id,
            'vehicle_id': v.id,
            'license_plate': v.license_plate,
            'owner_name': v.owner_name,
            'vehicle_type': v.vehicle_type,
            'assigned_at': a.assigned_at.strftime('%d/%m/%Y') if a.assigned_at else '',
            'insurance_account_id': a.insurance_account_id,
            'has_attestation_template': bool(account and account.attestation_template),
        })

    data = ins.to_dict()
    data['accounts'] = [{
        'id': a.id,
        'username': a.username,
        'contact_person': a.contact_person or '',
        'contact_email': a.contact_email or '',
        'contact_phone': a.contact_phone or '',
        'is_active': a.is_active,
        'has_attestation_template': bool(a.attestation_template),
    } for a in accounts]
    data['vehicles'] = vehicles
    return jsonify(data)


# ─────────────────────────────────────────────
#  DGRTR — Examen théorique (banque de questions + paramètres)
#  Accessible uniquement au DG et au DT.
# ─────────────────────────────────────────────

def _is_dgrtr_exam_manager():
    return getattr(current_user, 'role', None) == 'administrateur' or (
        getattr(current_user, 'role', '') == 'dgrtr'
        and getattr(current_user, 'dgrtr_type', None) in ('directeur_general', 'directeur_technique', 'employe')
    )


def _can_manage_exam():
    from app.models import AutoEcoleAccount
    if isinstance(current_user, AutoEcoleAccount):
        return current_user.is_active and bool(current_user.auto_ecole and current_user.auto_ecole.is_conforme)
    return _is_dgrtr_exam_manager()


def _can_manage_exam_settings():
    """Seul le DG peut modifier les paramètres de l'examen (nombre de questions,
    date, durée, seuil de réussite) — le DT peut seulement les consulter."""
    return current_user.role == 'administrateur' or (
        getattr(current_user, 'role', '') == 'dgrtr'
        and getattr(current_user, 'dgrtr_type', None) == 'directeur_general'
    )


@api_bp.route('/exam/questions', methods=['GET'])
@login_required
def list_exam_questions():
    if not _can_manage_exam():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import ExamQuestion
    items = ExamQuestion.query.order_by(ExamQuestion.id.desc()).all()
    return jsonify([q.to_dict(include_correct=True) for q in items])


def _validate_exam_question_payload(data):
    from app.models import ExamQuestion
    errors = []
    question_text = (data.get('question_text') or '').strip()
    option_a = (data.get('option_a') or '').strip()
    option_b = (data.get('option_b') or '').strip()
    option_c = (data.get('option_c') or '').strip()
    option_d = (data.get('option_d') or '').strip()
    correct_option = (data.get('correct_option') or '').strip().lower()
    theme = (data.get('theme') or '').strip()
    if not question_text:
        errors.append("L'énoncé de la question est requis.")
    if not all([option_a, option_b, option_c, option_d]):
        errors.append('Les 4 réponses sont requises.')
    if correct_option not in ('a', 'b', 'c', 'd'):
        errors.append('La bonne réponse doit être sélectionnée.')
    if theme not in ExamQuestion.THEMES:
        errors.append('Le thème de la question doit être sélectionné.')
    return errors, {
        'question_text': question_text,
        'option_a': option_a, 'option_b': option_b,
        'option_c': option_c, 'option_d': option_d,
        'correct_option': correct_option,
        'theme': theme,
    }


def _resize_exam_image(file_storage, max_dimension=700, quality=72):
    """Redimensionne et recompresse une image uploadée (toujours réencodée en JPEG)
    pour éviter les photos de plusieurs Mo prises directement avec un téléphone."""
    from PIL import Image, ImageOps, UnidentifiedImageError
    import io as _io
    try:
        img = Image.open(file_storage)
        img = ImageOps.exif_transpose(img)
        if img.mode not in ('RGB', 'L'):
            img = img.convert('RGB')
        img.thumbnail((max_dimension, max_dimension), Image.LANCZOS)
        buf = _io.BytesIO()
        img.save(buf, format='JPEG', quality=quality, optimize=True)
        buf.seek(0)
        return buf, None
    except UnidentifiedImageError:
        return None, 'Fichier image invalide ou corrompu.'


def _process_exam_image(file_key, remove_key, current_filename):
    """Gère l'upload/suppression d'un champ image (question ou option) d'une
    question d'examen. Retourne (nouveau_nom_de_fichier_ou_None, erreur_ou_None)."""
    file = request.files.get(file_key)
    if file and file.filename:
        ext = os.path.splitext(secure_filename(file.filename))[1].lower()
        if ext not in {'.jpg', '.jpeg', '.png', '.webp'}:
            return current_filename, 'Format image non autorisé (jpg, png, webp)'

        resized, resize_error = _resize_exam_image(file)
        if resize_error:
            return current_filename, resize_error

        from app.cloudinary_utils import is_cloudinary_enabled, upload_file as cloud_upload, delete_file as cloud_delete
        if current_filename:
            cloud_delete(current_filename, local_folder='exam_questions')
        if is_cloudinary_enabled():
            return cloud_upload(resized, 'exam_questions'), None
        upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'exam_questions')
        os.makedirs(upload_dir, exist_ok=True)
        new_filename = f'{uuid.uuid4().hex}.jpg'
        with open(os.path.join(upload_dir, new_filename), 'wb') as f:
            f.write(resized.getvalue())
        return new_filename, None
    if request.form.get(remove_key) == '1' and current_filename:
        from app.cloudinary_utils import delete_file as cloud_delete
        cloud_delete(current_filename, local_folder='exam_questions')
        return None, None
    return current_filename, None


@api_bp.route('/exam/questions', methods=['POST'])
@login_required
def create_exam_question():
    if not _can_manage_exam():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import ExamQuestion, AutoEcoleAccount
    errors, fields = _validate_exam_question_payload(request.form)
    if errors:
        return jsonify({'error': ' '.join(errors)}), 400

    image_fields = {}
    for key, (file_key, remove_key) in {
        'image_filename': ('image', 'remove_image'),
        'option_a_image': ('image_a', 'remove_image_a'),
        'option_b_image': ('image_b', 'remove_image_b'),
        'option_c_image': ('image_c', 'remove_image_c'),
        'option_d_image': ('image_d', 'remove_image_d'),
    }.items():
        filename, error = _process_exam_image(file_key, remove_key, None)
        if error:
            return jsonify({'error': error}), 400
        image_fields[key] = filename

    is_auto_ecole = isinstance(current_user, AutoEcoleAccount)
    q = ExamQuestion(
        question_text=fields['question_text'],
        option_a=fields['option_a'], option_b=fields['option_b'],
        option_c=fields['option_c'], option_d=fields['option_d'],
        correct_option=fields['correct_option'],
        theme=fields['theme'],
        # A question submitted by an auto-école starts inactive — a DG/DT must
        # review and activate it (toggle-active) before it's live in the
        # official bank. DG/DT-created questions are unaffected (live as before).
        is_active=(not is_auto_ecole),
        created_by=(current_user.auto_ecole.name if is_auto_ecole else current_user.username),
        created_by_auto_ecole_id=(current_user.auto_ecole_id if is_auto_ecole else None),
        **image_fields,
    )
    db.session.add(q)
    db.session.commit()
    return jsonify(q.to_dict(include_correct=True)), 201


@api_bp.route('/exam/questions/<int:question_id>', methods=['PUT'])
@login_required
def update_exam_question(question_id):
    if not _can_manage_exam():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import ExamQuestion, AutoEcoleAccount
    q = ExamQuestion.query.get_or_404(question_id)
    errors, fields = _validate_exam_question_payload(request.form)
    if errors:
        return jsonify({'error': ' '.join(errors)}), 400

    for attr, (file_key, remove_key) in {
        'image_filename': ('image', 'remove_image'),
        'option_a_image': ('image_a', 'remove_image_a'),
        'option_b_image': ('image_b', 'remove_image_b'),
        'option_c_image': ('image_c', 'remove_image_c'),
        'option_d_image': ('image_d', 'remove_image_d'),
    }.items():
        filename, error = _process_exam_image(file_key, remove_key, getattr(q, attr))
        if error:
            return jsonify({'error': error}), 400
        setattr(q, attr, filename)

    q.question_text = fields['question_text']
    q.option_a = fields['option_a']
    q.option_b = fields['option_b']
    q.option_c = fields['option_c']
    q.option_d = fields['option_d']
    q.correct_option = fields['correct_option']
    q.theme = fields['theme']
    q.updated_at = now_comoros()

    is_auto_ecole = isinstance(current_user, AutoEcoleAccount)
    if is_auto_ecole:
        # Any edit by an auto-école — even to an already-live, DG/DT-authored
        # question — pulls it back out of the official bank pending review,
        # so a modified question is never silently live without a human check.
        q.is_active = False
        q.updated_by = current_user.auto_ecole.name
        q.updated_by_auto_ecole_id = current_user.auto_ecole_id
    else:
        q.updated_by = current_user.username
        q.updated_by_auto_ecole_id = None

    db.session.commit()
    return jsonify(q.to_dict(include_correct=True))


@api_bp.route('/exam/questions/<int:question_id>/toggle-active', methods=['POST'])
@login_required
def toggle_exam_question_active(question_id):
    # Activating/deactivating is the actual moderation approval step — stays
    # DG/DT/admin-only, never the auto-école that submitted the question.
    if not _is_dgrtr_exam_manager():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import ExamQuestion
    q = ExamQuestion.query.get_or_404(question_id)
    q.is_active = not q.is_active
    q.updated_at = now_comoros()
    q.updated_by = current_user.username
    q.updated_by_auto_ecole_id = None
    db.session.commit()
    return jsonify(q.to_dict(include_correct=True))


@api_bp.route('/exam/questions/<int:question_id>', methods=['DELETE'])
@login_required
def delete_exam_question(question_id):
    if not _is_dgrtr_exam_manager():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import ExamQuestion
    q = ExamQuestion.query.get_or_404(question_id)
    images = [q.image_filename, q.option_a_image, q.option_b_image, q.option_c_image, q.option_d_image]
    if any(images):
        from app.cloudinary_utils import delete_file as cloud_delete
        for filename in images:
            if filename:
                cloud_delete(filename, local_folder='exam_questions')
    db.session.delete(q)
    db.session.commit()
    return jsonify({'success': True})


@api_bp.route('/exam/questions/import-csv', methods=['POST'])
@login_required
def import_exam_questions_csv():
    """Import en masse de questions (texte uniquement, sans photo) depuis un CSV.
    Colonnes attendues : question_text, option_a, option_b, option_c, option_d,
    correct_option (a/b/c/d). Tout-ou-rien : si une ligne est invalide, rien n'est
    importé — les doublons (énoncé déjà existant) sont simplement ignorés."""
    if not _is_dgrtr_exam_manager():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import ExamQuestion
    file = request.files.get('file')
    if not file or not file.filename:
        return jsonify({'error': 'Aucun fichier reçu.'}), 400
    if not file.filename.lower().endswith('.csv'):
        return jsonify({'error': 'Le fichier doit être au format CSV.'}), 400

    import csv
    import io as _io
    try:
        raw = file.read().decode('utf-8-sig')
    except UnicodeDecodeError:
        return jsonify({'error': "Impossible de lire le fichier (utilisez un encodage UTF-8)."}), 400

    reader = csv.DictReader(_io.StringIO(raw))
    required_cols = {'question_text', 'option_a', 'option_b', 'option_c', 'option_d', 'correct_option', 'theme'}
    found_cols = {(c or '').strip() for c in (reader.fieldnames or [])}
    if not required_cols.issubset(found_cols):
        return jsonify({'error': 'Colonnes attendues : ' + ', '.join(sorted(required_cols)) + '.'}), 400

    rows = list(reader)
    if not rows:
        return jsonify({'error': 'Le fichier CSV ne contient aucune ligne.'}), 400

    existing_texts = {q.question_text for q in ExamQuestion.query.all()}
    seen_texts = set()
    to_create = []
    blocking_errors = []
    skipped_duplicates = 0

    for i, row in enumerate(rows, start=2):  # la ligne 1 est l'en-tête
        text = (row.get('question_text') or '').strip()
        a = (row.get('option_a') or '').strip()
        b = (row.get('option_b') or '').strip()
        c = (row.get('option_c') or '').strip()
        d = (row.get('option_d') or '').strip()
        correct = (row.get('correct_option') or '').strip().lower()
        theme = (row.get('theme') or '').strip()

        errs = []
        if not text:
            errs.append("l'énoncé est vide")
        if not all([a, b, c, d]):
            errs.append('une ou plusieurs réponses sont vides')
        if correct not in ('a', 'b', 'c', 'd'):
            errs.append("correct_option doit être 'a', 'b', 'c' ou 'd'")
        if theme not in ExamQuestion.THEMES:
            errs.append("theme doit être l'un des 8 thèmes officiels")
        if errs:
            blocking_errors.append({'row': i, 'error': ', '.join(errs)})
            continue
        if text in existing_texts or text in seen_texts:
            skipped_duplicates += 1
            continue
        seen_texts.add(text)
        to_create.append(ExamQuestion(
            question_text=text, option_a=a, option_b=b, option_c=c, option_d=d,
            correct_option=correct, theme=theme, created_by=current_user.username,
        ))

    if blocking_errors:
        return jsonify({
            'error': "Le fichier contient des erreurs — rien n'a été importé. Corrigez-le et réessayez.",
            'row_errors': blocking_errors,
        }), 400

    for q in to_create:
        db.session.add(q)
    db.session.commit()

    return jsonify({'created': len(to_create), 'skipped_duplicates': skipped_duplicates})


@api_bp.route('/exam/settings', methods=['GET'])
@login_required
def get_exam_settings():
    if not _is_dgrtr_exam_manager():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import ExamSetting
    return jsonify(ExamSetting.get().to_dict())


@api_bp.route('/exam/settings', methods=['PUT'])
@login_required
def update_exam_settings():
    if not _can_manage_exam_settings():
        return jsonify({'error': 'Accès refusé — seul le Directeur Général peut modifier les paramètres.'}), 403
    from app.models import ExamSetting
    data = request.get_json() or {}
    s = ExamSetting.get()

    theme_counts = data.get('theme_counts')
    if not isinstance(theme_counts, dict):
        return jsonify({'error': 'Répartition par thème manquante ou invalide.'}), 400

    try:
        session_duration_minutes = int(data.get('session_duration_minutes'))
        min_correct_to_pass = int(data.get('min_correct_to_pass'))
    except (TypeError, ValueError):
        return jsonify({'error': 'Valeurs numériques invalides.'}), 400

    if session_duration_minutes <= 0 or min_correct_to_pass <= 0:
        return jsonify({'error': 'Les valeurs doivent être supérieures à 0.'}), 400

    try:
        s.set_theme_counts(theme_counts)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    if s.questions_per_exam <= 0:
        return jsonify({'error': 'Configurez au moins une question pour un thème.'}), 400
    if min_correct_to_pass > s.questions_per_exam:
        return jsonify({'error': 'Le minimum de bonnes réponses ne peut pas dépasser le nombre total de questions.'}), 400

    exam_date_raw = (data.get('exam_date') or '').strip()
    exam_date = None
    if exam_date_raw:
        try:
            exam_date = datetime.strptime(exam_date_raw, '%Y-%m-%d').date()
        except ValueError:
            return jsonify({'error': 'Date invalide.'}), 400

    exam_open_time_raw = (data.get('exam_open_time') or '').strip()
    exam_open_time = None
    if exam_open_time_raw:
        try:
            exam_open_time = datetime.strptime(exam_open_time_raw, '%H:%M').time()
        except ValueError:
            return jsonify({'error': "Heure d'ouverture invalide."}), 400

    # Une nouvelle date = une nouvelle "ouverture" de l'examen : on régénère le
    # jeton d'accès pour que l'ancien lien DrivingTest (déjà potentiellement
    # partagé pour le round précédent) ne fonctionne plus.
    if exam_date != s.exam_date:
        s.link_token = secrets.token_urlsafe(16)

    s.session_duration_minutes = session_duration_minutes
    s.min_correct_to_pass = min_correct_to_pass
    s.exam_date = exam_date
    s.exam_open_time = exam_open_time
    s.updated_at = now_comoros()
    s.updated_by = current_user.username
    db.session.commit()
    return jsonify(s.to_dict())


@api_bp.route('/exam/settings/regenerate-link', methods=['POST'])
@login_required
def regenerate_exam_link():
    """Permet au DG d'invalider le lien DrivingTest actuel (ex : lien divulgué par
    erreur) sans changer la date ni les autres paramètres de l'examen."""
    if not _can_manage_exam_settings():
        return jsonify({'error': 'Accès refusé — seul le Directeur Général peut modifier les paramètres.'}), 403
    from app.models import ExamSetting
    s = ExamSetting.get()
    s.link_token = secrets.token_urlsafe(16)
    s.updated_at = now_comoros()
    s.updated_by = current_user.username
    db.session.commit()
    return jsonify(s.to_dict())


# ─────────────────────────────────────────────
#  DrivingTest — espace public candidat (pas d'authentification : le lien à
#  jeton + le NIN du candidat font office de preuve d'accès, comme pour le
#  suivi public des véhicules par track_token).
# ─────────────────────────────────────────────

def _finalize_expired_attempt(attempt):
    """Si une session démarrée n'a jamais été soumise et que le temps imparti est
    dépassé, on la clôture automatiquement en échec pour libérer le round. Ignoré
    pendant une pause : expires_at est alors une valeur figée, pas une échéance réelle."""
    if attempt.paused_at:
        return attempt
    if not attempt.submitted_at and now_comoros() > ensure_comoros(attempt.expires_at):
        attempt.score = 0
        attempt.passed = False
        attempt.submitted_at = attempt.expires_at
        db.session.commit()
    return attempt


def _resolve_pause(attempt):
    """Si le candidat avait quitté le quiz (attempt.paused_at renseigné), calcule le
    temps qu'il lui restait à cet instant-là et redémarre le chronomètre à partir de
    maintenant avec ce même temps restant — sans jamais lui offrir de temps gratuit."""
    if not attempt.paused_at or attempt.submitted_at:
        return
    remaining_at_pause = (ensure_comoros(attempt.expires_at) - ensure_comoros(attempt.paused_at)).total_seconds()
    remaining_at_pause = max(0, remaining_at_pause)
    if remaining_at_pause <= 0:
        attempt.score = 0
        attempt.passed = False
        attempt.submitted_at = attempt.paused_at
        attempt.paused_at = None
    else:
        attempt.expires_at = now_comoros() + timedelta(seconds=remaining_at_pause)
        attempt.paused_at = None
    db.session.commit()


def _ordered_exam_questions(ids):
    from app.models import ExamQuestion
    qs = ExamQuestion.query.filter(ExamQuestion.id.in_(ids)).all()
    by_id = {q.id: q for q in qs}
    return [by_id[i].to_dict() for i in ids if i in by_id]


@api_bp.route('/exam/driving-test/status', methods=['GET'])
def driving_test_status():
    from app.models import ExamSetting
    s = ExamSetting.get()
    return jsonify({
        'is_active': s.exam_date is not None,
        'exam_date': s.exam_date.strftime('%Y-%m-%d') if s.exam_date else '',
    })


@api_bp.route('/exam/driving-test/start', methods=['POST'])
def driving_test_start():
    from app.models import ExamSetting, ExamQuestion, ExamAttempt, LicenseDossier
    data = request.get_json() or {}
    nin = (data.get('nin') or '').strip()
    token = (data.get('token') or '').strip()
    if not nin:
        return jsonify({'error': 'NIN requis.'}), 400

    settings = ExamSetting.get()
    if not settings.exam_date:
        return jsonify({'error': "Aucun examen n'est actuellement programmé."}), 403
    if not settings.is_open:
        return jsonify({'error': "L'examen n'est pas encore ouvert. Il sera accessible le " + settings.exam_date.strftime('%d/%m/%Y') + "."}), 403
    if not settings.link_token or token != settings.link_token:
        return jsonify({'error': 'Lien invalide ou expiré. Demandez le lien à jour à la DGRTR.'}), 403

    dossier = LicenseDossier.query.filter_by(nin=nin).order_by(LicenseDossier.id.desc()).first()
    if not dossier:
        return jsonify({'error': 'Aucun dossier de permis trouvé pour ce NIN.'}), 404

    existing = (ExamAttempt.query
                .filter_by(nin=nin, exam_date=settings.exam_date)
                .order_by(ExamAttempt.id.desc())
                .first())
    if existing:
        _resolve_pause(existing)
        _finalize_expired_attempt(existing)
        if existing.submitted_at:
            return jsonify({
                'status': 'already_passed' if existing.passed else 'already_failed',
                'attempt': existing.to_dict(),
            })
        remaining = max(0, int((ensure_comoros(existing.expires_at) - now_comoros()).total_seconds()))
        return jsonify({
            'status': 'resume',
            'attempt_id': existing.id,
            'candidate_name': existing.candidate_name,
            'candidate_photo_url': dossier.to_dict().get('photo_url') or '',
            'remaining_seconds': remaining,
            'questions': _ordered_exam_questions(json.loads(existing.question_ids)),
            'answers': json.loads(existing.answers) if existing.answers else {},
        })

    from app.models import build_themed_exam_sample
    if settings.questions_per_exam <= 0 or settings.theme_deficits():
        return jsonify({'error': "Pas assez de questions actives configurées pour composer l'examen. Contactez le DG/DT."}), 400
    try:
        chosen = build_themed_exam_sample(settings)
    except ValueError:
        return jsonify({'error': "Pas assez de questions actives configurées pour composer l'examen. Contactez le DG/DT."}), 400
    question_ids = [q.id for q in chosen]
    candidate_name = ((dossier.prenom or '') + ' ' + (dossier.nom or '')).strip()
    now = now_comoros()
    attempt = ExamAttempt(
        nin=nin,
        dossier_id=dossier.id,
        candidate_name=candidate_name,
        exam_date=settings.exam_date,
        question_ids=json.dumps(question_ids),
        total_questions=len(question_ids),
        min_correct_required=settings.min_correct_to_pass,
        started_at=now,
        expires_at=now + timedelta(minutes=settings.session_duration_minutes),
    )
    db.session.add(attempt)
    db.session.commit()

    return jsonify({
        'status': 'started',
        'attempt_id': attempt.id,
        'candidate_name': candidate_name,
        'candidate_photo_url': dossier.to_dict().get('photo_url') or '',
        'remaining_seconds': settings.session_duration_minutes * 60,
        'questions': [q.to_dict() for q in chosen],
    })


@api_bp.route('/exam/driving-test/pause', methods=['POST'])
def driving_test_pause():
    """Appelé quand le candidat quitte la page du quiz (fermeture/rafraîchissement) —
    gèle le temps restant jusqu'à ce qu'il revienne et reprenne l'examen."""
    from app.models import ExamAttempt
    data = request.get_json(silent=True) or {}
    attempt = ExamAttempt.query.get(data.get('attempt_id'))
    if not attempt or attempt.submitted_at or attempt.paused_at:
        return jsonify({'success': True})
    if now_comoros() > ensure_comoros(attempt.expires_at):
        return jsonify({'success': True})
    attempt.paused_at = now_comoros()
    db.session.commit()
    return jsonify({'success': True})


@api_bp.route('/exam/driving-test/answer', methods=['POST'])
def driving_test_save_answer():
    """Enregistre la réponse à une question au fur et à mesure (et non seulement à
    la fin), pour que le candidat ne perde pas sa progression s'il quitte/revient
    sur la page avant d'avoir terminé."""
    from app.models import ExamAttempt
    data = request.get_json() or {}
    attempt = ExamAttempt.query.get_or_404(data.get('attempt_id'))
    question_id = data.get('question_id')
    option = (data.get('option') or '').strip().lower()

    if attempt.submitted_at:
        return jsonify({'error': 'Cette tentative est déjà terminée.'}), 400
    if option not in ('a', 'b', 'c', 'd'):
        return jsonify({'error': 'Réponse invalide.'}), 400
    try:
        question_ids = json.loads(attempt.question_ids)
    except (TypeError, ValueError):
        question_ids = []
    if question_id not in question_ids:
        return jsonify({'error': 'Question invalide pour cette tentative.'}), 400
    if now_comoros() > ensure_comoros(attempt.expires_at):
        _finalize_expired_attempt(attempt)
        return jsonify({'error': 'Le temps imparti est écoulé.'}), 400

    answers = json.loads(attempt.answers) if attempt.answers else {}
    answers[str(question_id)] = option
    attempt.answers = json.dumps(answers)
    db.session.commit()
    return jsonify({'success': True})


@api_bp.route('/exam/driving-test/submit', methods=['POST'])
def driving_test_submit():
    from app.models import ExamAttempt, ExamQuestion
    data = request.get_json() or {}
    attempt = ExamAttempt.query.get_or_404(data.get('attempt_id'))
    answers = data.get('answers') or {}

    if attempt.submitted_at:
        return jsonify({
            'status': 'submitted',
            'score': attempt.score,
            'total_questions': attempt.total_questions,
            'passed': attempt.passed,
        })

    ids = json.loads(attempt.question_ids)
    qs = ExamQuestion.query.filter(ExamQuestion.id.in_(ids)).all()
    correct_map = {q.id: q.correct_option for q in qs}

    score = 0
    for qid in ids:
        given = answers.get(str(qid))
        if given and correct_map.get(qid) == given:
            score += 1

    now = now_comoros()
    time_expired = now > ensure_comoros(attempt.expires_at)
    passed = (not time_expired) and score >= attempt.min_correct_required

    attempt.answers = json.dumps(answers)
    attempt.score = score
    attempt.passed = passed
    attempt.submitted_at = attempt.expires_at if time_expired else now
    db.session.commit()

    return jsonify({
        'status': 'submitted',
        'score': score,
        'total_questions': attempt.total_questions,
        'passed': passed,
        'time_expired': time_expired,
    })


# ─────────────────────────────────────────────
#  DGRTR — Dossiers de permis
# ─────────────────────────────────────────────

def _generate_dossier_number():
    year = now_comoros().year
    prefix = f'DOS-{year}-'
    last = LicenseDossier.query.filter(
        LicenseDossier.dossier_number.like(f'{prefix}%')
    ).order_by(LicenseDossier.id.desc()).first()
    n = 1
    if last and last.dossier_number:
        try:
            n = int(last.dossier_number.split('-')[-1]) + 1
        except (ValueError, IndexError):
            pass
    return f'{prefix}{n:04d}'


# ─────────────────────────────────────────────
#  Police — Enquête de moralité (préalable à une Licence Professionnelle)
# ─────────────────────────────────────────────

def _is_morality_officer():
    return current_user.role == 'administrateur' or getattr(current_user, 'role', '') == 'policier'


def _generate_morality_attestation_number():
    from app.models import MoralityInquiry
    year = now_comoros().year
    prefix = f'EM-{year}-'
    last = MoralityInquiry.query.filter(
        MoralityInquiry.attestation_number.like(f'{prefix}%')
    ).order_by(MoralityInquiry.id.desc()).first()
    n = 1
    if last and last.attestation_number:
        try:
            n = int(last.attestation_number.split('-')[-1]) + 1
        except (ValueError, IndexError):
            pass
    return f'{prefix}{n:04d}'


@api_bp.route('/morality-inquiries/search-license', methods=['GET'])
@login_required
def morality_inquiries_search_license():
    """Search an existing DriverLicense by number, for a police officer to start
    an enquête de moralité (préalable à une Licence Professionnelle)."""
    if not _is_morality_officer():
        return jsonify({'error': 'Accès refusé'}), 403
    q = request.args.get('q', '').strip()
    if not q:
        return jsonify([])
    like = f'%{q}%'
    query = DriverLicense.query.filter(DriverLicense.license_number.ilike(like))
    query = apply_island_filter(query, DriverLicense.holder_island)
    results = query.order_by(DriverLicense.holder_name.asc()).limit(20).all()
    return jsonify([l.to_dict() for l in results])


@api_bp.route('/morality-inquiries', methods=['GET'])
@login_required
def list_morality_inquiries():
    """Enquêtes de moralité — soit l'historique d'un permis donné (license_id,
    pour que l'officier voie toute tentative précédente avant de décider), soit
    une liste filtrée par résultat (ex: result=passed pour l'onglet 'Validées')."""
    if not _is_morality_officer():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import MoralityInquiry
    license_id = request.args.get('license_id', type=int)
    if license_id:
        items = (MoralityInquiry.query
                 .filter_by(license_id=license_id)
                 .order_by(MoralityInquiry.checked_at.desc())
                 .all())
        return jsonify([i.to_dict() for i in items])

    result_filter = (request.args.get('result') or '').strip()
    q = (request.args.get('q') or '').strip()
    query = MoralityInquiry.query.join(DriverLicense)
    if result_filter:
        query = query.filter(MoralityInquiry.result == result_filter)
    if q:
        like = f'%{q}%'
        query = query.filter(db.or_(
            DriverLicense.license_number.ilike(like),
            DriverLicense.holder_name.ilike(like),
            DriverLicense.holder_firstname.ilike(like),
        ))
    query = apply_island_filter(query, DriverLicense.holder_island)
    items = query.order_by(MoralityInquiry.checked_at.desc()).limit(300).all()
    return jsonify([i.to_dict() for i in items])


@api_bp.route('/morality-inquiries/<int:inquiry_id>', methods=['GET'])
@login_required
def get_morality_inquiry(inquiry_id):
    """Fetch one enquête de moralité — used by the attestation print page."""
    if not _is_morality_officer():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import MoralityInquiry
    inquiry = MoralityInquiry.query.get_or_404(inquiry_id)
    return jsonify(inquiry.to_dict())


@api_bp.route('/morality-inquiries/<int:inquiry_id>', methods=['DELETE'])
@login_required
def delete_morality_inquiry(inquiry_id):
    """Supprime une enquête de moralité validée — réservé à la police/l'administrateur,
    et seulement tant qu'aucune demande de Licence Professionnelle n'en a encore été
    créée (elle serait alors déjà passée au-delà de l'onglet 'Nouvelle demande')."""
    if not _is_morality_officer():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import MoralityInquiry
    inquiry = MoralityInquiry.query.get_or_404(inquiry_id)
    if inquiry.consumed_at:
        return jsonify({'error': "Cette enquête a déjà donné lieu à une demande de Licence Professionnelle et ne peut plus être supprimée."}), 400
    db.session.delete(inquiry)
    db.session.commit()
    return jsonify({'success': True})


@api_bp.route('/morality-inquiries', methods=['POST'])
@login_required
def create_morality_inquiry():
    """A police officer records the result of an enquête de moralité for a given
    driver's license. A 'passed' result expires after LicenceProSetting's
    configured duration, and stays usable until then (or until a Licence
    Professionnelle request is created from it, which consumes it)."""
    if not _is_morality_officer():
        return jsonify({'error': 'Accès refusé'}), 403

    from app.models import MoralityInquiry, LicenceProSetting, LICENCE_PRO_ACTIVITES
    from dateutil.relativedelta import relativedelta

    data = request.get_json() or {}
    license_id = data.get('license_id')
    activite_type = (data.get('activite_type') or '').strip()
    result = (data.get('result') or '').strip()
    notes = (data.get('notes') or '').strip()

    if not license_id:
        return jsonify({'error': 'license_id requis'}), 400
    if activite_type not in LICENCE_PRO_ACTIVITES:
        return jsonify({'error': "L'activité professionnelle demandée est requise."}), 400
    if result not in ('passed', 'failed'):
        return jsonify({'error': "Le résultat doit être 'passed' ou 'failed'."}), 400
    if result == 'failed' and not notes:
        return jsonify({'error': 'Le motif du refus est requis.'}), 400

    lic = DriverLicense.query.get(license_id)
    if not lic:
        return jsonify({'error': 'Permis introuvable.'}), 404

    # Bloque une nouvelle validation tant que la dernière enquête validée pour ce
    # permis n'est pas expirée — qu'elle ait déjà été utilisée pour une demande de
    # Licence Professionnelle (consumed_at) ou pas. Seule l'expiration doit permettre
    # de refaire l'enquête, pas la simple consommation.
    latest_passed = (MoralityInquiry.query
                      .filter_by(license_id=license_id, result='passed')
                      .order_by(MoralityInquiry.checked_at.desc())
                      .first())
    if latest_passed and not latest_passed.is_expired:
        status_label = "déjà utilisée pour une demande de Licence Professionnelle" if latest_passed.consumed_at else "déjà validée"
        return jsonify({
            'error': f"Ce conducteur a une enquête de moralité {status_label} (attestation "
                     f"{latest_passed.attestation_number}), valable jusqu'au "
                     f"{latest_passed.expires_at.strftime('%d/%m/%Y')}."
        }), 400

    inquiry = MoralityInquiry(
        license_id=license_id,
        activite_type=activite_type,
        result=result,
        notes=notes or None,
        checked_by=current_user.username,
    )
    if result == 'passed':
        settings = LicenceProSetting.get()
        inquiry.expires_at = now_comoros() + relativedelta(months=settings.morality_validity_months or 6)
        inquiry.attestation_number = _generate_morality_attestation_number()

    db.session.add(inquiry)
    db.session.commit()
    return jsonify(inquiry.to_dict()), 201


def _is_licence_pro_dt():
    return current_user.role == 'administrateur' or (
        getattr(current_user, 'role', '') == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_technique'
    )


def _is_licence_pro_dg():
    return current_user.role == 'administrateur' or (
        getattr(current_user, 'role', '') == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_general'
    )


def _is_licence_pro_dt_or_dg():
    return _is_licence_pro_dt() or _is_licence_pro_dg()


@api_bp.route('/licence-pro/search-license', methods=['GET'])
@login_required
def licence_pro_search_license():
    """Search existing DriverLicense holders to attach a Licence Professionnelle to."""
    if not _is_licence_pro_dt_or_dg():
        return jsonify({'error': 'Accès refusé'}), 403
    q = request.args.get('q', '').strip()
    if not q:
        return jsonify([])
    like = f'%{q}%'
    results = DriverLicense.query.filter(
        DriverLicense.license_number.ilike(like)
    ).order_by(DriverLicense.holder_name.asc()).limit(20).all()
    return jsonify([l.to_dict() for l in results])


@api_bp.route('/licence-pro/morality-inquiries/pending', methods=['GET'])
@login_required
def list_pending_morality_inquiries_for_lp():
    """Enquêtes de moralité validées par la police, non expirées et pas encore
    utilisées — affichées côté Directeur Technique dans 'Nouvelle demande' pour
    continuer directement le circuit d'une Licence Professionnelle."""
    if not _is_licence_pro_dt_or_dg():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import MoralityInquiry
    items = (MoralityInquiry.query
             .filter_by(result='passed', consumed_at=None)
             .order_by(MoralityInquiry.checked_at.desc())
             .all())
    usable = [i for i in items if i.is_usable]
    return jsonify([i.to_dict() for i in usable])


@api_bp.route('/licence-pro', methods=['GET'])
@login_required
def list_licence_pro():
    if not _is_licence_pro_dt_or_dg():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import LicenceProRequest
    q = LicenceProRequest.query
    status_filter = request.args.get('status', '').strip()
    if status_filter:
        statuses = [s.strip() for s in status_filter.split(',')]
        q = q.filter(LicenceProRequest.status.in_(statuses))
    search = request.args.get('q', '').strip()
    if search:
        like = f'%{search}%'
        q = q.join(DriverLicense).filter(db.or_(
            DriverLicense.holder_name.ilike(like),
            DriverLicense.holder_firstname.ilike(like),
            LicenceProRequest.lp_number.ilike(like),
        ))
    items = q.order_by(LicenceProRequest.requested_at.desc()).all()
    return jsonify([x.to_dict() for x in items])


@api_bp.route('/licence-pro', methods=['POST'])
@login_required
def create_licence_pro():
    """Directeur Technique creates a new Licence Professionnelle request for an
    existing driver's license holder — pending the Directeur Général's validation."""
    if not _is_licence_pro_dt():
        return jsonify({'error': 'Réservé au Directeur Technique.'}), 403

    from app.models import LICENCE_PRO_ACTIVITES, LicenceProSetting
    from dateutil.relativedelta import relativedelta

    data = request.get_json() or {}
    license_id = data.get('license_id')
    lp_number = (data.get('lp_number') or '').strip()
    activite_type = (data.get('activite_type') or '').strip()
    zone_activite = (data.get('zone_activite') or '').strip()

    if not license_id:
        return jsonify({'error': 'license_id requis'}), 400
    if not lp_number:
        return jsonify({'error': 'Le numéro de licence (N° LP) est requis.'}), 400
    if activite_type not in LICENCE_PRO_ACTIVITES:
        return jsonify({'error': "L'activité professionnelle demandée est requise."}), 400
    if not zone_activite:
        return jsonify({'error': "La zone d'activité est requise."}), 400

    lic = DriverLicense.query.get(license_id)
    if not lic:
        return jsonify({'error': 'Permis introuvable.'}), 404

    from app.models import LicenceProRequest, MoralityInquiry
    if LicenceProRequest.query.filter_by(lp_number=lp_number).first():
        return jsonify({'error': f"Le numéro '{lp_number}' est déjà utilisé."}), 400

    morality_inquiry = (MoralityInquiry.query
                         .filter_by(license_id=license_id, result='passed', consumed_at=None)
                         .order_by(MoralityInquiry.checked_at.desc())
                         .first())
    if not morality_inquiry or not morality_inquiry.is_usable:
        return jsonify({'error': "Ce conducteur doit d'abord passer l'enquête de moralité (police) avant une demande de Licence Professionnelle."}), 400

    # L'activité doit correspondre à celle vérifiée par la police lors de l'enquête
    # de moralité — on l'impose côté serveur plutôt que de faire confiance au client.
    if morality_inquiry.activite_type:
        activite_type = morality_inquiry.activite_type

    settings = LicenceProSetting.get()
    years = settings.years_for(activite_type)
    validity_date = now_comoros().date() + relativedelta(years=years)

    req = LicenceProRequest(
        license_id=license_id,
        lp_number=lp_number,
        activite_type=activite_type,
        zone_activite=zone_activite,
        validity_date=validity_date,
        requested_by=current_user.username,
        status='en_attente_paiement',
        amount=settings.price_for(activite_type),
    )
    db.session.add(req)
    db.session.flush()

    morality_inquiry.consumed_at = now_comoros()
    morality_inquiry.consumed_by_request_id = req.id

    db.session.commit()
    return jsonify(req.to_dict()), 201




@api_bp.route('/mobile-money/licence-pro', methods=['GET'])
@login_required
def api_mm_licence_pro_pending():
    """Licence Pro requests awaiting payment, for a Mobile Money agent to collect."""
    if getattr(current_user, 'role', None) != 'mobile_money_agent' or not current_user.has_mm_section('licence_pro'):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import LicenceProRequest
    q = request.args.get('q', '').strip()
    query = LicenceProRequest.query.filter_by(status='en_attente_paiement').join(DriverLicense)
    query = mm_agent_island_filter(query, DriverLicense.holder_island)
    if q:
        like = f'%{q}%'
        query = query.filter(db.or_(
            DriverLicense.holder_name.ilike(like),
            DriverLicense.holder_firstname.ilike(like),
            LicenceProRequest.lp_number.ilike(like),
        ))
    items = query.order_by(LicenceProRequest.requested_at.asc()).all()
    return jsonify([r.to_dict() for r in items])


@api_bp.route('/mobile-money/licence-pro/<int:req_id>/confirm-payment', methods=['POST'])
@login_required
def api_mm_licence_pro_confirm_payment(req_id):
    """Mobile Money agent confirms payment for a Licence Pro request — moves it into
    the Directeur Général's validation queue ('pending')."""
    if getattr(current_user, 'role', None) != 'mobile_money_agent' or not current_user.has_mm_section('licence_pro'):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import LicenceProRequest
    req = LicenceProRequest.query.get_or_404(req_id)
    if req.status != 'en_attente_paiement':
        return jsonify({'error': 'Cette demande n\'est pas (ou plus) en attente de paiement.'}), 409

    req.paid = True
    req.paid_at = now_comoros()
    req.paid_by = current_user.username
    req.receipt_number = f'LP-{req.id}-{int(req.paid_at.timestamp())}'
    req.status = 'pending'
    db.session.commit()
    return jsonify(req.to_dict())


@api_bp.route('/licence-pro/settings', methods=['GET'])
@login_required
def get_licence_pro_settings():
    """Current validity-duration-per-activité-type configuration (DT needs this read-only
    to know the years-rule in effect; only the DG may change it)."""
    if not _is_licence_pro_dt_or_dg():
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import LicenceProSetting
    return jsonify(LicenceProSetting.get().to_dict())


@api_bp.route('/licence-pro/settings', methods=['PUT'])
@login_required
def update_licence_pro_settings():
    """Directeur Général sets how many years of validity each activité type grants."""
    if not _is_licence_pro_dg():
        return jsonify({'error': 'Réservé au Directeur Général.'}), 403
    from app.models import LicenceProSetting
    data = request.get_json() or {}
    settings = LicenceProSetting.get()
    field_map = {
        'taxi_ville': 'validity_years_taxi_ville',
        'transport_commun': 'validity_years_transport_commun',
        'proprietaire_exploitant': 'validity_years_proprietaire_exploitant',
    }
    for key, col in field_map.items():
        if key not in data:
            continue
        try:
            years = int(data[key])
        except (ValueError, TypeError):
            return jsonify({'error': f"Valeur invalide pour '{key}'."}), 400
        if years < 1:
            return jsonify({'error': 'La durée de validité doit être au moins 1 an.'}), 400
        setattr(settings, col, years)

    price_field_map = {
        'price_taxi_ville': 'price_taxi_ville',
        'price_transport_commun': 'price_transport_commun',
        'price_proprietaire_exploitant': 'price_proprietaire_exploitant',
    }
    for key, col in price_field_map.items():
        if key not in data:
            continue
        try:
            price = float(data[key])
        except (ValueError, TypeError):
            return jsonify({'error': f"Valeur invalide pour '{key}'."}), 400
        if price < 0:
            return jsonify({'error': 'Le prix ne peut pas être négatif.'}), 400
        setattr(settings, col, price)

    if 'morality_validity_months' in data:
        try:
            months = int(data['morality_validity_months'])
        except (ValueError, TypeError):
            return jsonify({'error': "Valeur invalide pour 'morality_validity_months'."}), 400
        if months < 1:
            return jsonify({'error': "La durée de validité de l'enquête de moralité doit être au moins 1 mois."}), 400
        settings.morality_validity_months = months

    db.session.commit()
    return jsonify(settings.to_dict())


@api_bp.route('/licence-pro/<int:req_id>/validate', methods=['POST'])
@login_required
def validate_licence_pro(req_id):
    """Directeur Général validates a pending Licence Professionnelle request."""
    if not _is_licence_pro_dg():
        return jsonify({'error': 'Réservé au Directeur Général.'}), 403

    from app.models import LicenceProRequest
    req = LicenceProRequest.query.get_or_404(req_id)
    if req.status == 'en_attente_paiement':
        return jsonify({'error': 'Cette demande est en attente de paiement et ne peut pas encore être validée.'}), 409
    if req.status != 'pending':
        return jsonify({'error': 'Cette demande a déjà été traitée.'}), 409

    req.status = 'validated'
    req.validated_by = current_user.username
    req.validated_at = now_comoros()
    db.session.commit()
    return jsonify(req.to_dict())


@api_bp.route('/licence-pro/<int:req_id>/mark-printed', methods=['POST'])
@login_required
def mark_licence_pro_printed(req_id):
    """Marks a Licence Professionnelle as printed (called right before the browser
    print dialog fires) — either the first print (status must be 'validated') or a
    reprint (status 'printed' with an approved reprint request, which this consumes
    back to None so the next reprint needs a fresh DG approval). Printing itself now
    belongs to Smart Tech (like the driver's license biometric card) — the DT's own
    print page is read-only, so in practice only a Smart Tech account reaches this."""
    is_smart_tech = getattr(current_user, 'is_smart_tech', False)
    if not (_is_licence_pro_dt() or is_smart_tech):
        return jsonify({'error': 'Accès refusé'}), 403

    from app.models import LicenceProRequest
    req = LicenceProRequest.query.get_or_404(req_id)
    if is_smart_tech and not req.smarttech_print_validated:
        return jsonify({'error': "Cette licence pro n'est pas (ou plus) validée par Smart Tech."}), 409
    is_first_print = req.status == 'validated'
    is_approved_reprint = req.status == 'printed' and req.reprint_status == 'approved'
    if not (is_first_print or is_approved_reprint):
        return jsonify({'error': "Cette licence n'est pas (ou plus) validée par le Directeur Général."}), 409

    req.status = 'printed'
    req.printed_by = current_user.username
    req.printed_at = now_comoros()
    if is_approved_reprint:
        req.reprint_status = None
    db.session.commit()
    return jsonify(req.to_dict())


@api_bp.route('/licence-pro/<int:req_id>/request-reprint', methods=['POST'])
@login_required
def request_licence_pro_reprint(req_id):
    """Directeur Technique requests permission to reprint an already-printed licence."""
    if not _is_licence_pro_dt():
        return jsonify({'error': 'Réservé au Directeur Technique.'}), 403

    from app.models import LicenceProRequest
    req = LicenceProRequest.query.get_or_404(req_id)
    if req.status != 'printed':
        return jsonify({'error': "Cette licence n'a pas encore été imprimée une première fois."}), 409
    if req.reprint_status in ('pending', 'approved'):
        return jsonify({'error': 'Une demande de réimpression est déjà en cours pour cette licence.'}), 409

    req.reprint_status = 'pending'
    req.reprint_requested_by = current_user.username
    req.reprint_requested_at = now_comoros()
    req.reprint_approved_by = None
    req.reprint_approved_at = None
    db.session.commit()
    return jsonify(req.to_dict())


@api_bp.route('/licence-pro/<int:req_id>/approve-reprint', methods=['POST'])
@login_required
def approve_licence_pro_reprint(req_id):
    """Directeur Général approves a pending reprint request."""
    if not _is_licence_pro_dg():
        return jsonify({'error': 'Réservé au Directeur Général.'}), 403

    from app.models import LicenceProRequest
    req = LicenceProRequest.query.get_or_404(req_id)
    if req.reprint_status != 'pending':
        return jsonify({'error': 'Aucune demande de réimpression en attente pour cette licence.'}), 409

    req.reprint_status = 'approved'
    req.reprint_approved_by = current_user.username
    req.reprint_approved_at = now_comoros()
    db.session.commit()
    return jsonify(req.to_dict())


@api_bp.route('/dossiers-permis', methods=['GET'])
@login_required
def list_dossiers_permis():
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403

    q = LicenseDossier.query
    if current_user.role == 'dgrtr' and getattr(current_user, 'country', None):
        q = q.filter(db.or_(
            LicenseDossier.country == current_user.country,
            LicenseDossier.country == None,
        ))

    status_filter = request.args.get('status', '').strip()
    if status_filter:
        statuses = [s.strip() for s in status_filter.split(',')]
        q = q.filter(LicenseDossier.status.in_(statuses))

    search = request.args.get('q', '').strip()
    if search:
        like = f'%{search}%'
        q = q.filter(db.or_(
            LicenseDossier.nom.ilike(like),
            LicenseDossier.prenom.ilike(like),
            LicenseDossier.dossier_number.ilike(like),
        ))

    dossiers = q.order_by(LicenseDossier.created_at.asc()).all()
    return jsonify([d.to_dict() for d in dossiers])


@api_bp.route('/dossiers-permis/stats', methods=['GET'])
@login_required
def dossiers_permis_stats():
    """Compteurs globaux (total/en_cours/rejete/complet) pour les cartes de stats du
    dashboard — des COUNT() SQL plutôt que de sérialiser tous les dossiers, pour que
    le polling périodique de cette page reste léger même quand la table grossit.
    Inclut aussi `list_key`, une clé de changement bon marché (nombre + date de
    dernière modif des dossiers en_cours/rejete) : le dashboard ne re-télécharge la
    liste complète que si cette clé a changé depuis le dernier polling, au lieu de
    la reconstruire à chaque cycle même quand rien n'a bougé."""
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403

    q = LicenseDossier.query
    if current_user.role == 'dgrtr' and getattr(current_user, 'country', None):
        q = q.filter(db.or_(
            LicenseDossier.country == current_user.country,
            LicenseDossier.country == None,
        ))

    total = q.count()
    complet = q.filter(LicenseDossier.status == 'complet').count()

    from sqlalchemy import func
    active_count, active_last_update = q.filter(
        LicenseDossier.status.in_(['en_cours', 'rejete'])
    ).with_entities(
        func.count(LicenseDossier.id),
        func.max(LicenseDossier.updated_at),
    ).one()
    list_key = f'{active_count}|{active_last_update.strftime("%Y-%m-%d %H:%M:%S") if active_last_update else ""}'

    return jsonify({'total': total, 'complet': complet, 'list_key': list_key})


@api_bp.route('/dossiers-permis/count-pending-signature', methods=['GET'])
@login_required
def count_dossiers_pending_signature():
    """Dossiers waiting for the directeur général's signature (step 5, en_cours)."""
    is_dg = current_user.is_admin or (
        getattr(current_user, 'role', '') == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) == 'directeur_general'
    )
    if not is_dg:
        return jsonify({'pending_count': 0})
    count = LicenseDossier.query.filter(
        LicenseDossier.step4_validated_at.isnot(None),
        LicenseDossier.step5_validated_at.is_(None),
        LicenseDossier.status == 'en_cours',
    ).count()
    return jsonify({'pending_count': count})


@api_bp.route('/dossiers-permis/search-license', methods=['GET'])
@login_required
def dossiers_permis_search_license():
    """Search an existing DriverLicense by number, to attach a renouvellement dossier
    to it (and pre-fill the dossier with whatever data that license already has)."""
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    number = request.args.get('number', '').strip()
    if not number:
        return jsonify([])
    results = DriverLicense.query.filter(
        DriverLicense.license_number.ilike(f'%{number}%')
    ).order_by(DriverLicense.holder_name.asc()).limit(20).all()
    return jsonify([l.to_dict() for l in results])


@api_bp.route('/dossiers-permis', methods=['POST'])
@login_required
def create_dossier_permis():
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403

    data = request.get_json() or {}
    dossier_type = data.get('dossier_type') or 'nouveau'
    if dossier_type not in ('nouveau', 'renouvellement'):
        return jsonify({'error': "Type de dossier invalide."}), 400

    settings = LicenseSetting.get()

    is_dgrtr_employe = (getattr(current_user, 'role', '') == 'dgrtr'
                         and getattr(current_user, 'dgrtr_type', None) == 'employe')
    if is_dgrtr_employe and dossier_type == 'nouveau':
        data['country'] = current_user.country

    renewal_license = None
    if dossier_type == 'renouvellement':
        renewal_license_id = data.get('renewal_license_id')
        if not renewal_license_id:
            return jsonify({'error': "Veuillez sélectionner le permis existant à renouveler."}), 400
        renewal_license = DriverLicense.query.get(renewal_license_id)
        if not renewal_license:
            return jsonify({'error': 'Permis introuvable.'}), 404

    auto_ecole_id = None
    if dossier_type == 'nouveau' and data.get('doc_autoecole'):
        from app.models import AutoEcole
        auto_ecole_id = data.get('auto_ecole_id')
        if not auto_ecole_id:
            return jsonify({'error': "Veuillez sélectionner l'auto-école agréée."}), 400
        auto_ecole = AutoEcole.query.get(auto_ecole_id)
        if not auto_ecole or not auto_ecole.is_active:
            return jsonify({'error': "Auto-école introuvable ou inactive."}), 400

    d = LicenseDossier(
        dossier_type=dossier_type,
        renewal_license_id=renewal_license.id if renewal_license else None,
        doc_autoecole=bool(data.get('doc_autoecole')),
        auto_ecole_id=auto_ecole_id,
        doc_permis=bool(data.get('doc_permis')),
        doc_medical=bool(data.get('doc_medical')),
        doc_residence=bool(data.get('doc_residence')),
        doc_fiche_individuelle=bool(data.get('doc_fiche_individuelle')),
        doc_carte_nationale=bool(data.get('doc_carte_nationale')),
        doc_recu_paiement=bool(data.get('doc_recu_paiement')),
        country=(data.get('country') or '').strip() or None,
        telephone=(data.get('telephone') or '').strip() or None,
        nin=(data.get('nin') or '').strip() or None,
        created_by=current_user.username,
    )

    if dossier_type == 'renouvellement':
        d.amount = (settings.renewal_dossier_fee or 0) + (settings.renewal_license_price or 0)
        # Pré-remplir avec les données déjà connues du permis existant — le secrétariat
        # n'aura qu'à compléter ce qui manque (photo, NIN, etc.) aux étapes suivantes.
        d.nom                    = renewal_license.holder_name
        d.prenom                 = renewal_license.holder_firstname
        d.date_naissance         = renewal_license.date_of_birth
        d.lieu_naissance         = renewal_license.lieu_naissance
        d.sexe                   = renewal_license.sexe
        d.blood_group            = renewal_license.blood_group
        d.nationalite            = renewal_license.nationalite
        d.holder_address         = renewal_license.holder_address
        d.centre_immatriculation = renewal_license.centre_immatriculation
        d.type_permis            = renewal_license.type_permis
        d.categories             = renewal_license.categories
        d.category_details       = renewal_license.category_details
        d.photo_filename         = renewal_license.photo_filename
        d.license_number_proposed = renewal_license.license_number
        d.final_status           = renewal_license.status
        if not d.country:
            d.country = renewal_license.holder_island
        if not d.nin:
            d.nin = renewal_license.nin
    else:
        d.amount = (settings.new_dossier_fee or 0) + (settings.new_license_price or 0)

    if d.all_docs_checked:
        d.dossier_number   = _generate_dossier_number()
        d.step1_validated_at = now_comoros()
        d.step1_validated_by = current_user.username
        d.current_step     = 2

    db.session.add(d)
    db.session.commit()
    return jsonify(d.to_dict()), 201


@api_bp.route('/dossiers-permis/<int:dossier_id>', methods=['GET'])
@login_required
def get_dossier_permis(dossier_id):
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    d = LicenseDossier.query.get_or_404(dossier_id)
    return jsonify(d.to_dict())


@api_bp.route('/dossiers-permis/<int:dossier_id>/exam-status', methods=['GET'])
@login_required
def get_dossier_exam_status(dossier_id):
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    d = LicenseDossier.query.get_or_404(dossier_id)
    data = d.to_dict()
    return jsonify({
        'exam_required': data['exam_required'],
        'exam_passed': data['exam_passed'],
        'exam_last_attempt': data['exam_last_attempt'],
        'nin': d.nin or '',
    })


@api_bp.route('/dossiers-permis/<int:dossier_id>/exam-attempts/<int:attempt_id>/export.pdf', methods=['GET'])
@login_required
def export_dossier_exam_attempt(dossier_id, attempt_id):
    """PDF récapitulatif des réponses du candidat à une tentative d'examen
    théorique — une question par ligne avec sa réponse, la bonne réponse et
    si c'était correct, pour archivage dans le dossier physique."""
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    from app.models import ExamAttempt, ExamQuestion

    d = LicenseDossier.query.get_or_404(dossier_id)
    attempt = ExamAttempt.query.get_or_404(attempt_id)
    if attempt.dossier_id != d.id:
        return jsonify({'error': 'Cette tentative ne correspond pas à ce dossier.'}), 403

    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib import colors
        from reportlab.lib.units import cm
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image as RLImage
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.enums import TA_CENTER, TA_LEFT
        from io import BytesIO

        question_ids = json.loads(attempt.question_ids or '[]')
        answers = json.loads(attempt.answers or '{}')
        questions = {q.id: q for q in ExamQuestion.query.filter(ExamQuestion.id.in_(question_ids)).all()}
        option_letters = ['a', 'b', 'c', 'd']

        pdf_buffer = BytesIO()
        doc = SimpleDocTemplate(pdf_buffer, pagesize=A4, topMargin=1.5*cm, bottomMargin=1.5*cm,
                                 leftMargin=1.5*cm, rightMargin=1.5*cm)
        styles = getSampleStyleSheet()
        title_style = ParagraphStyle('Title', parent=styles['Normal'], fontSize=14, fontName='Helvetica-Bold',
                                      alignment=TA_CENTER, spaceAfter=10)
        meta_style = ParagraphStyle('Meta', parent=styles['Normal'], fontSize=10, alignment=TA_CENTER,
                                     textColor=colors.grey, spaceAfter=14)
        cell_style = ParagraphStyle('Cell', parent=styles['Normal'], fontSize=9, leading=12)
        info_label_style = ParagraphStyle('InfoLabel', parent=styles['Normal'], fontSize=8.5,
                                           textColor=colors.grey, alignment=TA_LEFT)
        info_value_style = ParagraphStyle('InfoValue', parent=styles['Normal'], fontSize=10,
                                           fontName='Helvetica-Bold', alignment=TA_LEFT, spaceAfter=6)

        def info_pair(label, value):
            return [Paragraph(label, info_label_style), Paragraph(value or '—', info_value_style)]

        photo_cell = ''
        photo_bytes = _fetch_photo_bytes(d.photo_filename, 'license_photos')
        if photo_bytes:
            try:
                from PIL import Image as PILImage
                # Force the decode now (lazy otherwise) so a corrupt file is
                # caught here instead of crashing the whole PDF during build().
                PILImage.open(BytesIO(photo_bytes)).load()
                photo_cell = RLImage(BytesIO(photo_bytes), width=3*cm, height=4*cm)
            except Exception:
                photo_cell = ''

        info_rows = [
            info_pair('Nom et prénom', f"{d.nom or ''} {d.prenom or ''}".strip()),
            info_pair('Date / lieu de naissance',
                      f"{d.date_naissance.strftime('%d/%m/%Y') if d.date_naissance else '—'} à {d.lieu_naissance or '—'}"),
            info_pair('Sexe / Nationalité', f"{d.sexe or '—'} / {d.nationalite or '—'}"),
            info_pair('NIN', d.nin),
            info_pair('Téléphone', d.telephone),
            info_pair('Dossier', d.dossier_number or f'#{d.id}'),
        ]
        info_table_inner = Table(info_rows, colWidths=[6.5*cm, 6.5*cm])
        info_table_inner.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
            ('TOPPADDING', (0, 0), (-1, -1), 1),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
        ]))

        header_table = Table([[photo_cell, info_table_inner]], colWidths=[3.5*cm, 13.5*cm])
        header_table.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ]))

        elements = [
            Paragraph("Réponses à l'examen théorique du Code de la route", title_style),
            header_table,
            Spacer(1, 10),
            Paragraph(
                f"Score {attempt.score}/{attempt.total_questions} "
                f"({'Réussi' if attempt.passed else 'Échoué'}) — le {attempt.exam_date.strftime('%d/%m/%Y') if attempt.exam_date else ''}",
                meta_style,
            ),
            Spacer(1, 6),
        ]

        table_data = [['#', 'Question', 'Réponse du candidat', 'Bonne réponse', 'Résultat']]
        for idx, qid in enumerate(question_ids, start=1):
            q = questions.get(qid)
            if not q:
                continue
            given = answers.get(str(qid))
            correct = given is not None and given == q.correct_option
            given_text = f"{given.upper()}) {getattr(q, 'option_' + given, '')}" if given in option_letters else 'Sans réponse'
            correct_text = f"{q.correct_option.upper()}) {getattr(q, 'option_' + q.correct_option, '')}"
            table_data.append([
                str(idx),
                Paragraph(q.question_text, cell_style),
                Paragraph(given_text, cell_style),
                Paragraph(correct_text, cell_style),
                '✓' if correct else '✗',
            ])

        table = Table(table_data, colWidths=[1*cm, 7*cm, 4.3*cm, 4.3*cm, 1.8*cm], repeatRows=1)
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#1f2937')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('ALIGN', (0, 0), (0, -1), 'CENTER'),
            ('ALIGN', (4, 0), (4, -1), 'CENTER'),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#d1d5db')),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f9fafb')]),
        ]))
        elements.append(table)

        doc.build(elements)
        pdf_buffer.seek(0)
        return send_file(
            pdf_buffer,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=f'reponses_examen_dossier_{d.id}.pdf',
        )
    except Exception as e:
        import traceback
        print(f"Exam attempt PDF export error: {e}")
        print(traceback.format_exc())
        return jsonify({'error': f"Impossible de générer le PDF : {e}"}), 500


@api_bp.route('/dossiers-permis/<int:dossier_id>/step2', methods=['POST'])
@login_required
def validate_dossier_step2(dossier_id):
    """Étape 3 — Informations du candidat (civil)."""
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403

    d    = LicenseDossier.query.get_or_404(dossier_id)
    data = request.get_json() or {}

    if not d.step3_validated_at:
        return jsonify({'error': 'Étape 2 (photo) non validée'}), 400

    from datetime import date as _date
    def parse_date(v):
        try: return _date.fromisoformat(v)
        except: return None

    d.nom            = (data.get('nom') or '').strip() or None
    d.prenom         = (data.get('prenom') or '').strip() or None
    d.date_naissance = parse_date(data.get('date_naissance', ''))
    d.lieu_naissance = (data.get('lieu_naissance') or '').strip() or None
    d.sexe           = data.get('sexe') or None
    d.blood_group    = data.get('blood_group') or None
    d.nationalite    = (data.get('nationalite') or '').strip() or None
    d.holder_address = (data.get('holder_address') or '').strip() or None
    d.telephone      = (data.get('telephone') or '').strip() or None
    d.country        = (data.get('country') or '').strip() or None
    d.notes          = (data.get('notes') or '').strip() or None

    d.step2_validated_at = now_comoros()
    d.step2_validated_by = current_user.username

    db.session.commit()
    return jsonify(d.to_dict())


@api_bp.route('/dossiers-permis/<int:dossier_id>/step2b', methods=['POST'])
@login_required
def validate_dossier_step2b(dossier_id):
    """Étape 4 — Détails du permis & Catégories autorisées. Pour un dossier
    'nouveau', nécessite que le candidat ait réussi l'examen théorique."""
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403

    d    = LicenseDossier.query.get_or_404(dossier_id)
    data = request.get_json() or {}

    if not d.step2_validated_at:
        return jsonify({'error': 'Étape 3 (informations du candidat) non validée'}), 400
    if d.dossier_type == 'nouveau' and not d.exam_passed:
        return jsonify({'error': "Le candidat doit d'abord réussir l'examen théorique avant que les détails du permis et les catégories autorisées puissent être saisis."}), 400

    from datetime import date as _date
    def parse_date(v):
        try: return _date.fromisoformat(v)
        except: return None

    d.type_permis            = data.get('type_permis') or None
    d.issue_date             = parse_date(data.get('issue_date', ''))
    d.expiry_date            = parse_date(data.get('expiry_date', ''))
    d.centre_immatriculation = (data.get('centre_immatriculation') or '').strip() or None
    d.categories             = (data.get('categories') or '').strip() or None

    import json as _json
    cat_details = data.get('category_details') or {}
    d.category_details = _json.dumps(cat_details) if cat_details else None

    d.step2b_validated_at = now_comoros()
    d.step2b_validated_by = current_user.username
    d.current_step        = 4

    db.session.commit()
    return jsonify(d.to_dict())


@api_bp.route('/dossiers-permis/<int:dossier_id>/step3', methods=['POST'])
@login_required
def validate_dossier_step3(dossier_id):
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    d = LicenseDossier.query.get_or_404(dossier_id)
    if not d.step1_validated_at:
        return jsonify({'error': 'Étape 1 non validée'}), 400
    import os, uuid as _uuid
    from werkzeug.utils import secure_filename as _sf

    file = request.files.get('photo')
    if file and file.filename:
        ext = os.path.splitext(_sf(file.filename))[1].lower()
        if ext not in ('.jpg', '.jpeg', '.png', '.webp'):
            return jsonify({'error': 'Format non supporté (jpg/png/webp)'}), 400

        filename   = f"license_{_uuid.uuid4().hex}{ext}"
        upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'license_photos')
        os.makedirs(upload_dir, exist_ok=True)

        if d.photo_filename:
            old = os.path.join(upload_dir, d.photo_filename)
            if os.path.exists(old):
                os.remove(old)

        file.save(os.path.join(upload_dir, filename))
        d.photo_filename = filename
    elif not d.photo_filename:
        return jsonify({'error': 'Photo manquante'}), 400

    d.step3_validated_at = now_comoros()
    d.step3_validated_by = current_user.username
    d.current_step       = 3
    db.session.commit()
    return jsonify(d.to_dict())


@api_bp.route('/dossiers-permis/<int:dossier_id>/step4', methods=['POST'])
@login_required
def validate_dossier_step4(dossier_id):
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    d    = LicenseDossier.query.get_or_404(dossier_id)
    data = request.get_json() or {}
    if not d.step2b_done:
        return jsonify({'error': 'Étape 4 (détails du permis) non validée'}), 400

    license_num = (data.get('license_number') or '').strip()
    if not license_num:
        return jsonify({'error': 'Numéro de permis obligatoire'}), 400
    existing = DriverLicense.query.filter_by(license_number=license_num).first()
    if d.dossier_type == 'renouvellement':
        # Pour un renouvellement, le numéro doit être EXACTEMENT celui du permis lié —
        # pas de conflit puisque c'est le même enregistrement qui sera mis à jour.
        if not existing or existing.id != d.renewal_license_id:
            return jsonify({'error': "Ce numéro ne correspond pas au permis en cours de renouvellement."}), 400
    elif existing:
        return jsonify({'error': 'Ce numéro de permis existe déjà'}), 400

    from datetime import date as _date
    def parse_date(v):
        try: return _date.fromisoformat(v)
        except: return None

    d.license_number_proposed = license_num
    d.final_status            = data.get('status') or 'actif'
    # Permit editing of personal info
    d.nom                     = (data.get('nom') or d.nom or '').strip() or None
    d.prenom                  = (data.get('prenom') or d.prenom or '').strip() or None
    d.date_naissance          = parse_date(data.get('date_naissance', '')) or d.date_naissance
    d.lieu_naissance          = (data.get('lieu_naissance') or d.lieu_naissance or '').strip() or None
    d.sexe                    = data.get('sexe') or d.sexe
    d.nationalite             = (data.get('nationalite') or d.nationalite or '').strip() or None
    d.holder_address          = (data.get('holder_address') or d.holder_address or '').strip() or None
    d.telephone               = (data.get('telephone') or d.telephone or '').strip() or None
    d.country                 = (data.get('country') or d.country or '').strip() or None
    d.centre_immatriculation  = (data.get('centre_immatriculation') or d.centre_immatriculation or '').strip() or None
    d.type_permis             = data.get('type_permis') or d.type_permis
    d.issue_date              = parse_date(data.get('issue_date', '')) or d.issue_date
    d.expiry_date             = parse_date(data.get('expiry_date', '')) or d.expiry_date
    d.categories              = (data.get('categories') or d.categories or '').strip() or None

    import json as _json
    if data.get('category_details'):
        d.category_details = _json.dumps(data['category_details'])

    d.step4_validated_at = now_comoros()
    d.step4_validated_by = current_user.username
    d.current_step       = 4
    db.session.commit()
    return jsonify(d.to_dict())


@api_bp.route('/dossiers-permis/<int:dossier_id>/step5', methods=['POST'])
@login_required
def validate_dossier_step5(dossier_id):
    """Étape 5 — Signature du Directeur Général. Ne crée pas encore le permis."""
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) != 'directeur_general':
        return jsonify({'error': 'Réservé au Directeur Général'}), 403
    d = LicenseDossier.query.get_or_404(dossier_id)
    if not d.step4_validated_at:
        return jsonify({'error': 'Étape 4 (vérification) non validée'}), 400

    d.step5_validated_at = now_comoros()
    d.step5_validated_by = current_user.username
    d.current_step       = 6  # en attente de l'impression A4
    db.session.commit()
    return jsonify(d.to_dict())


@api_bp.route('/dossiers-permis/<int:dossier_id>/step6', methods=['POST'])
@login_required
def validate_dossier_step6(dossier_id):
    """Étape 6 — Impression A4 par le Directeur Technique. Crée le permis et clôt le dossier."""
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    if current_user.role == 'dgrtr' and getattr(current_user, 'dgrtr_type', None) != 'directeur_technique':
        return jsonify({'error': 'Réservé au Directeur Technique'}), 403
    d = LicenseDossier.query.get_or_404(dossier_id)
    if not d.step5_validated_at:
        return jsonify({'error': 'Étape 5 (signature) non validée'}), 400
    if not d.license_number_proposed:
        return jsonify({'error': 'Numéro de permis manquant'}), 400

    settings = LicenseSetting.get()
    is_renewal = d.dossier_type == 'renouvellement'

    if is_renewal:
        lic = DriverLicense.query.get(d.renewal_license_id)
        if not lic or lic.license_number != d.license_number_proposed:
            return jsonify({'error': "Le permis à renouveler est introuvable ou ne correspond plus."}), 400
    else:
        if DriverLicense.query.filter_by(license_number=d.license_number_proposed).first():
            return jsonify({'error': 'Ce numéro de permis existe déjà dans le système'}), 400
        lic = DriverLicense(license_number=d.license_number_proposed, points=settings.initial_points, created_by=current_user.username)
        db.session.add(lic)

    lic.holder_name            = d.nom
    lic.holder_firstname       = d.prenom
    lic.date_of_birth          = d.date_naissance
    lic.lieu_naissance         = d.lieu_naissance
    lic.sexe                   = d.sexe
    lic.blood_group            = d.blood_group
    lic.nationalite            = d.nationalite
    lic.holder_address         = d.holder_address
    lic.holder_phone           = d.telephone
    lic.nin                    = d.nin
    lic.holder_island          = d.country
    lic.centre_immatriculation = d.centre_immatriculation
    lic.type_permis            = d.type_permis or 'permanent'
    lic.issue_date             = d.issue_date
    lic.expiry_date            = d.expiry_date
    lic.categories             = d.categories
    lic.category_details       = d.category_details
    lic.photo_filename         = d.photo_filename
    lic.status                 = d.final_status or 'actif'
    lic.notes                  = d.notes
    db.session.flush()

    missing = lic.missing_required_fields_for_print()
    if not missing:
        from app.models import SmartTechSetting
        pr = LicensePrintRequest(
            license_id   = lic.id,
            requested_by = current_user.username,
            status       = 'pending',
            unit_price   = float(SmartTechSetting.get('license_print_price', 0)),
        )
        db.session.add(pr)

    d.license_id          = lic.id
    d.step6_validated_at  = now_comoros()
    d.step6_validated_by  = current_user.username
    d.current_step        = 6
    d.status              = 'complet'
    db.session.commit()
    result = {'dossier': d.to_dict(), 'license_id': lic.id, 'license_number': lic.license_number}
    result['print_request_created'] = not missing
    if missing:
        result['print_request_missing'] = missing
    return jsonify(result)


@api_bp.route('/dossiers-permis/<int:dossier_id>/reject', methods=['POST'])
@login_required
def reject_dossier_permis(dossier_id):
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403
    d = LicenseDossier.query.get_or_404(dossier_id)
    if d.status == 'complet':
        return jsonify({'error': 'Impossible de rejeter un dossier déjà complété'}), 400
    data = request.get_json() or {}
    d.status           = 'rejete'
    d.rejected_at      = now_comoros()
    d.rejected_by      = current_user.username
    d.rejection_reason = (data.get('reason') or '').strip() or None
    db.session.commit()
    return jsonify(d.to_dict())


@api_bp.route('/dossiers-permis/<int:dossier_id>', methods=['DELETE'])
@login_required
def delete_dossier_permis(dossier_id):
    """Suppression définitive d'un dossier, réservée à l'administrateur. Les frais
    de dossier (payés ou non) disparaissent avec la ligne. Si le dossier est un
    'nouveau permis' déjà complété (Étape 6), le permis créé par ce dossier est
    supprimé avec toutes ses traces (amendes, licence pro, impressions, points).
    Pour un renouvellement, le permis existant renouvelé n'est jamais touché —
    seul le dossier (et son paiement) est supprimé."""
    if getattr(current_user, 'role', '') != 'administrateur':
        return jsonify({'error': 'Seul un administrateur peut supprimer un dossier.'}), 403

    d = LicenseDossier.query.get_or_404(dossier_id)

    license_to_delete = None
    if d.dossier_type == 'nouveau' and d.license_id:
        license_to_delete = DriverLicense.query.get(d.license_id)

    try:
        db.session.delete(d)
        db.session.flush()

        if license_to_delete:
            from app.models import LicenseEditRequest, LicenceProRequest, LicenseFine, PointReductionHistory
            lic_id = license_to_delete.id
            if license_to_delete.photo_filename:
                try:
                    from app.cloudinary_utils import delete_file as cloud_delete
                    cloud_delete(license_to_delete.photo_filename, local_folder='license_photos')
                except Exception:
                    pass
            LicensePrintRequest.query.filter_by(license_id=lic_id).delete()
            LicenseEditRequest.query.filter_by(license_id=lic_id).delete()
            LicenceProRequest.query.filter_by(license_id=lic_id).delete()
            LicenseFine.query.filter_by(license_id=lic_id).delete()
            PointReductionHistory.query.filter_by(license_id=lic_id).delete()
            # Un autre dossier de renouvellement en cours pourrait viser ce permis —
            # on le détache plutôt que de le laisser pointer vers un permis supprimé.
            LicenseDossier.query.filter_by(renewal_license_id=lic_id).update({'renewal_license_id': None})
            db.session.delete(license_to_delete)

        db.session.commit()
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500

    return jsonify({'success': True})


@api_bp.route('/dossiers-permis/<int:dossier_id>', methods=['PATCH'])
@login_required
def update_dossier_permis(dossier_id):
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403

    d    = LicenseDossier.query.get_or_404(dossier_id)
    data = request.get_json() or {}

    if data.get('doc_recu_paiement') and not d.paid:
        return jsonify({'error': "Le paiement n'a pas encore été confirmé par un agent Mobile Money."}), 400

    is_dgrtr_employe = (getattr(current_user, 'role', '') == 'dgrtr'
                         and getattr(current_user, 'dgrtr_type', None) == 'employe')
    if is_dgrtr_employe and d.dossier_type == 'nouveau':
        data['country'] = current_user.country

    for field in ('doc_autoecole', 'doc_medical', 'doc_residence',
                  'doc_fiche_individuelle', 'doc_carte_nationale', 'doc_recu_paiement'):
        if field in data:
            setattr(d, field, bool(data[field]))

    if d.dossier_type == 'nouveau' and d.doc_autoecole:
        from app.models import AutoEcole
        auto_ecole_id = data.get('auto_ecole_id', d.auto_ecole_id)
        if not auto_ecole_id:
            return jsonify({'error': "Veuillez sélectionner l'auto-école agréée."}), 400
        auto_ecole = AutoEcole.query.get(auto_ecole_id)
        if not auto_ecole or not auto_ecole.is_active:
            return jsonify({'error': "Auto-école introuvable ou inactive."}), 400
        d.auto_ecole_id = auto_ecole_id
    elif not d.doc_autoecole:
        d.auto_ecole_id = None

    if 'country' in data:
        d.country = (data.get('country') or '').strip() or None
    if 'telephone' in data:
        d.telephone = (data.get('telephone') or '').strip() or None
    if 'nin' in data:
        d.nin = (data.get('nin') or '').strip() or None

    if d.all_docs_checked and not d.step1_validated_at:
        d.dossier_number   = _generate_dossier_number()
        d.step1_validated_at = now_comoros()
        d.step1_validated_by = current_user.username
        d.current_step     = 2

    db.session.commit()
    return jsonify(d.to_dict())


@api_bp.route('/mobile-money/license-dossiers', methods=['GET'])
@login_required
def api_mm_license_dossiers_search():
    """List license dossiers awaiting payment (or awaiting the secretariat's receipt
    confirmation), for a Mobile Money agent to collect the dossier fee once the first
    5 documents have been verified. Optionally narrowed by NIN."""
    if getattr(current_user, 'role', None) != 'mobile_money_agent' or not current_user.has_mm_section('dossiers_permis'):
        return jsonify({'error': 'Accès refusé'}), 403
    nin = request.args.get('nin', '').strip()
    query = (LicenseDossier.query
             .filter(LicenseDossier.status == 'en_cours')
             .filter(LicenseDossier.step1_validated_at.is_(None)))
    query = mm_agent_island_filter(query, LicenseDossier.country)
    if nin:
        query = query.filter(LicenseDossier.nin.ilike(f'%{nin}%'))
    items = query.order_by(LicenseDossier.created_at.asc()).all()
    items = [d for d in items if d.docs_checked_before_payment]
    return jsonify([d.to_dict() for d in items])


@api_bp.route('/mobile-money/license-dossiers/<int:dossier_id>/confirm-payment', methods=['POST'])
@login_required
def api_mm_license_dossier_confirm_payment(dossier_id):
    """Mobile Money agent confirms payment of the dossier fee. The secretariat still
    has to check 'Reçu de paiement' on the dossier afterwards (once they have the
    printed receipt in hand) to actually close out step 1."""
    if getattr(current_user, 'role', None) != 'mobile_money_agent' or not current_user.has_mm_section('dossiers_permis'):
        return jsonify({'error': 'Accès refusé'}), 403
    d = LicenseDossier.query.get_or_404(dossier_id)
    if not d.docs_checked_before_payment:
        return jsonify({'error': "Les documents du dossier n'ont pas encore tous été vérifiés."}), 409
    if d.paid:
        return jsonify({'error': 'Ce dossier a déjà été payé.'}), 409

    d.paid = True
    d.paid_at = now_comoros()
    d.paid_by = current_user.username
    d.receipt_number = f'DOS-{d.id}-{int(d.paid_at.timestamp())}'
    db.session.commit()
    return jsonify(d.to_dict())


# ─────────────────────────────────────────────
#  DGRTR — Statistiques
# ─────────────────────────────────────────────

@api_bp.route('/dgrtr/stats', methods=['GET'])
@login_required
def dgrtr_stats():
    if not hasattr(current_user, 'role') or current_user.role not in ('administrateur', 'dgrtr'):
        return jsonify({'error': 'Accès refusé'}), 403

    from sqlalchemy import func, extract, case
    from datetime import timedelta

    tz_now = now_comoros()
    current_year  = tz_now.year
    current_month = tz_now.month

    # Date de complétion : step6 (nouveau workflow) ou step5 (anciens dossiers)
    completed_col = func.coalesce(LicenseDossier.step6_validated_at, LicenseDossier.step5_validated_at)

    total_dossiers   = LicenseDossier.query.count()
    total_complets   = LicenseDossier.query.filter_by(status='complet').count()
    total_rejetes    = LicenseDossier.query.filter_by(status='rejete').count()
    total_en_cours   = LicenseDossier.query.filter_by(status='en_cours').count()
    total_permanent  = LicenseDossier.query.filter(
        LicenseDossier.status == 'complet', LicenseDossier.type_permis == 'permanent').count()
    total_temporaire = LicenseDossier.query.filter(
        LicenseDossier.status == 'complet', LicenseDossier.type_permis == 'temporaire').count()
    this_month = db.session.query(func.count()).filter(
        LicenseDossier.status == 'complet',
        extract('year',  completed_col) == current_year,
        extract('month', completed_col) == current_month
    ).scalar()

    days_data = []
    for i in range(29, -1, -1):
        day = (tz_now - timedelta(days=i)).date()
        count = db.session.query(func.count()).filter(
            LicenseDossier.status == 'complet',
            func.date(completed_col) == day
        ).scalar()
        days_data.append({'date': day.strftime('%d/%m'), 'count': count})

    months_data = []
    month_names = ['Jan','Fév','Mar','Avr','Mai','Jun','Jul','Aoû','Sep','Oct','Nov','Déc']
    for m in range(1, 13):
        count = db.session.query(func.count()).filter(
            LicenseDossier.status == 'complet',
            extract('year',  completed_col) == current_year,
            extract('month', completed_col) == m
        ).scalar()
        months_data.append({'month': month_names[m - 1], 'count': count})

    year_rows = db.session.query(
        extract('year', completed_col).label('yr'),
        func.count().label('cnt')
    ).filter(
        LicenseDossier.status == 'complet',
        completed_col != None
    ).group_by('yr').order_by('yr').all()
    years_data = [{'year': int(r.yr), 'count': r.cnt} for r in year_rows]

    island_rows = db.session.query(
        LicenseDossier.country,
        func.count().label('cnt')
    ).filter(LicenseDossier.status == 'complet').group_by(LicenseDossier.country).all()
    islands_data = [{'island': r.country or 'Non spécifiée', 'count': r.cnt} for r in island_rows]

    return jsonify({
        'totals': {
            'dossiers': total_dossiers, 'complets': total_complets,
            'rejetes': total_rejetes,   'en_cours': total_en_cours,
            'permanent': total_permanent, 'temporaire': total_temporaire,
            'ce_mois': this_month,
        },
        'par_jour':   days_data,
        'par_mois':   months_data,
        'par_annee':  years_data,
        'par_ile':    islands_data,
        'current_year': current_year,
    })


@api_bp.route('/insurance/sigva-commissions')
@login_required
def api_insurance_sigva_commissions():
    """Commission data for the current insurance account (S.I.G.V.A page)."""
    from app.models import InsuranceAccount, QRCodePayment, SmartTechSetting
    from app.timezone_utils import ensure_comoros
    from datetime import timezone, timedelta
    import calendar

    if not isinstance(current_user, InsuranceAccount) or not current_user.is_active:
        return jsonify({'error': 'Accès refusé'}), 403

    ins = current_user.insurance
    if not ins:
        return jsonify({'error': 'Compagnie introuvable'}), 404

    commission_rate = int(SmartTechSetting.get('insurance_commission', 0))
    COMOROS_TZ = timezone(timedelta(hours=3))

    # Vehicles assigned to this account
    assignments = VehicleInsuranceAssignment.query.filter_by(
        insurance_account_id=current_user.id
    ).all()
    vehicle_ids = list({a.vehicle_id for a in assignments})

    # All paid QR payments for these vehicles
    if vehicle_ids:
        qr_all = QRCodePayment.query.filter(
            QRCodePayment.vehicle_id.in_(vehicle_ids),
            QRCodePayment.status == 'paid'
        ).all()
    else:
        qr_all = []

    # Determine which year to show
    today = now_comoros()
    current_year = today.year
    try:
        selected_year = int(request.args.get('year', current_year))
    except (ValueError, TypeError):
        selected_year = current_year
    # Clamp: don't go more than 5 years back or into the future
    selected_year = max(current_year - 5, min(current_year + 1, selected_year))

    MONTHS_FR = ['Janvier','Février','Mars','Avril','Mai','Juin',
                 'Juillet','Août','Septembre','Octobre','Novembre','Décembre']

    months = []
    for month_n in range(1, 13):
        month_str = f'{selected_year}-{month_n:02d}'
        last_day  = calendar.monthrange(selected_year, month_n)[1]
        m_start   = datetime(selected_year, month_n, 1, 0, 0, 0, tzinfo=COMOROS_TZ)
        m_end     = datetime(selected_year, month_n, last_day, 23, 59, 59, tzinfo=COMOROS_TZ)

        m_qr = [q for q in qr_all
                if q.paid_at and m_start <= ensure_comoros(q.paid_at) <= m_end]
        acts = sum(1 for q in m_qr if q.payment_type == 'activation')
        rens = sum(1 for q in m_qr if q.payment_type == 'renewal')
        comm = (acts + rens) * commission_rate

        rval = SmartTechSetting.get('commission_received_%s_%s' % (ins.id, month_str), '')
        confirmed = False
        confirmed_at = None
        confirmed_by = None
        if rval and rval != '0':
            confirmed = True
            parts = str(rval).split('|', 1)
            confirmed_at = parts[0]
            confirmed_by = parts[1] if len(parts) > 1 else None

        months.append({
            'month': month_str,
            'month_label': MONTHS_FR[month_n - 1],
            'activations': acts,
            'renewals': rens,
            'commission': comm,
            'confirmed': confirmed,
            'confirmed_at': confirmed_at,
            'confirmed_by': confirmed_by,
        })

    total_due = sum(m['commission'] for m in months if not m['confirmed'])
    total_confirmed = sum(m['commission'] for m in months if m['confirmed'])

    return jsonify({
        'company_name': ins.company_name,
        'island': ins.island or '',
        'commission_rate': commission_rate,
        'months': months,
        'total_due': total_due,
        'total_confirmed': total_confirmed,
        'vehicle_count': len(vehicle_ids),
        'selected_year': selected_year,
        'current_year': current_year,
    })


@api_bp.route('/vehicles/<int:vehicle_id>/attestation-data', methods=['GET'])
@jwt_required()
def get_vehicle_attestation_data(vehicle_id):
    """Return attestation template + vehicle data for the mobile officer view."""
    from app.models import InsuranceAccount

    vehicle = Vehicle.query.get_or_404(vehicle_id)

    # Find the insurance account assigned to this vehicle
    assignment = VehicleInsuranceAssignment.query.filter_by(vehicle_id=vehicle_id).first()
    account = None
    tpl = {}
    if assignment:
        account = InsuranceAccount.query.get(assignment.insurance_account_id)
        if account and account.attestation_template:
            try:
                tpl = json.loads(account.attestation_template)
            except Exception:
                tpl = {}

    # Compute auto-generated numbers (mirrors attestation-builder.js logic)
    company_name = tpl.get('company_name', '')
    if not company_name and account and account.insurance:
        company_name = account.insurance.company_name or ''

    words = re.findall(r'\w+', company_name)
    initials = ''.join(w[0].upper() for w in words if w)
    police_number = initials + str(vehicle.id).zfill(6) if initials else str(vehicle.id).zfill(6)

    insurance_id = account.id if account else 0
    insurance_year = account.created_at.strftime('%Y') if (account and account.created_at) else now_comoros().strftime('%Y')
    arrete_number = f"N°{str(insurance_id).zfill(3)}/{insurance_year}"

    today_str = now_comoros().strftime('%d/%m/%Y')
    insurance_expiry_str = vehicle.insurance_expiry.strftime('%d/%m/%Y') if vehicle.insurance_expiry else None

    vehicle_data = {
        'id': vehicle.id,
        'license_plate': vehicle.license_plate,
        'owner_name': vehicle.owner_name,
        'owner_address': vehicle.owner_address or vehicle.owner_island or '',
        'vehicle_type': vehicle.vehicle_type or '',
        'model': vehicle.model or '',
        'insurance_expiry': insurance_expiry_str,
        'today': today_str,
        'insurance_id': insurance_id,
        'insurance_year': insurance_year,
    }

    tpl.pop('logo_b64', None)  # fetched separately via /attestation-logo

    return jsonify({
        'vehicle': vehicle_data,
        'template': tpl,
        'police_number': police_number,
        'arrete_number': arrete_number,
        'has_template': bool(tpl),
    })


@api_bp.route('/vehicles/<int:vehicle_id>/attestation-logo', methods=['GET'])
@jwt_required()
def get_vehicle_attestation_logo(vehicle_id):
    """Return only logo_b64 for the attestation — fetched separately so the main data loads fast."""
    from app.models import InsuranceAccount

    Vehicle.query.get_or_404(vehicle_id)
    assignment = VehicleInsuranceAssignment.query.filter_by(vehicle_id=vehicle_id).first()
    if not assignment:
        return jsonify({'logo_b64': None})

    account = InsuranceAccount.query.get(assignment.insurance_account_id)
    if not account or not account.attestation_template:
        return jsonify({'logo_b64': None})

    try:
        tpl = json.loads(account.attestation_template)
        return jsonify({'logo_url': tpl.get('logo_url'), 'logo_b64': tpl.get('logo_b64')})
    except Exception:
        return jsonify({'logo_url': None, 'logo_b64': None})


@api_bp.route('/vehicles/<int:vehicle_id>/attestation-html', methods=['GET'])
@jwt_required()
def get_vehicle_attestation_html(vehicle_id):
    """Return a self-contained HTML page for the mobile WebView — same visual as the web maquette."""
    import os
    from flask import Response, current_app
    from app.models import InsuranceAccount

    vehicle = Vehicle.query.get_or_404(vehicle_id)

    assignment = VehicleInsuranceAssignment.query.filter_by(vehicle_id=vehicle_id).first()
    account = None
    tpl = {}
    if assignment:
        account = InsuranceAccount.query.get(assignment.insurance_account_id)
        if account and account.attestation_template:
            try:
                tpl = json.loads(account.attestation_template)
            except Exception:
                tpl = {}

    company_name = tpl.get('company_name', '')
    if not company_name and account and account.insurance:
        company_name = account.insurance.company_name or ''
    words = re.findall(r'\w+', company_name)
    initials = ''.join(w[0].upper() for w in words if w)
    police_number = initials + str(vehicle.id).zfill(6) if initials else str(vehicle.id).zfill(6)
    insurance_id = account.id if account else 0
    insurance_year = account.created_at.strftime('%Y') if (account and account.created_at) else now_comoros().strftime('%Y')

    vehicle_data = {
        'id': vehicle.id,
        'license_plate': vehicle.license_plate,
        'owner_name': vehicle.owner_name,
        'owner_address': vehicle.owner_address or vehicle.owner_island or '',
        'vehicle_type': vehicle.vehicle_type or '',
        'model': vehicle.model or '',
        'insurance_expiry': vehicle.insurance_expiry.strftime('%d/%m/%Y') if vehicle.insurance_expiry else '—',
        'today': now_comoros().strftime('%d/%m/%Y'),
        'insurance_id': insurance_id,
        'insurance_year': insurance_year,
    }

    builder_path = os.path.join(current_app.root_path, 'static', 'js', 'attestation-builder.js')
    with open(builder_path, 'r', encoding='utf-8') as f:
        builder_js = f.read()

    # Strip logo — sent separately via postMessage after page loads
    tpl.pop('logo_b64', None)

    vehicle_json = json.dumps(vehicle_data, ensure_ascii=False)
    tpl_json = json.dumps(tpl, ensure_ascii=False)

    html = f"""<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
* {{ box-sizing: border-box; margin: 0; padding: 0; }}
html, body {{
    background: #f0f0f0;
    overflow: hidden;
    width: 100vw;
    height: 100vh;
}}
#card-container {{
    display: flex;
    justify-content: center;
    align-items: center;
    width: 100vw;
    height: 100vh;
}}
#card-container > * {{
    transform-origin: center center;
    flex-shrink: 0;
}}
</style>
</head>
<body>
<div id="card-container"></div>
<script>
window.VEHICLE = {vehicle_json};
window.TPL = {tpl_json};
</script>
<script>
{builder_js}
</script>
<script>
var _container = document.getElementById('card-container');

function _rotateCard() {{
    var cardEl = _container.firstElementChild;
    if (!cardEl) return;
    /* Natural card: ~680px wide, ~400px tall.
       After rotate(90deg): visual width = card height, visual height = card width.
       Scale so the rotated card fills the viewport width. */
    var cw = cardEl.offsetWidth;
    var ch = cardEl.offsetHeight;
    var vw = window.innerWidth;
    var vh = window.innerHeight;
    var scale = Math.min(vw / ch, vh / cw) * 0.97;
    cardEl.style.transform = 'rotate(90deg) scale(' + scale + ')';
}}

document.addEventListener('DOMContentLoaded', function() {{
    _container.innerHTML = window.buildAttestationHTML(window.TPL, window.VEHICLE);
    _rotateCard();
}});

function _applyLogo(data) {{
    if (!data || data === 'null') return;
    try {{
        var parsed = JSON.parse(data);
        if (parsed.logo_url) window.TPL.logo_url = parsed.logo_url;
        if (parsed.logo_b64) window.TPL.logo_b64 = parsed.logo_b64;
    }} catch(e) {{
        // legacy: plain base64 string
        window.TPL.logo_b64 = data;
    }}
    _container.innerHTML = window.buildAttestationHTML(window.TPL, window.VEHICLE);
    _rotateCard();
}}
document.addEventListener('message', function(e) {{ _applyLogo(e.data); }});
window.addEventListener('message', function(e) {{ _applyLogo(e.data); }});
</script>
</body>
</html>"""

    return Response(html, mimetype='text/html; charset=utf-8')


@api_bp.route('/vehicles/<int:vehicle_id>/technical-inspection-attestation-html', methods=['GET'])
@jwt_required()
def get_technical_inspection_attestation_html(vehicle_id):
    """Return the technical-inspection (Visite Technique) attestation HTML for the
    mobile police app WebView — same document as the citizen app / web print."""
    from flask import Response, render_template
    from app.models import TechnicalInspection, CarteGriseSetting, TECHNICAL_INSPECTION_ITEMS, TECHNICAL_INSPECTION_SCORE_MAX

    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Forbidden"}), 403

    vehicle = Vehicle.query.get_or_404(vehicle_id)

    insp = (TechnicalInspection.query
            .filter_by(vehicle_id=vehicle.id, status='approved', smarttech_print_validated=True, payment_status='paid')
            .order_by(TechnicalInspection.issued_at.desc())
            .first())
    if not insp:
        pending_payment = (TechnicalInspection.query
                            .filter_by(vehicle_id=vehicle.id, status='approved', payment_status='unpaid')
                            .first())
        if pending_payment:
            return jsonify({'error': "Le paiement de la visite technique doit être effectué avant de pouvoir consulter l'attestation."}), 404
        pending_validation = (TechnicalInspection.query
                              .filter_by(vehicle_id=vehicle.id, status='approved', smarttech_print_validated=False, payment_status='paid')
                              .first())
        if pending_validation:
            return jsonify({'error': "Cette attestation est en attente de validation par SmartTech avant de pouvoir être consultée."}), 404
        return jsonify({'error': "Aucune attestation de visite technique disponible pour ce véhicule."}), 404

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

    html = render_template('citizen_visite_technique_attestation.html',
                           vehicle=vehicle, insp=insp,
                           cg_settings=cg_settings,
                           now_comoros=now_comoros,
                           checklist_items=TECHNICAL_INSPECTION_ITEMS,
                           checklist_result=json.loads(insp.checklist) if insp.checklist else {},
                           score_max=TECHNICAL_INSPECTION_SCORE_MAX,
                           vehicle_qr_data_uri=vehicle_qr_data_uri)
    return Response(html, mimetype='text/html; charset=utf-8')


# ── Vehicle Warnings (Avertissements) ────────────────────────────────────────

@api_bp.route('/vehicles/<int:vehicle_id>/warnings', methods=['GET', 'POST'])
@jwt_required()
def vehicle_warnings(vehicle_id):
    """List or create warnings for a vehicle element found non-compliant after
    its technical inspection was approved (e.g. a headlight later found broken).
    Never touches the TechnicalInspection checklist — this is a separate,
    purely informational record for other officers scanning the vehicle."""
    from app.models import VehicleWarning, TECHNICAL_INSPECTION_ITEMS

    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Forbidden"}), 403

    vehicle = Vehicle.query.get_or_404(vehicle_id)

    if request.method == 'GET':
        warnings = (VehicleWarning.query
                    .filter_by(vehicle_id=vehicle.id, resolved_at=None)
                    .order_by(VehicleWarning.issued_at.desc())
                    .all())
        return jsonify([w.to_dict() for w in warnings])

    data = request.get_json() or {}
    item_key = (data.get('item_key') or '').strip()
    valid_keys = {k for k, _ in TECHNICAL_INSPECTION_ITEMS}
    if item_key not in valid_keys:
        return jsonify({"error": "Élément invalide."}), 400

    already_warned = VehicleWarning.query.filter_by(vehicle_id=vehicle.id, item_key=item_key, resolved_at=None).first()
    if already_warned:
        return jsonify({"error": "Cet élément a déjà un avertissement actif pour ce véhicule."}), 400

    warning = VehicleWarning(
        vehicle_id=vehicle.id,
        item_key=item_key,
        description=(data.get('description') or '').strip() or None,
        issued_by=user.username,
    )
    db.session.add(warning)
    db.session.commit()

    try:
        from app.push_notifications import send_warning_notification, send_async, ref
        send_async(send_warning_notification, ref(vehicle), warning.to_dict())
    except Exception as e:
        print(f"Warning: could not send push notification for warning {warning.id}: {e}")

    return jsonify({"success": True, "warning": warning.to_dict()}), 201


@api_bp.route('/vehicles/<int:vehicle_id>/warnings/<int:warning_id>/resolve', methods=['POST'])
@jwt_required()
def resolve_vehicle_warning(vehicle_id, warning_id):
    """An officer at the vehicle submits evidence (mandatory photo, optional note)
    that the element was repaired. This does NOT clear the warning yet — it stays
    visible on the vehicle detail screen and citizen dashboard until a reviewing
    officer checks the evidence and validates it from the Avertissements page."""
    import os, uuid
    from werkzeug.utils import secure_filename
    from app.models import VehicleWarning

    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Forbidden"}), 403

    warning = VehicleWarning.query.filter_by(id=warning_id, vehicle_id=vehicle_id).first_or_404()
    if warning.resolved_at:
        return jsonify({"error": "Cet avertissement est déjà résolu."}), 400
    if warning.repair_submitted_at:
        return jsonify({"error": "Une confirmation de réparation est déjà en attente de validation pour cet avertissement."}), 400

    note = (request.form.get('note') or '').strip()

    photo_filename = None
    photo_url_direct = request.form.get('photo_url')
    if photo_url_direct and photo_url_direct.startswith('https://'):
        photo_filename = photo_url_direct
    else:
        photo_file = request.files.get('photo')
        if not photo_file or not photo_file.filename:
            return jsonify({"error": "Une photo de la réparation est requise."}), 400
        if photo_file and photo_file.filename:
            if not photo_file.content_type.startswith('image/'):
                return jsonify({"error": "Fichier image invalide."}), 400
            from app.cloudinary_utils import is_cloudinary_enabled, upload_file as cloud_upload
            if is_cloudinary_enabled():
                photo_filename = cloud_upload(photo_file, 'warning_photos')
            else:
                upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'warning_photos')
                os.makedirs(upload_dir, exist_ok=True)
                ext = secure_filename(photo_file.filename).rsplit('.', 1)[-1] if '.' in photo_file.filename else 'jpg'
                photo_filename = f"{uuid.uuid4()}.{ext}"
                photo_file.save(os.path.join(upload_dir, photo_filename))

    warning.repair_submitted_by = user.username
    warning.repair_submitted_at = now_comoros()
    warning.resolution_note = note or None
    warning.resolution_photo_filename = photo_filename
    db.session.commit()
    return jsonify({"success": True, "warning": warning.to_dict()})


@api_bp.route('/warnings', methods=['GET'])
@jwt_required()
def list_warnings():
    """List recent vehicle warnings, scoped to the officer's island like other patrol lists."""
    from app.models import VehicleWarning

    uid = get_jwt_identity()
    user = User.query.get(int(uid))
    if not user or user.role not in ['policier', 'administrateur']:
        return jsonify({"error": "Forbidden"}), 403

    query = VehicleWarning.query.filter_by(resolved_at=None).join(Vehicle)
    if user.role == 'policier' and user.country:
        query = query.filter(Vehicle.owner_island == user.country)

    warnings = query.order_by(VehicleWarning.issued_at.desc()).limit(200).all()
    return jsonify([w.to_dict() for w in warnings])


# ── Cloudinary direct-upload signature ───────────────────────────────────────

@api_bp.route('/cloudinary-signature', methods=['GET'])
@jwt_required()
def cloudinary_signature():
    """Return a signed upload token so mobile apps can upload directly to Cloudinary.
    Query param: folder=fine_photos|photo_submissions|identity_documents|...
    Only active when USE_CLOUDINARY=true; returns 503 otherwise.
    """
    from app.cloudinary_utils import is_cloudinary_enabled, _configure
    if not is_cloudinary_enabled():
        return jsonify({'error': 'Cloudinary not enabled on this server'}), 503

    _configure()
    import cloudinary
    import time, hashlib

    folder = request.args.get('folder', 'misc')
    allowed = {'fine_photos', 'photo_submissions', 'identity_documents', 'license_photos', 'signatures', 'vehicle_transfers', 'warning_photos'}
    if folder not in allowed:
        return jsonify({'error': 'Invalid folder'}), 400

    timestamp = int(time.time())
    cloud_folder = f'brigade/{folder}'
    params_to_sign = f'folder={cloud_folder}&timestamp={timestamp}'
    api_secret = cloudinary.config().api_secret
    signature = hashlib.sha1(f'{params_to_sign}{api_secret}'.encode()).hexdigest()

    return jsonify({
        'cloud_name': cloudinary.config().cloud_name,
        'api_key': cloudinary.config().api_key,
        'timestamp': timestamp,
        'signature': signature,
        'folder': cloud_folder,
        'upload_url': f'https://api.cloudinary.com/v1_1/{cloudinary.config().cloud_name}/auto/upload',
    })
