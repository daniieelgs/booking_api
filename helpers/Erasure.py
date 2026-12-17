"""Supresión de los datos de una persona (art. 17 RGPD, #224). Es la contraparte de `helpers/Privacy.py` (acceso) y comparte con él quién es la persona
(`Subject`): solo se borra lo que coincide con el identificador verificado, y una ficha `client` compartida por dos personas no se toca.

Orden (cada paso deja el estado consistente, y repetir la operación es inofensivo). Sin `PRIVACY_HMAC_KEY` no se empieza (las bajas no se podrían seudonimizar):
1. Las reservas futuras se **cancelan** y se avisa al cliente con el correo de cancelación de siempre (síncrono: la reserva va a dejar de existir, una tarea posterior
   ya no la encontraría). Un fallo de SMTP se registra y no impide la supresión: el derecho prevalece.
2. Se intenta copiar al almacén lo que aún no esté (hechos sin datos personales), para que las estadísticas no pierdan esas reservas.
3. En una sola transacción: se borran las reservas (con `service_booking`, `reminder`, `reminder_consent` y `booking_staff_creation`), la ficha `client` exclusiva (con sus
   inscripciones), los teléfonos excluidos que eran suyos, y las bajas de recordatorios **se seudonimizan** (HMAC): se sigue respetando la baja sin guardar el dato.
4. En el almacén los hechos se quedan (no tienen nombre, correo ni teléfono) y se marcan `source_deleted` **antes** de borrar, para que la reconciliación no los convierta en cancelados.
   Su `client_ref` queda como un número sin nadie detrás (decisión del 07/12).
Logs (90 días) y copias (35 días) caducan solos: no se tocan aquí; `docs/db-backups.md` explica cómo reaplicar las supresiones al restaurar una copia.
"""
from dataclasses import dataclass, field
from typing import List, Set

from sqlalchemy import func, update

import globals as g
from db import commit, rollback
from globals import log
from helpers import WarehouseEtl
from helpers.BookingController import cancelBooking
from helpers.DatetimeHelper import now as local_now
from helpers.EmailController import send_cancelled_booking_mail
from helpers.Privacy import CHANNEL_EMAIL, CHANNEL_PHONE, Subject, _chunks
from helpers.Purge import _belongs_to_local
from helpers.PrivacyKeys import PSEUDONYM_PREFIX, PrivacyConfigError, fold_email, pseudonym
from models.blocked_email import BlockedEmailModel
from models.blocked_phone import BlockedPhoneModel
from models.booking import BookingModel
from models.booking_staff_creation import BookingStaffCreationModel
from models.client import ClientModel
from models.excluded_phone import ExcludedPhoneModel
from models.local import LocalModel
from models.reminder import ReminderModel
from models.reminder_consent import ReminderConsentModel
from models.reminder_enrollment import ReminderEnrollmentModel
from models.service_booking import ServiceBookingModel
from models.status import StatusModel


# Tablas que esta supresión toca; un test la compara con las reglas `erase` (DELETE o PSEUDONYMIZE) de `ClientDataMap`, para que no diverjan.
ERASED_TABLES = {'booking', 'client', 'reminder_enrollment', 'reminder_consent', 'reminder', 'service_booking', 'booking_staff_creation',
                 'local_reminder_excluded_phone', 'blocked_email', 'blocked_phone'}


@dataclass
class ErasureResult:
    bookings: int = 0
    cancelled_future: int = 0
    notices_failed: int = 0
    clients: int = 0
    blocklist_pseudonymized: int = 0
    excluded_phones: int = 0
    distinct_emails: int = 0  # correos distintos entre las reservas a borrar: más de uno = el teléfono es de varias personas
    warehouse: str = ''  # `ok`, `no_warehouse` o `failed`: si las estadísticas pudieron copiarse antes de borrar
    notes: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {'bookings': self.bookings, 'cancelled_future': self.cancelled_future, 'clients': self.clients,
                'blocklist_pseudonymized': self.blocklist_pseudonymized, 'excluded_phones': self.excluded_phones, 'distinct_emails': self.distinct_emails}


def _future_bookings(subject: Subject, local: LocalModel) -> List[BookingModel]:
    """Reservas vivas (confirmadas o pendientes) cuya cita aún no ha terminado, con la hora de reloj del propio local."""
    now = local_now(local.location).replace(tzinfo=None)
    live = [i for (i,) in StatusModel.query.with_entities(StatusModel.id).filter(StatusModel.status.in_((g.CONFIRMED_STATUS, g.PENDING_STATUS))).all()]
    out: List[BookingModel] = []
    for chunk in _chunks(subject.booking_ids):
        out += BookingModel.query.filter(BookingModel.id.in_(chunk), BookingModel.status_id.in_(live), BookingModel.datetime_end > now).all()
    return out


def _blocked_rows(subject: Subject):
    """Bajas de recordatorios de esta persona que aún están en claro: su correo (canal correo) y los teléfonos que eran solo suyos."""
    emails = BlockedEmailModel.query.filter(BlockedEmailModel.id.in_(subject.blocked_email_ids or [0])).all()
    phones = BlockedPhoneModel.query.filter(BlockedPhoneModel.local_id == subject.local_id, BlockedPhoneModel.phone_norm.in_(subject.phones or {''})).all()
    return emails, phones


def _booking_emails(subject: Subject) -> Set[str]:
    out: Set[str] = set()
    for chunk in _chunks(subject.booking_ids):
        out |= {fold_email(e) for (e,) in BookingModel.query.with_entities(BookingModel.client_email).filter(BookingModel.id.in_(chunk)).all() if e}
    return out


def _orphan_blocked_emails(subject: Subject) -> List[BlockedEmailModel]:
    """Por teléfono, los correos de las reservas que se borran dejarían su baja de recordatorios en claro: se seudonimiza la de los que no conservan ninguna otra reserva."""
    if subject.channel != CHANNEL_PHONE:
        return []
    ids = set(subject.booking_ids)
    rows = []
    for email in _booking_emails(subject):
        remaining = [i for i, stored in BookingModel.query.with_entities(BookingModel.id, BookingModel.client_email)
                     .filter(func.lower(func.trim(BookingModel.client_email)) == email, _belongs_to_local(subject.local_id)).all() if i not in ids and fold_email(stored) == email]
        if remaining:
            continue
        rows += [r for r in BlockedEmailModel.query.filter_by(local_id=subject.local_id, email_norm=email).all()]
    return rows


def _sync_warehouse(booking_ids: List[int], result: ErasureResult, uuid):
    """Copia al almacén lo que falte (incluidos los estados recién cancelados) antes de borrar el origen. No impide la supresión si no se puede."""
    engine = WarehouseEtl.warehouse_engine()
    if engine is None:
        result.warehouse = 'no_warehouse'
        return
    try:
        WarehouseEtl.run_etl(engine, uuid=uuid, max_batches=1)  # una sola pasada: esto corre dentro de una petición; lo que falte lo copia el ETL del beat
        result.warehouse = 'ok'
    except Exception as e:
        result.warehouse = 'failed'
        result.notes.append('No se pudo copiar al almacén antes de borrar: las estadísticas de estas reservas pueden quedar incompletas.')
        log('The warehouse copy before an erasure failed; erasing anyway.', uuid=uuid, level='ERROR', event='privacy.erasure_warehouse_failed', error=e)


def _protect_facts(engine, booking_ids: Set[int]):
    """Los hechos se quedan; se marcan como borrados en origen a propósito para que `reconcile_deleted` no los convierta en cancelados."""
    from helpers.WarehouseSchema import fact_booking
    with engine.begin() as conn:
        for chunk in _chunks(booking_ids):
            conn.execute(update(fact_booking).where(fact_booking.c.booking_id.in_(chunk)).values(source_deleted=True))


def _pseudonymize(model, row, column: str, local_id: str, channel: str):
    """Sustituye el valor en claro por su seudónimo. Si el seudónimo ya existe (unicidad por local), la fila en claro sobra y se borra."""
    pseudo = pseudonym(local_id, channel, getattr(row, column))
    if model.query.filter(model.local_id == local_id, getattr(model, column) == pseudo, model.id != row.id).first() is not None:
        model.query.filter(model.id == row.id).delete(synchronize_session=False)
    else:
        setattr(row, column, pseudo)


def erase(subject: Subject, local: LocalModel, dry_run: bool = False, uuid=None) -> ErasureResult:
    """Suprime los datos de `subject`. Con `dry_run` calcula lo que haría y no escribe nada (ni correos). Idempotente."""
    if not dry_run and not g.PRIVACY_HMAC_KEY:
        raise PrivacyConfigError('PRIVACY_HMAC_KEY no está configurada: sin ella no se pueden seudonimizar las bajas y la supresión quedaría a medias.')  # antes de tocar nada
    result = ErasureResult()
    future = _future_bookings(subject, local)
    emails, phones = _blocked_rows(subject)
    emails = emails + [r for r in _orphan_blocked_emails(subject) if r not in emails]
    exclusive = sorted(subject.exclusive_client_ids)
    # Los teléfonos excluidos son un ajuste del salón (números de prueba o de relleno): solo se quitan cuando quien pide es el titular del número (canal teléfono).
    excluded = (ExcludedPhoneModel.query.filter(ExcludedPhoneModel.local_id == subject.local_id, ExcludedPhoneModel.phone_norm.in_(subject.phones or {''})).all()
                if subject.channel == CHANNEL_PHONE else [])
    result.bookings, result.cancelled_future, result.clients = len(subject.booking_ids), len(future), len(exclusive)
    result.distinct_emails = len(_booking_emails(subject))
    result.blocklist_pseudonymized = sum(1 for r in emails if not r.email_norm.startswith(PSEUDONYM_PREFIX)) + sum(1 for r in phones if not r.phone_norm.startswith(PSEUDONYM_PREFIX))
    result.excluded_phones = len(excluded)
    if dry_run:
        return result

    # 1. cancelar las futuras y avisar
    for booking in future:
        cancelBooking(booking)
        if booking.client_email:
            try:
                if not send_cancelled_booking_mail(local, booking, '', _uuid=uuid):
                    result.notices_failed += 1
            except Exception as e:
                result.notices_failed += 1
                log('The cancellation notice of an erased booking failed.', uuid=uuid, level='WARNING', event='privacy.erasure_notice_failed', booking_id=booking.id, error=e)
    # 2. copiar al almacén
    _sync_warehouse(subject.booking_ids, result, uuid)
    # 3. marcar los hechos (antes de borrar: así la reconciliación del ETL no puede convertirlos en cancelados entre medias) y borrar
    engine = WarehouseEtl.warehouse_engine()
    if engine is not None and subject.booking_ids:
        try:
            _protect_facts(engine, set(subject.booking_ids))
        except Exception as e:
            result.notes.append('No se pudieron marcar los hechos del almacén; la reconciliación podría contarlos como cancelados.')
            log('Marking the warehouse facts before an erasure failed.', uuid=uuid, level='ERROR', event='privacy.erasure_warehouse_failed', error=e)
    try:
        for chunk in _chunks(subject.booking_ids):
            for model in (ServiceBookingModel, ReminderModel, ReminderConsentModel, BookingStaffCreationModel):
                model.query.filter(model.booking_id.in_(chunk)).delete(synchronize_session=False)
            BookingModel.query.filter(BookingModel.id.in_(chunk)).delete(synchronize_session=False)
        for chunk in _chunks(exclusive):
            ReminderEnrollmentModel.query.filter(ReminderEnrollmentModel.client_id.in_(chunk)).delete(synchronize_session=False)
            ClientModel.query.filter(ClientModel.id.in_(chunk)).delete(synchronize_session=False)
        for row in excluded:
            ExcludedPhoneModel.query.filter(ExcludedPhoneModel.id == row.id).delete(synchronize_session=False)
        for row in emails:
            if not row.email_norm.startswith(PSEUDONYM_PREFIX):
                _pseudonymize(BlockedEmailModel, row, 'email_norm', subject.local_id, CHANNEL_EMAIL)
        for row in phones:
            if not row.phone_norm.startswith(PSEUDONYM_PREFIX):
                _pseudonymize(BlockedPhoneModel, row, 'phone_norm', subject.local_id, 'phone')
        commit()
    except Exception:
        rollback()
        raise
    log('Erasure done.', uuid=uuid, event='privacy.erasure_done', local_id=subject.local_id, **result.as_dict(), notices_failed=result.notices_failed, warehouse=result.warehouse)
    return result
