(function(){
  'use strict';
  const board=document.querySelector('.fp-board');
  if(!board || !window.fetch || !window.DOMParser) return;
  let busy=false;
  const status=document.getElementById('fp-status');
  function mensaje(texto,error){
    if(!status)return;
    status.textContent=texto;
    status.classList.toggle('fp-status-error',!!error);
  }
  function reemplazar(doc,id){
    const actual=document.getElementById(id), siguiente=doc.getElementById(id);
    if(!actual||!siguiente)return false;
    const abierto=actual.querySelector('details[open]');
    if(abierto){const detalles=siguiente.querySelector('details');if(detalles)detalles.open=true;}
    actual.replaceWith(siguiente);
    return true;
  }
  board.addEventListener('submit',async function(ev){
    const form=ev.target.closest('form[data-stage-form]');
    if(!form)return;
    ev.preventDefault();
    if(busy)return;
    busy=true;
    const boton=form.querySelector('button'),row=form.closest('tr'),id=row&&row.id;
    const paso=form.querySelector('[name=paso]').value;
    const data=new FormData(form);
    // Mantener la condición visible hasta confirmar que el servidor guardó.
    boton.disabled=true;boton.setAttribute('aria-busy','true');
    mensaje('Guardando…',false);
    try{
      const response=await fetch(form.action,{method:'POST',body:data,credentials:'same-origin',redirect:'follow'});
      if(!response.ok) throw new Error('No se pudo guardar. Recargue la página y revise su sesión.');
      const doc=new DOMParser().parseFromString(await response.text(),'text/html');
      const updates=Array.from(doc.querySelectorAll('main > .flash')).map(x=>x.textContent.trim());
      const confirmacion=updates.includes('Registro guardado.');
      // Con filtros/paginación hay que recalcular la lista completa. El
      // servidor reordena el lote al 100% y conserva los filtros actuales.
      if(document.getElementById('fp-list-resultados')){
        const lista=await fetch(location.pathname+location.search,{credentials:'same-origin',cache:'no-store'});
        if(!lista.ok)throw new Error('Registro guardado; recargue la lista para ver su posición.');
        const listado=new DOMParser().parseFromString(await lista.text(),'text/html');
        if(!reemplazar(listado,'fp-list-resultados'))throw new Error('Recargue la lista para ver el nuevo estado.');
      }else{
        if(!reemplazar(doc,'fp-detalle-matriz'))throw new Error('No se recibió el estado del lote. Recargue la página.');
        ['fp-resumen','fp-logistica','fp-historial'].forEach(id=>reemplazar(doc,id));
        document.dispatchEvent(new Event('fp-etapa-actualizada'));
      }
      const nuevo=document.getElementById(id);
      if(nuevo){
        const celda=Array.from(nuevo.querySelectorAll('form[data-stage-form]')).find(f=>f.querySelector('[name=paso]').value===paso);
        const b=celda&&celda.querySelector('button');
        if(b)b.focus({preventScroll:true});
      }
      const ok=confirmacion;
      const terminado=doc.getElementById(id)?.classList.contains('fp-completa');
      mensaje(ok&&terminado?'Fabricación completa (100%). Lote enviado al final de su referencia.':updates.join(' · ')||'Estado actualizado.',!ok&&updates.length>0);
    } catch(err){
      mensaje(err.message||'No se pudo confirmar el cambio. Recargue la página.',true);
    } finally {
      if(boton.isConnected){boton.disabled=false;boton.removeAttribute('aria-busy');}
      busy=false;
    }
  });
})();
