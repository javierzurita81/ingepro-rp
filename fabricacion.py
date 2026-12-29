from flask import request, render_template, redirect, url_for, flash, abort, session
from sqlalchemy.exc import IntegrityError
import secrets


def instalar(app, db, login_required, usuario_actual):
    class Catalogo(db.Model):
        __tablename__ = 'fab_catalogo'
        id = db.Column(db.Integer, primary_key=True)
        tipo = db.Column(db.String(20), nullable=False)
        nombre = db.Column(db.String(120), nullable=False)
        marca = db.Column(db.Integer, nullable=False, default=0)
        __table_args__ = (db.UniqueConstraint('tipo','nombre','marca'),)

    class Componente(db.Model):
        __tablename__ = 'fab_componente'
        id = db.Column(db.Integer, primary_key=True)
        tipo = db.Column(db.Integer, db.ForeignKey('fab_catalogo.id'), nullable=False)
        marca = db.Column(db.Integer, db.ForeignKey('fab_catalogo.id'), nullable=False)
        modelo = db.Column(db.Integer, db.ForeignKey('fab_catalogo.id'), nullable=False)
        material = db.Column(db.Integer, db.ForeignKey('fab_catalogo.id'), nullable=False)
        version = db.Column(db.Integer, db.ForeignKey('fab_catalogo.id'), nullable=False)
        __table_args__ = (db.UniqueConstraint('tipo','marca','modelo','material','version'),)

    # Tabla complementaria: no altera las columnas ni los registros existentes.
    class PlanoComponente(db.Model):
        __tablename__ = 'fab_componente_plano'
        componente_id = db.Column(db.Integer, db.ForeignKey('fab_componente.id'), primary_key=True)
        numero = db.Column(db.String(120), nullable=False)

    campos = {'tipo':'Componentes','marca':'Marcas','modelo':'Modelos','material':'Materiales','version':'Versiones'}
    inicial = {'tipo':['EJE','CAMISA','ENGRANAJE','SELLO LABERINTO','ESTRUCTURA'], 'material':['AISI 304','AISI 316','AISI 316L','DUPLEX 2205','HASTELLOY C-276','AISI 4140','AISI 4340','AISI 1045','AISI 420','SAE 660','ASTM A36']}

    @app.route('/ingenieria/fabricacion', methods=['GET','POST'])
    @login_required
    def fabricacion_maestro():
        if not usuario_actual().es_admin: abort(403)
        if request.method == 'POST':
            if not secrets.compare_digest(session.get('fab_csrf',''), request.form.get('csrf','')) or not session.get('fab_csrf'): abort(403)
            try:
                accion = request.form.get('accion')
                if accion == 'inicializar':
                    for tipo, nombres in inicial.items():
                        for nombre in nombres:
                            if not Catalogo.query.filter_by(tipo=tipo,nombre=nombre,marca=0).first(): db.session.add(Catalogo(tipo=tipo,nombre=nombre,marca=0))
                elif accion == 'catalogo':
                    tipo = request.form.get('tipo'); nombre = ' '.join(request.form.get('nombre','').upper().split())
                    if tipo not in campos or not nombre or len(nombre)>120: raise ValueError()
                    marca = int(request.form.get('marca') or 0) if tipo=='modelo' else 0
                    if tipo=='modelo' and not Catalogo.query.filter_by(id=marca,tipo='marca').first(): raise ValueError()
                    ident = request.form.get('id',type=int)
                    if ident:
                        obj = Catalogo.query.filter_by(id=ident,tipo=tipo).first()
                        if not obj or obj.marca != marca: raise ValueError()
                        obj.nombre = nombre
                    else: db.session.add(Catalogo(tipo=tipo,nombre=nombre,marca=marca))
                elif accion == 'componente':
                    vals = {k:request.form.get(k,type=int) for k in campos}
                    for k,v in vals.items():
                        obj = Catalogo.query.filter_by(id=v,tipo=k).first()
                        if not obj or (k=='modelo' and obj.marca!=vals['marca']): raise ValueError()
                    ident = request.form.get('id',type=int)
                    if ident:
                        obj = db.session.get(Componente,ident)
                        if not obj: raise ValueError()
                        for k,v in vals.items(): setattr(obj,k,v)
                    else:
                        obj = Componente(**vals)
                        db.session.add(obj)
                        db.session.flush()
                    if 'numero_plano' in request.form:
                        numero = request.form.get('numero_plano','').strip().upper()
                        if len(numero)>120: raise ValueError()
                        plano = db.session.get(PlanoComponente,obj.id)
                        if numero:
                            if plano: plano.numero = numero
                            else: db.session.add(PlanoComponente(componente_id=obj.id,numero=numero))
                        elif plano: db.session.delete(plano)
                else: raise ValueError()
                db.session.commit(); flash('REGISTRO GUARDADO.')
            except (ValueError, IntegrityError):
                db.session.rollback(); flash('REGISTRO DUPLICADO O DATOS NO VÁLIDOS.')
            return redirect(url_for('fabricacion_maestro'))
        session.setdefault('fab_csrf',secrets.token_hex(32))
        grupos = {k:Catalogo.query.filter_by(tipo=k).order_by(Catalogo.nombre).all() for k in campos}
        nombres = {x.id:x.nombre for g in grupos.values() for x in g}
        buscar = request.args.get('buscar','').strip().upper()
        def codigo(r):
            return ''.join(''.join(x.split()) for x in (nombres.get(r.tipo,'')[:1], nombres.get(r.marca,'')[:2], nombres.get(r.modelo,''), nombres.get(r.material,'')))
        planos = {p.componente_id:p.numero for p in PlanoComponente.query.all()}
        registros = [r for r in Componente.query.order_by(Componente.id.desc()).all() if all(p in (' '.join(nombres.get(getattr(r,k),'') for k in campos) + ' ' + codigo(r) + ' ' + planos.get(r.id,'')) for p in buscar.split())]
        codigos = {r.id:codigo(r) for r in registros}
        return render_template('fabricacion.html',campos=campos,grupos=grupos,nombres=nombres,registros=registros,codigos=codigos,planos=planos,buscar=buscar,csrf=session['fab_csrf'],inicializado=bool(grupos['tipo'] or grupos['material']))

    # V8.13: tablas independientes; el maestro existente permanece intacto.
    class Tarifa(db.Model):
        __tablename__ = 'fab_tarifa'
        componente_id = db.Column(db.Integer, db.ForeignKey('fab_componente.id'), primary_key=True)
        precio = db.Column(db.BigInteger, nullable=False)
        anterior = db.Column(db.BigInteger)
        actualizado = db.Column(db.DateTime(timezone=True), nullable=False)
        usuario_id = db.Column(db.Integer, nullable=False)

    class HistorialTarifa(db.Model):
        __tablename__ = 'fab_tarifa_historial'
        id = db.Column(db.Integer, primary_key=True)
        componente_id = db.Column(db.Integer, db.ForeignKey('fab_componente.id'), nullable=False)
        anterior = db.Column(db.BigInteger)
        precio = db.Column(db.BigInteger, nullable=False)
        fecha = db.Column(db.DateTime(timezone=True), nullable=False)
        usuario_id = db.Column(db.Integer, nullable=False)

    def filtros_tarifario(datos):
        estado=datos.get('estado','')
        por_pagina=datos.get('por_pagina',15,type=int)
        return dict(buscar=datos.get('buscar','').strip().upper(),
                    tipo=datos.get('tipo',0,type=int) or 0,
                    marca=datos.get('marca',0,type=int) or 0,
                    estado=estado if estado in ('con_precio','sin_precio') else '',
                    por_pagina=por_pagina if por_pagina in (10,15,25,50) else 15,
                    pagina=max(1,datos.get('pagina',1,type=int)))

    @app.route('/ingenieria/fabricacion/tarifario', methods=['GET','POST'])
    @login_required
    def fabricacion_tarifario():
        from datetime import datetime, timezone
        from flask import make_response
        u = usuario_actual()
        if not u or not u.es_admin: abort(403)
        if request.method == 'POST':
            if not session.get('fab_csrf') or not secrets.compare_digest(session['fab_csrf'].encode('utf-8'), request.form.get('csrf','').encode('utf-8')): abort(403)
            try:
                ident = request.form.get('id', type=int)
                raw = request.form.get('precio','').strip()
                if not raw.isascii() or not raw.isdecimal() or len(raw)>12: raise ValueError()
                precio = int(raw)
                # Serializa cambios de precio del mismo componente, incluso el primer ingreso.
                componente = Componente.query.filter_by(id=ident).with_for_update().first()
                if not componente: raise ValueError()
                tarifa = db.session.get(Tarifa, ident)
                anterior = tarifa.precio if tarifa else None
                if anterior != precio:
                    ahora = datetime.now(timezone.utc)
                    if tarifa is None:
                        tarifa = Tarifa(componente_id=ident)
                        db.session.add(tarifa)
                    tarifa.precio = precio
                    tarifa.anterior = anterior
                    tarifa.actualizado = ahora
                    tarifa.usuario_id = u.id
                    db.session.add(HistorialTarifa(componente_id=ident, anterior=anterior, precio=precio, fecha=ahora, usuario_id=u.id))
                db.session.commit()
                flash('PRECIO GUARDADO.' if anterior != precio else 'PRECIO SIN CAMBIOS.')
            except (ValueError, IntegrityError):
                db.session.rollback()
                flash('NO SE GUARDÓ: PRECIO O COMPONENTE NO VÁLIDO.')
            return redirect(url_for('fabricacion_tarifario', **filtros_tarifario(request.form)))
        session.setdefault('fab_csrf', secrets.token_hex(32))
        filtros=filtros_tarifario(request.args)
        catalogos=Catalogo.query.all()
        nombres={x.id:x.nombre for x in catalogos}
        tipos=sorted((x for x in catalogos if x.tipo=='tipo'),key=lambda x:x.nombre)
        marcas=sorted((x for x in catalogos if x.tipo=='marca'),key=lambda x:x.nombre)
        # Si se borró un elemento del catálogo, no dejar un filtro invisible.
        if filtros['tipo'] and not any(t.id==filtros['tipo'] for t in tipos): filtros['tipo']=0
        if filtros['marca'] and not any(m.id==filtros['marca'] for m in marcas): filtros['marca']=0
        tarifas={t.componente_id:t for t in Tarifa.query.all()}
        consulta=Componente.query
        if filtros['tipo']: consulta=consulta.filter_by(tipo=filtros['tipo'])
        if filtros['marca']: consulta=consulta.filter_by(marca=filtros['marca'])
        filas=[]
        for r in consulta.order_by(Componente.id.desc()).all():
            tipo,marca,modelo,material,version=(nombres.get(getattr(r,k),'') for k in ('tipo','marca','modelo','material','version'))
            codigo=''.join(''.join(x.split()) for x in (tipo[:1],marca[:2],modelo,material))
            tarifa=tarifas.get(r.id)
            if filtros['estado']=='con_precio' and tarifa is None: continue
            if filtros['estado']=='sin_precio' and tarifa is not None: continue
            if not all(p in ' '.join((codigo,tipo,marca,modelo,material,version)).upper() for p in filtros['buscar'].split()): continue
            filas.append(dict(id=r.id,codigo=codigo,tipo=tipo,marca=marca,modelo=modelo,material=material,version=version,tarifa=tarifa))
        total=len(filas)
        por_pagina=filtros['por_pagina']
        paginas=max(1,(total+por_pagina-1)//por_pagina)
        pagina=min(filtros['pagina'],paginas)
        filtros['pagina']=pagina
        inicio=(pagina-1)*por_pagina
        def enlace(n): return url_for('fabricacion_tarifario',**{**filtros,'pagina':n})
        respuesta=make_response(render_template('fabricacion_tarifario.html',filas=filas[inicio:inicio+por_pagina],
            filtros=filtros,buscar=filtros['buscar'],tipos=tipos,marcas=marcas,total=total,desde=inicio+1 if total else 0,
            hasta=min(total,inicio+por_pagina),pagina=pagina,paginas=paginas,
            anterior=enlace(pagina-1) if pagina>1 else '',siguiente=enlace(pagina+1) if pagina<paginas else '',
            csrf=session['fab_csrf']))
        respuesta.headers['Cache-Control'] = 'no-store, private'
        return respuesta

    def catalogo_tarifas():
        nombres={x.id:x.nombre for x in Catalogo.query.all()}
        tarifas={t.componente_id:t for t in Tarifa.query.all()}
        for r in Componente.query.all():
            tipo,marca,modelo,material,version=(nombres.get(getattr(r,k),'') for k in ('tipo','marca','modelo','material','version'))
            codigo=''.join(''.join(x.split()) for x in (tipo[:1],marca[:2],modelo,material))
            t=tarifas.get(r.id)
            yield dict(id=r.id,nombre=' '.join((tipo,marca,modelo,material,version)),codigo=codigo,precio=t.precio if t else None,anterior=t.anterior if t else None,tipo='Fabricación')
    app.extensions['fab_catalogo_tarifas']=catalogo_tarifas

    # V8.14: módulo independiente de cotizaciones nuevas.
    from fabricacion_cotizacion import instalar as instalar_cotizaciones
    instalar_cotizaciones(app, db, login_required, usuario_actual, Catalogo, Componente, Tarifa, PlanoComponente)
