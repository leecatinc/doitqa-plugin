const {dep}=require('./env.cjs')
const {parse,serialize}=dep('parse5')
const acorn=dep('acorn'),walk=dep('acorn-walk')
const tags=new Set('article aside main header footer nav div section p span h1 h2 h3 h4 h5 h6 a b strong i em u del s small sub sup pre code blockquote br hr details summary ol ul li dl dt dd table thead tbody tfoot tr td th caption figure figcaption img button style'.split(' '))
const attrs=new Set('id class style hidden title alt width height colspan rowspan dir lang open'.split(' '))
const globals=new Set('Audio Image window navigator fetch XMLHttpRequest WebSocket requestAnimationFrame cancelAnimationFrame setInterval clearInterval setTimeout clearTimeout performance location localStorage sessionStorage parent top globalThis alert confirm prompt Worker DOMParser history console getComputedStyle'.split(' '))
const members=new Set('innerHTML outerHTML insertAdjacentHTML appendChild createElement createElementNS querySelectorAll replaceChildren removeChild getContext getAttribute setAttribute getBoundingClientRect dataset cookie play pause currentTime animate getAnimations'.split(' '))
const scope=dep('eslint-scope'),css=dep('postcss-value-parser')
function external(value){
 let found=false
 css(value).walk(n=>{
  if(n.type==='word'&&n.value.toLowerCase()==='@import')found=true
  if(n.type==='function'&&['image-set','-webkit-image-set','image'].includes(n.value.toLowerCase())){
   if(n.nodes.some(arg=>arg.type==='string'&&!/^(data:|#)/i.test(arg.value)))found=true
  }
  if(n.type==='function'&&n.value.toLowerCase()==='url'){
   const url=css.stringify(n.nodes).trim().replace(/^['"]|['"]$/g,'')
   if(!/^(data:|#)/i.test(url))found=true
   return false
  }
 })
 return found
}
const bytes=Buffer.byteLength
const max=50000000, budget=512000
function inspect(buffer){
 const issues=[],scripts=[],events=[]
 const issue=(loc,code,actual,limit,fix)=>{
   if(issues.length<60)issues.push({line:loc?.startLine||1,column:loc?.startCol||1,code,actual,limit,fix})
 }
 if(!buffer.length||buffer.length>max){issue(null,'file',buffer.length,'1–50,000,000 B','이미지를 압축하거나 파일을 나누세요.');return {issues}}
 let html
 try{html=new TextDecoder('utf-8',{fatal:true}).decode(buffer)}catch{issue(null,'encoding','invalid','UTF-8','UTF-8 사본을 만드세요.');return {issues}}
 if(html.includes('\0')||!html.trimStart().startsWith('<'))issue(null,'format','HTML 시작 또는 NUL 오류','HTML','<!doctype html>로 시작하는 사본을 만드세요.')
 const doc=parse(html,{sourceCodeLocationInfo:true})
 let count=0,stopped=false,hasContent=false,clickable=false
 function visit(node,depth,control,hidden){
  if(stopped)return
  const tag=node.tagName,loc=node.sourceCodeLocation
  if(depth>128||count>25000){stopped=true;issue(loc,'tree',depth>128?depth:count,depth>128?128:25000,'문서를 나누세요.');return}
  if(node.nodeName==='#text'){if(!control&&!hidden&&node.value.trim())hasContent=true;return}
  if(tag==='script'){
   if(node.attrs.some(a=>a.name==='src'))issue(loc,'script-src','외부 스크립트','inline','외부 의존성을 제거하세요.')
   else scripts.push({code:node.childNodes.map(c=>c.value).join(''),loc:node.childNodes[0]?.sourceCodeLocation||loc})
   return
  }
  if(tag&&!['html','body','head'].includes(tag)){
   if(!tags.has(tag)||node.namespaceURI!=='http://www.w3.org/1999/xhtml'){
    if(!['meta','title'].includes(tag))issue(loc,'tag','지원하지 않는 태그','DoItQA HTML','SVG는 내장 PNG/WebP로, 입력 컨트롤은 button으로 바꾸세요.')
    return
   }
   count++
   if(tag==='button')clickable=true
   for(const a of node.attrs){
    const at=loc?.attrs?.[a.name]||loc
    if(a.name==='style'&&external(a.value))issue(at,'external-css','외부 이미지','내장 URL','img src에 내장 이미지를 넣으세요.')
    if(attrs.has(a.name))continue
    if(tag==='img'&&a.name==='src'&&/^data:image\/(png|gif|jpeg|webp);base64,/i.test(a.value))continue
    if(a.name==='onclick'){events.push({code:a.value,loc:at});continue}
    issue(at,'attribute',tag+'의 미지원 속성','허용 속성','연결과 이벤트를 button onclick으로 바꾸고 그림은 data 이미지로 넣으세요.')
   }
   hidden=hidden||node.attrs.some(a=>a.name==='hidden')
   if(tag==='img'){
    if(!node.attrs.some(a=>a.name==='src'&&/^data:image\/(png|gif|jpeg|webp);base64,[a-z0-9+/=\s]+$/i.test(a.value)))issue(loc,'image','잘못된 이미지','PNG/JPEG/GIF/WebP','img src에 올바른 base64 이미지를 넣으세요.')
    if(!control&&!hidden)hasContent=true
   }
   if(tag==='style'&&node.childNodes.some(n=>external(n.value)))issue(loc,'external-css','외부 리소스','내장 CSS','외부 스타일과 URL을 제거하세요.')
  }
  for(const child of node.childNodes||[])visit(child,depth+1,control||tag==='button'||tag==='style',hidden)
 }
 visit(doc,0,false,false)
 if(!hasContent)issue(null,'blank','첫 화면 본문 없음','정적 본문','첫 장과 설명을 HTML에 직접 넣으세요.')
 const total=bytes(scripts.map(s=>s.code).join('')+events.map(s=>s.code).join(''))
 if(total>budget){if(issues.length>=60)issues.pop();issue((scripts[0]||events[0]).loc,'script-bytes',total,budget,'음원과 이미지 데이터를 스크립트에서 분리하고 재생은 CSS로 처리하세요.')}
 function analyze({code,loc},inline){
   const at=n=>({startLine:(loc?.startLine||1)+n.loc.start.line-1,startCol:n.loc.start.column+1+(n.loc.start.line===1?(loc?.startCol||1)-1:0)})
   try{
    const tree=acorn.parse(code,{ecmaVersion:'latest',locations:true,ranges:true,allowReturnOutsideFunction:inline})
    const free=new Set(scope.analyze(tree,{ecmaVersion:2022,sourceType:'script',optimistic:true}).globalScope.through.map(ref=>ref.identifier))
    const elements=new Set()
    const element=n=>n?.type==='CallExpression'&&n.callee.object?.name==='document'||n?.type==='Identifier'&&elements.has(n.name)
    walk.simple(tree,{VariableDeclarator(n){if(element(n.init))elements.add(n.id.name)}})
    function unsupported(n,value){issue(at(n),'api',value,'QuickJS 화면 API','button 클릭과 getElementById, className, hidden, textContent 또는 CSS를 사용하세요.')}
    walk.simple(tree,{
     Identifier(n){if(globals.has(n.name)&&free.has(n))unsupported(n,n.name)},
     MemberExpression(n){
       const key=n.computed?n.property.value:n.property.name
       if(key==='onclick')clickable=true
       if(members.has(key)&&(n.object.name==='document'||element(n.object)))unsupported(n,key)
       if(n.object.name==='document'&&!['getElementById','querySelector','addEventListener'].includes(key)&&!members.has(key))unsupported(n,'document 속성')
       if(n.object.property?.name==='style'&&key!=='display')unsupported(n,'style 속성')
     },
     CallExpression(n){
       const key=n.callee.property?.name, literal=n.arguments[0]?.value
       if(key==='querySelector'&&typeof literal==='string'&&!/^[.#]?[\w-]{1,100}$/.test(literal))unsupported(n,'복합 선택자')
       if(key==='addEventListener'&&literal==='click')clickable=true
       if(key==='addEventListener'&&literal!==(n.callee.object.name==='document'?'DOMContentLoaded':'click'))unsupported(n,'이벤트')
     }
    })
   }catch(e){issue({startLine:(loc?.startLine||1)+(e.loc?.line||1)-1,startCol:(e.loc?.column||0)+1},'syntax','구문 오류','일반 JS','모듈이나 잘못된 구문을 제거하세요.')}
 }
 if(total<=budget){
  for(const s of scripts)analyze(s,false)
  for(const s of events)analyze(s,true)
 }
 function strip(n){
  if(n.attrs)n.attrs=n.attrs.filter(a=>a.name!=='onclick')
  if(n.childNodes){
   n.childNodes=n.childNodes.filter(child=>child.tagName!=='script')
   for(const child of n.childNodes)strip(child)
  }
 }
 let fallback=''
 if(!stopped){strip(doc);fallback=serialize(doc)}
 return {html,fallback,issues,scriptBytes:total,interactive:clickable||!!events.length}
}
module.exports={inspect,max,budget,tags,attrs}
