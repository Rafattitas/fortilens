"""Report page views, exercised with functions taken from the shipped page.

Each harness runs the page's own functions in Node with small synthetic stubs for
the elements and requests they use. Requests are deferred promises, so a test
decides when, and in which order, replies and failures arrive.
"""

import json
import shutil
import subprocess
import unittest
from pathlib import Path

from support.js_source import function_source

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")


def page_slice(page, start, end):
    """Top-level constants the functions use, from one marker to the next."""
    begin = page.index(start)
    return page[begin : page.index(end, begin)]


def run_harness(test, harness, names, *, slices=(), **config):
    page = (ROOT / "portable/reporting.html").read_text(encoding="utf-8")
    source = "\n".join(
        [page_slice(page, *markers) for markers in slices]
        + [function_source(page, name) for name in names]
    )
    result = subprocess.run(
        [NODE, "-e", harness],
        input=json.dumps({"source": source, **config}),
        text=True,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
    )
    test.assertEqual(result.returncode, 0, result.stderr)
    test.assertEqual(result.stdout, "PASS")


# A small stand-in for the page's document: elements, text, ids, data keys and
# focus. Run first in the same context, so the page's functions find it.
DOM = r"""
class TextNode{constructor(text){this.data=String(text);this.parentNode=null}get textContent(){return this.data}}
class Element{
 constructor(tag){Object.assign(this,{tagName:tag.toUpperCase(),childNodes:[],parentNode:null,dataset:{},
  attributes:{},hidden:false,disabled:false,style:{},className:'',listeners:{},id:'',value:'',title:'',type:''})}
 get classList(){const self=this,list=()=>self.className.split(/\s+/).filter(Boolean);
  return {contains:c=>list().includes(c),add:(...c)=>{self.className=[...new Set([...list(),...c])].join(' ')},
   remove:(...c)=>{self.className=list().filter(x=>!c.includes(x)).join(' ')},
   toggle(c,on=!list().includes(c)){on?this.add(c):this.remove(c);return on}}}
 get children(){return this.childNodes.filter(n=>n instanceof Element)}
 get firstChild(){return this.childNodes[0]||null}
 get lastChild(){return this.childNodes.at(-1)||null}
 get options(){return this.children.filter(c=>c.tagName==='OPTION')}
 get textContent(){return this.childNodes.map(n=>n.textContent).join('')}
 set textContent(text){this.replaceChildren();if(text!==''&&text!==null&&text!==undefined)this.append(String(text))}
 append(...nodes){for(let n of nodes){if(!(n instanceof Element||n instanceof TextNode))n=new TextNode(n);
  if(n.parentNode)n.parentNode.childNodes=n.parentNode.childNodes.filter(c=>c!==n);
  n.parentNode=this;this.childNodes.push(n)}}
 replaceChildren(...nodes){for(const n of this.childNodes)n.parentNode=null;this.childNodes=[];this.append(...nodes)}
 contains(n){for(;n;n=n.parentNode)if(n===this)return true;return false}
 get isConnected(){let n=this;while(n.parentNode)n=n.parentNode;return n===document.documentElement}
 setAttribute(k,v){this.attributes[k]=String(v)}
 getAttribute(k){return Object.hasOwn(this.attributes,k)?this.attributes[k]:null}
 removeAttribute(k){delete this.attributes[k]}
 hasAttribute(k){return Object.hasOwn(this.attributes,k)}
 addEventListener(type,f){(this.listeners[type]||=[]).push(f)}
 click(){for(const f of this.listeners.click||[])f({target:this})}
 focus(options){document.focused=this;this.focusOptions=options}
 show(){this.open=true}
 showModal(){this.open=true}
 close(){this.open=false}
 descendants(){return this.children.flatMap(c=>[c,...c.descendants()])}
 querySelectorAll(selector){
  const data=/^\[data-([a-z-]+)\]$/.exec(selector);
  if(data){const key=data[1].replace(/-([a-z])/g,(_,c)=>c.toUpperCase());
   return this.descendants().filter(e=>Object.hasOwn(e.dataset,key))}
  return this.descendants().filter(e=>e.tagName===selector.toUpperCase());
 }
 closest(tag){for(let n=this;n;n=n.parentNode)if(n.tagName===tag.toUpperCase())return n;return null}
}
globalThis.document={hidden:false,focused:null,documentElement:new Element('html'),body:new Element('body'),
 createElement:tag=>new Element(tag),createTextNode:text=>new TextNode(text),
 get activeElement(){return this.focused&&this.focused.isConnected?this.focused:this.body},
 querySelectorAll(s){return this.documentElement.querySelectorAll(s)},
 getElementById(id){return this.documentElement.descendants().find(e=>e.id===id)||null}};
document.documentElement.append(document.body);
// An id the test did not place is made on first use, like the page's static elements.
globalThis.$=id=>document.getElementById(id)||(()=>{const e=new Element('div');e.id=id;document.body.append(e);return e})();
globalThis.Element=Element;
"""

# The page's formatting helpers and the element() builder are constants, not functions.
FORMATTERS = ("const bytes = n =>", "function message(")

RATE_HARNESS = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
let input='';process.stdin.setEncoding('utf8');process.stdin.on('data',s=>input+=s);
process.stdin.on('end',()=>{
 const config=JSON.parse(input),c={state:{}};
 vm.createContext(c);vm.runInContext(config.dom+'\n'+config.source,c);
 try{
  const $=c.$;
  assert.equal(c.rate(null),'Not measured');assert.equal(c.rate(undefined),'Not measured');
  assert.equal(c.rate(0),'0 bps');assert.equal(c.rate(1500),'1.5 kbps');
  const link=(name,down,up)=>({interface:name,download_bps:down,upload_bps:up,
   sessions_now:down==null?null:12,speed:{down_mbps:100,up_mbps:20}});
  const live=links=>({totals:{download_bps:5e6,upload_bps:1e6,devices:2,sessions:12},
   totals_source:'INTERFACE_COUNTERS',listed:{download_bps:4e6,upload_bps:5e5},links,
   wan_interfaces:links.map(l=>l.interface),devices:[]});
  // After a counter reset a line has no rate: it reads "Not measured", never "0 bps",
  // and the all-lines figures say they leave it out.
  let r=live([link('uplink-a',5e6,1e6),link('uplink-b',null,null)]);
  c.lineTiles(r,c.lineNames(r),'',()=>{});
  const tiles=$('live-lines').children;
  assert.equal(tiles.length,3);
  assert.match(tiles[2].textContent,/↓Not measured↑Not measured/);
  assert(!tiles[2].textContent.includes('bps'),tiles[2].textContent);
  assert.match(tiles[2].title,/^Not measured: /);
  assert.match(tiles[1].textContent,/↓5\.0 Mbps of 100/);assert.equal(tiles[1].title,'');
  assert.match(tiles[0].textContent,/ · 1 of 2 lines measured$/);
  c.renderLiveTotals(r);
  assert.match($('live-stats').textContent,/WAN links \(1 of 2 lines measured\) · 4\.0 Mbps from listed devices/);
  c.liveBars('live-links',r.links,l=>l.interface);
  const bars=$('live-links').children;
  assert.match(bars[1].textContent,/Not measured$/);
  assert.match(bars[1].children[1].title,/^Not measured: /);
  assert.equal(bars[0].children[1].title,'Download 5.0 Mbps, upload 1.0 Mbps');
  // A measured zero stays 0 bps, and with every line measured there is no note.
  r=live([link('uplink-a',5e6,1e6),link('uplink-b',0,0)]);
  c.lineTiles(r,c.lineNames(r),'',()=>{});c.renderLiveTotals(r);
  assert.match($('live-lines').children[2].textContent,/↓0 bps of 100/);
  assert(!$('live-lines').textContent.includes('measured'));
  assert(!$('live-stats').textContent.includes('measured'));
  // Totals from listed devices already say so; no line count is added.
  r=live([link('uplink-a',5e6,1e6)]);r.totals_source='LISTED_SESSIONS';r.wan_interfaces.push('uplink-b');
  assert.equal(c.measuredNote(r),'');
  c.lineTiles(r,c.lineNames(r),'',()=>{});
  assert.match($('live-lines').children[2].textContent,/↓Not measured/);
  process.stdout.write('PASS');
 }catch(error){process.stderr.write(error.stack);process.exitCode=1}
});
"""

FOCUS_HARNESS = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
let input='';process.stdin.setEncoding('utf8');process.stdin.on('data',s=>input+=s);
process.stdin.on('end',async()=>{
 const config=JSON.parse(input),requests=[];
 const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {promise,resolve,reject}};
 const c={URLSearchParams,window:{innerWidth:1200},
  state:{auth:'synthetic',view:config.view,period:'today',inventory:[],livePaused:false,liveLine:''},
  params(){return new URLSearchParams({period:'today',search:'',vlan:''})},
  api(path){const d=deferred();requests.push({path,...d});return d.promise},
  message(){},errorText(){return 'Synthetic failure'},openDevice(){},loadLiveRecorded(){}};
 vm.createContext(c);vm.runInContext(config.dom+'\n'+config.source,c);
 const $=c.$,doc=c.document,settle=()=>new Promise(r=>setTimeout(r,5));
 // The page's static containers sit inside their section, as in reporting.html.
 const section=(id,children)=>{const s=doc.createElement('section');s.id=id;doc.body.append(s);
  for(const child of children){const e=doc.createElement('div');e.id=child;s.append(e)}return s};
 const keyed=(root,key)=>$(root).querySelectorAll('[data-focus-key]').find(e=>e.dataset.focusKey===key);
 const focused=()=>doc.activeElement;
 try{
  if(config.scenario==='live'){
   section('live-section',['live-lines','live-stats','live-compat','live-status','live-grid','live-devices-title',
    'live-coverage','live-recorded','live-devices','live-devices-empty','live-line-head','live-apps-title',
    'live-apps','live-apps-empty','live-vlans-title','live-vlans','live-links','live-pause']);
   const vlan={status:'MAPPED',vlan_id:10,interface:'staff',key:'vlan:10:staff'};
   const device=(id,down)=>({device_id:id,hostname:id,ip:'192.0.2.'+id.length,vlan,top_apps:[],sessions:3,
    download_bps:down,upload_bps:1000,lines:{'uplink-a':{download_bps:down,upload_bps:1000,sessions:3}}});
   const live=devices=>({observed_at:1,totals:{download_bps:9e6,upload_bps:2e6,devices:devices.length,sessions:9},
    totals_source:'INTERFACE_COUNTERS',listed:{download_bps:8e6,upload_bps:1e6},
    links:[{interface:'uplink-a',download_bps:9e6,upload_bps:2e6,speed:{down_mbps:100,up_mbps:20}},
     {interface:'uplink-b',download_bps:0,upload_bps:0,speed:null}],
    wan_interfaces:['uplink-a','uplink-b'],devices,applications:[],vlans:[]});
   c.state.liveReport=live([device('dev-1',5e6),device('dev-2',3e6)]);c.renderLive(c.state.liveReport);
   // A keyboard user on a device row keeps their place across the 10-second refresh.
   const before=keyed('live-devices','device:dev-2');before.focus();
   c.state.liveReport=live([device('dev-2',7e6),device('dev-1',1e6)]);c.renderLive(c.state.liveReport);
   assert.notEqual(focused(),before);assert.equal(before.isConnected,false);
   assert.equal(focused().dataset.focusKey,'device:dev-2');assert.equal(focused().focusOptions.preventScroll,true);
   // Choosing a line redraws its tiles; the chosen tile keeps focus.
   keyed('live-lines','line:uplink-b').focus();keyed('live-lines','line:uplink-b').click();
   assert.equal(focused().dataset.focusKey,'line:uplink-b');assert.equal(focused().getAttribute('aria-pressed'),'true');
   // A control the redraw keeps, such as Pause, is left alone; a device that left drops focus quietly.
   $('live-pause').focus();c.renderLive(c.state.liveReport);assert.equal(focused(),$('live-pause'));
   keyed('live-lines','line:').click();keyed('live-devices','device:dev-1').focus();
   c.renderLive(live([device('dev-2',7e6)]));assert.equal(focused(),doc.body);
  }else if(config.scenario==='people'){
   section('people-section',['people-note','people-stats','people-title','people-clear','people-body',
    'people-empty','people-count','people-devices-block','people-devices-title','people-devices','people-search','people-top']);
   $('people-top').value='25';
   const people=['person-a','person-b'].map((person,i)=>({person,devices:1,device_names:['pc-'+i],
    download_bytes:100,upload_bytes:10,total_bytes:110,last_event_ns:0}));
   const reply=(devices,person=null)=>({person,first_day:'2026-11-01',last_day:'2026-11-01',since_ns:1,start_utc:'2026-11-01T00:00:00Z',
    people,devices,summary:{total_bytes:220,people:2,devices:2,top_person:'person-a',coverage:1}});
   c.loadPeople();requests.at(-1).resolve(reply([]));await settle();
   const chosen=keyed('people-body','person:person-b');chosen.focus();chosen.click();
   assert.equal($('people-section').getAttribute('aria-busy'),'true');assert.equal(focused(),chosen);
   requests.at(-1).resolve(reply([{device_id:'dev-9',hostname:'pc-1',ip:'',mac:'',vlans:[],download_bytes:1,
    upload_bytes:1,total_bytes:2,last_event_ns:0}],'person-b'));await settle();
   assert.notEqual(focused(),chosen);assert.equal(focused().dataset.focusKey,'person:person-b');
   assert(focused().parentNode.parentNode.classList.contains('sel'));
   assert.equal($('people-section').getAttribute('aria-busy'),'false');
   // While person-a's reply loads, a redraw (search, Show) names the reply's person.
   keyed('people-body','person:person-a').click();c.renderPeople(c.state.peopleReport);
   assert.equal($('people-title').textContent,'person-b');
   assert.equal($('people-devices-title').textContent,'Devices used by person-b');
   requests.at(-1).resolve(reply([],'person-a'));await settle();
   assert.equal($('people-title').textContent,'person-a');
   // A shown person keeps Clear while the selection is already empty; the overview has none.
   c.peopleSelection().person=undefined;c.renderPeople(c.state.peopleReport);
   assert.equal($('people-clear').hidden,false);
   c.renderPeople(reply([]));assert.equal($('people-clear').hidden,true);
   assert.equal($('people-title').textContent,'People');
   // Recent 5 minutes shows no person; Clear drops the chosen one and the title follows.
   c.state.period='recent';c.selectPerson('person-b');await settle();
   assert.equal($('people-title').textContent,'person-b');assert.equal($('people-clear').hidden,false);
   c.selectPerson(undefined);await settle();
   assert.equal($('people-title').textContent,'People');assert.equal($('people-clear').hidden,true);
  }else if(config.scenario==='websites'){
   section('sites-section',['sites-note','sites-stats','sites-title','sites-clear','sites-body','sites-empty',
    'sites-count','sites-devices-block','sites-devices-title','sites-devices','sites-search','sites-top','range-label']);
   $('sites-top').value='25';
   const sites=['site-a.example','site-b.example'].map(site=>({site,devices:1,download_bytes:100,upload_bytes:10,total_bytes:110}));
   const reply=(devices,site=null)=>({site,enabled:true,retention_days:30,first_day:'2026-11-01',last_day:'2026-11-01',
    since_ns:1,start_utc:'2026-11-01T00:00:00Z',sites,devices,truncated:false,
    summary:{total_bytes:220,sites:2,top_site:'site-a.example',coverage:1}});
   c.loadWebsites();requests.at(-1).resolve(reply([]));await settle();
   const chosen=keyed('sites-body','site:site-b.example');chosen.focus();chosen.click();
   requests.at(-1).resolve(reply([{device_id:'dev-9',hostname:'pc-1',ip:'',mac:'',vlans:[],download_bytes:1,
    upload_bytes:1,total_bytes:2}],'site-b.example'));await settle();
   assert.equal(focused().dataset.focusKey,'site:site-b.example');
   assert(focused().parentNode.parentNode.classList.contains('sel'));
   // While site-a's reply loads, a redraw (search, Show) names the reply's website.
   keyed('sites-body','site:site-a.example').click();c.renderWebsites(c.state.sitesReport);
   assert.equal($('sites-title').textContent,'site-b.example');
   assert.equal($('sites-devices-title').textContent,'Devices that used site-b.example');
   assert(keyed('sites-body','site:site-b.example').parentNode.parentNode.classList.contains('sel'));
   assert.equal($('sites-clear').hidden,false);
   requests.at(-1).resolve(reply([],'site-a.example'));await settle();
   assert.equal($('sites-title').textContent,'site-a.example');
   // A shown website keeps Clear while the selection is already empty; the overview has none.
   c.siteSelection().site=undefined;c.renderWebsites(c.state.sitesReport);
   assert.equal($('sites-clear').hidden,false);
   c.renderWebsites(reply([]));assert.equal($('sites-clear').hidden,true);
   assert.equal($('sites-title').textContent,'Websites');
   // Recent 5 minutes shows no website; Clear drops the chosen one and the title follows.
   c.state.period='recent';c.selectSite('site-b.example');await settle();
   assert.equal($('sites-title').textContent,'site-b.example');assert.equal($('sites-clear').hidden,false);
   c.selectSite(undefined);await settle();
   assert.equal($('sites-title').textContent,'Websites');assert.equal($('sites-clear').hidden,true);
  }else if(config.scenario==='volume'){
   const day=(label,a,b)=>({label,lines:{'uplink-a':{download_bytes:a,upload_bytes:1,coverage_pct:100},
    'uplink-b':{download_bytes:b,upload_bytes:1,coverage_pct:100}}});
   c.state.volume={bucket:'day',start:'',end:'',lines:[
    {interface:'uplink-a',download_bytes:3e9,upload_bytes:2,coverage_pct:100},
    {interface:'uplink-b',download_bytes:2e9,upload_bytes:2,coverage_pct:100}],
    buckets:[day('2026-11-01',1e9,1e9),day('2026-11-02',2e9,1e9)]};
   c.renderVolume(c.state.volume);
   // The chooser is filled with the chart, not later, so focus can be put back at once.
   const choice=keyed('wan-volume','line:uplink-b');choice.focus();choice.click();
   assert.equal(choice.isConnected,false);assert.equal(focused().dataset.focusKey,'line:uplink-b');
   assert.equal(focused().getAttribute('aria-pressed'),'true');assert.equal(c.state.volumeLine,'uplink-b');
  }else if(config.scenario==='details'){
   section('live-section',['live-devices']);
   const button=key=>{const b=doc.createElement('button');b.dataset.focusKey=key;$('live-devices').replaceChildren(b);return b};
   const first=button('device:dev-2');first.focus();c.showDetails();
   assert.equal($('details').open,true);
   // Live usage redraws while the details are open; closing returns to the new button.
   const redrawn=button('device:dev-2');$('details').focus();c.detailsClosed();
   assert.equal(focused(),redrawn);
   const kept=button('device:dev-3');kept.focus();c.showDetails();$('details').focus();c.detailsClosed();
   assert.equal(focused(),kept);
  }else throw Error('unknown scenario');
  process.stdout.write('PASS');
 }catch(error){process.stderr.write(error.stack);process.exitCode=1}
});
"""

SIGNOUT_HARNESS = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
let input='';process.stdin.setEncoding('utf8');process.stdin.on('data',s=>input+=s);
process.stdin.on('end',async()=>{
 const config=JSON.parse(input),intervals=new Map(),fetches=[];let next=1;
 const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {promise,resolve,reject}};
 const c={AbortController,Promise,URLSearchParams,clearTimeout,
  // Request deadlines must not keep the test process waiting.
  setTimeout(fn,ms){const t=setTimeout(fn,ms);t.unref();return t},
  setInterval(fn){const id=next++;intervals.set(id,fn);return id},clearInterval(id){intervals.delete(id)},
  fetch(path){const d=deferred();fetches.push({path,...d});return d.promise},
  state:{auth:'synthetic-basic',portal:true,view:'live',livePaused:false},
  clearReportCache(){},renderLive(){c.state.drawn=true}};
 vm.createContext(c);vm.runInContext(config.dom+'\n'+config.source,c);
 const settle=()=>new Promise(r=>setTimeout(r,5));
 const reply=(f,status,payload={})=>f.resolve({status,ok:status<400,json:async()=>payload});
 const failure=promise=>promise.then(()=>null,error=>error);
 try{
  const $=c.$,name='synthetic-person-a';
  // What the signed-in viewer had open.
  Object.assign(c.state,{peopleReport:{people:[]},sitesReport:{sites:[]},appsReport:{applications:[]},
   people:{person:name},sites:{site:'site.example'},apps:{category:'GenAI'},
   liveLine:'uplink-a',volume:{lines:[]},volumeLine:'uplink-a',usageLine:'uplink-a'});
  for(const id of ['people-body','people-devices','sites-body','sites-devices','apps-body','apps-chart',
   'live-devices','live-lines','live-stats','wan-volume','wan-usage','details-content'])
   $(id).append(c.document.createElement('tr'),name);
  for(const id of ['people-title','people-devices-title','details-title'])$(id).textContent=name;
  for(const id of ['search','apps-search','sites-search','people-search'])$(id).value=name;
  $('people-clear').hidden=false;
  const stale=failure(c.api('/api/websites?period=today'));
  c.startLive();
  const live=fetches.find(f=>f.path==='/api/live');
  assert(live);assert.equal(intervals.size,1);
  c.signedOut();
  assert.equal(intervals.size,0,'Live polling continued after sign-out');
  assert(!c.document.documentElement.textContent.includes(name),'The old sign-in stays in the page');
  for(const key of ['peopleReport','sitesReport','appsReport','people','sites','apps','liveLine',
   'liveReport','volume','volumeLine','usageLine'])
   assert.equal(c.state[key],undefined,key);
  for(const id of ['search','apps-search','sites-search','people-search'])assert.equal($(id).value,'',id);
  assert.equal($('people-clear').hidden,true);
  assert.equal($('people-title').textContent,'People');
  // The viewer signs in again before the old requests answer.
  c.state.auth='synthetic-basic-2';$('login').hidden=true;
  reply(live,200,{totals:{},devices:[],applications:[],vlans:[],links:[],observed_at:1});
  reply(fetches[0],401);
  assert.equal((await stale).code,'authentication_required');await settle();
  assert.equal(c.state.drawn,undefined,'A Live reply of the old sign-in was drawn');
  assert.equal(c.state.auth,'synthetic-basic-2','A 401 of the old sign-in ended the new one');
  assert.equal($('login').hidden,true);
  // A request of the new sign-in that is refused still ends it.
  const fresh=failure(c.api('/api/websites?period=today'));
  reply(fetches.at(-1),401);await fresh;
  assert.equal(c.state.auth,'');assert.equal($('login').hidden,false);
  process.stdout.write('PASS');
 }catch(error){process.stderr.write(error.stack);process.exitCode=1}
});
"""

VIEW_HARNESS = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
let input='';process.stdin.setEncoding('utf8');process.stdin.on('data',s=>input+=s);
process.stdin.on('end',async()=>{
 const config=JSON.parse(input),drawn=[],requests=[];let shown='';
 const nodes=new Map(),node=id=>{if(!nodes.has(id))nodes.set(id,{id,hidden:false,textContent:'',value:'',
  attrs:{},options:[],setAttribute(k,v){this.attrs[k]=String(v)},append(o){this.options.push(o)},
  replaceChildren(){}});return nodes.get(id)};
 const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {promise,resolve,reject}};
 const context={URLSearchParams,$:node,document:{activeElement:null},
  state:{auth:'synthetic',busy:false,pending:false,report:null,view:config.view,period:'today'},
  params(){return new URLSearchParams({period:context.state.period,search:'',vlan:node('vlan').value})},
  message(text){shown=text||''},errorText(){return 'Synthetic failure'},
  api(path){const d=deferred();requests.push({path,...d});return d.promise},
  element(tag,text){return {tag,textContent:text,value:''}},
  reuseReport:async()=>null,clearReportCache(){},rememberReport(){},
  renderStats(r){drawn.push('report:'+r.period)},renderVlans(){},renderDevices(){},
  renderReportSummary(){},renderQuality(){},shareEvidence(){},
  peopleSelection:()=>({}),siteSelection:()=>({}),appSelection:()=>({}),
  renderPeople(r){drawn.push('people:'+r.period)},renderWebsites(r){drawn.push('websites:'+r.period)},
  renderApplications(r){drawn.push('applications:'+r.period)},
  clearPeople(){drawn.push('cleared')},clearWebsites(){drawn.push('cleared')},clearApplications(){drawn.push('cleared')},
 };
 vm.createContext(context);vm.runInContext(config.source,context);
 const settle=()=>new Promise(r=>setTimeout(r,5));
 const find=prefix=>requests.find(r=>r.path.startsWith(prefix));
 const busy=()=>node(config.section).attrs['aria-busy'];
 try{
  if(config.scenario==='own_data'){
   node('range-label').textContent='2026-11-01';
   context.loadSelection();
   assert(!find('/api/report'),'The view waited on the device report');
   const own=find(config.route+'?');
   assert(own,'The view did not read its own data');
   assert.equal(new URLSearchParams(own.path.split('?')[1]).get('period'),'today');
   assert.equal(busy(),'true','The old rows are not marked as loading');
   // The VLAN filter is filled from the inventory, without a device report.
   find('/api/inventory').resolve({interfaces:[{name:'staff',type:'vlan',vlan_id:10,parent:'internal'}]});
   own.resolve({period:'today',devices:[{vlans:[{key:'interface:lab',status:'NOT_VLAN',interface:'lab'}]}]});
   await settle();
   assert.deepEqual(drawn,[config.view+':today']);
   assert.equal(busy(),'false');
   assert.deepEqual(node('vlan').options.map(o=>o.value).sort(),['interface:lab','vlan:10:staff']);
  }else if(config.scenario==='own_failure'){
   node('range-label').textContent='2026-11-01';
   context.loadSelection();
   find(config.route+'?').reject(Error('synthetic busy report reader'));await settle();
   assert.deepEqual(drawn,['cleared'],'The failed view kept its old rows');
   assert.equal(node('range-label').textContent,'Report unavailable');
   assert.equal(shown,'Synthetic failure');assert.equal(busy(),'false');
   // The next read clears the failure, as the device report does.
   context.loadSelection();assert.equal(shown,'','The failure stayed shown over the next read');
   requests.at(-1).resolve({period:'today',devices:[]});await settle();
   // A failure for a view already left is not shown on the new one.
   drawn.length=0;shown='';node('range-label').textContent='2026-11-01';
   context.loadSelection();context.state.view='devices';
   requests.at(-1).reject(Error('synthetic failure after leaving'));await settle();
   assert.equal(shown,'');assert.equal(node('range-label').textContent,'2026-11-01');
  }else if(config.scenario==='report_dropped'){
   // A device report on its way when the view changes the period is dropped, not sent again.
   context.state.view='devices';const first=context.loadReport();
   context.state.view=config.view;context.state.period='week';context.loadSelection();
   find('/api/report').resolve({period:'today'});await first;await settle();
   assert.equal(requests.filter(r=>r.path.startsWith('/api/report')).length,1);
   assert(!drawn.includes('report:today'));assert.equal(context.state.report,null);
   assert.equal(context.state.busy,false);assert.equal(context.state.pending,false);
   // Its failure is not shown either.
   const second=context.loadReport();context.state.period='month';context.loadSelection();
   requests.filter(r=>r.path.startsWith('/api/report')).at(-1).reject(Error('synthetic'));await second;await settle();
   assert.equal(shown,'');
  }else if(config.scenario==='report_view'){
   context.loadSelection();
   assert(find('/api/report?'));assert.equal(requests.length,1);
   find('/api/report?').resolve({period:'today'});await settle();
   assert.deepEqual(drawn,['report:today']);
  }else throw Error('unknown scenario');
  process.stdout.write('PASS');
 }catch(error){process.stderr.write(error.stack);process.exitCode=1}
});
"""

VIEW_FUNCTIONS = (
    "latest",
    "invalidate",
    "keepFocus",
    "loadReport",
    "loadSelection",
    "loadViewData",
    "markLoading",
    "viewUnavailable",
    "vlanOptions",
    "configuredVlans",
    "vlanName",
    "loadPeople",
    "loadWebsites",
    "loadApplications",
)
OWN_DATA_VIEWS = {
    "people": ("/api/people", "people-section"),
    "websites": ("/api/websites", "sites-section"),
    "applications": ("/api/applications", "apps-section"),
}


@unittest.skipUnless(NODE, "Report page view tests require development-only Node.js.")
class ViewDataTests(unittest.TestCase):
    """Applications, Websites and People never wait on the hidden device report."""

    def run_views(self, scenario):
        for view, (route, section) in OWN_DATA_VIEWS.items():
            with self.subTest(view=view):
                run_harness(
                    self,
                    VIEW_HARNESS,
                    VIEW_FUNCTIONS,
                    scenario=scenario,
                    view=view,
                    route=route,
                    section=section,
                )

    def test_a_new_selection_reads_the_view_data_directly_and_fills_the_vlan_filter(self):
        self.run_views("own_data")

    def test_a_failed_view_read_clears_its_rows_and_names_no_range(self):
        self.run_views("own_failure")

    def test_a_device_report_on_its_way_is_dropped_when_the_view_takes_over(self):
        self.run_views("report_dropped")

    def test_report_views_still_read_the_device_report(self):
        for view in ("devices", "reports", "vlans", "overview"):
            with self.subTest(view=view):
                run_harness(
                    self,
                    VIEW_HARNESS,
                    VIEW_FUNCTIONS,
                    scenario="report_view",
                    view=view,
                    section="stats",
                )


@unittest.skipUnless(NODE, "Report page view tests require development-only Node.js.")
class LiveRateTests(unittest.TestCase):
    """A line without a counter rate is unknown, not 0 bps."""

    def test_an_unmeasured_line_reads_not_measured_and_the_total_says_so(self):
        run_harness(
            self,
            RATE_HARNESS,
            (
                "rate",
                "liveBars",
                "meter",
                "badge",
                "stat",
                "lineTiles",
                "lineNames",
                "measuredNote",
                "renderLiveTotals",
            ),
            slices=(FORMATTERS, ("const NOT_MEASURED = ", "function rate(")),
            dom=DOM,
        )


@unittest.skipUnless(NODE, "Report page view tests require development-only Node.js.")
class SignOutTests(unittest.TestCase):
    """Sign-out leaves nothing of the old sign-in running or on the page."""

    def test_sign_out_stops_live_clears_every_view_and_ignores_old_401s(self):
        run_harness(
            self,
            SIGNOUT_HARNESS,
            (
                "latest",
                "invalidate",
                "signedOut",
                "stopLive",
                "startLive",
                "loadLive",
                "clearApplications",
                "clearWebsites",
                "clearPeople",
            ),
            slices=(
                ("// Transport boundary:", "// End transport boundary."),
                ("let liveTimer = null;", "function startLive("),
            ),
            dom=DOM,
        )


FOCUS_HELPERS = ("keepFocus", "keyedElement")
LIVE_FUNCTIONS = (
    "latest",
    "invalidate",
    "renderLive",
    "drawLive",
    "lineNames",
    "measuredNote",
    "lineTiles",
    "meter",
    "badge",
    "stat",
    "rate",
    "renderLiveTotals",
    "renderLiveRest",
    "liveRows",
    "liveCoverage",
    "linePills",
    "sdwanText",
    "ruleTags",
    "shareCell",
    "percent",
    "prettyLabel",
    "profileText",
    "detectionText",
    "vlanName",
    "liveBars",
    "liveNotes",
    "labelRow",
)
PEOPLE_FUNCTIONS = (
    "latest",
    "loadPeople",
    "renderPeople",
    "peopleSelection",
    "selectPerson",
    "clearPeople",
    "markLoading",
    "viewUnavailable",
    "vlanOptions",
    "configuredVlans",
    "vlanName",
    "seenText",
    "percent",
    "stat",
    "labelRow",
    "detectionText",
)
WEBSITES_FUNCTIONS = (
    "latest",
    "loadWebsites",
    "renderWebsites",
    "siteSelection",
    "selectSite",
    "clearWebsites",
    "markLoading",
    "viewUnavailable",
    "vlanOptions",
    "configuredVlans",
    "vlanName",
    "percent",
    "stat",
    "labelRow",
    "profileText",
    "detectionText",
)
VOLUME_FUNCTIONS = (
    "renderVolume",
    "volumeChart",
    "lineButtons",
    "lineTotal",
    "shareCell",
    "percent",
    "labelRow",
)


@unittest.skipUnless(NODE, "Report page view tests require development-only Node.js.")
class FocusTests(unittest.TestCase):
    """Redrawing a list gives keyboard focus back to the same item."""

    def run_focus(self, scenario, names, view="live"):
        run_harness(
            self,
            FOCUS_HARNESS,
            FOCUS_HELPERS + names,
            slices=(FORMATTERS, ("const NOT_MEASURED = ", "function rate(")),
            dom=DOM,
            scenario=scenario,
            view=view,
        )

    def test_live_refresh_and_line_choice_keep_focus(self):
        self.run_focus("live", LIVE_FUNCTIONS)

    def test_choosing_a_person_keeps_focus_on_that_person(self):
        self.run_focus("people", PEOPLE_FUNCTIONS, view="people")

    def test_choosing_a_website_names_the_reply_while_another_loads(self):
        self.run_focus("websites", WEBSITES_FUNCTIONS, view="websites")

    def test_choosing_a_line_in_usage_per_line_keeps_focus(self):
        self.run_focus("volume", VOLUME_FUNCTIONS, view="wan")

    def test_closing_details_returns_to_the_redrawn_button(self):
        self.run_focus("details", ("showDetails", "detailsClosed"))


if __name__ == "__main__":
    unittest.main()
