'use strict';
// Source-only harness: no page/route mocks, no storage-state files or screenshots.
const assert=require('node:assert/strict');
const {chromium}=require(process.env.P114_PLAYWRIGHT);
(async()=>{
  let input='';for await(const part of process.stdin)input+=part.toString('utf8');
  const f=JSON.parse(input);
  const base=new URL(f.base);
  assert.equal(base.protocol,'http:');assert.equal(base.hostname,'127.0.0.1');
  assert(base.port);assert.equal(base.pathname,'/');
  let browser,page,stage='launch';
  let writes=[];
  try{
    browser=await chromium.launch({executablePath:process.env.P114_CHROMIUM,headless:true,args:['--disable-dev-shm-usage','--no-zygote']});
    const context=await browser.newContext();
    // No external origins: real loopback app/static/API responses only. No route mocking.
    await context.route('**/*',route=>new URL(route.request().url()).origin===base.origin?route.continue():route.abort());
    await context.addCookies([
      {name:f.sessionName,value:f.session,url:base.origin,httpOnly:true,sameSite:'Lax'},
      {name:f.csrfName,value:f.csrf,url:base.origin,sameSite:'Lax'},
    ]);
    page=await context.newPage();
    page.on('request',r=>{
      const p=new URL(r.url()).pathname;
      if(p.startsWith('/api/v1/master-syncs')&&r.method()!=='GET')writes.push(r.method());
    });
    stage='real-static-list';
    const initial=await page.goto(base.origin+'/app/master-sync');
    assert.equal(initial.status(),200);
    assert.match(initial.headers()['content-security-policy'],/frame-ancestors 'none'/);
    await page.getByRole('heading',{name:'主数据同步',exact:true}).waitFor();
    stage='actual-source-selection';
    await page.getByRole('button',{name:'新建手动映射'}).click();
    const modal=page.getByRole('dialog');
    await modal.getByLabel('映射 key',{exact:true}).fill('master_browser_probe');
    await modal.getByLabel('映射名称',{exact:true}).fill('Synthetic browser master mapping');
    await modal.getByLabel('源文件快照',{exact:true}).selectOption(f.dataset);
    await modal.getByLabel('目标对象 key',{exact:true}).fill('equipment');
    await modal.getByLabel('识别方式',{exact:true}).selectOption(f.mode);
    await modal.getByLabel('识别映射属性 1',{exact:true}).fill('code');
    await modal.getByLabel('识别映射源字段 1',{exact:true}).selectOption('code');
    await modal.getByLabel('字段映射属性 1',{exact:true}).fill('name');
    await modal.getByLabel('字段映射源字段 1',{exact:true}).selectOption('name');
    await modal.getByRole('button',{name:'添加字段映射',exact:true}).click();
    await modal.getByLabel('字段映射属性 2',{exact:true}).fill('status');
    await modal.getByLabel('字段映射源字段 2',{exact:true}).selectOption('status');
    await modal.getByRole('checkbox',{name:'启用手动运行（保存不执行同步）',exact:true}).check();
    assert.equal(writes.length,0);
    stage='actual-create';
    const created=page.waitForResponse(r=>r.request().method()==='POST'&&new URL(r.url()).pathname==='/api/v1/master-syncs');
    await modal.getByRole('button',{name:'保存手动映射',exact:true}).click();
    const createdResponse=await created;
    assert.equal(createdResponse.status(),201);
    const mapping=await createdResponse.json();
    assert.match(mapping.id,/^[0-9a-f-]{36}$/i);
    assert.equal(mapping.source_dataset_id,f.dataset);
    await page.waitForURL(base.origin+'/app/master-sync/'+mapping.id);
    assert.deepEqual(writes,['POST']);
    stage='manual-confirm-no-write';
    await page.getByRole('button',{name:'运行同步',exact:true}).click();
    const confirm=page.getByRole('dialog',{name:'确认手动运行'});
    await confirm.waitFor();assert.deepEqual(writes,['POST']);
    stage='actual-run';
    const requested=page.waitForResponse(r=>r.request().method()==='POST'&&new URL(r.url()).pathname===`/api/v1/master-syncs/${mapping.id}/run`);
    await confirm.getByRole('button',{name:'确认提交运行',exact:true}).click();
    const runResponse=await requested;
    assert.equal(runResponse.status(),202);
    const accepted=await runResponse.json();assert.match(accepted.run_id,/^[0-9a-f-]{36}$/i);
    await page.getByText('已接受运行请求，尚不代表实际同步完成。',{exact:true}).waitFor();
    stage='actual-durable-status';
    let terminal=false;
    const deadline=Date.now()+90000;
    while(Date.now()<deadline){
      const received=page.waitForResponse(r=>r.request().method()==='GET'&&new URL(r.url()).pathname===`/api/v1/master-syncs/${mapping.id}/runs`);
      await page.getByRole('button',{name:'刷新映射及运行状态',exact:true}).click();
      const response=await received;assert.equal(response.status(),200);
      const run=(await response.json()).items.find(x=>x.id===accepted.run_id);
      if(run?.status==='succeeded'){
        assert.equal(run.sent,2);assert.equal(run.created,2);
        await page.getByRole('cell',{name:'succeeded',exact:true}).waitFor();
        terminal=true;break;
      }
      assert.notEqual(run?.status,'failed');await new Promise(resolve=>setTimeout(resolve,300));
    }
    assert(terminal);assert.deepEqual(writes,['POST','POST']);
    process.stdout.write(JSON.stringify({mapping_id:mapping.id,run_id:accepted.run_id}));
  }catch(e){
    // Do not print cookie/token, request/response body, path, or raw error.
    process.stderr.write('FAIL browser stage='+stage+' '+e.name+'\n');process.exitCode=1;
  }finally{if(browser)await browser.close();}
})();
