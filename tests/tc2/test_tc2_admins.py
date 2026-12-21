"""
TC2 sends each company's live admins with its Client webhooks, and Hermes keeps the company's contacts in step:
a contact per admin, and tc2_admin_active False for one TC2 no longer lists.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import select

from app.main_app.models import Company, Contact, Deal
from app.pipedrive import field_mappings
from app.pipedrive.field_mappings import CONTACT_PD_FIELD_MAP
from app.pipedrive.tasks import sync_person
from tests.helpers import tc2_webhook
from tests.pipedrive.test_tasks import SessionMock

OWNER = {'id': 11, 'email': 'owner@example.com', 'first_name': 'Olive', 'last_name': 'Owner', 'phone': '+4411'}
ADMIN = {'id': 12, 'email': 'admin@example.com', 'first_name': 'Adam', 'last_name': 'Admin', 'phone': None}


@pytest.fixture
def client_data(test_admin) -> dict:
    """A TC2 meta Client webhook subject for a new trial company with two admins"""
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
            'admins': [OWNER, ADMIN],
        },
        'user': {'first_name': None, 'last_name': 'Dino Tutors', 'email': 'owner@example.com', 'phone': '+4411'},
        'status': 'live',
        'sales_person': {'id': test_admin.tc2_admin_id},
        'paid_recipients': [{'id': 789, 'first_name': 'Olive', 'last_name': 'Owner', 'email': None}],
    }


def post_client_webhook(client, client_data: dict) -> None:
    data = {'events': [{'action': 'EDITED_A_CLIENT', 'verb': 'verb', 'subject': client_data}], '_request_time': 1}
    r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(data))
    assert r.status_code == 200
    assert r.json() == {'status': 'ok'}


CONTACT_FIELDS = {
    'tc2_admin_id',
    'tc2_sr_id',
    'tc2_admin_active',
    'tc2_admin_email',
    'first_name',
    'last_name',
    'email',
    'phone',
    'is_deleted',
}


def company_contacts(db) -> list[dict]:
    company = db.exec(select(Company).where(Company.tc2_cligency_id == 123)).one()
    contacts = db.exec(select(Contact).where(Contact.company_id == company.id).order_by(Contact.id)).all()
    for contact in contacts:
        db.refresh(contact)
    return [c.model_dump(include=CONTACT_FIELDS) for c in contacts]


def contact_dict(admin: dict, **kwargs) -> dict:
    return {
        'tc2_admin_id': admin['id'],
        'tc2_sr_id': None,
        'tc2_admin_active': True,
        'tc2_admin_email': admin['email'],
        'first_name': admin['first_name'],
        'last_name': admin['last_name'],
        'email': admin['email'],
        'phone': admin['phone'],
        'is_deleted': False,
        **kwargs,
    }


@patch('app.tc2.views.sync_company_to_pipedrive', new_callable=AsyncMock)
class TestTC2Admins:
    async def test_new_company_gets_a_contact_per_admin(self, mock_sync, client, db, test_config, client_data):
        """A new company gets a contact for each admin, not for its students, and its deal goes to the first admin"""
        post_client_webhook(client, client_data)

        assert company_contacts(db) == [contact_dict(OWNER), contact_dict(ADMIN)]
        deal = db.exec(select(Deal)).one()
        assert db.get(Contact, deal.contact_id).tc2_admin_id == OWNER['id']

    async def test_payload_without_admins_still_uses_students(self, mock_sync, client, db, client_data):
        """A TC2 that doesn't send admins yet makes the contacts from the students, as before"""
        del client_data['meta_agency']['admins']

        post_client_webhook(client, client_data)

        assert company_contacts(db) == [
            {
                'tc2_admin_id': None,
                'tc2_sr_id': 789,
                'tc2_admin_active': None,
                'tc2_admin_email': None,
                'first_name': 'Olive',
                'last_name': 'Owner',
                'email': 'owner@example.com',
                'phone': '+4411',
                'is_deleted': False,
            }
        ]

    async def test_existing_company_adopts_contacts_by_email_and_adds_new_admins(
        self, mock_sync, client, db, client_data
    ):
        """
        An existing contact with an admin's email (in any case) becomes theirs, keeping the details sales may have
        edited, and an admin without a contact gets one
        """
        admins = client_data['meta_agency'].pop('admins')
        post_client_webhook(client, client_data)
        owner_contact = db.exec(select(Contact).where(Contact.tc2_sr_id == 789)).one()
        owner_contact.email = 'OWNER@example.com'
        owner_contact.last_name = 'Owner-Edited'
        db.add(owner_contact)
        db.commit()

        client_data['meta_agency']['admins'] = admins
        post_client_webhook(client, client_data)

        assert company_contacts(db) == [
            contact_dict(OWNER, tc2_sr_id=789, email='OWNER@example.com', last_name='Owner-Edited'),
            contact_dict(ADMIN),
        ]

    async def test_admin_who_leaves_is_marked_not_active_and_back_when_they_return(
        self, mock_sync, client, db, client_data
    ):
        """A contact TC2 stops listing gets tc2_admin_active False, and True again if they come back"""
        post_client_webhook(client, client_data)

        client_data['meta_agency']['admins'] = [OWNER]
        post_client_webhook(client, client_data)
        assert company_contacts(db) == [contact_dict(OWNER), contact_dict(ADMIN, tc2_admin_active=False)]

        client_data['meta_agency']['admins'] = [OWNER, ADMIN]
        post_client_webhook(client, client_data)
        assert company_contacts(db) == [contact_dict(OWNER), contact_dict(ADMIN)]

    async def test_student_contact_of_a_former_admin_is_marked_not_active(self, mock_sync, client, db, client_data):
        """A contact made from a TC2 student whose admin isn't listed any more is marked not active"""
        admins = client_data['meta_agency'].pop('admins')
        client_data['paid_recipients'] = [
            {'id': 789, 'first_name': 'Olive', 'last_name': 'Owner', 'email': None},
            {'id': 790, 'first_name': 'Gone', 'last_name': 'Admin', 'email': 'gone@example.com'},
        ]
        post_client_webhook(client, client_data)

        client_data['meta_agency']['admins'] = admins[:1]
        post_client_webhook(client, client_data)

        assert company_contacts(db) == [
            contact_dict(OWNER, tc2_sr_id=789),
            {
                'tc2_admin_id': None,
                'tc2_sr_id': 790,
                'tc2_admin_active': False,
                'tc2_admin_email': None,
                'first_name': 'Gone',
                'last_name': 'Admin',
                'email': 'gone@example.com',
                'phone': '+4411',
                'is_deleted': False,
            },
        ]

    async def test_contact_tc2_does_not_manage_is_left_alone(self, mock_sync, client, db, client_data):
        """A contact the callbooker or Pipedrive made keeps tc2_admin_active None while no admin has its email"""
        post_client_webhook(client, client_data)
        company = db.exec(select(Company).where(Company.tc2_cligency_id == 123)).one()
        db.create(Contact(company_id=company.id, first_name='Bea', last_name='Booker', email='bea@example.com'))

        post_client_webhook(client, client_data)

        assert company_contacts(db) == [
            contact_dict(OWNER),
            contact_dict(ADMIN),
            {
                'tc2_admin_id': None,
                'tc2_sr_id': None,
                'tc2_admin_active': None,
                'tc2_admin_email': None,
                'first_name': 'Bea',
                'last_name': 'Booker',
                'email': 'bea@example.com',
                'phone': None,
                'is_deleted': False,
            },
        ]

    async def test_contact_whose_email_changed_in_pipedrive_is_found_by_admin_id(
        self, mock_sync, client, db, client_data
    ):
        """An admin's contact is found by their TC2 admin id, so a new email in Pipedrive doesn't duplicate them"""
        post_client_webhook(client, client_data)
        admin_contact = db.exec(select(Contact).where(Contact.tc2_admin_id == ADMIN['id'])).one()
        admin_contact.email = 'adam@elsewhere.com'
        db.add(admin_contact)
        db.commit()

        post_client_webhook(client, client_data)

        assert company_contacts(db) == [contact_dict(OWNER), contact_dict(ADMIN, email='adam@elsewhere.com')]

    async def test_contact_deleted_in_pipedrive_is_not_recreated(self, mock_sync, client, db, client_data):
        """An admin whose contact was deleted in Pipedrive keeps that deleted contact rather than getting a new one"""
        post_client_webhook(client, client_data)
        admin_contact = db.exec(select(Contact).where(Contact.tc2_admin_id == ADMIN['id'])).one()
        admin_contact.is_deleted = True
        db.add(admin_contact)
        db.commit()

        post_client_webhook(client, client_data)

        assert company_contacts(db) == [contact_dict(OWNER), contact_dict(ADMIN, is_deleted=True)]

    async def test_admin_whose_contact_sales_moved_to_another_company_keeps_it(
        self, mock_sync, client, db, client_data, test_company
    ):
        """
        An admin's contact that sales moved to another org in Pipedrive is still found by the admin's TC2 id, so the
        company's sync doesn't try to give a second contact the same id, and the contact stays where sales put it
        """
        post_client_webhook(client, client_data)
        admin_contact = db.exec(select(Contact).where(Contact.tc2_admin_id == ADMIN['id'])).one()
        admin_contact.company_id = test_company.id
        admin_contact.tc2_admin_active = False
        db.add(admin_contact)
        db.commit()

        post_client_webhook(client, client_data)

        assert mock_sync.call_count == 2
        assert company_contacts(db) == [contact_dict(OWNER)]
        db.refresh(admin_contact)
        assert admin_contact.model_dump(include=CONTACT_FIELDS) == contact_dict(ADMIN)
        assert admin_contact.company_id == test_company.id

    async def test_admin_tc2_moves_onto_another_person_gets_a_new_contact(self, mock_sync, client, db, client_data):
        """
        When TC2 sends an admin id with a different email (the Administrator moved onto another user, or the user's
        email changed), the admin is a new person: the old contact loses the id and is marked not active
        """
        post_client_webhook(client, client_data)
        new_person = {
            'id': ADMIN['id'],
            'email': 'bea@example.com',
            'first_name': 'Bea',
            'last_name': 'New',
            'phone': None,
        }

        client_data['meta_agency']['admins'] = [OWNER, new_person]
        post_client_webhook(client, client_data)

        assert company_contacts(db) == [
            contact_dict(OWNER),
            contact_dict(ADMIN, tc2_admin_id=None, tc2_admin_active=False),
            contact_dict(new_person),
        ]

    async def test_admin_tc2_moves_onto_an_existing_contact_takes_it_over(self, mock_sync, client, db, client_data):
        """An admin id that moves onto a person who already has a contact at the company takes that contact"""
        post_client_webhook(client, client_data)
        moved = {**OWNER, 'id': ADMIN['id']}

        client_data['meta_agency']['admins'] = [moved]
        post_client_webhook(client, client_data)

        assert company_contacts(db) == [
            contact_dict(moved),
            contact_dict(ADMIN, tc2_admin_id=None, tc2_admin_active=False),
        ]


class TestTC2AdminActiveInPipedrive:
    @patch('app.pipedrive.tasks.get_session')
    @patch('app.pipedrive.tasks.api.create_person', new_callable=AsyncMock)
    async def test_person_gets_tc2_admin_active_as_its_option_id(
        self, mock_create_person, mock_get_session, db, test_company, monkeypatch
    ):
        """
        tc2_admin_active goes to Pipedrive as the field's Yes/No option id, and a contact TC2 doesn't manage
        sends no value
        """
        monkeypatch.setitem(field_mappings.CONTACT_PD_ENUM_OPTION_MAP, 'tc2_admin_active', {'yes': 301, 'no': 302})
        mock_get_session.return_value = SessionMock(db)
        mock_create_person.side_effect = [{'data': {'id': 901}}, {'data': {'id': 902}}, {'data': {'id': 903}}]
        pd_field = CONTACT_PD_FIELD_MAP['tc2_admin_active']

        sent = {}
        for tc2_admin_active in (True, False, None):
            contact = db.create(
                Contact(
                    company_id=test_company.id, last_name='A', email='a@example.com', tc2_admin_active=tc2_admin_active
                )
            )
            await sync_person(contact.id)
            sent[tc2_admin_active] = mock_create_person.call_args.args[0]['custom_fields'].get(pd_field)

        assert sent == {True: 301, False: 302, None: None}

    @patch('app.pipedrive.tasks.get_session')
    @patch('app.pipedrive.tasks.api.create_person', new_callable=AsyncMock)
    async def test_person_without_tc2_admin_active_options_sends_no_value(
        self, mock_create_person, mock_get_session, db, test_company
    ):
        """
        Until the field's option ids are filled in for the Pipedrive account, which has to happen after the field is
        made, tc2_admin_active isn't sent
        """
        mock_get_session.return_value = SessionMock(db)
        mock_create_person.return_value = {'data': {'id': 901}}
        contact = db.create(
            Contact(company_id=test_company.id, last_name='A', email='a@example.com', tc2_admin_active=True)
        )

        await sync_person(contact.id)

        assert CONTACT_PD_FIELD_MAP['tc2_admin_active'] not in mock_create_person.call_args.args[0]['custom_fields']


class TestTC2AdminMarketingStatus:
    @patch('app.pipedrive.tasks.get_session')
    @patch('app.pipedrive.tasks.api.create_person', new_callable=AsyncMock)
    async def test_only_the_admin_who_signed_up_is_subscribed_to_marketing(
        self, mock_create_person, mock_get_session, db, test_company
    ):
        """
        A new person for the admin who signed the company up is subscribed to marketing, as the signup's contact always
        was; the company's other admins never agreed to it, so they get no marketing status
        """
        test_company.signup_email = 'Owner@Example.com'
        db.add(test_company)
        db.commit()
        mock_get_session.return_value = SessionMock(db)
        mock_create_person.side_effect = [{'data': {'id': 901}}, {'data': {'id': 902}}]

        sent = {}
        for admin in (OWNER, ADMIN):
            contact = db.create(
                Contact(
                    company_id=test_company.id,
                    tc2_admin_id=admin['id'],
                    tc2_admin_active=True,
                    tc2_admin_email=admin['email'],
                    last_name=admin['last_name'],
                    email=admin['email'],
                )
            )
            await sync_person(contact.id)
            sent[admin['email']] = mock_create_person.call_args.args[0].get('marketing_status')

        assert sent == {OWNER['email']: 'subscribed', ADMIN['email']: None}
