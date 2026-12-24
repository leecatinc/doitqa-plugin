// The runner is the unmodified DoItQA web build. Never load the input as a web page.
const {dep,runnerPath,verifyRunner}=require('./env.cjs')
const {readFileSync}=require('node:fs')

async function mount(page,js,html){
 await page.setContent('<!doctype html><style>*{margin:0;border:0}iframe{display:block;width:100vw;height:100vh}</style>')
 await page.evaluate(async({html,js})=>{
   window.limited=false
   const channel=new MessageChannel()
   channel.port1.onmessage=e=>{if(e.data==='limited')window.limited=true}
   const nonce=Array.from(crypto.getRandomValues(new Uint8Array(16)),n=>n.toString(16).padStart(2,'0')).join('')
   const policy="default-src 'none'; base-uri 'none'; form-action 'none'; img-src data:; font-src data:; style-src 'unsafe-inline'; script-src 'nonce-"+nonce+"' 'wasm-unsafe-eval'";
   const el=document.createElement('iframe')
   el.sandbox='allow-scripts';el.referrerPolicy='no-referrer'
   el.srcdoc='<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="'+policy+'"><meta name="referrer" content="no-referrer"><body><script nonce="'+nonce+'">'+js.replace(/<\/script/gi,'<\\/script')+'</script>'
   el.addEventListener('load',()=>el.contentWindow.postMessage(html,'*',[channel.port2]),{once:true})
   document.body.replaceChildren(el)
 },{html,js})
 const frame=page.frames().find(f=>f.parentFrame()===page.mainFrame())
 await frame.waitForSelector('body > div',{state:'attached',timeout:8000})
 await frame.evaluate(()=>Promise.all([...document.images].map(img=>img.decode().catch(()=>{}))))
 await page.waitForTimeout(220)
 return frame
}
async function state(frame){
 return frame.evaluate(()=>{
   function visible(el){
     if(!el||!el.getClientRects().length)return false
     for(let n=el;n;n=n.parentElement){
       const s=getComputedStyle(n)
       if(s.display==='none'||s.visibility==='hidden'||Number(s.opacity)===0)return false
     }
     return true
   }
   const walker=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT)
   let content=false
   while(walker.nextNode()){
     const t=walker.currentNode,el=t.parentElement
     if(!t.data.trim()||el.closest('button,style,script')||!visible(el))continue
     const range=document.createRange();range.selectNodeContents(t)
     if([...range.getClientRects()].some(r=>r.width>0&&r.height>0&&r.right>0&&r.left<innerWidth&&r.bottom>0&&r.top<innerHeight)){content=true;break}
   }
   const images=[...document.images]
   const shown=images.filter(el=>{const r=el.getBoundingClientRect();return visible(el)&&r.width>0&&r.height>0&&r.right>0&&r.left<innerWidth&&r.bottom>0&&r.top<innerHeight})
   // Return only numeric state. Do not print or persist the page or any DOM text.
   let signature=0
   for(const el of document.body.querySelectorAll('*')){
     if(el.tagName==='STYLE')continue
     const value=el.className+'|'+el.hidden+'|'+el.style.display+'|'+(el.childElementCount?'':el.textContent)
     for(let i=0;i<value.length;i++)signature=(Math.imul(signature,31)+value.charCodeAt(i))|0
   }
   return {signature,blank:!content&&!shown.length,broken:images.filter(i=>!i.complete||!i.naturalWidth).length,
    overflow:Math.max(0,document.documentElement.scrollWidth-innerWidth),buttons:[...document.querySelectorAll('button')].flatMap((b,i)=>visible(b)?[i]:[])}
 })
}
async function run(input,{widths=[390,768,1280],steps,exercise}={}){
 const issues=[],checks=[]
 let browser,js
 try{
   const buffer=readFileSync(process.env.DOITQA_HTML_RUNNER||runnerPath)
   try{js=verifyRunner(buffer).toString('utf8')}
   catch(e){
     issues.push({code:'runner-hash',actual:'불일치',limit:'고정 SHA-256',fix:e.message})
     return {status:'unavailable',issues,checks}
   }
   browser=await dep('playwright').chromium.launch({executablePath:process.env.DOITQA_CHROMIUM})
 }catch{
   issues.push({code:'runner',actual:'실행 불가',limit:'검증된 실행기와 Chromium',fix:'setup.cjs를 실행하고 실행기와 Chromium 경로를 확인하세요.'})
   return {status:'unavailable',issues,checks}
 }
 try{
  for(const width of widths){
   const page=await browser.newPage({viewport:{width,height:850},serviceWorkers:'block',offline:true,acceptDownloads:false})
   await page.route('**/*',route=>route.abort())
   page.setDefaultTimeout(3000)
   let phase='static',clicks=0
   const warn=(code,actual,limit,fix)=>issues.push({width,phase,code,actual,limit,fix})
   async function verify(frame){
    const view=await state(frame)
    if(await page.evaluate(()=>window.limited))warn('limited','정적 화면 전환','정상 실행','지원 API와 실행 한도를 확인하세요.')
    if(view.blank)warn('blank','보이는 본문 없음','첫 화면에 본문','정적 설명과 첫 장을 배치하세요.')
    if(view.broken)warn('image',view.broken,0,'누락된 내장 이미지를 다시 인코딩하세요.')
    if(view.overflow>1)warn('overflow',view.overflow,0,'이미지와 요소에 max-width:100%를 적용하세요.')
    return view
   }
   try{
    if(input.fallback)await verify(await mount(page,js,input.fallback))
    phase='initial'
    const frame=await mount(page,js,input.html)
    let before=await verify(frame)
    if(exercise){phase='scenario';clicks=await exercise(frame,()=>verify(frame))}
    else if(input.interactive||steps?.length){
      const sequence=steps??before.buttons
      if(!sequence.length)warn('no-clicks',0,'조작 검증','--steps로 실제 클릭 대상을 지정하세요.')
      if(sequence.length>200)throw Error()
      const retry=[]
      for(const target of sequence){
        phase='click '+(clicks+1)
        const button=typeof target==='number'?frame.locator('button').nth(target):frame.locator(target)
        if(!steps&&!await button.isVisible())continue
        await button.click()
        clicks++
        await page.waitForTimeout(140)
        const after=await verify(frame)
        if(after.signature===before.signature&&!steps)retry.push(target)
        else if(after.signature===before.signature)warn('unchanged',clicks,'화면 변경','클릭 처리와 장면 전환을 확인하세요.')
        before=after
        if(await page.evaluate(()=>window.limited))break
      }
      for(const index of retry){
        phase='button '+(index+1)
        const button=frame.locator('button').nth(index)
        if(await button.isVisible()){
          await button.click();clicks++
          await page.waitForTimeout(140)
          const current=await verify(frame)
          if(current.signature!==before.signature){before=current;continue}
        }
        warn('unchanged',index+1,'화면 변경','버튼의 실제 사용 순서를 --steps로 검사하세요.')
      }
    }
   }catch{warn('execution','검사 실패','실행 및 클릭 성공','실행기와 클릭 순서, 보이는 요소를 확인하세요.')}
   checks.push({width,clicks})
   await page.close()
  }
 }finally{await browser.close()}
 return {status:issues.length?'failed':'passed',issues,checks}
}
module.exports={run}
