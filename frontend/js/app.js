function app() {
  const _app = {
    // ── 상태 ──────────────────────────────────────────────────
    tabs: [
      {id:'settings', label:'설정'},
      {id:'preinput', label:'사전입력'},
      {id:'analysis', label:'분석'},
      {id:'schedule', label:'근무표'},
      {id:'saved',    label:'저장'},
    ],
    activeTab: 'settings',
    fontSize: parseInt(localStorage.getItem('fontPx'))||14,   // 옛 키 'fontSize'(기본 18px 시절 값)는 읽지 않는다
    year:  new Date().getMonth()===11 ? new Date().getFullYear()+1 : new Date().getFullYear(),
    month: (new Date().getMonth()+1)%12+1,
    nurses: [],
    requirements: {
      mon:{DC:1,D:2,EC:1,E:2,NC:1,N:2},tue:{DC:1,D:2,EC:1,E:2,NC:1,N:2},
      wed:{DC:1,D:2,EC:1,E:2,NC:1,N:2},thu:{DC:1,D:2,EC:1,E:2,NC:1,N:2},
      fri:{DC:1,D:2,EC:1,E:2,NC:1,N:2},sat:{DC:1,D:1,EC:1,E:1,NC:1,N:1},
      sun:{DC:1,D:1,EC:1,E:1,NC:1,N:1},
    },
    rules: {
      weeklyOff:true, noNOD:true,
      maxConsecutiveWork:true, maxConsecutiveWorkDays:5,
      // 파트장 확인 하에 쓰는 마지막 수단 (제1원칙 13) — 연속 근무 한도+1 · E→D1 · 중→D
      longRunLastResort:true, rareTransitionLastResort:true,
      maxConsecutiveNight:true, maxConsecutiveNightDays:3,
      restAfterNight:true, restAfterNightDays:2, restAfterNightMinConsec:2,
      maxOneOff:false, maxOneOffCount:3,   // 한 사람의 1오프 한도 (결정 1-98) — 기본은 끔
      minRest:true, minRestHours:11,   // 보탠 근무가 낀 전환의 최소 휴식 시간 (결정 1-92)
      maxNightPerMonth:true, maxNightPerMonthCount:6,
      maxNightTwoMonth:false, maxNightTwoMonthCount:10,   // 합산 11회부터 수면오프 (결정 1-99)
      autoMenstrualLeave:true, maxVPerMonth:1,
      preBonusLeave:5000, preBonusOff:3000, preBonusWork:500, preBonusRest:300,
      // 병원 휴일 (매년) — 공휴일 채우기가 법정공휴일과 함께 넣는다 (misc-features.js _hospitalHolidays)
      hospitalHolidays:[{md:'05-01',name:'근로자의 날'},{md:'05-09',name:'의료원 설립일'},{md:'07-17',name:'제헌절'},{md:'07-21',name:'노조 설립일'}],
    },
    schedule:{}, extendedSchedule:{},
    generating:false, continuing:false,
    generateStartTime:null, generateElapsed:0, generateFinalElapsed:0,
    generateTimer:null, sseSource:null, solverLogs:[], showLogPanel:false,
    solveProgress:{gap_percent:null,nodes:0,has_solution:false,is_running:false},
    stopRequested:false, mipGap:0.02, generateTimeout:20, allowPreRelax:false, allowJuhuRelax:false, juhuBlockLock:true, unlimitedV:false, relaxedCells:{},
    generationReport:null, showGenReport:false, wishReport:null, showWishReport:false,
    offTeukgeun:[], showOffTeukgeun:false,   // 오프특근(휴무 부족으로 OF 반납) 발생 목록
    managerCheck:[],   // 파트장 확인 필요 — 마지막 수단(6일 연속·E→D1·중→D)으로 놓인 곳 (서버 manager_check)
    relaxBoosts:{},   // 완화 이력 보정 배수 {nid: ×} — 지난달 원티드가 뒤집힌 사람 (서버 산출)
    fairnessOffsets:null, weekendOffsets:null, showFairness:false,   // ⚖ 공정성 — 이번 생성에 주입된 원장 오프셋(서버 산출, M6 P3②). 요약 표에 흡수됨
    showGenAdvanced:false,   // ⚙ 고급 생성 옵션 패널 (오차·시간·솔버·주휴 무시·완화 설정·배점 조절) — M7-B
    showReports:false,       // 📋 리포트 서랍 (표 아래) — 원티드 미반영·오프특근이 있으면 생성 직후 자동으로 열림 — M7-A
    showSavedDrawer:false,   // 📂 저장된 근무표 서랍 (옛 저장 탭) — M7-D
    vReport:null,            // 🧾 연차(V) 자동 배정 설명 (서버 _v_report, 제1원칙 8 · M6 P4)
    mobileToolsOpen:false,   // 📱 폰에서 사전입력 편집 도구(툴바·범례) 펼침 — 기본은 보기 전용 (M7-E)
    staffingAlerts:null, fairnessLedger3m:null,
    solver:'cpsat', diagnosing:false, fixing:false, diagResult:null, diagOpen:false, fixResult:null,
    tableFullscreen:false,
    mipGapPercent:null, scheduleStopped:false, estimatedSeconds:0,
    statusMessage:'', statusOk:true, savedSchedules:[],
    darkMode: localStorage.getItem('darkMode')==='true',
    weekdayLabels:{mon:'월',tue:'화',wed:'수',thu:'목',fri:'금',sat:'토',sun:'일'},
    // workShifts removed (use allWorkShifts computed instead)
    shifts:[], shiftMgmtOpen:false, scoringRuleOpen:false,
    shiftModal:{open:false,isNew:true,data:{}},
    scoringRules:[], scoringMgmtOpen:false,
    scoringModal:{open:false,isNew:true,data:{}},
    prevSchedule:{}, prevDayReqs:{}, prevMonthNights:{},
    nurseScores:{}, nurseScoreDetails:{},
    scoreDetailModal:{open:false,nurseName:'',rows:[],total:0},
    holidays:[],
    prevSaves:[], prevSavePanel:false, prevSaveName:'',
    nurseModal:{open:false,isNew:true,data:{pregnancy:{early:{},late:{}}}},   // pregnancy 골격은 x-model 바인딩이 로드 시 null 참조하지 않게
    shiftEdit:{open:false,nurse:null,day:null,dateLabel:'',mode:'schedule'},
    _logSeq:0,
    analysisResult:null, juhuRecommendation:null, analysisRunning:false,
    // ── 사전입력 향상 기능 ──
    _undoStack:[], _redoStack:[], _maxUndo:40,
    _autoSaveTimer:null,
    prevViolations:[], _violationSet:new Set(),
    prevPinNotes:[], _pinNoteSet:new Set(),   // 규칙과 다르지만 확정으로 수용되는 항목 (사실-클램프)
    feas:null, _feasSeq:0, _feasTimer:null, // 실시간 생성 가능성 신호등 (/api/feasibility)
    _dragStart:null, _dragCells:[], _isDragging:false,
    _sel:null, _dragRows:false, _dragMoved:false, _rowSelHinted:false, _schedUndo:[], _schedRedo:[],   // 표 칸 선택 (drag-select.js)
    lockedCells:{}, // nurseId → {dateKey: true}
    cellNotes:{},   // nurseId → {dateKey: 'text'}
    notWanted:{},   // nurseId → {dateKey: 그때의 사전입력 값} — 원티드가 아닌 사전입력(번표를 짜는 사람이 넣은 칸). 원티드 색·원티드 수에서 뺀다 (결정 1-84)
    showNotes:localStorage.getItem('showNotes')!=='false', noteEdit:{open:false,nurseId:'',dk:'',text:''}, _noteUndone:false,
    presetPanel:false,
    copySource:null, // nurseId
    juhuOptionModal:{open:false,nurse:null,day:null},

    // ── 프로필 시스템 ──
    profileScreen:true,   // 프로필 선택 화면 표시 여부
    profiles:[],
    currentProfile:null,
    hasMasterPassword:false,
    appVersion:'v4.1.0',

    // ── Stepper (Phase 3 — Clinical Paper appbar) ──
    get stepperDone(){
      const sched = this.schedule && Object.keys(this.schedule).length>0;
      return {
        settings: (this.nurses||[]).length > 0,
        preinput: this.countPrevEntries() > 0,
        analysis: !!this.analysisResult,
        schedule: sched,
        saved: false,
      };
    },
    get stepperSummary(){
      const nurseN = (this.nurses||[]).length;
      const prevN = this.countPrevEntries(true);   // 분모(rdCells)와 같은 칸
      const totalCells = this.rdCells;   // 신규는 트레이닝 날만 뺀다 (달 중간에 독립하면 그 뒤는 센다)
      const warns = (this.scheduleWarnings||[]).length;
      const sched = this.schedule && Object.keys(this.schedule).length>0;
      const savedN = (this.savedList||[]).length;
      return {
        settings: nurseN ? `${nurseN}명 · 규칙` : '명부 · 규칙',
        preinput: totalCells ? `${prevN} / ${totalCells} 셀` : '주휴 · 연차 입력',
        analysis: this.analysisResult ? (warns ? `경고 ${warns}건` : '인원 분석 완료') : '인원 과부족',
        schedule: this.generating ? 'solving…' :
                  (sched ? (this.mipGapPercent!=null ? `gap ${this.mipGapPercent.toFixed(1)}%` : '생성 완료')
                         : '생성 전'),
        saved: savedN ? `${savedN}건 저장됨` : '엑셀 · 인쇄',   // 저장 탭은 근무표 탭 서랍이 됐지만 요약은 남긴다
      };
    },

    profileCreateModal:{open:false,id:'',name:'',password:'',passwordConfirm:''},
    profilePasswordInput:'',
    profileMasterInput:'',
    profileError:'',
    profileDeleteConfirm:null,
    profileChangePwModal:{open:false,id:'',oldPw:'',newPw:'',newPwConfirm:''},

    // ── 개발자 모드 ──
    developerMode:false,
    _devModeUnlocked:localStorage.getItem('devMode')==='true',
    _versionClickTimestamps:[],
    devSettingsOpen:false,
    devMasterPw:'',
    devMasterPwConfirm:'',
    devDbInfo:null, // DB 경로/크기

    // ── UX 개선 ──
    showPreBonusSettings:false,     // 사전입력 완화 차등 보너스 설정 패널
    showPrevHint:false,             // #3 이전달 이월 힌트
    generatePhase:'',               // #12 진행단계 ('building'|'solving'|'extracting'|'done')
    showAnalysisPanel:false,         // 사전입력 내 분석 패널
    analysisWarnings:[],            // #7 분석 경고 요약
    resetConfirmStep:0,             // #14 초기화 2단계

    // ── computed ──────────────────────────────────────────────
    get traineeShifts(){
      // /D, /E, /N, /주, /OF, /D1 + 여성이면 /생
      const base=['/D','/E','/N','/주','/OF','/D1'];
      if(this.shiftEdit.nurse?.gender==='female')base.push('/생');
      return base;
    },
    get presets(){
      return [
        {name:'주말 OFF',desc:'토/일을 OF로 설정',apply:(nid)=>{
          this._pushUndo();
          for(const d of this.scheduleDays){if(d.getDay()===0||d.getDay()===6){if(!this.prevSchedule[nid])this.prevSchedule[nid]={};this.prevSchedule[nid][this.dayKey(d)]='OF'}}
          this._checkViolations();
        }},
        {name:'주휴 자동',desc:'주휴 4주 순환 배분',apply:(nid)=>{
          const nurse=this.nurses.find(n=>n.id===nid);
          if(nurse){
            const firstSat=this.scheduleDays.find(d=>d.getDay()===6);
            if(firstSat)this.autoFillJuhu(nurse,firstSat);
          }
        }},
        {name:'야간전담',desc:'모든 근무일을 N으로',apply:(nid)=>{
          this._pushUndo();
          for(const d of this.scheduleDays){
            const dk=this.dayKey(d);
            const existing=(this.prevSchedule[nid]||{})[dk];
            if(!existing||existing===''){if(!this.prevSchedule[nid])this.prevSchedule[nid]={};this.prevSchedule[nid][dk]='N'}
          }
          this._checkViolations();
        }},
        {name:'전체 초기화',desc:'이 간호사의 사전입력 삭제',apply:(nid)=>{
          this._pushUndo();
          const keys=this._cycleDateKeys();
          if(this.prevSchedule[nid]){for(const k of keys)delete this.prevSchedule[nid][k]}
          this._checkViolations();
        }},
      ];
    },
    get nurseSummaryData(){
      if(!this.schedule||!Object.keys(this.schedule).length)return[];
      const dayCodes=this.shifts.filter(s=>s.period==='day').map(s=>s.code);
      const eveCodes=this.shifts.filter(s=>s.period==='evening').map(s=>s.code);
      const nightCodes=this.shifts.filter(s=>s.period==='night').map(s=>s.code);
      const restCodes=this.shifts.filter(s=>s.period==='rest').map(s=>s.code);
      const leaveCodes=this.shifts.filter(s=>s.period==='leave').map(s=>s.code);
      const days=this.scheduleDays.filter(d=>!this.isOverflow(d));
      const offCodes=[...restCodes,...leaveCodes];
      // 주말·공휴일 근무는 엔진·원장·공정성 카드와 같게 모든 근무 시간대로 센다 — D/E/N 만 세면 D1·중간번·병동이 보탠 근무가 빠진다 (2026-11-23)
      const allWork=this.shifts.filter(s=>['day','day1','evening','middle','night'].includes(s.period)).map(s=>s.code);
      const fc=this.fairnessCard;const fmap={};if(fc)for(const r of fc.rows)fmap[r.id]=r;
      const fair=fc?{maxN:fc.maxN,minN:fc.minN,rangeN:fc.rangeN,maxW:fc.maxW,minW:fc.minW,rangeW:fc.rangeW}:null;
      return this.nurses.map(nurse=>{
        const nid=nurse.id;
        const sc=this.schedule[nid]||{};
        let d=0,e=0,n=0,rest=0,leave=0,weekendWork=0,wh=0;
        // 휴무의 질 — 고립 휴무(양옆이 근무인 하루짜리)와 최장 연속 휴무.
        // OF 개수가 같아도 쪼개진 휴무와 이틀 연속은 체감이 다르다.
        let isolatedOff=0,maxOffRun=0,offRun=0;
        const seq=days.map(day=>sc[this.dayKey(day)]||'');
        for(let i=0;i<days.length;i++){
          const day=days[i];const val=seq[i];if(!val)continue;
          if(dayCodes.includes(val))d++;
          else if(eveCodes.includes(val))e++;
          else if(nightCodes.includes(val))n++;
          else if(restCodes.includes(val))rest++;
          else if(leaveCodes.includes(val))leave++;
          const isWk=(day.getDay()===0||day.getDay()===6),isHol=this.holidays.includes(this.dayKey(day)),work=allWork.includes(val);
          if(isWk&&work)weekendWork++;
          if((isWk||isHol)&&work)wh++;   // 주말 ∪ 공휴일 (원장 weekend_holiday 와 같은 정의)
          if(offCodes.includes(val)){
            offRun++;maxOffRun=Math.max(maxOffRun,offRun);
            const prevOff=i>0&&offCodes.includes(seq[i-1]);
            const nextOff=i<days.length-1&&offCodes.includes(seq[i+1]);
            if(!prevOff&&!nextOff&&i>0&&i<days.length-1&&seq[i-1]&&seq[i+1])isolatedOff++;
          }else offRun=0;
        }
        const cum=this.fairnessLedger3m?.[nid];
        const fr=fmap[nid];   // ⚖ 공정성(누적 3M + 당월, 대상 외 ※) — 옛 공정성 카드를 요약 표에 흡수 (M7-A)
        return{id:nid,name:nurse.name,group:nurse.group,d,e,n,rest,leave,weekendWork,wh,total:d+e+n,
               isolatedOff,maxOffRun,
               cumNights:fr?fr.cumNights:(cum?cum.nights:0),cumWeekends:cum?cum.weekends:null,cumWh:fr?fr.cumWh:0,
               totalNights:fr?fr.totalNights:n,totalWh:fr?fr.totalWh:wh,exclN:fr?fr.exclN:false,exclW:fr?fr.exclW:false,fair,
               score:this.nurseScores[nid]??0};
      });
    },
    // 📋 리포트 서랍 요약 — 표 아래 서랍에 무엇이 몇 건 있는지 한 줄 (M7-A)
    get reportsSummary(){
      const p=[];
      const rx=Object.keys(this.relaxedCells||{}).reduce((a,k)=>a+Object.keys(this.relaxedCells[k]||{}).length,0);
      if(rx)p.push(`원티드 미반영 ${rx}`);
      if((this.offTeukgeun||[]).length)p.push(`오프특근 ${this.offTeukgeun.length}`);
      if(this.vReport&&this.vReport.total)p.push(`V 설명 ${this.vReport.total}`);
      const w=(this.scheduleWarnings||[]).length;if(w)p.push(`주의 ${w}`);
      if(this.wishReport)p.push(`위시 ${this.wishReport.total_granted}/${this.wishReport.total_requested}`);
      if(this.generationReport)p.push('생성 리포트');
      if((this.solverLogs||[]).length)p.push('로그');
      return p.join(' · ');
    },
    get filteredNurses(){
      if(this.groupFilter==='all')return this.nurses;
      // 'g:<id>' = 그룹(겹쳐 속함), 그 밖은 팀(nurse.group)
      if(this.groupFilter.startsWith('g:')){const g=this.nurseGroupList.find(x=>'g:'+x.id===this.groupFilter);return g?this.groupMembersOf(g):this.nurses}
      return this.nurses.filter(n=>n.group===this.groupFilter);
    },
    get nurseGroups(){
      const groups=[...new Set(this.nurses.map(n=>n.group).filter(Boolean))];
      return groups.sort();
    },
    get nurseGroupChoices(){
      let history=[];
      try{const raw=localStorage.getItem('nurseGroupHistory');if(raw)history=JSON.parse(raw)||[]}catch(e){}
      const merged=[...new Set([...this.nurseGroups,...history,'A','B','C'])].filter(Boolean);
      return merged.sort();
    },
    get scheduleWarnings(){
      if(!this.schedule||!Object.keys(this.schedule).length)return[];
      const warns=[];
      const allDays=this.scheduleDays;   // 앞뒤 달 칸까지 센다 — 달을 넘는 연속도 엔진과 같게 (manager_check)
      const firstKey=`${this.year}-${String(this.month).padStart(2,'0')}-01`;
      const byPeriod=p=>new Set(this.shifts.filter(s=>s.period===p).map(s=>s.code));
      const nightCodes=this.shifts.filter(s=>s.period==='night').map(s=>s.code);
      const workCodes=this.shifts.filter(s=>['day','day1','evening','middle','night'].includes(s.period)).map(s=>s.code);
      const evening=byPeriod('evening'),middle=byPeriod('middle'),dayD=byPeriod('day'),day1=byPeriod('day1');
      const r=this.rules||{};
      const holSet=new Set(this.holidays||[]);
      const md=d=>`${d.getMonth()+1}/${d.getDate()}`;
      // 연속 근무 한도 — 한도+1 은 '파트장 확인 필요'(마지막 수단, 제1원칙 13), 그 위는 손으로 고친 뒤에만 생긴다
      // 규칙을 끄면 한도가 없다(엔진과 같다) — 예전엔 꺼도 5일 · 7회로 경고했다 (결정 1-116)
      const num=(v,d)=>(v===null||v===undefined||v===''||!Number.isFinite(+v))?d:+v;
      const consecLimit=r.maxConsecutiveWork?num(r.maxConsecutiveWorkDays,5):Infinity;
      const softRun=!!r.maxConsecutiveWork&&r.longRunLastResort!==false;
      const softTr=r.rareTransitionLastResort!==false;
      // 사전입력으로 정해 둔 칸(그대로 지켜진 것)만으로 된 연속·전환은 사람이 넣은 사실 — 엔진도 manager_check 에서 뺀다.
      // 원티드 D/E·N제외 칸은 확정이 아니라 엔진이 고른 것이라 세지 않는다.
      const kept=(nid,day)=>{const p=this.prevSchedule?.[nid]?.[this.dayKey(day)];return !!p&&!this.isFlexWish(p)&&this.isPrevMatched(nid,day)==='match'};

      for(const nurse of this.nurses){
        const nid=nurse.id;
        const sched=this.schedule[nid]||{};
        // 신규의 트레이닝 날('/E' = 프리셉터와 E)도 그날 일한 것 — 독립한 첫날들과 이어 센다 (엔진 manager_check 와 같게).
        // 트레이닝 날 안에서 끝나는 연속·전환은 프리셉터 쪽 일이라 세지 않는다
        const tLast=this.traineeLastKey(nurse);
        const fromKey=tLast&&tLast>=firstKey?tLast+'~':firstKey;   // 'YYYY-MM-DD~' > 그 날 (그 다음 날부터)
        const pid=nurse.preceptor_id;
        const at=day=>{const v=sched[this.dayKey(day)];return v&&v.startsWith('/')?v.slice(1):v};
        const keptT=day=>{   // 트레이닝 날의 '/' 칸·빈 칸 = 프리셉터 칸 — 프리셉터가 넣은 그대로면 사실 (엔진 kept 와 같게)
          const dk=this.dayKey(day),own=this.prevSchedule?.[nid]?.[dk];
          if(!tLast||dk>tLast||(own&&!own.startsWith('/')))return kept(nid,day);
          return !!pid&&kept(pid,day);
        };
        let run=[];
        const flush=()=>{
          if(run.length>consecLimit&&this.dayKey(run[run.length-1])>=fromKey&&!run.every(d=>keptT(d))){
            const k=run.filter(d=>d.getDay()===0||d.getDay()===6||holSet.has(this.dayKey(d))).length;
            const span=`${md(run[0])}~${md(run[run.length-1])}`;
            if(softRun&&run.length===consecLimit+1)
              warns.push({type:'check',nurse:nurse.name,msg:`${span} 연속 ${run.length}일 근무${k?` (주말·공휴일 ${k}일 포함)`:''} — 파트장 확인 필요`});
            else warns.push({type:'warn',nurse:nurse.name,msg:`${span} 연속 ${run.length}일 근무 (한도 ${consecLimit}일)`});
          }
          run=[];
        };
        for(const day of allDays){
          const val=at(day);
          if(val&&workCodes.includes(val))run.push(day);else flush();
        }
        flush();
        // E→D1 · 중→D — 번표가 정 안 나올 때만 쓰는 전환 (파트장 확인)
        for(let i=0;i+1<allDays.length;i++){
          const k2=this.dayKey(allDays[i+1]);if(k2<fromKey)continue;
          const c1=at(allDays[i]),c2=at(allDays[i+1]);
          const rule=evening.has(c1)&&day1.has(c2)?'E→D1':(middle.has(c1)&&dayD.has(c2)?'중→D':null);
          // 끄면 표의 위반 표시(checkScheduleViolations)가 맡는다
          if(rule&&softTr&&!(keptT(allDays[i])&&keptT(allDays[i+1])))warns.push({type:'check',nurse:nurse.name,msg:`${md(allDays[i])} ${c1} → ${md(allDays[i+1])} ${c2} (${rule}) — 파트장 확인 필요`});
        }

        // 야간 — 월 한도를 넘긴 것만. 야간전담(나이트킵) 달은 14회가 정상이라 제외
        const mk=`${this.year}-${String(this.month).padStart(2,'0')}`;
        const nm=nurse.night_months||{};
        const nightKeep=Object.keys(nm).length?!!nm[mk]:!!nurse.is_night_shift;
        // 그 달 칸만 — 결과 표엔 끝에 붙은 다음 달 며칠·1일 앞 지난달 칸도 들어 있다 (엔진 _c_max_night_per_month 와 같게)
        const nCount=Object.entries(sched).filter(([k,v])=>k.startsWith(mk)&&nightCodes.includes(v)).length;
        const nightLimit=r.maxNightPerMonth?num(r.maxNightPerMonthCount,6):Infinity;
        if(!nightKeep&&nCount>nightLimit)warns.push({type:'warn',nurse:nurse.name,msg:`야간 ${nCount}회 (월 한도 ${nightLimit}회)`});
        // 주말 근무 횟수 경고는 뺐다 — 정상 근무표에서도 병동 절반에게 매달 뜨던 통계라
        // 요약 표의 '주말·공휴일' 열과 누적 합(편차 색)으로 옮겼다 (M7-C)
      }
      warns.push(...this.groupWarnings());   // 그룹 — 한 근무 최대·최소 n명
      // 파트장 확인 항목을 위로
      return warns.filter(w=>w.type==='check').concat(warns.filter(w=>w.type!=='check'));
    },
    get fairnessData(){
      if(!this.schedule||!Object.keys(this.schedule).length)return null;
      const nightCodes=this.shifts.filter(s=>s.period==='night').map(s=>s.code);
      const workCodes=this.shifts.filter(s=>['day','day1','evening','middle','night'].includes(s.period)).map(s=>s.code);
      const days=this.scheduleDays.filter(d=>!this.isOverflow(d));
      const stats=this.nurses.map(nurse=>{
        const nid=nurse.id;
        let nights=0,weekends=0,holidays=0,wh=0;
        for(const day of days){
          const dk=this.dayKey(day);
          const val=this.schedule[nid]?.[dk];if(!val)continue;
          if(nightCodes.includes(val))nights++;
          const isWk=(day.getDay()===0||day.getDay()===6),isHol=this.holidays.includes(dk),work=workCodes.includes(val);
          if(isWk&&work)weekends++;
          if(isHol&&work)holidays++;
          if((isWk||isHol)&&work)wh++;   // 합집합 — 토요일 공휴일은 1회 (원장 weekend_holiday 와 같은 정의)
        }
        return{id:nid,name:nurse.name,group:nurse.group,nights,weekends,holidays,wh,score:this.nurseScores[nid]??0};
      });
      const avgNights=stats.reduce((s,n)=>s+n.nights,0)/stats.length;
      const avgWeekends=stats.reduce((s,n)=>s+n.weekends,0)/stats.length;
      return{stats,avgNights:avgNights.toFixed(1),avgWeekends:avgWeekends.toFixed(1)};
    },
    // ⚖ 공정성 카드 — 당월(야간·주말/공휴일 근무) + 직전 3개월 누적. 편차는 엔진의 공정성 풀 기준
    // (야간전담·당월 전입/전출·트레이니 제외, 야간은 야간 불가·임산부도 제외) — M6 P3②
    get fairnessCard(){
      const fd=this.fairnessData;if(!fd)return null;
      const mk=`${this.year}-${String(this.month).padStart(2,'0')}`;
      const firstK=`${mk}-01`,lastK=this.dayKey(new Date(this.year,this.month,0));
      const nightCodes=this.shifts.filter(s=>s.period==='night').map(s=>s.code);
      const rows=fd.stats.map(s=>{
        const n=this.nurses.find(x=>x.id===s.id)||{};
        const nm=n.night_months||{};
        const nightKeep=Object.keys(nm).length?!!nm[mk]:!!n.is_night_shift;
        const partial=!!((n.start_date&&n.start_date>firstK)||(n.end_date&&n.end_date<lastK));
        const trainee=!!n.is_trainee&&this.traineeLastKey(n)>=firstK;   // 이 달에 하루라도 트레이닝 (엔진 공정성 풀과 같게)
        const preg=!!n.is_pregnant&&['early','late'].some(k=>{const w=(n.pregnancy||{})[k]||{};return w.start&&w.end&&w.start<=lastK&&w.end>=firstK});
        const canNight=(n.capable_shifts||nightCodes).some(c=>nightCodes.includes(c));
        const np=(n.shift_prefs||{}).N||{};const nightPref=!nightKeep&&(np.pref==='like'||np.pref==='avoid'||(np.max!==undefined&&np.max!==null&&np.max!==''));   // 야간 성향을 정한 사람 — 엔진 공정성 풀과 같게 (결정 1-70)
        const cum=this.fairnessLedger3m?.[s.id]||{};
        const cumN=cum.nights||0,cumW=cum.weekend_holiday??((cum.weekends||0)+(cum.holiday_work||0));
        return{id:s.id,name:s.name,exclN:nightKeep||partial||trainee||preg||!canNight||nightPref,exclW:nightKeep||partial||trainee,
               nights:s.nights,cumNights:cumN,totalNights:s.nights+cumN,wh:s.wh,cumWh:cumW,totalWh:s.wh+cumW};
      });
      const ext=(arr,k)=>arr.length?{max:Math.max(...arr.map(r=>r[k])),min:Math.min(...arr.map(r=>r[k]))}:{max:0,min:0};
      const n=ext(rows.filter(r=>!r.exclN),'totalNights'),w=ext(rows.filter(r=>!r.exclW),'totalWh');
      return{rows,maxN:n.max,minN:n.min,rangeN:n.max-n.min,maxW:w.max,minW:w.min,rangeW:w.max-w.min};
    },
    selectedNurseMap:{},
    get selectedNurseIds(){return Object.keys(this.selectedNurseMap)},
    get selectedNurseCount(){return this.selectedNurseIds.length},
    get allNursesSelected(){
      return this.nurses.length>0 && this.nurses.every(n=>this.selectedNurseMap[n.id]);
    },
    get shiftMap(){const m=new Map();for(const s of this.shifts)m.set(s.code,s);return m},
    get allWorkShifts(){return this.shifts.filter(s=>['day','evening','middle','night'].includes(s.period)).map(s=>s.code)},
    // 요일별 필요인원 행에 표시할 코드: D/E/N + auto_assign이고 D/E/N 그룹 외인 근무
    get reqShiftCodes(){
      const base=['D','E','N'];
      const grouped=new Set();
      this.shifts.filter(s=>['day','evening','night'].includes(s.period)).forEach(s=>grouped.add(s.code));
      const extra=this.shifts.filter(s=>s.auto_assign && !s.is_charge && !grouped.has(s.code) && !['rest','leave'].includes(s.period)).map(s=>s.code);
      return [...base,...extra];
    },
    // 사전입력 tfoot 행 데이터 (동적 — reqShiftCodes 기반)
    get reqFooterRows(){
      const lightMap={
        D:{bg:'#d9e9ff',bgLight:'#eaf4ff',color:'#1e40af'},
        E:{bg:'#d6f5e3',bgLight:'#eafaf0',color:'#166534'},
        N:{bg:'#ffe6c7',bgLight:'#fff4e4',color:'#9a4b00'},
      };
      const darkMap={
        D:{bg:'rgba(59,130,246,0.10)',bgLight:'rgba(59,130,246,0.04)',color:'#93c5fd'},
        E:{bg:'rgba(34,197,94,0.10)',bgLight:'rgba(34,197,94,0.04)',color:'#86efac'},
        N:{bg:'rgba(245,158,11,0.10)',bgLight:'rgba(245,158,11,0.04)',color:'#fcd34d'},
      };
      const colorMap=this.darkMode?darkMap:lightMap;
      const defaultColor=this.darkMode
        ?{bg:'rgba(255,255,255,0.04)',bgLight:'rgba(255,255,255,0.02)',color:'#94a3b8'}
        :{bg:'#e8e8f0',bgLight:'#f0f0f8',color:'#4b5563'};
      return this.reqShiftCodes.map(code=>({
        type:code,
        ...(colorMap[code]||defaultColor),
      }));
    },
    get allShifts(){return this.shifts.map(s=>s.code)},
    get prevShifts(){return this.shifts.filter(s=>!s.is_charge).map(s=>s.code)},
    get footerRows(){
      const d=this.shifts.filter(s=>s.period==='day').map(s=>s.code);
      const e=this.shifts.filter(s=>s.period==='evening').map(s=>s.code);
      const n=this.shifts.filter(s=>s.period==='night').map(s=>s.code);
      const r=this.shifts.filter(s=>s.period==='rest').map(s=>s.code);
      return [{label:'D',shifts:d,color:'text-blue-700'},{label:'E',shifts:e,color:'text-green-700'},{label:'N',shifts:n,color:'text-amber-700'},{label:'휴무',shifts:r,color:'text-gray-600'}];
    },
    get periodGroups(){
      const base=[{value:'work',label:'모든 근무'},{value:'day',label:'낮 근무 (D, DC, D1)'},{value:'evening',label:'저녁 근무 (E, EC, 중)'},{value:'night',label:'야간 근무 (N, NC)'},{value:'rest',label:'휴무 (OF, 주)'},{value:'leave',label:'휴가 (V, 생, 특...)'},{value:'rest_leave',label:'휴무/휴가'},{value:'non_night',label:'야간 아닌 날 (낮·저녁·휴무·휴가)'},{value:'any',label:'전체'}];
      const specifics=this.shifts.map(s=>({value:`specific:${s.code}`,label:`특정: ${s.code} (${s.name})`}));
      return [...base,...specifics];
    },
    get scheduleDays(){
      // 주기(7일 블록) 단위로 확장: 1일이 속한 주기 시작 ~ 말일이 속한 주기 끝
      const first=new Date(this.year,this.month-1,1);
      const last=new Date(this.year,this.month,0);
      const ref=this._CYCLE_REF;const ms=86400000;
      const fo=Math.round((first-ref)/ms);let so=fo-((fo%7+7)%7);
      // 1일이 주기 경계와 일치하면 전월 중첩 0일 — 서버와 동일하게 한 주 확장해
      // 전월 말 기록(이월)이 월 경계 제약 검증에 쓰이게 한다
      if(((fo%7+7)%7)===0)so-=7;
      const lo=Math.round((last-ref)/ms);const eo=lo+(6-((lo%7+7)%7));
      const start=new Date(ref.getTime()+so*ms);const end=new Date(ref.getTime()+eo*ms);
      const days=[];let c=new Date(start);while(c<=end){days.push(new Date(c));c.setDate(c.getDate()+1)}
      return days;
    },
    isOverflow(day){return day.getMonth()!==this.month-1||day.getFullYear()!==this.year},
    isRelaxed(nurseId,day){return !!(this.relaxedCells[nurseId]&&this.relaxedCells[nurseId][this.dayKey(day)])},

    // ── init ──────────────────────────────────────────────────
    async init(){
      // 근무표의 칸 창이 닫히면 그 칸의 선택 표시도 끈다 — 남아 있으면 '강조해서 보기'의 표시처럼 보인다 (결정 1-88)
      if(this.$watch)this.$watch('shiftEdit.open',v=>{ if(!v)this.rdPopClosed(); });
      if(this.darkMode)document.documentElement.classList.add('dark');
      this.setFontSize(this.fontSize);
      setTimeout(()=>this.newsNudge(),20000);

      // 프로필 목록 로드 → 프로필 선택 화면 표시
      await this._loadProfiles();
      this.profileScreen=true;
      this.startAuto();   // 병동이 하나뿐이고 비밀번호가 없으면 고르는 화면 없이 연다 (결정 1-128)

      // 전역 키보드 단축키
      if(!window._nsKeydownBound){
        window._nsKeydownBound=true;
        document.addEventListener('keydown',(e)=>{
          if(this.profileScreen)return;
          if(e.key==='?'&&!e.ctrlKey&&!e.metaKey&&!['INPUT','TEXTAREA','SELECT'].includes(document.activeElement?.tagName)){this.showShortcutHelp=!this.showShortcutHelp;e.preventDefault();return}
          const _isTyping=['INPUT','TEXTAREA','SELECT'].includes(document.activeElement?.tagName)||document.activeElement?.isContentEditable;
          const _gridTab=this.activeTab==='preinput'||this.activeTab==='schedule';
          if(this._gridKeysOn()&&this.gridKey(e))return;
          if((e.ctrlKey||e.metaKey)&&e.key.toLowerCase()==='z'&&_gridTab&&!_isTyping&&!this.pastePrev?.open){
            if(this.activeTab==='preinput'){e.shiftKey?this.redo():this.undo()}else{e.shiftKey?this.schedRedo():this.schedUndo()}
            e.preventDefault()}
        });
      }
      // 만드는 중이면 프로필을 닫지 않는다 — 서버는 새로고침 복구용으로 계속 풀고, 끝나며 닫힌 프로필 자리에 빈 DB 를 만들어
      // 다시 열 때 병동 데이터가 그것으로 덮였다 (앱 종료 때는 electron main 이 닫는다)
      window.addEventListener('beforeunload',()=>{this._saveFullState();if(!this.generating)this._closeCurrentProfile()});
      document.addEventListener('mouseup',()=>{if(this._isDragging)this.gridUp();this._rosterPaint=null});
      // 고른 칸 칠하기 — 선택이 바뀔 때, 그리고 표의 줄·날이 다시 그려질 때(새로 생긴 칸에는 class 가 없다)
      this.$watch('_sel',()=>this._paintSel());
      for(const k of ['nurses','rdPhoneNurses','scheduleDays','activeTab'])this.$watch(k,()=>this.$nextTick(()=>this._paintSel()));
      // 표 칸 ↔ 엑셀 (Ctrl+C·X·V) — 고른 칸이 있고 입력 칸·팝업이 아닐 때만 (drag-select.js).
      // init 이 두 번 불려도 한 번만 건다 — 겹치면 붙여넣기 한 번에 되돌리기가 두 번 쌓였다
      if(!window._nsClipBound){
        window._nsClipBound=true;
        document.addEventListener('copy',e=>this.gridCopy(e));
        document.addEventListener('cut',e=>this.gridCopy(e,true));
        document.addEventListener('paste',e=>this.gridPaste(e));
      }
      this._setupHeaderCondense();
      // 달이 바뀌면 고른 칸 번호가 다른 날을 가리킨다 — 선택·근무표 되돌리기를 비운다 (그대로 두면 Ctrl+V 가 엉뚱한 날에 붙었다)
      this.$watch('month',()=>this._resetGridHistory());
      this.$watch('year',()=>this._resetGridHistory());
      this.$watch('unlimitedV',()=>this._queueFeasibility&&this._queueFeasibility());   // 'V 무제한'은 신호등 판정을 바꾼다
      window.addEventListener('resize',()=>this.rdFitColumnsSoon());
      window.__rdState=(screen,state)=>this.rdApplyState(screen,state);   // design/handoff/check 검증용 상태 진입
    },

    // ── 적응형 헤더 축소 (활성 탭 스크롤 시 앱바 압축) ──────────
    _setupHeaderCondense(){
      if(window._nsCondenseBound)return;
      window._nsCondenseBound=true;
      const appbar=document.querySelector('.appbar');
      if(!appbar)return;
      // 스크롤은 버블링되지 않으므로 캡처 단계로 main-content 내부 스크롤을 모두 감지
      document.addEventListener('scroll',(e)=>{
        const t=e.target;
        if(!t||!t.closest||!t.closest('.main-content'))return;
        appbar.classList.toggle('condensed',(t.scrollTop||0)>12);
      },true);
      // 탭 전환 시 새 탭은 스크롤 top=0이므로 압축 해제
      this.$watch('activeTab',()=>appbar.classList.remove('condensed'));
      // 옛 '저장' 탭 별칭 — 어디서든 activeTab='saved' 를 넣으면 근무표 탭 + 저장 서랍으로 (M7-D)
      this.$watch('activeTab',v=>{if(v==='saved')this.openSavedDrawer()});
      // 달을 바꾸면 그 달 기준으로 라인트·신호등을 다시 — 예전엔 지난 달의 '만들 수 없어요' 이유가 남았다 (2026-10-17)
      this.$watch('month',()=>this._checkViolations());
      this.$watch('year',()=>this._checkViolations());
    },
    // 첫 화면: 명부가 있으면 사전입력(매달의 시작점), 없으면 ⚙ 설정(첫 1회). 폰은 오늘. — M7-D
    _pickLandingTab(){
      if(window.innerWidth<768){this.activeTab='today';return}
      if(this.activeTab==='saved'){this.openSavedDrawer();return}
      if(this.activeTab==='settings'&&(this.nurses||[]).length>0)this.activeTab='preinput';
    },
    // 📂 저장된 근무표 서랍 — 옛 저장 탭. 목록을 새로 읽고 근무표 탭에서 연다
    openSavedDrawer(){
      this.activeTab='schedule';this.showSavedDrawer=true;
      this.loadSavedList&&this.loadSavedList();
    },


    async _initApp(){
      // 프로필 열린 후 앱 데이터 로드
      this.startOpened=true;
      this._prevJuhuYM='';this.prevMonthJuhu={};   // 지난달 주휴 날짜는 프로필(병동)마다 — 같은 달이어도 다시 받는다
      await Promise.all([this.loadNurses(),this.loadRules(),this.loadRequirements(),this.loadShifts(),this.loadScoringRules(),this.loadSavedList(),this.loadPrevSavesList()]);
      this._checkPendingGenerate();
      this._restoreFullState();
      this._pickLandingTab();
      this._checkViolations(); // 복원된 사전입력 기준 라인트 + 신호등 초기 판정
      this._startAutoSave();
      this.initAutoDark();
      this.loadTemplates();
      this._checkPrevMonthCarryover();
      this.checkFirstRun();
      this.loadFairnessLedger();
      this.rdInit();
      this.demoFill();
    },

    // 글자 크기 — rem(옛 화면)과 --fs-k(리디자인 토큰 배율, 기본 14px = 1) 둘 다 바꾼다
    setFontSize(size){this.fontSize=size;localStorage.setItem('fontPx',size);const r=document.documentElement.style;r.fontSize=size+'px';r.setProperty('--fs-k',size/14);r.setProperty('--row-h',Math.round(26*size/14)+'px');this.rdFitColumnsSoon?.()},

    // #2 스케줄 인원 부족 체크
    isScheduleStaffShort(day, period){
      if(!this.schedule||!Object.keys(this.schedule).length)return false;
      const wd=['sun','mon','tue','wed','thu','fri','sat'][day.getDay()];
      const req=this.requirements[wd];if(!req)return false;
      const k=this.dayKey(day);
      const count=Object.values(this.schedule).filter(ns=>{
        const s=ns[k];if(!s)return false;
        const info=this.shiftMap.get(s);
        return info&&info.period===period;
      }).length;
      const extCount=Object.values(this.extendedSchedule||{}).filter(ns=>{
        const s=ns[k];if(!s)return false;
        const info=this.shiftMap.get(s);
        return info&&info.period===period;
      }).length;
      const total=Math.max(count,extCount);
      const needed=(req.D||0)+(req.DC||0);
      if(period==='day')return total<needed;
      if(period==='evening')return total<(req.E||0)+(req.EC||0);
      if(period==='night')return total<(req.N||0)+(req.NC||0);
      return false;
    },

    // #3 이전달 스케줄 자동 감지
    async _checkPrevMonthCarryover(){
      if(Object.keys(this.prevSchedule).length>0)return; // 이미 사전입력 있으면 스킵
      try{
        const pm=this.month===1?12:this.month-1;
        const py=this.month===1?this.year-1:this.year;
        const res=await this.api('GET','/api/schedules');
        const has=res.some(s=>s.year===py&&s.month===pm);
        if(has)this.showPrevHint=true;
      }catch(e){}
    },

    // #7 분석 경고 수집
    collectAnalysisWarnings(){
      if(!this.analysisResult)return;
      const w=[];
      const days=this.analysisResult.days||[];
      for(const d of days){
        if(d.余裕<=0)w.push(`${d.date}: 인원 부족 (여유 ${d.余裕})`);
      }
      this.analysisWarnings=w.slice(0,5);
    },

    // #13 스케줄 자동 저장
    // over = 화면에 넣지 않은 결과 {year,month,schedule,nurse_scores,nurse_score_details,relaxed_cells} — 만드는 동안 달이 바뀐 생성
    // (solver.js _offscreenResult). 이름·년월은 그 결과의 달로 — 지금 보는 달로 저장해 그 달 자동저장본을 지웠다 (2026-10-21)
    // tag = 저장 이름에 붙이는 꼬리 — 다시 맞춘 표는 그 달 자동저장본(만든 표)을 덮지 않고 따로 둔다 (결정 1-119)
    async _autoSaveSchedule(over, tag=''){
      // 저장할 본문은 기다리기 전에 만든다 — 그 사이 이어 찾기(결정 1-50)가 계산 기록을 비워 빈 기록이 저장됐다 (리뷰 2026-10-19)
      // 수동 저장(saveSchedule)과 동일한 스키마 — 이전 payload는 ScheduleSave 필수 필드가 없어 항상 422로 무음 실패했다.
      const year=over?over.year:this.year, month=over?over.month:this.month;
      const name=`자동저장 ${year}-${String(month).padStart(2,'0')}${tag}`;
      const body={year,month,nurses:this.nurses,requirements:this.requirements,rules:this.rules,schedule:this.schedule,name,solver_log:this.solverLogs.map(l=>l.msg).join('\n'),prev_schedule:this.prevSchedule,nurse_scores:this.nurseScores,nurse_score_details:this.nurseScoreDetails,locked_cells:this.lockedCells,cell_notes:this.cellNotes,holidays:this.holidays,prev_day_reqs:this.prevDayReqs,prev_month_nights:this.prevMonthNights,relaxed_cells:this.relaxedCells,...over};
      if(!body.schedule||!Object.keys(body.schedule).length)return;
      try{
        // 같은 달 자동저장본은 하나만 (2026-09-06) — 새것을 먼저 넣고 옛것을 지운다.
        // 먼저 지우면 그 사이 프로필 닫기(409)·실패에 그 달 자동저장본이 아예 없어졌다 (리뷰 2026-10-21)
        let old=[];
        try{ old=((await this.api('GET','/api/schedules'))||[]).filter(s=>s.name===name&&+s.year===+year&&+s.month===+month).map(s=>s.id); }catch(e){}
        // 표 기록도 함께 (결정 1-112) — 여기서 묶는다: 자동저장은 새 표에 번호를 붙이기(_verPush) 전에 불리고, 위의 목록 요청을 기다리는 사이 번호가 붙는다
        body.versions=this._verPackFor(body.schedule);
        await this.api('POST','/api/schedules',body);
        for(const id of old){ try{ await this.api('DELETE',`/api/schedules/${id}`); }catch(e){} }
        if(!over)this.rdSaved=true;
        this.toast('근무표 자동 저장됨','info');
        this.loadSavedList();
      }catch(e){console.warn('자동저장 실패:',e)}
    },

    // #14 초기화 2단계 확인
    confirmReset(){
      const cnt=this.countPrevEntries();
      return confirm(`${this.year}년 ${this.month}월 사전입력을 초기화하시겠습니까?\n\n현재 ${cnt}건의 사전입력이 삭제됩니다.\n(해당 월의 모든 주기 포함)`);
    },

    // #4 사전입력 진행률
    get prevInputProgress(){
      if(!this.nurses.length)return 0;
      const days=this.scheduleDays.filter(d=>!this.isOverflow(d));
      const total=this.nurses.length*days.length;
      if(!total)return 0;
      let filled=0;
      for(const n of this.nurses){
        for(const d of days){
          if(this.prevSchedule[n.id]?.[this.dayKey(d)])filled++;
        }
      }
      return Math.round(filled/total*100);
    },

    // 새로고침 복구 — 이어 찾기(결정 1-50) 결과가 앞 표보다 낫지 않으면 적용·자동저장하지 않는다 (앞 표 자동저장본을 지웠다)
    _contNotBetter(result){
      if(!result||!result.continued||result.improved)return false;
      this.statusOk=true;this.statusMessage='🔁 이어 찾기에서 더 좋은 표가 없어 저장된 표를 그대로 둡니다.';
      return true;
    },
    async _checkPendingGenerate(){
      try{
        const res=await this.api('GET','/api/generate/result');
        if(res.status==='running'){
          this.generating=true;this.generateStartTime=Date.now();this.generateElapsed=0;
          this.generateTimer=setInterval(()=>{this.generateElapsed=Math.floor((Date.now()-this.generateStartTime)/1000)},1000);
          this.solverLogs=[];this._logSeq=0;this._solveReset();
          this.solveProgress={gap_percent:null,nodes:0,has_solution:false,is_running:true};
          this.sseSource=new EventSource('/api/generate/stream');
          this.sseSource.onmessage=(e)=>{
            const data=JSON.parse(e.data);
            if(data.type==='log')this._pushLog(data.msg);
            else if(data.type==='hint')this._pushLog(data.msg,true);
            else if(data.type==='progress')this.solveProgress=data;
            else if(data.type==='done'){this.sseSource.close();this.sseSource=null}
          };
          this.activeTab='schedule';this.statusMessage='이전 생성이 진행 중입니다. 완료될 때까지 대기합니다...';this.statusOk=true;
          this._recoverPoll=setInterval(async()=>{
            const pollRef=this._recoverPoll;
            try{const r=await this.api('GET','/api/generate/result');
              if(r.status==='done'&&r.result){clearInterval(pollRef);if(this.generateTimer){clearInterval(this.generateTimer);this.generateTimer=null}if(this.sseSource){this.sseSource.close();this.sseSource=null}this.generating=false;this.generateFinalElapsed=this.generateElapsed;const result=r.result;
                if(!this._resultHere(result)){this.statusMessage='';this._offscreenResult(result,result,result.profile_id??this.currentProfile);return}   // 다른 달·병동 — 그 달 이름으로만 저장
                if(this._contNotBetter(result))return;this.statusOk=result.success;this.statusMessage=result.message;this.generationReport=result.generation_report||null;this.wishReport=result.wish_report||null;this.offTeukgeun=result.off_teukgeun||[];this.managerCheck=result.manager_check||[];this.vReport=result.v_report||null;this.fairnessOffsets=result.fairness_offsets||null;this.weekendOffsets=result.weekend_offsets||null;if(result.success){this.schedule=result.schedule;this.extendedSchedule=result.extended_schedule;this.nurseScores=result.nurse_scores||{};this.nurseScoreDetails=result.nurse_score_details||{};this.mipGapPercent=result.mip_gap_percent!==undefined?result.mip_gap_percent:null;this.scheduleStopped=result.stopped===true;this.relaxedCells=result.relaxed_cells||{};this.showReports=!!(Object.keys(this.relaxedCells).length||(this.offTeukgeun||[]).length||(this.managerCheck||[]).length||(this.vReport&&this.vReport.total));this.reportTab=Object.keys(this.relaxedCells).length?'relaxed':((this.managerCheck||[]).length?'warn':(this.vReport&&this.vReport.total?'v':'summary'));this.rdDoneAt=new Date();this.trackEdits();this._autoSaveSchedule();this.runAnalysis()}}
            }catch(e){}
          },2000);
        }else if(res.status==='done'&&res.result){
          // 다른 병동·다른 달의 마지막 결과는 깔지 않는다 — B 화면에 A 의 표·이름이, 12월 화면에 11월 표가 '저장됨'으로 떴다.
          // 끝난 결과는 만든 화면이 이미 저장했다 (여기서 다시 저장하면 그 달의 더 새 자동저장본을 덮을 수 있다)
          const result=res.result;if(!this._resultHere(result)||this._contNotBetter(result))return;this.statusOk=result.success;this.statusMessage=result.message+'\n(이전 생성 결과 복원됨)';
          this.generationReport=result.generation_report||null;
          this.wishReport=result.wish_report||null;
          this.offTeukgeun=result.off_teukgeun||[];this.managerCheck=result.manager_check||[];this.vReport=result.v_report||null;
          this.fairnessOffsets=result.fairness_offsets||null;this.weekendOffsets=result.weekend_offsets||null;
          if(result.success){this.schedule=result.schedule;this.extendedSchedule=result.extended_schedule;this.nurseScores=result.nurse_scores||{};this.nurseScoreDetails=result.nurse_score_details||{};this.mipGapPercent=result.mip_gap_percent!==undefined?result.mip_gap_percent:null;this.scheduleStopped=result.stopped===true;this.relaxedCells=result.relaxed_cells||{};this.showReports=!!(Object.keys(this.relaxedCells).length||(this.offTeukgeun||[]).length||(this.managerCheck||[]).length||(this.vReport&&this.vReport.total));this.reportTab=Object.keys(this.relaxedCells).length?'relaxed':((this.managerCheck||[]).length?'warn':(this.vReport&&this.vReport.total?'v':'summary'));this.rdDoneAt=new Date();this.rdSaved=true;this.trackEdits();this.activeTab='schedule'}
        }
      }catch(e){}
    },

    // ── API ───────────────────────────────────────────────────
    // 연 병동을 머리줄(X-Profile)로 같이 보낸다 — 서버가 다시 시작돼 병동이 닫혔으면 서버가 409(profile_closed)로 받지 않는다.
    // 그러면 화면을 막고(profileLost) 다시 열게 한다. 예전엔 모르고 기본 DB 의 다른 명부를 받아 표가 빈 것처럼 보였다
    profileLost:false,
    async api(method,url,body,extraOpts={}){
      const guard=!!this.currentProfile&&!this.profileScreen&&!url.startsWith('/api/profiles');
      const opts={method,headers:{'Content-Type':'application/json',...(guard?{'X-Profile':encodeURIComponent(this.currentProfile)}:{})},...extraOpts};
      if(body!==undefined)opts.body=JSON.stringify(body);
      const res=await fetch(url,opts);
      if(!res.ok){
        const text=await res.text();
        if(guard&&res.status===409&&text.includes('profile_closed')){this.profileLost=true;throw new Error('병동(프로필)이 닫혀 있습니다 — 다시 열어 주세요.')}
        throw new Error(text);
      }
      return res.json();
    },
    // 닫힌 병동 다시 열기 — 비밀번호가 없으면 그 자리에서 열고 화면의 작업을 그대로 잇는다. 비밀번호가 있으면 병동 고르는 화면으로(사전입력은 보관돼 있다)
    async reopenProfile(){
      const pid=this.currentProfile;   // _loadProfiles 가 서버 값(닫혀 있으니 null)으로 덮는다 — 화면이 열어 둔 병동을 잡아 둔다
      try{
        await this._loadProfiles();
        this.currentProfile=pid;
        const p=(this.profiles||[]).find(x=>x.id===pid);
        if(p&&!p.has_password&&!this.hasMasterPassword){
          const res=await this.api('POST','/api/profiles/open',{id:p.id,password:''});
          if(res&&res.ok){this.profileLost=false;this.toast('병동을 다시 열었습니다 — 하던 작업을 그대로 이어 가세요','info',5000);this.loadSavedList&&this.loadSavedList().catch(()=>{});return}
        }
      }catch(e){}
      this._saveFullState&&this._saveFullState();location.reload();
    },

    // ── Undo/Redo ────────────────────────────────────────────
    // _pushUndo / undo / redo 는 modules/undo-redo.js 로 이동.

  };
  // ── 외부 모듈 합성 (modules/*.js — index.html에서 app.js 앞에 로드) ──
  // 스프레드(`...mod()`)는 getter 를 그 자리에서 값으로 굳혀 버려 계산 속성이 죽는다
  // (view-helpers 의 ruleScoreSummary 가 늘 빈 배열이던 원인). 디스크립터로 붙여 getter 를 살린다.
  // 순서 = 우선순위: 동일 키는 뒤쪽 모듈이 덮어쓴다 — 모듈로 옮긴 메서드는 반드시 위쪽
  // 정의에서 제거되어야 함 (drag-select, undo-redo 모듈 참고).
  for (const name of [
    'MiscFeaturesModule',
    'RedesignModule',   // design/handoff 접착 — 문구·배치·툴팁·토스트·검증 상태
    'ScheduleFeaturesModule',
    'GridInteractionsModule',
    'PreinputIoModule',
    'ViewHelpersModule',
    'SolverModule',
    'SettingsDefsModule',
    'NurseManageModule',
    'DevToolsModule',
    'NewsModule',
    'ProfilesModule',
    'PasteImportModule',
    'UndoRedoModule',
    'DragSelectModule',
    'AnalysisModule',
  ]) {
    const mod = window[name];
    if (typeof mod !== 'function') continue;
    Object.defineProperties(_app, Object.getOwnPropertyDescriptors(mod()));
  }
  return _app;
}
