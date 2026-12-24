// Setup never receives the preview document.
const {root,runnerPath,runnerURL,verifyRunner}=require('./env.cjs')
const {join,resolve}=require('node:path')
const fs=require('node:fs')
const {execFileSync}=require('node:child_process')

async function install(){
 const args=process.argv.slice(2)
 const staticOnly=args.length===1&&args[0]==='--static'
 if(args.length&&!staticOnly&&!(args.length===2&&args[0]==='--runner'&&args[1])){
  throw Error('사용법은 node setup.cjs [--static | --runner PATH]입니다.')
 }
 fs.mkdirSync(root,{recursive:true,mode:0o700})
 for(const file of ['package.json','package-lock.json'])fs.copyFileSync(join(__dirname,file),join(root,file))
 const opts={cwd:root,stdio:'inherit'}
 const npm=['ci','--ignore-scripts','--no-audit','--no-fund']
 if(process.platform==='win32')execFileSync('cmd.exe',['/d','/c','npm',...npm],opts)
 else execFileSync('npm',npm,opts)
 if(staticOnly)return

 const local=args[1]||process.env.DOITQA_HTML_RUNNER
 // A failed refresh must not leave an older runner available for publication.
 if(!local||resolve(local)!==runnerPath)fs.rmSync(runnerPath,{force:true})
 let buffer
 if(local)buffer=fs.readFileSync(local)
 else{
  const response=await fetch(runnerURL,{redirect:'error',credentials:'omit',signal:AbortSignal.timeout(30000)})
  if(!response.ok)throw Error('DoItQA 실행기를 받을 수 없습니다. 게시를 보류하세요.')
  buffer=Buffer.from(await response.arrayBuffer())
 }
 verifyRunner(buffer)
 if(!local||resolve(local)!==runnerPath)fs.writeFileSync(runnerPath,buffer,{mode:0o600})
 if(!process.env.DOITQA_CHROMIUM)execFileSync(process.execPath,[join(root,'node_modules/playwright/cli.js'),'install','chromium','--only-shell'],opts)
}
install().catch(e=>{console.error(e.message);process.exitCode=2})
