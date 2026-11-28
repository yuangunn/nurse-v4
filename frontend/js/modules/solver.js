/* ────────────────────────────────────────────────────────────────────────────
 * 스케줄 생성 + 정밀 충돌 분석 — generate/stopGenerate·diagnoseConflicts·suggestFix·applyFix·jumpToPreCell
 *
 * 사용: app() 반환 객체에 `...SolverModule()` 로 스프레드. 모든 메서드는 this.* 사용.
 * ─────────────────────────────────────────────────────────────────────────── */
window.SolverModule = function() {
  return {
    // 계산 기록 두 곳 — 만드는 중 상태 줄 아래(#liveLogPanel)·서랍(#logPanel) — 을 맨 아래 줄로 (새로고침 복구 app.js 도 쓴다)
    _scrollLogs(){ this.$nextTick(()=>{ for(const el of document.querySelectorAll('#logPanel,#liveLogPanel')) el.scrollTop=el.scrollHeight; }); },
    // ── 스케줄 생성 ──────────────────────────────────────────
    // 지금 화면의 입력으로 만드는 생성 요청 본문 — 한 장 만들기(generate)와 여러 개 만들기(multiRun)가 같이 쓴다
    // 예시 병동은 늘 CP-SAT 으로 — HiGHS 는 예시 명부로 90초 안에 첫 표를 내지 못했다 (결정 1-128)
    _basePayload(){this.rulesFix&&this.rulesFix();return{year:this.year,month:this.month,nurses:this.nurses,requirements:this.requirements,rules:this.rules,prev_schedule:Object.keys(this.prevSchedule).length?this.prevSchedule:null,locked_cells:Object.keys(this.lockedCells).length?this.lockedCells:null,per_day_requirements:Object.keys(this.prevDayReqs).length?this.prevDayReqs:null,holidays:this.holidays,shifts:this.shifts,prev_month_nights:Object.keys(this.prevMonthNights).length?this.prevMonthNights:null,mip_gap:this.mipGap,time_limit:this.generateTimeout*60,allow_pre_relax:this.allowPreRelax,allow_juhu_relax:this.allowJuhuRelax,juhu_block_lock:this.juhuBlockLock,unlimited_v:this.unlimitedV,solver:this.isDemoOpen?'cpsat':this.solver}},
    // patch: 재조정 등에서 payload 일부를 덮어쓸 때 사용 (_readjust·_cont 플래그는 전송 전 제거)
    // _cont: 이어 찾기(결정 1-50) — 앞 표·안내를 그대로 둔 채 그 표에서 다시 찾고, 더 좋은 표가 나올 때만 바꾼다
    async generate(patch){
      if(this.nurses.length===0){this.toast('간호사를 먼저 등록해주세요','error');return}
      const {_readjust,_cont,...payloadPatch}=patch||{};
      // 이 달에 어떤 표를 원하는지 고른 적이 없으면 먼저 묻는다 (결정 1-77) — 고르면 그 창이 다시 generate() 를 부른다
      if(!patch&&!this.genPrefGet()){this.makeOpen();return}
      // 초안 먼저 (결정 1-89) — 새로 만들 때 첫 찾기를 짧게(90초) 끝내 표를 먼저 보이고, 그 표에서 고른 시간만큼 이어 찾는다
      const draft=!patch&&(this.genPrefGet()||{}).quick!==false;
      if(this._recoverPoll){clearInterval(this._recoverPoll);this._recoverPoll=null}
      this.generating=true;this.continuing=!!_cont;this.stopRequested=false;
      if(!_readjust)this.readjustUndo=null;   // 새로 만들거나 이어 찾으면 '다시 맞추기 전' 표는 더는 앞 표가 아니다
      if(!_cont){this.genFailed=false;this.mipGapPercent=null;this.scheduleStopped=false;this.rdSaved=false;this.diagResult=null;this.fixResult=null;this.statusMessage=''}
      this.estimatedSeconds=0;this.generateStartTime=Date.now();this.generateElapsed=0;
      let next=null,story=false,quiet=false;   // quiet: 화면에 넣지 않은 새 표가 나온 채로 끝났다 — 결과 요약 창을 띄우지 않는다(알림의 '보기'를 가린다)
      this.generateTimer=setInterval(()=>{this.generateElapsed=Math.floor((Date.now()-this.generateStartTime)/1000)},1000);
      this.solveProgress={gap_percent:null,nodes:0,has_solution:false,is_running:false};
      this.solverLogs=[];this._logSeq=0;this.cellWhy={};
      // 이어 찾기는 앞 찾기의 계산 현황·걸린 시간을 이어 간다 — 지우면 표가 나온 뒤 처음부터 다시 찾는 것처럼 보였다 (결정 1-77)
      if(_cont){this.genRound++;this.genElapsedBase+=this.generateFinalElapsed||0}
      else{this.genDraftMore=false;this.genFirst=null;if(!_readjust)this.verClear();this._solveReset();this.story.open=false;this.loadedSavedId=null;this.genRound=1;this.genElapsedBase=0;this.genRounds=[];this.genEndless=!_readjust&&(this.genPrefGet()||{}).time==='endless'}
      this.sseSource=new EventSource('/api/generate/stream');
      this.sseSource.onmessage=(e)=>{
        const data=JSON.parse(e.data);
        if(data.type==='log')this._pushLog(data.msg);
        else if(data.type==='hint')this._pushLog(data.msg,true);
        else if(data.type==='progress')this.solveProgress=data;
        else if(data.type==='table'){if(!_readjust)this._verPartial(data.table,payload,!!_cont)}   // 찾는 도중의 표 (결정 1-97)
        else if(data.type==='done'){this.sseSource.close();this.sseSource=null}
      };
      const payload={...this._basePayload(),...(_cont?{}:this.genPrefPatch()),...(draft?{time_limit:this.DRAFT_SEC}:{}),...payloadPatch};
      const pid=this.currentProfile;
      this.api('POST','/api/estimate',payload).then(est=>{if(est&&est.estimated_seconds)this.estimatedSeconds=est.estimated_seconds}).catch(()=>{});
      try{
        const result=await this.api('POST','/api/generate',payload);
        // 합쳐 푼 풀이(결정 1-106) — 끝난 표의 배점 점수·한계·차이를 계산 현황 카드에 넣는다 (푸는 동안에는 비어 있다)
        if(result&&result.score_unit)this.solveProgress={...(this.solveProgress||{}),unit:result.score_unit,score:result.score_objective??null,score_bound:result.score_bound??null,gap_percent:result.mip_gap_percent??null};
        // 만드는 동안 병동·달이 바뀌었으면 지금 화면에 넣지 않는다 — 12월 화면에 11월 표를 넣고 '자동저장 2026-12'(12월 것을 지우고)로 저장했다.
        // 이어 찾기도 걸지 않는다. 받는 쪽(readjustSchedule)은 false 면 결과를 보지 않는다
        if(!this._resultHere({profile_id:pid,year:payload.year,month:payload.month})){this._offscreenResult(result,payload,pid,_readjust);return false}
        // 이어 찾는 동안 손으로 고친 칸이 있으면 그 표를 그대로 둔다 — 바꾸면 고친 칸이 말없이 사라졌다 (리뷰 2026-10-19)
        const edited=_cont&&(this._originalSchedule?this.getManualEditCount():0)>0;
        // 표 기록(결정 1-95) — 지난 번호를 보는 중이면 새 표가 나와도 화면을 바꾸지 않는다. 더 좋은 표는 번호를 붙여 기록에 남기고 알린다.
        // 손으로 고친 표를 그대로 둘 때도 같다 — 예전엔 그 표를 버렸다
        const pinned=_cont&&!edited&&this.verPinned;
        if(_cont&&(edited||pinned)&&this._contBetter(result)){
          const v=this._verPush(result,payload,false);quiet=true;
          this._contKeep(result,_cont,edited,v);this._setContBase(payload,result);this._roundDone(true);
          // 보던 표를 둔 것이면 새 표가 그 달의 가장 좋은 표다 — 자동저장본으로 둔다. 손으로 고친 표를 둔 것이면 저장은 사람이 정한다
          if(!edited)this._autoSaveSchedule({year:+payload.year,month:+payload.month,schedule:result.schedule,nurse_scores:result.nurse_scores||{},nurse_score_details:result.nurse_score_details||{},relaxed_cells:result.relaxed_cells||{}});
          this.rdToast={msg:`${v.n}번 표가 나왔습니다 — ${edited?'고친 표':'보던 표'}는 그대로 두었습니다`,act:'보기',fn:()=>this.verShow(v.n)};clearTimeout(this._rdToastTimer);   // 사람이 볼 때까지 둔다 — 번호 줄에도 '새로 나옴'으로 남는다
          if(!edited)next=this._endlessNext(result)||this._draftMoreNext(result);return}
        if(_cont&&(edited||!this._contBetter(result))){this._contKeep(result,_cont,edited);this._contBaseBound(result);this._roundDone(false);if(!edited)next=this._endlessNext(result)||this._draftMoreNext(result);return}
        // 초안 시간(90초) 안에 표가 안 나온 것은 실패가 아니다 — 고른 시간으로 처음부터 다시 찾는다 (결정 1-89). 조건이 안 맞아 못 만든 것은 그대로 실패로 보인다
        if(draft&&!result.success&&!result.stopped&&!this.stopRequested&&(result.relax_timed_out||/제한 시간/.test(result.message||''))){
          this.toast('초안 시간(1분 30초) 안에 표가 나오지 않아, 고른 시간으로 다시 찾습니다','info',7000);
          next={time_limit:Math.max(1,Math.min(60,parseInt(this.generateTimeout)||20))*60};return}
        // 표를 찾기 전에 멈춘 것은 실패가 아니다 — 실패 배너(원인 · 고칠 칸)는 '이 조건으로는 못 만든다'는 뜻이라 띄우지 않고, 멈췄다고만 알린다.
        // (멈춤을 누른 뒤 온 실패도 같다 — 풀이를 끝까지 하지 않은 답이라 원인이 아니다)
        if(!result.success&&(result.stopped||this.stopRequested)){this.toast(this.rdSched?'멈췄습니다 — 새 표를 찾기 전에 멈춰서, 보던 표 그대로입니다':'멈췄습니다 — 표를 찾기 전에 멈춰서 만들어진 표가 없습니다','info',8000);return}
        this.statusOk=result.success;this.statusMessage=result.message;this.genFailed=!result.success;
        this.generationReport=result.generation_report||null;
        this.wishReport=result.wish_report||null;
        this.offTeukgeun=result.off_teukgeun||[];this.managerCheck=result.manager_check||[];this.vReport=result.v_report||null;
        this.relaxBoosts=result.relax_boosts||{};
        this.fairnessOffsets=result.fairness_offsets||null;this.weekendOffsets=result.weekend_offsets||null;
        this.loadFairnessLedger&&this.loadFairnessLedger();
        // 13단계 진단이 짚은 셀 좌표 → 정밀분석과 동일한 '충돌 위치로 이동' 칩 표시
        if(!result.success&&((Array.isArray(result.anchored)&&result.anchored.length)||result.summary)){this.diagResult={anchored:result.anchored||[],summary:result.summary||''}}
        // 이번 만들기에서 처음 나온 표 — 더 찾은 표와 견준다 (결정 1-94). 손으로 고쳐도 바뀌지 않게 사본으로
        // 찾는 도중의 표를 보다가 손으로 고쳤거나 지난 번호를 보는 중이면, 끝난 표를 번호로 남긴 뒤 보던 표로 돌아간다 (첫 찾기 — 이어 찾기는 위에서 가른다)
        const back=(result.success&&!_cont&&!_readjust&&this.verLog.length&&(this.verPinned||(this._originalSchedule?this.getManualEditCount():0)>0))?this.verCur:null;
        if(back!=null)this._verKeepScreen();
        if(result.success&&!_cont&&!_readjust&&!this.genFirst)this.genFirst=JSON.parse(JSON.stringify({schedule:result.schedule||{},extended_schedule:result.extended_schedule||{},relaxed_cells:result.relaxed_cells||{},mip_gap_percent:result.mip_gap_percent??null,sec:this.generateElapsed||0}));
        this.pinnedConfirmed=!!(result.success&&result.pinned_confirmed);   // 엔진이 풀지 못해 받은 표를 그대로 확정했다 — 다시 맞추기는 이것을 '맞췄다'로 치지 않는다
        if(result.success){const oldRx=this.relaxedCells;this.schedule=result.schedule;this.extendedSchedule=result.extended_schedule;this.nurseScores=result.nurse_scores||{};this.nurseScoreDetails=result.nurse_score_details||{};this.mipGapPercent=result.mip_gap_percent!==undefined?result.mip_gap_percent:null;this.scheduleStopped=result.stopped===true;this.relaxedCells=_readjust?this._wishRelaxed(oldRx,result.relaxed_cells):(result.relaxed_cells||{});this.showReports=!!(Object.keys(this.relaxedCells).length||(this.offTeukgeun||[]).length||(this.managerCheck||[]).length||(this.vReport&&this.vReport.total));this.reportTab=Object.keys(this.relaxedCells).length?'relaxed':((this.managerCheck||[]).length?'warn':(this.vReport&&this.vReport.total?'v':'summary'));this.rdDoneAt=new Date();this.activeTab='schedule';this._autoSaveSchedule(null,_readjust?' · 다시 맞춘 표':'');   // 생성 성공 시 자동 저장 (같은 달 자동저장본 하나만). 다시 맞춘 표는 따로 — 만든 표의 자동저장본을 덮지 않는다
          if(result.stopped)this.statusMessage+='\n⏹ 중지 요청으로 탐색 종료 — 현재까지 찾은 최선의 해를 표시합니다.';
          // 완화된 셀 상세 메시지
          if(Object.keys(this.relaxedCells).length>0){
            // 원티드(사전입력)에는 사연이 있다 — 뒤집힌 셀은 메모(사유)와 함께, 메모 있는 셀을 먼저
            const details=[];let noted=0;
            for(const[nid,cells]of Object.entries(this.relaxedCells)){
              const nurse=this.nurses.find(n=>n.id===nid);
              const name=nurse?nurse.name:nid;
              for(const[dk,info]of Object.entries(cells)){
                const dateStr=dk.slice(5).replace('-','/');
                const note=this.cellNotes?.[nid]?.[dk]||'';
                if(note)noted++;
                details.push({note,line:`  ${name} ${dateStr}: ${info.original} → ${info.assigned}${note?'  📝 '+note:''}`});
              }
            }
            details.sort((a,b)=>(b.note?1:0)-(a.note?1:0));
            this.statusMessage+=`\n\n📌 원티드 미반영 ${details.length}건${noted?` — 그중 메모(사유) 있는 셀 ${noted}건`:''}. 절대 못 바꾸는 날은 사전입력에서 🔒 잠금하세요.\n`+details.map(d=>d.line).join('\n');
          }
          this.trackEdits();story=!_readjust;
          if(_readjust){this._verPush(result,null,true).kind='readjust'}   // 다시 맞춘 표도 번호로 남긴다 — 앞 번호들과 견줄 수 있게 (결정 1-120). 요청은 남기지 않는다(다른 문제)
          if(!_readjust){const v=this._verPush(result,payload,true);   // 화면에 넣은 표에 번호를 붙여 표 기록에 남긴다 (결정 1-95)
            if(back!=null&&v.n!==back){this.verShow(back);this.verSeen=Math.min(this.verSeen,v.n-1);quiet=true;
              this.rdToast={msg:`${v.n}번 표가 나왔습니다 — 보던 표는 그대로 두었습니다`,act:'보기',fn:()=>this.verShow(v.n)};clearTimeout(this._rdToastTimer)}}
          if(!_readjust){this.readjustPins={};this.readjustChanged={};this.readjustSummary=''}
          if(result.warning){this.statusMessage=result.warning+'\n\n'+this.statusMessage;this.statusOk=false}
          if(_readjust)this.contBase=null;else this._setContBase(payload,result);   // '이 표에서 더 찾기'가 이을 문제 — 멈춘 표·이어 찾은 표도 같다 (다시 맞춘 표는 다른 문제)
          if(_cont){this.statusMessage+=`\n\n🔁 이어 찾기로 더 좋은 표를 찾아 바꿔 저장했습니다${_cont.gap!=null&&this.mipGapPercent!=null?` (가장 좋은 답과 ${_cont.gap}% → ${this.mipGapPercent}% 차이)`:''}.`;
            const dc=this.rdDraftCmp;
            this.toast(`더 좋은 표를 찾아 바꿨습니다${_cont.gap!=null&&this.mipGapPercent!=null?` — 가장 좋은 답과 ${_cont.gap}% → ${this.mipGapPercent}% 차이`:''}${dc?` · 처음 표와 ${dc.cells}칸 다름`:''}`,'info',6000)}
          else if(!_readjust&&!this.stopRequested&&this._wantsContinue(result)){
            const fullMin=Math.max(1,Math.min(60,parseInt(this.generateTimeout)||20));
            this.statusMessage+=draft
              ? `\n\n⚡ 초안을 먼저 보였습니다 (가장 좋은 답과 ${result.mip_gap_percent}% 차이) — 이 표를 저장해 두고 ${this.genEndless?'멈출 때까지':fullMin+'분'} 더 찾습니다. 멈추면 지금 표를 씁니다.`
              : `\n\n🔁 가장 좋은 답과 ${result.mip_gap_percent}% 차이라 목표(${Math.round(this.mipGap*1000)/10}%)보다 큽니다 — 지금 표를 저장해 두고 이 표에서 한 번 더 찾습니다. 멈추면 지금 표를 씁니다.`;
            this.genDraftMore=draft;
            // 첫 요청을 그대로 다시 — 그동안 달·설정을 바꿨어도 같은 문제를 잇는다. 레이스면 이긴 엔진으로 (엔진마다 목적식이 달라 견줄 수 없다)
            const solver=payload.solver==='race'&&result.engine?(result.engine==='CP-SAT'?'cpsat':'highs'):payload.solver;
            next={...payload,...(draft?{time_limit:fullMin*60}:{}),solver,warm_start:result.extended_schedule||result.schedule,prev_bound:result.mip_dual_bound??null,
              prev_fingerprint:result.model_fingerprint||null,prev_objective:result.objective??null,
              _cont:{objective:result.objective??null,fingerprint:result.model_fingerprint||null,unit:result.score_unit||null,offset:result.score_offset||0,gap:result.mip_gap_percent,message:this.statusMessage,ok:this.statusOk}};
          }
          if(!_readjust){this._roundDone(true);if(!next)next=this._endlessNext(result);if(!next&&_cont)next=this._draftMoreNext(result)}}
        return true;
      }catch(e){if(_cont)this._contKeep(null,_cont);else{this.statusOk=false;this.genFailed=true;this.statusMessage='서버 오류: '+e.message}}
      finally{this.generating=false;this.continuing=false;this.stopRequested=false;if(this.generateTimer){clearInterval(this.generateTimer);this.generateTimer=null}if(this.sseSource){this.sseSource.close();this.sseSource=null}this.generateFinalElapsed=this.generateElapsed;
        if(next)setTimeout(()=>this.generate(next),0);
        else if((story||_cont)&&!quiet&&this.rdSched)this.rdStoryOpen()}   // 결과 요약은 다 끝난 뒤에 — 이어 찾기가 이어지면 그 끝에
    },
    // ── 이 표에서 더 찾기 (결정 1-69) — 끝난 표·멈춘 표에서 사람이 눌러 잇는다. 자동 이어 찾기와 같은 요청(앞 표·하한·지문)이라
    //    같은 문제에서 더 좋은 표가 나올 때만 바뀐다. 몇 번이고 다시 누를 수 있다. 시간은 누를 때의 '고급' 설정 ──
    contBase:null,   // {year, month, payload, objective, bound, fingerprint} — 마지막으로 만든 표의 문제. 저장본을 열면 없다(지문을 모른다)
    _setContBase(payload,r){
      const solver=payload.solver==='race'&&r.engine?(r.engine==='CP-SAT'?'cpsat':'highs'):payload.solver;
      this.contBase=(r&&r.success&&r.model_fingerprint&&r.objective!=null)
        ? {year:+payload.year,month:+payload.month,payload:{...payload,solver},objective:r.objective,bound:r.mip_dual_bound??null,fingerprint:r.model_fingerprint,unit:r.score_unit||null,offset:r.score_offset||0} : null;
    },
    // 더 좋은 표가 없었어도 같은 문제에서 하한이 올랐으면 다음에 이을 때 그 하한부터 (차이를 처음부터 다시 재지 않는다)
    _contBaseBound(r){
      const c=this.contBase;
      if(c&&r&&r.success&&r.mip_dual_bound!=null&&r.model_fingerprint===c.fingerprint)c.bound=r.mip_dual_bound;
    },
    // 지금 표에서 더 찾을 수 있는가 — 같은 문제여야 한다: 표를 만든 뒤 사전입력을 고쳤거나 칸을 손으로 고쳤으면 다시 만들기·다시 맞추기로
    get rdCanContinue(){
      const c=this.contBase;
      return !!c&&!this.generating&&this.rdSched&&c.year===+this.year&&c.month===+this.month&&!this.rdPreChanged&&!this.genFailed
        &&!(this._originalSchedule&&this.getManualEditCount()>0)&&!(this.mipGapPercent!=null&&this.mipGapPercent<=0.1);
    },
    rdContinue(){
      if(!this.rdCanContinue)return;
      this.genEndless=false;   // 사람이 누른 '더 찾기'는 한 번만 — 계속 찾기는 만들기에서 고른다
      return this.generate(this._contRequest(this.mipGap));
    },
    // 지금 표에서 잇는 요청 — 같은 문제(앞 요청 그대로)에 앞 표·하한·지문을 붙인다. 앞 찾기가 붙인 '이어 찾기' 줄은 떼어 안내가 쌓이지 않게
    _contRequest(mipGap){
      const c=this.contBase;
      return {...c.payload,time_limit:Math.max(1,Math.min(60,parseInt(this.generateTimeout)||20))*60,mip_gap:mipGap,
        warm_start:this.extendedSchedule&&Object.keys(this.extendedSchedule).length?this.extendedSchedule:this.schedule,
        prev_bound:c.bound,prev_fingerprint:c.fingerprint,prev_objective:c.objective,
        _cont:{objective:c.objective,fingerprint:c.fingerprint,unit:c.unit||null,offset:c.offset||0,gap:this.mipGapPercent,message:String(this.statusMessage||'').replace(/(\n\n🔁 이어 찾[^\n]*)+$/,''),ok:this.statusOk}};
    },
    // 멈출 때까지 계속 (결정 1-77) — 한 번 끝날 때마다 그 표에서 다시 잇는다. 멈추기를 눌렀거나, 가장 좋은 표(차이 0.1% 안)이거나,
    // 그 사이 칸을 손으로 고쳤으면 끝. 오차는 0 — 목표 오차 안에 든 표에서 다시 이으면 바로 끝나 버린다
    _endlessNext(r){
      if(!this.genEndless||this.stopRequested||!this.contBase||!r||!r.success||r.stopped)return null;
      if(this.mipGapPercent!=null&&this.mipGapPercent<=0.1)return null;
      if(this._originalSchedule&&this.getManualEditCount()>0)return null;
      return this._contRequest(0);
    },
    // 초안 뒤의 긴 찾기가 끝났는데도 차이가 목표보다 크면 한 번 더 — 초안 없이 만들 때의 '한 번 더 찾기'(1-50)와 같은 몫
    DRAFT_SEC:90, genDraftMore:false,
    _draftMoreNext(r){
      if(!this.genDraftMore||this.genEndless)return null;
      this.genDraftMore=false;
      if(this.stopRequested||!this.contBase||!r||!r.success||r.stopped)return null;
      if(this.mipGapPercent==null||this.mipGapPercent<=this.mipGap*100+1e-9)return null;
      if(this._originalSchedule&&this.getManualEditCount()>0)return null;
      return this._contRequest(this.mipGap);
    },
    _roundDone(improved){
      this.genRounds.push({n:this.genRound,gap:this.mipGapPercent,improved:!!improved,sec:this.generateElapsed});
    },
    // ── 이어 찾기 (결정 1-50) — 시간이 다 됐는데 차이가 목표(설정 mipGap)보다 크면 그 표에서 한 번 더 찾는다 ──
    // 실제 11월: 20분 8.8% → 같은 탐색을 60분까지 이으면 3.4%, 20분 표에서 다시 찾으면 41분에 1.9% (다시 찾는 쪽이 나았다)
    _wantsContinue(r){
      return !!r&&r.success&&!r.stopped&&!r.pinned_confirmed&&r.mip_gap_percent!=null&&r.mip_gap_percent>this.mipGap*100+1e-9;
    },
    // 더 좋은 표인가 — 서버가 같은 모델(지문)에서 감점이 낮은지 가려 단 improved (새로고침 복구도 같은 표시를 쓴다)
    _contBetter(r){
      return !!(r&&r.success&&r.improved);
    },
    // 앞 표를 그대로 둔다 — 같은 모델의 하한이 더 올랐으면 앞 표의 차이를 그만큼 줄여 보여 준다
    // 합쳐 푼 풀이(배점 + 큰 수 × 사전입력 지키기)의 목적값·하한에서 배점만의 차이(%) — 서버 score_view 와 같은 셈 (결정 1-106).
    // 하한이 같은 지키기 수준 안에 있지 않으면 말할 수 없다(null)
    _scoreGap(obj,bound,unit,offset){
      const s=obj+offset,b=bound+offset;
      return (b>s-unit/2&&b<=s+1e-6)?Math.round(Math.max(0,s-b)/Math.max(1,Math.abs(s))*10000)/100:null;
    },
    _contKeep(r,c,edited,ver){
      this.statusOk=c.ok;
      let g=c.gap;
      if(r&&r.success&&c.objective!=null&&r.mip_dual_bound!=null&&r.model_fingerprint&&r.model_fingerprint===c.fingerprint){
        g=c.unit?this._scoreGap(c.objective,r.mip_dual_bound,c.unit,c.offset||0):Math.round(Math.max(0,c.objective-r.mip_dual_bound)/Math.max(1,Math.abs(c.objective))*10000)/100;
      }
      if(!ver)this.mipGapPercent=g;   // 넣지 않은 새 표가 있으면 화면의 표와 그 차이는 그대로다
      this.statusMessage=c.message+(ver
        ? `\n\n🔁 더 좋은 표가 나와 표 기록 ${ver.n}번으로 남겼습니다 — ${edited?'손으로 고친 표':'보던 표'}는 그대로 두었습니다.`
        : edited
        ? `\n\n🔁 이어 찾는 동안 손으로 고친 칸이 있어 고친 표를 그대로 둡니다${r&&r.improved?' (이어 찾기에서 나온 표는 쓰지 않았습니다)':''}.`
        : r&&r.success
        ? `\n\n🔁 이어 찾기에서 더 좋은 표는 없었습니다 — 지금 표 그대로${g!=null?` (가장 좋은 답과 ${g}% 안쪽)`:''}.`
        : `\n\n🔁 이어 찾기를 끝내지 못해 지금 표를 그대로 둡니다.`);
    },
    // 생성 결과가 지금 화면(병동·달)의 것인가 — 서버가 결과에 profile_id·year·month 를 싣는다 (없는 값은 보지 않는다. 새로고침 복구 app.js 도 쓴다)
    _resultHere(r){
      return (r?.profile_id==null||r.profile_id===this.currentProfile)&&(r?.year==null||(+r.year===+this.year&&+r.month===+this.month));
    },
    // 화면에 넣지 않은 결과 — 같은 병동이면 만든 달의 자동저장본으로만 저장한다 (같은 달 자동저장본은 하나만 — 그 달 것을 바꾼다).
    // 이어 찾기가 앞 표보다 낫지 않으면 앞 표가 이미 저장돼 있다. 재조정은 화면의 고친 표에서 나온 것이라 그 달로 가서 다시
    _offscreenResult(r,ym,pid,readjust){
      if(pid!==this.currentProfile){this.toast('다른 병동에서 만들던 근무표라 열지 않았습니다.','warn',6000);return}
      const label=`${ym.year}년 ${ym.month}월 근무표`;
      if(readjust||!r?.success){this.toast(`${label}를 ${readjust?'다시 맞추는':'만드는'} 동안 보는 달이 바뀌어 화면에 넣지 않았습니다 — 그 달로 가서 다시 해 주세요.`,'warn',8000);return}
      if(r.continued&&!r.improved)return;
      this.toast(`${label}는 지금 보는 달이 달라 화면에 넣지 않고 그 달 자동저장본으로 저장합니다 — 저장한 근무표에서 열 수 있어요.`,'info',8000);
      this._autoSaveSchedule({year:+ym.year,month:+ym.month,schedule:r.schedule,nurse_scores:r.nurse_scores||{},nurse_score_details:r.nurse_score_details||{},relaxed_cells:r.relaxed_cells||{}});
    },
    // 재조정은 지금 표 전체를 사전입력으로 보내 서버 relaxed_cells 에 '따라 고친 칸'까지 온다 — 사람이 넣은 원티드를 못 지킨 칸만,
    // 원래 값도 원티드로 (앞 표에서 이미 못 지킨 칸도 남긴다). 예전엔 '되돌려서 잠금'이 솔버 값을 잠긴 원티드로 넣었다 (2026-10-21)
    _wishRelaxed(...srcs){
      const out={};
      for(const src of srcs)for(const[nid,cells]of Object.entries(src||{}))for(const dk of Object.keys(cells||{})){
        const w=this.prevSchedule?.[nid]?.[dk];
        if(w&&this.isPrevMatched(nid,new Date(dk+'T00:00:00'))==='changed')(out[nid]=out[nid]||{})[dk]={original:w,assigned:this.schedule[nid][dk]};
      }
      return out;
    },
    // 완화 카드 제목 — "원티드 미반영 N건 (메모 있는 셀 M건)"
    relaxedSummaryLabel(){
      let n=0,m=0;
      for(const[nid,cells]of Object.entries(this.relaxedCells||{})){
        for(const dk of Object.keys(cells)){n++;if(this.cellNotes?.[nid]?.[dk])m++}
      }
      return `📌 원티드 미반영 ${n}건`+(m?` (메모 있는 셀 ${m}건)`:'');
    },
    async stopGenerate(){
      if(this.stopRequested)return;this.stopRequested=true;
      if(this.generateTimer){clearInterval(this.generateTimer);this.generateTimer=null}
      if(this.sseSource){this.sseSource.close();this.sseSource=null}
      try{await fetch('/api/generate/stop',{method:'POST'})}catch(e){}
    },

    // ── 실시간 생성 가능성 신호등 (사전입력 편집 → 디바운스 프로브) ─────────
    _queueFeasibility(){
      clearTimeout(this._feasTimer);
      this._feasTimer=setTimeout(()=>this._runFeasibility(),1200);
    },
    async _runFeasibility(){
      if(!this.nurses.length)return;
      if(this.generating){this._queueFeasibility();return} // 생성 솔버에 CPU 양보
      const seq=++this._feasSeq;
      this.feas={...(this.feas||{}),checking:true};
      try{
        const res=await this.api('POST','/api/feasibility',this._diagPayload());
        if(seq!==this._feasSeq)return;                     // 이후 편집 발생 — 낡은 응답 폐기
        if(res.status==='busy'){this._queueFeasibility();return}
        this.feas={...res,checking:false};
      }catch(e){if(seq===this._feasSeq)this.feas={status:'unknown',conflicts:[],checking:false}}
    },
    fmtEta(sec){if(!sec)return'';return sec<90?`약 ${sec}초`:`약 ${Math.round(sec/60)}분`},

    // ── 정밀 충돌 분석 (CP-SAT assumptions) ───────────────────
    _diagPayload(){return{year:this.year,month:this.month,nurses:this.nurses,requirements:this.requirements,rules:this.rules,prev_schedule:Object.keys(this.prevSchedule).length?this.prevSchedule:null,locked_cells:Object.keys(this.lockedCells).length?this.lockedCells:null,per_day_requirements:Object.keys(this.prevDayReqs).length?this.prevDayReqs:null,holidays:this.holidays,shifts:this.shifts,prev_month_nights:Object.keys(this.prevMonthNights).length?this.prevMonthNights:null,unlimited_v:this.unlimitedV}},   // 'V 무제한'은 엄격 판정 자체를 바꾼다 — 빠져 만들 수 있는 표를 '만들 수 없음'이라 했다 (리뷰 2026-10-21)
    async diagnoseConflicts(){
      if(this.diagnosing)return;
      this.diagnosing=true; this.diagResult=null; this.diagOpen=true;   // 결과는 큰 창으로 — 서랍(높이 200px)에서는 몇 줄밖에 안 보였다
      // 완화를 켜고 만들다 실패했으면 완화로도 바뀌지 않는 칸만 두고 따진다 — 사전입력 전부로 따지면 완화가 풀어 줄 충돌까지 나와 진짜 막힌 곳이 묻힌다
      this.diagRelax=!!(this.allowPreRelax&&this.genFailed);
      try{
        const res=await this.api('POST','/api/diagnose',this.diagRelax?{...this._diagPayload(),prev_schedule:this._relaxHardPrev()}:this._diagPayload());
        if(res&&res.message){
          this.diagResult=res;
          this.statusMessage=this.statusMessage+'\n\n━━ 정밀 충돌 분석 (CP-SAT) ━━\n'+res.message;
        } else this.diagOpen=false;
      }catch(e){this.diagOpen=false;this.toast('충돌 분석 실패','error');}
      finally{this.diagnosing=false;}
    },
    // 완화를 켜도 바뀌지 않는 사전입력 칸 — 잠근 칸 · 주휴(주휴 이동을 안 켰으면) · 지난달 근무표의 칸(지난달 날짜 + 그 표의 마지막 주) (엔진의 완화와 같은 기준)
    diagRelax:false,
    _relaxHardPrev(){
      const first=`${this.year}-${String(this.month).padStart(2,'0')}-01`, out={};
      for(const [nid,row] of Object.entries(this.prevSchedule||{})) for(const [dk,v] of Object.entries(row||{}))
        if(dk<first || this.isCarryDay(new Date(dk+'T00:00:00')) || this.lockedCells?.[nid]?.[dk] || (v==='주'&&!this.allowJuhuRelax)) (out[nid]=out[nid]||{})[dk]=v;
      return out;
    },
    // 왜 안 되는지 창에 그릴 묶음 — 따로 풀어야 하는 막힌 곳마다 한 묶음, 줄마다 갈 칸(있으면)을 붙인다
    diagGroups(){
      const r=this.diagResult||{}, by=new Map((r.anchored||[]).map(a=>[a.label,a]));
      const sets=(r.muses&&r.muses.length)?r.muses:((r.conflicts&&r.conflicts.length)?[r.conflicts]:[]);
      return sets.map(m=>m.map(l=>by.get(l)||{label:l,nurse_id:null,date:null}));
    },
    async suggestFix(){
      if(this.fixing)return;
      this.fixing=true; this.fixResult=null;
      try{
        const res=await this.api('POST','/api/suggest-fix',this._diagPayload());
        if(res){
          this.fixResult=res;
          this.toast(res.fixable?'자동 수정 처방을 계산했습니다':'처방 계산 실패 — 정밀 분석 참고',res.fixable?'success':'error',3800);
        }
      }catch(e){this.toast('자동 수정 처방 실패','error');}
      finally{this.fixing=false;}
    },
    jumpToPreCell(nid,iso){
      // 지금 화면 주기에 있는 날(1일 앞 지난달 칸·끝 주)이면 달을 바꾸지 않는다 — 바꾸면 되돌리기·신호등이 그 달로 넘어갔다 (리뷰 2026-10-21)
      if(iso&&!(this.scheduleDays||[]).some(d=>this.dayKey(d)===iso)){const p=String(iso).split('-').map(Number);if(p[0]&&p[1]){this.year=p[0];this.month=p[1];}}
      this.activeTab='preinput';
      this.$nextTick(()=>setTimeout(()=>{
        let el=(nid&&iso)?document.querySelector(`[data-cell="${nid}|${iso}"]`):null;
        if(!el&&iso)el=document.querySelector(`[data-cell$="|${iso}"]`);
        // 날짜 없는 앵커(연속야간·V한도 등 간호사 단위)는 해당 행 첫 셀로 폴백
        if(!el&&nid)el=document.querySelector(`[data-cell^="${nid}|"]`);
        if(el){el.scrollIntoView({behavior:'smooth',block:'center',inline:'center'});el.classList.add('g-jump-flash');setTimeout(()=>el.classList.remove('g-jump-flash'),2400);}
        else this.toast('해당 셀이 현재 주기 화면에 없습니다','info',3000);
      },140));
    },
    applyFix(){
      const r=this.fixResult; if(!r)return;
      const rms=r.removals||[]; const sfs=(r.shortfalls||[]).filter(s=>s.kind==='staff');
      if(!rms.length&&!sfs.length){this.toast('적용할 수정이 없습니다','info');return;}
      // 휴무(OFF·연차류 = 간호사 개인의 시간) 제거가 포함되면 명시적 확인 — 무심코 적용 금지
      const timeoffRms=rms.filter(rm=>rm.is_timeoff);
      if(timeoffRms.length){
        const detail=timeoffRms.slice(0,8).map(rm=>`• ${rm.nurse} ${rm.date} '${rm.pre}'`).join('\n');
        const more=timeoffRms.length>8?`\n… 외 ${timeoffRms.length-8}건`:'';
        if(!confirm(`⚠ 이 처방은 간호사의 휴무 ${timeoffRms.length}건을 제거합니다.\n휴무(OFF·연차 등)는 간호사 개인의 시간(휴식·여행·성취·결혼 등)입니다 — 가능하면 인원 추가나 수요 감축을 먼저 검토하세요.\n\n${detail}${more}\n\n그래도 휴무를 제거하고 적용하시겠습니까?`)) return;
      }
      this._pushUndo();
      let rn=0;
      const first=`${this.year}-${String(this.month).padStart(2,'0')}-01`;
      for(const rm of rms){
        if(rm.date_iso&&rm.date_iso<first)continue;   // 지난달 칸은 기록 — 처방이 내도 지우지 않는다 (서버도 고정한다)
        if(rm.nurse_id&&rm.date_iso&&this.prevSchedule[rm.nurse_id]&&this.prevSchedule[rm.nurse_id][rm.date_iso]!==undefined){
          delete this.prevSchedule[rm.nurse_id][rm.date_iso]; rn++;
          if(!Object.keys(this.prevSchedule[rm.nurse_id]).length)delete this.prevSchedule[rm.nurse_id];
        }
      }
      let sn=0;
      for(const s of sfs){
        const d=new Date(s.date+'T00:00:00'); if(isNaN(d))continue;
        const cur=this.getPrevDayReq(d,s.code); const base=this.getDefaultDayReq(d,s.code);
        const curVal=(cur!==null&&cur!==undefined)?cur:base;
        this.setPrevDayReq(d,s.code,Math.max(0,curVal-(s.amount||0))); sn++;
      }
      if(this._checkViolations)this._checkViolations();
      const _lv=timeoffRms.length?`⚠ 휴무 ${timeoffRms.length}건 포함 · `:'';
      this.toast(`처방 적용 — ${_lv}사전입력 ${rn}건 제거, 수요 ${sn}건 감축 (Ctrl+Z 취소)`,'success',4500);
      this.rdUndoToast&&this.rdUndoToast(`수정안을 적용했습니다 — 사전입력 ${rn}칸을 빼고 필요 인원 ${sn}건을 줄였어요.`);
      this.fixResult=null; this.activeTab='preinput';
    },

  };
};
