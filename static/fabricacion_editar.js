(function(){
  'use strict';
  const section=document.getElementById('fp-editar');
  const form=document.getElementById('fp-correccion');
  if(!section||!form)return;
  const details=section.querySelector('details');
  const total=form.querySelector('[name=cantidad_total]');
  const lotes=Array.from(form.querySelectorAll('[data-cantidad-lote]'));
  const motivo=form.querySelector('[name=motivo]');
  const ref=form.querySelector('[name=referencia]');
  const confirm=form.querySelector('[name=confirmar_avances]');
  const confirmLabel=document.getElementById('fp-edit-confirm');
  const error=document.getElementById('fp-edit-error');
  const guardar=document.getElementById('fp-edit-save');
  const n=el=>el.value.trim()===''?NaN:Number(el.value);
  function recalcular(){
    const t=n(total),vals=lotes.map(n),s=vals.reduce((a,b)=>a+b,0);
    const valido=Number.isInteger(t)&&t>=1&&t<=1000000&&vals.every(v=>Number.isInteger(v)&&v>=1&&v<=1000000);
    const saldo=valido?t-s:NaN;
    document.getElementById('fp-edit-total').textContent=Number.isFinite(t)?t:'—';
    document.getElementById('fp-edit-suma').textContent=Number.isFinite(s)?s:'—';
    document.getElementById('fp-edit-saldo').textContent=Number.isFinite(saldo)?saldo:'—';
    const necesita=lotes.some(el=>{
      const row=document.getElementById('fp-row-'+el.name.split('_').pop());
      const estado=row&&row.querySelector('.fp-avance');
      return (estado?estado.title!=='Pendiente':el.dataset.avance==='1')&&n(el)!==Number(el.dataset.original);
    });
    confirmLabel.hidden=!necesita;confirm.required=necesita;
    if(!necesita)confirm.checked=false;
    ref.required=motivo.value!=='Stock';
    error.textContent=!valido?'Ingrese cantidades enteras positivas.':saldo<0?'Las cantidades de los lotes superan el total. Corrija el total o los lotes.':'';
    guardar.disabled=!valido||saldo<0;
  }
  function abrir(){
    if(location.hash==='#fp-editar'){details.open=true;section.scrollIntoView({block:'nearest'});}
  }
  window.addEventListener('hashchange',abrir);
  document.querySelectorAll('a[href="#fp-editar"]').forEach(a=>a.addEventListener('click',()=>{details.open=true;}));
  form.addEventListener('input',recalcular);
  form.addEventListener('change',recalcular);
  document.addEventListener('fp-etapa-actualizada',recalcular);
  recalcular();abrir();
})();
