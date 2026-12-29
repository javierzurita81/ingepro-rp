(function(){
  document.querySelectorAll('[data-lot-form]').forEach(form=>{
    const rows=form.querySelector('[data-lot-rows]'),add=form.querySelector('[data-add-lot]'),summary=form.querySelector('[data-lot-summary]'),totalInput=form.querySelector('[name=cantidad]'),submit=form.querySelector('button[type=submit],button.fp-primary');
    if(!rows||!summary||!add)return;
    let start=Number(form.dataset.start||1);
    function refresh(){
      const total=totalInput?Number(totalInput.value):Number(form.dataset.max),fields=[...rows.querySelectorAll('input')],vals=fields.filter(e=>e.value!=='').map(e=>Number(e.value));
      const sum=vals.reduce((a,b)=>a+b,0),valid=Number.isInteger(total)&&total>0&&vals.every(n=>Number.isInteger(n)&&n>0)&&sum<=total&&fields.slice(0,vals.length).every(e=>e.value!=='');
      summary.textContent=valid?('Distribuidas: '+sum+' / '+total+' · Saldo: '+(total-sum)):'Revise las cantidades; no deben superar el total.';
      if(submit)submit.disabled=!valid;
      fields.forEach((e,i)=>{e.parentElement.firstChild.textContent='Lote '+String(start+i).padStart(3,'0');});
    }
    add.addEventListener('click',()=>{if(rows.children.length+start-1>=500)return;const label=document.createElement('label');label.className='fp-lot-qty';label.append('Lote ');const input=document.createElement('input');input.type='number';input.name='lote_cantidad';input.min='1';input.max='1000000';input.placeholder='Cantidad';label.append(input);rows.append(label);refresh();input.focus();});
    form.addEventListener('input',refresh);refresh();
  });
})();
