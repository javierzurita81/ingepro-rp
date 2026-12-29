from datetime import date, datetime, timezone
from flask import request, render_template, redirect, url_for, abort, flash, session, make_response
import secrets, math
from sqlalchemy.exc import IntegrityError

ESTADOS=['OTF creada','En planificación','Planificada','En ejecución','OTF terminada','Despachada','Recibida']

def instalar(app, db, login_required, usuario_actual, Cot, Linea, evento, Catalogo, Componente, Plano):
    class Orden(db.Model):
        __tablename__='fab_otf'
        id=db.Column(db.Integer,primary_key=True)
        linea_id=db.Column(db.Integer,db.ForeignKey('fab_cotizacion_linea.id'),nullable=False)
        cantidad=db.Column(db.Integer,nullable=False)
        cot_id=db.Column(db.Integer,db.ForeignKey('fab_cotizacion.id'),nullable=False,index=True)
        fecha=db.Column(db.Date,nullable=False,default=date.today)
        estado=db.Column(db.String(40),nullable=False,default=ESTADOS[0])
        guia=db.Column(db.String(180))
        despacho=db.Column(db.Date)
        recepcion=db.Column(db.Date)
        linea=db.relationship(Linea)
        cot=db.relationship(Cot)
        procesos=db.relationship('FabOTFProceso',order_by='FabOTFProceso.id')
        @property
        def numero(self): return f'OTF-{self.fecha.year}-{self.id:04d}'
    class FabOTFProceso(db.Model):
        __tablename__='fab_otf_proceso'
        id=db.Column(db.Integer,primary_key=True)
        orden_id=db.Column(db.Integer,db.ForeignKey('fab_otf.id'),nullable=False)
        nombre=db.Column(db.String(200),nullable=False)
        no_aplica=db.Column(db.Boolean,nullable=False,default=False)
        terminada=db.Column(db.Boolean,nullable=False,default=False)
        asignaciones=db.relationship('FabOTFAsignacion',order_by='FabOTFAsignacion.dia')
        __table_args__=(db.UniqueConstraint('orden_id','nombre'),)
    class FabOTFAsignacion(db.Model):
        __tablename__='fab_otf_asignacion'
        id=db.Column(db.Integer,primary_key=True)
        proceso_id=db.Column(db.Integer,db.ForeignKey('fab_otf_proceso.id'),nullable=False)
        usuario_id=db.Column(db.Integer,db.ForeignKey('usuario.id'),nullable=False,index=True)
        dia=db.Column(db.Date,nullable=False,index=True)
        horas=db.Column(db.Float,nullable=False)
        __table_args__=(db.UniqueConstraint('proceso_id','usuario_id','dia'),)
    class Historial(db.Model):
        __tablename__='fab_otf_evento'
        id=db.Column(db.Integer,primary_key=True)
        orden_id=db.Column(db.Integer,db.ForeignKey('fab_otf.id'),nullable=False)
        fecha=db.Column(db.DateTime(timezone=True),nullable=False)
        usuario=db.Column(db.String(120),nullable=False)
        detalle=db.Column(db.String(500),nullable=False)
    def acceso():
        u=usuario_actual()
        if not u or not (u.es_admin or (u.rol or '').strip().casefold()=='supervisor de producción'): abort(403)
        session.setdefault('otf_csrf',secrets.token_hex(32))
        if request.method=='POST' and not secrets.compare_digest(session['otf_csrf'],request.form.get('csrf','')): abort(403)
        return u
    def sincronizar(c,u):
        ordenes=Orden.query.filter_by(cot_id=c.id).order_by(Orden.id).all()
        anterior=c.estado
        c.estado=min((o.estado for o in ordenes),key=ESTADOS.index)
        if any(r[2]>0 for r in partidas(c)): c.estado=ESTADOS[0]
        c.ot=', '.join(o.numero for o in ordenes)[:180]
        c.guia=', '.join(dict.fromkeys(o.guia for o in ordenes if o.guia))[:180]
        if anterior!=c.estado: evento(c,u,anterior,'Seguimiento automático OTF')
    def partidas(c):
        ordenes=Orden.query.filter_by(cot_id=c.id).order_by(Orden.id).all()
        return [(l, [o for o in ordenes if o.linea_id==l.id], l.cantidad-sum(o.cantidad for o in ordenes if o.linea_id==l.id)) for l in c.lineas]
    def crear(c,u):
        if c.estado!='Aprobada' and not Orden.query.filter_by(cot_id=c.id).first(): raise ValueError('La cotización debe estar aprobada.')
        lid=request.form.get('linea_id',type=int); cantidad=request.form.get('cantidad',type=int)
        fila=next((r for r in partidas(c) if r[0].id==lid),None)
        if not fila or cantidad is None or cantidad<1 or cantidad>fila[2]: raise ValueError('Cantidad inválida o superior al saldo pendiente.')
        o=Orden(linea_id=lid,cot_id=c.id,cantidad=cantidad)
        db.session.add(o); db.session.flush(); sincronizar(c,u); registrar(o,u,'Creación de partida')
    def registrar(o,u,detalle): db.session.add(Historial(orden_id=o.id,fecha=datetime.now(timezone.utc),usuario=u.nombre,detalle=detalle))
    def ocupadas(uid,dia):
        return sum(a.horas for a in FabOTFAsignacion.query.filter_by(usuario_id=uid,dia=dia).join(FabOTFProceso).join(Orden).filter(Orden.estado.in_(ESTADOS[1:4]),FabOTFProceso.terminada.is_(False)).all())
    def gantt():
        salida=[]
        for o in Orden.query.filter(Orden.estado.in_(ESTADOS[1:4])).order_by(Orden.id):
            salida.append(dict(id='F'+str(o.id),numero=o.numero+' · '+o.estado,otf=True,url=url_for('fab_otf_ver',ident=o.id),components=[dict(id=o.id,nombre=o.linea.descripcion+' × '+str(o.cantidad),tasks=[dict(name=p.nombre,rep=None,no_aplica=p.no_aplica,assignments=[dict(id=a.id,worker=a.usuario_id,start=a.dia.isoformat(),end=a.dia.isoformat(),hours=a.horas) for a in p.asignaciones]) for p in o.procesos])]))
        return salida
    app.extensions['fab_otf']={'crear':crear,'partidas':partidas,'existe':lambda c: Orden.query.filter_by(cot_id=c.id).first() is not None,'ocupadas':ocupadas,'gantt':gantt}
    from fabricacion_produccion import instalar as instalar_produccion
    instalar_produccion(app,db,login_required,usuario_actual,Catalogo,Componente,Plano,Orden,Cot,sincronizar,registrar)
    @app.route('/fabricacion/otf')
    @login_required
    def fab_otf_lista():
        acceso(); return render_template('fabricacion_otf.html',ordenes=Orden.query.order_by(Orden.id.desc()).all(),o=None)
    @app.route('/fabricacion/otf/<int:ident>',methods=['GET','POST'])
    @login_required
    def fab_otf_ver(ident):
        u=acceso(); helpers=app.extensions['fab_otf_plan']; o=db.session.get(Orden,ident)
        if not o: abort(404)
        if request.method=='POST':
            try:
                c=Cot.query.filter_by(id=o.cot_id).with_for_update().first(); db.session.refresh(o)
                accion=request.form.get('accion'); anterior=o.estado
                control=app.extensions['fab_produccion']['control'](o)
                if control:
                    if accion in ('terminar','despachar','recibir'):
                        raise ValueError('Esta OTF se cierra y despacha exclusivamente desde Control de Producción Fabricación.')
                    if not control.usa_plan:
                        raise ValueError('Esta OTF utiliza control directo por lotes. Registre los avances en Producción.')
                if accion=='aceptar' and o.estado==ESTADOS[0]: o.estado=ESTADOS[1]
                elif accion=='proceso' and o.estado==ESTADOS[1]:
                    nombre=request.form.get('nombre','').strip().upper()
                    if not nombre or len(nombre)>200: raise ValueError('Proceso inválido.')
                    db.session.add(FabOTFProceso(orden_id=o.id,nombre=nombre))
                elif accion in ('asignar','no_aplica','quitar','terminar_proceso'):
                    p=FabOTFProceso.query.filter_by(id=request.form.get('proceso',type=int),orden_id=o.id).first()
                    if not p: raise ValueError('Proceso inválido.')
                    if accion=='terminar_proceso' and o.estado==ESTADOS[3] and not p.no_aplica and p.asignaciones: p.terminada=True
                    elif o.estado!=ESTADOS[1]: raise ValueError('Planificación cerrada.')
                    elif accion=='no_aplica' and u.es_admin and not p.asignaciones: p.no_aplica=not p.no_aplica
                    elif accion=='quitar' and u.es_admin:
                        a=FabOTFAsignacion.query.filter_by(id=request.form.get('asignacion',type=int),proceso_id=p.id).first()
                        if not a: raise ValueError('Asignación inválida.')
                        db.session.delete(a)
                    elif accion=='asignar' and not p.no_aplica:
                        uid=request.form.get('usuario',type=int); dia=date.fromisoformat(request.form.get('dia','')); horas=float(request.form.get('horas',''))
                        if not math.isfinite(horas) or horas<=0: raise ValueError('Horas inválidas.')
                        trabajador=helpers['usuario'](uid); error=helpers['validar'](trabajador,dia,dia,horas)
                        if error: raise ValueError(error)
                        db.session.add(FabOTFAsignacion(proceso_id=p.id,usuario_id=uid,dia=dia,horas=horas))
                    else: raise ValueError('Acción no permitida.')
                elif accion=='planificada' and o.estado==ESTADOS[1]:
                    activos=[p for p in o.procesos if not p.no_aplica]
                    if not activos or any(not p.asignaciones for p in activos): raise ValueError('Planifique todos los procesos aplicables.')
                    o.estado=ESTADOS[2]
                elif accion=='ejecutar' and o.estado==ESTADOS[2]: o.estado=ESTADOS[3]
                elif accion=='terminar' and o.estado==ESTADOS[3]:
                    if any(not p.terminada for p in o.procesos if not p.no_aplica): raise ValueError('Termine todos los procesos aplicables.')
                    o.estado=ESTADOS[4]
                elif accion=='despachar' and o.estado==ESTADOS[4] and u.es_admin:
                    guia=request.form.get('guia','').strip()
                    if not guia or len(guia)>180: raise ValueError('Ingrese guía válida.')
                    o.guia=guia; o.despacho=date.fromisoformat(request.form.get('fecha','')); o.estado=ESTADOS[5]
                elif accion=='recibir' and o.estado==ESTADOS[5] and u.es_admin:
                    o.recepcion=date.fromisoformat(request.form.get('fecha',''))
                    if o.recepcion<o.despacho: raise ValueError('Fecha anterior al despacho.')
                    o.estado=ESTADOS[6]
                else: raise ValueError('Acción no permitida para el estado actual.')
                db.session.flush(); app.extensions['fab_produccion']['actualizar'](o,u); sincronizar(c,u); registrar(o,u,f'{accion}: {anterior} → {o.estado}'); db.session.commit(); flash('OTF actualizada.')
            except (ValueError,IntegrityError) as e: db.session.rollback(); flash(str(e) if isinstance(e,ValueError) else 'Registro duplicado o inválido.')
            return redirect(url_for('fab_otf_ver',ident=ident))
        workers=helpers['workers'](); resp=make_response(render_template('fabricacion_otf.html',o=o,workers=workers,nombres={w.id:w for w in workers},csrf=session['otf_csrf'],admin=u.es_admin,control=app.extensions['fab_produccion']['control'](o),historial=Historial.query.filter_by(orden_id=o.id).order_by(Historial.id.desc()).all())); resp.headers['Cache-Control']='no-store'; return resp
