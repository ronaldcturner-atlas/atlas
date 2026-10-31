import hashlib
import json
import re
from io import BytesIO

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation

from apps.domains.models import (
    AuditEvent,
    Domain,
    DomainMembership,
    OrganizationMembership,
    Organization,
    Region,
    RoleTemplate,
)
from apps.domains.permissions import DEFAULT_ROLE_DEFINITIONS

from .models import AccountSecurityState, Physician, UserOnboardingImport


BASE_HEADERS = (
    'First Name',
    'Last Name',
    'Display Name',
    'Email',
    'Phone',
    'Organization User ID',
)
ACCESS_NONE = 'none'
ACCESS_VIEW_ONLY = 'view_only'
ACCESS_CLINICAL = 'clinically_active'
MAX_FILE_SIZE = 5 * 1024 * 1024
MAX_ROWS = 2000


@transaction.atomic
def create_organization(*, name, setup_contact_email=''):
    normalized_name = _clean_text(name)
    normalized_email = _clean_email(setup_contact_email)
    if not normalized_name:
        raise ValueError('Organization name is required.')
    if normalized_email:
        try:
            validate_email(normalized_email)
        except ValidationError as exc:
            raise ValueError('Enter a valid setup contact email address.') from exc
    if Organization.objects.filter(name__iexact=normalized_name).exists():
        raise ValueError('An Organization with this name already exists.')
    organization = Organization.objects.create(
        name=normalized_name,
        setup_contact_email=normalized_email,
    )
    region = Region.objects.create(organization=organization, name=normalized_name)
    for system_key, role_name, permissions in DEFAULT_ROLE_DEFINITIONS:
        RoleTemplate.objects.create(
            region=region,
            name=role_name,
            system_key=system_key,
            permissions=sorted(permissions),
            notification_defaults={},
            active=True,
        )
    Domain.objects.create(region=region, name='Physician')
    return organization


def domain_header(domain):
    return f'Access — {domain.region.name} — {domain.name} [{domain.id}]'


def organization_domains(organization):
    return list(
        Domain.objects.filter(
            region__organization=organization,
            region__active=True,
            active=True,
        ).select_related('region').order_by('region__name', 'name', 'id')
    )


def _clean_text(value):
    if value is None:
        return ''
    return ' '.join(str(value).strip().split())


def _clean_email(value):
    return str(value or '').strip().lower()


def _clean_org_user_id(value):
    return str(value or '').strip()


def _clean_phone(value):
    raw = str(value or '').strip()
    if not raw:
        return '', None
    digits = re.sub(r'\D', '', raw)
    if len(digits) != 10:
        return '', 'Enter a ten-digit US phone number without an extension.'
    return f'{digits[:3]}.{digits[3:6]}.{digits[6:]}', None


def _access_value(value):
    normalized = _clean_text(value).casefold().replace('-', ' ').replace('_', ' ')
    normalized = ' '.join(normalized.split())
    if normalized in {'', 'none'}:
        return ACCESS_NONE
    if normalized == 'view only':
        return ACCESS_VIEW_ONLY
    if normalized == 'clinically active':
        return ACCESS_CLINICAL
    return None


def build_template(organization):
    domains = organization_domains(organization)
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = 'Users'
    headers = [*BASE_HEADERS, *(domain_header(domain) for domain in domains)]
    worksheet.append(headers)
    header_fill = PatternFill('solid', fgColor='1F4E78')
    for cell in worksheet[1]:
        cell.font = Font(color='FFFFFF', bold=True)
        cell.fill = header_fill
        cell.alignment = Alignment(wrap_text=True, vertical='center')
    worksheet.freeze_panes = 'A2'
    worksheet.auto_filter.ref = f'A1:{worksheet.cell(1, len(headers)).coordinate}'
    widths = [18, 18, 20, 32, 18, 22] + [30] * len(domains)
    for index, width in enumerate(widths, start=1):
        worksheet.column_dimensions[worksheet.cell(1, index).column_letter].width = width
    worksheet.row_dimensions[1].height = 42
    access_validation = DataValidation(
        type='list',
        formula1='"None,View only,Clinically active"',
        allow_blank=True,
    )
    access_validation.error = 'Choose None, View only, or Clinically active.'
    access_validation.errorTitle = 'Invalid Domain access'
    worksheet.add_data_validation(access_validation)
    if domains:
        start = worksheet.cell(2, len(BASE_HEADERS) + 1).coordinate
        end = worksheet.cell(MAX_ROWS + 1, len(headers)).coordinate
        access_validation.add(f'{start}:{end}')
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def parse_workbook(uploaded_file, organization):
    if not uploaded_file.name.lower().endswith('.xlsx'):
        raise ValueError('Upload the ATLAS .xlsx onboarding template.')
    content = uploaded_file.read(MAX_FILE_SIZE + 1)
    if len(content) > MAX_FILE_SIZE:
        raise ValueError('The onboarding workbook cannot exceed 5 MB.')
    try:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise ValueError('ATLAS could not read this Excel workbook.') from exc
    if 'Users' not in workbook.sheetnames:
        raise ValueError('The workbook must contain the Users sheet from the ATLAS template.')
    worksheet = workbook['Users']
    headers = [_clean_text(cell.value) for cell in next(worksheet.iter_rows(min_row=1, max_row=1))]
    domains = organization_domains(organization)
    expected_headers = [*BASE_HEADERS, *(domain_header(domain) for domain in domains)]
    if headers != expected_headers:
        raise ValueError(
            'This workbook does not match the current template for the selected organization. '
            'Download a new template and copy the user data into it.'
        )
    domain_columns = list(zip(domains, range(len(BASE_HEADERS), len(expected_headers))))
    rows = []
    for row_number, values in enumerate(
        worksheet.iter_rows(min_row=2, values_only=True),
        start=2,
    ):
        if row_number > MAX_ROWS + 1:
            raise ValueError(f'An onboarding import may contain at most {MAX_ROWS} users.')
        if not any(value not in (None, '') for value in values):
            continue
        values = list(values) + [None] * max(0, len(expected_headers) - len(values))
        phone, phone_error = _clean_phone(values[4])
        accesses = {
            str(domain.id): _access_value(values[column_index])
            for domain, column_index in domain_columns
        }
        rows.append({
            'row_number': row_number,
            'first_name': _clean_text(values[0]),
            'last_name': _clean_text(values[1]),
            'display_name': _clean_text(values[2]),
            'email': _clean_email(values[3]),
            'phone': phone,
            'phone_error': phone_error,
            'organization_user_id': _clean_org_user_id(values[5]),
            'accesses': accesses,
        })
    return content, rows


def _role_for(domain, system_key):
    return RoleTemplate.objects.filter(
        region=domain.region,
        system_key=system_key,
        active=True,
    ).first()


def _warning(code, message):
    return {'code': code, 'message': message}


def _error(code, message):
    return {'code': code, 'message': message}


def build_preview(organization, source_rows):
    from apps.scheduling.models import ContractUserAssignment

    domains = organization_domains(organization)
    domains_by_id = {str(domain.id): domain for domain in domains}
    seen_emails = set()
    seen_org_ids = set()
    preview_rows = []

    for source in source_rows:
        row = dict(source)
        errors = []
        warnings = []
        email = row['email']
        if not email:
            errors.append(_error('email_required', 'Email is required.'))
        else:
            try:
                validate_email(email)
            except ValidationError:
                errors.append(_error('invalid_email', 'Enter a valid email address.'))
            if email in seen_emails:
                errors.append(_error('duplicate_email', 'Each email may appear only once in the workbook.'))
            seen_emails.add(email)
        if row.get('phone_error'):
            errors.append(_error('invalid_phone', row['phone_error']))

        org_user_id = row['organization_user_id']
        if org_user_id:
            if org_user_id in seen_org_ids:
                errors.append(_error(
                    'duplicate_organization_user_id',
                    'Organization User ID must be unique in this workbook.',
                ))
            seen_org_ids.add(org_user_id)

        users = list(User.objects.filter(Q(email__iexact=email) | Q(username__iexact=email))) if email else []
        unique_users = {user.id: user for user in users}
        if len(unique_users) > 1:
            errors.append(_error(
                'ambiguous_global_email',
                'More than one global account uses this email. ATLAS Support must resolve it before import.',
            ))
        user = next(iter(unique_users.values()), None) if len(unique_users) == 1 else None
        membership = (
            OrganizationMembership.objects.filter(organization=organization, user=user).first()
            if user else None
        )
        physician = getattr(user, 'physician', None) if user else None

        if user is None:
            if not row['first_name']:
                errors.append(_error('first_name_required', 'First Name is required for a new account.'))
            if not row['last_name']:
                errors.append(_error('last_name_required', 'Last Name is required for a new account.'))
            action = 'create_new_account'
            action_label = 'Create new ATLAS account'
        elif membership is None:
            action = 'add_existing_account'
            action_label = 'Add existing account to this organization'
        else:
            action = 'update_existing_member'
            action_label = 'Update existing organization member'

        if user:
            if row['first_name'] and row['first_name'] != user.first_name:
                warnings.append(_warning(
                    'global_first_name_differs',
                    'First Name differs from the established global account and will not be overwritten.',
                ))
            if row['last_name'] and row['last_name'] != user.last_name:
                warnings.append(_warning(
                    'global_last_name_differs',
                    'Last Name differs from the established global account and will not be overwritten.',
                ))
            if row['phone'] and physician and row['phone'] != physician.phone_number:
                warnings.append(_warning(
                    'global_phone_differs',
                    'Phone differs from the established global account and will not be overwritten.',
                ))
            warnings.append(_warning(
                'existing_global_account',
                'An established ATLAS account with this exact email will be reused.',
            ))

        if org_user_id:
            conflicting_membership = OrganizationMembership.objects.filter(
                organization=organization,
                organization_user_id=org_user_id,
            ).exclude(user=user).first()
            if conflicting_membership:
                errors.append(_error(
                    'organization_user_id_in_use',
                    'Organization User ID is already assigned to another user.',
                ))

        requested_clinical_ids = [
            domain_id for domain_id, access in row['accesses'].items()
            if access == ACCESS_CLINICAL
        ]
        invalid_access_ids = [
            domain_id for domain_id, access in row['accesses'].items()
            if access is None or domain_id not in domains_by_id
        ]
        if invalid_access_ids:
            errors.append(_error(
                'invalid_domain_access',
                'Every Domain access value must be None, View only, or Clinically active.',
            ))
        if len(requested_clinical_ids) > 1:
            errors.append(_error(
                'multiple_clinical_domains',
                'A user may be clinically active in no more than one Domain.',
            ))

        existing_clinical_memberships = list(
            DomainMembership.objects.filter(
                user=user,
                active=True,
                clinically_active=True,
                domain__region__organization=organization,
            ).select_related('domain__region')
        ) if user else []
        if requested_clinical_ids and any(
            str(existing.domain_id) not in requested_clinical_ids
            for existing in existing_clinical_memberships
        ):
            errors.append(_error(
                'existing_other_clinical_domain',
                'The user is already clinically active in another Domain in this organization.',
            ))

        domain_actions = []
        for domain_id, access in row['accesses'].items():
            if access in {None, ACCESS_NONE} or domain_id not in domains_by_id:
                continue
            domain = domains_by_id[domain_id]
            current = DomainMembership.objects.filter(domain=domain, user=user).select_related('role_template').first() if user else None
            if access == ACCESS_VIEW_ONLY:
                if current and (
                    current.clinically_active
                    or (current.role_template and current.role_template.system_key != 'view_only')
                ):
                    warnings.append(_warning(
                        f'higher_access_preserved_{domain.id}',
                        f'{domain.region.name} — {domain.name}: existing higher access will be preserved.',
                    ))
                    outcome = 'preserve_existing_access'
                elif current:
                    outcome = 'unchanged_view_only'
                else:
                    outcome = 'add_view_only'
                if _role_for(domain, 'view_only') is None:
                    errors.append(_error(
                        f'missing_view_only_role_{domain.id}',
                        f'{domain.region.name} — {domain.name} has no active View Only role.',
                    ))
            else:
                has_contract = bool(
                    physician
                    and ContractUserAssignment.objects.filter(
                        physician=physician,
                        domain=domain,
                        contract__active=True,
                    ).exists()
                )
                account_ready = bool(user and user.is_active and physician and physician.active)
                outcome = 'activate_clinically' if has_contract and account_ready else 'request_clinical_activation'
                if not has_contract:
                    warnings.append(_warning(
                        f'needs_contract_{domain.id}',
                        f'{domain.region.name} — {domain.name}: clinical activation will wait for a Contract.',
                    ))
                if not account_ready:
                    warnings.append(_warning(
                        f'pending_setup_{domain.id}',
                        f'{domain.region.name} — {domain.name}: clinical activation will wait for account setup.',
                    ))
                if _role_for(domain, 'staff_physician') is None:
                    errors.append(_error(
                        f'missing_clinical_role_{domain.id}',
                        f'{domain.region.name} — {domain.name} has no active Staff Physician role.',
                    ))
            domain_actions.append({
                'domain_id': domain.id,
                'region_name': domain.region.name,
                'domain_name': domain.name,
                'access': access,
                'outcome': outcome,
            })

        existing_display = membership.display_name if membership else ''
        desired_display = row['display_name'] or row['last_name'] or (user.last_name if user else '')
        org_fields_change = bool(
            membership
            and (
                (desired_display and desired_display != existing_display)
                or (org_user_id and org_user_id != membership.organization_user_id)
            )
        )
        meaningful_domain_change = any(
            item['outcome'] not in {'unchanged_view_only', 'preserve_existing_access'}
            for item in domain_actions
        )
        if membership and not org_fields_change and not meaningful_domain_change:
            action = 'unchanged'
            action_label = 'Unchanged'

        preview_rows.append({
            **{key: row[key] for key in (
                'row_number', 'first_name', 'last_name', 'display_name', 'email',
                'phone', 'organization_user_id', 'accesses',
            )},
            'matched_user_id': user.id if user else None,
            'matched_membership_id': membership.id if membership else None,
            'action': action,
            'action_label': action_label,
            'desired_display_name': desired_display,
            'domain_actions': domain_actions,
            'warnings': warnings,
            'errors': errors,
        })

    # Duplicate organization-specific display names are warnings only when the
    # workbook asks for clinical activity in the same Domain.
    for domain in domains:
        display_rows = {}
        for row in preview_rows:
            if row['accesses'].get(str(domain.id)) != ACCESS_CLINICAL:
                continue
            key = row['desired_display_name'].casefold()
            if not key:
                continue
            display_rows.setdefault(key, []).append(row)
        for rows in display_rows.values():
            if len(rows) <= 1:
                continue
            for row in rows:
                row['warnings'].append(_warning(
                    f'duplicate_display_name_{domain.id}',
                    f'{domain.region.name} — {domain.name}: another imported clinical user has the same Display Name.',
                ))
        existing_memberships = DomainMembership.objects.filter(
            domain=domain,
            active=True,
            clinically_active=True,
        ).select_related('user').prefetch_related('user__organization_memberships')
        for existing in existing_memberships:
            organization_membership = next((
                item for item in existing.user.organization_memberships.all()
                if item.organization_id == organization.id
            ), None)
            existing_display = (
                organization_membership.display_name
                if organization_membership and organization_membership.display_name
                else existing.user.last_name or existing.user.get_full_name()
            ).casefold()
            for row in preview_rows:
                if row['accesses'].get(str(domain.id)) != ACCESS_CLINICAL:
                    continue
                if row['matched_user_id'] == existing.user_id:
                    continue
                if row['desired_display_name'].casefold() == existing_display:
                    row['warnings'].append(_warning(
                        f'duplicate_existing_display_name_{domain.id}',
                        f'{domain.region.name} — {domain.name}: an existing clinical user has the same Display Name.',
                    ))

    error_count = sum(len(row['errors']) for row in preview_rows)
    warning_count = sum(len(row['warnings']) for row in preview_rows)
    counts = {
        'create_new_account': sum(row['action'] == 'create_new_account' for row in preview_rows),
        'add_existing_account': sum(row['action'] == 'add_existing_account' for row in preview_rows),
        'update_existing_member': sum(row['action'] == 'update_existing_member' for row in preview_rows),
        'unchanged': sum(row['action'] == 'unchanged' for row in preview_rows),
        'warnings': warning_count,
        'errors': error_count,
        'total': len(preview_rows),
    }
    plan_payload = [
        {
            'email': row['email'],
            'matched_user_id': row['matched_user_id'],
            'matched_membership_id': row['matched_membership_id'],
            'action': row['action'],
            'desired_display_name': row['desired_display_name'],
            'organization_user_id': row['organization_user_id'],
            'domain_actions': sorted(row['domain_actions'], key=lambda item: item['domain_id']),
            'errors': sorted(row['errors'], key=lambda item: item['code']),
            'warnings': sorted(row['warnings'], key=lambda item: item['code']),
        }
        for row in preview_rows
    ]
    signature = hashlib.sha256(
        json.dumps(plan_payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    ).hexdigest()
    return {
        'organization': {'id': organization.id, 'name': organization.name},
        'rows': preview_rows,
        'counts': counts,
        'has_errors': bool(error_count),
        'has_warnings': bool(warning_count),
        'plan_signature': signature,
        'source_rows': source_rows,
    }


def validate_import(organization, actor, uploaded_file):
    content, source_rows = parse_workbook(uploaded_file, organization)
    preview = build_preview(organization, source_rows)
    batch = UserOnboardingImport.objects.create(
        organization=organization,
        actor=actor,
        source_filename=uploaded_file.name[:255],
        source_sha256=hashlib.sha256(content).hexdigest(),
        preview=preview,
    )
    return batch


def _serialize_batch(batch):
    return {
        'id': batch.id,
        'organization_id': batch.organization_id,
        'organization_name': batch.organization.name,
        'actor_name': batch.actor.get_full_name() or batch.actor.email,
        'status': batch.status,
        'source_filename': batch.source_filename,
        'preview': batch.preview,
        'result': batch.result,
        'created_at': batch.created_at.isoformat(),
        'applied_at': batch.applied_at.isoformat() if batch.applied_at else None,
        'undone_at': batch.undone_at.isoformat() if batch.undone_at else None,
    }


def serialize_batch(batch):
    return _serialize_batch(batch)


def apply_import(batch, actor, acknowledge_warnings=False):
    from apps.scheduling.models import ContractUserAssignment

    with transaction.atomic():
        batch = UserOnboardingImport.objects.select_for_update().select_related('organization', 'actor').get(id=batch.id)
        if batch.status != UserOnboardingImport.Status.VALIDATED:
            raise ValueError('Only a validated onboarding import can be applied.')
        refreshed = build_preview(batch.organization, batch.preview.get('source_rows', []))
        if refreshed['plan_signature'] != batch.preview.get('plan_signature'):
            batch.preview = refreshed
            batch.save(update_fields=['preview'])
            raise RuntimeError('ATLAS data changed after validation. Review the refreshed preview before applying.')
        if refreshed['has_errors']:
            raise ValueError('Resolve every blocking error before applying this import.')
        if refreshed['has_warnings'] and not acknowledge_warnings:
            raise PermissionError('Acknowledge the import warnings before applying this import.')

        undo = {
            'created_user_ids': [],
            'created_organization_membership_ids': [],
            'created_domain_membership_ids': [],
            'updated_organization_memberships': [],
            'updated_domain_memberships': [],
        }
        result_rows = []
        for row in refreshed['rows']:
            if row['action'] == 'unchanged':
                result_rows.append({
                    'row_number': row['row_number'],
                    'email': row['email'],
                    'display_name': row['desired_display_name'],
                    'status': 'unchanged',
                    'detail': 'No changes were needed.',
                })
                continue

            user = User.objects.filter(id=row['matched_user_id']).first() if row['matched_user_id'] else None
            created_user = user is None
            if created_user:
                user = User(
                    username=row['email'],
                    email=row['email'],
                    first_name=row['first_name'],
                    last_name=row['last_name'],
                    is_active=False,
                )
                user.set_unusable_password()
                user.save()
                physician = Physician.objects.create(
                    user=user,
                    display_name=row['desired_display_name'],
                    phone_number=row['phone'],
                    active=False,
                )
                AccountSecurityState.objects.get_or_create(user=user)
                undo['created_user_ids'].append(user.id)
            else:
                physician, _created = Physician.objects.get_or_create(
                    user=user,
                    defaults={
                        'display_name': row['desired_display_name'],
                        'phone_number': row['phone'],
                        'active': user.is_active,
                    },
                )

            membership = OrganizationMembership.objects.filter(
                organization=batch.organization,
                user=user,
            ).first()
            if membership is None:
                membership = OrganizationMembership.objects.create(
                    organization=batch.organization,
                    user=user,
                    display_name=row['desired_display_name'],
                    organization_user_id=row['organization_user_id'],
                    onboarding_status=(
                        OrganizationMembership.OnboardingStatus.PENDING_SETUP
                        if not user.is_active
                        else OrganizationMembership.OnboardingStatus.ACTIVE
                    ),
                )
                undo['created_organization_membership_ids'].append(membership.id)
            else:
                previous = {
                    'id': membership.id,
                    'display_name': membership.display_name,
                    'organization_user_id': membership.organization_user_id,
                    'onboarding_status': membership.onboarding_status,
                    'active': membership.active,
                }
                changed = False
                if row['desired_display_name'] and membership.display_name != row['desired_display_name']:
                    membership.display_name = row['desired_display_name']
                    changed = True
                if row['organization_user_id'] and membership.organization_user_id != row['organization_user_id']:
                    membership.organization_user_id = row['organization_user_id']
                    changed = True
                if not membership.active:
                    membership.active = True
                    changed = True
                if changed:
                    undo['updated_organization_memberships'].append(previous)
                    membership.save()

            domain_results = []
            for action in row['domain_actions']:
                domain = Domain.objects.select_related('region').get(
                    id=action['domain_id'],
                    region__organization=batch.organization,
                )
                current = DomainMembership.objects.filter(domain=domain, user=user).first()
                if action['outcome'] in {'unchanged_view_only', 'preserve_existing_access'}:
                    domain_results.append({**action, 'status': 'preserved'})
                    continue
                if action['access'] == ACCESS_VIEW_ONLY:
                    role = _role_for(domain, 'view_only')
                    desired = {
                        'role': DomainMembership.Role.VIEW_ONLY,
                        'role_template': role,
                        'clinically_active': False,
                        'clinical_activation_requested': False,
                        'active': True,
                    }
                else:
                    role = _role_for(domain, 'staff_physician')
                    has_contract = ContractUserAssignment.objects.filter(
                        physician=physician,
                        domain=domain,
                        contract__active=True,
                    ).exists()
                    activate_now = bool(has_contract and user.is_active and physician.active)
                    desired = {
                        'role': DomainMembership.Role.STAFF_PHYSICIAN,
                        'role_template': role,
                        'clinically_active': activate_now,
                        'clinical_activation_requested': not activate_now,
                        'active': True,
                    }
                if current is None:
                    current = DomainMembership.objects.create(domain=domain, user=user, **desired)
                    undo['created_domain_membership_ids'].append(current.id)
                else:
                    undo['updated_domain_memberships'].append({
                        'id': current.id,
                        'role': current.role,
                        'role_template_id': current.role_template_id,
                        'clinically_active': current.clinically_active,
                        'clinical_activation_requested': current.clinical_activation_requested,
                        'active': current.active,
                    })
                    for field, value in desired.items():
                        setattr(current, field, value)
                    current.save()
                domain_results.append({
                    **action,
                    'status': (
                        'clinically_active'
                        if current.clinically_active
                        else 'needs_contract_or_setup'
                        if current.clinical_activation_requested
                        else 'view_only'
                    ),
                })

            AuditEvent.objects.create(
                organization=batch.organization,
                actor=actor,
                target_user=user,
                action='user_onboarding_import_applied',
                details={
                    'import_id': batch.id,
                    'row_number': row['row_number'],
                    'account_created': created_user,
                    'organization_membership_created': membership.id in undo['created_organization_membership_ids'],
                    'domain_results': domain_results,
                },
            )
            result_rows.append({
                'row_number': row['row_number'],
                'email': row['email'],
                'display_name': membership.display_name,
                'status': (
                    'pending_setup' if membership.onboarding_status == OrganizationMembership.OnboardingStatus.PENDING_SETUP
                    else 'established_account_added' if row['action'] == 'add_existing_account'
                    else 'updated'
                ),
                'domain_results': domain_results,
            })

        result = {
            'rows': result_rows,
            'counts': {
                'total': len(result_rows),
                'pending_setup': sum(row['status'] == 'pending_setup' for row in result_rows),
                'established_account_added': sum(row['status'] == 'established_account_added' for row in result_rows),
                'updated': sum(row['status'] == 'updated' for row in result_rows),
                'unchanged': sum(row['status'] == 'unchanged' for row in result_rows),
            },
        }
        batch.status = UserOnboardingImport.Status.APPLIED
        batch.preview = refreshed
        batch.result = result
        batch.undo_payload = undo
        batch.applied_at = timezone.now()
        batch.save(update_fields=['status', 'preview', 'result', 'undo_payload', 'applied_at'])
        AuditEvent.objects.create(
            organization=batch.organization,
            actor=actor,
            action='user_onboarding_import_completed',
            details={'import_id': batch.id, 'counts': result['counts']},
        )
        return batch


def _undo_blockers(batch):
    from apps.scheduling.models import (
        ContractUserAssignment,
        ScheduleRequest,
        ScheduleShiftAssignment,
    )

    payload = batch.undo_payload or {}
    user_ids = payload.get('created_user_ids', [])
    domain_membership_ids = payload.get('created_domain_membership_ids', [])
    updated_domain_membership_ids = [
        item['id'] for item in payload.get('updated_domain_memberships', [])
    ]
    organization_membership_ids = payload.get('created_organization_membership_ids', [])
    organization_membership_ids += [
        item['id'] for item in payload.get('updated_organization_memberships', [])
    ]
    domain_user_ids = list(
        DomainMembership.objects.filter(
            id__in=[*domain_membership_ids, *updated_domain_membership_ids],
        ).values_list('user_id', flat=True)
    )
    organization_user_ids = list(
        OrganizationMembership.objects.filter(
            id__in=organization_membership_ids,
        ).values_list('user_id', flat=True)
    )
    affected_user_ids = set(user_ids) | set(domain_user_ids) | set(organization_user_ids)
    physician_ids = list(Physician.objects.filter(user_id__in=affected_user_ids).values_list('id', flat=True))
    organization_domain_ids = Domain.objects.filter(
        region__organization=batch.organization,
    ).values_list('id', flat=True)
    blockers = []
    if ContractUserAssignment.objects.filter(
        physician_id__in=physician_ids,
        domain_id__in=organization_domain_ids,
    ).exists():
        blockers.append('One or more imported users now has a Contract assignment.')
    if ScheduleRequest.objects.filter(
        physician_id__in=physician_ids,
        schedule_block__domain_id__in=organization_domain_ids,
    ).exists():
        blockers.append('One or more imported users now has a schedule request.')
    if ScheduleShiftAssignment.objects.filter(
        physician_id__in=physician_ids,
        shift_instance__schedule_version__domain_id__in=organization_domain_ids,
    ).exists():
        blockers.append('One or more imported users now has a schedule assignment.')
    return blockers


def undo_import(batch, actor):
    blockers = _undo_blockers(batch)
    if blockers:
        raise RuntimeError(' '.join(blockers))
    with transaction.atomic():
        batch = UserOnboardingImport.objects.select_for_update().select_related('organization').get(id=batch.id)
        if batch.status != UserOnboardingImport.Status.APPLIED:
            raise ValueError('Only an applied onboarding import can be undone.')
        payload = batch.undo_payload or {}
        for previous in payload.get('updated_domain_memberships', []):
            DomainMembership.objects.filter(id=previous['id']).update(
                role=previous['role'],
                role_template_id=previous['role_template_id'],
                clinically_active=previous['clinically_active'],
                clinical_activation_requested=previous['clinical_activation_requested'],
                active=previous['active'],
            )
        DomainMembership.objects.filter(id__in=payload.get('created_domain_membership_ids', [])).delete()
        for previous in payload.get('updated_organization_memberships', []):
            OrganizationMembership.objects.filter(id=previous['id']).update(
                display_name=previous['display_name'],
                organization_user_id=previous['organization_user_id'],
                onboarding_status=previous['onboarding_status'],
                active=previous['active'],
            )
        OrganizationMembership.objects.filter(
            id__in=payload.get('created_organization_membership_ids', []),
        ).delete()
        for user_id in payload.get('created_user_ids', []):
            user = User.objects.filter(id=user_id, is_active=False).first()
            if user and not user.organization_memberships.exists() and not user.domain_memberships.exists():
                user.delete()
        batch.status = UserOnboardingImport.Status.UNDONE
        batch.undone_at = timezone.now()
        batch.save(update_fields=['status', 'undone_at'])
        AuditEvent.objects.create(
            organization=batch.organization,
            actor=actor,
            action='user_onboarding_import_undone',
            details={'import_id': batch.id},
        )
        return batch


def build_results_workbook(batch):
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = 'Import Results'
    headers = ['Row', 'Email', 'Display Name', 'Status', 'Details']
    worksheet.append(headers)
    for cell in worksheet[1]:
        cell.font = Font(color='FFFFFF', bold=True)
        cell.fill = PatternFill('solid', fgColor='1F4E78')
    for row in batch.result.get('rows', []):
        domain_details = '; '.join(
            f"{item['region_name']} — {item['domain_name']}: {item['status'].replace('_', ' ')}"
            for item in row.get('domain_results', [])
        )
        worksheet.append([
            row.get('row_number'),
            row.get('email'),
            row.get('display_name'),
            row.get('status', '').replace('_', ' ').title(),
            row.get('detail') or domain_details,
        ])
    worksheet.freeze_panes = 'A2'
    for column, width in {'A': 10, 'B': 32, 'C': 24, 'D': 26, 'E': 70}.items():
        worksheet.column_dimensions[column].width = width
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
