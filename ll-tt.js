/* ll-tt.js — Table Tennis: the day's board, the predictions and the Match Lab.
   Every rate on a match page is counted here from the rows /api/tt/lab sends
   (one player's matches, from that player's side), so filters and sliders are
   instant and the numbers match the list the reader can scroll. */
(function(){
  var S={b:null,ord:"time",lg:"all",q:"",doneAll:false,upAll:false,id:null,d:null,err:false,tab:"h2h",vs:"all",win:"50",pm:"tot",tl:null,t1:18.5,hc:null,more:false,y:0};
  var bT=null,mT=null;
  function E(s){return esc2(s);}
  function el(id){return document.getElementById(id);}
  function on(){return typeof view!=="undefined"&&view==="tt";}
  function last(n){var p=String(n||"").trim().split(/\s+/);while(p.length>1&&/^(\d+|jr\.?|sr\.?|jnr|snr|ii|iii)$/i.test(p[p.length-1]))p.pop();return p[p.length-1]||"";}
  function short2(a,b){var x=last(a),y=last(b);if(x!==y)return [x,y];return [String(a).charAt(0)+". "+x,String(b).charAt(0)+". "+y];}
  function clock(ts){try{return new Date(ts*1000).toLocaleTimeString([],{hour:"numeric",minute:"2-digit"});}catch(e){return "";}}
  function dayOf(ts){try{var d=new Date(ts*1000),y=d.getFullYear()!==new Date().getFullYear();return d.toLocaleDateString("en-US",y?{month:"short",day:"numeric",year:"2-digit"}:{month:"short",day:"numeric"});}catch(e){return "";}}
  function ml(v){return v==null?"\u2014":(v>0?"+":"")+v;}
  function sets(sc){return (sc||"").split(" ").filter(Boolean).map(function(t){var p=t.split("-");return [+p[0],+p[1]];});}
  function flip(sc){return (sc||"").split(" ").filter(Boolean).map(function(t){var p=t.split("-");return p[1]+"-"+p[0];}).join(" ");}
  function mean(x){return x.length?x.reduce(function(s,v){return s+v;},0)/x.length:null;}

  // the same 3-step meter every other sport uses
  function lvl(p){return _confBits(p,null).cn;}
  function meter(p){var c=_confBits(p,null);return '<span class="pr-cbar">'+c.segs+'</span><span class="pr-clab c'+c.cn+'">'+c.conf.toUpperCase()+'</span>';}
  function sg(v){return (v>0?"+":"")+v;}
  function am(d){return !d||d<=1?null:(d>=2?"+"+Math.round((d-1)*100):"\u2212"+Math.round(100/(d-1)));}
  function tick(h){return h==null?'<i class="tt-g p">push</i>':(h?'<i class="tt-g w">\u2713</i>':'<i class="tt-g l">\u2717</i>');}
  async function getAuth(u){var r=await fetch(u,{headers:authHeaders(),credentials:"same-origin",cache:"no-store"});if(!r.ok)throw 0;return r.json();}

  /* ---------- shell ---------- */
  window.openTT=function(id){
    view="tt";if(typeof detailId!=="undefined"&&detailId)closeDetail();view="tt";
    el("home").classList.remove("show");el("main").style.display="";el("detail").style.display="none";el("side").style.display="none";
    ["acc-badge","today-badge"].forEach(function(k){var x=el(k);if(x)x.style.display="none";});
    document.querySelector(".shell").style.gridTemplateColumns="1fr";
    el("sport-tag").textContent="Table Tennis";
    document.querySelectorAll(".menu-item").forEach(function(it){it.classList.toggle("active",it.dataset.view==="tt");});
    el("tabs").innerHTML="";el("bubbles").innerHTML="";var db=el("datebar");if(db)db.innerHTML="";
    if(typeof toggleMenu==="function")toggleMenu(false);
    toTop();
    if(id)openMatch(id);else showBoard();};
  // the browser's back button: a match page goes back to the board
  window.ttBack=function(){if(!on()||!S.id)return false;showBoard(true);return true;};
  window.ttRefresh=function(){if(!on())return;if(S.id)loadMatch(true);else loadBoard(true);};
  function hash(h){try{history.replaceState(history.state,"",h);}catch(e){}}

  /* ---------- board ---------- */
  function showBoard(back){S.id=null;S.d=null;clearInterval(mT);hash("#tt");
    if(S.b)paintBoard();else el("list").innerHTML=skel();
    if(back)setTimeout(function(){window.scrollTo(0,S.y||0);},0);
    loadBoard(!!S.b);clearInterval(bT);
    bT=setInterval(function(){if(!on()||S.id){clearInterval(bT);return;}if(!document.hidden)loadBoard(true);},20000);}
  function skel(){return '<div class="tt"><div class="lab-skel"><div></div><div></div><div></div><div></div></div></div>';}
  async function loadBoard(){try{var d=await getAuth("/api/tt/board");if(!on()||S.id)return;S.b=d;}catch(e){if(!S.b&&on()&&!S.id){el("list").innerHTML='<div class="tt"><div class="lab-empty">The board didn\u2019t load. Pull to refresh or try again in a minute.</div></div>';}return;}
    var a=document.activeElement;if(a&&a.id==="tt-q"){paintLists();return;}
    keepScroll(paintBoard);}
  function hit(m){return (S.lg==="all"||String(m.lg)===S.lg)&&(!S.q||(m.a+" "+m.b).toLowerCase().indexOf(S.q.toLowerCase())>=0);}
  function lgShort(id){var n=(S.b&&S.b.leagues||{})[String(id)]||"";return n.replace(" Series","");}
  function setCells(sc,cur,side){return sets(sc).map(function(s){var w=s[side]>s[1-side];return '<i class="'+(w?"w":"")+'">'+s[side]+'</i>';}).join("")+(cur?'<i class="c">'+cur[side]+'</i>':"");}
  function pickStrip(m){var k=m.k,g=m.g;if(!k)return "";var N=short2(m.a,m.b);
    var v=k.v||[],c=function(p,t,h,x){return '<i class="tt-c c'+lvl(p/100)+'">'+(v.indexOf(x)>=0?'<u title="Worth it at the posted price">\u2605</u> ':"")+E(t)+' <b>'+p+'%</b>'+(g&&h!==undefined?tick(h):"")+'</i>';};
    return '<span class="tt-k">'+c(k.w[1],N[k.w[0]],g?g.w:undefined,"w")+(k.t?c(k.t[2],(k.t[0]==="o"?"Over ":"Under ")+k.t[1],g?g.t:undefined,"t"):"")+(k.s?c(k.s[2],N[k.s[0]]+" "+sg(k.s[1]),g?g.s:undefined,"s"):"")+'</span>';}
  function rowHTML(m,kind){
    var h=m.h||[0,0],n=h[0]+h[1],st=m.live||m.fin,wA=st&&st.sa>st.sb,wB=st&&st.sb>st.sa;
    var ln=m.line||{},bits=[];
    if(n)bits.push("H2H "+h[0]+"\u2013"+h[1]);else bits.push("First meeting on file");
    if(kind!=="done"){if(ln.ml)bits.push(ml(ln.ml[0])+" / "+ml(ln.ml[1]));if(ln.tot)bits.push("O/U "+ln.tot);}
    var side=function(i){var nm=i?m.b:m.a,w=i?wB:wA;
      return '<div class="tt-p'+(kind==="done"&&!w?" lo":"")+'"><span>'+E(nm)+'</span>'+(st?'<b>'+(i?st.sb:st.sa)+'</b><em>'+setCells(st.sc,st.cur,i)+'</em>':"")+'</div>';};
    return '<button class="tt-row'+(kind==="live"?" live":"")+'" onclick="openTTMatch('+m.id+')"><span class="tt-t">'+(kind==="live"?'<b class="tt-live">LIVE</b>':clock(m.ts))+'<small>'+E(lgShort(m.lg))+'</small></span>'+
      '<span class="tt-m">'+side(0)+side(1)+'<span class="tt-x">'+E(bits.join("  \u00b7  "))+'</span>'+pickStrip(m)+'</span><span class="tt-go">\u203a</span></button>';}
  function sec(t,n,body){return '<div class="tt-sec"><span>'+t+'</span><small>'+n+'</small></div>'+body;}
  function listsHTML(){var b=S.b||{},lv=(b.live||[]).filter(hit),late=(b.now||0)-300,all=(b.up||[]).filter(hit),up=all.filter(function(m){return m.ts>late;}),wait=all.filter(function(m){return m.ts<=late;}),dn=(b.done||[]).filter(hit),h="";
    if(lv.length)h+=sec("Live now",lv.length,lv.map(function(m){return rowHTML(m,"live");}).join(""));
    if(wait.length)h+=sec("Waiting on a score",wait.length,'<div class="tt-note">Past the start time, with no live scoring in the feed. The set scores post when they finish.</div>'+wait.map(function(m){return rowHTML(m,"up");}).join(""));
    var star=up.some(function(m){return m.k&&m.k.v&&m.k.v.length;})?'<div class="tt-note">\u2605 means our number beats the break-even at the posted price.</div>':"";
    if(S.ord==="conf")up=up.slice().sort(function(x,y){return (y.k?y.k.w[1]:0)-(x.k?x.k.w[1]:0)||x.ts-y.ts;});
    var cap=S.upAll||S.q?up.length:25;
    if(up.length)h+=sec(S.ord==="conf"?"Most confident":"Up next",up.length,star+up.slice(0,cap).map(function(m){return rowHTML(m,"up");}).join("")+(up.length>cap?'<button class="lab-showall" onclick="ttSet(\'upAll\',true)">Show all '+up.length+'</button>':""));
    var c2=S.doneAll||S.q?dn.length:8;
    if(dn.length)h+=sec("Finished",dn.length,dn.slice(0,c2).map(function(m){return rowHTML(m,"done");}).join("")+(dn.length>c2?'<button class="lab-showall" onclick="ttSet(\'doneAll\',true)">Show all '+dn.length+'</button>':""));
    if(!h)h='<div class="lab-empty">'+(S.q?'No match on today\u2019s board for \u201c'+E(S.q)+'\u201d.':(b.on===false?'Table tennis is loading its first matches. Check back in a few minutes.':'No matches on the board right now.'))+'</div>';
    return h;}
  function paintLists(){var x=el("tt-lists");if(x)x.innerHTML=listsHTML();}
  // every prediction locked before a start, graded: nothing left out
  function recLine(b){var r=b.rec;if(!r||!r.win||r.win.w+r.win.l<30)return b.locked?'<div class="tt-note tt-rl">Winner picks are free. Total and spread picks are in Pro.</div>':"";
    var f=function(t,x){var n=x.w+x.l;return n?t+' <b>'+x.w+'\u2013'+x.l+(x.p?'\u2013'+x.p:'')+'</b> ('+Math.round(100*x.w/n)+'%)':"";};
    return '<div class="tt-note tt-rl">Every pick graded since '+dayOf(r.since)+': '+[f("winner",r.win),f("total",r.tot),f("spread",r.spr)].filter(Boolean).join(" \u00b7 ")+(b.locked?'. Winner picks are free, total and spread picks are in Pro.':'')+'</div>';}
  function paintBoard(){var b=S.b||{},lg=b.leagues||{};
    var pills=[["all","All"]].concat(Object.keys(lg).map(function(k){return [k,lg[k].replace(" Series","")];}));
    el("list").innerHTML='<div class="tt"><div class="tt-h"><b>Table Tennis</b><span>Predicted winner, total and spread for every match, with how sure the model is'+(b.count?'. Built on '+Number(b.count).toLocaleString()+' finished matches'+(b.since?' since '+dayOf(Date.parse(b.since+"T12:00:00")/1000):''):'')+'.'+(b.count&&b.filling?' Three years are being loaded, so older meetings are still filling in.':'')+(b.count&&b.model===false?' The model is warming up, so predictions will appear in a minute or two.':'')+'</span></div>'+
      '<div class="tt-bar"><div class="lab-fg">'+pills.map(function(p){return '<button class="'+(S.lg===p[0]?"on":"")+'" onclick="ttSet(\'lg\',\''+p[0]+'\')">'+E(p[1])+'</button>';}).join("")+'</div>'+
      '<div class="lab-fg"><button class="'+(S.ord==="time"?"on":"")+'" onclick="ttSet(\'ord\',\'time\')">By time</button><button class="'+(S.ord==="conf"?"on":"")+'" onclick="ttSet(\'ord\',\'conf\')">Most confident</button></div>'+
      '<input id="tt-q" type="search" placeholder="Find a player" value="'+_attr(S.q)+'" oninput="ttFind(this.value)" autocomplete="off" aria-label="Find a player"></div>'+recLine(b)+'<div id="tt-lists">'+listsHTML()+'</div></div>';}
  window.ttFind=function(v){S.q=v.trim();paintLists();};
  window.ttSet=function(k,v){S[k]=v;if(k==="tab"||k==="vs"||k==="win")S.more=false;keepScroll(S.id?paintMatch:paintBoard);};
  window.openTTMatch=function(id){S.y=window.scrollY||0;openMatch(id);};

  /* ---------- match ---------- */
  function openMatch(id){clearInterval(bT);clearInterval(mT);
    S.id=+id;S.d=null;S.err=false;S.tab=null;S.tl=null;S.hc=null;S.t1=18.5;S.vs="all";S.more=false;S.pm="tot";
    hash("#tt-"+id);toTop();el("list").innerHTML='<div class="tt">'+backBtn()+'<div class="lab-skel"><div></div><div></div><div></div></div></div>';
    loadMatch();
    mT=setInterval(function(){if(!on()||!S.id){clearInterval(mT);return;}if(!document.hidden)pollLive();},10000);}
  function backBtn(){return '<button class="back" onclick="goBack()">\u2039 Back to matches</button>';}
  async function loadMatch(){var id=S.id;
    try{var r=await fetch("/api/tt/lab/"+id,{headers:authHeaders(),credentials:"same-origin",cache:"no-store"});if(!r.ok)throw 0;var d=await r.json();if(S.id!==id||!on())return;S.d=d;S.err=false;}
    catch(e){if(S.id!==id||!on())return;if(!S.d){el("list").innerHTML='<div class="tt">'+backBtn()+'<div class="lab-empty">That match didn\u2019t load.</div></div>';}return;}
    if(!S.tab)S.tab="say";
    keepScroll(paintMatch);}
  async function pollLive(){var d=S.d,id=S.id;if(!d||d.status==="done"||d.status==="off")return;
    if(d.status==="up"&&d.ts*1000-Date.now()>120000)return;
    try{var x=await getJSON("/api/tt/live/"+id);if(S.id!==id||!S.d)return;
      if(x.status==="live"){var was=S.d.status;S.d.live=x.live;S.d.status="live";if(was!=="live")loadMatch();}
      else if(x.status==="done"){S.d.status="done";S.d.fin=x.fin;S.d.live=null;setTimeout(function(){if(S.id===id)loadMatch();},4000);}
      else return;
      var a=document.activeElement;if(a&&a.type==="range"){var h=el("tt-hero");if(h)h.outerHTML=hero(S.d);return;}
      keepScroll(paintMatch);}catch(e){}}

  // one pass over a player's matches; everything the tabs show comes from this
  function count(rows){
    var T={n:0,w:0,sw:0,sl:0,fsW:0,swpW:0,swpL:0,five:0,fiveW:0,k:[0,0,0,0,0],kw:[0,0,0,0,0],len:{3:0,4:0,5:0},tot:[],dif:[],s1:[],st:{}};
    (rows||[]).forEach(function(r){var ss=sets(r.sc);if(!ss.length)return;
      T.n++;if(r.w)T.w++;var x=0,y=0,pa=0,pb=0;
      ss.forEach(function(s,i){var key=x+"-"+y,q=T.st[key]||(T.st[key]={n:0,nx:0,w:0}),won=s[0]>s[1];
        q.n++;if(won)q.nx++;if(r.w)q.w++;T.k[i]++;if(won){T.kw[i]++;x++;}else y++;pa+=s[0];pb+=s[1];});
      T.sw+=x;T.sl+=y;if(ss[0][0]>ss[0][1])T.fsW++;if(y===0)T.swpW++;if(x===0)T.swpL++;
      T.len[ss.length]=(T.len[ss.length]||0)+1;if(ss.length===5){T.five++;if(r.w)T.fiveW++;}
      T.tot.push(pa+pb);T.dif.push(pa-pb);T.s1.push(ss[0][0]+ss[0][1]);});
    return T;}
  function pick(rows){if(S.win==="all")return rows;return rows.slice(0,+S.win);}
  function mirror(rows){return rows.map(function(r){return {d:r.d,lg:r.lg,w:r.w?0:1,sc:flip(r.sc)};});}
  function pools(d){if(S.vs==="h2h"){var h=pick(d.h2h.rows);return [h,mirror(h)];}return [pick(d.ma.rows),pick(d.mb.rows)];}

  function pc(k,n){return n?Math.round(100*k/n):null;}
  function cell(k,n){return n?'<span class="'+(n<10?"thin":"")+'">'+pc(k,n)+'%<small> '+k+'/'+n+'</small></span>':"\u2014";}
  function rate(lab,a,an,b,bn){var x=an?100*a/an:50,y=bn?100*b/bn:50,t=(x+y)||1;
    return '<div class="stat lab-stat"><div class="stat-top"><span class="v">'+cell(a,an)+'</span><span class="lab">'+lab+'</span><span class="v">'+cell(b,bn)+'</span></div><div class="stat-bar"><div class="a" style="width:'+x/t*100+'%"></div><div class="b" style="width:'+y/t*100+'%"></div></div></div>';}
  function num(lab,a,b,dp){var f=function(v){return v==null?"\u2014":v.toFixed(dp==null?1:dp);};
    return '<div class="stat lab-stat"><div class="stat-top"><span class="v">'+f(a)+'</span><span class="lab">'+lab+'</span><span class="v">'+f(b)+'</span></div></div>';}
  function names(N,A,B){return '<div class="lab-names"><b>'+E(N[0])+'</b><span>'+A.n+' vs '+B.n+' matches</span><b>'+E(N[1])+'</b></div>';}
  function kv(xs){return '<div class="lab-kv">'+xs.filter(Boolean).map(function(x){return '<div><small>'+x[0]+'</small><b>'+x[1]+'</b><span>'+x[2]+'</span></div>';}).join("")+'</div>';}

  function hero(d){var st=d.live||d.fin,N=short2(d.a,d.b),ln=d.line||{},h=d.h2h,cur=st&&st.cur;
    var tag=d.status==="live"?'<b class="tt-live">LIVE</b>':(d.status==="done"?"Final":(d.status==="off"?"Called off":(d.status==="wait"?"Waiting on the score":dayOf(d.ts)+", "+clock(d.ts))));
    var line=function(i){var nm=i?d.b:d.a,w=st&&(i?st.sb>st.sa:st.sa>st.sb);
      return '<div class="tt-hp'+(d.status==="done"&&!w?" lo":"")+'"><span>'+E(nm)+'</span>'+(st?'<em>'+setCells(st.sc,cur,i)+'</em><b>'+(i?st.sb:st.sa)+'</b>':(ln.ml?'<b class="ml">'+ml(ln.ml[i])+'</b>':""))+'</div>';};
    var chips=[];
    if(h.n)chips.push("Head-to-head "+(h.a>h.n-h.a?E(N[0])+" "+h.a+"\u2013"+(h.n-h.a):(h.a<h.n-h.a?E(N[1])+" "+(h.n-h.a)+"\u2013"+h.a:"level "+h.a+"\u2013"+h.a)));
    if(st&&ln.ml)chips.push("Opened "+ml(ln.ml[0])+" / "+ml(ln.ml[1]));
    if(ln.tot)chips.push("Total "+ln.tot);
    if(ln.hcp!=null&&ln.hcp!==0)chips.push(E(N[0])+" "+(ln.hcp>0?"+":"")+ln.hcp+" sets");
    return '<div class="tt-hero" id="tt-hero"><div class="tt-hh"><span>'+E(d.lg)+'</span><span>'+tag+'</span></div>'+line(0)+line(1)+(chips.length?'<div class="tt-chips">'+chips.map(function(c){return '<span>'+c+'</span>';}).join("")+'</div>':"")+'</div>';}

  function paintMatch(){var d=S.d;if(!d)return;var N=short2(d.a,d.b);
    var tabs=[["say","Picks"],["h2h","H2H"],["form","Form"],["sets","Sets"],["pts","Points"],["pat","Trends"]];if(d.status==="live")tabs.splice(1,0,["live","Live"]);
    if(!tabs.some(function(t){return t[0]===S.tab;}))S.tab="say";
    var seg='<div class="pw-seg lab-seg tt-seg">'+tabs.map(function(t){return '<button class="'+(t[0]===S.tab?"on":"")+'" onclick="ttSet(\'tab\',\''+t[0]+'\')">'+t[1]+'</button>';}).join("")+'</div>';
    var fb=function(k,v,l){return '<button class="'+(S[k]===v?"on":"")+'" onclick="ttSet(\''+k+'\',\''+v+'\')">'+l+'</button>';};
    var filt=(!d.locked&&(S.tab==="sets"||S.tab==="pts"||S.tab==="pat"||S.tab==="form"))?'<div class="lab-filt">'+(S.tab!=="form"&&d.h2h.n?'<div class="lab-fg">'+fb("vs","all","Vs everyone")+fb("vs","h2h","Vs each other")+'</div>':"")+'<div class="lab-fg">'+fb("win","20","Last 20")+fb("win","50","Last 50")+fb("win","all","All")+'</div></div>':"";
    if(!d.h2h.n&&S.vs==="h2h")S.vs="all";
    var body={say:tabSay,h2h:tabH2H,form:tabForm,sets:tabSets,pts:tabPts,pat:tabPat,live:tabLive}[S.tab](d,N);
    var none=(!d.ma.n||!d.mb.n)?'<div class="lab-miss">No finished matches on file yet for '+E(!d.ma.n&&!d.mb.n?d.a+" or "+d.b:(!d.ma.n?d.a:d.b))+'.</div>':"";
    el("list").innerHTML='<div class="tt">'+backBtn()+hero(d)+seg+filt+none+'<div class="panel">'+body+'</div>'+
      '<div class="lab-foot">'+(S.tab==="say"?"Model predictions, not guarantees. When a line is posted, the number weighs the sportsbook\u2019s price together with our model, because that has tested better than either one alone. Each pick locks when the match starts and gets graded, win or lose.":"Counted from finished TT Elite Series and Czech Liga Pro matches. Grey numbers come from fewer than 10.")+'</div></div>';}
  function gate(t,s){return llGateHTML("tt",t,s);}

  function tabSay(d,N){var s=d.say,F2=[d.a,d.b];
    if(!s)return '<div class="lab-empty">'+(d.why==="load"?"The model is warming up. Check back in a minute or two.":(d.why==="new"?"No prediction yet. The model needs 20 past matches from each player, and "+E(d.seen[0]<20?d.a:d.b)+" has "+Math.min.apply(null,d.seen)+".":"No prediction was locked in before this one started."))+'</div>';
    var k=s.k,h=s.hit||{},w=k.win,cb=_confBits(w.p,null);
    var bd=function(n){var b=s.band&&s.band[n];return b?'<div class="tt-band">Picks this strong hit <b>'+b[2]+'%</b> of the time in testing <small>('+Number(b[3]).toLocaleString()+' matches)</small></div>':"";};
    // the price test: our chance against the break-even at the posted price
    var need=function(n){var x=k[n],v=s.v&&s.v[n];if(!x.pr)return "";var be=(100/x.pr).toFixed(1),us=(100*x.p).toFixed(1),t='you need '+be+'% to break even and we have it at '+us+'%.';
      if(s.locked_in||!v)return 'Price was '+am(x.pr)+', which needs '+be+'% to break even.';
      return v==="yes"?'<b class="tt-v on">\u2605 Worth it at '+am(x.pr)+':</b> '+t:(v==="thin"?'<b class="tt-v">Small edge at '+am(x.pr)+', not proven yet:</b> '+t:(v==="fair"?'<b class="tt-v">About a fair price at '+am(x.pr)+':</b> '+t:'<b class="tt-v off">No value at '+am(x.pr)+':</b> '+t));};
    var o='<div class="pr-card tt-w"><div class="pr-top"><div><div class="pr-k">Predicted winner</div><div class="pr-win">'+E(F2[w.s])+(h.win!==undefined?" "+tick(h.win):"")+'</div></div><div class="pr-wp"><div class="pr-wpn">'+Math.round(100*w.p)+'%</div><div class="pr-k">win prob</div></div></div>'+
      '<div class="pr-conf"><span class="pr-k">Confidence</span>'+meter(w.p)+'</div>'+(w.pr?'<div class="tt-need">'+need("win")+'</div>':"")+bd("win")+'</div>';
    if(d.locked)return o+gate("Total and spread picks","Over or under, the sets spread and the exact score chances for "+N[0]+" and "+N[1]+", each with its own confidence meter.");
    var card=function(t,p,x,n,sub){return '<div class="tt-pick"><div class="tt-pt"><div><div class="pr-k">'+t+'</div><div class="tt-pv">'+p+(h[n]!==undefined?" "+tick(h[n]):"")+'</div></div><div class="tt-pp">'+Math.round(100*x.p)+'%</div></div><div class="pr-conf"><span class="pr-k">Confidence</span>'+meter(x.p)+'</div><div class="tt-need">'+sub+'</div>'+(need(n)?'<div class="tt-need">'+need(n)+'</div>':"")+bd(n)+'</div>';};
    o+=card("Total points",(k.tot.s==="o"?"Over ":"Under ")+k.tot.l,k.tot,"tot","Model expects about "+Math.round(s.tot)+" points."+(k.tot.bk?"":" No line posted yet, so this uses "+k.tot.l+"."));
    o+=card("Spread (sets)",E(N[k.spr.s])+" "+sg(k.spr.l),k.spr,"spr",(k.spr.l<0?E(N[k.spr.s])+" has to win by "+(k.spr.l<-2?"3 sets.":"2 or more sets."):E(N[k.spr.s])+" covers by winning or by losing "+(k.spr.l>2?"by 2 sets or fewer.":"3-2."))+(k.spr.bk?"":" No line posted yet."));
    var ex=s.ex,nm=[["3-0",0],["3-1",1],["3-2",2]],mx=Math.max.apply(null,ex);
    o+='<div class="tt-sub">Exact score chances</div><div class="tt-ex">'+[0,1].map(function(i){return '<div><b>'+E(N[i])+'</b>'+nm.map(function(x){var v=ex[i*3+x[1]];return '<div class="tt-er'+(v===mx?" top":"")+'"><span>'+x[0]+'</span><i><u style="width:'+Math.round(100*v/mx)+'%"></u></i><em>'+Math.round(100*v)+'%</em></div>';}).join("")+'</div>';}).join("")+'</div>';
    var fv=Math.round(100*s.s45),sw=Math.round(100*(1-s.s35));
    o+='<div class="lab-kv tt-len"><div><small>Ends in 3 sets</small><b>'+sw+'%</b><span>a typical match is 31%</span></div><div><small>Goes to 5 sets</small><b>'+fv+'%</b><span>a typical match is 31%</span></div></div>';
    return o;}
  function tabH2H(d,N){var h=d.h2h,n=h.n,b=n-h.a;if(!n)return '<div class="lab-empty">'+E(N[0])+' and '+E(N[1])+' haven\u2019t met in the matches on file.</div>';
    var lead=h.a>b?N[0]:(b>h.a?N[1]:null);
    var o='<div class="lab-rec"><div><b>'+h.a+'</b><span>'+E(N[0])+'</span></div><div class="lab-rec-m">'+(lead?E(lead)+" leads":"Level")+'<small>'+n+' meeting'+(n===1?"":"s")+'</small></div><div><b>'+b+'</b><span>'+E(N[1])+'</span></div></div>';
    if(!d.locked){var T=count(h.rows),sw=T.swpW+T.swpL;
      o+=kv([["Avg total points",mean(T.tot).toFixed(1),"from "+Math.min.apply(null,T.tot)+" to "+Math.max.apply(null,T.tot)],
        ["Ended 3-0",pc(sw,T.n)+"%",E(N[0])+" "+T.swpW+", "+E(N[1])+" "+T.swpL],
        ["Went to 5 sets",pc(T.five,T.n)+"%",T.five+" of "+T.n],
        ["Won the 1st set",E(N[0])+" "+T.fsW+", "+E(N[1])+" "+(T.n-T.fsW),"in "+T.n+" meeting"+(T.n===1?"":"s")]]);}
    var cap=S.more||d.locked?h.rows.length:12;
    o+='<div class="lab-list">'+h.rows.slice(0,cap).map(function(r){var t=sets(r.sc).reduce(function(s,x){return s+x[0]+x[1];},0);
      var ss=sets(r.sc),wa=ss.filter(function(x){return x[0]>x[1];}).length;
      return '<div class="lab-row"><span class="lab-d">'+dayOf(r.d)+'</span><div class="lab-rm"><span class="lab-ev"><b class="'+(r.w?"lab-wa":"lab-wb")+'">'+E(r.w?N[0]:N[1])+'</b> '+(r.w?wa+"-"+(ss.length-wa):(ss.length-wa)+"-"+wa)+'</span><span class="lab-sc">'+E(r.w?r.sc:flip(r.sc))+' <small>'+t+' pts</small></span></div></div>';}).join("")+'</div>';
    if(!d.locked&&h.rows.length>cap)o+='<button class="lab-showall" onclick="ttSet(\'more\',true)">Show all '+h.rows.length+' meetings</button>';
    if(d.locked&&n>h.rows.length)o+='<div class="lab-more">'+(n-h.rows.length)+' more meeting'+(n-h.rows.length===1?"":"s")+', with sweep, set and point averages, are in Pro.</div>'+llLockBtn("tt");
    return o;}
  function tabForm(d,N){var col=function(name,all){var rows=d.locked?all:pick(all),cap=S.more||d.locked?rows.length:12,w=rows.filter(function(r){return r.w;}).length;
      var k=0;for(var i=0;i<rows.length&&rows[i].w===rows[0].w;i++)k++;
      return '<div class="lab-fcol"><div class="lab-fh"><b>'+E(name)+'</b><span>'+w+'\u2013'+(rows.length-w)+(k>1?", "+(rows[0].w?"won":"lost")+" "+k+" straight":"")+'</span></div>'+
        (rows.slice(0,cap).map(function(r){return '<div class="lab-frow"><span class="fp '+(r.w?"w":"l")+'">'+(r.w?"W":"L")+'</span><span class="lab-fo">'+E(r.opp||"")+'<small class="lab-fe">'+dayOf(r.d)+'</small></span><span class="lab-fs">'+E(r.sc)+'</span></div>';}).join("")||'<div class="lab-empty">Nothing on file yet.</div>')+'</div>';};
    var o='<div class="lab-fgrid">'+col(d.a,d.ma.rows)+col(d.b,d.mb.rows)+'</div>';
    if(!d.locked&&!S.more&&Math.max(pick(d.ma.rows).length,pick(d.mb.rows).length)>12)o+='<button class="lab-showall" onclick="ttSet(\'more\',true)">Show more matches</button>';
    if(d.locked)o+='<div class="lab-more">Last 5 shown. Pro opens up to 150 matches for each player.</div>'+llLockBtn("tt");
    return o;}
  function tabSets(d,N){if(d.locked)return gate("Sets lab","First-set winners, 3-0 sweeps, comebacks and set-by-set win rates for "+N[0]+" and "+N[1]+".");
    var p=pools(d),A=count(p[0]),B=count(p[1]);
    var o=names(N,A,B)+rate("Match wins",A.w,A.n,B.w,B.n)+rate("Sets won",A.sw,A.sw+A.sl,B.sw,B.sw+B.sl)+
      rate("Won 3-0",A.swpW,A.n,B.swpW,B.n)+rate("Lost 0-3",A.swpL,A.n,B.swpL,B.n)+rate("Went to 5 sets",A.five,A.n,B.five,B.n)+rate("Won the 5th set",A.fiveW,A.five,B.fiveW,B.five);
    o+='<div class="tt-sub">Set by set</div>';for(var i=0;i<5;i++)o+=rate("Won set "+(i+1),A.kw[i],A.k[i],B.kw[i],B.k[i]);
    o+='<div class="tt-sub">How long their matches go</div>'+[3,4,5].map(function(k){return rate(k+" sets",A.len[k]||0,A.n,B.len[k]||0,B.n);}).join("");
    return o;}
  function pat(t,key,rows,A,B,now){var a=A.st[key[0]]||{n:0,nx:0,w:0},b=B.st[key[1]]||{n:0,nx:0,w:0};
    return '<div class="tt-pat'+(now?" now":"")+'"><div class="tt-ph">'+t+(now?'<em>right now</em>':"")+'</div>'+rows.map(function(r){return rate(r[0],a[r[1]],a.n,b[r[1]],b.n);}).join("")+'</div>';}
  function tabPat(d,N){if(d.locked)return gate("Trends","What "+N[0]+" and "+N[1]+" do next at every set score: after winning the first, down 0-2, level at 1-1 or 2-2.");
    var p=pools(d),A=count(p[0]),B=count(p[1]);
    // each side is read from its own score: "after winning set 1" is 1-0 for either player
    var G=[["After winning set 1",["1-0","1-0"],[["Wins set 2","nx"],["Wins the match","w"]]],["After losing set 1",["0-1","0-1"],[["Wins set 2","nx"],["Wins the match","w"]]],
      ["Level at 1-1",["1-1","1-1"],[["Wins set 3","nx"],["Wins the match","w"]]],["Up 2-0",["2-0","2-0"],[["Finishes it 3-0","nx"],["Wins the match","w"]]],
      ["Down 0-2",["0-2","0-2"],[["Wins set 3","nx"],["Comes all the way back","w"]]],["Up 2-1",["2-1","2-1"],[["Finishes it in 4","nx"],["Wins the match","w"]]],
      ["Down 1-2",["1-2","1-2"],[["Forces a 5th","nx"],["Wins the match","w"]]],["Level at 2-2",["2-2","2-2"],[["Wins the 5th","nx"]]]];
    return names(N,A,B)+G.map(function(g){return pat(g[0],g[1],g[2],A,B,false);}).join("");}
  function hist(xs,line,step){if(!xs.length)return "";var lo=Math.floor(Math.min.apply(null,xs)/step)*step,hi=Math.max.apply(null,xs),bins=[],mx=0;
    for(var k=lo;k<=hi;k+=step){var c=0,ov=0;for(var i=0;i<xs.length;i++)if(xs[i]>=k&&xs[i]<k+step){c++;if(xs[i]>line)ov++;}bins.push([k,c,ov]);if(c>mx)mx=c;}
    var ev=Math.max(1,Math.ceil(bins.length/7));
    return '<div class="lab-hist">'+bins.map(function(b,i){return '<div class="lab-hb'+(b[2]>b[1]/2||(b[1]===0&&b[0]>line)?" ov":"")+'"><i style="height:'+(mx?Math.max(b[1]?6:0,Math.round(100*b[1]/mx)):0)+'%"></i><span>'+(i%ev===0?b[0]:"")+'</span></div>';}).join("")+'</div>';}
  function slider(lab,val,lo,hi,key,mk){return '<div class="lab-sl"><div class="lab-slh"><span>'+lab+'</span><b>'+(key==="hc"&&val>0?"+":"")+val+'</b>'+(mk!=null?'<em>'+(+mk===+val?"market line":'market '+mk+' \u00b7 <a onclick="ttLine(\''+key+'\','+mk+')">reset</a>')+'</em>':"")+'</div><input type="range" min="'+lo+'" max="'+hi+'" step="1" value="'+val+'" oninput="ttSlide(\''+key+'\',this)" aria-label="'+_attr(lab)+'"></div>';}
  window.ttLine=function(k,v){S[k]=+v;keepScroll(paintMatch);};
  window.ttSlide=function(k,inp){S[k]=+inp.value;var box=el("tt-pts"),d=S.d;if(!box||!d)return;var t=document.createElement("div");t.innerHTML=ptsBody(d,short2(d.a,d.b));
    // swap everything but the slider being dragged
    var nx=t.firstChild,o=box.querySelector("input[type=range]"),n=nx.querySelector("input[type=range]");n.replaceWith(o);box.replaceWith(nx);try{o.focus();}catch(e){}};
  function half(v){return Math.floor(v)+0.5;}
  function tabPts(d,N){if(d.locked)return gate("Points lab","How often "+N[0]+" and "+N[1]+" go over any total or cover any points spread. Drag the line and the numbers move.");
    return '<div class="lab-fg tt-pm">'+[["tot","Match total"],["s1","Set 1 total"],["sp","Points spread"]].map(function(x){return '<button class="'+(S.pm===x[0]?"on":"")+'" onclick="ttSet(\'pm\',\''+x[0]+'\')">'+x[1]+'</button>';}).join("")+'</div>'+ptsBody(d,N);}
  function ptsBody(d,N){var p=pools(d),A=count(p[0]),B=count(p[1]),H=count(d.h2h.rows),ln=d.line||{},o='<div id="tt-pts">';
    var ov=function(xs,L){return xs.filter(function(v){return v>L;}).length;};
    if(S.pm==="sp"){
      if(S.hc==null)S.hc=d.say&&d.say.pm!=null?(d.say.pm>=0?-half(d.say.pm):half(-d.say.pm)):-2.5;
      var hc=S.hc,co=function(xs,q){return xs.filter(function(v){return v+q>0;}).length;};
      o+=slider(E(N[0])+" points spread",hc,-25.5,25.5,"hc",null)+names(N,A,B)+
        rate(E(N[0])+" "+(hc>0?"+":"")+hc+" / "+E(N[1])+" "+(-hc>0?"+":"")+(-hc),co(A.dif,hc),A.n,co(B.dif,-hc),B.n)+num("Avg points margin",mean(A.dif),mean(B.dif));
      if(H.n)o+='<div class="lab-h2hl">Against each other: '+E(N[0])+' '+(hc>0?"+":"")+hc+' in <b>'+co(H.dif,hc)+' of '+H.n+'</b></div>';
      return o+'</div>';}
    var key=S.pm==="tot"?"tot":"s1",sk=S.pm==="tot"?"tl":"t1",all=S.vs==="h2h"?A[key]:A[key].concat(B[key]);
    if(sk==="tl"&&S.tl==null)S.tl=ln.tot?(ln.tot%1===0.5?ln.tot:half(ln.tot)):(all.length?half(mean(all)):74.5);
    var L=S[sk];
    o+=slider(S.pm==="tot"?"Total points":"Points in set 1",L,S.pm==="tot"?40.5:11.5,S.pm==="tot"?130.5:30.5,sk,S.pm==="tot"&&ln.tot&&ln.tot%1===0.5?ln.tot:null)+hist(all,L,S.pm==="tot"?4:1)+
      '<div class="lab-hl"><span>\u25a0 over '+L+'</span> '+(S.vs==="h2h"?"in their meetings":"in both players\u2019 matches")+'</div>'+names(N,A,B)+
      rate("Over "+L,ov(A[key],L),A.n,ov(B[key],L),B.n)+rate("Under "+L,A.n-ov(A[key],L),A.n,B.n-ov(B[key],L),B.n)+num(S.pm==="tot"?"Avg total points":"Avg set 1 points",mean(A[key]),mean(B[key]));
    var mv=S.pm==="tot"&&d.say&&d.say.ov?d.say.ov[L.toFixed(1)]:null;
    if(mv!=null)o+='<div class="lab-h2hl">The model for this match: over '+L+' is <b>'+mv+'%</b>, under is <b>'+(100-mv)+'%</b></div>';
    if(H.n&&S.vs!=="h2h")o+='<div class="lab-h2hl">Against each other: over '+L+' in <b>'+ov(H[key],L)+' of '+H.n+'</b></div>';
    return o+'</div>';}
  function tabLive(d,N){var x=d.live;if(!x)return '<div class="lab-empty">The live read starts with the first point.</div>';
    if(d.locked)return gate("Live read","What "+N[0]+" and "+N[1]+" do from this exact set score, plus the total points pace, updated as they play.");
    var A=count(pick(d.ma.rows)),B=count(pick(d.mb.rows)),k=x.sa+"-"+x.sb,k2=x.sb+"-"+x.sa,H=count(d.h2h.rows),a=A.st[k]||{n:0,nx:0,w:0},b=B.st[k2]||{n:0,nx:0,w:0},setNo=x.sa+x.sb+1;
    var t=k==="0-0"?"From the start":("At "+x.sa+"\u2013"+x.sb+" in sets");
    var o='<div class="tt-pat now"><div class="tt-ph">'+t+'<em>right now</em></div>'+names(N,{n:a.n},{n:b.n})+rate("Wins set "+setNo,a.nx,a.n,b.nx,b.n)+(setNo<5?rate("Wins the match",a.w,a.n,b.w,b.n):"")+'</div>';
    var hh=H.st[k];if(hh&&hh.n)o+='<div class="lab-h2hl">At '+x.sa+"\u2013"+x.sb+' against each other: '+E(N[0])+' won the next set <b>'+hh.nx+' of '+hh.n+'</b>'+(setNo<5?' and the match <b>'+hh.w+' of '+hh.n+'</b>':"")+'</div>';
    var ss=sets(x.sc),played=ss.reduce(function(s,v){return s+v[0]+v[1];},0)+(x.cur?x.cur[0]+x.cur[1]:0),done=A.sw+A.sl+B.sw+B.sl;
    if(done){var sum=function(xs){return xs.reduce(function(s,v){return s+v;},0);},per=(sum(A.tot)+sum(B.tot))/done,s=((A.sw/((A.sw+A.sl)||1))+(1-B.sw/((B.sw+B.sl)||1)))/2;s=Math.min(.9,Math.max(.1,s));
      var c=x.cur||[0,0],curW=Math.min(.95,Math.max(.05,s+(c[0]-c[1])*.05)),m={},inSet=Math.max(0,Math.max(per,11+Math.min(c[0],c[1])+1)-(c[0]+c[1]));
      var more=curW*_labExpSets(s,x.sa+1,x.sb,3,m)+(1-curW)*_labExpSets(s,x.sa,x.sb+1,3,m),proj=Math.round(played+inSet+more*per),L=(d.line||{}).tot;
      o+='<div class="lab-read"><div><small>Total points</small><b>'+played+' played, on pace for about '+proj+'</b><span>'+(L?'Line '+L+'. ':"")+'Both players average '+per.toFixed(1)+' a set.</span></div>'+(L?'<span class="lab-st '+(played>L?"ok":"warn")+'">'+(played>L?"Over":(proj>L?"Leaning over":"Leaning under"))+'</span>':"")+'</div>';}
    return o;}

  /* ---------- menu ---------- */
  function menu(){fetch("/api/tt/nav",{cache:"no-store"}).then(function(r){return r.json();}).then(function(d){var n=el("tt-nav");if(n)n.style.display=d&&d.on?"":"none";}).catch(function(){});}
  menu();setInterval(function(){var n=el("tt-nav");if(n&&n.style.display==="none"&&!document.hidden)menu();},120000);
})();
