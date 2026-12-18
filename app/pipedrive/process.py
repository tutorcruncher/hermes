import logging
from functools import cached_property

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import select

from app.core import redis as core_redis
from app.core.database import DBSession
from app.main_app.models import Admin, Company, Contact, Deal, Pipeline, Stage
from app.pipedrive.field_mappings import COMPANY_PD_FIELD_MAP, CONTACT_PD_FIELD_MAP, DEAL_PD_FIELD_MAP
from app.pipedrive.models import Organisation, PDDeal, PDPipeline, PDStage, Person

logger = logging.getLogger('hermes.pipedrive')

PURGED_ORG_SECONDS = 3600


def purged_org_key(pd_org_id: int) -> str:
    """The Redis key marking an org a NARC purge is deleting, so its delete webhook only unlinks the company"""
    return f'hermes:narc-purged-org:{pd_org_id}'


def _contact_from_pd_person(pd_person: Person, company_id: int) -> Contact:
    return Contact(
        pd_person_id=pd_person.id,
        company_id=company_id,
        first_name=pd_person.first_name[:255] if pd_person.first_name else None,
        last_name=pd_person.last_name[:255] if pd_person.last_name else None,
        email=pd_person.email,
        phone=pd_person.phone,
    )


def mark_deleted_from_pipedrive(db: DBSession, obj: Company | Contact | Deal, pd_id_field: str) -> None:
    """
    Record in Hermes that the object no longer exists in Pipedrive: a deal gets the deleted status, a company or
    contact is flagged is_deleted, and the Pipedrive id is cleared. The row is kept because its data may still be
    useful. Used by the delete webhook and by syncs that get a 404/410 from Pipedrive.
    """
    pd_id = getattr(obj, pd_id_field)
    if isinstance(obj, Deal):
        obj.status = Deal.STATUS_DELETED
    else:
        obj.is_deleted = True
    setattr(obj, pd_id_field, None)
    db.add(obj)
    db.commit()
    logger.info(f'Cleared {pd_id_field} {pd_id} from {type(obj).__name__}:{obj.id} (marked as deleted in Pipedrive)')


class PipedriveObjProcessor:
    hermes_model = NotImplemented
    pd_model = NotImplemented
    pd_id_field = NotImplemented

    def __init__(self, db: DBSession):
        self.db = db

    @cached_property
    def hermes_admin_ids(self) -> dict[int, int]:
        return {admin.pd_owner_id: admin.id for admin in self.db.exec(select(Admin)).all()}

    async def save_obj(
        self, obj: Company | Contact | Deal, new_pd_obj: Organisation | Person | PDDeal, action: str
    ) -> Company | Contact | Deal:
        self.db.add(obj)
        self.db.commit()
        self.db.refresh(obj)
        logger.info(
            '%s %s:%s from Pipedrive %s:%s with data %r',
            action,
            self.hermes_model,
            obj.id,
            self.pd_model,
            new_pd_obj.id,
            new_pd_obj.model_dump(mode='json'),
        )
        return obj

    async def delete_obj(self, pd_obj: Organisation | Person | PDDeal):
        hermes_obj = self._linked_obj(pd_obj)
        if hermes_obj:
            mark_deleted_from_pipedrive(self.db, hermes_obj, self.pd_id_field)
        return None

    def _linked_obj(self, pd_obj) -> Company | Contact | Deal | None:
        """The Hermes object linked to the Pipedrive one by its Pipedrive id"""
        return self.db.exec(
            select(self.hermes_model).where(getattr(self.hermes_model, self.pd_id_field) == pd_obj.id)
        ).one_or_none()

    def _find_obj(self, pd_obj) -> Company | Contact | Deal | None:
        """
        The Hermes object to update from the Pipedrive one: the one linked by Pipedrive id, else the one its hermes_id
        names if that is linked to no other Pipedrive object. A hermes_id can be an id from before the move to Hermes
        v3, which no object has or which a newer, unrelated object now has, or a duplicate Pipedrive person's, so
        an object linked elsewhere is never updated from it. A merged object's hermes_id lists every merged id, see
        _find_merged_obj.
        """
        hermes_id = getattr(pd_obj, 'hermes_id', None)
        if isinstance(hermes_id, str) and ',' in hermes_id:
            return self._find_merged_obj(pd_obj)

        hermes_obj = self._linked_obj(pd_obj)
        if hermes_obj or not hermes_id:
            return hermes_obj

        hermes_obj = self.db.get(self.hermes_model, hermes_id)
        if not hermes_obj:
            logger.warning(
                f'Not updating from Pipedrive {self.pd_model.__name__} {pd_obj.id}: no {self.hermes_model.__name__} '
                f'is linked to it or has hermes_id {hermes_id}'
            )
            return None
        if linked_id := getattr(hermes_obj, self.pd_id_field):
            logger.warning(
                f'Not updating {self.hermes_model.__name__} {hermes_obj.id} from Pipedrive {self.pd_model.__name__} '
                f'{pd_obj.id}: it is linked to {self.pd_id_field} {linked_id}'
            )
            return None
        return hermes_obj

    def _find_merged_obj(self, pd_obj) -> Company | Contact | Deal | None:
        """
        The object linked to the merged Pipedrive one wins, else the first live one its hermes_id lists that is linked
        to no other Pipedrive object. The other live listed ones with no Pipedrive id are marked deleted, as their next
        sync would create a duplicate. Listed ones linked to another Pipedrive object are left as they are: Pipedrive
        sends a delete webhook for each merged-away object, which marks the object linked to it deleted, and a listed
        id can be an old id that a newer, unrelated object now has. A deleted one has no Pipedrive id and is not
        brought back, as its next sync would create a duplicate.
        """
        hermes_ids = list(dict.fromkeys(int(i.strip()) for i in str(pd_obj.hermes_id).split(',')))
        listed = [obj for i in hermes_ids if (obj := self.db.get(self.hermes_model, i))]
        unlinked = [obj for obj in listed if not obj.is_deleted and not getattr(obj, self.pd_id_field)]
        winner = self._linked_obj(pd_obj) or next(iter(unlinked), None)

        record = f'Pipedrive {self.pd_model.__name__} {pd_obj.id} with hermes_id {pd_obj.hermes_id}'
        model_name = self.hermes_model.__name__
        if winner:
            logger.info(f'Detected merged entity, updating {model_name} {winner.id} from {record}')
        elif listed:
            logger.warning(
                f'Not updating from {record}: every {model_name} it lists is deleted or linked to another '
                f'{self.pd_id_field}'
            )
        else:
            logger.warning(f'Not updating from {record}: no {model_name} is linked to it or listed in its hermes_id')

        losers = [obj for obj in unlinked if obj is not winner]
        for loser in losers:
            loser.is_deleted = True
            self.db.add(loser)
        if losers:
            self.db.commit()
            logger.info(f'Marked {model_name} {[obj.id for obj in losers]} deleted: listed by {record}')
        return winner

    async def _update_obj(
        self, hermes_obj: Company | Contact | Deal, pd_obj: Organisation | Person | PDDeal
    ) -> Company | Contact | Deal:
        raise NotImplementedError

    async def _add_obj(self, new_pd_obj: Organisation | Person | PDDeal) -> Company | Contact | Deal | None:
        """Build a new Hermes object from the Pipedrive one, or return None when it cannot be stored in Hermes"""
        raise NotImplementedError

    def _on_created(self, hermes_obj: Company | Contact | Deal, pd_obj: Organisation | Person | PDDeal) -> None:
        """Runs after a brand-new object from Pipedrive has been saved"""
        pass

    async def process(
        self, old_pd_obj: Organisation | Person | PDDeal | None, new_pd_obj: Organisation | Person | PDDeal | None
    ):
        if not new_pd_obj:
            # The object has been deleted
            await self.delete_obj(old_pd_obj)
        elif hermes_obj := self._find_obj(new_pd_obj):
            updated_obj = await self._update_obj(hermes_obj=hermes_obj, pd_obj=new_pd_obj)
            await self.save_obj(updated_obj, new_pd_obj, 'Updated')
        elif not getattr(new_pd_obj, 'hermes_id', None):
            # The object is brand new
            new_obj = await self._add_obj(new_pd_obj)
            if new_obj:
                try:
                    await self.save_obj(new_obj, new_pd_obj, 'Created')
                except IntegrityError:
                    self.db.rollback()
                    hermes_obj = self._linked_obj(new_pd_obj)
                    if not hermes_obj:
                        raise
                    # Another process linked an object to this Pipedrive id between the lookup and the insert
                    logger.info(
                        f'Not creating from Pipedrive {self.pd_model.__name__} {new_pd_obj.id}: '
                        f'{self.hermes_model.__name__} {hermes_obj.id} was linked to it first'
                    )
                else:
                    self._on_created(new_obj, new_pd_obj)


class _LinkedObjProcessor(PipedriveObjProcessor):
    """
    Orgs and deals are found by the Pipedrive id Hermes links to them before their hermes_id, because a merged org's
    hermes_id can list ids that are no Hermes company's or belong to another live company. With none linked, the
    object _listed_id picks from the hermes_id is used if it is not linked to another Pipedrive object, and the org
    webhook links the company to the org. A company whose org was merged away or deleted is brought back that way, so
    the surviving org's deals find it. A deleted deal is not brought back, as a deal webhook doesn't link it and its next
    sync would create a duplicate. A NARC company is never linked, as its next TC2 update would delete the org from
    Pipedrive. The other merged ids are not marked deleted, as a merged-away object's next sync gets a 404/410 from
    Pipedrive and marks it deleted.
    """

    def _listed_id(self, pd_obj: Organisation | PDDeal) -> int:
        """The id the hermes_id lists first"""
        return int(str(pd_obj.hermes_id).split(',')[0])

    def _find_obj(self, pd_obj: Organisation | PDDeal) -> Company | Deal | None:
        hermes_obj = self._linked_obj(pd_obj)
        if hermes_obj or not pd_obj.hermes_id:
            return hermes_obj

        hermes_id = self._listed_id(pd_obj)
        hermes_obj = self.db.get(self.hermes_model, hermes_id)
        if not hermes_obj:
            logger.warning(
                f'Not updating from Pipedrive {self.pd_model.__name__} {pd_obj.id}: no {self.hermes_model.__name__} '
                f'is linked to it or has hermes_id {pd_obj.hermes_id}'
            )
            return None

        record = f'{self.hermes_model.__name__} {hermes_id} from Pipedrive {self.pd_model.__name__} {pd_obj.id}'
        if linked_id := getattr(hermes_obj, self.pd_id_field):
            logger.warning(f'Not updating {record}: it is linked to {self.pd_id_field} {linked_id}')
            return None
        if isinstance(hermes_obj, Deal) and hermes_obj.status == Deal.STATUS_DELETED:
            logger.warning(f'Not updating {record}: it is deleted')
            return None
        if isinstance(hermes_obj, Company) and hermes_obj.narc:
            logger.warning(f'Not updating {record}: it is NARC')
            return None
        return hermes_obj


class OrganisationProcessor(_LinkedObjProcessor):
    hermes_model = Company
    pd_model = Organisation
    pd_id_field = 'pd_org_id'

    @property
    def custom_field_names(self):
        return [
            f
            for f in list(COMPANY_PD_FIELD_MAP.keys())
            # receive_marketing_emails, operate_as_ea and tc2_status are TC2-authoritative; Pipedrive must not write them
            # back. country follows the org address (_update_obj); the custom Country field is sales' and never read.
            if f
            not in [
                'hermes_id',
                'bdr_person_id',
                'support_person_id',
                'tc2_cligency_url',
                'receive_marketing_emails',
                'operate_as_ea',
                'tc2_status',
                'country',
            ]
        ]

    async def _add_obj(self, pd_obj: Organisation) -> Company:
        kwargs = {
            'name': pd_obj.name[:255],
            'country': pd_obj.address_country,
            'pd_org_id': pd_obj.id,
            'sales_person_id': self.hermes_admin_ids[pd_obj.owner_id],
        }
        kwargs.update({f: getattr(pd_obj, f) for f in self.custom_field_names})
        if pd_obj.bdr_person_id and pd_obj.bdr_person_id in self.hermes_admin_ids:
            kwargs['bdr_person_id'] = self.hermes_admin_ids[pd_obj.bdr_person_id]
        if pd_obj.support_person_id and pd_obj.support_person_id in self.hermes_admin_ids:
            kwargs['support_person_id'] = self.hermes_admin_ids[pd_obj.support_person_id]
        return Company(**kwargs)

    async def delete_obj(self, pd_obj: Organisation):
        """
        The org a NARC purge deleted is only unlinked from its company, which stays live and gets a new org if TC2 takes
        the label off. Any other delete, by sales or a merge, marks the company deleted as before
        """
        company = self._linked_obj(pd_obj)
        if company and await core_redis.redis_client.exists(purged_org_key(pd_obj.id)):
            company.pd_org_id = None
            self.db.add(company)
            self.db.commit()
            logger.info(f'Unlinked organization {pd_obj.id} deleted by the purge from company {company.id}')
            return None
        return await super().delete_obj(pd_obj)

    def _listed_id(self, pd_obj: Organisation) -> int:
        """
        The first company the hermes_id lists that has a TC2 client, else the first id. TC2 updates only reach the
        company with the TC2 client, so with another company linked the org would never get its TC2 data. While that
        company is still linked to its merged-away org it is skipped, and it is linked on the org's next change once the
        delete webhook or a sync's 404 has cleared the old link.
        """
        hermes_ids = [int(i) for i in str(pd_obj.hermes_id).split(',')]
        tc2_ids = set(
            self.db.exec(
                select(Company.id).where(Company.id.in_(hermes_ids), Company.tc2_cligency_id.is_not(None))
            ).all()
        )
        return next((i for i in hermes_ids if i in tc2_ids), hermes_ids[0])

    def _delete_unsynced_deals(self, company: Company) -> None:
        """
        Mark deleted the open deals of a company being brought back that never reached Pipedrive, as they are from
        before the company was deleted and its next sync would create them in Pipedrive
        """
        deals = self.db.exec(
            select(Deal).where(
                Deal.company_id == company.id, Deal.status == Deal.STATUS_OPEN, Deal.pd_deal_id.is_(None)
            )
        ).all()
        for deal in deals:
            deal.status = Deal.STATUS_DELETED
            self.db.add(deal)
        if deals:
            logger.info(f'Marked deals {[d.id for d in deals]} of Company {company.id} deleted: never in Pipedrive')

    async def _update_obj(self, hermes_obj: Company, pd_obj: Organisation) -> Company:
        if hermes_obj.pd_org_id != pd_obj.id:
            logger.info(f'Linking Company {hermes_obj.id} to pd_org_id {pd_obj.id} (deleted: {hermes_obj.is_deleted})')
            hermes_obj.pd_org_id = pd_obj.id
        if hermes_obj.is_deleted:
            self._delete_unsynced_deals(hermes_obj)
        hermes_obj.is_deleted = False

        if pd_obj.name and hermes_obj.name != pd_obj.name[:255]:
            hermes_obj.name = pd_obj.name[:255]
        if pd_obj.address_country and hermes_obj.country != pd_obj.address_country:
            hermes_obj.country = pd_obj.address_country

        if pd_obj.owner_id and pd_obj.owner_id in self.hermes_admin_ids:
            new_sales_person_id = self.hermes_admin_ids[pd_obj.owner_id]
            if hermes_obj.sales_person_id != new_sales_person_id:
                hermes_obj.sales_person_id = new_sales_person_id

        if pd_obj.bdr_person_id and pd_obj.bdr_person_id in self.hermes_admin_ids:
            new_bdr_id = self.hermes_admin_ids[pd_obj.bdr_person_id]
            if hermes_obj.bdr_person_id != new_bdr_id:
                hermes_obj.bdr_person_id = new_bdr_id

        if pd_obj.support_person_id and pd_obj.support_person_id in self.hermes_admin_ids:
            new_support_id = self.hermes_admin_ids[pd_obj.support_person_id]
            if hermes_obj.support_person_id != new_support_id:
                hermes_obj.support_person_id = new_support_id

        for f in self.custom_field_names:
            pd_val = getattr(pd_obj, f)
            if pd_val is not None and pd_val != getattr(hermes_obj, f):
                setattr(hermes_obj, f, pd_val)
        return hermes_obj


class PersonProcessor(PipedriveObjProcessor):
    hermes_model = Contact
    pd_model = Person
    pd_id_field = 'pd_person_id'

    @property
    def custom_field_names(self):
        return [f for f in list(CONTACT_PD_FIELD_MAP.keys()) if f != 'hermes_id']

    async def _add_obj(self, pd_obj: Person) -> Contact | None:
        if not pd_obj.org_id:
            # Comparing pd_org_id with None would match every company without a Pipedrive organisation
            logger.info(f'Skipping Pipedrive person {pd_obj.id}: it has no organisation and a contact needs a company')
            return None
        company = self.db.exec(select(Company).where(Company.pd_org_id == pd_obj.org_id)).one_or_none()
        if not company:
            # The org's own webhook can come after the person's, or the org was deleted
            logger.warning(f'Skipping Pipedrive person {pd_obj.id}: no company is linked to pd_org_id {pd_obj.org_id}')
            return None
        return _contact_from_pd_person(pd_obj, company.id)

    async def _update_obj(self, hermes_obj: Contact, pd_obj: Person) -> Contact:
        # is_deleted is left as it is: brought back without its pd_person_id, the next sync would duplicate the person
        if not hermes_obj.pd_person_id and not hermes_obj.is_deleted:
            # Found by hermes_id with no person linked: its next sync would otherwise create a duplicate person
            logger.info(f'Linking Contact {hermes_obj.id} to pd_person_id {pd_obj.id}')
            hermes_obj.pd_person_id = pd_obj.id
        if pd_obj.first_name and pd_obj.first_name[:255] != hermes_obj.first_name:
            hermes_obj.first_name = pd_obj.first_name[:255]
        if pd_obj.last_name and pd_obj.last_name[:255] != hermes_obj.last_name:
            hermes_obj.last_name = pd_obj.last_name[:255]
        if pd_obj.phone and pd_obj.phone != hermes_obj.phone:
            hermes_obj.phone = pd_obj.phone
        if pd_obj.email and pd_obj.email != hermes_obj.email:
            hermes_obj.email = pd_obj.email

        if pd_obj.org_id:
            org_id = pd_obj.org_id
            if isinstance(org_id, list) and len(org_id) > 0:
                # For merges, get the first one.
                org_id = org_id[0]

            company = self.db.exec(select(Company).where(Company.pd_org_id == org_id)).one_or_none()
            if company and company.id != hermes_obj.company_id:
                hermes_obj.company_id = company.id
        return hermes_obj


class PDDealProcessor(_LinkedObjProcessor):
    hermes_model = Deal
    pd_model = PDDeal
    pd_id_field = 'pd_deal_id'

    @property
    def custom_field_names(self):
        return [f for f in list(DEAL_PD_FIELD_MAP.keys()) if f != 'hermes_id']

    def __init__(self, db: DBSession):
        super().__init__(db)
        # (deal id, Pipedrive person id) pairs whose person the view fetches in a background task
        self.contacts_to_fetch: list[tuple[int, int]] = []

    async def _add_obj(self, pd_obj: PDDeal) -> Deal | None:
        if not pd_obj.org_id:
            # Comparing pd_org_id with None would match every company without a Pipedrive organisation
            logger.info(f'Skipping Pipedrive deal {pd_obj.id}: it has no organisation and a deal needs a company')
            return None
        company = self.db.exec(select(Company).where(Company.pd_org_id == pd_obj.org_id)).one_or_none()
        if not company:
            # The org's own webhook can come after the deal's, or the org was deleted. The deal's next change adds it
            logger.warning(f'Skipping Pipedrive deal {pd_obj.id}: no company is linked to pd_org_id {pd_obj.org_id}')
            return None
        pipeline = self.db.exec(select(Pipeline).where(Pipeline.pd_pipeline_id == pd_obj.pipeline_id)).one()
        stage = self.db.exec(select(Stage).where(Stage.pd_stage_id == pd_obj.stage_id)).one()

        kwargs = {
            'pd_deal_id': pd_obj.id,
            'name': pd_obj.title[:255],
            'status': pd_obj.status,
            'admin_id': self.hermes_admin_ids[pd_obj.user_id],
            'company_id': company.id,
            'pipeline_id': pipeline.id,
            'stage_id': stage.id,
        }

        if pd_obj.person_id:
            contact = self.db.exec(select(Contact).where(Contact.pd_person_id == pd_obj.person_id)).one_or_none()
            if contact:
                kwargs['contact_id'] = contact.id
        kwargs.update({f: getattr(pd_obj, f) for f in self.custom_field_names})
        return Deal(**kwargs)

    def _on_created(self, hermes_obj: Deal, pd_obj: PDDeal) -> None:
        # A deal made outside Hermes can link a person whose own webhook was skipped because it had no organisation
        if not hermes_obj.contact_id and pd_obj.person_id:
            self.contacts_to_fetch.append((hermes_obj.id, pd_obj.person_id))

    async def _update_obj(self, hermes_obj: Deal, pd_obj: PDDeal) -> Deal:
        if pd_obj.title and pd_obj.title[:255] != hermes_obj.name:
            hermes_obj.name = pd_obj.title[:255]
        if pd_obj.status and pd_obj.status != hermes_obj.status:
            hermes_obj.status = pd_obj.status

        if pd_obj.user_id:
            new_admin_id = self.hermes_admin_ids[pd_obj.user_id]
            if hermes_obj.admin_id != new_admin_id:
                hermes_obj.admin_id = new_admin_id

        if pd_obj.pipeline_id:
            pipeline = self.db.exec(select(Pipeline).where(Pipeline.pd_pipeline_id == pd_obj.pipeline_id)).one_or_none()
            if pipeline and pipeline.id != hermes_obj.pipeline_id:
                hermes_obj.pipeline_id = pipeline.id

        if pd_obj.stage_id:
            stage = self.db.exec(select(Stage).where(Stage.pd_stage_id == pd_obj.stage_id)).one_or_none()
            if stage and stage.id != hermes_obj.stage_id:
                hermes_obj.stage_id = stage.id

        if pd_obj.org_id:
            company = self.db.exec(select(Company).where(Company.pd_org_id == pd_obj.org_id)).one_or_none()
            if not company:
                logger.warning(
                    f'Keeping company {hermes_obj.company_id} on Deal {hermes_obj.id}: no company is linked to '
                    f'pd_org_id {pd_obj.org_id}'
                )
            elif company.id != hermes_obj.company_id:
                hermes_obj.company_id = company.id

        if pd_obj.person_id:
            contact = self.db.exec(select(Contact).where(Contact.pd_person_id == pd_obj.person_id)).one_or_none()
            if contact and contact.id != hermes_obj.contact_id:
                hermes_obj.contact_id = contact.id

        for f in self.custom_field_names:
            pd_val = getattr(pd_obj, f)
            if pd_val is not None and pd_val != getattr(hermes_obj, f):
                setattr(hermes_obj, f, pd_val)

        return hermes_obj


class PDPipelineProcessor(PipedriveObjProcessor):
    hermes_model = Pipeline
    pd_model = PDPipeline
    pd_id_field = 'pd_pipeline_id'

    async def delete_obj(self, pd_obj: PDPipeline):
        # Pipelines shouldn't be deleted from Hermes, just ignore deletion events
        logger.info(f'Ignoring deletion of pipeline {pd_obj.id} - pipelines are not deleted from Hermes')
        return None

    async def _add_obj(self, pd_obj: PDPipeline) -> Pipeline:
        # It's a new pipeline, we create it with the first stage we have.
        stage = self.db.exec(select(Stage)).first()
        return Pipeline(pd_pipeline_id=pd_obj.id, name=pd_obj.name, dft_entry_stage_id=stage.id)

    async def _update_obj(self, hermes_obj: Pipeline, pd_obj: PDPipeline) -> Pipeline:
        if pd_obj.name and hermes_obj.name != pd_obj.name[:255]:
            hermes_obj.name = pd_obj.name[:255]
        return hermes_obj


class PDStageProcessor(PipedriveObjProcessor):
    hermes_model = Stage
    pd_model = PDStage
    pd_id_field = 'pd_stage_id'

    async def delete_obj(self, pd_obj: PDStage):
        # Stages shouldn't be deleted from Hermes, just ignore deletion events
        logger.info(f'Ignoring deletion of stage {pd_obj.id} - stages are not deleted from Hermes')
        return None

    async def _add_obj(self, pd_obj: PDStage) -> Stage:
        return Stage(pd_stage_id=pd_obj.id, name=pd_obj.name)

    async def _update_obj(self, hermes_obj: Stage, pd_obj: PDStage) -> Stage:
        if pd_obj.name and hermes_obj.name != pd_obj.name[:255]:
            hermes_obj.name = pd_obj.name[:255]
        return hermes_obj


def find_or_create_pd_contact(db: DBSession, pd_person: Person, company: Company) -> tuple[Contact | None, str]:
    """
    Find or create the contact for a Pipedrive person linked to a deal of `company`, returning it with the outcome.

    The callbooker books into the newest contact with the booker's email, so a new contact is only created when no
    other contact has its email. Otherwise it would take over another company's bookings. Flushes, never commits.
    """
    contact = db.exec(select(Contact).where(Contact.pd_person_id == pd_person.id)).one_or_none()
    if contact:
        return contact, 'existing'
    if pd_person.hermes_id:
        # Hermes created this person, so its contact already exists
        return None, 'hermes_id'
    if pd_person.org_id and pd_person.org_id != company.pd_org_id:
        # Syncing the contact would move the person out of their own organisation in Pipedrive
        return None, 'other_org'
    if not pd_person.email:
        # The callbooker can't book a contact with no email, and without one the person can't be checked against
        # the existing contacts below
        return None, 'no_email'

    # Deleted contacts count too, because the callbooker's email lookup doesn't skip them
    same_email = db.exec(select(Contact).where(func.lower(Contact.email) == pd_person.email.lower())).all()
    if len(same_email) == 1:
        match = same_email[0]
        if match.company_id == company.id and not match.is_deleted and not match.pd_person_id:
            match.pd_person_id = pd_person.id
            db.add(match)
            db.flush()
            return match, 'adopted'
    if same_email:
        return None, 'email_elsewhere'

    contact = _contact_from_pd_person(pd_person, company.id)
    db.add(contact)
    db.flush()
    return contact, 'created'
