/* Self-contained offline canvas charts for the dashboard. No CDN required. */
(function(){
  function draw(canvas,config){
    if(!canvas)return;
    const ctx=canvas.getContext('2d');
    const area=canvas.parentElement;
    const w=Math.max(200,area.clientWidth||440),h=Math.max(140,area.clientHeight||240),dpr=window.devicePixelRatio||1;
    canvas.width=Math.round(w*dpr);canvas.height=Math.round(h*dpr);canvas.style.width=w+'px';canvas.style.height=h+'px';ctx.scale(dpr,dpr);
    let labels=config.data.labels||[],ds=config.data.datasets?.[0]||{},values=ds.data||[],type=config.type;
    ctx.font='12px Tahoma,Arial';ctx.fillStyle='#63748b';ctx.strokeStyle='#dfe7f1';ctx.lineWidth=1;
    if(!values.length)return;
    if(type==='doughnut'){
      let total=values.reduce((a,b)=>a+Number(b||0),0),start=-Math.PI/2;
      const colors=ds.backgroundColor||['#167cba','#0d9488','#f59e0b'];
      values.forEach((v,i)=>{if(!total)return;let end=start+Number(v)/total*2*Math.PI;ctx.beginPath();ctx.arc(w/2,h/2-8,Math.min(w,h)*.27,start,end);ctx.arc(w/2,h/2-8,Math.min(w,h)*.14,end,start,true);ctx.closePath();ctx.fillStyle=colors[i%colors.length];ctx.fill();start=end});
      labels.slice(0,4).forEach((x,i)=>{ctx.fillStyle=colors[i%colors.length];ctx.fillRect(12,12+i*19,8,8);ctx.fillStyle='#42556e';ctx.fillText(String(x)+': '+values[i],24,20+i*19)});
      return;
    }
    let l=53,r=12,t=18,b=45,pw=w-l-r,ph=h-t-b,max=Math.max(1,...values.map(v=>Number(v)||0))*1.1;
    for(let i=0;i<5;i++){let y=t+ph*i/4;ctx.strokeStyle='#e7edf3';ctx.beginPath();ctx.moveTo(l,y);ctx.lineTo(w-r,y);ctx.stroke();ctx.fillStyle='#718096';ctx.fillText((max*(4-i)/4).toLocaleString('en-US',{notation:'compact',maximumFractionDigits:1}),3,y+4)}
    let n=values.length,step=pw/Math.max(1,n),color=typeof ds.backgroundColor==='string'?ds.backgroundColor:'#167cba';
    if(type==='line'){
      ctx.strokeStyle=ds.borderColor||'#167cba';ctx.lineWidth=2;ctx.beginPath();values.forEach((v,i)=>{let x=l+(i+.5)*step,y=t+ph*(1-(Number(v)||0)/max);if(!i)ctx.moveTo(x,y);else ctx.lineTo(x,y)});ctx.stroke();
    }else{
      values.forEach((v,i)=>{let bh=ph*Math.max(0,Number(v)||0)/max;ctx.fillStyle=color;ctx.fillRect(l+i*step+step*.15,t+ph-bh,Math.max(1,step*.7),bh)})
    }
    ctx.fillStyle='#52647c';let interval=Math.max(1,Math.ceil(n/7));labels.forEach((label,i)=>{if(i%interval!==0)return;let txt=String(label).slice(0,10);ctx.save();ctx.translate(l+(i+.5)*step,h-30);ctx.rotate(-.4);ctx.fillText(txt,-5,0);ctx.restore()});
  }
  window.Chart=class{constructor(canvas,config){this.canvas=canvas;this.config=config;draw(canvas,config);window.addEventListener('resize',()=>draw(canvas,config))}};
  window.Chart.defaults={font:{}};
})();
