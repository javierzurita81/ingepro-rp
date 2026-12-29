(function(){
 document.querySelectorAll('[data-procedure-editor]').forEach(editor=>{
  const areas=[...editor.querySelectorAll('textarea')];
  areas.forEach(area=>{
   const wrap=document.createElement('div');wrap.className='fp-proc-builder';
   const list=document.createElement('div');list.className='fp-proc-rows';wrap.append(list);
   const add=document.createElement('button');add.type='button';add.textContent='+ Agregar etapa';wrap.append(add);
   const sync=()=>{area.value=[...list.children].map(row=>{
     const value=row.querySelector('input[type=text]').value.trim();
     return value?value+(row.querySelector('input[type=checkbox]').checked?' [opcional]':''):'';
   }).filter(Boolean).join('\n');[...list.children].forEach((row,i)=>{row.querySelector('.fp-proc-num').textContent=String(i+1).padStart(2,'0');});};
   const insert=(name='',optional=false)=>{
    const row=document.createElement('div');row.className='fp-proc-row';
    const number=document.createElement('span');number.className='fp-proc-num';row.append(number);
    const field=document.createElement('input');field.type='text';field.value=name;field.maxLength=120;field.placeholder='Nombre de la etapa';field.setAttribute('aria-label','Nombre de etapa');row.append(field);
    const lab=document.createElement('label');lab.className='fp-proc-opt';const check=document.createElement('input');check.type='checkbox';check.checked=optional;lab.append(check,' Opcional');row.append(lab);
    [['↑','Subir etapa',()=>{const prev=row.previousElementSibling;if(prev)list.insertBefore(row,prev);}],['↓','Bajar etapa',()=>{const next=row.nextElementSibling;if(next)list.insertBefore(next,row);}],[ '×','Eliminar etapa',()=>row.remove() ]].forEach(([txt,title,fn])=>{
     const b=document.createElement('button');b.type='button';b.textContent=txt;b.title=title;b.setAttribute('aria-label',title);b.addEventListener('click',()=>{fn();sync();});row.append(b);
    });
    row.addEventListener('input',sync);list.append(row);sync();return field;
   };
   const initial=area.value.split('\n').map(v=>v.trim()).filter(Boolean);
   initial.forEach(line=>insert(line.replace(/\s*\[opcional\]$/i,''),/\[opcional\]$/i.test(line)));
   add.addEventListener('click',()=>{if(list.children.length>=60)return;insert().focus();});
   area.required=false;area.hidden=true;area.after(wrap);sync();
  });
 });
})();
