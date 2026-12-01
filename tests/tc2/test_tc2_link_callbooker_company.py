"""
A company that books a call before signing up already has a Hermes company, made by the callbooker with no TC2
client. Its signup webhook links that company rather than making a second one.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import select

from app.main_app.models import Company, Contact, Deal
from tests.factories import CompanyFactory, ContactFactory, DealFactory
from tests.helpers import tc2_webhook


@pytest.fixture
def client_data(test_admin) -> dict:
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
        'paid_recipients': [{'id': 789, 'first_name': 'Olive', 'last_name': 'Owner', 'email': None}],
    }


def post_client_webhook(client, client_data: dict) -> None:
    data = {'events': [{'action': 'CREATED_A_CLIENT', 'verb': 'verb', 'subject': client_data}], '_request_time': 1}
    r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(data))
    assert r.status_code == 200
    assert r.json() == {'status': 'ok'}


def companies(db) -> list[dict]:
    db.expire_all()
    return [
        c.model_dump(include={'id', 'name', 'tc2_cligency_id', 'tc2_agency_id', 'sales_person_id'})
        for c in db.exec(select(Company).order_by(Company.id)).all()
    ]


def contacts(db, company_id: int) -> list[dict]:
    db.expire_all()
    return [
        c.model_dump(include={'id', 'email', 'tc2_sr_id'})
        for c in db.exec(select(Contact).where(Contact.company_id == company_id).order_by(Contact.id)).all()
    ]


@patch('app.tc2.views.sync_company_to_pipedrive', new_callable=AsyncMock)
class TestLinkCallbookerCompany:
    async def test_booked_company_found_by_email_is_linked(
        self, mock_sync, client, db, test_admin, test_pipeline, client_data
    ):
        """
        The company whose contact has the owner's email gets the TC2 client, keeping its name, sales person and deal,
        and that contact becomes the owner's student contact rather than a second person
        """
        booked = CompanyFactory.create_with_db(db, name='Dino Tutoring', sales_person_id=test_admin.id)
        booker = ContactFactory.create_with_db(db, company_id=booked.id, email='Olive@DinoTutors.com')
        deal = DealFactory.create_with_db(
            db,
            company_id=booked.id,
            admin_id=test_admin.id,
            contact_id=booker.id,
            pipeline_id=test_pipeline.id,
            stage_id=test_pipeline.dft_entry_stage_id,
        )

        post_client_webhook(client, client_data)

        assert companies(db) == [
            {
                'id': booked.id,
                'name': 'Dino Tutoring',
                'tc2_cligency_id': 123,
                'tc2_agency_id': 456,
                'sales_person_id': test_admin.id,
            }
        ]
        assert contacts(db, booked.id) == [{'id': booker.id, 'email': 'Olive@DinoTutors.com', 'tc2_sr_id': 789}]
        assert [d.id for d in db.exec(select(Deal)).all()] == [deal.id]
        mock_sync.assert_called_once_with(booked.id)

    async def test_booked_company_found_by_name_is_linked(
        self, mock_sync, client, db, test_admin, test_config, client_data
    ):
        """A company with the same name, ignoring case, gets the TC2 client, and the owner becomes a new contact"""
        booked = CompanyFactory.create_with_db(db, name='DINO tutors', sales_person_id=test_admin.id)
        booker = ContactFactory.create_with_db(db, company_id=booked.id, email='sue@dinotutors.com')

        post_client_webhook(client, client_data)

        [company] = companies(db)
        assert company == {
            'id': booked.id,
            'name': 'DINO tutors',
            'tc2_cligency_id': 123,
            'tc2_agency_id': 456,
            'sales_person_id': test_admin.id,
        }
        new_contact = db.exec(select(Contact).where(Contact.tc2_sr_id == 789)).one()
        assert contacts(db, booked.id) == [
            {'id': booker.id, 'email': 'sue@dinotutors.com', 'tc2_sr_id': None},
            {'id': new_contact.id, 'email': 'olive@dinotutors.com', 'tc2_sr_id': 789},
        ]

    async def test_email_match_is_preferred_to_name_match(
        self, mock_sync, client, db, test_admin, test_pipeline, client_data
    ):
        named = CompanyFactory.create_with_db(db, name='Dino Tutors', sales_person_id=test_admin.id)
        booked = CompanyFactory.create_with_db(db, name='Olive Tutoring', sales_person_id=test_admin.id)
        ContactFactory.create_with_db(db, company_id=booked.id, email='olive@dinotutors.com')
        DealFactory.create_with_db(
            db,
            company_id=booked.id,
            admin_id=test_admin.id,
            pipeline_id=test_pipeline.id,
            stage_id=test_pipeline.dft_entry_stage_id,
        )

        post_client_webhook(client, client_data)

        assert [(c['id'], c['tc2_cligency_id']) for c in companies(db)] == [(named.id, None), (booked.id, 123)]

    async def test_newest_name_match_is_linked(self, mock_sync, client, db, test_admin, test_config, client_data):
        older = CompanyFactory.create_with_db(db, name='Dino Tutors', sales_person_id=test_admin.id)
        newer = CompanyFactory.create_with_db(db, name='Dino Tutors', sales_person_id=test_admin.id)

        post_client_webhook(client, client_data)

        assert [(c['id'], c['tc2_cligency_id']) for c in companies(db)] == [(older.id, None), (newer.id, 123)]

    async def test_company_of_another_tc2_client_is_not_linked(
        self, mock_sync, client, db, test_admin, test_config, client_data
    ):
        """A company with the same name that already has a TC2 client is another company, so a new one is made"""
        other = CompanyFactory.create_with_db(
            db, name='Dino Tutors', sales_person_id=test_admin.id, tc2_cligency_id=999, tc2_agency_id=998
        )
        ContactFactory.create_with_db(db, company_id=other.id, email='olive@dinotutors.com')

        post_client_webhook(client, client_data)

        [first, created] = companies(db)
        assert (first['id'], first['tc2_cligency_id']) == (other.id, 999)
        assert (created['name'], created['tc2_cligency_id']) == ('Dino Tutors', 123)

    async def test_deleted_company_is_not_linked(self, mock_sync, client, db, test_admin, test_config, client_data):
        deleted = CompanyFactory.create_with_db(db, name='Dino Tutors', sales_person_id=test_admin.id, is_deleted=True)

        post_client_webhook(client, client_data)

        [first, created] = companies(db)
        assert (first['id'], first['tc2_cligency_id']) == (deleted.id, None)
        assert (created['name'], created['tc2_cligency_id']) == ('Dino Tutors', 123)
