import logging
from datetime import datetime, timedelta, timezone

from sqlmodel import select

from app.core.database import DBSession
from app.main_app.common import get_or_create_deal
from app.main_app.models import Admin, Company, Contact, Deal
from app.tc2.api import get_client
from app.tc2.models import TCAdmin, TCClient, TCRecipient

logger = logging.getLogger('hermes.tc2')

COMPANY_SYNCABLE_FIELDS = {
    'pay0_dt',
    'pay1_dt',
    'pay3_dt',
    'card_saved_dt',
    'price_plan',
    'email_confirmed_dt',
    'gclid',
    'gclid_expiry_dt',
    'signup_email',
    'signup_phone',
    'tc2_status',
    'narc',
    'receive_marketing_emails',
    'operate_as_ea',
    'paid_invoice_count',
    'signup_questionnaire',
}


def _update_syncable_fields(company: Company, tc_client: TCClient):
    """
    Update only syncable fields for an existing company.
    This prevents the 3-hourly TC2 webhook job from overwriting fields that may have been
    updated in Pipedrive. Only fields in COMPANY_SYNCABLE_FIELDS will be updated.
    """
    for field in COMPANY_SYNCABLE_FIELDS:
        tc2_field = 'status' if field == 'tc2_status' else field
        value = getattr(tc_client.meta_agency, tc2_field)
        setattr(company, field, value)


def _close_open_deals_if_narc_or_terminated(company: Company, db: DBSession):
    """
    Close all open deals for a company if it's marked as NARC or terminated.
    """
    if company.narc or company.tc2_status == 'terminated':
        open_deals = db.exec(select(Deal).where(Deal.company_id == company.id, Deal.status == Deal.STATUS_OPEN)).all()
        for deal in open_deals:
            deal.status = Deal.STATUS_LOST
            db.add(deal)
        if open_deals:
            db.commit()
            logger.info(
                f'Closed {len(open_deals)} open deals for company {company.id} (narc={company.narc}, status={company.tc2_status})'
            )


def _copy_questionnaire_to_open_deals(company: Company, db: DBSession):
    """
    Copy the company's signup questionnaire onto its open deals. TC2 saves the questionnaire in a second write after
    the agency exists, so the first webhook has already created the deal without it. Closed deals are left as they are.
    """
    open_deals = db.exec(select(Deal).where(Deal.company_id == company.id, Deal.status == Deal.STATUS_OPEN)).all()
    for deal in open_deals:
        deal.signup_questionnaire = company.signup_questionnaire
        db.add(deal)
    if open_deals:
        logger.info(f'Copied the signup questionnaire of company {company.id} to deals {[d.id for d in open_deals]}')


def _copy_tc2_status_to_open_deals(company: Company, db: DBSession):
    """
    Copy the company's TC2 status onto its open deals, as the deal's copy is otherwise only set when the deal is
    created. Closed deals are left as they are.
    """
    open_deals = db.exec(select(Deal).where(Deal.company_id == company.id, Deal.status == Deal.STATUS_OPEN)).all()
    for deal in open_deals:
        deal.tc2_status = company.tc2_status
        db.add(deal)
    if open_deals:
        logger.info(
            f'Copied tc2_status {company.tc2_status} of company {company.id} to deals {[d.id for d in open_deals]}'
        )


async def get_or_create_company_from_tc2(tc2_cligency_id: int, db: DBSession) -> Company:
    """
    Get or create a company from TC2 data.
    Fetches full client data from TC2 API.
    """
    company = db.exec(select(Company).where(Company.tc2_cligency_id == tc2_cligency_id)).one_or_none()

    if company:
        return company

    # Fetch from TC2 API without holding DB session
    tc_client_data = await get_client(tc2_cligency_id)
    tc_client = TCClient(**tc_client_data)

    # Now process with DB
    company = await process_tc_client(tc_client, db)

    return company


async def process_tc_client(tc_client: TCClient, db: DBSession, create_deal: bool = True) -> Company:
    """
    Process TC2 client data and create/update Company and Contacts.

    Args:
        tc_client: Validated TC2 client data
        db: Database session
        create_deal: Whether to create a deal (default True, False for support calls)

    Returns:
        Created or updated Company
    """
    # Get or create company
    company = db.exec(select(Company).where(Company.tc2_cligency_id == tc_client.id)).one_or_none()

    # Get admin relationships
    sales_person = None
    support_person = None
    bdr_person = None
    primary_contact = None

    logger.info(
        f'Processing client {tc_client.id}: sales_person_id={tc_client.sales_person_id}, support_person_id={tc_client.associated_admin_id}, bdr_person_id={tc_client.bdr_person_id}'
    )

    if tc_client.sales_person_id:
        sales_person = db.exec(select(Admin).where(Admin.tc2_admin_id == tc_client.sales_person_id)).one_or_none()

    if tc_client.associated_admin_id:
        support_person = db.exec(select(Admin).where(Admin.tc2_admin_id == tc_client.associated_admin_id)).one_or_none()

    if tc_client.bdr_person_id:
        bdr_person = db.exec(select(Admin).where(Admin.tc2_admin_id == tc_client.bdr_person_id)).one_or_none()
        if not bdr_person:
            logger.warning(f'BDR person {tc_client.bdr_person_id} not found for client {tc_client.id}')
    else:
        logger.info(f'Client {tc_client.id} has no bdr_person_id in TC2 data')

    if not sales_person:
        logger.error(f'Sales person {tc_client.sales_person_id} not found for client {tc_client.id}')
        # You may want to handle this differently - perhaps assign to a default admin
        return None

    # Get extra attributes and map to company fields
    extra_attrs_dict = {}
    if tc_client.extra_attrs:
        for attr in tc_client.extra_attrs:
            extra_attrs_dict[attr.machine_name] = attr.value

    if company:
        old_questionnaire = company.signup_questionnaire
        old_tc2_status = company.tc2_status
        _update_syncable_fields(company, tc_client)
        # Copied before the deals are closed, so a terminated company's lost deals say terminated too
        if company.tc2_status != old_tc2_status:
            _copy_tc2_status_to_open_deals(company, db)
        _close_open_deals_if_narc_or_terminated(company, db)
        if company.signup_questionnaire and company.signup_questionnaire != old_questionnaire:
            _copy_questionnaire_to_open_deals(company, db)

        # handle extra attrs
        if 'utm_source' in extra_attrs_dict:
            company.utm_source = extra_attrs_dict['utm_source']
        if 'utm_campaign' in extra_attrs_dict:
            company.utm_campaign = extra_attrs_dict['utm_campaign']
        if 'estimated_monthly_income' in extra_attrs_dict:
            company.estimated_income = extra_attrs_dict['estimated_monthly_income']

        db.add(company)
        db.commit()
        db.refresh(company)
        if tc_client.meta_agency.admins is not None:
            sync_tc2_admins(company, tc_client.meta_agency.admins, db)
    else:
        # Create new company
        company = Company(
            name=tc_client.meta_agency.name[:255],
            tc2_agency_id=tc_client.meta_agency.id,
            tc2_cligency_id=tc_client.id,
            tc2_status=tc_client.meta_agency.status,
            country=tc_client.meta_agency.country,
            website=tc_client.meta_agency.website,
            paid_invoice_count=tc_client.meta_agency.paid_invoice_count,
            price_plan=tc_client.meta_agency.price_plan,
            narc=tc_client.meta_agency.narc or False,
            receive_marketing_emails=tc_client.meta_agency.receive_marketing_emails or False,
            operate_as_ea=tc_client.meta_agency.operate_as_ea,
            pay0_dt=tc_client.meta_agency.pay0_dt,
            pay1_dt=tc_client.meta_agency.pay1_dt,
            pay3_dt=tc_client.meta_agency.pay3_dt,
            card_saved_dt=tc_client.meta_agency.card_saved_dt,
            email_confirmed_dt=tc_client.meta_agency.email_confirmed_dt,
            gclid=tc_client.meta_agency.gclid,
            gclid_expiry_dt=tc_client.meta_agency.gclid_expiry_dt,
            signup_email=tc_client.meta_agency.signup_email,
            signup_phone=tc_client.meta_agency.signup_phone,
            utm_source=extra_attrs_dict.get('utm_source'),
            utm_campaign=extra_attrs_dict.get('utm_campaign'),
            signup_questionnaire=tc_client.meta_agency.signup_questionnaire,
            estimated_income=extra_attrs_dict.get('estimated_monthly_income'),
            created=tc_client.meta_agency.created,
            sales_person_id=sales_person.id,
            support_person_id=support_person.id if support_person else None,
            bdr_person_id=bdr_person.id if bdr_person else None,
        )
        db.add(company)
        db.commit()
        db.refresh(company)
        if tc_client.meta_agency.admins is not None:
            primary_contact = sync_tc2_admins(company, tc_client.meta_agency.admins, db)
        else:
            for i, recipient in enumerate(tc_client.paid_recipients):
                contact = await process_tc_recipient(recipient, company, db, tc_client.user.email, tc_client.user.phone)
                if i == 0:
                    primary_contact = contact

    # Create deal if requested and conditions are met
    if create_deal and not company.narc:
        # Determine if we should create a deal based on company status and age
        should_create_deal = (
            tc_client.meta_agency.status in [Company.STATUS_PENDING_EMAIL_CONF, Company.STATUS_TRIAL]
            and tc_client.meta_agency.created > datetime.now(timezone.utc) - timedelta(days=90)
            and tc_client.meta_agency.paid_invoice_count == 0
            and tc_client.sales_person_id is not None
        )

        if should_create_deal:
            try:
                deal = await get_or_create_deal(company, primary_contact, db)
                logger.info(f'Deal {deal.id} created/found for company {company.id}')
            except Exception as e:
                logger.error(f'Failed to create deal for company {company.id}: {e}')

    return company


def sync_tc2_admins(company: Company, admins: list[TCAdmin], db: DBSession) -> Contact | None:
    """
    Make the company's contacts match the admins TC2 lists for it, and return the first admin's contact (TC2 lists
    owners first) for a new deal.

    An admin's contact is found by their TC2 admin id, then by email, and a contact is created for an admin with
    neither. The id is looked up across every company, as sales can move a person to another org in Pipedrive, and
    that contact stays where sales put it. An id TC2 now sends with a different email is a new person (the
    Administrator moved onto another user, or the user's email changed), so the old contact loses the id. Sales own
    a contact's details once it exists, so a found contact only gets its TC2 admin id, email and tc2_admin_active. A
    contact of the company TC2 manages (one with a TC2 id or a tc2_admin_active) that isn't listed gets
    tc2_admin_active False, which is how Pipedrive shows they're no longer an admin. Contacts the callbooker or
    Pipedrive made are left alone until an admin's email matches one.
    """
    contacts = db.exec(
        select(Contact).where(Contact.company_id == company.id).order_by(Contact.is_deleted, Contact.id)
    ).all()
    admin_contacts = db.exec(select(Contact).where(Contact.tc2_admin_id.in_([admin.id for admin in admins]))).all()
    by_admin_id = {c.tc2_admin_id: c for c in admin_contacts}
    by_email = {}
    for contact in contacts:
        if contact.email:
            by_email.setdefault(contact.email.lower(), contact)

    listed_contact_ids = set()
    first_contact = None
    for admin in admins:
        contact = by_admin_id.get(admin.id)
        if contact and contact.tc2_admin_email and contact.tc2_admin_email.lower() != admin.email.lower():
            contact.tc2_admin_id = None
            contact.tc2_admin_active = False
            db.add(contact)
            # Flushed now, as the unique tc2_admin_id may go onto another contact in this same loop
            db.flush()
            contact = None
        contact = contact or by_email.get(admin.email.lower())
        if contact:
            contact.tc2_admin_id = admin.id
            listed_contact_ids.add(contact.id)
        else:
            contact = Contact(
                company_id=company.id,
                tc2_admin_id=admin.id,
                first_name=admin.first_name[:255] if admin.first_name else None,
                last_name=admin.last_name[:255],
                email=admin.email[:255],
                phone=admin.phone[:255] if admin.phone else None,
                country=company.country,
            )
        contact.tc2_admin_email = admin.email[:255]
        contact.tc2_admin_active = True
        db.add(contact)
        db.flush()
        if first_contact is None:
            first_contact = contact

    for contact in contacts:
        managed_by_tc2 = contact.tc2_admin_id or contact.tc2_sr_id or contact.tc2_admin_active is not None
        if contact.id not in listed_contact_ids and managed_by_tc2:
            contact.tc2_admin_active = False
            db.add(contact)
    db.commit()
    logger.info(f'Synced {len(admins)} TC2 admins to the contacts of company {company.id}')
    return first_contact


async def process_tc_recipient(
    recipient: TCRecipient, company: Company, db: DBSession, user_email: str = None, user_phone: str = None
) -> Contact:
    """
    Process TC2 recipient (contact) data.

    Args:
        recipient: TC2 recipient data
        company: Company the contact belongs to
        db: Database session
        user_email: Fallback email from TC2 user if recipient has none
        user_phone: Fallback phone from TC2 user if recipient has none

    Returns:
        Created or updated Contact
    """
    contact = db.exec(select(Contact).where(Contact.tc2_sr_id == recipient.id)).one_or_none()

    # Use recipient email/phone if available, otherwise fallback to user email/phone
    contact_email = recipient.email or user_email
    contact_phone = user_phone  # Recipients don't have phone, always use user phone

    if not contact:
        # Create new contact
        contact = Contact(
            tc2_sr_id=recipient.id,
            first_name=recipient.first_name[:255] if recipient.first_name else None,
            last_name=recipient.last_name[:255] if recipient.last_name else None,
            email=contact_email[:255] if contact_email else None,
            phone=contact_phone[:255] if contact_phone else None,
            country=company.country,
            company_id=company.id,
        )
        db.add(contact)
        db.commit()
        db.refresh(contact)

    # we return contact back without updating it if it already exists

    return contact
