const fs=require('node:fs'),path=require('node:path')
const {digest}=require('./env.cjs')

async function check(file,args=[]){
 if(!file||!/[.]html?$/i.test(file))throw Error()
 const steps=args[0]==='--steps'?args.slice(1):undefined
 const staticOnly=args.length===1&&args[0]==='--static'
 if(steps?!steps.length||steps.length>200||steps.some(x=>!/^([#.]?[\w-]{1,100})$/.test(x)):args.length&&!staticOnly)throw Error()
 const {inspect,max,budget}=require('./static.cjs')
 const name=path.basename(file).replace(/[\x00-\x1f]/g,'')
 const stat=fs.statSync(file)
 if(!stat.isFile())throw Error()
 const buffer=stat.size<=max?fs.readFileSync(file):null
 const doc=buffer?inspect(buffer):{issues:[{code:'file',actual:stat.size,limit:max,fix:'파일을 나누세요.'}]}
 const replay=staticOnly||doc.issues.length?{status:'skipped',issues:[],checks:[]}:await require('./runtime.cjs').run(doc,{steps})
 const issues=[...doc.issues,...replay.issues]
 const ready=!issues.length&&replay.status==='passed'
 const report={
  file:name,fileBytes:buffer?.length??stat.size,fileSha256:buffer?digest(buffer):undefined,maxBytes:max,
  scriptBytes:doc.scriptBytes,maxScriptBytes:budget,static:doc.issues.length?'failed':'passed',
  runner:replay.status,checks:replay.checks,issues,ready,upload:'not-tested',signedInViewer:'not-tested',
  advice:ready?'검사한 파일과 예상한 조작 결과를 대조한 후 게시하세요.':'게시를 보류하세요. 검사 환경을 준비하거나 생성한 사본을 수정한 뒤 재검사하세요.'
 }
 const exitCode=ready?0:replay.status==='unavailable'||!issues.length?2:1
 return {report,exitCode}
}

module.exports={check}
if(require.main===module)check(process.argv[2],process.argv.slice(3)).then(({report,exitCode})=>{
 console.log(JSON.stringify(report,null,2))
 process.exitCode=exitCode
}).catch(()=>{
 console.error('검사를 완료하지 못했습니다. 게시를 보류하세요. setup.cjs 설치, HTML 경로와 --steps 선택자를 확인하세요.')
 process.exitCode=2
})
