"""
A company that books a sales call before signing up already has a Hermes company, made by the callbooker with no TC2
client. Its signup webhook links that company rather than making a second one.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, call, patch

import pytest
from dirty_equals import IsInt, IsPartialDict, IsStr
from fastapi.testclient import TestClient
from sqlmodel import select

from app.core.config import settings
from app.core.database import DBSession
from app.main_app.models import Admin, Company, Contact, Deal, Meeting, Pipeline
from app.pipedrive.field_mappings import COMPANY_PD_FIELD_MAP, DEAL_PD_FIELD_MAP
from tests.factories import AdminFactory, CompanyFactory, ContactFactory, DealFactory, MeetingFactory
from tests.helpers import tc2_webhook

SUPPORT_TC2_ADMIN_ID = 21
BDR_TC2_ADMIN_ID = 22


@pytest.fixture
def rep(db: DBSession) -> Admin:
    """The sales person who took the booked call, who isn't the one TC2 assigned"""
    return AdminFactory.create_with_db(db, tc2_admin_id=20)


@pytest.fixture
def support(db: DBSession) -> Admin:
    """The support person TC2 assigned"""
    return AdminFactory.create_with_db(db, tc2_admin_id=SUPPORT_TC2_ADMIN_ID, is_support_person=True)


@pytest.fixture
def bdr(db: DBSession) -> Admin:
    """The BDR TC2 assigned"""
    return AdminFactory.create_with_db(db, tc2_admin_id=BDR_TC2_ADMIN_ID)


@pytest.fixture
def client_data(test_admin, support, bdr) -> dict:
    """The TC2 Client webhook subject for Dino Tutors' signup, a new trial company"""
    return {
        'model': 'Client',
        'id': 123,
        'meta_agency': {
            'id': 456,
            'name': 'Dino Tutors',
            'country': 'United Kingdom (GB)',
            'website': 'https://dinotutors.com',
            'status': 'trial',
            'paid_invoice_count': 0,
            'created': datetime.now(timezone.utc).isoformat(),
            'price_plan': 'monthly-payg',
        },
        'user': {'first_name': None, 'last_name': 'Dino Tutors', 'email': 'olive@dinotutors.com', 'phone': '+4411'},
        'status': 'live',
        'sales_person': {'id': test_admin.tc2_admin_id},
        'associated_admin': {'id': SUPPORT_TC2_ADMIN_ID},
        'bdr_person': {'id': BDR_TC2_ADMIN_ID},
        'paid_recipients': [{'id': 789, 'first_name': 'Olive', 'last_name': 'Owner', 'email': None}],
    }


def post_client_webhook(client: TestClient, client_data: dict) -> None:
    """Send TC2's Client webhook for the signup"""
    data = {'events': [{'action': 'CREATED_A_CLIENT', 'verb': 'verb', 'subject': client_data}], '_request_time': 1}
    r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(data))
    assert r.status_code == 200
    assert r.json() == {'status': 'ok'}


COMPANY_FIELDS = {
    'id',
    'name',
    'country',
    'website',
    'tc2_cligency_id',
    'tc2_agency_id',
    'tc2_status',
    'has_booked_call',
    'sales_person_id',
    'support_person_id',
    'bdr_person_id',
}


def companies(db: DBSession) -> list[dict]:
    """Every company, oldest first"""
    db.expire_all()
    return [c.model_dump(include=COMPANY_FIELDS) for c in db.exec(select(Company).order_by(Company.id)).all()]


def company_dict(**kwargs) -> dict:
    """A company as companies() gives it: booked, with no TC2 client, support person or BDR"""
    return {
        'id': IsInt(),
        'name': 'Dino Tutors',
        'country': 'GB',
        'website': None,
        'tc2_cligency_id': None,
        'tc2_agency_id': None,
        'tc2_status': Company.STATUS_PENDING_EMAIL_CONF,
        'has_booked_call': True,
        'sales_person_id': None,
        'support_person_id': None,
        'bdr_person_id': None,
        **kwargs,
    }


def linked_dict(**kwargs) -> dict:
    """A company as companies() gives it once it has the signup's TC2 client"""
    return company_dict(
        **{
            'website': 'https://dinotutors.com',
            'tc2_cligency_id': 123,
            'tc2_agency_id': 456,
            'tc2_status': Company.STATUS_TRIAL,
            **kwargs,
        }
    )


def created_dict(test_admin: Admin, support: Admin, bdr: Admin) -> dict:
    """The company the signup makes when nothing is linked"""
    return linked_dict(
        has_booked_call=False, sales_person_id=test_admin.id, support_person_id=support.id, bdr_person_id=bdr.id
    )


def contacts(db: DBSession, company_id: int) -> list[dict]:
    """The company's contacts, oldest first"""
    db.expire_all()
    return [
        c.model_dump(include={'id', 'first_name', 'last_name', 'email', 'phone', 'tc2_sr_id', 'is_deleted'})
        for c in db.exec(select(Contact).where(Contact.company_id == company_id).order_by(Contact.id)).all()
    ]


def contact_dict(**kwargs) -> dict:
    """A contact as contacts() gives it, made by ContactFactory and not yet the owner's"""
    return {
        'id': IsInt(),
        'first_name': 'Test',
        'last_name': IsStr(),
        'email': None,
        'phone': None,
        'tc2_sr_id': None,
        'is_deleted': False,
        **kwargs,
    }


def owner_dict(**kwargs) -> dict:
    """The owner's contact as contacts() gives it, made from the signup's student"""
    return {
        'id': IsInt(),
        'first_name': 'Olive',
        'last_name': 'Owner',
        'email': 'olive@dinotutors.com',
        'phone': '+4411',
        'tc2_sr_id': 789,
        'is_deleted': False,
        **kwargs,
    }


def deals(db: DBSession) -> list[dict]:
    """Every deal, oldest first"""
    db.expire_all()
    fields = {'id', 'company_id', 'contact_id', 'status', 'tc2_status', 'support_person_id', 'bdr_person_id', 'website'}
    return [d.model_dump(include=fields) for d in db.exec(select(Deal).order_by(Deal.id)).all()]


def deal_dict(**kwargs) -> dict:
    """A deal as deals() gives it: open, with no TC2 status, support person, BDR or website"""
    return {
        'id': IsInt(),
        'status': Deal.STATUS_OPEN,
        'tc2_status': None,
        'support_person_id': None,
        'bdr_person_id': None,
        'website': None,
        **kwargs,
    }


def book_call(db: DBSession, company: Company, contact: Contact, rep: Admin, days_ago: int = 1, **kwargs) -> Meeting:
    """A call the contact booked with the rep, the given number of days ago"""
    return MeetingFactory.create_with_db(
        db,
        company_id=company.id,
        contact_id=contact.id,
        admin_id=rep.id,
        created=datetime.now(timezone.utc) - timedelta(days=days_ago),
        **kwargs,
    )


def booked_company(db: DBSession, rep: Admin, **kwargs) -> Company:
    """A company the callbooker made for Dino Tutors yesterday, whose booker isn't the owner"""
    company = CompanyFactory.create_with_db(
        db, **{'name': 'Dino Tutors', 'has_booked_call': True, 'sales_person_id': rep.id, **kwargs}
    )
    book_call(db, company, ContactFactory.create_with_db(db, company_id=company.id, email='sue@dinotutors.com'), rep)
    return company


def booked_company_with_deal(
    db: DBSession, rep: Admin, pipeline: Pipeline, deal_status: str = Deal.STATUS_OPEN
) -> tuple[Company, Contact, Deal]:
    """A company the callbooker made for Dino Tutors, with the owner's contact and the booking's deal"""
    booked = CompanyFactory.create_with_db(db, name='Dino Tutors', has_booked_call=True, sales_person_id=rep.id)
    booker = ContactFactory.create_with_db(db, company_id=booked.id, email='olive@dinotutors.com')
    deal = DealFactory.create_with_db(
        db,
        company_id=booked.id,
        admin_id=rep.id,
        contact_id=booker.id,
        pipeline_id=pipeline.id,
        stage_id=pipeline.dft_entry_stage_id,
        status=deal_status,
    )
    return booked, booker, deal


@patch('app.tc2.views.sync_company_to_pipedrive', new_callable=AsyncMock)
class TestLinkCallbookerCompany:
    """A signup is linked to the company its booking made, and only when that company is surely theirs"""

    async def test_booked_company_found_by_email_is_linked(
        self, mock_sync, client, db, test_admin, test_pipeline, rep, support, client_data
    ):
        """
        The company whose contact has the owner's email gets the TC2 client, TC2's status and created date, and TC2's
        website and support person where it has none, as does its open deal; it keeps its name, country, sales person
        and BDR, and that contact becomes the owner's, keeping its own name and phone, rather than a second person
        """
        booked = CompanyFactory.create_with_db(
            db,
            name='Dino Tutoring',
            country='US',
            has_booked_call=True,
            sales_person_id=rep.id,
            bdr_person_id=rep.id,
            created=datetime.now(timezone.utc) - timedelta(days=30),
        )
        booker = ContactFactory.create_with_db(
            db, company_id=booked.id, first_name='Ollie', last_name='O', email='Olive@DinoTutors.com', phone='+1999'
        )
        deal = DealFactory.create_with_db(
            db,
            company_id=booked.id,
            admin_id=rep.id,
            contact_id=booker.id,
            pipeline_id=test_pipeline.id,
            stage_id=test_pipeline.dft_entry_stage_id,
            support_person_id=rep.id,
            bdr_person_id=test_admin.id,
            website='https://booked.dinotutors.com',
        )
        signed_up = datetime.now(timezone.utc) - timedelta(days=2)
        client_data['meta_agency']['created'] = signed_up.isoformat()

        post_client_webhook(client, client_data)

        assert companies(db) == [
            linked_dict(
                id=booked.id,
                name='Dino Tutoring',
                country='US',
                sales_person_id=rep.id,
                support_person_id=support.id,
                bdr_person_id=rep.id,
            )
        ]
        company = db.get(Company, booked.id)
        assert company.model_dump(include={'price_plan', 'narc', 'paid_invoice_count'}) == {
            'price_plan': Company.PP_PAYG,
            'narc': False,
            'paid_invoice_count': 0,
        }
        assert company.created.replace(tzinfo=None) == signed_up.replace(tzinfo=None)
        assert contacts(db, booked.id) == [
            owner_dict(id=booker.id, first_name='Ollie', last_name='O', email='Olive@DinoTutors.com', phone='+1999')
        ]
        assert deals(db) == [
            deal_dict(
                id=deal.id,
                company_id=booked.id,
                contact_id=booker.id,
                tc2_status=Company.STATUS_TRIAL,
                support_person_id=rep.id,
                bdr_person_id=test_admin.id,
                website='https://booked.dinotutors.com',
            )
        ]
        mock_sync.assert_called_once_with(booked.id)

    async def test_booked_company_found_by_name_is_linked(
        self, mock_sync, client, db, test_config, rep, bdr, client_data
    ):
        """
        The one company with the same name, ignoring case, that booked a sales call in the last 90 days gets the TC2
        client and TC2's country and BDR where it has none, keeping its name, website and support person, and the
        owner becomes a new contact
        """
        booked = booked_company(
            db, rep, name='DINO tutors', country=None, website='https://dino.example.com', support_person_id=rep.id
        )

        post_client_webhook(client, client_data)

        assert companies(db) == [
            linked_dict(
                id=booked.id,
                name='DINO tutors',
                website='https://dino.example.com',
                sales_person_id=rep.id,
                support_person_id=rep.id,
                bdr_person_id=bdr.id,
            )
        ]
        assert contacts(db, booked.id) == [contact_dict(email='sue@dinotutors.com'), owner_dict()]
        mock_sync.assert_called_once_with(booked.id)

    async def test_company_keeps_its_country_and_website_when_tc2_has_none(
        self, mock_sync, client, db, test_config, rep, support, bdr, client_data
    ):
        """TC2 sending no country or website leaves the linked company's as they were"""
        booked = CompanyFactory.create_with_db(
            db, name='Dino Tutors', country='US', has_booked_call=True, sales_person_id=rep.id
        )
        ContactFactory.create_with_db(db, company_id=booked.id, email='olive@dinotutors.com')
        client_data['meta_agency'].update(country=None, website=None)

        post_client_webhook(client, client_data)

        assert companies(db) == [
            linked_dict(
                id=booked.id,
                country='US',
                website=None,
                sales_person_id=rep.id,
                support_person_id=support.id,
                bdr_person_id=bdr.id,
            )
        ]

    async def test_email_match_is_preferred_to_name_match(
        self, mock_sync, client, db, test_pipeline, rep, support, bdr, client_data
    ):
        """
        A booked company with the owner's contact is linked even under another name, and a booked company with the
        signup's name is left alone; the linked company's open deal gets TC2's support person, BDR and website
        """
        named = booked_company(db, rep)
        by_email = CompanyFactory.create_with_db(
            db, name='Olive Tutoring', has_booked_call=True, sales_person_id=rep.id
        )
        owner = ContactFactory.create_with_db(db, company_id=by_email.id, email='olive@dinotutors.com')
        deal = DealFactory.create_with_db(
            db,
            company_id=by_email.id,
            admin_id=rep.id,
            pipeline_id=test_pipeline.id,
            stage_id=test_pipeline.dft_entry_stage_id,
        )

        post_client_webhook(client, client_data)

        assert companies(db) == [
            company_dict(id=named.id, sales_person_id=rep.id),
            linked_dict(
                id=by_email.id,
                name='Olive Tutoring',
                sales_person_id=rep.id,
                support_person_id=support.id,
                bdr_person_id=bdr.id,
            ),
        ]
        assert contacts(db, named.id) == [contact_dict(email='sue@dinotutors.com')]
        assert contacts(db, by_email.id) == [
            contact_dict(id=owner.id, email='olive@dinotutors.com', phone='+4411', tc2_sr_id=789)
        ]
        assert deals(db) == [
            deal_dict(
                id=deal.id,
                company_id=by_email.id,
                contact_id=None,
                tc2_status=Company.STATUS_TRIAL,
                support_person_id=support.id,
                bdr_person_id=bdr.id,
                website='https://dinotutors.com',
            )
        ]

    async def test_newest_contact_with_the_email_decides_the_company(
        self, mock_sync, client, db, test_config, rep, support, bdr, client_data
    ):
        """
        When two booked companies have a contact with the owner's email, the company of the newest contact is linked,
        as the callbooker picks it for the owner's next booking
        """
        older_company = CompanyFactory.create_with_db(
            db, name='Olive Tutoring', has_booked_call=True, sales_person_id=rep.id
        )
        newer_company = CompanyFactory.create_with_db(
            db, name='Olive Tuition', has_booked_call=True, sales_person_id=rep.id
        )
        ContactFactory.create_with_db(db, company_id=newer_company.id, email='olive@dinotutors.com')
        ContactFactory.create_with_db(db, company_id=older_company.id, email='olive@dinotutors.com')

        post_client_webhook(client, client_data)

        assert companies(db) == [
            linked_dict(
                id=older_company.id,
                name='Olive Tutoring',
                sales_person_id=rep.id,
                support_person_id=support.id,
                bdr_person_id=bdr.id,
            ),
            company_dict(id=newer_company.id, name='Olive Tuition', sales_person_id=rep.id),
        ]

    async def test_company_sales_made_is_not_linked_by_email(
        self, mock_sync, client, db, test_admin, test_config, rep, support, bdr, client_data
    ):
        """
        A company that never booked a call, such as one sales made in Pipedrive, isn't linked even when it has the
        owner's contact, so TC2 never purges or fully syncs it
        """
        from_pipedrive = CompanyFactory.create_with_db(db, name='Dino Tutors', sales_person_id=rep.id)
        owner = ContactFactory.create_with_db(db, company_id=from_pipedrive.id, email='olive@dinotutors.com')

        post_client_webhook(client, client_data)

        all_companies = companies(db)
        assert all_companies == [
            company_dict(id=from_pipedrive.id, has_booked_call=False, sales_person_id=rep.id),
            created_dict(test_admin, support, bdr),
        ]
        assert contacts(db, from_pipedrive.id) == [contact_dict(id=owner.id, email='olive@dinotutors.com')]
        assert contacts(db, all_companies[1]['id']) == [owner_dict()]

    async def test_company_with_no_sales_call_on_record_is_not_linked_by_name(
        self, mock_sync, client, db, test_admin, test_config, rep, support, bdr, client_data
    ):
        """
        A booked company with the signup's name and no sales call on record isn't linked, though another company had
        a sales call yesterday
        """
        no_call = CompanyFactory.create_with_db(db, name='Dino Tutors', has_booked_call=True, sales_person_id=rep.id)
        other = booked_company(db, rep, name='Other Tutors')

        post_client_webhook(client, client_data)

        assert companies(db) == [
            company_dict(id=no_call.id, sales_person_id=rep.id),
            company_dict(id=other.id, name='Other Tutors', sales_person_id=rep.id),
            created_dict(test_admin, support, bdr),
        ]

    @pytest.mark.parametrize(
        'meeting_type, days_ago',
        [
            pytest.param(Meeting.TYPE_SALES, 91, id='sales-call-91-days-ago'),
            pytest.param(Meeting.TYPE_SUPPORT, 1, id='support-call'),
        ],
    )
    async def test_company_without_a_recent_sales_call_is_not_linked_by_name(
        self, mock_sync, client, db, test_admin, test_config, rep, support, bdr, client_data, meeting_type, days_ago
    ):
        """
        A company with the signup's name whose only call was a sales call over 90 days ago, or a support call, isn't
        surely theirs, so a new company is made
        """
        other = CompanyFactory.create_with_db(db, name='Dino Tutors', has_booked_call=True, sales_person_id=rep.id)
        booker = ContactFactory.create_with_db(db, company_id=other.id, email='sue@dinotutors.com')
        book_call(db, other, booker, rep, days_ago=days_ago, meeting_type=meeting_type)

        post_client_webhook(client, client_data)

        assert companies(db) == [
            company_dict(id=other.id, sales_person_id=rep.id),
            created_dict(test_admin, support, bdr),
        ]

    async def test_two_booked_companies_with_the_name_are_not_linked(
        self, mock_sync, client, db, test_admin, test_config, rep, support, bdr, client_data, caplog
    ):
        """
        When two companies booked a call under the signup's name, neither is surely theirs, so a new one is made and
        the log says why
        """
        older = booked_company(db, rep)
        newer = booked_company(db, rep, name='dino tutors')

        post_client_webhook(client, client_data)

        assert companies(db) == [
            company_dict(id=older.id, sales_person_id=rep.id),
            company_dict(id=newer.id, name='dino tutors', sales_person_id=rep.id),
            created_dict(test_admin, support, bdr),
        ]
        assert f'Not linking TC2 client 123 by name: companies {[older.id, newer.id]} share it' in caplog.text

    async def test_company_of_another_tc2_client_is_not_linked(
        self, mock_sync, client, db, test_admin, test_config, rep, support, bdr, client_data
    ):
        """
        A booked company with the owner's contact and the name that already has a TC2 client is another company, and
        its contact isn't taken for the new company's owner
        """
        other = booked_company(db, rep, tc2_cligency_id=999, tc2_agency_id=998)
        ContactFactory.create_with_db(db, company_id=other.id, email='olive@dinotutors.com')

        post_client_webhook(client, client_data)

        all_companies = companies(db)
        assert all_companies == [
            company_dict(id=other.id, sales_person_id=rep.id, tc2_cligency_id=999, tc2_agency_id=998),
            created_dict(test_admin, support, bdr),
        ]
        assert contacts(db, other.id) == [
            contact_dict(email='sue@dinotutors.com'),
            contact_dict(email='olive@dinotutors.com'),
        ]
        assert contacts(db, all_companies[1]['id']) == [owner_dict()]

    async def test_deleted_company_is_not_linked(
        self, mock_sync, client, db, test_admin, test_config, rep, support, bdr, client_data
    ):
        """A booked company with the name and the owner's contact that was deleted isn't linked"""
        deleted = booked_company(db, rep, is_deleted=True)
        ContactFactory.create_with_db(db, company_id=deleted.id, email='olive@dinotutors.com')

        post_client_webhook(client, client_data)

        assert companies(db) == [
            company_dict(id=deleted.id, sales_person_id=rep.id),
            created_dict(test_admin, support, bdr),
        ]

    async def test_deleted_contact_is_neither_matched_nor_adopted(
        self, mock_sync, client, db, test_config, rep, support, bdr, client_data
    ):
        """
        A deleted contact with the owner's email doesn't make its company theirs, and isn't made the owner's contact
        on the company linked by name
        """
        booked = booked_company(db, rep)
        deleted_contact = ContactFactory.create_with_db(
            db, company_id=booked.id, first_name='Old', last_name='Olive', email='olive@dinotutors.com', is_deleted=True
        )
        merged_away = CompanyFactory.create_with_db(
            db, name='Olive Tutoring', has_booked_call=True, sales_person_id=rep.id
        )
        ContactFactory.create_with_db(db, company_id=merged_away.id, email='olive@dinotutors.com', is_deleted=True)

        post_client_webhook(client, client_data)

        assert companies(db) == [
            linked_dict(id=booked.id, sales_person_id=rep.id, support_person_id=support.id, bdr_person_id=bdr.id),
            company_dict(id=merged_away.id, name='Olive Tutoring', sales_person_id=rep.id),
        ]
        assert contacts(db, booked.id) == [
            contact_dict(email='sue@dinotutors.com'),
            contact_dict(
                id=deleted_contact.id,
                first_name='Old',
                last_name='Olive',
                email='olive@dinotutors.com',
                is_deleted=True,
            ),
            owner_dict(),
        ]

    @patch('app.tc2.views.purge_company_from_pipedrive', new_callable=AsyncMock)
    async def test_narc_signup_is_not_linked(
        self, mock_purge, mock_sync, client, db, test_admin, test_pipeline, rep, support, bdr, client_data
    ):
        """
        A NARC client gets a company of its own, which is purged from Pipedrive, so the booked company and its open
        deal are left alone
        """
        booked, booker, deal = booked_company_with_deal(db, rep, test_pipeline)
        client_data['meta_agency']['narc'] = True

        post_client_webhook(client, client_data)

        all_companies = companies(db)
        assert all_companies == [
            company_dict(id=booked.id, sales_person_id=rep.id),
            created_dict(test_admin, support, bdr),
        ]
        assert deals(db) == [deal_dict(id=deal.id, company_id=booked.id, contact_id=booker.id)]
        mock_purge.assert_called_once_with(all_companies[1]['id'])
        mock_sync.assert_not_called()

    @patch('app.tc2.views.purge_company_from_pipedrive', new_callable=AsyncMock)
    async def test_linked_company_later_marked_narc_keeps_its_org(
        self, mock_purge, mock_sync, client, db, test_pipeline, rep, support, bdr, client_data
    ):
        """
        A linked company that booked a sales call, marked NARC after it signed up, isn't purged from Pipedrive: its
        open deals are closed when it is marked, it is synced as usual, and a deal sales add afterwards stays open
        """
        booked, booker, deal = booked_company_with_deal(db, rep, test_pipeline)
        post_client_webhook(client, client_data)
        client_data['meta_agency']['narc'] = True
        post_client_webhook(client, client_data)
        later_deal = DealFactory.create_with_db(
            db,
            company_id=booked.id,
            admin_id=rep.id,
            pipeline_id=test_pipeline.id,
            stage_id=test_pipeline.dft_entry_stage_id,
        )

        post_client_webhook(client, client_data)

        assert deals(db) == [
            deal_dict(
                id=deal.id,
                company_id=booked.id,
                contact_id=booker.id,
                status=Deal.STATUS_LOST,
                tc2_status=Company.STATUS_TRIAL,
                support_person_id=support.id,
                bdr_person_id=bdr.id,
                website='https://dinotutors.com',
            ),
            deal_dict(id=later_deal.id, company_id=booked.id, contact_id=None),
        ]
        assert mock_sync.call_args_list == [call(booked.id), call(booked.id), call(booked.id)]
        mock_purge.assert_not_called()

    async def test_terminated_signup_is_not_linked(
        self, mock_sync, client, db, test_admin, test_pipeline, rep, support, bdr, client_data
    ):
        """
        A terminated client gets a company of its own, as linking would close the booked company's open deals, so
        the booked company and its deal are left alone
        """
        booked, booker, deal = booked_company_with_deal(db, rep, test_pipeline)
        client_data['meta_agency']['status'] = Company.STATUS_TERMINATED

        post_client_webhook(client, client_data)

        all_companies = companies(db)
        assert all_companies == [
            company_dict(id=booked.id, sales_person_id=rep.id),
            created_dict(test_admin, support, bdr) | {'tc2_status': Company.STATUS_TERMINATED},
        ]
        assert deals(db) == [deal_dict(id=deal.id, company_id=booked.id, contact_id=booker.id)]
        mock_sync.assert_called_once_with(all_companies[1]['id'])

    async def test_signup_with_unknown_sales_person_does_not_link(self, mock_sync, client, db, rep, client_data):
        """A client whose sales person Hermes doesn't have isn't stored, so the booked company stays unlinked"""
        booked = booked_company(db, rep)
        ContactFactory.create_with_db(db, company_id=booked.id, email='olive@dinotutors.com')
        client_data['sales_person'] = {'id': 999}

        post_client_webhook(client, client_data)

        assert companies(db) == [company_dict(id=booked.id, sales_person_id=rep.id)]
        mock_sync.assert_not_called()

    async def test_lost_booking_deal_gives_the_trial_an_open_deal(
        self, mock_sync, client, db, test_config, test_pipeline, rep, support, bdr, client_data
    ):
        """A linked company whose booking deal was lost gets an open deal for the trial, with the owner as its person"""
        booked, booker, lost = booked_company_with_deal(db, rep, test_pipeline, deal_status=Deal.STATUS_LOST)

        post_client_webhook(client, client_data)

        assert deals(db) == [
            deal_dict(id=lost.id, company_id=booked.id, contact_id=booker.id, status=Deal.STATUS_LOST),
            deal_dict(
                company_id=booked.id,
                contact_id=booker.id,
                tc2_status=Company.STATUS_TRIAL,
                support_person_id=support.id,
                bdr_person_id=bdr.id,
                website='https://dinotutors.com',
            ),
        ]

    async def test_known_client_does_not_link_another_company(
        self, mock_sync, client, db, test_pipeline, rep, support, bdr, client_data
    ):
        """Once linked, a client's next webhook finds its company by TC2 client and links no other"""
        booked, _, _ = booked_company_with_deal(db, rep, test_pipeline)
        post_client_webhook(client, client_data)
        later = booked_company(db, rep)
        ContactFactory.create_with_db(db, company_id=later.id, email='olive@dinotutors.com')

        post_client_webhook(client, client_data)

        assert companies(db) == [
            linked_dict(id=booked.id, sales_person_id=rep.id, support_person_id=support.id, bdr_person_id=bdr.id),
            company_dict(id=later.id, sales_person_id=rep.id),
        ]

    async def test_owner_without_email_is_linked_by_name(
        self, mock_sync, client, db, test_config, rep, support, bdr, client_data
    ):
        """A signup with no email for its owner is linked by name, and the owner becomes a contact with no email"""
        booked = booked_company(db, rep)
        client_data['user']['email'] = None

        post_client_webhook(client, client_data)

        assert companies(db) == [
            linked_dict(id=booked.id, sales_person_id=rep.id, support_person_id=support.id, bdr_person_id=bdr.id)
        ]
        assert contacts(db, booked.id) == [contact_dict(email='sue@dinotutors.com'), owner_dict(email=None)]

    async def test_second_recipient_without_email_gets_a_contact_of_its_own(
        self, mock_sync, client, db, test_pipeline, rep, client_data
    ):
        """
        Two students with no email both fall back to the owner's: the first takes the booker's contact and the second
        gets a new one, rather than taking the same contact again
        """
        booked, booker, _ = booked_company_with_deal(db, rep, test_pipeline)
        client_data['paid_recipients'].append({'id': 790, 'first_name': 'Sam', 'last_name': 'Second', 'email': None})

        post_client_webhook(client, client_data)

        assert contacts(db, booked.id) == [
            contact_dict(id=booker.id, email='olive@dinotutors.com', phone='+4411', tc2_sr_id=789),
            owner_dict(first_name='Sam', last_name='Second', tc2_sr_id=790),
        ]

    async def test_adopted_contact_gets_tc2_name_and_phone_only_where_it_has_none(
        self, mock_sync, client, db, test_config, rep, client_data
    ):
        """A contact adopted as the owner's keeps its last name, and takes TC2's first name and phone as it has none"""
        booked = CompanyFactory.create_with_db(db, name='Dino Tutors', has_booked_call=True, sales_person_id=rep.id)
        booker = ContactFactory.create_with_db(
            db, company_id=booked.id, first_name=None, last_name='O', email='olive@dinotutors.com', phone=None
        )

        post_client_webhook(client, client_data)

        assert contacts(db, booked.id) == [owner_dict(id=booker.id, last_name='O')]

    async def test_linked_signup_moves_the_support_rotation_on(
        self, mock_sync, client, db, test_config, rep, support, client_data
    ):
        """
        A linked company takes TC2's created date, so the support person TC2 gave it counts as the latest pick and the
        next signup is offered the next support person, not the same one again
        """
        next_support = AdminFactory.create_with_db(db, tc2_admin_id=23, is_support_person=True)
        CompanyFactory.create_with_db(
            db,
            sales_person_id=rep.id,
            support_person_id=next_support.id,
            created=datetime.now(timezone.utc) - timedelta(hours=1),
        )
        booked = CompanyFactory.create_with_db(
            db,
            name='Dino Tutors',
            has_booked_call=True,
            sales_person_id=rep.id,
            created=datetime.now(timezone.utc) - timedelta(days=30),
        )
        ContactFactory.create_with_db(db, company_id=booked.id, email='olive@dinotutors.com')

        post_client_webhook(client, client_data)
        r = client.get(client.app.url_path_for('choose-support-person'))

        assert r.status_code == 200
        assert r.json() == {
            'id': next_support.id,
            'first_name': next_support.first_name,
            'last_name': next_support.last_name,
            'email': next_support.email,
            'tc2_admin_id': 23,
            'pd_owner_id': next_support.pd_owner_id,
        }

    async def test_signup_without_support_person_or_bdr_is_linked(self, mock_sync, client, db, rep, client_data):
        """A signup TC2 gave no support person or BDR is linked, leaving the company with neither"""
        booked = CompanyFactory.create_with_db(db, name='Dino Tutors', has_booked_call=True, sales_person_id=rep.id)
        ContactFactory.create_with_db(db, company_id=booked.id, email='olive@dinotutors.com')
        del client_data['associated_admin']
        del client_data['bdr_person']

        post_client_webhook(client, client_data)

        assert companies(db) == [linked_dict(id=booked.id, sales_person_id=rep.id)]
        mock_sync.assert_called_once_with(booked.id)

    async def test_sales_rotation_continues_from_the_booking_rep(self, mock_sync, client, db, test_config, client_data):
        """
        A linked company keeps the rep who took the call and is the newest company of its plan, so the next signup is
        offered the sales person after that rep, whoever TC2 picked for this signup
        """
        booking_rep = AdminFactory.create_with_db(db, tc2_admin_id=24, sells_payg=True, sells_gb=True)
        next_rep = AdminFactory.create_with_db(db, tc2_admin_id=25, sells_payg=True, sells_gb=True)
        booked = CompanyFactory.create_with_db(
            db,
            name='Dino Tutors',
            has_booked_call=True,
            sales_person_id=booking_rep.id,
            created=datetime.now(timezone.utc) - timedelta(days=30),
        )
        ContactFactory.create_with_db(db, company_id=booked.id, email='olive@dinotutors.com')

        post_client_webhook(client, client_data)
        r = client.get(client.app.url_path_for('choose-sales-person'), params={'plan': 'payg', 'country_code': 'GB'})

        assert r.status_code == 200
        assert r.json() == {
            'id': next_rep.id,
            'first_name': next_rep.first_name,
            'last_name': next_rep.last_name,
            'email': next_rep.email,
            'tc2_admin_id': 25,
            'pd_owner_id': next_rep.pd_owner_id,
        }


class TestLinkedCompanySyncsToPipedrive:
    """A linked company's first sync updates the booking's Pipedrive records rather than making new ones"""

    @patch('app.pipedrive.api.pipedrive_request', new_callable=AsyncMock)
    async def test_link_updates_the_booking_org_person_and_deal(
        self, mock_pipedrive, client, db, test_pipeline, rep, support, bdr, client_data
    ):
        """
        After a link the sync GETs and PATCHes the org, person and deal the booking made in Pipedrive, and POSTs no
        second org, person or deal: the org keeps the booking rep as owner, the org and deal get the TC2 client's URL,
        and the deal gets TC2's support person, BDR and website
        """
        mock_pipedrive.side_effect = lambda endpoint, **kwargs: {
            'data': {'id': int(endpoint.split('/')[-1]), 'status': Deal.STATUS_OPEN}
        }
        booked = CompanyFactory.create_with_db(
            db, name='Dino Tutors', has_booked_call=True, sales_person_id=rep.id, pd_org_id=101
        )
        booker = ContactFactory.create_with_db(db, company_id=booked.id, email='olive@dinotutors.com', pd_person_id=201)
        DealFactory.create_with_db(
            db,
            company_id=booked.id,
            admin_id=rep.id,
            contact_id=booker.id,
            pipeline_id=test_pipeline.id,
            stage_id=test_pipeline.dft_entry_stage_id,
            pd_deal_id=301,
        )

        post_client_webhook(client, client_data)

        assert [(c.kwargs['method'], c.args[0]) for c in mock_pipedrive.call_args_list] == [
            ('GET', 'organizations/101'),
            ('PATCH', 'organizations/101'),
            ('GET', 'persons/201'),
            ('PATCH', 'persons/201'),
            ('GET', 'deals/301'),
            ('PATCH', 'deals/301'),
        ]
        patches = {c.args[0]: c.kwargs['data'] for c in mock_pipedrive.call_args_list if c.kwargs['method'] == 'PATCH'}
        cligency_url = f'{settings.tc2_base_url}/clients/123/'
        assert patches['organizations/101'] == IsPartialDict(
            owner_id=rep.pd_owner_id,
            custom_fields=IsPartialDict({COMPANY_PD_FIELD_MAP['tc2_cligency_url']: cligency_url}),
        )
        assert patches['deals/301'] == IsPartialDict(
            custom_fields=IsPartialDict(
                {
                    DEAL_PD_FIELD_MAP['tc2_cligency_url']: cligency_url,
                    DEAL_PD_FIELD_MAP['support_person_id']: support.id,
                    DEAL_PD_FIELD_MAP['bdr_person_id']: bdr.id,
                    DEAL_PD_FIELD_MAP['website']: 'https://dinotutors.com',
                }
            )
        )
        assert companies(db) == [
            linked_dict(id=booked.id, sales_person_id=rep.id, support_person_id=support.id, bdr_person_id=bdr.id)
        ]
