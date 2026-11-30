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


def run_harness(test, harness, names, **config):
    page = (ROOT / "portable/reporting.html").read_text(encoding="utf-8")
    source = "\n".join(function_source(page, name) for name in names)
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


VIEW_HARNESS = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
let input='';process.stdin.setEncoding('utf8');process.stdin.on('data',s=>input+=s);
process.stdin.on('end',async()=>{
 const config=JSON.parse(input),drawn=[],requests=[];let shown='';
 const nodes=new Map(),node=id=>{if(!nodes.has(id))nodes.set(id,{id,hidden:false,textContent:'',value:'',
  attrs:{},options:[],setAttribute(k,v){this.attrs[k]=String(v)},append(o){this.options.push(o)},
  replaceChildren(){}});return nodes.get(id)};
 const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {promise,resolve,reject}};
 const context={URLSearchParams,$:node,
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


if __name__ == "__main__":
    unittest.main()
