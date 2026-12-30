from db import db
from sqlalchemy import UniqueConstraint

class WorkGroupModel(db.Model):
    __tablename__ = 'work_group'
    
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(45), nullable=False)
    description = db.Column(db.Text, nullable=True)
    local_id = db.Column(db.String(32), db.ForeignKey('local.id'))
    active = db.Column(db.Boolean, nullable=False, default=True, server_default='1')
    datetime_created = db.Column(db.DateTime, nullable=True)
    datetime_updated = db.Column(db.DateTime, nullable=True)

    workers = db.relationship(
        'WorkerModel', 
        secondary='work_group_worker', 
        back_populates='work_groups',
        lazy='dynamic'
    )

    services = db.relationship('ServiceModel', back_populates='work_group', lazy='dynamic')
    local = db.relationship('LocalModel', back_populates='work_groups')

    __table_args__ = (UniqueConstraint('name', 'local_id', name='name'),)

    include_inactive_services = False  # no es una columna: lo activa un listado con `include_inactive=true`

    @property
    def listed_services(self):
        """Servicios que se muestran en los listados: solo los activos, salvo que se pidan también los inactivos."""
        query = self.services if self.include_inactive_services else self.services.filter_by(active=True)
        return query.all()
