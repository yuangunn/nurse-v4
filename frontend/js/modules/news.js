/* ────────────────────────────────────────────────────────────────────────────
 * 버전마다 바뀐 점 — 머리줄의 버전 번호를 누르면 열린다 (결정 1-135)
 * 자료는 js/news-data.js(window.NEWS, scripts/build-news.mjs 가 릴리스 본문에서 만든다).
 * 안 본 새 버전이면 버전 번호에 빨간 점, 20초 동안 보지 않으면 말풍선(15초 뒤 스스로 사라진다).
 * 창을 열면 GitHub 릴리스에서 최신 버전 번호만 읽어 견준다 — 보내는 것은 없다. 인터넷이 없으면 '확인하지 못했습니다'.
 * ─────────────────────────────────────────────────────────────────────────── */
window.NewsModule = function() {
  return {
    newsOpen:false, newsTip:false,
    newsSeenVer:localStorage.getItem('newsSeen')||'',
    newsLatest:{state:'',v:''},   // '' · checking · same · newer · fail
    newsList(){ return window.NEWS||[]; },
    newsUnseen(){ const n=this.newsList()[0]; return !!n&&n.v!==this.newsSeenVer; },
    newsShow(){
      this.newsOpen=true; this.newsTip=false; this.newsCheckLatest();
      const n=this.newsList()[0]; if(!n) return;
      this.newsSeenVer=n.v; try{ localStorage.setItem('newsSeen',n.v); }catch(e){}
    },
    // 최신 버전 확인 — 창을 열 때 한 번(실패했으면 다시), [다시 확인]은 force
    async newsCheckLatest(force){
      const st=this.newsLatest.state;
      if(st==='checking'||(!force&&(st==='same'||st==='newer'))) return;
      const cur=(this.newsList()[0]||{}).v; if(!cur) return;
      this.newsLatest={state:'checking',v:''};
      try{
        const c=new AbortController(), t=setTimeout(()=>c.abort(),6000);
        const r=await fetch('https://api.github.com/repos/yuangunn/nurse-v4/releases/latest',{signal:c.signal,cache:'no-store',headers:{Accept:'application/vnd.github+json'}});
        clearTimeout(t);
        if(!r.ok) throw new Error(r.status);
        const v=String((await r.json()).tag_name||'');
        if(!/^v\d+\.\d+\.\d+$/.test(v)) throw new Error('tag');
        const k=s=>s.slice(1).split('.').map(Number), a=k(v), b=k(cur);
        this.newsLatest={state:((a[0]-b[0])||(a[1]-b[1])||(a[2]-b[2]))>0?'newer':'same',v};
      }catch(e){ this.newsLatest={state:'fail',v:''}; }
    },
    newsNudge(){
      if(!this.newsUnseen()||this.newsOpen) return;
      if(document.querySelector('.rmodal-bg')){ setTimeout(()=>this.newsNudge(),20000); return; }   // 다른 창이 떠 있으면 미룬다
      this.newsTip=true; setTimeout(()=>{ this.newsTip=false; },15000);
    },
  };
};
