import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlmodel import select

from app.core.database import DBSession
from app.main_app.common import get_or_create_deal
from app.main_app.models import Admin, Company, Contact, Deal, Meeting
from app.tc2.api import get_client
from app.tc2.models import TCClient, TCRecipient

logger = logging.getLogger('hermes.tc2')

# How recently a company must have booked a sales call for a signup to be linked to it by name alone
LINK_BY_NAME_WITHIN = timedelta(days=90)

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


def _open_deals(company: Company, db: DBSession) -> list[Deal]:
    """The company's open deals"""
    return list(db.exec(select(Deal).where(Deal.company_id == company.id, Deal.status == Deal.STATUS_OPEN)).all())


def _close_open_deals_if_narc_or_terminated(company: Company, db: DBSession, was_narc: bool) -> None:
    """
    Close all open deals for a company that is terminated, or that has just been marked NARC. A NARC company that
    booked a sales call keeps its Pipedrive org, so deals sales reopen or add on it afterwards are left open.
    """
    if (company.narc and not was_narc) or company.tc2_status == Company.STATUS_TERMINATED:
        open_deals = _open_deals(company, db)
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
    open_deals = _open_deals(company, db)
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
    open_deals = _open_deals(company, db)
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

    is_newly_linked = False
    if not company:
        company = _find_unlinked_company(tc_client, db)
        if company:
            _link_company(company, tc_client, support_person, bdr_person, db)
            is_newly_linked = True

    # Get extra attributes and map to company fields
    extra_attrs_dict = {}
    if tc_client.extra_attrs:
        for attr in tc_client.extra_attrs:
            extra_attrs_dict[attr.machine_name] = attr.value

    if company:
        old_questionnaire = company.signup_questionnaire
        old_tc2_status = company.tc2_status
        was_narc = company.narc
        _update_syncable_fields(company, tc_client)
        # Copied before the deals are closed, so a terminated company's lost deals say terminated too
        if company.tc2_status != old_tc2_status:
            _copy_tc2_status_to_open_deals(company, db)
        _close_open_deals_if_narc_or_terminated(company, db, was_narc)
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
        if is_newly_linked:
            primary_contact = await _process_tc_recipients(tc_client, company, db)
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
        # should be done only once during company creation
        primary_contact = await _process_tc_recipients(tc_client, company, db)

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
            # A booking's deal that was lost or won doesn't stand for the trial
            deal_filters = {'status': Deal.STATUS_OPEN} if is_newly_linked else {}
            try:
                deal = await get_or_create_deal(company, primary_contact, db, **deal_filters)
                logger.info(f'Deal {deal.id} created/found for company {company.id}')
            except Exception as e:
                logger.error(f'Failed to create deal for company {company.id}: {e}')

    return company


def _find_unlinked_company(tc_client: TCClient, db: DBSession) -> Company | None:
    """
    The company a call booking made for a new TC2 client, so the signup doesn't make a second one. It is the company of
    the newest live contact with the owner's email, else the one company with the same name, ignoring case, that
    booked a sales call in the last LINK_BY_NAME_WITHIN; two or more with that name match none. Only live companies
    that booked a call and have no TC2 client are looked at, and none for a NARC or terminated client.
    """
    if tc_client.meta_agency.narc or tc_client.meta_agency.status == Company.STATUS_TERMINATED:
        return None
    unlinked = select(Company).where(
        Company.tc2_cligency_id.is_(None), Company.is_deleted.is_(False), Company.has_booked_call.is_(True)
    )
    if tc_client.user.email:
        company = db.exec(
            unlinked.join(Contact, Contact.company_id == Company.id)
            .where(Contact.is_deleted.is_(False), func.lower(Contact.email) == func.lower(tc_client.user.email))
            .order_by(Contact.id.desc())
            .limit(1)
        ).first()
        if company:
            logger.info(f'Linking company {company.id} to TC2 client {tc_client.id} by the owner email')
            return company
    recent_sales_call = (
        select(Meeting.id)
        .where(
            Meeting.company_id == Company.id,
            Meeting.meeting_type == Meeting.TYPE_SALES,
            Meeting.created > datetime.now(timezone.utc) - LINK_BY_NAME_WITHIN,
        )
        .exists()
    )
    named = db.exec(
        unlinked.where(recent_sales_call, func.lower(Company.name) == func.lower(tc_client.meta_agency.name[:255]))
        .order_by(Company.id)
        .limit(2)
    ).all()
    if len(named) == 1:
        logger.info(f'Linking company {named[0].id} to TC2 client {tc_client.id} by name')
        return named[0]
    elif named:
        logger.info(f'Not linking TC2 client {tc_client.id} by name: companies {[c.id for c in named]} share it')
    return None


def _link_company(
    company: Company, tc_client: TCClient, support_person: Admin | None, bdr_person: Admin | None, db: DBSession
) -> None:
    """
    Give a company found by _find_unlinked_company its TC2 client. It keeps its name and sales person, which sales
    own, and gets TC2's country, website, support person and BDR where it has none, as do its open deals, one of which
    becomes the trial's deal. It takes TC2's created date, as a new company would, which the support round-robin reads.
    """
    company.tc2_cligency_id = tc_client.id
    company.tc2_agency_id = tc_client.meta_agency.id
    company.created = tc_client.meta_agency.created
    company.country = company.country or tc_client.meta_agency.country
    company.website = company.website or tc_client.meta_agency.website
    if not company.support_person_id and support_person:
        company.support_person_id = support_person.id
    if not company.bdr_person_id and bdr_person:
        company.bdr_person_id = bdr_person.id
    open_deals = _open_deals(company, db)
    for deal in open_deals:
        deal.support_person_id = deal.support_person_id or company.support_person_id
        deal.bdr_person_id = deal.bdr_person_id or company.bdr_person_id
        deal.website = deal.website or company.website
        db.add(deal)


async def _process_tc_recipients(tc_client: TCClient, company: Company, db: DBSession) -> Contact | None:
    """Get or create a contact for each of the client's paid recipients, returning the first one's for a new deal"""
    primary_contact = None
    for i, recipient in enumerate(tc_client.paid_recipients):
        contact = await process_tc_recipient(recipient, company, db, tc_client.user.email, tc_client.user.phone)
        if i == 0:
            primary_contact = contact
    return primary_contact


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
    # a contact already linked to the TC2 student is returned as it is
    contact = db.exec(select(Contact).where(Contact.tc2_sr_id == recipient.id)).one_or_none()

    # Use recipient email/phone if available, otherwise fallback to user email/phone
    contact_email = recipient.email or user_email
    contact_phone = user_phone  # Recipients don't have phone, always use user phone

    if not contact and contact_email:
        # The booker's contact on a company just linked to the TC2 client, which takes TC2's name and phone only where
        # it has none
        contact = db.exec(
            select(Contact)
            .where(
                Contact.company_id == company.id,
                Contact.tc2_sr_id.is_(None),
                Contact.is_deleted.is_(False),
                func.lower(Contact.email) == func.lower(contact_email),
            )
            .order_by(Contact.id.desc())
            .limit(1)
        ).first()
        if contact:
            contact.tc2_sr_id = recipient.id
            contact.first_name = contact.first_name or (recipient.first_name[:255] if recipient.first_name else None)
            contact.last_name = contact.last_name or (recipient.last_name[:255] if recipient.last_name else None)
            contact.phone = contact.phone or (contact_phone[:255] if contact_phone else None)
            db.add(contact)
            db.commit()
            db.refresh(contact)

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

    return contact
