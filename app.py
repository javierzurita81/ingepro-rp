from pathlib import Path
import os, json, subprocess, tempfile, secrets, shutil, sqlite3, re, unicodedata, hashlib, math
from datetime import datetime, date, timedelta, timezone
from zoneinfo import ZoneInfo
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session, abort, send_file
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from io import BytesIO
from xml.sax.saxutils import escape as xml_escape
from PIL import Image as PILImage, ImageOps, ImageDraw
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.enums import TA_RIGHT
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image, PageBreak

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY','cambiar-esta-clave-en-produccion')
# Color estable por trabajador: respeta el color configurado y evita gris uniforme
# en usuarios históricos que todavía no tienen color guardado.
COLORES_PLANIFICACION = ('#2563eb', '#16a34a', '#d97706', '#9333ea', '#dc2626', '#0891b2', '#be185d', '#4d7c0f', '#b45309', '#0f766e', '#7c3aed', '#1d4ed8', '#c2410c', '#047857', '#a21caf')

@app.template_filter('color_trabajador')
def color_trabajador(usuario):
    if usuario is None:
        return '#64748b'
    valor = (getattr(usuario, 'color', None) or '').strip()
    if len(valor) == 7 and valor.startswith('#') and all(c in '0123456789abcdefABCDEF' for c in valor[1:]):
        return valor
    identificador = getattr(usuario, 'id', None)
    if isinstance(identificador, int) and identificador > 0:
        return COLORES_PLANIFICACION[(identificador - 1) % len(COLORES_PLANIFICACION)]
    return '#64748b'

db_url = os.environ.get('DATABASE_URL', 'sqlite:///ingepro.db')
if db_url.startswith('postgres://'): db_url = db_url.replace('postgres://','postgresql://',1)
app.config['SQLALCHEMY_DATABASE_URI'] = db_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
db = SQLAlchemy(app)

PERMISOS = {
 'ingreso':'Ingreso de equipos', 'diagnostico':'Diagnóstico', 'cotizaciones':'Cotizaciones',
 'reparacion':'Reparación', 'calidad':'Control de calidad', 'despacho':'Embalaje y despacho',
 'informes':'Informes', 'ingenieria':'Ingeniería', 'maestros':'Maestros', 'clientes':'Clientes y contactos', 'planificacion':'Planificación', 'produccion':'Control de producción (jefaturas)', 'usuarios':'Administración de usuarios', 'entregas':'Control de entregas'
}

SUPERVISOR_PERMISOS = ('ingreso','diagnostico','planificacion','produccion')

def permisos_formulario(form):
    permitidos = SUPERVISOR_PERMISOS if form.get('rol') == 'Supervisor de Producción' else PERMISOS
    return [p for p in permitidos if p in form.getlist('permisos')]

class Usuario(db.Model):
    id=db.Column(db.Integer, primary_key=True); username=db.Column(db.String(60), unique=True, nullable=False)
    nombre=db.Column(db.String(120), nullable=False); cargo=db.Column(db.String(100)); rut=db.Column(db.String(20)); email=db.Column(db.String(140)); sigla=db.Column(db.String(10), unique=True); color=db.Column(db.String(20), unique=True); password_hash=db.Column(db.String(255), nullable=False)
    ing_profesion=db.Column(db.String(100)); ing_categoria=db.Column(db.String(80)); ing_certificacion=db.Column(db.String(100)); ing_firma_autorizada=db.Column(db.Boolean,default=False); disponible_planificacion=db.Column(db.Boolean, default=False); rol=db.Column(db.String(30), default='Usuario'); permisos_json=db.Column(db.Text, default='[]'); activo=db.Column(db.Boolean, default=True)
    creado=db.Column(db.DateTime, default=datetime.utcnow); ultimo_acceso=db.Column(db.DateTime)
    def set_password(self,p): self.password_hash=generate_password_hash(p)
    def check_password(self,p): return check_password_hash(self.password_hash,p)
    @property
    def es_admin(self):
        return (self.rol or '').strip().lower() in ('administrador','admin','administrator')
    @property
    def permisos(self):
        if self.es_admin: return list(PERMISOS.keys())
        try:
            valores = json.loads(self.permisos_json or '[]')
            if not isinstance(valores, list): return []
            permitidos = SUPERVISOR_PERMISOS if (self.rol or '').strip().casefold()=='supervisor de producción' else PERMISOS
            return [p for p in valores if isinstance(p, str) and (p in permitidos or (permitidos is PERMISOS and p=='administracion'))]
        except (ValueError, TypeError): return []
    def puede(self,p):
        # Compatibilidad con permisos de versiones anteriores.
        if self.es_admin: return True
        if (self.rol or '').strip().casefold()=='supervisor de producción': return p in self.permisos
        permisos=set(self.permisos)
        aliases={'usuarios':{'administracion'}, 'clientes':{'maestros'}, 'entregas':{'despacho','administracion'}}
        return p in permisos or bool(aliases.get(p,set()) & permisos)

class ReparacionMaestra(db.Model):
    id=db.Column(db.Integer, primary_key=True)
    componente_modelo_id=db.Column(db.Integer, db.ForeignKey('componente_modelo.id'), nullable=False, index=True)
    nombre=db.Column(db.String(180), nullable=False)
    descripcion=db.Column(db.Text)
    proceso=db.Column(db.String(100))
    hh_estimadas=db.Column(db.Float, default=0)
    recurso=db.Column(db.String(100))
    maquina=db.Column(db.String(120))
    secuencia=db.Column(db.Integer, default=0)
    activo=db.Column(db.Boolean, default=True)
    componente_modelo=db.relationship('ComponenteModelo', backref=db.backref('reparaciones', cascade='all, delete-orphan', lazy=True))

class BosquejoComponente(db.Model):
    id=db.Column(db.Integer,primary_key=True)
    componente_modelo_id=db.Column(db.Integer,db.ForeignKey('componente_modelo.id'),nullable=False,index=True)
    nombre=db.Column(db.String(120),nullable=False)
    imagen=db.Column(db.LargeBinary,nullable=False)
    mime=db.Column(db.String(40),default='image/png')
    creado=db.Column(db.DateTime,default=datetime.utcnow)
    componente=db.relationship('ComponenteModelo',backref=db.backref('bosquejos',cascade='all, delete-orphan',lazy=True))

class ChecklistEjecucion(db.Model):
    id=db.Column(db.Integer,primary_key=True)
    ot_id=db.Column(db.Integer,db.ForeignKey('ot.id'),nullable=False,index=True)
    ot_componente_id=db.Column(db.Integer,db.ForeignKey('ot_componente.id'),nullable=False,index=True)
    reparacion_maestra_id=db.Column(db.Integer,db.ForeignKey('reparacion_maestra.id'),nullable=False)
    estado=db.Column(db.String(15),nullable=False,default='pendiente')
    usuario_id=db.Column(db.Integer,db.ForeignKey('usuario.id'))
    fecha=db.Column(db.DateTime)
    __table_args__=(db.UniqueConstraint('ot_componente_id','reparacion_maestra_id',name='uq_check_ejecucion'),)

class OTReparacionSeleccionada(db.Model):
    id=db.Column(db.Integer,primary_key=True)
    ot_id=db.Column(db.Integer,db.ForeignKey('ot.id'),nullable=False,index=True)
    ot_componente_id=db.Column(db.Integer,db.ForeignKey('ot_componente.id'),nullable=False,index=True)
    reparacion_maestra_id=db.Column(db.Integer,db.ForeignKey('reparacion_maestra.id'),nullable=False)
    __table_args__=(db.UniqueConstraint('ot_componente_id','reparacion_maestra_id',name='uq_ot_reparacion'),)

class PlanNoAplica(db.Model):
    id=db.Column(db.Integer, primary_key=True)
    ot_id=db.Column(db.Integer, db.ForeignKey('ot.id'), nullable=False, index=True)
    ot_componente_id=db.Column(db.Integer, db.ForeignKey('ot_componente.id'), nullable=False, index=True)
    reparacion_maestra_id=db.Column(db.Integer, db.ForeignKey('reparacion_maestra.id'), nullable=False)
    fecha=db.Column(db.DateTime, default=datetime.utcnow)
    usuario=db.Column(db.String(120))
    __table_args__=(db.UniqueConstraint('ot_componente_id','reparacion_maestra_id',name='uq_plan_no_aplica'),)

class PlanActividad(db.Model):
    id=db.Column(db.Integer, primary_key=True)
    ot_id=db.Column(db.Integer, db.ForeignKey('ot.id'), nullable=False, index=True)
    ot_componente_id=db.Column(db.Integer, db.ForeignKey('ot_componente.id'))
    reparacion_maestra_id=db.Column(db.Integer, db.ForeignKey('reparacion_maestra.id'))
    usuario_id=db.Column(db.Integer, db.ForeignKey('usuario.id'), nullable=False)
    tarea=db.Column(db.String(200), nullable=False)
    fecha_inicio=db.Column(db.Date, nullable=False)
    fecha_fin=db.Column(db.Date, nullable=False)
    horas_dia=db.Column(db.Float, default=8)
    estado=db.Column(db.String(30), default='Planificada')
    observacion=db.Column(db.Text)
    ot=db.relationship('OT')
    componente=db.relationship('OTComponente')
    reparacion=db.relationship('ReparacionMaestra')
    responsable=db.relationship('Usuario')


class PlanLiberacion(db.Model):
    """Autorización individual, de un solo uso, para editar una asignación."""
    id=db.Column(db.Integer,primary_key=True)
    asignacion_id=db.Column(db.Integer,db.ForeignKey('plan_actividad.id'),nullable=False,unique=True,index=True)
    liberado_por_id=db.Column(db.Integer,db.ForeignKey('usuario.id'),nullable=False)
    liberado_fecha=db.Column(db.DateTime,nullable=False,default=datetime.utcnow)
    consumido_por_id=db.Column(db.Integer,db.ForeignKey('usuario.id'))
    consumido_fecha=db.Column(db.DateTime)


class ProduccionEtapa(db.Model):
    id=db.Column(db.Integer,primary_key=True)
    ot_id=db.Column(db.Integer,db.ForeignKey('ot.id'),nullable=False,index=True)
    ot_componente_id=db.Column(db.Integer,db.ForeignKey('ot_componente.id'),nullable=False,index=True)
    reparacion_maestra_id=db.Column(db.Integer,db.ForeignKey('reparacion_maestra.id'),nullable=False,index=True)
    estado=db.Column(db.String(25),nullable=False,default='Pendiente')
    observacion=db.Column(db.Text)
    terminado_por_id=db.Column(db.Integer,db.ForeignKey('usuario.id'))
    terminado_fecha=db.Column(db.DateTime)
    __table_args__=(db.UniqueConstraint('ot_componente_id','reparacion_maestra_id',name='uq_produccion_etapa'),)

class Auditoria(db.Model):
    id=db.Column(db.Integer, primary_key=True); fecha=db.Column(db.DateTime, default=datetime.utcnow)
    usuario=db.Column(db.String(120)); accion=db.Column(db.String(200)); detalle=db.Column(db.Text)

class Cliente(db.Model):
    id=db.Column(db.Integer, primary_key=True)
    nombre=db.Column(db.String(120), unique=True, nullable=False) # razón social / nombre histórico
    nombre_comercial=db.Column(db.String(120))
    rut=db.Column(db.String(20), unique=True)
    direccion=db.Column(db.String(200)); comuna=db.Column(db.String(100)); ciudad=db.Column(db.String(100)); giro=db.Column(db.String(180))
    telefono=db.Column(db.String(60)); email=db.Column(db.String(140)); activo=db.Column(db.Boolean, default=True)
    contactos=db.relationship('ContactoCliente', backref='empresa', cascade='all, delete-orphan', lazy=True)

class ContactoCliente(db.Model):
    id=db.Column(db.Integer, primary_key=True); cliente_id=db.Column(db.Integer, db.ForeignKey('cliente.id'), nullable=False)
    nombre=db.Column(db.String(140), nullable=False); cargo=db.Column(db.String(120)); email=db.Column(db.String(140)); telefono=db.Column(db.String(60))
    recibe_cotizacion=db.Column(db.Boolean, default=True); puede_aprobar=db.Column(db.Boolean, default=False)
    recibe_diagnostico=db.Column(db.Boolean, default=True); recibe_informe_final=db.Column(db.Boolean, default=True); activo=db.Column(db.Boolean, default=True)
class ModeloEquipo(db.Model):
    id=db.Column(db.Integer, primary_key=True); tipo=db.Column(db.String(80), nullable=False); marca=db.Column(db.String(80), nullable=False); modelo=db.Column(db.String(80), nullable=False); activo=db.Column(db.Boolean, default=True)
    componentes=db.relationship('ComponenteModelo', backref='modelo_equipo', cascade='all, delete-orphan', lazy=True)
    __table_args__=(db.UniqueConstraint('tipo','marca','modelo',name='uq_equipo_modelo'),)
class ComponenteModelo(db.Model):
    id=db.Column(db.Integer, primary_key=True); modelo_id=db.Column(db.Integer, db.ForeignKey('modelo_equipo.id'), nullable=False); nombre=db.Column(db.String(100), nullable=False)
    codigo=db.Column(db.String(80)); categoria=db.Column(db.String(40), default='Componente reparable'); material_default=db.Column(db.String(80)); activo=db.Column(db.Boolean, default=True)

class TarifarioReparacion(db.Model):
    id=db.Column(db.Integer, primary_key=True)
    modelo_id=db.Column(db.Integer, nullable=False, index=True)
    componente_id=db.Column(db.Integer, nullable=True)
    nombre=db.Column(db.String(150), nullable=False, default='')
    referencia=db.Column(db.String(100), default='')
    tipo=db.Column(db.String(20), nullable=False, default='Pendiente')
    precio=db.Column(db.BigInteger, nullable=True)
    anterior=db.Column(db.BigInteger, nullable=True)
    cantidad=db.Column(db.Integer, nullable=False, default=1)
    actualizado=db.Column(db.DateTime, default=datetime.utcnow)
    __table_args__=(db.UniqueConstraint('modelo_id','componente_id',name='uq_tarifa_reparacion_componente'),)

class RepuestoComercial(db.Model):
    id=db.Column(db.Integer,primary_key=True)
    tipo=db.Column(db.String(80),nullable=False)
    marca=db.Column(db.String(80),nullable=False,default='')
    referencia=db.Column(db.String(100),nullable=False)
    material=db.Column(db.String(80),default='')
    dimensiones=db.Column(db.String(100),default='')
    activo=db.Column(db.Boolean,default=True,nullable=False)
    precio=db.Column(db.BigInteger)
    anterior=db.Column(db.BigInteger)
    __table_args__=(db.UniqueConstraint('tipo','marca','referencia'),)

class HistorialComercial(db.Model):
    id=db.Column(db.Integer,primary_key=True)
    repuesto_id=db.Column(db.Integer,db.ForeignKey('repuesto_comercial.id'),nullable=False)
    anterior=db.Column(db.BigInteger)
    precio=db.Column(db.BigInteger,nullable=False)
    fecha=db.Column(db.DateTime,default=datetime.utcnow)
    usuario_id=db.Column(db.Integer,nullable=False)

class VinculoTarifa(db.Model):
    tarifa_id=db.Column(db.Integer,db.ForeignKey('tarifario_reparacion.id',ondelete='CASCADE'),primary_key=True)
    origen=db.Column(db.String(20),nullable=False)
    origen_id=db.Column(db.Integer,nullable=False)


class OTComponente(db.Model):
    id=db.Column(db.Integer, primary_key=True); ot_id=db.Column(db.Integer, db.ForeignKey('ot.id'), nullable=False); componente_modelo_id=db.Column(db.Integer, db.ForeignKey('componente_modelo.id'))
    nombre=db.Column(db.String(120), nullable=False); codigo=db.Column(db.String(80)); categoria=db.Column(db.String(40), default='Componente reparable')
    condicion_ingreso=db.Column(db.String(30), default='No recibido'); resolucion=db.Column(db.String(40), default='Sin intervención')
    material=db.Column(db.String(80)); ubicacion=db.Column(db.String(120)); observacion=db.Column(db.Text)
    componente_modelo=db.relationship('ComponenteModelo')

class GuiaDespacho(db.Model):
    __tablename__='guia_despacho_interna'
    id=db.Column(db.Integer,primary_key=True)
    numero=db.Column(db.String(30),unique=True,index=True)
    cliente=db.Column(db.String(120),nullable=False)
    fecha=db.Column(db.Date,default=date.today,nullable=False)
    transporte=db.Column(db.String(160))
    estado=db.Column(db.String(20),default='Borrador',nullable=False)
    creado_por=db.Column(db.Integer,db.ForeignKey('usuario.id'))
    creado=db.Column(db.DateTime,default=datetime.utcnow)
    actualizado=db.Column(db.DateTime,default=datetime.utcnow,onupdate=datetime.utcnow)
    items=db.relationship('GuiaDespachoItem',backref='guia',cascade='all, delete-orphan',lazy=True)

class GuiaDespachoItem(db.Model):
    __tablename__='guia_despacho_item'
    id=db.Column(db.Integer,primary_key=True)
    guia_id=db.Column(db.Integer,db.ForeignKey('guia_despacho_interna.id'),nullable=False,index=True)
    ot_id=db.Column(db.Integer,db.ForeignKey('ot.id'),nullable=False,index=True)
    componente_id=db.Column(db.Integer,db.ForeignKey('ot_componente.id'),nullable=False,index=True)
    cantidad=db.Column(db.Integer,default=1,nullable=False)
    __table_args__=(db.UniqueConstraint('guia_id','componente_id',name='uq_guia_componente'),)

class EntregaComponente(db.Model):
    """Confirmación manual de recepción por componente, independiente del despacho."""
    __tablename__='entrega_componente'
    id=db.Column(db.Integer,primary_key=True)
    componente_id=db.Column(db.Integer,db.ForeignKey('ot_componente.id'),nullable=False,unique=True,index=True)
    guia_item_id=db.Column(db.Integer,db.ForeignKey('guia_despacho_item.id'),nullable=False)
    confirmado_por=db.Column(db.Integer,db.ForeignKey('usuario.id'),nullable=False)
    fecha_entrega=db.Column(db.Date,nullable=False)
    fecha_registro=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)
    recibido_por=db.Column(db.String(160),nullable=False)
    observacion=db.Column(db.Text)
    guia_sii=db.Column(db.String(40))

# INGEPRO RP V8.0: rechazo de recepción del cliente, independiente de la entrega conforme.
class RechazoEntrega(db.Model):
    __tablename__='rechazo_entrega'
    id=db.Column(db.Integer,primary_key=True)
    componente_id=db.Column(db.Integer,db.ForeignKey('ot_componente.id'),nullable=False,unique=True,index=True)
    guia_item_id=db.Column(db.Integer,db.ForeignKey('guia_despacho_item.id'),nullable=False)
    fecha=db.Column(db.Date,nullable=False)
    cliente_representante=db.Column(db.String(160),nullable=False)
    motivo=db.Column(db.Text,nullable=False)
    registrado_por=db.Column(db.Integer,db.ForeignKey('usuario.id'),nullable=False)
    creado=db.Column(db.DateTime,default=datetime.utcnow,nullable=False)

class DiagnosticoHallazgo(db.Model):
    id=db.Column(db.Integer, primary_key=True)
    ot_id=db.Column(db.Integer, db.ForeignKey('ot.id'), nullable=False, index=True)
    ot_componente_id=db.Column(db.Integer, db.ForeignKey('ot_componente.id'))
    zona=db.Column(db.String(160))
    condicion=db.Column(db.Text, nullable=False)
    trabajo_recomendado=db.Column(db.Text)
    observacion=db.Column(db.Text)
    estado=db.Column(db.String(40), default='Pendiente')
    foto_nombre=db.Column(db.String(180))
    foto_mime=db.Column(db.String(60))
    foto_datos=db.Column(db.LargeBinary)
    creado=db.Column(db.DateTime, default=datetime.utcnow)
    creado_por=db.Column(db.String(120))
    componente=db.relationship('OTComponente')

class DiagnosticoMarca(db.Model):
    __tablename__='diagnostico_marca'
    id=db.Column(db.Integer,primary_key=True)
    hallazgo_id=db.Column(db.Integer,db.ForeignKey('diagnostico_hallazgo.id'),unique=True,nullable=False)
    marcas_json=db.Column(db.Text,default='[]')

class DiagnosticoFoto(db.Model):
    __tablename__='diagnostico_foto'
    id=db.Column(db.Integer,primary_key=True)
    hallazgo_id=db.Column(db.Integer,db.ForeignKey('diagnostico_hallazgo.id'),nullable=False,index=True)
    nombre=db.Column(db.String(180)); mime=db.Column(db.String(60)); datos=db.Column(db.LargeBinary,nullable=False)
    marcas_json=db.Column(db.Text,default='[]')
    creado=db.Column(db.DateTime,default=datetime.utcnow)
    hallazgo=db.relationship('DiagnosticoHallazgo',backref=db.backref('fotos_adicionales',cascade='all, delete-orphan',lazy=True,order_by='DiagnosticoFoto.id'))

class SalidaHallazgo(db.Model):
    id=db.Column(db.Integer, primary_key=True)
    ot_id=db.Column(db.Integer, db.ForeignKey('ot.id'), nullable=False, index=True)
    ot_componente_id=db.Column(db.Integer, db.ForeignKey('ot_componente.id'))
    zona=db.Column(db.String(160))
    condicion=db.Column(db.Text, nullable=False)
    trabajo_recomendado=db.Column(db.Text)
    observacion=db.Column(db.Text)
    estado=db.Column(db.String(40), default='Pendiente')
    foto_nombre=db.Column(db.String(180))
    foto_mime=db.Column(db.String(60))
    foto_datos=db.Column(db.LargeBinary)
    creado=db.Column(db.DateTime, default=datetime.utcnow)
    creado_por=db.Column(db.String(120))
    componente=db.relationship('OTComponente')

class InformeSalidaEstado(db.Model):
    """Estado editorial independiente de la liberación de calidad/despacho."""
    __tablename__ = 'informe_salida_estado'
    id = db.Column(db.Integer, primary_key=True)
    ot_id = db.Column(db.Integer, db.ForeignKey('ot.id'), nullable=False, unique=True, index=True)
    estado = db.Column(db.String(30), nullable=False, default='En preparación')
    actualizado = db.Column(db.DateTime, default=datetime.utcnow)
    actualizado_por = db.Column(db.String(120))

class SalidaMarca(db.Model):
    __tablename__='salida_marca'
    id=db.Column(db.Integer,primary_key=True)
    hallazgo_id=db.Column(db.Integer,db.ForeignKey('salida_hallazgo.id'),unique=True,nullable=False)
    marcas_json=db.Column(db.Text,default='[]')

class SalidaFoto(db.Model):
    __tablename__='salida_foto'
    id=db.Column(db.Integer,primary_key=True)
    hallazgo_id=db.Column(db.Integer,db.ForeignKey('salida_hallazgo.id'),nullable=False,index=True)
    nombre=db.Column(db.String(180)); mime=db.Column(db.String(60)); datos=db.Column(db.LargeBinary,nullable=False)
    marcas_json=db.Column(db.Text,default='[]')
    creado=db.Column(db.DateTime,default=datetime.utcnow)
    hallazgo=db.relationship('SalidaHallazgo',backref=db.backref('fotos_adicionales',cascade='all, delete-orphan',lazy=True,order_by='SalidaFoto.id'))


class Cotizacion(db.Model):
    id=db.Column(db.Integer, primary_key=True)
    numero=db.Column(db.String(30), unique=True, nullable=False)
    fecha=db.Column(db.DateTime, default=datetime.utcnow)
    validez_hasta=db.Column(db.Date)
    ot_id=db.Column(db.Integer, db.ForeignKey('ot.id'), nullable=False)
    cliente=db.Column(db.String(120), nullable=False)
    contacto=db.Column(db.String(120))
    moneda=db.Column(db.String(10), default='CLP')
    plazo_pago=db.Column(db.String(80), default='30 días')
    tiempo_entrega=db.Column(db.String(120))
    plazo_ejecucion_cantidad=db.Column(db.Integer)
    plazo_ejecucion_unidad=db.Column(db.String(30), default='Días hábiles')
    inicio_plazo=db.Column(db.String(120), default='Recepción de OC / aprobación')
    fecha_aprobacion=db.Column(db.DateTime)
    fecha_comprometida=db.Column(db.Date)
    referencia=db.Column(db.String(120))
    notas=db.Column(db.Text)
    estado=db.Column(db.String(30), default='Presupuesto')
    descuento_pct=db.Column(db.Float, default=0)
    anulada_motivo=db.Column(db.Text)
    anulada_fecha=db.Column(db.DateTime)
    anulada_por=db.Column(db.String(120))
    creada_por=db.Column(db.String(120))
    lineas=db.relationship('LineaCotizacion', backref='cotizacion', cascade='all, delete-orphan', lazy=True)
    @property
    def subtotal(self): return sum((l.cantidad or 0)*(l.precio_unitario or 0) for l in self.lineas)
    @property
    def descuento(self): return round(self.subtotal * max(0, min(self.descuento_pct or 0, 100)) / 100)
    @property
    def neto(self): return self.subtotal-self.descuento
    @property
    def iva(self): return round(self.neto*0.19)
    @property
    def total(self): return self.neto+self.iva

class LineaCotizacion(db.Model):
    id=db.Column(db.Integer, primary_key=True)
    cotizacion_id=db.Column(db.Integer, db.ForeignKey('cotizacion.id'), nullable=False)
    descripcion=db.Column(db.String(250), nullable=False)
    cantidad=db.Column(db.Float, default=1)
    precio_unitario=db.Column(db.Integer, default=0)
    orden=db.Column(db.Integer, default=0)

class OT(db.Model):
    id=db.Column(db.Integer, primary_key=True); modelo_id=db.Column(db.Integer, db.ForeignKey('modelo_equipo.id')); numero=db.Column(db.String(30), unique=True, nullable=False); fecha=db.Column(db.DateTime, default=datetime.utcnow)
    cliente=db.Column(db.String(120), nullable=False); equipo=db.Column(db.String(120), nullable=False); componente=db.Column(db.String(500), nullable=False)
    serie=db.Column(db.String(80)); guia=db.Column(db.String(80)); estado=db.Column(db.String(40), default='Diagnóstico'); diagnostico=db.Column(db.Text)
    cotizacion=db.Column(db.String(80)); aprobacion=db.Column(db.String(30), default='Pendiente'); reparacion=db.Column(db.Text); control_calidad=db.Column(db.Text)
    checklist=db.Column(db.String(120)); embalaje=db.Column(db.Text); despacho=db.Column(db.Text)
    fecha_comprometida=db.Column(db.Date)
    fecha_envio_cliente=db.Column(db.Date)
    ot_cliente=db.Column(db.String(120))
    numero_parte=db.Column(db.String(120))
    numero_identificacion=db.Column(db.String(120))
    materialidad=db.Column(db.String(160))
    fecha_entrega_faena=db.Column(db.Date)
    recibido_por=db.Column(db.String(160))
    revisado_faena_por=db.Column(db.String(160))
    fecha_envio_cotizacion=db.Column(db.Date)
    enviado_por=db.Column(db.String(160))
    enviado_a=db.Column(db.String(160))
    recibido_bodega_por=db.Column(db.String(160))
    observaciones_admin=db.Column(db.Text)
    comentario_ingreso=db.Column(db.Text)
    modelo_equipo=db.relationship('ModeloEquipo')
    componentes_detalle=db.relationship('OTComponente', backref='ot', cascade='all, delete-orphan', lazy=True)
    salidas=db.relationship('SalidaHallazgo', backref='ot', cascade='all, delete-orphan', lazy=True, order_by='SalidaHallazgo.id')
    hallazgos=db.relationship('DiagnosticoHallazgo', backref='ot', cascade='all, delete-orphan', lazy=True, order_by='DiagnosticoHallazgo.id')
    @property
    def avance(self):
        estados=['Diagnóstico','Cotización enviada','Aprobada / Reparación','Control de calidad','Checklist / Embalaje','Despachada','Cerrada']
        try:return int((estados.index(self.estado)+1)/len(estados)*100)
        except:return 10


# V7.80: informes de ingeniería independientes de la OT, sin modificar OT existentes.
class InformeIngenieria(db.Model):
    id=db.Column(db.Integer, primary_key=True)
    ot_id=db.Column(db.Integer, db.ForeignKey('ot.id'), nullable=False, index=True)
    fecha=db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    tipo=db.Column(db.String(30), nullable=False)
    datos_json=db.Column(db.Text, nullable=False, default='{}')
    foto1=db.Column(db.LargeBinary)
    foto2=db.Column(db.LargeBinary)
    estado=db.Column(db.String(20), nullable=False, default='BORRADOR')
    firmado_por_id=db.Column(db.Integer,db.ForeignKey('usuario.id'))
    firmado_fecha=db.Column(db.DateTime)
    firma_datos_json=db.Column(db.Text)
    creado_por_id=db.Column(db.Integer, db.ForeignKey('usuario.id'))
    ot=db.relationship('OT')
    @property
    def numero(self): return f'ING-{self.id:06d}'
    @property
    def datos(self):
        try: return json.loads(self.datos_json or '{}')
        except (ValueError,TypeError): return {}

def usuario_actual(): return db.session.get(Usuario, session.get('user_id')) if session.get('user_id') else None

def es_supervisor():
    u=usuario_actual()
    return bool(u and not u.es_admin and (u.rol or '').strip().casefold()=='supervisor de producción')

# Seguridad del servidor: listado explícito de rutas permitidas para supervisión.
# Todo endpoint nuevo queda BLOQUEADO por defecto hasta revisión.
SUPERVISOR_GET={'diagnosticos_lista','informes_salida_lista','index','control_general_ot','nueva_ot','ver_ot','diagnostico_ot',
    'diagnostico_foto','diagnostico_foto_adicional','diagnostico_pdf',
    'diagnostico_editar','salida_ot','salida_foto','salida_foto_adicional','salida_pdf','salida_editar','produccion','planificacion_gantt','planificacion_gantt_pdf',
    'componentes_modelo','oti_lista','oti_seleccionar','oti_editar','oti_pdf','checklist_lista','checklist_componente','checklist_pdf','bosquejo_ver','logout','login','static'}
SUPERVISOR_POST={'nueva_ot','diagnostico_ot','diagnostico_editar','salida_ot','salida_estado_guardar','salida_editar','salida_marcas','salida_foto_marcas','salida_foto_eliminar',
    'diagnostico_marcas','diagnostico_foto_marcas','diagnostico_foto_eliminar',
    'checklist_componente','produccion_terminar','oti_nueva','oti_editar','api_gantt_rapido'}

@app.before_request
def supervisores_rutas_seguras():
    if not es_supervisor(): return
    endpoint=request.endpoint or ''
    permitidos=SUPERVISOR_GET if request.method in ('GET','HEAD') else SUPERVISOR_POST
    if endpoint not in permitidos: abort(403)
    u=usuario_actual()
    if endpoint in ('nueva_ot','componentes_modelo') and not u.puede('ingreso'): abort(403)
    if endpoint.startswith(('diagnostico','salida_')) or endpoint=='informes_salida_lista':
        if not u.puede('diagnostico'): abort(403)
    # La OT es de solo lectura; la recepción se realiza mediante Nueva OT.
    if endpoint=='ver_ot' and request.method!='GET': abort(403)

@app.context_processor
def inject_user(): return dict(usuario_actual=usuario_actual(), es_supervisor=es_supervisor(), PERMISOS=PERMISOS, cotizacion_activa_ot=lambda ot_id: Cotizacion.query.filter(Cotizacion.ot_id==ot_id, Cotizacion.estado!='Anulada').order_by(Cotizacion.id.desc()).first())

def login_required(fn):
    @wraps(fn)
    def w(*a,**k):
        if Usuario.query.count()==0: return redirect(url_for('setup'))
        u=usuario_actual()
        if not u or not u.activo: session.clear(); return redirect(url_for('login'))
        return fn(*a,**k)
    return w

def permiso_required(p):
    def deco(fn):
        @wraps(fn)
        @login_required
        def w(*a,**k):
            if not usuario_actual().puede(p): abort(403)
            return fn(*a,**k)
        return w
    return deco

def audit(accion, detalle=''):
    u=usuario_actual(); db.session.add(Auditoria(usuario=u.nombre if u else 'Sistema', accion=accion, detalle=detalle)); db.session.commit()

def normalizar_rut(rut):
    raw=''.join(ch for ch in (rut or '').upper() if ch.isdigit() or ch=='K')
    if len(raw)<2: return ''
    return raw[:-1]+'-'+raw[-1]

def rut_valido(rut):
    r=normalizar_rut(rut)
    if '-' not in r: return False
    cuerpo,dv=r.split('-')
    if not cuerpo.isdigit() or dv not in '0123456789K': return False
    suma=0; factor=2
    for d in reversed(cuerpo):
        suma += int(d)*factor; factor = 2 if factor==7 else factor+1
    x=11-(suma%11); esperado='0' if x==11 else 'K' if x==10 else str(x)
    return dv==esperado

def formatear_rut(rut):
    r=normalizar_rut(rut)
    if '-' not in r: return rut or ''
    cuerpo,dv=r.split('-'); partes=[]
    while cuerpo: partes.insert(0,cuerpo[-3:]); cuerpo=cuerpo[:-3]
    return '.'.join(partes)+'-'+dv

def seed_maestros():
    if Cliente.query.count()==0:
        for n in ['SQM Nueva Victoria','SQM Salar','Cliente de prueba']: db.session.add(Cliente(nombre=n))
    if ModeloEquipo.query.count()==0:
        m=ModeloEquipo(tipo='Bomba centrífuga',marca='Vogel',modelo='P204/5')
        m.componentes=[ComponenteModelo(nombre=n) for n in ['Motor','Base','Acoplamiento','Tapa rodamiento lado transmisión','Tapa rodamiento lado impulsión','Cuerpo de rodamientos','Eje','Impulsor','Tuerca impulsor','Voluta','Descarga','Válvula check','Rodamiento lado transmisión','Rodamiento lado impulsión','Sello laberinto / Retén','Empaquetadura','O-rings']]; db.session.add(m)
    db.session.commit()

def sumar_plazo(fecha_base, cantidad, unidad):
    if not fecha_base or not cantidad: return None
    cantidad=int(cantidad)
    if unidad=='Semanas': return fecha_base + timedelta(weeks=cantidad)
    if unidad=='Días corridos': return fecha_base + timedelta(days=cantidad)
    # Días hábiles: lunes a viernes; feriados se podrán incorporar en una versión posterior.
    d=fecha_base; agregados=0
    while agregados<cantidad:
        d += timedelta(days=1)
        if d.weekday()<5: agregados += 1
    return d

def asegurar_columnas():
    # Migración ligera para instalaciones V4 existentes: create_all no agrega columnas nuevas.
    from sqlalchemy import inspect, text
    insp=inspect(db.engine)
    if 'entrega_componente' in insp.get_table_names():
        cols={c['name'] for c in insp.get_columns('entrega_componente')}
        if 'guia_sii' not in cols: db.session.execute(text('ALTER TABLE entrega_componente ADD COLUMN guia_sii VARCHAR(40)'))
    if 'usuario' in insp.get_table_names():
        cols={c['name'] for c in insp.get_columns('usuario')}
        defs={'rut':'VARCHAR(20)','email':'VARCHAR(140)','sigla':'VARCHAR(10)','color':'VARCHAR(20)','disponible_planificacion':'BOOLEAN DEFAULT FALSE','ing_profesion':'VARCHAR(100)','ing_categoria':'VARCHAR(80)','ing_certificacion':'VARCHAR(100)','ing_firma_autorizada':'BOOLEAN DEFAULT FALSE'}
        for n,t in defs.items():
            if n not in cols: db.session.execute(text(f'ALTER TABLE usuario ADD COLUMN {n} {t}'))
        try: db.session.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_usuario_sigla ON usuario (sigla) WHERE sigla IS NOT NULL'))
        except: pass
        try: db.session.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_usuario_color ON usuario (color) WHERE color IS NOT NULL'))
        except: pass
    if 'cotizacion' in insp.get_table_names():
        cols={c['name'] for c in insp.get_columns('cotizacion')}
        defs={
          'plazo_ejecucion_cantidad':'INTEGER', 'plazo_ejecucion_unidad':'VARCHAR(30)',
          'inicio_plazo':'VARCHAR(120)', 'fecha_aprobacion':'TIMESTAMP', 'fecha_comprometida':'DATE',
          'descuento_pct':'FLOAT', 'anulada_motivo':'TEXT', 'anulada_fecha':'TIMESTAMP', 'anulada_por':'VARCHAR(120)'}
        for n,t in defs.items():
            if n not in cols: db.session.execute(text(f'ALTER TABLE cotizacion ADD COLUMN {n} {t}'))
    if 'ot' in insp.get_table_names():
        cols={c['name'] for c in insp.get_columns('ot')}
        if 'fecha_comprometida' not in cols: db.session.execute(text('ALTER TABLE ot ADD COLUMN fecha_comprometida DATE'))
        if 'modelo_id' not in cols: db.session.execute(text('ALTER TABLE ot ADD COLUMN modelo_id INTEGER'))
        for n,t in {'fecha_entrega_faena':'DATE','recibido_por':'VARCHAR(160)','revisado_faena_por':'VARCHAR(160)','fecha_envio_cotizacion':'DATE','enviado_por':'VARCHAR(160)','enviado_a':'VARCHAR(160)','recibido_bodega_por':'VARCHAR(160)','observaciones_admin':'TEXT','comentario_ingreso':'TEXT','fecha_envio_cliente':'DATE','ot_cliente':'VARCHAR(120)','numero_parte':'VARCHAR(120)','numero_identificacion':'VARCHAR(120)','materialidad':'VARCHAR(160)'}.items():
            if n not in cols: db.session.execute(text(f'ALTER TABLE ot ADD COLUMN {n} {t}'))
    if 'cliente' in insp.get_table_names():
        cols={c['name'] for c in insp.get_columns('cliente')}
        defs={'nombre_comercial':'VARCHAR(120)','rut':'VARCHAR(20)','direccion':'VARCHAR(200)','comuna':'VARCHAR(100)','ciudad':'VARCHAR(100)','giro':'VARCHAR(180)','telefono':'VARCHAR(60)','email':'VARCHAR(140)'}
        for n,t in defs.items():
            if n not in cols: db.session.execute(text(f'ALTER TABLE cliente ADD COLUMN {n} {t}'))
        try: db.session.execute(text('CREATE UNIQUE INDEX IF NOT EXISTS uq_cliente_rut ON cliente (rut) WHERE rut IS NOT NULL'))
        except: pass
    if 'modelo_equipo' in insp.get_table_names():
        cols={c['name'] for c in insp.get_columns('modelo_equipo')}
        if 'materialidad' not in cols: db.session.execute(text('ALTER TABLE modelo_equipo ADD COLUMN materialidad VARCHAR(120)'))
    if 'componente_modelo' in insp.get_table_names():
        cols={c['name'] for c in insp.get_columns('componente_modelo')}
        defs={'codigo':'VARCHAR(80)','categoria':'VARCHAR(40)','material_default':'VARCHAR(80)','activo':'BOOLEAN DEFAULT TRUE'}
        for n,t in defs.items():
            if n not in cols: db.session.execute(text(f'ALTER TABLE componente_modelo ADD COLUMN {n} {t}'))
    db.session.commit()

def next_quote_number():
    y=datetime.now().year; last=Cotizacion.query.filter(Cotizacion.numero.like(f'COT-{y}-%')).order_by(Cotizacion.id.desc()).first(); seq=int(last.numero.split('-')[-1])+1 if last else 1
    return f'COT-{y}-{seq:04d}'

def next_number():
    y=datetime.now().year; last=OT.query.filter(OT.numero.like(f'OT-{y}-%')).order_by(OT.id.desc()).first(); seq=int(last.numero.split('-')[-1])+1 if last else 1
    return f'OT-{y}-{seq:04d}'

def preparar_foto(upload):
    if not upload or not upload.filename: return None, None, None
    try:
        img=PILImage.open(upload.stream)
        img=ImageOps.exif_transpose(img).convert('RGB')
        img.thumbnail((1600,1600))
        out=BytesIO(); img.save(out,format='JPEG',quality=82,optimize=True)
        return upload.filename[:180], 'image/jpeg', out.getvalue()
    except Exception:
        return None, None, None

@app.route('/setup',methods=['GET','POST'])
def setup():
    if Usuario.query.count()>0: return redirect(url_for('login'))
    if request.method=='POST':
        if len(request.form['password'])<8: flash('La contraseña debe tener al menos 8 caracteres.'); return render_template('setup.html')
        u=Usuario(username=request.form['username'].strip().lower(), nombre=request.form['nombre'].strip(), cargo='Administrador', rol='Administrador'); u.set_password(request.form['password'])
        db.session.add(u); db.session.commit(); session['user_id']=u.id; audit('Creación administrador inicial'); return redirect(url_for('index'))
    return render_template('setup.html')

@app.route('/login',methods=['GET','POST'])
def login():
    if Usuario.query.count()==0:return redirect(url_for('setup'))
    if request.method=='POST':
        u=Usuario.query.filter_by(username=request.form['username'].strip().lower()).first()
        if u and u.activo and u.check_password(request.form['password']):
            session.clear(); session['user_id']=u.id; u.ultimo_acceso=datetime.utcnow(); db.session.commit(); audit('Inicio de sesión'); return redirect(url_for('index'))
        flash('Usuario o contraseña incorrectos.')
    return render_template('login.html')
@app.route('/logout')
def logout(): session.clear(); return redirect(url_for('login'))

# V8.10: filtros y etiquetas del visor, sin modificar estados persistidos.
OT_FILTROS_LOGISTICOS = {
    'Despacho pendiente': ('despacho', 'DESPACHO PENDIENTE'),
    'Despachada completa': ('despacho', 'DESPACHADA COMPLETA'),
    'Despachada incompleta': ('despacho', 'DESPACHADA INCOMPLETA'),
    'Recepción pendiente': ('entrega', 'RECEPCIÓN PENDIENTE'),
    'Entrega conforme completa': ('entrega', 'ENTREGADA COMPLETA'),
    'Entrega conforme incompleta': ('entrega', 'ENTREGADA INCOMPLETA'),
    'Entrega rechazada por cliente': ('entrega', 'ENTREGA RECHAZADA POR CLIENTE'),
}

def ot_coincide_estado(fila, filtro):
    if filtro == 'Aprobadas (todas las etapas)':
        return fila['aprobado']
    if filtro in OT_FILTROS_LOGISTICOS:
        campo, valor = OT_FILTROS_LOGISTICOS[filtro]
        return fila['logistica'][campo] == valor
    return fila['estado'] == filtro

def ot_etiqueta_logistica(valor):
    return {'ENTREGADA COMPLETA': 'Entrega conforme completa',
            'ENTREGADA INCOMPLETA': 'Entrega conforme incompleta'}.get(valor, valor.capitalize())

@app.template_filter('ot_etiqueta_logistica')
def ot_etiqueta_logistica_template(valor):
    return ot_etiqueta_logistica(valor)

def fecha_aprobacion_chile(fecha):
    if fecha is None:
        return None
    # Las fechas de aprobación existentes se almacenan en UTC.
    if fecha.tzinfo is None:
        fecha=fecha.replace(tzinfo=timezone.utc)
    return fecha.astimezone(ZoneInfo('America/Santiago'))

def filtrar_ordenar_control_ot(filas, estado='', despacho='', entrega='', orden=''):
    # Condición, despacho y recepción son independientes y se combinan con AND.
    if estado:
        filas=[r for r in filas if ot_coincide_estado(r,estado)]
    if despacho:
        filas=[r for r in filas if r['logistica']['despacho']==despacho]
    if entrega:
        filas=[r for r in filas if r['logistica']['entrega']==entrega]
    # Por defecto, la cola de aprobaciones se atiende desde la más antigua.
    if orden=='aprobacion' or (orden!='ingreso' and estado in ('Aprobada','Aprobadas (todas las etapas)')):
        conocidas=[r for r in filas if r['fecha_aprobacion'] is not None]
        sin_fecha=[r for r in filas if r['fecha_aprobacion'] is None]
        conocidas.sort(key=lambda r:(r['fecha_aprobacion'].timestamp(),r['ot'].id))
        filas=conocidas+sin_fecha
    return filas

def filtros_control_ot():
    return dict(buscar=request.args.get('buscar',''), filtro=request.args.get('estado',''),
                filtro_despacho=request.args.get('despacho',''), filtro_entrega=request.args.get('entrega',''),
                orden=request.args.get('orden',''))

def listado_control_ot():
    """Listado administrativo de OT con los mismos filtros para pantalla y Excel."""
    ots=OT.query.order_by(OT.id.desc()).all()
    ids=[o.id for o in ots]
    cotizaciones=Cotizacion.query.filter(Cotizacion.ot_id.in_(ids),Cotizacion.estado!='Anulada').order_by(Cotizacion.id.desc()).all() if ids else []
    por_ot={}
    for q in cotizaciones:
        por_ot.setdefault(q.ot_id,q)
    planes=set(x[0] for x in db.session.query(PlanActividad.ot_id).filter(PlanActividad.ot_id.in_(ids)).distinct().all()) if ids else set()
    logistica=estados_logisticos_ots(ots)
    filas=[]
    for o in ots:
        q=por_ot.get(o.id)
        diag=bool((o.diagnostico or '').strip() or o.hallazgos)
        qe=(q.estado or '').casefold() if q else ''
        aprobado=qe=='aprobada'
        if o.fecha_entrega_faena and (o.recibido_por or '').strip(): estado='Entregada'
        elif (o.despacho or '').strip() and (o.guia or '').strip(): estado='Despachada'
        elif (o.control_calidad or '').strip() and (o.checklist or '').strip(): estado='Lista para despacho'
        elif (o.reparacion or '').strip(): estado='En reparación'
        elif o.id in planes and aprobado: estado='Planificada'
        elif qe=='rechazada': estado='Cotización rechazada'
        elif aprobado: estado='Aprobada'
        elif qe=='presupuesto enviado': estado='Cotización enviada'
        elif q: estado='Cotizada'
        elif diag: estado='Diagnosticada'
        else: estado='En diagnóstico'
        fecha_aprobacion=fecha_aprobacion_chile(q.fecha_aprobacion) if aprobado else None
        filas.append(dict(ot=o,cot=q,estado=estado,precio=q.neto if q else None,logistica=logistica[o.id],
                          aprobado=aprobado,fecha_aprobacion=fecha_aprobacion))
    buscar=(request.args.get('buscar') or '').strip().casefold()
    filtro=(request.args.get('estado') or '').strip()
    if buscar:
        # V8.07: incluir números de parte y guías (OT y guías internas multi-OT).
        # Se consultan en lote para no realizar una consulta por cada fila.
        guias_por_ot={}
        if ids:
            guias_vinculadas=(db.session.query(GuiaDespachoItem.ot_id,GuiaDespacho.numero)
                .join(GuiaDespacho,GuiaDespacho.id==GuiaDespachoItem.guia_id)
                .filter(GuiaDespachoItem.ot_id.in_(ids)).distinct().all())
            for ot_id,numero_guia in guias_vinculadas:
                if numero_guia:
                    guias_por_ot.setdefault(ot_id,[]).append(numero_guia)
        def coincide_busqueda(r):
            o=r['ot'];q=r['cot']
            campos=(o.numero,o.cliente,o.equipo,o.componente,o.serie,
                    o.ot_cliente,o.numero_parte,o.numero_identificacion,o.guia,
                    q.numero if q else '',*guias_por_ot.get(o.id,()))
            return buscar in ' '.join(str(valor or '') for valor in campos).casefold()
        filas=[r for r in filas if coincide_busqueda(r)]
    return filtrar_ordenar_control_ot(filas, filtro,
        (request.args.get('despacho') or '').strip(),
        (request.args.get('entrega') or '').strip(),
        (request.args.get('orden') or '').strip())

@app.route('/')
@login_required
def index():
    filas=listado_control_ot()
    if es_supervisor():
        for f in filas: f['precio']=None; f['cot']=None
    return render_template('index.html',filas=filas,**filtros_control_ot())

@app.route('/diagnosticos')
@permiso_required('diagnostico')
def diagnosticos_lista():
    return render_template('informes_lista.html', titulo='Diagnóstico',
                           descripcion='Selecciona una OT para registrar o consultar el diagnóstico técnico.',
                           filas=listado_control_ot(), destino='diagnostico_ot')

@app.route('/informes-salida')
@permiso_required('diagnostico')
def informes_salida_lista():
    return render_template('informes_lista.html', titulo='Informe de Salida',
                           descripcion='Selecciona una OT para registrar o consultar la condición final de sus componentes.',
                           filas=listado_control_ot(), destino='salida_ot')

@app.route('/ot')
@login_required
def control_general_ot():
    filas=listado_control_ot()
    if es_supervisor():
        for f in filas: f['precio']=None; f['cot']=None
    return render_template('index.html',filas=filas,solo_ot=True,**filtros_control_ot())

@app.route('/ot/exportar-excel')
@permiso_required('ingreso')
def exportar_ot_excel():
    # V8.12: exportar los mismos estados logísticos del listado OT.
    if es_supervisor(): abort(403)
    from openpyxl import Workbook
    from openpyxl.styles import Font,PatternFill,Alignment
    wb=Workbook(); ws=wb.active; ws.title='Control OT'
    columnas=['OT INGEPRO','Fecha ingreso','Cliente','Equipo','Componente','Serie','OT cliente','Guía despacho','Cotización','Fecha cotización','Precio neto CLP','Estado','Fecha envío cotización','Enviado por','Enviado a','Fecha entrega faena','Recibido por','Revisado faena INGEPRO','Condición de despacho','Condición de entrega','Fecha aprobación']
    ws.append(columnas)
    for r in listado_control_ot():
        o=r['ot']; q=r['cot']
        ws.append([o.numero,o.fecha.date() if o.fecha else None,o.cliente,o.equipo,o.componente,o.serie,getattr(o,'ot_cliente',None),o.guia,q.numero if q else None,q.fecha.date() if q and q.fecha else None,r['precio'],r['estado'],o.fecha_envio_cotizacion,o.enviado_por,o.enviado_a,o.fecha_entrega_faena,o.recibido_por,o.revisado_faena_por,ot_etiqueta_logistica(r['logistica']['despacho']),ot_etiqueta_logistica(r['logistica']['entrega']),r['fecha_aprobacion'].date() if r['fecha_aprobacion'] else None])
        ws.cell(ws.max_row,21).number_format='dd/mm/yyyy'
    for c in ws[1]: c.font=Font(bold=True,color='FFFFFF');c.fill=PatternFill('solid',fgColor='17365D');c.alignment=Alignment(wrap_text=True)
    colores={'Despachada completa':('DDEBF7','2457CE'),
             'Entrega conforme completa':('E2F0D9','375623'),
             'Despachada incompleta':('FFF2CC','805500'),
             'Entrega conforme incompleta':('FFF2CC','805500'),
             'Entrega rechazada por cliente':('FCE4D6','9C0006'),
             'Despacho pendiente':('E7E6E6','595959'),
             'Recepción pendiente':('E7E6E6','595959')}
    for fila in ws.iter_rows(min_row=2,min_col=19,max_col=20) if ws.max_row>1 else ():
        for c in fila:
            fondo,letra=colores.get(c.value,('FFFFFF','000000'))
            c.fill=PatternFill('solid',fgColor=fondo)
            c.font=Font(color=letra)
    for col in ws.columns:
        letter=col[0].column_letter
        ws.column_dimensions[letter].width=min(38,max(15,max(len(str(c.value or '')) for c in col[:100])+2))
    ws.freeze_panes='A2';ws.auto_filter.ref=ws.dimensions
    buf=BytesIO();wb.save(buf);buf.seek(0)
    return send_file(buf,as_attachment=True,download_name='INGEPRO_Control_OT.xlsx',mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

def ing_guardar_perfil_usuario(u,form):
    # Solo ADMINISTRACIÓN llega a esta función (rutas protegidas).
    u.ing_profesion=(form.get('ing_profesion') or '').strip()[:100]
    u.ing_categoria=(form.get('ing_categoria') or '').strip()[:80]
    u.ing_certificacion=(form.get('ing_certificacion') or '').strip()[:100]
    autorizado='ing_firma_autorizada' in form
    cumple= u.ing_profesion=='INGENIERO MECÁNICO' or bool(u.ing_categoria and u.ing_certificacion)
    u.ing_firma_autorizada=bool(autorizado and cumple)

@app.route('/usuarios')
@permiso_required('usuarios')
def usuarios():
    filtro=request.args.get('estado','todos')
    consulta=Usuario.query
    if filtro=='activos': consulta=consulta.filter(Usuario.activo.is_(True))
    elif filtro=='inactivos': consulta=consulta.filter(Usuario.activo.is_(False))
    buscar=request.args.get('buscar','').strip()
    if buscar:
        patron=f'%{buscar}%'
        consulta=consulta.filter(db.or_(Usuario.nombre.ilike(patron),Usuario.username.ilike(patron),Usuario.sigla.ilike(patron)))
    return render_template('usuarios.html',usuarios=consulta.order_by(Usuario.nombre).all(),filtro=filtro,buscar=buscar)
@app.route('/usuarios/nuevo',methods=['GET','POST'])
@permiso_required('usuarios')
def usuario_nuevo():
    if request.method=='POST':
        username=request.form['username'].strip().lower()
        if Usuario.query.filter(db.func.lower(Usuario.username)==username).first():
            existente=Usuario.query.filter(db.func.lower(Usuario.username)==username).first()
            flash(f'El usuario de acceso «{username}» ya existe ({"activo" if existente.activo else "inactivo"}). Revísalo en el listado de Usuarios.'); return redirect(url_for('usuarios',estado='todos',buscar=username))
        if len(request.form['password'])<8: flash('La contraseña debe tener al menos 8 caracteres.'); return render_template('usuario_form.html',permisos=PERMISOS)
        sigla=request.form.get('sigla','').strip().upper() or None; color=request.form.get('color','').strip() or None
        if sigla and Usuario.query.filter_by(sigla=sigla).first(): flash('La sigla ya está asignada a otro usuario.'); return render_template('usuario_form.html',permisos=PERMISOS,usuario=None)
        if color and Usuario.query.filter_by(color=color).first(): flash('El color ya está asignado a otro usuario.'); return render_template('usuario_form.html',permisos=PERMISOS,usuario=None)
        u=Usuario(username=username,nombre=request.form['nombre'].strip(),cargo=request.form.get('cargo','').strip(),rut=request.form.get('rut','').strip(),email=request.form.get('correo_contacto_usuario','').strip(),sigla=sigla,color=color,rol=request.form.get('rol','Usuario'),permisos_json=json.dumps(permisos_formulario(request.form)),disponible_planificacion=('disponible_planificacion' in request.form)); u.set_password(request.form['password'])
        ing_guardar_perfil_usuario(u,request.form); db.session.add(u); db.session.commit(); audit('Usuario creado',u.username); flash('Usuario creado correctamente.'); return redirect(url_for('usuarios'))
    return render_template('usuario_form.html',permisos=PERMISOS,usuario=None)

@app.route('/usuarios/<int:uid>/editar',methods=['GET','POST'])
@permiso_required('usuarios')
def usuario_editar(uid):
    u=db.session.get(Usuario,uid) or abort(404)
    if request.method=='POST':
        sigla=request.form.get('sigla','').strip().upper() or None; color=request.form.get('color','').strip() or None
        if sigla and Usuario.query.filter(Usuario.sigla==sigla,Usuario.id!=u.id).first(): flash('La sigla ya está asignada a otro usuario.'); return render_template('usuario_form.html',permisos=PERMISOS,usuario=u)
        if color and Usuario.query.filter(Usuario.color==color,Usuario.id!=u.id).first(): flash('El color ya está asignado a otro usuario.'); return render_template('usuario_form.html',permisos=PERMISOS,usuario=u)
        u.nombre=request.form['nombre'].strip(); u.cargo=request.form.get('cargo','').strip(); u.rut=request.form.get('rut','').strip(); u.email=request.form.get('correo_contacto_usuario',u.email or '').strip(); u.sigla=sigla; u.color=color; u.rol=request.form.get('rol','Usuario'); u.permisos_json=json.dumps(permisos_formulario(request.form)); u.disponible_planificacion=('disponible_planificacion' in request.form)
        ing_guardar_perfil_usuario(u,request.form)
        if request.form.get('password'): u.set_password(request.form['password'])
        db.session.commit(); audit('Usuario modificado',u.username); flash('Usuario actualizado.'); return redirect(url_for('usuarios'))
    return render_template('usuario_form.html',permisos=PERMISOS,usuario=u)

@app.route('/usuarios/<int:uid>/estado',methods=['POST'])
@permiso_required('usuarios')
def usuario_estado(uid):
    u=db.session.get(Usuario,uid) or abort(404)
    if u.id==usuario_actual().id: flash('No puedes desactivar tu propia cuenta.'); return redirect(url_for('usuarios'))
    u.activo=not u.activo; db.session.commit(); audit('Estado de usuario modificado',f'{u.username}: {u.activo}'); return redirect(url_for('usuarios'))

@app.route('/api/modelo/<int:modelo_id>/componentes')
@login_required
def componentes_modelo(modelo_id):
    m=db.session.get(ModeloEquipo,modelo_id) or abort(404); return jsonify([{'id':c.id,'nombre':c.nombre,'codigo':c.codigo or '','categoria':c.categoria or 'Componente reparable','material':c.material_default or ''} for c in m.componentes if c.activo is not False])
@app.route('/ot/nueva',methods=['GET','POST'])
@permiso_required('ingreso')
def nueva_ot():
    clientes=Cliente.query.filter(Cliente.activo.isnot(False)).order_by(Cliente.nombre).all(); modelos=ModeloEquipo.query.filter_by(activo=True).order_by(ModeloEquipo.tipo,ModeloEquipo.marca,ModeloEquipo.modelo).all()
    if request.method=='POST':
        cliente=db.session.get(Cliente,int(request.form['cliente_id'])) or abort(404); modelo=db.session.get(ModeloEquipo,int(request.form['modelo_id'])) or abort(404)
        if cliente.activo is False:
            flash('La empresa está desactivada. Reactívala en Clientes antes de crear la OT.'); return redirect(url_for('nueva_ot'))
        recibidos=set(request.form.getlist('componentes_recibidos'))
        ot=OT(numero=next_number(),modelo_id=modelo.id,cliente=cliente.nombre,equipo=f'{modelo.tipo} {modelo.marca} {modelo.modelo}',componente='Pendiente detalle',serie=request.form.get('serie'),guia=request.form.get('guia'),ot_cliente=request.form.get('ot_cliente','').strip(),numero_parte=request.form.get('numero_parte','').strip(),numero_identificacion=request.form.get('numero_identificacion','').strip(),materialidad=' / '.join(sorted({(c.material_default or '').strip() for c in modelo.componentes if c.activo is not False and c.material_default and (c.material_default or '').strip()})),fecha_envio_cliente=date.fromisoformat(request.form['fecha_envio_cliente']),recibido_bodega_por=(usuario_actual().nombre if usuario_actual() else None),comentario_ingreso=request.form.get('comentario_ingreso','').strip()[:5000])
        db.session.add(ot); db.session.flush()
        nombres=[]
        for c in modelo.componentes:
            if c.activo is False: continue
            cond='Recibido' if str(c.id) in recibidos else 'No recibido'
            if cond=='Recibido': nombres.append(c.nombre)
            db.session.add(OTComponente(ot_id=ot.id,componente_modelo_id=c.id,nombre=c.nombre,codigo=c.codigo,categoria=c.categoria or 'Componente reparable',condicion_ingreso=cond,material=c.material_default))
        ot.componente=', '.join(nombres) if nombres else 'Sin componentes marcados como recibidos'
        db.session.commit(); audit('OT creada',ot.numero); flash(f'{ot.numero} creada correctamente'); return redirect(url_for('ver_ot',ot_id=ot.id))
    # El formulario utiliza `catalogo|tojson`: pasar solo valores JSON serializables.
    catalogo=[]
    for m in modelos:
        materiales=sorted({(c.material_default or '').strip() for c in m.componentes if c.activo is not False and (c.material_default or '').strip()})
        materialidad=' / '.join(materiales)
        catalogo.append({'id':m.id,'tipo':m.tipo or '', 'marca':m.marca or '', 'modelo':m.modelo or '', 'materialidad':materialidad})
    return render_template('nueva.html',clientes=clientes,modelos=modelos,catalogo=catalogo)
def cargar_despiece_ot(ot, modelo):
    if ot.componentes_detalle:
        return 0
    ot.modelo_id=modelo.id
    creados=0
    for c in modelo.componentes:
        if c.activo is False: continue
        db.session.add(OTComponente(ot_id=ot.id,componente_modelo_id=c.id,nombre=c.nombre,codigo=c.codigo,categoria=c.categoria or 'Componente reparable',condicion_ingreso='No recibido',material=c.material_default))
        creados += 1
    return creados

def inferir_modelo_ot(ot):
    if ot.modelo_id:
        return db.session.get(ModeloEquipo,ot.modelo_id)
    texto=(ot.equipo or '').lower()
    candidatos=ModeloEquipo.query.filter_by(activo=True).all()
    for m in candidatos:
        if m.marca.lower() in texto and m.modelo.lower() in texto:
            return m
    return None

@app.route('/ot/<int:ot_id>/cargar-despiece',methods=['POST'])
@permiso_required('ingreso')
def ot_cargar_despiece(ot_id):
    ot=db.session.get(OT,ot_id) or abort(404)
    if ot.componentes_detalle:
        flash('Esta OT ya tiene un despiece cargado.'); return redirect(url_for('ver_ot',ot_id=ot.id))
    mid=request.form.get('modelo_id')
    modelo=db.session.get(ModeloEquipo,int(mid)) if mid else inferir_modelo_ot(ot)
    if not modelo:
        flash('Selecciona el modelo de bomba para cargar su despiece.'); return redirect(url_for('ver_ot',ot_id=ot.id))
    n=cargar_despiece_ot(ot,modelo)
    db.session.commit(); audit('Despiece cargado en OT',f'{ot.numero} / {modelo.marca} {modelo.modelo} / {n} componentes')
    flash(f'Despiece {modelo.marca} {modelo.modelo} cargado: {n} componentes. Marca ahora qué elementos fueron recibidos.')
    return redirect(url_for('ver_ot',ot_id=ot.id))

def seguimiento_ot(ot):
    """Estados derivados de registros reales; no se pueden marcar manualmente."""
    q=Cotizacion.query.filter(Cotizacion.ot_id==ot.id,Cotizacion.estado!='Anulada').order_by(Cotizacion.id.desc()).first()
    diag=bool((ot.diagnostico or '').strip() or ot.hallazgos)
    cot=bool(q)
    enviada=bool(q and (q.estado or '').strip().casefold() in ('presupuesto enviado','aprobada','rechazada'))
    aprobada=bool(q and (q.estado or '').strip().casefold()=='aprobada')
    rechazada=bool(q and (q.estado or '').strip().casefold()=='rechazada')
    actividades=PlanActividad.query.filter_by(ot_id=ot.id).first() if aprobada else None
    plan=bool(actividades)
    reparacion=bool((ot.reparacion or '').strip())
    recibidos=[c for c in ot.componentes_detalle if (c.condicion_ingreso or '').strip().casefold()=='recibido']
    # V7.91: estado editorial de informe, separado de la liberación de calidad.
    informe_estado=InformeSalidaEstado.query.filter_by(ot_id=ot.id).first()
    informe_terminado=bool(informe_estado and informe_estado.estado=='Terminado')
    informe_avance=bool(ot.salidas)
    calidad=bool(recibidos) and all(salida_componente_liberado(ot,c.id) for c in recibidos)
    # V7.93: el despacho depende de documentos internos confirmados, no de campos manuales.
    items_despachados=(GuiaDespachoItem.query.join(GuiaDespacho).filter(GuiaDespachoItem.ot_id==ot.id,GuiaDespacho.estado=='Despachada').all())
    ids_despachados={i.componente_id for i in items_despachados}
    despacho=bool(ids_despachados)
    despacho_parcial=despacho and any(c.id not in ids_despachados for c in recibidos)
    entrega=bool(ot.fecha_entrega_faena and (ot.recibido_por or '').strip())
    definiciones=[
      ('Ingreso','Equipo y OT cliente',True,'ver_ot','ingreso'),
      ('Diagnóstico','Informe técnico',diag,'diagnostico_ot','diagnostico'),
      ('Cotización','Precio y documento',cot,'ver_cotizacion' if q else 'cotizacion_nueva','cotizaciones'),
      ('Envío cotización','Fecha y destinatario',enviada,'ver_cotizacion' if q else 'cotizacion_nueva','cotizaciones'),
      ('Aprobación','Autorización cliente',aprobada,'ver_cotizacion' if q else 'cotizacion_nueva','cotizaciones'),
      ('Planificación','Gantt compacto',plan,'planificacion_gantt','planificacion'),
      ('Informe de salida','Fotografías y medidas',informe_terminado,'salida_ot','diagnostico'),
      ('Despacho','Parcial · consultar / completar' if despacho_parcial else 'Formulario interno registrado' if despacho else 'Control interno de salida',despacho,'guia_nueva','despacho'),
      ('Entregada','Fecha y recepción',entrega,'ver_ot','despacho')]
    pasos=[]
    for i,(nombre,descripcion,hecho,endpoint,permiso) in enumerate(definiciones):
        # V7.86: Informe de salida depende de aprobación vigente, no de planificación.
        # El resto del flujo conserva sus prerrequisitos anteriores.
        previo=(aprobada and not rechazada) if nombre=='Informe de salida' else (informe_terminado if nombre=='Despacho' else (despacho if nombre=='Entregada' else all(x['completo'] for x in pasos)))
        estado='completa' if hecho and previo else ('pendiente' if previo and not rechazada else 'bloqueada')
        if nombre=='Informe de salida' and previo and not hecho and informe_avance:
            estado='preparacion'
        if i==0: estado='completa'
        if endpoint=='ver_cotizacion' and q: href=url_for(endpoint,qid=q.id)
        elif endpoint=='cotizacion_nueva': href=url_for(endpoint,ot_id=ot.id)
        elif endpoint in ('diagnostico_ot','ot_reparaciones','salida_ot'): href=url_for(endpoint,ot_id=ot.id)
        elif endpoint=='planificacion_gantt': href=url_for(endpoint,ot_id=ot.id)
        elif endpoint=='guia_nueva': href=url_for('guia_nueva',cliente=ot.cliente,ot_id=ot.id)
        else: href=url_for('ver_ot',ot_id=ot.id, _anchor='ot-'+('entrega' if i==8 else 'despacho' if i==7 else 'datos'))
        pasos.append(dict(nombre=nombre,descripcion=descripcion,completo=bool(hecho and previo),estado=estado,href=href,permitido=usuario_actual().puede(permiso)))
    if rechazada: condicion='Cotización rechazada'
    elif entrega: condicion='Entregada'
    elif despacho: condicion='Despacho parcial' if despacho_parcial else 'Despachada'
    elif calidad: condicion='Lista para despacho'
    elif plan: condicion='Planificada'
    elif aprobada: condicion='Aprobada'
    elif enviada: condicion='Cotización enviada'
    elif cot: condicion='Cotizada'
    elif diag: condicion='Diagnosticada'
    else: condicion='En diagnóstico'
    return pasos,condicion,q

@app.route('/ot/<int:ot_id>',methods=['GET','POST'])
@login_required
def ver_ot(ot_id):
    ot=db.session.get(OT,ot_id) or abort(404)
    if es_supervisor(): return render_template('ot_supervisor.html',ot=ot)
    if request.method=='POST':
        recibidos=[c for c in ot.componentes_detalle if (c.condicion_ingreso or '').strip().casefold()=='recibido']
        if request.form.get('fecha_entrega_faena') and (not recibidos or not all(salida_componente_liberado(ot,c.id) for c in recibidos)):
            flash('No se puede registrar la entrega: falta aprobar el Informe de salida de uno o más componentes.'); return redirect(url_for('ver_ot',ot_id=ot.id))
        for f in ['diagnostico','reparacion','control_calidad','checklist','embalaje','despacho']:
            if f in request.form:setattr(ot,f,request.form.get(f))
        for c in ot.componentes_detalle:
            c.condicion_ingreso=request.form.get(f'condicion_{c.id}',c.condicion_ingreso)
            c.resolucion=request.form.get(f'resolucion_{c.id}',c.resolucion)
            c.material=request.form.get(f'material_{c.id}',c.material or '').strip()
            c.ubicacion=request.form.get(f'ubicacion_{c.id}',c.ubicacion or '').strip()
        # V7.37: campos editables de recepción y entrega; datos de creación inmutables.
        if 'fecha_entrega_faena' in request.form:
            raw=request.form.get('fecha_entrega_faena','').strip()
            try: ot.fecha_entrega_faena=date.fromisoformat(raw) if raw else None
            except ValueError:
                db.session.rollback(); flash('Fecha de entrega en faena inválida.'); return redirect(url_for('ver_ot',ot_id=ot.id))
        if 'datos_ingreso' in request.form:
            cliente_id=request.form.get('cliente_id',type=int)
            empresa=db.session.get(Cliente,cliente_id) if cliente_id else None
            if not empresa:
                flash('Selecciona una empresa registrada.'); return redirect(url_for('ver_ot',ot_id=ot.id))
            if empresa.activo is False and empresa.nombre!=ot.cliente:
                flash('No se puede asignar una empresa desactivada.'); return redirect(url_for('ver_ot',ot_id=ot.id))
            ot.cliente=empresa.nombre
            raw=request.form.get('fecha_envio_cliente','').strip()
            try: ot.fecha_envio_cliente=date.fromisoformat(raw) if raw else None
            except ValueError:
                flash('Fecha de envío del cliente inválida.'); return redirect(url_for('ver_ot',ot_id=ot.id))
            ot.ot_cliente=request.form.get('ot_cliente','').strip()[:120]
            ot.numero_parte=request.form.get('numero_parte','').strip()[:120]
            ot.numero_identificacion=request.form.get('numero_identificacion','').strip()[:120]
            ot.comentario_ingreso=request.form.get('comentario_ingreso','').strip()[:5000]
        if 'guia' in request.form: ot.guia=request.form.get('guia','').strip()[:80]
        if 'enviado_por' in request.form: ot.enviado_por=request.form.get('enviado_por','').strip()[:160]
        if 'revisado_faena_por' in request.form: ot.revisado_faena_por=request.form.get('revisado_faena_por','').strip()[:160]
        if 'observaciones_admin' in request.form: ot.observaciones_admin=request.form.get('observaciones_admin','').strip()
        db.session.commit(); audit('OT actualizada',ot.numero); flash('OT actualizada'); return redirect(url_for('ver_ot',ot_id=ot.id))
    if not ot.componentes_detalle:
        modelo=inferir_modelo_ot(ot)
        if modelo:
            cargar_despiece_ot(ot,modelo); db.session.commit()
    modelos=ModeloEquipo.query.filter_by(activo=True).order_by(ModeloEquipo.tipo,ModeloEquipo.marca,ModeloEquipo.modelo).all()
    pasos,condicion,q=seguimiento_ot(ot)
    clientes=Cliente.query.filter(db.or_(Cliente.activo.is_(True),Cliente.nombre==ot.cliente)).order_by(Cliente.nombre).all()
    return render_template('ot.html',ot=ot,modelos=modelos,clientes=clientes,pasos=pasos,condicion=condicion,cot_activa=q,logistica=estados_logisticos_ots([ot])[ot.id])


@app.route('/ot/<int:ot_id>/agregar-componentes', methods=['POST'])
@permiso_required('ingreso')
def agregar_componentes_ot(ot_id):
    """Recibe componentes del catálogo en una OT existente sin alterar diagnósticos."""
    ot=db.session.get(OT, ot_id) or abort(404)
    modelo=ot.modelo_equipo or inferir_modelo_ot(ot)
    if not modelo:
        flash('Primero debes vincular un modelo a esta OT.')
        return redirect(url_for('ver_ot', ot_id=ot.id))
    valores=request.form.getlist('componentes_nuevos')
    ids=set()
    for valor in valores:
        try: ids.add(int(valor))
        except (TypeError, ValueError): abort(400)
    if not ids:
        flash('Selecciona al menos un componente.')
        return redirect(url_for('ver_ot', ot_id=ot.id))
    permitidos={c.id:c for c in modelo.componentes if c.activo is not False}
    if not ids.issubset(permitidos): abort(400)
    agregados=0
    reactivados=0
    for cid in sorted(ids):
        cm=permitidos[cid]
        existente=next((c for c in ot.componentes_detalle if c.componente_modelo_id==cid), None)
        if existente:
            if (existente.condicion_ingreso or '').strip().casefold()!='recibido':
                existente.condicion_ingreso='Recibido'
                reactivados+=1
        else:
            db.session.add(OTComponente(ot_id=ot.id, componente_modelo_id=cm.id,
                nombre=cm.nombre, codigo=cm.codigo,
                categoria=cm.categoria or 'Componente reparable',
                condicion_ingreso='Recibido', material=cm.material_default))
            agregados+=1
    db.session.flush()
    ot.componente=', '.join(c.nombre for c in ot.componentes_detalle
        if (c.condicion_ingreso or '').strip().casefold()=='recibido')
    db.session.commit()
    audit('Componentes recibidos agregados a OT', f'{ot.numero}: {agregados} nuevos, {reactivados} actualizados')
    flash(f'Componentes recibidos actualizados: {agregados} nuevos y {reactivados} existentes.')
    return redirect(url_for('ver_ot', ot_id=ot.id))

@app.route('/ot/<int:ot_id>/vincular-componente', methods=['POST'])
@permiso_required('ingreso')
def vincular_componente_ot(ot_id):
    ot=db.session.get(OT,ot_id) or abort(404)
    c=db.session.get(OTComponente,int(request.form.get('componente_id') or 0)) or abort(404)
    if c.ot_id!=ot.id: abort(400)
    modelo_id=int(request.form.get('modelo_componente_id') or 0)
    modelo=db.session.get(ComponenteModelo,modelo_id) if modelo_id else None
    if modelo_id and (not modelo or not modelo.activo): abort(400)
    if OTReparacionSeleccionada.query.filter_by(ot_componente_id=c.id).first() or PlanActividad.query.filter_by(ot_componente_id=c.id).first():
        flash('Este componente ya tiene reparaciones seleccionadas o planificadas. Revise las asignaciones antes de cambiar el vínculo.')
        return redirect(url_for('ver_ot',ot_id=ot.id))
    c.componente_modelo_id=modelo.id if modelo else None
    db.session.commit(); audit('Vínculo de componente maestro',f'{ot.numero}: {c.nombre}')
    flash('Componente vinculado al maestro. Ahora seleccione sus reparaciones en Diagnóstico.')
    return redirect(url_for('ver_ot',ot_id=ot.id))

@app.route('/ot/<int:ot_id>/diagnostico', methods=['GET','POST'])
@permiso_required('diagnostico')
def diagnostico_ot(ot_id):
    ot=db.session.get(OT,ot_id) or abort(404)
    if request.method=='POST':
        comp_id=request.form.get('ot_componente_id')
        comp=db.session.get(OTComponente,int(comp_id)) if comp_id else None
        if not comp or comp.ot_id!=ot.id or (comp.condicion_ingreso or '').strip().casefold()!='recibido': flash('Solo puede registrar hallazgos de componentes efectivamente recibidos en esta OT.'); return redirect(url_for('diagnostico_ot',ot_id=ot.id))
        condicion=request.form.get('condicion','').strip()
        if not condicion:
            flash('Debes indicar la condición encontrada.'); return redirect(url_for('diagnostico_ot',ot_id=ot.id))
        nombre,mime,datos=preparar_foto(next((f for f in (request.files.get('foto_camara'),request.files.get('foto_archivo'),request.files.get('foto')) if f and f.filename), None))
        h=DiagnosticoHallazgo(ot_id=ot.id,ot_componente_id=comp.id if comp else None,zona=request.form.get('zona','').strip(),condicion=condicion,trabajo_recomendado=request.form.get('trabajo_recomendado','').strip(),observacion=request.form.get('observacion','').strip(),estado=request.form.get('estado','Pendiente').strip() or 'Pendiente',foto_nombre=nombre,foto_mime=mime,foto_datos=datos,creado_por=usuario_actual().nombre)
        db.session.add(h); db.session.flush()
        for archivo in request.files.getlist('fotos_adicionales'):
            n,m,d=preparar_foto(archivo)
            if d: db.session.add(DiagnosticoFoto(hallazgo_id=h.id,nombre=n,mime=m,datos=d))
        db.session.commit(); audit('Hallazgo diagnóstico creado',f'{ot.numero} / {comp.nombre if comp else "General"}')
        flash('Hallazgo agregado al diagnóstico.'); return redirect(url_for('diagnostico_ot',ot_id=ot.id))
    informe_estado=InformeSalidaEstado.query.filter_by(ot_id=ot.id).first()
    marcas_guardadas={m.hallazgo_id:json.loads(m.marcas_json or '[]') for m in DiagnosticoMarca.query.filter(DiagnosticoMarca.hallazgo_id.in_([h.id for h in ot.hallazgos])).all()} if ot.hallazgos else {}
    return render_template('diagnostico.html',ot=ot,componentes_recibidos=[c for c in ot.componentes_detalle if (c.condicion_ingreso or '').strip().casefold()=='recibido'],marcas_guardadas=marcas_guardadas)

@app.route('/diagnostico/hallazgo/<int:hid>/marcas',methods=['POST'])
@permiso_required('diagnostico')
def diagnostico_marcas(hid):
    h=db.session.get(DiagnosticoHallazgo,hid) or abort(404)
    if not h.foto_datos: return jsonify({'error':'Primero debe cargar una fotografía.'}),400
    payload=request.get_json(silent=True) or {}
    marcas=payload.get('marcas',[])
    if not isinstance(marcas,list) or len(marcas)>100: return jsonify({'error':'Marcas inválidas'}),400
    permitidos={'circle','arrow','square'}
    for m in marcas:
        if not isinstance(m,dict) or m.get('tipo') not in permitidos or m.get('color') not in ('#e53935','#e6a700','#1976d2') or not all(isinstance(m.get(k),(int,float)) and 0<=m[k]<=1 for k in ('x','y')):
            return jsonify({'error':'Marcas inválidas'}),400
    registro=DiagnosticoMarca.query.filter_by(hallazgo_id=hid).first()
    if not registro:
        registro=DiagnosticoMarca(hallazgo_id=hid);db.session.add(registro)
    registro.marcas_json=json.dumps(marcas);db.session.commit()
    audit('Anotaciones diagnóstico guardadas',f'{h.ot.numero} / Hallazgo {hid}')
    return jsonify({'ok':True})

@app.route('/diagnostico/hallazgo/<int:hid>/foto')
@login_required
def diagnostico_foto(hid):
    h=db.session.get(DiagnosticoHallazgo,hid) or abort(404)
    if not h.foto_datos: abort(404)
    return send_file(BytesIO(h.foto_datos),mimetype=h.foto_mime or 'image/jpeg',download_name=h.foto_nombre or f'hallazgo-{h.id}.jpg')

@app.route('/diagnostico/foto/<int:foto_id>')
@login_required
def diagnostico_foto_adicional(foto_id):
    foto=db.session.get(DiagnosticoFoto,foto_id) or abort(404)
    return send_file(BytesIO(foto.datos),mimetype=foto.mime or 'image/jpeg',download_name=foto.nombre or f'foto-{foto.id}.jpg')

@app.route('/diagnostico/foto/<int:foto_id>/marcas',methods=['POST'])
@permiso_required('diagnostico')
def diagnostico_foto_marcas(foto_id):
    foto=db.session.get(DiagnosticoFoto,foto_id) or abort(404)
    payload=request.get_json(silent=True) or {}
    marcas=payload.get('marcas',[])
    if not isinstance(marcas,list) or len(marcas)>100: return jsonify({'error':'Marcas inválidas'}),400
    for m in marcas:
        if not isinstance(m,dict) or m.get('tipo') not in ('circle','arrow','square') or m.get('color') not in ('#e53935','#e6a700','#1976d2') or not all(isinstance(m.get(k),(int,float)) and 0<=m[k]<=1 for k in ('x','y')): return jsonify({'error':'Marcas inválidas'}),400
    foto.marcas_json=json.dumps(marcas);db.session.commit()
    return jsonify({'ok':True})

@app.route('/diagnostico/foto/<int:foto_id>/eliminar',methods=['POST'])
@permiso_required('diagnostico')
def diagnostico_foto_eliminar(foto_id):
    foto=db.session.get(DiagnosticoFoto,foto_id) or abort(404)
    ot_id=foto.hallazgo.ot_id
    db.session.delete(foto);db.session.commit()
    flash('Fotografía eliminada.');return redirect(url_for('diagnostico_ot',ot_id=ot_id))

@app.route('/diagnostico/hallazgo/<int:hid>/editar',methods=['GET','POST'])
@permiso_required('diagnostico')
def diagnostico_editar(hid):
    h=db.session.get(DiagnosticoHallazgo,hid) or abort(404)
    ot=h.ot
    # V8.11: diagnóstico editable antes de la aprobación de cotización; permisos conservados.
    if request.method=='POST':
        comp_id=request.form.get('ot_componente_id')
        comp=db.session.get(OTComponente,int(comp_id)) if comp_id else None
        if not comp or comp.ot_id!=ot.id or (comp.condicion_ingreso or '').strip().casefold()!='recibido': abort(400)
        condicion=request.form.get('condicion','').strip()
        if not condicion:
            flash('Debes indicar la condición encontrada.'); return redirect(url_for('diagnostico_editar',hid=h.id))
        h.ot_componente_id=comp.id
        h.zona=request.form.get('zona','').strip(); h.condicion=condicion
        h.trabajo_recomendado=request.form.get('trabajo_recomendado','').strip()
        h.observacion=request.form.get('observacion','').strip()
        h.estado=request.form.get('estado','Pendiente').strip() or 'Pendiente'
        # Nuevas imágenes se agregan sin reemplazar ni borrar las existentes.
        for campo in ('foto_camara','foto_archivo','foto'):
            archivo=request.files.get(campo)
            if archivo and archivo.filename:
                n,m,d=preparar_foto(archivo)
                if not d:
                    flash('No se pudo procesar una fotografía. Use JPG, PNG o WEBP.')
                    return redirect(url_for('diagnostico_ot',ot_id=ot.id))
                if not h.foto_datos:
                    h.foto_nombre=n; h.foto_mime=m; h.foto_datos=d
                else:
                    db.session.add(DiagnosticoFoto(hallazgo_id=h.id,nombre=n,mime=m,datos=d))
        for archivo in request.files.getlist('fotos_adicionales'):
            if archivo and archivo.filename:
                n,m,d=preparar_foto(archivo)
                if not d:
                    flash('No se pudo procesar una fotografía adicional.')
                    return redirect(url_for('diagnostico_ot',ot_id=ot.id))
                db.session.add(DiagnosticoFoto(hallazgo_id=h.id,nombre=n,mime=m,datos=d))
        db.session.commit(); audit('Hallazgo diagnóstico editado',f'{ot.numero} / Hallazgo {h.id}')
        flash('Hallazgo actualizado.'); return redirect(url_for('diagnostico_ot',ot_id=ot.id))
    return render_template('diagnostico_editar.html',ot=ot,h=h,componentes_recibidos=[c for c in ot.componentes_detalle if (c.condicion_ingreso or '').strip().casefold()=='recibido'])

@app.route('/diagnostico/hallazgo/<int:hid>/eliminar',methods=['POST'])
@permiso_required('diagnostico')
def diagnostico_eliminar(hid):
    h=db.session.get(DiagnosticoHallazgo,hid) or abort(404); ot_id=h.ot_id; detalle=f'{h.ot.numero} / Hallazgo {h.id}'
    DiagnosticoMarca.query.filter_by(hallazgo_id=hid).delete()
    db.session.delete(h); db.session.commit(); audit('Hallazgo diagnóstico eliminado',detalle); flash('Hallazgo eliminado.')
    return redirect(url_for('diagnostico_ot',ot_id=ot_id))

@app.route('/ot/<int:ot_id>/diagnostico/pdf')
@permiso_required('diagnostico')
def diagnostico_pdf(ot_id):
    """V7.40: informe A4 por OT, agrupado por componentes efectivamente recibidos."""
    from html import escape
    from collections import defaultdict
    from reportlab.platypus import KeepTogether, CondPageBreak, HRFlowable
    from reportlab.lib.enums import TA_CENTER

    ot = db.session.get(OT, ot_id) or abort(404)
    # El diagnóstico puede emitirse antes de la aprobación comercial.
    azul = colors.HexColor('#183e60')
    texto = colors.HexColor('#2b4153')
    suave = colors.HexColor('#e9eff5')
    borde = colors.HexColor('#dce4eb')
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, rightMargin=34, leftMargin=34,
                            topMargin=49, bottomMargin=44,
                            title=f'Diagnóstico técnico {ot.numero}', author='INGEPRO División Maestranza')
    ancho = A4[0] - 68
    estilos = {
        'normal': ParagraphStyle('v740_normal', fontName='Helvetica', fontSize=8.3, leading=12, textColor=texto, spaceAfter=0),
        'peque': ParagraphStyle('v740_peque', fontName='Helvetica', fontSize=7.4, leading=10.5, textColor=texto),
        'etiqueta': ParagraphStyle('v740_etiqueta', fontName='Helvetica-Bold', fontSize=7.1, leading=10, textColor=azul),
        'titulo': ParagraphStyle('v740_titulo', fontName='Helvetica-Bold', fontSize=12, leading=15, textColor=azul),
        'hallazgo': ParagraphStyle('v740_hallazgo', fontName='Helvetica-Bold', fontSize=9.4, leading=13, textColor=azul),
        'blanco': ParagraphStyle('v740_blanco', fontName='Helvetica-Bold', fontSize=10, leading=13, textColor=colors.white),
        'pie_foto': ParagraphStyle('v740_piefoto', fontName='Helvetica', fontSize=7, leading=9, textColor=colors.HexColor('#65788b'), alignment=TA_CENTER),
    }
    def P(valor, estilo='normal'):
        return Paragraph(escape(str(valor if valor is not None else '-')).replace('\n','<br/>'), estilos[estilo])
    def seccion(nombre):
        return [Spacer(1, 12), P(nombre,'titulo'), Spacer(1, 7)]
    def tabla_estilo(t, fondo=None, pad=8):
        reglas=[('VALIGN',(0,0),(-1,-1),'TOP'),('LEFTPADDING',(0,0),(-1,-1),pad),
                ('RIGHTPADDING',(0,0),(-1,-1),pad),('TOPPADDING',(0,0),(-1,-1),pad),
                ('BOTTOMPADDING',(0,0),(-1,-1),pad)]
        if fondo: reglas.append(('BACKGROUND',(0,0),(-1,-1),fondo))
        t.setStyle(TableStyle(reglas))
        return t
    def foto_marcada(datos, marcas):
        try:
            im=PILImage.open(BytesIO(datos))
            im=ImageOps.exif_transpose(im).convert('RGB')
            if marcas:
                dibujo=ImageDraw.Draw(im)
                w,h=im.size
                for marca in marcas:
                    try:
                        x=int(float(marca.get('x',0))*w); y=int(float(marca.get('y',0))*h)
                        r=max(12,int(w*.055)); grosor=max(3,int(w*.006))
                        color=marca.get('color','#e03131')
                        if not re.fullmatch(r'#[0-9a-fA-F]{6}',str(color)): color='#e03131'
                        tipo=marca.get('tipo')
                        if tipo=='circle': dibujo.ellipse((x-r,y-r,x+r,y+r),outline=color,width=grosor)
                        elif tipo=='square': dibujo.rectangle((x-r,y-r,x+r,y+r),outline=color,width=grosor)
                        elif tipo=='arrow':
                            dibujo.line([(x-r,y+r),(x+r,y-r)],fill=color,width=grosor)
                            dibujo.line([(x+r,y-r),(x,y-r//2)],fill=color,width=grosor)
                            dibujo.line([(x+r,y-r),(x+r//2,y)],fill=color,width=grosor)
                    except (TypeError,ValueError,KeyError): continue
            # V7.73: limitar resolución exclusivamente en el PDF de diagnóstico.
            im.thumbnail((1000, 1000), PILImage.Resampling.LANCZOS)
            # Redondeo sutil aplicado sobre los píxeles de la fotografía.
            # Se conserva toda la imagen y su proporción; solo se suavizan las cuatro esquinas.
            radio=max(2, round(min(im.size)*0.012))
            mascara=PILImage.new('L',im.size,0)
            ImageDraw.Draw(mascara).rounded_rectangle((0,0,im.width-1,im.height-1),radius=radio,fill=255)
            # JPEG compacto con esquinas blancas para evitar PNG de gran tamaño.
            fondo=PILImage.new('RGB',im.size,'white')
            fondo.paste(im,(0,0),mascara)
            salida=BytesIO(); fondo.save(salida,format='JPEG',quality=60,optimize=True)
            return salida.getvalue(),im.size
        except Exception: return None,None
    def imagen_con_pie(datos,marcas,numero):
        datos_procesados,tamano=foto_marcada(datos,marcas)
        if not datos_procesados: return None
        w,h=tamano
        # La fotografía ocupa como máximo el ancho útil de su columna,
        # sin recortar, deformar ni alterar su relación ancho/alto.
        columna_foto=ancho*.45
        limite_ancho=columna_foto-14
        limite_alto=210
        escala=min(limite_ancho/w,limite_alto/h)
        img=Image(BytesIO(datos_procesados),width=w*escala,height=h*escala)
        img.hAlign='CENTER'
        pie=P(f'Figura {numero:02d} · Registro fotográfico','pie_foto')
        # Celda interna de ancho completo: centra fotos verticales y horizontales.
        centrado=Table([[img],[pie]],colWidths=[columna_foto-7])
        centrado.setStyle(TableStyle([
            ('ALIGN',(0,0),(-1,-1),'CENTER'),
            ('VALIGN',(0,0),(-1,-1),'TOP'),
            ('LEFTPADDING',(0,0),(-1,-1),0),('RIGHTPADDING',(0,0),(-1,-1),0),
            ('TOPPADDING',(0,0),(-1,-1),0),('BOTTOMPADDING',(0,0),(0,0),5),
            ('BOTTOMPADDING',(0,1),(0,1),0)
        ]))
        return centrado
    def pie_pagina(canvas, documento):
        canvas.saveState(); w,h=A4
        canvas.setStrokeColor(borde);canvas.line(34,35,w-34,35)
        canvas.setFont('Helvetica',7);canvas.setFillColor(colors.HexColor('#738395'))
        canvas.drawString(34,24,'INGEPRO · DIVISIÓN MAESTRANZA · Documento técnico')
        canvas.drawRightString(w-34,24,f'OT {ot.numero} · Página {documento.page}')
        if documento.page>1:
            canvas.setFont('Helvetica-Bold',8);canvas.setFillColor(azul)
            canvas.drawString(34,h-29,'INGEPRO  |  INFORME DE DIAGNÓSTICO TÉCNICO')
            canvas.setStrokeColor(azul);canvas.line(34,h-35,w-34,h-35)
        canvas.restoreState()

    story=[]
    logo_path=os.path.join(app.root_path,'static','img','logo-ingepro.png')
    if os.path.exists(logo_path):
        try:
            with PILImage.open(logo_path) as im: lw,lh=im.size
            factor=min(138/lw,53/lh)
            logo=Image(logo_path,width=lw*factor,height=lh*factor)
        except Exception: logo=P('INGEPRO','titulo')
    else: logo=P('INGEPRO','titulo')
    cabecera=Table([[logo,Paragraph('<b>INFORME DE DIAGNÓSTICO TÉCNICO</b><br/>'+
                     escape(ot.numero)+' · Rev. 00<br/>'+datetime.now().strftime('%d/%m/%Y'),
                     ParagraphStyle('v740_head',fontName='Helvetica',fontSize=9,leading=14,textColor=azul,alignment=TA_RIGHT))]],
                   colWidths=[ancho*.33,ancho*.67])
    cabecera.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'MIDDLE'),('BOTTOMPADDING',(0,0),(-1,-1),12),
                                  ('LINEBELOW',(0,0),(-1,-1),3,azul)]))
    story.extend([cabecera,Spacer(1,13)])
    recibidos=[c for c in ot.componentes_detalle if (c.condicion_ingreso or '').strip().casefold()=='recibido']
    ids_recibidos={c.id for c in recibidos}
    hallazgos=[h for h in ot.hallazgos if h.ot_componente_id in ids_recibidos]
    agrupados=defaultdict(list)
    for h in hallazgos: agrupados[h.ot_componente_id].append(h)
    story.extend(seccion('01. Antecedentes generales'))
    campos=[('Cliente',ot.cliente),('OT INGEPRO',ot.numero),('Equipo',ot.equipo),
            ('Serie / Tag',ot.serie or '-'),('Guía de ingreso',ot.guia or '-'),
            ('Componentes recibidos',str(len(recibidos))),('Hallazgos registrados',str(len(hallazgos))),
            ('Fecha de emisión',datetime.now().strftime('%d/%m/%Y'))]
    celdas=[]
    for i in range(0,len(campos),2):
        fila=[]
        for etiqueta,valor in campos[i:i+2]:
            fila.append([P(etiqueta,'etiqueta'),Spacer(1,3),P(valor,'normal')])
        celdas.append(fila)
    meta=Table(celdas,colWidths=[ancho/2]*2,cornerRadii=[9,9,9,9]);tabla_estilo(meta,colors.HexColor('#f0f4f8'),9)
    story.append(meta)
    story.extend(seccion('02. Objetivo del diagnóstico'))
    story.append(P('Comparar los hallazgos del diagnóstico de ingreso con los trabajos realizados y su evidencia fotográfica de salida.'))
    if ot.diagnostico:
        story.extend(seccion('Resumen general registrado en OT'))
        story.append(P(ot.diagnostico))
    story.extend(seccion('03. Diagnóstico por componente'))
    if not recibidos: story.append(P('No existen componentes registrados como recibidos en esta OT.'))
    contador_fotos=0
    for indice,comp in enumerate(recibidos,1):
        lista=agrupados.get(comp.id,[])
        encabezado=Table([[P(f'COMPONENTE {indice:02d} · {comp.nombre.upper()}','blanco')],
                           [Paragraph(escape(f'Código: {comp.codigo or "-"}  ·  {len(lista)} hallazgo(s)'),
                            ParagraphStyle(f'v740_comp_{indice}',fontName='Helvetica',fontSize=7.5,leading=11,textColor=colors.HexColor('#d6e4ee')))]],
                         colWidths=[ancho],cornerRadii=[7,7,7,7])
        tabla_estilo(encabezado,azul,7)
        story.extend([CondPageBreak(100),Spacer(1,10),encabezado,Spacer(1,8)])
        if not lista:
            story.append(P('Componente recibido sin hallazgos registrados.'))
            continue
        for numero,hallazgo in enumerate(lista,1):
            fotos=[]
            if hallazgo.foto_datos:
                registro=DiagnosticoMarca.query.filter_by(hallazgo_id=hallazgo.id).first()
                try: marcas=json.loads(registro.marcas_json or '[]') if registro else []
                except (ValueError,TypeError): marcas=[]
                fotos.append((hallazgo.foto_datos,marcas))
            for foto in hallazgo.fotos_adicionales:
                try: marcas=json.loads(foto.marcas_json or '[]')
                except (ValueError,TypeError): marcas=[]
                fotos.append((foto.datos,marcas))
            comentario=[P('CONDICIÓN ENCONTRADA','etiqueta'),Spacer(1,3),P(hallazgo.condicion),Spacer(1,8),
                        HRFlowable(width='100%',thickness=.5,color=colors.HexColor('#cad8e4')),Spacer(1,7),
                        P('TRABAJO RECOMENDADO','etiqueta'),Spacer(1,3),P(hallazgo.trabajo_recomendado or '-'),Spacer(1,8),
                        HRFlowable(width='100%',thickness=.5,color=colors.HexColor('#cad8e4')),Spacer(1,7),
                        P('COMENTARIO TÉCNICO','etiqueta'),Spacer(1,3),P(hallazgo.observacion or '-')]
            panel=Table([[comentario]],colWidths=[ancho*.55-16],cornerRadii=[9,9,9,9]);tabla_estilo(panel,suave,9)
            titulo=P(f'Hallazgo {numero:02d} · {hallazgo.zona or "Inspección técnica"}','hallazgo')
            if not fotos:
                izquierda=[P('Sin fotografía registrada','peque')]
                fila=Table([[izquierda,panel]],colWidths=[ancho*.45,ancho*.55])
                fila.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'TOP'),('LEFTPADDING',(0,0),(-1,-1),0),('RIGHTPADDING',(0,0),(-1,-1),7)]))
                story.append(KeepTogether([titulo,Spacer(1,6),fila,Spacer(1,12)]))
            else:
                for foto_indice,(datos,marcas) in enumerate(fotos):
                    contador_fotos+=1
                    izquierda=imagen_con_pie(datos,marcas,contador_fotos) or P('Fotografía no disponible','peque')
                    derecha=panel if foto_indice==0 else P(f'Continuación del hallazgo {numero:02d} · Evidencia fotográfica adicional','peque')
                    fila=Table([[izquierda,derecha]],colWidths=[ancho*.45,ancho*.55])
                    fila.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'TOP'),('LEFTPADDING',(0,0),(-1,-1),0),
                                              ('RIGHTPADDING',(0,0),(-1,-1),7),('TOPPADDING',(0,0),(-1,-1),4),
                                              ('BOTTOMPADDING',(0,0),(-1,-1),4)]))
                    bloque=[titulo if foto_indice==0 else P(f'Hallazgo {numero:02d} · Fotografía adicional','hallazgo'),Spacer(1,6),fila,Spacer(1,10)]
                    # Mantener fotografía y comentario juntos en la misma página.
                    story.append(KeepTogether(bloque))
    story.extend(seccion('04. Resumen consolidado del diagnóstico'))
    resumen=[[P('COMPONENTE','etiqueta'),P('HALLAZGOS','etiqueta'),P('ESTADO','etiqueta')]]
    for c in recibidos:
        hs=agrupados.get(c.id,[])
        resumen.append([P(c.nombre,'peque'),P(str(len(hs)),'peque'),P(', '.join(sorted({h.estado or 'Pendiente' for h in hs})) if hs else 'Sin hallazgos','peque')])
    t=Table(resumen,colWidths=[ancho*.48,ancho*.18,ancho*.34],repeatRows=1,cornerRadii=[7,7,7,7]);tabla_estilo(t,None,7)
    t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),suave),('LINEBELOW',(0,0),(-1,-1),.5,borde)]));story.append(t)
    story.extend(seccion('05. Conclusión general de la OT'))
    # La conclusión se toma de la OT, no se inventa una evaluación automática.
    conclusion=ot.diagnostico or 'Conclusión general pendiente de registro por el área técnica.'
    t=Table([[[P('EVALUACIÓN TÉCNICA CONSOLIDADA','etiqueta'),Spacer(1,5),P(conclusion)]]],
            colWidths=[ancho],cornerRadii=[9,9,9,9]);tabla_estilo(t,suave,10);story.append(t)
    story.extend(seccion('06. Responsables del informe'))
    # Autor registrado en el primer hallazgo del diagnóstico; no usar al usuario que descarga el PDF.
    autores=sorted((h for h in hallazgos if (h.creado_por or '').strip()),
                   key=lambda h: (h.creado or datetime.max, h.id))
    elaborado_por=autores[0].creado_por.strip() if autores else 'Sin autor registrado'
    firmas=Table([[[P('ELABORADO POR','etiqueta'),Spacer(1,8),P(elaborado_por,'normal'),
                     Spacer(1,19),HRFlowable(width='95%',thickness=.6,color=borde),
                     Spacer(1,5),P('Firma / Fecha','peque')],
                   [P('RESPONSABLE TÉCNICO','etiqueta'),Spacer(1,8),P('JAVIER ZURITA ARAYA','normal'),
                     P('Ingeniero Mecánico','peque'),Spacer(1,9),HRFlowable(width='95%',thickness=.6,color=borde),
                     Spacer(1,5),P('Firma / Fecha','peque')]]],
                 colWidths=[ancho/2]*2,cornerRadii=[9,9,9,9]);tabla_estilo(firmas,colors.HexColor('#f0f4f8'),10)
    story.append(firmas)
    story.extend([Spacer(1,12),P('Este informe documenta las condiciones observadas durante el diagnóstico. Las reparaciones están sujetas a evaluación técnica, aprobación del alcance y condiciones contractuales aplicables.','peque')])
    doc.build(story,onFirstPage=pie_pagina,onLaterPages=pie_pagina)
    buf.seek(0)
    audit('PDF diagnóstico generado',ot.numero)
    return send_file(buf,mimetype='application/pdf',as_attachment=True,download_name=f'Diagnostico-{ot.numero}.pdf')

def salida_control_valido(h):
    """Solo controles nuevos con evidencia, medición y conformidad documentada."""
    return bool(h.foto_datos and (h.condicion or '').strip() and
                (h.trabajo_recomendado or '').startswith('CONTROL DIMENSIONAL\n') and
                h.estado == 'Conforme')

def salida_componente_liberado(ot, componente_id):
    controles=[h for h in ot.salidas if h.ot_componente_id==componente_id]
    return bool(controles) and all(salida_control_valido(h) for h in controles)

def salida_medidas_form(form):
    campos=['nominal','minimo','maximo','real']
    if not all((form.get(k) or '').strip() for k in campos):
        return None, 'Complete las cuatro medidas en milímetros.'
    try: v={k:float(form[k].replace(',','.')) for k in campos}
    except ValueError: return None, 'Las medidas deben ser numéricas.'
    if not all(math.isfinite(n) for n in v.values()) or v['minimo']>v['maximo']:
        return None, 'Revise los límites de tolerancia.'
    estado='Conforme' if v['minimo']<=v['real']<=v['maximo'] else 'No conforme'
    texto=('CONTROL DIMENSIONAL\nMedida nominal: {nominal:g} mm\n'
           'Límite mínimo: {minimo:g} mm\nLímite máximo: {maximo:g} mm\n'
           'Medida real: {real:g} mm').format(**v)
    return (texto,estado),None

def salida_aprobada(ot):
    vigente=(Cotizacion.query.filter(Cotizacion.ot_id==ot.id, Cotizacion.estado!='Anulada')
             .order_by(Cotizacion.id.desc()).first())
    return bool(vigente and (vigente.estado or '').strip().casefold()=='aprobada')

def salida_diagnosticos(ot):
    from collections import defaultdict
    grupos=defaultdict(list)
    for h in ot.hallazgos:
        if h.ot_componente_id: grupos[h.ot_componente_id].append(h)
    return grupos

def preparar_foto_salida(upload):
    """Comprime fotografías nuevas solo del Informe de Salida.

    No modifica el procesamiento de imágenes del Diagnóstico Técnico.
    """
    if not upload or not upload.filename:
        return None, None, None
    try:
        with PILImage.open(upload.stream) as original:
            imagen = ImageOps.exif_transpose(original).convert('RGB')
            imagen.thumbnail((1400, 1400), PILImage.Resampling.LANCZOS)
            salida = BytesIO()
            imagen.save(salida, format='JPEG', quality=76, optimize=True)
        return upload.filename[:180], 'image/jpeg', salida.getvalue()
    except Exception:
        return None, None, None

@app.route('/ot/<int:ot_id>/informe-salida/estado', methods=['POST'])
@permiso_required('diagnostico')
def salida_estado_guardar(ot_id):
    ot=db.session.get(OT,ot_id) or abort(404)
    if not salida_aprobada(ot):
        flash('El informe de salida requiere cotización vigente aprobada.')
        return redirect(url_for('ver_ot',ot_id=ot.id))
    accion=(request.form.get('accion') or '').strip()
    if accion not in ('guardar','terminar','editar'):
        abort(400)
    registro=InformeSalidaEstado.query.filter_by(ot_id=ot.id).first()
    if not registro:
        registro=InformeSalidaEstado(ot_id=ot.id)
        db.session.add(registro)
    if accion=='terminar':
        if not any((h.trabajo_recomendado or '').strip() for h in ot.salidas):
            flash('Registre al menos un trabajo realizado antes de terminar el informe.')
            return redirect(url_for('salida_ot',ot_id=ot.id))
        registro.estado='Terminado'
        mensaje='Informe marcado como terminado. Puede editarlo posteriormente.'
    elif accion=='editar':
        registro.estado='En preparación'
        mensaje='Informe habilitado para edición.'
    else:
        # Guardar el estado sin marcar el informe como terminado.
        if registro.estado!='Terminado': registro.estado='En preparación'
        mensaje='Estado del informe guardado.'
    registro.actualizado=datetime.utcnow()
    registro.actualizado_por=usuario_actual().nombre
    db.session.commit()
    audit('Estado informe de salida',f'{ot.numero} / {registro.estado}')
    flash(mensaje)
    return redirect(url_for('salida_ot',ot_id=ot.id))

@app.route('/ot/<int:ot_id>/informe-salida', methods=['GET','POST'])
@permiso_required('diagnostico')
def salida_ot(ot_id):
    ot=db.session.get(OT,ot_id) or abort(404)
    if not salida_aprobada(ot):
        flash('El informe de salida requiere cotización vigente aprobada.')
        return redirect(url_for('ver_ot',ot_id=ot.id))
    if request.method=='POST':
        comp_id=request.form.get('ot_componente_id')
        comp=db.session.get(OTComponente,int(comp_id)) if comp_id and comp_id.isdigit() else None
        if not comp or comp.ot_id!=ot.id or (comp.condicion_ingreso or '').strip().casefold()!='recibido':
            flash('Seleccione un componente recibido de esta OT.'); return redirect(url_for('salida_ot',ot_id=ot.id))
        comentario=request.form.get('trabajo_recomendado','').strip()
        if not comentario:
            flash('Ingrese el trabajo realizado.'); return redirect(url_for('salida_ot',ot_id=ot.id))
        archivo=next((f for f in (request.files.get('foto_camara'),request.files.get('foto_archivo'),request.files.get('foto')) if f and f.filename),None)
        nombre,mime,datos=preparar_foto_salida(archivo)
        h=SalidaHallazgo(ot_id=ot.id,ot_componente_id=comp.id,zona=request.form.get('zona','').strip(),
            condicion=request.form.get('condicion','').strip() or 'Ver diagnóstico de ingreso',
            trabajo_recomendado=comentario,observacion=request.form.get('observacion','').strip(),
            estado='En preparación',foto_nombre=nombre,foto_mime=mime,foto_datos=datos,
            creado_por=usuario_actual().nombre)
        db.session.add(h);db.session.flush()
        for f in request.files.getlist('fotos_adicionales'):
            n,m,d=preparar_foto_salida(f)
            if d: db.session.add(SalidaFoto(hallazgo_id=h.id,nombre=n,mime=m,datos=d))
        db.session.commit();audit('Informe de salida guardado',f'{ot.numero} / {comp.nombre}')
        flash('Trabajo realizado guardado. Puede seguir completando el informe.')
        return redirect(url_for('salida_ot',ot_id=ot.id))
    informe_estado=InformeSalidaEstado.query.filter_by(ot_id=ot.id).first()
    marcas_guardadas={m.hallazgo_id:json.loads(m.marcas_json or '[]') for m in SalidaMarca.query.filter(SalidaMarca.hallazgo_id.in_([h.id for h in ot.salidas])).all()} if ot.salidas else {}
    return render_template('informe_salida.html',ot=ot,componentes_recibidos=[c for c in ot.componentes_detalle if (c.condicion_ingreso or '').strip().casefold()=='recibido'],marcas_guardadas=marcas_guardadas,diagnosticos=salida_diagnosticos(ot),informe_estado=(informe_estado.estado if informe_estado else ('En preparación' if ot.salidas else 'Pendiente')))

@app.route('/informe-salida/hallazgo/<int:hid>/marcas',methods=['POST'])
@permiso_required('diagnostico')
def salida_marcas(hid):
    h=db.session.get(SalidaHallazgo,hid) or abort(404)
    if not h.foto_datos: return jsonify({'error':'Primero debe cargar una fotografía.'}),400
    payload=request.get_json(silent=True) or {}
    marcas=payload.get('marcas',[])
    if not isinstance(marcas,list) or len(marcas)>100: return jsonify({'error':'Marcas inválidas'}),400
    permitidos={'circle','arrow','square'}
    for m in marcas:
        if not isinstance(m,dict) or m.get('tipo') not in permitidos or m.get('color') not in ('#e53935','#e6a700','#1976d2') or not all(isinstance(m.get(k),(int,float)) and 0<=m[k]<=1 for k in ('x','y')):
            return jsonify({'error':'Marcas inválidas'}),400
    registro=SalidaMarca.query.filter_by(hallazgo_id=hid).first()
    if not registro:
        registro=SalidaMarca(hallazgo_id=hid);db.session.add(registro)
    registro.marcas_json=json.dumps(marcas);db.session.commit()
    audit('Anotaciones informe de salida guardadas',f'{h.ot.numero} / Hallazgo {hid}')
    return jsonify({'ok':True})

@app.route('/informe-salida/hallazgo/<int:hid>/foto')
@login_required
def salida_foto(hid):
    h=db.session.get(SalidaHallazgo,hid) or abort(404)
    if not h.foto_datos: abort(404)
    return send_file(BytesIO(h.foto_datos),mimetype=h.foto_mime or 'image/jpeg',download_name=h.foto_nombre or f'hallazgo-{h.id}.jpg')

@app.route('/informe-salida/foto/<int:foto_id>')
@login_required
def salida_foto_adicional(foto_id):
    foto=db.session.get(SalidaFoto,foto_id) or abort(404)
    return send_file(BytesIO(foto.datos),mimetype=foto.mime or 'image/jpeg',download_name=foto.nombre or f'foto-{foto.id}.jpg')

@app.route('/informe-salida/foto/<int:foto_id>/marcas',methods=['POST'])
@permiso_required('diagnostico')
def salida_foto_marcas(foto_id):
    foto=db.session.get(SalidaFoto,foto_id) or abort(404)
    payload=request.get_json(silent=True) or {}
    marcas=payload.get('marcas',[])
    if not isinstance(marcas,list) or len(marcas)>100: return jsonify({'error':'Marcas inválidas'}),400
    for m in marcas:
        if not isinstance(m,dict) or m.get('tipo') not in ('circle','arrow','square') or m.get('color') not in ('#e53935','#e6a700','#1976d2') or not all(isinstance(m.get(k),(int,float)) and 0<=m[k]<=1 for k in ('x','y')): return jsonify({'error':'Marcas inválidas'}),400
    foto.marcas_json=json.dumps(marcas);db.session.commit()
    return jsonify({'ok':True})

@app.route('/informe-salida/foto/<int:foto_id>/eliminar',methods=['POST'])
@permiso_required('diagnostico')
def salida_foto_eliminar(foto_id):
    foto=db.session.get(SalidaFoto,foto_id) or abort(404)
    ot_id=foto.hallazgo.ot_id
    db.session.delete(foto);db.session.commit()
    flash('Fotografía eliminada.');return redirect(url_for('salida_ot',ot_id=ot_id))

@app.route('/informe-salida/hallazgo/<int:hid>/editar',methods=['GET','POST'])
@permiso_required('diagnostico')
def salida_editar(hid):
    h=db.session.get(SalidaHallazgo,hid) or abort(404)
    ot=h.ot
    if request.method=='POST':
        comp_id=request.form.get('ot_componente_id')
        comp=db.session.get(OTComponente,int(comp_id)) if comp_id else None
        if not comp or comp.ot_id!=ot.id or (comp.condicion_ingreso or '').strip().casefold()!='recibido': abort(400)
        comentario=request.form.get('trabajo_recomendado','').strip()
        if not comentario:
            flash('Ingrese el trabajo realizado.');return redirect(url_for('salida_ot',ot_id=ot.id))
        h.ot_componente_id=comp.id
        h.zona=request.form.get('zona','').strip()
        h.condicion=request.form.get('condicion','').strip() or 'Ver diagnóstico de ingreso'
        h.trabajo_recomendado=comentario
        h.observacion=request.form.get('observacion','').strip()
        if request.files.get('foto') and request.files['foto'].filename:
            nombre,mime,datos=preparar_foto_salida(request.files.get('foto'))
            if datos: h.foto_nombre=nombre; h.foto_mime=mime; h.foto_datos=datos
        # V7.85: cámara de tablet añade evidencia sin borrar la foto principal.
        foto_camara=request.files.get('foto_camara')
        if foto_camara and foto_camara.filename:
            n,m,d=preparar_foto_salida(foto_camara)
            if d: db.session.add(SalidaFoto(hallazgo_id=h.id,nombre=n,mime=m,datos=d))
        for archivo in request.files.getlist('fotos_adicionales'):
            n,m,d=preparar_foto_salida(archivo)
            if d: db.session.add(SalidaFoto(hallazgo_id=h.id,nombre=n,mime=m,datos=d))
        db.session.commit(); audit('Hallazgo informe de salida editado',f'{ot.numero} / Hallazgo {h.id}')
        flash('Hallazgo actualizado.'); return redirect(url_for('salida_ot',ot_id=ot.id))
    return render_template('salida_editar.html',ot=ot,h=h)

@app.route('/informe-salida/hallazgo/<int:hid>/eliminar',methods=['POST'])
@permiso_required('diagnostico')
def salida_eliminar(hid):
    h=db.session.get(SalidaHallazgo,hid) or abort(404); ot_id=h.ot_id; detalle=f'{h.ot.numero} / Hallazgo {h.id}'
    SalidaMarca.query.filter_by(hallazgo_id=hid).delete()
    db.session.delete(h); db.session.commit(); audit('Hallazgo informe de salida eliminado',detalle); flash('Hallazgo eliminado.')
    return redirect(url_for('salida_ot',ot_id=ot_id))

@app.route('/ot/<int:ot_id>/informe-salida/pdf')
@permiso_required('diagnostico')
def salida_pdf(ot_id):
    """V7.40: informe A4 por OT, agrupado por componentes efectivamente recibidos."""
    from html import escape
    from collections import defaultdict
    from reportlab.platypus import KeepTogether, CondPageBreak, HRFlowable
    from reportlab.lib.enums import TA_CENTER

    ot = db.session.get(OT, ot_id) or abort(404)
    if not salida_aprobada(ot):
        flash('El informe de salida requiere cotización vigente aprobada.')
        return redirect(url_for('ver_ot',ot_id=ot.id))
    azul = colors.HexColor('#155e59')
    texto = colors.HexColor('#2b4153')
    suave = colors.HexColor('#e6f2ee')
    borde = colors.HexColor('#d0e3dd')
    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, rightMargin=34, leftMargin=34,
                            topMargin=49, bottomMargin=44,
                            title=f'Informe técnico de salida {ot.numero}', author='INGEPRO División Maestranza')
    ancho = A4[0] - 68
    estilos = {
        'normal': ParagraphStyle('v740_normal', fontName='Helvetica', fontSize=8.3, leading=12, textColor=texto, spaceAfter=0),
        'peque': ParagraphStyle('v740_peque', fontName='Helvetica', fontSize=7.4, leading=10.5, textColor=texto),
        'etiqueta': ParagraphStyle('v740_etiqueta', fontName='Helvetica-Bold', fontSize=7.1, leading=10, textColor=azul),
        'titulo': ParagraphStyle('v740_titulo', fontName='Helvetica-Bold', fontSize=12, leading=15, textColor=azul),
        'hallazgo': ParagraphStyle('v740_hallazgo', fontName='Helvetica-Bold', fontSize=9.4, leading=13, textColor=azul),
        'blanco': ParagraphStyle('v740_blanco', fontName='Helvetica-Bold', fontSize=10, leading=13, textColor=colors.white),
        'pie_foto': ParagraphStyle('v740_piefoto', fontName='Helvetica', fontSize=7, leading=9, textColor=colors.HexColor('#65788b'), alignment=TA_CENTER),
    }
    def P(valor, estilo='normal'):
        return Paragraph(escape(str(valor if valor is not None else '-')).replace('\n','<br/>'), estilos[estilo])
    def seccion(nombre):
        return [Spacer(1, 12), P(nombre,'titulo'), Spacer(1, 7)]
    def tabla_estilo(t, fondo=None, pad=8):
        reglas=[('VALIGN',(0,0),(-1,-1),'TOP'),('LEFTPADDING',(0,0),(-1,-1),pad),
                ('RIGHTPADDING',(0,0),(-1,-1),pad),('TOPPADDING',(0,0),(-1,-1),pad),
                ('BOTTOMPADDING',(0,0),(-1,-1),pad)]
        if fondo: reglas.append(('BACKGROUND',(0,0),(-1,-1),fondo))
        t.setStyle(TableStyle(reglas))
        return t
    def foto_marcada(datos, marcas):
        """Optimiza exclusivamente la copia usada en el PDF; no altera fotos guardadas."""
        try:
            im=PILImage.open(BytesIO(datos))
            im=ImageOps.exif_transpose(im).convert('RGB')
            # El ancho impreso por columna es reducido: 1100 px conserva detalle
            # suficiente para el informe sin incrustar fotografías originales enormes.
            im.thumbnail((1100, 1100), PILImage.Resampling.LANCZOS)
            if marcas:
                dibujo=ImageDraw.Draw(im)
                w,h=im.size
                for marca in marcas:
                    try:
                        x=int(float(marca.get('x',0))*w); y=int(float(marca.get('y',0))*h)
                        r=max(12,int(w*.055)); grosor=max(3,int(w*.006))
                        color=marca.get('color','#e03131')
                        if not re.fullmatch(r'#[0-9a-fA-F]{6}',str(color)): color='#e03131'
                        tipo=marca.get('tipo')
                        if tipo=='circle': dibujo.ellipse((x-r,y-r,x+r,y+r),outline=color,width=grosor)
                        elif tipo=='square': dibujo.rectangle((x-r,y-r,x+r,y+r),outline=color,width=grosor)
                        elif tipo=='arrow':
                            dibujo.line([(x-r,y+r),(x+r,y-r)],fill=color,width=grosor)
                            dibujo.line([(x+r,y-r),(x,y-r//2)],fill=color,width=grosor)
                            dibujo.line([(x+r,y-r),(x+r//2,y)],fill=color,width=grosor)
                    except (TypeError,ValueError,KeyError): continue
            # Esquinas redondeadas sobre fondo blanco; JPEG comprimido en lugar de PNG.
            radio=max(2,round(min(im.size)*0.012))
            mascara=PILImage.new('L',im.size,0)
            ImageDraw.Draw(mascara).rounded_rectangle((0,0,im.width-1,im.height-1),radius=radio,fill=255)
            fondo=PILImage.new('RGB',im.size,'white')
            fondo.paste(im,(0,0),mascara)
            salida=BytesIO()
            fondo.save(salida,format='JPEG',quality=68,optimize=True,progressive=True)
            return salida.getvalue(),im.size
        except Exception: return None,None
    def imagen_con_pie(datos,marcas,numero):
        datos_procesados,tamano=foto_marcada(datos,marcas)
        if not datos_procesados: return None
        w,h=tamano
        # La fotografía ocupa como máximo el ancho útil de su columna,
        # sin recortar, deformar ni alterar su relación ancho/alto.
        columna_foto=ancho*.45
        limite_ancho=columna_foto-14
        limite_alto=210
        escala=min(limite_ancho/w,limite_alto/h)
        img=Image(BytesIO(datos_procesados),width=w*escala,height=h*escala)
        img.hAlign='CENTER'
        pie=P(f'Figura {numero:02d} · Registro fotográfico','pie_foto')
        # Celda interna de ancho completo: centra fotos verticales y horizontales.
        centrado=Table([[img],[pie]],colWidths=[columna_foto-7])
        centrado.setStyle(TableStyle([
            ('ALIGN',(0,0),(-1,-1),'CENTER'),
            ('VALIGN',(0,0),(-1,-1),'TOP'),
            ('LEFTPADDING',(0,0),(-1,-1),0),('RIGHTPADDING',(0,0),(-1,-1),0),
            ('TOPPADDING',(0,0),(-1,-1),0),('BOTTOMPADDING',(0,0),(0,0),5),
            ('BOTTOMPADDING',(0,1),(0,1),0)
        ]))
        return centrado
    def pie_pagina(canvas, documento):
        canvas.saveState(); w,h=A4
        canvas.setStrokeColor(borde);canvas.line(34,35,w-34,35)
        canvas.setFont('Helvetica',7);canvas.setFillColor(colors.HexColor('#738395'))
        canvas.drawString(34,24,'INGEPRO · DIVISIÓN MAESTRANZA · Documento técnico')
        canvas.drawRightString(w-34,24,f'OT {ot.numero} · Página {documento.page}')
        if documento.page>1:
            canvas.setFont('Helvetica-Bold',8);canvas.setFillColor(azul)
            canvas.drawString(34,h-29,'INGEPRO  |  INFORME TÉCNICO DE SALIDA')
            canvas.setStrokeColor(azul);canvas.line(34,h-35,w-34,h-35)
        canvas.restoreState()

    story=[]
    logo_path=os.path.join(app.root_path,'static','img','logo-ingepro.png')
    if os.path.exists(logo_path):
        try:
            with PILImage.open(logo_path) as im: lw,lh=im.size
            factor=min(138/lw,53/lh)
            logo=Image(logo_path,width=lw*factor,height=lh*factor)
        except Exception: logo=P('INGEPRO','titulo')
    else: logo=P('INGEPRO','titulo')
    cabecera=Table([[logo,Paragraph('<b>INFORME TÉCNICO DE SALIDA</b><br/>'+
                     escape(ot.numero)+' · Rev. 00<br/>'+datetime.now().strftime('%d/%m/%Y'),
                     ParagraphStyle('v740_head',fontName='Helvetica',fontSize=9,leading=14,textColor=azul,alignment=TA_RIGHT))]],
                   colWidths=[ancho*.33,ancho*.67])
    cabecera.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'MIDDLE'),('BOTTOMPADDING',(0,0),(-1,-1),12),
                                  ('LINEBELOW',(0,0),(-1,-1),3,azul)]))
    story.extend([cabecera,Spacer(1,13)])
    recibidos=[c for c in ot.componentes_detalle if (c.condicion_ingreso or '').strip().casefold()=='recibido']
    ids_recibidos={c.id for c in recibidos}
    # V7.88: la fuente del informe comparativo es el DIAGNÓSTICO original.
    # Las reparaciones pueden estar pendientes, pero los hallazgos siempre se imprimen.
    hallazgos=[h for h in ot.hallazgos if h.ot_componente_id in ids_recibidos]
    agrupados=defaultdict(list)
    for h in hallazgos: agrupados[h.ot_componente_id].append(h)
    salidas_por_componente=defaultdict(list)
    for h in ot.salidas:
        if h.ot_componente_id in ids_recibidos:
            salidas_por_componente[h.ot_componente_id].append(h)
    marcas_diagnostico={m.hallazgo_id:m.marcas_json for m in DiagnosticoMarca.query.filter(
        DiagnosticoMarca.hallazgo_id.in_([h.id for h in hallazgos])).all()} if hallazgos else {}
    def leer_marcas(valor):
        try: return json.loads(valor or '[]')
        except (ValueError,TypeError): return []

    story.extend(seccion('01. Antecedentes generales'))
    campos=[('Cliente',ot.cliente),('OT INGEPRO',ot.numero),('Equipo',ot.equipo),
            ('Serie / Tag',ot.serie or '-'),('Guía de ingreso',ot.guia or '-'),
            ('Componentes recibidos',str(len(recibidos))),('Hallazgos registrados',str(len(hallazgos))),
            ('Fecha de emisión',datetime.now().strftime('%d/%m/%Y'))]
    celdas=[]
    for i in range(0,len(campos),2):
        fila=[]
        for etiqueta,valor in campos[i:i+2]:
            fila.append([P(etiqueta,'etiqueta'),Spacer(1,3),P(valor,'normal')])
        celdas.append(fila)
    meta=Table(celdas,colWidths=[ancho/2]*2,cornerRadii=[9,9,9,9]);tabla_estilo(meta,colors.HexColor('#f0f4f8'),9)
    story.append(meta)
    story.extend(seccion('02. Objetivo del informe de salida'))
    story.append(P('Comparar los hallazgos del diagnóstico de ingreso con los trabajos realizados y su evidencia fotográfica de salida.'))
    if False:
        story.extend(seccion('Resumen general registrado en OT'))
        story.append(P(''))
    story.extend(seccion('03. Informe de salida por componente'))
    if not recibidos: story.append(P('No existen componentes registrados como recibidos en esta OT.'))
    contador_fotos=0
    for indice,comp in enumerate(recibidos,1):
        lista=agrupados.get(comp.id,[])
        encabezado=Table([[P(f'COMPONENTE {indice:02d} · {comp.nombre.upper()}','blanco')],
                           [Paragraph(escape(f'Código: {comp.codigo or "-"}  ·  {len(lista)} hallazgo(s)'),
                            ParagraphStyle(f'v740_comp_{indice}',fontName='Helvetica',fontSize=7.5,leading=11,textColor=colors.HexColor('#d6e4ee')))]],
                         colWidths=[ancho],cornerRadii=[7,7,7,7])
        tabla_estilo(encabezado,azul,7)
        story.extend([CondPageBreak(100),Spacer(1,10),encabezado,Spacer(1,8)])
        if not lista:
            story.append(P('Componente recibido sin hallazgos registrados.'))
            continue
        # Emparejar por componente y zona; cada salida se usa una sola vez.
        pendientes=list(salidas_por_componente.get(comp.id,[]))
        for numero,original in enumerate(lista,1):
            zona=(original.zona or '').strip().casefold()
            salida=next((h for h in pendientes if (h.zona or '').strip().casefold()==zona),None)
            if salida is not None: pendientes.remove(salida)
            izquierda=[P('DIAGNÓSTICO DE INGRESO','etiqueta'),Spacer(1,5)]
            if original.foto_datos:
                izquierda.append(imagen_con_pie(original.foto_datos,leer_marcas(marcas_diagnostico.get(original.id)),numero) or P('Fotografía no disponible','peque'))
            else: izquierda.append(P('Fotografía original no registrada','peque'))
            izquierda.extend([Spacer(1,6),P(original.condicion or 'Sin descripción','normal')])
            # Fotografías adicionales del diagnóstico, si existen.
            for extra in original.fotos_adicionales:
                imagen=imagen_con_pie(extra.datos,leer_marcas(extra.marcas_json),numero)
                if imagen: izquierda.extend([Spacer(1,6),imagen])
            derecha=[P('SALIDA · TRABAJO REALIZADO','etiqueta'),Spacer(1,5)]
            if salida:
                fotos=[]
                if salida.foto_datos:
                    registro=SalidaMarca.query.filter_by(hallazgo_id=salida.id).first()
                    fotos.append((salida.foto_datos,leer_marcas(registro.marcas_json if registro else None)))
                for foto in salida.fotos_adicionales:
                    fotos.append((foto.datos,leer_marcas(foto.marcas_json)))
                if fotos:
                    for datos,marcas in fotos:
                        imagen=imagen_con_pie(datos,marcas,numero)
                        if imagen: derecha.extend([imagen,Spacer(1,5)])
                else: derecha.append(P('Fotografía de salida pendiente','peque'))
                derecha.extend([Spacer(1,5),P(salida.trabajo_recomendado or 'Trabajo realizado pendiente','normal')])
            else:
                derecha.extend([P('Fotografía de salida pendiente','peque'),Spacer(1,8),P('Trabajo realizado pendiente de registro','normal')])
            fila=Table([[izquierda,derecha]],colWidths=[ancho*.5,ancho*.5],hAlign='CENTER')
            fila.setStyle(TableStyle([
                ('VALIGN',(0,0),(-1,-1),'TOP'),
                ('BOX',(0,0),(0,0),.6,borde),('BOX',(1,0),(1,0),.6,borde),
                ('BACKGROUND',(0,0),(0,0),colors.HexColor('#f2f5f7')),
                ('BACKGROUND',(1,0),(1,0),colors.HexColor('#f0f7f4')),
                ('LEFTPADDING',(0,0),(-1,-1),9),('RIGHTPADDING',(0,0),(-1,-1),9),
                ('TOPPADDING',(0,0),(-1,-1),10),('BOTTOMPADDING',(0,0),(-1,-1),10)]))
            story.extend([CondPageBreak(120),P(f'HALLAZGO {numero:02d} · {original.zona or "Inspección técnica"}','hallazgo'),Spacer(1,7),fila,Spacer(1,12)])
        # Registros de salida sin diagnóstico coincidente: conservarlos, no ocultarlos.
        for extra in pendientes:
            story.extend([P(f'Trabajo adicional · {extra.zona or "Componente"}','hallazgo'),
                          P(extra.trabajo_recomendado or 'Pendiente'),Spacer(1,8)])
    story.extend(seccion('04. Resumen consolidado del informe de salida'))
    resumen=[[P('COMPONENTE','etiqueta'),P('HALLAZGOS','etiqueta'),P('ESTADO','etiqueta')]]
    for c in recibidos:
        hs=agrupados.get(c.id,[])
        resumen.append([P(c.nombre,'peque'),P(str(len(hs)),'peque'),P(('Trabajos registrados: '+str(len(salidas_por_componente.get(c.id,[])))) if hs else 'Sin hallazgos de diagnóstico','peque')])
    t=Table(resumen,colWidths=[ancho*.48,ancho*.18,ancho*.34],repeatRows=1,cornerRadii=[7,7,7,7]);tabla_estilo(t,None,7)
    t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),suave),('LINEBELOW',(0,0),(-1,-1),.5,borde)]));story.append(t)
    story.extend(seccion('05. Conclusión general de la OT'))
    # La conclusión se toma de la OT, no se inventa una evaluación automática.
    conclusion='Informe de salida en preparación. Validar las observaciones y firmas antes de emitirlo como definitivo.'
    t=Table([[[P('EVALUACIÓN TÉCNICA CONSOLIDADA','etiqueta'),Spacer(1,5),P(conclusion)]]],
            colWidths=[ancho],cornerRadii=[9,9,9,9]);tabla_estilo(t,suave,10);story.append(t)
    story.extend(seccion('06. Responsables del informe'))
    firmas=Table([[[P('ELABORADO POR','etiqueta'),Spacer(1,28),HRFlowable(width='95%',thickness=.6,color=borde),
                     Spacer(1,5),P('Técnico responsable · Nombre / Firma / Fecha','peque')],
                   [P('REVISADO POR','etiqueta'),Spacer(1,28),HRFlowable(width='95%',thickness=.6,color=borde),
                     Spacer(1,5),P('Área de Ingeniería · Nombre / Firma / Fecha','peque')]]],
                 colWidths=[ancho/2]*2,cornerRadii=[9,9,9,9]);tabla_estilo(firmas,colors.HexColor('#f0f4f8'),10)
    story.append(firmas)
    story.extend([Spacer(1,12),P('Este documento registra las observaciones finales consignadas por el personal técnico. La conformidad y el despacho se gestionan por separado.','peque')])
    doc.build(story,onFirstPage=pie_pagina,onLaterPages=pie_pagina)
    buf.seek(0)
    audit('PDF informe de salida generado',ot.numero)
    return send_file(buf,mimetype='application/pdf',as_attachment=True,download_name=f'Informe-Salida-{ot.numero}.pdf')


@app.route('/clientes')
@permiso_required('clientes')
def clientes(): return render_template('clientes.html',clientes=Cliente.query.order_by(Cliente.nombre).all())

@app.route('/clientes/nuevo',methods=['GET','POST'])
@permiso_required('clientes')
def cliente_nuevo():
    if request.method=='POST':
        rut=normalizar_rut(request.form.get('rut'))
        if not rut_valido(rut): flash('RUT inválido. Revisa el dígito verificador.'); return render_template('cliente_form.html',cliente=None)
        existente=Cliente.query.filter_by(rut=rut).first()
        if existente: flash(f'El RUT {formatear_rut(rut)} ya está registrado en {existente.nombre}.'); return redirect(url_for('cliente_ver',cid=existente.id))
        c=Cliente(nombre=request.form['nombre'].strip(),nombre_comercial=request.form.get('nombre_comercial','').strip(),rut=rut,direccion=request.form.get('direccion','').strip(),comuna=request.form.get('comuna','').strip(),ciudad=request.form.get('ciudad','').strip(),giro=request.form.get('giro','').strip(),telefono=request.form.get('telefono','').strip(),email=request.form.get('email','').strip())
        db.session.add(c); db.session.commit(); audit('Cliente creado',f'{c.nombre} / {c.rut}'); return redirect(url_for('cliente_ver',cid=c.id))
    return render_template('cliente_form.html',cliente=None)

@app.route('/clientes/<int:cid>',methods=['GET','POST'])
@permiso_required('clientes')
def cliente_ver(cid):
    c=db.session.get(Cliente,cid) or abort(404)
    if request.method=='POST':
        if request.form.get('accion')=='contacto':
            x=ContactoCliente(cliente_id=c.id,nombre=request.form['contacto_nombre'].strip(),cargo=request.form.get('cargo','').strip(),email=request.form.get('contacto_email','').strip(),telefono=request.form.get('contacto_telefono','').strip(),recibe_cotizacion=bool(request.form.get('recibe_cotizacion')),puede_aprobar=bool(request.form.get('puede_aprobar')),recibe_diagnostico=bool(request.form.get('recibe_diagnostico')),recibe_informe_final=bool(request.form.get('recibe_informe_final')))
            db.session.add(x); db.session.commit(); audit('Contacto cliente creado',f'{c.nombre}: {x.nombre}'); flash('Contacto agregado.')
        return redirect(url_for('cliente_ver',cid=c.id))
    return render_template('cliente_ver.html',cliente=c,formatear_rut=formatear_rut,empresas=Cliente.query.filter_by(activo=True).order_by(Cliente.nombre).all())

@app.route('/clientes/<int:cid>/editar', methods=['GET','POST'])
@permiso_required('clientes')
def cliente_editar(cid):
    c=db.session.get(Cliente,cid) or abort(404)
    if request.method=='POST':
        nombre=request.form.get('nombre','').strip()
        rut=normalizar_rut(request.form.get('rut'))
        if not nombre or not rut_valido(rut):
            flash('Indica una razón social y un RUT válido.')
            return render_template('cliente_form.html',cliente=c)
        duplicado=Cliente.query.filter(Cliente.id!=cid,db.or_(Cliente.nombre==nombre,Cliente.rut==rut)).first()
        if duplicado:
            flash('La razón social o RUT ya está registrado.')
            return render_template('cliente_form.html',cliente=c)
        for campo in ('nombre','nombre_comercial','direccion','comuna','ciudad','giro','telefono','email'):
            setattr(c,campo,request.form.get(campo,'').strip())
        c.rut=rut
        db.session.commit(); audit('Empresa editada',f'{c.id} / {c.nombre}')
        flash('Empresa actualizada.')
        return redirect(url_for('cliente_ver',cid=cid))
    return render_template('cliente_form.html',cliente=c)

@app.route('/clientes/<int:cid>/eliminar',methods=['POST'])
@permiso_required('clientes')
def cliente_eliminar(cid):
    if not usuario_actual().es_admin: abort(403)
    c=db.session.get(Cliente,cid) or abort(404)
    # No borrar empresas: las OT y cotizaciones históricas pueden conservar el nombre.
    c.activo=False
    for contacto in c.contactos: contacto.activo=False
    db.session.commit(); audit('Empresa desactivada',f'{c.id} / {c.nombre}')
    flash('Empresa desactivada. Su historial se conserva.')
    return redirect(url_for('clientes'))

@app.route('/clientes/<int:cid>/reactivar',methods=['POST'])
@permiso_required('clientes')
def cliente_reactivar(cid):
    if not usuario_actual().es_admin: abort(403)
    c=db.session.get(Cliente,cid) or abort(404)
    c.activo=True; db.session.commit(); audit('Empresa reactivada',c.nombre)
    flash('Empresa reactivada.')
    return redirect(url_for('cliente_ver',cid=cid))

@app.route('/clientes/<int:cid>/contactos/<int:contacto_id>/editar',methods=['POST'])
@permiso_required('clientes')
def contacto_editar(cid,contacto_id):
    x=ContactoCliente.query.filter_by(id=contacto_id,cliente_id=cid).first_or_404()
    nombre=request.form.get('contacto_nombre','').strip()
    if not nombre:
        flash('El nombre del contacto es obligatorio.')
        return redirect(url_for('cliente_ver',cid=cid))
    nuevo_cliente_id=request.form.get('cliente_id',type=int) or cid
    destino=db.session.get(Cliente,nuevo_cliente_id)
    if not destino or not destino.activo: abort(400)
    x.cliente_id=nuevo_cliente_id; x.nombre=nombre
    x.cargo=request.form.get('cargo','').strip()
    x.email=request.form.get('contacto_email','').strip()
    x.telefono=request.form.get('contacto_telefono','').strip()
    for campo in ('recibe_cotizacion','puede_aprobar','recibe_diagnostico','recibe_informe_final'):
        setattr(x,campo,campo in request.form)
    db.session.commit(); audit('Contacto editado',f'{x.id} / {x.nombre}')
    flash('Contacto actualizado.')
    return redirect(url_for('cliente_ver',cid=nuevo_cliente_id))

@app.route('/clientes/<int:cid>/contactos/<int:contacto_id>/eliminar',methods=['POST'])
@permiso_required('clientes')
def contacto_eliminar(cid,contacto_id):
    if not usuario_actual().es_admin: abort(403)
    x=ContactoCliente.query.filter_by(id=contacto_id,cliente_id=cid).first_or_404()
    x.activo=False; db.session.commit(); audit('Contacto desactivado',f'{x.id} / {x.nombre}')
    flash('Contacto desactivado; se conserva el historial.')
    return redirect(url_for('cliente_ver',cid=cid))

@app.route('/clientes/<int:cid>/contactos/<int:contacto_id>/reactivar',methods=['POST'])
@permiso_required('clientes')
def contacto_reactivar(cid,contacto_id):
    if not usuario_actual().es_admin: abort(403)
    x=ContactoCliente.query.filter_by(id=contacto_id,cliente_id=cid).first_or_404()
    x.activo=True; db.session.commit(); audit('Contacto reactivado',x.nombre)
    return redirect(url_for('cliente_ver',cid=cid))

def prefijo_codigo(valor, largo):
    limpio=unicodedata.normalize('NFKD', (valor or '').upper()).encode('ascii','ignore').decode()
    letras=re.sub(r'[^A-Z]', '', limpio)
    return (letras + 'X'*largo)[:largo]

def codigo_equipo(m):
    return f'{prefijo_codigo(m.tipo,2)}-{prefijo_codigo(m.marca,3)}-{m.id:04d}'

def codigo_componente(c, m):
    return f'{prefijo_codigo(c.nombre,2)}-{prefijo_codigo(m.marca,3)}-{c.id:04d}'

@app.route('/maestros/reparaciones/exportar-excel', methods=['GET'])
@permiso_required('maestros')
def maestro_reparaciones_exportar_excel():
    """Respaldo de solo lectura de todas las reparaciones maestras existentes."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.table import Table as ExcelTable, TableStyleInfo

    encabezados = ['ID equipo', 'Tipo de equipo', 'Marca', 'Modelo',
                   'ID componente', 'Código componente', 'Componente',
                   'Materialidad', 'ID reparación', 'Secuencia',
                   'Reparación / etapa', 'Descripción', 'Proceso',
                   'HH estimadas', 'Recurso / especialidad', 'Máquina', 'Estado']
    wb = Workbook()
    ws = wb.active
    ws.title = 'Etapas de reparación'
    ws.append(encabezados)
    filas = (db.session.query(ModeloEquipo, ComponenteModelo, ReparacionMaestra)
             .join(ComponenteModelo, ComponenteModelo.modelo_id == ModeloEquipo.id)
             .join(ReparacionMaestra, ReparacionMaestra.componente_modelo_id == ComponenteModelo.id)
             .order_by(ModeloEquipo.tipo, ModeloEquipo.marca, ModeloEquipo.modelo,
                       ComponenteModelo.nombre, ReparacionMaestra.secuencia,
                       ReparacionMaestra.id).all())
    for equipo, componente, reparacion in filas:
        ws.append([equipo.id, equipo.tipo, equipo.marca, equipo.modelo,
                   componente.id, componente.codigo or '', componente.nombre,
                   componente.material_default or '', reparacion.id,
                   reparacion.secuencia if reparacion.secuencia is not None else 0,
                   reparacion.nombre, reparacion.descripcion or '',
                   reparacion.proceso or '',
                   reparacion.hh_estimadas if reparacion.hh_estimadas is not None else 0,
                   reparacion.recurso or '', reparacion.maquina or '',
                   'Activa' if reparacion.activo else 'Inactiva'])
    for cell in ws[1]:
        cell.fill = PatternFill('solid', fgColor='233348')
        cell.font = Font(color='FFFFFF', bold=True)
        cell.alignment = Alignment(wrap_text=True, vertical='center')
    ws.row_dimensions[1].height = 32
    ws.freeze_panes = 'I2'
    ws.auto_filter.ref = ws.dimensions
    for i, ancho in enumerate([13,22,19,20,17,21,28,20,17,12,39,43,23,15,25,25,13], 1):
        ws.column_dimensions[get_column_letter(i)].width = ancho
    for fila in ws.iter_rows(min_row=2):
        fila[13].number_format = '0.00'
    info = wb.create_sheet('INSTRUCCIONES')
    for texto in [
        'INGEPRO RP V7.77 - RESPALDO DE REPARACIONES MAESTRAS',
        'Exportación de solo lectura: no modifica la base de datos.',
        'Incluye etapas activas e inactivas ya registradas manualmente.',
        'Los ID identifican los registros existentes; consérvelos para futuras importaciones.',
        'Esta versión solo EXPORTA. No existe aún importación automática de este archivo.',
        'Si no hay etapas registradas, la hoja principal tendrá solo encabezados.'
    ]: info.append([texto])
    info.column_dimensions['A'].width = 105
    info['A1'].font = Font(bold=True, size=13, color='233348')
    salida = BytesIO()
    wb.save(salida)
    salida.seek(0)
    return send_file(salida,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                     as_attachment=True,
                     download_name='INGEPRO_RP_Respaldo_Reparaciones_V7.77.xlsx')

def normalizar_tipo_equipo(valor):
    """Normaliza solo nombres de tipo; no altera marcas, modelos ni códigos."""
    import unicodedata
    limpio=' '.join((valor or '').strip().split())
    clave=''.join(c for c in unicodedata.normalize('NFKD', limpio).casefold() if not unicodedata.combining(c))
    if clave == 'bomba centrifuga':
        return 'BOMBA CENTRÍFUGA'
    return limpio

@app.route('/maestros/equipos/normalizar-tipos', methods=['GET', 'POST'])
@permiso_required('maestros')
def maestros_normalizar_tipos():
    if not usuario_actual().es_admin:
        abort(403)
    modelos=ModeloEquipo.query.order_by(ModeloEquipo.id).all()
    cambios=[m for m in modelos if m.tipo != normalizar_tipo_equipo(m.tipo)]
    # Verificar colisiones con la restricción única de la BD antes de escribir.
    claves={}
    conflictos=[]
    for m in modelos:
        clave=(normalizar_tipo_equipo(m.tipo).casefold(), m.marca.casefold(), m.modelo.casefold())
        if clave in claves:
            conflictos.append((claves[clave],m))
        else:
            claves[clave]=m
    if request.method=='POST':
        if request.form.get('confirmacion')!='UNIFICAR':
            flash('Debe confirmar escribiendo UNIFICAR.')
        elif conflictos:
            flash('No se aplicaron cambios: existen modelos coincidentes que requieren revisión manual.')
        else:
            for m in cambios:
                m.tipo=normalizar_tipo_equipo(m.tipo)
            db.session.commit()
            audit('Normalización de tipos de equipo',f'{len(cambios)} modelos actualizados sin alterar IDs ni códigos')
            flash(f'Tipos normalizados: {len(cambios)} modelos. No se eliminaron registros.')
            return redirect(url_for('maestros_equipos'))
    return render_template('maestros_normalizar_tipos.html',cambios=cambios,conflictos=conflictos,normalizar_tipo_equipo=normalizar_tipo_equipo)

@app.route('/maestros/equipos',methods=['GET','POST'])
@permiso_required('maestros')
def maestros_equipos():
    if request.method=='POST':
        tipo=normalizar_tipo_equipo(request.form.get('tipo','')); marca=request.form.get('marca','').strip(); modelo=request.form.get('modelo','').strip()
        if not all((tipo,marca,modelo)):
            flash('Complete tipo, marca y modelo.'); return redirect(url_for('maestros_equipos'))
        existe=next((x for x in ModeloEquipo.query.all() if (normalizar_tipo_equipo(x.tipo).casefold(),x.marca.casefold(),x.modelo.casefold())==(tipo.casefold(),marca.casefold(),modelo.casefold())),None)
        if existe:
            flash('Ya existe ese tipo, marca y modelo.'); return redirect(url_for('maestro_modelo',mid=existe.id))
        m=ModeloEquipo(tipo=tipo,marca=marca,modelo=modelo)
        db.session.add(m); db.session.commit(); audit('Modelo de equipo creado',f'{codigo_equipo(m)}: {m.marca} {m.modelo}')
        return redirect(url_for('maestro_modelo',mid=m.id))
    return render_template('maestros_equipos.html',modelos=ModeloEquipo.query.filter_by(activo=True).order_by(ModeloEquipo.marca,ModeloEquipo.modelo).all(),codigo_equipo=codigo_equipo)

@app.route('/maestros/equipos/<int:mid>',methods=['GET','POST'])
@permiso_required('maestros')
def maestro_modelo(mid):
    m=db.session.get(ModeloEquipo,mid) or abort(404)
    if request.method=='POST':
        nombre=request.form.get('nombre','').strip()
        if not nombre: abort(400)
        c=ComponenteModelo(modelo_id=m.id,nombre=nombre,categoria=request.form.get('categoria','Componente reparable'),material_default=request.form.get('material_default','').strip())
        db.session.add(c); db.session.flush(); c.codigo=codigo_componente(c,m)
        db.session.commit(); audit('Componente de modelo creado',f'{m.marca} {m.modelo}: {c.codigo} {c.nombre}')
        flash('Componente agregado al despiece.'); return redirect(url_for('maestro_modelo',mid=m.id))
    return render_template('maestro_modelo.html',modelo=m,codigo_equipo=codigo_equipo)

def catalogo_adicionales():
    salida={}
    for r in RepuestoComercial.query.filter_by(activo=True).all():
        salida['comercial:'+str(r.id)]=dict(nombre=' '.join(filter(None,[r.tipo,r.marca,r.referencia])),codigo=f'RC-{r.id:06d}',precio=r.precio,anterior=r.anterior,tipo='Suministro')
    for r in app.extensions['fab_catalogo_tarifas']():
        salida['fabricacion:'+str(r['id'])]=r
    return salida

@app.route('/ingenieria/repuestos-comerciales',methods=['GET','POST'])
@app.route('/ingenieria/repuestos-comerciales/tarifario',methods=['GET','POST'])
@login_required
def repuestos_comerciales():
    if not usuario_actual().es_admin: abort(403)
    tarifario=request.path.endswith('/tarifario')
    session.setdefault('rc_csrf',secrets.token_hex(32))
    if request.method=='POST':
        if not secrets.compare_digest(session['rc_csrf'],request.form.get('csrf','')): abort(403)
        try:
            ident=request.form.get('id',type=int)
            r=db.session.get(RepuestoComercial,ident) if ident else None
            accion=request.form.get('accion')
            if ident and not r: raise ValueError('Registro inexistente.')
            if accion=='precio' and tarifario and r and r.activo:
                precio=int(request.form.get('precio',''))
                if not 0<=precio<=999999999999: raise ValueError('Precio inválido.')
                if precio!=r.precio:
                    db.session.add(HistorialComercial(repuesto_id=r.id,anterior=r.precio,precio=precio,usuario_id=usuario_actual().id))
                    r.anterior=r.precio; r.precio=precio
            elif accion=='eliminar' and not tarifario and r:
                if VinculoTarifa.query.filter_by(origen='comercial',origen_id=r.id).first(): raise ValueError('Quite primero las vinculaciones del tarifario de reparación.')
                r.activo=False
            elif accion=='guardar' and not tarifario:
                if not r: r=RepuestoComercial(); db.session.add(r)
                for k,lim in [('tipo',80),('marca',80),('referencia',100),('material',80),('dimensiones',100)]:
                    v=request.form.get(k,'').strip().upper()
                    if len(v)>lim or (k in ('tipo','referencia') and not v): raise ValueError('Revise los datos.')
                    setattr(r,k,v)
                r.activo=True
            else: raise ValueError('Acción inválida.')
            db.session.commit(); flash('Registro actualizado.')
        except (ValueError,TypeError,__import__("sqlalchemy").exc.IntegrityError) as e:
            db.session.rollback(); flash('No se guardó: revise los datos o duplicados.')
        return redirect(request.path)
    buscar=request.args.get('buscar','').upper().strip()
    filas=[r for r in RepuestoComercial.query.filter_by(activo=True).order_by(RepuestoComercial.tipo,RepuestoComercial.referencia).all() if buscar in f'{r.tipo} {r.marca} {r.referencia} RC-{r.id:06d}']
    return render_template('repuestos_comerciales.html',filas=filas,tarifario=tarifario,buscar=buscar,csrf=session['rc_csrf'])

@app.route('/maestros/equipos/<int:mid>/tarifario', methods=['GET','POST'])
@permiso_required('maestros')
def tarifario_reparacion(mid):
    if not usuario_actual().es_admin: abort(403)
    m=db.session.get(ModeloEquipo,mid) or abort(404)
    componentes=[c for c in m.componentes if c.activo]
    tarifas=TarifarioReparacion.query.filter_by(modelo_id=mid).order_by(TarifarioReparacion.id).all()
    por_componente={t.componente_id:t for t in tarifas if t.componente_id is not None}
    extras=[t for t in tarifas if t.componente_id is None]
    tipos=['Pendiente','Reparación','Fabricación','Suministro']
    catalogo=catalogo_adicionales()
    vinculos={v.tarifa_id:v for v in VinculoTarifa.query.filter(VinculoTarifa.tarifa_id.in_([t.id for t in extras])).all()}
    vinculados={i:catalogo.get(v.origen+':'+str(v.origen_id)) for i,v in vinculos.items()}
    session.setdefault('tr_csrf',secrets.token_hex(32))
    if request.method=='POST':
        if not secrets.compare_digest(session['tr_csrf'],request.form.get('csrf','')): abort(403)
        try:
            def actualizar(t, clave):
                tipo=request.form.get('tipo_'+clave,'Pendiente')
                if tipo not in tipos: raise ValueError('Condición inválida.')
                raw=request.form.get('precio_'+clave,'').strip()
                precio=int(raw) if raw else None
                cantidad=int(request.form.get('cantidad_'+clave,'1'))
                if (precio is not None and not 0<=precio<=999999999999) or not 1<=cantidad<=100000: raise ValueError('Precio o cantidad fuera de rango.')
                if t.precio!=precio: t.anterior=t.precio
                t.precio=precio; t.tipo=tipo; t.cantidad=cantidad; t.actualizado=datetime.utcnow()
            if request.form.get('accion')=='vincular':
                key=request.form.get('origen',''); dato=catalogo.get(key)
                if not dato or dato['precio'] is None: raise ValueError('Seleccione un componente con precio definido.')
                origen,ident=key.split(':'); ident=int(ident)
                if any(v.origen==origen and v.origen_id==ident for v in vinculos.values()): raise ValueError('Componente ya vinculado.')
                t=TarifarioReparacion(modelo_id=mid,nombre=dato['nombre'][:150],referencia=dato['codigo'][:100],tipo=dato['tipo'],precio=dato['precio'],cantidad=1)
                db.session.add(t); db.session.flush(); db.session.add(VinculoTarifa(tarifa_id=t.id,origen=origen,origen_id=ident))
            elif request.form.get('accion')=='eliminar':
                t=next((x for x in extras if x.id==request.form.get('extra_id',type=int)),None)
                if not t: raise ValueError('Solo se pueden eliminar adicionales.')
                if t.id in vinculos: db.session.delete(vinculos[t.id]); db.session.flush()
                db.session.delete(t)
            elif request.form.get('accion')=='guardar':
                for c in componentes:
                    clave='c'+str(c.id)
                    if 'tipo_'+clave not in request.form: continue
                    t=por_componente.get(c.id)
                    if t is None:
                        t=TarifarioReparacion(modelo_id=mid,componente_id=c.id,nombre=c.nombre)
                        db.session.add(t)
                    actualizar(t,clave)
                for t in extras:
                    clave='e'+str(t.id)
                    if 'tipo_'+clave in request.form:
                        if t.id in vinculos:
                            dato=vinculados[t.id]
                            if not dato or dato['precio'] is None: raise ValueError('Revise el precio del maestro.')
                            cantidad=int(request.form.get('cantidad_'+clave,'1'))
                            if not 1<=cantidad<=100000: raise ValueError('Cantidad inválida.')
                            t.cantidad=cantidad; t.tipo=dato['tipo']; t.precio=dato['precio']; t.anterior=dato['anterior']
                        else:
                            actualizar(t,clave)
                            nombre=request.form.get('nombre_'+clave,t.nombre).strip(); ref=request.form.get('referencia_'+clave,t.referencia or '').strip()
                            if not nombre or len(nombre)>150 or len(ref)>100: raise ValueError('Revise nombre y referencia.')
                            t.nombre=nombre; t.referencia=ref
            else: raise ValueError('Acción inválida.')
            db.session.commit(); audit('Tarifario reparación actualizado',f'{m.marca} {m.modelo}')
            flash('Tarifario actualizado.')
        except (ValueError,TypeError) as e:
            db.session.rollback(); flash(str(e))
        return redirect(url_for('tarifario_reparacion',mid=mid))
    filas=[('c'+str(c.id),c.codigo or '',c.nombre,por_componente.get(c.id)) for c in componentes]
    filas += [('e'+str(t.id),t.referencia,t.nombre,t) for t in extras]
    total=sum((t.precio or 0)*t.cantidad for _,_,_,t in filas if t and t.tipo=='Reparación')
    return render_template('tarifario_reparacion.html',modelo=m,filas=filas,tipos=tipos,total=total,catalogo=catalogo,vinculados=vinculados,csrf=session['tr_csrf'])

@app.route('/maestros/equipos/<int:mid>/editar',methods=['POST'])
@permiso_required('maestros')
def editar_modelo(mid):
    m=db.session.get(ModeloEquipo,mid) or abort(404)
    nuevo=request.form.get('modelo','').strip()
    if not nuevo: abort(400)
    if any(x.id!=m.id and (x.tipo.casefold(),x.marca.casefold(),x.modelo.casefold())==(m.tipo.casefold(),m.marca.casefold(),nuevo.casefold()) for x in ModeloEquipo.query.all()):
        flash('El modelo ya existe.'); return redirect(url_for('maestro_modelo',mid=mid))
    anterior=m.modelo; m.modelo=nuevo; db.session.commit(); audit('Modelo editado',f'{anterior} → {nuevo}')
    return redirect(url_for('maestro_modelo',mid=mid))

@app.route('/maestros/componentes/<int:cid>/editar',methods=['POST'])
@permiso_required('maestros')
def editar_componente(cid):
    c=db.session.get(ComponenteModelo,cid) or abort(404)
    nombre=request.form.get('nombre','').strip()
    if not nombre: abort(400)
    c.nombre=nombre; c.material_default=request.form.get('material_default','').strip()
    c.categoria=request.form.get('categoria',c.categoria)
    db.session.commit(); audit('Componente editado',f'{c.id}: {nombre}')
    return redirect(url_for('maestro_modelo',mid=c.modelo_id))

@app.route('/maestros/equipos/<int:mid>/eliminar',methods=['POST'])
@permiso_required('maestros')
def eliminar_modelo(mid):
    if not usuario_actual().es_admin: abort(403)
    m=db.session.get(ModeloEquipo,mid) or abort(404)
    if request.form.get('confirmacion')!='ELIMINAR':
        flash('Escriba ELIMINAR para confirmar.'); return redirect(url_for('maestro_modelo',mid=mid))
    if OT.query.filter_by(modelo_id=mid).first() or OTComponente.query.filter(OTComponente.componente_modelo_id.in_([c.id for c in m.componentes])).first():
        m.activo=False; db.session.commit(); audit('Modelo desactivado por referencias históricas',codigo_equipo(m)); flash('Modelo desactivado: existen referencias de OT.')
    else:
        codigo=codigo_equipo(m); db.session.delete(m); db.session.commit(); audit('Modelo eliminado',codigo); flash('Modelo eliminado.')
    return redirect(url_for('maestros_equipos'))

@app.route('/maestros/componentes/<int:cid>/eliminar',methods=['POST'])
@permiso_required('maestros')
def eliminar_componente(cid):
    if not usuario_actual().es_admin: abort(403)
    c=db.session.get(ComponenteModelo,cid) or abort(404)
    if request.form.get('confirmacion')!='ELIMINAR': abort(400)
    mid=c.modelo_id
    if OTComponente.query.filter_by(componente_modelo_id=cid).first() or OTReparacionSeleccionada.query.filter(OTReparacionSeleccionada.reparacion_maestra_id.in_([r.id for r in c.reparaciones])).first():
        c.activo=False; db.session.commit(); audit('Componente desactivado',str(cid)); flash('Componente desactivado: tiene referencias históricas.')
    else:
        db.session.delete(c); db.session.commit(); audit('Componente eliminado',str(cid)); flash('Componente eliminado.')
    return redirect(url_for('maestro_modelo',mid=mid))

@app.route('/maestros/componentes/<int:cid>/bosquejos',methods=['POST'])
@permiso_required('maestros')
def bosquejo_subir(cid):
    c=db.session.get(ComponenteModelo,cid) or abort(404)
    f=request.files.get('imagen')
    if not f or not f.filename:
        flash('Seleccione un bosquejo JPG, PNG o WEBP.'); return redirect(url_for('maestro_reparaciones',cid=cid))
    raw=f.read(6*1024*1024+1)
    if len(raw)>6*1024*1024: flash('Imagen demasiado grande (máximo 6 MB).'); return redirect(url_for('maestro_reparaciones',cid=cid))
    try:
        im=PILImage.open(BytesIO(raw)); im.verify()
        im=PILImage.open(BytesIO(raw)); im.load()
        if im.format not in ('PNG','JPEG','WEBP') or im.width*im.height>24000000: raise ValueError()
        im.thumbnail((2400,2400)); buf=BytesIO(); im.convert('RGB').save(buf,format='JPEG',quality=88)
    except Exception:
        flash('Archivo no válido. Use JPG, PNG o WEBP.'); return redirect(url_for('maestro_reparaciones',cid=cid))
    nombre=(request.form.get('nombre') or 'Bosquejo técnico').strip()[:120]
    db.session.add(BosquejoComponente(componente_modelo_id=cid,nombre=nombre,imagen=buf.getvalue(),mime='image/jpeg'))
    db.session.commit(); flash('Bosquejo guardado en el Maestro.'); return redirect(url_for('maestro_reparaciones',cid=cid))

@app.route('/maestros/bosquejos/<int:bid>')
@login_required
def bosquejo_ver(bid):
    b=db.session.get(BosquejoComponente,bid) or abort(404)
    if not (usuario_actual().puede('maestros') or usuario_actual().puede('produccion') or usuario_actual().puede('diagnostico')): abort(403)
    response=send_file(BytesIO(b.imagen),mimetype=b.mime,download_name='bosquejo.jpg')
    response.headers['Cache-Control']='private, max-age=300'
    return response

@app.route('/maestros/bosquejos/<int:bid>/eliminar',methods=['POST'])
@permiso_required('maestros')
def bosquejo_eliminar(bid):
    b=db.session.get(BosquejoComponente,bid) or abort(404)
    cid=b.componente_modelo_id; db.session.delete(b); db.session.commit()
    flash('Bosquejo eliminado.'); return redirect(url_for('maestro_reparaciones',cid=cid))

@app.route('/checklist-ejecucion')
@login_required
def checklist_lista():
    if not (usuario_actual().puede('produccion') or usuario_actual().puede('diagnostico')): abort(403)
    ots=OT.query.order_by(OT.id.desc()).limit(150).all()
    return render_template('checklist_lista.html',ots=ots)

def checklist_tareas(ot,comp):
    if comp.ot_id!=ot.id or comp.condicion_ingreso!='Recibido': abort(404)
    seleccion=OTReparacionSeleccionada.query.filter_by(ot_id=ot.id,ot_componente_id=comp.id).all()
    ids=[x.reparacion_maestra_id for x in seleccion]
    if not ids: return []
    reps=ReparacionMaestra.query.filter(ReparacionMaestra.id.in_(ids),ReparacionMaestra.componente_modelo_id==comp.componente_modelo_id).order_by(ReparacionMaestra.secuencia,ReparacionMaestra.id).all()
    estados={x.reparacion_maestra_id:x for x in ChecklistEjecucion.query.filter_by(ot_componente_id=comp.id,ot_id=ot.id).all()}
    return [(r,estados.get(r.id)) for r in reps]

@app.route('/ot/<int:ot_id>/checklist/<int:cid>',methods=['GET','POST'])
@login_required
def checklist_componente(ot_id,cid):
    u=usuario_actual()
    if not (u.puede('produccion') or u.puede('diagnostico')): abort(403)
    ot=db.session.get(OT,ot_id) or abort(404)
    comp=OTComponente.query.filter_by(id=cid,ot_id=ot_id).first_or_404()
    tareas=checklist_tareas(ot,comp)
    if request.method=='POST':
        if not (u.es_admin or es_supervisor() or u.puede('produccion')): abort(403)
        if request.form.get('token')!=session.get('checklist_token'): abort(400)
        for r,reg in tareas:
            estado=request.form.get('estado_'+str(r.id),'pendiente')
            if estado not in ('pendiente','realizado','no_aplica'): abort(400)
            if reg is None:
                reg=ChecklistEjecucion(ot_id=ot.id,ot_componente_id=comp.id,reparacion_maestra_id=r.id)
                db.session.add(reg)
            if reg.estado!=estado:
                reg.estado=estado; reg.usuario_id=u.id; reg.fecha=datetime.utcnow()
        db.session.commit(); flash('Checklist guardado.'); return redirect(url_for('checklist_componente',ot_id=ot_id,cid=cid))
    session['checklist_token']=secrets.token_urlsafe(24)
    bosquejos=BosquejoComponente.query.filter_by(componente_modelo_id=comp.componente_modelo_id).order_by(BosquejoComponente.id).all() if comp.componente_modelo_id else []
    return render_template('checklist_ejecucion.html',ot=ot,comp=comp,tareas=tareas,bosquejos=bosquejos,token=session['checklist_token'])

@app.route('/ot/<int:ot_id>/checklist/<int:cid>/pdf')
@login_required
def checklist_pdf(ot_id,cid):
    if not (usuario_actual().puede('produccion') or usuario_actual().puede('diagnostico')): abort(403)
    ot=db.session.get(OT,ot_id) or abort(404)
    comp=OTComponente.query.filter_by(id=cid,ot_id=ot_id).first_or_404()
    tareas=[(r,e) for r,e in checklist_tareas(ot,comp) if not e or e.estado!='no_aplica']
    buf=BytesIO(); doc=SimpleDocTemplate(buf,pagesize=A4,rightMargin=35,leftMargin=35,topMargin=32,bottomMargin=32)
    styles=getSampleStyleSheet(); story=[]
    story.append(Paragraph('<font color="#12577D"><b>INGEPRO · DIVISIÓN MAESTRANZA</b></font>',styles['Heading2']))
    story.append(Paragraph('<b>CHECKLIST DE EJECUCIÓN</b>',styles['Heading3']))
    for label,val in [('OT INGEPRO',ot.numero),('Equipo',ot.equipo),('Componente',comp.nombre),('Código',comp.codigo or '-')]:
        story.append(Paragraph(f'<b>{label}:</b> {xml_escape(str(val or "-"))}',styles['Normal']))
    story.append(Spacer(1,12))
    bosquejos=BosquejoComponente.query.filter_by(componente_modelo_id=comp.componente_modelo_id).order_by(BosquejoComponente.id).all() if comp.componente_modelo_id else []
    if bosquejos:
        story.append(Paragraph('<b>BOSQUEJO TÉCNICO</b>',styles['Heading4']))
        for b in bosquejos[:2]:
            try:
                im=PILImage.open(BytesIO(b.imagen)); w,h=im.size; scale=min(490/w,185/h,1)
                story.append(Image(BytesIO(b.imagen),width=w*scale,height=h*scale)); story.append(Paragraph(xml_escape(b.nombre),styles['Normal']))
            except Exception: pass
        story.append(Spacer(1,10))
    story.append(Paragraph('<b>TRABAJOS APLICABLES</b>',styles['Heading4']))
    rows=[['N°','TAREA DE REPARACIÓN','CHECK']]
    for i,(r,e) in enumerate(tareas,1): rows.append([str(i),Paragraph(xml_escape(r.nombre),styles['Normal']),'[X]' if e and e.estado=='realizado' else '[ ]'])
    if len(rows)==1: rows.append(['','Sin tareas aplicables',''])
    t=Table(rows,colWidths=[34,445,45],repeatRows=1,hAlign='LEFT'); t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#E6EFF5')),('GRID',(0,0),(-1,-1),.45,colors.HexColor('#B4C1CD')),('VALIGN',(0,0),(-1,-1),'MIDDLE'),('FONTSIZE',(0,0),(-1,-1),9),('BOTTOMPADDING',(0,0),(-1,-1),7),('TOPPADDING',(0,0),(-1,-1),7),('ALIGN',(-1,0),(-1,-1),'CENTER')]))
    story.append(t); story.append(Spacer(1,20))
    cambios=[e for _,e in tareas if e and e.fecha]
    ultimo=max(cambios,key=lambda e:e.fecha) if cambios else None
    responsable=db.session.get(Usuario,ultimo.usuario_id).nombre if ultimo and ultimo.usuario_id and db.session.get(Usuario,ultimo.usuario_id) else 'Sin registrar'
    story.append(Paragraph('<b>Supervisor / última verificación:</b> '+xml_escape(responsable),styles['Normal']))
    story.append(Paragraph('<b>Fecha:</b> '+(ultimo.fecha.strftime('%d-%m-%Y %H:%M') if ultimo else 'Pendiente'),styles['Normal']))
    doc.build(story); buf.seek(0)
    return send_file(buf,mimetype='application/pdf',as_attachment=True,download_name=f'Checklist_OT_{ot.numero}_Componente_{cid}.pdf')

# V7.63: documento interno de despacho; no sustituye DTE del SII.
def gd_informe_terminado(ot):
    estado=InformeSalidaEstado.query.filter_by(ot_id=ot.id).first()
    return bool(estado and estado.estado=='Terminado')

def gd_ot_entregada(ot):
    """OT cerrada por recepción registrada; no puede volver a despacho."""
    return bool(ot and ((ot.fecha_entrega_faena and (ot.recibido_por or '').strip()) or (ot.estado or '').strip().casefold()=='entregada'))

def gd_disponibles(cliente,guia_id=None):
    """Solo componentes recibidos, con informe terminado, no entregados ni despachados en otro formulario."""
    ocupados=db.session.query(GuiaDespachoItem.componente_id).join(GuiaDespacho).filter(
        GuiaDespacho.estado=='Despachada')
    if guia_id is not None:
        ocupados=ocupados.filter(GuiaDespacho.id!=guia_id)
    bloqueados={r[0] for r in ocupados.all()}
    bloqueados.update(r[0] for r in db.session.query(EntregaComponente.componente_id).all())
    bloqueados.update(r[0] for r in db.session.query(RechazoEntrega.componente_id).all())
    ots=OT.query.filter_by(cliente=cliente).order_by(OT.id.desc()).limit(250).all()
    return [(ot,[c for c in ot.componentes_detalle if (c.condicion_ingreso or '').strip().casefold()=='recibido' and c.id not in bloqueados])
            for ot in ots if not gd_ot_entregada(ot) and gd_informe_terminado(ot)]

# INGEPRO RP V8.0 — estados independientes, calculados por componentes recibidos.
def estados_logisticos_ots(ots):
    ids=[o.id for o in ots]
    resultado={}
    if not ids: return resultado
    comps=OTComponente.query.filter(OTComponente.ot_id.in_(ids),db.func.lower(OTComponente.condicion_ingreso)=='recibido').all()
    por_ot={oid:set() for oid in ids}
    for c in comps: por_ot[c.ot_id].add(c.id)
    despachados={oid:set() for oid in ids}
    for ot_id,cid in db.session.query(GuiaDespachoItem.ot_id,GuiaDespachoItem.componente_id).join(GuiaDespacho).filter(GuiaDespacho.estado=='Despachada',GuiaDespachoItem.ot_id.in_(ids)).all():
        despachados[ot_id].add(cid)
    todos=set().union(*por_ot.values()) if por_ot else set()
    entregados={e.componente_id for e in EntregaComponente.query.filter(EntregaComponente.componente_id.in_(todos)).all()} if todos else set()
    rechazados={r.componente_id for r in RechazoEntrega.query.filter(RechazoEntrega.componente_id.in_(todos)).all()} if todos else set()
    for oid in ids:
        recibidos=por_ot[oid]; desp=despachados[oid]&recibidos; conforme=recibidos&entregados; rechazo=recibidos&rechazados
        despacho='DESPACHADA COMPLETA' if recibidos and desp==recibidos else 'DESPACHADA INCOMPLETA' if desp else 'DESPACHO PENDIENTE'
        entrega='ENTREGA RECHAZADA POR CLIENTE' if rechazo else 'ENTREGADA COMPLETA' if recibidos and conforme==recibidos else 'ENTREGADA INCOMPLETA' if conforme else 'RECEPCIÓN PENDIENTE'
        resultado[oid]={'despacho':despacho,'entrega':entrega,'rechazados':len(rechazo),'recibidos':len(recibidos),'despachados':len(desp),'entregados':len(conforme)}
    return resultado

def entrega_estado_ot(ot):
    return estados_logisticos_ots([ot])[ot.id]['entrega']

@app.route('/administracion/control-entregas')
@permiso_required('entregas')
def control_entregas():
    guias=GuiaDespacho.query.filter_by(estado='Despachada').order_by(GuiaDespacho.fecha.desc(),GuiaDespacho.id.desc()).limit(250).all()
    ids={i.componente_id for g in guias for i in g.items}
    entregas={e.componente_id:e for e in EntregaComponente.query.filter(EntregaComponente.componente_id.in_(ids)).all()} if ids else {}
    ots={o.id:o for o in OT.query.filter(OT.id.in_({i.ot_id for g in guias for i in g.items})).all()} if guias else {}
    componentes={c.id:c for c in OTComponente.query.filter(OTComponente.id.in_(ids)).all()} if ids else {}
    rechazos={r.componente_id:r for r in RechazoEntrega.query.filter(RechazoEntrega.componente_id.in_(ids)).all()} if ids else {}
    return render_template('control_entregas.html',guias=guias,entregas=entregas,rechazos=rechazos,ots=ots,componentes=componentes,estados=estados_logisticos_ots(list(ots.values())),hoy=date.today().isoformat())

@app.route('/administracion/control-entregas/<int:item_id>/confirmar',methods=['POST'])
@permiso_required('entregas')
def entrega_confirmar(item_id):
    item=db.session.get(GuiaDespachoItem,item_id) or abort(404)
    if item.guia.estado!='Despachada': abort(400)
    if RechazoEntrega.query.filter_by(componente_id=item.componente_id).first():
        flash('El componente tiene un rechazo vigente. Administración debe resolverlo antes de confirmar entrega.'); return redirect(url_for('control_entregas'))
    if EntregaComponente.query.filter_by(componente_id=item.componente_id).first():
        flash('Este componente ya fue entregado.'); return redirect(url_for('control_entregas'))
    recibido=(request.form.get('recibido_por') or '').strip()
    if not recibido:
        flash('Indique quién recibió el componente.'); return redirect(url_for('control_entregas'))
    try: fecha=date.fromisoformat(request.form.get('fecha_entrega') or '')
    except ValueError:
        flash('Fecha de entrega inválida.'); return redirect(url_for('control_entregas'))
    if fecha<item.guia.fecha or fecha>date.today():
        flash('La fecha de entrega debe estar entre el despacho y hoy.'); return redirect(url_for('control_entregas'))
    guia_sii=(request.form.get('guia_sii') or '').strip()
    if guia_sii and not re.fullmatch(r'[0-9]{1,40}',guia_sii):
        flash('La guía SII debe contener solo números (máximo 40).'); return redirect(url_for('control_entregas'))
    db.session.add(EntregaComponente(guia_sii=guia_sii or None,componente_id=item.componente_id,guia_item_id=item.id,confirmado_por=usuario_actual().id,fecha_entrega=fecha,recibido_por=recibido[:160],observacion=(request.form.get('observacion') or '').strip()[:1000]))
    db.session.commit()
    audit('Entrega confirmada',f'{item.guia.numero} componente={item.componente_id} recibe={recibido} fecha={fecha} guia_sii={guia_sii}')
    flash('Entrega confirmada. El componente queda excluido de futuros despachos.'); return redirect(url_for('control_entregas'))

@app.route('/administracion/control-entregas/<int:item_id>/editar',methods=['POST'])
@permiso_required('entregas')
def entrega_editar(item_id):
    item=db.session.get(GuiaDespachoItem,item_id) or abort(404)
    if item.guia.estado!='Despachada': abort(400)
    entrega=EntregaComponente.query.filter_by(componente_id=item.componente_id,guia_item_id=item.id).with_for_update().first() or abort(404)
    recibido=(request.form.get('recibido_por') or '').strip()
    guia=(request.form.get('guia_sii') or '').strip()
    try: fecha=date.fromisoformat(request.form.get('fecha_entrega') or '')
    except ValueError:
        flash('Fecha de entrega inválida.'); return redirect(url_for('control_entregas'))
    if not recibido or len(recibido)>160 or fecha<item.guia.fecha or fecha>date.today() or (guia and not re.fullmatch(r'[0-9]{1,40}',guia)):
        flash('Revise el nombre, fecha y número de guía SII.'); return redirect(url_for('control_entregas'))
    anterior={'guia_sii':entrega.guia_sii,'recibido_por':entrega.recibido_por,'fecha':entrega.fecha_entrega.isoformat()}
    nuevo={'guia_sii':guia or None,'recibido_por':recibido,'fecha':fecha.isoformat()}
    if anterior!=nuevo:
        entrega.guia_sii=guia or None; entrega.recibido_por=recibido; entrega.fecha_entrega=fecha
        audit('Datos de entrega modificados',json.dumps({'guia_interna':item.guia.numero,'componente':item.componente_id,'anterior':anterior,'nuevo':nuevo},ensure_ascii=False))
    flash('Datos de entrega guardados sin cambiar su estado.'); return redirect(url_for('control_entregas'))

@app.route('/administracion/control-entregas/<int:item_id>/revertir',methods=['POST'])
@permiso_required('entregas')
def entrega_revertir(item_id):
    if not usuario_actual().es_admin: abort(403)
    item=db.session.get(GuiaDespachoItem,item_id) or abort(404)
    entrega=EntregaComponente.query.filter_by(componente_id=item.componente_id,guia_item_id=item.id).first() or abort(404)
    motivo=(request.form.get('motivo') or '').strip()
    if len(motivo)<8:
        flash('La reversión requiere un motivo de al menos 8 caracteres.'); return redirect(url_for('control_entregas'))
    detalle=f'{item.guia.numero} componente={item.componente_id} entrega={entrega.fecha_entrega} motivo={motivo[:500]}'
    db.session.delete(entrega); db.session.commit(); audit('Entrega revertida por administrador',detalle)
    flash('Entrega revertida; se conserva registro de auditoría.'); return redirect(url_for('control_entregas'))

@app.route('/administracion/control-entregas/<int:item_id>/rechazar',methods=['POST'])
@permiso_required('entregas')
def entrega_rechazar(item_id):
    item=db.session.get(GuiaDespachoItem,item_id) or abort(404)
    if item.guia.estado!='Despachada': abort(400)
    if EntregaComponente.query.filter_by(componente_id=item.componente_id).first() or RechazoEntrega.query.filter_by(componente_id=item.componente_id).first():
        flash('El componente ya tiene recepción o rechazo registrado.'); return redirect(url_for('control_entregas'))
    representante=(request.form.get('recibido_por') or '').strip()
    motivo=(request.form.get('motivo') or '').strip()
    try: fecha=date.fromisoformat(request.form.get('fecha_entrega') or '')
    except ValueError:
        flash('Fecha inválida.'); return redirect(url_for('control_entregas'))
    if not representante or len(motivo)<8 or fecha<item.guia.fecha or fecha>date.today():
        flash('Indique representante, motivo de al menos 8 caracteres y fecha válida.'); return redirect(url_for('control_entregas'))
    db.session.add(RechazoEntrega(componente_id=item.componente_id,guia_item_id=item.id,fecha=fecha,cliente_representante=representante[:160],motivo=motivo[:2000],registrado_por=usuario_actual().id))
    db.session.commit()
    audit('Entrega rechazada por cliente',f'{item.guia.numero} componente={item.componente_id} representante={representante} motivo={motivo[:500]}')
    flash('Rechazo registrado; el componente permanece bloqueado para nuevos despachos.'); return redirect(url_for('control_entregas'))

@app.route('/administracion/control-entregas/<int:item_id>/revertir-rechazo',methods=['POST'])
@permiso_required('entregas')
def entrega_revertir_rechazo(item_id):
    if not usuario_actual().es_admin: abort(403)
    item=db.session.get(GuiaDespachoItem,item_id) or abort(404)
    rechazo=RechazoEntrega.query.filter_by(componente_id=item.componente_id,guia_item_id=item.id).first() or abort(404)
    motivo=(request.form.get('motivo') or '').strip()
    if len(motivo)<8:
        flash('Indique motivo de corrección de al menos 8 caracteres.'); return redirect(url_for('control_entregas'))
    db.session.delete(rechazo); db.session.commit()
    audit('Rechazo revertido por administrador',f'{item.guia.numero} componente={item.componente_id} motivo={motivo[:500]}')
    flash('Rechazo revertido. Se conserva auditoría.'); return redirect(url_for('control_entregas'))

@app.route('/guias-despacho')
@permiso_required('despacho')
def guias_despacho():
    guias=GuiaDespacho.query.order_by(GuiaDespacho.id.desc()).limit(250).all()
    return render_template('guias_despacho.html',guias=guias)

@app.route('/guias-despacho/nueva',methods=['GET','POST'])
@permiso_required('despacho')
def guia_nueva():
    clientes=sorted({o.cliente for o in OT.query.all() if o.cliente})
    cliente=(request.values.get('cliente') or '').strip()
    ot_inicial=request.args.get('ot_id',type=int)
    if ot_inicial and not cliente:
        origen=db.session.get(OT,ot_inicial)
        if origen: cliente=origen.cliente
    if request.method=='POST':
        if cliente not in clientes: abort(400)
        ids=set()
        try: ids={int(x) for x in request.form.getlist('componentes')}
        except ValueError: abort(400)
        disponibles={c.id:(ot,c) for ot,cs in gd_disponibles(cliente) for c in cs}
        if not ids or not ids.issubset(disponibles):
            flash('Seleccione componentes disponibles de un mismo cliente.'); return redirect(url_for('guia_nueva',cliente=cliente))
        if any(not gd_informe_terminado(disponibles[cid][0]) for cid in ids):
            flash('Debe terminar el Informe de Salida de cada OT seleccionada.'); return redirect(url_for('guia_nueva',cliente=cliente))
        fecha=date.fromisoformat(request.form.get('fecha') or date.today().isoformat())
        guia=GuiaDespacho(cliente=cliente,fecha=fecha,transporte=(request.form.get('transporte') or '').strip()[:160],creado_por=usuario_actual().id)
        db.session.add(guia); db.session.flush()
        guia.numero=f'GD-{guia.id:06d}'
        for cid in sorted(ids):
            ot,c=disponibles[cid]; db.session.add(GuiaDespachoItem(guia_id=guia.id,ot_id=ot.id,componente_id=cid,cantidad=1))
        db.session.commit(); audit('Guía creada',guia.numero)
        flash('Guía guardada.'); return redirect(url_for('guia_editar',gid=guia.id))
    grupos=gd_disponibles(cliente) if cliente in clientes else []
    return render_template('guia_form.html',guia=None,clientes=clientes,cliente=cliente,grupos=grupos,seleccionados=set(),hoy=date.today().isoformat(),ot_inicial=ot_inicial,editable=True,detalles=[])

@app.route('/guias-despacho/<int:gid>',methods=['GET','POST'])
@permiso_required('despacho')
def guia_editar(gid):
    guia=db.session.get(GuiaDespacho,gid) or abort(404)
    confirmado=guia.estado=='Despachada'
    # Un despacho confirmado solo puede ser corregido por un administrador.
    editable=guia.estado=='Borrador' or (confirmado and usuario_actual().es_admin and not any(EntregaComponente.query.filter_by(componente_id=i.componente_id).first() or RechazoEntrega.query.filter_by(componente_id=i.componente_id).first() for i in guia.items))
    if request.method=='POST':
        if not editable: abort(403)
        try: ids={int(x) for x in request.form.getlist('componentes')}
        except ValueError: abort(400)
        disponibles={c.id:(ot,c) for ot,cs in gd_disponibles(guia.cliente,guia.id if confirmado else None) for c in cs}
        if not ids or not ids.issubset(disponibles):
            flash('Seleccione componentes disponibles. Las OT entregadas y los componentes despachados en otros documentos están bloqueados.')
            return redirect(url_for('guia_editar',gid=gid))
        if any(gd_ot_entregada(disponibles[cid][0]) or not gd_informe_terminado(disponibles[cid][0]) for cid in ids):
            flash('Una OT está entregada o no tiene Informe de Salida terminado.')
            return redirect(url_for('guia_editar',gid=gid))
        try: fecha=date.fromisoformat(request.form.get('fecha') or date.today().isoformat())
        except ValueError:
            flash('Fecha de despacho inválida.'); return redirect(url_for('guia_editar',gid=gid))
        anteriores=sorted(i.componente_id for i in guia.items)
        guia.fecha=fecha
        guia.transporte=(request.form.get('transporte') or '').strip()[:160]
        guia.items.clear(); db.session.flush()
        for cid in sorted(ids):
            ot,c=disponibles[cid]
            guia.items.append(GuiaDespachoItem(ot_id=ot.id,componente_id=cid,cantidad=1))
        db.session.commit()
        audit('Despacho confirmado corregido' if confirmado else 'Guía editada',
              f'{guia.numero}: componentes anteriores={anteriores}; actuales={sorted(ids)}')
        flash('Despacho actualizado; el historial de modificación quedó registrado.' if confirmado else 'Cambios guardados.')
        return redirect(url_for('guia_editar',gid=gid))
    grupos=gd_disponibles(guia.cliente,guia.id if confirmado else None) if editable else []
    seleccionados={i.componente_id for i in guia.items}
    detalles=[(db.session.get(OT,i.ot_id),db.session.get(OTComponente,i.componente_id),i.cantidad) for i in guia.items]
    return render_template('guia_form.html',guia=guia,clientes=[],cliente=guia.cliente,grupos=grupos,
                           seleccionados=seleccionados,hoy=date.today().isoformat(),editable=editable,detalles=detalles)

@app.route('/guias-despacho/<int:gid>/estado',methods=['POST'])
@permiso_required('despacho')
def guia_estado(gid):
    guia=db.session.get(GuiaDespacho,gid) or abort(404)
    accion=request.form.get('accion')
    if guia.estado!='Borrador' or accion not in ('Despachada','Anulada'): abort(403)
    if accion=='Despachada':
        if any(gd_ot_entregada(db.session.get(OT,i.ot_id)) or not gd_informe_terminado(db.session.get(OT,i.ot_id)) for i in guia.items):
            flash('No se puede despachar: alguna OT está Entregada o no tiene Informe de Salida terminado.'); return redirect(url_for('guia_editar',gid=gid))
        ocupados={r[0] for r in db.session.query(GuiaDespachoItem.componente_id).join(GuiaDespacho).filter(GuiaDespacho.estado=='Despachada').all()}
        rechazados={r[0] for r in db.session.query(RechazoEntrega.componente_id).all()}
        entregados={r[0] for r in db.session.query(EntregaComponente.componente_id).all()}
        if not guia.items or any(i.componente_id in ocupados or i.componente_id in rechazados or i.componente_id in entregados for i in guia.items):
            flash('Hay componentes ya despachados. Revise antes de confirmar.'); return redirect(url_for('guia_editar',gid=gid))
    guia.estado=accion; db.session.commit(); audit('Estado guía',f'{guia.numero}: {accion}')
    flash('Estado actualizado.'); return redirect(url_for('guia_editar',gid=gid))

@app.route('/guias-despacho/<int:gid>/pdf')
@permiso_required('despacho')
def guia_pdf(gid):
    guia=db.session.get(GuiaDespacho,gid) or abort(404)
    buf=BytesIO(); doc=SimpleDocTemplate(buf,pagesize=A4,leftMargin=35,rightMargin=35,topMargin=35,bottomMargin=35)
    styles=getSampleStyleSheet(); story=[]
    story.append(Paragraph('<font color="#12577D"><b>INGEPRO · DIVISIÓN MAESTRANZA</b></font>',styles['Heading2']))
    story.append(Paragraph('<b>FORMULARIO INTERNO DE CONTROL DE DESPACHO</b>',styles['Heading3']))
    for k,v in [('N.º formulario',guia.numero),('Fecha',guia.fecha.strftime('%d-%m-%Y')),('Cliente',guia.cliente),('Transporte / patente',guia.transporte or '—'),('Estado',guia.estado)]:
        story.append(Paragraph(f'<b>{k}:</b> {xml_escape(str(v))}',styles['Normal']))
    story.append(Spacer(1,14))
    filas=[['OT INGEPRO','EQUIPO','COMPONENTE','CANT.']]
    for item in sorted(guia.items,key=lambda x:(x.ot_id,x.componente_id)):
        ot=db.session.get(OT,item.ot_id); c=db.session.get(OTComponente,item.componente_id)
        filas.append([xml_escape(ot.numero if ot else '—'),Paragraph(xml_escape(ot.equipo if ot else '—'),styles['Normal']),Paragraph(xml_escape(c.nombre if c else '—'),styles['Normal']),str(item.cantidad)])
    t=Table(filas,colWidths=[85,155,240,44],repeatRows=1,hAlign='LEFT')
    t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#E6EFF5')),('GRID',(0,0),(-1,-1),.5,colors.HexColor('#B4C1CD')),('VALIGN',(0,0),(-1,-1),'MIDDLE'),('FONTSIZE',(0,0),(-1,-1),8),('TOPPADDING',(0,0),(-1,-1),7),('BOTTOMPADDING',(0,0),(-1,-1),7)]))
    story.extend([t,Spacer(1,15),Paragraph('<b>VERIFICACIÓN DE CARGA</b>',styles['Normal']),Paragraph('[  ] Componentes y cantidades revisados    [  ] Identificación de OT verificada',styles['Normal']),Paragraph('[  ] Estado y embalaje revisados    [  ] Documentación de traslado verificada',styles['Normal']),Spacer(1,24),Paragraph('_________________________                       _________________________',styles['Normal']),Paragraph('Entrega INGEPRO                                                    Recibe conforme',styles['Normal']),Spacer(1,18),Paragraph('<font color="#64748B">Documento interno de entrega. No constituye guía de despacho electrónica tributaria del SII.</font>',styles['Normal'])])
    doc.build(story); buf.seek(0)
    return send_file(buf,mimetype='application/pdf',as_attachment=True,download_name=f'{guia.numero}.pdf')

@app.route('/maestros/componentes/<int:cid>/reparaciones',methods=['GET','POST'])
@permiso_required('maestros')
def maestro_reparaciones(cid):
    c=db.session.get(ComponenteModelo,cid) or abort(404)
    if request.method=='POST':
        r=ReparacionMaestra(componente_modelo_id=c.id,nombre=request.form['nombre'].strip(),descripcion=request.form.get('descripcion','').strip(),proceso=request.form.get('proceso','').strip(),hh_estimadas=float(request.form.get('hh_estimadas') or 0),recurso=request.form.get('recurso','').strip(),maquina=request.form.get('maquina','').strip(),secuencia=int(request.form.get('secuencia') or 0))
        db.session.add(r); db.session.commit(); audit('Reparación maestra creada',f'{c.nombre}: {r.nombre}'); flash('Reparación agregada al componente.'); return redirect(url_for('maestro_reparaciones',cid=c.id))
    return render_template('maestro_reparaciones.html',componente=c,reparaciones=ReparacionMaestra.query.filter_by(componente_modelo_id=c.id).order_by(ReparacionMaestra.secuencia,ReparacionMaestra.id).all(),origenes=ComponenteModelo.query.filter(ComponenteModelo.id!=c.id).order_by(ComponenteModelo.nombre,ComponenteModelo.id).all())

# V7.79: operaciones seguras del maestro; nunca cambian componente_modelo_id de una etapa existente.
@app.route('/maestros/componentes/<int:cid>/reparaciones/<int:rid>/editar', methods=['POST'])
@permiso_required('maestros')
def maestro_reparacion_editar(cid,rid):
    r=ReparacionMaestra.query.filter_by(id=rid,componente_modelo_id=cid).first_or_404()
    nombre=(request.form.get('nombre') or '').strip()
    if not nombre:
        flash('La etapa debe tener un nombre.')
        return redirect(url_for('maestro_reparaciones',cid=cid))
    try:
        horas=float(request.form.get('hh_estimadas') or 0)
        secuencia=int(request.form.get('secuencia') or 0)
        if not math.isfinite(horas) or horas<0 or secuencia<0: raise ValueError()
    except (ValueError,TypeError):
        flash('Revise las horas y la secuencia.')
        return redirect(url_for('maestro_reparaciones',cid=cid))
    r.nombre=nombre[:180]
    r.descripcion=(request.form.get('descripcion') or '').strip()
    r.proceso=(request.form.get('proceso') or '').strip()[:100]
    r.hh_estimadas=horas
    r.secuencia=secuencia
    r.recurso=(request.form.get('recurso') or '').strip()[:100]
    r.maquina=(request.form.get('maquina') or '').strip()[:120]
    db.session.commit()
    audit('Etapa maestra editada',f'Componente {cid}, etapa {rid}')
    flash('Etapa actualizada sin cambiar de componente.')
    return redirect(url_for('maestro_reparaciones',cid=cid))

@app.route('/maestros/componentes/<int:cid>/reparaciones/<int:rid>/eliminar', methods=['POST'])
@permiso_required('maestros')
def maestro_reparacion_eliminar(cid,rid):
    r=ReparacionMaestra.query.filter_by(id=rid,componente_modelo_id=cid).first_or_404()
    # Desactivación reversible: evita romper OT, planificación, checklist o producción.
    r.activo=False
    db.session.commit()
    audit('Etapa maestra desactivada',f'Componente {cid}, etapa {rid}')
    flash('Etapa desactivada. No se eliminó su historial; puede reactivarla.')
    return redirect(url_for('maestro_reparaciones',cid=cid))

@app.route('/maestros/componentes/<int:cid>/reparaciones/copiar',methods=['GET','POST'])
@permiso_required('maestros')
def maestro_reparaciones_copiar(cid):
    destino=db.session.get(ComponenteModelo,cid) or abort(404)
    origen_id=request.values.get('origen_id',type=int)
    origen=db.session.get(ComponenteModelo,origen_id) if origen_id else None
    if origen_id and (origen is None or origen.id==destino.id): abort(400)
    etapas=ReparacionMaestra.query.filter_by(componente_modelo_id=origen.id,activo=True).order_by(ReparacionMaestra.secuencia,ReparacionMaestra.id).all() if origen else []
    existentes={unicodedata.normalize('NFKD',(r.nombre or '').strip()).encode('ascii','ignore').decode().casefold():r for r in ReparacionMaestra.query.filter_by(componente_modelo_id=cid).all()}
    if request.method=='POST':
        if not origen: abort(400)
        seleccionados=set(request.form.getlist('etapas'))
        validos={str(r.id):r for r in etapas}
        if not seleccionados or not seleccionados.issubset(validos):
            flash('Seleccione etapas válidas del componente de origen.')
            return redirect(url_for('maestro_reparaciones_copiar',cid=cid,origen_id=origen.id))
        nuevos=0; omitidos=0
        for rid in seleccionados:
            r=validos[rid]
            clave=unicodedata.normalize('NFKD',(r.nombre or '').strip()).encode('ascii','ignore').decode().casefold()
            if clave in existentes:
                omitidos+=1; continue
            copia=ReparacionMaestra(componente_modelo_id=cid,nombre=r.nombre,descripcion=r.descripcion,proceso=r.proceso,hh_estimadas=r.hh_estimadas,recurso=r.recurso,maquina=r.maquina,secuencia=r.secuencia,activo=True)
            db.session.add(copia)
            existentes[clave]=copia
            nuevos+=1
        db.session.commit()
        audit('Etapas copiadas entre componentes',f'Origen {origen.id}, destino {cid}, nuevas {nuevos}, omitidas {omitidos}')
        flash(f'{nuevos} etapas copiadas; {omitidos} ya existían. Los originales no se modificaron.')
        return redirect(url_for('maestro_reparaciones',cid=cid))
    return render_template('maestro_reparaciones_copiar.html',destino=destino,origen=origen,etapas=etapas,existentes=existentes,origenes=ComponenteModelo.query.filter(ComponenteModelo.id!=cid).order_by(ComponenteModelo.nombre,ComponenteModelo.id).all())

CPR_112A20_TAREAS = [
 'ARENADO Y PINTURA ANTICORROSIVA','RETIRO DE PERNOS CORTADOS',
 'MECANIZADO ALOJAMIENTO RETEN','FABRICACION Y MONTAJE CAMISA ALOJAMIENTO RETEN',
 'PREMECANIZADO CAMISAS','MECANIZADO ALOJAMIENTO 02',
 'FABRICACION E INSTALACIÓN DE CAMISAS','REPARAR HILOS CON INSERTO',
 'CONTROL DE CALIDAD ALOJAMIENTO Y RETEN','LIMPIEZA PINTURA',
 'REPASO DE HILOS','CHECK LIST']

@app.route('/maestros/componentes/<int:cid>/cargar-cpr-112a20',methods=['POST'])
@permiso_required('maestros')
def cargar_cpr_112a20(cid):
    c=db.session.get(ComponenteModelo,cid) or abort(404)
    if 'CPR' not in c.nombre.upper() and 'RODAMIENTO' not in c.nombre.upper():
        flash('Esta plantilla solo corresponde a componentes CPR / cuerpo de rodamientos.')
        return redirect(url_for('maestro_reparaciones',cid=cid))
    existentes={r.nombre.strip().upper() for r in ReparacionMaestra.query.filter_by(componente_modelo_id=cid).all()}
    nuevos=0
    for n,nombre in enumerate(CPR_112A20_TAREAS,1):
        if nombre.upper() not in existentes:
            db.session.add(ReparacionMaestra(componente_modelo_id=cid,nombre=nombre,secuencia=n,activo=True))
            nuevos+=1
    db.session.commit()
    flash(f'Plantilla CPR 112A20: {nuevos} tareas nuevas. Revise horas y recursos antes de cotizar.')
    return redirect(url_for('maestro_reparaciones',cid=cid))

@app.route('/ot/<int:ot_id>/reparaciones',methods=['GET','POST'])
@permiso_required('diagnostico')
def ot_reparaciones(ot_id):
    ot=db.session.get(OT,ot_id) or abort(404)
    componentes=[c for c in ot.componentes_detalle if (c.condicion_ingreso or '').strip().lower()=='recibido']
    disponibles={c.id:ReparacionMaestra.query.filter_by(componente_modelo_id=c.componente_modelo_id,activo=True).order_by(ReparacionMaestra.secuencia,ReparacionMaestra.id).all() if c.componente_modelo_id else [] for c in componentes}
    if request.method=='POST':
        permitidos={(c.id,r.id) for c in componentes for r in disponibles[c.id]}
        marcados=set()
        for valor in request.form.getlist('reparacion'):
            try: cid,rid=map(int,valor.split(':'))
            except (ValueError,TypeError): abort(400)
            if (cid,rid) not in permitidos: abort(400)
            marcados.add((cid,rid))
        existentes=OTReparacionSeleccionada.query.filter_by(ot_id=ot.id).all()
        for x in existentes:
            if (x.ot_componente_id,x.reparacion_maestra_id) not in marcados:
                if PlanActividad.query.filter_by(ot_id=ot.id,ot_componente_id=x.ot_componente_id,reparacion_maestra_id=x.reparacion_maestra_id).first():
                    flash('Una tarea ya planificada no puede desmarcarse; elimine o reprograme primero su actividad.')
                    return redirect(url_for('ot_reparaciones',ot_id=ot.id))
                db.session.delete(x)
        prev={(x.ot_componente_id,x.reparacion_maestra_id) for x in existentes}
        for cid,rid in marcados-prev:
            db.session.add(OTReparacionSeleccionada(ot_id=ot.id,ot_componente_id=cid,reparacion_maestra_id=rid))
        db.session.commit(); flash('Reparaciones necesarias guardadas para esta OT.')
        return redirect(url_for('ot_reparaciones',ot_id=ot.id))
    seleccionadas={(x.ot_componente_id,x.reparacion_maestra_id) for x in OTReparacionSeleccionada.query.filter_by(ot_id=ot.id).all()}
    return render_template('ot_reparaciones.html',ot=ot,componentes=componentes,disponibles=disponibles,seleccionadas=seleccionadas)

@app.route('/maestros/reparaciones/<int:rid>/estado',methods=['POST'])
@permiso_required('maestros')
def reparacion_estado(rid):
    r=db.session.get(ReparacionMaestra,rid) or abort(404); r.activo=not r.activo; db.session.commit(); return redirect(url_for('maestro_reparaciones',cid=r.componente_modelo_id))

def operarios_planificables():
    return Usuario.query.filter_by(activo=True, disponible_planificacion=True).order_by(Usuario.nombre).all()

def horas_ocupadas(usuario_id, dia, excluir_id=None):
    q=PlanActividad.query.filter(PlanActividad.usuario_id==usuario_id, PlanActividad.fecha_inicio<=dia, PlanActividad.fecha_fin>=dia)
    if excluir_id: q=q.filter(PlanActividad.id!=excluir_id)
    return sum(a.horas_dia or 0 for a in q.all() if a.estado!='Terminada') + app.extensions['fab_otf']['ocupadas'](usuario_id,dia)

def limite_horas_dia(dia):
    """Jornada ordinaria: lunes y martes 9h; miércoles a viernes 8h.
    Los límites provisionales de sábado y domingo se mantienen sin cambios
    hasta acordar una política de fin de semana y horas extraordinarias.
    """
    return 9.0 if dia.weekday() in (0, 1) else 8.0


app.jinja_env.globals['limite_horas_dia'] = limite_horas_dia
app.jinja_env.globals['fecha_dia'] = date

def validar_cupo(usuario, fi, ff, horas, excluir_id=None):
    if not usuario or not usuario.activo or not usuario.disponible_planificacion: return 'Seleccione un trabajador operativo habilitado.'
    if ff<fi or horas<=0: return 'Verifique las fechas y horas de la actividad.'
    if db.engine.dialect.name=='postgresql':
        db.session.execute(db.text('SELECT pg_advisory_xact_lock(815, :uid)'), {'uid':usuario.id})
    dia=fi
    while dia<=ff:
        libres=max(0,limite_horas_dia(dia)-horas_ocupadas(usuario.id,dia,excluir_id))
        if horas>libres+0.0001:
            return f'{usuario.nombre}: el {dia.strftime("%d/%m/%Y")} solo tiene {libres:g} horas disponibles.'
        dia+=timedelta(days=1)
    return None

@app.route('/api/planificacion/disponibilidad')
@permiso_required('planificacion')
def api_plan_disponibilidad():
    try:
        uid=int(request.args.get('usuario_id') or 0); dia=date.fromisoformat(request.args['fecha']); excluir=int(request.args.get('excluir_id') or 0)
    except (ValueError,KeyError): return jsonify({'error':'Parámetros inválidos'}),400
    usuario=db.session.get(Usuario,uid)
    if not usuario or not usuario.activo or not usuario.disponible_planificacion: return jsonify({'error':'Trabajador no habilitado'}),400
    ocupadas=horas_ocupadas(uid,dia,excluir or None)
    return jsonify({'ocupadas':ocupadas,'limite':limite_horas_dia(dia),'disponibles':max(0,limite_horas_dia(dia)-ocupadas),'fecha':dia.isoformat()})

def asignaciones_reparacion(ot_id, componente_id, reparacion):
    """Incluye actividades antiguas sin FK al maestro, por nombre exacto normalizado."""
    import unicodedata
    def normalizar(valor):
        texto=unicodedata.normalize('NFKD', (valor or '').strip().casefold())
        return ' '.join(''.join(c for c in texto if not unicodedata.combining(c)).split())
    nombre=normalizar(reparacion.nombre)
    registros=PlanActividad.query.filter_by(ot_id=ot_id,ot_componente_id=componente_id).all()
    return [a for a in registros if a.reparacion_maestra_id==reparacion.id or
            (a.reparacion_maestra_id is None and normalizar(a.tarea)==nombre)]

@app.route('/gerencia')
@login_required
def gerencia():
    # Información sensible comercial: únicamente administradores o usuarios con permiso de cotizaciones.
    if not (usuario_actual().es_admin or usuario_actual().puede('cotizaciones')): abort(403)
    ots=OT.query.order_by(OT.fecha.desc(), OT.id.desc()).all()
    cotizaciones=Cotizacion.query.filter(Cotizacion.estado!='Anulada').order_by(Cotizacion.id.desc()).all()
    cot_por_ot={}
    for q in cotizaciones: cot_por_ot.setdefault(q.ot_id,q)
    actividades=PlanActividad.query.order_by(PlanActividad.fecha_inicio,PlanActividad.id).all()
    act_por_ot={}
    for a in actividades: act_por_ot.setdefault(a.ot_id,[]).append(a)
    no_aplica=PlanNoAplica.query.all()
    no_aplica_por_comp={}
    for n in no_aplica: no_aplica_por_comp.setdefault(n.ot_componente_id,set()).add(n.reparacion_maestra_id)
    filas=[]
    for ot in ots:
        q=cot_por_ot.get(ot.id)
        actividades_ot=act_por_ot.get(ot.id,[])
        componentes=[]
        for comp in ot.componentes_detalle:
            if (comp.condicion_ingreso or '').strip().casefold()=='no recibido': continue
            tareas=[a for a in actividades_ot if a.ot_componente_id==comp.id]
            etapas={}
            for a in tareas:
                key=a.reparacion_maestra_id or ('manual', (a.tarea or '').strip().casefold())
                etapa=etapas.setdefault(key,{'nombre':a.reparacion.nombre if a.reparacion else (a.tarea or 'Actividad sin descripción'),'asignaciones':[],'estados':set()})
                etapa['asignaciones'].append(a)
                etapa['estados'].add((a.estado or 'Planificada').strip().casefold())
            maestras=ReparacionMaestra.query.filter_by(componente_modelo_id=comp.componente_modelo_id,activo=True).order_by(ReparacionMaestra.secuencia,ReparacionMaestra.id).all() if comp.componente_modelo_id else []
            ignoradas=no_aplica_por_comp.get(comp.id,set())
            for m in maestras:
                if m.id in ignoradas: continue
                etapas.setdefault(m.id,{'nombre':m.nombre,'asignaciones':[],'estados':set()})
            finalizadas=sum(1 for e in etapas.values() if e['asignaciones'] and e['estados'] and e['estados'].issubset({'finalizada','finalizado','terminada','terminado','completada','completado'}))
            activas=sum(1 for e in etapas.values() if e['asignaciones'])
            if not etapas: estado='Sin programación'
            elif finalizadas==len(etapas): estado='Finalizada'
            elif any(('ejecuci' in estado or estado=='en proceso') for e in etapas.values() for estado in e['estados']): estado='En ejecución'
            elif activas: estado='Programada'
            else: estado='Sin programación'
            componentes.append({'componente':comp,'etapas':list(etapas.values()),'estado':estado,'avance':round(finalizadas/len(etapas)*100) if etapas else 0,'programadas':activas,'total':len(etapas)})
        if not componentes and actividades_ot:
            # Actividades antiguas sin componente vinculado: no ocultarlas.
            etapas=[{'nombre':a.reparacion.nombre if a.reparacion else a.tarea,'asignaciones':[a]} for a in actividades_ot if not a.ot_componente_id]
            if etapas: componentes.append({'componente':None,'etapas':etapas,'estado':'Programada','avance':0,'programadas':len(etapas),'total':len(etapas)})
        total=sum(c['total'] for c in componentes)
        final=sum(round(c['avance']*c['total']/100) for c in componentes)
        etapa_actual=next((e['nombre'] for c in componentes for e in c['etapas'] if e['asignaciones'] and not all((a.estado or '').strip().casefold() in ('finalizada','finalizado','terminada','terminado','completada','completado') for a in e['asignaciones'])), None)
        if not etapa_actual: etapa_actual='Sin programación' if not actividades_ot else ('Finalizada' if total and final==total else 'Ver componentes')
        filas.append({'ot':ot,'cot':q,'componentes':componentes,'etapa_actual':etapa_actual,'avance':round(final/total*100) if total else 0,'plan_estado':('Finalizada' if total and final==total else 'En ejecución' if any(c['estado']=='En ejecución' for c in componentes) else 'Programada' if actividades_ot else 'Sin programación')})
    return render_template('gerencia.html',filas=filas)

@app.route('/planificacion',methods=['GET','POST'])
@app.route('/planificacion/detalle',methods=['GET','POST'])
@app.route('/planificacion/administracion',methods=['GET','POST'])
@permiso_required('planificacion')
def planificacion():
    if request.method=='GET' and request.path.rstrip('/') in ('/planificacion', '/planificacion/detalle'):
        return redirect(url_for('planificacion_gantt', **{k:request.args[k] for k in ('mes','anio') if k in request.args}))
    hoy=date.today(); mes=int(request.args.get('mes') or hoy.month); anio=int(request.args.get('anio') or hoy.year)
    if request.method=='POST':
        ot=db.session.get(OT,int(request.form['ot_id'])) or abort(404)
        q_activa=Cotizacion.query.filter(Cotizacion.ot_id==ot.id,Cotizacion.estado=='Aprobada').first()
        if not q_activa:
            flash('La OT requiere una cotización aprobada para planificar trabajos.')
            return redirect(url_for('ver_ot',ot_id=ot.id))
        comp_id=int(request.form.get('ot_componente_id') or 0) or None; rep_id=int(request.form.get('reparacion_maestra_id') or 0) or None
        rep=db.session.get(ReparacionMaestra,rep_id) if rep_id else None
        tarea=(rep.nombre if rep else '').strip(); fi=datetime.strptime(request.form['fecha_inicio'],'%Y-%m-%d').date(); ff=datetime.strptime(request.form['fecha_fin'],'%Y-%m-%d').date()
        try: horas=float(request.form.get('horas_dia') or 0)
        except ValueError: horas=0
        usuario=db.session.get(Usuario,int(request.form.get('usuario_id') or 0))
        error=validar_cupo(usuario,fi,ff,horas)
        if error: flash(error); return redirect(url_for('planificacion',mes=fi.month,anio=fi.year))
        if not comp_id or not OTComponente.query.filter_by(id=comp_id,ot_id=ot.id,condicion_ingreso='Recibido').first():
            flash('Solo puede planificar componentes marcados como Recibido en el despiece de la OT.')
            return redirect(url_for('planificacion',mes=fi.month,anio=fi.year))
        comp=db.session.get(OTComponente,comp_id)
        if not rep or not comp or rep.componente_modelo_id!=comp.componente_modelo_id or not rep.activo:
            flash('Seleccione una reparación activa del maestro correspondiente al componente.')
            return redirect(url_for('planificacion',mes=fi.month,anio=fi.year))
        if PlanNoAplica.query.filter_by(ot_id=ot.id,ot_componente_id=comp_id,reparacion_maestra_id=rep_id).first():
            flash('Esta reparación está marcada como No aplica. Revierta ese estado antes de programar.')
            return redirect(url_for('planificacion',mes=fi.month,anio=fi.year))
        seleccion=OTReparacionSeleccionada.query.filter_by(ot_id=ot.id,ot_componente_id=comp_id,reparacion_maestra_id=rep_id).first()
        if not seleccion:
            db.session.add(OTReparacionSeleccionada(ot_id=ot.id,ot_componente_id=comp_id,reparacion_maestra_id=rep_id))
        # HH del maestro: referencia técnica, nunca límite de programación.
        # La capacidad real del trabajador ya fue validada con validar_cupo().
        if not tarea: flash('Indique una tarea.'); return redirect(url_for('planificacion',mes=fi.month,anio=fi.year))
        a=PlanActividad(ot_id=ot.id,ot_componente_id=comp_id,reparacion_maestra_id=rep_id,usuario_id=int(request.form['usuario_id']),tarea=tarea,fecha_inicio=fi,fecha_fin=ff,horas_dia=horas,estado=request.form.get('estado','Planificada'),observacion=request.form.get('observacion','').strip())
        db.session.add(a); db.session.commit(); audit('Actividad planificada',f'{ot.numero}: {tarea}'); return redirect(url_for('planificacion',mes=fi.month,anio=fi.year))
    import calendar
    ndias=calendar.monthrange(anio,mes)[1]; dias=list(range(1,ndias+1)); inicio=date(anio,mes,1); fin=date(anio,mes,ndias)
    actividades=PlanActividad.query.filter(PlanActividad.fecha_inicio<=fin,PlanActividad.fecha_fin>=inicio).order_by(PlanActividad.fecha_inicio,PlanActividad.id).all()
    usuarios=operarios_planificables()
    usuarios_pendientes=Usuario.query.filter_by(activo=True,disponible_planificacion=False).order_by(Usuario.nombre).all()
    # La aprobación puede constar en la OT o en su cotización activa.
    # No limitar el listado a una sola coincidencia literal ni a la primera OT.
    aprobadas=[]
    for ot in OT.query.order_by(OT.fecha.desc()).all():
        q=Cotizacion.query.filter(Cotizacion.ot_id==ot.id, Cotizacion.estado!='Anulada').order_by(Cotizacion.id.desc()).first()
        estado_cot=(q.estado or '').strip().casefold() if q else ''
        estado_ot=(ot.aprobacion or '').strip().casefold()
        # Una cotización expresamente rechazada no puede programarse.
        if estado_cot=='rechazada':
            continue
        if estado_cot in ('aprobada','aprobado') or (q and estado_ot in ('aprobada','aprobado')):
            aprobadas.append(ot)
    carga={u.id:{d:0 for d in dias} for u in usuarios}
    for a in actividades:
        d=max(a.fecha_inicio,inicio)
        while d<=min(a.fecha_fin,fin):
            if d.day in carga.get(a.usuario_id,{}): carga[a.usuario_id][d.day]+=a.horas_dia or 0
            d+=timedelta(days=1)
    # Resumen compacto: agrupar por OT, componente, etapa y responsable.
    # Conservar asignaciones independientes para edición y auditoría.
    resumen={}
    for a in sorted(actividades, key=lambda x:(x.ot.numero if x.ot else '', x.componente.nombre if x.componente else '', x.fecha_inicio, x.id)):
        ot_key=(a.ot_id, a.ot.numero if a.ot else 'OT sin número')
        comp_key=(a.ot_componente_id or 0, a.componente.nombre if a.componente else 'Sin componente')
        nombre_maestro=(a.reparacion.nombre or '').strip() if a.reparacion else ''
        nombre_manual=(a.tarea or '').strip()
        # No atribuir automáticamente tareas antiguas a una reparación distinta.
        nombre=nombre_maestro or nombre_manual or f'Actividad histórica #{a.id} (sin descripción)'
        etapa_key=(a.reparacion_maestra_id or 0, nombre)
        por_etapa=resumen.setdefault(ot_key,{}).setdefault(comp_key,{}).setdefault(etapa_key,{})
        grupo=por_etapa.setdefault(a.usuario_id,{'responsable':a.responsable,'asignaciones':[],'horas_por_dia':{},'total_hh':0})
        grupo['asignaciones'].append(a)
        dia=max(a.fecha_inicio,inicio)
        while dia<=min(a.fecha_fin,fin):
            grupo['horas_por_dia'][dia.day]=grupo['horas_por_dia'].get(dia.day,0)+(a.horas_dia or 0)
            grupo['total_hh']+=(a.horas_dia or 0)
            dia+=timedelta(days=1)
    return render_template('planificacion.html',mes=mes,anio=anio,dias=dias,actividades=actividades,usuarios=usuarios,usuarios_pendientes=usuarios_pendientes,ots=aprobadas,carga=carga,inicio=inicio,resumen=resumen)


@app.route('/planificacion/resumen')
@permiso_required('planificacion')
def planificacion_resumen():
    import calendar
    hoy=date.today()
    try:
        mes=int(request.args.get('mes',hoy.month)); anio=int(request.args.get('anio',hoy.year))
        inicio=date(anio,mes,1); fin=date(anio,mes,calendar.monthrange(anio,mes)[1])
    except (ValueError,OverflowError):
        abort(400)
    actividades=PlanActividad.query.filter(PlanActividad.fecha_inicio<=fin,PlanActividad.fecha_fin>=inicio).all()
    por_persona={}; ot_ids=set(); total=0; por_estado={}
    for actividad in actividades:
        d=max(actividad.fecha_inicio,inicio); hasta=min(actividad.fecha_fin,fin)
        if d>hasta: continue
        hh=((hasta-d).days+1)*float(actividad.horas_dia or 0)
        total+=hh;ot_ids.add(actividad.ot_id)
        estado=actividad.estado or 'Sin estado';por_estado[estado]=por_estado.get(estado,0)+1
        u=actividad.responsable
        clave=actividad.usuario_id
        item=por_persona.setdefault(clave,{'nombre':u.nombre if u else 'Sin responsable','sigla':u.sigla if u else '—','color':u.color if u and u.color else '#64748b','hh':0,'dias':{}})
        item['hh']+=hh
        while d<=hasta:
            item['dias'][d.day]=item['dias'].get(d.day,0)+float(actividad.horas_dia or 0)
            d+=timedelta(days=1)
    personas=sorted(por_persona.values(),key=lambda x:x['nombre'])
    return render_template('planificacion_resumen.html',mes=mes,anio=anio,total=total,ots=len(ot_ids),actividades=len(actividades),personas=personas,por_estado=por_estado)


@app.route('/planificacion/gantt')
@permiso_required('planificacion')
def planificacion_gantt():
    import calendar
    hoy=date.today()
    try:
        mes=int(request.args.get('mes') or hoy.month)
        anio=int(request.args.get('anio') or hoy.year)
        inicio=date(anio,mes,1)
    except (ValueError,TypeError): abort(400)
    fin=date(anio,mes,calendar.monthrange(anio,mes)[1])
    trabajadores=operarios_planificables()
    aprobadas=[]
    for ot in OT.query.order_by(OT.fecha.desc(),OT.id.desc()).all():
        q=Cotizacion.query.filter(Cotizacion.ot_id==ot.id,Cotizacion.estado!='Anulada').order_by(Cotizacion.id.desc()).first()
        ec=(q.estado or '').strip().casefold() if q else ''
        eo=(ot.aprobacion or '').strip().casefold()
        if ec=='rechazada': continue
        if ec in ('aprobada','aprobado') or (q and eo in ('aprobada','aprobado')):
            aprobadas.append(ot)
    lista=[]
    for ot in aprobadas:
        componentes=[]
        for c in ot.componentes_detalle:
            if (c.condicion_ingreso or '').strip().casefold()!='recibido': continue
            etapas=[]
            maestros=ReparacionMaestra.query.filter_by(componente_modelo_id=c.componente_modelo_id,activo=True).order_by(ReparacionMaestra.secuencia,ReparacionMaestra.id).all() if c.componente_modelo_id else []
            for r in maestros:
                na=PlanNoAplica.query.filter_by(ot_id=ot.id,ot_componente_id=c.id,reparacion_maestra_id=r.id).first() is not None
                acts=asignaciones_reparacion(ot.id,c.id,r)
                etapas.append({'nombre':r.nombre,'rep_id':r.id,'actividades':acts,'estimadas':float(r.hh_estimadas or 0),'no_aplica':na})
            # Mantener visibles actividades históricas o manuales no presentes en el maestro.
            ids={a.id for e in etapas for a in e['actividades']}
            for a in PlanActividad.query.filter_by(ot_id=ot.id,ot_componente_id=c.id).all():
                if a.id not in ids: etapas.append({'nombre':a.tarea or 'Actividad histórica','rep_id':None,'actividades':[a],'estimadas':0})
            if etapas: componentes.append({'nombre':c.nombre,'id':c.id,'etapas':etapas})
        if componentes: lista.append({'id':ot.id,'numero':ot.numero,'componentes':componentes})
    import json as _json
    def ajson(a):
        return {'id':a.id,'worker':a.usuario_id,'start':a.fecha_inicio.isoformat(),'end':a.fecha_fin.isoformat(),'hours':a.horas_dia,'sigla':a.responsable.sigla if a.responsable else '?','liberada':bool(PlanLiberacion.query.filter_by(asignacion_id=a.id,consumido_fecha=None).first())}
    data=[{'id':o['id'],'numero':o['numero'],'components':[{'id':c['id'],'nombre':c['nombre'],'tasks':[{'name':e['nombre'],'rep':e['rep_id'],'assignments':[ajson(a) for a in e['actividades']],'no_aplica':e.get('no_aplica',False)} for e in c['etapas']]} for c in o['componentes']]} for o in lista]
    workers=[{'id':u.id,'name':u.nombre,'sigla':u.sigla or u.nombre[:2],'color':(u.color or '#64748b')} for u in trabajadores]
    return render_template('planificacion_gantt.html',gantt_data=data+app.extensions['fab_otf']['gantt'](),gantt_workers=workers,mes=mes,anio=anio)


@app.route('/planificacion/gantt/pdf/<tipo>')
@permiso_required('planificacion')
def planificacion_gantt_pdf(tipo):
    """Exporta programación vigente desde PostgreSQL, no desde datos de demostración."""
    from io import BytesIO
    import calendar
    from flask import send_file
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A3, A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet
    if tipo not in ('mensual','trabajador'): abort(404)
    try:
        mes=int(request.args.get('mes',date.today().month)); anio=int(request.args.get('anio',date.today().year))
        inicio=date(anio,mes,1); fin=date(anio,mes,calendar.monthrange(anio,mes)[1])
        trabajador_id=int(request.args.get('trabajador_id') or 0)
    except (TypeError,ValueError): abort(400)
    usuario=db.session.get(Usuario,trabajador_id) if tipo=='trabajador' else None
    if tipo=='trabajador' and not usuario: abort(400)
    buffer=BytesIO(); page=landscape(A3 if tipo=='mensual' else A4)
    doc=SimpleDocTemplate(buffer,pagesize=page,leftMargin=20,rightMargin=20,topMargin=25,bottomMargin=25)
    styles=getSampleStyleSheet(); story=[]
    titulo='PLANIFICACIÓN MENSUAL GENERAL' if tipo=='mensual' else 'PLANIFICACIÓN INDIVIDUAL · '+usuario.nombre
    story.append(Paragraph('INGEPRO · DIVISIÓN MAESTRANZA',styles['Heading2']))
    story.append(Paragraph(f'{titulo} · {mes:02d}/{anio}',styles['Heading3']))
    story.append(Spacer(1,9))
    if tipo=='mensual':
        encabezado=['OT / COMPONENTE / ETAPA','ESTADO']+[str(d) for d in range(1,fin.day+1)]
        filas=[encabezado]
        ots=OT.query.order_by(OT.numero).all()
        for ot in ots:
            q=Cotizacion.query.filter(Cotizacion.ot_id==ot.id,Cotizacion.estado!='Anulada').order_by(Cotizacion.id.desc()).first()
            if not q or ((q.estado or '').strip().casefold() not in ('aprobada','aprobado') and (ot.aprobacion or '').strip().casefold() not in ('aprobada','aprobado')):continue
            for c in ot.componentes_detalle:
                if (c.condicion_ingreso or '').strip().casefold()!='recibido' or not c.componente_modelo_id:continue
                reps=ReparacionMaestra.query.filter_by(componente_modelo_id=c.componente_modelo_id,activo=True).order_by(ReparacionMaestra.secuencia,ReparacionMaestra.id).all()
                if not reps:continue
                filas.append([f'{ot.numero} / {c.nombre}'[:49],'']+['']*fin.day)
                for rep in reps:
                    na=PlanNoAplica.query.filter_by(ot_id=ot.id,ot_componente_id=c.id,reparacion_maestra_id=rep.id).first() is not None
                    row=[rep.nombre[:49],'N/A' if na else 'Aplica']+['']*fin.day
                    if not na:
                        for a in asignaciones_reparacion(ot.id,c.id,rep):
                            for d in range(1,fin.day+1):
                                fecha=date(anio,mes,d)
                                if a.fecha_inicio<=fecha<=a.fecha_fin:
                                    v=f'{(a.responsable.sigla or "?") if a.responsable else "?"} {float(a.horas_dia or 0):g}h'
                                    row[d+1]=(row[d+1]+' / '+v).strip(' /')
                    filas.append(row)
        if len(filas)==1:filas.append(['Sin reparaciones aprobadas para mostrar','']+['']*fin.day)
        ancho=(page[0]-40-260-43)/fin.day
        tabla=Table(filas,colWidths=[260,43]+[ancho]*fin.day,repeatRows=1,hAlign='LEFT')
        tabla.setStyle(TableStyle([('FONTNAME',(0,0),(-1,0),'Helvetica-Bold'),('FONTSIZE',(0,0),(-1,-1),5),('BACKGROUND',(0,0),(-1,0),colors.HexColor('#e0e3e8')),('GRID',(0,0),(-1,-1),.2,colors.HexColor('#d6dbe1')),('VALIGN',(0,0),(-1,-1),'MIDDLE'),('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,colors.HexColor('#f8fafc')])]))
    else:
        acts=PlanActividad.query.filter(PlanActividad.usuario_id==usuario.id,PlanActividad.fecha_inicio<=fin,PlanActividad.fecha_fin>=inicio).order_by(PlanActividad.fecha_inicio,PlanActividad.ot_id).all()
        filas=[['FECHA','OT','COMPONENTE','ETAPA','HORAS']]
        total=0.0
        for a in acts:
            for d in range(1,fin.day+1):
                fecha=date(anio,mes,d)
                if a.fecha_inicio<=fecha<=a.fecha_fin:
                    filas.append([fecha.strftime('%d/%m/%Y'),a.ot.numero if a.ot else '',a.componente.nombre[:28] if a.componente else '',a.tarea[:43],f'{float(a.horas_dia or 0):g}'])
                    total+=float(a.horas_dia or 0)
        filas.append(['TOTAL','','','',f'{total:g}'])
        tabla=Table(filas,colWidths=[85,95,165,255,55],repeatRows=1,hAlign='LEFT')
        tabla.setStyle(TableStyle([('FONTNAME',(0,0),(-1,0),'Helvetica-Bold'),('BACKGROUND',(0,0),(-1,0),colors.HexColor('#e0e3e8')),('GRID',(0,0),(-1,-1),.3,colors.HexColor('#d6dbe1')),('FONTSIZE',(0,0),(-1,-1),8),('ROWBACKGROUNDS',(0,1),(-1,-1),[colors.white,colors.HexColor('#f8fafc')])]))
    story.append(tabla);doc.build(story);buffer.seek(0)
    return send_file(buffer,mimetype='application/pdf',as_attachment=True,download_name=f'INGEPRO_{tipo}_{anio}_{mes:02d}.pdf')


@app.route('/api/planificacion/asignacion/<int:aid>/liberar',methods=['POST'])
@permiso_required('planificacion')
def plan_liberar(aid):
    if not usuario_actual().es_admin: return jsonify(error='Solo el administrador puede liberar asignaciones.'),403
    asignacion=db.session.get(PlanActividad,aid)
    if not asignacion: return jsonify(error='Asignación no encontrada.'),404
    permiso=PlanLiberacion.query.filter_by(asignacion_id=aid).first()
    if not permiso:
        permiso=PlanLiberacion(asignacion_id=aid,liberado_por_id=usuario_actual().id)
        db.session.add(permiso)
    permiso.liberado_por_id=usuario_actual().id
    permiso.liberado_fecha=datetime.utcnow()
    permiso.consumido_por_id=None
    permiso.consumido_fecha=None
    db.session.commit()
    audit('Asignación liberada por administrador',f'Asignación {aid}, OT {asignacion.ot_id}, administrador {usuario_actual().username}')
    return jsonify(ok=True,mensaje='Asignación liberada para una modificación del supervisor.')

@app.route('/api/planificacion/gantt/rapido', methods=['POST'])
@permiso_required('planificacion')
def api_gantt_rapido():
    """Edición por día sin salir de la carta Gantt; conserva los demás días de rangos."""
    data=request.get_json(silent=True) or {}
    try:
        dia=date.fromisoformat(str(data['fecha']))
        ot_id=int(data['ot_id']); comp_id=int(data['componente_id'])
        rep_id=int(data['reparacion_id']) if data.get('reparacion_id') else None
        aid=int(data['asignacion_id']) if data.get('asignacion_id') else None
        accion=data.get('accion','guardar')
        uid=int(data['usuario_id']) if accion=='guardar' else None
        horas=float(data['horas']) if accion=='guardar' else None
    except (KeyError,ValueError,TypeError): return jsonify(error='Datos inválidos.'),400
    if accion not in ('guardar','eliminar'): return jsonify(error='Acción no válida.'),400
    ot=db.session.get(OT,ot_id); comp=db.session.get(OTComponente,comp_id)
    if not ot or not comp or comp.ot_id!=ot_id or (comp.condicion_ingreso or '').casefold()!='recibido':
        return jsonify(error='OT o componente no disponible.'),400
    # V7.56: supervisor puede CREAR, pero no alterar ni eliminar una asignación.
    # La validación es del servidor, no depende de controles HTML.
    if es_supervisor():
        if accion!='guardar':
            return jsonify(error='El supervisor no puede eliminar asignaciones.'),403
        if aid:
            permiso=PlanLiberacion.query.filter_by(asignacion_id=aid,consumido_fecha=None).first()
            if not permiso:
                return jsonify(error='Asignación bloqueada. Solicite su liberación al administrador.'),403
    original=db.session.get(PlanActividad,aid) if aid else None
    if aid and (not original or original.ot_id!=ot_id or original.ot_componente_id!=comp_id or not(original.fecha_inicio<=dia<=original.fecha_fin)):
        return jsonify(error='La asignación ya no corresponde a esta casilla.'),409
    rep=db.session.get(ReparacionMaestra,rep_id) if rep_id else None
    if not original and (not rep or not rep.activo or rep.componente_modelo_id!=comp.componente_modelo_id):
        return jsonify(error='La etapa no admite una asignación nueva.'),400
    if not original and PlanNoAplica.query.filter_by(ot_id=ot_id,ot_componente_id=comp_id,reparacion_maestra_id=rep_id).first():
        return jsonify(error='Esta reparación está marcada No aplica.'),400
    if accion=='eliminar' and not original: return jsonify(error='No hay asignación que eliminar.'),400
    usuario=db.session.get(Usuario,uid) if uid else None
    if accion=='guardar':
        error=validar_cupo(usuario,dia,dia,horas,excluir_id=aid)
        if error: return jsonify(error=error),400
        # No duplicar el mismo trabajador en una etapa el mismo día.
        similares=PlanActividad.query.filter(PlanActividad.ot_id==ot_id,PlanActividad.ot_componente_id==comp_id,PlanActividad.usuario_id==uid,PlanActividad.fecha_inicio<=dia,PlanActividad.fecha_fin>=dia).all()
        for a in similares:
            if a.id==aid: continue
            if (rep_id and a.reparacion_maestra_id==rep_id) or (original and a.tarea==original.tarea):
                return jsonify(error='Este trabajador ya está asignado a esta etapa ese día.'),409
        # La estimación del maestro no limita las horas planificadas.
        # validar_cupo() controla el máximo diario y evita sobreasignaciones.
    # Una asignación de varios días se divide para cambiar únicamente la fecha elegida.
    if original:
        start,end=original.fecha_inicio,original.fecha_fin
        if start!=end:
            def clonar(fi,ff):
                return PlanActividad(ot_id=original.ot_id,ot_componente_id=original.ot_componente_id,reparacion_maestra_id=original.reparacion_maestra_id,usuario_id=original.usuario_id,tarea=original.tarea,fecha_inicio=fi,fecha_fin=ff,horas_dia=original.horas_dia,estado=original.estado,observacion=original.observacion)
            if start<dia: db.session.add(clonar(start,dia-timedelta(days=1)))
            if dia<end: db.session.add(clonar(dia+timedelta(days=1),end))
            original.fecha_inicio=dia;original.fecha_fin=dia
    if accion=='eliminar': db.session.delete(original)
    elif original:
        original.usuario_id=uid;original.horas_dia=horas
    else:
        db.session.add(PlanActividad(ot_id=ot_id,ot_componente_id=comp_id,reparacion_maestra_id=rep_id,usuario_id=uid,tarea=rep.nombre,fecha_inicio=dia,fecha_fin=dia,horas_dia=horas,estado='Planificada'))
        if not OTReparacionSeleccionada.query.filter_by(ot_id=ot_id,ot_componente_id=comp_id,reparacion_maestra_id=rep_id).first():
            db.session.add(OTReparacionSeleccionada(ot_id=ot_id,ot_componente_id=comp_id,reparacion_maestra_id=rep_id))
    if es_supervisor() and original:
        permiso.consumido_por_id=usuario_actual().id
        permiso.consumido_fecha=datetime.utcnow()
    db.session.commit()
    if es_supervisor() and original:
        audit('Asignación modificada tras liberación',f'Asignación {aid}; administrador liberador {permiso.liberado_por_id}; supervisor {usuario_actual().username}')
    audit('Gantt edición rápida',f'OT {ot.numero} / {dia.isoformat()} / {accion}')
    return jsonify(ok=True)


@app.route('/api/planificacion/ot/<int:ot_id>')
@permiso_required('planificacion')
def api_plan_ot(ot_id):
    ot=db.session.get(OT,ot_id) or abort(404)
    data=[]
    for c in ot.componentes_detalle:
        if (c.condicion_ingreso or '').strip().casefold()!='recibido':
            continue
        selected={x.reparacion_maestra_id for x in OTReparacionSeleccionada.query.filter_by(ot_id=ot.id,ot_componente_id=c.id).all()}
        reps=[]
        if c.componente_modelo_id:
            for r in ReparacionMaestra.query.filter_by(componente_modelo_id=c.componente_modelo_id,activo=True).order_by(ReparacionMaestra.secuencia,ReparacionMaestra.id).all():
                asignaciones=asignaciones_reparacion(ot.id,c.id,r)
                programadas=sum(((a.fecha_fin-a.fecha_inicio).days+1)*(a.horas_dia or 0) for a in asignaciones)
                no_aplica=PlanNoAplica.query.filter_by(ot_id=ot.id,ot_componente_id=c.id,reparacion_maestra_id=r.id).first() is not None
                estimadas=float(r.hh_estimadas or 0)
                restante=max(0,estimadas-programadas) if estimadas>0 else None
                estado='No aplica' if no_aplica else ('Programada' if asignaciones else 'Pendiente')
                reps.append({'id':r.id,'nombre':r.nombre,'hh':estimadas,'seleccionada':r.id in selected,'programadas':programadas,'restante':restante,'estado':estado})
        data.append({'id':c.id,'nombre':c.nombre,'vinculado':bool(c.componente_modelo_id),'reparaciones':reps})
    return jsonify(data)

@app.route('/api/planificacion/reparacion/estado',methods=['POST'])
@permiso_required('planificacion')
def plan_reparacion_estado():
    payload=request.get_json(silent=True) if request.is_json else request.form
    payload=payload or {}
    try:
        ot_id=int(payload.get('ot_id') or 0)
        comp_id=int(payload.get('ot_componente_id') or 0)
        rep_id=int(payload.get('reparacion_maestra_id') or 0)
    except (ValueError,TypeError): abort(400)
    ot=db.session.get(OT,ot_id); comp=db.session.get(OTComponente,comp_id); rep=db.session.get(ReparacionMaestra,rep_id)
    if not ot or not comp or comp.ot_id!=ot_id or not rep or rep.componente_modelo_id!=comp.componente_modelo_id: abort(400)
    accion=payload.get('accion')
    registro=PlanNoAplica.query.filter_by(ot_id=ot_id,ot_componente_id=comp_id,reparacion_maestra_id=rep_id).first()
    if accion=='no_aplica':
        if asignaciones_reparacion(ot_id,comp_id,rep):
            return jsonify({'error':'La reparación tiene horas programadas. Elimine primero sus asignaciones.'}),409
        if not registro:
            db.session.add(PlanNoAplica(ot_id=ot_id,ot_componente_id=comp_id,reparacion_maestra_id=rep_id,usuario=str(session.get('username',''))))
    elif accion=='revertir':
        if registro: db.session.delete(registro)
    else: abort(400)
    db.session.commit()
    audit('Estado de reparación en planificación',f'{ot.numero} · {rep.nombre}: {accion}')
    return jsonify({'ok':True})

@app.route('/planificacion/habilitar-operario', methods=['POST'])
@permiso_required('usuarios')
def plan_habilitar_operario():
    try: uid=int(request.form.get('usuario_id') or 0)
    except ValueError: abort(400)
    u=db.session.get(Usuario,uid) or abort(404)
    if not u.activo: abort(400)
    # Solo usuarios internos; ContactoCliente es una entidad distinta.
    u.disponible_planificacion=True
    db.session.commit()
    audit('Operario habilitado para planificación',u.username)
    flash(f'{u.nombre} habilitado como responsable de planificación.')
    return redirect(url_for('planificacion'))

@app.route('/api/planificacion/ot/<int:ot_id>/estado')
@permiso_required('planificacion')
def api_plan_ot_estado(ot_id):
    ot=db.session.get(OT,ot_id) or abort(404)
    detalles=[]
    for c in ot.componentes_detalle:
        if (c.condicion_ingreso or '').strip().lower()!='recibido': continue
        total=ReparacionMaestra.query.filter_by(componente_modelo_id=c.componente_modelo_id,activo=True).count() if c.componente_modelo_id else 0
        elegidas=OTReparacionSeleccionada.query.filter_by(ot_componente_id=c.id).count()
        detalles.append({'id':c.id,'nombre':c.nombre,'vinculado':bool(c.componente_modelo_id),'maestro':total,'seleccionadas':elegidas})
    return jsonify({'componentes':detalles,'ot_url':url_for('ver_ot',ot_id=ot.id),'diagnostico_url':url_for('ot_reparaciones',ot_id=ot.id)})

@app.route('/planificacion/<int:aid>/editar',methods=['GET','POST'])
@permiso_required('planificacion')
def plan_editar(aid):
    if es_supervisor(): abort(403)
    a=db.session.get(PlanActividad,aid) or abort(404)
    if request.method=='POST':
        usuario=db.session.get(Usuario,int(request.form.get('usuario_id') or 0))
        if not usuario or not usuario.activo or not usuario.disponible_planificacion: abort(400)
        try:
            fi=date.fromisoformat(request.form['fecha_inicio']); ff=date.fromisoformat(request.form['fecha_fin'])
            horas=float(request.form['horas_dia'])
        except (ValueError,KeyError): abort(400)
        error=validar_cupo(usuario,fi,ff,horas,excluir_id=aid)
        if error: flash(error); return redirect(url_for('plan_editar',aid=aid))
        tarea=request.form.get('tarea','').strip()
        if not tarea: flash('La tarea es obligatoria.'); return redirect(url_for('plan_editar',aid=aid))
        a.usuario_id=usuario.id; a.fecha_inicio=fi; a.fecha_fin=ff; a.horas_dia=horas
        a.tarea=tarea; a.estado=request.form.get('estado','Planificada'); a.observacion=request.form.get('observacion','').strip()
        db.session.commit(); audit('Planificación modificada',f'{a.ot.numero}: {a.tarea}')
        flash('Actividad actualizada correctamente.')
        return redirect(url_for('planificacion',mes=fi.month,anio=fi.year))
    usuarios=operarios_planificables()
    return render_template('planificacion_editar.html',a=a,usuarios=usuarios)

@app.route('/planificacion/<int:aid>/duplicar',methods=['POST'])
@permiso_required('planificacion')
def plan_duplicar(aid):
    if es_supervisor(): abort(403)
    a=db.session.get(PlanActividad,aid) or abort(404)
    u=db.session.get(Usuario,int(request.form.get('usuario_id') or 0))
    if not u or not u.activo or not u.disponible_planificacion: abort(400)
    error=validar_cupo(u,a.fecha_inicio,a.fecha_fin,a.horas_dia)
    if error: flash(error); return redirect(url_for('planificacion',mes=a.fecha_inicio.month,anio=a.fecha_inicio.year))
    copia=PlanActividad(ot_id=a.ot_id,ot_componente_id=a.ot_componente_id,reparacion_maestra_id=a.reparacion_maestra_id,
        usuario_id=u.id,tarea=a.tarea,fecha_inicio=a.fecha_inicio,fecha_fin=a.fecha_fin,
        horas_dia=a.horas_dia,estado=a.estado,observacion=a.observacion)
    db.session.add(copia); db.session.commit(); audit('Segundo responsable planificado',f'{a.ot.numero}: {a.tarea} / {u.nombre}')
    flash('Responsable adicional asignado. Puede editar sus fechas y horas por separado.')
    return redirect(url_for('planificacion',mes=a.fecha_inicio.month,anio=a.fecha_inicio.year))

@app.route('/planificacion/<int:aid>/eliminar',methods=['POST'])
@permiso_required('planificacion')
def plan_eliminar(aid):
    if es_supervisor(): abort(403)
    a=db.session.get(PlanActividad,aid) or abort(404); m=a.fecha_inicio.month; y=a.fecha_inicio.year; db.session.delete(a); db.session.commit(); audit('Asignación eliminada',f'{a.ot.numero}: {a.tarea}'); flash('Asignación eliminada; la OT y el diagnóstico permanecen intactos.'); return redirect(url_for('planificacion',mes=m,anio=y))

def cotizacion_activa_ot(ot_id):
    return Cotizacion.query.filter(Cotizacion.ot_id==ot_id, Cotizacion.estado!='Anulada').order_by(Cotizacion.id.desc()).first()

def opciones_cotizacion(ot,q=None):
    tarifas=TarifarioReparacion.query.filter_by(modelo_id=ot.modelo_id).all() if ot.modelo_id else []
    base={t.componente_id:t for t in tarifas if t.componente_id is not None}
    opciones=[]
    for c in ot.componentes_detalle:
        if (c.condicion_ingreso or '').strip().casefold()=='recibido':
            t=base.get(c.componente_modelo_id)
            opciones.append(dict(id=str(c.id),nombre=c.nombre,precio=t.precio or 0 if t else 0,cantidad=t.cantidad if t else 1,extra=False,grupo="reparacion"))
    catalogo=catalogo_adicionales()
    vinculados_disponibles=set()
    for t in tarifas:
        if t.componente_id is not None: continue
        v=db.session.get(VinculoTarifa,t.id)
        d=catalogo.get(v.origen+':'+str(v.origen_id)) if v else None
        if v and (not d or d['precio'] is None): continue
        if v: vinculados_disponibles.add(v.origen+':'+str(v.origen_id))
        nombre=(d['nombre'] if d else t.nombre)[:250]
        opciones.append(dict(id='extra:'+str(t.id),nombre=nombre,precio=d['precio'] if d else t.precio or 0,cantidad=t.cantidad,extra=True,grupo=('fabricacion' if (d['tipo'] if d else t.tipo)=='Fabricación' else 'comercial' if (d['tipo'] if d else t.tipo)=='Suministro' else 'reparacion')))
    # Permitir seleccionar directamente desde los maestros, incluso sin vínculo previo.
    for clave,d in sorted(catalogo.items(),key=lambda item:item[1]['nombre'].casefold()):
        if clave in vinculados_disponibles or d['precio'] is None: continue
        origen=clave.split(':',1)[0]
        if origen not in ('fabricacion','comercial'): continue
        opciones.append(dict(id='catalogo:'+clave,nombre=d['nombre'][:250],precio=d['precio'],cantidad=1,extra=True,grupo=origen))
    if q:
        for l in q.lineas:
            grupos={o['grupo'] for o in opciones if not o['id'].startswith('hist:') and o['nombre']==l.descripcion}
            opciones.append(dict(id='hist:'+str(l.id),nombre=l.descripcion,precio=l.precio_unitario,cantidad=l.cantidad,extra=True,grupo=next(iter(grupos)) if len(grupos)==1 else 'historico'))
    return opciones

def cargar_cotizacion_form(q, form):
    q.contacto=form.get('contacto','').strip(); q.plazo_pago=form.get('plazo_pago','30 días').strip()
    q.referencia=form.get('referencia','').strip(); q.notas=form.get('notas','').strip()
    q.plazo_ejecucion_cantidad=int(form.get('plazo_ejecucion_cantidad') or 0)
    q.plazo_ejecucion_unidad=form.get('plazo_ejecucion_unidad','Días hábiles')
    q.inicio_plazo=form.get('inicio_plazo','Recepción de OC / aprobación').strip()
    try: q.descuento_pct=max(0,min(float(form.get('descuento_pct') or 0),100))
    except: q.descuento_pct=0
    vh=form.get('validez_hasta'); q.validez_hasta=datetime.strptime(vh,'%Y-%m-%d').date() if vh else None
    # Se toma el nombre directamente del componente recibido, sin textbox editable.
    ot=db.session.get(OT,q.ot_id) if q.ot_id else None
    recibidos={str(c.id):c for c in (ot.componentes_detalle if ot else [])
               if (c.condicion_ingreso or '').strip().casefold()=='recibido'}
    opciones={x['id']:x for x in opciones_cotizacion(ot,q if q.id else None)}
    ids=form.getlist('componente_id[]')
    cants=form.getlist('cantidad[]')
    precios=form.getlist('precio[]')
    if not (len(ids)==len(cants)==len(precios)):
        raise ValueError('Las líneas de cotización están incompletas.')
    if not ids:
        raise ValueError('Debe agregar al menos una línea de cotización.')
    nuevas=[]
    for i,cid in enumerate(ids):
        componente=opciones.get(str(cid))
        if componente is None:
            raise ValueError('Seleccione un componente o repuesto válido en cada línea.')
        try:
            cant=float(str(cants[i]).replace(',','.'))
            precio=float(str(precios[i]).replace(',','.'))
        except (ValueError,TypeError):
            raise ValueError('Revise la cantidad y el precio unitario.')
        if not (0 < cant < 1e12 and 0 <= precio < 1e15):
            raise ValueError('La cantidad o el precio unitario no son válidos.')
        nuevas.append(LineaCotizacion(descripcion=componente['nombre'].strip(),
                      cantidad=cant,precio_unitario=round(precio),orden=i))
    q.lineas.clear()
    q.lineas.extend(nuevas)

@app.route('/cotizaciones')
@permiso_required('cotizaciones')
def cotizaciones():
    qs=Cotizacion.query.order_by(Cotizacion.id.desc()).all()
    return render_template('cotizaciones.html',cotizaciones=qs)

@app.route('/ot/<int:ot_id>/cotizacion/nueva', methods=['GET','POST'])
@permiso_required('cotizaciones')
def cotizacion_nueva(ot_id):
    ot=db.session.get(OT,ot_id) or abort(404)
    activa=cotizacion_activa_ot(ot.id)
    if activa:
        flash(f'Esta OT ya tiene una cotización activa: {activa.numero}.')
        return redirect(url_for('ver_cotizacion',qid=activa.id))
    if not ((ot.diagnostico or '').strip() or ot.hallazgos):
        flash('Debes registrar un diagnóstico antes de crear la cotización.')
        return redirect(url_for('diagnostico_ot',ot_id=ot.id))
    if request.method=='POST':
        q=Cotizacion(numero=next_quote_number(),ot_id=ot.id,cliente=ot.cliente,creada_por=usuario_actual().nombre)
        try: cargar_cotizacion_form(q,request.form)
        except ValueError as e:
            db.session.rollback(); flash(str(e)); return redirect(request.url)
        db.session.add(q); db.session.commit()
        ot.cotizacion=q.numero
        if request.form.get('accion')=='enviar': q.estado='Presupuesto enviado'; ot.estado='Cotización enviada'
        db.session.commit(); audit('Cotización creada',f'{q.numero} / {ot.numero}'); flash(f'{q.numero} creada correctamente')
        return redirect(url_for('ver_cotizacion',qid=q.id))
    sugerencias=[f'REPARACIÓN {x.strip().upper()}' for x in ot.componente.split(',')] if ot.componente and ot.componente!='Bomba completa' else ['REPARACIÓN BOMBA COMPLETA']
    return render_template('cotizacion_form.html',ot=ot,sugerencias=sugerencias,q=None,modo='nueva',opciones=opciones_cotizacion(ot),componentes_recibidos=[c for c in ot.componentes_detalle if (c.condicion_ingreso or '').strip().casefold()=='recibido'])

@app.route('/cotizacion/<int:qid>')
@permiso_required('cotizaciones')
def ver_cotizacion(qid):
    q=db.session.get(Cotizacion,qid) or abort(404)
    return render_template('cotizacion_ver.html',q=q,ot=db.session.get(OT,q.ot_id))

@app.route('/cotizacion/<int:qid>/editar',methods=['GET','POST'])
@permiso_required('cotizaciones')
def editar_cotizacion(qid):
    q=db.session.get(Cotizacion,qid) or abort(404); ot=db.session.get(OT,q.ot_id)
    if q.estado=='Anulada': flash('Una cotización anulada no puede modificarse.'); return redirect(url_for('ver_cotizacion',qid=q.id))
    if request.method=='POST':
        try: cargar_cotizacion_form(q,request.form)
        except ValueError as e:
            db.session.rollback(); flash(str(e)); return redirect(request.url)
        if request.form.get('accion')=='enviar': q.estado='Presupuesto enviado'; ot.estado='Cotización enviada'
        db.session.commit(); audit('Cotización editada',q.numero); flash('Cotización actualizada correctamente.')
        return redirect(url_for('ver_cotizacion',qid=q.id))
    return render_template('cotizacion_form.html',ot=ot,sugerencias=[],q=q,modo='editar',opciones=opciones_cotizacion(ot,q),componentes_recibidos=[c for c in ot.componentes_detalle if (c.condicion_ingreso or '').strip().casefold()=='recibido'])

@app.route('/cotizacion/<int:qid>/anular',methods=['POST'])
@permiso_required('cotizaciones')
def anular_cotizacion(qid):
    q=db.session.get(Cotizacion,qid) or abort(404); motivo=request.form.get('motivo','').strip()
    if not motivo: flash('Debes indicar el motivo de anulación.'); return redirect(url_for('ver_cotizacion',qid=q.id))
    q.estado='Anulada'; q.anulada_motivo=motivo; q.anulada_fecha=datetime.utcnow(); q.anulada_por=usuario_actual().nombre
    ot=db.session.get(OT,q.ot_id); ot.cotizacion=None; ot.aprobacion='Pendiente'
    db.session.commit(); audit('Cotización anulada',f'{q.numero}: {motivo}'); flash(f'{q.numero} quedó ANULADA. Ya puedes crear una nueva cotización para la OT.')
    return redirect(url_for('ver_ot',ot_id=ot.id))

@app.route('/cotizacion/<int:qid>/estado', methods=['POST'])
@permiso_required('cotizaciones')
def cotizacion_estado(qid):
    q=db.session.get(Cotizacion,qid) or abort(404); nuevo=request.form.get('estado')
    if q.estado=='Anulada': return redirect(url_for('ver_cotizacion',qid=q.id))
    if nuevo in ['Presupuesto','Presupuesto enviado','Aprobada','Rechazada']:
        anterior=q.estado
        ot=db.session.get(OT,q.ot_id)
        if nuevo=='Aprobada':
            if not ((ot.diagnostico or '').strip() or ot.hallazgos):
                flash('No se puede aprobar una reparación sin diagnóstico registrado.')
                return redirect(url_for('ver_cotizacion',qid=q.id))
            # Solo registrar la transición real; pulsar Aprobada otra vez no cambia fechas.
            if anterior!='Aprobada':
                q.fecha_aprobacion=datetime.utcnow()
                q.fecha_comprometida=sumar_plazo(date.today(),q.plazo_ejecucion_cantidad,q.plazo_ejecucion_unidad)
                ot.fecha_comprometida=q.fecha_comprometida
                ot.estado='Aprobada / Reparación'
            ot.aprobacion='Aprobada'
        elif nuevo=='Rechazada': ot.aprobacion='Rechazada'; ot.estado='Cotización rechazada'
        elif nuevo=='Presupuesto enviado': ot.estado='Cotización enviada'
        q.estado=nuevo
        db.session.commit(); audit('Estado cotización',f'{q.numero}: {nuevo}')
    return redirect(url_for('ver_cotizacion',qid=q.id))

@app.route('/cotizacion/<int:qid>/pdf')
@permiso_required('cotizaciones')
def cotizacion_pdf(qid):
    q=db.session.get(Cotizacion,qid) or abort(404); ot=db.session.get(OT,q.ot_id)
    buf=BytesIO(); doc=SimpleDocTemplate(buf,pagesize=A4,rightMargin=28,leftMargin=28,topMargin=28,bottomMargin=28)
    styles=getSampleStyleSheet(); story=[]
    title=ParagraphStyle('t',parent=styles['Title'],fontSize=22,textColor=colors.HexColor('#0b6596'),alignment=TA_RIGHT)
    logo_path=os.path.join(app.root_path,'static','img','logo-ingepro.png')
    logo=Image(logo_path,width=170,height=70) if os.path.exists(logo_path) else Paragraph('<b>INGEPRO</b>',styles['Heading1'])
    cab=Table([[logo,Paragraph(f'<b>DIVISIÓN MAESTRANZA</b><br/><font size="16">Presupuesto {q.numero}</font>',title)]],colWidths=[220,290]); cab.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'MIDDLE'),('LINEBELOW',(0,0),(-1,-1),2,colors.HexColor('#0b6596')),('BOTTOMPADDING',(0,0),(-1,-1),8)]))
    story += [cab,Spacer(1,14)]
    meta=[[Paragraph('<b>Cliente</b>',styles['BodyText']),q.cliente],[Paragraph('<b>OT</b>',styles['BodyText']),ot.numero],[Paragraph('<b>Equipo</b>',styles['BodyText']),ot.equipo],[Paragraph('<b>Fecha</b>',styles['BodyText']),q.fecha.strftime('%d/%m/%Y')],[Paragraph('<b>Validez</b>',styles['BodyText']),q.validez_hasta.strftime('%d/%m/%Y') if q.validez_hasta else '-'],[Paragraph('<b>Tiempo de ejecución</b>',styles['BodyText']),f'{q.plazo_ejecucion_cantidad or "-"} {q.plazo_ejecucion_unidad or ""}']]
    mt=Table(meta,colWidths=[120,390]); mt.setStyle(TableStyle([('GRID',(0,0),(-1,-1),.4,colors.lightgrey),('BACKGROUND',(0,0),(0,-1),colors.HexColor('#eef3f7')),('PADDING',(0,0),(-1,-1),6)])); story += [mt,Spacer(1,14)]
    # V8.22: misma clasificación que el editor; conservar líneas históricas ambiguas.
    grupos_por_id={o['id']:o['grupo'] for o in opciones_cotizacion(ot,q)
                   if o['id'].startswith('hist:')}
    grupos=[('reparacion','COMPONENTES DE REPARACIÓN','#e5efe6','#28663a'),
            ('fabricacion','COMPONENTES DE FABRICACIÓN','#fff0df','#a65d15'),
            ('comercial','REPUESTOS COMERCIALES','#e2ecf9','#245b99'),
            ('historico','OTROS COMPONENTES / HISTÓRICOS','#f0f1f2','#454545')]
    def moneda_pdf(valor):
        return f'$ {valor:,.0f}'.replace(',','.')
    for clave, etiqueta, fondo, tinta in grupos:
        lineas=[l for l in sorted(q.lineas,key=lambda l:(l.orden or 0,l.id))
                if grupos_por_id.get('hist:'+str(l.id),'historico')==clave]
        if not lineas: continue
        data=[['DESCRIPCIÓN','CANT.','PRECIO UNITARIO','SUBTOTAL'],[etiqueta,'','','']]
        for l in lineas:
            data.append([Paragraph(xml_escape(l.descripcion or ''),styles['BodyText']),
                         f'{l.cantidad:g}',moneda_pdf(l.precio_unitario),
                         moneda_pdf(l.cantidad*l.precio_unitario)])
        data.append(['Subtotal '+etiqueta.lower(),'','',
                     moneda_pdf(sum(l.cantidad*l.precio_unitario for l in lineas))])
        t=Table(data,colWidths=[270,55,95,90],repeatRows=2)
        t.setStyle(TableStyle([
            ('BACKGROUND',(0,0),(-1,0),colors.HexColor('#0b6596')),
            ('TEXTCOLOR',(0,0),(-1,0),colors.white),
            ('GRID',(0,0),(-1,-1),.4,colors.grey),
            ('ALIGN',(1,2),(-1,-1),'RIGHT'),
            ('VALIGN',(0,0),(-1,-1),'MIDDLE'),
            ('SPAN',(0,1),(-1,1)),
            ('BACKGROUND',(0,1),(-1,1),colors.HexColor(fondo)),
            ('TEXTCOLOR',(0,1),(-1,1),colors.HexColor(tinta)),
            ('FONTNAME',(0,1),(-1,1),'Helvetica-Bold'),
            ('SPAN',(0,-1),(2,-1)),
            ('BACKGROUND',(0,-1),(-1,-1),colors.HexColor('#f5f6f7')),
            ('FONTNAME',(0,-1),(-1,-1),'Helvetica-Bold'),
            ('NOSPLIT',(0,-2),(-1,-1)),
            ('TOPPADDING',(0,0),(-1,-1),4),
            ('BOTTOMPADDING',(0,0),(-1,-1),4),
        ]))
        story += [t,Spacer(1,6)]
    story.append(Spacer(1,4))
    totals=[['Subtotal',f'$ {q.subtotal:,.0f}'.replace(',','.')], [f'Descuento {q.descuento_pct or 0:g}%',f'- $ {q.descuento:,.0f}'.replace(',','.')],['Neto',f'$ {q.neto:,.0f}'.replace(',','.')],['IVA 19%',f'$ {q.iva:,.0f}'.replace(',','.')],['TOTAL',f'$ {q.total:,.0f}'.replace(',','.')]]
    tt=Table(totals,colWidths=[120,120],hAlign='RIGHT'); tt.setStyle(TableStyle([('GRID',(0,0),(-1,-1),.4,colors.grey),('ALIGN',(1,0),(1,-1),'RIGHT'),('BACKGROUND',(0,-1),(-1,-1),colors.HexColor('#0b6596')),('TEXTCOLOR',(0,-1),(-1,-1),colors.white),('PADDING',(0,0),(-1,-1),6)])); story += [tt,Spacer(1,14)]
    story += [Paragraph(f'<b>Condiciones de pago:</b> {q.plazo_pago}',styles['BodyText']),Paragraph(f'<b>Inicio del plazo:</b> {q.inicio_plazo}',styles['BodyText'])]
    # Referencia automática desde la OT: priorizar número de parte y usar OT cliente si falta.
    numero_parte=(ot.numero_parte or '').strip()
    ot_cliente=(ot.ot_cliente or '').strip()
    referencia_ot=numero_parte or ot_cliente
    if referencia_ot:
        etiqueta='Número de parte' if numero_parte else 'OT cliente'
        story.append(Paragraph(f'<b>Referencia – {etiqueta}:</b> {xml_escape(referencia_ot)}',styles['BodyText']))
    referencia_manual=(q.referencia or '').strip()
    if referencia_manual and referencia_manual.casefold()!=referencia_ot.casefold():
        etiqueta='Referencia adicional' if referencia_ot else 'Referencia'
        story.append(Paragraph(f'<b>{etiqueta}:</b> {xml_escape(referencia_manual)}',styles['BodyText']))
    if q.notas: story.append(Paragraph(f'<b>Notas:</b> {q.notas}',styles['BodyText']))
    if q.estado=='Anulada': story.append(Paragraph('<b>COTIZACIÓN ANULADA</b>',styles['Heading2']))
    doc.build(story); buf.seek(0)
    audit('PDF cotización generado',q.numero)
    return send_file(buf,mimetype='application/pdf',as_attachment=True,download_name=f'{q.numero}.pdf')

# Limpieza administrativa de datos transaccionales. Nunca modifica tablas maestras.
# Orden hijo -> padre: incluye todas las tablas transaccionales vinculadas a OT.
# Nunca eliminar usuarios, clientes, modelos, componentes maestros ni reparaciones maestras.
# OTInterna se define más abajo en este archivo; se resuelve en tiempo de ejecución.
def tablas_limpieza():
    return (LineaCotizacion, Cotizacion, PlanLiberacion, ProduccionEtapa, ChecklistEjecucion,
            OTInterna, PlanNoAplica, PlanActividad, OTReparacionSeleccionada,
            SalidaFoto, SalidaMarca, SalidaHallazgo,
            DiagnosticoFoto, DiagnosticoMarca, DiagnosticoHallazgo,
            OTComponente, OT)


def conteos_limpieza():
    return [(cls.__tablename__, db.session.query(cls).count()) for cls in tablas_limpieza()]

def respaldo_completo():
    url=app.config['SQLALCHEMY_DATABASE_URI']
    if url.startswith('sqlite:'):
        import sqlalchemy
        ruta=db.engine.url.database
        with tempfile.NamedTemporaryFile(suffix='.sqlite3',delete=False) as f: destino=f.name
        try:
            src=sqlite3.connect(ruta); dst=sqlite3.connect(destino)
            try: src.backup(dst)
            finally: src.close(); dst.close()
            datos=Path(destino).read_bytes()
            if not datos.startswith(b'SQLite format 3'): raise RuntimeError('Respaldo SQLite inválido')
            return datos,'sqlite3','application/octet-stream'
        finally: os.unlink(destino)
    ejecutable=shutil.which('pg_dump')
    if not ejecutable: raise RuntimeError('pg_dump no está instalado en el servidor. No se permitirá limpiar sin respaldo.')
    # pg_dump acepta URLs postgresql+psycopg tras normalización del dialecto.
    url=url.replace('postgresql+psycopg://','postgresql://',1).replace('postgresql+psycopg2://','postgresql://',1)
    resultado=subprocess.run([ejecutable,'--format=custom','--no-owner','--no-acl','--dbname',url],capture_output=True,timeout=180)
    if resultado.returncode or not resultado.stdout.startswith(b'PGDMP'):
        raise RuntimeError('Falló la creación o validación del respaldo PostgreSQL.')
    return resultado.stdout,'dump','application/octet-stream'

# V7.34: migración explícita de códigos históricos, sin alterar PK ni reparaciones.
PREFIJOS_COMPONENTES = {
    'CUERPO':'CU', 'EJE':'EJ', 'IMPULSOR':'IM', 'TAPA':'TA',
    'SOPORTE':'SO', 'FRAME':'FR', 'VOLUTA':'VO', 'TUERCA':'TU',
    'CAMISA':'CA', 'BASE':'BA', 'ACOPLAMIENTO':'AC', 'RODAMIENTO':'RO',
    'SELLO':'SE', 'MOTOR':'MO', 'DESCARGA':'DE', 'VALVULA':'VA'
}

def prefijo_componente_v734(nombre):
    normal=unicodedata.normalize('NFKD',nombre or '').encode('ascii','ignore').decode().upper()
    palabras=re.findall(r'[A-Z]+',normal)
    for palabra in palabras:
        if palabra in PREFIJOS_COMPONENTES: return PREFIJOS_COMPONENTES[palabra]
    return prefijo_codigo(palabras[0] if palabras else 'XX',2)

def propuesta_codigos_v734():
    """Determinista: orden por ID; contador separado por componente+marca."""
    filas=[]; contadores={}
    for c,m in db.session.query(ComponenteModelo,ModeloEquipo).join(ModeloEquipo,ComponenteModelo.modelo_id==ModeloEquipo.id).order_by(ComponenteModelo.id).all():
        base=f'{prefijo_componente_v734(c.nombre)}-{prefijo_codigo(m.marca,3)}'
        contadores[base]=contadores.get(base,0)+1
        codigo=f'{base}-{contadores[base]:04d}'
        filas.append({'id':c.id,'modelo_id':m.id,'modelo':m.modelo,'marca':m.marca,'nombre':c.nombre,'anterior':c.codigo or '', 'nuevo':codigo, 'reparaciones':db.session.query(ReparacionMaestra).filter_by(componente_modelo_id=c.id).count()})
    return filas

def huella_codigos_v734(filas):
    # Incluye códigos actuales y datos que determinan los nuevos códigos.
    contenido=[[f[k] for k in ('id','modelo_id','marca','modelo','nombre','anterior','nuevo')] for f in filas]
    return hashlib.sha256(json.dumps(contenido,ensure_ascii=False).encode('utf-8')).hexdigest()

@app.route('/administracion/codigos-componentes')
@login_required
def administrar_codigos_componentes():
    if not usuario_actual().es_admin: abort(403)
    filas=propuesta_codigos_v734()
    codigos=[x['nuevo'] for x in filas]
    duplicados=len(codigos)!=len(set(codigos))
    huella=huella_codigos_v734(filas)
    listo=session.get('codigos_v734_huella')==huella and bool(session.get('codigos_v734_token'))
    return render_template('administrar_codigos_componentes.html',filas=filas,duplicados=duplicados,listo=listo,habilitado=os.environ.get('HABILITAR_MIGRACION_CODIGOS')=='SI')

@app.route('/administracion/codigos-componentes/respaldo',methods=['POST'])
@login_required
def respaldo_codigos_componentes():
    if not usuario_actual().es_admin: abort(403)
    filas=propuesta_codigos_v734()
    if len({f['nuevo'] for f in filas})!=len(filas): abort(409)
    try: datos,ext,mime=respaldo_completo()
    except Exception as exc:
        flash(f'No fue posible generar respaldo: {exc}')
        return redirect(url_for('administrar_codigos_componentes'))
    session['codigos_v734_huella']=huella_codigos_v734(filas)
    session['codigos_v734_token']=secrets.token_urlsafe(24)
    audit('Respaldo previo a migración de códigos',f'{len(datos)} bytes; {len(filas)} componentes')
    return send_file(BytesIO(datos),mimetype=mime,as_attachment=True,download_name=f'INGEPRO_pre_codigos_{datetime.utcnow():%Y%m%d_%H%M%S}.{ext}')

@app.route('/administracion/codigos-componentes/aplicar',methods=['POST'])
@login_required
def aplicar_codigos_componentes():
    if not usuario_actual().es_admin: abort(403)
    if os.environ.get('HABILITAR_MIGRACION_CODIGOS')!='SI':
        flash('Migración bloqueada: habilite HABILITAR_MIGRACION_CODIGOS=SI únicamente después de verificar el respaldo.')
        return redirect(url_for('administrar_codigos_componentes'))
    if request.form.get('confirmacion')!='ACTUALIZAR CODIGOS':
        flash('Confirmación incorrecta.'); return redirect(url_for('administrar_codigos_componentes'))
    if not session.get('codigos_v734_token'):
        flash('Primero descargue un respaldo.'); return redirect(url_for('administrar_codigos_componentes'))
    try:
        # Serializa la migración frente a otra migración simultánea en PostgreSQL.
        if db.engine.dialect.name=='postgresql':
            db.session.execute(db.text('SELECT pg_advisory_xact_lock(7342026)'))
        filas=propuesta_codigos_v734()
        if huella_codigos_v734(filas)!=session.get('codigos_v734_huella'):
            db.session.rollback(); session.pop('codigos_v734_token',None)
            flash('Los componentes cambiaron desde el respaldo. Descargue uno nuevo.')
            return redirect(url_for('administrar_codigos_componentes'))
        if len(set(x['nuevo'] for x in filas))!=len(filas):
            db.session.rollback(); abort(409,'Hay códigos duplicados en la propuesta.')
        for fila in filas:
            c=db.session.get(ComponenteModelo,fila['id'])
            c.codigo=fila['nuevo']
            # OTComponente conserva PK y FK; se actualiza el código visible de las OT vinculadas.
            db.session.query(OTComponente).filter_by(componente_modelo_id=c.id).update({'codigo':fila['nuevo']},synchronize_session=False)
        db.session.add(Auditoria(usuario=usuario_actual().nombre,accion='Migración códigos componentes V7.34',detalle=f'{len(filas)} componentes; huella {huella_codigos_v734(filas)}'))
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise
    finally:
        session.pop('codigos_v734_token',None)
        session.pop('codigos_v734_huella',None)
    flash(f'Códigos actualizados: {len(filas)} componentes. Reparaciones y relaciones de OT conservadas.')
    return redirect(url_for('administrar_codigos_componentes'))

@app.route('/administracion/limpieza-ot')
@login_required
def limpieza_ot():
    if not usuario_actual().es_admin: abort(403)
    return render_template('limpieza_ot.html',conteos=conteos_limpieza(),respaldo_listo=bool(session.get('respaldo_ot_token')))

@app.route('/administracion/limpieza-ot/respaldo',methods=['POST'])
@login_required
def descargar_respaldo_ot():
    if not usuario_actual().es_admin: abort(403)
    try: datos,ext,mime=respaldo_completo()
    except Exception as e:
        flash(f'No se pudo generar el respaldo: {e}'); return redirect(url_for('limpieza_ot'))
    session['respaldo_ot_token']=secrets.token_urlsafe(24)
    session['respaldo_ot_conteos']=[list(x) for x in conteos_limpieza()]
    audit('Respaldo previo a limpieza generado',f'{len(datos)} bytes')
    return send_file(BytesIO(datos),mimetype=mime,as_attachment=True,download_name=f'INGEPRO_respaldo_{datetime.utcnow():%Y%m%d_%H%M%S}.{ext}')

@app.route('/administracion/limpieza-ot/ejecutar',methods=['POST'])
@login_required
def ejecutar_limpieza_ot():
    if not usuario_actual().es_admin: abort(403)
    if os.environ.get('HABILITAR_LIMPIEZA_OT')!='SI':
        flash('La limpieza está bloqueada hasta validar el respaldo y habilitarla expresamente en Render.')
        return redirect(url_for('limpieza_ot'))
    if request.form.get('confirmacion')!='ELIMINAR OT' or not session.get('respaldo_ot_token'):
        flash('Primero genere el respaldo y escriba ELIMINAR OT.'); return redirect(url_for('limpieza_ot'))
    if session.get('respaldo_ot_conteos')!=[list(x) for x in conteos_limpieza()]:
        session.pop('respaldo_ot_token',None)
        flash('Los datos cambiaron desde el respaldo. Genere uno nuevo.'); return redirect(url_for('limpieza_ot'))
    # Eliminación transaccional, en orden de dependencias; rollback ante cualquier error.
    try:
        if db.engine.dialect.name == 'postgresql':
            db.session.execute(db.text('SELECT pg_advisory_xact_lock(20261020)'))
        # Revalidar bajo el bloqueo antes de borrar.
        if session.get('respaldo_ot_conteos') != [list(x) for x in conteos_limpieza()]:
            db.session.rollback()
            session.pop('respaldo_ot_token', None)
            flash('Los registros cambiaron. Genere un respaldo nuevo antes de limpiar.')
            return redirect(url_for('limpieza_ot'))
        for cls in tablas_limpieza(): db.session.query(cls).delete(synchronize_session=False)
        db.session.add(Auditoria(usuario=usuario_actual().nombre,accion='Limpieza total de OT de prueba',detalle='Datos transaccionales eliminados, maestros conservados.'))
        db.session.commit()
    except Exception:
        db.session.rollback(); raise
    session.pop('respaldo_ot_token',None); session.pop('respaldo_ot_conteos',None)
    flash('Limpieza completada. Usuarios, clientes, equipos y componentes conservados.')
    return redirect(url_for('limpieza_ot'))



# INGEPRO RP V7.45 - Ordenes de trabajo internas
class OTInterna(db.Model):
    id=db.Column(db.Integer,primary_key=True)
    ot_id=db.Column(db.Integer,db.ForeignKey('ot.id'),nullable=False,index=True)
    numero=db.Column(db.String(40),unique=True,nullable=False)
    revision=db.Column(db.Integer,default=1,nullable=False)
    creado=db.Column(db.DateTime,default=datetime.utcnow)
    actualizado=db.Column(db.DateTime,default=datetime.utcnow,onupdate=datetime.utcnow)
    creado_por=db.Column(db.String(120))
    estado=db.Column(db.String(30),default='Borrador')
    contenido_json=db.Column(db.Text,nullable=False,default='[]')
    observaciones=db.Column(db.Text)
    ot=db.relationship('OT')


def oti_origen(ot):
    """Etapas del Maestro de cada componente recibido, planificadas o no.

    Excluye etapas expresamente marcadas No aplica y conserva asignaciones
    adicionales que no están asociadas a una reparación maestra.
    """
    resultado=[]
    for comp in ot.componentes_detalle:
        if (comp.condicion_ingreso or '').strip().casefold()!='recibido':
            continue
        excluidos={x.reparacion_maestra_id for x in PlanNoAplica.query.filter_by(
            ot_id=ot.id,ot_componente_id=comp.id).all()}
        asignaciones=PlanActividad.query.filter_by(
            ot_id=ot.id,ot_componente_id=comp.id).order_by(
            PlanActividad.fecha_inicio,PlanActividad.id).all()
        trabajos={}
        if comp.componente_modelo_id:
            maestras=ReparacionMaestra.query.filter_by(
                componente_modelo_id=comp.componente_modelo_id).order_by(
                ReparacionMaestra.secuencia,ReparacionMaestra.id).all()
            for rep in maestras:
                if rep.activo is False or rep.id in excluidos:
                    continue
                trabajos['r'+str(rep.id)]={
                    'nombre':rep.nombre,'instrucciones':rep.descripcion or '',
                    'horas':0,'responsable':'','estado':'Pendiente','origen':rep.id}
        for a in asignaciones:
            if a.reparacion_maestra_id in excluidos:
                continue
            key='r'+str(a.reparacion_maestra_id) if a.reparacion_maestra_id else 'a'+str(a.id)
            if key not in trabajos:
                trabajos[key]={
                    'nombre':a.reparacion.nombre if a.reparacion else a.tarea,
                    'instrucciones':'','horas':0,'responsable':'',
                    'estado':'Pendiente','origen':a.reparacion_maestra_id,
                    'actividad_id':a.id if not a.reparacion_maestra_id else None}
            t=trabajos[key]
            if a.responsable:
                t['responsable']=a.responsable.nombre
            t['horas']+=max(0,(a.fecha_fin-a.fecha_inicio).days+1)*float(a.horas_dia or 0)
            if a.observacion and not t['instrucciones']:
                t['instrucciones']=a.observacion
        resultado.append({'componente_id':comp.id,'componente':comp.nombre,
                          'etapas':list(trabajos.values())})
    return resultado


def oti_contenido_actualizado(doc):
    """Incorpora etapas pendientes a OTI existentes sin perder ediciones."""
    guardado=json.loads(doc.contenido_json or '[]')
    actual=oti_origen(doc.ot)
    anteriores={c.get('componente_id'):c for c in guardado}
    for comp in actual:
        viejo=anteriores.get(comp['componente_id'])
        if not viejo:
            continue
        existentes={}
        for etapa in viejo.get('etapas',[]):
            clave=('r',etapa.get('origen')) if etapa.get('origen') else (
                'a',etapa.get('actividad_id')) if etapa.get('actividad_id') else ('n',etapa.get('nombre'))
            existentes[clave]=etapa
        claves=set()
        nuevas=[]
        for etapa in comp['etapas']:
            clave=('r',etapa.get('origen')) if etapa.get('origen') else (
                'a',etapa.get('actividad_id')) if etapa.get('actividad_id') else ('n',etapa.get('nombre'))
            claves.add(clave)
            # Conservar las ediciones guardadas de etapas existentes.
            nuevas.append(existentes.get(clave,etapa))
        # Conservar etapas personalizadas existentes que no provienen del Maestro.
        for clave,etapa in existentes.items():
            if clave not in claves and clave[0]=='n':
                nuevas.append(etapa)
        comp['etapas']=nuevas
    # Mantener la selección original de componentes de esta orden interna.
    ids={c.get('componente_id') for c in guardado}
    return [c for c in actual if c['componente_id'] in ids]

@app.route('/ot-internas')
@permiso_required('planificacion')
def oti_lista():
    buscar=(request.args.get('buscar') or '').strip()[:120]
    estado=(request.args.get('estado') or '').strip()
    consulta=OTInterna.query.join(OT,OTInterna.ot_id==OT.id)
    if estado in ('Borrador','Emitida'):
        consulta=consulta.filter(OTInterna.estado==estado)
    else:
        estado=''
    if buscar:
        from sqlalchemy import or_
        termino=f'%{buscar}%'
        consulta=consulta.filter(or_(OTInterna.numero.ilike(termino),OT.numero.ilike(termino),OT.cliente.ilike(termino),OT.equipo.ilike(termino)))
    items=consulta.order_by(OTInterna.id.desc()).limit(200).all()
    return render_template('ot_internas.html',items=items,buscar=buscar,estado=estado)

@app.route('/ot-internas/nueva',methods=['GET'])
@permiso_required('planificacion')
def oti_seleccionar():
    buscar=(request.args.get('buscar') or '').strip()[:120]
    consulta=OT.query
    if buscar:
        from sqlalchemy import or_
        termino=f'%{buscar}%'
        consulta=consulta.filter(or_(OT.numero.ilike(termino),OT.cliente.ilike(termino),OT.equipo.ilike(termino)))
    ots=consulta.order_by(OT.fecha.desc(),OT.id.desc()).limit(300).all()
    # Solo se ofrecen OT cuya cotización vigente más reciente esté aprobada.
    # Las cotizaciones anuladas no cuentan; una cotización posterior pendiente
    # o rechazada impide reutilizar una aprobación anterior.
    opciones=[]
    for ot in ots:
        cotizacion_vigente=(Cotizacion.query
            .filter(Cotizacion.ot_id==ot.id, Cotizacion.estado!='Anulada')
            .order_by(Cotizacion.id.desc()).first())
        if not cotizacion_vigente or (cotizacion_vigente.estado or '').strip().casefold()!='aprobada':
            continue
        recibidos=[c for c in ot.componentes_detalle if (c.condicion_ingreso or '').strip().casefold()=='recibido']
        opciones.append({'ot':ot,'componentes':len(recibidos),'detalle_componentes':recibidos})
    return render_template('ot_interna_nueva.html',opciones=opciones,buscar=buscar)

@app.route('/ot-internas/nueva/<int:ot_id>',methods=['POST'])
@permiso_required('planificacion')
def oti_nueva(ot_id):
    ot=db.session.get(OT,ot_id) or abort(404)
    # Validación también al generar: no basta con ocultar la OT en el listado.
    cotizacion_vigente=(Cotizacion.query
        .filter(Cotizacion.ot_id==ot.id, Cotizacion.estado!='Anulada')
        .order_by(Cotizacion.id.desc()).first())
    if not cotizacion_vigente or (cotizacion_vigente.estado or '').strip().casefold()!='aprobada':
        flash('No se puede generar una OT interna: la cotización vigente no está aprobada.')
        return redirect(url_for('oti_seleccionar'))
    ids_raw=request.form.getlist('componente_ids')
    try:
        ids={int(x) for x in ids_raw}
    except ValueError:
        abort(400)
    contenido=[c for c in oti_origen(ot) if c['componente_id'] in ids]
    if not contenido:
        flash('Seleccione al menos un componente recibido para generar la OT interna.')
        return redirect(url_for('oti_lista'))
    nuevo=OTInterna(ot_id=ot.id,numero='TEMP-'+secrets.token_hex(8),creado_por=usuario_actual().nombre,contenido_json=json.dumps(contenido,ensure_ascii=False))
    db.session.add(nuevo);db.session.flush()
    nuevo.numero='OTI-'+str(nuevo.id).zfill(6)
    db.session.commit()
    audit('OT interna creada',nuevo.numero+' / '+ot.numero)
    return redirect(url_for('oti_editar',id=nuevo.id))

@app.route('/ot-internas/<int:id>',methods=['GET','POST'])
@permiso_required('planificacion')
def oti_editar(id):
    doc=db.session.get(OTInterna,id) or abort(404)
    contenido=oti_contenido_actualizado(doc)
    if request.method=='POST':
        for ci,c in enumerate(contenido):
            for ei,e in enumerate(c['etapas']):
                prefix=f'e_{ci}_{ei}_'
                e['nombre']=(request.form.get(prefix+'nombre') or e['nombre']).strip()[:180]
                e['instrucciones']=(request.form.get(prefix+'instrucciones') or '').strip()[:3000]
                e['responsable']=(request.form.get(prefix+'responsable') or '').strip()[:120]
                e['estado']=request.form.get(prefix+'estado','Pendiente') if request.form.get(prefix+'estado') in ('Pendiente','En ejecución','Terminada') else 'Pendiente'
                try:e['horas']=max(0,float(request.form.get(prefix+'horas') or 0))
                except ValueError:e['horas']=0
        doc.contenido_json=json.dumps(contenido,ensure_ascii=False)
        doc.observaciones=(request.form.get('observaciones') or '')[:3000]
        doc.estado='Emitida' if request.form.get('accion')=='emitir' else 'Borrador'
        db.session.commit();audit('OT interna guardada',doc.numero)
        flash('OT interna guardada correctamente.')
        return redirect(url_for('oti_editar',id=id))
    trabajadores=Usuario.query.filter_by(activo=True,disponible_planificacion=True).order_by(Usuario.nombre).all()
    return render_template('ot_interna_editar.html',doc=doc,contenido=contenido,trabajadores=trabajadores)

@app.route('/ot-internas/<int:id>/pdf')
@permiso_required('planificacion')
def oti_pdf(id):
    from reportlab.lib.utils import ImageReader
    from reportlab.platypus import KeepTogether
    from xml.sax.saxutils import escape
    doc=db.session.get(OTInterna,id) or abort(404)
    contenido=oti_contenido_actualizado(doc)
    buf=BytesIO()
    pdf=SimpleDocTemplate(buf,pagesize=A4,rightMargin=35,leftMargin=35,topMargin=103,bottomMargin=55,title=doc.numero)
    w=A4[0]-70
    normal=ParagraphStyle('oti-normal',fontName='Helvetica',fontSize=8.2,leading=11,spaceAfter=0)
    small=ParagraphStyle('oti-small',parent=normal,fontSize=7.2,leading=10,textColor=colors.HexColor('#555555'))
    bold=ParagraphStyle('oti-bold',parent=normal,fontName='Helvetica-Bold')
    story=[]
    datos=[['OT PRINCIPAL',doc.ot.numero,'CLIENTE',doc.ot.cliente],['EQUIPO',doc.ot.equipo,'ESTADO',doc.estado]]
    meta=Table([[Paragraph(escape(str(v)),bold if j%2==0 else normal) for j,v in enumerate(row)] for row in datos],colWidths=[w*.18,w*.32,w*.18,w*.32])
    meta.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),colors.HexColor('#F5F5F5')),('GRID',(0,0),(-1,-1),.35,colors.HexColor('#CCCCCC')),('VALIGN',(0,0),(-1,-1),'MIDDLE'),('TOPPADDING',(0,0),(-1,-1),8),('BOTTOMPADDING',(0,0),(-1,-1),8)]))
    story.extend([meta,Spacer(1,13)])
    total=0
    for c in contenido:
        cab=Table([[Paragraph(escape(c['componente'].upper()),bold)]],colWidths=[w])
        cab.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),colors.HexColor('#E1E1E1')),('BOX',(0,0),(-1,-1),.4,colors.HexColor('#BBBBBB')),('TOPPADDING',(0,0),(-1,-1),8),('BOTTOMPADDING',(0,0),(-1,-1),8)]))
        rows=[[Paragraph('N.º',bold),Paragraph('ETAPA / INSTRUCCIONES',bold),Paragraph('RESPONSABLE',bold),Paragraph('HRS.',bold)]]
        for j,e in enumerate(c['etapas'],1):
            h=float(e.get('horas') or 0);total+=h
            desc=escape(e.get('instrucciones') or '')
            cell=Paragraph('<b>'+escape(e.get('nombre') or '')+'</b>'+(('<br/>'+desc) if desc else ''),normal)
            rows.append([str(j),cell,Paragraph(escape(e.get('responsable') or 'S/P'),small),f'{h:g}' if e.get('responsable') else ''])
        table=Table(rows,colWidths=[w*.06,w*.61,w*.23,w*.10],repeatRows=1,hAlign='LEFT')
        table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#F1F1F1')),('LINEBELOW',(0,0),(-1,-1),.35,colors.HexColor('#D5D5D5')),('VALIGN',(0,0),(-1,-1),'TOP'),('LEFTPADDING',(0,0),(-1,-1),7),('RIGHTPADDING',(0,0),(-1,-1),5),('TOPPADDING',(0,0),(-1,-1),7),('BOTTOMPADDING',(0,0),(-1,-1),7)]))
        story.extend([KeepTogether([cab,table]),Spacer(1,10)])
    summary=Table([[Paragraph('TOTAL HORAS ESTIMADAS',bold),Paragraph(f'{total:g} h',bold)]],colWidths=[w*.8,w*.2])
    summary.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),colors.HexColor('#EDEDED')),('TOPPADDING',(0,0),(-1,-1),9),('BOTTOMPADDING',(0,0),(-1,-1),9)]))
    # Leyenda de responsables presentes en esta OT; PDF en escala de grises.
    nombres={e.get('responsable','').strip() for c in contenido for e in c.get('etapas',[]) if e.get('responsable','').strip()}
    sin_planificar=any(not e.get('responsable','').strip() for c in contenido for e in c.get('etapas',[]))
    personal=Usuario.query.filter(Usuario.nombre.in_(nombres)).all() if nombres else []
    mapa={u.nombre:u for u in personal}
    leyenda=[]
    for nombre in sorted(nombres):
        u=mapa.get(nombre)
        leyenda.append(f'{(u.sigla or "—") if u else "—"} = {nombre}')
    if sin_planificar: leyenda.append('S/P = SIN PLANIFICAR (sin trabajador asignado)')
    if leyenda:
        story.extend([Spacer(1,10),Paragraph('LEYENDA DE RESPONSABLES Y PLANIFICACIÓN',bold),Spacer(1,5)])
        for item in leyenda: story.append(Paragraph(escape(item),small))
        story.append(Paragraph('Los colores de trabajadores se consultan en la OT digital y Planificación.',small))
    story.extend([summary,Spacer(1,14),Paragraph('OBSERVACIONES GENERALES',bold),Spacer(1,5),Paragraph(escape(doc.observaciones or '____________________________________________________________'),normal),Spacer(1,54)])
    firmas=Table([['____________________________','____________________________'],['JEFE DE ÁREA','RECEPCIÓN DE TRABAJOS'],['Nombre, firma y fecha','Nombre, firma y fecha']],colWidths=[w/2,w/2])
    firmas.setStyle(TableStyle([('ALIGN',(0,0),(-1,-1),'CENTER'),('FONTNAME',(0,1),(-1,1),'Helvetica-Bold'),('FONTSIZE',(0,0),(-1,-1),8),('TEXTCOLOR',(0,2),(-1,2),colors.grey),('BOTTOMPADDING',(0,0),(-1,0),8)]))
    story.append(firmas)
    def pagina(canv,pdfdoc):
        canv.saveState();pw,ph=A4
        canv.setFillColor(colors.HexColor('#D4D4D4'));canv.rect(35,ph-91,pw-70,59,stroke=0,fill=1)
        logo=Path(app.root_path)/'static/img/logo-ingepro-small.png'
        if logo.exists():
            try:
                from PIL import Image as Img,ImageOps as Ops
                src=Img.open(logo).convert('RGBA'); alpha=src.getchannel('A');g=Ops.grayscale(src.convert('RGB'));mono=Img.merge('RGBA',(g,g,g,alpha))
                canv.drawImage(ImageReader(mono),44,ph-83,width=140,height=43,mask='auto',preserveAspectRatio=True)
            except Exception: pass
        canv.setStrokeColor(colors.HexColor('#A0A0A0'));canv.line(197,ph-83,197,ph-41)
        canv.setFillColor(colors.HexColor('#222222'));canv.setFont('Helvetica-Bold',12);canv.drawString(211,ph-54,'ORDEN DE TRABAJO INTERNA')
        canv.setFont('Helvetica',9);canv.drawString(211,ph-69,'DIVISIÓN MAESTRANZA  |  '+doc.numero)
        canv.setStrokeColor(colors.HexColor('#CCCCCC'));canv.line(35,42,pw-35,42)
        canv.setFont('Helvetica',7);canv.drawString(35,30,'INGEPRO · DIVISIÓN MAESTRANZA');canv.drawRightString(pw-35,30,f'Página {pdfdoc.page}')
        canv.restoreState()
    pdf.build(story,onFirstPage=pagina,onLaterPages=pagina)
    buf.seek(0)
    return send_file(buf,mimetype='application/pdf',as_attachment=False,download_name=doc.numero+'.pdf')


@app.route('/produccion')
@permiso_required('produccion')
def produccion():
    buscar=(request.args.get('buscar') or '').strip()
    filas=OTReparacionSeleccionada.query.order_by(OTReparacionSeleccionada.ot_id.desc(),OTReparacionSeleccionada.ot_componente_id).all()
    if buscar:
        ots=OT.query.filter((OT.numero.ilike('%'+buscar+'%')) | (OT.equipo.ilike('%'+buscar+'%')) | (OT.cliente.ilike('%'+buscar+'%'))).with_entities(OT.id).all()
        ids=[r[0] for r in ots]
        filas=[r for r in filas if r.ot_id in ids]
    ids_ot={r.ot_id for r in filas}; ids_comp={r.ot_componente_id for r in filas}; ids_rep={r.reparacion_maestra_id for r in filas}
    ots={o.id:o for o in OT.query.filter(OT.id.in_(ids_ot)).all()} if ids_ot else {}
    comps={c.id:c for c in OTComponente.query.filter(OTComponente.id.in_(ids_comp)).all()} if ids_comp else {}
    reps={r.id:r for r in ReparacionMaestra.query.filter(ReparacionMaestra.id.in_(ids_rep)).all()} if ids_rep else {}
    etapas=ProduccionEtapa.query.filter(ProduccionEtapa.ot_componente_id.in_(ids_comp)).all() if ids_comp else []
    estados={(e.ot_componente_id,e.reparacion_maestra_id):e for e in etapas}
    actividades=PlanActividad.query.filter(PlanActividad.ot_componente_id.in_(ids_comp)).all() if ids_comp else []
    plan={}
    for a in actividades:
        plan.setdefault((a.ot_componente_id,a.reparacion_maestra_id),[]).append(a)
    grupos={}
    for f in filas:
        ot=ots.get(f.ot_id); comp=comps.get(f.ot_componente_id); rep=reps.get(f.reparacion_maestra_id)
        if not ot or not comp or not rep or comp.condicion_ingreso!='Recibido': continue
        key=(ot.id,comp.id)
        if key not in grupos: grupos[key]={'ot':ot,'componente':comp,'etapas':[]}
        registro=estados.get((comp.id,rep.id))
        asignaciones=plan.get((comp.id,rep.id),[])
        estado=registro.estado if registro else ('En ejecución' if asignaciones and any(a.estado in ('En ejecución','En proceso') for a in asignaciones) else 'Pendiente')
        grupos[key]['etapas'].append({'rep':rep,'estado':estado,'registro':registro,'asignaciones':asignaciones})
    ordenes={}
    for (ot_id,comp_id),g in grupos.items():
        g['etapas'].sort(key=lambda e:(e['rep'].secuencia or 0,e['rep'].id))
        if ot_id not in ordenes:
            ordenes[ot_id]={'ot':g['ot'],'componentes':[],'total':0,'terminadas':0}
        ordenes[ot_id]['componentes'].append(g)
        ordenes[ot_id]['total']+=len(g['etapas'])
        ordenes[ot_id]['terminadas']+=sum(e['estado']=='Terminada' for e in g['etapas'])
    for orden in ordenes.values():
        orden['componentes'].sort(key=lambda g:g['componente'].id)
    if 'produccion_token' not in session: session['produccion_token']=secrets.token_urlsafe(24)
    return render_template('produccion.html',ordenes=list(ordenes.values()),buscar=buscar,gerencia=usuario_actual().es_admin,token=session['produccion_token'])

@app.route('/produccion/terminar/<int:ot_id>/<int:comp_id>/<int:rep_id>',methods=['POST'])
@permiso_required('produccion')
def produccion_terminar(ot_id,comp_id,rep_id):
    if not secrets.compare_digest(request.form.get('token',''),session.get('produccion_token','')): abort(400)
    seleccionado=OTReparacionSeleccionada.query.filter_by(ot_id=ot_id,ot_componente_id=comp_id,reparacion_maestra_id=rep_id).first_or_404()
    comp=OTComponente.query.filter_by(id=comp_id,ot_id=ot_id,condicion_ingreso='Recibido').first_or_404()
    rep=ReparacionMaestra.query.filter_by(id=rep_id,componente_modelo_id=comp.componente_modelo_id).first_or_404()
    asignaciones=PlanActividad.query.filter_by(ot_id=ot_id,ot_componente_id=comp_id,reparacion_maestra_id=rep_id).all()
    if not asignaciones:
        flash('Esta etapa no tiene planificación. No se puede cerrar.')
        return redirect(url_for('produccion'))
    etapa=ProduccionEtapa.query.filter_by(ot_componente_id=comp_id,reparacion_maestra_id=rep_id).first()
    if etapa and etapa.estado=='Terminada':
        flash('Esta etapa ya fue terminada.')
        return redirect(url_for('produccion'))
    anteriores=OTReparacionSeleccionada.query.filter_by(ot_id=ot_id,ot_componente_id=comp_id).all()
    prev_ids=[r.reparacion_maestra_id for r in anteriores]
    prev_reps=ReparacionMaestra.query.filter(ReparacionMaestra.id.in_(prev_ids)).order_by(ReparacionMaestra.secuencia,ReparacionMaestra.id).all()
    for anterior in prev_reps:
        if anterior.id==rep_id: break
        prev_estado=ProduccionEtapa.query.filter_by(ot_componente_id=comp_id,reparacion_maestra_id=anterior.id).first()
        if not prev_estado or prev_estado.estado!='Terminada':
            flash('Primero debe finalizar la etapa anterior: '+anterior.nombre)
            return redirect(url_for('produccion'))
    if not etapa:
        etapa=ProduccionEtapa(ot_id=ot_id,ot_componente_id=comp_id,reparacion_maestra_id=rep_id)
        db.session.add(etapa)
    etapa.estado='Terminada'; etapa.observacion=(request.form.get('observacion') or '').strip()[:3000]
    etapa.terminado_por_id=usuario_actual().id; etapa.terminado_fecha=datetime.utcnow()
    db.session.commit()
    audit('Etapa de reparación terminada',f'OT {ot_id}; componente {comp_id}; reparación {rep.nombre}; jefatura {usuario_actual().nombre}')
    flash('Etapa terminada y registrada. La siguiente etapa queda disponible según su planificación.')
    return redirect(url_for('produccion',buscar=request.form.get('buscar','')))

def ing_migracion_v781():
    from sqlalchemy import inspect, text
    if 'informe_ingenieria' not in inspect(db.engine).get_table_names(): return
    cols={c['name'] for c in inspect(db.engine).get_columns('informe_ingenieria')}
    primera_instalacion='firmado_por_id' not in cols
    for n,t in {'firmado_por_id':'INTEGER','firmado_fecha':'TIMESTAMP','firma_datos_json':'TEXT'}.items():
        if n not in cols: db.session.execute(text(f'ALTER TABLE informe_ingenieria ADD COLUMN {n} {t}'))
    # El estado VIGENTE anterior representa un informe aún editable.
    db.session.execute(text("UPDATE informe_ingenieria SET estado='BORRADOR' WHERE estado='VIGENTE'"))
    # Autorizar inicialmente solo al administrador especificado, nunca a otros usuarios por defecto.
    if primera_instalacion: db.session.execute(text("""UPDATE usuario SET ing_profesion='INGENIERO MECÁNICO',
        ing_categoria='CATEGORÍA I (NIVEL 1)',ing_certificacion='3894-2026',
        ing_firma_autorizada=TRUE
        WHERE lower(username)='javierzurita' AND lower(rol) IN ('administrador','admin','administrator')
        AND (ing_certificacion IS NULL OR ing_certificacion='3894-2026')"""))
    db.session.commit()

from fabricacion import instalar as instalar_fabricacion
instalar_fabricacion(app, db, login_required, usuario_actual)

app.extensions['fab_otf_plan']={'usuario':lambda uid: db.session.get(Usuario,uid) if uid else None,'validar':validar_cupo,'workers':operarios_planificables}
SUPERVISOR_GET.update({'fab_otf_lista','fab_otf_ver','fab_produccion_lista','fab_produccion_ver'})
SUPERVISOR_POST.update({'fab_otf_ver','fab_produccion_ver'})
with app.app_context(): db.create_all(); asegurar_columnas(); ing_migracion_v781(); seed_maestros()

# ======================= INGENIERÍA V7.80 =======================
ING_TIPOS=('VENTILADOR','IMPULSOR','ROTOR','EJE','POLEA')
ING_CAMPOS=('correo','responsable','cargo','area','subarea','prioridad','descripcion','analista',
 'codigo_balance','tarjeta','peso_prueba','alabes','rpm','modo_falla','rms','peso_equipo',
 'planos','diametro','radio','apoyo','comentarios','norma','recomendacion','cierre',
 'desequilibrio_1','desequilibrio_2','desequilibrio_3','desequilibrio_permitido',
 'grado','masa_correccion','foto1_pie','foto2_pie','realizado_por','revisado_por',
 'aprobado_por','realizado_cargo','revisado_cargo','aprobado_cargo',
 'realizado_correo','revisado_correo','aprobado_correo',
 'realizado_telefono','revisado_telefono','aprobado_telefono')
ING_ANALISTA={
 'nombre':'JAVIER ZURITA ARAYA', 'profesion':'INGENIERO MECÁNICO',
 'rut':'14.108.431-3', 'especialidad':'ANÁLISIS DE VIBRACIONES',
 'categoria':'CATEGORÍA I (NIVEL 1)', 'codigo':'3894-2026'}

def ing_firmantes():
    return Usuario.query.filter(Usuario.activo.is_(True),Usuario.ing_firma_autorizada.is_(True)).order_by(Usuario.nombre).all()

def ing_puede_firmar(u):
    return bool(u and u.activo and u.ing_firma_autorizada and
        (u.ing_profesion=='INGENIERO MECÁNICO' or (u.ing_categoria and u.ing_certificacion)))

def ing_datos_firma(u):
    return {'nombre':u.nombre,'profesion':u.ing_profesion or u.cargo or '',
            'rut':u.rut or '', 'categoria':u.ing_categoria or '',
            'codigo':u.ing_certificacion or ''}

ING_REQUERIDOS_CIERRE=('descripcion','rpm','peso_equipo','planos','grado','norma','recomendacion','cierre')

def ing_faltantes(informe):
    d=informe.datos
    faltan=[x.upper().replace('_',' ') for x in ING_REQUERIDOS_CIERRE if not str(d.get(x) or '').strip()]
    if not (informe.foto1 or informe.foto2): faltan.append('AL MENOS UNA FOTOGRAFÍA')
    return faltan

def ing_foto_optimizada(archivo):
    if not archivo or not archivo.filename: return None
    if (archivo.mimetype or '').lower() not in ('image/jpeg','image/png','image/webp'):
        raise ValueError('SOLO SE ADMITEN FOTOGRAFÍAS JPG, PNG O WEBP.')
    contenido=archivo.read(12*1024*1024+1)
    if len(contenido)>12*1024*1024: raise ValueError('LA FOTOGRAFÍA SUPERA 12 MB.')
    from PIL import UnidentifiedImageError
    try:
        im=PILImage.open(BytesIO(contenido)); im.verify()
        im=PILImage.open(BytesIO(contenido)); im=ImageOps.exif_transpose(im)
        if im.width*im.height>35000000: raise ValueError('LA IMAGEN ES DEMASIADO GRANDE.')
        im.thumbnail((1600,1600)); im=im.convert('RGB')
        buf=BytesIO(); im.save(buf,'JPEG',quality=78,optimize=True)
        return buf.getvalue()
    except (UnidentifiedImageError,OSError) as e: raise ValueError('ARCHIVO DE IMAGEN NO VÁLIDO.') from e

@app.route('/ingenieria')
@permiso_required('ingenieria')
def ingenieria_lista():
    buscar=(request.args.get('buscar') or '').strip()
    q=InformeIngenieria.query.join(OT)
    if buscar:
        patron=f'%{buscar}%'
        if buscar.upper().startswith('ING-') and buscar[4:].isdigit():
            q=q.filter(InformeIngenieria.id==int(buscar[4:]))
        else:
            q=q.filter(db.or_(OT.numero.ilike(patron),OT.cliente.ilike(patron),OT.equipo.ilike(patron)))
    return render_template('ingenieria_lista.html',informes=q.order_by(InformeIngenieria.id.desc()).limit(250).all(),buscar=buscar)

@app.route('/ingenieria/nuevo',methods=['GET','POST'])
@permiso_required('ingenieria')
def ingenieria_nuevo():
    ots=OT.query.order_by(OT.id.desc()).limit(500).all()
    elegido=request.args.get('ot_id',type=int)
    if request.method=='POST':
        ot=db.session.get(OT,request.form.get('ot_id',type=int))
        tipo=(request.form.get('tipo') or '').strip().upper()
        if not ot or tipo not in ING_TIPOS:
            flash('SELECCIONA UNA OT Y UN TIPO DE ELEMENTO VÁLIDOS.')
            return render_template('ingenieria_form.html',informe=None,ots=ots,tipos=ING_TIPOS,datos=request.form,ot_elegida=elegido,analista=ING_ANALISTA,firmantes=ing_firmantes())
        datos={k:(request.form.get(k) or '').strip()[:5000] for k in ING_CAMPOS}
        try:
            foto1=ing_foto_optimizada(request.files.get('foto1'))
            foto2=ing_foto_optimizada(request.files.get('foto2'))
        except ValueError as e:
            flash(str(e));return render_template('ingenieria_form.html',informe=None,ots=ots,tipos=ING_TIPOS,datos=datos,ot_elegida=ot.id,analista=ING_ANALISTA,firmantes=ing_firmantes())
        informe=InformeIngenieria(ot_id=ot.id,tipo=tipo,datos_json=json.dumps(datos,ensure_ascii=False),foto1=foto1,foto2=foto2,creado_por_id=usuario_actual().id)
        db.session.add(informe);db.session.commit();audit('Informe ingeniería creado',informe.numero)
        flash('INFORME CREADO CORRECTAMENTE.');return redirect(url_for('ingenieria_editar',iid=informe.id))
    return render_template('ingenieria_form.html',informe=None,ots=ots,tipos=ING_TIPOS,datos={},ot_elegida=elegido,analista=ING_ANALISTA,firmantes=ing_firmantes())

@app.route('/ingenieria/<int:iid>/editar',methods=['GET','POST'])
@permiso_required('ingenieria')
def ingenieria_editar(iid):
    informe=db.session.get(InformeIngenieria,iid) or abort(404)
    if request.method=='POST':
        if informe.estado in ('ANULADO','FINALIZADO'): abort(403)
        tipo=(request.form.get('tipo') or '').strip().upper()
        if tipo not in ING_TIPOS: flash('TIPO DE ELEMENTO NO VÁLIDO.');return redirect(request.url)
        datos={k:(request.form.get(k) or '').strip()[:5000] for k in ING_CAMPOS}
        try:
            fotos={k:ing_foto_optimizada(request.files.get(k)) for k in ('foto1','foto2')}
        except ValueError as e:
            flash(str(e));return redirect(request.url)
        informe.tipo=tipo;informe.datos_json=json.dumps(datos,ensure_ascii=False)
        for k,v in fotos.items():
            if v is not None: setattr(informe,k,v)
            elif request.form.get('quitar_'+k)=='1': setattr(informe,k,None)
        accion=request.form.get('accion','guardar')
        if accion=='finalizar':
            u=usuario_actual()
            if not ing_puede_firmar(u):
                db.session.rollback();abort(403)
            faltan=ing_faltantes(informe)
            if faltan:
                db.session.commit()
                flash('AVANCE GUARDADO. PARA FINALIZAR FALTA: '+', '.join(faltan))
                return redirect(url_for('ingenieria_editar',iid=iid))
            informe.estado='FINALIZADO'
            informe.firmado_por_id=u.id
            informe.firmado_fecha=datetime.utcnow()
            informe.firma_datos_json=json.dumps(ing_datos_firma(u),ensure_ascii=False)
            db.session.commit();audit('Informe ingeniería finalizado y firmado',informe.numero)
            flash('INFORME FINALIZADO Y FIRMADO.');return redirect(url_for('ingenieria_editar',iid=iid))
        informe.estado='EN PROCESO' if accion=='proceso' else ('EN PROCESO' if informe.estado=='EN PROCESO' else 'BORRADOR')
        db.session.commit();audit('Avance ingeniería guardado',informe.numero)
        flash('AVANCE GUARDADO CORRECTAMENTE EN BASE DE DATOS.');return redirect(url_for('ingenieria_editar',iid=iid))
    return render_template('ingenieria_form.html',informe=informe,ots=[informe.ot],tipos=ING_TIPOS,datos=informe.datos,ot_elegida=informe.ot_id,analista=ING_ANALISTA,firmantes=ing_firmantes())

@app.route('/ingenieria/<int:iid>/foto/<int:n>')
@permiso_required('ingenieria')
def ingenieria_foto(iid,n):
    informe=db.session.get(InformeIngenieria,iid) or abort(404)
    if n not in (1,2): abort(404)
    foto=getattr(informe,f'foto{n}')
    if not foto: abort(404)
    resp=send_file(BytesIO(foto),mimetype='image/jpeg')
    resp.headers['Cache-Control']='private, no-store'
    return resp

@app.route('/ingenieria/<int:iid>/anular',methods=['POST'])
@permiso_required('ingenieria')
def ingenieria_anular(iid):
    if not usuario_actual().es_admin: abort(403)
    informe=db.session.get(InformeIngenieria,iid) or abort(404)
    if informe.estado=='FINALIZADO': abort(403)
    informe.estado='ANULADO';db.session.commit();audit('Informe ingeniería anulado',informe.numero)
    flash('INFORME ANULADO; EL NÚMERO SE CONSERVA.');return redirect(url_for('ingenieria_lista'))

@app.route('/ingenieria/<int:iid>/pdf')
@permiso_required('ingenieria')
def ingenieria_pdf(iid):
    informe = db.session.get(InformeIngenieria, iid) or abort(404)
    d, ot = informe.datos, informe.ot
    from reportlab.lib import colors as C
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import KeepTogether
    blue=C.HexColor('#174C75'); pale=C.HexColor('#EAF0F5'); grey=C.HexColor('#5D6B78')
    line=C.HexColor('#D7E0E8'); white=C.white
    body=ParagraphStyle('b',fontName='Helvetica',fontSize=8,leading=11)
    label=ParagraphStyle('l',parent=body,fontName='Helvetica-Bold',fontSize=7,textColor=grey)
    strong=ParagraphStyle('s',parent=body,fontName='Helvetica-Bold',textColor=blue)
    tiny=ParagraphStyle('t',parent=body,fontSize=7,leading=9)
    center=ParagraphStyle('c',parent=body,alignment=TA_CENTER)
    def para(v,style=body):
        return Paragraph(xml_escape(str(v if v is not None and str(v)!='' else '—')).replace('\n','<br/>'),style)
    def section(n,name):
        t=Table([[para(n+' | '+name,ParagraphStyle('sec'+n,parent=strong,textColor=white,fontSize=9))]],colWidths=[178*mm])
        t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),blue),('TOPPADDING',(0,0),(-1,-1),7),('BOTTOMPADDING',(0,0),(-1,-1),7)]))
        return [Spacer(1,2*mm),t,Spacer(1,0.5*mm)]
    def kv(items):
        rows=[]
        for j in range(0,len(items),2):
            pair=items[j:j+2]
            row=[]
            for k,v in pair:row.append([para(k,label),para(v,body)])
            if len(pair)==1:row.append('')
            rows.append(row)
        t=Table(rows,colWidths=[89*mm,89*mm],hAlign='LEFT')
        t.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'TOP'),('LINEBELOW',(0,0),(-1,-1),.35,line),('LEFTPADDING',(0,0),(-1,-1),7),('TOPPADDING',(0,0),(-1,-1),2),('BOTTOMPADDING',(0,0),(-1,-1),2)]))
        return t
    def measurements(items):
        rows=[[para('PARÁMETRO',label),para('VALOR REGISTRADO',label)]]+[[para(k),para(v,strong)] for k,v in items]
        t=Table(rows,colWidths=[95*mm,83*mm],repeatRows=1)
        t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),pale),('LINEBELOW',(0,0),(-1,-1),.4,line),('VALIGN',(0,0),(-1,-1),'MIDDLE'),('TOPPADDING',(0,0),(-1,-1),4),('BOTTOMPADDING',(0,0),(-1,-1),4)]))
        return t
    def photo(blob):
        if not blob:return para('SIN FOTOGRAFÍA',center)
        try:
            im=PILImage.open(BytesIO(blob)); im.thumbnail((950,650)); im=im.convert('RGB')
            tmp=BytesIO();im.save(tmp,format='JPEG',quality=78,optimize=True);tmp.seek(0)
            w,h=im.size;scale=min(79*mm/w,40*mm/h)
            return Image(tmp,width=w*scale,height=h*scale)
        except Exception:return para('FOTOGRAFÍA NO DISPONIBLE',center)
    def header(subtitle):
        logo=Path(app.root_path)/'static'/'img'/'logo-ingepro.png'
        if logo.exists():
            try:
                im=PILImage.open(logo);w,h=im.size;scale=min(44*mm/w,14*mm/h)
                mark=Image(str(logo),width=w*scale,height=h*scale)
            except Exception:mark=para('INGEPRO',strong)
        else:mark=para('INGEPRO',strong)
        t=Table([[mark,[para('INFORME TÉCNICO DE BALANCEO DINÁMICO',strong),para(subtitle,tiny),para(informe.numero,tiny)]]],colWidths=[57*mm,121*mm])
        t.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'MIDDLE'),('ALIGN',(1,0),(1,0),'RIGHT'),('LINEBELOW',(0,0),(-1,-1),2,blue),('BOTTOMPADDING',(0,0),(-1,-1),10)]))
        return t
    def con_unidad(valor, unidad):
        """Muestra la unidad solo si existe un valor; no altera los datos guardados."""
        if valor is None or str(valor).strip() in ('', '—', 'None'):
            return '—'
        valor = str(valor).strip()
        return valor if valor.lower().endswith(' '+unidad.lower()) else valor+' '+unidad
    def unidad_configurada(valor, clave):
        # No inventar unidades de RMS: su magnitud puede ser desplazamiento,
        # velocidad o aceleración, según el instrumento y la medición.
        unidad = str(d.get(clave+'_unidad') or '').strip()
        return con_unidad(valor, unidad) if unidad else valor
    story=[header('DIVISIÓN INGENIERÍA'),Spacer(1,3*mm)]
    story.append(kv([('ORDEN DE TRABAJO',ot.numero),('FECHA',informe.fecha.strftime('%d/%m/%Y')),('ESTADO DEL INFORME',informe.estado),('N.º DE INFORME',informe.numero)]))
    story+=section('01','IDENTIFICACIÓN GENERAL')
    story.append(kv([('CLIENTE',ot.cliente),('EQUIPO',ot.equipo),('ELEMENTO',informe.tipo),('N.º TARJETA',d.get('tarjeta') or ot.serie),('DESCRIPCIÓN',d.get('descripcion') or ot.componente),('MODO DE FALLA',d.get('modo_falla')),('ANALISTA',d.get('analista') or ING_ANALISTA['nombre']),('REGISTRO ANALISTA DE VIBRACIONES','3894-2026'),('RESPONSABLE CLIENTE',d.get('responsable')),('CARGO',d.get('cargo')),('CORREO',d.get('correo')),('ÁREA / SUBÁREA',str(d.get('area') or '—')+' / '+str(d.get('subarea') or '—')),('PRIORIDAD',d.get('prioridad')),('CÓDIGO BALANCEADORA',d.get('codigo_balance'))]))
    story+=section('02','REGISTRO FOTOGRÁFICO')
    f=Table([[photo(informe.foto1),photo(informe.foto2)],[para(d.get('foto1_pie') or 'FIG. 01 · ELEMENTO',tiny),para(d.get('foto2_pie') or 'FIG. 02 · REGISTRO DE BALANCEO',tiny)]],colWidths=[89*mm,89*mm])
    f.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'MIDDLE'),('ALIGN',(0,0),(-1,0),'CENTER'),('BOX',(0,0),(-1,-1),.4,line),('INNERGRID',(0,0),(-1,-1),.4,line),('TOPPADDING',(0,0),(-1,0),7),('BOTTOMPADDING',(0,0),(-1,-1),7)]))
    story.append(f)
    story+=section('03','DATOS TÉCNICOS DEL ENSAYO')
    story.append(kv([('PESO DEL IMPULSOR',con_unidad(d.get('peso_equipo'),'kg')),('VELOCIDAD DE BALANCEO',con_unidad(d.get('rpm'),'rpm')),('DIÁMETRO DEL IMPULSOR',con_unidad(d.get('diametro'),'mm')),('RADIO DE CORRECCIÓN',con_unidad(d.get('radio'),'mm')),('PLANOS',d.get('planos')),('N.º ÁLABES',d.get('alabes')),('PESO DE PRUEBA',con_unidad(d.get('peso_prueba'),'g')),('AMPLITUD RMS',unidad_configurada(d.get('rms'),'rms')),('TIPO DE APOYO',d.get('apoyo'))]))
    # Flujo continuo: evita una pagina intermedia casi vacia.
    story+=section('04','RESULTADOS DE BALANCEO')
    story.append(measurements([('DESEQUILIBRIO INICIAL',con_unidad(d.get('desequilibrio_1'),'g.mm')),('DESEQUILIBRIO INTERMEDIO 2',con_unidad(d.get('desequilibrio_2'),'g.mm')),('DESEQUILIBRIO RESIDUAL REGISTRADO',con_unidad(d.get('desequilibrio_3'),'g.mm')),('DESEQUILIBRIO PERMISIBLE',con_unidad(d.get('desequilibrio_permitido'),'g.mm')),('GRADO DE CALIDAD',d.get('grado')),('MASA DE CORRECCIÓN',con_unidad(d.get('masa_correccion'),'g'))]))
    story+=section('05','COMENTARIOS Y REFERENCIA NORMATIVA')
    story.extend([para(d.get('comentarios')),Spacer(1,2*mm),para('NORMA DECLARADA: '+str(d.get('norma') or 'NO INDICADA'),strong)])
    story+=section('06','RECOMENDACIÓN Y CIERRE')
    story.extend([para('RECOMENDACIÓN: '+str(d.get('recomendacion') or '—')),Spacer(1,2*mm),para('CIERRE: '+str(d.get('cierre') or '—'))])
    story+=section('07','RESPONSABLE TÉCNICO')
    if informe.estado=='FINALIZADO' and informe.firma_datos_json:
        firma=json.loads(informe.firma_datos_json)
        story.append(kv([('NOMBRE',firma.get('nombre') or 'JAVIER ZURITA ARAYA'),('PROFESIÓN',firma.get('profesion')),('CERTIFICACIÓN',firma.get('categoria')),('REGISTRO ANALISTA DE VIBRACIONES','3894-2026'),('CÓDIGO DE CERTIFICACIÓN',firma.get('codigo')),('FECHA DE FIRMA',informe.firmado_fecha.strftime('%d/%m/%Y %H:%M UTC') if informe.firmado_fecha else '—')]))
    else:
        story.append(para('JAVIER ZURITA ARAYA · INGENIERO MECÁNICO · ANALISTA DE VIBRACIONES · REGISTRO 3894-2026',strong))
        story.append(para('DOCUMENTO EN BORRADOR / EN PROCESO. SIN FIRMA NI APROBACIÓN TÉCNICA.',tiny))
    story+=section('08','PERSONAL DE INSPECCIÓN')
    cells=[]
    for k,title in [('realizado','MONTAJE Y BALANCEO ESTÁTICO'),('revisado','REVISADO POR'),('aprobado','APROBADO POR')]:
        nombre = d.get(k+'_por') or '—'
        if k == 'aprobado':
            nombre = 'JAVIER ZURITA ARAYA'
            cargo = 'INGENIERO MECÁNICO'
            detalle = 'REG. ANALISTA DE VIBRACIONES 3894-2026'
        else:
            cargo = d.get(k+'_cargo') or '—'
            detalle = None
        cell=[para(title,strong),Spacer(1,2*mm),para(nombre),para(cargo,tiny)]
        if detalle: cell.append(para(detalle,tiny))
        cells.append(cell)
    signatures=Table([cells],colWidths=[178*mm/3]*3)
    signatures.setStyle(TableStyle([('BOX',(0,0),(-1,-1),.4,line),('INNERGRID',(0,0),(-1,-1),.4,line),('VALIGN',(0,0),(-1,-1),'TOP'),('TOPPADDING',(0,0),(-1,-1),8),('BOTTOMPADDING',(0,0),(-1,-1),8)]))
    story.append(signatures)
    def footer(canvas,doc):
        canvas.saveState();canvas.setStrokeColor(line);canvas.line(16*mm,15*mm,194*mm,15*mm)
        canvas.setFillColor(grey);canvas.setFont('Helvetica',7)
        canvas.drawString(16*mm,11*mm,'INGEPRO · DIVISIÓN INGENIERÍA · '+('FIRMADO' if informe.estado=='FINALIZADO' else 'NO FIRMADO'))
        canvas.drawRightString(194*mm,11*mm,f'PÁGINA {doc.page}')
        canvas.restoreState()
    buf=BytesIO()
    pdf=SimpleDocTemplate(buf,pagesize=A4,leftMargin=16*mm,rightMargin=16*mm,topMargin=13*mm,bottomMargin=19*mm,title=f'INGEPRO {informe.numero}')
    pdf.build(story,onFirstPage=footer,onLaterPages=footer)
    buf.seek(0)
    return send_file(buf,mimetype='application/pdf',as_attachment=False,download_name=f'INGEPRO_{informe.numero}.pdf')


if __name__=='__main__': app.run(host='0.0.0.0',port=int(os.environ.get('PORT',5000)),debug=True)
