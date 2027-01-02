# -*- coding: utf-8 -*-
"""
漲停股隔日表現與跨日統計（漲停分頁的「隔日表現」「統計」）。
由 price_data/ 的每日行情計算，結果存 limit_up_stats.json，頁面打開時才讀取。
報酬以隔日參考價為基準（＝漲停價；遇除權息為除權息參考價），隔日＝下一個交易日，停牌則沒有資料。
"""

import json
from pathlib import Path

import limit_up_tracker
import new_high

OUT_FILE = Path(__file__).parent / "limit_up_stats.json"


def compute(data: list[dict]) -> list[list]:
    """data 依日期排序，每天 {code: [收盤, 昨收, 開, 高, 低, 量(張), 均價]}（舊檔可能沒有均價）。
    回傳 [[日序, 代號, 漲停價, 連續漲停天數, 隔日開%, 隔日均價%, 隔日收%, 隔日量比, 隔日續漲停,
    隔日開盤價, 隔日均價, 隔日收盤價]]"""
    rows, streak = [], {}
    for i, today in enumerate(data):
        up = [c for c, q in today.items() if limit_up_tracker.is_limit_up(q[0], q[1])]
        streak = {c: streak.get(c, 0) + 1 for c in up}
        nxt = data[i + 1] if i + 1 < len(data) else {}
        for c in sorted(up):
            row = [i, c, today[c][0], streak[c]]
            q = nxt.get(c)
            if q and q[1]:
                pct = lambda p: round((p / q[1] - 1) * 100, 2) if p else None
                vol = today[c][5]
                row += [pct(q[2]), pct(q[6] if len(q) > 6 else None), pct(q[0]),
                        round(q[5] / vol, 1) if vol else None, int(limit_up_tracker.is_limit_up(q[0], q[1])),
                        q[2], q[6] if len(q) > 6 else None, q[0]]
            rows.append(row)
    return rows


def update(sector_map: dict) -> None:
    days = new_high._day_files()
    rows = compute([new_high._load_json(new_high.PRICE_DIR / f"{d}.json", {}) for d in days])
    names = new_high._load_json(new_high.NAMES_FILE, {})
    old = new_high._load_json(OUT_FILE, {}).get("sector", {})   # 產業別這輪抓不到時沿用上次
    codes = sorted({r[1] for r in rows})
    OUT_FILE.write_text(json.dumps({
        "days": days, "rows": rows,
        "names": {c: names.get(c, "") for c in codes},
        "sector": {c: sector_map.get(c) or old.get(c) or "其他" for c in codes},
    }, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"  [漲停統計] {len(days)} 個交易日、{len(rows)} 筆漲停")


HTML_NEXT = """
<div class="card mb-3"><div class="card-body p-2 d-flex align-items-center gap-2 flex-wrap">
  <span class="fw-bold" style="color:#f97316">漲停隔日表現</span>
  <select id="lsDate" class="form-select form-select-sm lu-in" style="width:auto"></select>
  <span id="lsSub" style="color:var(--muted);font-size:.85rem"></span>
</div></div>
<div id="lsCards" class="ls-cards"></div>
<h6 class="ls-h">族群</h6><div class="ls-x"><table id="lsSector" class="ls-t"></table></div>
<h6 class="ls-h">個股</h6><div id="lsTags" class="ls-tags"></div>
<div class="ls-x"><table id="lsStocks" class="ls-t"></table></div>
<div class="ls-note">報酬從漲停價起算（隔日遇除權息則用參考價）。量比＝隔日成交量÷漲停日成交量。勝率＝隔日收盤上漲的比率。「較前日」是與前一個交易日的漲停股相比，單位為百分點。漲停時不一定買得到，僅供研究。</div>
"""

HTML_STATS = """
<h6 class="ls-h">每日漲停家數與隔日強度</h6>
<div class="ls-note" id="lsAll"></div>
<div style="height:360px"><canvas id="lsChart"></canvas></div>
<h6 class="ls-h">族群輪動（最近 15 個交易日）</h6>
<div class="ls-note">格內是漲停檔數，底色是這些股票隔日收盤的平均漲跌幅。點族群可篩選下方個股。</div>
<div class="ls-note ls-lg" id="lsLegend"></div>
<div class="ls-x"><table id="lsMatrix" class="ls-t"></table></div>
<h6 class="ls-h">族群統計</h6><div class="ls-x ls-y"><table id="lsSecAll" class="ls-t"></table></div>
<h6 class="ls-h">個股統計 <span id="lsPick"></span></h6>
<input id="lsQ" class="form-control form-control-sm lu-in" style="width:180px" placeholder="搜尋代號/名稱">
<div class="ls-x ls-y"><table id="lsStkAll" class="ls-t"></table></div>
<div class="ls-note">平均報酬與勝率只計隔日有成交的樣本；樣本少的數字參考性低。族群為官方產業別。</div>
"""

ASSETS = """
<style>
.ls-nav{display:flex;gap:6px;margin-bottom:10px}
.ls-nav button{background:var(--surface);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:4px 14px}
.ls-nav button.on{border-color:#f97316;color:#fb923c}
.lu-in{background:#2a2a3e!important;color:#e0e0e0!important;border-color:#555!important}
.ls-cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px}
.ls-card{background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:10px;text-align:center}
.ls-card>b{display:block;font-size:1.35rem}.ls-card small,.ls-note{color:var(--muted);font-size:.8rem}
.ls-h{margin:18px 0 8px;color:var(--text)}.ls-note{margin:6px 0}
.ls-x{overflow-x:auto}.ls-y{max-height:520px;overflow-y:auto}
.ls-t{width:100%;border-collapse:collapse;font-size:.9rem;white-space:nowrap;color:var(--text)}
.ls-t th{position:sticky;top:0;background:var(--surface);cursor:pointer;color:var(--muted);font-weight:600}
.ls-t th,.ls-t td{padding:5px 9px;border-bottom:1px solid var(--border);text-align:right}
.ls-t .l{text-align:left}.ls-t .code{color:#4fc3f7;font-weight:700}
.ls-up{color:#ef5350}.ls-dn{color:#4caf50}.ls-na{color:#888}.ls-n{color:#7dd3fc}.ls-pc{display:inline-block;min-width:4.6em}
.ls-tags{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px}
.ls-tags span,.ls-pick{cursor:pointer;border:1px solid var(--border);border-radius:10px;padding:2px 10px;font-size:.8rem;color:var(--text)}
.ls-tags span.on{border-color:#f97316;color:#fb923c}
#lsMatrix th,#lsMatrix td{text-align:center;min-width:40px}#lsMatrix .l{text-align:left}#lsMatrix td.l{cursor:pointer}
.ls-lg{display:flex;flex-wrap:wrap;gap:4px 12px}.ls-lg span{white-space:nowrap}.ls-lg i{display:inline-block;width:22px;height:13px;margin-right:5px;border-radius:2px;vertical-align:-2px}
</style>
<script>
(function(){
  var D=null, P={}, sec=null, tag=null, chart=null, sorts={};
  var $i=function(id){return document.getElementById(id);};
  var day=function(s){return s.slice(4,6)+'/'+s.slice(6);};
  var avg=function(a){a=a.filter(function(v){return v!=null;});return a.length?a.reduce(function(x,y){return x+y;},0)/a.length:null;};
  var pct=function(v){return v==null?'<span class="ls-na">-</span>':'<span class="'+(v>0?'ls-up':v<0?'ls-dn':'')+'">'+(v>0?'+':'')+v.toFixed(2)+'%</span>';};
  var price=function(v){return v==null?'<span class="ls-na">-</span>':v.toLocaleString();};
  var both=function(k){return function(v,r){return price(r[k])+'<span class="ls-pc">'+pct(v)+'</span>';};};   // 價位＋漲幅同一格
  var rate=function(v){return v==null?'-':v.toFixed(1)+'%';};
  function sum(rows){   // 一組漲停紀錄 → 平均報酬、勝率、續漲停
    var ok=rows.filter(function(r){return r.c!=null;}), n=ok.length;
    return {n:rows.length, ok:n, o:avg(ok.map(function(r){return r.o;})), a:avg(ok.map(function(r){return r.a;})), c:avg(ok.map(function(r){return r.c;})),
      w:n?ok.filter(function(r){return r.c>0;}).length/n*100:null, u:ok.filter(function(r){return r.u;}).length, ur:n?ok.filter(function(r){return r.u;}).length/n*100:null};
  }
  function group(rows,key){var g={};rows.forEach(function(r){(g[r[key]]=g[r[key]]||[]).push(r);});return g;}
  function table(id,cols,rows,def){   // cols: [標題, 欄位, 顯示函式, class]
    var s=sorts[id]=sorts[id]||{k:def,asc:false}, el=$i(id);
    rows=rows.slice().sort(function(a,b){var x=a[s.k],y=b[s.k];if(x==null||y==null)return (x==null)-(y==null);var d=x>y?1:x<y?-1:0;return s.asc?d:-d;});
    el.innerHTML='<thead><tr>'+cols.map(function(c){return '<th class="'+(c[3]||'')+'" data-k="'+c[1]+'">'+c[0]+(s.k===c[1]?(s.asc?' ▲':' ▼'):'')+'</th>';}).join('')+'</tr></thead><tbody>'+
      (rows.length?rows.map(function(r){return '<tr>'+cols.map(function(c){return '<td class="'+(c[3]||'')+'">'+(c[2]?c[2](r[c[1]],r):r[c[1]])+'</td>';}).join('')+'</tr>';}).join(''):'<tr><td class="l" colspan="'+cols.length+'">沒有資料</td></tr>')+'</tbody>';
    el.querySelectorAll('th').forEach(function(th){th.onclick=function(){var k=th.dataset.k;if(s.k===k)s.asc=!s.asc;else{s.k=k;s.asc=false;}table(id,cols,rows,def);};});
  }
  var RET=[['開盤','o',pct],['均價','a',pct],['收盤','c',pct]];
  function label(r){return r.c==null?'無資料':r.u?'續漲停':r.c>=5?'續強 5% 以上':r.c>=0?'小漲 0～5%':r.o>0?'開高收跌':'開低收跌';}
  var TAGS=['續漲停','續強 5% 以上','小漲 0～5%','開高收跌','開低收跌','無資料'];

  function renderNext(){
    var i=+$i('lsDate').value, rows=P.byDay[i]||[], t=sum(rows);
    $i('lsSub').textContent='漲停日 '+day(D.days[i])+' → 隔日 '+day(D.days[i+1]);
    var card=function(h,v,s){return '<div class="ls-card"><small>'+h+'</small><b>'+v+'</b><small>'+s+'</small></div>';};
    var up=function(rs,k){var x=rs.filter(function(r){return r[k]!=null;});return x.length?x.filter(function(r){return r[k]>0;}).length/x.length*100:null;};
    var win=function(k){   // 上漲比率，以及與前一個漲停日相差幾個百分點
      var a=up(rows,k), b=up(P.byDay[i-1]||[],k);if(a==null)return '尚無資料';
      var d=b==null?null:Math.round(a*10)/10-Math.round(b*10)/10;
      return '上漲比率 '+rate(a)+(d==null?'':'<span style="display:inline-block">（較前日 <span class="'+(d>.05?'ls-up':d<-.05?'ls-dn':'')+'">'+(d>.05?'+':'')+(Math.abs(d)<.05?0:d).toFixed(1)+'</span>）</span>');};
    $i('lsCards').innerHTML=card('開盤平均',pct(t.o),win('o'))+card('均價平均',pct(t.a),win('a'))+card('收盤平均',pct(t.c),win('c'))+card('續漲停','<span class="ls-n">'+t.u+'</span> 檔','共 '+t.n+' 檔漲停');
    var g=group(rows,'s');
    table('lsSector',[['族群','s',null,'l'],['檔數','n'],['勝率','w',rate]].concat(RET),Object.keys(g).map(function(k){var x=sum(g[k]);x.s=k;return x;}),'c');
    $i('lsTags').innerHTML=TAGS.map(function(x){var n=rows.filter(function(r){return label(r)===x;}).length;return n?'<span class="'+(tag===x?'on':'')+'" data-t="'+x+'">'+x+' <b class="ls-n">'+n+'</b></span>':'';}).join('');
    $i('lsTags').querySelectorAll('span').forEach(function(el){el.onclick=function(){tag=tag===el.dataset.t?null:el.dataset.t;renderNext();};});
    table('lsStocks',[['代號','k',null,'l code'],['名稱','nm',null,'l'],['漲停價','p',price],['連續漲停','st',function(v){return v+' 天';}],['量比','v',function(v){return v==null?'-':v.toFixed(1)+'x';}],
      ['開盤','o',both('op')],['均價','a',both('ap')],['收盤','c',both('cp')],['走勢','lb',null,'l'],['族群','s',null,'l']],
      rows.filter(function(r){return !tag||r.lb===tag;}),'c');
  }
  function renderStocksAll(){
    var q=$i('lsQ').value.trim().toLowerCase(), g=group(P.rows.filter(function(r){return (!sec||r.s===sec)&&(!q||(r.k+r.nm).toLowerCase().indexOf(q)>=0);}),'k');
    $i('lsPick').innerHTML=sec?'<span class="ls-pick">'+sec+' ×</span>':'';
    if(sec)$i('lsPick').firstChild.onclick=function(){sec=null;renderStocksAll();};
    table('lsStkAll',[['代號','k',null,'l code'],['名稱','nm',null,'l'],['族群','s',null,'l'],['漲停次數','n'],['勝率','w',rate],['續漲停率','ur',rate]].concat(RET,[['最近漲停','d',day]]),
      Object.keys(g).map(function(k){var x=sum(g[k]),r=g[k][g[k].length-1];x.k=k;x.nm=r.nm;x.s=r.s;x.d=D.days[r.i];return x;}),'n');
  }
  function heat(c){   // 族群輪動底色：2%、5% 分級
    if(c==null)return 'rgba(128,128,128,.35)';
    var a=Math.abs(c);return 'rgba('+(c>=0?'239,83,80,':'76,175,80,')+(a>=5?.75:a>=2?.45:.2)+')';
  }
  function renderStats(){
    $i('lsLegend').innerHTML=[['漲 5% 以上',5],['漲 2～5%',2],['漲 0～2%',0],['跌 0～2%',-.1],['跌 2～5%',-2],['跌 5% 以上',-5],['隔日沒有資料',null]].map(function(x){return '<span><i style="background:'+heat(x[1])+'"></i>'+x[0]+'</span>';}).join('');
    var byDay=D.days.map(function(d,i){return sum(P.byDay[i]||[]);}), t=sum(P.rows), N=D.days.length;
    $i('lsAll').innerHTML=D.days[0].slice(0,4)+'/'+day(D.days[0])+'～'+D.days[N-1].slice(0,4)+'/'+day(D.days[N-1])+'，共 '+N+' 個交易日、'+t.n.toLocaleString()+' 筆漲停。隔日平均：開盤 '+pct(t.o)+'、均價 '+pct(t.a)+'、收盤 '+pct(t.c)+'；勝率 '+rate(t.w)+'，續漲停率 '+rate(t.ur)+'。';
    if(chart)chart.destroy();
    var line=function(l,k,c){return {type:'line',label:l,data:byDay.map(function(x){return x[k];}),borderColor:c,backgroundColor:c,borderWidth:1.5,pointRadius:0,pointHoverRadius:4,yAxisID:'y1'};};
    var bar=function(l,f,c,h){return {type:'bar',label:l,data:byDay.map(f),backgroundColor:c,hoverBackgroundColor:h,stack:'n',yAxisID:'y',order:2};};
    chart=new Chart($i('lsChart'),{data:{labels:D.days.map(day),datasets:[line('隔日開盤','o','#4fc3f7'),line('隔日均價','a','#f2cc60'),line('隔日收盤','c','#ef5350'),
      bar('續漲停',function(x){return x.u;},'#f97316','#ffc46b'),bar('其餘漲停',function(x){return x.n-x.u;},'#3f5f7a','#a5d8ff')]},
      plugins:[{beforeDatasetsDraw:function(c){   // 滑鼠所在那天畫一條直向亮帶，長條很矮也看得出是哪一天
        var a=c.getActiveElements();if(!a.length)return;
        var r=c.chartArea,w=Math.max(c.scales.x.width/N,6);c.ctx.fillStyle='rgba(255,255,255,.14)';c.ctx.fillRect(a[0].element.x-w/2,r.top,w,r.bottom-r.top);}}],
      options:{responsive:true,maintainAspectRatio:false,animation:false,interaction:{mode:'index',intersect:false},
        plugins:{legend:{labels:{color:'#ccc',boxWidth:12}},tooltip:{callbacks:{label:function(c){return c.dataset.label+' '+(c.dataset.yAxisID==='y'?c.raw+' 檔':c.raw==null?'-':(c.raw>0?'+':'')+c.raw.toFixed(2)+'%');}}}},
        scales:{x:{stacked:true,ticks:{color:'#999',maxTicksLimit:12,maxRotation:0},grid:{display:false}},
          y:{stacked:true,title:{display:true,text:'漲停檔數',color:'#999'},ticks:{color:'#999'},grid:{display:false}},
          y1:{position:'right',title:{display:true,text:'隔日平均報酬',color:'#999'},ticks:{color:'#999',callback:function(v){return v+'%';}},grid:{color:'rgba(128,128,128,.2)'}}}}});
    var idx=[];for(var i=N-1;i>=Math.max(0,N-15);i--)idx.push(i);
    var g=group(P.rows.filter(function(r){return r.i>=N-15;}),'s');
    $i('lsMatrix').innerHTML='<thead><tr><th class="l">族群</th>'+idx.map(function(i){return '<th>'+day(D.days[i])+'</th>';}).join('')+'<th>合計</th></tr></thead><tbody>'+
      Object.keys(g).sort(function(a,b){return g[b].length-g[a].length;}).map(function(k){return '<tr><td class="l" data-s="'+k+'">'+k+'</td>'+idx.map(function(i){
        var x=sum(g[k].filter(function(r){return r.i===i;}));if(!x.n)return '<td></td>';
        return '<td style="background:'+heat(x.c)+'" title="隔日收盤平均 '+(x.c==null?'尚無資料':x.c.toFixed(2)+'%')+'">'+x.n+'</td>';}).join('')+'<td>'+g[k].length+'</td></tr>';}).join('')+'</tbody>';
    $i('lsMatrix').querySelectorAll('td.l').forEach(function(td){td.onclick=function(){sec=td.dataset.s;renderStocksAll();$i('lsPick').scrollIntoView({block:'center'});};});
    var a=group(P.rows,'s');
    table('lsSecAll',[['族群','s',null,'l'],['有漲停的天數','dn'],['漲停次數','n'],['勝率','w',rate],['續漲停率','ur',rate]].concat(RET),
      Object.keys(a).map(function(k){var x=sum(a[k]);x.s=k;x.dn=Object.keys(group(a[k],'i')).length;return x;}),'n');
    renderStocksAll();
  }
  function load(){
    return fetch('limit_up_stats.json',{cache:'no-cache'}).then(function(r){if(!r.ok)throw 0;return r.json();}).then(function(d){
      D=d;P.rows=d.rows.map(function(r){var o={i:r[0],k:r[1],nm:d.names[r[1]],s:d.sector[r[1]],p:r[2],st:r[3],o:r[4],a:r[5],c:r[6],v:r[7],u:r[8],op:r[9],ap:r[10],cp:r[11]};o.lb=label(o);return o;});
      P.byDay=group(P.rows,'i');
      var h='';for(var i=d.days.length-2;i>=0;i--)h+='<option value="'+i+'">'+d.days[i].slice(0,4)+'/'+day(d.days[i])+' 漲停</option>';
      $i('lsDate').innerHTML=h;$i('lsDate').onchange=function(){tag=null;renderNext();};$i('lsQ').oninput=renderStocksAll;
    });
  }
  window.lsShow=function(v,btn){
    btn.parentNode.querySelectorAll('button').forEach(function(b){b.classList.toggle('on',b===btn);});
    ['list','next','stats'].forEach(function(k){$i('ls-'+k).style.display=k===v?'':'none';});
    if(v==='list')return;
    (D?Promise.resolve():load()).then(v==='next'?renderNext:renderStats).catch(function(e){if(e)console.error(e);$i('ls-'+v).innerHTML='<div class="no-data">統計資料讀取失敗，請重新整理</div>';});
  };
})();
</script>
"""


def wrap_html(list_html: str) -> str:
    """把原本的漲停名單包成三個子頁：當日名單、隔日表現、統計"""
    return f"""<div class="ls-nav">
  <button class="on" onclick="lsShow('list',this)">當日名單</button>
  <button onclick="lsShow('next',this)">隔日表現</button>
  <button onclick="lsShow('stats',this)">統計</button>
</div>
<div id="ls-list">{list_html}</div>
<div id="ls-next" style="display:none">{HTML_NEXT}</div>
<div id="ls-stats" style="display:none">{HTML_STATS}</div>
{ASSETS}"""
