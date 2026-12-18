"""
Tests for Pipedrive deletion webhooks and recreation prevention.
"""

import logging
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import select

from app.core import redis as core_redis
from app.main_app.models import Company, Deal
from app.pipedrive.field_mappings import COMPANY_PD_FIELD_MAP, DEAL_PD_FIELD_MAP
from app.pipedrive.process import purged_org_key
from app.pipedrive.tasks import purge_company_from_pipedrive
from tests.factories import DealFactory
from tests.helpers import pd_webhook, pipedrive_http_error, tc2_webhook


@pytest.fixture
def sample_tc_webhook_data(test_admin, db):
    """Sample TC2 webhook data for testing"""

    def _make_webhook(tc2_cligency_id=9999, tc2_agency_id=8888):
        company = db.exec(select(Company).where(Company.tc2_cligency_id == tc2_cligency_id)).one_or_none()

        return {
            'events': [
                {
                    'action': 'UPDATE',
                    'verb': 'EDITED_A_CLIENT',
                    'subject': {
                        'model': 'Client',
                        'id': tc2_cligency_id,
                        'meta_agency': {
                            'id': tc2_agency_id,
                            'name': company.name if company else 'Test Company',
                            'status': 'active',
                            'country': 'United Kingdom (GB)',
                            'website': 'https://example.com',
                            'paid_invoice_count': 0,
                            'created': '2024-01-01T00:00:00Z',
                            'price_plan': 'monthly-payg',
                            'narc': False,
                            'pay0_dt': None,
                            'pay1_dt': None,
                            'pay3_dt': None,
                            'card_saved_dt': None,
                            'email_confirmed_dt': None,
                            'gclid': None,
                            'gclid_expiry_dt': None,
                        },
                        'user': {
                            'first_name': 'John',
                            'last_name': 'Doe',
                            'email': 'john@example.com',
                            'phone': '+1234567890',
                        },
                        'status': 'active',
                        'sales_person': {'id': test_admin.tc2_admin_id},
                        'paid_recipients': [
                            {'id': 789, 'first_name': 'John', 'last_name': 'Doe', 'email': 'john@example.com'},
                        ],
                        'extra_attrs': [],
                    },
                }
            ]
        }

    return _make_webhook


class TestPipedriveOrganizationDeletion:
    """Test Pipedrive organization deletion webhooks"""

    async def test_deletion_webhook_marks_company_deleted(self, client, db, test_company):
        """Test that deletion webhook clears pd_org_id and sets is_deleted=True"""
        test_company.pd_org_id = 999
        db.add(test_company)
        db.commit()

        webhook_data = {
            'meta': {'entity': 'organization', 'action': 'deleted'},
            'data': None,
            'previous': {
                'id': 999,
                COMPANY_PD_FIELD_MAP['hermes_id']: test_company.id,
                'name': test_company.name,
            },
        }

        r = client.post(client.app.url_path_for('pipedrive-callback'), **pd_webhook(webhook_data))

        assert r.status_code == 200
        assert r.json() == {'status': 'ok'}

        db.refresh(test_company)
        assert test_company.pd_org_id is None
        assert test_company.is_deleted is True

    @patch('app.pipedrive.tasks.api.create_organisation', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.create_person', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.create_deal', new_callable=AsyncMock)
    async def test_tc2_callback_after_deletion_does_not_recreate(
        self, mock_create_deal, mock_create_person, mock_create_org, client, db, test_company, sample_tc_webhook_data
    ):
        """Test that TC2 callback after deletion does not recreate org in Pipedrive"""
        test_company.tc2_cligency_id = 1001
        test_company.tc2_agency_id = 2001
        test_company.pd_org_id = None
        test_company.is_deleted = True
        db.add(test_company)
        db.commit()

        webhook_data = sample_tc_webhook_data(tc2_cligency_id=1001, tc2_agency_id=2001)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))

        assert r.status_code == 200
        assert r.json() == {'status': 'ok'}

        mock_create_org.assert_not_called()
        mock_create_person.assert_not_called()
        mock_create_deal.assert_not_called()

    @patch('app.pipedrive.tasks.api.update_organisation', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.get_organisation', new_callable=AsyncMock)
    async def test_tc2_callback_after_deletion_does_not_update(
        self, mock_get_org, mock_update_org, client, db, test_company, sample_tc_webhook_data
    ):
        """Test that TC2 callback after deletion does not update org fields in Pipedrive"""
        test_company.tc2_cligency_id = 1002
        test_company.tc2_agency_id = 2002
        test_company.pd_org_id = 999
        test_company.is_deleted = True
        db.add(test_company)
        db.commit()

        mock_get_org.return_value = {
            'data': {'id': 999, 'name': 'Old Name', COMPANY_PD_FIELD_MAP['paid_invoice_count']: 5}
        }

        webhook_data = sample_tc_webhook_data(tc2_cligency_id=1002, tc2_agency_id=2002)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))

        assert r.status_code == 200
        assert r.json() == {'status': 'ok'}

        mock_get_org.assert_not_called()
        mock_update_org.assert_not_called()

    async def test_deletion_then_update_webhook_brings_company_back(self, client, db, test_company, test_admin):
        """
        Test that an update webhook after deletion, as Pipedrive sends when the org is restored, links the company to
        the org again and brings it back
        """
        test_company.tc2_cligency_id = 1003
        test_company.tc2_agency_id = 2003
        test_company.pd_org_id = 999
        db.add(test_company)
        db.commit()

        deletion_webhook = {
            'meta': {'entity': 'organization', 'action': 'deleted'},
            'data': None,
            'previous': {'id': 999, COMPANY_PD_FIELD_MAP['hermes_id']: test_company.id, 'name': test_company.name},
        }

        r = client.post(client.app.url_path_for('pipedrive-callback'), **pd_webhook(deletion_webhook))
        assert r.status_code == 200

        db.refresh(test_company)
        assert test_company.is_deleted is True
        assert test_company.pd_org_id is None

        # The org is restored in Pipedrive
        update_webhook = {
            'meta': {'entity': 'organization', 'action': 'updated'},
            'data': {
                'id': 999,  # Same ID as before
                COMPANY_PD_FIELD_MAP['hermes_id']: test_company.id,
                'name': 'Updated Name',
                'owner_id': test_admin.pd_owner_id,
            },
            'previous': None,
        }

        r = client.post(client.app.url_path_for('pipedrive-callback'), **pd_webhook(update_webhook))
        assert r.status_code == 200

        db.refresh(test_company)
        assert (test_company.name, test_company.pd_org_id, test_company.is_deleted) == ('Updated Name', 999, False)

    @patch('app.pipedrive.tasks.api.create_person', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.get_organisation', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.create_organisation', new_callable=AsyncMock)
    async def test_normal_flow_marks_deleted_on_404(
        self, mock_create_org, mock_get_org, mock_create_person, client, db, test_company, sample_tc_webhook_data
    ):
        """A TC2 callback for a company whose org is gone from Pipedrive marks it deleted, as the delete webhook
        would have done, instead of recreating the org"""
        test_company.tc2_cligency_id = 1004
        test_company.tc2_agency_id = 2004
        test_company.pd_org_id = 999
        test_company.is_deleted = False
        db.add(test_company)
        db.commit()

        mock_get_org.side_effect = pipedrive_http_error(404, 'organizations/999')

        webhook_data = sample_tc_webhook_data(tc2_cligency_id=1004, tc2_agency_id=2004)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))

        assert r.status_code == 200
        assert r.json() == {'status': 'ok'}

        mock_get_org.assert_called_once()
        mock_create_org.assert_not_called()
        mock_create_person.assert_not_called()

        db.refresh(test_company)
        assert test_company.pd_org_id is None
        assert test_company.is_deleted is True

    @patch('app.pipedrive.tasks.api.create_organisation', new_callable=AsyncMock)
    async def test_normal_flow_creates_new_org(self, mock_create_org, client, db, test_company, sample_tc_webhook_data):
        """Test normal flow: company without pd_org_id and NOT deleted creates new org"""
        test_company.tc2_cligency_id = 1005
        test_company.tc2_agency_id = 2005
        test_company.pd_org_id = None
        test_company.is_deleted = False
        db.add(test_company)
        db.commit()

        mock_create_org.return_value = {'data': {'id': 2000}}

        webhook_data = sample_tc_webhook_data(tc2_cligency_id=1005, tc2_agency_id=2005)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))

        assert r.status_code == 200

        mock_create_org.assert_called_once()

        db.refresh(test_company)
        assert test_company.pd_org_id == 2000
        assert test_company.is_deleted is False


class TestPipedriveOrganizationMergeDeletion:
    """Test organization merge scenarios with deletion"""

    async def test_merge_leaves_loser_to_its_sync(self, client, db, test_admin):
        """Test that a merge leaves the loser company as it is, for its next sync to find its org gone"""
        company1 = db.create(Company(name='Company 1', sales_person_id=test_admin.id, price_plan='payg', pd_org_id=100))
        company2 = db.create(Company(name='Company 2', sales_person_id=test_admin.id, price_plan='payg', pd_org_id=200))

        webhook_data = {
            'meta': {'entity': 'organization', 'action': 'updated'},
            'data': {
                'id': 100,
                COMPANY_PD_FIELD_MAP['hermes_id']: f'{company1.id}, {company2.id}',
                'name': 'Merged Company',
            },
            'previous': None,
        }

        r = client.post(client.app.url_path_for('pipedrive-callback'), **pd_webhook(webhook_data))

        assert r.status_code == 200
        assert r.json() == {'status': 'ok'}

        db.refresh(company1)
        assert company1.name == 'Merged Company'
        assert company1.pd_org_id == 100
        assert company1.is_deleted is False

        db.refresh(company2)
        assert company2.pd_org_id == 200
        assert company2.is_deleted is False

    async def test_merge_with_repeated_winner_keeps_winner(self, client, db, test_admin):
        """Test that a winner id repeated in the merged hermes_id updates the winner and leaves the loser to its sync"""
        company1 = db.create(Company(name='Company 1', sales_person_id=test_admin.id, price_plan='payg', pd_org_id=100))
        company2 = db.create(Company(name='Company 2', sales_person_id=test_admin.id, price_plan='payg', pd_org_id=200))

        webhook_data = {
            'meta': {'entity': 'organization', 'action': 'change'},
            'data': {
                'id': 100,
                COMPANY_PD_FIELD_MAP['hermes_id']: f'{company1.id}, {company2.id}, {company1.id}',
                'name': 'Merged Company',
            },
            'previous': None,
        }

        r = client.post(client.app.url_path_for('pipedrive-callback'), **pd_webhook(webhook_data))

        assert r.status_code == 200
        assert r.json() == {'status': 'ok'}

        db.refresh(company1)
        assert company1.name == 'Merged Company'
        assert company1.pd_org_id == 100
        assert company1.is_deleted is False

        db.refresh(company2)
        assert company2.pd_org_id == 200
        assert company2.is_deleted is False

    async def test_merge_with_missing_winner_keeps_existing_company(self, client, db, test_admin):
        """Test that a merged hermes_id led by an id Hermes doesn't have updates the company linked to the org"""
        company1 = db.create(Company(name='Company 1', sales_person_id=test_admin.id, price_plan='payg', pd_org_id=100))
        company2 = db.create(Company(name='Company 2', sales_person_id=test_admin.id, price_plan='payg', pd_org_id=200))

        webhook_data = {
            'meta': {'entity': 'organization', 'action': 'change'},
            'data': {
                'id': 100,
                COMPANY_PD_FIELD_MAP['hermes_id']: f'99999, {company1.id}, {company2.id}',
                'name': 'Merged Company',
            },
            'previous': None,
        }

        r = client.post(client.app.url_path_for('pipedrive-callback'), **pd_webhook(webhook_data))

        assert r.status_code == 200
        assert r.json() == {'status': 'ok'}

        db.refresh(company1)
        assert company1.name == 'Merged Company'
        assert company1.pd_org_id == 100
        assert company1.is_deleted is False

        db.refresh(company2)
        assert company2.pd_org_id == 200
        assert company2.is_deleted is False

    @patch('app.pipedrive.tasks.api.create_organisation', new_callable=AsyncMock)
    async def test_merged_loser_not_recreated_on_tc2_callback(
        self, mock_create_org, client, db, test_admin, sample_tc_webhook_data
    ):
        """Test that merged loser companies are not recreated by TC2 callbacks"""
        company = db.create(
            Company(
                name='Loser Company',
                sales_person_id=test_admin.id,
                price_plan='payg',
                pd_org_id=None,
                is_deleted=True,
                tc2_cligency_id=1006,
                tc2_agency_id=2006,
            )
        )

        webhook_data = sample_tc_webhook_data(tc2_cligency_id=1006, tc2_agency_id=2006)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))

        assert r.status_code == 200

        mock_create_org.assert_not_called()

        db.refresh(company)
        assert company.pd_org_id is None
        assert company.is_deleted is True

    async def test_repeated_merge_webhooks_keep_loser(self, client, db, test_admin):
        """Test that every merge webhook updates the winner and none of them deletes the loser"""
        company1 = db.create(Company(name='Company 1', sales_person_id=test_admin.id, price_plan='payg', pd_org_id=100))
        company2 = db.create(Company(name='Company 2', sales_person_id=test_admin.id, price_plan='payg', pd_org_id=200))

        webhook_data = {
            'meta': {'entity': 'organization', 'action': 'updated'},
            'data': {
                'id': 100,
                COMPANY_PD_FIELD_MAP['hermes_id']: f'{company1.id}, {company2.id}',
                'name': 'Merged Company',
            },
            'previous': None,
        }

        r = client.post(client.app.url_path_for('pipedrive-callback'), **pd_webhook(webhook_data))
        assert r.status_code == 200

        db.refresh(company1)
        assert company1.name == 'Merged Company'

        webhook_data['data']['name'] = 'Updated Merged Company'
        r = client.post(client.app.url_path_for('pipedrive-callback'), **pd_webhook(webhook_data))
        assert r.status_code == 200

        db.refresh(company1)
        assert company1.name == 'Updated Merged Company'

        db.refresh(company2)
        assert (company2.name, company2.pd_org_id, company2.is_deleted) == ('Company 2', 200, False)

    @patch('app.pipedrive.tasks.api.create_deal', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.update_organisation', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.get_organisation', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.create_organisation', new_callable=AsyncMock)
    async def test_merged_org_brings_back_tc2_client_for_its_sync(
        self,
        mock_create_org,
        mock_get_org,
        mock_update_org,
        mock_create_deal,
        client,
        db,
        test_admin,
        test_company,
        test_pipeline,
        test_stage,
        sample_tc_webhook_data,
    ):
        """
        Test that a merged org links the listed company with a TC2 client, so that company's next TC2 update syncs the
        org instead of being skipped, without creating its open deal that never reached Pipedrive
        """
        test_company.tc2_cligency_id = 1009
        test_company.tc2_agency_id = 2009
        test_company.is_deleted = True
        db.add(test_company)
        db.commit()
        pd_only = db.create(
            Company(name='Merged Org', sales_person_id=test_admin.id, price_plan='payg', is_deleted=True)
        )
        deal = db.create(
            Deal(
                name='Unsynced Deal',
                company_id=test_company.id,
                admin_id=test_admin.id,
                pipeline_id=test_pipeline.id,
                stage_id=test_stage.id,
            )
        )
        mock_get_org.return_value = {'data': {'id': 999, 'name': 'Merged Org Ltd'}}

        org_webhook = {
            'meta': {'entity': 'organization', 'action': 'change'},
            'data': {
                'id': 999,
                COMPANY_PD_FIELD_MAP['hermes_id']: f'{pd_only.id}, {test_company.id}',
                'name': 'Merged Org Ltd',
                'owner_id': test_admin.pd_owner_id,
            },
            'previous': None,
        }
        r = client.post(client.app.url_path_for('pipedrive-callback'), **pd_webhook(org_webhook))
        assert r.status_code == 200
        assert r.json() == {'status': 'ok'}

        webhook_data = sample_tc_webhook_data(tc2_cligency_id=1009, tc2_agency_id=2009)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))

        assert r.status_code == 200
        assert r.json() == {'status': 'ok'}

        mock_get_org.assert_called_once_with(999)
        mock_create_org.assert_not_called()
        mock_create_deal.assert_not_called()

        for obj in (test_company, pd_only, deal):
            db.refresh(obj)
        assert (test_company.pd_org_id, test_company.is_deleted) == (999, False)
        assert (pd_only.pd_org_id, pd_only.is_deleted) == (None, True)
        assert deal.status == Deal.STATUS_DELETED


class TestNewCompanyCreationFlow:
    """Test that new companies are created with is_deleted=False and sync properly"""

    @patch('app.pipedrive.tasks.api.create_organisation', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.create_person', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.create_deal', new_callable=AsyncMock)
    async def test_tc2_callback_creates_new_company_not_deleted(
        self, mock_create_deal, mock_create_person, mock_create_org, client, db, test_admin
    ):
        """Test TC2 callback creates new company with is_deleted=False"""
        webhook_data = {
            'events': [
                {
                    'action': 'CREATE',
                    'verb': 'CREATED_A_CLIENT',
                    'subject': {
                        'model': 'Client',
                        'id': 999,
                        'meta_agency': {
                            'id': 888,
                            'name': 'New Signup Company',
                            'status': 'trial',
                            'country': 'United Kingdom (GB)',
                            'website': 'https://newsignup.com',
                            'paid_invoice_count': 0,
                            'created': '2024-01-01T00:00:00Z',
                            'price_plan': 'monthly-payg',
                            'narc': False,
                        },
                        'user': {
                            'first_name': 'New',
                            'last_name': 'User',
                            'email': 'new@newsignup.com',
                            'phone': '+1234567890',
                        },
                        'status': 'trial',
                        'sales_person': {'id': test_admin.tc2_admin_id},
                        'paid_recipients': [
                            {'id': 777, 'first_name': 'New', 'last_name': 'User', 'email': 'new@newsignup.com'},
                        ],
                        'extra_attrs': [],
                    },
                }
            ]
        }

        mock_create_org.return_value = {'data': {'id': 3000}}
        mock_create_person.return_value = {'data': {'id': 4000}}
        mock_create_deal.return_value = {'data': {'id': 5000}}

        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))

        assert r.status_code == 200
        assert r.json() == {'status': 'ok'}

        from sqlmodel import select

        company = db.exec(select(Company).where(Company.tc2_cligency_id == 999)).one()

        assert company.name == 'New Signup Company'
        assert company.is_deleted is False
        assert company.pd_org_id == 3000
        assert company.tc2_status == 'trial'

        mock_create_org.assert_called_once()
        mock_create_person.assert_called_once()

    @patch('app.pipedrive.tasks.api.create_organisation', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.update_organisation', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.get_organisation', new_callable=AsyncMock)
    async def test_tc2_callback_updates_existing_company_preserves_not_deleted(
        self,
        mock_get_org,
        mock_update_org,
        mock_create_org,
        client,
        db,
        test_admin,
        test_company,
        sample_tc_webhook_data,
    ):
        """Test TC2 callback updating existing company preserves is_deleted=False"""
        test_company.tc2_cligency_id = 1007
        test_company.tc2_agency_id = 2007
        test_company.pd_org_id = 1500
        test_company.is_deleted = False
        test_company.paid_invoice_count = 5
        db.add(test_company)
        db.commit()

        webhook_data = sample_tc_webhook_data(tc2_cligency_id=1007, tc2_agency_id=2007)
        webhook_data['events'][0]['subject']['meta_agency']['paid_invoice_count'] = 10

        mock_get_org.return_value = {
            'data': {
                'id': 1500,
                'name': test_company.name,
                COMPANY_PD_FIELD_MAP['paid_invoice_count']: 5,
            }
        }

        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))

        assert r.status_code == 200

        db.refresh(test_company)
        assert test_company.is_deleted is False
        assert test_company.paid_invoice_count == 10
        assert test_company.pd_org_id == 1500

        mock_get_org.assert_called_once()
        mock_update_org.assert_called_once()

    async def test_company_model_defaults_is_deleted_false(self, db, test_admin):
        """Test that Company model defaults is_deleted to False"""
        company = Company(
            name='Test Default Company',
            sales_person_id=test_admin.id,
            tc2_cligency_id=12345,
            tc2_agency_id=54321,
        )

        db.add(company)
        db.commit()
        db.refresh(company)

        assert company.is_deleted is False

    @patch('app.pipedrive.tasks.api.create_organisation', new_callable=AsyncMock)
    async def test_first_time_sync_creates_org_for_non_deleted_company(
        self, mock_create_org, client, db, test_admin, sample_tc_webhook_data
    ):
        """Test that first-time sync creates org in Pipedrive for non-deleted companies"""
        company = db.create(
            Company(
                name='Never Synced Company',
                sales_person_id=test_admin.id,
                tc2_cligency_id=1008,
                tc2_agency_id=2008,
                pd_org_id=None,
                is_deleted=False,
            )
        )

        mock_create_org.return_value = {'data': {'id': 6000}}

        webhook_data = sample_tc_webhook_data(tc2_cligency_id=1008, tc2_agency_id=2008)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))

        assert r.status_code == 200

        mock_create_org.assert_called_once()

        db.refresh(company)
        assert company.pd_org_id == 6000
        assert company.is_deleted is False


def _set_narc(webhook_data: dict, narc: bool) -> dict:
    """Sets the NARC label on a TC2 webhook made by sample_tc_webhook_data"""
    webhook_data['events'][0]['subject']['meta_agency']['narc'] = narc
    return webhook_data


class TestNarcCompanyPurgeAndReturn:
    """A company TC2 labels NARC is deleted from Pipedrive, and comes back when TC2 takes the label off"""

    @patch('app.pipedrive.tasks.api.create_organisation', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.get_organisation', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.delete_organisation', new_callable=AsyncMock)
    async def test_unlabelled_narc_company_gets_a_new_org(
        self, mock_delete_org, mock_get_org, mock_create_org, client, db, test_admin, sample_tc_webhook_data
    ):
        """Purging unlinks the deleted org, so the update that takes the label off creates a new one"""
        company = db.create(
            Company(
                name='Test Company',
                sales_person_id=test_admin.id,
                tc2_cligency_id=1101,
                tc2_agency_id=2101,
                pd_org_id=999,
            )
        )

        webhook_data = _set_narc(sample_tc_webhook_data(tc2_cligency_id=1101, tc2_agency_id=2101), True)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))
        assert r.status_code == 200

        mock_delete_org.assert_called_once_with(999)
        db.refresh(company)
        assert (company.narc, company.pd_org_id, company.is_deleted) == (True, None, False)

        mock_create_org.return_value = {'data': {'id': 1000}}
        webhook_data = _set_narc(sample_tc_webhook_data(tc2_cligency_id=1101, tc2_agency_id=2101), False)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))
        assert r.status_code == 200

        mock_get_org.assert_not_called()
        mock_create_org.assert_called_once()
        db.refresh(company)
        assert (company.narc, company.pd_org_id, company.is_deleted) == (False, 1000, False)

    @patch('app.pipedrive.tasks.api.delete_organisation', new_callable=AsyncMock)
    async def test_delete_webhook_during_purge_leaves_company(
        self, mock_delete_org, client, db, test_admin, sample_tc_webhook_data
    ):
        """
        Pipedrive's delete webhook for the purged org, however soon it arrives, only unlinks the NARC company, so it
        isn't marked deleted
        """
        company = db.create(
            Company(
                name='Test Company',
                sales_person_id=test_admin.id,
                tc2_cligency_id=1102,
                tc2_agency_id=2102,
                pd_org_id=998,
            )
        )
        pd_data = {
            'meta': {'entity': 'organization', 'action': 'deleted'},
            'data': None,
            'previous': {'id': 998, COMPANY_PD_FIELD_MAP['hermes_id']: company.id, 'name': company.name},
        }

        async def delete_webhook_arrives(pd_org_id):
            db.expire_all()
            r = client.post(client.app.url_path_for('pipedrive-callback'), **pd_webhook(pd_data))
            assert r.status_code == 200
            return {'success': True}

        mock_delete_org.side_effect = delete_webhook_arrives

        webhook_data = _set_narc(sample_tc_webhook_data(tc2_cligency_id=1102, tc2_agency_id=2102), True)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))
        assert r.status_code == 200

        mock_delete_org.assert_called_once_with(998)
        db.refresh(company)
        assert (company.pd_org_id, company.is_deleted) == (None, False)

    @patch('app.pipedrive.tasks.api.delete_organisation', new_callable=AsyncMock)
    async def test_delete_webhook_during_purge_leaves_company_unlabelled_meanwhile(
        self, mock_delete_org, client, db, test_admin, sample_tc_webhook_data
    ):
        """
        The delete webhook for the org the purge is deleting only unlinks the company, even if TC2 has taken the label
        off by the time it arrives, so the company gets a new org
        """
        company = db.create(
            Company(
                name='Test Company',
                sales_person_id=test_admin.id,
                tc2_cligency_id=1112,
                tc2_agency_id=2112,
                pd_org_id=990,
            )
        )
        pd_data = {
            'meta': {'entity': 'organization', 'action': 'deleted'},
            'data': None,
            'previous': {'id': 990, COMPANY_PD_FIELD_MAP['hermes_id']: company.id, 'name': company.name},
        }

        async def label_off_then_delete_webhook_arrives(pd_org_id):
            db.expire_all()
            unlabelled = db.get(Company, company.id)
            unlabelled.narc = False
            db.add(unlabelled)
            db.commit()
            r = client.post(client.app.url_path_for('pipedrive-callback'), **pd_webhook(pd_data))
            assert r.status_code == 200
            return {'success': True}

        mock_delete_org.side_effect = label_off_then_delete_webhook_arrives

        webhook_data = _set_narc(sample_tc_webhook_data(tc2_cligency_id=1112, tc2_agency_id=2112), True)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))
        assert r.status_code == 200

        db.refresh(company)
        assert (company.narc, company.pd_org_id, company.is_deleted) == (False, None, False)

    async def test_org_deleted_in_pipedrive_marks_narc_company_deleted(self, client, db, test_admin):
        """
        A NARC company's org deleted or merged in Pipedrive by anything but its purge marks the company deleted, so it
        isn't recreated as a duplicate if the label comes off
        """
        company = db.create(
            Company(
                name='Test Company',
                sales_person_id=test_admin.id,
                tc2_cligency_id=1113,
                tc2_agency_id=2113,
                pd_org_id=989,
                narc=True,
            )
        )
        pd_data = {
            'meta': {'entity': 'organization', 'action': 'deleted'},
            'data': None,
            'previous': {'id': 989, COMPANY_PD_FIELD_MAP['hermes_id']: company.id, 'name': company.name},
        }

        r = client.post(client.app.url_path_for('pipedrive-callback'), **pd_webhook(pd_data))
        assert r.status_code == 200

        db.refresh(company)
        assert (company.pd_org_id, company.is_deleted) == (None, True)

    @patch('app.pipedrive.tasks.api.create_organisation', new_callable=AsyncMock)
    async def test_unlabelling_leaves_narc_company_marked_deleted(
        self, mock_create_org, client, db, test_admin, test_pipeline, test_stage, sample_tc_webhook_data
    ):
        """
        A NARC company already marked deleted stays deleted when TC2 takes the label off, with its lost deals, as sales
        may have deleted its org in Pipedrive or merged it into another
        """
        company = db.create(
            Company(
                name='Test Company',
                sales_person_id=test_admin.id,
                tc2_cligency_id=1103,
                tc2_agency_id=2103,
                narc=True,
                is_deleted=True,
            )
        )
        deal = DealFactory.create_with_db(
            db,
            company_id=company.id,
            pipeline_id=test_pipeline.id,
            stage_id=test_stage.id,
            admin_id=test_admin.id,
            pd_deal_id=775,
            status=Deal.STATUS_LOST,
        )

        webhook_data = _set_narc(sample_tc_webhook_data(tc2_cligency_id=1103, tc2_agency_id=2103), False)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))
        assert r.status_code == 200

        mock_create_org.assert_not_called()
        db.refresh(company)
        db.refresh(deal)
        assert (company.narc, company.pd_org_id, company.is_deleted, deal.status) == (
            False,
            None,
            True,
            Deal.STATUS_LOST,
        )

    @patch('app.pipedrive.tasks.api.create_organisation', new_callable=AsyncMock)
    async def test_narc_update_leaves_deleted_narc_company_deleted(
        self, mock_create_org, client, db, test_admin, sample_tc_webhook_data
    ):
        """A NARC company marked deleted stays deleted while TC2 keeps the label on"""
        company = db.create(
            Company(
                name='Test Company',
                sales_person_id=test_admin.id,
                tc2_cligency_id=1104,
                tc2_agency_id=2104,
                narc=True,
                is_deleted=True,
            )
        )

        webhook_data = _set_narc(sample_tc_webhook_data(tc2_cligency_id=1104, tc2_agency_id=2104), True)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))
        assert r.status_code == 200

        mock_create_org.assert_not_called()
        db.refresh(company)
        assert (company.narc, company.is_deleted) == (True, True)

    @patch('app.pipedrive.tasks.api.delete_organisation', new_callable=AsyncMock)
    async def test_purge_keeps_org_when_delete_fails(
        self, mock_delete_org, client, db, test_admin, sample_tc_webhook_data
    ):
        """A delete Pipedrive refuses keeps the org linked, so the next NARC update tries again"""
        mock_delete_org.side_effect = pipedrive_http_error(500, 'organizations/997', method='DELETE')
        company = db.create(
            Company(
                name='Test Company',
                sales_person_id=test_admin.id,
                tc2_cligency_id=1105,
                tc2_agency_id=2105,
                pd_org_id=997,
            )
        )

        webhook_data = _set_narc(sample_tc_webhook_data(tc2_cligency_id=1105, tc2_agency_id=2105), True)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))
        assert r.status_code == 200

        mock_delete_org.assert_called_once_with(997)
        db.refresh(company)
        assert (company.pd_org_id, company.is_deleted) == (997, False)
        assert await core_redis.redis_client.exists(purged_org_key(997)) == 0

    @patch('app.pipedrive.tasks.api.delete_organisation', new_callable=AsyncMock)
    async def test_purge_marks_deleted_company_whose_org_pipedrive_no_longer_has(
        self, mock_delete_org, client, db, test_admin, sample_tc_webhook_data
    ):
        """
        An org Pipedrive no longer has was merged or deleted there, so the company is marked deleted and isn't recreated
        if the label comes off
        """
        mock_delete_org.side_effect = pipedrive_http_error(404, 'organizations/996', method='DELETE')
        company = db.create(
            Company(
                name='Test Company',
                sales_person_id=test_admin.id,
                tc2_cligency_id=1106,
                tc2_agency_id=2106,
                pd_org_id=996,
            )
        )

        webhook_data = _set_narc(sample_tc_webhook_data(tc2_cligency_id=1106, tc2_agency_id=2106), True)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))
        assert r.status_code == 200

        db.refresh(company)
        assert (company.pd_org_id, company.is_deleted) == (None, True)

    @patch('app.pipedrive.tasks.api.delete_organisation', new_callable=AsyncMock)
    async def test_purge_marks_company_deleted_when_org_merged_during_delete(
        self, mock_delete_org, client, db, test_admin, sample_tc_webhook_data
    ):
        """
        An org sales delete or merge while the purge's DELETE waits is marked deleted when that DELETE gets a 404,
        though its delete webhook arrived first and only unlinked the company, taking the delete for the purge's
        """
        company = db.create(
            Company(
                name='Test Company',
                sales_person_id=test_admin.id,
                tc2_cligency_id=1114,
                tc2_agency_id=2114,
                pd_org_id=988,
            )
        )
        pd_data = {
            'meta': {'entity': 'organization', 'action': 'deleted'},
            'data': None,
            'previous': {'id': 988, COMPANY_PD_FIELD_MAP['hermes_id']: company.id, 'name': company.name},
        }

        async def merged_before_delete(pd_org_id):
            db.expire_all()
            r = client.post(client.app.url_path_for('pipedrive-callback'), **pd_webhook(pd_data))
            assert r.status_code == 200
            raise pipedrive_http_error(404, 'organizations/988', method='DELETE')

        mock_delete_org.side_effect = merged_before_delete

        webhook_data = _set_narc(sample_tc_webhook_data(tc2_cligency_id=1114, tc2_agency_id=2114), True)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))
        assert r.status_code == 200

        db.refresh(company)
        assert (company.pd_org_id, company.is_deleted) == (None, True)
        assert await core_redis.redis_client.exists(purged_org_key(988)) == 0

    @patch('app.pipedrive.tasks.api.delete_organisation', new_callable=AsyncMock)
    async def test_second_narc_update_sends_no_delete(
        self, mock_delete_org, client, db, test_admin, sample_tc_webhook_data
    ):
        """Once its org is deleted and unlinked, a NARC company's later updates make no Pipedrive call"""
        company = db.create(
            Company(
                name='Test Company',
                sales_person_id=test_admin.id,
                tc2_cligency_id=1107,
                tc2_agency_id=2107,
                pd_org_id=995,
            )
        )

        for _ in range(2):
            webhook_data = _set_narc(sample_tc_webhook_data(tc2_cligency_id=1107, tc2_agency_id=2107), True)
            r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))
            assert r.status_code == 200

        mock_delete_org.assert_called_once_with(995)
        db.refresh(company)
        assert (company.pd_org_id, company.is_deleted) == (None, False)

    @patch('app.pipedrive.tasks.api.delete_organisation', new_callable=AsyncMock)
    async def test_purge_leaves_company_no_longer_narc(self, mock_delete_org, db, test_admin):
        """A purge that runs after TC2 took the label off, having waited for the company's lock, deletes nothing"""
        company = db.create(Company(name='Test Company', sales_person_id=test_admin.id, pd_org_id=994, narc=False))

        await purge_company_from_pipedrive(company.id)

        mock_delete_org.assert_not_called()
        db.refresh(company)
        assert company.pd_org_id == 994

    @patch('app.pipedrive.tasks.get_session', side_effect=RuntimeError('database unavailable'))
    @patch('app.pipedrive.tasks.api.delete_organisation', new_callable=AsyncMock)
    async def test_purge_logs_an_error_it_cannot_handle(self, mock_delete_org, mock_get_session, caplog):
        """A purge that fails outside its Pipedrive call logs the error rather than raising it"""
        await purge_company_from_pipedrive(1)

        mock_delete_org.assert_not_called()
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR] == [
            'Error purging company 1: database unavailable'
        ]

    @patch('app.pipedrive.tasks.api.update_deal', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.get_deal', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.create_organisation', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.delete_organisation', new_callable=AsyncMock)
    async def test_unlabelling_reopens_the_deals_narc_closed(
        self,
        mock_delete_org,
        mock_create_org,
        mock_get_deal,
        mock_update_deal,
        client,
        db,
        test_admin,
        test_pipeline,
        test_stage,
        sample_tc_webhook_data,
    ):
        """
        The open deal the NARC label closed in Hermes, which Pipedrive still has open, is open again when the label
        comes off, with the company's TC2 status, so the sync moves it to the new org rather than marking it lost. A
        deal never sent to Pipedrive stays as it is
        """
        company = db.create(
            Company(
                name='Test Company',
                sales_person_id=test_admin.id,
                tc2_cligency_id=1109,
                tc2_agency_id=2109,
                pd_org_id=992,
                tc2_status='active',
            )
        )
        deal = DealFactory.create_with_db(
            db,
            company_id=company.id,
            pipeline_id=test_pipeline.id,
            stage_id=test_stage.id,
            admin_id=test_admin.id,
            pd_deal_id=777,
            tc2_status='trial',
        )
        unsent_deal = DealFactory.create_with_db(
            db, company_id=company.id, pipeline_id=test_pipeline.id, stage_id=test_stage.id, admin_id=test_admin.id
        )

        webhook_data = _set_narc(sample_tc_webhook_data(tc2_cligency_id=1109, tc2_agency_id=2109), True)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))
        assert r.status_code == 200
        db.refresh(deal)
        assert deal.status == Deal.STATUS_LOST

        mock_create_org.return_value = {'data': {'id': 1002}}
        mock_get_deal.return_value = {'data': {'id': 777, 'status': 'open', 'org_id': 992}}
        webhook_data = _set_narc(sample_tc_webhook_data(tc2_cligency_id=1109, tc2_agency_id=2109), False)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))
        assert r.status_code == 200

        db.refresh(deal)
        db.refresh(unsent_deal)
        assert (deal.status, unsent_deal.status) == (Deal.STATUS_OPEN, Deal.STATUS_LOST)
        mock_update_deal.assert_called_once_with(
            777,
            {
                'title': deal.name,
                'org_id': 1002,
                'owner_id': test_admin.pd_owner_id,
                'custom_fields': {
                    DEAL_PD_FIELD_MAP['hermes_id']: str(deal.id),
                    DEAL_PD_FIELD_MAP['tc2_cligency_url']: 'https://secure.tutorcruncher.com/clients/1109/',
                    DEAL_PD_FIELD_MAP['paid_invoice_count']: '0',
                    DEAL_PD_FIELD_MAP['tc2_status']: 'active',
                },
            },
        )

    @patch('app.pipedrive.tasks.api.update_deal', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.get_deal', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.create_organisation', new_callable=AsyncMock)
    async def test_unlabelling_leaves_deal_sales_lost_lost(
        self,
        mock_create_org,
        mock_get_deal,
        mock_update_deal,
        client,
        db,
        test_admin,
        test_pipeline,
        test_stage,
        sample_tc_webhook_data,
    ):
        """A lost deal Pipedrive also has lost stays lost when the label comes off, and nothing is sent for it"""
        company = db.create(
            Company(
                name='Test Company', sales_person_id=test_admin.id, tc2_cligency_id=1110, tc2_agency_id=2110, narc=True
            )
        )
        deal = DealFactory.create_with_db(
            db,
            company_id=company.id,
            pipeline_id=test_pipeline.id,
            stage_id=test_stage.id,
            admin_id=test_admin.id,
            pd_deal_id=776,
            status=Deal.STATUS_LOST,
        )
        mock_create_org.return_value = {'data': {'id': 1003}}
        mock_get_deal.return_value = {'data': {'id': 776, 'status': 'lost'}}

        webhook_data = _set_narc(sample_tc_webhook_data(tc2_cligency_id=1110, tc2_agency_id=2110), False)
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))
        assert r.status_code == 200

        mock_get_deal.assert_called_once_with(776)
        mock_update_deal.assert_not_called()
        db.refresh(deal)
        assert deal.status == Deal.STATUS_LOST

    @patch('app.pipedrive.tasks.api.update_deal', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.get_deal', new_callable=AsyncMock)
    @patch('app.pipedrive.tasks.api.create_organisation', new_callable=AsyncMock)
    async def test_unlabelling_leaves_paying_company_deals_lost(
        self,
        mock_create_org,
        mock_get_deal,
        mock_update_deal,
        client,
        db,
        test_admin,
        test_pipeline,
        test_stage,
        sample_tc_webhook_data,
    ):
        """
        A paying company's lost deals stay lost when the label comes off, as its sync never reads a deal's status from
        Pipedrive, so it couldn't set one sales lost back to lost
        """
        company = db.create(
            Company(
                name='Test Company', sales_person_id=test_admin.id, tc2_cligency_id=1111, tc2_agency_id=2111, narc=True
            )
        )
        deal = DealFactory.create_with_db(
            db,
            company_id=company.id,
            pipeline_id=test_pipeline.id,
            stage_id=test_stage.id,
            admin_id=test_admin.id,
            pd_deal_id=774,
            status=Deal.STATUS_LOST,
        )
        mock_create_org.return_value = {'data': {'id': 1004}}

        webhook_data = _set_narc(sample_tc_webhook_data(tc2_cligency_id=1111, tc2_agency_id=2111), False)
        webhook_data['events'][0]['subject']['meta_agency']['paid_invoice_count'] = 3
        r = client.post(client.app.url_path_for('tc2-callback'), **tc2_webhook(webhook_data))
        assert r.status_code == 200

        mock_create_org.assert_called_once()
        mock_get_deal.assert_not_called()
        mock_update_deal.assert_not_called()
        db.refresh(deal)
        assert deal.status == Deal.STATUS_LOST
