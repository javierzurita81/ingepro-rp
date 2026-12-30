"""Control operativo de fabricación V8.30. Matriz directa, edición y filtros por referencia y condición."""
import json
import hashlib
import secrets
import unicodedata
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from flask import abort, flash, make_response, redirect, render_template, request, session, url_for
from sqlalchemy.exc import IntegrityError

ESTADOS = ['OTF creada', 'En planificación', 'Planificada', 'En ejecución', 'OTF terminada', 'Despachada', 'Recibida']
GENERAL = [
    'Revisión de planimetría [opcional]', 'Verificación de stock [opcional]', 'Compra de material [opcional]',
    'Recepción de material', 'Programación CNC [opcional]'
]
LOTES = {
    'EJE': ['Corte de material', 'Premecanizado', 'Liberación de tensiones [opcional]',
            'Mecanizado cilíndrico', 'Mecanizado de roscas [opcional]', 'Fresado [opcional]',
            'Rectificado [opcional]', 'Desbarbado y limpieza', 'Control de calidad',
            'Rotulado', 'Protección superficial [opcional]', 'Embalaje'],
    'CAMISA': ['Corte de material', 'Premecanizado', 'Liberación de tensiones [opcional]',
               'Mecanizado interior', 'Mecanizado exterior', 'Mecanizado de ranuras [opcional]',
               'Mecanizado de roscas [opcional]', 'Rectificado o pulido [opcional]',
               'Desbarbado y limpieza', 'Control de calidad', 'Rotulado',
               'Protección superficial [opcional]', 'Embalaje'],
    'SELLO LABERINTO': ['Corte de material', 'Premecanizado', 'Mecanizado interior',
                       'Mecanizado exterior', 'Mecanizado de laberintos',
                       'Fresado y perforaciones [opcional]', 'Desbarbado y limpieza',
                       'Armado [opcional]', 'Control de calidad', 'Rotulado',
                       'Protección superficial [opcional]', 'Embalaje'],
}
GENERICOS = ['Corte de material', 'Premecanizado [opcional]', 'Mecanizado principal',
             'Terminación [opcional]', 'Desbarbado y limpieza', 'Control de calidad',
             'Rotulado', 'Protección superficial [opcional]', 'Embalaje']
# Los nombres de los hitos fijos son contratos de validación propios del módulo.
def normal(s):
    return ''.join(c for c in unicodedata.normalize('NFKD', s.upper()) if not unicodedata.combining(c))

def preparar(general, lotes):
    pasos = []
    usados = set()
    for scope, texto in [('general', general), ('lote', lotes)]:
        for linea in texto.splitlines():
            nombre = ' '.join(linea.strip().split())
            if not nombre:
                continue
            opcional = nombre.lower().endswith('[opcional]')
            if opcional: nombre = nombre[:-10].strip()
            key = normal(nombre)
            if not nombre or len(nombre) > 120 or key in usados or len(pasos) >= 60:
                raise ValueError('Use hasta 60 etapas con nombres únicos de máximo 120 caracteres.')
            usados.add(key)
            pasos.append(dict(id=str(len(pasos)+1), nombre=nombre, ambito=scope, opcional=opcional, clave=key))
    g = [p for p in pasos if p['ambito']=='general']
    l = [p for p in pasos if p['ambito']=='lote']
    oblig = ['REVISION DE PLANIMETRIA', 'VERIFICACION DE STOCK', 'COMPRA DE MATERIAL', 'RECEPCION DE MATERIAL']
    keys = [p['clave'] for p in g]
    if not all(k in keys for k in oblig) or sorted(oblig, key=keys.index)!=oblig:
        raise ValueError('Conserve y ordene: Revisión de planimetría, Verificación de stock, Compra de material y Recepción de material.')
    for p in g:
        if p['clave']==oblig[3] and p['opcional']:
            raise ValueError('La recepción de material debe mantenerse como paso obligatorio.')
    lk = [p['clave'] for p in l]
    if 'CONTROL DE CALIDAD' not in lk or not lk or lk[-1]!='EMBALAJE':
        raise ValueError('Conserve Control de calidad y Embalaje; Embalaje debe ser la última etapa del lote.')
    if any(p['opcional'] for p in l if p['clave'] in ('CONTROL DE CALIDAD','EMBALAJE')):
        raise ValueError('Control de calidad y Embalaje deben ser obligatorios.')
    # Es necesario al menos un paso de proceso anterior al control final.
    if lk.index('CONTROL DE CALIDAD')==0:
        raise ValueError('Agregue las operaciones de fabricación antes del control de calidad.')
    return pasos

def textos(pasos):
    return {a:'\n'.join(p['nombre']+(' [opcional]' if p['opcional'] else '')
                        for p in pasos if p['ambito']==a) for a in ('general','lote')}

def defaults(tipo):
    lotes=LOTES.get(normal(tipo), GENERICOS)
    lotes=[p if p.endswith('[opcional]') or p in ('Control de calidad','Embalaje') else p+' [opcional]' for p in lotes]
    return preparar('\n'.join(GENERAL), '\n'.join(lotes))

def leer(raw):
    return json.loads(raw or '{}')

def guardar(obj):
    return json.dumps(obj, ensure_ascii=False)

def ahora():
    return datetime.now(timezone.utc)

def local(dt):
    if not dt: return ''
    if dt.tzinfo is None: dt=dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo('America/Santiago')).strftime('%d-%m-%Y %H:%M')

def dia_hoy():
    return datetime.now(ZoneInfo('America/Santiago')).date()

def resuelto(estados, paso):
    return estados.get(paso['id'], {}).get('estado') in ('Terminado','No aplica')

def listo(estados, etapas):
    return all(resuelto(estados,p) for p in etapas)


def instalar(app, db, login_required, usuario_actual, Catalogo, Componente, Plano, Orden, Cot,
             sincronizar_otf, registrar_otf):
    class FabProcedimiento(db.Model):
        __tablename__ = 'fab_prod_procedimiento'
        tipo_id = db.Column(db.Integer, db.ForeignKey('fab_catalogo.id'), primary_key=True)
        revision = db.Column(db.Integer, nullable=False, default=1)
        pasos_json = db.Column(db.Text, nullable=False)
        usuario_id = db.Column(db.Integer, db.ForeignKey('usuario.id'), nullable=False)
        modificado = db.Column(db.DateTime(timezone=True), nullable=False)

    class FabControl(db.Model):
        __tablename__ = 'fab_prod_control'
        id = db.Column(db.Integer, primary_key=True)
        otf_id = db.Column(db.Integer, db.ForeignKey('fab_otf.id'), unique=True)
        motivo = db.Column(db.String(30), nullable=False)
        referencia = db.Column(db.String(180))
        cliente = db.Column(db.String(120))
        codigo = db.Column(db.String(500), nullable=False)
        descripcion = db.Column(db.String(800), nullable=False)
        fecha = db.Column(db.Date, nullable=False)
        @property
        def numero(self): return f'FAB-{self.fecha.year}-{self.id:05d}'
        componente_id = db.Column(db.Integer, db.ForeignKey('fab_componente.id'), nullable=False)
        revision = db.Column(db.Integer, nullable=False)
        tipo = db.Column(db.String(120), nullable=False)
        plano = db.Column(db.String(120))
        pasos_json = db.Column(db.Text, nullable=False)
        general_json = db.Column(db.Text, nullable=False, default='{}')
        cantidad = db.Column(db.Integer, nullable=False)
        material = db.Column(db.Integer, nullable=False, default=0)
        usa_plan = db.Column(db.Boolean, nullable=False, default=True)
        creado = db.Column(db.DateTime(timezone=True), nullable=False)
        usuario_id = db.Column(db.Integer, db.ForeignKey('usuario.id'), nullable=False)
        lotes = db.relationship('FabLote', order_by='FabLote.numero')
        __table_args__ = (db.CheckConstraint('cantidad > 0 AND material >= 0 AND material <= cantidad'),)

    class FabLote(db.Model):
        __tablename__ = 'fab_prod_lote'
        id = db.Column(db.Integer, primary_key=True)
        orden_id = db.Column(db.Integer, db.ForeignKey('fab_prod_control.id'), nullable=False, index=True)
        numero = db.Column(db.Integer, nullable=False)
        cantidad = db.Column(db.Integer, nullable=False)
        estados_json = db.Column(db.Text, nullable=False, default='{}')
        guia = db.Column(db.String(180))
        despacho = db.Column(db.Date)
        recepcion = db.Column(db.Date)
        receptor = db.Column(db.String(140))
        stock_fecha = db.Column(db.Date)
        stock_ref = db.Column(db.String(180))
        __table_args__ = (db.UniqueConstraint('orden_id','numero'), db.CheckConstraint('cantidad > 0'))

    class FabProdEvento(db.Model):
        __tablename__ = 'fab_prod_evento'
        id = db.Column(db.Integer, primary_key=True)
        orden_id = db.Column(db.Integer, db.ForeignKey('fab_prod_control.id'), nullable=False,index=True)
        usuario_id = db.Column(db.Integer, db.ForeignKey('usuario.id'), nullable=False)
        usuario = db.Column(db.String(120), nullable=False)
        fecha = db.Column(db.DateTime(timezone=True), nullable=False)
        detalle = db.Column(db.Text, nullable=False)

    def acceso(admin=False):
        # El permiso de producción habilita la operación para cualquier perfil.
        # Las funciones administrativas conservan su condición exclusiva.
        u=usuario_actual()
        if not u or not (u.es_admin or (not admin and u.puede('produccion'))):
            abort(403)
        if request.method=='POST':
            token=session.get('fab_prod_csrf')
            if not token or not secrets.compare_digest(token,request.form.get('csrf','')): abort(403)
        session.setdefault('fab_prod_csrf',secrets.token_hex(32))
        return u

    def vista(template, **kw):
        resp=make_response(render_template(template, csrf=session['fab_prod_csrf'], **kw))
        resp.headers['Cache-Control']='no-store, private'
        return resp

    def plantilla(tipo):
        rec=db.session.get(FabProcedimiento,tipo.id)
        return (leer(rec.pasos_json),rec.revision) if rec else (defaults(tipo.nombre),0)

    def metadatos(r):
        if not r: return None,'','',''
        tipo=db.session.get(Catalogo,r.tipo)
        nombres=[db.session.get(Catalogo,getattr(r,k)).nombre for k in ('tipo','marca','modelo','material','version')]
        t,m,mo,ma,v=nombres
        codigo=''.join(''.join(x.split()) for x in (t[:1],m[:2],mo,ma))
        plano=db.session.get(Plano,r.id)
        return tipo,plano.numero if plano else '',codigo,' | '.join((t,m,mo,ma,'Versión '+v))

    def registrar(control,u,detalle):
        db.session.add(FabProdEvento(orden_id=control.id,fecha=ahora(),usuario=u.nombre,usuario_id=u.id,detalle=detalle))

    def etapas(control,ambito=None):
        return [p for p in leer(control.pasos_json) if ambito is None or p['ambito']==ambito]

    def estados_lote(control,lote):
        # Compatibilidad V8.28: cada lote hereda el estado general histórico,
        # solo hasta que se modifica su propia celda. No se elimina el historial.
        pasos=etapas(control)
        generales={p['id'] for p in pasos if p['ambito']=='general'}
        propios=leer(lote.estados_json)
        anteriores={k:v.copy() for k,v in leer(control.general_json).items() if k in generales}
        # Antes, una recepción parcial autorizaba comenzar únicamente lotes
        # cuyo material estaba cubierto. Conservar ese avance por lote legado.
        recepcion=next((p['id'] for p in pasos if p['clave']=='RECEPCION DE MATERIAL'),None)
        if recepcion and recepcion not in propios and control.material>0 and any(
                k not in generales and v.get('estado') in ('En ejecución','Terminado','No aplica')
                for k,v in propios.items()):
            r=anteriores.get(recepcion,{})
            if r.get('estado')=='En ejecución':
                anteriores[recepcion]={**r,'estado':'Terminado'}
        return {**anteriores,**propios}

    def terminado(control,lote,pasos=None):
        if lote.despacho or lote.stock_fecha: return True
        return listo(estados_lote(control,lote),pasos if pasos is not None else etapas(control))

    def estado_lote(control,lote,pasos=None):
        if lote.stock_fecha: return 'Ingresado a stock'
        if lote.recepcion: return 'Entregado'
        if lote.despacho: return 'Despachado'
        if terminado(control,lote,pasos): return 'Terminado'
        if any(v.get('estado')!='Pendiente' for v in estados_lote(control,lote).values()): return 'En ejecución'
        return 'Pendiente'

    def modelo_control(control):
        partes=[x.strip() for x in control.descripcion.split('|')]
        if len(partes)>=5 and partes[2]: return partes[2]
        componente=db.session.get(Componente,control.componente_id)
        modelo=db.session.get(Catalogo,componente.modelo) if componente else None
        return modelo.nombre if modelo else control.codigo

    # Abreviaturas del diseño aprobado; las etapas personalizadas también tienen sigla.
    ABREV={'REVISION DE PLANIMETRIA':'PL','VERIFICACION DE STOCK':'ST','COMPRA DE MATERIAL':'CM',
           'RECEPCION DE MATERIAL':'RM','PROGRAMACION CNC':'PC','CORTE DE MATERIAL':'CT',
           'PREMECANIZADO':'PM','LIBERACION DE TENSIONES':'LT','MECANIZADO CILINDRICO':'TO',
           'MECANIZADO DE ROSCAS':'RO','FRESADO':'FR','RECTIFICADO':'RE',
           'DESBARBADO Y LIMPIEZA':'LI','CONTROL DE CALIDAD':'CC','ROTULADO':'RT',
           'PROTECCION SUPERFICIAL':'PS','EMBALAJE':'EM','MECANIZADO INTERIOR':'MI',
           'MECANIZADO EXTERIOR':'ME','MECANIZADO DE RANURAS':'MR','RECTIFICADO O PULIDO':'RP',
           'MECANIZADO DE LABERINTOS':'ML','FRESADO Y PERFORACIONES':'FP','ARMADO':'AR',
           'MECANIZADO PRINCIPAL':'MP','TERMINACION':'TE'}
    def columnas(pasos):
        usados=set()
        resultado=[]
        for p in pasos:
            sigla=ABREV.get(p['clave']) or ''.join(x[0] for x in p['clave'].split() if x not in ('DE','DEL','Y'))[:3] or p['clave'][:2]
            if len(sigla)==1: sigla=p['clave'][:2]
            base=sigla; n=2
            while sigla in usados:
                sigla=base[:2]+str(n); n+=1
            usados.add(sigla); resultado.append({**p,'sigla':sigla})
        return resultado

    def resumen(control,o=None):
        pasos=etapas(control)
        modelo=modelo_control(control)
        filas=[]
        for l in control.lotes:
            estados=estados_lote(control,l)
            estado=estado_lote(control,l,pasos)
            puede=(not l.despacho and not l.stock_fecha
                   and (not control.usa_plan or (o and o.estado in (ESTADOS[2],ESTADOS[3],ESTADOS[4]))))
            filas.append(dict(c=control,l=l,modelo=modelo,estado=estado,estados=estados,editable=bool(puede),
                              completa=estado in ('Terminado','Despachado','Entregado','Ingresado a stock'),
                              no_aplica=any(estados.get(p['id'],{}).get('estado')=='No aplica' for p in pasos),
                              avance=100 if l.despacho or l.stock_fecha else round(100*sum(resuelto(estados,p) for p in pasos)/len(pasos))))
        return dict(filas=filas, fabricadas=sum(r['l'].cantidad for r in filas if r['estado'] in ('Terminado','Despachado','Entregado','Ingresado a stock')),
                    listas=sum(r['l'].cantidad for r in filas if r['estado']=='Terminado'),
                    despachadas=sum(l.cantidad for l in control.lotes if l.despacho),
                    entregadas=sum(l.cantidad for l in control.lotes if l.recepcion),
                    ingresadas=sum(l.cantidad for l in control.lotes if l.stock_fecha),
                    distribuidas=sum(l.cantidad for l in control.lotes))

    def actualiza(o,u):
        """Conserva los estados comerciales preexistentes; solo cierra al completar todos los lotes."""
        control=FabControl.query.filter_by(otf_id=o.id).first()
        if not control: return
        db.session.flush()
        datos=resumen(control,o)
        anterior=o.estado
        plan_ok=not any(not p.terminada for p in o.procesos if not p.no_aplica)
        if datos['fabricadas']==control.cantidad and plan_ok:
            o.estado=ESTADOS[4]
            if datos['despachadas']==control.cantidad: o.estado=ESTADOS[5]
            if datos['entregadas']==control.cantidad: o.estado=ESTADOS[6]
        elif o.estado==ESTADOS[4] and datos['fabricadas']<control.cantidad:
            o.estado=ESTADOS[3]
        o.guia=', '.join(dict.fromkeys(l.guia for l in control.lotes if l.guia))[:180] or None
        o.despacho=max((l.despacho for l in control.lotes if l.despacho),default=None) if datos['despachadas']==control.cantidad else None
        o.recepcion=max((l.recepcion for l in control.lotes if l.recepcion),default=None) if datos['entregadas']==control.cantidad else None
        db.session.flush()
        sincronizar_otf(o.cot,u)
        if anterior!=o.estado: registrar_otf(o,u,'Control de producción: '+anterior+' → '+o.estado)

    app.extensions['fab_produccion']={'existe':lambda o: FabControl.query.filter_by(otf_id=o.id).first() is not None,
                                    'control':lambda o: FabControl.query.filter_by(otf_id=o.id).first(),
                                    'actualizar':actualiza}

    @app.route('/fabricacion/procedimientos',methods=['GET','POST'])
    @login_required
    def fab_procedimientos():
        u=acceso(True)
        tipos=Catalogo.query.filter_by(tipo='tipo').order_by(Catalogo.nombre).all()
        ident=request.form.get('tipo_id',type=int) if request.method=='POST' else request.args.get('tipo_id',type=int)
        tipo=next((t for t in tipos if t.id==ident),None) or (next((t for t in tipos if normal(t.nombre)=='EJE'),tipos[0]) if tipos and ident is None else None)
        if request.method=='POST':
            try:
                if not tipo: raise ValueError('Seleccione un tipo del maestro.')
                # Serializar revisiones por tipo incluso en el primer guardado.
                Catalogo.query.filter_by(id=tipo.id,tipo='tipo').with_for_update().one()
                rec=db.session.get(FabProcedimiento,tipo.id,populate_existing=True)
                if request.form.get('revision',type=int)!=(rec.revision if rec else 0): raise ValueError('El procedimiento cambió; recargue y revise la nueva versión.')
                pasos=preparar(request.form.get('general',''),request.form.get('lote',''))
                if not rec:
                    rec=FabProcedimiento(tipo_id=tipo.id,revision=0)
                    db.session.add(rec)
                rec.revision+=1; rec.pasos_json=guardar(pasos); rec.usuario_id=u.id; rec.modificado=ahora()
                db.session.commit(); flash('Procedimiento guardado. Los lotes ya creados conservan su procedimiento.')
            except (ValueError,IntegrityError) as e:
                db.session.rollback(); flash(str(e) if isinstance(e,ValueError) else 'No se pudo guardar el procedimiento.')
            return redirect(url_for('fab_procedimientos',tipo_id=tipo.id if tipo else None))
        pasos,revision=plantilla(tipo) if tipo else ([],0)
        return vista('fabricacion_procedimientos.html',tipos=tipos,tipo=tipo,revision=revision,textos=textos(pasos))

    # Motivo + referencia + cliente: impide mezclar OC iguales de distintos clientes.
    def clave_referencia(c):
        datos=[normal(c.motivo),normal((c.referencia or '').strip()),normal((c.cliente or '').strip())]
        return hashlib.sha256(guardar(datos).encode('utf-8')).hexdigest()

    def etiqueta_referencia(c):
        motivo='OC' if c.motivo=='Orden de compra' else c.motivo
        return motivo+(' '+c.referencia if c.referencia else ' sin referencia')+(' · '+c.cliente if c.cliente else '')

    def coincide_condicion(r,filtro):
        if not filtro: return True
        if filtro=='En espera': return r['estado']=='Pendiente'
        if filtro=='Terminado': return r['completa']
        if filtro=='No aplica': return r['no_aplica']
        if filtro=='En producción': return not r['completa']  # URLs V8.29
        return r['estado']==filtro

    @app.route('/fabricacion/produccion')
    @login_required
    def fab_produccion_lista():
        u=acceso()
        buscar=request.args.get('buscar','').strip()
        filtro=request.args.get('estado','')
        # Compatibilidad con los filtros anteriores del listado.
        filtro={'Terminada':'Terminado','Despachada':'Despachado','Entregada':'Entregado',
                'Ingresada a stock':'Ingresado a stock','Pendiente':'En espera'}.get(filtro,filtro)
        tipo_filtro=request.args.get('tipo','')
        modelo_filtro=request.args.get('modelo','')
        oc_estado=request.args.get('oc_estado','')
        if oc_estado not in ('completa','incompleta'): oc_estado=''
        por_pagina=request.args.get('por_pagina',15,type=int)
        if por_pagina not in (10,15,25,50): por_pagina=15
        referencias={}
        registros=[]
        tipos=set(); modelos=set()
        # Primero calcular el total de TODA referencia; ningún filtro puede
        # transformar una OC incompleta en completa al ocultar los pendientes.
        for c in FabControl.query.order_by(FabControl.id.desc()).all():
            o=db.session.get(Orden,c.otf_id) if c.otf_id else None
            d=resumen(c,o)
            modelo=modelo_control(c)
            ref=clave_referencia(c)
            info=referencias.setdefault(ref,dict(id=ref,etiqueta=etiqueta_referencia(c),motivo=c.motivo,
                total=0,fabricadas=0,lotes=0))
            info['total']+=c.cantidad
            info['fabricadas']+=d['fabricadas']
            info['lotes']+=len(d['filas'])
            tipos.add(c.tipo); modelos.add(modelo)
            registros.append((c,o,d,modelo,ref))
        for info in referencias.values():
            info['completa']=info['total']>0 and info['fabricadas']==info['total']
        # En la entrada normal, mostrar una sola referencia (la más reciente).
        # Los enlaces antiguos con búsqueda/condición conservan el alcance global.
        ref_filtro=request.args.get('referencia')
        if ref_filtro is None:
            ref_filtro='' if (buscar or filtro or tipo_filtro or modelo_filtro or oc_estado) else next(iter(referencias),'')
        if ref_filtro not in referencias: ref_filtro=''
        items=[]
        orden_refs={key:i for i,key in enumerate(referencias)}
        for c,o,d,modelo,ref in registros:
            info=referencias[ref]
            if ref_filtro and ref!=ref_filtro: continue
            if oc_estado and (info['motivo']!='Orden de compra' or info['completa']!=(oc_estado=='completa')): continue
            if tipo_filtro and c.tipo!=tipo_filtro: continue
            if modelo_filtro and modelo!=modelo_filtro: continue
            if not all(p in normal(' '.join((c.numero,c.codigo,c.descripcion,c.cliente or '',c.referencia or '',c.motivo,o.numero if o else ''))) for p in normal(buscar).split()): continue
            cols=columnas(etapas(c))
            firma=tuple((p['id'],p['clave'],p['opcional']) for p in cols)
            clave=(ref,c.tipo,firma)
            # Los lotes finalizados van al final de cada referencia, aun si
            # existen varios modelos o procedimientos. Mantener sus números.
            for r in d['filas']:
                if coincide_condicion(r,filtro):
                    items.append(dict(clave=clave,info=info,tipo=c.tipo,pasos=cols,fila=r,c=c,
                        orden=(orden_refs[ref],int(r['completa']),c.tipo,firma,-c.id,r['l'].numero)))
            if not d['filas'] and filtro in ('','En espera','En producción'):
                items.append(dict(clave=None,info=info,c=c,fila=None,
                    orden=(orden_refs[ref],0,c.tipo,firma,-c.id,0)))
        items.sort(key=lambda x:x['orden'])
        total=len(items)
        paginas=max(1,(total+por_pagina-1)//por_pagina)
        pagina=max(1,min(paginas,request.args.get('pagina',1,type=int)))
        inicio=(pagina-1)*por_pagina
        grupos=[]
        # Agrupar solo tramos consecutivos para que los azules nunca suban
        # sobre los activos de la misma OC (incluso con varios tipos).
        for item in items[inicio:inicio+por_pagina]:
            if item['fila'] is None:
                grupos.append(dict(clave=None,info=item['info'],sin_lote=item['c']))
                continue
            if not grupos or grupos[-1]['clave']!=item['clave']:
                grupos.append(dict(clave=item['clave'],info=item['info'],tipo=item['tipo'],pasos=item['pasos'],filas=[]))
            grupos[-1]['filas'].append(item['fila'])
        filtros=dict(buscar=buscar,estado=filtro,referencia=ref_filtro,tipo=tipo_filtro,modelo=modelo_filtro,
                     oc_estado=oc_estado,por_pagina=por_pagina)
        def enlace(p):
            return url_for('fab_produccion_lista',pagina=p,**filtros)
        return vista('fabricacion_produccion.html',grupos=grupos,admin=u.es_admin,buscar=buscar,filtro=filtro,
            ref_filtro=ref_filtro,tipo_filtro=tipo_filtro,modelo_filtro=modelo_filtro,oc_estado=oc_estado,
            referencias=list(referencias.values()),tipos=sorted(tipos),modelos=sorted(modelos),
            seleccion=referencias.get(ref_filtro),por_pagina=por_pagina,pagina=pagina,paginas=paginas,total=total,
            desde=inicio+1 if total else 0,hasta=min(inicio+por_pagina,total),
            anterior=enlace(pagina-1) if pagina>1 else '',siguiente=enlace(pagina+1) if pagina<paginas else '')

    def lote_de(control):
        ident=request.form.get('lote_id',type=int)
        lote=next((l for l in control.lotes if l.id==ident),None)
        if not lote: raise ValueError('Lote inválido.')
        return lote

    def lote_liberado(lote):
        return bool(lote.despacho or lote.recepcion or lote.stock_fecha)

    def token_edicion(control,o=None):
        # Detectar formularios desactualizados sin agregar columnas a la BD.
        # Los cambios de etapa normalmente son independientes; las liberaciones no.
        datos=[control.id,control.motivo,control.referencia,control.cliente,control.cantidad,
               control.material,control.otf_id,o.cantidad if o else None,
               [[l.id,l.cantidad,lote_liberado(l)] for l in control.lotes]]
        return hashlib.sha256(guardar(datos).encode('utf-8')).hexdigest()

    def editar_fabricacion(control,o,u):
        if not u.es_admin: abort(403)
        if not secrets.compare_digest(token_edicion(control,o).encode('ascii'),request.form.get('edicion_token','').encode('utf-8')):
            raise ValueError('Los datos o lotes cambiaron desde que abrió la edición. Revise las cantidades actuales.')
        motivo=request.form.get('motivo','')
        referencia=request.form.get('referencia','').strip()
        cliente=request.form.get('cliente','').strip()
        cantidad=request.form.get('cantidad_total',type=int)
        if motivo not in ('Orden de compra','Contrato','Stock') or (o and motivo=='Stock'):
            raise ValueError('Seleccione un motivo de fabricación válido.')
        if (motivo!='Stock' and not referencia) or len(referencia)>180 or len(cliente)>120:
            raise ValueError('Ingrese una referencia válida para OC o contrato y revise la longitud del cliente.')
        if o and cliente!=(control.cliente or ''):
            raise ValueError('El cliente de una fabricación vinculada a OTF no se modifica desde producción.')
        if cantidad is None or not 1<=cantidad<=1000000:
            raise ValueError('La cantidad total debe ser un entero entre 1 y 1.000.000.')
        if o and cantidad!=o.cantidad:
            raise ValueError('La cantidad total está vinculada a la OTF. Puede redistribuir las cantidades de los lotes pendientes.')
        if motivo=='Stock' and any(l.despacho or l.recepcion for l in control.lotes):
            raise ValueError('No es posible cambiar a Stock una fabricación con despachos al cliente.')
        if motivo!='Stock' and any(l.stock_fecha for l in control.lotes):
            raise ValueError('La fabricación ya tiene ingresos históricos a stock; conserve su motivo.')
        nuevos={}
        confirma=request.form.get('confirmar_avances')=='1'
        for l in control.lotes:
            nueva=request.form.get('cantidad_lote_'+str(l.id),type=int)
            if nueva is None or not 1<=nueva<=1000000:
                raise ValueError(f'Ingrese una cantidad entera positiva para L-{l.numero:03d}.')
            if nueva!=l.cantidad:
                if lote_liberado(l):
                    raise ValueError(f'L-{l.numero:03d} ya fue liberado: su cantidad está protegida.')
                if not confirma and any(v.get('estado')!='Pendiente' for v in estados_lote(control,l).values()):
                    raise ValueError(f'L-{l.numero:03d} tiene avances. Confirme que corresponden a la cantidad corregida.')
            nuevos[l.id]=nueva
        if sum(nuevos.values())>cantidad:
            raise ValueError(f'Los lotes suman {sum(nuevos.values())} unidades y superan el total de {cantidad}. Corrija ambos valores en la misma edición.')
        cambios=[]
        for campo,nuevo,nombre in [('motivo',motivo,'Motivo'),('referencia',referencia,'Referencia'),('cliente',cliente,'Cliente'),('cantidad',cantidad,'Cantidad total')]:
            antes=getattr(control,campo)
            if (antes or '')!=nuevo:
                cambios.append(f'{nombre}: {antes or "—"} → {nuevo or "—"}')
                setattr(control,campo,nuevo)
        for l in control.lotes:
            nueva=nuevos[l.id]
            if nueva!=l.cantidad:
                cambios.append(f'L-{l.numero:03d}: {l.cantidad} → {nueva} un.')
                l.cantidad=nueva
        # V8.28 guardaba cobertura de material con CHECK material <= cantidad.
        # El dato ya no controla producción; si el nuevo total es inferior,
        # ajustar solo la cobertura obsoleta y dejar constancia en el historial.
        if control.material>cantidad:
            cambios.append(f'Cobertura histórica V8.28: {control.material} → {cantidad} (ajuste al nuevo total; sin afectar stock real)')
            control.material=cantidad
        if cambios:
            registrar(control,u,'Corrección administrativa · '+' · '.join(cambios))
            if o: actualiza(o,u)
        return bool(cambios)

    def avanzar(control,o,u):
        accion=request.form.get('accion')
        pasos=etapas(control)
        if accion in ('material','stock'):
            raise ValueError('Control de existencias suspendido. Registre los pasos directamente en la matriz.')
        if accion in ('alternar','iniciar','terminar','no_aplica','reabrir'):
            if request.form.get('ambito')!='lote': raise ValueError('Actualice la condición directamente en la fila del lote.')
            lote=lote_de(control)
            if lote.despacho or lote.stock_fecha: raise ValueError('El lote liberado no puede modificarse.')
            datos=estados_lote(control,lote)
            p=next((p for p in pasos if p['id']==request.form.get('paso')),None)
            if not p: raise ValueError('Etapa inválida.')
            anterior=datos.get(p['id'],{}).get('estado','Pendiente')
            if request.form.get('anterior')!=anterior: raise ValueError('La etapa fue actualizada. Revise su nueva condición.')
            if accion=='alternar':
                estado={'Pendiente':'En ejecución','En ejecución':'Terminado','Terminado':'No aplica' if p['opcional'] else 'Pendiente','No aplica':'Pendiente'}.get(anterior)
            elif accion=='no_aplica':
                if not p['opcional'] or anterior not in ('Pendiente','En ejecución','Terminado'): raise ValueError('Solo se puede omitir una etapa opcional.')
                estado='No aplica'
            elif accion=='reabrir':
                if anterior not in ('Terminado','No aplica'): raise ValueError('La etapa no está cerrada.')
                estado='Pendiente'
            else:
                if anterior not in ('Pendiente','En ejecución') or (accion=='iniciar' and anterior!='Pendiente'):
                    raise ValueError('La etapa está cerrada o ya iniciada.')
                estado={'iniciar':'En ejecución','terminar':'Terminado'}[accion]
            if not estado: raise ValueError('Condición inválida.')
            # Sin bloqueo por stock, material ni orden de pasos; se conserva la
            # planificación de OTF vinculada y el candado de lotes despachados.
            if o and control.usa_plan and o.estado not in (ESTADOS[2],ESTADOS[3],ESTADOS[4]):
                raise ValueError('Complete la planificación OTF antes de iniciar los lotes.')
            if o and o.estado in ESTADOS[:3] and estado!='Pendiente':
                previo=o.estado; o.estado=ESTADOS[3]
                registrar_otf(o,u,'Inicio de producción por lotes: '+previo+' → '+o.estado)
            # Fijar los estados heredados en el lote antes de modificar su celda.
            for etapa in pasos:
                datos.setdefault(etapa['id'],{'estado':'Pendiente'})
            datos[p['id']]=dict(estado=estado,usuario=u.nombre,fecha=local(ahora()))
            lote.estados_json=guardar(datos)
            registrar(control,u,f"Lote {lote.numero:03d} · {p['nombre']}: {anterior} → {estado}")
            return
        if accion in ('despachar','recibir'):
            if not u.es_admin: abort(403)
            ids=request.form.getlist('lotes')
            if not ids or len(ids)!=len(set(ids)): raise ValueError('Seleccione al menos un lote.')
            seleccion=[l for l in control.lotes if str(l.id) in ids]
            if len(seleccion)!=len(ids): raise ValueError('Selección de lotes inválida.')
            dia=date.fromisoformat(request.form.get('fecha',''))
            if dia<control.fecha or dia>dia_hoy(): raise ValueError('Fecha fuera del período de la fabricación.')
            if control.motivo=='Stock':
                raise ValueError('Las fabricaciones para stock solo registran producción por ahora.')
            if accion=='despachar':
                guia=request.form.get('guia','').strip()
                if not guia or len(guia)>180: raise ValueError('Ingrese el número de guía.')
                if any(l.despacho or not terminado(control,l,pasos) for l in seleccion):
                    raise ValueError('Solo pueden despacharse lotes terminados, con calidad y embalaje.')
                # No registrar una fecha previa a la liberación/embalaje efectivamente registrado.
                embalaje=next(p for p in pasos if p['clave']=='EMBALAJE')
                if any(dia<datetime.strptime(leer(l.estados_json)[embalaje['id']]['fecha'],'%d-%m-%Y %H:%M').date() for l in seleccion):
                    raise ValueError('Fecha de despacho anterior al registro de embalaje.')
                if (sum(l.cantidad for l in seleccion)+resumen(control)['despachadas']==control.cantidad
                        and o and any(not p.terminada for p in o.procesos if not p.no_aplica)):
                    raise ValueError('Antes del último despacho cierre las actividades pendientes de planificación OTF.')
                for l in seleccion:
                    l.guia=guia; l.despacho=dia
                    registrar(control,u,f'Lote {l.numero:03d} · {l.cantidad} un. · Despacho guía {guia} · {dia}')
            else:
                receptor=request.form.get('receptor','').strip()
                if not receptor or len(receptor)>140: raise ValueError('Ingrese el receptor.')
                if any(not l.despacho or l.recepcion or dia<l.despacho for l in seleccion):
                    raise ValueError('Seleccione lotes despachados sin recepción previa y fecha válida.')
                for l in seleccion:
                    l.recepcion=dia; l.receptor=receptor
                    registrar(control,u,f'Lote {l.numero:03d} · {l.cantidad} un. · Entrega a {receptor} · {dia}')
            return
        raise ValueError('Acción inválida.')

    def cantidades_form(maximo):
        if 'lote_cantidad' in request.form:
            campos=[x.strip() for x in request.form.getlist('lote_cantidad')]
            registrados=[x for x in campos if x]
            if campos[:len(registrados)]!=registrados: raise ValueError('Ingrese los lotes de forma consecutiva, sin espacios intermedios.')
            raw=','.join(registrados)
        else: raw=request.form.get('cantidades','').strip()
        if not raw: return []
        if len(raw)>4000: raise ValueError('Lista de cantidades demasiado larga.')
        partes=[int(x.strip()) for x in raw.split(',')]
        if len(partes)>500 or min(partes)<1 or sum(partes)>maximo:
            raise ValueError('Los lotes deben tener cantidades positivas y no superar el saldo (máx. 500).')
        return partes

    def crear_lotes(control,u,partes):
        if not partes: return
        anteriores=list(control.lotes)
        if len(anteriores)+len(partes)>500 or sum(l.cantidad for l in anteriores)+sum(partes)>control.cantidad:
            raise ValueError('La distribución supera la cantidad total o el máximo de 500 lotes.')
        ultimo=max((l.numero for l in anteriores),default=0)
        for n,cantidad in enumerate(partes,ultimo+1):
            # Lotes nuevos comienzan pendientes, incluso si esta fabricación
            # antigua conserva estados generales de V8.28.
            inicial={p['id']:{'estado':'Pendiente'} for p in etapas(control,'general')}
            db.session.add(FabLote(orden_id=control.id,numero=n,cantidad=cantidad,estados_json=guardar(inicial)))
        registrar(control,u,f'Generación de {len(partes)} lotes (L-{ultimo+1:03d} a L-{ultimo+len(partes):03d}) · {sum(partes)} unidades.')

    @app.route('/fabricacion/produccion/nueva',methods=['GET','POST'])
    @app.route('/fabricacion/produccion/otf/<int:otf_id>',methods=['GET','POST'])
    @login_required
    def fab_produccion_nueva(otf_id=None):
        u=acceso(True)
        o=db.session.get(Orden,otf_id) if otf_id else None
        if otf_id and not o: abort(404)
        if o:
            existente=FabControl.query.filter_by(otf_id=o.id).first()
            if existente: return redirect(url_for('fab_produccion_ver',ident=existente.id))
            if o.estado not in ESTADOS[:4] or o.guia or o.despacho or o.recepcion: abort(409)
        ident=o.linea.componente_id if o else (request.form.get('componente_id',type=int) if request.method=='POST' else request.args.get('componente_id',type=int))
        r=db.session.get(Componente,ident) if ident else None
        if ident and not r: abort(404)
        tipo,plano,codigo,descripcion=metadatos(r)
        pasos,revision=plantilla(tipo) if tipo else ([],0)
        if request.method=='POST':
            try:
                if not r or not tipo: raise ValueError('Seleccione el componente desde el maestro.')
                # Bloqueo de la cotización para no duplicar el vínculo; luego maestro de procedimiento.
                if o:
                    Cot.query.filter_by(id=o.cot_id).with_for_update().one(); db.session.refresh(o)
                    if FabControl.query.filter_by(otf_id=o.id).first() or o.estado not in ESTADOS[:4] or o.guia or o.despacho:
                        raise ValueError('La OTF ya no está disponible para crear control.')
                Catalogo.query.filter_by(id=tipo.id,tipo='tipo').with_for_update().one()
                rec=db.session.get(FabProcedimiento,tipo.id,populate_existing=True)
                if not rec or request.form.get('revision',type=int)!=rec.revision:
                    raise ValueError('Primero guarde y revise el procedimiento del tipo de componente.')
                pasos=preparar(request.form.get('general',''),request.form.get('lote',''))
                motivo=request.form.get('motivo','')
                ref=request.form.get('referencia','').strip()
                cliente=request.form.get('cliente','').strip()
                if o: cliente=o.cot.cliente
                if motivo not in ('Orden de compra','Stock','Contrato') or (o and motivo=='Stock') or (motivo!='Stock' and not ref) or len(ref)>180 or len(cliente)>120:
                    raise ValueError('Seleccione el motivo. Para OC o contrato indique su referencia.')
                cantidad=o.cantidad if o else request.form.get('cantidad',type=int)
                if not cantidad or not 1<=cantidad<=1000000: raise ValueError('Cantidad total inválida (1 a 1.000.000).')
                partes=cantidades_form(cantidad)
                usa_plan=bool(o and (request.form.get('plan')=='1' or o.procesos or o.estado in ESTADOS[2:4]))
                control=FabControl(otf_id=o.id if o else None,componente_id=r.id,revision=rec.revision,
                                   tipo=tipo.nombre,plano=plano,codigo=o.linea.codigo if o else codigo,
                                   descripcion=o.linea.descripcion if o else descripcion,
                                   motivo=motivo,referencia=ref,cliente=cliente,fecha=dia_hoy(),
                                   pasos_json=guardar(pasos),general_json='{}',cantidad=cantidad,material=0,
                                   usa_plan=usa_plan,creado=ahora(),usuario_id=u.id)
                db.session.add(control); db.session.flush()
                registrar(control,u,f'Fabricación creada · {motivo} · {ref or "—"} · {cantidad} un. · Rev. {rec.revision:02d}')
                crear_lotes(control,u,partes)
                db.session.commit(); flash('Fabricación creada.')
                return redirect(url_for('fab_produccion_ver',ident=control.id))
            except (ValueError,IntegrityError) as e:
                db.session.rollback(); flash(str(e) if isinstance(e,ValueError) else 'No se pudo guardar; revise los datos.')
            return redirect(url_for('fab_produccion_nueva',otf_id=otf_id,componente_id=ident))
        nombres={x.id:x.nombre for x in Catalogo.query.all()}
        componentes=[dict(id=x.id,descripcion=' | '.join(nombres.get(getattr(x,k),'') for k in ('tipo','marca','modelo','material','version')))
                     for x in Componente.query.order_by(Componente.id.desc()).all()] if not o else []
        return vista('fabricacion_produccion_nueva.html',o=o,r=r,tipo=tipo,plano=plano,codigo=codigo,descripcion=descripcion,
                     revision=revision,textos=textos(pasos),componentes=componentes)

    @app.route('/fabricacion/produccion/<int:ident>',methods=['GET','POST'])
    @login_required
    def fab_produccion_ver(ident):
        u=acceso()
        control=db.session.get(FabControl,ident)
        if not control: abort(404)
        o=db.session.get(Orden,control.otf_id) if control.otf_id else None
        if request.method=='POST':
            accion=request.form.get('accion')
            try:
                if o:
                    Cot.query.filter_by(id=o.cot_id).with_for_update().one(); db.session.refresh(o)
                control=FabControl.query.filter_by(id=ident).with_for_update().populate_existing().one()
                if accion=='editar_fabricacion':
                    cambios=editar_fabricacion(control,o,u)
                    db.session.commit()
                    flash('Fabricación actualizada.' if cambios else 'No hay cambios que guardar.')
                    return redirect(url_for('fab_produccion_ver',ident=ident))
                if accion=='agregar_lotes':
                    if not u.es_admin: abort(403)
                    saldo=control.cantidad-sum(l.cantidad for l in control.lotes)
                    if request.form.get('saldo',type=int)!=saldo: raise ValueError('La distribución cambió; revise el saldo.')
                    partes=cantidades_form(saldo)
                    if not partes: raise ValueError('Ingrese las cantidades de los lotes.')
                    crear_lotes(control,u,partes)
                else:
                    avanzar(control,o,u)
                    if o: actualiza(o,u)
                db.session.commit(); flash('Registro guardado.')
            except (ValueError,IntegrityError) as e:
                db.session.rollback(); flash(str(e) if isinstance(e,ValueError) else 'No se pudo guardar; revise los datos.')
            return redirect(url_for('fab_produccion_ver',ident=ident,_anchor='fp-editar' if accion=='editar_fabricacion' else None))
        datos=resumen(control,o)
        pasos=columnas(etapas(control))
        return vista('fabricacion_produccion.html',o=o,c=control,d=datos,pasos=pasos,filas_matriz=sorted(datos['filas'],key=lambda r:(r['completa'],r['l'].numero)),edicion_token=token_edicion(control,o) if u.es_admin else '',
                     admin=u.es_admin,hoy=dia_hoy(),historial=FabProdEvento.query.filter_by(orden_id=control.id).order_by(FabProdEvento.id.desc()).all(),local=local)
