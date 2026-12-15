// Barkod skaneri (index və tədarükçülər səhifəsi üçün ortaq)
function ensureZx(cb){
  if(window.ZXing) return cb();
  const sc=document.createElement('script');sc.src='/static/zxing.min.js';
  sc.onload=cb;sc.onerror=()=>alert('Skan kitabxanası yüklənmədi');
  document.head.appendChild(sc);
}
function scanBarcode(onDone, onCancel){
  const ov=document.createElement('div');
  ov.style.cssText='position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:9999;display:flex;align-items:center;justify-content:center;padding:14px';
  const box=document.createElement('div');box.style.cssText='background:var(--card);border:1px solid var(--line);border-radius:18px;padding:14px;width:100%;max-width:380px;display:flex;flex-direction:column;align-items:center;gap:10px';
  const v=document.createElement('video');v.setAttribute('playsinline','');v.muted=true;v.autoplay=true;
  v.style.cssText='width:100%;aspect-ratio:1/1;object-fit:cover;border-radius:12px;background:#000';
  const msg=document.createElement('div');msg.style.cssText='color:var(--text);font-size:14px;text-align:center';msg.textContent='Kamera icazəsi soruşulur…';
  const cl=document.createElement('button');cl.type='button';cl.className='ghost';cl.textContent='Bağla';
  const fi=document.createElement('input');fi.type='file';fi.accept='image/*';fi.setAttribute('capture','environment');fi.style.display='none';
  const ph=document.createElement('button');ph.type='button';ph.textContent='📸 Şəkil çək';ph.onclick=()=>fi.click();
  const btns=document.createElement('div');btns.style.cssText='display:flex;gap:10px;flex-wrap:wrap;justify-content:center';btns.append(cl);ph.style.display='none';btns.append(ph);
  box.append(v,msg,btns,fi);ov.appendChild(box);document.body.appendChild(ov);
  let ctrl=null,stream=null,done=false;
  const stop=(cancelled)=>{
    if(done) return; done=true;
    try{ctrl&&ctrl.stop()}catch(e){}
    try{ if(stream) stream.getTracks().forEach(tr=>tr.stop()); }catch(e){}
    ov.remove(); if(cancelled&&onCancel) onCancel();
  };
  const finish=(code)=>{ if(done) return; stop(); if(navigator.vibrate) navigator.vibrate(80); onDone(code); };
  cl.onclick=()=>stop(true);
  ov.addEventListener('click',e=>{ if(e.target===ov) stop(true); });
  const fallback=(text)=>{ msg.textContent=text; ph.style.display=''; };
  const camHelp='Kamera icazəsi verilməyib. Chrome-da: ünvan sətrindəki ⓘ və ya ⚙ → İcazələr → Kamera → İcazə ver, sonra səhifəni yeniləyin. Yenə də icazə pəncərəsi çıxmırsa: ⋮ → Parametrlər → Sayt parametrləri → Kamera → bu saytı silin, səhifəni yeniləyib 📷 basın.';
  fi.onchange=()=>{
    const f=fi.files&&fi.files[0]; if(!f) return;
    msg.textContent='Şəkil oxunur…';
    const url=URL.createObjectURL(f);
    new ZXing.BrowserMultiFormatReader().decodeFromImageUrl(url)
      .then(res=>{ URL.revokeObjectURL(url); finish(res.getText()); })
      .catch(()=>{ URL.revokeObjectURL(url); msg.textContent='Barkod tapılmadı. Daha yaxın və düz tutub yenidən çəkin.'; fi.value=''; });
  };
  // zoom (2x, dəstəklənirsə) və davamlı fokus — barkod daha uzaqdan və tez oxunsun
  const tune=(tr)=>{
    if(!tr||!tr.getCapabilities) return;
    const caps=tr.getCapabilities()||{}; const adv={};
    if(caps.focusMode&&caps.focusMode.indexOf('continuous')>=0) adv.focusMode='continuous';
    if(caps.zoom) adv.zoom=Math.min(caps.zoom.max,Math.max(caps.zoom.min,2));
    if(Object.keys(adv).length) tr.applyConstraints({advanced:[adv]}).catch(()=>{});
    v.onclick=()=>{ if(caps.focusMode&&caps.focusMode.indexOf('single-shot')>=0){
      tr.applyConstraints({advanced:[{focusMode:'single-shot'}]}).then(()=>setTimeout(()=>{ if(!done) tr.applyConstraints({advanced:[{focusMode:'continuous'}]}).catch(()=>{}); },1200)).catch(()=>{}); } };
  };
  const startDecode=async()=>{
    msg.textContent='Barkodu 20–25 sm uzaqda tutun, düz saxlayın';
    stream=await navigator.mediaDevices.getUserMedia({video:{facingMode:{ideal:'environment'},width:{ideal:1920},height:{ideal:1080}}});
    if(done){ stream.getTracks().forEach(tr=>tr.stop()); return; }
    v.srcObject=stream; try{ await v.play(); }catch(e){}
    tune(stream.getVideoTracks()[0]);
    // 1) telefonun öz barkod oxuyucusu (Chrome Android) — çox sürətli
    if('BarcodeDetector' in window){
      let det=null;
      try{ det=new BarcodeDetector({formats:['ean_13','ean_8','upc_a','upc_e','code_128','code_39','code_93','codabar','itf','qr_code','data_matrix','pdf417','aztec']}); }catch(e){ det=null; }
      if(det){
        const loop=async()=>{
          if(done) return;
          try{ const r=await det.detect(v); if(r&&r.length&&r[0].rawValue){ finish(r[0].rawValue); return; } }catch(e){}
          if(!done) setTimeout(loop,60);
        };
        loop(); return;
      }
    }
    // 2) ehtiyat: ZXing (BarcodeDetector olmayan brauzerlər)
    const hints=new Map();hints.set(ZXing.DecodeHintType.TRY_HARDER,true);
    const reader=new ZXing.BrowserMultiFormatReader(hints);
    ctrl=await reader.decodeFromVideoElement(v,(res)=>{ if(res) finish(res.getText()); });
    if(done){ try{ctrl.stop()}catch(e){} }
  };
  if(!(navigator.mediaDevices&&navigator.mediaDevices.getUserMedia)){ fallback('Bu brauzerdə kamera dəstəklənmir. Şəkil çəkin.'); return; }
  // icazə pəncərəsi klik anında çıxır
  navigator.mediaDevices.getUserMedia({video:{facingMode:{ideal:'environment'}}})
    .then(s=>{ s.getTracks().forEach(tr=>tr.stop()); return new Promise(r=>ensureZx(r)); })
    .then(()=>{ if(!done) return startDecode(); })
    .catch(e=>{
      if(done) return;
      if(e && (e.name==='NotAllowedError'||e.name==='SecurityError')) fallback(camHelp);
      else if(e && e.name==='NotFoundError') fallback('Kamera tapılmadı. Şəkil çəkin.');
      else fallback('Kamera açılmadı: '+(e&&e.name||'xəta')+'. Şəkil çəkin.');
    });
}
