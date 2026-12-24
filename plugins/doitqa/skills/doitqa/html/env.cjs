const {createHash}=require('node:crypto')
const {createRequire}=require('node:module')
const {homedir}=require('node:os')
const {join,resolve}=require('node:path')

const root=resolve(process.env.DOITQA_HTML_HOME||join(homedir(),'.doitqa','html',require('./package.json').version))
const runnerPath=join(root,'runner.js')
const runnerURL='https://doitqa.com/attachment-frame.js'
const runnerHash='f595782bf2046c1ba5f5fdd8780027556e71afe472b67571f8085fa60cb4ebe1'
const digest=buffer=>createHash('sha256').update(buffer).digest('hex')

function verifyRunner(buffer){
 if(digest(buffer)!==runnerHash){
  throw Error('실행기 SHA-256이 다릅니다. 호환성을 다시 확인하고 플러그인을 업데이트할 때까지 게시를 보류하세요.')
 }
 return buffer
}

module.exports={root,dep:createRequire(join(root,'package.json')),digest,runnerPath,runnerURL,runnerHash,verifyRunner}
