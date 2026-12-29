from datetime import datetime, timezone, date
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from xml.sax.saxutils import escape
import secrets, os
from flask import request, render_template, redirect, url_for, flash, abort, session, make_response, send_file
from sqlalchemy.exc import IntegrityError

PLATAFORMAS = ['ARTIKOS','SAP ARIBA','WHEREX','QUADREM','QMARKET','SENEGOCIA','UNILINK','MERCADO PÚBLICO','ICONSTRUYE','GCMS','PORTAL CODELCO','CORREO ELECTRÓNICO','SOLICITUD DIRECTA','OTRO']
ESTADOS = ['Cotizada','Enviada','En espera','Aprobada','Rechazada','Con OT de fabricación','OTF creada','En planificación','Planificada','OTF terminada','En ejecución','Despachada','Recibida']

def instalar(app, db, login_required, usuario_actual, Catalogo, Componente, Tarifa, PlanoComponente):
    class Plataforma(db.Model):
        __tablename__ = 'fab_cot_plataforma'
        id = db.Column(db.Integer, primary_key=True)
        nombre = db.Column(db.String(120), unique=True, nullable=False)
    class Cot(db.Model):
        __tablename__ = 'fab_cotizacion'
        id = db.Column(db.Integer, primary_key=True)
        fecha = db.Column(db.Date, nullable=False)
        cliente_id = db.Column(db.Integer, db.ForeignKey('cliente.id'), nullable=False)
        cliente = db.Column(db.String(120), nullable=False)
        solicitante = db.Column(db.String(140))
        plataforma = db.Column(db.String(120), nullable=False)
        externo = db.Column(db.String(180))
        cierre = db.Column(db.Date)
        enlace = db.Column(db.String(1000))
        solicitud = db.Column(db.Date)
        plazo = db.Column(db.String(120))
        pago = db.Column(db.String(120))
        validez = db.Column(db.String(120))
        comentario = db.Column(db.Text)
        estado = db.Column(db.String(40), nullable=False, default='Cotizada')
        oc = db.Column(db.String(180))
        ot = db.Column(db.String(180))
        guia = db.Column(db.String(180))
        despacho = db.Column(db.Date)
        recepcion = db.Column(db.Date)
        receptor = db.Column(db.String(140))
        motivo = db.Column(db.Text)
        seguimiento = db.Column(db.Text)
        usuario_id = db.Column(db.Integer, nullable=False)
        lineas = db.relationship('LineaFabCot', order_by='LineaFabCot.id', cascade='all, delete-orphan')
        @property
        def folio(self): return f'CF-{self.fecha.year}-{self.id:04d}'
        @property
        def neto(self): return sum(l.precio*l.cantidad for l in self.lineas)
        @property
        def iva(self): return int((Decimal(self.neto)*Decimal('0.19')).quantize(Decimal('1'),rounding=ROUND_HALF_UP))
    class LineaFabCot(db.Model):
        __tablename__ = 'fab_cotizacion_linea'
        id = db.Column(db.Integer, primary_key=True)
        cot_id = db.Column(db.Integer, db.ForeignKey('fab_cotizacion.id'), nullable=False)
        componente_id = db.Column(db.Integer, db.ForeignKey('fab_componente.id'), nullable=False)
        codigo = db.Column(db.String(500), nullable=False)
        descripcion = db.Column(db.String(800), nullable=False)
        cantidad = db.Column(db.Integer, nullable=False)
        precio = db.Column(db.BigInteger, nullable=False)
    class Evento(db.Model):
        __tablename__ = 'fab_cotizacion_evento'
        id = db.Column(db.Integer, primary_key=True)
        cot_id = db.Column(db.Integer, db.ForeignKey('fab_cotizacion.id'), nullable=False)
        fecha = db.Column(db.DateTime(timezone=True), nullable=False)
        usuario = db.Column(db.String(120), nullable=False)
        anterior = db.Column(db.String(40))
        estado = db.Column(db.String(40), nullable=False)
        detalle = db.Column(db.Text)
    from fabricacion_otf import instalar as instalar_otf
    def acceso(admin=False):
        u = usuario_actual()
        if not u or not (u.es_admin or (not admin and u.puede('cotizaciones'))): abort(403)
        if request.method == 'POST' and (not session.get('fc_csrf') or not secrets.compare_digest(session['fc_csrf'],request.form.get('csrf',''))): abort(403)
        session.setdefault('fc_csrf',secrets.token_hex(32))
        return u
    def vista(**kw):
        resp = make_response(render_template('fabricacion_cotizacion.html',csrf=session['fc_csrf'],estados=ESTADOS,**kw)); resp.headers['Cache-Control']='no-store, private'; return resp
    def campo(k,n=180):
        v=request.form.get(k,'').strip()
        if len(v)>n: raise ValueError('Campo demasiado largo: '+k)
        return v
    def dia(k):
        v=campo(k,10); return date.fromisoformat(v) if v else None
    def entero(v,maximo):
        if not v or not v.isascii() or not v.isdecimal() or len(v)>15 or int(v)>maximo: raise ValueError('Cantidad o precio inválido.')
        return int(v)
    def plataformas(): return sorted(set(PLATAFORMAS)|{p.nombre for p in Plataforma.query.all()})
    def catalogo():
        nombres={x.id:x.nombre for x in Catalogo.query.all()}; tarifas={t.componente_id:t.precio for t in Tarifa.query.all()}; salida={}
        for r in Componente.query.all():
            t,m,mo,ma,v=[nombres.get(getattr(r,k),'') for k in ('tipo','marca','modelo','material','version')]
            codigo=''.join(''.join(x.split()) for x in (t[:1],m[:2],mo,ma))
            salida[r.id]=dict(id=r.id,codigo=codigo,descripcion=' | '.join((t,m,mo,ma,'Versión '+v)),precio=tarifas.get(r.id))
        return salida
    def evento(c,u,anterior,detalle):
        db.session.add(Evento(cot_id=c.id,fecha=datetime.now(timezone.utc),usuario=u.nombre,anterior=anterior,estado=c.estado,detalle=detalle))
    instalar_otf(app,db,login_required,usuario_actual,Cot,LineaFabCot,evento,Catalogo,Componente,PlanoComponente)
    @app.route('/ingenieria/fabricacion/cotizaciones',methods=['GET','POST'])
    @login_required
    def fab_cotizaciones():
        u=acceso()
        if request.method=='POST':
            acceso(True)
            try:
                nombre=campo('plataforma',120).upper()
                if not nombre or nombre in plataformas(): raise ValueError('Plataforma vacía o existente.')
                db.session.add(Plataforma(nombre=nombre)); db.session.commit(); flash('Plataforma creada.')
            except (ValueError,IntegrityError) as e: db.session.rollback(); flash('No se pudo crear la plataforma.')
            return redirect(url_for('fab_cotizaciones'))
        buscar=request.args.get('buscar','').strip(); estado=request.args.get('estado',''); plataforma=request.args.get('plataforma','')
        filas=[]
        for c in Cot.query.order_by(Cot.id.desc()).all():
            texto=' '.join(str(x or '') for x in [c.folio,c.cliente,c.plataforma,c.externo,c.ot,c.guia,c.oc]+[l.codigo for l in c.lineas]).casefold()
            if all(p in texto for p in buscar.casefold().split()) and (not estado or c.estado==estado) and (not plataforma or c.plataforma==plataforma): filas.append(c)
        return vista(modo='lista',filas=filas,editables={c.id for c in filas if editable(c,u)},buscar=buscar,estado=estado,plataforma=plataforma,plataformas=plataformas(),admin=u.es_admin)
    def editable(c,u):
        return (c.estado in ('Cotizada','Enviada','En espera','Aprobada','Rechazada')
                and (u.es_admin or c.estado in ('Cotizada','Enviada'))
                and not c.ot and not app.extensions['fab_otf']['existe'](c))
    @app.route('/ingenieria/fabricacion/cotizaciones/<int:ident>/editar',methods=['GET','POST'])
    @login_required
    def fab_cot_editar(ident):
        u=acceso()
        c=Cot.query.filter_by(id=ident).with_for_update().first() if request.method=='POST' else db.session.get(Cot,ident)
        if not c: abort(404)
        if not editable(c,u): abort(403)
        return formulario(u,c)
    @app.route('/ingenieria/fabricacion/cotizaciones/nueva',methods=['GET','POST'])
    @login_required
    def fab_cot_nueva():
        return formulario(acceso())
    def formulario(u,c=None):
        cat=catalogo(); clientes=db.session.execute(db.text('SELECT id,nombre FROM cliente WHERE activo IS NOT FALSE ORDER BY nombre')).mappings().all()
        if c and not any(x['id']==c.cliente_id for x in clientes): clientes.append(dict(id=c.cliente_id,nombre=c.cliente))
        if request.method=='POST':
            try:
                cid=request.form.get('cliente',type=int); cliente=next((x for x in clientes if x['id']==cid),None)
                plataforma=campo('plataforma',120)
                if not cliente or (plataforma and plataforma not in plataformas() and (not c or plataforma!=c.plataforma)): raise ValueError('Seleccione cliente y plataforma.')
                externo=campo('externo'); enlace=campo('enlace',1000)
                if enlace and not enlace.lower().startswith(('https://','http://')): raise ValueError('Enlace no válido.')
                ids=request.form.getlist('componente'); cantidades=request.form.getlist('cantidad'); precios=request.form.getlist('precio')
                if not ids or len(ids)>200 or len(ids)!=len(cantidades) or len(ids)!=len(precios): raise ValueError('Agregue componentes válidos.')
                editando=c is not None
                anteriores={l.id:l for l in c.lineas} if c else {}
                claves=request.form.getlist('linea_id')
                if len(claves)!=len(ids): raise ValueError('Líneas inválidas.')
                nuevas=[]; usadas=set()
                for ident,q,p,clave in zip(ids,cantidades,precios,claves):
                    componente=entero(ident,2147483647); qty=entero(q,1000000)
                    anterior=anteriores.get(entero(clave,2147483647)) if clave else None
                    if clave and (not anterior or anterior.componente_id!=componente or clave in usadas): raise ValueError('Línea inválida.')
                    if clave: usadas.add(clave)
                    r=cat.get(componente)
                    if qty<1 or (not anterior and (not r or r['precio'] is None)): raise ValueError('Componente sin precio o cantidad inválida.')
                    precio=entero(p,999999999999) if u.es_admin else (anterior.precio if anterior else r['precio'])
                    nuevas.append(LineaFabCot(componente_id=componente,codigo=anterior.codigo if anterior else r['codigo'],descripcion=anterior.descripcion if anterior else r['descripcion'],cantidad=qty,precio=precio))
                datos=dict(cliente_id=cid,cliente=cliente['nombre'],plataforma=plataforma,externo=externo,enlace=enlace,solicitante=campo('solicitante',140),cierre=dia('cierre'),solicitud=dia('solicitud'),plazo=campo('plazo',120),pago=campo('pago',120),validez=campo('validez',120),comentario=campo('comentario',5000))
                if not editando: c=Cot(fecha=date.today(),usuario_id=u.id,estado='Cotizada')
                for k,v in datos.items(): setattr(c,k,v)
                c.lineas[:]=nuevas
                db.session.add(c); db.session.flush(); evento(c,u,c.estado if editando else None,'Edición de cotización' if editando else 'Creación'); db.session.commit(); flash('Cotización guardada.'); return redirect(url_for('fab_cot_ver',ident=c.id))
            except (ValueError,IntegrityError) as e: db.session.rollback(); flash(str(e) if isinstance(e,ValueError) else 'No se pudo guardar.')
        return vista(modo='nueva',c=c, iniciales=[dict(id=l.componente_id,linea_id=l.id,codigo=l.codigo,descripcion=l.descripcion,precio=l.precio,cantidad=l.cantidad) for l in c.lineas] if c and c.id else [],catalogo=list(cat.values()),clientes=clientes,plataformas=sorted(set(plataformas())|({c.plataforma} if c and c.plataforma else set())),admin=u.es_admin)
    @app.route('/ingenieria/fabricacion/cotizaciones/<int:ident>',methods=['GET','POST'])
    @login_required
    def fab_cot_ver(ident):
        u=acceso(); c=Cot.query.filter_by(id=ident).with_for_update().first() if request.method=='POST' else db.session.get(Cot,ident)
        if not c: abort(404)
        if request.method=='POST':
            try:
                otf=app.extensions['fab_otf']
                if request.form.get('accion')=='crear_otf':
                    if not u.es_admin: abort(403)
                    otf['crear'](c,u); db.session.commit(); flash('OTF creadas.'); return redirect(url_for('fab_cot_ver',ident=ident))
                if otf['existe'](c): raise ValueError('El seguimiento se gestiona desde las OTF.')
                estado=campo('estado',40); anterior=c.estado
                if estado not in ('Cotizada','Enviada','En espera','Aprobada','Rechazada'): raise ValueError('Use el módulo OTF para avanzar.')
                if estado not in ESTADOS: raise ValueError('Estado inválido.')
                if not u.es_admin and (estado!=anterior and (estado not in ('Cotizada','Enviada') or anterior not in ('Cotizada','Enviada'))): abort(403)
                if not u.es_admin and anterior not in ('Cotizada','Enviada'): abort(403)
                if u.es_admin:
                    for k in ('oc','ot','guia','receptor','motivo','seguimiento'): setattr(c,k,campo(k,5000 if k in ('motivo','seguimiento') else 140 if k=='receptor' else 180))
                    c.despacho=dia('despacho'); c.recepcion=dia('recepcion')
                if estado in ('Con OT de fabricación','En ejecución','Despachada','Recibida') and not c.ot: raise ValueError('Ingrese OT de fabricación.')
                if estado in ('Despachada','Recibida') and (not c.guia or not c.despacho): raise ValueError('Ingrese guía y fecha de despacho.')
                if estado=='Recibida' and (not c.recepcion or c.recepcion<c.despacho): raise ValueError('Ingrese fecha de recepción válida.')
                c.estado=estado; evento(c,u,anterior,' | '.join(str(x or '') for x in (c.oc,c.ot,c.guia,c.seguimiento))); db.session.commit(); flash('Seguimiento guardado.')
            except (ValueError,IntegrityError) as e: db.session.rollback(); flash(str(e) if isinstance(e,ValueError) else 'No se pudo guardar.')
            return redirect(url_for('fab_cot_ver',ident=ident))
        return vista(modo='ver',c=c,puede_editar=editable(c,u),admin=u.es_admin,tiene_otf=app.extensions['fab_otf']['existe'](c),partidas=app.extensions['fab_otf']['partidas'](c),eventos=Evento.query.filter_by(cot_id=ident).order_by(Evento.id.desc()).all())
    @app.route('/ingenieria/fabricacion/cotizaciones/<int:ident>/pdf')
    @login_required
    def fab_cot_pdf(ident):
        acceso(); c=db.session.get(Cot,ident)
        if not c: abort(404)
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.enums import TA_RIGHT
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        buf=BytesIO(); doc=SimpleDocTemplate(buf,pagesize=A4,rightMargin=28,leftMargin=28,topMargin=28,bottomMargin=28)
        styles=getSampleStyleSheet(); story=[]
        p=lambda x: Paragraph(escape(str(x or "-")),styles["BodyText"])
        title=ParagraphStyle('t',parent=styles['Title'],fontSize=22,textColor=colors.HexColor('#0b6596'),alignment=TA_RIGHT)
        logo_path=os.path.join(app.root_path,'static','img','logo-ingepro.png')
        logo=Image(logo_path,width=170,height=70) if os.path.exists(logo_path) else Paragraph('<b>INGEPRO</b>',styles['Heading1'])
        cab=Table([[logo,Paragraph(f'<b>DIVISIÓN MAESTRANZA</b><br/><font size="16">Presupuesto {c.folio}</font>',title)]],colWidths=[220,290]); cab.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'MIDDLE'),('LINEBELOW',(0,0),(-1,-1),2,colors.HexColor('#0b6596')),('BOTTOMPADDING',(0,0),(-1,-1),8)]))
        story += [cab,Spacer(1,14)]
        meta=[[Paragraph('<b>Cliente</b>',styles['BodyText']),p(c.cliente)],[Paragraph('<b>Solicitante</b>',styles['BodyText']),p(c.solicitante)],[Paragraph('<b>Fecha</b>',styles['BodyText']),c.fecha.strftime('%d/%m/%Y')],[Paragraph('<b>Validez</b>',styles['BodyText']),p(c.validez)],[Paragraph('<b>Tiempo de ejecución</b>',styles['BodyText']),p(c.plazo)]]
        if (c.externo or '').strip():
            meta.insert(2,[Paragraph('<b>N° de folio</b>',styles['BodyText']),p(c.externo)])
        if (c.plataforma or '').strip() and c.plataforma.strip().upper() not in ('CORREO ELECTRÓNICO','SOLICITUD DIRECTA'):
            meta.insert(3 if (c.externo or '').strip() else 2,[Paragraph('<b>Plataforma</b>',styles['BodyText']),p(c.plataforma)])
        mt=Table(meta,colWidths=[120,390]); mt.setStyle(TableStyle([('GRID',(0,0),(-1,-1),.4,colors.lightgrey),('BACKGROUND',(0,0),(0,-1),colors.HexColor('#eef3f7')),('PADDING',(0,0),(-1,-1),6)])); story += [mt,Spacer(1,14)]
        data=[['DESCRIPCIÓN','CANT.','PRECIO UNITARIO','SUBTOTAL']]
        for l in c.lineas: data.append([p(l.codigo+" | "+l.descripcion),f'{l.cantidad:g}',f'$ {l.precio:,.0f}'.replace(',','.'),f'$ {l.cantidad*l.precio:,.0f}'.replace(',','.')])
        t=Table(data,colWidths=[270,55,95,90],repeatRows=1); t.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#0b6596')),('TEXTCOLOR',(0,0),(-1,0),colors.white),('GRID',(0,0),(-1,-1),.4,colors.grey),('ALIGN',(1,1),(-1,-1),'RIGHT'),('PADDING',(0,0),(-1,-1),6)])); story += [t,Spacer(1,10)]
        totals=[['Subtotal',f'$ {c.neto:,.0f}'.replace(',','.')], [f'Descuento {0:g}%',f'- $ {0:,.0f}'.replace(',','.')],['Neto',f'$ {c.neto:,.0f}'.replace(',','.')],['IVA 19%',f'$ {c.iva:,.0f}'.replace(',','.')],['TOTAL',f'$ {(c.neto+c.iva):,.0f}'.replace(',','.')]]
        tt=Table(totals,colWidths=[120,120],hAlign='RIGHT'); tt.setStyle(TableStyle([('GRID',(0,0),(-1,-1),.4,colors.grey),('ALIGN',(1,0),(1,-1),'RIGHT'),('BACKGROUND',(0,-1),(-1,-1),colors.HexColor('#0b6596')),('TEXTCOLOR',(0,-1),(-1,-1),colors.white),('PADDING',(0,0),(-1,-1),6)])); story += [tt,Spacer(1,14)]
        story += [Paragraph(f'<b>Condiciones de pago:</b> {escape(c.pago or "-")}',styles['BodyText'])]
        if c.comentario: story.append(Paragraph(f'<b>Notas:</b> {escape(c.comentario)}',styles['BodyText']))
        doc.build(story); buf.seek(0)
        resp=send_file(buf,mimetype="application/pdf",download_name=c.folio+".pdf"); resp.headers["Cache-Control"]="no-store, private"; return resp
