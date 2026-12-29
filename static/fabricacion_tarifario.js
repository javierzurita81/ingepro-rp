(function(){
  'use strict';
  const root=document.querySelector('.tarifario-fab');
  if(!root)return;
  const dialog=root.querySelector('#tf-detalle');
  let activeRow=null;
  let previousTrigger=null;
  function toggle(row,on){
    const form=row.querySelector('.tf-price-form'),actions=row.querySelector('.tf-actions'),
      edit=row.querySelector('.tf-edit'),price=row.querySelector('.tf-price-view');
    form.hidden=!on;actions.hidden=!on;edit.hidden=on;price.hidden=on;
    if(on){activeRow=row;const input=form.querySelector('[name=precio]');input.focus();input.select();}
    else{if(activeRow===row)activeRow=null;edit.focus({preventScroll:true});}
  }
  root.querySelectorAll('[data-tf-row]').forEach(row=>{
    const edit=row.querySelector('.tf-edit'),form=row.querySelector('.tf-price-form');
    edit.addEventListener('click',()=>{
      // Una edición a la vez; no descartar silenciosamente un precio digitado.
      if(activeRow&&activeRow!==row){
        const previousForm=activeRow.querySelector('.tf-price-form');
        const input=previousForm.querySelector('[name=precio]');
        if(input.value!==input.defaultValue&&!window.confirm('Hay un precio sin guardar. ¿Descartar ese cambio?'))return;
        previousForm.reset();toggle(activeRow,false);
      }
      toggle(row,true);
    });
    row.querySelector('.tf-cancel').addEventListener('click',()=>{form.reset();toggle(row,false);});
    row.querySelectorAll('.tf-detail-trigger').forEach(trigger=>{
      trigger.addEventListener('click',()=>{
        if(!dialog)return;
        dialog.querySelectorAll('[data-tf-field]').forEach(el=>{el.textContent=row.dataset[el.dataset.tfField]||'—';});
        previousTrigger=trigger;
        if(typeof dialog.showModal==='function')dialog.showModal();
        else dialog.setAttribute('open','');
      });
    });
  });
  if(dialog){
    root.querySelector('#tf-close').addEventListener('click',()=>{
      if(typeof dialog.close==='function')dialog.close();
      else{dialog.removeAttribute('open');if(previousTrigger)previousTrigger.focus();}
    });
    dialog.addEventListener('close',()=>{if(previousTrigger)previousTrigger.focus({preventScroll:true});});
  }
})();
