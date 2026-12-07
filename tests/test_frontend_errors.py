"""Exercise actual inline/browser transport functions with synthetic Node mocks."""

import ast
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from support.js_source import compact, function_source

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
HARNESS = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
let input='';process.stdin.setEncoding('utf8');process.stdin.on('data',s=>input+=s);
process.stdin.on('end',async()=>{
 const config=JSON.parse(input),secret='synthetic-browser-private-detail';
 let calls=0,jsonReads=0,signouts=0,lastOptions,notice='';
 const timers=new Set(),nodes=new Map();
 const node=id=>{if(!nodes.has(id))nodes.set(id,{disabled:false,textContent:'Refresh',hidden:false,replaceChildren(){},value:''});return nodes.get(id)};
 const context={AbortController,Promise,URLSearchParams,
  state:{csrf:'synthetic-csrf',auth:'synthetic-basic',portal:true,busy:false,pending:false,report:null},
  setTimeout(fn,ms){let id;id=setTimeout(()=>{timers.delete(id);fn()},Math.min(ms,12));timers.add(id);return id},
  clearTimeout(id){timers.delete(id);clearTimeout(id)},
  signedOut(){signouts++;context.state.csrf='';context.state.auth=''},
  $:node,notice(text){notice=text},message(text){notice=text},
  params(){return new URLSearchParams({period:'today'})},
  fetch:async(path,options)=>{
   calls++;lastOptions=options;
   if(config.scenario==='network')throw Error(secret);
   if(config.scenario==='fetch_timeout')return new Promise(()=>{});
   return {status:config.status||200,ok:!config.status||config.status<400,json:async()=>{
    jsonReads++;
    if(config.scenario==='body_timeout')return new Promise(()=>{});
    if(config.scenario==='bad_json'||config.scenario==='unauthorized')throw Error(secret);
    return config.payload;
   }};
  }
 };
 vm.createContext(context);vm.runInContext(config.source,context);
 try{
  if(config.scenario==='button'){
   const button={id:'synthetic',disabled:false,textContent:'Apply'};
   await context.action(button,async()=>{throw Error(secret)});
   assert.equal(button.disabled,false);assert.equal(button.textContent,'Apply');assert(!notice.includes(secret));
  }else if(config.scenario==='report_cleanup'){
   context.state.pending=true;context.state.report={private:secret};
   context.api=async()=>{calls++;throw Error(secret)};
   await context.loadReport();
   assert.equal(context.state.busy,false);assert.equal(context.state.pending,false);
   assert.equal(context.state.report,null);assert.equal(node('refresh').disabled,false);
   assert.equal(calls,1);assert(!notice.includes(secret));
  }else{
   let result,error;
   try{result=await context.api(config.path||'/api/synthetic',...(config.write?[{revision:0}]:[]))}catch(e){error=e}
   assert.equal(calls,1);
   if(config.expect_error){
    assert(error);assert.equal(error.code,config.expect_error);assert(!context.errorText(error).includes(secret));
    if(config.write&&['network','timeout','invalid_response'].includes(error.code))assert(error.message.includes('may have completed'));
   }else{assert.equal(error,undefined);assert.deepEqual(JSON.parse(JSON.stringify(result)),config.payload)}
   if(config.scenario==='unauthorized'){assert.equal(signouts,1);assert.equal(jsonReads,0)}
   if(config.scenario==='success'&&config.kind==='management'&&config.write){
    assert.equal(lastOptions.headers['X-CSRF-Token'],'synthetic-csrf');assert.equal(lastOptions.method,'POST');
   }
  }
  assert.equal(timers.size,0);process.stdout.write('PASS');
 }catch(error){process.stderr.write(error.stack);process.exitCode=1}
});
"""


@unittest.skipUnless(NODE, "Browser transport tests require development-only Node.js.")
class FrontendErrorTests(unittest.TestCase):
    def test_monitoring_clock_alignment_is_bounded_capability_gated_and_preserves_ranges(self):
        harness = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
let input='';process.stdin.setEncoding('utf8');process.stdin.on('data',part=>input+=part);
process.stdin.on('end',()=>{
 const context={URL,Date:{now:()=>1793696400000},location:{origin:'http://testserver'}};
 vm.createContext(context);vm.runInContext(JSON.parse(input).source,context);
 const now=1793696400,base='/grafana/d/fixture/?kiosk&theme=dark&var-sla=Google%2FDNS';
 assert.equal(context.monitoringClockOffset(undefined),undefined);
 assert.equal(context.monitoringClockOffset(now+30),0);
 assert.equal(context.monitoringClockOffset(now-60),0);
 for(const bad of [null,'1793696400',NaN,Infinity,-1,now+86401,now-86401]){
  assert.equal(context.monitoringClockOffset(bad),null);
  assert.equal(context.monitoringLaunch(base,context.monitoringClockOffset(bad),true).path,base);
  assert.match(context.monitoringClockNotice(null,false),/unavailable/);
 }
 for(const offset of [2612,-2612,86400,-86400]){
  assert.equal(context.monitoringClockOffset(now+offset),offset);
  const result=context.monitoringLaunch(base,offset,true),url=new URL(result.path,'http://testserver');
  assert.equal(result.aligned,true);assert.equal(url.searchParams.get('fortilens-clock'),'server');
  assert.equal(url.searchParams.has('from'),false);assert.equal(url.searchParams.has('to'),false);
  assert.equal(url.searchParams.has('refresh'),false);
  assert.equal(url.searchParams.get('var-sla'),'Google/DNS');
  assert.equal(url.searchParams.has('kiosk'),true);assert.equal(url.searchParams.get('theme'),'dark');
  assert.match(context.monitoringClockNotice(offset,true),/Monitoring uses server time/);
  assert.match(context.monitoringClockNotice(offset,true),/data have not been changed/);
 }
 for(const explicit of ['&from=now-1h','&to=now','&from=123&to=456&refresh=5m']){
  const before=new URL(base+explicit,'http://testserver');
  const launch=context.monitoringLaunch(base+explicit,2612,true),after=new URL(launch.path,'http://testserver');
  assert.equal(launch.aligned,true);
  for(const [key,value] of before.searchParams)assert.equal(after.searchParams.get(key),value);
  assert.equal(after.searchParams.get('fortilens-clock'),'server');
 }
 for(const supported of [undefined,false,'true']){
  const launch=context.monitoringLaunch(base,2612,supported);
  assert.equal(launch.path,base);assert.equal(launch.aligned,false);
 }
 assert.equal(context.monitoringLaunch(base,0,true).path,base);
 assert.equal(context.monitoringLaunch(base,undefined,true).path,base);
 assert.equal(context.monitoringClockNotice(undefined,false),'');
 assert.equal(context.monitoringClockNotice(0,false),'');
 assert.match(context.monitoringClockNotice(2612,false),/range has not been changed/);
 process.stdout.write('PASS');
});
"""
        for relative in ("management/static/app.js", "portable/reporting.html"):
            with self.subTest(relative=relative):
                text = (ROOT / relative).read_text(encoding="utf-8")
                start = text.index("// Monitoring time alignment:")
                end = text.index("// End monitoring time alignment.", start)
                result = subprocess.run(
                    [NODE, "-e", harness],
                    input=json.dumps({"source": text[start:end]}),
                    text=True,
                    encoding="utf-8",
                    capture_output=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, "PASS")

    def source(self, kind, extra=()):
        path = "management/static/app.js" if kind == "management" else "portable/reporting.html"
        text = (ROOT / path).read_text(encoding="utf-8")
        start = text.index("// Transport boundary:")
        end = text.index("// End transport boundary.", start)
        source = text[start:end]
        for name in extra:
            source += "\n" + function_source(text, name)
        return source

    def run_case(self, kind, scenario, **options):
        extra = (
            ("action",)
            if scenario == "button"
            else ("latest", "loadReport")
            if scenario == "report_cleanup"
            else ()
        )
        payload = {
            "kind": kind,
            "scenario": scenario,
            "source": self.source(kind, extra),
            **options,
        }
        result = subprocess.run(
            [NODE, "-e", HARNESS],
            input=json.dumps(payload),
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "PASS")

    def test_success_keeps_payload_and_management_write_headers(self):
        for kind in ("management", "reporting"):
            with self.subTest(kind=kind):
                self.run_case(
                    kind, "success", payload={"status": "synthetic"}, write=kind == "management"
                )

    def test_network_failure_is_private_and_never_retried(self):
        for kind in ("management", "reporting"):
            with self.subTest(kind=kind):
                self.run_case(kind, "network", expect_error="network", write=kind == "management")

    def test_deadline_covers_fetch_and_body_and_clears_timer(self):
        for kind in ("management", "reporting"):
            for scenario in ("fetch_timeout", "body_timeout"):
                with self.subTest(kind=kind, scenario=scenario):
                    self.run_case(
                        kind, scenario, expect_error="timeout", write=kind == "management"
                    )

    def test_bad_json_and_non_object_envelopes_are_private(self):
        for kind in ("management", "reporting"):
            for scenario, value in (("bad_json", {}), ("bad_shape", None), ("bad_shape", [])):
                with self.subTest(kind=kind, scenario=scenario, value=value):
                    self.run_case(kind, scenario, payload=value, expect_error="invalid_response")

    def test_non_json_401_revokes_local_session_before_body_read(self):
        for kind in ("management", "reporting"):
            with self.subTest(kind=kind):
                self.run_case(
                    kind, "unauthorized", status=401, expect_error="authentication_required"
                )

    def test_known_error_contract_is_preserved_but_raw_message_is_not_trusted(self):
        for kind in ("management", "reporting"):
            with self.subTest(kind=kind):
                self.run_case(
                    kind,
                    "known",
                    status=503,
                    payload={"error": "helper_unavailable", "message": "Service unavailable."},
                    expect_error="helper_unavailable",
                )
                self.run_case(
                    kind,
                    "unknown",
                    status=503,
                    payload={"message": "synthetic-browser-private-detail"},
                    expect_error="operation_unavailable",
                )

    def test_required_success_fields_cannot_create_a_false_session_or_report(self):
        for kind, path in (
            ("management", "/api/session"),
            ("reporting", "/api/report?period=today"),
        ):
            with self.subTest(kind=kind):
                self.run_case(
                    kind, "bad_shape", path=path, payload={}, expect_error="invalid_response"
                )

    def test_action_and_report_cleanup_do_not_leak_or_retry_failures(self):
        self.run_case("management", "button")
        self.run_case("reporting", "report_cleanup")


# Each request is a deferred promise, so a test decides when, and in which
# order, replies and failures arrive.
ORDER_HARNESS = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
let input='';process.stdin.setEncoding('utf8');process.stdin.on('data',s=>input+=s);
process.stdin.on('end',async()=>{
 const config=JSON.parse(input);
 const nodes=new Map(),node=id=>{if(!nodes.has(id))nodes.set(id,{disabled:false,textContent:'',hidden:false,value:'',replaceChildren(){},setAttribute(){}});return nodes.get(id)};
 const requests=[],drawn=[];let shown='';
 const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b});return {promise,resolve,reject}};
 const context={URLSearchParams,$:node,period:'today',liveReads:0,
  state:{auth:'synthetic-basic',busy:false,pending:false,report:null,view:'live',livePaused:false,liveReport:null},
  params(){return new URLSearchParams({period:context.period})},
  message(text){shown=text||''},errorText(){return 'Synthetic failure'},
  api(path){const d=deferred();requests.push({path,...d});return d.promise},
  rememberReport(){},renderStats(r){drawn.push(r.period)},renderVlans(){},renderDevices(){},
  renderReportSummary(){},renderQuality(){},shareEvidence(){},
  renderLive(r){drawn.push({id:r.id,paused:context.state.livePaused})},
 };
 vm.createContext(context);vm.runInContext(config.source,context);
 const settle=()=>new Promise(r=>setTimeout(r,5));
 const paths=()=>requests.map(r=>r.path);
 try{
  if(config.scenario==='report_failure_after_switch'){
   const first=context.loadReport();context.period='week';await context.loadReport();
   requests[0].reject(Error('synthetic Today failure'));await first;await settle();
   assert.deepEqual(paths(),['/api/report?period=today','/api/report?period=week']);
   assert.equal(shown,'');
   requests[1].resolve({period:'week'});await settle();
   assert.deepEqual(drawn,['week']);
  }else if(config.scenario==='report_reply_after_switch'){
   const first=context.loadReport();context.period='week';await context.loadReport();
   requests[0].resolve({period:'today'});await first;await settle();
   assert.deepEqual(paths(),['/api/report?period=today','/api/report?period=week']);
   requests[1].resolve({period:'week'});await settle();
   assert.deepEqual(drawn,['week']);
  }else if(config.scenario==='report_failure_same_period'){
   const first=context.loadReport();await context.loadReport();
   requests[0].reject(Error('synthetic failure'));await first;await settle();
   assert.deepEqual(paths(),['/api/report?period=today']);
   assert.equal(shown,'Synthetic failure');assert.equal(context.state.pending,false);
  }else if(config.scenario==='live_pause'){
   const read=context.loadLive();context.toggleLivePause();
   requests[0].resolve({id:'started-before-pause'});await read;await settle();
   assert.deepEqual(drawn,[]);assert.equal(node('live-status').textContent,'Paused.');
   context.toggleLivePause();
   assert.equal(requests.length,2,'Resume starts a new read');
   requests[1].resolve({id:'after-resume'});await settle();
   assert.deepEqual(drawn,[{id:'after-resume',paused:false}]);
   const failing=context.loadLive();context.toggleLivePause();
   requests[2].reject(Error('synthetic failure after pause'));await failing;await settle();
   assert(!node('live-status').textContent.includes('Synthetic failure'));
   // Every read is counted out again, so the 10-second tick resumes after a slow one.
   assert.equal(context.liveReads,0);
   const slow=context.loadLive();assert.equal(context.liveReads,1);
   requests[3].resolve({id:'slow'});await slow;assert.equal(context.liveReads,0);
  }else throw Error('unknown scenario');
  assert.equal(context.state.busy===true,false);
  process.stdout.write('PASS');
 }catch(error){process.stderr.write(error.stack);process.exitCode=1}
});
"""


@unittest.skipUnless(NODE, "Browser request-order tests require development-only Node.js.")
class ReportRequestOrderTests(unittest.TestCase):
    """The newest choice wins; a reply or failure for an older one never replaces it."""

    def run_scenario(self, scenario):
        text = (ROOT / "portable/reporting.html").read_text(encoding="utf-8")
        parts = [
            function_source(text, name)
            for name in ("latest", "invalidate", "loadReport", "loadLive", "toggleLivePause")
        ]
        result = subprocess.run(
            [NODE, "-e", ORDER_HARNESS],
            input=json.dumps({"scenario": scenario, "source": "\n".join(parts)}),
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "PASS")

    def test_failed_report_for_a_period_already_left_still_sends_the_new_period(self):
        self.run_scenario("report_failure_after_switch")

    def test_report_reply_for_a_period_already_left_is_not_drawn(self):
        self.run_scenario("report_reply_after_switch")

    def test_failed_report_for_the_same_period_is_shown_and_not_retried(self):
        self.run_scenario("report_failure_same_period")

    def test_live_reply_after_pause_is_not_drawn_and_resume_reads_again(self):
        self.run_scenario("live_pause")


# Settings after an Apply or rollback whose outcome is unknown, and a Save draft
# whose field to correct is in another section. Elements and requests are stubs.
RECOVERY_HARNESS = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
let input='';process.stdin.setEncoding('utf8');process.stdin.on('data',s=>input+=s);
process.stdin.on('end',async()=>{
 const config=JSON.parse(input);
 const nodes=new Map(),node=id=>{if(!nodes.has(id))nodes.set(id,{id,hidden:true,textContent:'',replaceChildren(){this.textContent=''}});return nodes.get(id)};
 const restored=[],selected=[],reported=[];let failure=null,system=true,latest=null,rendered=0;
 const field=(id,section,message,label)=>({id,willValidate:true,validationMessage:message,labels:[{textContent:' '+label+' '}],
  checkValidity(){return !this.validationMessage},reportValidity(){reported.push(id);return !this.validationMessage},
  closest(selector){return selector==='[data-form-section]'?{dataset:{formSection:section}}:null}});
 const fields=[field('site-name','general','','Company / Site Name'),{id:'save',willValidate:false},
  field('fortigate-host','connection','Fill in this field.','FortiGate IP Address / Hostname'),
  field('syslog-port','monitoring','Use a port up to 65535.','Syslog Port')];
 const inputs=[['api_port','connection'],['retention.loki_days','storage'],['monitoring.wan','monitoring']]
  .map(([setting,section])=>({dataset:{setting},closest:()=>({dataset:{formSection:section}})}));
 const context={
  $:id=>id==='configuration-form'?{elements:fields}:node(id),
  document:{querySelectorAll:()=>inputs},
  SECTION_NAMES:{general:'General',connection:'FortiGate Connection',monitoring:'Monitoring & Syslog',
   storage:'Storage & Retention',alerts:'Alerts & Reports'},
  state:{job:null,jobPending:false,jobUnknown:false,system:null,section:'general'},
  api:async()=>{throw failure},
  loadSystem:async()=>{if(system)context.state.system={latest_job:latest};return system},
  restoreLatestJob(job){restored.push(job.job_id);context.state.job=job},
  watchJob:async()=>{},updateDeploymentControls(){},
  renderDraftInputs(){rendered++},
  selectSection(section){selected.push(section);context.state.section=section}
 };
 vm.createContext(context);vm.runInContext(config.source,context);
 const caught=async run=>{try{await run();return null}catch(error){return error}};
 const begin=()=>caught(()=>context.beginDeployment('/api/configuration/apply',{revision:1}));
 try{
  if(config.scenario==='unknown_outcome'){
   failure=context.safeError('The service response timed out.','timeout');
   const error=await begin();
   assert.equal(error.code,'timeout');assert.equal(context.state.jobUnknown,true);
   assert.equal(node('deployment').hidden,false);assert.equal(node('deployment-status').textContent,'Unknown');
   assert.match(node('deployment-message').textContent,/Refresh deployment status/);
   // Locked until the status is refreshed: a second Apply is not sent.
   failure=null;
   assert.match(context.errorText(await begin()),/Refresh deployment status/);
  }else if(config.scenario==='busy'){
   failure=context.safeError('A deployment is already running.','deployment_busy');
   latest={job_id:'b'.repeat(32),status:'running',events:[]};
   let error=await begin();
   assert.equal(error.code,'deployment_busy');assert.match(context.errorText(error),/was not started/);
   assert.deepEqual(restored,[latest.job_id]);assert.equal(context.state.jobUnknown,false);
   // When the running operation cannot be read, its outcome is unknown instead.
   context.state.job=null;system=false;
   error=await begin();
   assert.equal(error.code,'deployment_busy');assert.equal(restored.length,1);
   assert.equal(context.state.jobUnknown,true);assert.equal(node('deployment').hidden,false);
  }else if(config.scenario==='hidden_field'){
   const error=await caught(()=>context.checkDraftFields());
   assert.equal(error.code,'invalid_fields');assert.equal(rendered,1);
   assert.deepEqual(selected,['connection']);assert.deepEqual(reported,['fortigate-host']);
   assert.equal(context.errorText(error),
    'Review FortiGate IP Address / Hostname in FortiGate Connection. Fill in this field.');
   fields[2].validationMessage='';fields[3].validationMessage='';
   assert.equal(await caught(()=>context.checkDraftFields()),null);
   assert.deepEqual(selected,['connection']);assert.deepEqual(reported,['fortigate-host']);
  }else if(config.scenario==='rejected_fields'){
   const message='Review the submitted fields and supported values.';
   const rejected=context.responseError({error:'invalid_fields',message,fields:['settings.api_port',
    'settings.retention.loki_days','settings.notifications','api_token','settings',7]},'fallback');
   assert.deepEqual([...rejected.fields],['settings.api_port','settings.retention.loki_days',
    'settings.notifications','api_token','settings']);
   assert.equal(context.errorText(context.sectionsError(rejected)),
    message+' Check FortiGate Connection, Storage & Retention, Alerts & Reports.');
   const unnamed=context.responseError({error:'invalid_fields',message,fields:['settings']},'fallback');
   assert.equal(context.sectionsError(unnamed),unnamed);
   const other=context.responseError({error:'helper_unavailable',message:'Unavailable.'},'fallback');
   assert.deepEqual([...other.fields],[]);assert.equal(context.sectionsError(other),other);
  }else throw Error('unknown scenario');
  process.stdout.write('PASS');
 }catch(error){process.stderr.write(error.stack);process.exitCode=1}
});
"""


@unittest.skipUnless(NODE, "Settings recovery tests require development-only Node.js.")
class SettingsRecoveryTests(unittest.TestCase):
    """Settings stay usable after an unknown outcome and point at what to correct."""

    FUNCTIONS = (
        "safeError",
        "errorText",
        "responseError",
        "jobActive",
        "showDeploymentUnknown",
        "beginDeployment",
        "checkDraftFields",
        "fieldSection",
        "sectionsError",
    )

    def run_scenario(self, scenario):
        text = (ROOT / "management/static/app.js").read_text(encoding="utf-8")
        source = "\n".join(function_source(text, name) for name in self.FUNCTIONS)
        result = subprocess.run(
            [NODE, "-e", RECOVERY_HARNESS],
            input=json.dumps({"scenario": scenario, "source": source}),
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "PASS")

    def test_an_unknown_outcome_offers_the_status_refresh(self):
        self.run_scenario("unknown_outcome")

    def test_a_busy_deployment_is_followed_not_only_reported(self):
        self.run_scenario("busy")

    def test_save_opens_the_section_of_a_field_to_correct(self):
        self.run_scenario("hidden_field")

    def test_a_rejected_save_names_the_sections_of_its_fields(self):
        self.run_scenario("rejected_fields")


class SettingsFormTests(unittest.TestCase):
    def test_save_draft_checks_every_section_itself(self):
        page = (ROOT / "management/static/index.html").read_text(encoding="utf-8")
        self.assertIn('<form id="configuration-form" autocomplete="off" novalidate>', page)
        script = compact((ROOT / "management/static/app.js").read_text(encoding="utf-8"))
        self.assertIn("action($('save'),async()=>{checkDraftFields();awaitsaveDraft();});", script)

    def test_a_failed_status_read_offers_a_refresh_that_unlocks_settings(self):
        script = compact((ROOT / "management/static/app.js").read_text(encoding="utf-8"))
        # A failed status read shows the panel with Refresh deployment status.
        self.assertIn(
            "}catch(error){showDeploymentUnknown(error);notice(errorText(error),true);}", script
        )
        # Refreshing unlocks Settings also when no operation was recorded.
        self.assertIn("state.jobUnknown=false;if(latest)restoreLatestJob(latest);else{", script)

    def test_the_recovery_functions_can_be_extracted(self):
        text = (ROOT / "management/static/app.js").read_text(encoding="utf-8")
        for name in SettingsRecoveryTests.FUNCTIONS:
            with self.subTest(function=name):
                source = function_source(text, name)
                self.assertTrue(source.rstrip().endswith("}"))
                self.assertEqual(source.count("function " + name + "("), 1)


class LogEvidenceTests(unittest.TestCase):
    """An old last log is a backlog when processing trails, not a delivery stop."""

    @unittest.skipUnless(NODE, "Browser log-evidence tests require development-only Node.js.")
    def test_backlog_is_told_apart_from_logs_that_stopped(self):
        text = (ROOT / "management/static/app.js").read_text(encoding="utf-8")
        harness = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
let input='';process.stdin.on('data',s=>input+=s);process.stdin.on('end',()=>{
 const c={};vm.createContext(c);vm.runInContext(JSON.parse(input).source,c);
 const now=100000,f=c.processingBehind;
 // Logs flowed until the processing point, which trails by 28 minutes.
 assert.equal(f({lastLog:now-1680,lag:1675},now),1675);
 // Caught up: no backlog, whatever the last log time.
 assert.equal(f({lastLog:now-30,lag:20},now),0);
 assert.equal(f({lastLog:now-7200,lag:20},now),0);
 // Behind and no logs for long before the processing point: logs stopped.
 assert.equal(f({lastLog:now-7200,lag:1675},now),0);
 // Unknown evidence is never a backlog.
 for(const e of [null,{},{lastLog:null,lag:1675},{lastLog:now-1680,lag:NaN},{lastLog:now-1680}])
  assert.equal(f(e,now),0);
 process.stdout.write('PASS');
});
"""
        result = subprocess.run(
            [NODE, "-e", harness],
            input=json.dumps({"source": function_source(text, "processingBehind")}),
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "PASS")

    def test_home_and_status_bar_name_the_backlog(self):
        script = compact((ROOT / "management/static/app.js").read_text(encoding="utf-8"))
        self.assertIn(
            "if(accounting&&report&&behind)returnhomeStatus('is-u','Accountingis'", script
        )
        self.assertIn("'Logs:processing'+agoText(behind)", script)
        # The backlog check runs before the no-logs message.
        self.assertLess(
            script.index("if(accounting&&report&&behind)"),
            script.index("if(accounting&&report&&(!lastLog||age>900))"),
        )


RELOAD_HARNESS = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
let input='';process.stdin.on('data',s=>input+=s);process.stdin.on('end',()=>{
 const store=new Map();
 const c={sessionStorage:{getItem:k=>store.has(k)?store.get(k):null,
  setItem:(k,v)=>store.set(k,String(v)),removeItem:k=>store.delete(k)}};
 vm.createContext(c);vm.runInContext(JSON.parse(input).source,c);
 const a='https://console.invalid/?view=monitoring#monitoring',b='https://console.invalid/?view=wan#wan';
 // The first load reloads; the load it leads to does not, whatever it finds.
 assert.equal(c.reloadForInitialView(a),true);
 assert.equal(c.reloadForInitialView(a),false);
 assert.equal(store.size,0);
 assert.equal(c.reloadForInitialView(a),true);
 // Another destination, or a navigation that needed no reload, starts over.
 assert.equal(c.reloadForInitialView(b),true);
 c.forgetInitialReload();
 assert.equal(c.reloadForInitialView(b),true);
 // Without storage a loop cannot be told apart, so nothing reloads.
 const blocked=()=>{throw Error('blocked')};
 c.sessionStorage={getItem:blocked,setItem:blocked,removeItem:blocked};
 assert.equal(c.reloadForInitialView(a),false);
 c.forgetInitialReload();
 process.stdout.write('PASS');
});
"""

DEMO_HARNESS = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
let input='';process.stdin.on('data',s=>input+=s);process.stdin.on('end',async()=>{
 const config=JSON.parse(input),frame={dataset:{}};let answered=null;
 const c={URL,Response,location:{origin:'https://demo.invalid',href:'https://demo.invalid/fortilens/'},fetch(){},
  FortiLensFixtures:{create:()=>({respond(url,options){answered=options;return null}})},
  document:{readyState:'loading',addEventListener(){},getElementById:id=>id==='console-frame'?frame:null}};
 c.window=c;c.top=c;
 vm.createContext(c);vm.runInContext(config.source,c);
 const load=href=>{frame.dataset={};delete frame.src;c.location.href=href;c.FortiLensDemoInitialView()};
 const pages={};
 for(const view of config.views){
  load('https://demo.invalid/fortilens/?view='+view+'#'+view);
  assert.equal(frame.dataset.initialView,view,'No initial page for '+view);
  pages[view]=frame.src;
 }
 // A hash alone, or a view that is not embedded, leaves the frame to the console.
 for(const href of ['https://demo.invalid/fortilens/#monitoring','https://demo.invalid/fortilens/?view=settings#settings']){
  load(href);assert.equal(frame.src,undefined);assert.equal(frame.dataset.initialView,undefined);
 }
 await c.fetch('https://demo.invalid/fortilens/api/system');
 process.stdout.write(JSON.stringify({pages,dashboard:answered.dashboard}));
});
"""


def embedded_views():
    """The views the management service names an initial page for."""
    tree = ast.parse((ROOT / "management/app.py").read_text(encoding="utf-8"))
    for node in tree.body:
        targets = [getattr(target, "id", "") for target in getattr(node, "targets", [])]
        if targets == ["EMBEDDED_VIEWS"]:
            return sorted(ast.literal_eval(node.value))
    raise LookupError("EMBEDDED_VIEWS not found")


class InitialViewTests(unittest.TestCase):
    """A direct load of an embedded view gets its frame without reloading forever."""

    def run_node(self, harness, source, **config):
        result = subprocess.run(
            [NODE, "-e", harness],
            input=json.dumps({"source": source, **config}),
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    @unittest.skipUnless(NODE, "Browser navigation tests require development-only Node.js.")
    def test_the_console_reloads_at_most_once_for_its_initial_frame(self):
        text = (ROOT / "management/static/app.js").read_text(encoding="utf-8")
        names = ("reloadForInitialView", "forgetInitialReload")
        parts = [re.search(r"(?m)^const INITIAL_RELOAD = .*;$", text).group(0)]
        parts += [function_source(text, name) for name in names]
        self.assertEqual(self.run_node(RELOAD_HARNESS, "\n".join(parts)), "PASS")

    def test_navigation_asks_before_reloading_and_forgets_after(self):
        text = (ROOT / "management/static/app.js").read_text(encoding="utf-8")
        navigate = compact(function_source(text, "navigate"))
        self.assertIn(
            "$('console-frame').dataset.initialView!==page&&reloadForInitialView(route.href))",
            navigate,
        )
        self.assertIn(
            "if(state.initialNavigation)forgetInitialReload();state.initialNavigation=false;",
            navigate,
        )
        # A reload that ends at sign-in may reload once more after it.
        self.assertIn("forgetInitialReload();", compact(function_source(text, "signedOut")))

    @unittest.skipUnless(NODE, "Demo navigation tests require development-only Node.js.")
    def test_the_demo_names_an_initial_page_for_every_embedded_view(self):
        views = embedded_views()
        self.assertIn("monitoring", views)
        source = (ROOT / "demo/demo.js").read_text(encoding="utf-8")
        result = json.loads(self.run_node(DEMO_HARNESS, source, views=views))
        pages = result["pages"]
        # The Firewall dashboard starts on the page the demo answers as its link.
        self.assertEqual(pages["monitoring"], result["dashboard"])
        self.assertEqual(pages["monitoring"], "grafana.html")
        build = (ROOT / "tools/build_demo.cjs").read_text(encoding="utf-8")
        self.assertIn("write('grafana.html'", build)
        sections = ast.literal_eval(re.search(r"const sections = (\[.*?\]);", build).group(1))
        built = {"console/" + ("index" if s == "wan" else s) + ".html" for s in sections}
        for view, page in pages.items():
            if view != "monitoring":
                with self.subTest(view=view):
                    self.assertIn(page.split("#")[0], built)


class JavaScriptSourceTests(unittest.TestCase):
    """The test helper finds whole functions whatever their layout."""

    SAMPLE = r"""
const before = 1;
async function loadThing(reuse = false, { limit } = {}) {
  const pattern = /[{}]\/(?:x)/g, text = '} still a string {', other = "it's }";
  const template = `${reuse ? `${'}'}` : '{'} done`; // a } in a comment
  /* a block comment with { */
  if (reuse) { return text.replace(pattern, ''); }
  return limit / 2 / 1;
}
function after() { return '{'; }
"""

    def test_whole_function_is_found_across_lines_and_literals(self):
        source = function_source(self.SAMPLE, "loadThing")
        self.assertTrue(source.startswith("async function loadThing("))
        self.assertTrue(source.endswith("return limit / 2 / 1;\n}"))
        self.assertNotIn("function after", source)
        self.assertEqual(function_source(self.SAMPLE, "after"), "function after() { return '{'; }")

    def test_every_shipped_report_function_can_be_extracted(self):
        text = (ROOT / "portable/reporting.html").read_text(encoding="utf-8")
        names = re.findall(r"(?m)^(?:async )?function (\w+)\(", text)
        self.assertGreater(len(names), 50)
        for name in names:
            with self.subTest(function=name):
                source = function_source(text, name)
                self.assertTrue(source.rstrip().endswith("}"))
                self.assertEqual(source.count("function " + name + "("), 1)

    def test_compact_ignores_layout(self):
        self.assertEqual(
            compact("if (route === '/api/live') {\n  x();\n}"),
            compact("if(route==='/api/live'){x()}".replace("x()", "x();")),
        )
        with self.assertRaises(LookupError):
            function_source(self.SAMPLE, "missing")


if __name__ == "__main__":
    unittest.main()
