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
      if(!id||!reemplazar(doc,id)) throw new Error('No se recibió el estado del lote. Recargue la página.');
      // El listado solo sustituye la fila; el detalle actualiza también los totales y despachos.
      ['fp-resumen','fp-logistica','fp-historial'].forEach(id=>reemplazar(doc,id));
      const nuevo=document.getElementById(id);
      if(nuevo){
        const celda=Array.from(nuevo.querySelectorAll('form[data-stage-form]')).find(f=>f.querySelector('[name=paso]').value===paso);
        const b=celda&&celda.querySelector('button');
        if(b)b.focus({preventScroll:true});
      }
      const ok=updates.includes('Registro guardado.');
      mensaje(updates.join(' · ')||'Estado actualizado.',!ok&&updates.length>0);
    } catch(err){
      mensaje(err.message||'No se pudo confirmar el cambio. Recargue la página.',true);
    } finally {
      if(boton.isConnected){boton.disabled=false;boton.removeAttribute('aria-busy');}
      busy=false;
    }
  });
})();
