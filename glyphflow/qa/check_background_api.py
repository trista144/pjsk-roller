from pathlib import Path
from playwright.sync_api import sync_playwright
import json
import argparse

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SITE_ROOT = PROJECT_ROOT.parent
parser = argparse.ArgumentParser(description='Exact multicolor background module browser checks; no server required.')
parser.add_argument('--browser-executable', help='Use an existing Chromium/Chrome executable instead of the Playwright browser')
args = parser.parse_args()
SOURCE=(SITE_ROOT/'glyphflow-background.js').read_text()
CHECKS=r'''() => {
 const api=window.GlyphFlowBackground, passed=[];
 const assert=(ok,name)=>{if(!ok)throw new Error(name);passed.push(name)};
 const same=(a,b)=>a.length===b.length&&a.every((v,i)=>v===b[i]);
 const hex=(rgb)=>'#'+rgb.map(v=>v.toString(16).padStart(2,'0')).join('');
 const image=(w,h,rgb=[17,17,17],a=255)=>{const data=new Uint8ClampedArray(w*h*4);for(let i=0;i<data.length;i+=4){data.set([...rgb,a],i)}return {data,width:w,height:h}};
 const set=(im,x,y,rgb,a=255)=>im.data.set([...rgb,a],(y*im.width+x)*4);
 const bit=(result,im,x,y)=>result.removed[y*im.width+x];
 assert(JSON.stringify(api.normalizeColors([' #FF0000 ','#ff0000','#0000FF']))==='["#ff0000","#0000ff"]','canonical dedupe');
 for(const invalid of [['#fff'],['red'],['#ff000000'],[null],null,['#gg0000']]){let thrown=false;try{api.normalizeColors(invalid)}catch{thrown=true}assert(thrown,'invalid color rejected '+String(invalid));}
 const colors=['#ff0000','#00ff00','#0000ff','#ffffff'];
 const im=image(7,7);for(let i=0;i<7;i++){set(im,i,0,[255,0,0]);set(im,6,i,[0,255,0]);set(im,i,6,[0,0,255]);set(im,0,i,[255,255,255]);}
 set(im,1,1,[255,0,0]);set(im,3,3,[255,0,0]);set(im,2,2,[255,0,0]);set(im,5,1,[13,71,193],0);set(im,5,2,[255,255,255]);set(im,3,4,[199,113,17],0);
 const original=new Uint8ClampedArray(im.data), result=api.flood(im,colors,0);
 assert(result.removed instanceof Uint8Array,'uint8 mask');
 assert(result.removedVisiblePixels===26&&result.eligibleVisiblePixels===28,'removed and whole-image eligible visible counts');
 assert(bit(result,im,1,1)===1&&bit(result,im,5,1)===1&&bit(result,im,5,2)===1,'four boundary colors and transparent bridge removed');
 assert(bit(result,im,3,3)===0&&bit(result,im,2,2)===0&&bit(result,im,3,4)===0,'closed samecolor and transparent islands plus diagonal contact preserved');
 assert(same(im.data,original),'flood source immutable');
 const applied=api.apply(im,result.removed);
 assert(applied instanceof ImageData&&applied!==im,'apply returns new ImageData');
 assert(applied.data[(1*7+1)*4+3]===0&&applied.data[(1*7+1)*4]===0&&applied.data[(3*7+3)*4+3]===255,'apply clears RGBA only masked');
 assert(same(im.data,original),'apply source immutable');
 for(const [w,h] of [[1,1],[1,5],[5,1],[2,2]]){
  const tiny=image(w,h,[8,16,32]);const r=api.flood(tiny,['#081020'],0);assert(r.removedVisiblePixels===w*h,'tiny connected '+w+'x'+h);assert(JSON.stringify(api.edgeColors(tiny))==='["#081020"]','tiny edge sample '+w+'x'+h);
 }
 const transparent=image(3,3,[255,17,71],0), tr=api.flood(transparent,[],0);
 assert(tr.removedVisiblePixels===0&&tr.eligibleVisiblePixels===0&&tr.removed.every(Boolean),'transparent without color seeds');
 const mixed=image(3,1);set(mixed,0,0,[255,0,255]);set(mixed,1,0,[255,0,0],1);set(mixed,2,0,[0,0,255]);const mr=api.flood(mixed,['#ff0000','#0000ff'],0);
 assert(mr.removed[0]===0&&mr.removedVisiblePixels===2,'same-seed channel intersection and alpha1 visible');
 const fractional=image(2,1,[2,2,2]);set(fractional,0,0,[1,1,1]);assert(api.flood(fractional,['#010101'],.999).removedVisiblePixels===1&&api.flood(fractional,['#010101'],1).removedVisiblePixels===2,'exact fractional and inclusive tolerance');
 const gradient=image(3,3,[255,0,0]);set(gradient,1,0,[8,8,8]);set(gradient,1,1,[16,16,16]);set(gradient,1,2,[24,24,24]);const gr=api.flood(gradient,['#000000'],10);
 assert(gr.removedVisiblePixels===1&&gr.removed[4]===0,'fixed seeds never drift along gradient');
 const seed64=Array.from({length:64},(_,i)=>hex([(i*3)%256,(i*5)%256,(i*7)%256]));
 for(const count of [32,64]){const many=image(count,1);seed64.slice(0,count).forEach((c,i)=>set(many,i,0,[1,3,5].map(p=>parseInt(c.slice(p,p+2),16))));const manyr=api.flood(many,seed64.slice(0,count),0);assert(manyr.removedVisiblePixels===count,'all seeds through bit '+(count-1));}
 const sample=image(11,9);const coords=[[2,2],[8,2],[2,6],[8,6],[5,2],[5,6],[2,4],[8,4]];coords.forEach(([x,y],i)=>set(sample,x,y,[i+1,i+2,i+3],i===4?0:255));
 assert(JSON.stringify(api.edgeColors(sample))===JSON.stringify(coords.map((_,i)=>hex([i+1,i+2,i+3])).filter((_,i)=>i!==4)),'upstream eight coordinates order and transparent skip');
 const large=image(1803,800);for(let p=0;p<1803*800;p++){const x=(Math.imul(p,2654435761)>>>0);large.data[p*4]=x&255;large.data[p*4+1]=(x>>>8)&255;large.data[p*4+2]=(x>>>16)&255;}
 const performance=[];for(const tolerance of [26,255]){const start=window.performance.now();const r=api.flood(large,seed64,tolerance);performance.push({tolerance,ms:Math.round(window.performance.now()-start),removed:r.removedVisiblePixels,eligible:r.eligibleVisiblePixels});}
 return {passed:passed.length,checks:passed,performance};
}'''
with sync_playwright() as p:
 browser=p.chromium.launch(**({'executable_path':args.browser_executable} if args.browser_executable else {}))
 page=browser.new_page();errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
 page.add_script_tag(content=SOURCE)
 result=page.evaluate(CHECKS)
 result['pageErrors']=errors
 print(json.dumps(result,ensure_ascii=False,indent=2))
 browser.close()
