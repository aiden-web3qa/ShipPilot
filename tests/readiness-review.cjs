// Continue the two real simulated intake cases in the same disposable installation.
const assert=require('node:assert/strict')
const {randomUUID}=require('node:crypto')
module.exports=async({page,base,check,initial,newPass,logout,first,multi})=>{
 const id=k=>page.getByTestId(k),iam=k=>id('iam-'+k)
 const button=name=>page.getByRole('button',{name,exact:true})
 const detailPath='/workbench/cases/'+encodeURIComponent(first)
 const apiPath='/v1/returns/'+encodeURIComponent(first)
 const headers=actor=>({'X-Workbench':'1','X-User':actor})
 const url=p=>new URL(p,base).href
 const risk='check_risk',lead='check_lead'
 const sign=async(actor,firstTime=true)=>{
  await logout()
  await iam('username').fill(actor)
  await iam('password').fill(firstTime?initial:newPass)
  await iam('submit').click()
  if(firstTime){
   await iam('new').waitFor()
   await iam('password').fill(initial)
   await iam('new').fill(newPass)
   await iam('confirm').fill(newPass)
   await iam('submit').click()
  }
  if(actor===lead)await page.locator('[data-desk="risk"]').click()
  await page.locator('[data-panel="triage"]').click()
  await id('case-row').filter({hasText:first}).click()
  await id('case-selected').filter({hasText:first}).waitFor()
 }
 const read=async(actor,path=detailPath)=>{
  const response=await page.context().request.get(url(path),{headers:headers(actor)})
  assert.ok(response.ok(),'read case '+response.status())
  return response.json()
 }
 const submit=async(name,path)=>{
  const [res]=await Promise.all([
   page.waitForResponse(r=>new URL(r.url()).pathname===path&&r.request().method()==='POST'),
   button(name).click()
  ])
  assert.ok(res.ok(),name+' '+res.status())
  return {sent:res.request().postDataJSON(),received:await res.json()}
 }
 const facts=id('case-facts')
 const reference='SIM-ALLOCATION-01'
 const reason=text=>id('case-reason').fill(text)
 const held=item=>item.lines.length===1&&item.lines[0].reserved===1&&item.lines[0].consumed===0&&item.lines[0].released===0
 const receipt={source:'PLATFORM',outcome_code:'REFUNDED',reference,occurred_at:new Date(Date.now()-1500).toISOString()}
 await sign(risk)
 const before=await read(risk)
 check('review-original-case',before.return_id===first&&before.order_id===multi&&before.pending_outcomes.length===0&&held(before))
 const data={...receipt,case_version:before.version,round_no:before.round_no}
 const injected=await page.context().request.post(url(apiPath+'/outcomes'),{headers:{...headers(risk),'Idempotency-Key':randomUUID()},data})
 assert.ok(injected.ok(),'simulated receipt '+injected.status())
 const waiting=await read(risk)
 check('review-pending-holds-quota',held(waiting)&&waiting.version===before.version&&waiting.pending_outcomes.length===1)
 const work=waiting.materials.pending.find(x=>x.reason==='逐行核实履约数量')
 check('review-assigned',!!work?.task_id&&!!work.owner_id)
 await id('case-row').filter({hasText:first}).click()
 const pending=id('case-pending-result')
 await pending.filter({hasText:reference}).waitFor()
 check('review-original-reference',(await pending.innerText()).includes('已退款')&&waiting.pending_outcomes[0].occurred_at===receipt.occurred_at)
 check('review-cancel-hidden',await id('case-action').isVisible()&&!await id('case-action').locator('option[value="CANCEL"]').count())
 await facts.locator('summary').click()
 await page.getByLabel('核实项目').selectOption('ALLOCATION')
 await page.getByLabel('来源凭证编号').fill(reference)
 await page.getByLabel(/本次履约量/).fill('1')
 await reason('逐行核对模拟退款回执')
 const recorded=await submit('登记待核事实',apiPath+'/facts')
 await facts.getByText(/待确认/).first().waitFor()
 check('review-record-allocation',recorded.sent.code==='ALLOCATION'&&recorded.sent.source_ref===reference&&recorded.sent.lines.length===1&&recorded.sent.lines[0].quantity===1&&recorded.sent.lines[0].package_line_id===before.lines[0].package_line_id)
 check('review-await-second-actor',!recorded.received.valid&&!await button('主管确认').count()&&!await button('按原回执办结').count()&&held(await read(risk)))

 // Only the supervisor's GET is changed for the overdue/ticket presentation exercise.
 // The transfer, confirmation and settlement all use the real local write APIs.
 const ticket='SIM-CUSTODY-27'
 const overdue=async route=>{
  const response=await route.fetch()
  const item=await response.json()
  item.deadline_at=new Date(Date.now()-60000).toISOString()
  const task=item.materials.pending.find(t=>t.task_id===work.task_id)
  if(task)task.local_ticket_id=ticket
  await route.fulfill({response,json:item})
 }
 await page.route(url(detailPath),overdue)
 await sign(lead)
 const row=id('case-task').filter({hasText:ticket})
 await row.waitFor()
 check('review-custody-ticket',await row.getByTestId('case-ticket').innerText()==='保管单号 '+ticket)
 await reason('逾期事项转交风控跟进')
 check('review-pending-task-guard',await row.getByRole('button',{name:'完成待办'}).isDisabled())
 await page.getByLabel('转交给').selectOption(risk)
 const start=Date.now()
 const transfer=await submit('转交待办','/v1/work/'+work.task_id+'/actions')
 const due=Date.parse(transfer.sent.due_at)
 check('review-overdue-transfer',transfer.sent.action==='REASSIGN'&&transfer.sent.owner_id===risk&&due>=start+3600000&&due<=Date.now()+3600000)
 await row.filter({hasText:risk}).waitFor()
 await page.unroute(url(detailPath),overdue)
 const assigned=await read(lead)
 check('review-no-deadline-change',assigned.deadline_at===before.deadline_at&&assigned.materials.pending.some(t=>t.task_id===work.task_id&&t.owner_id===risk&&Date.parse(t.due_at)===due))
 await facts.locator('summary').click()
 await reason('主管核对与原回执一致')
 const confirm=await submit('主管确认',apiPath+'/facts')
 await facts.getByText(/已确认/).first().waitFor()
 const confirmed=await read(lead)
 const allocation=confirmed.facts.find(f=>f.fact_id===recorded.received.fact_id)
 check('review-dual-confirm',confirm.sent.action==='CONFIRM'&&confirm.sent.fact_id===allocation?.fact_id&&allocation.valid&&allocation.actor_id===risk&&allocation.confirmed_by===lead)
 check('review-confirm-still-pending',held(confirmed)&&confirmed.pending_outcomes.length===1&&!await button('按原回执办结').count())
 await sign(risk,false)
 await facts.locator('summary').click()
 await button('按原回执办结').waitFor()
 check('review-no-substitute',!await button('登记模拟履约回执').count()&&await button('按原回执办结').isDisabled())
 await reason('按已核准的原模拟回执办结')
 const outcome=await submit('按原回执办结',apiPath+'/outcomes')
 check('review-exact-receipt',Object.entries(receipt).every(([k,v])=>outcome.sent[k]===v)&&outcome.sent.case_version===confirmed.version&&outcome.sent.round_no===before.round_no)
 await id('case-status').filter({hasText:'已办结'}).waitFor()
 const closed=await read(risk)
 check('review-no-pending-after-close',closed.status==='CLOSED'&&closed.pending_outcomes.length===0&&!closed.materials.pending.some(t=>t.task_id===work.task_id)&&!await pending.count())
 check('review-applied-once',closed.actions.filter(a=>a.action==='OUTCOME').length===1&&closed.lines[0].reserved===0&&closed.lines[0].consumed===1&&closed.lines[0].released===0)
 const line=(await read(risk,'/workbench/cases')).lines.find(l=>l.order_id===multi)
 check('review-sibling-reservation',line.reserved===1&&line.consumed===1&&line.available===1)
}
