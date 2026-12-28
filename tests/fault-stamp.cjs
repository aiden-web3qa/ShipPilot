// Rehearse the supervisor-only path in the existing disposable H09 store.
module.exports=async function({browser,admin,user,check}){
 const button=p=>p.locator('[data-panel="stamp"]')
 const page=await user(browser,admin,'fault_super','SUPERVISOR','复核主管')
 const el=k=>page.getByTestId('stamp-'+k)
 const ready=()=>page.locator('[data-testid="stamp-panel"][aria-busy="false"]').waitFor()
 const response=async(method,trigger)=>{
  const [r]=await Promise.all([
   page.waitForResponse(r=>new URL(r.url()).pathname==='/v3/timeproof'&&r.request().method()===method),
   trigger()
  ])
  if(!r.ok())throw Error('timeproof '+method+' '+r.status()+' '+(await r.json()).code)
  const data=await r.json()
  await ready()
  return data
 }
 check('fault-stamp-admin-hidden',!await button(admin).count())
 await page.locator('[data-desk="manage"]').click()
 check('fault-stamp-supervisor',(await button(page).innerText())==='签收与签时')
 const initial=await response('GET',()=>button(page).click())
 check('fault-stamp-sample',initial.selected==='legacy-10'&&initial.source.receipt_verified===true&&initial.state==='INTERNAL_ONLY'&&await el('select').inputValue()==='legacy-10')
 await el('submit').click()
 check('fault-stamp-confirmation',await el('execute').isDisabled()&&await el('select').isDisabled()&&await el('refresh').isDisabled())
 check('fault-stamp-no-injection',!await page.locator('[data-testid="tp-timeout"],[data-testid="tp-mismatch"]').count()&&!/模拟超时|故意更换/.test(await el('panel').innerText()))
 await el('confirm').check()
 const accepted=await response('POST',()=>el('execute').click())
 check('fault-stamp-request-id',accepted.outstanding[initial.selected]==='QUEUED'&&!!accepted.request_id&&accepted.selected===initial.selected&&await el('request').innerText()===accepted.request_id)
 await el('status').filter({hasText:'模拟凭证核验通过'}).waitFor()
 check('fault-stamp-verified',await el('issued').isVisible()&&await el('request').innerText()===accepted.request_id)
 check('fault-stamp-no-resubmit',!await el('submit').count()&&!await el('retry').count())
 const refreshed=await response('GET',()=>el('refresh').click())
 check('fault-stamp-refresh',refreshed.state==='VERIFIED_SIMULATION'&&refreshed.proof?.verified===true&&refreshed.request_id===accepted.request_id&&refreshed.attempts===1&&!Object.keys(refreshed.outstanding).length&&refreshed.source.receipt_id===initial.source.receipt_id)
 await page.setViewportSize({width:320,height:900})
 check('fault-stamp-mobile',await el('request').isVisible()&&await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth+1))
 await page.close()
}
